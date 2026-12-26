"""Event entities for MyPlaceIQ room sensor push-buttons.

Each physical temperature sensor unit has a single button. Home Assistant's
EventEntity is the idiomatic primitive for a stateless, momentary signal:
it has no persistent on/off state, it just emits discrete event_type values
that show up natively as a device trigger in the Automations UI.

Entities here attach directly to the existing zone device -- the same
(DOMAIN, f"{entry_id}_zone_{zone_id}") identifier used by sensor.py,
button.py, climate.py, and binary_sensor.py -- rather than creating a
separate device per sensor.

The underlying signal arrives via the persistent push listener (listener.py)
as the EVENT_BUTTON_PRESSED bus event; this platform is a thin subscriber
that turns matching bus events into entity state.
"""

import json
import logging

from homeassistant.components.event import EventEntity, EventDeviceClass
from homeassistant.core import HomeAssistant, Event, callback
from homeassistant.config_entries import ConfigEntry

from .const import (
    DOMAIN,
    EVENT_BUTTON_PRESSED,
    EVENT_TYPE_SINGLE_PRESS,
    EVENT_TYPE_DOUBLE_PRESS,
)

logger = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities):
    """Set up MyPlaceIQ button-press event entities from a config entry.

    Entities are created up front from whatever temperatureSensors are
    already known via the coordinator's most recent data (the same
    GetFullDataEvent body sensor.py/button.py/climate.py/binary_sensor.py
    already read), so every sensor's button shows up immediately on setup
    rather than only after a press is observed.

    Live presses arrive separately via the EVENT_BUTTON_PRESSED bus event,
    fired by the persistent push listener (listener.py), and are routed to
    the matching entity by sensor_id. If a press ever arrives for a
    sensor_id we didn't know about at setup, its entity is created then.
    """
    logger.debug("Setting up event entities for MyPlaceIQ")
    coordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]

    entities_by_sensor_id: dict[str, "MyPlaceIQButtonEvent"] = {}
    entities = []

    data = coordinator.data
    if isinstance(data, dict) and "body" in data:
        try:
            body = json.loads(data["body"])
        except (json.JSONDecodeError, TypeError) as err:
            logger.error("Failed to parse coordinator data body for event setup: %s", err)
            body = {}
    else:
        body = {}

    zones = body.get("zones", {}) if isinstance(body.get("zones"), dict) else {}
    sensors = body.get("temperatureSensors", {})
    if isinstance(sensors, dict):
        for sensor_id, sensor_data in sensors.items():
            if not isinstance(sensor_data, dict):
                continue
            zone_id = sensor_data.get("zoneId")
            zone_name = zones.get(zone_id, {}).get("name") if zone_id else None
            seed_data = {
                "sensor_name": sensor_data.get("name"),
                "zone_id": zone_id,
                "zone_name": zone_name,
            }
            entity = MyPlaceIQButtonEvent(config_entry, sensor_id, seed_data)
            entities_by_sensor_id[sensor_id] = entity
            entities.append(entity)

    if entities:
        async_add_entities(entities)
        logger.debug("Added %d button event entities", len(entities))
    else:
        logger.debug("No temperatureSensors found yet; button event entities will be "
                      "created on demand as presses are observed")

    @callback
    def _handle_bus_event(event: Event) -> None:
        if event.data.get("entry_id") != config_entry.entry_id:
            return
        sensor_id = event.data.get("sensor_id")
        if not sensor_id:
            return

        entity = entities_by_sensor_id.get(sensor_id)
        if entity is None:
            entity = MyPlaceIQButtonEvent(config_entry, sensor_id, event.data)
            entities_by_sensor_id[sensor_id] = entity
            async_add_entities([entity])
            logger.debug("Created event entity for previously-unseen sensor_id %s", sensor_id)

        entity.handle_press(event.data)

    config_entry.async_on_unload(
        hass.bus.async_listen(EVENT_BUTTON_PRESSED, _handle_bus_event)
    )


class MyPlaceIQButtonEvent(EventEntity):
    """Event entity representing a single room sensor's push-button.

    Attaches to the existing zone device rather than creating its own.
    """

    _attr_device_class = EventDeviceClass.BUTTON
    _attr_event_types = [EVENT_TYPE_SINGLE_PRESS, EVENT_TYPE_DOUBLE_PRESS]
    _attr_should_poll = False

    def __init__(self, config_entry: ConfigEntry, sensor_id: str, initial_data: dict) -> None:
        """Initialize using whatever metadata came in on the triggering event."""
        self._config_entry = config_entry
        self._sensor_id = sensor_id
        sensor_name = initial_data.get("sensor_name") or sensor_id
        zone_id = initial_data.get("zone_id")
        self._zone_id = zone_id

        # Device name is already the zone's name (we attach to the existing
        # zone device), so the entity name just needs to be "Button" -- HA
        # combines them in the UI as e.g. "Office Button". Falls back to the
        # sensor's own name only if we don't know its zone.
        self._attr_name = "Button" if zone_id else f"{sensor_name} Button"
        self._attr_unique_id = f"{config_entry.entry_id}_sensor_{sensor_id}_button"
        self._attr_icon = "mdi:gesture-tap-button"

    def handle_press(self, event_data: dict) -> None:
        """Called by the platform listener whenever this sensor's button fires."""
        event_type = (
            EVENT_TYPE_DOUBLE_PRESS
            if event_data.get("is_double_press")
            else EVENT_TYPE_SINGLE_PRESS
        )
        self._trigger_event(event_type, {
            "pressed_at": event_data.get("pressed_at"),
        })
        self.async_write_ha_state()

    @property
    def device_info(self):
        """Return device information.

        Attaches directly to the existing zone device (same identifier
        sensor.py/button.py/climate.py/binary_sensor.py already use for that
        zone_id) rather than creating a separate device. Falls back to a
        standalone device only if we don't know the zone_id for this sensor.
        """
        if self._zone_id:
            return {
                "identifiers": {
                    (DOMAIN, f"{self._config_entry.entry_id}_zone_{self._zone_id}")
                },
            }
        return {
            "identifiers": {(DOMAIN, f"{self._config_entry.entry_id}_sensor_{self._sensor_id}")},
            "name": self._attr_name.replace(" Button", ""),
            "manufacturer": "MyPlaceIQ",
            "model": "Room Sensor",
        }
