"""The common adapter interface every data source implements.

Adding a source (ev_report, rtcockpit, GTFS-RT, VDV/Mobilithek, local RBL)
means adding one module with a :class:`Source` subclass and registering it.
Nothing else in the tool changes: the collector polls ``fetch()`` and hands
the normalized :class:`~better_ride.model.FetchResult` to the KPI layer.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from better_ride.model import FetchResult, SourceKey


class SourceError(RuntimeError):
    """Raised when a source cannot deliver a usable snapshot.

    The collector records the failure (so the 15-minute bucket stays a gap
    instead of being silently filled) and continues with the other sources.
    """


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
