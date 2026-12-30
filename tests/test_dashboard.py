import contextlib
from http.client import HTTPConnection
import io
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import dashboard  # noqa: E402

SAMPLE_LOG = """\
2026-12-30 10:00:00,000 INFO complaint-helpline: Call #1 received -> playing path=reject clip=01-no-operator-available.wav (10.00s)
2026-12-30 10:00:02,000 INFO complaint-helpline: Call #2 received -> placed on hold (queue=1)
2026-12-30 10:00:10,000 INFO complaint-helpline: Call #1 ended (clip=01-no-operator-available.wav elapsed=10.00s)
2026-12-30 10:00:10,050 INFO complaint-helpline: Call #2 promoted from hold (waited=8.05s) -> playing path=voicemail clip=02-duly-noted.wav (20.00s)
2026-12-30 10:00:30,050 INFO complaint-helpline: Call #2 ended (clip=02-duly-noted.wav elapsed=20.00s)
2026-12-30 10:05:00,000 INFO complaint-helpline: Call #3 received (via=hold) -> playing path=reject clip=02-mailbox-full.wav (12.00s)
2026-12-30 10:05:12,000 INFO complaint-helpline: Call #3 ended (clip=02-mailbox-full.wav elapsed=12.00s)
"""


class DashboardTests(unittest.TestCase):
    def test_render_escapes_script_closing_tag(self) -> None:
        hostile = "</script><script>alert(1)</script>"
        html = dashboard.render_dashboard_html(
            {
                "total_calls": 1,
                "busy_calls": 0,
                "by_path": {"reject": 1},
                "by_clip": {hostile: 1},
                "clip_paths": {hostile: "reject"},
                "by_day": {"2026-12-30": 1},
                "last_24h": {"2026-12-30 10:00": 1},
            },
            refresh_seconds=15,
            live_endpoint="/api/stats.json",
        )
        self.assertNotIn("</script><script>alert(1)</script>", html)
        self.assertIn("<\\/script><script>alert(1)<\\/script>", html)

    def test_output_cli_writes_static_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "helpline.log"
            out = root / "snapshot.html"
            log.write_text(SAMPLE_LOG, encoding="utf-8")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = dashboard.main(
                    [str(log), "--log-tz", "UTC", "--output", str(out)]
                )
            self.assertEqual(rc, 0)
            self.assertTrue(out.is_file())
            html = out.read_text(encoding="utf-8")
            self.assertIn('"liveEndpoint": null', html)
            self.assertIn('"total_calls": 3', html)
            self.assertIn('"hold_extension_calls": 2', html)
            self.assertIn("02-duly-noted.wav", html)

    def test_live_server_headers_api_and_404(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "helpline.log"
            log.write_text(SAMPLE_LOG, encoding="utf-8")

            server = dashboard.DashboardServer(
                ("127.0.0.1", 0),
                dashboard.DashboardHandler,
                paths=[log],
                since=None,
                tz_name="Europe/Berlin",
                log_tz_name="UTC",
                refresh_seconds=10,
                verbose=False,
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/")
                    resp = conn.getresponse()
                    raw_html = resp.read()
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/html", resp.getheader("Content-Type", ""))
                    self.assertIn(
                        "default-src 'none'",
                        resp.getheader("Content-Security-Policy", ""),
                    )
                    self.assertEqual(
                        resp.getheader("X-Content-Type-Options"), "nosniff"
                    )
                    self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")
                    self.assertEqual(resp.getheader("Cache-Control"), "no-store")
                    html = raw_html.decode("utf-8")
                    self.assertIn("Complaint Helpline Dashboard", html)
                    self.assertIn('"/api/stats.json"', html)
                finally:
                    conn.close()

                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/api/stats.json")
                    resp = conn.getresponse()
                    raw_json = resp.read()
                    self.assertEqual(resp.status, 200)
                    self.assertIn(
                        "application/json", resp.getheader("Content-Type", "")
                    )
                    data = json.loads(raw_json.decode("utf-8"))
                    self.assertEqual(data["total_calls"], 3)
                    self.assertEqual(
                        data["by_path"], {"reject": 2, "voicemail": 1}
                    )
                    self.assertEqual(
                        data["clip_paths"],
                        {
                            "01-no-operator-available.wav": "reject",
                            "02-duly-noted.wav": "voicemail",
                            "02-mailbox-full.wav": "reject",
                        },
                    )
                    self.assertEqual(data["hold_extension_calls"], 2)
                    self.assertEqual(len(data["last_24h"]), 24)
                    self.assertIn("generated_at", data)
                finally:
                    conn.close()

                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/does-not-exist")
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, 404)
                finally:
                    conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
