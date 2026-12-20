"""The per-unit `in_maintenance` flag against a real MongoDB (same switches and seed as `test_set_unit_mongodb.py`)."""

import pytest

from common.config.migrate_maintenance import run
from tests.test_set_unit_mongodb import REPO, URI, cfg, db, stored  # noqa: F401  (the seeded fixtures)

pytestmark = pytest.mark.skipif(not (URI and REPO), reason="MAST_TEST_MONGO_URI and MAST_CONFIG_DB_REPO not set")


def test_a_toggle_round_trips_and_touches_only_that_field(cfg, db):  # noqa: F811
    before = stored(db)

    cfg.set_in_maintenance("mast01", True)

    assert stored(db) == {**before, "in_maintenance": True}
    assert "mast01" in cfg.units_in_maintenance("ns")

    cfg.set_in_maintenance("mast01", False)

    assert stored(db) == before, "cleared, the key is gone and the document is as it was"
    assert "mast01" not in cfg.units_in_maintenance("ns")


def test_a_save_from_a_stale_copy_does_not_undo_a_toggle(cfg, db):  # noqa: F811
    read = cfg.get_unit(unit_name="mast01")
    cfg.set_in_maintenance("mast01", True)
    draft = read.model_copy(deep=True)
    draft.seconds_to_autostartup = (draft.seconds_to_autostartup or 0) + 1

    cfg.set_unit(unit_name="mast01", unit_conf=draft, base=read)

    assert stored(db)["in_maintenance"] is True
    assert stored(db)["seconds_to_autostartup"] == draft.seconds_to_autostartup
    assert cfg.get_unit(unit_name="mast01").in_maintenance is True


def test_the_migration_moves_the_list_to_the_units(db, tmp_path):  # noqa: F811
    db.sites.update_one({"name": "ns"}, {"$set": {"units_in_maintenance": ["mast02", "4", "mast99"]}})
    before_units = {d["name"]: d for d in db.units.find({})}

    assert run(db, apply=False, backup_dir=None, out=lambda *_: None) == 0
    assert db.sites.find_one({"name": "ns"})["units_in_maintenance"], "a dry run writes nothing"

    assert run(db, apply=True, backup_dir=tmp_path, out=lambda *_: None) == 0

    flagged = {d["name"] for d in db.units.find({"in_maintenance": True})}
    assert flagged == {"mast02", "mast04", "mast99"}
    assert "units_in_maintenance" not in db.sites.find_one({"name": "ns"})
    assert db.units.find_one({"name": "common"})["in_maintenance"] is False
    for name in ("mast02", "mast04"):
        after = db.units.find_one({"name": name})
        assert {k: v for k, v in after.items() if k != "in_maintenance"} == {
            k: v for k, v in before_units[name].items() if k != "in_maintenance"
        }, "nothing else about the unit changed"
    assert len(list(tmp_path.glob("sites-before-maintenance-migration-*"))) == 1
    assert len(list(tmp_path.glob("units-before-maintenance-migration-*"))) == 1


def test_the_migration_is_idempotent_and_refuses_apply_without_a_backup(db, tmp_path):  # noqa: F811
    db.sites.update_one({"name": "ns"}, {"$set": {"units_in_maintenance": ["mast02"]}})

    with pytest.raises(SystemExit, match="backup-dir"):
        run(db, apply=True, backup_dir=None, out=lambda *_: None)
    assert run(db, apply=True, backup_dir=tmp_path, out=lambda *_: None) == 0
    snapshot = list(db.units.find({})), list(db.sites.find({}))

    lines: list[str] = []
    assert run(db, apply=True, backup_dir=tmp_path, out=lines.append) == 0

    assert (list(db.units.find({})), list(db.sites.find({}))) == snapshot
    assert "no site lists units_in_maintenance" in lines[0]


def test_nobody_leaves_maintenance_between_deploy_and_migration(cfg, db):  # noqa: F811
    """The code is deployed first: a unit listed only in the site's old list is still in maintenance."""
    db.sites.update_one({"name": "ns"}, {"$set": {"units_in_maintenance": ["mast03"]}})
    cfg._reload(["sites"])

    assert "mast03" in cfg.units_in_maintenance("ns")
