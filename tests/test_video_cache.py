"""Validate cache persistence, replacement, cleanup and media access with HA types."""
from pathlib import Path
import asyncio
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web

from homeassistant.components.media_source import MediaSourceItem, Unresolvable
from homeassistant.core import HomeAssistant

from custom_components.ihanoi_live_snapshot import api
from custom_components.ihanoi_live_snapshot.const import DOMAIN
from custom_components.ihanoi_live_snapshot.device import IhanoiSnapshotAccount, async_remove_persisted_snapshots
from custom_components.ihanoi_live_snapshot.media_source import IhanoiSnapshotMediaSource
from custom_components.ihanoi_live_snapshot.video import IhanoiSnapshotVideoView, cached_video_path, save_cached_video


class VideoCacheTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.hass = HomeAssistant(self.temporary.name)
        # Execute small disk operations directly in these tests; the production
        # code still submits every file/subprocess operation to HA's executor.
        self.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))
        self.hass.config_entries = SimpleNamespace(async_get_entry=lambda entry_id: None)
        self.account = self.make_account(camera_load_video={"cam": True})
        self.hass.data[DOMAIN] = {"test": self.account}

    async def asyncTearDown(self):
        await self.account.async_shutdown()

    def make_account(self, camera_load_video=None, camera_ids=None):
        account = IhanoiSnapshotAccount(self.hass, "test", camera_ids or ["cam"], camera_load_video=camera_load_video)
        account.cameras = {cid: {"name": cid, "wss_url": "wss://example.test"} for cid in account.camera_ids}
        return account

    async def update(self, result):
        with patch.object(api, "async_capture_snapshot", return_value=result) as capture:
            self.assertTrue(await self.account.async_update_camera("cam"))
            await asyncio.gather(*self.account._capture_tasks.values())
        return capture

    async def test_replaces_one_file_and_restores_from_real_ha_store(self):
        await self.update(api.CapturedSnapshot(b"image1", b"preview1", b"video1"))
        await self.update(api.CapturedSnapshot(b"image2", b"preview2", b"video2"))
        path = cached_video_path(self.hass, "test", "cam")
        self.assertEqual(path.read_bytes(), b"video2")
        self.assertEqual(list(path.parent.iterdir()), [path])
        restored = self.make_account(camera_load_video={"cam": True})
        await restored.async_load_persisted_snapshots()
        self.assertEqual(restored.snapshots["cam"].image, b"image2")
        self.assertEqual(restored.snapshots["cam"].preview, b"preview2")
        self.assertEqual(restored.snapshots["cam"].video_last_updated, self.account.snapshots["cam"].video_last_updated)

    async def test_video_failure_updates_image_and_keeps_old_clip(self):
        await self.update(api.CapturedSnapshot(b"old", b"old", b"video"))
        previous = self.account.snapshots["cam"].video_last_updated
        await self.update(api.CapturedSnapshot(b"new", b"new", video_error="encoder failed"))
        snapshot = self.account.snapshots["cam"]
        self.assertEqual(snapshot.image, b"new")
        self.assertTrue(snapshot.online)
        self.assertIsNone(snapshot.last_error)
        self.assertEqual(snapshot.video_last_error, "encoder failed")
        self.assertEqual(snapshot.video_last_updated, previous)
        self.assertEqual(cached_video_path(self.hass, "test", "cam").read_bytes(), b"video")

    async def test_write_failure_preserves_previous_file_and_image_success(self):
        await self.update(api.CapturedSnapshot(b"old", b"old", b"old-video"))
        previous = self.account.snapshots["cam"].video_last_updated
        with patch.object(Path, "replace", side_effect=OSError("disk full")):
            await self.update(api.CapturedSnapshot(b"new", b"new", b"new-video"))
        path = cached_video_path(self.hass, "test", "cam")
        self.assertEqual(path.read_bytes(), b"old-video")
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(self.account.snapshots["cam"].image, b"new")
        self.assertEqual(self.account.snapshots["cam"].video_last_updated, previous)
        self.assertEqual(self.account.snapshots["cam"].video_last_error, "disk full")

    async def test_disabled_by_default_and_old_image_only_cache_is_readable(self):
        self.account = self.make_account()
        capture = await self.update(api.CapturedSnapshot(b"image", b"preview"))
        self.assertFalse(capture.call_args.kwargs["load_video"])
        restored = self.make_account()
        await restored.async_load_persisted_snapshots()
        self.assertEqual(restored.snapshots["cam"].image, b"image")
        self.assertIsNone(restored.snapshots["cam"].video_last_updated)
        self.assertFalse(cached_video_path(self.hass, "test", "cam").exists())

    async def test_camera_failure_keeps_both_previous_image_and_video(self):
        await self.update(api.CapturedSnapshot(b"old", b"old", b"video"))
        previous = self.account.snapshots["cam"].last_updated
        with patch.object(api, "async_capture_snapshot", side_effect=TimeoutError("offline")):
            self.assertFalse(await self.account.async_update_camera("cam"))
        snapshot = self.account.snapshots["cam"]
        self.assertEqual(snapshot.image, b"old")
        self.assertEqual(snapshot.last_updated, previous)
        self.assertFalse(snapshot.online)
        self.assertEqual(cached_video_path(self.hass, "test", "cam").read_bytes(), b"video")

    async def test_disabling_video_updates_only_image_and_keeps_previous_clip(self):
        await self.update(api.CapturedSnapshot(b"old", b"old", b"video"))
        previous = self.account.snapshots["cam"].video_last_updated
        await self.account.async_set_camera_load_video("cam", False)
        capture = await self.update(api.CapturedSnapshot(b"new", b"new"))
        self.assertFalse(capture.call_args.kwargs["load_video"])
        self.assertEqual(self.account.snapshots["cam"].image, b"new")
        self.assertEqual(self.account.snapshots["cam"].video_last_updated, previous)
        self.assertEqual(cached_video_path(self.hass, "test", "cam").read_bytes(), b"video")

    async def test_deselection_and_entry_removal_delete_clips(self):
        await self.update(api.CapturedSnapshot(b"image", b"preview", b"video"))
        stale = cached_video_path(self.hass, "test", "deselected")
        save_cached_video(stale, b"stale-video")
        restored = self.make_account()
        await restored.async_load_persisted_snapshots()
        self.assertFalse(stale.exists())
        selected = cached_video_path(self.hass, "test", "cam")
        self.assertTrue(selected.exists())
        await async_remove_persisted_snapshots(self.hass, "test")
        self.assertFalse(selected.parent.exists())
        self.assertIsNone(await self.make_account()._store.async_load())

    async def test_deleted_video_is_not_advertised_after_restart(self):
        await self.update(api.CapturedSnapshot(b"image", b"preview", b"video"))
        cached_video_path(self.hass, "test", "cam").unlink()
        restored = self.make_account()
        await restored.async_load_persisted_snapshots()
        self.assertIsNone(restored.snapshots["cam"].video_last_updated)

    async def test_media_browser_and_view_use_cache_and_reject_unknown_ids(self):
        source = IhanoiSnapshotMediaSource(self.hass)
        root = MediaSourceItem(self.hass, DOMAIN, "", None)
        self.assertEqual((await source.async_browse_media(root)).children, [])
        await self.update(api.CapturedSnapshot(b"image", b"preview", b"video"))
        children = (await source.async_browse_media(root)).children
        self.assertEqual(len(children), 1)
        item = MediaSourceItem(self.hass, DOMAIN, "test/cam", None)
        media = await source.async_resolve_media(item)
        self.assertEqual(media.mime_type, "video/mp4")
        self.assertEqual(media.url, f"/api/{DOMAIN}/video/test/cam")
        view = IhanoiSnapshotVideoView(self.hass)
        self.assertTrue(view.requires_auth)
        response = await view.get(MagicMock(), "test", "cam")
        self.assertIsInstance(response, web.FileResponse)
        self.assertEqual(response.headers["Content-Type"], "video/mp4")
        for entry, camera in (("unknown", "cam"), ("test", "../cam"), ("test", "removed")):
            with self.assertRaises(web.HTTPNotFound):
                await view.get(MagicMock(), entry, camera)
            with self.assertRaises(Unresolvable):
                await source.async_resolve_media(MediaSourceItem(self.hass, DOMAIN, f"{entry}/{camera}", None))

    async def test_device_deletion_removes_its_clip(self):
        await self.update(api.CapturedSnapshot(b"image", b"preview", b"video"))
        entry = SimpleNamespace(options={}, data={"cameras": ["cam"]})
        self.hass.config_entries = SimpleNamespace(async_get_entry=lambda entry_id: entry, async_update_entry=MagicMock())
        await self.account.async_remove_camera("cam")
        self.assertFalse(cached_video_path(self.hass, "test", "cam").exists())
        options = self.hass.config_entries.async_update_entry.call_args.kwargs["options"]
        self.assertEqual(options["camera_load_video"], {})


if __name__ == "__main__":
    unittest.main()
