"""Move maintenance from the site's `units_in_maintenance` list to each unit's `in_maintenance` flag.

Before: `sites.<site>.units_in_maintenance = ["mast01", ...]`. After: `units.<unit>.in_maintenance = true`
for each of them, `units.common.in_maintenance = false` as the default, and no list in the `sites`
documents. `Config.get_sites()` still honours a list that is there (a union with the flags), so the
code can be deployed before this runs and nobody leaves maintenance in between; run it, then the
list is gone.

    python -m common.config.migrate_maintenance --uri mongodb://host:27017 --database mast           # dry run
    python -m common.config.migrate_maintenance --uri ... --database mast --apply --backup-dir DIR   # write

Idempotent: a second run finds nothing to do. `--apply` dumps `sites` and `units` to `--backup-dir`
first and refuses without one. Steps, in this order, so that no unit is ever out of both homes:

1. `$set in_maintenance: true` on each listed unit (created if it has no document: it is in maintenance
   either way);
2. `$set in_maintenance: false` in `units.common` if it has none;
3. `$unset units_in_maintenance` from each site document.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bson import json_util
from pymongo import MongoClient

from common.config.site import Site


def listed_units(site_doc: dict[str, Any]) -> list[str]:
    """The site's stored `units_in_maintenance`, as unit names (`1`, `"01"` and `"mast01"` are one unit)."""
    if not site_doc.get("units_in_maintenance"):
        return []
    document = {k: v for k, v in site_doc.items() if k != "_id"}
    return list(Site(**document).units_in_maintenance)


def flagged_units(units, names: list[str]) -> set[str]:
    return {d["name"] for d in units.find({"name": {"$in": names}, "in_maintenance": True})}


def run(db, *, apply: bool, backup_dir: Path | None, out=print) -> int:
    """Plan (and with `apply`, perform) the migration; the number of problems found."""
    sites, units = db["sites"], db["units"]
    site_docs = [d for d in sites.find({}) if d.get("units_in_maintenance")]
    listed = {d["name"]: listed_units(d) for d in site_docs}
    common = units.find_one({"name": "common"})
    if common is None:
        raise SystemExit("there is no 'common' unit document; refusing to guess")

    for site_name, names in listed.items():
        out(f"site {site_name}: units_in_maintenance = {names}")
    needs_flag = {n for names in listed.values() for n in names} - flagged_units(
        units, [n for names in listed.values() for n in names]
    )
    if not listed:
        out("no site lists units_in_maintenance")
    for name in sorted(needs_flag):
        out(f"  {name}: set in_maintenance = true" + ("" if units.find_one({"name": name}) else " (creating its document)"))
    if "in_maintenance" not in common:
        out("  common: set in_maintenance = false")
    if listed:
        out(f"  unset units_in_maintenance in site(s) {sorted(listed)}")
    if not apply:
        out("dry run: nothing written. --apply --backup-dir DIR to write.")
        return 0

    if backup_dir is None:
        raise SystemExit("--apply needs --backup-dir: sites and units are dumped there first")
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    for name, collection in (("sites", sites), ("units", units)):
        path = backup_dir / f"{name}-before-maintenance-migration-{stamp}.ndjson"
        path.write_text("".join(json_util.dumps(d) + "\n" for d in collection.find({})), encoding="utf-8")
        out(f"backed up {name} to {path}")

    for name in sorted(needs_flag):
        units.update_one({"name": name}, {"$set": {"in_maintenance": True}, "$setOnInsert": {"name": name}}, upsert=True)
    if "in_maintenance" not in common:
        units.update_one({"name": "common", "in_maintenance": {"$exists": False}}, {"$set": {"in_maintenance": False}})

    problems = 0
    for site_name, names in listed.items():
        missing = set(names) - flagged_units(units, names)
        if missing:
            problems += 1
            out(f"site {site_name}: {sorted(missing)} are still not flagged; the list is left in place")
            continue
        sites.update_one({"name": site_name}, {"$unset": {"units_in_maintenance": ""}})
        out(f"site {site_name}: list removed, {len(names)} unit(s) flagged")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--uri", required=True, help="MongoDB URI, e.g. mongodb://mast-ns-control:27017")
    parser.add_argument("--database", required=True)
    parser.add_argument("--apply", action="store_true", help="write; without it, a dry run")
    parser.add_argument("--backup-dir", type=Path, help="where --apply dumps `sites` and `units` first")
    args = parser.parse_args(argv)

    client = MongoClient(args.uri, serverSelectionTimeoutMS=5000)
    return 1 if run(client[args.database], apply=args.apply, backup_dir=args.backup_dir) else 0


if __name__ == "__main__":
    sys.exit(main())
