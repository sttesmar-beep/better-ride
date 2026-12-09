"""Project rules pinned as tests, so they cannot be forgotten."""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "better_ride"


def test_no_bare_print_in_source() -> None:
    """Logging instead of print. CLI output lines are marked with noqa: T201."""
    offenders: list[str] = []
    for path in SRC.rglob("*.py"):
        for num, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"\bprint\(", line) and "noqa" not in line:
                offenders.append(f"{path.relative_to(SRC)}:{num}")
    assert not offenders, f"print() ohne noqa gefunden: {offenders}"


def test_no_access_id_committed() -> None:
    """The HAPI access id must never be hard-coded in the source tree."""
    uuid_re = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
    for path in SRC.rglob("*.py"):
        assert not uuid_re.search(path.read_text(encoding="utf-8")), f"UUID in {path}"
