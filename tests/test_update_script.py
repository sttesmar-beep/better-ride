"""tools/update.sh: one command for updates with automatic rollback (decision 2026-12-09).

Runs the real script with real git in a throwaway folder. uv, systemctl, curl
and the app's Python are replaced by stubs that log their calls; a stub fails
only while the app is on the *new* commit, so the rollback really has to bring
the old commit back. Never touches system services or files.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "update.sh"

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("bash", "git", "flock")), reason="bash, git oder flock fehlt"
)

STUB = """#!/usr/bin/env bash
# Stub: logs its call; fails if FAIL_STEP matches and the app is on the new commit
# (or always, if FAIL_ALWAYS matches).
name="$(basename "$0")"
echo "$name $*" >> "$CALLS"
step="$name"
case "$name $*" in
  "uv sync"*) step=sync ;;
  "uv run"*) step=tests ;;
  *" init-db"*) step=init-db ;;
  *" selfcheck"*) step=selfcheck ;;
  "systemctl restart"*) step=restart ;;
  "curl"*) step=health ;;
esac
head="$(git -C "$APP_DIR" rev-parse HEAD)"
if [ "${FAIL_ALWAYS:-}" = "$step" ]; then exit 1; fi
if [ "${FAIL_STEP:-}" = "$step" ] && [ "$head" = "$NEW_SHA" ]; then exit 1; fi
exit 0
"""


@dataclass
class Env:
    root: Path
    app: Path
    old: str
    new: str
    calls: Path
    log_dir: Path
    lock: Path
    env: dict[str, str]

    def run(self, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPT)],
            env={**self.env, **extra},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def head(self) -> str:
        return _git(self.app, "rev-parse", "HEAD")

    def call_log(self) -> list[str]:
        return self.calls.read_text(encoding="utf-8").splitlines() if self.calls.exists() else []


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def env(tmp_path: Path) -> Env:
    git_env = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    base = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG")} | git_env

    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    app = tmp_path / "app"

    def git(cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, env=base, capture_output=True, text=True, check=True
        ).stdout.strip()

    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(work))
    (work / "app.txt").write_text("alt 'ä' ; %\n", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "alt")
    git(work, "push", "-q", "origin", "HEAD:main")
    git(tmp_path, "clone", "-q", "-b", "main", str(origin), str(app))
    old = git(app, "rev-parse", "HEAD")
    (work / "app.txt").write_text("neu\n", encoding="utf-8")
    git(work, "commit", "-q", "-am", "neu")
    git(work, "push", "-q", "origin", "HEAD:main")
    new = git(work, "rev-parse", "HEAD")

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name in ("uv", "systemctl", "curl", "python"):
        stub = stubs / name
        stub.write_text(STUB, encoding="utf-8")
        stub.chmod(0o755)

    calls = tmp_path / "calls.txt"
    log_dir = tmp_path / "logs"
    lock = tmp_path / "update.lock"
    script_env = base | {
        "APP_DIR": str(app),
        "NEW_SHA": new,
        "CALLS": str(calls),
        "LOG_DIR": str(log_dir),
        "LOCK_FILE": str(lock),
        "RUN_AS": "",
        "APP_RUN": "",
        "UV": str(stubs / "uv"),
        "SYSTEMCTL": str(stubs / "systemctl"),
        "CURL": str(stubs / "curl"),
        "PYTHON": str(stubs / "python"),
        "HEALTH_SLEEP": "0",
        "CHECK_WAIT_SECONDS": "1",
    }
    return Env(tmp_path, app, old, new, calls, log_dir, lock, script_env)


def test_successful_update(env: Env) -> None:
    result = env.run()
    assert result.returncode == 0, result.stdout
    assert env.head() == env.new
    steps = [line.split()[0] + " " + line.split()[1] for line in env.call_log()]
    assert steps == [
        "uv sync",
        "uv run",
        "python -m",  # init-db
        "systemctl restart",
        "curl -fsS",
        "python -m",  # selfcheck
    ]
    assert "init-db" in env.call_log()[2]
    assert "selfcheck --since" in env.call_log()[5]
    assert "Fertig" in result.stdout
    (log,) = env.log_dir.glob("update-*.log")
    assert "Fertig" in log.read_text(encoding="utf-8")


def test_nothing_to_do(env: Env) -> None:
    assert env.run().returncode == 0
    env.calls.unlink()
    result = env.run()
    assert result.returncode == 0
    assert "Kein neuer Stand" in result.stdout
    assert env.call_log() == []  # no restart


@pytest.mark.parametrize("step", ["sync", "tests", "init-db", "restart", "health", "selfcheck"])
def test_failure_rolls_back(env: Env, step: str) -> None:
    result = env.run(FAIL_STEP=step)
    assert result.returncode == 1, result.stdout
    assert env.head() == env.old
    assert "Rücksprung erfolgreich" in result.stdout
    assert env.call_log()[-2] == "systemctl restart better-ride-web better-ride-collector"


def test_failed_rollback_is_an_emergency(env: Env) -> None:
    result = env.run(FAIL_ALWAYS="health")
    assert result.returncode == 2
    assert "ERNSTFALL" in result.stdout
    assert env.head() == env.old  # code is back even though the service is not healthy


def test_local_changes_stop_the_update(env: Env) -> None:
    (env.app / "app.txt").write_text("von Hand geändert\n", encoding="utf-8")
    result = env.run()
    assert result.returncode == 3
    assert "lokale Änderungen" in result.stdout
    assert env.head() == env.old
    assert env.call_log() == []


def test_second_update_is_locked(env: Env) -> None:
    holder = subprocess.Popen(["flock", str(env.lock), "sleep", "5"])
    try:
        for _ in range(50):  # wait until the lock is taken
            if subprocess.run(["flock", "-n", str(env.lock), "true"], check=False).returncode != 0:
                break
            subprocess.run(["sleep", "0.05"], check=False)
        result = env.run()
    finally:
        holder.kill()
        holder.wait()
    assert result.returncode == 3
    assert "läuft bereits" in result.stdout
    assert env.head() == env.old


def test_old_logs_are_pruned(env: Env) -> None:
    env.log_dir.mkdir()
    for i in range(5):
        old_log = env.log_dir / f"update-2026010{i}-000000.log"
        old_log.write_text("alt\n", encoding="utf-8")
        os.utime(old_log, (1_700_000_000 + i, 1_700_000_000 + i))
    assert env.run(KEEP_LOGS="2").returncode == 0
    assert len(list(env.log_dir.glob("update-*.log"))) == 2


def test_hints_when_root_scripts_or_timers_changed(env: Env) -> None:
    work = env.root / "work"
    git_env = {k: v for k, v in env.env.items() if k.startswith("GIT_") or k in ("PATH", "HOME")}

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=work, env=git_env, capture_output=True, text=True, check=True
        ).stdout.strip()

    (work / "tools").mkdir()
    (work / "tools" / "backup.sh").write_text("neu\n", encoding="utf-8")
    (work / "deploy" / "systemd").mkdir(parents=True)
    (work / "deploy" / "systemd" / "better-ride-backup.timer").write_text("neu\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "Sicherung")
    git("push", "-q", "origin", "HEAD:main")
    new = git("rev-parse", "HEAD")
    result = env.run(NEW_SHA=new)
    assert result.returncode == 0, result.stdout
    assert "better-ride-backup" in result.stdout
    assert "/usr/local/sbin/better-ride-backup" in result.stdout
    assert "daemon-reload" in result.stdout
    assert "/usr/local/sbin/better-ride-update" not in result.stdout  # update.sh unchanged


def test_no_install_hint_without_such_changes(env: Env) -> None:
    result = env.run()
    assert "HINWEIS" not in result.stdout
