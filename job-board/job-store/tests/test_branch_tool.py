"""branch_high_priority.py: the branch marker is written only to the row that
was snapshotted (#98), so a posting that took a deleted row's id doesn't get
someone else's branch.

Stdlib only: git is stubbed, nothing runs against a real repository.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db  # noqa: E402


def _row(n, discovered_by="poller:acme"):
    return db.upsert_job(
        url=f"https://boards.greenhouse.io/acme/jobs/{n}", company="Acme",
        title=f"Role {n}", description="d" * 200, ats_platform="greenhouse",
        posted_at=None, discovered_by=discovered_by, fit_score=95,
        analysis_json=json.dumps({"candidate_score": 95}), desirability_score=95)


class BranchToolTest(unittest.TestCase):
    def setUp(self):
        self._old = db.DB_PATH
        self._tmp = Path(tempfile.mkdtemp())
        db.DB_PATH = self._tmp / "branch.db"
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self._old

    def _process(self, row):
        import branch_high_priority as bhp
        with mock.patch.object(bhp, "git"), \
                mock.patch.object(bhp, "local_branch_exists", return_value=False), \
                mock.patch.object(bhp, "remote_branch_exists", return_value=False):
            return bhp.process_one(row, repo=self._tmp, dry_run=False, today="2026-12-20")

    def test_submitted_rows_are_candidates_like_any_other(self):
        # Their text is read from the ATS by the job-store, as the poller's is.
        import branch_high_priority as bhp
        _row(1)
        _row(2, "mcp:hermes")
        self.assertEqual(len(bhp.list_candidates(fit_min=79, rank_min=-1)), 2)

    def test_branch_is_recorded_on_the_snapshotted_row(self):
        jid = _row(3)
        summary = self._process(dict(db.get_job(jid)))
        self.assertEqual(summary["action"], "created")
        self.assertEqual(db.get_job(jid)["branch"], summary["branch"])

    def test_branch_is_not_recorded_on_a_row_that_replaced_it(self):
        jid = _row(4)
        snapshot = dict(db.get_job(jid))
        with db.cursor() as conn:   # the row now holds a different posting
            conn.execute("UPDATE jobs SET url = ? WHERE id = ?",
                         ("https://boards.greenhouse.io/acme/jobs/999", jid))
        summary = self._process(snapshot)
        self.assertIn("row is gone", summary["detail"])
        self.assertIsNone(db.get_job(jid)["branch"])


if __name__ == "__main__":
    unittest.main()
