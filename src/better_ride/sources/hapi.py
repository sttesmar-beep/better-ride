"""RMV HAPI adapter (HAFAS ReST).

RMV does not offer GTFS; its open interface is HAPI. The access key is passed
as the ``accessId`` query parameter (never a header) and is read from the
environment -- it is never stored in the repository.

Scope note (known limitation): HAPI exposes per-stop departure boards, not a
single region-wide "all visible trips" feed like ev_report. This adapter polls
the ``departureBoard`` for a configured set of stop IDs and aggregates them.
Region-wide counts come from the ev_report adapter; HAPI runs under its own
context (``hapi``) so the two are never mixed.

A journey passing several watched stops is counted once (``merge_journeys``,
decision 2026-12-09): prediction if any stop has realtime, highest delay wins.

The parser is verified against a live RMV response (2026-12-09, Frankfurt Hbf,
fixture in ``tests/fixtures``): ``Product`` is a list, ``JourneyDetailRef.ref``
is the per-journey anchor, ``JourneyStatus == "A"`` marks additional trips, a
missing ``rtTime`` means no realtime. Missing fields map to ``None``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import httpx

from better_ride.logging_setup import get_logger
from better_ride.model import FetchResult, SourceKey, Trip
from better_ride.sources.base import Source, SourceError
from better_ride.sources.merge import merge_journeys

log = get_logger(__name__)

_TIME_FMT = "%H:%M:%S"
_ACCESS_ID_RE = re.compile(r"(accessId=)[^&\s'\"]+")


def redact(text: str) -> str:
    """Hide the access key in any text that may contain a request URL."""
    return _ACCESS_ID_RE.sub(r"\1***", text)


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


def _journey_anchor(departure: dict[str, Any]) -> str | None:
    """Stable per-journey anchor: the full ``JourneyDetailRef.ref``.

    Verified against a live RMV response: the ref is unique per journey and
    ends with ``#``, so taking a "suffix after the last #" would be empty.
    """
    ref = departure.get("JourneyDetailRef")
    if isinstance(ref, dict):
        value = ref.get("ref")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _first_product(departure: dict[str, Any]) -> dict[str, Any] | None:
    """HAPI sends ``Product`` as a list; older dialects as a single object."""
    product = departure.get("Product")
    if isinstance(product, list):
        product = product[0] if product else None
    return product if isinstance(product, dict) else None


def parse_departure(departure: dict[str, Any]) -> Trip:
    """Map one HAFAS ``Departure`` entry onto a normalized :class:`Trip`.

    HAPI exposes no separate VDV identity: a missing ``rtTime`` means "no
    realtime at all", so ``has_vdv`` equals ``has_prediction`` and
    ``never_predicted`` cannot be derived from this source (stays 0).
    """
    rt_time = departure.get("rtTime")
    planned_time = departure.get("time")
    delay = _parse_delay_minutes(departure.get("date"), planned_time, departure.get("rtDate"), rt_time)
    has_prediction = rt_time is not None
    product = _first_product(departure)
    line = (product.get("line") or product.get("name")) if product else None
    line = line or departure.get("name")
    admin = product.get("admin") if product else None

    return Trip(
        source_id=str(admin) if admin else None,
        journey_ref=_journey_anchor(departure),
        line=str(line) if line is not None else None,
        has_operator_data=product is not None,
        has_vdv=has_prediction,
        has_prediction=has_prediction,
        delay_minutes=delay,
        ever_predicted=True,
        is_extra=departure.get("JourneyStatus") == "A",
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
        with httpx.Client(timeout=self._timeout) as client:
            for ext_id in self._stop_ext_ids:
                try:
                    payload = self._get_board(client, ext_id)
                except httpx.HTTPStatusError as exc:
                    # Status + stop only: the URL would contain the access key.
                    raise SourceError(f"HAPI HTTP {exc.response.status_code} for stop {ext_id}") from None
                except httpx.HTTPError as exc:
                    # `from None` drops the chained original, whose text holds the URL.
                    raise SourceError(f"HAPI request failed for stop {ext_id}: {redact(str(exc))}") from None
                trips.extend(parse_board(payload))

        return FetchResult(
            key=self.key,
            trips=merge_journeys(trips),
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
