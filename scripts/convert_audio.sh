#!/usr/bin/env bash
set -euo pipefail

# Convert an audio file to 16-bit 8 kHz mono PCM WAV with leading/trailing silence
# suitable for baresip's aufile module on G.711 (PCMA/PCMU) calls.
#
# Usage:
#   ./scripts/convert_audio.sh -o audio/reject/03-custom.wav input.mp3

usage() {
  echo "Usage: $0 -o <output.wav> <input-audio>" >&2
  exit 1
}

OUT_FILE=""

if [[ "${1:-}" == "-o" ]]; then
  [[ $# -ge 2 && -n "${2:-}" ]] || usage
  OUT_FILE="$2"
  shift 2
fi

if [[ -z "$OUT_FILE" || $# -ne 1 ]]; then
  usage
fi

command -v ffmpeg >/dev/null 2>&1 || {
  echo "Error: ffmpeg is required (sudo apt install ffmpeg)" >&2
  exit 1
}

src="$1"
if [[ "$src" == -* ]]; then
  src="./$src"
fi
if [[ ! -f "$src" ]]; then
  echo "Error: input file not found: $src" >&2
  exit 1
fi

out_dir="$(dirname -- "$OUT_FILE")"
mkdir -p -- "$out_dir"

tmp=""
cleanup() {
  if [[ -n "$tmp" && ( -e "$tmp" || -L "$tmp" ) ]]; then
    rm -f -- "$tmp"
  fi
}
trap cleanup EXIT

tmp="$(mktemp -- "${OUT_FILE}.XXXXXX.tmp")"
ffmpeg -y -nostdin -hide_banner -loglevel error \
  -protocol_whitelist file \
  -i "$src" \
  -vn -sn -dn \
  -af "aformat=channel_layouts=mono,adelay=300,apad=pad_dur=0.5" \
  -ar 8000 -ac 1 -c:a pcm_s16le \
  -f wav "$tmp"
chmod 0644 -- "$tmp"
mv -f -- "$tmp" "$OUT_FILE"
tmp=""
echo "Wrote $OUT_FILE"
