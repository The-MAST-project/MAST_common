"""`ImagerSettings` in an `ImagerStatus` is a record of an exposure, not an order to make one.

A unit's status carries its last settings, with the paths of its own disks. A controller or a GUI that
parsed them used to create those folders under its own working directory (`control/D:/MAST/...`, found
2026-11-30) and to bump a `seq.txt` in them. Building the settings to take an exposure still does both.
"""

from __future__ import annotations

from pathlib import PurePath

import pytest

from common.models.statuses import ImagerSettings, ImagerStatus

PRODUCT = "D:/MAST/2026-11-29/Acquisitions/seq=0014,time=21-22-44_862,target=3.6,27.6/spec"


@pytest.fixture
def cwd(tmp_path, monkeypatch):
    """A working directory to look for stray folders in, as a long-running service has."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_a_status_with_an_image_path_creates_nothing(cwd):
    status = ImagerStatus(latest_settings={"seconds": 1.0, "binning": 1, "image_path": f"{PRODUCT}/x.fits"})
    assert status.latest_settings.image_path == f"{PRODUCT}/x.fits"
    assert status.latest_settings.folder == PRODUCT
    assert list(cwd.iterdir()) == []


def test_a_status_with_a_base_folder_creates_nothing_and_numbers_nothing(cwd):
    status = ImagerStatus(latest_settings={"seconds": 1.0, "binning": 1, "base_folder": PRODUCT})
    assert PurePath(status.latest_settings.folder).as_posix() == PRODUCT  # `str(Path)`: backslashes on Windows
    assert status.latest_settings.file_name_parts == []  # no `seq=` taken
    assert list(cwd.iterdir()) == []


def test_a_status_read_from_json_creates_nothing(cwd):
    sent = ImagerSettings(seconds=1.0, binning=1, image_path=str(cwd / "unit" / "x.fits"))
    wire = ImagerStatus(latest_settings=sent).model_dump_json()
    for entry in list(cwd.iterdir()):  # what the unit made, on the unit
        assert entry.name == "unit"
    (cwd / "unit").rmdir()
    back = ImagerStatus.model_validate_json(wire)
    assert back.latest_settings.seconds == 1.0
    assert list(cwd.iterdir()) == []  # the receiving machine made nothing


def test_taking_an_exposure_still_makes_the_folder_and_numbers_the_file(cwd):
    settings = ImagerSettings(seconds=1.0, binning=1, base_folder=str(cwd / "night" / "exposures"))
    assert (cwd / "night" / "exposures").is_dir()
    assert (cwd / "night" / "exposures" / "seq.txt").read_text() == "1"
    assert settings.file_name_parts[0] == "seq=0001"


def test_an_image_path_still_makes_its_folder(cwd):
    ImagerSettings(seconds=1.0, binning=1, image_path=str(cwd / "frames" / "x.fits"))
    assert (cwd / "frames").is_dir()


def test_a_status_built_from_an_existing_settings_object_keeps_it(cwd):
    settings = ImagerSettings(seconds=1.0, binning=1, image_path=str(cwd / "frames" / "x.fits"))
    assert ImagerStatus(latest_settings=settings).latest_settings is settings


def test_reading_back_does_not_leave_side_effects_switched_off(cwd):
    ImagerStatus(latest_settings={"seconds": 1.0, "binning": 1, "image_path": f"{PRODUCT}/x.fits"})
    ImagerSettings(seconds=1.0, binning=1, image_path=str(cwd / "after" / "x.fits"))
    assert (cwd / "after").is_dir()
