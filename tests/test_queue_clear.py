"""Refusals are marked as such, and Clear history forgets failed/skipped/cancelled/undone jobs only."""

import json
import sys
import time

import pytest
from fastapi.testclient import TestClient

from reeldeal import db
from reeldeal.analysis.devices import EXAMPLE_SETUPS
from reeldeal.config import Settings
from reeldeal.jobs import JobError, JobRunner, Plan
from reeldeal.web.server import create_app

H = {"X-ReelDeal": "1"}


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


def test_refusal_before_ffmpeg_is_flagged(runner):
    def refuse(ctx):
        raise JobError("There's no free fix for that video.")
    runner.builders["free-fix"] = refuse
    job = runner.submit(None, "free-fix")
    wait_for(lambda: runner.get(job["id"])["state"] == "failed")
    j = runner.get(job["id"])
    assert j["result"] == {"refused": True} and j["attempts"] == 1
    assert "no free fix" in j["error"]


def test_ffmpeg_failure_is_not_a_refusal(runner, monkeypatch):
    monkeypatch.setattr("reeldeal.jobs.RETRY_BACKOFF", (0.05, 0.05))
    runner.builders["test-clip"] = lambda ctx: Plan(cmd=[sys.executable, "-c", "import sys; sys.exit(1)"])
    job = runner.submit(None, "test-clip")
    wait_for(lambda: runner.get(job["id"])["state"] == "failed")
    assert not (runner.get(job["id"]).get("result") or {}).get("refused")


def test_retryable_refusal_is_not_flagged(runner, monkeypatch):
    monkeypatch.setattr("reeldeal.jobs.RETRY_BACKOFF", (0.05, 0.05))
    def flaky(ctx):
        raise JobError("NAS went away.", retryable=True)
    runner.builders["free-fix"] = flaky
    job = runner.submit(None, "free-fix")
    wait_for(lambda: runner.get(job["id"])["state"] == "failed")
    assert not (runner.get(job["id"]).get("result") or {}).get("refused")


def _seed(conn, state, **extra):
    jid = db.job_create(conn, None, "free-fix", None)
    db.job_update(conn, jid, state=state, **extra)
    return jid


def test_clear_history_keeps_done_active_and_journaled(tmp_path):
    s = Settings(tmp_path)
    r = JobRunner(tmp_path / "t.db", s, tmp_path)  # not started: seeded rows stay as they are
    conn = db.connect(tmp_path / "t.db", init=False)
    try:
        gone = [_seed(conn, "failed", result={"refused": True}), _seed(conn, "failed"),
                _seed(conn, "cancelled"), _seed(conn, "undone")]
        kept = [_seed(conn, "done", undo={"x": 1}), _seed(conn, "queued"), _seed(conn, "running"),
                _seed(conn, "swapping", journal={"step": 1}), _seed(conn, "failed", journal={"step": 2})]
        (r.work_root() / f"job-{gone[1]}").mkdir()
        assert r.clear_history() == len(gone)
        for jid in gone:
            assert db.job_get(conn, jid) is None
        for jid in kept:
            assert db.job_get(conn, jid) is not None
        assert not (r.work_root() / f"job-{gone[1]}").exists()
        assert r.clear_history() == 0
    finally:
        conn.close()


def test_clear_endpoint(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "settings.json").write_text(json.dumps({"scan": {"min_size_mb": 0}, "setups": EXAMPLE_SETUPS}), encoding="utf-8")
    app = create_app(data)
    with TestClient(app, base_url="http://127.0.0.1:8795") as c:
        conn = db.connect(data / "library.db", init=False)
        try:
            failed, done = _seed(conn, "failed"), _seed(conn, "done")
        finally:
            conn.close()
        assert c.post("/api/jobs/clear").status_code == 403  # the header guard
        resp = c.post("/api/jobs/clear", headers=H)
        assert resp.status_code == 200 and resp.json() == {"cleared": 1}
        ids = [j["id"] for j in c.get("/api/jobs").json()["recent"]]
        assert done in ids and failed not in ids
