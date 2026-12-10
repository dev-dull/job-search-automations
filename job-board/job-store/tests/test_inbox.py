"""Inbox page: explains each row's rank and caps how many rows it renders.

The board used to show only rank and fit, with a fit-derived badge, so a
floored posting could read "strong match" next to a rank of 4 and nothing said
why. It also rendered every open row (~16 MB at ~4.5k rows). These tests pin:
the badge follows the gate verdict, hard gates are listed with their evidence
as "Floored by", soft gates are listed as notes, desirability and pace signals
show, and only INBOX_PAGE_SIZE rows render unless ?show=all.

Needs Flask (requirements.txt); skipped when it isn't installed. db.DB_PATH is
assigned before `app` is imported, because importing app runs db.init_db().
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import flask  # noqa: F401
except ImportError:  # pragma: no cover - depends on the environment
    flask = None

import db  # noqa: E402


def _job(n, *, fit=80, gated=0, gates=(), desirability=60, pace=(), title=None):
    analysis = {
        "candidate_score": fit,
        "candidate_explanation": f"summary {n}",
        "desirability_score": desirability,
        "desirability_explanation": f"why want {n}",
        "pace_signals": list(pace),
        "gate_failures": [{"gate": g, "evidence": e} for g, e in gates],
    }
    return db.upsert_job(
        url=f"https://boards.greenhouse.io/acme/jobs/{n}", company="Acme",
        title=title or f"Role {n}", description="d" * 200,
        ats_platform="greenhouse", posted_at=None, discovered_by="test",
        fit_score=fit, analysis_json=json.dumps(analysis),
        desirability_score=desirability, gated=gated)


@unittest.skipIf(flask is None, "Flask not installed")
class InboxTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.DB_PATH = Path(tempfile.mkdtemp()) / "inbox-test.db"
        import app as app_module
        cls.app_module = app_module
        cls.client = app_module.app.test_client()

    def setUp(self):
        db.DB_PATH = Path(tempfile.mkdtemp()) / "inbox-test.db"
        db.init_db()

    def _page(self, query=""):
        resp = self.client.get("/" + query)
        self.assertEqual(resp.status_code, 200)
        return resp.get_data(as_text=True)

    def test_floored_row_says_why_and_badge_agrees(self):
        _job(1, fit=90, gated=1,
             gates=[("onsite", "5 days a week in office"),
                    ("role-family", "Sales Engineer")])
        page = self._page()
        self.assertIn("Floored by", page)
        self.assertIn("5 days a week in office", page)
        self.assertIn("rec-floored", page)
        self.assertNotIn("strong match", page)  # fit 90 alone would say this
        # the soft gate is shown as a note, not as a reason for the floor
        self.assertIn("Noted", page)
        self.assertIn("Sales Engineer", page)

    def test_soft_only_row_is_not_marked_floored(self):
        _job(1, fit=90, gated=0, gates=[("role-family", "Platform Engineer")])
        page = self._page()
        self.assertNotIn("Floored by", page)
        self.assertIn("Noted", page)
        self.assertIn("strong match", page)

    def test_row_floored_under_the_old_rule_says_so(self):
        # Scored before #78: floored by soft gates only, regate not yet run.
        _job(1, fit=90, gated=1, gates=[("role-family", "Platform Engineer")])
        page = self._page()
        self.assertIn("older gate rule", page)
        self.assertNotIn("Floored by", page)

    def test_desirability_and_pace_signals_show(self):
        _job(1, desirability=73, pace=["RED: on-call weekly", "GREEN: no-meeting Fridays"])
        page = self._page()
        self.assertIn("want 73", page)
        self.assertIn("pace-red", page)
        self.assertIn("no-meeting Fridays", page)
        self.assertIn("why want 1", page)

    def test_evidence_is_escaped(self):
        _job(1, gated=1, gates=[("onsite", "<script>alert(1)</script>")])
        page = self._page()
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_malformed_gate_failures_still_render(self):
        _job(1)
        with db.cursor() as conn:
            conn.execute("UPDATE jobs SET analysis_json = ?, gated = 1",
                         (json.dumps({"gate_failures": 1, "pace_signals": "x"}),))
        page = self._page()
        self.assertIn("Floored by", page)

    def test_page_renders_top_rows_only_unless_show_all(self):
        size = self.app_module.INBOX_PAGE_SIZE
        for n in range(size + 5):
            _job(n, fit=10 + (n % 80))
        page = self._page()
        self.assertEqual(page.count("<article"), size)
        self.assertIn(f"Showing the top {size} of {size + 5}", page)
        self.assertIn("show=all", page)
        page_all = self._page("?show=all")
        self.assertEqual(page_all.count("<article"), size + 5)
        self.assertNotIn("Showing the top", page_all)

    def test_capped_page_keeps_the_highest_ranked_rows(self):
        size = self.app_module.INBOX_PAGE_SIZE
        for n in range(size + 1):
            _job(n, fit=20, title=f"Low {n}", desirability=20)
        _job(9999, fit=95, desirability=95, title="Best one")
        self.assertIn("Best one", self._page())

    def test_small_view_has_no_page_note(self):
        _job(1)
        self.assertNotIn("Showing the top", self._page())


if __name__ == "__main__":
    unittest.main()
