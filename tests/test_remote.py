"""Phase 3: the worker service and the hub's side of it (remote.py), with a fake ffmpeg (no GPU, no NAS)."""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from reeldeal import remote, worker
from reeldeal.config import Settings

TOKEN = "a" * 64
FAKE = r'''
import json, os, sys, time
args = sys.argv[1:]
if "--sleep" in args:
    open(os.path.join(os.getcwd(), "pid.txt"), "w").write(str(os.getpid()))
    time.sleep(60)
print(json.dumps({"argv": args, "cwd": os.getcwd()}), flush=True)
print("some stderr", file=sys.stderr, flush=True)
sys.exit(3)
'''


# ---------------------------------------------------------------- paths
def test_share_of_and_translation():
    shares = {"//192.168.0.88/plex2026": "/media/plex2026"}
    assert remote.share_of("\\\\192.168.0.88\\Plex2026\\Movies\\A.mkv") == "//192.168.0.88/plex2026"
    assert remote.share_of("\\\\?\\UNC\\192.168.0.88\\Plex2026\\Movies\\A.mkv") == "//192.168.0.88/plex2026"
    assert remote.share_of("P:\\Movies\\A.mkv") is None
    assert remote.share_of("/home/x") is None
    assert remote.to_worker_path("\\\\192.168.0.88\\PLEX2026\\Movies\\A b.mkv", shares) == "/media/plex2026/Movies/A b.mkv"
    assert remote.to_worker_path("\\\\?\\UNC\\192.168.0.88\\Plex2026\\M\\x.mkv", shares) == "/media/plex2026/M/x.mkv"
    assert remote.to_worker_path("\\\\192.168.0.88\\Plex2026", shares) == "/media/plex2026"
    assert remote.to_worker_path("\\\\192.168.0.88\\Other\\x.mkv", shares) is None
    argv = remote.translate_argv(["C:\\tools\\ffmpeg\\bin\\ffmpeg.exe", "-i", "\\\\192.168.0.88\\Plex2026\\a.mkv",
                                  "-c:v", "hevc_nvenc", "c%05d.mkv", "\\\\other\\share\\x"], shares)
    assert argv == ["ffmpeg", "-i", "/media/plex2026/a.mkv", "-c:v", "hevc_nvenc", "c%05d.mkv", "\\\\other\\share\\x"]
    assert remote.translate_argv(["/usr/bin/ffprobe"], shares) == ["ffprobe"]
    assert worker.parse_shares("//192.168.0.88/Plex2026=/media/plex2026; bad ;//h/s=/x/") == \
        {"//192.168.0.88/plex2026": "/media/plex2026", "//h/s": "/x"}


def test_lane_names():
    assert remote.is_remote("ubai:gpu") and not remote.is_remote("gpu") and not remote.is_remote(None)
    assert remote.lane_kind("ubai:cpu") == "cpu" and remote.lane_worker("ubai:cpu") == "ubai"
    from reeldeal.encoders import Options
    o = Options.parse({"hardware": "hybrid"})
    assert o.encoder("ubai:cpu").lane == "cpu" and o.encoder("ubai:gpu").lane == "gpu"


# ---------------------------------------------------------------- routing
def _remotes(tmp_path, mode="fallback", online=True, encoders=("hevc_nvenc", "libx265"), lanes=None):
    s = Settings(tmp_path)
    s.data["workers"] = [{"name": "ubai", "url": "http://127.0.0.1:1", "token": TOKEN,
                          "lanes": lanes or {"gpu": 1, "cpu": 1}}]
    s.data["jobs"]["local_encodes"] = mode
    rs = remote.Remotes(s)
    r = rs.get("ubai")
    r.online = online
    r.info = {"encoders": list(encoders), "shares": {"//nas/media": {"path": "/m", "mounted": True}}}
    return rs


def enc(kind):
    return {"gpu": "hevc_nvenc", "cpu": "libx265"}[kind]


def test_route_prefers_worker_then_falls_back(tmp_path):
    p = "\\\\nas\\media\\Movies\\a.mkv"
    rs = _remotes(tmp_path)
    assert rs.route({"params": {}}, ("gpu",), p, enc) == ("ubai:gpu",)
    assert rs.route({"params": {}}, ("gpu", "cpu"), p, enc) == ("ubai:gpu", "ubai:cpu")
    assert rs.route({"params": {}}, ("gpu",), "\\\\nas\\other\\a.mkv", enc) == ("gpu",)  # worker lacks that share
    assert rs.route({"params": {}}, ("gpu",), "P:\\a.mkv", enc) == ("gpu",)
    assert rs.route({"params": {"worker": "local"}}, ("gpu",), p, enc) == ("gpu",)
    rs.get("ubai").online = False
    assert rs.route({"params": {}}, ("gpu",), p, enc) == ("gpu",)
    assert rs.route({"params": {"worker": "ubai"}}, ("gpu",), p, enc) == ()  # pinned: wait for it


def test_route_modes_and_encoders(tmp_path):
    p = "\\\\nas\\media\\a.mkv"
    assert _remotes(tmp_path, "also").route({}, ("gpu",), p, enc) == ("ubai:gpu", "gpu")
    assert _remotes(tmp_path, "never", online=False).route({}, ("gpu",), p, enc) == ()
    # an RTX 30 lists av1_nvenc but can't run it: the worker only reports what really works
    rs = _remotes(tmp_path, encoders=("hevc_nvenc",))
    assert rs.route({}, ("gpu",), p, lambda k: "av1_nvenc") == ("gpu",)
    assert _remotes(tmp_path, lanes={"gpu": 1, "cpu": 0}).route({}, ("cpu",), p, enc) == ("cpu",)


# ---------------------------------------------------------------- a real worker on localhost
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live(tmp_path):
    uvicorn = pytest.importorskip("uvicorn")
    share = tmp_path / "share"
    share.mkdir()
    cfg = tmp_path / "worker.json"
    cfg.write_text(json.dumps({"name": "testbox", "token": TOKEN}))
    fake = tmp_path / "fake_ffmpeg.py"
    fake.write_text(FAKE)
    w = worker.Worker(config_path=cfg, env={"REELDEAL_SHARES": f"//nas/media={share.as_posix()}"})
    w._info = {"worker": 1, "encoders": ["hevc_nvenc"]}  # skip probing real hardware
    w.binary = lambda argv0: [sys.executable, str(fake)] if "ffmpeg" in argv0 else None
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(worker.create_app(w), host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    r = remote.Remote({"name": "testbox", "url": f"http://127.0.0.1:{port}", "token": TOKEN})
    assert r.check(), r.error
    yield w, r, share
    server.should_exit = True
    t.join(5)


def test_worker_runs_translated_command(live):
    w, r, share = live
    assert r.info["name"] == "testbox" and r.shares == {"//nas/media": share.as_posix()}
    (share / "job-1").mkdir()
    p = r.popen(["C:\\ff\\ffmpeg.exe", "-i", "\\\\NAS\\Media\\Movies\\a.mkv"], "\\\\nas\\media\\job-1")
    out = [ln for ln in p.stdout]
    err = [ln for ln in p.stderr]
    assert p.wait() == 3
    got = json.loads(out[0])
    assert got["argv"] == ["-i", f"{share.as_posix()}/Movies/a.mkv"]
    assert Path(got["cwd"]).resolve() == (share / "job-1").resolve()
    assert err == ["some stderr\n"]


def test_worker_refusals(live):
    w, r, share = live
    with pytest.raises(OSError):
        r.popen(["ffmpeg"], "\\\\nas\\elsewhere\\job-1")  # the hub can't even name it for the worker
    bad = remote.Remote({**r.cfg, "token": "b" * 64})
    assert not bad.check() and "wrong token" in bad.error
    import urllib.request
    with urllib.request.urlopen(r.url + "/health", timeout=5) as resp:  # no token needed
        assert json.loads(resp.read())["ok"] is True
    p = remote.RemoteProc(r, ["bash", "-c", "id"], share.as_posix(), None)  # only ffmpeg/ffprobe may run
    assert p.wait(10) == -2 and "Lost contact" not in "".join(p.stderr)
    p = remote.RemoteProc(r, ["ffmpeg"], "/etc", None)  # cwd outside every share
    assert p.wait(10) == -2


def _gone(pid: int) -> bool:
    import os
    try:
        os.kill(pid, 0)
    except OSError:
        return True
    return False


@pytest.mark.skipif(sys.platform == "win32", reason="checks the process with os.kill(pid, 0)")
@pytest.mark.parametrize("how", ["kill", "hang_up"])
def test_kill_and_hang_up_stop_the_process(live, how):
    w, r, share = live
    (share / "job-2").mkdir()
    p = r.popen(["ffmpeg", "--sleep"], "\\\\nas\\media\\job-2")
    pid_file = share / "job-2" / "pid.txt"
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text():
            break
        time.sleep(0.05)
    pid = int(pid_file.read_text())
    if how == "kill":
        from reeldeal.jobs import kill_tree
        kill_tree(p)
        assert p.returncode == -9
    else:
        p._resp.close()  # the hub vanished
    for _ in range(100):
        if _gone(pid) and not w.runs:
            break
        time.sleep(0.05)
    assert _gone(pid) and not w.runs


def test_worker_vanishing_mid_run_fails_cleanly():
    """A worker that drops the connection (crash, reboot, network): nonzero exit, a plain-English reason,
    and the worker is marked offline so no new work goes there until a health check says otherwise."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        c, _ = srv.accept()
        c.recv(65536)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson\r\nTransfer-Encoding: chunked\r\n\r\n")
        line = b'{"e": "frame= 10"}\n'
        c.sendall(f"{len(line):x}\r\n".encode() + line + b"\r\n")
        time.sleep(0.2)
        c.close()

    threading.Thread(target=serve, daemon=True).start()
    r = remote.Remote({"name": "ubai", "url": f"http://127.0.0.1:{port}", "token": TOKEN})
    r.online = True
    p = remote.RemoteProc(r, ["ffmpeg"], "/x", None)
    err = "".join(p.stderr)
    assert p.wait(10) == -2
    assert "frame= 10" in err and "Lost contact with ubai" in err and "original was not touched" in err
    assert r.online is False
    srv.close()


def test_same_share_rename(tmp_path):
    from reeldeal.swap import same_share
    assert same_share(Path("\\\\nas\\media\\.reeldeal-work\\job-1\\out.mkv"), Path("\\\\NAS\\Media\\Movies\\a.mkv"))
    assert not same_share(Path("C:\\work\\out.mkv"), Path("\\\\nas\\media\\a.mkv"))
    assert not same_share(Path("\\\\nas\\other\\out.mkv"), Path("\\\\nas\\media\\a.mkv"))
