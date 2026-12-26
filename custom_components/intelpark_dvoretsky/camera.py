"""Camera entities for Дворецкий (Интеллект-Парк)."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import logging
import time
from typing import Any

from aiohttp import web

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import IntelparkConfigEntry
from .api import CameraInfo, build_hls_url, build_snapshot_url
from .const import (
    CONF_ENABLE_HLS,
    CONF_ENABLE_SYNTHETIC_STREAM,
    CONF_SNAPSHOT_INTERVAL,
    DEFAULT_ENABLE_HLS,
    DEFAULT_ENABLE_SYNTHETIC_STREAM,
    DEFAULT_SNAPSHOT_INTERVAL,
    DOMAIN,
    MAX_SNAPSHOT_INTERVAL,
    MIN_SNAPSHOT_INTERVAL,
)
from .coordinator import IntelparkDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

_BACKOFF_HTTP_STATUSES = {429, 500, 502, 503, 504}
_MAX_BACKOFF_SECONDS = 30.0
_MJPEG_BOUNDARY = "frameboundary"
_MJPEG_KEEPALIVE_MAX_SECONDS = 15.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IntelparkConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Intelpark camera entities from a config entry."""
    coordinator = entry.runtime_data
    enable_hls = bool(entry.options.get(CONF_ENABLE_HLS, DEFAULT_ENABLE_HLS))
    enable_synthetic = bool(
        entry.options.get(CONF_ENABLE_SYNTHETIC_STREAM, DEFAULT_ENABLE_SYNTHETIC_STREAM)
    )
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
            enable_synthetic_stream=enable_synthetic,
            snapshot_interval=snapshot_interval,
        )
        for cam_id in coordinator.data.cameras
    ]
    async_add_entities(entities)


class IntelparkCamera(
    CoordinatorEntity[IntelparkDataUpdateCoordinator], Camera
):
    """Camera entity providing JPEG snapshots, native HLS, and on-demand H.264 stream."""

    def __init__(
        self,
        coordinator: IntelparkDataUpdateCoordinator,
        entry_id: str,
        cam_id: str,
        *,
        enable_hls: bool = DEFAULT_ENABLE_HLS,
        enable_synthetic_stream: bool = DEFAULT_ENABLE_SYNTHETIC_STREAM,
        snapshot_interval: float = DEFAULT_SNAPSHOT_INTERVAL,
    ) -> None:
        CoordinatorEntity.__init__(self, coordinator)
        Camera.__init__(self)
        self._cam_id = cam_id
        self._entry_id = entry_id
        self._enable_hls = enable_hls
        self._enable_synthetic_stream = enable_synthetic_stream
        self._attr_frame_interval = snapshot_interval
        self._attr_unique_id = f"{entry_id}_camera_{cam_id}"
        self._fetch_lock = asyncio.Lock()
        self._last_image: bytes | None = None
        self._last_image_at: float = 0.0
        self._last_image_utc: str | None = None
        self._last_status: int | None = None
        self._backoff_until: float = 0.0
        self._consecutive_errors: int = 0

        if self._enable_synthetic_stream and self.coordinator.stream_server:
            self.coordinator.stream_server.register_camera(
                self._cam_id, self.async_camera_image
            )

    async def async_will_remove_from_hass(self) -> None:
        """Unregister camera from local stream server on removal."""
        if self.coordinator.stream_server:
            self.coordinator.stream_server.unregister_camera(self._cam_id)
        await super().async_will_remove_from_hass()

    @property
    def _camera(self) -> CameraInfo | None:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.cameras.get(self._cam_id)

    @property
    def _has_synthetic_stream(self) -> bool:
        cam = self._camera
        server = self.coordinator.stream_server
        return bool(
            self._enable_synthetic_stream
            and server
            and server.available
            and cam is not None
            and (cam.snapshot or self._cam_id.startswith("gate_"))
        )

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
        if (self._enable_hls and cam and cam.stream) or self._has_synthetic_stream:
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
            "synthetic_stream_enabled": self._has_synthetic_stream,
            "has_snapshot": bool(cam.snapshot),
            "frame_interval": self._attr_frame_interval,
        }
        if self._last_status is not None:
            attrs["last_snapshot_status"] = self._last_status
        if self._last_image_utc is not None:
            attrs["last_snapshot_updated"] = self._last_image_utc
        if cam.stream_token_valid_till:
            attrs["stream_token_valid_till"] = cam.stream_token_valid_till
        return attrs

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return JPEG snapshot from the camera with single-flight cache and backoff."""
        cache_ttl = max(0.8, self._attr_frame_interval * 0.8)

        async with self._fetch_lock:
            now = time.monotonic()

            # Deduplicate concurrent/rapid requests across multiple open clients
            if self._last_image is not None and (now - self._last_image_at) < cache_ttl:
                return self._last_image

            # Respect backoff window after upstream 502/503/429 errors
            if self._last_image is not None and now < self._backoff_until:
                return self._last_image

            cam = await self.coordinator.async_get_fresh_camera(self._cam_id)
            if cam is None:
                return self._last_image

            image: bytes | None = None
            status: int | None = None
            snapshot_url = ""

            if cam.snapshot:
                snapshot_url = build_snapshot_url(cam.snapshot, cam.stream_token)
                image, status = await self.coordinator.client.async_fetch_snapshot(
                    snapshot_url
                )

            # Fallback: check linked gate's inline snapshotImage if present
            if not image and self.coordinator.data and self._cam_id.startswith("gate_"):
                gate_id = self._cam_id.removeprefix("gate_")
                gate = self.coordinator.data.gates.get(gate_id)
                if gate and gate.snapshot_image:
                    if gate.snapshot_image.startswith(("http://", "https://")):
                        if gate.snapshot_image != snapshot_url:
                            snapshot_url = gate.snapshot_image
                            (
                                image,
                                status,
                            ) = await self.coordinator.client.async_fetch_snapshot(
                                snapshot_url
                            )
                    else:
                        try:
                            raw_b64 = gate.snapshot_image.split(",", 1)[-1]
                            image = base64.b64decode(raw_b64)
                            status = 200
                        except (ValueError, TypeError):
                            _LOGGER.debug(
                                "Invalid base64 snapshotImage on gate %s", gate.gid
                            )

            self._last_status = status

            if image:
                self._last_image = image
                self._last_image_at = time.monotonic()
                self._last_image_utc = datetime.now(timezone.utc).isoformat()
                self._consecutive_errors = 0
                self._backoff_until = 0.0
                return image

            # Apply gentle backoff on upstream overload/rate-limit or transport errors
            if status in _BACKOFF_HTTP_STATUSES or status is None:
                self._consecutive_errors += 1
                base_delay = max(10.0, self._attr_frame_interval * 1.5)
                delay = min(
                    _MAX_BACKOFF_SECONDS,
                    base_delay * (1.5 ** (self._consecutive_errors - 1)),
                )
                self._backoff_until = time.monotonic() + delay
                _LOGGER.warning(
                    "Snapshot fetch failed for %s (HTTP %s); backing off for %.0fs",
                    self._cam_id,
                    status if status is not None else "error",
                    delay,
                )
            elif status is not None:
                _LOGGER.warning(
                    "Snapshot fetch returned HTTP %s for %s", status, self._cam_id
                )

            # Keep MJPEG stream alive on transient errors
            return self._last_image

    async def handle_async_mjpeg_stream(
        self, request: web.Request
    ) -> web.StreamResponse | None:
        """Serve proxy-friendly MJPEG stream with X-Accel-Buffering: no and keepalive."""
        interval = self.frame_interval
        if "interval" in request.query:
            try:
                interval = max(0.5, float(request.query["interval"]))
            except (TypeError, ValueError):
                pass

        keepalive_interval = min(interval, _MJPEG_KEEPALIVE_MAX_SECONDS)

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": f"multipart/x-mixed-replace; boundary={_MJPEG_BOUNDARY}",
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)

        last_sent_bytes: bytes | None = None
        last_sent_at = 0.0

        try:
            while request.transport is not None and not request.transport.is_closing():
                img_bytes = await self.async_camera_image()
                now = time.monotonic()

                if img_bytes and (
                    img_bytes != last_sent_bytes
                    or (now - last_sent_at) >= keepalive_interval
                ):
                    chunk = (
                        f"--{_MJPEG_BOUNDARY}\r\n"
                        f"Content-Type: {self.content_type}\r\n"
                        f"Content-Length: {len(img_bytes)}\r\n\r\n"
                    ).encode("utf-8") + img_bytes + b"\r\n"
                    await response.write(chunk)
                    last_sent_bytes = img_bytes
                    last_sent_at = now

                await asyncio.sleep(keepalive_interval)
        except (asyncio.CancelledError, ConnectionResetError):
            _LOGGER.debug("MJPEG stream closed for %s", self._cam_id)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("MJPEG stream ended for %s: %s", self._cam_id, err)

        return response

    async def stream_source(self) -> str | None:
        """Return native HLS URL or local on-demand H.264 MPEG-TS stream URL."""
        cam = await self.coordinator.async_get_fresh_camera(self._cam_id)
        if cam is None:
            return None

        if self._enable_hls and cam.stream:
            return build_hls_url(cam.stream, cam.stream_token) or cam.stream

        if self._has_synthetic_stream and self.coordinator.stream_server:
            return self.coordinator.stream_server.get_stream_url(self._cam_id)

        return None
