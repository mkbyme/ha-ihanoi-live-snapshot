"""Live camera entity: one per selected camera, viewable from Media > Camera.

``stream_source()`` points at live.py's paced MPEG-TS proxy, so Home Assistant's stream
component serves it as HLS and its built-in go2rtc (when loaded) as WebRTC -- the
upstream connection only runs while someone is watching. Stills reuse the last captured
snapshot rather than opening a connection for every thumbnail refresh.
"""
from __future__ import annotations

from homeassistant.components.camera import DOMAIN as ENTITY_DOMAIN, Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, PREVIEW_IMAGE_WIDTH, SIGNAL_CAMERA_UPDATED
from .device import IhanoiSnapshotAccount


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    account: IhanoiSnapshotAccount = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(IhanoiLiveCamera(account, camera_id) for camera_id in account.camera_ids)


class IhanoiLiveCamera(Camera):
    """Live view of one iHanoi camera, delayed by the configured jitter buffer."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "live"
    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_brand = "iHanoi"

    def __init__(self, account: IhanoiSnapshotAccount, camera_id: str) -> None:
        super().__init__()
        self._account = account
        self._camera_id = camera_id
        self._attr_unique_id = f"{camera_id}_live".lower()
        self.entity_id = f"{ENTITY_DOMAIN}.{camera_id}_live".lower()
        self.content_type = "image/jpeg"

    @property
    def device_info(self) -> DeviceInfo:
        return self._account.device_info(self._camera_id)

    @property
    def available(self) -> bool:
        return self._camera_id in self._account.cameras

    @property
    def is_streaming(self) -> bool:
        return self._account.live.is_streaming(self._camera_id)

    async def stream_source(self) -> str | None:
        if self._camera_id not in self._account.cameras:
            return None
        return self._account.live.stream_url(self._camera_id)

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        snapshot = self._account.snapshots.get(self._camera_id)
        if snapshot is None:
            return None
        # Thumbnails (media browser, dashboard cards) don't need the full-size frame.
        if width is not None and width <= PREVIEW_IMAGE_WIDTH and snapshot.preview:
            return snapshot.preview
        return snapshot.image or snapshot.preview

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, f"{SIGNAL_CAMERA_UPDATED}_{self._camera_id}", self._handle_camera_updated
            )
        )

    @callback
    def _handle_camera_updated(self) -> None:
        self.async_write_ha_state()
