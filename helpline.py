#!/usr/bin/env python3
"""Headless two-path complaint helpline controller for baresip's ctrl_tcp interface.

Listens for incoming SIP calls over baresip's netstring-framed JSON TCP socket,
concatenates audio/jingle.wav + audio/welcome.wav with either:
  - reject path:    random clip from audio/reject/
  - voicemail path: audio/prompt-beep.wav + audio/beep.wav + pause + random clip from audio/ack/
writes the combined PCM WAV atomically for baresip's aufile module, accepts the
call, and hangs up once playback finishes.
"""

from __future__ import annotations

import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import random
import signal
import socket
import threading
import time
import wave
from pathlib import Path
from typing import Callable, Sequence

LOG = logging.getLogger("complaint-helpline")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4444
DEFAULT_OUTPUT_WAV = Path("/var/lib/complaint-helpline/current.wav")
DEFAULT_HANGUP_GRACE_S = 0.8
DEFAULT_PAUSE_SECONDS = 5.0
MAX_NETSTRING_BYTES = 1_048_576
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3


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
                self._buf.clear()
                raise ValueError(f"Invalid netstring length prefix: {length_bytes!r}")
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
    Writes atomically via a temporary file in output_path.parent and returns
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
    tmp_path = output_path.parent / f".{output_path.name}.{os.getpid()}.tmp"
    try:
        if tmp_path.exists() or tmp_path.is_symlink():
            tmp_path.unlink()
        with wave.open(str(tmp_path), "wb") as owf:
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
        os.replace(str(tmp_path), str(output_path))
    except Exception:
        if tmp_path.exists() or tmp_path.is_symlink():
            tmp_path.unlink()
        raise

    return total_frames / float(framerate)


def _is_event_message(msg: dict) -> bool:
    ev = msg.get("event")
    return ev is True or str(ev).lower() == "true"


class HelplineController:
    """Manages two-path call state and sends commands to baresip."""

    def __init__(
        self,
        audio_dir: Path,
        output_path: Path,
        send_command: Callable[[str, str, str], None],
        hangup_grace_s: float = DEFAULT_HANGUP_GRACE_S,
        pause_seconds: float = DEFAULT_PAUSE_SECONDS,
        rng: random.Random | None = None,
    ) -> None:
        self.audio_dir = audio_dir
        self.output_path = output_path
        self.pause_seconds = max(0.0, pause_seconds)
        self.send_command = send_command
        self.hangup_grace_s = hangup_grace_s
        self.rng = rng or random.Random()

        self._lock = threading.Lock()
        self._last_reject: Path | None = None
        self._last_ack: Path | None = None
        self._call_seq = 0
        self._active_call_id: str | None = None
        self._active_call_seq: int | None = None
        self._active_clip: Path | None = None
        self._active_started_at: float | None = None
        self._hangup_timer: threading.Timer | None = None
        self._token_seq = 0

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

    def _clear_active_call_locked(self) -> None:
        self._cancel_timer_locked()
        self._active_call_id = None
        self._active_call_seq = None
        self._active_clip = None
        self._active_started_at = None

    def prime_audio(self) -> None:
        """Ensure the aufile output WAV exists and is valid on startup."""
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
            "Primed %s (two-path mode: reject=%d, ack=%d, pause=%.1fs, sample=%.2fs)",
            self.output_path,
            len(reject_files),
            len(ack_files),
            self.pause_seconds,
            duration,
        )

    def handle_message(self, msg: dict) -> None:
        if not _is_event_message(msg):
            if msg.get("response"):
                LOG.debug("Response: %s", msg)
            return

        event_type = msg.get("type")
        if event_type == "CALL_INCOMING":
            self._on_call_incoming(msg)
        elif event_type == "CALL_ESTABLISHED":
            with self._lock:
                if self._active_call_seq is not None:
                    LOG.info("Call #%d established", self._active_call_seq)
        elif event_type == "CALL_CLOSED":
            self._on_call_closed(msg)
        elif event_type in ("REGISTER_OK", "REGISTER_FAIL", "UNREGISTERING"):
            LOG.info(
                "Registration event: %s (%s)",
                event_type,
                msg.get("param", msg.get("accountaor", "")),
            )

    def _on_call_incoming(self, msg: dict) -> None:
        call_id = str(msg.get("id", ""))

        with self._lock:
            if self._active_call_id is not None and self._active_call_id != call_id:
                # Do not send hangup here — baresip enforces call_max_calls 1,
                # and sending a bare hangup could terminate the active call.
                LOG.info("Ignoring concurrent incoming call (busy)")
                return

            try:
                chosen_path, clip, segments = self._build_call_segments()
                duration = build_audio_sequence(self.output_path, segments)
            except Exception as exc:
                LOG.exception("Failed preparing call audio: %s", exc)
                self.send_command("hangup", "", self._next_token("err"))
                return

            self._call_seq += 1
            seq = self._call_seq
            self._active_call_id = call_id
            self._active_call_seq = seq
            self._active_clip = clip
            self._active_started_at = time.monotonic()
            self._cancel_timer_locked()

            wait_s = max(0.5, duration + self.hangup_grace_s)
            LOG.info(
                "Call #%d received -> playing path=%s clip=%s (%.2fs)",
                seq,
                chosen_path,
                clip.name,
                duration,
            )
            self.send_command("accept", "", self._next_token("accept"))

            timer = threading.Timer(wait_s, self._on_hangup_timer, args=(call_id, seq))
            timer.daemon = True
            self._hangup_timer = timer
            timer.start()

    def _on_hangup_timer(self, call_id: str, seq: int) -> None:
        with self._lock:
            if self._active_call_id != call_id:
                return
            self._hangup_timer = None
            LOG.info("Call #%d clip finished; hanging up", seq)
            try:
                self.send_command("hangup", "", self._next_token("hangup"))
            except OSError as exc:
                LOG.warning("Call #%d hangup send failed: %s", seq, exc)
            finally:
                self._clear_active_call_locked()

    def _on_call_closed(self, msg: dict) -> None:
        call_id = str(msg.get("id", ""))
        with self._lock:
            if self._active_call_id == call_id or (
                self._active_call_id is not None and not call_id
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

    def shutdown(self) -> None:
        with self._lock:
            self._cancel_timer_locked()


def run_client(
    host: str,
    port: int,
    audio_dir: Path,
    output_path: Path,
    hangup_grace_s: float,
    pause_seconds: float = DEFAULT_PAUSE_SECONDS,
) -> int:
    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        LOG.info("Received signal %d, shutting down", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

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
                if sock is not None:
                    sock.sendall(data)

        controller = HelplineController(
            audio_dir=audio_dir,
            output_path=output_path,
            send_command=send_command,
            hangup_grace_s=hangup_grace_s,
            pause_seconds=pause_seconds,
        )
        controller.prime_audio()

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
                LOG.warning("ctrl_tcp connection error: %s (retrying in %.1fs)", exc, backoff)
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

    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="40C3 EventPhone complaint helpline")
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
        "--log-file",
        type=Path,
        default=None,
        help="Optional append-only rotating log file path",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    return parser.parse_args()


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
    )


if __name__ == "__main__":
    raise SystemExit(main())
