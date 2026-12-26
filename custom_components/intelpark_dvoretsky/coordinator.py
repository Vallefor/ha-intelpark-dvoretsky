"""DataUpdateCoordinator for Дворецкий (Интеллект-Парк)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    CameraInfo,
    GateInfo,
    IntelparkApiClient,
    IntelparkAuthError,
    IntelparkError,
    is_flag_enabled,
    is_http_url,
)
from .const import (
    CONF_HASH,
    CONF_PHID,
    CONF_PHONE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    STREAM_TOKEN_REFRESH_MARGIN_SECONDS,
)
from .stream_server import IntelparkStreamServer

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class IntelparkData:
    """Combined data returned by the coordinator."""

    gates: dict[str, GateInfo]
    cameras: dict[str, CameraInfo]


class IntelparkDataUpdateCoordinator(DataUpdateCoordinator[IntelparkData]):
    """Coordinator fetching barriers and cameras (with stream tokens)."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        client: IntelparkApiClient,
        entry: ConfigEntry,
        stream_server: IntelparkStreamServer | None = None,
    ) -> None:
        self.client = client
        self.stream_server = stream_server
        self.phone: str = entry.data[CONF_PHONE]
        self.auth_hash: str = entry.data[CONF_HASH]
        self.phid: str = entry.data.get(CONF_PHID, "")
        self._token_lock = asyncio.Lock()

        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{self.phone}",
            update_interval=DEFAULT_SCAN_INTERVAL,
            config_entry=entry,
        )

    async def _async_update_data(self) -> IntelparkData:
        """Fetch gates and cameras from Intelpark API."""
        try:
            gates_list = await self.client.async_get_gates(
                self.phone, self.auth_hash, self.phid
            )
        except IntelparkAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except IntelparkError as err:
            raise UpdateFailed(str(err)) from err

        cameras_list: list[CameraInfo] = []
        try:
            cameras_list = await self.client.async_get_cameras(
                self.phone, self.auth_hash, self.phid
            )
        except IntelparkAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except IntelparkError as err:
            _LOGGER.warning("Failed to fetch get_cameras (continuing with gate cameras): %s", err)

        gates = {gate.gid: gate for gate in gates_list}
        cameras = {cam.cam_id: cam for cam in cameras_list}

        # Track stream URLs already provided by get_cameras to avoid duplicates
        known_streams = {
            cam.stream.rstrip("/") for cam in cameras_list if cam.stream
        }

        # Add barrier cameras exposed directly on get_gates objects.
        # Note: in Intelpark API, gate.liveCam is a flag ("1"/"0"), NOT a camera ID,
        # gate.snapshotImage holds the JPEG snapshot URL, and gate.liveUrl is the
        # base HLS stream URL (without /index.m3u8).
        for gate in gates_list:
            live_enabled = (
                is_flag_enabled(gate.live_cam)
                if gate.live_cam != ""
                else is_http_url(gate.live_url)
            )
            stream_url = gate.live_url.strip() if live_enabled and is_http_url(gate.live_url) else ""
            snapshot_url = ""
            if is_http_url(gate.snapshot_image):
                snapshot_url = gate.snapshot_image.strip()
            elif is_http_url(gate.snapshot):
                snapshot_url = gate.snapshot.strip()

            if not stream_url and not snapshot_url and not gate.snapshot_image:
                continue
            if stream_url and stream_url.rstrip("/") in known_streams:
                continue

            synthetic_id = f"gate_{gate.gid}"
            if synthetic_id not in cameras:
                cameras[synthetic_id] = CameraInfo(
                    cam_id=synthetic_id,
                    cam_name=f"{gate.name} (камера)",
                    object_name=gate.object_name,
                    snapshot=snapshot_url,
                    stream=stream_url,
                    stream_token="",
                    stream_token_valid_till=0,
                )

        return IntelparkData(gates=gates, cameras=cameras)

    async def async_open_gate(self, gate_id: str) -> bool:
        """Open a barrier via API."""
        try:
            return await self.client.async_open_gate(
                gate_id, self.phone, self.auth_hash, self.phid
            )
        except IntelparkAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err

    async def async_get_fresh_camera(self, cam_id: str) -> CameraInfo | None:
        """Return camera info, refreshing streamToken if it is close to expiry."""
        data = self.data
        cam = data.cameras.get(cam_id) if data else None
        if cam is None:
            return None

        # Synthetic gate-only camera without a token does not need token refresh
        if cam_id.startswith("gate_") and not cam.stream_token:
            return cam

        now = int(time.time())
        needs_refresh = (
            not cam.stream_token
            or (
                cam.stream_token_valid_till > 0
                and now >= cam.stream_token_valid_till - STREAM_TOKEN_REFRESH_MARGIN_SECONDS
            )
        )
        if not needs_refresh:
            return cam

        async with self._token_lock:
            # Re-check after acquiring lock in case another caller just refreshed
            current = self.data.cameras.get(cam_id) if self.data else None
            now = int(time.time())
            if (
                current is not None
                and current.stream_token
                and (
                    current.stream_token_valid_till == 0
                    or now < current.stream_token_valid_till - STREAM_TOKEN_REFRESH_MARGIN_SECONDS
                )
            ):
                return current

            try:
                refreshed = await self.client.async_get_cameras(
                    self.phone, self.auth_hash, self.phid, cam_id=cam_id
                )
                if not refreshed:
                    refreshed = await self.client.async_get_cameras(
                        self.phone, self.auth_hash, self.phid
                    )
            except IntelparkAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except IntelparkError as err:
                _LOGGER.warning("Failed to refresh token for camera %s: %s", cam_id, err)
                return current

            if self.data:
                for updated in refreshed:
                    self.data.cameras[updated.cam_id] = updated
                return self.data.cameras.get(cam_id, current)
            return refreshed[0] if refreshed else current
