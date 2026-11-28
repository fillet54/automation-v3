"""The requirements page: the selection's coverage figures, its state in a
report, and what the search and Queue all tested need on each row"""

import re
import shutil
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from automationv3.framework.requirement import Requirement
from automationv3.services.database import connect, init_db
from automationv3.services.reports import store
from automationv3.services.requirements import models as requirement_models
from automationv3.web.app import create_app
from . import gitutil
from .rvt import doc, rvt


class TestRequirementsPage(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        rvts = self.tmp / "master" / "rvts"
        (rvts / "BRK").mkdir(parents=True)
        (rvts / "BRK" / "hold.rst").write_text(doc("Hold :req:`BRK-1` :req:`BRK-2`", rvt("(Wait 1)")))
        (rvts / "ENG" ).mkdir()
        (rvts / "ENG" / "start.rst").write_text(doc("Start :req:`ENG-1` :req:`GONE-9`", rvt("(Wait 1)")))
        gitutil.create_repo(self.tmp / "master")
        db = self.tmp / "a.db"
        with closing(connect(db)) as conn:
            init_db(conn)
            requirement_models.insert(conn, [
                Requirement("BRK-1", "The brake shall hold the vehicle.", "BRK"),
                Requirement("BRK-2", "The brake shall release on command.", "BRK"),
                Requirement("BRK-3", "The brake shall report its wear.", "BRK"),
                Requirement("ENG-1", "The engine shall start.", "ENG"),
            ])
            conn.commit()
        self.reports = self.tmp / "reports"
        self.reports.mkdir()
        app = create_app(DB_PATH=str(db), WORKSPACE_PATH=rvts, REPORTS_PATH=str(self.reports))
        app.testing = True
        self.client = app.test_client()

    def page(self, **params):
        response = self.client.get("/requirements/", query_string={"workspace": "master", **params})
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def stat(self, html, label):
        found = re.search(r'ui-stat__label">' + re.escape(label) + r'</div>\s*<div class="ui-stat__value[^"]*">([^<]*)<', html)
        return found.group(1) if found else None

    def test_every_requirement(self):
        html = self.page()
        # the four in the database, and GONE-9, which a script cites
        self.assertEqual(self.stat(html, "Requirements"), "5")
        self.assertEqual(self.stat(html, "Tested"), "4")
        self.assertEqual(self.stat(html, "Untested"), "1")
        self.assertEqual(self.stat(html, "Not in the database"), "1")
        self.assertIn("by 2 scripts", html)

    def test_a_subsystem(self):
        html = self.page(subsystem="BRK")
        self.assertEqual(self.stat(html, "Requirements"), "3")
        self.assertEqual(self.stat(html, "Tested"), "2")
        self.assertEqual(self.stat(html, "Untested"), "1")
        self.assertIsNone(self.stat(html, "Not in the database"))
        self.assertIn("67%", html)

    def test_rows_say_which_are_tested_for_queue_all_tested(self):
        html = self.page(subsystem="BRK")
        tested = re.findall(r'<tr[^>]*data-req-row data-tested>.*?value="([^"]+)"', html, re.S)
        self.assertEqual(tested, ["BRK-1", "BRK-2"])
        self.assertIn("data-queue-tested", html)
        self.assertIn('data-req-search', html)
        self.assertIn('form="req-search-only"', html)  # not sent with the queue form

    def test_the_search_is_kept(self):
        html = self.page(q="brake hold")
        self.assertIn('value="brake hold"', html)

    def test_how_they_stand_in_the_report_picked(self):
        report = store.create_report(self.reports, workspace="master", name="Release",
                                     requirements={"BRK-1": ["BRK/hold.rst"], "BRK-3": []},
                                     plan={"scripts": []})
        run = store.create_run(self.reports, report, "BRK/hold.rst", {})
        store.update_run(self.reports, report, run, outcome="fail")
        html = self.page(subsystem="BRK", report=report)
        self.assertEqual(self.stat(html, "In Release"), "0 / 2 passing")
        self.assertIn("1 failing · 0 partial · 1 without tests · 1 not in it", html)
        self.assertIn("failing", html)
        self.assertIn("not in the report", html)
        # no report picked: no such figure
        self.assertNotIn("In Release", self.page(subsystem="BRK"))


if __name__ == "__main__":
    unittest.main()
