#!/usr/bin/env python3
"""Synthesize a classic 1000 Hz voicemail beep WAV for 8 kHz mono telephony."""

from __future__ import annotations

import math
import os
import struct
import tempfile
import wave
from pathlib import Path

SAMPLE_RATE = 8000
FREQ_HZ = 1000.0
LEAD_S = 0.05
TONE_S = 0.45
TAIL_S = 0.05
FADE_S = 0.01
AMPLITUDE = 0.50  # ~-6 dBFS


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    out_path = repo_root / "audio" / "beep.wav"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    lead_n = int(LEAD_S * SAMPLE_RATE)
    tone_n = int(TONE_S * SAMPLE_RATE)
    tail_n = int(TAIL_S * SAMPLE_RATE)
    fade_n = int(FADE_S * SAMPLE_RATE)

    pcm = bytearray()
    pcm.extend(b"\x00\x00" * lead_n)
    for i in range(tone_n):
        env = 1.0
        if i < fade_n:
            env = 0.5 * (1.0 - math.cos(math.pi * i / fade_n))
        elif i >= tone_n - fade_n:
            rem = max(0.0, (tone_n - 1 - i) / fade_n)
            env = 0.5 * (1.0 - math.cos(math.pi * rem))
        sample = AMPLITUDE * env * math.sin(2.0 * math.pi * FREQ_HZ * (i / SAMPLE_RATE))
        pcm.extend(struct.pack("<h", int(round(sample * 32767.0))))
    pcm.extend(b"\x00\x00" * tail_n)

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
                wf.writeframes(bytes(pcm))
        os.chmod(tmp_path, 0o644)
        os.replace(str(tmp_path), str(out_path))
        tmp_path = None
    finally:
        if tmp_path is not None and (tmp_path.exists() or tmp_path.is_symlink()):
            tmp_path.unlink()

    total_s = (lead_n + tone_n + tail_n) / SAMPLE_RATE
    print(f"Wrote {out_path} ({total_s:.2f}s, {SAMPLE_RATE} Hz mono 16-bit)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
