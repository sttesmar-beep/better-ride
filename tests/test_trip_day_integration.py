"""Day memory per journey (``trip_day``) against a real Postgres.

Skipped unless ``BETTER_RIDE_TEST_DATABASE_URL`` points at a *throwaway*
database: the tests truncate the tables. Never point this at a live database.
"""

from __future__ import annotations

import os
import random
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from better_ride.blacklist import NO_OPERATOR, BlacklistRule, matches
from better_ride.collector import poll_once
from better_ride.db import Store
from better_ride.itcs_sources import SourceEntry, is_excluded
from better_ride.model import FetchResult, SourceKey, Trip, TripDayRecord
from better_ride.sources.base import Source

DB_URL = os.environ.get("BETTER_RIDE_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not DB_URL, reason="BETTER_RIDE_TEST_DATABASE_URL nicht gesetzt")

KEY = SourceKey("hrt1", "hrt2", "ev_report")
OTHER = SourceKey("hrt2", "hrt2", "ev_report")
DAY = date(2026, 12, 9)


@pytest.fixture
def store() -> Iterator[Store]:
    assert DB_URL is not None
    s = Store(DB_URL)
    s.open()
    s.init_schema()
    s.init_schema()  # idempotent
    with s._pool.connection() as conn:
        conn.execute(
            "TRUNCATE kpi_snapshot, fetch_run, trip_day, operator_blacklist, blacklist_rule, itcs_source"
        )
        conn.commit()
    yield s
    s.close()


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 12, 9, hour, minute, tzinfo=UTC)


def _rec(key: str = "1001#SRC1", *, delay: int | None, day: date = DAY, **over: object) -> TripDayRecord:
    base = TripDayRecord(
        service_day=day,
        journey_key=key,
        fid=key if not key.startswith("~") else None,
        line="Bus 101",
        product="Bus",
        quelle="SRC1",
        info_ev="freiwillige Lieferung",
        op_short="TST",
        op_full="Testbetrieb GmbH; Musterstadt",
        first_stop_no="100",
        first_stop_name='Start-Halt; "A"',
        first_departure="15:00",
        last_stop_no="200",
        last_stop_name="Ziel-Halt 'Ö' %_",
        last_arrival="16:00",
        is_extra=False,
        has_vdv=True,
        min_delay=delay,
        max_delay=delay,
    )
    return replace(base, **over)  # type: ignore[arg-type]


def test_sightings_and_min_max_accumulate(store: Store) -> None:
    store.upsert_trip_days(KEY, [_rec(delay=None)], observed_at=_at(15, 0))
    store.upsert_trip_days(KEY, [_rec(delay=4)], observed_at=_at(15, 5))
    store.upsert_trip_days(KEY, [_rec(delay=-1)], observed_at=_at(15, 10))
    store.upsert_trip_days(KEY, [_rec(delay=None)], observed_at=_at(15, 15))
    row = store.get_trip_day(KEY, DAY, "1001#SRC1")
    assert row is not None
    assert row["sightings"] == 4
    assert row["sightings_with_delay"] == 2
    assert (row["min_delay"], row["max_delay"]) == (-1, 4)
    assert (row["first_seen"], row["last_seen"]) == (_at(15, 0), _at(15, 15))
    assert row["has_vdv"] is True
    assert row["last_stop_name"] == "Ziel-Halt 'Ö' %_"


def test_same_poll_written_twice_counts_once(store: Store) -> None:
    store.upsert_trip_days(KEY, [_rec(delay=2)], observed_at=_at(15, 0))
    store.upsert_trip_days(KEY, [_rec(delay=2)], observed_at=_at(15, 0))
    row = store.get_trip_day(KEY, DAY, "1001#SRC1")
    assert row is not None
    assert row["sightings"] == 1


def test_late_older_poll_does_not_move_last_seen(store: Store) -> None:
    store.upsert_trip_days(KEY, [_rec(delay=2)], observed_at=_at(15, 10))
    store.upsert_trip_days(KEY, [_rec(delay=7)], observed_at=_at(15, 5))
    row = store.get_trip_day(KEY, DAY, "1001#SRC1")
    assert row is not None
    assert row["sightings"] == 1
    assert row["last_seen"] == _at(15, 10)


def test_vdv_once_seen_stays(store: Store) -> None:
    store.upsert_trip_days(KEY, [_rec(delay=None, has_vdv=True)], observed_at=_at(15, 0))
    store.upsert_trip_days(KEY, [_rec(delay=None, has_vdv=False)], observed_at=_at(15, 5))
    row = store.get_trip_day(KEY, DAY, "1001#SRC1")
    assert row is not None
    assert row["has_vdv"] is True


def test_latest_master_data_wins(store: Store) -> None:
    store.upsert_trip_days(KEY, [_rec(delay=0, info_ev="freiwillige Lieferung")], observed_at=_at(15, 0))
    store.upsert_trip_days(KEY, [_rec(delay=0, info_ev="verpflichtende Lieferung")], observed_at=_at(15, 5))
    row = store.get_trip_day(KEY, DAY, "1001#SRC1")
    assert row is not None
    assert row["info_ev"] == "verpflichtende Lieferung"


def test_keys_and_days_are_kept_apart(store: Store) -> None:
    store.upsert_trip_days(KEY, [_rec(delay=1)], observed_at=_at(15, 0))
    store.upsert_trip_days(OTHER, [_rec(delay=9)], observed_at=_at(15, 0))
    store.upsert_trip_days(KEY, [_rec(delay=5, day=date(2026, 12, 10))], observed_at=_at(15, 0))
    assert store.get_trip_day(KEY, DAY, "1001#SRC1")["max_delay"] == 1  # type: ignore[index]
    assert store.get_trip_day(OTHER, DAY, "1001#SRC1")["max_delay"] == 9  # type: ignore[index]
    assert store.get_trip_day(KEY, date(2026, 12, 10), "1001#SRC1")["max_delay"] == 5  # type: ignore[index]


def test_predicted_journeys(store: Store) -> None:
    store.upsert_trip_days(
        KEY,
        [_rec("A#S", delay=3), _rec("B#S", delay=None), _rec("~Bus|1|x|2", delay=None, has_vdv=False)],
        observed_at=_at(15, 0),
    )
    found = store.predicted_journeys(KEY, [(DAY, "A#S"), (DAY, "B#S"), (date(2026, 12, 10), "A#S")])
    assert found == {(DAY, "A#S")}
    assert store.predicted_journeys(KEY, []) == set()


def test_prune_keeps_recent_days(store: Store) -> None:
    for day in (date(2026, 9, 9), date(2026, 9, 10), DAY):
        store.upsert_trip_days(KEY, [_rec(delay=1, day=day)], observed_at=_at(15, 0))
    assert store.prune_trip_days(older_than=date(2026, 9, 10)) == 1
    assert store.get_trip_day(KEY, date(2026, 9, 9), "1001#SRC1") is None
    assert store.get_trip_day(KEY, date(2026, 9, 10), "1001#SRC1") is not None


# --- collector: "Bisher nie mit Prognose" from the day memory ---


class _ScriptedSource(Source):
    """Returns the next prepared result on each fetch."""

    name = "scripted"

    def __init__(self, results: list[FetchResult]) -> None:
        super().__init__(KEY)
        self._results = list(results)

    def fetch(self) -> FetchResult:
        return self._results.pop(0)


def _poll(journey: str, delay: int | None, at: datetime) -> FetchResult:
    trip = Trip(
        journey_ref=journey,
        has_vdv=True,
        has_prediction=delay is not None,
        delay_minutes=delay,
        ever_predicted=delay is not None,
        service_day=DAY,
    )
    return FetchResult(key=KEY, trips=[trip], day_records=[_rec(journey, delay=delay)], observed_at=at)


def test_never_predicted_uses_day_memory(store: Store) -> None:
    source = _ScriptedSource(
        [
            _poll("A#S", 3, _at(15, 0)),  # had a prediction ...
            _poll("A#S", None, _at(15, 20)),  # ... lost it: without prediction, not "never"
            _poll("B#S", None, _at(15, 40)),  # never had one
        ]
    )
    assert poll_once(source, store, today=DAY)
    assert poll_once(source, store, today=DAY)
    first = store.latest_kpis(KEY)
    assert (first["without_prediction"], first["never_predicted"]) == (1, 0)
    assert poll_once(source, store, today=DAY)
    second = store.latest_kpis(KEY)
    assert (second["without_prediction"], second["never_predicted"]) == (1, 1)


def test_collector_prunes_by_retention(store: Store) -> None:
    store.upsert_trip_days(KEY, [_rec("OLD#S", delay=1, day=date(2026, 9, 1))], observed_at=_at(15, 0))
    source = _ScriptedSource([_poll("A#S", 1, _at(15, 5))])
    assert poll_once(source, store, today=DAY, retention_days=91)
    assert store.get_trip_day(KEY, date(2026, 9, 1), "OLD#S") is None
    assert store.get_trip_day(KEY, DAY, "A#S") is not None


def test_trip_days_for_days(store: Store) -> None:
    store.upsert_trip_days(KEY, [_rec("B#S", delay=1), _rec("A#S", delay=2)], observed_at=_at(15, 0))
    store.upsert_trip_days(KEY, [_rec("C#S", delay=1, day=date(2026, 12, 10))], observed_at=_at(15, 0))
    store.upsert_trip_days(OTHER, [_rec("Z#S", delay=1)], observed_at=_at(15, 0))
    rows = store.trip_days(KEY, [DAY])
    assert [r["journey_key"] for r in rows] == ["A#S", "B#S"]  # sorted, only this key and day


def test_poll_coverage_counts_ok_runs_per_local_day(store: Store) -> None:
    # 23:30 UTC on Dec 8 is already Dec 9 in Berlin (UTC+1)
    store.record_fetch(KEY, observed_at=datetime(2026, 12, 8, 23, 30, tzinfo=UTC), ok=True)
    store.record_fetch(KEY, observed_at=_at(12, 0), ok=True)
    store.record_fetch(KEY, observed_at=_at(12, 5), ok=False)
    store.record_fetch(OTHER, observed_at=_at(12, 0), ok=True)
    coverage = store.poll_coverage(KEY, [DAY, date(2026, 12, 10)], interval_seconds=43200)
    assert coverage == {DAY: 1.0}  # 2 ok of 2 expected; no runs on Dec 10 -> absent


def test_compare_week_command(store: Store, tmp_path, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    from better_ride.cli import main
    from better_ride.config import ENV_FILE_VAR

    store.upsert_trip_days(KEY, [_rec("A#1", delay=2)], observed_at=_at(15, 0))
    store.record_fetch(KEY, observed_at=_at(15, 0), ok=True)
    weekly = tmp_path / "woche.csv"
    weekly.write_text(
        "opdate;fstopno;lstopno;info_EV;op_full;quelle;name;ohnevdv_meldung;Min_Delay;Max_Delay;fid;"
        "Anzahl_Vorkommen;fdep;larr\n"
        "09.12.26;100;200;x;Test;1;Bus 1;0;2;2;A#1;4;15:00;16:00\n",
        encoding="utf-8",
    )
    monkeypatch.delenv(ENV_FILE_VAR, raising=False)
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    assert main(["compare-week", str(weekly)]) == 0
    out = capsys.readouterr().out
    assert "## 2026-12-09" in out
    assert "Gemeinsame FIDs: 1; gleiche Kategorie: 1 (100.0 %)" in out


def test_compare_week_missing_file(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from better_ride.cli import main

    monkeypatch.setenv("DATABASE_URL", DB_URL)
    assert main(["compare-week", str(tmp_path / "gibt-es-nicht.csv")]) == 1


# --- stage 4.1: summaries from the database ---


def test_service_days_newest_first_with_counts(store: Store) -> None:
    store.upsert_trip_days(KEY, [_rec("A#S", delay=1), _rec("B#S", delay=1)], observed_at=_at(15, 0))
    store.upsert_trip_days(KEY, [_rec("A#S", delay=1, day=date(2026, 12, 8))], observed_at=_at(15, 0))
    store.upsert_trip_days(OTHER, [_rec("Z#S", delay=1, day=date(2026, 12, 7))], observed_at=_at(15, 0))
    assert store.service_days(KEY) == [(DAY, 2), (date(2026, 12, 8), 1)]


def test_profiles_match_row_by_row_summary(store: Store) -> None:
    """Gegenrechnung: grouped in SQL == every row summarized one by one."""
    import random

    from better_ride.kpi import profile_from_row, summarize, summarize_by_operator

    rng = random.Random(1234)
    operators = ["Bus GmbH", 'Tram "Ü" & Co; KG', "  ", "100% _Rufbus_", None]
    records = []
    for i in range(400):
        lo = rng.choice([None, 0, 0, 1, -2, 45])
        hi = None if lo is None else rng.choice([lo, lo + 3, 0])
        records.append(
            _rec(
                f"{i}#S",
                delay=None,
                op_full=rng.choice(operators),
                is_extra=rng.random() < 0.1,
                has_vdv=rng.random() < 0.85,
                line=rng.choice(["X1", " 7 ", "Ü;1", None]),
                quelle=rng.choice(["46", "46;9", None]),
                min_delay=lo,
                max_delay=hi if hi is None or lo is None or hi >= lo else lo,
                day=rng.choice([DAY, date(2026, 12, 8)]),
            )
        )
    store.upsert_trip_days(KEY, records, observed_at=_at(15, 0))
    for extra_poll in range(1, 3):  # some journeys seen up to three times
        again = [r for r in records if rng.random() < 0.5]
        store.upsert_trip_days(KEY, again, observed_at=_at(15, 5 * extra_poll))

    days = [DAY, date(2026, 12, 8)]
    grouped = store.trip_day_profiles(KEY, days)
    single = [profile_from_row(r) for r in store.trip_days(KEY, days)]
    assert summarize(grouped) == summarize(single)
    assert summarize_by_operator(grouped) == summarize_by_operator(single)
    assert summarize(grouped).trips == 400
    for by, key_fn in (
        (("line",), lambda p: (p.operator, p.line)),
        (("quelle",), lambda p: (p.operator, p.quelle)),
        (("line", "quelle"), lambda p: (p.operator, p.line, p.quelle)),
    ):
        from better_ride.kpi import summarize_by

        assert summarize_by(store.trip_day_profiles(KEY, days, by=by), key_fn) == summarize_by(single, key_fn)
    assert summarize(store.trip_day_profiles(KEY, [DAY])).trips < 400
    assert store.trip_day_profiles(KEY, []) == []


def test_profiles_reject_unknown_grouping(store: Store) -> None:
    with pytest.raises(ValueError, match="grouping"):
        store.trip_day_profiles(KEY, [DAY], by=("op_full; DROP TABLE trip_day",))


# --- blacklist (simple, before stage 4.4) ---


def test_blacklist_rules_add_update_order_remove_replace(store: Store) -> None:
    assert store.blacklist_rules() == []
    store.blacklist_add_rule(BlacklistRule("Rhein-Neckar-Verkehr GmbH", "", "außerhalb RMV"))
    store.blacklist_add_rule(BlacklistRule(' Zarth "GmbH"; %_ ', " RE 9 ", ""))  # stored trimmed
    store.blacklist_add_rule(BlacklistRule("", "IC*", "Fernverkehr"))
    store.blacklist_add_rule(BlacklistRule("Rhein-Neckar-Verkehr GmbH", "", "neu"))  # same rule: comment only
    rules = store.blacklist_rules()
    assert [(r["operator"], r["line_pattern"], r["comment"]) for r in rules] == [
        ("Rhein-Neckar-Verkehr GmbH", "", "neu"),
        ('Zarth "GmbH"; %_', "RE 9", ""),
        ("", "IC*", "Fernverkehr"),
    ]
    with pytest.raises(ValueError):
        store.blacklist_add_rule(BlacklistRule(" ", "", "leer"))
    assert store.blacklist_remove_rule(rules[1]["id"]) is True
    assert store.blacklist_remove_rule(rules[1]["id"]) is False
    store.blacklist_replace([BlacklistRule("B", "", ""), BlacklistRule("A", "x", "y")])
    assert [(r["operator"], r["line_pattern"]) for r in store.blacklist_rules()] == [("B", ""), ("A", "x")]
    store.blacklist_replace([])
    assert store.blacklist_rules() == []


def test_old_operator_entries_move_to_rules_once(store: Store) -> None:
    with store._pool.connection() as conn:
        conn.execute("INSERT INTO operator_blacklist (operator, comment) VALUES ('Alt AG', 'von früher')")
        conn.commit()
    store.init_schema()
    store.init_schema()
    rules = store.blacklist_rules()
    assert [(r["operator"], r["line_pattern"], r["comment"]) for r in rules] == [("Alt AG", "", "von früher")]
    store.blacklist_remove_rule(rules[0]["id"])
    store.init_schema()
    assert store.blacklist_rules() == []  # a deleted rule does not come back


def test_blacklist_sql_matches_reference_rules(store: Store) -> None:
    """Gegenrechnung: the database hides exactly what ``blacklist.matches`` hides."""
    rng = random.Random(20261209)
    operators = ["Bus AG", "bus ag", " Bus AG ", "Bahn 'GmbH'", "100% _AG", "", "  ", None]
    lines = [
        "Bus E1",
        "BUS E20",
        "bus e3",
        "IC 2",
        "ICE",
        "1_x",
        "1x",
        "100%",
        "RE 9",
        "re 9",
        " RE 9 ",
        "",
        None,
    ]
    records = [
        _rec(f"{i}#S", delay=rng.choice([None, 1]), op_full=rng.choice(operators), line=rng.choice(lines))
        for i in range(300)
    ]
    store.upsert_trip_days(KEY, records, observed_at=_at(15, 0))
    rules = [
        BlacklistRule("Bus AG", "", ""),
        BlacklistRule("", "RE 9", ""),
        BlacklistRule("Bahn 'GmbH'", "IC*", ""),
        BlacklistRule("", "bus e?", ""),
        BlacklistRule("", "1_*", ""),
        BlacklistRule("100% _AG", "100%", ""),
        BlacklistRule(NO_OPERATOR, "ICE", ""),
    ]
    store.blacklist_replace(rules)

    def norm_op(r: TripDayRecord) -> str:
        return (r.op_full or "").strip() or NO_OPERATOR

    def hidden_by(rule: BlacklistRule) -> set[str]:
        return {r.journey_key for r in records if matches(rule, norm_op(r), (r.line or "").strip())}

    expected = set().union(*(hidden_by(rule) for rule in rules))
    assert 0 < len(expected) < len(records)
    shown = {r["journey_key"] for r in store.search_trip_days(KEY, [DAY], "")}
    everything = {r["journey_key"] for r in store.search_trip_days(KEY, [DAY], "", hide_blacklisted=False)}
    assert everything == {r.journey_key for r in records}
    assert everything - shown == expected
    assert sum(p.count for p in store.trip_day_profiles(KEY, [DAY])) == len(records) - len(expected)
    assert sum(p.count for p in store.trip_day_profiles(KEY, [DAY], hide_blacklisted=False)) == len(records)
    assert store.blacklisted_count(KEY, [DAY]) == len(expected)
    assert store.data_quality(KEY, [DAY])[0]["trips"] == len(records) - len(expected)
    ids = {(r["operator"], r["line_pattern"]): r["id"] for r in store.blacklist_rules()}
    hits = store.blacklist_hits(KEY, [DAY])
    assert {rule: hits.get(ids[(rule.operator, rule.line_pattern)], 0) for rule in rules} == {
        rule: len(hidden_by(rule)) for rule in rules
    }


def test_dates_and_long_operator_follow_the_latest_poll(store: Store) -> None:
    store.upsert_trip_days(KEY, [_rec(delay=1)], observed_at=_at(15, 0))  # record without the new fields
    row = store.get_trip_day(KEY, DAY, "1001#SRC1")
    assert row is not None
    assert (row["first_departure_date"], row["last_arrival_date"], row["op_long"]) == (None, None, None)
    rec = _rec(
        delay=2, first_departure_date="09.12.26", last_arrival_date="10.12.26", op_long='Test "Lang"; GmbH'
    )
    store.upsert_trip_days(KEY, [rec], observed_at=_at(15, 5))
    row = store.get_trip_day(KEY, DAY, "1001#SRC1")
    assert row is not None
    assert (row["first_departure_date"], row["last_arrival_date"], row["op_long"]) == (
        "09.12.26",
        "10.12.26",
        'Test "Lang"; GmbH',
    )
    assert row["sightings"] == 2


def test_weekly_export_streams_every_journey_and_reads_back(store: Store) -> None:
    from better_ride.compare import parse_weekly_file
    from better_ride.weekly_file import WEEKLY_COLUMNS, csv_lines

    records = [
        _rec(f"{i}#W", delay=i % 3 or None, op_full="Fremd AG" if i % 2 else "Bus AG") for i in range(23)
    ]
    records.append(_rec("~ohne", delay=None, fid=None, quelle=None, has_vdv=False))
    store.upsert_trip_days(KEY, records, observed_at=_at(15, 0))
    store.upsert_trip_days(KEY, [_rec("0#W", delay=-2, day=date(2026, 12, 8))], observed_at=_at(15, 0))
    store.blacklist_add_rule(BlacklistRule("Fremd AG", "", ""))  # the export ignores the blacklist
    days = [date(2026, 12, 8), DAY]
    streamed = list(store.iter_trip_days(KEY, days, chunk=5))
    assert streamed == store.trip_days(KEY, days)
    assert len(streamed) == 25
    assert list(store.iter_trip_days(KEY, [])) == []
    text = "".join(csv_lines(store.iter_trip_days(KEY, days, chunk=5), batch=7))
    assert text.count("\n") == 26
    back = parse_weekly_file(text.encode("utf-8"))
    assert sorted((w.service_day, w.fid or "", w.min_delay, w.max_delay, w.has_vdv) for w in back) == sorted(
        (r["service_day"], r["fid"] or "", r["min_delay"], r["max_delay"], r["has_vdv"]) for r in streamed
    )
    assert text.splitlines()[0].split(";") == [f'"{c}"' for c in WEEKLY_COLUMNS]


def test_itcs_sources_exclude_include_replace(store: Store) -> None:
    assert store.itcs_sources() == []
    store.itcs_source_exclude(" 95 ", " Test-ITCS ")  # unknown ID: added, stored trimmed
    store.itcs_source_exclude("70", "")
    store.itcs_source_exclude("95", "")  # empty name keeps the known one
    assert [(r["source_id"], r["label"], r["rms_rbl"], r["excluded"]) for r in store.itcs_sources()] == [
        ("95", "Test-ITCS", False, True),
        ("70", "", False, True),
    ]
    with pytest.raises(ValueError):
        store.itcs_source_exclude(" ", "leer")
    with pytest.raises(ValueError):
        store.itcs_source_exclude("70;95", "zwei")
    assert store.itcs_source_include("95") is True  # stays in the list, no longer excluded
    assert store.itcs_source_include("gibt es nicht") is False
    assert [(r["source_id"], r["excluded"]) for r in store.itcs_sources()] == [("95", False), ("70", True)]
    assert store.excluded_source_count() == 1
    store.itcs_sources_replace([SourceEntry("2", "B", rms_rbl=True), SourceEntry("1", "A", excluded=True)])
    assert [(r["source_id"], r["rms_rbl"], r["excluded"]) for r in store.itcs_sources()] == [
        ("2", True, False),
        ("1", False, True),
    ]
    store.itcs_source_exclude("2", "neu")
    assert store.itcs_sources()[0]["label"] == "neu"
    store.itcs_sources_replace([])
    assert store.itcs_sources() == []


def test_hiding_matches_reference_for_rules_and_sources(store: Store) -> None:
    """Gegenrechnung: rules OR excluded sources hide exactly what the references hide."""
    rng = random.Random(20261210)
    quellen = ["95", "9", "195", "70;95", " 70 ; 9 ", "95;", "%_", "%", "", None]
    records = [
        _rec(
            f"{i}#Q",
            delay=1,
            quelle=rng.choice(quellen),
            op_full=rng.choice(["Bus AG", "Bahn AG", ""]),
            line=rng.choice(["1", "RE 9"]),
        )
        for i in range(300)
    ]
    store.upsert_trip_days(KEY, records, observed_at=_at(15, 0))
    rules = [BlacklistRule("Bus AG", "1", "")]
    store.blacklist_replace(rules)
    store.itcs_sources_replace(
        [
            SourceEntry("95", "x", excluded=True),
            SourceEntry("9", "nicht ausgeschlossen"),
            SourceEntry("%_", "gemein", excluded=True),
        ]
    )
    excluded = {"95", "%_"}

    def by_rule(r: TripDayRecord) -> bool:
        return any(
            matches(rule, (r.op_full or "").strip() or NO_OPERATOR, (r.line or "").strip()) for rule in rules
        )

    expected = {r.journey_key for r in records if by_rule(r) or is_excluded(excluded, r.quelle)}
    assert 0 < len(expected) < len(records)
    shown = {r["journey_key"] for r in store.search_trip_days(KEY, [DAY], "")}
    assert {r.journey_key for r in records} - shown == expected
    assert sum(p.count for p in store.trip_day_profiles(KEY, [DAY])) == len(records) - len(expected)
    assert store.blacklisted_count(KEY, [DAY]) == len(expected)
    assert store.data_quality(KEY, [DAY])[0]["trips"] == len(records) - len(expected)
    assert store.source_exclusion_hits(KEY, [DAY]) == {
        source: n
        for source in sorted(excluded)
        if (n := sum(1 for r in records if is_excluded({source}, r.quelle)))
    }
    assert store.source_exclusion_hits(KEY, []) == {}


def test_shared_schedule_hides_blacklisted(store: Store) -> None:
    store.upsert_trip_days(
        KEY, [_rec("1#A", delay=1), _rec("2#B", delay=1, is_extra=True, op_full="")], observed_at=_at(15, 0)
    )
    assert len(store.trip_days_with_shared_schedule(KEY, [DAY])) == 2
    store.blacklist_add_rule(BlacklistRule(NO_OPERATOR, "", ""))
    assert store.trip_days_with_shared_schedule(KEY, [DAY]) == []


# --- single journeys (stage 4.2) ---


def test_search_trip_days(store: Store) -> None:
    store.upsert_trip_days(
        KEY,
        [
            _rec("1#S", delay=1, line="X1", op_full="Bus GmbH"),
            _rec("2#S", delay=1, line="100%_Bus", op_full="Tram AG"),
            _rec("3#S", delay=1, line="7", op_full="Bus GmbH", last_stop_name="Hauptwache"),
            _rec("4#S", delay=1, line="X1", op_full="Bus GmbH", day=date(2026, 12, 8)),
        ],
        observed_at=_at(15, 0),
    )
    keys = lambda rows: [r["journey_key"] for r in rows]  # noqa: E731
    assert keys(store.search_trip_days(KEY, [DAY], "")) == ["3#S", "1#S", "2#S"]  # by operator, line
    assert keys(store.search_trip_days(KEY, [DAY], "x1")) == ["1#S"]  # case-insensitive
    assert keys(store.search_trip_days(KEY, [DAY], "100%_")) == ["2#S"]  # % and _ are literal
    assert keys(store.search_trip_days(KEY, [DAY], "%")) == ["1#S", "2#S"]  # literal %, 3#S has none
    assert keys(store.search_trip_days(KEY, [DAY], "hauptwache")) == ["3#S"]  # stop names
    assert keys(store.search_trip_days(KEY, [DAY], "3#S")) == ["3#S"]  # FID
    assert keys(store.search_trip_days(KEY, [DAY], "", limit=2)) == ["3#S", "1#S"]
    assert store.search_trip_days(KEY, [], "x") == []


def test_shared_schedule_rows_only_where_run_repeats(store: Store) -> None:
    store.upsert_trip_days(
        KEY,
        [
            _rec("1#A", delay=1),
            _rec("2#B", delay=1, is_extra=True),  # same run as 1#A
            _rec("3#A", delay=1, first_departure="16:00"),  # alone
            _rec("4#A", delay=1, line=" ", first_departure="17:00"),
            _rec("5#B", delay=1, line="", first_departure="17:00"),  # incomplete run: never
            _rec("6#A", delay=1, day=date(2026, 12, 8)),  # same run, other day
        ],
        observed_at=_at(15, 0),
    )
    rows = store.trip_days_with_shared_schedule(KEY, [DAY, date(2026, 12, 8)])
    assert [r["journey_key"] for r in rows] == ["1#A", "2#B"]
    assert store.trip_days_with_shared_schedule(KEY, []) == []


def test_search_extra_only(store: Store) -> None:
    store.upsert_trip_days(
        KEY, [_rec("1#A", delay=1), _rec("2#B", delay=None, is_extra=True)], observed_at=_at(15, 0)
    )
    assert [r["journey_key"] for r in store.search_trip_days(KEY, [DAY], "", extra_only=True)] == ["2#B"]


def test_data_quality_counts_respect_blacklist(store: Store) -> None:
    store.upsert_trip_days(
        KEY,
        [
            _rec("1#A", delay=1),
            _rec("2#A", delay=1, line="  ", quelle=None),  # no line, VDV without source
            _rec("~x", delay=None, has_vdv=False, quelle=None, op_full=None),  # no FID, no operator
            _rec("3#A", delay=1, first_stop_no=""),  # no first stop
            _rec("4#A", delay=1, op_full=" Fremd AG ", line=None),  # hidden
        ],
        observed_at=_at(15, 0),
    )
    store.blacklist_add_rule(BlacklistRule("Fremd AG", "", ""))
    rows = store.data_quality(KEY, [DAY])
    assert rows == [
        {"service_day": DAY, "trips": 4, "no_line": 1, "no_operator": 1, "no_fid": 1,
         "vdv_without_source": 1, "no_stops": 1}
    ]  # fmt: skip
    assert store.data_quality(KEY, [DAY], hide_blacklisted=False)[0]["trips"] == 5
    assert store.data_quality(KEY, []) == []


def test_fetch_stats_and_errors_per_local_day(store: Store) -> None:
    store.record_fetch(KEY, observed_at=_at(15, 0), ok=True, row_limit=9000, row_count=10)
    store.record_fetch(KEY, observed_at=_at(15, 5), ok=True, row_limit=9000, row_count=9000, limit_hit=True)
    store.record_fetch(KEY, observed_at=_at(15, 10), ok=False, error="ev_report HTTP 503")
    store.record_fetch(KEY, observed_at=_at(15, 15), ok=False, error="ev_report HTTP 503")
    store.record_fetch(KEY, observed_at=_at(15, 20), ok=False, error="unexpected 'x' %_")
    # 23:30 UTC on 9.12. is already 10.12. in Berlin
    store.record_fetch(KEY, observed_at=_at(23, 30), ok=False, error="spät")
    store.record_fetch(OTHER, observed_at=_at(15, 0), ok=False, error="andere Quelle")
    stats = store.fetch_stats(KEY, [DAY, date(2026, 12, 10)])
    assert stats == {
        DAY: {"ok": 2, "failed": 3, "limit_hits": 1},
        date(2026, 12, 10): {"ok": 0, "failed": 1, "limit_hits": 0},
    }
    errors = store.fetch_errors(KEY, [DAY])
    assert [(e["error"], e["n"]) for e in errors] == [("ev_report HTTP 503", 2), ("unexpected 'x' %_", 1)]
    assert errors[0]["last"] == _at(15, 15)


def test_profiles_by_service_day(store: Store) -> None:
    store.upsert_trip_days(
        KEY, [_rec("1#A", delay=1), _rec("2#A", delay=1, day=date(2026, 12, 8))], observed_at=_at(15, 0)
    )
    profiles = store.trip_day_profiles(KEY, [DAY, date(2026, 12, 8)], by=("service_day",))
    assert sorted((p.service_day, p.count) for p in profiles) == [(date(2026, 12, 8), 1), (DAY, 1)]
    assert all(p.line is None for p in profiles)


def test_cli_export_week_writes_the_file_atomically(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from better_ride.cli import main
    from better_ride.config import ENV_FILE_VAR
    from better_ride.sources.registry import EV_REPORT_KEY

    monkeypatch.delenv(ENV_FILE_VAR, raising=False)
    monkeypatch.setenv("DATABASE_URL", DB_URL or "")
    store.upsert_trip_days(EV_REPORT_KEY, [_rec(f"{i}#C", delay=1) for i in range(3)], observed_at=_at(15, 0))
    other = SourceKey("hrt1", "hrt2", "hapi")
    store.upsert_trip_days(other, [_rec("anders#C", delay=1)], observed_at=_at(15, 0))  # not in it
    target = tmp_path / "woche.csv"
    assert main(["export-week", "--woche", "2026-W50", "--datei", str(target)]) == 0
    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4 and lines[0].startswith('"name";"opdate"')
    assert all('"09.12.26"' in line for line in lines[1:])
    assert [p.name for p in tmp_path.iterdir()] == ["woche.csv"]  # no temporary file left
    assert main(["export-week", "--woche", "2026-W99", "--datei", str(tmp_path / "x.csv")]) == 1
    assert not (tmp_path / "x.csv").exists()
