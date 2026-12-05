"""Runtime store for one iHanoi Live Snapshot config entry.

Snapshot capture itself has no coordinator: a capture happens on demand (a button press,
meant to be called from automations) and pushes its result via a per-camera dispatcher
signal, not a poll. The one thing that IS on a `DataUpdateCoordinator` timer is the camera
list/wss_url table (see `async_setup_periodic_refresh`) -- and refreshing that list, either
via that timer or via the "Update Camera List" button, also re-captures every selected
camera's snapshot (see `async_refresh_camera_list`), since a stale wss_url is exactly what
that refresh just fixed.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import api
from .const import (
    CAMERA_LIST_FILENAME,
    CONF_CAMERA_LOAD_VIDEO,
    CONF_CAMERA_QUALITY,
    CONF_CAMERA_VIDEO_DURATION,
    CONF_CAMERA_VIDEO_RESOLUTION,
    CONF_CAMERAS,
    CONF_DEVICE_MANUFACTURER,
    CONF_DEVICE_MODEL,
    DEFAULT_JPEG_QUALITY,
    DEFAULT_LIVE_BUFFER_SECONDS,
    DEFAULT_LIVE_CODEC,
    DEFAULT_LIVE_RESOLUTION,
    DEFAULT_LOAD_VIDEO,
    DEFAULT_VIDEO_DURATION_SECONDS,
    DEFAULT_VIDEO_RESOLUTION,
    DEFAULT_VIDEO_FRAME_RATE,
    DOMAIN,
    LIVE_CODEC_OPTIONS,
    MAX_LIVE_BUFFER_SECONDS,
    MAX_NAME_LENGTH,
    MAX_VIDEO_DURATION_SECONDS,
    MIN_LIVE_BUFFER_SECONDS,
    MIN_VIDEO_DURATION_SECONDS,
    SIGNAL_CAMERA_UPDATED,
    VIDEO_RESOLUTIONS,
    VIDEO_FRAME_RATE_OPTIONS,
)
from .live import LiveStreamManager
from .video import cached_video_path, prune_cached_videos, save_cached_video, video_cache_directory

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1


def _snapshot_to_json(snapshot: "CameraSnapshot") -> dict[str, Any]:
    return {
        "image": base64.b64encode(snapshot.image).decode("ascii") if snapshot.image else None,
        "preview": base64.b64encode(snapshot.preview).decode("ascii") if snapshot.preview else None,
        "last_updated": snapshot.last_updated.isoformat() if snapshot.last_updated else None,
        "last_error": snapshot.last_error,
        "online": snapshot.online,
        "video_last_updated": snapshot.video_last_updated.isoformat() if snapshot.video_last_updated else None,
        "video_last_error": snapshot.video_last_error,
        "video_capture_started_at": snapshot.video_capture_started_at.isoformat() if snapshot.video_capture_started_at else None,
        "video_duration": snapshot.video_duration,
        "video_resolution": snapshot.video_resolution,
        "video_frame_rate": snapshot.video_frame_rate,
    }


def _snapshot_from_json(data: dict[str, Any]) -> "CameraSnapshot":
    image_b64 = data.get("image")
    preview_b64 = data.get("preview")
    last_updated = data.get("last_updated")
    video_last_updated = data.get("video_last_updated")
    video_capture_started_at = data.get("video_capture_started_at")
    return CameraSnapshot(
        image=base64.b64decode(image_b64) if image_b64 else None,
        preview=base64.b64decode(preview_b64) if preview_b64 else None,
        last_updated=dt_util.parse_datetime(last_updated) if last_updated else None,
        last_error=data.get("last_error"),
        online=data.get("online"),
        video_last_updated=dt_util.parse_datetime(video_last_updated) if video_last_updated else None,
        video_last_error=data.get("video_last_error"),
        video_capture_started_at=dt_util.parse_datetime(video_capture_started_at) if video_capture_started_at else None,
        video_duration=data.get("video_duration"),
        video_resolution=data.get("video_resolution"),
        # Clips produced before FPS became configurable were always 15 fps.
        video_frame_rate=data.get("video_frame_rate", 15 if video_last_updated else None),
        video_status="error" if data.get("video_last_error") else "ready" if video_last_updated else "idle",
    )


async def async_remove_persisted_snapshots(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the on-disk snapshot cache for a removed config entry, so uninstalling
    the integration doesn't leave an orphaned file under `.storage`."""
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}_{entry_id}_snapshots").async_remove()
    directory = video_cache_directory(hass, entry_id)
    if await hass.async_add_executor_job(directory.is_dir):
        await hass.async_add_executor_job(shutil.rmtree, directory)


@dataclass
class CameraSnapshot:
    image: bytes | None = None
    preview: bytes | None = None
    """Small (see const.PREVIEW_IMAGE_WIDTH/HEIGHT) JPEG thumbnail decoded alongside
    `image` in the same capture -- backs the image_preview entity in image.py. Follows
    the same never-null-on-failure rule as `image` (see async_update_camera below)."""
    last_updated: datetime | None = None
    last_error: str | None = None
    online: bool | None = None
    """Whether the last capture attempt succeeded -- None means no attempt has been made
    yet (entry just started up), so the binary_sensor can report "unknown" rather than a
    misleading on/off before the first capture."""
    video_last_updated: datetime | None = None
    video_last_error: str | None = None
    video_capture_started_at: datetime | None = None
    video_duration: int | None = None
    video_resolution: str | None = None
    video_frame_rate: float | None = None
    video_status: str = "idle"


class IhanoiSnapshotAccount:
    """Owns the camera lookup table and the captured-image state for one entry's
    selected cameras."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        camera_ids: list[str],
        update_interval_minutes: int = 0,
        camera_quality: dict[str, int] | None = None,
        camera_load_video: dict[str, bool] | None = None,
        camera_video_duration: dict[str, int] | None = None,
        camera_video_resolution: dict[str, str] | None = None,
        config_entry: ConfigEntry | None = None,
        video_frame_rate: str = DEFAULT_VIDEO_FRAME_RATE,
        live_buffer_seconds: float = DEFAULT_LIVE_BUFFER_SECONDS,
        live_codec: str = DEFAULT_LIVE_CODEC,
        live_resolution: str = DEFAULT_LIVE_RESOLUTION,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.camera_ids = camera_ids
        self._update_interval_minutes = update_interval_minutes
        self._camera_quality = camera_quality or {}
        self._camera_load_video = {
            camera_id: enabled
            for camera_id, enabled in (camera_load_video or {}).items()
            if camera_id in camera_ids
        }
        self._camera_video_duration = dict(camera_video_duration or {})
        self._camera_video_resolution = dict(camera_video_resolution or {})
        self.video_frame_rate = (
            video_frame_rate if video_frame_rate in VIDEO_FRAME_RATE_OPTIONS else DEFAULT_VIDEO_FRAME_RATE
        )
        self._config_entry = config_entry
        self._capture_tasks: dict[str, asyncio.Task[None]] = {}
        self._image_results: dict[str, asyncio.Future[bool]] = {}
        self._camera_list_path = Path(__file__).parent / CAMERA_LIST_FILENAME
        self.cameras: dict[str, dict[str, Any]] = {}
        self.snapshots: dict[str, CameraSnapshot] = {
            camera_id: CameraSnapshot() for camera_id in camera_ids
        }
        self.coordinator: DataUpdateCoordinator[None] | None = None
        self._store: Store = Store(hass, STORAGE_VERSION, f"{DOMAIN}_{entry_id}_snapshots")
        self._pending_reload_suppressions = 0
        try:
            buffer_seconds = float(live_buffer_seconds)
        except (TypeError, ValueError):
            buffer_seconds = DEFAULT_LIVE_BUFFER_SECONDS
        self.live = LiveStreamManager(
            hass,
            self,
            max(MIN_LIVE_BUFFER_SECONDS, min(MAX_LIVE_BUFFER_SECONDS, buffer_seconds)),
            live_codec if live_codec in LIVE_CODEC_OPTIONS else DEFAULT_LIVE_CODEC,
            live_resolution if live_resolution in VIDEO_RESOLUTIONS else DEFAULT_LIVE_RESOLUTION,
        )

    async def async_load_camera_list(self) -> None:
        self.cameras = await self.hass.async_add_executor_job(
            api.load_camera_list, self._camera_list_path
        )

    async def async_load_persisted_snapshots(self) -> None:
        """Restore each selected camera's last known image/status from disk. Unlike a
        config-entry reload (which keeps this object, and therefore `self.snapshots`,
        alive in memory), a real HA restart creates a fresh IhanoiSnapshotAccount --
        without this, every camera's image/last_updated/online would reset to blank on
        every restart, not just cameras that happen to be offline at the time. Call this
        before entities are set up so they read the restored state on first render."""
        data = await self._store.async_load()
        for camera_id, raw in (data or {}).get("snapshots", {}).items():
            if camera_id in self.snapshots:
                self.snapshots[camera_id] = _snapshot_from_json(raw)
        paths = {cached_video_path(self.hass, self.entry_id, cid) for cid in self.camera_ids}
        await self.hass.async_add_executor_job(
            prune_cached_videos, video_cache_directory(self.hass, self.entry_id), paths
        )
        for camera_id, snapshot in self.snapshots.items():
            if snapshot.video_last_updated is not None and not await self.hass.async_add_executor_job(
                cached_video_path(self.hass, self.entry_id, camera_id).is_file
            ):
                snapshot.video_last_updated = None
                snapshot.video_status = "error" if snapshot.video_last_error else "idle"

    async def _async_save_snapshots(self) -> None:
        await self._store.async_save(
            {
                "snapshots": {
                    camera_id: _snapshot_to_json(snapshot)
                    for camera_id, snapshot in self.snapshots.items()
                }
            }
        )

    async def async_setup_periodic_refresh(self, entry: ConfigEntry) -> None:
        """Schedule background re-fetches of the camera list (its wss_url session tokens
        expire), on top of the manual "Update Camera List" button. The first automatic
        refresh happens after the configured interval, not during entry setup, so a Home
        Assistant restart can restore cached images without waiting on API/camera requests.
        No-op if the configured interval is 0 -- see CONF_UPDATE_INTERVAL in const.py."""
        if not self._update_interval_minutes:
            return

        coordinator = DataUpdateCoordinator[None](
            self.hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_camera_list",
            update_method=self.async_refresh_camera_list,
            update_interval=timedelta(minutes=self._update_interval_minutes),
        )
        # DataUpdateCoordinator only (re)arms its update_interval timer while it has at
        # least one listener (see async_add_listener/_schedule_refresh in HA core's
        # update_coordinator.py) -- no entity observes this coordinator directly, so this
        # permanent no-op listener keeps the configured interval firing. Registering it
        # schedules the first refresh after update_interval; config_entry=entry means HA
        # cancels it via coordinator.async_shutdown() on unload/reload.
        coordinator.async_add_listener(lambda: None)
        self.coordinator = coordinator

    async def async_refresh_camera_list(self) -> None:
        """Re-fetch the camera list from the live API, overwrite the bundled file, and
        capture a fresh snapshot for every selected camera right after -- their wss_url
        may have just changed, so there's no longer a need to also press each camera's
        own Update button by hand. A capture failure for one camera is logged, not
        raised, so it doesn't mask a otherwise-successful list refresh.

        A camera that's down disappears from the live API response entirely (this is
        the iHanoi API's own signal for "offline", not a bug on our end) -- for any
        selected camera_id missing from the freshly fetched table, carry over its
        previous entry (name/wss_url/etc.) instead of dropping it, so its name/image
        stay put and it's marked offline below rather than raising a spurious
        "not found" error or going `unavailable`."""
        table = await api.async_fetch_camera_list(self.hass)
        missing_ids = {camera_id for camera_id in self.camera_ids if camera_id not in table}
        for camera_id in missing_ids:
            cached = self.cameras.get(camera_id)
            if cached is not None:
                table[camera_id] = cached

        await self.hass.async_add_executor_job(
            api.save_camera_list, self._camera_list_path, table
        )
        self.cameras = table

        async def _refresh_one(camera_id: str) -> None:
            if camera_id in missing_ids and camera_id in self.cameras:
                # Known camera, just absent from this fetch -- don't waste a full
                # capture timeout on a wss_url we already know is stale.
                await self._mark_camera_offline(
                    camera_id, "Camera is missing from the live camera list (offline)."
                )
                return
            await self.async_update_camera(camera_id)

        results = await asyncio.gather(
            *(_refresh_one(camera_id) for camera_id in self.camera_ids),
            return_exceptions=True,
        )
        for camera_id, result in zip(self.camera_ids, results):
            if isinstance(result, Exception):
                _LOGGER.warning(
                    "Failed to refresh the snapshot for %s after a camera list update: %s",
                    camera_id,
                    result,
                )

    async def _mark_camera_offline(self, camera_id: str, reason: str) -> None:
        """Mark a selected camera offline without attempting a capture. The cached
        name (via `self.cameras`) and the last captured image are left untouched --
        only `online`/`last_error` change, and `last_updated` (the successful-capture
        timestamp) deliberately doesn't move."""
        snapshot = self.snapshots.setdefault(camera_id, CameraSnapshot())
        snapshot.online = False
        snapshot.last_error = reason
        if self.camera_load_video(camera_id):
            snapshot.video_last_error = reason
            snapshot.video_status = "error"
        async_dispatcher_send(self.hass, f"{SIGNAL_CAMERA_UPDATED}_{camera_id}")
        await self._async_save_snapshots()

    async def async_update_camera(self, camera_id: str) -> bool:
        """Return when the image is ready; optional video continues in the background.

        Updates while a capture is in progress share its image result instead of
        opening another socket or queuing more clips for the same camera.
        """
        camera = self.cameras.get(camera_id)
        if camera_id not in self.camera_ids or camera is None or not camera.get("wss_url"):
            raise RuntimeError(
                f"camera_id {camera_id!r} not found in {CAMERA_LIST_FILENAME} -- "
                "press 'Update Camera List' first."
            )
        if camera_id not in self._capture_tasks:
            image_result = asyncio.get_running_loop().create_future()
            self._image_results[camera_id] = image_result
            capture = self._async_capture_camera(camera_id, image_result)
            name = f"{DOMAIN} capture {camera_id}"
            if self._config_entry is not None:
                task = self._config_entry.async_create_background_task(
                    self.hass, capture, name, eager_start=False
                )
            else:
                task = self.hass.async_create_background_task(capture, name, eager_start=False)
            self._capture_tasks[camera_id] = task
        return await asyncio.shield(self._image_results[camera_id])

    async def _async_capture_camera(
        self, camera_id: str, image_result: asyncio.Future[bool]
    ) -> None:
        """Publish image and video independently from one capture connection."""
        snapshot = self.snapshots[camera_id]
        now = dt_util.now()
        load_video = self.camera_load_video(camera_id)
        duration = self.camera_video_duration(camera_id)
        resolution = self.camera_video_resolution(camera_id)
        frame_rate = self.video_frame_rate
        image_published = False
        if load_video:
            snapshot.video_status = "capturing"
            snapshot.video_capture_started_at = now
            snapshot.video_last_error = None
            async_dispatcher_send(self.hass, f"{SIGNAL_CAMERA_UPDATED}_{camera_id}")

        async def publish_image(captured: api.CapturedSnapshot) -> None:
            nonlocal image_published
            if not captured.image:
                raise RuntimeError("Camera returned no snapshot data.")
            snapshot.image = captured.image
            snapshot.preview = captured.preview
            snapshot.last_updated = now
            snapshot.last_error = None
            snapshot.online = True
            image_published = True
            async_dispatcher_send(self.hass, f"{SIGNAL_CAMERA_UPDATED}_{camera_id}")
            await self._async_save_snapshots()
            if not image_result.done():
                image_result.set_result(True)

        def video_processing() -> None:
            snapshot.video_status = "processing"
            async_dispatcher_send(self.hass, f"{SIGNAL_CAMERA_UPDATED}_{camera_id}")

        try:
            captured = await api.async_capture_snapshot(
                self.hass, self.cameras[camera_id]["wss_url"],
                label=now.strftime("%Y-%m-%d %H:%M:%S"),
                quality=self.camera_quality(camera_id), load_video=load_video,
                video_duration=duration, video_size=VIDEO_RESOLUTIONS[resolution],
                on_image=publish_image, on_video_processing=video_processing,
                video_frame_rate=frame_rate,
            )
            if not image_published:
                await publish_image(captured)
            if load_video:
                snapshot.video_last_error = captured.video_error
                if captured.video:
                    # Finish an in-flight atomic write before deletion/unload returns.
                    write_task = asyncio.ensure_future(self.hass.async_add_executor_job(
                        save_cached_video,
                        cached_video_path(self.hass, self.entry_id, camera_id),
                        captured.video,
                    ))
                    try:
                        await asyncio.shield(write_task)
                    except asyncio.CancelledError:
                        await asyncio.gather(write_task, return_exceptions=True)
                        raise
                    snapshot.video_last_updated = dt_util.now()
                    snapshot.video_duration = duration
                    snapshot.video_resolution = resolution
                    snapshot.video_frame_rate = captured.video_frame_rate
                elif snapshot.video_last_error is None:
                    snapshot.video_last_error = "Camera returned no video data."
                snapshot.video_status = "error" if snapshot.video_last_error else "ready"
                if snapshot.video_last_error:
                    _LOGGER.warning(
                        "Video capture failed for %s; keeping the previous clip: %s",
                        camera_id, snapshot.video_last_error,
                    )
                async_dispatcher_send(self.hass, f"{SIGNAL_CAMERA_UPDATED}_{camera_id}")
                await self._async_save_snapshots()
        except asyncio.CancelledError:
            if load_video:
                snapshot.video_status = "ready" if snapshot.video_last_updated else "idle"
            if not image_result.done():
                image_result.cancel()
            raise
        except Exception as err:  # noqa: BLE001 -- keep previous successful artifacts
            reason = str(err) or type(err).__name__
            if not image_published:
                snapshot.last_error = reason
                snapshot.online = False
            if load_video:
                snapshot.video_last_error = reason
                snapshot.video_status = "error"
            _LOGGER.warning("Capture failed for %s; keeping previous cached data: %s", camera_id, reason)
            async_dispatcher_send(self.hass, f"{SIGNAL_CAMERA_UPDATED}_{camera_id}")
            await self._async_save_snapshots()
        finally:
            if not image_result.done():
                image_result.set_result(image_published)
            self._capture_tasks.pop(camera_id, None)
            self._image_results.pop(camera_id, None)

    async def _async_cancel_capture(self, camera_id: str) -> None:
        if (task := self._capture_tasks.get(camera_id)) is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._capture_tasks.pop(camera_id, None)
            if (result := self._image_results.pop(camera_id, None)) is not None and not result.done():
                result.cancel()

    async def async_shutdown(self) -> None:
        """Stop live streams and capture callbacks before unloading or removing the cache."""
        await self.live.async_shutdown()
        await asyncio.gather(*(self._async_cancel_capture(cid) for cid in list(self._capture_tasks)))

    def camera_quality(self, camera_id: str) -> int:
        """Configured JPEG compression quality (30-100%) for one camera, falling back to
        DEFAULT_JPEG_QUALITY for a camera added before this setting existed."""
        return self._camera_quality.get(camera_id, DEFAULT_JPEG_QUALITY)

    def camera_load_video(self, camera_id: str) -> bool:
        """Return whether this camera should capture video on its next update."""
        return self._camera_load_video.get(camera_id, DEFAULT_LOAD_VIDEO)

    async def async_set_camera_load_video(self, camera_id: str, enabled: bool) -> None:
        """Persist one camera's video switch without capturing or reloading entities."""
        self._camera_load_video[camera_id] = enabled
        self._async_save_camera_option(CONF_CAMERA_LOAD_VIDEO, self._camera_load_video)

    def camera_video_duration(self, camera_id: str) -> int:
        """Video length in seconds, bounded even for manually edited stored options."""
        duration = self._camera_video_duration.get(camera_id, DEFAULT_VIDEO_DURATION_SECONDS)
        return max(MIN_VIDEO_DURATION_SECONDS, min(MAX_VIDEO_DURATION_SECONDS, int(duration)))

    async def async_set_camera_video_duration(self, camera_id: str, duration: float) -> None:
        if not MIN_VIDEO_DURATION_SECONDS <= duration <= MAX_VIDEO_DURATION_SECONDS or int(duration) != duration:
            raise ValueError("Video duration must be a whole number between 1 and 60 seconds.")
        self._camera_video_duration[camera_id] = int(duration)
        self._async_save_camera_option(CONF_CAMERA_VIDEO_DURATION, self._camera_video_duration)

    def camera_video_resolution(self, camera_id: str) -> str:
        resolution = self._camera_video_resolution.get(camera_id, DEFAULT_VIDEO_RESOLUTION)
        return resolution if resolution in VIDEO_RESOLUTIONS else DEFAULT_VIDEO_RESOLUTION

    async def async_set_camera_video_resolution(self, camera_id: str, resolution: str) -> None:
        if resolution not in VIDEO_RESOLUTIONS:
            raise ValueError(f"Unknown video resolution: {resolution}")
        self._camera_video_resolution[camera_id] = resolution
        self._async_save_camera_option(CONF_CAMERA_VIDEO_RESOLUTION, self._camera_video_resolution)

    async def async_set_camera_quality(self, camera_id: str, quality: int) -> None:
        """Apply JPEG quality immediately and persist it for the entity/options flow."""
        self._camera_quality[camera_id] = quality
        self._async_save_camera_option(CONF_CAMERA_QUALITY, self._camera_quality)

    def _async_save_camera_option(self, key: str, values: dict[str, Any]) -> None:
        """Persist a setting already applied in memory without reloading platforms.

        Each changed options write schedules one update listener. Count them so rapid
        switch toggles or quality changes all skip their corresponding reload.
        """
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return
        options = {**entry.options, key: dict(values)}
        if options == entry.options:
            return
        self._pending_reload_suppressions += 1
        self.hass.config_entries.async_update_entry(entry, options=options)

    async def async_remove_camera(self, camera_id: str) -> None:
        """Drop one camera from this entry, called from __init__.py's
        async_remove_config_entry_device (the device page's "Delete" button). Removes it
        from the camera selection and per-camera settings in entry.options -- where the
        options flow writes, so its camera dropdown stays in sync -- and from the
        persisted snapshot cache. That options write reloads the entry normally
        (no reload suppression here), so the platforms are rebuilt without this camera;
        once it's no longer selected, async_refresh_camera_list also stops carrying it
        over when it's missing from the live API."""
        await self._async_cancel_capture(camera_id)
        await self.live.async_stop(camera_id)
        self.snapshots.pop(camera_id, None)
        await self.hass.async_add_executor_job(
            cached_video_path(self.hass, self.entry_id, camera_id).unlink, True
        )
        had_quality = self._camera_quality.pop(camera_id, None) is not None
        had_video_setting = self._camera_load_video.pop(camera_id, None) is not None
        had_duration = self._camera_video_duration.pop(camera_id, None) is not None
        had_resolution = self._camera_video_resolution.pop(camera_id, None) is not None
        await self._async_save_snapshots()

        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return
        current = entry.options.get(CONF_CAMERAS, entry.data.get(CONF_CAMERAS, []))
        if camera_id not in current and not any((had_quality, had_video_setting, had_duration, had_resolution)):
            # Orphaned device of an already-deselected camera: nothing to persist, and
            # an options write would only trigger a pointless reload.
            return
        self.hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                CONF_CAMERAS: [cid for cid in current if cid != camera_id],
                CONF_CAMERA_QUALITY: dict(self._camera_quality),
                CONF_CAMERA_LOAD_VIDEO: dict(self._camera_load_video),
                CONF_CAMERA_VIDEO_DURATION: dict(self._camera_video_duration),
                CONF_CAMERA_VIDEO_RESOLUTION: dict(self._camera_video_resolution),
            },
        )

    def consume_reload_suppression(self) -> bool:
        """Called once by __init__.py's async_update_listener per options write. Returns
        True if this write was already applied in memory by a camera entity and
        therefore doesn't need a full entry reload."""
        if self._pending_reload_suppressions:
            self._pending_reload_suppressions -= 1
            return True
        return False

    def camera_display_name(self, camera_id: str) -> str:
        camera = self.cameras.get(camera_id)
        name = camera.get("name") if camera else None
        return (name or camera_id)[:MAX_NAME_LENGTH]

    def device_info(self, camera_id: str) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, camera_id)},
            name=self.camera_display_name(camera_id),
            manufacturer=CONF_DEVICE_MANUFACTURER,
            model=CONF_DEVICE_MODEL,
        )
