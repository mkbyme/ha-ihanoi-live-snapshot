"""Exercise per-camera controls, persistence and changes during video capture."""
import asyncio
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant

from custom_components.ihanoi_live_snapshot import api, async_update_listener
from custom_components.ihanoi_live_snapshot.const import CONF_CAMERA_LOAD_VIDEO, DOMAIN
from custom_components.ihanoi_live_snapshot.device import IhanoiSnapshotAccount
from custom_components.ihanoi_live_snapshot.switch import async_setup_entry
from custom_components.ihanoi_live_snapshot.video import cached_video_path


class VideoSwitchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.hass = HomeAssistant(temporary.name)
        self.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))
        self.entry = SimpleNamespace(entry_id="test", options={"camera_quality": {"one": 80}})

        def update_entry(entry, *, options):
            entry.options = options

        self.hass.config_entries = SimpleNamespace(
            async_get_entry=lambda entry_id: self.entry,
            async_update_entry=MagicMock(side_effect=update_entry),
            async_reload=AsyncMock(),
        )
        self.account = self.make_account()
        self.hass.data[DOMAIN] = {"test": self.account}
        added = []
        await async_setup_entry(self.hass, self.entry, lambda entities: added.extend(entities))
        self.switches = {entity.entity_id: entity for entity in added}
        for entity in added:
            entity.async_write_ha_state = MagicMock()
        self.one = self.switches["switch.one_snapshot_video"]
        self.two = self.switches["switch.two_snapshot_video"]

    async def asyncTearDown(self):
        await self.account.async_shutdown()

    async def update_camera(self, camera_id):
        result = await self.account.async_update_camera(camera_id)
        await asyncio.gather(*self.account._capture_tasks.values())
        return result

    def make_account(self, camera_ids=None):
        account = IhanoiSnapshotAccount(
            self.hass, "test", camera_ids or ["one", "two"],
            camera_load_video=self.entry.options.get(CONF_CAMERA_LOAD_VIDEO),
        )
        account.cameras = {cid: {"name": cid, "wss_url": f"wss://{cid}"} for cid in account.camera_ids}
        return account

    async def test_each_camera_defaults_off_and_toggle_does_not_capture(self):
        self.assertEqual(len(self.switches), 2)
        self.assertFalse(self.one.is_on)
        self.assertFalse(self.two.is_on)
        self.assertEqual(self.one.device_info.identifiers, {(DOMAIN, "one")})
        with patch.object(api, "async_capture_snapshot") as capture:
            await self.one.async_turn_on()
            self.assertTrue(self.one.is_on)
            self.assertFalse(self.two.is_on)
            await self.one.async_turn_off()
            self.assertFalse(self.one.is_on)
            capture.assert_not_called()

    async def test_update_uses_only_its_own_camera_flag(self):
        await self.one.async_turn_on()

        async def capture(hass, url, **kwargs):
            return api.CapturedSnapshot(b"image", b"preview", b"video" if kwargs["load_video"] else None)

        with patch.object(api, "async_capture_snapshot", side_effect=capture) as mocked:
            await self.update_camera("one")
            await self.update_camera("two")
        self.assertEqual([call.kwargs["load_video"] for call in mocked.call_args_list], [True, False])
        self.assertTrue(cached_video_path(self.hass, "test", "one").is_file())
        self.assertFalse(cached_video_path(self.hass, "test", "two").exists())
        self.assertEqual(self.account.snapshots["two"].image, b"image")

    async def test_flags_survive_recreation_and_new_cameras_default_off(self):
        await self.one.async_turn_on()
        restored = self.make_account(["one", "two", "new"])
        self.assertTrue(restored.camera_load_video("one"))
        self.assertFalse(restored.camera_load_video("two"))
        self.assertFalse(restored.camera_load_video("new"))
        self.assertEqual(self.entry.options["camera_quality"], {"one": 80})

    async def test_rapid_switch_changes_skip_reloads_and_repeated_value_does_not_write(self):
        await self.one.async_turn_on()
        await self.two.async_turn_on()
        await self.one.async_turn_off()
        await self.one.async_turn_off()
        self.assertEqual(self.hass.config_entries.async_update_entry.call_count, 3)
        for _ in range(3):
            await async_update_listener(self.hass, self.entry)
        self.hass.config_entries.async_reload.assert_not_called()
        await async_update_listener(self.hass, self.entry)
        self.hass.config_entries.async_reload.assert_awaited_once_with("test")

    async def test_switch_change_during_capture_applies_to_next_update(self):
        await self.one.async_turn_on()

        async def capture(hass, url, **kwargs):
            await self.one.async_turn_off()
            return api.CapturedSnapshot(b"image", b"preview", b"video" if kwargs["load_video"] else None)

        with patch.object(api, "async_capture_snapshot", side_effect=capture) as mocked:
            await self.update_camera("one")
            path = cached_video_path(self.hass, "test", "one")
            self.assertEqual(path.read_bytes(), b"video")
            await self.update_camera("one")
        self.assertEqual([call.kwargs["load_video"] for call in mocked.call_args_list], [True, False])
        self.assertEqual(path.read_bytes(), b"video")
        self.assertFalse(self.one.is_on)


if __name__ == "__main__":
    unittest.main()
