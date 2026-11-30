"""Decoding the enclosure PLC panel's state, and the config link that says where to read it."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from common.config.site import Building, EnclosureLink
from common.models.enclosure import (
    NORTH_ENCLOSURE_CALIBRATION,
    EnclosureState,
    RoofState,
    WallState,
    decode_panel_state,
    not_yet_state,
    unknown_state,
)

# The panel's answer on 2026-11-30 12:22 UTC, with the enclosure as someone saw it: roof closed,
# north wall raised, east wall raised.
LIVE = {
    "online": True,
    "power_ok": True,
    "estop_normal": True,
    "mode": "AUTO",
    "LS": {
        "roofOpen": 1,
        "roofClosed": 0,
        "w1Open": 0,
        "w1Closed": 1,
        "w2Open": 1,
        "w2Closed": 0,
        "w3Open": 0,
        "w3Closed": 0,
    },
    "keepalive_total": 120,
    "keepalive_count": 111,
    "ts": "2026-11-30T12:22:49.692Z",
    "source": "modbus",
    "link": "ok",
}


def panel(**ls) -> dict:
    return {**LIVE, "LS": {**LIVE["LS"], **ls}}


def decode(raw, age_s=1.0, **kw) -> EnclosureState:
    return decode_panel_state("north", raw, age_s=age_s, **kw)


def states(s: EnclosureState):
    return s.roof.state, s.walls.north.state, s.walls.east.state


def test_the_enclosure_as_it_was_seen_decodes_as_seen():
    s = decode(LIVE)
    assert states(s) == (RoofState.CLOSED, WallState.RAISED, WallState.RAISED)
    assert s.installed and not s.stale and s.link_ok is True


def test_the_other_stops_follow_from_the_two_seen_at_each_section():
    s = decode(panel(roofOpen=0, roofClosed=1, w1Open=1, w1Closed=0, w2Open=0, w2Closed=1))
    assert states(s) == (RoofState.OPEN, WallState.LOWERED, WallState.LOWERED)


def test_the_walls_are_wired_the_opposite_way_round_from_each_other():
    """The reason there is one table per section: the same pair means opposite things on the two walls."""
    both = decode(panel(w1Open=0, w1Closed=1, w2Open=0, w2Closed=1))
    assert (both.walls.north.state, both.walls.east.state) == (WallState.RAISED, WallState.LOWERED)


def test_neither_stop_is_moving_and_both_is_a_fault():
    s = decode(panel(roofOpen=1, roofClosed=1, w1Open=0, w1Closed=0))
    assert s.roof.state is RoofState.MOVING
    assert s.walls.north.state is WallState.FAULT
    assert s.walls.east.state is WallState.RAISED  # the others are read on their own


@pytest.mark.parametrize("bad", [None, 2, -1, "1", True, 0.5])
def test_a_bit_that_is_not_a_zero_or_a_one_is_unknown_not_a_guess(bad):
    s = decode(panel(roofOpen=bad))
    assert s.roof.state is RoofState.UNKNOWN
    assert s.walls.north.state is WallState.RAISED


def test_a_missing_bit_or_a_missing_ls_is_unknown():
    no_bit = {**LIVE, "LS": {k: v for k, v in LIVE["LS"].items() if k != "w2Closed"}}
    assert decode(no_bit).walls.east.state is WallState.UNKNOWN
    for no_ls in ({k: v for k, v in LIVE.items() if k != "LS"}, {**LIVE, "LS": None}):
        assert states(decode(no_ls)) == (RoofState.UNKNOWN, WallState.UNKNOWN, WallState.UNKNOWN)


def test_nothing_fetched_or_a_reading_too_old_is_unknown_and_stale():
    for s in (decode(None, age_s=None), decode(LIVE, age_s=None), decode(LIVE, age_s=21.0)):
        assert s.stale and s.installed
        assert states(s) == (RoofState.UNKNOWN, WallState.UNKNOWN, WallState.UNKNOWN)
    assert not decode(LIVE, age_s=19.0).stale


def test_a_plc_the_panel_cannot_read_is_unknown_whatever_the_switches_said():
    for raw in ({**LIVE, "online": False}, {**LIVE, "link": "down"}, {**LIVE, "link": None}):
        s = decode(raw)
        assert states(s) == (RoofState.UNKNOWN, WallState.UNKNOWN, WallState.UNKNOWN)
        assert s.link_ok is False and s.stale


def test_the_plcs_own_flags_are_carried_through():
    s = decode({**LIVE, "mode": "MANUAL", "estop_normal": False, "power_ok": False})
    assert (s.mode, s.estop_normal, s.power_ok) == ("MANUAL", False, False)
    assert s.panel_ts == LIVE["ts"]
    junk = decode({**LIVE, "mode": 3, "estop_normal": "yes", "power_ok": None})
    assert (junk.mode, junk.estop_normal, junk.power_ok) == (None, None, None)


def test_an_enclosure_that_is_not_built_yet_is_not_yet_and_never_closed():
    s = not_yet_state("south")
    assert (s.enclosure, s.installed) == ("south", False)
    assert states(s) == (RoofState.NOT_YET, WallState.NOT_YET, WallState.NOT_YET)
    assert "closed" not in s.model_dump_json()


def test_unknown_is_not_closed_either():
    assert unknown_state("north").roof.state is RoofState.UNKNOWN


def test_it_serialises_to_plain_strings_with_room_for_positions_later():
    d = decode(LIVE).model_dump(mode="json")
    assert d["roof"] == {"state": "closed", "position": None}
    assert d["walls"]["north"] == {"state": "raised", "position": None}
    assert d["walls"]["east"] == {"state": "raised", "position": None}
    assert d["enclosure"] == "north" and d["installed"] is True


def test_the_calibration_names_two_stops_per_section():
    for stops in (
        NORTH_ENCLOSURE_CALIBRATION.roof,
        NORTH_ENCLOSURE_CALIBRATION.north_wall,
        NORTH_ENCLOSURE_CALIBRATION.east_wall,
    ):
        assert set(stops) == {(0, 1), (1, 0)} and len(set(stops.values())) == 2


# ---- the config link ----


def test_a_building_may_link_to_its_api_and_the_url_is_tidied():
    b = Building(names=["north", "1"], unit_ids="1-10", enclosure={"api_url": "http://10.23.1.201/plc/104/"})
    assert b.enclosure == EnclosureLink(api_url="http://10.23.1.201/plc/104")


def test_a_building_with_no_link_has_no_enclosure_to_read():
    assert Building(names=["south", "2"], unit_ids="11-20").enclosure is None


def test_the_site_documents_as_they_are_today_still_load():
    b = Building(names=["clamshell", "clam", "wfast", "fast"], unit_ids="0")
    assert b.enclosure is None
    assert Building(names=["butke"], number=1, unit_ids="w").number == 1  # extra keys stay allowed


@pytest.mark.parametrize("bad", ["10.23.1.201/plc/104", "ftp://x/plc", ""])
def test_an_api_url_must_be_an_http_url(bad):
    with pytest.raises(ValidationError):
        EnclosureLink(api_url=bad)


def test_a_misspelt_link_key_is_refused():
    with pytest.raises(ValidationError):
        EnclosureLink(api_url="http://x/plc/104", api_ulr="x")
