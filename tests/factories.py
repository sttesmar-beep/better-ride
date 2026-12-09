"""Deterministic, deliberately nasty test data generators."""

from __future__ import annotations

import random
from datetime import UTC, datetime

from better_ride.model import Trip

# Deliberately mean line names: special chars, quotes, umlauts, empty.
NASTY_LINES = ["Bus 10", "Tram 15", "", "RB'; DROP", 'S\t"8"', "Bus %_;", "ICE Ü", "Bus 101"]


def make_trip(
    *,
    line: str = "Bus 1",
    has_vdv: bool = True,
    has_prediction: bool = True,
    delay_minutes: int | None = 0,
    ever_predicted: bool = True,
    is_extra: bool = False,
    is_mandatory: bool = False,
    journey_ref: str | None = "fid-1",
    schedule_key: str | None = None,
    has_operator_data: bool = True,
) -> Trip:
    return Trip(
        source_id="1",
        journey_ref=journey_ref,
        line=line,
        schedule_key=schedule_key,
        has_operator_data=has_operator_data,
        has_vdv=has_vdv,
        has_prediction=has_prediction,
        delay_minutes=delay_minutes,
        ever_predicted=ever_predicted,
        is_extra=is_extra,
        is_mandatory=is_mandatory,
        start_time="14:30",
        last_seen=datetime(2026, 12, 9, 14, 38, 14, tzinfo=UTC),
    )


def random_trips(n: int, *, seed: int = 1234) -> list[Trip]:
    """A reproducible batch of varied trips (fixed seed)."""
    rng = random.Random(seed)
    trips: list[Trip] = []
    for i in range(n):
        has_pred = rng.random() > 0.3
        trips.append(
            make_trip(
                line=rng.choice(NASTY_LINES),
                has_vdv=rng.random() > 0.2,
                has_prediction=has_pred,
                delay_minutes=rng.choice([None, 0, 5, 9, 10, 29, 30, 60, 604]) if has_pred else None,
                ever_predicted=rng.random() > 0.1,
                is_extra=rng.random() > 0.9,
                is_mandatory=rng.random() > 0.7,
                journey_ref=f"fid-{i % 7}",
            )
        )
    return trips
