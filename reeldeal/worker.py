"""ReelDeal worker: lets another computer (ubai, a friend's PC...) run the heavy ffmpeg work for the hub.

The worker is deliberately dumb. It knows nothing about jobs, swaps or the library: the hub builds every ffmpeg
command exactly as it would for itself, rewrites the paths into the worker's own view of the NAS share, and asks
the worker to run it. The hub keeps doing all the bookkeeping (chunk resume, verify, safe swap), reading and
writing the job's work folder over the same share. So there is one swap implementation and one source of truth.

HTTP API (port 8796 by default). Every call except GET /health needs `Authorization: Bearer <token>`, and every
call must come from an allowed network (LAN 192.168.0.0/24, Tailscale 100.64.0.0/10, localhost by default).

  GET  /health          {"ok": true, "worker": API_VERSION}                 (no token: for discovery)
  GET  /v1/info         name, os, cpu, gpu, ffmpeg version, encoders that really work, shares, free space
  POST /v1/run          {"id": str, "argv": [...], "cwd": str, "timeout": float|null}
                        argv[0] must be "ffmpeg" or "ffprobe"; cwd must be inside a share.
                        Streams NDJSON lines: {"o": stdout line} {"e": stderr line} {"hb": 1} (every 10 s),
                        and last {"rc": exit code}. If the hub hangs up, the process is killed.
  POST /v1/kill         {"id": str}: kill that run (process tree).
  GET  /v1/runs         what's running.

Configuration (environment variables; the Docker image sets the first three):
  REELDEAL_WORKER_CONFIG  path of worker.json (default ~/.reeldeal/worker.json): {"token": "...", "name": "ubai"}
  REELDEAL_SHARES         ";"-separated SHARE=PATH pairs: "//192.168.0.88/Plex2026=/media/plex2026"
  REELDEAL_FFMPEG / REELDEAL_FFPROBE   the binaries (default: from PATH)
  REELDEAL_ALLOW          extra allowed networks, comma-separated CIDRs
  REELDEAL_WORKER_PORT    default 8796

Run: python -m reeldeal.worker  (or the Docker image in tools/worker/).
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
from pathlib import Path

API_VERSION = 1
DEFAULT_PORT = 8796
HEARTBEAT_SEC = 10
DEFAULT_ALLOW = ("127.0.0.0/8", "::1/128", "192.168.0.0/24", "100.64.0.0/10", "fd7a:115c:a1e0::/48")
TOOLS = ("ffmpeg", "ffprobe")


# ---------------------------------------------------------------- shares (shared with the hub side)
def norm_share(s: str) -> str:
    """'\\\\192.168.0.88\\Plex2026\\' or '//192.168.0.88/plex2026' -> '//192.168.0.88/plex2026' (compare key)."""
    s = s.replace("\\", "/").strip()
    if s.lower().startswith("//?/unc/"):
        s = "//" + s[8:]
    return s.rstrip("/").lower()


def parse_shares(spec: str) -> dict[str, str]:
    out = {}
    for part in (spec or "").split(";"):
        if "=" in part:
            share, path = part.split("=", 1)
            if share.strip() and path.strip():
                out[norm_share(share)] = path.strip().rstrip("/") or "/"
    return out


# ---------------------------------------------------------------- worker state
class Worker:
    def __init__(self, config_path: Path | None = None, env: dict | None = None):
        env = os.environ if env is None else env
        self.config_path = Path(config_path or env.get("REELDEAL_WORKER_CONFIG") or Path.home() / ".reeldeal" / "worker.json")
        self.shares = parse_shares(env.get("REELDEAL_SHARES", ""))
        self.ffmpeg = env.get("REELDEAL_FFMPEG") or shutil.which("ffmpeg") or "ffmpeg"
        self.ffprobe = env.get("REELDEAL_FFPROBE") or shutil.which("ffprobe") or "ffprobe"
        extra = [x.strip() for x in (env.get("REELDEAL_ALLOW") or "").split(",") if x.strip()]
        self.allow = [ipaddress.ip_network(n, strict=False) for n in (*DEFAULT_ALLOW, *extra)]
        self.runs: dict[str, subprocess.Popen | asyncio.subprocess.Process] = {}
        self._info: dict | None = None

    def config(self) -> dict:
        try:
            return json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def token(self) -> str:
        return str(self.config().get("token") or "")

    def name(self) -> str:
        return str(self.config().get("name") or socket.gethostname())

    def allowed(self, host: str | None) -> bool:
        try:
            ip = ipaddress.ip_address((host or "").split("%")[0])
        except ValueError:
            return False
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        return any(ip in n for n in self.allow if n.version == ip.version)

    def authorized(self, header: str | None) -> bool:
        tok = self.token()
        got = (header or "").removeprefix("Bearer ").strip()
        return bool(tok) and len(tok) >= 32 and hmac.compare_digest(got.encode(), tok.encode())

    def inside_share(self, path: str) -> bool:
        p = os.path.realpath(path)
        return any(p == root or p.startswith(root.rstrip("/") + "/") for root in map(os.path.realpath, self.shares.values()))

    def binary(self, argv0: str) -> list[str] | None:
        """The command that runs this tool here; only ffmpeg and ffprobe exist as far as the hub is concerned."""
        name = Path(argv0.replace("\\", "/")).name.lower().removesuffix(".exe")
        exe = {"ffmpeg": self.ffmpeg, "ffprobe": self.ffprobe}.get(name)
        return [exe] if exe else None

    # ------------------------------------------------------------ hardware
    def working_encoders(self) -> list[str]:
        """Encoders ffmpeg lists AND this machine can actually run (an RTX 30 lists av1_nvenc but can't use it)."""
        try:
            listed = subprocess.run([self.ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            return []
        ok = []
        for enc in ("hevc_nvenc", "av1_nvenc", "h264_nvenc", "libx265", "libsvtav1"):
            if f" {enc} " not in listed:
                continue
            size = "256x256" if "nvenc" in enc else "64x64"
            try:
                r = subprocess.run([self.ffmpeg, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", f"color=black:s={size}:d=0.2",
                                    "-frames:v", "3", "-c:v", enc, "-f", "null", "-"], capture_output=True, timeout=60)
                if r.returncode == 0:
                    ok.append(enc)
            except (OSError, subprocess.SubprocessError):
                pass
        return ok

    def info(self, refresh: bool = False) -> dict:
        if self._info is None or refresh:
            gpu = []
            try:
                out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version,power.limit",
                                      "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=15).stdout
                for line in out.strip().splitlines():
                    n, mem, drv, pl = [x.strip() for x in line.split(",")] + [""] * (4 - len(line.split(",")))
                    gpu.append({"name": n, "memory_mb": _num(mem), "driver": drv, "power_limit_w": _num(pl)})
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                ver = subprocess.run([self.ffmpeg, "-version"], capture_output=True, text=True, timeout=15).stdout.split("\n")[0]
            except (OSError, subprocess.SubprocessError):
                ver = None
            self._info = {"worker": API_VERSION, "os": f"{platform.system()} {platform.release()}", "cpu": _cpu_name(),
                          "threads": os.cpu_count(), "gpu": gpu, "ffmpeg": ver, "encoders": self.working_encoders()}
        shares = {}
        for share, path in self.shares.items():
            try:
                free = shutil.disk_usage(path).free
            except OSError:
                free = None
            shares[share] = {"path": path, "free_bytes": free, "mounted": free is not None}
        return {**self._info, "name": self.name(), "shares": shares, "running": len(self.runs)}

    # ------------------------------------------------------------ running
    async def run(self, rid: str, argv: list[str], cwd: str, timeout: float | None):
        """Async generator of NDJSON lines. Kills the process if the consumer goes away (hub hung up)."""
        kw = {"start_new_session": True} if os.name != "nt" else {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        proc = await asyncio.create_subprocess_exec(*argv, cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **kw)
        self.runs[rid] = proc
        q: asyncio.Queue = asyncio.Queue()

        async def pump(stream, key):
            async for raw in stream:
                await q.put({key: raw.decode("utf-8", "replace").rstrip("\r\n")})
            await q.put(None)

        tasks = [asyncio.create_task(pump(proc.stdout, "o")), asyncio.create_task(pump(proc.stderr, "e"))]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout if timeout else None
        open_streams = 2
        try:
            while open_streams:
                wait = HEARTBEAT_SEC if deadline is None else max(0.0, min(HEARTBEAT_SEC, deadline - loop.time()))
                try:
                    item = await asyncio.wait_for(q.get(), wait)
                except asyncio.TimeoutError:
                    if deadline is not None and loop.time() >= deadline:
                        kill_tree(proc)
                        yield json.dumps({"e": f"timed out after {timeout:.0f} s"}) + "\n"
                        break
                    yield '{"hb": 1}\n'
                    continue
                if item is None:
                    open_streams -= 1
                else:
                    yield json.dumps(item) + "\n"
            rc = await proc.wait()
            yield json.dumps({"rc": rc}) + "\n"
        finally:  # normal end, a kill, or the hub hanging up (the response task is cancelled)
            if proc.returncode is None:
                kill_tree(proc)
            for t in tasks:
                t.cancel()
            self.runs.pop(rid, None)

    def kill(self, rid: str) -> bool:
        proc = self.runs.get(rid)
        if proc is None:
            return False
        kill_tree(proc)
        return True


def kill_tree(proc) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=15)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError, ProcessLookupError):
        pass


def _num(s: str):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _cpu_name() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or platform.machine()


# ---------------------------------------------------------------- HTTP
def create_app(worker: Worker | None = None):
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.responses import StreamingResponse

    w = worker or Worker()
    app = FastAPI(title="ReelDeal worker", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.worker = w

    @app.middleware("http")
    async def guard(request: Request, call_next):
        from fastapi.responses import JSONResponse
        if not w.allowed(request.client.host if request.client else None):
            return JSONResponse({"detail": "not from an allowed network"}, status_code=403)
        if request.url.path != "/health" and not w.authorized(request.headers.get("authorization")):
            return JSONResponse({"detail": "bad or missing token"}, status_code=401)
        return await call_next(request)

    @app.get("/health")
    def health():
        return {"ok": True, "worker": API_VERSION}

    @app.get("/v1/info")
    def info(refresh: bool = False):
        return w.info(refresh)

    @app.get("/v1/runs")
    def runs():
        return {"running": sorted(w.runs)}

    @app.post("/v1/run")
    async def run(body: dict):
        rid, argv, cwd = str(body.get("id") or ""), body.get("argv") or [], str(body.get("cwd") or "")
        if not rid or rid in w.runs:
            raise HTTPException(400, "missing or duplicate run id")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise HTTPException(400, "argv must be a list of strings")
        exe = w.binary(argv[0])
        if exe is None:
            raise HTTPException(400, f"only {', '.join(TOOLS)} may run here")
        if not cwd or not os.path.isdir(cwd) or not w.inside_share(cwd):
            raise HTTPException(400, f"working folder {cwd!r} isn't inside a share this worker has")
        timeout = body.get("timeout")
        return StreamingResponse(w.run(rid, [*exe, *argv[1:]], cwd, float(timeout) if timeout else None),
                                 media_type="application/x-ndjson")

    @app.post("/v1/kill")
    def kill(body: dict):
        return {"killed": w.kill(str(body.get("id") or ""))}

    return app


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m reeldeal.worker", description="Run ReelDeal's ffmpeg work for a hub.")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("REELDEAL_WORKER_PORT") or DEFAULT_PORT))
    ap.add_argument("--info", action="store_true", help="print what this machine offers and exit")
    a = ap.parse_args(argv)
    w = Worker()
    if a.info:
        print(json.dumps(w.info(), indent=2))
        return 0
    if len(w.token()) < 32:
        print(f"No token in {w.config_path}. On the hub run: python -m reeldeal.remote add <name> <url>", file=sys.stderr)
        return 2
    if not w.shares:
        print("REELDEAL_SHARES is empty: this worker can't reach any videos.", file=sys.stderr)
    import uvicorn
    uvicorn.run(create_app(w), host=a.host, port=a.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
