"""Summaries of the day memory (stage 4.1), rules as in rbl-auswertung."""

from __future__ import annotations

import pytest

from better_ride.kpi import (
    RblCategory,
    TripDayProfile,
    profile_from_row,
    summarize,
    summarize_by_operator,
)


def _p(
    operator: str | None = "Bus GmbH",
    *,
    vdv: bool = True,
    lo: bool = True,
    hi: bool = True,
    zero: bool = False,
    sightings: int = 2,
    extra: bool = False,
    n: int = 1,
) -> TripDayProfile:
    return TripDayProfile(
        operator=operator,
        is_extra=extra,
        has_vdv=vdv,
        has_min=lo,
        has_max=hi,
        zero_only=zero,
        sightings=sightings,
        count=n,
    )


def test_empty_summary() -> None:
    s = summarize([])
    assert s.trips == 0
    assert s.share(RblCategory.BOTH_VALUES) is None
    assert s.no_realtime_share is None


def test_categories_and_shares() -> None:
    s = summarize(
        [
            _p(n=6),  # complete
            _p(lo=False, n=1),  # one value
            _p(lo=False, hi=False, n=2),  # VDV, no prediction
            _p(vdv=False, lo=False, hi=False, n=1),  # without VDV
        ]
    )
    assert s.trips == 10
    assert s.categories[RblCategory.BOTH_VALUES] == 6
    assert s.share(RblCategory.BOTH_VALUES) == pytest.approx(0.6)
    assert s.share(RblCategory.ONE_VALUE) == pytest.approx(0.1)
    assert s.share(RblCategory.VDV_WITHOUT_PREDICTION) == pytest.approx(0.2)
    assert s.share(RblCategory.WITHOUT_VDV) == pytest.approx(0.1)
    assert s.no_realtime_share == pytest.approx(0.3)  # without VDV + VDV without prediction


def test_always_zero_needs_two_sightings() -> None:
    s = summarize([_p(zero=True, sightings=2, n=3), _p(zero=True, sightings=1, n=4)])
    assert s.always_zero == 3
    assert s.always_zero_share == pytest.approx(3 / 7)


def test_nothing_delivered_is_not_rateable_not_zero() -> None:
    # rbl-auswertung rule: an operator that delivers nothing must not look "0 % bad but fine"
    s = summarize([_p(vdv=False, lo=False, hi=False, n=5)])
    assert s.share(RblCategory.WITHOUT_VDV) == pytest.approx(1.0)
    assert s.no_realtime_share == pytest.approx(1.0)
    assert s.share(RblCategory.BOTH_VALUES) is None
    assert s.share(RblCategory.VDV_WITHOUT_PREDICTION) is None
    assert s.always_zero_share is None


def test_extra_trips_without_prediction() -> None:
    s = summarize(
        [
            _p(extra=True, n=2),  # with prediction
            _p(extra=True, lo=False, hi=False, n=3),  # VDV no prediction
            _p(extra=True, vdv=False, lo=False, hi=False, n=1),  # no VDV
            _p(lo=False, hi=False, n=7),  # scheduled, not counted
        ]
    )
    assert s.extra == 6
    assert s.extra_without_prediction == 4


def test_by_operator_worst_first_and_deterministic() -> None:
    rows = summarize_by_operator(
        [
            _p("B-Bus", n=9),
            _p("B-Bus", lo=False, hi=False, n=1),  # 90 %
            _p("A-Bahn", lo=False, hi=False, n=5),
            _p("A-Bahn", n=5),  # 50 %
            _p("C-Tram", n=5),
            _p("C-Tram", lo=False, hi=False, n=5),  # 50 %, same share as A, same trips -> by name
            _p(None, vdv=False, lo=False, hi=False, n=4),  # nothing delivered -> share None, last
            _p("D-Rufbus", n=2),  # 100 %
        ]
    )
    assert [op for op, _ in rows] == ["A-Bahn", "C-Tram", "B-Bus", "D-Rufbus", None]
    assert sum(s.trips for _, s in rows) == 36


def test_by_operator_ties_on_share_prefer_more_trips() -> None:
    rows = summarize_by_operator([_p("Klein", lo=False, hi=False, n=1), _p("Groß", lo=False, hi=False, n=10)])
    assert [op for op, _ in rows] == ["Groß", "Klein"]


def test_profile_from_row() -> None:
    row = {
        "op_full": "  Bus GmbH ",
        "is_extra": False,
        "has_vdv": True,
        "min_delay": 0,
        "max_delay": 0,
        "sightings": 7,
    }
    p = profile_from_row(row)
    assert (p.operator, p.has_min, p.has_max, p.zero_only, p.sightings, p.count) == (
        "Bus GmbH",
        True,
        True,
        True,
        2,
        1,
    )
    assert profile_from_row({**row, "op_full": "  "}).operator is None
    assert profile_from_row({**row, "min_delay": None}).zero_only is False
