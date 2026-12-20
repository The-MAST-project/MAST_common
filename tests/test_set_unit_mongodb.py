"""`set_unit` against a real MongoDB: what `$set` and `$unset` actually do to a stored document.

The fake source in `test_set_unit_changes.py` records the operations; only a server shows what they
*do* -- that `$set` of a dotted path leaves its siblings alone, that `$unset` removes, that an
upsert creates. This is the check MAST_common#143 and #234 ask for.

Skipped unless both are set:

- ``MAST_TEST_MONGO_URI``: a throwaway server, e.g. ``mongodb://localhost:27117`` (a replica set;
  ``docker run -p 27117:27117 mongo:8 mongod --replSet rs0 --port 27117``, then ``rs.initiate``).
- ``MAST_CONFIG_DB_REPO``: a checkout of MAST_config_db, whose ``backup/<collection>/<collection>-latest.ndjson``
  seeds a database created for the test and dropped after it.
"""

import copy
import os
import pathlib
import uuid

import pytest

from common.config import Config
from tests.test_config_watch import _FakeLocal

URI = os.environ.get("MAST_TEST_MONGO_URI")
REPO = os.environ.get("MAST_CONFIG_DB_REPO")

pytestmark = pytest.mark.skipif(not (URI and REPO), reason="MAST_TEST_MONGO_URI and MAST_CONFIG_DB_REPO not set")

UNIT = "mast01"
#: Keys under written sections that a running `UnitConfig` does not model (#234, from mast01).
UNMODELED = {"phd2": {"night_build_only": {"x": 1}}, "mount": {"stam": "stam"}}


@pytest.fixture
def db():
    from bson import json_util
    from pymongo import MongoClient

    client = MongoClient(URI, directConnection=True, serverSelectionTimeoutMS=3000)
    name = f"setunit_test_{uuid.uuid4().hex[:8]}"
    database = client[name]
    for folder in sorted((pathlib.Path(REPO) / "backup").iterdir()):
        latest = folder / f"{folder.name}-latest.ndjson"
        docs = [json_util.loads(line) for line in latest.read_text().splitlines() if line.strip()] if latest.exists() else []
        if docs:
            database[folder.name].insert_many(docs)
    yield database
    client.drop_database(name)
    client.close()


@pytest.fixture
def cfg(db, monkeypatch):
    from common.config import REQUIRED_COLLECTIONS
    from common.config._source import MongoConfigSource

    source = MongoConfigSource(lambda: db, URI, db.name)
    Config._reset_for_tests(source.read_all((*REQUIRED_COLLECTIONS, "safety")))
    cfg = object.__new__(Config)
    cfg.source = source
    cfg.local = _FakeLocal("/tmp")
    cfg.local.site = "ns"
    monkeypatch.setattr(cfg, "_verify_unit_site_membership", lambda *a, **k: True)
    monkeypatch.setattr(cfg, "site_name_from_unit_name", lambda *a, **k: "ns")
    yield cfg
    Config._reset_for_tests()


def stored(db):
    return db.units.find_one({"name": UNIT}, {"_id": False})


def test_one_changed_field_changes_one_path_and_unmodeled_keys_survive(cfg, db):
    db.units.update_one({"name": UNIT}, {"$set": {f"{k}.{kk}": vv for k, v in UNMODELED.items() for kk, vv in v.items()}})
    cfg._reload(["units"])
    before = stored(db)

    def save(unit):
        unit.focuser.known_as_good_position = (unit.focuser.known_as_good_position or 0) + 7

    cfg.update_unit(save, unit_name=UNIT)

    after = stored(db)
    expected = copy.deepcopy(before)
    expected.setdefault("focuser", {})["known_as_good_position"] = cfg.get_unit(
        unit_name=UNIT
    ).focuser.known_as_good_position
    assert after == expected, "only focuser.known_as_good_position may differ"
    assert after["phd2"]["night_build_only"] == {"x": 1}
    assert after["mount"]["stam"] == "stam"


def test_a_save_that_changes_nothing_leaves_the_document_untouched(cfg, db):
    before = stored(db)

    cfg.update_unit(lambda unit: None, unit_name=UNIT)

    assert stored(db) == before


def test_reverting_an_override_to_commons_value_removes_the_key(cfg, db):
    common = db.units.find_one({"name": "common"})
    common_position = common["focuser"]["known_as_good_position"]
    cfg.update_unit(lambda u: setattr(u.focuser, "known_as_good_position", common_position + 5), unit_name=UNIT)
    assert stored(db)["focuser"]["known_as_good_position"] == common_position + 5

    cfg.update_unit(lambda u: setattr(u.focuser, "known_as_good_position", common_position), unit_name=UNIT)

    assert "known_as_good_position" not in stored(db).get("focuser", {})
    assert cfg.get_unit(unit_name=UNIT).focuser.known_as_good_position == common_position


def _a_scalar_common_holds_and_the_unit_does_not(db):
    """(dotted path, value) of a leaf in `common` that mast01's own document has no say in."""
    from common.deep import ABSENT, deep_dict_get

    unit = stored(db)

    def leaves(node, prefix=""):
        for key, value in node.items():
            if isinstance(value, dict):
                yield from leaves(value, f"{prefix}{key}.")
            elif isinstance(value, int | float) and not isinstance(value, bool):
                yield f"{prefix}{key}", value

    common = db.units.find_one({"name": "common"}, {"_id": False})
    return next((p, v) for p, v in leaves(common) if p != "name" and deep_dict_get(unit, p) is ABSENT)


def test_a_stale_base_does_not_revert_a_later_common_edit(cfg, db):
    """The caller read the unit, `common` then changed, and the caller saves an unrelated field."""
    from common.deep import deep_dict_get

    path, value = _a_scalar_common_holds_and_the_unit_does_not(db)
    read = cfg.get_unit(unit_name=UNIT)
    db.units.update_one({"name": "common"}, {"$set": {path: value + 1}})
    cfg._reload(["units"])
    before = stored(db)
    draft = read.model_copy(deep=True)
    draft.seconds_to_autostartup = (draft.seconds_to_autostartup or 0) + 1

    cfg.set_unit(unit_name=UNIT, unit_conf=draft, base=read)

    after = stored(db)
    assert deep_dict_get(after, path) is deep_dict_get({}, "x"), f"common's new {path} must not be pinned into the unit"
    assert after["seconds_to_autostartup"] == draft.seconds_to_autostartup
    assert {k: v for k, v in after.items() if k != "seconds_to_autostartup"} == {
        k: v for k, v in before.items() if k != "seconds_to_autostartup"
    }


def test_nothing_is_written_for_a_model_default_common_omits(cfg, db):
    """#143 D1: a defaulted field is on both sides of the diff and never frozen into the unit."""
    before_keys = set(stored(db))
    before_phd2 = stored(db).get("phd2")

    cfg.update_unit(lambda u: setattr(u, "seconds_to_autostartup", (u.seconds_to_autostartup or 0) + 1), unit_name=UNIT)

    after = stored(db)
    assert set(after) == before_keys
    assert after.get("phd2") == before_phd2, "a section the save did not touch is not rewritten"


def test_an_invalid_value_is_refused_and_nothing_is_written(cfg, db):
    """#219: no model validates assignment, so a bad value survives `model_dump()`; the write refuses it."""
    from common.config.local import ConfigError

    before = stored(db)

    def bad(unit):
        unit.focuser.known_as_good_position = "sixty"  # an int field

    with pytest.raises(ConfigError, match=r"would not be valid.*known_as_good_position"):
        cfg.update_unit(bad, unit_name=UNIT)

    assert stored(db) == before
    assert cfg.get_unit(unit_name=UNIT) is not None, "the unit still loads"


def test_a_valid_save_is_not_refused_by_the_validation(cfg, db):
    cfg.update_unit(lambda u: setattr(u.focuser, "known_as_good_position", 4242), unit_name=UNIT)

    assert stored(db)["focuser"]["known_as_good_position"] == 4242
