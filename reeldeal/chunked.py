"""Resume v2: a shrink encodes its picture in keyframe-aligned chunks, so a crash costs one chunk, not the movie.

How it works:
  1. The main picture is encoded by ONE ffmpeg run that writes c00000.mkv, c00001.mkv, ... through the segment
     muxer. A key frame is forced (as an IDR, so every chunk decodes on its own) every CHUNK_SEC seconds, and
     the segment muxer cuts exactly there. Sound and subtitles are not touched in this step.
  2. If that run dies (ffmpeg crash, NAS drop, app closed, reboot), every chunk except the newest is finished:
     the segment muxer only starts chunk N+1 after closing chunk N. The next attempt drops the newest chunk,
     seeks the source to its start (frame-accurate: ffmpeg decodes from the previous key frame and throws the
     extra frames away) and carries on writing from that chunk number.
  3. When every chunk is there, one stream-copy run joins them (concat demuxer) and adds the source's sound,
     subtitles, chapters and tags. That file then goes through the normal verify + safe swap.
Chunks live in the job's work folder, which is kept when a shrink fails so Retry can pick up where it left off.
A manifest records the source and the exact encoder settings; if either changed, the old chunks are thrown away.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from . import tools

CHUNK_SEC = 300.0      # 5 minutes of video: the most a crash can cost
CHUNK_PATTERN = "c%05d.mkv"
ENCODE_SPAN = 0.93     # share of the progress bar for the chunk encode; the join gets the rest


@dataclass
class Chunked:
    src: str                         # the original video
    v_index: int                     # which video stream is the main picture (0-based among video streams)
    video_args: list[str]            # encoder args for that one stream: -c:v ..., quality, pix_fmt, colour tags
    out: Path                        # the joined file (then verified + swapped by the Plan's finish)
    duration: float                  # seconds of video
    mux_maps: list[str] = field(default_factory=list)   # maps for input 1 (the source), main picture excluded
    mux_args: list[str] = field(default_factory=list)   # audio/subtitle codec, dispositions, tags for the join
    vf: str | None = None            # optional filter (a 1080p cap, say)
    bsf: list[str] = field(default_factory=list)        # e.g. ["-bsf:v", "dovi_rpu=strip=1"]
    video_offset: float = 0.0        # source picture start minus file start (A/V sync is restored at the join)
    chunk_sec: float = CHUNK_SEC
    source_id: dict = field(default_factory=dict)       # size/mtime of the source: a changed file restarts
    max_bytes: int | None = None     # stop early once the finished chunks say the picture alone will be this big


def chunk_dir(work: Path) -> Path:
    return work / "chunks"


def _key(spec: Chunked) -> str:
    blob = json.dumps({"src": spec.src, "id": spec.source_id, "v": spec.video_args, "vf": spec.vf, "bsf": spec.bsf,
                       "chunk": spec.chunk_sec, "vi": spec.v_index}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _forced_idr(video_args: list[str]) -> list[str]:
    """NVENC and x265 make forced key frames plain I-frames unless told otherwise; a chunk must start with an IDR."""
    enc = video_args[video_args.index("-c:v") + 1] if "-c:v" in video_args else ""
    return ["-forced-idr", "1"] if enc.endswith("_nvenc") or enc == "libx265" else []


def read_manifest(d: Path) -> dict:
    try:
        return json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_manifest(d: Path, data: dict) -> None:
    tmp = d / "manifest.tmp"
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(d / "manifest.json")


def chunk_files(d: Path) -> list[Path]:
    return sorted(p for p in d.glob("c[0-9][0-9][0-9][0-9][0-9].mkv"))


def _chunk_ok(path: Path) -> bool:
    raw, err = tools.ffprobe(str(path), timeout=30)
    if not raw or err:
        return False
    try:
        return float((raw.get("format") or {}).get("duration") or 0) > 0
    except (TypeError, ValueError):
        return False


def prepare(spec: Chunked, work: Path) -> tuple[int, bool]:
    """Sort out what earlier attempts left. Returns (first chunk number to encode, all chunks already done?)."""
    d = chunk_dir(work)
    d.mkdir(parents=True, exist_ok=True)
    m = read_manifest(d)
    if m.get("key") != _key(spec):  # different file or different settings: old chunks are useless
        for p in d.iterdir():
            p.unlink(missing_ok=True) if p.is_file() else shutil.rmtree(p, ignore_errors=True)
        write_manifest(d, {"key": _key(spec), "complete": False})
        return 0, False
    files = chunk_files(d)
    if m.get("complete") and files:
        return len(files), True
    if not files:
        return 0, False
    # The newest chunk may be half-written; the one before it is closed, unless the disk lost it in a power cut.
    files[-1].unlink(missing_ok=True)
    files = files[:-1]
    while files and not _chunk_ok(files[-1]):
        files[-1].unlink(missing_ok=True)
        files = files[:-1]
    # Chunks must be contiguous from 0; anything after a gap is redone.
    n = 0
    for p in files:
        if p.name != CHUNK_PATTERN % n:
            break
        n += 1
    for p in files[n:]:
        p.unlink(missing_ok=True)
    return n, False


MIN_CHUNKS_TO_JUDGE = 2


def projected_bytes(d: Path, spec: Chunked) -> int | None:
    """The whole picture's size, extrapolated from the finished chunks (the newest may still be growing)."""
    done = chunk_files(d)[:-1]
    if len(done) < MIN_CHUNKS_TO_JUDGE or not spec.duration:
        return None
    try:
        got = sum(p.stat().st_size for p in done)
    except OSError:
        return None
    return int(got / (len(done) * spec.chunk_sec) * spec.duration)


def encode_cmd(ffmpeg: str, spec: Chunked, work: Path, first: int) -> list[str]:
    start = first * spec.chunk_sec
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", tools.long_path(spec.src), "-map", f"0:v:{spec.v_index}", "-an", "-sn", "-dn",
            "-map_metadata", "-1", "-map_chapters", "-1", *spec.video_args]
    if spec.vf:
        cmd += ["-vf", spec.vf]
    # passthrough: one output frame per source frame. The default (cfr for this muxer) can duplicate a frame at
    # a chunk's end because of the source container's rounded timestamps, and VFR drone footage would be resampled.
    cmd += [*spec.bsf, *_forced_idr(spec.video_args), "-fps_mode", "passthrough",
            "-force_key_frames", f"expr:gte(t,n_forced*{spec.chunk_sec:g})",
            "-f", "segment", "-segment_time", f"{spec.chunk_sec:g}", "-segment_format", "matroska",
            "-reset_timestamps", "1", "-segment_start_number", str(first),
            str(chunk_dir(work) / CHUNK_PATTERN)]
    return cmd


def join_cmd(ffmpeg: str, spec: Chunked, work: Path) -> list[str]:
    d = chunk_dir(work)
    lst = d / "list.txt"
    # FFmpeg treats '#' in the playlist directory as a URL fragment for relative entries.
    entries = []
    for path in chunk_files(d):
        name = path.name
        if "#" in str(d.absolute()):
            name = "file:" + path.absolute().as_posix().replace("'", r"'\''")
        entries.append(f"file '{name}'\n")
    lst.write_text("".join(entries), encoding="utf-8")
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-f", "concat", "-safe", "0"]
    if abs(spec.video_offset) > 0.001:
        cmd += ["-itsoffset", f"{spec.video_offset:.3f}"]
    cmd += ["-i", str(lst), "-i", tools.long_path(spec.src), "-map", "0:v:0", *spec.mux_maps,
            "-map_metadata", "1", "-map_chapters", "1", "-map_metadata:s:v:0", f"1:s:v:{spec.v_index}",
            "-c", "copy", *spec.mux_args, str(spec.out)]
    return cmd


def run(ctx, spec: Chunked, tail: deque) -> int:
    """Encode what's missing, then join. Returns ffmpeg's exit code (0 = the joined file is ready)."""
    runner = ctx.runner
    ffmpeg = tools.find_tool("ffmpeg") or "ffmpeg"
    first, complete = prepare(spec, ctx.work)
    total = max(1, int(-(-spec.duration // spec.chunk_sec))) if spec.duration else None
    jid = ctx.job["id"]

    last = [-1]
    grew: list[int] = []

    def note(done: int) -> None:
        if done != last[0]:
            last[0] = done
            runner._update(jid, resume={"chunks_done": done, "chunks_total": total, "seconds_done": done * spec.chunk_sec})
            if spec.max_bytes and not grew:  # already-efficient source: don't spend hours making it bigger
                proj = projected_bytes(chunk_dir(ctx.work), spec)
                if proj is not None and proj >= spec.max_bytes:
                    grew.append(proj)
                    from .jobs import kill_tree
                    run_ = runner._running.get(jid)
                    if run_ is not None and run_.proc is not None:
                        kill_tree(run_.proc)

    stopping = False

    def progress(t):
        nonlocal stopping
        done = min(total, int((start + t) // spec.chunk_sec)) if total else first
        if done <= last[0] or stopping:
            return
        note(done)
        if not grew and runner.should_pause(jid):
            from .jobs import kill_tree
            proc = runner._running[jid].proc
            if proc is not None and proc.poll() is None:
                stopping = True
                kill_tree(proc)

    def check_grew() -> None:
        if grew:
            from .analysis.summary import gb
            from .jobs import JobError
            raise JobError(f"Stopped early: at this quality the new picture alone would be about {gb(grew[0])}, "
                           f"no smaller than the {gb(spec.max_bytes)} original. The original was not touched.",
                           discard_work=True)

    note(first)
    if not complete:
        check_grew()  # chunks kept from an earlier run may already say so
        ctx.set_stage(f"encoding (resumed at chunk {first + 1} of {total})" if first else "encoding")
        start = first * spec.chunk_sec
        rc = runner._run_ffmpeg(ctx, encode_cmd(ffmpeg, spec, ctx.work, first), tail, duration=spec.duration,
                                t_offset=start, span=ENCODE_SPAN,
                                on_progress=progress)
        if stopping and rc != 0:
            from .jobs import Paused
            raise Paused
        check_grew()
        if rc != 0:
            return rc
        d = chunk_dir(ctx.work)
        write_manifest(d, {**read_manifest(d), "complete": True})
        note(len(chunk_files(d)))
        check_grew()  # a fast encode can finish between progress updates
    if ctx.cancelled.is_set():
        return -1
    with runner._cond:
        if runner.should_pause(jid):
            from .jobs import Paused
            raise Paused
        ctx.set_stage("joining chunks")
    return runner._run_ffmpeg(ctx, join_cmd(ffmpeg, spec, ctx.work), tail, duration=spec.duration,
                              base=ENCODE_SPAN, span=1 - ENCODE_SPAN)
