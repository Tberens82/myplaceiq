"""Aircon timer select (Off / 1 h ... 12 h).

Verified 2026-11-07 (myplaceiq_project/docs/command_reference.md):
  SetAirconTimer   {"airconId", "duration": <ms>, "isSetOn": false}  - off-timer while the unit is on
  CancelAirconTimer {"airconId"}
Hub state: aircons.<id>.simpleTimerExpiryMillisecondsSinceEpoch (0 = no timer).

Safety: duration is milliseconds and the hub accepts tiny values (60 ms fired at once and
switched the aircon off), so only whole hours 1-12 are ever sent, as in the app.
An on-timer (isSetOn: true while the unit is off) has not been verified, so it is refused.
"""
from __future__ import annotations

import math
import time

from homeassistant.components.select import SelectEntity
from homeassistant.exceptions import ServiceValidationError

from .base import MyPlaceIQEntity
from .const import DOMAIN

OFF = "Off"
HOURS = list(range(1, 13))
OPTIONS = [OFF] + [f"{h} h" for h in HOURS]
HOUR_MS = 3_600_000


async def async_setup_entry(hass, config_entry, async_add_entities):
    data = hass.data[DOMAIN][config_entry.entry_id]
    coordinator, myplaceiq = data["coordinator"], data["myplaceiq"]
    probe = MyPlaceIQEntity(coordinator, config_entry)
    entities = [
        MyPlaceIQTimerSelect(coordinator, config_entry, myplaceiq, aircon_id, aircon)
        for aircon_id, aircon in (probe._body().get("aircons") or {}).items()  # pylint: disable=protected-access
        if isinstance(aircon, dict) and "simpleTimerExpiryMillisecondsSinceEpoch" in aircon
    ]
    async_add_entities(entities)


class MyPlaceIQTimerSelect(MyPlaceIQEntity, SelectEntity):
    """Off-timer for the aircon, in whole hours."""

    _attr_icon = "mdi:timer-outline"
    _attr_options = OPTIONS

    def __init__(self, coordinator, config_entry, myplaceiq, aircon_id, aircon):
        super().__init__(coordinator, config_entry, myplaceiq)
        self._aircon_id = aircon_id
        self._name = aircon.get("name", "Aircon")
        self._attr_name = "Timer"
        self._attr_unique_id = f"{config_entry.entry_id}_aircon_{aircon_id}_timer"
        self.entity_id = "select.hallyway_aircon_timer"

    @property
    def device_info(self):
        return self._aircon_device(self._aircon_id, self._name)

    def _expiry_ms(self) -> int:
        exp = self._aircon(self._aircon_id).get("simpleTimerExpiryMillisecondsSinceEpoch") or 0
        return exp if exp > time.time() * 1000 else 0

    @property
    def current_option(self):
        exp = self._expiry_ms()
        if not exp:
            return OFF
        hours = min(12, max(1, math.ceil((exp - time.time() * 1000) / HOUR_MS)))
        return f"{hours} h"

    @property
    def extra_state_attributes(self):
        exp = self._expiry_ms()
        aircon = self._aircon(self._aircon_id)
        return {
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(exp / 1000)) if exp else None,
            "remaining_minutes": round((exp - time.time() * 1000) / 60000) if exp else 0,
            # The hub stores no direction; per the app it is "off in" while on, "on in" while off.
            "timer_action": ("turn_off" if aircon.get("isOn") else "turn_on") if exp else None,
        }

    async def async_select_option(self, option: str) -> None:
        aid = self._aircon_id
        if option == OFF:
            def clear(body):
                body["aircons"][aid]["simpleTimerExpiryMillisecondsSinceEpoch"] = 0
            await self._send([{"__type": "CancelAirconTimer", "airconId": aid}], clear)
            return
        if option not in OPTIONS:
            raise ServiceValidationError(f"Unknown timer option {option!r}")
        hours = int(option.split()[0])
        if hours not in HOURS:  # belt and braces: never send a short duration
            raise ServiceValidationError("Timer must be 1-12 hours")
        if not self._aircon(aid).get("isOn"):
            raise ServiceValidationError(
                "The aircon is off. An on-timer hasn't been verified yet, so only "
                "off-timers (while the aircon is on) can be set from Home Assistant.")
        duration = hours * HOUR_MS

        def setexp(body):
            body["aircons"][aid]["simpleTimerExpiryMillisecondsSinceEpoch"] = int(time.time() * 1000) + duration
        await self._send([{"__type": "SetAirconTimer", "airconId": aid,
                           "duration": duration, "isSetOn": False}], setexp)
