"""Unit tests for the on-demand ffmpeg MPEG-TS stream helper."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

# Stub aiohttp.web if aiohttp is not installed on host Python
if "aiohttp" not in sys.modules:
    try:
        import aiohttp  # noqa: F401
    except ModuleNotFoundError:
        aiohttp_stub = types.ModuleType("aiohttp")
        aiohttp_web_stub = types.ModuleType("aiohttp.web")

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
        aiohttp_stub.web = aiohttp_web_stub
        sys.modules["aiohttp"] = aiohttp_stub
        sys.modules["aiohttp.web"] = aiohttp_web_stub
elif not hasattr(sys.modules["aiohttp"], "web"):
    aiohttp_web_stub = types.ModuleType("aiohttp.web")
    sys.modules["aiohttp"].web = aiohttp_web_stub
    sys.modules["aiohttp.web"] = aiohttp_web_stub

PKG_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "intelpark_dvoretsky"

if "intelpark_dvoretsky" not in sys.modules:
    pkg = types.ModuleType("intelpark_dvoretsky")
    pkg.__path__ = [str(PKG_DIR)]
    sys.modules["intelpark_dvoretsky"] = pkg

for mod_name in ("const", "stream_server"):
    full_name = f"intelpark_dvoretsky.{mod_name}"
    if full_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(full_name, PKG_DIR / f"{mod_name}.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = mod
        spec.loader.exec_module(mod)

stream_server = sys.modules["intelpark_dvoretsky.stream_server"]


class TestStreamServer(unittest.TestCase):
    def test_format_mpjpeg_part(self) -> None:
        raw = b"\xff\xd8\xff\xd9"
        part = stream_server.format_mpjpeg_part(raw)
        self.assertIn(b"--frame\r\n", part)
        self.assertIn(b"Content-Type: image/jpeg\r\n", part)
        self.assertIn(b"Content-Length: 4\r\n\r\n", part)
        self.assertTrue(part.endswith(raw + b"\r\n"))

    def test_build_ffmpeg_command_end_to_end(self) -> None:
        ffmpeg_bin = shutil.which("ffmpeg")
        ffprobe_bin = shutil.which("ffprobe")
        if not ffmpeg_bin or not ffprobe_bin:
            self.skipTest("ffmpeg/ffprobe not available")

        with tempfile.TemporaryDirectory() as td:
            jpg = Path(td) / "frame.jpg"
            ts = Path(td) / "out.ts"
            subprocess.run(
                [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=321x241:rate=1",
                    "-frames:v",
                    "1",
                    "-y",
                    str(jpg),
                ],
                check=True,
            )
            part = stream_server.format_mpjpeg_part(jpg.read_bytes())
            cmd = stream_server.build_ffmpeg_command(ffmpeg_bin, fps=2)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            out, err = proc.communicate(part * 4, timeout=10)
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))
            self.assertGreater(len(out), 1000)
            ts.write_bytes(out)

            probe = subprocess.run(
                [
                    ffprobe_bin,
                    "-hide_banner",
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=codec_name,profile,pix_fmt,width,height",
                    "-of",
                    "default=noprint_wrappers=1",
                    str(ts),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("codec_name=h264", probe.stdout)
            self.assertIn("profile=Constrained Baseline", probe.stdout)
            self.assertIn("pix_fmt=yuv420p", probe.stdout)
            self.assertIn("width=320", probe.stdout)
            self.assertIn("height=240", probe.stdout)


if __name__ == "__main__":
    unittest.main()
