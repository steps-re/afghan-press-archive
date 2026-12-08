"""Page scans, served from this site instead of a public bucket, with bot protection.

Until 2026-12 every scan was a public GCS URL, so anything could pull all 69,696 images (60 GB) as fast as it
liked without touching this app: one unknown reader took 12,000 in a day. Now the bucket is private, the app
reads it with its own service account, and three rules apply before a byte leaves:

  1. Bulk training crawlers (TRAIN_BOTS, the same list robots.txt already asks to stay away) get 403.
     robots.txt was a stated preference; this makes it a control for the images, the expensive part.
  2. Every client IP gets a token bucket: READER_BURST images at once, refilling at READER_RATE per second.
     A person turning pages never meets it. Search engines (the sitemap asks them to crawl) get SEARCH_*.
  3. Clients with no User-Agent or an obvious scraping library get the reader limit divided by 10.

The limits are per Cloud Run instance (max 4), so the effective ceiling is up to 4x; good enough to turn a
12,000-image burst into a slow trickle, without a load balancer. Responses are immutable for a year, so
browsers and any CDN in front cache them.
"""
import concurrent.futures
import json
import os
import re
import socket
import threading
import time

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse

BUCKET = os.environ.get("ADL_IMG_BUCKET", "fsv-adl-page-images")
READER_BURST, READER_RATE = 120, 0.5          # 120 at once, then one every 2 s (1,800/hour)
SEARCH_BURST, SEARCH_RATE = 300, 2.0          # verified-by-name search crawlers: 7,200/hour per IP
SEARCH_BOTS = re.compile(r"googlebot|bingbot|applebot|yandexbot|baiduspider", re.I)
# A User-Agent is free to fake, so the higher limit needs the crawler's own DNS: reverse lookup of the IP must
# land in the operator's domain AND the forward lookup of that name must return the same IP (Google's and
# Bing's documented check). Anyone failing it is treated as a reader.
CRAWLER_DOMAINS = (".googlebot.com", ".search.msn.com", ".applebot.apple.com",
                   ".yandex.ru", ".yandex.net", ".yandex.com", ".crawl.baidu.com", ".crawl.baidu.jp")
_dns_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
_verified = {}                                # ip -> (bool, checked_at); positives kept 24 h, negatives 1 h
_pending = set()
MAX_PENDING = 16
SCRIPT_UA = re.compile(r"^$|python-requests|python-urllib|aiohttp|httpx|scrapy|wget|curl|go-http-client|"
                       r"java/|libwww|okhttp|node-fetch|axios", re.I)
BOOK = re.compile(r"^[A-Za-z0-9_-]{1,40}$")

_lock = threading.Lock()
_buckets = {}                                 # ip -> [tokens, last_ts]
_logged = {}


def _dns_check(ip):
    host = socket.gethostbyaddr(ip)[0].lower()
    if not host.endswith(CRAWLER_DOMAINS):
        return False
    return ip in socket.gethostbyname_ex(host)[2]


def _verify_bg(ip):
    try:
        ok = _dns_check(ip)
        _verified[ip] = (ok, time.time())          # a clean answer, yes or no, is cached
    except Exception:
        pass                                      # lookup failed: cache nothing, a later request retries
    finally:
        with _lock:
            _pending.discard(ip)


def _verified_crawler(ip):
    """Never blocks the request. A crawler gets the higher limit only once a DNS check has already
    succeeded; until then (and on any failure) it is treated as a reader. Checks run in a small pool,
    at most MAX_PENDING at a time, so a flood of fake crawler UAs cannot queue unbounded DNS work."""
    hit = _verified.get(ip)
    now = time.time()
    if hit and now - hit[1] < (86400 if hit[0] else 3600):
        return hit[0]
    with _lock:
        if ip in _pending or len(_pending) >= MAX_PENDING:
            return False
        _pending.add(ip)
        if len(_verified) > 20_000:
            _verified.clear()
    _dns_pool.submit(_verify_bg, ip)
    return False


def _client_ip(request: Request):
    # Cloud Run's front end appends the address it saw; anything earlier in the header came from the client.
    xff = request.headers.get("x-forwarded-for", "")
    return xff.split(",")[-1].strip() or (request.client.host if request.client else "?")


def _allow(ip, burst, rate):
    now = time.time()
    with _lock:
        if len(_buckets) > 50_000:            # bound memory: drop clients idle for 10+ minutes
            for k in [k for k, v in _buckets.items() if now - v[1] > 600]:
                del _buckets[k]
                _logged.pop(k, None)
        tokens, last = _buckets.get(ip, (burst, now))
        tokens = min(burst, tokens + (now - last) * rate)
        if tokens < 1:
            _buckets[ip] = [tokens, now]
            return False
        _buckets[ip] = [tokens - 1, now]
        return True


_local = threading.local()                    # one HTTP session per worker thread: a shared requests.Session
                                              # broke TLS under concurrent streaming (SSLEOFError, 2026-12-08)


def _gcs():
    if getattr(_local, "session", None) is None:
        import google.auth
        from google.auth.transport.requests import AuthorizedSession
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_only"])
        _local.session = AuthorizedSession(creds)
    return _local.session


def _fetch(url):
    import requests
    for attempt in (1, 2):
        try:
            return _gcs().get(url, stream=True, timeout=30)
        except requests.exceptions.RequestException:
            _local.session = None                 # drop the broken connection pool and retry once
            if attempt == 2:
                return None


def serve(request: Request, book: str, page: int, train_bots):
    if not BOOK.match(book) or not 0 < page < 100_000:
        raise HTTPException(404, "page not found")
    ua = request.headers.get("user-agent", "")
    if any(b.lower() in ua.lower() for b in train_bots):
        return Response("Bulk training crawlers: the corpus is CC0, take it from the deposit instead.\n",
                        status_code=403, media_type="text/plain", headers={"Cache-Control": "no-store"})
    ip = _client_ip(request)
    if SEARCH_BOTS.search(ua) and _verified_crawler(ip):
        burst, rate = SEARCH_BURST, SEARCH_RATE
    elif SCRIPT_UA.search(ua):
        burst, rate = READER_BURST // 10, READER_RATE / 10
    else:
        burst, rate = READER_BURST, READER_RATE
    if not _allow(ip, burst, rate):
        if time.time() - _logged.get(ip, 0) > 60:      # one log line per throttled client per minute
            _logged[ip] = time.time()
            print(json.dumps({"severity": "WARNING", "img_throttled": ip, "ua": ua[:80]}), flush=True)
        return Response("Too many page images too quickly. Please slow down.\n", status_code=429,
                        headers={"Retry-After": "60", "Cache-Control": "no-store"}, media_type="text/plain")
    url = (f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/"
           f"{book}%2F{page:05d}.jpg?alt=media")
    r = _fetch(url)
    if r is None:
        raise HTTPException(502, "image store unavailable")
    if r.status_code == 404:
        r.close()
        raise HTTPException(404, "page not found")
    if r.status_code != 200:
        r.close()
        raise HTTPException(502, "image store unavailable")
    headers = {"Cache-Control": "public, max-age=31536000, immutable"}
    if r.headers.get("Content-Length"):
        headers["Content-Length"] = r.headers["Content-Length"]
    if request.method == "HEAD":
        r.close()
        return Response(status_code=200, headers=headers, media_type="image/jpeg")
    return StreamingResponse(r.iter_content(256 * 1024), media_type="image/jpeg", headers=headers,
                             background=None)
