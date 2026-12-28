#!/usr/bin/env bash
set -euo pipefail

# Convert an audio file to 16-bit 8 kHz mono PCM WAV with leading/trailing silence
# suitable for baresip's aufile module on G.711 (PCMA/PCMU) calls.
#
# Usage:
#   ./scripts/convert_audio.sh -o audio/reject/03-custom.wav input.mp3

OUT_FILE=""

if [[ "${1:-}" == "-o" ]]; then
  OUT_FILE="${2:?missing output path after -o}"
  shift 2
fi

if [[ -z "$OUT_FILE" || $# -ne 1 ]]; then
  echo "Usage: $0 -o <output.wav> <input-audio>" >&2
  exit 1
fi

command -v ffmpeg >/dev/null 2>&1 || {
  echo "Error: ffmpeg is required (sudo apt install ffmpeg)" >&2
  exit 1
}

src="$1"
if [[ ! -f "$src" ]]; then
  echo "Error: input file not found: $src" >&2
  exit 1
fi

mkdir -p "$(dirname "$OUT_FILE")"
tmp="${OUT_FILE}.tmp"
ffmpeg -y -hide_banner -loglevel error \
  -i "$src" \
  -af "adelay=300|300,apad=pad_dur=0.5" \
  -ar 8000 -ac 1 -c:a pcm_s16le \
  -f wav "$tmp"
mv -f "$tmp" "$OUT_FILE"
echo "Wrote $OUT_FILE"
