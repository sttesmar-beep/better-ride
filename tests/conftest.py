"""Shared test fixtures."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import httpx
import pytest


@pytest.fixture
def mock_http(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[Callable[[httpx.Request], httpx.Response]], None]]:
    """Route every httpx.Client through a MockTransport with the given handler."""
    original = httpx.Client.__init__

    def install(handler: Callable[[httpx.Request], httpx.Response]) -> None:
        def patched(self: httpx.Client, *args: object, **kwargs: object) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            original(self, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(httpx.Client, "__init__", patched)

    yield install
