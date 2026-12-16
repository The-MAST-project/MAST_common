from pydantic import BaseModel, Field, model_validator

from common.config import Config
from common.models.calibration import EmptyFilter
from common.models.newton import NewtonSettingsConfig
from common.spec import Disperser


class HighspecSeries(BaseModel):
    """One highspec exposure series, in a plan's ordered list -- typically one per disperser.

    ``calibration`` lights the ThAr lamp through ``filter``; otherwise the camera simply
    exposes (an on-sky science frame, or a dark when the plan has no target). ``disperser``
    permits ``Empty`` so a migrated old plan still *loads* -- a real grating is required at the
    validity layer (GUI ``planValid`` + the server-side readiness gate), not as a
    construction-time raise.
    """

    disperser: Disperser = "Empty"
    number_of_exposures: int = Field(1, ge=1)
    exposure_duration: float = Field(..., gt=0, le=3600)
    calibration: bool = False  # the toggle: lamp on + filter
    filter: str = EmptyFilter  # ThAr; required for a calibration series (see validator)

    @model_validator(mode="after")
    def _filter_required_when_calibration(self) -> "HighspecSeries":
        if self.calibration:
            filters = Config().get_thar_filters()
            if self.filter not in filters:
                raise ValueError(f"filter {self.filter!r} not in {filters} (required for a calibration series)")
        return self


class HighspecSettings(BaseModel):
    """Highspec allows MANY series -- one per disperser (Ca, then Mg, then Halpha...), list
    order = execution order; repeating a disperser is allowed. Series are independent: any mix
    of calibration and plain exposures (a plan is no longer all-one-kind)."""

    camera: NewtonSettingsConfig | None = None
    series: list[HighspecSeries] = Field(..., min_length=1)
