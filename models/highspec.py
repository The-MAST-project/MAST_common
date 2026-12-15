from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from common.config import Config
from common.models.calibration import EmptyFilter
from common.models.newton import NewtonSettingsConfig
from common.spec import Disperser


class _HighspecSeries(BaseModel):
    """One highspec exposure series. Both kinds carry a grating (highspec has a disperser).

    `disperser` permits ``Empty`` so a migrated old plan still *loads* -- a real grating
    (``Ca``/``Mg``/``Halpha``) is required for a valid, schedulable plan, enforced at the
    validity layer (GUI ``planValid`` + the server-side readiness gate), not as a
    construction-time raise. A migrated old plan therefore shows invalid-until-a-grating-is-
    picked rather than failing to load.
    """

    disperser: Disperser = "Empty"
    number_of_exposures: int = Field(1, ge=1)
    exposure_duration: float = Field(..., gt=0, le=3600)


class HighspecScienceSeries(_HighspecSeries):
    kind: Literal["science"] = "science"


class HighspecCalibrationSeries(_HighspecSeries):
    kind: Literal["calibration"] = "calibration"
    lamp_on: bool = True  # False => bias/dark in the same (calibration) list
    filter: str = EmptyFilter  # ThAr; required when lamp_on (see validator)

    @model_validator(mode="after")
    def _filter_required_when_lamp_on(self) -> "HighspecCalibrationSeries":
        # Mirror CalibrationSettings' rule: a lit ThAr lamp needs a configured filter.
        if self.lamp_on:
            filters = Config().get_thar_filters()
            if self.filter not in filters:
                raise ValueError(f"filter {self.filter!r} not in {filters} (required when lamp_on)")
        return self


HighspecSeries = Annotated[HighspecScienceSeries | HighspecCalibrationSeries, Field(discriminator="kind")]


class HighspecSettings(BaseModel):
    """Highspec allows MANY series -- one per disperser (Ca, then Mg, then Halpha...), list
    order = execution order; repeating a disperser is allowed (e.g. different exposure times
    per grating). A plan is homogeneous: all series the same ``kind`` (all science or all
    calibration)."""

    camera: NewtonSettingsConfig | None = None
    series: list[HighspecSeries] = Field(..., min_length=1)

    @model_validator(mode="after")
    def _homogeneous(self) -> "HighspecSettings":
        kinds = {s.kind for s in self.series}
        if len(kinds) > 1:
            raise ValueError(f"a plan's series must all be the same kind, got {sorted(kinds)}")
        return self
