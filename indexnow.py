"""IndexNow: tell Bing, Yandex, Seznam, Naver and others about staalwag.com pages
in one ping, instead of waiting for them to crawl.

    python3 indexnow.py                 # submit every page in serve.py's SITEMAP_PATHS
    python3 indexnow.py /us30-lot-size-calculator /proof   # submit just these

The key below is public by design: search engines check it by fetching
https://staalwag.com/<KEY>.txt, which serve.py answers with the key.
"""
import json, os, re, sys, urllib.request, urllib.error

KEY = "5148bb204632d02a0c848546be020c41"
HOST = "staalwag.com"
SITE = "https://" + HOST


def sitemap_paths():
    here = os.path.dirname(os.path.abspath(__file__))
    src = open(os.path.join(here, "serve.py"), encoding="utf-8").read()
    m = re.search(r"SITEMAP_PATHS\s*=\s*\[([^\]]*)\]", src)
    return re.findall(r'"(/[^"]*)"', m.group(1)) if m else ["/"]


def submit(paths):
    body = json.dumps({"host": HOST, "key": KEY, "keyLocation": "%s/%s.txt" % (SITE, KEY),
                       "urlList": [SITE + p for p in paths]}).encode()
    req = urllib.request.Request("https://api.indexnow.org/indexnow", data=body, method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        print("IndexNow error:", e); return 0


if __name__ == "__main__":
    paths = sys.argv[1:] or sitemap_paths()
    code = submit(paths)
    meaning = {200: "accepted", 202: "accepted (key being checked)", 400: "bad request",
               403: "key not valid (is /%s.txt served?)" % KEY, 422: "URLs don't match the host", 429: "too many requests"}
    print("IndexNow: %d URLs -> HTTP %s %s" % (len(paths), code, meaning.get(code, "")))
    sys.exit(0 if code in (200, 202) else 1)
