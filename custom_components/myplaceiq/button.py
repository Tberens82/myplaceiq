import json
import logging
from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .base import MyPlaceIQEntity, slug, aircon_via

logger = logging.getLogger(__name__)

async def async_setup_entry(hass, config_entry, async_add_entities):
    # : disable=duplicate-code
    """Set up MyPlaceIQ button entities from a config entry."""
    logger.debug("Setting up button entities for MyPlaceIQ")
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]
    myplaceiq = hass.data[DOMAIN][config_entry.entry_id]["myplaceiq"]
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
    # pylint: enable=duplicate-code

    # AC System Buttons (Toggle and Modes)
    for aircon_id, aircon_data in aircons.items():
        entities.extend([
            MyPlaceIQButton(
                coordinator=coordinator,
                config_entry=config_entry,
                myplaceiq=myplaceiq,
                entity_id=aircon_id,
                entity_data=aircon_data,
                action="toggle",
                command_type="SetAirconOnOff",
                command_params=None,
                is_zone=False
            ),
            MyPlaceIQButton(
                coordinator=coordinator,
                config_entry=config_entry,
                myplaceiq=myplaceiq,
                entity_id=aircon_id,
                entity_data=aircon_data,
                action="mode_heat",
                command_type="SetAirconMode",
                command_params={"mode": "heat"},
                is_zone=False
            ),
            MyPlaceIQButton(
                coordinator=coordinator,
                config_entry=config_entry,
                myplaceiq=myplaceiq,
                entity_id=aircon_id,
                entity_data=aircon_data,
                action="mode_cool",
                command_type="SetAirconMode",
                command_params={"mode": "cool"},
                is_zone=False
            ),
            MyPlaceIQButton(
                coordinator=coordinator,
                config_entry=config_entry,
                myplaceiq=myplaceiq,
                entity_id=aircon_id,
                entity_data=aircon_data,
                action="mode_dry",
                command_type="SetAirconMode",
                command_params={"mode": "dry"},
                is_zone=False
            ),
            MyPlaceIQButton(
                coordinator=coordinator,
                config_entry=config_entry,
                myplaceiq=myplaceiq,
                entity_id=aircon_id,
                entity_data=aircon_data,
                action="mode_fan",
                command_type="SetAirconMode",
                command_params={"mode": "fan"},
                is_zone=False
            )
        ])

    # Zone Buttons (Toggle and Priority)
    for aircon_id, aircon_data in aircons.items():
        for zone_id in aircon_data.get("zoneOrder", []):
            zone_data = zones.get(zone_id)
            if not zone_data or not zone_data.get("isVisible", False):
                continue

            # Toggle button (only for clickable zones)
            if zone_data.get("isClickable", False):
                entities.append(
                    MyPlaceIQButton(
                        coordinator=coordinator,
                        config_entry=config_entry,
                        myplaceiq=myplaceiq,
                        entity_id=zone_id,
                        entity_data=zone_data,
                        action="toggle",
                        command_type="SetZoneOpenClose",
                        command_params=None,
                        is_zone=True,
                        aircon_id=aircon_id
                    )
                )

            # Priority toggle button for any zone that can be a priority zone, i.e.
            # has a temperature sensor. (isPriorityZoneAllowed is false on every zone
            # while QTemp is on, so keying on it orphaned these after a restart.)
            if _priority_capable(body, zone_id, zone_data):
                entities.append(
                    MyPlaceIQButton(
                        coordinator=coordinator,
                        config_entry=config_entry,
                        myplaceiq=myplaceiq,
                        entity_id=zone_id,
                        entity_data=zone_data,
                        action="toggle_priority",
                        command_type="SetPriorityZone",
                        command_params=None,
                        is_zone=True,
                        aircon_id=aircon_id
                    )
                )

    # IQe skip / resume for today (verified 2026-11-08), only where the hub has IQe.
    for aircon_id, aircon_data in aircons.items():
        if isinstance(aircon_data, dict) and "smartAirInfo" in aircon_data:
            entities.append(MyPlaceIQIqeTodayButton(coordinator, config_entry, myplaceiq, aircon_id, aircon_data, skip=True))
            entities.append(MyPlaceIQIqeTodayButton(coordinator, config_entry, myplaceiq, aircon_id, aircon_data, skip=False))

    # One button per hub Action (actionSummaries): runs it with RunActionEvent.
    for action_id, action in (body.get("actionSummaries") or {}).items():
        if isinstance(action, dict):
            entities.append(MyPlaceIQActionButton(coordinator, config_entry, myplaceiq, action_id, action))

    if entities:
        async_add_entities(entities)
        logger.debug("Added %d button entities", len(entities))
    else:
        logger.warning("No button entities created; check data structure")

class MyPlaceIQButton(ButtonEntity):
    # pylint: disable=too-many-instance-attributes
    # pylint: disable=too-many-arguments, too-many-positional-arguments
    """Button for MyPlaceIQ AC or zone control."""

    def __init__(self, coordinator, config_entry, myplaceiq, entity_id, entity_data, action, command_type, command_params, is_zone, aircon_id=None): # pylint: disable=line-too-long
        super().__init__()
        self.coordinator = coordinator
        self._myplaceiq = myplaceiq
        self._entity_id = entity_id
        self._config_entry = config_entry
        self._action = action
        self._command_type = command_type
        self._command_params = command_params
        self._is_zone = is_zone
        self._aircon_id = aircon_id if is_zone else entity_id
        self._name = entity_data.get("name", f"{'Zone' if is_zone else 'Aircon'}")
        self._attr_unique_id = f"{config_entry.entry_id}_{'zone' if is_zone else 'aircon'}_{entity_id}_{action}" # pylint: disable=line-too-long
        self._attr_name = f"{self._name}_{action}".replace(" ", "_").lower()
        self._attr_icon = self._resolve_icon(action, is_zone)
        self._attr_entity_category = EntityCategory.CONFIG

    @staticmethod
    def _resolve_icon(action, is_zone):
        """Return an appropriate icon for the button action."""
        if action == "toggle_priority":
            return "mdi:star-circle"
        if is_zone or action == "toggle":
            return "mdi:toggle-switch"
        return "mdi:thermostat"

    def _perform_optimistic_update(self, body, attribute, new_value):
        """Perform an optimistic update to coordinator.data and refresh the appropriate sensor."""
        entity_type = "zones" if self._is_zone else "aircons"
        sensor_type = "state" if attribute == "isOn" else "mode"
        if entity_type in body and self._entity_id in body[entity_type]:
            body[entity_type][self._entity_id][attribute] = new_value
            self.coordinator.data = {"body": json.dumps(body)}
            # Notify the appropriate sensor to update
            state_sensor_id = f"sensor.{self._name.lower().replace(' ', '_')}_{sensor_type}"
            self.hass.async_create_task(
                self.hass.services.async_call(
                    "homeassistant", "update_entity", {"entity_id": state_sensor_id}
                )
            )
            logger.debug(
                "Optimistically updated %s %s %s to %s", entity_type[:-1],
                    self._entity_id, attribute, new_value)
        else:
            logger.warning(
                "Could not perform optimistic update for %s %s %s: not found in data",
                    entity_type[:-1], self._entity_id, attribute)

    def _perform_priority_optimistic_update(self, body, new_priority_state):
        """Optimistically toggle isPriorityZone for this zone only."""
        zones = body.get("zones", {})
        zone = zones.get(self._entity_id, {})
        zone["isPriorityZone"] = new_priority_state
        zone["isPriorityZoneActive"] = new_priority_state
        zones[self._entity_id] = zone
        body["zones"] = zones
        self.coordinator.data = {"body": json.dumps(body)}
        logger.debug(
            "Optimistically set isPriorityZone=%s for zone %s on aircon %s",
            new_priority_state, self._entity_id, self._aircon_id
        )

    async def async_press(self):
        """Handle button press for AC or zone commands."""
        logger.debug("Button pressed: %s", self._attr_name)
        try:
            data = self.coordinator.data
            if not isinstance(data, dict) or not data or "body" not in data:
                raise HomeAssistantError("Invalid or missing coordinator data")
            body = json.loads(data["body"])

            if self._command_type == "SetAirconOnOff" and self._action == "toggle":
                # Aircon toggle: dynamically determine isOn
                aircon = body.get("aircons", {}).get(self._entity_id, {})
                current_state = aircon.get("isOn", False)
                new_state = not current_state
                command = {
                    "commands": [
                        {
                            "__type": self._command_type,
                            "airconId": self._entity_id,
                            "isOn": new_state
                        }
                    ]
                }
                self._perform_optimistic_update(body, "isOn", new_state)
                logger.debug("Sent toggle command for aircon %s to isOn=%s",
                            self._entity_id, new_state)

            elif self._command_type == "SetZoneOpenClose" and self._action == "toggle":
                # Zone toggle: dynamically determine isOpen
                zone = body.get("zones", {}).get(self._entity_id, {})
                current_state = zone.get("isOn", False)
                new_state = not current_state
                command = {
                    "commands": [
                        {
                            "__type": self._command_type,
                            "zoneId": self._entity_id,
                            "isOpen": new_state
                        }
                    ]
                }
                self._perform_optimistic_update(body, "isOn", new_state)
                logger.debug("Sent toggle command for zone %s to isOpen=%s",
                            self._entity_id, new_state)

            elif self._command_type == "SetPriorityZone" and self._action == "toggle_priority":
                # Priority toggle: read current isPriorityZone and flip it
                zone = body.get("zones", {}).get(self._entity_id, {})
                current_priority = zone.get("isPriorityZone", False)
                new_priority = not current_priority
                command = {
                    "commands": [
                        {
                            "__type": self._command_type,
                            "zoneId": self._entity_id,
                            "priorityEnabled": new_priority
                        }
                    ]
                }
                self._perform_priority_optimistic_update(body, new_priority)
                logger.debug("Sent SetPriorityZone command for zone %s to priorityEnabled=%s",
                            self._entity_id, new_priority)

            else:
                # Mode commands: use predefined command_params
                command = {
                    "commands": [
                        {
                            "__type": self._command_type,
                            "airconId": self._entity_id,
                            **self._command_params
                        }
                    ]
                }
                if self._command_type == "SetAirconMode":
                    self._perform_optimistic_update(body, "mode", self._command_params["mode"])
                logger.debug("Sent %s command for aircon %s: %s",
                            self._action, self._entity_id, self._command_params)

            await self._myplaceiq.send_command(command)
            # Schedule a full coordinator refresh to sync with device
            self.hass.async_create_task(self.coordinator.async_request_refresh())
        except (json.JSONDecodeError, TypeError, HomeAssistantError) as err:
            logger.error("Failed to send %s command for %s %s: %s",
                        self._action, "zone" if self._is_zone else "aircon", self._entity_id, err)
            raise

    @property
    def device_info(self):
        """Return device information."""
        device_info = {
            "identifiers": 
                {(DOMAIN, f"{self._config_entry.entry_id}_{'zone' if self._is_zone else 'aircon'}_{self._entity_id}")}, # pylint: disable=line-too-long
            "name": f"{'Zone' if self._is_zone else 'Aircon'} {self._name}",
            "manufacturer": "MyPlaceIQ",
            "model": "Zone" if self._is_zone else "Aircon"
        }
        if self._is_zone:
            device_info.update(aircon_via(self._config_entry.entry_id, self._aircon_id))
        return device_info


def _priority_capable(body, zone_id, zone_data):
    """True if the zone can ever be a priority zone (has a temperature sensor)."""
    if zone_data.get("isPriorityZoneAllowed") or zone_data.get("zoneType") in ("priority", "qTemp"):
        return True
    return any(isinstance(s, dict) and s.get("zoneId") == zone_id
               for s in (body.get("temperatureSensors") or {}).values())


class MyPlaceIQActionButton(MyPlaceIQEntity, ButtonEntity):
    """Run a MyPlaceIQ Action (MyGoodbye, MyWelcome or a custom one).

    Verified 2026-11-07: {"__type": "RunActionEvent", "id": <actionSummaries id>} runs the
    action exactly like the app's play button (tested on an appButton action).
    """

    _attr_icon = "mdi:play-circle-outline"

    def __init__(self, coordinator, config_entry, myplaceiq, action_id, action):
        super().__init__(coordinator, config_entry, myplaceiq)
        self._action_id = action_id
        name = action.get("name") or action_id
        self._attr_name = f"Action {name}"
        self._attr_unique_id = f"{config_entry.entry_id}_action_{action_id}"
        self.entity_id = f"button.myplaceiq_action_{slug(name)}"

    def _action(self):
        return (self._body().get("actionSummaries") or {}).get(self._action_id) or {}

    @property
    def available(self):
        return super().available and bool(self._action())

    @property
    def device_info(self):
        return self._hub_device()

    @property
    def extra_state_attributes(self):
        act = self._action()
        return {
            "action_id": self._action_id,
            "action_type": act.get("actionType"),
            "enabled_in_hub": act.get("isEnabled"),
            "error_text": act.get("errorText") or [],
        }

    async def async_press(self):
        await self._send([{"__type": "RunActionEvent", "id": self._action_id}])


class MyPlaceIQIqeTodayButton(MyPlaceIQEntity, ButtonEntity):
    """Skip today's IQe run, or turn it back on for today (like the app's IQe notch).

    Verified 2026-11-08:
      UserStoppedSmartAirRun {airconId, userStoppedSmartAirRunEpochUtc: <now ms>}
        -> smartAirInfo: plannedAction none, window 0, runStatus "stoppedByUser"
      UserEnabledSmartAirRun {airconId}
        -> smartAirInfo restored (plannedAction, window, power source, "scheduled")
    Only offered when the app would offer it: skip while a run is planned, resume after a skip.
    """

    def __init__(self, coordinator, config_entry, myplaceiq, aircon_id, aircon, skip):
        super().__init__(coordinator, config_entry, myplaceiq)
        self._aircon_id = aircon_id
        self._name = aircon.get("name", "Aircon")
        self._skip = skip
        key = "iqe_skip_today" if skip else "iqe_resume_today"
        self._attr_name = "IQe skip today" if skip else "IQe resume today"
        self._attr_icon = "mdi:solar-power-variant-outline" if skip else "mdi:solar-power-variant"
        self._attr_unique_id = f"{config_entry.entry_id}_aircon_{aircon_id}_{key}"
        self.entity_id = f"button.hallyway_aircon_{key}"

    @property
    def device_info(self):
        return self._aircon_device(self._aircon_id, self._name)

    def _info(self):
        return self._aircon(self._aircon_id).get("smartAirInfo") or {}

    def _allowed(self):
        info = self._info()
        if self._skip:
            return (info.get("smartAirPlannedAction") or "none") != "none" and \
                info.get("smartAirRunStatus") != "stoppedByUser"
        return info.get("smartAirRunStatus") == "stoppedByUser"

    @property
    def extra_state_attributes(self):
        info = self._info()
        return {"allowed_now": self._allowed(), "run_status": info.get("smartAirRunStatus"),
                "planned_action": info.get("smartAirPlannedAction")}

    async def async_press(self):
        import time  # pylint: disable=import-outside-toplevel
        if not self._allowed():
            raise HomeAssistantError(
                "Nothing to skip: IQe has no run planned today" if self._skip
                else "IQe hasn't been skipped today")
        aid = self._aircon_id
        if self._skip:
            cmd = {"__type": "UserStoppedSmartAirRun", "airconId": aid,
                   "userStoppedSmartAirRunEpochUtc": int(time.time() * 1000)}
        else:
            cmd = {"__type": "UserEnabledSmartAirRun", "airconId": aid}
        await self._send([cmd])
