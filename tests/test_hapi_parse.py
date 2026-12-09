"""HAPI departureBoard parsing, pinned against a real RMV response.

Fixture: trimmed live response for Frankfurt Hbf (extId 3000010), 2026-12-09,
open RMV data, no access key inside. Four typical departures: delayed, no
realtime, additional trip (JourneyStatus "A"), on time.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from better_ride.kpi import Metric, compute_kpis
from better_ride.model import Trip
from better_ride.sources.hapi import parse_board, parse_departure
from better_ride.sources.merge import merge_journeys

FIXTURE = Path(__file__).parent / "fixtures" / "hapi_departure_board_3000010.json"


@pytest.fixture(scope="module")
def board() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return data


def _dep(board: dict[str, Any], name: str) -> dict[str, Any]:
    deps: list[dict[str, Any]] = board["Departure"]
    return next(d for d in deps if d["name"] == name)


def test_line_comes_from_product_list(board: dict[str, Any]) -> None:
    # Real HAPI sends Product as a *list*; line must be "11", not "Tram 11".
    assert parse_departure(_dep(board, "Tram 11")).line == "11"


def test_anchor_is_full_journey_ref_and_never_empty(board: dict[str, Any]) -> None:
    raw = _dep(board, "Tram 11")
    trip = parse_departure(raw)
    # The real ref ends with '#', so a "suffix after the last #" would be empty.
    assert trip.journey_ref
    assert trip.journey_ref == raw["JourneyDetailRef"]["ref"]


def test_delayed_trip(board: dict[str, Any]) -> None:
    trip = parse_departure(_dep(board, "Tram 11"))
    assert trip.has_prediction
    assert trip.delay_minutes == 2
    assert trip.is_extra is False


def test_missing_realtime_means_no_prediction_not_zero(board: dict[str, Any]) -> None:
    trip = parse_departure(_dep(board, "S3"))
    assert trip.delay_minutes is None
    assert trip.has_prediction is False
    assert trip.has_vdv is False


def test_additional_journey_is_extra(board: dict[str, Any]) -> None:
    assert parse_departure(_dep(board, "U4")).is_extra is True


def test_source_id_is_product_admin(board: dict[str, Any]) -> None:
    raw = _dep(board, "Tram 21")
    assert parse_departure(raw).source_id == raw["Product"][0]["admin"]


def test_kpis_from_real_board(board: dict[str, Any]) -> None:
    kpis = compute_kpis(parse_board(board))
    assert kpis[Metric.VISIBLE_TRIPS] == 4
    assert kpis[Metric.WITHOUT_PREDICTION] == 0  # S3 has no realtime -> counts as without VDV
    assert kpis[Metric.WITHOUT_VDV] == 1  # S3 (scheduled, no realtime)
    assert kpis[Metric.EXTRA_TRIPS] == 1  # U4
    assert kpis[Metric.NEVER_PREDICTED] == 0  # HAPI has no separate VDV identity


def test_empty_and_malformed_boards() -> None:
    assert parse_board({}) == []
    assert parse_board({"Departure": "oops"}) == []
    assert parse_board({"Departure": [None, 42, "x"]}) == []


def test_departure_with_almost_nothing() -> None:
    trip = parse_departure({})
    assert trip.line is None
    assert trip.journey_ref is None
    assert trip.delay_minutes is None
    assert trip.has_prediction is False


# --- one journey seen at several watched stops counts once (decision 2026-12-09) ---


def _obs(anchor: str | None, *, delay: int | None, extra: bool = False, line: str = "S3") -> Trip:
    return Trip(
        journey_ref=anchor,
        line=line,
        has_operator_data=True,
        has_vdv=delay is not None,
        has_prediction=delay is not None,
        delay_minutes=delay,
        is_extra=extra,
    )


def test_same_journey_at_two_stops_counts_once() -> None:
    merged = merge_journeys([_obs("J1", delay=2), _obs("J1", delay=5), _obs("J2", delay=0)])
    assert len(merged) == 2


def test_merged_journey_has_prediction_if_any_stop_has_one() -> None:
    (trip,) = merge_journeys([_obs("J1", delay=None), _obs("J1", delay=3)])
    assert trip.has_prediction is True
    assert trip.has_vdv is True
    assert trip.delay_minutes == 3


def test_merged_journey_takes_highest_delay() -> None:
    (trip,) = merge_journeys([_obs("J1", delay=4), _obs("J1", delay=12), _obs("J1", delay=7)])
    assert trip.delay_minutes == 12


def test_merged_journey_without_any_realtime_stays_without_prediction() -> None:
    (trip,) = merge_journeys([_obs("J1", delay=None), _obs("J1", delay=None)])
    assert trip.has_prediction is False
    assert trip.delay_minutes is None


def test_extra_flag_survives_merge() -> None:
    (trip,) = merge_journeys([_obs("J1", delay=0), _obs("J1", delay=0, extra=True)])
    assert trip.is_extra is True


def test_trips_without_anchor_are_never_merged() -> None:
    assert len(merge_journeys([_obs(None, delay=1), _obs(None, delay=1)])) == 2


def test_merge_order_is_deterministic() -> None:
    trips = [_obs("B", delay=1, line="2"), _obs("A", delay=1, line="1"), _obs("B", delay=3, line="2")]
    assert [t.journey_ref for t in merge_journeys(trips)] == ["B", "A"]  # first appearance


def test_ever_predicted_survives_merge() -> None:
    a = Trip(journey_ref="J1", ever_predicted=False)
    b = Trip(journey_ref="J1", ever_predicted=True)
    (trip,) = merge_journeys([a, b])
    assert trip.ever_predicted is True
