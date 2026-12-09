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
a no-op. Rows are streamed rather than loaded at once, so it is safe to run
inside the backend's memory-limited container.

Usage:
    python3 regate.py --dry-run          # report what would change, no writes
    python3 regate.py                    # apply
    python3 regate.py --db /path/to/jobs.db
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import db
import ranking


def _changed_rows():
    """Yield (id, old_gated, new_gated) for scored rows whose verdict changes."""
    conn = db.get_conn()
    try:
        cur = conn.execute(
            "SELECT id, gated, analysis_json FROM jobs "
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
                yield row["id"], old, new
    finally:
        conn.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would change, write nothing")
    ap.add_argument("--db", help="path to jobs.db (default: db.DB_PATH)")
    args = ap.parse_args(argv)

    if args.db:
        db.DB_PATH = Path(args.db)

    # Collect ids first (small) so the read cursor is closed before writing.
    changes = list(_changed_rows())
    tally = Counter((old, new) for _, old, new in changes)
    print(f"verdict changes: {len(changes)}  "
          f"(gated->ungated {tally[(1, 0)]}, ungated->gated {tally[(0, 1)]})"
          f"{'  [dry-run]' if args.dry_run else ''}")
    if args.dry_run or not changes:
        return 0

    with db.cursor() as conn:
        conn.executemany("UPDATE jobs SET gated = ? WHERE id = ?",
                         [(new, job_id) for job_id, _, new in changes])

    changed_ids = {job_id for job_id, _, _ in changes}
    reranked = 0
    for job in db.all_jobs_for_rerank():
        if job["id"] not in changed_ids:
            continue
        rank = ranking.compute_rank_score(
            job["fit_score"], job["posted_at"],
            db.get_platform_stats(job["ats_platform"]),
            discovered_at=job.get("discovered_at"),
            desirability_score=job.get("desirability_score"),
            gated=bool(job.get("gated")),
            company=job.get("company"),
        )
        db.update_rank_score(job["id"], rank)
        reranked += 1
    print(f"updated gated + rank_score on {reranked} row(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
