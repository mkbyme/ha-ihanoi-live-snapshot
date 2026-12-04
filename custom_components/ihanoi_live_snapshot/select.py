"""Per-camera maximum video resolution; smaller sources keep their size."""
from __future__ import annotations

from homeassistant.components.select import DOMAIN as ENTITY_DOMAIN, SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, VIDEO_RESOLUTIONS
from .device import IhanoiSnapshotAccount


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    account: IhanoiSnapshotAccount = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        IhanoiVideoResolutionSelect(account, camera_id) for camera_id in account.camera_ids
    )


class IhanoiVideoResolutionSelect(SelectEntity):
    """Keep source dimensions, or limit them while preserving the aspect ratio."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "video_resolution"
    _attr_options = list(VIDEO_RESOLUTIONS)
    _attr_icon = "mdi:video-high-definition"

    def __init__(self, account: IhanoiSnapshotAccount, camera_id: str) -> None:
        self._account = account
        self._camera_id = camera_id
        self._attr_unique_id = f"{camera_id}_video_resolution".lower()
        self.entity_id = f"{ENTITY_DOMAIN}.{camera_id}_video_resolution".lower()

    @property
    def device_info(self) -> DeviceInfo:
        return self._account.device_info(self._camera_id)

    @property
    def available(self) -> bool:
        return self._camera_id in self._account.cameras

    @property
    def current_option(self) -> str:
        return self._account.camera_video_resolution(self._camera_id)

    async def async_select_option(self, option: str) -> None:
        await self._account.async_set_camera_video_resolution(self._camera_id, option)
        self.async_write_ha_state()
