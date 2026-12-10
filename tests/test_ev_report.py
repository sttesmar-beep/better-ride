"""ev_report adapter, pinned against a synthetic CSV.

The repository is public, so the fixture is invented (decision 2026-12-09):
same columns, quoting and value kinds as the real report, but made-up FIDs,
stops and operators. The real URL lives only in the server's env file.

Fixture rows (R1..R12, in file order):

* R1  Soll, delay 0, freiwillige Lieferung
* R2  Soll, delay 12, verpflichtende Lieferung
* R3  Soll, delay 45, verpflichtende Lieferung (Schiene)
* R4  Soll, FID but no delay, lokal verpflichtende Lieferung
* R5  Soll, no FID/quelle/delay
* R6  like R5, "Liefern keine Prognosedaten"
* R7  Zusatz (op_* empty), delay 3, same planned run as R1 -> duplicate
* R8  Zusatz, FID, no delay
* R9/R10 same FID at two start stops, delays 5 and 9 -> one journey, 9
* R11 name with quote, semicolon and umlaut, delay 30, departs 23:59
* R12 name with trailing blanks, delay 0, departs after midnight
"""

from __future__ import annotations

import csv
import io
import logging
from datetime import date
from pathlib import Path

import httpx
import pytest

from better_ride.kpi import Metric, compute_kpis
from better_ride.logging_setup import setup_logging
from better_ride.model import SourceKey
from better_ride.sources.base import SourceError
from better_ride.sources.ev_report import EV_REPORT_ROW_LIMIT, EvReportSource, parse_report

FIXTURE = Path(__file__).parent / "fixtures" / "ev_report_synthetic.csv"
URL = "https://example.invalid/intern/ev_report?token=geheim-ev-0000"
KEY = SourceKey("hrt1", "hrt2", "ev_report")


@pytest.fixture(scope="module")
def text() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def test_kpis_from_synthetic_report(text: str) -> None:
    parsed = parse_report(text)
    trips, row_count = parsed.trips, parsed.row_count
    assert row_count == 12
    kpis = compute_kpis(trips)
    assert kpis == {
        Metric.VISIBLE_TRIPS: 11,  # R9/R10 are one journey
        Metric.WITH_OPERATOR_DATA: 9,
        Metric.WITHOUT_PREDICTION: 2,  # R4, R8 (FID, no delay); R5/R6 are without VDV
        Metric.NEVER_PREDICTED: 2,  # R4, R8: in this single snapshot never with delay
        Metric.WITHOUT_VDV: 2,  # R5, R6
        Metric.DELAY_GE_HIGH: 3,  # R2, R3, R11
        Metric.DELAY_GE_SEVERE: 2,  # R3, R11
        Metric.EXTRA_TRIPS: 2,  # R7, R8
        Metric.DUPLICATE_TRIPS: 1,  # R1 + R7
        Metric.MANDATORY_TRIPS: 3,  # R2, R3, R4
    }


def test_row_mapping(text: str) -> None:
    trips = parse_report(text).trips
    first = trips[0]
    assert first.journey_ref == "1001#SRC1"
    assert first.source_id == "SRC1"  # FID suffix = data supplier
    assert first.line == "Bus 101"
    assert first.start_time == "15:00"
    assert first.schedule_key == "Bus 101|100|09.12.26 15:00|200"
    assert first.delay_minutes == 0
    assert first.has_prediction is True


def test_no_fid_means_no_identity_and_no_vdv(text: str) -> None:
    trips = parse_report(text).trips
    r5 = trips[4]
    assert r5.journey_ref is None
    assert r5.source_id is None
    assert r5.has_vdv is False
    assert r5.has_prediction is False
    assert r5.delay_minutes is None


def test_same_fid_is_one_journey_with_highest_delay(text: str) -> None:
    trips = parse_report(text).trips
    (g,) = [t for t in trips if t.journey_ref == "1009#SRC1"]
    assert g.delay_minutes == 9


def test_nasty_names_survive(text: str) -> None:
    trips = parse_report(text).trips
    lines = [t.line for t in trips]
    assert 'Bus "Ü;1"' in lines
    assert "Tram 9" in lines  # trailing blanks stripped


def test_missing_column_is_a_format_error(text: str) -> None:
    broken = text.replace('"curr_delay"', '"delay_now"', 1)
    with pytest.raises(SourceError, match="curr_delay"):
        parse_report(broken)


@pytest.mark.parametrize("body", ["", "   \n", "<html><body>Login</body></html>"])
def test_empty_or_garbage_is_an_error(body: str) -> None:
    with pytest.raises(SourceError):
        parse_report(body)


def test_header_only_is_zero_trips(text: str) -> None:
    header = text.splitlines()[0] + "\n"
    parsed = parse_report(header)
    trips, row_count = parsed.trips, parsed.row_count
    assert trips == []
    assert row_count == 0


def test_unparseable_delay_counts_as_no_prediction(text: str) -> None:
    broken = text.replace('"12";"verpflichtende Lieferung"', '"zwölf";"verpflichtende Lieferung"', 1)
    trips = parse_report(broken).trips
    assert trips[1].delay_minutes is None
    assert trips[1].has_prediction is False


def _big_report(rows: int) -> str:
    out = io.StringIO()
    reader = csv.reader(io.StringIO(FIXTURE.read_text(encoding="utf-8")), delimiter=";")
    header, template = next(reader), next(reader)
    writer = csv.writer(out, delimiter=";", quoting=csv.QUOTE_ALL, lineterminator="\n")
    writer.writerow(header)
    fid = header.index("fid")
    for i in range(rows):
        row = list(template)
        row[fid] = f"{i}#SRC1"
        writer.writerow(row)
    return out.getvalue()


def _source() -> EvReportSource:
    return EvReportSource(KEY, url=URL)


def test_fetch_flags_row_limit(mock_http) -> None:
    body = _big_report(EV_REPORT_ROW_LIMIT)
    mock_http(lambda req: httpx.Response(200, text=body))
    result = _source().fetch()
    assert result.row_limit == EV_REPORT_ROW_LIMIT
    assert result.limit_hit is True
    assert len(result.trips) == EV_REPORT_ROW_LIMIT


def test_fetch_below_limit(mock_http, text: str) -> None:
    mock_http(lambda req: httpx.Response(200, text=text))
    result = _source().fetch()
    assert result.key == KEY
    assert result.limit_hit is False
    assert len(result.trips) == 11
    assert result.observed_at is not None


def test_http_error_hides_url(mock_http, caplog: pytest.LogCaptureFixture) -> None:
    mock_http(lambda req: httpx.Response(503, text="down"))
    setup_logging("INFO")
    caplog.set_level(logging.INFO)
    with pytest.raises(SourceError) as info:
        _source().fetch()
    assert "503" in str(info.value)
    assert "geheim-ev" not in str(info.value)
    assert "example.invalid" not in str(info.value)
    assert "geheim-ev" not in caplog.text


def test_network_error_hides_url(mock_http, caplog: pytest.LogCaptureFixture) -> None:
    def fail(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot connect to {req.url}")

    mock_http(fail)
    setup_logging("INFO")
    caplog.set_level(logging.INFO)
    with pytest.raises(SourceError) as info:
        _source().fetch()
    assert "geheim-ev" not in str(info.value)
    assert info.value.__cause__ is None
    assert "geheim-ev" not in caplog.text


def test_missing_url_is_an_error() -> None:
    with pytest.raises(SourceError, match="EV_REPORT_URL"):
        EvReportSource(KEY, url=None).fetch()


# --- day memory records (decision 2026-12-09) ---


def test_day_records_one_per_journey(text: str) -> None:
    records = parse_report(text).day_records
    assert len(records) == 11  # R9/R10 share one FID
    assert {r.service_day for r in records} == {date(2026, 12, 9)}  # opdate, not fdepdate
    keys = [r.journey_key for r in records]
    assert len(set(keys)) == len(keys)


def test_day_record_fields(text: str) -> None:
    (r1,) = [r for r in parse_report(text).day_records if r.fid == "1001#SRC1"]
    assert r1.journey_key == "1001#SRC1"
    assert r1.line == "Bus 101"
    assert r1.product == "Bus"
    assert r1.quelle == "SRC1"
    assert r1.info_ev == "freiwillige Lieferung"
    assert r1.op_short == "TST"
    assert r1.op_full == "Testbetrieb GmbH; Musterstadt"
    assert (r1.first_stop_no, r1.first_departure, r1.last_stop_no, r1.last_arrival) == (
        "100",
        "15:00",
        "200",
        "16:00",
    )
    assert r1.first_stop_name == 'Start-Halt; "A"'
    assert r1.last_stop_name == "Ziel-Halt 'Ö'"
    assert (r1.min_delay, r1.max_delay, r1.has_vdv, r1.is_extra) == (0, 0, True, False)


def test_day_record_keeps_dates_and_long_operator_for_the_weekly_file(text: str) -> None:
    records = {r.fid: r for r in parse_report(text).day_records}
    r1 = records["1001#SRC1"]
    assert (r1.first_departure_date, r1.last_arrival_date, r1.op_long) == (
        "09.12.26",
        "09.12.26",
        "Testbetrieb GmbH",
    )
    assert records["1012#SRC1"].first_departure_date == "10.12.26"  # after midnight, opdate stays 09.12.
    assert records["1012#SRC1"].service_day == date(2026, 12, 9)
    assert records["1007#SRC1"].op_long is None  # Zusatz without operator data


def test_day_record_merges_same_fid_min_max(text: str) -> None:
    (g,) = [r for r in parse_report(text).day_records if r.fid == "1009#SRC1"]
    assert (g.min_delay, g.max_delay) == (5, 9)


def test_day_record_without_fid_gets_own_key(text: str) -> None:
    no_fid = [r for r in parse_report(text).day_records if r.fid is None]
    assert len(no_fid) == 2  # R5, R6
    assert all(r.journey_key.startswith("~") for r in no_fid)
    assert all(not r.has_vdv and r.min_delay is None and r.max_delay is None for r in no_fid)


def test_trip_carries_service_day(text: str) -> None:
    assert {t.service_day for t in parse_report(text).trips} == {date(2026, 12, 9)}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("09.12.26", date(2026, 12, 9)), ("09.12.2026", date(2026, 12, 9)), ("2026-12-09", date(2026, 12, 9))],
)
def test_service_day_formats(text: str, raw: str, expected: date) -> None:
    changed = text.replace(
        '"Bus 101";"1001#SRC1";"SRC1";"Bus";"09.12.26"', f'"Bus 101";"1001#SRC1";"SRC1";"Bus";"{raw}"'
    )
    (r1,) = [r for r in parse_report(changed).day_records if r.fid == "1001#SRC1"]
    assert r1.service_day == expected


@pytest.mark.parametrize("raw", ["", "31.02.26", "gestern"])
def test_bad_service_day_skips_only_day_record(text: str, raw: str) -> None:
    changed = text.replace(
        '"Bus 101";"1001#SRC1";"SRC1";"Bus";"09.12.26"', f'"Bus 101";"1001#SRC1";"SRC1";"Bus";"{raw}"'
    )
    parsed = parse_report(changed)
    assert len(parsed.trips) == 11  # still counted live
    assert parsed.skipped_day_rows == 1
    assert not [r for r in parsed.day_records if r.fid == "1001#SRC1"]
