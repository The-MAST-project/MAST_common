"""`Config.patch_unit` applies a patch of named fields to the unit as it is now (MAST_common#143).

Offline. The configuration models are stand-ins; what is under test is the merge, the refusals
and what `set_unit` is handed, not UnitConfig's own validation.
"""

import pytest
from pydantic import BaseModel

import common.config as config_module
from common.config.local import ConfigError
from tests.test_config_watch import FakeConfigSource, make_config


class Mount(BaseModel):
    speed: int = 1


class Focuser(BaseModel):
    known_as_good_position: int = 100
    offset: int = 0


class Rois(BaseModel):
    rois: dict = {}


class FakeUnit(BaseModel):
    name: str = "mast01"
    in_maintenance: bool = False
    mount: Mount = Mount()
    focuser: Focuser = Focuser()
    acquisition: Rois = Rois()


@pytest.fixture
def cfg(monkeypatch):
    cfg = make_config(FakeConfigSource())
    monkeypatch.setattr(config_module, "UnitConfig", FakeUnit)
    state = {"current": FakeUnit()}
    saved = []
    monkeypatch.setattr(cfg, "get_unit", lambda **kw: state["current"])

    def set_unit(site_name=None, unit_name=None, unit_conf=None, *, base=None):
        saved.append((unit_conf.model_dump(), base))

    monkeypatch.setattr(cfg, "set_unit", set_unit)
    cfg.state, cfg.saved = state, saved
    return cfg


def test_a_named_field_is_set_and_the_rest_comes_from_the_unit_as_it_is_now(cfg):
    cfg.state["current"] = FakeUnit(focuser=Focuser(known_as_good_position=120))  # changed since the client read it

    cfg.patch_unit({"mount": {"speed": 2}}, unit_name="mast01")

    ((written, base),) = cfg.saved
    assert written["mount"]["speed"] == 2
    assert written["focuser"]["known_as_good_position"] == 120, "not named, so not reverted to what the client saw"
    assert base is cfg.state["current"], "the diff is against the unit as it is now"


def test_a_dict_merges_and_a_list_or_none_replaces(cfg):
    cfg.patch_unit({"focuser": {"offset": 5}}, unit_name="mast01")

    assert cfg.saved[0][0]["focuser"] == {"known_as_good_position": 100, "offset": 5}


def test_a_new_key_in_a_free_form_dict_is_kept(cfg):
    cfg.patch_unit({"acquisition": {"rois": {"fcu_v3": {"x": 1}}}}, unit_name="mast01")

    assert cfg.saved[0][0]["acquisition"]["rois"] == {"fcu_v3": {"x": 1}}


def test_the_patch_is_not_changed(cfg):
    patch = {"mount": {"speed": 2}}

    cfg.patch_unit(patch, unit_name="mast01")

    assert patch == {"mount": {"speed": 2}}


@pytest.mark.parametrize("patch", [{"name": "mast02"}, {"in_maintenance": True}])
def test_name_and_the_maintenance_flag_cannot_be_patched(cfg, patch):
    with pytest.raises(ConfigError, match="cannot be patched"):
        cfg.patch_unit(patch, unit_name="mast01")
    assert cfg.saved == []


def test_a_field_the_unit_does_not_have_is_an_error_not_a_no_op(cfg):
    with pytest.raises(ConfigError, match=r"'mount\.speeed' is not a field"):
        cfg.patch_unit({"mount": {"speeed": 2}}, unit_name="mast01")
    assert cfg.saved == []


def test_an_invalid_value_writes_nothing(cfg):
    with pytest.raises(ConfigError, match=r"not valid: mount\.speed"):
        cfg.patch_unit({"mount": {"speed": "fast"}}, unit_name="mast01")
    assert cfg.saved == []


def test_a_patch_that_is_not_an_object_is_refused(cfg):
    with pytest.raises(ConfigError, match="JSON object"):
        cfg.patch_unit([("mount", 1)], unit_name="mast01")  # type: ignore[arg-type]


def test_a_unit_with_no_configuration_is_an_error(cfg):
    cfg.state["current"] = None

    with pytest.raises(ConfigError, match="nothing to patch"):
        cfg.patch_unit({"mount": {"speed": 2}}, unit_name="mast01")
