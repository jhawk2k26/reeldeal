from fastapi.testclient import TestClient

from reeldeal import db, plex
from reeldeal.config import Settings
from reeldeal.jobs import JobRunner
from reeldeal.web.server import create_app


def test_playback_gate(tmp_path, monkeypatch):
    settings = Settings(tmp_path)
    settings.data["plex"] = {"pause": True, "token": "fake"}
    runner = JobRunner(tmp_path / "library.db", settings, tmp_path)
    jid = runner.submit(None, "test-clip")["id"]
    assert runner.playback_hold() == "checking"
    def check(response, expected):
        def request(url, token):
            assert url.endswith("/status/sessions") and token == "fake"
            if response is None:
                raise TimeoutError
            return {"MediaContainer": response}
        monkeypatch.setattr(plex, "_request", request)
        runner.poll_playback()
        assert runner.playback_hold() == expected
        if expected:
            assert runner.should_pause(jid) and not runner._start_ready()
    check({"size": 1, "Metadata": [{"Player": {"state": "playing"}}]}, "playing")
    check(None, "unavailable")
    check({}, "unavailable")
    runner.control({"action": "pause"})
    check({"size": 0}, None)
    assert runner.should_pause(jid)
    runner.control({"action": "resume"})
    assert not runner.should_pause(jid)
    runner.control({"action": "pause", "id": jid})
    check({"Metadata": [{"Player": {"state": "paused"}}]}, None)
    assert runner.should_pause(jid)
    settings.data["plex"] = dict(settings.data["plex"])
    assert runner.playback_hold() == "checking"


def test_automation_api(tmp_path, monkeypatch):
    monkeypatch.setattr(plex, "playback", lambda cfg: "playing")
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1", headers={"X-ReelDeal": "1"}) as c:
        path = "/api/automation"
        assert c.get(path).json() == {"pause": False, "watch": False}
        assert c.put(path, json={"pause": True}).status_code == 400
        assert c.put(path, json={"watch": 1}).status_code == 400
        c.put("/api/plex", json={"token": "fake"})
        assert c.put(path, json={"pause": True}).json()["pause"]
        assert c.put(path, json={"watch": True}).json()["watch"]
        c.put("/api/plex", json={"token": ""})
        assert not c.get(path).json()["pause"]
    assert Settings(tmp_path).data["watch"]

def test_monitor_stability_and_exclusions(tmp_path, monkeypatch):
    import os
    from reeldeal.scanner import FolderMonitor
    settings = Settings(tmp_path)
    root = tmp_path / "media"
    settings.data["sources"] = [{"path": str(root), "display": str(root)}]
    settings["scan"]["min_size_mb"] = 0
    settings["jobs"].update(work_dir=str(tmp_path / "mapped"), quarantine_name="vault")
    monkeypatch.setattr("reeldeal.scanner.resolve", lambda path: {"path": str(root / "working")})
    db_path = tmp_path / "library.db"
    conn = db.connect(db_path)
    monitor = FolderMonitor(db_path, settings)
    seen = []

    def write(name):
        p = root / name
        p.parent.mkdir(exist_ok=True, parents=True)
        p.write_bytes(b"new")
        os.utime(p, (100, 100))
        return p

    def probe(src, path, size, mtime):
        seen.append(path)
        return dict(root=str(root), path=path, display_path=path, size=size, mtime=mtime,
                    status="ok", probe_version=1, analysis_version=1, row={}, scanned_at=1)

    monkeypatch.setattr(monitor, "_probe", probe)
    for name in ["vault/a.mp4", ".reeldeal-quarantine/a.mp4", "working/job-2/a.mp4",
                 "ReelDeal Test Clips/a.mp4", "a.partial.mp4", "a.mkv.part", "a.reeldeal-tmp.mp4"]:
        write(name)
    clip = write("new.mp4")
    monitor.poll()
    settings.data["watch"] = True
    monitor.poll()
    clip.write_bytes(b"growing")
    os.utime(clip, (101, 101))
    monitor.poll()
    assert not seen
    monitor.poll()
    monitor.poll()
    assert seen == [str(clip)]
    write("another.mp4")
    monitor.poll()
    def change_role(*args):
        settings["sources"][0]["role"] = "footage"
        return probe(*args)
    monkeypatch.setattr(monitor, "_probe", change_role)
    monitor.poll()
    assert len(seen) == 2
    root.rename(tmp_path / "offline")
    monitor.poll()
    assert len(db.index_for_root(conn, str(root))) == 1
    conn.close()


def test_startup_dry_run():
    import subprocess
    import sys
    if sys.platform != "win32":
        import pytest
        pytest.skip("Windows only")
    for mode in ("Enable", "Disable"):
        subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                        "Startup.ps1", mode, "-WhatIf"], check=True, timeout=20)
    # Shadow all registry operations in a disposable PowerShell process.
    script = r"""
    $ErrorActionPreference = 'Stop'
    $env:REELDEAL_DATA = $null
    function Test-Path { param($LiteralPath) return $global:exists }
    function New-Item { param($Path) $global:exists=$true }
    function Get-ItemProperty { param($LiteralPath,$ErrorAction) return @{ReelDeal=$global:testValue} }
    function New-ItemProperty { param($LiteralPath,$Name,$PropertyType,$Value,[switch]$Force) $global:testValue=$Value }
    function Remove-ItemProperty { param($LiteralPath,$Name) $global:testValue=$null }
    .\Startup.ps1 Enable
    if (!$global:exists -or $global:testValue -notlike '*-File "*run.ps1"') {throw 'Bad startup command'}
    .\Startup.ps1 Disable
    if ($global:testValue) {throw 'Not disabled'}
    $global:testValue='other'
    try { .\Startup.ps1 Enable } catch { if ($_.Exception.Message -notlike '*different ReelDeal*') {throw} }
    if ($global:testValue -ne 'other') {throw 'Overwrite'}
    exit 0
    """
    subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                   check=True, timeout=20)
