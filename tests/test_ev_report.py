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
    trips, row_count = parse_report(text)
    assert row_count == 12
    kpis = compute_kpis(trips)
    assert kpis == {
        Metric.VISIBLE_TRIPS: 11,  # R9/R10 are one journey
        Metric.WITH_OPERATOR_DATA: 9,
        Metric.WITHOUT_PREDICTION: 2,  # R4, R8 (FID, no delay); R5/R6 are without VDV
        Metric.NEVER_PREDICTED: 0,
        Metric.WITHOUT_VDV: 2,  # R5, R6
        Metric.DELAY_GE_HIGH: 3,  # R2, R3, R11
        Metric.DELAY_GE_SEVERE: 2,  # R3, R11
        Metric.EXTRA_TRIPS: 2,  # R7, R8
        Metric.DUPLICATE_TRIPS: 1,  # R1 + R7
        Metric.MANDATORY_TRIPS: 3,  # R2, R3, R4
    }


def test_row_mapping(text: str) -> None:
    trips, _ = parse_report(text)
    first = trips[0]
    assert first.journey_ref == "1001#SRC1"
    assert first.source_id == "SRC1"  # FID suffix = data supplier
    assert first.line == "Bus 101"
    assert first.start_time == "15:00"
    assert first.schedule_key == "Bus 101|100|09.12.26 15:00|200"
    assert first.delay_minutes == 0
    assert first.has_prediction is True


def test_no_fid_means_no_identity_and_no_vdv(text: str) -> None:
    trips, _ = parse_report(text)
    r5 = trips[4]
    assert r5.journey_ref is None
    assert r5.source_id is None
    assert r5.has_vdv is False
    assert r5.has_prediction is False
    assert r5.delay_minutes is None


def test_same_fid_is_one_journey_with_highest_delay(text: str) -> None:
    trips, _ = parse_report(text)
    (g,) = [t for t in trips if t.journey_ref == "1009#SRC1"]
    assert g.delay_minutes == 9


def test_nasty_names_survive(text: str) -> None:
    trips, _ = parse_report(text)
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
    trips, row_count = parse_report(header)
    assert trips == []
    assert row_count == 0


def test_unparseable_delay_counts_as_no_prediction(text: str) -> None:
    broken = text.replace('"12";"verpflichtende Lieferung"', '"zwölf";"verpflichtende Lieferung"', 1)
    trips, _ = parse_report(broken)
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
