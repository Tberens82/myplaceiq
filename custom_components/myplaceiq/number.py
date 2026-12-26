"""Zone airflow (%) for zones running on percentage control.

A sensor zone falls back to percentage control when its temperature sensor stops
reporting (flat battery): zoneType becomes "percentage". These entities are only
available while that is the case.

Verified 2026-11-07 (heat mode): {"__type": "SetZoneHeatPercentage", "zoneId", "percent"}
-> pushes zones.<id>.targetPercentHeat and motors.<m>.setPercent. SetZoneCoolPercentage
is untested, so cool mode is refused. The constant (spill) zone is excluded.
"""
from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE
from homeassistant.exceptions import ServiceValidationError

from .base import MyPlaceIQEntity, slug
from .const import DOMAIN


async def async_setup_entry(hass, config_entry, async_add_entities):
    data = hass.data[DOMAIN][config_entry.entry_id]
    coordinator, myplaceiq = data["coordinator"], data["myplaceiq"]
    body = MyPlaceIQEntity(coordinator, config_entry)._body()  # pylint: disable=protected-access
    motors = body.get("motors") or {}
    entities = []
    for aircon_id, aircon in (body.get("aircons") or {}).items():
        constant_zones = {motors.get(m, {}).get("zoneId") for m in aircon.get("constantMotors") or []}
        for zone_id in aircon.get("zoneOrder") or []:
            zone = (body.get("zones") or {}).get(zone_id)
            if isinstance(zone, dict) and zone.get("isVisible") and zone_id not in constant_zones:
                entities.append(MyPlaceIQZoneAirflow(coordinator, config_entry, myplaceiq,
                                                     aircon_id, zone_id, zone))
    async_add_entities(entities)


class MyPlaceIQZoneAirflow(MyPlaceIQEntity, NumberEntity):
    """Airflow % for a zone in percentage (sensor-fallback) mode."""

    _attr_icon = "mdi:air-filter"
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 5
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(self, coordinator, config_entry, myplaceiq, aircon_id, zone_id, zone):
        super().__init__(coordinator, config_entry, myplaceiq)
        self._aircon_id = aircon_id
        self._zone_id = zone_id
        self._zone_name = zone.get("name", zone_id)
        self._attr_name = f"{self._zone_name} airflow"
        self._attr_unique_id = f"{config_entry.entry_id}_zone_{zone_id}_airflow"
        self.entity_id = f"number.zone_{slug(self._zone_name)}_airflow"

    @property
    def device_info(self):
        return self._zone_device(self._zone_id, self._zone_name, self._aircon_id)

    def _zone(self) -> dict:
        return (self._body().get("zones") or {}).get(self._zone_id) or {}

    @property
    def available(self):
        return super().available and self._zone().get("zoneType") == "percentage"

    @property
    def native_value(self):
        mode = self._aircon(self._aircon_id).get("mode")
        return self._zone().get("targetPercentCool" if mode in ("cool", "fan") else "targetPercentHeat")

    @property
    def extra_state_attributes(self):
        zone = self._zone()
        return {"zone_type": zone.get("zoneType"), "error_text": zone.get("errorText") or []}

    async def async_set_native_value(self, value: float) -> None:
        if self._zone().get("zoneType") != "percentage":
            raise ServiceValidationError(f"{self._zone_name} is on temperature control, not airflow %")
        mode = self._aircon(self._aircon_id).get("mode")
        if mode != "heat":
            raise ServiceValidationError(
                "Airflow % is only verified in heat mode (SetZoneCoolPercentage is untested)")
        percent = int(max(0, min(100, round(value))))
        zid = self._zone_id

        def apply(body):
            body["zones"][zid]["targetPercentHeat"] = percent
        await self._send([{"__type": "SetZoneHeatPercentage", "zoneId": zid, "percent": percent}], apply)
