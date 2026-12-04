"""Camera/quality options must preserve per-camera video switch settings."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from custom_components.ihanoi_live_snapshot.config_flow import ConfigFlow, OptionsFlowHandler
from custom_components.ihanoi_live_snapshot.const import CONF_CAMERA_LOAD_VIDEO, CONF_VIDEO_FRAME_RATE


class VideoConfigTests(unittest.IsolatedAsyncioTestCase):
    def prepare(self, flow):
        flow.hass = SimpleNamespace(async_add_executor_job=AsyncMock(return_value={
            "cam": {"name": "Camera"}, "new": {"name": "New camera"},
        }))
        return flow

    async def finish(self, flow, method, cameras=None):
        cameras = cameras or ["cam"]
        result = await method({"cameras": cameras, "update_interval_minutes": "60"})
        self.assertEqual(result["step_id"], "quality")
        result = await flow.async_step_quality({f"quality_{cid}": 85 for cid in cameras})
        self.assertNotIn("load_video", result["data"])
        return result["data"]

    async def test_new_setup_has_no_global_video_flag(self):
        flow = self.prepare(ConfigFlow())
        form = await flow.async_step_user()
        self.assertNotIn("load_video", form["data_schema"]({"cameras": ["cam"]}))
        data = await self.finish(flow, flow.async_step_user)
        self.assertEqual(data.get(CONF_CAMERA_LOAD_VIDEO, {}), {})
        self.assertEqual(data[CONF_VIDEO_FRAME_RATE], "source")

    async def test_old_global_setting_does_not_enable_camera_switches(self):
        flow = self.prepare(OptionsFlowHandler(SimpleNamespace(
            options={"load_video": True}, data={"cameras": ["cam"]},
        )))
        form = await flow.async_step_init()
        self.assertNotIn("load_video", form["data_schema"]({}))
        data = await self.finish(flow, flow.async_step_init)
        self.assertEqual(data[CONF_CAMERA_LOAD_VIDEO], {"cam": False})

    async def test_options_preserve_switches_prune_deselected_and_default_new_camera_off(self):
        flow = self.prepare(OptionsFlowHandler(SimpleNamespace(
            options={CONF_CAMERA_LOAD_VIDEO: {"cam": True, "removed": True}},
            data={"cameras": ["cam", "removed"], CONF_CAMERA_LOAD_VIDEO: {"cam": False}},
        )))
        data = await self.finish(flow, flow.async_step_init, ["cam", "new"])
        self.assertEqual(data[CONF_CAMERA_LOAD_VIDEO], {"cam": True, "new": False})

    async def test_options_read_latest_switch_value_when_submitted(self):
        entry = SimpleNamespace(options={CONF_CAMERA_LOAD_VIDEO: {"cam": False}}, data={"cameras": ["cam"]})
        flow = self.prepare(OptionsFlowHandler(entry))
        await flow.async_step_init({"cameras": ["cam"], "update_interval_minutes": "60"})
        entry.options = {CONF_CAMERA_LOAD_VIDEO: {"cam": True}}
        result = await flow.async_step_quality({"quality_cam": 85})
        self.assertEqual(result["data"][CONF_CAMERA_LOAD_VIDEO], {"cam": True})

    async def test_duration_and_resolution_survive_options_and_deselection(self):
        flow = self.prepare(OptionsFlowHandler(SimpleNamespace(
            options={
                "camera_video_duration": {"cam": 60, "removed": 20},
                "camera_video_resolution": {"cam": "2k", "removed": "hd"},
            },
            data={"cameras": ["cam", "removed"]},
        )))
        data = await self.finish(flow, flow.async_step_init, ["cam", "new"])
        self.assertEqual(data["camera_video_duration"], {"cam": 60})
        self.assertEqual(data["camera_video_resolution"], {"cam": "2k"})

    async def test_global_fps_dropdown_validates_and_survives_options(self):
        for selected in ("source", "24", "15", "10", "5"):
            with self.subTest(selected=selected):
                flow = self.prepare(ConfigFlow())
                form = await flow.async_step_user()
                schema = form["data_schema"]
                values = schema({"cameras": ["cam"], CONF_VIDEO_FRAME_RATE: selected})
                await flow.async_step_user(values)
                created = await flow.async_step_quality({"quality_cam": 85})
                self.assertEqual(created["data"][CONF_VIDEO_FRAME_RATE], selected)
                entry = SimpleNamespace(data=created["data"], options={CONF_VIDEO_FRAME_RATE: selected})
                options = self.prepare(OptionsFlowHandler(entry))
                saved = await self.finish(options, options.async_step_init)
                self.assertEqual(saved[CONF_VIDEO_FRAME_RATE], selected)
                # Camera entity writes and a later visit to the options form keep
                # the shared FPS setting instead of reverting to its default.
                options = self.prepare(OptionsFlowHandler(SimpleNamespace(data=entry.data, options=saved)))
                form = await options.async_step_init()
                self.assertEqual(form["data_schema"]({})[CONF_VIDEO_FRAME_RATE], selected)
        flow = self.prepare(ConfigFlow())
        invalid = await flow.async_step_user({
            "cameras": ["cam"], "update_interval_minutes": "60", CONF_VIDEO_FRAME_RATE: "60",
        })
        self.assertEqual(invalid["errors"], {"base": "invalid_video_frame_rate"})


if __name__ == "__main__":
    unittest.main()
