"""The hub's side of other computers ("workers", see worker.py): which are online, which jobs they may take,
and a Popen look-alike so jobs.py runs ffmpeg on a worker with the same code it uses locally.

settings.json:
  "workers": [{"name": "ubai", "url": "http://100.104.54.4:8796", "token": "<64 hex>", "enabled": true,
               "lanes": {"gpu": 1, "cpu": 0}}]
  "jobs": {"local_encodes": "fallback"}   # fallback: this PC encodes only when no worker can take the job
                                          # also: this PC and the workers share the queue; never: workers only

A worker lane is named "<worker>:<kind>" (e.g. "ubai:gpu"). A job pinned with params {"worker": "ubai"} runs
only there (it waits while ubai is offline); {"worker": "local"} runs only on this PC.

Work folders: a job on a worker keeps its work folder on the video's own share (<source>/.reeldeal-work/job-N),
which both sides can reach, so chunk resume, verify and the safe swap run unchanged on the hub.

Add a worker (the token never appears on screen):
  python -m reeldeal.remote add ubai http://100.104.54.4:8796 --push-ssh ubai
  python -m reeldeal.remote list | remove <name>
"""

from __future__ import annotations

import json
import queue
import secrets
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path, PureWindowsPath

from .worker import norm_share

HEALTH_EVERY = 20       # seconds between checks of each worker
READ_TIMEOUT = 45       # no line (the worker sends a heartbeat every 10 s) for this long = the worker is gone
WORK_DIR_NAME = ".reeldeal-work"
LOCAL_MODES = ("fallback", "also", "never")


def is_remote(lane: str | None) -> bool:
    return bool(lane) and ":" in lane


def lane_kind(lane: str | None) -> str | None:
    return lane.rsplit(":", 1)[-1] if lane else None


def lane_worker(lane: str | None) -> str | None:
    return lane.rsplit(":", 1)[0] if is_remote(lane) else None


def share_of(path: str) -> str | None:
    """'\\\\192.168.0.88\\Plex2026\\Movies\\x.mkv' -> '//192.168.0.88/plex2026'. None for a local drive path."""
    n = norm_share(path)
    parts = n.split("/")
    if not n.startswith("//") or len(parts) < 4 or not parts[2] or not parts[3]:
        return None
    return "/".join(parts[:4])


def to_worker_path(path: str, shares: dict[str, str]) -> str | None:
    """A hub path on a share -> the same file as the worker sees it, or None if the worker lacks that share."""
    sh = share_of(path)
    if sh is None or sh not in shares:
        return None
    rest = path.replace("\\", "/")
    if rest.lower().startswith("//?/unc/"):
        rest = "//" + rest[8:]
    rest = rest[len(sh):].lstrip("/")
    root = shares[sh].rstrip("/")
    return f"{root}/{rest}" if rest else root


def translate_argv(argv: list[str], shares: dict[str, str]) -> list[str]:
    out = [Path(PureWindowsPath(argv[0]).name).stem.lower() or argv[0]]
    for a in argv[1:]:
        t = to_worker_path(a, shares) if (a.startswith("\\\\") or a.startswith("//")) else None
        out.append(t if t is not None else a)
    return out


# ---------------------------------------------------------------- one worker
class Remote:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.name: str = cfg["name"]
        self.url: str = cfg["url"].rstrip("/")
        self.online = False
        self.info: dict = {}
        self.error: str | None = None
        self.checked = 0.0

    def _req(self, path: str, body: dict | None = None, timeout: float = 10):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method="POST" if data is not None else "GET",
                                     headers={"Authorization": f"Bearer {self.cfg.get('token', '')}",
                                              "Content-Type": "application/json"})
        return urllib.request.urlopen(req, timeout=timeout)

    def check(self) -> bool:
        try:
            with self._req("/v1/info", timeout=60 if not self.info else 10) as r:
                self.info = json.loads(r.read())
            self.online, self.error = True, None
        except urllib.error.HTTPError as e:
            self.online, self.error = False, f"HTTP {e.code} ({'wrong token' if e.code == 401 else e.reason})"
        except (OSError, ValueError) as e:
            self.online, self.error = False, f"{type(e).__name__}: {e}"[:200]
        self.checked = time.time()
        return self.online

    @property
    def shares(self) -> dict[str, str]:
        return {k: v["path"] for k, v in (self.info.get("shares") or {}).items() if v.get("mounted")}

    def lane_limit(self, kind: str) -> int:
        try:
            return max(0, int((self.cfg.get("lanes") or {}).get(kind, 1 if kind == "gpu" else 0)))
        except (TypeError, ValueError):
            return 0

    def can_run(self, encoder_id: str | None, path: str | None) -> bool:
        if not self.online or not path or to_worker_path(path, self.shares) is None:
            return False
        return encoder_id is None or encoder_id in (self.info.get("encoders") or [])

    def popen(self, argv: list[str], cwd: str, timeout: float | None = None) -> "RemoteProc":
        shares = self.shares
        wcwd = to_worker_path(cwd, shares)
        if wcwd is None:
            raise OSError(f"{self.name} can't reach the work folder {cwd}")
        return RemoteProc(self, translate_argv(argv, shares), wcwd, timeout)

    def status(self) -> dict:
        i = self.info
        return {"name": self.name, "url": self.url, "enabled": self.cfg.get("enabled", True), "online": self.online,
                "error": self.error, "checked": self.checked, "gpu": [g.get("name") for g in i.get("gpu") or []],
                "cpu": i.get("cpu"), "os": i.get("os"), "ffmpeg": i.get("ffmpeg"), "encoders": i.get("encoders") or [],
                "shares": sorted((i.get("shares") or {}).keys()), "lanes": {k: self.lane_limit(k) for k in ("gpu", "cpu")}}


class RemoteProc:
    """Just enough of subprocess.Popen for jobs.py: .stdout/.stderr line iterators, wait(), communicate(),
    returncode, kill(). If the worker vanishes, the run ends with a nonzero code and a plain-English stderr line."""

    pid = None

    def __init__(self, remote: Remote, argv: list[str], cwd: str, timeout: float | None):
        self.remote, self.id, self.returncode = remote, uuid.uuid4().hex, None
        self._out: queue.Queue = queue.Queue()
        self._err: queue.Queue = queue.Queue()
        self._killed = False
        self._resp = None
        self._body = {"id": self.id, "argv": argv, "cwd": cwd, "timeout": timeout}
        # The request is made on the reader thread: jobs.py starts processes while holding the queue lock,
        # and a powered-off worker could take a while to time out.
        self._t = threading.Thread(target=self._read, name=f"remote-{remote.name}", daemon=True)
        self._t.start()
        self.stdout = self._iter(self._out)
        self.stderr = self._iter(self._err)

    @staticmethod
    def _iter(q: queue.Queue):
        while True:
            line = q.get()
            if line is None:
                return
            yield line + "\n"

    def _read(self) -> None:
        rc = None
        failed = refused = False  # failed: already explained on stderr; refused: the worker is fine, the command wasn't
        try:
            self._resp = self.remote._req("/v1/run", self._body, timeout=READ_TIMEOUT)
            if self._killed:
                return
            for raw in self._resp:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if "o" in msg:
                    self._out.put(msg["o"])
                elif "e" in msg:
                    self._err.put(msg["e"])
                elif "rc" in msg:
                    rc = int(msg["rc"])
        except urllib.error.HTTPError as e:  # the worker refused the command itself
            try:
                why = json.loads(e.read()).get("detail")
            except (OSError, ValueError, AttributeError):
                why = None
            self._err.put(f"{self.remote.name} refused to run it: {why or f'HTTP {e.code}'}")
            failed = refused = True
        except Exception as e:  # OSError, a broken chunked stream, our own close() from kill()...
            if not self._killed:
                self._err.put(f"Lost contact with {self.remote.name} ({type(e).__name__}: {e}). "
                              "The original was not touched.")
                failed = True
        finally:
            try:
                if self._resp is not None:
                    self._resp.close()
            except OSError:
                pass
            if rc is None:
                rc = -9 if self._killed else -2
                if not self._killed and not failed:
                    self._err.put(f"Lost contact with {self.remote.name} (the connection closed mid-run). "
                                  "The original was not touched.")
                if not self._killed and not refused:
                    self.remote.online = False  # don't hand it more work until the next health check says so
            self.returncode = rc
            self._out.put(None)
            self._err.put(None)

    def wait(self, timeout: float | None = None) -> int:
        self._t.join(timeout)
        return self.returncode if self.returncode is not None else -2

    def poll(self):
        return self.returncode

    def communicate(self, timeout: float | None = None):
        import subprocess
        end = None if timeout is None else time.monotonic() + timeout
        lines = []
        while True:
            left = None if end is None else end - time.monotonic()
            if left is not None and left <= 0:
                raise subprocess.TimeoutExpired("remote", timeout)
            try:
                line = self._err.get(timeout=left)
            except queue.Empty:
                raise subprocess.TimeoutExpired("remote", timeout) from None
            if line is None:
                break
            lines.append(line)
        self.wait()
        return None, "\n".join(lines)

    def kill(self) -> None:
        self._killed = True
        try:
            self.remote._req("/v1/kill", {"id": self.id}, timeout=10).close()
        except (OSError, ValueError):
            pass
        try:  # hanging up kills it on the worker too, even if /v1/kill didn't get through
            if self._resp is not None:
                self._resp.close()
        except OSError:
            pass


# ---------------------------------------------------------------- all workers
class Remotes:
    def __init__(self, settings):
        self.settings = settings
        self._by_name: dict[str, Remote] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.reload()

    def reload(self) -> None:
        cfgs = [w for w in (self.settings.data.get("workers") or []) if w.get("name") and w.get("url")]
        with self._lock:
            old = self._by_name
            self._by_name = {}
            for c in cfgs:
                r = old.get(c["name"]) if old.get(c["name"]) and old[c["name"]].cfg == c else Remote(c)
                self._by_name[c["name"]] = r

    def all(self) -> list[Remote]:
        with self._lock:
            return list(self._by_name.values())

    def get(self, name: str | None) -> Remote | None:
        with self._lock:
            return self._by_name.get(name or "")

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="reeldeal-workers", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            for r in self.all():
                if r.cfg.get("enabled", True):
                    r.check()
            self._stop.wait(HEALTH_EVERY)

    def local_mode(self) -> str:
        m = (self.settings.data.get("jobs") or {}).get("local_encodes", "fallback")
        return m if m in LOCAL_MODES else "fallback"

    def route(self, job: dict, local: tuple, path: str | None, encoder_for) -> tuple:
        """The lanes a job may use, best first. `local` = this PC's lanes for it; encoder_for(kind) -> encoder id."""
        pin = ((job.get("params") or {}).get("worker") or "").strip()
        if pin == "local" or not self._by_name:
            return local
        cands = [r for r in self.all() if r.cfg.get("enabled", True) and (not pin or r.name == pin)]
        lanes = []
        for kind in local:
            if kind not in ("gpu", "cpu"):
                continue
            for r in cands:
                if r.lane_limit(kind) > 0 and r.can_run(encoder_for(kind), path):
                    lanes.append(f"{r.name}:{kind}")
        if pin:
            return tuple(lanes)  # pinned: wait for that machine rather than run elsewhere
        mode = self.local_mode()
        if mode == "never":
            return tuple(lanes)
        if mode == "also":
            return tuple(lanes) + tuple(local)
        return tuple(lanes) or local

    def lane_limit(self, lane: str) -> int:
        r = self.get(lane_worker(lane))
        return r.lane_limit(lane_kind(lane)) if r is not None else 0

    def popen(self, lane: str, argv: list[str], cwd: str, timeout: float | None = None) -> RemoteProc:
        r = self.get(lane_worker(lane))
        if r is None:
            raise OSError(f"No worker called {lane_worker(lane)!r} any more")
        return r.popen(argv, cwd, timeout)

    def status(self) -> list[dict]:
        return [r.status() for r in self.all()]


def work_root_for(file: dict | None) -> Path | None:
    """Where a worker job keeps its work folder: on the video's own share, so both machines can reach it."""
    root = (file or {}).get("root")
    if not root or share_of(root) is None:
        return None
    p = Path(root) / WORK_DIR_NAME
    p.mkdir(parents=True, exist_ok=True)
    marker = p / ".plexignore"
    if not marker.exists():
        marker.write_text("*\n", encoding="utf-8")  # Plex: never index half-made chunks
    return p


# ---------------------------------------------------------------- CLI
def _cli(argv: list[str] | None = None) -> int:
    import argparse
    import subprocess
    from .config import Settings, data_dir
    ap = argparse.ArgumentParser(prog="python -m reeldeal.remote")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a_add = sub.add_parser("add", help="add a worker (makes its token)")
    a_add.add_argument("name")
    a_add.add_argument("url")
    a_add.add_argument("--gpu-lanes", type=int, default=1)
    a_add.add_argument("--cpu-lanes", type=int, default=0)
    a_add.add_argument("--push-ssh", metavar="HOST", help="also write the token to HOST:~/.reeldeal/worker.json over ssh")
    a_rm = sub.add_parser("remove")
    a_rm.add_argument("name")
    sub.add_parser("list")
    a = ap.parse_args(argv)
    s = Settings(data_dir())
    workers = [w for w in (s.data.get("workers") or []) if isinstance(w, dict)]
    if a.cmd == "list":
        rs = Remotes(s)
        for r in rs.all():
            r.check()
        print(json.dumps(rs.status(), indent=2))
        return 0
    if a.cmd == "remove":
        s.data["workers"] = [w for w in workers if w.get("name") != a.name]
        s.save()
        print(f"Removed {a.name}.")
        return 0
    if ":" in a.name or "/" in a.name:
        print("A worker name can't contain ':' or '/'.")
        return 2
    token = secrets.token_hex(32)
    workers = [w for w in workers if w.get("name") != a.name]
    workers.append({"name": a.name, "url": a.url, "token": token, "enabled": True,
                    "lanes": {"gpu": a.gpu_lanes, "cpu": a.cpu_lanes}})
    s.data["workers"] = workers
    s.save()
    print(f"Added {a.name} ({a.url}). Its token is saved in {s.path} (not shown).")
    if a.push_ssh:
        payload = json.dumps({"name": a.name, "token": token})
        r = subprocess.run(["ssh", a.push_ssh, "umask 077 && mkdir -p ~/.reeldeal && cat > ~/.reeldeal/worker.json"],
                           input=payload, text=True, capture_output=True, timeout=60)
        print("Token copied to the worker." if r.returncode == 0 else f"ssh failed ({r.returncode}): {r.stderr.strip()}")
    else:
        print(f'On the worker, put {{"name": "{a.name}", "token": "<the token from settings.json>"}} in ~/.reeldeal/worker.json')
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(_cli())
