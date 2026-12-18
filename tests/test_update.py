import shutil
import sqlite3
import subprocess
import zipfile
from contextlib import closing

import pytest

import portable
from reeldeal import update


def test_portable(tmp_path):
    with zipfile.ZipFile(portable.build(tmp_path)) as archive:
        assert archive.testzip() is None
        names = {n.split("/", 1)[1] for n in archive.namelist()}
        assert names == set(portable.FILES)
        assert {"ReelDeal.cmd", "reeldeal/web/reports.py", "tools/setup/media.py"} <= names
        assert all(n.endswith((".py", ".js", ".css", ".html", ".cmd", ".ps1", ".md"))
                   or n in {"LICENSE", "requirements.txt", "reeldeal/glossary.json"} for n in names)


def test_update_requires_idle(tmp_path):
    with update.session(tmp_path), update.session(tmp_path):
        with pytest.raises(RuntimeError):
            with update.session(tmp_path, True):
                pytest.fail()


@pytest.mark.parametrize("broken", [False, "schema", "spawn"])
def test_pull_and_rollback(tmp_path, monkeypatch, broken):
    repo = tmp_path / "origin"
    root = tmp_path / "clone"
    data = tmp_path / "data"
    data.mkdir()
    repo.mkdir()
    monkeypatch.setattr(update, "REMOTE", str(tmp_path / "new.bundle"))
    monkeypatch.setattr(update, "ROOT", repo)
    git = update.git
    git("init", "-b", "main")
    git("config", "user.name", "fixture")
    git("config", "user.email", "fixture@example.invalid")
    (repo / ".gitignore").write_text("__pycache__/\n")
    pkg = repo / "reeldeal"
    pkg.mkdir()
    for name in ["__init__.py", "update.py", "db.py"]:
        shutil.copy(portable.ROOT / "reeldeal" / name, pkg)
    git("add", ".")
    git("commit", "-m", "old")
    git("bundle", "create", str(tmp_path / "old.bundle"), "--all")
    git("clone", str(tmp_path / "old.bundle"), str(root))
    with (pkg / "db.py").open("a") as f:
        f.write("\nSCHEMA += 'CREATE TABLE incoming(id);'\n")
        if broken == "schema":
            f.write("MIGRATIONS.append(('missing', 'bad', 'INTEGER'))\n")
    git("commit", "-am", "new")
    git("bundle", "create", update.REMOTE, "--all")
    new = git("rev-parse", "HEAD")
    monkeypatch.setattr(update, "ROOT", root)
    old = update.clean()
    db = data / "library.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE jobs(id INTEGER PRIMARY KEY, state TEXT, file_id INTEGER)")
        conn.execute("INSERT INTO jobs VALUES(1,'done',NULL)")
        conn.commit()
    update.run(data, False)
    assert update.clean() == old
    assert not (data / "backups").exists()
    local = root / ".gitignore"
    original = local.read_bytes()
    local.write_text("local")
    with pytest.raises(RuntimeError):
        update.run(data, True)
    assert local.read_text() == "local"
    local.write_bytes(original)
    if broken:
        if broken == "spawn":
            run = subprocess.run

            def denied(args, **kwargs):
                if args[1] == "-c":
                    raise PermissionError("simulated")
                return run(args, **kwargs)

            monkeypatch.setattr(subprocess, "run", denied)
        with pytest.raises(PermissionError if broken == "spawn" else subprocess.CalledProcessError):
            update.run(data, True)
        assert git("rev-parse", "HEAD") == old
    else:
        update.run(data, True)
        assert update.clean() == new
    backup, = (data / "backups").glob("*/library.db")
    for path in [backup, db]:
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("SELECT state FROM jobs").fetchone() == ("done",)
            migrated = path == db and not broken
            assert ("paused" in {r[1] for r in conn.execute("pragma table_info(jobs)")}) == migrated
            assert bool(conn.execute("pragma table_info(incoming)").fetchall()) == migrated
