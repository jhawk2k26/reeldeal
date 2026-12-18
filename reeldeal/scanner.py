"""Walk folders, probe new/changed videos in parallel, analyze, store. Incremental by design:
a rescan only re-probes files whose size or modified time changed."""

from __future__ import annotations

import os
import re
from contextlib import closing
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import db, footage, naming, tools
from .analysis import analyze
from .analysis.summary import hdr_label
from .probe import PROBE_VERSION, mark_zero_fill, normalize, plex_audio_choice, zero_fill
from .sources import path_under, resolve, to_display

FOOTAGE_MIN_BYTES = 1024 * 1024  # short drone clips are often under the 20 MB movie floor
ANALYSIS_VERSION = 7  # bump when analysis or naming rules change; rows get re-analyzed on startup


@dataclass
class ScanState:
    running: bool = False
    phase: str = "idle"  # idle | walking | probing | finishing | done | cancelled | error
    roots: list = field(default_factory=list)
    found: int = 0
    incomplete: int = 0
    unchanged: int = 0
    to_probe: int = 0
    probed: int = 0
    errors: int = 0
    removed: int = 0
    current: str = ""
    started: float | None = None
    finished: float | None = None
    message: str = ""
    recent_errors: list = field(default_factory=list)


def make_row(display: str, size: int, media: dict | None, name: dict, analysis: dict | None, status: str) -> dict:
    base = {
        "path": display, "size": size, "status": status, "kind": name.get("kind"), "title": name.get("title"),
        "year": name.get("year"), "show": name.get("show"), "season": name.get("season"), "episode": name.get("episode"),
        "episode_title": name.get("episode_title"),
    }
    if status == "incomplete" or not media or not analysis:
        base.update(attention=[status] if status != "ok" else [], verdict=status, verdict_label={"incomplete": "Still downloading", "unreadable": "Couldn't read it - retried next scan"}.get(status, status))
        return base
    v = media.get("video") or {}
    chosen = plex_audio_choice(media)
    est = analysis["estimate"]
    base.update(
        res=v.get("resolution"), hdr=hdr_label(v) if v else None, codec=v.get("codec"), codec_name=v.get("name"),
        bit_depth=v.get("bit_depth"), mbps=round((media.get("bitrate") or 0) / 1e6, 1), duration=media.get("duration"),
        audio=f"{chosen['name']} {chosen['channels_label']}" if chosen else None, audio_codec=chosen["codec"] if chosen else None,
        playback={c["setup_id"]: c["status"] for c in analysis["playback"]},
        verdict=est["verdict"], verdict_label=est["label"], savings=est.get("savings"), est_size=est.get("est_size"),
        basis=est.get("basis", "ballpark"),
        attention=analysis["attention"], flags=[f["id"] for f in analysis["flags"]],
    )
    if analysis.get("footage"):  # drone/camera clips: where it came from, and whether the GPS tag must survive
        base.update(origin=analysis["footage"]["label"], gps=analysis["footage"]["has_gps"],
                    shot=(analysis["footage"].get("creation_time") or "")[:10] or None)
    return base


def _has_hdr_video(raw: dict) -> bool:
    return any(s.get("codec_type") == "video" and s.get("color_transfer") in ("smpte2084", "arib-std-b67")
               for s in raw.get("streams") or [])


class Scanner:
    def __init__(self, db_path: Path, settings):
        self.db_path = db_path
        self.settings = settings
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self.state = ScanState()

    # ------------------------------------------------------------ public
    def snapshot(self) -> dict:
        with self._lock:
            s = asdict(self.state)
        end = s["finished"] or time.time()
        s["elapsed"] = round(end - s["started"], 1) if s["started"] else 0
        return s

    def start(self, sources: list[dict]) -> bool:
        with self._lock:
            if self.state.running:
                return False
            self._cancel.clear()
            self.state = ScanState(running=True, phase="walking", roots=[s["display"] for s in sources], started=time.time())
        self._thread = threading.Thread(target=self._run, args=(sources,), name="reeldeal-scan", daemon=True)
        self._thread.start()
        return True

    def cancel(self) -> None:
        self._cancel.set()

    def wait(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def rescan_one(self, path: str) -> dict | None:
        """Re-probe one file right now (after a swap or undo), so the UI shows what's really there."""
        conn = db.connect(self.db_path, init=False)
        try:
            row = conn.execute("SELECT id, root FROM files WHERE path = ?", (path,)).fetchone()
            root = row["root"] if row else None
            src = next((s for s in self.settings["sources"] if root and s["path"] == root), None)
            if src is None:  # longest configured source that contains it
                hits = [s for s in self.settings["sources"] if path_under(path, s["path"])]
                src = max(hits, key=lambda s: len(s["path"])) if hits else None
            if src is None:
                src = {"path": root or os.path.dirname(path), "display": root or os.path.dirname(path)}
            try:
                st = os.stat(tools.long_path(path))
            except OSError:
                return None
            sample = db.sample_latest(conn, row["id"], st.st_size, st.st_mtime) if row else None
            rec = self._probe(src, path, st.st_size, st.st_mtime, sample=sample)
            db.upsert(conn, rec)
            return rec
        finally:
            conn.close()

    # ------------------------------------------------------------ internals
    def _bump(self, **inc) -> None:
        with self._lock:
            for k, v in inc.items():
                if k in ("current", "phase", "message"):
                    setattr(self.state, k, v)
                else:
                    setattr(self.state, k, getattr(self.state, k) + v)

    def _error(self, where: str, what: str) -> None:
        with self._lock:
            self.state.errors += 1
            self.state.recent_errors = (self.state.recent_errors + [{"path": where, "error": what}])[-50:]

    def _walk(self, root: str, excludes: set[str], min_bytes: int, walk_errors: list, *, watching=False):
        stack = [root]
        while stack:
            if self._cancel.is_set() or (watching and not self.settings.data.get('watch')):
                return
            folder = stack.pop()
            if watching and (any(path_under(folder, w) for w in self.watch_work) or os.path.isjunction(folder)):
                continue
            try:
                it = os.scandir(folder)
            except OSError as e:
                walk_errors.append(folder)
                self._error(folder, f"can't open folder: {e.strerror or e}")
                continue
            with it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            low = entry.name.lower()
                            if low in excludes or low in ("sample", "samples") or entry.name.startswith("."):
                                continue
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            if naming.is_incomplete(entry.name):
                                st = entry.stat()
                                yield entry.path, st.st_size, st.st_mtime, True
                            elif naming.is_video(entry.name):
                                st = entry.stat()
                                if st.st_size >= min_bytes and not naming.is_sample(entry.name, st.st_size):
                                    yield entry.path, st.st_size, st.st_mtime, False
                    except OSError:
                        continue

    def _probe(self, src: dict, path: str, size: int, mtime: float, sample: dict | None = None) -> dict:
        cfg = self.settings["scan"]
        display = to_display(src, path)
        is_footage = footage.is_footage(src)
        name = footage.parse_name(display) if is_footage else naming.parse(display, src["display"])
        raw, err = tools.ffprobe(path, timeout=cfg.get("probe_timeout_sec", 90))
        if raw is None:  # timeout / can't run: treat as unreadable and retry next scan
            return {"root": src["path"], "path": path, "display_path": display, "size": size, "mtime": mtime,
                    "status": "unreadable", "probe_version": 0, "analysis_version": 0, "name": name, "media": None,
                    "analysis": None, "row": make_row(display, size, None, name, None, "unreadable"),
                    "raw": None, "error": err, "scanned_at": time.time()}
        frame = tools.ffprobe_first_frame(path, timeout=cfg.get("frame_timeout_sec", 30)) if _has_hdr_video(raw) else None
        media = normalize(raw, frame, size=size)
        if media["ok"]:
            try:
                mark_zero_fill(media, zero_fill(path, size))
            except OSError as e:
                err = err or f"zero-fill check: {e}"
        if is_footage:  # drone/camera clips: no TVs, no Plex naming, cut-off recordings flagged as such
            analysis = footage.analyze(media, name, raw, err, sample)
        else:
            analysis = analyze(media, name, self.settings["setups"], sample)
        status = "ok" if media["ok"] else "broken"
        return {"root": src["path"], "path": path, "display_path": display, "size": size, "mtime": mtime,
                "status": status, "probe_version": PROBE_VERSION, "analysis_version": ANALYSIS_VERSION,
                "name": name, "media": media, "analysis": analysis,
                "row": make_row(display, size, media, name, analysis, status),
                "raw": raw, "error": err, "scanned_at": time.time()}

    def _run(self, sources: list[dict]) -> None:
        conn = db.connect(self.db_path)
        cfg = self.settings["scan"]
        excludes = {e.lower() for e in cfg.get("exclude") or []}
        qname = ((self.settings.data.get("jobs") or {}).get("quarantine_name") or "").strip().lower()
        if qname:
            excludes.add(qname)
        min_bytes = int(cfg.get("min_size_mb", 20)) * 1024 * 1024
        scan_id = db.scan_started(conn, [s["path"] for s in sources])
        work: list[tuple] = []
        seen_by_root: dict[str, set] = {}
        walk_failed: dict[str, list] = {}
        try:
            for src in sources:
                root = src["path"]
                if not os.path.isdir(root):
                    self._error(src["display"], "not reachable (unplugged drive or offline share?)")
                    walk_failed[root] = [root]
                    continue
                seen: set[str] = set()
                errors: list = []
                seen_by_root[root], walk_failed[root] = seen, errors
                index = db.index_for_root(conn, root)
                src_min = min(min_bytes, FOOTAGE_MIN_BYTES) if footage.is_footage(src) else min_bytes
                for path, size, mtime, incomplete in self._walk(root, excludes, src_min, errors):
                    seen.add(path)
                    display = to_display(src, path)
                    self._bump(found=1, current=display)
                    prev = index.get(path)
                    same = prev is not None and prev[0] == size and abs(prev[1] - mtime) < 2
                    if incomplete:
                        self._bump(incomplete=1)
                        if not (same and prev[3] == "incomplete"):
                            name = naming.parse(display, src["display"])
                            db.upsert(conn, {"root": root, "path": path, "display_path": display, "size": size, "mtime": mtime,
                                             "status": "incomplete", "probe_version": PROBE_VERSION, "analysis_version": ANALYSIS_VERSION,
                                             "name": name, "row": make_row(display, size, None, name, None, "incomplete"),
                                             "scanned_at": time.time()})
                        continue
                    if same and prev[2] == PROBE_VERSION and prev[3] in ("ok", "broken"):
                        self._bump(unchanged=1)
                        continue
                    sample = None
                    if same:
                        fid_row = conn.execute("SELECT id FROM files WHERE path = ?", (path,)).fetchone()
                        if fid_row:
                            sample = db.sample_latest(conn, fid_row["id"], size, mtime)
                    work.append((src, path, size, mtime, sample))

            if not self._cancel.is_set():
                self._bump(phase="probing", to_probe=len(work))
                workers = max(1, int(cfg.get("workers", 6)))
                with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="probe") as pool:
                    futures = [pool.submit(self._probe, *w) for w in work]
                    for fut in as_completed(futures):
                        if self._cancel.is_set():
                            for f in futures:
                                f.cancel()
                            break
                        try:
                            rec = fut.result()
                        except Exception as e:  # never let one weird file kill the scan
                            self._error("?", f"probe crashed: {e}")
                            continue
                        db.upsert(conn, rec)
                        if rec["status"] == "unreadable":  # broken files are findings, not scan errors
                            self._error(rec["display_path"], rec.get("error") or "couldn't read it")
                        self._bump(probed=1, current=rec["display_path"])

            if self._cancel.is_set():
                self._bump(phase="cancelled", message="Scan cancelled - nothing was removed from the list.")
            else:
                self._bump(phase="finishing")
                removed = 0
                for root, seen in seen_by_root.items():
                    if walk_failed.get(root):
                        continue  # a folder couldn't be read: don't treat its files as deleted
                    removed += db.delete_missing(conn, root, seen)
                skipped = [r for r, errs in walk_failed.items() if errs]
                msg = f"Done. Some folders couldn't be read, so nothing under {len(skipped)} source(s) was removed from the list." if skipped else "Done."
                self._bump(removed=removed, phase="done", message=msg)
        except Exception as e:
            self._bump(phase="error", message=f"Scan failed: {e}")
        finally:
            with self._lock:
                self.state.running = False
                self.state.finished = time.time()
                self.state.current = ""
                s = self.state
            db.scan_finished(conn, scan_id, s.found, s.probed, s.errors, self._cancel.is_set())
            conn.close()


class FolderMonitor(Scanner):
    """Discover new videos only. Never prune the catalog or trigger an encode."""
    def __init__(self, db_path, settings):
        super().__init__(db_path, settings)
        self.pending = {}
        self.revision = 0

    def poll(self):
        if not self.settings.data.get("watch"):
            self.pending.clear()
            return
        previous, self.pending = self.pending, {}
        cfg = self.settings["scan"]
        jobs = self.settings["jobs"]
        work = str(Path(jobs.get("work_dir") or self.db_path.parent / "work").absolute())
        self.watch_work = {work, resolve(work)["path"]}
        internal = {(jobs.get("quarantine_name") or "").strip().lower(), ".reeldeal-quarantine",
                    "reeldeal test clips"}
        excludes = internal | {e.lower() for e in cfg.get("exclude") or []}
        minimum = int(cfg.get("min_size_mb", 20)) * 1024 * 1024
        with closing(db.connect(self.db_path, init=False)) as conn:
            known = {os.path.normcase(r[0]) for r in conn.execute("SELECT path FROM files")}
            for src in [dict(s) for s in self.settings["sources"]]:
                root = src["path"]
                if not src.get("enabled", True) or any(part.lower() in internal for part in Path(root).parts):
                    continue
                floor = min(minimum, FOOTAGE_MIN_BYTES) if footage.is_footage(src) else minimum
                for path, size, mtime, partial in self._walk(root, excludes, floor, [], watching=True):
                    if self._cancel.is_set() or not self.settings.data.get("watch"):
                        return
                    name = os.path.basename(path).lower()
                    if (partial or not size or os.path.normcase(path) in known or name.startswith(".")
                            or re.search(r"(?:^|[._ -])(?:partial|part|tmp|temp|download|crdownload|reeldeal-.*)\.", name)):
                        continue
                    stamp = (size, mtime)
                    if previous.get(path) != stamp or time.time() - mtime < 60:
                        self.pending[path] = stamp
                        continue
                    try:
                        rec = self._probe(src, path, size, mtime)
                        st = os.stat(tools.long_path(path))
                    except OSError:
                        continue
                    if rec["status"] != "ok" or (st.st_size, st.st_mtime) != stamp:
                        continue
                    with self.settings._lock:
                        if (not self._cancel.is_set() and self.settings.data.get("watch")
                                and src in self.settings["sources"] and src.get("enabled", True)):
                            db.upsert(conn, rec, only_new=True)
                            known.add(os.path.normcase(path))
                            self.revision += 1


def _source_display(display_path: str, settings) -> str | None:
    """The configured source a stored file lives under (longest match), for re-parsing its name."""
    best = None
    for s in settings["sources"]:
        d = s.get("display") or ""
        if d and path_under(display_path, d) and (best is None or len(d) > len(best)):
            best = d
    return best


def reanalyze(conn, settings, only_stale: bool = True, ids: list[int] | None = None) -> int:
    """Re-parse names and re-run the analysis on stored probes (cheap; no ffprobe) after rules change.
    A file's newest still-valid VMAF sample (same size and mtime) replaces the ballpark guess."""
    import json

    q = "SELECT id, display_path, size, mtime, status, media, error FROM files WHERE status IN ('ok','broken','incomplete')"
    if only_stale:
        q += f" AND analysis_version != {ANALYSIS_VERSION}"
    if ids:
        q += f" AND id IN ({','.join(str(int(i)) for i in ids)})"
    dumps = lambda o: json.dumps(o, separators=(",", ":"))  # noqa: E731
    updates = []
    for r in conn.execute(q).fetchall():
        src = footage.source_for(r["display_path"], settings["sources"], key="display")
        is_footage = footage.is_footage(src)
        name = (footage.parse_name(r["display_path"]) if is_footage
                else naming.parse(r["display_path"], _source_display(r["display_path"], settings)))
        if r["status"] == "incomplete":
            analysis, row = None, make_row(r["display_path"], r["size"], None, name, None, "incomplete")
        else:
            media = json.loads(r["media"])
            sample = db.sample_latest(conn, r["id"], r["size"], r["mtime"])
            if is_footage:
                raw_row = conn.execute("SELECT raw FROM files WHERE id = ?", (r["id"],)).fetchone()
                raw = json.loads(raw_row["raw"]) if raw_row and raw_row["raw"] else None
                analysis = footage.analyze(media, name, raw, r["error"], sample)
            else:
                analysis = analyze(media, name, settings["setups"], sample)
            row = make_row(r["display_path"], r["size"], media, name, analysis, r["status"])
        updates.append((dumps(name), dumps(analysis) if analysis else None, dumps(row), ANALYSIS_VERSION, r["id"]))
    if updates:
        with db._write_lock:
            conn.executemany("UPDATE files SET name=?, analysis=?, row=?, analysis_version=? WHERE id=?", updates)
            conn.commit()
    return len(updates)
