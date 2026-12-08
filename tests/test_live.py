"""Live camera proxy: picture grouping, jitter-buffer policy, wiring and a real ffmpeg run."""
import asyncio
import json
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp

from homeassistant.core import HomeAssistant

from custom_components.ihanoi_live_snapshot import live
from custom_components.ihanoi_live_snapshot.camera import IhanoiLiveCamera
from custom_components.ihanoi_live_snapshot.config_flow import ConfigFlow, OptionsFlowHandler
from custom_components.ihanoi_live_snapshot.const import (
    CONF_LIVE_BUFFER,
    CONF_LIVE_CODEC,
    CONF_LIVE_RESOLUTION,
    DOMAIN,
)
from custom_components.ihanoi_live_snapshot.device import CameraSnapshot, IhanoiSnapshotAccount
from custom_components.ihanoi_live_snapshot.hevc import (
    START_CODE,
    AccessUnit,
    AccessUnitAssembler,
    build_live_ffmpeg_args,
)

PREFIX = b"\x00" * 12


def nal(nal_type: int, first_slice: bool = False, payload: bytes = b"x") -> bytes:
    return PREFIX + bytes([nal_type << 1, 1, 0x80 if first_slice else 0x00]) + payload


def unit(keyframe: bool = False, size: int = 10) -> AccessUnit:
    return AccessUnit(b"\x00" * size, keyframe)


class AccessUnitAssemblerTests(unittest.TestCase):
    def test_groups_pictures_from_first_vps(self):
        assembler = AccessUnitAssembler()
        out = []
        for message in (
            nal(1, True), nal(39),  # before the first VPS: ignored
            nal(32), nal(33), nal(34), nal(39), nal(19, True), nal(19),  # 2-slice IDR
            nal(1, True), nal(1),  # 2-slice P picture
            nal(1, True),
            nal(32),  # next GOP flushes the previous picture
        ):
            out += assembler.feed(message)
        self.assertEqual([u.keyframe for u in out], [True, False, False])
        self.assertEqual(out[0].data.count(START_CODE), 6)
        self.assertEqual(out[1].data.count(START_CODE), 2)

    def test_reset_waits_for_a_new_vps(self):
        assembler = AccessUnitAssembler()
        assembler.feed(nal(32))
        assembler.feed(nal(19, True))
        assembler.reset()
        self.assertEqual(assembler.feed(nal(1, True)), [])
        self.assertEqual(assembler.feed(nal(1, True)), [])


class JitterBufferTests(unittest.TestCase):
    def make(self, seconds=3, fps=10):
        buffer = live.JitterBuffer(seconds)
        buffer.frame_rate = fps
        return buffer

    def test_waits_for_target_then_rebuffers_on_underrun(self):
        buffer = self.make()
        buffer.push(unit(True))
        for _ in range(28):
            buffer.push(unit())
        self.assertFalse(buffer.ready())
        self.assertIsNone(buffer.pop())
        buffer.push(unit())
        self.assertTrue(buffer.ready())
        for _ in range(30):
            self.assertIsNotNone(buffer.pop())
        self.assertIsNone(buffer.pop())
        self.assertTrue(buffer.buffering)
        buffer.push(unit())
        self.assertFalse(buffer.ready())

    def test_catches_up_when_far_above_target(self):
        buffer = self.make()
        for _ in range(30):
            buffer.push(unit())
        self.assertAlmostEqual(buffer.interval(), 0.1)
        for _ in range(20):
            buffer.push(unit())
        self.assertAlmostEqual(buffer.interval(), 0.1 / live.CATCH_UP_FACTOR)

    def test_overflow_drops_to_a_keyframe(self):
        buffer = self.make()
        for index in range(91):
            buffer.push(unit(keyframe=index % 10 == 0))
        self.assertTrue(buffer.frames[0].keyframe)
        self.assertGreaterEqual(len(buffer), buffer.target_frames)
        self.assertLessEqual(len(buffer), 2 * buffer.target_frames)
        self.assertEqual(buffer.bytes, 10 * len(buffer))

    def test_byte_cap_without_keyframe_clears_and_waits_for_one(self):
        buffer = live.JitterBuffer(3, max_bytes=50)
        for _ in range(6):
            buffer.push(unit())
        self.assertEqual(len(buffer), 0)
        buffer.push(unit())
        self.assertEqual(len(buffer), 0)
        buffer.push(unit(True))
        self.assertEqual(len(buffer), 1)

    def test_bitrate_of_queued_video(self):
        buffer = live.JitterBuffer(3)
        buffer.push(unit(size=1000))
        self.assertIsNone(buffer.bitrate())
        buffer.frame_rate = 10
        buffer.push(unit(size=3000))
        self.assertEqual(buffer.bitrate(), 160_000)

    def test_restart_at_keyframe(self):
        buffer = self.make()
        buffer.restart_at_keyframe()
        buffer.push(unit())
        buffer.push(unit(True))
        self.assertEqual(len(buffer), 1)


class FfmpegArgsTests(unittest.TestCase):
    def test_transcode_and_copy(self):
        args = build_live_ffmpeg_args(12.5, True, (1920, 1080))
        self.assertIn("libx264", args)
        self.assertIn("12.500000000", args)
        self.assertEqual(args[args.index("-g") + 1], "25")
        self.assertIn("min(iw,1920)", " ".join(args))
        self.assertEqual(args[args.index("-bf") + 1], "0")
        self.assertNotIn("-maxrate", args)
        capped = build_live_ffmpeg_args(25, True, None, 300_000)
        self.assertEqual(capped[capped.index("-maxrate") + 1], "300000")
        self.assertEqual(capped[capped.index("-bufsize") + 1], "600000")
        copy = build_live_ffmpeg_args(25, False, (1920, 1080))
        self.assertEqual(copy[copy.index("-c:v") + 1], "copy")
        self.assertNotIn("-vf", copy)
        self.assertEqual(copy[-3:], ["-flush_packets", "1", "pipe:1"][-3:])


class LiveWiringTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.hass = HomeAssistant(temporary.name)
        self.hass.config.api = SimpleNamespace(use_ssl=False, port=8123)
        self.account = IhanoiSnapshotAccount(
            self.hass, "entry", ["cam"], live_buffer_seconds=99, live_codec="bogus",
            live_resolution="bogus",
        )
        self.account.cameras = {"cam": {"name": "Camera", "wss_url": "wss://example"}}

    async def test_invalid_settings_fall_back_and_url_is_tokenized(self):
        manager = self.account.live
        self.assertEqual((manager.buffer_seconds, manager.codec, manager.resolution), (10, "h264", "full_hd"))
        url = manager.stream_url("cam")
        self.assertTrue(url.startswith("http://127.0.0.1:8123/api/ihanoi_live_snapshot/live/entry/cam?token="))
        self.assertTrue(manager.check_token("cam", url.rpartition("=")[2]))
        self.assertFalse(manager.check_token("cam", "wrong"))
        self.assertFalse(manager.check_token("other", url.rpartition("=")[2]))

    async def test_camera_entity(self):
        camera = IhanoiLiveCamera(self.account, "cam")
        self.assertEqual(camera.entity_id, "camera.cam_live")
        self.account.snapshots["cam"] = CameraSnapshot(image=b"full", preview=b"small")
        self.assertEqual(await camera.async_camera_image(), b"full")
        self.assertEqual(await camera.async_camera_image(320, 180), b"small")
        self.assertEqual(await camera.stream_source(), self.account.live.stream_url("cam"))
        self.assertFalse(camera.is_streaming)
        self.account.cameras = {}
        self.assertIsNone(await camera.stream_source())
        self.assertFalse(camera.available)

    async def test_view_rejects_bad_token(self):
        from aiohttp import web
        self.hass.data[DOMAIN] = {"entry": self.account}
        view = live.IhanoiLiveStreamView(self.hass)
        request = SimpleNamespace(query={"token": "nope"})
        with self.assertRaises(web.HTTPNotFound):
            await view.get(request, "entry", "cam")
        with self.assertRaises(web.HTTPNotFound):
            await view.get(request, "missing", "cam")


class LiveConfigFlowTests(unittest.IsolatedAsyncioTestCase):
    def prepare(self, flow):
        flow.hass = SimpleNamespace(async_add_executor_job=AsyncMock(return_value={"cam": {"name": "C"}}))
        return flow

    async def test_defaults_validation_and_options(self):
        flow = self.prepare(ConfigFlow())
        form = await flow.async_step_user()
        values = form["data_schema"]({"cameras": ["cam"], "update_interval_minutes": "60"})
        self.assertEqual(values[CONF_LIVE_BUFFER], 5)
        bad = await flow.async_step_user({**values, CONF_LIVE_BUFFER: 20})
        self.assertEqual(bad["errors"], {"base": "invalid_live_buffer"})
        await flow.async_step_user({**values, CONF_LIVE_BUFFER: 8.0, CONF_LIVE_CODEC: "hevc"})
        data = (await flow.async_step_quality({"quality_cam": 85}))["data"]
        self.assertEqual(
            (data[CONF_LIVE_BUFFER], data[CONF_LIVE_CODEC], data[CONF_LIVE_RESOLUTION]),
            (8, "hevc", "full_hd"),
        )

        options = self.prepare(OptionsFlowHandler(SimpleNamespace(options={}, data=data)))
        form = await options.async_step_init()
        values = form["data_schema"]({"cameras": ["cam"], "update_interval_minutes": "60"})
        self.assertEqual(values[CONF_LIVE_CODEC], "hevc")
        await options.async_step_init({**values, CONF_LIVE_RESOLUTION: "hd"})
        saved = (await options.async_step_quality({"quality_cam": 85}))["data"]
        self.assertEqual((saved[CONF_LIVE_BUFFER], saved[CONF_LIVE_RESOLUTION]), (8, "hd"))


def _hevc_messages(seconds: int, fps: int, bframes: bool = True) -> list[bytes]:
    """Encode a test pattern with libx265 and re-frame it like the iHanoi socket does."""
    annexb = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         f"testsrc=size=320x180:rate={fps}:duration={seconds}",
         "-c:v", "libx265", "-x265-params",
         f"keyint={fps}:repeat-headers=1:log-level=error" + ("" if bframes else ":bframes=0"),
         "-f", "hevc", "pipe:1"],
        check=True, capture_output=True,
    ).stdout
    nals = [part for part in annexb.replace(b"\x00\x00\x00\x01", b"\x00\x00\x01").split(b"\x00\x00\x01") if part]
    return [PREFIX + part.rstrip(b"\x00") for part in nals]


class FakeWebSocket:
    """Delivers pictures in bursts of 5 every 0.5 s (10 fps on average), then idles."""

    def __init__(self, messages):
        self._messages = list(messages)
        self._pictures = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def send_str(self, text):
        assert text == "mobile:"

    async def receive(self, timeout=None):
        if not self._messages:
            await asyncio.sleep(3600)
        message = self._messages.pop(0)
        if len(message) > 14 and (message[12] >> 1) <= 31 and message[14] & 0x80:
            self._pictures += 1
            if self._pictures % 5 == 0:
                await asyncio.sleep(0.5)
        return SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=message)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class LiveEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def run_stream(self, codec, bframes=True):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        hass = HomeAssistant(temporary.name)
        hass.async_add_executor_job = lambda fn, *args: asyncio.ensure_future(asyncio.to_thread(fn, *args))
        account = IhanoiSnapshotAccount(hass, "entry", ["cam"], live_buffer_seconds=3, live_codec=codec)
        account.cameras = {"cam": {"wss_url": "wss://example"}}
        messages = _hevc_messages(6, 10, bframes)
        session = SimpleNamespace(ws_connect=AsyncMock(return_value=FakeWebSocket(messages)))
        with patch.object(live, "async_get_clientsession", return_value=session):
            subscriber = account.live.subscribe("cam")
            self.assertTrue(account.live.is_streaming("cam"))
            loop = asyncio.get_running_loop()
            started = loop.time()
            first_chunk_at = None
            output = bytearray()
            while loop.time() - started < 7:
                try:
                    chunk = await asyncio.wait_for(subscriber.get(), 1)
                except TimeoutError:
                    continue
                if chunk is None:
                    break
                first_chunk_at = first_chunk_at or loop.time() - started
                output += chunk
            account.live.unsubscribe("cam", subscriber)
            await account.live.async_shutdown()
        self.assertFalse(account.live.is_streaming("cam"))
        # Nothing is sent before the configured buffer has filled.
        self.assertGreaterEqual(first_chunk_at, 3)
        self.assertEqual(len(output) % 188, 0)
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name,nb_read_frames", "-of", "json", "pipe:0"],
            input=bytes(output), capture_output=True, check=True,
        )
        stream = json.loads(probe.stdout)["streams"][0]
        return stream["codec_name"], int(stream["nb_read_frames"])

    async def test_h264_transcode(self):
        codec, frames = await self.run_stream("h264")
        self.assertEqual(codec, "h264")
        self.assertGreater(frames, 20)

    async def test_hevc_copy(self):
        # Passthrough is for typical surveillance streams, which have no B-frames;
        # the H.264 test above covers a source with B-frames.
        codec, frames = await self.run_stream("hevc", bframes=False)
        self.assertEqual(codec, "hevc")
        self.assertGreater(frames, 20)


if __name__ == "__main__":
    unittest.main()
