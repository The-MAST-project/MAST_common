"""Where a component's activities are announced, and that the status model has a place for them.

A notification's cache path is walked from the sender's own status, one attribute -- or one `dict`
key -- at a time. These tests build the real `SpecStatus` / `UnitStatus` and walk the path the same
way, so a path that names something the model does not have fails here, not as a GUI warning.
"""

from __future__ import annotations

from enum import IntFlag, auto
from typing import Any

import pytest

from common.activities import Activities
from common.models.statuses import (
    CalibrationLampStatus,
    DeepspecStatus,
    GreateyesStatus,
    HighspecStatus,
    NewtonStatus,
    SpecStatus,
    WheelStatus,
)


def _make(class_name: str, **attributes: Any) -> Activities:
    """An `Activities` whose flags are of a class called `class_name` (the path is chosen by that name)."""
    flags = IntFlag(class_name, {"Busy": auto()})
    component = Activities()
    component.activities = flags(0)
    for name, value in attributes.items():
        setattr(component, name, value)
    return component


def _walk(root: Any, path: list[str]) -> Any:
    """The way the GUI applies a notification: attributes, and `dict` keys."""
    node = root
    for key in path:
        if isinstance(node, dict):
            assert key in node, f"{key!r} is not a key of {sorted(node)}"
            node = node[key]
        else:
            assert hasattr(node, key), f"{key!r} is not on {type(node).__name__}"
            node = getattr(node, key)
        assert node is not None or key == path[-1], f"{key!r} is None"
    return node


@pytest.fixture
def spec_status() -> SpecStatus:
    return SpecStatus(
        deepspec=DeepspecStatus(cameras={"blue": GreateyesStatus(), "red": GreateyesStatus()}),
        highspec=HighspecStatus(camera_status=NewtonStatus()),
        wheels={"ThAr": WheelStatus(), "qTh": WheelStatus()},
        lamps={"ThAr": CalibrationLampStatus(), "qTh": CalibrationLampStatus()},
    )


def test_the_spec_announces_its_own_activities_at_the_top(spec_status):
    path = _make("SpecActivities").activities_type_to_notification_path
    assert path == ["activities_verbal"]
    assert _walk(spec_status, path) is None


@pytest.mark.parametrize("band", ["blue", "red"])
def test_a_deepspec_camera_is_found_by_its_band(spec_status, band):
    path = _make("GreatEyesActivities", band=band).activities_type_to_notification_path
    assert path == ["deepspec", "cameras", band, "activities_verbal"]
    _walk(spec_status, path)


@pytest.mark.parametrize("flags", ["QHYActivities", "NewtonActivities"])
def test_a_highspec_camera_is_the_highspecs_camera_status(spec_status, flags):
    path = _make(flags).activities_type_to_notification_path
    assert path == ["highspec", "camera_status", "activities_verbal"]
    _walk(spec_status, path)


@pytest.mark.parametrize("wheel", ["ThAr", "qTh"])
def test_a_wheel_is_found_by_its_name(spec_status, wheel):
    path = _make("WheelActivities", name=wheel).activities_type_to_notification_path
    assert path == ["wheels", wheel, "activities_verbal"]
    _walk(spec_status, path)


@pytest.mark.parametrize("flags", ["DeepspecActivities", "HighspecActivities"])
def test_the_spectrographs_own_components_are_unchanged(spec_status, flags):
    path = _make(flags).activities_type_to_notification_path
    assert path == [flags.removesuffix("Activities").lower(), "activities_verbal"]
    _walk(spec_status, path)


@pytest.mark.parametrize("lamp", ["ThAr", "qTh"])
def test_a_lamp_is_found_by_its_name(spec_status, lamp):
    path = _make("CalibrationLampActivities", name=lamp).activities_type_to_notification_path
    assert path == ["lamps", lamp, "activities_verbal"]
    _walk(spec_status, path)


@pytest.mark.parametrize("flags", ["GreatEyesActivities", "WheelActivities", "CalibrationLampActivities"])
def test_a_keyed_component_without_its_key_has_no_place(flags):
    assert _make(flags).activities_type_to_notification_path == ["unknown-component", "activities"]


def test_a_lamp_status_carries_its_activities_and_power():
    status = CalibrationLampStatus(powered=True, detected=True, operational=True, activities=1, activities_verbal=["On"])
    assert (status.powered, status.detected, status.operational) == (True, True, True)
    assert (status.activities, status.activities_verbal) == (1, ["On"])


def test_the_spec_status_carries_the_activities_the_spec_reports():
    # spec.py builds SpecStatus(**{..., "activities": ..., "activities_verbal": ...}); pydantic used to drop both
    status = SpecStatus(activities=3, activities_verbal=["Checking", "Positioning"])
    assert status.activities == 3
    assert status.activities_verbal == ["Checking", "Positioning"]


def test_a_lit_calibration_lamp_has_an_activity_to_announce():
    from common.activities import CalibrationLampActivities

    assert CalibrationLampActivities.On
    assert CalibrationLampActivities.On.name == "On"
