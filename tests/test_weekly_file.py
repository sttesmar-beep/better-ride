"""Weekly file in the format rbl-auswertung reads (decision 2026-12-10).

Test data is invented (public repository). The column order and value formats
are those of the weekly files rbl-auswertung imports.
"""

from __future__ import annotations

import csv
import io
from datetime import date

import pytest

from better_ride.compare import parse_weekly_file
from better_ride.kpi import RblCategory
from better_ride.weekly_file import (
    WEEKLY_COLUMNS,
    csv_lines,
    file_name,
    iso_week,
    week_days,
    weekly_row,
)


def _row(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "service_day": date(2026, 11, 16),
        "journey_key": "1116-1#T",
        "fid": "1116-1#T",
        "line": "Bus 1",
        "product": "64",
        "quelle": "95",
        "info_ev": "freiwillige Lieferung",
        "op_short": "TST",
        "op_long": "TSTBUS",
        "op_full": 'Test "Bus"; GmbH',
        "first_stop_no": "100",
        "first_departure": "6:37",
        "first_departure_date": "16.11.26",
        "last_stop_no": "200",
        "last_arrival": "7:12",
        "last_arrival_date": "16.11.26",
        "has_vdv": True,
        "min_delay": -1,
        "max_delay": 10,
        "sightings": 5,
    }
    base.update(over)
    return base


def test_columns_are_those_of_the_weekly_file() -> None:
    assert WEEKLY_COLUMNS == (
        "name", "opdate", "fstopno", "fdep", "fdepdate", "lstopno", "larr", "larrdate",
        "op_short", "op_long", "op_full", "prod", "Anzahl_Vorkommen", "fid", "quelle",
        "info_EV", "Min_Delay", "Max_Delay", "ohnevdv_meldung",
    )  # fmt: skip


def test_row_values_in_file_format() -> None:
    assert weekly_row(_row()) == [
        "Bus 1", "16.11.26", "100", "6:37", "16.11.26", "200", "7:12", "16.11.26",
        "TST", "TSTBUS", 'Test "Bus"; GmbH', "64", "5", "1116-1#T", "95",
        "freiwillige Lieferung", "-1", "10", "0",
    ]  # fmt: skip


def test_row_without_vdv_and_missing_values() -> None:
    row = _row(
        fid=None, quelle=None, has_vdv=False, min_delay=None, max_delay=None, op_long=None,
        first_departure_date=None, last_arrival_date=None, line=None, info_ev=None,
    )  # fmt: skip
    values = dict(zip(WEEKLY_COLUMNS, weekly_row(row), strict=True))
    assert values["ohnevdv_meldung"] == "1"
    assert values["fid"] == values["quelle"] == values["Min_Delay"] == values["Max_Delay"] == ""
    assert values["op_long"] == values["fdepdate"] == values["larrdate"] == values["name"] == ""
    assert values["opdate"] == "16.11.26"  # always from the service day


def test_csv_lines_quote_everything_like_the_weekly_file() -> None:
    text = "".join(csv_lines([_row(), _row(journey_key="2", fid="2", op_full="Zeile\nUmbruch")]))
    lines = text.split("\n")
    assert lines[0] == ";".join(f'"{c}"' for c in WEEKLY_COLUMNS)
    assert lines[1].startswith('"Bus 1";"16.11.26";"100";"6:37";')
    assert '"Test ""Bus""; GmbH"' in lines[1]
    assert "\r" not in text
    parsed = list(csv.reader(io.StringIO(text), delimiter=";"))
    assert len(parsed) == 3 and parsed[2][10] == "Zeile\nUmbruch"


def test_header_only_without_rows_and_rows_in_blocks() -> None:
    assert list(csv_lines([])) == [";".join(f'"{c}"' for c in WEEKLY_COLUMNS) + "\n"]
    chunks = list(csv_lines([_row(journey_key=str(i), fid=str(i)) for i in range(5)], batch=2))
    assert [c.count("\n") for c in chunks] == [1, 2, 2, 1]


def test_export_reads_back_with_the_weekly_parser() -> None:
    """Gegenprobe: what we write, our own reader of rbl weekly files reads the same way."""
    rows = [
        _row(),  # complete prediction
        _row(journey_key="2", fid="2", min_delay=None, max_delay=None),  # VDV without prediction
        _row(journey_key="~3", fid=None, quelle=None, has_vdv=False, min_delay=None, max_delay=None),
        _row(journey_key="4", fid="4", service_day=date(2026, 11, 22), min_delay=0, max_delay=0, sightings=1),
    ]
    parsed = parse_weekly_file("".join(csv_lines(rows)).encode("utf-8"))
    assert [(w.service_day, w.fid, w.sightings) for w in parsed] == [
        (date(2026, 11, 16), "1116-1#T", 5),
        (date(2026, 11, 16), "2", 5),
        (date(2026, 11, 16), None, 5),
        (date(2026, 11, 22), "4", 1),
    ]
    assert [w.category for w in parsed] == [
        RblCategory.BOTH_VALUES,
        RblCategory.VDV_WITHOUT_PREDICTION,
        RblCategory.WITHOUT_VDV,
        RblCategory.BOTH_VALUES,
    ]


def test_weeks_monday_to_sunday() -> None:
    assert week_days("2026-W47") == [date(2026, 11, 16 + i) for i in range(7)]
    assert week_days("2026-w01")[0] == date(2025, 12, 29)  # ISO week across the year
    assert iso_week(date(2026, 11, 22)) == "2026-W47"
    assert iso_week(date(2027, 1, 1)) == "2026-W53"
    assert file_name("2026-W47") == "aggregiert_2026-kw47_infoev.csv"
    assert file_name("2027-W03") == "aggregiert_2027-kw03_infoev.csv"


@pytest.mark.parametrize("bad", ["", "2026-47", "2026-W54", "2025-W53", "2026-W00", "x-W1", "2026-W47; DROP"])
def test_bad_week_is_refused(bad: str) -> None:
    with pytest.raises(ValueError):
        week_days(bad)
