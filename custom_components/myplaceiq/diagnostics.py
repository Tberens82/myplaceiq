"""Diagnostics support for MyPlaceIQ.

Exposes the full last GetFullDataEvent poll response (aircons, zones,
motors, temperatureSensors, garageDoors, garageSensors, lights, blinds,
things, rooms, occupancySensors, actionSummaries -- see coordinator.py and
listener.py's _MERGEABLE_KEYS) as pretty-printed JSON via Settings >
Devices & Services > MyPlaceIQ > Download diagnostics.
"""
from __future__ import annotations

import json
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    DOMAIN,
    CONF_HOST,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_LISTENER_CLIENT_ID,
    CONF_LISTENER_CLIENT_SECRET,
)

TO_REDACT = {
    CONF_HOST,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_LISTENER_CLIENT_ID,
    CONF_LISTENER_CLIENT_SECRET,
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    coordinator = entry_data.get("coordinator")

    last_poll_response: Any = None
    if coordinator is not None and isinstance(coordinator.data, dict):
        raw_body = coordinator.data.get("body")
        if isinstance(raw_body, str):
            try:
                last_poll_response = json.loads(raw_body)
            except json.JSONDecodeError:
                last_poll_response = raw_body
        else:
            last_poll_response = raw_body

    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "coordinator": {
            "last_update_success": getattr(coordinator, "last_update_success", None),
            "last_exception": (
                str(coordinator.last_exception)
                if coordinator is not None and coordinator.last_exception
                else None
            ),
            "update_interval_seconds": (
                coordinator.update_interval.total_seconds()
                if coordinator is not None and coordinator.update_interval
                else None
            ),
        },
        "last_poll_response": last_poll_response,
    }
