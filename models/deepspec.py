from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from common.config import Config
from common.models.calibration import EmptyFilter
from common.models.greateyes import GreateyesSettingsModel


class _DeepspecSeries(BaseModel):
    """One deepspec exposure series. Deepspec has no disperser (its fixed bands are exposed
    together), so a plan is exactly one series (enforced on DeepspecSettings)."""

    number_of_exposures: int = Field(1, ge=1)
    exposure_duration: float = Field(..., gt=0, le=3600)


class DeepspecScienceSeries(_DeepspecSeries):
    kind: Literal["science"] = "science"


class DeepspecCalibrationSeries(_DeepspecSeries):
    kind: Literal["calibration"] = "calibration"
    lamp_on: bool = True
    filter: str = EmptyFilter  # qTh; required when lamp_on (see validator)

    @model_validator(mode="after")
    def _filter_required_when_lamp_on(self) -> "DeepspecCalibrationSeries":
        if self.lamp_on:
            filters = Config().get_qth_filters()
            if self.filter not in filters:
                raise ValueError(f"filter {self.filter!r} not in {filters} (required when lamp_on)")
        return self


DeepspecSeries = Annotated[DeepspecScienceSeries | DeepspecCalibrationSeries, Field(discriminator="kind")]


class DeepspecSettings(BaseModel):
    camera: dict[str, GreateyesSettingsModel] | None = None
    # No grating => exactly one series.
    series: list[DeepspecSeries] = Field(..., min_length=1, max_length=1)

    @model_validator(mode="after")
    def _homogeneous(self) -> "DeepspecSettings":
        kinds = {s.kind for s in self.series}
        if len(kinds) > 1:
            raise ValueError(f"a plan's series must all be the same kind, got {sorted(kinds)}")
        return self
