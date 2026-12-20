"""`set_unit` writes the places that changed, and nothing around them (MAST_common#143, #234).

Offline. The planning is a pure function over three dicts; `set_unit` itself is driven with a
fake source and stand-in models, since all it asks of a configuration is `model_dump()`.
"""

from types import SimpleNamespace

import pytest

from common.config import Config
from common.config._unit_write import apply_changes, plan_unit_write, validate_unit_document
from common.config.local import ConfigError
from common.deep import REMOVED, deep_dict_changes
from tests.test_config_watch import FakeConfigSource, make_config

COMMON = {"name": "common", "mount": {"speed": 1}, "focuser": {"known_as_good_position": 100}, "phd2": {"x": 1}}


# --------------------------- deep_dict_changes ---------------------------


def test_nothing_changed_is_no_entries():
    assert deep_dict_changes({"a": {"b": 1}}, {"a": {"b": 1}}) == {}


def test_one_leaf_is_one_dotted_path():
    assert deep_dict_changes({"a": {"b": 1, "c": 2}}, {"a": {"b": 1, "c": 3}}) == {"a.c": 3}


def test_a_change_to_none_is_a_change():  # #143 D3
    assert deep_dict_changes({"a": {"x": 5}}, {"a": {"x": None}}) == {"a.x": None}


def test_falsy_values_are_changes():  # #143 E1
    assert deep_dict_changes({"a": {"enabled": True, "n": 3}}, {"a": {"enabled": False, "n": 0}}) == {
        "a.enabled": False,
        "a.n": 0,
    }


def test_a_list_is_one_value_whatever_changed_in_it():  # #143 D4
    assert deep_dict_changes({"l": [1, 2]}, {"l": [1, 5]}) == {"l": [1, 5]}
    assert deep_dict_changes({"l": [1, 2, 3]}, {"l": [1, 2]}) == {"l": [1, 2]}


def test_a_kind_change_is_emitted_whole():
    assert deep_dict_changes({"a": None}, {"a": {"b": 1}}) == {"a": {"b": 1}}
    assert deep_dict_changes({"a": {"b": 1}}, {"a": None}) == {"a": None}


def test_a_dropped_key_is_marked_removed():
    assert deep_dict_changes({"a": {"b": 1, "c": 2}}, {"a": {"b": 1}}) == {"a.c": REMOVED}


def test_a_key_that_cannot_be_a_path_segment_is_emitted_with_its_parent():
    assert deep_dict_changes({"p": {"1.5": 1, "z": 1}}, {"p": {"1.5": 2, "z": 1}}) == {"p": {"1.5": 2, "z": 1}}
    assert deep_dict_changes({"p": {"$x": 1}}, {"p": {"$x": 1}}) == {}


# --------------------------- plan_unit_write ---------------------------


def plan(before, after, common=COMMON):
    return plan_unit_write(before, after, common, unit_name="mast01")


def test_only_the_changed_field_is_written():
    before = {"name": "mast01", "mount": {"speed": 1}, "focuser": {"known_as_good_position": 100}}
    after = {"name": "mast01", "mount": {"speed": 1}, "focuser": {"known_as_good_position": 90}}
    assert plan(before, after) == ({"focuser.known_as_good_position": 90}, [])


def test_a_save_that_changes_nothing_writes_nothing():
    doc = {"name": "mast01", "mount": {"speed": 1}}
    assert plan(doc, dict(doc)) == ({}, [])


def test_a_stale_common_is_not_copied_into_the_unit():  # #143 S3
    """The caller read `mount.speed` as 1 and common has since become 2: speed is untouched."""
    common = {**COMMON, "mount": {"speed": 2}}
    before = {"name": "mast01", "mount": {"speed": 1}, "focuser": {"known_as_good_position": 100}}
    after = {"name": "mast01", "mount": {"speed": 1}, "focuser": {"known_as_good_position": 90}}
    assert plan(before, after, common) == ({"focuser.known_as_good_position": 90}, [])


def test_setting_a_field_back_to_commons_value_removes_the_override():  # #143 W1
    before = {"name": "mast01", "focuser": {"known_as_good_position": 90}}
    after = {"name": "mast01", "focuser": {"known_as_good_position": 100}}
    assert plan(before, after) == ({}, ["focuser.known_as_good_position"])


def test_a_value_common_does_not_hold_is_always_set():
    assert plan({"a": {"x": 0}}, {"a": {"x": 1}}) == ({"a.x": 1}, [])


def test_a_dropped_key_is_unset():
    assert plan({"a": {"x": 0, "y": 1}}, {"a": {"x": 0}}) == ({}, ["a.y"])


def test_the_document_name_is_never_a_change():
    assert plan({"name": "mast01"}, {"name": "other"}) == ({}, [])


# --------------------------- set_unit ---------------------------


def model(doc):
    return SimpleNamespace(model_dump=lambda: {k: (dict(v) if isinstance(v, dict) else v) for k, v in doc.items()})


@pytest.fixture
def cfg(monkeypatch):
    cfg = make_config(
        collections={
            "sites": [{"name": "ns", "project": "mast", "controller_host": "c", "spec_host": "s", "unit_ids": ["01"]}],
            "services": [{"name": "control", "port": 8002}],
            "specs": [{"marker": 1}],
            "units": [COMMON, {"name": "mast01", "mount": {"speed": 5}}],
            "safety": [],
        }
    )
    monkeypatch.setattr(cfg, "_verify_unit_site_membership", lambda *a, **k: True)
    monkeypatch.setattr(cfg, "site_name_from_unit_name", lambda *a, **k: "ns")
    monkeypatch.setattr(cfg, "_reload", lambda names: None)
    # These tests stand in for the models; validation is exercised below and against the real ones.
    monkeypatch.setattr(Config, "_validate_unit_document", staticmethod(lambda *a, **k: None))
    return cfg


def test_set_unit_writes_the_changed_path_only(cfg, monkeypatch):
    stored = {"name": "mast01", "mount": {"speed": 5}, "focuser": {"known_as_good_position": 100}, "phd2": {"x": 1}}
    monkeypatch.setattr(cfg, "get_unit", lambda *a, **k: model(stored))
    after = {**stored, "focuser": {"known_as_good_position": 90}}

    cfg.set_unit(unit_name="mast01", unit_conf=model(after))

    assert cfg.source.written == [("mast01", {"focuser.known_as_good_position": 90}, [])]


def test_set_unit_with_no_change_does_not_write(cfg, monkeypatch):
    stored = {"name": "mast01", "mount": {"speed": 5}}
    monkeypatch.setattr(cfg, "get_unit", lambda *a, **k: model(stored))

    cfg.set_unit(unit_name="mast01", unit_conf=model(dict(stored)))

    assert cfg.source.written == []


def test_a_falsy_only_change_is_written(cfg, monkeypatch):  # #143 E1
    stored = {"name": "mast01", "a": {"enabled": True}}
    monkeypatch.setattr(cfg, "get_unit", lambda *a, **k: model(stored))

    cfg.set_unit(unit_name="mast01", unit_conf=model({"name": "mast01", "a": {"enabled": False}}))

    assert cfg.source.written == [("mast01", {"a.enabled": False}, [])]


def test_an_explicit_base_is_what_the_save_is_compared_with(cfg, monkeypatch):
    """The caller read speed=5; the snapshot has since moved. The save is diffed against what was read."""
    monkeypatch.setattr(cfg, "get_unit", lambda *a, **k: model({"name": "mast01", "mount": {"speed": 9}}))
    read = model({"name": "mast01", "mount": {"speed": 5}})
    edited = model({"name": "mast01", "mount": {"speed": 5}, "focuser": {"known_as_good_position": 90}})

    cfg.set_unit(unit_name="mast01", unit_conf=edited, base=read)

    assert cfg.source.written == [("mast01", {"focuser.known_as_good_position": 90}, [])]


def test_the_shared_object_edited_in_place_is_refused(cfg, monkeypatch):
    shared = model({"name": "mast01", "mount": {"speed": 5}})
    monkeypatch.setattr(cfg, "get_unit", lambda *a, **k: shared)

    with pytest.raises(ConfigError, match="shared configuration object"):
        cfg.set_unit(unit_name="mast01", unit_conf=shared)

    assert cfg.source.written == []


def test_update_unit_diffs_the_draft_against_what_it_read(cfg, monkeypatch):
    stored = {"name": "mast01", "mount": {"speed": 5}, "focuser": {"known_as_good_position": 100}}

    class Conf:
        def __init__(self, doc):
            self.doc = doc

        def model_dump(self):
            return {k: dict(v) if isinstance(v, dict) else v for k, v in self.doc.items()}

        def model_copy(self, deep=False):
            return Conf({k: dict(v) if isinstance(v, dict) else v for k, v in self.doc.items()})

    monkeypatch.setattr(cfg, "get_unit", lambda *a, **k: Conf(stored))

    def save(unit):
        unit.doc["focuser"]["known_as_good_position"] = 90

    cfg.update_unit(save, unit_name="mast01")

    assert cfg.source.written == [("mast01", {"focuser.known_as_good_position": 90}, [])]


def test_the_fake_source_is_the_one_the_config_uses(cfg):
    assert isinstance(cfg.source, FakeConfigSource)
    assert isinstance(cfg, Config)


def test_an_added_dict_is_written_leaf_by_leaf():
    assert deep_dict_changes({}, {"a": {"b": 1, "c": {"d": 2}}}) == {"a.b": 1, "a.c.d": 2}
    assert deep_dict_changes({}, {"a": {}}) == {"a": {}}


# --------------------------- apply_changes and validation ---------------------------


def test_apply_changes_follows_mongodbs_rules_and_leaves_the_original_alone():
    stored = {"name": "u", "a": {"x": 1, "y": 2}, "scalar": 5}
    original = {"name": "u", "a": {"x": 1, "y": 2}, "scalar": 5}

    result = apply_changes(stored, {"a.x": 9, "b.c.d": 1, "scalar.inner": 2}, ["a.y", "not.there", "a.also.not"])

    assert result == {"name": "u", "a": {"x": 9}, "scalar": {"inner": 2}, "b": {"c": {"d": 1}}}
    assert stored == original


def test_validation_is_of_the_unit_over_common(monkeypatch):
    from pydantic import BaseModel

    class Model(BaseModel):
        name: str
        timeout: int
        power_switch: dict

    monkeypatch.setattr("common.config.unit.UnitConfig", Model)
    common = {"name": "common", "timeout": 5, "power_switch": {"network": {"host": "auto"}}}

    validate_unit_document(common, {"name": "mast01"}, unit_name="mast01")  # common alone is enough
    validate_unit_document(common, {"timeout": 9}, unit_name="mast01")

    with pytest.raises(ConfigError, match=r"unit 'mast01'.*nothing written.*timeout"):
        validate_unit_document(common, {"timeout": "sixty"}, unit_name="mast01")


def test_validation_does_no_dns_for_an_auto_power_switch(monkeypatch):
    seen = {}

    class Model:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    monkeypatch.setattr("common.config.unit.UnitConfig", Model)

    validate_unit_document({"power_switch": {"network": {"host": "auto"}}}, {}, unit_name="mast01")

    assert seen["power_switch"]["network"]["host"] != "auto"


def test_set_unit_refuses_an_invalid_document_and_writes_nothing(cfg, monkeypatch):
    stored = {"name": "mast01", "mount": {"speed": 5}}
    monkeypatch.setattr(cfg, "get_unit", lambda *a, **k: model(stored))

    def refuse(common, document, unit_name):
        raise ConfigError(f"would not be valid: {document}")

    monkeypatch.setattr(Config, "_validate_unit_document", staticmethod(refuse))

    with pytest.raises(ConfigError, match=r"focuser.*90|90.*focuser"):
        cfg.set_unit(unit_name="mast01", unit_conf=model({**stored, "focuser": {"known_as_good_position": 90}}))

    assert cfg.source.written == []


def test_a_save_that_changes_nothing_is_not_validated(cfg, monkeypatch):
    """No write, no check: a unit already invalid for some other reason can still be asked to save nothing."""
    stored = {"name": "mast01", "mount": {"speed": 5}}
    monkeypatch.setattr(cfg, "get_unit", lambda *a, **k: model(stored))
    monkeypatch.setattr(Config, "_validate_unit_document", staticmethod(lambda *a: pytest.fail("validated")))

    cfg.set_unit(unit_name="mast01", unit_conf=model(dict(stored)))
