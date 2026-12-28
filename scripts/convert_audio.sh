#!/usr/bin/env bash
set -euo pipefail

# Convert audio file(s) to 16-bit 8 kHz mono PCM WAV with leading/trailing silence
# suitable for baresip's aufile module on G.711 (PCMA/PCMU) calls.
#
# Usage:
#   ./scripts/convert_audio.sh input1.mp3 [input2.wav ...]
#   ./scripts/convert_audio.sh -o path/to/output.wav input.mp3

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)/audio/responses"
OUT_FILE=""

if [[ "${1:-}" == "-o" ]]; then
  OUT_FILE="${2:?missing output path after -o}"
  shift 2
fi

if [[ $# -eq 0 ]]; then
  echo "Usage: $0 [-o output.wav] <input-audio> [more-inputs...]" >&2
  exit 1
fi

if [[ -n "$OUT_FILE" && $# -ne 1 ]]; then
  echo "Error: -o can only be used with a single input file" >&2
  exit 1
fi

command -v ffmpeg >/dev/null 2>&1 || {
  echo "Error: ffmpeg is required (sudo apt install ffmpeg)" >&2
  exit 1
}

mkdir -p "$OUT_DIR"

for src in "$@"; do
  if [[ ! -f "$src" ]]; then
    echo "Error: input file not found: $src" >&2
    exit 1
  fi

  if [[ -n "$OUT_FILE" ]]; then
    dest="$OUT_FILE"
    mkdir -p "$(dirname "$dest")"
  else
    base="$(basename "$src")"
    stem="${base%.*}"
    dest="$OUT_DIR/${stem}.wav"
  fi

  tmp="${dest}.tmp"
  ffmpeg -y -hide_banner -loglevel error \
    -i "$src" \
    -af "adelay=300|300,apad=pad_dur=0.5" \
    -ar 8000 -ac 1 -c:a pcm_s16le \
    -f wav "$tmp"
  mv -f "$tmp" "$dest"
  echo "Wrote $dest"
done
