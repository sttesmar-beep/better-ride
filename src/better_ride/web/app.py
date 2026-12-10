"""FastAPI application factory: login, dashboard, JSON API, CSV export."""

from __future__ import annotations

import csv
import io
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer

from better_ride.blacklist import (
    MAX_COMMENT_LENGTH,
    MAX_FIELD_LENGTH,
    NO_OPERATOR,
    BlacklistRule,
    parse_csv,
    to_csv,
)
from better_ride.config import Settings, load_settings
from better_ride.db import Store
from better_ride.itcs_sources import (
    MAX_ID_LENGTH,
    MAX_LABEL_LENGTH,
    SourceEntry,
    parse_sources_csv,
    source_ids,
    sources_to_csv,
)
from better_ride.kpi import (
    DuplicateKind,
    Metric,
    RblCategory,
    TripDayProfile,
    quality_shares,
    rank_always_zero,
    row_category,
    schedule_groups,
    summarize,
    summarize_by,
    summarize_by_operator,
    with_vdv_only,
)
from better_ride.labels import (
    CATEGORY_LABELS,
    DUPLICATE_LABELS,
    QUALITY_LABELS,
    format_day,
    format_pct,
    label_for,
    operator_label,
)
from better_ride.logging_setup import get_logger, setup_logging
from better_ride.model import SourceKey
from better_ride.security import verify_password
from better_ride.sources.registry import EV_REPORT_INTERVAL_SECONDS, EV_REPORT_KEY
from better_ride.weekly_file import csv_lines, file_name, iso_week, week_days

log = get_logger(__name__)

_TEMPLATES_DIR = Path(__file__).parent / "templates"
_STATIC_DIR = Path(__file__).parent / "static"
_SESSION_COOKIE = "br_session"
_SESSION_MAX_AGE = 12 * 3600
_LOCAL_TZ = ZoneInfo("Europe/Berlin")


def _today_local() -> date:
    return datetime.now(_LOCAL_TZ).date()


def _parse_days(values: list[str]) -> list[date]:
    days: list[date] = []
    for value in values:
        try:
            days.append(date.fromisoformat(value))
        except ValueError:
            continue
    return days


# Tabs of the Auswertung page: query value -> label.
VIEWS: dict[str, str] = {
    "betreiber": "Betreiber",
    "linien": "Linien",
    "quellen": "ITCS/RBL-Quellen",
    "fahrten": "Einzelfahrten",
    "null": "Immer 0 Min.",
    "zusatz": "Zusatz & doppelt",
    "qualitaet": "Datenqualität",
    "verlauf": "Verlauf",
}
HISTORY_DAYS = 31  # Verlauf: newest service days shown
MAX_TRIP_ROWS = 500  # Einzelfahrten: at most this many rows on the page
MAX_IMPORT_BYTES = 2 * 1024 * 1024  # Blacklist-Import: larger files are refused
DEFAULT_MIN_TRIPS = 10  # Linien: hide lines with fewer journeys
DEFAULT_MIN_BASIS = 10  # Immer 0 Min.: hide groups with a smaller basis


def same_origin(request: Request) -> bool:
    """POST only from our own pages: Origin (or Referer) must name this host.

    The app may run without a password, so a foreign page must not be able to
    change the blacklist through the user's browser.
    """
    host = request.headers.get("host")
    source = request.headers.get("origin") or request.headers.get("referer")
    if not host or not source or source == "null":
        return False
    return urlsplit(source).netloc == host


def _min_value(value: str | None, default: int) -> int:
    try:
        return max(0, min(int(value or default), 1_000_000))
    except ValueError:
        return default


def default_days(available: list[date], today: date) -> list[date]:
    """Newest complete service day (before today); if there is none, the newest day."""
    complete = [d for d in available if d < today]
    if complete:
        return [max(complete)]
    return [max(available)] if available else []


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


def create_app(
    settings: Settings | None = None,
    store: Store | None = None,
    *,
    today: Callable[[], date] = _today_local,
) -> FastAPI:
    """Build the app. ``store`` and the clock ``today`` can be injected for tests."""
    settings = settings or load_settings()
    setup_logging(settings.log_level)
    serializer = URLSafeTimedSerializer(settings.session_secret, salt="br-session")
    gate = _LoginGate(settings.login_max_attempts, settings.login_lockout_seconds)

    app = FastAPI(title="better-ride", docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    templates.env.filters["pct"] = format_pct
    templates.env.filters["day"] = format_day
    templates.env.filters["operator"] = operator_label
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

    def local_clock(moment: datetime | None) -> str:
        """``15:30`` today, ``09.12. 15:30`` on another day (Berlin time)."""
        if moment is None:
            return "unbekannt"
        local = moment.astimezone(_LOCAL_TZ)
        return local.strftime("%H:%M" if local.date() == today() else "%d.%m. %H:%M")

    templates.env.filters["clock"] = local_clock

    @app.get("/", response_class=HTMLResponse)
    def dashboard(
        request: Request, _: None = Depends(require_login_page), db: Store = Depends(get_store)
    ) -> HTMLResponse:
        runs = db.latest_runs_since(datetime.now(UTC) - timedelta(days=2))
        panels = []
        for key in db.known_sources():
            latest = db.latest_kpis(key)
            panels.append(
                {
                    "key": key,
                    "bucket": db.latest_kpi_bucket(key),
                    "run": runs.get(key),
                    "rows": [
                        {"metric": m, "label": label_for(m), "value": latest.get(str(m))}
                        for m in Metric
                        if str(m) in latest
                    ],
                }
            )
        context: dict[str, Any] = {"panels": panels, "today_panel": None, "now": datetime.now(UTC)}
        if db.service_days(EV_REPORT_KEY):
            day = today()
            known = {d for d, _ in db.service_days(EV_REPORT_KEY)}
            profiles = db.trip_day_profiles(EV_REPORT_KEY, [day]) if day in known else []
            context["today_panel"] = {
                "key": EV_REPORT_KEY,
                "day": day,
                "total": summarize(profiles),
                "hidden": db.blacklisted_count(EV_REPORT_KEY, [day]) if day in known else 0,
                "link": "/auswertung?" + urlencode([("tag", day.isoformat())]),
                "complete": RblCategory.BOTH_VALUES,
            }
        return templates.TemplateResponse(request, "dashboard.html", context)

    def selected_days(db: Store, tag: list[str]) -> tuple[list[tuple[date, int]], list[date]]:
        available = db.service_days(EV_REPORT_KEY)
        known = {d for d, _ in available}
        selected = sorted(d for d in set(_parse_days(tag)) if d in known)
        if not selected:
            selected = default_days(sorted(known), today())
        return available, selected

    def check_origin(request: Request) -> None:
        if not same_origin(request):
            log.warning("POST rejected: foreign or missing origin")
            raise HTTPException(status_code=403, detail="Anfrage nicht von dieser Seite.")

    @app.get("/auswertung", response_class=HTMLResponse)
    def auswertung(
        request: Request,
        tag: list[str] = Query(default=[]),
        ansicht: str = "betreiber",
        betreiber: str = "",
        min: str | None = None,  # noqa: A002 - query parameter name shown in the URL
        q: str = "",
        kat: str = "",
        _: None = Depends(require_login_page),
        db: Store = Depends(get_store),
    ) -> HTMLResponse:
        """Stage 4.1/4.2: evaluation of the day memory; tabs share the day selection."""
        key = EV_REPORT_KEY
        view = ansicht if ansicht in VIEWS else "betreiber"
        available, selected = selected_days(db, tag)
        coverage = db.poll_coverage(
            key, [d for d, _ in available], interval_seconds=EV_REPORT_INTERVAL_SECONDS
        )
        base = db.trip_day_profiles(key, selected) if selected else []
        day_qs = urlencode([("tag", d.isoformat()) for d in selected])
        context: dict[str, Any] = {
            "key": key,
            "view": view,
            "views": VIEWS,
            "day_qs": day_qs,
            "available": [{"day": d, "trips": n, "coverage": coverage.get(d)} for d, n in available],
            "selected": selected,
            "total": summarize(base),
            "rule_count": db.blacklist_rule_count(),
            "source_count": db.excluded_source_count(),
            "hidden_trips": db.blacklisted_count(key, selected),
            "categories": list(CATEGORY_LABELS.items()),
            "category_labels": CATEGORY_LABELS,
            "complete": RblCategory.BOTH_VALUES,
            "one_value": RblCategory.ONE_VALUE,
            "vdv_no_pred": RblCategory.VDV_WITHOUT_PREDICTION,
            "no_vdv": RblCategory.WITHOUT_VDV,
            "now": datetime.now(UTC),
        }
        if view == "betreiber":
            context["operators"] = summarize_by_operator(base)
        elif view == "linien":
            min_trips = _min_value(min, DEFAULT_MIN_TRIPS)
            profiles = _visible(db, selected, ("line",))
            rows = summarize_by(profiles, lambda p: (p.operator, p.line))
            if betreiber:
                rows = [r for r in rows if (r[0][0] or "") == betreiber]
            context |= {
                "lines": [r for r in rows if r[1].trips >= min_trips],
                "lines_total": len(rows),
                "min_value": min_trips,
                "operator_choice": betreiber,
                "operator_options": sorted({p.operator for p in base if p.operator}),
            }
        elif view == "quellen":
            min_trips = _min_value(min, DEFAULT_MIN_TRIPS)
            profiles = with_vdv_only(_visible(db, selected, ("quelle",)))
            pairs = summarize_by(profiles, lambda p: (p.quelle, p.operator))
            context |= {
                "sources": summarize_by(profiles, lambda p: p.quelle),
                "source_operators": [r for r in pairs if r[1].trips >= min_trips],
                "pairs_total": len(pairs),
                "min_value": min_trips,
            }
        elif view == "null":
            min_basis = _min_value(min, DEFAULT_MIN_BASIS)
            profiles = with_vdv_only(_visible(db, selected, ("quelle",)))
            context |= {
                "min_value": min_basis,
                "zero_sources": rank_always_zero(
                    summarize_by(profiles, lambda p: p.quelle), min_basis=min_basis
                ),
                "zero_operators": rank_always_zero(
                    summarize_by(profiles, lambda p: p.operator), min_basis=min_basis
                ),
            }
        elif view == "zusatz":
            groups = schedule_groups(db.trip_days_with_shared_schedule(key, selected))
            extras = [
                {**r, "category": row_category(r)}
                for r in (db.search_trip_days(key, selected, "", extra_only=True) if selected else [])
            ]
            context |= {
                "groups": [(g.kind, [{**r, "category": row_category(r)} for r in g.rows]) for g in groups],
                "group_counts": {kind: sum(g.kind == kind for g in groups) for kind in DuplicateKind},
                "duplicate_labels": DUPLICATE_LABELS,
                "paired": {
                    r["journey_key"]
                    for g in groups
                    if g.kind == DuplicateKind.SCHEDULED_AND_EXTRA
                    for r in g.rows
                },
                "extras": extras[:MAX_TRIP_ROWS],
                "extra_count": len(extras),
                "max_rows": MAX_TRIP_ROWS,
            }
        elif view == "qualitaet":
            quality = db.data_quality(key, selected)
            context |= {
                "quality": [
                    {
                        "day": q["service_day"],
                        "trips": q["trips"],
                        "counts": q,
                        "shares": quality_shares({k: v for k, v in q.items() if k != "service_day"}),
                    }
                    for q in quality
                ],
                "quality_labels": QUALITY_LABELS,
                "fetch_stats": db.fetch_stats(key, selected),
                "fetch_errors": db.fetch_errors(key, selected),
                "coverage": coverage,
            }
        elif view == "verlauf":
            history_days = [d for d, _ in available][:HISTORY_DAYS]
            profiles = _visible(db, history_days, ("service_day",))
            options = sorted({p.operator for p in profiles if p.operator})
            if betreiber:
                profiles = [p for p in profiles if p.operator == betreiber]
            context |= {
                "history": sorted(
                    summarize_by(profiles, lambda p: p.service_day),
                    key=lambda r: r[0] or date.min,
                    reverse=True,
                ),
                "history_days": len(history_days),
                "coverage": coverage,
                "operator_choice": betreiber,
                "operator_options": options,
            }
        else:  # fahrten
            wanted = RblCategory(kat) if kat in {str(c) for c in RblCategory} else None
            hits: list[dict[str, Any]] = []
            for row in db.search_trip_days(key, selected, q[:200]) if selected else []:
                category = row_category(row)
                if wanted is None or category == wanted:
                    hits.append({**row, "category": category})
            context |= {
                "q": q[:200],
                "kat": str(wanted) if wanted else "",
                "hits": hits[:MAX_TRIP_ROWS],
                "hit_count": len(hits),
                "max_rows": MAX_TRIP_ROWS,
            }
        return templates.TemplateResponse(request, "auswertung.html", context)

    def _visible(db: Store, days: list[date], by: tuple[str, ...]) -> list[TripDayProfile]:
        return db.trip_day_profiles(EV_REPORT_KEY, days, by=by) if days else []

    # --- blacklist rules (as in rbl-auswertung) ---

    @app.get("/auswertung/blacklist", response_class=HTMLResponse)
    def blacklist_page(
        request: Request,
        tag: list[str] = Query(default=[]),
        betreiber: str = "",
        _: None = Depends(require_login_page),
        db: Store = Depends(get_store),
    ) -> HTMLResponse:
        return _blacklist_response(request, db, tag, prefill=BlacklistRule(betreiber, ""), error=None)

    def _blacklist_response(
        request: Request,
        db: Store,
        tag: list[str],
        *,
        prefill: BlacklistRule,
        error: str | None,
        source_error: str | None = None,
        status: int = 200,
    ) -> HTMLResponse:
        _, selected = selected_days(db, tag)
        rules = db.blacklist_rules()
        hits = db.blacklist_hits(EV_REPORT_KEY, selected)
        profiles = db.trip_day_profiles(EV_REPORT_KEY, selected, hide_blacklisted=False) if selected else []
        counts: dict[str, int] = {}
        for p in profiles:
            name = p.operator or NO_OPERATOR
            counts[name] = counts.get(name, 0) + p.count
        source_trips: dict[str, int] = {}
        if selected:
            for p in db.trip_day_profiles(EV_REPORT_KEY, selected, by=("quelle",), hide_blacklisted=False):
                for source in source_ids(p.quelle):
                    source_trips[source] = source_trips.get(source, 0) + p.count
        sources = db.itcs_sources()
        labels = {r["source_id"]: r["label"] for r in sources}
        source_hits = db.source_exclusion_hits(EV_REPORT_KEY, selected)
        context = {
            "excluded_sources": [
                {**r, "hits": source_hits.get(r["source_id"], 0)} for r in sources if r["excluded"]
            ],
            "source_total": len(sources),
            "source_options": sorted(
                ((sid, n, labels.get(sid, "")) for sid, n in source_trips.items()),
                key=lambda o: (-o[1], o[0]),
            ),
            "source_error": source_error,
            "max_id": MAX_ID_LENGTH,
            "max_label": MAX_LABEL_LENGTH,
            "rules": [{**r, "hits": hits.get(r["id"], 0)} for r in rules],
            "hidden_trips": db.blacklisted_count(EV_REPORT_KEY, selected),
            "options": sorted(counts.items()),
            "selected": selected,
            "day_qs": urlencode([("tag", d.isoformat()) for d in selected]),
            "prefill": prefill,
            "error": error,
            "max_field": MAX_FIELD_LENGTH,
            "max_comment": MAX_COMMENT_LENGTH,
            "no_operator": NO_OPERATOR,
            "now": datetime.now(UTC),
        }
        return templates.TemplateResponse(request, "blacklist.html", context, status_code=status)

    @app.post("/auswertung/blacklist")
    def blacklist_add(
        request: Request,
        operator: str = Form(""),
        line: str = Form(""),
        comment: str = Form(""),
        _: None = Depends(require_login_page),
        __: None = Depends(check_origin),
        db: Store = Depends(get_store),
    ) -> Response:
        rule = BlacklistRule(operator.strip(), line.strip(), comment.strip())
        if (
            not (rule.operator or rule.line_pattern)
            or max(len(rule.operator), len(rule.line_pattern)) > MAX_FIELD_LENGTH
            or len(rule.comment) > MAX_COMMENT_LENGTH
        ):
            return _blacklist_response(
                request,
                db,
                [],
                prefill=BlacklistRule(rule.operator[:MAX_FIELD_LENGTH], rule.line_pattern[:MAX_FIELD_LENGTH]),
                error=(
                    f"Bitte Betreiber oder Linie/Muster angeben (je höchstens {MAX_FIELD_LENGTH} Zeichen, "
                    f"Grund höchstens {MAX_COMMENT_LENGTH})."
                ),
                status=400,
            )
        db.blacklist_add_rule(rule)
        log.info("blacklist: rule added")
        return RedirectResponse(url="/auswertung/blacklist", status_code=303)

    @app.post("/auswertung/blacklist/entfernen")
    def blacklist_remove(
        rule_id: int = Form(...),
        _: None = Depends(require_login_page),
        __: None = Depends(check_origin),
        db: Store = Depends(get_store),
    ) -> Response:
        db.blacklist_remove_rule(rule_id)
        log.info("blacklist: rule removed")
        return RedirectResponse(url="/auswertung/blacklist", status_code=303)

    @app.get("/auswertung/blacklist.csv")
    def blacklist_export(_: None = Depends(require_login), db: Store = Depends(get_store)) -> Response:
        """The rule list in the CSV format of rbl-auswertung (UTF-8, ``;``)."""
        rules = [BlacklistRule(r["operator"], r["line_pattern"], r["comment"]) for r in db.blacklist_rules()]
        return Response(
            to_csv(rules),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="blacklist.csv"'},
        )

    @app.post("/auswertung/blacklist/import", response_class=HTMLResponse)
    async def blacklist_import_preview(
        request: Request,
        datei: UploadFile = File(...),
        _: None = Depends(require_login_page),
        __: None = Depends(check_origin),
        db: Store = Depends(get_store),
    ) -> HTMLResponse:
        """Step 1: read the file and show what would be taken over. Nothing is stored yet."""
        data = await datei.read(MAX_IMPORT_BYTES + 1)
        if len(data) > MAX_IMPORT_BYTES:
            result = None
            error = f"Datei zu groß (höchstens {MAX_IMPORT_BYTES // (1024 * 1024)} MB)."
        else:
            result, error = parse_csv(data), None
        context = {
            "result": result,
            "error": error,
            "csv_text": to_csv(result.rules) if result and result.rules else "",
            "current": db.blacklist_rule_count(),
            "no_operator": NO_OPERATOR,
            "now": datetime.now(UTC),
        }
        ok = result is not None and bool(result.rules)
        log.info("blacklist: import preview (%s rules)", len(result.rules) if result else 0)
        return templates.TemplateResponse(
            request, "blacklist_import.html", context, status_code=200 if ok else 400
        )

    @app.post("/auswertung/blacklist/import/uebernehmen")
    def blacklist_import_confirm(
        csv_text: str = Form(""),
        _: None = Depends(require_login_page),
        __: None = Depends(check_origin),
        db: Store = Depends(get_store),
    ) -> Response:
        """Step 2: replace the whole list with the previewed rules."""
        result = parse_csv(csv_text.encode("utf-8"))
        if result.errors or not result.rules:
            raise HTTPException(status_code=400, detail="Import ungültig, bitte die Datei erneut hochladen.")
        db.blacklist_replace(result.rules)
        log.info("blacklist: list replaced by import (%s rules)", len(result.rules))
        return RedirectResponse(url="/auswertung/blacklist", status_code=303)

    # --- ITCS/RBL source list (as in rbl-auswertung) ---

    @app.post("/auswertung/blacklist/quelle")
    def source_exclude(
        request: Request,
        source_id: str = Form(""),
        label: str = Form(""),
        _: None = Depends(require_login_page),
        __: None = Depends(check_origin),
        db: Store = Depends(get_store),
    ) -> Response:
        source_id, label = source_id.strip(), label.strip()
        if (
            not source_id
            or ";" in source_id
            or len(source_id) > MAX_ID_LENGTH
            or len(label) > MAX_LABEL_LENGTH
        ):
            return _blacklist_response(
                request,
                db,
                [],
                prefill=BlacklistRule("", ""),
                error=None,
                source_error=(
                    f"Bitte genau eine Quellen-ID angeben (ohne „;“, höchstens {MAX_ID_LENGTH} Zeichen; "
                    f"Bezeichnung höchstens {MAX_LABEL_LENGTH})."
                ),
                status=400,
            )
        db.itcs_source_exclude(source_id, label)
        log.info("blacklist: source excluded")
        return RedirectResponse(url="/auswertung/blacklist", status_code=303)

    @app.post("/auswertung/blacklist/quelle/entfernen")
    def source_include(
        source_id: str = Form(...),
        _: None = Depends(require_login_page),
        __: None = Depends(check_origin),
        db: Store = Depends(get_store),
    ) -> Response:
        db.itcs_source_include(source_id)
        log.info("blacklist: source included again")
        return RedirectResponse(url="/auswertung/blacklist", status_code=303)

    @app.get("/auswertung/blacklist/quellen.csv")
    def sources_export(_: None = Depends(require_login), db: Store = Depends(get_store)) -> Response:
        """The whole source list in the CSV format of rbl-auswertung (UTF-8, ``;``)."""
        entries = [
            SourceEntry(r["source_id"], r["label"], rms_rbl=r["rms_rbl"], excluded=r["excluded"])
            for r in db.itcs_sources()
        ]
        return Response(
            sources_to_csv(entries),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="quellen.csv"'},
        )

    @app.post("/auswertung/blacklist/quellen/import", response_class=HTMLResponse)
    async def sources_import_preview(
        request: Request,
        datei: UploadFile = File(...),
        _: None = Depends(require_login_page),
        __: None = Depends(check_origin),
        db: Store = Depends(get_store),
    ) -> HTMLResponse:
        """Step 1: read the file and show what would be taken over. Nothing is stored yet."""
        data = await datei.read(MAX_IMPORT_BYTES + 1)
        if len(data) > MAX_IMPORT_BYTES:
            result = None
            error = f"Datei zu groß (höchstens {MAX_IMPORT_BYTES // (1024 * 1024)} MB)."
        else:
            result, error = parse_sources_csv(data), None
        context = {
            "result": result,
            "error": error,
            "excluded": [e for e in result.entries if e.excluded] if result else [],
            "csv_text": sources_to_csv(result.entries) if result and result.entries else "",
            "current": len(db.itcs_sources()),
            "current_excluded": db.excluded_source_count(),
            "now": datetime.now(UTC),
        }
        ok = result is not None and bool(result.entries)
        log.info("blacklist: source list preview (%s entries)", len(result.entries) if result else 0)
        return templates.TemplateResponse(
            request, "quellen_import.html", context, status_code=200 if ok else 400
        )

    @app.post("/auswertung/blacklist/quellen/import/uebernehmen")
    def sources_import_confirm(
        csv_text: str = Form(""),
        _: None = Depends(require_login_page),
        __: None = Depends(check_origin),
        db: Store = Depends(get_store),
    ) -> Response:
        """Step 2: replace the whole source list with the previewed entries."""
        result = parse_sources_csv(csv_text.encode("utf-8"))
        if result.errors or not result.entries:
            raise HTTPException(status_code=400, detail="Import ungültig, bitte die Datei erneut hochladen.")
        db.itcs_sources_replace(result.entries)
        log.info(
            "blacklist: source list replaced by import (%s entries, %s excluded)",
            len(result.entries),
            sum(e.excluded for e in result.entries),
        )
        return RedirectResponse(url="/auswertung/blacklist", status_code=303)

    # --- weekly file in the format of rbl-auswertung ---

    @app.get("/auswertung/wochendatei", response_class=HTMLResponse)
    def weekly_page(
        request: Request, _: None = Depends(require_login_page), db: Store = Depends(get_store)
    ) -> HTMLResponse:
        available = db.service_days(EV_REPORT_KEY)
        coverage = db.poll_coverage(
            EV_REPORT_KEY, [d for d, _ in available], interval_seconds=EV_REPORT_INTERVAL_SECONDS
        )
        current = iso_week(today())
        weeks: dict[str, dict[str, Any]] = {}
        for day, trips in available:
            week = weeks.setdefault(iso_week(day), {"days": [], "trips": 0, "coverage": []})
            week["days"].append(day)
            week["trips"] += trips
            if day in coverage:
                week["coverage"].append(coverage[day])
        rows = [
            {
                "week": week,
                "monday": week_days(week)[0],
                "sunday": week_days(week)[-1],
                "days": len(info["days"]),
                "trips": info["trips"],
                "coverage": sum(info["coverage"]) / 7 if info["coverage"] else None,
                "complete": len(info["days"]) == 7 and week != current,
                "file": file_name(week),
            }
            for week, info in sorted(weeks.items(), reverse=True)
        ]
        context = {"weeks": rows, "now": datetime.now(UTC)}
        return templates.TemplateResponse(request, "wochendatei.html", context)

    @app.get("/export/woche.csv")
    def weekly_export(
        woche: str = "", _: None = Depends(require_login), db: Store = Depends(get_store)
    ) -> StreamingResponse:
        """All journeys of one ISO week (Monday to Sunday), as rbl-auswertung reads them."""
        try:
            days = week_days(woche)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="Woche bitte als JJJJ-Www angeben, z. B. 2026-W47."
            ) from exc
        log.info("weekly file export %s", iso_week(days[0]))
        return StreamingResponse(
            csv_lines(db.iter_trip_days(EV_REPORT_KEY, days)),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{file_name(woche)}"'},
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
