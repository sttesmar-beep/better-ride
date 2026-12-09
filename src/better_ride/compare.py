"""Cross-check the day memory against a weekly RBL file (decision 2026-12-09).

The weekly file (format of rbl-auswertung) is read locally and never stored.
For each service day the report compares trip counts, FID overlap, categories,
"Immer 0 Min." and the ratio of sightings (ours vs. ``Anzahl_Vorkommen``).
"""

from __future__ import annotations

import csv
import io
import math
import statistics
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from better_ride.kpi import RblCategory, is_always_zero, rbl_category
from better_ride.sources.base import SourceError

WEEKLY_REQUIRED_COLUMNS = (
    "opdate",
    "fstopno",
    "lstopno",
    "info_EV",
    "op_full",
    "quelle",
    "name",
    "ohnevdv_meldung",
    "Min_Delay",
    "Max_Delay",
    "fid",
    "Anzahl_Vorkommen",
    "fdep",
    "larr",
)

_DAY_FORMATS = ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y")


@dataclass(frozen=True, slots=True)
class WeeklyRow:
    """One journey-day from the weekly file."""

    service_day: date
    fid: str | None
    line: str | None
    quelle: str | None
    has_vdv: bool | None
    min_delay: float | None
    max_delay: float | None
    sightings: int | None
    category: RblCategory


def _day(value: str) -> date | None:
    for fmt in _DAY_FORMATS:
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _number(value: str) -> tuple[float | None, bool]:
    """(value, unreadable). Decimal point only, like rbl-auswertung."""
    text = value.strip()
    if not text:
        return None, False
    try:
        number = float(text)
    except ValueError:
        return None, True
    return (number, False) if math.isfinite(number) else (None, True)


def _vdv_flag(value: str) -> bool | None:
    number, _ = _number(value)
    if number == 0:
        return True
    if number == 1:
        return False
    return None


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise SourceError("weekly file: unknown encoding")


def parse_weekly_file(data: bytes) -> list[WeeklyRow]:
    """Parse a weekly RBL file. Rows without a readable service day are skipped."""
    text = _decode(data)
    if not text.strip():
        raise SourceError("weekly file is empty")
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    missing = [c for c in WEEKLY_REQUIRED_COLUMNS if c not in (reader.fieldnames or [])]
    if missing:
        raise SourceError(f"weekly file: missing columns: {', '.join(missing)}")
    rows: list[WeeklyRow] = []
    for raw in reader:
        day = _day(raw.get("opdate") or "")
        if day is None:
            continue
        has_vdv = _vdv_flag(raw.get("ohnevdv_meldung") or "")
        lo, lo_bad = _number(raw.get("Min_Delay") or "")
        hi, hi_bad = _number(raw.get("Max_Delay") or "")
        count, _ = _number(raw.get("Anzahl_Vorkommen") or "")
        rows.append(
            WeeklyRow(
                service_day=day,
                fid=(raw.get("fid") or "").strip() or None,
                line=(raw.get("name") or "").strip() or None,
                quelle=(raw.get("quelle") or "").strip() or None,
                has_vdv=has_vdv,
                min_delay=lo,
                max_delay=hi,
                sightings=int(count) if count is not None else None,
                category=rbl_category(has_vdv, lo, hi, unreadable_delay=lo_bad or hi_bad),
            )
        )
    return rows


@dataclass(slots=True)
class DayComparison:
    """Comparison result for one service day."""

    service_day: date
    coverage: float | None = None  # share of expected successful polls that day
    file_trips: int = 0
    memory_trips: int = 0
    file_without_fid: int = 0
    memory_without_fid: int = 0
    matched: int = 0
    only_file: int = 0
    only_memory: int = 0
    same_category: int = 0
    same_max_delay: int = 0
    file_always_zero: int = 0
    memory_always_zero: int = 0
    sightings_ratio_median: float | None = None
    file_categories: Counter[RblCategory] = field(default_factory=Counter)
    memory_categories: Counter[RblCategory] = field(default_factory=Counter)


def _memory_category(row: Mapping[str, Any]) -> RblCategory:
    return rbl_category(bool(row["has_vdv"]), row["min_delay"], row["max_delay"])


def compare_days(
    weekly: Sequence[WeeklyRow],
    memory: Sequence[Mapping[str, Any]],
    *,
    coverage: Mapping[date, float],
) -> list[DayComparison]:
    """Compare per service day of the weekly file, ordered by day."""
    days = sorted({r.service_day for r in weekly})
    result: list[DayComparison] = []
    for day in days:
        cmp = DayComparison(service_day=day, coverage=coverage.get(day))
        file_rows = [r for r in weekly if r.service_day == day]
        mem_rows = [m for m in memory if m["service_day"] == day]
        cmp.file_trips, cmp.memory_trips = len(file_rows), len(mem_rows)
        file_by_fid = {r.fid: r for r in file_rows if r.fid}
        mem_by_fid = {m["fid"]: m for m in mem_rows if m["fid"]}
        cmp.file_without_fid = sum(1 for r in file_rows if not r.fid)
        cmp.memory_without_fid = sum(1 for m in mem_rows if not m["fid"])
        common = sorted(file_by_fid.keys() & mem_by_fid.keys())
        cmp.matched = len(common)
        cmp.only_file = len(file_by_fid.keys() - mem_by_fid.keys())
        cmp.only_memory = len(mem_by_fid.keys() - file_by_fid.keys())
        ratios: list[float] = []
        for fid in common:
            f, m = file_by_fid[fid], mem_by_fid[fid]
            cmp.same_category += f.category == _memory_category(m)
            cmp.same_max_delay += f.max_delay is not None and f.max_delay == m["max_delay"]
            if f.sightings:
                ratios.append(m["sightings"] / f.sightings)
        cmp.sightings_ratio_median = statistics.median(ratios) if ratios else None
        cmp.file_categories = Counter(r.category for r in file_rows)
        cmp.memory_categories = Counter(_memory_category(m) for m in mem_rows)
        cmp.file_always_zero = sum(is_always_zero(r.min_delay, r.max_delay, r.sightings) for r in file_rows)
        cmp.memory_always_zero = sum(
            is_always_zero(m["min_delay"], m["max_delay"], m["sightings"]) for m in mem_rows
        )
        result.append(cmp)
    return result


_CATEGORY_LABELS = {
    RblCategory.WITHOUT_VDV: "Ohne VDV-Ist-Daten",
    RblCategory.VDV_WITHOUT_PREDICTION: "VDV ohne Prognose",
    RblCategory.BOTH_VALUES: "Vollständige Prognose",
    RblCategory.ONE_VALUE: "Unvollständige Prognose",
    RblCategory.NOT_RATEABLE: "Nicht bewertbar",
}


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f} %" if whole else "-"


def render_report(days: Sequence[DayComparison]) -> str:
    """Markdown report, one section per service day."""
    out = ["# Gegenprobe Tagesgedächtnis ↔ Wochendatei", ""]
    for d in days:
        cov = f"{round(100 * d.coverage)} %" if d.coverage is not None else "keine Abrufe"
        ratio = f"{d.sightings_ratio_median:.2f}" if d.sightings_ratio_median is not None else "-"
        out += [
            f"## {d.service_day.isoformat()} (Abdeckung der Abrufe: {cov})",
            "",
            "| | Wochendatei | better-ride |",
            "|---|---:|---:|",
            f"| Fahrten | {d.file_trips} | {d.memory_trips} |",
            f"| davon ohne FID | {d.file_without_fid} | {d.memory_without_fid} |",
            f"| FID nur hier | {d.only_file} | {d.only_memory} |",
            f"| Immer 0 Min. | {d.file_always_zero} | {d.memory_always_zero} |",
        ]
        out += [
            f"| {label} | {d.file_categories[cat]} | {d.memory_categories[cat]} |"
            for cat, label in _CATEGORY_LABELS.items()
        ]
        out += [
            "",
            f"Gemeinsame FIDs: {d.matched}; gleiche Kategorie: {d.same_category} "
            f"({_pct(d.same_category, d.matched)}); gleiche Max-Verspätung: {d.same_max_delay} "
            f"({_pct(d.same_max_delay, d.matched)}); "
            f"Sichtungen better-ride / Anzahl_Vorkommen (Median): {ratio}",
            "",
        ]
    return "\n".join(out)
