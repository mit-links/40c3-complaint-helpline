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
    extract_aor_user,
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

    def test_netstring_invalid_length_raises_without_leaking_payload(self) -> None:
        dec = NetstringStreamDecoder()
        with self.assertRaises(ValueError) as ctx:
            dec.feed(b"secret-peeruri-123:hi,")
        self.assertNotIn("secret-peeruri", str(ctx.exception))
        self.assertIn("bytes", str(ctx.exception))

    def test_netstring_oversized_frame_rejected(self) -> None:
        dec = NetstringStreamDecoder()
        with self.assertRaises(ValueError):
            dec.feed(f"{MAX_NETSTRING_BYTES + 1}:".encode("ascii"))

    def test_extract_aor_user(self) -> None:
        self.assertEqual(
            extract_aor_user("sip:94163@voip6.eventphone.de;transport=udp"), "94163"
        )
        self.assertEqual(extract_aor_user("<sips:55555@example.org>"), "55555")
        self.assertEqual(extract_aor_user(""), "")
        self.assertEqual(extract_aor_user(None), "")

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

    def test_output_path_named_hold_wav_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = make_two_path_audio(root)
            with self.assertRaises(ValueError):
                HelplineController(
                    audio_dir=audio,
                    output_path=root / "hold.wav",
                    send_command=lambda cmd, params, token: None,
                )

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
                hold_extension="99999",
            )
            ctrl.handle_message(
                {
                    "event": "true",
                    "type": "CALL_INCOMING",
                    "id": "call-1",
                    "accountaor": "sip:94163@voip6.eventphone.de",
                }
            )
            ctrl.handle_message(
                {
                    "event": "true",
                    "type": "CALL_INCOMING",
                    "id": "call-2",
                    "accountaor": "sip:94163@voip6.eventphone.de",
                }
            )
            # Empty/None call id must never trigger bare hangup ""
            ctrl.handle_message(
                {"event": "true", "type": "CALL_INCOMING", "id": None}
            )
            ctrl.handle_message({"event": "true", "type": "CALL_INCOMING", "id": ""})
            ctrl.shutdown()
            # Concurrent call on primary extension is left unanswered so EventPhone
            # forwards it to the escalation call group.
            self.assertEqual(
                sent,
                [("accept", "call-1"), ("hangup", "call-1")],
            )

    def test_hangup_timer_waits_for_call_closed_and_handles_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = make_two_path_audio(root)
            sent: list[tuple[str, str]] = []
            ctrl = HelplineController(
                audio_dir=audio,
                output_path=root / "current.wav",
                send_command=lambda cmd, params, token: sent.append((cmd, params)),
                hangup_grace_s=0.5,
                hangup_fallback_s=5.0,
                rng=random.Random(1),
            )
            ctrl.handle_message(
                {"event": "true", "type": "CALL_INCOMING", "id": "call-1"}
            )
            ctrl._on_hangup_timer("call-1", 1)
            self.assertEqual(sent, [("accept", "call-1"), ("hangup", "call-1")])
            # Still tracked until CALL_CLOSED arrives so Call #1 ended is logged
            self.assertEqual(ctrl._active_call_id, "call-1")
            ctrl.handle_message(
                {"event": True, "type": "CALL_CLOSED", "id": "call-1"}
            )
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

    def test_hangup_fallback_clears_when_call_closed_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = make_two_path_audio(root)
            sent: list[tuple[str, str]] = []
            ctrl = HelplineController(
                audio_dir=audio,
                output_path=root / "current.wav",
                send_command=lambda cmd, params, token: sent.append((cmd, params)),
                hangup_grace_s=0.5,
                hangup_fallback_s=5.0,
                rng=random.Random(1),
            )
            ctrl.handle_message({"event": True, "type": "CALL_INCOMING", "id": "c1"})
            ctrl._on_hangup_timer("c1", 1)
            self.assertEqual(ctrl._closing_call_id, "c1")
            ctrl._on_hangup_fallback("c1", 1)
            self.assertIsNone(ctrl._active_call_id)
            self.assertIsNone(ctrl._closing_call_id)
            ctrl.shutdown()

    def test_two_path_flow_privacy_verbose_and_append_logging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = make_two_path_audio(root)
            out = root / "current.wav"
            log_file = root / "logs" / "helpline.log"
            log_file.parent.mkdir(parents=True)
            log_file.write_text("existing-line\n", encoding="utf-8")

            root_logger = logging.getLogger()
            orig_handlers = list(root_logger.handlers)
            orig_level = root_logger.level
            sent: list[tuple[str, str]] = []
            configure_logging(log_file=log_file, verbose=True)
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

                # Non-dict JSON ignored safely
                ctrl.handle_message(["not", "a", "dict"])  # type: ignore[arg-type]

                # Verbose response data must be redacted from logs
                ctrl.handle_message(
                    {
                        "response": True,
                        "token": "t-secret",
                        "ok": True,
                        "data": "sip:99999@voip6.eventphone.de",
                    }
                )
                # Control chars in REGISTER param must be sanitized
                ctrl.handle_message(
                    {
                        "event": True,
                        "type": "REGISTER_OK",
                        "param": "200 OK\nCall #99 fake\x1b[31m",
                    }
                )
                # Registration events without param must not log accountaor
                ctrl.handle_message(
                    {
                        "event": True,
                        "type": "UNREGISTERING",
                        "accountaor": "sip:88888@voip6.eventphone.de",
                    }
                )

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
                for handler in root_logger.handlers:
                    handler.flush()
            finally:
                for handler in list(root_logger.handlers):
                    root_logger.removeHandler(handler)
                    if isinstance(handler, logging.FileHandler):
                        handler.close()
                for handler in orig_handlers:
                    root_logger.addHandler(handler)
                root_logger.setLevel(orig_level)

            self.assertEqual(seen_paths, {"reject", "voicemail"})
            self.assertEqual(len(sent), 12)
            content = log_file.read_text(encoding="utf-8")
            self.assertIn("existing-line\n", content)
            self.assertIn("path=reject", content)
            self.assertIn("path=voicemail", content)
            self.assertIn("established", content)
            self.assertNotIn("7777", content)
            self.assertNotIn("88888", content)
            self.assertNotIn("99999", content)
            self.assertNotIn("peeruri", content)
            self.assertNotIn("secret-", content)
            self.assertNotIn("\nCall #99 fake", content)
            self.assertNotIn("\x1b[31m", content)

    def test_three_tier_hold_extension_and_response_handshake(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = make_two_path_audio(root)
            make_wav(audio / "hold-prompt.wav", seconds=0.3)
            make_wav(audio / "hold-music.wav", seconds=0.5)
            out = root / "current.wav"
            sent: list[tuple[str, str, str]] = []
            ctrl = HelplineController(
                audio_dir=audio,
                output_path=out,
                send_command=lambda cmd, params, token: sent.append((cmd, params, token)),
                hangup_grace_s=0.5,
                rng=random.Random(2),
                hold_extension="99999",
                max_hold_queue=2,
                hold_loops=2,
            )
            ctrl.prime_audio()
            self.assertAlmostEqual(wav_duration(ctrl.hold_output_path), 1.6, places=2)

            primary = "sip:94163@voip6.eventphone.de;transport=udp"
            hold_aor = "sip:99999@voip6.eventphone.de;transport=udp"

            ctrl.handle_message(
                {"event": True, "type": "CALL_INCOMING", "id": "c1", "accountaor": primary}
            )
            # 2nd call on primary extension is left unanswered for escalation callgroup
            ctrl.handle_message(
                {"event": True, "type": "CALL_INCOMING", "id": "c-esc", "accountaor": primary}
            )
            # Calls on hold extension while busy go into the hold queue
            ctrl.handle_message(
                {"event": True, "type": "CALL_INCOMING", "id": "c2", "accountaor": hold_aor}
            )
            ctrl.handle_message(
                {"event": True, "type": "CALL_INCOMING", "id": "c3", "accountaor": hold_aor}
            )
            # Queue full (max_hold_queue=2) -> reject with 486
            ctrl.handle_message(
                {"event": True, "type": "CALL_INCOMING", "id": "c4", "accountaor": hold_aor}
            )

            self.assertEqual(
                [(c, p) for c, p, _ in sent],
                [
                    ("accept", "c1"),
                    ("accept", "c2"),
                    ("accept", "c3"),
                    ("hangup", "c4"),
                ],
            )
            self.assertAlmostEqual(wav_duration(out), 1.6, places=2)

            # Empty-id CALL_CLOSED must NOT kill c1 while hold queue is non-empty
            ctrl.handle_message({"event": True, "type": "CALL_CLOSED", "id": ""})
            self.assertEqual(ctrl._active_call_id, "c1")

            # Failed accept on c2 removes it cleanly from _hold_queue
            c2_tok = sent[1][2]
            ctrl.handle_message({"response": True, "token": c2_tok, "ok": False})
            self.assertEqual([e["id"] for e in ctrl._hold_queue], ["c3"])

            # Call 1 ends -> sends callfind c3 (NOT ausrc yet!) while leaving
            # current.wav untouched as hold.wav until callfind ok:true.
            sent.clear()
            ctrl.handle_message({"event": True, "type": "CALL_CLOSED", "id": "c1"})
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][:2], ("callfind", "c3"))
            find_tok = sent[0][2]
            self.assertAlmostEqual(wav_duration(out), 1.6, places=2)

            # Only after callfind ok:true is current.wav rebuilt and ausrc fired
            ctrl.handle_message({"response": True, "token": find_tok, "ok": True})
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[1][:2], ("ausrc", f"aufile,{out}"))
            self.assertEqual(ctrl._active_call_id, "c3")
            self.assertNotAlmostEqual(wav_duration(out), 1.6, places=2)

            # Closing c3 keeps current.wav intact so subsequent calls still succeed
            ctrl.handle_message({"event": True, "type": "CALL_CLOSED", "id": "c3"})
            self.assertTrue(out.is_file())

            # Call arriving on primary extension after promotion succeeds normally
            sent.clear()
            ctrl.handle_message(
                {"event": True, "type": "CALL_INCOMING", "id": "c5", "accountaor": primary}
            )
            self.assertEqual([(c, p) for c, p, _ in sent], [("accept", "c5")])
            self.assertEqual(ctrl._hold_queue, [])
            ctrl.handle_message({"event": True, "type": "CALL_CLOSED", "id": "c5"})

            # Call arriving on hold extension when idle gets normal helpline immediately
            sent.clear()
            with self.assertLogs("complaint-helpline", level="INFO") as cm:
                ctrl.handle_message(
                    {"event": True, "type": "CALL_INCOMING", "id": "c6", "accountaor": hold_aor}
                )
            self.assertEqual([(c, p) for c, p, _ in sent], [("accept", "c6")])
            self.assertEqual(ctrl._hold_queue, [])
            joined = "\n".join(cm.output)
            self.assertIn("received (via=hold) -> playing", joined)
            self.assertNotIn("99999", joined)
            ctrl.handle_message({"event": True, "type": "CALL_CLOSED", "id": "c6"})

            # Call arriving on primary extension logs without (via=hold)
            with self.assertLogs("complaint-helpline", level="INFO") as cm_pri:
                ctrl.handle_message(
                    {"event": True, "type": "CALL_INCOMING", "id": "c7", "accountaor": primary}
                )
            self.assertNotIn("via=hold", "\n".join(cm_pri.output))
            self.assertIn("received -> playing", "\n".join(cm_pri.output))
            ctrl.shutdown()

    def test_failed_callfind_skips_dead_held_caller_and_promotes_next(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = make_two_path_audio(root)
            make_wav(audio / "hold-prompt.wav", seconds=0.3)
            make_wav(audio / "hold-music.wav", seconds=0.5)
            out = root / "current.wav"
            sent: list[tuple[str, str, str]] = []
            ctrl = HelplineController(
                audio_dir=audio,
                output_path=out,
                send_command=lambda cmd, params, token: sent.append((cmd, params, token)),
                hangup_grace_s=0.5,
                rng=random.Random(2),
                hold_extension="99999",
                max_hold_queue=3,
                hold_loops=2,
            )
            ctrl.prime_audio()
            primary = "sip:94163@voip6.eventphone.de"
            hold_aor = "sip:99999@voip6.eventphone.de"
            ctrl.handle_message(
                {"event": True, "type": "CALL_INCOMING", "id": "c1", "accountaor": primary}
            )
            ctrl.handle_message(
                {"event": True, "type": "CALL_INCOMING", "id": "c2", "accountaor": hold_aor}
            )
            ctrl.handle_message(
                {"event": True, "type": "CALL_INCOMING", "id": "c3", "accountaor": hold_aor}
            )

            sent.clear()
            ctrl.handle_message({"event": True, "type": "CALL_CLOSED", "id": "c1"})
            self.assertEqual(sent[0][:2], ("callfind", "c2"))
            tok_c2 = sent[0][2]

            # c2 vanished in baresip -> callfind ok:false must NOT send ausrc; moves to c3
            ctrl.handle_message({"response": True, "token": tok_c2, "ok": False})
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[1][:2], ("callfind", "c3"))
            self.assertTrue(out.is_file())
            ctrl.shutdown()
            self.assertTrue(out.is_file())


if __name__ == "__main__":
    unittest.main()
