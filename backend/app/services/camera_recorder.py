"""Server-side camera recording: full live video and timelapse.

A recording runs as a background task on the server, so it keeps going after
the browser that started it is closed. It subscribes to the printer's shared
camera fan-out (see ``api/routes/camera.server_camera_feed``) as one more
viewer, so it never opens a second connection to the printer, and pipes the
JPEG frames into an ffmpeg encoder that writes an H.264 MP4.

Two kinds:

- ``video``: every frame, timed by the wall clock. Frames are repeated to hold
  a constant output rate, so the file plays back in real time even when the
  camera delivers frames unevenly.
- ``timelapse``: one frame every ``interval_seconds`` (or every
  ``frame_skip``-th frame), played back at ``output_fps``.

Files live in ``DATA_DIR/recordings`` -- inside the data volume, so they
persist across container rebuilds -- as ``<id>.mp4`` plus ``<id>.json``
(metadata) and ``<id>.jpg`` (thumbnail). While recording, the video goes to
``<id>.part.mp4`` as fragmented MP4, which stays playable up to the last
fragment if the process dies; finishing remuxes it to a normal MP4.

Active recordings are listed in ``active.json``. On startup, a recording that
was running when the server stopped is closed off as ``interrupted`` and a new
one is started with the same settings, so a container restart costs only the
seconds it was down.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from backend.app.core.config import settings
from backend.app.utils.ffmpeg_output import X264_BOUNDED_ARGS, summarize_ffmpeg_stderr

logger = logging.getLogger(__name__)

KINDS = ("video", "timelapse")

# Timelapse defaults. One frame every 10 s at 30 fps compresses time 300x: a
# 1 h print gives a 12 s clip, a 3 h print 36 s, a 10 h print 2 min. That is
# the range OctoPrint/Moonraker users settle on for timed timelapses (Moonraker
# ships 30 s, OctoPrint's examples use 10 s at 25 fps); 10 s keeps short prints
# from collapsing into a couple of seconds while long ones stay watchable.
DEFAULT_TIMELAPSE_INTERVAL_SECONDS = 10.0
DEFAULT_TIMELAPSE_OUTPUT_FPS = 30
MIN_INTERVAL_SECONDS = 0.5
MAX_INTERVAL_SECONDS = 3600.0
MAX_FRAME_SKIP = 10000
# Upstream rate a recorder asks for when it is the one starting the camera.
VIDEO_SOURCE_FPS = 30
TIMELAPSE_SOURCE_FPS = 15

# A gap in the camera (reconnect, printer offline) is held on the last frame
# for at most this long in a video recording; beyond it the clock jumps, so an
# hour offline does not become an hour of a frozen picture.
_MAX_GAP_FILL_SECONDS = 2.0
# No frame for this long while subscribed: drop the subscription and dial again.
_STALL_RESUBSCRIBE_SECONDS = 45.0
_RECONNECT_MIN_SECONDS = 2.0
_RECONNECT_MAX_SECONDS = 60.0
_FFMPEG_EXIT_TIMEOUT = 120.0
_STOP_STATES = frozenset({"FINISH", "FAILED", "IDLE"})
_PRINT_STATES = frozenset({"PREPARE", "SLICING", "RUNNING", "PAUSE"})

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def recordings_dir() -> Path:
    path = settings.base_dir / "recordings"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _active_file() -> Path:
    return recordings_dir() / "active.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def valid_recording_id(rec_id: str) -> bool:
    return bool(_ID_RE.match(rec_id))


def _rotation_filter(rotation: int) -> list[str]:
    # The live view rotates in the browser; the recording bakes it in.
    return {90: ["transpose=1"], 180: ["hflip", "vflip"], 270: ["transpose=2"]}.get(rotation % 360, [])


def _video_filter(rotation: int) -> str:
    # libx264 + yuv420p need even dimensions.
    return ",".join([*_rotation_filter(rotation), "scale=trunc(iw/2)*2:trunc(ih/2)*2"])


@dataclass
class RecordingConfig:
    printer_id: int
    kind: str
    interval_seconds: float | None = None
    frame_skip: int | None = None
    output_fps: int = DEFAULT_TIMELAPSE_OUTPUT_FPS
    stop_on_print_end: bool = False

    @classmethod
    def from_dict(cls, data: dict) -> RecordingConfig:
        return cls(
            printer_id=int(data["printer_id"]),
            kind=data["kind"],
            interval_seconds=data.get("interval_seconds"),
            frame_skip=data.get("frame_skip"),
            output_fps=int(data.get("output_fps") or DEFAULT_TIMELAPSE_OUTPUT_FPS),
            stop_on_print_end=bool(data.get("stop_on_print_end")),
        )

    def validate(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        if self.kind == "timelapse":
            if self.frame_skip is not None:
                if not 1 <= int(self.frame_skip) <= MAX_FRAME_SKIP:
                    raise ValueError(f"frame_skip must be 1..{MAX_FRAME_SKIP}")
                self.frame_skip = int(self.frame_skip)
                self.interval_seconds = None
            else:
                interval = float(self.interval_seconds or DEFAULT_TIMELAPSE_INTERVAL_SECONDS)
                if not MIN_INTERVAL_SECONDS <= interval <= MAX_INTERVAL_SECONDS:
                    raise ValueError(f"interval_seconds must be {MIN_INTERVAL_SECONDS}..{MAX_INTERVAL_SECONDS}")
                self.interval_seconds = interval
            if not 1 <= int(self.output_fps) <= 60:
                raise ValueError("output_fps must be 1..60")
            self.output_fps = int(self.output_fps)
        else:
            self.interval_seconds = None
            self.frame_skip = None


@dataclass
class RecordingMeta:
    id: str
    printer_id: int
    printer_name: str
    kind: str
    status: str  # recording | finalizing | completed | interrupted | failed
    started_at: str
    ended_at: str | None = None
    duration_seconds: float | None = None  # length of the video file
    elapsed_seconds: float | None = None  # wall-clock time recorded
    frames: int = 0
    size_bytes: int = 0
    source_fps: int | None = None
    output_fps: int | None = None
    interval_seconds: float | None = None
    frame_skip: int | None = None
    stop_on_print_end: bool = False
    print_name: str | None = None
    stop_reason: str | None = None
    error: str | None = None
    has_thumbnail: bool = False
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict) -> RecordingMeta:
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in known})


def _paths(rec_id: str) -> tuple[Path, Path, Path, Path]:
    base = recordings_dir()
    return base / f"{rec_id}.mp4", base / f"{rec_id}.part.mp4", base / f"{rec_id}.json", base / f"{rec_id}.jpg"


def _write_meta(meta: RecordingMeta) -> None:
    _, _, meta_path, _ = _paths(meta.id)
    tmp = meta_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(meta), indent=2))
    os.replace(tmp, meta_path)


def read_meta(rec_id: str) -> RecordingMeta | None:
    _, _, meta_path, _ = _paths(rec_id)
    try:
        return RecordingMeta.from_dict(json.loads(meta_path.read_text()))
    except (OSError, ValueError, TypeError):
        return None


def _ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise RuntimeError("ffmpeg is not installed")
    return path


async def _run_quiet(*args: str, timeout: float = 300.0) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        return -1, b"", b"timeout"
    return proc.returncode or 0, out, err


async def _probe_duration(path: Path) -> float | None:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    code, out, _ = await _run_quiet(
        ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path), timeout=60
    )
    try:
        return round(float(out.strip()), 2) if code == 0 else None
    except ValueError:
        return None


async def _finish_file(meta: RecordingMeta) -> None:
    """Turn the fragmented .part.mp4 into a seekable MP4, make a thumbnail,
    fill in size and duration. Leaves the .part file in place if the remux
    fails, renamed, so nothing recorded is lost."""
    final, part, _, thumb = _paths(meta.id)
    if part.exists() and part.stat().st_size > 0:
        code, _, err = await _run_quiet(
            _ffmpeg(), "-y", "-v", "error", "-i", str(part), "-c", "copy", "-movflags", "+faststart", str(final)
        )
        if code == 0 and final.exists() and final.stat().st_size > 0:
            part.unlink(missing_ok=True)
        else:
            logger.warning(
                "Recording %s: remux failed, keeping the fragmented file: %s", meta.id, summarize_ffmpeg_stderr(err)
            )
            final.unlink(missing_ok=True)
            os.replace(part, final)
    elif part.exists():
        part.unlink(missing_ok=True)

    if final.exists() and final.stat().st_size > 0:
        meta.size_bytes = final.stat().st_size
        meta.duration_seconds = await _probe_duration(final)
        # Last frame for a timelapse (the finished print), an early one for a video.
        seek = ["-sseof", "-0.5"] if meta.kind == "timelapse" else ["-ss", "1"]
        code, _, _ = await _run_quiet(
            _ffmpeg(),
            "-y",
            "-v",
            "error",
            *seek,
            "-i",
            str(final),
            "-frames:v",
            "1",
            "-vf",
            "scale=480:-2",
            "-q:v",
            "4",
            str(thumb),
            timeout=60,
        )
        if code != 0 or not thumb.exists():
            await _run_quiet(
                _ffmpeg(),
                "-y",
                "-v",
                "error",
                "-i",
                str(final),
                "-frames:v",
                "1",
                "-vf",
                "scale=480:-2",
                "-q:v",
                "4",
                str(thumb),
                timeout=60,
            )
        meta.has_thumbnail = thumb.exists()
    else:
        final.unlink(missing_ok=True)
        meta.size_bytes = 0


class RecordingSession:
    def __init__(self, config: RecordingConfig, *, resumed_from: str | None = None) -> None:
        self.config = config
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.id = f"p{config.printer_id}-{stamp}-{config.kind}-{uuid.uuid4().hex[:6]}"
        self.meta = RecordingMeta(
            id=self.id,
            printer_id=config.printer_id,
            printer_name=f"Printer {config.printer_id}",
            kind=config.kind,
            status="recording",
            started_at=_now_iso(),
            output_fps=config.output_fps if config.kind == "timelapse" else None,
            interval_seconds=config.interval_seconds,
            frame_skip=config.frame_skip,
            stop_on_print_end=config.stop_on_print_end,
        )
        if resumed_from:
            self.meta.extra["resumed_from"] = resumed_from
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_tail = bytearray()
        self._start_mono = time.monotonic()
        self.last_frame_at: float | None = None
        self.connected = False
        self._seen_printing = False
        # Frames the camera actually delivered, for the measured rate (the
        # upstream rate is set by whoever opened the camera first).
        self._in_frames = 0
        self._in_first: float | None = None

    # ------------------------------------------------------------------ public

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"recording-{self.id}")

    def request_stop(self, reason: str = "user") -> None:
        if not self._stop.is_set():
            self.meta.stop_reason = self.meta.stop_reason or reason
            self._stop.set()

    @property
    def done(self) -> bool:
        return self._task is not None and self._task.done()

    async def wait(self) -> None:
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def snapshot(self) -> dict:
        data = asdict(self.meta)
        data["elapsed_seconds"] = round(time.monotonic() - self._start_mono, 1)
        data["connected"] = self.connected
        data["last_frame_age"] = round(time.monotonic() - self.last_frame_at, 1) if self.last_frame_at else None
        _, part, _, _ = _paths(self.id)
        with contextlib.suppress(OSError):
            data["size_bytes"] = part.stat().st_size
        return data

    # ---------------------------------------------------------------- internals

    async def _start_encoder(self, rotation: int, source_fps: int) -> None:
        _, part, _, _ = _paths(self.id)
        if self.config.kind == "video":
            in_fps, preset, crf = source_fps, "veryfast", "23"
        else:
            in_fps, preset, crf = self.config.output_fps, "medium", "20"
        args = [
            _ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
            "-f", "mjpeg", "-framerate", str(in_fps), "-i", "pipe:0",
            "-vf", _video_filter(rotation),
            "-c:v", "libx264", "-preset", preset, "-crf", crf, "-pix_fmt", "yuv420p",
            *X264_BOUNDED_ARGS,
            # A keyframe every second of video: the player's frame skipping
            # seeks constantly, and each seek decodes from the last keyframe.
            "-g", str(in_fps),
            "-r", str(in_fps),
            "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
            "-f", "mp4", str(part),
        ]  # fmt: skip
        self._proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        asyncio.create_task(self._drain_stderr(self._proc), name=f"recording-stderr-{self.id}")

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        with contextlib.suppress(Exception):
            while chunk := await proc.stderr.read(4096):
                self._stderr_tail.extend(chunk)
                del self._stderr_tail[:-8192]

    async def _write(self, frame: bytes, copies: int = 1) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise BrokenPipeError("encoder exited")
        for _ in range(copies):
            proc.stdin.write(frame)
            await proc.stdin.drain()
        self.meta.frames += copies

    def _count_incoming(self, now: float) -> None:
        if self._in_first is None:
            self._in_first = now
        self._in_frames += 1
        span = now - self._in_first
        if span >= 5 and self._in_frames % 30 == 0:
            self.meta.source_fps = max(1, round((self._in_frames - 1) / span))

    def _check_print_end(self) -> bool:
        if not self.config.stop_on_print_end:
            return False
        from backend.app.services.printer_manager import printer_manager

        state = printer_manager.get_status(self.config.printer_id)
        current = getattr(state, "state", None)
        if current in _PRINT_STATES:
            self._seen_printing = True
            if not self.meta.print_name:
                self.meta.print_name = getattr(state, "subtask_name", None) or None
            return False
        return self._seen_printing and current in _STOP_STATES

    async def _run(self) -> None:
        from fastapi import HTTPException

        from backend.app.api.routes.camera import server_camera_feed

        cfg = self.config
        backoff = _RECONNECT_MIN_SECONDS
        # Video timing: output frame n belongs at t0 + n/fps.
        video_t0: float | None = None
        emitted = 0
        last_written: bytes | None = None
        # Timelapse selection state.
        last_capture: float | None = None
        frame_counter = 0
        encoder_fps: int | None = None
        try:
            from backend.app.services.printer_manager import printer_manager

            state = printer_manager.get_status(cfg.printer_id)
            if getattr(state, "state", None) in _PRINT_STATES:
                self.meta.print_name = getattr(state, "subtask_name", None) or None
            _write_meta(self.meta)

            while not self._stop.is_set():
                got_frames = False
                try:
                    src_fps = VIDEO_SOURCE_FPS if cfg.kind == "video" else TIMELAPSE_SOURCE_FPS
                    async with server_camera_feed(cfg.printer_id, fps=src_fps) as feed:
                        self.meta.printer_name = feed.printer_name
                        if self._proc is None:
                            encoder_fps = feed.fps
                            self.meta.source_fps = feed.fps
                            await self._start_encoder(feed.rotation, feed.fps)
                            _write_meta(self.meta)
                        self.connected = True
                        sub_last = time.monotonic()
                        async for frame in feed.frames():
                            now = time.monotonic()
                            if self._stop.is_set():
                                break
                            if self._check_print_end():
                                self.request_stop("print_finished")
                                break
                            if frame is None:
                                if now - sub_last > _STALL_RESUBSCRIBE_SECONDS:
                                    logger.warning(
                                        "Recording %s: no frames for %.0fs, reconnecting", self.id, now - sub_last
                                    )
                                    break
                                continue
                            sub_last = now
                            self.last_frame_at = now
                            got_frames = True
                            self._count_incoming(now)
                            if cfg.kind == "video":
                                fps = encoder_fps or VIDEO_SOURCE_FPS
                                if video_t0 is None:
                                    video_t0 = now
                                elif (
                                    last_written is not None
                                    and now - (video_t0 + emitted / fps) > _MAX_GAP_FILL_SECONDS
                                ):
                                    # Long gap: hold the old frame briefly, then jump the clock.
                                    await self._write(last_written, int(_MAX_GAP_FILL_SECONDS * fps))
                                    emitted += int(_MAX_GAP_FILL_SECONDS * fps)
                                    video_t0 = now - emitted / fps
                                due = int((now - video_t0) * fps) + 1 - emitted
                                if due > 0:
                                    await self._write(frame, due)
                                    emitted += due
                                last_written = frame
                            else:
                                frame_counter += 1
                                if cfg.frame_skip:
                                    take = (frame_counter - 1) % cfg.frame_skip == 0
                                else:
                                    take = last_capture is None or now - last_capture >= (
                                        cfg.interval_seconds or DEFAULT_TIMELAPSE_INTERVAL_SECONDS
                                    )
                                if take:
                                    last_capture = now
                                    await self._write(frame)
                except BrokenPipeError:
                    raise
                except (ConnectionResetError, OSError) as e:
                    if self._proc is not None and self._proc.returncode is not None:
                        raise BrokenPipeError("encoder exited") from e
                    logger.warning("Recording %s: camera error: %s", self.id, e)
                except HTTPException as e:
                    if e.status_code == 404:
                        self.meta.error = "Printer no longer exists"
                        self.request_stop("printer_removed")
                        break
                    logger.warning("Recording %s: %s", self.id, e.detail)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Recording %s: camera feed failed", self.id)
                finally:
                    self.connected = False
                if self._stop.is_set():
                    break
                if self._check_print_end():
                    self.request_stop("print_finished")
                    break
                backoff = _RECONNECT_MIN_SECONDS if got_frames else min(backoff * 2, _RECONNECT_MAX_SECONDS)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
        except BrokenPipeError:
            tail = summarize_ffmpeg_stderr(bytes(self._stderr_tail))
            logger.error("Recording %s: encoder exited: %s", self.id, tail)
            self.meta.error = f"Encoder exited: {tail}" if tail else "Encoder exited"
        except asyncio.CancelledError:
            self.meta.stop_reason = self.meta.stop_reason or "shutdown"
        except Exception as e:
            logger.exception("Recording %s failed", self.id)
            self.meta.error = str(e)
        finally:
            await asyncio.shield(self._finalize())

    async def _finalize(self) -> None:
        self.meta.status = "finalizing"
        self.meta.ended_at = _now_iso()
        self.meta.elapsed_seconds = round(time.monotonic() - self._start_mono, 1)
        _write_meta(self.meta)
        proc = self._proc
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=_FFMPEG_EXIT_TIMEOUT)
            except TimeoutError:
                logger.warning("Recording %s: encoder did not exit, killing it", self.id)
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        if self.meta.stop_reason == "shutdown":
            # The remux of a long recording can outlast the container's stop
            # grace period. Leave the closed .part file marked "finalizing";
            # the next startup finishes it and resumes the recording.
            _write_meta(self.meta)
            return
        try:
            await _finish_file(self.meta)
        except Exception as e:
            logger.exception("Recording %s: finishing the file failed", self.id)
            self.meta.error = self.meta.error or str(e)
        if self.meta.stop_reason == "shutdown":
            self.meta.status = "interrupted"
        elif self.meta.error and not self.meta.size_bytes:
            self.meta.status = "failed"
        else:
            self.meta.status = "completed"
        if not self.meta.size_bytes and not self.meta.error:
            self.meta.error = "No frames were recorded"
            self.meta.status = "failed"
        _write_meta(self.meta)
        logger.info(
            "Recording %s %s: %d frames, %s bytes (%s)",
            self.id, self.meta.status, self.meta.frames, self.meta.size_bytes, self.meta.stop_reason,
        )  # fmt: skip


class RecordingManager:
    def __init__(self) -> None:
        self._sessions: dict[tuple[int, str], RecordingSession] = {}
        self._lock = asyncio.Lock()
        self._shutting_down = False

    def active(self, printer_id: int | None = None) -> list[RecordingSession]:
        return [s for (pid, _), s in self._sessions.items() if printer_id is None or pid == printer_id]

    def get_active(self, rec_id: str) -> RecordingSession | None:
        return next((s for s in self._sessions.values() if s.id == rec_id), None)

    def _save_active(self) -> None:
        if self._shutting_down:
            return  # keep the list so startup resumes them
        data = [{**asdict(s.config), "recording_id": s.id} for s in self._sessions.values()]
        tmp = _active_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, _active_file())

    async def start(self, config: RecordingConfig, *, resumed_from: str | None = None) -> RecordingSession:
        config.validate()
        _ffmpeg()
        async with self._lock:
            key = (config.printer_id, config.kind)
            if key in self._sessions:
                raise ValueError(f"A {config.kind} recording is already running for this printer")
            session = RecordingSession(config, resumed_from=resumed_from)
            self._sessions[key] = session
            session.start()
            self._save_active()
        asyncio.create_task(self._reap(key, session), name=f"recording-reap-{session.id}")
        logger.info("Recording %s started (%s)", session.id, asdict(config))
        return session

    async def _reap(self, key: tuple[int, str], session: RecordingSession) -> None:
        await session.wait()
        await self._forget(key, session)

    async def _forget(self, key: tuple[int, str], session: RecordingSession) -> None:
        async with self._lock:
            if self._sessions.get(key) is session:
                del self._sessions[key]
                self._save_active()

    async def stop(self, rec_id: str, reason: str = "user", wait: bool = True) -> RecordingSession | None:
        session = self.get_active(rec_id)
        if session is None:
            return None
        session.request_stop(reason)
        if wait:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(session.wait(), timeout=30)
            if session.done:
                # Drop it now rather than when the reaper task gets to it, so
                # a restart right after a stop does not resume this recording.
                await self._forget((session.config.printer_id, session.config.kind), session)
        return session

    async def stop_printer(self, printer_id: int, reason: str = "printer_removed") -> None:
        for session in self.active(printer_id):
            await self.stop(session.id, reason, wait=False)

    async def startup(self) -> None:
        """Close off recordings the last run left open, and resume them."""
        base = recordings_dir()
        for meta_path in base.glob("*.json"):
            if meta_path.name == "active.json":
                continue
            meta = read_meta(meta_path.stem)
            if meta is None or meta.status not in ("recording", "finalizing"):
                continue
            logger.info("Recording %s was left open by the last run; finishing it", meta.id)
            meta.status = "interrupted"
            meta.stop_reason = meta.stop_reason or "restart"
            meta.ended_at = meta.ended_at or _now_iso()
            try:
                await _finish_file(meta)
            except Exception:
                logger.exception("Could not finish interrupted recording %s", meta.id)
            if not meta.size_bytes:
                meta.status = "failed"
                meta.error = meta.error or "No frames were recorded"
            _write_meta(meta)

        try:
            pending = json.loads(_active_file().read_text())
        except (OSError, ValueError):
            pending = []
        _active_file().unlink(missing_ok=True)
        for item in pending:
            try:
                await self.start(RecordingConfig.from_dict(item), resumed_from=item.get("recording_id"))
            except Exception as e:
                logger.warning("Could not resume recording %s: %s", item.get("recording_id"), e)

    async def shutdown(self) -> None:
        self._shutting_down = True
        sessions = list(self._sessions.values())
        for s in sessions:
            s.request_stop("shutdown")
        await asyncio.gather(*(s.wait() for s in sessions), return_exceptions=True)


def list_recordings() -> list[dict]:
    result = []
    for meta_path in recordings_dir().glob("*.json"):
        if meta_path.name == "active.json":
            continue
        meta = read_meta(meta_path.stem)
        if meta is None:
            continue
        session = recording_manager.get_active(meta.id)
        result.append(session.snapshot() if session else asdict(meta))
    result.sort(key=lambda m: m.get("started_at") or "", reverse=True)
    return result


def delete_recording(rec_id: str) -> bool:
    if recording_manager.get_active(rec_id) is not None:
        raise ValueError("Stop the recording before deleting it")
    found = False
    for path in _paths(rec_id):
        if path.exists():
            path.unlink()
            found = True
    return found


def rename_recording(rec_id: str, title: str | None) -> RecordingMeta | None:
    meta = read_meta(rec_id)
    if meta is None:
        return None
    meta.extra["title"] = (title or "").strip()[:200] or None
    _write_meta(meta)
    return meta


def recording_file(rec_id: str) -> Path | None:
    final, part, _, _ = _paths(rec_id)
    if final.exists():
        return final
    return part if part.exists() else None


def thumbnail_file(rec_id: str) -> Path | None:
    _, _, _, thumb = _paths(rec_id)
    return thumb if thumb.exists() else None


def disk_usage() -> dict:
    base = recordings_dir()
    used = sum(p.stat().st_size for p in base.glob("*.mp4") if p.is_file())
    total, _, free = shutil.disk_usage(base)
    return {"used_bytes": used, "free_bytes": free, "total_bytes": total}


recording_manager = RecordingManager()
