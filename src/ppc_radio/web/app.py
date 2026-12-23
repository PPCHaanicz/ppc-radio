"""Starlette ASGI web application: REST API, streaming uploads, SSE sync, and static UI."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from ppc_radio.audio.base import AudioBackend
from ppc_radio.config import AppConfig
from ppc_radio.domain.controller import PlaybackController
from ppc_radio.domain.events import EventBus
from ppc_radio.hardware.base import PowerController
from ppc_radio.storage.db import (
    DuplicatePlaylistError,
    NotFoundError,
    PermanentPlaylistError,
)
from ppc_radio.storage.files import (
    STREAM_CHUNK_SIZE,
    InvalidAudioError,
    MediaStore,
    UploadTooLargeError,
)

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"


@dataclass(slots=True)
class AppContext:
    config: AppConfig
    media_store: MediaStore
    event_bus: EventBus
    audio: AudioBackend
    power: PowerController
    controller: PlaybackController


def _ctx(request: Request) -> AppContext:
    return request.app.state.ctx


async def _read_json(request: Request) -> dict[str, Any]:
    try:
        body = await request.body()
        if not body:
            return {}
        parsed = json.loads(body)
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object.")
        return parsed
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"Invalid JSON payload: {exc}") from exc


def _error_response(message: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status_code)


async def _chunked_request_stream(request: Request) -> AsyncIterator[bytes]:
    """Yield incoming request body in <=64 KB slices without buffering the full upload."""
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(chunk) <= STREAM_CHUNK_SIZE:
            yield chunk
        else:
            for offset in range(0, len(chunk), STREAM_CHUNK_SIZE):
                yield chunk[offset : offset + STREAM_CHUNK_SIZE]


class RevalidatingStaticFiles(StaticFiles):
    """StaticFiles that asks browsers to revalidate via ETag/Last-Modified on reload."""

    async def get_response(self, path: str, scope: Any) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


# ----------------------------------------------------------------------
# Route Handlers
# ----------------------------------------------------------------------


async def index(request: Request) -> Response:
    del request
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


async def health(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    return JSONResponse(
        {
            "status": "ok",
            "audio_backend": ctx.config.audio.backend,
            "sse_clients": ctx.event_bus.subscriber_count,
        }
    )


async def get_state(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    snap = await ctx.controller.get_snapshot(refresh_position=True)
    return JSONResponse(snap.to_dict())


async def sse_events(request: Request) -> StreamingResponse:
    ctx = _ctx(request)

    async def stream() -> AsyncIterator[bytes]:
        async with ctx.event_bus.subscribe() as queue:
            initial = await ctx.controller.get_snapshot(refresh_position=True)
            yield _format_sse("state", initial.to_dict())

            try:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=25.0)
                        if event is None:
                            break
                        yield _format_sse(event.event_type, event.payload)
                    except TimeoutError:
                        yield b": keepalive\n\n"
            except asyncio.CancelledError:
                pass

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _format_sse(event_type: str, payload: dict[str, Any]) -> bytes:
    data = json.dumps(payload, separators=(",", ":"))
    return f"event: {event_type}\ndata: {data}\n\n".encode("utf-8")


# --- Playback Controls ---


async def playback_play(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    try:
        data = await _read_json(request)
        track_id = data.get("track_id")
        if track_id:
            snap = await ctx.controller.play_track(str(track_id))
        else:
            snap = await ctx.controller.resume()
        return JSONResponse(snap.to_dict())
    except NotFoundError as exc:
        return _error_response(str(exc), 404)
    except ValueError as exc:
        return _error_response(str(exc), 400)


async def playback_pause(request: Request) -> JSONResponse:
    snap = await _ctx(request).controller.pause()
    return JSONResponse(snap.to_dict())


async def playback_toggle(request: Request) -> JSONResponse:
    snap = await _ctx(request).controller.toggle_pause()
    return JSONResponse(snap.to_dict())


async def playback_stop(request: Request) -> JSONResponse:
    snap = await _ctx(request).controller.stop_playback()
    return JSONResponse(snap.to_dict())


async def playback_skip(request: Request) -> JSONResponse:
    snap = await _ctx(request).controller.skip()
    return JSONResponse(snap.to_dict())


async def playback_seek(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    try:
        data = await _read_json(request)
        if "position_sec" not in data:
            return _error_response("Missing required field: position_sec", 400)
        pos = float(data["position_sec"])
        snap = await ctx.controller.seek(pos)
        return JSONResponse(snap.to_dict())
    except (ValueError, TypeError) as exc:
        return _error_response(str(exc), 400)


async def playback_volume(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    try:
        data = await _read_json(request)
        if "volume" not in data and "muted" not in data:
            return _error_response("Provide 'volume' and/or 'muted'.", 400)
        snap = await ctx.controller.get_snapshot()
        if "volume" in data:
            snap = await ctx.controller.set_volume(int(data["volume"]))
        if "muted" in data:
            snap = await ctx.controller.set_muted(bool(data["muted"]))
        return JSONResponse(snap.to_dict())
    except (ValueError, TypeError) as exc:
        return _error_response(str(exc), 400)


# --- Queue & Priority Interrupts ---


async def queue_add(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    try:
        data = await _read_json(request)
        track_id = data.get("track_id")
        if not track_id:
            return _error_response("Missing required field: track_id", 400)
        snap = await ctx.controller.enqueue(str(track_id))
        return JSONResponse(snap.to_dict())
    except NotFoundError as exc:
        return _error_response(str(exc), 404)
    except ValueError as exc:
        return _error_response(str(exc), 400)


async def queue_add_priority(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    try:
        data = await _read_json(request)
        track_id = data.get("track_id")
        if not track_id:
            return _error_response("Missing required field: track_id", 400)
        snap = await ctx.controller.play_priority(str(track_id))
        return JSONResponse(snap.to_dict())
    except NotFoundError as exc:
        return _error_response(str(exc), 404)
    except ValueError as exc:
        return _error_response(str(exc), 400)


async def queue_remove_item(request: Request) -> JSONResponse:
    uid = request.path_params["uid"]
    snap = await _ctx(request).controller.remove_from_queue(uid)
    return JSONResponse(snap.to_dict())


async def queue_clear(request: Request) -> JSONResponse:
    tier = request.query_params.get("tier", "normal")
    if tier not in {"normal", "priority", "all"}:
        return _error_response("tier must be one of: normal, priority, all", 400)
    snap = await _ctx(request).controller.clear_queue(tier=tier)
    return JSONResponse(snap.to_dict())


async def queue_shuffle(request: Request) -> JSONResponse:
    snap = await _ctx(request).controller.shuffle_queue()
    return JSONResponse(snap.to_dict())


# --- Folders, Library Scan, Tracks & Streaming Uploads ---


async def list_folders(request: Request) -> JSONResponse:
    folders = await _ctx(request).media_store.list_folders()
    return JSONResponse({"folders": folders})


async def create_folder(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    try:
        data = await _read_json(request)
        folder = await ctx.media_store.create_folder(str(data.get("path", "")))
    except ValueError as exc:
        return _error_response(str(exc), 400)

    ctx.event_bus.publish("library", {"action": "folder_created", "folder": folder})
    return JSONResponse({"path": folder}, status_code=201)


async def scan_library(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    report = await ctx.media_store.scan_library()
    for removed_id in report.removed_track_ids:
        await ctx.controller.handle_track_deleted(removed_id)
    if report.imported_tracks or report.removed_stale_db_rows:
        ctx.event_bus.publish("library", {"action": "scanned", "report": report.to_dict()})
    if report.removed_stale_db_rows:
        ctx.event_bus.publish("playlists", {"action": "updated"})
    return JSONResponse(report.to_dict())


async def list_tracks(request: Request) -> JSONResponse:
    folder = request.query_params.get("folder")
    try:
        tracks = await _ctx(request).media_store.list_tracks(folder=folder)
    except ValueError as exc:
        return _error_response(str(exc), 400)
    return JSONResponse({"tracks": [t.to_dict() for t in tracks]})


async def upload_track(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    raw_name = (
        request.headers.get("x-filename")
        or request.query_params.get("filename")
        or "upload.bin"
    )
    original_filename = unquote(raw_name)
    raw_title = request.headers.get("x-title") or request.query_params.get("title")
    title_override = unquote(raw_title) if raw_title else None
    raw_folder = request.headers.get("x-folder") or request.query_params.get("folder") or ""
    folder = unquote(raw_folder)

    try:
        track = await ctx.media_store.ingest_stream(
            _chunked_request_stream(request),
            original_filename=original_filename,
            title_override=title_override,
            folder=folder,
        )
    except UploadTooLargeError as exc:
        return _error_response(str(exc), 413)
    except (InvalidAudioError, ValueError) as exc:
        return _error_response(str(exc), 400)

    ctx.event_bus.publish("library", {"action": "added", "track": track.to_dict()})
    return JSONResponse(track.to_dict(), status_code=201)


async def update_track(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    track_id = request.path_params["track_id"]
    try:
        data = await _read_json(request)
        if "folder" not in data and "title" not in data:
            return _error_response("Provide 'folder' and/or 'title'.", 400)
        folder = str(data["folder"]) if "folder" in data else None
        title = str(data["title"]) if "title" in data else None
        track = await ctx.media_store.update_track(track_id, folder=folder, title=title)
    except NotFoundError as exc:
        return _error_response(str(exc), 404)
    except ValueError as exc:
        return _error_response(str(exc), 400)

    await ctx.controller.handle_track_updated(track)
    ctx.event_bus.publish("library", {"action": "updated", "track": track.to_dict()})
    ctx.event_bus.publish("playlists", {"action": "updated"})
    return JSONResponse(track.to_dict())


async def delete_track(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    track_id = request.path_params["track_id"]
    deleted = await ctx.media_store.delete_track(track_id)
    if deleted is None:
        return _error_response(f"Track not found: {track_id}", 404)

    await ctx.controller.handle_track_deleted(track_id)
    ctx.event_bus.publish("library", {"action": "deleted", "track_id": track_id})
    ctx.event_bus.publish("playlists", {"action": "updated"})
    return JSONResponse({"deleted": deleted.to_dict()})


# --- Radio Channels & Playlists ---


async def list_channels(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    channels = await ctx.media_store.list_channels()
    snap = await ctx.controller.get_snapshot()
    return JSONResponse(
        {
            "active_channel": snap.active_channel,
            "channels": [c.to_dict() for c in channels],
        }
    )


async def select_channel(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    slot = int(request.path_params["slot"])
    try:
        snap = await ctx.controller.switch_channel(slot)
        return JSONResponse(snap.to_dict())
    except NotFoundError as exc:
        return _error_response(str(exc), 404)
    except ValueError as exc:
        return _error_response(str(exc), 400)


async def list_playlists(request: Request) -> JSONResponse:
    playlists = await _ctx(request).media_store.list_playlists()
    return JSONResponse({"playlists": [p.to_dict() for p in playlists]})


async def create_playlist(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    try:
        data = await _read_json(request)
        name = str(data.get("name", ""))
        playlist = await ctx.media_store.create_playlist(name)
    except DuplicatePlaylistError as exc:
        return _error_response(str(exc), 409)
    except ValueError as exc:
        return _error_response(str(exc), 400)

    ctx.event_bus.publish("playlists", {"action": "created", "playlist": playlist.to_dict()})
    return JSONResponse(playlist.to_dict(), status_code=201)


async def get_playlist(request: Request) -> JSONResponse:
    playlist_id = request.path_params["playlist_id"]
    playlist = await _ctx(request).media_store.get_playlist(playlist_id)
    if playlist is None:
        return _error_response(f"Playlist not found: {playlist_id}", 404)
    return JSONResponse(playlist.to_dict())


async def rename_playlist(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    playlist_id = request.path_params["playlist_id"]
    try:
        data = await _read_json(request)
        playlist = await ctx.media_store.rename_playlist(
            playlist_id, str(data.get("name", ""))
        )
    except NotFoundError as exc:
        return _error_response(str(exc), 404)
    except DuplicatePlaylistError as exc:
        return _error_response(str(exc), 409)
    except ValueError as exc:
        return _error_response(str(exc), 400)

    ctx.event_bus.publish("playlists", {"action": "updated", "playlist": playlist.to_dict()})
    return JSONResponse(playlist.to_dict())


async def delete_playlist(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    playlist_id = request.path_params["playlist_id"]
    try:
        deleted = await ctx.media_store.delete_playlist(playlist_id)
    except PermanentPlaylistError as exc:
        return _error_response(str(exc), 403)
    if not deleted:
        return _error_response(f"Playlist not found: {playlist_id}", 404)
    ctx.event_bus.publish("playlists", {"action": "deleted", "playlist_id": playlist_id})
    return JSONResponse({"deleted": playlist_id})


async def clear_playlist_tracks(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    playlist_id = request.path_params["playlist_id"]
    try:
        playlist = await ctx.media_store.clear_playlist_tracks(playlist_id)
    except NotFoundError as exc:
        return _error_response(str(exc), 404)
    ctx.event_bus.publish("playlists", {"action": "updated", "playlist": playlist.to_dict()})
    return JSONResponse(playlist.to_dict())


async def add_playlist_track(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    playlist_id = request.path_params["playlist_id"]
    try:
        data = await _read_json(request)
        track_id = data.get("track_id")
        if not track_id:
            return _error_response("Missing required field: track_id", 400)
        playlist = await ctx.media_store.add_track_to_playlist(playlist_id, str(track_id))
    except NotFoundError as exc:
        return _error_response(str(exc), 404)
    except ValueError as exc:
        return _error_response(str(exc), 400)

    ctx.event_bus.publish("playlists", {"action": "updated", "playlist": playlist.to_dict()})
    return JSONResponse(playlist.to_dict())


async def add_playlist_folder(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    playlist_id = request.path_params["playlist_id"]
    try:
        data = await _read_json(request)
        if "folder" not in data:
            return _error_response("Missing required field: folder", 400)
        folder = str(data["folder"])
        recursive = bool(data.get("recursive", True))
        playlist, added_count = await ctx.media_store.add_folder_to_playlist(
            playlist_id, folder, recursive=recursive
        )
    except NotFoundError as exc:
        return _error_response(str(exc), 404)
    except ValueError as exc:
        return _error_response(str(exc), 400)

    if added_count > 0:
        ctx.event_bus.publish("playlists", {"action": "updated", "playlist": playlist.to_dict()})
    return JSONResponse({"playlist": playlist.to_dict(), "added_count": added_count})


async def remove_playlist_track(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    playlist_id = request.path_params["playlist_id"]
    try:
        position = int(request.path_params["position"])
        playlist = await ctx.media_store.remove_track_from_playlist(playlist_id, position)
    except NotFoundError as exc:
        return _error_response(str(exc), 404)
    except ValueError as exc:
        return _error_response(str(exc), 400)

    ctx.event_bus.publish("playlists", {"action": "updated", "playlist": playlist.to_dict()})
    return JSONResponse(playlist.to_dict())


async def play_playlist(request: Request) -> JSONResponse:
    ctx = _ctx(request)
    playlist_id = request.path_params["playlist_id"]
    try:
        data = await _read_json(request)
        replace = bool(data.get("replace", True))
        shuffle = bool(data.get("shuffle", False))
        snap = await ctx.controller.enqueue_playlist(
            playlist_id, replace=replace, shuffle=shuffle
        )
        return JSONResponse(snap.to_dict())
    except NotFoundError as exc:
        return _error_response(str(exc), 404)
    except ValueError as exc:
        return _error_response(str(exc), 400)


# ----------------------------------------------------------------------
# ASGI Application Factory
# ----------------------------------------------------------------------


def create_app(ctx: AppContext) -> Starlette:
    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        app.state.ctx = ctx
        ctx.media_store.initialize()
        await ctx.power.start()
        await ctx.audio.start()
        await ctx.controller.start()
        try:
            yield
        finally:
            await ctx.controller.stop()
            await ctx.audio.stop()
            await ctx.power.stop()
            ctx.event_bus.close()
            ctx.media_store.close()

    routes = [
        Route("/", index, methods=["GET"]),
        Route("/api/health", health, methods=["GET"]),
        Route("/api/state", get_state, methods=["GET"]),
        Route("/api/events", sse_events, methods=["GET"]),
        # Playback
        Route("/api/playback/play", playback_play, methods=["POST"]),
        Route("/api/playback/pause", playback_pause, methods=["POST"]),
        Route("/api/playback/toggle", playback_toggle, methods=["POST"]),
        Route("/api/playback/stop", playback_stop, methods=["POST"]),
        Route("/api/playback/skip", playback_skip, methods=["POST"]),
        Route("/api/playback/seek", playback_seek, methods=["POST"]),
        Route("/api/playback/volume", playback_volume, methods=["POST"]),
        # Queue & Priority
        Route("/api/queue", queue_add, methods=["POST"]),
        Route("/api/queue", queue_clear, methods=["DELETE"]),
        Route("/api/queue/shuffle", queue_shuffle, methods=["POST"]),
        Route("/api/queue/priority", queue_add_priority, methods=["POST"]),
        Route("/api/queue/{uid}", queue_remove_item, methods=["DELETE"]),
        # Folders, Library Scan & Tracks
        Route("/api/folders", list_folders, methods=["GET"]),
        Route("/api/folders", create_folder, methods=["POST"]),
        Route("/api/library/scan", scan_library, methods=["POST"]),
        Route("/api/tracks", list_tracks, methods=["GET"]),
        Route("/api/tracks/upload", upload_track, methods=["POST"]),
        Route("/api/tracks/{track_id}", update_track, methods=["PATCH"]),
        Route("/api/tracks/{track_id}", delete_track, methods=["DELETE"]),
        # Radio Channels & Playlists
        Route("/api/channels", list_channels, methods=["GET"]),
        Route("/api/channels/{slot:int}/select", select_channel, methods=["POST"]),
        Route("/api/playlists", list_playlists, methods=["GET"]),
        Route("/api/playlists", create_playlist, methods=["POST"]),
        Route("/api/playlists/{playlist_id}", get_playlist, methods=["GET"]),
        Route("/api/playlists/{playlist_id}", rename_playlist, methods=["PATCH"]),
        Route("/api/playlists/{playlist_id}", delete_playlist, methods=["DELETE"]),
        Route("/api/playlists/{playlist_id}/tracks", add_playlist_track, methods=["POST"]),
        Route("/api/playlists/{playlist_id}/tracks", clear_playlist_tracks, methods=["DELETE"]),
        Route("/api/playlists/{playlist_id}/folders", add_playlist_folder, methods=["POST"]),
        Route(
            "/api/playlists/{playlist_id}/tracks/{position:int}",
            remove_playlist_track,
            methods=["DELETE"],
        ),
        Route("/api/playlists/{playlist_id}/play", play_playlist, methods=["POST"]),
        # Vendored static LAN assets
        Mount(
            "/static",
            app=RevalidatingStaticFiles(directory=str(STATIC_DIR)),
            name="static",
        ),
    ]

    app = Starlette(debug=False, routes=routes, lifespan=lifespan)
    app.state.ctx = ctx
    return app
