#!/usr/bin/env python3
"""Headless two-path complaint helpline controller for baresip's ctrl_tcp interface.

Listens for incoming SIP calls over baresip's netstring-framed JSON TCP socket,
concatenates audio/jingle.wav + audio/welcome.wav with either:
  - reject path:    random clip from audio/reject/
  - voicemail path: audio/prompt-beep.wav + audio/beep.wav + pause + random clip from audio/ack/
writes the combined PCM WAV atomically for baresip's aufile module, accepts the
call, and hangs up once playback finishes. During configured quiet hours,
concurrent callers are placed in a FIFO hold queue with hold-prompt + hold-music
and promoted via per-call WAVs once the active call closes.
"""

from __future__ import annotations

import argparse
from datetime import datetime, time as dt_time
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import random
import re
import shutil
import signal
import socket
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Callable, Sequence
from zoneinfo import ZoneInfo

LOG = logging.getLogger("complaint-helpline")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4444
DEFAULT_OUTPUT_WAV = Path("/run/complaint-helpline/current.wav")
DEFAULT_HANGUP_GRACE_S = 0.8
DEFAULT_HANGUP_FALLBACK_S = 3.0
DEFAULT_PAUSE_SECONDS = 5.0
DEFAULT_QUIET_START = dt_time(1, 0)
DEFAULT_QUIET_END = dt_time(10, 0)
DEFAULT_TIMEZONE = "Europe/Berlin"
DEFAULT_MAX_HOLD_QUEUE = 3
DEFAULT_HOLD_LOOPS = 8
MAX_NETSTRING_BYTES = 1_048_576
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _sanitize_log_text(value: object, max_len: int = 200) -> str:
    """Strip control/escape characters and bound length before logging."""
    cleaned = _CTRL_CHARS_RE.sub("?", str(value))
    if len(cleaned) > max_len:
        return cleaned[:max_len] + "..."
    return cleaned


def _normalize_call_id(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def parse_hhmm(value: str) -> dt_time:
    """Parse an HH:MM (24-hour) wall-clock time string."""
    parts = value.strip().split(":")
    if (
        len(parts) != 2
        or not (parts[0].isascii() and parts[0].isdigit())
        or not (parts[1].isascii() and parts[1].isdigit())
    ):
        raise ValueError(f"Invalid HH:MM time: {value!r}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Out-of-range HH:MM time: {value!r}")
    return dt_time(hour, minute)


def is_quiet_hours(
    now: datetime | None = None,
    start: dt_time = DEFAULT_QUIET_START,
    end: dt_time = DEFAULT_QUIET_END,
    tz_name: str = DEFAULT_TIMEZONE,
) -> bool:
    """Return True if now (in tz_name) falls within [start, end)."""
    if start == end:
        return False
    tz = ZoneInfo(tz_name)
    if now is None:
        local_dt = datetime.now(tz)
    elif now.tzinfo is None:
        local_dt = now.replace(tzinfo=tz)
    else:
        local_dt = now.astimezone(tz)
    cur = local_dt.time()
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def _unlink_quietly(path: Path | None) -> None:
    if path is None:
        return
    try:
        if path.exists() or path.is_symlink():
            path.unlink()
    except OSError:
        pass


def _copy_file_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=dst.parent, prefix=f".{dst.name}.", suffix=".tmp", delete=False
        ) as dst_fh:
            tmp_path = Path(dst_fh.name)
            with src.open("rb") as src_fh:
                shutil.copyfileobj(src_fh, dst_fh)
        os.chmod(tmp_path, 0o640)
        os.replace(str(tmp_path), str(dst))
        tmp_path = None
    finally:
        _unlink_quietly(tmp_path)


def encode_netstring(payload: dict) -> bytes:
    """Encode a JSON-serializable dict as a netstring."""
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return f"{len(raw)}:".encode("ascii") + raw + b","


class NetstringStreamDecoder:
    """Incremental decoder for netstring-framed UTF-8 messages."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        self._buf.extend(chunk)
        messages: list[bytes] = []
        while True:
            colon = self._buf.find(b":")
            if colon == -1:
                if len(self._buf) > MAX_NETSTRING_BYTES:
                    self._buf.clear()
                    raise ValueError("Netstring header exceeded maximum buffer size")
                break
            length_bytes = self._buf[:colon]
            if not length_bytes.isdigit():
                bad_len = len(length_bytes)
                self._buf.clear()
                raise ValueError(f"Invalid netstring length prefix ({bad_len} bytes)")
            length = int(length_bytes)
            if length > MAX_NETSTRING_BYTES:
                self._buf.clear()
                raise ValueError(
                    f"Netstring frame length {length} exceeds maximum {MAX_NETSTRING_BYTES}"
                )
            end = colon + 1 + length
            if len(self._buf) < end + 1:
                break
            if self._buf[end : end + 1] != b",":
                self._buf.clear()
                raise ValueError("Missing trailing comma in netstring frame")
            messages.append(bytes(self._buf[colon + 1 : end]))
            del self._buf[: end + 1]
        return messages


def list_wav_files(audio_dir: Path) -> list[Path]:
    """Return sorted list of .wav files in audio_dir."""
    if not audio_dir.is_dir():
        return []
    return sorted(
        p for p in audio_dir.iterdir() if p.is_file() and p.suffix.lower() == ".wav"
    )


def choose_response(
    files: list[Path],
    last_played: Path | None = None,
    rng: random.Random | None = None,
) -> Path:
    """Choose a random WAV file, avoiding repeating last_played when len > 1."""
    if not files:
        raise ValueError("No WAV files available")
    chooser = rng or random
    candidates = files
    if len(files) > 1 and last_played is not None:
        filtered = [p for p in files if p != last_played]
        if filtered:
            candidates = filtered
    return chooser.choice(candidates)


def build_audio_sequence(
    output_path: Path,
    segments: Sequence[Path | float],
) -> float:
    """Concatenate WAV file paths and silence durations (floats, in seconds).

    All WAV segments must share identical (nchannels, sampwidth, framerate).
    Writes atomically via NamedTemporaryFile in output_path.parent and returns
    the total duration in seconds.
    """
    if not segments:
        raise ValueError("No audio segments provided")

    fmt: tuple[int, int, int] | None = None
    chunks: list[tuple[str, Path | float]] = []
    for seg in segments:
        if isinstance(seg, (int, float)):
            if seg > 0:
                chunks.append(("silence", float(seg)))
        else:
            with wave.open(str(seg), "rb") as wf:
                seg_fmt = (wf.getnchannels(), wf.getsampwidth(), wf.getframerate())
                if seg_fmt[2] <= 0:
                    raise ValueError(f"Invalid sample rate {seg_fmt[2]} in {seg}")
                if fmt is None:
                    fmt = seg_fmt
                elif seg_fmt != fmt:
                    raise ValueError(
                        f"Incompatible WAV format {seg_fmt} in {seg}; expected {fmt}"
                    )
            chunks.append(("wav", seg))

    if fmt is None:
        raise ValueError("Audio sequence must contain at least one WAV file")

    nchannels, sampwidth, framerate = fmt
    bytes_per_frame = nchannels * sampwidth
    total_frames = 0

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            with wave.open(fh, "wb") as owf:
                owf.setnchannels(nchannels)
                owf.setsampwidth(sampwidth)
                owf.setframerate(framerate)
                for kind, value in chunks:
                    if kind == "wav":
                        assert isinstance(value, Path)
                        with wave.open(str(value), "rb") as rwf:
                            owf.writeframes(rwf.readframes(rwf.getnframes()))
                            total_frames += rwf.getnframes()
                    else:
                        assert isinstance(value, float)
                        silence_frames = int(round(value * framerate))
                        if silence_frames > 0:
                            owf.writeframes(b"\x00" * (silence_frames * bytes_per_frame))
                            total_frames += silence_frames
        os.chmod(tmp_path, 0o640)
        os.replace(str(tmp_path), str(output_path))
        tmp_path = None
    finally:
        _unlink_quietly(tmp_path)

    return total_frames / float(framerate)


def _is_event_message(msg: dict) -> bool:
    ev = msg.get("event")
    return ev is True or str(ev).lower() == "true"


class HelplineController:
    """Manages two-path call state, hold queue, and ctrl_tcp commands."""

    def __init__(
        self,
        audio_dir: Path,
        output_path: Path,
        send_command: Callable[[str, str, str], None],
        hangup_grace_s: float = DEFAULT_HANGUP_GRACE_S,
        pause_seconds: float = DEFAULT_PAUSE_SECONDS,
        rng: random.Random | None = None,
        quiet_start: dt_time = DEFAULT_QUIET_START,
        quiet_end: dt_time = DEFAULT_QUIET_END,
        timezone: str = DEFAULT_TIMEZONE,
        max_hold_queue: int = DEFAULT_MAX_HOLD_QUEUE,
        hold_loops: int = DEFAULT_HOLD_LOOPS,
        clock: Callable[[], datetime] | None = None,
        hangup_fallback_s: float = DEFAULT_HANGUP_FALLBACK_S,
    ) -> None:
        if output_path.name == "hold.wav":
            raise ValueError("output_path must not be named 'hold.wav'")
        # Validate timezone eagerly at startup instead of waiting for a 2nd caller.
        self._tz = ZoneInfo(timezone)
        self.audio_dir = audio_dir
        self.output_path = output_path
        self.hold_output_path = self.output_path.with_name("hold.wav")
        self.pause_seconds = max(0.0, pause_seconds)
        self.send_command = send_command
        self.hangup_grace_s = max(0.0, hangup_grace_s)
        self.hangup_fallback_s = max(0.1, hangup_fallback_s)
        self.rng = rng or random.Random()
        self.quiet_start = quiet_start
        self.quiet_end = quiet_end
        self.timezone = timezone
        self.max_hold_queue = max(0, max_hold_queue)
        self.hold_loops = max(1, hold_loops)
        self.clock = clock

        self._lock = threading.Lock()
        self._closed = False
        self._last_reject: Path | None = None
        self._last_ack: Path | None = None
        self._call_seq = 0
        self._active_call_id: str | None = None
        self._active_call_seq: int | None = None
        self._active_clip: Path | None = None
        self._active_started_at: float | None = None
        self._active_wav_path: Path | None = None
        self._closing_call_id: str | None = None
        self._hold_queue: list[dict] = []
        self._pending_promote: dict | None = None
        self._inflight: dict[str, dict] = {}
        self._hangup_timer: threading.Timer | None = None
        self._fallback_timer: threading.Timer | None = None
        self._token_seq = 0

    def _is_quiet_now(self) -> bool:
        now = self.clock() if self.clock is not None else None
        return is_quiet_hours(
            now=now,
            start=self.quiet_start,
            end=self.quiet_end,
            tz_name=self.timezone,
        )

    def _hold_segments(self) -> list[Path]:
        unit = [
            p
            for name in ("hold-prompt.wav", "hold-music.wav")
            if (p := self.audio_dir / name).is_file()
        ]
        if not unit:
            return []
        return unit * self.hold_loops

    def _ensure_hold_wav(self) -> float | None:
        segments = self._hold_segments()
        if not segments:
            return None
        if not self.hold_output_path.is_file():
            return build_audio_sequence(self.hold_output_path, segments)
        return None

    def _prefix_segments(self) -> list[Path]:
        return [
            p
            for name in ("jingle.wav", "welcome.wav")
            if (p := self.audio_dir / name).is_file()
        ]

    def _build_call_segments(
        self, chosen_path: str | None = None
    ) -> tuple[str, Path, list[Path | float]]:
        reject_files = list_wav_files(self.audio_dir / "reject")
        ack_files = list_wav_files(self.audio_dir / "ack")
        if not reject_files and not ack_files:
            raise ValueError(f"No WAV files in {self.audio_dir}/reject or /ack")

        if chosen_path is None:
            if reject_files and ack_files:
                chosen_path = self.rng.choice(("reject", "voicemail"))
            elif reject_files:
                chosen_path = "reject"
            else:
                chosen_path = "voicemail"

        segments: list[Path | float] = list(self._prefix_segments())
        if chosen_path == "reject":
            clip = choose_response(reject_files, self._last_reject, rng=self.rng)
            self._last_reject = clip
            segments.append(clip)
        else:
            clip = choose_response(ack_files, self._last_ack, rng=self.rng)
            self._last_ack = clip
            for name in ("prompt-beep.wav", "beep.wav"):
                p = self.audio_dir / name
                if p.is_file():
                    segments.append(p)
            if self.pause_seconds > 0:
                segments.append(self.pause_seconds)
            segments.append(clip)
        return chosen_path, clip, segments

    def _next_token(self, prefix: str) -> str:
        self._token_seq += 1
        return f"{prefix}-{self._token_seq}"

    def _cancel_timer_locked(self) -> None:
        if self._hangup_timer is not None:
            self._hangup_timer.cancel()
            self._hangup_timer = None

    def _cancel_fallback_timer_locked(self) -> None:
        if self._fallback_timer is not None:
            self._fallback_timer.cancel()
            self._fallback_timer = None

    def _clear_active_call_locked(self) -> None:
        self._cancel_timer_locked()
        self._cancel_fallback_timer_locked()
        wav_path = self._active_wav_path
        self._active_call_id = None
        self._active_call_seq = None
        self._active_clip = None
        self._active_started_at = None
        self._active_wav_path = None
        self._closing_call_id = None
        if wav_path is not None and wav_path != self.output_path:
            _unlink_quietly(wav_path)

    def _cleanup_stale_call_wavs(self) -> None:
        parent = self.output_path.parent
        if not parent.is_dir():
            return
        for entry in parent.iterdir():
            if (
                entry.is_file()
                and entry.name.startswith("call-")
                and entry.suffix == ".wav"
            ):
                _unlink_quietly(entry)

    def _track_inflight_locked(
        self, token: str, cmd: str, call_id: str, seq: int | None
    ) -> None:
        self._inflight[token] = {"cmd": cmd, "call_id": call_id, "seq": seq}

    def prime_audio(self) -> None:
        """Ensure the aufile output WAV and looped hold WAV exist on startup."""
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self._cleanup_stale_call_wavs()

        hold_segments = self._hold_segments()
        hold_info = "none"
        if hold_segments:
            hold_dur = build_audio_sequence(self.hold_output_path, hold_segments)
            hold_info = f"{hold_dur:.1f}s ({self.hold_loops} loops)"

        reject_files = list_wav_files(self.audio_dir / "reject")
        ack_files = list_wav_files(self.audio_dir / "ack")
        if not reject_files and not ack_files:
            LOG.warning(
                "No WAV files found in %s/reject or %s/ack yet",
                self.audio_dir,
                self.audio_dir,
            )
            return
        primer = reject_files[0] if reject_files else ack_files[0]
        segments: list[Path | float] = list(self._prefix_segments()) + [primer]
        duration = build_audio_sequence(self.output_path, segments)
        LOG.info(
            "Primed %s (two-path mode: reject=%d, ack=%d, pause=%.1fs, sample=%.2fs, hold=%s, quiet=%s-%s %s)",
            self.output_path,
            len(reject_files),
            len(ack_files),
            self.pause_seconds,
            duration,
            hold_info,
            self.quiet_start.strftime("%H:%M"),
            self.quiet_end.strftime("%H:%M"),
            self.timezone,
        )

    def handle_message(self, msg: dict) -> None:
        if not isinstance(msg, dict):
            return
        if not _is_event_message(msg):
            if msg.get("response"):
                self._on_response(msg)
            return

        event_type = msg.get("type")
        if event_type == "CALL_INCOMING":
            self._on_call_incoming(msg)
        elif event_type == "CALL_ESTABLISHED":
            call_id = _normalize_call_id(msg.get("id"))
            with self._lock:
                if call_id == self._active_call_id and self._active_call_seq is not None:
                    LOG.info("Call #%d established", self._active_call_seq)
                else:
                    for entry in self._hold_queue:
                        if entry["id"] == call_id:
                            LOG.info("Call #%d established", entry["seq"])
                            break
        elif event_type == "CALL_CLOSED":
            self._on_call_closed(msg)
        elif event_type in ("REGISTER_OK", "REGISTER_FAIL", "UNREGISTERING"):
            detail = _sanitize_log_text(msg.get("param", msg.get("accountaor", "")))
            LOG.info("Registration event: %s (%s)", event_type, detail)

    def _on_response(self, msg: dict) -> None:
        token = _sanitize_log_text(msg.get("token", ""), max_len=64)
        ok = msg.get("ok")
        # Never log raw msg/"data" as baresip responses can include caller URIs or AORs.
        LOG.debug("Response: token=%s ok=%s", token, ok)
        if not token:
            return

        with self._lock:
            if self._closed:
                return
            info = self._inflight.pop(token, None)
            if info is None:
                return
            cmd = info["cmd"]
            call_id = info["call_id"]
            seq = info["seq"]

            if cmd == "callfind":
                pending = self._pending_promote
                if pending is None or pending["find_token"] != token:
                    return
                if ok is False:
                    LOG.warning(
                        "Call #%d callfind failed (token=%s); skipping promotion",
                        pending["seq"],
                        token,
                    )
                    _unlink_quietly(pending["wav_path"])
                    self._pending_promote = None
                    self._promote_next_held_locked()
                    return
                self._finish_promote_locked(pending)
                return

            if ok is not False:
                return

            LOG.warning(
                "Command %s failed for Call #%s (token=%s)",
                cmd,
                seq if seq is not None else "?",
                token,
            )
            if cmd == "accept":
                if call_id == self._active_call_id:
                    self._clear_active_call_locked()
                    self._promote_next_held_locked()
                else:
                    self._hold_queue = [
                        e for e in self._hold_queue if e["id"] != call_id
                    ]
            elif cmd == "ausrc":
                if call_id == self._active_call_id:
                    try:
                        self.send_command("hangup", call_id, self._next_token("err"))
                    except OSError:
                        pass
                    self._clear_active_call_locked()
                    self._promote_next_held_locked()

    def _finish_promote_locked(self, pending: dict) -> None:
        self._pending_promote = None
        call_id = pending["id"]
        seq = pending["seq"]
        waited = pending["waited"]
        chosen_path = pending["chosen_path"]
        clip = pending["clip"]
        duration = pending["duration"]
        wav_path: Path = pending["wav_path"]

        ausrc_token = self._next_token("ausrc")
        try:
            self.send_command("ausrc", f"aufile,{wav_path}", ausrc_token)
        except OSError as exc:
            LOG.warning("Call #%d ausrc send failed: %s", seq, exc)
            _unlink_quietly(wav_path)
            return

        self._active_call_id = call_id
        self._active_call_seq = seq
        self._active_clip = clip
        self._active_started_at = time.monotonic()
        self._active_wav_path = wav_path
        self._closing_call_id = None
        self._cancel_timer_locked()
        self._cancel_fallback_timer_locked()
        self._track_inflight_locked(ausrc_token, "ausrc", call_id, seq)

        wait_s = max(0.5, duration + self.hangup_grace_s)
        LOG.info(
            "Call #%d promoted from hold (waited=%.2fs) -> playing path=%s clip=%s (%.2fs)",
            seq,
            waited,
            chosen_path,
            clip.name,
            duration,
        )
        timer = threading.Timer(wait_s, self._on_hangup_timer, args=(call_id, seq))
        timer.daemon = True
        self._hangup_timer = timer
        timer.start()

    def _on_call_incoming(self, msg: dict) -> None:
        call_id = _normalize_call_id(msg.get("id"))

        with self._lock:
            if self._closed:
                return
            if not call_id:
                LOG.warning("Ignoring CALL_INCOMING with empty call id")
                return

            if (
                call_id == self._active_call_id
                or (
                    self._pending_promote is not None
                    and call_id == self._pending_promote["id"]
                )
                or any(entry["id"] == call_id for entry in self._hold_queue)
            ):
                return

            line_busy = (
                self._active_call_id is not None or self._pending_promote is not None
            )
            if line_busy:
                quiet = self._is_quiet_now()
                hold_available = bool(self._hold_segments())
                if (
                    quiet
                    and hold_available
                    and len(self._hold_queue) < self.max_hold_queue
                ):
                    try:
                        self._ensure_hold_wav()
                        _copy_file_atomic(self.hold_output_path, self.output_path)
                    except Exception as exc:
                        LOG.exception("Failed preparing hold audio: %s", exc)
                        try:
                            self.send_command(
                                "hangup", call_id, self._next_token("err")
                            )
                        except OSError:
                            pass
                        return

                    next_seq = self._call_seq + 1
                    hold_token = self._next_token("hold")
                    try:
                        self.send_command("accept", call_id, hold_token)
                    except OSError as exc:
                        LOG.warning("Hold accept send failed: %s", exc)
                        return

                    self._call_seq = next_seq
                    self._hold_queue.append(
                        {
                            "id": call_id,
                            "seq": next_seq,
                            "queued_at": time.monotonic(),
                        }
                    )
                    self._track_inflight_locked(hold_token, "accept", call_id, next_seq)
                    LOG.info(
                        "Call #%d received -> placed on hold (queue=%d)",
                        next_seq,
                        len(self._hold_queue),
                    )
                    return

                if not quiet:
                    LOG.info(
                        "Ignoring concurrent incoming call (busy, escalation -> forward timeout)"
                    )
                    return

                reason = "hold-queue-full" if hold_available else "no-hold-audio"
                LOG.info("Rejecting concurrent incoming call (busy, %s)", reason)
                try:
                    self.send_command("hangup", call_id, self._next_token("busy"))
                except OSError as exc:
                    LOG.warning("Busy reject send failed: %s", exc)
                return

            try:
                chosen_path, clip, segments = self._build_call_segments()
                duration = build_audio_sequence(self.output_path, segments)
            except Exception as exc:
                LOG.exception("Failed preparing call audio: %s", exc)
                try:
                    self.send_command("hangup", call_id, self._next_token("err"))
                except OSError:
                    pass
                return

            next_seq = self._call_seq + 1
            accept_token = self._next_token("accept")
            try:
                self.send_command("accept", call_id, accept_token)
            except OSError as exc:
                LOG.warning("Accept send failed: %s", exc)
                return

            self._call_seq = next_seq
            self._active_call_id = call_id
            self._active_call_seq = next_seq
            self._active_clip = clip
            self._active_started_at = time.monotonic()
            self._active_wav_path = None
            self._closing_call_id = None
            self._cancel_timer_locked()
            self._cancel_fallback_timer_locked()
            self._track_inflight_locked(accept_token, "accept", call_id, next_seq)

            wait_s = max(0.5, duration + self.hangup_grace_s)
            LOG.info(
                "Call #%d received -> playing path=%s clip=%s (%.2fs)",
                next_seq,
                chosen_path,
                clip.name,
                duration,
            )
            timer = threading.Timer(wait_s, self._on_hangup_timer, args=(call_id, next_seq))
            timer.daemon = True
            self._hangup_timer = timer
            timer.start()

    def _promote_next_held_locked(self) -> None:
        while (
            not self._closed
            and self._hold_queue
            and self._active_call_id is None
            and self._pending_promote is None
        ):
            entry = self._hold_queue.pop(0)
            call_id = entry["id"]
            seq = entry["seq"]
            waited = max(0.0, time.monotonic() - entry["queued_at"])
            call_wav = self.output_path.with_name(f"call-{seq}.wav")

            try:
                chosen_path, clip, segments = self._build_call_segments()
                duration = build_audio_sequence(call_wav, segments)
            except Exception as exc:
                LOG.exception("Failed preparing audio for held Call #%d: %s", seq, exc)
                _unlink_quietly(call_wav)
                try:
                    self.send_command("hangup", call_id, self._next_token("err"))
                except OSError:
                    break
                continue

            find_token = self._next_token("find")
            try:
                self.send_command("callfind", call_id, find_token)
            except OSError as exc:
                LOG.warning("Call #%d callfind send failed: %s", seq, exc)
                _unlink_quietly(call_wav)
                break

            self._pending_promote = {
                "id": call_id,
                "seq": seq,
                "waited": waited,
                "chosen_path": chosen_path,
                "clip": clip,
                "duration": duration,
                "wav_path": call_wav,
                "find_token": find_token,
            }
            self._track_inflight_locked(find_token, "callfind", call_id, seq)
            return

    def _on_hangup_timer(self, call_id: str, seq: int) -> None:
        with self._lock:
            if self._closed or self._active_call_id != call_id:
                return
            self._hangup_timer = None
            LOG.info("Call #%d clip finished; hanging up", seq)
            try:
                self.send_command("hangup", call_id, self._next_token("hangup"))
            except OSError as exc:
                LOG.warning("Call #%d hangup send failed: %s", seq, exc)
                self._clear_active_call_locked()
                self._promote_next_held_locked()
                return

            # Keep active call tracked briefly so CALL_CLOSED logs Call #N ended
            # and triggers FIFO promotion cleanly.
            self._closing_call_id = call_id
            self._cancel_fallback_timer_locked()
            fb = threading.Timer(
                self.hangup_fallback_s, self._on_hangup_fallback, args=(call_id, seq)
            )
            fb.daemon = True
            self._fallback_timer = fb
            fb.start()

    def _on_hangup_fallback(self, call_id: str, seq: int) -> None:
        with self._lock:
            if (
                self._closed
                or self._active_call_id != call_id
                or self._closing_call_id != call_id
            ):
                return
            self._fallback_timer = None
            LOG.warning(
                "Call #%d did not emit CALL_CLOSED after hangup; clearing state", seq
            )
            self._clear_active_call_locked()
            self._promote_next_held_locked()

    def _on_call_closed(self, msg: dict) -> None:
        call_id = _normalize_call_id(msg.get("id"))
        with self._lock:
            if self._closed:
                return

            if (
                self._pending_promote is not None
                and call_id
                and self._pending_promote["id"] == call_id
            ):
                pending = self._pending_promote
                self._pending_promote = None
                _unlink_quietly(pending["wav_path"])
                LOG.info(
                    "Call #%d left hold queue (waited=%.2fs)",
                    pending["seq"],
                    pending["waited"],
                )
                self._promote_next_held_locked()
                return

            for idx, entry in enumerate(self._hold_queue):
                if call_id and entry["id"] == call_id:
                    self._hold_queue.pop(idx)
                    waited = max(0.0, time.monotonic() - entry["queued_at"])
                    LOG.info(
                        "Call #%d left hold queue (waited=%.2fs)",
                        entry["seq"],
                        waited,
                    )
                    return

            allow_empty_match = (
                not call_id
                and not self._hold_queue
                and self._pending_promote is None
            )
            if self._active_call_id is not None and (
                (call_id and self._active_call_id == call_id) or allow_empty_match
            ):
                elapsed = (
                    time.monotonic() - self._active_started_at
                    if self._active_started_at is not None
                    else 0.0
                )
                clip_name = self._active_clip.name if self._active_clip else "none"
                seq = self._active_call_seq if self._active_call_seq is not None else 0
                LOG.info(
                    "Call #%d ended (clip=%s elapsed=%.2fs)",
                    seq,
                    clip_name,
                    elapsed,
                )
                self._clear_active_call_locked()
                self._promote_next_held_locked()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._cancel_timer_locked()
            self._cancel_fallback_timer_locked()
            call_ids: list[str] = []
            if self._active_call_id:
                call_ids.append(self._active_call_id)
            if self._pending_promote is not None:
                call_ids.append(self._pending_promote["id"])
                _unlink_quietly(self._pending_promote["wav_path"])
                self._pending_promote = None
            for entry in self._hold_queue:
                call_ids.append(entry["id"])
            self._hold_queue.clear()
            self._inflight.clear()
            wav_path = self._active_wav_path
            self._active_call_id = None
            self._active_call_seq = None
            self._active_clip = None
            self._active_started_at = None
            self._active_wav_path = None
            self._closing_call_id = None

            for cid in call_ids:
                try:
                    self.send_command("hangup", cid, self._next_token("shutdown"))
                except OSError:
                    pass
            if wav_path is not None and wav_path != self.output_path:
                _unlink_quietly(wav_path)


def run_client(
    host: str,
    port: int,
    audio_dir: Path,
    output_path: Path,
    hangup_grace_s: float,
    pause_seconds: float = DEFAULT_PAUSE_SECONDS,
    quiet_start: dt_time = DEFAULT_QUIET_START,
    quiet_end: dt_time = DEFAULT_QUIET_END,
    timezone: str = DEFAULT_TIMEZONE,
    max_hold_queue: int = DEFAULT_MAX_HOLD_QUEUE,
    hold_loops: int = DEFAULT_HOLD_LOOPS,
) -> int:
    stop_event = threading.Event()
    received_signal: list[int] = []

    def _handle_signal(signum: int, _frame: object) -> None:
        # Avoid logging inside signal handlers (non-reentrant BufferedWriter).
        if not received_signal:
            received_signal.append(signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    primed = False
    backoff = 1.0
    while not stop_event.is_set():
        sock_lock = threading.Lock()
        sock: socket.socket | None = None

        def send_command(command: str, params: str = "", token: str = "") -> None:
            payload = {"command": command, "params": params}
            if token:
                payload["token"] = token
            data = encode_netstring(payload)
            with sock_lock:
                if sock is None:
                    raise ConnectionError("ctrl_tcp socket is not connected")
                sock.sendall(data)

        controller = HelplineController(
            audio_dir=audio_dir,
            output_path=output_path,
            send_command=send_command,
            hangup_grace_s=hangup_grace_s,
            pause_seconds=pause_seconds,
            quiet_start=quiet_start,
            quiet_end=quiet_end,
            timezone=timezone,
            max_hold_queue=max_hold_queue,
            hold_loops=hold_loops,
        )

        if not primed:
            try:
                controller.prime_audio()
                primed = True
            except Exception as exc:
                LOG.exception("Failed priming audio: %s (retrying in %.1fs)", exc, backoff)
                stop_event.wait(backoff)
                backoff = min(backoff * 2.0, 15.0)
                continue

        try:
            LOG.info("Connecting to baresip ctrl_tcp at %s:%d", host, port)
            sock = socket.create_connection((host, port), timeout=5.0)
            sock.settimeout(1.0)
            backoff = 1.0
            LOG.info("Connected to baresip ctrl_tcp")
            send_command("reginfo", "", "init-reginfo")

            decoder = NetstringStreamDecoder()
            while not stop_event.is_set():
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    raise ConnectionError("baresip closed ctrl_tcp connection")
                for raw_msg in decoder.feed(chunk):
                    try:
                        msg = json.loads(raw_msg.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        LOG.warning("Ignoring malformed JSON frame: %s", exc)
                        continue
                    controller.handle_message(msg)
        except (OSError, ValueError) as exc:
            if not stop_event.is_set():
                LOG.warning(
                    "ctrl_tcp connection error: %s (retrying in %.1fs)", exc, backoff
                )
        finally:
            controller.shutdown()
            with sock_lock:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                    sock = None

        if not stop_event.is_set():
            stop_event.wait(backoff)
            backoff = min(backoff * 2.0, 15.0)

    if received_signal:
        LOG.info("Received signal %d, shutting down", received_signal[0])
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="EventPhone complaint helpline controller")
    parser.add_argument("--host", default=DEFAULT_HOST, help="baresip ctrl_tcp host")
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help="baresip ctrl_tcp port"
    )
    parser.add_argument(
        "--audio-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "audio",
        help="Audio directory containing jingle/welcome/prompt-beep/beep.wav, reject/, and ack/",
    )
    parser.add_argument(
        "--pause-seconds",
        type=float,
        default=DEFAULT_PAUSE_SECONDS,
        help="Seconds of silence after beep in voicemail path",
    )
    parser.add_argument(
        "--output-wav",
        type=Path,
        default=DEFAULT_OUTPUT_WAV,
        help="Combined WAV path read by baresip's aufile module",
    )
    parser.add_argument(
        "--hangup-grace",
        type=float,
        default=DEFAULT_HANGUP_GRACE_S,
        help="Extra seconds after WAV duration before hanging up",
    )
    parser.add_argument(
        "--quiet-start",
        type=parse_hhmm,
        default=DEFAULT_QUIET_START,
        help="Start of quiet hours hold queue (HH:MM, default 01:00)",
    )
    parser.add_argument(
        "--quiet-end",
        type=parse_hhmm,
        default=DEFAULT_QUIET_END,
        help="End of quiet hours hold queue (HH:MM, default 10:00)",
    )
    parser.add_argument(
        "--timezone",
        default=DEFAULT_TIMEZONE,
        help="IANA timezone for quiet hours (default Europe/Berlin)",
    )
    parser.add_argument(
        "--max-hold-queue",
        type=int,
        default=DEFAULT_MAX_HOLD_QUEUE,
        help="Maximum concurrent held callers during quiet hours (default 3)",
    )
    parser.add_argument(
        "--hold-loops",
        type=int,
        default=DEFAULT_HOLD_LOOPS,
        help="Number of prompt+music loops pre-assembled into hold.wav (default 8)",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="Optional append-only rotating log file path",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    args = parser.parse_args()
    # Validate timezone immediately so bad CLI flags fail before entering run_client.
    ZoneInfo(args.timezone)
    return args


def configure_logging(log_file: Path | None = None, verbose: bool = False) -> None:
    """Configure stdout logging and optional bounded append-only file logging."""
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                log_file,
                mode="a",
                maxBytes=LOG_MAX_BYTES,
                backupCount=LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
        )
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def main() -> int:
    args = parse_args()
    configure_logging(log_file=args.log_file, verbose=args.verbose)
    return run_client(
        host=args.host,
        port=args.port,
        audio_dir=args.audio_dir,
        output_path=args.output_wav,
        hangup_grace_s=args.hangup_grace,
        pause_seconds=args.pause_seconds,
        quiet_start=args.quiet_start,
        quiet_end=args.quiet_end,
        timezone=args.timezone,
        max_hold_queue=args.max_hold_queue,
        hold_loops=args.hold_loops,
    )


if __name__ == "__main__":
    raise SystemExit(main())
