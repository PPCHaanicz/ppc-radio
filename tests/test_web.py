"""End-to-end API tests for the Starlette transport layer."""

from __future__ import annotations

from starlette.testclient import TestClient

from conftest import make_wav_bytes
from ppc_radio.config import AppConfig
from ppc_radio.main import build_app


def test_web_upload_playback_priority_and_playlists(app_config: AppConfig) -> None:
    app = build_app(app_config, mock_auto_eof=False)
    with TestClient(app) as client:
        # Index & health
        assert client.get("/").status_code == 200
        health = client.get("/api/health").json()
        assert health["status"] == "ok"
        assert health["audio_backend"] == "mock"

        # Upload two tracks via raw streaming body
        r1 = client.post(
            "/api/tracks/upload",
            content=make_wav_bytes(30.0),
            headers={"X-Filename": "track_one.wav", "X-Title": "Track One"},
        )
        assert r1.status_code == 201
        t1 = r1.json()
        assert t1["title"] == "Track One"

        r2 = client.post(
            "/api/tracks/upload",
            content=make_wav_bytes(5.0),
            headers={"X-Filename": "chime.wav"},
        )
        assert r2.status_code == 201
        t2 = r2.json()

        r3 = client.post(
            "/api/tracks/upload",
            content=make_wav_bytes(25.0),
            headers={"X-Filename": "track_two.wav", "X-Title": "Track Two"},
        )
        assert r3.status_code == 201
        t3 = r3.json()

        # Invalid upload returns 400
        bad = client.post(
            "/api/tracks/upload",
            content=b"not audio data",
            headers={"X-Filename": "bad.mp3"},
        )
        assert bad.status_code == 400

        # Create playlist, add two tracks, play playlist
        pl = client.post("/api/playlists", json={"name": "Daily"}).json()
        client.post(f"/api/playlists/{pl['id']}/tracks", json={"track_id": t1["id"]})
        client.post(f"/api/playlists/{pl['id']}/tracks", json={"track_id": t3["id"]})
        snap = client.post(f"/api/playlists/{pl['id']}/play", json={"replace": True}).json()
        assert snap["status"] == "playing"
        assert snap["track_id"] == t1["id"]

        # Seek & Volume
        snap = client.post("/api/playback/seek", json={"position_sec": 12.5}).json()
        assert snap["position_sec"] >= 12.4
        snap = client.post("/api/playback/volume", json={"volume": 50, "muted": False}).json()
        assert snap["volume"] == 50

        # Priority interrupt drops t1 and advances straight to t3 on skip
        snap = client.post("/api/queue/priority", json={"track_id": t2["id"]}).json()
        assert snap["active_tier"] == "priority"
        assert snap["track_id"] == t2["id"]

        snap = client.post("/api/playback/skip").json()
        assert snap["active_tier"] == "normal"
        assert snap["track_id"] == t3["id"]

        # Deleting active track stops playback cleanly
        del_resp = client.delete(f"/api/tracks/{t3['id']}")
        assert del_resp.status_code == 200
        state = client.get("/api/state").json()
        assert state["status"] == "stopped"
        assert state["track_id"] is None


def test_web_radio_channels_clear_and_folder_bulk_add(app_config: AppConfig) -> None:
    app = build_app(app_config, mock_auto_eof=False)
    with TestClient(app) as client:
        channels = client.get("/api/channels").json()["channels"]
        assert [c["channel_slot"] for c in channels] == [1, 2, 3]
        ch1_id = channels[0]["id"]

        # Cannot delete a permanent channel (403)
        del_ch = client.delete(f"/api/playlists/{ch1_id}")
        assert del_ch.status_code == 403

        # Rename channel
        ren = client.patch(f"/api/playlists/{ch1_id}", json={"name": "Jazz FM"})
        assert ren.status_code == 200
        assert ren.json()["name"] == "Jazz FM"

        # Upload tracks into subfolder and add whole subfolder to Channel 1
        client.post(
            "/api/tracks/upload",
            content=make_wav_bytes(10.0),
            headers={"X-Filename": "j1.wav", "X-Folder": "jazz"},
        )
        client.post(
            "/api/tracks/upload",
            content=make_wav_bytes(10.0),
            headers={"X-Filename": "j2.wav", "X-Folder": "jazz/smooth"},
        )

        bulk = client.post(
            f"/api/playlists/{ch1_id}/folders",
            json={"folder": "jazz", "recursive": True},
        )
        assert bulk.status_code == 200
        assert bulk.json()["added_count"] == 2

        # Select channel 1 -> plays shuffled
        snap = client.post("/api/channels/1/select").json()
        assert snap["active_channel"] == 1
        assert snap["status"] == "playing"
        assert len(snap["normal_queue"]) == 1

        # Clear channel tracks without deleting channel
        cleared = client.delete(f"/api/playlists/{ch1_id}/tracks")
        assert cleared.status_code == 200
        assert cleared.json()["track_count"] == 0
        assert client.get(f"/api/playlists/{ch1_id}").status_code == 200


def test_web_subfolders_manual_rescan_and_shuffle_api(app_config: AppConfig) -> None:
    app = build_app(app_config, mock_auto_eof=False)
    with TestClient(app) as client:
        # Create subfolder and upload into it
        cf = client.post("/api/folders", json={"path": "ambient/nature"})
        assert cf.status_code == 201
        assert cf.json()["path"] == "ambient/nature"

        up = client.post(
            "/api/tracks/upload",
            content=make_wav_bytes(10.0),
            headers={"X-Filename": "rain.wav", "X-Folder": "ambient/nature"},
        )
        assert up.status_code == 201
        t_up = up.json()
        assert t_up["folder"] == "ambient/nature"

        # Manually drop an audio file into a new subfolder on disk and trigger live rescan
        manual_dir = app_config.storage.audio_dir / "manual_album"
        manual_dir.mkdir(parents=True)
        (manual_dir / "dropped.wav").write_bytes(make_wav_bytes(8.0))

        scan = client.post("/api/library/scan")
        assert scan.status_code == 200
        assert scan.json()["imported_tracks"] == 1

        # Filter tracks by folder
        manual_tracks = client.get("/api/tracks?folder=manual_album").json()["tracks"]
        assert len(manual_tracks) == 1
        t_manual = manual_tracks[0]
        assert t_manual["folder"] == "manual_album"

        # Move manual track to ambient/nature
        moved = client.patch(
            f"/api/tracks/{t_manual['id']}", json={"folder": "ambient/nature"}
        )
        assert moved.status_code == 200
        assert moved.json()["folder"] == "ambient/nature"

        # Playlist shuffle & queue shuffle endpoints
        pl = client.post("/api/playlists", json={"name": "Nature"}).json()
        client.post(f"/api/playlists/{pl['id']}/tracks", json={"track_id": t_up["id"]})
        client.post(f"/api/playlists/{pl['id']}/tracks", json={"track_id": t_manual["id"]})

        snap = client.post(
            f"/api/playlists/{pl['id']}/play", json={"replace": True, "shuffle": True}
        ).json()
        assert snap["status"] == "playing"
        assert snap["track_id"] in {t_up["id"], t_manual["id"]}

        shuf_q = client.post("/api/queue/shuffle")
        assert shuf_q.status_code == 200


def test_sse_emits_initial_state_and_live_updates(app_config: AppConfig) -> None:
    import asyncio

    async def run() -> None:
        app = build_app(app_config, mock_auto_eof=False)
        ctx = app.state.ctx
        ctx.media_store.initialize()
        await ctx.power.start()
        await ctx.audio.start()
        await ctx.controller.start()

        received_chunks: list[bytes] = []
        headers_out: dict[bytes, bytes] = {}
        disconnect_event = asyncio.Event()

        async def receive() -> dict[str, object]:
            await disconnect_event.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, object]) -> None:
            if message["type"] == "http.response.start":
                for k, v in message.get("headers", []):  # type: ignore[union-attr]
                    headers_out[k] = v
            elif message["type"] == "http.response.body":
                body = message.get("body", b"")
                if body:
                    received_chunks.append(body)  # type: ignore[arg-type]
                    if len(received_chunks) >= 2:
                        disconnect_event.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/events",
            "raw_path": b"/api/events",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8000),
        }

        sse_task = asyncio.create_task(app(scope, receive, send))
        try:
            # Wait for initial snapshot, then change volume to trigger a live SSE push
            while not received_chunks:
                await asyncio.sleep(0.01)
            assert ctx.event_bus.subscriber_count == 1
            await ctx.controller.set_volume(42)
            await asyncio.wait_for(sse_task, timeout=2.0)

            assert b"text/event-stream" in headers_out.get(b"content-type", b"")
            first_msg = received_chunks[0].decode("utf-8")
            second_msg = received_chunks[1].decode("utf-8")
            assert "event: state" in first_msg
            assert '"status":"stopped"' in first_msg
            assert '"volume":42' in second_msg
            assert ctx.event_bus.subscriber_count == 0
        finally:
            if not sse_task.done():
                sse_task.cancel()
            await ctx.controller.stop()
            await ctx.audio.stop()
            await ctx.power.stop()
            ctx.event_bus.close()
            ctx.media_store.close()

    asyncio.run(run())
