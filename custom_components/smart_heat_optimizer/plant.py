"""Shared heat-pump and thermostat constraints."""

from dataclasses import dataclass
from math import ceil, floor

from .model import clamp


@dataclass(frozen=True, slots=True)
class Zone:
    entity_id: str
    comfort: float
    lower: float
    upper: float
    safety: float
    emitter: str
    weight: float
    open_loop: bool


@dataclass(frozen=True, slots=True)
class Thermostat:
    current: float | None
    target: float | None
    minimum: float
    maximum: float
    increment: float
    unit: str
    writable: bool
    heating: bool | None

    def target_for(self, requested: float, direction: int = 0) -> float:
        """Round to the thermostat's native setpoint grid."""
        steps = (requested - self.minimum) / self.increment
        index = (
            floor(steps + 1e-8)
            if direction < 0
            else ceil(steps - 1e-8)
            if direction > 0
            else floor(steps + 0.5)
        )
        limit = floor((self.maximum - self.minimum) / self.increment + 1e-8)
        return round(self.minimum + clamp(index, 0, limit) * self.increment, 7)


@dataclass(frozen=True, slots=True)
class Plant:
    thermal_kw: float
    cop_at_7: float
    cop_slope: float
    aux_below: float
    cold_capacity_fraction: float
    export_price: float
    source_zone: int | None

    def cop(self, outside: float) -> float:
        """Estimate compressor COP from outdoor temperature."""
        return clamp(self.cop_at_7 + self.cop_slope * (outside - 7), 1.2, 7.0)

    def capacity(self, outside: float) -> float:
        """Available thermal power before resistance backup."""
        return self.thermal_kw * (
            1 - (1 - self.cold_capacity_fraction) * clamp((7 - outside) / 17, 0.0, 1.0)
        )

    def output(self, signal: float, outside: float) -> tuple[float, float, float]:
        """Return compressor heat, auxiliary heat and reference electrical input."""
        requested = signal * self.thermal_kw
        compressor = min(requested, self.capacity(outside))
        auxiliary = requested - compressor if outside <= self.aux_below else 0.0
        return compressor, auxiliary, compressor / self.cop(outside) + auxiliary

    @property
    def meter_limit(self) -> float:
        """Plausibility ceiling with margin for backup and startup transients."""
        return max(3.0, self.thermal_kw * 2)


def distribute(
    zones: tuple[Zone, ...],
    signals: tuple[float, ...],
    source_zone: int | None,
) -> tuple[float, tuple[float, ...]]:
    """Share the source output across active emitters and always-open loops."""
    source = max(signals) if source_zone is None else signals[source_zone]
    if source <= 0:
        return 0.0, (0.0,) * len(zones)
    flow = tuple(
        zone.weight * (1.0 if zone.open_loop else signals[index])
        for index, zone in enumerate(zones)
    )
    total = sum(flow)
    if total <= 0:
        return 0.0, (0.0,) * len(zones)
    return source, tuple(value / total for value in flow)


def comfort_targets(
    zones: tuple[Zone, ...], thermostats: tuple[Thermostat, ...]
) -> tuple[float, ...]:
    """Quantize the configured comfort temperatures."""
    return tuple(
        t.target_for(z.comfort) for z, t in zip(zones, thermostats, strict=True)
    )


def recovery_targets(
    zones: tuple[Zone, ...],
    thermostats: tuple[Thermostat, ...],
    source_zone: int | None,
    rooms: tuple[float, ...],
) -> tuple[float, ...]:
    """Let a sole source thermostat call for heat within its own comfort band."""
    targets = comfort_targets(zones, thermostats)
    if source_zone is None:
        return targets
    source = thermostats[source_zone]
    upper = source.target_for(zones[source_zone].upper, -1)
    call_target = source.target_for(rooms[source_zone] + 0.25, 1)
    result = list(targets)
    result[source_zone] = max(result[source_zone], min(upper, call_target))
    return tuple(result)
