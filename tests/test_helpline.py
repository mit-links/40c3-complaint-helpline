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
    choose_response,
    configure_logging,
    encode_netstring,
    prepare_call_audio,
    swap_symlink_atomic,
    wav_duration_seconds,
)


def make_wav(path: Path, seconds: float = 0.25, rate: int = 8000) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * int(rate * seconds))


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

    def test_concurrent_incoming_does_not_hangup_active_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio_dir = root / "responses"
            audio_dir.mkdir()
            make_wav(audio_dir / "01.wav", seconds=0.5)
            sent: list[tuple[str, str]] = []
            ctrl = HelplineController(
                audio_dir=audio_dir,
                symlink_path=root / "current.wav",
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

    def test_hangup_timer_clears_active_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio_dir = root / "responses"
            audio_dir.mkdir()
            make_wav(audio_dir / "01.wav", seconds=0.2)
            sent: list[tuple[str, str]] = []
            ctrl = HelplineController(
                audio_dir=audio_dir,
                symlink_path=root / "current.wav",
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

    def test_choose_response_avoids_immediate_repeat(self) -> None:
        files = [Path("a.wav"), Path("b.wav")]
        rng = random.Random(42)
        last = files[0]
        for _ in range(10):
            picked = choose_response(files, last_played=last, rng=rng)
            self.assertNotEqual(picked, last)
            last = picked

    def test_wav_duration_and_atomic_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wav1 = root / "one.wav"
            wav2 = root / "two.wav"
            link = root / "current.wav"
            make_wav(wav1, seconds=0.5)
            make_wav(wav2, seconds=1.0)

            self.assertAlmostEqual(wav_duration_seconds(wav1), 0.5, places=2)
            self.assertAlmostEqual(wav_duration_seconds(wav2), 1.0, places=2)

            swap_symlink_atomic(link, wav1)
            self.assertEqual(link.resolve(), wav1.resolve())
            swap_symlink_atomic(link, wav2)
            self.assertEqual(link.resolve(), wav2.resolve())

    def test_controller_incoming_and_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio_dir = root / "responses"
            audio_dir.mkdir()
            make_wav(audio_dir / "01.wav", seconds=0.2)
            make_wav(audio_dir / "02.wav", seconds=0.2)
            link = root / "current.wav"

            sent: list[tuple[str, str]] = []
            ctrl = HelplineController(
                audio_dir=audio_dir,
                symlink_path=link,
                send_command=lambda cmd, params, token: sent.append((cmd, params)),
                hangup_grace_s=0.5,
                rng=random.Random(1),
            )
            ctrl.prime_symlink()
            self.assertTrue(link.is_symlink())

            ctrl.handle_message(
                {
                    "event": "true",
                    "class": "call",
                    "type": "CALL_INCOMING",
                    "id": "call-1",
                    "peeruri": "sip:12345@voip6.eventphone.de",
                }
            )
            self.assertEqual(sent[0], ("accept", ""))
            self.assertTrue(link.resolve().parent == audio_dir.resolve())

            ctrl.handle_message(
                {
                    "event": "true",
                    "class": "call",
                    "type": "CALL_CLOSED",
                    "id": "call-1",
                    "param": "Connection reset",
                }
            )
            ctrl.shutdown()

    def test_privacy_safe_logging_and_append(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio_dir = root / "responses"
            audio_dir.mkdir()
            make_wav(audio_dir / "01.wav", seconds=0.2)
            make_wav(audio_dir / "02.wav", seconds=0.2)
            link = root / "current.wav"
            log_file = root / "logs" / "helpline.log"

            log_file.parent.mkdir(parents=True)
            log_file.write_text("existing-line\n", encoding="utf-8")
            configure_logging(log_file=log_file)
            try:
                ctrl = HelplineController(
                    audio_dir=audio_dir,
                    symlink_path=link,
                    send_command=lambda cmd, params, token: None,
                    hangup_grace_s=0.5,
                    rng=random.Random(1),
                )
                ctrl.handle_message(
                    {
                        "event": "true",
                        "class": "call",
                        "type": "CALL_INCOMING",
                        "id": "secret-call-id@1.2.3.4",
                        "peeruri": "sip:99999@voip6.eventphone.de",
                    }
                )
                ctrl.handle_message(
                    {
                        "event": "true",
                        "class": "call",
                        "type": "CALL_ESTABLISHED",
                        "id": "secret-call-id@1.2.3.4",
                    }
                )
                ctrl.handle_message(
                    {
                        "event": "true",
                        "class": "call",
                        "type": "CALL_CLOSED",
                        "id": "secret-call-id@1.2.3.4",
                        "param": "sip:99999@voip6.eventphone.de hung up",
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

            content = log_file.read_text(encoding="utf-8")
            self.assertIn("existing-line\n", content)
            self.assertIn("Call #1 received -> playing", content)
            self.assertIn("Call #1 established", content)
            self.assertIn("Call #1 ended", content)
            self.assertTrue("01.wav" in content or "02.wav" in content)
            self.assertNotIn("99999", content)
            self.assertNotIn("peeruri", content)
            self.assertNotIn("secret-call-id", content)

    def test_prepare_call_audio_with_jingle_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jingle = root / "jingle.wav"
            response = root / "response.wav"
            output = root / "current.wav"
            make_wav(jingle, seconds=0.4)
            make_wav(response, seconds=0.6)

            # Seed an existing symlink at output to ensure atomic replacement works
            swap_symlink_atomic(output, response)
            self.assertTrue(output.is_symlink())

            duration, used_jingle = prepare_call_audio(output, response, jingle)
            self.assertTrue(used_jingle)
            self.assertFalse(output.is_symlink())
            self.assertAlmostEqual(duration, 1.0, places=2)
            self.assertAlmostEqual(wav_duration_seconds(output), 1.0, places=2)

            # Missing jingle falls back cleanly to response symlink
            duration2, used_jingle2 = prepare_call_audio(
                output, response, root / "missing.wav"
            )
            self.assertFalse(used_jingle2)
            self.assertTrue(output.is_symlink())
            self.assertAlmostEqual(duration2, 0.6, places=2)

    def test_controller_jingle_logging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio_dir = root / "responses"
            audio_dir.mkdir()
            jingle = root / "jingle.wav"
            make_wav(jingle, seconds=0.3)
            make_wav(audio_dir / "01.wav", seconds=0.2)
            log_file = root / "helpline.log"
            configure_logging(log_file=log_file)
            try:
                ctrl = HelplineController(
                    audio_dir=audio_dir,
                    symlink_path=root / "current.wav",
                    send_command=lambda cmd, params, token: None,
                    hangup_grace_s=0.5,
                    rng=random.Random(1),
                    jingle_path=jingle,
                )
                ctrl.prime_symlink()
                ctrl.handle_message(
                    {
                        "event": "true",
                        "type": "CALL_INCOMING",
                        "id": "call-jingle",
                        "peeruri": "sip:88888@voip6.eventphone.de",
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

            content = log_file.read_text(encoding="utf-8")
            self.assertIn("playing jingle + 01.wav (0.50s)", content)
            self.assertNotIn("88888", content)


if __name__ == "__main__":
    unittest.main()
