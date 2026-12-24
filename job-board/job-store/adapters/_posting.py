"""Shared pieces for fetching one posting by its URL (`fetch_posting`).

The job-store uses these for strict submissions (the MCP server sends only a
URL): it reads the listing from the ATS itself instead of trusting text the
submitter supplied, so the score is the board's own opinion of the real
posting. Pure fetch helpers, like the rest of the adapters: no DB access.
"""

from __future__ import annotations

import email.utils
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse

# Minimum gap between two strict fetches to the same request host (the API
# host actually called, e.g. boards-api.greenhouse.io). The job-store also runs
# one fetch at a time, so this only spaces back-to-back submissions.
MIN_INTERVAL_SEC = 1.0
_last_request: dict[str, float] = {}
_pace_lock = threading.Lock()

# After a host rate-limits (429) or refuses (403) a fetch, the job-store asks it
# nothing more for a while: Retry-After when the host sends one (within
# bounds), else REFUSAL_COOLDOWN_SEC. Workday's Cloudflare limits have lasted
# hours and send no Retry-After; retrying sooner only feeds the counter.
REFUSAL_COOLDOWN_SEC = 3600
_RETRY_AFTER_BOUNDS = (60, 24 * 3600)
_cooldown_until: dict[str, float] = {}


class CoolingDown(Exception):
    """A fetch refused without a request: this host rate-limited or refused an
    earlier one and its cooldown hasn't ended."""

    def __init__(self, host: str, retry_after: int):
        super().__init__(f"{host} rate-limited or refused an earlier request")
        self.host = host
        self.retry_after = retry_after


def _host(url: str) -> str:
    return (urllib.parse.urlsplit(url or "").hostname or "").lower()


def pace(request_url: str, *, _sleep=time.sleep, _now=time.monotonic) -> None:
    """Wait until MIN_INTERVAL_SEC has passed since the last fetch to this
    URL's host, then record this one. Call right before the request. Raises
    CoolingDown, without waiting, while the host is in a refusal cooldown."""
    host = _host(request_url)
    with _pace_lock:
        left = _cooldown_until.get(host, float("-inf")) - _now()
        if left > 0:
            raise CoolingDown(host, math.ceil(left))
        _cooldown_until.pop(host, None)
        wait = _last_request.get(host, float("-inf")) + MIN_INTERVAL_SEC - _now()
        if wait > 0:
            _sleep(wait)
        _last_request[host] = _now()


def cooling_down(url: str, *, _now=time.monotonic) -> bool:
    """Whether this URL's host is in a refusal cooldown. For callers that
    must not contact it but have no use for pace()'s spacing (liveness
    checks treat an unasked posting as alive)."""
    with _pace_lock:
        return _cooldown_until.get(_host(url), float("-inf")) > _now()


def _retry_after(err: urllib.error.HTTPError) -> int | None:
    """Seconds from a Retry-After header (delta or HTTP date), bounded, or None."""
    raw = (err.headers.get("Retry-After") if err.headers else None) or ""
    raw = raw.strip()
    if not raw:
        return None
    if raw.isascii() and raw.isdigit():
        try:
            secs = int(raw)
        except ValueError:   # past the int-string length limit
            return None
    else:
        try:
            when = email.utils.parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        if when is None or when.tzinfo is None:
            return None
        secs = math.ceil(when.timestamp() - time.time())
    low, high = _RETRY_AFTER_BOUNDS
    return min(max(secs, low), high)


def note_refusal(err: BaseException, fallback_url: str = "", *,
                 _now=time.monotonic) -> tuple[str, int] | None:
    """If `err` is a 429, or a 403 (adapters have already turned an ATS's own
    'removed' 403 into PostingGone), start a cooldown for the host that
    answered and return (host, seconds). None for any other error."""
    if not isinstance(err, urllib.error.HTTPError) or err.code not in (403, 429):
        return None
    host = _host(err.geturl() or "") or _host(fallback_url)
    secs = _retry_after(err) or REFUSAL_COOLDOWN_SEC
    # The requested host too: after a redirect the answer came from another
    # host, and a cooldown only there would let the next request go out.
    hosts = {host, _host(fallback_url)} - {""}
    with _pace_lock:
        for h in hosts:
            _cooldown_until[h] = max(_cooldown_until.get(h, float("-inf")), _now() + secs)
    return host, secs


class PostingGone(Exception):
    """The ATS says this posting doesn't exist (404/410, or the ATS's own
    'removed' signal). Only an explicit answer counts: a refusal, rate limit,
    timeout or a page without posting data is not proof the posting is gone,
    and is raised as an ordinary error instead."""


class NotAPostingURL(ValueError):
    """The URL doesn't name one posting in a form this adapter can read
    (a board page, an embed wrapper without the board). Resubmitting the same
    URL won't help; the posting's own page URL will."""


def gone_status(err: BaseException) -> bool:
    """True for a 404/410. Closes an HTTP error either way: it holds the
    response's socket, and the job-store is a long-lived process."""
    if isinstance(err, urllib.error.HTTPError):
        err.close()
        return err.code in (404, 410)
    return False


def posting(*, url, title, description, company=None, posted_at=None,
            location=None, identity=None) -> dict:
    """The one shape every adapter's fetch_posting returns. `identity` is the
    id the adapter actually fetched, when the URL could carry another one
    elsewhere: 'gh:<id>' for Greenhouse, the full posting UUID for Ashby and
    Lever. The job-store checks it against the URL's dedupe key."""
    return {
        "identity": identity,
        "url": url,
        "title": (title or "").strip() or None,
        "description": (description or "").strip(),
        "company": (company or "").strip() or None,
        "posted_at": posted_at or None,
        "location": (location or "").strip() or None,
    }


_LD_JSON = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S | re.I)


def job_posting_ld(page_html: str) -> dict:
    """The schema.org JobPosting object from a page's ld+json blocks, or {}.
    The block job search engines read; iCIMS and Workday both embed one."""
    for block in _LD_JSON.findall(page_html or ""):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        items = data if isinstance(data, list) else [data]
        if isinstance(data, dict) and isinstance(data.get("@graph"), list):
            items = items + data["@graph"]
        for item in items:
            if not isinstance(item, dict):
                continue
            t = item.get("@type")
            if (isinstance(t, list) and "JobPosting" in t) or t == "JobPosting":
                return item
    return {}
