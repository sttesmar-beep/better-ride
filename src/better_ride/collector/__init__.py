"""The collector: polls sources on their cadence and writes KPI snapshots."""

from better_ride.collector.runner import Collector, poll_once

__all__ = ["Collector", "poll_once"]
