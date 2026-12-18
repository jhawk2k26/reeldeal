"""Phase 2.1: the job queue and runner, driven by a fake job (an ffmpeg testsrc encode), plus the API.

No real media work happens here: the real actions (free-fix, add-dd, ...) arrive in later steps.
"""

import json
import shutil
import subprocess
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from reeldeal import db
from reeldeal.config import Settings
from reeldeal.jobs import JobError, JobRunner, Plan, parse_progress
from reeldeal.web.server import create_app

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
H = {"X-ReelDeal": "1"}


def fake_encode(seconds: float, realtime: bool = True):
    """A builder: encode `seconds` of test pattern into the job's work folder. -re makes it take real time."""
    def build(ctx):
        out = ctx.work / "out.mkv"
        cmd = [FFMPEG, "-hide_banner", "-y", *(["-re"] if realtime else []), "-f", "lavfi",
               "-i", f"testsrc2=size=320x240:rate=24:duration={seconds}", "-c:v", "libx264", "-preset", "ultrafast", str(out)]
        return Plan(cmd=cmd, duration=seconds, finish=lambda c: {"result": {"bytes": out.stat().st_size}})
    return build


def add_file(conn, path="X:\\Movie (2020).mkv", root="X:\\", attention=("free-fix",), status="ok"):
    db.upsert(conn, {"root": root, "path": path, "display_path": path, "size": 1000, "mtime": 1.0, "status": status,
                     "probe_version": 1, "analysis_version": 1, "name": {}, "media": {"duration": 2.0},
                     "row": {"path": path, "status": status, "attention": list(attention)}, "scanned_at": time.time()})
    return conn.execute("SELECT id FROM files WHERE path = ?", (path,)).fetchone()[0]


@pytest.fixture()
def runner(tmp_path):
    settings = Settings(tmp_path)
    r = JobRunner(tmp_path / "t.db", settings, tmp_path)
    r.start()
    yield r
    r.stop()


def wait_for(fn, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError("timed out")


def test_progress_parsing():
    st = {}
    assert not parse_progress("out_time_us=1500000\n", st)
    assert not parse_progress("speed=N/A\n", st)  # first block, before ffmpeg knows
    assert not parse_progress("speed= 3.5x\n", st)
    assert parse_progress("progress=continue\n", st)
    assert st == {"out_time": 1.5, "speed": 3.5}
    parse_progress("out_time_us=N/A", st)  # ignored, keeps the last good value
    assert st["out_time"] == 1.5
    parse_progress("total_size=1048576", st)  # bytes written: progress for stream copies
    assert st["bytes"] == 1048576


@needs_ffmpeg
def test_live_encode_excludes_second_process(runner, tmp_path):
    runner.builders["test-clip"] = fake_encode(60)
    jid = runner.submit(None, "test-clip")["id"]
    wait_for(lambda: (runner.get(jid)["progress"] or 0) > 0)
    subprocess.run([sys.executable, "-c", """
import sys
from pathlib import Path
from reeldeal.config import Settings
from reeldeal.jobs import JobError, JobRunner
root = Path(sys.argv[1])
r = JobRunner(root / 't.db', Settings(root), root)
for call in (r.recover, r.start):
    try:
        call()
    except JobError as exc:
        assert exc.status == 409
    else:
        raise AssertionError('live queue taken over')
""", str(tmp_path)], check=True, timeout=15)
    assert runner.get(jid)["state"] == "running"


def test_crash_releases_queue(tmp_path):
    subprocess.run([sys.executable, "-c", """
import os, sys
from pathlib import Path
from reeldeal import db
from reeldeal.config import Settings
from reeldeal.jobs import JobRunner
root = Path(sys.argv[1])
r = JobRunner(root / 't.db', Settings(root), root)
r.builders['test-clip'] = lambda ctx: os._exit(0)
r.start()
r.submit(None, 'test-clip')
r._thread.join(8)
raise AssertionError('worker never ran')
""", str(tmp_path)], check=True, timeout=15)
    r = JobRunner(tmp_path / "t.db", Settings(tmp_path), tmp_path)
    assert r.recover() == 1
    assert r.get(1)["state"] == "queued"
    assert r.recover() == 0


def test_stop_timeout_keeps_queue_until_worker_exits(runner, tmp_path):
    entered, release = threading.Event(), threading.Event()

    def blocked(ctx):
        entered.set()
        release.wait(15)
        raise JobError("stopped")

    runner.builders["test-clip"] = blocked
    runner.submit(None, "test-clip")
    other = JobRunner(runner.db_path, Settings(tmp_path), tmp_path)
    try:
        assert entered.wait(5)
        runner.stop(timeout=0)
        with pytest.raises(JobError, match="Another ReelDeal"):
            other.recover()
    finally:
        release.set()
        runner.stop()
    other.recover()


@needs_ffmpeg
def test_fake_job_runs_queued_running_done(runner, tmp_path):
    runner.builders["test-clip"] = fake_encode(2)
    seen, progress = [], []
    runner.listeners.append(lambda jid, j: seen.append(j["state"]))
    job = runner.submit(None, "test-clip", {"why": "test"})
    assert job["state"] == "queued" and job["params"] == {"why": "test"}

    def watch():
        j = runner.get(job["id"])
        if j["state"] == "running" and 0 < j["progress"] < 1:
            progress.append((j["progress"], j["eta_sec"], j["speed"]))
        return j["state"] in ("done", "failed")
    wait_for(watch)
    j = runner.get(job["id"])
    assert j["state"] == "done", j["error"]
    assert seen == ["queued", "running", "done"]
    assert j["progress"] == 1.0 and j["eta_sec"] is None and j["result"]["bytes"] > 0
    assert j["started"] >= j["created"] and j["finished"] >= j["started"]
    assert progress, "never saw a progress update between 0 and 1"
    assert any(eta is not None for _, eta, _ in progress) and any(sp for _, _, sp in progress)
    assert not (tmp_path / "work" / f"job-{job['id']}").exists()  # work folder cleaned up
    snap = runner.snapshot()
    assert snap["active"] == [] and snap["recent"][0]["id"] == job["id"]


@needs_ffmpeg
def test_cancel_mid_run_leaves_no_temp_files(runner, tmp_path):
    runner.builders["shrink"] = fake_encode(60)  # would take a minute in real time
    job = runner.submit(None, "shrink")
    work = tmp_path / "work" / f"job-{job['id']}"
    wait_for(lambda: runner.get(job["id"])["progress"] > 0)
    assert any(work.iterdir())  # it really was writing something
    t0 = time.time()
    j = runner.cancel(job["id"])
    assert j["state"] == "cancelled" and j["error"] is None
    assert time.time() - t0 < 20
    assert not work.exists()
    assert runner.cancel(job["id"])["state"] == "cancelled"  # cancelling twice is harmless


@needs_ffmpeg
def test_lanes_limit_concurrency(runner):
    runner.builders["sample"] = fake_encode(30)   # encode lane: 1 at a time
    runner.builders["test-clip"] = fake_encode(30)  # remux lane: 2 at a time
    a, b = runner.submit(None, "sample"), runner.submit(None, "sample")
    c, d, e = (runner.submit(None, "test-clip") for _ in range(3))
    wait_for(lambda: runner.get(a["id"])["state"] == "running" and runner.get(d["id"])["state"] == "running")
    time.sleep(1.5)  # give the loop a chance to (wrongly) start more
    states = {k: runner.get(j["id"])["state"] for k, j in dict(a=a, b=b, c=c, d=d, e=e).items()}
    assert states == {"a": "running", "b": "queued", "c": "running", "d": "running", "e": "queued"}
    for j in (b, e, a, c, d):
        runner.cancel(j["id"])
    assert runner.wait_idle(30)


def test_unbuilt_action_fails_plainly(runner):
    runner.builders.pop("add-dd", None)  # pretend it isn't built
    job = runner.submit(None, "add-dd")
    wait_for(lambda: runner.get(job["id"])["state"] == "failed")
    assert "isn't built yet" in runner.get(job["id"])["error"]


def test_failed_ffmpeg_is_reported(runner):
    runner.builders["test-clip"] = lambda ctx: Plan(cmd=[FFMPEG or "ffmpeg", "-hide_banner", "-i", "nope-not-a-file.mkv", "x.mkv"])
    job = runner.submit(None, "test-clip")
    wait_for(lambda: runner.get(job["id"])["state"] == "failed")
    j = runner.get(job["id"])
    assert "ffmpeg failed" in j["error"] or "FileNotFoundError" in j["error"]


def test_refusals(runner, tmp_path):
    with pytest.raises(JobError) as e:
        runner.submit(None, "make-it-good")
    assert e.value.status == 400
    with pytest.raises(JobError) as e:
        runner.submit(999, "free-fix")
    assert e.value.status == 404
    conn = db.connect(tmp_path / "t.db")
    fid = add_file(conn)
    runner.preflight = lambda *a, **k: {}  # the file is fake; the checks have their own tests
    runner.builders["free-fix"] = lambda ctx: time.sleep(3) or Plan(cmd=[FFMPEG or "ffmpeg", "-version"])
    runner.submit(fid, "free-fix")
    with pytest.raises(JobError) as e:
        runner.submit(fid, "add-dd")
    assert e.value.status == 409 and "already has a free-fix job" in str(e.value)
    with pytest.raises(JobError):
        runner.undo(12345)


def test_app_restart_queues_interrupted_jobs_again(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    running = db.job_create(conn, None, "shrink", {})
    swapping = db.job_create(conn, None, "free-fix", {})
    queued = db.job_create(conn, None, "add-dd", {})
    orphan = 999
    db.job_update(conn, running, state="running", attempts=1)
    db.job_update(conn, swapping, state="swapping")  # no journal: nothing is known, so nothing is touched
    (tmp_path / "work" / f"job-{running}").mkdir(parents=True)
    (tmp_path / "work" / f"job-{orphan}").mkdir(parents=True)
    r = JobRunner(tmp_path / "t.db", Settings(tmp_path), tmp_path)
    assert r.recover() == 2
    j = db.job_get(conn, running)
    assert j["state"] == "queued" and j["attempts"] == 0 and "picking it up again" in j["error"]
    assert db.job_get(conn, swapping)["state"] == "failed" and "quarantine" in db.job_get(conn, swapping)["error"]
    assert db.job_get(conn, queued)["state"] == "queued"
    assert (tmp_path / "work" / f"job-{running}").exists()      # kept: a chunked shrink resumes from it
    assert not (tmp_path / "work" / f"job-{orphan}").exists()   # nobody's: cleaned up


def test_undo_calls_the_actions_undoer(runner):
    runner.builders["test-clip"] = lambda ctx: Plan(cmd=[sys.executable, "-c", "pass", "-progress", "pipe:1", "-nostats"],
                                                    finish=lambda c: {"result": {"ok": 1}, "undo": {"put_back": "x"}})
    job = runner.submit(None, "test-clip")
    wait_for(lambda: runner.get(job["id"])["state"] in ("done", "failed"))
    with pytest.raises(JobError) as e:
        runner.undo(job["id"])
    assert "isn't available" in str(e.value)
    got = []
    runner.undoers["test-clip"] = lambda j, r: got.append(j["undo"]) or {"restored": True}
    j = runner.undo(job["id"])
    assert got == [{"put_back": "x"}] and j["state"] == "undone" and j["result"]["undo"] == {"restored": True}
    with pytest.raises(JobError):
        runner.undo(job["id"])  # only once


def test_settings_defaults(tmp_path):
    s = Settings(tmp_path)
    assert {k: s["jobs"][k] for k in ("work_dir", "quarantine_name", "remux_lanes", "encode_lanes", "cpu_lanes")} == \
        {"work_dir": "", "quarantine_name": ".reeldeal-quarantine", "remux_lanes": 2, "encode_lanes": 1, "cpu_lanes": 1}
    r = JobRunner(tmp_path / "t.db", s, tmp_path)
    assert r.work_root() == tmp_path / "work" and r.lane_limit("remux") == 2 and r.lane_limit("gpu") == 1
    assert r.lane_limit("encode") == 1 and r.lane_limit("cpu") == 1
    s.data["jobs"]["gpu_lanes"] = 2
    assert r.lane_limit("gpu") == 2
    s.data["jobs"]["work_dir"] = str(tmp_path / "elsewhere")
    assert r.work_root() == tmp_path / "elsewhere"


# ---------------------------------------------------------------- API
@pytest.fixture()
def app(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    return create_app(data)


@pytest.fixture()
def client(app):
    with TestClient(app, base_url="http://127.0.0.1:8795") as c:
        yield c


def test_jobs_api(client, app, tmp_path):
    runner = app.state.jobs
    runner.preflight = lambda *a, **k: {}  # fake files; see test_safety.py
    runner.builders.pop("add-dd", None)  # the bulk add-dd job below should fail fast, not run
    conn = db.connect(tmp_path / "data" / "library.db")
    fid = add_file(conn)
    other = add_file(conn, path="X:\\Other (2021).mkv", attention=("audio-convert",))
    add_file(conn, path="X:\\Broken (2001).mkv", status="broken")
    # holds the job in "running" until it's cancelled
    runner.builders["free-fix"] = lambda ctx: ctx.cancelled.wait(20) and Plan(cmd=[FFMPEG or "ffmpeg", "-hide_banner", "-version"])

    assert client.post("/api/jobs", json={"file_id": fid, "action": "free-fix"}).status_code == 403  # header guard
    assert client.post("/api/jobs", json={"action": "free-fix"}, headers=H).status_code == 400
    assert client.post("/api/jobs", json={"file_id": fid, "action": "nope"}, headers=H).status_code == 400
    assert client.post("/api/jobs", json={"file_id": 999, "action": "free-fix"}, headers=H).status_code == 404
    r = client.post("/api/jobs", json={"file_id": fid, "action": "free-fix", "params": {"track_index": 1}}, headers=H)
    assert r.status_code == 200, r.text
    jid = r.json()["id"]
    r = client.post("/api/jobs", json={"file_id": fid, "action": "add-dd"}, headers=H)
    assert r.status_code == 409 and "already has" in r.json()["detail"]

    # bulk: only readable videos with the tag; the one already busy is skipped, not an error
    r = client.post("/api/jobs/bulk", json={"tag": "free-fix", "action": "free-fix"}, headers=H).json()
    assert r["queued"] == [] and [s["file_id"] for s in r["skipped"]] == [fid]
    r = client.post("/api/jobs/bulk", json={"tag": "audio-convert", "action": "add-dd"}, headers=H).json()
    assert len(r["queued"]) == 1 and r["skipped"] == []
    assert client.post("/api/jobs/bulk", json={"tag": "", "action": "add-dd"}, headers=H).status_code == 400

    snap = client.get("/api/jobs").json()
    assert {j["id"] for j in snap["active"]} >= {jid}
    assert client.get(f"/api/jobs/{jid}").json()["params"] == {"track_index": 1}
    assert client.get("/api/jobs/9999").status_code == 404

    # can't remove the drive while a job is working on one of its videos
    r = client.request("DELETE", "/api/sources", json={"path": "X:\\"}, headers=H)
    assert r.status_code == 409 and "job" in r.json()["detail"]

    assert client.post(f"/api/jobs/{jid}/cancel").status_code == 403
    r = client.post(f"/api/jobs/{jid}/cancel", headers=H)
    assert r.status_code == 200 and r.json()["state"] == "cancelled"
    assert runner.wait_idle(30)
    assert client.post(f"/api/jobs/{jid}/undo", headers=H).status_code == 409
    snap = client.get("/api/jobs").json()
    assert snap["active"] == [] and len(snap["recent"]) == 2
    assert other  # (the add-dd job above failed: not built yet)
    assert {j["state"] for j in snap["recent"]} == {"cancelled", "failed"}


def test_sse_carries_jobs(client, app):
    app.state.jobs.builders.pop("add-dd", None)
    job = app.state.jobs.submit(None, "add-dd")  # fails at once: no builder
    app.state.jobs.wait_idle(10)
    with client.stream("GET", "/api/events") as r:
        for line in r.iter_lines():
            if line.startswith("data: "):
                payload = json.loads(line[6:])
                break
    assert "phase" in payload  # the scan fields are still at the top, as app.js expects
    assert payload["jobs"]["recent"][0]["id"] == job["id"]


def test_clip_result_and_delete_clips_api(client, app, tmp_path):
    settings = app.state.settings
    settings.data["setups"] = [{"id": "den", "name": "Den", "player": "apple_tv_4k",
                                "tv": {"dolby_vision": True, "hdr10plus": None, "hlg": True, "dts": None}, "network": "wired"}]
    conn = db.connect(tmp_path / "data" / "library.db")
    fid = add_file(conn)
    folder = tmp_path / "share" / "ReelDeal Test Clips"
    folder.mkdir(parents=True)
    clip, mine = folder / "Movie (2020) - DTS sound test.mkv", folder / "my own notes.txt"
    clip.write_bytes(b"x")
    jid = db.job_create(conn, fid, "test-clip", {"test": "dts"})
    busy = db.job_create(conn, fid, "free-fix", {})
    db.job_update(conn, jid, state="done", result={"clip": str(clip), "test": "dts"})
    db.job_update(conn, busy, state="failed")

    url = f"/api/jobs/{jid}/clip-result"
    assert client.post(url, json={"setup_id": "den", "outcome": "no_sound"}).status_code == 403
    assert client.post(f"/api/jobs/{busy}/clip-result", json={"setup_id": "den", "outcome": "no_sound"}, headers=H).status_code == 409
    assert client.post(url, json={"setup_id": "den", "outcome": "wrong_colors"}, headers=H).status_code == 400
    assert client.post(url, json={"setup_id": "kitchen", "outcome": "no_sound"}, headers=H).status_code == 404
    r = client.post(url, json={"setup_id": "den", "outcome": "no_sound"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["change"] == {"tv.dts": False} and settings["setups"][0]["tv"]["dts"] is False
    assert Settings(tmp_path / "data")["setups"][0]["tv"]["dts"] is False  # saved to disk
    assert client.get(f"/api/jobs/{jid}").json()["result"]["answers"][0]["outcome"] == "no_sound"

    # only ReelDeal's own clips go; anything else in that folder (and the folder) stays
    mine.write_text("hands off")
    assert client.delete("/api/test-clips").status_code == 403
    r = client.delete("/api/test-clips", headers=H)
    assert r.status_code == 200 and r.json()["removed"] == [str(clip)]
    assert not clip.exists() and mine.exists()
    mine.unlink()
    assert client.delete("/api/test-clips", headers=H).json()["removed"] == []


def test_quote_and_titles(client, app, tmp_path):
    runner = app.state.jobs
    conn = db.connect(tmp_path / "data" / "library.db")
    fid = add_file(conn, attention=("free-fix",))
    runner.preflight = lambda *a, **k: {}
    q = client.get("/api/jobs/quote", params={"file_id": fid, "action": "free-fix"}).json()
    assert q["problem"] is None and q["work_bytes"] == 1000 and q["share_bytes"] == 1000 and q["seconds"] >= 120
    assert client.get("/api/jobs/quote", params={"file_id": fid, "action": "nope"}).status_code == 400
    assert client.get("/api/jobs/quote", params={"file_id": 999, "action": "free-fix"}).status_code == 404

    def refuse(*a, **k):
        raise JobError("Not enough room.", 507)
    runner.preflight = refuse  # a refusal is part of the quote, not an error: the UI shows it before asking
    assert client.get("/api/jobs/quote", params={"file_id": fid, "action": "free-fix"}).json()["problem"] == "Not enough room."

    b = client.get("/api/jobs/quote-bulk", params={"tag": "free-fix", "action": "free-fix"}).json()
    assert b["count"] == 1 and b["share_bytes"] == 1000 and b["lanes"] == 2

    jid = db.job_create(conn, fid, "free-fix", {})
    db.job_update(conn, jid, state="failed", log_tail="x" * 5000)
    j = runner.snapshot()["recent"][0]
    assert j["title"] == "Movie (2020).mkv" and "log_tail" not in j  # SSE stays small; full log on GET /api/jobs/{id}
    assert client.get(f"/api/jobs/{jid}").json()["log_tail"] == "x" * 5000


def test_estimate_seconds():
    from reeldeal.safety import estimate_seconds
    uhd = {"size": 60 * 10**9, "media": {"duration": 7200, "video": {"width": 3840}}}
    assert 3000 < estimate_seconds("free-fix", uhd) < 4000     # 60 GB read and written back at ~37 MB/s
    assert estimate_seconds("sample", uhd) == 300
    assert estimate_seconds("shrink", uhd) > 7200 / 2.5         # NVENC at ~2.5x realtime on 4K, plus the copy back


def test_bulk_add_dd_leaves_free_fixes_alone(client, app, tmp_path):
    runner = app.state.jobs
    runner.preflight = lambda *a, **k: {}
    runner.builders.pop("add-dd", None)
    conn = db.connect(tmp_path / "data" / "library.db")
    both = add_file(conn, path=r"X:\Cars (2011).mkv", attention=("audio-convert", "free-fix"))
    only = add_file(conn, path=r"X:\Heat (1995).mkv", attention=("audio-convert",))
    assert client.get("/api/jobs/quote-bulk", params={"tag": "audio-convert", "action": "add-dd"}).json()["count"] == 1
    from reeldeal.web.server import dashboard
    rows = [{**r, "size": 1000} for r in db.rows(conn)]
    cards = {a["tag"]: a for a in dashboard(rows, [])["attention"]}
    assert cards["audio-convert"]["count"] == 2 and cards["audio-convert"]["bulk"] == 1 and cards["free-fix"]["bulk"] == 1
    r = client.post("/api/jobs/bulk", json={"tag": "audio-convert", "action": "add-dd"}, headers=H).json()
    assert len(r["queued"]) == 1 and runner.get(r["queued"][0])["file_id"] == only
    assert [s["file_id"] for s in r["skipped"]] == [both] and "free fix" in r["skipped"][0]["why"]
    assert runner.wait_idle(30)


def test_listeners_see_queued_before_running_for_every_job(runner):
    seen: dict[int, list[str]] = {}
    runner.listeners.append(lambda jid, j: seen.setdefault(jid, []).append(j["state"]))
    runner.builders["test-clip"] = lambda ctx: Plan(cmd=[sys.executable, "-c", "pass", "-progress", "pipe:1", "-nostats"])
    ids = [runner.submit(None, "test-clip")["id"] for _ in range(6)]
    assert runner.wait_idle(30)
    for jid in ids:
        assert seen[jid][0] == "queued" and seen[jid][1] == "running" and seen[jid][-1] == "done", seen[jid]


def test_cancel_right_after_submit_never_joins_an_unstarted_thread(runner):
    runner.builders["test-clip"] = lambda ctx: Plan(cmd=[sys.executable, "-c", "import time; time.sleep(5)"])
    for _ in range(5):
        j = runner.submit(None, "test-clip")
        assert runner.cancel(j["id"])["state"] in ("cancelled", "failed")
