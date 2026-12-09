"""Build the configured set of sources from settings.

Only the HAPI source is wired up for the first runnable version. The other
adapters (ev_report, rtcockpit, GTFS-RT, VDV/Mobilithek, local RBL) attach
here later without touching the collector or the web app.
"""

from __future__ import annotations

import os

from better_ride.config import Settings
from better_ride.model import SourceKey
from better_ride.sources.base import Source
from better_ride.sources.hapi import HapiSource

# Default poll cadence per source, in seconds (oepnvpulse: ev_report ~60s).
HAPI_INTERVAL_SECONDS = 60.0


def _watched_stop_ids() -> list[str]:
    raw = os.environ.get("RMV_HAPI_STOP_EXT_IDS", "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def build_sources(settings: Settings) -> list[tuple[Source, float]]:
    """Return (source, interval_seconds) pairs for every enabled source."""
    sources: list[tuple[Source, float]] = []

    hapi = HapiSource(
        SourceKey(context="hrt1", system_id="hrt2", source="hapi"),
        base_url=settings.hapi_base_url,
        access_id=settings.hapi_access_id,
        stop_ext_ids=_watched_stop_ids(),
        enabled=settings.hapi_configured,
    )
    sources.append((hapi, HAPI_INTERVAL_SECONDS))

    return sources
