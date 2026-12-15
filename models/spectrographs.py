from pydantic import BaseModel, Field, model_validator

from common.models.calibration import CalibrationSettings
from common.models.constraints import RepeatsModel
from common.models.deepspec import DeepspecSettings
from common.models.highspec import HighspecSettings
from common.spec import SpecInstruments


class SpectrographModel(BaseModel):
    """What the spectrograph does for a plan. The whole of it is optional: a plan that names no `instrument` is
    an acquisition only (the units point at the target and no spectrograph exposes).

    The `ui` hint `required_with` names a sibling field: the field is required once that one has a value. The
    exposure series is required once there is an instrument to take it, which is what the validator below asks.
    """

    instrument: SpecInstruments | None = Field(
        default=None,
        json_schema_extra={
            "ui": {
                "label": "Instrument",
                "widget": "select",
                "options": ["highspec", "deepspec"],
                "summary": True,
            },
            "searchable": "exact",
        },
    )
    calibration: CalibrationSettings | None = Field(
        default=None,
        json_schema_extra={
            "ui": {
                "label": "Calibration",
            }
        },
    )
    settings: HighspecSettings | DeepspecSettings | None = Field(
        default=None,
        json_schema_extra={
            "ui": {
                "hidden": True,
            }
        },
    )

    # The exposure series: what the spectrograph does with the light. Moved here from `Target`,
    # which describes the sky only (plans/control_acquisition_design.md 3.2).
    requested_exposure_duration: float | None = Field(
        default=None,
        gt=0,
        le=3600,
        json_schema_extra={
            "ui": {
                "error_message": "Positive decimal between 0 and 3600",
                "label": "Duration per exposure",
                "widget": "number",
                "unit": "seconds",
                "summary": True,
                "required_with": "instrument",
                "section": {
                    "label": "Exposure Series",
                    "tooltip": "Series of exposures to be scheduled for this target",
                },
            },
        },
    )
    max_exposure_duration: float | None = Field(
        default=None,
        gt=0,
        le=3600,
        json_schema_extra={
            "ui": {
                "error_message": "Positive decimal between 0 and 3600",
                "label": "Max duration per exposure",
                "widget": "number",
                "unit": "seconds",
                "tooltip": "Plans with longer durations will not be batched together,<br>&nbsp;to prevent over exposure",
                "section": "Exposure Series",
            }
        },
    )
    requested_number_of_exposures: int | None = Field(
        default=1,
        gt=0,
        json_schema_extra={
            "ui": {
                "error_message": "Positive integer",
                "label": "Number of exposures",
                "widget": "number",
                "required_with": "instrument",
                "section": {
                    "label": "Exposure Series",
                },
            }
        },
    )
    repeats: RepeatsModel = Field(
        default_factory=RepeatsModel,
        json_schema_extra={
            "ui": {
                "label": "repeats",
                "tooltip": "When and how much should the exposure series be rescheduled?",
            }
        },
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_settings(cls, data):
        """Make ``settings`` the concrete class for the instrument, migrating an old-shape
        plan on the way.

        *Migration*: a plan with scalar duration/count and no ``settings.series`` is lifted to
        ``settings.series = [science(disperser, N, D)]``. Old scalar plans carry no disperser
        (it only ever lived in the unused ``settings``), so highspec migrations get
        ``disperser="Empty"`` -- the plan loads but is invalid at the validity layer until an
        operator picks a real grating (deliberate; we don't guess the grating). The legacy
        ``calibration`` companion is left untouched and is NOT folded into the series: a mixed
        science+calibration list would violate the homogeneity rule, and real plans carry both.
        Reconciling the companion calibration with calibration-kind series is the open item
        (plans/calibration_orchestration.md).

        *Disambiguation*: ``disperser`` now has a default, so a deepspec ``settings`` dict can
        also validate as ``HighspecSettings``. We know the instrument here, so coerce to the
        concrete class and bypass the ambiguous ``HighspecSettings | DeepspecSettings`` union.
        """
        if not isinstance(data, dict):
            return data
        instrument = data.get("instrument")
        if not instrument:
            return data

        settings = data.get("settings")

        def _series_of(s):
            if isinstance(s, dict):
                return s.get("series")
            return getattr(s, "series", None)

        if not _series_of(settings):
            duration = data.get("requested_exposure_duration")
            if duration is None:
                return data  # incomplete; `an_instrument_needs_a_series` reports it
            count = data.get("requested_number_of_exposures") or 1
            camera = None
            disperser = "Empty"
            if isinstance(settings, dict):
                camera = settings.get("camera")
                disperser = settings.get("disperser") or "Empty"
            elif settings is not None:
                camera = getattr(settings, "camera", None)
                disperser = getattr(settings, "disperser", None) or "Empty"
            science = {"kind": "science", "number_of_exposures": count, "exposure_duration": duration}
            if instrument == "highspec":
                science["disperser"] = disperser
            settings = {"camera": camera, "series": [science]}

        cls_for = {"highspec": HighspecSettings, "deepspec": DeepspecSettings}.get(instrument)
        if cls_for is not None and isinstance(settings, dict):
            settings = cls_for.model_validate(settings)

        data = dict(data)
        data["settings"] = settings
        return data

    @property
    def total_duration(self) -> float | None:
        """Total spectrograph exposure time for scheduling: the sum of
        ``number_of_exposures * exposure_duration`` over ALL series (science and calibration).
        A plain property -- read by control's timing, not serialised into the plan file."""
        if self.settings is None:
            return None
        return sum(s.number_of_exposures * s.exposure_duration for s in self.settings.series)

    @model_validator(mode="after")
    def _derive_scalars(self) -> "SpectrographModel":
        """Keep the deprecated scalars (`requested_exposure_duration`,
        `requested_number_of_exposures`, `max_exposure_duration`) readable for one release by
        deriving them from the series: a representative (max) duration and the total exposure
        count. Series is authoritative; these are the compatibility shim for scalar consumers."""
        if self.settings is None:
            return self
        science = [s for s in self.settings.series if s.kind == "science"]
        basis = science or list(self.settings.series)  # calibration-only plan: derive from it
        if basis:
            self.requested_exposure_duration = max(s.exposure_duration for s in basis)
            self.requested_number_of_exposures = sum(s.number_of_exposures for s in basis)
            if self.max_exposure_duration is None:
                self.max_exposure_duration = max(s.exposure_duration for s in basis)
        return self

    @model_validator(mode="after")
    def an_instrument_needs_a_series(self) -> "SpectrographModel":
        if self.instrument is not None and (self.settings is None or not self.settings.series):
            raise ValueError(f"instrument={self.instrument!r} needs at least one exposure series")
        return self

    @model_validator(mode="after")
    def check_settings_type(self) -> "SpectrographModel":
        match self.instrument:
            case "highspec":
                if self.settings is not None and not isinstance(self.settings, HighspecSettings):
                    raise ValueError(f"instrument='highspec' requires HighspecSettings, got {type(self.settings).__name__}")
            case "deepspec":
                if self.settings is not None and not isinstance(self.settings, DeepspecSettings):
                    raise ValueError(f"instrument='deepspec' requires DeepspecSettings, got {type(self.settings).__name__}")
        return self
