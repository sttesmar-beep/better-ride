"""Source adapters. One module per data source, all behind :class:`Source`."""

from better_ride.sources.base import Source, SourceError

__all__ = ["Source", "SourceError"]
