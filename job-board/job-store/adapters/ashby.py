"""Ashby list-jobs adapter.

Calls `api.ashbyhq.com/posting-api/job-board/{org}`. The response contains
plain-text descriptions inline (`descriptionPlain`) so no HTML stripping is
needed. Per-posting URL is in `jobUrl`.

`identifier` shape: `{"org": "<org-slug>"}`.
The org slug is the path segment in `jobs.ashbyhq.com/<slug>` URLs.
"""

from __future__ import annotations

import html
import json
import re
import urllib.parse
import urllib.request
from typing import Any


API_URL = "https://api.ashbyhq.com/posting-api/job-board/{org}"
TIMEOUT_SEC = 20

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def _strip_html(s: str) -> str:
    if not s:
        return ""
    no_tags = _TAG.sub(" ", s)
    decoded = html.unescape(no_tags)
    return _WS.sub(" ", decoded).strip()


_POSTING_URL = re.compile(
    r"jobs\.ashbyhq\.com/([^/?#]+)/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})",
    re.IGNORECASE,
)


def posting_dead(public_url: str) -> bool | None:
    """Liveness of a single posting via the org's board API.

    Like Workday, `jobs.ashbyhq.com` serves an SPA shell with HTTP 200 for
    every URL — removed and even nonexistent postings included (issue #65) —
    so dead-link checks must consult the posting API: the posting is alive iff
    its uuid appears in the org's current board. Returns None when
    undeterminable (unparseable URL, board fetch failure); callers treat None
    as alive."""
    m = _POSTING_URL.search(public_url or "")
    if not m:
        return None
    org, uuid = m.group(1), m.group(2).lower()
    url = API_URL.format(org=urllib.parse.quote(org, safe=""))
    from ._posting import cooling_down
    if cooling_down(url):
        return None   # held off after a refusal: don't ask, count as alive
    req = urllib.request.Request(url, headers={"User-Agent": "job-store-poller/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
            data = json.load(resp)
    except Exception:
        return None
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        return None
    listed = {str(j.get("id", "")).lower() for j in jobs}
    listed |= {(j.get("jobUrl") or "").lower().rstrip("/").rsplit("/", 1)[-1]
               for j in jobs}
    return uuid not in listed


def _location_text(job: dict[str, Any]) -> str:
    """The primary location plus `secondaryLocations`, comma-joined, so a
    multi-location posting like "US-Remote, Dublin, Bengaluru" matches a
    US-only allowlist. Secondary locations come as plain strings on some
    boards and as {"location": ..., "address": {...}} objects on others;
    take the name from either rather than stringifying the object."""
    parts = [job.get("location")]
    for loc in job.get("secondaryLocations") or []:
        parts.append(loc.get("location") if isinstance(loc, dict) else loc)
    return ", ".join(str(p) for p in parts if p)


def list_jobs(identifier: dict[str, Any]) -> list[dict[str, Any]]:
    """Return listed postings, newest-first by `publishedAt`."""
    org = (identifier or {}).get("org")
    if not org:
        raise ValueError("ashby identifier missing required 'org' key")

    url = API_URL.format(org=urllib.parse.quote(org, safe=""))
    req = urllib.request.Request(url, headers={"User-Agent": "job-store-poller/0.1"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        data = json.load(resp)

    raw = [j for j in (data.get("jobs") or []) if j.get("isListed") is not False]
    raw.sort(key=lambda j: j.get("publishedAt") or "", reverse=True)

    out: list[dict[str, Any]] = []
    for job in raw:
        description = job.get("descriptionPlain") or _strip_html(job.get("descriptionHtml", ""))
        location = _location_text(job)
        out.append({
            "url": job.get("jobUrl"),
            "title": job.get("title"),
            "description": description,
            "posted_at": (job.get("publishedAt") or "")[:10] or None,
            "location": location,
        })
    return out


def fetch_description(job: dict[str, Any]) -> str:
    """Ashby returns descriptions inline; no extra fetch needed."""
    return job.get("description") or ""


# ---------------------------------------------------------------------------
# One posting by URL (strict submissions; see adapters/_posting.py).
# ---------------------------------------------------------------------------

def fetch_posting(url: str) -> dict[str, Any]:
    """The posting at jobs.ashbyhq.com/<org>/<uuid>. Ashby has no per-posting
    API, so this reads the org's board (one request) and picks the posting by
    its full UUID. Raises PostingGone when the board doesn't exist, or lists
    other postings but not this one: the board API is the authority here (the
    job page is a shell that returns 200 for anything, see posting_dead). An
    empty board is an ordinary error."""
    from ._posting import NotAPostingURL, PostingGone, gone_status, pace, posting

    m = _POSTING_URL.search(url or "")
    if not m:
        raise NotAPostingURL("this Ashby URL doesn't name a posting "
                         "(expected jobs.ashbyhq.com/<org>/<uuid>)")
    org, uuid = m.group(1), m.group(2).lower()
    api = API_URL.format(org=urllib.parse.quote(org, safe=""))
    pace(api)
    req = urllib.request.Request(api, headers={"User-Agent": "job-store/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
            data = json.load(resp)
    except Exception as err:
        if gone_status(err):
            raise PostingGone(f"Ashby has no job board {org!r}") from None
        raise
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        raise ValueError("unexpected Ashby response")
    for job in jobs:
        if not isinstance(job, dict):
            continue
        ids = {str(job.get("id") or "").lower(),
               (job.get("jobUrl") or "").lower().rstrip("/").rsplit("/", 1)[-1]}
        if uuid in ids:
            return posting(
                url=url,
                title=job.get("title"),
                description=job.get("descriptionPlain") or _strip_html(job.get("descriptionHtml", "")),
                posted_at=(job.get("publishedAt") or "")[:10] or None,
                location=_location_text(job),
                identity=uuid,
            )
    # A board that lists other postings but not this one is Ashby's own
    # "removed" answer (posting_dead relies on the same). An empty board is
    # not: it can be a glitch or an org mid-migration, so try later.
    if not jobs:
        raise ValueError(f"{org!r}'s Ashby board returned no postings")
    raise PostingGone(f"{org!r}'s Ashby board doesn't list posting {uuid}")
