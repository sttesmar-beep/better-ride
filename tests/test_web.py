"""Web app: health, auth gate, dashboard, JSON API -- with an in-memory store."""

from __future__ import annotations

from datetime import UTC, datetime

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

from datetime import date  # noqa: E402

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
        self.listed: dict[str, str] = {}

    def service_days(self, key: SourceKey) -> list[tuple[date, int]]:
        return list(self.days) if key == EV_REPORT_KEY else []

    def trip_day_profiles(
        self, key: SourceKey, days: list[date], *, by: tuple[str, ...] = ()
    ) -> list[TripDayProfile]:
        self.asked.append(list(days))
        self.grouped.append(tuple(by))
        with_line, with_quelle = "line" in by, "quelle" in by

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
                op,
                extra,
                vdv,
                pred,
                pred,
                zero,
                2,
                n,
                line=line if with_line else None,
                quelle=(quelle if vdv else None) if with_quelle else None,
            )

        return [
            p("Gute Bus GmbH", 9),
            p("Gute Bus GmbH", 1, pred=False, line="2"),
            p('Schlecht & "Co"', 1, zero=True, quelle="RBL <B>"),
            p('Schlecht & "Co"', 3, pred=False, line="X_1", quelle="RBL <B>"),
            p(None, 2, vdv=False, pred=False, extra=True),
        ]

    def search_trip_days(
        self, key: SourceKey, days: list[date], text: str, *, limit: int = 50_000
    ) -> list[dict[str, object]]:
        self.searched.append(text)

        def row(i: int, op: str, *, delay: int | None, vdv: bool = True) -> dict[str, object]:
            return {
                "service_day": days[0], "journey_key": f"{i}#S", "fid": f"{i}#S", "line": "X_1",
                "op_full": op, "quelle": "RBL <B>", "first_stop_name": "Start", "first_departure": "07:00",
                "last_stop_name": "Ziel", "last_arrival": "08:00", "is_extra": False, "has_vdv": vdv,
                "min_delay": delay, "max_delay": delay, "sightings": 3,
            }  # fmt: skip

        rows = [row(1, "Gute Bus GmbH", delay=2), row(2, 'Schlecht & "Co"', delay=None)]
        rows += [row(i, "Viel AG", delay=1) for i in range(10, 620)]
        return rows

    def blacklist(self) -> list[dict[str, object]]:
        return [
            {"operator": op, "comment": c, "created_at": datetime(2026, 12, 9, 10, tzinfo=UTC)}
            for op, c in sorted(self.listed.items())
        ]

    def blacklist_add(self, operator: str, comment: str) -> None:
        self.listed[operator] = comment

    def blacklist_remove(self, operator: str) -> bool:
        return self.listed.pop(operator, None) is not None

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
    assert (
        _post(client, "/auswertung/blacklist", {"operator": ' Schlecht & "Co" ', "comment": "außerhalb"})
        == 303
    )
    assert store.listed == {'Schlecht & "Co"': "außerhalb"}
    for view in ("betreiber", "linien", "quellen", "null"):
        text = _view(store, view, min="0")
        assert "Schlecht &amp;" not in text.split("Gesamt", 1)[1], view
    text = _view(store, "betreiber")
    assert "4 Fahrten von 1 Betreiber der" in text
    assert ">12<" in text  # total without the hidden 4
    assert "1 Treffer" not in _view(store, "fahrten", kat="vdv_without_prediction")
    page = client.get("/auswertung/blacklist", params={"tag": ["2026-12-08"]}).text
    assert "außerhalb" in page and ">4<" in page
    assert _post(client, "/auswertung/blacklist/entfernen", {"operator": 'Schlecht & "Co"'}) == 303
    assert store.listed == {}


def test_blacklist_rejects_foreign_or_missing_origin() -> None:
    store = EvalStore()
    client = _eval_client(store)
    assert _post(client, "/auswertung/blacklist", {"operator": "X"}, origin="https://evil.example") == 403
    assert _post(client, "/auswertung/blacklist", {"operator": "X"}, origin=None) == 403
    assert _post(client, "/auswertung/blacklist", {"operator": "X"}, origin="null") == 403
    store.listed["X"] = ""
    assert (
        _post(client, "/auswertung/blacklist/entfernen", {"operator": "X"}, origin="https://evil.example")
        == 403
    )
    assert store.listed == {"X": ""}
    headers = {"referer": "http://testserver/auswertung/blacklist"}
    assert (
        client.post(
            "/auswertung/blacklist", data={"operator": "Y"}, headers=headers, follow_redirects=False
        ).status_code
        == 303
    )


def test_blacklist_rejects_empty_or_too_long_operator() -> None:
    store = EvalStore()
    client = _eval_client(store)
    assert _post(client, "/auswertung/blacklist", {"operator": "   "}) == 400
    assert _post(client, "/auswertung/blacklist", {"operator": "x" * 301}) == 400
    assert store.listed == {}


def test_blacklist_requires_login() -> None:
    settings = _settings(app_password_hash=hash_password("geheim", n=2**8))
    store = EvalStore()
    client = TestClient(create_app(settings, store), follow_redirects=False)  # type: ignore[arg-type]
    assert client.get("/auswertung/blacklist").status_code == 303
    assert _post(client, "/auswertung/blacklist", {"operator": "X"}) == 303  # to login, nothing stored
    assert store.listed == {}


def test_operator_rows_link_to_prefilled_blacklist() -> None:
    store = EvalStore()
    text = _view(store, "betreiber")
    assert "/auswertung/blacklist?betreiber=Schlecht%20%26%20%22Co%22&amp;tag=2026-12-08" in text
    page = _eval_client(store).get("/auswertung/blacklist", params={"betreiber": 'Schlecht & "Co"'}).text
    assert 'value="Schlecht &amp; &#34;Co&#34;"' in page


def test_sources_view_min_trips_for_source_operator_table() -> None:
    store = EvalStore()
    # source x operator with VDV: ITCS-A x Gute (10), RBL <B> x Schlecht (4)
    text = _view(store, "quellen")
    assert "1 von 2 Kombinationen" in text  # default minimum 10
    assert "2 von 2 Kombinationen" in _view(store, "quellen", min="4")
    assert "0 von 2 Kombinationen" in _view(store, "quellen", min="11")
    assert "1 von 2 Kombinationen" in _view(store, "quellen", min="kaputt")  # default
    assert 'RBL &lt;B&gt;</td><td class="r">4<' in text.replace("\n", "")  # per-source table unfiltered
