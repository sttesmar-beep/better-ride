"""KPI computation -- the single source of truth for every metric.

Every view (dashboard, JSON API, CSV export, history writer) uses these
functions. No metric is ever recomputed elsewhere. New views are checked
against these numbers.

The metric set mirrors the oepnvpulse live key figures.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from typing import Any

from better_ride.model import Trip

# Delay thresholds in minutes, kept here so the dashboard and the history
# writer cannot drift apart.
DELAY_HIGH_MINUTES = 10
DELAY_SEVERE_MINUTES = 30


class Metric(StrEnum):
    """Stable machine names for the stored KPIs (German labels live in the UI)."""

    VISIBLE_TRIPS = "visible_trips"
    WITH_OPERATOR_DATA = "with_operator_data"
    WITHOUT_PREDICTION = "without_prediction"
    NEVER_PREDICTED = "never_predicted"
    WITHOUT_VDV = "without_vdv"
    DELAY_GE_HIGH = "delay_ge_high"
    DELAY_GE_SEVERE = "delay_ge_severe"
    EXTRA_TRIPS = "extra_trips"
    DUPLICATE_TRIPS = "duplicate_trips"
    MANDATORY_TRIPS = "mandatory_trips"


def _is_scheduled(trip: Trip) -> bool:
    """A scheduled (Soll) trip, i.e. not an extra trip."""
    return not trip.is_extra


def count_duplicate_trips(trips: Sequence[Trip]) -> int:
    """Exact scheduled/extra pairs visible at the same time.

    A duplicate is counted when a scheduled trip and an extra trip share the
    same planned run (``schedule_key``: line, first stop, departure, last
    stop). Counted once per colliding key, matching oepnvpulse's "exakte
    Soll-/Zusatz-Paare". Trips without a key are never paired.
    """
    scheduled: set[str] = set()
    extra: set[str] = set()
    for trip in trips:
        if trip.schedule_key is None:
            continue
        bucket = extra if trip.is_extra else scheduled
        bucket.add(trip.schedule_key)
    return len(scheduled & extra)


def compute_kpis(trips: Sequence[Trip]) -> dict[Metric, int]:
    """Compute every KPI for one snapshot's trips.

    Rules:

    * ``WITHOUT_VDV`` counts only scheduled trips (matches oepnvpulse's
      "Ohne VDV (Soll)").
    * ``WITHOUT_PREDICTION`` is "has a VDV identity (FID) but no numeric
      delay right now" (oepnvpulse rule, decision 2026-12-09). Trips without
      any VDV identity are counted in ``WITHOUT_VDV`` instead, not here.
    * ``NEVER_PREDICTED`` is the subset that has a VDV identity but has never
      yet produced a numeric delay.
    * Delay buckets use ``>=`` thresholds and only trips with a prediction.
    """
    visible = len(trips)
    with_operator = 0
    without_prediction = 0
    never_predicted = 0
    without_vdv = 0
    delay_high = 0
    delay_severe = 0
    extra = 0
    mandatory = 0

    for trip in trips:
        if trip.has_operator_data:
            with_operator += 1
        if trip.is_extra:
            extra += 1
        if trip.is_mandatory:
            mandatory += 1
        if trip.has_vdv and (not trip.has_prediction or trip.delay_minutes is None):
            without_prediction += 1
            if not trip.ever_predicted:
                never_predicted += 1
        if _is_scheduled(trip) and not trip.has_vdv:
            without_vdv += 1
        if trip.delay_minutes is not None:
            if trip.delay_minutes >= DELAY_SEVERE_MINUTES:
                delay_severe += 1
            if trip.delay_minutes >= DELAY_HIGH_MINUTES:
                delay_high += 1

    return {
        Metric.VISIBLE_TRIPS: visible,
        Metric.WITH_OPERATOR_DATA: with_operator,
        Metric.WITHOUT_PREDICTION: without_prediction,
        Metric.NEVER_PREDICTED: never_predicted,
        Metric.WITHOUT_VDV: without_vdv,
        Metric.DELAY_GE_HIGH: delay_high,
        Metric.DELAY_GE_SEVERE: delay_severe,
        Metric.EXTRA_TRIPS: extra,
        Metric.DUPLICATE_TRIPS: count_duplicate_trips(trips),
        Metric.MANDATORY_TRIPS: mandatory,
    }


def top_delayed(trips: Iterable[Trip], limit: int = 20) -> list[Trip]:
    """Trips with the highest current delay, deterministically ordered.

    Sort is by delay descending, then by line and source_id ascending so the
    output is stable for equal delays.
    """
    with_delay = [t for t in trips if t.delay_minutes is not None]
    return sorted(
        with_delay,
        key=lambda t: (-(t.delay_minutes or 0), t.line or "", t.source_id or ""),
    )[:limit]


class RblCategory(StrEnum):
    """Per-journey-and-day category of the weekly RBL evaluation (decision 2026-12-09).

    Checked in this order, exactly one applies. Same rule as rbl-auswertung,
    so the day memory can be compared against a weekly file.
    """

    WITHOUT_VDV = "without_vdv"  # 1_Ohne_Ist_Daten
    NOT_RATEABLE = "not_rateable"  # 5_Nicht_bewertbar
    VDV_WITHOUT_PREDICTION = "vdv_without_prediction"  # 2_VDV_ohne_Prognose
    BOTH_VALUES = "both_values"  # 4_Min_und_Max_Verspaetung_vorhanden
    ONE_VALUE = "one_value"  # 3_Nur_ein_Verspaetungswert


def rbl_category(
    has_vdv: bool | None,
    min_delay: float | None,
    max_delay: float | None,
    *,
    unreadable_delay: bool = False,
) -> RblCategory:
    """Category of one journey on one day.

    ``has_vdv=None`` or ``unreadable_delay`` (text, decimal comma, inf in the
    source file) make the journey not rateable.
    """
    if has_vdv is False:
        return RblCategory.WITHOUT_VDV
    if has_vdv is None or unreadable_delay:
        return RblCategory.NOT_RATEABLE
    if min_delay is None and max_delay is None:
        return RblCategory.VDV_WITHOUT_PREDICTION
    if min_delay is not None and max_delay is not None:
        return RblCategory.BOTH_VALUES
    return RblCategory.ONE_VALUE


# "Immer 0 Min." needs at least this many sightings (rbl-auswertung rule).
ALWAYS_ZERO_MIN_SIGHTINGS = 2


def is_always_zero(min_delay: float | None, max_delay: float | None, sightings: int | None) -> bool:
    """Prediction formally present but exactly 0 at every sighting (likely just the timetable)."""
    return min_delay == 0 and max_delay == 0 and (sightings or 0) >= ALWAYS_ZERO_MIN_SIGHTINGS


# --- summaries of the day memory (stage 4.1, rules as rbl-auswertung) ---


@dataclass(frozen=True, slots=True)
class TripDayProfile:
    """A group of journey-days with identical raw attributes, and how many there are.

    The store only counts by raw attributes; every rule (category, "Immer 0")
    is applied here, so the rules stay in this module.
    """

    operator: str | None
    is_extra: bool
    has_vdv: bool
    has_min: bool
    has_max: bool
    zero_only: bool  # smallest and largest delay both exactly 0
    sightings: int  # capped at ALWAYS_ZERO_MIN_SIGHTINGS (more makes no difference)
    count: int = 1
    line: str | None = None  # only filled when grouped by line
    quelle: str | None = None  # only filled when grouped by ITCS/RBL source
    service_day: date | None = None  # only filled when grouped by service day


def profile_from_row(row: Mapping[str, Any]) -> TripDayProfile:
    """Profile of a single ``trip_day`` row (count 1)."""
    lo, hi = row["min_delay"], row["max_delay"]
    return TripDayProfile(
        operator=(row["op_full"] or "").strip() or None,
        is_extra=bool(row["is_extra"]),
        has_vdv=bool(row["has_vdv"]),
        has_min=lo is not None,
        has_max=hi is not None,
        zero_only=lo == 0 and hi == 0,
        sightings=min(int(row["sightings"]), ALWAYS_ZERO_MIN_SIGHTINGS),
        line=(row.get("line") or "").strip() or None,
        quelle=(row.get("quelle") or "").strip() or None,
    )


def profile_category(profile: TripDayProfile) -> RblCategory:
    """Category of a profile (only presence of the delay values matters)."""
    return rbl_category(profile.has_vdv, 0.0 if profile.has_min else None, 0.0 if profile.has_max else None)


_NO_PREDICTION = (RblCategory.WITHOUT_VDV, RblCategory.VDV_WITHOUT_PREDICTION)
_NO_BASIS = (RblCategory.WITHOUT_VDV, RblCategory.NOT_RATEABLE)


@dataclass(slots=True)
class TripDaySummary:
    """Counts and shares for a set of journey-days (one operator, or all)."""

    trips: int = 0
    categories: Counter[RblCategory] = field(default_factory=Counter)
    always_zero: int = 0
    always_zero_basis: int = 0  # complete predictions seen at least twice
    extra: int = 0
    extra_without_prediction: int = 0

    @property
    def _no_basis(self) -> bool:
        """Only journeys without VDV or not rateable: prediction shares have no basis."""
        return sum(self.categories[c] for c in _NO_BASIS) == self.trips

    def share(self, category: RblCategory) -> float | None:
        """Share of one category; ``None`` if there are no trips, or if a prediction
        share has no basis (nothing delivered: "nicht bewertbar" instead of 0 %)."""
        if not self.trips:
            return None
        if category not in _NO_BASIS and self._no_basis:
            return None
        return self.categories[category] / self.trips

    @property
    def no_realtime_share(self) -> float | None:
        """ "Keine Echtzeitinformation in der Auskunft": without VDV + VDV without prediction."""
        if not self.trips:
            return None
        return sum(self.categories[c] for c in _NO_PREDICTION) / self.trips

    @property
    def always_zero_share_of_basis(self) -> float | None:
        """ "Immer 0 Min." among complete predictions seen at least twice (its own view)."""
        return self.always_zero / self.always_zero_basis if self.always_zero_basis else None

    @property
    def always_zero_share(self) -> float | None:
        if not self.trips or self._no_basis:
            return None
        return self.always_zero / self.trips


def summarize(profiles: Iterable[TripDayProfile]) -> TripDaySummary:
    """Fold profiles into one summary."""
    summary = TripDaySummary()
    for p in profiles:
        category = profile_category(p)
        summary.trips += p.count
        summary.categories[category] += p.count
        if is_always_zero(0 if p.zero_only else None, 0 if p.zero_only else None, p.sightings):
            summary.always_zero += p.count
        if category == RblCategory.BOTH_VALUES and p.sightings >= ALWAYS_ZERO_MIN_SIGHTINGS:
            summary.always_zero_basis += p.count
        if p.is_extra:
            summary.extra += p.count
            if category in _NO_PREDICTION:
                summary.extra_without_prediction += p.count
    return summary


def summarize_by[K: Hashable](
    profiles: Iterable[TripDayProfile], key: Callable[[TripDayProfile], K]
) -> list[tuple[K, TripDaySummary]]:
    """One summary per group, worst complete-prediction share first.

    Order: share of complete predictions ascending (no basis last), then more
    trips first, then the group key (``None`` parts after named ones).
    Deterministic.
    """
    groups: dict[K, list[TripDayProfile]] = {}
    for p in profiles:
        groups.setdefault(key(p), []).append(p)
    rows = [(k, summarize(ps)) for k, ps in groups.items()]

    def name_order(k: K) -> tuple[tuple[bool, str], ...]:
        parts = k if isinstance(k, tuple) else (k,)
        return tuple((part is None, str(part or "")) for part in parts)

    def order(item: tuple[K, TripDaySummary]) -> tuple[bool, float, int, tuple[tuple[bool, str], ...]]:
        k, s = item
        share = s.share(RblCategory.BOTH_VALUES)
        return (share is None, share or 0.0, -s.trips, name_order(k))

    return sorted(rows, key=order)


def summarize_by_operator(profiles: Iterable[TripDayProfile]) -> list[tuple[str | None, TripDaySummary]]:
    """One summary per operator (``None`` = without operator), worst first."""
    return summarize_by(profiles, lambda p: p.operator)


def exclude_operators(
    profiles: Sequence[TripDayProfile], hidden: Collection[str]
) -> tuple[list[TripDayProfile], int]:
    """Drop blacklisted operators. Returns (kept profiles, number of hidden journeys)."""
    if not hidden:
        return list(profiles), 0
    kept = [p for p in profiles if p.operator not in hidden]
    return kept, sum(p.count for p in profiles if p.operator in hidden)


def with_vdv_only(profiles: Iterable[TripDayProfile]) -> list[TripDayProfile]:
    """Journeys with VDV data only: without VDV there is no ITCS/RBL source to group by."""
    return [p for p in profiles if p.has_vdv]


def rank_always_zero[K: Hashable](
    rows: Iterable[tuple[K, TripDaySummary]], *, min_basis: int
) -> list[tuple[K, TripDaySummary]]:
    """Groups with at least ``min_basis`` complete predictions (seen twice), most
    "Immer 0 Min." first; ties: larger basis first, then the key. Deterministic."""
    kept = [(k, s) for k, s in rows if s.always_zero_basis >= max(1, min_basis)]

    def order(item: tuple[K, TripDaySummary]) -> tuple[float, int, str]:
        k, s = item
        return (-(s.always_zero_share_of_basis or 0.0), -s.always_zero_basis, repr(k))

    return sorted(kept, key=order)


def row_category(row: Mapping[str, Any]) -> RblCategory:
    """Category of a single ``trip_day`` row (same rule as for the summaries)."""
    return profile_category(profile_from_row(row))


# --- stage 4.3: same planned run several times, data quality ---


class DuplicateKind(StrEnum):
    """Why several journeys of one day share a planned run (line, first stop, departure, last stop)."""

    SCHEDULED_AND_EXTRA = "scheduled_and_extra"  # a Soll and a Zusatz trip: "Doppelfahrt" as in the KPI
    DOUBLE_DELIVERY = "double_delivery"  # only Soll (or only Zusatz) trips: delivered more than once


@dataclass(frozen=True, slots=True)
class ScheduleGroup:
    kind: DuplicateKind
    rows: list[Mapping[str, Any]]


_SCHEDULE_FIELDS = ("service_day", "line", "first_stop_no", "first_departure", "last_stop_no")


def schedule_groups(rows: Iterable[Mapping[str, Any]]) -> list[ScheduleGroup]:
    """Journey-days sharing one planned run on the same day, two or more per group.

    Same rule as :func:`count_duplicate_trips`: a Soll and a Zusatz trip on one run
    is a "Doppelfahrt"; several trips of the same kind are a double delivery.
    Rows with an incomplete run are never grouped. Sorted by day, line, departure;
    inside a group Soll first, then journey key. Deterministic.
    """
    groups: dict[tuple[str, ...], list[Mapping[str, Any]]] = {}
    for row in rows:
        key = tuple(str(row.get(f) or "").strip() for f in _SCHEDULE_FIELDS)
        if all(key):
            groups.setdefault(key, []).append(row)
    result = []
    for key in sorted(k for k, members in groups.items() if len(members) > 1):
        members = sorted(groups[key], key=lambda r: (bool(r["is_extra"]), str(r["journey_key"])))
        extras = {bool(r["is_extra"]) for r in members}
        kind = DuplicateKind.SCHEDULED_AND_EXTRA if extras == {True, False} else DuplicateKind.DOUBLE_DELIVERY
        result.append(ScheduleGroup(kind, members))
    return result


def quality_shares(counts: Mapping[str, int]) -> dict[str, float | None]:
    """Share of each data-quality count among ``counts["trips"]`` (``None`` without trips)."""
    total = counts["trips"]
    return {name: (n / total if total else None) for name, n in counts.items() if name != "trips"}
