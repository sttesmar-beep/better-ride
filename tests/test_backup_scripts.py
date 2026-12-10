"""tools/backup.sh and tools/restore-check.sh against a real Postgres.

Dumps the *throwaway* test database (``BETTER_RIDE_TEST_DATABASE_URL``) with the
real pg_dump and restores it with the real pg_restore into a separate check
database. rsync is replaced by a stub that copies locally (or fails on demand).
Never touches system paths: every directory, the lock and the env file live in
``tmp_path``.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from better_ride.blacklist import BlacklistRule
from better_ride.db import Store
from better_ride.model import SourceKey, TripDayRecord

ROOT = Path(__file__).resolve().parent.parent
BACKUP = ROOT / "tools" / "backup.sh"
RESTORE_CHECK = ROOT / "tools" / "restore-check.sh"
DB_URL = os.environ.get("BETTER_RIDE_TEST_DATABASE_URL")
TOOLS = ("bash", "flock", "sha256sum", "pg_dump", "pg_restore", "psql", "createdb", "dropdb")

pytestmark = [
    pytest.mark.skipif(not DB_URL, reason="BETTER_RIDE_TEST_DATABASE_URL nicht gesetzt"),
    pytest.mark.skipif(not all(shutil.which(t) for t in TOOLS), reason="Postgres-Werkzeuge fehlen"),
]

KEY = SourceKey("hrt1", "hrt2", "ev_report")
CHECK_DB = "br_restore_check_test"

# Copies the listed files into the last argument (a local folder); options are ignored.
RSYNC_STUB = """#!/usr/bin/env bash
echo "rsync $*" >> "$CALLS"
if [ -n "${RSYNC_FAIL:-}" ]; then exit 23; fi
files=(); skip=0
for a in "$@"; do
  if [ "$skip" = 1 ]; then skip=0; continue; fi
  case "$a" in -e) skip=1 ;; -*) ;; *) files+=("$a") ;; esac
done
dest="${files[-1]}"; unset 'files[-1]'
cp -- "${files[@]}" "$dest"
"""


def _pg_env(url: str) -> dict[str, str]:
    parts = urlsplit(url)
    env = {"PGHOST": parts.hostname or "localhost", "PGPORT": str(parts.port or 5432)}
    if parts.username:
        env["PGUSER"] = unquote(parts.username)
    if parts.password:
        env["PGPASSWORD"] = unquote(parts.password)
    return env


@dataclass
class Env:
    tmp: Path
    backups: Path
    remote: Path
    env_file: Path
    calls: Path
    env: dict[str, str]

    def backup(self, **extra: str) -> subprocess.CompletedProcess[str]:
        return _run(BACKUP, [], self.env | extra)

    def check(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return _run(RESTORE_CHECK, list(args), self.env | extra)

    def dumps(self, folder: Path | None = None) -> list[str]:
        return sorted(p.name for p in (folder or self.backups).glob("better_ride-*.dump"))

    def status(self) -> str:
        return (self.backups / "STATUS").read_text(encoding="utf-8")


def _run(script: Path, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), *args], env=env, capture_output=True, text=True, timeout=120, check=False
    )


def _psql(env: dict[str, str], sql: str, db: str = "postgres") -> str:
    return subprocess.run(
        ["psql", "-X", "-qAt", "-d", db, "-c", sql], env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


def _major(version_text: str) -> int:
    match = re.search(r"(\d+)(?:\.\d+)?", version_text)
    assert match, version_text
    return int(match.group(1))


def _require_matching_versions(env: dict[str, str]) -> None:
    """A newer pg_dump writes settings an older server rejects on restore (seen on
    the CI runner with Ubuntu 26.04 vs. postgres:16). On the server both come from one
    installation; restore-check would report a mismatch there."""
    client = _major(subprocess.run(["pg_dump", "--version"], capture_output=True, text=True).stdout)
    server = int(_psql(env, "SHOW server_version_num")) // 10000
    if client != server:
        pytest.skip(f"pg_dump {client} und Server {server} haben verschiedene Hauptversionen")


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    assert DB_URL is not None
    store = Store(DB_URL)
    store.open()
    store.init_schema()
    with store._pool.connection() as conn:
        conn.execute(
            "TRUNCATE kpi_snapshot, fetch_run, trip_day, operator_blacklist, blacklist_rule, itcs_source"
        )
        conn.commit()
    at = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)
    store.record_fetch(KEY, observed_at=at, ok=True, row_count=2)
    store.upsert_trip_days(
        KEY,
        [
            TripDayRecord(
                service_day=date(2026, 12, 9),
                journey_key=f"{i}#SRC",
                fid=f"{i}#SRC",
                line="Bus 'X' %_;",
                product="Bus",
                quelle="SRC",
                info_ev="",
                op_short="T",
                op_full='Test "Ö" GmbH',
                first_stop_no="1",
                first_stop_name="A",
                first_departure="15:00",
                last_stop_no="2",
                last_stop_name="B",
                last_arrival="16:00",
                is_extra=False,
                has_vdv=True,
                min_delay=i,
                max_delay=i,
            )
            for i in range(3)
        ],
        observed_at=at,
    )
    store.blacklist_add_rule(BlacklistRule("Fremd AG", "Bus E*", "außerhalb"))
    store.itcs_source_exclude("95", "Test-ITCS")
    store.close()

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "rsync").write_text(RSYNC_STUB, encoding="utf-8")
    (stubs / "rsync").chmod(0o755)
    remote = tmp_path / "remote"
    remote.mkdir()
    env_file = tmp_path / "better-ride.env"
    env_file.write_text(f'BACKUP_REMOTE="{remote}"\n', encoding="utf-8")
    base = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG")}
    script_env = (
        base
        | _pg_env(DB_URL)
        | {
            "ENV_FILE": str(env_file),
            "DB_NAME": DB_URL,  # pg_dump --dbname accepts a connection URL
            "BACKUP_DIR": str(tmp_path / "backups"),
            "LOG_DIR": str(tmp_path / "logs"),
            "LOCK_FILE": str(tmp_path / "backup.lock"),
            "PG_AS": "",
            "RSYNC": str(stubs / "rsync"),
            "CALLS": str(tmp_path / "calls.txt"),
            "CHECK_DB": CHECK_DB,
        }
    )
    yield Env(tmp_path, tmp_path / "backups", remote, env_file, tmp_path / "calls.txt", script_env)


def test_backup_copies_to_second_place_and_restores(env: Env) -> None:
    result = env.backup(STAMP="20261209-030000")
    assert result.returncode == 0, result.stdout + result.stderr
    assert env.dumps() == ["better_ride-20261209-030000.dump"]
    assert env.dumps(env.remote) == env.dumps()
    assert (env.remote / "better_ride-20261209-030000.dump.sha256").exists()
    assert env.status().startswith("ok ")
    assert "BatchMode=yes" in env.calls.read_text(encoding="utf-8")  # never waits for a password
    assert oct((env.backups / "better_ride-20261209-030000.dump").stat().st_mode & 0o777) == "0o600"


def test_backup_restores_into_check_database(env: Env) -> None:
    _require_matching_versions(env.env)
    assert env.backup(STAMP="20261209-030000").returncode == 0
    check = env.check()
    assert check.returncode == 0, check.stdout + check.stderr
    assert "Prüfsumme stimmt" in check.stdout
    assert "trip_day: 3 Zeilen" in check.stdout
    assert "blacklist_rule: 1 Zeilen" in check.stdout
    assert "itcs_source: 1 Zeilen" in check.stdout
    assert "vollständig wiederherstellen" in check.stdout
    assert _psql(env.env, f"SELECT count(*) FROM pg_database WHERE datname = '{CHECK_DB}'") == "0"
    assert _psql(env.env, "SELECT count(*) FROM trip_day", db=env.env["DB_NAME"]) == "3"  # live untouched


def test_without_second_place_backup_is_local_and_incomplete(env: Env) -> None:
    result = env.backup(BACKUP_REMOTE="")
    assert result.returncode == 2
    assert len(env.dumps()) == 1
    assert env.dumps(env.remote) == []
    assert env.status().startswith("unvollstaendig ")
    assert "Zweiter Ort nicht eingerichtet" in result.stdout


def test_failed_copy_keeps_local_backup(env: Env) -> None:
    result = env.backup(RSYNC_FAIL="1")
    assert result.returncode == 2
    assert len(env.dumps()) == 1
    assert env.status().startswith("unvollstaendig ")


def test_failed_dump_leaves_no_file(env: Env) -> None:
    result = env.backup(DB_NAME="br_gibt_es_nicht")
    assert result.returncode == 1
    assert env.dumps() == []
    assert list(env.backups.glob(".tmp-*")) == []
    assert env.status().startswith("fehler ")
    assert not env.calls.exists()  # nothing copied


def test_keeps_only_newest_backups(env: Env) -> None:
    for stamp in ("20261201-030000", "20261202-030000", "20261203-030000"):
        assert env.backup(STAMP=stamp, KEEP="2").returncode == 0
    assert env.dumps() == ["better_ride-20261202-030000.dump", "better_ride-20261203-030000.dump"]
    assert not (env.backups / "better_ride-20261201-030000.dump.sha256").exists()
    assert len(env.dumps(env.remote)) == 3  # never deletes at the second place


def test_env_file_is_read_not_executed(env: Env) -> None:
    marker = env.tmp / "ausgefuehrt"
    env.env_file.write_text(
        f"$(touch {marker})\nRMV_HAPI_ACCESS_ID=geheim\nBACKUP_REMOTE={env.remote}\n", encoding="utf-8"
    )
    result = env.backup()
    assert result.returncode == 0, result.stdout
    assert not marker.exists()
    assert "geheim" not in result.stdout + result.stderr
    assert "geheim" not in "".join(p.read_text(encoding="utf-8") for p in (env.tmp / "logs").iterdir())


def test_second_backup_waits_for_lock(env: Env) -> None:
    holder = subprocess.Popen(["flock", str(env.tmp / "backup.lock"), "sleep", "5"])
    try:
        subprocess.run(["sleep", "0.5"], check=True)
        result = env.backup()
    finally:
        holder.kill()
        holder.wait()
    assert result.returncode == 3
    assert env.dumps() == []


def test_restore_check_detects_damaged_backup(env: Env) -> None:
    assert env.backup(STAMP="20261209-030000").returncode == 0
    dump = env.backups / "better_ride-20261209-030000.dump"
    data = bytearray(dump.read_bytes())
    data[len(data) // 2] ^= 0xFF
    dump.write_bytes(bytes(data))
    result = env.check()
    assert result.returncode == 1
    assert "Prüfsumme stimmt nicht" in result.stdout

    (env.backups / "better_ride-20261209-030000.dump.sha256").unlink()
    dump.write_bytes(b"kein dump")
    result = env.check(str(dump))
    assert result.returncode == 1
    assert "Einspielen fehlgeschlagen" in result.stdout


def test_restore_check_without_backup_and_protects_live_db(env: Env) -> None:
    assert "keine Sicherung gefunden" in env.check().stdout
    result = env.check(CHECK_DB="better_ride")
    assert result.returncode == 1
    assert "restore_check" in result.stdout
