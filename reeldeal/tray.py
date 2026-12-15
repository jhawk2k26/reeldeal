"""ReelDeal in the system tray:  python -m reeldeal.tray  (pythonw on Windows, so there's no console).

The menu: Open ReelDeal, Start/Stop server, Start with Windows (or "Start at login"), Quit.
The server runs as a child process, so Stop really stops it. On Linux the tray needs a desktop session
with a tray/AppIndicator area; without one (`--check` says why) the launcher just starts the app instead.
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import APP_NAME, __version__
from .__main__ import _already_running, open_window
from .config import DEFAULT_PORT, PROJECT_DIR, data_dir

IS_WIN = sys.platform == "win32"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def python_exe(gui: bool) -> str:
    """pythonw.exe for things without a console (shortcuts, the tray); python.exe for the server child."""
    exe = Path(sys.executable)
    if IS_WIN:
        want = "pythonw.exe" if gui else "python.exe"
        alt = exe.with_name(want)
        if alt.exists():
            return str(alt)
    return str(exe)


def autostart_label() -> str:
    return "Start with Windows" if IS_WIN else "Start at login"


def autostart_path() -> Path:
    if IS_WIN:
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        return base / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / f"{APP_NAME}.lnk"
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "autostart" / "reeldeal.desktop"


def desktop_entry(exec_line: str, icon: str = "", autostart: bool = False) -> str:
    lines = ["[Desktop Entry]", "Type=Application", f"Name={APP_NAME}",
             "Comment=Understand, fix and shrink your video library", f"Exec={exec_line}",
             "Terminal=false", "Categories=AudioVideo;Video;"]
    if icon:
        lines.append(f"Icon={icon}")
    if autostart:
        lines.append("X-GNOME-Autostart-enabled=true")
    return "\n".join(lines) + "\n"


def make_shortcut(lnk: Path, target: str, args: str, workdir: str, icon: str = "") -> None:
    """A Windows .lnk via the WScript.Shell COM object (no admin, no pywin32). Values go in env vars: no quoting bugs."""
    env = {**os.environ, "RD_LNK": str(lnk), "RD_TARGET": target, "RD_ARGS": args, "RD_DIR": workdir, "RD_ICON": icon}
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:RD_LNK);$s.TargetPath=$env:RD_TARGET;"
          "$s.Arguments=$env:RD_ARGS;$s.WorkingDirectory=$env:RD_DIR;if($env:RD_ICON){$s.IconLocation=$env:RD_ICON};$s.Save()")
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env, check=True,
                   capture_output=True, creationflags=_NO_WINDOW)


def set_autostart(on: bool, path: Path | None = None) -> None:
    p = path or autostart_path()
    if not on:
        p.unlink(missing_ok=True)
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    icon = PROJECT_DIR / ("reeldeal.ico" if IS_WIN else "reeldeal.png")
    if IS_WIN:
        make_shortcut(p, python_exe(gui=True), "-m reeldeal.tray --no-open", str(PROJECT_DIR), str(icon) if icon.exists() else "")
    else:
        p.write_text(desktop_entry(f'"{sys.executable}" -m reeldeal.tray --no-open', str(icon) if icon.exists() else "", autostart=True))


def menu_spec(running: bool, owned: bool, autostart: bool) -> list[dict]:
    """What the menu shows for a given state (kept free of pystray so it can be tested headless)."""
    return [
        {"key": "open", "label": "Open ReelDeal", "enabled": True, "default": True},
        {"key": "start", "label": "Start server", "enabled": not running},
        {"key": "stop", "label": "Stop server", "enabled": owned},
        {"key": "autostart", "label": autostart_label(), "enabled": True, "checked": autostart},
        {"key": "quit", "label": "Quit", "enabled": True},
    ]


def make_icon(size: int = 64):
    """A film reel drawn with Pillow (no image files to ship)."""
    from PIL import Image, ImageDraw

    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    s = size / 64
    d.ellipse((2 * s, 2 * s, 62 * s, 62 * s), fill=(229, 160, 13, 255))
    for cx, cy in ((32, 16), (48, 32), (32, 48), (16, 32)):
        d.ellipse(((cx - 7) * s, (cy - 7) * s, (cx + 7) * s, (cy + 7) * s), fill=(30, 30, 30, 255))
    d.ellipse((28 * s, 28 * s, 36 * s, 36 * s), fill=(30, 30, 30, 255))
    return im


def write_icon(path: Path) -> None:
    im = make_icon(256)
    if path.suffix.lower() == ".ico":
        im.save(path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (256, 256)])
    else:
        im.save(path)


def tray_problem() -> str | None:
    """Why a tray icon can't be shown here, or None if it can."""
    if not IS_WIN and sys.platform != "darwin" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return "no desktop session (DISPLAY/WAYLAND_DISPLAY not set)"
    try:
        import pystray  # noqa: F401  (on Linux this picks the AppIndicator or X11 backend at import)
    except Exception as e:  # missing package, or no usable backend
        return f"pystray unavailable: {e}"
    return None


class Server:
    """The ReelDeal web server as a child process."""

    def __init__(self, port: int):
        self.port = port
        self.proc: subprocess.Popen | None = None

    def owned(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def running(self) -> bool:
        return self.owned() or _already_running(self.port)

    def start(self) -> None:
        if self.running():
            return
        log = open(data_dir() / "server.log", "ab")
        kw = {"creationflags": _NO_WINDOW} if IS_WIN else {"start_new_session": True}
        self.proc = subprocess.Popen([python_exe(gui=False), "-m", "reeldeal", "--no-window", "--port", str(self.port)],
                                     cwd=str(PROJECT_DIR), stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kw)

    def wait_ready(self, timeout: float = 30) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if _already_running(self.port):
                return True
            if self.proc is not None and self.proc.poll() is not None:
                return False
            time.sleep(0.5)
        return False

    def stop(self) -> None:
        """Stop the server we started, and whatever it started (ffmpeg encodes)."""
        if not self.owned():
            return
        p = self.proc
        if IS_WIN:
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, creationflags=_NO_WINDOW)
        else:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except OSError:
                p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
        self.proc = None


def run_tray(port: int, open_now: bool) -> int:
    import pystray

    server = Server(port)
    url = f"http://127.0.0.1:{port}/"
    state = {"running": False}

    def refresh():
        while True:
            state["running"] = server.running()
            icon.title = f"ReelDeal {__version__} - " + ("running" if state["running"] else "stopped")
            icon.update_menu()
            time.sleep(3)

    def act(key):
        def handler(_icon, _item):
            if key == "open":
                if not server.running():
                    server.start()
                    server.wait_ready()
                open_window(url)
            elif key == "start":
                server.start()
                server.wait_ready()
            elif key == "stop":
                server.stop()
            elif key == "autostart":
                set_autostart(not autostart_path().exists())
            elif key == "quit":
                server.stop()
                icon.stop()
                return
            state["running"] = server.running()
            icon.update_menu()
        return handler

    def item(key):
        def spec():
            return next(s for s in menu_spec(state["running"], server.owned(), autostart_path().exists()) if s["key"] == key)
        return pystray.MenuItem(spec()["label"], act(key), default=spec().get("default", False),
                                enabled=lambda _i: spec()["enabled"],
                                checked=(lambda _i: spec()["checked"]) if key == "autostart" else None)

    icon = pystray.Icon("ReelDeal", make_icon(), f"ReelDeal {__version__}",
                        menu=pystray.Menu(*(item(k) for k in ("open", "start", "stop", "autostart", "quit"))))

    def setup(ic):
        ic.visible = True
        server.start()
        if server.wait_ready() and open_now:
            open_window(url)
        threading.Thread(target=refresh, daemon=True).start()

    icon.run(setup=setup)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="reeldeal.tray", description=f"ReelDeal {__version__} tray icon")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-open", action="store_true", help="start the server but don't open a window")
    ap.add_argument("--check", action="store_true", help="exit 0 if a tray icon can be shown here, else 1")
    ap.add_argument("--write-icon", metavar="PATH", help="write the app icon (.ico or .png) and exit")
    args = ap.parse_args(argv)

    if args.write_icon:
        write_icon(Path(args.write_icon))
        return 0
    problem = tray_problem()
    if args.check:
        print(problem or "tray available")
        return 1 if problem else 0
    if problem:  # no tray here: just run the app the normal way
        print(f"No tray icon ({problem}); starting ReelDeal without it.", file=sys.stderr)
        sys.argv = ["reeldeal", "--port", str(args.port)] + (["--no-window"] if args.no_open else [])
        from .__main__ import main as app_main
        return app_main()
    return run_tray(args.port, open_now=not args.no_open)


if __name__ == "__main__":
    sys.exit(main())