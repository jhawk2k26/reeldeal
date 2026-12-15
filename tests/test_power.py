"""4.1 GPU power profiles + gentler CPU encodes. nvidia-smi and the elevated helper are always faked here:
these tests never change a real GPU's power limit (and never show a UAC prompt)."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from reeldeal import config, power
from reeldeal.web.server import create_app

H = {"X-ReelDeal": "1"}
ASTRAL = "0, NVIDIA GeForce RTX 5080, 450.00, 360.00, 250.00, 450.00\n"


class FakeGPU:
    """Stands in for nvidia-smi (query) and the elevated setter. `limit` is the card's live limit."""

    def __init__(self, limit=450.0, default=360.0, lo=250.0, hi=450.0, extra_gpus=0, ok=True):
        self.limit, self.default, self.lo, self.hi = limit, default, lo, hi
        self.extra, self.ok = extra_gpus, ok
        self.sets: list[int] = []

    def run(self, args, timeout=15):
        assert args[0] == "nvidia-smi" and "-pl" not in args, "only read-only queries go through run()"
        rows = [f"{i}, Card {i}, {self.limit:.2f}, {self.default:.2f}, {self.lo:.2f}, {self.hi:.2f}" for i in range(1 + self.extra)]
        return 0, "\n".join(rows) + "\n"

    def setter(self, watts, index):
        assert index == 0
        self.sets.append(watts)
        if not self.ok:
            return False, "The Windows admin prompt was declined, so the power limit wasn't changed."
        self.limit = float(watts)
        return True, ""


@pytest.fixture(autouse=True)
def _never_real(monkeypatch):
    """Belt and braces: anything that reaches the real setter fails the test instead of prompting."""
    def boom(*a, **k):
        raise AssertionError("tried to change a real GPU power limit")
    monkeypatch.setattr(power, "set_limit", boom)


def make(tmp_path, gpu, profile="balanced", grace=0.05):
    s = config.Settings(tmp_path)
    s.data["power"] = {"profile": profile}
    return power.PowerManager(s, tmp_path, run=gpu.run, setter=gpu.setter, grace=grace)


def wait_for(cond, t=3.0):
    end = time.time() + t
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


# ------------------------------------------------------------------ math + parsing
def test_parse_and_profile_math():
    g = power.parse_query(ASTRAL)
    assert g == {"index": 0, "name": "NVIDIA GeForce RTX 5080", "limit": 450.0, "default": 360.0, "min": 250.0,
                 "max": 450.0, "count": 1}
    assert power.profile_watts(g) == {"off": None, "quiet": 252, "balanced": 306, "stock": 360, "max": 450}
    # clamped into [min, max]: a card whose minimum is above 70% of default
    g2 = {**g, "min": 300.0}
    assert power.profile_watts(g2)["quiet"] == 300
    assert power.profile_watts(None) == {k: None for k in power.PROFILE_KEYS}


def test_parse_multi_gpu_and_junk():
    g = power.parse_query(ASTRAL + "1, NVIDIA GeForce RTX 3060, 170.00, 170.00, 100.00, 170.00\n")
    assert g["name"] == "NVIDIA GeForce RTX 5080" and g["count"] == 2
    assert power.parse_query("0, Some GPU, [N/A], [N/A], [N/A], [N/A]") is None
    assert power.parse_query("") is None
    assert power.query(lambda a, timeout=15: (-1, "not found")) is None


# ------------------------------------------------------------------ apply / restore
def test_apply_then_restore_previous_limit_not_default(tmp_path):
    gpu = FakeGPU(limit=450)
    pm = make(tmp_path, gpu)
    pm.apply()
    assert gpu.limit == 306 and gpu.sets == [306]
    rec = json.loads((tmp_path / power.RESTORE_FILE).read_text())
    assert rec["original"] == 450 and rec["applied"] == 306
    pm.apply()  # already there: no second prompt
    assert gpu.sets == [306]
    pm.restore()
    assert gpu.limit == 450 and gpu.sets == [306, 450]  # 450 (what John had), not the 360 default
    assert not (tmp_path / power.RESTORE_FILE).exists()


def test_profile_switch_keeps_first_original(tmp_path):
    gpu = FakeGPU(limit=450)
    pm = make(tmp_path, gpu)
    pm.apply()
    pm.settings.data["power"]["profile"] = "quiet"
    pm.apply()
    assert gpu.limit == 252 and pm.pending()["original"] == 450
    pm.restore()
    assert gpu.limit == 450


def test_user_changed_it_outside_reeldeal(tmp_path):
    gpu = FakeGPU(limit=450)
    pm = make(tmp_path, gpu)
    pm.apply()
    gpu.limit = 400.0  # e.g. MSI Afterburner / Armoury Crate meanwhile
    pm.restore()
    assert gpu.limit == 400 and gpu.sets == [306]  # left alone
    assert pm.pending() is None


def test_external_change_becomes_new_original(tmp_path):
    gpu = FakeGPU(limit=450)
    pm = make(tmp_path, gpu)
    pm.apply()
    gpu.limit = 400.0
    pm.apply()  # next GPU job: theirs is now the limit to come back to
    assert gpu.limit == 306 and pm.pending()["original"] == 400
    pm.restore()
    assert gpu.limit == 400


def test_off_never_touches(tmp_path):
    gpu = FakeGPU(limit=450)
    pm = make(tmp_path, gpu, profile="off")
    pm.apply()
    pm.restore()
    assert gpu.sets == [] and pm.pending() is None


def test_declined_prompt_keeps_nothing(tmp_path):
    gpu = FakeGPU(limit=450, ok=False)
    pm = make(tmp_path, gpu)
    pm.apply()
    assert gpu.limit == 450 and pm.pending() is None and "declined" in pm.last_error


def test_failed_restore_keeps_record_for_later(tmp_path):
    gpu = FakeGPU(limit=450)
    pm = make(tmp_path, gpu)
    pm.apply()
    gpu.ok = False
    pm.restore()
    assert pm.pending() is not None and pm.last_error
    gpu.ok = True
    pm.recover()
    assert gpu.limit == 450 and pm.pending() is None


def test_crash_recovery_file(tmp_path):
    (tmp_path / power.RESTORE_FILE).write_text(json.dumps({"index": 0, "original": 450, "applied": 306}))
    gpu = FakeGPU(limit=306)
    pm = make(tmp_path, gpu, profile="off")  # restore happens whatever the profile is now
    pm.recover()
    assert gpu.limit == 450 and not (tmp_path / power.RESTORE_FILE).exists()


def test_crash_recovery_respects_external_change(tmp_path):
    (tmp_path / power.RESTORE_FILE).write_text(json.dumps({"index": 0, "original": 450, "applied": 306}))
    gpu = FakeGPU(limit=360)  # rebooted since: the driver came back at its default
    pm = make(tmp_path, gpu)
    pm.recover()
    assert gpu.sets == [] and gpu.limit == 360 and pm.pending() is None


def test_corrupt_restore_file_is_ignored(tmp_path):
    (tmp_path / power.RESTORE_FILE).write_text("{not json")
    gpu = FakeGPU()
    pm = make(tmp_path, gpu)
    pm.recover()
    assert gpu.sets == []


def test_no_gpu(tmp_path):
    pm = make(tmp_path, FakeGPU())
    pm.run = lambda a, timeout=15: (-1, "nvidia-smi not found")
    pm.apply()
    assert pm.pending() is None and "No NVIDIA GPU" in pm.last_error
    assert pm.status()["available"] is False


def test_multi_gpu_only_touches_index_0(tmp_path):
    gpu = FakeGPU(limit=450, extra_gpus=2)
    pm = make(tmp_path, gpu)
    pm.apply()
    assert gpu.sets == [306] and pm.status()["gpu"]["count"] == 3


# ------------------------------------------------------------------ job hook (queue start / idle / exit)
def test_job_hook_applies_on_gpu_start_and_restores_when_idle(tmp_path):
    gpu = FakeGPU(limit=450)
    pm = make(tmp_path, gpu)
    pm.on_job(1, {"state": "running", "lane": "remux"})
    pm.on_job(2, {"state": "running", "lane": "cpu"})
    time.sleep(0.1)
    assert gpu.sets == []  # only GPU-lane jobs count
    pm.on_job(3, {"state": "running", "lane": "gpu"})
    assert wait_for(lambda: gpu.limit == 306)
    pm.on_job(4, {"state": "running", "lane": "gpu"})
    pm.on_job(3, {"state": "done", "lane": "gpu"})
    time.sleep(0.15)
    assert gpu.limit == 306  # job 4 still running
    pm.on_job(4, {"state": "failed", "lane": "gpu"})
    pm.on_job(5, {"state": "running", "lane": "gpu"})  # next queued job straight away: no restore in between
    time.sleep(0.15)
    assert gpu.sets == [306]
    pm.on_job(5, {"state": "done", "lane": "gpu"})
    assert wait_for(lambda: gpu.limit == 450)
    assert gpu.sets == [306, 450]


def test_shutdown_restores_now(tmp_path):
    gpu = FakeGPU(limit=450)
    pm = make(tmp_path, gpu, grace=60)
    pm.on_job(1, {"state": "running", "lane": "gpu"})
    assert wait_for(lambda: gpu.limit == 306)
    pm.shutdown()
    assert gpu.limit == 450 and pm.pending() is None


# ------------------------------------------------------------------ API
def _app(tmp_path, monkeypatch, gpu):
    monkeypatch.setattr(power, "_run", gpu.run)
    data = tmp_path / "data"
    data.mkdir()
    return data


def test_api_get_and_put(tmp_path, monkeypatch):
    gpu = FakeGPU(limit=450)
    data = _app(tmp_path, monkeypatch, gpu)
    app = create_app(data)
    app.state.power.run, app.state.power.setter = gpu.run, gpu.setter
    with TestClient(app, base_url="http://127.0.0.1:8795") as c:
        r = c.get("/api/power").json()
        assert r["available"] and r["profile"] == "off" and r["restore_pending"] is False
        assert {p["key"]: p["watts"] for p in r["profiles"]} == {"off": None, "quiet": 252, "balanced": 306,
                                                                  "stock": 360, "max": 450}
        assert r["gpu"]["limit"] == 450
        r = c.put("/api/power", json={"profile": "quiet"}, headers=H)
        assert r.status_code == 200 and r.json()["profile"] == "quiet"
        assert json.loads((data / "settings.json").read_text())["power"]["profile"] == "quiet"
        assert gpu.sets == []  # choosing alone changes nothing: it applies when a GPU job starts
        assert c.put("/api/power", json={"profile": "turbo"}, headers=H).status_code == 400


def test_api_restore_pending_and_exit_restore(tmp_path, monkeypatch):
    gpu = FakeGPU(limit=306)
    data = _app(tmp_path, monkeypatch, gpu)
    (data / power.RESTORE_FILE).write_text(json.dumps({"index": 0, "original": 450, "applied": 306}))
    monkeypatch.setattr(power.PowerManager, "recover", lambda self: None)  # keep it pending for the check
    app = create_app(data)
    app.state.power.run, app.state.power.setter = gpu.run, gpu.setter
    with TestClient(app, base_url="http://127.0.0.1:8795") as c:
        r = c.get("/api/power").json()
        assert r["restore_pending"] and r["restore_to"] == 450 and r["applied"] == 306
    assert gpu.limit == 450  # app exit put it back


# ------------------------------------------------------------------ CPU lane
def test_tune_child_only_cpu_lane(monkeypatch):
    calls = []
    monkeypatch.setattr(power, "p_cores", lambda: calls.append("p") or None)
    power.tune_child(object(), "gpu")
    power.tune_child(None, "cpu")
    assert calls == []
    power.tune_child(object(), "cpu")  # no _handle / pid: must not raise
    assert calls == ["p"]


def test_tune_child_real_process():
    import subprocess
    import sys
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        power.tune_child(p, "cpu")
        if sys.platform == "win32":
            import ctypes
            k32 = ctypes.WinDLL("kernel32")
            k32.GetPriorityClass.restype = ctypes.c_uint32
            assert k32.GetPriorityClass(ctypes.c_void_p(int(p._handle))) == power.BELOW_NORMAL_PRIORITY_CLASS
        else:
            import os
            assert os.getpriority(os.PRIO_PROCESS, p.pid) >= 10
    finally:
        p.kill()
        p.wait()


def test_p_cores_shape():
    pc = power.p_cores()
    assert pc is None or (pc and all(isinstance(i, int) and i >= 0 for i in pc))
