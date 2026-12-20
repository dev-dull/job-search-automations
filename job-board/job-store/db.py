"""SQLite schema and query helpers for the job store."""

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path


# Default keeps the DB next to the code so local dev (`flask run`) is unchanged.
# Set JOBS_DB_PATH to relocate it — e.g. the container points it at a writable
# mounted volume (/data/jobs.db) so state survives pod restarts and the rest of
# the root filesystem can stay read-only. WAL/SHM siblings land in the same dir.
DB_PATH = Path(os.environ.get("JOBS_DB_PATH") or (Path(__file__).parent / "jobs.db"))

# Canonical ats_platform labels. Different ingestion eras wrote different
# spellings for the same ATS ('ashbyhq' from early plugin builds vs 'ashby'
# from the poller), which splits per-platform ranking stats and breaks
# platform-keyed logic (#67). Normalized on every write and migrated once.
_PLATFORM_ALIASES = {
    "ashbyhq": "ashby",
}


def normalize_platform(ats_platform):
    if not ats_platform:
        return ats_platform
    p = ats_platform.strip().lower()
    return _PLATFORM_ALIASES.get(p, p)


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    company TEXT,
    title TEXT,
    description TEXT,
    ats_platform TEXT,
    posted_at DATE,
    discovered_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    discovered_by TEXT,
    status TEXT NOT NULL DEFAULT 'discovered',
    fit_score REAL,
    desirability_score REAL,
    gated INTEGER NOT NULL DEFAULT 0,
    analysis_json TEXT,
    rank_score REAL,
    applied_at TIMESTAMP,
    branch TEXT,
    dedupe_key TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_rank ON jobs(rank_score DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_ats ON jobs(ats_platform);
-- idx_jobs_dedupe_key is created after the migration step in init_db so it
-- exists for both fresh DBs (column came in via CREATE TABLE) and migrated
-- DBs (column added by ALTER TABLE).

CREATE TABLE IF NOT EXISTS outcomes (
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    referral INTEGER NOT NULL DEFAULT 0,
    callback INTEGER NOT NULL DEFAULT 0,
    callback_at DATE,
    ghosted INTEGER NOT NULL DEFAULT 0,
    rejected INTEGER NOT NULL DEFAULT 0,
    offer INTEGER NOT NULL DEFAULT 0,
    notes TEXT,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS company_targets (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    careers_url TEXT NOT NULL UNIQUE,
    ats_platform TEXT,
    ats_identifier TEXT,
    deny_list TEXT NOT NULL DEFAULT '[]',
    last_polled_at TIMESTAMP,
    last_polled_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


# An outcomes row that records something the user (or an API client acting
# for them) entered. Rows like this are never deleted by cleanup or by the
# startup duplicate merge.
_OUTCOME_HAS_DATA = """(o.callback != 0 OR o.offer != 0 OR o.referral != 0
    OR o.rejected != 0 OR o.ghosted != 0
    OR COALESCE(o.notes, '') != '' OR o.callback_at IS NOT NULL)"""


def get_conn():
    # WAL allows one writer at a time; the web app, poller-driven scoring, and
    # rescore.py can all hold it. The default 5s busy timeout let a long poller
    # write kill a rescore run mid-flight ("database is locked") — wait out
    # contention instead.
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    conn = get_conn()
    conn.executescript(SCHEMA)
    # Migration: older DBs were created before `dedupe_key` existed. Add the
    # column + index if missing, then backfill from existing URLs.
    existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    if "dedupe_key" not in existing_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN dedupe_key TEXT")
    # desirability_score (the "do I want it" axis) was added after fit_score.
    if "desirability_score" not in existing_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN desirability_score REAL")
    # gated (#72): the posting failed a hard deal-breaker; floors the rank.
    if "gated" not in existing_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN gated INTEGER NOT NULL DEFAULT 0")
    # Either path (fresh DB or migrated DB) reaches here with the column
    # in place; create the index unconditionally.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_dedupe_key ON jobs(dedupe_key)")
    # outcomes.rejected was added after the original schema. Older DBs need
    # the column added explicitly.
    existing_outcome_cols = {r["name"] for r in conn.execute("PRAGMA table_info(outcomes)").fetchall()}
    if "rejected" not in existing_outcome_cols:
        conn.execute("ALTER TABLE outcomes ADD COLUMN rejected INTEGER NOT NULL DEFAULT 0")
    # Normalize drifted ats_platform labels everywhere (#67) — early plugin
    # builds wrote 'ashbyhq' where the poller writes 'ashby', splitting
    # per-platform ranking stats across two labels.
    for alias, canonical in _PLATFORM_ALIASES.items():
        conn.execute("UPDATE jobs SET ats_platform = ? WHERE ats_platform = ?",
                     (canonical, alias))
        conn.execute("UPDATE company_targets SET ats_platform = ? WHERE ats_platform = ?",
                     (canonical, alias))

    # Re-key EVERY row whose dedupe_key doesn't match the current format (#66).
    # dedupe_key is derived data and its format has changed over time (plain
    # canonical URLs -> platform-prefixed keys); the old NULL-only backfill
    # left stale-format keys in place, so a re-encountered posting missed the
    # dedupe lookup and resurrected as a fresh row — bypassing the #51
    # dismissed/applied protection. Idempotent and cheap at this table size.
    from urls import compute_dedupe_key
    for r in conn.execute("SELECT id, url, dedupe_key FROM jobs").fetchall():
        key = compute_dedupe_key(r["url"])
        if key != r["dedupe_key"]:
            conn.execute("UPDATE jobs SET dedupe_key = ? WHERE id = ?", (key, r["id"]))

    # Merge rows the re-key just made collide (the resurrection duplicates).
    # Keep the row carrying the user's data (applied/closed status, or any
    # recorded outcome such as a callback date an API client set on an open
    # row), else the oldest; drop the rest. If MULTIPLE rows carry user data,
    # leave them alone rather than destroy any of it.
    dupes = conn.execute(
        "SELECT dedupe_key FROM jobs WHERE dedupe_key IS NOT NULL "
        "GROUP BY dedupe_key HAVING COUNT(*) > 1"
    ).fetchall()
    for d in dupes:
        rows = conn.execute(
            f"""SELECT j.id, j.status, EXISTS (SELECT 1 FROM outcomes o
                    WHERE o.job_id = j.id AND {_OUTCOME_HAS_DATA}) AS has_outcome
                FROM jobs j WHERE j.dedupe_key = ? ORDER BY j.id""",
            (d["dedupe_key"],),
        ).fetchall()
        with_state = [r for r in rows
                      if r["status"] in ("applied", "closed") or r["has_outcome"]]
        if len(with_state) > 1:
            continue
        keep = (with_state[0] if with_state else rows[0])["id"]
        conn.execute("DELETE FROM jobs WHERE dedupe_key = ? AND id != ?",
                     (d["dedupe_key"], keep))

    # Flush the migration writes first: journal_mode can't change inside the
    # implicit transaction the UPDATEs above open.
    conn.commit()
    conn.execute("PRAGMA journal_mode = WAL")
    conn.commit()
    conn.close()


@contextmanager
def cursor():
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

def upsert_job(*, url, company, title, description, ats_platform, posted_at,
               discovered_by, fit_score, analysis_json, desirability_score=None,
               gated=None):
    """
    Insert if the posting (by dedupe_key) is new; otherwise update fit/analysis
    fields without clobbering applied/branch/status. Returns the row id.

    Lookups go through `dedupe_key` rather than `url` so that two URLs pointing
    at the same Greenhouse posting (embed wrapper vs. boards-api host) merge
    into a single row.
    """
    from urls import compute_dedupe_key
    dk = compute_dedupe_key(url)
    ats_platform = normalize_platform(ats_platform)
    with cursor() as conn:
        # Take the write lock before looking: the row found below must still
        # be the row written to (cleanup could otherwise delete it in between
        # and a new posting take its reusable id).
        conn.execute("BEGIN IMMEDIATE")
        existing = _match_row(conn, url, dk)
        if existing is _CONFLICT:
            raise KeyConflict(
                f"{url} shares dedupe key {dk} with a different posting; not "
                "merging it into that row")
        if existing:
            conn.execute(
                """
                UPDATE jobs SET
                    company = COALESCE(?, company),
                    title = COALESCE(?, title),
                    description = COALESCE(?, description),
                    ats_platform = COALESCE(?, ats_platform),
                    posted_at = COALESCE(?, posted_at),
                    discovered_by = COALESCE(?, discovered_by),
                    fit_score = COALESCE(?, fit_score),
                    desirability_score = COALESCE(?, desirability_score),
                    gated = COALESCE(?, gated),
                    analysis_json = COALESCE(?, analysis_json),
                    dedupe_key = COALESCE(dedupe_key, ?)
                WHERE id = ?
                """,
                (company, title, description, ats_platform, posted_at,
                 discovered_by, fit_score, desirability_score, gated,
                 analysis_json, dk, existing["id"]),
            )
            return existing["id"]
        cur = conn.execute(
            """
            INSERT INTO jobs (url, company, title, description, ats_platform,
                              posted_at, discovered_by, fit_score,
                              desirability_score, gated, analysis_json,
                              status, dedupe_key)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', ?)
            """,
            (url, company, title, description, ats_platform, posted_at,
             discovered_by, fit_score, desirability_score, gated or 0,
             analysis_json, dk),
        )
        return cur.lastrowid


def get_job(job_id):
    with cursor() as conn:
        return conn.execute(
            """
            SELECT j.*, o.referral, o.callback, o.callback_at, o.ghosted, o.rejected, o.offer, o.notes
            FROM jobs j
            LEFT JOIN outcomes o ON o.job_id = j.id
            WHERE j.id = ?
            """,
            (job_id,),
        ).fetchone()


class KeyConflict(Exception):
    """The URL's dedupe key belongs only to a different posting."""


_CONFLICT = object()


def _match_row(conn, url, dk):
    """The row for this posting, by identity rather than key alone:

    1. a row with exactly this URL;
    2. else a row with the same dedupe key that is the same posting
       (urls.same_posting: for Ashby/Lever/Rippling's truncated keys the
       posting UUIDs must match);
    3. else None if no row has the key, or _CONFLICT if rows have the key
       but every one of them is a different posting.

    Ordered by id, so the result is stable. Same posting served from
    different hosts (embed wrapper vs. Greenhouse-direct) still lands on one
    row; two postings that merely share a truncated key never do."""
    from urls import same_posting
    row = conn.execute("SELECT * FROM jobs WHERE url = ? ORDER BY id LIMIT 1",
                       (url,)).fetchone()
    if row:
        return row
    rows = conn.execute("SELECT * FROM jobs WHERE dedupe_key = ? ORDER BY id",
                        (dk,)).fetchall()
    for r in rows:
        if same_posting(url, r["url"], dk):
            return r
    return _CONFLICT if rows else None


def key_conflict(url):
    """True if `url`'s dedupe key is held only by different postings."""
    from urls import compute_dedupe_key
    with cursor() as conn:
        return _match_row(conn, url, compute_dedupe_key(url)) is _CONFLICT


def get_job_by_url(url):
    """The row for this posting (see _match_row), or None, including when the
    key belongs only to a different posting."""
    from urls import compute_dedupe_key
    dk = compute_dedupe_key(url)
    with cursor() as conn:
        row = _match_row(conn, url, dk)
        return dict(row) if row and row is not _CONFLICT else None


def list_jobs(*, statuses=None, order="rank_score DESC NULLS LAST",
              gated=None, since=None):
    """Rows joined with their outcome. Optional filters: `statuses` (list),
    `gated` (bool), and `since` (a UTC datetime; rows discovered at or after
    it). `discovered_at` is SQLite's CURRENT_TIMESTAMP text, UTC
    'YYYY-MM-DD HH:MM:SS', so a same-format string compares correctly."""
    sql = """
        SELECT j.*, o.referral, o.callback, o.callback_at, o.ghosted, o.rejected, o.offer, o.notes
        FROM jobs j
        LEFT JOIN outcomes o ON o.job_id = j.id
    """
    where, params = [], []
    if statuses:
        placeholders = ",".join(["?"] * len(statuses))
        where.append(f"j.status IN ({placeholders})")
        params.extend(statuses)
    if gated is not None:
        where.append("COALESCE(j.gated, 0) = ?")
        params.append(1 if gated else 0)
    if since is not None:
        where.append("j.discovered_at >= ?")
        # isoformat keeps fractional seconds and 4-digit years; for whole
        # seconds it's the same text as SQLite's CURRENT_TIMESTAMP.
        params.append(since.isoformat(sep=" "))
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY {order}"
    with cursor() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_jobs_by_dedupe_key(key):
    """Every row with this dedupe key, lowest id first. Usually one; more when
    startup kept several rows that each carry user data, or when two postings
    share a truncated Ashby/Lever/Rippling key."""
    if not key:
        return []
    with cursor() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, url, status, fit_score FROM jobs WHERE dedupe_key = ? "
            "ORDER BY id", (key,)).fetchall()]


def update_status(job_id, status):
    with cursor() as conn:
        conn.execute("UPDATE jobs SET status = ? WHERE id = ?", (status, job_id))


def update_rank_score(job_id, rank_score, status=None, dedupe_key=None, url=None,
                      posting_url=None):
    """Update rank (and optionally status). The status write only applies to
    rows still in the discovery pipeline (discovered/ranked): a re-score of a
    job the user already acted on must never demote `applied` back to `ranked`
    or resurrect a dismissed `closed` row (issue #51) — those transitions
    belong to the apply/dismiss/outcome routes, not the scorer.

    With `dedupe_key`, the write applies only if the row still has that key:
    a rank computed for a posting must not land on a different posting that
    took over its id after cleanup removed it. With `posting_url`, the row must
    also still be that same posting (same key and, for truncated
    Ashby/Lever/Rippling keys, the same full posting UUID), checked and
    written in one transaction: a key match alone can't tell two postings
    under a truncated key apart. Returns the row's status after the write
    (truthy), or None if no row was updated."""
    from urls import compute_dedupe_key, same_posting
    pin, pin_args = "", []
    if dedupe_key is not None:
        pin, pin_args = pin + " AND dedupe_key = ?", pin_args + [dedupe_key]
    if url is not None:
        pin, pin_args = pin + " AND url = ?", pin_args + [url]
    with cursor() as conn:
        if posting_url is not None:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT url, dedupe_key FROM jobs WHERE id = ?",
                               (job_id,)).fetchone()
            key = compute_dedupe_key(posting_url)
            if (not row or row["dedupe_key"] != key
                    or not same_posting(posting_url, row["url"], key)):
                return None
            pin, pin_args = pin + " AND url = ?", pin_args + [row["url"]]
        if status is not None:
            cur = conn.execute(
                f"""
                UPDATE jobs SET rank_score = ?,
                    status = CASE WHEN status IN ('discovered', 'ranked')
                                  THEN ? ELSE status END
                WHERE id = ?{pin}
                RETURNING status
                """,
                (rank_score, status, job_id, *pin_args),
            )
        else:
            cur = conn.execute(
                f"UPDATE jobs SET rank_score = ? WHERE id = ?{pin} RETURNING status",
                (rank_score, job_id, *pin_args),
            )
        row = cur.fetchone()
        return row["status"] if row else None


def mark_applied(job_id, branch):
    with cursor() as conn:
        conn.execute(
            """
            UPDATE jobs SET status = 'applied',
                            applied_at = CURRENT_TIMESTAMP,
                            branch = ?
            WHERE id = ?
            """,
            (branch, job_id),
        )


def status_counts():
    with cursor() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"
        ).fetchall()
    counts = {r["status"]: r["n"] for r in rows}
    counts["open"] = counts.get("discovered", 0) + counts.get("ranked", 0)
    counts["total"] = sum(r["n"] for r in rows)
    return counts


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------

def ensure_outcome(job_id):
    """Create an empty outcomes row if none exists; never touch an existing
    one. (upsert_outcome overwrites every field, so calling it just to make
    the row exist would wipe a recorded callback/referral on a second Apply.)"""
    with cursor() as conn:
        conn.execute(
            "INSERT INTO outcomes (job_id, updated_at) VALUES (?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(job_id) DO NOTHING", (job_id,))


OUTCOME_FLAGS = ("referral", "callback", "ghosted", "rejected", "offer")
OUTCOME_FIELDS = OUTCOME_FLAGS + ("callback_at", "notes")


def patch_outcome(job_id, fields, pin=None):
    """Set only the given outcome fields, in one statement, leaving the rest
    as recorded. Unlike upsert_outcome (the inbox form, which sends every
    field), two concurrent patches touching different fields can't erase
    each other. A rejection also closes the job, in the same transaction.

    With `pin` (the (dedupe_key, url) the caller checked), the write applies
    only if job `job_id` is still that exact row, checked in the same
    statement that writes. Returns the job's resulting status, or None when
    nothing was written (no such job, or the id now names another posting)."""
    cols = [c for c in OUTCOME_FIELDS if c in fields]
    if not cols:
        return None
    values = [int(bool(fields[c])) if c in OUTCOME_FLAGS else fields[c] for c in cols]
    names = ", ".join(cols)
    marks = ", ".join("?" for _ in cols)
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols)
    guard, guard_args = _job_guard(job_id, pin)
    with cursor() as conn:
        # INSERT ... SELECT ... WHERE: the row is written only if the guard
        # holds at that moment. The first write takes SQLite's write lock,
        # so nothing can delete or re-key the job before the commit.
        cur = conn.execute(
            f"INSERT INTO outcomes (job_id, {names}, updated_at) "
            f"SELECT ?, {marks}, CURRENT_TIMESTAMP WHERE {guard} "
            f"ON CONFLICT(job_id) DO UPDATE SET {updates}, updated_at = CURRENT_TIMESTAMP",
            [job_id, *values, *guard_args])
        if cur.rowcount == 0:
            return None
        if fields.get("rejected"):
            conn.execute("UPDATE jobs SET status = 'closed' WHERE id = ?", (job_id,))
        return conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()["status"]


def _job_guard(job_id, pin):
    """SQL condition: job `job_id` exists and, with `pin`, is still the row
    that was checked: same dedupe key and same stored url. The url pins the
    exact posting (it's UNIQUE), where the key alone can be shared by two
    postings whose UUIDs start alike (Ashby/Lever/Rippling keys are
    truncated) and an id can be reused after a delete."""
    if pin is None:
        return "EXISTS (SELECT 1 FROM jobs WHERE id = ?)", [job_id]
    key, url = pin
    return ("EXISTS (SELECT 1 FROM jobs WHERE id = ? AND dedupe_key = ? AND url = ?)",
            [job_id, key, url])


def _pin_sql(pin):
    """WHERE suffix + args binding an UPDATE on jobs to the checked row."""
    if pin is None:
        return "", []
    return " AND dedupe_key = ? AND url = ?", list(pin)


def set_status_guarded(job_id, status, pin=None):
    """update_status for API callers: one statement, and only if the job is
    still the row the caller checked (`pin`). Returns True if updated."""
    extra, extra_args = _pin_sql(pin)
    with cursor() as conn:
        return conn.execute(f"UPDATE jobs SET status = ? WHERE id = ?{extra}",
                            [status, job_id, *extra_args]).rowcount == 1


def mark_applied_guarded(job_id, branch, pin=None):
    """mark_applied plus the outcomes row, for API callers: both in one
    transaction, and only if the job is still the row the caller checked
    (`pin`). Returns True if the job was marked."""
    extra, extra_args = _pin_sql(pin)
    # Only from the discovery pipeline, as the inbox's Apply button allows:
    # a delayed or retried Apply must not overrule a later dismissal, rewrite
    # an existing application's branch and timestamp, or reopen a job a
    # rejection closed.
    sql = ("UPDATE jobs SET status = 'applied', applied_at = CURRENT_TIMESTAMP, "
           "branch = ? WHERE id = ? AND status IN ('discovered', 'ranked') "
           "AND NOT EXISTS (SELECT 1 FROM outcomes o "
           f"WHERE o.job_id = jobs.id AND o.rejected != 0){extra}")
    args = [branch, job_id, *extra_args]
    with cursor() as conn:
        if conn.execute(sql, args).rowcount != 1:
            return False
        conn.execute(
            "INSERT INTO outcomes (job_id, updated_at) VALUES (?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(job_id) DO NOTHING", (job_id,))
        return True


KEEP = object()  # upsert_outcome: leave this field as recorded


def upsert_outcome(job_id, *, referral=False, callback=False, callback_at=None,
                   ghosted=False, rejected=False, offer=False, notes=""):
    """Replace the outcome (the inbox form). callback_at=KEEP leaves the
    recorded date untouched, in the same statement: the form doesn't show
    that field, and an API client may set it at any moment."""
    keep_date = callback_at is KEEP
    date_update = "" if keep_date else "callback_at = excluded.callback_at,"
    with cursor() as conn:
        conn.execute(
            f"""
            INSERT INTO outcomes (job_id, referral, callback, callback_at,
                                  ghosted, rejected, offer, notes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(job_id) DO UPDATE SET
                referral = excluded.referral,
                callback = excluded.callback,
                {date_update}
                ghosted = excluded.ghosted,
                rejected = excluded.rejected,
                offer = excluded.offer,
                notes = excluded.notes,
                updated_at = CURRENT_TIMESTAMP
            """,
            (job_id, int(referral), int(callback), None if keep_date else callback_at,
             int(ghosted), int(rejected), int(offer), notes),
        )


# ---------------------------------------------------------------------------
# Stats / ranking inputs
# ---------------------------------------------------------------------------

def get_platform_stats(ats_platform):
    """
    Return (platform_callbacks, platform_applied, global_callback_rate,
    global_applied). Used by the ranker; global_applied gates whether
    platform_factor is trusted yet (see ranking.MIN_OUTCOMES_FOR_PLATFORM_FACTOR).
    """
    with cursor() as conn:
        global_row = conn.execute(
            """
            SELECT
                SUM(CASE WHEN o.callback = 1 THEN 1 ELSE 0 END) AS cb,
                COUNT(*) AS applied
            FROM jobs j JOIN outcomes o ON o.job_id = j.id
            WHERE j.status = 'applied' OR j.applied_at IS NOT NULL
            """
        ).fetchone()
        plat_row = conn.execute(
            """
            SELECT
                SUM(CASE WHEN o.callback = 1 THEN 1 ELSE 0 END) AS cb,
                COUNT(*) AS applied
            FROM jobs j JOIN outcomes o ON o.job_id = j.id
            WHERE (j.status = 'applied' OR j.applied_at IS NOT NULL)
              AND j.ats_platform = ?
            """,
            (ats_platform,),
        ).fetchone()

    g_applied = global_row["applied"] or 0
    g_callbacks = global_row["cb"] or 0
    p_applied = plat_row["applied"] or 0
    p_callbacks = plat_row["cb"] or 0
    global_rate = (g_callbacks / g_applied) if g_applied else 0.0
    return p_callbacks, p_applied, global_rate, g_applied


def platform_stats_summary():
    """Counts for the top-of-page banner."""
    with cursor() as conn:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_applied,
                SUM(CASE WHEN o.callback = 1 THEN 1 ELSE 0 END) AS total_callbacks,
                SUM(CASE WHEN o.offer = 1 THEN 1 ELSE 0 END) AS total_offers
            FROM jobs j JOIN outcomes o ON o.job_id = j.id
            WHERE j.status = 'applied' OR j.applied_at IS NOT NULL
            """
        ).fetchone()

    total_applied = row["total_applied"] or 0
    total_callbacks = row["total_callbacks"] or 0
    total_offers = row["total_offers"] or 0
    rate_pct = round(100 * total_callbacks / total_applied, 1) if total_applied else 0.0
    return {
        "total_applied": total_applied,
        "total_callbacks": total_callbacks,
        "total_offers": total_offers,
        "callback_rate_pct": rate_pct,
    }


def all_jobs_for_rerank():
    with cursor() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, company, fit_score, desirability_score, gated, posted_at, "
            "discovered_at, ats_platform, dedupe_key, url FROM jobs WHERE fit_score IS NOT NULL"
        ).fetchall()]


def top_open_missing_desirability(limit):
    """Highest-fit open rows that have no desirability score yet — the ones most
    worth re-scoring first when backfilling the desirability axis (rescore.py)."""
    with cursor() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, url, company, description, ats_platform, posted_at, discovered_at "
            "FROM jobs WHERE status IN ('discovered', 'ranked') "
            "AND fit_score IS NOT NULL AND desirability_score IS NULL "
            "ORDER BY fit_score DESC LIMIT ?",
            (limit,),
        ).fetchall()]


def top_open_missing_gates(limit):
    """Rows not yet scored under the gated schema (#72) — analysis_json
    predates gate_failures. Ordered by current rank so the visible top of the
    board converges to the new ordering first (rescore.py --gate-backfill).
    Applied rows are included: they're the label set for backtest_rank.py and
    need new-schema data to be meaningful (the #51 guard keeps their status)."""
    with cursor() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, url, company, description, ats_platform, posted_at, discovered_at "
            "FROM jobs WHERE status IN ('discovered', 'ranked', 'applied') "
            "AND fit_score IS NOT NULL "
            'AND (analysis_json IS NULL OR analysis_json NOT LIKE \'%"gate_failures"%\') '
            "ORDER BY rank_score DESC LIMIT ?",
            (limit,),
        ).fetchall()]


def all_job_urls():
    """Every stored job URL. Backs GET /jobs/urls, which the poller uses for
    dedupe without direct DB access."""
    with cursor() as conn:
        return [r["url"] for r in conn.execute("SELECT url FROM jobs").fetchall()]


def all_job_dedupe_keys():
    """Every stored dedupe key — authoritative since init_db re-keys stale
    formats on startup. Backs the poller's skip-when-seen matching (#71), which
    must recognize a posting regardless of which URL variant first stored it."""
    with cursor() as conn:
        return [r["dedupe_key"] for r in conn.execute(
            "SELECT dedupe_key FROM jobs WHERE dedupe_key IS NOT NULL"
        ).fetchall()]


# ---------------------------------------------------------------------------
# Company targets (per-company polling config for the discovery bot)
# ---------------------------------------------------------------------------

def list_company_targets():
    with cursor() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM company_targets ORDER BY name COLLATE NOCASE ASC"
        ).fetchall()]


def get_company_target(target_id):
    with cursor() as conn:
        row = conn.execute(
            "SELECT * FROM company_targets WHERE id = ?", (target_id,)
        ).fetchone()
        return dict(row) if row else None


def create_company_target(*, name, careers_url, ats_platform, ats_identifier,
                          deny_list=None):
    ats_platform = normalize_platform(ats_platform)
    with cursor() as conn:
        cur = conn.execute(
            """
            INSERT INTO company_targets
                (name, careers_url, ats_platform, ats_identifier, deny_list)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                name,
                careers_url,
                ats_platform,
                json.dumps(ats_identifier) if ats_identifier else None,
                json.dumps(deny_list or []),
            ),
        )
        return cur.lastrowid


def update_company_target(target_id, *, name=None, deny_list=None,
                          ats_platform=None, ats_identifier=None,
                          last_polled_at=None, last_polled_count=None):
    fields = []
    values = []
    if name is not None:
        fields.append("name = ?")
        values.append(name)
    if deny_list is not None:
        fields.append("deny_list = ?")
        values.append(json.dumps(deny_list))
    if ats_platform is not None:
        fields.append("ats_platform = ?")
        values.append(ats_platform)
    if ats_identifier is not None:
        fields.append("ats_identifier = ?")
        values.append(json.dumps(ats_identifier))
    if last_polled_at is not None:
        fields.append("last_polled_at = ?")
        values.append(last_polled_at)
    if last_polled_count is not None:
        fields.append("last_polled_count = ?")
        values.append(last_polled_count)
    if not fields:
        return
    fields.append("updated_at = CURRENT_TIMESTAMP")
    values.append(target_id)
    with cursor() as conn:
        conn.execute(
            f"UPDATE company_targets SET {', '.join(fields)} WHERE id = ?",
            values,
        )


def delete_company_target(target_id):
    with cursor() as conn:
        conn.execute("DELETE FROM company_targets WHERE id = ?", (target_id,))


def parse_company_target(row):
    """Decode the JSON columns into Python values for templates / API responses."""
    row = dict(row)
    try:
        row["deny_list"] = json.loads(row.get("deny_list") or "[]")
    except (TypeError, ValueError):
        row["deny_list"] = []
    if row.get("ats_identifier"):
        try:
            row["ats_identifier_parsed"] = json.loads(row["ats_identifier"])
        except (TypeError, ValueError):
            row["ats_identifier_parsed"] = None
    else:
        row["ats_identifier_parsed"] = None
    return row


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------

def parse_analysis(analysis_json):
    if not analysis_json:
        return {}
    try:
        return json.loads(analysis_json)
    except (TypeError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# Settings — key/value store for things like the stale-cleanup threshold.
# ---------------------------------------------------------------------------

def get_setting(key, default=None):
    with cursor() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    with cursor() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
            """,
            (key, str(value)),
        )


# ---------------------------------------------------------------------------
# Cleanup helpers
# ---------------------------------------------------------------------------

# A row cleanup may delete: still in the discovery pipeline and with no
# recorded outcome data. Used both to list candidates and again at delete
# time, because the liveness sweep between the two can take a while and the
# user (or an API client) may act on a row in the meantime.
_CLEANUP_ELIGIBLE = f"""
    j.status IN ('discovered', 'ranked')
    AND NOT EXISTS (
        SELECT 1 FROM outcomes o WHERE o.job_id = j.id AND {_OUTCOME_HAS_DATA})
"""


def list_cleanup_candidates():
    """Rows eligible for stale-cleanup: not applied, not closed, no recorded
    outcome data. Returns id, url, discovered_at."""
    with cursor() as conn:
        return [dict(r) for r in conn.execute(
            f"SELECT j.id, j.url, j.discovered_at FROM jobs j WHERE {_CLEANUP_ELIGIBLE}"
        ).fetchall()]


def delete_cleanup_candidates(rows):
    """Delete the swept rows that are still the same postings and still
    eligible. Each delete matches id, url and discovered_at, so a row whose
    id was reused for a new posting after the sweep is left alone; the
    eligibility check sits in the same statement."""
    if not rows:
        return 0
    deleted = 0
    with cursor() as conn:
        for r in rows:
            # Eligibility correlated to this row (alias j), not a rebuilt
            # list of every eligible id per delete.
            deleted += conn.execute(
                f"DELETE FROM jobs AS j WHERE j.id = ? AND j.url = ? "
                f"AND j.discovered_at IS ? AND {_CLEANUP_ELIGIBLE}",
                (r["id"], r["url"], r["discovered_at"])).rowcount
    return deleted


def delete_jobs(job_ids):
    """Bulk delete by id. Outcomes rows cascade via ON DELETE CASCADE."""
    if not job_ids:
        return 0
    placeholders = ",".join(["?"] * len(job_ids))
    with cursor() as conn:
        cur = conn.execute(f"DELETE FROM jobs WHERE id IN ({placeholders})", list(job_ids))
        return cur.rowcount
