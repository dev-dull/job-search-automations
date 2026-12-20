"""URL helpers shared between the Flask app and the storage layer.

Two distinct operations live here:

- `canonicalize_url(url)`: clickable URL, normalized — drops tracking params,
  strips trailing slash, and (for postings with `gh_jid`) keeps only that param.
  This is what gets stored as `jobs.url` and what the user clicks on.

- `compute_dedupe_key(url)`: opaque identifier shared by every URL form that
  points at the same posting. For Greenhouse this is `gh:<jid>` regardless of
  whether the URL points at the embed wrapper (e.g. `voxel51.com/jd?gh_jid=N`),
  the boards-api host (`boards.greenhouse.io/<board>/jobs/N`), or the newer
  `job-boards.greenhouse.io/...` form. Stored as `jobs.dedupe_key` and used as
  the lookup key for the backend's "already scored?" guard and the badge.
"""

from __future__ import annotations

import re
import urllib.parse


# Tracking / referrer params that don't identify the posting itself.
_TRACKING_PARAMS = {
    "gh_src", "utm_source", "utm_medium", "utm_campaign", "utm_term",
    "utm_content", "ref", "source", "lever-origin", "lever-source",
    # Rippling inbound-link tracking (?jobSite=LinkedIn&src=linkedin).
    "src", "jobSite",
    # iCIMS inbound-source tracking, plus our own iframe render flag.
    "iis", "iisn", "in_iframe", "ss",
}

# Path patterns that carry a Greenhouse posting id directly in the URL path
# rather than in a `gh_jid` query param.
_GREENHOUSE_PATH = re.compile(r"^/[^/]+/jobs/(\d+)/?$")
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
# Ashby/Lever direct-post URL: <host>/<org>/<uuid>, optionally followed by a
# trailing segment such as `/application` (Ashby) or `/apply` (Lever).
_ASHBY_PATH = re.compile(rf"^/[^/]+/({_UUID})(?:/.*)?$", re.IGNORECASE)
_LEVER_PATH = re.compile(rf"^/[^/]+/({_UUID})(?:/.*)?$", re.IGNORECASE)
# Rippling posting: ats.rippling.com/<slug>/jobs/<uuid>
_RIPPLING_PATH = re.compile(rf"^/[^/]+/jobs/({_UUID})(?:/.*)?$", re.IGNORECASE)
# LinkedIn posting id in the path: /jobs/view/<id>
_LINKEDIN_PATH = re.compile(r"/jobs/view/(\d+)")


def _workday_reqid(path):
    """The requisition id trailing a Workday job slug ("..._JR2017916").

    It identifies the posting regardless of locale prefix (`/en-US/`), an
    optional location path segment, or query string, so it's the natural
    dedupe anchor. The reqid is the final underscore-delimited token of the
    last path segment and always contains a digit (JR2017916, R-056651,
    26WD95712-1)."""
    seg = (path or "").rstrip("/").rsplit("/", 1)[-1]
    head, sep, tail = seg.rpartition("_")
    if sep and any(c.isdigit() for c in tail):
        return tail
    return None


def canonicalize_url(url):
    """Return a deduped, clickable form of `url`. See module docstring."""
    if not url or url.startswith("manual-paste"):
        return url
    try:
        u = urllib.parse.urlparse(url)
    except Exception:
        return url

    params = urllib.parse.parse_qs(u.query, keep_blank_values=False)
    gh_jid = params.get("gh_jid", [None])[0]
    if gh_jid:
        path = u.path.rstrip("/") or "/"
        return f"{u.scheme}://{u.netloc}{path}?gh_jid={gh_jid}"

    kept = [(k, v) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=False)
            if k not in _TRACKING_PARAMS]
    new_query = urllib.parse.urlencode(kept)
    path = u.path
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return urllib.parse.urlunparse((u.scheme, u.netloc, path, "", new_query, ""))


def compute_dedupe_key(url):
    """Return an opaque identifier that's the same across every URL form
    pointing at one posting. See module docstring."""
    if not url or url.startswith("manual-paste"):
        return url
    try:
        u = urllib.parse.urlparse(url)
    except Exception:
        return url

    # Greenhouse posting id wins over everything: it identifies the role
    # regardless of which host serves the JD page.
    params = urllib.parse.parse_qs(u.query, keep_blank_values=False)
    gh_jid = params.get("gh_jid", [None])[0]
    if not gh_jid and "greenhouse.io" in (u.netloc or ""):
        m = _GREENHOUSE_PATH.match(u.path or "")
        if m:
            gh_jid = m.group(1)
        elif (u.path or "").startswith("/embed/job_app"):
            # job_app embed (`/embed/job_app?token=<job_id>`): the token IS the
            # numeric posting id (distinct from the `?for=<board>` board token).
            tok = params.get("token", [None])[0]
            if tok and tok.isdigit():
                gh_jid = tok
    if gh_jid:
        return f"gh:{gh_jid}"

    netloc = u.netloc or ""

    # Workday: dedupe on host + requisition id so locale (`/en-US/`), an
    # optional location path segment, and query-string variants all collapse.
    if "myworkdayjobs.com" in netloc:
        reqid = _workday_reqid(u.path)
        if reqid:
            return f"wd:{netloc}:{reqid}"

    # LinkedIn: the numeric job id, whether in `/jobs/view/<id>` or as the
    # `currentJobId=<id>` param on a search/collections URL.
    if "linkedin.com" in netloc:
        m = _LINKEDIN_PATH.search(u.path or "")
        lid = m.group(1) if m else params.get("currentJobId", [None])[0]
        if lid:
            return f"linkedin:{lid}"

    # Ashby: same idea. `ashby_jid` query param (embed wrapper on any host,
    # e.g. www.ashbyhq.com/careers?ashby_jid=<uuid>) or UUID-on-path on
    # jobs.ashbyhq.com.
    ashby_jid = params.get("ashby_jid", [None])[0]
    if not ashby_jid and netloc == "jobs.ashbyhq.com":
        m = _ASHBY_PATH.match(u.path or "")
        if m:
            ashby_jid = m.group(1)
    if ashby_jid:
        # First UUID stanza is unique within Ashby; shorter key.
        return f"ashby:{ashby_jid.split('-')[0]}"

    # Lever: UUID on path (jobs.lever.co/<company>/<uuid>), with optional
    # trailing `/apply` and `?lever-source=` tracking already stripped above.
    if netloc == "jobs.lever.co":
        m = _LEVER_PATH.match(u.path or "")
        if m:
            return f"lever:{m.group(1).split('-')[0]}"

    # iCIMS: tenant subdomain + numeric job id on the path
    # (careers-<tenant>.icims.com/jobs/<id>/<slug>/job). Slug and inbound
    # iis/iisn tracking vary; tenant + id identify the posting.
    if netloc.endswith(".icims.com"):
        m = re.match(r"^/jobs/(\d+)/", u.path or "")
        if m:
            return f"icims:{netloc.split('.')[0]}:{m.group(1)}"

    # Rippling: slug + posting uuid on the path; inbound-link tracking params
    # (jobSite/src) are stripped by canonicalize_url, but keying on the uuid
    # also collapses any future path variants. First UUID stanza, matching the
    # Ashby/Lever convention.
    if netloc == "ats.rippling.com":
        m = _RIPPLING_PATH.match(u.path or "")
        if m:
            return f"rippling:{m.group(1).split('-')[0]}"

    # Taleo (Oracle): the requisition is identified by the org + rid query
    # params; everything else (cws, and source/src/gns inbound-link tracking)
    # varies per link, so the same posting reached from LinkedIn vs direct
    # collapses on these two.
    if "taleo.net" in netloc:
        org = (params.get("org", [None])[0] or "").lower()
        rid = params.get("rid", [None])[0]
        if org and rid:
            return f"taleo:{org}:{rid}"

    # Fall through to canonical URL for non-Greenhouse/Ashby postings. Two
    # URLs that differ only in tracking params / trailing slash converge here.
    return canonicalize_url(url)


# --- Posting identity under truncated keys ------------------------------------
# Ashby, Lever and Rippling dedupe keys keep only the first 8 hex digits of the
# posting UUID, so two different postings can share a key. These helpers tell
# them apart where it matters (cache hits, which row a write lands on).

TRUNCATED_UUID_KEYS = ("ashby:", "lever:", "rippling:")
_POSTING_UUID = re.compile(rf"/({_UUID})(?:/|$)", re.I)


def posting_uuid(url, key=None):
    """The posting's own UUID, from the same place compute_dedupe_key reads
    it: Ashby's `ashby_jid` (Ashby keys only), else a UUID path segment
    (Ashby, Lever, Rippling). Never a UUID in some other query parameter,
    such as a tracking id. None when there isn't one, or the URL won't
    parse (pre-scored POSTs can store URLs urlparse rejects)."""
    key = key if key is not None else compute_dedupe_key(url or "")
    try:
        u = urllib.parse.urlparse(url or "")
        jid = (urllib.parse.parse_qs(u.query).get("ashby_jid") or [""])[0]
    except ValueError:
        return None
    if (key or "").startswith("ashby:") and re.fullmatch(_UUID, jid, re.I):
        return jid.lower()
    m = _POSTING_UUID.search(u.path or "")
    return m.group(1).lower() if m else None


def same_posting(a, b, key):
    """Whether URLs `a` and `b`, which share dedupe key `key`, name the same
    posting. Only truncated-UUID keys can be shared by different postings:
    for them, both URLs must carry the full posting UUID and it must match.
    A partial identifier (e.g. an 8-character ashby_jid) is never assumed to
    be the same posting; callers refuse rather than guess. Other keys
    (gh:<id>, wd:..., ...) identify the posting in full. An exact URL match
    is always the same posting."""
    if a == b or not (key or "").startswith(TRUNCATED_UUID_KEYS):
        return True
    ua, ub = posting_uuid(a, key), posting_uuid(b, key)
    return ua is not None and ua == ub


# The ATS's own hosts, per dedupe-key platform. A URL on another host can
# still produce a platform key (Greenhouse's gh_jid and Ashby's ashby_jid are
# read from any host's query string), which is right for recognising a
# posting someone browsed, but lets a submitter claim a real posting's key
# with content from anywhere. Callers that want the listing itself to be the
# source (strict submissions) check this.
_ATS_HOSTS = {
    "gh": ("boards.greenhouse.io", "job-boards.greenhouse.io",
           "job-boards.eu.greenhouse.io", "boards-api.greenhouse.io"),
    "ashby": ("jobs.ashbyhq.com",),
    "lever": ("jobs.lever.co",),
    "rippling": ("ats.rippling.com",),
    "wd": (".myworkdayjobs.com",),
    "icims": (".icims.com",),
    "taleo": (".taleo.net",),
    "linkedin": ("www.linkedin.com", "linkedin.com"),
}


# Dedupe-key prefix -> the ats_platform label the poller and ranking use.
_KEY_PLATFORM = {"gh": "greenhouse", "ashby": "ashby", "lever": "lever",
                 "rippling": "rippling", "wd": "workday", "icims": "icims",
                 "taleo": "taleo", "linkedin": "linkedin"}


def platform_for_key(key):
    """The ATS a platform dedupe key belongs to, e.g. 'gh:7' -> 'greenhouse';
    None for a plain-URL key."""
    if not is_platform_key(key):
        return None
    return _KEY_PLATFORM.get(key.split(":", 1)[0])


def is_platform_key(key):
    """True if `key` is an ATS's dedupe key (gh:, ashby:, wd:, ...), not a
    plain canonical URL."""
    return (key or "").split(":", 1)[0] in _ATS_HOSTS and ":" in (key or "") \
        and not (key or "").startswith(("http:", "https:"))


def on_ats_host(url, key):
    """True if `url` is on the ATS host its platform `key` belongs to, or the
    key isn't a platform key at all (a plain URL identifies only itself)."""
    platform = (key or "").split(":", 1)[0] if ":" in (key or "") else None
    hosts = _ATS_HOSTS.get(platform)
    if not hosts:
        return True
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == h or (h.startswith(".") and host.endswith(h)) for h in hosts)
