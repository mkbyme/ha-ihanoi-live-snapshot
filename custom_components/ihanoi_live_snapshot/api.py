"""Client for the iHanoi public camera-list API and live-camera WebSocket capture.

Unlike the working/ prototype (which uses `websocket-client` + a blocking socket loop),
this uses aiohttp -- already a Home Assistant core dependency -- so no extra
`requirements` entry is needed in manifest.json.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .const import (
    API_URL,
    CLIENT_HELLO,
    DEFAULT_CAPTURE_TIMEOUT,
    DEFAULT_JPEG_QUALITY,
    DEFAULT_VIDEO_FRAME_RATE,
    MAX_VIDEO_BYTES,
    PREVIEW_IMAGE_HEIGHT,
    PREVIEW_IMAGE_WIDTH,
    DEFAULT_VIDEO_DURATION_SECONDS,
    VIDEO_FRAME_RATE_OPTIONS,
    WS_USER_AGENT,
)
from .hevc import (
    KeyframeCollector,
    VideoCollector,
    build_annexb,
    decode_first_frame_to_image,
    detect_frame_rate,
    encode_video_to_mp4,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class CapturedSnapshot:
    """Images and optional video from a single WebSocket capture."""

    image: bytes
    preview: bytes
    video: bytes | None = None
    video_error: str | None = None
    video_frame_rate: float | None = None


def load_camera_list(path: Path) -> dict[str, dict[str, Any]]:
    """Blocking file read -- call through hass.async_add_executor_job."""
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def save_camera_list(path: Path, table: dict[str, dict[str, Any]]) -> None:
    """Blocking file write -- call through hass.async_add_executor_job."""
    with path.open("w", encoding="utf-8") as f:
        json.dump(table, f, ensure_ascii=False, indent=2, sort_keys=True)


def _first_stream(profile: list[dict] | None, protocol: str) -> tuple[str | None, str | None]:
    for p in profile or []:
        for s in p.get("streams") or []:
            if s.get("protocol") == protocol:
                return s.get("source"), p.get("resolution")
    return None, None


def _build_camera_table(raw: dict) -> dict[str, dict[str, Any]]:
    table: dict[str, dict[str, Any]] = {}
    for cam in raw.get("data", []):
        camera_id = cam.get("camera_id")
        if not camera_id:
            continue
        wss_url, resolution = _first_stream(cam.get("profile"), "WSS")
        https_url, _ = _first_stream(cam.get("profile"), "HTTPS")
        if not wss_url:
            continue
        table[camera_id] = {
            "id": cam.get("id"),
            "name": cam.get("name"),
            "address": cam.get("address"),
            "ward_name": cam.get("ward_name"),
            "lat": cam.get("lat"),
            "lng": cam.get("lng"),
            "resolution": resolution,
            "wss_url": wss_url,
            "https_url": https_url,
        }
    return table


async def async_fetch_camera_list(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """Fetch the live camera list from the iHanoi public API."""
    session = async_get_clientsession(hass)
    async with session.get(
        API_URL, headers={"User-Agent": "curl/8.0"}, timeout=aiohttp.ClientTimeout(total=20)
    ) as resp:
        raw = await resp.json(content_type=None)
    return _build_camera_table(raw)


async def async_capture_snapshot(
    hass: HomeAssistant,
    wss_url: str,
    timeout: float = DEFAULT_CAPTURE_TIMEOUT,
    label: str | None = None,
    quality: int = DEFAULT_JPEG_QUALITY,
    load_video: bool = False,
    video_duration: float = DEFAULT_VIDEO_DURATION_SECONDS,
    video_size: tuple[int, int] | None = None,
    on_image: Callable[[CapturedSnapshot], Awaitable[None]] | None = None,
    on_video_processing: Callable[[], None] | None = None,
    video_frame_rate: str = DEFAULT_VIDEO_FRAME_RATE,
) -> CapturedSnapshot:
    """Publish an image as soon as decoded, then finish optional video on the same socket.

    Decoding runs alongside the WebSocket reader so image publication never waits for
    the clip, and reading video does not stall while ffmpeg produces the JPEGs.
    """
    session = async_get_clientsession(hass)
    collector = KeyframeCollector()
    video = VideoCollector(video_duration, MAX_VIDEO_BYTES) if load_video else None
    video_error = None
    video_timestamp = None
    image_task: asyncio.Task[CapturedSnapshot] | None = None
    timing_task: asyncio.Task[None] | None = None
    loop = asyncio.get_running_loop()
    if video_frame_rate not in VIDEO_FRAME_RATE_OPTIONS:
        raise ValueError(f"Unknown video frame rate: {video_frame_rate}")

    async def read_timing() -> None:
        try:
            video.source_frame_rate = await hass.async_add_executor_job(
                detect_frame_rate, build_annexb(collector.nals)
            )
        except Exception:  # noqa: BLE001 -- arrival timing remains a fallback
            _LOGGER.debug("Native video timing unavailable; using capture timing", exc_info=True)

    async def decode_image() -> CapturedSnapshot:
        annexb = build_annexb(collector.nals)
        image = await hass.async_add_executor_job(
            decode_first_frame_to_image, annexb, label, quality, None
        )
        preview = await hass.async_add_executor_job(
            decode_first_frame_to_image, annexb, label, quality,
            (PREVIEW_IMAGE_WIDTH, PREVIEW_IMAGE_HEIGHT),
        )
        result = CapturedSnapshot(image=image, preview=preview)
        if on_image is not None:
            await on_image(result)
        return result

    try:
        try:
            async with asyncio.timeout(timeout) as deadline:
                async with session.ws_connect(wss_url, headers={"User-Agent": WS_USER_AGENT}) as ws:
                    await ws.send_str(CLIENT_HELLO)
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            collector.feed(msg.data)
                            if collector.done and image_task is None:
                                image_task = asyncio.create_task(decode_image())
                                if video is not None:
                                    timing_task = asyncio.create_task(read_timing())
                            if video is not None:
                                was_started = video.started_at is not None
                                video.feed(msg.data, loop.time())
                                if not was_started and video.started_at is not None:
                                    video_timestamp = dt_util.now()
                                    deadline.reschedule(video.started_at + video_duration + timeout)
                                if video.done:
                                    break
                            elif collector.done:
                                break
                        elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                            break
        except Exception as err:  # noqa: BLE001 -- optional video must not discard the image
            if video is None or not collector.done:
                raise
            video_error = str(err) or type(err).__name__

        if image_task is None:
            if not collector.nals:
                raise RuntimeError("Never saw a VPS NAL (type 32) before the connection ended.")
            raise RuntimeError("Connection ended before a complete HEVC keyframe was received.")

        result = await image_task
        if timing_task is not None:
            await timing_task
        result.video_error = video_error
        if video is not None and result.video_error is None:
            if not video.done:
                result.video_error = f"Connection ended before {video_duration:g} seconds of video were captured."
            else:
                if on_video_processing is not None:
                    on_video_processing()
                try:
                    output_rate = None if video_frame_rate == "source" else int(video_frame_rate)
                    result.video = await hass.async_add_executor_job(
                        encode_video_to_mp4, build_annexb(video.nals), video.frame_rate,
                        video_size, video_timestamp, output_rate, video_duration,
                    )
                    result.video_frame_rate = output_rate or video.frame_rate
                except Exception as err:  # noqa: BLE001 -- image was already published
                    result.video_error = str(err) or type(err).__name__
        return result
    finally:
        tasks = [task for task in (image_task, timing_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            # Retrieve decoding exceptions as well as cancellations when the reader
            # fails or the integration is unloaded before the image task finishes.
            await asyncio.gather(*tasks, return_exceptions=True)
