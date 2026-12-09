"""Cross-check of the day memory against a weekly RBL file (proposal 3, 2026-12-09).

Everything here is synthetic: the real weekly file is never committed.
"""

from __future__ import annotations

from datetime import date

import pytest

from better_ride.compare import compare_days, parse_weekly_file, render_report
from better_ride.kpi import RblCategory, rbl_category
from better_ride.sources.base import SourceError

DAY = date(2026, 12, 9)

HEADER = (
    "opdate;fstopno;lstopno;info_EV;op_full;quelle;name;ohnevdv_meldung;"
    "Min_Delay;Max_Delay;fid;Anzahl_Vorkommen;fdep;larr"
)


def _line(fid: str, ohne: str, lo: str, hi: str, count: str = "5", day: str = "09.12.26") -> str:
    fixed = '"freiwillige Lieferung";"Test; GmbH";"46;9";"Bus Ü"'
    return f"{day};100;200;{fixed};{ohne};{lo};{hi};{fid};{count};15:00;16:00"


@pytest.mark.parametrize(
    ("has_vdv", "lo", "hi", "expected"),
    [
        (False, None, None, RblCategory.WITHOUT_VDV),
        (False, 3.0, 3.0, RblCategory.WITHOUT_VDV),  # flag decides first, like the original
        (True, None, None, RblCategory.VDV_WITHOUT_PREDICTION),
        (True, 2.0, None, RblCategory.ONE_VALUE),
        (True, None, -1.0, RblCategory.ONE_VALUE),
        (True, 0.0, 0.0, RblCategory.BOTH_VALUES),
        (None, 1.0, 1.0, RblCategory.NOT_RATEABLE),
    ],
)
def test_rbl_category(
    has_vdv: bool | None, lo: float | None, hi: float | None, expected: RblCategory
) -> None:
    assert rbl_category(has_vdv, lo, hi) == expected


def test_parse_weekly_file_values() -> None:
    text = "\n".join([HEADER, _line("A#1", "0", "1.5", "3"), _line("", "1", "", "")])
    rows = parse_weekly_file(text.encode("utf-8"))
    assert len(rows) == 2
    a, b = rows
    assert (a.service_day, a.fid, a.has_vdv, a.min_delay, a.max_delay, a.sightings) == (
        DAY,
        "A#1",
        True,
        1.5,
        3.0,
        5,
    )
    assert a.quelle == "46;9"
    assert a.category == RblCategory.BOTH_VALUES
    assert (b.fid, b.has_vdv, b.category) == (None, False, RblCategory.WITHOUT_VDV)


def test_parse_weekly_file_nonsense_is_not_rateable() -> None:
    text = "\n".join([HEADER, _line("A#1", "0", "1,5", "3"), _line("B#1", "0.4", "1", "1")])
    a, b = parse_weekly_file(text.encode("utf-8"))
    assert a.category == RblCategory.NOT_RATEABLE  # decimal comma
    assert b.category == RblCategory.NOT_RATEABLE  # flag neither 0 nor 1


def test_parse_weekly_file_windows_encoding() -> None:
    text = "\n".join([HEADER, _line("A#1", "0", "1", "1")])
    (row,) = parse_weekly_file(text.encode("cp1252"))
    assert row.line == "Bus Ü"


@pytest.mark.parametrize("body", [b"", b"a;b;c\n1;2;3\n"])
def test_parse_weekly_file_rejects_wrong_format(body: bytes) -> None:
    with pytest.raises(SourceError):
        parse_weekly_file(body)


def _memory(key: str, *, vdv: bool, lo: int | None, hi: int | None, sightings: int = 3) -> dict[str, object]:
    return {
        "service_day": DAY,
        "journey_key": key,
        "fid": None if key.startswith("~") else key,
        "has_vdv": vdv,
        "min_delay": lo,
        "max_delay": hi,
        "sightings": sightings,
    }


def test_compare_days() -> None:
    weekly = parse_weekly_file(
        "\n".join(
            [
                HEADER,
                _line("A#1", "0", "0", "0", count="6"),  # matched, same category, Immer 0
                _line("B#1", "0", "", "", count="4"),  # matched, file: no prediction, memory: both
                _line("C#1", "0", "2", "5"),  # only in file
                _line("", "1", "", ""),  # no FID in file
                _line("X#1", "0", "1", "1", day="10.12.26"),  # other day, memory has nothing
            ]
        ).encode("utf-8")
    )
    memory = [
        _memory("A#1", vdv=True, lo=0, hi=0, sightings=2),
        _memory("B#1", vdv=True, lo=1, hi=4),
        _memory("D#1", vdv=True, lo=3, hi=3),  # only in memory
        _memory("~Bus|1", vdv=False, lo=None, hi=None),  # no FID in memory
    ]
    (d9, d10) = compare_days(weekly, memory, coverage={DAY: 0.98})

    assert d9.service_day == DAY
    assert (d9.file_trips, d9.memory_trips) == (4, 4)
    assert (d9.matched, d9.only_file, d9.only_memory) == (2, 1, 1)
    assert (d9.file_without_fid, d9.memory_without_fid) == (1, 1)
    assert d9.same_category == 1  # A
    assert d9.same_max_delay == 1  # A (0 == 0)
    assert d9.file_categories[RblCategory.WITHOUT_VDV] == 1
    assert d9.memory_categories[RblCategory.BOTH_VALUES] == 3
    assert (d9.file_always_zero, d9.memory_always_zero) == (1, 1)
    assert d9.sightings_ratio_median == pytest.approx((2 / 6 + 3 / 4) / 2)  # memory / file
    assert d9.coverage == 0.98

    assert d10.service_day == date(2026, 12, 10)
    assert (d10.file_trips, d10.memory_trips, d10.coverage) == (1, 0, None)

    text = render_report([d9, d10])
    assert "2026-12-09" in text
    assert "98 %" in text
