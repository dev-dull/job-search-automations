"""Lever list-jobs adapter.

Calls `api.lever.co/v0/postings/{company}?mode=json`. Returns a top-level
array (no envelope) of posting objects. Posting URL is in `hostedUrl`.

Lever splits the JD across `descriptionPlain` (the lead paragraph) and
`descriptionBodyPlain` (the meat). We concatenate both for the scorer.

`identifier` shape: `{"company": "<lever-slug>"}`.
The slug is the path segment in `jobs.lever.co/<slug>` URLs.
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from typing import Any


API_URL = "https://api.lever.co/v0/postings/{company}?mode=json"
TIMEOUT_SEC = 20


def list_jobs(identifier: dict[str, Any]) -> list[dict[str, Any]]:
    """Return postings newest-first by `createdAt` (epoch ms)."""
    company = (identifier or {}).get("company")
    if not company:
        raise ValueError("lever identifier missing required 'company' key")

    url = API_URL.format(company=urllib.parse.quote(company, safe=""))
    req = urllib.request.Request(url, headers={"User-Agent": "job-store-poller/0.1"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        data = json.load(resp)

    raw = list(data or [])
    raw.sort(key=lambda j: j.get("createdAt") or 0, reverse=True)

    out: list[dict[str, Any]] = []
    for job in raw:
        parts = [job.get("descriptionPlain", ""), job.get("descriptionBodyPlain", "")]
        description = "\n\n".join(p for p in parts if p).strip()
        # createdAt is milliseconds since epoch; turn it into an ISO date.
        created_ms = job.get("createdAt")
        posted_at = None
        if isinstance(created_ms, (int, float)) and created_ms > 0:
            from datetime import datetime, timezone
            posted_at = datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc).date().isoformat()
        cats = job.get("categories") or {}
        out.append({
            "url": job.get("hostedUrl"),
            "title": job.get("text"),
            "description": description,
            "posted_at": posted_at,
            "location": cats.get("location") or job.get("country") or "",
        })
    return out


def fetch_description(job: dict[str, Any]) -> str:
    """Lever returns descriptions inline; no extra fetch needed."""
    return job.get("description") or ""


# ---------------------------------------------------------------------------
# One posting by URL (strict submissions; see adapters/_posting.py).
# ---------------------------------------------------------------------------


POSTING_API = "https://api.lever.co/v0/postings/{company}/{uuid}"
_POSTING_PATH = re.compile(
    r"^/([^/]+)/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?:/.*)?$", re.I)


def _posting_text(job: dict[str, Any]) -> str:
    """Lead paragraph, the body, each list (requirements, responsibilities:
    `content` is HTML <li> items) under its heading, and the closing section.
    The lists are often where the requirements are, so they matter for
    scoring."""
    from html import unescape
    tag = re.compile(r"<[^>]+>")
    parts = [job.get("descriptionPlain") or "", job.get("descriptionBodyPlain") or ""]
    for lst in job.get("lists") or []:
        if not isinstance(lst, dict):
            continue
        items = tag.sub("\n", lst.get("content") or "")
        items = "\n".join(f"- {unescape(i).strip()}" for i in items.splitlines() if i.strip())
        heading = unescape(tag.sub(" ", lst.get("text") or "")).strip()
        parts.append(f"{heading}\n{items}".strip())
    parts.append(job.get("additionalPlain") or "")
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def fetch_posting(url: str) -> dict[str, Any]:
    """The posting at jobs.lever.co/<company>/<uuid>, from Lever's
    per-posting API: one request. Raises PostingGone on a 404."""
    from datetime import datetime, timezone

    from ._posting import NotAPostingURL, PostingGone, gone_status, pace, posting

    m = _POSTING_PATH.match(urllib.parse.urlsplit(url).path or "")
    if not m:
        raise NotAPostingURL("this Lever URL doesn't name a posting "
                         "(expected jobs.lever.co/<company>/<uuid>)")
    company, uuid = m.group(1), m.group(2).lower()
    api = POSTING_API.format(company=urllib.parse.quote(company, safe=""), uuid=uuid)
    pace(api)
    req = urllib.request.Request(api, headers={"User-Agent": "job-store/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
            job = json.load(resp)
    except Exception as err:
        if gone_status(err):
            raise PostingGone(f"Lever has no posting {uuid} for {company!r}") from None
        raise
    if not isinstance(job, dict) or (job.get("id") or "").lower() != uuid:
        raise ValueError("unexpected Lever response")
    created_ms = job.get("createdAt")
    posted_at = None
    if isinstance(created_ms, (int, float)) and created_ms > 0:
        posted_at = datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc).date().isoformat()
    cats = job.get("categories") or {}
    return posting(
        url=url,
        title=job.get("text"),
        description=_posting_text(job),
        posted_at=posted_at,
        location=cats.get("location") or job.get("country"),
        identity=uuid,
    )
