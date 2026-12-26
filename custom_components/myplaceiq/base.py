"""Shared helpers for the Phase 3 entities (timer, QTemp, actions, IQe, airflow, errors).

All hub payloads used here were verified on 2026-11-07 against the official app's
pushes; see myplaceiq_project/docs/command_reference.md ("Verified payloads").
"""
from __future__ import annotations

import asyncio
import json
import logging
import re

from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN

logger = logging.getLogger(__name__)

# Device-registry ids of the aircon devices, keyed by (entry_id, aircon_id). Filled by
# __init__.async_setup_entry before the platforms load, so zone devices can link to
# their aircon with via_device_id (the old via_device=identifiers form is deprecated
# and stops working in HA 2027.8).
AIRCON_DEVICE_IDS: dict[tuple[str, str], str] = {}


def aircon_via(entry_id: str, aircon_id: str) -> dict:
    """{'via_device_id': <aircon device id>} for a zone device, or {} if unknown.

    Returning {} (rather than None) leaves an existing link untouched instead of
    clearing it.
    """
    dev_id = AIRCON_DEVICE_IDS.get((entry_id, aircon_id))
    return {"via_device_id": dev_id} if dev_id else {}


def slug(text: str) -> str:
    """Lowercase entity-id-safe slug."""
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_") or "x"


def deep_update(dst: dict, src: dict) -> None:
    """Merge src into dst recursively (nested dicts field by field, everything else replaced).

    The hub's pushes are partial at every level: e.g. an airconSettings push carries
    only {"zoneOperation": ...} and a smartAirInfo push only the changed subfields,
    so a shallow per-record update would wipe the rest of those nested objects.
    """
    for key, val in src.items():
        if isinstance(val, dict) and isinstance(dst.get(key), dict):
            deep_update(dst[key], val)
        else:
            dst[key] = val


class MyPlaceIQEntity(CoordinatorEntity):
    """Coordinator entity with body access, optimistic updates and command sending."""

    def __init__(self, coordinator, config_entry, myplaceiq=None):
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._myplaceiq = myplaceiq

    # ---- state access ----
    def _body(self) -> dict:
        data = self.coordinator.data
        if not isinstance(data, dict) or "body" not in data:
            return {}
        try:
            body = json.loads(data["body"])
        except (json.JSONDecodeError, TypeError):
            return {}
        return body if isinstance(body, dict) else {}

    def _aircon(self, aircon_id: str) -> dict:
        return self._body().get("aircons", {}).get(aircon_id, {}) or {}

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success and bool(self._body())

    # ---- device helpers ----
    def _aircon_device(self, aircon_id: str, name: str) -> dict:
        return {
            "identifiers": {(DOMAIN, f"{self._config_entry.entry_id}_aircon_{aircon_id}")},
            "name": f"Aircon {name}",
            "manufacturer": "MyPlaceIQ",
            "model": "Aircon",
        }

    def _zone_device(self, zone_id: str, name: str, aircon_id: str) -> dict:
        return {
            "identifiers": {(DOMAIN, f"{self._config_entry.entry_id}_zone_{zone_id}")},
            "name": f"Zone {name}",
            "manufacturer": "MyPlaceIQ",
            "model": "Zone",
            **aircon_via(self._config_entry.entry_id, aircon_id),
        }

    def _hub_device(self) -> dict:
        return {
            "identifiers": {(DOMAIN, f"{self._config_entry.entry_id}_hub")},
            "name": "MyPlaceIQ Hub",
            "manufacturer": "Advantage Air",
            "model": "QHub",
        }

    # ---- commands ----
    async def _send(self, commands: list[dict], optimistic=None) -> None:
        """Apply an optimistic change to the cached body, send, then refresh.

        optimistic: callable(body) mutating the parsed body, or None.
        """
        if optimistic is not None:
            body = self._body()
            if body:
                try:
                    optimistic(body)
                    self.coordinator.async_set_updated_data({"body": json.dumps(body)})
                except Exception as err:  # pylint: disable=broad-exception-caught
                    logger.debug("Optimistic update failed for %s: %s", self.entity_id, err)
        logger.debug("Sending %s for %s", [c.get("__type") for c in commands], self.entity_id)
        await self._myplaceiq.send_command({"commands": commands})
        await asyncio.sleep(2)
        await self.coordinator.async_request_refresh()
