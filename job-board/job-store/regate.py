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
memory-limited container.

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

    # Compute every new rank first (reads only), then write `gated` and
    # `rank_score` together in one transaction. Writing them in two steps let
    # a crash in between leave rows ungated but still floored, and a re-run
    # would skip them (their verdict no longer changes).
    new_gated = {job_id: new for job_id, _, new in changes}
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

    with db.cursor() as conn:
        conn.executemany(
            "UPDATE jobs SET gated = ?, rank_score = ? WHERE id = ?", updates)
    reranked = len(updates)
    print(f"updated gated + rank_score on {reranked} row(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
