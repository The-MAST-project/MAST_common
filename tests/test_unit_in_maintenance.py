"""A unit's own `in_maintenance` flag replaces the site's `units_in_maintenance` list."""

import pytest

from common.config import Config
from common.config._unit_write import plan_unit_write
from common.config.local import ConfigError
from tests.test_config_watch import FakeConfigSource, make_config

SITE = {
    "name": "ns",
    "project": "mast",
    "controller_host": "mast-ns-control",
    "spec_host": "mast-ns-spec",
    "unit_ids": ["01", "02", "03"],
}


def config(units, *, site=None, source=None):
    return make_config(
        source,
        collections={
            "sites": [site or SITE],
            "services": [{"name": "control", "port": 8002}],
            "specs": [{"marker": 1}],
            "units": units,
            "safety": [],
        },
    )


def in_maintenance(cfg, site="ns"):
    return next(s for s in cfg.get_sites() if s.name == site).units_in_maintenance


def test_the_site_lists_the_units_that_carry_the_flag():
    cfg = config([{"name": "common"}, {"name": "mast01"}, {"name": "mast02", "in_maintenance": True}])

    assert in_maintenance(cfg) == ["mast02"]
    assert cfg.units_in_maintenance("ns") == ["mast02"]


def test_commons_value_is_the_default_for_a_unit_without_the_flag():
    cfg = config(
        [{"name": "common", "in_maintenance": True}, {"name": "mast01", "in_maintenance": False}, {"name": "mast02"}]
    )

    assert in_maintenance(cfg) == ["mast02", "mast03"], "mast03 has no document at all: it is common's"


def test_only_a_true_flag_counts():
    cfg = config([{"name": "common"}, {"name": "mast01", "in_maintenance": "yes"}, {"name": "mast02", "in_maintenance": 1}])

    assert in_maintenance(cfg) == []


def test_a_flag_on_a_unit_the_site_does_not_have_is_ignored():
    cfg = config([{"name": "common"}, {"name": "mast09", "in_maintenance": True}])

    assert in_maintenance(cfg) == []


def test_a_list_still_stored_in_the_site_is_honoured_until_migrated():
    cfg = config(
        [{"name": "common"}, {"name": "mast02", "in_maintenance": True}], site={**SITE, "units_in_maintenance": ["1", "03"]}
    )

    assert in_maintenance(cfg) == ["mast01", "mast02", "mast03"], "a union: deploying ahead of the migration releases nobody"


def test_a_change_of_a_unit_reaches_the_cached_sites():
    cfg = config([{"name": "common"}, {"name": "mast01"}])
    assert in_maintenance(cfg) == []

    cfg._publish({"units": [{"name": "common"}, {"name": "mast01", "in_maintenance": True}]})

    assert in_maintenance(cfg) == ["mast01"]


def test_an_unknown_site_is_an_error():
    cfg = config([{"name": "common"}])

    with pytest.raises(ConfigError, match="no site named 'nowhere'"):
        cfg.units_in_maintenance("nowhere")


# --------------------------- set_in_maintenance ---------------------------


def test_setting_it_is_one_targeted_write_of_that_field():
    source = FakeConfigSource()
    cfg = config([{"name": "common"}, {"name": "mast01"}], source=source)

    cfg.set_in_maintenance("mast01", True)

    assert source.written == [("mast01", {"in_maintenance": True}, [])]


def test_clearing_it_removes_the_key_so_the_unit_follows_common_again():
    source = FakeConfigSource()
    cfg = config([{"name": "common"}, {"name": "mast01", "in_maintenance": True}], source=source)

    cfg.set_in_maintenance("MAST01", False)

    assert source.written == [("mast01", {}, ["in_maintenance"])]


def test_clearing_it_where_common_says_true_is_an_explicit_false():
    source = FakeConfigSource()
    cfg = config([{"name": "common", "in_maintenance": True}, {"name": "mast01"}], source=source)

    cfg.set_in_maintenance("mast01", False)

    assert source.written == [("mast01", {"in_maintenance": False}, [])]


def test_a_unit_in_no_site_is_refused():
    source = FakeConfigSource()
    cfg = config([{"name": "common"}], source=source)

    with pytest.raises(ConfigError, match="in no site"):
        cfg.set_in_maintenance("mast99", True)

    assert source.written == []


def test_a_degraded_configuration_refuses_it():
    source = FakeConfigSource()
    cfg = config([{"name": "common"}, {"name": "mast01"}], source=source)
    cfg.__class__.degraded = property(lambda self: True)
    cfg.__class__.degraded_reason = property(lambda self: "no database")
    try:
        with pytest.raises(ConfigError, match="degraded"):
            cfg.set_in_maintenance("mast01", True)
    finally:
        del cfg.__class__.degraded
        del cfg.__class__.degraded_reason
    assert source.written == []


# --------------------------- set_unit never touches it ---------------------------


def test_a_whole_document_save_never_writes_the_flag():
    """A stale form or an `update_unit` that read the flag a minute ago must not undo an operator's toggle."""
    before = {"name": "mast01", "in_maintenance": False, "mount": {"speed": 1}}
    after = {"name": "mast01", "in_maintenance": True, "mount": {"speed": 2}}

    assert plan_unit_write(before, after, {"name": "common"}, unit_name="mast01") == ({"mount.speed": 2}, [])


def test_the_config_class_is_the_one_under_test():
    assert isinstance(config([{"name": "common"}]), Config)
