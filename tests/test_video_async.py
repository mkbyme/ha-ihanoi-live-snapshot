"""Verify early image publication, video progress, persisted settings and cleanup."""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.number import NumberMode
from homeassistant.core import HomeAssistant

from custom_components.ihanoi_live_snapshot import api
from custom_components.ihanoi_live_snapshot.const import DOMAIN
from custom_components.ihanoi_live_snapshot.device import IhanoiSnapshotAccount
from custom_components.ihanoi_live_snapshot.number import IhanoiVideoDurationNumber
from custom_components.ihanoi_live_snapshot.select import IhanoiVideoResolutionSelect
from custom_components.ihanoi_live_snapshot.sensor import (
    IhanoiLastUpdateSensor, IhanoiVideoLastUpdateSensor, IhanoiVideoStatusSensor,
)
from custom_components.ihanoi_live_snapshot.video import cached_video_path, save_cached_video


class AsyncVideoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.hass = HomeAssistant(temporary.name)
        self.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))
        self.entry = SimpleNamespace(entry_id="test", options={}, data={"cameras": ["cam", "other"]})

        def update_entry(entry, *, options):
            entry.options = options

        self.hass.config_entries = SimpleNamespace(
            async_get_entry=lambda entry_id: self.entry,
            async_update_entry=MagicMock(side_effect=update_entry),
        )
        self.account = self.make_account()
        self.hass.data[DOMAIN] = {"test": self.account}
        self.image_sensor = IhanoiLastUpdateSensor(self.account, "cam")
        self.video_sensor = IhanoiVideoLastUpdateSensor(self.account, "cam")
        self.status_sensor = IhanoiVideoStatusSensor(self.account, "cam")

    def make_account(self):
        account = IhanoiSnapshotAccount(
            self.hass, "test", ["cam", "other"],
            camera_load_video={"cam": True},
            camera_video_duration=self.entry.options.get("camera_video_duration"),
            camera_video_resolution=self.entry.options.get("camera_video_resolution"),
            video_frame_rate=self.entry.options.get("video_frame_rate", "source"),
        )
        account.cameras = {cid: {"wss_url": "wss://example.test"} for cid in account.camera_ids}
        return account

    async def asyncTearDown(self):
        await self.account.async_shutdown()

    async def drain_capture(self):
        await asyncio.gather(*self.account._capture_tasks.values())

    async def test_per_camera_inputs_validate_bounds_and_restore_without_reloads(self):
        duration = IhanoiVideoDurationNumber(self.account, "cam")
        resolution = IhanoiVideoResolutionSelect(self.account, "cam")
        duration.async_write_ha_state = MagicMock()
        resolution.async_write_ha_state = MagicMock()
        self.assertEqual(duration.mode, NumberMode.BOX)
        self.assertEqual(duration.native_value, 10)
        self.assertEqual((duration.native_min_value, duration.native_max_value), (1, 60))
        self.assertEqual(resolution.current_option, "source")
        self.assertIn("full_hd", resolution.options)
        with patch.object(api, "async_capture_snapshot") as capture:
            for invalid in (0, 61, 1.5):
                with self.assertRaises(ValueError):
                    await duration.async_set_native_value(invalid)
            with self.assertRaises(ValueError):
                await resolution.async_select_option("8k")
            await duration.async_set_native_value(60)
            await resolution.async_select_option("full_hd")
            capture.assert_not_called()
        restored = self.make_account()
        self.assertEqual(restored.camera_video_duration("cam"), 60)
        self.assertEqual(restored.camera_video_resolution("cam"), "full_hd")
        self.assertEqual(restored.camera_video_duration("other"), 10)
        self.assertEqual(restored.camera_video_resolution("other"), "source")
        self.assertTrue(self.account.consume_reload_suppression())
        self.assertTrue(self.account.consume_reload_suppression())
        self.assertFalse(self.account.consume_reload_suppression())

    async def test_shared_fps_reaches_all_cameras_and_full_hd_is_applied(self):
        self.entry.options["video_frame_rate"] = "24"
        self.account = self.make_account()
        self.video_sensor = IhanoiVideoLastUpdateSensor(self.account, "cam")
        await self.account.async_set_camera_video_resolution("cam", "full_hd")
        await self.account.async_set_camera_load_video("other", True)

        async def capture(hass, url, **kwargs):
            self.assertEqual(kwargs["video_frame_rate"], "24")
            return api.CapturedSnapshot(b"image", b"preview", b"video", video_frame_rate=24)

        with patch.object(api, "async_capture_snapshot", side_effect=capture) as mocked:
            for cid in ("cam", "other"):
                self.assertTrue(await self.account.async_update_camera(cid))
                await self.drain_capture()
        self.assertEqual(mocked.await_args_list[0].kwargs["video_size"], (1920, 1080))
        self.assertIsNone(mocked.await_args_list[1].kwargs["video_size"])
        self.assertEqual(self.video_sensor.extra_state_attributes["frame_rate"], 24)
        restored = self.make_account()
        await restored.async_load_persisted_snapshots()
        self.assertEqual(restored.snapshots["cam"].video_frame_rate, 24)
        self.assertEqual(restored.snapshots["other"].video_frame_rate, 24)

    async def test_image_returns_early_video_status_and_completion_timestamp_are_separate(self):
        start = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone(timedelta(hours=7)))
        finish = start + timedelta(seconds=65)
        allow_processing = asyncio.Event()
        processing = asyncio.Event()
        allow_finish = asyncio.Event()
        await self.account.async_set_camera_video_duration("cam", 60)
        await self.account.async_set_camera_video_resolution("cam", "hd")

        async def capture(hass, url, **kwargs):
            self.assertEqual(kwargs["video_duration"], 60)
            self.assertEqual(kwargs["video_size"], (1280, 720))
            await kwargs["on_image"](api.CapturedSnapshot(b"image", b"preview"))
            await allow_processing.wait()
            kwargs["on_video_processing"]()
            processing.set()
            await allow_finish.wait()
            return api.CapturedSnapshot(b"image", b"preview", b"video")

        with patch.object(api, "async_capture_snapshot", side_effect=capture) as mocked, patch(
            "custom_components.ihanoi_live_snapshot.device.dt_util.now", side_effect=[start, finish]
        ):
            self.assertTrue(await asyncio.wait_for(self.account.async_update_camera("cam"), 1))
            self.assertEqual(self.image_sensor.native_value, start)
            self.assertIsNone(self.video_sensor.native_value)
            self.assertEqual(self.status_sensor.native_value, "capturing")
            # More Update presses reuse the ongoing capture instead of queuing clips.
            self.assertTrue(await self.account.async_update_camera("cam"))
            mocked.assert_awaited_once()
            allow_processing.set()
            await asyncio.wait_for(processing.wait(), 1)
            self.assertEqual(self.status_sensor.native_value, "processing")
            self.assertIsNone(self.video_sensor.native_value)
            allow_finish.set()
            await self.drain_capture()
        self.assertEqual(self.status_sensor.native_value, "ready")
        self.assertEqual(self.video_sensor.native_value, finish)
        self.assertEqual(self.image_sensor.native_value, start)
        self.assertEqual(self.video_sensor.extra_state_attributes["duration"], 60)
        self.assertEqual(self.video_sensor.extra_state_attributes["resolution"], "hd")
        self.assertEqual(cached_video_path(self.hass, "test", "cam").read_bytes(), b"video")
        restored = self.make_account()
        await restored.async_load_persisted_snapshots()
        self.assertEqual(restored.snapshots["cam"].video_last_updated, finish)
        self.assertEqual(restored.snapshots["cam"].video_status, "ready")

    async def test_async_video_error_preserves_old_clip_and_image_success(self):
        previous = datetime(2026, 12, 4, 11, 0, tzinfo=timezone.utc)
        self.account.snapshots["cam"].video_last_updated = previous
        path = cached_video_path(self.hass, "test", "cam")
        save_cached_video(path, b"old-video")
        release = asyncio.Event()

        async def capture(hass, url, **kwargs):
            await kwargs["on_image"](api.CapturedSnapshot(b"new-image", b"preview"))
            await release.wait()
            return api.CapturedSnapshot(b"new-image", b"preview", video_error="encoding failed")

        with patch.object(api, "async_capture_snapshot", side_effect=capture):
            self.assertTrue(await self.account.async_update_camera("cam"))
            self.assertEqual(self.status_sensor.native_value, "capturing")
            release.set()
            await self.drain_capture()
        self.assertEqual(self.status_sensor.native_value, "error")
        self.assertEqual(self.video_sensor.native_value, previous)
        self.assertEqual(self.video_sensor.extra_state_attributes["last_error"], "encoding failed")
        self.assertTrue(self.account.snapshots["cam"].online)
        self.assertEqual(path.read_bytes(), b"old-video")

    async def test_deleting_camera_cancels_background_work_before_removing_cache_and_settings(self):
        await self.account.async_set_camera_video_duration("cam", 20)
        await self.account.async_set_camera_video_resolution("cam", "2k")
        path = cached_video_path(self.hass, "test", "cam")
        save_cached_video(path, b"old")
        cancelled = asyncio.Event()

        async def capture(hass, url, **kwargs):
            await kwargs["on_image"](api.CapturedSnapshot(b"image", b"preview"))
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        with patch.object(api, "async_capture_snapshot", side_effect=capture):
            self.assertTrue(await self.account.async_update_camera("cam"))
            await self.account.async_remove_camera("cam")
        self.assertTrue(cancelled.is_set())
        self.assertFalse(path.exists())
        self.assertFalse(self.account._capture_tasks)
        self.assertNotIn("cam", self.entry.options["camera_video_duration"])
        self.assertNotIn("cam", self.entry.options["camera_video_resolution"])

    async def test_shutdown_cancels_capture_before_first_image(self):
        started = asyncio.Event()

        async def capture(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        with patch.object(api, "async_capture_snapshot", side_effect=capture):
            request = asyncio.create_task(self.account.async_update_camera("cam"))
            await asyncio.wait_for(started.wait(), 1)
            await self.account.async_shutdown()
            outcome = await asyncio.gather(request, return_exceptions=True)
        self.assertIsInstance(outcome[0], asyncio.CancelledError)
        self.assertEqual(self.status_sensor.native_value, "idle")
        self.assertFalse(self.account._capture_tasks)
        self.assertFalse(self.account._image_results)


if __name__ == "__main__":
    unittest.main()
