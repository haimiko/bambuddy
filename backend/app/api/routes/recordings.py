"""Camera recordings: server-side live video and timelapse (see services/camera_recorder)."""

from __future__ import annotations

import re
from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from backend.app.core import database
from backend.app.core.auth import (
    MediaOrRequestPrinterScope,
    RequestPrinterScope,
    RequirePermissionIfAuthEnabled,
    RequirePrinterPermissionIfAuthEnabled,
    require_media_token_permission,
)
from backend.app.core.permissions import Permission
from backend.app.core.printer_scope import PrinterScope
from backend.app.models.printer import Printer
from backend.app.models.user import User
from backend.app.services.camera_recorder import (
    DEFAULT_TIMELAPSE_INTERVAL_SECONDS,
    DEFAULT_TIMELAPSE_OUTPUT_FPS,
    MAX_FRAME_SKIP,
    MAX_INTERVAL_SECONDS,
    MIN_INTERVAL_SECONDS,
    RecordingConfig,
    delete_recording,
    disk_usage,
    list_recordings,
    read_meta,
    recording_file,
    recording_manager,
    rename_recording,
    thumbnail_file,
    valid_recording_id,
)

router = APIRouter(tags=["recordings"])


class StartRecordingRequest(BaseModel):
    kind: str = Field(pattern="^(video|timelapse)$")
    interval_seconds: float | None = None
    frame_skip: int | None = None
    output_fps: int = DEFAULT_TIMELAPSE_OUTPUT_FPS
    stop_on_print_end: bool = False


class RenameRecordingRequest(BaseModel):
    title: str | None = None


def _check_id(rec_id: str) -> None:
    if not valid_recording_id(rec_id):
        raise HTTPException(404, "Recording not found")


def _visible(rec_id: str, scope: PrinterScope) -> dict:
    _check_id(rec_id)
    session = recording_manager.get_active(rec_id)
    if session is not None:
        data = session.snapshot()
    else:
        meta = read_meta(rec_id)
        if meta is None:
            raise HTTPException(404, "Recording not found")
        data = asdict(meta)
    if not scope.allows(data["printer_id"]):
        raise HTTPException(404, "Recording not found")
    return data


@router.get("/recordings/defaults")
async def recording_defaults(_: User | None = RequirePermissionIfAuthEnabled(Permission.CAMERA_VIEW)):
    return {
        "interval_seconds": DEFAULT_TIMELAPSE_INTERVAL_SECONDS,
        "output_fps": DEFAULT_TIMELAPSE_OUTPUT_FPS,
        "min_interval_seconds": MIN_INTERVAL_SECONDS,
        "max_interval_seconds": MAX_INTERVAL_SECONDS,
        "max_frame_skip": MAX_FRAME_SKIP,
    }


@router.get("/recordings")
async def get_recordings(
    printer_id: int | None = None,
    kind: str | None = None,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.CAMERA_VIEW),
    scope: PrinterScope = RequestPrinterScope,
):
    items = [
        r
        for r in list_recordings()
        if scope.allows(r["printer_id"])
        and (printer_id is None or r["printer_id"] == printer_id)
        and (kind is None or r["kind"] == kind)
    ]
    return {"recordings": items, "disk": disk_usage()}


@router.get("/recordings/active")
async def get_active_recordings(
    printer_id: int | None = None,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.CAMERA_VIEW),
    scope: PrinterScope = RequestPrinterScope,
):
    return [s.snapshot() for s in recording_manager.active(printer_id) if scope.allows(s.config.printer_id)]


@router.post("/printers/{printer_id}/recordings")
async def start_recording(
    printer_id: int,
    body: StartRecordingRequest,
    _: User | None = RequirePrinterPermissionIfAuthEnabled(Permission.CAMERA_VIEW),
):
    async with database.async_session() as db:
        if await db.get(Printer, printer_id) is None:
            raise HTTPException(404, "Printer not found")
    config = RecordingConfig(
        printer_id=printer_id,
        kind=body.kind,
        interval_seconds=body.interval_seconds,
        frame_skip=body.frame_skip,
        output_fps=body.output_fps,
        stop_on_print_end=body.stop_on_print_end,
    )
    try:
        session = await recording_manager.start(config)
    except ValueError as e:
        raise HTTPException(409 if "already running" in str(e) else 400, str(e)) from e
    except RuntimeError as e:
        raise HTTPException(500, str(e)) from e
    return session.snapshot()


@router.post("/recordings/{rec_id}/stop")
async def stop_recording(
    rec_id: str,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.CAMERA_VIEW),
    scope: PrinterScope = RequestPrinterScope,
):
    _check_id(rec_id)
    session = recording_manager.get_active(rec_id)
    if session is None or not scope.allows(session.config.printer_id):
        raise HTTPException(404, "No active recording with that id")
    await recording_manager.stop(rec_id, "user", wait=True)
    meta = read_meta(rec_id)
    return asdict(meta) if meta else session.snapshot()


@router.patch("/recordings/{rec_id}")
async def update_recording(
    rec_id: str,
    body: RenameRecordingRequest,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.CAMERA_VIEW),
    scope: PrinterScope = RequestPrinterScope,
):
    _visible(rec_id, scope)
    if recording_manager.get_active(rec_id) is not None:
        raise HTTPException(409, "Stop the recording before renaming it")
    meta = rename_recording(rec_id, body.title)
    if meta is None:
        raise HTTPException(404, "Recording not found")
    return asdict(meta)


@router.delete("/recordings/{rec_id}")
async def remove_recording(
    rec_id: str,
    _: User | None = RequirePermissionIfAuthEnabled(Permission.CAMERA_VIEW),
    scope: PrinterScope = RequestPrinterScope,
):
    _visible(rec_id, scope)
    try:
        delete_recording(rec_id)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    return {"deleted": rec_id}


def _download_name(data: dict) -> str:
    title = (data.get("extra") or {}).get("title") or data.get("print_name") or data.get("printer_name") or "recording"
    safe = re.sub(r"[^\w.-]+", "_", title).strip("_") or "recording"
    stamp = (data.get("started_at") or "")[:19].replace(":", "").replace("T", "_")
    return f"{safe}_{data['kind']}_{stamp}.mp4"


@router.get("/recordings/{rec_id}/recording-video")
async def get_recording_video(
    rec_id: str,
    download: bool = False,
    _: User | None = Depends(require_media_token_permission(Permission.CAMERA_VIEW)),
    scope: PrinterScope = MediaOrRequestPrinterScope,
):
    data = _visible(rec_id, scope)
    path = recording_file(rec_id)
    if path is None:
        raise HTTPException(404, "Recording file not found")
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=_download_name(data),
        content_disposition_type="attachment" if download else "inline",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/recordings/{rec_id}/thumbnail")
async def get_recording_thumbnail(
    rec_id: str,
    _: User | None = Depends(require_media_token_permission(Permission.CAMERA_VIEW)),
    scope: PrinterScope = MediaOrRequestPrinterScope,
):
    _visible(rec_id, scope)
    path = thumbnail_file(rec_id)
    if path is None:
        raise HTTPException(404, "No thumbnail")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "max-age=3600"})
