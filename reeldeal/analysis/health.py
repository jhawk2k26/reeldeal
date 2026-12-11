"""File health: broken files, filename fibs, fake HDR, and other things worth knowing."""

from __future__ import annotations


def _flag(fid: str, level: str, title: str, text: str, term: str | None = None) -> dict:
    return {"id": fid, "level": level, "title": title, "text": text, "term": term}


def bits_per_pixel(media: dict) -> float | None:
    v = media.get("video")
    if not v or not v.get("bitrate") or not v.get("width") or not v.get("height"):
        return None
    fps = v.get("fps") or 24.0
    return v["bitrate"] / (v["width"] * v["height"] * fps)


def check(media: dict, name: dict) -> list[dict]:
    flags: list[dict] = []
    if not media.get("ok"):
        why = "; ".join(media.get("problems") or []) or "ffprobe couldn't read it"
        flags.append(_flag("broken", "bad", "Not a playable video", f"{why}. Re-download or replace this file.", "broken-file"))
        return flags

    v = media["video"]
    claims = name.get("claims") or {}

    for p in media.get("problems") or []:
        if "stale" in p:
            flags.append(_flag("stale-tag", "info", "Stale bitrate tag", "The file carries a leftover video-bitrate tag from an older version of it. Ignored; the real number is used.", "bitrate"))

    # ---- filename fibs
    size_claim = (claims.get("screen_size") or "").lower()
    if size_claim in ("2160p", "4k") and v["resolution"] != "4K":
        flags.append(_flag("fib-4k", "warn", "Name says 4K, it isn't", f"The filename says {claims['screen_size']}, but the picture is {v['width']}x{v['height']} ({v['resolution']}).", "resolution"))
    if size_claim == "1080p" and v["resolution"] in ("720p", "SD 576p", "SD 480p"):
        flags.append(_flag("fib-1080", "warn", "Name says 1080p, it isn't", f"The filename says 1080p, but the picture is {v['width']}x{v['height']}.", "resolution"))
    if claims.get("dolby_vision") and not v.get("dolby_vision"):
        flags.append(_flag("fib-dv", "warn", "Name says Dolby Vision, file has none", "The filename mentions Dolby Vision (DV), but there's no Dolby Vision layer in the file.", "dolby-vision"))
    if claims.get("hdr") and v["hdr_base"] == "SDR" and not v.get("dolby_vision"):
        flags.append(_flag("fib-hdr", "warn", "Name says HDR, picture is SDR", "The filename says HDR, but the video is plain SDR.", "sdr"))
    if claims.get("hdr10plus") and v.get("hdr10plus") is False:
        flags.append(_flag("fib-hdr10plus", "info", "Name says HDR10+, none found", "The filename says HDR10+, but no HDR10+ data was found at the start of the video.", "hdr10plus"))
    vc = claims.get("video_codec") or []
    vc = [vc] if isinstance(vc, str) else vc
    says_264 = any("264" in c for c in vc)
    says_265 = any("265" in c or "HEVC" in c.upper() for c in vc)
    actual = v["codec"]
    if says_264 != says_265 and ((says_265 and actual == "h264") or (says_264 and actual == "hevc")):
        # Harmless (Plex ignores it) - usually a re-encode that kept the old name. Info only.
        flags.append(_flag("fib-codec", "info", "Name gets the codec wrong", f"The filename says {', '.join(vc)}, but the video is {v['name']}. Harmless - usually a re-encode that kept its old name.", actual))
    if name.get("kind") == "episode" and (name.get("season") is None or name.get("episode") is None):
        flags.append(_flag("no-episode-number", "warn", "Plex may not find this episode",
                           "The name has no season and episode number (like S03E05), so Plex probably can't tell which episode it is. "
                           "Rename it; specials go in a Season 00 folder as S00E01, S00E02...", "plex-naming"))

    # ---- picture quirks
    if v["hdr_base"] == "PQ":
        flags.append(_flag("fake-hdr", "warn", "8-bit \"HDR\"", "Flagged as HDR, but it's 8-bit with no HDR10 brightness info - almost certainly converted from SDR. Expect banding in smooth gradients.", "fake-hdr"))
    if v["hdr_base"] in ("HDR10", "PQ", "HLG") and v.get("color_range") == "pc":
        flags.append(_flag("full-range-hdr", "info", "Full-range HDR", "HDR normally uses limited range; full range can look washed out or crushed on some TVs.", "color-range"))
    if claims.get("upscaled"):
        flags.append(_flag("upscaled", "info", "AI-upscaled", "This was upscaled by software: the extra detail is generated, not from the original film.", "upscaled"))
    if v.get("interlaced"):
        flags.append(_flag("interlaced", "info", "Interlaced", "Old TV/DVD-style interlaced video. Re-encoding can deinterlace it properly.", "interlaced"))
    bpp = bits_per_pixel(media)
    if bpp is not None:
        starved = {"h264": 0.025, "hevc": 0.015, "av1": 0.012}.get(actual)
        if starved and bpp < starved:
            flags.append(_flag("starved", "info", "Already squeezed hard", f"Very low bitrate for {v['resolution']} ({v['bitrate'] / 1e6:.1f} Mbps). Re-encoding can't add quality back; leave it.", "bitrate"))

    # ---- audio / subtitle quirks
    if not media.get("audio"):
        flags.append(_flag("no-audio", "warn", "No audio", "This file has no audio track.", None))
    if sum(1 for a in media.get("audio", []) if a["default"]) > 1:
        flags.append(_flag("dual-default", "info", "Two default audio tracks", "More than one audio track is marked default; Plex plays the first one.", "default-track"))
    n_subs = len(media.get("subtitles") or [])
    if n_subs > 30:
        flags.append(_flag("sub-pile", "info", f"{n_subs} subtitle tracks", "Mostly other languages. Trimming to the ones you use saves a little space and clutter.", "subtitles"))
    return flags
