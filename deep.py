from typing import Any


def deep_dict_update(original: dict, update: dict):
    """
    Recursively update a dictionary with nested dictionaries.
    :param original: The original dictionary to be updated, in place.
    :param update: The dictionary with updates.
    """
    for key, value in update.items():
        if isinstance(value, dict) and isinstance(original.get(key), dict):
            # Both sides are dicts, so merge them recursively.
            deep_dict_update(original[key], value)
        else:
            # Otherwise the update wins wholesale. This covers the key being
            # absent, and equally the key being present with a non-dict value
            # (None, a scalar, a list) under a dict update -- there is nothing
            # to merge into, so it is replaced. Testing `key in original` here
            # instead of the value's type would recurse into that non-dict and
            # raise `TypeError: ... does not support item assignment`.
            original[key] = value


REMOVED = object()
"""`deep_dict_changes`' marker for a key that `after` no longer has. Not `None`: a change *to* `None` is a change."""

ABSENT = object()
"""`deep_dict_get`'s marker for a path that is not there."""


def _addressable(key: object) -> bool:
    """A key a dotted MongoDB update path can name: a string with no `.` and no leading `$`."""
    return isinstance(key, str) and key != "" and "." not in key and not key.startswith("$")


def deep_dict_changes(before: dict, after: dict, _prefix: str = "") -> dict[str, Any]:
    """What differs between two dicts, as `{dotted.path: new value | REMOVED}`.

    The shape of a MongoDB update, not of a merge: each entry names one place in the stored
    document, so writing it touches that place and nothing around it.

    - Recurses only where `after` holds a dict and `before` holds a dict or nothing. A list, a scalar, `None`, or a change of
      kind (dict <-> scalar) is emitted whole at its path. Lists are compared as values, the
      way `deep_dict_update` merges them, never item by item.
    - A change *to* `None` is reported like any other; "no difference" is the absence of an
      entry, not a `None` value.
    - A dict with a key that cannot be written as a path segment (a `.`, a leading `$`) is
      emitted whole at its own path rather than recursed into.
    """
    changes: dict[str, Any] = {}
    keys = before.keys() | after.keys()
    if not all(_addressable(key) for key in keys):
        if _prefix and before != after:
            changes[_prefix.removesuffix(".")] = after
        elif not _prefix:
            raise ValueError("the top level of a document has a key that cannot be written as a path")
        return changes
    for key in sorted(keys):
        path = f"{_prefix}{key}"
        old = before.get(key, ABSENT)
        new = after.get(key, ABSENT)
        if isinstance(new, dict) and (isinstance(old, dict) or (old is ABSENT and new)):
            # An added dict is written leaf by leaf too: whole, it would replace whatever
            # the stored document already holds there.
            changes.update(deep_dict_changes(old if isinstance(old, dict) else {}, new, path + "."))
        elif new is ABSENT:
            changes[path] = REMOVED
        elif old is ABSENT or old != new:
            changes[path] = new
    return changes


def deep_dict_get(document: dict, path: str) -> Any:
    """The value at a dotted `path`, or `ABSENT` if any step is missing or not a dict."""
    node: Any = document
    for key in path.split("."):
        if not isinstance(node, dict) or key not in node:
            return ABSENT
        node = node[key]
    return node
