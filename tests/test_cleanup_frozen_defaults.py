"""The cleanup of what the old `set_unit` froze into `mast.units` (MAST_common#143), against a real MongoDB.

Same switches and seed as `test_set_unit_mongodb.py`; skipped without them.
"""

import pytest

from common.config._unit_write import effective_unit
from common.config.cleanup_frozen_defaults import plan_unit, read_units, run
from common.deep import deep_dict_get
from tests.test_set_unit_mongodb import REPO, URI, db  # noqa: F401  (the seeded-database fixture)

pytestmark = pytest.mark.skipif(not (URI and REPO), reason="MAST_TEST_MONGO_URI and MAST_CONFIG_DB_REPO not set")

D1 = ["phd2.limit_frame", "autofocus.rois", "imager.roi", "calibration.stage"]


def effective(db):  # noqa: F811
    common, docs = read_units(db.units)
    return {
        d["name"]: effective_unit(common, {k: v for k, v in d.items() if k != "_id"}, unit_name=d["name"]).model_dump()
        for d in docs
    }


def freeze_defaults(db):  # noqa: F811
    """What the old save left in a unit: the model's defaults, written as the unit's own."""
    db.units.update_one(
        {"name": "mast03"},
        {
            "$set": {
                "imager.roi": None,
                "autofocus.rois": None,
                "phd2.limit_frame": {"mode": "derived", "x": 0, "y": 0, "width": 0, "height": 0},
            }
        },
    )


def test_a_dry_run_writes_nothing(db, tmp_path):  # noqa: F811
    freeze_defaults(db)
    before = list(db.units.find({}))

    assert run(db.units, apply=False, backup_dir=None, only_paths=D1, out=lambda *_: None) == 0

    assert list(db.units.find({})) == before


def test_apply_removes_the_frozen_defaults_and_nothing_a_unit_reads_changes(db, tmp_path):  # noqa: F811
    freeze_defaults(db)
    before_effective = effective(db)
    before_docs = {d["name"]: d for d in db.units.find({})}

    failures = run(db.units, apply=True, backup_dir=tmp_path, only_paths=D1, out=lambda *_: None)

    assert failures == 0
    assert effective(db) == before_effective, "every unit must read exactly what it read"
    mast03 = db.units.find_one({"name": "mast03"})
    for path in ("imager.roi", "autofocus.rois"):
        section, key = path.split(".")
        assert key not in mast03.get(section, {})
    assert "limit_frame" not in mast03.get("phd2", {})
    # What is not frozen is untouched: a deliberate value, a key the model does not know.
    assert mast03.get("mount", {}).get("stam") == before_docs["mast03"].get("mount", {}).get("stam")
    assert mast03["focuser"] == before_docs["mast03"]["focuser"]
    dump = next(tmp_path.glob("units-before-cleanup-*.ndjson"))
    assert len(dump.read_text().splitlines()) == len(before_docs)


def test_apply_without_a_backup_directory_is_refused(db):  # noqa: F811
    freeze_defaults(db)
    before = list(db.units.find({}))

    with pytest.raises(SystemExit, match="backup-dir"):
        run(db.units, apply=True, backup_dir=None, only_paths=D1, out=lambda *_: None)

    assert list(db.units.find({})) == before


def test_unmodeled_keys_and_deliberate_values_are_never_proposed(db):  # noqa: F811
    common, docs = read_units(db.units)
    db.units.update_one(
        {"name": "mast03"}, {"$set": {"phd2.night_build_only": {"x": 1}, "focuser.known_as_good_position": 31337}}
    )
    doc = {k: v for k, v in db.units.find_one({"name": "mast03"}).items() if k != "_id"}

    plan = plan_unit(common, doc)  # all paths, not only D1

    assert "phd2.night_build_only" not in plan.removable
    assert not any(p.startswith("phd2.night_build_only") for p in plan.removable)
    assert "focuser.known_as_good_position" not in plan.removable
    assert "mount.stam" not in plan.removable, "a key the model does not carry reads nothing, and may be wanted elsewhere"


def test_a_unit_edited_after_it_was_read_is_skipped_not_overwritten(db, tmp_path):  # noqa: F811
    freeze_defaults(db)

    class Racing:
        """The collection, with `phd2.limit_frame` edited by someone else just before the first write."""

        def __init__(self, collection):
            self._collection = collection
            self.raced = None  # (the document's _id, the path edited)

        def __getattr__(self, name):
            return getattr(self._collection, name)

        def update_one(self, match, update, *args, **kwargs):
            if self.raced is None:
                path = next(key for key in match if key != "_id")  # a path the write is about to match on
                self._collection.update_one({"_id": match["_id"]}, {"$set": {path: {"edited": "meanwhile"}}})
                self.raced = (match["_id"], path)
            return self._collection.update_one(match, update, *args, **kwargs)

    lines: list[str] = []
    racing = Racing(db.units)
    failures = run(racing, apply=True, backup_dir=tmp_path, only_paths=D1, out=lines.append)

    assert failures >= 1
    assert any("changed since it was read" in line for line in lines)
    doc_id, path = racing.raced
    assert deep_dict_get(db.units.find_one({"_id": doc_id}), path) == {"edited": "meanwhile"}, "the edit was overwritten"
