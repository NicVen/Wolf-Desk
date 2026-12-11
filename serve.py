"""WOLF INTRADAY INTEL DESK — dashboard server (local + Railway-ready).

Access control (the real anti-share gate):
  Primary  = "Log in with Telegram" -> we verify the login is genuine, then
             check the user is a MEMBER of a VIP channel (bot getChatMember).
             Non-members are rejected. Nothing to copy/share: a forwarded link
             is useless to anyone who isn't in the paid channel, and access
             dies automatically when you remove a non-payer from the channel.
  Fallback = WOLF_PASS (admin only) via ?key= — set it for yourself, leave the
             members on Telegram login. Empty WOLF_PASS = open locally.

Env:
  TELEGRAM_BOT_TOKEN   bot token (verifies login signature + membership)
  BOT_USERNAME         bot @username without @ (default Staalwag_wolf_Bot)
  VIP_CHANNELS         comma-separated channel ids members must belong to
  SESSION_SECRET       cookie-signing secret (default derived from bot token)
  WOLF_PASS            optional admin bypass
  PORT / REFRESH_MIN   provided by Railway / defaults

Routes:
  /                 dashboard (or Telegram login if not authed)
  /auth             Telegram login redirect target (verifies + sets session)
  /data?class=fx    that class's opportunities json
  /refresh?class=fx run pipeline for that class, return fresh json
  /news?name=Gold   live headlines on demand
"""
import http.server, socketserver, json, os, sys, io, contextlib, threading, time
import proof_ssr
import hashlib, hmac, base64, urllib.parse, urllib.request, urllib.error
from urllib.parse import urlparse, parse_qs, urlencode

try:
    import truststore; truststore.inject_into_ssl()
except Exception:
    pass
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
sys.path.insert(0, HERE)
import run                      # noqa
import watchdog
import atomicio
import proof_labels
from guardian import rules as guardian_rules
from guardian import mt5 as guardian_mt5
from guardian import live as guardian_live
from guardian import propfirms as guardian_propfirms
import app_tools
import app_stats
import play_sync
from scout.news import headlines

PORT        = int(os.environ.get("PORT", "8777"))
# Bind address. Default 0.0.0.0 (LAN/direct). Behind a reverse proxy (Caddy on
# the VPS) set BIND_ADDR=127.0.0.1 so only the proxy — not the whole internet —
# can reach the app port.
BIND_ADDR   = os.environ.get("BIND_ADDR", "0.0.0.0")
WOLF_PASS   = os.environ.get("WOLF_PASS", "")           # admin bypass only
REFRESH_MIN = int(os.environ.get("REFRESH_MIN", "20"))
CLASSES     = ("commodities", "fx", "indices", "stocks", "crypto")

BOT_TOKEN    = os.environ.get("TELEGRAM_BOT_TOKEN", "")
BOT_USERNAME = os.environ.get("BOT_USERNAME", "Staalwag_wolf_Bot")
VIP_CHANNELS = [c.strip() for c in os.environ.get(
    "VIP_CHANNELS", "-1003988735239,-1004401575622").split(",") if c.strip()]
SESSION_SECRET = os.environ.get("SESSION_SECRET", "") or ("wolf-" + BOT_TOKEN)
# Short session = near-instant revoke: a removed member's session dies within
# SESSION_HOURS. Members just re-tap "Log in with Telegram" (one tap). Env override.
SESSION_TTL  = int(float(os.environ.get("SESSION_HOURS", "12")) * 3600)


# ---------------------------------------------------------------- auth helpers
def verify_telegram_login(params: dict) -> str | None:
    """Validate the Telegram Login Widget signature. Returns user id or None."""
    if not BOT_TOKEN or "hash" not in params:
        return None
    recv_hash = params.get("hash", [""])[0]
    pairs = {k: v[0] for k, v in params.items() if k != "hash"}
    data_check = "\n".join("%s=%s" % (k, pairs[k]) for k in sorted(pairs))
    secret = hashlib.sha256(BOT_TOKEN.encode()).digest()
    calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, recv_hash):
        return None
    try:
        if time.time() - int(pairs.get("auth_date", "0")) > 86400:
            return None   # stale login (>1 day)
    except ValueError:
        return None
    return pairs.get("id")


def is_vip_member(uid: str) -> bool:
    """True if the user is in any VIP channel (creator/admin/member)."""
    if not BOT_TOKEN or not uid:
        return False
    for cid in VIP_CHANNELS:
        try:
            r = requests.get("https://api.telegram.org/bot%s/getChatMember" % BOT_TOKEN,
                             params={"chat_id": cid, "user_id": uid}, timeout=15)
            j = r.json()
            if j.get("ok") and j["result"].get("status") in (
                    "creator", "administrator", "member"):
                return True
        except Exception as e:
            print("WOLF: getChatMember error:", e)
    return False


def make_session(uid: str) -> str:
    exp = str(int(time.time()) + SESSION_TTL)
    body = "%s.%s" % (uid, exp)
    sig = hmac.new(SESSION_SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()[:32]
    return base64.urlsafe_b64encode(("%s.%s" % (body, sig)).encode()).decode()


def make_login_token(uid: str, ttl: int = 900) -> str:
    """Short-lived (15 min) one-hop token the bot hands out; /go swaps it for a session."""
    exp = str(int(time.time()) + ttl)
    body = "L.%s.%s" % (uid, exp)
    sig = hmac.new(SESSION_SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()[:32]
    return base64.urlsafe_b64encode(("%s.%s" % (body, sig)).encode()).decode()


def verify_login_token(token: str):
    try:
        raw = base64.urlsafe_b64decode(token.encode()).decode()
        tag, uid, exp, sig = raw.split(".")
        body = "%s.%s.%s" % (tag, uid, exp)
        good = hmac.new(SESSION_SECRET.encode(), body.encode(),
                        hashlib.sha256).hexdigest()[:32]
        if tag == "L" and hmac.compare_digest(good, sig) and int(exp) > time.time():
            return uid
    except Exception:
        pass
    return None


def check_session(token: str) -> bool:
    try:
        raw = base64.urlsafe_b64decode(token.encode()).decode()
        uid, exp, sig = raw.split(".")
        body = "%s.%s" % (uid, exp)
        good = hmac.new(SESSION_SECRET.encode(), body.encode(),
                        hashlib.sha256).hexdigest()[:32]
        return hmac.compare_digest(good, sig) and int(exp) > time.time()
    except Exception:
        return False


# ---------------------------------------------------------------- FX tools
_CAL = {"ts": 0.0, "data": []}

def get_calendar() -> list:
    """This week's economic calendar (free faireconomy feed), cached 30 min."""
    if time.time() - _CAL["ts"] < 1800 and _CAL["data"]:
        return _CAL["data"]
    try:
        r = requests.get("https://nfs.faireconomy.media/ff_calendar_thisweek.json",
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=25)
        rows = []
        for e in r.json():
            rows.append({
                "date": (e.get("date") or "")[:10],
                "time": (e.get("date") or "")[11:16],
                "currency": e.get("country", ""),
                "impact": e.get("impact", ""),
                "title": e.get("title", ""),
                "forecast": e.get("forecast", ""),
                "previous": e.get("previous", ""),
                "ts": guardian_rules.parse_event_time(e.get("date")),
            })
        _CAL["data"] = rows; _CAL["ts"] = time.time()
    except Exception as e:
        print("WOLF: calendar fetch error:", e)
    return _CAL["data"]


# Central-bank policy rates — auto-scraped from global-rates.com, cached 12h.
# Fallback values (from global-rates) used if the scrape fails. Format:
# currency -> (rate %, last_change ISO).
_RATE_FALLBACK = {
    "USD": (3.75, "2025-11-12"), "EUR": (2.40, "2026-06-11"),
    "GBP": (3.75, "2025-12-18"), "JPY": (1.00, "2026-06-16"),
    "AUD": (4.35, "2026-05-06"), "CAD": (2.25, "2025-10-29"),
    "CHF": (0.00, "2025-06-19"), "NZD": (2.25, "2025-11-26"),
}
# global-rates bank adjective -> currency
_BANK_CCY = {"American": "USD", "European": "EUR", "British": "GBP",
             "Japanese": "JPY", "Australian": "AUD", "Canadian": "CAD",
             "Swiss": "CHF", "Zealand": "NZD"}
_RATES = {"ts": 0.0, "data": {}}

def _scrape_rates() -> dict:
    import re
    r = requests.get("https://www.global-rates.com/en/interest-rates/central-banks/",
                     headers={"User-Agent": "Mozilla/5.0"}, timeout=25)
    pat = re.compile(r"([A-Z][a-z]+) Central Bank.*?(\d+\.\d+)\s*%.*?(\d{2})-(\d{2})-(\d{4})", re.S)
    out = {}
    for adj, rate, mm, dd, yyyy in pat.findall(r.text):
        ccy = _BANK_CCY.get(adj)
        if ccy:
            out[ccy] = (float(rate), "%s-%s-%s" % (yyyy, mm, dd))
    return out

def get_rates() -> list:
    import datetime as _dt
    if time.time() - _RATES["ts"] > 43200 or not _RATES["data"]:   # 12h
        try:
            scraped = _scrape_rates()
            _RATES["data"] = {**_RATE_FALLBACK, **scraped}   # scrape wins, fallback fills gaps
            _RATES["ts"] = time.time()
            print("WOLF: rates refreshed (%d live)" % len(scraped))
        except Exception as e:
            print("WOLF: rates scrape failed, using fallback:", e)
            if not _RATES["data"]:
                _RATES["data"] = dict(_RATE_FALLBACK)
    today = _dt.date.today()
    out = []
    for ccy, (rate, last) in _RATES["data"].items():
        try:
            days_ago = (today - _dt.date.fromisoformat(last)).days
        except Exception:
            days_ago = None
        out.append({"currency": ccy, "rate": rate, "last_change": last,
                    "days_ago": days_ago})
    order = ["USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD"]
    out.sort(key=lambda x: order.index(x["currency"]) if x["currency"] in order else 99)
    return out


_FX = {}   # cache: "USDEUR" -> (rate, ts)

def fx_rate(a: str, b: str):
    """1 unit of currency a expressed in currency b (live Yahoo, cached 10 min)."""
    if not a or not b or a == b:
        return 1.0
    key = a + b
    now = time.time()
    if key in _FX and now - _FX[key][1] < 600:
        return _FX[key][0]
    hdr = {"User-Agent": "Mozilla/5.0"}
    url = "https://query1.finance.yahoo.com/v8/finance/chart/{s}?range=1d&interval=60m"
    for sym, inv in ((a + b + "=X", False), (b + a + "=X", True)):
        try:
            r = requests.get(url.format(s=sym), headers=hdr, timeout=15)
            cl = [c for c in r.json()["chart"]["result"][0]["indicators"]["quote"][0]["close"] if c]
            if cl:
                rate = (1.0 / cl[-1]) if inv else cl[-1]
                _FX[key] = (rate, now)
                return rate
        except Exception:
            continue
    return None


TG_GOLD = os.environ.get("PUBLIC_HANDLE_GOLD", "@staalwagsignals")
TG_FX   = os.environ.get("PUBLIC_HANDLE_FX", "@veldrinforex")
TG_LINK = os.environ.get("TG_LINK", "https://t.me/staalwagsignals")
WOLF_IMG = os.environ.get("WOLF_IMG", "https://wolf-desk-production.up.railway.app/wolf.png")

# --- click tracking ------------------------------------------------------------
# Posts link through /l?c=<key>; we count the click, then 302 to the real target.
# Views are Telegram-native (the eye count on each channel post) -- no build.
import sqlite3
CLICK_DB = os.environ.get("GROWTH_DB", os.path.join(HERE, "growth.db"))
_SITE = os.environ.get("WOLF_URL", "https://wolf-desk-production.up.railway.app").rstrip("/")
# Signal desks on this server (deploy/desks-setup.sh). Public path -> desk.
DESK_TRACK = {
    "/desks/gold/track_record.json": os.environ.get("GOLD_DESK_URL", "http://127.0.0.1:8781"),
    "/desks/fx/track_record.json":   os.environ.get("FX_DESK_URL", "http://127.0.0.1:8782"),
}

LINK_DEST = {
    "gold": _SITE,   # STAALWAG channel taps  -> live board (funnel to join)
    "fx":   _SITE,   # VELDRIN channel taps   -> live board
    "site": _SITE,
    "vip":  os.environ.get("VIP_LINK", TG_LINK),
}

def _click_conn():
    c = sqlite3.connect(CLICK_DB)
    c.execute("CREATE TABLE IF NOT EXISTS link_clicks("
              "key TEXT PRIMARY KEY, n INTEGER DEFAULT 0, last TEXT)")
    return c

def track_click(key):
    c = _click_conn()
    c.execute("INSERT INTO link_clicks(key,n,last) VALUES(?,1,datetime('now')) "
              "ON CONFLICT(key) DO UPDATE SET n=n+1, last=datetime('now')", (key,))
    c.commit(); c.close()

def click_stats():
    try:
        c = _click_conn()
        rows = c.execute("SELECT key,n,last FROM link_clicks ORDER BY n DESC").fetchall()
        c.close()
        return [{"key": k, "clicks": n, "last": t} for k, n, t in rows]
    except Exception:
        return []

def _xml_escape(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))

def build_rss() -> str:
    """RSS feed of intraday reads. A free RSS->X service (dlvr.it) turns each
    new item into a post on @thewolfdesk — no paid X API needed. GUIDs are
    per-day+name+verdict so nothing double-posts within a day; a fresh day = new
    posts as verdicts stand."""
    import datetime, json as _j
    day = datetime.datetime.utcnow().strftime("%Y%m%d")
    now = datetime.datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S +0000")
    items = []
    tags = {"fx": "#forex", "commodities": "#gold #commodities",
            "indices": "#indices", "stocks": "#stocks"}
    for cls in ("fx", "commodities", "indices", "stocks"):
        try:
            d = _j.load(open(os.path.join("data", "opportunities_%s.json" % cls), encoding="utf-8"))
        except Exception:
            continue
        for o in d.get("opportunities", [])[:3]:
            v = o.get("analysis", {}).get("verdict", "")
            if v not in ("BUY", "SELL"):
                continue
            handle = TG_GOLD if cls == "commodities" else TG_FX
            title = "%s — %s (score %s)" % (o["name"], v, o["score"])
            body = ("🐺 WOLF intraday read: %s %s, score %s. %s "
                    "Full case file + signals on the desk. Free: %s %s"
                    % (o["name"], v, o["score"], o.get("trend_desc", ""), handle, tags[cls]))
            guid = "%s-%s-%s" % (day, o["name"].replace(" ", ""), v)
            items.append((title, body, guid))
    if not items:
        items = [("WOLF — desk online",
                  "🐺 WOLF intraday intel desk — gold, FX, indices & stocks. "
                  "Free reads: %s %s" % (TG_GOLD, TG_FX), "%s-online" % day)]
    xi = "".join(
        "<item><title>%s</title><description>%s</description>"
        "<link>%s</link><guid isPermaLink=\"false\">%s</guid>"
        "<enclosure url=\"%s\" type=\"image/png\" length=\"0\"/>"
        "<media:content url=\"%s\" medium=\"image\" type=\"image/png\"/>"
        "<pubDate>%s</pubDate></item>"
        % (_xml_escape(t), _xml_escape(b), TG_LINK, g, WOLF_IMG, WOLF_IMG, now)
        for t, b, g in items[:12])
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel>'
            '<title>WOLF — Intraday Intel</title>'
            '<link>%s</link>'
            '<description>Intraday reads on gold, FX, indices &amp; stocks.</description>'
            '<image><url>%s</url><title>WOLF — Intraday Intel</title><link>%s</link></image>'
            '%s</channel></rss>' % (TG_LINK, WOLF_IMG, TG_LINK, xi))


def refresh_loop():
    while True:
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                run.main()
            print("WOLF: auto-refresh complete")
            watchdog.beat("refresh")
        except Exception as e:
            print("WOLF: auto-refresh error:", e)
            watchdog.beat("refresh", ok=False, err=e)
        time.sleep(REFRESH_MIN * 60)


LOGIN = """<!doctype html><meta charset=utf-8><title>WOLF</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<body style="background:#0a0e15;color:#cdd6df;font-family:Segoe UI,Arial;display:flex;
align-items:center;justify-content:center;min-height:100vh;margin:0">
<div style="background:#121820;border:1px solid #c7d2dd;border-radius:12px;padding:28px;width:320px;text-align:center">
<div style="font-size:24px;font-weight:800;letter-spacing:2px"><span style="color:#c7d2dd">WOLF</span></div>
<div style="color:#8791a0;font-size:12px;letter-spacing:2px;margin-bottom:18px">INTRADAY INTEL DESK</div>
<div style="color:#8791a0;font-size:13px;margin-bottom:18px;line-height:1.5">VIP members only.<br>Tap below — the bot checks your membership and lets you in.</div>
<a href="https://t.me/__BOT__?start=login"
 style="display:block;padding:14px;border-radius:8px;background:linear-gradient(180deg,#eaf0f5,#b7c2ce);color:#0a0e15;font-weight:800;text-decoration:none;font-size:15px">🔓 Log in with Telegram</a>
<div style="color:#6b727a;font-size:11px;margin-top:14px">Opens @__BOT__ — press START, then tap the link it sends you.</div>
</div></body>"""

DENIED = """<!doctype html><meta charset=utf-8><title>WOLF</title>
<body style="background:#0a0e15;color:#cdd6df;font-family:Segoe UI,Arial;display:flex;
align-items:center;justify-content:center;height:100vh;margin:0;text-align:center">
<div style="background:#121820;border:1px solid #b3402f;border-radius:12px;padding:28px;width:340px">
<div style="font-size:22px;font-weight:800;color:#c7d2dd;margin-bottom:8px">ACCESS DENIED</div>
<div style="color:#cdd6df;font-size:13px;margin-bottom:14px">This desk is for VIP members. Your Telegram isn't in a VIP channel.</div>
<a href="/" style="color:#c7d2dd;font-size:12px">&larr; back</a></div></body>"""


def _read(path, default=b"{}"):
    try:
        with open(path, "rb") as f:
            return f.read()
    except Exception:
        return default


# --- STAALCALIBUR app: license check against the licensing service (localhost) ---
_APP_LIC_CACHE = {}
_APP_INFO_CACHE = {}


def app_plan(info):
    """What the app's plan line says: free for now (sales paused), a trial
    with its days left, or nothing for a paid key."""
    if not info or not info.get("valid"):
        return None
    if info.get("free_period"):
        return {"kind": "free"}
    if info.get("trial"):
        left = (info.get("expires_at") or 0) - (info.get("server_time") or time.time())
        return {"kind": "trial", "days_left": max(0, int(-(-left // 86400)))}
    return None


def _app_key_info(key, dev):
    """The App key's /verify answer (valid, trial, since), cached 5 min."""
    if not key:
        return {}
    now = time.time()
    ck = key + "|" + (dev or "")
    c = _APP_INFO_CACHE.get(ck)
    if c and c[1] > now:
        return c[0]
    info = {}
    try:
        base = os.environ.get("LICENSING_URL", "http://127.0.0.1:8790")
        who = urllib.parse.quote(dev or "app")
        url = base + "/verify?product=APP&key=" + urllib.parse.quote(key) + "&account=" + who + "&machine=" + who
        with urllib.request.urlopen(url, timeout=6) as r:
            info = json.loads(r.read().decode())
    except Exception:
        info = {}
    _APP_INFO_CACHE[ck] = (info, now + 300)
    return info


def _app_license_ok(key, dev, product="APP", bind=True):
    """True if `key` unlocks `product` (the App, or an add-on such as HOURS
    bought onto it). Verifies via the licensing service on the same box;
    caches the answer for 5 min. bind=False checks the key without tying it
    to a device (the Guardian MT5 EA runs on the trader's PC, not the phone
    the key is bound to)."""
    if not key:
        return False
    now = time.time()
    ck = key + "|" + (dev or "") + "|" + product + ("" if bind else "|nobind")
    c = _APP_LIC_CACHE.get(ck)
    if c and c[1] > now:
        return c[0]
    ok = False
    try:
        base = os.environ.get("LICENSING_URL", "http://127.0.0.1:8790")
        who = urllib.parse.quote(dev or "app") if bind else ""
        url = (base + "/verify?product=" + product + "&key=" + urllib.parse.quote(key) +
               "&account=" + who + "&machine=" + who)
        with urllib.request.urlopen(url, timeout=6) as r:
            ok = bool(json.loads(r.read().decode()).get("valid"))
    except Exception:
        ok = False
    _APP_LIC_CACHE[ck] = (ok, now + 300)
    return ok


def _guardian_hours(symbol):
    """Prime Hours profile for any broker symbol (NAS100.cash -> ^NDX), or None."""
    yahoo = guardian_rules.meta(symbol)[2]
    if not yahoo:
        return None
    _hours_refresh()
    try:
        with open(_HOURS_FILE) as f:
            return json.load(f).get("symbols", {}).get(yahoo)
    except Exception:
        return None


# --- Prime Hours (app add-on): data/prime_hours.json, rebuilt weekly ----------
_HOURS_FILE = os.path.join("data", "prime_hours.json")
_HOURS_LOCK = threading.Lock()
_HOURS_MAX_AGE = 7 * 86400

def _hours_refresh():
    """Start one background rebuild when the file is missing or a week old.
    Never blocks a request; a failed build keeps the old file."""
    try:
        if time.time() - os.path.getmtime(_HOURS_FILE) < _HOURS_MAX_AGE:
            return
    except OSError:
        pass
    if not _HOURS_LOCK.acquire(blocking=False):
        return                                   # a build is already running
    def job():
        try:
            from scout import hours
            hours.build(out=_HOURS_FILE)
        except Exception as e:
            print("  [hours] build failed:", e)
        finally:
            _HOURS_LOCK.release()
    threading.Thread(target=job, daemon=True).start()


# --- Storefront proxy: same-origin bridge to the licensing service ------------
# The public sales page (storefront/) calls these so the browser never talks to
# the licensing box directly (no CORS, no exposed internal URL). Purely additive:
# none of the existing app/site/desk routes are touched.
def _lic_base():
    return os.environ.get("LICENSING_URL", "http://127.0.0.1:8790")

def _lic_get(path, timeout=6):
    """GET the licensing service; return (dict, error_str)."""
    try:
        with urllib.request.urlopen(_lic_base() + path, timeout=timeout) as r:
            return json.loads(r.read().decode()), None
    except Exception as e:
        return None, str(e)

def _lic_post(path, payload, timeout=12):
    """POST JSON to the licensing service; return (dict, error_str)."""
    try:
        body = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(_lic_base() + path, data=body,
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode()), None
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode()), None   # forward the service's error JSON
        except Exception:
            return None, "http %s" % e.code
    except Exception as e:
        return None, str(e)


# ---- Search visibility ------------------------------------------------------
# Only staalwag.com should be indexed. The WOLF desk (wolf.*) stays out of
# search by design; app.*, sslip.io and the old Railway URL serve copies of the
# same pages, so they all ask crawlers to stay out — otherwise Google splits the ranking across copies.
SITE_URL = "https://staalwag.com"
SITEMAP_PATHS = ["/", "/store", "/lot-size-calculator", "/pip-value-calculator", "/risk-reward-calculator", "/prop-firm-drawdown-calculator", "/margin-calculator", "/forex-market-hours", "/gold-trading-hours", "/drawdown-recovery-calculator", "/compound-growth-calculator", "/nas100-lot-size-calculator", "/us30-lot-size-calculator", "/silver-lot-size-calculator", "/ger40-lot-size-calculator", "/oil-lot-size-calculator", "/ftmo-drawdown-calculator", "/fundednext-drawdown-calculator", "/how-much-is-0-01-lot-gold", "/embed-calculator", "/what-is-a-lot-in-forex", "/staalcalibur", "/proof", "/privacy", "/terms"]
SITEMAP_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    + "".join("  <url><loc>%s%s</loc></url>\n" % (SITE_URL, p) for p in SITEMAP_PATHS)
    + "</urlset>\n")
# robots.txt rules are prefixes: "/l" would also block /lot-size-calculator and
# "/go" would block /gold-trading-hours, so the short redirect paths are anchored.
_ROBOTS_PRIVATE = ["/app", "/data", "/refresh", "/news", "/login", "/auth", "/go$", "/go?",
                   "/l$", "/l?", "/play", "/clicks.json", "/markov.json", "/health", "/stats", "/hit"]


# ---- Google Play links -------------------------------------------------------
# /play?s=<where> -> the STAALCALIBUR Play listing, tagged with where the visitor
# came from. The tag shows in Play Console (User acquisition, UTM) and the click
# is counted in /clicks.json as "play-<where>", so we can see which free
# channel (Telegram, a directory, a forum post, the site) actually brings installs.
PLAY_ID = "com.staalwag.staalcalibur"
PLAY_URL = "https://play.google.com/store/apps/details?id=" + PLAY_ID


def play_link(src: str) -> str:
    src = "".join(c for c in (src or "").lower() if c.isalnum() or c == "-")[:30] or "direct"
    ref = urllib.parse.quote("utm_source=%s&utm_medium=link&utm_campaign=free-launch" % src, safe="")
    return src, "%s&referrer=%s" % (PLAY_URL, ref)


def robots_txt(host: str) -> str:
    if host == "staalwag.com":
        lines = ["User-agent: *", "Allow: /"] + ["Disallow: %s" % p for p in _ROBOTS_PRIVATE]
        lines += ["", "Sitemap: %s/sitemap.xml" % SITE_URL]
    else:
        lines = ["User-agent: *", "Disallow: /"]
    return "\n".join(lines) + "\n"


NOT_FOUND_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>Page not found · STAALWAG</title>
<link rel="icon" href="/favicon-32.png"></head>
<body style="margin:0;background:#0a0e15;color:#e7edf3;font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;text-align:center;padding:60px 18px">
<h1 style="font-size:26px">Page not found</h1>
<p style="color:#7d8a9c">That link doesn't exist. Try one of these:</p>
<p><a style="color:#6ea8fe" href="/">Home</a> &middot; <a style="color:#6ea8fe" href="/lot-size-calculator">Lot size calculator</a> &middot;
<a style="color:#6ea8fe" href="/prop-firm-drawdown-calculator">Prop firm drawdown</a> &middot; <a style="color:#6ea8fe" href="/staalcalibur">STAALCALIBUR app</a></p>
</body></html>"""
GATED_PATHS = ['/markov.json']


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code, body, ctype="application/json", cookie=None):
        if isinstance(body, str): body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.headers.get("Host", "").lower().startswith("wolf."):
            # WOLF desk is not for public use: keep it and its tools out of search engines.
            self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_video(self, fp):
        # Byte-range support: Safari/iOS will not play an <video> without it,
        # and it lets every browser seek without downloading the whole file.
        import re
        size = os.path.getsize(fp)
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)$", (self.headers.get("Range") or "").strip())
        partial = bool(m) and (m.group(1) != "" or m.group(2) != "")
        if partial:
            if m.group(1) == "":
                start = max(0, size - int(m.group(2)))
            else:
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers(); return
        with open(fp, "rb") as f:
            f.seek(start)
            body = f.read(end - start + 1)
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location, cookie=None):
        self.send_response(302)
        self.send_header("Location", location)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def _authed(self, q) -> bool:
        # admin bypass
        if WOLF_PASS and q.get("key", [""])[0] == WOLF_PASS:
            return True
        ck = self.headers.get("Cookie", "")
        for part in ck.split(";"):
            part = part.strip()
            if part.startswith("wolf_session="):
                return check_session(part.split("=", 1)[1])
            if WOLF_PASS and part == ("wolf=%s" % WOLF_PASS):
                return True
        return not (WOLF_PASS or BOT_TOKEN)   # fully open only if nothing configured

    def do_POST(self):
        u = urlparse(self.path); path = u.path; q = parse_qs(u.query)
        # Admin ingest: the PC HQ publishes the public track record here.
        # Key-gated (WOLF_PASS) so only the operator can update the proof wall.
        if path == "/proof":
            if not (WOLF_PASS and q.get("key", [""])[0] == WOLF_PASS):
                self._send(403, b'{"error":"forbidden"}'); return
            try:
                ln = int(self.headers.get("Content-Length", "0") or "0")
                if ln <= 0 or ln > 2_000_000:
                    raise ValueError("empty or oversized body")
                data = json.loads(self.rfile.read(ln).decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("proof payload must be a JSON object")
                data.setdefault("generated", time.strftime("%Y-%m-%dT%H:%M", time.gmtime()))
                proof_labels.label_demo(data)
                atomicio.write_json(os.path.join("data", "proof.json"), data)
                self._send(200, json.dumps({"ok": True}))
            except Exception as e:
                self._send(400, json.dumps({"error": str(e)}))
            return

        # Anonymous usage counter (app opens, tools, page views, Play taps).
        if path == "/hit":
            try:
                ln = int(self.headers.get("Content-Length", "0") or "0")
                if 0 < ln <= 2000:
                    app_stats.record(json.loads(self.rfile.read(ln).decode("utf-8", "replace")))
            except Exception:
                pass
            self._send(204, b"", "text/plain"); return

        # ---- STOREFRONT proxy (same-origin bridge to licensing) --------------
        # Guardian (app add-on): judge one trade before it's taken, from the
        # app (/appguard, JSON) or from the MT5 EA (/appguard/mt5, plain text)
        if path in ("/appguard", "/appguard/mt5", "/appguard/mt5/sync", "/appguard/settings", "/appguard/switch"):
            try:
                ln = int(self.headers.get("Content-Length", "0") or "0")
                if ln <= 0 or ln > 200_000:
                    raise ValueError("bad size")
                raw = self.rfile.read(ln).decode("utf-8", "replace").rstrip("\x00")
                body = guardian_live.parse(raw) if path.startswith("/appguard/mt5") else json.loads(raw)
                if not isinstance(body, dict):
                    raise ValueError("bad body")
            except Exception:
                self._send(400, json.dumps({"error": "bad request"})); return
            key = str(body.get("key") or "").strip()
            mt5 = path.startswith("/appguard/mt5")
            if not _app_license_ok(key, str(body.get("dev") or "app"), "GUARDIAN", bind=not mt5):
                self._send(403, b'{"error":"license"}'); return
            if mt5:                                 # one MT5 account per key
                acc0 = body.get("account") if isinstance(body.get("account"), dict) else {}
                login = body.get("login") or acc0.get("login")
                dev0 = str(body.get("dev") or "")
                if not login and dev0.startswith("mt5-"):   # EAs before 1.14 name the account in "dev"
                    login = dev0[4:]
                if not guardian_live.claim_account(key, login):
                    self._send(409, "ACCOUNT\nThis Guardian key is linked to another MT5 account. "
                                    "To use it here, open Guardian in the app and tap 'Use a different MT5 account'.",
                               "text/plain; charset=utf-8"); return
            if path == "/appguard/switch":          # the owner frees the key for another account
                err = guardian_live.release_account(key)
                self._send(200, json.dumps({"error": err} if err else {"ok": True})); return
            if path == "/appguard/mt5/sync":       # the EA's live account snapshot
                guardian_live.save(key, body)
                self._send(200, "OK", "text/plain; charset=utf-8"); return
            if path == "/appguard/settings":       # firm + challenge chosen in the app
                try:
                    guardian_live.set_challenge(key, body)
                except ValueError as e:
                    self._send(200, json.dumps({"error": str(e)})); return
                self._send(200, json.dumps({"ok": True, "settings": guardian_live.settings(key)})); return
            if mt5:
                acc = body.get("account") if isinstance(body.get("account"), dict) else {}
                ch, risk, _ = guardian_live.rules_for(key, equity=acc.get("equity"))
                if risk:                            # the app's choice wins over the EA's inputs
                    acc["risk_pct"] = risk
                if ch:
                    acc["challenge"] = ch
                body["account"] = acc
                self._send(200, guardian_mt5.answer(body, get_calendar(), _guardian_hours),
                           "text/plain; charset=utf-8"); return
            trade = body.get("trade") if isinstance(body.get("trade"), dict) else {}
            account = body.get("account") if isinstance(body.get("account"), dict) else {}
            if body.get("linked"):                  # size from the linked MT5 account
                snap = guardian_live.load(key)
                if not snap:
                    self._send(200, json.dumps({"error": "Your MT5 account isn't linked yet."})); return
                t = guardian_live.trade(snap, str(trade.get("sym") or ""), trade.get("lots"), trade.get("stop_price"))
                if not t:
                    self._send(200, json.dumps({"error": "That symbol isn't in your MT5 Market Watch."})); return
                trade, account = t, guardian_live.account(snap)
            self._send(200, json.dumps(guardian_rules.check(trade, account, events=get_calendar(),
                                                            hours=_guardian_hours(str(trade.get("sym") or ""))))); return

        if path in ("/app/trial", "/app/checkout", "/app/testers", "/app/delete"):
            try:
                ln = int(self.headers.get("Content-Length", "0") or "0")
                payload = json.loads(self.rfile.read(ln).decode("utf-8")) if ln > 0 else {}
                if not isinstance(payload, dict):
                    raise ValueError("bad body")
            except Exception:
                self._send(400, json.dumps({"error": "bad request"})); return
            if path == "/app/delete":
                res, err = _lic_post("/delete_request", {"key": payload.get("key", ""),
                                                         "contact": payload.get("contact", "")})
                for k in (res or {}).get("erased") or []:
                    guardian_live.purge(k)                     # the Guardian copy of their account
                if res is not None:
                    res = {"ok": bool(res.get("ok")), "error": res.get("error")}   # never echo keys
            elif path == "/app/testers":
                res, err = _lic_post("/testers/join", {"email": payload.get("email", ""),
                                                       "telegram": payload.get("telegram", "")})
            elif path == "/app/trial":
                res, err = _lic_post("/trial", {"contact": payload.get("contact", ""),
                                                "ref": payload.get("ref", "")})
            else:
                prod = (payload.get("product") or "APP").upper()
                if prod not in ("APP", "GUARDIAN", "HOURS", "TOOLKIT"):
                    prod = "APP"
                res, err = _lic_post("/checkout", {
                    "product": prod,
                    "method": (payload.get("method") or "crypto"),
                    "contact": payload.get("contact", ""),
                    "ref": payload.get("ref", ""),
                    "attach": payload.get("attach", ""),   # App key an add-on is bought onto
                })
            if res is None:
                self._send(502, json.dumps({"error": "licensing unavailable", "detail": err}))
            else:
                self._send(200, json.dumps(res))
            return

        self._send(404, b'{"error":"not found"}')

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path); path = u.path; q = parse_qs(u.query)
        cls = (q.get("class", ["commodities"])[0]).lower()
        if cls not in CLASSES: cls = "commodities"

        # ---- Search engines: one canonical host + robots.txt + sitemap.xml ----
        host = self.headers.get("Host", "").lower().split(":")[0]
        if host == "www.staalwag.com":
            # 301 www -> apex so Google sees one site, not two copies of it.
            self.send_response(301)
            self.send_header("Location", "https://staalwag.com" + self.path)
            self.end_headers(); return
        if path == "/robots.txt":
            self._send(200, robots_txt(host), "text/plain; charset=utf-8"); return
        if path == "/5148bb204632d02a0c848546be020c41.txt":   # IndexNow key (public by design)
            self._send(200, "5148bb204632d02a0c848546be020c41", "text/plain; charset=utf-8"); return
        if path == "/sitemap.xml":
            self._send(200, SITEMAP_XML, "application/xml; charset=utf-8"); return

        # Telegram login redirect target
        if path == "/auth":
            uid = verify_telegram_login(q)
            if not uid:
                self._send(403, "Login verification failed.", "text/html; charset=utf-8"); return
            if not is_vip_member(uid):
                self._send(200, DENIED, "text/html; charset=utf-8"); return
            cookie = ("wolf_session=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax"
                      % (make_session(uid), SESSION_TTL))
            self._redirect("/", cookie); return

        # Bot login: /go?t=<login token> -> swap for a session cookie, enter desk.
        if path == "/go":
            uid = verify_login_token(q.get("t", [""])[0])
            if not uid:
                self._send(200, "<body style='background:#0a0e15;color:#cdd6df;font-family:Arial;text-align:center;padding-top:60px'>Login link expired — tap the bot again to get a fresh one.</body>",
                           "text/html; charset=utf-8"); return
            cookie = ("wolf_session=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax"
                      % (make_session(uid), SESSION_TTL))
            self._redirect("/", cookie); return

        # Public FX tools (generic market data) — not gated, so they load even
        # inside Telegram's in-app browser where the session cookie may not ride
        # along on fetch. The VIP intel (/data, /news) stays gated below.
        if path == "/calendar":
            self._send(200, json.dumps({"events": get_calendar()})); return
        if path == "/rates":
            self._send(200, json.dumps({"rates": get_rates()})); return
        if path == "/fx":
            fr = q.get("from", [""])[0].upper(); to = q.get("to", [""])[0].upper()
            self._send(200, json.dumps({"rate": fx_rate(fr, to)})); return
        if path in ("/rss", "/feed", "/rss.xml"):
            self._send(200, build_rss(), "application/rss+xml; charset=utf-8"); return
        if path == "/wolf.png":
            self._send(200, _read("wolf.png", b""), "image/png"); return
        if path in ("/staalwag.png", "/logo.png"):
            self._send(200, _read("staalwag.png", b""), "image/png"); return
        # Link-preview card (1200x630). Ungated so chat apps can fetch it while
        # scraping the shared URL. Long cache: the image only changes on deploy.
        if path == "/og.png":
            self._send(200, _read("og.png", b""), "image/png"); return
        # STAALWAG favicon / home-screen icons + PWA manifest (all ungated so
        # browsers and phones can fetch them without a session).
        if path in ("/favicon-32.png", "/favicon.ico"):
            self._send(200, _read("favicon-32.png", b""), "image/png"); return
        if path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
            self._send(200, _read("apple-touch-icon.png", b""), "image/png"); return
        if path == "/icon-192.png":
            self._send(200, _read("icon-192.png", b""), "image/png"); return
        if path == "/icon-512.png":
            self._send(200, _read("icon-512.png", b""), "image/png"); return
        if path == "/sc-icon-192.png":   # STAALCALIBUR app icon (chrome chevron)
            self._send(200, _read("sc-icon-192.png", b""), "image/png"); return
        if path == "/sc-icon-512.png":
            self._send(200, _read("sc-icon-512.png", b""), "image/png"); return
        if path == "/manifest.json":
            self._send(200, _read("manifest.json", b"{}"),
                       "application/manifest+json"); return
        # Installable PWA companion (ungated shell; the page itself sends the
        # WOLF_PASS as ?key= on its own data calls, so no secret lives here).
        if path == "/app":
            self._send(200, _read(os.path.join("dashboard", "app.html")),
                       "text/html; charset=utf-8"); return
        if path == "/app.webmanifest":
            self._send(200, _read(os.path.join("dashboard", "app.webmanifest"), b"{}"),
                       "application/manifest+json"); return
        if path == "/sw.js":
            self._send(200, _read(os.path.join("dashboard", "sw.js"), b""),
                       "application/javascript; charset=utf-8"); return
        # Public brand landing page (ungated) — what STAALWAG is + Telegram CTAs.
        if path in ("/staalwag", "/about", "/home"):
            self._send(200, _read(os.path.join("dashboard", "landing.html")),
                       "text/html; charset=utf-8"); return

        # Public track-record / proof page (ungated) — the honest record wall.
        # Data (data/proof.json) is published by the PC HQ via POST /proof.
        if path in ("/proof", "/track", "/track-record"):
            self._send(200, proof_ssr.render_page(_read(os.path.join("dashboard", "proof.html")), os.path.join("data", "proof.json")),
                       "text/html; charset=utf-8"); return
        if path == "/proof.json":
            # Relabel on read too, so a record pushed before the demo labels
            # existed is still shown honestly.
            try:
                data = json.loads(_read(os.path.join("data", "proof.json"), b"{}") or b"{}")
                body = json.dumps(proof_labels.label_demo(data))
            except Exception:
                body = _read(os.path.join("data", "proof.json"), b"{}")
            self._send(200, body, "application/json"); return

        # Markov 18-pair bot's own record (every call + its result), proxied from
        # the bot on this server so HQ and /proof can read it over HTTPS.
        if path in ("/markov/signals.json", "/markov/scan.json", "/markov/health"):
            base = os.environ.get("MARKOV_URL", "http://127.0.0.1:8783")
            try:
                with urllib.request.urlopen(base + path[len("/markov"):], timeout=8) as r:
                    body = r.read()
                self._send(200, body, "application/json"); return
            except Exception as e:
                self._send(503, json.dumps({"ok": False, "error": "markov bot not reachable: %s" % e}),
                           "application/json"); return

        # Gold and VELDRIN desks' records (results only, never the live signal),
        # proxied from the desks on this server so HQ can read them over HTTPS.
        if path in DESK_TRACK:
            try:
                with urllib.request.urlopen(DESK_TRACK[path] + "/track_record.json", timeout=8) as r:
                    body = r.read()
                self._send(200, body, "application/json"); return
            except Exception as e:
                self._send(503, json.dumps({"ok": False, "error": "desk not reachable: %s" % e}),
                           "application/json"); return

        # Tracked link: count the click, then redirect to the real destination.
        if path == "/l":
            key = q.get("c", ["site"])[0]
            dest = LINK_DEST.get(key)
            if dest:
                try: track_click(key)
                except Exception: pass
                self._redirect(dest); return
            self._send(404, "unknown link", "text/plain"); return

        # Click totals (open -- marketing metric, not sensitive). Views are
        # Telegram-native (the eye count on each channel post).
        if path == "/clicks.json":
            stats = click_stats()
            total = sum(s["clicks"] for s in stats)
            self._send(200, json.dumps({"total_clicks": total, "by_channel": stats})); return
        # Anonymous app + site stats (no personal data; see app_stats.py).
        # /stats is Nic's dashboard (installable on the desktop as an app).
        if path == "/stats.json":
            try:
                app_stats.prune()
                body = app_stats.stats()
            except Exception as e:  # noqa: BLE001
                body = {"error": str(e)}
            body["play_clicks"] = click_stats()   # older all-time counter (/clicks.json)
            try:
                body["google_play"] = play_sync.load()   # official Play numbers (nightly sync)
                for c in ((body["google_play"].get("data") or {}).get("countries") or []):
                    c["country"] = app_stats.COUNTRY_NAMES.get(c["cc"], c["cc"])
            except Exception as e:  # noqa: BLE001
                body["google_play"] = {"data": None, "status": {"state": "error", "error": str(e)}}
            self._send(200, json.dumps(body)); return
        if path.rstrip("/.") == "/stats":
            self._send(200, _read(os.path.join("dashboard", "stats.html"), b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path == "/stats.webmanifest":
            self._send(200, _read(os.path.join("dashboard", "stats.webmanifest"), b"{}"),
                       "application/manifest+json"); return
        if path == "/hit.js":
            self._send(200, _read(os.path.join("dashboard", "hit.js"), b""),
                       "application/javascript; charset=utf-8"); return
        if path == "/health":
            # watchdog report — ungated so uptime pingers can watch the watcher.
            # 200 all green / 503 anything down (component names only, no intel).
            s = watchdog.status()
            self._send(200 if s["ok"] else 503, json.dumps(s)); return

        # ---- Public marketing site (staalwag.com apex + www) ----
        host = self.headers.get("Host", "").lower().split(":")[0]
        if host in ("staalwag.com", "www.staalwag.com") and path in ("/", "/index.html"):
            self._send(200, _read(os.path.join("dashboard", "site.html")),
                       "text/html; charset=utf-8"); return
        if path == "/site":   # reachable on any host for previewing the site
            self._send(200, _read(os.path.join("dashboard", "site.html")),
                       "text/html; charset=utf-8"); return
        if path == "/og-staalwag.png":
            self._send(200, _read(os.path.join("dashboard", "og-staalwag.png"), b""),
                       "image/png"); return

        # ---- STAALCALIBUR app (app.* subdomain, license-gated — not WOLF_PASS) ----
        host = self.headers.get("Host", "")
        if path == "/scapp.webmanifest":
            self._send(200, _read(os.path.join("dashboard", "scapp.webmanifest"), b"{}"),
                       "application/manifest+json"); return
        if path == "/scsw.js":
            self._send(200, _read(os.path.join("dashboard", "scsw.js"), b""),
                       "application/javascript"); return
        if path == "/appversion":
            # Ungated changelog/version manifest for the in-app update prompt.
            self._send(200, _read(os.path.join("dashboard", "appversion.json"),
                                  b'{"version":"1.0.0","notes":[]}'),
                       "application/json"); return
        if path == "/.well-known/assetlinks.json":
            # Digital Asset Links — lets the installed Android app (TWA) open the
            # app full-screen with no browser bar. Paste the APK's fingerprint
            # into dashboard/assetlinks.json (PWABuilder/Bubblewrap gives it).
            self._send(200, _read(os.path.join("dashboard", "assetlinks.json"), b"[]"),
                       "application/json"); return
        if path in ("/staalcalibur.apk", "/app.apk"):
            # The installable Android package. Drop the file at
            # dashboard/staalcalibur.apk (built once via PWABuilder/Bubblewrap).
            apk = _read(os.path.join("dashboard", "staalcalibur.apk"), b"")
            if not apk:
                self._send(404, "APK not published yet.", "text/plain"); return
            self._send(200, apk, "application/vnd.android.package-archive"); return
        if path == "/play":
            src, dest = play_link(q.get("s", ["direct"])[0])
            try: track_click("play-" + src)
            except Exception: pass
            self._redirect(dest); return
        if path.rstrip("/.") in ("/position-size-calculator", "/lot-size", "/risk-sizer"):
            self.send_response(301)
            self.send_header("Location", "/lot-size-calculator")
            self.end_headers(); return
        if path.rstrip("/.") in ("/prop-firm-drawdown-calculator", "/drawdown-calculator"):
            self._send(200, _read(os.path.join("dashboard", "prop-firm-drawdown-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/forex-market-hours", "/market-hours", "/forex-sessions"):
            self._send(200, _read(os.path.join("dashboard", "forex-market-hours.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/gold-trading-hours", "/gold-market-hours", "/gold-hours"):
            self._send(200, _read(os.path.join("dashboard", "gold-trading-hours.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/drawdown-recovery-calculator", "/recovery-calculator"):
            self._send(200, _read(os.path.join("dashboard", "drawdown-recovery-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/compound-growth-calculator", "/compounding-calculator"):
            self._send(200, _read(os.path.join("dashboard", "compound-growth-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/nas100-lot-size-calculator", "/us100-lot-size-calculator", "/nasdaq-lot-size-calculator"):
            self._send(200, _read(os.path.join("dashboard", "nas100-lot-size-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") == "/widget":
            self._send(200, _read(os.path.join("dashboard", "widget.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/embed-calculator", "/embed"):
            self._send(200, _read(os.path.join("dashboard", "embed-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/ger40-lot-size-calculator", "/dax-lot-size-calculator", "/de40-lot-size-calculator"):
            self._send(200, _read(os.path.join("dashboard", "ger40-lot-size-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/oil-lot-size-calculator", "/usoil-lot-size-calculator", "/wti-lot-size-calculator"):
            self._send(200, _read(os.path.join("dashboard", "oil-lot-size-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/ftmo-drawdown-calculator", "/ftmo-daily-loss-calculator"):
            self._send(200, _read(os.path.join("dashboard", "ftmo-drawdown-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/fundednext-drawdown-calculator", "/fundednext-daily-loss-calculator"):
            self._send(200, _read(os.path.join("dashboard", "fundednext-drawdown-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/how-much-is-0-01-lot-gold", "/0-01-lot-gold"):
            self._send(200, _read(os.path.join("dashboard", "how-much-is-0-01-lot-gold.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/us30-lot-size-calculator", "/dow-jones-lot-size-calculator", "/dj30-lot-size-calculator"):
            self._send(200, _read(os.path.join("dashboard", "us30-lot-size-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/silver-lot-size-calculator", "/xagusd-lot-size-calculator"):
            self._send(200, _read(os.path.join("dashboard", "silver-lot-size-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.").lower() in ("/staalcalibur", "/staalcalibur-app", "/staal-calibur"):
            self._send(200, _read(os.path.join("dashboard", "staalcalibur.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/what-is-a-lot-in-forex", "/forex-lot-size-explained", "/lots-explained"):
            self._send(200, _read(os.path.join("dashboard", "what-is-a-lot-in-forex.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/margin-calculator", "/forex-margin-calculator"):
            self._send(200, _read(os.path.join("dashboard", "margin-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/risk-reward-calculator", "/risk-reward"):
            self._send(200, _read(os.path.join("dashboard", "risk-reward-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/pip-value-calculator", "/pip-calculator"):
            self._send(200, _read(os.path.join("dashboard", "pip-value-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") == "/lot-size-calculator":
            self._send(200, _read(os.path.join("dashboard", "lot-size-calculator.html"),
                                  b"<h2>Coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path in ("/download", "/get"):
            self._send(200, _read(os.path.join("dashboard", "download.html"),
                                  b"<h2>Download coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path == "/appdata":
            key = q.get("key", [""])[0]; dev = q.get("dev", ["app"])[0]
            if not _app_license_ok(key, dev):
                self._send(403, b'{"error":"license"}'); return
            self._send(200, _read(os.path.join("data", "opportunities_%s.json" % cls))); return
        if path == "/appaccess":
            # which toolkit tiles this App key sees (app_tools.py: revealed over
            # the days after purchase; trials see none) and which it rents
            key = q.get("key", [""])[0]; dev = q.get("dev", ["app"])[0]
            hours, guard = _app_license_ok(key, dev, "HOURS"), _app_license_ok(key, dev, "GUARDIAN")
            info = _app_key_info(key, dev)
            self._send(200, json.dumps({"hours": hours, "guardian": guard, "tiles": app_tools.tiles(
                info.get("valid"), info.get("trial"), info.get("since"), hours, guard, time.time(),
                info.get("for_sale") or ()), "plan": app_plan(info)})); return
        if path == "/appguard/live":
            key = q.get("key", [""])[0].strip(); dev = q.get("dev", ["app"])[0]
            if not _app_license_ok(key, dev, "GUARDIAN"):
                self._send(403, b'{"error":"license"}'); return
            snap = guardian_live.load(key) or {"linked": False}
            snap["settings"] = guardian_live.settings(key)
            self._send(200, json.dumps(snap)); return
        if path == "/appguard/firms":
            self._send(200, json.dumps(guardian_propfirms.listing())); return
        if path == "/apphours":
            key = q.get("key", [""])[0]; dev = q.get("dev", ["app"])[0]
            if not _app_license_ok(key, dev, "HOURS"):
                self._send(403, b'{"error":"license"}'); return
            _hours_refresh()
            self._send(200, _read(_HOURS_FILE, b'{"symbols":{},"building":true}')); return
        if host.startswith("app.") and path in ("/", "/index.html"):
            self._send(200, _read(os.path.join("dashboard", "scapp.html")),
                       "text/html; charset=utf-8"); return

        # ---- STOREFRONT (isolated sales funnel; reachable on any host) --------
        # Public advertising page + paid/trial download gate. Self-contained in
        # the storefront/ folder; talks to the licensing service via the proxy
        # routes below. Nothing here changes the existing app/site/desk behaviour.
        if path.rstrip("/.") in ("/privacy", "/privacy-policy"):
            self._send(200, _read(os.path.join("dashboard", "privacy.html"),
                                  b"<h2>Privacy policy coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/terms", "/terms-of-service", "/tos"):
            self._send(200, _read(os.path.join("dashboard", "terms.html"),
                                  b"<h2>Terms coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/delete-account", "/delete-my-data", "/delete"):
            self._send(200, _read(os.path.join("dashboard", "delete.html"),
                                  b"<h2>Email staalwag@gmail.com to delete your data.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.rstrip("/.") in ("/store", "/get-app", "/getapp"):
            # tolerate trailing "/" or "." (browsers/autocomplete sometimes append one)
            self._send(200, _read(os.path.join("storefront", "index.html"),
                                  b"<h2>Storefront coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path.startswith("/store/"):
            # static assets that live beside the sales page (images, etc.)
            rel = path[len("/store/"):].split("?")[0].strip("/")
            if rel and ".." not in rel:
                fp = os.path.join("storefront", *rel.split("/"))
                if os.path.isfile(fp):
                    ext = os.path.splitext(rel)[1].lower()
                    if ext == ".mp4":
                        self._send_video(fp); return
                    ct = {".png":"image/png",".jpg":"image/jpeg",".jpeg":"image/jpeg",
                          ".webp":"image/webp",".svg":"image/svg+xml",".css":"text/css",
                          ".js":"application/javascript",".ico":"image/x-icon",
                          ".json":"application/json"}.get(ext, "application/octet-stream")
                    self._send(200, _read(fp, b""), ct); return
            self._send(404, b"not found", "text/plain"); return
        # Play closed-test tester sign-up (public): page + live 0/12 progress.
        if path.rstrip("/.") in ("/testers", "/tester", "/beta"):
            self._send(200, _read(os.path.join("storefront", "testers.html"),
                                  b"<h2>Tester sign-up coming soon.</h2>"),
                       "text/html; charset=utf-8"); return
        if path == "/app/testers":
            res, err = _lic_get("/testers")
            if res is None:
                self._send(502, json.dumps({"error": "licensing unavailable"})); return
            self._send(200, json.dumps(res)); return
        if path == "/app/pricing":
            # Price + trial length + which pay rails are live (single source of
            # truth: licensing/config.py). Falls back to sane defaults offline.
            data, _err = _lic_get("/pricing")
            if not data:
                data = {"price": 25, "trial_days": 7, "crypto": True, "card": False}
            self._send(200, json.dumps(data)); return
        if path == "/app/get":
            # Gated download: only a valid license (trial OR paid) gets the APK.
            key = q.get("key", [""])[0]; dev = q.get("dev", ["app"])[0]
            if not _app_license_ok(key, dev):
                self._send(403, b"Your key isn't active. Start a free trial or buy at /store", "text/plain"); return
            apk = _read(os.path.join("dashboard", "staalcalibur.apk"), b"")
            if not apk:
                self._send(404, "APK not published yet.", "text/plain"); return
            self._send(200, apk, "application/vnd.android.package-archive"); return

        # WOLF desk intel — free for all to view. VIP-only items are locked on the
        # page itself, not by gating these read endpoints.
        if path == "/data":
            self._send(200, _read(os.path.join("data", "opportunities_%s.json" % cls))); return
        if path == "/refresh":
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    run.main(only=cls)
                self._send(200, _read(os.path.join("data", "opportunities_%s.json" % cls)))
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}))
            return
        if path == "/news":
            try:
                news, tilt = headlines(q.get("name", [""])[0])
                self._send(200, json.dumps({"news": news, "tilt": tilt}))
            except Exception as e:
                self._send(200, json.dumps({"news": [], "tilt": "no news", "error": str(e)}))
            return

        ok = self._authed(q)

        # Explicit member login gate (landing "member" button points here).
        if path == "/login":
            host = self.headers.get("Host", "")
            scheme = "https"   # Railway terminates TLS
            auth_url = "%s://%s/auth" % (scheme, host) if host else "/auth"
            page = LOGIN.replace("__BOT__", BOT_USERNAME).replace("__AUTHURL__", auth_url)
            self._send(200, page, "text/html; charset=utf-8"); return

        # WOLF Intraday Intel Desk on its own subdomain: a free, public page for
        # everyone (VIP-only items are locked on the page itself).
        if self.headers.get("Host", "").lower().startswith("wolf.") and path in ("/", "/index.html"):
            cookie = None
            if WOLF_PASS and q.get("key", [""])[0] == WOLF_PASS:
                cookie = "wolf=%s; Path=/; Max-Age=2592000; HttpOnly" % WOLF_PASS
            self._send(200, _read(os.path.join("dashboard", "index.html")),
                       "text/html; charset=utf-8", cookie); return

        if path in ("/", "/index.html"):
            if not ok:
                # Public front door: the STAALWAG brand landing page (not the bare
                # login gate). Members reach the desk via the page's login button.
                self._send(200, _read(os.path.join("dashboard", "landing.html")),
                           "text/html; charset=utf-8")
            else:
                cookie = None
                if WOLF_PASS and q.get("key", [""])[0] == WOLF_PASS:
                    cookie = "wolf=%s; Path=/; Max-Age=2592000; HttpOnly" % WOLF_PASS
                self._send(200, _read(os.path.join("dashboard", "index.html")),
                           "text/html; charset=utf-8", cookie)
            return

        if not any(path == g or path.startswith(g + "/") for g in GATED_PATHS):
            self._send(404, NOT_FOUND_HTML, "text/html; charset=utf-8"); return
        if not ok:
            self._send(401, b'{"error":"auth required"}'); return

        if path == "/markov.json":
            # Latest Markov regime summary, for the PC-side MT5 bridge (pc_bridge.py).
            try:
                import markov_export
                mkpath = os.path.join(markov_export.out_dir(), "markov_regime.json")
                self._send(200, _read(mkpath, b'{"instruments":[]}'))
            except Exception as e:
                self._send(200, json.dumps({"instruments": [], "error": str(e)}))
        else:
            self._send(404, NOT_FOUND_HTML, "text/html; charset=utf-8")


if __name__ == "__main__":
    gate = "Telegram-VIP" if BOT_TOKEN else ("WOLF_PASS" if WOLF_PASS else "OPEN")
    print(f"WOLF dashboard -> {BIND_ADDR}:{PORT}  (gate: {gate}, auto-refresh: {REFRESH_MIN}m)")
    if REFRESH_MIN > 0:
        watchdog.register_thread("refresh", refresh_loop)
    # Run the VIP login bot in-process (no separate worker service needed).
    # Set RUN_BOT=0 to disable on any duplicate instance so only ONE polls.
    if BOT_TOKEN and os.environ.get("RUN_BOT", "1") != "0":
        try:
            import gate_bot
            watchdog.register_thread("gate_bot", gate_bot.main)
            print("WOLF: login bot started in-process")
        except Exception as e:
            print("WOLF: could not start login bot:", e)
    # Marketing bot: campaign CRM + weekly report + optional daily-post timer.
    try:
        import marketer
        watchdog.register_thread("marketer", marketer.main)
        print("WOLF: marketing bot started in-process")
    except Exception as e:
        print("WOLF: could not start marketing bot:", e)
    # Watchdog: restarts dead threads, alerts ADMIN_IDS, feeds /health.
    threading.Thread(target=watchdog.main, daemon=True).start()
    threading.Thread(target=play_sync.loop, daemon=True).start()   # Google Play stats, every 6h
    import indexnow   # tell Bing & co. about new pages, once per deploy
    threading.Thread(target=indexnow.run_once_later, args=(SITEMAP_PATHS,), daemon=True).start()
    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True
    with Server((BIND_ADDR, PORT), Handler) as httpd:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nWOLF: stopped")
