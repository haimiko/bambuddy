"""Integration tests for the camera recordings API (/api/v1/recordings, /printers/{id}/recordings)."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from httpx import AsyncClient

from backend.app.api.routes import camera as camera_routes
from backend.app.services import camera_recorder as cr


class _Feed:
    printer_id = 1
    printer_name = "Test Printer"
    rotation = 0
    fps = 10

    async def frames(self, poll_seconds: float = 2.0):
        yield b"\xff\xd8fake-jpeg\xff\xd9"
        while True:
            await asyncio.sleep(0.02)
            yield None


@contextlib.asynccontextmanager
async def _fake_feed(printer_id, fps=None):
    yield _Feed()


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    """A fresh manager writing to tmp, with ffmpeg replaced by fakes."""
    monkeypatch.setattr(cr, "recordings_dir", lambda: tmp_path)
    monkeypatch.setattr(cr, "_ffmpeg", lambda: "ffmpeg")
    manager = cr.RecordingManager()
    monkeypatch.setattr(cr, "recording_manager", manager)
    from backend.app.api.routes import recordings as rec_routes

    monkeypatch.setattr(rec_routes, "recording_manager", manager)
    monkeypatch.setattr(camera_routes, "server_camera_feed", _fake_feed)

    class _Stdin:
        def write(self, _d):
            pass

        async def drain(self):
            pass

        def close(self):
            self.closed = True

        def is_closing(self):
            return getattr(self, "closed", False)

    class _Stderr:
        async def read(self, _n):
            return b""

    class _Proc:
        def __init__(self):
            self.stdin, self.stderr, self.returncode, self.pid = _Stdin(), _Stderr(), None, 1

        async def wait(self):
            self.returncode = 0
            return 0

        def kill(self):
            pass

    async def fake_exec(*_a, **_k):
        return _Proc()

    async def fake_finish(meta):
        final, part, _, thumb = cr._paths(meta.id)
        part.unlink(missing_ok=True)
        final.write_bytes(b"\x00\x00\x00\x18ftypmp42fake")
        thumb.write_bytes(b"\xff\xd8thumb\xff\xd9")
        meta.size_bytes, meta.duration_seconds, meta.has_thumbnail = final.stat().st_size, 1.0, True

    monkeypatch.setattr(cr.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(cr, "_finish_file", fake_finish)
    yield manager
    for session in manager.active():
        session.request_stop("test")


class TestRecordingsAPI:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_defaults(self, async_client: AsyncClient):
        response = await async_client.get("/api/v1/recordings/defaults")
        assert response.status_code == 200
        assert response.json()["interval_seconds"] == 10.0
        assert response.json()["output_fps"] == 30

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_start_unknown_printer_is_404(self, async_client: AsyncClient, recorder):
        response = await async_client.post("/api/v1/printers/9999/recordings", json={"kind": "video"})
        assert response.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_start_rejects_bad_settings(self, async_client: AsyncClient, printer_factory, recorder):
        printer = await printer_factory()
        bad_kind = await async_client.post(f"/api/v1/printers/{printer.id}/recordings", json={"kind": "movie"})
        assert bad_kind.status_code == 422
        bad_interval = await async_client.post(
            f"/api/v1/printers/{printer.id}/recordings", json={"kind": "timelapse", "interval_seconds": 0.01}
        )
        assert bad_interval.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_full_lifecycle(self, async_client: AsyncClient, printer_factory, recorder):
        printer = await printer_factory()
        base = f"/api/v1/printers/{printer.id}/recordings"

        started = await async_client.post(
            base, json={"kind": "timelapse", "interval_seconds": 2, "output_fps": 24, "stop_on_print_end": True}
        )
        assert started.status_code == 200, started.text
        rec = started.json()
        assert rec["status"] == "recording"
        assert rec["interval_seconds"] == 2 and rec["output_fps"] == 24 and rec["stop_on_print_end"] is True

        duplicate = await async_client.post(base, json={"kind": "timelapse"})
        assert duplicate.status_code == 409

        active = await async_client.get(f"/api/v1/recordings/active?printer_id={printer.id}")
        assert [r["id"] for r in active.json()] == [rec["id"]]

        busy_delete = await async_client.delete(f"/api/v1/recordings/{rec['id']}")
        assert busy_delete.status_code == 409

        stopped = await async_client.post(f"/api/v1/recordings/{rec['id']}/stop")
        assert stopped.status_code == 200
        assert stopped.json()["status"] == "completed"

        listing = await async_client.get("/api/v1/recordings")
        body = listing.json()
        assert [r["id"] for r in body["recordings"]] == [rec["id"]]
        assert set(body["disk"]) == {"used_bytes", "free_bytes", "total_bytes"}

        renamed = await async_client.patch(f"/api/v1/recordings/{rec['id']}", json={"title": "Benchy"})
        assert renamed.json()["extra"]["title"] == "Benchy"

        video = await async_client.get(f"/api/v1/recordings/{rec['id']}/recording-video?download=true")
        assert video.status_code == 200
        assert video.headers["content-type"] == "video/mp4"
        assert "attachment" in video.headers["content-disposition"]
        assert "Benchy_timelapse_" in video.headers["content-disposition"]

        thumb = await async_client.get(f"/api/v1/recordings/{rec['id']}/thumbnail")
        assert thumb.status_code == 200
        assert thumb.headers["content-type"] == "image/jpeg"

        deleted = await async_client.delete(f"/api/v1/recordings/{rec['id']}")
        assert deleted.status_code == 200
        assert (await async_client.get(f"/api/v1/recordings/{rec['id']}/thumbnail")).status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_stop_unknown_is_404(self, async_client: AsyncClient, recorder):
        assert (await async_client.post("/api/v1/recordings/p1-nothing-here/stop")).status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_path_traversal_ids_are_rejected(self, async_client: AsyncClient, recorder):
        response = await async_client.get("/api/v1/recordings/..%2F..%2Fbambuddy/recording-video")
        assert response.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_deleting_the_printer_stops_its_recordings(
        self, async_client: AsyncClient, printer_factory, recorder
    ):
        printer = await printer_factory()
        started = await async_client.post(f"/api/v1/printers/{printer.id}/recordings", json={"kind": "video"})
        rec_id = started.json()["id"]
        session = recorder.get_active(rec_id)

        assert (await async_client.delete(f"/api/v1/printers/{printer.id}")).status_code == 200
        await asyncio.wait_for(session.wait(), timeout=5)
        meta = cr.read_meta(rec_id)
        assert meta.stop_reason == "printer_removed"
        assert meta.status == "completed"
