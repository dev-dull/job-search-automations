#!/usr/bin/env python3
"""Re-derive the `gated` flag for already-scored rows from their stored gates.

The gate verdict (#72) is computed when a posting is scored and stored in the
`gated` column. When the rule for which gate failures floor the rank changes
(see ranking.SOFT_GATE_PATTERN), rows scored under the old rule keep their old
verdict until something re-scores them — and re-scoring means real Anthropic
spend.

This script needs none: every scored row already keeps its gate failures (gate
name + quoted evidence) in analysis_json, so the verdict can be recomputed
locally with ranking.is_gated(). For each row whose verdict changes it updates
`gated` and recomputes `rank_score` the same way /admin/rerank does.

Idempotent: a row is written only when its verdict differs, so re-running it is
a no-op. `gated` and `rank_score` are written together in one transaction, so a
crash leaves either the old row or the new one. The scan streams rows and only
the changed ones are re-read, so it is safe to run inside the backend's
memory-limited container. Each write re-checks, under the write lock, that the
row's analysis is still the one the verdict came from, so a posting the
backend re-scored mid-run keeps its newer verdict.

Rows scored before the prompt split "role-family" (outside the target titles,
soft) from "deal-breaker: <family>" (explicitly excluded, hard) used
"role-family" for BOTH. Their stored labels can't tell the two apart, so this
script un-floors them all. If your preferences explicitly exclude role
families (e.g. "no sales roles"), review the flips with `--dry-run --list`
first; re-scoring a row gives it the new labels, at Anthropic cost.

Usage:
    python3 regate.py --dry-run          # report what would change, no writes
    python3 regate.py --dry-run --list   # ... and print each row that flips
    python3 regate.py                    # apply
    python3 regate.py --db /path/to/jobs.db
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

import db
import ranking


def _changed_rows():
    """Yield (id, old_gated, new_gated, label, digest) for scored rows whose
    verdict changes; label names the posting and its gates, for --list, and
    digest fingerprints the analysis the verdict was derived from."""
    conn = db.get_conn()
    try:
        cur = conn.execute(
            "SELECT id, gated, company, title, analysis_json FROM jobs "
            "WHERE fit_score IS NOT NULL AND analysis_json IS NOT NULL")
        for row in cur:  # streamed, not fetchall()
            try:
                analysis = json.loads(row["analysis_json"])
            except (TypeError, ValueError):
                continue
            if "gate_failures" not in analysis:
                continue  # scored before #72; nothing stored to re-derive from
            new = 1 if ranking.is_gated(analysis) else 0
            old = 1 if row["gated"] else 0
            if new != old:
                gates = ", ".join(
                    str(g.get("gate") if isinstance(g, dict) else g)
                    for g in analysis.get("gate_failures") or [])
                label = (f"{row['company'] or '?'} - {row['title'] or '?'} "
                         f"[{gates}]")
                yield row["id"], old, new, label, _digest(row["analysis_json"])
    finally:
        conn.close()


def _digest(analysis_json):
    return hashlib.sha256((analysis_json or "").encode()).hexdigest()


# SQLite's bound-parameter limit is 999 on older builds; stay well under it.
_ID_CHUNK = 500


def _rows_by_id(ids):
    """The rank inputs for just these rows (not every scored row)."""
    rows = []
    with db.cursor() as conn:
        for i in range(0, len(ids), _ID_CHUNK):
            chunk = ids[i:i + _ID_CHUNK]
            rows += [dict(r) for r in conn.execute(
                "SELECT id, company, fit_score, desirability_score, posted_at, "
                "discovered_at, ats_platform FROM jobs WHERE id IN (%s)"
                % ",".join("?" * len(chunk)), chunk)]
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would change, write nothing")
    ap.add_argument("--list", action="store_true",
                    help="print each row whose verdict flips, with its gates")
    ap.add_argument("--db", help="path to jobs.db (default: db.DB_PATH)")
    args = ap.parse_args(argv)

    if args.db:
        db.DB_PATH = Path(args.db)

    # Collect ids first (small) so the read cursor is closed before writing.
    changes = list(_changed_rows())
    tally = Counter((old, new) for _, old, new, _, _ in changes)
    print(f"verdict changes: {len(changes)}  "
          f"(gated->ungated {tally[(1, 0)]}, ungated->gated {tally[(0, 1)]})"
          f"{'  [dry-run]' if args.dry_run else ''}")
    if args.list:
        for job_id, old, new, label, _ in changes:
            print(f"  {job_id}: {'gated->ungated' if old else 'ungated->gated'}"
                  f"  {label}")
    if args.dry_run or not changes:
        return 0

    # Compute every new rank first (reads only), then write `gated` and
    # `rank_score` together in one transaction. Writing them in two steps let
    # a crash in between leave rows ungated but still floored, and a re-run
    # would skip them (their verdict no longer changes).
    new_gated = {job_id: new for job_id, _, new, _, _ in changes}
    digests = {job_id: d for job_id, _, _, _, d in changes}
    platform_cache = {}  # same per-platform cache as /admin/rerank
    updates = []
    for job in _rows_by_id(list(new_gated)):
        ats = job["ats_platform"]
        if ats not in platform_cache:
            platform_cache[ats] = db.get_platform_stats(ats)
        gated = new_gated[job["id"]]
        rank = ranking.compute_rank_score(
            job["fit_score"], job["posted_at"], platform_cache[ats],
            discovered_at=job.get("discovered_at"),
            desirability_score=job.get("desirability_score"),
            gated=bool(gated),
            company=job.get("company"),
        )
        updates.append((gated, rank, job["id"]))

    # If the backend re-scored a row since the scan (a forced re-score can
    # store a new hard failure, or new fit/desirability), the verdict and rank
    # computed here are stale: skip it and keep the newer values. Matching on
    # `gated` alone would not catch that — the re-score may leave it unchanged.
    # BEGIN IMMEDIATE takes the write lock first, so nothing can land between
    # the check and the write.
    written = 0
    with db.cursor() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for gated, rank, job_id in updates:
            row = conn.execute("SELECT analysis_json FROM jobs WHERE id = ?",
                               (job_id,)).fetchone()
            if row is None or _digest(row["analysis_json"]) != digests[job_id]:
                continue
            conn.execute("UPDATE jobs SET gated = ?, rank_score = ? WHERE id = ?",
                         (gated, rank, job_id))
            written += 1
    skipped = len(updates) - written
    print(f"updated gated + rank_score on {written} row(s)"
          + (f"; skipped {skipped} changed since the scan" if skipped else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
