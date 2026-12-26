import json
import logging
import time  # Added import
from homeassistant.components.sensor import SensorEntity, SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfTemperature
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from .const import DOMAIN
from .base import aircon_via
from .sensor_extra import extra_sensors

logger = logging.getLogger(__name__)

# Maps an aircon's configured mode to the activity word used once it's
# confirmed to actually be moving air (see _compute_aircon_activity).
_ACTIVITY_BY_MODE = {
    "heat": "heating",
    "cool": "cooling",
    "dry": "drying",
    "fan": "fan",
}

def _motor_set_percent_by_zone_id(body):
    """Return {zone_id: setPercent} from the top-level motors map.

    Motors are keyed by motor id but each declares its own zoneId, so this
    re-keys by zone for O(1) lookup of a zone's commanded damper position.
    """
    result = {}
    for motor_data in body.get("motors", {}).values():
        if isinstance(motor_data, dict) and motor_data.get("zoneId"):
            result[motor_data["zoneId"]] = motor_data.get("setPercent", 0)
    return result

def _compute_aircon_activity(aircon, motor_set_percent_by_zone_id):
    """Derive the aircon's real activity from isOn/mode plus the priority zone's damper.

    isOn/mode alone only say what the system is configured to do; the unit
    only actually pushes air when the priority zone's damper is commanded
    open. So:
      - not isOn                              -> "off"
      - priority zone's setPercent is 0       -> "idle" (system on but not moving air)
      - otherwise                             -> the mode's activity word
    Shared by both MyPlaceIQAirconActivitySensor and
    MyPlaceIQZoneActivitySensor, since a zone's own activity is this same
    value gated by whether that zone's own damper is commanded open.
    """
    if not aircon.get("isOn", False):
        return "off"
    priority_zone_id = aircon.get("priorityZoneId")
    priority_set_percent = (
        motor_set_percent_by_zone_id.get(priority_zone_id, 0) if priority_zone_id else 0
    )
    if not priority_set_percent:
        return "idle"
    return _ACTIVITY_BY_MODE.get(aircon.get("mode"), "idle")

def _compute_zone_activity(zone, aircon, zone_id, motor_set_percent_by_zone_id):
    """Derive a zone's real activity.

    If the zone itself is off (isOn=False), it's "off" regardless of the AC
    or the damper. Otherwise it mirrors the aircon's activity
    (_compute_aircon_activity) when the AC is off/idle. Otherwise the zone
    only actually experiences that activity if its own damper is commanded
    open (setPercent > 0); if closed, the zone is idle even though the
    system overall is running. Shared by MyPlaceIQZoneActivitySensor and
    the climate entity's hvac_action.
    """
    if not zone.get("isOn", False):
        return "off"
    ac_activity = _compute_aircon_activity(aircon, motor_set_percent_by_zone_id)
    if ac_activity in ("off", "idle"):
        return ac_activity
    return ac_activity if motor_set_percent_by_zone_id.get(zone_id, 0) else "idle"

async def async_setup_entry(hass, config_entry, async_add_entities):
    """Set up MyPlaceIQ sensor entities from a config entry."""
    logger.debug("Setting up sensor entities for MyPlaceIQ")
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]
    data = coordinator.data

    if not isinstance(data, dict) or not data or "body" not in data:
        logger.error("Invalid or missing coordinator data: %s", data)
        return

    try:
        body = json.loads(data["body"])
    except (json.JSONDecodeError, TypeError) as err:
        logger.error("Failed to parse coordinator data body: %s", err)
        return

    aircons = body.get("aircons", {})
    zones = body.get("zones", {})
    motors = body.get("motors", {})

    # Motors are keyed by motor id but each declares its own zoneId, so build
    # a zone_id -> (motor_id, motor_data) lookup to attach each damper sensor
    # to the right zone device.
    motor_by_zone_id = {}
    for motor_id, motor_data in motors.items():
        if isinstance(motor_data, dict) and motor_data.get("zoneId"):
            motor_by_zone_id[motor_data["zoneId"]] = (motor_id, motor_data)

    entities = []

    # AC System Sensors (Mode, State, and Priority Zone)
    for aircon_id, aircon_data in aircons.items():
        entities.extend([
            MyPlaceIQAirconSensor(
                coordinator,
                config_entry,
                aircon_id,
                aircon_data
            ),
            MyPlaceIQAirconStateSensor(
                coordinator,
                config_entry,
                aircon_id,
                aircon_data
            ),
            MyPlaceIQPriorityZoneSensor(
                coordinator,
                config_entry,
                aircon_id,
                aircon_data,
                zones
            ),
            MyPlaceIQCurrentPriorityZoneSensor(
                coordinator,
                config_entry,
                aircon_id,
                aircon_data
            ),
            MyPlaceIQAirconActivitySensor(
                coordinator,
                config_entry,
                aircon_id,
                aircon_data
            ),
        ])

    # Zone Sensors (Temperature, and Damper Motor where present)
    for aircon_id, aircon_data in aircons.items():
        for zone_id in aircon_data.get("zoneOrder", []):
            zone_data = zones.get(zone_id)
            if zone_data and zone_data.get("isVisible", False):
                entities.append(
                    MyPlaceIQZoneSensor(
                        coordinator,
                        config_entry,
                        zone_id,
                        zone_data,
                        aircon_id
                    )
                )
                entities.append(
                    MyPlaceIQZoneActivitySensor(
                        coordinator,
                        config_entry,
                        zone_id,
                        zone_data,
                        aircon_id
                    )
                )
                motor_entry = motor_by_zone_id.get(zone_id)
                if motor_entry:
                    motor_id, motor_data = motor_entry
                    entities.append(
                        MyPlaceIQMotorSensor(
                            coordinator,
                            config_entry,
                            motor_id,
                            motor_data,
                            zone_id,
                            zone_data,
                            aircon_id
                        )
                    )

    entities.extend(extra_sensors(coordinator, config_entry, body))

    if entities:
        async_add_entities(entities)
        logger.debug("Added %d sensor entities", len(entities))
    else:
        logger.warning("No sensor entities created; check data structure")

class MyPlaceIQAirconSensor(CoordinatorEntity, SensorEntity):
    # pylint: disable=too-many-instance-attributes
    """Sensor for MyPlaceIQ AC system mode."""

    def __init__(self, coordinator, config_entry, aircon_id, aircon_data):
        super().__init__(coordinator)
        self._aircon_id = aircon_id
        self._config_entry = config_entry
        self._name = aircon_data.get("name", "Aircon")
        self._attr_unique_id = f"{config_entry.entry_id}_aircon_{aircon_id}_mode"
        self._attr_name = f"{self._name}_mode".replace(" ", "_").lower()
        self._attr_icon = "mdi:air-conditioner"
        self._attr_device_class = None
        self._attr_state_class = None
        self._last_known_is_on = None

    @property
    def state(self):
        """Return the state of the AC (mode or off)."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            logger.debug("No valid coordinator data for aircon %s", self._attr_unique_id)
            return None
        try:
            body = json.loads(data["body"])
            aircon = body.get("aircons", {}).get(self._aircon_id, {})
            is_on = aircon.get("isOn",
                self._last_known_is_on if self._last_known_is_on is not None else False)
            if is_on:
                self._last_known_is_on = is_on
            state = aircon.get("mode", "unknown") if is_on else "off"
            logger.debug("Aircon %s mode state updated at %s: %s (isOn=%s, mode=%s)",
                         self._attr_unique_id, time.strftime("%H:%M:%S"), state, is_on,
                         aircon.get("mode", "missing"))
            return state
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse coordinator data for aircon %s: %s",
                self._attr_unique_id, err)
            return None

    @property
    def extra_state_attributes(self):
        """Return additional state attributes for the AC."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            logger.debug("No valid coordinator data for aircon attributes %s", self._attr_unique_id)
            return {}
        try:
            body = json.loads(data["body"])
            aircon = body.get("aircons", {}).get(self._aircon_id, {})
            attributes = {
                "is_on": aircon.get("isOn",
                    self._last_known_is_on if self._last_known_is_on is not None else False),
                "actual_temperature": aircon.get("actualTemperature"),
                "target_temperature_heat": aircon.get("targetTemperatureHeat"),
                "target_temperature_cool": aircon.get("targetTemperatureCool"),
                "fan_speed_heat": aircon.get("fanSpeedHeat"),
                "fan_speed_cool": aircon.get("fanSpeedCool"),
                "allowed_fan_speeds": aircon.get("allowedFanSpeeds"),
                "allowed_modes": aircon.get("allowedModes", []),
                "aircon_state": aircon.get("airconState"),
                "error_text": aircon.get("errorText", []),
                "firmware_major": aircon.get("firmwareMajor"),
                "firmware_minor": aircon.get("firmwareMinor"),
                "is_priority_zone_enabled": aircon.get("isPriorityZoneEnabled", False),
                "priority_zone_id": aircon.get("priorityZoneId"),
                "is_my_fan_cooling_enabled": aircon.get("isMyFanCoolingEnabled", False),
                "is_my_fan_heating_enabled": aircon.get("isMyFanHeatingEnabled", False),
                "simple_timer_expiry_ms": aircon.get("simpleTimerExpiryMillisecondsSinceEpoch"),
                "temperature_min_max_cool": aircon.get("temperatureMinMaxCool"),
                "temperature_min_max_heat": aircon.get("temperatureMinMaxHeat"),
                "active_control_zone_name": aircon.get("activeControlZoneName"),
                "unit_type": aircon.get("unitType"),
            }
            logger.debug("Aircon %s attributes updated at %s: %s",
                         self._attr_unique_id, time.strftime("%H:%M:%S"), attributes)
            return attributes
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse coordinator data for aircon attributes %s: %s",
                self._attr_unique_id, err)
            return {}

    @property
    def device_info(self):
        """Return device information."""
        return {
            "identifiers": {(DOMAIN, f"{self._config_entry.entry_id}_aircon_{self._aircon_id}")},
            "name": f"Aircon {self._name}",
            "manufacturer": "MyPlaceIQ",
            "model": "Aircon",
        }

class MyPlaceIQAirconStateSensor(CoordinatorEntity, SensorEntity):
    # pylint: disable=too-many-instance-attributes
    """Sensor exposing the aircon's airconState field as its own entity.

    airconState is the hub's short status enum for the unit (e.g. "ras").
    Tracked as a dedicated sensor so it has its own state history, separate
    from the mode sensor where it also appears as an attribute. Reads live
    from the coordinator, so it updates on both poll and unsolicited push.
    """

    def __init__(self, coordinator, config_entry, aircon_id, aircon_data):
        super().__init__(coordinator)
        self._aircon_id = aircon_id
        self._config_entry = config_entry
        self._name = aircon_data.get("name", "Aircon")
        self._attr_unique_id = f"{config_entry.entry_id}_aircon_{aircon_id}_airconstate"
        self._attr_name = f"{self._name}_aircon_state".replace(" ", "_").lower()
        self._attr_icon = "mdi:state-machine"
        # Plain string sensor (no ENUM device class) since the full set of
        # possible airconState values isn't known; ENUM would require an
        # exhaustive options list and reject any unlisted value.
        self._attr_device_class = None

    @property
    def state(self):
        """Return the raw airconState value."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            logger.debug("No valid coordinator data for aircon state %s", self._attr_unique_id)
            return None
        try:
            body = json.loads(data["body"])
            aircon = body.get("aircons", {}).get(self._aircon_id, {})
            state = aircon.get("airconState")
            logger.debug("Aircon %s airconState updated at %s: %s",
                         self._attr_unique_id, time.strftime("%H:%M:%S"), state)
            return state
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse airconState for %s: %s",
                self._attr_unique_id, err)
            return None

    @property
    def device_info(self):
        """Return device information; attaches to the existing aircon device."""
        return {
            "identifiers": {(DOMAIN, f"{self._config_entry.entry_id}_aircon_{self._aircon_id}")},
            "name": f"Aircon {self._name}",
            "manufacturer": "MyPlaceIQ",
            "model": "Aircon",
        }

class MyPlaceIQAirconActivitySensor(CoordinatorEntity, SensorEntity):
    # pylint: disable=too-many-instance-attributes
    """Sensor for the aircon's real-time activity, derived via _compute_aircon_activity.

    State is one of: off, idle, heating, cooling, drying, fan.
    """

    def __init__(self, coordinator, config_entry, aircon_id, aircon_data):
        super().__init__(coordinator)
        self._aircon_id = aircon_id
        self._config_entry = config_entry
        self._name = aircon_data.get("name", "Aircon")
        self._attr_unique_id = f"{config_entry.entry_id}_aircon_{aircon_id}_activity"
        self._attr_name = "Activity"
        self._attr_icon = "mdi:fan-chevron-up"
        self._attr_device_class = None

    @property
    def state(self):
        """Return the aircon's derived activity."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            logger.debug("No valid coordinator data for aircon activity %s", self._attr_unique_id)
            return None
        try:
            body = json.loads(data["body"])
            aircon = body.get("aircons", {}).get(self._aircon_id, {})
            activity = _compute_aircon_activity(aircon, _motor_set_percent_by_zone_id(body))
            logger.debug("Aircon %s activity updated at %s: %s",
                         self._aircon_id, time.strftime("%H:%M:%S"), activity)
            return activity
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to compute activity for aircon %s: %s",
                self._aircon_id, err)
            return None

    @property
    def device_info(self):
        """Return device information; attaches to the existing aircon device."""
        return {
            "identifiers": {(DOMAIN, f"{self._config_entry.entry_id}_aircon_{self._aircon_id}")},
            "name": f"Aircon {self._name}",
            "manufacturer": "MyPlaceIQ",
            "model": "Aircon",
        }

class MyPlaceIQPriorityZoneSensor(CoordinatorEntity, SensorEntity):
    # pylint: disable=too-many-instance-attributes
    """Sensor reporting how many priority zones are currently active for an aircon system.

    State: integer count of active priority zones (0 = none active).
    Attributes: per-zone name -> bool map, so automations can inspect individual zones.
    """

    def __init__(self, coordinator, config_entry, aircon_id, aircon_data, zones):
        # pylint: disable=too-many-arguments, too-many-positional-arguments
        super().__init__(coordinator)
        self._aircon_id = aircon_id
        self._config_entry = config_entry
        self._name = aircon_data.get("name", "Aircon")
        self._attr_unique_id = f"{config_entry.entry_id}_aircon_{aircon_id}_priority_zone"
        self._attr_name = "Priority Zones"
        self._attr_icon = "mdi:star-circle"
        self._attr_device_class = None
        self._attr_state_class = SensorStateClass.MEASUREMENT

    def _get_priority_zone_map(self, body):
        """Return {zone_name: isPriorityZoneActive} for all priority-type zones."""
        zones = body.get("zones", {})
        return {
            zone_data.get("name", zone_id): zone_data.get("isPriorityZone", False)
            for zone_id, zone_data in zones.items()
            if zone_data.get("zoneType") == "priority" or zone_data.get("isPriorityZoneAllowed", False)
        }

    @property
    def state(self):
        """Return the count of currently active priority zones."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            logger.debug("No valid coordinator data for priority zone sensor %s",
                         self._attr_unique_id)
            return None
        try:
            body = json.loads(data["body"])
            priority_map = self._get_priority_zone_map(body)
            active_count = sum(1 for active in priority_map.values() if active)
            logger.debug("Priority zone count for aircon %s: %d / %d",
                         self._aircon_id, active_count, len(priority_map))
            return active_count
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse priority zone data for aircon %s: %s",
                         self._aircon_id, err)
            return None

    @property
    def extra_state_attributes(self):
        """Return per-zone priority state and the names of all active priority zones."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            return {}
        try:
            body = json.loads(data["body"])
            priority_map = self._get_priority_zone_map(body)
            active_zones = [name for name, active in priority_map.items() if active]
            return {
                "priority_zones": priority_map,        # {zone_name: bool} — all priority zones
                "active_priority_zones": active_zones,  # [zone_name, ...] — only active ones
            }
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse priority zone attributes for aircon %s: %s",
                         self._aircon_id, err)
            return {}

    @property
    def device_info(self):
        """Return device information — attach to the parent aircon device."""
        return {
            "identifiers": {(DOMAIN, f"{self._config_entry.entry_id}_aircon_{self._aircon_id}")},
            "name": f"Aircon {self._name}",
            "manufacturer": "MyPlaceIQ",
            "model": "Aircon",
        }


class MyPlaceIQCurrentPriorityZoneSensor(CoordinatorEntity, SensorEntity):
    # pylint: disable=too-many-instance-attributes
    """Sensor reporting which zone is the aircon's current priority zone.

    The hub reports this directly on the aircon record as priorityZoneId
    (e.g. "01af91z5"), separate from the per-zone isPriorityZone /
    isPriorityZoneActive flags used elsewhere. State is that zone's name
    (falling back to its id if the zone can't be looked up), so the answer
    to "which zone is priority right now" doesn't require reading attributes.
    """

    def __init__(self, coordinator, config_entry, aircon_id, aircon_data):
        super().__init__(coordinator)
        self._aircon_id = aircon_id
        self._config_entry = config_entry
        self._name = aircon_data.get("name", "Aircon")
        self._attr_unique_id = f"{config_entry.entry_id}_aircon_{aircon_id}_current_priority_zone"
        self._attr_name = "Current Priority Zone"
        self._attr_icon = "mdi:target"
        self._attr_device_class = None
        self._attr_state_class = None

    def _get_aircon_and_priority_zone(self, body):
        """Return (aircon dict, priority zone dict or None) for this aircon."""
        aircon = body.get("aircons", {}).get(self._aircon_id, {})
        zone_id = aircon.get("priorityZoneId")
        zone = body.get("zones", {}).get(zone_id) if zone_id else None
        return aircon, zone_id, zone

    @property
    def state(self):
        """Return the current priority zone's name, its id, or None if unset."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            logger.debug("No valid coordinator data for current priority zone %s",
                         self._attr_unique_id)
            return None
        try:
            body = json.loads(data["body"])
            aircon, zone_id, zone = self._get_aircon_and_priority_zone(body)
            if not zone_id:
                return None
            state = zone.get("name", zone_id) if zone else zone_id
            logger.debug("Aircon %s current priority zone updated at %s: %s",
                         self._aircon_id, time.strftime("%H:%M:%S"), state)
            return state
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse current priority zone for aircon %s: %s",
                self._aircon_id, err)
            return None

    @property
    def extra_state_attributes(self):
        """Return the priority zone's id and enablement/activation flags."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            return {}
        try:
            body = json.loads(data["body"])
            aircon, zone_id, zone = self._get_aircon_and_priority_zone(body)
            attributes = {
                "priority_zone_id": zone_id,
                "is_priority_zone_enabled": aircon.get("isPriorityZoneEnabled", False),
            }
            if zone:
                attributes["is_priority_zone_active"] = zone.get("isPriorityZoneActive", False)
                attributes["actual_temperature"] = zone.get("temperatureSensorValue")
                attributes["target_temperature_cool"] = zone.get("targetTemperatureCool")
                attributes["target_temperature_heat"] = zone.get("targetTemperatureHeat")
            return attributes
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse current priority zone attributes for aircon %s: %s",
                         self._aircon_id, err)
            return {}

    @property
    def device_info(self):
        """Return device information; attaches to the existing aircon device."""
        return {
            "identifiers": {(DOMAIN, f"{self._config_entry.entry_id}_aircon_{self._aircon_id}")},
            "name": f"Aircon {self._name}",
            "manufacturer": "MyPlaceIQ",
            "model": "Aircon",
        }


class MyPlaceIQZoneSensor(CoordinatorEntity, SensorEntity):
    # pylint: disable=too-many-instance-attributes
    """Sensor for MyPlaceIQ zone temperature."""

    def __init__(self, coordinator, config_entry, zone_id, zone_data, aircon_id):
        # pylint: disable=too-many-arguments
        # pylint: disable=too-many-positional-arguments
        super().__init__(coordinator)
        self._zone_id = zone_id
        self._aircon_id = aircon_id
        self._config_entry = config_entry
        self._name = zone_data.get("name", "Zone")
        self._attr_unique_id = f"{config_entry.entry_id}_zone_{zone_id}_temperature"
        self._attr_name = f"{self._name}_temperature".replace(" ", "_").lower()
        self._attr_icon = "mdi:thermostat"
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_unit_of_measurement = UnitOfTemperature.CELSIUS

    @property
    def state(self):
        """Return the current temperature of the zone."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            logger.debug("No valid coordinator data for zone temperature %s", self._attr_unique_id)
            return None
        try:
            body = json.loads(data["body"])
            zone = body.get("zones", {}).get(self._zone_id, {})
            state = zone.get("temperatureSensorValue")
            logger.debug("Zone %s temperature state updated at %s: %s",
                         self._attr_unique_id, time.strftime("%H:%M:%S"), state)
            return state
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse coordinator data for zone temperature %s: %s",
                self._attr_unique_id, err)
            return None

    @property
    def extra_state_attributes(self):
        """Return additional state attributes for the zone."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            logger.debug("No valid coordinator data for zone attributes %s", self._attr_unique_id)
            return {}
        try:
            body = json.loads(data["body"])
            zone = body.get("zones", {}).get(self._zone_id, {})
            attributes = {
                "is_on": zone.get("isOn", False),
                "aircon_mode": zone.get("airconMode"),
                "target_temperature_heat": zone.get("targetTemperatureHeat"),
                "target_temperature_cool": zone.get("targetTemperatureCool"),
                "target_percent_cool": zone.get("targetPercentCool"),
                "target_percent_heat": zone.get("targetPercentHeat"),
                "actual_percent": zone.get("actualPercent"),
                "zone_type": zone.get("zoneType"),
                "is_clickable": zone.get("isClickable", False),
                "is_priority_zone": zone.get("isPriorityZone", False),
                "is_priority_zone_active": zone.get("isPriorityZoneActive", False),
            }
            logger.debug("Zone %s attributes updated at %s: %s",
                         self._attr_unique_id, time.strftime("%H:%M:%S"), attributes)
            return attributes
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse coordinator data for zone attributes %s: %s",
                self._attr_unique_id, err)
            return {}

    @property
    def device_info(self):
        """Return device information."""
        return {
            "identifiers": {(DOMAIN, f"{self._config_entry.entry_id}_zone_{self._zone_id}")},
            "name": f"Zone {self._name}",
            "manufacturer": "MyPlaceIQ",
            "model": "Zone",
            **aircon_via(self._config_entry.entry_id, self._aircon_id)
        }


class MyPlaceIQZoneActivitySensor(CoordinatorEntity, SensorEntity):
    # pylint: disable=too-many-instance-attributes
    """Sensor for a zone's real-time activity.

    If the zone itself is off (isOn=False), it's "off" regardless of the AC
    or the damper. Otherwise it mirrors the aircon's activity
    (_compute_aircon_activity) when the AC is off/idle. Otherwise the zone
    only actually experiences that activity if its own damper is commanded
    open (setPercent > 0); if closed, the zone is idle even though the
    system overall is running.

    State is one of: off, idle, heating, cooling, drying, fan.
    """

    def __init__(self, coordinator, config_entry, zone_id, zone_data, aircon_id):
        # pylint: disable=too-many-arguments, too-many-positional-arguments
        super().__init__(coordinator)
        self._zone_id = zone_id
        self._aircon_id = aircon_id
        self._config_entry = config_entry
        self._name = zone_data.get("name", "Zone")
        self._attr_unique_id = f"{config_entry.entry_id}_zone_{zone_id}_activity"
        self._attr_name = f"{self._name}_activity".replace(" ", "_").lower()
        self._attr_icon = "mdi:fan-chevron-up"
        self._attr_device_class = None

    @property
    def state(self):
        """Return the zone's derived activity."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            logger.debug("No valid coordinator data for zone activity %s", self._attr_unique_id)
            return None
        try:
            body = json.loads(data["body"])
            zone = body.get("zones", {}).get(self._zone_id, {})
            aircon = body.get("aircons", {}).get(self._aircon_id, {})
            motor_set_percent = _motor_set_percent_by_zone_id(body)
            activity = _compute_zone_activity(zone, aircon, self._zone_id, motor_set_percent)
            logger.debug("Zone %s activity updated at %s: %s",
                         self._zone_id, time.strftime("%H:%M:%S"), activity)
            return activity
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to compute activity for zone %s: %s", self._zone_id, err)
            return None

    @property
    def device_info(self):
        """Return device information."""
        return {
            "identifiers": {(DOMAIN, f"{self._config_entry.entry_id}_zone_{self._zone_id}")},
            "name": f"Zone {self._name}",
            "manufacturer": "MyPlaceIQ",
            "model": "Zone",
            **aircon_via(self._config_entry.entry_id, self._aircon_id)
        }


class MyPlaceIQMotorSensor(CoordinatorEntity, SensorEntity):
    # pylint: disable=too-many-instance-attributes
    """Sensor for a zone's damper motor (position, range, dumping state).

    Each entry under the top-level "motors" map looks like:
        {
            "id": "01af91m4",
            "zoneId": "01af91z4",
            "airconId": "01af91",
            "damperMinMax": {"min": 0, "max": 100},
            "setPercent": 0,
            "actualPercent": 0,
            "isDumping": false
        }

    State is the live setPercent (target position); the damper range, actual
    position, and dumping flag are exposed as attributes. Attached to the
    same zone device as the zone's other entities via device_info.
    """

    def __init__(self, coordinator, config_entry, motor_id, motor_data, zone_id, zone_data,
                 aircon_id):
        # pylint: disable=too-many-arguments
        # pylint: disable=too-many-positional-arguments
        super().__init__(coordinator)
        self._motor_id = motor_id
        self._zone_id = zone_id
        self._aircon_id = aircon_id
        self._config_entry = config_entry
        self._name = zone_data.get("name", "Zone")
        self._attr_unique_id = f"{config_entry.entry_id}_zone_{zone_id}_damper"
        self._attr_name = f"{self._name}_damper".replace(" ", "_").lower()
        self._attr_icon = "mdi:valve"
        self._attr_device_class = None
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = "%"

    def _get_motor_data(self):
        """Look up this motor's current data from the coordinator, or None."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            return None
        try:
            body = json.loads(data["body"])
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse coordinator data for motor %s: %s",
                self._attr_unique_id, err)
            return None
        return body.get("motors", {}).get(self._motor_id)

    @property
    def state(self):
        """Return the damper's current set (target) position as a percentage."""
        motor = self._get_motor_data()
        if motor is None:
            logger.debug("No valid coordinator data for motor %s", self._attr_unique_id)
            return None
        set_percent = motor.get("setPercent")
        logger.debug("Motor %s setPercent updated at %s: %s",
                     self._attr_unique_id, time.strftime("%H:%M:%S"), set_percent)
        return set_percent

    @property
    def extra_state_attributes(self):
        """Return damper range, target position, and dumping state."""
        motor = self._get_motor_data()
        if motor is None:
            return {}
        damper_min_max = motor.get("damperMinMax", {}) or {}
        return {
            "damper_min": damper_min_max.get("min"),
            "damper_max": damper_min_max.get("max"),
            "set_percent": motor.get("setPercent"),
            "actual_percent": motor.get("actualPercent"),
            "is_dumping": motor.get("isDumping", False),
        }

    @property
    def device_info(self):
        """Return device information; attaches to the existing zone device."""
        return {
            "identifiers": {(DOMAIN, f"{self._config_entry.entry_id}_zone_{self._zone_id}")},
            "name": f"Zone {self._name}",
            "manufacturer": "MyPlaceIQ",
            "model": "Zone",
            **aircon_via(self._config_entry.entry_id, self._aircon_id)
        }

