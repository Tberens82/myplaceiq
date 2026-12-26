"""Phase 3 sensors: timer end, IQe status, hub errors."""
from __future__ import annotations

from datetime import datetime, timezone

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity

from .base import MyPlaceIQEntity

# energySettings.smartAirEnabledDays is 7 booleans starting on Sunday (observed 2026-11-07).
DAYS_SUN_FIRST = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]


def extra_sensors(coordinator, config_entry, body: dict) -> list:
    entities = []
    for aircon_id, aircon in (body.get("aircons") or {}).items():
        if not isinstance(aircon, dict):
            continue
        name = aircon.get("name", "Aircon")
        if "simpleTimerExpiryMillisecondsSinceEpoch" in aircon:
            entities.append(TimerEndSensor(coordinator, config_entry, aircon_id, name))
        if (body.get("featureFlags") or {}).get("isIqeEnabled") or "smartAirInfo" in aircon:
            entities.append(IqeStatusSensor(coordinator, config_entry, aircon_id, name))
        entities.append(ErrorsSensor(coordinator, config_entry, aircon_id, name))
    return entities


def _utc(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc) if ms else None


class _AirconSensor(MyPlaceIQEntity, SensorEntity):
    def __init__(self, coordinator, config_entry, aircon_id, name, key, label, object_id):
        super().__init__(coordinator, config_entry)
        self._aircon_id = aircon_id
        self._name = name
        self._attr_name = label
        self._attr_unique_id = f"{config_entry.entry_id}_aircon_{aircon_id}_{key}"
        self.entity_id = f"sensor.{object_id}"

    @property
    def device_info(self):
        return self._aircon_device(self._aircon_id, self._name)


class TimerEndSensor(_AirconSensor):
    """When the aircon timer fires (None = no timer)."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:timer-sand"

    def __init__(self, coordinator, config_entry, aircon_id, name):
        super().__init__(coordinator, config_entry, aircon_id, name, "timer_end", "Timer end",
                         "hallyway_aircon_timer_end")

    @property
    def native_value(self):
        exp = self._aircon(self._aircon_id).get("simpleTimerExpiryMillisecondsSinceEpoch") or 0
        when = _utc(exp)
        return when if when and when > datetime.now(timezone.utc) else None

    @property
    def extra_state_attributes(self):
        aircon = self._aircon(self._aircon_id)
        active = self.native_value is not None
        return {"timer_action": ("turn_off" if aircon.get("isOn") else "turn_on") if active else None}


class IqeStatusSensor(_AirconSensor):
    """IQe (SmartAir) status: 'disabled' when neither auto mode is on, else smartAirRunStatus."""

    _attr_icon = "mdi:solar-power-variant"

    def __init__(self, coordinator, config_entry, aircon_id, name):
        super().__init__(coordinator, config_entry, aircon_id, name, "iqe_status", "IQe status",
                         "hallyway_aircon_iqe_status")

    @property
    def native_value(self):
        es = self._body().get("energySettings") or {}
        if not (es.get("smartAirCoolOn") or es.get("smartAirHeatOn")):
            return "disabled"
        info = self._aircon(self._aircon_id).get("smartAirInfo") or {}
        return info.get("smartAirRunStatus") or "none"

    @property
    def extra_state_attributes(self):
        body = self._body()
        es = body.get("energySettings") or {}
        info = self._aircon(self._aircon_id).get("smartAirInfo") or {}
        days = es.get("smartAirEnabledDays") or []
        start, stop = _utc(info.get("smartAirStartEpochUtc")), _utc(info.get("smartAirStopEpochUtc"))
        return {
            "planned_action": info.get("smartAirPlannedAction"),
            "type": info.get("smartAirType"),
            "is_active": info.get("isSmartAirActive"),
            "power_source": info.get("housePowerSource") or [],
            "start": start.isoformat() if start else None,
            "stop": stop.isoformat() if stop else None,
            "auto_cooling": es.get("smartAirCoolOn"),
            "auto_heating": es.get("smartAirHeatOn"),
            "cool_above": es.get("smartAirCoolTrigger"),
            "heat_below": es.get("smartAirHeatTrigger"),
            "active_days": [d for d, on in zip(DAYS_SUN_FIRST, days) if on],
            "usage_mode": es.get("smartAirUsageMode"),
        }


class ErrorsSensor(_AirconSensor):
    """Number of distinct hub error messages; the messages and their sources as attributes."""

    _attr_icon = "mdi:alert-circle-outline"

    def __init__(self, coordinator, config_entry, aircon_id, name):
        super().__init__(coordinator, config_entry, aircon_id, name, "errors", "Errors",
                         "hallyway_aircon_errors")

    def _collect(self):
        body = self._body()
        by_source = {}
        aircon = self._aircon(self._aircon_id)
        if aircon.get("errorText"):
            by_source["aircon"] = list(aircon["errorText"])
        zones = body.get("zones") or {}
        for zid in aircon.get("zoneOrder") or []:
            z = zones.get(zid) or {}
            if z.get("errorText"):
                by_source[f"zone {z.get('name', zid)}"] = list(z["errorText"])
        for sid, sensor in (body.get("temperatureSensors") or {}).items():
            if isinstance(sensor, dict) and sensor.get("errorText"):
                zname = (zones.get(sensor.get("zoneId")) or {}).get("name", sensor.get("zoneId"))
                by_source[f"sensor {sid} ({zname})"] = list(sensor["errorText"])
        messages = sorted({m for msgs in by_source.values() for m in msgs})
        return messages, by_source

    @property
    def native_value(self):
        return len(self._collect()[0])

    @property
    def extra_state_attributes(self):
        messages, by_source = self._collect()
        return {"messages": messages, "by_source": by_source}
