"""What each job action actually does: turns a job into an ffmpeg command plus its finish step.

Every action that replaces a video ends in swap.safe_swap, which verifies the output before the
original is moved to quarantine. Builders raise JobError (plain English) when the job can't work.
"""

from __future__ import annotations

from pathlib import Path

from . import tools
from .jobs import Ctx, JobError, Plan
from .streams import MP4_LIKE, dd_layout, disposition_args, main_track
from .swap import Expect, safe_swap


def _ffmpeg() -> str:
    exe = tools.find_tool("ffmpeg")
    if not exe:
        raise JobError("ffmpeg not found. Run tools\\setup\\get-ffmpeg.ps1 first.")
    return exe


def _media(ctx: Ctx) -> dict:
    media = (ctx.file or {}).get("media")
    if not media:
        raise JobError("ReelDeal has no scan details for that video. Rescan it first.")
    return media


def out_path(ctx: Ctx) -> Path:
    """Same extension as the original: the container never changes, so the swap can keep its name."""
    return ctx.work / f"out{Path(ctx.file['path']).suffix.lower()}"


def stream_maps(path: str) -> list[str]:
    if Path(path).suffix.lower() in MP4_LIKE:
        # MP4 can't always take attachments/data streams back in; keep picture, sound, subtitles
        return ["-map", "0:v", "-map", "0:a?", "-map", "0:s?"]
    return ["-map", "0"]


def free_fix_track(ctx: Ctx, media: dict) -> int:
    params = ctx.job.get("params") or {}
    if params.get("track_index") is not None:
        idx = params["track_index"]
    else:
        est = ((ctx.file or {}).get("analysis") or {}).get("estimate") or {}
        fix = next((f for f in est.get("fixes") or [] if f.get("id") == "default-track"), None)
        if fix is None or fix.get("track_index") is None:
            raise JobError("There's no free fix for that video (no compatible track to switch to).")
        idx = fix["track_index"]
    audio = media.get("audio") or []
    if not isinstance(idx, int) or not 0 <= idx < len(audio):
        raise JobError(f"Audio track {idx} doesn't exist in that video (it has {len(audio)}).")
    return idx


def check_free_fix(ctx: Ctx) -> int:
    """Every reason a free fix can't work, without running anything (also checked when the job is submitted)."""
    media = _media(ctx)
    idx = free_fix_track(ctx, media)
    if [i for i, a in enumerate(media.get("audio") or []) if a.get("default")] == [idx]:
        raise JobError(f"Track {idx + 1} is already the only default. Nothing to fix.")
    return idx


def build_free_fix(ctx: Ctx) -> Plan:
    """2.4: make an existing compatible track the default. Copies everything; only flags change."""
    media = _media(ctx)
    idx = check_free_fix(ctx)
    audio = media["audio"]
    src, out = ctx.file["path"], out_path(ctx)
    cmd = [_ffmpeg(), "-hide_banner", "-nostdin", "-y", "-i", tools.long_path(src), *stream_maps(src),
           "-map_metadata", "0", "-map_chapters", "0", "-c", "copy",
           *disposition_args(audio, idx), str(out)]
    return Plan(cmd=cmd, duration=media.get("duration"), expected_bytes=ctx.file.get("size"),
                finish=lambda c: safe_swap(c, out, Expect(default_audio=idx)))


def add_dd_source(audio: list[dict]) -> int:
    """The track to convert: the current default (what Plex plays), or the first non-commentary track
    if the default is a commentary."""
    if not audio:
        raise JobError("That video has no sound, so there's nothing to convert.")
    return main_track(audio)


def check_add_dd(ctx: Ctx) -> int:
    """Every reason a new DD track can't help, without running anything (also checked when the job is submitted)."""
    audio = _media(ctx).get("audio") or []
    k = add_dd_source(audio)
    src_track = audio[k]
    if src_track.get("codec") == "aac" and (src_track.get("channels") or 0) <= 2:
        raise JobError("Stereo AAC already plays directly everywhere, so it doesn't need a Dolby Digital track.")
    src_lang = src_track.get("language")
    if any(a.get("codec") == "ac3" and not a.get("commentary")
           and (src_lang is None or a.get("language") in (src_lang, None)) for a in audio):
        raise JobError("It already has a compatible Dolby Digital track. Use the free fix to make that one the default.")
    return k


def build_add_dd(ctx: Ctx) -> Plan:
    """2.5: add a Dolby Digital track (made from the current default) as the new first + default track."""
    media = _media(ctx)
    audio = media.get("audio") or []
    k = check_add_dd(ctx)
    src_track = audio[k]
    src_lang = src_track.get("language")
    ch, rate, note = dd_layout(src_track)
    label = "Dolby Digital 5.1" if ch == 6 else "Dolby Digital 2.0"
    src, out = ctx.file["path"], out_path(ctx)
    mp4 = Path(src).suffix.lower() in MP4_LIKE
    maps = ["-map", "0:v", "-map", f"0:a:{k}", "-map", "0:a", "-map", "0:s?"]
    if not mp4:  # attachments (fonts) and data streams can break an MP4 mux; MKV takes them fine
        maps += ["-map", "0:t?", "-map", "0:d?"]
    new_list = [{"forced": False}] + audio  # output audio: the new DD track, then every original track
    cmd = [_ffmpeg(), "-hide_banner", "-nostdin", "-y", "-i", tools.long_path(src), *maps,
           "-map_metadata", "0", "-map_chapters", "0", "-c", "copy",
           "-c:a:0", "ac3", "-b:a:0", rate, "-ac:a:0", str(ch),
           "-metadata:s:a:0", f"language={src_track.get('language') or 'und'}", "-metadata:s:a:0", f"title={label}",
           *disposition_args(new_list, 0), str(out)]

    def finish(c: Ctx):
        res = safe_swap(c, out, Expect(audio_count=len(audio) + 1, default_audio=0))
        if res.get("result") is not None:
            res["result"].update(added=label, made_from=f"track {k + 1} ({src_track.get('name')} "
                                                       f"{src_track.get('channels_label')})", note=note)
        return res
    return Plan(cmd=cmd, duration=media.get("duration"), finish=finish, expected_bytes=ctx.file.get("size"))


from . import db, encoders, streams  # noqa: E402
from .chunked import Chunked  # noqa: E402
from .encoders import Factors, Options  # noqa: E402
from .sample import build_sample  # noqa: E402  (sample builds on the same Plan/Ctx)

PRECHECKS = {"free-fix": check_free_fix, "add-dd": check_add_dd}  # jobs.py runs these on submit
LANE_FOR = encoders.lane_for  # jobs.py: which lane(s) a sample/shrink may run in (hybrid = either)


def for_first_video(args: list[str], v_index: int = 0) -> list[str]:
    """Pin encoder options to the main picture (-x -> -x:v:<v_index>), so cover art and other video streams
    are copied untouched instead of being re-encoded."""
    out = []
    suffix = f":v:{v_index}"
    for i, a in enumerate(args):
        if i % 2 == 0 and a.startswith("-"):
            a = a[:-2] + suffix if a.endswith(":v") else a + suffix
        out.append(a)
    return out


def to_join_maps(maps: list[str]) -> list[str]:
    """streams.plan maps (input 0 = the source) -> the chunked join's maps (input 1 = the source)."""
    out = []
    for i, m in enumerate(maps):
        if i % 2 == 1:
            m = "1:v?" if m == "0:v" else ("1" if m == "0" else ("1:" + m[2:] if m.startswith("0:") else m))
        out.append(m)
    return out


def job_options(ctx: Ctx) -> Options:
    """The job's encode options. A file under a footage (drone) source is footage unless params say otherwise."""
    return encoders.options_for(ctx.file, ctx.job.get("params"))


def sample_matches(s: dict, enc: str, opts: Options) -> bool:
    o = (s.get("detail") or {}).get("options") or {}
    return (s.get("encoder") == enc and s.get("preset") == opts.preset
            and bool(o.get("cap_1080p", False)) == opts.cap_1080p and o.get("speed", "balanced") == opts.speed)


def shrink_q(ctx: Ctx, enc: encoders.Encoder, opts: Options) -> tuple[float, str]:
    """The quality value to use: a hand-picked one, what a fresh passing sample with the same encoder/preset
    found, else the preset's starting value for that encoder (calibrated when calibration has run)."""
    params = ctx.job.get("params") or {}
    if params.get("cq") is not None:
        return float(params["cq"]), "chosen by hand"
    file = ctx.file or {}
    for s in db.samples_valid(ctx.runner._conn, file["id"], file.get("size"), file.get("mtime")):
        if sample_matches(s, enc.id, opts) and s["passed"] and s.get("cq") is not None:
            return float(s["cq"]), f"from the sample (VMAF {s['vmaf_mean']:.1f})"
    f = Factors.load(getattr(ctx.runner, "data_dir", None))
    return f.start_q(enc.id, opts.preset), ("the preset's calibrated start (no sample yet)" if f.calibrated(enc.id)
                                             else "the preset's default (no sample yet)")


def cap_size(v: dict) -> tuple[int | None, int | None]:
    """Output width/height after the 1080p cap (scale=w=1920:h=-2 rounds the height to an even number)."""
    w, h = v.get("width") or 0, v.get("height") or 0
    if not w or not h:
        return None, None
    return 1920, int(round(1920 * h / (w * 2))) * 2


def check_players(ctx: Ctx, opts: Options) -> None:
    if opts.codec != "av1" or (ctx.job.get("params") or {}).get("override"):
        return
    bad = [p for p in encoders.codec_problems("av1", ctx.settings.data.get("setups") or []) if p["level"] == "bad"]
    if bad:
        raise JobError(bad[0]["text"] + " Pick HEVC, or override for this file.")


def build_shrink(ctx: Ctx) -> Plan:
    """Re-encode the main picture with the chosen encoder/preset; sound and subtitles per the options."""
    media = _media(ctx)
    v = media.get("video") or {}
    params = ctx.job.get("params") or {}
    opts = job_options(ctx)
    footage = opts.profile == "footage"
    enc = opts.encoder(ctx.job.get("lane"))
    est = ((ctx.file or {}).get("analysis") or {}).get("estimate") or {}
    dv = v.get("dolby_vision") or {}
    if dv.get("profile") == 5:
        raise JobError("Dolby Vision profile 5 needs a color conversion that isn't built yet.")
    if (dv.get("profile") == 8 or v.get("hdr10plus")) and not params.get("override"):
        raise JobError("Shrinking would drop its Dolby Vision / HDR10+ (ReelDeal can't carry those over yet). "
                       "Leave it, or override for this file.")
    if v.get("interlaced"):
        raise JobError("That video is interlaced; shrinking it needs a deinterlacing decision first.")
    hdr10 = v.get("hdr_base") == "HDR10"
    if v.get("hdr_base") == "PQ" or (v.get("hdr_base") == "HLG" and not footage):
        raise JobError(f"Its HDR ({v.get('hdr_base')}) has no HDR10 metadata to carry over; not shrinking it yet.")
    check_players(ctx, opts)
    cq, cq_from = shrink_q(ctx, enc, opts)
    add_dd = params.get("add_dd", any(f.get("id") == "add-dd" for f in est.get("fixes") or []))
    src, out = ctx.file["path"], out_path(ctx)
    mp4 = Path(src).suffix.lower() in MP4_LIKE
    v_index = v.get("v_index") or 0
    try:
        sp = streams.plan(media, src, opts.audio, opts.subs, add_dd=bool(add_dd), footage=footage)
    except streams.StreamError as e:
        raise JobError(str(e)) from None
    vargs = encoders.video_args(enc, cq, opts, v, hdr10)  # main picture only: the chunked encode maps just that stream
    vf = encoders.video_filter(v, opts)                   # None, or the 1080p cap
    width, height = cap_size(v) if vf else (None, None)
    # The join takes everything else from the source (input 1): other video streams such as MP4 cover art,
    # sound, subtitles, fonts, drone data. The main picture comes from the encoded chunks (input 0).
    maps = to_join_maps(sp.maps) + ["-map", f"-1:v:{v_index}"]
    mux = list(sp.args)
    if mp4 and enc.codec == "hevc":
        mux += ["-tag:v:0", "hvc1"]  # Apple players refuse HEVC tagged hev1 (FFmpeg's MP4 default); AV1 keeps av01
    # Strip Dolby Vision data: the encode keeps the HDR10 base layer only (DV7 -> HDR10, as decided).
    strip = ["-bsf:v", "dovi_rpu=strip=1"] if dv else []
    spec = Chunked(src=src, v_index=v_index, video_args=vargs, out=out, duration=float(media.get("duration") or 0),
                   mux_maps=maps, mux_args=mux, vf=vf, bsf=strip, video_offset=_video_offset(ctx.file, v_index),
                   source_id={"size": ctx.file.get("size"), "mtime": ctx.file.get("mtime")},
                   max_bytes=None if params.get("override") else (int(ctx.file.get("size") or 0) or None))
    expect = Expect(audio_count=sp.audio_count, default_audio=sp.default_audio, video_codec=enc.codec, hdr10=hdr10,
                    no_dolby_vision=bool(dv), smaller_than=int(ctx.file.get("size") or 0) or None,
                    width=width, height=height)

    def finish(c: Ctx):
        res = safe_swap(c, out, expect)
        if res.get("result") is not None:
            res["result"].update(preset=opts.preset, cq=cq, cq_from=cq_from, encoder=enc.id, options=opts.to_dict(),
                                 lane=ctx.job.get("lane") or enc.lane, added_dd=sp.added_dd, dropped=sp.dropped or None,
                                 note="Dolby Vision was dropped; it plays as HDR10 now." if dv else sp.note)
        return res
    return Plan(cmd=[], duration=media.get("duration"), finish=finish, chunked=spec)


def _video_offset(file: dict, v_index: int) -> float:
    """How much later than the file's start the main picture begins (kept at the join, so sound stays in sync)."""
    raw = (file or {}).get("raw") or {}
    vids = [s for s in raw.get("streams") or [] if s.get("codec_type") == "video"]  # v_index counts all of them
    try:
        vs = vids[v_index] if v_index < len(vids) else vids[0]
        return max(0.0, float(vs.get("start_time") or 0) - float((raw.get("format") or {}).get("start_time") or 0))
    except (IndexError, TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------- 2.8 test clips
TEST_CLIP_DIR = "ReelDeal Test Clips"
CLIP_SECONDS = 60
CLIP_TESTS = {  # what the clip settles -> (name suffix, the outcomes that answer it)
    "dts": ("DTS sound test", {"played_fine", "no_sound"}),
    "dv8": ("Dolby Vision test", {"played_fine", "no_dolby_vision", "wrong_colors"}),
    "hdr10plus": ("HDR10+ test", {"played_fine", "wrong_colors"}),
    "general": ("test", {"played_fine", "no_sound", "wrong_colors", "no_dolby_vision"}),
}


def clip_name(file: dict, test: str) -> str:
    name = file.get("name") or {}
    title = name.get("title") or Path(file["path"]).stem
    if name.get("year"):
        title += f" ({name['year']})"
    title = "".join(ch for ch in title if ch not in r'<>:"/\|?*').strip() or "clip"
    return f"{title} - {CLIP_TESTS[test][0]}.mkv"


def build_test_clip(ctx: Ctx) -> Plan:
    """A 60 s stream copy from the 30% point, put where Plex can see it, so you can play it on a TV."""
    media = _media(ctx)
    test = (ctx.job.get("params") or {}).get("test") or "general"
    if test not in CLIP_TESTS:
        raise JobError(f"Unknown test '{test}'. Pick one of: {', '.join(CLIP_TESTS)}.")
    dur = media.get("duration") or 0
    start = round(dur * 0.30, 2) if dur > CLIP_SECONDS * 2 else 0
    out = ctx.work / "clip.mkv"
    # MP4 mov_text subtitles can't stream-copy into MKV, so drop them there; an MKV keeps its subtitles so the
    # clip can still catch a subtitle problem on the TV.
    subs = ["-sn"] if Path(ctx.file["path"]).suffix.lower() in MP4_LIKE else ["-map", "0:s?"]
    cmd = [_ffmpeg(), "-hide_banner", "-nostdin", "-y", "-ss", str(start), "-i", tools.long_path(ctx.file["path"]), "-t", str(CLIP_SECONDS),
           "-map", "0:v", "-map", "0:a?", *subs, "-map_metadata", "0", "-c", "copy", str(out)]

    def finish(c: Ctx) -> dict:
        folder = Path(c.file["root"]) / TEST_CLIP_DIR
        folder.mkdir(parents=True, exist_ok=True)
        from .swap import copy_hashed, unique
        dest = unique(folder / clip_name(c.file, test))
        copy_hashed(out, dest, c.cancelled)
        return {"result": {"clip": str(dest), "test": test, "start": start, "seconds": CLIP_SECONDS,
                           "outcomes": sorted(CLIP_TESTS[test][1])}}
    return Plan(cmd=cmd, duration=min(CLIP_SECONDS, dur) if dur else CLIP_SECONDS, finish=finish)


def apply_clip_result(setups: list[dict], setup_id: str, test: str, outcome: str) -> dict:
    """What you saw on a TV -> that TV's capabilities. Returns the change made (for the job record)."""
    if test not in CLIP_TESTS:
        raise JobError("That job wasn't a test clip.", 409)
    if outcome not in CLIP_TESTS[test][1]:
        raise JobError(f"For a {CLIP_TESTS[test][0]}, answer one of: {', '.join(sorted(CLIP_TESTS[test][1]))}.")
    setup = next((s for s in setups if s.get("id") == setup_id), None)
    if setup is None:
        raise JobError("Which TV? That one isn't in Settings.", 404)
    fine = outcome == "played_fine"
    if test == "dts":
        setup.setdefault("tv", {})["dts"] = fine
        return {"tv.dts": fine}
    if test == "hdr10plus":
        setup.setdefault("tv", {})["hdr10plus"] = fine
        return {"tv.hdr10plus": fine}
    if test == "dv8":
        setup["dv8_ok"] = fine
        return {"dv8_ok": fine}
    return {}  # a general clip can't say which part failed, so it changes nothing automatically


BUILDERS = {"free-fix": build_free_fix, "add-dd": build_add_dd, "sample": build_sample, "shrink": build_shrink,
            "test-clip": build_test_clip}
