"""Which sound and subtitle tracks an encode keeps (0.3.0 options), as ffmpeg maps + args + what to expect.

audio "all"     every track kept; with add_dd a Dolby Digital track made from the main one goes first (default)
audio "main_dd" only the main track, plus a Dolby Digital copy of it first (default) unless the main track is
                already Dolby Digital, or a Dolby Digital track in the same language already exists (that one is kept)
subs  "keep"    every subtitle track;  "strip" only forced ones (they translate foreign dialogue, so never dropped)
profile "footage" (drone clips) keeps everything: -map 0, data streams and metadata included.
No ffmpeg or jobs imports here, so the estimator can use it too.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

MP4_LIKE = {".mp4", ".m4v", ".mov"}
DD_BPS = {6: 640_000, 2: 192_000}
TEXT_SUB_BPS, IMAGE_SUB_BPS = 1_000, 20_000


class StreamError(ValueError):
    pass


def main_track(audio: list[dict]) -> int | None:
    """The track Plex plays: the default, or the first non-commentary one if the default is a commentary."""
    if not audio:
        return None
    idx = next((i for i, a in enumerate(audio) if a.get("default")), 0)
    if audio[idx].get("commentary"):
        idx = next((i for i, a in enumerate(audio) if not a.get("commentary")), idx)
    return idx


def dd_layout(track: dict) -> tuple[int, str, str | None]:
    """(channels, bitrate, note) for a new Dolby Digital track."""
    ch = track.get("channels") or 2
    if ch >= 3:
        note = "7.1 sound is folded down to 5.1 by ffmpeg's standard mix (fine on TV speakers)." if ch > 6 else None
        return 6, "640k", note
    return 2, "192k", None


def disposition_args(audio: list[dict], default_index: int | None) -> list[str]:
    """Explicit flags for EVERY audio track: only `default_index` is default; forced/comment flags are kept."""
    args = []
    for i, a in enumerate(audio):
        flags = (["default"] if i == default_index else []) + (["forced"] if a.get("forced") else []) + (["comment"] if a.get("commentary") else [])
        args += [f"-disposition:a:{i}", "+".join(flags) or "0"]
    return args


@dataclass
class StreamPlan:
    maps: list[str]
    args: list[str]                    # codec/metadata/disposition args for audio + subs (+ muxer flags)
    audio_count: int
    default_audio: int | None          # the ONLY default afterwards (None: leave as the source has it)
    kept_bps: int                      # audio + subtitle bits per second in the output
    added_dd: str | None = None        # "Dolby Digital 5.1" when one is made
    made_from: int | None = None       # source audio index the new DD track comes from
    note: str | None = None
    dropped: list[str] = field(default_factory=list)


def _sub_bps(subs: list[dict]) -> int:
    return sum(IMAGE_SUB_BPS if s.get("kind") == "image" else TEXT_SUB_BPS for s in subs)


def _new_dd(track: dict) -> tuple[list[str], str, int, str | None]:
    """Args for output audio 0 = a DD encode of `track`; -> (args, label, bps, note)."""
    ch, rate, note = dd_layout(track)
    label = "Dolby Digital 5.1" if ch == 6 else "Dolby Digital 2.0"
    args = ["-c:a:0", "ac3", "-b:a:0", rate, "-ac:a:0", str(ch),
            "-metadata:s:a:0", f"language={track.get('language') or 'und'}", "-metadata:s:a:0", f"title={label}"]
    return args, label, DD_BPS[ch], note


def plan(media: dict, path: str, audio_mode: str = "all", subs_mode: str = "keep", add_dd: bool = False,
         footage: bool = False) -> StreamPlan:
    audio = media.get("audio") or []
    subs = media.get("subtitles") or []
    mp4 = Path(path).suffix.lower() in MP4_LIKE
    mux = ["-movflags", "+faststart"] if mp4 else []
    a_bps = lambda tracks: sum(int(t.get("bitrate") or 0) for t in tracks)  # noqa: E731

    if footage:  # drone clips: keep every stream as is (data = GPS/telemetry, timecode)
        return StreamPlan(maps=["-map", "0"], args=mux, audio_count=len(audio), default_audio=None,
                          kept_bps=a_bps(audio) + _sub_bps(subs))

    # ---- subtitles
    if subs_mode == "strip":
        keep_subs = [i for i, s in enumerate(subs) if s.get("forced")]
        sub_maps = [x for i in keep_subs for x in ("-map", f"0:s:{i}")]
        kept_subs = [subs[i] for i in keep_subs]
        dropped = [f"{len(subs) - len(keep_subs)} subtitle track(s)"] if len(subs) > len(keep_subs) else []
    else:
        sub_maps, kept_subs, dropped = ["-map", "0:s?"], subs, []
    extra = [] if mp4 else ["-map", "0:t?", "-map", "0:d?"]  # fonts/data can break an MP4 mux; MKV takes them

    # ---- audio
    k = main_track(audio)
    if audio_mode == "main_dd" and k is not None:
        main = audio[k]
        lang = main.get("language")
        if main.get("codec") == "ac3":
            out_audio, maps, args, added, bps = [main], ["-map", f"0:a:{k}"], [], None, a_bps([main])
            made_from, note = None, None
        else:
            j = next((i for i, a in enumerate(audio) if a.get("codec") == "ac3" and not a.get("commentary")
                      and (lang is None or a.get("language") in (lang, None))), None)
            if j is not None:  # an existing DD track: keep it (first, default) instead of making another
                out_audio, maps, args, added = [audio[j], main], ["-map", f"0:a:{j}", "-map", f"0:a:{k}"], [], None
                bps, made_from, note = a_bps([audio[j], main]), None, None
            else:
                args, added, dd_bps, note = _new_dd(main)
                out_audio, maps = [{"forced": False}, main], ["-map", f"0:a:{k}", "-map", f"0:a:{k}"]
                bps, made_from = dd_bps + a_bps([main]), k
        if len(audio) > 1:
            gone = len(audio) - (len(out_audio) - (1 if added else 0))
            if gone > 0:
                dropped.append(f"{gone} other sound track(s)")
        return StreamPlan(maps=["-map", "0:v", *maps, *sub_maps, *extra],
                          args=[*args, *disposition_args(out_audio, 0), *mux], audio_count=len(out_audio),
                          default_audio=0, kept_bps=bps + _sub_bps(kept_subs), added_dd=added, made_from=made_from,
                          note=note, dropped=dropped)

    if add_dd and k is not None:  # all tracks + a new DD made from the main one, first and default
        args, added, dd_bps, note = _new_dd(audio[k])
        return StreamPlan(maps=["-map", "0:v", "-map", f"0:a:{k}", "-map", "0:a", *sub_maps, *extra],
                          args=[*args, *disposition_args([{"forced": False}] + audio, 0), *mux],
                          audio_count=len(audio) + 1, default_audio=0, kept_bps=dd_bps + a_bps(audio) + _sub_bps(kept_subs),
                          added_dd=added, made_from=k, note=note, dropped=dropped)

    # every track as is; two "default" flags get normalized so verify doesn't reject the result
    defaults = [i for i, a in enumerate(audio) if a.get("default")]
    args, default = (disposition_args(audio, defaults[0]), defaults[0]) if len(defaults) > 1 else ([], None)
    if mp4 or subs_mode == "strip":
        maps = ["-map", "0:v", "-map", "0:a?", *sub_maps, *extra]
    else:
        maps = ["-map", "0"]
    return StreamPlan(maps=maps, args=[*args, *mux], audio_count=len(audio), default_audio=default,
                      kept_bps=a_bps(audio) + _sub_bps(kept_subs), dropped=dropped)
