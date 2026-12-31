"""The Danfoss Link integration."""

from __future__ import annotations

from homeassistant.const import CONF_SCAN_INTERVAL, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .alarms import AlarmNotifier
from .api import AppIdentity, DanfossLinkClient, InvalidCredentials
from .const import (
    CONF_ALARM_NOTIFICATIONS,
    CONF_CC_KEY_SHA256,
    CONF_CERT_PEM,
    CONF_KEY_PEM,
    CONF_PEER_ID,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .coordinator import DanfossLinkConfigEntry, DanfossLinkCoordinator
from .entity import controller_device_info
from .frontend import async_register_card
from .planned_pause import STORAGE_VERSION
from .services import async_setup_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's actions and the schedule card."""
    async_setup_services(hass)
    await async_register_card(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: DanfossLinkConfigEntry) -> bool:
    """Set up Danfoss Link from a config entry."""
    if not (cc_key_sha256 := entry.data.get(CONF_CC_KEY_SHA256)):
        raise ConfigEntryError(
            "Missing Danfoss Link controller public key fingerprint. "
            "Use Reconfigure to pair with the controller or enter a verified fingerprint."
        )
    try:
        identity = await hass.async_add_executor_job(
            AppIdentity.from_pem,
            entry.data[CONF_CERT_PEM],
            entry.data[CONF_KEY_PEM],
            entry.data[CONF_PEER_ID],
            cc_key_sha256,
        )
    except InvalidCredentials as err:
        raise ConfigEntryError(f"Stored Danfoss Link credentials are invalid: {err}") from err

    coordinator = DanfossLinkCoordinator(
        hass,
        entry,
        DanfossLinkClient(identity),
        entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
    )
    try:
        await coordinator.async_config_entry_first_refresh()
    except BaseException:
        await coordinator.async_close()
        raise

    entry.runtime_data = coordinator
    await coordinator.planned_pause.async_load()
    # Register the CC first so the room devices can name it as their parent.
    info = controller_device_info(coordinator)
    # Older Home Assistant versions return a plain dict.
    fields = info if isinstance(info, dict) else info.as_dict()
    coordinator.controller_device_id = (
        dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, **fields).id
    )
    if entry.options.get(CONF_ALARM_NOTIFICATIONS, True):
        notifier = AlarmNotifier(hass, coordinator)
        notifier.async_start()
        entry.async_on_unload(notifier.async_stop)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: DanfossLinkConfigEntry) -> bool:
    """Unload a config entry and drop the cloud connection."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_close()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: DanfossLinkConfigEntry) -> None:
    """Forget a pause planned on a CC that is removed."""
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.planned_pause").async_remove()
