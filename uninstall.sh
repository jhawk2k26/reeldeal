#!/usr/bin/env bash
# Removes ReelDeal installed by install.sh, then asks before deleting your data (~/.local/share/reeldeal).
#   ./uninstall.sh [--target DIR] [--bin-dir DIR] [--remove-data | --keep-data]
set -euo pipefail
TARGET="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BINDIR="$HOME/.local/bin"; DATA_ANSWER=""
while [ $# -gt 0 ]; do
  case "$1" in
    --target) TARGET="$(cd "$2" && pwd)"; shift 2 ;;
    --bin-dir) BINDIR="$2"; shift 2 ;;
    --remove-data) DATA_ANSWER=y; shift ;;
    --keep-data) DATA_ANSWER=n; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[ -f "$TARGET/reeldeal/__init__.py" ] || { echo "$TARGET does not look like a ReelDeal install." >&2; exit 1; }
[ -e "$TARGET/.git" ] && { echo "$TARGET is a git checkout, not an install. Not deleting it." >&2; exit 1; }

echo "Removing ReelDeal from $TARGET"
for p in /proc/[0-9]*; do
  exe="$(readlink "$p/exe" 2>/dev/null || true)"
  case "$exe" in "$TARGET"/*) kill "${p#/proc/}" 2>/dev/null || true ;; esac
done
sleep 1
for f in "$BINDIR/reeldeal" "$BINDIR/reeldeal-tray" "$BINDIR/reeldeal-uninstall" \
         "${XDG_DATA_HOME:-$HOME/.local/share}/applications/reeldeal.desktop" \
         "${XDG_CONFIG_HOME:-$HOME/.config}/autostart/reeldeal.desktop"; do
  if [ -f "$f" ] && grep -qF "$TARGET" "$f"; then rm -f "$f"; echo "removed $f"; fi
done
cd /
rm -rf "$TARGET"
echo "Program removed."

DATA="${REELDEAL_DATA:-${XDG_DATA_HOME:-$HOME/.local/share}/reeldeal}"
if [ -d "$DATA" ]; then
  if [ -z "$DATA_ANSWER" ]; then
    if [ -t 0 ]; then read -r -p "Also delete your ReelDeal data (library database, settings, work files) in $DATA ? [y/N] " DATA_ANSWER; else DATA_ANSWER=n; fi
  fi
  case "$DATA_ANSWER" in y|Y|yes) rm -rf "$DATA"; echo "Data removed." ;; *) echo "Kept your data in $DATA" ;; esac
fi
echo "ReelDeal is uninstalled."