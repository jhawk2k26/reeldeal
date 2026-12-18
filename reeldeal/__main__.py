"""python -m reeldeal  ->  start the local app and open it in a window."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

from . import __version__
from .config import DEFAULT_PORT


def _already_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1.5) as r:
            return "version" in json.loads(r.read())
    except Exception:
        return False


def open_window(url: str) -> None:
    """Edge in app mode looks like a real app window (no tabs/address bar); fall back to the browser."""
    if sys.platform == "win32":
        for exe in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"):
            if os.path.exists(exe):
                subprocess.Popen([exe, f"--app={url}", "--window-size=1500,950"], creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
                return
    webbrowser.open(url)


def headless_scan(paths: list[str]) -> int:
    from . import config, db, sources
    from .scanner import Scanner

    data = config.data_dir()
    settings = config.Settings(data)
    srcs = [{**sources.resolve(p), "enabled": True} for p in paths]
    known = {s["path"].lower() for s in settings["sources"]}
    added = [s for s in srcs if s["path"].lower() not in known]
    if added:  # remember them, so the app can rescan them later
        settings["sources"].extend(added)
        settings.save()
    sc = Scanner(data / "library.db", settings)
    sc.start(srcs)
    try:
        while sc.snapshot()["running"]:
            s = sc.snapshot()
            print(f"\r{s['phase']:9} found {s['found']:5}  probed {s['probed']:5}/{s['to_probe']:<5} errors {s['errors']:3}", end="", flush=True)
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nstopping after the files being read right now...")
        sc.cancel()
        sc.wait()
    s = sc.snapshot()
    print(f"\n{s['phase']}: found {s['found']}, probed {s['probed']}, unchanged {s['unchanged']}, "
          f"incomplete {s['incomplete']}, errors {s['errors']}, removed {s['removed']} in {s['elapsed']}s. {s['message']}")
    for e in s["recent_errors"][-10:]:
        print(f"  ! {e['path']}: {e['error']}")
    conn = db.connect(data / "library.db")
    print(f"library now holds {len(db.rows(conn))} entries")
    return 0 if s["phase"] == "done" else 1


def main() -> int:
    ap = argparse.ArgumentParser(allow_abbrev=False, prog="reeldeal", description=f"ReelDeal {__version__}")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-window", action="store_true", help="don't open a window")
    ap.add_argument("--scan", nargs="+", metavar="PATH", help="scan these folders/drives without the UI, then exit")
    options = ap.add_mutually_exclusive_group()
    options.add_argument("--check-update", action="store_true", help="check for updates and exit")
    options.add_argument("--upgrade", action="store_true", help="back up and fast-forward clean main")
    args = ap.parse_args()

    from . import config, update
    data = config.data_dir().resolve()
    try:
        with update.session(update.ROOT, args.upgrade), update.session(data, args.upgrade):
            if args.check_update or args.upgrade:
                update.run(data, args.upgrade)
                return 0
            return launch(args)
    except (RuntimeError, OSError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        print(f"ReelDeal stopped: {exc}", file=sys.stderr)
        return 1


def launch(args) -> int:

    if args.scan:
        return headless_scan(args.scan)

    url = f"http://127.0.0.1:{args.port}/"
    if _already_running(args.port):
        print(f"ReelDeal is already running at {url}")
        if not args.no_window:
            open_window(url)
        return 0

    import uvicorn

    from .web.server import create_app

    from .jobs import JobError
    try:
        app = create_app()
    except JobError as exc:
        print(str(exc))
        return 1
    if not args.no_window:
        threading.Timer(1.5, open_window, args=(url,)).start()
    print(f"ReelDeal {__version__} running at {url}  (Ctrl+C to stop)")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
