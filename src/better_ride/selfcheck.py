"""Check with real data after an update (``better_ride selfcheck``).

Used by ``tools/update.sh`` after the restart: every enabled source must have
polled again since the restart. Decision 2026-12-09:

* schema incomplete -> fail (``init-db`` missing)
* a poll failed with an unexpected error -> fail (bug in the new version)
* a poll failed with a source error (external outage) -> warning only
* no source succeeded at all -> fail
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import datetime

from better_ride.db import Store
from better_ride.logging_setup import get_logger
from better_ride.model import SourceKey

log = get_logger(__name__)

UNEXPECTED_PREFIX = "unexpected "


def _evaluate(store: Store, keys: Sequence[SourceKey], since: datetime) -> tuple[bool | None, str]:
    """(verdict, reason); verdict ``None`` means "not decided yet, keep waiting"."""
    runs = store.latest_runs_since(since)
    for key in keys:
        run = runs.get(key)
        if run is not None and not run["ok"] and str(run["error"] or "").startswith(UNEXPECTED_PREFIX):
            return False, f"{key.source}: {run['error']}"
    waiting = [key.source for key in keys if key not in runs]
    if waiting:
        return None, f"noch kein Abruf seit dem Neustart: {', '.join(waiting)}"
    for key in keys:
        if not runs[key]["ok"]:
            log.warning("selfcheck: %s gestört (extern): %s", key.source, runs[key]["error"])
    if not any(runs[key]["ok"] for key in keys):
        return False, "keine Quelle erfolgreich abgerufen"
    return True, "alle aktiven Quellen haben seit dem Neustart abgerufen"


def run_selfcheck(
    store: Store,
    keys: Sequence[SourceKey],
    *,
    since: datetime,
    wait_seconds: float,
    poll_seconds: float = 5.0,
) -> bool:
    """Wait up to ``wait_seconds`` for a verdict. Returns whether the check passed."""
    missing = store.missing_tables()
    if missing:
        log.error("selfcheck: Schema unvollständig (fehlt: %s)", ", ".join(missing))
        return False
    if not keys:
        log.error("selfcheck: keine aktive Quelle konfiguriert")
        return False
    deadline = time.monotonic() + wait_seconds
    while True:
        verdict, reason = _evaluate(store, keys, since)
        if verdict is not None or time.monotonic() >= deadline:
            ok = bool(verdict)
            (log.info if ok else log.error)("selfcheck %s: %s", "ok" if ok else "FEHLER", reason)
            return ok
        time.sleep(poll_seconds)
