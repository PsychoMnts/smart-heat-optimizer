"""Matched forecasts and observations, without extrapolating across gaps."""

from collections import defaultdict
from math import sqrt


def metrics(values: list[tuple[float, float]], *, percentage: bool = False) -> dict:
    """Return scores where signed errors are forecast minus observation."""
    if not values:
        return {"count": 0, "mae": None, "rmse": None, "bias": None, "percent": None}
    errors = [predicted - actual for predicted, actual in values]
    count = len(errors)
    total = sum(actual for _, actual in values)
    return {
        "count": count,
        "mae": round(sum(map(abs, errors)) / count, 4),
        "rmse": round(sqrt(sum(error * error for error in errors) / count), 4),
        "bias": round(sum(errors) / count, 4),
        "percent": round(100 * sum(errors) / abs(total), 2)
        if percentage and abs(total) >= 0.001
        else None,
    }


def validate(rows: list[dict], *, applied_only: bool = False) -> dict:
    """Evaluate matched points, optionally restricted to implemented setpoints."""
    rooms = defaultdict(list)
    energy = []
    cost = []
    for row in rows:
        if applied_only and (
            not row["pred_targets"]
            or row["pred_targets"].keys() != row["actual_targets"].keys()
            or any(
                abs(value - row["actual_targets"][zone]) >= 0.1
                for zone, value in row["pred_targets"].items()
            )
        ):
            continue
        for zone, predicted in row["pred_rooms"].items():
            if zone in row["actual_rooms"]:
                rooms[zone].append((predicted, row["actual_rooms"][zone]))
        for metric, series in (("energy", energy), ("cost", cost)):
            predicted, actual = row[f"pred_{metric}"], row[f"actual_{metric}"]
            if predicted is not None and actual is not None:
                series.append((predicted, actual))
    return {
        "temperature": {zone: metrics(points) for zone, points in rooms.items()},
        "energy": metrics(energy, percentage=True),
        "cost": metrics(cost, percentage=True),
    }


def needs_refit(scores: dict) -> bool:
    """Trigger the existing held-out refit only for sustained, matched errors."""
    energy = scores["energy"]
    return any(
        zone["count"] >= 16 and (zone["mae"] > 0.6 or abs(zone["bias"]) > 0.35)
        for zone in scores["temperature"].values()
    ) or (
        energy["count"] >= 16
        and energy["mae"] > 0.12
        and energy["percent"] is not None
        and abs(energy["percent"]) > 15
    )


def validation_days(rows: list[dict]) -> list[dict]:
    """Summarize immutable reference errors per calendar day for graphs."""
    days = defaultdict(list)
    for row in rows:
        days[row["day"]].append(row)
    return [
        {"start_ms": batch[0]["start_ms"], **validate(batch)} for batch in days.values()
    ]
