"""Browse and play the latest cached camera clips in Home Assistant Media."""
from __future__ import annotations

from urllib.parse import quote

from homeassistant.components.media_player import BrowseError, MediaClass, MediaType
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.core import HomeAssistant

from .const import DOMAIN


async def async_get_media_source(hass: HomeAssistant) -> IhanoiSnapshotMediaSource:
    return IhanoiSnapshotMediaSource(hass)


class IhanoiSnapshotMediaSource(MediaSource):
    """Media browser entries refer to existing clips; browsing never captures video."""

    name = "iHanoi Live Snapshot"

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(DOMAIN)
        self.hass = hass

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        entry_id, separator, camera_id = item.identifier.partition("/")
        account = self.hass.data.get(DOMAIN, {}).get(entry_id)
        snapshot = account.snapshots.get(camera_id) if account is not None else None
        if (
            not separator or account is None or camera_id not in account.camera_ids
            or snapshot is None or snapshot.video_last_updated is None
        ):
            raise Unresolvable("No cached video is available for this camera.")
        return PlayMedia(
            f"/api/{DOMAIN}/video/{quote(entry_id, safe='')}/{quote(camera_id, safe='')}",
            "video/mp4",
        )

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        if item.identifier:
            raise BrowseError("Only the latest camera clips are available.")
        children = []
        for entry_id, account in self.hass.data.get(DOMAIN, {}).items():
            for camera_id in account.camera_ids:
                snapshot = account.snapshots[camera_id]
                if snapshot.video_last_updated is None:
                    continue
                children.append(
                    BrowseMediaSource(
                        domain=DOMAIN,
                        identifier=f"{entry_id}/{camera_id}",
                        media_class=MediaClass.VIDEO,
                        media_content_type="video/mp4",
                        title=account.camera_display_name(camera_id),
                        can_play=True,
                        can_expand=False,
                    )
                )
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=None,
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.VIDEO,
            title=self.name,
            can_play=False,
            can_expand=True,
            children=sorted(children, key=lambda child: child.title),
        )
