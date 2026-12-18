"""SQLite store for scan results (one row per file)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS duplicate_purges (bytes INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS duplicate_holds (
    path TEXT PRIMARY KEY,
    original TEXT NOT NULL,
    survivor TEXT NOT NULL,
    digest TEXT NOT NULL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    root TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    display_path TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime REAL NOT NULL,
    status TEXT NOT NULL,              -- ok | broken | incomplete
    probe_version INTEGER NOT NULL DEFAULT 0,
    analysis_version INTEGER NOT NULL DEFAULT 0,
    name TEXT,                         -- parsed title/year/show/... (JSON)
    media TEXT,                        -- normalized probe (JSON)
    analysis TEXT,                     -- verdicts, playback checks... (JSON)
    row TEXT,                          -- compact list-view row (JSON)
    raw TEXT,                          -- raw ffprobe output for "nerd stats" (JSON)
    error TEXT,
    scanned_at REAL NOT NULL
);
-- Preserve file identities across cleanup, rescans and restores on existing databases.
CREATE TABLE IF NOT EXISTS retired_file_id (singleton INTEGER PRIMARY KEY, highest INTEGER NOT NULL);
CREATE TRIGGER IF NOT EXISTS remember_removed_file AFTER DELETE ON files BEGIN
    INSERT INTO retired_file_id VALUES (1, OLD.id)
    ON CONFLICT(singleton) DO UPDATE SET highest = MAX(highest, OLD.id);
END;
CREATE INDEX IF NOT EXISTS idx_files_root ON files(root);
CREATE TABLE IF NOT EXISTS ignored (   -- videos you said can't be fixed: they stop counting as problems
    path TEXT PRIMARY KEY,             -- by path, so a rescan keeps it
    size INTEGER NOT NULL,             -- a replaced file (new size) counts again
    why TEXT,
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY,
    started REAL NOT NULL,
    finished REAL,
    roots TEXT,
    found INTEGER DEFAULT 0,
    probed INTEGER DEFAULT 0,
    errors INTEGER DEFAULT 0,
    cancelled INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS queue_policy (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    paused INTEGER DEFAULT 0, start TEXT, end TEXT, max_jobs INTEGER, override_until REAL
);
INSERT OR IGNORE INTO queue_policy(singleton) VALUES(1);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    file_id INTEGER,                   -- files.id (NULL is allowed for jobs that aren't about one file)
    action TEXT NOT NULL,              -- free-fix | add-dd | sample | shrink | test-clip
    params TEXT,                       -- JSON
    state TEXT NOT NULL,               -- queued | running | verifying | swapping | done | failed | cancelled | undone
    progress REAL NOT NULL DEFAULT 0,  -- 0..1
    eta_sec REAL,
    speed REAL,                        -- x realtime
    created REAL NOT NULL,
    started REAL,
    finished REAL,
    error TEXT,
    log_tail TEXT,
    result TEXT,                       -- JSON
    undo TEXT                          -- JSON: what it takes to put the original back
);
-- Work directories and stale clients must never address a newer job after clear_history.
CREATE TABLE IF NOT EXISTS retired_job_id (singleton INTEGER PRIMARY KEY, highest INTEGER NOT NULL);
CREATE TRIGGER IF NOT EXISTS remember_removed_job AFTER DELETE ON jobs BEGIN
    INSERT INTO retired_job_id VALUES (1, OLD.id)
    ON CONFLICT(singleton) DO UPDATE SET highest = MAX(highest, OLD.id);
END;
CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state);
CREATE INDEX IF NOT EXISTS idx_jobs_file ON jobs(file_id);
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL,
    job_id INTEGER,
    file_size INTEGER NOT NULL,        -- the file as it was when sampled: a change makes the sample stale
    file_mtime REAL NOT NULL,
    created REAL NOT NULL,
    preset TEXT NOT NULL,              -- excellent | great | good
    target REAL NOT NULL,              -- VMAF the preset aims for
    encoder TEXT NOT NULL,
    cq REAL,                           -- the CQ that met the target (NULL if none did)
    passed INTEGER NOT NULL,
    model TEXT NOT NULL,               -- VMAF model the gate used
    approximate INTEGER NOT NULL,      -- HDR: VMAF isn't calibrated for PQ
    vmaf_mean REAL, vmaf_p5 REAL, vmaf_min REAL,
    projected_size INTEGER,
    elapsed REAL,
    detail TEXT                        -- JSON: every CQ tried, per-segment numbers, read speed
);
CREATE INDEX IF NOT EXISTS idx_samples_file ON samples(file_id);
CREATE TABLE IF NOT EXISTS vmaf_cache (    -- one scored sample encode per (file as it is, encoder settings, quality)
    file_id INTEGER NOT NULL,
    file_size INTEGER NOT NULL,
    file_mtime REAL NOT NULL,
    encoder TEXT NOT NULL,
    settings_key TEXT NOT NULL,        -- speed / scale / anything else that changes the encode
    q REAL NOT NULL,
    created REAL NOT NULL,
    result TEXT NOT NULL,              -- JSON: what Sampler.try_cq returned
    PRIMARY KEY (file_id, encoder, settings_key, q)
);
INSERT OR IGNORE INTO retired_file_id VALUES (1, MAX(
    COALESCE((SELECT MAX(file_id) FROM jobs), 0),
    COALESCE((SELECT MAX(file_id) FROM samples), 0),
    COALESCE((SELECT MAX(file_id) FROM vmaf_cache), 0)
));
"""

# Columns added after the first release: (table, column, type). connect() adds any that are missing.
MIGRATIONS = [
    ("jobs", "estimated_seconds", "INTEGER"),
    ("jobs", "active_seconds", "REAL"),
    ("jobs", "paused", "INTEGER NOT NULL DEFAULT 0"),
    ("jobs", "position", "INTEGER"),
    ("jobs", "attempts", "INTEGER NOT NULL DEFAULT 0"),   # runs started so far (auto-retry counts them)
    ("jobs", "not_before", "REAL"),                         # a queued retry waits until this time
    ("jobs", "lane", "TEXT"),                               # remux | gpu | cpu, chosen when it starts
    ("jobs", "stage", "TEXT"),                              # short "what it's doing now" for the UI
    ("jobs", "journal", "TEXT"),                            # JSON: the swap in flight (crash recovery)
    ("jobs", "resume", "TEXT"),                             # JSON: chunks kept for a resumable encode
]

ACTIVE_JOB_STATES = ("queued", "running", "verifying", "swapping")
_JOB_JSON = ("params", "result", "undo", "journal", "resume")

_write_lock = threading.Lock()


def connect(path: Path, init: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    if init:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        _migrate(conn)
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    have: dict[str, set] = {}
    for table, col, typ in MIGRATIONS:
        if table not in have:
            have[table] = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in have[table]:
            with _write_lock:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            have[table].add(col)


def index_for_root(conn: sqlite3.Connection, root: str) -> dict[str, tuple]:
    rows = conn.execute("SELECT path, size, mtime, probe_version, status FROM files WHERE root = ?", (root,))
    return {r["path"]: (r["size"], r["mtime"], r["probe_version"], r["status"]) for r in rows}


def upsert(conn: sqlite3.Connection, rec: dict, *, only_new=False) -> None:
    cols = ["root", "path", "display_path", "size", "mtime", "status", "probe_version", "analysis_version",
            "name", "media", "analysis", "row", "raw", "error", "scanned_at"]
    vals = [rec.get(c) for c in cols]
    for i, c in enumerate(cols):
        if c in ("name", "media", "analysis", "row", "raw") and vals[i] is not None and not isinstance(vals[i], str):
            vals[i] = json.dumps(vals[i], separators=(",", ":"))
    sql = (f"INSERT INTO files (id,{','.join(cols)}) VALUES ("
           "MAX(COALESCE((SELECT MAX(id) FROM files),0),COALESCE((SELECT highest FROM retired_file_id),0))+1,"
           f"{','.join('?' * len(cols))}) "
           "ON CONFLICT(path) DO ")
    # A manual scan or swap may have registered this path during background probing.
    sql += "NOTHING" if only_new else "UPDATE SET " + ",".join(f"{c}=excluded.{c}" for c in cols if c != "path")
    with _write_lock:
        conn.execute(sql, vals)
        conn.commit()


def delete_missing(conn: sqlite3.Connection, root: str, seen: set[str]) -> int:
    known = [r["path"] for r in conn.execute("SELECT path FROM files WHERE root = ?", (root,))]
    gone = [p for p in known if p not in seen]
    with _write_lock:
        conn.executemany("DELETE FROM files WHERE path = ?", [(p,) for p in gone])
        conn.commit()
    return len(gone)


def delete_root(conn: sqlite3.Connection, root: str) -> int:
    """Forget every file scanned under a source that was removed. Duplicates, the dashboard and the
    library are all computed from these rows, so they go with them."""
    with _write_lock:
        cur = conn.execute("DELETE FROM files WHERE root = ?", (root,))
        conn.commit()
    return cur.rowcount


def delete_file(conn: sqlite3.Connection, file_id: int) -> int:
    """Forget one file (the clean-up page deleted it from disk)."""
    with _write_lock:
        cur = conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
        conn.commit()
    return cur.rowcount


def scan_started(conn: sqlite3.Connection, roots: list[str]) -> int:
    with _write_lock:
        cur = conn.execute("INSERT INTO scans (started, roots) VALUES (?, ?)", (time.time(), json.dumps(roots)))
        conn.commit()
        return cur.lastrowid


def scan_finished(conn: sqlite3.Connection, scan_id: int, found: int, probed: int, errors: int, cancelled: bool) -> None:
    with _write_lock:
        conn.execute("UPDATE scans SET finished=?, found=?, probed=?, errors=?, cancelled=? WHERE id=?",
                     (time.time(), found, probed, errors, int(cancelled), scan_id))
        conn.commit()


IGNORED_JOIN = "LEFT JOIN ignored i ON i.path = f.path AND i.size = f.size"


def _mark_ignored(d: dict) -> dict:
    """You said this one can't be fixed: it stops counting as a problem (dashboard, filters, bulk jobs).
    What it would have been flagged for is kept in attention_hidden."""
    d["ignored"] = True
    d["attention_hidden"] = [t for t in d.get("attention") or [] if t != "ignored"]
    d["attention"] = ["ignored"]
    return d


def rows(conn: sqlite3.Connection) -> list[dict]:
    out = []
    q = (f"SELECT f.id, f.row, i.at AS ignored_at FROM files f {IGNORED_JOIN} "
         "WHERE f.row IS NOT NULL ORDER BY f.display_path")
    for r in conn.execute(q):
        d = json.loads(r["row"])
        d["id"] = r["id"]
        if r["ignored_at"] is not None:
            _mark_ignored(d)
        out.append(d)
    return out


def set_ignored(conn: sqlite3.Connection, file_id: int, on: bool, why: str | None = None) -> bool:
    """Mark (or unmark) a video as can't-fix. False if there's no such file."""
    r = conn.execute("SELECT path, size FROM files WHERE id = ?", (file_id,)).fetchone()
    if not r:
        return False
    with _write_lock:
        if on:
            conn.execute("INSERT OR REPLACE INTO ignored (path, size, why, at) VALUES (?, ?, ?, ?)",
                         (r["path"], r["size"], why, time.time()))
        else:
            conn.execute("DELETE FROM ignored WHERE path = ?", (r["path"],))
        conn.commit()
    return True


def ignored_ids(conn: sqlite3.Connection, ids: list[int]) -> set[int]:
    if not ids:
        return set()
    q = (f"SELECT f.id FROM files f JOIN ignored i ON i.path = f.path AND i.size = f.size "
         f"WHERE f.id IN ({','.join('?' * len(ids))})")
    return {r[0] for r in conn.execute(q, ids)}


def get(conn: sqlite3.Connection, file_id: int) -> dict | None:
    r = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    for c in ("name", "media", "analysis", "row", "raw"):
        if d.get(c):
            d[c] = json.loads(d[c])
    d["ignored"] = bool(ignored_ids(conn, [file_id]))
    return d


def last_scan(conn: sqlite3.Connection) -> dict | None:
    r = conn.execute("SELECT * FROM scans ORDER BY id DESC LIMIT 1").fetchone()
    return dict(r) if r else None


# ---------------------------------------------------------------- jobs
def _job(r: sqlite3.Row | None) -> dict | None:
    if not r:
        return None
    d = dict(r)
    for c in _JOB_JSON:
        d[c] = json.loads(d[c]) if d.get(c) else None
    return d


def job_create(conn: sqlite3.Connection, file_id: int | None, action: str, params: dict | None) -> int:
    with _write_lock:
        cur = conn.execute("INSERT INTO jobs (id, file_id, action, params, state, created, position) "
                           "SELECT MAX(COALESCE(MAX(id),0),COALESCE((SELECT highest FROM retired_job_id),0))+1,"
                           "?, ?, ?, 'queued', ?, COALESCE(MAX(COALESCE(position,id)),0)+1 FROM jobs",
                           (file_id, action, json.dumps(params or {}), time.time()))
        conn.commit()
        return cur.lastrowid


def job_update(conn: sqlite3.Connection, job_id: int, **fields) -> None:
    if not fields:
        return
    vals = [json.dumps(v) if k in _JOB_JSON and v is not None else v for k, v in fields.items()]
    with _write_lock:
        conn.execute(f"UPDATE jobs SET {','.join(f'{k}=?' for k in fields)} WHERE id=?", [*vals, job_id])
        conn.commit()


def job_get(conn: sqlite3.Connection, job_id: int) -> dict | None:
    return _job(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())


def jobs_active(conn: sqlite3.Connection) -> list[dict]:
    q = f"SELECT * FROM jobs WHERE state IN ({','.join('?' * len(ACTIVE_JOB_STATES))}) ORDER BY COALESCE(position,id),id"
    return [_job(r) for r in conn.execute(q, ACTIVE_JOB_STATES)]


def jobs_recent(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    q = f"SELECT * FROM jobs WHERE state NOT IN ({','.join('?' * len(ACTIVE_JOB_STATES))}) ORDER BY id DESC LIMIT ?"
    return [_job(r) for r in conn.execute(q, (*ACTIVE_JOB_STATES, limit))]


def jobs_active_under_root(conn: sqlite3.Connection, root: str) -> list[dict]:
    """Active jobs on videos from one source (removing that source must wait for them)."""
    q = (f"SELECT j.* FROM jobs j JOIN files f ON f.id = j.file_id WHERE f.root = ? "
         f"AND j.state IN ({','.join('?' * len(ACTIVE_JOB_STATES))}) ORDER BY j.id")
    return [_job(r) for r in conn.execute(q, (root, *ACTIVE_JOB_STATES))]


def jobs_resumable(conn: sqlite3.Connection, since: float) -> list[dict]:
    """Failed jobs whose work folder holds chunks a Retry can resume from (finished at or after `since`)."""
    q = "SELECT * FROM jobs WHERE state IN ('failed', 'cancelled') AND resume IS NOT NULL AND COALESCE(finished, 0) >= ?"
    return [_job(r) for r in conn.execute(q, (since,))]


def job_active_for_file(conn: sqlite3.Connection, file_id: int) -> dict | None:
    q = f"SELECT * FROM jobs WHERE file_id = ? AND (journal IS NOT NULL OR state IN ({','.join('?' * len(ACTIVE_JOB_STATES))})) LIMIT 1"
    return _job(conn.execute(q, (file_id, *ACTIVE_JOB_STATES)).fetchone())


# ---------------------------------------------------------------- samples (2.6)
def sample_add(conn: sqlite3.Connection, rec: dict) -> int:
    rec = {**rec, "detail": json.dumps(rec.get("detail") or {}, separators=(",", ":"))}
    cols = list(rec)
    with _write_lock:
        cur = conn.execute(f"INSERT INTO samples ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [rec[c] for c in cols])
        conn.commit()
        return cur.lastrowid


def sample_latest(conn: sqlite3.Connection, file_id: int, size: int | None = None, mtime: float | None = None) -> dict | None:
    """The newest sample of a file; with size/mtime, only one that still matches the file (not stale)."""
    q, args = "SELECT * FROM samples WHERE file_id = ?", [file_id]
    if size is not None:
        q += " AND file_size = ? AND ABS(file_mtime - ?) < 2"
        args += [size, mtime or 0]
    r = conn.execute(q + " ORDER BY id DESC LIMIT 1", args).fetchone()
    if not r:
        return None
    d = dict(r)
    d["detail"] = json.loads(d["detail"]) if d.get("detail") else {}
    return d


# ---------------------------------------------------------------- VMAF cache (resume v1)
def vmaf_cache_get(conn: sqlite3.Connection, file_id: int, size: int, mtime: float, encoder: str,
                   settings_key: str, q: float) -> dict | None:
    """A scored sample encode from an earlier (maybe failed) sample of the same, unchanged file."""
    r = conn.execute("SELECT result FROM vmaf_cache WHERE file_id=? AND encoder=? AND settings_key=? AND q=? "
                     "AND file_size=? AND ABS(file_mtime - ?) < 2", (file_id, encoder, settings_key, q, size, mtime)).fetchone()
    return json.loads(r["result"]) if r else None


def vmaf_cache_put(conn: sqlite3.Connection, file_id: int, size: int, mtime: float, encoder: str,
                   settings_key: str, q: float, result: dict) -> None:
    with _write_lock:
        conn.execute("INSERT OR REPLACE INTO vmaf_cache (file_id, file_size, file_mtime, encoder, settings_key, q, created, result) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (file_id, size, mtime, encoder, settings_key, q, time.time(),
                                                         json.dumps(result, separators=(",", ":"))))
        conn.commit()


def samples_valid(conn: sqlite3.Connection, file_id: int, size: int | None, mtime: float | None) -> list[dict]:
    """Every still-valid sample of a file (same size and mtime), newest first: one per encoder/preset/options."""
    out = []
    for r in conn.execute("SELECT * FROM samples WHERE file_id = ? AND file_size = ? AND ABS(file_mtime - ?) < 2 "
                          "ORDER BY id DESC", (file_id, size or 0, mtime or 0)):
        d = dict(r)
        d["detail"] = json.loads(d["detail"]) if d.get("detail") else {}
        out.append(d)
    return out
