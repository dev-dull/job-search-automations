"""branch_high_priority.py: MCP-submitted rows are opt-in, and the branch
marker is written only to the row that was snapshotted (#98).

Stdlib only: no git operations run here.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db  # noqa: E402


def _row(n, discovered_by):
    return db.upsert_job(
        url=f"https://boards.greenhouse.io/acme/jobs/{n}", company="Acme",
        title=f"Role {n}", description="d" * 200, ats_platform="greenhouse",
        posted_at=None, discovered_by=discovered_by, fit_score=95,
        analysis_json=json.dumps({"candidate_score": 95}), desirability_score=95)


class BranchToolTest(unittest.TestCase):
    def setUp(self):
        self._old = db.DB_PATH
        db.DB_PATH = Path(tempfile.mkdtemp()) / "branch.db"
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self._old

    def test_mcp_rows_are_left_out_unless_asked_for(self):
        import branch_high_priority as bhp
        _row(1, "poller:acme")
        _row(2, "mcp:hermes")
        ids = lambda **kw: sorted(r["id"] for _, r in bhp.list_candidates(
            fit_min=79, rank_min=-1, **kw))
        self.assertEqual(len(ids()), 1)
        self.assertEqual(len(ids(include_mcp=True)), 2)


if __name__ == "__main__":
    unittest.main()
