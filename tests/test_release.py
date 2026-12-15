"""Release packaging (tools/release/make-zip.py) and the tray helpers that don't need a desktop."""

import importlib.util
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("make_zip", ROOT / "tools" / "release" / "make-zip.py")
make_zip = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make_zip)


def test_select_excludes_dev_and_downloaded_files():
    files = ["reeldeal/__init__.py", "reeldeal/web/static/app.js", "tests/test_api.py", "tests/fixtures/x.json",
             ".devlog/a.log", "tools/ffmpeg/bin/ffmpeg.exe", "tools/dev-mcp/server.mjs", "tools/dev/calibrate.py",
             ".venv/Scripts/python.exe", "install.ps1", "install.sh", "Install ReelDeal.cmd", "requirements.txt",
             "reeldeal/__pycache__/x.cpython-314.pyc"]
    win = make_zip.select(files, "windows")
    lin = make_zip.select(files, "linux")
    assert win == ["Install ReelDeal.cmd", "install.ps1", "reeldeal/__init__.py", "reeldeal/web/static/app.js", "requirements.txt"]
    assert lin == ["install.sh", "reeldeal/__init__.py", "reeldeal/web/static/app.js", "requirements.txt"]


def test_build_archives_from_this_checkout(tmp_path):
    win, lin = make_zip.build(ROOT, tmp_path)
    ver = make_zip.version(ROOT)
    assert win.name == f"ReelDeal-{ver}-windows.zip" and lin.name == f"ReelDeal-{ver}-linux.tar.gz"
    with zipfile.ZipFile(win) as z:
        names = z.namelist()
        assert {"install.ps1", "uninstall.ps1", "run.ps1", "reeldeal/tray.py", "tools/setup/get-uv.ps1",
                "tools/setup/get-ffmpeg.ps1", "INSTALL.md"} <= set(names)
        assert not [n for n in names if n.startswith(("tests/", ".devlog/", "tools/ffmpeg/", ".venv/")) or n.endswith(".sh")]
        assert b"\r\n" in z.read("install.ps1")
    with tarfile.open(lin) as t:
        members = {m.name: m for m in t.getmembers()}
        top = f"reeldeal-{ver}/"
        for n in ("install.sh", "uninstall.sh", "tools/setup/get-ffmpeg.sh", "reeldeal/tray.py", "requirements.txt"):
            assert top + n in members
        assert members[top + "install.sh"].mode & 0o111
        assert b"\r" not in t.extractfile(top + "install.sh").read()
        assert b"\r" not in t.extractfile(top + "reeldeal/__init__.py").read()
        assert not [n for n in members if n.endswith((".ps1", ".cmd")) or "/tests/" in n]


def test_tray_menu_spec():
    from reeldeal import tray

    stopped = {s["key"]: s for s in tray.menu_spec(running=False, owned=False, autostart=False)}
    assert [*stopped] == ["open", "start", "stop", "autostart", "quit"]
    assert stopped["start"]["enabled"] and not stopped["stop"]["enabled"] and not stopped["autostart"]["checked"]
    ours = {s["key"]: s for s in tray.menu_spec(running=True, owned=True, autostart=True)}
    assert not ours["start"]["enabled"] and ours["stop"]["enabled"] and ours["autostart"]["checked"]
    other = {s["key"]: s for s in tray.menu_spec(running=True, owned=False, autostart=False)}
    assert not other["stop"]["enabled"]  # a server someone else started isn't ours to stop


def test_tray_icon_and_desktop_entry(tmp_path):
    pytest.importorskip("PIL")
    from reeldeal import tray

    tray.write_icon(tmp_path / "r.png")
    tray.write_icon(tmp_path / "r.ico")
    assert (tmp_path / "r.png").stat().st_size > 100 and (tmp_path / "r.ico").stat().st_size > 100
    e = tray.desktop_entry('"/x/python" -m reeldeal.tray', "/x/r.png", autostart=True)
    assert "Exec=\"/x/python\" -m reeldeal.tray" in e and "Icon=/x/r.png" in e and "X-GNOME-Autostart-enabled=true" in e


def test_tray_autostart_toggle(tmp_path):
    from reeldeal import tray

    p = tmp_path / ("ReelDeal.lnk" if sys.platform == "win32" else "reeldeal.desktop")
    tray.set_autostart(True, p)
    assert p.exists()
    if sys.platform != "win32":
        assert "-m reeldeal.tray --no-open" in p.read_text()
    tray.set_autostart(False, p)
    assert not p.exists()