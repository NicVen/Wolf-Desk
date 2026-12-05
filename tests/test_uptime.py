"""Uptime watch (deploy/uptime.sh): one Telegram when a site goes down, one
when it's back, nothing while it stays the same; and a warning if the
Caddyfile loses our sites (the 2026-11 outage)."""
import http.server
import os
import shutil
import subprocess
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "deploy", "uptime.sh")


class _H(http.server.BaseHTTPRequestHandler):
    status = 200

    def do_GET(self):
        self.send_response(type(self).status)
        self.end_headers()

    def log_message(self, *a):
        pass


@unittest.skipUnless(shutil.which("bash") and shutil.which("curl"), "needs bash + curl")
class Uptime(unittest.TestCase):
    def setUp(self):
        _H.status = 200
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), _H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.log = os.path.join(self.tmp, "tg.log")
        self.caddy = os.path.join(self.tmp, "Caddyfile")
        with open(self.caddy, "w") as f:
            f.write("staalwag.com {\n reverse_proxy 127.0.0.1:8777\n}\n")
        port = self.srv.server_address[1]
        self.env = dict(os.environ,
                        UPTIME_TARGETS="Site|http://127.0.0.1:%d/\nDead|http://127.0.0.1:1/" % port,
                        UPTIME_STATE=os.path.join(self.tmp, "state"),
                        UPTIME_CADDYFILE=self.caddy,
                        UPTIME_ENV_FILE=os.path.join(self.tmp, "none.env"),
                        UPTIME_RETRY_WAIT="0",
                        UPTIME_TG_LOG=self.log)

    def run_once(self):
        open(self.log, "w").close()
        subprocess.run(["bash", SCRIPT], env=self.env, check=True, timeout=60,
                       stdout=subprocess.DEVNULL)
        with open(self.log) as f:
            return [l for l in f.read().splitlines() if l]

    def test_down_then_quiet_then_back(self):
        msgs = self.run_once()
        self.assertEqual(len(msgs), 1)
        self.assertIn("Dead is DOWN (no answer)", msgs[0])
        self.assertEqual(self.run_once(), [])          # still down: no repeat
        _H.status = 503
        msgs = self.run_once()
        self.assertEqual(len(msgs), 1)
        self.assertIn("Site is DOWN (error 503)", msgs[0])
        _H.status = 200
        msgs = self.run_once()
        self.assertEqual(len(msgs), 1)
        self.assertIn("Site is back up", msgs[0])

    def test_client_errors_are_not_outages(self):
        _H.status = 404                                 # e.g. a page moved: site is up
        self.assertFalse([m for m in self.run_once() if "Site" in m])

    def test_blank_caddyfile_warns_once_then_clears(self):
        open(self.caddy, "w").close()
        self.assertTrue(any("Caddyfile" in m for m in self.run_once()))
        self.assertFalse(any("Caddyfile" in m for m in self.run_once()))
        with open(self.caddy, "w") as f:
            f.write("staalwag.com {}\n")
        self.assertTrue(any("back in place" in m for m in self.run_once()))


if __name__ == "__main__":
    unittest.main()
