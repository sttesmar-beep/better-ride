"""RMV HAPI adapter (HAFAS ReST).

RMV does not offer GTFS; its open interface is HAPI. The access key is passed
as the ``accessId`` query parameter (never a header) and is read from the
environment -- it is never stored in the repository.

Scope note (known limitation): HAPI exposes per-stop departure boards, not a
single region-wide "all visible trips" feed like ev_report. This adapter polls
the ``departureBoard`` for a configured set of stop IDs and aggregates them.
The region-wide counts that oepnvpulse gets from ev_report are therefore
approximated from the watched stops until the ev_report adapter is wired up.

The parser targets the standard HAFAS ReST ``departureBoard`` JSON shape. It is
written defensively (missing fields -> ``None``) and must be confirmed against
a real response on the first live call (see docs/entscheidungen.md).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import httpx

from better_ride.logging_setup import get_logger
from better_ride.model import FetchResult, SourceKey, Trip
from better_ride.sources.base import Source, SourceError

log = get_logger(__name__)

_TIME_FMT = "%H:%M:%S"


def _parse_delay_minutes(
    planned_date: str | None,
    planned_time: str | None,
    rt_date: str | None,
    rt_time: str | None,
) -> int | None:
    """Delay in whole minutes from planned vs realtime date/time, or ``None``.

    ``None`` means "no prediction" -- distinct from a delay of 0.
    """
    if not (planned_date and planned_time and rt_date and rt_time):
        return None
    try:
        planned = datetime.strptime(f"{planned_date} {planned_time}", "%Y-%m-%d %H:%M:%S")
        actual = datetime.strptime(f"{rt_date} {rt_time}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return round((actual - planned).total_seconds() / 60)


def _fid_suffix(departure: dict[str, Any]) -> str | None:
    """Extract the stable FID suffix from the journey reference, if present."""
    ref = departure.get("JourneyDetailRef")
    if isinstance(ref, dict):
        value = ref.get("ref")
        if isinstance(value, str) and value:
            # The suffix after the last '#' is the stabler anchor than the full ref.
            return value.rsplit("#", 1)[-1]
    return None


def parse_departure(departure: dict[str, Any]) -> Trip:
    """Map one HAFAS ``Departure`` entry onto a normalized :class:`Trip`."""
    rt_time = departure.get("rtTime")
    rt_date = departure.get("rtDate")
    planned_time = departure.get("time")
    planned_date = departure.get("date")
    delay = _parse_delay_minutes(planned_date, planned_time, rt_date, rt_time)
    has_prediction = rt_time is not None
    product = departure.get("Product")
    line = None
    if isinstance(product, dict):
        line = product.get("line") or product.get("name")
    line = line or departure.get("name")

    return Trip(
        source_id=str(departure.get("stopid") or departure.get("stopExtId") or "") or None,
        fid_suffix=_fid_suffix(departure),
        line=str(line) if line is not None else None,
        has_operator_data=product is not None,
        has_vdv=has_prediction,
        has_prediction=has_prediction,
        delay_minutes=delay,
        ever_predicted=has_prediction,
        is_extra=False,
        is_mandatory=False,
        start_time=str(planned_time) if planned_time else None,
    )


def parse_board(payload: dict[str, Any]) -> list[Trip]:
    """Parse a full ``departureBoard`` response into trips."""
    departures = payload.get("Departure")
    if not isinstance(departures, list):
        return []
    return [parse_departure(d) for d in departures if isinstance(d, dict)]


class HapiSource(Source):
    """Polls HAPI departure boards for a set of watched stops."""

    name = "hapi"

    def __init__(
        self,
        key: SourceKey,
        *,
        base_url: str,
        access_id: str | None,
        stop_ext_ids: Sequence[str],
        timeout_seconds: float = 15.0,
        enabled: bool = True,
    ) -> None:
        super().__init__(key, enabled=enabled)
        self._base_url = base_url.rstrip("/")
        self._access_id = access_id
        self._stop_ext_ids = list(stop_ext_ids)
        self._timeout = timeout_seconds

    def fetch(self) -> FetchResult:
        if not self._access_id:
            raise SourceError("HAPI access id not configured (RMV_HAPI_ACCESS_ID).")
        if not self._stop_ext_ids:
            raise SourceError("HAPI source has no watched stop ext ids configured.")

        trips: list[Trip] = []
        try:
            with httpx.Client(timeout=self._timeout) as client:
                for ext_id in self._stop_ext_ids:
                    payload = self._get_board(client, ext_id)
                    trips.extend(parse_board(payload))
        except httpx.HTTPError as exc:
            raise SourceError(f"HAPI request failed: {exc}") from exc

        return FetchResult(
            key=self.key,
            trips=trips,
            row_limit=None,
            limit_hit=False,
            observed_at=datetime.now(UTC),
        )

    def _get_board(self, client: httpx.Client, ext_id: str) -> dict[str, Any]:
        params = {
            "accessId": self._access_id,
            "extId": ext_id,
            "format": "json",
            "rtMode": "SERVER_DEFAULT",
        }
        response = client.get(f"{self._base_url}/departureBoard", params=params)
        response.raise_for_status()
        data: dict[str, Any] = response.json()
        if "errorCode" in data:
            raise SourceError(f"HAPI error for stop {ext_id}: {data.get('errorCode')}")
        return data
