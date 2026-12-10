"""ITCS/RBL source list, as in rbl-auswertung (decision 2026-12-10).

The list has one entry per source ID with a name, the flag rms-RBL and the flag
"Ausschließen". A journey from an excluded source is left out everywhere, also a
double delivery such as ``70;95`` in which an excluded source takes part.
Journeys without VDV have no source and are never excluded this way.

:func:`is_excluded` is the reference; the database applies the same rule in SQL
(``Store``), and a test checks both against each other.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Collection
from dataclasses import dataclass, field

SOURCE_COLUMNS = ("Quellen_ID", "Bezeichnung", "rms-RBL", "Ausschließen")
MAX_SOURCES = 5000
MAX_ID_LENGTH = 100
MAX_LABEL_LENGTH = 300
_YES = frozenset({"1", "true", "ja", "yes", "y", "wahr", "x"})  # as rbl-auswertung


@dataclass(frozen=True, slots=True)
class SourceEntry:
    source_id: str
    label: str = ""
    rms_rbl: bool = False
    excluded: bool = False


@dataclass(slots=True)
class SourceParseResult:
    entries: list[SourceEntry] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    duplicates: int = 0
    skipped_empty: int = 0


def is_yes(value: str) -> bool:
    return value.strip().lower() in _YES


def source_ids(quelle: str | None) -> list[str]:
    """The source IDs of a journey: ``"70;95"`` -> ``["70", "95"]``."""
    return [part.strip() for part in (quelle or "").split(";") if part.strip()]


def is_excluded(excluded: Collection[str], quelle: str | None) -> bool:
    """Does an excluded source take part in this journey?"""
    return any(source in excluded for source in source_ids(quelle))


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def parse_sources_csv(data: bytes) -> SourceParseResult:
    """Read the source list in the CSV format of rbl-auswertung (``;``, header row).

    Columns are found by name, as rbl-auswertung does. Without rms-RBL the flag is
    derived from the name ("rms" in it); without Ausschließen nothing is excluded.
    Rows without an ID are skipped; the first of several equal IDs wins.
    """
    result = SourceParseResult()
    text = _decode(data)
    if not text.strip():
        result.errors.append("Die Datei ist leer.")
        return result
    rows = list(csv.reader(io.StringIO(text), delimiter=";"))
    header = [h.strip() for h in rows[0]]
    if "Quellen_ID" not in header or "Bezeichnung" not in header:
        result.errors.append(
            "Unbekannte Spalten. Erwartet (wie rbl-auswertung): " + "; ".join(SOURCE_COLUMNS) + "."
        )
        return result
    column = {name: header.index(name) for name in SOURCE_COLUMNS if name in header}
    seen: set[str] = set()
    for number, row in enumerate(rows[1:], start=2):
        if len(row) > len(header):
            result.errors.append(f"Zeile {number}: mehr Spalten als die Kopfzeile.")
            continue
        cells = [c.strip() for c in row] + [""] * (len(header) - len(row))

        def cell(name: str, cells: list[str] = cells) -> str | None:
            return cells[column[name]] if name in column else None

        source_id, label = cell("Quellen_ID") or "", cell("Bezeichnung") or ""
        if not source_id:  # empty row or no ID: rbl-auswertung ignores it as well
            if row:
                result.skipped_empty += 1
            continue
        if len(source_id) > MAX_ID_LENGTH or len(label) > MAX_LABEL_LENGTH:
            result.errors.append(f"Zeile {number}: Eintrag zu lang.")
            continue
        if source_id in seen:
            result.duplicates += 1
            continue
        seen.add(source_id)
        rms = cell("rms-RBL")
        excluded = cell("Ausschließen")
        result.entries.append(
            SourceEntry(
                source_id,
                label,
                rms_rbl=is_yes(rms) if rms is not None else "rms" in label.lower(),
                excluded=is_yes(excluded) if excluded is not None else False,
            )
        )
    if len(result.entries) > MAX_SOURCES:
        result.errors.append(f"Zu viele Quellen ({len(result.entries)}, höchstens {MAX_SOURCES}).")
        result.entries = []
    return result


def sources_to_csv(entries: list[SourceEntry]) -> str:
    """The list in the CSV format of rbl-auswertung (flags as Ja/Nein), in the given order."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", lineterminator="\n")
    writer.writerow(SOURCE_COLUMNS)
    for e in entries:
        writer.writerow([e.source_id, e.label, "Ja" if e.rms_rbl else "Nein", "Ja" if e.excluded else "Nein"])
    return buffer.getvalue()
