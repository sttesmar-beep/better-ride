"""German display labels for the machine metric names. UI language lives here."""

from __future__ import annotations

from better_ride.kpi import Metric

METRIC_LABELS: dict[Metric, str] = {
    Metric.VISIBLE_TRIPS: "Sichtbare Fahrten",
    Metric.WITH_OPERATOR_DATA: "Fahrten mit Betreiberdaten",
    Metric.WITHOUT_PREDICTION: "Ohne Prognose",
    Metric.NEVER_PREDICTED: "Bisher nie mit Prognose",
    Metric.WITHOUT_VDV: "Ohne VDV/RT-Kennung (Soll)",
    Metric.DELAY_GE_HIGH: "Verspätung ≥ 10 min",
    Metric.DELAY_GE_SEVERE: "Verspätung ≥ 30 min",
    Metric.EXTRA_TRIPS: "Zusatzfahrten",
    Metric.DUPLICATE_TRIPS: "Doppelfahrten",
    Metric.MANDATORY_TRIPS: "Verpflichtende Fahrten",
}


def label_for(metric: Metric | str) -> str:
    """German label for a metric; falls back to the raw name if unknown."""
    if isinstance(metric, str):
        try:
            metric = Metric(metric)
        except ValueError:
            return metric
    return METRIC_LABELS.get(metric, str(metric))
