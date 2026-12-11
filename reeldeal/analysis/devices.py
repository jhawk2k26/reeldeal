"""Will it play directly on a given TV + streamer, or will Plex have to convert it?

Rules of thumb for Plex on common streamers and smart-TV Plex apps. Values come from maker spec
sheets where those exist (Amazon's Fire TV developer specs), otherwise from long-running Plex
forum reports. Each player lists the keys that are guesses (user reports, not official specs) in
"guessed", and any verdict that rests on one says so. Anything nobody can vouch for is None,
which comes back as "test" - the app's test clips are how you settle it.
"""

from __future__ import annotations

import re
from typing import Any

from ..probe import plex_audio_choice

# Streamer capabilities. None = unknown (needs a test clip), True/False = known.
#   truehd:  "passthrough" (bitstreams it; your receiver/soundbar must take TrueHD)
#            "decode" (the box turns it into PCM itself: plays, but Atmos is lost) | False | None
#   dts_passthrough: hands DTS to the TV/sound system, so the TV's "Decodes DTS" setting decides
#   dts_decode: the box decodes DTS to PCM itself, so it plays whatever the TV is
#   dts_hd: the lossless DTS-HD part gets through too (False = only the lossy core)
#   dv_profiles: Dolby Vision profiles that actually show in Dolby Vision
#   dv_notes: per-profile wording when the TV and streamer both do Dolby Vision
#   rated_mbps: highest bitrate the maker's spec sheet promises (above it: worth a test)
_ROKU = {
    "hevc": True, "h264_10bit": False, "h264_4k": None, "vp9": None, "av1": None, "mpeg2": None,
    "dolby_vision": True, "dv_profiles": [5, 8], "hdr10plus": True, "hlg": True,
    "truehd": False, "dts_passthrough": True, "dts_decode": False, "dts_hd": False,
    "multichannel_aac": False, "multichannel_lossless": None,
    "dv_notes": {
        5: "Dolby Vision 5 - should show in Dolby Vision, but Plex on Roku is hit-and-miss with it. Test it.",
        8: "Dolby Vision {label} - may show in Dolby Vision, or fall back to {fallback} (Plex on Roku is hit-and-miss).",
    },
    "guessed": (),
}
PLAYERS: dict[str, dict[str, Any]] = {
    "roku_streaming_stick_4k": {**_ROKU, "label": "Roku Streaming Stick 4K"},
    "roku_express_4k": {**_ROKU, "label": "Roku Express 4K", "dolby_vision": False, "dv_profiles": []},
    # Less-verified Rokus: anything not confirmed is None, so the app says "test it" instead of guessing.
    "roku_ultra": {**_ROKU, "label": "Roku Ultra"},
    "roku_tv": {**_ROKU, "label": "Roku TV (built in)", "dolby_vision": None, "hdr10plus": None, "hlg": None,
                "dts_passthrough": None},
    # Amazon developer specs (Fire TV Stick 4K / 4K Max, 2nd gen, 2023): HEVC Main10 4K60 35 Mbps,
    # H.264 High 10 4K60, VP9 profile 2, AV1 Main, MPEG-2; HDR10, HDR10+, HLG, Dolby Vision 5/8;
    # passthrough of TrueHD (Atmos), DTS and DTS-HD "basic profile"; AAC up to 8 ch; FLAC only 2 ch.
    "fire_tv_stick_4k_2023": {
        "label": "Fire TV Stick 4K / 4K Max (2023)",
        "hevc": True, "h264_10bit": True, "h264_4k": True, "vp9": True, "av1": True, "mpeg2": True,
        "dolby_vision": True, "dv_profiles": [5, 8], "hdr10plus": True, "hlg": True,
        "truehd": "passthrough", "dts_passthrough": True, "dts_decode": False, "dts_hd": False,
        "multichannel_aac": True, "multichannel_lossless": None,
        "rated_mbps": 35,
        # DTS-HD "basic profile" isn't Master Audio; forum reports say only the DTS core gets out.
        "guessed": ("dts_hd",),
    },
    # Nvidia Shield TV / Pro (2019, Tegra X1+). Nvidia publishes no codec table for Plex, so most of
    # this is from years of consistent Plex forum reports: TrueHD/Atmos and DTS-HD MA/DTS:X
    # passthrough, Dolby Vision 5/8, no HDR10+ (plays as HDR10), no AV1.
    "nvidia_shield": {
        "label": "Nvidia Shield TV / Pro (2019)",
        "hevc": True, "h264_10bit": None, "h264_4k": True, "vp9": True, "av1": False, "mpeg2": True,
        "dolby_vision": True, "dv_profiles": [5, 8], "hdr10plus": False, "hlg": True,
        "truehd": "passthrough", "dts_passthrough": True, "dts_decode": False, "dts_hd": True,
        "multichannel_aac": True, "multichannel_lossless": True,
        "guessed": ("h264_4k", "vp9", "mpeg2", "dv_profiles", "hdr10plus", "truehd", "dts_hd",
                    "multichannel_aac", "multichannel_lossless"),
    },
    # Apple TV 4K (2nd/3rd gen). tvOS can't bitstream TrueHD or DTS: apps decode them to PCM
    # (Atmos / DTS:X lost). Plex's new tvOS player (2026.x) switches the TV into Dolby Vision but,
    # per user tests (Sep 2026), shows the HDR10 layer ("fake DV") and refuses Dolby Vision 5.
    # It doesn't use HDR10+. No AV1 hardware in either model.
    "apple_tv_4k": {
        "label": "Apple TV 4K (2nd/3rd gen)",
        "hevc": True, "h264_10bit": False, "h264_4k": True, "vp9": None, "av1": False, "mpeg2": None,
        "dolby_vision": True, "dv_profiles": [], "hdr10plus": False, "hlg": True,
        "truehd": "decode", "dts_passthrough": False, "dts_decode": True, "dts_hd": False,
        "multichannel_aac": True, "multichannel_lossless": True,
        "dv_notes": {
            5: "Dolby Vision 5 - Plex on Apple TV has been reported refusing these (\"format not supported\"). Test it; Infuse plays them.",
            8: "Dolby Vision {label} - Plex on Apple TV switches the TV to Dolby Vision but reportedly shows the {fallback} layer underneath. Still looks right.",
        },
        "guessed": ("h264_10bit", "h264_4k", "dv_profiles", "hdr10plus", "truehd", "dts_decode",
                    "multichannel_lossless"),
    },
    # Plex app built into the TV. Pick the TV's own HDR/DTS abilities in the TV settings too.
    # LG: Dolby Vision, no HDR10+ (LG doesn't do it). TV apps can't pass TrueHD (Plex converts);
    # DTS was dropped ~2020-2022 and is back on 2023+ models, so the TV's "Decodes DTS" decides.
    "lg_webos": {
        "label": "LG TV - Plex app (webOS)",
        "hevc": True, "h264_10bit": False, "h264_4k": True, "vp9": True, "av1": None, "mpeg2": True,
        "dolby_vision": True, "dv_profiles": [5, 8], "hdr10plus": False, "hlg": True,
        "truehd": False, "dts_passthrough": True, "dts_decode": False, "dts_hd": False,
        "multichannel_aac": True, "multichannel_lossless": None,
        "guessed": ("h264_10bit", "h264_4k", "vp9", "mpeg2", "dv_profiles", "multichannel_aac"),
    },
    # Samsung: no Dolby Vision at all, HDR10+ yes. Same TrueHD/DTS story as LG.
    "samsung_tizen": {
        "label": "Samsung TV - Plex app (Tizen)",
        "hevc": True, "h264_10bit": False, "h264_4k": True, "vp9": True, "av1": None, "mpeg2": True,
        "dolby_vision": False, "dv_profiles": [], "hdr10plus": True, "hlg": True,
        "truehd": False, "dts_passthrough": True, "dts_decode": False, "dts_hd": False,
        "multichannel_aac": True, "multichannel_lossless": None,
        "guessed": ("h264_10bit", "h264_4k", "vp9", "mpeg2", "multichannel_aac"),
    },
    "other": {**_ROKU, "label": "Other streamer (judged by Roku rules - unverified)",
              "dolby_vision": None, "hdr10plus": None, "hlg": None, "dts_passthrough": None},
}
GUESS = " (based on user reports, not official specs)"
TV_CAPS = ("dolby_vision", "hdr10plus", "hlg", "dts")


def validate_setups(items: list) -> list[dict[str, Any]]:
    """Clean up TV setups from the settings page. Raises ValueError with a plain-English message."""
    if not isinstance(items, list) or len(items) > 12:
        raise ValueError("Up to 12 TVs, please.")
    out, ids = [], set()
    for i, s in enumerate(items):
        if not isinstance(s, dict):
            raise ValueError("Bad TV entry.")
        name = str(s.get("name") or "").strip()[:60]
        if not name:
            raise ValueError(f"TV {i + 1} needs a name.")
        player = s.get("player")
        if player not in PLAYERS:
            raise ValueError(f"Pick a streamer for {name}.")
        sid = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:24] or f"tv{i + 1}"
        base, n = sid, 2
        while sid in ids:
            suffix = f"-{n}"
            sid, n = f"{base[:24 - len(suffix)].rstrip('-')}{suffix}", n + 1
        ids.add(sid)
        tv_in = s.get("tv") or {}
        tv = {k: (tv_in.get(k) if tv_in.get(k) in (True, False) else None) for k in TV_CAPS}
        net = s.get("network") if s.get("network") in ("wifi", "wired") else "wifi"
        given = str(s.get("id") or "")
        if re.fullmatch(r"[a-z0-9-]{1,24}", given) and given not in ids:  # keep existing ids stable
            ids.discard(sid)
            sid = given
            ids.add(sid)
        entry = {"id": sid, "name": name, "player": player, "tv": tv, "network": net}
        if s.get("dv8_ok") in (True, False):  # settled by a Dolby Vision test clip (2.8)
            entry["dv8_ok"] = s["dv8_ok"]
        out.append(entry)
    return out


# An example (the author's two rooms). New installs start with no TVs and set their own up.
EXAMPLE_SETUPS: list[dict[str, Any]] = [
    {
        "id": "vizio",
        "name": "Vizio 55\" (2021)",
        "player": "roku_streaming_stick_4k",
        "tv": {"dolby_vision": True, "hdr10plus": None, "hlg": True, "dts": None},
        "network": "wifi",
    },
    {
        "id": "samsung",
        "name": "Samsung 4K",
        "player": "roku_express_4k",
        "tv": {"dolby_vision": False, "hdr10plus": True, "hlg": True, "dts": False},
        "network": "wifi",
    },
]

ORDER = {"direct": 0, "test": 1, "audio_convert": 2, "video_convert": 3, "wrong": 4, "broken": 5}
HEADLINES = {
    "direct": "Plays directly",
    "test": "Should play - worth a quick test",
    "audio_convert": "Plays, but Plex converts the sound",
    "video_convert": "Plex has to convert the picture",
    "wrong": "Won't look right",
    "broken": "Won't play - file is broken",
}
COMPATIBLE_AUDIO = {"ac3", "eac3"}


def _worse(a: str, b: str) -> str:
    return a if ORDER[a] >= ORDER[b] else b


def _note(level: str, text: str, term: str | None = None) -> dict:
    return {"level": level, "text": text, "term": term}


def _g(player: dict, *keys: str) -> str:
    """" (based on user reports...)" when a verdict rests on a guessed capability, else ""."""
    return GUESS if any(k in player.get("guessed", ()) for k in keys) else ""


def _audio_verdict(track: dict | None, player: dict, tv: dict) -> tuple[str, str, str, str | None]:
    """-> (status, level, text, glossary term) for the track Plex will pick."""
    if track is None:
        return "direct", "warn", "No audio track at all.", None
    c, ch = track["codec"], track["channels"]
    name = f"{track['name']} {track['channels_label']}"
    label = player.get("label") or "this streamer"
    if c in COMPATIBLE_AUDIO:
        if track["atmos"]:
            return "direct", "ok", f"{name} plays directly. Atmos height channels need an Atmos soundbar; TV speakers get the regular mix.", "atmos"
        return "direct", "ok", f"{name} plays directly.", "dolby-digital" if c == "ac3" else "dolby-digital-plus"
    if c == "truehd":
        mode, g = player.get("truehd"), _g(player, "truehd")
        if mode == "passthrough":
            return "test", "info", f"{name}: the {label} passes TrueHD (and Atmos) to a receiver or soundbar over HDMI/eARC. Plays directly if yours takes TrueHD; TVs on their own can't, and then Plex converts it.{g}", "truehd"
        if mode == "decode":
            return "direct", "ok", f"{name} plays directly - the {label} turns it into plain multichannel sound, so the Atmos part is lost.{g}", "truehd"
        if mode is None:
            return "test", "info", f"{name}: TrueHD support on the {label} isn't confirmed - test it.", "truehd"
        return "audio_convert", "warn", f"{name}: the {label} can't play TrueHD, so Plex converts it on the fly and the Atmos is lost.{g}", "truehd"
    if c == "dts":
        if track["lossless"]:
            hd = (" The lossless part goes through if your receiver handles DTS-HD; otherwise you get the DTS core."
                  if player.get("dts_hd") else " Only the lossy DTS core gets through; the lossless part is skipped.")
        else:
            hd = ""
        if player.get("dts_decode"):
            return "direct", "ok", f"{name} plays directly - the {label} decodes DTS itself (DTS:X extras are lost).{_g(player, 'dts_decode')}", "dts"
        hd += _g(player, "dts_hd") if track["lossless"] else ""
        if player.get("dts_passthrough") is False:
            return "audio_convert", "warn", f"{name}: the {label} can't pass DTS along, so Plex converts it.{hd}", "dts"
        if tv.get("dts") is False:
            return "audio_convert", "warn", f"{name}: this TV can't decode DTS, so Plex converts it.{hd}", "dts"
        if tv.get("dts") is True and player.get("dts_passthrough"):
            return "direct", "ok", f"{name} goes through to the TV.{hd}", "dts"
        return "test", "info", f"{name}: depends on whether this TV decodes DTS - play a minute of it on this TV to find out.{hd}", "dts"
    if c == "aac":
        if ch <= 2:
            return "direct", "ok", f"{name} plays directly.", "aac"
        if player.get("multichannel_aac"):
            return "direct", "ok", f"{name} plays directly.{_g(player, 'multichannel_aac')}", "aac"
        if player.get("multichannel_aac") is None:
            return "test", "info", f"{name}: multichannel AAC on the {label} isn't confirmed - test it.", "aac"
        return "audio_convert", "warn", f"{name}: Plex converts multichannel AAC to Dolby Digital for the {label}.", "aac"
    if c == "mp3":
        return "direct", "ok", f"{name} plays directly.", None
    if c == "flac" or c.startswith("pcm_"):
        if ch <= 2:
            return "direct", "ok", f"{name} should play directly.", "lossless"
        if player.get("multichannel_lossless"):
            return "direct", "ok", f"{name} should play directly.{_g(player, 'multichannel_lossless')}", "lossless"
        return "test", "info", f"{name}: multichannel lossless on the {label} is hit-and-miss - test it.", "lossless"
    return "test", "info", f"{name}: unusual audio format for the {label} - Plex may convert it.", None


def check_setup(media: dict, setup: dict, players: dict | None = None) -> dict:
    players = players or PLAYERS
    player = players.get(setup["player"], {})
    tv = setup.get("tv", {})
    notes: list[dict] = []
    status = "direct"

    if not media.get("ok"):
        return {
            "setup_id": setup["id"], "setup_name": setup["name"], "player": player.get("label"),
            "status": "broken", "picture_status": "broken", "sound_status": "broken", "headline": HEADLINES["broken"],
            "picture": _note("bad", "No playable video in this file.", "broken-file"),
            "sound": _note("bad", "-", None), "notes": [],
        }

    v = media["video"]
    codec = v["codec"]

    # ---- picture: codec support
    label = player.get("label") or "this streamer"
    pic_level, pic_text, pic_term = "ok", "", None
    if codec == "hevc":
        if (v.get("bit_depth") or 8) > 10 or (v.get("chroma") not in (None, "4:2:0")):
            status = _worse(status, "video_convert")
            pic_level, pic_text = "bad", f"HEVC {v.get('bit_depth')}-bit {v.get('chroma')} is beyond what the {label} decodes - Plex converts it."
    elif codec == "h264":
        if (v.get("bit_depth") or 8) > 8:
            if player.get("h264_10bit"):
                notes.append(_note("info", f"10-bit H.264 (\"Hi10P\") - the {label} decodes it.{_g(player, 'h264_10bit')}", "bit-depth"))
            elif player.get("h264_10bit") is None:
                status = _worse(status, "test")
                notes.append(_note("info", f"10-bit H.264 (\"Hi10P\") support on the {label} isn't confirmed - test it.", "bit-depth"))
            else:
                status = _worse(status, "video_convert")
                pic_level, pic_text, pic_term = "bad", f"10-bit H.264 (\"Hi10P\") - the {label} can't decode it, so Plex converts the picture.{_g(player, 'h264_10bit')}", "bit-depth"
        elif v["resolution"] == "4K" and not player.get("h264_4k"):
            status = _worse(status, "test")
            notes.append(_note("info", f"4K in H.264 is unusual; the {label} prefers 4K in HEVC. Test it.", "h264"))
    elif codec in ("av1", "vp9"):
        if player.get(codec) is False:
            status = _worse(status, "video_convert")
            pic_level, pic_text = "bad", f"{v['name']} - the {label} can't decode it, so Plex converts the picture.{_g(player, codec)}"
        elif player.get(codec) is not True:
            status = _worse(status, "test")
            notes.append(_note("info", f"{v['name']} support on the {label} isn't confirmed - test it.", codec))
        elif _g(player, codec):
            notes.append(_note("info", f"{v['name']} should play directly on the {label}.{GUESS}", codec))
    elif codec == "mpeg2video":
        if player.get("mpeg2"):
            pic_term = "mpeg2"
            if _g(player, "mpeg2"):
                notes.append(_note("info", f"MPEG-2 (DVD-era codec) should play directly on the {label}.{GUESS}", "mpeg2"))
        else:
            status = _worse(status, "video_convert")
            pic_level, pic_text, pic_term = "warn", "MPEG-2 (DVD-era codec) - Plex will most likely convert it.", "mpeg2"
    else:
        status = _worse(status, "video_convert")
        pic_level, pic_text = "bad", f"{v['name']} isn't something the {label} decodes - Plex converts it."

    if v.get("fps") and v["fps"] > 61:
        status = _worse(status, "video_convert")
        notes.append(_note("warn", f"{v['fps']:g} fps is above what the {label} plays - Plex converts it.", "frame-rate"))
    if v.get("interlaced"):
        notes.append(_note("warn", "Interlaced video (old TV/DVD style) - may show comb lines on motion.", "interlaced"))
    rated = player.get("rated_mbps")
    if rated and (v.get("bitrate") or 0) / 1e6 > rated:
        status = _worse(status, "test")
        notes.append(_note("info", f"Video averages {v['bitrate'] / 1e6:.0f} Mbps, above the {rated} Mbps the {label}'s spec sheet promises. It often copes anyway - test it.", None))

    # ---- picture: HDR handling
    dv = v.get("dolby_vision")
    shows_dv = bool(tv.get("dolby_vision")) and bool(player.get("dolby_vision"))
    hdr10p = "HDR10+" if (v.get("hdr10plus") and player.get("hdr10plus") and tv.get("hdr10plus")) else None
    dv_notes = player.get("dv_notes") or {}
    hdr_text = ""
    if dv:
        p = dv["profile"]
        fallback = dv.get("fallback") or "HDR10"
        if p == 5:
            if shows_dv and (5 in player.get("dv_profiles", []) or 5 in dv_notes):
                status = _worse(status, "test")
                hdr_text = dv_notes.get(5, "Dolby Vision 5 - should show in Dolby Vision. Test it.") + _g(player, "dv_profiles")
                hdr_level = "info"
            elif tv.get("dolby_vision") is False or player.get("dolby_vision") is False or (shows_dv and 5 not in player.get("dv_profiles", []) and 5 not in dv_notes):
                status = _worse(status, "wrong")
                hdr_text, hdr_level = f"Dolby Vision 5 has no HDR10 backup layer, and this TV/{label} can't do Dolby Vision - expect purple/green, washed-out colors.", "bad"
            else:
                status = _worse(status, "test")
                hdr_text, hdr_level = f"Dolby Vision 5 has no HDR10 backup layer - depends on whether this TV/{label} supports Dolby Vision. Test it.", "info"
        elif p == 7:
            hdr_text, hdr_level = f"Dolby Vision 7 (disc rip) isn't supported by the {label} - you get the HDR10 picture underneath, which still looks great.", "info"
        elif p == 8:
            if shows_dv and setup.get("dv8_ok") is False:
                hdr_text, hdr_level = f"Your test clip showed no Dolby Vision on this TV, so it plays the {fallback} layer.", "ok"
            elif shows_dv and setup.get("dv8_ok") is True:
                hdr_text, hdr_level = f"Dolby Vision {dv['label']} - shows in Dolby Vision (your test clip confirmed it).", "ok"
            elif shows_dv:
                if 8 in dv_notes:
                    hdr_text, hdr_level = dv_notes[8].format(label=dv["label"], fallback=fallback) + _g(player, "dv_profiles"), "info"
                else:
                    hdr_text, hdr_level = f"Dolby Vision {dv['label']} - shows in Dolby Vision.{_g(player, 'dv_profiles')}", "ok"
            else:
                extra = " with HDR10+" if hdr10p else ""
                hdr_text, hdr_level = f"Shows the {fallback} layer{extra} (this TV doesn't do Dolby Vision).", "ok"
        else:
            status = _worse(status, "test")
            hdr_text, hdr_level = f"Unusual Dolby Vision profile {dv['label']} - test it.", "info"
        pic_term = pic_term or (f"dv-profile-{p}" if p in (5, 7, 8) else "dolby-vision")
    elif v["hdr_base"] == "HDR10":
        hdr_text, hdr_level = ("HDR10+" if hdr10p else "HDR10") + " picture.", "ok"
        pic_term = pic_term or ("hdr10plus" if hdr10p else "hdr10")
        if v.get("hdr10plus") and not hdr10p:
            why = f"the {label} doesn't pass HDR10+{_g(player, 'hdr10plus')}" if player.get("hdr10plus") is False else "this TV may not use it"
            notes.append(_note("info", f"Has HDR10+ info, but {why} - plain HDR10 still looks right.", "hdr10plus"))
    elif v["hdr_base"] == "PQ":
        hdr_text, hdr_level = "Flagged as HDR, but it's 8-bit with no HDR10 info - likely converted from SDR. Expect banding in skies and shadows.", "warn"
        pic_term = pic_term or "fake-hdr"
    elif v["hdr_base"] == "HLG":
        if player.get("hlg") is False:
            hdr_text, hdr_level = f"HLG HDR picture - the {label} can't show HLG, so it plays as SDR.", "warn"
        elif tv.get("hlg") is False:
            hdr_text, hdr_level = "HLG HDR picture - this TV doesn't do HLG, so it plays as SDR.", "warn"
        elif player.get("hlg") is None or tv.get("hlg") is None:
            status = _worse(status, "test")
            hdr_text, hdr_level = f"HLG HDR picture - HLG support on this TV/{label} isn't confirmed. Test it.", "info"
        else:
            hdr_text, hdr_level = "HLG HDR picture.", "ok"
        pic_term = pic_term or "hlg"
    else:
        hdr_text, hdr_level = "SDR picture.", "ok"
        pic_term = pic_term or "sdr"
    if not pic_text:
        pic_text = f"{v['resolution']} {v['name']}. {hdr_text}"
        pic_level = hdr_level
    else:
        pic_text = f"{pic_text} {hdr_text}"
        pic_level = "bad" if pic_level == "bad" or hdr_level == "bad" else pic_level

    # ---- sound: the track Plex will pick, plus a free fix if a better one is already in the file
    pic_status = status
    chosen = plex_audio_choice(media)
    a_status, a_level, a_text, a_term = _audio_verdict(chosen, player, tv)
    status = _worse(status, a_status)
    if chosen is not None and a_status in ("audio_convert", "test"):
        lang = chosen.get("language")
        better = [
            a for a in media["audio"]
            if a is not chosen and a["codec"] in COMPATIBLE_AUDIO and not a["commentary"]
            and (lang is None or a.get("language") in (lang, None))
        ]
        if better:
            b = max(better, key=lambda a: (a["channels"], a["atmos"], a["bitrate"] or 0))
            note = _note("good", f"Free fix: track {b['n']} ({b['name']} {b['channels_label']}) is already in the file. Making it the default lets Plex play it directly - a quick remux, no quality loss.", "default-track")
            note["track_index"] = b["n"] - 1  # 0-based audio track, for the free-fix job
            notes.append(note)
    if sum(1 for a in media["audio"] if a["default"]) > 1:
        notes.append(_note("info", "More than one audio track is marked \"default\" - Plex picks the first.", "default-track"))

    # ---- subtitles + container + bitrate
    image_subs = [s for s in media["subtitles"] if s["kind"] == "image"]
    if image_subs:
        notes.append(_note("info", f"{len(image_subs)} picture-based subtitle track(s) (PGS/VobSub). Turning one on can force Plex to convert the video to burn it in.", "pgs"))
    if media["container"] in ("AVI", "WMV/ASF", "FLV", "MPEG-PS"):
        notes.append(_note("info", f"{media['container']} container - Plex repackages it on the fly (light work, no quality loss).", "container"))
    mbps = (media.get("bitrate") or 0) / 1e6
    if setup.get("network") == "wifi":
        if mbps > 60:
            notes.append(_note("warn", f"Averages {mbps:.0f} Mbps (peaks go higher) - likely to buffer over Wi-Fi.", "wifi-buffering"))
        elif mbps > 40:
            notes.append(_note("info", f"Averages {mbps:.0f} Mbps - may buffer if the Wi-Fi is weak.", "wifi-buffering"))

    return {
        "setup_id": setup["id"],
        "setup_name": setup["name"],
        "player": player.get("label"),
        "status": status,
        "picture_status": pic_status,
        "sound_status": a_status,
        "headline": HEADLINES[status],
        "picture": _note(pic_level, pic_text, pic_term),
        "sound": _note(a_level, a_text, a_term),
        "notes": notes,
    }


def check_all(media: dict, setups: list[dict] | None = None) -> list[dict]:
    return [check_setup(media, s) for s in (EXAMPLE_SETUPS if setups is None else setups)]
