"""Compact training counters and conditions for active optimization."""

from .const import SLOT_SECONDS

MIN_CONFIDENCE = 0.45
MIN_NEW_SAMPLES = 2


def model_report(
    previous: dict,
    usable: list[int],
    expected: int,
    now: float,
    *,
    confidence: float,
    samples: int,
    rmse: float | None,
    reason: str | None,
    checked: bool,
    accepted: bool,
) -> dict:
    """Describe this check without claiming a fit for unavailable samples."""
    previous_watermark = previous.get("watermark", 0)
    if not isinstance(previous_watermark, (int, float)):
        previous_watermark = 0
    return {
        "status": reason or ("trained" if accepted else "retained"),
        "last_checked": now,
        "last_training": now
        if checked and reason in (None, "no_improvement", "validation_failed")
        else previous.get("last_training"),
        "last_accepted": now if accepted else previous.get("last_accepted"),
        "samples": samples,
        "usable": len(usable),
        "rejected": max(0, expected - len(usable)),
        "new_samples": sum(tick > previous_watermark for tick in usable),
        "watermark": max(previous_watermark, max(usable, default=0))
        if checked
        else previous_watermark,
        "confidence": confidence,
        "rmse": rmse,
    }


def ready_zones(
    confidences: tuple[float, ...], source_zone: int | None
) -> tuple[bool, ...]:
    """Require a validated sole heat caller when one is configured."""
    ready = tuple(value >= MIN_CONFIDENCE for value in confidences)
    if source_zone is not None and not ready[source_zone]:
        return (False,) * len(ready)
    return ready


def sample_count(now: float, start: float) -> int:
    """Count complete quarter-hours in the requested window."""
    return max(0, int(now // SLOT_SECONDS) - int(start // SLOT_SECONDS))
