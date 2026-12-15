"""Deleting old movies, on purpose and only when asked (0.4).

Two kinds of clean-up, both refusing anything that could be your last copy:

  * the quarantine folders: originals that a swap put aside (<source>\\<quarantine_name>\\...). Deleting one
    makes its job's Undo impossible, so it's only allowed while the new file is still in place.
  * duplicate movies: two or more scanned files with the same title and year. One copy can be deleted while
    another copy of that movie is still on disk.

Every function raises jobs.JobError with a plain-English message and an HTTP status; the API passes it on.
"""

from __future__ import annotations

import json
import os
import time
from collections import defaultdict

from . import db, sources, tools
from .jobs import JobError
from .safety import check_unchanged
from .swap import PLEXIGNORE

CONFIRM = "DELETE"
UNDONE_MARK = ".reeldeal-undone"


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def quarantine_name(settings) -> str:
    return (settings.data.get("jobs") or {}).get("quarantine_name") or ".reeldeal-quarantine"


def quarantine_dirs(settings) -> list[tuple[dict, str]]:
    """(source, its quarantine folder) for every configured source, whether or not the folder exists."""
    name = quarantine_name(settings)
    return [(s, os.path.join(s["path"], name)) for s in settings.data.get("sources") or [] if s.get("path")]


def _need_confirm(confirm) -> None:
    if confirm != CONFIRM:
        raise JobError('Deleting can\'t be undone. Send confirm: "DELETE" to go ahead.', 400)


def _done_jobs_by_quarantine(c) -> dict[str, dict]:
    """Finished swaps whose Undo still works, keyed by where their original sits in quarantine."""
    out = {}
    for r in c.execute("SELECT * FROM jobs WHERE state = 'done' AND undo IS NOT NULL ORDER BY id"):
        j = db._job(r)
        q = (j.get("undo") or {}).get("quarantine")
        if q:
            out[_norm(q)] = j
    return out


def _display_name(c, job: dict) -> str | None:
    if job.get("file_id"):
        r = c.execute("SELECT display_path FROM files WHERE id = ?", (job["file_id"],)).fetchone()
        if r and r["display_path"]:
            return os.path.basename(r["display_path"].replace("\\", os.sep))
    original = (job.get("undo") or {}).get("original")
    return os.path.basename(original.replace("\\", os.sep)) if original else None


# ---------------------------------------------------------------- quarantine
def list_quarantine(c, settings) -> dict:
    linked = _done_jobs_by_quarantine(c)
    items = []
    for src, qdir in quarantine_dirs(settings):
        if not os.path.isdir(qdir):
            continue
        for folder, _dirs, files in os.walk(qdir):
            for fn in files:
                if fn.lower() == PLEXIGNORE:
                    continue
                path = os.path.join(folder, fn)
                try:
                    st = os.stat(tools.long_path(path))
                except OSError:
                    continue
                job = linked.get(_norm(path))
                replacement = (job.get("undo") or {}).get("original") if job else None
                items.append({
                    "path": path, "display": sources.to_display(src, path), "size": st.st_size, "mtime": st.st_mtime,
                    "job_id": job["id"] if job else None, "action": job["action"] if job else None,
                    "title": (_display_name(c, job) if job else None), "replacement": replacement,
                    "replacement_exists": bool(replacement) and os.path.exists(tools.long_path(replacement)),
                    "linked": job is not None, "undone_copy": UNDONE_MARK in fn,
                })
    items.sort(key=lambda i: -i["size"])
    return {"items": items, "total": sum(i["size"] for i in items)}


def _quarantine_for(path: str, settings) -> str | None:
    """The quarantine folder `path` is strictly inside, or None."""
    n = _norm(path)
    for _src, qdir in quarantine_dirs(settings):
        q = _norm(qdir)
        if n != q and n.startswith(q.rstrip(os.sep) + os.sep):
            return qdir
    return None


def _prune_empty(path: str, qdir: str) -> None:
    """Remove folders left empty above a deleted file, up to (never including) the quarantine folder itself."""
    q = _norm(qdir)
    folder = os.path.dirname(os.path.normpath(os.path.abspath(path)))
    while _norm(folder) != q and _norm(folder).startswith(q.rstrip(os.sep) + os.sep):
        try:
            os.rmdir(tools.long_path(folder))  # only succeeds when it's empty
        except OSError:
            return
        folder = os.path.dirname(folder)


def delete_quarantined(c, settings, paths, confirm) -> dict:
    _need_confirm(confirm)
    if not isinstance(paths, list) or not paths or any(not isinstance(p, str) for p in paths):
        raise JobError("Send paths: a list of files from the quarantine folder.", 400)
    linked = _done_jobs_by_quarantine(c)
    deleted, refused, freed, seen = [], [], 0, set()
    for raw in paths:
        path = os.path.normpath(os.path.abspath(raw))
        key = _norm(path)
        if key in seen:
            continue
        seen.add(key)
        qdir = _quarantine_for(path, settings)
        if not qdir:
            refused.append({"path": raw, "why": "That file isn't inside a ReelDeal quarantine folder, so it wasn't touched."})
            continue
        if os.path.basename(path).lower() == PLEXIGNORE:
            refused.append({"path": raw, "why": "That's the note that keeps Plex out of the quarantine folder; it stays."})
            continue
        lp = tools.long_path(path)
        if os.path.islink(lp) or not os.path.isfile(lp):
            refused.append({"path": raw, "why": "That file isn't there any more (or isn't a regular file)."})
            continue
        job = linked.get(key)
        replacement = (job.get("undo") or {}).get("original") if job else None
        if job and not (replacement and os.path.exists(tools.long_path(replacement))):
            refused.append({"path": raw, "why": "The new copy that replaced this original is missing, so this may be "
                                                "your only copy. It wasn't deleted."})
            continue
        try:
            size = os.stat(lp).st_size
            os.remove(lp)
        except OSError as e:
            refused.append({"path": raw, "why": f"Windows wouldn't delete it ({e.strerror or e})."})
            continue
        deleted.append(raw)
        freed += size
        if job:
            cur = db.job_get(c, job["id"]) or job
            db.job_update(c, job["id"], undo=None, result={**(cur.get("result") or {}), "original_deleted": time.time()})
        _prune_empty(path, qdir)
    return {"deleted": deleted, "freed": freed, "refused": refused}


# ---------------------------------------------------------------- duplicates
def _active_file_ids(c) -> set[int]:
    q = f"SELECT file_id FROM jobs WHERE file_id IS NOT NULL AND state IN ({','.join('?' * len(db.ACTIVE_JOB_STATES))})"
    return {r[0] for r in c.execute(q, db.ACTIVE_JOB_STATES)}


def _groups(c) -> list[list[dict]]:
    """Same rule as the dashboard: scanned OK, a movie, same (title, year); only groups of 2+, biggest file first."""
    acc: dict = defaultdict(list)
    for r in c.execute("SELECT id, path, display_path, size, mtime, row FROM files WHERE row IS NOT NULL ORDER BY display_path"):
        row = json.loads(r["row"])
        if row.get("status") != "ok" or row.get("kind") != "movie" or not row.get("title"):
            continue
        acc[(row["title"].lower().strip(), row.get("year"))].append({**dict(r), "row": row})
    groups = [sorted(g, key=lambda f: -(f["size"] or 0)) for g in acc.values() if len(g) > 1]
    return sorted(groups, key=lambda g: -sum(f["size"] or 0 for f in g))


def list_duplicates(c) -> dict:
    busy = _active_file_ids(c)
    out = []
    for g in _groups(c):
        files = [{"id": f["id"], "path": f["display_path"], "size": f["size"], "res": f["row"].get("res"),
                  "hdr": f["row"].get("hdr"), "codec_name": f["row"].get("codec_name"), "audio": f["row"].get("audio"),
                  "exists": os.path.exists(tools.long_path(f["path"])), "busy": f["id"] in busy} for f in g]
        out.append({"title": g[0]["row"]["title"], "year": g[0]["row"].get("year"),
                    "size": sum(f["size"] or 0 for f in g), "files": files})
    return {"groups": out}


def delete_duplicate(c, file_id, confirm) -> tuple[dict, dict]:
    """Delete one copy of a duplicated movie. Returns (API result, the deleted file's row)."""
    _need_confirm(confirm)
    try:
        file_id = int(file_id)
    except (TypeError, ValueError):
        raise JobError("Send file_id: which copy to delete.", 400) from None
    f = db.get(c, file_id)
    if not f:
        raise JobError("ReelDeal doesn't know that video (it may have been removed already). Rescan and try again.", 404)
    if db.job_active_for_file(c, file_id):
        raise JobError("A job is working on that video right now. Cancel it (or let it finish) first.", 409)
    group = next((g for g in _groups(c) if any(x["id"] == file_id for x in g)), None)
    if not group:
        raise JobError("That video isn't one of several copies any more, so ReelDeal won't delete it here.", 409)
    others = [x for x in group if x["id"] != file_id and os.path.exists(tools.long_path(x["path"]))]
    if not others:
        raise JobError("The other copies of this movie aren't on disk any more: that's the only copy left. "
                       "Nothing was deleted.", 409)
    check_unchanged(f)  # 409 if it moved or changed since the scan
    try:
        os.remove(tools.long_path(f["path"]))
    except OSError as e:
        raise JobError(f"Windows wouldn't delete it ({e.strerror or e}). Nothing was changed.", 409) from None
    db.delete_file(c, file_id)
    return {"deleted": f["display_path"], "freed": f["size"], "kept": [x["display_path"] for x in others]}, f
