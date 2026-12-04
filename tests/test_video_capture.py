"""Check optional video capture, timeouts and independent image success."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from custom_components.ihanoi_live_snapshot import api


def packet(kind, first=False):
    return SimpleNamespace(
        type=aiohttp.WSMsgType.BINARY,
        data=bytes(12) + bytes((kind << 1, 1, 0x80 if first else 0)),
    )


class WebSocket:
    def __init__(self, messages, delay=0, hang=False):
        self.messages = iter(messages)
        self.delay = delay
        self.hang = hang
        self.send_str = AsyncMock()
        self.read_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.delay:
            await asyncio.sleep(self.delay)
        message = next(self.messages, None)
        if message is None:
            if self.hang:
                await asyncio.Event().wait()
            raise StopAsyncIteration
        self.read_count += 1
        return message


class CaptureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hass = SimpleNamespace(async_add_executor_job=AsyncMock(side_effect=lambda fn, *args: fn(*args)))
        self.messages = [packet(32), packet(33), packet(34), packet(19, True)]
        self.messages += [packet(1, True) for _ in range(20)]

    async def capture(self, ws, load_video=False, timeout=0.1, encode_error=None, on_image=None,
                      frame_rate="source", native_rate=None, duration=0.02):
        session = SimpleNamespace(ws_connect=MagicMock(return_value=ws))
        with (
            patch.object(api, "async_get_clientsession", return_value=session),
            patch.object(api, "decode_first_frame_to_image", return_value=b"jpeg"),
            patch.object(api, "detect_frame_rate", return_value=native_rate),
            patch.object(api, "encode_video_to_mp4", return_value=b"mp4", side_effect=encode_error) as encode,
        ):
            result = await api.async_capture_snapshot(
                self.hass, "wss://example.test", timeout=timeout, load_video=load_video,
                video_duration=duration, on_image=on_image, video_frame_rate=frame_rate,
            )
        return result, encode

    async def test_default_stops_at_first_keyframe_and_never_encodes_video(self):
        ws = WebSocket(self.messages)
        result, encode = await self.capture(ws)
        self.assertEqual(ws.read_count, 5)
        self.assertEqual(result.image, b"jpeg")
        self.assertEqual(result.preview, b"jpeg")
        self.assertIsNone(result.video)
        self.assertIsNone(result.video_error)
        encode.assert_not_called()
        ws.send_str.assert_awaited_once_with("mobile:")

    async def test_enabled_collects_video_on_the_same_connection(self):
        ws = WebSocket(self.messages, delay=0.005)
        result, encode = await self.capture(ws, load_video=True)
        self.assertGreater(ws.read_count, 5)
        self.assertEqual(result.video, b"mp4")
        self.assertIsNone(result.video_error)
        encode.assert_called_once()
        self.assertIsNone(encode.call_args.args[-2])

    async def test_native_timing_and_global_output_rate_are_independent(self):
        for selected in ("source", "24", "15", "10", "5"):
            with self.subTest(selected=selected):
                result, encode = await self.capture(
                    WebSocket(self.messages, delay=0.005), load_video=True,
                    frame_rate=selected, native_rate=25, duration=0.12,
                )
                self.assertIsNone(result.video_error)
                self.assertEqual(encode.call_args.args[1], 25)
                self.assertEqual(encode.call_args.args[-2], None if selected == "source" else int(selected))
                self.assertEqual(result.video_frame_rate, 25 if selected == "source" else int(selected))

    async def test_early_disconnect_keeps_image(self):
        result, encode = await self.capture(WebSocket(self.messages[:5]), load_video=True)
        self.assertEqual(result.image, b"jpeg")
        self.assertIsNone(result.video)
        self.assertIn("Connection ended", result.video_error)
        encode.assert_not_called()

    async def test_stalled_video_keeps_complete_image(self):
        result, encode = await self.capture(WebSocket(self.messages[:5], hang=True), load_video=True, timeout=0.02)
        self.assertEqual(result.image, b"jpeg")
        self.assertEqual(result.video_error, "TimeoutError")
        encode.assert_not_called()

    async def test_timeout_before_keyframe_is_a_capture_failure(self):
        with self.assertRaises(TimeoutError):
            await self.capture(WebSocket([], hang=True), load_video=True, timeout=0.01)

    async def test_encoder_failure_keeps_image(self):
        result, _ = await self.capture(
            WebSocket(self.messages, delay=0.005), load_video=True, encode_error=RuntimeError("encoder failed")
        )
        self.assertEqual(result.image, b"jpeg")
        self.assertIsNone(result.video)
        self.assertEqual(result.video_error, "encoder failed")

    async def test_image_is_published_before_video_finishes(self):
        image_ready = asyncio.Event()
        release_video = asyncio.Event()

        class PausedWebSocket(WebSocket):
            async def __anext__(self):
                if self.read_count == 5:
                    await release_video.wait()
                return await super().__anext__()

        async def on_image(result):
            self.assertEqual(result.image, b"jpeg")
            self.assertIsNone(result.video)
            image_ready.set()

        task = asyncio.create_task(self.capture(
            PausedWebSocket(self.messages, delay=0.005), load_video=True, on_image=on_image,
        ))
        try:
            await asyncio.wait_for(image_ready.wait(), 1)
            self.assertFalse(task.done())
            release_video.set()
            result, _ = await task
            self.assertEqual(result.video, b"mp4")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
