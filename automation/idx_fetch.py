"""IDX fetch helper: plain request first, then a browser TLS fingerprint ladder.

Cloudflare fingerprints the caller: plain urllib/requests gets a challenge page (HTML,
HTTP 403 or 200), and which browser fingerprint passes rotates every few days.
Verified 24 Nov 2026: firefox133 serves the JSON endpoints, the zip/xlsx/pdf downloads
and the HTML pages. `kind` picks the body check:
  json -> starts with "{"      zip -> starts with "PK"      raw -> just not a challenge page

One copy of this file per repo (they deploy independently). buyback_notify's copy has
diverged on purpose: it logs every attempt to stderr and ranks the fingerprint ladder by
measured latency, because the treasury crawl re-paid a 60s stall per request otherwise.

Set IDX_LOG=1 to always log; failures are logged regardless.
"""
import os
import sys
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

IDX_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/119.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": "https://www.idx.co.id/",
}
# Verified 20 Nov on 7 IDX endpoints + 8x soak: firefox133 and tor145 pass reliably;
# the 19 Nov winners (safari17_0, safari17_2_ios) are 403 today but kept at the bottom so a
# rotation back costs one extra try instead of a failed run.
IDX_FINGERPRINTS = ["firefox133", "tor145", "safari17_0", "safari17_2_ios"]
IDX_ROUNDS = 2
IDX_BACKOFF_SECONDS = 5
# The plain requests attempt is a cheap way to find out that Cloudflare wants a real TLS
# fingerprint. Retrying it costs a full read timeout per try, so JSON probes get one short
# try and are dropped for the rest of the process once they have failed a few times.
PLAIN_PROBE_READ = 20
PLAIN_GIVE_UP = 3
# Combos that have never been tried rank here, so each gets exactly one discovery turn ahead of a
# route that is known to work but slowly; after that an untried combo ranks last (see _rank).
SLOW_ROUTE_SECONDS = 5
# A route that answered at all has to outrank a combo that was never tried, so a successful
# download scores at best this much: payload size says nothing about route health.
GOOD_ENOUGH = SLOW_ROUTE_SECONDS - 0.5
# Cloudflare's interstitial, which arrives with either 403 or 200
_CHALLENGE_MARKERS = (
    b"Just a moment",
    b"cf-browser-verification",
    b"cf_chl_opt",
    b"Attention Required",
    b"Enable JavaScript and cookies to continue",
)

_LOUD = bool(os.getenv("IDX_LOG"))

# Seconds each (fingerprint, route-is-proxy) took when it last served a body. The ladder is
# ordered by this, so the crawl stops re-discovering its winner (and re-paying its stalls) for
# every company, and a route that works slowly loses to one that works fast. A failure drops the
# entry, so that combo ranks last until it answers again - a fingerprint rotation still gets through.
_latency: dict[tuple[str, bool], float] = {}
# Combos already attempted at least once, so each gets exactly one turn ahead of a route that is
# known to work but slowly (a big pdf). Without this a slow winner hands priority back to the
# same stalling combo on every single request.
_attempted: set[tuple[str, bool]] = set()
_plain_fails = 0

class IdxBlocked(RuntimeError):
    """Every route returned a challenge page or failed; nothing usable came back."""

def _label(url: str) -> str:
    return url.rsplit("/", 1)[-1][:48] or url[:48]

def _log(msg: str):
    print(f"  idx {msg}", file=sys.stderr, flush=True)

def _rank(key: tuple[str, bool]) -> float:
    """Ladder position: measured latency; one discovery turn for a combo never tried yet; last for
    a combo that was tried and has no measurement, i.e. it failed. Without the middle rule a slow
    but working route would never let a faster one be discovered; without the last rule it would
    hand priority back to a stalling combo on every request."""
    latency = _latency.get(key)
    if latency is not None:
        return latency
    return float("inf") if key in _attempted else SLOW_ROUTE_SECONDS


def _looks_right(response, kind: str) -> bool:
    """A blocked request comes back as a challenge page, so the body shape is the real status."""
    head = response.content[:4000]
    if any(marker in head for marker in _CHALLENGE_MARKERS):
        return False
    if kind == "zip":
        return response.content[:2] == b"PK"
    if kind == "json":
        return response.text.lstrip().startswith("{")
    return bool(response.content)   # "raw": html/xlsx/pdf - just not empty, not a challenge

def _plain(url: str, params, proxies, timeout, kind: str, retries: int = 2) -> bytes:
    session = requests.Session()
    try:
        session.mount("https://", HTTPAdapter(max_retries=Retry(
            total=retries, connect=retries, read=retries, backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504], allowed_methods=["GET"],
        )))
        response = session.get(url, params=params, headers=IDX_HEADERS, proxies=proxies,
                               verify=False, timeout=timeout)
        response.raise_for_status()
        if not _looks_right(response, kind):
            raise ValueError(f"non-{kind} body (HTTP {response.status_code}) - challenge page")
        return response.content
    finally:
        session.close()

def idx_get(url: str, kind: str = "json", proxies=None, params: dict | None = None,
            timeout=(10, 60), rounds: int = IDX_ROUNDS,
            backoff: int = IDX_BACKOFF_SECONDS) -> bytes:
    """GET an IDX url, plain requests first, then each browser TLS fingerprint.

    Proxy before direct, until a combo has actually answered: the proxy hides the runner IP
    but stalls often, so the ladder is ranked by each combo's measured latency once there is
    one. That does bias later traffic to whatever route is fastest, usually direct.
    `proxies` is whatever the caller already used (None = direct only). The ranking keys on
    proxy-vs-direct, not on the proxy URL, so it assumes one proxy per process.
    Raises IdxBlocked (a RuntimeError) listing what every attempt returned.
    Not thread-safe: the ladder ranking is module state shared by every call.
    """
    global _plain_fails
    if kind not in ("json", "zip", "raw"):
        raise ValueError(f"unknown kind {kind!r}, expected json|zip|raw")
    try:
        from curl_cffi import requests as cffi_requests
    except ImportError:
        cffi_requests = None

    tried = []
    plain_error = None
    # The probe only exists to prove plain requests get challenged; downloads keep their real
    # timeout because a big pdf/xlsx can legitimately be slow without being stalled.
    probe_timeout = (timeout[0], min(timeout[1], PLAIN_PROBE_READ)) if kind == "json" else timeout
    if kind == "json" and _plain_fails >= PLAIN_GIVE_UP:
        tried.append(f"plain: skipped after {_plain_fails} failures")
    else:
        started = time.monotonic()
        try:
            body = _plain(url, params, proxies, probe_timeout, kind,
                          retries=0 if kind == "json" else 2)
            if kind == "json":
                _plain_fails = 0  # the counter is about JSON probes; a download does not re-arm it
            if _LOUD:
                _log(f"plain ok {time.monotonic() - started:.1f}s {_label(url)}")
            return body
        except Exception as error:
            plain_error = error
            took = time.monotonic() - started
            if kind == "json":
                _plain_fails += 1
            tried.append(f"plain: {type(error).__name__}: {str(error)[:80]}")
            _log(f"plain {type(error).__name__} {took:.1f}s {_label(url)} {str(error)[:60]}")

    if cffi_requests is None:
        raise IdxBlocked(f"IDX fetch failed ({'; '.join(tried)})") from plain_error

    routes = [proxies, None] if proxies else [None]
    # The impersonated client sets its own User-Agent; keep our headers from overriding it
    fingerprint_headers = {k: v for k, v in IDX_HEADERS.items() if k.lower() != "user-agent"}
    combos = [(fingerprint, route) for fingerprint in IDX_FINGERPRINTS for route in routes]

    for round_no in range(1, rounds + 1):
        # Ranked by _rank: measured latency, then untried combos, then known failures. The sort is
        # stable, so equal ranks keep the original fingerprint-then-route order.
        order = sorted(combos, key=lambda c: _rank((c[0], c[1] is not None)))
        for fingerprint, route in order:
            key = (fingerprint, route is not None)
            where = "proxy" if route else "direct"
            started = time.monotonic()
            _attempted.add(key)
            session = cffi_requests.Session(impersonate=fingerprint, proxies=route, verify=False)
            try:
                response = session.get(url, params=params, headers=fingerprint_headers,
                                       timeout=timeout)
                response.raise_for_status()
                if not _looks_right(response, kind):
                    raise ValueError(f"non-{kind} body (HTTP {response.status_code})")
                took = time.monotonic() - started
                # JSON probes set the ranking. A download only proves the route works - a 15MB pdf
                # legitimately takes seconds - so it scores at best GOOD_ENOUGH and can never push
                # a route that answers JSON in 0.2s down the ladder.
                score = took if kind == "json" else min(took, GOOD_ENOUGH)
                _latency[key] = min(score, _latency.get(key, score))
                if _LOUD:
                    _log(f"{fingerprint}/{where} ok {took:.1f}s {_label(url)}")
                return response.content
            except Exception as error:
                _latency.pop(key, None)
                took = time.monotonic() - started
                if isinstance(error, ValueError):
                    tried.append(f"{fingerprint}/{where}: challenge")
                    _log(f"{fingerprint}/{where} challenge {took:.1f}s {_label(url)}")
                else:
                    tried.append(f"{fingerprint}/{where}: {type(error).__name__}")
                    _log(f"{fingerprint}/{where} {type(error).__name__} {took:.1f}s {_label(url)}")
            finally:
                session.close()
        if round_no < rounds:
            time.sleep(backoff * round_no)

    raise IdxBlocked(f"IDX blocked every route ({'; '.join(tried)})")
