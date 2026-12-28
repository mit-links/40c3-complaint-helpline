#!/usr/bin/env bash
set -euo pipefail

# Generate 3 placeholder complaint helpline WAV responses using espeak-ng + ffmpeg.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
OUT_DIR="$REPO_DIR/audio/responses"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

command -v espeak-ng >/dev/null 2>&1 || {
  echo "Error: espeak-ng is required (sudo apt install espeak-ng)" >&2
  exit 1
}

mkdir -p "$OUT_DIR"

gen() {
  local name="$1"
  local text="$2"
  local raw="$TMP_DIR/${name}.raw.wav"
  espeak-ng -v en -s 150 -w "$raw" "$text"
  "$SCRIPT_DIR/convert_audio.sh" -o "$OUT_DIR/${name}.wav" "$raw"
}

gen "01-ticket-filed" \
  "Thank you for calling the 40C3 complaint helpline. Your complaint has been carefully ignored and filed under dev null. Goodbye."

gen "02-have-you-tried-ipv6" \
  "Welcome to the 40C3 complaint department. Have you tried turning it off and on again, or switching to IPv6? Thank you for calling."

gen "03-angel-shift" \
  "All complaint angels are currently drinking Mate. Please complain again after the Congress. Bye."
