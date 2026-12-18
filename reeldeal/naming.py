"""Work out what a file *is* from its name and folders (title, year, show/season/episode)
and what the filename *claims* (2160p, HDR, Dolby Vision, x265...) so we can catch fibs."""

from __future__ import annotations

import re
from pathlib import PureWindowsPath, PurePosixPath

try:
    from guessit import guessit  # type: ignore
except Exception:  # pragma: no cover - fallback path exercised only if guessit is missing
    guessit = None

INCOMPLETE_EXTS = {".!qb", ".part", ".crdownload", ".!ut", ".partial", ".download", ".opdownload", ".bc!", ".aria2", ".tmp"}
VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".mts", ".wmv", ".webm", ".mpg", ".mpeg", ".flv", ".divx"}

_YEAR = re.compile(r"(?<!\d)(19[2-9]\d|20[0-4]\d)(?!\d)")
_SXXEYY = re.compile(r"[Ss](\d{1,2})[ ._-]?[Ee](\d{1,3})")
# Folder names that are never the show's name ("Specials", "Season 3", a generic "TV Shows" root...)
_GENERIC_FOLDER = re.compile(r"(?i)^(season[ ._-]*\d+.*|specials?|extras?|featurettes?|bonus|s\d{1,2}|tv|tv[ ._-]?shows?|shows?|series|television|anime|kids|movies?|films?)$")


_SAMPLE = re.compile(r"(?i)(?:^|[\s._\-\[(])sample(?:[\s._\-\])]|$)")
_SMALL_WORDS = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the", "to", "vs", "with"}


def _tidy_title(t: str | None) -> str | None:
    """'happy gilmore' -> 'Happy Gilmore'. Leaves names that already have capitals alone."""
    if not t or t != t.lower() or not any(c.isalpha() for c in t):
        return t
    words = t.split()
    return " ".join(w if i and w in _SMALL_WORDS else w[:1].upper() + w[1:] for i, w in enumerate(words))


def _as_list(v) -> list:
    if v is None:
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


def _relpath_parts(path: str, root: str | None) -> str:
    p = PureWindowsPath(path) if ("\\" in path or re.match(r"^[A-Za-z]:", path)) else PurePosixPath(path)
    if root:
        r = PureWindowsPath(root) if isinstance(p, PureWindowsPath) else PurePosixPath(root)
        try:
            return str(p.relative_to(r))
        except ValueError:
            pass
    parts = p.parts
    return str(type(p)(*parts[-3:])) if len(parts) >= 3 else str(p)


def parse(path: str, root: str | None = None) -> dict:
    """Return title/year/kind/show/season/episode plus what the name claims about quality."""
    name = PureWindowsPath(path).name if "\\" in path else PurePosixPath(path).name
    rel = _relpath_parts(path, root)
    info: dict = {}
    own: dict = {}  # what the file's own name says, ignoring its folders
    if guessit is not None:
        try:
            own = dict(guessit(name))
        except Exception:
            own = {}
        try:
            # guessit understands folder context ("Show/Season 1/S01E02.mkv") when given the path.
            g = dict(guessit(rel)) if rel != name else own
            if not g.get("title") and g.get("type") != "episode":
                g = own
            info = g
        except Exception:
            info = own

    kind = "episode" if info.get("type") == "episode" or info.get("episode") is not None else "movie"
    if kind == "movie" and own.get("title") and own.get("year"):
        # A movie's own file name beats its folder: "Joe Dirt 2001\Joe.Dirt.2.2015.mkv" is Joe Dirt 2.
        info = {**info, "title": own["title"], "year": own["year"]}
    title = info.get("title")
    if isinstance(title, list):
        title = " ".join(map(str, title))
    year = info.get("year")
    if isinstance(year, list):
        year = year[0]
    season = info.get("season")
    episode = info.get("episode")
    if isinstance(season, list):
        season = season[0]
    if isinstance(episode, list):
        episode = episode[0]

    show = None
    if kind == "episode":
        show = _show_from_folders(rel)
        if show and (not title or _GENERIC_FOLDER.match(str(title).strip())):
            title = show

    if not title:  # fallback: strip extension, dots, brackets
        stem = re.sub(r"\.[^.]+$", "", name)
        m = _SXXEYY.search(stem)
        if m:
            kind, season, episode = "episode", int(m.group(1)), int(m.group(2))
        y = _YEAR.search(stem)
        year = year or (int(y.group(1)) if y else None)
        cut = min([i for i in (m.start() if m else None, y.start() if y else None) if i is not None] or [len(stem)])
        title = re.sub(r"[._\[\]()-]+", " ", stem[:cut]).strip() or stem

    # Claims come from the file's own name: that's what "the filename says" means in the fib flags.
    other = [str(o) for o in _as_list(own.get("other"))]
    claims = {
        "screen_size": own.get("screen_size"),
        "hdr": any(o in ("HDR10", "HDR10+", "Dolby Vision", "HDR") for o in other) or bool(re.search(r"(?i)\bHDR\b|HDR10|\bDV\b|dolby.?vision", name)),
        "dolby_vision": "Dolby Vision" in other or bool(re.search(r"(?i)\bDV\b|dolby.?vision|\bDoVi\b", name)),
        "hdr10plus": bool(re.search(r"(?i)HDR10\+|HDR10plus", name)),
        "video_codec": [str(c) for c in _as_list(own.get("video_codec"))],
        "upscaled": "Upscaled" in other or bool(re.search(r"(?i)\bai[ ._-]?upscale|upscaled\b", name)),
        "remux": "Remux" in other or bool(re.search(r"(?i)\bremux\b", name)),
        "atmos": bool(re.search(r"(?i)atmos", name)),
    }
    return {
        "kind": kind,
        "title": _tidy_title(str(title)) if title else name,
        "year": int(year) if isinstance(year, int) or (isinstance(year, str) and year.isdigit()) else None,
        "show": _tidy_title(show or str(title)) if kind == "episode" and (show or title) else None,
        "season": season if isinstance(season, int) else None,
        "episode": episode if isinstance(episode, int) else None,
        "episode_title": str(info["episode_title"]) if info.get("episode_title") else None,
        "source": str(info["source"]) if info.get("source") else None,
        "release_group": str(info["release_group"]) if info.get("release_group") else None,
        "claims": claims,
    }


def _show_from_folders(rel: str) -> str | None:
    """Plex names a show after its top-level folder ("Show/Season 1/x.mkv"); so do we."""
    parts = re.split(r"[\\/]", rel)[:-1]  # folders only
    for part in parts:
        if not part or re.fullmatch(r"[A-Za-z]:", part.strip()) or _GENERIC_FOLDER.match(part.strip()):
            continue
        cleaned = None
        if guessit is not None:
            try:
                t = guessit(part).get("title")
                cleaned = " ".join(map(str, t)) if isinstance(t, list) else t
            except Exception:
                cleaned = None
        return str(cleaned or re.sub(r"[._]+", " ", part)).strip()
    return None


def is_sample(name: str, size: int) -> bool:
    """Release samples ('movie.sample.mkv', usually < 300 MB). Plex ignores them; so do we."""
    stem = re.sub(r"\.[^.]+$", "", name)
    return size < 1024 ** 3 and bool(_SAMPLE.search(stem))


def is_incomplete(name: str) -> bool:
    lower = name.lower()
    return any(lower.endswith(ext) for ext in INCOMPLETE_EXTS)


def is_video(name: str) -> bool:
    lower = name.lower()
    return any(lower.endswith(ext) and not lower.endswith(".reeldeal-tmp" + ext) for ext in VIDEO_EXTS)
