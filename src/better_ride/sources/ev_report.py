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
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime

import httpx

from better_ride.logging_setup import get_logger
from better_ride.model import FetchResult, SourceKey, Trip, TripDayRecord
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
    "opdate",
)

_SERVICE_DAY_FORMATS = ("%d.%m.%y", "%d.%m.%Y", "%Y-%m-%d")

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


def _parse_service_day(value: str) -> date | None:
    """Betriebstag from ``opdate`` (``09.12.26``, ``09.12.2026``, ``2026-12-09``), else ``None``."""
    for fmt in _SERVICE_DAY_FORMATS:
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def _optional(row: dict[str, str], column: str) -> str | None:
    return _clean(row.get(column)) or None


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
        ever_predicted=delay is not None,  # widened by the day memory in the collector
        is_extra=not has_operator,
        is_mandatory=_MANDATORY_MARKER in _clean(row.get("info_EV")),
        start_time=fdep or None,
        service_day=_parse_service_day(_clean(row.get("opdate"))),
    )


def parse_day_record(row: dict[str, str], trip: Trip) -> TripDayRecord | None:
    """Day-memory record for one row; ``None`` if the service day is unreadable."""
    if trip.service_day is None:
        return None
    fid = _optional(row, "fid")
    planned = "|".join(_clean(row.get(c)) for c in ("name", "fstopno", "fdepdate", "fdep", "lstopno"))
    return TripDayRecord(
        service_day=trip.service_day,
        journey_key=fid or f"~{planned}",
        fid=fid,
        line=trip.line,
        product=_optional(row, "prod"),
        quelle=_optional(row, "quelle"),
        info_ev=_optional(row, "info_EV"),
        op_short=_optional(row, "op_short"),
        op_full=_optional(row, "op_full"),
        first_stop_no=_optional(row, "fstopno"),
        first_stop_name=_optional(row, "fstopname"),
        first_departure=_optional(row, "fdep"),
        last_stop_no=_optional(row, "lstopno"),
        last_stop_name=_optional(row, "lstopname"),
        last_arrival=_optional(row, "larr"),
        is_extra=trip.is_extra,
        has_vdv=trip.has_vdv,
        min_delay=trip.delay_minutes,
        max_delay=trip.delay_minutes,
        first_departure_date=_optional(row, "fdepdate"),
        last_arrival_date=_optional(row, "larrdate"),
        op_long=_optional(row, "op_long"),
    )


def _merge_records(a: TripDayRecord, b: TripDayRecord) -> TripDayRecord:
    """Same journey twice in one snapshot: keep the first row's data, widen min/max."""
    lows = [d for d in (a.min_delay, b.min_delay) if d is not None]
    highs = [d for d in (a.max_delay, b.max_delay) if d is not None]
    return replace(
        a,
        has_vdv=a.has_vdv or b.has_vdv,
        is_extra=a.is_extra or b.is_extra,
        min_delay=min(lows) if lows else None,
        max_delay=max(highs) if highs else None,
    )


@dataclass(frozen=True, slots=True)
class ParsedReport:
    """Result of parsing one report."""

    trips: list[Trip]
    row_count: int
    day_records: list[TripDayRecord] = field(default_factory=list)
    skipped_day_rows: int = 0  # rows without a readable service day (no day record)


def parse_report(text: str) -> ParsedReport:
    """Parse the whole report into journeys and day-memory records.

    Raises :class:`SourceError` if the content is empty or lacks a required
    column (format change or an error page instead of the report).
    """
    if not text.strip():
        raise SourceError("ev_report is empty")
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")), delimiter=";")
    header = reader.fieldnames or []
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        raise SourceError(f"ev_report format changed, missing columns: {', '.join(missing)}")

    trips: list[Trip] = []
    records: dict[tuple[date, str], TripDayRecord] = {}
    skipped = 0
    for row in reader:
        trip = parse_row(row)
        trips.append(trip)
        record = parse_day_record(row, trip)
        if record is None:
            skipped += 1
            continue
        key = (record.service_day, record.journey_key)
        records[key] = _merge_records(records[key], record) if key in records else record
    return ParsedReport(
        trips=merge_journeys(trips),
        row_count=len(trips),
        day_records=list(records.values()),
        skipped_day_rows=skipped,
    )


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
        parsed = parse_report(response.content.decode("utf-8", errors="replace"))
        log.info(
            "ev_report: %d rows, %d journeys, %d day records, %d rows without service day",
            parsed.row_count,
            len(parsed.trips),
            len(parsed.day_records),
            parsed.skipped_day_rows,
        )
        return FetchResult(
            key=self.key,
            trips=parsed.trips,
            day_records=parsed.day_records,
            row_limit=EV_REPORT_ROW_LIMIT,
            limit_hit=parsed.row_count >= EV_REPORT_ROW_LIMIT,
            observed_at=observed_at,
        )
