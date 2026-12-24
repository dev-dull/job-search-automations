"""Workday list-jobs adapter.

Workday hosts each tenant's career site on `<tenant>.<region>.myworkdayjobs.com`
and exposes a JSON API under `/wday/cxs/<tenant>/<site>/`. The list endpoint
is a POST (not GET), pagination is mandatory, and the JD body lives in a
per-posting detail endpoint, not the list response.

This is qualitatively more involved than the other adapters — three reasons:

1. List endpoint is POST with a JSON facets body.
2. Pagination: typical page size is 20; need to walk until total is reached.
3. Detail fetch per posting to get the JD body.

The JD comes from the posting's public page first: it embeds a schema.org
JobPosting (ld+json), robots.txt allows the career-site pages and the tenants
publish sitemaps of them. The CXS detail endpoint is only the fallback for a
page that answers without that block. A 429, or a 403 that isn't Workday's
"removed" (S22), from either is the host telling us to stop: we never switch
endpoints to get around it. Workday's detail endpoint has been rate-limited
for hours at a time (#107) while the pages still answered.

`identifier` shape (built by `app.py:detect_ats()`):
    {"host": "<tenant>.<region>.myworkdayjobs.com",
     "lang": "<lang>",
     "site": "<site-id>"}

The tenant is the leftmost subdomain of `host`.
"""

from __future__ import annotations

import html
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


TIMEOUT_SEC = 30
DETAIL_RETRY_DELAY_SEC = 2  # one retry for transient detail-fetch failures
# Minimum gap between detail calls to the same Workday host. The poller walks
# a tenant's new postings back to back, and a burst of detail calls is what
# got them rejected; spacing them out addresses the cause, the retry only
# covers what still fails.
DETAIL_MIN_INTERVAL_SEC = 1.0
# Permanent failures: the posting is gone or we're refused. Retrying costs a
# request and the delay for nothing (see posting_dead()).
_NO_RETRY_STATUS = (403, 404, 410)
_last_detail_at: dict[str, float] = {}
# Circuit breaker: after this many postings in a row whose detail fetch failed
# on one host, stop calling that host for the rest of the process (one poller
# run). Each failure can cost two full timeouts plus delays, and failed
# fetches don't count toward the poller's --max-new, so a tenant that keeps
# failing could otherwise eat the CronJob's whole deadline — and hammering a
# host that is refusing us is exactly what the politeness rules forbid.
DETAIL_MAX_CONSECUTIVE_FAILURES = 3
_detail_failures: dict[str, int] = {}
# A posting page is ~25 KB; read at most this much of one.
PAGE_MAX_BYTES = 2 * 1024 * 1024
PAGE_SIZE = 20
# Safety cap. Workday tenants can have hundreds of openings; a runaway scrape
# would slow each poll cycle significantly. Each page is one HTTP call; each
# posting we keep is one detail call. Cap roughly aligns with a 200-posting
# tenant — past that, the deny list isn't doing its job.
MAX_PAGES = 10

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def _strip_html(s: str) -> str:
    if not s:
        return ""
    no_tags = _TAG.sub(" ", s)
    decoded = html.unescape(no_tags)
    return _WS.sub(" ", decoded).strip()


def _http_json(url: str, *, method: str = "GET", body: dict | None = None) -> dict:
    headers = {
        "User-Agent": "job-store-poller/0.1",
        "Accept": "application/json",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        return json.load(resp)


class _OffHostRedirect(Exception):
    pass


class _SameHostRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a page's redirects only on its own host, over HTTPS. A hop
    elsewhere is not followed at all: it could reach a host the job-store is
    holding off, or leave the ATS a strict submission was admitted for."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        try:
            port_ok = (new.port or 443) == (old.port or 443)
        except ValueError:   # a malformed port
            port_ok = False
        if new.scheme != "https" or not port_ok or \
                (new.hostname or "").lower() != (old.hostname or "").lower():
            fp.close()
            raise _OffHostRedirect(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_page_opener = urllib.request.build_opener(_SameHostRedirects)


def _open_page(req, timeout):
    return _page_opener.open(req, timeout=timeout)


def _http_page(url: str) -> tuple[str, str]:
    """(html, final URL) of a public posting page, or ("", url) when it
    redirects off its host (so the caller asks CXS instead). A 404/410 is
    also ("", url): a missing page isn't proof the requisition is gone, and
    CXS gives the authoritative answer. Same honest User-Agent as the CXS
    calls."""
    req = urllib.request.Request(url, headers={
        "User-Agent": "job-store-poller/0.1",
        "Accept": "text/html",
    })
    try:
        with _open_page(req, timeout=TIMEOUT_SEC) as resp:
            body = resp.read(PAGE_MAX_BYTES).decode("utf-8", errors="replace")
            return body, resp.geturl() or url
    except _OffHostRedirect:
        return "", url
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            e.close()
            return "", url
        raise


_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _ld_location(loc: Any) -> str:
    """'City, Region, Country' from a JobPosting jobLocation (one or a list)."""
    places = loc if isinstance(loc, list) else [loc]
    out: list[str] = []
    for place in places:
        addr = place.get("address") if isinstance(place, dict) else None
        if not isinstance(addr, dict):
            continue
        parts = []
        for k in ("addressLocality", "addressRegion", "addressCountry"):
            v = addr.get(k)
            if isinstance(v, dict):
                v = v.get("name")
            if isinstance(v, str) and v.strip() and v.strip() not in parts:
                parts.append(v.strip())
        if parts and ", ".join(parts) not in out:
            out.append(", ".join(parts))
    return "; ".join(out)


def _page_job_posting(url: str, page: str, final_url: str) -> dict[str, Any]:
    """The page's JobPosting, or {} when it has none or the request was
    redirected to a different page (a removed posting lands on the site's
    search page; a different path could be a different posting). Either
    way the caller asks the CXS endpoint for this exact posting."""
    want, got = urllib.parse.urlsplit(url), urllib.parse.urlsplit(final_url)
    if got.netloc.lower() != want.netloc.lower() or \
            got.path.rstrip("/").lower() != want.path.rstrip("/").lower():
        return {}  # another host is another tenant, so another posting
    from ._posting import job_posting_ld
    ld = job_posting_ld(page)
    return ld if _strip_html(str(ld.get("description") or "")) else {}


def _ld_fields(ld: dict[str, Any]) -> dict[str, Any]:
    posted = str(ld.get("datePosted") or "")[:10]
    return {
        "title": html.unescape(str(ld.get("title") or "")),
        "description": _strip_html(str(ld.get("description") or "")),
        "posted_at": posted if _DATE.fullmatch(posted) else None,
        "location": _ld_location(ld.get("jobLocation")),
    }


def _tenant(host: str) -> str:
    """Leftmost subdomain of the Workday host."""
    return host.split(".", 1)[0]


def parse_public_url(url: str) -> tuple[str, str, str]:
    """(host, site, external_path) from a public Workday posting URL.

    Public URLs look like `https://<host>/<lang?>/<site>/job/<...>`; the site is
    the segment immediately before "job" (lang is optional), so we anchor on the
    "job" segment rather than assuming a fixed position."""
    parts = urllib.parse.urlsplit(url)
    segments = [s for s in parts.path.split("/") if s]
    try:
        ji = segments.index("job")
    except ValueError as exc:
        raise ValueError(f"no '/job/' segment in URL: {url}") from exc
    if ji == 0:
        raise ValueError(f"no site segment before '/job/' in URL: {url}")
    return parts.netloc, segments[ji - 1], "/" + "/".join(segments[ji:])


def posting_dead(public_url: str) -> bool | None:
    """Liveness of a single posting via the CXS detail endpoint.

    The public job page is an SPA shell that returns HTTP 200 even for removed
    postings (issue #65), so dead-link checks must ask the JSON API instead:
    200 with jobPostingInfo = alive, 403 (errorCode S22) or 404 = removed —
    behavior confirmed against live tenants (June + July recon). Returns None
    when undeterminable (unparseable URL, network noise); callers treat None
    as alive."""
    from ._posting import cooling_down
    try:
        host, site, ext = parse_public_url(public_url)
    except ValueError:
        return None
    if cooling_down(_detail_url(host, site, ext)):
        return None   # held off after a refusal: don't ask, count as alive
    try:
        detail = _http_json(_detail_url(host, site, ext), method="GET")
    except urllib.error.HTTPError as e:
        # Only Workday's own removal answers (404/410, or 403 with errorCode
        # S22) mean dead; any other 403 is the host refusing us, and calling
        # that dead would let cleanup delete a live, already-scored posting.
        return True if _posting_removed(e) else None
    except Exception:
        return None
    if isinstance(detail, dict) and detail.get("jobPostingInfo"):
        return False
    return None


def _public_job_url(host: str, lang: str | None, site: str, external_path: str) -> str:
    """Reconstruct the user-facing URL from list-response fragments."""
    # external_path begins with "/job/..." per Workday's response shape.
    segments = [lang, site] if lang else [site]
    return f"https://{host}/{'/'.join(segments)}{external_path}"


def _detail_url(host: str, site: str, external_path: str) -> str:
    """The detail GET endpoint matching a list-response externalPath."""
    tenant = _tenant(host)
    # externalPath is `/job/<loc>/<slug>_<req>`; strip the leading "/job"
    # because the route already includes `.../job`.
    if external_path.startswith("/job"):
        external_path = external_path[len("/job"):]
    return f"https://{host}/wday/cxs/{tenant}/{urllib.parse.quote(site, safe='')}/job{external_path}"


# ---------------------------------------------------------------------------
# Probe-at-create: resolve + VERIFY an identifier from any pasted Workday URL.
#
# The naive parse ("first path segment = lang, second = site") is wrong for
# job-detail URLs: /<site>/job parses as lang=<site>, site='job', which the
# backend used to save as-is — producing a target that 404s on every poll
# (the June poller incident). These helpers generate both plausible parses and
# check them against the live CXS jobs endpoint before anything is saved.
# ---------------------------------------------------------------------------

# Locale segments look like "en", "en-US", "fr-CA" — used only to ORDER the
# candidates (which parse to try first), never to hard-reject a shape.
_LOCALE_RE = re.compile(r"^[a-z]{2}(?:-[A-Z]{2})?$")

HOST_RE = re.compile(r"([a-z0-9-]+\.[a-z0-9-]+\.myworkdayjobs\.com)")


def site_candidates(host: str, segments: list[str]) -> list[dict[str, Any]]:
    """Ordered candidate identifiers for a Workday URL path.

    Two site URL shapes exist (see app.py's detector): /<lang>/<site> and
    /<site>. Both are generated from the first one or two path segments; a
    locale-looking first segment just decides which to try first."""
    out: list[dict[str, Any]] = []

    def add(c):
        if c not in out:
            out.append(c)

    if len(segments) >= 2:
        two = {"host": host, "lang": segments[0], "site": segments[1]}
        one = {"host": host, "site": segments[0]}
        if _LOCALE_RE.match(segments[0]):
            add(two)
            add(one)
        else:
            add(one)
            add(two)
    elif len(segments) == 1:
        add({"host": host, "site": segments[0]})
    return out


def verify_site(identifier: dict[str, Any]) -> bool:
    """True if the identifier resolves to a live CXS jobs endpoint (cheap
    limit-1 list call). A misparsed site 404s here instead of after save."""
    host = (identifier or {}).get("host")
    site = (identifier or {}).get("site")
    if not host or not site:
        return False
    tenant = _tenant(host)
    url = f"https://{host}/wday/cxs/{tenant}/{urllib.parse.quote(site, safe='')}/jobs"
    try:
        page = _http_json(url, method="POST", body={
            "appliedFacets": {}, "limit": 1, "offset": 0, "searchText": "",
        })
    except Exception:
        return False
    return isinstance(page.get("jobPostings"), list)


def _root_landing_path(host: str, timeout: int = 8) -> str | None:
    """Path the tenant root redirects to (usually /<lang>/<site>), for bare
    host URLs pasted with no path at all."""
    req = urllib.request.Request(
        f"https://{host}/",
        headers={"User-Agent": "Mozilla/5.0 (compatible; job-store/0.1)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return urllib.parse.urlsplit(resp.geturl()).path
    except Exception:
        return None


def resolve_identifier(careers_url: str, *, verify=None,
                       fetch_landing_path=None) -> dict[str, Any] | None:
    """Resolve a VERIFIED {host, lang?, site} identifier from any pasted
    Workday URL (careers page, job-detail link, or bare tenant host).
    Returns None when the URL isn't Workday or no candidate site verifies.

    `verify` / `fetch_landing_path` are injectable for tests; at most
    len(candidates) (≤2) verification calls plus one optional root fetch."""
    verify = verify or verify_site
    fetch_landing_path = fetch_landing_path or _root_landing_path
    m = HOST_RE.search(careers_url or "")
    if not m:
        return None
    host = m.group(1)
    path = urllib.parse.urlsplit(careers_url).path
    segments = [s for s in path.split("/") if s]
    if not segments:
        landing = fetch_landing_path(host)
        segments = [s for s in (landing or "").split("/") if s]
    for cand in site_candidates(host, segments):
        if verify(cand):
            return cand
    return None


def list_jobs(identifier: dict[str, Any]) -> list[dict[str, Any]]:
    """Return postings newest-first as lightweight stubs (no description).

    The CXS jobs endpoint defaults to "Most Recent" ordering, so we just
    preserve the API's order. The JD body lives in the per-posting detail
    endpoint and is fetched on demand by `fetch_description()` — this lets
    the poller skip detail fetches for deny-list misses and known URLs.
    """
    host = (identifier or {}).get("host")
    site = (identifier or {}).get("site")
    lang = (identifier or {}).get("lang")
    if not host or not site:
        raise ValueError("workday identifier missing required 'host' / 'site' keys")

    if _detail_failures.get(host, 0) >= DETAIL_MAX_CONSECUTIVE_FAILURES:
        # Another watched company on this host already tripped the breaker
        # (or was rate-limited) this run: don't list it either.
        raise RuntimeError(f"skipped: {host} rate-limited or refused us, or kept "
                           "failing, earlier this run")

    tenant = _tenant(host)
    list_url = f"https://{host}/wday/cxs/{tenant}/{urllib.parse.quote(site, safe='')}/jobs"

    out: list[dict[str, Any]] = []
    offset = 0
    pages = 0
    total = None  # latched from page 1; the CXS API only returns `total` on
    # the first page (subsequent pages report total=0), so we must not
    # overwrite it or the loop terminates after offset=20.
    while pages < MAX_PAGES:
        try:
            page = _http_json(list_url, method="POST", body={
                "appliedFacets": {},
                "limit": PAGE_SIZE,
                "offset": offset,
                "searchText": "",
            })
        except Exception as e:
            if _classify(e) == "refused":
                # Stop the host for the rest of the run, other targets on it
                # included (#107).
                _detail_failures[host] = DETAIL_MAX_CONSECUTIVE_FAILURES
            raise
        items = page.get("jobPostings") or []
        if not items:
            break
        for p in items:
            external_path = p.get("externalPath") or ""
            if not external_path:
                continue
            posted = p.get("startDate") or None
            if isinstance(posted, str) and len(posted) >= 10 and posted[4] == "-":
                posted = posted[:10]
            else:
                # `postedOn` is a human string ("Posted 30+ Days Ago") — not a
                # date. Drop it; the row's discovered_at takes over downstream.
                posted = None
            out.append({
                "url": _public_job_url(host, lang, site, external_path),
                "title": p.get("title"),
                # `description` deliberately omitted — caller pulls via fetch_description.
                "posted_at": posted,
                "location": p.get("locationsText") or "",
                # Private fields used by fetch_description below. Underscore-
                # prefixed so callers know they're adapter-private.
                "_host": host,
                "_site": site,
                "_external_path": external_path,
            })
        if total is None:
            total = page.get("total") or 0
        offset += PAGE_SIZE
        pages += 1
        if total and offset >= total:
            break
    return out


_ERROR_BODY_MAX = 4096


def _posting_removed(e: Exception) -> bool:
    """True when a detail-fetch error means this one posting is gone: 404/410,
    or Workday's 403 with errorCode S22 (see posting_dead()). Any other 403 is
    treated as the host refusing us."""
    if not isinstance(e, urllib.error.HTTPError):
        return False
    if e.code in (404, 410):
        return True
    if e.code != 403:
        return False
    # Bounded read: only the small JSON error body matters, and a refusal
    # page could be large. Require the documented field, not the bytes
    # anywhere in the body.
    try:
        body = json.loads((e.read(_ERROR_BODY_MAX) or b"").decode("utf-8", "replace"))
    except Exception:
        return False
    finally:
        e.close()
    return isinstance(body, dict) and body.get("errorCode") == "S22"


def _space_out(host: str) -> None:
    """Sleep until DETAIL_MIN_INTERVAL_SEC has passed since the last detail
    call to this host."""
    last = _last_detail_at.get(host)
    if last is not None:
        wait = DETAIL_MIN_INTERVAL_SEC - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
    _last_detail_at[host] = time.monotonic()


def _classify(e: Exception) -> str:
    """'removed' (404/410, or Workday's S22 403), 'refused' (a 429, or any
    other 403: the host is rate-limiting or refusing us), 'permanent' (other
    no-retry statuses) or 'transient'. Reads a 403's body, so call it once."""
    if _posting_removed(e):
        return "removed"
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (403, 429):
            return "refused"
        if e.code in _NO_RETRY_STATUS:
            return "permanent"
    return "transient"


def _poller_get(host: str, fetch):
    """fetch() spaced from the last call to `host`, for the poller. One retry
    for a transient failure. A 429 or refusal is not retried: it trips the
    host's breaker at once, so the rest of the run asks that host nothing
    (#107: retrying a rate limit only feeds it). A removed posting raises
    without counting against the host."""
    for attempt in (1, 2):
        _space_out(host)
        try:
            return fetch()
        except Exception as e:
            kind = _classify(e)
            if kind == "refused":
                _detail_failures[host] = DETAIL_MAX_CONSECUTIVE_FAILURES
                raise
            if attempt == 2 or kind in ("removed", "permanent"):
                if kind != "removed":
                    _detail_failures[host] = _detail_failures.get(host, 0) + 1
                raise
            time.sleep(DETAIL_RETRY_DELAY_SEC)


def fetch_description(job: dict[str, Any]) -> str:
    """Fetch the JD body for a posting returned by `list_jobs`: from the
    posting's public page, or from the CXS detail endpoint when the page has
    no JobPosting block. Returns "" when the posting carries no detail path;
    raises when the fetch still fails after one retry, fails permanently, or
    the host rate-limits or refuses us, so the poller can report the cause."""
    host = job.get("_host")
    site = job.get("_site")
    ext = job.get("_external_path")
    if not (host and site and ext):
        return ""
    # Every transient detail-fetch failure (rate limit, timeout, 5xx) used to
    # be swallowed and returned as "", so the poller reported it as
    # "description too short to score" and the real cause was lost. Now: one
    # retry for transient errors, then RAISE. The poller already catches a
    # fetch_description() exception and records "detail fetch failed for
    # <title>: <cause>" in its run summary.
    if _detail_failures.get(host, 0) >= DETAIL_MAX_CONSECUTIVE_FAILURES:
        raise RuntimeError(
            f"skipped: {DETAIL_MAX_CONSECUTIVE_FAILURES} detail fetches in a row "
            f"failed, or the host rate-limited or refused us, on {host} this run")
    page_url = job.get("url") or _public_job_url(host, None, site, ext)
    page, final_url = _poller_get(host, lambda: _http_page(page_url))
    ld = _page_job_posting(page_url, page, final_url)
    if ld:
        _detail_failures[host] = 0
        return _ld_fields(ld)["description"]
    detail = _poller_get(host, lambda: _http_json(_detail_url(host, site, ext), method="GET"))
    # Reset the breaker only for a well-formed response; a malformed one is a
    # failure of the host, not a success that should erase counted failures.
    if not isinstance(detail, dict):
        _detail_failures[host] = _detail_failures.get(host, 0) + 1
        raise ValueError(f"unexpected detail response from {host}: "
                         f"{type(detail).__name__}")
    _detail_failures[host] = 0
    info = detail.get("jobPostingInfo") or {}
    return _strip_html(info.get("jobDescription") or "")


# ---------------------------------------------------------------------------
# One posting by URL (strict submissions; see adapters/_posting.py).
# ---------------------------------------------------------------------------

def fetch_posting(url: str) -> dict[str, Any]:
    """The posting at a public Workday URL: from the page's JobPosting block,
    or from the CXS detail endpoint when the page has none (two requests,
    spaced). No retry and no circuit breaker (those are per poller run; this
    runs in the long-lived job-store): a refusal or rate limit is raised, the
    job-store holds off that host for a while, and the submitter can try
    later. A 429 or refusal on the page is never followed by a CXS call.
    Raises PostingGone on 404/410 or Workday's 'removed' 403 (S22)."""
    from ._posting import NotAPostingURL, PostingGone, pace, posting

    try:
        host, site, ext = parse_public_url(url)
    except ValueError as err:
        raise NotAPostingURL(str(err)) from None

    def gone_or_raise(err):
        if _posting_removed(err):
            raise PostingGone("Workday says this posting was removed") from None
        raise err

    pace(url)
    try:
        page, final_url = _http_page(url)
    except Exception as err:
        gone_or_raise(err)
    ld = _page_job_posting(url, page, final_url)
    if ld:
        # No company: Workday's hiringOrganization is the legal entity
        # ("2100 Acme USA"), not the name people use; the scorer's
        # job_company_name fills it in, as for Lever and Ashby.
        return posting(url=url, **_ld_fields(ld))

    detail_url = _detail_url(host, site, ext)
    pace(detail_url)
    try:
        detail = _http_json(detail_url, method="GET")
    except Exception as err:
        gone_or_raise(err)
    info = detail.get("jobPostingInfo") if isinstance(detail, dict) else None
    if not isinstance(info, dict) or not info:
        raise ValueError(f"unexpected detail response from {host}")
    start = info.get("startDate")
    posted_at = start[:10] if isinstance(start, str) and len(start) >= 10 and start[4] == "-" else None
    return posting(
        url=url,
        title=info.get("title"),
        description=_strip_html(info.get("jobDescription") or ""),
        posted_at=posted_at,
        location=info.get("location"),
    )
