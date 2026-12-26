"""QTemp switch.

Verified 2026-11-07 (myplaceiq_project/docs/command_reference.md):
  SetAirconSettings {"airconId", "airconSettings": <the full current object with only
  zoneOperation changed>}; zoneOperation "qTemp" = on, "priority" = off.

The hub pushes airconSettings partially ({"zoneOperation": ...} only), so the full object
is checked for completeness before sending; if the cache looks partial, a fresh
GetFullDataEvent poll is taken first. A partial object is never sent.
"""
from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.exceptions import HomeAssistantError

from .base import MyPlaceIQEntity
from .const import DOMAIN

QTEMP = "qTemp"
PRIORITY = "priority"
# Fields seen in this hub's airconSettings (2026-11-07). If any are missing the cached
# object is treated as partial.
REQUIRED = {
    "zoneOperation", "isMyAutoEnabled", "overShootPreventer", "fanModeZoneCloseTemperatureOffset",
    "myFanOpenAveragePercentLowFanLimit", "myFanOpenAveragePercentMaxFanLimit",
    "priorityZoneActualTemperatureHeatingOffset", "priorityZoneActualTemperatureCoolingOffset",
}


async def async_setup_entry(hass, config_entry, async_add_entities):
    data = hass.data[DOMAIN][config_entry.entry_id]
    coordinator, myplaceiq = data["coordinator"], data["myplaceiq"]
    probe = MyPlaceIQEntity(coordinator, config_entry)
    async_add_entities([
        MyPlaceIQQTempSwitch(coordinator, config_entry, myplaceiq, aircon_id, aircon)
        for aircon_id, aircon in (probe._body().get("aircons") or {}).items()  # pylint: disable=protected-access
        if isinstance(aircon, dict) and "zoneOperation" in (aircon.get("airconSettings") or {})
    ])


class MyPlaceIQQTempSwitch(MyPlaceIQEntity, SwitchEntity):
    """On = QTemp (hub picks the zone furthest from target); off = manual priority zones."""

    _attr_icon = "mdi:alpha-q-circle-outline"

    def __init__(self, coordinator, config_entry, myplaceiq, aircon_id, aircon):
        super().__init__(coordinator, config_entry, myplaceiq)
        self._aircon_id = aircon_id
        self._name = aircon.get("name", "Aircon")
        self._attr_name = "QTemp"
        self._attr_unique_id = f"{config_entry.entry_id}_aircon_{aircon_id}_qtemp"
        self.entity_id = "switch.hallyway_aircon_qtemp"

    @property
    def device_info(self):
        return self._aircon_device(self._aircon_id, self._name)

    def _settings(self) -> dict:
        return dict(self._aircon(self._aircon_id).get("airconSettings") or {})

    @property
    def is_on(self):
        op = self._settings().get("zoneOperation")
        return None if op is None else op == QTEMP

    @property
    def extra_state_attributes(self):
        aircon = self._aircon(self._aircon_id)
        return {
            "zone_operation": self._settings().get("zoneOperation"),
            "control_zone": aircon.get("activeControlZoneName"),
            "control_zone_id": aircon.get("priorityZoneId"),
        }

    async def _set(self, op: str) -> None:
        settings = self._settings()
        if not REQUIRED <= settings.keys():
            await self.coordinator.async_refresh()  # fresh full GetFullDataEvent
            settings = self._settings()
        if not REQUIRED <= settings.keys():
            raise HomeAssistantError(
                "MyPlaceIQ: aircon settings are incomplete, not sending QTemp change")
        if settings.get("zoneOperation") == op:
            return
        settings["zoneOperation"] = op
        aid = self._aircon_id

        def apply(body):
            body["aircons"][aid].setdefault("airconSettings", {})["zoneOperation"] = op
        await self._send([{"__type": "SetAirconSettings", "airconId": aid,
                           "airconSettings": settings}], apply)

    async def async_turn_on(self, **kwargs):
        await self._set(QTEMP)

    async def async_turn_off(self, **kwargs):
        await self._set(PRIORITY)
