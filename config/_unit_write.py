"""What a unit save writes: the places that changed, and nothing around them.

`set_unit` used to store the unit's *difference from `units.common`* as whole top-level
sections. Every section in which the unit differed from `common` was rewritten with `$set`,
which replaces the subdocument -- so a stored key the running `UnitConfig` does not model
vanished (MAST_common#234), a model default `common` omits was frozen into the unit
(#143 D1), and a stale `common` was copied into the unit as an override (#143 S3).

The write is now the difference between two readings of the *same model*: what the caller
read (`before`) and what it wants stored (`after`). Defaults appear on both sides and cancel;
a key the model does not carry is on neither side and is never mentioned.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from pydantic import ValidationError

from common.config.local import ConfigError
from common.deep import ABSENT, REMOVED, deep_dict_changes, deep_dict_get, deep_dict_update
from common.mast_logging import get_logger

logger = get_logger("mast.config.unit_write")

# `name` identifies the document; it is written on insert only, never as a change.
# `in_maintenance` has one writer, `Config.set_in_maintenance`: a whole-document save (the GUI's form,
# or an `update_unit` that read the flag a minute ago) holds a possibly stale copy of it, and must not
# win over an operator's toggle.
_NEVER_CHANGED = frozenset({"name", "in_maintenance"})


def plan_unit_write(
    before: dict[str, Any],
    after: dict[str, Any],
    common: dict[str, Any],
    *,
    unit_name: str,
) -> tuple[dict[str, Any], list[str]]:
    """The `(set_paths, unset_paths)` that turn `before` into `after` in the unit's document.

    - A changed path is `$set` to its new value.
    - A changed path whose new value is `common`'s own value is `$unset` instead, so the unit
      follows `common` again rather than pinning a copy of it. (The old code left such an
      override stored: setting a field back to `common`'s value took it out of the delta,
      and `$set` never removes -- #143 W1.)
    - A path `after` no longer has is `$unset`. If `common` holds it, the unit will read
      `common`'s value back, which is not what the caller asked for; that is logged.
    - A path `common` does not hold is always `$set`, whatever it equals: there is nothing to follow.
    """
    set_paths: dict[str, Any] = {}
    unset_paths: list[str] = []
    for path, new in deep_dict_changes(before, after).items():
        if path.split(".")[0] in _NEVER_CHANGED:
            continue
        in_common = deep_dict_get(common, path)
        if new is REMOVED:
            if in_common is not ABSENT:
                logger.warning(
                    f"unit '{unit_name}': '{path}' was removed, but 'common' holds it; the unit will read "
                    f"common's value back"
                )
            unset_paths.append(path)
        elif in_common is not ABSENT and in_common == new:
            unset_paths.append(path)
        else:
            set_paths[path] = new
    return set_paths, unset_paths


def apply_changes(stored: dict[str, Any], set_paths: dict[str, Any], unset_paths: list[str]) -> dict[str, Any]:
    """`stored` as it will be once `set_paths` and `unset_paths` are written: a copy, `stored` is untouched.

    MongoDB's own rules: `$set` creates the dicts on the way to its path, replacing a scalar that
    stands in the way; `$unset` of a path that is not there does nothing.
    """
    document = deepcopy(stored)
    for path, value in set_paths.items():
        *parents, leaf = path.split(".")
        node = document
        for key in parents:
            if not isinstance(node.get(key), dict):
                node[key] = {}
            node = node[key]
        node[leaf] = deepcopy(value)
    for path in unset_paths:
        *parents, leaf = path.split(".")
        node = document
        for key in parents:
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, dict):
            node.pop(leaf, None)
    return document


def effective_unit(common: dict[str, Any], unit_document: dict[str, Any], *, unit_name: str) -> Any:
    """The `UnitConfig` that `common` overlaid with `unit_document` makes; `ValidationError` if there is none.

    What `get_unit` builds from the stored documents, minus its DNS: a `power_switch.network.host` of
    "auto" is resolved there into a host name and an address, and neither affects validity or anything
    this is compared for, so it is given a placeholder instead of a lookup.
    """
    from .unit import UnitConfig  # here, not at the top: .unit is imported by the package after this module

    merged = deepcopy(common)
    deep_dict_update(merged, unit_document)
    merged["name"] = unit_name
    network = merged.get("power_switch", {}).get("network")
    if isinstance(network, dict) and network.get("host") == "auto":
        network["host"] = "placeholder-for-validation"
    return UnitConfig(**merged)


def validate_unit_document(common: dict[str, Any], unit_document: dict[str, Any], *, unit_name: str) -> None:
    """Raise `ConfigError` unless `common` overlaid with `unit_document` is a valid `UnitConfig`.

    This is what `get_unit` will build from the stored documents, so a document that passes here is
    one every reader can load. It is the check #175 needs at publish time and #219 at write time;
    both call it, so the two cannot disagree about what valid means.
    """
    try:
        effective_unit(common, unit_document, unit_name=unit_name)
    except ValidationError as ex:
        problems = [f"{'.'.join(str(part) for part in e['loc']) or '(document)'}: {e['msg']}" for e in ex.errors()]
        shown = "; ".join(problems[:10]) + (f"; ... and {len(problems) - 10} more" if len(problems) > 10 else "")
        raise ConfigError(f"the configuration for unit '{unit_name}' would not be valid, nothing written: {shown}") from ex
