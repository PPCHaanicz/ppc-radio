"""Unit tests for MpvAudioBackend JSON IPC protocol and config loading."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from ppc_radio.audio.mpv_ipc import MpvAudioBackend
from ppc_radio.config import AudioConfig, load_config


def test_load_dev_and_prod_configs() -> None:
    dev = load_config("config/dev.toml")
    assert dev.audio.ao == "auto"
    assert dev.hardware.power_controller == "noop"

    prod = load_config("config/prod.toml")
    assert prod.audio.ao == "alsa"
    assert prod.hardware.power_controller == "pi_amp"


def test_mpv_command_omits_ao_for_auto(tmp_path: Path) -> None:
    sock = tmp_path / "mpv.sock"
    auto_backend = MpvAudioBackend(AudioConfig(ao="auto", ipc_socket=sock))
    auto_cmd = auto_backend._build_command("/usr/bin/mpv", sock)
    assert not any(arg.startswith("--ao=") for arg in auto_cmd)

    alsa_backend = MpvAudioBackend(
        AudioConfig(
            ao="alsa",
            audio_device="alsa/default",
            ipc_socket=sock,
            extra_args=("--audio-buffer=1", "--pulse-latency-hacks=no"),
        )
    )
    alsa_cmd = alsa_backend._build_command("/usr/bin/mpv", sock)
    assert "--ao=alsa" in alsa_cmd
    assert "--audio-device=alsa/default" in alsa_cmd
    assert "--audio-buffer=1" in alsa_cmd
    assert "--pulse-latency-hacks=no" in alsa_cmd


def test_mpv_ipc_commands_and_eof_filtering(tmp_path: Path) -> None:
    async def run() -> None:
        sock_path = tmp_path / "mpv.sock"
        received_cmds: list[list[object]] = []
        eof_events: list[str] = []
        server_writer_holder: list[asyncio.StreamWriter] = []

        async def handle_client(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            server_writer_holder.append(writer)
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        break
                    req = json.loads(line.decode("utf-8"))
                    cmd = req["command"]
                    received_cmds.append(cmd)
                    resp: dict[str, object] = {
                        "request_id": req["request_id"],
                        "error": "success",
                    }
                    if cmd == ["get_property", "time-pos"]:
                        resp["data"] = 19.25
                    writer.write((json.dumps(resp) + "\n").encode("utf-8"))
                    await writer.drain()
            finally:
                writer.close()

        server = await asyncio.start_unix_server(handle_client, path=str(sock_path))
        cfg = AudioConfig(backend="mpv", ipc_socket=sock_path, volume_max=100)
        backend = MpvAudioBackend(cfg)

        async def on_eof() -> None:
            eof_events.append("eof")

        backend.set_event_handlers(on_eof=on_eof)

        try:
            backend._reader, backend._writer = await asyncio.open_unix_connection(str(sock_path))
            backend._reader_task = asyncio.create_task(backend._ipc_read_loop())

            await backend.load_file(Path("/tmp/test.wav"), start_sec=12.5, paused=True)
            await backend.set_volume(85)
            await backend.seek(20.0)
            pos = await backend.get_time_pos()
            assert pos == 19.25

            # Verify pause & start properties set before loadfile and start reset afterward
            assert received_cmds[0] == ["set_property", "pause", True]
            assert received_cmds[1] == ["set_property", "start", "+12.500"]
            assert received_cmds[2] == ["loadfile", "/tmp/test.wav", "replace"]
            assert received_cmds[3] == ["set_property", "start", "none"]
            assert ["set_property", "volume", 85] in received_cmds
            assert ["seek", 20.0, "absolute"] in received_cmds

            # Emit end-file with reason="stop" (must be ignored) and reason="eof" (must fire)
            sw = server_writer_holder[0]
            sw.write((json.dumps({"event": "end-file", "reason": "stop"}) + "\n").encode())
            sw.write((json.dumps({"event": "end-file", "reason": "eof"}) + "\n").encode())
            await sw.drain()
            await asyncio.sleep(0.05)

            assert eof_events == ["eof"]
        finally:
            await backend.stop()
            server.close()
            await server.wait_closed()

    asyncio.run(run())
