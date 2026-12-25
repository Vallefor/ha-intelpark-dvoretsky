"""Constants for the Дворецкий (Интеллект-Парк) integration."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "intelpark_dvoretsky"

API_BASE_URL = "https://core.internal.intelpark.ru/api/"
VIDEO_HOST_PATTERN = r"^video[0-9]+\.intelpark\.ru$"

CONF_PHONE = "phone"
CONF_HASH = "hash"
CONF_PHID = "phid"
CONF_CODE = "code"

CONF_ENABLE_HLS = "enable_hls"
CONF_SNAPSHOT_INTERVAL = "snapshot_interval"

DEFAULT_ENABLE_HLS = False
DEFAULT_SNAPSHOT_INTERVAL = 3.0
MIN_SNAPSHOT_INTERVAL = 1.0
MAX_SNAPSHOT_INTERVAL = 60.0

DEFAULT_SCAN_INTERVAL = timedelta(minutes=5)
STREAM_TOKEN_REFRESH_MARGIN_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 15

PLATFORMS: list[str] = ["button", "camera"]
