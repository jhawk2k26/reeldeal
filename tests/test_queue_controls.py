from datetime import datetime
import sys
import threading

import pytest
from fastapi.testclient import TestClient

from reeldeal.config import Settings
from reeldeal.jobs import JobRunner, Plan, queue_policy
from reeldeal.web.server import create_app


def make_runner(root):
    return JobRunner(root / "test.db", Settings(root), root)


def test_order_pause_and_limit_restart(tmp_path):
    r = make_runner(tmp_path)
    r.control({"action": "pause"})
    r.control({"action": "schedule", "max_jobs": 1})
    a, b, c = [r.submit(None, "test-clip")["id"] for _ in range(3)]
    r.control({"action": "up", "id": c})
    r.control({"action": "pause", "id": a})
    r = make_runner(tmp_path)
    seen = []
    gate = threading.Event()

    def build(ctx):
        seen.append(ctx.job["id"])
        gate.wait(5)
        return Plan(cmd=[sys.executable, "-c", "pass", "-progress", "pipe:1"])

    r.builders["test-clip"] = build
    r.start()
    try:
        snap = r.snapshot()
        assert snap["policy"]["paused"] and snap["policy"]["max_jobs"] == 1
        assert [j["id"] for j in snap["active"]] == [a, c, b]
        r.control({"action": "resume"})
        assert not r.wait_idle(.4)
        assert seen == [c]
        r.control({"action": "resume", "id": a})
        gate.set()
        assert r.wait_idle(10)
        assert seen == [c, a, b]
        assert all(j["state"] == "done" for j in r.snapshot()["recent"])
    finally:
        gate.set()
        r.stop()


@pytest.mark.parametrize("start,end,expected", [
    ("22:00", "06:00", [True, False, False, True]),
    ("06:00", "22:00", [False, True, True, False]),
])
def test_boundaries(tmp_path, start, end, expected):
    r = make_runner(tmp_path)
    r.control({"action": "schedule", "start": start, "end": end})
    with make_runner(tmp_path)._session() as conn:
        assert [not queue_policy(conn, datetime(2026, 1, 2, h))["closed"] for h in (0, 6, 21, 22)] == expected


def test_override_restart(tmp_path, monkeypatch):
    class Clock(datetime):
        day, hour = 1, 12

        @classmethod
        def now(cls):
            return cls(2026, 1, cls.day, cls.hour)

    monkeypatch.setattr("reeldeal.jobs.datetime", Clock)
    r = make_runner(tmp_path)
    r.control({"action": "schedule", "start": "20:00", "end": "04:00"})
    r.control({"action": "pause"})
    assert r.control({"action": "run-now"})["paused"]
    r = make_runner(tmp_path)
    assert r.snapshot()["policy"]["override"]
    assert r.control({"action": "use-schedule"})["closed"]
    r.control({"action": "run-now"})
    Clock.hour = 20
    assert not r.snapshot()["policy"]["override"]
    assert r.snapshot()["policy"]["paused"]
    Clock.day, Clock.hour = 2, 12
    r.builders["test-clip"] = lambda ctx: Plan(cmd=[sys.executable, "-c", "pass", "-progress", "pipe:1"])
    jid = r.submit(None, "test-clip")["id"]
    r.start()
    try:
        r.control({"action": "resume"})
        assert not r.wait_idle(.3)
        assert r.get(jid)["state"] == "queued"
        r.control({"action": "run-now"})
        assert r.wait_idle(10)
        assert r.get(jid)["state"] == "done"
    finally:
        r.stop()


def test_invalid_controls(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8795") as client:
        for body in ({"start": "24:00", "end": "12:00"}, {"start": "00:00", "end": "00:00"},
                     {"max_jobs": 0}, {"max_jobs": True}):
            assert client.post("/api/jobs/control", headers={"X-ReelDeal": "1"},
                               json={"action": "schedule", **body}).status_code == 400


def test_history_never_reuses_work_directory(tmp_path):
    r = make_runner(tmp_path)
    first = r.submit(None, "test-clip")["id"]
    r.cancel(first)
    assert r.clear_history() == 1
    assert make_runner(tmp_path).submit(None, "test-clip")["id"] > first
