"""ev_report adapter (HAFAS RT report of all currently visible trips).

The report is a semicolon-separated, fully quoted UTF-8 CSV with one row per
visible trip. Its address is internal and is read only from the env file
(``EV_REPORT_URL``); it never appears in the repository, in logs or in stored
error messages.

Mapping (verified against a live report, 2026-12-09; rules in
docs/entscheidungen.md):

* ``fid`` is the journey (``journey_ref``); its suffix after ``#`` names the
  data supplier and becomes ``source_id``. Rows without FID have no identity.
* ``op_short`` empty means no operator (schedule) data: an extra trip.
* ``curr_delay`` numeric means a prediction; empty means none (not 0).
* VDV identity: FID, ``quelle`` or a delay present.
* Mandatory: ``info_EV`` contains "verpflichtende Lieferung" (also "lokal ...",
  "... (Schiene)").
* ``schedule_key`` = line, first stop, departure date+time, last stop; used to
  find scheduled/extra duplicates.
* The same FID in several rows is one journey (``merge_journeys``).
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime

import httpx

from better_ride.logging_setup import get_logger
from better_ride.model import FetchResult, SourceKey, Trip
from better_ride.sources.base import Source, SourceError
from better_ride.sources.merge import merge_journeys

log = get_logger(__name__)

# Rows at or above this count mean the report may be truncated, so absence of
# a trip is not interpretable (flagged as ``limit_hit``).
EV_REPORT_ROW_LIMIT = 9000

REQUIRED_COLUMNS = (
    "name",
    "fid",
    "quelle",
    "fstopno",
    "fdep",
    "fdepdate",
    "lstopno",
    "curr_delay",
    "info_EV",
    "op_short",
)

_MANDATORY_MARKER = "verpflichtende Lieferung"


def _clean(value: str | None) -> str:
    return (value or "").strip()


def _parse_delay(value: str) -> int | None:
    """Whole minutes, or ``None`` for "no prediction" (empty or unreadable)."""
    if not value:
        return None
    try:
        return round(float(value.replace(",", ".")))
    except ValueError:
        return None


def parse_row(row: dict[str, str]) -> Trip:
    """Map one report row onto a normalized :class:`Trip`."""
    fid = _clean(row.get("fid"))
    quelle = _clean(row.get("quelle"))
    name = _clean(row.get("name"))
    fdep = _clean(row.get("fdep"))
    delay = _parse_delay(_clean(row.get("curr_delay")))
    has_operator = bool(_clean(row.get("op_short")))
    supplier = fid.partition("#")[2] if "#" in fid else ""
    first_stop = _clean(row.get("fstopno"))
    last_stop = _clean(row.get("lstopno"))
    departure = f"{_clean(row.get('fdepdate'))} {fdep}"
    schedule_key = f"{name}|{first_stop}|{departure}|{last_stop}"

    return Trip(
        source_id=supplier or quelle or None,
        journey_ref=fid or None,
        line=name or None,
        schedule_key=schedule_key if name and fdep else None,
        has_operator_data=has_operator,
        has_vdv=bool(fid or quelle or delay is not None),
        has_prediction=delay is not None,
        delay_minutes=delay,
        ever_predicted=True,
        is_extra=not has_operator,
        is_mandatory=_MANDATORY_MARKER in _clean(row.get("info_EV")),
        start_time=fdep or None,
    )


def parse_report(text: str) -> tuple[list[Trip], int]:
    """Parse the whole report. Returns (journeys, raw row count).

    Raises :class:`SourceError` if the content is empty or lacks a required
    column (format change or an error page instead of the report).
    """
    if not text.strip():
        raise SourceError("ev_report is empty")
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")), delimiter=";")
    header = reader.fieldnames or []
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        raise SourceError(f"ev_report format changed, missing columns: {', '.join(missing)}")
    rows = [parse_row(row) for row in reader]
    return merge_journeys(rows), len(rows)


class EvReportSource(Source):
    """Polls the ev_report CSV (all visible trips of one HAFAS system)."""

    name = "ev_report"

    def __init__(
        self,
        key: SourceKey,
        *,
        url: str | None,
        timeout_seconds: float = 60.0,
        enabled: bool = True,
    ) -> None:
        super().__init__(key, enabled=enabled)
        self._url = url
        self._timeout = timeout_seconds

    def fetch(self) -> FetchResult:
        if not self._url:
            raise SourceError("ev_report URL not configured (EV_REPORT_URL).")
        try:
            with httpx.Client(timeout=self._timeout) as client:
                response = client.get(self._url)
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # Status only: the URL is internal and must not be stored.
            raise SourceError(f"ev_report HTTP {exc.response.status_code}") from None
        except httpx.HTTPError as exc:
            # `from None` drops the chained original, whose text holds the URL.
            raise SourceError(f"ev_report request failed ({type(exc).__name__})") from None

        observed_at = datetime.now(UTC)
        trips, row_count = parse_report(response.content.decode("utf-8", errors="replace"))
        log.info("ev_report: %d rows, %d journeys", row_count, len(trips))
        return FetchResult(
            key=self.key,
            trips=trips,
            row_limit=EV_REPORT_ROW_LIMIT,
            limit_hit=row_count >= EV_REPORT_ROW_LIMIT,
            observed_at=observed_at,
        )
