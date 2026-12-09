"""German display labels for the machine metric names. UI language lives here."""

from __future__ import annotations

from datetime import date

from better_ride.kpi import DuplicateKind, Metric, RblCategory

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


# Categories of the RBL evaluation, in display order (best first).
CATEGORY_LABELS: dict[RblCategory, str] = {
    RblCategory.BOTH_VALUES: "Vollständige Prognose",
    RblCategory.ONE_VALUE: "Unvollständige Prognose",
    RblCategory.VDV_WITHOUT_PREDICTION: "VDV ohne Prognose",
    RblCategory.WITHOUT_VDV: "Ohne VDV-Ist-Daten",
    RblCategory.NOT_RATEABLE: "Nicht bewertbar",
}

# Journeys without operator data (extra trips, long distance), as in rbl-auswertung.
NO_OPERATOR_LABEL = "(Ohne Betreiber / Fernverkehr)"

# Shown instead of a share when there is no basis (operator delivered nothing).
NOT_RATEABLE_SHORT = "n. b."

_WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")


def format_pct(value: float | None, *, digits: int = 1) -> str:
    """German percent, e.g. ``62,5 %``; ``n. b.`` for ``None``."""
    if value is None:
        return NOT_RATEABLE_SHORT
    return f"{100 * value:.{digits}f} %".replace(".", ",")


def format_day(day: date) -> str:
    """``Mi 09.12.2026``."""
    return f"{_WEEKDAYS[day.weekday()]} {day.strftime('%d.%m.%Y')}"


def operator_label(operator: str | None) -> str:
    return operator if operator else NO_OPERATOR_LABEL


DUPLICATE_LABELS: dict[DuplicateKind, str] = {
    DuplicateKind.SCHEDULED_AND_EXTRA: "Soll + Zusatz",
    DuplicateKind.DOUBLE_DELIVERY: "Doppellieferung",
}

# Data quality of the day memory: missing fields, in display order.
QUALITY_LABELS: dict[str, str] = {
    "no_line": "Ohne Linie",
    "no_operator": "Ohne Betreiber",
    "no_fid": "Ohne FID (keine VDV-Kennung)",
    "vdv_without_source": "VDV ohne ITCS/RBL-Quelle",
    "no_stops": "Ohne Start- oder Zielhalt",
}
