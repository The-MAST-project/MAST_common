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

from typing import Any

from common.deep import ABSENT, REMOVED, deep_dict_changes, deep_dict_get
from common.mast_logging import get_logger

logger = get_logger("mast.config.unit_write")

# `name` identifies the document; it is written on insert only, never as a change.
_NEVER_CHANGED = frozenset({"name"})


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
