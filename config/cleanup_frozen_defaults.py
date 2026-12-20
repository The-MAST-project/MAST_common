"""Remove what the old `set_unit` froze into `mast.units` (MAST_common#143, D1 and W2).

The old save wrote the unit's difference from the *raw* `common` document, so a field `common` omits
and the model defaults read as a per-unit difference and was stored in the unit: `phd2.limit_frame`
as `{"mode": "derived", "x": 0, ...}`, `autofocus.rois`, `imager.roi` and `calibration.stage` as
`null`. A stored value outranks `common`, so a value later set in `common` never reaches that unit,
and a stored `null` over a dict in `common` blocks the whole section. The path-writing `set_unit`
neither writes nor removes them; this does.

A stored path is removed only when all three hold:

1. `common` does not hold the path at all (a path `common` holds is an override, deliberate or not,
   and is not this script's to judge);
2. the model knows the path, and what it reads there is exactly what is stored. A key the running
   model does not carry (`mount.stam`, the night-build `phd2.*` keys) reads nothing, so removing it
   would change nothing the model sees -- and lose it for the code that does use it;
3. building the unit's `UnitConfig` from `common` and the document with the path removed gives
   exactly the `UnitConfig` the document gives as stored.

So a deliberate value that differs from the model default is kept, and so is a stored key the model
does not know. Larger subtrees are tried first: a whole `phd2.limit_frame` goes, or its children are
tried one by one.

What counts as frozen is *equal to the model default*, which cannot tell a frozen default from a
value someone pinned that happens to equal it. For a first pass, name what #143 lists with `--path`
(`phd2.limit_frame`, `autofocus.rois`, `imager.roi`, `calibration.stage`) and look at the rest in the
dry run before deciding about it.

    python -m common.config.cleanup_frozen_defaults --uri mongodb://host:27017 --database mast            # dry run
    python -m common.config.cleanup_frozen_defaults --uri ... --database mast --apply --backup-dir DIR    # write

Run it with `--apply` only once every unit runs the path-writing `set_unit`: older code writes the
frozen values straight back at its next save. `--apply` first dumps `units` to `--backup-dir`, and
refuses without one. Each unit is one `update_one` that matches only if the values being removed are
still what was read, so a concurrent edit makes that unit skip, not be overwritten.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bson import json_util
from pydantic import ValidationError
from pymongo import MongoClient

from common.config._unit_write import effective_unit
from common.deep import ABSENT, deep_dict_get

COMMON = "common"


@dataclass
class UnitPlan:
    name: str
    removable: dict[str, Any] = field(default_factory=dict)  # dotted path -> the stored value
    note: str = ""  # why nothing is proposed, when that is not simply "nothing frozen"


def _without(document: dict[str, Any], path: str) -> dict[str, Any]:
    """A copy of `document` with `path` removed."""
    import copy

    copy_ = copy.deepcopy(document)
    *parents, leaf = path.split(".")
    node = copy_
    for key in parents:
        node = node[key]
    del node[leaf]
    return copy_


def _allowed(path: str, only_paths: list[str] | None) -> bool:
    return only_paths is None or any(path == p or path.startswith(p + ".") for p in only_paths)


def plan_unit(common: dict[str, Any], document: dict[str, Any], only_paths: list[str] | None = None) -> UnitPlan:
    """The paths of `document` that can go without changing what the unit reads."""
    name = document["name"]
    plan = UnitPlan(name)
    try:
        before = effective_unit(common, document, unit_name=name).model_dump()
    except ValidationError as ex:
        plan.note = f"the document is not valid as stored, left alone: {ex.error_count()} problem(s)"
        return plan

    def walk(node: dict[str, Any], prefix: str, current: dict[str, Any]) -> None:
        for key in list(node):
            path = f"{prefix}{key}"
            if path == "name":
                continue
            value = node[key]
            modeled = deep_dict_get(before, path)
            if (
                deep_dict_get(common, path) is ABSENT
                and modeled is not ABSENT
                and modeled == value
                and _allowed(path, only_paths)
            ):
                try:
                    unchanged = effective_unit(common, _without(current, path), unit_name=name).model_dump() == before
                except ValidationError:
                    unchanged = False
                if unchanged:
                    plan.removable[path] = value
                    continue
            if isinstance(value, dict):
                walk(value, path + ".", current)

    walk(document, "", document)
    return plan


def read_units(units) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    docs = list(units.find({}))
    common = next((d for d in docs if d.get("name") == COMMON), None)
    if common is None:
        raise SystemExit("there is no 'common' unit document; refusing to guess what is frozen")
    return {k: v for k, v in common.items() if k != "_id"}, [d for d in docs if d.get("name") != COMMON]


def run(
    units,
    *,
    apply: bool,
    backup_dir: Path | None,
    only: set[str] | None = None,
    only_paths: list[str] | None = None,
    out=print,
) -> int:
    """Plan (and with `apply`, perform) the cleanup; the number of units that could not be cleaned."""
    common, docs = read_units(units)
    docs = [d for d in docs if only is None or d["name"] in only]
    plans = [(doc, plan_unit(common, {k: v for k, v in doc.items() if k != "_id"}, only_paths)) for doc in docs]

    for _doc, plan in sorted(plans, key=lambda p: p[1].name):
        if plan.note:
            out(f"{plan.name}: {plan.note}")
        elif not plan.removable:
            out(f"{plan.name}: nothing frozen")
        else:
            out(f"{plan.name}: {len(plan.removable)} path(s) can go:")
            for path, value in plan.removable.items():
                out(f"    {path} = {value!r}")
    if not apply:
        out("dry run: nothing written. --apply --backup-dir DIR to write.")
        return 0

    if backup_dir is None:
        raise SystemExit("--apply needs --backup-dir: the units are dumped there first")
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"units-before-cleanup-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.ndjson"
    backup.write_text("".join(json_util.dumps(d) + "\n" for d in units.find({})), encoding="utf-8")
    out(f"backed up units to {backup}")

    effective_before = {
        d["name"]: effective_unit(common, {k: v for k, v in d.items() if k != "_id"}, unit_name=d["name"]).model_dump()
        for d in docs
        if d["name"] in {p.name for _, p in plans if not p.note}
    }
    failures = 0
    for doc, plan in plans:
        if plan.note or not plan.removable:
            continue
        # Match only if the values being removed are still what was read: a concurrent edit skips this unit.
        match = {"_id": doc["_id"], **{path: value for path, value in plan.removable.items()}}
        result = units.update_one(match, {"$unset": dict.fromkeys(plan.removable, "")})
        if result.modified_count != 1:
            failures += 1
            out(f"{plan.name}: changed since it was read, left alone; run again")
        else:
            out(f"{plan.name}: removed {len(plan.removable)} path(s)")

    # Whatever happened, every unit must read exactly what it read before.
    common_after, docs_after = read_units(units)
    for doc in docs_after:
        name = doc["name"]
        if name not in effective_before:
            continue
        try:
            now = effective_unit(common_after, {k: v for k, v in doc.items() if k != "_id"}, unit_name=name).model_dump()
        except ValidationError:
            failures += 1
            out(f"{name}: NO LONGER VALID -- restore it from {backup}")
            continue
        if now != effective_before[name]:
            failures += 1
            out(f"{name}: READS DIFFERENTLY NOW -- restore it from {backup}, unless that was someone's edit")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--uri", required=True, help="MongoDB URI, e.g. mongodb://mast-ns-control:27017")
    parser.add_argument("--database", required=True)
    parser.add_argument("--unit", action="append", help="only this unit (repeatable); default: all")
    parser.add_argument("--path", action="append", help="only this dotted path or what is under it (repeatable)")
    parser.add_argument("--apply", action="store_true", help="write; without it, a dry run")
    parser.add_argument("--backup-dir", type=Path, help="where --apply dumps `units` first")
    args = parser.parse_args(argv)

    client = MongoClient(args.uri, serverSelectionTimeoutMS=5000)
    failures = run(
        client[args.database]["units"],
        apply=args.apply,
        backup_dir=args.backup_dir,
        only=set(args.unit) if args.unit else None,
        only_paths=args.path,
    )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
