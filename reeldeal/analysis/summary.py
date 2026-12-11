"""Plain-English one-liners about a file, for people who don't speak codec."""

from __future__ import annotations

from ..probe import plex_audio_choice

_BITRATE_CLASSES = {
    "4K": [(50, "disc-quality"), (20, "high"), (10, "streaming-grade"), (0, "lean")],
    "1080p": [(25, "disc-quality"), (8, "high"), (3, "streaming-grade"), (0, "lean")],
    "720p": [(10, "high"), (2.5, "streaming-grade"), (0, "lean")],
    "SD": [(3, "high"), (1, "standard"), (0, "lean")],
}


def gb(n: float | None) -> str:
    """Sizes the way Windows Explorer shows them (1 GB = 1024^3 bytes), so numbers match."""
    if not n:
        return "0 GB"
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} GB"
    return f"{n / 1024 ** 2:.0f} MB"


def bitrate_class(res: str, mbps: float) -> str:
    for floor, label in _BITRATE_CLASSES.get(res if res in _BITRATE_CLASSES else "SD"):
        if mbps >= floor:
            return label
    return "lean"


def hdr_label(v: dict) -> str:
    dv = v.get("dolby_vision")
    if dv:
        extra = " + HDR10+" if v.get("hdr10plus") else ""
        return f"Dolby Vision {dv['label']}{extra}"
    if v["hdr_base"] == "HDR10":
        return "HDR10+" if v.get("hdr10plus") else "HDR10"
    if v["hdr_base"] == "PQ":
        return "8-bit \"HDR\""
    if v["hdr_base"] == "HLG":
        return "HLG"
    return "SDR"


def summarize(media: dict, name: dict) -> dict:
    kind = "TV episode" if name.get("kind") == "episode" else "movie"
    if not media.get("ok"):
        return {"headline": f"Broken {kind}", "lines": ["This file can't be played as a video."]}
    v = media["video"]
    mbps = (media.get("bitrate") or 0) / 1e6
    res = v["resolution"] if v["resolution"] in ("4K", "1080p", "720p") else "SD"
    hdr = hdr_label(v)
    headline = f"{v['resolution']} {'' if hdr == 'SDR' else hdr + ' '}{kind}".replace("  ", " ")

    minutes = round((media.get("duration") or 0) / 60)
    lines = [f"{gb(media.get('size'))}, {minutes} min, {bitrate_class(res, mbps)} bitrate ({mbps:.0f} Mbps)."]
    chosen = plex_audio_choice(media)
    if chosen:
        lossless = " (lossless)" if chosen["lossless"] else ""
        more = len(media["audio"]) - 1
        extra = f", plus {more} more track{'s' if more != 1 else ''}" if more > 0 else ""
        lines.append(f"Sound: {chosen['name']} {chosen['channels_label']}{lossless}{extra}.")
    n_subs = len(media.get("subtitles") or [])
    if n_subs:
        lines.append(f"{n_subs} subtitle track{'s' if n_subs != 1 else ''}" + (f", {media['chapters']} chapters." if media.get("chapters") else "."))
    return {"headline": headline[0].upper() + headline[1:], "lines": lines}
