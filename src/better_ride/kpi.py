"""KPI computation -- the single source of truth for every metric.

Every view (dashboard, JSON API, CSV export, history writer) uses these
functions. No metric is ever recomputed elsewhere. New views are checked
against these numbers.

The metric set mirrors the oepnvpulse live key figures.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from enum import StrEnum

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
