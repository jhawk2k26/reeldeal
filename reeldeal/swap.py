"""The safe swap (Phase 2.3): the ONLY code that touches an original video.

    1. the action wrote its output into the job's work folder (local SSD)
    2. verify it: duration, stream counts, codec/resolution, HDR tags, one default audio track, decode test
    3. copy it next to the original as <stem>.reeldeal-tmp<ext>; check size + SHA-256 against the local copy
    4. move the original to <source root>\\.reeldeal-quarantine\\<same relative path>   (a rename: instant)
    5. rename the tmp file to the original's name
    6. return the undo record; the runner stores it
    7. rescan that one file;  8. the runner deletes the work folder

Steps 2-3 run in the job's "verifying" state, so they can still be cancelled (the tmp copy is removed).
Steps 4-5 are the "swapping" state: two renames on the same drive, seconds at most.
Nothing in quarantine is ever deleted automatically.
"""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass
from pathlib import Path

from . import tools
from .jobs import Ctx, JobError
from .probe import normalize

CHUNK = 8 * 1024 * 1024
DURATION_SLACK = 0.5
FULL_DECODE_MAX_SEC = 30 * 60  # longer files get a 120 s decode test at 20/50/80%
PLEXIGNORE = ".plexignore"


# ---------------------------------------------------------------- verify
@dataclass
class Expect:
    """What the output must look like. None means 'same as the source'."""
    audio_count: int | None = None
    video_codec: str | None = None
    width: int | None = None
    height: int | None = None
    default_audio: int | None = None  # 0-based audio track that must be the ONLY default
    hdr10: bool | None = None         # None: required if the source's base layer is HDR10
    no_dolby_vision: bool = False     # a re-encode must not claim Dolby Vision it no longer has
    smaller_than: int | None = None   # a shrink that comes out bigger isn't worth swapping
    decode_test: bool = True


def stream_counts(raw: dict) -> dict:
    out = {"video": 0, "audio": 0, "subtitle": 0}
    for s in raw.get("streams") or []:
        t = s.get("codec_type")
        if t in out:
            out[t] += 1
    return out


def probe_output(path: Path, timeout: float = 120) -> tuple[dict, dict]:
    raw, err = tools.ffprobe(str(path), timeout=timeout)
    if raw is None or err:
        raise JobError(f"Verify failed: couldn't read the new file ({err or 'no output'}).", discard_work=True)
    frame = None
    if any(s.get("codec_type") == "video" and s.get("color_transfer") in ("smpte2084", "arib-std-b67") for s in raw.get("streams") or []):
        frame = tools.ffprobe_first_frame(str(path), timeout=60)
    return raw, normalize(raw, frame, size=path.stat().st_size)


def check_output(src_raw: dict, src: dict, out_raw: dict, out: dict, expect: Expect) -> list[str]:
    """Every problem with the output, in plain English. Empty list = good to swap."""
    problems = []
    sd, od = src.get("duration") or 0, out.get("duration") or 0
    if abs(sd - od) > DURATION_SLACK:
        problems.append(f"length is {od:.1f} s but the original is {sd:.1f} s")
    sc, oc = stream_counts(src_raw), stream_counts(out_raw)
    want_audio = sc["audio"] if expect.audio_count is None else expect.audio_count
    if oc["video"] != sc["video"]:
        problems.append(f"{oc['video']} video stream(s), expected {sc['video']}")
    if oc["audio"] != want_audio:
        problems.append(f"{oc['audio']} audio track(s), expected {want_audio}")
    if oc["subtitle"] != sc["subtitle"]:
        problems.append(f"{oc['subtitle']} subtitle track(s), expected {sc['subtitle']}")

    sv, ov = src.get("video") or {}, out.get("video") or {}
    if not ov:
        problems.append("no video in the new file")
    else:
        want_codec = expect.video_codec or sv.get("codec")
        if ov.get("codec") != want_codec:
            problems.append(f"video is {ov.get('codec')}, expected {want_codec}")
        want_w, want_h = expect.width or sv.get("width"), expect.height or sv.get("height")
        if (ov.get("width"), ov.get("height")) != (want_w, want_h):
            problems.append(f"picture is {ov.get('width')}x{ov.get('height')}, expected {want_w}x{want_h}")
        need_hdr = (sv.get("hdr_base") == "HDR10") if expect.hdr10 is None else expect.hdr10
        if need_hdr:
            if ov.get("color_transfer") != "smpte2084":
                problems.append(f"HDR lost: transfer is '{ov.get('color_transfer')}', expected smpte2084 (PQ)")
            if ov.get("color_primaries") != "bt2020":
                problems.append(f"HDR lost: colors are '{ov.get('color_primaries')}', expected bt2020")
            if (ov.get("bit_depth") or 0) < 10:
                problems.append(f"HDR needs 10-bit, the new file is {ov.get('bit_depth')}-bit")
            if sv.get("mastering") and not ov.get("mastering"):
                problems.append("HDR mastering-display info is missing")
            if sv.get("content_light") and not ov.get("content_light"):
                problems.append("HDR brightness info (MaxCLL/MaxFALL) is missing")

        if expect.no_dolby_vision and ov.get("dolby_vision"):
            problems.append("the new file still claims Dolby Vision, but the re-encode dropped it (players would misbehave)")
    if expect.smaller_than and (out.get("size") or 0) >= expect.smaller_than:
        problems.append("the shrunk file isn't smaller than the original")

    audio = out.get("audio") or []
    defaults = [i for i, a in enumerate(audio) if a.get("default")]
    if expect.default_audio is not None:
        if defaults != [expect.default_audio]:
            got = ", ".join(str(i + 1) for i in defaults) or "none"
            problems.append(f"default audio should be only track {expect.default_audio + 1}; it's {got}")
    elif len(defaults) > 1:
        problems.append(f"{len(defaults)} audio tracks are marked default; Plex would pick one at random")
    return problems


def decode_points(duration: float) -> list[tuple[float | None, float | None]]:
    """(start, length) pairs for the decode test. (None, None) = the whole file."""
    if not duration or duration <= FULL_DECODE_MAX_SEC:
        return [(None, None)]
    return [(round(duration * f, 1), 120.0) for f in (0.2, 0.5, 0.8)]


def decode_test(ctx: Ctx, path: Path, duration: float, v_index: int = 0) -> None:
    ffmpeg = tools.find_tool("ffmpeg")
    if not ffmpeg:
        raise JobError("ffmpeg not found")
    for start, length in decode_points(duration):
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error"]
        if start is not None:
            cmd += ["-ss", str(start), "-t", str(length)]
        cmd += ["-i", tools.long_path(str(path)), "-map", f"0:v:{v_index}", "-f", "null", "-"]
        rc, err = ctx.runner.run_child(ctx, cmd, timeout=max(600.0, (length or duration or 0) * 2))
        if ctx.cancelled.is_set():
            return
        if rc != 0 or err.strip():
            where = f" at {start:.0f} s" if start is not None else ""
            first = (err.strip().splitlines() or [f"exit code {rc}"])[0]
            raise JobError(f"Verify failed: the new file doesn't decode cleanly{where}: {first}"[:400], discard_work=True)


def verify(ctx: Ctx, out_path: Path, expect: Expect) -> dict:
    """Step 2. Raises JobError listing every problem; returns the output's normalized media."""
    src_raw = (ctx.file or {}).get("raw") or {}
    src = (ctx.file or {}).get("media") or {}
    out_raw, out = probe_output(out_path)
    problems = check_output(src_raw, src, out_raw, out, expect)
    if problems:
        raise JobError("Verify failed, the original was not touched: " + "; ".join(problems) + ".", discard_work=True)
    if expect.decode_test:
        v_index = (out.get("video") or {}).get("v_index") or 0
        decode_test(ctx, out_path, out.get("duration") or 0, v_index=v_index)
    return out


# ---------------------------------------------------------------- copy + swap
def sha256_file(path: Path, cancelled=None) -> str:
    h = hashlib.sha256()
    with open(tools.long_path(str(path)), "rb") as f:
        while chunk := f.read(CHUNK):
            if cancelled is not None and cancelled.is_set():
                raise JobError("cancelled")
            h.update(chunk)
    return h.hexdigest()


def copy_hashed(src: Path, dst: Path, cancelled=None) -> str:
    """Copy src -> dst, hashing what was read. Returns the SHA-256 of src."""
    h = hashlib.sha256()
    with open(tools.long_path(str(src)), "rb") as fi, open(tools.long_path(str(dst)), "xb") as fo:
        while chunk := fi.read(CHUNK):
            if cancelled is not None and cancelled.is_set():
                raise JobError("cancelled")
            h.update(chunk)
            fo.write(chunk)
        fo.flush()
        os.fsync(fo.fileno())
        created = os.fstat(fo.fileno())
    if not created.st_ino or not os.path.samestat(created, dst.lstat()):
        raise JobError("The copied file changed. Review both copies.", 409)
    return h.hexdigest()


def snapshot(path):
    """Detect replacement, edits or disconnects while the other file is being hashed."""
    import stat
    st = Path(path).lstat()
    if not stat.S_ISREG(st.st_mode) or not st.st_size:
        raise JobError("Cannot verify a nonregular or empty file.", 409)
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def check_snapshot(path, expected):
    if snapshot(path) != expected:
        raise JobError("A file changed during verification. Review both copies.", 409)


def fingerprint(path: Path, cancelled=None) -> dict:
    """Require a stable, complete original, including bytes outside the old edge samples."""
    if path.is_symlink() or not path.is_file():
        raise JobError("Cannot identify a regular original file.", 409)
    st = path.stat()
    digest = sha256_file(path, cancelled)
    end = path.stat()
    if not st.st_size or (st.st_size, st.st_mtime_ns, st.st_ino) != (end.st_size, end.st_mtime_ns, end.st_ino):
        raise JobError("The original changed during verification.", 409)
    return {"size": st.st_size, "mtime": st.st_mtime, "sha256": digest}


def tmp_path_for(original: Path) -> Path:
    return original.with_name(f"{original.stem}.reeldeal-tmp{original.suffix}")


def unique(path: Path) -> Path:
    if not path.exists():
        return path
    for n in range(2, 1000):
        p = path.with_name(f"{path.stem} ({n}){path.suffix}")
        if not p.exists():
            return p
    raise JobError(f"Too many copies of {path.name} in quarantine already.")


def quarantine_root(source_root: str, name: str) -> Path:
    q = Path(source_root) / name
    if Path(name).name != name or name in ("", ".", "..") or q.resolve() != Path(source_root).resolve() / name:
        raise JobError("Check the quarantine folder. It must be directly inside the source.", 409)
    q.mkdir(parents=True, exist_ok=True)
    marker = q / PLEXIGNORE
    if not marker.exists():
        marker.write_text("*\n", encoding="utf-8")  # Plex: ignore everything in here
    return q


def quarantine_path(original: Path, source_root: str, name: str) -> Path:
    root = Path(source_root)
    try:
        rel = original.relative_to(root)
    except ValueError:
        raise JobError("The original is outside its source.", 409) from None
    folder = quarantine_root(source_root, name)
    if ".." in rel.parts or (folder / rel).resolve() != folder.resolve() / rel:
        raise JobError("Check the quarantine path for redirected folders.", 409)
    return unique(folder / rel)


def stage_copy(ctx: Ctx, out_path: Path, original: Path) -> dict:
    """Step 3: put the verified output next to the original as .reeldeal-tmp, byte-checked."""
    tmp = tmp_path_for(original)
    if os.path.lexists(tmp):
        raise JobError("A staging file already exists. Review it before retrying.", 409)
    local_sha = copy_hashed(out_path, tmp, ctx.cancelled)
    stamp = snapshot(tmp)
    # Leave ambiguous or partial copies for review. Never unlink a path after
    # a failed verification just because it has the expected staging name.
    if tmp.stat().st_size != out_path.stat().st_size or sha256_file(tmp, ctx.cancelled) != local_sha:
        raise JobError("Cannot verify the staged copy. Review it before retrying.", 409)
    check_snapshot(tmp, stamp)
    return {"tmp": tmp, "stamp": stamp, "sha256": local_sha, "size": out_path.stat().st_size}


def swap_in(original: Path, tmp: Path, source_root: str, quarantine_name: str,
            q: Path | None = None, before: dict | None = None, staged_stamp=None) -> dict:
    """Steps 4-5: two renames. If the second fails, the first is put back."""
    before = before or fingerprint(original)
    if q is None:
        q = quarantine_path(original, source_root, quarantine_name)
        q.parent.mkdir(parents=True, exist_ok=True)
    staged_stamp = staged_stamp or snapshot(tmp)
    check_snapshot(tmp, staged_stamp)
    try:
        os.rename(original, q)
    except OSError as e:
        check_snapshot(tmp, staged_stamp)
        tmp.unlink()
        raise JobError(f"Couldn't move the original into quarantine ({e}); the original was not touched.", retryable=True) from e
    try:
        check_snapshot(tmp, staged_stamp)
        os.rename(tmp, original)
    except (OSError, JobError) as e:
        try:
            os.rename(q, original)  # put it back exactly where it was
        except OSError as re_err:
            raise JobError(f"Couldn't put the new file in place ({e}) AND couldn't restore the original ({re_err}). "
                           f"Your untouched original is safe in quarantine at: {q}") from e
        check_snapshot(tmp, staged_stamp)
        tmp.unlink()
        raise JobError(f"Couldn't put the new file in place ({e}); the original is back where it was.", retryable=True) from e
    return {"quarantine": str(q), "original_fingerprint": before}


def safe_swap(ctx: Ctx, out_path: Path, expect: Expect) -> dict:
    """The whole thing, for an action's Plan.finish. Returns {"result": ..., "undo": ...}."""
    file = ctx.file or {}
    original = Path(file["path"])
    ctx.set_state("verifying")
    out_media = verify(ctx, out_path, expect)
    if ctx.cancelled.is_set():
        return {}
    # The original must still be the file we planned from (the job may have waited in the queue).
    from .safety import check_unchanged
    check_unchanged(file)
    qname = (ctx.settings.data.get("jobs") or {}).get("quarantine_name") or ".reeldeal-quarantine"
    q = quarantine_path(original, file["root"], qname)
    q.parent.mkdir(parents=True, exist_ok=True)  # fail before staging or recording a swap
    staged = stage_copy(ctx, out_path, original)
    if ctx.cancelled.is_set():
        check_snapshot(staged["tmp"], staged["stamp"])
        staged["tmp"].unlink(missing_ok=True)
        return {}
    original_stamp = snapshot(original)
    try:
        before = fingerprint(original, ctx.cancelled)
    except (JobError, OSError):
        check_snapshot(staged["tmp"], staged["stamp"])
        staged["tmp"].unlink(missing_ok=True)
        raise
    check_snapshot(staged["tmp"], staged["stamp"])
    if before != ctx.source_identity:
        staged["tmp"].unlink(missing_ok=True)
        raise JobError("The original changed during processing. Rescan first.", 409)
    journal = {"original": str(original), "tmp": str(staged["tmp"]), "quarantine": str(q), "new_sha256": staged["sha256"],
               "new_size": staged["size"], "original_fingerprint": before, "time": time.time()}
    with ctx.runner._cond:
        if ctx.cancelled.is_set():
            check_snapshot(staged["tmp"], staged["stamp"])
            staged["tmp"].unlink(missing_ok=True)
            return {}
        ctx.runner._update(ctx.job["id"], journal=journal, state="swapping", stage=None)
    check_snapshot(staged["tmp"], staged["stamp"])
    check_snapshot(original, original_stamp)
    try:
        moved = swap_in(original, staged["tmp"], file["root"], qname, q=q, before=before, staged_stamp=staged["stamp"])
    except JobError:
        # A verified rollback is a normal failed attempt. Preserve the journal on any doubt.
        if not os.path.lexists(q) and fingerprint(original) == before:
            ctx.runner._update(ctx.job["id"], journal=None, state="verifying")
        raise
    undo = {"original": str(original), "quarantine": moved["quarantine"], "new_sha256": staged["sha256"],
            "new_size": staged["size"], "original_fingerprint": moved["original_fingerprint"], "time": time.time()}
    rescan_warning = None
    try:
        ctx.runner.rescan(str(original))
    except Exception as e:  # swap already succeeded: never discard the undo record
        rescan_warning = f"Swap succeeded, but rescanning failed ({e}). Run a scan to refresh details."
    result = {"size_before": file.get("size"), "size_after": staged["size"], "duration": out_media.get("duration")}
    if rescan_warning:
        result["warning"] = rescan_warning
    return {"result": result, "undo": undo}


def reconcile(journal: dict) -> tuple[str, dict | None, str]:
    """Crash recovery for a swap that was cut off. Returns (outcome, undo record, plain-English note):
      untouched   - neither rename happened; the staged copy is deleted
      rolled_back - the original had gone to quarantine but the new file wasn't in place; the original is put back
      completed   - both renames happened; the job is done and Undo works
      unknown     - the files don't match the journal; nothing is touched and the note says where everything is
    """
    if not all(journal.get(k) for k in ("original", "tmp", "quarantine", "new_sha256", "new_size", "original_fingerprint")):
        return "unknown", None, ("The app stopped while swapping files and there's no record of which ones. Check that "
                                 "the movie is in its folder (or in the quarantine folder) before running anything on it.")
    original, tmp, q = Path(journal["original"]), Path(journal["tmp"]), Path(journal["quarantine"])
    where = f"original spot: {original}; quarantine: {q}; staged copy: {tmp}"
    want = journal["original_fingerprint"]

    def present(path):
        try:
            path.lstat()
        except FileNotFoundError:
            return False
        return True

    def output(path):
        return path.stat().st_size == journal["new_size"] and sha256_file(path) == journal["new_sha256"]

    o, t, qq = map(present, (original, tmp, q))
    if any(p.is_symlink() or not p.is_file() for p, exists in ((original, o), (q, qq), (tmp, t)) if exists):
        return "unknown", None, f"Unexpected file type. Check {where}."
    stamps = {p: snapshot(p) for p, exists in ((original, o), (tmp, t), (q, qq)) if exists}
    if t and not output(tmp):
        return "unknown", None, f"Staged file changed. Check {where}."
    if o and not qq and fingerprint(original) == want:
        if t:
            check_snapshot(original, stamps[original])
            check_snapshot(tmp, stamps[tmp])
            tmp.unlink()
        return "untouched", None, "the original was never moved"
    if not o and qq and fingerprint(q) == want:
        check_snapshot(q, stamps[q])
        os.rename(q, original)
        if t:
            check_snapshot(tmp, stamps[tmp])
            tmp.unlink()
        return "rolled_back", None, "the original was moved back from quarantine"
    if o and qq and not t and fingerprint(q) == want:
        if output(original):
            check_snapshot(q, stamps[q])
            check_snapshot(original, stamps[original])
            undo = {k: journal[k] for k in ("original", "quarantine", "new_sha256", "new_size", "original_fingerprint")}
            undo["time"] = journal.get("time") or time.time()
            return "completed", undo, "The app stopped right after the swap; it had finished. Undo works as normal."
    return "unknown", None, f"The app stopped while swapping files and they're not where expected. Nothing was touched; {where}."


# ---------------------------------------------------------------- undo
def undo_swap(undo: dict) -> dict:
    """Put the original back; the new file goes into quarantine as <name>.reeldeal-undone<ext>."""
    original, q = Path(undo["original"]), Path(undo["quarantine"])
    if not q.exists():
        raise JobError(f"The original isn't in quarantine any more ({q}). Nothing was changed.", 409)
    q_stamp = snapshot(q)
    fp = fingerprint(q)
    want = undo.get("original_fingerprint") or {}
    if fp != want:
        raise JobError("The file in quarantine isn't the original ReelDeal put there. Nothing was changed.", 409)
    undone = None
    if original.exists():
        output_stamp = snapshot(original)
        if original.stat().st_size != undo.get("new_size"):
            raise JobError("The video at the original's spot has changed since the swap (a different size). "
                           "Nothing was changed; sort it out by hand.", 409)
        if original.is_symlink() or not undo.get("new_sha256") or sha256_file(original) != undo["new_sha256"]:
            raise JobError("The video at the original's spot isn't the one ReelDeal made (contents differ). "
                           "Nothing was changed; sort it out by hand.", 409)
        undone = unique(q.with_name(f"{original.stem}.reeldeal-undone{original.suffix}"))
        check_snapshot(q, q_stamp)
        check_snapshot(original, output_stamp)
        os.rename(original, undone)
    try:
        os.rename(q, original)
    except OSError as e:
        if undone is not None:
            try:
                os.rename(undone, original)
            except OSError as re_err:
                raise JobError(f"Couldn't move the original back ({e}) and couldn't restore the previous copy ({re_err}). "
                               f"Original is at {q}; previous copy is at {undone}.", 500) from e
        raise JobError(f"Couldn't move the original back ({e}). Nothing was changed.", 500) from e
    return {"restored": str(original), "undone_copy": str(undone) if undone else None, "time": time.time()}


def undo_job(job: dict, runner) -> dict:
    out = undo_swap(job["undo"])
    try:
        runner.rescan(job["undo"]["original"])
    except Exception:
        out["warning"] = "Restored. Rescan the library to refresh details."
    return out


SWAP_ACTIONS = ("free-fix", "add-dd", "shrink")

