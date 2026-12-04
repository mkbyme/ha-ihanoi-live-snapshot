"""Single-file video cache and authenticated playback endpoint."""
from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import DOMAIN


def video_cache_directory(hass: HomeAssistant, entry_id: str) -> Path:
    return Path(hass.config.path(".storage", DOMAIN, entry_id))


def cached_video_path(hass: HomeAssistant, entry_id: str, camera_id: str) -> Path:
    # Camera identifiers must never be interpreted as filesystem paths.
    filename = hashlib.sha256(camera_id.encode()).hexdigest() + ".mp4"
    return video_cache_directory(hass, entry_id) / filename


def save_cached_video(path: Path, content: bytes) -> None:
    """Atomically replace the previous clip; an interrupted write keeps the old file.

    Blocking: call through HA's executor.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def prune_cached_videos(directory: Path, keep: set[Path]) -> None:
    """Remove clips for deselected cameras. Blocking: run in HA's executor."""
    if directory.is_dir():
        for path in directory.glob("*.mp4"):
            if path not in keep:
                path.unlink(missing_ok=True)


class IhanoiSnapshotVideoView(HomeAssistantView):
    """Serve only selected cameras' cached clips, with HTTP range/seek support."""

    url = f"/api/{DOMAIN}/video/{{entry_id}}/{{camera_id}}"
    name = f"api:{DOMAIN}:video"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, entry_id: str, camera_id: str) -> web.FileResponse:
        account = self.hass.data.get(DOMAIN, {}).get(entry_id)
        if account is None or camera_id not in account.camera_ids:
            raise web.HTTPNotFound
        snapshot = account.snapshots.get(camera_id)
        if snapshot is None or snapshot.video_last_updated is None:
            raise web.HTTPNotFound
        path = cached_video_path(self.hass, entry_id, camera_id)
        if not await self.hass.async_add_executor_job(path.is_file):
            raise web.HTTPNotFound
        return web.FileResponse(
            path, headers={"Content-Type": "video/mp4", "Cache-Control": "no-store"}
        )

    async def head(self, request: web.Request, entry_id: str, camera_id: str) -> web.FileResponse:
        return await self.get(request, entry_id, camera_id)
