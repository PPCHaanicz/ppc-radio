"""Async Unix-socket JSON IPC client managing a headless mpv audio subprocess."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from pathlib import Path
from typing import Any

from ppc_radio.audio.base import AudioBackendError, EofCallback, ErrorCallback
from ppc_radio.config import AudioConfig

logger = logging.getLogger(__name__)


class MpvAudioBackend:
    """Controls a headless `mpv` process over its local Unix JSON IPC socket."""

    def __init__(self, config: AudioConfig) -> None:
        self._config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next_request_id: int = 1
        self._write_lock = asyncio.Lock()

        self._on_eof: EofCallback | None = None
        self._on_error: ErrorCallback | None = None

    def set_event_handlers(
        self,
        on_eof: EofCallback,
        on_error: ErrorCallback | None = None,
    ) -> None:
        self._on_eof = on_eof
        self._on_error = on_error

    async def start(self) -> None:
        if self._proc is not None:
            return

        binary = shutil.which(self._config.mpv_binary)
        if binary is None:
            raise AudioBackendError(
                f"mpv binary '{self._config.mpv_binary}' not found on PATH. "
                "Install mpv (e.g. `sudo apt install mpv`) or run with `--mock-audio` for dev testing."
            )

        sock_path = self._config.ipc_socket
        sock_path.parent.mkdir(parents=True, exist_ok=True)
        if sock_path.exists():
            sock_path.unlink()

        cmd = self._build_command(binary, sock_path)

        logger.info("Starting mpv audio daemon: %s", " ".join(cmd))
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )

        await self._connect_socket_with_retry(sock_path, timeout_sec=5.0)
        self._reader_task = asyncio.create_task(self._ipc_read_loop(), name="mpv-ipc-reader")
        self._stderr_task = asyncio.create_task(self._stderr_drain_loop(), name="mpv-stderr")

    def _build_command(self, binary: str, sock_path: Path) -> list[str]:
        cmd = [
            binary,
            "--no-video",
            "--idle=yes",
            "--no-terminal",
            "--audio-display=no",
            "--gapless-audio=yes",
            f"--input-ipc-server={sock_path}",
            f"--volume-max={self._config.volume_max}",
        ]
        # In mpv, auto-detecting audio output requires omitting --ao (there is no 'auto' driver).
        ao = self._config.ao.strip()
        if ao and ao.lower() != "auto":
            cmd.append(f"--ao={ao}")
        if self._config.audio_device:
            cmd.append(f"--audio-device={self._config.audio_device}")
        if self._config.extra_args:
            cmd.extend(self._config.extra_args)
        return cmd

    async def _connect_socket_with_retry(self, sock_path: Path, timeout_sec: float) -> None:
        deadline = asyncio.get_running_loop().time() + timeout_sec
        last_err: Exception | None = None
        while asyncio.get_running_loop().time() < deadline:
            if self._proc is not None and self._proc.returncode is not None:
                stderr_out = ""
                if self._proc.stderr is not None:
                    stderr_bytes = await self._proc.stderr.read()
                    stderr_out = stderr_bytes.decode("utf-8", errors="replace").strip()
                raise AudioBackendError(
                    f"mpv exited prematurely (code {self._proc.returncode}): {stderr_out}"
                )
            if sock_path.exists():
                try:
                    self._reader, self._writer = await asyncio.open_unix_connection(str(sock_path))
                    logger.info("Connected to mpv IPC socket at %s", sock_path)
                    return
                except OSError as exc:
                    last_err = exc
            await asyncio.sleep(0.05)

        await self.stop()
        raise AudioBackendError(
            f"Timed out waiting for mpv IPC socket at {sock_path}: {last_err}"
        )

    async def stop(self) -> None:
        if self._writer is not None:
            try:
                await self._send_command(["quit"], timeout=1.0)
            except Exception:
                pass

        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
            self._reader_task = None

        if self._stderr_task is not None:
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except asyncio.CancelledError:
                pass
            self._stderr_task = None

        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass
            self._writer = None
        self._reader = None

        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(AudioBackendError("mpv backend stopped"))
        self._pending.clear()

        if self._proc is not None:
            if self._proc.returncode is None:
                self._proc.terminate()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                except TimeoutError:
                    self._proc.kill()
                    await self._proc.wait()
            self._proc = None

        try:
            self._config.ipc_socket.unlink()
        except FileNotFoundError:
            pass

    async def load_file(
        self,
        path: Path,
        *,
        start_sec: float = 0.0,
        paused: bool = False,
        duration_sec: float | None = None,
    ) -> None:
        del duration_sec  # mpv determines duration from the audio file directly
        # Set pause & start properties before loadfile so this works identically across
        # mpv 0.35–0.40+ without hitting mpv 0.38's positional loadfile arg change.
        await self._send_command(["set_property", "pause", bool(paused)])
        if start_sec > 0.0:
            await self._send_command(["set_property", "start", f"+{start_sec:.3f}"])
        else:
            await self._send_command(["set_property", "start", "none"])
        try:
            await self._send_command(["loadfile", str(path), "replace"])
        finally:
            if start_sec > 0.0:
                try:
                    await self._send_command(["set_property", "start", "none"])
                except Exception:
                    pass

    async def set_paused(self, paused: bool) -> None:
        await self._send_command(["set_property", "pause", bool(paused)])

    async def stop_playback(self) -> None:
        await self._send_command(["stop"])

    async def seek(self, position_sec: float) -> None:
        await self._send_command(["seek", max(0.0, float(position_sec)), "absolute"])

    async def set_volume(self, volume: int) -> None:
        clamped = max(0, min(self._config.volume_max, int(volume)))
        await self._send_command(["set_property", "volume", clamped])

    async def set_muted(self, muted: bool) -> None:
        await self._send_command(["set_property", "mute", bool(muted)])

    async def get_time_pos(self) -> float:
        try:
            value = await self._send_command(["get_property", "time-pos"])
            return max(0.0, float(value)) if value is not None else 0.0
        except AudioBackendError:
            return 0.0

    # ------------------------------------------------------------------
    # Low-level JSON IPC
    # ------------------------------------------------------------------

    async def _send_command(self, command: list[Any], timeout: float = 3.0) -> Any:
        if self._writer is None:
            raise AudioBackendError("Not connected to mpv IPC socket.")

        req_id = self._next_request_id
        self._next_request_id += 1
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = future

        payload = (json.dumps({"command": command, "request_id": req_id}) + "\n").encode("utf-8")
        try:
            async with self._write_lock:
                self._writer.write(payload)
                await self._writer.drain()
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError as exc:
            raise AudioBackendError(f"mpv IPC command timed out: {command[0]}") from exc
        finally:
            self._pending.pop(req_id, None)

    async def _ipc_read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                line = await self._reader.readline()
                if not line:
                    logger.warning("mpv IPC connection closed unexpectedly.")
                    break
                try:
                    msg = json.loads(line.decode("utf-8"))
                except json.JSONDecodeError:
                    logger.debug("Ignoring malformed JSON from mpv IPC: %r", line)
                    continue
                self._dispatch_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error in mpv IPC reader loop.")

    def _dispatch_message(self, msg: dict[str, Any]) -> None:
        if "request_id" in msg:
            req_id = msg["request_id"]
            fut = self._pending.get(req_id)
            if fut is not None and not fut.done():
                err = msg.get("error", "unknown")
                if err == "success":
                    fut.set_result(msg.get("data"))
                else:
                    fut.set_exception(AudioBackendError(f"mpv error: {err}"))
            return

        event = msg.get("event")
        if event == "end-file":
            reason = msg.get("reason")
            if reason == "eof" and self._on_eof is not None:
                asyncio.create_task(self._safe_invoke_eof())
            elif reason == "error" and self._on_error is not None:
                err_detail = str(msg.get("file_error", "playback error"))
                asyncio.create_task(self._safe_invoke_error(err_detail))

    async def _stderr_drain_loop(self) -> None:
        if self._proc is None or self._proc.stderr is None:
            return
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    logger.warning("mpv: %s", text)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Error reading mpv stderr.", exc_info=True)

    async def _safe_invoke_eof(self) -> None:
        assert self._on_eof is not None
        try:
            await self._on_eof()
        except Exception:
            logger.exception("Unhandled error in on_eof handler.")

    async def _safe_invoke_error(self, detail: str) -> None:
        assert self._on_error is not None
        try:
            await self._on_error(detail)
        except Exception:
            logger.exception("Unhandled error in on_error handler.")
