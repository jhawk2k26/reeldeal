"""Review movie matches, hold exact duplicates and verify both files before purge."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
import os
import time
from collections import defaultdict

from . import db, sources, tools
from .jobs import JobError, check_idle, media_operation
from .safety import check_unchanged
from .swap import PLEXIGNORE, check_snapshot, fingerprint, quarantine_root, sha256_file, snapshot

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
        raise JobError('Send confirm: "DELETE" to go ahead.', 400)


def _done_jobs_by_quarantine(c) -> dict[str, dict]:
    """Finished swaps whose Undo still works, keyed by where their original sits in quarantine."""
    out = {}
    for r in c.execute("SELECT * FROM jobs WHERE state = 'done' AND undo IS NOT NULL ORDER BY id"):
        j = db._job(r)
        q = (j.get("undo") or {}).get("quarantine")
        if q:
            out[_norm(q)] = None if _norm(q) in out else j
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
    holds = {_norm(r["path"]): r for r in c.execute("SELECT * FROM duplicate_holds")}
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
                hold = holds.get(_norm(path))
                expiry = _expiry(settings, hold) if hold else None
                items.append({
                    "duplicate": bool(hold), "retain_until": expiry,
                    "restore_to": hold["original"] if hold else None,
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
            base = Path(_src["path"]).resolve()
            if Path(qdir).resolve() == base / Path(qdir).name and Path(path).resolve().is_relative_to(Path(qdir).resolve()):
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


def _expiry(settings, hold):
    days = (settings.data.get("jobs") or {}).get("duplicate_retention_days", 30)
    if type(days) is not int or days < 0:
        days = 30
    return hold["created"] + days * 86400


def _regular(path):
    p = Path(path)
    return p.is_file() and not p.is_symlink() and p.stat().st_size > 0


def _verify_purge(c, settings, path, job, hold):
    if bool(job) == bool(hold):
        raise JobError("No unique record for this file. Review it manually.", 409)
    if hold:
        if time.time() < _expiry(settings, hold):
            raise JobError("The retention period has not ended.", 409)
        other, digest = hold["survivor"], hold["digest"]
    else:
        undo = job["undo"]
        other, digest = undo.get("original"), undo.get("new_sha256")
    if not other or _quarantine_for(other, settings) or not _regular(other) or os.path.samefile(path, other):
        raise JobError("This may be your only copy. Check the replacement.", 409)
    check_idle(c, path)
    check_idle(c, other)
    survivor_stamp, held_stamp = snapshot(other), snapshot(path)
    if not _regular(path) or not digest or sha256_file(Path(other)) != digest:
        raise JobError("Cannot verify the retained copy.", 409)
    if hold:
        valid = sha256_file(Path(path)) == digest
    else:
        valid = fingerprint(Path(path)) == undo.get("original_fingerprint")
    if not valid:
        raise JobError("Cannot verify the quarantined file.", 409)
    check_snapshot(path, held_stamp)
    check_snapshot(other, survivor_stamp)


def restore_duplicate(c, settings, path):
    with media_operation(c):
        hold = c.execute("SELECT * FROM duplicate_holds WHERE path=?", (path,)).fetchone()
        if not hold or not _quarantine_for(path, settings):
            raise JobError("Unknown duplicate.", 404)
        dest = hold["original"]
        try:
            held_stamp = snapshot(path)
            if os.path.lexists(dest) or not _regular(path) or sha256_file(Path(path)) != hold["digest"]:
                raise JobError("The destination is occupied or the held file changed.", 409)
            check_idle(c, dest)
            check_snapshot(path, held_stamp)
            os.rename(path, dest)
        except OSError as exc:
            raise JobError("Could not restore. Check both folders.", 409) from exc
        with c:
            c.execute("DELETE FROM duplicate_holds WHERE path=?", (path,))
        return {"restored": dest}


def delete_quarantined(c, settings, paths, confirm):
    with media_operation(c):
        return _purge(c, settings, paths, confirm)


def _purge(c, settings, paths, confirm):
    _need_confirm(confirm)
    if not isinstance(paths, list) or not paths or any(not isinstance(p, str) for p in paths):
        raise JobError("Send paths: a list of files from the quarantine folder.", 400)
    holds = {_norm(r["path"]): r for r in c.execute("SELECT * FROM duplicate_holds")}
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
        hold = holds.get(key)
        try:
            _verify_purge(c, settings, path, job, hold)
            size = os.stat(lp).st_size
            os.remove(lp)
        except JobError as exc:
            refused.append({"path": raw, "why": str(exc)})
            continue
        except OSError as e:
            refused.append({"path": raw, "why": f"Windows wouldn't delete it ({e.strerror or e})."})
            continue
        if hold:
            with c:
                c.execute("DELETE FROM duplicate_holds WHERE path=?", (hold["path"],))
                c.execute("INSERT INTO duplicate_purges(bytes) VALUES (?)", (size,))
        deleted.append(raw)
        freed += size
        if job:
            cur = db.job_get(c, job["id"]) or job
            # Crash recovery can leave the sizes only in the undo record.
            result = {"size_before": size, "size_after": job["undo"].get("new_size"),
                      **(cur.get("result") or {}), "original_deleted": time.time()}
            db.job_update(c, job["id"], undo=None, result=result)
        _prune_empty(path, qdir)
    return {"deleted": deleted, "freed": freed, "refused": refused}


# ---------------------------------------------------------------- duplicates
def _active_file_ids(c) -> set[int]:
    q = f"SELECT file_id FROM jobs WHERE file_id IS NOT NULL AND state IN ({','.join('?' * len(db.ACTIVE_JOB_STATES))})"
    return {r[0] for r in c.execute(q, db.ACTIVE_JOB_STATES)}


_EDITION = re.compile(r"director'?s[ ._-]?cut|extended|unrated|uncut|theatrical|remaster(?:ed)?|imax|criterion|special[ ._-]?edition|ultimate|final[ ._-]?cut|\b3d\b", re.I)


def _edition(path: str) -> str:
    return "|".join(sorted({m.lower().replace(" ", "").replace(".", "").replace("_", "").replace("-", "").replace("'", "")
                            for m in _EDITION.findall(os.path.basename(path or ""))}))


def match_key(row):
    """Shared by the dashboard and cleanup. Missing evidence never authorizes a move."""
    title = (row.get("title") or "").strip().casefold()
    if row.get("status") == "ok" and row.get("kind") == "movie" and title and row.get("year"):
        return title, str(row["year"]), _edition(row.get("path", "")), row.get("edition")


def compatible(a, b):
    def ids(row, provider):
        values = re.findall(rf"\b{provider}[- :]+(tt\d+|\d+)\b", row.get("path", ""), re.I)
        value = row.get(provider + "_id")
        return {str(x).lower() for x in values + ([value] if value else [])}

    for provider in ("imdb", "tmdb", "tvdb"):
        if len(ids(a, provider) | ids(b, provider)) > 1:
            return False
    if a.get("duration") and b.get("duration") and abs(a["duration"] - b["duration"]) > 2:
        return False
    return all(not a.get(k) or not b.get(k) or a[k] == b[k] for k in ("fingerprint", "sha256"))


def candidates(rows):
    acc = defaultdict(list)
    for row in rows:
        key = match_key(row)
        if key:
            acc[key].append(row)
    for group in acc.values():
        if len(group) > 1:
            yield sorted(group, key=lambda x: -(x.get("size") or 0))


def _groups(c):
    records = {}
    for r in c.execute("SELECT id, path, display_path, size, mtime, row FROM files WHERE row IS NOT NULL ORDER BY display_path"):
        records[r["id"]] = {**dict(r), "row": {**json.loads(r["row"]), "id": r["id"]}}
    for group in candidates(f["row"] for f in records.values()):
        yield [records[row["id"]] for row in group]


def list_duplicates(c) -> dict:
    busy = _active_file_ids(c)
    out = []
    for g in _groups(c):
        files = [{"id": f["id"], "path": f["display_path"], "size": f["size"], "res": f["row"].get("res"),
                  "hdr": f["row"].get("hdr"), "codec_name": f["row"].get("codec_name"), "audio": f["row"].get("audio"),
                  "exists": os.path.exists(tools.long_path(f["path"])), "busy": f["id"] in busy} for f in g]
        for item, src in zip(files, g):
            item["matches"] = [x["id"] for x in g if x != src and x["size"] == src["size"]
                               and compatible(src["row"], x["row"])]
        out.append({"review": True, "title": g[0]["row"]["title"], "year": g[0]["row"].get("year"),
                    "size": sum(f["size"] or 0 for f in g), "files": files})
    return {"groups": sorted(out, key=lambda x: -(x.get("size") or 0))}


def delete_duplicate(c, file_id, confirm, settings):
    """Quarantine only byte-identical copies. Persist restore information before the rename."""
    _need_confirm(confirm)
    with media_operation(c):
        try:
            return _delete_duplicate(c, file_id, settings)
        except OSError as exc:
            raise JobError("Check the files and drive, then rescan before trying again.", 409) from exc


def _delete_duplicate(c, file_id, settings):
    try:
        file_id = int(file_id)
    except (TypeError, ValueError):
        raise JobError("Send file_id: which copy to delete.", 400) from None
    f = db.get(c, file_id)
    if not f:
        raise JobError("ReelDeal doesn't know that video (it may have been removed already). Rescan and try again.", 404)
    if db.job_active_for_file(c, file_id):
        raise JobError("A job is working on that video right now. Cancel it (or let it finish) first.", 409)
    check_unchanged(f)
    check_idle(c, f["path"])
    src = Path(f["path"])
    if _quarantine_for(src, settings) or not _regular(src) or not any(_norm(s["path"]) == _norm(f["root"]) for s, _ in quarantine_dirs(settings)):
        raise JobError("Check this source and rescan first.", 409)
    group = next((g for g in _groups(c) if any(x["id"] == file_id for x in g)), [])
    src_stamp = snapshot(src)
    digest = None
    for x in group:
        other = Path(x["path"])
        if (x["id"] == file_id or x["size"] != f["size"] or not compatible(f["row"], x["row"])
                or _quarantine_for(other, settings) or not _regular(other) or src.samefile(other)):
            continue
        check_unchanged(x)
        check_idle(c, other)
        digest = digest or sha256_file(src)
        other_stamp = snapshot(other)
        if sha256_file(other) == digest:
            break
    else:
        raise JobError("This may be the only copy. No identical, verified match was found.", 409)
    q = quarantine_root(f["root"], quarantine_name(settings)) / ("dup-" + uuid.uuid4().hex + src.suffix)
    with c:
        c.execute("INSERT INTO duplicate_holds VALUES (?,?,?,?,?)",
                  (str(q), str(src), str(other), digest, time.time()))
    try:
        check_unchanged(x)
        check_unchanged(f)
        check_snapshot(other, other_stamp)
        check_snapshot(src, src_stamp)
        os.rename(src, q)
    except (OSError, JobError):
        # A dropped share can report failure after moving the file. Keep the
        # recovery record unless we can establish that nothing moved.
        try:
            q.lstat()
        except FileNotFoundError:
            check_snapshot(src, src_stamp)
            with c:
                c.execute("DELETE FROM duplicate_holds WHERE path=?", (str(q),))
        except OSError:
            pass
        raise
    with c:
        c.execute("DELETE FROM files WHERE id=? AND path=?", (file_id, str(src)))
    return {"quarantined": str(q), "freed": 0, "kept": [x["display_path"]]}, f
