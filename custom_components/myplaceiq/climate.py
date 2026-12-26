import json
import logging
import time
import asyncio
from homeassistant.components.climate import (
    ClimateEntity, ClimateEntityFeature, HVACAction, HVACMode, PRESET_NONE,
    FAN_AUTO, FAN_LOW, FAN_MEDIUM, FAN_HIGH,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from .const import DOMAIN
from .base import aircon_via
from .sensor import _compute_aircon_activity, _compute_zone_activity, _motor_set_percent_by_zone_id

logger = logging.getLogger(__name__)

PRESET_PRIORITY = "Priority"
PRESET_NORMAL = PRESET_NONE

# Fan speed is a whole-of-aircon setting (ported from upstream anwickes/myplaceiq 1.4.0).
# "auto" is the MyFan feature (isMyFanHeatingEnabled / isMyFanCoolingEnabled);
# the other modes are a manual fanSpeedHeat / fanSpeedCool value 1..allowedFanSpeeds.
# Cool and fan-only modes share the cooling fields/commands; heat uses the heating
# ones. Dry mode has no fan control (the official app greys it out too).
_FAN_NAMES_3 = {1: FAN_LOW, 2: FAN_MEDIUM, 3: FAN_HIGH}


def _fan_name(speed, allowed):
    """Map a hub fan speed (1..allowed) to an HA fan mode name."""
    if allowed == 3 and speed in _FAN_NAMES_3:
        return _FAN_NAMES_3[speed]
    return str(speed)


def _fan_speed(name, allowed):
    """Map an HA fan mode name back to a hub fan speed, or None if invalid."""
    if allowed == 3:
        for speed, fan_name in _FAN_NAMES_3.items():
            if fan_name == name:
                return speed
    try:
        speed = int(name)
    except (TypeError, ValueError):
        return None
    return speed if 1 <= speed <= allowed else None

_ACTIVITY_TO_HVAC_ACTION = {
    "off": HVACAction.OFF,
    "idle": HVACAction.IDLE,
    "heating": HVACAction.HEATING,
    "cooling": HVACAction.COOLING,
    "drying": HVACAction.DRYING,
    "fan": HVACAction.FAN,
}

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    """Set up MyPlaceIQ climate entities from a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    myplaceiq = hass.data[DOMAIN][entry.entry_id]["myplaceiq"]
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

    entities = []

    # System climate entity
    for aircon_id, aircon_data in aircons.items():
        entities.append(
            MyPlaceIQClimate(
                coordinator=coordinator,
                myplaceiq=myplaceiq,
                config_entry=entry,
                entity_id=aircon_id,
                entity_data=aircon_data,
                is_zone=False
            )
        )
    # Zone climate entities
    for aircon_id, aircon_data in aircons.items():
        for zone_id in aircon_data.get("zoneOrder", []):
            zone_data = zones.get(zone_id)
            if zone_data and zone_data.get("isVisible", False):
                entities.append(
                    MyPlaceIQClimate(
                        coordinator=coordinator,
                        myplaceiq=myplaceiq,
                        config_entry=entry,
                        entity_id=zone_id,
                        entity_data=zone_data,
                        is_zone=True,
                        aircon_id=aircon_id,
                        priority_capable=_priority_capable(body, zone_id, zone_data),
                    )
                )

    if entities:
        async_add_entities(entities)
        logger.debug("Added %d climate entities", len(entities))
    else:
        logger.warning("No climate entities created; check data structure")

class MyPlaceIQClimate(CoordinatorEntity, ClimateEntity):
    # pylint: disable=too-many-instance-attributes
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = 16
    _attr_max_temp = 30
    _attr_target_temperature_step = 0.5

    # pylint: disable=too-many-arguments
    # pylint: disable=too-many-positional-arguments
    def __init__(
        self,
        coordinator,
        myplaceiq,
        config_entry,
        entity_id,
        entity_data,
        is_zone,
        aircon_id=None,
        priority_capable=False,
    ):
        """Initialize the climate entity."""
        super().__init__(coordinator)
        self._myplaceiq = myplaceiq
        self._config_entry = config_entry
        self._entity_id = entity_id
        self._is_zone = is_zone
        self._aircon_id = aircon_id if is_zone else entity_id
        self._name = entity_data.get("name", "Zone" if is_zone else "Aircon")
        self._attr_unique_id = f"{config_entry.entry_id}_{'zone' if is_zone else 'aircon'}_{entity_id}_climate" # pylint: disable=line-too-long
        self._attr_name = f"{self._name}_climate".replace(" ", "_").lower()
        self._attr_icon = "mdi:thermostat"
        # Aircon modes are static; zone modes mirror the aircon's current
        # mode (+ OFF) and are computed dynamically via the hvac_modes
        # property below, so we only set the static list for aircons here.
        if not is_zone:
            self._attr_hvac_modes = [
                HVACMode.HEAT, HVACMode.COOL, HVACMode.DRY,
                HVACMode.FAN_ONLY, HVACMode.OFF,
            ]
        if is_zone and priority_capable:
            self._attr_supported_features = (
                ClimateEntityFeature.TARGET_TEMPERATURE
                | ClimateEntityFeature.PRESET_MODE
                | ClimateEntityFeature.TURN_ON
                | ClimateEntityFeature.TURN_OFF
            )
            self._attr_preset_modes = [PRESET_PRIORITY, PRESET_NORMAL]
        else:
            self._attr_supported_features = (
                ClimateEntityFeature.TARGET_TEMPERATURE
                | ClimateEntityFeature.TURN_ON
                | ClimateEntityFeature.TURN_OFF
            )
            self._attr_preset_modes = None
        if not is_zone:
            self._allowed_fan_speeds = int(entity_data.get("allowedFanSpeeds") or 3)
            self._attr_fan_modes = [FAN_AUTO] + [
                _fan_name(speed, self._allowed_fan_speeds)
                for speed in range(1, self._allowed_fan_speeds + 1)
            ]
            self._attr_supported_features |= ClimateEntityFeature.FAN_MODE
        self._last_known_is_on = None

    def _handle_coordinator_update(self):
        """Handle updated data from the coordinator."""
        logger.debug(
            "Coordinator update for %s at %s", self._attr_unique_id, time.strftime("%H:%M:%S"))
        self.async_write_ha_state()

    @property
    def device_info(self):
        """Return device information."""
        device_info = {
            "identifiers": {(DOMAIN, f"{self._config_entry.entry_id}_{'zone' if self._is_zone else 'aircon'}_{self._entity_id}")}, # pylint: disable=line-too-long
            "name": f"{'Zone' if self._is_zone else 'Aircon'} {self._name}",
            "manufacturer": "MyPlaceIQ",
            "model": "Zone" if self._is_zone else "Aircon"
        }
        if self._is_zone:
            device_info.update(aircon_via(self._config_entry.entry_id, self._aircon_id))
        return device_info

    @property
    def available(self):
        """Return if entity is available."""
        return self.coordinator.last_update_success

    @property
    def native_current_temperature(self):
        """Return the current temperature."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            return None
        try:
            body = json.loads(data["body"])
            target = body.get("zones" if self._is_zone else "aircons", {}).get(self._entity_id, {})
            return target.get("temperatureSensorValue" if self._is_zone else "actualTemperature")
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse current temperature: %s", err)
            return None

    @property
    def native_target_temperature(self):
        """Return the target temperature based on the aircon's mode."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            return None
        try:
            body = json.loads(data["body"])
            aircon = body.get("aircons", {}).get(
                self._aircon_id if self._is_zone else self._entity_id, {})
            mode = aircon.get("mode", "heat")
            target = body.get("zones" if self._is_zone else "aircons", {}).get(self._entity_id, {})
            if mode == "heat":
                val = target.get("targetTemperatureHeat")
            elif mode == "cool":
                val = target.get("targetTemperatureCool")
            else:
                val = None
            return float(val) if val is not None else None
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse target temperature: %s", err)
            return None

    def _zone_data(self):
        """Current zone record from the coordinator (empty dict if unavailable)."""
        data = self.coordinator.data
        try:
            return json.loads(data["body"]).get("zones", {}).get(self._entity_id, {}) or {}
        except (TypeError, KeyError, json.JSONDecodeError):
            return {}

    def _aircon_hvac_mode(self):
        """Map the parent aircon's current stored mode string to an HVACMode.

        The aircon's mode persists in coordinator data even while off, so this
        reflects the active (or last-selected) main-system mode. Returns
        HVACMode.HEAT as a sensible fallback if no mode is recorded.
        """
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            return HVACMode.HEAT
        try:
            body = json.loads(data["body"])
            aircon = body.get("aircons", {}).get(self._aircon_id, {})
            return {
                "heat": HVACMode.HEAT,
                "cool": HVACMode.COOL,
                "dry": HVACMode.DRY,
                "fan": HVACMode.FAN_ONLY,
            }.get(aircon.get("mode"), HVACMode.HEAT)
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to read aircon mode for %s: %s", self._attr_unique_id, err)
            return HVACMode.HEAT

    @property
    def hvac_modes(self):
        """Return selectable modes.

        Aircons use the static list set in __init__. Zones mirror the parent
        aircon: the only selectable "on" mode is whatever mode the aircon is
        currently in, plus OFF (closing the zone).
        """
        if not self._is_zone:
            return self._attr_hvac_modes
        return [self._aircon_hvac_mode(), HVACMode.OFF]

    @property
    def hvac_mode(self):
        """Return the current HVAC mode."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            logger.debug("No valid coordinator data for %s", self._attr_unique_id)
            return HVACMode.OFF
        try:
            body = json.loads(data["body"])
            aircon = body.get("aircons", {}).get(
                self._aircon_id if self._is_zone else self._entity_id, {})
            is_on = aircon.get(
                "isOn", self._last_known_is_on if self._last_known_is_on is not None else False
            )
            if is_on:
                self._last_known_is_on = is_on
            if self._is_zone:
                zone = body.get("zones", {}).get(self._entity_id, {})
                is_zone_on = zone.get("isOn", False)
                if is_zone_on:
                    self._last_known_is_on = is_zone_on
                state = HVACMode.OFF if not is_zone_on else self._aircon_hvac_mode()
                logger.debug("Zone %s hvac_mode updated at %s: %s (isOn=%s)",
                             self._attr_unique_id, time.strftime("%H:%M:%S"), state, is_zone_on)
                return state
            state = (
                HVACMode.OFF if not is_on else
                HVACMode.HEAT if aircon.get("mode") == "heat" else
                HVACMode.COOL if aircon.get("mode") == "cool" else
                HVACMode.DRY if aircon.get("mode") == "dry" else
                HVACMode.FAN_ONLY if aircon.get("mode") == "fan" else
                HVACMode.OFF
            )
            logger.debug("Aircon %s hvac_mode updated at %s: %s (isOn=%s, mode=%s)",
                         self._attr_unique_id, time.strftime("%H:%M:%S"), state, is_on,
                         aircon.get("mode", "missing"))
            return state
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse HVAC mode for %s: %s", self._attr_unique_id, err)
            return HVACMode.OFF

    @property
    def hvac_action(self):
        """Return what the entity is actually doing right now, as distinct from hvac_mode.

        For a zone, this is that zone's own activity: off if the zone itself
        is off, idle if the AC isn't actually moving air to it (system off,
        or the priority zone's damper is closed), otherwise the AC's mode —
        gated by whether this zone's own damper is open. So each zone
        reports its own action independently, like a nested climate entity,
        rather than all zones mirroring the parent aircon's action.
        For the aircon itself, this is the system-wide activity.
        """
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            return None
        try:
            body = json.loads(data["body"])
            aircon = body.get("aircons", {}).get(self._aircon_id, {})
            motor_set_percent = _motor_set_percent_by_zone_id(body)
            if self._is_zone:
                zone = body.get("zones", {}).get(self._entity_id, {})
                activity = _compute_zone_activity(
                    zone, aircon, self._entity_id, motor_set_percent)
            else:
                activity = _compute_aircon_activity(aircon, motor_set_percent)
            return _ACTIVITY_TO_HVAC_ACTION.get(activity)
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to compute hvac_action for %s: %s", self._attr_unique_id, err)
            return None

    @property
    def preset_mode(self):
        """Return the current preset mode for zone entities."""
        if not self._is_zone or self._attr_preset_modes is None:
            return None
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            return PRESET_NORMAL
        try:
            body = json.loads(data["body"])
            zone = body.get("zones", {}).get(self._entity_id, {})
            is_priority = zone.get("isPriorityZone", False)
            preset = PRESET_PRIORITY if is_priority else PRESET_NORMAL
            logger.debug("Zone %s preset_mode: %s (isPriorityZone=%s)",
                         self._attr_unique_id, preset, is_priority)
            return preset
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse preset mode for %s: %s", self._attr_unique_id, err)
            return PRESET_NORMAL

    @property
    def extra_state_attributes(self):
        """Return additional state attributes for zone climate entities.

        Mirrors the priority fields already exposed on the zone temperature
        sensor (MyPlaceIQZoneSensor in sensor.py), so the same data is
        available directly on the climate entity too.
        """
        if not self._is_zone:
            return {}
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            logger.debug("No valid coordinator data for zone attributes %s", self._attr_unique_id)
            return {}
        try:
            body = json.loads(data["body"])
            zone = body.get("zones", {}).get(self._entity_id, {})
            attributes = {
                "is_priority_zone": zone.get("isPriorityZone", False),
                "is_priority_zone_active": zone.get("isPriorityZoneActive", False),
                # temperature | priority | qTemp | percentage (percentage = flat-battery
                # fallback for a sensor zone: airflow control, target temp not used)
                "zone_type": zone.get("zoneType"),
                "error_text": zone.get("errorText") or [],
            }
            logger.debug("Zone %s climate attributes updated at %s: %s",
                         self._attr_unique_id, time.strftime("%H:%M:%S"), attributes)
            return attributes
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse coordinator data for zone climate attributes %s: %s",
                self._attr_unique_id, err)
            return {}

    @property
    def fan_mode(self):
        """Return the aircon's fan mode for its current mode (None for zones / dry mode)."""
        if self._is_zone:
            return None
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            return None
        try:
            body = json.loads(data["body"])
            aircon = body.get("aircons", {}).get(self._entity_id, {})
            mode = aircon.get("mode", "heat")
            if mode == "dry":
                return None
            is_cool_or_fan = mode in ("cool", "fan")
            if aircon.get("isMyFanCoolingEnabled" if is_cool_or_fan else "isMyFanHeatingEnabled", False):
                return FAN_AUTO
            speed = aircon.get("fanSpeedCool" if is_cool_or_fan else "fanSpeedHeat")
            return _fan_name(int(speed), self._allowed_fan_speeds) if speed is not None else None
        except (json.JSONDecodeError, TypeError, ValueError) as err:
            logger.error("Failed to parse fan mode for %s: %s", self._attr_unique_id, err)
            return None

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Set the aircon fan mode: auto (MyFan) or a manual speed."""
        if self._is_zone:
            raise ServiceValidationError("Fan speed is set on the aircon, not on a zone")
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            return
        body = json.loads(data["body"])
        aircon = body.get("aircons", {}).get(self._entity_id, {})
        mode = aircon.get("mode", "heat")
        if mode == "dry":
            raise ServiceValidationError("Fan speed can't be changed in dry mode")
        is_cool_or_fan = mode in ("cool", "fan")
        myfan_key = "isMyFanCoolingEnabled" if is_cool_or_fan else "isMyFanHeatingEnabled"
        myfan_type = "SetMyFanCoolingEnabled" if is_cool_or_fan else "SetMyFanHeatingEnabled"

        if fan_mode == FAN_AUTO:
            commands = [{"__type": myfan_type, "airconId": self._entity_id, "isEnabled": True}]
            aircon[myfan_key] = True
        else:
            speed = _fan_speed(fan_mode, self._allowed_fan_speeds)
            if speed is None:
                raise ServiceValidationError(
                    f"Unsupported fan mode '{fan_mode}'; use one of {self._attr_fan_modes}")
            speed_key = "fanSpeedCool" if is_cool_or_fan else "fanSpeedHeat"
            commands = [
                {"__type": myfan_type, "airconId": self._entity_id, "isEnabled": False},
                {
                    "__type": "SetAirconCoolFanSpeed" if is_cool_or_fan else "SetAirconHeatFanSpeed",
                    "airconId": self._entity_id,
                    "fanSpeed": speed,
                },
            ]
            aircon[myfan_key] = False
            aircon[speed_key] = speed

        # Optimistic update
        body["aircons"][self._entity_id] = aircon
        self.coordinator.data["body"] = json.dumps(body)
        logger.debug("Optimistic update for %s: set fan_mode to %s (mode=%s)",
                     self._attr_name, fan_mode, mode)
        self.async_write_ha_state()

        await self._myplaceiq.send_command({"commands": commands})
        await asyncio.sleep(2)
        await self.coordinator.async_request_refresh()

    async def async_set_temperature(self, **kwargs):
        """Set new target temperature."""
        temperature = kwargs.get("temperature")
        if temperature is None:
            return

        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            return
        body = json.loads(data["body"])
        aircon = body.get("aircons", {}).get(
            self._aircon_id if self._is_zone else self._entity_id, {})
        mode = aircon.get("mode", "heat")

        command = {
            "commands": [{
                "__type": (
                    "SetZoneHeatTemperature" if mode == "heat" else "SetZoneCoolTemperature"
                ) if self._is_zone else (
                    "SetAirconHeatTemperature" if mode == "heat" else "SetAirconCoolTemperature"
                ),
                "zoneId" if self._is_zone else "airconId": self._entity_id,
                "temperature": float((round(temperature * 2))/2.0)
            }]
        }

        # Optimistic update
        target = body.get("zones" if self._is_zone else "aircons", {}).get(self._entity_id, {})
        if mode == "heat":
            target["targetTemperatureHeat"] = float((round(temperature * 2))/2.0)
        elif mode == "cool":
            target["targetTemperatureCool"] = float((round(temperature * 2))/2.0)
        if self._is_zone:
            body["zones"][self._entity_id] = target
        else:
            body["aircons"][self._entity_id] = target
        self.coordinator.data["body"] = json.dumps(body)
        logger.debug("Optimistic update for %s: set temperature to %s",
            self._attr_name, temperature)
        self.async_write_ha_state()

        await self._myplaceiq.send_command(command)
        await asyncio.sleep(2)
        await self.coordinator.async_request_refresh()

    async def async_set_hvac_mode(self, hvac_mode):
        """Set new HVAC mode."""
        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            return
        body = json.loads(data["body"])

        if self._is_zone:
            # A zone damper only opens or closes. OFF closes it; any other
            # mode (which, per hvac_modes, will only ever be the aircon's
            # current mode) opens it. The aircon itself is never commanded
            # from a zone.
            new_state = hvac_mode != HVACMode.OFF
            command = {
                "commands": [{
                    "__type": "SetZoneOpenClose",
                    "zoneId": self._entity_id,
                    "isOpen": new_state
                }]
            }
            # Optimistic update
            zone = body.get("zones", {}).get(self._entity_id, {})
            zone["isOn"] = new_state
            body["zones"][self._entity_id] = zone
            self._last_known_is_on = new_state
        else:
            commands = []
            if hvac_mode == HVACMode.OFF:
                commands.append({
                    "__type": "SetAirconOnOff",
                    "airconId": self._entity_id,
                    "isOn": False
                })
            else:
                commands.extend([
                    {
                        "__type": "SetAirconOnOff",
                        "airconId": self._entity_id,
                        "isOn": True
                    },
                    {
                        "__type": "SetAirconMode",
                        "airconId": self._entity_id,
                        "mode": (
                            "heat" if hvac_mode == HVACMode.HEAT else
                            "cool" if hvac_mode == HVACMode.COOL else
                            "dry" if hvac_mode == HVACMode.DRY else
                            "fan"
                        )
                    }
                ])
            command = {"commands": commands}
            # Optimistic update
            aircon = body.get("aircons", {}).get(self._entity_id, {})
            aircon["isOn"] = hvac_mode != HVACMode.OFF
            self._last_known_is_on = hvac_mode != HVACMode.OFF
            if hvac_mode != HVACMode.OFF:
                aircon["mode"] = (
                    "heat" if hvac_mode == HVACMode.HEAT else
                    "cool" if hvac_mode == HVACMode.COOL else
                    "dry" if hvac_mode == HVACMode.DRY else
                    "fan"
                )
            body["aircons"][self._entity_id] = aircon

        self.coordinator.data["body"] = json.dumps(body)
        logger.debug("Optimistic update for %s: set hvac_mode to %s, isOn=%s",
                     self._attr_name, hvac_mode, self._last_known_is_on)
        self.async_write_ha_state()

        await self._myplaceiq.send_command(command)
        await asyncio.sleep(2)
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self):
        """Turn the climate entity on.

        - Zone: a zone's "on" state is "open", and its mode mirrors the parent
          aircon, so turning on opens the zone using the aircon's current mode.
        - Aircon: resume the last known mode. The hub retains aircon["mode"]
          even while off, so we read that and turn on into it, falling back to
          HEAT only if no prior mode is recorded.
        """
        if self._is_zone:
            # A zone's "on" means open; its mode mirrors the aircon, so turn
            # on by setting the aircon's current mode (which opens the zone).
            await self.async_set_hvac_mode(self._aircon_hvac_mode())
            return

        target_mode = HVACMode.HEAT  # sensible fallback if nothing is recorded
        data = self.coordinator.data
        if isinstance(data, dict) and data and "body" in data:
            try:
                body = json.loads(data["body"])
                aircon = body.get("aircons", {}).get(self._entity_id, {})
                last_mode = aircon.get("mode")
                target_mode = {
                    "heat": HVACMode.HEAT,
                    "cool": HVACMode.COOL,
                    "dry": HVACMode.DRY,
                    "fan": HVACMode.FAN_ONLY,
                }.get(last_mode, HVACMode.HEAT)
                logger.debug("Aircon %s turn_on resuming last known mode: %s -> %s",
                             self._attr_unique_id, last_mode, target_mode)
            except (json.JSONDecodeError, TypeError) as err:
                logger.error("Failed to read last known mode for %s: %s",
                             self._attr_unique_id, err)

        await self.async_set_hvac_mode(target_mode)

    async def async_turn_off(self):
        """Turn the climate entity off."""
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_preset_mode(self, preset_mode):
        """Set priority preset mode for zone entities."""
        if not self._is_zone or self._attr_preset_modes is None:
            logger.warning("Preset mode not supported for %s", self._attr_unique_id)
            return
        _zone_now = self._zone_data()
        if not _zone_now.get("isPriorityZoneAllowed", True):
            raise ServiceValidationError(
                "Priority can't be changed right now: QTemp is on, or the zone's "
                "temperature sensor isn't reporting")

        data = self.coordinator.data
        if not isinstance(data, dict) or not data or "body" not in data:
            return
        body = json.loads(data["body"])

        new_priority = preset_mode == PRESET_PRIORITY
        command = {
            "commands": [{
                "__type": "SetPriorityZone",
                "zoneId": self._entity_id,
                "priorityEnabled": new_priority
            }]
        }

        # Optimistic update
        zone = body.get("zones", {}).get(self._entity_id, {})
        zone["isPriorityZone"] = new_priority
        zone["isPriorityZoneActive"] = new_priority
        body["zones"][self._entity_id] = zone
        self.coordinator.data["body"] = json.dumps(body)
        logger.debug("Optimistic update for %s: set preset_mode to %s (isPriorityZone=%s)",
                     self._attr_name, preset_mode, new_priority)
        self.async_write_ha_state()

        await self._myplaceiq.send_command(command)
        await asyncio.sleep(2)
        await self.coordinator.async_request_refresh()


def _priority_capable(body, zone_id, zone_data):
    """True if the zone can ever be a priority zone (it has a temperature sensor).

    Not keyed on isPriorityZoneAllowed alone: that is false on every zone while QTemp
    is on, which would drop the Priority preset if HA started up under QTemp.
    """
    if zone_data.get("isPriorityZoneAllowed") or zone_data.get("zoneType") in ("priority", "qTemp"):
        return True
    return any(isinstance(s, dict) and s.get("zoneId") == zone_id
               for s in (body.get("temperatureSensors") or {}).values())
