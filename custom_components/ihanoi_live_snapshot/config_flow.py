"""Config flow for iHanoi Live Snapshot.

First step: pick which cameras to add from a dropdown built off the bundled
ihanoi_camera.json (no login/API call needed for this step -- the file "đã mang đi sẵn").
`manifest.json`'s `single_config_entry` means only one entry ever exists; the options
flow below is how the selected-camera list changes after setup.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector

from . import api
from .const import (
    CAMERA_LIST_FILENAME,
    CONF_CAMERA_LOAD_VIDEO,
    CONF_CAMERA_QUALITY,
    CONF_CAMERA_VIDEO_DURATION,
    CONF_CAMERA_VIDEO_RESOLUTION,
    CONF_CAMERAS,
    CONF_LIVE_BUFFER,
    CONF_LIVE_CODEC,
    CONF_LIVE_RESOLUTION,
    CONF_UPDATE_INTERVAL,
    CONF_VIDEO_FRAME_RATE,
    DEFAULT_JPEG_QUALITY,
    DEFAULT_LIVE_BUFFER_SECONDS,
    DEFAULT_LIVE_CODEC,
    DEFAULT_LIVE_RESOLUTION,
    DEFAULT_LOAD_VIDEO,
    DEFAULT_UPDATE_INTERVAL_MINUTES,
    DEFAULT_VIDEO_FRAME_RATE,
    DOMAIN,
    LIVE_CODEC_OPTIONS,
    MAX_JPEG_QUALITY,
    MAX_LIVE_BUFFER_SECONDS,
    MIN_JPEG_QUALITY,
    MIN_LIVE_BUFFER_SECONDS,
    UPDATE_INTERVAL_OPTIONS,
    VIDEO_FRAME_RATE_OPTIONS,
    VIDEO_RESOLUTIONS,
)

# Global live-camera settings, shared by the config and options flows.
LIVE_KEYS = (CONF_LIVE_BUFFER, CONF_LIVE_CODEC, CONF_LIVE_RESOLUTION)
LIVE_DEFAULTS = {
    CONF_LIVE_BUFFER: DEFAULT_LIVE_BUFFER_SECONDS,
    CONF_LIVE_CODEC: DEFAULT_LIVE_CODEC,
    CONF_LIVE_RESOLUTION: DEFAULT_LIVE_RESOLUTION,
}

_LOGGER = logging.getLogger(__name__)

_CAMERA_LIST_PATH = Path(__file__).parent / CAMERA_LIST_FILENAME

_QUALITY_FIELD_PREFIX = "quality_"

_UPDATE_INTERVAL_SELECTOR = selector.SelectSelector(
    selector.SelectSelectorConfig(
        options=[str(minutes) for minutes in UPDATE_INTERVAL_OPTIONS],
        mode=selector.SelectSelectorMode.DROPDOWN,
        custom_value=True,
    )
)

_VIDEO_FRAME_RATE_SELECTOR = selector.SelectSelector(
    selector.SelectSelectorConfig(
        options=VIDEO_FRAME_RATE_OPTIONS,
        mode=selector.SelectSelectorMode.DROPDOWN,
        translation_key="video_frame_rate",
    )
)

_LIVE_SELECTORS = {
    CONF_LIVE_BUFFER: selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=MIN_LIVE_BUFFER_SECONDS,
            max=MAX_LIVE_BUFFER_SECONDS,
            step=1,
            mode=selector.NumberSelectorMode.SLIDER,
            unit_of_measurement="s",
        )
    ),
    CONF_LIVE_CODEC: selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=LIVE_CODEC_OPTIONS,
            mode=selector.SelectSelectorMode.DROPDOWN,
            translation_key="live_codec",
        )
    ),
    CONF_LIVE_RESOLUTION: selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=list(VIDEO_RESOLUTIONS),
            mode=selector.SelectSelectorMode.DROPDOWN,
            translation_key="live_resolution",
        )
    ),
}

_QUALITY_SELECTOR = selector.NumberSelector(
    selector.NumberSelectorConfig(
        min=MIN_JPEG_QUALITY,
        max=MAX_JPEG_QUALITY,
        step=5,
        mode=selector.NumberSelectorMode.SLIDER,
        unit_of_measurement="%",
    )
)


def _camera_selector(cameras: dict[str, dict[str, Any]]) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                selector.SelectOptionDict(value=camera_id, label=_display_label(camera_id, cam))
                for camera_id, cam in sorted(
                    cameras.items(), key=lambda kv: kv[1].get("name") or kv[0]
                )
            ],
            multiple=True,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _display_label(camera_id: str, camera: dict[str, Any]) -> str:
    name = camera.get("name") or camera_id
    return f"{name} ({camera_id})"


def _quality_field_key(camera_id: str) -> str:
    return f"{_QUALITY_FIELD_PREFIX}{camera_id}"


def _camera_quality_schema(
    camera_ids: list[str],
    current: dict[str, int],
) -> vol.Schema:
    """One quality slider per selected camera_id. Field keys are dynamic
    (quality_<camera_id>), so the frontend can't show a translated per-camera label --
    the step's description lists camera_id -> name instead (see _camera_list_placeholder)."""
    return vol.Schema(
        {
            vol.Required(
                _quality_field_key(camera_id),
                default=current.get(camera_id, DEFAULT_JPEG_QUALITY),
            ): _QUALITY_SELECTOR
            for camera_id in camera_ids
        }
    )


def _camera_list_placeholder(camera_ids: list[str], cameras: dict[str, dict[str, Any]]) -> str:
    return "\n".join(
        f"- {camera_id}: {cameras.get(camera_id, {}).get('name') or camera_id}"
        for camera_id in camera_ids
    )


def _parse_camera_quality(
    camera_ids: list[str], user_input: dict[str, Any], errors: dict[str, str]
) -> dict[str, int]:
    quality: dict[str, int] = {}
    for camera_id in camera_ids:
        raw = user_input.get(_quality_field_key(camera_id), DEFAULT_JPEG_QUALITY)
        try:
            value = int(raw)
            if not MIN_JPEG_QUALITY <= value <= MAX_JPEG_QUALITY:
                raise ValueError
        except (TypeError, ValueError):
            errors["base"] = "invalid_jpeg_quality"
            value = DEFAULT_JPEG_QUALITY
        quality[camera_id] = value
    return quality


def _parse_update_interval(raw: str, errors: dict[str, str]) -> int:
    """Parse the (possibly custom-typed) update-interval selector value. On failure,
    records an error under "base" and returns a harmless placeholder -- callers must check
    `errors` before using the return value."""
    try:
        minutes = int(raw)
        if minutes < 0:
            raise ValueError
    except ValueError:
        errors["base"] = "invalid_update_interval"
        return 0
    return minutes


def _parse_video_frame_rate(raw: str, errors: dict[str, str]) -> str:
    if raw not in VIDEO_FRAME_RATE_OPTIONS:
        errors["base"] = "invalid_video_frame_rate"
        return DEFAULT_VIDEO_FRAME_RATE
    return raw


def _live_schema(current: dict[str, Any]) -> dict:
    return {
        vol.Required(key, default=current.get(key, LIVE_DEFAULTS[key])): _LIVE_SELECTORS[key]
        for key in LIVE_KEYS
    }


def _parse_live_settings(
    user_input: dict[str, Any], current: dict[str, Any], errors: dict[str, str]
) -> dict[str, Any]:
    values = {key: user_input.get(key, current.get(key, LIVE_DEFAULTS[key])) for key in LIVE_KEYS}
    try:
        buffer_seconds = float(values[CONF_LIVE_BUFFER])
        if not MIN_LIVE_BUFFER_SECONDS <= buffer_seconds <= MAX_LIVE_BUFFER_SECONDS:
            raise ValueError
        values[CONF_LIVE_BUFFER] = int(buffer_seconds) if buffer_seconds.is_integer() else buffer_seconds
    except (TypeError, ValueError):
        errors["base"] = "invalid_live_buffer"
    if values[CONF_LIVE_CODEC] not in LIVE_CODEC_OPTIONS:
        errors["base"] = "invalid_live_codec"
    if values[CONF_LIVE_RESOLUTION] not in VIDEO_RESOLUTIONS:
        errors["base"] = "invalid_live_resolution"
    return values


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle config flow for iHanoi Live Snapshot."""

    VERSION = 1

    def __init__(self) -> None:
        self._errors: dict[str, str] = {}
        self._cameras: dict[str, dict[str, Any]] = {}
        self._selected_cameras: list[str] = []
        self._update_interval: int = DEFAULT_UPDATE_INTERVAL_MINUTES
        self._video_frame_rate = DEFAULT_VIDEO_FRAME_RATE
        self._live_settings: dict[str, Any] = dict(LIVE_DEFAULTS)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry):
        return OptionsFlowHandler(config_entry)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        self._errors = {}

        if not self._cameras:
            self._cameras = await self.hass.async_add_executor_job(
                api.load_camera_list, _CAMERA_LIST_PATH
            )

        if user_input is not None:
            cameras = user_input[CONF_CAMERAS]
            update_interval = _parse_update_interval(user_input[CONF_UPDATE_INTERVAL], self._errors)
            video_frame_rate = _parse_video_frame_rate(
                user_input.get(CONF_VIDEO_FRAME_RATE, DEFAULT_VIDEO_FRAME_RATE), self._errors
            )
            live_settings = _parse_live_settings(user_input, LIVE_DEFAULTS, self._errors)
            if not cameras:
                self._errors["base"] = "no_cameras_selected"
            elif not self._errors:
                self._selected_cameras = cameras
                self._update_interval = update_interval
                self._video_frame_rate = video_frame_rate
                self._live_settings = live_settings
                return await self.async_step_quality()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CAMERAS, default=[]): _camera_selector(self._cameras),
                    vol.Required(
                        CONF_UPDATE_INTERVAL, default=str(DEFAULT_UPDATE_INTERVAL_MINUTES)
                    ): _UPDATE_INTERVAL_SELECTOR,
                    vol.Required(
                        CONF_VIDEO_FRAME_RATE, default=DEFAULT_VIDEO_FRAME_RATE
                    ): _VIDEO_FRAME_RATE_SELECTOR,
                    **_live_schema(LIVE_DEFAULTS),
                }
            ),
            errors=self._errors,
        )

    async def async_step_quality(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Second step: per-camera JPEG compression quality, only reachable once the
        camera selection from async_step_user is known (the fields are dynamic, one per
        selected camera_id)."""
        self._errors = {}

        if user_input is not None:
            quality = _parse_camera_quality(self._selected_cameras, user_input, self._errors)
            if not self._errors:
                return self.async_create_entry(
                    title="iHanoi Live Snapshot",
                    data={
                        CONF_CAMERAS: self._selected_cameras,
                        CONF_UPDATE_INTERVAL: self._update_interval,
                        CONF_VIDEO_FRAME_RATE: self._video_frame_rate,
                        **self._live_settings,
                        CONF_CAMERA_QUALITY: quality,
                    },
                )

        return self.async_show_form(
            step_id="quality",
            data_schema=_camera_quality_schema(self._selected_cameras, {}),
            errors=self._errors,
            description_placeholders={
                "camera_list": _camera_list_placeholder(self._selected_cameras, self._cameras)
            },
        )


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Change which cameras are synced, the refresh interval, and per-camera JPEG
    quality after setup."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry
        self._errors: dict[str, str] = {}
        self._cameras: dict[str, dict[str, Any]] = {}
        self._selected_cameras: list[str] = []
        self._update_interval: int = DEFAULT_UPDATE_INTERVAL_MINUTES
        self._video_frame_rate = DEFAULT_VIDEO_FRAME_RATE
        self._live_settings: dict[str, Any] = dict(LIVE_DEFAULTS)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        self._errors = {}
        if not self._cameras:
            self._cameras = await self.hass.async_add_executor_job(
                api.load_camera_list, _CAMERA_LIST_PATH
            )
        current = self._config_entry.options.get(
            CONF_CAMERAS, self._config_entry.data.get(CONF_CAMERAS, [])
        )
        # A selected camera can be absent from the bundled list (e.g. it dropped off the
        # live API before the carry-over in device.py existed) -- still offer it as an
        # option, otherwise it can't be seen, let alone unticked, in this dropdown.
        for camera_id in current:
            self._cameras.setdefault(camera_id, {})
        current_interval = self._config_entry.options.get(
            CONF_UPDATE_INTERVAL,
            self._config_entry.data.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL_MINUTES),
        )
        current_frame_rate = self._config_entry.options.get(
            CONF_VIDEO_FRAME_RATE,
            self._config_entry.data.get(CONF_VIDEO_FRAME_RATE, DEFAULT_VIDEO_FRAME_RATE),
        )

        current_live = {
            key: self._config_entry.options.get(
                key, self._config_entry.data.get(key, LIVE_DEFAULTS[key])
            )
            for key in LIVE_KEYS
        }

        if user_input is not None:
            selected = user_input[CONF_CAMERAS]
            update_interval = _parse_update_interval(user_input[CONF_UPDATE_INTERVAL], self._errors)
            video_frame_rate = _parse_video_frame_rate(
                user_input.get(CONF_VIDEO_FRAME_RATE, current_frame_rate), self._errors
            )
            live_settings = _parse_live_settings(user_input, current_live, self._errors)
            if not selected:
                self._errors["base"] = "no_cameras_selected"
            elif not self._errors:
                self._selected_cameras = selected
                self._update_interval = update_interval
                self._video_frame_rate = video_frame_rate
                self._live_settings = live_settings
                return await self.async_step_quality()

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CAMERAS, default=current): _camera_selector(self._cameras),
                    vol.Required(
                        CONF_UPDATE_INTERVAL, default=str(current_interval)
                    ): _UPDATE_INTERVAL_SELECTOR,
                    vol.Required(
                        CONF_VIDEO_FRAME_RATE, default=current_frame_rate
                    ): _VIDEO_FRAME_RATE_SELECTOR,
                    **_live_schema(current_live),
                }
            ),
            errors=self._errors,
        )

    async def async_step_quality(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Second step: per-camera JPEG compression quality, defaulting to whatever's
        already configured for a given camera_id (or DEFAULT_JPEG_QUALITY if it's newly
        selected)."""
        self._errors = {}
        current_quality = self._config_entry.options.get(
            CONF_CAMERA_QUALITY, self._config_entry.data.get(CONF_CAMERA_QUALITY, {})
        )

        if user_input is not None:
            quality = _parse_camera_quality(self._selected_cameras, user_input, self._errors)
            if not self._errors:
                # Keep the switches' latest values when saving camera/quality options,
                # and discard settings for cameras that were deselected.
                current_video = self._config_entry.options.get(
                    CONF_CAMERA_LOAD_VIDEO,
                    self._config_entry.data.get(CONF_CAMERA_LOAD_VIDEO, {}),
                )
                video_settings = {}
                for key in (CONF_CAMERA_VIDEO_DURATION, CONF_CAMERA_VIDEO_RESOLUTION):
                    current = self._config_entry.options.get(
                        key, self._config_entry.data.get(key, {})
                    )
                    video_settings[key] = {
                        camera_id: current[camera_id]
                        for camera_id in self._selected_cameras if camera_id in current
                    }
                return self.async_create_entry(
                    title="",
                    data={
                        CONF_CAMERAS: self._selected_cameras,
                        CONF_UPDATE_INTERVAL: self._update_interval,
                        CONF_VIDEO_FRAME_RATE: self._video_frame_rate,
                        **self._live_settings,
                        CONF_CAMERA_QUALITY: quality,
                        **video_settings,
                        CONF_CAMERA_LOAD_VIDEO: {
                            camera_id: current_video.get(camera_id, DEFAULT_LOAD_VIDEO)
                            for camera_id in self._selected_cameras
                        },
                    },
                )

        return self.async_show_form(
            step_id="quality",
            data_schema=_camera_quality_schema(self._selected_cameras, current_quality),
            errors=self._errors,
            description_placeholders={
                "camera_list": _camera_list_placeholder(self._selected_cameras, self._cameras)
            },
        )
