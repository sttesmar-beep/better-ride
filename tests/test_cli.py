"""CLI behaviour that matters on the server."""

from __future__ import annotations

import logging
import time

import pytest

from better_ride.cli import main
from better_ride.config import ENV_FILE_VAR


def test_init_db_fails_fast_with_clear_message(monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    # Port 1 on localhost: nothing listens there -> connection refused at once.
    # Before the fix, init-db retried for 30 s and ended in a PoolTimeout traceback.
    monkeypatch.delenv(ENV_FILE_VAR, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://better_ride:sehr-geheim@127.0.0.1:1/better_ride")
    caplog.set_level(logging.INFO)
    started = time.monotonic()
    rc = main(["init-db"])
    elapsed = time.monotonic() - started
    assert rc == 1
    assert elapsed < 10
    assert "Datenbank nicht erreichbar" in caplog.text
    assert "sehr-geheim" not in caplog.text  # the password never reaches the log
