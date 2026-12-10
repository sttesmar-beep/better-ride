"""ITCS/RBL source list as in rbl-auswertung: CSV format, exclusion, export.

Test data is invented (public repository); the column names are the ones
rbl-auswertung writes.
"""

from __future__ import annotations

import pytest

from better_ride.itcs_sources import (
    SOURCE_COLUMNS,
    SourceEntry,
    is_excluded,
    parse_sources_csv,
    source_ids,
    sources_to_csv,
)

HEADER = ";".join(SOURCE_COLUMNS)


def _csv(*lines: str, header: str = HEADER) -> bytes:
    return ("\n".join([header, *lines]) + "\n").encode("utf-8")


def test_columns_are_those_of_rbl_auswertung() -> None:
    assert SOURCE_COLUMNS == ("Quellen_ID", "Bezeichnung", "rms-RBL", "Ausschließen")


def test_parse_flags_and_order() -> None:
    result = parse_sources_csv(
        _csv(
            "95;Test-ITCS <A>;Ja;Nein",
            " 2 ; Stadt Bus ;nein;JA",  # trimmed, any case
            "17;rms-Leitstelle;0;x",  # x counts as yes, as in rbl-auswertung
            '33;"mit ; drin";true;1',
        )
    )
    assert result.errors == []
    assert result.entries == [
        SourceEntry("95", "Test-ITCS <A>", rms_rbl=True, excluded=False),
        SourceEntry("2", "Stadt Bus", rms_rbl=False, excluded=True),
        SourceEntry("17", "rms-Leitstelle", rms_rbl=False, excluded=True),
        SourceEntry("33", "mit ; drin", rms_rbl=True, excluded=True),
    ]


def test_columns_by_name_and_old_files_without_flags() -> None:
    # rbl-auswertung reads the columns by name; old files lack rms-RBL and Ausschließen.
    result = parse_sources_csv(_csv("Nein;Stadtwerke rms;9", header="Ausschließen;Bezeichnung;Quellen_ID"))
    assert result.entries == [SourceEntry("9", "Stadtwerke rms", rms_rbl=True, excluded=False)]
    result = parse_sources_csv(_csv("4;Nahverkehr", header="Quellen_ID;Bezeichnung"))
    assert result.entries == [SourceEntry("4", "Nahverkehr", rms_rbl=False, excluded=False)]


def test_parse_bom_and_windows_encoding() -> None:
    text = HEADER + "\n5;Überland äöü;Nein;Ja\n"
    for data in (b"\xef\xbb\xbf" + text.encode("utf-8"), text.encode("cp1252")):
        assert parse_sources_csv(data).entries == [SourceEntry("5", "Überland äöü", excluded=True)]


def test_parse_reports_bad_rows_duplicates_and_empty() -> None:
    result = parse_sources_csv(
        _csv(
            "1;A;Nein;Ja",
            ";;;",  # empty: skipped
            ";nur Name;Nein;Ja",  # no ID: skipped, rbl-auswertung ignores it as well
            "1;A doppelt;Nein;Nein",  # same ID: first wins
            "7;8;9;Ja;zu viel",
            "4;5" + "x" * 300 + ";Nein;Nein",
            "70;95;Nein;Ja",  # ok: name may contain digits
            "70;95x;Nein;Ja",  # duplicate
            "3;4;Nein;Ja".replace("3", "3;"),  # ID with ';' becomes an extra column
        )
    )
    assert [e.source_id for e in result.entries] == ["1", "70"]
    assert result.duplicates == 2
    assert result.skipped_empty == 2
    assert result.errors == [
        "Zeile 6: mehr Spalten als die Kopfzeile.",
        "Zeile 7: Eintrag zu lang.",
        "Zeile 10: mehr Spalten als die Kopfzeile.",
    ]


@pytest.mark.parametrize(
    "data",
    [b"", b"   \n", _csv("1;A", header="ID;Name"), _csv("1;A", header="Bezeichnung;rms-RBL")],
)
def test_parse_refuses_empty_or_unknown_files(data: bytes) -> None:
    result = parse_sources_csv(data)
    assert result.entries == []
    assert len(result.errors) == 1


def test_parse_refuses_too_many_entries() -> None:
    result = parse_sources_csv(_csv(*(f"{i};Q{i};Nein;Nein" for i in range(5001))))
    assert result.entries == []
    assert result.errors == ["Zu viele Quellen (5001, höchstens 5000)."]


@pytest.mark.parametrize(
    ("quelle", "ids"),
    [
        (None, []),
        ("", []),
        ("95", ["95"]),
        ("70;95", ["70", "95"]),
        (" 70 ; 95 ;", ["70", "95"]),
    ],
)
def test_source_ids_of_a_journey(quelle: str | None, ids: list[str]) -> None:
    assert source_ids(quelle) == ids


def test_journey_is_excluded_if_any_of_its_sources_is() -> None:
    excluded = {"95", "%_"}
    assert is_excluded(excluded, "95")
    assert is_excluded(excluded, "70;95")  # double delivery with an excluded source
    assert not is_excluded(excluded, "9")
    assert not is_excluded(excluded, "195")  # whole IDs only
    assert not is_excluded(excluded, None)  # without VDV there is no source
    assert not is_excluded(set(), "95")
    assert is_excluded(excluded, "%_")


def test_export_round_trip_in_rbl_format() -> None:
    entries = [
        SourceEntry("95", 'Test "ITCS"; A', rms_rbl=True, excluded=False),
        SourceEntry("2", "Stadt\nBus", excluded=True),
    ]
    text = sources_to_csv(entries)
    assert text.splitlines()[0] == HEADER
    assert text.splitlines()[1] == '95;"Test ""ITCS""; A";Ja;Nein'
    assert parse_sources_csv(text.encode("utf-8")).entries == entries
