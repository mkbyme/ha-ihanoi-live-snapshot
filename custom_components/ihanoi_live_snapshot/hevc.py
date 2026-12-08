"""HEVC framing/keyframe-collection logic for the iHanoi live-camera WebSocket protocol.

Ported from the reverse-engineering prototype in the project's (gitignored, local-only)
`working/` directory rather than imported from it, since that directory doesn't ship with
the HACS package. See the project's CLAUDE.md and `working/CLAUDE.md` for the full
reverse-engineering writeup this is based on.

Each binary WebSocket message is one raw HEVC NAL unit prefixed with a fixed 12-byte
header (1 varying byte, 6-byte constant magic, 2 varying bytes, 2-byte constant, 1-byte
per-picture-group counter); byte 12 onward is the NAL unit itself (2-byte NAL header +
RBSP, no length prefix, no Annex-B start code). A GOP boundary/keyframe is announced by a
VPS(32)/SPS(33)/PPS(34) run followed by one or more IDR slice NAL(s) (19/20, occasionally
21); the first NAL after that run that isn't a parameter set or IDR slice marks the
keyframe picture as complete.
"""
from __future__ import annotations

import logging
import math
import re
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

START_CODE = b"\x00\x00\x00\x01"
PREFIX_LEN = 12

# Bundled so the timestamp overlay doesn't depend on the host having any fonts/fontconfig
# installed at all -- `fontfile=` only needs libfreetype, unlike a bare family name (e.g.
# "sans"), which needs libfontconfig *and* at least one font it can resolve to. Many HA
# Docker/HAOS containers are Alpine-based and ship neither by default, which is what made
# the timestamp label silently disappear (drawtext failed -> the no-overlay retry below
# kicked in every time). DejaVu Sans is public-domain/Bitstream-Vera-licensed and freely
# redistributable -- see fonts/LICENSE.
_FONT_PATH = Path(__file__).parent / "fonts" / "DejaVuSans.ttf"

# Quality-percent (30-100, user-facing) <-> ffmpeg mjpeg qscale (2=best, 31=worst) mapping.
# Kept as plain constants here (not imported from const.py) so this module stays free of
# any homeassistant/project-specific dependency -- see the module docstring.
_QUALITY_PERCENT_MIN = 30
_QUALITY_PERCENT_MAX = 100
_FFMPEG_QSCALE_BEST = 2
_FFMPEG_QSCALE_WORST = 31

NAL_VPS = 32
NAL_SPS = 33
NAL_PPS = 34
NAL_IDR_W_RADL = 19
NAL_IDR_N_LP = 20
NAL_CRA = 21

PARAM_SET_TYPES = {NAL_VPS, NAL_SPS, NAL_PPS}
KEYFRAME_SLICE_TYPES = {NAL_IDR_W_RADL, NAL_IDR_N_LP, NAL_CRA}


def _parse_nal(ws_binary_message: bytes) -> tuple[int, bytes] | None:
    """Strip the 12-byte prefix off one binary WS frame and return (nal_type, raw_nal_bytes),
    or None if the frame is too short to hold a NAL."""
    nal = ws_binary_message[PREFIX_LEN:]
    if len(nal) < 2:
        return None
    nal_type = (nal[0] >> 1) & 0x3F
    return nal_type, nal


class KeyframeCollector:
    """Feed it raw binary WS messages one at a time via `feed()`. It waits for a VPS to
    start a picture, then gathers the parameter sets + IDR slice(s) that follow. `done`
    becomes True as soon as the picture is complete -- the caller should stop reading from
    the socket at that point."""

    def __init__(self) -> None:
        self.nals: list[bytes] = []
        self.in_keyframe = False
        self._has_picture = False
        self.done = False

    def feed(self, ws_binary_message: bytes) -> None:
        if self.done:
            return
        parsed = _parse_nal(ws_binary_message)
        if parsed is None:
            return
        nal_type, nal = parsed

        if not self.in_keyframe:
            if nal_type == NAL_VPS:
                self.in_keyframe = True
                self.nals.append(nal)
            return

        if nal_type in PARAM_SET_TYPES or nal_type in KEYFRAME_SLICE_TYPES:
            if nal_type in KEYFRAME_SLICE_TYPES:
                if self._has_picture and len(nal) >= 3 and nal[2] & 0x80:
                    self.done = True
                    return
                self._has_picture = True
            self.nals.append(nal)
        elif self._has_picture:
            # First NAL that isn't part of the keyframe picture -> it's complete.
            self.done = True
        # Ignore auxiliary NALs (e.g. prefix SEI) before the first IDR slice.


def build_annexb(nals: list[bytes]) -> bytes:
    return b"".join(START_CODE + nal for nal in nals)


class VideoCollector:
    """Collect complete HEVC pictures from the first VPS for a bounded duration.

    HEVC's first_slice_segment_in_pic_flag counts pictures rather than slice NALs:
    some cameras send multiple slices per picture. Native HEVC timing determines
    the required picture count, regardless of network jitter or buffered delivery.
    Arrival times are a fallback for streams without usable timing information.
    Stop before the next picture so the last collected picture is complete.
    """

    def __init__(self, duration: float, max_bytes: int) -> None:
        self.nals: list[bytes] = []
        self.started_at: float | None = None
        self.elapsed = 0.0
        self.frame_count = 0
        self.source_frame_rate: float | None = None
        self.done = False
        self._duration = duration
        self._max_bytes = max_bytes
        self._size = 0

    def feed(self, message: bytes, now: float) -> None:
        if self.done or (parsed := _parse_nal(message)) is None:
            return
        nal_type, nal = parsed
        if not self.nals and nal_type != NAL_VPS:
            return
        if nal_type <= 31 and len(nal) >= 3 and nal[2] & 0x80:
            if self.started_at is None:
                self.started_at = now
            self.elapsed = now - self.started_at
            complete = (
                self.frame_count >= math.ceil(self._duration * self.source_frame_rate - 1e-6)
                if self.source_frame_rate is not None else self.elapsed >= self._duration
            )
            if self.frame_count and complete:
                self.done = True
                return
            self.frame_count += 1
        self._size += len(START_CODE) + len(nal)
        if self._size > self._max_bytes:
            raise RuntimeError("Video capture exceeded the buffer size limit.")
        self.nals.append(nal)

    @property
    def frame_rate(self) -> float:
        """Frame rate for the complete pictures collected over the measured duration."""
        if not self.done or (self.source_frame_rate is None and self.elapsed <= 0):
            raise RuntimeError("Video capture is incomplete.")
        return self.source_frame_rate or self.frame_count / self.elapsed


class AccessUnit:
    """One complete Annex-B picture; ``keyframe`` means a decoder can start here."""

    __slots__ = ("data", "keyframe")

    def __init__(self, data: bytes, keyframe: bool) -> None:
        self.data = data
        self.keyframe = keyframe


# NAL types that may only appear before the first slice of a new picture.
_AU_LEADING_TYPES = {NAL_VPS, NAL_SPS, NAL_PPS, 35, 39} | set(range(41, 45))


class AccessUnitAssembler:
    """Group the live stream's NAL units into complete pictures for paced playback.

    Starts at the first VPS so the first emitted picture carries its parameter sets.
    A picture is emitted once the next one begins (a leading NAL or a slice with
    first_slice_segment_in_pic_flag after a slice), so output lags input by one frame.
    Call ``reset()`` after a reconnect: the next connection starts a fresh GOP.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._nals: list[bytes] = []
        self._started = False
        self._has_slice = False
        self._has_vps = False
        self._irap = False

    def feed(self, message: bytes) -> list[AccessUnit]:
        if (parsed := _parse_nal(message)) is None:
            return []
        nal_type, nal = parsed
        if not self._started:
            if nal_type != NAL_VPS:
                return []
            self._started = True
        is_slice = nal_type <= 31
        first_slice = is_slice and len(nal) >= 3 and bool(nal[2] & 0x80)
        out = []
        if self._has_slice and (nal_type in _AU_LEADING_TYPES or first_slice):
            out.append(AccessUnit(build_annexb(self._nals), self._has_vps and self._irap))
            self._nals = []
            self._has_slice = self._has_vps = self._irap = False
        self._nals.append(nal)
        if nal_type == NAL_VPS:
            self._has_vps = True
        if is_slice:
            self._has_slice = True
            # 16-23 are IRAP pictures (BLA/IDR/CRA): decodable without earlier frames.
            self._irap = self._irap or 16 <= nal_type <= 23
        return out


def build_live_ffmpeg_args(
    frame_rate: float,
    transcode: bool,
    size: tuple[int, int] | None = None,
    max_bitrate: int | None = None,
) -> list[str]:
    """ffmpeg arguments turning paced Annex-B HEVC on stdin into MPEG-TS on stdout.

    Input timestamps come from the native frame rate rather than arrival time, so the
    jitter buffer's pacing never distorts motion. ``transcode`` re-encodes to H.264,
    which every browser and WebRTC client can play; otherwise HEVC is copied as-is
    (low CPU, but only HEVC-capable clients can play it). ``size`` only applies when
    transcoding and never upscales.

    The H.264 settings are tuned for bandwidth, since viewers are often on mobile data.
    Measured on real iHanoi feeds, ``ultrafast``/``zerolatency`` produced 1.3-5x the
    source bitrate (no CABAC, no mb-tree, trivial motion search); ``veryfast`` with
    ``-bf 0`` is 55-65% smaller at the same SSIM. B-frames stay off because WebRTC
    (go2rtc) players handle them badly, and the lookahead latency doesn't matter behind
    the jitter buffer. Thread counts are capped: x264's default (1.5x the cores) costs
    far more CPU than it saves wall time at these resolutions, and a single decoder
    thread is enough for one camera. ``max_bitrate`` (bit/s, typically the measured
    source bitrate) caps the output via VBV so H.264 never costs more than the HEVC it
    replaces; CRF still decides the bitrate below that cap.

    The raw HEVC demuxer has no timestamps of its own; ffmpeg derives them from
    ``-framerate`` in decode order. That is exact for transcoding, but stream copy only
    works for streams without B-frames (typical for surveillance cameras) -- with
    B-frames the MPEG-TS muxer rejects the packets and the stream fails. Don't add
    ``-fflags nobuffer``: it makes the HEVC decoder drop reference pictures.
    """
    args = [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error",
        "-fflags", "+genpts", "-probesize", "5000000", "-analyzeduration", "1000000",
        "-threads", "1",
        "-framerate", f"{frame_rate:.9f}", "-f", "hevc", "-i", "pipe:0", "-an",
    ]
    if transcode:
        scale = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
        if size is not None:
            width, height = size
            scale = (
                f"scale=w='min(iw,{width})':h='min(ih,{height})'"
                ":force_original_aspect_ratio=decrease:force_divisible_by=2"
            )
        gop = str(max(1, round(frame_rate * 2)))
        args += [
            "-vf", scale, "-c:v", "libx264", "-preset", "veryfast", "-bf", "0",
            "-crf", "28", "-g", gop, "-keyint_min", gop, "-threads", "2", "-pix_fmt", "yuv420p",
        ]
        if max_bitrate:
            # About two seconds of VBV lets keyframes and motion spike briefly
            # without the average exceeding the cap.
            args += ["-maxrate", str(max_bitrate), "-bufsize", str(2 * max_bitrate)]
    else:
        args += ["-c:v", "copy"]
    return args + [
        "-fps_mode", "passthrough", "-f", "mpegts", "-mpegts_flags", "+resend_headers",
        "-muxdelay", "0", "-flush_packets", "1", "pipe:1",
    ]


def detect_frame_rate(annexb_bytes: bytes) -> float | None:
    """Read the decoder's exact native frame rate, including fractional rates.

    Use ffmpeg, already required for snapshots, rather than adding an ffprobe
    dependency. showinfo exposes the decoder rate as a rational; the demuxer's
    default 25 fps is not reliable for streams that actually signal e.g. 12 fps.
    Blocking: run in HA's executor, alongside image decoding and socket reading.
    """
    proc = subprocess.run(
        ["ffmpeg", "-v", "info", "-threads", "2", "-framerate", "1/1000",
         "-f", "hevc", "-i", "pipe:0",
         "-vf", "showinfo", "-frames:v", "1", "-f", "null", "-"],
        input=annexb_bytes, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=15,
    )
    match = re.search(rb"config in time_base:.*frame_rate:\s*(\d+)/(\d+)", proc.stderr)
    if proc.returncode == 0 and match and int(match[2]):
        rate = int(match[1]) / int(match[2])
        # A distinctive low demuxer default lets streams without timing return
        # None instead of being mistaken for a native 25 fps stream.
        if math.isfinite(rate) and 0.1 <= rate <= 240:
            return rate
    return None


def encode_video_to_mp4(
    annexb_bytes: bytes,
    frame_rate: float,
    size: tuple[int, int] | None = None,
    timestamp: datetime | None = None,
    output_frame_rate: int | None = None,
    duration: float | None = None,
) -> bytes:
    """Convert the collected HEVC stream into browser-compatible H.264 MP4 bytes.

    Preserve native HEVC timestamps; only resample when an output FPS was selected.
    A seekable temporary file allows faststart MP4 with a complete index, so browser
    playback and seeking do not wait for a large fragmented keyframe group.
    Blocking: run in HA's executor. Bound encoder threads and execution time.
    """
    filters = ["setpts=PTS-STARTPTS"]
    if output_frame_rate is not None:
        filters.append(f"fps={output_frame_rate}:start_time=0:round=near")
    if size is None:
        filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    else:
        width, height = size
        filters.append(
            f"scale=w='min(iw,{width})':h='min(ih,{height})'"
            ":force_original_aspect_ratio=decrease:force_divisible_by=2"
        )
    base_filters = list(filters)
    if timestamp is not None:
        # gmtime plus the capture's local UTC offset gives a clock tied to the
        # recorded frames, independent of the host timezone and encoding time.
        offset = timestamp.utcoffset()
        epoch = timestamp.timestamp() + (offset.total_seconds() if offset else 0)
        text = rf"%{{pts\:gmtime\:{epoch:.6f}\:%Y-%m-%d %H\\\:%M\\\:%S}}"
        filters.append(
            f"drawtext=fontfile='{_escape_drawtext(str(_FONT_PATH))}':text='{text}'"
            ":fontcolor=white:fontsize=h/32:box=1:boxcolor=black@0.5"
            ":boxborderw=6:x=w-tw-10:y=h-th-10"
        )

    head = [
        "ffmpeg", "-y", "-v", "error", "-xerror", "-threads", "2",
        "-filter_threads", "2", "-err_detect", "explode",
        # -framerate only supplies missing demuxer timing. Input -r would replace
        # the decoder's timestamps and distort motion after delayed/bursty reads.
        "-threads", "1",
        "-framerate", f"{frame_rate:.9f}", "-f", "hevc", "-i", "pipe:0", "-an",
    ]
    tail = [
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
        "-tune", "zerolatency", "-g", str(max(1, round((output_frame_rate or frame_rate) * 2))),
        "-pix_fmt", "yuv420p", "-threads", "2",
        "-fps_mode", "passthrough", "-movflags", "+faststart",
    ]
    if duration is not None:
        tail.extend(["-t", f"{duration:g}"])
    tail.extend(["-f", "mp4"])

    def run(active_filters: list[str], path: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            head + ["-vf", ",".join(active_filters)] + tail + [str(path)],
            input=annexb_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=120,
        )

    with tempfile.TemporaryDirectory(prefix="ihanoi-video-") as directory:
        path = Path(directory) / "clip.mp4"
        proc = run(filters, path)
        if proc.returncode and timestamp is not None and b"drawtext" in proc.stderr.lower():
            _LOGGER.warning(
                "ffmpeg video timestamp overlay failed; encoding without the label: %s",
                proc.stderr.decode(errors="replace").strip(),
            )
            proc = run(base_filters, path)
        if proc.returncode != 0 or not path.is_file() or not path.stat().st_size:
            raise RuntimeError(
                "ffmpeg failed to encode the video: " + proc.stderr.decode(errors="replace")
            )
        return path.read_bytes()


def _escape_drawtext(text: str) -> str:
    """Escape the characters ffmpeg's drawtext filter treats specially, so a timestamp
    like ``2026-07-22 15:30:45`` survives the filtergraph parser intact (the colons in
    particular would otherwise be read as option separators)."""
    return (
        text.replace("\\", r"\\")
        .replace(":", r"\:")
        .replace("'", r"\'")
        .replace("%", r"\%")
    )


def _run_ffmpeg(args: list[str], annexb_bytes: bytes) -> subprocess.CompletedProcess:
    return subprocess.run(
        args, input=annexb_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )


def _quality_percent_to_ffmpeg_qscale(quality: int) -> int:
    """Map a user-facing 30-100% quality slider to ffmpeg's mjpeg -q:v qscale range
    (2=best/largest, 31=worst/smallest) -- linear, inverted since qscale runs the
    opposite direction of "quality"."""
    quality = max(_QUALITY_PERCENT_MIN, min(_QUALITY_PERCENT_MAX, quality))
    span = _QUALITY_PERCENT_MAX - _QUALITY_PERCENT_MIN
    fraction = (_QUALITY_PERCENT_MAX - quality) / span
    qscale = _FFMPEG_QSCALE_BEST + fraction * (_FFMPEG_QSCALE_WORST - _FFMPEG_QSCALE_BEST)
    return round(qscale)


def decode_first_frame_to_image(
    annexb_bytes: bytes,
    label: str | None = None,
    quality: int | None = None,
    size: tuple[int, int] | None = None,
) -> bytes:
    """Decode the first frame of an Annex-B HEVC elementary stream via ffmpeg, to JPEG
    bytes compressed at ``quality`` percent (30-100; see
    ``_quality_percent_to_ffmpeg_qscale``) if given, otherwise lossless PNG.

    If ``label`` is given (e.g. the capture timestamp), it's burned into the bottom-right
    corner of the image via ffmpeg's ``drawtext`` filter, pointed at the bundled
    ``fonts/DejaVuSans.ttf`` via ``fontfile=`` so it only needs libfreetype -- not
    libfontconfig or any host-installed font. If ffmpeg still can't use it for some reason,
    we don't want to lose the snapshot over it, so we retry once without the overlay and
    just log a warning.

    If ``size`` (width, height) is given, the frame is downscaled to it via ffmpeg's
    ``scale`` filter (applied before ``drawtext``, so the overlay is positioned/sized for
    the final image) -- used for the small preview thumbnail.

    Blocking (spawns a subprocess) -- always call this through
    hass.async_add_executor_job, never directly from the event loop.
    """
    head = ["ffmpeg", "-y", "-v", "error", "-f", "hevc", "-i", "pipe:0",
            "-frames:v", "1", "-update", "1"]
    if quality is not None:
        qscale = _quality_percent_to_ffmpeg_qscale(quality)
        tail = ["-f", "image2", "-c:v", "mjpeg", "-pix_fmt", "yuvj420p",
                "-threads", "2", "-q:v", str(qscale), "pipe:1"]
    else:
        tail = ["-f", "image2", "-c:v", "png", "pipe:1"]

    filters = []
    if size:
        width, height = size
        filters.append(f"scale={width}:{height}")
    if label:
        filters.append(
            f"drawtext=fontfile='{_escape_drawtext(str(_FONT_PATH))}'"
            f":text='{_escape_drawtext(label)}'"
            ":fontcolor=white:fontsize=20:box=1:boxcolor=black@0.5"
            ":boxborderw=6:x=w-tw-10:y=h-th-10"
        )

    args = list(head)
    if filters:
        args += ["-vf", ",".join(filters)]
    args += tail

    proc = _run_ffmpeg(args, annexb_bytes)
    if proc.returncode != 0 and label:
        _LOGGER.warning(
            "ffmpeg drawtext overlay failed (%s); decoding without the timestamp label.",
            proc.stderr.decode(errors="replace").strip(),
        )
        fallback_args = list(head)
        if size:
            width, height = size
            fallback_args += ["-vf", f"scale={width}:{height}"]
        fallback_args += tail
        proc = _run_ffmpeg(fallback_args, annexb_bytes)

    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg failed to decode the extracted NAL units: "
            f"{proc.stderr.decode(errors='replace')}"
        )
    return proc.stdout
