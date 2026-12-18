"""Fix/encode jobs: a queue in SQLite, and a runner that feeds ffmpeg one job per lane slot.

Three lanes, so a 2-hour encode doesn't block a 30-second audio-flag fix:
  remux (free-fix, add-dd, test-clip)  up to `remux_lanes` at once (default 2)
  gpu   (sample, shrink on NVENC)      up to `gpu_lanes` at once (default 1; the old `encode_lanes` still works)
  cpu   (sample, shrink on x265/SVT)   up to `cpu_lanes` at once (default 1)
Which encode lane a job takes is decided by `lane_for` (the encoder code plugs in its own: GPU, CPU or hybrid,
where hybrid means "whichever is free"). The chosen lane is stored on the job before its builder runs.

Resume (v1): a job that fails for a reason that might not happen twice (ffmpeg crashed, the NAS dropped, the app
was closed) is queued again by itself, up to `max_attempts` runs, waiting a little longer each time. Retry does the
same by hand. Jobs that were running when the app stopped are queued again on the next start, and a swap that was
cut off half-way is finished or rolled back from its journal (see swap.reconcile). Resume (v2): a shrink encodes
in chunks (chunked.py) and keeps them when it fails, so the next run starts at the last finished chunk.

Each action has a *builder* that turns a job into a Plan: the ffmpeg command, plus an optional
`finish` step (verify + safe swap, added in later steps) that runs after ffmpeg exits cleanly.
Every job works in its own folder, <work_dir>/job-<id>, which is deleted when the job ends, however
it ends. Nothing in here touches an original file; only a Plan's `finish` may, through the safe swap.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import db
from .tools import _NO_WINDOW

IS_WIN = sys.platform == "win32"

LANES = {"free-fix": "remux", "add-dd": "remux", "test-clip": "remux", "sample": "gpu", "shrink": "gpu"}
LANE_NAMES = ("remux", "gpu", "cpu")
RETRY_BACKOFF = (30, 120, 600)  # seconds before auto-retry 1, 2, 3...
ACTIONS = tuple(LANES)
ACTIVE = db.ACTIVE_JOB_STATES
FINAL = ("done", "failed", "cancelled", "undone")
RETRYABLE_STATES = ("failed", "cancelled")
ENCODE_ACTIONS = ("sample", "shrink")
CANCELLABLE = ("queued", "running", "verifying")  # once files are being swapped, let it finish


class JobError(Exception):
    """A refusal the API passes straight to the user: plain English plus an HTTP status."""

    def __init__(self, message: str, status: int = 400, retryable: bool = False, discard_work: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable  # True: trying again later might work (ffmpeg crash, network); False: a refusal
        self.discard_work = discard_work  # True: the work itself is bad (failed verify, grew): keep no chunks


@dataclass
class Plan:
    cmd: list[str]                                   # full ffmpeg argv; the runner adds -progress pipe:1 -nostats
    duration: float | None = None                    # seconds of media ffmpeg will write, for progress/ETA
    finish: Callable[["Ctx"], dict | None] | None = None  # after a clean exit: verify, swap; returns {"result":..,"undo":..}
    expected_bytes: int | None = None                # output size, if known: progress also counts bytes written
    chunked: object | None = None                    # a chunked.Chunked: resumable encode instead of `cmd`


@dataclass
class Ctx:
    job: dict
    file: dict | None
    work: Path
    settings: object
    runner: "JobRunner"
    cancelled: threading.Event = field(default_factory=threading.Event)
    source_identity: dict | None = None
    space: dict = field(default_factory=dict)  # what the pre-flight check measured (bytes needed/free)

    def set_state(self, state: str) -> None:
        self.runner._update(self.job["id"], state=state, stage=None)

    def set_stage(self, stage: str | None) -> None:
        """A short "what it's doing now" for the queue page (no state change, no notification)."""
        self.runner._update(self.job["id"], stage=stage)


Builder = Callable[[Ctx], Plan]
Undoer = Callable[[dict, object], dict | None]


@dataclass
class _Running:
    ctx: Ctx
    thread: threading.Thread
    proc: subprocess.Popen | None = None


def kill_tree(proc: subprocess.Popen) -> None:
    """ffmpeg can have children (e.g. filters spawning helpers): take the whole tree down."""
    if proc.poll() is not None:
        return
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=15,
                           creationflags=_NO_WINDOW)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        pass


def parse_progress(line: str, state: dict) -> bool:
    """Feed one `-progress pipe:1` line (key=value). Returns True at the end of each progress block."""
    key, _, val = line.strip().partition("=")
    if key in ("out_time_us", "out_time_ms"):  # both are microseconds (ffmpeg's naming, not ours)
        try:
            state["out_time"] = max(0.0, int(val) / 1e6)
        except ValueError:
            pass
    elif key == "total_size":
        try:
            state["bytes"] = int(val)
        except ValueError:
            pass
    elif key == "speed":
        try:
            state["speed"] = float(val.rstrip("x").strip())
        except ValueError:
            pass  # "N/A" at the very start
    elif key == "progress":
        return True
    return False


def check_idle(conn, path):
    """A rescan can give the same path a new ID while an old journal still owns it."""
    if not path:
        return
    rows = conn.execute("SELECT f.path, j.journal FROM jobs j LEFT JOIN files f ON f.id=j.file_id "
                        "WHERE j.state IN ('queued','running','verifying','swapping') OR j.journal IS NOT NULL")
    target = Path(path)
    for current, raw in rows:
        journal = json.loads(raw) if raw else {}
        for candidate in (current, journal.get("original"), journal.get("tmp"), journal.get("quarantine")):
            if not candidate:
                continue
            other = Path(candidate)
            if target == other or (target.exists() and other.exists() and target.samefile(other)):
                raise JobError("A job is using this file or awaiting recovery.", 409)


@contextmanager
def media_operation(conn):
    """A separate SQLite writer lock spans commits and releases on process exit."""
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    lock = sqlite3.connect(path + ".operations", timeout=0)
    try:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise JobError("Another media operation is in progress. Try again shortly.", 409) from exc
        yield
    finally:
        lock.close()


class Paused(Exception):
    """Chunk writer stopped. The unfinished tail is discarded by prepare on resume."""


def queue_policy(conn, now=None):
    now = now or datetime.now()
    p = dict(conn.execute("SELECT * FROM queue_policy WHERE singleton=1").fetchone())
    start, end = p["start"], p["end"]
    clock = now.strftime("%H:%M")
    inside = not start or (start <= clock < end if start < end else clock >= start or clock < end)
    override = now.timestamp() < (p["override_until"] or 0)
    return {**p, "override": override, "closed": not inside and not override}


class JobRunner:
    def __init__(self, db_path: Path, settings, data_dir: Path,
                 builders: dict[str, Builder] | None = None, undoers: dict[str, Undoer] | None = None):
        self.db_path = db_path
        self.settings = settings
        self.data_dir = data_dir
        from .actions import BUILDERS  # (actions imports Plan/Ctx/JobError from here)
        self.builders: dict[str, Builder] = dict(BUILDERS)
        self.builders.update(builders or {})
        from .swap import SWAP_ACTIONS, undo_job  # (swap imports Ctx/JobError from here)
        self.undoers: dict[str, Undoer] = {a: undo_job for a in SWAP_ACTIONS}
        self.undoers.update(undoers or {})
        self.rescan: Callable[[str], object] = lambda path: None  # the app plugs in Scanner.rescan_one
        # job -> a lane, or lanes in order of preference (hybrid). The encoder code may provide LANE_FOR.
        from . import actions as _actions
        self.lane_for: Callable[[dict], str | tuple] = getattr(_actions, "LANE_FOR", None) or default_lane_for
        self.listeners: list[Callable[[int, dict], None]] = []  # called on every state change (tests, Phase 3)
        from .safety import preflight  # (safety imports JobError from here)
        self.preflight = preflight  # status, unchanged-since-scan and disk-space checks (2.2)
        self._local = threading.local()  # one SQLite connection per thread (API, SSE, runner, each job)
        db.connect(db_path).close()      # make sure the jobs table exists
        self._cond = threading.Condition()
        self._playback = (None, "checking", 0.0)
        self._running: dict[int, _Running] = {}
        self._undoing: set[int] = set()
        self._undoing_files: set[int] = set()  # file ids with an undo in progress; submit refuses these
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def _conn(self):
        c = getattr(self._local, "conn", None)
        if c is None:
            c = self._local.conn = db.connect(self.db_path, init=False)
        return c

    @contextmanager
    def _session(self):
        """Reuse the thread-local connection on runner threads; open/close cleanly on API worker threads."""
        c = getattr(self._local, "conn", None)
        if c is not None:
            yield c
            return
        c = db.connect(self.db_path, init=False)
        try:
            yield c
        finally:
            c.close()

    # ------------------------------------------------------------ settings
    def cfg(self, key, default=None):
        return (self.settings.data.get("jobs") or {}).get(key, default)

    def work_root(self) -> Path:
        p = Path(self.cfg("work_dir") or (self.data_dir / "work"))
        p.mkdir(parents=True, exist_ok=True)
        return p

    def lane_limit(self, lane: str) -> int:
        if lane == "remux":
            v = self.cfg("remux_lanes", 2)
        elif lane == "cpu":
            v = self.cfg("cpu_lanes", 1)
        else:  # gpu (and the old name, encode)
            v = self.cfg("gpu_lanes", self.cfg("encode_lanes", 1))
        try:
            return max(0 if lane == "cpu" else 1, int(v))
        except (TypeError, ValueError):
            return 1

    def _factors(self):
        """Calibration numbers (calibration.json in the data folder), for per-encoder time estimates."""
        from .encoders import Factors
        return Factors.load(self.data_dir)

    def max_attempts(self) -> int:
        try:
            return max(1, int(self.cfg("max_attempts", 3)))
        except (TypeError, ValueError):
            return 3

    def _lanes_for(self, job: dict) -> tuple:
        try:
            got = self.lane_for(job)
        except Exception:
            got = None
        got = (got,) if isinstance(got, str) else tuple(got or ())
        got = tuple("gpu" if g == "encode" else g for g in got if g)
        # Switching hybrid encoders invalidates the saved chunk manifest.
        if job.get("resume") and job.get("lane") in got:
            return (job["lane"],)
        return got or (default_lane_for(job),)

    # ------------------------------------------------------------ lifecycle
    def _claim_queue(self):
        """Keep a writer lock separate from library writes. Process exit releases it."""
        lock = sqlite3.connect(str(Path(self.db_path).resolve()) + ".runner", timeout=0,
                               check_same_thread=False)
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            lock.close()
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            raise JobError("Another ReelDeal runner is using this data folder. Close it first.", 409) from exc
        return lock

    def start(self) -> None:
        lock = self._claim_queue()
        try:
            self._recover()
            self._thread = threading.Thread(target=self._loop, args=(lock,), name="reeldeal-jobs", daemon=True)
            self._thread.start()
        except BaseException:
            lock.close()
            raise

    def recover(self) -> int:
        """After a crash or close: queue interrupted jobs again, and finish or roll back a half-done swap."""
        with closing(self._claim_queue()):
            return self._recover()

    def _recover(self) -> int:
        n = 0
        with self._session() as conn:
            for j in db.jobs_active(conn):
                if j["state"] == "queued":
                    continue
                n += 1
                if j["state"] == "swapping" or j.get("journal"):
                    self._reconcile_swap(j)
                    continue
                self._requeue(j, "App closed while it was running; picking it up again.", restart=True)
            keep = {j["id"] for j in db.jobs_active(conn)}
            days = float(self.cfg("keep_resume_days", 7) or 0)
            for j in db.jobs_resumable(conn, time.time() - days * 86400):
                keep.add(j["id"])
            stale = db.jobs_resumable(conn, 0)
        root = self.work_root()
        for d in root.glob("job-*"):  # leftovers from a crash, and resume chunks nobody came back for
            try:
                jid = int(d.name[4:])
            except ValueError:
                continue
            if jid not in keep:
                shutil.rmtree(d, ignore_errors=True)
        for j in stale:
            if j["id"] not in keep:
                self._update(j["id"], resume=None)
        return n

    def _reconcile_swap(self, j: dict) -> bool:
        """Finish or roll back one swap that was cut off. If the drive can't be reached (NAS offline at start,
        a flaky share), touch nothing and say so: the queue loop tries again every minute. Returns True when
        the job was settled."""
        from .swap import reconcile
        journal = j.get("journal") or {}
        orig = journal.get("original")
        try:
            if orig and not Path(orig).parent.exists():
                raise OSError(f"can't reach {Path(orig).parent}")
            outcome, undo, msg = reconcile(journal)
        except JobError as e:
            outcome, undo, msg = "unknown", None, str(e)
        except OSError as e:
            self._update(j["id"], stage="waiting for the drive",
                         error=f"The app stopped in the middle of swapping files and the drive isn't reachable ({e}). "
                               "Nothing was touched; ReelDeal finishes or rolls it back by itself once the drive is back.")
            return False
        if outcome == "completed":  # both renames happened: it's done, and Undo works
            self._update(j["id"], state="done", error=None, finished=time.time(), eta_sec=None, progress=1.0,
                         stage=None, journal=None, undo=undo, result={**(j.get("result") or {}), "note": msg})
            try:
                self.rescan(undo["original"])
            except Exception:
                pass
        elif outcome == "unknown":  # don't guess with someone's movie: stop and say exactly what's where
            self._update(j["id"], state="failed", error=msg, finished=time.time(), eta_sec=None, stage=None)
        else:  # untouched / rolled back: the original is in place, so just run it again
            self._requeue(j, f"App closed during the swap; {msg}. Running it again.", restart=True)
        return True

    def _retry_swaps(self) -> None:
        """Swaps left waiting for their drive by recover(): try them again (only ones no thread is running)."""
        with self._session() as conn:
            ids = [j["id"] for j in db.jobs_active(conn) if j["state"] == "swapping"]
            for jid in ids:
                with self._cond:
                    if jid in self._running:
                        continue
                    cur = db.job_get(conn, jid)
                if cur and cur["state"] == "swapping":
                    self._reconcile_swap(cur)

    def _requeue(self, job: dict, why: str, restart: bool = False, wait: float = 0) -> None:
        fields = {"state": "queued", "journal": None, "error": why, "eta_sec": None, "speed": None, "stage": why,
                  "not_before": time.time() + wait if wait else None, "finished": None}
        if restart:
            fields["attempts"] = max(0, int(job.get("attempts") or 1) - 1)  # an app restart isn't the job's fault
        self._update(job["id"], **fields)

    def stop(self, timeout: float = 15) -> None:
        """App shutdown: kill running ffmpegs (their jobs end as failed 'app closed'), stop the loop."""
        self._stop.set()
        with self._cond:
            running = list(self._running.values())
            for r in running:
                r.ctx.cancelled.set()  # set inside _cond so run_child/_run_ffmpeg can't spawn after this
            self._cond.notify_all()
        for r in running:
            if r.proc:
                kill_tree(r.proc)
        for r in running:
            r.thread.join(timeout)
        if self._thread:
            self._thread.join(timeout)

    # ------------------------------------------------------------ public API
    def submit(self, file_id: int | None, action: str, params: dict | None = None) -> dict:
        if action not in LANES:
            raise JobError(f"Unknown action '{action}'. Pick one of: {', '.join(ACTIONS)}.")
        if params is not None and not isinstance(params, dict):
            raise JobError("params must be an object.")
        with self._session() as conn, media_operation(conn):
            if file_id is not None:
                file = db.get(conn, file_id)
                if not file:
                    raise JobError("That video isn't in the library (rescan?).", 404)
                busy = db.job_active_for_file(conn, file_id)
                if busy:
                    raise JobError(f"That video already has a {busy['action']} job ({busy['state']}). "
                                   "Wait for it, or cancel it first.", 409)
                check_idle(conn, file["path"])
                if action in ENCODE_ACTIONS:  # a typo in the options fails now, not hours later when it starts
                    from .encoders import options_for
                    options_for(file, params)
                if action == "shrink":
                    self._check_worth_shrinking(conn, file, params)
                self.preflight(action, file, self.work_root(), params)
            with self._cond:
                if file_id is not None and file_id in self._undoing_files:
                    raise JobError("That video is being undone right now. Wait for it to finish.", 409)
                if file_id is not None:
                    busy = db.job_active_for_file(conn, file_id)
                    if busy:
                        raise JobError(f"That video already has a {busy['action']} job ({busy['state']}). "
                                       "Wait for it, or cancel it first.", 409)
                job_id = db.job_create(conn, file_id, action, params)
                job = db.job_get(conn, job_id)
                # Tell listeners "queued" before the loop can see the job, so they never get "running" first.
                self._notify(job_id, job)
                self._cond.notify_all()
        return job

    def submit_bulk(self, tag: str, action: str, params: dict | None = None) -> dict:
        """Queue `action` for every readable video carrying an attention tag (e.g. every 'free-fix')."""
        if action not in LANES:
            raise JobError(f"Unknown action '{action}'.")
        if not tag:
            raise JobError("Which group? Give a tag such as free-fix.")
        queued, skipped = [], []
        for r in self._bulk_rows(tag, action):
            if r.get("why"):
                skipped.append({"file_id": r["id"], "path": r.get("path"), "why": r["why"]})
                continue
            try:
                queued.append(self.submit(r["id"], action, params)["id"])
            except JobError as e:
                skipped.append({"file_id": r["id"], "path": r.get("path"), "why": str(e)})
        return {"queued": queued, "skipped": skipped}

    def control(self, body):
        """Serialize policy changes and moves with dispatch. Paused jobs still reserve their files."""
        action = body.get("action")
        jid = body.get("id")
        with self._cond, self._session() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            now = datetime.now()
            p = queue_policy(conn, now)
            if action == "schedule":
                start, end, limit = (body.get(k) for k in ("start", "end", "max_jobs"))
                if start is not None or end is not None:
                    if start == end or not all(isinstance(v, str) and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", v)
                                               for v in (start, end)):
                        raise JobError("Choose two different times in HH:MM format.")
                if limit is not None and (type(limit) is not int or not 1 <= limit <= 64):
                    raise JobError("Choose a maximum of 1 to 64 simultaneous jobs.")
                conn.execute("UPDATE queue_policy SET start=?, end=?, max_jobs=?, override_until=NULL",
                             (start, end, limit))
            elif action in ("pause", "resume") and jid is None:
                conn.execute("UPDATE queue_policy SET paused=?", (action == "pause",))
            elif action == "run-now" and p["closed"]:
                hour, minute = map(int, p["start"].split(":"))
                opening = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if opening <= now:
                    opening += timedelta(days=1)
                conn.execute("UPDATE queue_policy SET override_until=?", (opening.timestamp(),))
            elif action == "use-schedule":
                conn.execute("UPDATE queue_policy SET override_until=NULL")
            elif type(jid) is int and action in ("pause", "resume", "up", "down"):
                jobs = [j for j in db.jobs_active(conn) if j["state"] == "queued" or
                        (j["state"] == "running" and (j["stage"] or "").startswith("encoding")
                         and j["resume"] is not None and action in ("pause", "resume"))]
                ids = [j["id"] for j in jobs]
                if jid not in ids:
                    raise JobError("That job is no longer available for this change.", 409)
                if action in ("pause", "resume"):
                    conn.execute("UPDATE jobs SET paused=? WHERE id=?", (action == "pause", jid))
                else:
                    i = ids.index(jid)
                    k = i + (1 if action == "down" else -1)
                    if 0 <= k < len(ids):
                        a, b = (jobs[n]["position"] or ids[n] for n in (i, k))
                        conn.executemany("UPDATE jobs SET position=? WHERE id=?", [(b, jid), (a, ids[k])])
            else:
                raise JobError("Unknown or unavailable queue action.")
            conn.commit()
            self._cond.notify_all()
            return queue_policy(conn)

    def poll_playback(self):
        from . import plex
        cfg = self.settings.data.get("plex") or {}
        if cfg.get("pause") and cfg.get("token"):
            state = plex.playback(cfg)  # never hold the dispatch lock over network I/O
            self._playback = (cfg, state, time.monotonic())

    def playback_hold(self):
        cfg = self.settings.data.get("plex") or {}
        if not cfg.get("pause") or not cfg.get("token"):
            return None
        checked, state, at = self._playback
        if checked is not cfg or time.monotonic() - at > 22:
            return "checking"
        return None if state == "idle" else state

    def should_pause(self, jid):
        p = queue_policy(self._conn)
        return bool(self.playback_hold()) or p["paused"] or p["closed"] or db.job_get(self._conn, jid)["paused"]

    def cancel(self, job_id: int) -> dict:
        notify_cancelled = False
        with self._session() as conn:
            with self._cond:
                job = db.job_get(conn, job_id)
                if not job:
                    raise JobError("No such job.", 404)
                if job["state"] in FINAL:
                    return job
                if job["state"] not in CANCELLABLE:
                    raise JobError("Too late to cancel: it's swapping files right now. It takes seconds; "
                                   "use Undo afterwards if you don't want the result.", 409)
                run = self._running.get(job_id)
                if run is None:  # still queued: never started, nothing to clean up
                    db.job_update(conn, job_id, state="cancelled", finished=time.time(), eta_sec=None)
                    notify_cancelled = True
                else:
                    run.ctx.cancelled.set()
                    if run.proc:
                        kill_tree(run.proc)
                self._cond.notify_all()
            if notify_cancelled:
                self._notify(job_id)
            if run is not None:
                run.thread.join(30)
            return db.job_get(conn, job_id)

    def retry(self, job_id: int) -> dict:
        """Queue a failed or cancelled job again under the same id. A shrink with kept chunks resumes from them."""
        with self._session() as conn, media_operation(conn):
            with self._cond:
                job = db.job_get(conn, job_id)
                if not job:
                    raise JobError("No such job.", 404)
                if job.get("journal"):
                    raise JobError("This swap needs manual review before retry.", 409)
                if job["state"] not in RETRYABLE_STATES:
                    raise JobError(f"Only a failed or cancelled job can be retried (this one is {job['state']}).", 409)
                if job.get("file_id"):
                    file = db.get(conn, job["file_id"])
                    if not file:
                        raise JobError("That video isn't in the library any more (rescan?).", 404)
                    busy = db.job_active_for_file(conn, job["file_id"])
                    if busy:
                        raise JobError(f"That video has another job going ({busy['action']}). Wait for it first.", 409)
                    check_idle(conn, file["path"])
                r = job.get("resume") or {}
                stage = (f"queued again; resumes at chunk {r['chunks_done'] + 1} of {r.get('chunks_total') or '?'}"
                         if r.get("chunks_done") else "queued again")
                db.job_update(conn, job_id, state="queued", paused=0, error=None, attempts=0, not_before=None, finished=None,
                              eta_sec=None, speed=None, stage=stage, result=None, undo=None)
                job = db.job_get(conn, job_id)
                self._notify(job_id, job)
                self._cond.notify_all()
        return job

    def undo(self, job_id: int) -> dict:
        with self._session() as conn, media_operation(conn):
            with self._cond:
                if job_id in self._undoing:
                    raise JobError("Undo is already running for that job.", 409)
                job = db.job_get(conn, job_id)
                if not job:
                    raise JobError("No such job.", 404)
                fn = self.undoers.get(job["action"])
                if not fn:
                    raise JobError("Undo isn't available for that action yet.", 409)
                if job["state"] != "done" or not job.get("undo"):
                    raise JobError("There's nothing to undo for that job.", 409)
                if job.get("file_id") and db.job_active_for_file(conn, job["file_id"]):
                    raise JobError("That video has another job going. Wait for it first.", 409)
                if job.get("file_id") and job["file_id"] in self._undoing_files:
                    raise JobError("Another undo is already running for that video.", 409)
                check_idle(conn, job["undo"].get("original"))
                self._undoing.add(job_id)
                if job.get("file_id"):
                    self._undoing_files.add(job["file_id"])
            try:
                try:
                    result = fn(job, self)
                except JobError:
                    raise
                except Exception as e:  # undo must never half-run silently
                    raise JobError(f"Undo failed: {e}", 500) from e
                db.job_update(conn, job_id, state="undone", result={**(job.get("result") or {}), "undo": result})
                done = db.job_get(conn, job_id)
            finally:
                with self._cond:
                    self._undoing.discard(job_id)
                    self._undoing_files.discard(job.get("file_id"))
        self._notify(job_id)
        return done

    def cancel_queued(self) -> int:
        """Clear the queue: cancel waiting jobs, including paused work. Running ones keep going (they have their own Cancel)."""
        with self._session() as conn:
            with self._cond:
                ids = [r["id"] for r in conn.execute("SELECT id FROM jobs WHERE state = 'queued'")
                       if r["id"] not in self._running]
                now = time.time()
                for i in ids:
                    db.job_update(conn, i, state="cancelled", finished=now, eta_sec=None)
                self._cond.notify_all()
        for i in ids:
            self._notify(i)
        return len(ids)

    def clear_history(self) -> int:
        """Forget failed, skipped, cancelled and undone jobs. Done jobs stay (Undo records, test-clip answers),
        active ones are never touched, and neither is a job with a swap journal (it says where the files are)."""
        with self._session() as conn:
            with self._cond:
                q = ("SELECT id FROM jobs WHERE state IN ('failed', 'cancelled', 'undone') AND journal IS NULL")
                ids = [r["id"] for r in conn.execute(q) if r["id"] not in self._running and r["id"] not in self._undoing]
                with db._write_lock:
                    conn.executemany("DELETE FROM jobs WHERE id = ?", [(i,) for i in ids])
                    conn.commit()
        root = self.work_root()
        for i in ids:  # kept resume chunks: nobody can retry them now (and a reused id must start clean)
            shutil.rmtree(root / f"job-{i}", ignore_errors=True)
        return len(ids)

    def get(self, job_id: int) -> dict | None:
        with self._session() as conn:
            return db.job_get(conn, job_id)

    def quote(self, file_id: int, action: str, params: dict | None = None) -> dict:
        """What a job would cost, before you say yes: time, space, and any reason it would be refused."""
        from .safety import estimate_seconds, expected_sizes
        if action not in LANES:
            raise JobError(f"Unknown action '{action}'.")
        with self._session() as conn:
            file = db.get(conn, file_id)
            if not file:
                raise JobError("That video isn't in the library (rescan?).", 404)
            work, share = expected_sizes(action, file, params)
            out = {"file_id": file_id, "action": action, "work_bytes": work, "share_bytes": share,
                   "seconds": estimate_seconds(action, file, params, self._factors()), "size": file.get("size"), "problem": None}
            busy = db.job_active_for_file(conn, file_id)
        try:
            if busy:
                raise JobError(f"It already has a {busy['action']} job ({busy['state']}).")
            if action == "shrink":
                with self._session() as conn:
                    self._check_worth_shrinking(conn, file, params)
            out["space"] = self.preflight(action, file, self.work_root(), params) or {}
        except JobError as e:
            out["problem"] = str(e)
        return out

    def quote_bulk(self, tag: str, action: str, params: dict | None = None) -> dict:
        """The total for "do this to every video in that group". Queue time isn't counted: jobs share lanes."""
        from .safety import estimate_seconds, expected_sizes
        if action not in LANES:
            raise JobError(f"Unknown action '{action}'.")
        n, share, seconds, biggest = 0, 0, 0, 0
        factors = self._factors()
        with self._session() as conn:
            for r in self._bulk_rows(tag, action, conn=conn):
                if r.get("why"):
                    continue
                f = db.get(conn, r["id"])
                w, sh = expected_sizes(action, f, params)
                n, share, seconds, biggest = n + 1, share + sh, seconds + estimate_seconds(action, f, params, factors), max(biggest, w)
        lanes = self.lane_limit(LANES[action])
        return {"tag": tag, "action": action, "count": n, "share_bytes": share, "work_bytes": biggest,
                "seconds": seconds, "lanes": lanes, "wall_seconds": int(seconds / max(1, min(lanes, n or 1)))}

    def _check_worth_shrinking(self, conn, file: dict, params: dict | None) -> None:
        from .safety import check_worth_shrinking
        samples = [x for x in db.samples_valid(conn, file["id"], file.get("size"), file.get("mtime")) if x.get("passed")]
        check_worth_shrinking(file, params, samples, self._factors())

    def _bulk_rows(self, tag: str, action: str, conn=None):
        """Readable videos in a group. A video the free fix already solves doesn't need a new DD track too."""
        if conn is None:
            with self._session() as c:
                rows = db.rows(c)
        else:
            rows = db.rows(conn)
        for r in rows:
            if r.get("status") != "ok" or tag not in (r.get("attention") or []):
                continue
            if action == "add-dd" and "free-fix" in (r.get("attention") or []):
                r = {**r, "why": "The free fix covers this one - no new track needed."}
            yield r

    def _titles(self, jobs: list[dict], conn) -> list[dict]:
        ids = sorted({j["file_id"] for j in jobs if j.get("file_id")})
        names = {}
        if ids:
            q = f"SELECT id, display_path, row FROM files WHERE id IN ({','.join('?' * len(ids))})"
            for fid, path, row in conn.execute(q, ids):
                r = json.loads(row) if row else {}
                t = r.get("title") or Path(path or "").name
                if r.get("kind") == "episode" and r.get("show"):
                    t = f"{r['show']} S{r.get('season') or 0:02d}E{r.get('episode') or 0:02d}"
                elif r.get("year"):
                    t = f"{t} ({r['year']})"
                names[fid] = (t, path)
        ignored = db.ignored_ids(conn, ids)
        out = []
        for j in jobs:
            j = {k: v for k, v in j.items() if k != "log_tail"}  # the full log is on GET /api/jobs/{id}
            j["title"], j["path"] = names.get(j.get("file_id"), (None, None))
            j["file_ignored"] = j.get("file_id") in ignored  # you said it can't be fixed: don't nag about it
            out.append(j)
        return out

    def snapshot(self) -> dict:
        with self._session() as conn:
            active = db.jobs_active(conn)
            lanes = {ln: {"limit": self.lane_limit(ln), "busy": 0} for ln in LANE_NAMES}
            for j in active:
                if j["state"] != "queued" and j.get("lane") in lanes:
                    lanes[j["lane"]]["busy"] += 1
            return {"policy": {**queue_policy(conn), "plex": self.playback_hold()}, "active": self._titles(active, conn), "recent": self._titles(db.jobs_recent(conn, 50), conn),
                    "lanes": lanes, "max_attempts": self.max_attempts(),
                    "running": sum(1 for j in active if j["state"] != "queued"), "queued": sum(1 for j in active if j["state"] == "queued")}

    def wait_idle(self, timeout: float = 60) -> bool:
        """Tests: block until no job is queued or running."""
        end = time.time() + timeout
        while time.time() < end:
            with self._session() as conn:
                if not db.jobs_active(conn):
                    return True
            time.sleep(0.05)
        return False

    # ------------------------------------------------------------ internals
    def _update(self, job_id: int, **fields) -> None:
        with self._session() as conn:
            db.job_update(conn, job_id, **fields)
        if "state" in fields:
            self._notify(job_id)

    def _notify(self, job_id: int, job: dict | None = None) -> None:
        """Tell listeners about a state change. Pass `job` when the caller already has the exact snapshot."""
        if not self.listeners:
            return
        if job is None:
            with self._session() as conn:
                job = db.job_get(conn, job_id)
        for fn in list(self.listeners):
            try:
                fn(job_id, job)
            except Exception:
                pass

    def _loop(self, lock) -> None:
        with closing(lock):
            try:
                self._dispatch()
            finally:
                # stop() may time out while a worker is still replacing a file.
                with self._cond:
                    workers = list(self._running.values())
                for worker in workers:
                    worker.thread.join()

    def _dispatch(self) -> None:
        last_swap_check = time.monotonic()
        try:
            while not self._stop.is_set():
                if time.monotonic() - last_swap_check >= 60:
                    last_swap_check = time.monotonic()
                    try:
                        self._retry_swaps()
                    except Exception:
                        pass  # never let a recovery retry kill the queue
                with self._cond:
                    if self._stop.is_set():
                        break
                    if not self._start_ready():
                        self._cond.wait(1.0)
        finally:
            c = getattr(self._local, "conn", None)
            if c is not None:
                c.close()
                self._local.conn = None

    def _start_ready(self) -> list[tuple[int, threading.Thread]]:
        policy = queue_policy(self._conn)
        if self.playback_hold() or policy["paused"] or policy["closed"]:
            return []
        busy = {lane: 0 for lane in LANE_NAMES}
        for r in self._running.values():
            busy[r.ctx.job.get("lane") or "gpu"] = busy.get(r.ctx.job.get("lane") or "gpu", 0) + 1
        started: list[tuple[int, threading.Thread]] = []
        now = time.time()
        for job in db.jobs_active(self._conn):
            if policy["max_jobs"] and len(self._running) >= policy["max_jobs"]:
                break
            if job["paused"] or job["state"] != "queued" or job["id"] in self._running:
                continue
            if job.get("not_before") and job["not_before"] > now:
                continue  # an auto-retry that's still waiting out its backoff
            lane = next((ln for ln in self._lanes_for(job) if busy.get(ln, 0) < self.lane_limit(ln)), None)
            if lane is None:
                continue
            busy[lane] = busy.get(lane, 0) + 1
            attempts = int(job.get("attempts") or 0) + 1
            db.job_update(self._conn, job["id"], state="running", started=time.time(), lane=lane, attempts=attempts,
                          not_before=None, stage=None, eta_sec=None, speed=None,
                          progress=(job.get("progress") or 0.0) if job.get("resume") else 0.0)
            job = db.job_get(self._conn, job["id"])
            file = db.get(self._conn, job["file_id"]) if job.get("file_id") else None
            ctx = Ctx(job=job, file=file, work=self.work_root() / f"job-{job['id']}", settings=self.settings, runner=self)
            t = threading.Thread(target=self._execute, args=(ctx,), name=f"reeldeal-job-{job['id']}", daemon=True)
            self._running[job["id"]] = _Running(ctx=ctx, thread=t)
            t.start()  # inside the lock: cancel()/stop() only ever see started threads
            started.append((job["id"], t))
        return started

    def _execute(self, ctx: Ctx) -> None:
        jid = ctx.job["id"]
        tail: deque[str] = deque(maxlen=40)
        outcome: dict = {"state": "failed", "error": "stopped for an unknown reason"}
        retryable = False
        discard = False
        plan: Plan | None = None
        estimate = ctx.job.get("estimated_seconds")
        if estimate is None and ctx.file:
            try:
                from .safety import estimate_seconds
                estimate = estimate_seconds(ctx.job["action"], ctx.file, ctx.job.get("params"), self._factors())
            except Exception:
                pass  # optional reporting must never block the worker
        self._notify(jid)  # "running" (set by the loop), from this thread so it can't overtake "queued" or trail "done"
        try:
            if ctx.job.get("file_id") and ctx.file is None:
                raise JobError("That video isn't in the library any more (removed or rescanned away).")
            # again at start: the queue may have sat for hours (drive filled up, file re-downloaded...)
            ctx.space = self.preflight(ctx.job["action"], ctx.file, self.work_root(), ctx.job.get("params")) or {}
            ctx.work.mkdir(parents=True, exist_ok=True)
            builder = self.builders.get(ctx.job["action"])
            if builder is None:
                raise JobError("This action isn't built yet - it arrives in a later update.")
            from .swap import SWAP_ACTIONS, fingerprint
            if ctx.file and ctx.job["action"] in SWAP_ACTIONS and Path(ctx.file["path"]).exists():
                ctx.source_identity = fingerprint(Path(ctx.file["path"]), ctx.cancelled)
            plan = builder(ctx)
            if plan.chunked is not None:
                from .chunked import run as run_chunked
                rc = run_chunked(ctx, plan.chunked, tail)
            else:
                rc = self._run_ffmpeg(ctx, plan.cmd, tail, duration=plan.duration, expected_bytes=plan.expected_bytes)
            if ctx.cancelled.is_set():
                outcome = self._stopped_outcome()
            elif rc != 0:
                last = next((ln for ln in reversed(tail) if ln.strip()), "")
                outcome = {"state": "failed", "error": f"ffmpeg failed (exit code {rc}): {last}"[:500]}
                retryable = True
            else:
                ctx.set_stage("finishing")
                extra = plan.finish(ctx) if plan.finish else None
                if ctx.cancelled.is_set() and not (extra or {}).get("undo"):
                    outcome = self._stopped_outcome()
                else:
                    extra = extra or {}
                    outcome = {"state": "done", "error": None, "result": extra.get("result"), "undo": extra.get("undo")}
        except Paused:
            outcome = self._stopped_outcome() if ctx.cancelled.is_set() else {
                "state": "queued", "finished": None, "attempts": ctx.job["attempts"] - 1,
                "stage": "waiting to resume", "error": None}
        except JobError as e:
            if ctx.cancelled.is_set():
                outcome = self._stopped_outcome()
            else:
                outcome = {"state": "failed", "error": str(e)}
                retryable = e.retryable
                discard = e.discard_work
                if plan is None and not retryable and not ctx.job.get("resume"):
                    # refused by the preflight or the builder before ffmpeg ran: no file was touched.
                    # Still "failed" (FINAL/RETRYABLE depend on it); the Queue page shows it as "Skipped".
                    outcome["result"] = {"refused": True}
        except OSError as e:  # the NAS dropped, a file vanished mid-copy...: worth another go
            outcome = {"state": "failed", "error": f"{type(e).__name__}: {e}"[:500]}
            retryable = not ctx.cancelled.is_set()
        except Exception as e:  # a bug must fail the job, never hang the queue
            outcome = {"state": "failed", "error": f"{type(e).__name__}: {e}"[:500]}
        finally:
            # A failed preflight or interrupted fingerprint must not erase prior work.
            has_chunks = plan.chunked is not None if plan is not None else bool(ctx.job.get("resume"))
            resumable = has_chunks and outcome["state"] in ("failed", "queued") and not discard
            if not resumable:
                shutil.rmtree(ctx.work, ignore_errors=True)
            elif plan is not None and outcome["state"] == "failed":
                try:  # keep the chunks (the slow part); the joined file is redone in a minute by the retry
                    Path(plan.chunked.out).unlink(missing_ok=True)
                except OSError:
                    pass
            end = time.time()
            fields = {"estimated_seconds": estimate,
                      "active_seconds": (ctx.job.get("active_seconds") or 0) + max(0, end - (ctx.job.get("started") or end)),
                      "finished": end, "eta_sec": None, "speed": None, "stage": None,
                      "log_tail": "\n".join(tail)[-4000:] or None, **outcome}
            if outcome["state"] == "done":
                fields.update(progress=1.0, journal=None, resume=None)
            elif not resumable:
                fields["resume"] = None
            attempts = int(ctx.job.get("attempts") or 1)
            if outcome["state"] == "failed" and retryable and not self._stop.is_set() and attempts < self.max_attempts():
                wait = RETRY_BACKOFF[min(attempts - 1, len(RETRY_BACKOFF) - 1)]
                fields.update(state="queued", finished=None, not_before=time.time() + wait,
                              stage=f"waiting to retry ({attempts + 1} of {self.max_attempts()}) in {wait} s",
                              error=f"Attempt {attempts} failed: {outcome['error']}"[:500])
            with self._cond:
                self._running.pop(jid, None)
                current = db.job_get(self._conn, jid)
                if current.get("journal") and outcome["state"] != "done":
                    fields.update(state="swapping", stage="waiting for recovery", finished=None)
                db.job_update(self._conn, jid, **fields)
                self._cond.notify_all()
            self._notify(jid)  # outside _cond so listeners never block queue operations
            c = getattr(self._local, "conn", None)
            if c is not None:  # this thread is done for good: don't leak its connection
                c.close()
                self._local.conn = None

    def _stopped_outcome(self) -> dict:
        if self._stop.is_set():  # app closing: it goes back in the queue and starts again (or resumes) next time
            return {"state": "queued", "error": "App closed while it was running; it picks up again on the next start.",
                    "finished": None}
        return {"state": "cancelled", "error": None}

    def run_child(self, ctx: Ctx, cmd: list[str], timeout: float, cwd: Path | None = None) -> tuple[int, str]:
        """Run a helper process (decode test, ffprobe...) that Cancel can kill. Returns (exit code, stderr)."""
        kw: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.PIPE, "stdin": subprocess.DEVNULL,
                    "text": True, "encoding": "utf-8", "errors": "replace", "cwd": str(cwd or ctx.work)}
        if IS_WIN:
            kw["creationflags"] = _NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        with self._cond:
            if ctx.cancelled.is_set():
                return -1, ""
            proc = subprocess.Popen(cmd, **kw)
            self._running[ctx.job["id"]].proc = proc
        try:
            _, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            return -1, f"timed out after {timeout:.0f} s"
        return proc.returncode, err or ""

    def _run_ffmpeg(self, ctx: Ctx, cmd: list[str], tail: deque, duration: float | None = None,
                    expected_bytes: int | None = None, t_offset: float = 0.0, base: float = 0.0, span: float = 1.0,
                    on_progress: Callable[[float], object] | None = None) -> int:
        """Run one ffmpeg with live progress. A resumed encode passes t_offset (seconds already done) and the
        share of the bar it covers (base/span), so the bar and ETA describe the whole job, not this one run."""
        cmd = list(cmd)
        if "-progress" not in cmd:
            cmd[1:1] = ["-progress", "pipe:1", "-nostats"]
        kw: dict = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "stdin": subprocess.DEVNULL,
                    "text": True, "encoding": "utf-8", "errors": "replace", "cwd": str(ctx.work)}
        if IS_WIN:
            kw["creationflags"] = _NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True  # own process group, so kill_tree gets everything
        with self._cond:
            if ctx.cancelled.is_set():
                return -1
            proc = subprocess.Popen(cmd, **kw)
            self._running[ctx.job["id"]].proc = proc

        def drain_stderr():
            for line in proc.stderr:
                tail.append(line.rstrip())

        err_t = threading.Thread(target=drain_stderr, daemon=True)
        err_t.start()
        duration = duration or ((ctx.file or {}).get("media") or {}).get("duration") or 0
        st: dict = {}
        last_write = 0.0
        for line in proc.stdout:
            if not parse_progress(line, st):
                continue
            now = time.time()
            if now - last_write < 0.5:
                continue
            last_write = now
            fields = {}
            t, speed = st.get("out_time"), st.get("speed")
            done = (t_offset + t) if t is not None else None
            frac = min(1.0, done / duration) if duration and done is not None else None
            if expected_bytes and st.get("bytes"):
                # out_time can lag on a sparse track during a stream copy; bytes written are a second opinion.
                frac = max(frac or 0.0, st["bytes"] / expected_bytes)
            if frac is not None:
                fields["progress"] = round(min(0.999, base + span * min(frac, 1.0)), 4)
                if speed and speed > 0 and duration:
                    fields["eta_sec"] = round(max(0.0, duration * (1 - min(frac, 1.0))) / speed, 1)
            if speed is not None:
                fields["speed"] = speed
            if fields:
                db.job_update(self._conn, ctx.job["id"], **fields)
            if on_progress is not None and t is not None:
                on_progress(t)
        rc = proc.wait()
        err_t.join(5)
        return rc


def default_lane_for(job: dict) -> str:
    return LANES.get(job.get("action"), "gpu")
