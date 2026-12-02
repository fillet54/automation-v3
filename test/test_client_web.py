import os
import shutil
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from automationv3.framework.requirement import Requirement
from automationv3.services import client
from automationv3.services import jobs as models
from automationv3.services import scratch as scratch_service
from automationv3.services.database import connect, init_db
from automationv3.services.reports import store
from automationv3.services.requirements import models as requirement_models
from automationv3.services.workspace import find_worktrees
from automationv3.web.app import create_app

from .central import SCRIPTS, Central, HttpSession
from . import gitutil
from .rvt import doc, rvt


class TestLocalClient(unittest.TestCase):
    """automation-v3 client: this machine's worktrees, the central server's
    requirements and workers"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        # what the client remembers (builds used...) stays out of ~/.config
        home = mock.patch.dict(os.environ, {"AUTOMATION_CONFIG_HOME": str(self.tmp / "home")})
        home.start()
        self.addCleanup(home.stop)
        self.central = Central(scripts=SCRIPTS)
        with self.central.conn() as conn:
            requirement_models.insert(conn, [Requirement("R1", "The brake shall hold.")])
        token = self.central.token("user", "laptop", "ann@example.com")
        self.remote = client.CentralClient(
            "http://server", token, session=HttpSession(self.central.app.test_client()))

        # Ann's own clone, with an edit nobody has seen
        repo = self.tmp / "clone"
        for path, text in SCRIPTS.items():
            (repo / "rvts" / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / "rvts" / path).write_text(text)
        gitutil.create_repo(repo)
        self.branch = next(iter(find_worktrees(repo / "rvts")))
        (repo / "rvts/plain/pass.rst").write_text(
            doc("Edited :req:`R1`", rvt("(Wait 1) (Wait 3)")))
        with closing(connect(self.tmp / "client.db")) as conn:
            init_db(conn)
        (self.tmp / "reports").mkdir()
        self.app = create_app(DB_PATH=self.tmp / "client.db", WORKSPACE_PATH=repo / "rvts",
                              REPORTS_PATH=self.tmp / "reports", CENTRAL=self.remote,
                              LOCAL_WORKER=True, TESTING=True)
        self.http = self.app.test_client()

    def tearDown(self):
        self.central.close()
        shutil.rmtree(self.tmp)

    def page(self, path):
        response = self.http.get(path)
        self.assertEqual(response.status_code, 200, path)
        return response.get_data(as_text=True)

    def test_environments_are_this_machines_and_the_central_servers(self):
        from automationv3.web.context import live_environments
        with closing(connect(self.tmp / "client.db")) as conn:
            models.save_worker(conn, "http://here", "available", [], {"bench": {}})
        with self.central.conn() as conn:
            models.save_worker(conn, "http://there", "available", [], {"sim": {}})
        with self.app.test_request_context():
            found = live_environments()
        self.assertEqual(found.get("bench"), ["http://here"])
        self.assertIn("http://there", found.get("sim", []))

    def test_team_pages_are_on_the_central_server(self):
        page = self.page(f"/workspace/{self.branch}")
        self.assertIn('href="http://server/reports/"', page)
        self.assertIn('href="http://server/requirements/"', page)
        self.assertIn('href="/scratch/"', page)

    def test_requirements_come_from_the_central_server(self):
        page = self.page(f"/workspace/{self.branch}/view?path=plain/pass.rst")
        self.assertIn("The brake <strong class=\"shall\">shall [R1]</strong> hold", page)
        self.assertIn("Queue on the central server", page)
        self.assertIn('action="/runner/stage"', page)

    def test_run_in_scratch_on_the_central_server(self):
        response = self.http.post("/scratch/run", data={
            "workspace": self.branch, "script": "plain/pass.rst", "where": "central"})
        self.assertEqual(response.status_code, 302)
        # The central server's own address for the run (here, its test client's)
        self.assertRegex(response.headers["Location"], r"^http://[^/]+/reports/scratch/runs/")
        (run,) = scratch_service.scratch_runs(self.central.reports)
        self.assertEqual((run["source"], run["queued_by"], run["workspace"]),
                         ("uploaded", "ann@example.com", self.branch))
        closure = store.read_closure(self.central.reports, scratch_service.SCRATCH, run["id"])
        self.assertIn("(Wait 3)", closure["plain/pass.rst"])  # the edit went
        self.assertEqual(scratch_service.scratch_runs(self.tmp / "reports"), [])

        # On the central server, Run again runs the same uploaded files
        store.update_run(self.central.reports, scratch_service.SCRATCH, run["id"], outcome="pass")
        again = self.central.client("ann@example.com").post(
            f"/scratch/runs/{run['id']}/again")
        self.assertEqual(again.status_code, 302)
        newest = scratch_service.scratch_runs(self.central.reports)[0]
        self.assertNotEqual(newest["id"], run["id"])
        self.assertIn("(Wait 3)", store.read_closure(
            self.central.reports, scratch_service.SCRATCH, newest["id"])["plain/pass.rst"])

    def stage(self, **form):
        """Queue… from the client: the central server's dialog on the staged
        files, as Ann's browser gets it"""
        response = self.http.post("/runner/stage", data={
            "workspace": self.branch, "script": "plain/pass.rst", **form})
        self.assertEqual(response.status_code, 302, response.get_data(True))
        url = response.headers["Location"]
        self.assertRegex(url, r"^http://[^/]+/runner/new\?upload=")
        return url[url.index("/runner/"):]

    def test_queue_in_a_report_with_the_edits_on_this_machine(self):
        # a commit of Ann's own, never pushed
        gitutil.check_output_no_stderr(["git", "commit", "-q", "--allow-empty", "-m", "Mine"],
                                       cwd=self.tmp / "clone")
        ann = self.central.client("ann@example.com")
        dialog = ann.get(self.stage()).get_data(True)
        self.assertIn("Edited", dialog)  # the row's badge
        self.assertIn('name="files" value="in work" checked', dialog)
        self.assertIn("a new report", dialog)  # the report is picked here
        upload = dialog.split('name="upload" value="')[1].split('"')[0]

        response = ann.post("/runner/queue", data={
            "upload": upload, "workspace": self.branch, "script": "plain/pass.rst"})
        self.assertEqual(response.status_code, 302, response.get_data(True))
        (report,) = store.list_reports(self.central.reports)
        (run,) = store.list_runs(self.central.reports, report["id"])
        self.assertIn("(Wait 3)", store.read_closure(
            self.central.reports, report["id"], run["id"])["plain/pass.rst"])
        self.assertEqual((run["source"], run["edited"]), ("in work", ["plain/pass.rst"]))
        self.assertEqual(run["uploaded"]["commit_known"], False)  # Ann's clone, never pushed
        page = ann.get(f"/reports/{report['id']}/runs/{run['id']}").get_data(True)
        self.assertIn("(not on the server)", page)

        # As committed, into the same report
        dialog = ann.get(self.stage() + "&files=checked+in").get_data(True)
        upload = dialog.split('name="upload" value="')[1].split('"')[0]
        response = ann.post("/runner/queue", data={
            "upload": upload, "workspace": self.branch, "script": "plain/pass.rst",
            "report": report["id"], "files": "checked in"})
        self.assertEqual(response.status_code, 302, response.get_data(True))
        newest = store.list_runs(self.central.reports, report["id"])[-1]
        self.assertNotIn("(Wait 3)", store.read_closure(
            self.central.reports, report["id"], newest["id"])["plain/pass.rst"])
        self.assertNotIn("edited", newest)

    def test_an_upload_is_only_its_stagers(self):
        url = self.stage()
        bob = self.central.client("bob@example.com")
        self.assertEqual(bob.get(url).status_code, 404)

    def test_an_upload_goes_only_in_a_report_of_its_branch(self):
        from automationv3.services.reports.runs import create_report
        other = create_report(self.central.reports, "elsewhere", "Other", {}, None,
                              owner="ann@example.com")
        ann = self.central.client("ann@example.com")
        response = ann.get(self.stage() + f"&report={other}")
        self.assertEqual(response.status_code, 409)
        self.assertIn("switch to elsewhere", response.get_data(True))

    def test_run_in_scratch_on_this_machine_stays_here(self):
        response = self.http.post("/scratch/run", data={
            "workspace": self.branch, "script": "plain/pass.rst", "where": "local"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].startswith("/reports/scratch/runs/"))
        self.assertEqual(len(scratch_service.scratch_runs(self.tmp / "reports")), 1)
        self.assertEqual(scratch_service.scratch_runs(self.central.reports), [])
        page = self.page("/scratch/")
        self.assertIn("http://server/scratch/", page)

    def test_a_broken_script_is_reported_before_uploading(self):
        (Path(self.app.config["WORKSPACES"].root(self.branch)) / "plain/bad.rst").write_text(
            rvt("(Nope 1)"))
        response = self.http.post("/scratch/run", data={
            "workspace": self.branch, "script": "plain/bad.rst"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(scratch_service.scratch_runs(self.central.reports), [])
