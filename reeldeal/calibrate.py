"""The calibration sweep: how big and how fast each encoder really is, on your own files and hardware.

    .venv\\Scripts\\python.exe -m reeldeal.calibrate               run (resumes where it stopped)
    .venv\\Scripts\\python.exe -m reeldeal.calibrate --fit-only    just rebuild calibration.json from what's measured
    .venv\\Scripts\\python.exe -m reeldeal.calibrate --plan        list the files and the work, run nothing

What it does, per file (the real videos behind tests/fixtures, found through the library database):
  1. copies 4 ten-second windows (10%..90% of the runtime) to the local work folder, once (~50 MB per file
     read from the NAS; reused on every resume)
  2. for each encoder, encodes every window at 5 quality values (balanced speed) and scores each against its
     window with VMAF, exactly like a sample job does
  3. appends one line per (file, encoder, q) to calibration-runs.jsonl in the data folder, so a reboot, a crash
     or the morning cut-off loses at most the step that was running
Then fit(): the q each preset needs (median over files), each encoder's size relative to hevc_nvenc at the same
VMAF, each preset's size relative to Excellent, and each encoder's speed (x realtime, 4K and HD).
-> calibration.json, which encoders.Factors reads (the UI then shows "calibrated" instead of "ballpark").

Plex comes first: it won't start, and stops starting new steps, between 19:00 and 23:59 local time, and stops
at --until (default 06:30).
Speed: a GPU lane and a CPU lane run side by side (--gpu-workers, default 2: the RTX 5080 has two NVENC engines;
--cpu-workers, default 2: two x265/SVT-AV1 encodes share the i9's 32 threads better than one). Each lane works
through its own encoders in order (GPU: hevc_nvenc then av1_nvenc; CPU: x265 then SVT-AV1).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import config, encoders, tools
from .encoders import ENCODERS, Options
from .sample import percentile, read_vmaf_log, segment_starts, vmaf_filter

FIXTURES = config.PROJECT_DIR / "tests" / "fixtures"
WINDOWS = 4
WINDOW_SEC = 10.0
ORDER = ("hevc_nvenc", "av1_nvenc", "libx265", "libsvtav1")
PLEX_HOURS = (19, 24)  # 7 PM to midnight: Plex time, hands off
_NO_WINDOW = getattr(tools, "_NO_WINDOW", 0)


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


EXTRA_Q: list[int] = []  # --extra-q: more points past the top of the grid (low-VMAF presets on easy content)


def grid(enc: str) -> list[int]:
    """5 quality values spanning Archive..Compact for that encoder, plus a margin past each end."""
    qs = sorted(encoders.DEFAULTS[enc]["q"].values())
    lo, hi = qs[0] - (2 if ENCODERS[enc].q_max <= 51 else 3), qs[-1] + (2 if ENCODERS[enc].q_max <= 51 else 3)
    step = (hi - lo) / 4
    return sorted({int(round(lo + i * step)) for i in range(5)} | {q for q in EXTRA_Q if q <= ENCODERS[enc].q_max})


def plex_time(now: datetime | None = None) -> bool:
    h = (now or datetime.now()).hour
    return PLEX_HOURS[0] <= h < PLEX_HOURS[1]


def deadline(until: str, now: datetime | None = None) -> datetime:
    now = now or datetime.now()
    hh, mm = (int(x) for x in until.split(":"))
    d = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return d if d > now else d + timedelta(days=1)


# ---------------------------------------------------------------- which files
def fixture_files(data_dir: Path) -> list[dict]:
    """The real files behind the fixtures: path + normalized media from the library database, or (if the database
    can't be read or doesn't know a file) from a fresh ffprobe of its P:\\ path."""
    wanted = {}
    for m in sorted(FIXTURES.glob("*.meta.json")):
        meta = json.loads(m.read_text(encoding="utf-8-sig"))
        wanted[meta["display_path"].lower()] = (m.name[: -len(".meta.json")], meta)
    found: dict[str, dict] = {}
    db_path = data_dir / "library.db"
    if db_path.exists():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                for path, disp, media in conn.execute("SELECT path, display_path, media FROM files WHERE media IS NOT NULL"):
                    hit = wanted.get((disp or "").lower())
                    if hit:
                        found[hit[0]] = {"key": hit[0], "path": path, "media": json.loads(media)}
            finally:
                conn.close()
        except sqlite3.DatabaseError as e:
            log(f"library database unreadable ({e}); probing the files directly instead")
            found = {}
    for disp, (key, meta) in wanted.items():
        if key in found:
            continue
        from .probe import normalize
        from .sources import resolve
        path = resolve(meta["display_path"])["path"]
        raw, err = tools.ffprobe(path, timeout=90)
        if raw is None:
            log(f"{key}: can't probe {meta['display_path']} ({err})")
            continue
        found[key] = {"key": key, "path": path, "media": normalize(raw, None, size=meta.get("size"))}
    return sorted(found.values(), key=lambda f: f["key"])


def usable(f: dict) -> str | None:
    """Why a file can't be calibrated on, or None."""
    m = f["media"]
    v = m.get("video") or {}
    if not m.get("ok") or not v:
        return "no playable video"
    if v.get("interlaced"):
        return "interlaced"
    if (v.get("dolby_vision") or {}).get("profile") == 5:
        return "Dolby Vision 5"
    if v.get("hdr_base") in ("PQ", "HLG"):
        return f"{v['hdr_base']} without HDR10 metadata"
    if (m.get("duration") or 0) < 120:
        return "too short"
    return None


# ---------------------------------------------------------------- measuring
def run(cmd: list[str], timeout: float, cwd: Path | None = None) -> None:
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd, creationflags=_NO_WINDOW,
                       encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError((p.stderr.strip().splitlines() or [f"exit {p.returncode}"])[-1][:300])


def copy_windows(ffmpeg: str, f: dict, work: Path) -> list[Path]:
    work.mkdir(parents=True, exist_ok=True)
    v_idx = (f["media"].get("video") or {}).get("v_index") or 0
    starts = segment_starts(f["media"]["duration"], WINDOWS, WINDOW_SEC)
    out = []
    for i, s in enumerate(starts):
        w = work / f"win{i}.mkv"
        if not (w.exists() and w.stat().st_size > 0):
            tmp = work / f"win{i}.tmp.mkv"
            # A file with broken cues can make a seek read the whole file: the timeout stops that.
            run([ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", "-ss", f"{s}", "-i", tools.long_path(f["path"]),
                 "-t", f"{WINDOW_SEC}", "-map", f"0:v:{v_idx}", "-c", "copy", "-an", "-sn", "-dn", str(tmp)], 180)
            tmp.replace(w)
        out.append(w)
    return out


CPU_THREADS = 0  # --cpu-threads: x265 sets its own thread affinity (ignores the process's), so cap its pool directly


def _capped(args: list[str]) -> list[str]:
    if CPU_THREADS and "-x265-params" in args:
        i = args.index("-x265-params") + 1
        args = [*args[:i], args[i] + f":pools={CPU_THREADS}", *args[i + 1:]]
    return args


def measure(ffmpeg: str, f: dict, wins: list[Path], enc_id: str, q: int, work: Path) -> dict:
    v = f["media"]["video"]
    hdr10 = v.get("hdr_base") == "HDR10"
    enc = ENCODERS[enc_id]
    model = "vmaf_4k" if v.get("resolution") == "4K" else "vmaf"
    frames: list[float] = []
    enc_secs = media_secs = 0.0
    bits = 0
    timeout = 900 * (8 if enc.lane == "cpu" else 1)
    for i, w in enumerate(wins):
        out = work / f"e_{enc_id}_{q}_{i}.mkv"
        t0 = time.time()
        run([ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", str(w), "-map", "0:v:0",
             *_capped(encoders.video_args(enc, q, Options(), v, hdr10)), "-an", "-sn", str(out)], timeout)
        enc_secs += time.time() - t0
        raw, _ = tools.ffprobe(str(w), timeout=60)
        dur = float(((raw or {}).get("format") or {}).get("duration") or WINDOW_SEC)
        media_secs += dur
        bits += out.stat().st_size * 8
        name = f"v_{enc_id}_{q}_{i}.json"
        run([ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-i", str(out), "-i", str(w), "-lavfi", vmaf_filter(name),
             "-f", "null", "-"], 1800, cwd=work)
        got = read_vmaf_log(work / name)
        frames += got.get(model) or got["vmaf"]
        out.unlink(missing_ok=True)
        (work / name).unlink(missing_ok=True)
    return {"key": f["key"], "encoder": enc_id, "speed": "balanced", "q": q, "video_bps": bits / media_secs if media_secs else 0,
            "mean": round(statistics.fmean(frames), 3) if frames else None, "p5": round(percentile(frames, 5), 3),
            "frames": len(frames), "model": model, "enc_seconds": round(enc_secs, 2), "media_seconds": round(media_secs, 2),
            "bucket": encoders.bucket(v), "hdr": bool(hdr10), "when": time.time()}


def load_runs(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass  # a half-written last line after a crash
    return out


# ---------------------------------------------------------------- fitting
def _at_target(points: list[dict], target: float) -> tuple[float, float] | None:
    """(q, video_bps) where the VMAF mean crosses target, interpolated (q linear, bits log-linear). None if the
    sweep didn't bracket it."""
    pts = sorted((p for p in points if p.get("mean") is not None and p.get("video_bps")), key=lambda p: p["q"])
    for a, b in zip(pts, pts[1:]):
        if a["mean"] >= target >= b["mean"] and a["mean"] != b["mean"]:
            t = (a["mean"] - target) / (a["mean"] - b["mean"])
            q = a["q"] + t * (b["q"] - a["q"])
            import math
            bps = math.exp(math.log(a["video_bps"]) + t * (math.log(b["video_bps"]) - math.log(a["video_bps"])))
            return q, bps
    return None


def fit(runs: list[dict]) -> dict:
    by: dict[tuple[str, str], list[dict]] = {}
    for r in runs:
        if r.get("error"):
            continue
        by.setdefault((r["key"], r["encoder"]), []).append(r)
    keys = sorted({k for k, _ in by})
    at = {(k, e, p): _at_target(by.get((k, e), []), encoders.PRESETS[p]["target"])
          for k in keys for e in ORDER for p in encoders.PRESET_ORDER}
    cal: dict = {"version": 1, "created": time.time(), "files": len(keys), "encoders": {}, "preset_scale": {}, "points": {}}
    for e in ORDER:
        q = {p: round(statistics.median(xs), 1) for p in encoders.PRESET_ORDER
             if (xs := [at[(k, e, p)][0] for k in keys if at[(k, e, p)]])}
        prev = None
        for p in encoders.PRESET_ORDER:  # lower quality never gets a lower q (medians over different files can cross)
            if p in q:
                if prev is not None and q[p] < prev:
                    q[p] = prev
                prev = q[p]
        ratios = [at[(k, e, p)][1] / at[(k, "hevc_nvenc", p)][1] for k in keys for p in encoders.PRESET_ORDER
                  if at[(k, e, p)] and at[(k, "hevc_nvenc", p)]]
        speed = {}
        for b in ("4K", "HD"):
            xs = [r["media_seconds"] / r["enc_seconds"] for (k, en), rs in by.items() if en == e for r in rs
                  if r["bucket"] == b and r.get("enc_seconds")]
            if xs:
                speed[b] = round(statistics.median(xs), 2)
        if q or speed:
            cal["encoders"][e] = {"q": q, "speed": speed, "size": round(statistics.median(ratios), 3) if ratios else None,
                                  "size_samples": len(ratios), "files": sum(1 for k in keys if by.get((k, e)))}
        cal["points"][e] = sum(len(rs) for (k, en), rs in by.items() if en == e)
    for p in encoders.PRESET_ORDER:
        xs = [at[(k, "hevc_nvenc", p)][1] / at[(k, "hevc_nvenc", "excellent")][1] for k in keys
              if at[(k, "hevc_nvenc", p)] and at[(k, "hevc_nvenc", "excellent")]]
        if xs:
            cal["preset_scale"][p] = round(statistics.median(xs), 3)
    if "hevc_nvenc" in cal["encoders"]:
        cal["encoders"]["hevc_nvenc"]["size"] = 1.0  # the reference, by definition
    return cal


def write_fit(data_dir: Path) -> dict:
    cal = fit(load_runs(data_dir / "calibration-runs.jsonl"))
    tmp = data_dir / (encoders.CAL_FILE + ".tmp")
    tmp.write_text(json.dumps(cal, indent=2), encoding="utf-8")
    tmp.replace(data_dir / encoders.CAL_FILE)
    return cal


# ---------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m reeldeal.calibrate")
    ap.add_argument("--until", default="06:30", help="local time to stop starting new steps (HH:MM)")
    ap.add_argument("--encoders", default=",".join(ORDER))
    ap.add_argument("--only", default="", help="comma-separated fixture keys")
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--prefetch", action="store_true", help="only copy the sample windows locally")
    ap.add_argument("--fit-only", action="store_true")
    ap.add_argument("--force", action="store_true", help="ignore the 7 PM - midnight Plex block (don't)")
    ap.add_argument("--gpu-workers", type=int, default=2)
    ap.add_argument("--cpu-workers", type=int, default=2)
    ap.add_argument("--extra-q", default="", help="comma-separated extra quality values to sweep")
    ap.add_argument("--cpu-threads", type=int, default=0, help="cap x265's thread pool (0 = all)")
    a = ap.parse_args(argv)
    global CPU_THREADS, EXTRA_Q
    EXTRA_Q = [int(x) for x in a.extra_q.split(",") if x.strip()]
    CPU_THREADS = max(0, a.cpu_threads)
    data_dir = config.data_dir()
    runs_path = data_dir / "calibration-runs.jsonl"
    if a.fit_only:
        cal = write_fit(data_dir)
        log(f"fit: {json.dumps(cal['encoders'])}")
        return 0
    ffmpeg = tools.find_tool("ffmpeg")
    if not ffmpeg:
        log("ffmpeg not found")
        return 2
    files = fixture_files(data_dir)
    if a.only:
        keep = set(a.only.split(","))
        files = [f for f in files if f["key"] in keep]
    encs = [e for e in ORDER if e in a.encoders.split(",")]
    done = {(r["key"], r["encoder"], r["q"]) for r in load_runs(runs_path)}
    todo = [(e, f, q) for e in encs for f in files if not usable(f) for q in grid(e) if (f["key"], e, q) not in done]
    for f in files:
        why = usable(f)
        log(f"{f['key']:<32} {'skip: ' + why if why else encoders.bucket(f['media'].get('video'))}")
    log(f"{len(files)} files, {len(todo)} steps left (of {len(done) + len(todo)}); grids: "
        + ", ".join(f"{e} {grid(e)}" for e in encs))
    if a.prefetch:  # just the NAS reads (~50 MB per file), so the night is pure encoding
        if plex_time() and not a.force:
            log("7 PM - midnight is Plex time: not reading from the NAS now")
            return 1
        for f in files:
            if usable(f):
                continue
            t0 = time.time()
            try:
                copy_windows(ffmpeg, f, data_dir / "calibration-work" / f["key"])
                log(f"{f['key']}: windows ready ({time.time() - t0:.0f}s)")
            except (RuntimeError, subprocess.TimeoutExpired, OSError) as ex:
                log(f"{f['key']}: COPY FAILED, it will be skipped: {str(ex)[:200]}")
        return 0
    if a.plan or not todo:
        if not todo and not a.plan:
            write_fit(data_dir)
        return 0
    stop_at = deadline(a.until)
    log(f"stops starting new steps at {stop_at:%Y-%m-%d %H:%M}; {a.gpu_workers} GPU + {a.cpu_workers} CPU workers")
    root = data_dir / "calibration-work"
    queues = {"gpu": [t for t in todo if ENCODERS[t[0]].lane == "gpu"], "cpu": [t for t in todo if ENCODERS[t[0]].lane == "cpu"]}
    lock = threading.Lock()
    file_locks: dict[str, threading.Lock] = {f["key"]: threading.Lock() for f in files}
    wins_for: dict[str, list[Path]] = {}
    bad_files: dict[str, str] = {}
    state = {"n": 0, "stop": None}

    def windows(f: dict) -> list[Path]:
        with file_locks[f["key"]]:  # one NAS read per file, whichever worker gets there first
            if f["key"] in bad_files:  # a copy that failed once (broken index, say) isn't retried 20 times
                raise RuntimeError(f"windows unavailable: {bad_files[f['key']]}")
            if f["key"] not in wins_for:
                try:
                    wins_for[f["key"]] = copy_windows(ffmpeg, f, root / f["key"])
                except (RuntimeError, subprocess.TimeoutExpired, OSError) as ex:
                    bad_files[f["key"]] = str(ex)[:200]
                    raise
            return wins_for[f["key"]]

    def worker(lane: str) -> None:
        while True:
            with lock:
                if state["stop"] or not queues[lane]:
                    return
                if datetime.now() >= stop_at:
                    state["stop"] = "deadline reached"
                    return
                if plex_time() and not a.force:
                    state["stop"] = "7 PM - midnight is Plex time"
                    return
                e, f, q = queues[lane].pop(0)
            try:
                r = measure(ffmpeg, f, windows(f), e, q, root / f["key"])
            except (RuntimeError, subprocess.TimeoutExpired, OSError) as ex:
                r = {"key": f["key"], "encoder": e, "q": q, "error": str(ex)[:300], "when": time.time()}
            with lock:
                with runs_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(r) + "\n")
                state["n"] += 1
                n = state["n"]
                log(f"{n}/{len(todo)} {f['key']} {e} q{q}: " + (
                    f"VMAF {r['mean']} p5 {r['p5']} {r['video_bps'] / 1e6:.1f} Mbps {r['media_seconds'] / max(r['enc_seconds'], 0.01):.2f}x"
                    if not r.get("error") else "ERROR " + r["error"]))
                if n % 10 == 0:
                    write_fit(data_dir)

    threads = [threading.Thread(target=worker, args=(lane,), name=f"cal-{lane}-{i}", daemon=True)
               for lane, k in (("gpu", a.gpu_workers), ("cpu", a.cpu_workers)) for i in range(max(0, k))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if state["stop"]:
        log(f"stopped: {state['stop']}")
    cal = write_fit(data_dir)
    log("calibration.json written: " + json.dumps({e: {k: v for k, v in d.items() if k in ('size', 'speed', 'q')}
                                                    for e, d in cal["encoders"].items()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
