"""Local web UI + JSON API. Listens on 127.0.0.1 only (Phase 1)."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import subprocess
import shutil
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__, config, db, footage, jobs, plex, scanner, sources, tools
from ..analysis.devices import PLAYERS, TV_CAPS, validate_setups

STATIC = Path(__file__).parent / "static"
GLOSSARY = Path(__file__).resolve().parent.parent / "glossary.json"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
ATTENTION_ORDER = ["broken", "truncated", "incomplete", "unreadable", "wrong-colors", "video-convert", "audio-convert",
                   "free-fix", "fake-hdr", "plex-naming", "filename-fib", "shrinkable"]


def tailnet_name() -> str | None:
    """This PC's own Tailscale name (mypc.tailXXXX.ts.net), so `tailscale serve` can reach the app.

    Only that exact name is allowed, and only through the local proxy: Tailscale owns *.ts.net DNS,
    so no other website can rebind it to us.
    """
    exe = shutil.which("tailscale") or os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Tailscale", "tailscale.exe")
    try:
        out = subprocess.run([exe, "status", "--json"], capture_output=True, timeout=5, creationflags=tools._NO_WINDOW)
        name = ((json.loads(out.stdout or b"{}").get("Self") or {}).get("DNSName") or "").rstrip(".").lower()
        return name if name.endswith(".ts.net") else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


_clock = time.monotonic  # patched in tests
TAILNET_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def tailnet_peer(addr: str) -> bool:
    """Who's asking, as uvicorn reports it. Behind `tailscale serve` that's the phone's tailnet address
    (uvicorn trusts X-Forwarded-For from 127.0.0.1); a direct local request is loopback. The app only
    listens on 127.0.0.1, so nothing else can reach it at all."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return ip.is_loopback or any(ip in n for n in TAILNET_NETS)


def host_only(header: str | None) -> str:
    """'127.0.0.1:8795' -> '127.0.0.1', '[::1]:8795' -> '::1'."""
    h = (header or "").strip().lower()
    if h.startswith("["):
        return h[1:h.index("]")] if "]" in h else h
    return h.split(":")[0] if h.count(":") <= 1 else h


def dashboard(rows: list[dict], setups: list[dict]) -> dict:
    vids = [r for r in rows if r.get("status") != "incomplete"]
    ok = [r for r in vids if r.get("status") == "ok"]
    clips = [r for r in vids if r.get("kind") == "footage"]
    plex_ok = [r for r in ok if r.get("kind") != "footage"]  # TV checks mean nothing for drone clips

    def group(key, items):
        acc: dict = defaultdict(lambda: {"count": 0, "size": 0})
        for r in items:
            label = r.get(key) or "unknown"
            acc[label]["count"] += 1
            acc[label]["size"] += r.get("size") or 0
        return sorted(({"label": k, **v} for k, v in acc.items()), key=lambda x: -x["size"])

    attention = defaultdict(lambda: {"count": 0, "size": 0})
    for r in rows:
        for t in r.get("attention") or []:
            attention[t]["count"] += 1
            attention[t]["size"] += r.get("size") or 0
    # How many a dashboard bulk button would really queue (same rule as JobRunner._bulk_rows)
    bulk = {"free-fix": sum(1 for r in ok if "free-fix" in (r.get("attention") or [])),
            "audio-convert": sum(1 for r in ok if "audio-convert" in (r.get("attention") or [])
                                 and "free-fix" not in (r.get("attention") or []))}
    shrink = [r for r in ok if r.get("verdict") in ("shrink", "shrink_fix") and (r.get("savings") or 0) > 0
              and not r.get("ignored")]

    from ..cleanup import candidates
    duplicates = [
        {"review": True, "title": g[0]["title"], "year": g[0].get("year"), "size": sum(x["size"] for x in g),
         "files": [{"id": x["id"], "path": x["path"], "size": x["size"], "res": x.get("res"), "hdr": x.get("hdr")} for x in sorted(g, key=lambda x: -x["size"])]}
        for g in candidates(ok)
    ]

    per_setup = {}
    for s in setups:
        counts: dict = defaultdict(int)
        for r in plex_ok:
            counts[(r.get("playback") or {}).get(s["id"], "unknown")] += 1
        per_setup[s["id"]] = dict(counts)

    return {
        "files": len(vids),
        "movies": sum(1 for r in vids if r.get("kind") == "movie"),
        "episodes": sum(1 for r in vids if r.get("kind") == "episode"),
        "shows": len({r.get("show") for r in vids if r.get("kind") == "episode" and r.get("show")}),
        "size": sum(r.get("size") or 0 for r in vids),
        "hours": round(sum(r.get("duration") or 0 for r in ok) / 3600),
        "incomplete": sum(1 for r in rows if r.get("status") == "incomplete"),
        "ignored": sum(1 for r in rows if r.get("ignored")),
        "footage": {"count": len(clips), "size": sum(r.get("size") or 0 for r in clips),
                    "cut_off": sum(1 for r in clips if "truncated" in (r.get("attention") or [])),
                    "savings": sum(r["savings"] for r in shrink if r.get("kind") == "footage"),
                    "shrink_count": sum(1 for r in shrink if r.get("kind") == "footage")},
        "attention": [{"tag": t, **attention[t], **({"bulk": bulk[t]} if t in bulk else {})}
                      for t in ATTENTION_ORDER if attention[t]["count"]],
        "all_direct": sum(1 for r in ok if r.get("playback") and all(v == "direct" for v in r["playback"].values())),
        "savings": sum(r["savings"] for r in shrink),
        "shrink_count": len(shrink),
        "by_res": group("res", ok),
        "by_hdr": group("hdr", ok),
        "by_codec": group("codec_name", ok),
        "by_audio": group("audio", ok),
        "per_setup": per_setup,
        "duplicates": sorted(duplicates, key=lambda d: -d["size"]),
        "biggest": [{"id": r["id"], "title": r.get("title"), "year": r.get("year"), "size": r["size"], "verdict": r.get("verdict"), "res": r.get("res"), "hdr": r.get("hdr")}
                    for r in sorted(ok, key=lambda r: -(r.get("size") or 0))[:10]],
    }


def create_app(data_dir: Path | None = None) -> FastAPI:
    data_dir = data_dir or config.data_dir()
    settings = config.Settings(data_dir)
    db_path = data_dir / "library.db"
    boot = db.connect(db_path)  # creates schema, WAL
    scanner.reanalyze(boot, settings)  # rules may have changed since last run
    boot.close()
    sc = scanner.Scanner(db_path, settings)
    runner = jobs.JobRunner(db_path, settings, data_dir)
    runner.rescan = sc.rescan_one  # after a swap/undo, re-read that one file

    alerts = deque(maxlen=100)
    alert_lock = threading.Lock()

    def job_alert(job_id, job):
        if job and job["state"] in ("done", "failed") and job.get("finished"):
            with alert_lock:
                alerts.append({k: job[k] for k in ("id", "action", "state", "finished")})

    runner.listeners.append(job_alert)

    def after_sample(job_id, job):  # a fresh sample replaces that file's ballpark verdict
        if job and job["state"] == "done" and job["action"] == "sample" and job.get("file_id"):
            c = db.connect(db_path, init=False)
            try:
                scanner.reanalyze(c, settings, only_stale=False, ids=[job["file_id"]])
            finally:
                c.close()
    runner.listeners.append(after_sample)

    def after_swap(job_id, job):  # 2.10: nudge Plex to look at that folder now instead of whenever
        if not job or job["action"] not in ("free-fix", "add-dd", "shrink") or job["state"] not in ("done", "undone"):
            return
        if not (settings.data.get("plex") or {}).get("token"):
            return

        def go():
            c = db.connect(db_path, init=False)
            try:
                f = db.get(c, job["file_id"]) if job.get("file_id") else None
                if not f:
                    return
                folders = [str(Path(f["display_path"]).parent), str(Path(f["path"]).parent)]
                res = plex.refresh(settings.data, folders)
                cur = db.job_get(c, job_id) or {}
                db.job_update(c, job_id, result={**(cur.get("result") or {}), "plex": res})
            finally:
                c.close()
        threading.Thread(target=go, name=f"plex-refresh-{job_id}", daemon=True).start()
    runner.listeners.append(after_swap)

    def after_footage_shrink(job_id, job):  # drone clips keep the day they were shot (file dates, not just tags)
        if not job or job["action"] != "shrink" or job["state"] != "done" or not job.get("undo"):
            return
        undo = job["undo"]
        if not footage.is_footage(footage.source_for(undo.get("original") or "", settings["sources"])):
            return
        c = db.connect(db_path, init=False)
        try:
            try:
                res = footage.restore_times(undo["original"], undo["quarantine"])
            except (OSError, KeyError) as e:
                res = {"error": f"couldn't restore the file dates: {e}"}
            cur = db.job_get(c, job_id) or {}
            db.job_update(c, job_id, result={**(cur.get("result") or {}), "dates": res})
        finally:
            c.close()
        sc.rescan_one(undo["original"])  # its modified time changed back: keep the library row in step
    runner.listeners.append(after_footage_shrink)
    monitor = scanner.FolderMonitor(db_path, settings)
    stopping = threading.Event()

    def repeat(fn, seconds):
        while not stopping.is_set():
            try:
                fn()
            except Exception:
                # Retry on the next tick. Never log sensitive Plex or source details.
                import logging
                logging.getLogger(__name__).warning("%s check failed", fn.__name__)
            stopping.wait(seconds)

    runner.start()
    threading.Thread(target=repeat, args=(runner.poll_playback, 5), daemon=True, name="plex-playback").start()

    @asynccontextmanager
    async def lifespan(_app):
        threading.Thread(target=repeat, args=(monitor.poll, 60), daemon=True, name="folder-monitor").start()
        yield
        monitor.cancel()
        stopping.set()
        runner.stop()  # kill any ffmpeg we started; its job ends as failed "app closed"

    app = FastAPI(title="ReelDeal", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @contextmanager
    def conn():
        c = db.connect(db_path, init=False)
        try:
            yield c
        finally:
            c.close()

    from . import reports
    reports.register(app, conn, settings, sc)
    from . import encode_api
    encode_api.register(app, settings, conn, data_dir)
    from . import cleanup_api
    cleanup_api.register(app, settings, conn, runner)  # delete quarantined originals / duplicate copies  # 0.3.0: /api/encoders, /api/estimate

    # Phone access over Tailscale (`tailscale serve --bg 8795`): tailnet-only HTTPS, proxied from this PC.
    tailnet_hosts = {h for h in [tailnet_name(), *((settings.data.get("web") or {}).get("tailnet_hosts") or [])] if h}
    recheck = {"at": _clock()}

    def knows_tailnet_host(host: str) -> bool:
        """If the app started before Tailscale was up, it doesn't know its name yet: ask again,
        at most every 30 s, when a tailnet address asks for an unknown *.ts.net name."""
        if host in tailnet_hosts:
            return True
        if host.endswith(".ts.net") and _clock() - recheck["at"] >= 30:
            recheck["at"] = _clock()
            name = tailnet_name()
            if name:
                tailnet_hosts.add(name)
        return host in tailnet_hosts

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        # Host check stops DNS-rebinding pages from talking to us; the custom header stops
        # other websites from making changes (a cross-site form can't set it).
        host = host_only(request.headers.get("host"))
        peer = request.client.host if request.client else ""
        via_tailnet = tailnet_peer(peer) and knows_tailnet_host(host)
        if host not in LOCAL_HOSTS and not via_tailnet:
            return JSONResponse({"error": "ReelDeal only answers on this computer (127.0.0.1)."}, status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("x-reeldeal") != "1":
            return JSONResponse({"error": "missing X-ReelDeal header"}, status_code=403)
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"  # always revalidate, so updates show up at once
        return response

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/api/status")
    def status():
        with conn() as c:
            last = db.last_scan(c)
            count = c.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        return {"version": __version__, "tools": tools.version_info(), "data_dir": str(data_dir),
                "files": count, "last_scan": last, "sources": settings["sources"], "scan": sc.snapshot()}

    @app.get("/api/sources")
    def get_sources():
        return {"configured": settings["sources"], "suggested": sources.suggestions()}

    @app.post("/api/sources")
    async def add_source(request: Request):
        body = await request.json()
        raw = str(body.get("path") or "").strip()
        if not raw:
            raise HTTPException(400, "Give me a folder or drive, e.g. P:\\")
        role = str(body.get("role") or footage.ROLE_PLEX)
        if role not in footage.ROLES:
            raise HTTPException(400, f"role must be one of: {', '.join(footage.ROLES)}")
        src = sources.resolve(raw)
        if not os.path.isdir(src["path"]):
            raise HTTPException(400, f"Can't open {src['display']} - is the drive connected?")
        with settings.edit():
            existing = {s["path"].rstrip("\\/").lower() for s in settings["sources"]}
            if src["path"].rstrip("\\/").lower() not in existing:
                settings["sources"].append({**src, "enabled": True, "role": role})
        return {"configured": settings["sources"]}

    @app.patch("/api/sources")
    async def toggle_source(request: Request):
        body = await request.json()
        role = body.get("role")
        if role is not None and role not in footage.ROLES:
            raise HTTPException(400, f"role must be one of: {', '.join(footage.ROLES)}")
        if role is not None and sc.snapshot()["running"]:
            raise HTTPException(409, "Wait for the scan to finish, then change what that folder holds.")
        changed = None
        with settings.edit():
            for s in settings["sources"]:
                if s["path"] == body.get("path"):
                    if "enabled" in body:
                        s["enabled"] = bool(body.get("enabled"))
                    if role is not None and footage.role_of(s) != role:
                        s["role"], changed = role, s["path"]
        reanalyzed = 0
        if changed:  # drone clips and movies are judged differently: re-judge that folder's files now (no re-probe)
            with conn() as c:
                ids = [r[0] for r in c.execute("SELECT id FROM files WHERE root = ?", (changed,))]
                reanalyzed = scanner.reanalyze(c, settings, only_stale=False, ids=ids) if ids else 0
        return {"configured": settings["sources"], "reanalyzed": reanalyzed}

    @app.delete("/api/sources")
    async def remove_source(request: Request):
        body = await request.json()
        path = body.get("path")
        if sc.snapshot()["running"]:
            # The scan thread would keep writing rows for this source after we cleared them.
            raise HTTPException(409, "A scan is running - stop it (or let it finish) before removing a drive.")
        with conn() as c:
            busy = db.jobs_active_under_root(c, path) if path else []
        if busy:
            raise HTTPException(409, f"{len(busy)} job(s) are working on videos from that drive - cancel them "
                                     "(or let them finish) before removing it.")
        with settings.edit():
            settings.data["sources"] = [s for s in settings["sources"] if s["path"] != path]
        with conn() as c:
            removed = db.delete_root(c, path) if path else 0
        return {"configured": settings["sources"], "removed_files": removed}

    @app.post("/api/scan")
    async def start_scan(request: Request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        wanted = body.get("paths")
        if wanted is not None and (not isinstance(wanted, list) or any(not isinstance(p, str) for p in wanted)):
            raise HTTPException(400, "paths must be a list of folder or drive names.")
        chosen = [s for s in settings["sources"] if (s["path"] in wanted if wanted else s.get("enabled", True))]
        if not chosen:
            raise HTTPException(400, "Nothing to scan yet - add a drive or folder first.")
        if not sc.start(chosen):
            raise HTTPException(409, "A scan is already running.")
        return sc.snapshot()

    @app.post("/api/scan/cancel")
    def cancel_scan():
        sc.cancel()
        return sc.snapshot()

    @app.get("/api/scan")
    def scan_state():
        return sc.snapshot()

    @app.get("/api/events")
    async def events(request: Request):
        async def stream():
            last, quiet = None, 0
            while not await request.is_disconnected():
                snap = await asyncio.to_thread(lambda: {**sc.snapshot(), "revision": monitor.revision, "jobs": runner.snapshot()})
                with alert_lock:
                    snap["alerts"] = list(alerts)
                payload = json.dumps(snap)
                if payload != last:
                    last, quiet = payload, 0
                    yield f"data: {payload}\n\n"
                else:
                    quiet += 1
                    if quiet % 30 == 0:
                        yield ": keep-alive\n\n"
                await asyncio.sleep(0.5)
        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def setups_payload():
        return [{"id": s["id"], "name": s["name"], "player": PLAYERS.get(s["player"], {}).get("label", s["player"]),
                 "tv": s.get("tv", {}), **({"dv8_ok": s["dv8_ok"]} if "dv8_ok" in s else {})}
                for s in settings["setups"]]

    @app.get("/api/library")
    def library():
        with conn() as c:
            return {"rows": db.rows(c), "setups": setups_payload()}

    @app.get("/api/dashboard")
    def get_dashboard():
        with conn() as c:
            rows = db.rows(c)
            last = db.last_scan(c)
        return {**dashboard(rows, settings["setups"]), "setups": setups_payload(), "last_scan": last,
                "sources": settings["sources"], "scan": sc.snapshot()}

    @app.get("/api/file/{file_id}")
    def file_detail(file_id: int):
        with conn() as c:
            rec = db.get(c, file_id)
        if not rec:
            raise HTTPException(404, "No such file")
        return {k: rec.get(k) for k in ("id", "display_path", "size", "status", "name", "media", "analysis", "row", "error", "scanned_at", "ignored")} | {"setups": setups_payload()}

    @app.post("/api/file/{file_id}/ignore")
    def ignore_file(file_id: int, body: dict):
        """Can't fix it? {ignore: true} stops it showing up as a problem; {ignore: false} undoes that.
        Replacing the file (new size) brings it back on its own."""
        body = body or {}
        on = bool(body.get("ignore", True))
        with conn() as c:
            if not db.set_ignored(c, file_id, on, str(body.get("why") or "") or None):
                raise HTTPException(404, "No such file")
        return {"id": file_id, "ignored": on}

    @app.get("/api/file/{file_id}/raw")
    def file_raw(file_id: int):
        with conn() as c:
            r = c.execute("SELECT raw FROM files WHERE id = ?", (file_id,)).fetchone()
        if not r:
            raise HTTPException(404, "No such file")
        return JSONResponse(json.loads(r["raw"]) if r["raw"] else {})

    @app.get("/api/glossary")
    def glossary():
        try:
            return json.loads(GLOSSARY.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    @app.get("/api/settings")
    def get_settings():
        return {"setups": setups_payload(), "scan": settings["scan"], "data_dir": str(data_dir), "tools": tools.version_info()}

    @app.get("/api/automation")
    def automation():
        return {"pause": bool((settings.data.get("plex") or {}).get("pause")),
                "watch": bool(settings.data.get("watch"))}

    @app.put("/api/automation")
    def set_automation(body: dict):
        if set(body) not in ({"watch"}, {"pause"}) or type(next(iter(body.values()))) is not bool:
            raise HTTPException(400, "Choose one automation setting.")
        with settings.edit() as data:
            if "pause" in body:
                cfg = data.get("plex") or {}
                if body["pause"] and not cfg.get("token"):
                    raise HTTPException(400, "Save a Plex token before enabling playback pauses.")
                data["plex"] = {**cfg, **body}
            else:
                data.update(body)
        return automation()

    @app.get("/api/plex")
    def get_plex():
        cfg = settings.data.get("plex") or {}
        return {"url": cfg.get("url") or plex.DEFAULT_URL, "has_token": bool(cfg.get("token"))}  # never the token itself

    @app.put("/api/plex")
    def put_plex(body: dict):
        with settings.edit():
            cfg = dict(settings.data.get("plex") or {})
            if "token" in body:
                tok = str(body.get("token") or "").strip()
                if len(tok) > 200 or any(ch.isspace() for ch in tok):
                    raise HTTPException(400, "That doesn't look like a Plex token.")
                cfg["token"] = tok
            if body.get("url"):
                url = str(body["url"]).strip().rstrip("/")
                if not url.startswith(("http://", "https://")):
                    raise HTTPException(400, "The Plex address starts with http://")
                cfg["url"] = url
            if not cfg.get("token"):
                cfg["pause"] = False
            settings.data["plex"] = cfg
        return get_plex()

    @app.post("/api/plex/check")
    def check_plex():
        return plex.check(settings.data)

    @app.get("/api/setups")
    def get_setups():
        """The raw TV setups (ids, not labels) plus the streamers to choose from - for the TV editor."""
        return {"setups": settings["setups"], "players": [{"id": k, "label": v["label"]} for k, v in PLAYERS.items()],
                "caps": list(TV_CAPS)}

    @app.put("/api/setups")
    def put_setups(body: dict):
        if sc.snapshot()["running"]:
            raise HTTPException(409, "Wait for the scan to finish, then save your TVs.")
        try:
            clean = validate_setups(body.get("setups"))
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        with settings.edit():
            settings.data["setups"] = clean
        with conn() as c:
            n = scanner.reanalyze(c, settings, only_stale=False)  # every verdict depends on the TVs
        return {"setups": settings["setups"], "reanalyzed": n}

    # ---------------------------------------------------------------- jobs (Phase 2)
    def job_call(fn, *args):
        try:
            return fn(*args)
        except jobs.JobError as e:
            raise HTTPException(e.status, str(e)) from e

    @app.get("/api/jobs")
    def list_jobs():
        return runner.snapshot()

    def job_params(request: Request) -> dict:
        q = request.query_params
        out = {k: q[k] for k in ("preset", "test", "setup_id", "codec", "hardware", "speed", "audio", "subs", "profile") if q.get(k)}
        if q.get("cap_1080p"):  # the UI sends true/false as text
            out["cap_1080p"] = q["cap_1080p"].lower() in ("1", "true", "yes", "on")
        return out

    @app.get("/api/jobs/quote")
    def quote_job(file_id: int, action: str, request: Request):
        """Time and space a job would take, and why it would be refused - shown before you confirm."""
        return job_call(runner.quote, file_id, action, encode_api.hardware_default(action, job_params(request) or None))

    @app.get("/api/jobs/quote-bulk")
    def quote_jobs_bulk(tag: str, action: str, request: Request):
        return job_call(runner.quote_bulk, tag, action, encode_api.hardware_default(action, job_params(request) or None))

    @app.post("/api/jobs")
    def create_job(body: dict):
        try:
            file_id = int(body["file_id"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "Which video? Send file_id.") from None
        return job_call(runner.submit, file_id, str(body.get("action") or ""),
                        encode_api.hardware_default(body.get("action"), body.get("params")))

    @app.post("/api/jobs/bulk")
    def create_jobs_bulk(body: dict):
        return job_call(runner.submit_bulk, str(body.get("tag") or ""), str(body.get("action") or ""),
                        encode_api.hardware_default(body.get("action"), body.get("params")))

    @app.post("/api/jobs/control")
    def queue_control(body: dict):
        return job_call(runner.control, body)

    @app.post("/api/jobs/clear-queue")
    def clear_queue():
        """Cancel every job that hasn't started yet."""
        return {"cancelled": job_call(runner.cancel_queued)}

    @app.post("/api/jobs/clear")
    def clear_jobs():
        """Forget failed, skipped, cancelled and undone jobs (done jobs keep their Undo)."""
        return {"cleared": job_call(runner.clear_history)}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: int):
        j = runner.get(job_id)
        if not j:
            raise HTTPException(404, "No such job.")
        return j

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: int):
        return job_call(runner.cancel, job_id)

    @app.post("/api/jobs/{job_id}/undo")
    def undo_job(job_id: int):
        return job_call(runner.undo, job_id)

    @app.post("/api/jobs/{job_id}/retry")
    def retry_job(job_id: int):
        """Queue a failed/cancelled job again (same id). A shrink with kept chunks resumes from them."""
        return job_call(runner.retry, job_id)

    @app.post("/api/jobs/{job_id}/resume")
    def resume_job(job_id: int):
        return job_call(runner.retry, job_id)

    @app.post("/api/jobs/{job_id}/clip-result")
    def clip_result(job_id: int, body: dict):
        """'I played the test clip on this TV and ...' -> that TV's settings, then every verdict again (2.8)."""
        from ..actions import apply_clip_result
        j = runner.get(job_id)
        if not j:
            raise HTTPException(404, "No such job.")
        if j["action"] != "test-clip" or j["state"] != "done":
            raise HTTPException(409, "That isn't a finished test clip.")
        if sc.snapshot()["running"]:
            raise HTTPException(409, "Wait for the scan to finish, then answer.")
        with settings.edit():
            setups = json.loads(json.dumps(settings["setups"]))  # change a copy; save only if it all checks out
            change = job_call(apply_clip_result, setups, str(body.get("setup_id") or ""),
                              (j.get("result") or {}).get("test", ""), str(body.get("outcome") or ""))
            try:
                clean = validate_setups(setups)
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
            settings.data["setups"] = clean
        result = dict(j.get("result") or {})
        result.setdefault("answers", []).append({"setup_id": body.get("setup_id"), "outcome": body.get("outcome"), "change": change})
        with conn() as c:
            db.job_update(c, job_id, result=result)
            n = scanner.reanalyze(c, settings, only_stale=False)
        return {"change": change, "setups": clean, "reanalyzed": n}

    @app.delete("/api/test-clips")
    def delete_test_clips():
        """Remove the clips ReelDeal made (and only those: each one is named in a finished test-clip job)."""
        from ..actions import TEST_CLIP_DIR
        with conn() as c:
            rows = [db.job_get(c, r[0]) for r in c.execute("SELECT id FROM jobs WHERE action = 'test-clip' AND state = 'done'")]
        removed, folders = [], set()
        for j in rows:
            clip = (j.get("result") or {}).get("clip")
            if not clip or Path(clip).parent.name != TEST_CLIP_DIR:
                continue
            try:
                Path(clip).unlink()
                removed.append(clip)
            except FileNotFoundError:
                pass
            except OSError as e:
                raise HTTPException(409, f"Couldn't remove {Path(clip).name}: {e.strerror or e}") from e
            folders.add(Path(clip).parent)
        for d in folders:
            try:
                d.rmdir()  # only if empty: anything you put there yourself stays
            except OSError:
                pass
        return {"removed": removed}

    app.state.scanner = sc
    app.state.settings = settings
    app.state.jobs = runner
    return app
