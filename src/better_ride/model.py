"""Normalized domain model shared by every source adapter.

Every adapter maps its raw payload onto :class:`Trip`, so the KPI computation
(:mod:`better_ride.kpi`) never needs to know which source the data came from.

Interpretation rules carried over from oepnvpulse (see docs/entscheidungen.md):

* Source IDs are *system-local*. The same number in two sources is not the
  same vehicle/trip. Within one source, a journey is identified by
  ``journey_ref`` (ev_report: the full FID, HAPI: ``JourneyDetailRef.ref``).
  The FID suffix after ``#`` names the data supplier, not the journey; it is
  kept as ``source_id`` (decision 2026-12-09).
* ``schedule_key`` describes the planned run (line, first stop, departure,
  last stop). A scheduled and an extra trip with the same key are a duplicate.
* Absence of a trip does not by itself mean a cancellation.
* If a fetch hit the row limit, absence is explicitly *not* interpretable;
  the collector records ``limit_hit`` so KPIs from such a snapshot can be
  flagged instead of silently trusted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime


@dataclass(frozen=True, slots=True)
class Trip:
    """One visible trip in a single source snapshot, normalized.

    All fields are optional except the identity hints, because sources differ
    in what they expose. ``None`` means "source did not say", which is
    deliberately distinct from a concrete value (e.g. ``delay_minutes=None``
    "no prediction" vs ``delay_minutes=0`` "on time").
    """

    # --- identity (all system-local) ---
    source_id: str | None = None
    journey_ref: str | None = None
    line: str | None = None
    schedule_key: str | None = None

    # --- schedule / operator data ("op_*" in ev_report) ---
    has_operator_data: bool = False

    # --- realtime / prediction ---
    has_vdv: bool = False
    has_prediction: bool = False
    delay_minutes: int | None = None
    ever_predicted: bool = True

    # --- classification ---
    is_extra: bool = False
    is_mandatory: bool = False

    # --- timing ---
    start_time: str | None = None
    last_seen: datetime | None = None
    service_day: date | None = None  # Betriebstag (ev_report ``opdate``)


@dataclass(frozen=True, slots=True)
class SourceKey:
    """Identifies which diagnostic context / collector / source a snapshot belongs to.

    ``context`` (e.g. ``hrt1``, ``hrt2``) and ``system_id`` (the logical
    collector data room) are two independent dimensions, n:m related, exactly
    as oepnvpulse states. Keeping them separate from the start makes the tool
    multi-tenant without a later schema change.
    """

    context: str
    system_id: str
    source: str  # "hapi", "ev_report", "rtcockpit", "gtfs_rt", ...


@dataclass(frozen=True, slots=True)
class TripDayRecord:
    """One journey on one service day, as seen in one snapshot.

    The store folds these into the day memory (``trip_day``): smallest and
    largest delay, number of sightings, VDV ever seen. The columns mirror what
    the weekly RBL evaluation uses (decision 2026-12-09).

    ``journey_key`` is the FID; rows without FID get ``~`` + planned run, so
    they are kept apart but can never collide with a real FID.
    """

    service_day: date
    journey_key: str
    fid: str | None
    line: str | None
    product: str | None
    quelle: str | None
    info_ev: str | None
    op_short: str | None
    op_full: str | None
    first_stop_no: str | None
    first_stop_name: str | None
    first_departure: str | None
    last_stop_no: str | None
    last_stop_name: str | None
    last_arrival: str | None
    is_extra: bool
    has_vdv: bool
    min_delay: int | None
    max_delay: int | None
    # Kept for the weekly file (decision 2026-12-10); raw text as delivered, e.g. "10.12.26".
    first_departure_date: str | None = None
    last_arrival_date: str | None = None
    op_long: str | None = None


@dataclass(frozen=True, slots=True)
class FetchResult:
    """What a source adapter returns for one poll."""

    key: SourceKey
    trips: list[Trip] = field(default_factory=list)
    day_records: list[TripDayRecord] = field(default_factory=list)
    row_limit: int | None = None
    limit_hit: bool = False
    observed_at: datetime | None = None
