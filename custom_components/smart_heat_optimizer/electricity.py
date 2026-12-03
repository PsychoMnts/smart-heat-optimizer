"""Learn and predict electrical input for the shared heat source."""

from dataclasses import dataclass
from math import isfinite, sqrt

from .const import SLOT_SECONDS
from .model import Sample, clamp


def load_features(
    base_kw: float,
    outside: float,
    rooms: tuple[float, ...],
    targets: tuple[float, ...],
    warming: float,
    demand: float,
) -> tuple[float, ...]:
    """Use the same bounded inputs for historical and counterfactual loads."""
    mean_room = sum(rooms) / len(rooms)
    gap = max(target - room for target, room in zip(targets, rooms, strict=True))
    return (
        1.0,
        base_kw,
        base_kw * clamp((7 - outside) / 15, -1, 2),
        demand * clamp((mean_room - outside) / 25, 0, 3),
        demand * clamp(gap, -0.5, 3),
        demand * clamp(warming, -2, 4),
    )


@dataclass(frozen=True, slots=True)
class ElectricityModel:
    coefficients: tuple[float, ...]
    samples: int
    rmse_kw: float
    aux_ratio: float | None = None

    @classmethod
    def load(cls, data: dict) -> "ElectricityModel":
        model = cls(
            tuple(data["coefficients"]),
            data["samples"],
            data["rmse_kw"],
            data.get("aux_ratio"),
        )
        if (
            len(model.coefficients) != 6
            or not all(isfinite(x) and abs(x) <= 100 for x in model.coefficients)
            or model.samples < 48
            or not isfinite(model.rmse_kw)
            or model.rmse_kw < 0
            or (model.aux_ratio is not None and not 0 <= model.aux_ratio <= 3)
        ):
            raise ValueError("Invalid electricity model")
        return model

    def predict(self, features: tuple[float, ...], limit: float) -> float:
        """Bound extrapolation and preserve the learned standby load."""
        output = sum(
            weight * value
            for weight, value in zip(self.coefficients, features, strict=True)
        )
        return clamp(output, 0, limit)


def estimate_kw(
    model: ElectricityModel | None,
    limit: float,
    base_kw: float,
    outside: float,
    rooms: tuple[float, ...],
    targets: tuple[float, ...],
    warming: float,
    demand: float,
) -> float:
    """Evaluate the same electrical forecast in planning and diagnostics."""
    if model is None:
        return base_kw
    return model.predict(
        load_features(base_kw, outside, rooms, targets, warming, demand), limit
    )


def fit_electricity(
    rows: list[tuple[tuple[float, ...], float]],
    previous: ElectricityModel | None,
    limit: float,
) -> ElectricityModel | None:
    """Fit regularized coefficients and retain improvements on recent held-out data."""
    if len(rows) < 48:
        return previous
    split = len(rows) * 3 // 4
    training, test = rows[:split], rows[split:]
    if max(y for _, y in training) - min(y for _, y in training) < 0.15:
        return previous
    prior = (0.0, 1.0, 0.0, 0.0, 0.0, 0.0)
    weights = list(prior)
    residual = [y - x[1] for x, y in training]
    for _ in range(24):
        for i in range(len(weights)):
            penalty = (0.02 if i < 2 else 0.14) * len(training)
            delta = (
                sum(
                    x[i] * error
                    for (x, _), error in zip(training, residual, strict=True)
                )
                - penalty * (weights[i] - prior[i])
            ) / (sum(x[i] ** 2 for x, _ in training) + penalty)
            weights[i] += delta
            residual = [
                error - delta * x[i]
                for (x, _), error in zip(training, residual, strict=True)
            ]

    def error(model: ElectricityModel) -> float:
        return sqrt(
            sum((model.predict(x, limit) - y) ** 2 for x, y in test) / len(test)
        )

    candidate = ElectricityModel(tuple(weights), len(rows), 0.0)
    baseline = ElectricityModel(prior, len(rows), 0.0)
    rmse = error(candidate)
    if (previous is not None and error(previous) <= rmse) or rmse >= error(
        baseline
    ) * 0.99:
        return previous
    return ElectricityModel(
        candidate.coefficients,
        len(rows),
        rmse,
        previous.aux_ratio if previous else None,
    )


def fit_auxiliary_ratio(
    rows: list[tuple[float, float]], previous: float | None
) -> float | None:
    """Calibrate auxiliary power using disjoint fitting and validation intervals."""
    if len(rows) < 12:
        return previous
    split = len(rows) * 3 // 4
    training, test = rows[:split], rows[split:]
    scale = sum(expected**2 for expected, _ in training)
    if scale < 0.1:
        return previous
    candidate = clamp(
        sum(expected * actual for expected, actual in training) / scale, 0, 3
    )

    def error(ratio: float) -> float:
        return sum((expected * ratio - actual) ** 2 for expected, actual in test)

    default = 1.0 if previous is None else previous
    return candidate if error(candidate) + 1e-6 < error(default) else previous


def heating_rate(previous: Sample, current: Sample) -> float:
    """Average measured indoor change in Celsius per hour."""
    if current.timestamp - previous.timestamp != SLOT_SECONDS:
        return 0.0
    return (
        (sum(current.rooms) - sum(previous.rooms))
        * 3600
        / SLOT_SECONDS
        / len(current.rooms)
    )
