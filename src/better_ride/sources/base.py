"""The common adapter interface every data source implements.

Adding a source (ev_report, rtcockpit, GTFS-RT, VDV/Mobilithek, local RBL)
means adding one module with a :class:`Source` subclass and registering it.
Nothing else in the tool changes: the collector polls ``fetch()`` and hands
the normalized :class:`~better_ride.model.FetchResult` to the KPI layer.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod

from better_ride.model import FetchResult, SourceKey


class SourceError(RuntimeError):
    """Raised when a source cannot deliver a usable snapshot.

    The collector records the failure (so the 15-minute bucket stays a gap
    instead of being silently filled) and continues with the other sources.
    """


# Query strings of URLs can carry keys (HAPI accessId, ev_report token).
_URL_QUERY_RE = re.compile(r"(https?://[^\s?'\"]+)\?[^\s'\"]*")
_KEY_PARAM_RE = re.compile(r"((?:accessId|token|key|password)=)[^&\s'\"]+", re.IGNORECASE)

ERROR_TEXT_MAX = 300


def safe_error_text(exc: BaseException) -> str:
    """Text of an unexpected error that is safe to log and store.

    First line only, URL query strings and key-like parameters hidden, cut to
    ``ERROR_TEXT_MAX`` characters.
    """
    first_line = (str(exc).splitlines() or [""])[0]
    text = _KEY_PARAM_RE.sub(r"\1***", _URL_QUERY_RE.sub(r"\1?***", first_line))
    message = f"unexpected {type(exc).__name__}: {text}" if text else f"unexpected {type(exc).__name__}"
    return message[:ERROR_TEXT_MAX]


class Source(ABC):
    """A single data source bound to one diagnostic context + collector room."""

    #: short machine name, e.g. "hapi"; used as the ``source`` dimension.
    name: str

    def __init__(self, key: SourceKey, *, enabled: bool = True) -> None:
        self.key = key
        self.enabled = enabled

    @abstractmethod
    def fetch(self) -> FetchResult:
        """Fetch one snapshot. Raise :class:`SourceError` on any failure."""

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return f"<{type(self).__name__} {self.key.context}/{self.key.system_id}/{self.key.source}>"
