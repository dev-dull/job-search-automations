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
the changed ones are re-read, one at a time, so it is safe to run inside the backend's
memory-limited container. Each write re-checks, under the write lock, that the
row's analysis is still the one the verdict came from, so a posting the
backend re-scored mid-run keeps its newer verdict, and computes the rank from
the row's inputs as they are at that moment.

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
import re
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
            if not isinstance(analysis, dict) or "gate_failures" not in analysis:
                continue  # scored before #72; nothing stored to re-derive from
            new = 1 if ranking.is_gated(analysis) else 0
            old = 1 if row["gated"] else 0
            if new != old:
                raw = analysis.get("gate_failures") or []
                gates = ", ".join(
                    str(g.get("gate") if isinstance(g, dict) else g)
                    for g in (raw if isinstance(raw, (list, tuple)) else [raw]))
                label = (f"{_printable(row['company'] or '?')} - "
                         f"{_printable(row['title'] or '?')} "
                         f"[{_printable(gates)}]")
                yield row["id"], old, new, label, _digest(row["analysis_json"])
    finally:
        conn.close()


_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _printable(value):
    """Escape control characters (newlines included) in stored text, which
    can come from a posting, so one --list entry can't pose as several."""
    return _CONTROL.sub(lambda m: repr(m.group())[1:-1], str(value))


def _digest(analysis_json):
    return hashlib.sha256((analysis_json or "").encode()).hexdigest()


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

    # One transaction under BEGIN IMMEDIATE, so nothing can land between the
    # check and the write: for each row, re-read its analysis and rank inputs,
    # skip it if the backend re-scored it since the scan (the digest no longer
    # matches: a forced re-score can store a new hard failure while leaving
    # `gated` unchanged, so checking `gated` alone would miss it), and write
    # `gated` together with a rank computed from the inputs as they are now.
    # Writing the two columns in separate steps let a crash leave rows
    # un-floored in `gated` but still at the floor rank, and a re-run would
    # skip them.
    new_gated = {job_id: new for job_id, _, new, _, _ in changes}
    digests = {job_id: d for job_id, _, _, _, d in changes}
    platform_cache = {}  # same per-platform cache as /admin/rerank
    written = 0
    with db.cursor() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for job_id, gated in new_gated.items():
            row = conn.execute(
                "SELECT analysis_json, company, fit_score, desirability_score, "
                "posted_at, discovered_at, ats_platform FROM jobs WHERE id = ?",
                (job_id,)).fetchone()
            if row is None or _digest(row["analysis_json"]) != digests[job_id]:
                continue
            ats = row["ats_platform"]
            if ats not in platform_cache:
                platform_cache[ats] = db.get_platform_stats(ats)
            rank = ranking.compute_rank_score(
                row["fit_score"], row["posted_at"], platform_cache[ats],
                discovered_at=row["discovered_at"],
                desirability_score=row["desirability_score"],
                gated=bool(gated),
                company=row["company"],
            )
            conn.execute("UPDATE jobs SET gated = ?, rank_score = ? WHERE id = ?",
                         (gated, rank, job_id))
            written += 1
    skipped = len(new_gated) - written
    print(f"updated gated + rank_score on {written} row(s)"
          + (f"; skipped {skipped} changed since the scan" if skipped else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
