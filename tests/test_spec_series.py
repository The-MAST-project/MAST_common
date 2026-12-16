"""Series-first spectrograph model (plans/highspec_exposure_series_design.md, refined).

A plan's spectrograph work is an ordered list of exposure series. Each series is independent:
``calibration`` lights the lamp through a filter, otherwise the camera just exposes -- a plan
may freely mix the two. Highspec holds many series (one per disperser); deepspec exactly one.
The old scalar shape migrates into one plain series.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from common.models.deepspec import DeepspecSettings
from common.models.highspec import HighspecSeries, HighspecSettings
from common.models.spectrographs import SpectrographModel


@pytest.fixture
def filters(monkeypatch):
    """Patch the config-backed filter lists the calibration validators consult."""

    class _Cfg:
        def get_thar_filters(self):
            return ["ND1000", "ND3000"]

        def get_qth_filters(self):
            return ["qTh1", "qTh2"]

    monkeypatch.setattr("common.models.highspec.Config", lambda: _Cfg())
    monkeypatch.setattr("common.models.deepspec.Config", lambda: _Cfg())
    return _Cfg()


def _hs(series):
    return SpectrographModel(instrument="highspec", settings={"series": series})


def _ds(series):
    return SpectrographModel(instrument="deepspec", settings={"series": series})


class TestHighspecSeries:
    def test_multi_series_keeps_order_and_dispersers(self):
        s = _hs(
            [
                {"disperser": "Ca", "number_of_exposures": 2, "exposure_duration": 100},
                {"disperser": "Mg", "number_of_exposures": 1, "exposure_duration": 50},
            ]
        )
        assert [x.disperser for x in s.settings.series] == ["Ca", "Mg"]
        assert s.total_duration == 2 * 100 + 1 * 50
        # derived scalars: representative (max) plain-series duration, total plain count
        assert s.requested_exposure_duration == 100
        assert s.requested_number_of_exposures == 3

    def test_min_length_one(self):
        with pytest.raises(ValidationError):
            HighspecSettings(series=[])

    def test_mixed_calibration_and_plain_is_allowed(self, filters):
        # The headline change: a plan may mix calibration and plain series (no homogeneity rule).
        s = _hs(
            [
                {"disperser": "Ca", "number_of_exposures": 3, "exposure_duration": 60},
                {
                    "disperser": "Ca",
                    "number_of_exposures": 1,
                    "exposure_duration": 30,
                    "calibration": True,
                    "filter": "ND1000",
                },
            ]
        )
        assert [x.calibration for x in s.settings.series] == [False, True]
        assert s.total_duration == 3 * 60 + 1 * 30

    def test_round_trip_through_json(self):
        s = _hs([{"disperser": "Ca", "number_of_exposures": 1, "exposure_duration": 10}])
        d = s.model_dump(mode="json")
        assert "total_duration" not in d  # a plain property, never serialised into the plan file
        s2 = SpectrographModel.model_validate(d)
        assert isinstance(s2.settings, HighspecSettings)
        assert s2.settings.series[0].disperser == "Ca" and s2.settings.series[0].calibration is False


class TestCalibrationFilter:
    def test_filter_required_when_calibration(self, filters):
        with pytest.raises(ValidationError, match="required for a calibration series"):
            HighspecSeries(disperser="Ca", exposure_duration=10, calibration=True)  # filter Empty
        ok = HighspecSeries(disperser="Ca", exposure_duration=10, calibration=True, filter="ND1000")
        assert ok.filter == "ND1000"

    def test_filter_free_when_not_calibration(self, filters):
        c = HighspecSeries(disperser="Ca", exposure_duration=10, calibration=False)
        assert c.filter == "Empty"

    def test_calibration_total_duration_counts(self, filters):
        cal = {"disperser": "Ca", "number_of_exposures": 2, "exposure_duration": 30, "calibration": True, "filter": "ND1000"}
        s = _hs([cal])
        assert s.total_duration == 60
        assert s.requested_exposure_duration == 30 and s.requested_number_of_exposures == 2

    def test_deepspec_calibration_uses_qth_filters(self, filters):
        cal = {"number_of_exposures": 1, "exposure_duration": 5, "calibration": True, "filter": "qTh1"}
        s = _ds([cal])
        assert s.settings.series[0].filter == "qTh1"
        with pytest.raises(ValidationError, match="required for a calibration series"):
            # a ThAr filter against the qTh wheel
            _ds([{"exposure_duration": 5, "calibration": True, "filter": "ND1000"}])


class TestDeepspec:
    def test_exactly_one_series(self):
        _ds([{"number_of_exposures": 1, "exposure_duration": 10}])  # one is fine
        with pytest.raises(ValidationError):
            _ds(
                [
                    {"number_of_exposures": 1, "exposure_duration": 10},
                    {"number_of_exposures": 1, "exposure_duration": 10},
                ]
            )

    def test_instrument_picks_the_concrete_settings_class(self):
        # disperser has a default, so a deepspec dict could also validate as HighspecSettings;
        # the instrument must disambiguate.
        s = _ds([{"number_of_exposures": 1, "exposure_duration": 10}])
        assert isinstance(s.settings, DeepspecSettings)

    def test_wrong_settings_class_is_rejected(self):
        with pytest.raises(ValidationError, match="requires DeepspecSettings"):
            SpectrographModel(
                instrument="deepspec",
                settings=HighspecSettings(series=[{"disperser": "Ca", "exposure_duration": 10}]),
            )


class TestMigration:
    def test_old_highspec_scalar_shape_becomes_one_plain_series(self):
        s = SpectrographModel(instrument="highspec", requested_exposure_duration=60, requested_number_of_exposures=3)
        assert isinstance(s.settings, HighspecSettings)
        (series,) = s.settings.series
        assert series.calibration is False and series.disperser == "Empty"  # grating not guessed
        assert series.number_of_exposures == 3 and series.exposure_duration == 60
        assert s.total_duration == 180

    def test_old_deepspec_scalar_shape_becomes_one_plain_series(self):
        s = SpectrographModel(instrument="deepspec", requested_exposure_duration=1200, requested_number_of_exposures=2)
        assert isinstance(s.settings, DeepspecSettings)
        (series,) = s.settings.series
        assert series.calibration is False and series.number_of_exposures == 2
        assert s.total_duration == 2400

    def test_legacy_disperser_in_settings_is_carried_over(self):
        s = SpectrographModel(
            instrument="highspec",
            requested_exposure_duration=60,
            settings={"disperser": "Ca"},  # old HighspecSettings shape
        )
        assert s.settings.series[0].disperser == "Ca"

    def test_acquisition_only_plan_has_no_settings(self):
        s = SpectrographModel(instrument=None)
        assert s.settings is None and s.total_duration is None

    def test_calibration_field_is_gone(self):
        assert "calibration" not in SpectrographModel.model_fields
