import logging
import random
import tempfile
import unittest
import wave
from pathlib import Path

from helpline import (
    MAX_NETSTRING_BYTES,
    HelplineController,
    NetstringStreamDecoder,
    build_audio_sequence,
    choose_response,
    configure_logging,
    encode_netstring,
)


def make_wav(path: Path, seconds: float = 0.25, rate: int = 8000) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * int(rate * seconds))


def wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        return wf.getnframes() / float(wf.getframerate())


def make_two_path_audio(root: Path) -> Path:
    audio = root / "audio"
    (audio / "reject").mkdir(parents=True)
    (audio / "ack").mkdir(parents=True)
    make_wav(audio / "jingle.wav", seconds=0.2)
    make_wav(audio / "welcome.wav", seconds=0.3)
    make_wav(audio / "prompt-beep.wav", seconds=0.25)
    make_wav(audio / "beep.wav", seconds=0.15)
    make_wav(audio / "reject" / "r1.wav", seconds=0.4)
    make_wav(audio / "reject" / "r2.wav", seconds=0.4)
    make_wav(audio / "ack" / "a1.wav", seconds=0.5)
    make_wav(audio / "ack" / "a2.wav", seconds=0.5)
    return audio


class HelplineTests(unittest.TestCase):
    def test_netstring_roundtrip_fragmented_and_multi(self) -> None:
        a = encode_netstring({"command": "accept", "params": "", "token": "t1"})
        b = encode_netstring({"event": True, "type": "CALL_CLOSED", "id": "abc"})
        combined = a + b

        dec = NetstringStreamDecoder()
        frames = []
        for i in range(0, len(combined), 5):
            frames.extend(dec.feed(combined[i : i + 5]))

        self.assertEqual(len(frames), 2)
        self.assertIn(b'"accept"', frames[0])
        self.assertIn(b'"CALL_CLOSED"', frames[1])

    def test_netstring_invalid_length_raises(self) -> None:
        dec = NetstringStreamDecoder()
        with self.assertRaises(ValueError):
            dec.feed(b"abc:hi,")

    def test_netstring_oversized_frame_rejected(self) -> None:
        dec = NetstringStreamDecoder()
        with self.assertRaises(ValueError):
            dec.feed(f"{MAX_NETSTRING_BYTES + 1}:".encode("ascii"))

    def test_choose_response_avoids_immediate_repeat(self) -> None:
        files = [Path("a.wav"), Path("b.wav")]
        rng = random.Random(42)
        last = files[0]
        for _ in range(10):
            picked = choose_response(files, last_played=last, rng=rng)
            self.assertNotEqual(picked, last)
            last = picked

    def test_build_audio_sequence_with_silence_and_format_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = root / "a.wav"
            b = root / "b.wav"
            bad = root / "bad.wav"
            out = root / "out.wav"
            make_wav(a, seconds=0.25, rate=8000)
            make_wav(b, seconds=0.35, rate=8000)
            make_wav(bad, seconds=0.2, rate=16000)

            dur = build_audio_sequence(out, [a, 0.5, b])
            self.assertAlmostEqual(dur, 1.1, places=2)
            self.assertAlmostEqual(wav_duration(out), 1.1, places=2)

            with self.assertRaises(ValueError):
                build_audio_sequence(out, [a, bad])

    def test_concurrent_incoming_does_not_hangup_active_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = make_two_path_audio(root)
            sent: list[tuple[str, str]] = []
            ctrl = HelplineController(
                audio_dir=audio,
                output_path=root / "current.wav",
                send_command=lambda cmd, params, token: sent.append((cmd, params)),
                hangup_grace_s=0.5,
                rng=random.Random(1),
            )
            ctrl.handle_message(
                {"event": "true", "type": "CALL_INCOMING", "id": "call-1"}
            )
            ctrl.handle_message(
                {"event": "true", "type": "CALL_INCOMING", "id": "call-2"}
            )
            ctrl.shutdown()
            self.assertEqual(sent, [("accept", "")])

    def test_hangup_timer_clears_state_and_handles_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = make_two_path_audio(root)
            sent: list[tuple[str, str]] = []
            ctrl = HelplineController(
                audio_dir=audio,
                output_path=root / "current.wav",
                send_command=lambda cmd, params, token: sent.append((cmd, params)),
                hangup_grace_s=0.5,
                rng=random.Random(1),
            )
            ctrl.handle_message(
                {"event": "true", "type": "CALL_INCOMING", "id": "call-1"}
            )
            ctrl._on_hangup_timer("call-1", 1)
            self.assertEqual(sent, [("accept", ""), ("hangup", "")])
            self.assertIsNone(ctrl._active_call_id)
            self.assertIsNone(ctrl._active_call_seq)
            ctrl.shutdown()

            def flaky_send(cmd: str, params: str, token: str) -> None:
                if cmd == "hangup":
                    raise OSError("broken pipe")

            ctrl2 = HelplineController(
                audio_dir=audio,
                output_path=root / "current2.wav",
                send_command=flaky_send,
                hangup_grace_s=0.5,
                rng=random.Random(1),
            )
            ctrl2.handle_message(
                {"event": "true", "type": "CALL_INCOMING", "id": "call-2"}
            )
            ctrl2._on_hangup_timer("call-2", 1)
            self.assertIsNone(ctrl2._active_call_id)
            self.assertIsNone(ctrl2._active_call_seq)
            ctrl2.shutdown()

    def test_two_path_flow_privacy_and_append_logging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = make_two_path_audio(root)
            out = root / "current.wav"
            log_file = root / "logs" / "helpline.log"
            log_file.parent.mkdir(parents=True)
            log_file.write_text("existing-line\n", encoding="utf-8")

            sent: list[tuple[str, str]] = []
            configure_logging(log_file=log_file)
            try:
                ctrl = HelplineController(
                    audio_dir=audio,
                    output_path=out,
                    send_command=lambda cmd, params, token: sent.append((cmd, params)),
                    hangup_grace_s=0.5,
                    pause_seconds=5.0,
                    rng=random.Random(3),
                )
                ctrl.prime_audio()

                seen_paths: set[str] = set()
                for i in range(12):
                    cid = f"secret-{i}"
                    ctrl.handle_message(
                        {
                            "event": "true",
                            "type": "CALL_INCOMING",
                            "id": cid,
                            "peeruri": f"sip:7777{i}@voip6.eventphone.de",
                        }
                    )
                    ctrl.handle_message(
                        {"event": "true", "type": "CALL_ESTABLISHED", "id": cid}
                    )
                    dur = wav_duration(out)
                    if dur > 2.0:
                        self.assertAlmostEqual(dur, 6.40, places=2)
                        seen_paths.add("voicemail")
                    else:
                        self.assertAlmostEqual(dur, 0.90, places=2)
                        seen_paths.add("reject")
                    ctrl.handle_message(
                        {
                            "event": "true",
                            "type": "CALL_CLOSED",
                            "id": cid,
                            "param": f"sip:7777{i}@voip6.eventphone.de hung up",
                        }
                    )
                ctrl.shutdown()
                for handler in logging.getLogger().handlers:
                    handler.flush()
            finally:
                for handler in list(logging.getLogger().handlers):
                    logging.getLogger().removeHandler(handler)
                    if isinstance(handler, logging.FileHandler):
                        handler.close()

            self.assertEqual(seen_paths, {"reject", "voicemail"})
            self.assertEqual(len(sent), 12)
            content = log_file.read_text(encoding="utf-8")
            self.assertIn("existing-line\n", content)
            self.assertIn("path=reject", content)
            self.assertIn("path=voicemail", content)
            self.assertIn("established", content)
            self.assertNotIn("7777", content)
            self.assertNotIn("peeruri", content)
            self.assertNotIn("secret-", content)


if __name__ == "__main__":
    unittest.main()
