"""regate.py: re-derive `gated` from stored gate failures, no Anthropic calls.

Rows scored under the old rule (any gate failure floors) must flip to ungated
when every failure is soft, keep the floor when any failure is hard, and the
run must be idempotent. Uses a throwaway DB: db.DB_PATH is assigned directly
in setUp (see test_db_status for why the env var is not enough).
"""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db  # noqa: E402
import ranking  # noqa: E402
import regate  # noqa: E402


def _job(n, gates, gated=1, fit=70):
    analysis = {"candidate_score": fit,
                "gate_failures": [{"gate": g, "evidence": "q"} for g in gates]}
    return db.upsert_job(
        url=f"https://boards.greenhouse.io/x/jobs/{n}", company="X", title=f"T{n}",
        description="d" * 200, ats_platform="greenhouse", posted_at=None,
        discovered_by="test", fit_score=fit, analysis_json=json.dumps(analysis),
        desirability_score=60, gated=gated)


def _run(*args):
    out = io.StringIO()
    with redirect_stdout(out):
        rc = regate.main(list(args))
    return rc, out.getvalue()


class RegateTest(unittest.TestCase):
    def setUp(self):
        db.DB_PATH = Path(tempfile.mkdtemp()) / "regate-test.db"
        db.init_db()
        self.soft = _job(1, ["role-family", "required-qualification"])
        self.hard = _job(2, ["role-family", "location"])
        self.clean = _job(3, [], gated=0)
        self.excluded = _job(4, ["deal-breaker: role-family"])

    def test_soft_only_row_is_ungated_and_reranked(self):
        _run()
        row = db.get_job(self.soft)
        self.assertEqual(row["gated"], 0)
        # out of the GATED_RANK_FACTOR floor band (70 * 0.05 = 3.5)
        self.assertGreater(row["rank_score"], 70 * 0.05)

    def test_hard_failure_keeps_the_floor(self):
        _run()
        self.assertEqual(db.get_job(self.hard)["gated"], 1)

    def test_explicit_exclusion_keeps_the_floor(self):
        _run()
        self.assertEqual(db.get_job(self.excluded)["gated"], 1)

    def test_list_names_each_flip(self):
        _, out = _run("--dry-run", "--list")
        self.assertIn("gated->ungated", out)
        self.assertIn("T1 [role-family, required-qualification]", out)
        self.assertNotIn("T2", out)  # hard failure: no flip

    def test_row_rescored_mid_run_keeps_its_newer_verdict(self):
        # Simulate the backend storing a new verdict between the scan and the
        # write: the digest check under the write lock must leave it alone.
        real = regate._changed_rows

        def scan_then_rescore():
            rows = list(real())
            # The re-score finds a hard failure: gated stays 1, so a check on
            # `gated` alone would not notice and regate would un-floor it.
            hard = {"candidate_score": 70, "gate_failures": [
                {"gate": "location", "evidence": "onsite in X"}]}
            with db.cursor() as conn:
                conn.execute("UPDATE jobs SET gated = 1, analysis_json = ? "
                             "WHERE id = ?", (json.dumps(hard), self.soft))
            return iter(rows)

        regate._changed_rows = scan_then_rescore
        try:
            _, out = _run()
        finally:
            regate._changed_rows = real
        self.assertEqual(db.get_job(self.soft)["gated"], 1)
        self.assertIn("skipped 1", out)

    def test_rank_uses_inputs_current_at_write_time(self):
        # A rank input changed after the scan (analysis unchanged) must be
        # what the written rank is computed from, not the scan-time value.
        real = regate._changed_rows

        def scan_then_change_fit():
            rows = list(real())
            with db.cursor() as conn:
                conn.execute("UPDATE jobs SET fit_score = 10, desirability_score = 10 "
                             "WHERE id = ?", (self.soft,))
            return iter(rows)

        regate._changed_rows = scan_then_change_fit
        try:
            _run()
        finally:
            regate._changed_rows = real
        row = db.get_job(self.soft)
        self.assertEqual(row["gated"], 0)
        fresh = ranking.compute_rank_score(
            10, row["posted_at"], db.get_platform_stats(row["ats_platform"]),
            discovered_at=row["discovered_at"], desirability_score=10,
            gated=False, company=row["company"])
        self.assertAlmostEqual(row["rank_score"], fresh, places=3)

    def test_malformed_rows_do_not_abort_the_run(self):
        bad = _job(5, [])
        with db.cursor() as conn:
            conn.execute("UPDATE jobs SET analysis_json = ?, gated = 0 WHERE id = ?",
                         (json.dumps({"gate_failures": 1}), bad))
            conn.execute("UPDATE jobs SET analysis_json = '[1, 2]' WHERE id = ?",
                         (self.clean,))
        _, out = _run("--list")
        self.assertEqual(db.get_job(self.soft)["gated"], 0)  # valid rows still applied
        self.assertEqual(db.get_job(bad)["gated"], 1)        # old rule: truthy floors

    def test_list_escapes_control_characters(self):
        with db.cursor() as conn:
            conn.execute("UPDATE jobs SET title = ? WHERE id = ?",
                         ("T1\n  99: gated->ungated  Fake", self.soft))
        _, out = _run("--dry-run", "--list")
        self.assertIn("T1\\n  99", out)
        entries = [l for l in out.splitlines() if l.startswith("  ") and ": " in l]
        self.assertEqual(len(entries), 1)  # the newline didn't forge a second entry

    def test_non_numeric_desirability_does_not_abort_apply(self):
        with db.cursor() as conn:
            conn.execute("UPDATE jobs SET desirability_score = 'high' WHERE id = ?",
                         (self.soft,))
        _run()
        self.assertEqual(db.get_job(self.soft)["gated"], 0)

    def test_dry_run_writes_nothing(self):
        rc, out = _run("--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("gated->ungated 1", out)
        self.assertEqual(db.get_job(self.soft)["gated"], 1)

    def test_idempotent(self):
        _run()
        _, out = _run()
        self.assertIn("verdict changes: 0", out)


if __name__ == "__main__":
    unittest.main()
