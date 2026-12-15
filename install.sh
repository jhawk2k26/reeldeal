#!/usr/bin/env bash
# Installs ReelDeal for the current user on Linux: no root, no Python needed beforehand.
#   ./install.sh [--target DIR] [--bin-dir DIR] [--no-desktop] [--no-start] [--worker]
# Program: ~/.local/lib/reeldeal   Launcher: ~/.local/bin/reeldeal   Data: ~/.local/share/reeldeal (kept on upgrade)
set -euo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="$HOME/.local/lib/reeldeal"
BINDIR="$HOME/.local/bin"
DESKTOP=1; START=1; WORKER=0
while [ $# -gt 0 ]; do
  case "$1" in
    --target) TARGET="$2"; shift 2 ;;
    --bin-dir) BINDIR="$2"; shift 2 ;;
    --no-desktop) DESKTOP=0; shift ;;
    --no-start) START=0; shift ;;
    --worker) WORKER=1; shift ;;   # TODO(worker): "make this PC an encode worker" - a later step adds it
    -h|--help) sed -n '2,4p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
if [ "$WORKER" = 1 ]; then
  # TODO(worker): install as an encode worker for another ReelDeal PC. Not built yet.
  echo "Encode-worker mode is not available yet. Run ./install.sh without --worker for the normal app."; exit 2
fi
[ -f "$SRC/reeldeal/__init__.py" ] || { echo "Run install.sh from the unpacked ReelDeal folder." >&2; exit 1; }
for c in curl tar sha256sum; do command -v "$c" >/dev/null || { echo "install.sh needs '$c'." >&2; exit 1; }; done
mkdir -p "$TARGET" "$BINDIR"
TARGET="$(cd "$TARGET" && pwd)"
VERSION="$(tr -d '\r' < "$SRC/reeldeal/__init__.py" | sed -n 's/^__version__ = "\(.*\)"/\1/p')"
echo "Installing ReelDeal $VERSION to $TARGET"

# 1. stop a running copy of this install
for p in /proc/[0-9]*; do
  exe="$(readlink "$p/exe" 2>/dev/null || true)"
  case "$exe" in "$TARGET"/*) kill "${p#/proc/}" 2>/dev/null || true ;; esac
done

# 2. copy the program (keeps .venv, the private Python, uv and FFmpeg from an earlier install)
if [ "$SRC" != "$TARGET" ]; then
  rm -rf "$TARGET/reeldeal"
  (cd "$SRC" && tar -cf - --exclude=./.venv --exclude=./.git --exclude=./.cache --exclude=./.devlog .) | (cd "$TARGET" && tar -xf -)
fi
chmod +x "$TARGET/install.sh" "$TARGET/uninstall.sh" "$TARGET/tools/setup/get-ffmpeg.sh"

# 3. uv (astral-sh/uv), SHA-256 checked, then a private Python + ReelDeal's packages
export UV_PYTHON_INSTALL_DIR="$TARGET/tools/python" UV_CACHE_DIR="$TARGET/.cache/uv" UV_PYTHON_PREFERENCE=only-managed
UV="$TARGET/tools/uv/uv"
if [ ! -x "$UV" ]; then
  case "$(uname -m)" in x86_64|amd64) a=x86_64 ;; aarch64|arm64) a=aarch64 ;; *) echo "unsupported CPU $(uname -m)" >&2; exit 1 ;; esac
  asset="uv-$a-unknown-linux-gnu.tar.gz"
  tmp="$(mktemp -d)"
  echo "Downloading uv ($asset) ..."
  curl -fsSL --retry 3 -o "$tmp/$asset" "https://github.com/astral-sh/uv/releases/latest/download/$asset"
  curl -fsSL --retry 3 -o "$tmp/$asset.sha256" "https://github.com/astral-sh/uv/releases/latest/download/$asset.sha256"
  want="$(cut -d' ' -f1 < "$tmp/$asset.sha256")"; got="$(sha256sum "$tmp/$asset" | cut -d' ' -f1)"
  [ -n "$want" ] && [ "$want" = "$got" ] || { echo "uv SHA-256 MISMATCH (expected $want, got $got). Not installing." >&2; rm -rf "$tmp"; exit 1; }
  echo "uv SHA-256 verified: $got"
  tar -xzf "$tmp/$asset" -C "$tmp"
  mkdir -p "$TARGET/tools/uv"; install -m 755 "$tmp/${asset%.tar.gz}/uv" "$UV"
  rm -rf "$tmp"
fi
PY="$TARGET/.venv/bin/python"
[ -x "$PY" ] || "$UV" venv --python 3.14 "$TARGET/.venv"
"$UV" pip install --python "$PY" -r "$TARGET/requirements.txt"
"$UV" cache clean >/dev/null 2>&1 || true
# let `python -m reeldeal` work from any folder: put the program folder on the venv's path
"$PY" -c "import sys, sysconfig, pathlib; pathlib.Path(sysconfig.get_paths()['purelib'], 'reeldeal-app.pth').write_text(sys.argv[1] + '\n')" "$TARGET"
"$PY" -c "import sys, fastapi, uvicorn, guessit; print('OK python', sys.version.split()[0])"

# 4. FFmpeg
"$TARGET/tools/setup/get-ffmpeg.sh" "$TARGET"

# 5. launchers, icon, menu entry
"$PY" -m reeldeal.tray --write-icon "$TARGET/reeldeal.png"
printf '#!/bin/sh\n# ReelDeal launcher (installed by %s/install.sh)\nexec "%s" -m reeldeal "$@"\n' "$TARGET" "$PY" > "$BINDIR/reeldeal"
printf '#!/bin/sh\n# ReelDeal tray (installed by %s/install.sh)\nexec "%s" -m reeldeal.tray "$@"\n' "$TARGET" "$PY" > "$BINDIR/reeldeal-tray"
printf '#!/bin/sh\nexec "%s/uninstall.sh" --bin-dir "%s" "$@"\n' "$TARGET" "$BINDIR" > "$BINDIR/reeldeal-uninstall"
chmod +x "$BINDIR/reeldeal" "$BINDIR/reeldeal-tray" "$BINDIR/reeldeal-uninstall"
if [ "$DESKTOP" = 1 ]; then
  apps="${XDG_DATA_HOME:-$HOME/.local/share}/applications"; mkdir -p "$apps"
  "$PY" -c "import sys; from reeldeal.tray import desktop_entry; sys.stdout.write(desktop_entry(sys.argv[1], sys.argv[2]))" \
    "\"$PY\" -m reeldeal.tray" "$TARGET/reeldeal.png" > "$apps/reeldeal.desktop"
  echo "Menu entry: $apps/reeldeal.desktop"
fi

echo "ReelDeal $VERSION is installed. Start it with: reeldeal   (tray icon: reeldeal-tray, remove: reeldeal-uninstall)"
case ":$PATH:" in *":$BINDIR:"*) ;; *) echo "Note: $BINDIR is not on your PATH; run $BINDIR/reeldeal or add it to PATH." ;; esac
if "$PY" -m reeldeal.tray --check >/dev/null 2>&1; then echo "Tray icon: available."; else echo "Tray icon: not available here ($("$PY" -m reeldeal.tray --check 2>&1 | tail -1)); the menu entry starts the app without it."; fi
if [ "$START" = 1 ] && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
  nohup "$PY" -m reeldeal.tray >/dev/null 2>&1 &
fi