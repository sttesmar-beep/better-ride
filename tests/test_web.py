"""Web app: health, auth gate, dashboard, JSON API -- with an in-memory store."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime

from fastapi.testclient import TestClient

from better_ride.config import Settings
from better_ride.kpi import Metric
from better_ride.model import SourceKey
from better_ride.security import hash_password
from better_ride.web import create_app


class FakeStore:
    """Implements only what the web app calls."""

    def __init__(self) -> None:
        self._key = SourceKey("hrt1", "hrt2", "hapi")
        self._latest = {str(Metric.VISIBLE_TRIPS): 3133, str(Metric.WITHOUT_PREDICTION): 452}

    def known_sources(self) -> list[SourceKey]:
        return [self._key]

    def latest_kpis(self, key: SourceKey) -> dict[str, int]:
        return dict(self._latest) if key == self._key else {}

    def history(self, key: SourceKey, metric: Metric, *, since: datetime) -> list[tuple[datetime, int]]:
        return [(datetime(2026, 12, 9, 14, 30, tzinfo=UTC), 3133)]

    def latest_kpi_bucket(self, key: SourceKey) -> datetime | None:
        return datetime(2026, 12, 9, 14, 30, tzinfo=UTC) if key == self._key else None

    def latest_runs_since(self, since: datetime) -> dict[SourceKey, dict[str, object]]:
        return {
            self._key: {
                "observed_at": datetime(2026, 12, 9, 14, 41, tzinfo=UTC),
                "ok": False,
                "error": "HTTP <503>",
            }
        }

    def service_days(self, key: SourceKey) -> list[tuple[date, int]]:
        return []


def _settings(**over: object) -> Settings:
    base: dict[str, object] = {
        "database_url": "postgresql://x/y",
        "hapi_base_url": "https://www.rmv.de/hapi",
        "hapi_access_id": None,
        "hapi_stop_ext_ids": (),
        "ev_report_url": None,
        "trip_day_retention_days": 91,
        "app_password_hash": None,
        "session_secret": "test-secret",
        "login_max_attempts": 3,
        "login_lockout_seconds": 60,
        "log_level": "WARNING",
    }
    base.update(over)
    return Settings(**base)  # type: ignore[arg-type]


def test_healthz_ok() -> None:
    client = TestClient(create_app(_settings(), FakeStore()))  # type: ignore[arg-type]
    assert client.get("/healthz").json() == {"status": "ok"}


def test_dashboard_open_when_no_password_set() -> None:
    client = TestClient(create_app(_settings(), FakeStore()))  # type: ignore[arg-type]
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Sichtbare Fahrten" in resp.text
    assert "3133" in resp.text


def test_dashboard_redirects_to_login_when_not_logged_in() -> None:
    # A browser must land on the login page, not on a JSON error (found 2026-12-09).
    settings = _settings(app_password_hash=hash_password("geheim", n=2**8))
    client = TestClient(create_app(settings, FakeStore()), follow_redirects=False)  # type: ignore[arg-type]
    resp = client.get("/")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login"


def test_api_and_export_still_answer_401_when_not_logged_in() -> None:
    settings = _settings(app_password_hash=hash_password("geheim", n=2**8))
    client = TestClient(create_app(settings, FakeStore()), follow_redirects=False)  # type: ignore[arg-type]
    params = {"context": "hrt1", "system_id": "hrt2", "source": "hapi"}
    assert client.get("/api/kpis", params=params).status_code == 401
    assert client.get("/export/history.csv", params={**params, "metric": "visible_trips"}).status_code == 401


def test_tampered_session_cookie_redirects_to_login() -> None:
    settings = _settings(app_password_hash=hash_password("geheim", n=2**8))
    client = TestClient(create_app(settings, FakeStore()), follow_redirects=False)  # type: ignore[arg-type]
    client.cookies.set("br_session", "gefaelscht")
    resp = client.get("/")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login"


def test_login_flow_and_lockout() -> None:
    settings = _settings(app_password_hash=hash_password("geheim", n=2**8), login_max_attempts=2)
    client = TestClient(create_app(settings, FakeStore()), follow_redirects=False)  # type: ignore[arg-type]
    assert client.post("/login", data={"password": "falsch"}).status_code == 401
    assert client.post("/login", data={"password": "falsch"}).status_code == 401
    # locked now
    assert client.post("/login", data={"password": "geheim"}).status_code == 429


def test_login_success_grants_access() -> None:
    settings = _settings(app_password_hash=hash_password("geheim", n=2**8))
    client = TestClient(create_app(settings, FakeStore()))  # type: ignore[arg-type]
    resp = client.post("/login", data={"password": "geheim"})
    assert resp.status_code == 200  # redirected to dashboard
    assert "Live-Übersicht" in resp.text


def test_api_kpis_returns_stored_values() -> None:
    client = TestClient(create_app(_settings(), FakeStore()))  # type: ignore[arg-type]
    resp = client.get("/api/kpis", params={"context": "hrt1", "system_id": "hrt2", "source": "hapi"})
    assert resp.json()["kpis"]["visible_trips"] == 3133


# --- stage 4.1: Auswertung page ---

from better_ride.blacklist import NO_OPERATOR, BlacklistRule, matches  # noqa: E402
from better_ride.itcs_sources import SourceEntry, is_excluded, source_ids  # noqa: E402
from better_ride.kpi import TripDayProfile  # noqa: E402
from better_ride.sources.registry import EV_REPORT_KEY  # noqa: E402


class EvalStore(FakeStore):
    """FakeStore plus the day memory calls of the Auswertung page."""

    def __init__(self, days: list[tuple[date, int]] | None = None) -> None:
        super().__init__()
        self.days = days if days is not None else [(date(2026, 12, 9), 9), (date(2026, 12, 8), 21)]
        self.asked: list[list[date]] = []
        self.grouped: list[tuple[str, ...]] = []
        self.searched: list[str] = []
        self.rules: list[BlacklistRule] = []
        self.sources: list[SourceEntry] = []
        self.quality_hide: bool | None = None

    def add_rule(self, operator: str, line: str = "", comment: str = "") -> None:
        self.rules.append(BlacklistRule(operator, line, comment))

    def excluded(self) -> set[str]:
        return {e.source_id for e in self.sources if e.excluded}

    def is_hidden(self, operator: str | None, line: str | None, quelle: str | None) -> bool:
        """Reference: a rule matches or an excluded source takes part."""
        return bool(self.hidden_by(operator, line)) or is_excluded(self.excluded(), quelle)

    def hidden_by(self, operator: str | None, line: str | None) -> list[int]:
        """Indexes of the rules that hide this journey (reference: better_ride.blacklist)."""
        op = (operator or "").strip() or NO_OPERATOR
        return [i for i, r in enumerate(self.rules) if matches(r, op, (line or "").strip())]

    def _all_profiles(self) -> list[TripDayProfile]:
        def p(
            op: str | None,
            n: int,
            *,
            vdv: bool = True,
            pred: bool = True,
            extra: bool = False,
            zero: bool = False,
            line: str = "1",
            quelle: str = "ITCS-A",
        ) -> TripDayProfile:
            return TripDayProfile(
                op, extra, vdv, pred, pred, zero, 2, n, line=line, quelle=quelle if vdv else None
            )

        return [
            p("Gute Bus GmbH", 9),
            p("Gute Bus GmbH", 1, pred=False, line="2"),
            p('Schlecht & "Co"', 1, zero=True, quelle="RBL <B>"),
            p('Schlecht & "Co"', 3, pred=False, line="X_1", quelle="RBL <B>"),
            p(None, 2, vdv=False, pred=False, extra=True),
        ]

    def service_days(self, key: SourceKey) -> list[tuple[date, int]]:
        return list(self.days) if key == EV_REPORT_KEY else []

    def trip_day_profiles(
        self,
        key: SourceKey,
        days: list[date],
        *,
        by: tuple[str, ...] = (),
        hide_blacklisted: bool = True,
    ) -> list[TripDayProfile]:
        self.asked.append(list(days))
        self.grouped.append(tuple(by))
        if "service_day" in by:  # Verlauf: 12-08 has everything, 12-09 only the good operator
            per_day = []
            for d in days:
                base = self.trip_day_profiles(key, [d], hide_blacklisted=hide_blacklisted)
                self.asked.pop()
                self.grouped.pop()
                if d == date(2026, 12, 9):
                    base = [b for b in base if b.operator == "Gute Bus GmbH"]
                per_day += [replace(b, service_day=d) for b in base]
            return per_day
        kept = [
            p
            for p in self._all_profiles()
            if not (hide_blacklisted and self.is_hidden(p.operator, p.line, p.quelle))
        ]
        return [
            replace(
                p,
                line=p.line if "line" in by else None,
                quelle=p.quelle if "quelle" in by else None,
            )
            for p in kept
        ]

    def blacklisted_count(self, key: SourceKey, days: list[date]) -> int:
        if not days:
            return 0
        return sum(p.count for p in self._all_profiles() if self.is_hidden(p.operator, p.line, p.quelle))

    def source_exclusion_hits(self, key: SourceKey, days: list[date]) -> dict[str, int]:
        hits: dict[str, int] = {}
        for p in self._all_profiles() if days else []:
            for source in source_ids(p.quelle):
                if source in self.excluded():
                    hits[source] = hits.get(source, 0) + p.count
        return hits

    def blacklist_hits(self, key: SourceKey, days: list[date]) -> dict[int, int]:
        hits: dict[int, int] = {}
        for p in self._all_profiles() if days else []:
            for i in self.hidden_by(p.operator, p.line):
                hits[i + 1] = hits.get(i + 1, 0) + p.count
        return hits

    def search_trip_days(
        self,
        key: SourceKey,
        days: list[date],
        text: str,
        *,
        limit: int = 50_000,
        extra_only: bool = False,
        hide_blacklisted: bool = True,
    ) -> list[dict[str, object]]:
        self.searched.append(text)
        if extra_only:
            return [r for r in self.trip_days_with_shared_schedule(key, days) if r["is_extra"]]

        def row(i: int, op: str, *, delay: int | None, vdv: bool = True) -> dict[str, object]:
            return {
                "service_day": days[0], "journey_key": f"{i}#S", "fid": f"{i}#S", "line": "X_1",
                "op_full": op, "quelle": "RBL <B>", "first_stop_name": "Start", "first_departure": "07:00",
                "last_stop_name": "Ziel", "last_arrival": "08:00", "is_extra": False, "has_vdv": vdv,
                "min_delay": delay, "max_delay": delay, "sightings": 3,
            }  # fmt: skip

        rows = [row(1, "Gute Bus GmbH", delay=2), row(2, 'Schlecht & "Co"', delay=None)]
        rows += [row(i, "Viel AG", delay=1) for i in range(10, 620)]
        return [r for r in rows if not (hide_blacklisted and self._row_hidden(r))]

    def _row_hidden(self, row: dict[str, object]) -> bool:
        return self.is_hidden(str(row["op_full"] or ""), str(row["line"] or ""), str(row["quelle"] or ""))

    def shared_rows(self, days: list[date]) -> list[dict[str, object]]:
        def row(key: str, op: str, *, extra: bool, dep: str, delay: int | None) -> dict[str, object]:
            return {
                "service_day": days[0], "journey_key": key, "fid": key, "line": "Bus <7>", "op_full": op,
                "quelle": "Q", "first_stop_no": "1", "first_stop_name": "Start", "first_departure": dep,
                "last_stop_no": "2", "last_stop_name": "Ziel", "last_arrival": "09:00", "is_extra": extra,
                "has_vdv": delay is not None, "min_delay": delay, "max_delay": delay, "sightings": 2,
            }  # fmt: skip

        return [
            row("s1#A", "Gute Bus GmbH", extra=False, dep="08:00", delay=1),
            row("z1#B", "", extra=True, dep="08:00", delay=None),  # Soll + Zusatz
            row("s2#A", "Gute Bus GmbH", extra=False, dep="08:30", delay=0),
            row("s3#C", 'Schlecht & "Co"', extra=False, dep="08:30", delay=0),  # double delivery
        ]

    def trip_days_with_shared_schedule(
        self, key: SourceKey, days: list[date], *, hide_blacklisted: bool = True
    ) -> list[dict[str, object]]:
        rows = (
            [r for r in self.shared_rows(days) if not (hide_blacklisted and self._row_hidden(r))]
            if days
            else []
        )
        runs = [(r["line"], r["first_stop_no"], r["first_departure"], r["last_stop_no"]) for r in rows]
        return [r for r, run in zip(rows, runs, strict=True) if runs.count(run) > 1]

    def data_quality(
        self, key: SourceKey, days: list[date], *, hide_blacklisted: bool = True
    ) -> list[dict[str, object]]:
        self.quality_hide = hide_blacklisted
        return [
            {"service_day": d, "trips": 8, "no_line": 2, "no_operator": 0, "no_fid": 1,
             "vdv_without_source": 0, "no_stops": 0}
            for d in days
        ]  # fmt: skip

    def fetch_stats(self, key: SourceKey, days: list[date]) -> dict[date, dict[str, int]]:
        return {date(2026, 12, 8): {"ok": 280, "failed": 3, "limit_hits": 1}}

    def fetch_errors(self, key: SourceKey, days: list[date], *, limit: int = 10) -> list[dict[str, object]]:
        return [{"error": "ev_report HTTP <503>", "n": 3, "last": datetime(2026, 12, 8, 9, 5, tzinfo=UTC)}]

    def blacklist_rules(self) -> list[dict[str, object]]:
        created = datetime(2026, 12, 9, 10, tzinfo=UTC)
        return [
            {"id": i, "operator": r.operator, "line_pattern": r.line_pattern, "comment": r.comment,
             "created_at": created}
            for i, r in enumerate(self.rules, start=1)
        ]  # fmt: skip

    def blacklist_rule_count(self) -> int:
        return len(self.rules)

    def blacklist_add_rule(self, rule: BlacklistRule) -> None:
        same = [
            i
            for i, r in enumerate(self.rules)
            if (r.operator, r.line_pattern) == (rule.operator, rule.line_pattern)
        ]
        if same:
            self.rules[same[0]] = rule
        else:
            self.rules.append(rule)

    def blacklist_remove_rule(self, rule_id: int) -> bool:
        if 1 <= rule_id <= len(self.rules):
            del self.rules[rule_id - 1]
            return True
        return False

    def blacklist_replace(self, rules: list[BlacklistRule]) -> None:
        self.rules = list(rules)

    def itcs_sources(self) -> list[dict[str, object]]:
        return [
            {"source_id": e.source_id, "label": e.label, "rms_rbl": e.rms_rbl, "excluded": e.excluded,
             "created_at": datetime(2026, 12, 10, 9, tzinfo=UTC)}
            for e in self.sources
        ]  # fmt: skip

    def excluded_source_count(self) -> int:
        return len(self.excluded())

    def itcs_source_exclude(self, source_id: str, label: str) -> None:
        for i, e in enumerate(self.sources):
            if e.source_id == source_id:
                self.sources[i] = replace(e, excluded=True, label=label or e.label)
                return
        self.sources.append(SourceEntry(source_id, label, excluded=True))

    def itcs_source_include(self, source_id: str) -> bool:
        for i, e in enumerate(self.sources):
            if e.source_id == source_id and e.excluded:
                self.sources[i] = replace(e, excluded=False)
                return True
        return False

    def itcs_sources_replace(self, entries: list[SourceEntry]) -> None:
        self.sources = list(entries)

    def poll_coverage(
        self, key: SourceKey, days: list[date], *, interval_seconds: float
    ) -> dict[date, float]:
        return {date(2026, 12, 8): 0.983}


def _eval_client(store: EvalStore, today: date = date(2026, 12, 9)) -> TestClient:
    return TestClient(create_app(_settings(), store, today=lambda: today))  # type: ignore[arg-type]


def test_auswertung_defaults_to_newest_complete_day() -> None:
    store = EvalStore()
    resp = _eval_client(store, today=date(2026, 12, 9)).get("/auswertung")
    assert resp.status_code == 200
    assert store.asked == [[date(2026, 12, 8)]]  # today is incomplete, newest complete day
    assert "08.12.2026" in resp.text
    assert "98 %" in resp.text  # coverage


def test_auswertung_shows_totals_and_operators_worst_first() -> None:
    resp = _eval_client(EvalStore()).get("/auswertung", params={"tag": ["2026-12-08", "2026-12-09"]})
    text = resp.text
    assert "16" in text  # trips total
    assert "62,5 %" in text  # complete predictions 10 / 16
    assert "Schlecht &amp; &#34;Co&#34;" in text  # escaped
    assert text.index("Schlecht &amp;") < text.index("Gute Bus GmbH")  # worst first
    assert "(Ohne Betreiber / Fernverkehr)" in text
    assert "n. b." in text  # operator without any VDV: prediction share not rateable


def test_auswertung_only_known_days_are_used() -> None:
    store = EvalStore()
    resp = _eval_client(store).get("/auswertung", params={"tag": ["2026-12-01", "kaputt", "2026-12-09"]})
    assert resp.status_code == 200
    assert store.asked == [[date(2026, 12, 9)]]


def test_auswertung_without_data() -> None:
    store = EvalStore(days=[])
    resp = _eval_client(store).get("/auswertung")
    assert resp.status_code == 200
    assert "Noch kein Tagesgedächtnis" in resp.text
    assert store.asked == []


def test_auswertung_requires_login() -> None:
    settings = _settings(app_password_hash=hash_password("geheim", n=2**8))
    client = TestClient(create_app(settings, EvalStore()), follow_redirects=False)  # type: ignore[arg-type]
    resp = client.get("/auswertung")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/login"


def test_nav_links_to_auswertung() -> None:
    assert 'href="/auswertung"' in _eval_client(EvalStore()).get("/").text


def test_auswertung_only_day_is_today() -> None:
    store = EvalStore(days=[(date(2026, 12, 9), 9)])
    _eval_client(store, today=date(2026, 12, 9)).get("/auswertung")
    assert store.asked == [[date(2026, 12, 9)]]  # nothing complete yet: show today


def _view(store: EvalStore, view: str, **params: object) -> str:
    resp = _eval_client(store).get("/auswertung", params={"ansicht": view, "tag": ["2026-12-08"], **params})
    assert resp.status_code == 200
    return resp.text


def test_tabs_keep_the_day_selection() -> None:
    text = _view(EvalStore(), "betreiber")
    for v in ("linien", "quellen", "fahrten", "null"):
        assert f'href="/auswertung?ansicht={v}&amp;tag=2026-12-08"' in text


def test_unknown_view_falls_back_to_operators() -> None:
    store = EvalStore()
    text = _view(store, "kaputt")
    assert "Übersicht nach Betreiber" in text


def test_lines_view_min_trips_and_operator_filter() -> None:
    store = EvalStore()
    text = _view(store, "linien", min="2")
    assert ("line",) in store.grouped
    assert "3 von 5 Linien" in text  # two lines have only 1 trip
    text = _view(store, "linien", min="0", betreiber='Schlecht & "Co"')
    assert "2 von 2 Linien" in text
    assert "Gute Bus GmbH</td>" not in text
    assert "0 von 5 Linien" in _view(store, "linien", min="kaputt")  # bad input: default 10


def test_sources_view_only_vdv_and_escaped() -> None:
    store = EvalStore()
    text = _view(store, "quellen")
    assert ("quelle",) in store.grouped
    assert "RBL &lt;B&gt;" in text
    assert "(ohne Quelle)" not in text  # journeys without VDV have no source and are left out


def test_always_zero_view_ranks_with_min_basis() -> None:
    text = _view(EvalStore(), "null", min="1")
    assert text.index("RBL &lt;B&gt;") < text.index("ITCS-A")  # 1 of 1 before 0 of 9
    assert "100,0 %" in text
    assert "Keine Gruppe mit Basis ≥ 50" in _view(EvalStore(), "null", min="50")


def test_trips_view_search_category_and_row_limit() -> None:
    store = EvalStore()
    text = _view(store, "fahrten", q="  x_1 ")
    assert store.searched == ["  x_1 "]
    assert "612 Treffer, die ersten 500 angezeigt" in text
    text = _view(store, "fahrten", kat="without_vdv")
    assert "0 Treffer" in text
    text = _view(store, "fahrten", kat="vdv_without_prediction")
    assert "1 Treffer" in text and "Schlecht &amp; &#34;Co&#34;" in text and "VDV ohne Prognose" in text
    assert "612 Treffer" in _view(store, "fahrten", kat="kaputt")  # unknown category: all


def _post(
    client: TestClient, url: str, data: dict[str, str], origin: str | None = "http://testserver"
) -> int:
    headers = {"origin": origin} if origin else {}
    return client.post(url, data=data, headers=headers, follow_redirects=False).status_code


def test_blacklist_hides_operator_everywhere() -> None:
    store = EvalStore()
    client = _eval_client(store)
    data = {"operator": ' Schlecht & "Co" ', "line": "", "comment": "außerhalb"}
    assert _post(client, "/auswertung/blacklist", data) == 303
    assert store.rules == [BlacklistRule('Schlecht & "Co"', "", "außerhalb")]  # trimmed
    for view in ("betreiber", "linien", "quellen", "null"):
        text = _view(store, view, min="0")
        assert "Schlecht &amp;" not in text.split("Gesamt", 1)[1], view
    text = _view(store, "betreiber")
    assert "4 Fahrten sind durch die" in text and "(1 Regel)" in text
    assert ">12<" in text  # total without the hidden 4
    assert "1 Treffer" not in _view(store, "fahrten", kat="vdv_without_prediction")
    page = client.get("/auswertung/blacklist", params={"tag": ["2026-12-08"]}).text
    assert "außerhalb" in page and '<td class="r">4</td>' in page
    assert "4 Fahrten ausgeblendet" in page
    assert _post(client, "/auswertung/blacklist/entfernen", {"rule_id": "1"}) == 303
    assert store.rules == []


def test_blacklist_line_and_pattern_rules() -> None:
    store = EvalStore()
    client = _eval_client(store)
    assert _post(client, "/auswertung/blacklist", {"operator": "", "line": "x_*", "comment": "Muster"}) == 303
    assert _post(client, "/auswertung/blacklist", {"operator": "Gute Bus GmbH", "line": "2"}) == 303
    text = _view(store, "linien", min="0")
    assert "X_1" not in text  # pattern, any case, any operator
    assert ">12<" in _view(store, "betreiber")  # 16 - 3 (X_1) - 1 (Gute, line 2)
    page = client.get("/auswertung/blacklist", params={"tag": ["2026-12-08"]}).text
    assert "<code>x_*</code>" in page and '<td class="r">3</td>' in page and '<td class="r">1</td>' in page
    assert "4 Fahrten ausgeblendet" in page
    assert (
        _post(client, "/auswertung/blacklist", {"operator": "Gute Bus GmbH", "line": "2", "comment": "neu"})
        == 303
    )
    assert [r.comment for r in store.rules] == ["Muster", "neu"]  # same rule: comment only


def test_blacklist_rule_without_operator_means_no_operator() -> None:
    store = EvalStore()
    store.add_rule(NO_OPERATOR)
    assert ">14<" in _view(store, "betreiber")  # 16 minus 2 without operator
    page = _eval_client(store).get("/auswertung/blacklist").text
    assert f'<option value="{NO_OPERATOR}">' in page  # offered as a choice


def test_blacklist_rejects_foreign_or_missing_origin() -> None:
    store = EvalStore()
    client = _eval_client(store)
    assert _post(client, "/auswertung/blacklist", {"operator": "X"}, origin="https://evil.example") == 403
    assert _post(client, "/auswertung/blacklist", {"operator": "X"}, origin=None) == 403
    assert _post(client, "/auswertung/blacklist", {"operator": "X"}, origin="null") == 403
    store.add_rule("X")
    assert (
        _post(client, "/auswertung/blacklist/entfernen", {"rule_id": "1"}, origin="https://evil.example")
        == 403
    )
    files = {"datei": ("b.csv", CSV_HEADER + "Y;;\n")}
    assert client.post("/auswertung/blacklist/import", files=files, follow_redirects=False).status_code == 403
    assert (
        client.post(
            "/auswertung/blacklist/import/uebernehmen",
            data={"csv_text": CSV_HEADER + "Y;;\n"},
            headers={"origin": "https://evil.example"},
            follow_redirects=False,
        ).status_code
        == 403
    )
    assert store.rules == [BlacklistRule("X", "")]
    headers = {"referer": "http://testserver/auswertung/blacklist"}
    assert (
        client.post(
            "/auswertung/blacklist", data={"operator": "Y"}, headers=headers, follow_redirects=False
        ).status_code
        == 303
    )


def test_blacklist_rejects_empty_or_too_long_rule() -> None:
    store = EvalStore()
    client = _eval_client(store)
    assert _post(client, "/auswertung/blacklist", {"operator": "   ", "line": " "}) == 400
    assert _post(client, "/auswertung/blacklist", {"operator": "x" * 301}) == 400
    assert _post(client, "/auswertung/blacklist", {"line": "x" * 301}) == 400
    assert _post(client, "/auswertung/blacklist", {"operator": "x", "comment": "c" * 1001}) == 400
    assert _post(client, "/auswertung/blacklist/entfernen", {"rule_id": "kaputt"}) == 422
    assert store.rules == []


def test_blacklist_requires_login() -> None:
    settings = _settings(app_password_hash=hash_password("geheim", n=2**8))
    store = EvalStore()
    client = TestClient(create_app(settings, store), follow_redirects=False)  # type: ignore[arg-type]
    assert client.get("/auswertung/blacklist").status_code == 303
    assert client.get("/auswertung/blacklist.csv").status_code == 401
    assert _post(client, "/auswertung/blacklist", {"operator": "X"}) == 303  # to login, nothing stored
    files = {"datei": ("b.csv", CSV_HEADER + "Y;;\n")}
    headers = {"origin": "http://testserver"}
    assert client.post("/auswertung/blacklist/import", files=files, headers=headers).status_code == 303
    assert (
        _post(client, "/auswertung/blacklist/import/uebernehmen", {"csv_text": CSV_HEADER + "Y;;\n"}) == 303
    )
    assert store.rules == []


def test_operator_rows_link_to_prefilled_blacklist() -> None:
    store = EvalStore()
    text = _view(store, "betreiber")
    assert "/auswertung/blacklist?betreiber=Schlecht%20%26%20%22Co%22&amp;tag=2026-12-08" in text
    page = _eval_client(store).get("/auswertung/blacklist", params={"betreiber": 'Schlecht & "Co"'}).text
    assert 'value="Schlecht &amp; &#34;Co&#34;"' in page


# --- blacklist import / export (format of rbl-auswertung) ---

CSV_HEADER = "Betreiber (leer = alle);Linie / Muster (z. B. Bus E*);Grund / Bemerkung\n"


def _upload(client: TestClient, data: bytes | str) -> tuple[int, str]:
    resp = client.post(
        "/auswertung/blacklist/import",
        files={"datei": ("liste.csv", data)},
        headers={"origin": "http://testserver"},
    )
    return resp.status_code, resp.text


def test_import_preview_stores_nothing_then_confirm_replaces_list() -> None:
    store = EvalStore()
    store.add_rule("Alt AG", "", "bleibt nicht")
    client = _eval_client(store)
    csv_text = CSV_HEADER + 'Schlecht & "Co";;außerhalb\n;Bus E*;Muster\n"Zarth; <GmbH>";RE 9;"mit ; drin"\n'
    status, page = _upload(client, csv_text.encode("cp1252"))
    assert status == 200
    assert "3 Regeln erkannt" in page and "Aktuell gespeichert: 1 Regeln" in page
    assert "Zarth; &lt;GmbH&gt;" in page  # escaped
    assert "Muster" in page and "ganzer Betreiber" in page and "Betreiber + Linie" in page
    assert store.rules == [BlacklistRule("Alt AG", "", "bleibt nicht")]  # preview stores nothing
    hidden = page.split('name="csv_text" hidden>', 1)[1].split("</textarea>", 1)[0]
    confirm = hidden.replace("&#34;", '"').replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    assert _post(client, "/auswertung/blacklist/import/uebernehmen", {"csv_text": confirm}) == 303
    assert store.rules == [
        BlacklistRule('Schlecht & "Co"', "", "außerhalb"),
        BlacklistRule("", "Bus E*", "Muster"),
        BlacklistRule("Zarth; <GmbH>", "RE 9", "mit ; drin"),
    ]


def test_import_preview_lists_bad_rows_and_refuses_bad_files() -> None:
    store = EvalStore()
    client = _eval_client(store)
    status, page = _upload(client, CSV_HEADER + "A;1;x\n;;leer\nA;1;doppelt\n" + "B;" + "y" * 301 + ";\n")
    assert status == 200
    assert "1 Regeln erkannt" in page and "1 doppelte Zeilen" in page and "1 leere Zeilen" in page
    assert "1 Zeilen ungültig" in page and "Zeile 5" in page
    status, page = _upload(client, "Name;Linie\nA;1\n")
    assert status == 400 and "übernehmen" not in page.split("<h1>", 1)[1].split("Abbrechen", 1)[1]
    status, page = _upload(client, b"")
    assert status == 400
    status, page = _upload(client, b"x" * (2 * 1024 * 1024 + 1))
    assert status == 400 and "Datei zu groß" in page
    assert store.rules == []


def test_import_confirm_rejects_invalid_or_empty_list() -> None:
    store = EvalStore()
    store.add_rule("Bleibt AG")
    client = _eval_client(store)
    assert _post(client, "/auswertung/blacklist/import/uebernehmen", {"csv_text": CSV_HEADER}) == 400
    assert _post(client, "/auswertung/blacklist/import/uebernehmen", {"csv_text": "kaputt"}) == 400
    assert (
        _post(
            client,
            "/auswertung/blacklist/import/uebernehmen",
            {"csv_text": CSV_HEADER + ";;x\nA;" + "y" * 301 + ";\n"},
        )
        == 400
    )
    assert store.rules == [BlacklistRule("Bleibt AG", "")]


def test_import_of_many_rules_round_trips_through_the_form() -> None:
    store = EvalStore()
    client = _eval_client(store)
    rows = "".join(
        f'Betreiber {i} "ä";Linie {i % 7}*;Grund; {i}\n'.replace("Grund; ", '"Grund; ').replace(
            f" {i}\n", f' {i}"\n'
        )
        for i in range(5000)
    )
    status, page = _upload(client, CSV_HEADER + rows)
    assert status == 200 and "5000 Regeln erkannt" in page
    hidden = page.split('name="csv_text" hidden>', 1)[1].split("</textarea>", 1)[0]
    confirm = hidden.replace("&#34;", '"').replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    assert _post(client, "/auswertung/blacklist/import/uebernehmen", {"csv_text": confirm}) == 303
    assert len(store.rules) == 5000
    assert store.rules[4999] == BlacklistRule('Betreiber 4999 "ä"', "Linie 1*", "Grund; 4999")


def test_export_is_rbl_format_and_reimports_unchanged() -> None:
    store = EvalStore()
    store.add_rule('Zarth; "GmbH"', "RE 9", "Grund\nmit Umbruch")
    store.add_rule("", "Bus E*", "")
    store.add_rule(NO_OPERATOR, "", "Fernverkehr")
    client = _eval_client(store)
    resp = client.get("/auswertung/blacklist.csv")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in resp.headers["content-disposition"]
    assert resp.content.startswith(CSV_HEADER.encode())  # UTF-8 without BOM, like rbl-auswertung
    before = list(store.rules)
    status, _ = _upload(client, resp.content)
    assert status == 200
    from better_ride.blacklist import parse_csv

    assert parse_csv(resp.content).rules == before


def test_sources_view_min_trips_for_source_operator_table() -> None:
    store = EvalStore()
    # source x operator with VDV: ITCS-A x Gute (10), RBL <B> x Schlecht (4)
    text = _view(store, "quellen")
    assert "1 von 2 Kombinationen" in text  # default minimum 10
    assert "2 von 2 Kombinationen" in _view(store, "quellen", min="4")
    assert "0 von 2 Kombinationen" in _view(store, "quellen", min="11")
    assert "1 von 2 Kombinationen" in _view(store, "quellen", min="kaputt")  # default
    assert 'RBL &lt;B&gt;</td><td class="r">4<' in text.replace("\n", "")  # per-source table unfiltered


def test_overview_says_snapshot_with_times_and_last_poll() -> None:
    app = create_app(_settings(), FakeStore(), today=lambda: date(2026, 12, 9))  # type: ignore[arg-type]
    text = TestClient(app).get("/").text
    assert "Letzter Abruf (Momentaufnahme)" in text
    assert "Zahlen von 15:30" in text  # 14:30 UTC in Berlin
    assert "letzter Abruf 15:41" in text
    assert '<span class="error">fehlgeschlagen: HTTP &lt;503&gt;</span>' in text  # escaped
    assert "Heute bisher" not in text  # this source has no day memory
    app = create_app(_settings(), FakeStore(), today=lambda: date(2026, 12, 10))  # type: ignore[arg-type]
    assert "Zahlen von 09.12. 15:30" in TestClient(app).get("/").text  # other day: with date


def test_overview_shows_today_so_far_from_day_memory() -> None:
    store = EvalStore()
    store.add_rule('Schlecht & "Co"')
    text = _eval_client(store, today=date(2026, 12, 9)).get("/").text
    assert store.asked == [[date(2026, 12, 9)]]  # today, not the newest complete day
    assert "Heute bisher" in text and "Mi 09.12.2026" in text
    assert ">12<" in text  # 16 trips minus 4 hidden
    assert "75,0 %" in text  # 9 of 12 complete
    assert "4 Fahrten ausgeblendet" in text
    assert 'href="/auswertung?tag=2026-12-09"' in text


def test_overview_today_without_trips_yet() -> None:
    store = EvalStore(days=[(date(2026, 12, 8), 21)])
    text = _eval_client(store, today=date(2026, 12, 9)).get("/").text
    assert "Heute bisher" in text
    assert "Noch keine Fahrten für heute" in text
    assert store.asked == []


def test_tabs_of_stage_4_3_exist() -> None:
    text = _view(EvalStore(), "betreiber")
    for v, label in (
        ("zusatz", "Zusatz &amp; doppelt"),
        ("qualitaet", "Datenqualität"),
        ("verlauf", "Verlauf"),
    ):
        assert f'href="/auswertung?ansicht={v}&amp;tag=2026-12-08"' in text
        assert label in text


def test_extra_and_duplicates_view() -> None:
    text = _view(EvalStore(), "zusatz")
    assert "Bus &lt;7&gt;" in text
    assert "1 Soll + Zusatz" in text and "1 Doppellieferung" in text
    assert text.index("z1#B") < text.index("s3#C")  # groups sorted by departure
    assert "1 Zusatzfahrt" in text


def test_extra_and_duplicates_view_respects_blacklist() -> None:
    store = EvalStore()
    store.add_rule('Schlecht & "Co"')
    text = _view(store, "zusatz")
    assert "s3#C" not in text
    assert "0 Doppellieferungen" in text  # s2#A alone is no group any more


def test_data_quality_view() -> None:
    store = EvalStore()
    text = _view(store, "qualitaet")
    assert store.quality_hide is True
    assert "25,0 %" in text  # 2 of 8 without line
    assert "280" in text and "Zeilenlimit" in text
    assert "ev_report HTTP &lt;503&gt;" in text  # escaped


def test_history_view_newest_day_first_with_operator_filter() -> None:
    store = EvalStore()
    text = _view(store, "verlauf")
    assert ("service_day",) in store.grouped
    assert store.asked[-1] == [date(2026, 12, 9), date(2026, 12, 8)]  # all days, not just the selection
    assert text.index("Mi 09.12.2026</td>") < text.index("Di 08.12.2026</td>")
    assert "90,0 %" in text  # 12-09: 9 of 10 complete
    text = _view(store, "verlauf", betreiber='Schlecht & "Co"')
    assert "25,0 %" in text  # 12-08: 1 of 4
    assert "Mi 09.12.2026</td>" not in text  # operator absent that day


# --- ITCS/RBL source list (format of rbl-auswertung) ---

SOURCE_HEADER = "Quellen_ID;Bezeichnung;rms-RBL;Ausschließen\n"


def _upload_sources(client: TestClient, data: bytes | str) -> tuple[int, str]:
    resp = client.post(
        "/auswertung/blacklist/quellen/import",
        files={"datei": ("quellen.csv", data)},
        headers={"origin": "http://testserver"},
    )
    return resp.status_code, resp.text


def _hidden_csv(page: str) -> str:
    raw = page.split('name="csv_text" hidden>', 1)[1].split("</textarea>", 1)[0]
    return (
        raw.replace("&#34;", '"')
        .replace("&#39;", "'")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&amp;", "&")
    )


def test_excluded_source_hides_its_journeys_everywhere() -> None:
    store = EvalStore()
    client = _eval_client(store)
    assert (
        _post(client, "/auswertung/blacklist/quelle", {"source_id": " RBL <B> ", "label": "Test-RBL"}) == 303
    )
    assert store.sources == [SourceEntry("RBL <B>", "Test-RBL", excluded=True)]
    text = _view(store, "betreiber")
    assert ">12<" in text  # 16 minus the 4 journeys of RBL <B>
    assert "4 Fahrten sind durch die" in text and "(0 Regeln, 1 ausgeschlossene Quelle)" in text
    assert "Blacklist (1)" in text
    assert "RBL &lt;B&gt;" not in _view(store, "quellen")
    assert "1 Treffer" not in _view(store, "fahrten", kat="vdv_without_prediction")
    page = client.get("/auswertung/blacklist", params={"tag": ["2026-12-08"]}).text
    assert "<code>RBL &lt;B&gt;</code>" in page and "Test-RBL" in page and '<td class="r">4</td>' in page
    assert '<option value="ITCS-A">10 Fahrten</option>' in page  # choices from the selected days
    assert _post(client, "/auswertung/blacklist/quelle/entfernen", {"source_id": "RBL <B>"}) == 303
    assert store.sources == [SourceEntry("RBL <B>", "Test-RBL", excluded=False)]  # name stays
    assert ">16<" in _view(store, "betreiber")


def test_rules_and_sources_together_count_each_journey_once() -> None:
    store = EvalStore()
    store.add_rule('Schlecht & "Co"')  # the same 4 journeys as RBL <B>
    store.sources = [SourceEntry("RBL <B>", excluded=True)]
    text = _view(store, "betreiber")
    assert ">12<" in text and "4 Fahrten sind durch die" in text
    page = _eval_client(store).get("/auswertung/blacklist", params={"tag": ["2026-12-08"]}).text
    assert "4 Fahrten ausgeblendet (Regeln und Quellen zusammen" in page


def test_source_exclude_rejects_bad_input_foreign_origin_and_needs_login() -> None:
    store = EvalStore()
    client = _eval_client(store)
    for data in (
        {"source_id": " "},
        {"source_id": "70;95"},
        {"source_id": "x" * 101},
        {"source_id": "1", "label": "y" * 301},
    ):
        assert _post(client, "/auswertung/blacklist/quelle", data) == 400, data
    assert (
        _post(client, "/auswertung/blacklist/quelle", {"source_id": "95"}, origin="https://evil.example")
        == 403
    )
    store.sources = [SourceEntry("95", excluded=True)]
    assert _post(client, "/auswertung/blacklist/quelle/entfernen", {"source_id": "95"}, origin=None) == 403
    files = {"datei": ("q.csv", SOURCE_HEADER + "1;A;Nein;Ja\n")}
    assert (
        client.post("/auswertung/blacklist/quellen/import", files=files, follow_redirects=False).status_code
        == 403
    )
    form = {"csv_text": SOURCE_HEADER + "1;A;Nein;Ja\n"}
    assert (
        _post(client, "/auswertung/blacklist/quellen/import/uebernehmen", form, origin="https://evil.example")
        == 403
    )
    assert store.sources == [SourceEntry("95", excluded=True)]
    settings = _settings(app_password_hash=hash_password("geheim", n=2**8))
    locked = TestClient(create_app(settings, store), follow_redirects=False)  # type: ignore[arg-type]
    assert locked.get("/auswertung/blacklist/quellen.csv").status_code == 401
    assert _post(locked, "/auswertung/blacklist/quelle", {"source_id": "2"}) == 303  # to login
    assert _post(locked, "/auswertung/blacklist/quellen/import/uebernehmen", form) == 303
    assert store.sources == [SourceEntry("95", excluded=True)]


def test_source_import_preview_then_confirm_replaces_list() -> None:
    store = EvalStore()
    store.sources = [SourceEntry("99", "Alt", excluded=True)]
    client = _eval_client(store)
    data = SOURCE_HEADER + 'ITCS-A;Stadt <A>;Nein;Nein\nRBL <B>;"Land; rms";Ja;Ja\n;ohne ID;Nein;Ja\n'
    status, page = _upload_sources(client, data.encode("cp1252"))
    assert status == 200
    assert "2 Quellen erkannt, davon 1 ausgeschlossen" in page
    assert "Aktuell gespeichert: 1 Quellen, davon 1 ausgeschlossen" in page
    assert "1 Zeilen ohne Quellen-ID" in page and "Stadt &lt;A&gt;" in page
    assert page.index("RBL &lt;B&gt;") < page.index("ITCS-A</code>")  # excluded first
    assert store.sources == [SourceEntry("99", "Alt", excluded=True)]  # preview stores nothing
    assert (
        _post(client, "/auswertung/blacklist/quellen/import/uebernehmen", {"csv_text": _hidden_csv(page)})
        == 303
    )
    assert store.sources == [
        SourceEntry("ITCS-A", "Stadt <A>", rms_rbl=False, excluded=False),
        SourceEntry("RBL <B>", "Land; rms", rms_rbl=True, excluded=True),
    ]
    assert ">12<" in _view(store, "betreiber")


def test_source_import_refuses_bad_files_and_invalid_confirm() -> None:
    store = EvalStore()
    store.sources = [SourceEntry("95", excluded=True)]
    client = _eval_client(store)
    status, page = _upload_sources(client, "ID;Name\n1;A\n")
    assert (
        status == 400 and "Unbekannte Spalten" in page and "übernehmen" not in page.split("Abbrechen", 1)[1]
    )
    assert _upload_sources(client, b"")[0] == 400
    status, page = _upload_sources(client, b"x" * (2 * 1024 * 1024 + 1))
    assert status == 400 and "Datei zu groß" in page
    status, page = _upload_sources(client, SOURCE_HEADER + "1;A;Nein;Ja\n2;B;Nein;Nein;zu viel\n")
    assert status == 200 and "1 Zeilen ungültig" in page and "Zeile 3" in page
    for text in (SOURCE_HEADER, "kaputt", SOURCE_HEADER + "1;A;Nein;Ja\n2;B;Nein;Nein;zu viel\n"):
        assert _post(client, "/auswertung/blacklist/quellen/import/uebernehmen", {"csv_text": text}) == 400
    assert store.sources == [SourceEntry("95", excluded=True)]


def test_source_export_is_rbl_format_and_reimports_unchanged() -> None:
    store = EvalStore()
    store.sources = [
        SourceEntry("95", 'Test "ITCS"; A', rms_rbl=True, excluded=False),
        SourceEntry("RBL <B>", "Zeile\nUmbruch", excluded=True),
    ]
    client = _eval_client(store)
    resp = client.get("/auswertung/blacklist/quellen.csv")
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/csv")
    assert resp.content.startswith(SOURCE_HEADER.encode())  # UTF-8 without BOM, like rbl-auswertung
    assert b'95;"Test ""ITCS""; A";Ja;Nein' in resp.content
    before = list(store.sources)
    status, page = _upload_sources(client, resp.content)
    assert status == 200
    assert (
        _post(client, "/auswertung/blacklist/quellen/import/uebernehmen", {"csv_text": _hidden_csv(page)})
        == 303
    )
    assert store.sources == before


# --- weekly file (format of rbl-auswertung) ---


def _weekly_rows(store: EvalStore) -> None:
    def iter_trip_days(key: SourceKey, days: list[date], *, chunk: int = 5000) -> object:
        store.exported = list(days)
        yield {"service_day": date(2026, 12, 8), "journey_key": "1#T", "fid": "1#T", "line": "Bus <1>",
               "op_full": 'Schlecht & "Co"', "first_departure": "6:37", "has_vdv": True,
               "min_delay": 0, "max_delay": 3, "sightings": 7}  # fmt: skip
        yield {"service_day": date(2026, 12, 9), "journey_key": "~x", "fid": None, "has_vdv": False,
               "min_delay": None, "max_delay": None, "sightings": 1}  # fmt: skip

    store.iter_trip_days = iter_trip_days  # type: ignore[attr-defined]


def test_weekly_page_lists_weeks_with_data() -> None:
    store = EvalStore()
    text = _eval_client(store, today=date(2026, 12, 9)).get("/auswertung/wochendatei").text
    assert "2026-W50" in text and "Mo 07.12.2026" in text and "So 13.12.2026" in text
    assert "2 von 7" in text and ">30<" in text  # 9 + 21 journeys
    assert "unvollständig" in text  # current week, only two days
    assert 'href="/export/woche.csv?woche=2026-W50"' in text and "aggregiert_2026-kw50_infoev.csv" in text
    assert 'href="/auswertung/wochendatei"' in _view(store, "betreiber")
    assert "Noch kein Tagesgedächtnis" in _eval_client(EvalStore(days=[])).get("/auswertung/wochendatei").text


def test_weekly_export_streams_the_whole_week_in_file_format() -> None:
    store = EvalStore()
    _weekly_rows(store)
    store.add_rule('Schlecht & "Co"')  # not applied: rbl-auswertung uses its own blacklist
    resp = _eval_client(store).get("/export/woche.csv", params={"woche": "2026-W50"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert 'filename="aggregiert_2026-kw50_infoev.csv"' in resp.headers["content-disposition"]
    assert store.exported == [date(2026, 12, 7 + i) for i in range(7)]  # type: ignore[attr-defined]
    lines = resp.text.split("\n")
    assert lines[0].startswith('"name";"opdate";"fstopno";"fdep";"fdepdate"')
    assert lines[1].startswith('"Bus <1>";"08.12.26";"";"6:37";')
    assert '"Schlecht & ""Co"""' in lines[1] and lines[1].endswith('"0";"3";"0"')
    assert lines[2].endswith('"";"";"1"') and len(lines) == 4 and lines[3] == ""


def test_weekly_export_refuses_bad_week_and_needs_login() -> None:
    store = EvalStore()
    _weekly_rows(store)
    client = _eval_client(store)
    for bad in ("", "2026-W54", "2026-50", "x"):
        assert client.get("/export/woche.csv", params={"woche": bad}).status_code == 400, bad
    settings = _settings(app_password_hash=hash_password("geheim", n=2**8))
    locked = TestClient(create_app(settings, store), follow_redirects=False)  # type: ignore[arg-type]
    assert locked.get("/export/woche.csv", params={"woche": "2026-W50"}).status_code == 401
    assert locked.get("/auswertung/wochendatei").status_code == 303
