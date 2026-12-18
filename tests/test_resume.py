"""Resume: auto-retry, Retry, restart recovery, the swap journal, the VMAF cache and chunked encodes."""

import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from reeldeal import db
from reeldeal.chunked import CHUNK_PATTERN, Chunked, chunk_dir, chunk_files, read_manifest, write_manifest
from reeldeal.config import Settings
from reeldeal.jobs import JobError, JobRunner, Plan
from reeldeal.swap import fingerprint, reconcile, sha256_file

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG or not shutil.which("ffprobe"), reason="needs ffmpeg + ffprobe")


def wait_for(fn, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    raise AssertionError("timed out")


@pytest.fixture()
def runner(tmp_path):
    s = Settings(tmp_path)
    s.data["jobs"]["max_attempts"] = 3
    r = JobRunner(tmp_path / "t.db", s, tmp_path)
    r.start()
    yield r
    r.stop()


def failing_then_ok(tmp_path, fails: int):
    """A builder whose 'ffmpeg' exits 1 the first `fails` times, then 0."""
    counter = tmp_path / "count.txt"
    code = (f"import pathlib,sys; p=pathlib.Path(r'{counter}'); n=int(p.read_text()) if p.exists() else 0; "
            f"p.write_text(str(n+1)); sys.exit(1 if n < {fails} else 0)")
    return lambda ctx: Plan(cmd=[sys.executable, "-c", code, "-progress", "pipe:1", "-nostats"])


def test_auto_retry_with_backoff(runner, tmp_path, monkeypatch):
    monkeypatch.setattr("reeldeal.jobs.RETRY_BACKOFF", (0.2, 0.2))
    runner.builders["test-clip"] = failing_then_ok(tmp_path, 2)
    job = runner.submit(None, "test-clip")
    wait_for(lambda: runner.get(job["id"])["state"] in ("done", "failed"))
    j = runner.get(job["id"])
    assert j["state"] == "done" and j["attempts"] == 3 and j["error"] is None


def test_report_clock_includes_retry(runner, tmp_path, monkeypatch):
    monkeypatch.setattr("reeldeal.jobs.RETRY_BACKOFF", (0.1, 0.1))
    runner.preflight = lambda *args: {}
    runner.builders["test-clip"] = failing_then_ok(tmp_path, 1)
    path = str(tmp_path / "fixture.mkv")
    c = db.connect(tmp_path / "t.db")
    db.upsert(c, dict(root=str(tmp_path), path=path, display_path=path, size=100, mtime=1,
                      status="ok", probe_version=1, analysis_version=1, scanned_at=time.time(),
                      media={"duration": 100}))
    fid = c.execute("SELECT id FROM files").fetchone()[0]
    c.close()
    jid = runner.submit(fid, "test-clip")["id"]
    wait_for(lambda: runner.get(jid)["state"] == "done")
    j = runner.get(jid)
    assert j["estimated_seconds"] > 0
    assert j["active_seconds"] > j["finished"] - j["started"] > 0


def test_gives_up_after_max_attempts_and_refusals_never_retry(runner, tmp_path, monkeypatch):
    monkeypatch.setattr("reeldeal.jobs.RETRY_BACKOFF", (0.1, 0.1))
    runner.builders["test-clip"] = failing_then_ok(tmp_path, 99)
    job = runner.submit(None, "test-clip")
    wait_for(lambda: runner.get(job["id"])["state"] == "failed")
    assert runner.get(job["id"])["attempts"] == 3

    def refuse(ctx):
        raise JobError("No, and asking again won't help.")
    runner.builders["free-fix"] = refuse
    job = runner.submit(None, "free-fix")
    wait_for(lambda: runner.get(job["id"])["state"] == "failed")
    assert runner.get(job["id"])["attempts"] == 1


def test_waiting_retry_is_visible_and_cancellable(runner, tmp_path, monkeypatch):
    monkeypatch.setattr("reeldeal.jobs.RETRY_BACKOFF", (60,))
    runner.builders["test-clip"] = failing_then_ok(tmp_path, 1)
    job = runner.submit(None, "test-clip")
    wait_for(lambda: (runner.get(job["id"])["stage"] or "").startswith("waiting to retry"))
    j = runner.get(job["id"])
    assert j["state"] == "queued" and j["not_before"] > time.time() + 30 and "Attempt 1 failed" in j["error"]
    assert runner.cancel(job["id"])["state"] == "cancelled"


def test_retry_button(runner, tmp_path):
    runner.settings.data["jobs"]["max_attempts"] = 1
    runner.builders["test-clip"] = failing_then_ok(tmp_path, 1)
    job = runner.submit(None, "test-clip")
    wait_for(lambda: runner.get(job["id"])["state"] == "failed")
    with pytest.raises(JobError):
        runner.retry(12345)
    again = runner.retry(job["id"])
    assert again["id"] == job["id"] and again["state"] == "queued"
    wait_for(lambda: runner.get(job["id"])["state"] == "done")
    with pytest.raises(JobError) as e:
        runner.retry(job["id"])
    assert e.value.status == 409


def test_lanes_and_hybrid_hook(tmp_path):
    s = Settings(tmp_path)
    r = JobRunner(tmp_path / "t.db", s, tmp_path)
    r.lane_for = lambda job: ("gpu", "cpu")  # hybrid: whichever is free
    sleeper = lambda ctx: Plan(cmd=[sys.executable, "-c", "import time; time.sleep(3)", "-progress", "pipe:1"])
    r.builders["shrink"] = sleeper
    r.preflight = lambda *a, **k: {}
    r.start()
    try:
        a, b, c = (r.submit(None, "shrink") for _ in range(3))
        wait_for(lambda: r.get(b["id"])["state"] == "running")
        lanes = {r.get(a["id"])["lane"], r.get(b["id"])["lane"]}
        assert lanes == {"gpu", "cpu"} and r.get(c["id"])["state"] == "queued"
        snap = r.snapshot()
        assert snap["lanes"]["gpu"] == {"limit": 1, "busy": 1} and snap["lanes"]["cpu"]["busy"] == 1
        for j in (a, b, c):
            r.cancel(j["id"])
    finally:
        r.stop()


# ---------------------------------------------------------------- swap journal
def _journal(tmp_path, original: Path, q: Path, tmp: Path, new_size: int):
    return {"original": str(original), "quarantine": str(q), "tmp": str(tmp), "new_size": new_size,
            "new_sha256": sha256_file(tmp), "original_fingerprint": fingerprint(original), "time": 1.0}


def _files(tmp_path):
    original, q, tmp = tmp_path / "Movie.mkv", tmp_path / "q" / "Movie.mkv", tmp_path / "Movie.reeldeal-tmp.mkv"
    q.parent.mkdir()
    original.write_bytes(b"O" * 5000)
    tmp.write_bytes(b"N" * 3000)
    return original, q, tmp


def test_reconcile_untouched(tmp_path):
    original, q, tmp = _files(tmp_path)
    out, undo, _ = reconcile(_journal(tmp_path, original, q, tmp, 3000))
    assert out == "untouched" and original.read_bytes()[:1] == b"O" and not tmp.exists()


def test_reconcile_rolls_back_a_half_swap(tmp_path):
    original, q, tmp = _files(tmp_path)
    j = _journal(tmp_path, original, q, tmp, 3000)
    original.rename(q)  # crash right after rename 1
    out, _, _ = reconcile(j)
    assert out == "rolled_back" and original.read_bytes()[:1] == b"O" and not q.exists() and not tmp.exists()


def test_reconcile_completed_swap_keeps_undo(tmp_path):
    original, q, tmp = _files(tmp_path)
    j = _journal(tmp_path, original, q, tmp, 3000)
    original.rename(q)
    tmp.rename(original)  # crash right after rename 2
    out, undo, _ = reconcile(j)
    assert out == "completed" and undo["quarantine"] == str(q) and undo["new_size"] == 3000


def test_reconcile_refuses_to_guess(tmp_path):
    original, q, tmp = _files(tmp_path)
    j = _journal(tmp_path, original, q, tmp, 3000)
    original.write_bytes(b"Z" * 7000)  # something else is in the original's spot now
    out, undo, msg = reconcile(j)
    assert out == "unknown" and undo is None and str(q) in msg
    assert tmp.exists() and original.read_bytes()[:1] == b"Z"


def test_recover_reconciles_a_swapping_job(tmp_path):
    original, q, tmp = _files(tmp_path)
    conn = db.connect(tmp_path / "t.db")
    jid = db.job_create(conn, None, "free-fix", {})
    j = _journal(tmp_path, original, q, tmp, 3000)
    original.rename(q)
    tmp.rename(original)
    db.job_update(conn, jid, state="swapping", journal=j)
    r = JobRunner(tmp_path / "t.db", Settings(tmp_path), tmp_path)
    r.recover()
    got = db.job_get(conn, jid)
    assert got["state"] == "done" and got["undo"]["quarantine"] == str(q) and got["journal"] is None


# ---------------------------------------------------------------- VMAF cache
def test_vmaf_cache_roundtrip_and_staleness(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    db.vmaf_cache_put(conn, 1, 100, 5.0, "hevc_nvenc", "k", 22, {"cq": 22, "gate": {"mean": 95.1}})
    assert db.vmaf_cache_get(conn, 1, 100, 5.0, "hevc_nvenc", "k", 22)["gate"]["mean"] == 95.1
    assert db.vmaf_cache_get(conn, 1, 101, 5.0, "hevc_nvenc", "k", 22) is None   # file changed
    assert db.vmaf_cache_get(conn, 1, 100, 5.0, "libx265", "k", 22) is None      # other encoder
    assert db.vmaf_cache_get(conn, 1, 100, 5.0, "hevc_nvenc", "k", 24) is None   # other quality


def test_old_database_gets_the_new_columns(tmp_path):
    import sqlite3
    old = sqlite3.connect(tmp_path / "old.db")
    old.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, file_id INTEGER, action TEXT NOT NULL, params TEXT, "
                "state TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0, eta_sec REAL, speed REAL, created REAL NOT NULL, "
                "started REAL, finished REAL, error TEXT, log_tail TEXT, result TEXT, undo TEXT)")
    old.execute("INSERT INTO jobs (action, state, created) VALUES ('shrink', 'done', 1)")
    old.commit()
    old.close()
    conn = db.connect(tmp_path / "old.db")
    j = db.job_get(conn, 1)
    assert j["attempts"] == 0 and j["resume"] is None and j["lane"] is None


# ---------------------------------------------------------------- chunked encode (resume v2)
def make_clip(path: Path, seconds: int = 13):
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=25:duration={seconds}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-map", "0", "-map", "1",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(path)], check=True)
    return path


def probe_counts(path: Path):
    out = subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0", "-show_entries",
                          "stream=nb_read_packets:format=duration", "-of", "default=nw=1", str(path)],
                         capture_output=True, text=True, check=True).stdout
    vals = dict(line.split("=") for line in out.split())
    return int(vals["nb_read_packets"]), float(vals["duration"])


@needs_ffmpeg
def test_chunked_plan_runs_through_the_job_runner(tmp_path):
    src = make_clip(tmp_path / "src.mkv")
    r = JobRunner(tmp_path / "t.db", Settings(tmp_path), tmp_path)
    r.preflight = lambda *a, **k: {}

    def build(ctx):
        out = ctx.work / "out.mkv"
        spec = Chunked(src=str(src), v_index=0, video_args=["-c:v", "libx264", "-preset", "ultrafast", "-crf", "30"],
                       out=out, duration=13.0, mux_maps=["-map", "1:a"], chunk_sec=3.0, source_id={"size": 1})
        return Plan(cmd=[], duration=13.0, chunked=spec, finish=lambda c: {"result": {"fd": probe_counts(out)}})
    r.builders["shrink"] = build
    r.start()
    try:
        j = r.submit(None, "shrink")
        wait_for(lambda: r.get(j["id"])["state"] in ("done", "failed"), 60)
        done = r.get(j["id"])
        assert done["state"] == "done", done["error"]
        frames, dur = done["result"]["fd"]
        assert frames == 13 * 25 and abs(dur - 13) < 0.2
        assert done["resume"] is None and not (r.work_root() / f"job-{j['id']}").exists()
    finally:
        r.stop()


@needs_ffmpeg
def test_failed_chunked_job_keeps_its_chunks_for_retry(tmp_path):
    src = make_clip(tmp_path / "src.mkv")
    s = Settings(tmp_path)
    r = JobRunner(tmp_path / "t.db", s, tmp_path)
    r.preflight = lambda *a, **k: {}
    calls = {"n": 0}

    def build(ctx):
        calls["n"] += 1
        spec = Chunked(src=str(src), v_index=0, video_args=["-c:v", "libx264", "-preset", "ultrafast", "-crf", "30"],
                       out=ctx.work / "out.mkv", duration=13.0, mux_maps=["-map", "1:a"], chunk_sec=3.0,
                       source_id={"size": 1})
        if calls["n"] == 1:  # first run: the join fails (a map that doesn't exist), after every chunk is encoded
            spec.mux_maps = ["-map", "1:a:7"]
        return Plan(cmd=[], duration=13.0, chunked=spec)
    r.builders["shrink"] = build
    r.start()
    try:
        j = r.submit(None, "shrink")
        wait_for(lambda: r.get(j["id"])["state"] in ("done", "failed"), 60)
        failed = r.get(j["id"])
        assert failed["state"] == "failed" and failed["resume"]["chunks_done"] == 5
        d = r.work_root() / f"job-{j['id']}" / "chunks"
        assert len(chunk_files(d)) == 5 and read_manifest(d)["complete"]
        assert not (d.parent / "out.mkv").exists()  # the joined file isn't kept; the retry redoes it from the chunks
        r.retry(j["id"])
        wait_for(lambda: r.get(j["id"])["state"] in ("done", "failed"), 60)
        assert r.get(j["id"])["state"] == "done", r.get(j["id"])["error"]
    finally:
        r.stop()


@needs_ffmpeg
def test_chunk_prepare_drops_the_half_written_chunk(tmp_path):
    from reeldeal.chunked import _key, encode_cmd, prepare
    src = make_clip(tmp_path / "src.mkv", 10)
    spec = Chunked(src=str(src), v_index=0, video_args=["-c:v", "libx264", "-preset", "ultrafast"], out=tmp_path / "o.mkv",
                   duration=10.0, chunk_sec=2.0, source_id={"size": 1})
    work = tmp_path / "w"
    chunk_dir(work).mkdir(parents=True)
    subprocess.run(encode_cmd(FFMPEG, spec, work, 0), check=True, capture_output=True)
    files = chunk_files(chunk_dir(work))
    assert len(files) == 5
    write_manifest(chunk_dir(work), {"key": _key(spec), "complete": False})
    files[-1].unlink()
    files[-2].write_bytes(files[-2].read_bytes()[:500])  # c00003 half-written
    first, complete = prepare(spec, work)
    assert (first, complete) == (3, False)
    assert [p.name for p in chunk_files(chunk_dir(work))] == [CHUNK_PATTERN % i for i in range(3)]
    cmd = encode_cmd(FFMPEG, spec, work, first)
    assert cmd[cmd.index("-ss") + 1] == "6.000" and cmd[cmd.index("-segment_start_number") + 1] == "3"
    # different settings: the old chunks are useless and go
    spec2 = Chunked(**{**spec.__dict__, "video_args": ["-c:v", "libx264", "-crf", "18"]})
    assert prepare(spec2, work) == (0, False) and not chunk_files(chunk_dir(work))


@needs_ffmpeg
def test_resumed_chunked_encode_matches_a_clean_one(tmp_path):
    """Encode chunks 0-1 in one run, 'crash' mid chunk 2, resume, join. Encoded losslessly, so every decoded frame
    must be bit-identical to the source's: no frame lost, doubled or shifted at the resume point or any seam."""
    from reeldeal.chunked import _key, encode_cmd, join_cmd, prepare
    src = make_clip(tmp_path / "src.mkv", 13)
    spec = Chunked(src=str(src), v_index=0, video_args=["-c:v", "libx264", "-preset", "ultrafast", "-qp", "0"],
                   out=tmp_path / "out.mkv", duration=13.0, mux_maps=["-map", "1:a"], chunk_sec=3.0, source_id={"size": 1})
    work = tmp_path / "w"
    chunk_dir(work).mkdir(parents=True)
    write_manifest(chunk_dir(work), {"key": _key(spec), "complete": False})
    # first run, cut off after 7.5 s of output (chunks 0,1 closed, chunk 2 half-done)
    cmd = encode_cmd(FFMPEG, spec, work, 0)
    i = cmd.index("-f")
    subprocess.run([*cmd[:i], "-t", "7.5", *cmd[i:]], check=True, capture_output=True)
    first, complete = prepare(spec, work)
    assert first == 2 and not complete
    subprocess.run(encode_cmd(FFMPEG, spec, work, first), check=True, capture_output=True)
    assert len(chunk_files(chunk_dir(work))) == 5
    subprocess.run(join_cmd(FFMPEG, spec, work), check=True, capture_output=True)
    frames, dur = probe_counts(spec.out)
    assert frames == 13 * 25 and abs(dur - 13) < 0.2
    assert framemd5(spec.out) == framemd5(src)


def framemd5(path: Path) -> list[str]:
    out = subprocess.run([FFMPEG, "-v", "error", "-i", str(path), "-map", "0:v:0", "-f", "framemd5", "-"],
                         capture_output=True, text=True, check=True).stdout
    return [ln.rsplit(",", 1)[-1].strip() for ln in out.splitlines() if ln and not ln.startswith("#")]


def test_retry_api(tmp_path):
    from fastapi.testclient import TestClient
    from reeldeal.web.server import create_app
    data = tmp_path / "data"
    data.mkdir()
    app = create_app(data)
    with TestClient(app, base_url="http://127.0.0.1:8795") as c:
        runner = app.state.jobs
        runner.builders["test-clip"] = failing_then_ok(tmp_path, 1)
        job = runner.submit(None, "test-clip")
        wait_for(lambda: runner.get(job["id"])["state"] == "failed")
        h = {"X-ReelDeal": "1"}
        r = c.post(f"/api/jobs/{job['id']}/retry", headers=h)
        assert r.status_code == 200 and r.json()["state"] == "queued"
        wait_for(lambda: runner.get(job["id"])["state"] == "done")
        assert c.post(f"/api/jobs/{job['id']}/resume", headers=h).status_code == 409
        snap = c.get("/api/jobs").json()
        assert set(snap["lanes"]) == {"remux", "gpu", "cpu"}


def test_bad_encode_options_are_refused_at_submit(tmp_path):
    from reeldeal.scanner import Scanner  # noqa: F401  (schema)
    s = Settings(tmp_path)
    r = JobRunner(tmp_path / "t.db", s, tmp_path)
    r.preflight = lambda *a, **k: {}
    conn = db.connect(tmp_path / "t.db")
    db.upsert(conn, {"root": "X:\\", "path": "X:\\a.mkv", "display_path": "X:\\a.mkv", "size": 10**9, "mtime": 1.0,
                     "status": "ok", "probe_version": 1, "analysis_version": 1, "name": {"title": "A"}, "media": {"duration": 60.0},
                     "row": {"path": "X:\\a.mkv"}, "scanned_at": 1.0})
    fid = conn.execute("SELECT id FROM files").fetchone()[0]
    with pytest.raises(JobError) as e:
        r.submit(fid, "shrink", {"codec": "h266"})
    assert "Unknown codec" in str(e.value)
    assert r.submit(fid, "shrink", {"codec": "av1", "hardware": "cpu", "preset": "compact"})["state"] == "queued"


def test_shrink_time_follows_the_encoder(lib):
    from reeldeal.safety import estimate_seconds, expected_sizes
    media, name, analysis = lib["talladega_h264_aac51"]
    f = {"media": media, "size": media.get("size"), "analysis": analysis, "name": name, "row": {}}
    gpu = estimate_seconds("shrink", f, {"codec": "hevc", "hardware": "gpu"})
    cpu_slow = estimate_seconds("shrink", f, {"codec": "av1", "hardware": "cpu", "speed": "slow"})
    assert cpu_slow > gpu > 0
    assert expected_sizes("shrink", f, {"preset": "compact"})[1] < expected_sizes("shrink", f, {"preset": "archive"})[1]


def test_recover_waits_for_an_unreachable_drive(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "t.db")
    jid = db.job_create(conn, None, "free-fix", {})
    gone = tmp_path / "nas" / "Movies"
    j = {"original": str(gone / "Movie.mkv"), "quarantine": str(tmp_path / "nas" / "q" / "Movie.mkv"),
         "tmp": str(gone / "Movie.reeldeal-tmp.mkv"), "new_size": 3000, "new_sha256": "x",
         "original_fingerprint": {"size": 5000, "edges_sha256": "?"}, "time": 1.0}
    db.job_update(conn, jid, state="swapping", journal=j)
    r = JobRunner(tmp_path / "t.db", Settings(tmp_path), tmp_path)
    r.recover()  # the share is offline: touch nothing, don't call it failed
    got = db.job_get(conn, jid)
    assert got["state"] == "swapping" and got["stage"] == "waiting for the drive" and got["journal"]

    import reeldeal.swap as swap
    gone.mkdir(parents=True)
    monkeypatch.setattr(swap, "reconcile", lambda journal: (_ for _ in ()).throw(OSError("network name gone")))
    r._retry_swaps()  # a flaky share mid-reconcile must not crash start-up either
    assert db.job_get(conn, jid)["state"] == "swapping"

    monkeypatch.undo()
    original = gone / "Movie.mkv"
    original.write_bytes(b"O" * 5000)
    db.job_update(conn, jid, journal={**j, "original_fingerprint": fingerprint(original)})
    r._retry_swaps()  # drive is back and the original never moved: run the job again
    assert db.job_get(conn, jid)["state"] == "queued"


@needs_ffmpeg
def test_chunked_shrink_stops_early_when_it_grows(tmp_path):
    src = make_clip(tmp_path / "src.mkv")
    r = JobRunner(tmp_path / "t.db", Settings(tmp_path), tmp_path)
    r.preflight = lambda *a, **k: {}

    def build(ctx):
        spec = Chunked(src=str(src), v_index=0, video_args=["-c:v", "libx264", "-preset", "ultrafast", "-crf", "30"],
                       out=ctx.work / "out.mkv", duration=13.0, mux_maps=["-map", "1:a"], chunk_sec=3.0,
                       source_id={"size": 1}, max_bytes=1)  # any picture is "bigger than the original"
        return Plan(cmd=[], duration=13.0, chunked=spec, finish=lambda c: {"result": {}})
    r.builders["shrink"] = build
    r.start()
    try:
        j = r.submit(None, "shrink")
        wait_for(lambda: r.get(j["id"])["state"] in ("done", "failed"), 60)
        got = r.get(j["id"])
        assert got["state"] == "failed" and "Stopped early" in got["error"]
        assert got["resume"] is None and not (r.work_root() / f"job-{j['id']}").exists()  # nothing kept
    finally:
        r.stop()


@needs_ffmpeg
def test_failed_verify_keeps_no_chunks(tmp_path):
    src = make_clip(tmp_path / "src.mkv")
    r = JobRunner(tmp_path / "t.db", Settings(tmp_path), tmp_path)
    r.preflight = lambda *a, **k: {}

    def refuse(c):
        raise JobError("Verify failed, the original was not touched: the shrunk file isn't smaller.", discard_work=True)

    def build(ctx):
        spec = Chunked(src=str(src), v_index=0, video_args=["-c:v", "libx264", "-preset", "ultrafast", "-crf", "30"],
                       out=ctx.work / "out.mkv", duration=13.0, mux_maps=["-map", "1:a"], chunk_sec=3.0,
                       source_id={"size": 1})
        return Plan(cmd=[], duration=13.0, chunked=spec, finish=refuse)
    r.builders["shrink"] = build
    r.start()
    try:
        j = r.submit(None, "shrink")
        wait_for(lambda: r.get(j["id"])["state"] in ("done", "failed"), 60)
        got = r.get(j["id"])
        assert got["state"] == "failed" and got["resume"] is None
        assert not (r.work_root() / f"job-{j['id']}").exists()
    finally:
        r.stop()


@needs_ffmpeg
def test_join_in_hash_directory(tmp_path):
    from reeldeal.chunked import join_cmd

    work = tmp_path / "Joe's #1"
    folder = chunk_dir(work)
    folder.mkdir(parents=True)
    clip = folder / "c00000.mkv"
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=size=320x240",
                    "-frames:v", "1", "-c:v", "libx264", clip], check=True)
    spec = Chunked(str(clip), 0, [], work / "joined.mkv", 0.04)
    subprocess.run(join_cmd(FFMPEG, spec, work), check=True)
    assert spec.out.stat().st_size > 0


@pytest.mark.parametrize("legacy", [True, False])
def test_undo_requires_positive_identity(tmp_path, legacy):
    from reeldeal.swap import undo_swap
    original, q, tmp = _files(tmp_path)
    j = _journal(tmp_path, original, q, tmp, 3000)
    original.rename(q)
    tmp.rename(original)
    if legacy:
        del j["new_sha256"]
    else:
        original.write_bytes(b"Z" * 3000)
    with pytest.raises(JobError) as exc:
        undo_swap(j)
    assert exc.value.status == 409 and q.read_bytes() == b"O" * 5000
    assert original.read_bytes() == (b"N" if legacy else b"Z") * 3000


@pytest.mark.parametrize("completed", [True, False])
def test_recovery_rejects_same_size_substitution(tmp_path, completed):
    original, q, tmp = _files(tmp_path)
    j = _journal(tmp_path, original, q, tmp, 3000)
    if completed:
        original.rename(q)
        tmp.rename(original)
    changed = original if completed else tmp
    changed.write_bytes(b"Z" * 3000)
    conn = db.connect(tmp_path / "t.db")
    jid = db.job_create(conn, None, "free-fix", {})
    db.job_update(conn, jid, state="swapping", journal=j)
    runner = JobRunner(tmp_path / "t.db", Settings(tmp_path), tmp_path)
    runner.recover()
    job = db.job_get(conn, jid)
    assert job["state"] == "failed" and job["journal"] and not job["undo"]
    with pytest.raises(JobError):
        runner.retry(jid)
    assert changed.read_bytes() == b"Z" * 3000
    assert (q if completed else original).read_bytes() == b"O" * 5000


def test_disk_full_rolls_back(tmp_path, monkeypatch):
    import errno
    from reeldeal import swap
    original, q, tmp = _files(tmp_path)
    rename = swap.os.rename

    def fail(src, dst):
        if src == tmp:
            raise OSError(errno.ENOSPC, "disk full")
        rename(src, dst)

    monkeypatch.setattr(swap.os, "rename", fail)
    with pytest.raises(JobError):
        swap.swap_in(original, tmp, str(tmp_path), "q", q=q)
    assert original.read_bytes() == b"O" * 5000 and not q.exists() and not tmp.exists()


def test_changed_source_invalidates_chunk_key(tmp_path):
    from reeldeal.chunked import _key
    import os
    original, _, tmp = _files(tmp_path)
    before = original.stat()
    spec = Chunked(str(original), 0, [], tmp, 5, source_id=fingerprint(original))
    key = _key(spec)
    original.write_bytes(b"Y" * before.st_size)
    os.utime(original, ns=(before.st_atime_ns, before.st_mtime_ns))
    spec.source_id = fingerprint(original)
    assert _key(spec) != key

@needs_ffmpeg
def test_pause_chunk_then_resume(tmp_path, monkeypatch):
    from reeldeal import chunked
    src = make_clip(tmp_path / "src.mkv")
    r = JobRunner(tmp_path / "t.db", Settings(tmp_path), tmp_path)
    r.preflight = lambda *a, **k: {}
    original = chunked.encode_cmd

    def slow(*args):
        cmd = original(*args)
        if not args[-1]:
            cmd.insert(cmd.index("-i"), "-re")
        return cmd

    monkeypatch.setattr(chunked, "encode_cmd", slow)

    def build(ctx):
        return Plan(cmd=[], chunked=Chunked(src=str(src), v_index=0, video_args=["-c:v", "libx264", "-preset", "ultrafast"],
                    out=ctx.work / "out.mkv", duration=13.0, mux_maps=["-map", "1:a"], chunk_sec=2.0, source_id={"size": 1}))

    r.builders["shrink"] = build
    r.lane_for = lambda job: ("cpu", "gpu")
    r.start()
    try:
        jid = r.submit(None, "shrink")["id"]
        wait_for(lambda: (r.get(jid)["stage"] or "").startswith("encoding"))
        r.control({"action": "pause", "id": jid})
        wait_for(lambda: r.get(jid)["state"] == "queued", 12)
        assert r.get(jid)["attempts"] == 0
        assert len(chunk_files(chunk_dir(r.work_root() / f"job-{jid}"))) >= 2
        r.stop()
        r = JobRunner(tmp_path / "t.db", Settings(tmp_path), tmp_path)
        r.lane_for = lambda job: ("gpu", "cpu")
        r.builders["shrink"] = build

        def offline(*args):
            raise JobError("Share offline")

        r.preflight = offline
        r.start()
        assert r.get(jid)["paused"]
        r.control({"action": "resume", "id": jid})
        assert r.wait_idle(10)
        failed = r.get(jid)
        assert failed["state"] == "failed" and failed["resume"] and not failed["result"]
        assert len(chunk_files(chunk_dir(r.work_root() / f"job-{jid}"))) >= 2
        r.preflight = lambda *a, **k: {}
        r.retry(jid)
        assert r.wait_idle(25)
        assert r.get(jid)["state"] == "done"
        assert r.get(jid)["lane"] == "cpu"
    finally:
        r.stop()
