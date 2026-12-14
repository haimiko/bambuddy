"""Tests for server-side camera recordings (services/camera_recorder)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import shutil
from types import SimpleNamespace

import pytest

from backend.app.api.routes import camera as camera_routes
from backend.app.services import camera_recorder as cr

# --------------------------------------------------------------------------- helpers


def _jpeg(shade: int = 128) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (shade, shade, shade)).save(buf, "JPEG")
    return buf.getvalue()


class FakeFeed:
    """Stands in for routes.camera.ServerCameraFeed."""

    def __init__(self, frames: list[bytes], spacing: float, fps: int = 10, rotation: int = 0):
        self.printer_id = 1
        self.printer_name = "Test Printer"
        self.rotation = rotation
        self.fps = fps
        self._frames = frames
        self._spacing = spacing

    async def frames(self, poll_seconds: float = 2.0):
        for frame in self._frames:
            await asyncio.sleep(self._spacing)
            yield frame
        while True:  # camera idle: keep handing control back like the real feed
            await asyncio.sleep(0.02)
            yield None


def fake_feed_factory(frames: list[bytes], spacing: float = 0.01, fps: int = 10, calls: list | None = None):
    @contextlib.asynccontextmanager
    async def _feed(printer_id: int, fps_req: int | None = None, **_):
        if calls is not None:
            calls.append((printer_id, fps_req))
        yield FakeFeed(frames, spacing, fps=fps)

    return _feed


class FakeStdin:
    def __init__(self):
        self.frames: list[bytes] = []
        self._closed = False

    def write(self, data: bytes) -> None:
        self.frames.append(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self._closed = True

    def is_closing(self) -> bool:
        return self._closed


class FakeStderr:
    async def read(self, _n: int) -> bytes:
        return b""


class FakeProc:
    def __init__(self):
        self.stdin = FakeStdin()
        self.stderr = FakeStderr()
        self.returncode: int | None = None
        self.pid = 4242

    async def wait(self) -> int:
        self.returncode = 0
        return 0

    def kill(self) -> None:
        self.returncode = -9


@pytest.fixture
def rec_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(cr, "recordings_dir", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def fake_encoder(monkeypatch):
    """Replace ffmpeg: capture the frames written and fake the finished file."""
    procs: list[FakeProc] = []

    async def fake_exec(*args, **kwargs):
        proc = FakeProc()
        proc.args = args
        procs.append(proc)
        return proc

    async def fake_finish(meta: cr.RecordingMeta) -> None:
        final, part, _, thumb = cr._paths(meta.id)
        part.unlink(missing_ok=True)
        if not meta.frames:
            return  # like ffmpeg: no frames, no file
        final.write_bytes(b"\x00" * meta.frames)
        thumb.write_bytes(b"jpg")
        meta.size_bytes = final.stat().st_size
        meta.duration_seconds = 1.0
        meta.has_thumbnail = True

    monkeypatch.setattr(cr, "_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(cr.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(cr, "_finish_file", fake_finish)
    return procs


async def _wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


# --------------------------------------------------------------------------- pure helpers


def test_jpeg_from_chunk_extracts_image():
    jpeg = _jpeg()
    chunk = b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: 3\r\n\r\n" + jpeg + b"\r\n"
    assert camera_routes._jpeg_from_chunk(chunk) == jpeg


def test_jpeg_from_chunk_ignores_text_parts():
    chunk = b"--frame\r\nContent-Type: text/plain\r\n\r\nError: Camera connection failed\r\n"
    assert camera_routes._jpeg_from_chunk(chunk) is None
    assert camera_routes._jpeg_from_chunk(b"garbage") is None


@pytest.mark.parametrize(
    ("rotation", "expected"),
    [(0, ""), (90, "transpose=1,"), (180, "hflip,vflip,"), (270, "transpose=2,")],
)
def test_video_filter_bakes_in_rotation(rotation, expected):
    assert cr._video_filter(rotation) == expected + "scale=trunc(iw/2)*2:trunc(ih/2)*2"


def test_config_defaults_for_timelapse():
    cfg = cr.RecordingConfig(printer_id=1, kind="timelapse")
    cfg.validate()
    assert cfg.interval_seconds == cr.DEFAULT_TIMELAPSE_INTERVAL_SECONDS == 10.0
    assert cfg.output_fps == cr.DEFAULT_TIMELAPSE_OUTPUT_FPS == 30
    assert cfg.frame_skip is None


def test_config_frame_skip_wins_over_interval():
    cfg = cr.RecordingConfig(printer_id=1, kind="timelapse", interval_seconds=5, frame_skip=20)
    cfg.validate()
    assert cfg.frame_skip == 20
    assert cfg.interval_seconds is None


def test_config_video_drops_timelapse_fields():
    cfg = cr.RecordingConfig(printer_id=1, kind="video", interval_seconds=5, frame_skip=3)
    cfg.validate()
    assert cfg.interval_seconds is None and cfg.frame_skip is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "movie"},
        {"kind": "timelapse", "interval_seconds": 0.1},
        {"kind": "timelapse", "interval_seconds": 7200},
        {"kind": "timelapse", "frame_skip": 0},
        {"kind": "timelapse", "output_fps": 0},
        {"kind": "timelapse", "output_fps": 120},
    ],
)
def test_config_rejects_out_of_range(kwargs):
    with pytest.raises(ValueError):
        cr.RecordingConfig(printer_id=1, **kwargs).validate()


def test_valid_recording_id_blocks_path_tricks():
    assert cr.valid_recording_id("p1-20260101-120000-video-abc123")
    assert not cr.valid_recording_id("../etc/passwd")
    assert not cr.valid_recording_id("a/b")
    assert not cr.valid_recording_id("")


# --------------------------------------------------------------------------- sessions


async def test_timelapse_frame_skip_keeps_every_nth_frame(rec_dir, fake_encoder, monkeypatch):
    frames = [_jpeg(i * 20) for i in range(9)]
    monkeypatch.setattr(camera_routes, "server_camera_feed", fake_feed_factory(frames))
    mgr = cr.RecordingManager()
    session = await mgr.start(cr.RecordingConfig(printer_id=1, kind="timelapse", frame_skip=3, output_fps=12))

    await _wait_for(lambda: session.meta.frames >= 3)
    await asyncio.sleep(0.1)
    await mgr.stop(session.id)

    written = fake_encoder[0].stdin.frames
    assert written == [frames[0], frames[3], frames[6]]
    # The encoder runs at the playback rate for a timelapse.
    args = fake_encoder[0].args
    assert args[args.index("-framerate") + 1] == "12"
    # One keyframe per second of video, so seeking (frame skipping) is cheap.
    assert args[args.index("-g") + 1] == "12"
    meta = cr.read_meta(session.id)
    assert meta.status == "completed"
    assert meta.frames == 3
    assert meta.has_thumbnail
    assert mgr.active() == []


async def test_timelapse_interval_uses_wall_clock(rec_dir, fake_encoder, monkeypatch):
    # 12 frames 0.05 s apart = 0.6 s of camera; one every 0.25 s keeps 3.
    frames = [_jpeg(i * 10) for i in range(12)]
    monkeypatch.setattr(camera_routes, "server_camera_feed", fake_feed_factory(frames, spacing=0.05))
    monkeypatch.setattr(cr, "MIN_INTERVAL_SECONDS", 0.1)
    mgr = cr.RecordingManager()
    session = await mgr.start(cr.RecordingConfig(printer_id=1, kind="timelapse", interval_seconds=0.25))
    await asyncio.sleep(0.8)
    await mgr.stop(session.id)
    assert 2 <= session.meta.frames <= 4


async def test_video_holds_constant_rate(rec_dir, fake_encoder, monkeypatch):
    # The camera delivers 5 frames 0.2 s apart; at 10 fps each one is repeated
    # until the next arrives, so the file plays back in real time.
    frames = [_jpeg(i * 40) for i in range(5)]
    monkeypatch.setattr(camera_routes, "server_camera_feed", fake_feed_factory(frames, spacing=0.2, fps=10))
    mgr = cr.RecordingManager()
    session = await mgr.start(cr.RecordingConfig(printer_id=1, kind="video"))
    await _wait_for(lambda: session.last_frame_at is not None)
    await asyncio.sleep(1.0)
    await mgr.stop(session.id)

    written = fake_encoder[0].stdin.frames
    # ~0.8 s between the first and last frame at 10 fps: about 9 output frames.
    assert 7 <= len(written) <= 11
    assert written[0] == frames[0] and written[-1] == frames[-1]
    assert set(written) == set(frames)


async def test_only_one_recording_of_a_kind_per_printer(rec_dir, fake_encoder, monkeypatch):
    monkeypatch.setattr(camera_routes, "server_camera_feed", fake_feed_factory([_jpeg()]))
    mgr = cr.RecordingManager()
    video = await mgr.start(cr.RecordingConfig(printer_id=1, kind="video"))
    with pytest.raises(ValueError, match="already running"):
        await mgr.start(cr.RecordingConfig(printer_id=1, kind="video"))
    # A timelapse alongside the video is fine.
    tl = await mgr.start(cr.RecordingConfig(printer_id=1, kind="timelapse"))
    assert {s.id for s in mgr.active(1)} == {video.id, tl.id}
    await mgr.stop(video.id)
    await mgr.stop(tl.id)


async def test_stops_when_print_finishes(rec_dir, fake_encoder, monkeypatch):
    from backend.app.services import printer_manager as pm_module

    states = iter(["RUNNING"] * 5 + ["FINISH"] * 1000)
    monkeypatch.setattr(
        pm_module.printer_manager,
        "get_status",
        lambda _pid: SimpleNamespace(state=next(states), subtask_name="benchy"),
    )
    monkeypatch.setattr(camera_routes, "server_camera_feed", fake_feed_factory([_jpeg()] * 3))
    mgr = cr.RecordingManager()
    session = await mgr.start(cr.RecordingConfig(printer_id=1, kind="timelapse", stop_on_print_end=True))
    await asyncio.wait_for(session.wait(), timeout=5)
    meta = cr.read_meta(session.id)
    assert meta.stop_reason == "print_finished"
    assert meta.print_name == "benchy"
    assert meta.status == "completed"


async def test_does_not_stop_for_print_end_before_a_print_was_seen(rec_dir, fake_encoder, monkeypatch):
    from backend.app.services import printer_manager as pm_module

    monkeypatch.setattr(pm_module.printer_manager, "get_status", lambda _pid: SimpleNamespace(state="IDLE"))
    monkeypatch.setattr(camera_routes, "server_camera_feed", fake_feed_factory([_jpeg()] * 3))
    mgr = cr.RecordingManager()
    session = await mgr.start(cr.RecordingConfig(printer_id=1, kind="timelapse", stop_on_print_end=True))
    await asyncio.sleep(0.3)
    assert mgr.get_active(session.id) is session
    await mgr.stop(session.id)


async def test_reconnects_when_the_camera_goes_away(rec_dir, fake_encoder, monkeypatch):
    calls: list = []

    @contextlib.asynccontextmanager
    async def flaky_feed(printer_id, fps=None):
        calls.append(printer_id)
        if len(calls) == 1:
            raise OSError("camera offline")
        yield FakeFeed([_jpeg()], 0.01)

    monkeypatch.setattr(camera_routes, "server_camera_feed", flaky_feed)
    monkeypatch.setattr(cr, "_RECONNECT_MIN_SECONDS", 0.05)
    mgr = cr.RecordingManager()
    session = await mgr.start(cr.RecordingConfig(printer_id=1, kind="timelapse"))
    await _wait_for(lambda: session.meta.frames >= 1)
    assert len(calls) == 2
    await mgr.stop(session.id)


async def test_removed_printer_ends_the_recording(rec_dir, fake_encoder, monkeypatch):
    from fastapi import HTTPException

    @contextlib.asynccontextmanager
    async def gone(printer_id, fps=None):
        raise HTTPException(404, "Printer not found")
        yield  # pragma: no cover

    monkeypatch.setattr(camera_routes, "server_camera_feed", gone)
    mgr = cr.RecordingManager()
    session = await mgr.start(cr.RecordingConfig(printer_id=1, kind="video"))
    await asyncio.wait_for(session.wait(), timeout=5)
    meta = cr.read_meta(session.id)
    assert meta.stop_reason == "printer_removed"
    assert meta.status == "failed"


async def test_restart_finishes_interrupted_recording_and_resumes(rec_dir, fake_encoder, monkeypatch):
    monkeypatch.setattr(camera_routes, "server_camera_feed", fake_feed_factory([_jpeg()] * 2))
    mgr = cr.RecordingManager()
    first = await mgr.start(cr.RecordingConfig(printer_id=1, kind="timelapse", interval_seconds=1, output_fps=10))
    await _wait_for(lambda: first.meta.frames >= 1)
    await mgr.shutdown()

    # Shutdown closes the encoder but leaves finishing to the next start, and
    # keeps the list of recordings to resume.
    assert cr.read_meta(first.id).status == "finalizing"
    pending = json.loads((rec_dir / "active.json").read_text())
    assert [p["recording_id"] for p in pending] == [first.id]

    mgr2 = cr.RecordingManager()
    await mgr2.startup()
    old = cr.read_meta(first.id)
    assert old.status == "interrupted"
    assert old.size_bytes > 0
    resumed = mgr2.active()
    assert len(resumed) == 1
    assert resumed[0].config.interval_seconds == 1
    assert resumed[0].meta.extra["resumed_from"] == first.id
    await mgr2.stop(resumed[0].id)
    assert json.loads((rec_dir / "active.json").read_text()) == []


async def test_list_delete_and_rename(rec_dir, fake_encoder, monkeypatch):
    monkeypatch.setattr(camera_routes, "server_camera_feed", fake_feed_factory([_jpeg()]))
    monkeypatch.setattr(cr, "recording_manager", cr.RecordingManager())
    session = await cr.recording_manager.start(cr.RecordingConfig(printer_id=1, kind="timelapse"))
    await _wait_for(lambda: session.meta.frames >= 1)

    with pytest.raises(ValueError, match="Stop the recording"):
        cr.delete_recording(session.id)
    listed = cr.list_recordings()
    assert [r["id"] for r in listed] == [session.id]
    assert listed[0]["status"] == "recording"

    await cr.recording_manager.stop(session.id)
    assert cr.rename_recording(session.id, "  First layer  ").extra["title"] == "First layer"
    assert cr.recording_file(session.id) is not None
    assert cr.delete_recording(session.id) is True
    assert cr.list_recordings() == []
    assert cr.recording_file(session.id) is None


# --------------------------------------------------------------------------- real ffmpeg


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_real_ffmpeg_writes_playable_mp4(rec_dir, monkeypatch):
    frames = [_jpeg(i * 8) for i in range(30)]
    monkeypatch.setattr(camera_routes, "server_camera_feed", fake_feed_factory(frames, spacing=0.03, fps=15))
    mgr = cr.RecordingManager()
    video = await mgr.start(cr.RecordingConfig(printer_id=1, kind="video"))
    timelapse = await mgr.start(cr.RecordingConfig(printer_id=1, kind="timelapse", frame_skip=5, output_fps=5))
    await asyncio.sleep(1.5)
    await mgr.stop(video.id)
    await mgr.stop(timelapse.id)

    for rec in (video, timelapse):
        meta = cr.read_meta(rec.id)
        assert meta.status == "completed", meta.error
        assert meta.size_bytes > 0
        assert meta.has_thumbnail
        assert not (rec_dir / f"{rec.id}.part.mp4").exists()
    assert cr.read_meta(timelapse.id).frames == 6
    assert cr.read_meta(timelapse.id).duration_seconds == pytest.approx(1.2, abs=0.25)
