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
from .const import DOMAIN
from .coordinator import IntelparkDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IntelparkConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Intelpark camera entities from a config entry."""
    coordinator = entry.runtime_data
    entities = [
        IntelparkCamera(coordinator, entry.entry_id, cam_id)
        for cam_id in coordinator.data.cameras
    ]
    async_add_entities(entities)


class IntelparkCamera(
    CoordinatorEntity[IntelparkDataUpdateCoordinator], Camera
):
    """Camera entity providing JPEG snapshots and live HLS stream."""

    def __init__(
        self,
        coordinator: IntelparkDataUpdateCoordinator,
        entry_id: str,
        cam_id: str,
    ) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        Camera.__init__(self)
        self._cam_id = cam_id
        self._entry_id = entry_id
        self._attr_unique_id = f"{entry_id}_camera_{cam_id}"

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
        if cam and cam.stream:
            return CameraEntityFeature.STREAM
        return CameraEntityFeature(0)

    @property
    def device_info(self) -> DeviceInfo:
        cam = self._camera
        obj_name = cam.object_name if cam and cam.object_name else "Камеры Дворецкий"
        # Try to attach to the matching gate object device if object_name matches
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
            return None

        if cam.snapshot:
            snapshot_url = build_snapshot_url(cam.snapshot, cam.stream_token)
            image = await self.coordinator.client.async_fetch_bytes(snapshot_url)
            if image:
                return image

        # Fallback: check linked gate's inline snapshotImage if present
        if self.coordinator.data:
            for gate in self.coordinator.data.gates.values():
                if gate.live_cam == self._cam_id or f"gate_{gate.gid}" == self._cam_id:
                    if gate.snapshot_image:
                        if gate.snapshot_image.startswith(("http://", "https://")):
                            return await self.coordinator.client.async_fetch_bytes(
                                gate.snapshot_image
                            )
                        try:
                            raw_b64 = gate.snapshot_image.split(",", 1)[-1]
                            return base64.b64decode(raw_b64)
                        except (ValueError, TypeError):
                            _LOGGER.debug("Invalid base64 snapshotImage on gate %s", gate.gid)
        return None

    async def stream_source(self) -> str | None:
        """Return authenticated HLS URL (index.m3u8?token=...) for HA stream."""
        cam = await self.coordinator.async_get_fresh_camera(self._cam_id)
        if cam is None or not cam.stream:
            return None
        if cam.stream_token:
            return build_hls_url(cam.stream, cam.stream_token)
        # Fallback if stream URL already contains full authenticated URL
        return cam.stream
