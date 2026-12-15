"""The spectrograph part of a plan is optional, and what the plan form asks for follows from that.

The GUI validates the plan form and the plans list from these `ui` hints. A plan that names no instrument is an
acquisition only; the exposure series is asked for only once there is an instrument to take it.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from common.models.plans import Plan
from common.models.spectrographs import SpectrographModel


def ui(field: str) -> dict:
    return SpectrographModel.model_fields[field].json_schema_extra["ui"]  # type: ignore[index]


def test_the_instrument_is_not_required():
    assert "required" not in ui("instrument") and ui("instrument").get("required") is not True
    assert SpectrographModel.model_fields["instrument"].default is None


@pytest.mark.parametrize("field", ["requested_exposure_duration", "requested_number_of_exposures"])
def test_the_exposure_series_is_required_with_an_instrument_not_always(field):
    assert ui(field).get("required_with") == "instrument"
    assert not ui(field).get("required")


def test_a_spectrograph_model_with_nothing_in_it_is_valid():
    spec = SpectrographModel()
    assert spec.instrument is None and spec.requested_exposure_duration is None


def test_the_server_asks_for_a_series_when_there_is_an_instrument():
    # Series-first: an instrument with no duration and no series has nothing to expose.
    with pytest.raises(ValidationError, match="needs at least one exposure series"):
        SpectrographModel(instrument="highspec")
    # A legacy scalar duration still works -- it migrates into a one-item science series.
    assert SpectrographModel(instrument="highspec", requested_exposure_duration=60).instrument == "highspec"


def test_a_plan_may_have_no_spec_at_all():
    assert Plan.model_fields["spec"].default is None
