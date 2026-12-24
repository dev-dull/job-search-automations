"""ATS adapters used by the targeted-company poller.

Each adapter exposes `list_jobs(identifier: dict) -> list[dict]` where every
returned dict has at least: url, title, description. Optional fields: posted_at.

Adapters do not call the job-store backend or touch the DB. They are pure
ATS-fetch functions; orchestration lives in poller.py.
"""

from . import ashby, greenhouse, icims, lever, rippling, workday

# `ats_platform` values come from `app.py:detect_ats()` and the plugin's
# ATS_HOSTS list. Both surfaces standardize on the short slug (ashby, not
# ashbyhq) so a single dispatch table works for either source.
ADAPTERS = {
    "greenhouse": greenhouse,
    "ashby": ashby,
    "icims": icims,
    "lever": lever,
    "rippling": rippling,
    "workday": workday,
}

from ._posting import (CoolingDown, NotAPostingURL, PostingGone,  # noqa: E402,F401  (re-exported)
                       cooling_down, note_refusal)

# Dedupe-key prefix -> the adapter that can fetch one posting by URL. Taleo
# and LinkedIn are recognised platforms with no fetcher (LinkedIn's terms and
# bot detection rule it out), so strict submissions from them are refused.
_FETCHERS = {
    "gh": greenhouse,
    "lever": lever,
    "ashby": ashby,
    "wd": workday,
    "rippling": rippling,
    "icims": icims,
}


def can_fetch(key: str) -> bool:
    """True if a posting with this dedupe key can be fetched by URL."""
    return (key or "").split(":", 1)[0] in _FETCHERS and ":" in (key or "")


def fetch_posting(url: str, key: str) -> dict:
    """The posting at `url` (whose dedupe key is `key`), read from its ATS:
    {url, title, description, company, posted_at, location}. Raises
    PostingGone when the ATS says it doesn't exist, NotAPostingURL when the
    URL doesn't name a posting this adapter can read, and anything else
    (HTTPError, timeouts) when the fetch failed: try later."""
    if not can_fetch(key):
        raise NotAPostingURL(f"no fetcher for {key!r}")
    return _FETCHERS[key.split(":", 1)[0]].fetch_posting(url)
