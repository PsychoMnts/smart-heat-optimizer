"""Two-node thermal dynamics and bounded identification on recorder samples."""

from dataclasses import dataclass, replace
from itertools import pairwise
from math import exp, isfinite, sqrt

from .const import SLOT_SECONDS


def clamp(value: float, lower: float, upper: float) -> float:
    return min(upper, max(lower, value))


@dataclass(frozen=True, slots=True)
class Parameters:
    loss: float  # Outside conductance, kW/K.
    air_capacity: float  # Fast node, kWh/K.
    mass_link: float  # Air/mass conductance, kW/K.
    mass_capacity: float  # Slow node, kWh/K.
    delay: float  # Emitter response time, hours.
    gain: float = 1.0  # Calibrates estimated heat delivered to the emitter.
    coupling: tuple[float, ...] = ()
    confidence: float = 0.0
    samples: int = 0
    error: float | None = None

    @classmethod
    def load(cls, data: dict, size: int) -> "Parameters":
        """Validate stored parameters before using them in control."""
        model = cls(**{**data, "coupling": tuple(data["coupling"])})
        for name, low, high in FIT_BOUNDS:
            value = getattr(model, name)
            if not isfinite(value) or not low <= value <= high:
                raise ValueError(f"Invalid parameter {name}")
        if (
            len(model.coupling) != size
            or any(not 0 <= value <= 0.15 for value in model.coupling)
            or not 0 <= model.confidence <= 1
            or model.samples < 0
            or (model.error is not None and not 0 <= model.error < 100)
        ):
            raise ValueError("Invalid training metadata")
        return model


FIT_BOUNDS = (
    ("loss", 0.008, 1.0),
    ("air_capacity", 0.10, 5.0),
    ("mass_link", 0.035, 2.0),
    ("mass_capacity", 0.4, 45.0),
    ("delay", 0.035, 4.0),
    ("gain", 0.25, 2.5),
)


def prior(emitter: str, size: int) -> Parameters:
    """Supply conservative parameters before enough data are available."""
    if emitter == "floor":
        return Parameters(0.16, 0.85, 0.45, 10.0, 0.85, coupling=(0.0,) * size)
    return Parameters(0.09, 0.35, 0.18, 2.0, 0.16, coupling=(0.0,) * size)


@dataclass(frozen=True, slots=True)
class ThermalState:
    air: float
    mass: float
    emitter_kw: float = 0.0


def step(
    p: Parameters,
    state: ThermalState,
    peers: tuple[float, ...],
    outside: float,
    heat: float,
    hours: float,
) -> ThermalState:
    """Integrate the two RC nodes with stable exponential updates."""
    exchange = sum(g * t for g, t in zip(p.coupling, peers, strict=True))
    conductance = p.loss + p.mass_link + sum(p.coupling)
    heat *= p.gain
    decay = exp(-hours / p.delay)
    emitter = heat + (state.emitter_kw - heat) * decay
    mean_heat = heat + (state.emitter_kw - heat) * (1 - decay) * p.delay / hours
    equilibrium = (
        p.loss * outside + p.mass_link * state.mass + exchange + mean_heat
    ) / conductance
    air = equilibrium + (state.air - equilibrium) * exp(
        -hours * conductance / p.air_capacity
    )
    mean_air = (state.air + air) / 2
    mass = mean_air + (state.mass - mean_air) * exp(
        -hours * p.mass_link / p.mass_capacity
    )
    return ThermalState(air, mass, emitter)


@dataclass(frozen=True, slots=True)
class Sample:
    timestamp: int
    rooms: tuple[float, ...]
    outside: float
    heat: tuple[float, ...]
    observed: tuple[bool, ...]
    targets: tuple[float, ...] | None = None
    electricity_kw: float | None = None
    auxiliary_kw: float | None = None
    available: tuple[bool, ...] = ()


def observe(
    p: Parameters,
    samples: list[Sample],
    zone: int,
    now: float,
    current: float,
) -> ThermalState:
    """Replay recent observations to recover the latent mass and emitter states."""
    state = ThermalState(current, current)
    previous = None
    for sample in samples:
        if sample.available and not sample.available[zone]:
            state = ThermalState(current, current)
            previous = None
            continue
        air = sample.rooms[zone]
        if previous is None or sample.timestamp - previous.timestamp != SLOT_SECONDS:
            state = ThermalState(air, air)
        else:
            prediction = step(
                p,
                state,
                previous.rooms,
                previous.outside,
                previous.heat[zone],
                SLOT_SECONDS / 3600,
            )
            state = ThermalState(air, prediction.mass, prediction.emitter_kw)
        previous = sample
    if previous is None or not 0 <= now - previous.timestamp <= 2 * SLOT_SECONDS:
        return ThermalState(current, current)
    hours = (now - previous.timestamp) / 3600
    if hours:
        state = step(
            p, state, previous.rooms, previous.outside, previous.heat[zone], hours
        )
    return ThermalState(current, state.mass, state.emitter_kw)


def _windows(samples: list[Sample], zone: int) -> list[list[Sample]]:
    """Build disjoint forecast windows with measured heating input."""
    result = []
    block: list[Sample] = []
    for sample in samples:
        if not sample.observed[zone] or (
            block and sample.timestamp - block[-1].timestamp != SLOT_SECONDS
        ):
            block = []
        if not sample.observed[zone]:
            continue
        block.append(sample)
        if len(block) == 17:
            result.append(block)
            block = block[-5:]
    return result


def _error(p: Parameters, windows: list[list[Sample]], zone: int) -> float:
    """Evaluate free-running forecasts after a one-hour observer warm-up."""
    squared = 0.0
    count = 0
    carried = None
    carried_at = None
    for window in windows:
        initial = window[0]
        if initial.timestamp == carried_at:
            observer = carried
        else:
            observer = ThermalState(
                initial.rooms[zone], initial.rooms[zone], initial.heat[zone] * p.gain
            )
        prediction = observer
        for index, (previous, current) in enumerate(pairwise(window), 1):
            observer = step(
                p, observer, previous.rooms, previous.outside, previous.heat[zone], 0.25
            )
            error = current.rooms[zone] - observer.air
            observer = replace(
                observer, air=current.rooms[zone], mass=observer.mass + error * 0.15
            )
            if index <= 4:
                prediction = observer
            else:
                prediction = step(
                    p,
                    prediction,
                    previous.rooms,
                    previous.outside,
                    previous.heat[zone],
                    0.25,
                )
                error = current.rooms[zone] - prediction.air
                squared += error * error
                count += 1
            if index == 12:
                carried, carried_at = observer, current.timestamp
    return sqrt(squared / count)


def thermal_evidence(samples: list[Sample], zone: int):
    """Describe whether independent training and validation windows are usable."""
    windows = _windows(samples, zone)
    if len(windows) < 16:
        return [], [], "insufficient_history"
    split = len(windows) * 3 // 4
    training, validation = windows[: split - 1], windows[split:]
    records = [sample for window in training for sample in window[4:]]
    active = sum(sample.heat[zone] > 0.05 for sample in records)
    temperatures = [sample.rooms[zone] for sample in records]
    validation_heat = [
        sample.heat[zone] for window in validation for sample in window[4:]
    ]
    if (
        min(active, len(records) - active) < 25
        or max(temperatures) - min(temperatures) < 0.4
    ):
        return [], [], "insufficient_variation"
    if (
        min(
            sum(value > 0.05 for value in validation_heat),
            sum(value <= 0.05 for value in validation_heat),
        )
        < 8
    ):
        return [], [], "insufficient_variation"
    return training, validation, None


def fit(
    samples: list[Sample],
    zone: int,
    default: Parameters,
    existing: Parameters,
) -> Parameters:
    """Fit positive physical coefficients and retain models on holdout performance."""
    training, validation, reason = thermal_evidence(samples, zone)
    if reason:
        return existing
    records = [sample for window in training for sample in window[4:]]
    peers = []
    for peer in range(len(default.coupling)):
        if any(sample.available and not sample.available[peer] for sample in records):
            continue
        differences = [sample.rooms[peer] - sample.rooms[zone] for sample in records]
        if peer != zone and max(differences) - min(differences) >= 0.65:
            peers.append(peer)

    def score(p: Parameters) -> float:
        from math import log

        deviation = sum(
            log(getattr(p, name) / getattr(default, name)) ** 2
            for name, _, _ in FIT_BOUNDS
        )
        return _error(p, training, zone) + 0.008 * deviation + 0.15 * sum(p.coupling)

    # Refit from the installation prior to avoid accumulated drift.
    best = default
    best_score = score(best)
    for factor, increment in ((1.7, 0.06), (1.4, 0.03), (1.2, 0.015), (1.1, 0.008)):
        for name, low, high in FIT_BOUNDS:
            value = getattr(best, name)
            for candidate in (value / factor, value * factor):
                model = replace(best, **{name: clamp(candidate, low, high)})
                loss = score(model)
                if loss < best_score:
                    best, best_score = model, loss
        for peer in peers:
            value = best.coupling[peer]
            for candidate in (
                max(0.0, value - increment),
                min(0.15, value + increment),
            ):
                links = list(best.coupling)
                links[peer] = candidate
                model = replace(best, coupling=tuple(links))
                loss = score(model)
                if loss < best_score:
                    best, best_score = model, loss

    validation_error = _error(best, validation, zone)
    if any(best.coupling):
        uncoupled = replace(best, coupling=default.coupling)
        if validation_error + 0.015 >= _error(uncoupled, validation, zone):
            best = uncoupled
            validation_error = _error(best, validation, zone)
    existing_error = _error(existing, validation, zone)
    if existing_error <= validation_error and existing.confidence > 0:
        return existing
    confidence = min(1.0, (len(training) + len(validation) + 1) / 32) * clamp(
        1 - validation_error / 1.5, 0.0, 1.0
    )
    return replace(
        best, confidence=confidence, samples=len(records), error=validation_error
    )
