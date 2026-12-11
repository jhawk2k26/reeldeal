"""Everything we conclude about one file, from its normalized probe + parsed name."""

from __future__ import annotations

from . import devices, estimate, health, summary


def analyze(media: dict, name: dict, setups: list[dict] | None = None, sample: dict | None = None) -> dict:
    checks = devices.check_all(media, setups)
    flags = health.check(media, name)
    est = estimate.estimate(media, checks, flags, sample)
    return {
        "summary": summary.summarize(media, name),
        "playback": checks,
        "flags": flags,
        "estimate": est,
        "attention": _attention(checks, flags, est),
    }


def _attention(checks: list[dict], flags: list[dict], est: dict) -> list[str]:
    """Short tags for filtering: what (if anything) about this file needs a human."""
    tags = []
    if est["verdict"] == "broken":
        return ["broken"]
    statuses = {c["status"] for c in checks}
    if "wrong" in statuses:
        tags.append("wrong-colors")
    if "video_convert" in statuses:
        tags.append("video-convert")
    if any(c["sound_status"] == "audio_convert" for c in checks):
        tags.append("audio-convert")
    if any(f["id"].startswith("fib-") and f["id"] != "fib-codec" for f in flags):  # a wrong codec tag is harmless
        tags.append("filename-fib")
    if any(f["id"] == "no-episode-number" for f in flags):
        tags.append("plex-naming")
    if any(f["id"] == "fake-hdr" for f in flags):
        tags.append("fake-hdr")
    if any(fx["id"] == "default-track" for fx in est["fixes"]):
        tags.append("free-fix")
    if est["verdict"] in ("shrink", "shrink_fix"):
        tags.append("shrinkable")
    if est.get("sample_candidate"):
        tags.append("sample-candidate")  # for "Sample all candidates" (bulk job by tag)
    return tags
