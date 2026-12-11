"""Search-visibility tests: robots.txt, sitemap.xml, www -> apex, page heads.

Run:  python -m unittest discover -s tests -v
"""
import json
import os
import re
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import serve  # noqa: E402


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class SeoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.opener = urllib.request.build_opener(_NoRedirect)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def get(self, path, host="staalwag.com"):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path),
                                     headers={"Host": host})
        try:
            r = self.opener.open(req)
            return r.status, dict(r.headers), r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode("utf-8")

    def test_robots_on_main_site_points_to_sitemap(self):
        code, hdrs, body = self.get("/robots.txt")
        self.assertEqual(code, 200)
        self.assertTrue(hdrs["Content-Type"].startswith("text/plain"))
        self.assertIn("Allow: /", body)
        self.assertIn("Sitemap: https://staalwag.com/sitemap.xml", body)
        self.assertNotIn("Disallow: /store", body)
        self.assertNotIn("Disallow: /proof", body)

    def test_widget_only_on_its_own_path(self):
        # A string instead of a tuple once made "/" (and "/w", "/wid"...) serve
        # the calculator widget, so the WOLF desk home showed a lot size calculator.
        _, _, widget = self.get("/widget")
        for host in ("wolf.staalwag.com", "staalwag.com"):
            for path in ("/", "/w", "/wid"):
                _, _, body = self.get(path, host)
                self.assertNotEqual(body, widget, host + path)

    def test_robots_blocks_duplicate_hosts(self):
        for host in ("app.staalwag.com", "wolf.staalwag.com", "178.104.88.38.sslip.io",
                     "wolf-desk-production.up.railway.app"):
            code, _, body = self.get("/robots.txt", host)
            self.assertEqual(code, 200)
            self.assertIn("Disallow: /\n", body, host)

    def test_sitemap_lists_public_pages(self):
        code, hdrs, body = self.get("/sitemap.xml")
        self.assertEqual(code, 200)
        self.assertIn("xml", hdrs["Content-Type"])
        locs = re.findall(r"<loc>(.*?)</loc>", body)
        self.assertIn("https://staalwag.com/", locs)
        self.assertIn("https://staalwag.com/store", locs)
        for loc in locs:   # every listed page must actually load
            code, _, _ = self.get(loc[len("https://staalwag.com"):])
            self.assertEqual(code, 200, loc)

    def test_indexnow_key_file(self):
        import indexnow
        code, _, body = self.get("/%s.txt" % indexnow.KEY)
        self.assertEqual(code, 200)
        self.assertEqual(body.strip(), indexnow.KEY)

    def test_indexnow_pings_only_when_pages_change(self):
        import tempfile
        import indexnow
        sent = []
        real_submit, real_state = indexnow.submit, indexnow.STATE
        indexnow.submit = lambda paths: sent.append(list(paths)) or 202
        indexnow.STATE = os.path.join(tempfile.mkdtemp(), "sent.txt")
        try:
            paths = ["/", "/store"]
            self.assertEqual(indexnow.ping_if_changed(paths), 202)
            self.assertIsNone(indexnow.ping_if_changed(paths))
            paths.append("/new-page")
            self.assertEqual(indexnow.ping_if_changed(paths), 202)
            self.assertEqual(len(sent), 2)
        finally:
            indexnow.submit, indexnow.STATE = real_submit, real_state

    def test_www_redirects_to_apex(self):
        code, hdrs, _ = self.get("/store?ref=x", "www.staalwag.com")
        self.assertEqual(code, 301)
        self.assertEqual(hdrs["Location"], "https://staalwag.com/store?ref=x")

    def test_homepage_head(self):
        _, _, body = self.get("/")
        self.assertIn('<link rel="canonical" href="https://staalwag.com/"', body)
        self.assertIn("STAALCALIBUR", re.search(r"<title>(.*?)</title>", body).group(1))
        self.assertIn('href="/store"', body)
        self.assertIn('name="google-site-verification"', body)
        ld = re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S)
        graph = json.loads(ld.group(1))["@graph"]
        names = {g["name"] for g in graph}
        self.assertTrue({"STAALWAG", "STAALCALIBUR"} <= names)
        self.assertNotRegex(body, r'og:image" content="/')

    def test_store_head(self):
        _, _, body = self.get("/store")
        self.assertIn('<link rel="canonical" href="https://staalwag.com/store"', body)
        json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S).group(1))

    def test_play_link_is_tagged_and_counted(self):
        code, hdrs, _ = self.get("/play?s=Telegram-Gold")
        self.assertEqual(code, 302)
        loc = hdrs["Location"]
        self.assertTrue(loc.startswith("https://play.google.com/store/apps/details?id=com.staalwag.staalcalibur&referrer="))
        self.assertIn("utm_source%3Dtelegram-gold", loc)
        code, hdrs, _ = self.get("/play?s=<script>")
        self.assertIn("utm_source%3Dscript", hdrs["Location"])
        self.assertIn("Disallow: /play", self.get("/robots.txt")[2])

    def test_lot_size_calculator_page(self):
        code, _, body = self.get("/lot-size-calculator")
        self.assertEqual(code, 200)
        self.assertIn('<link rel="canonical" href="https://staalwag.com/lot-size-calculator"', body)
        self.assertIn('href="/play?s=calc-page"', body)
        json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S).group(1))
        for word in ("BUY", "SELL"):   # facts-only rule
            self.assertNotRegex(body, r"\b%s\b" % word)
        code, hdrs, _ = self.get("/position-size-calculator")
        self.assertEqual(code, 301)
        self.assertEqual(hdrs["Location"], "/lot-size-calculator")

    def test_site_and_download_point_to_play(self):
        self.assertIn('href="/play?s=site"', self.get("/")[2])
        self.assertIn('href="/play?s=download"', self.get("/download")[2])

    def test_pip_value_calculator_page(self):
        code, _, body = self.get("/pip-value-calculator")
        self.assertEqual(code, 200)
        self.assertIn('<link rel="canonical" href="https://staalwag.com/pip-value-calculator"', body)
        self.assertIn('href="/play?s=pip-page"', body)
        json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S).group(1))
        for word in ("BUY", "SELL"):   # facts-only rule
            self.assertNotRegex(body, r"\b%s\b" % word)
        self.assertIn('href="/pip-value-calculator"', self.get("/lot-size-calculator")[2])

    def test_risk_reward_calculator_page(self):
        code, _, body = self.get("/risk-reward-calculator")
        self.assertEqual(code, 200)
        self.assertIn('<link rel="canonical" href="https://staalwag.com/risk-reward-calculator"', body)
        self.assertIn('href="/play?s=rr-page"', body)
        json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S).group(1))
        for word in ("BUY", "SELL"):   # facts-only rule
            self.assertNotRegex(body, r"\b%s\b" % word)
        for other in ("/lot-size-calculator", "/pip-value-calculator"):
            self.assertIn('href="/risk-reward-calculator"', self.get(other)[2])

    def test_prop_firm_drawdown_calculator_page(self):
        code, _, body = self.get("/prop-firm-drawdown-calculator")
        self.assertEqual(code, 200)
        self.assertIn('<link rel="canonical" href="https://staalwag.com/prop-firm-drawdown-calculator"', body)
        self.assertIn('href="/play?s=prop-page"', body)
        json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S).group(1))
        for word in ("BUY", "SELL"):   # facts-only rule
            self.assertNotRegex(body, r"\b%s\b" % word)
        for other in ("/lot-size-calculator", "/pip-value-calculator", "/risk-reward-calculator"):
            self.assertIn('href="/prop-firm-drawdown-calculator"', self.get(other)[2])


    def test_margin_calculator_page(self):
        code, _, body = self.get("/margin-calculator")
        self.assertEqual(code, 200)
        self.assertIn('<link rel="canonical" href="https://staalwag.com/margin-calculator"', body)
        self.assertIn('href="/play?s=margin-page"', body)
        json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S).group(1))
        for word in ("BUY", "SELL"):   # facts-only rule
            self.assertNotRegex(body, r"\b%s\b" % word)
        for other in ("/lot-size-calculator", "/pip-value-calculator", "/risk-reward-calculator",
                      "/prop-firm-drawdown-calculator"):
            self.assertIn('href="/margin-calculator"', self.get(other)[2])

    def test_forex_market_hours_page(self):
        code, _, body = self.get("/forex-market-hours")
        self.assertEqual(code, 200)
        self.assertIn('<link rel="canonical" href="https://staalwag.com/forex-market-hours"', body)
        self.assertIn('href="/play?s=hours-page"', body)
        json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S).group(1))
        for word in ("BUY", "SELL"):   # facts-only rule
            self.assertNotRegex(body, r"\b%s\b" % word)
        for other in ("/lot-size-calculator", "/pip-value-calculator", "/risk-reward-calculator",
                      "/prop-firm-drawdown-calculator", "/margin-calculator"):
            self.assertIn('href="/forex-market-hours"', self.get(other)[2])

    def test_gold_trading_hours_page(self):
        code, _, body = self.get("/gold-trading-hours")
        self.assertEqual(code, 200)
        self.assertIn('<link rel="canonical" href="https://staalwag.com/gold-trading-hours"', body)
        self.assertIn('href="/play?s=gold-hours-page"', body)
        json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S).group(1))
        for word in ("BUY", "SELL"):   # facts-only rule
            self.assertNotRegex(body, r"\b%s\b" % word)
        for other in ("/lot-size-calculator", "/pip-value-calculator", "/risk-reward-calculator",
                      "/prop-firm-drawdown-calculator", "/margin-calculator", "/forex-market-hours"):
            self.assertIn('href="/gold-trading-hours"', self.get(other)[2])
        self.assertIn("/gold-trading-hours", self.get("/sitemap.xml")[2])

    def test_robots_does_not_block_public_pages(self):
        rules = [l.split(":", 1)[1].strip() for l in self.get("/robots.txt")[2].splitlines()
                 if l.startswith("Disallow:")]

        def blocked(url):   # Google's matching: prefix, '$' anchors the end
            return any(url == r[:-1] if r.endswith("$") else url.startswith(r) for r in rules)
        for url in ["/", "/lot-size-calculator", "/gold-trading-hours", "/pip-value-calculator",
                    "/forex-market-hours", "/margin-calculator", "/store", "/proof", "/download"]:
            self.assertFalse(blocked(url), url)
        for url in ["/l", "/l?k=1", "/go", "/go?t=x", "/play?s=site", "/stats", "/app"]:
            self.assertTrue(blocked(url), url)

    def test_drawdown_recovery_page(self):
        code, _, body = self.get("/drawdown-recovery-calculator")
        self.assertEqual(code, 200)
        self.assertIn('<link rel="canonical" href="https://staalwag.com/drawdown-recovery-calculator"', body)
        self.assertIn('href="/play?s=recovery-page"', body)
        json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S).group(1))
        for word in ("BUY", "SELL"):   # facts-only rule
            self.assertNotRegex(body, r"\b%s\b" % word)
        for other in ("/lot-size-calculator", "/pip-value-calculator", "/risk-reward-calculator",
                      "/prop-firm-drawdown-calculator", "/margin-calculator", "/forex-market-hours",
                      "/gold-trading-hours"):
            self.assertIn('href="/drawdown-recovery-calculator"', self.get(other)[2])
        self.assertIn("/drawdown-recovery-calculator", self.get("/sitemap.xml")[2])

    def test_compound_growth_page(self):
        code, _, body = self.get("/compound-growth-calculator")
        self.assertEqual(code, 200)
        self.assertIn('<link rel="canonical" href="https://staalwag.com/compound-growth-calculator"', body)
        self.assertIn('href="/play?s=compound-page"', body)
        json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S).group(1))
        for word in ("BUY", "SELL"):   # facts-only rule
            self.assertNotRegex(body, r"\b%s\b" % word)
        for other in ("/lot-size-calculator", "/pip-value-calculator", "/risk-reward-calculator",
                      "/prop-firm-drawdown-calculator", "/margin-calculator", "/forex-market-hours",
                      "/gold-trading-hours", "/drawdown-recovery-calculator"):
            self.assertIn('href="/compound-growth-calculator"', self.get(other)[2])
        self.assertIn("/compound-growth-calculator", self.get("/sitemap.xml")[2])

    def test_nas100_lot_size_page(self):
        code, _, body = self.get("/nas100-lot-size-calculator")
        self.assertEqual(code, 200)
        self.assertIn('<link rel="canonical" href="https://staalwag.com/nas100-lot-size-calculator"', body)
        self.assertIn('href="/play?s=nas100-page"', body)
        json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S).group(1))
        for word in ("BUY", "SELL"):   # facts-only rule
            self.assertNotRegex(body, r"\b%s\b" % word)
        for other in ("/lot-size-calculator", "/pip-value-calculator", "/risk-reward-calculator",
                      "/prop-firm-drawdown-calculator", "/margin-calculator", "/forex-market-hours",
                      "/gold-trading-hours", "/drawdown-recovery-calculator", "/compound-growth-calculator"):
            self.assertIn('href="/nas100-lot-size-calculator"', self.get(other)[2])
        self.assertIn("/nas100-lot-size-calculator", self.get("/sitemap.xml")[2])

    def test_what_is_a_lot_page(self):
        code, _, body = self.get("/what-is-a-lot-in-forex")
        self.assertEqual(code, 200)
        self.assertIn('<link rel="canonical" href="https://staalwag.com/what-is-a-lot-in-forex"', body)
        self.assertIn('href="/play?s=lots-page"', body)
        json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S).group(1))
        for word in ("BUY", "SELL"):   # facts-only rule
            self.assertNotRegex(body, r"\b%s\b" % word)
        for other in ("/lot-size-calculator", "/pip-value-calculator", "/risk-reward-calculator",
                      "/prop-firm-drawdown-calculator", "/margin-calculator", "/forex-market-hours",
                      "/gold-trading-hours", "/drawdown-recovery-calculator", "/compound-growth-calculator",
                      "/nas100-lot-size-calculator"):
            self.assertIn('href="/what-is-a-lot-in-forex"', self.get(other)[2])
        self.assertIn("/what-is-a-lot-in-forex", self.get("/sitemap.xml")[2])

    def test_staalcalibur_brand_page(self):
        # Google auto-corrects "staalcalibur" to "soul calibur"; this page owns the exact word.
        for path in ("/staalcalibur", "/STAALCALIBUR", "/staalcalibur-app"):
            code, _, body = self.get(path)
            self.assertEqual(code, 200)
        self.assertIn('<link rel="canonical" href="https://staalwag.com/staalcalibur"', body)
        self.assertIn("<h1>STAALCALIBUR", body)
        self.assertIn('href="/play?s=brand-page"', body)
        self.assertNotIn("Get it free", body)          # the app is a paid subscription after the trial
        json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', body, re.S).group(1))
        for word in ("BUY", "SELL"):   # facts-only rule
            self.assertNotRegex(body, r"\b%s\b" % word)
        for other in ("/", "/lot-size-calculator", "/what-is-a-lot-in-forex"):
            self.assertIn('href="/staalcalibur"', self.get(other)[2])
        self.assertIn("/staalcalibur", self.get("/sitemap.xml")[2])

    def test_pages_do_not_call_the_paid_app_free(self):
        for path in ("/lot-size-calculator", "/what-is-a-lot-in-forex", "/gold-trading-hours"):
            body = self.get(path)[2]
            self.assertNotIn("Get it free on Google Play", body)
            self.assertNotIn("free Android app", body)

if __name__ == "__main__":
    unittest.main()
