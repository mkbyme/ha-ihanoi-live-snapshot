"""Live camera proxy: one paced upstream per camera, fanned out as MPEG-TS over HTTP.

Pipeline per viewed camera:
    iHanoi WSS -> AccessUnitAssembler -> JitterBuffer -> ffmpeg stdin (paced at the
    native frame rate) -> MPEG-TS on stdout -> every HTTP subscriber.

The camera entity's ``stream_source()`` points at the HTTP endpoint below, so Home
Assistant's own stream component (HLS) and its built-in go2rtc (WebRTC) both consume it
like any other camera URL. The upstream connection and ffmpeg only run while at least one
subscriber is attached (plus a short grace period), and are shared between subscribers.

The jitter buffer deliberately plays ``buffer_seconds`` behind the source: the iHanoi
server delivers pictures in bursts and sometimes stalls, so pictures are queued until
that much video is buffered and then released one per frame interval. A brief stall or
even a reconnect is absorbed by the buffer instead of freezing the player.
"""
from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import hmac
import logging
import math
import secrets
from typing import TYPE_CHECKING, Any

import aiohttp
from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    CLIENT_HELLO,
    DEFAULT_CAPTURE_TIMEOUT,
    DOMAIN,
    LIVE_BITRATE_FACTOR,
    LIVE_IDLE_TIMEOUT,
    MAX_LIVE_BUFFER_BYTES,
    MIN_LIVE_BITRATE,
    SIGNAL_CAMERA_UPDATED,
    VIDEO_RESOLUTIONS,
    WS_USER_AGENT,
)
from .hevc import AccessUnit, AccessUnitAssembler, build_live_ffmpeg_args, detect_frame_rate

if TYPE_CHECKING:
    from .device import IhanoiSnapshotAccount

_LOGGER = logging.getLogger(__name__)

TS_PACKET_SIZE = 188
FALLBACK_FRAME_RATE = 25.0
# Play slightly faster while well above the target, so latency stays bounded when the
# source bursts or its clock runs a little fast. 5% is not noticeable when watching.
CATCH_UP_FACTOR = 1.05
_SUBSCRIBER_QUEUE_SIZE = 1024
_MAX_CONNECT_FAILURES = 4
_RECONNECT_DELAYS = (1, 2, 5, 10)
# No message for this long means the upstream is dead even if the socket isn't closed.
_READ_IDLE_TIMEOUT = 15


class JitterBuffer:
    """Queue complete pictures and decide when and how fast to release them.

    Pure bookkeeping (no I/O or clocks), so the playback policy can be tested directly:
    - nothing is released until ``target_seconds`` of video is buffered;
    - an underrun (buffer emptied) re-enters buffering instead of releasing frames as
      they trickle in, which is what makes a stall look like one pause, not a stutter;
    - above 1.5x the target, frames are released ``CATCH_UP_FACTOR`` faster;
    - above 3x the target (or the byte cap), the oldest frames are dropped up to a
      keyframe, so the decoder never receives a picture whose references are missing.
    """

    def __init__(self, target_seconds: float, max_bytes: int = MAX_LIVE_BUFFER_BYTES) -> None:
        self.target_seconds = target_seconds
        self.frame_rate: float | None = None
        self.frames: deque[AccessUnit] = deque()
        self.bytes = 0
        self.buffering = True
        self.dropped = 0
        self._max_bytes = max_bytes
        self._need_keyframe = False

    def __len__(self) -> int:
        return len(self.frames)

    @property
    def target_frames(self) -> int:
        return max(1, math.ceil(self.target_seconds * (self.frame_rate or FALLBACK_FRAME_RATE)))

    def push(self, unit: AccessUnit) -> None:
        if self._need_keyframe:
            if not unit.keyframe:
                self.dropped += 1
                return
            self._need_keyframe = False
        self.frames.append(unit)
        self.bytes += len(unit.data)
        if self.bytes > self._max_bytes or (
            self.frame_rate is not None and len(self.frames) > 3 * self.target_frames
        ):
            self._trim()

    def restart_at_keyframe(self) -> None:
        """After an upstream reconnect, ignore anything until the next keyframe."""
        self._need_keyframe = True

    def _trim(self) -> None:
        keyframes = [i for i, unit in enumerate(self.frames) if unit.keyframe and i > 0]
        if not keyframes:
            if self.bytes > self._max_bytes:
                self.dropped += len(self.frames)
                self.frames.clear()
                self.bytes = 0
                self.buffering = True
                self._need_keyframe = True
            return
        goal = len(self.frames) - self.target_frames
        cut = max((i for i in keyframes if i <= goal), default=keyframes[0])
        for _ in range(cut):
            self.bytes -= len(self.frames.popleft().data)
        self.dropped += cut

    def ready(self) -> bool:
        """Whether frames may be released now; leaves buffering once the target is met."""
        if self.buffering and self.frame_rate is not None and len(self.frames) >= self.target_frames:
            self.buffering = False
        return not self.buffering

    def pop(self) -> AccessUnit | None:
        if self.buffering:
            return None
        if not self.frames:
            self.buffering = True
            return None
        unit = self.frames.popleft()
        self.bytes -= len(unit.data)
        return unit

    def bitrate(self) -> int | None:
        """Bits per second of the queued video, i.e. the source's recent bitrate."""
        if self.frame_rate is None or not self.frames:
            return None
        return round(self.bytes * 8 * self.frame_rate / len(self.frames))

    def interval(self) -> float:
        """Seconds until the next frame should be released."""
        rate = self.frame_rate or FALLBACK_FRAME_RATE
        if len(self.frames) > 1.5 * self.target_frames:
            rate *= CATCH_UP_FACTOR
        return 1 / rate


class LiveSubscriber:
    """One HTTP client's queue of MPEG-TS chunks; ``None`` marks the end of the stream."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue(_SUBSCRIBER_QUEUE_SIZE)
        self.closed = False

    def put(self, chunk: bytes) -> None:
        if self.closed:
            return
        try:
            self._queue.put_nowait(chunk)
        except asyncio.QueueFull:
            # A client that can't keep up is disconnected rather than stalling everyone;
            # HA's stream worker reconnects on its own.
            _LOGGER.debug("Live stream client fell behind; disconnecting it")
            self.close()

    def close(self) -> None:
        self.closed = True
        while not self._queue.empty():
            self._queue.get_nowait()
        self._queue.put_nowait(None)

    async def get(self) -> bytes | None:
        return await self._queue.get()


class LiveStream:
    """The shared upstream connection, jitter buffer and ffmpeg for one camera."""

    def __init__(self, manager: LiveStreamManager, camera_id: str) -> None:
        self._manager = manager
        self._hass = manager.hass
        self.camera_id = camera_id
        self.subscribers: set[LiveSubscriber] = set()
        self._task: asyncio.Task[None] | None = None
        self._idle_handle: asyncio.TimerHandle | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def add(self, subscriber: LiveSubscriber) -> None:
        self.subscribers.add(subscriber)
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        if self._task is None:
            self._task = self._hass.async_create_background_task(
                self._async_run(), f"{DOMAIN} live {self.camera_id}"
            )
            # Lets the camera entity report its "streaming" state.
            async_dispatcher_send(self._hass, f"{SIGNAL_CAMERA_UPDATED}_{self.camera_id}")

    def remove(self, subscriber: LiveSubscriber) -> None:
        self.subscribers.discard(subscriber)
        if not self.subscribers and self.running and self._idle_handle is None:
            self._idle_handle = self._hass.loop.call_later(LIVE_IDLE_TIMEOUT, self._idle_expired)

    def _idle_expired(self) -> None:
        self._idle_handle = None
        if not self.subscribers and self._task is not None:
            _LOGGER.debug("Stopping idle live stream for %s", self.camera_id)
            self._task.cancel()

    async def async_stop(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _broadcast(self, chunk: bytes) -> None:
        for subscriber in list(self.subscribers):
            subscriber.put(chunk)

    async def _async_run(self) -> None:
        buffer = JitterBuffer(self._manager.buffer_seconds)
        state: dict[str, Any] = {
            "first_arrival": None, "last_arrival": None, "count": 0,
            "detect": None, "reader_done": False,
        }
        new_data = asyncio.Event()
        process: asyncio.subprocess.Process | None = None
        ffmpeg_errors: deque[str] = deque(maxlen=5)

        async def read_upstream() -> None:
            loop = asyncio.get_running_loop()
            assembler = AccessUnitAssembler()
            failures = 0
            try:
                while True:
                    camera = self._manager.account.cameras.get(self.camera_id) or {}
                    wss_url = camera.get("wss_url")
                    received = False
                    try:
                        if not wss_url:
                            raise RuntimeError("Camera has no wss_url; update the camera list.")
                        assembler.reset()
                        session = async_get_clientsession(self._hass)
                        async with asyncio.timeout(DEFAULT_CAPTURE_TIMEOUT):
                            ws = await session.ws_connect(
                                wss_url, headers={"User-Agent": WS_USER_AGENT}
                            )
                        async with ws:
                            await ws.send_str(CLIENT_HELLO)
                            while True:
                                msg = await ws.receive(timeout=_READ_IDLE_TIMEOUT)
                                if msg.type != aiohttp.WSMsgType.BINARY:
                                    if msg.type in (
                                        aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING,
                                        aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR,
                                    ):
                                        break
                                    continue
                                for unit in assembler.feed(msg.data):
                                    now = loop.time()
                                    if state["first_arrival"] is None:
                                        state["first_arrival"] = now
                                        state["detect"] = asyncio.ensure_future(
                                            self._hass.async_add_executor_job(
                                                detect_frame_rate, unit.data
                                            )
                                        )
                                    state["last_arrival"] = now
                                    state["count"] += 1
                                    buffer.push(unit)
                                    received = True
                                    failures = 0
                                    new_data.set()
                        reason = "connection closed"
                    except (aiohttp.ClientError, TimeoutError, RuntimeError) as err:
                        reason = str(err) or type(err).__name__
                    if not received:
                        failures += 1
                        if failures >= _MAX_CONNECT_FAILURES:
                            _LOGGER.warning(
                                "Live stream for %s stopped: no video after %d attempts (%s). "
                                "The camera may be offline or its wss_url expired; press "
                                "'Update Camera List'.",
                                self.camera_id, failures, reason,
                            )
                            return
                    delay = _RECONNECT_DELAYS[min(max(failures - 1, 0), len(_RECONNECT_DELAYS) - 1)]
                    _LOGGER.debug(
                        "Live upstream for %s ended (%s); reconnecting in %ss",
                        self.camera_id, reason, delay,
                    )
                    buffer.restart_at_keyframe()
                    await asyncio.sleep(delay)
            finally:
                state["reader_done"] = True
                new_data.set()

        async def resolve_frame_rate() -> float:
            rate = None
            if (detect := state["detect"]) is not None:
                with contextlib.suppress(Exception):
                    rate = await asyncio.wait_for(asyncio.shield(detect), 5)
            if rate is None and state["count"] > 1:
                span = state["last_arrival"] - state["first_arrival"]
                if span > 0:
                    rate = (state["count"] - 1) / span
            if rate is None or not 0.1 <= rate <= 240:
                rate = FALLBACK_FRAME_RATE
            _LOGGER.debug("Live stream for %s paced at %.3f fps", self.camera_id, rate)
            return rate

        async def wait_for_data(timeout: float) -> None:
            new_data.clear()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(timeout):
                    await new_data.wait()

        async def pump(stdout: asyncio.StreamReader) -> None:
            pending = b""
            while chunk := await stdout.read(65536):
                pending += chunk
                usable = len(pending) - len(pending) % TS_PACKET_SIZE
                if usable:
                    # Whole TS packets only, so a subscriber joining mid-stream starts
                    # on a packet boundary and its demuxer resyncs immediately.
                    self._broadcast(pending[:usable])
                    pending = pending[usable:]

        async def drain_stderr(stderr: asyncio.StreamReader) -> None:
            while line := await stderr.readline():
                text = line.decode(errors="replace").rstrip()
                ffmpeg_errors.append(text)
                _LOGGER.debug("ffmpeg live %s: %s", self.camera_id, text)

        async def pace(group: asyncio.TaskGroup) -> None:
            nonlocal process
            loop = asyncio.get_running_loop()
            next_time: float | None = None
            while True:
                if buffer.frame_rate is None:
                    first = state["first_arrival"]
                    if first is not None and loop.time() - first >= buffer.target_seconds:
                        buffer.frame_rate = await resolve_frame_rate()
                        continue
                    if state["reader_done"]:
                        return
                    await wait_for_data(0.25)
                    continue
                if not buffer.ready():
                    if state["reader_done"]:
                        return
                    next_time = None
                    await wait_for_data(0.5)
                    continue
                if process is None:
                    process = await self._start_ffmpeg(buffer.frame_rate, buffer.bitrate())
                    group.create_task(pump(process.stdout))
                    group.create_task(drain_stderr(process.stderr))
                unit = buffer.pop()
                if unit is None:
                    _LOGGER.debug("Live stream for %s underran; re-buffering", self.camera_id)
                    continue
                process.stdin.write(unit.data)
                await process.stdin.drain()
                now = loop.time()
                next_time = (next_time or now) + buffer.interval()
                if next_time < now - 1:
                    next_time = now  # the event loop was blocked; don't burst to catch up
                await asyncio.sleep(max(0.0, next_time - now))

        try:
            async with asyncio.TaskGroup() as group:
                reader = group.create_task(read_upstream())
                await pace(group)
                reader.cancel()
                if process is not None:
                    process.stdin.close()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 -- end this stream; clients reconnect
            errors = err.exceptions if isinstance(err, ExceptionGroup) else (err,)
            hint = ""
            if ffmpeg_errors and self._manager.codec != "h264":
                hint = " HEVC passthrough needs a stream without B-frames; try the H.264 live format."
            _LOGGER.warning(
                "Live stream for %s failed: %s%s%s", self.camera_id,
                "; ".join(f"{type(e).__name__}: {e}" for e in errors),
                f" (ffmpeg: {' | '.join(ffmpeg_errors)})" if ffmpeg_errors else "", hint,
            )
            _LOGGER.debug("Live stream failure details", exc_info=True)
        finally:
            if (detect := state["detect"]) is not None and not detect.done():
                detect.cancel()
            if process is not None and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            for subscriber in list(self.subscribers):
                subscriber.close()
            self.subscribers.clear()
            if self._idle_handle is not None:
                self._idle_handle.cancel()
                self._idle_handle = None
            self._manager.stream_ended(self)
            async_dispatcher_send(self._hass, f"{SIGNAL_CAMERA_UPDATED}_{self.camera_id}")
            if buffer.dropped:
                _LOGGER.debug(
                    "Live stream for %s dropped %d late frames", self.camera_id, buffer.dropped
                )

    async def _start_ffmpeg(
        self, frame_rate: float, source_bitrate: int | None
    ) -> asyncio.subprocess.Process:
        manager = self._manager
        # Cap the H.264 output at the source's own bitrate (measured over the whole
        # jitter buffer, so a single keyframe doesn't skew it) so re-streaming never
        # costs viewers more data than watching the camera directly.
        max_bitrate = None
        if source_bitrate is not None:
            max_bitrate = max(MIN_LIVE_BITRATE, round(source_bitrate * LIVE_BITRATE_FACTOR))
        _LOGGER.debug(
            "Live stream for %s: source %s bit/s, output cap %s bit/s",
            self.camera_id, source_bitrate, max_bitrate,
        )
        args = build_live_ffmpeg_args(
            frame_rate, manager.codec == "h264", VIDEO_RESOLUTIONS.get(manager.resolution),
            max_bitrate,
        )
        return await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )


class LiveStreamManager:
    """Per-config-entry registry of live streams and their access tokens."""

    def __init__(
        self,
        hass: HomeAssistant,
        account: IhanoiSnapshotAccount,
        buffer_seconds: float,
        codec: str,
        resolution: str,
    ) -> None:
        self.hass = hass
        self.account = account
        self.buffer_seconds = buffer_seconds
        self.codec = codec
        self.resolution = resolution
        self._streams: dict[str, LiveStream] = {}
        # Random per run: the endpoint can't use HA auth (the stream worker and go2rtc
        # fetch it without a session), so possession of the URL is the authorization.
        self._tokens: dict[str, str] = {}

    def token(self, camera_id: str) -> str:
        return self._tokens.setdefault(camera_id, secrets.token_urlsafe(32))

    def check_token(self, camera_id: str, token: str) -> bool:
        expected = self._tokens.get(camera_id)
        return expected is not None and hmac.compare_digest(expected, token)

    def stream_url(self, camera_id: str) -> str | None:
        """Loopback URL for HA's stream worker and go2rtc (both run beside HA itself)."""
        api = self.hass.config.api
        if api is None:
            return None
        scheme = "https" if api.use_ssl else "http"
        return (
            f"{scheme}://127.0.0.1:{api.port}/api/{DOMAIN}/live/"
            f"{self.account.entry_id}/{camera_id}?token={self.token(camera_id)}"
        )

    def is_streaming(self, camera_id: str) -> bool:
        stream = self._streams.get(camera_id)
        return stream is not None and stream.running

    def subscribe(self, camera_id: str) -> LiveSubscriber:
        stream = self._streams.get(camera_id)
        if stream is None:
            stream = self._streams[camera_id] = LiveStream(self, camera_id)
        subscriber = LiveSubscriber()
        stream.add(subscriber)
        return subscriber

    def unsubscribe(self, camera_id: str, subscriber: LiveSubscriber) -> None:
        if (stream := self._streams.get(camera_id)) is not None:
            stream.remove(subscriber)

    def stream_ended(self, stream: LiveStream) -> None:
        if self._streams.get(stream.camera_id) is stream:
            del self._streams[stream.camera_id]

    async def async_stop(self, camera_id: str) -> None:
        if (stream := self._streams.get(camera_id)) is not None:
            await stream.async_stop()

    async def async_shutdown(self) -> None:
        await asyncio.gather(*(stream.async_stop() for stream in list(self._streams.values())))


class IhanoiLiveStreamView(HomeAssistantView):
    """Serve a camera's paced live stream as MPEG-TS to HA's stream worker / go2rtc."""

    url = f"/api/{DOMAIN}/live/{{entry_id}}/{{camera_id}}"
    name = f"api:{DOMAIN}:live"
    # Fetched by ffmpeg/go2rtc without an HA session; the per-camera token in the
    # query string (see LiveStreamManager) authorizes the request instead.
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, entry_id: str, camera_id: str) -> web.StreamResponse:
        account = self.hass.data.get(DOMAIN, {}).get(entry_id)
        if (
            account is None or camera_id not in account.camera_ids
            or not account.live.check_token(camera_id, request.query.get("token", ""))
        ):
            raise web.HTTPNotFound
        response = web.StreamResponse(
            headers={"Content-Type": "video/mp2t", "Cache-Control": "no-store"}
        )
        subscriber = account.live.subscribe(camera_id)
        try:
            await response.prepare(request)
            while (chunk := await subscriber.get()) is not None:
                await response.write(chunk)
        except ConnectionResetError:
            pass
        finally:
            account.live.unsubscribe(camera_id, subscriber)
        return response
