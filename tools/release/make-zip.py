"""Build the release archives from git-tracked files:

    python tools/release/make-zip.py [--out dist]
      -> dist/ReelDeal-<version>-windows.zip     (no top folder; Explorer's "Extract All" makes one)
      -> dist/ReelDeal-<version>-linux.tar.gz    (top folder reeldeal-<version>/, scripts executable)

Only files git tracks go in (so never .venv, tools/ffmpeg, .devlog, downloads), minus dev-only ones (tests,
dev tools). Line endings are fixed per platform: CRLF for .ps1/.cmd, LF for .sh.
"""

from __future__ import annotations

import argparse
import io
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Never shipped (prefixes of git paths, forward slashes).
EXCLUDE = (".devlog/", ".venv/", "tools/ffmpeg/", "tools/python/", "tools/uv/", ".cache/", "dist/",
           "tests/", "tools/dev/", "tools/dev-mcp/", ".gitattributes", ".gitignore")
WINDOWS_ONLY = (".ps1", ".cmd")
LINUX_ONLY = (".sh",)


def version(root: Path = ROOT) -> str:
    m = re.search(r'__version__ = "(.+?)"', (root / "reeldeal" / "__init__.py").read_text(encoding="utf-8"))
    return m.group(1)


def tracked_files(root: Path = ROOT) -> list[str]:
    out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True).stdout
    return [p for p in out.decode("utf-8").split("\0") if p]


def select(files: list[str], platform: str) -> list[str]:
    """The files that go in the archive for `platform` ("windows" or "linux")."""
    skip = LINUX_ONLY if platform == "windows" else WINDOWS_ONLY
    keep = []
    for f in files:
        if f.startswith(EXCLUDE) or "__pycache__" in f or f.endswith(".pyc"):
            continue
        if f.lower().endswith(skip):
            continue
        keep.append(f)
    return sorted(keep)


def _content(root: Path, rel: str, platform: str) -> bytes:
    data = (root / rel).read_bytes()
    low = rel.lower()
    if low.endswith(WINDOWS_ONLY):
        data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    elif platform == "linux" and b"\0" not in data:  # every text file gets LF on Linux
        data = data.replace(b"\r\n", b"\n")
    return data


def build(root: Path, out: Path, files: list[str] | None = None) -> list[Path]:
    files = tracked_files(root) if files is None else files
    ver = version(root)
    out.mkdir(parents=True, exist_ok=True)
    mtime = (2026, 1, 1, 0, 0, 0)

    win = out / f"ReelDeal-{ver}-windows.zip"
    with zipfile.ZipFile(win, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in select(files, "windows"):
            z.writestr(zipfile.ZipInfo(rel, mtime), _content(root, rel, "windows"), zipfile.ZIP_DEFLATED)

    lin = out / f"ReelDeal-{ver}-linux.tar.gz"
    top = f"reeldeal-{ver}"
    with tarfile.open(lin, "w:gz") as t:
        for rel in select(files, "linux"):
            data = _content(root, rel, "linux")
            ti = tarfile.TarInfo(f"{top}/{rel}")
            ti.size = len(data)
            ti.mode = 0o755 if rel.endswith(".sh") else 0o644
            ti.mtime = 1767225600
            t.addfile(ti, io.BytesIO(data))
    return [win, lin]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(ROOT / "dist"))
    args = ap.parse_args()
    for p in build(ROOT, Path(args.out)):
        print(f"{p}  ({p.stat().st_size / 1e6:.2f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())