"""Turn raw ffprobe JSON into a clean, normalized description of a video file.

Everything downstream (playback checks, verdicts, the UI) works from the dict returned by
``normalize()``; nothing else should poke at raw ffprobe output. Built and tested against
real files from the library (tests/fixtures), because ffprobe output has plenty of traps:
Matroska statistics tags that lie, 8-bit "HDR", two audio tracks both marked default, etc.
"""

from __future__ import annotations

import re
from fractions import Fraction
from typing import Any

from .tools import long_path

PROBE_VERSION = 2  # bump when normalize() changes so the scanner re-probes old entries
# 2: zero-fill spot checks (an unfinished download can have the right size and a good header, then nothing)

ZERO_CHECKS = 20        # spot checks spread over the file
ZERO_BLOCK = 64 * 1024  # bytes read at each one

VIDEO_CODECS = {
    "hevc": "HEVC (H.265)",
    "h264": "H.264 (AVC)",
    "av1": "AV1",
    "vp9": "VP9",
    "vp8": "VP8",
    "mpeg2video": "MPEG-2",
    "mpeg1video": "MPEG-1",
    "vc1": "VC-1",
    "mpeg4": "MPEG-4 Part 2 (DivX/XviD)",
    "msmpeg4v3": "Microsoft MPEG-4 v3",
    "wmv3": "Windows Media Video 9",
    "prores": "Apple ProRes",
    "mjpeg": "Motion JPEG",
    "vvc": "VVC (H.266)",
}

CONTAINERS = {
    "matroska": "MKV",
    "mov": "MP4",
    "avi": "AVI",
    "mpegts": "MPEG-TS",
    "asf": "WMV/ASF",
    "flv": "FLV",
    "mpeg": "MPEG-PS",
    "webm": "WebM",
}

TEXT_SUBS = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text", "srt"}
IMAGE_SUBS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
SUB_NAMES = {
    "subrip": "SRT (text)",
    "ass": "ASS (styled text)",
    "ssa": "SSA (styled text)",
    "mov_text": "MP4 text",
    "webvtt": "WebVTT (text)",
    "hdmv_pgs_subtitle": "PGS (picture-based, from Blu-ray)",
    "dvd_subtitle": "VobSub (picture-based, from DVD)",
    "dvb_subtitle": "DVB (picture-based)",
}

# Typical bitrates (bits/s) for lossless or VBR audio that often has no bitrate in the header.
TYPICAL_AUDIO_BPS = {"truehd": 4_500_000, "mlp": 4_500_000, "dts_hdma": 3_500_000, "flac": 900_000, "pcm": 4_600_000}

DV_BL_COMPAT = {0: None, 1: "HDR10", 2: "SDR", 4: "HLG", 6: "HDR10"}


# ---------------------------------------------------------------- small helpers

def _ratio(value: Any) -> float | None:
    """'24000/1001' -> 23.976; '0/0' or junk -> None."""
    if value in (None, "", "0/0", "N/A"):
        return None
    try:
        f = Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        return None
    return float(f) if f > 0 else None


def _num(value: Any) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if n == n and n >= 0 else None  # drop NaN / negatives


def _int(value: Any) -> int | None:
    n = _num(value)
    return int(n) if n is not None else None


def _tag(stream: dict, *names: str) -> str | None:
    """Matroska writes statistics tags as BPS, BPS-eng, NUMBER_OF_BYTES-eng ... case varies."""
    tags = stream.get("tags") or {}
    lower = {k.lower(): v for k, v in tags.items()}
    for n in names:
        v = lower.get(n.lower())
        if v not in (None, ""):
            return str(v)
    return None


def _bit_depth(pix_fmt: str | None, raw_bits: Any) -> int | None:
    if pix_fmt:
        m = re.search(r"p(\d{2})(le|be)?$", pix_fmt)  # yuv420p10le, p010le
        if m:
            return int(m.group(1))
        if pix_fmt.startswith("p010"):
            return 10
        if pix_fmt.startswith("p016"):
            return 16
        if pix_fmt.startswith(("yuv", "yuvj", "nv12", "nv21", "gray", "rgb", "bgr")):
            return 8
    return _int(raw_bits)


def _chroma(pix_fmt: str | None) -> str | None:
    if not pix_fmt:
        return None
    for key, label in (("444", "4:4:4"), ("422", "4:2:2"), ("420", "4:2:0"), ("411", "4:1:1"), ("nv12", "4:2:0"), ("p010", "4:2:0"), ("gray", "4:0:0")):
        if key in pix_fmt:
            return label
    return None


def resolution_label(width: int | None, height: int | None) -> str:
    w, h = width or 0, height or 0
    if w >= 3200 or h >= 1800:
        return "4K"
    if w >= 1800 or h >= 1000:
        return "1080p"
    if w >= 1200 or h >= 700:
        return "720p"
    if h >= 540:
        return "SD 576p"
    if h > 0:
        return "SD 480p"
    return "unknown"


def _level_label(codec: str | None, level: Any) -> str | None:
    lv = _int(level)
    if lv is None or lv <= 0:
        return None
    if codec == "hevc":  # stored as level * 30
        return f"{lv / 30:g}"
    if codec == "h264":  # stored as level * 10
        return f"{lv / 10:g}"
    return str(lv)


# ---------------------------------------------------------------- streams

def _pick_main_video(streams: list[dict]) -> tuple[dict | None, int]:
    videos = [s for s in streams if s.get("codec_type") == "video"]
    candidates = [
        (i, s) for i, s in enumerate(videos)
        if not (s.get("disposition") or {}).get("attached_pic")
        and s.get("codec_name") not in ("mjpeg", "png", "bmp", "gif")
    ]
    if not candidates:
        return None, 0
    idx, best = max(candidates, key=lambda pair: (_int(pair[1].get("width")) or 0) * (_int(pair[1].get("height")) or 0))
    return best, idx


def _dv_info(stream: dict) -> dict | None:
    for sd in stream.get("side_data_list") or []:
        if sd.get("side_data_type") == "DOVI configuration record":
            profile = _int(sd.get("dv_profile"))
            compat = _int(sd.get("dv_bl_signal_compatibility_id"))
            label = f"{profile}" if profile is not None else "?"
            if profile in (7, 8, 9, 10) and compat not in (None, 0):
                label = f"{profile}.{compat}"
            return {
                "profile": profile,
                "level": _int(sd.get("dv_level")),
                "compat_id": compat,
                "label": label,
                "has_el": bool(_int(sd.get("el_present_flag"))),
                "has_rpu": bool(_int(sd.get("rpu_present_flag"))),
                "fallback": DV_BL_COMPAT.get(compat) if profile != 5 else None,
            }
    return None


def _static_hdr_metadata(side_data: list[dict]) -> tuple[dict | None, dict | None]:
    mastering = cll = None
    for sd in side_data or []:
        t = sd.get("side_data_type")
        if t == "Mastering display metadata" and mastering is None:
            mastering = {
                "max_nits": _ratio(sd.get("max_luminance")),
                "min_nits": _ratio(sd.get("min_luminance")),
            }
        elif t == "Content light level metadata" and cll is None:
            cll = {"max_cll": _int(sd.get("max_content")), "max_fall": _int(sd.get("max_average"))}
    return mastering, cll


def _audio(stream: dict, n: int) -> dict:
    codec = (stream.get("codec_name") or "").lower()
    profile = stream.get("profile") or ""
    title = _tag(stream, "title") or ""
    channels = _int(stream.get("channels")) or 0
    disp = stream.get("disposition") or {}
    atmos = "atmos" in profile.lower() or ("atmos" in title.lower() and codec in ("truehd", "eac3"))
    dtsx = "dts:x" in profile.lower()
    hd_ma = codec == "dts" and "ma" in profile.lower().split("+")[0]
    lossless = codec in ("truehd", "mlp", "flac", "alac") or codec.startswith("pcm_") or hd_ma

    if codec == "truehd":
        name = "Dolby TrueHD Atmos" if atmos else "Dolby TrueHD"
    elif codec == "eac3":
        name = "Dolby Digital Plus Atmos" if atmos else "Dolby Digital Plus"
    elif codec == "ac3":
        name = "Dolby Digital"
    elif codec == "dts":
        if hd_ma:
            name = "DTS:X" if dtsx else "DTS-HD Master Audio"
        elif "hra" in profile.lower() or "hi res" in profile.lower():
            name = "DTS-HD High Resolution"
        elif "express" in profile.lower():
            name = "DTS Express"
        else:
            name = "DTS"
    elif codec == "aac":
        name = "AAC" if not profile or profile == "LC" else f"AAC ({profile})"
    elif codec.startswith("pcm_"):
        name = "PCM (uncompressed)"
    else:
        name = {"flac": "FLAC", "opus": "Opus", "mp3": "MP3", "vorbis": "Vorbis", "alac": "Apple Lossless", "mp2": "MP2", "wmav2": "WMA"}.get(codec, codec.upper() or "unknown")

    layout = stream.get("channel_layout") or ""
    if channels >= 8:
        ch_label = "7.1"
    elif channels == 7:
        ch_label = "6.1"
    elif channels == 6:
        ch_label = "5.1"
    elif channels == 2:
        ch_label = "stereo"
    elif channels == 1:
        ch_label = "mono"
    else:
        ch_label = f"{channels} ch" if channels else "?"

    # Bitrate: codec header first (honest), then Matroska stats tag, then a typical guess.
    br = _int(stream.get("bit_rate"))
    br_source = "header" if br else None
    if not br:
        tag_br = _int(_tag(stream, "BPS", "BPS-eng"))
        if tag_br:
            br, br_source = tag_br, "tag"
    if not br:
        key = "dts_hdma" if hd_ma else ("pcm" if codec.startswith("pcm_") else codec)
        if key in TYPICAL_AUDIO_BPS:
            br, br_source = TYPICAL_AUDIO_BPS[key], "typical"

    return {
        "index": stream.get("index"),
        "n": n,
        "codec": codec,
        "profile": profile or None,
        "name": name,
        "channels": channels,
        "channels_label": ch_label,
        "layout": layout or None,
        "language": _tag(stream, "language"),
        "title": title or None,
        "default": bool(disp.get("default")),
        "forced": bool(disp.get("forced")),
        "commentary": bool(disp.get("comment")) or "commentary" in title.lower(),
        "atmos": atmos,
        "dtsx": dtsx,
        "lossless": lossless,
        "bitrate": br,
        "bitrate_source": br_source,
    }


def _subtitle(stream: dict, n: int) -> dict:
    codec = (stream.get("codec_name") or "").lower()
    disp = stream.get("disposition") or {}
    title = _tag(stream, "title") or ""
    return {
        "index": stream.get("index"),
        "n": n,
        "codec": codec,
        "name": SUB_NAMES.get(codec, codec or "unknown"),
        "kind": "image" if codec in IMAGE_SUBS else "text",
        "language": _tag(stream, "language"),
        "title": title or None,
        "default": bool(disp.get("default")),
        "forced": bool(disp.get("forced")) or "forced" in title.lower(),
        "sdh": bool(disp.get("hearing_impaired")) or "sdh" in title.lower(),
    }


# ---------------------------------------------------------------- main entry

def normalize(raw: dict, frame: dict | None = None, *, size: int | None = None) -> dict:
    """Normalize ffprobe output.

    raw:   output of ``ffprobe -show_format -show_streams -show_chapters -show_error``
    frame: optional output of a first-frame probe (``-read_intervals %+#1 -show_frames``),
           the only place HDR10+ and per-frame HDR metadata show up.
    size:  file size from the filesystem (more reliable than format.size on network shares).
    """
    fmt = raw.get("format") or {}
    streams = raw.get("streams") or []
    problems: list[str] = []

    if raw.get("error"):
        err = raw["error"]
        problems.append(f"ffprobe error: {err.get('string') or err}")

    format_name = (fmt.get("format_name") or "").split(",")[0]
    container = CONTAINERS.get(format_name, format_name.upper() or "unknown")
    duration = _num(fmt.get("duration")) or 0.0
    file_size = size if size is not None else _int(fmt.get("size")) or 0
    overall_br = _int(fmt.get("bit_rate"))
    if not overall_br and duration > 0 and file_size:
        overall_br = int(file_size * 8 / duration)

    vs, v_index = _pick_main_video(streams)
    audio = [_audio(s, i + 1) for i, s in enumerate(x for x in streams if x.get("codec_type") == "audio")]
    subs = [_subtitle(s, i + 1) for i, s in enumerate(x for x in streams if x.get("codec_type") == "subtitle")]

    video: dict | None = None
    if vs is None:
        problems.append("no video track found")
    else:
        codec = (vs.get("codec_name") or "").lower()
        width, height = _int(vs.get("width")), _int(vs.get("height"))
        pix_fmt = vs.get("pix_fmt")
        bit_depth = _bit_depth(pix_fmt, vs.get("bits_per_raw_sample"))
        fps = _ratio(vs.get("avg_frame_rate")) or _ratio(vs.get("r_frame_rate"))
        if fps and fps > 300:  # timebase junk, not a real frame rate
            fps = _ratio(vs.get("r_frame_rate")) if (_ratio(vs.get("r_frame_rate")) or 999) <= 300 else None
        transfer = vs.get("color_transfer")
        primaries = vs.get("color_primaries")
        field_order = vs.get("field_order")
        interlaced = field_order in ("tt", "bb", "tb", "bt")
        dv = _dv_info(vs)

        frame_sd = []
        if frame:
            frames = frame.get("frames") or []
            if frames:
                frame_sd = frames[0].get("side_data_list") or []
        mastering, cll = _static_hdr_metadata((vs.get("side_data_list") or []) + frame_sd)
        hdr10plus = None
        if frame is not None:
            hdr10plus = any("HDR10+" in (sd.get("side_data_type") or "") or "2094-40" in (sd.get("side_data_type") or "") for sd in frame_sd)

        if transfer == "smpte2084":
            base = "HDR10" if (mastering or cll or (bit_depth or 0) >= 10) else "PQ"
        elif transfer == "arib-std-b67":
            base = "HLG"
        else:
            base = "SDR"
        if dv:
            hdr_format = "Dolby Vision"
        elif base == "PQ":
            hdr_format = "HDR (PQ, no HDR10 metadata)"
        else:
            hdr_format = base

        # Video bitrate: stream header (MP4 has it) > Matroska tag if believable > overall minus audio.
        audio_total = sum(a["bitrate"] or 0 for a in audio)
        v_br = _int(vs.get("bit_rate"))
        v_br_source = "header" if v_br else None
        if not v_br:
            tag_br = _int(_tag(vs, "BPS", "BPS-eng"))
            if tag_br and (not overall_br or tag_br <= overall_br * 1.02):
                v_br, v_br_source = tag_br, "tag"
            elif tag_br:
                problems.append("file's stored video bitrate tag is stale (larger than the whole file's bitrate) - ignored")
        if not v_br and overall_br:
            v_br = max(overall_br - audio_total, int(overall_br * 0.5))
            v_br_source = "estimated"

        sar = vs.get("sample_aspect_ratio")
        sar_f = _ratio(sar.replace(":", "/")) if isinstance(sar, str) and ":" in sar else None
        display_width = int(round(width * sar_f)) if (width and sar_f and abs(sar_f - 1) > 0.01) else width

        if not width or not height:
            problems.append("video track has no valid frame dimensions")
        video = {
            "index": vs.get("index"),
            "v_index": v_index,
            "codec": codec,
            "name": VIDEO_CODECS.get(codec, codec.upper() or "unknown"),
            "profile": vs.get("profile"),
            "level": _level_label(codec, vs.get("level")),
            "width": width,
            "height": height,
            "display_width": display_width,
            "aspect": vs.get("display_aspect_ratio"),
            "resolution": resolution_label(display_width or width, height),
            "fps": round(fps, 3) if fps else None,
            "pix_fmt": pix_fmt,
            "bit_depth": bit_depth,
            "chroma": _chroma(pix_fmt),
            "color_range": vs.get("color_range"),
            "color_transfer": transfer,
            "color_primaries": primaries,
            "color_space": vs.get("color_space"),
            "interlaced": interlaced,
            "field_order": field_order,
            "hdr": hdr_format,
            "hdr_base": base,
            "hdr10plus": hdr10plus,
            "dolby_vision": dv,
            "mastering": mastering,
            "content_light": cll,
            "bitrate": v_br,
            "bitrate_source": v_br_source,
        }

    if format_name in ("eac3", "ac3", "truehd", "dts", "flac", "mp3", "aac", "wav") and vs is None:
        problems.append(f"the file is really a bare {format_name.upper()} audio stream, not a video container")

    return {
        "probe_version": PROBE_VERSION,
        "container": container,
        "format_name": fmt.get("format_name"),
        "duration": duration,
        "size": file_size,
        "bitrate": overall_br,
        "title_tag": _tag(fmt, "title"),
        "video": video,
        "audio": audio,
        "subtitles": subs,
        "chapters": len(raw.get("chapters") or []),
        "problems": problems,
        "ok": video is not None and (video.get("width") or 0) > 0 and (video.get("height") or 0) > 0 and duration > 0 and not raw.get("error"),
    }


def zero_fill(path: str, size: int, checks: int = ZERO_CHECKS, block: int = ZERO_BLOCK) -> list[float]:
    """Where (as fractions of the file) a spot check found nothing but zero bytes.

    A torrent client or a copy that died part-way leaves the file at full size with holes of zeros:
    ffprobe reads the header and says all is well, and the movie stops dead an hour in. Real video
    never has 64 KB of zeros in a row, so one all-zero block is enough. Raises OSError if unreadable.
    """
    if size < block * checks * 4:
        return []
    hits = []
    with open(long_path(path), "rb") as f:
        for i in range(checks):
            frac = (i + 0.5) / checks
            f.seek(int(size * frac))
            b = f.read(block)
            if len(b) == block and not b.strip(b"\0"):
                hits.append(round(frac, 3))
    return hits


def mark_zero_fill(media: dict, hits: list[float], checks: int = ZERO_CHECKS) -> dict:
    """Turn zero-fill spot checks into a broken file with a plain-English reason."""
    if hits:
        media["ok"] = False
        media["zero_fill"] = hits
        media["problems"].append(
            f"{len(hits)} of {checks} spot checks found only zero bytes (the first at {round(hits[0] * 100)}% of the file) "
            "- an unfinished download or copy; it will stop playing part-way")
    return media


def plex_audio_choice(media: dict) -> dict | None:
    """The audio track Plex will most likely play: first track flagged default, else the first."""
    tracks = media.get("audio") or []
    for a in tracks:
        if a["default"]:
            return a
    return tracks[0] if tracks else None
