"""The state of an observing enclosure: its roof and its walls, decoded from the enclosure PLC's panel.

MAST will have two enclosures, `north` and `south`. Only the north one exists. Each has a roof, which is
`open` or `closed`, and two walls, `north` and `east`, which are `raised` or `lowered`. ("Open" and "closed"
belong to the roof alone.) An enclosure that is not built yet is `not_yet`, never `closed`.

Where the state comes from: the north enclosure's Saia PLC (10.23.2.104) is read by a panel service on
ocs-storage, `GET <panel>/api/state`, which publishes the raw limit-switch bits as `LS`. Each section has a
pair of them -- `roofOpen`/`roofClosed`, `w1Open`/`w1Closed` (north wall), `w2Open`/`w2Closed` (east wall) --
and `decode_panel_state` reads a pair as one of these:

    (a, b) at one of the section's two stops   the position that stop means (see the calibration below)
    (1, 1)                                     moving, or not seated
    (0, 0)                                     fault: both stops at once is impossible
    anything else, or a missing bit            unknown

**Which stop is which is calibrated by looking, not derived.** The bits are active-low, the PLC's own
"close" means "raise" for a wall, and the north wall's stops are wired the other way round from the east
wall's -- the WAO docs' reading of them was wrong for the north wall. So there is one table per section.

Calibration of the north enclosure, 2026-11-30, each entry what someone saw with the live reading beside it:

    roof        (1, 0)  closed     SEEN. (0, 1) is open: the other stop, not yet seen.
    north wall  (0, 1)  raised     SEEN. (1, 0) is lowered: the other stop, not yet seen.
    east wall   (1, 0)  raised     SEEN. (0, 1) is lowered: the other stop, not yet seen.

The two stops of one section are complementary, so the unseen ones follow; they should be confirmed the next
time each section is seen at its other end.

Never default to a state. A reading that is old, a panel that is unreachable, a PLC that is offline: all of
those are `unknown`, so a stale "closed" is never shown.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel

EnclosureName = Literal["north", "south"]
ENCLOSURE_NAMES: tuple[str, ...] = ("north", "south")

#: A reading older than this is not shown as a state. The panel is polled every few seconds.
STALE_AFTER_SECONDS = 20.0


class RoofState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    MOVING = "moving"
    FAULT = "fault"
    NOT_YET = "not_yet"  # the enclosure is not built yet: shown as "Not yet"
    UNKNOWN = "unknown"


class WallState(StrEnum):
    RAISED = "raised"
    LOWERED = "lowered"
    MOVING = "moving"
    FAULT = "fault"
    NOT_YET = "not_yet"
    UNKNOWN = "unknown"


class RoofStatus(BaseModel):
    state: RoofState = RoofState.UNKNOWN
    position: float | None = None  # reserved: how open the roof is, once there is a range meter


class WallStatus(BaseModel):
    state: WallState = WallState.UNKNOWN
    position: float | None = None  # reserved: how far the wall is up, once there are encoders


class WallsStatus(BaseModel):
    north: WallStatus = WallStatus()
    east: WallStatus = WallStatus()


class EnclosureState(BaseModel):
    enclosure: EnclosureName
    installed: bool
    roof: RoofStatus = RoofStatus()
    walls: WallsStatus = WallsStatus()
    mode: str | None = None  # the PLC's selector: "AUTO" or "MANUAL"
    estop_normal: bool | None = None
    power_ok: bool | None = None
    link_ok: bool | None = None  # the panel's own link to the PLC
    stale: bool = False  # the reading is too old, or there never was one: every state is `unknown`
    age_s: float | None = None
    panel_ts: str | None = None  # when the panel says it read the PLC


Stops = Mapping[tuple[int, int], Any]


@dataclass(frozen=True)
class Calibration:
    """What each stop pair means, per section. See the module docstring for how it was established."""

    roof: Stops
    north_wall: Stops
    east_wall: Stops


#: The north enclosure's PLC (10.23.2.104). Pairs are (open bit, closed bit) as the panel publishes them.
NORTH_ENCLOSURE_CALIBRATION = Calibration(
    roof={(1, 0): RoofState.CLOSED, (0, 1): RoofState.OPEN},
    north_wall={(0, 1): WallState.RAISED, (1, 0): WallState.LOWERED},
    east_wall={(1, 0): WallState.RAISED, (0, 1): WallState.LOWERED},
)


def _pair(ls: Mapping[str, Any], open_key: str, closed_key: str) -> tuple[int, int] | None:
    """The two bits of one section, or None if either is missing or is not a 0 or a 1."""
    try:
        a, b = ls[open_key], ls[closed_key]
    except (KeyError, TypeError):
        return None
    if isinstance(a, bool) or isinstance(b, bool) or a not in (0, 1) or b not in (0, 1):
        return None
    return int(a), int(b)


def _decode(pair: tuple[int, int] | None, stops: Stops, moving: Any, fault: Any, unknown: Any) -> Any:
    if pair is None:
        return unknown
    if pair in stops:
        return stops[pair]
    if pair == (1, 1):
        return moving
    if pair == (0, 0):
        return fault
    return unknown


def not_yet_state(enclosure: EnclosureName) -> EnclosureState:
    """An enclosure that is not built yet: nothing to read, and not `closed`."""
    return EnclosureState(
        enclosure=enclosure,
        installed=False,
        roof=RoofStatus(state=RoofState.NOT_YET),
        walls=WallsStatus(
            north=WallStatus(state=WallState.NOT_YET),
            east=WallStatus(state=WallState.NOT_YET),
        ),
    )


def unknown_state(enclosure: EnclosureName, *, age_s: float | None = None, link_ok: bool | None = None) -> EnclosureState:
    """An enclosure that exists but whose state cannot be told now: stale, unreachable, or offline."""
    return EnclosureState(enclosure=enclosure, installed=True, stale=True, age_s=age_s, link_ok=link_ok)


def decode_panel_state(
    enclosure: EnclosureName,
    raw: Mapping[str, Any] | None,
    *,
    age_s: float | None,
    calibration: Calibration = NORTH_ENCLOSURE_CALIBRATION,
    stale_after_s: float = STALE_AFTER_SECONDS,
) -> EnclosureState:
    """The enclosure's state from the panel's `/api/state` JSON (`raw`), which was fetched `age_s` ago.

    `raw` None (nothing fetched yet, or the panel could not be reached) or older than `stale_after_s`, or a
    PLC the panel says is offline or whose link is not `ok`, gives `unknown` for every section: the limit
    switches of a PLC nobody can read say nothing.
    """
    if raw is None or age_s is None or age_s > stale_after_s:
        return unknown_state(enclosure, age_s=age_s)

    link_ok = raw.get("online") is True and raw.get("link") == "ok"
    if not link_ok:
        return unknown_state(enclosure, age_s=age_s, link_ok=False)

    ls = raw.get("LS")
    ls = ls if isinstance(ls, Mapping) else {}
    roof = _decode(
        _pair(ls, "roofOpen", "roofClosed"), calibration.roof, RoofState.MOVING, RoofState.FAULT, RoofState.UNKNOWN
    )
    north = _decode(
        _pair(ls, "w1Open", "w1Closed"), calibration.north_wall, WallState.MOVING, WallState.FAULT, WallState.UNKNOWN
    )
    east = _decode(
        _pair(ls, "w2Open", "w2Closed"), calibration.east_wall, WallState.MOVING, WallState.FAULT, WallState.UNKNOWN
    )
    return EnclosureState(
        enclosure=enclosure,
        installed=True,
        roof=RoofStatus(state=roof),
        walls=WallsStatus(north=WallStatus(state=north), east=WallStatus(state=east)),
        mode=raw.get("mode") if isinstance(raw.get("mode"), str) else None,
        estop_normal=raw.get("estop_normal") if isinstance(raw.get("estop_normal"), bool) else None,
        power_ok=raw.get("power_ok") if isinstance(raw.get("power_ok"), bool) else None,
        link_ok=True,
        stale=False,
        age_s=age_s,
        panel_ts=raw.get("ts") if isinstance(raw.get("ts"), str) else None,
    )
