"""Which sources run, under which key and how often (decision 2026-12-09)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from better_ride.config import ENV_FILE_VAR, load_settings
from better_ride.model import SourceKey
from better_ride.sources.registry import build_sources


@pytest.fixture
def settings(monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.delenv(ENV_FILE_VAR, raising=False)
    for name in ("EV_REPORT_URL", "RMV_HAPI_ACCESS_ID", "RMV_HAPI_STOP_EXT_IDS"):
        monkeypatch.delenv(name, raising=False)
    return load_settings()


def test_keys_and_intervals(settings) -> None:  # type: ignore[no-untyped-def]
    by_source = {src.key.source: (src.key, interval) for src, interval in build_sources(settings)}
    assert by_source["hapi"] == (SourceKey("hapi", "rmv-open-data", "hapi"), 60.0)
    assert by_source["ev_report"] == (SourceKey("hrt1", "hrt2", "ev_report"), 300.0)


def test_sources_disabled_without_config(settings) -> None:  # type: ignore[no-untyped-def]
    assert {src.key.source: src.enabled for src, _ in build_sources(settings)} == {
        "hapi": False,
        "ev_report": False,
    }


def test_ev_report_enabled_with_url(settings) -> None:  # type: ignore[no-untyped-def]
    configured = replace(settings, ev_report_url="https://example.invalid/ev")
    enabled = {src.key.source: src.enabled for src, _ in build_sources(configured)}
    assert enabled["ev_report"] is True
