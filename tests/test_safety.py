"""Phase 2.2: the checks that run before any job touches a video."""

import os
import time

import pytest

from reeldeal import db
from reeldeal.config import Settings
from reeldeal.jobs import JobError, JobRunner
from reeldeal.safety import expected_sizes, preflight

GiB = 1024 ** 3


def video(tmp_path, name="Movie (2020).mkv", size=10_000, status="ok", **extra):
    p = tmp_path / "share" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\0" * size)
    st = p.stat()
    return {"path": str(p), "size": st.st_size, "mtime": st.st_mtime, "status": status,
            "media": {"duration": 7200.0, "bitrate": 20e6}, **extra}


def plenty(_path):
    return 10_000 * GiB


def test_expected_sizes():
    f = {"size": 20 * GiB, "media": {"duration": 7200.0, "bitrate": 20e6},
         "analysis": {"estimate": {"est_size": 8 * GiB, "est_size_high": 11 * GiB}}}
    assert expected_sizes("free-fix", f) == (20 * GiB, 20 * GiB)
    work, share = expected_sizes("add-dd", f)
    assert work == share == 20 * GiB + 640_000 * 7200 // 8  # + a 640k DD track for 2 hours (~550 MB)
    assert expected_sizes("test-clip", f) == (int(20e6 * 60 / 8),) * 2
    assert expected_sizes("sample", f)[1] == 0  # samples never land on the share
    # work folder: chunks + the joined file (2x the pessimistic end); share: only a smaller file ever lands there
    assert expected_sizes("shrink", f) == (22 * GiB, 11 * GiB)
    f["analysis"]["estimate"]["est_size_high"] = 30 * GiB
    assert expected_sizes("shrink", f) == (60 * GiB, 20 * GiB)  # an encode that grows still needs its room


def test_refuses_a_shrink_the_estimate_says_grows(monkeypatch):
    import reeldeal.analysis.estimate as est
    from reeldeal.safety import check_worth_shrinking
    f = {"size": 2 * GiB, "media": {"duration": 7200.0}}
    monkeypatch.setattr(est, "estimate_for", lambda *a, **k: {"est_bytes": 3 * GiB})
    with pytest.raises(JobError) as e:
        check_worth_shrinking(f, {})
    assert e.value.status == 409 and "won't save anything" in str(e.value)
    check_worth_shrinking(f, {"override": True})  # override: your call
    check_worth_shrinking(f, {"cq": 30})  # a hand-picked CQ
    check_worth_shrinking(f, {}, [{"passed": 1, "preset": "excellent", "projected_size": 1 * GiB}])  # a sample says yes
    with pytest.raises(JobError):
        check_worth_shrinking(f, {}, [{"passed": 1, "preset": "good", "projected_size": 1 * GiB}])  # other preset
    monkeypatch.setattr(est, "estimate_for", lambda *a, **k: {"est_bytes": 1 * GiB})
    check_worth_shrinking(f, {})


@pytest.mark.parametrize("status,words", [("broken", "broken"), ("incomplete", "still downloading"), ("unreadable", "Rescan")])
def test_refuses_bad_status(tmp_path, status, words):
    with pytest.raises(JobError) as e:
        preflight("free-fix", video(tmp_path, status=status), tmp_path / "work", free=plenty)
    assert words in str(e.value) and e.value.status == 409


def test_changed_or_missing_since_scan(tmp_path):
    f = video(tmp_path)
    assert preflight("free-fix", f, tmp_path / "work", free=plenty)["work_need"] == int(10_000 * 1.2)
    with open(f["path"], "ab") as fh:
        fh.write(b"more")
    with pytest.raises(JobError, match="changed since the last scan"):
        preflight("free-fix", f, tmp_path / "work", free=plenty)
    f = video(tmp_path, name="B.mkv")
    os.utime(f["path"], (time.time(), f["mtime"] + 60))  # same size, re-saved
    with pytest.raises(JobError, match="Rescan first"):
        preflight("add-dd", f, tmp_path / "work", free=plenty)
    f = video(tmp_path, name="C.mkv")
    os.remove(f["path"])
    with pytest.raises(JobError, match="can't find"):
        preflight("free-fix", f, tmp_path / "work", free=plenty)


def test_disk_space(tmp_path):
    f = video(tmp_path, size=100_000)
    work, share = tmp_path / "work", tmp_path / "share"

    def free_map(work_free, share_free):
        return lambda p: work_free if str(p).startswith(str(work)) or p == tmp_path else share_free

    # work folder: needs 1.2x; exactly enough passes, one byte less refuses
    assert preflight("free-fix", f, work, free=free_map(120_000, 10 ** 9))["work_free"] == 120_000
    with pytest.raises(JobError) as e:
        preflight("free-fix", f, work, free=free_map(119_999, 10 ** 9))
    assert "work folder" in str(e.value) and e.value.status == 507
    # the video's own drive: needs 1.1x
    preflight("free-fix", f, work, free=free_map(10 ** 9, 110_000))
    with pytest.raises(JobError, match="drive that holds this video"):
        preflight("free-fix", f, work, free=free_map(10 ** 9, 109_999))
    # a sample never writes to the share, so a full share doesn't block it
    preflight("sample", f, work, free=free_map(10 ** 9, 0))


def test_real_disk_usage_with_missing_work_dir(tmp_path):
    f = video(tmp_path)
    got = preflight("free-fix", f, tmp_path / "not" / "made" / "yet")  # walks up to a folder that exists
    assert got["work_free"] > 0 and got["share_free"] > 0


def test_runner_checks_at_submit_and_at_start(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    f = video(tmp_path, status="broken")
    db.upsert(conn, {"root": str(tmp_path / "share"), "path": f["path"], "display_path": f["path"], "size": f["size"],
                     "mtime": f["mtime"], "status": "broken", "probe_version": 1, "analysis_version": 1,
                     "row": {"status": "broken"}, "scanned_at": time.time()})
    fid = conn.execute("SELECT id FROM files").fetchone()[0]
    r = JobRunner(tmp_path / "t.db", Settings(tmp_path), tmp_path)
    r.prechecks = {}  # this row has no media; here we test the status/unchanged checks, not the free-fix rules
    with pytest.raises(JobError, match="broken"):
        r.submit(fid, "free-fix")
    assert db.jobs_active(conn) == []  # refused jobs aren't queued

    # fine when queued, changed by the time it starts -> fails with the plain message, nothing runs
    with db._write_lock:
        conn.execute("UPDATE files SET status='ok' WHERE id=?", (fid,))
        conn.commit()
    job = r.submit(fid, "free-fix")
    with open(f["path"], "ab") as fh:
        fh.write(b"x")
    r.start()
    try:
        end = time.time() + 20
        while time.time() < end and r.get(job["id"])["state"] not in ("failed", "done"):
            time.sleep(0.05)
        j = r.get(job["id"])
        assert j["state"] == "failed" and "changed since the last scan" in j["error"]
    finally:
        r.stop()
