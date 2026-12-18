import hashlib
import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reeldeal import sources
from reeldeal.web import encode_api, server
from tools.setup import media, packages


@pytest.mark.parametrize("host,code,fail_again", [
    ("api.github.com", 20, False), ("github.com", 20, False),
    ("github.com", 20, True), ("github.com", 62, False), ("example.org", 20, False)])
def test_missing_issuer(monkeypatch, host, code, fail_again):
    import ssl
    import urllib.error
    from unittest.mock import Mock, call

    url = f"https://{host}/release"
    reason = ssl.SSLCertVerificationError()
    reason.verify_code = code
    error = urllib.error.URLError(reason)
    response = io.BytesIO(b"ok")
    request = Mock(side_effect=[error, error if fail_again else response])
    head = Mock()
    create_context = Mock()
    events = Mock()
    events.attach_mock(head, "head")
    events.attach_mock(create_context, "context")
    monkeypatch.setattr(ssl, "create_default_context", create_context)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("SystemRoot", "Windows")
    monkeypatch.setattr(media.urllib.request, "urlopen", request)
    monkeypatch.setattr(subprocess, "run", head)
    retry = code == 20 and host != "example.org"
    if retry and not fail_again:
        assert media.open_release(url, 30) is response
    else:
        with pytest.raises(urllib.error.URLError):
            media.open_release(url, 30)
    assert request.call_count == 1 + retry
    assert head.call_count == int(retry)
    assert request.call_args_list[0] == call(url, timeout=30)
    assert create_context.call_count == int(retry)
    if retry:
        args = head.call_args.args[0]
        assert args[1] == "-q" and "--head" in args and "--location" in args and args[-1] == url
        assert "=https" in args and "--insecure" not in args and head.call_args.kwargs["check"]
        assert events.mock_calls[-1] == call.context()
        request.assert_called_with(url, timeout=30, context=create_context.return_value)


def test_release_success_uses_normal_opener(monkeypatch):
    from unittest.mock import Mock

    url = "https://github.com/release"
    request = Mock()
    monkeypatch.setattr(media.urllib.request, "urlopen", request)
    monkeypatch.setattr(media.ssl, "create_default_context", Mock())
    assert media.open_release(url, 120) is request.return_value
    request.assert_called_once_with(url, timeout=120)
    media.ssl.create_default_context.assert_not_called()


def test_pins_and_pull(tmp_path):
    assert packages.ready(["requirements.txt", "requirements-dev.txt"])
    lock = tmp_path / "requirements.txt"
    for pin in ["fastapi==0", "absent-reeldeal-package==1"]:
        lock.write_text(pin)
        assert not packages.ready([lock])


@pytest.mark.parametrize("digest", [None, "", "md5:123", "sha256:" + "0" * 64])
def test_digest_required(tmp_path, monkeypatch, digest):
    monkeypatch.setattr(media.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(b"data"))
    with pytest.raises(ValueError):
        media.verified_zip(tmp_path, dict(digest=digest, size=4, browser_download_url="dummy"))
    assert not list(tmp_path.iterdir())


def test_interrupted_repair(tmp_path, monkeypatch):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        for exe in media.EXES:
            z.writestr("build/bin/" + exe, b"good")
    payload = data.getvalue()
    asset = dict(name="ffmpeg-9.1-full_build.zip", size=len(payload), browser_download_url="dummy",
                 digest="sha256:" + hashlib.sha256(payload).hexdigest())
    replies = iter([payload[:8], payload])
    def open_url(url, timeout):
        return io.BytesIO(next(replies) if url == "dummy" else json.dumps({"assets": [asset]}).encode())
    monkeypatch.setattr(media.urllib.request, "urlopen", open_url)
    folder = tmp_path / "tools/ffmpeg/bin"
    folder.mkdir(parents=True)
    probe = folder / "ffprobe.exe"
    probe.write_bytes(b"old")
    def check(path):
        if any((path / exe).read_bytes() != b"good" for exe in media.EXES):
            raise ValueError("broken")
    monkeypatch.setattr(media, "validate", check)
    with pytest.raises(ValueError, match="Incomplete"):
        media.install(tmp_path)
    assert probe.read_bytes() == b"old"
    media.install(tmp_path)
    check(folder)
    assert next(folder.parent.glob("bin.backup-*/ffprobe.exe")).read_bytes() == b"old"
    media.install(tmp_path)


def test_missing_encoder(tmp_path, monkeypatch):
    def output(cmd, **kwargs):
        return (cmd[0].stem + " version 9").encode()
    monkeypatch.setattr(subprocess, "check_output", output)
    with pytest.raises(ValueError, match="libx265"):
        media.validate(tmp_path)


def test_first_and_repeat(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "suggestions", lambda: [])
    monkeypatch.setattr(encode_api.tools, "find_tool", lambda name: name)
    def cpu_only(cmd, timeout):
        return (int(any("nvenc" in arg for arg in cmd)), b"", b"")
    monkeypatch.setattr(encode_api.tools, "_run", cpu_only)
    monkeypatch.setattr(encode_api, "capabilities", encode_api.capabilities.__wrapped__)
    data = tmp_path / "data"
    data.mkdir()
    videos = tmp_path / "videos"
    videos.mkdir()
    def client():
        return TestClient(server.create_app(data), base_url="http://127.0.0.1:8795", headers={"X-ReelDeal": "1"})
    with client() as c:
        info = c.get("/api/encoders").json()
        assert encode_api.hardware_default("sample", None) == {"hardware": "cpu"}
        assert c.post("/api/estimate", json={"file_ids": []}).json()["options"]["hardware"] == "cpu"
        assert info["defaults"]["hardware"] == "cpu"
        assert info["available"]["libx265"] and not info["available"]["av1_nvenc"]
        assert c.post("/api/sources", json={"path": str(videos)}).is_success
        assert c.post("/api/sources", json={"path": str(tmp_path / "missing")}).status_code == 400
        assert c.get("/api/plex").json()["has_token"] is False
        assert "setups" in c.get("/api/setups").json()
    with client() as c:
        assert c.get("/api/sources").json()["configured"][0]["path"] == str(videos)


def test_network_paths(monkeypatch):
    monkeypatch.setattr(sources, "IS_WIN", True)
    monkeypatch.setattr(sources, "_unc_for_drive", lambda _: r"\\nas\media")
    assert sources.resolve(r"P:\Films") == {"display": r"P:\Films", "path": r"\\nas\media\Films"}
    assert sources.resolve(r"\\nas\media\Films")["path"].rstrip("\\") == r"\\nas\media\Films"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows setup")
@pytest.mark.parametrize("windows", [True, False])
def test_prerequisite_messages(tmp_path, windows):
    import os
    env = dict(os.environ, PATH="", LOCALAPPDATA=str(tmp_path), OS="Windows_NT" if windows else "Other")
    result = subprocess.run([os.path.join(os.environ["SystemRoot"], r"System32\WindowsPowerShell\v1.0\powershell.exe"),
                             "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "tools/setup/setup-venv.ps1",
                             "-Root", tmp_path], env=env, capture_output=True, text=True)
    assert result.returncode and ("Install Python 3.14" if windows else "64-bit Windows") in result.stderr
    assert not (tmp_path / ".venv").exists()

def test_refuse_external_environment(tmp_path):
    with pytest.raises(SystemExit, match="outside"):
        packages.require_local(tmp_path)


def test_failed_directory_swap(tmp_path):
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "custom").write_bytes(b"keep")
    with pytest.raises(OSError):
        media.promote(tmp_path / "missing", folder)
    assert (folder / "custom").read_bytes() == b"keep"
