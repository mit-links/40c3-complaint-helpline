#!/usr/bin/env python3
"""Synthesize a clean 5-second corporate hold-music jingle for 8 kHz telephony.

Produces a 16-bit, 8000 Hz, mono PCM WAV at audio/jingle.wav using only the
Python standard library.
"""

from __future__ import annotations

import math
import os
import struct
import tempfile
import wave
from pathlib import Path

SAMPLE_RATE = 8000
DURATION_S = 5.0
LEAD_SILENCE_S = 0.25
TAIL_SILENCE_S = 0.30
TARGET_PEAK = 0.63  # ~-4 dBFS


def midi_to_hz(note: int) -> float:
    return 440.0 * (2.0 ** ((note - 69) / 12.0))


def add_tone(
    buf: list[float],
    start_s: float,
    dur_s: float,
    freq_hz: float,
    amp: float,
    attack_s: float = 0.015,
    decay_tau: float = 0.45,
    harmonics: tuple[tuple[int, float], ...] = ((1, 1.0), (2, 0.22), (3, 0.06)),
) -> None:
    start_idx = int(start_s * SAMPLE_RATE)
    count = int(dur_s * SAMPLE_RATE)
    fade_out_s = min(0.06, dur_s * 0.25)

    for i in range(count):
        idx = start_idx + i
        if idx < 0 or idx >= len(buf):
            continue
        t = i / SAMPLE_RATE
        # Smooth attack, gentle exponential decay, clean release fade
        if t < attack_s:
            env = 0.5 * (1.0 - math.cos(math.pi * t / attack_s))
        else:
            env = math.exp(-(t - attack_s) / decay_tau)
        if t > dur_s - fade_out_s:
            rem = max(0.0, (dur_s - t) / fade_out_s)
            env *= 0.5 * (1.0 - math.cos(math.pi * rem))

        sample = 0.0
        for mult, weight in harmonics:
            h_freq = freq_hz * mult
            if h_freq >= 3200.0:  # keep strictly inside telephone voice band
                continue
            sample += weight * math.sin(2.0 * math.pi * h_freq * t)
        buf[idx] += amp * env * sample


def build_jingle() -> list[float]:
    total_samples = int(SAMPLE_RATE * DURATION_S)
    buf = [0.0] * total_samples

    # Active music window: 0.25s .. 4.70s (4.45s)
    t0 = LEAD_SILENCE_S

    # Warm Rhodes-style chord bed: C -> Am -> F -> G7 -> C
    chords = [
        (0.00, 0.85, [60, 64, 67]),      # C
        (0.85, 0.85, [57, 60, 64]),      # Am
        (1.70, 0.85, [53, 57, 60]),      # F
        (2.55, 0.85, [55, 59, 62, 65]),  # G7
        (3.40, 1.05, [60, 64, 67, 72]),  # C final resolve
    ]
    for offset, dur, notes in chords:
        for n in notes:
            add_tone(
                buf,
                t0 + offset,
                dur,
                midi_to_hz(n),
                amp=0.14,
                attack_s=0.03,
                decay_tau=0.75,
                harmonics=((1, 1.0), (2, 0.14)),
            )

    # Cheerful marimba/bell corporate helpline motif
    melody = [
        (0.00, 0.30, 72),  # C5
        (0.28, 0.30, 76),  # E5
        (0.56, 0.32, 79),  # G5
        (0.85, 0.30, 81),  # A5
        (1.13, 0.30, 76),  # E5
        (1.41, 0.32, 72),  # C5
        (1.70, 0.30, 77),  # F5
        (1.98, 0.30, 81),  # A5
        (2.26, 0.32, 79),  # G5
        (2.55, 0.28, 79),  # G5
        (2.83, 0.28, 77),  # F5
        (3.11, 0.30, 74),  # D5
        (3.40, 0.45, 72),  # C5
        (3.60, 0.80, 79),  # G5 chime
        (3.80, 0.65, 84),  # C6 sparkle
    ]
    for offset, dur, note in melody:
        add_tone(
            buf,
            t0 + offset,
            dur,
            midi_to_hz(note),
            amp=0.30,
            attack_s=0.008,
            decay_tau=0.28,
            harmonics=((1, 1.0), (2, 0.20), (3, 0.05)),
        )

    # Ensure clean trailing silence before voice response starts
    tail_start = int((DURATION_S - TAIL_SILENCE_S) * SAMPLE_RATE)
    fade_len = int(0.08 * SAMPLE_RATE)
    for i in range(fade_len):
        idx = tail_start - fade_len + i
        if 0 <= idx < total_samples:
            buf[idx] *= 1.0 - (i / fade_len)
    for idx in range(max(0, tail_start), total_samples):
        buf[idx] = 0.0

    # Peak-normalize cleanly to TARGET_PEAK
    peak = max((abs(s) for s in buf), default=0.0)
    if peak > 0.0:
        scale = TARGET_PEAK / peak
        buf = [s * scale for s in buf]

    return buf


def write_wav(path: Path, samples: list[float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = bytearray()
    for s in samples:
        clamped = max(-1.0, min(1.0, s))
        pcm.extend(struct.pack("<h", int(round(clamped * 32767.0))))
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            with wave.open(fh, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(SAMPLE_RATE)
                wf.writeframes(bytes(pcm))
        os.chmod(tmp_path, 0o644)
        os.replace(str(tmp_path), str(path))
        tmp_path = None
    finally:
        if tmp_path is not None and (tmp_path.exists() or tmp_path.is_symlink()):
            tmp_path.unlink()


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    out_path = repo_root / "audio" / "jingle.wav"
    samples = build_jingle()
    write_wav(out_path, samples)
    print(f"Wrote {out_path} ({len(samples) / SAMPLE_RATE:.2f}s, {SAMPLE_RATE} Hz mono 16-bit)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
