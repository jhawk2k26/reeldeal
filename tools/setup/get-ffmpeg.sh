#!/usr/bin/env bash
# Linux: make sure ReelDeal has an FFmpeg with libx265 + libvmaf (+ NVENC where the build has it).
# Uses the system ffmpeg if it is new enough and has those; otherwise downloads BtbN's static
# FFmpeg-Builds (GPL) into <root>/tools/ffmpeg/bin and verifies it against the release's checksums.sha256.
#   tools/setup/get-ffmpeg.sh [ROOT]        FFMPEG_VERSION=9.1 (default)   REELDEAL_FFMPEG=download|system
set -euo pipefail
ROOT="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
VER="${FFMPEG_VERSION:-9.1}"
BIN="$ROOT/tools/ffmpeg/bin"

caps() {  # $1 = ffmpeg binary -> prints the capabilities ReelDeal cares about
  local enc flt
  enc="$("$1" -hide_banner -encoders 2>/dev/null || true)"
  flt="$("$1" -hide_banner -filters 2>/dev/null || true)"
  for e in hevc_nvenc hevc_qsv hevc_vaapi libx265 libsvtav1; do grep -qw "$e" <<<"$enc" && printf '%s ' "$e"; done
  grep -qw libvmaf <<<"$flt" && printf 'libvmaf '
  echo
}

if [ -x "$BIN/ffmpeg" ] && [ -x "$BIN/ffprobe" ]; then
  echo "FFmpeg already in $BIN"; echo "FFmpeg has: $(caps "$BIN/ffmpeg")"; exit 0
fi

if [ "${REELDEAL_FFMPEG:-}" != "download" ] && command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null; then
  major="$(ffmpeg -hide_banner -version | sed -n 's/^ffmpeg version n\{0,1\}\([0-9]*\).*/\1/p' | head -1)"
  have="$(caps ffmpeg)"
  if [ "${major:-0}" -ge 7 ] 2>/dev/null && grep -qw libx265 <<<"$have" && grep -qw libvmaf <<<"$have"; then
    echo "Using the system FFmpeg ($(command -v ffmpeg), version $major): $have"; exit 0
  fi
  if [ "${REELDEAL_FFMPEG:-}" = "system" ]; then echo "System FFmpeg lacks what ReelDeal needs (version ${major:-?}: $have)" >&2; exit 1; fi
  echo "System FFmpeg (version ${major:-?}: $have) is too old or lacks libx265/libvmaf; downloading a static build."
fi

case "$(uname -m)" in
  x86_64|amd64) plat=linux64 ;;
  aarch64|arm64) plat=linuxarm64 ;;
  *) echo "No static FFmpeg build for $(uname -m); install ffmpeg (with libx265 + libvmaf) from your distro." >&2; exit 1 ;;
esac
base="https://github.com/BtbN/FFmpeg-Builds/releases/download/latest"
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
curl -fsSL --retry 3 -o "$tmp/checksums.sha256" "$base/checksums.sha256"
asset="ffmpeg-n$VER-latest-$plat-gpl-$VER.tar.xz"
if ! grep -q " $asset\$" "$tmp/checksums.sha256"; then
  echo "BtbN has no $asset right now; using the master build instead."
  asset="ffmpeg-master-latest-$plat-gpl.tar.xz"
fi
echo "Downloading $asset ..."
curl -fL --retry 3 --progress-bar -o "$tmp/$asset" "$base/$asset"
(cd "$tmp" && grep " $asset\$" checksums.sha256 | sha256sum -c -) || { echo "SHA-256 MISMATCH for $asset. Not installing." >&2; exit 1; }
tar -xJf "$tmp/$asset" -C "$tmp"
dir="$tmp/${asset%.tar.xz}"
mkdir -p "$BIN"
install -m 755 "$dir/bin/ffmpeg" "$dir/bin/ffprobe" "$BIN/"
[ -f "$dir/LICENSE.txt" ] && cp "$dir/LICENSE.txt" "$ROOT/tools/ffmpeg/LICENSE.txt"
echo "BtbN FFmpeg-Builds $asset sha256=$(sha256sum "$tmp/$asset" | cut -d' ' -f1)" > "$ROOT/tools/ffmpeg/VERSION.txt"
echo "Installed to $BIN: $("$BIN/ffmpeg" -hide_banner -version | head -1)"
echo "FFmpeg has: $(caps "$BIN/ffmpeg")"