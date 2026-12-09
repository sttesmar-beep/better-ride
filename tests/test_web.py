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

    def service_days(self, key: SourceKey) -> list[tuple[date, int]]:
        return list(self.days) if key == EV_REPORT_KEY else []

    def trip_day_profiles(self, key: SourceKey, days: list[date]) -> list[TripDayProfile]:
        self.asked.append(list(days))

        def p(
            op: str | None, n: int, *, vdv: bool = True, pred: bool = True, extra: bool = False
        ) -> TripDayProfile:
            return TripDayProfile(op, extra, vdv, pred, pred, False, 2, n)

        return [
            p("Gute Bus GmbH", 9),
            p("Gute Bus GmbH", 1, pred=False),
            p('Schlecht & "Co"', 1),
            p('Schlecht & "Co"', 3, pred=False),
            p(None, 2, vdv=False, pred=False, extra=True),
        ]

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
