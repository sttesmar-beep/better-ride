"""Blacklist rules, as in rbl-auswertung (decision 2026-12-09).

A rule has an operator and a line or pattern; at least one is filled:

* operator and line: only this line of this operator,
* operator only: every line of this operator,
* line only: this line of every operator.

Patterns use ``*`` (any number of characters) and ``?`` (exactly one) and ignore
case. Without a pattern the line name must match exactly, case included. The
operator always matches exactly. Surrounding spaces never count. Journeys without
an operator are called :data:`NO_OPERATOR`.

:func:`matches` is the reference; the database applies the same rule in SQL
(``Store``), and a test checks both against each other.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

from better_ride.labels import NO_OPERATOR_LABEL

NO_OPERATOR = NO_OPERATOR_LABEL
CSV_COLUMNS = ("Betreiber (leer = alle)", "Linie / Muster (z. B. Bus E*)", "Grund / Bemerkung")
MAX_RULES = 5000
MAX_FIELD_LENGTH = 300
MAX_COMMENT_LENGTH = 1000


@dataclass(frozen=True, slots=True)
class BlacklistRule:
    operator: str  # "" = every operator
    line_pattern: str  # "" = every line
    comment: str = ""

    @property
    def is_pattern(self) -> bool:
        return "*" in self.line_pattern or "?" in self.line_pattern


@dataclass(slots=True)
class ParseResult:
    rules: list[BlacklistRule] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    duplicates: int = 0
    skipped_empty: int = 0


def like_pattern(pattern: str) -> str:
    """Lower-case SQL LIKE pattern (escape ``\\``) for a ``*``/``?`` pattern."""
    out = []
    for char in pattern.lower():
        if char == "*":
            out.append("%")
        elif char == "?":
            out.append("_")
        elif char in "\\%_":
            out.append("\\" + char)
        else:
            out.append(char)
    return "".join(out)


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    parts = (".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern.lower())
    return re.compile("".join(parts), re.DOTALL)


def matches(rule: BlacklistRule, operator: str, line: str) -> bool:
    """Does the rule hide a journey? ``operator`` is the trimmed operator name
    (:data:`NO_OPERATOR` if there is none), ``line`` the trimmed line name."""
    if rule.operator and rule.operator != operator:
        return False
    if not rule.line_pattern:
        return True
    if rule.is_pattern:
        return _pattern_regex(rule.line_pattern).fullmatch(line.lower()) is not None
    return rule.line_pattern == line


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def parse_csv(data: bytes) -> ParseResult:
    """Read a blacklist in the CSV format of rbl-auswertung (``;``, header row).

    Empty rules are skipped; the first of several equal rules wins. Rows that
    cannot be read are reported with their line number and not taken over.
    """
    result = ParseResult()
    text = _decode(data)
    if not text.strip():
        result.errors.append("Die Datei ist leer.")
        return result
    rows = list(csv.reader(io.StringIO(text), delimiter=";"))
    header = [h.strip() for h in rows[0]]
    if header[:2] != list(CSV_COLUMNS[:2]):
        result.errors.append(
            "Unbekannte Spalten. Erwartet (wie rbl-auswertung): " + "; ".join(CSV_COLUMNS) + "."
        )
        return result
    width = max(len(header), 2)
    seen: set[tuple[str, str]] = set()
    for number, row in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            if row:
                result.skipped_empty += 1
            continue
        if len(row) > width:
            result.errors.append(f"Zeile {number}: mehr Spalten als die Kopfzeile.")
            continue
        cells = [c.strip() for c in row] + [""] * 3
        operator, pattern = cells[0], cells[1]
        comment = cells[2] if len(header) >= 3 else ""
        if (
            len(operator) > MAX_FIELD_LENGTH
            or len(pattern) > MAX_FIELD_LENGTH
            or len(comment) > MAX_COMMENT_LENGTH
        ):
            result.errors.append(f"Zeile {number}: Eintrag zu lang.")
            continue
        if not operator and not pattern:  # only a comment: no rule, as in rbl-auswertung
            result.skipped_empty += 1
            continue
        if (operator, pattern) in seen:
            result.duplicates += 1
            continue
        seen.add((operator, pattern))
        result.rules.append(BlacklistRule(operator, pattern, comment))
    if len(result.rules) > MAX_RULES:
        result.errors.append(f"Zu viele Regeln ({len(result.rules)}, höchstens {MAX_RULES}).")
        result.rules = []
    return result


def to_csv(rules: list[BlacklistRule]) -> str:
    """The rules in the CSV format of rbl-auswertung, in the given order."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for rule in rules:
        writer.writerow([rule.operator, rule.line_pattern, rule.comment])
    return buffer.getvalue()
