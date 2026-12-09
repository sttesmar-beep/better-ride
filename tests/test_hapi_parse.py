"""HAPI departureBoard parsing.

The sample uses the standard HAFAS ReST ``departureBoard`` JSON shape. It must
be re-checked against a real RMV response on the first live call; until then
these tests pin the parser's behaviour on the documented shape.
"""

from __future__ import annotations

from better_ride.sources.hapi import parse_board, parse_departure

_SAMPLE = {
    "Departure": [
        {
            "name": "Bus 101",
            "type": "BUS",
            "stopid": "A=1@O=Frankfurt@",
            "stopExtId": "3000001",
            "date": "2026-12-09",
            "time": "14:30:00",
            "rtDate": "2026-12-09",
            "rtTime": "14:35:00",
            "Product": {"line": "101", "name": "Bus 101"},
            "JourneyDetailRef": {"ref": "1|12345|0|80|9122026#FID-42"},
        },
        {
            "name": "Tram 15",
            "type": "TRM",
            "stopExtId": "3000002",
            "date": "2026-12-09",
            "time": "14:31:00",
            # no rtTime -> no prediction
            "Product": {"line": "15"},
        },
    ]
}


def test_parses_delay_from_planned_vs_realtime() -> None:
    trip = parse_departure(_SAMPLE["Departure"][0])
    assert trip.delay_minutes == 5
    assert trip.has_prediction
    assert trip.line == "101"
    assert trip.fid_suffix == "FID-42"


def test_missing_realtime_means_no_prediction_not_zero() -> None:
    trip = parse_departure(_SAMPLE["Departure"][1])
    assert trip.delay_minutes is None
    assert trip.has_prediction is False
    assert trip.has_vdv is False


def test_parse_board_and_empty_board() -> None:
    assert len(parse_board(_SAMPLE)) == 2
    assert parse_board({}) == []
    assert parse_board({"Departure": "oops"}) == []
