"""Camera entities for Дворецкий (Интеллект-Парк)."""

from __future__ import annotations

import base64
import logging
from typing import Any

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import IntelparkConfigEntry
from .api import CameraInfo, build_hls_url, build_snapshot_url
from .const import (
    CONF_ENABLE_HLS,
    CONF_SNAPSHOT_INTERVAL,
    DEFAULT_ENABLE_HLS,
    DEFAULT_SNAPSHOT_INTERVAL,
    DOMAIN,
    MAX_SNAPSHOT_INTERVAL,
    MIN_SNAPSHOT_INTERVAL,
)
from .coordinator import IntelparkDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IntelparkConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Intelpark camera entities from a config entry."""
    coordinator = entry.runtime_data
    enable_hls = bool(entry.options.get(CONF_ENABLE_HLS, DEFAULT_ENABLE_HLS))
    raw_interval = float(
        entry.options.get(CONF_SNAPSHOT_INTERVAL, DEFAULT_SNAPSHOT_INTERVAL)
    )
    snapshot_interval = max(
        MIN_SNAPSHOT_INTERVAL, min(MAX_SNAPSHOT_INTERVAL, raw_interval)
    )
    entities = [
        IntelparkCamera(
            coordinator,
            entry.entry_id,
            cam_id,
            enable_hls=enable_hls,
            snapshot_interval=snapshot_interval,
        )
        for cam_id in coordinator.data.cameras
    ]
    async_add_entities(entities)


class IntelparkCamera(
    CoordinatorEntity[IntelparkDataUpdateCoordinator], Camera
):
    """Camera entity providing JPEG snapshots (MJPEG polling) and optional HLS."""

    def __init__(
        self,
        coordinator: IntelparkDataUpdateCoordinator,
        entry_id: str,
        cam_id: str,
        *,
        enable_hls: bool = DEFAULT_ENABLE_HLS,
        snapshot_interval: float = DEFAULT_SNAPSHOT_INTERVAL,
    ) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        Camera.__init__(self)
        self._cam_id = cam_id
        self._entry_id = entry_id
        self._enable_hls = enable_hls
        self._attr_frame_interval = snapshot_interval
        self._attr_unique_id = f"{entry_id}_camera_{cam_id}"
        self._last_image: bytes | None = None

    @property
    def _camera(self) -> CameraInfo | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.cameras.get(self._cam_id)

    @property
    def available(self) -> bool:
        return super().available and self._camera is not None

    @property
    def name(self) -> str:
        cam = self._camera
        if cam is None:
            return f"Камера {self._cam_id}"
        return cam.cam_name

    @property
    def supported_features(self) -> CameraEntityFeature:
        cam = self._camera
        if self._enable_hls and cam and cam.stream:
            return CameraEntityFeature.STREAM
        return CameraEntityFeature(0)

    @property
    def device_info(self) -> DeviceInfo:
        cam = self._camera
        obj_name = cam.object_name if cam and cam.object_name else "Камеры Дворецкий"
        # Attach to the matching gate object device if object_name matches
        device_key = f"{self._entry_id}_cameras_{obj_name}"
        if self.coordinator.data and cam and cam.object_name:
            for gate in self.coordinator.data.gates.values():
                if gate.object_name == cam.object_name and gate.oid:
                    device_key = f"{self._entry_id}_obj_{gate.oid}"
                    break
        return DeviceInfo(
            identifiers={(DOMAIN, device_key)},
            name=obj_name,
            manufacturer="Интеллект-Парк",
            model="Дворецкий",
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        cam = self._camera
        if cam is None:
            return {}
        attrs: dict[str, Any] = {
            "cam_id": cam.cam_id,
            "object_name": cam.object_name,
            "has_stream": bool(cam.stream),
            "hls_enabled": self._enable_hls,
            "has_snapshot": bool(cam.snapshot),
            "frame_interval": self._attr_frame_interval,
        }
        if cam.stream_token_valid_till:
            attrs["stream_token_valid_till"] = cam.stream_token_valid_till
        return attrs

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return JPEG snapshot from the camera."""
        cam = await self.coordinator.async_get_fresh_camera(self._cam_id)
        if cam is None:
            return self._last_image

        image: bytes | None = None
        if cam.snapshot:
            snapshot_url = build_snapshot_url(cam.snapshot, cam.stream_token)
            image = await self.coordinator.client.async_fetch_bytes(snapshot_url)

        # Fallback: check linked gate's inline snapshotImage if present
        if not image and self.coordinator.data and self._cam_id.startswith("gate_"):
            gate_id = self._cam_id.removeprefix("gate_")
            gate = self.coordinator.data.gates.get(gate_id)
            if gate and gate.snapshot_image:
                if gate.snapshot_image.startswith(("http://", "https://")):
                    image = await self.coordinator.client.async_fetch_bytes(
                        gate.snapshot_image
                    )
                else:
                    try:
                        raw_b64 = gate.snapshot_image.split(",", 1)[-1]
                        image = base64.b64decode(raw_b64)
                    except (ValueError, TypeError):
                        _LOGGER.debug("Invalid base64 snapshotImage on gate %s", gate.gid)

        if image:
            self._last_image = image
            return image

        # Keep MJPEG stream alive on transient network hiccups
        return self._last_image

    async def stream_source(self) -> str | None:
        """Return HLS URL (<stream>/index.m3u8[?token=...]) when HLS is enabled."""
        if not self._enable_hls:
            return None
        cam = await self.coordinator.async_get_fresh_camera(self._cam_id)
        if cam is None or not cam.stream:
            return None
        return build_hls_url(cam.stream, cam.stream_token) or cam.stream
