"""Apply setpoints and preserve manual changes across restarts."""

import logging
from asyncio import timeout
from copy import deepcopy
from datetime import datetime

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import DOMAIN
from .plant import Thermostat, Zone
from .series import number

_LOGGER = logging.getLogger(__name__)
ACK_SECONDS = 90


class Control:
    """Write Celsius targets in HA units and track ownership of each setpoint."""

    def __init__(
        self, hass: HomeAssistant, store: Store, payload: dict, settings: dict
    ) -> None:
        self.hass = hass
        self.store = store
        self.payload = payload
        self.settings = settings
        self.records = payload.setdefault("control", {})

    @staticmethod
    def matches(first: float | None, second: float | None) -> bool:
        return first is not None and second is not None and abs(first - second) < 0.06

    @staticmethod
    def _last_change(record: dict) -> float:
        return max(number(record.get("at")) or 0, number(record.get("hold_at")) or 0)

    async def async_inspect(
        self,
        zones: tuple[Zone, ...],
        thermostats: tuple[Thermostat, ...],
        now: float,
        trust_current: bool = False,
    ) -> tuple[set[str], bool, bool]:
        """Classify changes that cannot be attributed to an outstanding write."""
        overrides = set()
        pending = False
        lost = False
        dirty = False
        for zone, thermostat in zip(zones, thermostats, strict=True):
            entity_id = zone.entity_id
            record = self.records.get(entity_id)
            if thermostat.target is None or not thermostat.writable:
                continue
            if record is None:
                self.records[entity_id] = {"expected": thermostat.target}
                dirty = True
                continue
            expiry = number(record.get("override_until")) or 0
            sent_at = number(record.get("at")) or 0
            expected = number(record.get("expected"))
            before = number(record.get("before"))
            matching = self.matches(thermostat.target, expected)
            if record.get("awaiting") and matching:
                record.pop("awaiting")
                record["hold_at"] = max(self._last_change(record), now)
                dirty = True
            if not matching:
                if trust_current:
                    self.records[entity_id] = {
                        "expected": thermostat.target,
                        "hold_at": now,
                    }
                    dirty = True
                    continue
                was_pending = record.get("awaiting") and self.matches(
                    thermostat.target, before
                )
                if was_pending and now - sent_at < ACK_SECONDS:
                    pending = True
                    continue
                if was_pending:
                    record.update(
                        expected=thermostat.target,
                        awaiting=False,
                        at=0,
                        owned=bool(record.get("before_owned")),
                        priority_used=bool(record.get("before_priority_used")),
                    )
                    dirty = True
                    lost = True
                else:
                    expiry = now + self.settings["override_minutes"] * 60
                    self.records[entity_id] = {
                        "expected": thermostat.target,
                        "override_until": expiry,
                        "hold_at": now,
                    }
                    dirty = True
            if now < expiry:
                overrides.add(entity_id)
        if dirty:
            await self.store.async_save(deepcopy(self.payload))
        return overrides, pending, lost

    def acknowledgement_deadline(
        self, zones: tuple[Zone, ...], now: float
    ) -> float | None:
        """Find the next outstanding acknowledgement expiry."""
        deadlines = []
        for zone in zones:
            record = self.records.get(zone.entity_id, {})
            sent_at = number(record.get("at"))
            if (
                record.get("awaiting")
                and sent_at is not None
                and sent_at + ACK_SECONDS > now
            ):
                deadlines.append(sent_at + ACK_SECONDS)
        return min(deadlines, default=None)

    def unlock(self, zones: tuple[Zone, ...]) -> tuple[float, ...]:
        """Return persisted thermostat change deadlines."""
        interval = self.settings["min_change_minutes"] * 60
        return tuple(
            self._last_change(self.records.get(zone.entity_id, {})) + interval
            for zone in zones
        )

    def priority_used(self, zones: tuple[Zone, ...]) -> tuple[bool, ...]:
        """Return persisted interruptions for the current holds."""
        return tuple(
            bool(self.records.get(zone.entity_id, {}).get("priority_used"))
            for zone in zones
        )

    async def async_apply(
        self,
        zones: tuple[Zone, ...],
        snapshots: tuple[Thermostat, ...],
        targets: tuple[float, ...],
        now: datetime,
        read_live,
        *,
        excluded: set[str] = frozenset(),
        owned_only: bool = False,
        priority_zones: frozenset[str] = frozenset(),
        blocked=None,
        continue_on_failure: bool = False,
    ) -> tuple[bool, bool]:
        """Return whether commands failed or live readings changed during planning."""
        failed = False
        stale = False
        for index, (zone, before, target) in enumerate(
            zip(zones, snapshots, targets, strict=True)
        ):
            entity_id = zone.entity_id
            old = self.records.get(entity_id, {})
            if entity_id in excluded or (owned_only and not old.get("owned")):
                continue
            if blocked is not None and blocked():
                stale = True
                break
            live = read_live()[index]
            if not live.writable:
                stale |= before.writable
                continue
            if not self.matches(live.target, before.target):
                stale = True
                continue
            if self.matches(live.target, target):
                if old.get("owned") and self.matches(
                    target, live.target_for(zone.comfort)
                ):
                    old["owned"] = False
                    await self.store.async_save(deepcopy(self.payload))
                continue
            locked = (
                now.timestamp()
                < self._last_change(old) + self.settings["min_change_minutes"] * 60
            )
            priority = (
                locked and entity_id in priority_zones and not old.get("priority_used")
            )
            if locked and not priority:
                continue
            self.records[entity_id] = {
                "expected": target,
                "before": live.target,
                "before_owned": bool(old.get("owned")),
                "before_priority_used": bool(old.get("priority_used")),
                "priority_used": priority,
                "hold_at": self._last_change(old),
                "at": now.timestamp(),
                "awaiting": True,
                "owned": not self.matches(target, live.target_for(zone.comfort)),
            }
            await self.store.async_save(deepcopy(self.payload))
            # Check again after storage yielded to other HA tasks.
            latest = read_live()[index]
            if (
                not latest.writable
                or not self.matches(latest.target, live.target)
                or (blocked is not None and blocked())
            ):
                self.records[entity_id] = old
                await self.store.async_save(deepcopy(self.payload))
                stale = True
                break
            try:
                native = TemperatureConverter.convert(target, "°C", live.unit)
                async with timeout(25):
                    await self.hass.services.async_call(
                        "climate",
                        "set_temperature",
                        {"temperature": round(native, 3)},
                        target={"entity_id": entity_id},
                        blocking=True,
                        context=Context(),
                    )
            except (HomeAssistantError, TimeoutError, ValueError) as error:
                if not self.matches(read_live()[index].target, target):
                    self.records[entity_id] = old
                    await self.store.async_save(deepcopy(self.payload))
                _LOGGER.warning(
                    "Cannot set temperature on %s for %s: %s", entity_id, DOMAIN, error
                )
                failed = True
                if not continue_on_failure:
                    break
        return failed, stale
