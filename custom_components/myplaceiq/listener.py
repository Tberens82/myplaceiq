"""Persistent WebSocket listener for MyPlaceIQ button-press push events.

The hub pushes unsolicited JSON frames over an idle WebSocket connection,
including periodic state for `temperatureSensors` (the physical room sensor
units, each with a single push-button). This module holds one long-lived
connection open for the lifetime of the config entry -- using its own,
separate client_id/client_secret from the polling/command connection in
myplaceiq.py -- and turns rising edges of `lastPressedEpoc` into Home
Assistant bus events.

Each temperatureSensors entry looks like:
    {
        "id": "01d3bc",
        "name": "QTS 01d3bc",
        "zoneId": "01af91z4",
        "lastPressedEpoc": 1781659332977,
        "temperature": 21,
        "isDoublePress": false,
        ...
    }

There is no explicit "press" message type -- the hub republishes the
temperatureSensors map on state pushes, and a press is inferred by
`lastPressedEpoc` increasing for a given sensor id since we last saw it.
The first value seen for a sensor id is treated as a baseline (not fired)
so that integration startup/reload doesn't replay old presses.

This module is purely additive: it does not read from or modify anything
the coordinator, climate, button, binary_sensor, or sensor platforms do.
"""

import asyncio
import json
import logging
import random

import aiohttp

from homeassistant.core import HomeAssistant

from .const import EVENT_BUTTON_PRESSED
from .base import deep_update

logger = logging.getLogger(__name__)

# Reconnect backoff bounds (seconds)
_BACKOFF_MIN = 2
_BACKOFF_MAX = 60


class MyPlaceIQListener:
    """Maintains a persistent WebSocket connection and fires button-press events."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int,
        client_id: str,
        client_secret: str,
        entry_id: str,
        coordinator=None,
    ) -> None:
        """Initialize the listener with its own dedicated credentials.

        coordinator is optional; when provided, unsolicited push frames that
        carry polled data (motors, zones, aircons, etc.) are merged into
        coordinator.data so the polled entities update live between polls.
        """
        self.hass = hass
        self._url = f"ws://{host}:{port}/ws"
        self._client_id = client_id
        self._client_secret = client_secret
        self._entry_id = entry_id
        self._coordinator = coordinator
        # Optional RawMessageLog (rawlog.py); set by __init__ when the option is on.
        self.raw_log = None

        self._task: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._stopping = False

        # sensor_id -> last seen lastPressedEpoc (int ms). First observation
        # per sensor is a baseline, not a fire.
        self._last_pressed_epoch: dict[str, int] = {}

    def start(self) -> None:
        """Start the background listener task."""
        if self._task is not None:
            logger.debug("Listener already running for entry %s", self._entry_id)
            return
        self._stopping = False
        self._task = self.hass.loop.create_task(self._run())
        logger.debug("Started MyPlaceIQ button listener task for entry %s", self._entry_id)

    async def stop(self) -> None:
        """Stop the listener and close the connection cleanly."""
        self._stopping = True
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._session and not self._session.closed:
            await self._session.close()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.debug("Stopped MyPlaceIQ button listener for entry %s", self._entry_id)

    async def _run(self) -> None:
        """Main reconnect loop."""
        backoff = _BACKOFF_MIN
        while not self._stopping:
            try:
                await self._connect_and_listen()
                backoff = _BACKOFF_MIN  # clean exit, reset backoff
            except asyncio.CancelledError:
                raise
            except Exception as err:  # pylint: disable=broad-exception-caught
                logger.warning(
                    "MyPlaceIQ button listener for entry %s disconnected (%s); "
                    "reconnecting in %.1fs",
                    self._entry_id, err, backoff,
                )
            if self._stopping:
                break
            await asyncio.sleep(backoff + random.uniform(0, 1))
            backoff = min(backoff * 2, _BACKOFF_MAX)

    async def _connect_and_listen(self) -> None:
        """Open one persistent connection and process frames until it drops."""
        self._session = aiohttp.ClientSession()
        headers = {"client_id": self._client_id, "password": self._client_secret}
        logger.debug("Button listener connecting to %s", self._url)
        try:
            async with self._session.ws_connect(
                self._url, headers=headers, heartbeat=30
            ) as ws:
                self._ws = ws
                logger.info(
                    "MyPlaceIQ button listener connected for entry %s", self._entry_id
                )
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        self._handle_raw_message(msg.data)
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        raise ConnectionError(f"WebSocket error: {ws.exception()}")
        finally:
            self._ws = None
            if self._session and not self._session.closed:
                await self._session.close()
            self._session = None
            logger.info(
                "MyPlaceIQ button listener disconnected for entry %s", self._entry_id
            )

    def _handle_raw_message(self, raw: str) -> None:
        """Parse one inbound frame and check it for button-press data."""
        if self.raw_log is not None:
            self.raw_log.record("listener", "in", raw)
        try:
            envelope = json.loads(raw)
        except json.JSONDecodeError as err:
            logger.debug("Listener ignoring non-JSON frame: %s", err)
            return

        body = envelope.get("body")
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except json.JSONDecodeError as err:
                logger.debug("Listener failed to parse body JSON: %s", err)
                return
        if not isinstance(body, dict):
            return

        sensors = body.get("temperatureSensors")
        if isinstance(sensors, dict) and sensors:
            self._process_temperature_sensors(body, sensors)

        # Merge any polled data carried by this unsolicited frame into the
        # coordinator so the polled entities (zone temp, damper motor,
        # priority, aircon, binary sensors, climate) update live rather than
        # waiting for the next poll tick. Button-press handling above is
        # independent of this and runs regardless.
        self._merge_into_coordinator(body)

    # Top-level keys from GetFullDataEvent that polled entities read from
    # coordinator.data. If a push frame contains any of these, it carries
    # fresher data than the last poll and is worth merging immediately.
    _MERGEABLE_KEYS = (
        "aircons", "zones", "motors", "temperatureSensors",
        "garageDoors", "garageSensors", "lights", "blinds",
        "things", "rooms", "occupancySensors", "actionSummaries",
    )
    _SETTINGS_KEYS = ("energySettings", "smartSolarStatus", "featureFlags", "hubSettings")

    def _merge_into_coordinator(self, body: dict) -> None:
        """Merge recognized polled data from a push frame into the coordinator.

        Deep merge, because the hub sends PARTIAL pushes: e.g. changing one
        damper's setpoint pushes only that single motor (and no zones/aircons
        at all). A shallow top-level replace would wipe the other motors and
        every other data type. So we merge level by level:

          - For each mergeable top-level key (motors, zones, aircons, ...),
            merge the pushed id->record map INTO the existing one rather than
            replacing it, so untouched siblings are preserved.
          - Within each record, update the pushed fields onto the existing
            record rather than replacing it, so a record that arrives with
            only the changed fields keeps its other fields.
          - Any non-mergeable / non-dict top-level keys are still applied as
            a plain overwrite (scalars like flags, timestamps, etc.).

        Never raises -- live updates are a bonus on top of polling, not
        something that should break message handling.
        """
        if self._coordinator is None:
            return
        # Also merge pushes that only carry top-level settings/status objects
        # (e.g. an IQe change pushes energySettings alone).
        if not any(key in body for key in self._MERGEABLE_KEYS + self._SETTINGS_KEYS):
            return
        try:
            existing = self._coordinator.data
            if not isinstance(existing, dict) or "body" not in existing:
                return
            merged = json.loads(existing["body"])

            for key, pushed_value in body.items():
                if (
                    key in self._MERGEABLE_KEYS
                    and isinstance(pushed_value, dict)
                    and isinstance(merged.get(key), dict)
                ):
                    # Merge per-record-id into the existing map of records.
                    existing_map = merged[key]
                    for record_id, pushed_record in pushed_value.items():
                        if (
                            isinstance(pushed_record, dict)
                            and isinstance(existing_map.get(record_id), dict)
                        ):
                            # Update changed fields, preserve untouched ones -- at every
                            # level: nested objects (airconSettings, smartAirInfo) are pushed
                            # partially too, e.g. airconSettings = {"zoneOperation": ...}.
                            deep_update(existing_map[record_id], pushed_record)
                        else:
                            # New record id, or a non-dict record: take as-is.
                            existing_map[record_id] = pushed_record
                elif key == "id":
                    # Per-frame id ("" or a notification id), not hub state.
                    continue
                elif isinstance(pushed_value, dict) and isinstance(merged.get(key), dict):
                    deep_update(merged[key], pushed_value)
                else:
                    # First-time key, or a non-dict value: plain overwrite.
                    merged[key] = pushed_value

            self._coordinator.async_set_updated_data({"body": json.dumps(merged)})
            logger.debug(
                "Listener deep-merged push into coordinator for entry %s (keys: %s)",
                self._entry_id, [k for k in self._MERGEABLE_KEYS if k in body],
            )
        except Exception as err:  # pylint: disable=broad-exception-caught
            logger.debug("Listener could not merge push into coordinator: %s", err)

    def _process_temperature_sensors(self, body: dict, sensors: dict) -> None:
        """Detect rising-edge lastPressedEpoc per sensor and fire HA events."""
        zones = body.get("zones", {}) if isinstance(body.get("zones"), dict) else {}
        for sensor_id, sensor_data in sensors.items():
            if not isinstance(sensor_data, dict):
                continue
            pressed_at = sensor_data.get("lastPressedEpoc")
            if pressed_at is None:
                continue

            previous = self._last_pressed_epoch.get(sensor_id)
            self._last_pressed_epoch[sensor_id] = pressed_at

            if previous is None:
                logger.debug(
                    "Listener seeded baseline lastPressedEpoc for sensor %s: %s",
                    sensor_id, pressed_at,
                )
                continue

            if pressed_at > previous:
                zone_id = sensor_data.get("zoneId")
                zone_name = zones.get(zone_id, {}).get("name") if zone_id else None
                event_data = {
                    "entry_id": self._entry_id,
                    "sensor_id": sensor_id,
                    "sensor_name": sensor_data.get("name"),
                    "zone_id": zone_id,
                    "zone_name": zone_name,
                    "is_double_press": bool(sensor_data.get("isDoublePress", False)),
                    "pressed_at": pressed_at,
                }
                logger.debug("Button press detected: %s", event_data)
                self.hass.bus.async_fire(EVENT_BUTTON_PRESSED, event_data)
