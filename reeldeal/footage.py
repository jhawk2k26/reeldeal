"""Drone and camera footage: sources that are NOT a Plex library (e.g. O:\\Drone\\Videos).

A source with role "footage" is scanned like any other, but its files are judged differently:
  * no TV playback checks, no Plex naming rules: nobody streams these through Plex
  * the only question is "can it get smaller without looking worse?" - drone footage is high-motion,
    fine-detail (trees, water, gravel), so it needs about twice the bits per pixel a movie does
  * a clip whose recording was cut off (battery pulled, crash: "moov atom not found") is flagged as
    "cut off", not "broken - replace it": there is no replacing it, but untrunc can often recover it
  * a shrink keeps what makes footage footage: capture date (creation_time tag AND the file's own
    modified/created dates), GPS (the `location` tag), data tracks, source bit depth and color tags.
    The encoder side of that is thread B's `profile: "footage"` job param; restoring the file dates
    after the swap is done here (`restore_times`), because the swap writes a brand-new file.

DJI sidecars: .LRF (low-res proxy) and .SRT (telemetry subtitles) aren't videos ReelDeal scans
(not in naming.VIDEO_EXTS), so they are left exactly where they are. A shrink keeps the clip's
name, so the .SRT still pairs with it.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from .analysis.estimate import HEVC_EQUIV, TARGET_BPP, _res_bucket
from .analysis.summary import gb

ROLE_PLEX = "plex"
ROLE_FOOTAGE = "footage"
ROLES = (ROLE_PLEX, ROLE_FOOTAGE)

# Footage needs more bits than film for the same VMAF (motion, foliage, water, no film grain to hide behind).
FOOTAGE_BPP_FACTOR = 2.0
ACCURACY = 0.40  # wider than movies: almost no calibration data for drone footage yet
WORTH_BYTES = 100 * 1024 ** 2  # at least 100 MB ...
WORTH_SHARE = 0.25             # ... and 25% smaller
TRUNCATED_MARKERS = ("moov atom not found", "could not find corresponding trex", "invalid data found when processing input")

_DJI_OLD = re.compile(r"^DJI_\d{4}\.(mp4|mov)$", re.I)                       # Mavic Pro, Mavic 2, Mini 2
_DJI_NEW = re.compile(r"^DJI_(\d{14})_\d{4}_[A-Z]\.(mp4|mov)$", re.I)        # Mini 3/4/5, Air 3, Avata...
_DJI_APP = re.compile(r"^(dji_export_|quickmovie_|org_|djifly_)", re.I)     # DJI Go/Fly edits and exports


def role_of(src: dict | None) -> str:
    return (src or {}).get("role") or ROLE_PLEX


def is_footage(src: dict | None) -> bool:
    return role_of(src) == ROLE_FOOTAGE


def source_for(path: str, sources: list[dict], key: str = "path") -> dict | None:
    """The configured source holding `path` (longest match). key="display" for display paths."""
    from .sources import path_under

    best = None
    for s in sources:
        root = s.get(key) or ""
        if root and path_under(path, root) and (best is None or len(root) > len(best.get(key) or "")):
            best = s
    return best


def origin(filename: str, raw: dict | None) -> dict:
    """Where the clip came from, as far as the name and tags honestly say. No model guessing."""
    tags = ((raw or {}).get("format") or {}).get("tags") or {}
    low = {k.lower(): v for k, v in tags.items()}
    enc = str(low.get("encoder") or "")
    handler = " ".join(str(((s.get("tags") or {}).get("handler_name") or "")) for s in (raw or {}).get("streams") or [])
    if _DJI_APP.match(filename):
        kind, label = "app-export", "Edited/exported in the DJI app"
    elif enc.lower().startswith("lavf"):
        kind, label = "reencoded", "Re-encoded before (FFmpeg)"
    elif _DJI_NEW.match(filename) or _DJI_OLD.match(filename) or "DJI." in handler:
        kind, label = "camera", "Straight off the drone"
    else:
        kind, label = "other", "Camera footage"
    return {"kind": kind, "label": label, "creation_time": low.get("creation_time"),
            "has_gps": bool(low.get("location") or low.get("location-eng") or low.get("com.apple.quicktime.location.iso6709")),
            "encoder": enc or None}


def parse_name(display_path: str) -> dict:
    """Same keys naming.parse returns, so rows and the UI need no special cases."""
    p = Path(display_path.replace("\\", "/"))
    m = _DJI_NEW.match(p.name)
    year = int(m.group(1)[:4]) if m else None
    if year is None:
        y = re.search(r"(?:^|[\\/])((?:19|20)\d{2})(?:[\\/-]|$)", display_path)
        year = int(y.group(1)) if y else None
    return {"kind": "footage", "title": p.stem, "file": p.name, "year": year, "show": p.parent.name or None, "season": None,
            "episode": None, "episode_title": None, "claims": {}}


def truncated(err: str | None, raw: dict | None) -> bool:
    text = " ".join([err or "", str(((raw or {}).get("error") or {}).get("string") or "")]).lower()
    return any(m in text for m in TRUNCATED_MARKERS)


def estimate(media: dict, sample: dict | None = None) -> dict:
    """Ballpark (or measured) size after an HEVC shrink at Excellent quality. Same keys as analysis.estimate."""
    v = media["video"]
    dur = media.get("duration") or 0
    size = media.get("size") or 0
    hdr = "HDR" if v.get("hdr_base") in ("HDR10", "HLG", "PQ") else "SDR"
    fps = v.get("fps") or 30.0
    px_rate = (v.get("display_width") or v.get("width") or 0) * (v.get("height") or 0) * fps
    target_vbr = px_rate * TARGET_BPP[(hdr, _res_bucket(v.get("resolution")))] * FOOTAGE_BPP_FACTOR
    src_vbr = v.get("bitrate") or 0
    # The stream header sometimes under-reports on DJI files (15 Mbps stream in a 60 Mbps file): trust the bigger one.
    overall = media.get("bitrate") or 0
    audio_bits = sum((a.get("bitrate") or 0) for a in media.get("audio") or [])
    if overall and src_vbr and overall - audio_bits > src_vbr * 1.5:
        src_vbr = overall - audio_bits
    equiv = src_vbr * HEVC_EQUIV.get(v.get("codec"), 0.6)
    est_vbr = min(target_vbr, equiv) if equiv else target_vbr
    already_efficient = bool(equiv) and equiv <= target_vbr * 1.15
    est_size = int((est_vbr + audio_bits) * dur / 8 * 1.01)
    measured = None
    if sample:
        measured = {k: sample.get(k) for k in ("preset", "target", "cq", "passed", "vmaf_mean", "vmaf_p5", "vmaf_min",
                                                "model", "approximate", "projected_size", "created")}
        if sample.get("passed") and sample.get("projected_size"):
            est_size, already_efficient = int(sample["projected_size"]), False
    savings = size - est_size if size else None
    bar = max(WORTH_BYTES, WORTH_SHARE * size)
    worth = bool(savings) and not already_efficient and savings >= bar and not (measured and not measured["passed"])
    share = f"{gb(savings)} ({savings / size:.0%})" if savings and size and savings > 0 else None
    if measured and not measured["passed"]:
        verdict, label = "leave", "Leave it - measured: it can't get smaller at that quality"
        reason = f"Measured: a sample couldn't reach {str(measured['preset']).title()} quality at a worthwhile size."
    elif worth:
        verdict, label = "shrink", "Worth shrinking"
        reason = (f"Measured: shrinking would free about {share}." if measured
                  else f"Shrinking would free about {share} (rough guess for drone footage - run a test sample first).")
    elif already_efficient:
        verdict, label, reason = "leave", "Leave it - already efficient", "It's already about as small as it gets at this quality."
    else:
        verdict, label = "leave", "Leave it - not much to gain"
        reason = f"Shrinking would only free about {share or '0 MB'} - not worth it."
    acc = 0.10 if measured and measured.get("passed") else ACCURACY
    candidate = bool(size) and size - int(est_size * (1 - acc)) >= bar and not measured
    return {
        "verdict": verdict, "label": label, "reason": reason, "fixes": [], "est_size": est_size,
        "est_size_low": int(est_size * (1 - acc)), "est_size_high": int(est_size * (1 + acc)),
        "basis": "measured" if measured else "ballpark", "measured": measured, "sample_candidate": candidate,
        "savings": savings, "est_video_mbps": round(est_vbr / 1e6, 1), "src_video_mbps": round(src_vbr / 1e6, 1) if src_vbr else None,
        "target_video_mbps": round(target_vbr / 1e6, 1), "already_efficient": already_efficient, "accuracy": acc,
        "assumes": "HEVC at Excellent quality (VMAF 95), source bit depth and color kept, capture date and GPS kept",
    }


def analyze(media: dict, name: dict, raw: dict | None = None, err: str | None = None, sample: dict | None = None) -> dict:
    """Same shape as analysis.analyze, so make_row, the dashboard and the drawer work unchanged."""
    org = origin(name.get("file") or name.get("title") or "", raw)
    if not media.get("ok"):
        cut = truncated(err, raw)
        est = {"verdict": "broken", "label": "Cut off mid-recording" if cut else "Broken - can't be read",
               "reason": ("The recording never got its index written (battery pulled or crash). No player can open it as is, "
                          "but untrunc plus a good clip from the same drone can usually rebuild it.") if cut
               else "There's no playable video in it.",
               "fixes": [], "est_size": None, "savings": None, "basis": "ballpark"}
        flags = [{"id": "truncated" if cut else "broken", "level": "bad", "term": "truncated" if cut else None,
                  "title": est["label"], "text": est["reason"]}]
        return {"summary": {"headline": "Cut-off drone clip" if cut else "Broken clip", "lines": [est["reason"]]},
                "playback": [], "flags": flags, "estimate": est, "attention": ["truncated"] if cut else ["broken"],
                "footage": org}
    v = media["video"]
    est = estimate(media, sample)
    mins, secs = divmod(int(media.get("duration") or 0), 60)
    lines = [f"{gb(media.get('size'))}, {mins}:{secs:02d}, {v.get('name')} {v.get('bit_depth') or 8}-bit at {round((media.get('bitrate') or 0) / 1e6)} Mbps.",
             org["label"] + (", has GPS" if org["has_gps"] else "") + (f", shot {org['creation_time'][:10]}" if org.get("creation_time") else "") + "."]
    flags = []
    if (v.get("bit_depth") or 8) >= 10 or v.get("hdr_base") in ("HLG", "HDR10"):
        flags.append({"id": "footage-10bit", "level": "info", "term": "bit-depth", "title": "10-bit footage",
                      "text": "10-bit / log or HLG footage: a shrink keeps 10-bit and the color tags, so grading still works."})
    tags = ["shrinkable"] if est["verdict"] == "shrink" else []
    if est.get("sample_candidate"):
        tags.append("sample-candidate")
    return {"summary": {"headline": f"{v.get('resolution')} drone clip", "lines": lines}, "playback": [], "flags": flags,
            "estimate": est, "attention": tags, "footage": org}


# ---------------------------------------------------------------- after a shrink
def _set_creation_time_win(path: str, ts: float) -> bool:
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    h = k32.CreateFileW(ctypes.c_wchar_p(path), 0x100, 0x7, None, 3, 0x80, None)  # FILE_WRITE_ATTRIBUTES, OPEN_EXISTING
    if h in (None, wintypes.HANDLE(-1).value):
        return False
    try:
        ft = int(ts * 10_000_000) + 116444736000000000
        c = wintypes.FILETIME(ft & 0xFFFFFFFF, ft >> 32)
        return bool(k32.SetFileTime(h, ctypes.byref(c), None, None))
    finally:
        k32.CloseHandle(h)


def restore_times(new_file: str, original: str) -> dict:
    """Give the shrunk file the original's modified (and on Windows, created) time, so date-sorted
    folders and photo apps still put the clip on the day it was shot. Best effort: returns what it did."""
    from .tools import long_path

    st = os.stat(long_path(original))
    os.utime(long_path(new_file), (st.st_atime, st.st_mtime))
    created = getattr(st, "st_birthtime", None) or (st.st_ctime if sys.platform == "win32" else None)
    ok_created = _set_creation_time_win(long_path(new_file), created) if created else False
    return {"mtime": st.st_mtime, "created": created if ok_created else None}
