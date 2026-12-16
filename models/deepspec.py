from pydantic import BaseModel, Field, model_validator

from common.config import Config
from common.models.calibration import EmptyFilter
from common.models.greateyes import GreateyesSettingsModel


class DeepspecSeries(BaseModel):
    """One deepspec exposure series. Deepspec has no disperser (its fixed bands expose
    together), so a plan is exactly one series (enforced on DeepspecSettings). ``calibration``
    lights the qTh lamp through ``filter``; otherwise the cameras simply expose."""

    number_of_exposures: int = Field(1, ge=1)
    exposure_duration: float = Field(..., gt=0, le=3600)
    calibration: bool = False
    filter: str = EmptyFilter  # qTh; required for a calibration series (see validator)

    @model_validator(mode="after")
    def _filter_required_when_calibration(self) -> "DeepspecSeries":
        if self.calibration:
            filters = Config().get_qth_filters()
            if self.filter not in filters:
                raise ValueError(f"filter {self.filter!r} not in {filters} (required for a calibration series)")
        return self


class DeepspecSettings(BaseModel):
    camera: dict[str, GreateyesSettingsModel] | None = None
    # No grating => exactly one series.
    series: list[DeepspecSeries] = Field(..., min_length=1, max_length=1)
