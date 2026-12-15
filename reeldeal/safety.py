"""Checks that run before any job touches a video (Phase 2.2).

Each check refuses with a plain-English JobError instead of letting ffmpeg fail an hour in:
  - broken / still-downloading / unreadable videos are refused outright
  - the video must be exactly as it was at the last scan (size and modified time), or "rescan first"
  - the work folder needs 1.2x the expected output free (it's written there first)
  - the video's own drive needs 1.1x what we'll copy onto it (the safe swap puts the new file next to the
    original before the original moves to quarantine, so both exist for a moment)
They run when a job is queued and again when it starts, because a queue can sit for hours.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from .analysis.estimate import DD_TRACK_BPS
from .analysis.summary import gb
from . import tools
from .jobs import JobError

WORK_MARGIN = 1.2
SHARE_MARGIN = 1.1
MTIME_SLACK = 2.0  # same tolerance as the scanner (FAT/SMB round mtimes)
SAMPLE_SECONDS = 3 * 20
TEST_CLIP_SECONDS = 60

REFUSE_STATUS = {
    "broken": "That video is broken (there's no playable picture in it), so there's nothing to fix. Replace it instead.",
    "incomplete": "That video is still downloading. Let it finish, then rescan.",
    "unreadable": "ReelDeal couldn't read that video at the last scan. Rescan it first.",
}


def _bytes_for(seconds: float, bitrate: float | None) -> int:
    return int((bitrate or 0) * seconds / 8)


def expected_sizes(action: str, file: dict, params: dict | None = None) -> tuple[int, int]:
    """(bytes written to the work folder, bytes that will land on the video's own drive)."""
    size = int(file.get("size") or 0)
    media = file.get("media") or {}
    dur = float(media.get("duration") or 0)
    bitrate = media.get("bitrate") or (size * 8 / dur if dur else 0)
    if action == "free-fix":  # same streams, new flags
        return size, size
    if action == "add-dd":
        out = size + _bytes_for(dur, DD_TRACK_BPS)
        return out, out
    if action == "test-clip":  # a 60 s copy straight onto the share
        out = _bytes_for(min(dur or TEST_CLIP_SECONDS, TEST_CLIP_SECONDS), bitrate)
        return out, out
    if action == "sample":  # 3 short encodes, scored, then thrown away; nothing goes to the share
        return _bytes_for(min(dur or SAMPLE_SECONDS, SAMPLE_SECONDS), bitrate) * 2, 0
    if action == "shrink":
        est = _shrink_estimate(file, params)
        out = est.get("est_bytes_high") if est else None  # the pessimistic end, for these exact encode options
        if not out:
            old = ((file.get("analysis") or {}).get("estimate") or {})
            out = old.get("est_size_high") or old.get("est_size") or size
        out = int(out)
        # Work folder: the chunked encode keeps every chunk AND the joined file until the job ends, so it needs
        # about twice the output (and the output can come out bigger than the original, so no cap here).
        # The share only ever gets a file that passed verify, which refuses anything not smaller.
        return 2 * out, (min(out, size) if size else out)
    return size, size


# Rough time model for the "this takes about..." line before a job starts. Measured on the first real
# jobs over Wi-Fi: a stream copy read Cars 2 at ~37 MB/s; the Pulp Fiction 4K sample took 4.7 min.
# NVENC shrink speed is a guess until the first real shrink (plan step F) - the UI says "roughly".
SHARE_MBPS = 37e6          # bytes/s to read from or write to the share
VERIFY_SECONDS = 120       # decode test + probe after the copy
SAMPLE_SECONDS_4K, SAMPLE_SECONDS_HD = 300, 150
SHRINK_SPEED_4K, SHRINK_SPEED_HD = 2.5, 6.0  # x realtime


def _shrink_estimate(file: dict, params: dict | None, factors=None) -> dict | None:
    """estimate_for() under the job's own encode options (encoder, preset, speed, cap...), or None if it can't."""
    try:
        from .analysis.estimate import estimate_for
        from .encoders import options_for
        return estimate_for(file, options_for(file, params), factors)
    except JobError:
        raise
    except Exception:
        return None


def estimate_seconds(action: str, file: dict, params: dict | None = None, factors=None) -> int:
    """About how long a job takes, start to finish (not counting time waiting in the queue)."""
    size = int(file.get("size") or 0)
    media = file.get("media") or {}
    dur = float(media.get("duration") or 0)
    is_4k = ((media.get("video") or {}).get("width") or 0) > 2000
    if action in ("free-fix", "add-dd"):
        return int(2 * size / SHARE_MBPS + VERIFY_SECONDS)  # read it all, then copy the result back
    if action == "test-clip":
        return int(30 + expected_sizes(action, file, params)[1] * 2 / SHARE_MBPS)
    if action == "sample":
        return SAMPLE_SECONDS_4K if is_4k else SAMPLE_SECONDS_HD
    if action == "shrink":
        est = _shrink_estimate(file, params, factors)
        if est and est.get("est_seconds"):
            return int(est["est_seconds"])  # per-encoder speed (calibrated where measured), cap, copy and verify
        out = expected_sizes(action, file, params)[1]
        speed = SHRINK_SPEED_4K if is_4k else SHRINK_SPEED_HD
        return int(max(dur / speed, size / SHARE_MBPS) + out / SHARE_MBPS + VERIFY_SECONDS)
    return 0


def check_worth_shrinking(file: dict, params: dict | None = None, samples: list[dict] | None = None,
                          factors=None) -> None:
    """Refuse a shrink that ReelDeal's own estimate says comes out no smaller (unless params say override).
    Uses passing samples when there are any, so a sample that found real savings wins over the ballpark."""
    p = params or {}
    if p.get("override") or p.get("cq") is not None:  # your call (a hand-picked CQ isn't what the estimate models)
        return
    size = int(file.get("size") or 0)
    try:
        from .analysis.estimate import estimate_for
        from .encoders import options_for
        opts = options_for(file, params)
        if any(s.get("passed") and s.get("preset") == opts.preset and 0 < (s.get("projected_size") or 0) < size
               for s in samples or []):
            return  # a real sample at this quality found savings: it beats any ballpark
        est = estimate_for(file, opts, factors, samples)
    except JobError:
        raise
    except Exception:
        return  # no estimate: let it run; the encode bails out early if it grows (chunked.py)
    out = (est or {}).get("est_bytes")
    if size and out and out >= size:
        raise JobError(f"Shrinking won't save anything: the estimate is about {gb(out)} for a {gb(size)} file "
                       "(it's already efficient). Run a sample to check, or override for this file.", 409)


def check_status(file: dict) -> None:
    msg = REFUSE_STATUS.get(file.get("status") or "")
    if msg:
        raise JobError(msg, 409)


def check_unchanged(file: dict) -> None:
    path = file.get("path") or ""
    try:
        st = os.stat(tools.long_path(path))
    except OSError:
        raise JobError("ReelDeal can't find that video where the last scan saw it (moved, renamed, or the "
                       "drive is offline?). Rescan first.", 409) from None
    if st.st_size != file.get("size") or abs(st.st_mtime - float(file.get("mtime") or 0)) > MTIME_SLACK:
        raise JobError("That video has changed since the last scan. Rescan first, so ReelDeal works from "
                       "what's really in it.", 409)


def _free(path: Path) -> int:
    probe = path
    while not probe.exists() and probe.parent != probe:  # work_dir may not exist yet
        probe = probe.parent
    return shutil.disk_usage(probe).free


def check_space(action: str, file: dict, work_root: Path, params: dict | None = None, free=_free) -> dict:
    work_need, share_need = expected_sizes(action, file, params)
    out = {"work_need": int(work_need * WORK_MARGIN), "share_need": int(share_need * SHARE_MARGIN)}
    if work_need:
        have = free(Path(work_root))
        out["work_free"] = have
        if have < out["work_need"]:
            raise JobError(f"Not enough room in the work folder ({work_root}): this needs about "
                           f"{gb(out['work_need'])} free and there's {gb(have)}. Free some space, or point "
                           "the work folder at a bigger drive in Settings.", 507)
    if share_need:
        folder = Path(file["path"]).parent
        have = free(folder)
        out["share_free"] = have
        if have < out["share_need"]:
            raise JobError(f"Not enough room on the drive that holds this video: the new copy needs about "
                           f"{gb(out['share_need'])} free next to the original and there's {gb(have)}.", 507)
    return out


def preflight(action: str, file: dict | None, work_root: Path, params: dict | None = None, free=_free) -> dict:
    """All the checks, cheapest first. Returns the space numbers for the job record."""
    if file is None:
        return {}
    check_status(file)
    check_unchanged(file)
    return check_space(action, file, work_root, params, free=free)
