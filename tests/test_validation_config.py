"""`GuidingConfig.validation` (`ValidationConfig`): the in-house guider's inline validation (design §3.3),
present with defaults, strict about its keys."""

import pytest
from pydantic import ValidationError

from common.config.unit import ValidationConfig


def test_defaults_match_the_guider_backend():
    cfg = ValidationConfig()
    assert cfg.interval_seconds == 60.0
    assert cfg.solve_cpu_seconds == 8
    assert cfg.min_matched_stars == 8
    assert cfg.max_shift_arcsec == 10.0
    assert cfg.scale_tolerance == 0.05
    assert cfg.rotation_tolerance_degs == 1.0
    assert cfg.max_residual_arcsec is None  # off until the solver reports a residual


def test_a_gate_can_be_turned_off():
    cfg = ValidationConfig(max_shift_arcsec=None, scale_tolerance=None, min_matched_stars=0)
    assert cfg.max_shift_arcsec is None
    assert cfg.scale_tolerance is None
    assert cfg.min_matched_stars == 0


def test_rejects_an_unknown_key():
    with pytest.raises(ValidationError):
        ValidationConfig(interval_sec=30)  # misspelled -> extra=forbid
