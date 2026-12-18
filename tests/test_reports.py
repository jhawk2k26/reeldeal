import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from reeldeal import db, swap
from reeldeal.web.server import create_app


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(tmp_path), base_url="http://127.0.0.1", headers={"X-ReelDeal": "1"})


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_frames(tmp_path, client):
    a, b = tmp_path / "old.mkv", tmp_path / "new.mkv"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=size=64x64:rate=10:duration=2", "-f", "lavfi", "-i",
                    "testsrc2=size=160x90:rate=10:duration=2", "-map", "0:v", "-map", "1:v", str(a)], check=True)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(a), "-map", "0:v:1",
                    "-c", "copy", str(b)], check=True)
    c = db.connect(tmp_path / "library.db")
    jid = db.job_create(c, None, "shrink", {})
    db.job_update(c, jid, state="done", undo=dict(original=str(b), quarantine=str(a),
                  new_sha256=swap.sha256_file(b), original_fingerprint=swap.fingerprint(a)))
    c.close()
    url = f"/api/jobs/{jid}/frames?seconds="
    first, other = client.get(url+"0").json(), client.get(url+"1").json()
    assert first[0] == first[1] != other[0] == other[1]
    assert client.get(url+"3").status_code == 422
    b.write_bytes(bytes(b.stat().st_size))
    assert client.get(url+"1").status_code == 409


def test_totals(tmp_path, client):
    c = db.connect(tmp_path / "library.db")
    for state, deleted in [("done", True), ("done", False), ("undone", False), ("failed", False)]:
        jid = db.job_create(c, None, "shrink", {})
        db.job_update(c, jid, state=state, lane="cpu", estimated_seconds=40, active_seconds=20,
                      undo=None if deleted else {"quarantine": "held"},
                      result=dict(size_before=100, size_after=45, duration=60, original_deleted=deleted))
    c.close()
    report = client.get("/api/report").json()
    assert report["reclaimed_bytes"] == report["pending_bytes"] == 55
    assert report["hardware"] == [{"encoder": "cpu", "jobs": 3, "speed": 3}]
    assert report["rows"][0]["estimated_s"] == 40
    assert report["rows"][2]["reclaimed_bytes"] == 0


def test_portable(tmp_path, client):
    from reeldeal.analysis.devices import EXAMPLE_SETUPS, validate_setups
    from reeldeal.config import Settings
    settings = client.app.state.settings
    settings.data.update(plex={"token": "SECRET"}, setups=validate_setups(EXAMPLE_SETUPS),
                         jobs={"work_dir": "SECRET"})
    settings["scan"]["workers"] = 3
    backup = client.get("/api/preferences")
    assert "SECRET" not in backup.text
    body = backup.json()
    settings.data["setups"] = []
    settings["scan"]["workers"] = 2
    for bad in [dict(body, plex={}), dict(body, scan=dict(body["scan"], workers=True)), dict(body, setups=[{}])]:
        assert client.put("/api/preferences", json=bad).status_code == 400
        assert settings["setups"] == []
    assert client.put("/api/preferences", json=body).status_code == 200
    saved = Settings(tmp_path)
    assert saved["plex"]["token"] == saved["jobs"]["work_dir"] == "SECRET"
    assert saved["scan"]["workers"] == 3 and saved["setups"] == body["setups"]


def test_exports(tmp_path, client):
    import csv
    c = db.connect(tmp_path / "library.db")
    for _ in range(32):
        jid = db.job_create(c, None, "add-dd", {"path": "SECRET"})
        db.job_update(c, jid, state="done", result=dict(size_before=12, size_after=14, original_deleted=1,
                                                       encoder="=SECRET"))
    c.close()
    values = client.get("/api/report.csv").text
    pdf = client.get("/api/report.pdf").content
    assert "SECRET" not in values and b"SECRET" not in pdf
    rows = list(csv.DictReader(values.splitlines()))
    assert sum(int(j["reclaimed_bytes"]) for j in rows[:-1]) == int(rows[-1]["reclaimed_bytes"]) == -64
    assert pdf.startswith(b"%PDF") and b"Reclaimed after purge: -64 bytes" in pdf and b"/Count 2" in pdf
    assert pdf[int(pdf.split(b"startxref\n")[1].splitlines()[0]):].startswith(b"xref")
