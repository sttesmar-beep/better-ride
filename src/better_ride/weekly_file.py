"""Weekly file in the format rbl-auswertung imports (decision 2026-12-10).

One row per journey and service day from the day memory, Monday to Sunday,
all journeys (no blacklist: rbl-auswertung applies its own). Columns, order,
quoting and value formats follow the weekly files ("aggregiert_JJJJ-kwWW_infoev.csv").

Differences to the original files, by design of the day memory:

* a journey is one row; the original splits it when the line name or the end
  stop changes during the day,
* ``Anzahl_Vorkommen`` counts our polls, so gaps in polling make it smaller,
* ``fdepdate``, ``larrdate`` and ``op_long`` are only kept since 2026-12-10.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterable, Iterator, Mapping
from datetime import date, timedelta
from typing import Any

WEEKLY_COLUMNS = (
    "name",
    "opdate",
    "fstopno",
    "fdep",
    "fdepdate",
    "lstopno",
    "larr",
    "larrdate",
    "op_short",
    "op_long",
    "op_full",
    "prod",
    "Anzahl_Vorkommen",
    "fid",
    "quelle",
    "info_EV",
    "Min_Delay",
    "Max_Delay",
    "ohnevdv_meldung",
)
_WEEK = re.compile(r"(\d{4})-[Ww](\d{2})")


def week_days(week: str) -> list[date]:
    """``"2026-W47"`` -> Monday to Sunday of that ISO week. ValueError if there is no such week."""
    match = _WEEK.fullmatch(week.strip())
    if not match:
        raise ValueError(f"Woche nicht lesbar: {week!r} (erwartet z. B. 2026-W47)")
    year, number = int(match.group(1)), int(match.group(2))
    try:
        monday = date.fromisocalendar(year, number, 1)
    except ValueError as exc:
        raise ValueError(f"Woche gibt es nicht: {week!r}") from exc
    return [monday + timedelta(days=i) for i in range(7)]


def iso_week(day: date) -> str:
    year, number, _ = day.isocalendar()
    return f"{year}-W{number:02d}"


def file_name(week: str) -> str:
    monday = week_days(week)[0]
    year, number, _ = monday.isocalendar()
    return f"aggregiert_{year}-kw{number:02d}_infoev.csv"


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def weekly_row(row: Mapping[str, Any]) -> list[str]:
    """One day-memory row (``trip_day``) as the values of the weekly file, in column order."""
    service_day: date = row["service_day"]
    return [
        _text(row.get("line")),
        service_day.strftime("%d.%m.%y"),
        _text(row.get("first_stop_no")),
        _text(row.get("first_departure")),
        _text(row.get("first_departure_date")),
        _text(row.get("last_stop_no")),
        _text(row.get("last_arrival")),
        _text(row.get("last_arrival_date")),
        _text(row.get("op_short")),
        _text(row.get("op_long")),
        _text(row.get("op_full")),
        _text(row.get("product")),
        _text(row.get("sightings")),
        _text(row.get("fid")),
        _text(row.get("quelle")),
        _text(row.get("info_ev")),
        _text(row.get("min_delay")),
        _text(row.get("max_delay")),
        "0" if row.get("has_vdv") else "1",
    ]


def csv_lines(rows: Iterable[Mapping[str, Any]], *, batch: int = 2000) -> Iterator[str]:
    """Header, then the rows in blocks of ``batch`` lines: ``;``, every value in quotes, ``\\n``."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", quoting=csv.QUOTE_ALL, lineterminator="\n")

    def flush() -> str:
        text = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate()
        return text

    writer.writerow(WEEKLY_COLUMNS)
    yield flush()
    pending = 0
    for row in rows:
        writer.writerow(weekly_row(row))
        pending += 1
        if pending == batch:
            yield flush()
            pending = 0
    if pending:
        yield flush()
