"""Command line entry point: ``python -m better_ride <command>``."""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from better_ride.config import load_settings
from better_ride.db import Store
from better_ride.db.store import check_connection
from better_ride.logging_setup import get_logger, setup_logging
from better_ride.model import SourceKey
from better_ride.security import hash_password

log = get_logger(__name__)


def _cmd_init_db() -> int:
    settings = load_settings()
    problem = check_connection(settings.database_url)
    if problem is not None:
        log.error(
            "Datenbank nicht erreichbar (DATABASE_URL, Passwort und laufendes Postgres prüfen): %s",
            problem,
        )
        return 1
    store = Store(settings.database_url)
    store.open()
    try:
        store.init_schema()
        log.info("schema applied")
    finally:
        store.close()
    return 0


def _cmd_collect() -> int:
    from better_ride.collector import Collector
    from better_ride.sources.registry import build_sources

    settings = load_settings()
    store = Store(settings.database_url)
    store.open()
    missing = store.missing_tables()
    if missing:
        log.error(
            "Datenbankschema unvollständig (fehlt: %s). Erst init-db ausführen, dann den Collector starten.",
            ", ".join(missing),
        )
        store.close()
        return 1
    collector = Collector(store, retention_days=settings.trip_day_retention_days)
    enabled = 0
    for source, interval in build_sources(settings):
        collector.add(source, interval_seconds=interval)
        if source.enabled:
            enabled += 1
    log.info("starting collector (%d enabled source(s))", enabled)
    try:
        collector.run_forever()
    except KeyboardInterrupt:  # pragma: no cover
        log.info("collector stopped")
    finally:
        store.close()
    return 0


def _cmd_serve(host: str, port: int) -> int:  # pragma: no cover - server
    import uvicorn

    from better_ride.web import create_app

    settings = load_settings()
    store = Store(settings.database_url)
    store.open()
    app = create_app(settings, store)
    uvicorn.run(app, host=host, port=port)
    return 0


def _cmd_compare_week(path: str, key: SourceKey) -> int:
    """Gegenprobe: Tagesgedächtnis gegen eine Wochendatei (Markdown auf stdout)."""
    from better_ride.compare import compare_days, parse_weekly_file, render_report
    from better_ride.sources.base import SourceError
    from better_ride.sources.registry import EV_REPORT_INTERVAL_SECONDS

    try:
        weekly = parse_weekly_file(Path(path).read_bytes())
    except (OSError, SourceError) as exc:
        log.error("Wochendatei nicht lesbar: %s", exc)
        return 1
    days = sorted({row.service_day for row in weekly})
    settings = load_settings()
    store = Store(settings.database_url)
    store.open()
    try:
        memory = store.trip_days(key, days)
        coverage = store.poll_coverage(key, days, interval_seconds=EV_REPORT_INTERVAL_SECONDS)
    finally:
        store.close()
    sys.stdout.write(render_report(compare_days(weekly, memory, coverage=coverage)) + "\n")
    return 0


def _cmd_export_week(week: str, path: str | None, key: SourceKey) -> int:
    """Wochendatei im Format der RBL-Auswertung schreiben (alle Fahrten, ohne Blacklist)."""
    import os
    import tempfile

    from better_ride.weekly_file import csv_lines, file_name, week_days

    try:
        days = week_days(week)
    except ValueError as exc:
        log.error("%s", exc)
        return 1
    target = Path(path or file_name(week))
    settings = load_settings()
    store = Store(settings.database_url)
    store.open()
    lines = 0
    try:
        handle, tmp = tempfile.mkstemp(dir=target.parent, prefix=".wochendatei-", suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8", newline="") as out:
                for chunk in csv_lines(store.iter_trip_days(key, days)):
                    out.write(chunk)
                    lines += chunk.count("\n")
            Path(tmp).replace(target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    finally:
        store.close()
    log.info("Wochendatei %s geschrieben: %d Fahrten (%s bis %s)", target, lines - 1, days[0], days[-1])
    return 0


def _cmd_selfcheck(since_epoch: int, wait_seconds: float) -> int:
    """Prüfung mit echten Daten nach einem Update (0 = ok, 1 = Fehler)."""
    from datetime import UTC, datetime

    from better_ride.selfcheck import run_selfcheck
    from better_ride.sources.registry import build_sources

    settings = load_settings()
    keys = [source.key for source, _ in build_sources(settings) if source.enabled]
    store = Store(settings.database_url)
    store.open()
    try:
        since = datetime.fromtimestamp(since_epoch, tz=UTC)
        return 0 if run_selfcheck(store, keys, since=since, wait_seconds=wait_seconds) else 1
    finally:
        store.close()


def _cmd_hash_password() -> int:
    pw = getpass.getpass("Neues Passwort: ")
    again = getpass.getpass("Wiederholen: ")
    if pw != again:
        print("Passwörter stimmen nicht überein.", file=sys.stderr)  # noqa: T201 - CLI output
        return 1
    print(hash_password(pw))  # noqa: T201 - CLI output, no secret in logs
    return 0


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    parser = argparse.ArgumentParser(prog="better-ride")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="Datenbankschema anlegen")
    sub.add_parser("collect", help="Collector-Schleife starten")
    serve = sub.add_parser("serve", help="Web-App starten")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    sub.add_parser("hash-password", help="Passwort-Hash erzeugen")
    check = sub.add_parser("selfcheck", help="Prüfung mit echten Daten nach einem Update")
    check.add_argument("--since", type=int, required=True, help="Neustart-Zeitpunkt (Unix-Sekunden)")
    check.add_argument("--wait", type=float, default=150.0, help="höchstens so lange warten (Sekunden)")
    compare = sub.add_parser("compare-week", help="Gegenprobe Tagesgedächtnis gegen Wochendatei")
    compare.add_argument("path", help="Wochendatei im Format der RBL-Auswertung (CSV)")
    compare.add_argument("--context", default="hrt1")
    compare.add_argument("--system-id", default="hrt2")
    compare.add_argument("--source", default="ev_report")
    export = sub.add_parser("export-week", help="Wochendatei im Format der RBL-Auswertung schreiben")
    export.add_argument("--woche", required=True, help="ISO-Woche, z. B. 2026-W47")
    export.add_argument("--datei", help="Zieldatei (Standard: aggregiert_JJJJ-kwWW_infoev.csv)")
    export.add_argument("--context", default="hrt1")
    export.add_argument("--system-id", default="hrt2")
    export.add_argument("--source", default="ev_report")

    args = parser.parse_args(argv)
    if args.command == "init-db":
        return _cmd_init_db()
    if args.command == "collect":
        return _cmd_collect()
    if args.command == "serve":
        return _cmd_serve(args.host, args.port)
    if args.command == "hash-password":
        return _cmd_hash_password()
    if args.command == "selfcheck":
        return _cmd_selfcheck(args.since, args.wait)
    if args.command == "compare-week":
        return _cmd_compare_week(args.path, SourceKey(args.context, args.system_id, args.source))
    if args.command == "export-week":
        return _cmd_export_week(args.woche, args.datei, SourceKey(args.context, args.system_id, args.source))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
