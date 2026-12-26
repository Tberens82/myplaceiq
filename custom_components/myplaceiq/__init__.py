import logging
from logging.handlers import RotatingFileHandler
from datetime import timedelta
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from .const import (
    DOMAIN,
    CONF_HOST,
    CONF_PORT,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_LISTENER_CLIENT_ID,
    CONF_LISTENER_CLIENT_SECRET,
    CONF_POLL_INTERVAL,
    CONF_RAW_LOG,
)
from .coordinator import MyPlaceIQDataUpdateCoordinator
from .myplaceiq import MyPlaceIQ
from .listener import MyPlaceIQListener
from .rawlog import RawMessageLog
from .base import AIRCON_DEVICE_IDS
from homeassistant.helpers import device_registry as dr
import json

# __name__ here is exactly "custom_components.myplaceiq" (a package's __init__
# module takes the package's dotted name), so this is the parent logger for
# every submodule's getLogger(__name__) call. Attaching a handler here catches
# records from all of them via normal propagation.
logger = logging.getLogger(__name__)

_FILE_HANDLER_NAME = "myplaceiq_file"

PLATFORMS = ["sensor", "binary_sensor", "button", "climate", "event", "select", "switch", "number"]

def _setup_file_logging(hass: HomeAssistant) -> None:
    """Attach a dedicated rotating log file for all MyPlaceIQ log records."""
    if any(handler.name == _FILE_HANDLER_NAME for handler in logger.handlers):
        return
    log_path = hass.config.path("myplaceiq.log")
    handler = RotatingFileHandler(log_path, maxBytes=5 * 1024 * 1024, backupCount=3)
    handler.set_name(_FILE_HANDLER_NAME)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s"
    ))
    logger.addHandler(handler)

async def async_setup(hass: HomeAssistant, config: dict) -> bool: # pylint: disable=unused-argument
    """Set up the MyPlaceIQ integration."""
    hass.data.setdefault(DOMAIN, {})
    # Opening the log file is blocking IO: do it in the executor, not the event loop.
    await hass.async_add_executor_job(_setup_file_logging, hass)
    logger.debug("Initializing MyPlaceIQ integration")
    return True

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up MyPlaceIQ from a config entry."""
    logger.debug("Setting up MyPlaceIQ entry: %s with options: %s", entry.entry_id, entry.options)
    try:
        if entry.entry_id in hass.data.get(DOMAIN, {}):
            logger.warning("Config entry %s is already being set up, skipping", entry.entry_id)
            return False

        myplaceiq = MyPlaceIQ(
            host=entry.data[CONF_HOST],
            port=entry.data.get(CONF_PORT, 8086),
            client_id=entry.data[CONF_CLIENT_ID],
            client_secret=entry.data[CONF_CLIENT_SECRET]
        )
        raw_log = None
        if entry.options.get(CONF_RAW_LOG, False):
            raw_log = RawMessageLog(
                hass.config.path("myplaceiq_log.jsonl"),
                hass.config.path("myplaceiq_log_summary.json"),
            )
            myplaceiq.raw_log = raw_log

        coordinator = MyPlaceIQDataUpdateCoordinator(
            hass,
            myplaceiq,
            update_interval=entry.options.get(CONF_POLL_INTERVAL, 30)
        )
        await coordinator.async_refresh()
        if not coordinator.last_update_success:
            raise ValueError("Initial data fetch failed")

        hass.data[DOMAIN][entry.entry_id] = {
            "coordinator": coordinator,
            "myplaceiq": myplaceiq,
            "raw_log": raw_log,
        }

        listener = MyPlaceIQListener(
            hass,
            host=entry.data[CONF_HOST],
            port=entry.data.get(CONF_PORT, 8086),
            client_id=entry.data[CONF_LISTENER_CLIENT_ID],
            client_secret=entry.data[CONF_LISTENER_CLIENT_SECRET],
            entry_id=entry.entry_id,
            coordinator=coordinator,
        )
        listener.raw_log = raw_log
        listener.start()
        hass.data[DOMAIN][entry.entry_id]["listener"] = listener

        # Register the aircon device(s) first, so zone devices can link to them by
        # device id (via_device_id) instead of the deprecated via_device identifiers.
        try:
            body = json.loads(coordinator.data["body"])
            dev_reg = dr.async_get(hass)
            for aircon_id, aircon in (body.get("aircons") or {}).items():
                device = dev_reg.async_get_or_create(
                    config_entry_id=entry.entry_id,
                    identifiers={(DOMAIN, f"{entry.entry_id}_aircon_{aircon_id}")},
                    name=f"Aircon {aircon.get('name', 'Aircon')}",
                    manufacturer="MyPlaceIQ",
                    model="Aircon",
                )
                AIRCON_DEVICE_IDS[(entry.entry_id, aircon_id)] = device.id
        except Exception as err:  # pylint: disable=broad-exception-caught
            logger.warning("Could not pre-register aircon devices: %s", err)

        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        entry.async_on_unload(entry.add_update_listener(async_reload_entry))
        logger.debug("Added update listener for entry: %s", entry.entry_id)
        return True
    except Exception as err:
        logger.error("Failed to set up MyPlaceIQ integration: %s", err)
        if "raw_log" in locals() and raw_log is not None:
            raw_log.stop()  # don't leave the writer thread behind a failed setup
        raise

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    logger.debug("Unloading MyPlaceIQ entry: %s", entry.entry_id)
    try:
        if entry.entry_id not in hass.data.get(DOMAIN, {}):
            logger.warning("Config entry %s not found in hass.data", entry.entry_id)
            return True

        listener = hass.data[DOMAIN][entry.entry_id].get("listener")
        if listener is not None:
            await listener.stop()

        raw_log = hass.data[DOMAIN][entry.entry_id].get("raw_log")
        if raw_log is not None:
            raw_log.stop()

        unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        if unload_ok:
            hass.data[DOMAIN].pop(entry.entry_id, None)
            logger.debug("Successfully unloaded entry: %s", entry.entry_id)
        else:
            logger.error("Failed to unload platforms for entry: %s", entry.entry_id)
        return unload_ok
    except Exception as err: # pylint: disable=broad-exception-caught
        logger.error("Error unloading MyPlaceIQ entry: %s", err)
        return False

async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry when options are updated."""
    logger.debug("Reloading MyPlaceIQ entry: %s with new options: %s",
        entry.entry_id, entry.options)
    if entry.options.get("_skip_reload", False):
        logger.debug("Skipping reload for entry %s due to _skip_reload flag", entry.entry_id)
        return
    await async_unload_entry(hass, entry)
    await async_setup_entry(hass, entry)
