"""The HAPI access key must never reach logs or stored error messages.

HAPI takes the key as a URL parameter, so any log line or exception text that
contains the request URL would leak it (found on the server 2026-12-09).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator

import httpx
import pytest

from better_ride.logging_setup import setup_logging
from better_ride.model import SourceKey
from better_ride.sources.base import SourceError
from better_ride.sources.hapi import HapiSource

KEY = "geheim-0000-1111-2222-schluessel"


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


def _source() -> HapiSource:
    return HapiSource(
        SourceKey("hapi", "rmv-open-data", "hapi"),
        base_url="https://www.rmv.de/hapi",
        access_id=KEY,
        stop_ext_ids=["3000010"],
    )


def test_successful_request_is_not_logged_with_key(mock_http, caplog: pytest.LogCaptureFixture) -> None:
    mock_http(lambda req: httpx.Response(200, json={"Departure": []}))
    setup_logging("INFO")
    caplog.set_level(logging.INFO)
    _source().fetch()
    assert KEY not in caplog.text


def test_http_error_message_does_not_contain_key(mock_http, caplog: pytest.LogCaptureFixture) -> None:
    mock_http(lambda req: httpx.Response(401, text="unauthorized"))
    caplog.set_level(logging.INFO)
    with pytest.raises(SourceError) as info:
        _source().fetch()
    assert KEY not in str(info.value)
    assert "401" in str(info.value)  # still useful for diagnosis
    assert KEY not in caplog.text


def test_network_error_message_does_not_contain_key(mock_http) -> None:
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"could not reach {req.url}", request=req)

    mock_http(boom)
    with pytest.raises(SourceError) as info:
        _source().fetch()
    assert KEY not in str(info.value)
    assert "accessId=***" in str(info.value)
