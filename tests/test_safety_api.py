"""`SafetyApi`: MAST_control's `/safety` verdict, asked over HTTP. (`RawSafetyApi` is the weather service.)"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import common.api as api
from common.api import SafetyApi
from common.canonical import CanonicalResponse


@pytest.fixture
def safety_api(monkeypatch):
    site = SimpleNamespace(controller_host="mast-ns-control")
    monkeypatch.setattr(api, "resolve_site", lambda site_name: site)
    monkeypatch.setattr(api, "Config", lambda: SimpleNamespace(get_service=lambda service_name: SimpleNamespace(port=8002)))
    monkeypatch.setattr(api, "load_local_config", lambda: SimpleNamespace(domain="weizmann.ac.il"))
    monkeypatch.setattr(api.socket, "gethostbyname", lambda hostname: "10.23.1.181")
    # On mast-ns-control itself BaseApi would find its own address by opening a socket; not in a test.
    monkeypatch.setattr(api.socket, "gethostname", lambda: "some-other-machine")
    monkeypatch.setattr(SafetyApi, "_instance", None)
    return SafetyApi()


def answer(monkeypatch, safety_api, responses: dict[str, CanonicalResponse]):
    asked: list[str] = []

    async def get(method, params=None, timeout=None):
        asked.append(method)
        return responses[method]

    monkeypatch.setattr(safety_api, "get", get)
    return asked


def test_it_asks_control_under_its_safety_path(safety_api):
    assert safety_api.base_url == "http://10.23.1.181:8002/mast/api/v1/control/safety"


def test_each_method_gives_the_value_of_its_endpoint(monkeypatch, safety_api):
    asked = answer(
        monkeypatch,
        safety_api,
        {
            "is_safe": CanonicalResponse(value=False),
            "why_not_safe": CanonicalResponse(value=["rain_rate: initializing in 885 seconds"]),
            "config": CanonicalResponse(value={"site": "ns"}),
            "enabled_sensors": CanonicalResponse(value=["wind_speed"]),
            "all_sensors": CanonicalResponse(value=["wind_speed", "rain_rate"]),
            "sensor/wind_speed": CanonicalResponse(value={"name": "wind_speed"}),
            "status": CanonicalResponse(value={"is_safe": False}),
        },
    )

    async def ask():
        return [
            await safety_api.is_safe(),
            await safety_api.why_not_safe(),
            await safety_api.config(),
            await safety_api.enabled_sensors(),
            await safety_api.all_sensors(),
            await safety_api.sensor("wind_speed"),
            await safety_api.status(),
        ]

    assert asyncio.run(ask()) == [
        False,
        ["rain_rate: initializing in 885 seconds"],
        {"site": "ns"},
        ["wind_speed"],
        ["wind_speed", "rain_rate"],
        {"name": "wind_speed"},
        {"is_safe": False},
    ]
    assert asked == ["is_safe", "why_not_safe", "config", "enabled_sensors", "all_sensors", "sensor/wind_speed", "status"]


def test_a_failed_call_is_none_so_it_reads_as_not_safe(monkeypatch, safety_api):
    answer(monkeypatch, safety_api, {"is_safe": CanonicalResponse(errors=["timeout after 20 seconds"])})
    result = asyncio.run(safety_api.is_safe())
    assert result is None and not result
