#!/usr/bin/env python3
"""Synthesize a 10.00-second cheesy bossa-nova elevator music loop (8 kHz mono 16-bit PCM).

Writes audio/hold-music.wav using only the Python standard library.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
import struct
import tempfile
import wave

SAMPLE_RATE = 8000
DURATION_S = 10.0
NUM_SAMPLES = int(SAMPLE_RATE * DURATION_S)
BPM = 96.0
BEAT_S = 60.0 / BPM  # 0.625s per beat, 2.5s per 4/4 bar -> 4 bars = 10.00s
FADE_S = 0.05


def midi_to_hz(note: float) -> float:
    return 440.0 * (2.0 ** ((note - 69.0) / 12.0))


def _add_epiano_chord(
    buf: list[float],
    start_s: float,
    dur_s: float,
    notes: tuple[int, ...],
    gain: float,
) -> None:
    start_i = max(0, int(start_s * SAMPLE_RATE))
    end_i = min(NUM_SAMPLES, int((start_s + dur_s) * SAMPLE_RATE))
    freqs = [midi_to_hz(n) for n in notes]
    per_note = gain / max(1, len(freqs))
    attack = 0.015
    for i in range(start_i, end_i):
        t = (i - start_i) / SAMPLE_RATE
        if t < attack:
            env = t / attack
        else:
            env = math.exp(-(t - attack) * 1.15)
        if t > dur_s - 0.06:
            env *= max(0.0, (dur_s - t) / 0.06)
        bell_env = math.exp(-t * 6.0)
        val = 0.0
        for f in freqs:
            w = 2.0 * math.pi * f * t
            val += math.sin(w) + 0.25 * math.sin(2.0 * w) * (0.4 + 0.6 * bell_env)
            val += 0.08 * math.sin(3.0 * w) * bell_env
        buf[i] += per_note * env * val


def _add_bass(
    buf: list[float],
    start_s: float,
    dur_s: float,
    note: int,
    gain: float,
) -> None:
    start_i = max(0, int(start_s * SAMPLE_RATE))
    end_i = min(NUM_SAMPLES, int((start_s + dur_s) * SAMPLE_RATE))
    f = midi_to_hz(note)
    for i in range(start_i, end_i):
        t = (i - start_i) / SAMPLE_RATE
        env = min(1.0, t / 0.012) * math.exp(-t * 2.6)
        if t > dur_s - 0.03:
            env *= max(0.0, (dur_s - t) / 0.03)
        w = 2.0 * math.pi * f * t
        buf[i] += gain * env * (math.sin(w) + 0.22 * math.sin(2.0 * w))


def _add_vibe(
    buf: list[float],
    start_s: float,
    dur_s: float,
    note: int,
    gain: float,
) -> None:
    start_i = max(0, int(start_s * SAMPLE_RATE))
    end_i = min(NUM_SAMPLES, int((start_s + dur_s) * SAMPLE_RATE))
    f = midi_to_hz(note)
    for i in range(start_i, end_i):
        t = (i - start_i) / SAMPLE_RATE
        env = min(1.0, t / 0.008) * math.exp(-t * 3.1)
        if t > dur_s - 0.04:
            env *= max(0.0, (dur_s - t) / 0.04)
        trem = 0.88 + 0.12 * math.sin(2.0 * math.pi * 5.2 * t)
        w = 2.0 * math.pi * f * t
        buf[i] += gain * env * trem * (math.sin(w) + 0.14 * math.sin(2.0 * w))


def synthesize() -> bytes:
    buf = [0.0] * NUM_SAMPLES

    # 4-bar bossa-nova lounge progression: Dm9 -> G13 -> Cmaj9 -> A7b9
    chords = [
        (0, (53, 57, 60, 64), 38, 45),  # Dm9 (F3 A3 C4 E4), bass D2/A2
        (1, (53, 59, 64, 67), 43, 50),  # G13 (F3 B3 E4 G4), bass G2/D3
        (2, (52, 55, 59, 62), 36, 43),  # Cmaj9 (E3 G3 B3 D4), bass C2/G2
        (3, (52, 55, 61, 64), 45, 40),  # A7 (E3 G3 C#4 E4), bass A2/E2
    ]

    for bar, chord_notes, root, fifth in chords:
        bar_s = bar * 4.0 * BEAT_S
        # Syncopated bossa comping
        _add_epiano_chord(buf, bar_s + 0.0 * BEAT_S, 1.45 * BEAT_S, chord_notes, 0.34)
        _add_epiano_chord(buf, bar_s + 1.5 * BEAT_S, 1.15 * BEAT_S, chord_notes, 0.28)
        _add_epiano_chord(buf, bar_s + 3.0 * BEAT_S, 0.90 * BEAT_S, chord_notes, 0.26)
        # Bossa bass pattern (1, and-of-2, 3, and-of-4)
        _add_bass(buf, bar_s + 0.0 * BEAT_S, 1.4 * BEAT_S, root, 0.26)
        _add_bass(buf, bar_s + 1.5 * BEAT_S, 0.5 * BEAT_S, fifth, 0.16)
        _add_bass(buf, bar_s + 2.0 * BEAT_S, 1.4 * BEAT_S, fifth, 0.22)
        _add_bass(buf, bar_s + 3.5 * BEAT_S, 0.5 * BEAT_S, root, 0.15)

    # Playful lounge vibraphone melody (beats from start)
    melody = [
        (0.5, 0.9, 69), (1.5, 0.8, 72), (2.5, 0.7, 74), (3.25, 0.7, 76),
        (4.5, 0.9, 74), (5.5, 0.8, 71), (6.5, 0.9, 67), (7.5, 0.5, 69),
        (8.0, 1.1, 71), (9.5, 0.8, 74), (10.5, 0.9, 76), (11.5, 0.5, 74),
        (12.0, 1.0, 73), (13.25, 0.7, 69), (14.25, 0.8, 72), (15.1, 0.8, 69),
    ]
    for beat_pos, beat_dur, note in melody:
        _add_vibe(buf, beat_pos * BEAT_S, beat_dur * BEAT_S, note, 0.24)

    # Gentle boundary fade for click-free chaining
    fade_n = int(FADE_S * SAMPLE_RATE)
    for i in range(fade_n):
        ramp = 0.5 * (1.0 - math.cos(math.pi * i / fade_n))
        buf[i] *= ramp
        buf[NUM_SAMPLES - 1 - i] *= ramp

    # Normalize to comfortable telephony level (~-16 dBFS RMS, peak <= 22000)
    rms = math.sqrt(sum(s * s for s in buf) / NUM_SAMPLES)
    peak = max(abs(s) for s in buf) or 1.0
    target_rms = 3600.0
    scale = min(target_rms / max(1e-9, rms), 22000.0 / peak)

    pcm = bytearray()
    for s in buf:
        val = max(-32768, min(32767, int(round(s * scale))))
        pcm.extend(struct.pack("<h", val))
    return bytes(pcm)


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    out_path = repo_root / "audio" / "hold-music.wav"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pcm = synthesize()

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=out_path.parent,
            prefix=f".{out_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            with wave.open(fh, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(SAMPLE_RATE)
                wf.writeframes(pcm)
        os.chmod(tmp_path, 0o644)
        os.replace(str(tmp_path), str(out_path))
        tmp_path = None
    finally:
        if tmp_path is not None and (tmp_path.exists() or tmp_path.is_symlink()):
            tmp_path.unlink()
    print(f"Wrote {out_path} ({DURATION_S:.2f}s, {SAMPLE_RATE} Hz mono 16-bit)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
