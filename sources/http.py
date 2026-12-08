"""Polite HTTP client shared by the source adapters and the board verifier.

Good-citizen rules from CLAUDE.md live here so no adapter can skip them:
identify the bot, space out requests per host, back off when told to, and
send ETag / If-Modified-Since so unchanged boards cost the host almost nothing.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlparse, urlsplit, urlunsplit

USER_AGENT = "aventra-jobboard/0.1 (Aventra job board; +https://github.com/ShreySharma07/frshmen)"
MIN_SECONDS_PER_HOST = 2.0
# Workable throttles far harder than the others (429 with Retry-After: 0).
HOST_INTERVAL = {"apply.workable.com": 5.0, "jobs.zs.com": 5.0}  # ZS: robots.txt crawl-delay 5
# Workday throttles per cluster (wd1, wd5, ...), not per company: paced per company, its ~55 boards
# drew ~290 slow-down replies a run and 47 of 55 failed with HTTP 429 (2026-12-08). So every
# company on a cluster shares one pace, a little slower than the default.
WORKDAY_SECONDS = 3.0
_WORKDAY = re.compile(r"^[^.]+\.(wd\d+\.myworkdayjobs\.com)$")


def pace_key(host: str) -> str:
    """What a host is paced and backed off as: itself, or its Workday cluster."""
    m = _WORKDAY.match(host)
    return m.group(1) if m else host
MAX_RETRIES = 4
RETRY_STATUSES = (429, 500, 502, 503, 504)
NOT_FOUND_STATUSES = (400, 404, 410)
# Characters left as they are when percent-encoding a URL: RFC 3986 reserved and unreserved ones,
# plus "%" so an address that is already encoded isn't encoded twice.
_PATH_SAFE = "/%:@!$&'()*+,;=-._~"
_QUERY_SAFE = _PATH_SAFE + "?"


class FetchError(RuntimeError):
    """A host never gave a usable answer after retries."""


def ascii_url(url: str) -> str:
    """The URL as http.client can send it: non-ASCII path/query percent-encoded, host IDNA-encoded.

    Sitemaps list job pages under their raw titles (Chinese text, a stray zero-width space), and
    http.client only sends ASCII. Characters are encoded as UTF-8 rather than dropped: the sites
    serve the page at the encoded form (BCG's own og:url keeps the zero-width space), so stripping
    would point at a different address. ASCII URLs come back unchanged, so their cache keys stay put.
    """
    if url.isascii():
        return url
    parts = urlsplit(url)
    netloc = parts.netloc
    if not netloc.isascii():
        userinfo, at, hostport = netloc.rpartition("@")
        host, colon, port = hostport.partition(":") if not hostport.startswith("[") else (hostport, "", "")
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as e:
            raise FetchError(f"{netloc}: host name can't be encoded ({e})") from e
        netloc = f"{quote(userinfo, safe=_PATH_SAFE)}{at}{host}{colon}{port}"
    return urlunsplit((parts.scheme, netloc, quote(parts.path, safe=_PATH_SAFE),
                       quote(parts.query, safe=_QUERY_SAFE), quote(parts.fragment, safe=_QUERY_SAFE)))


def _interval(key: str) -> float:
    if key in HOST_INTERVAL:
        return HOST_INTERVAL[key]
    return WORKDAY_SECONDS if key.endswith(".myworkdayjobs.com") else MIN_SECONDS_PER_HOST


@dataclass
class HttpClient:
    """GET JSON politely. `cache_dir` enables conditional requests across runs."""

    cache_dir: Path | None = None
    # Discovery (scripts/detect_careers.py) visits many unknown sites; dead ones must fail fast.
    retries: int = MAX_RETRIES
    timeout: float = 30.0
    last_hit: dict[str, float] = field(default_factory=dict)
    # Boards are fetched from several threads; pacing must still hold per host across all of them.
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def get_json(self, url: str, fresh_days: float | None = None,
                 headers: dict[str, str] | None = None) -> Any | None:
        """Parsed JSON, or None if the resource doesn't exist. Raises FetchError otherwise.

        `fresh_days`: reuse a stored copy younger than this without asking the host at all.
        For per-job detail calls, whose text rarely changes, so only new jobs cost a request.
        `headers`: extra request headers, e.g. a free API key some boards give higher limits for.
        """
        return self._get(url, "application/json", json.loads, fresh_days, extra_headers=headers)

    def get_text(self, url: str, accept: str = "text/html,application/xml;q=0.9,*/*;q=0.8",
                 fresh_days: float | None = None) -> str | None:
        """Body as text (careers pages, sitemaps), or None if it doesn't exist."""
        return self._get(url, accept, lambda raw: raw, fresh_days)

    def get_page(self, url: str) -> tuple[str, str] | None:
        """(final URL after redirects, HTML) for a web page, or None if it doesn't exist.

        For finding where a company's careers page really lives: "/careers" often redirects to
        the hiring system (e.g. acme.wd3.myworkdayjobs.com). Never cached.
        """
        return self._get(url, "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8", lambda raw: raw, with_url=True)

    def post_json(self, url: str, body: Any) -> Any | None:
        """POST a JSON body and parse the JSON answer (search endpoints careers sites call themselves).

        Same pacing, backoff and User-Agent as GET; never cached, since the answer depends on the body.
        """
        return self._get(url, "application/json", json.loads, data=json.dumps(body).encode())

    def _get(self, url: str, accept: str, decode: Callable[[str], Any], fresh_days: float | None = None,
             data: bytes | None = None, with_url: bool = False,
             extra_headers: dict[str, str] | None = None) -> Any | None:
        # Encode once here so no adapter has to remember; the cache, pacing and request all use it.
        url = ascii_url(url)
        # Sitemaps and job feeds are third-party text: a "file://" or "ftp://" link in one must not
        # make the pipeline read local files or other protocols (security review L7). Treated
        # like a missing page, so one bad link doesn't fail its whole board.
        if urlparse(url).scheme not in ("http", "https"):
            return None
        host = urlparse(url).netloc
        cached = self._cache_read(url) if data is None and not with_url else None
        if fresh_days and cached and time.time() - cached.get("stored_at", 0) < fresh_days * 86400:
            return cached["body"]
        headers = {"User-Agent": USER_AGENT, "Accept": accept, "Accept-Language": "en-US,en;q=0.8",
                   **(extra_headers or {})}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if cached:
            if cached.get("etag"):
                headers["If-None-Match"] = cached["etag"]
            if cached.get("last_modified"):
                headers["If-Modified-Since"] = cached["last_modified"]
        req = urllib.request.Request(url, headers=headers, data=data, method="POST" if data is not None else "GET")

        for attempt in range(self.retries + 1):
            self._pace(host)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    body = decode(raw)
                    if with_url:
                        return resp.geturl(), body
                    if data is None:
                        self._cache_write(url, resp.headers.get("ETag"), resp.headers.get("Last-Modified"), body,
                                          keep=bool(fresh_days))
                    return body
            except urllib.error.HTTPError as e:
                if e.code == 304 and cached:
                    return cached["body"]
                if e.code in NOT_FOUND_STATUSES:
                    return None
                if e.code not in RETRY_STATUSES or attempt == self.retries:
                    raise FetchError(f"{host}: HTTP {e.code}") from e
                self._back_off(host, attempt, e.headers.get("Retry-After"))
            except http.client.InvalidURL as e:
                # A malformed address on file (e.g. two websites in one field): no retry can fix it.
                raise FetchError(f"{host}: {e}") from e
            # A server that drops the connection raises http.client/OS errors, not URLError
            # (RemoteDisconnected, ConnectionResetError): the same kind of failure, retried the same.
            except (urllib.error.URLError, TimeoutError, http.client.HTTPException, ConnectionError) as e:
                if attempt == self.retries:
                    raise FetchError(f"{host}: {e}") from e
                self._back_off(host, attempt, None)
            except json.JSONDecodeError:
                return None
        return None

    def _pace(self, host: str) -> None:
        host = pace_key(host)
        interval = _interval(host)
        # Reserve the next slot for this host under the lock, then sleep outside it.
        with self._lock:
            now = time.monotonic()
            slot = max(now, self.last_hit.get(host, 0.0) + interval) if host in self.last_hit else now
            self.last_hit[host] = slot
        if slot > now:
            time.sleep(slot - now)

    def _back_off(self, host: str, attempt: int, retry_after: str | None) -> None:
        # Exponential 5s, 10s, 20s, 40s, raised to the server's Retry-After when larger
        # (some hosts send Retry-After: 0, which would mean hammering them).
        delay = 5.0 * 2**attempt
        if retry_after and retry_after.isdigit():
            delay = max(delay, float(retry_after))
        delay = min(delay, 60.0)
        print(f"  {host} asked us to slow down; waiting {delay:.0f}s", file=sys.stderr, flush=True)
        # Hold every thread on this host (or Workday cluster), not just this one: the others asking
        # on through the wait is what kept the cluster answering 429.
        key = pace_key(host)
        with self._lock:
            self.last_hit[key] = max(self.last_hit.get(key, 0.0), time.monotonic() + delay)
        time.sleep(delay)

    # --- conditional-request cache -------------------------------------------------

    def _cache_path(self, url: str) -> Path | None:
        if self.cache_dir is None:
            return None
        return self.cache_dir / f"{hashlib.sha256(url.encode()).hexdigest()}.json"

    def _cache_read(self, url: str) -> dict[str, Any] | None:
        path = self._cache_path(url)
        if path is None or not path.exists():
            return None
        try:
            return json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return None

    def _cache_write(self, url: str, etag: str | None, last_modified: str | None, body: Any,
                     keep: bool = False) -> None:
        path = self._cache_path(url)
        # Worth storing when the host gave us something to revalidate with, or the caller reuses it by age.
        if path is None or not (etag or last_modified or keep):
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"url": url, "etag": etag, "last_modified": last_modified, "body": body,
                                    "stored_at": time.time()}))
