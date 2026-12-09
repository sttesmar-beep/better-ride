"""KPI computation: edge cases first, then determinism."""

from __future__ import annotations

from better_ride.kpi import (
    DELAY_HIGH_MINUTES,
    DELAY_SEVERE_MINUTES,
    Metric,
    compute_kpis,
    count_duplicate_trips,
    top_delayed,
)
from tests.factories import make_trip, random_trips


def test_empty_input_gives_all_zero() -> None:
    kpis = compute_kpis([])
    assert set(kpis) == set(Metric)
    assert all(v == 0 for v in kpis.values())


def test_without_prediction_distinguishes_none_from_zero() -> None:
    on_time = make_trip(has_prediction=True, delay_minutes=0)
    no_pred = make_trip(has_prediction=False, delay_minutes=None)
    kpis = compute_kpis([on_time, no_pred])
    assert kpis[Metric.VISIBLE_TRIPS] == 2
    assert kpis[Metric.WITHOUT_PREDICTION] == 1  # only the None one


def test_without_prediction_needs_vdv_identity() -> None:
    # oepnvpulse rule (decision 2026-12-09): "Ohne Prognose" = has FID/VDV, no delay.
    # A trip without any VDV identity is "Ohne VDV", not "Ohne Prognose".
    no_vdv = make_trip(has_vdv=False, has_prediction=False, delay_minutes=None)
    vdv_no_pred = make_trip(has_vdv=True, has_prediction=False, delay_minutes=None)
    extra_vdv_no_pred = make_trip(has_vdv=True, has_prediction=False, delay_minutes=None, is_extra=True)
    kpis = compute_kpis([no_vdv, vdv_no_pred, extra_vdv_no_pred])
    assert kpis[Metric.WITHOUT_PREDICTION] == 2
    assert kpis[Metric.WITHOUT_VDV] == 1


def test_delay_thresholds_are_inclusive_and_nested() -> None:
    just_under = make_trip(delay_minutes=DELAY_HIGH_MINUTES - 1)
    at_high = make_trip(delay_minutes=DELAY_HIGH_MINUTES)
    at_severe = make_trip(delay_minutes=DELAY_SEVERE_MINUTES)
    kpis = compute_kpis([just_under, at_high, at_severe])
    assert kpis[Metric.DELAY_GE_HIGH] == 2  # at_high and at_severe
    assert kpis[Metric.DELAY_GE_SEVERE] == 1  # only at_severe


def test_without_vdv_counts_scheduled_only() -> None:
    scheduled_no_vdv = make_trip(has_vdv=False, is_extra=False)
    extra_no_vdv = make_trip(has_vdv=False, is_extra=True)
    kpis = compute_kpis([scheduled_no_vdv, extra_no_vdv])
    assert kpis[Metric.WITHOUT_VDV] == 1


def test_never_predicted_requires_vdv_and_no_history() -> None:
    seen_vdv_never_pred = make_trip(has_vdv=True, has_prediction=False, ever_predicted=False)
    seen_vdv_had_pred = make_trip(has_vdv=True, has_prediction=False, ever_predicted=True)
    kpis = compute_kpis([seen_vdv_never_pred, seen_vdv_had_pred])
    assert kpis[Metric.NEVER_PREDICTED] == 1
    assert kpis[Metric.WITHOUT_PREDICTION] == 2


def test_duplicate_trips_match_scheduled_and_extra_on_schedule_key() -> None:
    sched = make_trip(journey_ref="X#SRC1", schedule_key="Bus 1|100|14:30|200", is_extra=False)
    extra = make_trip(journey_ref=None, schedule_key="Bus 1|100|14:30|200", is_extra=True)
    other = make_trip(journey_ref=None, schedule_key="Bus 1|100|14:45|200", is_extra=True)
    assert count_duplicate_trips([sched, extra, other]) == 1


def test_duplicate_ignores_missing_schedule_key() -> None:
    sched = make_trip(schedule_key=None, is_extra=False)
    extra = make_trip(schedule_key=None, is_extra=True)
    assert count_duplicate_trips([sched, extra]) == 0


def test_same_journey_ref_is_not_a_duplicate_by_itself() -> None:
    # journey_ref identifies one journey; only schedule_key pairs Soll and Zusatz.
    sched = make_trip(journey_ref="X#SRC1", schedule_key=None, is_extra=False)
    extra = make_trip(journey_ref="X#SRC1", schedule_key=None, is_extra=True)
    assert count_duplicate_trips([sched, extra]) == 0


def test_top_delayed_is_deterministic_and_bounded() -> None:
    trips = random_trips(200)
    top = top_delayed(trips, limit=5)
    assert len(top) <= 5
    delays = [t.delay_minutes for t in top]
    assert delays == sorted(delays, reverse=True)
    # stable: same input, same order
    assert [t.line for t in top] == [t.line for t in top_delayed(trips, limit=5)]


def test_counts_never_exceed_visible() -> None:
    trips = random_trips(500)
    kpis = compute_kpis(trips)
    visible = kpis[Metric.VISIBLE_TRIPS]
    assert visible == 500
    for metric, value in kpis.items():
        assert 0 <= value <= visible, metric
