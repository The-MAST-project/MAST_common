"""The dance figures: alt/az geometry, pure data. The mount's walk through a figure and the unit
endpoint that starts one are MAST_unit's, and are tested there; here only the figures live."""

from __future__ import annotations

import math

import pytest

from common.dance import CENTRE_ALT, CENTRE_AZ, CIRCLE_RADIUS, DEFAULT_STYLE, STYLES, DanceStyle, dance_path

#: The mount's observing floor; the figures stay well above it (the module docstring).
OBSERVING_FLOOR_DEGREES = 15.0


def _separation(a, b):
    """Angular distance in degrees between two (alt, az) points."""
    alt1, az1, alt2, az2 = (math.radians(v) for v in (*a, *b))
    c = math.sin(alt1) * math.sin(alt2) + math.cos(alt1) * math.cos(alt2) * math.cos(az1 - az2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


@pytest.mark.parametrize("style", sorted(STYLES))
def test_every_step_is_a_sane_alt_az_well_above_the_floor(style):
    path = dance_path(style)
    assert path
    for alt, az in path:
        assert OBSERVING_FLOOR_DEGREES + 20.0 <= alt <= 90.0
        assert 0.0 <= az < 360.0


def test_the_foxtrot_is_a_circle_on_the_sky():
    path = dance_path("foxtrot")
    centre = (CENTRE_ALT, CENTRE_AZ)
    assert len(path) == 13
    assert path[0] == path[-1]  # it ends where it began
    for step in path:
        assert _separation(step, centre) == pytest.approx(CIRCLE_RADIUS, abs=0.01)
    # all the way round: it goes above and below the centre, east and west of it
    alts = [a for a, _ in path]
    azs = [z for _, z in path]
    assert max(alts) > CENTRE_ALT + 15 and min(alts) < CENTRE_ALT - 15
    assert min(azs) < CENTRE_AZ - 20 and max(azs) > CENTRE_AZ + 20
    # but never round the full azimuth circle: no cable wrap
    assert max(azs) - min(azs) < 120.0


def test_the_waltz_is_a_triangle_inscribed_in_the_same_circle():
    path = dance_path("waltz")
    assert len(path) == 6 and path[:3] == path[3:]
    for step in path:
        assert _separation(step, (CENTRE_ALT, CENTRE_AZ)) == pytest.approx(CIRCLE_RADIUS, abs=0.01)


def test_alto_is_a_circle_round_the_zenith_taken_once_round():
    path = dance_path("alto")
    assert len(path) == 13 and path[0] == path[-1]
    for alt, _ in path:
        assert _separation((alt, 0.0), (90.0, 0.0)) == pytest.approx(CIRCLE_RADIUS, abs=0.01)
    azimuths = [az for _, az in path]
    steps = [(b - a) % 360.0 for a, b in zip(azimuths, azimuths[1:], strict=False)]
    assert steps == [30.0] * 12


def test_the_macarena_circles_in_three_legs_between_two_high_points():
    path = dance_path("macarena")
    assert path[0] == (85.0, 180.0) and path[-1] == (85.0, 0.0)  # high, south -> high, north
    middle = path[1:-1]
    assert len(middle) == 6  # three legs, each an up and a down
    assert [alt for alt, _ in middle] == [65.0, 35.0, 65.0, 35.0, 65.0, 35.0]
    assert [az for _, az in middle] == [0.0, 60.0, 120.0, 180.0, 240.0, 300.0]  # a full circle


def test_the_style_enum_lists_exactly_the_figures():
    """`DanceStyle` is the one definition of the names; it must not drift from `STYLES`."""
    assert {style.value for style in DanceStyle} == set(STYLES)


def test_a_style_is_not_case_sensitive_and_unknown_ones_are_listed():
    assert dance_path(" Foxtrot ") == dance_path(DEFAULT_STYLE)
    with pytest.raises(ValueError, match="alto, foxtrot, macarena, waltz"):
        dance_path("fandango")
