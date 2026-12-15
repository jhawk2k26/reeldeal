"""Audit leftovers 6-11 (2026-12-15): lock-free cancel, stray .reeldeal-tmp files, merged excludes,
real lanes for CPU/hybrid encodes, refusals at submit time."""

import shutil
import threading
import time

import pytest

from reeldeal import db, jobs
from reeldeal.config import Settings
from reeldeal.jobs import Ctx, JobError, JobRunner, _Running
from reeldeal.scanner import Scanner


def _add(conn, path, media, attention=("add-dd",)):
    db.upsert(conn, {"root": "X:\\", "path": str(path), "display_path": str(path), "size": 1000, "mtime": 1.0,
                     "status": "ok", "probe_version": 1, "analysis_version": 1, "name": {}, "media": media,
                     "row": {"path": str(path), "status": "ok", "attention": list(attention)}, "scanned_at": time.time()})
    return conn.execute("SELECT id FROM files WHERE path = ?", (str(path),)).fetchone()[0]


@pytest.fixture()
def idle(tmp_path):
    """A runner that never starts jobs: queued stays queued."""
    r = JobRunner(tmp_path / "t.db", Settings(tmp_path), tmp_path)
    r.preflight = lambda *a, **k: {}  # the fake rows point at no real file
    return r


STEREO_AAC = {"duration": 2.0, "audio": [{"codec": "aac", "channels": 2, "default": True}]}


def test_add_dd_refused_at_submit_not_at_start(idle, tmp_path):
    conn = db.connect(tmp_path / "t.db")
    fid = _add(conn, "X:\\Movie (2020).mkv", STEREO_AAC)
    with pytest.raises(JobError, match="Stereo AAC"):
        idle.submit(fid, "add-dd")
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert "Stereo AAC" in (idle.quote(fid, "add-dd")["problem"] or "")
    assert idle.quote_bulk("add-dd", "add-dd")["count"] == 0
    r = idle.submit_bulk("add-dd", "add-dd")
    assert r["queued"] == [] and "Stereo AAC" in r["skipped"][0]["why"]


def test_cancel_queued_job_removes_stray_tmp(idle, tmp_path):
    conn = db.connect(tmp_path / "t.db")
    orig = tmp_path / "Movie (2020).mkv"
    orig.write_bytes(b"x")
    stray = tmp_path / "Movie (2020).reeldeal-tmp.mkv"   # what a crash mid-copy leaves on the share
    stray.write_bytes(b"y")
    fid = _add(conn, orig, STEREO_AAC)
    jid = db.job_create(conn, fid, "shrink", None)
    idle.cancel(jid)
    assert not stray.exists() and orig.exists()
    stray.write_bytes(b"y")
    db.job_create(conn, fid, "add-dd", None)
    assert idle.cancel_queued() == 1
    assert not stray.exists() and orig.exists()


def test_cancel_kills_outside_the_queue_lock(idle, tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "t.db")
    fid = _add(conn, tmp_path / "M (2020).mkv", STEREO_AAC)
    jid = db.job_create(conn, fid, "sample", None)
    db.job_update(conn, jid, state="running")
    seen = {}

    def fake_kill(proc):
        def probe():
            seen["free"] = idle._cond.acquire(timeout=1)
            if seen["free"]:
                idle._cond.release()
        t = threading.Thread(target=probe)
        t.start()
        t.join()

    monkeypatch.setattr(jobs, "kill_tree", fake_kill)
    th = threading.Thread(target=lambda: None)
    th.start()
    ctx = Ctx(job=db.job_get(conn, jid), file=None, work=tmp_path, settings=idle.settings, runner=idle)
    idle._running[jid] = _Running(ctx=ctx, thread=th, proc=object())
    idle.cancel(jid)
    assert seen == {"free": True} and ctx.cancelled.is_set()


def test_queued_encode_shows_its_real_lane(idle, tmp_path):
    conn = db.connect(tmp_path / "t.db")
    fid = _add(conn, tmp_path / "M (2020).mkv", STEREO_AAC, attention=("shrink",))
    db.job_create(conn, fid, "shrink", {"hardware": "cpu"})
    assert [j["lane"] for j in idle.snapshot()["active"]] == ["cpu"]
    q = idle.quote_bulk("nothing-tagged", "shrink", {"hardware": "hybrid"})
    assert q["lane_names"] == ["gpu", "cpu"] and q["lanes"] == idle.lane_limit("gpu") + idle.lane_limit("cpu")
    assert idle.quote_bulk("nothing-tagged", "shrink", {"hardware": "cpu"})["lane_names"] == ["cpu"]


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg + ffprobe")
def test_scan_skips_swap_tmp_and_keeps_default_excludes(tmp_path, library):
    film = library / "Other Film 1999 1080p.mp4"
    shutil.copy(film, library / "Other Film 1999 1080p.reeldeal-tmp.mp4")
    (library / "ReelDeal Test Clips").mkdir()
    shutil.copy(film, library / "ReelDeal Test Clips" / "Other Film 1999 - test.mp4")
    settings = Settings(tmp_path)
    settings.data["scan"]["min_size_mb"] = 0
    settings.data["scan"]["exclude"] = ["Junk"]  # a saved custom list must add to the defaults, not replace them
    sc = Scanner(tmp_path / "t.db", settings)
    assert sc.start([{"display": str(library), "path": str(library)}])
    sc.wait(120)
    paths = [r["path"] for r in db.rows(db.connect(tmp_path / "t.db"))]
    assert not any("reeldeal-tmp" in p or "Test Clips" in p or "RECYCLE" in p for p in paths), paths
    assert sc.snapshot()["found"] == 5
