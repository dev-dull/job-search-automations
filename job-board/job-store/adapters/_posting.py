"""Shared pieces for fetching one posting by its URL (`fetch_posting`).

The job-store uses these for strict submissions (the MCP server sends only a
URL): it reads the listing from the ATS itself instead of trusting text the
submitter supplied, so the score is the board's own opinion of the real
posting. Pure fetch helpers, like the rest of the adapters: no DB access.
"""

from __future__ import annotations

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


def pace(request_url: str, *, _sleep=time.sleep, _now=time.monotonic) -> None:
    """Wait until MIN_INTERVAL_SEC has passed since the last fetch to this
    URL's host, then record this one. Call right before the request."""
    host = (urllib.parse.urlsplit(request_url).hostname or "").lower()
    with _pace_lock:
        wait = _last_request.get(host, float("-inf")) + MIN_INTERVAL_SEC - _now()
        if wait > 0:
            _sleep(wait)
        _last_request[host] = _now()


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
