"""The HAPI access key must never reach logs or stored error messages.

HAPI takes the key as a URL parameter, so any log line or exception text that
contains the request URL would leak it (found on the server 2026-12-09).
"""

from __future__ import annotations

import logging

import httpx
import pytest

from better_ride.logging_setup import setup_logging
from better_ride.model import SourceKey
from better_ride.sources.base import SourceError
from better_ride.sources.hapi import HapiSource

KEY = "geheim-0000-1111-2222-schluessel"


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


def test_safe_error_text_hides_url_queries_and_keys() -> None:
    from better_ride.sources.base import safe_error_text

    text = safe_error_text(
        RuntimeError("GET https://intern.invalid/ev_report?user=a&token=geheim-ev failed; accessId=geheim-2")
    )
    assert "geheim" not in text
    assert text.startswith("unexpected RuntimeError: GET https://intern.invalid/ev_report?***")
