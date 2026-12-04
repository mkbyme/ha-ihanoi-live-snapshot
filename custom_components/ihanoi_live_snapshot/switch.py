"""Per-camera switch for optional video capture on the next snapshot update."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import DOMAIN as ENTITY_DOMAIN, SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .device import IhanoiSnapshotAccount


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    account: IhanoiSnapshotAccount = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        IhanoiSnapshotVideoSwitch(account, camera_id) for camera_id in account.camera_ids
    )


class IhanoiSnapshotVideoSwitch(SwitchEntity):
    """Control whether updates capture both an image and a video clip."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "snapshot_video"
    _attr_icon = "mdi:video"

    def __init__(self, account: IhanoiSnapshotAccount, camera_id: str) -> None:
        self._account = account
        self._camera_id = camera_id
        self._attr_unique_id = f"{camera_id}_snapshot_video".lower()
        self.entity_id = f"{ENTITY_DOMAIN}.{camera_id}_snapshot_video".lower()

    @property
    def device_info(self) -> DeviceInfo:
        return self._account.device_info(self._camera_id)

    @property
    def available(self) -> bool:
        return self._camera_id in self._account.cameras

    @property
    def is_on(self) -> bool:
        return self._account.camera_load_video(self._camera_id)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._account.async_set_camera_load_video(self._camera_id, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._account.async_set_camera_load_video(self._camera_id, False)
        self.async_write_ha_state()
