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
