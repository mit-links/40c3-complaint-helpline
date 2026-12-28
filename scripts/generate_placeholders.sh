#!/usr/bin/env bash
set -euo pipefail

# Generate placeholder two-path complaint helpline WAV files using espeak-ng + ffmpeg.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
AUDIO_DIR="$REPO_DIR/audio"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

command -v espeak-ng >/dev/null 2>&1 || {
  echo "Error: espeak-ng is required (sudo apt install espeak-ng)" >&2
  exit 1
}

mkdir -p "$AUDIO_DIR/reject" "$AUDIO_DIR/ack"

if [[ ! -f "$AUDIO_DIR/jingle.wav" ]]; then
  python3 "$SCRIPT_DIR/generate_jingle.py"
fi

if [[ ! -f "$AUDIO_DIR/beep.wav" ]]; then
  python3 "$SCRIPT_DIR/generate_beep.py"
fi

gen() {
  local dest="$1"
  local text="$2"
  local raw="$TMP_DIR/$(basename "$dest").raw.wav"
  espeak-ng -v en -s 150 -w "$raw" "$text"
  "$SCRIPT_DIR/convert_audio.sh" -o "$dest" "$raw"
}

gen "$AUDIO_DIR/welcome.wav" \
  "Welcome to the complaint helpline."

gen "$AUDIO_DIR/prompt-beep.wav" \
  "Please state your complaint after the beep."

gen "$AUDIO_DIR/reject/01-no-operator-available.wav" \
  "No operator is available right now. To complain about this, please call the complaint helpline."

gen "$AUDIO_DIR/reject/02-mailbox-full.wav" \
  "The complaint mailbox is currently full. Your complaint will be ignored."

gen "$AUDIO_DIR/ack/01-sorry-to-hear-that.wav" \
  "This must be hard for you. We're sorry to hear that."

gen "$AUDIO_DIR/ack/02-duly-noted.wav" \
  "Your complaint has been duly noted. We promise to do better next time."
