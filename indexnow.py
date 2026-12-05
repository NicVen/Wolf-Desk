"""Tell Bing (and the other IndexNow search engines) about staalwag.com pages.

Google finds pages through the sitemap and Search Console. Bing, Yahoo,
DuckDuckGo, Yandex, Seznam and Naver take a direct "these pages exist" ping
instead (IndexNow, free, no account). Bing also feeds the search behind
several AI assistants, so this is cheap reach for the free calculator pages.

How it works: serve.py serves the key file at /<KEY>.txt, which proves the
ping comes from the site owner. Once after each start, if the list of pages
changed since the last ping, this module sends the full list once. A new
calculator page goes out automatically on the next deploy. Nothing here can
stop the site: it runs in a background thread and swallows errors.
"""
import hashlib
import json
import os
import sys
import time
import urllib.request

KEY = "9d74765645093bc7c0e3c5b1d81fa12b"   # public by design (served as /<KEY>.txt)
KEY_PATH = "/%s.txt" % KEY
ENDPOINT = "https://api.indexnow.org/indexnow"
HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "data", "indexnow_sent.txt")


def _digest(urls):
    return hashlib.sha256("\n".join(sorted(urls)).encode()).hexdigest()


def ping(site_url, urls, timeout=20):
    """Send the page list. Returns the HTTP status (200/202 = accepted)."""
    host = site_url.split("://", 1)[-1].strip("/")
    body = json.dumps({"host": host, "key": KEY,
                       "keyLocation": site_url.rstrip("/") + KEY_PATH,
                       "urlList": list(urls)}).encode()
    req = urllib.request.Request(ENDPOINT, data=body, method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


def ping_if_changed(site_url, urls):
    """Ping only when the page list differs from the last accepted ping."""
    d = _digest(urls)
    try:
        if open(STATE).read().strip() == d:
            return None
    except OSError:
        pass
    status = ping(site_url, urls)
    if status in (200, 202):
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        with open(STATE, "w") as f:
            f.write(d)
    return status


def run_once_later(site_url, urls, delay=90):
    """Background-thread entry: wait for the site to be up, then ping once.
    Only on the Linux server (a Windows test copy must not ping)."""
    if not sys.platform.startswith("linux") or os.environ.get("INDEXNOW", "1") == "0":
        return
    time.sleep(delay)
    try:
        print("IndexNow:", ping_if_changed(site_url, urls))
    except Exception as e:  # noqa: BLE001
        print("IndexNow: skipped:", e)
