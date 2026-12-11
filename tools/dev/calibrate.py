"""Calibration sweep (VMAF plan, step A): what CQ does each kind of video need for 95 / 93 / 90?

Read-only on the library: copies 6 short windows of each title to a local folder, encodes them with the
exact shrink settings at CQ 18..30, scores each with VMAF, and writes one CSV row per (title, CQ).
Run it as a background job on the encoding PC, ideally while nobody is streaming from Plex:

    .\\.venv\\Scripts\\python tools\\dev\\calibrate.py            (all fixture titles but the broken one)
    .\\.venv\\Scripts\\python tools\\dev\\calibrate.py --only pulp  (key substring filter)

Output: %LOCALAPPDATA%\\ReelDeal\\calibration\\calibration.csv and report.txt. Resumable: titles already in
the CSV are skipped.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from reeldeal import tools  # noqa: E402
from reeldeal.probe import normalize  # noqa: E402
from reeldeal.sample import (P5_MARGIN, SEGMENT_SEC, read_vmaf_log, score_frames, segment_starts,  # noqa: E402
                             video_args, vmaf_filter)

FIXTURES = ROOT / "tests" / "fixtures"
SKIP = {"goonies_broken"}
CQS = [18, 20, 22, 24, 26, 28, 30]
TARGETS = {"excellent": 95.0, "great": 93.0, "good": 90.0}
# Where the P: share really lives (a bridge session may not have P: mapped). Set REELDEAL_LIBRARY_UNC.
DRIVES = {"P:\\": os.environ.get("REELDEAL_LIBRARY_UNC", "\\\\nas\\media\\")}
FIELDS = ["key", "res", "hdr", "codec", "src_mbps", "cq", "mbps", "vmaf_mean", "vmaf_p5", "vmaf_min",
          "model", "enc_fps", "vmaf_fps", "frames"]


def real_path(display: str) -> str:
    for d, unc in DRIVES.items():
        if display.upper().startswith(d) and not os.path.exists(display):
            return unc + display[len(d):]
    return display


def run(cmd, cwd=None, timeout=3600):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError((p.stderr.strip().splitlines() or [f"exit {p.returncode}"])[-1])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--out", default=os.path.expandvars(r"%LOCALAPPDATA%\ReelDeal\calibration"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    csv_path = out / "calibration.csv"
    done = set()
    if csv_path.exists():
        with open(csv_path, newline="", encoding="utf-8") as f:
            done = {r["key"] for r in csv.DictReader(f)}
    ff = tools.find_tool("ffmpeg")
    keys = sorted(p.name[: -len(".meta.json")] for p in FIXTURES.glob("*.meta.json"))
    keys = [k for k in keys if k not in SKIP and args.only in k and k not in done]
    print(f"{len(keys)} titles to do, {len(done)} already in {csv_path}", flush=True)
    new_file = not csv_path.exists()
    with open(csv_path, "a", newline="", encoding="utf-8") as fcsv:
        w = csv.DictWriter(fcsv, fieldnames=FIELDS)
        if new_file:
            w.writeheader()
        for key in keys:
            meta = json.loads((FIXTURES / f"{key}.meta.json").read_text(encoding="utf-8-sig"))
            raw = json.loads((FIXTURES / f"{key}.json").read_text(encoding="utf-8"))
            media = normalize(raw, None, size=meta["size"])
            v = media["video"]
            src = real_path(meta["display_path"])
            work = out / f"work-{key}"
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir()
            t0 = time.time()
            try:
                starts = segment_starts(media["duration"])
            except Exception as e:
                print(f"{key}: skipped ({e})", flush=True)
                continue
            if v.get("interlaced"):
                print(f"{key}: skipped (interlaced)", flush=True)
                continue
            print(f"{key}: {v['resolution']} {v['hdr']} {v['codec']}, copying windows...", flush=True)
            wins = []
            for i, s in enumerate(starts):
                p = work / f"win{i}.mkv"
                run([ff, "-hide_banner", "-nostdin", "-y", "-v", "error", "-ss", f"{s}", "-i", src, "-t", f"{SEGMENT_SEC}",
                     "-map", "0:v:0", "-c", "copy", "-an", "-sn", "-dn", str(p)])
                pr, _ = tools.ffprobe(str(p), timeout=60)
                wins.append((p, float(((pr or {}).get("format") or {}).get("duration") or SEGMENT_SEC)))
            print(f"  read in {time.time() - t0:.0f}s", flush=True)
            hdr10 = v.get("hdr_base") == "HDR10"
            model = "vmaf_4k" if v["resolution"] == "4K" else "vmaf"
            for cq in CQS:
                frames, size, secs, enc_t, vmaf_t = [], 0, 0.0, 0.0, 0.0
                for i, (p, dur) in enumerate(wins):
                    enc = work / f"enc{i}.mkv"
                    t = time.time()
                    run([ff, "-hide_banner", "-nostdin", "-y", "-v", "error", "-i", str(p), "-map", "0:v:0",
                         *video_args(cq, hdr10), "-an", str(enc)])
                    enc_t += time.time() - t
                    t = time.time()
                    run([ff, "-hide_banner", "-nostdin", "-v", "error", "-i", str(enc), "-i", str(p), "-lavfi",
                         vmaf_filter(f"v{i}.json"), "-f", "null", "-"], cwd=work)
                    vmaf_t += time.time() - t
                    frames += read_vmaf_log(work / f"v{i}.json")[model]
                    size += enc.stat().st_size
                    secs += dur
                    enc.unlink()
                sc = score_frames(frames)
                row = {"key": key, "res": v["resolution"], "hdr": v["hdr_base"], "codec": v["codec"],
                       "src_mbps": round((v.get("bitrate") or 0) / 1e6, 1), "cq": cq,
                       "mbps": round(size * 8 / secs / 1e6, 2), "vmaf_mean": sc["mean"], "vmaf_p5": sc["p5"],
                       "vmaf_min": sc["min"], "model": model, "enc_fps": round(sc["frames"] / enc_t, 1),
                       "vmaf_fps": round(sc["frames"] / vmaf_t, 1), "frames": sc["frames"]}
                w.writerow(row)
                fcsv.flush()
                print(f"  cq {cq}: {row['mbps']} Mbps  VMAF {sc['mean']} (p5 {sc['p5']})", flush=True)
            shutil.rmtree(work, ignore_errors=True)
            print(f"  done in {time.time() - t0:.0f}s", flush=True)
    report(csv_path, out / "report.txt")
    return 0


def report(csv_path: Path, out: Path) -> None:
    """Per title: the highest CQ that meets each preset (mean >= target, p5 >= target - 3)."""
    rows = list(csv.DictReader(open(csv_path, newline="", encoding="utf-8")))
    lines = []
    for key in sorted({r["key"] for r in rows}):
        rs = sorted((r for r in rows if r["key"] == key), key=lambda r: int(r["cq"]))
        head = rs[0]
        parts = []
        for name, t in TARGETS.items():
            ok = [r for r in rs if float(r["vmaf_mean"]) >= t and float(r["vmaf_p5"]) >= t - P5_MARGIN]
            best = max(ok, key=lambda r: int(r["cq"])) if ok else None
            parts.append(f"{name} cq {best['cq']} @ {best['mbps']} Mbps" if best else f"{name}: none <= cq 18")
        lines.append(f"{key} [{head['res']} {head['hdr']} {head['codec']} {head['src_mbps']} Mbps]: " + "; ".join(parts))
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines), flush=True)


if __name__ == "__main__":
    sys.exit(main())
