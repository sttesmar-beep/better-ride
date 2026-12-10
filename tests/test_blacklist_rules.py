"""Blacklist rules as in rbl-auswertung: CSV format, validation, matching, export.

Test data is invented (public repository); the column names are the ones
rbl-auswertung writes.
"""

from __future__ import annotations

import pytest

from better_ride.blacklist import (
    CSV_COLUMNS,
    NO_OPERATOR,
    BlacklistRule,
    like_pattern,
    matches,
    parse_csv,
    to_csv,
)

HEADER = ";".join(CSV_COLUMNS)


def _csv(*lines: str, header: str = HEADER) -> bytes:
    return ("\n".join([header, *lines]) + "\n").encode("utf-8")


def test_columns_are_those_of_rbl_auswertung() -> None:
    assert CSV_COLUMNS == ("Betreiber (leer = alle)", "Linie / Muster (z. B. Bus E*)", "Grund / Bemerkung")
    assert NO_OPERATOR == "(Ohne Betreiber / Fernverkehr)"


def test_parse_all_rule_kinds_and_quoted_semicolons() -> None:
    result = parse_csv(
        _csv(
            "Fremd AG;;Betreiber komplett ignorieren",
            'Bahn GmbH; RE 9 ;"ignorieren (Grund; mit Semikolon)"',
            "(Ohne Betreiber / Fernverkehr);IC*;Fernverkehr",
            ";X_LINIE;",
            ";;",  # empty rule: skipped, as in rbl-auswertung
            "",
        )
    )
    assert result.errors == []
    assert result.rules == [
        BlacklistRule("Fremd AG", "", "Betreiber komplett ignorieren"),
        BlacklistRule("Bahn GmbH", "RE 9", "ignorieren (Grund; mit Semikolon)"),
        BlacklistRule(NO_OPERATOR, "IC*", "Fernverkehr"),
        BlacklistRule("", "X_LINIE", ""),
    ]
    assert result.skipped_empty == 1


def test_parse_utf8_bom_and_windows_encoding() -> None:
    text = HEADER + "\nKäberich Omnibus;Bus 3;ä ö ü ß\n"
    for data in (b"\xef\xbb\xbf" + text.encode("utf-8"), text.encode("cp1252")):
        result = parse_csv(data)
        assert result.rules == [BlacklistRule("Käberich Omnibus", "Bus 3", "ä ö ü ß")]


def test_parse_without_comment_column() -> None:
    header = ";".join(CSV_COLUMNS[:2])
    assert parse_csv(_csv("A;B", header=header)).rules == [BlacklistRule("A", "B", "")]


def test_parse_rejects_wrong_header() -> None:
    result = parse_csv(_csv("A;B;C", header="Betreiber;Linie;Grund"))
    assert result.rules == []
    assert result.errors and "Spalten" in result.errors[0]


def test_parse_reports_duplicates_and_bad_rows() -> None:
    result = parse_csv(
        _csv(
            "A;B;erste",
            "A;B;zweite",  # same rule again: the first one wins
            "X" * 301 + ";;",
            "C;D;x;zu viele Spalten",
        )
    )
    assert result.rules == [BlacklistRule("A", "B", "erste")]
    assert result.duplicates == 1
    assert [e.split(":")[0] for e in result.errors] == ["Zeile 4", "Zeile 5"]


def test_parse_rejects_empty_and_huge_files() -> None:
    assert parse_csv(b"").errors
    assert parse_csv(_csv(*[f"A;B{i};" for i in range(5001)])).errors


@pytest.mark.parametrize(
    ("rule", "operator", "line", "expected"),
    [
        (BlacklistRule("Fremd AG", "", ""), "Fremd AG", "Bus 1", True),  # operator only: all lines
        (BlacklistRule("Fremd AG", "", ""), "fremd ag", "Bus 1", False),  # operator always exact
        (BlacklistRule("Fremd AG", "RE 9", ""), "Fremd AG", "RE 9", True),
        (BlacklistRule("Fremd AG", "RE 9", ""), "Fremd AG", "re 9", False),  # without pattern: exact case
        (BlacklistRule("Fremd AG", "RE 9", ""), "Andere", "RE 9", False),
        (BlacklistRule("", "RE 9", ""), "Andere", "RE 9", True),  # line only: every operator
        (BlacklistRule("", "Bus E*", ""), "X", "bus e20", True),  # pattern: case-insensitive
        (BlacklistRule("", "Bus E*", ""), "X", "Bus F1", False),
        (BlacklistRule("", "IC?", ""), "X", "ICE", True),  # ? = exactly one
        (BlacklistRule("", "IC?", ""), "X", "IC", False),
        (BlacklistRule("", "1*", ""), "X", "100%_x", True),
        (BlacklistRule("", "1%*", ""), "X", "1x", False),  # % is literal
        (BlacklistRule("", "1_*", ""), "X", "1x", False),  # _ is literal
        (BlacklistRule("", "1_*", ""), "X", "1_x", True),
        (BlacklistRule(NO_OPERATOR, "IC*", ""), NO_OPERATOR, "IC 2", True),
        (BlacklistRule(NO_OPERATOR, "IC*", ""), "Bahn", "IC 2", False),
    ],
)
def test_matches_like_rbl_auswertung(rule: BlacklistRule, operator: str, line: str, expected: bool) -> None:
    assert matches(rule, operator, line) is expected


def test_like_pattern_escapes_sql_wildcards() -> None:
    assert like_pattern("Bus E*") == "bus e%"
    assert like_pattern("1_?%\\*") == "1\\__\\%\\\\%"


def test_export_round_trip() -> None:
    rules = [
        BlacklistRule("Bahn GmbH", "RE 9", 'Grund; mit Semikolon und "Zitat"'),
        BlacklistRule(NO_OPERATOR, "IC*", ""),
        BlacklistRule("", "Ö-Linie", "Umlaute"),
    ]
    text = to_csv(rules)
    assert text.splitlines()[0] == HEADER
    assert parse_csv(text.encode("utf-8")).rules == rules


def test_parse_skips_rule_with_only_a_comment() -> None:
    """Neither operator nor line: rbl-auswertung ignores the rule; it never reaches the database."""
    result = parse_csv((HEADER + "\n;;nur ein Grund\n ; ;x\nA;;\n").encode())
    assert result.rules == [BlacklistRule("A", "", "")]
    assert result.skipped_empty == 2
    assert result.errors == []
