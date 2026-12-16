"""Adaptive 1-km/h peak search for BridgeTool.

The module is solver-agnostic: the controller supplies an ``evaluate(speed)``
callback that returns a result row.  A direction is followed while the chosen
response strictly increases.  The first lower value terminates that direction.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Callable


@dataclass(frozen=True)
class AdaptiveSearchResult:
    metric_key: str
    seed_speed_kmh: float
    peak_speed_kmh: float
    peak_value: float
    evaluated_speeds: tuple[float, ...]
    left_stop_speed_kmh: float | None
    right_stop_speed_kmh: float | None
    missing_speeds_kmh: tuple[float, ...] = ()


def finite_value(value) -> float | None:
    """An absent/invalid response is not a physical zero."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def required_metric(row: dict, key: str) -> float:
    value = finite_value(row.get(key))
    if value is None:
        raise ValueError(f"Ergebnis fehlt: {key} bei {row.get('speed_kmh', '?')} km/h. RST/Ergebniszusammenfassung prüfen.")
    return value


def adaptive_peak_search(
    seed_row: dict,
    *,
    metric_key: str,
    evaluate: Callable[[float], dict],
    minimum_speed_kmh: float,
    maximum_speed_kmh: float,
    step_kmh: float = 1.0,
    allow_missing: bool = False,
) -> AdaptiveSearchResult:
    """Search both sides of a local seed peak with the requested speed step.

    Starting from ``seed_row`` the left and right sides are independent.  A
    side continues only while the response increases.  The first lower value
    is still part of the calculated dataset but ends that direction.
    """
    step = float(step_kmh)
    if step <= 0:
        raise ValueError("step_kmh muss positiv sein")
    low, high = sorted((float(minimum_speed_kmh), float(maximum_speed_kmh)))
    seed_speed = float(seed_row["speed_kmh"])
    seed_value = required_metric(seed_row, metric_key)
    if not (low <= seed_speed <= high):
        raise ValueError("Startgeschwindigkeit außerhalb des Suchbereichs")

    evaluated: dict[float, dict] = {seed_speed: seed_row}
    stop_speeds: dict[int, float | None] = {-1: None, 1: None}
    missing_speeds: list[float] = []

    for direction in (-1, 1):
        current_speed = seed_speed
        previous_value = seed_value
        while True:
            next_speed = round(current_speed + direction * step, 9)
            if next_speed < low - 1e-9 or next_speed > high + 1e-9:
                break

            row = evaluate(next_speed)
            evaluated[next_speed] = row
            value = finite_value(row.get(metric_key))
            if value is None:
                if not allow_missing:
                    required_metric(row, metric_key)
                missing_speeds.append(next_speed)
                # A missing optional response is not a decrease or a peak.
                # Do not search blindly beyond the gap; the other direction
                # and the other response quantities remain independently valid.
                break

            # User-requested rule: as long as the response grows, keep going;
            # the first decrease ends this direction. Equality is not a decrease.
            if value < previous_value:
                stop_speeds[direction] = next_speed
                break

            previous_value = value
            current_speed = next_speed

    peak_row = max(
        (row for row in evaluated.values() if finite_value(row.get(metric_key)) is not None),
        key=lambda row: required_metric(row, metric_key),
    )
    return AdaptiveSearchResult(
        metric_key=metric_key,
        seed_speed_kmh=seed_speed,
        peak_speed_kmh=float(peak_row["speed_kmh"]),
        peak_value=required_metric(peak_row, metric_key),
        evaluated_speeds=tuple(sorted(evaluated)),
        left_stop_speed_kmh=stop_speeds[-1],
        right_stop_speed_kmh=stop_speeds[1],
        missing_speeds_kmh=tuple(sorted(missing_speeds)),
    )
