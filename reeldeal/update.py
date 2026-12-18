"""Explicit Windows updates. Keep the previous revision and a consistent DB snapshot."""
import json
import sqlite3
import subprocess
import sys
import urllib.request
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from . import __version__

ROOT = Path(__file__).resolve().parents[1]
REMOTE = "https://github.com/jhawk2k26/reeldeal.git"


@contextmanager
def session(folder, exclusive=False):
    # Readers coexist across launches. Upgrades need both the installation and data idle.
    with closing(sqlite3.connect(folder / ".update.lock", timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN")
            lock.execute("SELECT count(*) FROM sqlite_master")
        except sqlite3.Error as exc:
            raise RuntimeError("Close other ReelDeal windows and retry.") from exc
        yield


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def clean():
    if git("branch", "--show-current") != "main" or git("status", "--porcelain", "-uall"):
        raise RuntimeError("Use a clean main branch. Save local edits and untracked files first.")
    return git("rev-parse", "HEAD")


def backup(data):
    db = data / "library.db"
    if db.exists():
        folder = data / "backups" / uuid.uuid4().hex
        folder.mkdir(parents=True)
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as source, closing(
                sqlite3.connect(folder / db.name)) as target:
            source.backup(target)
            if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("Backup integrity check failed.")
        print("Database backup:", folder)


def migrate(data):
    from . import db
    with closing(sqlite3.connect(data / "library.db", isolation_level=None)) as conn:
        conn.executescript("BEGIN IMMEDIATE;\n" + db.SCHEMA)
        db._migrate(conn)
        conn.commit()


def run(data, apply):
    if not (ROOT / ".git").exists():
        if apply:
            raise RuntimeError("ZIP install. Extract the new version separately. See README.md.")
        url = "https://api.github.com/repos/jhawk2k26/reeldeal/releases/latest"
        with urllib.request.urlopen(url, timeout=15) as response:
            print("Installed", __version__, "Latest release", json.load(response)["tag_name"])
        return
    old = clean()
    remote = git("ls-remote", "--exit-code", REMOTE, "refs/heads/main").split()[0]
    if remote == old:
        print("Already up to date.")
        return
    git("fetch", "--no-tags", REMOTE, "refs/heads/main")
    if git("rev-parse", "FETCH_HEAD") != remote:
        raise RuntimeError("Remote changed. Retry the check.")
    git("merge-base", "--is-ancestor", old, remote)
    print("Available:", git("log", "--oneline", old + ".." + remote))
    if not apply:
        return
    backup(data)
    if clean() != old:
        raise RuntimeError("Checkout changed during update.")
    git("merge", "--ff-only", "--no-overwrite-ignore", remote)
    try:
        # A fresh interpreter reads the incoming schema, never the cached old module.
        subprocess.run([sys.executable, "-c",
                        "from reeldeal.update import migrate; from pathlib import Path; "
                        "import sys; migrate(Path(sys.argv[1]))", str(data)], cwd=ROOT, check=True)
    except (OSError, subprocess.CalledProcessError):
        if clean() == remote:
            git("switch", "--no-overwrite-ignore", "-c", "rollback-" + uuid.uuid4().hex[:10], old)
            print("Migration failed. Returned to previous code on a rollback branch.")
        raise
    print("Updated. Reopen ReelDeal.cmd to refresh dependencies.")
