"""Ballpark "is it worth re-encoding?" verdicts - no encoding, just math.

Honest about its limits: this guesses from resolution, codec and bitrate only, so it can be
off by a third either way (film grain and fast action need more bits than cartoons). Phase 2
replaces it with real sample encodes scored by VMAF on your hardware.
"""

from __future__ import annotations

from .summary import gb

# Bits per pixel per frame that NVENC HEVC 10-bit needs for "Excellent" quality (VMAF ~95).
TARGET_BPP = {
    ("SDR", "SD"): 0.12, ("SDR", "720p"): 0.11, ("SDR", "1080p"): 0.085, ("SDR", "4K"): 0.055,
    ("HDR", "SD"): 0.13, ("HDR", "720p"): 0.12, ("HDR", "1080p"): 0.10, ("HDR", "4K"): 0.07,
}
# How many HEVC bits buy the same quality as one bit of the source codec.
HEVC_EQUIV = {
    "hevc": 1.0, "h264": 0.62, "av1": 1.3, "vp9": 1.05, "vp8": 0.6, "mpeg2video": 0.35,
    "vc1": 0.45, "mpeg4": 0.5, "msmpeg4v3": 0.45, "wmv3": 0.45, "mpeg1video": 0.3,
}
DD_TRACK_BPS = 640_000  # the Dolby Digital 5.1 compatibility track we'd add
# Re-encoding an already-modern encode stacks generation loss, so it has to save a lot more to be worth it.
MODERN_CODECS = {"hevc", "av1", "vp9"}
WORTH_MODERN = (2 * 1024 ** 3, 0.40)  # at least 2 GB and 40% smaller
WORTH_OLDER = (1.0e9, 0.20)           # H.264/MPEG-2/...: at least 1 GB and 20% smaller
ACCURACY = 0.35


def _res_bucket(res: str) -> str:
    return res if res in ("720p", "1080p", "4K") else "SD"


def _audio_fix_needed(media: dict, checks: list[dict]) -> tuple[list[str], int | None]:
    """-> (names of the TVs where Plex converts the sound, the 0-based track to make default for a free fix)."""
    converts = [c["setup_name"] for c in checks if c.get("sound_status") == "audio_convert"]
    free = next((n.get("track_index", -1) for c in checks for n in c["notes"]
                 if n["term"] == "default-track" and n["level"] == "good"), None)
    return converts, free


def _who(names: list[str], total: int) -> str:
    """'the Den TV', 'the Den TV and Bedroom', or 'all your TVs' - for fix labels."""
    if len(names) > 1 and len(names) == total:
        return "both your TVs" if total == 2 else "all your TVs"
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


MEASURED_ACCURACY = 0.10  # a sample's projection is checked against a real shrink (plan step F)


def estimate(media: dict, checks: list[dict], flags: list[dict], sample: dict | None = None) -> dict:
    """sample: the file's newest still-valid VMAF sample (db.sample_latest), which replaces the guess."""
    if not media.get("ok"):
        return {"verdict": "broken", "label": "Broken - replace it", "reason": "There's no playable video in it, so there's nothing to fix or shrink.", "fixes": [], "est_size": None, "savings": None}
    v = media["video"]
    dur = media.get("duration") or 0
    size = media.get("size") or 0
    hdr = "HDR" if v["hdr_base"] in ("HDR10", "HLG", "PQ") or v.get("dolby_vision") else "SDR"
    bucket = _res_bucket(v["resolution"])
    fps = v.get("fps") or 24.0
    px_rate = (v.get("display_width") or v["width"] or 0) * (v["height"] or 0) * fps
    target_vbr = px_rate * TARGET_BPP[(hdr, bucket)]
    src_vbr = v.get("bitrate") or 0
    equiv = src_vbr * HEVC_EQUIV.get(v["codec"], 0.6)
    est_vbr = min(target_vbr, equiv) if equiv else target_vbr
    already_efficient = bool(equiv) and equiv <= target_vbr * 1.15

    audio_bits = sum((a.get("bitrate") or 0) for a in media.get("audio") or [])
    converts, free_fix = _audio_fix_needed(media, checks)
    add_dd = bool(converts) and free_fix is None
    sub_bits = sum(20_000 if s["kind"] == "image" else 1_000 for s in media.get("subtitles") or [])
    est_size = int((est_vbr + audio_bits + sub_bits + (DD_TRACK_BPS if add_dd else 0)) * dur / 8 * 1.005)
    savings = size - est_size if size else None

    fixes = []
    if free_fix is not None:
        fixes.append({"id": "default-track", "label": "Make the compatible audio track the default", "cost": "seconds, no re-encode",
                      "track_index": free_fix})
    elif add_dd:
        fixes.append({"id": "add-dd", "label": f"Add a Dolby Digital 5.1 track so {_who(converts, len(checks))} can play the sound directly", "cost": "a few minutes, video untouched"})
    dv = v.get("dolby_vision")
    dv5 = bool(dv) and dv["profile"] == 5
    # Only TVs that actually show DV5 wrong need the HDR10 conversion; if every TV shows it fine, leave it alone.
    dv5_wrong = [c["setup_name"] for c in checks if c.get("picture_status") == "wrong"] if dv5 else []
    if dv5_wrong:
        label = f"Convert Dolby Vision 5 to HDR10 so {_who(dv5_wrong, len(checks))} show{'s' if len(dv5_wrong) == 1 else ''} correct colors"
        if len(dv5_wrong) < len(checks):
            label += " (your Dolby Vision TVs would get plain HDR10 instead)"
        fixes.append({"id": "dv5-hdr10", "label": label, "cost": "a full re-encode (Phase 2)"})

    min_bytes, min_share = WORTH_MODERN if v["codec"] in MODERN_CODECS else WORTH_OLDER
    bar = max(min_bytes, min_share * size)
    # Worth a sample if even the optimistic end of the ballpark clears the bar (the near misses too).
    candidate = bool(size) and size - int(est_size * (1 - ACCURACY)) >= bar
    measured = None
    if sample:
        measured = {k: sample.get(k) for k in ("preset", "target", "cq", "passed", "vmaf_mean", "vmaf_p5", "vmaf_min",
                                                "model", "approximate", "projected_size", "created")}
        if sample.get("passed") and sample.get("projected_size"):
            est_size = int(sample["projected_size"])
            savings = size - est_size if size else None
            already_efficient = False
    worth = bool(savings) and not already_efficient and savings >= bar
    if measured and not measured["passed"]:
        worth = False
    premium = []
    if dv and (dv["profile"] == 8 or (dv5 and not dv5_wrong)):  # DV5 that every TV shows fine is worth keeping too
        premium.append("Dolby Vision")
    if v.get("hdr10plus"):
        premium.append("HDR10+")

    if worth and premium and fixes:
        verdict, label = "fix", f"Fix it, but don't shrink it yet - shrinking would drop its {' and '.join(premium)}"
    elif worth and premium:
        verdict, label = "leave_premium", f"Leave for now - shrinking would drop its {' and '.join(premium)} (until ReelDeal can carry that over)"
    elif worth:
        verdict, label = ("shrink_fix" if fixes else "shrink"), "Worth shrinking"
    elif fixes:
        verdict, label = "fix", "Leave the size alone, but fix it"
    elif any(f["id"] == "starved" for f in flags):
        verdict, label = "leave", "Leave it - already squeezed hard"
    elif measured and not measured["passed"]:
        verdict, label = "leave", "Leave it - measured: it can't get smaller at that quality"
    elif already_efficient:
        verdict, label = "leave", "Leave it - already efficient"
    else:
        verdict, label = "leave", "Leave it - not much to gain"

    modern = v["codec"] in MODERN_CODECS
    share = f"{gb(savings)} ({savings / size:.0%})" if savings and size else None
    q = f"{measured['preset'].title()} quality, VMAF {measured['vmaf_mean']:.1f}" if measured else ""
    q += " (approximate for HDR)" if measured and measured.get("approximate") else ""
    if measured and not measured["passed"]:
        reason = (f"Measured: a sample couldn't reach {measured['preset'].title()} quality (VMAF {measured['target']:.0f}) "
                  f"at a worthwhile size, so leave it.")
    elif verdict in ("shrink", "shrink_fix") and measured:
        reason = f"Measured: shrinking would free about {share} at {q}."
    elif verdict in ("shrink", "shrink_fix"):
        reason = f"Shrinking would free about {share} at Excellent quality."
    elif premium and worth:
        reason = f"Shrinking would free about {share}, but the {' and '.join(premium)} would be lost."
    elif any(f["id"] == "starved" for f in flags):
        reason = "It's already squeezed hard - shrinking it more would only cost quality."
    elif already_efficient or not savings or savings <= 0:
        reason = "It's already about as small as it gets at this quality."
    else:
        reason = (f"Shrinking would only free about {share} - not worth compressing "
                  f"{'an already-efficient ' + v['name'].split(' ')[0] + ' file' if modern else 'it'} again.")

    return {
        "verdict": verdict,
        "label": label,
        "reason": reason,
        "fixes": fixes,
        "est_size": est_size,
        "est_size_low": int(est_size * (1 - (MEASURED_ACCURACY if measured and measured["passed"] else ACCURACY))),
        "est_size_high": int(est_size * (1 + (MEASURED_ACCURACY if measured and measured["passed"] else ACCURACY))),
        "basis": "measured" if measured else "ballpark",
        "measured": measured,
        "sample_candidate": candidate and not measured and verdict not in ("leave_premium",),
        "savings": savings,
        "est_video_mbps": round(est_vbr / 1e6, 1),
        "src_video_mbps": round(src_vbr / 1e6, 1) if src_vbr else None,
        "target_video_mbps": round(target_vbr / 1e6, 1),
        "already_efficient": already_efficient,
        "accuracy": MEASURED_ACCURACY if (measured and measured["passed"]) else ACCURACY,
        "assumes": "HEVC 10-bit on a GPU hardware encoder (NVIDIA NVENC-class) at Excellent quality, all audio and subtitles kept",
    }


# ---------------------------------------------------------------- 0.3.0: live estimate for any encode option
SHARE_BPS = 37e6        # bytes/s to/from the NAS (same as safety.SHARE_MBPS; measured over Wi-Fi)
VERIFY_SECONDS = 120
FOOTAGE_BPP_FACTOR = 2.0  # drone footage (fine detail everywhere, lots of motion) needs about twice movie bits
BASIS_ACCURACY = {"measured": MEASURED_ACCURACY, "scaled": 0.20, "calibrated": 0.25, "ballpark": ACCURACY}


def _excellent_hevc_bps(media: dict, footage: bool) -> float:
    """What hevc_nvenc needs for Excellent: the same math as estimate(), capped by what the source holds."""
    v = media["video"]
    hdr = "HDR" if v.get("hdr_base") in ("HDR10", "HLG", "PQ") or v.get("dolby_vision") else "SDR"
    px_rate = (v.get("display_width") or v.get("width") or 0) * (v.get("height") or 0) * (v.get("fps") or 24.0)
    target = px_rate * TARGET_BPP[(hdr, _res_bucket(v.get("resolution")))] * (FOOTAGE_BPP_FACTOR if footage else 1.0)
    equiv = (v.get("bitrate") or 0) * HEVC_EQUIV.get(v.get("codec"), 0.6)
    return min(target, equiv) if equiv else target


def estimate_for(file: dict, opts, factors=None, samples: list[dict] | None = None, setups: list[dict] | None = None,
                 lane: str | None = None) -> dict:
    """Size, time and quality for one file under one set of encode options. Never encodes anything.

    basis: measured   = a passing sample with this exact encoder/preset/cap/speed
           scaled     = a passing sample with another encoder, scaled by the encoder size factors
           calibrated = ballpark math with factors from the calibration sweep
           ballpark   = ballpark math with guessed factors
    """
    from .. import encoders, streams
    factors = factors or encoders.Factors()
    media = file.get("media") or {}
    size = int(file.get("size") or media.get("size") or 0)
    enc = opts.encoder(lane)
    out = {"file_id": file.get("id"), "encoder": enc.id, "preset": opts.preset,
           "target_vmaf": encoders.PRESETS[opts.preset]["target"], "problem": None, "warnings": []}
    if not media.get("ok") or not media.get("video"):
        return {**out, "est_bytes": None, "est_bytes_low": None, "est_bytes_high": None, "savings": None,
                "est_seconds": None, "basis": None, "problem": "There's no playable video in it."}
    v = media["video"]
    dur = float(media.get("duration") or 0)
    footage = opts.profile == "footage"  # callers resolve footage sources with encoders.options_for
    cap = encoders.needs_cap(v, opts)
    speed_size = encoders.SPEED_SIZE[opts.speed]

    # ---- video bits
    basis, video_bps = None, None
    for s in samples or []:
        o = (s.get("detail") or {}).get("options") or {}
        if not s.get("passed") or s.get("preset") != opts.preset or bool(o.get("cap_1080p", False)) != cap:
            continue
        bps = (s.get("detail") or {}).get("video_bps")
        if bps is None:  # a 0.2.0 sample: recover the video bits from its winning try
            tries = [t for t in (s.get("detail") or {}).get("tries") or [] if t.get("cq") == s.get("cq")]
            bps = tries[0].get("video_bps") if tries else None
        if not bps:
            continue
        if s.get("encoder") == enc.id and o.get("speed", "balanced") == opts.speed:
            basis, video_bps = "measured", float(bps)
            break
        if basis is None and s.get("encoder") in encoders.ENCODERS:
            ratio = factors.size(enc.id) / factors.size(s["encoder"])
            ratio *= speed_size / encoders.SPEED_SIZE[o.get("speed", "balanced")]
            basis, video_bps = "scaled", float(bps) * ratio
    if video_bps is None:
        basis = "calibrated" if factors.calibrated(enc.id) else "ballpark"
        video_bps = (_excellent_hevc_bps(media, footage) * factors.preset_scale(opts.preset) * factors.size(enc.id)
                     * speed_size * (encoders.CAP_SCALE if cap else 1.0))

    # ---- sound + subtitles
    fixes = ((file.get("analysis") or {}).get("estimate") or {}).get("fixes") or []
    add_dd = any(f.get("id") == "add-dd" for f in fixes)
    sp = streams.plan(media, file.get("path") or "x.mkv", opts.audio, opts.subs, add_dd=add_dd, footage=footage)
    est = int((video_bps + sp.kept_bps) * dur / 8 * 1.005)
    acc = BASIS_ACCURACY[basis]

    # ---- time: encode at the calibrated speed, but never faster than the NAS can feed it; then copy back + verify
    rt = factors.speed(enc.id, encoders.bucket(v)) * encoders.SPEED_TIME[opts.speed]
    if cap and encoders.bucket(v) == "4K":
        rt *= 1.6 if enc.lane == "gpu" else 2.5  # 1080p output: the encoder does a quarter of the pixels
    seconds = int(max(dur / max(rt, 0.01), size / SHARE_BPS) + est / SHARE_BPS + VERIFY_SECONDS)

    # ---- things that stop or spoil it
    dv = v.get("dolby_vision") or {}
    problem = None
    if v.get("interlaced"):
        problem = "Interlaced: needs a deinterlacing decision first."
    elif dv.get("profile") == 5:
        problem = "Dolby Vision profile 5 needs a color conversion that isn't built yet."
    elif v.get("hdr_base") == "PQ" or (v.get("hdr_base") == "HLG" and not footage):
        problem = f"Its HDR ({v.get('hdr_base')}) has no HDR10 metadata to carry over."
    warnings = []
    if dv.get("profile") == 8 or v.get("hdr10plus"):
        warnings.append("Shrinking drops its Dolby Vision / HDR10+ (needs an override).")
    for p in encoders.codec_problems(enc.codec, setups or []):
        if p["level"] == "bad" and problem is None:
            problem = p["text"]
        elif p["level"] != "bad":
            warnings.append(p["text"])
    if cap:
        warnings.append("Capped to 1080p: VMAF is measured against a 1080p copy, so it doesn't count the lost 4K detail.")
    warnings += [f"Drops {d}." for d in sp.dropped]
    if basis in ("measured", "scaled") and media["video"].get("hdr_base") in ("HDR10", "PQ", "HLG"):
        warnings.append("HDR: VMAF is approximate.")
    return {**out, "est_bytes": est, "est_bytes_low": int(est * (1 - acc)), "est_bytes_high": int(est * (1 + acc)),
            "savings": size - est if size else None, "size": size, "est_video_mbps": round(video_bps / 1e6, 2),
            "est_seconds": seconds, "basis": basis, "accuracy": acc, "problem": problem, "warnings": warnings,
            "lane": enc.lane}


def schedule(items: list[dict], gpu_lanes: int = 1, cpu_lanes: int = 1, cpu_items: list[dict] | None = None) -> tuple[int, list[str]]:
    """How long a batch takes on the lanes, and which lane each file lands on (same order as items).
    items alone: every file on its own encoder's lane. With cpu_items (hybrid: the same files' CPU estimates)
    each next-longest file goes to whichever lane would finish it first."""
    if not items:
        return 0, []
    lanes = {"gpu": [0.0] * max(1, int(gpu_lanes or 1)), "cpu": [0.0] * max(1, int(cpu_lanes or 1))}
    order = sorted(range(len(items)), key=lambda i: -(items[i].get("est_seconds") or 0))
    chosen = [""] * len(items)
    for i in order:
        opts = [("gpu" if cpu_items is not None else items[i].get("lane") or "gpu", items[i])]
        if cpu_items is not None:
            opts.append(("cpu", cpu_items[i]))
        best = None
        for lane, it in opts:
            slots = lanes[lane]
            k = slots.index(min(slots))
            end = slots[k] + (it.get("est_seconds") or 0)
            if best is None or end < best[0]:
                best = (end, lane, k)
        lanes[best[1]][best[2]] = best[0]
        chosen[i] = best[1]
    return int(max(max(v) for v in lanes.values())), chosen
