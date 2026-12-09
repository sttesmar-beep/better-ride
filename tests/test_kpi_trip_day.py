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


# --- stage 4.2 and blacklist ---

from better_ride.kpi import exclude_operators, summarize_by, with_vdv_only  # noqa: E402


def test_summarize_by_line_worst_first() -> None:
    profiles = [
        TripDayProfile("Bus GmbH", False, True, True, True, False, 2, 5, line="X1"),
        TripDayProfile("Bus GmbH", False, True, False, False, False, 2, 5, line="X1"),  # X1: 50 %
        TripDayProfile("Bus GmbH", False, True, True, True, False, 2, 3, line="7"),  # 7: 100 %
        TripDayProfile(
            "Tram AG", False, True, False, False, False, 2, 2, line="7"
        ),  # other operator, same line
    ]
    rows = summarize_by(profiles, lambda p: (p.operator, p.line))
    assert [k for k, _ in rows] == [("Tram AG", "7"), ("Bus GmbH", "X1"), ("Bus GmbH", "7")]
    assert [s.trips for _, s in rows] == [2, 10, 3]


def test_always_zero_basis_is_complete_predictions_seen_twice() -> None:
    s = summarize(
        [
            _p(zero=True, sightings=2, n=2),  # basis + always zero
            _p(sightings=2, n=3),  # basis
            _p(sightings=1, n=4),  # seen once: not basis
            _p(lo=False, hi=False, n=5),  # no prediction: not basis
        ]
    )
    assert s.always_zero_basis == 5
    assert s.always_zero_share_of_basis == pytest.approx(2 / 5)
    assert summarize([_p(sightings=1)]).always_zero_share_of_basis is None


def test_exclude_operators_counts_what_is_hidden() -> None:
    profiles = [_p("A", n=3), _p("B", n=4), _p(None, n=2)]
    kept, hidden = exclude_operators(profiles, {"B", "gibt es nicht"})
    assert [p.operator for p in kept] == ["A", None]
    assert hidden == 4
    assert exclude_operators(profiles, set()) == (profiles, 0)


def test_with_vdv_only() -> None:
    profiles = [_p(n=3), _p(vdv=False, lo=False, hi=False, n=4)]
    assert [p.count for p in with_vdv_only(profiles)] == [3]


def test_rank_always_zero_most_suspicious_first_with_min_basis() -> None:
    from better_ride.kpi import rank_always_zero, summarize_by

    profiles = [
        _p("A", n=8),
        _p("A", zero=True, n=2),  # 2 of 10 = 20 %
        _p("B", zero=True, n=3),  # 3 of 3 = 100 %, but basis 3 below minimum 5
        _p("C", zero=True, n=5),
        _p("C", n=5),  # 5 of 10 = 50 %
        _p("D", n=10),  # 0 of 10
        _p("E", lo=False, n=20),  # no basis at all
    ]
    rows = rank_always_zero(summarize_by(profiles, lambda p: p.operator), min_basis=5)
    assert [k for k, _ in rows] == ["C", "A", "D"]
    assert [s.always_zero_share_of_basis for _, s in rows] == [0.5, 0.2, 0.0]
    assert [k for k, _ in rank_always_zero(summarize_by(profiles, lambda p: p.operator), min_basis=1)] == [
        "B",
        "C",
        "A",
        "D",
    ]


def test_row_category_matches_profile_category() -> None:
    from better_ride.kpi import row_category

    row = {
        "op_full": "X",
        "is_extra": False,
        "has_vdv": True,
        "min_delay": 0,
        "max_delay": None,
        "sightings": 3,
    }
    assert row_category(row) == RblCategory.ONE_VALUE
    assert row_category({**row, "has_vdv": False, "max_delay": None, "min_delay": None}) == (
        RblCategory.WITHOUT_VDV
    )


def test_schedule_groups_soll_plus_extra_and_double_delivery() -> None:
    from better_ride.kpi import DuplicateKind, schedule_groups

    def row(key: str, *, extra: bool = False, line: str = "Bus 1", dep: str = "15:00", day: int = 9) -> dict:
        return {
            "service_day": f"2026-12-0{day}", "journey_key": key, "line": line, "first_stop_no": "1",
            "first_departure": dep, "last_stop_no": "2", "is_extra": extra,
        }  # fmt: skip

    rows = [
        row("a#X"),
        row("b#Y", extra=True),  # Soll + Zusatz
        row("c#X", dep="16:00"),
        row("d#Y", dep="16:00"),  # two scheduled deliveries of one run
        row("e#X", dep="17:00"),  # alone: no group
        row("f#X", dep="16:00", day=8),  # other day: not with c/d
        row("g#X", extra=True, dep="18:00"),
        row("h#Y", extra=True, dep="18:00"),  # two extras: also a double delivery
    ]
    groups = schedule_groups(rows)
    assert [(g.kind, [r["journey_key"] for r in g.rows]) for g in groups] == [
        (DuplicateKind.SCHEDULED_AND_EXTRA, ["a#X", "b#Y"]),
        (DuplicateKind.DOUBLE_DELIVERY, ["c#X", "d#Y"]),
        (DuplicateKind.DOUBLE_DELIVERY, ["g#X", "h#Y"]),
    ]


def test_schedule_groups_ignore_incomplete_keys() -> None:
    from better_ride.kpi import schedule_groups

    base = {"service_day": "2026-12-09", "line": "Bus 1", "first_stop_no": "1", "first_departure": "15:00",
            "last_stop_no": "2", "is_extra": False}  # fmt: skip
    rows = [{**base, "journey_key": "a", "line": " "}, {**base, "journey_key": "b", "line": None}]
    assert schedule_groups(rows) == []


def test_quality_shares() -> None:
    from better_ride.kpi import quality_shares

    assert quality_shares({"trips": 8, "no_line": 2, "no_fid": 0}) == {"no_line": 0.25, "no_fid": 0.0}
    assert quality_shares({"trips": 0, "no_line": 0}) == {"no_line": None}
