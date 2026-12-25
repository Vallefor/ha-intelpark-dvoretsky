"""Unit tests for the pure parsing and URL-building helpers in api.py."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest

# Stub aiohttp if not installed in local host Python (Home Assistant provides it)
if "aiohttp" not in sys.modules:
    try:
        import aiohttp  # noqa: F401
    except ModuleNotFoundError:
        aiohttp_stub = types.ModuleType("aiohttp")

        class _ClientError(Exception):
            pass

        class _ClientTimeout:
            def __init__(self, total=None):
                self.total = total

        class _ClientSession:
            pass

        aiohttp_stub.ClientError = _ClientError
        aiohttp_stub.ClientTimeout = _ClientTimeout
        aiohttp_stub.ClientSession = _ClientSession
        sys.modules["aiohttp"] = aiohttp_stub

# Load const.py and api.py directly without requiring homeassistant installed
PKG_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "intelpark_dvoretsky"

pkg = types.ModuleType("intelpark_dvoretsky")
pkg.__path__ = [str(PKG_DIR)]
sys.modules["intelpark_dvoretsky"] = pkg

for mod_name in ("const", "api"):
    spec = importlib.util.spec_from_file_location(
        f"intelpark_dvoretsky.{mod_name}", PKG_DIR / f"{mod_name}.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"intelpark_dvoretsky.{mod_name}"] = mod
    spec.loader.exec_module(mod)

api = sys.modules["intelpark_dvoretsky.api"]


class TestIntelparkApiHelpers(unittest.TestCase):
    def test_normalize_phone(self) -> None:
        self.assertEqual(api.normalize_phone("+7 (999) 123-45-67"), "79991234567")
        self.assertEqual(api.normalize_phone("8-999-123-45-67"), "79991234567")
        self.assertEqual(api.normalize_phone("9991234567"), "79991234567")
        self.assertEqual(api.normalize_phone("79991234567"), "79991234567")

    def test_normalize_epoch_seconds(self) -> None:
        self.assertEqual(api.normalize_epoch_seconds(1760000000), 1760000000)
        self.assertEqual(api.normalize_epoch_seconds(1760000000000), 1760000000)
        self.assertEqual(api.normalize_epoch_seconds(None), 0)
        self.assertEqual(api.normalize_epoch_seconds(False), 0)

    def test_build_urls(self) -> None:
        hls = api.build_hls_url("https://video0.intelpark.ru/cam123", "tok_abc")
        self.assertEqual(hls, "https://video0.intelpark.ru/cam123/index.m3u8?token=tok_abc")

        hls_no_token = api.build_hls_url("https://video0.intelpark.ru/cam123/")
        self.assertEqual(hls_no_token, "https://video0.intelpark.ru/cam123/index.m3u8")

        hls_preserves_query = api.build_hls_url(
            "https://video0.intelpark.ru/cam123?token=inline_tok"
        )
        self.assertEqual(
            hls_preserves_query,
            "https://video0.intelpark.ru/cam123/index.m3u8?token=inline_tok",
        )

        hls_existing = api.build_hls_url(
            "https://video1.intelpark.ru/cam123/index.m3u8", "tok_xyz"
        )
        self.assertEqual(
            hls_existing, "https://video1.intelpark.ru/cam123/index.m3u8?token=tok_xyz"
        )

        snap = api.build_snapshot_url(
            "https://video0.intelpark.ru/cam123/preview.jpg", "tok_abc"
        )
        self.assertEqual(
            snap, "https://video0.intelpark.ru/cam123/preview.jpg?token=tok_abc"
        )

        snap_no_token = api.build_snapshot_url(
            "https://core.internal.intelpark.ru/snap/101.jpg", ""
        )
        self.assertEqual(
            snap_no_token, "https://core.internal.intelpark.ru/snap/101.jpg"
        )

    def test_flags_and_url_helpers(self) -> None:
        self.assertTrue(api.is_flag_enabled("1"))
        self.assertTrue(api.is_flag_enabled("true"))
        self.assertFalse(api.is_flag_enabled("0"))
        self.assertFalse(api.is_flag_enabled(""))
        self.assertTrue(api.is_http_url("https://video0.intelpark.ru/cam1"))
        self.assertFalse(api.is_http_url("1"))
        self.assertFalse(api.is_http_url(""))

    def test_parse_gates_payload(self) -> None:
        payload = [
            {
                "oid": "10",
                "name": "Двор",
                "gates": [
                    {"gid": "101", "name": "Въезд 1", "phone": "+74950000001"},
                    {"gid": "102", "name": "Въезд 2", "liveCam": "cam2"},
                    {"gid": "103", "name": "Выезд"},
                ],
            }
        ]
        gates = api.parse_gates_payload(payload)
        self.assertEqual(len(gates), 3)
        self.assertEqual([g.gid for g in gates], ["101", "102", "103"])
        self.assertEqual(gates[0].object_name, "Двор")
        self.assertEqual(gates[1].live_cam, "cam2")

    def test_parse_cameras_payload_filters_booleans(self) -> None:
        payload = {
            "auth": "ok",
            "list": [
                False,
                {
                    "camId": "cam1",
                    "camName": "Шлагбаум 1",
                    "objectName": "Двор",
                    "snapshot": "https://video0.intelpark.ru/cam1/preview.jpg",
                    "stream": "https://video0.intelpark.ru/cam1",
                    "streamToken": "secret_tok",
                    "streamTokenValidTill": 1760000900,
                },
            ],
        }
        cams = api.parse_cameras_payload(payload)
        self.assertEqual(len(cams), 1)
        self.assertEqual(cams[0].cam_id, "cam1")
        self.assertEqual(cams[0].stream_token, "secret_tok")

    def test_parse_auth_denied_raises(self) -> None:
        with self.assertRaises(api.IntelparkAuthError):
            api.parse_cameras_payload({"auth": "false", "message": "Denied"})


if __name__ == "__main__":
    unittest.main()
