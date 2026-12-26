"""Async API client for Дворецкий (Интеллект-Парк)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp

from .const import API_BASE_URL, REQUEST_TIMEOUT_SECONDS, VIDEO_HOST_PATTERN

_LOGGER = logging.getLogger(__name__)

_VIDEO_HOST_RE = re.compile(VIDEO_HOST_PATTERN)
_DEFAULT_HEADERS = {"Accept-Encoding": "identity"}


class IntelparkError(Exception):
    """Base error for Intelpark API."""


class IntelparkAuthError(IntelparkError):
    """Authentication or session error."""


class IntelparkConnectionError(IntelparkError):
    """Network or HTTP transport error."""


@dataclass(slots=True)
class GateInfo:
    """Single barrier/gate returned by get_gates."""

    oid: str
    object_name: str
    gid: str
    name: str
    phone: str = ""
    lat: str = ""
    lng: str = ""
    snapshot: str = ""
    snapshot_image: str = ""
    live_cam: str = ""
    live_url: str = ""


@dataclass(slots=True)
class CameraInfo:
    """Camera entry returned by get_cameras."""

    cam_id: str
    cam_name: str
    object_name: str
    snapshot: str
    stream: str
    stream_token: str
    stream_token_valid_till: int  # Unix timestamp in seconds


def normalize_phone(raw_phone: str) -> str:
    """Normalize Russian phone number to 11 digits starting with '7'."""
    digits = re.sub(r"\D+", "", raw_phone or "")
    if len(digits) == 10:
        return f"7{digits}"
    if len(digits) == 11 and digits.startswith("8"):
        return f"7{digits[1:]}"
    return digits


def normalize_epoch_seconds(value: Any) -> int:
    """Convert numeric timestamp (seconds or milliseconds) to epoch seconds."""
    if value is None or isinstance(value, bool):
        return 0
    try:
        ts = int(float(value))
    except (TypeError, ValueError):
        return 0
    if ts > 10**12:
        ts //= 1000
    return max(0, ts)


def _is_truthy_non_sentinel(value: Any) -> bool:
    """Check that value is a non-empty string and not 'true'/'false' sentinel."""
    if value is None or isinstance(value, bool):
        return False
    text = str(value).strip()
    return bool(text) and text.lower() not in {"false", "true", "null", "none"}


def _is_auth_denied_value(auth_val: Any) -> bool:
    """Detect explicit auth denial returned by old_person_v2 endpoints."""
    if auth_val is None:
        return False
    if isinstance(auth_val, bool):
        return not auth_val
    text = str(auth_val).strip().lower()
    return text in {"false", "0", "no", "denied", "error", "unauthorized", ""}


def is_http_url(value: str | None) -> bool:
    """Return True if value looks like an HTTP(S) URL."""
    raw = (value or "").strip()
    if not raw:
        return False
    parts = urlsplit(raw)
    return parts.scheme in {"http", "https"} and bool(parts.hostname)


def is_flag_enabled(value: Any) -> bool:
    """Interpret API flag strings ('1', 'true', True) as boolean."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes"}


def build_hls_url(
    stream_url: str,
    stream_token: str = "",
    filename: str = "index.m3u8",
) -> str:
    """Build HLS stream URL (<stream>/index.m3u8[?token=<token>])."""
    raw = (stream_url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return ""
    if parts.scheme == "https" and not _VIDEO_HOST_RE.match(parts.hostname):
        _LOGGER.debug("Unexpected video host in stream URL: %s", parts.hostname)
    path = parts.path.rstrip("/")
    lower_path = path.lower()
    if not lower_path.endswith((".m3u8", ".mjpg", ".mjpeg", ".mp4", ".jpg", ".jpeg", ".png")):
        path = f"{path}/{filename.lstrip('/')}"
    query_items = list(parse_qsl(parts.query))
    token = (stream_token or "").strip()
    if token:
        query_items = [(k, v) for k, v in query_items if k != "token"]
        query_items.append(("token", token))
    return urlunsplit((parts.scheme, parts.netloc, path, urlencode(query_items), ""))


def build_snapshot_url(snapshot_url: str, stream_token: str) -> str:
    """Build authenticated JPEG snapshot URL (<snapshot>?token=<token>)."""
    raw = (snapshot_url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return ""
    token = (stream_token or "").strip()
    if not token:
        return raw
    query_items = [(k, v) for k, v in parse_qsl(parts.query) if k != "token"]
    query_items.append(("token", token))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query_items), ""))


def parse_gates_payload(payload: Any) -> list[GateInfo]:
    """Parse get_gates JSON payload into a flat list of GateInfo."""
    if isinstance(payload, dict):
        if "auth" in payload and _is_auth_denied_value(payload.get("auth")):
            raise IntelparkAuthError(
                str(payload.get("message") or "Session expired or unauthorized")
            )
        # Some backend error payloads come back as {"errors": [...]}
        if payload.get("errors"):
            raise IntelparkError("; ".join(str(e) for e in payload["errors"]))
        items = payload.get("list") or payload.get("objects") or []
    elif isinstance(payload, list):
        items = payload
    else:
        return []

    gates: list[GateInfo] = []
    for obj in items:
        if not isinstance(obj, dict):
            continue
        oid = str(obj.get("oid") or "").strip()
        obj_name = str(obj.get("name") or "").strip()
        raw_gates = obj.get("gates")
        if not isinstance(raw_gates, list):
            continue
        for g in raw_gates:
            if not isinstance(g, dict):
                continue
            gid = str(g.get("gid") or "").strip()
            if not gid:
                continue
            gates.append(
                GateInfo(
                    oid=oid,
                    object_name=obj_name,
                    gid=gid,
                    name=str(g.get("name") or f"Шлагбаум {gid}").strip(),
                    phone=str(g.get("phone") or "").strip(),
                    lat=str(g.get("lat") or "").strip(),
                    lng=str(g.get("lng") or "").strip(),
                    snapshot=str(g.get("snapshot") or "").strip(),
                    snapshot_image=str(g.get("snapshotImage") or "").strip(),
                    live_cam=str(g.get("liveCam") or "").strip(),
                    live_url=str(g.get("liveUrl") or "").strip(),
                )
            )
    return gates


def _parse_camera_entry(entry: dict[str, Any]) -> CameraInfo | None:
    """Parse a single camera dictionary into CameraInfo."""
    cam_id = str(entry.get("camId") or "").strip()
    if not cam_id:
        return None
    return CameraInfo(
        cam_id=cam_id,
        cam_name=str(entry.get("camName") or f"Камера {cam_id}").strip(),
        object_name=str(entry.get("objectName") or "").strip(),
        snapshot=str(entry.get("snapshot") or "").strip(),
        stream=str(entry.get("stream") or "").strip(),
        stream_token=str(entry.get("streamToken") or "").strip(),
        stream_token_valid_till=normalize_epoch_seconds(
            entry.get("streamTokenValidTill")
        ),
    )


def parse_cameras_payload(payload: Any) -> list[CameraInfo]:
    """Parse get_cameras JSON payload (mirrors CamerasListResponseAdapter)."""
    if isinstance(payload, dict):
        if "auth" in payload and _is_auth_denied_value(payload.get("auth")):
            raise IntelparkAuthError(
                str(payload.get("message") or "Session expired or unauthorized")
            )
        # Single camera response (when camId query param is supplied)
        if "camId" in payload and "list" not in payload:
            cam = _parse_camera_entry(payload)
            return [cam] if cam else []
        raw_list = payload.get("list")
        if raw_list is None:
            return []
        if not isinstance(raw_list, list):
            return []
    elif isinstance(payload, list):
        raw_list = payload
    else:
        return []

    cameras: list[CameraInfo] = []
    for item in raw_list:
        # API occasionally puts boolean `false` inside the `list` array
        if not isinstance(item, dict):
            continue
        cam = _parse_camera_entry(item)
        if cam is not None:
            cameras.append(cam)
    return cameras


class IntelparkApiClient:
    """Asynchronous client for the Intelpark (Дворецкий) API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str = API_BASE_URL,
    ) -> None:
        self._session = session
        self._base_url = base_url.rstrip("/") + "/"
        self._snapshot_semaphore = asyncio.Semaphore(1)

    async def _request_json(
        self,
        path: str,
        params: dict[str, Any],
    ) -> Any:
        url = f"{self._base_url}{path.lstrip('/')}"
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
        try:
            async with self._session.get(
                url,
                params=params,
                headers=_DEFAULT_HEADERS,
                timeout=timeout,
            ) as resp:
                if resp.status in (401, 403):
                    raise IntelparkAuthError(f"HTTP {resp.status} from {path}")
                if resp.status >= 400:
                    text = await resp.text()
                    raise IntelparkConnectionError(
                        f"HTTP {resp.status} from {path}: {text[:200]}"
                    )
                return await resp.json(content_type=None)
        except (IntelparkAuthError, IntelparkConnectionError):
            raise
        except (aiohttp.ClientError, TimeoutError) as err:
            raise IntelparkConnectionError(f"Request to {path} failed: {err}") from err
        except ValueError as err:
            raise IntelparkError(f"Invalid JSON from {path}: {err}") from err

    @staticmethod
    def _auth_params(phone: str, auth_hash: str, phid: str = "") -> dict[str, str]:
        return {
            "phone": normalize_phone(phone),
            "phid": phid or "",
            "hash": auth_hash,
        }

    async def async_get_auth_code(self, phone: str) -> dict[str, Any]:
        """Request SMS/auth code for the given phone number."""
        normalized = normalize_phone(phone)
        data = await self._request_json(
            "v1/old_person_v2/get_auth_code",
            {"phone": normalized},
        )
        if not isinstance(data, dict):
            raise IntelparkError("Unexpected response from get_auth_code")
        errors = [str(e) for e in (data.get("errors") or []) if e]
        if errors and not data.get("sent"):
            raise IntelparkAuthError("; ".join(errors))
        if data.get("sent") is False:
            raise IntelparkAuthError("Не удалось отправить код подтверждения")
        return {
            "sent": bool(data.get("sent", True)),
            "success_message": str(data.get("successMessage") or "").strip(),
            "errors": errors,
        }

    async def async_get_auth_hash(self, phone: str, code: str) -> tuple[str, str]:
        """Exchange SMS code for persistent (phone, hash) credentials."""
        normalized = normalize_phone(phone)
        data = await self._request_json(
            "v1/old_person_v2/get_auth_hash",
            {"phone": normalized, "code": str(code).strip()},
        )
        if not isinstance(data, dict):
            raise IntelparkError("Unexpected response from get_auth_hash")
        raw_phone = data.get("phone")
        raw_hash = data.get("hash")
        errors = [str(e) for e in (data.get("errors") or []) if e]
        if not _is_truthy_non_sentinel(raw_phone) or not _is_truthy_non_sentinel(raw_hash):
            raise IntelparkAuthError(
                "; ".join(errors) if errors else "Неверный код подтверждения"
            )
        return normalize_phone(str(raw_phone)), str(raw_hash).strip()

    async def async_check_auth(
        self, phone: str, auth_hash: str, phid: str = ""
    ) -> bool:
        """Verify whether stored credentials are accepted by the server."""
        data = await self._request_json(
            "v1/old_person_v2/check_auth",
            self._auth_params(phone, auth_hash, phid),
        )
        if not isinstance(data, dict):
            return False
        auth_val = data.get("auth")
        return not _is_auth_denied_value(auth_val)

    async def async_get_gates(
        self, phone: str, auth_hash: str, phid: str = ""
    ) -> list[GateInfo]:
        """Fetch all objects and barriers available to the user."""
        data = await self._request_json(
            "v1/old_person_v2/get_gates",
            self._auth_params(phone, auth_hash, phid),
        )
        return parse_gates_payload(data)

    async def async_open_gate(
        self,
        gate_id: str | int,
        phone: str,
        auth_hash: str,
        phid: str = "",
    ) -> bool:
        """Send open command for a specific barrier."""
        params = self._auth_params(phone, auth_hash, phid)
        params["gateId"] = str(gate_id)
        data = await self._request_json("v1/old_person_v2/open_gate", params)
        if not isinstance(data, dict):
            raise IntelparkError("Unexpected response from open_gate")
        if "auth" in data and _is_auth_denied_value(data.get("auth")):
            raise IntelparkAuthError("Session expired while opening gate")
        errors = [str(e) for e in (data.get("errors") or []) if e]
        result = bool(data.get("result"))
        if not result and errors:
            raise IntelparkError("; ".join(errors))
        return result

    async def async_get_cameras(
        self,
        phone: str,
        auth_hash: str,
        phid: str = "",
        cam_id: str | None = None,
    ) -> list[CameraInfo]:
        """Fetch available cameras and their temporary stream tokens."""
        params = self._auth_params(phone, auth_hash, phid)
        if cam_id:
            params["camId"] = str(cam_id)
        data = await self._request_json("v1/old_person_v2/get_cameras", params)
        return parse_cameras_payload(data)

    async def async_fetch_snapshot(self, url: str) -> tuple[bytes | None, int | None]:
        """Download binary JPEG snapshot serialized via semaphore.

        Returns (image_bytes, http_status). http_status is None on transport error.
        """
        if not url:
            return None, None
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
        headers = {"Cache-Control": "no-cache", "Pragma": "no-cache"}
        async with self._snapshot_semaphore:
            try:
                async with self._session.get(
                    url, headers=headers, timeout=timeout
                ) as resp:
                    if resp.status == 200:
                        return await resp.read(), 200
                    return None, resp.status
            except (aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.warning("Failed to fetch snapshot: %s", err)
                return None, None

    async def async_fetch_bytes(self, url: str) -> bytes | None:
        """Download binary image bytes (e.g., JPEG camera snapshot)."""
        data, status = await self.async_fetch_snapshot(url)
        if data is None and status is not None:
            _LOGGER.warning("Snapshot fetch returned HTTP %s for %s", status, url)
        return data
