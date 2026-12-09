"""Command line entry point: ``python -m better_ride <command>``."""

from __future__ import annotations

import argparse
import getpass
import sys

from better_ride.config import load_settings
from better_ride.db import Store
from better_ride.db.store import check_connection
from better_ride.logging_setup import get_logger, setup_logging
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
    collector = Collector(store)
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

    args = parser.parse_args(argv)
    if args.command == "init-db":
        return _cmd_init_db()
    if args.command == "collect":
        return _cmd_collect()
    if args.command == "serve":
        return _cmd_serve(args.host, args.port)
    if args.command == "hash-password":
        return _cmd_hash_password()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
