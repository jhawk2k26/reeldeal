"""0.4 clean-up: deleting originals from quarantine and spare copies of duplicate movies.
Everything lives under tmp_path; nothing real is ever touched."""

import json
import os
import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from reeldeal import db, swap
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
        jid = add_job(c, fid, undo={"original": str(new), "quarantine": str(q),
                                    "original_fingerprint": swap.fingerprint(q),
                                    "new_sha256": swap.sha256_file(new), "new_size": new_size})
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


def test_recovered_purge_savings(env):
    _, q, jid = swapped(env, "Recovered.mkv")
    with env["conn"]() as c:
        db.job_update(c, jid, result={"note": "Recovered"})
    client = env["client"]
    assert client.get("/api/report").json()["pending_bytes"] == 3000
    client.post("/api/cleanup/quarantine/delete", json={"paths": [str(q)], "confirm": "DELETE"}, headers=H)
    report = client.get("/api/report").json()
    assert report["reclaimed_bytes"] == 3000 and report["pending_bytes"] == 0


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
    with env["conn"]() as c:
        add_file(c, write(small, 3000))
    groups = env["client"].get("/api/cleanup/duplicates").json()["groups"]
    assert len(groups) == 1
    g = groups[0]
    assert g["title"] == "Some Movie" and g["year"] == 2020 and g["size"] == 6000
    assert [f["id"] for f in g["files"]] == [big_id, small_id]
    assert all(f["exists"] and not f["busy"] for f in g["files"])
    assert g["files"][0]["codec_name"] == "h264" and g["files"][0]["path"] == str(big)
    r = env["client"].post("/api/cleanup/duplicates/delete", json={"file_id": small_id, "confirm": "DELETE"}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["freed"] == 0 and r.json()["kept"] == [str(big)]
    held = r.json()["quarantined"]
    assert os.path.exists(held)
    assert not small.exists() and big.exists()
    with env["conn"]() as c:
        assert db.get(c, small_id) is None and db.get(c, big_id) is not None
    assert env["client"].get("/api/cleanup/duplicates").json()["groups"] == []
    # the one left isn't a duplicate any more
    r = env["client"].post("/api/cleanup/duplicates/delete", json={"file_id": big_id, "confirm": "DELETE"}, headers=H)
    assert r.status_code == 409 and big.exists()
    client = env["client"]
    purge = client.post("/api/cleanup/quarantine/delete", json={"paths": [held], "confirm": "DELETE"}, headers=H)
    assert "retention" in purge.json()["refused"][0]["why"]
    small.write_bytes(b"occupied")
    assert client.post("/api/cleanup/duplicates/restore", json={"path": held}, headers=H).status_code == 409
    small.unlink()
    assert client.post("/api/cleanup/duplicates/restore", json={"path": held}, headers=H).status_code == 200
    assert small.read_bytes() == big.read_bytes() and not os.path.exists(held)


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


def test_matching_rules(env):
    from reeldeal.cleanup import compatible
    big, small, ids = dupes(env)
    with env["conn"]() as c:
        add_file(c, write(env["lib"] / "Movie Extended.mkv", 100))
        for i in range(2):
            add_file(c, write(env["lib"] / f"no-year{i}.mkv", 100), year=None)
    for endpoint, key in [("dashboard", "duplicates"), ("cleanup/duplicates", "groups")]:
        groups = env["client"].get("/api/" + endpoint).json()[key]
        assert len(groups) == 1 and groups[0]["review"]
        assert {x["id"] for x in groups[0]["files"]} == set(ids[:2])
    assert not compatible({"path": "M {imdb-tt123}"}, {"imdb_id": "tt124"})
    for key in ("duration", "tmdb_id", "fingerprint"):
        assert not compatible({key: 10}, {key: 15})


@pytest.mark.parametrize("data", [b"", b"y" * 2000])
def test_invalid_replacement(env, data):
    new, q, jid = swapped(env, "film.mkv")
    new.write_bytes(data)
    r = env["client"].post("/api/cleanup/quarantine/delete", json={"paths": [str(q)], "confirm": "DELETE"}, headers=H)
    assert r.json()["refused"] and q.exists()
    with env["conn"]() as c:
        assert db.job_get(c, jid)["undo"]


def test_duplicate_race_and_retention(env):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    big, small, ids = dupes(env)
    with env["conn"]() as c:
        add_file(c, write(small, 3000))
    client = env["client"]
    gate = Barrier(2)

    def move(fid):
        gate.wait()
        return client.post("/api/cleanup/duplicates/delete", json={"file_id": fid, "confirm": "DELETE"}, headers=H)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(move, ids[:2]))
    assert sorted(r.status_code for r in results) == [200, 409]
    assert big.exists() != small.exists()
    held = next(r.json()["quarantined"] for r in results if r.status_code == 200)
    client.app.state.settings.data["jobs"]["duplicate_retention_days"] = 0
    survivor = big if big.exists() else small
    body = {"paths": [held], "confirm": "DELETE"}
    survivor.write_bytes(b"y" * 3000)
    assert client.post("/api/cleanup/quarantine/delete", json=body, headers=H).json()["refused"]
    write(survivor, 3000)
    assert client.get("/api/report").json()["reclaimed_bytes"] == 0
    assert client.post("/api/cleanup/quarantine/delete", json=body, headers=H).json()["freed"] == 3000
    assert client.get("/api/report").json()["reclaimed_bytes"] == 3000


@pytest.mark.parametrize("data", [b"", b"y" * 3000])
def test_unverified_survivor(env, data):
    big, small, ids = dupes(env)
    with env["conn"]() as c:
        add_file(c, write(small, 3000))
    big.write_bytes(data)
    r = env["client"].post("/api/cleanup/duplicates/delete", json={"file_id": ids[1], "confirm": "DELETE"}, headers=H)
    assert r.status_code == 409 and small.read_bytes() == b"x" * 3000


def test_undo_excludes_submit_retry_cleanup_and_second_undo(env):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from reeldeal.jobs import JobError
    new, q, jid = swapped(env, "movie.mkv")
    runner = env["client"].app.state.jobs
    with env["conn"]() as c:
        fid = db.job_get(c, jid)["file_id"]
        failed = add_job(c, fid, state="failed")
    entered, release = Event(), Event()

    def pause(job, runner):
        entered.set()
        assert release.wait(10)
        return swap.undo_swap(job["undo"])

    runner.undoers["shrink"] = pause
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(runner.undo, jid)
        try:
            assert entered.wait(5)
            for fn, args in [(runner.submit, (fid, "free-fix")), (runner.retry, (failed,)), (runner.undo, (jid,))]:
                with pytest.raises(JobError) as err:
                    fn(*args)
                assert err.value.status == 409
            r = env["client"].post("/api/cleanup/quarantine/delete", json={"paths": [str(q)], "confirm": "DELETE"}, headers=H)
            assert r.status_code == 409 and q.exists()
        finally:
            release.set()
        assert pending.result()["state"] == "undone"
    assert new.stat().st_size == 5000


def test_cross_process_gate(env):
    import subprocess
    import sys
    from reeldeal.jobs import media_operation
    code = """
import sqlite3, sys
from reeldeal.jobs import JobError, media_operation
try:
    with media_operation(sqlite3.connect(sys.argv[1])):
        sys.exit(1)
except JobError as exc:
    assert exc.status == 409
"""
    with env["conn"]() as c, media_operation(c):
        subprocess.run([sys.executable, "-c", code, str(env["client"].app.state.jobs.db_path)], check=True, timeout=10)


def test_disconnect_during_purge(env, monkeypatch):
    from reeldeal import cleanup
    new, q, jid = swapped(env, "Movie.mkv")

    def disconnect(path):
        new.unlink()
        return swap.fingerprint(path)

    monkeypatch.setattr(cleanup, "fingerprint", disconnect)
    r = env["client"].post("/api/cleanup/quarantine/delete", json={"paths": [str(q)], "confirm": "DELETE"}, headers=H)
    assert r.json()["refused"] and q.exists()
    with env["conn"]() as c:
        assert db.job_get(c, jid)["undo"]


def test_retired_file_id_not_reused(env):
    with env["conn"]() as c:
        old = add_file(c, write(env["lib"] / "a.mkv", 10))
        db.delete_file(c, old)
        assert add_file(c, write(env["lib"] / "b.mkv", 10)) > old


def test_pending_journal_blocks_new_id(env):
    from reeldeal.jobs import JobError
    new, q, jid = swapped(env, "movie.mkv")
    runner = env["client"].app.state.jobs
    with env["conn"]() as c:
        old = db.job_get(c, jid)["file_id"]
        failed = add_job(c, old, state="failed")
        db.job_update(c, failed, journal={"original": str(new)})
        db.delete_file(c, old)
        fresh = add_file(c, new)
        assert fresh != old
    with pytest.raises(JobError, match="recovery"):
        runner.submit(fresh, "free-fix")
    r = env["client"].post("/api/cleanup/quarantine/delete", json={"paths": [str(q)], "confirm": "DELETE"}, headers=H)
    assert r.json()["refused"] and q.exists()


def test_denied_duplicate_move_removes_unused_hold(env, monkeypatch):
    big, small, (_, small_id, _) = dupes(env)
    with env["conn"]() as c:
        add_file(c, write(small, 3000))

    def deny(*args):
        raise PermissionError()

    monkeypatch.setattr(os, "rename", deny)
    result = env["client"].post("/api/cleanup/duplicates/delete",
                                json={"file_id": small_id, "confirm": "DELETE"}, headers=H)
    assert result.status_code == 409 and small.exists() and big.exists()
    with env["conn"]() as c:
        assert not c.execute("SELECT * FROM duplicate_holds").fetchall()
