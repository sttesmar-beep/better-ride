"""FastAPI application factory: login, dashboard, JSON API, CSV export."""

from __future__ import annotations

import csv
import io
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer

from better_ride.config import Settings, load_settings
from better_ride.db import Store
from better_ride.kpi import Metric
from better_ride.labels import label_for
from better_ride.logging_setup import get_logger, setup_logging
from better_ride.model import SourceKey
from better_ride.security import verify_password

log = get_logger(__name__)

_TEMPLATES_DIR = Path(__file__).parent / "templates"
_STATIC_DIR = Path(__file__).parent / "static"
_SESSION_COOKIE = "br_session"
_SESSION_MAX_AGE = 12 * 3600


@dataclass
class _LoginGate:
    """In-process lockout after too many failed attempts (single-account app)."""

    max_attempts: int
    lockout_seconds: int
    failures: int = 0
    locked_until: float = 0.0

    def is_locked(self) -> bool:
        return time.monotonic() < self.locked_until

    def register_failure(self) -> None:
        self.failures += 1
        if self.failures >= self.max_attempts:
            self.locked_until = time.monotonic() + self.lockout_seconds
            self.failures = 0

    def reset(self) -> None:
        self.failures = 0
        self.locked_until = 0.0


def create_app(settings: Settings | None = None, store: Store | None = None) -> FastAPI:
    """Build the app. ``store`` can be injected for tests."""
    settings = settings or load_settings()
    setup_logging(settings.log_level)
    serializer = URLSafeTimedSerializer(settings.session_secret, salt="br-session")
    gate = _LoginGate(settings.login_max_attempts, settings.login_lockout_seconds)

    app = FastAPI(title="better-ride", docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    if _STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    def get_store() -> Store:
        if store is not None:
            return store
        raise HTTPException(status_code=503, detail="Datenspeicher nicht verfügbar.")

    def is_logged_in(request: Request) -> bool:
        # If no password is configured, the app is open (single internal user,
        # typically behind an authenticated reverse proxy). Otherwise a valid
        # signed session cookie is required.
        if not settings.app_password_hash:
            return True
        token = request.cookies.get(_SESSION_COOKIE)
        if not token:
            return False
        try:
            serializer.loads(token, max_age=_SESSION_MAX_AGE)
        except BadSignature:
            return False
        return True

    def require_login(request: Request) -> None:
        """For API and export endpoints: answer 401, as interfaces should."""
        if not is_logged_in(request):
            raise HTTPException(status_code=401, detail="Anmeldung erforderlich.")

    def require_login_page(request: Request) -> None:
        """For pages opened in a browser: send the user to the login page."""
        if not is_logged_in(request):
            raise HTTPException(status_code=303, headers={"Location": "/login"})

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "login.html", {"error": None})

    @app.post("/login")
    def login_submit(request: Request, password: str = Form(...)) -> Response:
        if gate.is_locked():
            return templates.TemplateResponse(
                request,
                "login.html",
                {"error": "Zu viele Fehlversuche. Bitte später erneut."},
                status_code=429,
            )
        if not verify_password(password, settings.app_password_hash):
            gate.register_failure()
            return templates.TemplateResponse(
                request, "login.html", {"error": "Falsches Passwort."}, status_code=401
            )
        gate.reset()
        token = serializer.dumps({"ok": True})
        response = RedirectResponse(url="/", status_code=303)
        response.set_cookie(_SESSION_COOKIE, token, max_age=_SESSION_MAX_AGE, httponly=True, samesite="lax")
        return response

    @app.get("/logout")
    def logout() -> Response:
        response = RedirectResponse(url="/login", status_code=303)
        response.delete_cookie(_SESSION_COOKIE)
        return response

    @app.get("/", response_class=HTMLResponse)
    def dashboard(
        request: Request, _: None = Depends(require_login_page), db: Store = Depends(get_store)
    ) -> HTMLResponse:
        sources = db.known_sources()
        panels = []
        for key in sources:
            latest = db.latest_kpis(key)
            panels.append(
                {
                    "key": key,
                    "rows": [
                        {"metric": m, "label": label_for(m), "value": latest.get(str(m))}
                        for m in Metric
                        if str(m) in latest
                    ],
                }
            )
        return templates.TemplateResponse(
            request, "dashboard.html", {"panels": panels, "now": datetime.now(UTC)}
        )

    @app.get("/api/kpis")
    def api_kpis(
        context: str,
        system_id: str,
        source: str,
        _: None = Depends(require_login),
        db: Store = Depends(get_store),
    ) -> dict[str, object]:
        key = SourceKey(context, system_id, source)
        return {"context": context, "system_id": system_id, "source": source, "kpis": db.latest_kpis(key)}

    @app.get("/api/history")
    def api_history(
        context: str,
        system_id: str,
        source: str,
        metric: str,
        days: int = 1,
        _: None = Depends(require_login),
        db: Store = Depends(get_store),
    ) -> dict[str, object]:
        key = SourceKey(context, system_id, source)
        since = datetime.now(UTC) - timedelta(days=max(1, min(days, 31)))
        series = db.history(key, Metric(metric), since=since)
        return {"metric": metric, "points": [[b.isoformat(), v] for b, v in series]}

    @app.get("/export/history.csv")
    def export_history_csv(
        context: str,
        system_id: str,
        source: str,
        metric: str,
        days: int = 4,
        _: None = Depends(require_login),
        db: Store = Depends(get_store),
    ) -> StreamingResponse:
        key = SourceKey(context, system_id, source)
        since = datetime.now(UTC) - timedelta(days=max(1, min(days, 31)))
        series = db.history(key, Metric(metric), since=since)
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["bucket_utc", "context", "system_id", "source", "metric", "value"])
        for bucket, value in series:
            writer.writerow([bucket.isoformat(), context, system_id, source, metric, value])
        buffer.seek(0)
        return StreamingResponse(
            iter([buffer.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{source}_{metric}.csv"'},
        )

    return app
