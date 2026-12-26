"""On-demand local HTTP MPEG-TS (H.264) stream server backed by ffmpeg."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import hmac
import logging
import secrets
import shutil

from aiohttp import web

from .const import SYNTHETIC_STREAM_FPS

_LOGGER = logging.getLogger(__name__)

_MPJPEG_BOUNDARY = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
_READ_CHUNK_SIZE = 16384


def format_mpjpeg_part(jpeg_bytes: bytes) -> bytes:
    """Wrap a JPEG frame as a single multipart/x-mixed-replace chunk for ffmpeg."""
    return (
        _MPJPEG_BOUNDARY
        + str(len(jpeg_bytes)).encode("ascii")
        + b"\r\n\r\n"
        + jpeg_bytes
        + b"\r\n"
    )


def build_ffmpeg_command(
    ffmpeg_bin: str,
    fps: int = SYNTHETIC_STREAM_FPS,
) -> list[str]:
    """Build ffmpeg command converting mpjpeg stdin into Chromecast-safe H.264 MPEG-TS."""
    return [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-fflags",
        "+nobuffer",
        "-flags",
        "low_delay",
        "-probesize",
        "32768",
        "-analyzeduration",
        "500000",
        "-use_wallclock_as_timestamps",
        "1",
        "-f",
        "mpjpeg",
        "-i",
        "pipe:0",
        "-vf",
        "scale=trunc(iw/2)*2:trunc(ih/2)*2:in_range=full:out_range=tv,format=yuv420p",
        "-c:v",
        "libx264",
        "-profile:v",
        "baseline",
        "-level",
        "3.1",
        "-preset",
        "ultrafast",
        "-tune",
        "zerolatency",
        "-pix_fmt",
        "yuv420p",
        "-g",
        str(fps),
        "-keyint_min",
        str(fps),
        "-sc_threshold",
        "0",
        "-r",
        str(fps),
        "-f",
        "mpegts",
        "-mpegts_flags",
        "+resend_headers",
        "pipe:1",
    ]


class IntelparkStreamServer:
    """Loopback HTTP server that transcodes cached JPEG snapshots to H.264 on demand."""

    def __init__(self, fps: int = SYNTHETIC_STREAM_FPS) -> None:
        self._fps = max(1, int(fps))
        self._ffmpeg_bin: str | None = shutil.which("ffmpeg")
        self._secret: str = secrets.token_urlsafe(16)
        self._cameras: dict[str, Callable[[], Awaitable[bytes | None]]] = {}
        self._runner: web.AppRunner | None = None
        self._port: int | None = None
        self._active_procs: set[asyncio.subprocess.Process] = set()

    @property
    def available(self) -> bool:
        """Return True if ffmpeg is present and the local server is running."""
        return bool(self._ffmpeg_bin and self._port)

    def register_camera(
        self, cam_id: str, image_provider: Callable[[], Awaitable[bytes | None]]
    ) -> None:
        """Register a camera snapshot coroutine for on-demand streaming."""
        self._cameras[cam_id] = image_provider

    def unregister_camera(self, cam_id: str) -> None:
        """Remove a camera from the stream registry."""
        self._cameras.pop(cam_id, None)

    def get_stream_url(self, cam_id: str) -> str | None:
        """Return local loopback MPEG-TS URL for Home Assistant stream/go2rtc."""
        if not self.available or cam_id not in self._cameras:
            return None
        return f"http://127.0.0.1:{self._port}/{self._secret}/{cam_id}.ts"

    async def async_start(self) -> bool:
        """Start the loopback HTTP server on an ephemeral port."""
        if not self._ffmpeg_bin:
            _LOGGER.warning(
                "ffmpeg not found in PATH; synthetic H.264 stream is disabled"
            )
            return False
        if self._runner is not None:
            return True

        app = web.Application()
        app.router.add_get("/{secret}/{cam_id}.ts", self._handle_stream)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()

        sockets = site._server.sockets if site._server else None  # noqa: SLF001
        if not sockets:
            await runner.cleanup()
            return False

        self._port = int(sockets[0].getsockname()[1])
        self._runner = runner
        _LOGGER.debug(
            "Started Intelpark synthetic H.264 stream server on 127.0.0.1:%s",
            self._port,
        )
        return True

    async def async_stop(self) -> None:
        """Terminate any active ffmpeg processes and stop the HTTP server."""
        procs = list(self._active_procs)
        self._active_procs.clear()
        for proc in procs:
            await self._terminate_proc(proc)

        self._cameras.clear()
        self._port = None
        if self._runner is not None:
            runner = self._runner
            self._runner = None
            await runner.cleanup()

    @staticmethod
    async def _terminate_proc(proc: asyncio.subprocess.Process) -> None:
        """Gracefully terminate and reap an ffmpeg subprocess."""
        if proc.stdin and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except Exception:  # noqa: BLE001
                pass
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    return
                await proc.wait()

    async def _handle_stream(self, request: web.Request) -> web.StreamResponse:
        """Handle a single on-demand H.264 MPEG-TS client connection."""
        secret = request.match_info.get("secret", "")
        if not hmac.compare_digest(secret, self._secret):
            raise web.HTTPForbidden()

        cam_id = request.match_info.get("cam_id", "")
        image_provider = self._cameras.get(cam_id)
        if image_provider is None or not self._ffmpeg_bin:
            raise web.HTTPNotFound()

        first_frame = await image_provider()
        if not first_frame:
            raise web.HTTPServiceUnavailable(text="No snapshot available yet")

        cmd = build_ffmpeg_command(self._ffmpeg_bin, self._fps)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._active_procs.add(proc)

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "video/mp2t",
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)

        frame_period = 1.0 / self._fps

        async def _feed_stdin() -> None:
            assert proc.stdin is not None
            current_frame = first_frame
            try:
                # Write two frames right away so ffmpeg finishes probing immediately
                chunk = format_mpjpeg_part(current_frame)
                proc.stdin.write(chunk)
                proc.stdin.write(chunk)
                await proc.stdin.drain()

                while proc.returncode is None:
                    await asyncio.sleep(frame_period)
                    fresh = await image_provider()
                    if fresh:
                        current_frame = fresh
                    proc.stdin.write(format_mpjpeg_part(current_frame))
                    await proc.stdin.drain()
            except (
                asyncio.CancelledError,
                BrokenPipeError,
                ConnectionResetError,
            ):
                pass
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("ffmpeg stdin feeder stopped for %s: %s", cam_id, err)
            finally:
                if proc.stdin and not proc.stdin.is_closing():
                    try:
                        proc.stdin.close()
                    except Exception:  # noqa: BLE001
                        pass

        feeder_task = asyncio.create_task(_feed_stdin())
        assert proc.stdout is not None

        try:
            while request.transport is not None and not request.transport.is_closing():
                data = await proc.stdout.read(_READ_CHUNK_SIZE)
                if not data:
                    break
                await response.write(data)
        except (asyncio.CancelledError, ConnectionResetError):
            _LOGGER.debug("Synthetic H.264 stream client disconnected for %s", cam_id)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Synthetic H.264 stream ended for %s: %s", cam_id, err)
        finally:
            feeder_task.cancel()
            try:
                await feeder_task
            except asyncio.CancelledError:
                pass
            self._active_procs.discard(proc)
            await self._terminate_proc(proc)
            if proc.stderr:
                try:
                    stderr_bytes = await asyncio.wait_for(proc.stderr.read(), timeout=0.5)
                    if stderr_bytes:
                        _LOGGER.debug(
                            "ffmpeg stderr for %s: %s",
                            cam_id,
                            stderr_bytes.decode("utf-8", "replace").strip(),
                        )
                except Exception:  # noqa: BLE001
                    pass

        return response
