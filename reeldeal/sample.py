"""Phase 2.6: real sample encodes scored with VMAF, instead of the ballpark guess.

How a sample works (the approved plan, refining PHASES.md 2.6):
  1. Copy 6 short windows of the video (10 s each, spread from 10% to 90% of the runtime) to the local
     work folder with -c copy. The NAS is read once, so Wi-Fi only makes this slower, never different;
     Ethernet is used automatically when it's plugged in (Windows prefers the wired route).
  2. Encode every window with the real shrink settings (hevc_nvenc, see SHRINK_VIDEO_ARGS) at a CQ.
  3. Score each encode against its own local window with libvmaf (both the default and the 4K model in
     one pass, both sides forced to 10-bit 4:2:0, shortest=1 so a one-frame mismatch can't skew it).
  4. Target-VMAF search: the preset's target (Excellent 95 / Great 93 / Good 90) must be met by the mean,
     and the 5th-percentile frame by target - 3. Up to 3 CQs are tried; the highest (smallest) CQ that
     passes wins. If none passes, the sample says so: "can't reach that quality at a worthwhile size".
  5. Project the full size: measured video bitrate x duration, plus the audio/subtitles that are kept,
     plus a 640k Dolby Digital track if an add-dd fix is pending.
HDR sources are scored on PQ, which VMAF isn't calibrated for: their numbers are labelled approximate.
"""

from __future__ import annotations

import json
import math
import subprocess
import tempfile
import time
from pathlib import Path

from . import db, encoders, streams, tools
from .encoders import Factors, Options
from .jobs import Ctx, JobError, Plan

# target VMAF + the hevc_nvenc start CQ (other encoders: encoders.DEFAULTS / calibration.json)
PRESETS = {k: {"target": v["target"], "cq": encoders.DEFAULTS["hevc_nvenc"]["q"][k]} for k, v in encoders.PRESETS.items()}
P5_MARGIN = 3.0
SEGMENTS = 6
SEGMENT_SEC = 10.0
CQ_STEP = 2
MAX_TRIES = 3
MIN_DURATION = 120.0

# -maxrate/-bufsize matter: with only "-b:v 0", hevc_nvenc in FFmpeg 9.1 quietly caps VBR at ~20 Mbps
# for 4K, so every CQ below ~26 came out the same size (found on the first real Pulp Fiction sample).
# The 0.2.0 shrink args (hevc_nvenc, balanced): now built by encoders.video_args, kept here for old callers.
SHRINK_VIDEO_ARGS = ["-c:v", "hevc_nvenc", "-preset", "p7", *encoders._NVENC_COMMON, "-profile:v", "main10", "-pix_fmt", "p010le"]
HDR10_COLOR = encoders.HDR10_COLOR
SDR_COLOR = encoders.SDR_COLOR


def _sdr_color(video: dict | None) -> list[str]:
    return encoders.color_args(video, hdr10=False)


def video_args(cq: float, hdr10: bool, video: dict | None = None) -> list[str]:
    return encoders.video_args(encoders.ENCODERS["hevc_nvenc"], cq, Options(), video, hdr10)


def segment_starts(duration: float, n: int = SEGMENTS, length: float = SEGMENT_SEC) -> list[float]:
    """n starts spread from 10% to 90% of the runtime (skips logos and credits)."""
    if duration < MIN_DURATION:
        raise JobError("That video is too short to sample (under 2 minutes). Just shrink it and look.")
    lo, hi = duration * 0.10, min(duration * 0.90, duration - length - 1)
    step = (hi - lo) / (n - 1)
    return [round(lo + i * step, 2) for i in range(n)]


def percentile(values: list[float], p: float) -> float:
    s = sorted(values)
    if not s:
        return 0.0
    k = (len(s) - 1) * p / 100
    f = int(k)
    c = min(f + 1, len(s) - 1)
    return s[f] + (s[c] - s[f]) * (k - f)


def score_frames(frames: list[float]) -> dict:
    return {"mean": round(sum(frames) / len(frames), 2) if frames else 0.0,
            "p5": round(percentile(frames, 5), 2), "min": round(min(frames), 2) if frames else 0.0,
            "frames": len(frames)}


def passes(scores: dict, target: float) -> bool:
    return scores["mean"] >= target and scores["p5"] >= target - P5_MARGIN


def next_cq(tried: dict[float, bool], start: float) -> float | None:
    """Search: go up (smaller files) while it passes, down while it fails; stop at the boundary."""
    if not tried:
        return start
    if len(tried) >= MAX_TRIES:
        return None
    ok = [cq for cq, p in tried.items() if p]
    bad = [cq for cq, p in tried.items() if not p]
    if ok and bad and min(bad) - max(ok) <= CQ_STEP:
        return None  # bracketed
    if ok and not bad:
        nxt = max(ok) + CQ_STEP
        return None if nxt > 51 or nxt in tried else nxt
    if bad and not ok:
        nxt = max(0.0, min(bad) - CQ_STEP)
        return None if nxt in tried else nxt
    return None


def project_size(media: dict, video_bps: float, add_dd: bool, opts: Options | None = None, path: str = "x.mkv") -> int:
    """Measured video bits x duration, plus the sound/subtitle tracks the options keep (and any new DD track)."""
    o = opts or Options()
    sp = streams.plan(media, path, o.audio, o.subs, add_dd=add_dd, footage=o.profile == "footage")
    return int((video_bps + sp.kept_bps) * (media.get("duration") or 0) / 8 * 1.005)


def cache_key(vargs: list[str], windows: list[dict]) -> str:
    """Everything besides the file and CQ that changes a sample's score: encoder args and where the windows are."""
    import hashlib
    blob = json.dumps(["validated-v2", vargs, [round(w["start"], 2) for w in windows], SEGMENT_SEC])
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def vmaf_filter(log_name: str, ref_filter: str | None = None, *, threads: int = 16) -> str:
    # two levels of escaping: the filtergraph eats one backslash, libvmaf's model list needs the other
    models = r"version=vmaf_v0.6.1\\:name=vmaf|version=vmaf_4k_v0.6.1\\:name=vmaf_4k"
    # Pair frames by their number, not their timestamps: MKV's 1 ms clock rounds 23.976 fps differently
    # in the encode and the copied window (.084 vs .083), and timestamp pairing then compared the wrong
    # frames (a 99 VMAF encode scored 79). The encode is frame-for-frame, so frame N matches frame N.
    # With the 1080p cap the reference is scaled the same way: the score is the encode's quality at 1080p,
    # not how much detail the downscale threw away (the UI says so).
    ref = f"{ref_filter}," if ref_filter else ""
    return (f"[0:v]format=yuv420p10le,setpts=N/(24*TB)[d];[1:v]{ref}format=yuv420p10le,setpts=N/(24*TB)[r];"
            f"[d][r]libvmaf=model={models}:shortest=1:n_threads={threads}:log_fmt=json:log_path={log_name}")


def read_vmaf_log(path: Path) -> dict[str, list[float]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, list[float]] = {"vmaf": [], "vmaf_4k": []}
    frames = data["frames"]
    if not isinstance(frames, list) or not frames:
        raise ValueError("No VMAF frames")
    for index, frame in enumerate(frames):
        if frame["frameNum"] != index:
            raise ValueError("Missing VMAF frame")
        for key in out:
            value = frame["metrics"][key]
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError("Invalid VMAF metric")
            out[key].append(float(value))
    return out


def score_window(ffmpeg, enc, ref, work, log, vf=None, ctx=None):
    """Use the same bounded retry in queued samples and standalone calibration."""
    inputs = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-i", str(enc), "-i", str(ref)]
    # A previous run may have left valid-looking JSON in a reused work folder.
    with tempfile.TemporaryDirectory(dir=work, prefix="score-") as folder:
        for threads in (16, 1):
            name = Path(folder).name + "/" + (log if threads == 16 else "retry_" + log)
            cmd = [*inputs, "-lavfi", vmaf_filter(name, vf, threads=threads), "-f", "null", "-"]
            if ctx is None:
                proc = subprocess.run(cmd, cwd=work, capture_output=True, text=True, timeout=1800,
                                      encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                rc, err = proc.returncode, proc.stderr
            else:
                rc, err = ctx.runner.run_child(ctx, cmd, 1800)
                if ctx.cancelled.is_set():
                    raise JobError("cancelled")
            if threads == 16 and (rc & 0xffffffff) == 0xC0000008:
                continue
            try:
                if rc:
                    raise ValueError((err.strip().splitlines() or [f"exit code {rc}"])[-1])
                return read_vmaf_log(work / name)
            except (OSError, KeyError, TypeError, ValueError, OverflowError) as exc:
                message = f"Scoring a sample failed: {exc}"[:400]
                if ctx is None:
                    raise RuntimeError(message) from exc
                raise JobError(message, retryable=True) from exc


class Sampler:
    """Runs inside one job (its own work folder, its own cancel)."""

    def __init__(self, ctx: Ctx, opts: Options | str):
        if isinstance(opts, str):
            opts = Options.parse({"preset": opts})
        self.ctx, self.opts, self.preset = ctx, opts, opts.preset
        self.enc = opts.encoder((ctx.job or {}).get("lane"))
        self.factors = Factors.load(getattr(ctx.runner, "data_dir", None))
        self.media = (ctx.file or {}).get("media") or {}
        self.v = self.media.get("video") or {}
        self.ffmpeg = tools.find_tool("ffmpeg")
        if not self.ffmpeg:
            raise JobError("ffmpeg not found")
        self.hdr10 = self.v.get("hdr_base") == "HDR10"
        self.vf = encoders.video_filter(self.v, opts)
        self.model = "vmaf_4k" if self.v.get("resolution") == "4K" and not self.vf else "vmaf"
        self.windows: list[dict] = []

    def check(self) -> None:
        if not self.v:
            raise JobError("There's no video to sample.")
        if self.v.get("interlaced"):
            raise JobError("That video is interlaced (an old DVD/TV recording). VMAF scores on interlaced "
                           "frames are junk, so sampling it is off until deinterlacing is decided.")
        dv = self.v.get("dolby_vision") or {}
        if dv.get("profile") == 5:
            raise JobError("Dolby Vision profile 5 needs a color conversion first (not built yet).")

    def run(self, ctx: Ctx, cmd: list[str], timeout: float, what: str) -> None:
        rc, err = ctx.runner.run_child(ctx, cmd, timeout)
        self._check_exit(ctx, rc, err, what)

    @staticmethod
    def _check_exit(ctx: Ctx, rc: int, err: str, what: str) -> None:
        if ctx.cancelled.is_set():
            raise JobError("cancelled")
        if rc != 0:
            last = (err.strip().splitlines() or [f"exit code {rc}"])[-1]
            raise JobError(f"{what} failed: {last}"[:400], retryable=True)

    def _score(self, enc: Path, ref: Path, log: str) -> dict[str, list[float]]:
        return score_window(self.ffmpeg, enc, ref, self.ctx.work, log, self.vf, self.ctx)

    def progress(self, frac: float) -> None:
        db.job_update(self.ctx.runner._conn, self.ctx.job["id"], progress=round(min(0.99, frac), 3))

    def copy_windows(self) -> None:
        """Step 1: one read of the NAS per window."""
        t0, read = time.time(), 0
        v_idx = self.v.get("v_index") or 0
        for i, start in enumerate(segment_starts(self.media.get("duration") or 0)):
            out = self.ctx.work / f"win{i}.mkv"
            self.run(self.ctx, [self.ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", "-ss", f"{start}",
                                "-i", tools.long_path(self.ctx.file["path"]), "-t", f"{SEGMENT_SEC}", "-map", f"0:v:{v_idx}", "-c", "copy",
                                "-an", "-sn", "-dn", str(out)], 300, "Copying a sample window")
            raw, err = tools.ffprobe(str(out), timeout=60)
            dur = float(((raw or {}).get("format") or {}).get("duration") or SEGMENT_SEC)
            read += out.stat().st_size
            self.windows.append({"start": start, "path": out, "duration": dur, "bytes": out.stat().st_size})
            self.progress(0.15 * (i + 1) / SEGMENTS)
        secs = max(0.001, time.time() - t0)
        self.read = {"bytes": read, "seconds": round(secs, 1), "mb_per_s": round(read / secs / 1e6, 1)}

    def try_cq(self, cq: float, step: int, steps: int) -> dict:
        """Steps 2-3 for one CQ, remembered per file + encoder settings + CQ, so a retried or repeated sample
        doesn't encode and score the same thing twice."""
        file = self.ctx.file or {}
        key = cache_key([*encoders.video_args(self.enc, cq, self.opts, self.v, self.hdr10), self.vf or ""], self.windows)
        enc = self.enc.id
        if file.get("id") is not None:
            hit = db.vmaf_cache_get(self.ctx.runner._conn, file["id"], file.get("size") or 0, file.get("mtime") or 0, enc, key, cq)
            if hit:
                self.progress(0.15 + 0.85 * (step + 1) / steps)
                return {**hit, "cached": True}
        r = self._try_cq(cq, step, steps)
        if file.get("id") is not None:
            db.vmaf_cache_put(self.ctx.runner._conn, file["id"], file.get("size") or 0, file.get("mtime") or 0, enc, key, cq, r)
        return r

    def _try_cq(self, cq: float, step: int, steps: int) -> dict:
        """Encode every window, score it, pool the frames."""
        enc_bytes, enc_secs, frames = 0, 0.0, {"vmaf": [], "vmaf_4k": []}
        segs = []
        for i, w in enumerate(self.windows):
            enc = self.ctx.work / f"enc{i}_{cq:g}.mkv"
            vf = ["-vf", self.vf] if self.vf else []
            self.run(self.ctx, [self.ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", str(w["path"]),
                                "-map", "0:v:0", *encoders.video_args(self.enc, cq, self.opts, self.v, self.hdr10), *vf,
                                "-an", "-sn", str(enc)], 900 * (6 if self.enc.lane == "cpu" else 1), "Encoding a sample")
            log = f"vmaf{i}_{cq:g}.json"
            got = self._score(enc, w["path"], log)
            size = enc.stat().st_size
            enc_bytes += size
            enc_secs += w["duration"]
            for k in frames:
                frames[k] += got[k]
            segs.append({"start": w["start"], "kbps": round(size * 8 / w["duration"] / 1000),
                         **{k: score_frames(v)["mean"] for k, v in got.items() if v}})
            enc.unlink(missing_ok=True)
            self.progress(0.15 + 0.85 * (step + (i + 1) / len(self.windows)) / steps)
        scores = {k: score_frames(v) for k, v in frames.items() if v}
        gate = scores.get(self.model) or scores.get("vmaf")
        if not gate:
            raise JobError("Scoring a sample produced no VMAF frames.")
        return {"cq": cq, "video_bps": enc_bytes * 8 / enc_secs if enc_secs else 0, "scores": scores,
                "gate": gate, "segments": segs}

    def sample(self) -> dict:
        self.check()
        t0 = time.time()
        self.copy_windows()
        p = {"target": encoders.PRESETS[self.preset]["target"], "cq": self.factors.start_q(self.enc.id, self.preset)}
        step = encoders.q_step(self.enc)
        tried: dict[float, bool] = {}
        runs = []
        while (cq := encoders.next_q(self.enc, tried, p["cq"], step, MAX_TRIES)) is not None:
            r = self.try_cq(cq, len(runs), MAX_TRIES)
            r["passed"] = passes(r["gate"], p["target"])
            tried[cq] = r["passed"]
            runs.append(r)
        good = [r for r in runs if r["passed"]]
        best = max(good, key=lambda r: r["cq"]) if good else min(runs, key=lambda r: r["cq"])
        fixes = (((self.ctx.file or {}).get("analysis") or {}).get("estimate") or {}).get("fixes") or []
        add_dd = any(f.get("id") == "add-dd" for f in fixes)
        projected = project_size(self.media, best["video_bps"], add_dd, self.opts, (self.ctx.file or {}).get("path") or "x.mkv")
        return {
            "preset": self.preset, "target": p["target"], "encoder": self.enc.id, "cq": best["cq"] if good else None,
            "passed": bool(good), "model": self.model, "approximate": self.hdr10 or self.v.get("hdr_base") in ("PQ", "HLG"),
            "vmaf_mean": best["gate"]["mean"], "vmaf_p5": best["gate"]["p5"], "vmaf_min": best["gate"]["min"],
            "projected_size": projected, "elapsed": round(time.time() - t0, 1),
            "detail": {"tries": [{k: r[k] for k in ("cq", "video_bps", "scores", "passed", "segments")} for r in runs],
                       "read": self.read, "windows": [{"start": w["start"], "duration": w["duration"]} for w in self.windows],
                       "add_dd_included": add_dd, "options": self.opts.to_dict(), "video_bps": best["video_bps"],
                       "lane": (self.ctx.job or {}).get("lane") or self.enc.lane},
        }


def build_sample(ctx: Ctx) -> Plan:
    """The sample job: all its work happens in finish (several ffmpeg runs); the Plan's command is a no-op."""
    from .actions import check_players, job_options
    opts = job_options(ctx)
    check_players(ctx, opts)
    sampler = Sampler(ctx, opts)
    sampler.check()

    def finish(c: Ctx) -> dict:
        res = sampler.sample()
        file = c.file or {}
        db.sample_add(c.runner._conn, {"file_id": file["id"], "job_id": c.job["id"], "file_size": file["size"],
                                       "file_mtime": file["mtime"], "created": time.time(),
                                       **{k: (int(v) if isinstance(v, bool) else v) for k, v in res.items()}})
        size = file.get("size") or 0
        return {"result": {**{k: res[k] for k in ("preset", "target", "encoder", "cq", "passed", "model", "approximate",
                                                  "vmaf_mean", "vmaf_p5", "vmaf_min", "projected_size", "elapsed")},
                           "savings": size - res["projected_size"] if size else None, "read": res["detail"]["read"]}}
    return Plan(cmd=[sampler.ffmpeg, "-hide_banner", "-version"], duration=None, finish=finish)
