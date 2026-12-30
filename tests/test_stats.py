import contextlib
from datetime import datetime, timezone
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import stats  # noqa: E402


SAMPLE_LOG = """\
2026-12-28 19:02:20,946 INFO complaint-helpline: Call #1 received -> playing 03-angel-shift.wav (7.60s)
2026-12-28 19:02:20,987 INFO complaint-helpline: Call #1 established
2026-12-28 19:02:28,550 INFO complaint-helpline: Call #1 ended (clip=03-angel-shift.wav elapsed=7.60s)
2026-12-28 19:40:06,580 INFO complaint-helpline: Received signal 15, shutting down
2026-12-28 19:40:11,841 INFO complaint-helpline: Connected to baresip ctrl_tcp
2026-12-28 19:40:24,014 INFO complaint-helpline: Call #1 received -> playing path=voicemail clip=01-sorry-to-hear-that.wav (23.39s)
2026-12-28 19:40:25,000 INFO complaint-helpline: Ignoring concurrent incoming call (busy)
2026-12-28 19:40:45,867 INFO complaint-helpline: Call #1 ended (clip=01-sorry-to-hear-that.wav elapsed=21.85s)
2026-12-28 19:40:48,113 INFO complaint-helpline: Call #2 received -> playing path=voicemail clip=02-duly-noted.wav (22.34s)
2026-12-28 19:41:10,441 INFO complaint-helpline: Call #2 clip finished; hanging up
2026-12-28 19:41:10,445 INFO complaint-helpline: Call #2 ended (clip=02-duly-noted.wav elapsed=22.33s)
2026-12-29 01:10:00,000 INFO complaint-helpline: Call #3 received -> playing path=reject clip=01-no-operator-available.wav (12.00s)
2026-12-29 01:10:05,000 INFO complaint-helpline: Call #3 ended (clip=01-no-operator-available.wav elapsed=5.00s)
"""


class StatsTests(unittest.TestCase):
    def test_parse_two_path_legacy_busy_and_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "helpline.log"
            log.write_text(SAMPLE_LOG, encoding="utf-8")

            result = stats.parse_logs([log])

            self.assertEqual(result["total_calls"], 4)
            self.assertEqual(result["busy_calls"], 1)
            self.assertEqual(result["completed_calls"], 2)
            self.assertEqual(result["early_hangups"], 2)
            self.assertAlmostEqual(
                result["avg_listen_seconds"],
                round((7.60 + 21.85 + 22.33 + 5.00) / 4, 2),
                places=2,
            )
            self.assertEqual(result["first_call"], "2026-12-28 19:02:20")
            self.assertEqual(result["last_call"], "2026-12-29 01:10:00")
            self.assertEqual(
                result["by_path"],
                {"voicemail": 2, "legacy": 1, "reject": 1},
            )
            self.assertEqual(
                result["by_clip"],
                {
                    "01-no-operator-available.wav": 1,
                    "01-sorry-to-hear-that.wav": 1,
                    "02-duly-noted.wav": 1,
                    "03-angel-shift.wav": 1,
                },
            )
            self.assertEqual(
                result["clip_paths"],
                {
                    "01-no-operator-available.wav": "reject",
                    "01-sorry-to-hear-that.wav": "voicemail",
                    "02-duly-noted.wav": "voicemail",
                    "03-angel-shift.wav": "legacy",
                },
            )
            self.assertEqual(
                result["by_day"],
                {"2026-12-28": 3, "2026-12-29": 1},
            )
            self.assertEqual(
                result["by_hour"],
                {"2026-12-28 19:00": 3, "2026-12-29 01:00": 1},
            )

    def test_rotated_log_discovery_dedup_and_directory_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            active = root / "helpline.log"
            rot1 = root / "helpline.log.1"
            rot2 = root / "helpline.log.2"
            rot2.write_text("", encoding="utf-8")
            rot1.write_text("", encoding="utf-8")
            active.write_text("", encoding="utf-8")

            ordered = stats.discover_log_files([active, rot1, rot2, active])
            self.assertEqual(ordered, [rot2, rot1, active])

            with self.assertRaises(FileNotFoundError):
                stats.discover_log_files([root])

            orig_default = stats.DEFAULT_LOG_PATH
            try:
                stats.DEFAULT_LOG_PATH = active
                discovered = stats.discover_log_files()
                self.assertEqual(discovered, [rot2, rot1, active])
            finally:
                stats.DEFAULT_LOG_PATH = orig_default

    def test_since_filtering_and_aware_since(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "helpline.log"
            log.write_text(SAMPLE_LOG, encoding="utf-8")

            result = stats.parse_logs([log], since=datetime(2026, 12, 28, 19, 40, 30))
            self.assertEqual(result["total_calls"], 2)
            self.assertEqual(result["busy_calls"], 0)
            self.assertEqual(result["by_path"], {"reject": 1, "voicemail": 1})
            self.assertEqual(result["completed_calls"], 1)
            self.assertEqual(result["early_hangups"], 1)

            aware = stats.parse_since("2026-12-28T19:40:30+01:00", tz_name="Europe/Berlin")
            self.assertIsNotNone(aware.tzinfo)
            result2 = stats.parse_logs(
                [log], since=aware, tz_name="Europe/Berlin", log_tz_name="Europe/Berlin"
            )
            self.assertEqual(result2["total_calls"], 2)

    def test_corrupt_timestamp_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "helpline.log"
            log.write_text(
                "2026-99-99 99:99:99,000 INFO complaint-helpline: corrupt\n"
                + SAMPLE_LOG,
                encoding="utf-8",
            )
            result = stats.parse_logs([log])
            self.assertEqual(result["total_calls"], 4)

    def test_cli_text_json_and_empty_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "helpline.log"
            log.write_text(SAMPLE_LOG, encoding="utf-8")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = stats.main([str(log)])
            self.assertEqual(rc, 0)
            text = buf.getvalue()
            self.assertIn("Total calls:     4 (busy: 1)", text)
            self.assertIn("voicemail", text)
            self.assertIn("reject", text)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = stats.main([str(log), "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["total_calls"], 4)
            self.assertEqual(data["completed_calls"], 2)
            self.assertEqual(len(data["last_24h"]), 24)
            self.assertIn("current_hour_projected", data)
            self.assertIn("timezone", data)
            self.assertIn("Last 24h (hourly,", text)

            empty_log = Path(tmp) / "empty.log"
            empty_log.write_text(
                "2026-12-28 20:00:00,000 INFO complaint-helpline: Registration event: REGISTER_OK (200 OK)\n",
                encoding="utf-8",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = stats.main([str(empty_log)])
            self.assertEqual(rc, 0)
            self.assertIn("No calls found in the inspected log(s).", buf.getvalue())

    def test_last_24h_buckets_and_histogram_unscaled(self) -> None:
        by_hour = {
            "2026-12-28 19:00": 3,
            "2026-12-28 21:00": 1,
            "2026-12-29 01:00": 4,
            "2026-12-29 20:00": 2,
        }
        now = datetime(2026, 12, 29, 20, 30, 0)
        buckets = stats.build_last_24h_buckets(by_hour, now=now)

        self.assertEqual(len(buckets), 24)
        self.assertEqual(buckets[0], ("2026-12-28 21:00", 1))
        self.assertEqual(buckets[-1], ("2026-12-29 20:00", 2))
        self.assertNotIn("2026-12-28 19:00", dict(buckets))
        self.assertEqual(dict(buckets)["2026-12-29 00:00"], 0)

        lines = stats.format_last_24h_histogram(buckets)
        self.assertEqual(lines[0], "Last 24h (hourly, 7 calls):")
        self.assertEqual(lines[1], "  12-28 21:00    1 | #")
        self.assertEqual(lines[2], "  12-28 22:00    0 |")
        self.assertIn("  12-29 01:00    4 | ####", lines)
        self.assertEqual(lines[-1], "  12-29 20:00    2 | ##")

    def test_last_24h_histogram_scaled_and_legend_suppression(self) -> None:
        buckets = [
            ("2026-12-29 18:00", 1),
            ("2026-12-29 19:00", 64),
            ("2026-12-29 20:00", 0),
        ]
        lines = stats.format_last_24h_histogram(buckets, max_width=32)
        self.assertEqual(
            lines[0], "Last 24h (hourly, 65 calls) [scaled to 32 cols]:"
        )
        self.assertEqual(lines[1], "  12-29 18:00    1 | #")
        self.assertEqual(lines[2], "  12-29 19:00   64 | " + "#" * 32)
        self.assertEqual(lines[3], "  12-29 20:00    0 |")

        # Heavy scaling where projected delta rounds to 0 columns omits ': = projected'
        heavy = [("2026-12-29 18:00", 1000), ("2026-12-29 19:00", 10)]
        hlines = stats.format_last_24h_histogram(heavy, max_width=32, projected_last=12)
        self.assertNotIn(": = projected", hlines[0])

    def test_format_stats_includes_last_24h_histogram(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "helpline.log"
            log.write_text(SAMPLE_LOG, encoding="utf-8")
            now = datetime(2026, 12, 29, 12, 15, 0)
            result = stats.parse_logs([log], now=now)
            rendered = stats.format_stats(result, now=now)
            self.assertIn("Last 24h (hourly,", rendered)
            self.assertIn("4 calls):", rendered)
            self.assertIn("  12-28 19:00    3 | ###", rendered)
            self.assertIn("  12-29 01:00    1 | #", rendered)
            self.assertNotIn("By hour:", rendered)

    def test_project_current_hour_edge_cases_and_since(self) -> None:
        self.assertIsNone(
            stats.project_current_hour(5, datetime(2026, 12, 29, 20, 4, 59))
        )
        self.assertIsNone(
            stats.project_current_hour(0, datetime(2026, 12, 29, 20, 30, 0))
        )
        self.assertEqual(
            stats.project_current_hour(4, datetime(2026, 12, 29, 20, 30, 0)), 8
        )
        self.assertEqual(
            stats.project_current_hour(4, datetime(2026, 12, 29, 20, 59, 59)), 4
        )
        # --since at 14:20, now at 14:30 -> 10 min elapsed, 2 calls => 12/hr
        self.assertEqual(
            stats.project_current_hour(
                2,
                datetime(2026, 12, 29, 14, 30, 0),
                since=datetime(2026, 12, 29, 14, 20, 0),
            ),
            12,
        )

    def test_histogram_projection_unscaled_and_scaled(self) -> None:
        buckets = [
            ("2026-12-29 18:00", 7),
            ("2026-12-29 19:00", 4),
        ]
        unscaled = stats.format_last_24h_histogram(
            buckets, max_width=32, projected_last=8
        )
        self.assertEqual(
            unscaled[0], "Last 24h (hourly, 11 calls; : = projected):"
        )
        self.assertEqual(unscaled[1], "  12-29 18:00    7 | #######")
        self.assertEqual(unscaled[2], "  12-29 19:00    4 | ####:::: (~8)")

        scaled_buckets = [
            ("2026-12-29 18:00", 20),
            ("2026-12-29 19:00", 10),
        ]
        scaled = stats.format_last_24h_histogram(
            scaled_buckets, max_width=32, projected_last=40
        )
        self.assertEqual(
            scaled[0],
            "Last 24h (hourly, 30 calls; : = projected) [scaled to 32 cols]:",
        )
        bar_part = scaled[2].split("| ", 1)[1].split(" ", 1)[0]
        self.assertEqual(len(bar_part), 32)
        self.assertTrue(bar_part.startswith("#"))
        self.assertTrue(bar_part.endswith(":"))
        self.assertTrue(scaled[2].endswith(" (~40)"))

    def test_parse_hold_queue_and_since_boundary(self) -> None:
        hold_log = """\
2026-12-30 02:00:00,000 INFO complaint-helpline: Call #1 received -> playing path=reject clip=01-no-operator-available.wav (10.00s)
2026-12-30 02:00:02,000 INFO complaint-helpline: Call #2 received -> placed on hold (queue=1)
2026-12-30 02:00:03,000 INFO complaint-helpline: Call #3 received -> placed on hold (queue=2)
2026-12-30 02:00:04,000 INFO complaint-helpline: Rejecting concurrent incoming call (busy, escalation)
2026-12-30 02:00:06,000 INFO complaint-helpline: Call #2 left hold queue (waited=4.00s)
2026-12-30 02:00:10,000 INFO complaint-helpline: Call #1 clip finished; hanging up
2026-12-30 02:00:10,010 INFO complaint-helpline: Call #1 ended (clip=01-no-operator-available.wav elapsed=10.01s)
2026-12-30 02:00:10,020 INFO complaint-helpline: Call #3 promoted from hold (waited=7.02s) -> playing path=voicemail clip=02-duly-noted.wav (22.00s)
2026-12-30 02:00:32,020 INFO complaint-helpline: Call #3 clip finished; hanging up
2026-12-30 02:00:32,030 INFO complaint-helpline: Call #3 ended (clip=02-duly-noted.wav elapsed=22.01s)
"""
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "helpline.log"
            log.write_text(hold_log, encoding="utf-8")
            now = datetime(2026, 12, 30, 2, 30, 0)
            result = stats.parse_logs([log], now=now)
            self.assertEqual(result["total_calls"], 3)
            self.assertEqual(result["held_calls"], 2)
            self.assertEqual(result["hold_abandoned"], 1)
            self.assertEqual(result["busy_calls"], 1)
            self.assertEqual(result["completed_calls"], 2)
            self.assertEqual(result["early_hangups"], 1)
            self.assertEqual(result["by_path"], {"reject": 1, "voicemail": 1})
            rendered = stats.format_stats(result, now=now)
            self.assertIn("Total calls:     3 (busy: 1, held: 2, left hold: 1)", rendered)

            # --since between held arrival (02:00:03) and promotion (02:00:10) must NOT count Call #3
            after = stats.parse_logs(
                [log], since=datetime(2026, 12, 30, 2, 0, 5), now=now
            )
            self.assertEqual(after["total_calls"], 0)
            self.assertEqual(after["by_path"], {})
            self.assertEqual(after["completed_calls"], 0)
            self.assertEqual(after["early_hangups"], 0)
            self.assertIsNone(after["avg_listen_seconds"])
            self.assertEqual(after["hold_promoted"], 0)
            self.assertIsNone(after["avg_hold_wait_seconds"])
            self.assertIsNone(after["max_hold_wait_seconds"])

    def test_concurrency_and_hold_extension_breakdown(self) -> None:
        mixed_log = """\
2026-12-30 10:00:00,000 INFO complaint-helpline: Call #1 received -> playing path=reject clip=01-no-operator-available.wav (10.00s)
2026-12-30 10:00:02,000 INFO complaint-helpline: Call #2 received -> placed on hold (queue=1)
2026-12-30 10:00:03,000 INFO complaint-helpline: Call #3 received -> placed on hold (queue=2)
2026-12-30 10:00:04,000 INFO complaint-helpline: Ignoring concurrent incoming call (busy, escalation -> forward timeout)
2026-12-30 10:00:05,000 INFO complaint-helpline: Rejecting concurrent incoming call (busy, hold-queue-full)
2026-12-30 10:00:06,000 INFO complaint-helpline: Ignoring concurrent incoming call (busy)
2026-12-30 10:00:07,000 INFO complaint-helpline: Call #2 left hold queue (waited=5.00s)
2026-12-30 10:00:10,000 INFO complaint-helpline: Call #1 ended (clip=01-no-operator-available.wav elapsed=10.00s)
2026-12-30 10:00:10,020 INFO complaint-helpline: Call #3 promoted from hold (waited=7.02s) -> playing path=voicemail clip=02-duly-noted.wav (22.00s)
2026-12-30 10:00:32,020 INFO complaint-helpline: Call #3 ended (clip=02-duly-noted.wav elapsed=22.00s)
2026-12-30 10:01:00,000 INFO complaint-helpline: Call #4 received (via=hold) -> playing path=reject clip=02-mailbox-full.wav (12.00s)
2026-12-30 10:01:12,000 INFO complaint-helpline: Call #4 ended (clip=02-mailbox-full.wav elapsed=12.00s)
"""
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "helpline.log"
            log.write_text(mixed_log, encoding="utf-8")
            now = datetime(2026, 12, 30, 10, 30, 0)
            result = stats.parse_logs([log], now=now)
            self.assertEqual(result["total_calls"], 4)
            self.assertEqual(result["busy_calls"], 3)
            self.assertEqual(result["busy_escalation"], 1)
            self.assertEqual(result["hold_queue_full"], 1)
            self.assertEqual(result["busy_other"], 1)
            self.assertEqual(result["held_calls"], 2)
            self.assertEqual(result["hold_immediate"], 1)
            self.assertEqual(result["hold_extension_calls"], 4)
            self.assertEqual(result["hold_promoted"], 1)
            self.assertEqual(result["hold_abandoned"], 1)
            self.assertEqual(result["simultaneous_events"], 5)
            self.assertEqual(result["max_hold_queue"], 2)
            self.assertEqual(result["peak_concurrent"], 3)
            self.assertAlmostEqual(result["avg_hold_wait_seconds"], 6.01, places=2)
            self.assertAlmostEqual(result["max_hold_wait_seconds"], 7.02, places=2)
            self.assertEqual(result["by_path"], {"reject": 2, "voicemail": 1})
            self.assertEqual(result["by_clip"]["02-mailbox-full.wav"], 1)

            rendered = stats.format_stats(result, now=now)
            self.assertIn("Concurrency & Hold (Pi-observed):", rendered)
            self.assertIn(
                "Simultaneous:    5 (held: 2, escalated: 1, queue-full: 1, other: 1)",
                rendered,
            )
            self.assertIn(
                "Hold extension:  4 (held: 2, immediate: 1, queue-full: 1)",
                rendered,
            )
            self.assertIn(
                "Hold outcomes:   1 promoted | 1 left hold | avg wait: 6.01s (max 7.02s)",
                rendered,
            )
            self.assertIn(
                "Peak concurrent: 3 (1 active + max hold queue 2)", rendered
            )
            self.assertIn(
                "Note: direct PBX busy-forwards to escalation are not visible to the Pi.",
                rendered,
            )

        # No busy/hold events -> section omitted
        quiet_log = (
            "2026-12-30 10:00:00,000 INFO complaint-helpline: "
            "Call #1 received -> playing path=reject clip=01-no-operator-available.wav (10.00s)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "quiet.log"
            log.write_text(quiet_log, encoding="utf-8")
            result = stats.parse_logs([log], now=datetime(2026, 12, 30, 10, 30, 0))
            self.assertEqual(result["peak_concurrent"], 1)
            self.assertNotIn("Concurrency & Hold", stats.format_stats(result))

    def test_timezone_conversion_utc_to_berlin(self) -> None:
        utc_log = """\
2026-12-29 23:30:00,000 INFO complaint-helpline: Call #1 received -> playing path=reject clip=01-no-operator-available.wav (10.00s)
2026-12-29 23:30:10,000 INFO complaint-helpline: Call #1 ended (clip=01-no-operator-available.wav elapsed=10.00s)
2026-12-30 01:05:00,000 INFO complaint-helpline: Call #2 received -> playing path=voicemail clip=02-duly-noted.wav (20.00s)
2026-12-30 01:05:20,000 INFO complaint-helpline: Call #2 ended (clip=02-duly-noted.wav elapsed=20.00s)
2026-12-30 09:06:36,000 INFO complaint-helpline: Call #3 received -> playing path=reject clip=02-mailbox-full.wav (12.00s)
2026-12-30 09:06:48,000 INFO complaint-helpline: Call #3 ended (clip=02-mailbox-full.wav elapsed=12.00s)
"""
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "helpline.log"
            log.write_text(utc_log, encoding="utf-8")
            now_utc = datetime(2026, 12, 30, 9, 30, 0, tzinfo=timezone.utc)  # 10:30 CET
            result = stats.parse_logs(
                [log], now=now_utc, tz_name="Europe/Berlin", log_tz_name="UTC"
            )
            self.assertEqual(result["timezone"], "Europe/Berlin")
            self.assertEqual(result["tz_abbr"], "CET")
            self.assertEqual(result["first_call"], "2026-12-30 00:30:00")
            self.assertEqual(result["last_call"], "2026-12-30 10:06:36")
            self.assertEqual(result["by_day"], {"2026-12-30": 3})
            self.assertEqual(
                result["by_hour"],
                {
                    "2026-12-30 00:00": 1,
                    "2026-12-30 02:00": 1,
                    "2026-12-30 10:00": 1,
                },
            )
            self.assertEqual(result["last_24h"]["2026-12-30 10:00"], 1)
            self.assertEqual(result["current_hour_projected"], 2)

            rendered = stats.format_stats(result)
            self.assertIn("Complaint Helpline Stats (Europe/Berlin / CET)", rendered)
            self.assertIn(
                "Period:          2026-12-30 00:30:00 -> 2026-12-30 10:06:36 (CET)",
                rendered,
            )
            self.assertIn("Last 24h (hourly, CET, 3 calls; : = projected):", rendered)
            self.assertIn("  12-30 00:00    1 | #", rendered)
            self.assertIn("  12-30 02:00    1 | #", rendered)
            self.assertIn("  12-30 10:00    1 | #: (~2)", rendered)

            # --since is interpreted in Europe/Berlin when passed via parse_since
            since_cet = stats.parse_since("2026-12-30 02:00", tz_name="Europe/Berlin")
            filtered = stats.parse_logs(
                [log],
                since=since_cet,
                now=now_utc,
                tz_name="Europe/Berlin",
                log_tz_name="UTC",
            )
            self.assertEqual(filtered["total_calls"], 2)
            self.assertEqual(filtered["first_call"], "2026-12-30 02:05:00")


if __name__ == "__main__":
    unittest.main()
