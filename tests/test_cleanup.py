"""0.4 clean-up: deleting originals from quarantine and spare copies of duplicate movies.
Everything lives under tmp_path; nothing real is ever touched."""

import json
import os
import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from reeldeal import db
from reeldeal.web import cleanup_api
from reeldeal.web.server import create_app

H = {"X-ReelDeal": "1"}
Q = ".reeldeal-quarantine"


@pytest.fixture()
def env(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    (data / "settings.json").write_text(json.dumps({
        "scan": {"min_size_mb": 0},
        "sources": [{"display": "M:\\", "path": str(lib), "enabled": True}],
    }), encoding="utf-8")
    app = create_app(data)
    db_path = data / "library.db"

    @contextmanager
    def conn():
        c = db.connect(db_path, init=False)
        try:
            yield c
        finally:
            c.close()

    if not any(getattr(r, "path", None) == "/api/cleanup/quarantine" for r in app.routes):
        cleanup_api.register(app, app.state.settings, conn, app.state.jobs)
    with TestClient(app, base_url="http://127.0.0.1:8795") as client:
        yield {"client": client, "lib": lib, "conn": conn}


def write(path, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def add_file(c, path, title="Some Movie", year=2020, kind="movie", status="ok", size=None):
    st = os.stat(path)
    size = st.st_size if size is None else size
    row = {"status": status, "kind": kind, "title": title, "year": year, "size": size, "res": "1080p",
           "hdr": "SDR", "codec_name": "h264", "audio": "AC-3 5.1", "path": str(path)}
    db.upsert(c, {"root": str(path.parent), "path": str(path), "display_path": str(path), "size": size,
                  "mtime": st.st_mtime, "status": status, "probe_version": 0, "analysis_version": 0,
                  "name": {}, "media": {}, "analysis": {}, "row": row, "raw": None, "error": None,
                  "scanned_at": time.time()})
    return c.execute("SELECT id FROM files WHERE path = ?", (str(path),)).fetchone()[0]


def add_job(c, file_id, state="done", undo=None, action="shrink"):
    """Insert straight into the table (job_create would queue it and the runner would pick it up)."""
    with db._write_lock:
        cur = c.execute("INSERT INTO jobs (file_id, action, params, state, created, result, undo) VALUES (?, ?, '{}', ?, ?, ?, ?)",
                        (file_id, action, state, time.time(), json.dumps({"size_before": 1}), json.dumps(undo) if undo else None))
        c.commit()
        return cur.lastrowid


def swapped(env, rel, orig_size=5000, new_size=2000):
    """A finished swap: the new file at lib/rel, the original in quarantine, and its done job with Undo."""
    lib = env["lib"]
    new = write(lib / rel, new_size)
    q = write(lib / Q / rel, orig_size)
    (lib / Q / ".plexignore").write_text("*\n", encoding="utf-8")
    with env["conn"]() as c:
        fid = add_file(c, new)
        jid = add_job(c, fid, undo={"original": str(new), "quarantine": str(q)})
    return new, q, jid


def test_quarantine_listing_links_jobs(env):
    lib = env["lib"]
    new, q, jid = swapped(env, os.path.join("Some Movie (2020)", "Some Movie (2020).mkv"))
    orphan = write(lib / Q / "Old Thing.mkv", 9000)
    undone = write(lib / Q / "Other.reeldeal-undone.mkv", 100)
    r = env["client"].get("/api/cleanup/quarantine")
    assert r.status_code == 200
    body = r.json()
    assert [i["path"] for i in body["items"]] == [str(orphan), str(q), str(undone)]  # biggest first, no .plexignore
    assert body["total"] == 9000 + 5000 + 100
    linked = body["items"][1]
    assert linked["linked"] and linked["job_id"] == jid and linked["action"] == "shrink"
    assert linked["replacement"] == str(new) and linked["replacement_exists"] is True
    assert linked["title"] == "Some Movie (2020).mkv"
    assert linked["display"] == "M:\\" + Q + "\\Some Movie (2020)\\Some Movie (2020).mkv"
    assert body["items"][0]["linked"] is False and body["items"][0]["job_id"] is None
    assert body["items"][2]["undone_copy"] is True and body["items"][0]["undone_copy"] is False


def test_quarantine_delete_clears_undo(env):
    new, q, jid = swapped(env, os.path.join("Some Movie (2020)", "Some Movie (2020).mkv"))
    r = env["client"].post("/api/cleanup/quarantine/delete", json={"paths": [str(q)], "confirm": "DELETE"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json() == {"deleted": [str(q)], "freed": 5000, "refused": []}
    assert not q.exists() and new.exists()
    assert not q.parent.exists()                                      # emptied subfolder removed
    assert (env["lib"] / Q / ".plexignore").exists()                  # quarantine root stays
    with env["conn"]() as c:
        job = db.job_get(c, jid)
    assert job["undo"] is None and job["result"]["original_deleted"] > 0 and job["result"]["size_before"] == 1
    assert env["client"].get("/api/cleanup/quarantine").json()["items"] == []


def test_bad_confirm_is_400(env):
    new, q, _ = swapped(env, "A (2001).mkv")
    c = env["client"]
    for confirm in (None, "delete", "DELETE ", "yes"):
        assert c.post("/api/cleanup/quarantine/delete", json={"paths": [str(q)], "confirm": confirm}, headers=H).status_code == 400
        assert c.post("/api/cleanup/duplicates/delete", json={"file_id": 1, "confirm": confirm}, headers=H).status_code == 400
    assert c.post("/api/cleanup/quarantine/delete", json={"paths": "nope", "confirm": "DELETE"}, headers=H).status_code == 400
    assert c.post("/api/cleanup/quarantine/delete", json={"paths": [str(q)], "confirm": "DELETE"}).status_code == 403  # no header
    assert q.exists()


def test_paths_outside_quarantine_are_refused(env, tmp_path):
    lib = env["lib"]
    new, q, _ = swapped(env, os.path.join("Some Movie (2020)", "Some Movie (2020).mkv"))
    loose = write(lib / "Loose (1999).mkv", 10)
    sneaky = write(lib / "Sneaky (2005).mkv", 10)
    outside = write(tmp_path / "elsewhere.mkv", 10)
    tricks = [str(loose), str(outside), str(new),
              os.path.join(str(lib / Q), "..", "Sneaky (2005).mkv"),    # climbs out of quarantine
              str(lib / Q),                                              # the quarantine folder itself
              str(lib / Q / ".plexignore"),
              str(lib / Q / "not-there.mkv")]
    r = env["client"].post("/api/cleanup/quarantine/delete", json={"paths": tricks, "confirm": "DELETE"}, headers=H)
    assert r.status_code == 200
    body = r.json()
    assert body["deleted"] == [] and body["freed"] == 0
    assert [x["path"] for x in body["refused"]] == tricks and all(x["why"] for x in body["refused"])
    assert loose.exists() and sneaky.exists() and outside.exists() and new.exists() and q.exists()
    assert (lib / Q / ".plexignore").exists()


def test_quarantine_only_copy_refused(env):
    new, q, jid = swapped(env, "Gone Movie (2010).mkv")
    new.unlink()  # the replacement vanished: the quarantined original may be the last copy
    item = env["client"].get("/api/cleanup/quarantine").json()["items"][0]
    assert item["linked"] and item["replacement_exists"] is False
    r = env["client"].post("/api/cleanup/quarantine/delete", json={"paths": [str(q)], "confirm": "DELETE"}, headers=H)
    assert r.json()["deleted"] == [] and "only copy" in r.json()["refused"][0]["why"]
    assert q.exists()
    with env["conn"]() as c:
        assert db.job_get(c, jid)["undo"] is not None


def dupes(env):
    lib = env["lib"]
    big = write(lib / "Some Movie (2020) 2160p.mkv", 3000)
    small = write(lib / "Some Movie (2020) 720p.mkv", 1000)
    other = write(lib / "Lonely (2000).mkv", 500)
    with env["conn"]() as c:
        ids = add_file(c, big), add_file(c, small), add_file(c, other, title="Lonely", year=2000)
    return big, small, ids


def test_duplicate_listing_and_delete(env):
    big, small, (big_id, small_id, _) = dupes(env)
    groups = env["client"].get("/api/cleanup/duplicates").json()["groups"]
    assert len(groups) == 1
    g = groups[0]
    assert g["title"] == "Some Movie" and g["year"] == 2020 and g["size"] == 4000
    assert [f["id"] for f in g["files"]] == [big_id, small_id]
    assert all(f["exists"] and not f["busy"] for f in g["files"])
    assert g["files"][0]["codec_name"] == "h264" and g["files"][0]["path"] == str(big)
    r = env["client"].post("/api/cleanup/duplicates/delete", json={"file_id": small_id, "confirm": "DELETE"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json() == {"deleted": str(small), "freed": 1000, "kept": [str(big)]}
    assert not small.exists() and big.exists()
    with env["conn"]() as c:
        assert db.get(c, small_id) is None and db.get(c, big_id) is not None
    assert env["client"].get("/api/cleanup/duplicates").json()["groups"] == []
    # the one left isn't a duplicate any more
    r = env["client"].post("/api/cleanup/duplicates/delete", json={"file_id": big_id, "confirm": "DELETE"}, headers=H)
    assert r.status_code == 409 and big.exists()


def test_duplicate_only_copy_left(env):
    big, small, (big_id, small_id, _) = dupes(env)
    big.unlink()  # gone from disk, but the scan still lists it
    assert [f["exists"] for f in env["client"].get("/api/cleanup/duplicates").json()["groups"][0]["files"]] == [False, True]
    r = env["client"].post("/api/cleanup/duplicates/delete", json={"file_id": small_id, "confirm": "DELETE"}, headers=H)
    assert r.status_code == 409 and "only copy" in r.json()["detail"]
    assert small.exists()


def test_duplicate_busy_unknown_and_changed(env):
    big, small, (big_id, small_id, _) = dupes(env)
    c = env["client"]
    assert c.post("/api/cleanup/duplicates/delete", json={"file_id": 99999, "confirm": "DELETE"}, headers=H).status_code == 404
    with env["conn"]() as conn:
        add_job(conn, small_id, state="running")
    assert c.get("/api/cleanup/duplicates").json()["groups"][0]["files"][1]["busy"] is True
    r = c.post("/api/cleanup/duplicates/delete", json={"file_id": small_id, "confirm": "DELETE"}, headers=H)
    assert r.status_code == 409 and "job" in r.json()["detail"]
    assert small.exists()
    big.write_bytes(b"y" * 3500)  # changed since the scan
    r = c.post("/api/cleanup/duplicates/delete", json={"file_id": big_id, "confirm": "DELETE"}, headers=H)
    assert r.status_code == 409 and "changed" in r.json()["detail"]
    assert big.exists()
