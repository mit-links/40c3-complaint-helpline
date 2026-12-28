#!/usr/bin/env python3
"""Headless complaint helpline controller for baresip's ctrl_tcp interface.

Listens for incoming SIP calls over baresip's netstring-framed JSON TCP socket,
picks a random WAV response from --audio-dir (avoiding immediate repeats when
multiple files exist), points a symlink read by baresip's aufile module at the
chosen clip, accepts the call, and hangs up once the clip finishes playing.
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
from typing import Callable

LOG = logging.getLogger("complaint-helpline")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4444
DEFAULT_SYMLINK = Path("/var/lib/complaint-helpline/current.wav")
DEFAULT_HANGUP_GRACE_S = 0.8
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
    """Return sorted list of non-empty .wav files in audio_dir."""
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


def wav_duration_seconds(path: Path) -> float:
    """Return the playback duration of a PCM WAV file in seconds."""
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
        if rate <= 0:
            raise ValueError(f"Invalid sample rate {rate} in {path}")
        return frames / float(rate)


def swap_symlink_atomic(link_path: Path, target: Path) -> None:
    """Atomically replace link_path with a symlink pointing to target."""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = link_path.parent / f".{link_path.name}.{os.getpid()}.tmp"
    try:
        if tmp_path.exists() or tmp_path.is_symlink():
            tmp_path.unlink()
        os.symlink(str(target.resolve()), str(tmp_path))
        os.replace(str(tmp_path), str(link_path))
    except Exception:
        if tmp_path.exists() or tmp_path.is_symlink():
            tmp_path.unlink()
        raise


def prepare_call_audio(
    output_path: Path,
    response_path: Path,
    jingle_path: Path | None = None,
) -> tuple[float, bool]:
    """Prepare the WAV read by baresip's aufile module for a call.

    When jingle_path exists and matches response_path's PCM format, concatenates
    jingle + response atomically into output_path. Otherwise falls back to a
    symlink pointing directly at response_path.

    Returns (total_duration_seconds, used_jingle).
    """
    if jingle_path is not None and jingle_path.is_file():
        with wave.open(str(jingle_path), "rb") as jwf, wave.open(
            str(response_path), "rb"
        ) as rwf:
            j_params = (jwf.getnchannels(), jwf.getsampwidth(), jwf.getframerate())
            r_params = (rwf.getnchannels(), rwf.getsampwidth(), rwf.getframerate())
            if j_params == r_params and j_params[2] > 0:
                j_frames = jwf.readframes(jwf.getnframes())
                r_frames = rwf.readframes(rwf.getnframes())
                total_frames = jwf.getnframes() + rwf.getnframes()
                duration = total_frames / float(j_params[2])

                output_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = output_path.parent / f".{output_path.name}.{os.getpid()}.tmp"
                try:
                    if tmp_path.exists() or tmp_path.is_symlink():
                        tmp_path.unlink()
                    with wave.open(str(tmp_path), "wb") as owf:
                        owf.setnchannels(j_params[0])
                        owf.setsampwidth(j_params[1])
                        owf.setframerate(j_params[2])
                        owf.writeframes(j_frames)
                        owf.writeframes(r_frames)
                    os.replace(str(tmp_path), str(output_path))
                except Exception:
                    if tmp_path.exists() or tmp_path.is_symlink():
                        tmp_path.unlink()
                    raise
                return duration, True
            LOG.warning(
                "Jingle WAV format %s does not match response %s format %s; playing response only",
                j_params,
                response_path.name,
                r_params,
            )

    duration = wav_duration_seconds(response_path)
    swap_symlink_atomic(output_path, response_path)
    return duration, False


def _is_event_message(msg: dict) -> bool:
    ev = msg.get("event")
    return ev is True or str(ev).lower() == "true"


class HelplineController:
    """Manages call state and sends commands to baresip."""

    def __init__(
        self,
        audio_dir: Path,
        symlink_path: Path,
        send_command: Callable[[str, str, str], None],
        hangup_grace_s: float = DEFAULT_HANGUP_GRACE_S,
        rng: random.Random | None = None,
        jingle_path: Path | None = None,
    ) -> None:
        self.audio_dir = audio_dir
        self.symlink_path = symlink_path
        self.jingle_path = jingle_path
        self.send_command = send_command
        self.hangup_grace_s = hangup_grace_s
        self.rng = rng or random.Random()

        self._lock = threading.Lock()
        self._last_played: Path | None = None
        self._call_seq = 0
        self._active_call_id: str | None = None
        self._active_call_seq: int | None = None
        self._active_clip: Path | None = None
        self._active_started_at: float | None = None
        self._hangup_timer: threading.Timer | None = None
        self._token_seq = 0

    def _next_token(self, prefix: str) -> str:
        self._token_seq += 1
        return f"{prefix}-{self._token_seq}"

    def _cancel_timer_locked(self) -> None:
        if self._hangup_timer is not None:
            self._hangup_timer.cancel()
            self._hangup_timer = None

    def prime_symlink(self) -> None:
        """Ensure the aufile path points at a valid WAV on startup."""
        files = list_wav_files(self.audio_dir)
        if not files:
            LOG.warning("No WAV files found in %s yet", self.audio_dir)
            return
        duration, used_jingle = prepare_call_audio(
            self.symlink_path, files[0], self.jingle_path
        )
        prefix = f"jingle ({self.jingle_path.name}) + " if used_jingle and self.jingle_path else ""
        LOG.info(
            "Primed %s with %s%s (%.2fs, %d response clip(s) available)",
            self.symlink_path,
            prefix,
            files[0].name,
            duration,
            len(files),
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

            files = list_wav_files(self.audio_dir)
            if not files:
                LOG.error("No WAV files in %s; rejecting call", self.audio_dir)
                self.send_command("hangup", call_id, self._next_token("empty"))
                return

            clip = choose_response(files, self._last_played, rng=self.rng)
            try:
                duration, used_jingle = prepare_call_audio(
                    self.symlink_path, clip, self.jingle_path
                )
            except Exception as exc:
                LOG.exception("Failed preparing clip %s: %s", clip, exc)
                self.send_command("hangup", call_id, self._next_token("err"))
                return

            self._call_seq += 1
            seq = self._call_seq
            self._last_played = clip
            self._active_call_id = call_id
            self._active_call_seq = seq
            self._active_clip = clip
            self._active_started_at = time.monotonic()
            self._cancel_timer_locked()

            wait_s = max(0.5, duration + self.hangup_grace_s)
            label = f"jingle + {clip.name}" if used_jingle else clip.name
            LOG.info("Call #%d received -> playing %s (%.2fs)", seq, label, duration)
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
            self.send_command("hangup", "", self._next_token("hangup"))
            self._active_call_id = None
            self._active_call_seq = None
            self._active_clip = None
            self._active_started_at = None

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
                self._cancel_timer_locked()
                self._active_call_id = None
                self._active_call_seq = None
                self._active_clip = None
                self._active_started_at = None

    def shutdown(self) -> None:
        with self._lock:
            self._cancel_timer_locked()


def run_client(
    host: str,
    port: int,
    audio_dir: Path,
    symlink_path: Path,
    hangup_grace_s: float,
    jingle_path: Path | None = None,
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
            symlink_path=symlink_path,
            send_command=send_command,
            hangup_grace_s=hangup_grace_s,
            jingle_path=jingle_path,
        )
        controller.prime_symlink()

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
        except OSError as exc:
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
        default=Path(__file__).resolve().parent / "audio" / "responses",
        help="Directory containing response .wav files",
    )
    parser.add_argument(
        "--jingle",
        type=Path,
        default=None,
        help="Optional intro jingle .wav played before each random response",
    )
    parser.add_argument(
        "--symlink",
        type=Path,
        default=DEFAULT_SYMLINK,
        help="Path baresip aufile reads from",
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
        help="Optional append-only log file path",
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
        symlink_path=args.symlink,
        hangup_grace_s=args.hangup_grace,
        jingle_path=args.jingle,
    )


if __name__ == "__main__":
    raise SystemExit(main())
