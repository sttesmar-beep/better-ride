"""Build the configured set of sources from settings.

Keys (decision 2026-12-09):

* HAPI is the open RMV interface, not part of a HAFAS diagnostic context, so it
  gets its own ``context="hapi"`` / ``system_id="rmv-open-data"``.
* ev_report is the region-wide report of HAFAS system hrt1, collector room hrt2.

Further adapters (rtcockpit, GTFS-RT, VDV/Mobilithek, local RBL) attach here
without touching the collector or the web app.
"""

from __future__ import annotations

from better_ride.config import Settings
from better_ride.model import SourceKey
from better_ride.sources.base import Source
from better_ride.sources.ev_report import EvReportSource
from better_ride.sources.hapi import HapiSource

HAPI_KEY = SourceKey(context="hapi", system_id="rmv-open-data", source="hapi")
EV_REPORT_KEY = SourceKey(context="hrt1", system_id="hrt2", source="ev_report")

# Poll cadence per source, in seconds. ev_report is a large report (~1 MB),
# every 5 minutes is enough for 15-minute buckets (decision 2026-12-09).
HAPI_INTERVAL_SECONDS = 60.0
EV_REPORT_INTERVAL_SECONDS = 300.0


def build_sources(settings: Settings) -> list[tuple[Source, float]]:
    """Return (source, interval_seconds) pairs for every known source."""
    hapi = HapiSource(
        HAPI_KEY,
        base_url=settings.hapi_base_url,
        access_id=settings.hapi_access_id,
        stop_ext_ids=settings.hapi_stop_ext_ids,
        enabled=settings.hapi_configured,
    )
    ev_report = EvReportSource(
        EV_REPORT_KEY,
        url=settings.ev_report_url,
        enabled=settings.ev_report_configured,
    )
    return [(hapi, HAPI_INTERVAL_SECONDS), (ev_report, EV_REPORT_INTERVAL_SECONDS)]
