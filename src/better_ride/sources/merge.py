"""Count each journey once within one source snapshot.

Used by every adapter that can see the same journey more than once: HAPI
(one journey at several watched stops) and ev_report (one FID in several
rows). Rules: decision 2026-12-09 in docs/entscheidungen.md.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from better_ride.model import Trip


def _merge_pair(a: Trip, b: Trip) -> Trip:
    """Combine two observations of the same journey (rules: decision 2026-12-09)."""
    delays = [d for d in (a.delay_minutes, b.delay_minutes) if d is not None]
    return replace(
        a,
        has_operator_data=a.has_operator_data or b.has_operator_data,
        has_vdv=a.has_vdv or b.has_vdv,
        has_prediction=a.has_prediction or b.has_prediction,
        delay_minutes=max(delays) if delays else None,
        ever_predicted=a.ever_predicted or b.ever_predicted,
        is_extra=a.is_extra or b.is_extra,
        is_mandatory=a.is_mandatory or b.is_mandatory,
    )


def merge_journeys(trips: Sequence[Trip]) -> list[Trip]:
    """Count each journey once within one snapshot.

    Observations sharing the same anchor are merged: the journey has a
    prediction if any stop has realtime, and its delay is the highest one seen.
    Trips without an anchor are kept as they are (never merged). The result
    keeps the order of first appearance, so it is deterministic.
    """
    merged: dict[str, Trip] = {}
    result: list[Trip | str] = []
    for trip in trips:
        anchor = trip.journey_ref
        if anchor is None:
            result.append(trip)
        elif anchor in merged:
            merged[anchor] = _merge_pair(merged[anchor], trip)
        else:
            merged[anchor] = trip
            result.append(anchor)
    return [merged[item] if isinstance(item, str) else item for item in result]
