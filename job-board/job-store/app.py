"""
Job-store backend.

Run for development:

    pip install -r requirements.txt
    flask --app app run --port 5000

The Firefox plugin posts scored jobs to /jobs/score; humans triage them via
the ranked list at /.
"""

import json
import re
import threading
import urllib.error
import urllib.parse
from datetime import datetime, date, timedelta, timezone

import glob
import hashlib
import os
import zipfile

from flask import (Flask, abort, g, jsonify, redirect, render_template, request,
                   send_file, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix

import adapters
import db
import ranking
from urls import (TRUNCATED_UUID_KEYS, canonicalize_url, compute_dedupe_key, is_platform_key,
                  on_ats_host, platform_for_key,
                  posting_uuid, same_posting as _same_posting_uuid)


app = Flask(__name__)
# Behind the TLS-terminating ingress, honor X-Forwarded-Proto/-Host so
# request.host_url builds https:// links — without this, updates.json
# advertised an http:// update_link and Firefox auto-update survived only on
# the update_hash exemption + the ingress redirect (#55). One trusted proxy
# hop: in-cluster, the ClusterIP service is only reachable via the ingress.
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
db.init_db()


# ---------------------------------------------------------------------------
# ATS auto-detection — maps a careers URL to (platform, identifier dict).
# Identifier shape is platform-specific; the bot will use these fields to
# build the correct list-jobs API call.
# ---------------------------------------------------------------------------

def _workday_extract(m):
    """Workday tenants come in two URL shapes:
       /<lang>/<site>  (NVIDIA: /en-US/NVIDIAExternalCareerSite)
       /<site>         (Red Hat: /jobs, Autodesk: /Ext, Intel: /External)
    Treat the trailing segment as the site in both cases."""
    first = m.group("first")
    second = m.group("second")
    if second:
        return {"host": m.group("host"), "lang": first, "site": second}
    return {"host": m.group("host"), "site": first}


def _greenhouse_extract(m):
    """First path segment is the board token — except on embed URLs, where the
    segment is the literal 'embed' and the real token lives in the `for` query
    param (issue #52: the old regex saved board='embed', a target that 404s on
    every poll). `for`-less embed URLs (job_app iframes) decline detection so
    the URL falls through to the other probes / a clear error."""
    token = m.group(1)
    if token == "embed":
        from adapters.greenhouse import board_from_embed_url
        board = board_from_embed_url(m.string)
        return {"board": board} if board else None
    return {"board": token}


ATS_DETECTORS = [
    (
        re.compile(r"(?:job-)?boards\.greenhouse\.io/([^/?#]+)"),
        "greenhouse",
        _greenhouse_extract,
    ),
    (re.compile(r"jobs\.lever\.co/([^/?#]+)"), "lever",
     lambda m: {"company": m.group(1)}),
    (re.compile(r"jobs\.ashbyhq\.com/([^/?#]+)"), "ashby",
     lambda m: {"org": m.group(1)}),
    # ats.rippling.com/<slug>/jobs[/<uuid>] — first path segment is the board
    # slug (verified against the public board API at create time).
    (re.compile(r"ats\.rippling\.com/([^/?#]+)"), "rippling",
     lambda m: {"slug": m.group(1)}),
    # <tenant>.icims.com — the subdomain is the tenant (verified crawlable at
    # create time; iCIMS tenants vary, see adapters/icims.py).
    (re.compile(r"(?:^|//)([a-z0-9-]+)\.icims\.com", re.IGNORECASE), "icims",
     lambda m: {"tenant": m.group(1).lower()}),
    (re.compile(
        r"(?P<host>[a-z0-9-]+\.[a-z0-9-]+\.myworkdayjobs\.com)"
        r"/(?P<first>[^/?#]+)(?:/(?P<second>[^/?#]+))?"
     ),
     "workday",
     _workday_extract),
]


def detect_ats(careers_url):
    """Return (ats_platform, identifier_dict). Falls back to ('other', {}).
    An extractor may return None to decline a match (e.g. a greenhouse embed
    URL with no resolvable board token), letting the URL fall through."""
    for pattern, platform, extractor in ATS_DETECTORS:
        m = pattern.search(careers_url)
        if m:
            identifier = extractor(m)
            if identifier is not None:
                return platform, identifier
    return "other", {}


# Regex patterns used to find an embedded ATS on a non-ATS careers page.
# Order matters: greenhouse-embed marker first because it's the unambiguous
# signal (board token in querystring).
EMBED_PROBES = [
    (re.compile(r"boards\.greenhouse\.io/embed/job_board/js\?for=([^\"'&]+)"),
     lambda m: ("greenhouse", f"https://boards.greenhouse.io/{m.group(1)}")),
    (re.compile(r"(?:job-)?boards\.greenhouse\.io/([a-z0-9_-]+)/jobs"),
     lambda m: ("greenhouse", f"https://boards.greenhouse.io/{m.group(1)}")),
    (re.compile(r"jobs\.ashbyhq\.com/([a-z0-9_-]+)"),
     lambda m: ("ashby", f"https://jobs.ashbyhq.com/{m.group(1)}")),
    (re.compile(r"jobs\.lever\.co/([a-z0-9_-]+)"),
     lambda m: ("lever", f"https://jobs.lever.co/{m.group(1)}")),
    (re.compile(r"([a-z0-9-]+\.[a-z0-9-]+\.myworkdayjobs\.com)/([^/\"']+)/([^/?#\"']+)"),
     lambda m: ("workday", f"https://{m.group(1)}/{m.group(2)}/{m.group(3)}")),
]


def probe_embedded_ats(careers_url, timeout=8):
    """Fetch the careers URL and scan for an embedded supported ATS.

    Returns (resolved_url, ats_platform) if found, else None. Useful when a
    company's careers page is a wrapper (e.g. company.com/careers) that
    embeds a Greenhouse board via the standard <script> tag — we'd rather
    extract the canonical URL than reject the input outright.
    """
    import urllib.request
    req = urllib.request.Request(
        careers_url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; job-store/0.1)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(500_000).decode("utf-8", errors="replace")
    except Exception:
        return None
    for pattern, resolver in EMBED_PROBES:
        m = pattern.search(body)
        if m:
            platform, resolved = resolver(m)
            return resolved, platform
    return None


# ---------------------------------------------------------------------------
# Page rendering helpers
# ---------------------------------------------------------------------------

def _age_label(posted_at, discovered_at):
    """Human-readable age string for the row."""
    target = posted_at or discovered_at
    if not target:
        return "—"
    if isinstance(target, str):
        try:
            target = datetime.fromisoformat(target[:19].replace("T", " "))
        except ValueError:
            try:
                target = datetime.combine(date.fromisoformat(target[:10]),
                                          datetime.min.time())
            except ValueError:
                return "—"
    if isinstance(target, date) and not isinstance(target, datetime):
        target = datetime.combine(target, datetime.min.time())
    days = (datetime.now() - target).days
    prefix = "discovered" if posted_at is None else "posted"
    if days <= 0:
        return f"{prefix} today"
    if days == 1:
        return f"{prefix} 1 day ago"
    if days < 30:
        return f"{prefix} {days} days ago"
    if days < 90:
        return f"{prefix} {days // 7}w ago"
    return f"{prefix} {days // 30}mo ago"


def _derive_recommendation(fit_score):
    """Map a 1-100 fit_score into the recommendation bucket the UI styles by.
    Matches the client-side derivation in firefox-plugin/popup.js."""
    if fit_score is None:
        return None
    if fit_score >= 80:
        return "strong_match"
    if fit_score >= 60:
        return "consider"
    if fit_score >= 40:
        return "weak_match"
    return "skip"


def _normalize_analysis(analysis):
    """Tolerant adapter: accepts either the old plugin shape (summary,
    strengths, gaps, recommendation) or the new Gemini-aligned shape
    (candidate_explanation, candidate_strengths, candidate_deficiencies)
    and returns the keys the templates expect."""
    return {
        "summary": analysis.get("candidate_explanation") or analysis.get("summary") or "",
        "strengths": analysis.get("candidate_strengths") or analysis.get("strengths") or [],
        "gaps": analysis.get("candidate_deficiencies") or analysis.get("gaps") or [],
        "recommendation": analysis.get("recommendation"),
    }


def _gate_view(g):
    """(gate name, quoted evidence) for one stored gate failure, whatever its
    shape — pre-scored POSTs aren't held to the schema."""
    if isinstance(g, dict):
        return {"gate": str(g.get("gate") or "gate"), "evidence": str(g.get("evidence") or "")}
    return {"gate": str(g), "evidence": ""}


def _gate_views(analysis):
    """Split a row's stored gate failures into the ones that floor its rank
    (hard) and the ones that are only recorded (soft, see ranking.is_soft_gate),
    so the board can say WHY a row ranks where it does."""
    raw = analysis.get("gate_failures") if isinstance(analysis, dict) else None
    if not isinstance(raw, (list, tuple)):
        # Non-list shapes: ranking treats any truthy value as one hard gate.
        return [_gate_view(g) for g in ranking.hard_gate_failures(raw)], []
    # One pass, same rule as ranking.hard_gate_failures (linear, so a large
    # stored list can't make the uncapped GET /jobs slow).
    hard, soft = [], []
    for g in raw:
        name = g.get("gate") if isinstance(g, dict) else g
        (soft if ranking.is_soft_gate(name) else hard).append(_gate_view(g))
    return hard, soft


def _decorate(job):
    """Add derived fields the template needs without round-tripping JSON in Jinja."""
    analysis = db.parse_analysis(job.get("analysis_json"))
    if not isinstance(analysis, dict):
        analysis = {}
    normalized = _normalize_analysis(analysis)
    job["summary"] = normalized["summary"]
    job["recommendation"] = (
        normalized["recommendation"] or _derive_recommendation(job.get("fit_score"))
    )
    # The badge must agree with the rank. A floored row used to show a
    # fit-derived "strong match" next to a rank of 4; say "floored" instead,
    # and list the gates that did it right under the summary.
    if job.get("gated"):
        job["recommendation"] = "floored"
    job["hard_gates"], job["soft_gates"] = _gate_views(analysis)
    # Floored under an older gate rule: rows scored before #78 were floored by
    # ANY gate failure, so until regate.py re-checks them a row can be gated
    # with only soft gates stored. Say so rather than show an unexplained floor.
    job["floor_unexplained"] = bool(job.get("gated")) and not job["hard_gates"]
    job["desirability_explanation"] = str(analysis.get("desirability_explanation") or "")
    pace = analysis.get("pace_signals")
    job["pace_signals"] = [str(p) for p in pace] if isinstance(pace, list) else []
    job["strengths"] = normalized["strengths"]
    job["gaps"] = normalized["gaps"]
    job["age_label"] = _age_label(job.get("posted_at"), job.get("discovered_at"))
    return job


def _with_live_rank(jobs):
    """Overwrite each job's `rank_score` with a freshly-computed value so
    older listings drift down naturally without needing a /admin/rerank pass.
    Platform stats are computed once per ATS per request so a 500-row inbox
    is N+1 queries (one per ATS), not 2N.
    """
    platform_cache = {}
    for job in jobs:
        ats = job.get("ats_platform")
        if ats not in platform_cache:
            platform_cache[ats] = db.get_platform_stats(ats)
        job["rank_score"] = ranking.compute_rank_score(
            job.get("fit_score"),
            job.get("posted_at"),
            platform_cache[ats],
            discovered_at=job.get("discovered_at"),
            desirability_score=job.get("desirability_score"),
            gated=bool(job.get("gated")),
            company=job.get("company"),
        )
    return jobs


# Open rows rendered per inbox page. Every open row is still ranked and sorted
# (so the order is unchanged), but rendering all of them made the page ~16 MB
# and ~3 s at ~4.5k open rows, paid again on every Mark applied / Dismiss
# redirect. ?show=all renders everything.
INBOX_PAGE_SIZE = 200


def _slug(value):
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower()) or "unknown"


def _generate_branch_name(job):
    """Match the existing convention: `companyName-YYYYMMDD`."""
    company = _slug(job.get("company"))
    return f"{company}-{datetime.utcnow().strftime('%Y%m%d')}"


# ---------------------------------------------------------------------------
# Routes — UI
# ---------------------------------------------------------------------------

@app.route("/healthz")
def healthz():
    """Cheap probe target for Kubernetes liveness/readiness.

    Deliberately NOT `/`: the inbox re-ranks every open row per request
    (~0.75s at 1k rows and growing), and behind a single worker any in-flight
    Anthropic scoring call (5-10s) head-of-line blocks the probe — kubelet's
    1s timeout then kills the pod mid-poll (issue #50). This endpoint touches
    the DB trivially and returns immediately."""
    with db.cursor() as conn:
        conn.execute("SELECT 1").fetchone()
    return jsonify({"ok": True})


@app.route("/")
def index():
    status = request.args.get("status", "open")
    # `rank_score` is now computed at read time (see `_with_live_rank`) so
    # there's no point sorting by the stored column in SQL — pull rows in an
    # arbitrary stable order, then sort in Python after recomputing.
    if status == "open":
        jobs = db.list_jobs(statuses=["discovered", "ranked"], order="id DESC")
    elif status == "applied":
        jobs = db.list_jobs(statuses=["applied"], order="applied_at DESC")
    elif status == "closed":
        jobs = db.list_jobs(statuses=["closed"], order="discovered_at DESC")
    else:
        jobs = db.list_jobs(order="id DESC")

    if status in ("open", "all", "applied"):
        # Applied jobs we also live-recompute, so the user sees how stale a
        # waiting application is. Closed rows keep their stored rank — they
        # aren't sort keys for that view anyway.
        jobs = _with_live_rank(jobs)
        if status == "open":
            jobs.sort(
                key=lambda j: (
                    -(j.get("rank_score") if j.get("rank_score") is not None else -1),
                    -(j.get("fit_score") or 0),
                ),
            )

    total_in_view = len(jobs)
    show_all = request.args.get("show") == "all"
    if not show_all:
        jobs = jobs[:INBOX_PAGE_SIZE]

    cleanup_days = int(db.get_setting(CLEANUP_DAYS_KEY) or DEFAULT_CLEANUP_DAYS)
    # Encoded by /admin/cleanup as "age,dead,total" so we can render a
    # one-line summary without needing a session/flash mechanism.
    cleanup_summary = None
    raw = request.args.get("cleanup")
    if raw:
        try:
            age, dead, total = (int(x) for x in raw.split(","))
            cleanup_summary = {"age": age, "dead": dead, "total": total}
        except (ValueError, TypeError):
            pass

    return render_template(
        "index.html",
        jobs=[_decorate(j) for j in jobs],
        counts=db.status_counts(),
        stats=db.platform_stats_summary(),
        filter_status=status,
        cleanup_days=cleanup_days,
        cleanup_summary=cleanup_summary,
        stale_form=request.args.get("stale_form") == "1",
        extension_available=_extension_xpi() is not None,
        total_in_view=total_in_view,
        show_all=show_all,
    )


# ---------------------------------------------------------------------------
# Routes — JSON ingest
# ---------------------------------------------------------------------------

# Postings being scored right now, by identity. The job-store runs as one
# process (gunicorn -w 1, see the Dockerfile), so an in-memory set covers
# every producer.
_scoring_in_flight: set = set()
_scoring_in_flight_lock = threading.Lock()

# At most this many paid scoring calls at once, whoever sends them. gunicorn
# runs 4 threads (Dockerfile); a scoring call holds one for as long as the
# model takes, so without a cap a few slow calls could starve the inbox and
# the health probes. Over the cap: 429, nothing spent, retry later.
SCORING_CONCURRENCY = int(os.environ.get("SCORING_CONCURRENCY", "2"))
_scoring_slots = threading.BoundedSemaphore(max(1, SCORING_CONCURRENCY))


def _scoring_identity(url):
    """Which posting a scoring call is for: its dedupe key. Deliberately
    coarse: for Ashby/Lever/Rippling's truncated keys, two different postings
    can share one and would then wait on each other (409, nothing spent),
    but every URL form of one posting, including partial identifiers such as
    an 8-character ashby_jid, always claims the same thing."""
    return compute_dedupe_key(url)


def _claim_scoring(identity):
    with _scoring_in_flight_lock:
        if identity in _scoring_in_flight:
            return False
        _scoring_in_flight.add(identity)
        return True


@app.teardown_request
def _release_scoring_claim(_exc):
    claim = g.pop("scoring_claim", None)
    if claim is not None:
        with _scoring_in_flight_lock:
            _scoring_in_flight.discard(claim)
    if g.pop("scoring_slot", False):
        _scoring_slots.release()


def _key_conflict_response():
    return jsonify({"error": "this URL's dedupe key belongs to a different "
                             "posting already on the board (or this URL only "
                             "partly identifies it); not scoring it",
                    "scored": False}), 409


# What a strict submission may carry. Anything else (a description, a
# precomputed score, `force`) is refused rather than ignored, so a client that
# thinks its text is being used finds out.
STRICT_FIELDS = frozenset({"url", "strict", "discovered_by"})
MIN_SCORABLE_CHARS = 100


# One ATS fetch at a time across the job-store, so strict submissions never
# hit an ATS host in parallel (Workday's adapter also spaces its calls).
_fetch_lock = threading.Lock()


def _fetched_identity_matches(url, key, listing):
    """Whether the posting the adapter fetched is the one the URL's dedupe key
    names. They can differ when a URL carries two ids (a Greenhouse path id
    and a different gh_jid; an Ashby path UUID and a different ashby_jid):
    storing one posting's text under the other's key would answer later
    lookups of the second with the first's score."""
    fetched = listing.get("identity")
    if fetched is None:
        return True   # the adapter reads the same path the key comes from
    if key.startswith(TRUNCATED_UUID_KEYS):
        return posting_uuid(url, key) == fetched
    return key == fetched


def _minutes(secs):
    mins = max(1, round(secs / 60))
    return f"{mins} minute{'s' if mins != 1 else ''}"


def _fetch_failure(err):
    """What went wrong, short enough for an error message: the HTTP status
    when there is one, else the exception and its (bounded) text."""
    if isinstance(err, urllib.error.HTTPError):
        return f"HTTP {err.code} {err.reason}".strip()
    text = str(err).strip()
    if len(text) > 160:
        text = text[:157] + "..."
    return f"{type(err).__name__}: {text}" if text else type(err).__name__


def _fetch_listing(url):
    """(listing, None) with the posting read from its ATS, or (None, response)
    refusing the submission. Every refusal says scored: false, and fetched
    says whether the ATS was asked (not for a malformed URL or a host the
    job-store is holding off after a rate limit). Only 'gone' or 'not a posting URL' is final
    (422); anything else is 502: the ATS didn't answer usefully this time, so
    try later."""
    def refuse(body, status):
        return None, (jsonify({**body, "scored": False, "fetched": True}), status)
    key = compute_dedupe_key(url)
    limited = None
    try:
        with _fetch_lock:
            try:
                listing = adapters.fetch_posting(url, key)
            except Exception as err:  # noqa: BLE001 - re-raised below
                # Record a refusal before the lock is released, or a waiting
                # submission could ask the same host again first.
                limited = adapters.note_refusal(err, url)
                raise
    except adapters.PostingGone as err:
        return refuse({"error": f"the posting isn't listed any more: {err}", "gone": True}, 422)
    except adapters.NotAPostingURL as err:
        # Raised from the URL's shape, before any request: nothing was
        # fetched, so the MCP server can give back its hourly slot too.
        return None, (jsonify({"error": f"{err}; submit the posting's own page URL",
                               "scored": False, "fetched": False}), 422)
    except adapters.CoolingDown as err:
        # No request was made: this host rate-limited or refused an earlier
        # fetch and the job-store is holding off (fetched: false, so the MCP
        # server gives back its hourly slot too).
        return None, (jsonify({
            "error": f"not asking {err.host} yet: it rate-limited or refused the "
                     f"job-store's last request; try again in about "
                     f"{_minutes(err.retry_after)}",
            "rate_limited": True, "retry_after": err.retry_after,
            "scored": False, "fetched": False}), 502)
    except Exception as err:  # noqa: BLE001 - any fetch failure is "try later"
        if hasattr(err, "close"):
            err.close()   # an HTTPError holds the response's socket
        app.logger.warning("listing fetch failed for %s: %s", url, err)
        if limited:
            host, secs = limited
            what = "rate-limited" if err.code == 429 else "refused"
            return refuse({
                "error": f"{host} {what} the job-store (HTTP {err.code} {err.reason}); "
                         f"it won't be asked again for about {_minutes(secs)}, and "
                         "limits like this can last hours",
                "rate_limited": True, "retry_after": secs}, 502)
        return refuse({"error": "couldn't read the listing from the ATS "
                                f"({_fetch_failure(err)}); try again later"}, 502)
    if not _fetched_identity_matches(url, key, listing):
        return refuse({"error": "this URL names two different postings (its path and "
                                "a query parameter disagree); submit the posting's "
                                "own page URL"}, 422)
    if len(listing.get("description") or "") < MIN_SCORABLE_CHARS:
        return refuse({"error": "the listing has too little text to score"}, 422)
    return listing, None


def _cached_score(url):
    """The stored score for this posting as a POST /jobs/score answer, or
    None if it isn't scored yet. Costs nothing."""
    existing = db.get_job_by_url(url)
    if existing and existing.get("fit_score") is not None:
        cached_analysis = db.parse_analysis(existing.get("analysis_json"))
        stats = db.get_platform_stats(existing.get("ats_platform"))
        live_rank = ranking.compute_rank_score(
            existing["fit_score"], existing.get("posted_at"), stats,
            discovered_at=existing.get("discovered_at"),
            desirability_score=existing.get("desirability_score"),
            gated=bool(existing.get("gated")),
            company=existing.get("company"),
        )
        return jsonify({
            "id": existing["id"],
            "rank_score": live_rank,
            "status": existing.get("status"),
            "fit_score": existing["fit_score"],
            "company": existing.get("company"),
            "title": existing.get("title"),
            "scored_at": existing.get("discovered_at"),
            "analysis": cached_analysis,
            "cached": True,
        }), 200
    return None


@app.route("/jobs/score", methods=["GET", "POST", "OPTIONS"])
def score_job():
    if request.method == "OPTIONS":
        return ("", 204)

    # GET path: read-only lookup used by the toolbar badge to surface the
    # existing score for a URL without provoking another Anthropic call. The
    # plugin's local cache is the fast path; this is the fallback when the
    # cache is cold (different browser, after a clear, post-canonicalization).
    if request.method == "GET":
        raw = (request.args.get("url") or "").strip()
        if not raw:
            return jsonify({"error": "url is required"}), 400
        lookup_url = canonicalize_url(raw)
        existing = db.get_job_by_url(lookup_url)
        if not existing or existing.get("fit_score") is None:
            return jsonify({"error": "not scored"}), 404
        stats = db.get_platform_stats(existing.get("ats_platform"))
        live_rank = ranking.compute_rank_score(
            existing["fit_score"], existing.get("posted_at"), stats,
            discovered_at=existing.get("discovered_at"),
            desirability_score=existing.get("desirability_score"),
            gated=bool(existing.get("gated")),
            company=existing.get("company"),
        )
        return jsonify({
            "id": existing["id"],
            "rank_score": live_rank,
            "status": existing.get("status"),
            "fit_score": existing["fit_score"],
            "company": existing.get("company"),
            "title": existing.get("title"),
            "scored_at": existing.get("discovered_at"),
            "analysis": db.parse_analysis(existing.get("analysis_json")),
        }), 200

    payload = request.get_json(silent=True) or {}
    url = (payload.get("url") or "").strip()
    if not url:
        return jsonify({"error": "url is required"}), 400

    # Manual pastes from the plugin all use a constant URL — make each one
    # unique server-side so we don't overwrite each other.
    if url.startswith("manual-paste"):
        url = f"manual-paste-{datetime.utcnow().strftime('%Y%m%d%H%M%S%f')}"
    else:
        # Normalize so the plugin's browser-tab URL and the poller's API
        # URL converge to one row (no trailing-slash / tracking-param drift).
        url = canonicalize_url(url)

    # Strict submissions (the MCP server sends strict=true) carry only the
    # URL: the job-store reads the listing from the ATS itself, so what gets
    # scored and stored is the real posting, never text the submitter wrote.
    # That also keeps the board's score an independent opinion of the posting.
    strict = bool(payload.get("strict"))
    if strict:
        extra = sorted(set(payload) - STRICT_FIELDS)
        if extra:
            return jsonify({"error": "a strict submission sends only the posting's URL "
                                     "(the job-store reads the listing itself); "
                                     f"unexpected fields: {', '.join(extra)}",
                            "scored": False}), 422

    fit_score = payload.get("fit_score")
    analysis = payload.get("analysis")
    title = payload.get("title")
    # The platform drives per-ATS ranking stats. Producers that don't send it
    # (the MCP server, the plugin) get the one their URL's key implies, so a
    # posting they add first ranks like the poller's would have.
    ats_platform = payload.get("ats_platform") or platform_for_key(compute_dedupe_key(url))
    posted_at = payload.get("posted_at")
    description = payload.get("description")
    company = payload.get("company")
    force = bool(payload.get("force"))

    # Dedupe: if we've already scored this canonical URL, return the existing
    # analysis without spending another Anthropic call. The plugin's local
    # cache used to handle this client-side, but URL canonicalization
    # invalidated old cache entries; this guard catches any pre-existing row
    # for the canonical URL regardless of which surface discovered it first.
    # The Re-score button passes `force: true` to override.
    if fit_score is None and not force:
        cached = _cached_score(url)
        if cached:
            return cached

    # Strict submissions (the MCP server sends strict=true) must come from
    # the listing itself: a URL on another host can carry a real posting's
    # platform key (gh_jid / ashby_jid work on any host), and storing it
    # would make the poller treat the real listing as already seen.
    if strict:
        key = compute_dedupe_key(url)
        # The job-store fetches this URL and stores what comes back under the
        # posting's identity: plain http would let anyone on the path supply
        # the listing.
        try:
            parts = urllib.parse.urlsplit(url)
            host = parts.hostname
        except ValueError:
            return jsonify({"error": "this URL doesn't parse", "scored": False}), 422
        if parts.scheme != "https":
            return jsonify({"error": "submit the posting's https:// URL",
                            "scored": False}), 422
        # A port, user info or upper-case host would give the same posting a
        # second dedupe key (keys keep the netloc as written), so a stored
        # posting would be scored again.
        if not host or parts.netloc != host:
            return jsonify({"error": "submit the posting's URL with a lower-case host "
                                     "and no port or user name", "scored": False}), 422
        # Only a recognised ATS posting: a plain URL would be stored and later
        # fetched by the cleanup liveness sweep from this network, so a
        # strict submitter mustn't be able to choose arbitrary destinations.
        if not is_platform_key(key):
            return jsonify({"error": "only postings on a recognised ATS (Greenhouse, "
                                     "Lever, Ashby, Workday, iCIMS, Rippling, Taleo, "
                                     "LinkedIn) can be submitted; add others through "
                                     "the inbox plugin", "scored": False}), 422
        if not on_ats_host(url, key):
            return jsonify({"error": "submit the posting's own ATS URL (e.g. "
                                     "boards.greenhouse.io/..., jobs.lever.co/...), not "
                                     "a page that embeds it", "scored": False}), 422
        # Ashby/Lever/Rippling keys keep only 8 hex digits: a strict
        # submission must name the full posting UUID, or a partial URL would
        # be stored and later block the full one.
        if key.startswith(TRUNCATED_UUID_KEYS) and not posting_uuid(url, key):
            return jsonify({"error": "this URL doesn't carry the posting's full id "
                                     "(UUID); submit the posting's own page URL",
                            "scored": False}), 422
        # ...and the key must come from that full UUID, written in lower
        # case. Keys keep the UUID's first stanza as written, so an upper-case
        # variant, or a partial ashby_jid next to a full path UUID, would key
        # the same posting differently and it would be paid for twice.
        if key.startswith(TRUNCATED_UUID_KEYS):
            full = posting_uuid(url, key)
            if key != f"{key.split(':', 1)[0]}:{full.split('-')[0]}":
                return jsonify({"error": "submit the posting's URL with its full id "
                                         "(UUID) in lower case and no partial "
                                         "ashby_jid", "scored": False}), 422
        if not adapters.can_fetch(key):
            return jsonify({"error": "the job-store can't read postings from this ATS "
                                     "(Taleo, LinkedIn); add them through the inbox plugin",
                            "scored": False}), 422

    # Never pay to score a posting that can't be stored: if this URL's dedupe
    # key belongs only to a different posting (truncated Ashby/Lever/Rippling
    # keys can collide, and a partial identifier never counts as a match),
    # the upsert would refuse after the paid call.
    if db.key_conflict(url):
        return _key_conflict_response()

    # One score write per posting at a time, across every producer (poller,
    # plugin, overnight agent, MCP), whether the score is computed here or
    # sent precomputed: a second POST for a posting that's mid-write gets a
    # 409 instead of paying again or overwriting. Released in
    # _release_scoring_claim when the request ends, however it ends.
    usage_meta = None
    # A strict submission will score whatever the listing says (checked for
    # length once it's fetched, below).
    will_score = fit_score is None and (strict or (description and len(description) >= 100))
    if will_score or fit_score is not None:
        claim = _scoring_identity(url)
        if not _claim_scoring(claim):
            return jsonify({"error": "this posting is being scored right now; "
                                     "check GET /jobs/score in a minute",
                            "in_flight": True, "scored": False}), 409
        g.scoring_claim = claim
        # Re-check now that we hold the claim: someone may have finished
        # scoring it (don't pay again) or claimed its key with a different
        # posting (don't pay for a row we can't store).
        if will_score and not force:
            cached = _cached_score(url)
            if cached:
                return cached
        if db.key_conflict(url):
            return _key_conflict_response()

    if will_score:
        # Taken before a strict submission's ATS fetch too, so fetches and
        # scoring together never hold more request threads than the cap and
        # the inbox stays responsive. Released in teardown however the
        # request ends.
        if not _scoring_slots.acquire(blocking=False):
            return jsonify({"error": "the job-store is busy scoring other postings; "
                                     "try again in a minute",
                            "busy": True, "scored": False}), 429
        g.scoring_slot = True

    if strict:
        # Under the claim, so two submissions of one posting can't both fetch
        # it. One request to the ATS; nothing is stored if it fails.
        listing, refusal = _fetch_listing(url)
        if refusal:
            return refusal
        description = listing["description"]
        title = listing["title"] or title
        company = listing["company"]
        posted_at = listing["posted_at"]

    if will_score:
        try:
            from anthropic_client import score_job as _score_job
            result = _score_job(
                description=description,
                url=url,
                title=title,
                ats_platform=ats_platform,
            )
            analysis = result["fit"]
            fit_score = analysis.get("candidate_score")
            company = company or analysis.get("job_company_name")
            usage_meta = result["usage"]
        except Exception as err:
            return jsonify({"error": f"scoring failed: {err}"}), 502

    # Desirability ("do I want it") — present only when preferences are
    # configured and the row was scored server-side; None for legacy plugin
    # analyses, which keeps ranking on fit alone.
    desirability_score = analysis.get("desirability_score") if analysis else None
    # Gate verdict (#72): a posting that clearly fails a hard deal-breaker is
    # floored in ranking; the failures themselves (gate + quoted evidence)
    # live in analysis_json for the board to explain the floor. Soft gates
    # (role-family, required-qualification) are recorded but don't floor —
    # see ranking.SOFT_GATE_PATTERN.
    gated = ranking.is_gated(analysis) if analysis else None

    try:
        job_id = db.upsert_job(
            url=url,
            company=company,
            title=title,
            description=description,
            ats_platform=ats_platform,
            posted_at=posted_at,
            discovered_by=payload.get("discovered_by", "plugin"),
            fit_score=fit_score,
            analysis_json=json.dumps(analysis) if analysis else None,
            desirability_score=desirability_score,
            gated=(1 if gated else 0) if gated is not None else None,
        )
    except db.KeyConflict as err:
        # A different posting claimed the key while this one was being scored.
        # `scored` says whether this request paid for a scoring call.
        return jsonify({"error": str(err), "scored": usage_meta is not None}), 409

    rank = ranking.compute_rank_score(
        fit_score, posted_at,
        db.get_platform_stats(ats_platform),
        discovered_at=datetime.utcnow().isoformat(),
        desirability_score=desirability_score,
        gated=bool(gated),
        company=company,
    )
    new_status = "ranked" if fit_score is not None else "discovered"
    # update_rank_score only applies the status to discovered/ranked rows —
    # an applied/closed row keeps its workflow state on re-score (#51). Report
    # the row's actual status, which may therefore differ from new_status.
    # Pinned to this posting (key and, under truncated keys, the full UUID):
    # if cleanup removed the row since the upsert and a different posting took
    # its id, don't rank that one or report its id.
    # The status in the answer is the one this write left on that row
    # (RETURNING), not a later read that could see a different posting.
    actual_status = db.update_rank_score(job_id, rank, status=new_status,
                                         dedupe_key=compute_dedupe_key(url),
                                         posting_url=url)
    if actual_status is None:
        return jsonify({"error": "the posting's row was removed while it was being "
                                 "stored; submit it again",
                        "scored": usage_meta is not None}), 409

    response_body = {
        "id": job_id,
        "rank_score": rank,
        "status": actual_status,
        "fit_score": fit_score,
        "company": company,
        "title": title,
        "analysis": analysis,
    }
    if usage_meta is not None:
        response_body["usage"] = usage_meta
    return jsonify(response_body), 200


@app.route("/resume", methods=["GET"])
def get_resume():
    """Return the on-disk resume contents. Used by the plugin (eventually) to
    bootstrap or refresh its cached copy, and useful for sanity-checking which
    resume file the backend will feed to Anthropic during scoring."""
    try:
        from anthropic_client import read_resume
        return jsonify(read_resume())
    except FileNotFoundError as err:
        return jsonify({"error": str(err)}), 404
    except Exception as err:
        return jsonify({"error": str(err)}), 500


JOBS_LIMIT_MAX = 500
_SINCE_RELATIVE = re.compile(r"^(\d{1,4})([hd])$")


def _parse_since(raw):
    """`since` for GET /jobs: '<N>h' / '<N>d' relative to now, or an ISO date
    or datetime (naive means UTC). Returns a naive UTC datetime, to compare
    with `discovered_at` (SQLite CURRENT_TIMESTAMP, UTC). Raises ValueError."""
    m = _SINCE_RELATIVE.match(raw)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = timedelta(hours=n) if unit == "h" else timedelta(days=n)
        return datetime.now(timezone.utc).replace(tzinfo=None) - delta
    value = datetime.fromisoformat(raw)
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _bad_request(message):
    return jsonify({"error": message}), 400


@app.route("/jobs", methods=["GET"])
def list_jobs_json():
    # Mirror the UI's status filter: "open" is a logical state, not a row
    # value, so expand it to ['discovered', 'ranked'] like the index route
    # does. "all" / unset → no filter.
    status = request.args.get("status")
    if status in (None, "", "all"):
        statuses = None
    elif status == "open":
        statuses = ["discovered", "ranked"]
    else:
        statuses = [status]

    # Optional narrowing (#85). With none of these, the response is exactly
    # what it always was: every matching row, live-ranked, best first.
    gated = None
    raw_gated = request.args.get("gated")
    if raw_gated not in (None, ""):
        if raw_gated not in ("0", "1"):
            return _bad_request("gated must be 0 or 1")
        gated = raw_gated == "1"
    since = None
    raw_since = (request.args.get("since") or "").strip()
    if raw_since:
        try:
            since = _parse_since(raw_since)
        except (ValueError, OverflowError):
            return _bad_request("since must be <N>h, <N>d, or an ISO date/datetime")
    limit = None
    raw_limit = request.args.get("limit")
    if raw_limit not in (None, ""):
        try:
            limit = int(raw_limit)
        except ValueError:
            return _bad_request("limit must be an integer")
        if not 1 <= limit <= JOBS_LIMIT_MAX:
            return _bad_request(f"limit must be between 1 and {JOBS_LIMIT_MAX}")

    # Pull in stable order then re-rank live so consumers see fresh scores.
    jobs = db.list_jobs(statuses=statuses, order="id DESC", gated=gated, since=since)
    jobs = _with_live_rank(jobs)
    jobs.sort(
        key=lambda j: -(j.get("rank_score") if j.get("rank_score") is not None else -1),
    )
    # The limit applies after the live-rank sort, so it keeps the best rows,
    # not the newest ones.
    if limit is not None:
        jobs = jobs[:limit]
    return jsonify([_decorate(j) for j in jobs])


@app.route("/jobs/<int:job_id>", methods=["GET"])
def get_job_json(job_id):
    """One job, live-ranked and decorated like a GET /jobs row, including its
    outcome fields (so API callers can merge an outcome update, #85)."""
    row = db.get_job(job_id) if _valid_id(job_id) else None
    if not row:
        return jsonify({"error": "job not found"}), 404
    return jsonify(_decorate(_with_live_rank([dict(row)])[0]))


@app.route("/jobs/seen", methods=["GET"])
def job_seen():
    """Whether the board already holds a posting for this URL, by dedupe key,
    computed here so clients can't drift from `urls.compute_dedupe_key` (#85).
    Never scores and never calls Anthropic."""
    raw = (request.args.get("url") or "").strip()
    if not raw:
        return _bad_request("url is required")
    canonical = canonicalize_url(raw)
    key = compute_dedupe_key(canonical)
    rows = db.get_jobs_by_dedupe_key(key)
    # Several rows can share a key. Prefer the exact posting (same stored URL,
    # else the same posting UUID); if that still leaves more than one, say so
    # rather than present one id as the match.
    exact = [r for r in rows if r["url"] == canonical]
    same = exact or [r for r in rows if _same_posting_uuid(canonical, r["url"], key)]
    row = same[0] if same else None
    return jsonify({
        "url": canonical,
        "dedupe_key": key,
        "seen": bool(rows),
        "id": row["id"] if row else None,
        # The matched row's stored URL: a caller that later fetches the row
        # by id can confirm it's still this posting (ids can be reused).
        "row_url": row["url"] if row else None,
        "status": row["status"] if row else None,
        "scored": bool(row and row.get("fit_score") is not None),
        # API level, for clients that depend on this release's guarantees
        # (2 = strict submissions that send only a URL and have the job-store
        # read the listing itself, identity-checked writes, scoring claim).
        "api": 2,
        "ambiguous": len(same) > 1,
        "candidates": [r["id"] for r in same] if len(same) > 1 else [],
    })


def _wants_json():
    """True when the caller asked for JSON (the MCP server, scripts) rather
    than the inbox's form-post-and-redirect flow."""
    return request.accept_mimetypes.best == "application/json"


def _api_target(job_id):
    """For JSON callers: (row, pin, None) or (None, None, error).

    `expected_url`, when sent, must name this row's posting: same dedupe key
    and, when both URLs carry one, the same posting UUID. SQLite can hand a
    deleted row's id to a new posting, so a caller that picked an id earlier
    (an agent between listing and acting) sends the posting's URL to be sure
    the write lands on the posting the user chose. The returned pin (the
    checked row's dedupe key and stored url) goes into the write's own WHERE
    clause, so the row can't change between this check and the commit."""
    row = db.get_job(job_id) if _valid_id(job_id) else None
    if not row:
        return None, None, (jsonify({"error": "job not found"}), 404)
    expected = (request.form.get("expected_url") or "").strip()
    pin = None
    if expected:
        key = compute_dedupe_key(canonicalize_url(expected))
        if key != row["dedupe_key"] or not _same_posting_uuid(expected, row["url"], key):
            return None, None, _changed(job_id, row["url"])
        pin = (row["dedupe_key"], row["url"])
    return row, pin, None


SQLITE_MAX_ID = 2**63 - 1


def _valid_id(job_id):
    """Flask's int converter accepts ids SQLite can't bind (OverflowError)."""
    return 0 < job_id <= SQLITE_MAX_ID


def _apply_refusal(row):
    """Why a JSON Apply can't mark this job applied (409), or None. Mirrors
    the inbox, which offers Apply only on open (discovered/ranked) jobs."""
    if row["rejected"]:
        return jsonify({"error": f"job {row['id']} has a recorded rejection; "
                                 "clear it before marking the job applied"}), 409
    if row["status"] == "applied":
        return jsonify({"error": f"job {row['id']} is already marked applied",
                        "status": "applied", "branch": row["branch"],
                        "applied_at": row["applied_at"]}), 409
    if row["status"] not in ("discovered", "ranked"):
        return jsonify({"error": f"job {row['id']} is {row['status']}; only open "
                                 "jobs can be marked applied"}), 409
    return None


def _changed(job_id, url=None):
    return jsonify({"error": f"job {job_id} is a different posting than expected_url, "
                             "or no longer exists", "url": url}), 409


def _done(job_id, status):
    """The JSON result of a committed write."""
    return jsonify({"id": job_id, "status": status})


@app.route("/jobs/<int:job_id>/apply", methods=["POST"])
def apply_job(job_id):
    if _wants_json():
        row, pin, error = _api_target(job_id)
        if error:
            return error
        refusal = _apply_refusal(row)
        if refusal:
            return refusal
        branch = (request.form.get("branch") or "").strip() or _generate_branch_name(dict(row))
        if not db.mark_applied_guarded(job_id, branch, pin):
            # Lost a race since the check above: say which one.
            now = db.get_job(job_id)
            if now and (pin is None or now["url"] == pin[1]):
                refusal = _apply_refusal(now)
                if refusal:
                    return refusal
            return _changed(job_id)
        return _done(job_id, "applied")
    row = db.get_job(job_id)
    if not row:
        abort(404)
    branch = (request.form.get("branch") or "").strip() or _generate_branch_name(dict(row))
    db.mark_applied(job_id, branch)
    db.ensure_outcome(job_id)  # create the outcomes row without wiping one
    return redirect(url_for("index", status="applied"))


@app.route("/jobs/<int:job_id>/dismiss", methods=["POST"])
def dismiss_job(job_id):
    # The browser flow has always redirected even for a missing id; API
    # callers get a real 404 instead of a silent no-op.
    if _wants_json():
        _, pin, error = _api_target(job_id)
        if error:
            return error
        if not db.set_status_guarded(job_id, "closed", pin):
            return _changed(job_id)
        return _done(job_id, "closed")
    db.update_status(job_id, "closed")
    return redirect(url_for("index", status=request.args.get("status", "open")))


_TRUE = {"1", "true", "on", "yes"}
_FALSE = {"0", "false", "off", "no", ""}


@app.route("/jobs/<int:job_id>/outcome", methods=["POST"])
def record_outcome(job_id):
    if _wants_json():
        # API callers patch: only the fields they send change, applied in one
        # statement, so a concurrent update to another field isn't erased.
        _, pin, error = _api_target(job_id)
        if error:
            return error
        fields = {}
        for name in db.OUTCOME_FLAGS:
            if name in request.form:
                raw = request.form[name].strip().lower()
                if raw not in _TRUE | _FALSE:
                    return _bad_request(f"{name} must be 1 or 0")
                fields[name] = raw in _TRUE
        for name in ("callback_at", "notes"):
            if name in request.form:
                fields[name] = request.form[name].strip() or None
        if not fields:
            return _bad_request("send at least one outcome field")
        status = db.patch_outcome(job_id, fields, pin)
        if status is None:
            return _changed(job_id)
        return _done(job_id, status)

    # The inbox form says what it showed (shown_*), so save only the fields
    # the user changed, as a patch. A form left open while an API client
    # recorded something (a rejection, say) then can't write the stale value
    # back over it.
    if request.form.get("shown"):
        fields = {}
        for name in db.OUTCOME_FLAGS:
            now = bool(request.form.get(name))
            if now != (request.form.get(f"shown_{name}") == "1"):
                fields[name] = now
        notes = (request.form.get("notes") or "").strip()
        if notes != (request.form.get("shown_notes") or "").strip():
            fields["notes"] = notes
        if fields:
            db.patch_outcome(job_id, fields)
        return redirect(url_for("index", status="applied"))

    # No shown_*: the page was rendered by a job-store from before this
    # release. Replacing every field from it could erase what an API client
    # recorded since (a rejection, notes), so ask for a reload instead.
    return redirect(url_for("index", status="applied", stale_form=1))


CLEANUP_DAYS_KEY = "cleanup_days_threshold"
DEFAULT_CLEANUP_DAYS = 35

# Reasonable parallelism for the URL-liveness sweep. Most ATSes respond within
# a second; 10 in flight keeps the cleanup snappy without hammering any one
# host (each posting is on a distinct domain/board in practice).
LIVENESS_WORKERS = 10
LIVENESS_TIMEOUT = 8


def is_url_dead(url):
    """Return True only when the URL clearly resolves to a removed posting.
    Network errors, timeouts, and other non-success statuses return False —
    we'd rather keep a live job around as 'maybe alive' than delete on noise."""
    import urllib.error
    import urllib.parse
    import urllib.request
    if not url or url.startswith("manual-paste"):
        return False
    if adapters.cooling_down(url):
        return False  # the host refused us lately: don't ask, keep the posting
    # SPA ATSes serve HTTP 200 shells for removed (even nonexistent) postings,
    # so a status check on the public page can never find them dead (#65).
    # Ask the platform's JSON API instead; None (undeterminable) stays alive.
    from adapters import ashby as _ashby, workday as _workday
    if _workday.HOST_RE.search(url):
        return _workday.posting_dead(url) is True
    if "jobs.ashbyhq.com" in url:
        return _ashby.posting_dead(url) is True
    # Stored URLs can come from producers we don't fully control (a strict MCP
    # submission is held to recognised ATS hosts, but nothing else is), and
    # this probe runs from the job-store's own network. So only probe plain
    # http(s) on the default port, and don't follow redirects: a 3xx means
    # "something is there", which is all this needs to know.
    try:
        parsed = urllib.parse.urlparse(url)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname or port not in (None, 80, 443):
        return False

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    headers = {"User-Agent": "Mozilla/5.0 (compatible; job-store-cleanup/0.1)"}
    # Try HEAD first; many servers reject HEAD (405) so fall back to GET.
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(url, method=method, headers=headers)
            with opener.open(req, timeout=LIVENESS_TIMEOUT):
                return False
        except urllib.error.HTTPError as err:
            err.close()
            if err.code in (404, 410):
                return True
            if err.code == 405 and method == "HEAD":
                continue
            return False   # includes an unfollowed 3xx: something answered
        except Exception:
            return False
    return False


def _parse_discovered_at(value):
    """Best-effort parse of `jobs.discovered_at` (SQLite stores as TEXT)."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace(" ", "T"))
    except ValueError:
        return None


@app.route("/admin/cleanup", methods=["POST"])
def cleanup_stale():
    # Days threshold — form override if provided, otherwise the saved setting,
    # otherwise the default. Persist whatever was used so the input keeps the
    # last value next time the user opens the inbox.
    raw_days = (request.form.get("days") or "").strip()
    if raw_days:
        try:
            days = max(1, min(365, int(raw_days)))
        except ValueError:
            days = int(db.get_setting(CLEANUP_DAYS_KEY) or DEFAULT_CLEANUP_DAYS)
    else:
        days = int(db.get_setting(CLEANUP_DAYS_KEY) or DEFAULT_CLEANUP_DAYS)
    db.set_setting(CLEANUP_DAYS_KEY, days)

    cutoff = datetime.utcnow() - timedelta(days=days)
    candidates = db.list_cleanup_candidates()

    age_stale_ids = []
    liveness_targets = []
    for row in candidates:
        discovered = _parse_discovered_at(row.get("discovered_at"))
        if discovered and discovered < cutoff:
            age_stale_ids.append(row["id"])
        else:
            liveness_targets.append(row)

    # Liveness sweep in parallel — bounded by LIVENESS_WORKERS so we don't
    # spawn a thread per candidate on a 500-row DB.
    dead_ids = []
    if liveness_targets:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=LIVENESS_WORKERS) as pool:
            futures = {pool.submit(is_url_dead, r["url"]): r["id"] for r in liveness_targets}
            for fut, jid in futures.items():
                try:
                    if fut.result():
                        dead_ids.append(jid)
                except Exception:
                    pass

    # Delete the swept rows themselves (id + url + discovered_at), re-checking
    # eligibility at delete time: the sweep above can take a while, and an id
    # can be reused for a new posting in the meantime.
    by_id = {r["id"]: r for r in candidates}
    to_delete = [by_id[i] for i in set(age_stale_ids) | set(dead_ids)]
    deleted = db.delete_cleanup_candidates(to_delete)

    return redirect(url_for(
        "index",
        status=request.form.get("status", "open"),
        cleanup=f"{len(age_stale_ids)},{len(dead_ids)},{deleted}",
    ))


@app.route("/admin/rerank", methods=["POST"])
def rerank_all():
    """Recompute rank_score for every job. Cheap; safe to run any time.
    Mostly cosmetic now that the inbox reads rank live, but useful for any
    external SQL consumer that queries `rank_score` directly."""
    for job in db.all_jobs_for_rerank():
        rank = ranking.compute_rank_score(
            job["fit_score"], job["posted_at"],
            db.get_platform_stats(job["ats_platform"]),
            discovered_at=job.get("discovered_at"),
            desirability_score=job.get("desirability_score"),
            gated=bool(job.get("gated")),
            company=job.get("company"),
        )
        # Pinned to the snapshot's key and URL: if cleanup removed the row and
        # a new posting took its id meanwhile, leave the newcomer's rank alone.
        db.update_rank_score(job["id"], rank, dedupe_key=job["dedupe_key"],
                             url=job["url"])
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# Routes — targeted companies (config for the discovery bot)
# ---------------------------------------------------------------------------

def _decorate_target(target):
    """Add derived fields the template needs."""
    target = db.parse_company_target(target)
    target["last_polled_label"] = _age_label(None, target.get("last_polled_at"))
    return target


def _infer_name_from_identifier(careers_url, ats_platform, identifier):
    """Best-effort default name when the user doesn't provide one."""
    if not identifier:
        # Fall back to the URL's hostname
        m = re.search(r"https?://([^/]+)", careers_url)
        return (m.group(1) if m else "Unnamed").split(".")[0].capitalize()
    for key in ("board", "company", "org", "slug"):
        if identifier.get(key):
            return identifier[key].replace("-", " ").replace("_", " ").title()
    if identifier.get("tenant"):
        # iCIMS tenants are companies wearing hosting furniture: the slug is
        # 'careers-healthedge' / 'jobs-<co>' — the company is what's left
        # after the prefix, not the whole tenant string.
        name = re.sub(r"^(careers|career|jobs|recruiting|talent|apply)-", "",
                      identifier["tenant"])
        return name.replace("-", " ").title()
    if ats_platform == "workday" and identifier.get("host"):
        return identifier["host"].split(".")[0].capitalize()
    return "Unnamed"


def _render_companies(add_error=None, add_url="", add_name="", status=200):
    targets = [_decorate_target(t) for t in db.list_company_targets()]
    return (
        render_template(
            "companies.html",
            targets=targets,
            add_error=add_error,
            add_url=add_url,
            add_name=add_name,
        ),
        status,
    )


SUPPORTED_ATSES = ("Greenhouse", "Ashby", "iCIMS", "Lever", "Rippling", "Workday")


@app.route("/companies", methods=["GET"])
def companies_index():
    return _render_companies()


@app.route("/companies", methods=["POST"])
def create_company():
    careers_url = (request.form.get("careers_url") or "").strip()
    name = (request.form.get("name") or "").strip()
    # XHR callers (the plugin's watch button) send Accept: application/json and
    # get structured results instead of rendered HTML pages — clicking Watch on
    # an already-watched company must not surface "<!DOCTYPE html>..." (#57).
    wants_json = "application/json" in (request.headers.get("Accept") or "")

    def _fail(msg, status):
        if wants_json:
            return jsonify({"ok": False, "error": msg}), status
        return _render_companies(add_error=msg, add_url=careers_url,
                                 add_name=name, status=status)

    if not careers_url:
        return _fail("Careers URL is required.", 400)

    ats_platform, identifier = detect_ats(careers_url)

    # If the URL itself doesn't match a known ATS, try two probes:
    #
    # 1. Greenhouse custom domain (issue #43): boards served on a vanity host
    #    (jobs.elastic.co) expose no greenhouse.io reference in the page at
    #    all — the only signal is the gh_jid query param. Guess board tokens
    #    from the domain and verify against the public board API; a verified
    #    hit resolves to the canonical boards.greenhouse.io URL. Tried first
    #    because it's cheap (≤2 API calls, no page fetch) and unambiguous.
    # 2. Embedded ATS: fetch the page and look for a standard embed script
    #    (company.com/careers wrapping a Greenhouse/Ashby/Lever board).
    if ats_platform == "other":
        from adapters import greenhouse as _greenhouse
        board = _greenhouse.resolve_board_from_url(careers_url)
        if board is not None:
            ats_platform = "greenhouse"
            identifier = {"board": board}
            careers_url = f"https://boards.greenhouse.io/{board}"
        else:
            probe = probe_embedded_ats(careers_url)
            if probe is not None:
                resolved_url, _ = probe
                ats_platform, identifier = detect_ats(resolved_url)
                careers_url = resolved_url  # store the canonical URL

    if ats_platform == "other":
        supported = ", ".join(SUPPORTED_ATSES)
        return _fail((
                f"{careers_url} isn't on a supported ATS and doesn't embed one. "
                f"The poller only knows how to talk to {supported}. "
                f"Try a direct job-board URL — e.g., "
                f"https://boards.greenhouse.io/<board>, "
                f"https://jobs.ashbyhq.com/<org>, "
                f"https://jobs.lever.co/<company>, or "
                f"https://<tenant>.<region>.myworkdayjobs.com/<lang>/<site> — "
                f"or, for a Greenhouse board on a custom domain, a posting link "
                f"that carries gh_jid."
            ), 400)

    # Greenhouse: verify the board token against the public API before saving —
    # a mis-parsed token would create a target that 404s on every poll (#52,
    # same class as the June Workday incident). Cheap board-meta GET; also
    # yields the proper company name for the name default.
    if ats_platform == "greenhouse":
        from adapters import greenhouse as _gh
        board_name = _gh.verify_board_exists((identifier or {}).get("board"))
        if board_name is None:
            return _fail((
                    f"Couldn't verify Greenhouse board "
                    f"{(identifier or {}).get('board')!r} from {careers_url} "
                    f"against the public board API. Paste the board URL "
                    f"(https://boards.greenhouse.io/<board>) or a posting link."
                ), 422)
        if not name and board_name:
            name = board_name

    # iCIMS: tenants vary — some serve the crawlable classic-iframe path, some
    # bot-shell everything. Probe the listing at create time so only workable
    # tenants become targets (#29); the rest fail closed with a clear error.
    if ats_platform == "icims":
        from adapters import icims as _icims
        tenant = (identifier or {}).get("tenant")
        if not _icims.verify_tenant(tenant):
            return _fail((
                    f"Couldn't crawl iCIMS tenant {tenant!r} — this tenant "
                    f"doesn't serve the classic listing path the poller needs "
                    f"(some iCIMS customers bot-guard all requests). This "
                    f"company can't be watched; individual postings can still "
                    f"be scored via the browser plugin."
                ), 422)
        careers_url = f"https://{tenant}.icims.com/jobs/search?ss=1"

    # Rippling: verify the board slug on the public API before saving; store
    # the canonical board URL rather than a pasted job-detail link (#22).
    if ats_platform == "rippling":
        from adapters import rippling as _rippling
        slug = (identifier or {}).get("slug")
        if not _rippling.verify_board(slug):
            return _fail((
                    f"Couldn't verify Rippling board {slug!r} from {careers_url} "
                    f"against the public board API. Paste the board URL "
                    f"(https://ats.rippling.com/<slug>/jobs) or a posting link."
                ), 422)
        careers_url = f"https://ats.rippling.com/{slug}/jobs"

    # Workday: verify the parsed identifier against the live CXS API before
    # saving. A pasted job-detail URL like …/<site>/job would otherwise be
    # misparsed (site='job') and 404 on every poll — exactly the broken
    # duplicate target behind the June poller retry storm.
    if ats_platform == "workday":
        from adapters import workday as _workday
        resolved = _workday.resolve_identifier(careers_url)
        if resolved is None:
            return _fail((
                    f"Couldn't resolve a live Workday career site from "
                    f"{careers_url}. Paste the careers-page URL, e.g. "
                    f"https://<tenant>.<shard>.myworkdayjobs.com/<lang>/<site>."
                ), 422)
        identifier = resolved
        # Store the canonical careers URL for the verified site, not the pasted
        # deep link — keeps the row readable and collapses obvious duplicates.
        segs = [resolved.get("lang"), resolved["site"]]
        careers_url = f"https://{resolved['host']}/" + "/".join(s for s in segs if s)

    if not name:
        name = _infer_name_from_identifier(careers_url, ats_platform, identifier)
    try:
        db.create_company_target(
            name=name,
            careers_url=careers_url,
            ats_platform=ats_platform,
            ats_identifier=identifier,
        )
    except Exception as err:
        # Most likely a UNIQUE constraint violation on careers_url — for JSON
        # callers that's a benign "already watching", not an error.
        if wants_json and "unique" in str(err).lower():
            return jsonify({"ok": True, "existing": True,
                            "careers_url": careers_url}), 200
        return _fail(f"Could not add company: {err}", 400)
    if wants_json:
        return jsonify({"ok": True, "name": name, "careers_url": careers_url}), 200
    return redirect(url_for("companies_index"))


@app.route("/companies/<int:target_id>", methods=["POST"])
def update_company(target_id):
    if not db.get_company_target(target_id):
        abort(404)
    name = (request.form.get("name") or "").strip() or None
    deny_text = request.form.get("deny_list", "")
    deny_list = [line.strip() for line in deny_text.splitlines() if line.strip()]
    db.update_company_target(target_id, name=name, deny_list=deny_list)
    return redirect(url_for("companies_index"))


@app.route("/companies/<int:target_id>/delete", methods=["POST"])
def delete_company(target_id):
    db.delete_company_target(target_id)
    return redirect(url_for("companies_index"))


@app.route("/companies.json", methods=["GET"])
def companies_json():
    """Bot reads this to know which companies to poll and how to filter."""
    return jsonify([_decorate_target(t) for t in db.list_company_targets()])


@app.route("/companies/<int:target_id>/polled", methods=["POST"])
def mark_company_polled(target_id):
    """Poller stamps last_polled after a run (replaces its old direct DB write).
    The server owns the timestamp so there's a single clock."""
    if not db.get_company_target(target_id):
        abort(404)
    data = request.get_json(silent=True) or {}
    db.update_company_target(
        target_id,
        last_polled_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        last_polled_count=data.get("last_polled_count"),
    )
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Poller-facing read/config endpoints. These let the poller run as a pure HTTP
# client (no jobs.db access), so it can run as an out-of-cluster CronJob.
# ---------------------------------------------------------------------------

# Location allow/deny lists persisted in the settings table. The poller holds
# the defaults applied when these are unset.
LOCATION_ALLOWLIST_KEY = "location_allowlist"
LOCATION_DENYLIST_KEY = "location_denylist"


@app.route("/jobs/urls", methods=["GET"])
def jobs_urls():
    """Stored job URLs and dedupe keys for the poller. Keys are the seen-set
    for skip-when-seen (#71); urls remain for older poller builds."""
    return jsonify({"urls": db.all_job_urls(),
                    "dedupe_keys": db.all_job_dedupe_keys()})


@app.route("/settings/locations", methods=["GET"])
def get_location_settings():
    """Raw stored allow/deny CSV strings (null when unset; poller applies its
    own defaults)."""
    return jsonify({
        "allowlist": db.get_setting(LOCATION_ALLOWLIST_KEY),
        "denylist": db.get_setting(LOCATION_DENYLIST_KEY),
    })


@app.route("/settings/locations", methods=["POST"])
def set_location_settings():
    """Persist allow/deny CSV strings. Sets only the keys present in the body."""
    data = request.get_json(silent=True) or {}
    if "allowlist" in data:
        db.set_setting(LOCATION_ALLOWLIST_KEY, data["allowlist"])
    if "denylist" in data:
        db.set_setting(LOCATION_DENYLIST_KEY, data["denylist"])
    return jsonify({
        "allowlist": db.get_setting(LOCATION_ALLOWLIST_KEY),
        "denylist": db.get_setting(LOCATION_DENYLIST_KEY),
    })


# ---------------------------------------------------------------------------
# Firefox extension distribution — install from the inbox instead of
# about:debugging. The signed (unlisted) .xpi is a CI build artifact
# (web-ext sign); drop it in EXTENSION_DIST_DIR and the inbox shows an install
# link. Defaults to the plugin's dist/ for local dev; in the container image
# (which doesn't ship firefox-plugin/) set EXTENSION_DIST_DIR to a mounted path.
# ---------------------------------------------------------------------------

_PLUGIN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "firefox-plugin")
EXTENSION_DIST_DIR = os.environ.get("EXTENSION_DIST_DIR") or os.path.join(_PLUGIN_DIR, "dist")


def _extension_xpi():
    """Newest .xpi in the dist dir, or None when none is present."""
    xpis = sorted(glob.glob(os.path.join(EXTENSION_DIST_DIR, "*.xpi")),
                  key=os.path.getmtime)
    return xpis[-1] if xpis else None


def _xpi_manifest(xpi_path):
    """version + gecko id read from inside the served .xpi. Works in the
    container, which doesn't ship firefox-plugin/manifest.json, and is always
    consistent with whatever .xpi is actually served."""
    try:
        with zipfile.ZipFile(xpi_path) as z:
            return json.loads(z.read("manifest.json"))
    except Exception:
        return {}


@app.route("/extension")
def extension_download():
    """Serve the signed .xpi. A plain link to this triggers Firefox's install
    prompt (the served content type is what matters; no JS install API)."""
    xpi = _extension_xpi()
    if not xpi:
        abort(404, "Firefox extension not published yet — see firefox-plugin/README.md.")
    return send_file(xpi, mimetype="application/x-xpinstall",
                     as_attachment=False, download_name=os.path.basename(xpi))


@app.route("/extension/updates.json")
def extension_updates():
    """Firefox self-hosted update manifest, built from the served .xpi. Firefox
    consults it only when the installed xpi's manifest sets gecko.update_url to
    this endpoint (injected at sign time via EXTENSION_UPDATE_URL — see
    firefox-plugin/README.md). update_hash lets Firefox verify the download."""
    xpi = _extension_xpi()
    if not xpi:
        abort(404)
    manifest = _xpi_manifest(xpi)
    version = manifest.get("version")
    gecko_id = (manifest.get("browser_specific_settings", {})
                .get("gecko", {}).get("id"))
    if not (version and gecko_id):
        abort(404)
    with open(xpi, "rb") as f:
        sha = hashlib.sha256(f.read()).hexdigest()
    base = request.host_url.rstrip("/")
    return jsonify({"addons": {gecko_id: {"updates": [
        {"version": version,
         "update_link": f"{base}/extension",
         "update_hash": f"sha256:{sha}"},
    ]}}})


# ---------------------------------------------------------------------------
# CORS — allow the Firefox plugin (moz-extension://...) to POST.
# ---------------------------------------------------------------------------

@app.after_request
def cors(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
