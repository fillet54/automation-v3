import shutil
import tempfile
import textwrap
import unittest
from unittest import mock
import uuid
from datetime import datetime, timedelta
from dataclasses import asdict
from pathlib import Path


from automationv3.framework import edn
from automationv3.framework.closure import resolve
from automationv3.framework.executor import execute_closure, execute_script
from automationv3.framework.planning import build_plan
from automationv3.framework.uut import Version, uut_types
from automationv3.plugins.apollo import Sim
from automationv3.plugins.apollo import LunarModule
from automationv3.services import jobs as models
from automationv3.services.reports import runs as report_runs
from automationv3.services import scratch as scratch_service
from automationv3.services.database import connect, init_db
from automationv3.services.reports import rollup, store
from automationv3.services.worker import Host, Worker
from automationv3.services.worker import worker as worker_module
from automationv3.services.worker.client import ServerClient
from automationv3.services.worker.worker import LOST, JobLost
from automationv3.services.workspace import find_worktrees
from automationv3.web.app import create_app

from . import gitutil
from .rvt import doc, rvt

PASSING = doc('''
    =====
    Title
    =====
    ''', rvt('''
    (Wait 1)
    (Wait 2)
    '''))

FAILING = doc("Docs", rvt('''
    (Wait 1)
    (Verify 1 = 2)
    (Wait 2)
    '''))

ERRORING = doc("Docs", rvt('''
    (Wait 1)
    (Missing X)
    (Wait 2)
    '''))

ROOT_CORE = doc("Shared", rvt('''
    (environments :sim)
    (uut :lm)
    (def limit 10)
    (defn under-limit? [x] (< x limit))
    '''))


class Recorder:
    def __init__(self):
        self.events = []

    def __getattr__(self, name):
        return lambda **kw: self.events.append((name[3:], kw))


def script(text):
    """`text` as a document: code-only fixtures go in one rvt block"""
    if not text.strip() or ".. rvt::" in text:
        return text
    return rvt(text)


def write_tree(root, files):
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(script(text) if path.endswith(".rst") else text)


class TestUuid7(unittest.TestCase):
    def test_version_and_order(self):
        ids = [store.uuid7() for _ in range(2000)]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(set(ids)), len(ids))
        self.assertEqual(uuid.UUID(ids[0]).version, 7)


class TestStore(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_report_and_runs(self):
        report_id = store.create_report(self.root, scripts=["a.rst"])
        first = store.create_run(self.root, report_id, "a.rst", {"a.rst": "(Wait 1)"})
        second = store.create_run(self.root, report_id, "a.rst", {"a.rst": "(Wait 2)"})

        self.assertEqual(store.load_report(self.root, report_id)["scripts"], ["a.rst"])
        self.assertEqual([r["id"] for r in store.list_runs(self.root, report_id)],
                         [first, second])
        self.assertEqual(store.read_closure(self.root, report_id, first),
                         {"a.rst": "(Wait 1)"})
        self.assertTrue(store.run_dir(self.root, report_id, first).joinpath("files").is_dir())

    def test_events_and_outcome(self):
        report_id = store.create_report(self.root)
        run_id = store.create_run(self.root, report_id, "a.rst", {"a.rst": ""})
        store.append_events(self.root, report_id, run_id, [{"seq": 1}, {"seq": 2}])
        store.append_events(self.root, report_id, run_id, [{"seq": 3}])
        self.assertEqual([e["seq"] for e in store.read_events(self.root, report_id, run_id)],
                         [1, 2, 3])

        store.update_run(self.root, report_id, run_id, outcome="pass")
        self.assertEqual(store.load_run(self.root, report_id, run_id)["outcome"], "pass")

    def test_closure_keeps_subdirectories(self):
        report_id = store.create_report(self.root)
        closure = {"core.rst": "", "BRA/tc.rst": "(Wait 1)"}
        run_id = store.create_run(self.root, report_id, "BRA/tc.rst", closure)
        self.assertEqual(store.read_closure(self.root, report_id, run_id), closure)


class TestClosure(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        write_tree(self.root, {
            "core.rst": ROOT_CORE,
            "BRA/core.rst": "(def limit 20)",
            "BRA/SUB/tc.rst": "(under-limit? 15)",
            "FUE/core.rst": "(defn fuel-ok? [] true)",
            "FUE/tc.rst": "(import FUE)",
            "ENG/tc.rst": '(import FUE) (import "BRA") (environments :lms)',
        })

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_ancestor_chain_skips_missing_cores(self):
        closure = resolve(self.root, "BRA/SUB/tc.rst")
        self.assertEqual(closure.load_order,
                         ["core.rst", "BRA/core.rst", "BRA/SUB/tc.rst"])
        self.assertEqual(closure.errors, [])

    def test_imports_follow_chain_once(self):
        closure = resolve(self.root, "ENG/tc.rst")
        self.assertEqual(closure.load_order,
                         ["core.rst", "FUE/core.rst", "BRA/core.rst", "ENG/tc.rst"])
        # Importing a folder already in the chain adds nothing
        self.assertEqual(resolve(self.root, "FUE/tc.rst").load_order,
                         ["core.rst", "FUE/core.rst", "FUE/tc.rst"])

    def test_imports_add_to_the_implicit_chain(self):
        write_tree(self.root, {
            "FUE/core.rst": "(def fuel 1)",
            "FUE/SUB/core.rst": "(defn all-loaded? [] (= 12 (+ (+ limit fuel) 1)))",
            "FUE/SUB/tc.rst": "(import BRA) (all-loaded?)",
        })
        closure = resolve(self.root, "FUE/SUB/tc.rst")
        self.assertEqual(closure.load_order, ["core.rst", "FUE/core.rst",
                                              "FUE/SUB/core.rst", "BRA/core.rst",
                                              "FUE/SUB/tc.rst"])
        self.assertEqual(closure.imports, ["BRA/core.rst"])

        # Definitions from the chain and the import are all visible, and
        # the chain's own limit (10) wins over the imported BRA's (20)
        self.assertEqual(execute_closure(closure.files, closure.load_order, Recorder(),
                                         closure.imports),
                         "pass")

    def test_imports_see_chain_values_but_never_override_them(self):
        write_tree(self.root, {
            "LIB/core.rst": "(def limit 99) (def lib-limit (+ limit 1))",
            "APP/core.rst": "(defn check? [] (= 11 lib-limit))",
            "APP/tc.rst": "(import LIB) (check?) (under-limit? 9)",
        })
        closure = resolve(self.root, "APP/tc.rst")
        recorder = Recorder()
        outcome = execute_closure(closure.files, closure.load_order, recorder,
                                  closure.imports)
        self.assertEqual(outcome, "pass", recorder.events)

    def test_declarations_inherit_and_script_overrides(self):
        self.assertEqual(resolve(self.root, "BRA/SUB/tc.rst").environments, ["sim"])
        closure = resolve(self.root, "ENG/tc.rst")
        self.assertEqual(closure.environments, ["lms"])
        self.assertEqual(closure.uuts, ["lm"])

    def test_text_overrides_disk_and_changes_hash(self):
        on_disk = resolve(self.root, "BRA/SUB/tc.rst")
        draft = resolve(self.root, "BRA/SUB/tc.rst", text=rvt("(under-limit? 1)"))
        self.assertEqual(draft.files["BRA/SUB/tc.rst"], rvt("(under-limit? 1)"))
        self.assertNotEqual(on_disk.hash, draft.hash)
        self.assertEqual(on_disk.hash, resolve(self.root, "BRA/SUB/tc.rst").hash)

    def test_lint(self):
        write_tree(self.root, {
            "BAD/core.rst": "(Wait 1)",
            "BAD/tc.rst": '(def x 1) (do (import FUE)) (import NOPE) (import ../..) '
                          '(Wait 1) (Precondition "late" (x))',
        })
        errors = resolve(self.root, "BAD/tc.rst").errors
        self.assertTrue(any("core.rst may only contain" in e for e in errors))
        self.assertTrue(any("must come before the first step" in e for e in errors))
        self.assertTrue(any("only allowed at the top level" in e for e in errors))
        self.assertTrue(any("cannot import NOPE" in e for e in errors))
        self.assertTrue(any("outside the root" in e for e in errors))

    def test_core_is_not_a_script(self):
        self.assertTrue(resolve(self.root, "BRA/core.rst").errors)


class TestExecutor(unittest.TestCase):
    def test_passing_script(self):
        recorder = Recorder()
        self.assertEqual(execute_script(PASSING, recorder), "pass")
        kinds = [kind for kind, _ in recorder.events]
        self.assertEqual(kinds, ["procedure_begin",  # prose isn't reported
                                 "step_start", "step_end",
                                 "step_start", "step_end",
                                 "procedure_end"])

    def test_what_a_step_prints_is_its_output(self):
        recorder = Recorder()
        text = rvt('''
            (print "ABC" 1 :k)
            (do (println "one") (println "two") (Verify 1 = 1))
        ''')
        self.assertEqual(execute_script(text, recorder), "pass")
        ends = [kw for kind, kw in recorder.events if kind == "step_end"]
        self.assertEqual(ends[0]["printed"], "ABC 1 :k")
        self.assertEqual(ends[0]["stdout"], "ABC 1 :k")
        self.assertEqual(ends[1]["printed"], "one\ntwo")
        self.assertTrue(ends[1]["stdout"].startswith("one\ntwo"))

    def test_a_waits_polls_print_nothing(self):
        recorder = Recorder()
        text = rvt('''
            (Wait (do (print "poll") false) :every 10ms :within 50ms)
        ''')
        self.assertEqual(execute_script(text, recorder), "fail")
        ends = [kw for kind, kw in recorder.events if kind == "step_end"]
        self.assertFalse(ends[-1]["error"])
        self.assertNotIn("printed", ends[-1])

    def test_failing_step_stops_script(self):
        recorder = Recorder()
        self.assertEqual(execute_script(FAILING, recorder), "fail")
        ends = [kw for kind, kw in recorder.events if kind == "step_end"]
        self.assertEqual([(e["passed"], e["error"]) for e in ends],
                         [(True, False), (False, False)])
        self.assertEqual(ends[1]["stdout"], "1 = 2")
        self.assertEqual([e["index"] for e in ends], [0, 1])  # among the forms
        self.assertEqual(recorder.events[-1], ("procedure_end", {"outcome": "fail"}))

    def test_a_step_that_raises_ends_the_script_in_error(self):
        recorder = Recorder()
        self.assertEqual(execute_script(ERRORING, recorder), "error")
        ends = [kw for kind, kw in recorder.events if kind == "step_end"]
        self.assertEqual([(e["passed"], e["error"]) for e in ends],
                         [(True, False), (False, True)])
        self.assertIn("No BuildingBlock or definition matches (Missing X)", ends[1]["stderr"])

    def test_defn_steps_use_innermost_definitions(self):
        files = {
            "core.rst": ROOT_CORE,
            "BRA/core.rst": rvt("(def limit 20)"),
            "BRA/tc.rst": rvt("(uut :lm) (Verify (under-limit? 15)) (Wait 1) "
                              "(Verify (under-limit? 25))"),
        }
        recorder = Recorder()
        outcome = execute_closure(files, ["core.rst", "BRA/core.rst", "BRA/tc.rst"],
                                  recorder)
        self.assertEqual(outcome, "fail")
        ends = [kw for kind, kw in recorder.events if kind == "step_end"]
        # The directive is skipped; 15 < 20 passes, 25 fails
        self.assertEqual([(e["index"], e["passed"]) for e in ends],
                         [(1, True), (2, True), (3, False)])
        self.assertEqual(ends[0]["stdout"], "(under-limit? 15) is true")

    def test_definitions_do_not_leak_between_runs(self):
        execute_closure({"core.rst": rvt("(def leaked 1)"), "a.rst": ""},
                        ["core.rst", "a.rst"], Recorder())
        recorder = Recorder()
        execute_closure({"b.rst": rvt("(leaked)")}, ["b.rst"], recorder)
        ends = [kw for kind, kw in recorder.events if kind == "step_end"]
        self.assertFalse(ends[0]["passed"])


class State:
    """A stand-in UUT handle for precondition tests"""

    def __init__(self, on=False):
        self.on = on

    def is_on(self):
        return self.on

    def turn_on(self):
        self.on = True
        return True


class TestPreconditions(unittest.TestCase):
    CORE = rvt("(defn on? [] (.is_on h)) (defn turn-on [] (.turn_on h))")

    def run_script(self, script, mode, state):
        recorder = Recorder()
        outcome = execute_closure({"core.rst": self.CORE, "s.rst": rvt(script)},
                                  ["core.rst", "s.rst"], recorder,
                                  bindings={"h": state}, mode=mode)
        return outcome, [kw for kind, kw in recorder.events if kind == "step_end"]

    def test_heal_then_continue(self):
        state = State()
        outcome, ends = self.run_script(
            '(Precondition "on" (on?) :heal (turn-on)) (Wait 1)', "probe", state)
        self.assertEqual(outcome, "pass")
        self.assertTrue(state.on)
        self.assertTrue(ends[0]["precondition"])
        self.assertTrue(ends[0]["stdout"].startswith("healed"))

    def test_heal_with_a_description(self):
        state = State()
        outcome, ends = self.run_script(
            '(Precondition "on" (on?) :heal "Turn it on" (turn-on)) (Wait 1)',
            "probe", state)
        self.assertEqual(outcome, "pass")
        self.assertTrue(state.on)
        self.assertTrue(ends[0]["stdout"].startswith("healed"))

    def test_phases_are_reported(self):
        recorder = Recorder()
        execute_closure({"core.rst": self.CORE, "s.rst": rvt(
            '(Precondition "on" (on?) :heal (turn-on)) (Wait 1)')},
            ["core.rst", "s.rst"], recorder, bindings={"h": State()})
        phases = [(kind, kw["phase"], kw["action"], kw.get("passed"))
                  for kind, kw in recorder.events if kind.startswith("phase")]
        self.assertEqual(phases, [
            ("phase_start", 1, "check", None), ("phase_end", 1, "check", False),
            ("phase_start", 2, "heal", None), ("phase_end", 2, "heal", True),
            ("phase_start", 3, "check", None), ("phase_end", 3, "check", True)])
        steps = [kind for kind, _ in recorder.events if kind.startswith("step")]
        self.assertEqual(steps, ["step_start", "step_end"] * 2)  # as before

    def test_unhealable_precondition_releases_or_blocks(self):
        script = '(Precondition "on" (on?)) (Wait 1)'
        self.assertEqual(self.run_script(script, "probe", State())[0], "released")
        outcome, ends = self.run_script(script, "force", State())
        self.assertEqual(outcome, "blocked")
        self.assertEqual(len(ends), 1)  # steps never ran
        self.assertEqual(self.run_script(script, "force", State(on=True))[0], "pass")

    def test_lint(self):
        root = Path(tempfile.mkdtemp())
        try:
            write_tree(root, {
                "late.rst": '(Wait 1) (Precondition "on" (on?))',
                "bad.rst": '(Precondition (on?)) (Precondition "x" (on?) :cure (x)) '
                           '(Precondition "y" (on?) :heal :named (x))',
                "ok.rst": '(import FUE) (defn on? [] true) (defn x [] nil) '
                          '(Precondition "on" (on?) :heal (x)) '
                          '(Precondition "on" (on?) :heal "Fix it" (x)) (Wait 1)',
                "FUE/core.rst": "",
            })
            self.assertIn("must come before the first step",
                          resolve(root, "late.rst").errors[0])
            self.assertEqual(len(resolve(root, "bad.rst").errors), 3)
            self.assertEqual(resolve(root, "ok.rst").errors, [])
        finally:
            shutil.rmtree(root)


class TestSamplePlugins(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.workdir)

    def test_registered(self):
        self.assertIs(uut_types()["lm"], LunarModule)

    def test_install(self):
        env, lm = Sim(workdir=self.workdir), LunarModule()
        self.assertIsNone(lm.installed_version(env))
        version = lm.list_versions()[0]
        lm.install(version, env)
        self.assertEqual(lm.installed_version(env), version)
        with self.assertRaises(ValueError):
            lm.install(Version("9.9.9", "x"), env)


class QueueTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "reports"
        self.root.mkdir()
        self.rvts = self.tmp / "rvts"
        write_tree(self.rvts, {"a.rst": PASSING, "b.rst": PASSING})
        self.db_file = self.tmp / "test.db"
        self.conn = connect(self.db_file)
        init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp)

    def queue(self, script="a.rst", **kw):
        return report_runs.queue_script(self.conn, self.root, self.rvts, script, **kw)


class TestJobModels(QueueTestCase):
    def test_claim_is_exclusive(self):
        _, run_id = self.queue()
        self.assertTrue(models.claim(self.conn, run_id, "http://w1"))
        self.assertFalse(models.claim(self.conn, run_id, "http://w2"))
        self.assertEqual(models.find_jobs(self.conn, "pending"), [])

    def test_release_returns_job_to_queue(self):
        _, run_id = self.queue()
        models.claim(self.conn, run_id, "http://w1")
        self.assertFalse(models.release(self.conn, run_id, "http://w2"))
        self.assertTrue(models.release(self.conn, run_id, "http://w1"))
        self.assertEqual([j.id for j in models.find_jobs(self.conn, "pending")], [run_id])

    def test_finish_writes_outcome_then_removes_job(self):
        report_id, run_id = self.queue()
        models.claim(self.conn, run_id, "http://w1")
        models.finish(self.conn, self.root, models.get_job(self.conn, run_id), "pass")
        self.assertIsNone(models.get_job(self.conn, run_id))
        run = store.load_run(self.root, report_id, run_id)
        self.assertEqual(run["outcome"], "pass")
        self.assertEqual(run["worker"], "http://w1")

    def test_run_records_closure(self):
        write_tree(self.rvts, {"core.rst": "(def x 1)"})
        report_id, run_id = self.queue()
        run = store.load_run(self.root, report_id, run_id)
        self.assertEqual(run["load_order"], ["core.rst", "a.rst"])
        self.assertEqual(run["closure_hash"], resolve(self.rvts, "a.rst").hash)
        self.assertEqual(store.read_closure(self.root, report_id, run_id),
                         {"core.rst": rvt("(def x 1)"), "a.rst": PASSING})

    def test_lint_errors_refuse_queueing(self):
        write_tree(self.rvts, {"bad.rst": "(Wait 1) (Precondition \"late\" (Wait 2))"})
        with self.assertRaises(models.QueueError):
            self.queue("bad.rst")
        self.assertEqual(models.find_jobs(self.conn), [])

    def test_choose_environment_and_versions(self):
        write_tree(self.rvts, {"core.rst": ROOT_CORE})
        report_id, run_id = self.queue()
        job = models.get_job(self.conn, run_id)
        self.assertEqual(job.environment, "sim")
        self.assertEqual(job.uut_versions["lm"]["id"], "LUM210")  # newest

        _, run_id = self.queue(versions={"lm": "LUM099"})
        self.assertEqual(models.get_job(self.conn, run_id).uut_versions["lm"]["id"],
                         "LUM099")
        for bad in ({"environment": "lms"}, {"versions": {"lm": "0.1"}}):
            with self.assertRaises(models.QueueError):
                self.queue(**bad)

    def test_jobs_for_worker_match_environment_and_uuts(self):
        write_tree(self.rvts, {"core.rst": ROOT_CORE, "plain/core.rst": ""})
        write_tree(self.rvts, {"plain/x.rst": "(environments) (uut) (Wait 1)"})
        _, sim_job = self.queue()
        _, plain_job = self.queue("plain/x.rst")

        models.save_worker(self.conn, "http://bare", "available", [], {})
        models.save_worker(self.conn, "http://sim", "available", ["lm"],
                           {"sim": {"os": "x"}})
        self.assertEqual([j.id for j in models.jobs_for_worker(self.conn, "http://bare")],
                         [plain_job])
        self.assertEqual([j.id for j in models.jobs_for_worker(self.conn, "http://sim")],
                         [sim_job, plain_job])
        self.assertEqual(models.get_worker(self.conn, "http://sim").environments,
                         {"sim": {"os": "x"}})

    def test_jobs_of_missing_workers_become_errors(self):
        models.save_worker(self.conn, "http://alive", "busy")
        models.save_worker(self.conn, "http://gone", "busy")
        _, alive_job = self.queue()
        report_id, gone_job = self.queue("b.rst")
        models.claim(self.conn, alive_job, "http://alive")
        models.claim(self.conn, gone_job, "http://gone")

        # Only "alive" has sent a keepalive recently
        with self.conn:
            self.conn.execute(
                "UPDATE workers SET last_keepalive = ? WHERE url = 'http://gone'",
                ((models.utcnow() - timedelta(minutes=10)).isoformat(sep=" "),),
            )

        self.assertEqual(models.reap_lost_jobs(self.conn, self.root), {"http://gone"})
        self.assertIsNotNone(models.get_job(self.conn, alive_job))
        self.assertIsNone(models.get_job(self.conn, gone_job))
        self.assertEqual(store.load_run(self.root, report_id, gone_job)["outcome"], "error")

    def test_cleanup_finished_removes_stale_rows(self):
        report_id, run_id = self.queue()
        # Simulate a crash after run.json was written but before the delete
        store.update_run(self.root, report_id, run_id, outcome="pass")
        models.cleanup_finished(self.conn, self.root)
        self.assertIsNone(models.get_job(self.conn, run_id))


class FlaskSession:
    """Lets the worker's ServerClient talk to a Flask test client"""

    def __init__(self, client, server_url):
        self.client = client
        self.server_url = server_url

    def get(self, url, params=None, headers=None):
        return Response(self.client.get(url[len(self.server_url):],
                                        query_string=params, headers=headers))

    def post(self, url, json=None, headers=None):
        return Response(self.client.post(url[len(self.server_url):],
                                         json=json, headers=headers))


class Response:
    def __init__(self, response):
        self.status_code = response.status_code
        self._response = response

    def json(self):
        return self._response.get_json()

    def raise_for_status(self):
        assert self.status_code < 400, self.status_code


class FailingSession(FlaskSession):
    """A FlaskSession whose posts to paths ending in `suffix` answer
    `status` instead: after the first `after` of them, `times` times"""

    def __init__(self, client, server_url, suffix, status, times=1, after=0):
        super().__init__(client, server_url)
        self.suffix, self.status, self.times, self.after = suffix, status, times, after
        self.seen = self.failed = 0
        self.posted = []  # the paths posted to (answered by the server)

    def post(self, url, json=None, headers=None):
        if url.endswith(self.suffix):
            self.seen += 1
            if self.seen > self.after and self.failed < self.times:
                self.failed += 1
                return Failed(self.status)
        self.posted.append(url[len(self.server_url):])
        return super().post(url, json=json, headers=headers)


class Failed:
    def __init__(self, status_code):
        self.status_code = status_code

    def json(self):
        return {"error": f"failed with {self.status_code}"}

    def raise_for_status(self):
        assert self.status_code < 400, self.status_code


class TestWorkerAgainstServer(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "reports"
        self.root.mkdir()

        # A git workspace whose rvts hold a sim/lm tree and a plain one
        gitdir = self.gitdir = self.tmp / "repo"
        write_tree(gitdir / "rvts", {
            "core.rst": ROOT_CORE,
            "BRA/tc.rst": doc("Pressure :req:`R2`", rvt("(Verify (under-limit? 5)) (Wait 1)")),
            "BRA/modes.rst": doc("Modes :req:`R1` :req:`R2`", rvt(
                '(variations "mode level" ["low" [:low 1] "high" [:high 50]]) '
                "(Verify (under-limit? level))")),
            "BRA/scoped.rst": doc(
                rvt('(variations "level" ["low" [1] "high" [50]])'),
                rvt("(Verify level > 0)", title="Level is positive"),
                ".. rvt-variant::\n   :variations: high\n\n   High only: the level is high.\n\n"
                + textwrap.indent(rvt("(Verify level = 50)", title="Level is high"), "   ")),
            "BRA/pre.rst": rvt('(Precondition "Low" (under-limit? 1)) (Wait 0)'),
            "BRA/snap.rst": rvt('(StartLM {:start :high-gate}) (AttachTrajectory "state") '
                                '(AttachTrajectory "state")'),
            "BRA/unmet.rst": rvt('(Precondition "High" (under-limit? 50)) (Wait 0)'),
            "plain/core.rst": "(environments) (uut)",
            "plain/fail.rst": FAILING,
            "plain/pass.rst": PASSING,
            "plain/lint.rst": "(Wait 1) (Precondition \"late\" (Wait 2))",
            "plain/unknown.rst": rvt("(Verify nope = 1) (- 1 1)"),
            "LIB/core.rst": "(def limit 99)",
            "BRA/imports.rst": "(import LIB) (Verify (under-limit? 50))",
        })
        gitutil.create_repo(gitdir)
        self.branch = next(iter(find_worktrees(gitdir / "rvts")))

        app = create_app(DB_PATH=self.tmp / "test.db", REPORTS_PATH=self.root,
                         WORKSPACE_PATH=gitdir / "rvts", TESTING=True)
        with connect(app.config["DB_PATH"]) as conn:
            init_db(conn)
        self.http = app.test_client()

        self.simdir = self.tmp / "sim"
        self.client = ServerClient("http://server", "http://w1",
                                   session=FlaskSession(self.http, "http://server"))
        self.worker = Worker(self.client, Host.from_config(
            {"environments": {"sim": {"workdir": str(self.simdir)}}}))
        self.worker.check_in(started=True)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def commit(self, files):
        """Write `files` into the workspace and check them in: reports run
        only what is checked in"""
        write_tree(self.gitdir / "rvts", files)
        gitutil.check_output_no_stderr(["git", "add", "-A"], cwd=self.gitdir)
        gitutil.check_output_no_stderr(["git", "commit", "-q", "-m", "More scripts"], cwd=self.gitdir)

    def queue(self, script, **kw):
        response = self.http.post("/runner/jobs", json={
            "workspace": self.branch, "script": script, **kw})
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()

    def test_worker_runs_queued_script(self):
        ids = self.queue("plain/fail.rst")
        self.assertEqual(self.worker.work_once(), "fail")
        self.assertIsNone(self.worker.work_once())

        run = store.load_run(self.root, ids["report_id"], ids["run_id"])
        self.assertEqual(run["outcome"], "fail")
        self.assertIn("started", run)
        events = store.read_events(self.root, ids["report_id"], ids["run_id"])
        self.assertEqual(events[0]["kind"], "procedure_begin")
        self.assertEqual(events[-1], {**events[-1], "kind": "procedure_end", "outcome": "fail"})
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))

        page = self.http.get(f"/reports/{ids['report_id']}/runs/{ids['run_id']}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"(Verify 1 = 2) failed: 1 = 2", page.data)
        self.assertIn(b"6 | (Verify 1 = 2)\n  | ^^^^^^^^^^^^^^", page.data)  # where
        self.assertIn(b'class="result pass', page.data)
        self.assertIn(b'class="result fail', page.data)
        self.assertIn(b'class="result not-run', page.data)

    def test_installs_uut_once_and_records_it(self):
        ids = self.queue("BRA/tc.rst", uut_versions={"lm": "LUM099"})
        self.assertEqual(self.worker.work_once(), "pass")
        run = store.load_run(self.root, ids["report_id"], ids["run_id"])
        self.assertEqual(run["environment"], "sim")
        self.assertEqual(run["installed"]["lm"]["id"], "LUM099")
        self.assertEqual(run["installed"]["lm"]["action"], "installed")
        self.assertEqual(run["fingerprint"]["environment"], "sim")

        # Same version again is kept, a different one is installed
        self.http.post(f"/reports/{ids['report_id']}/runs/{ids['run_id']}/rerun")
        self.worker.work_once()
        latest = store.list_runs(self.root, ids["report_id"])[-1]
        self.assertEqual(latest["installed"]["lm"]["action"], "kept")
        self.assertEqual(latest["uut_versions"], run["uut_versions"])

        self.queue("BRA/tc.rst", uut_versions={"lm": "LUM210"})
        self.worker.work_once()
        self.assertEqual(LunarModule().installed_version(Sim(workdir=self.simdir)).id, "LUM210")

    def test_worker_keeps_chain_definitions_over_imports(self):
        ids = self.queue("BRA/imports.rst")
        # LIB's limit (99) would let 50 pass; the chain's 10 must win
        self.assertEqual(self.worker.work_once(), "fail")
        run = store.load_run(self.root, ids["report_id"], ids["run_id"])
        self.assertEqual(run["imports"], ["LIB/core.rst"])

    def test_warm_job_runs_before_older_cold_one(self):
        self.commit({
            "BRA/core.rst": "(defn mode? [m] (= (.mission lm) m))",
            "BRA/cold.rst": '(Precondition "x" (mode? :x)) (Wait 1)',
            "BRA/warm.rst": '(Precondition "extended" (mode? :extended)) (Wait 1)',
        })
        # LUM210 installed, booted for an extended mission
        env = self.worker.host.environments["sim"]
        lm = self.worker.host.uuts["lm"]
        lm.install(lm.list_versions()[-1], env)
        lm.handle(None, env).boot({edn.Keyword("mission"): edn.Keyword("extended")})

        cold = self.queue("BRA/cold.rst")
        warm = self.queue("BRA/warm.rst")
        self.assertEqual(self.worker.work_once(), "pass")
        warm_run = store.load_run(self.root, warm["report_id"], warm["run_id"])
        self.assertEqual(warm_run["mode"], "precondition")

        # The cold job was probed and released: no events, back in the queue
        cold_run = store.load_run(self.root, cold["report_id"], cold["run_id"])
        self.assertIsNone(cold_run["outcome"])
        self.assertEqual(cold_run["probes"], 1)
        self.assertEqual(store.read_events(self.root, cold["report_id"], cold["run_id"]), [])

        # Nothing else is warm, so it is forced: a fresh boot can't be :x
        self.assertEqual(self.worker.work_once(), "blocked")
        cold_run = store.load_run(self.root, cold["report_id"], cold["run_id"])
        self.assertEqual((cold_run["outcome"], cold_run["mode"]), ("blocked", "force"))

    def test_probe_releases_when_uut_version_not_installed(self):
        ids = self.queue("BRA/tc.rst")
        job = self.client.claim(ids["run_id"])
        self.assertEqual(self.worker.run_job(job, "probe"), "released")
        self.assertEqual(models.find_jobs(connect(self.tmp / "test.db"), "pending")[0].id,
                         ids["run_id"])

    def test_worker_without_environment_skips_sim_jobs(self):
        bare = Worker(ServerClient("http://server", "http://bare",
                                   session=self.client.session), Host())
        bare.check_in(started=True)
        self.queue("BRA/tc.rst")
        self.assertIsNone(bare.work_once())
        self.assertEqual(self.worker.work_once(), "pass")

    def test_queue_rejects_lint_errors(self):
        response = self.http.post("/runner/jobs", json={
            "workspace": self.branch, "script": "plain/lint.rst"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("must come before the first step", response.get_json()["errors"][0])

    def test_only_holder_can_report(self):
        ids = self.queue("plain/pass.rst")
        self.assertIsNotNone(self.client.claim(ids["run_id"]))
        response = self.http.post(f"/runner/jobs/{ids['run_id']}/complete",
                                  json={"worker_url": "http://w2", "outcome": "pass"})
        self.assertEqual(response.status_code, 409)

    def test_restarted_worker_errors_its_jobs(self):
        ids = self.queue("plain/pass.rst")
        self.client.claim(ids["run_id"])
        self.worker.check_in(started=True)
        run = store.load_run(self.root, ids["report_id"], ids["run_id"])
        self.assertEqual(run["outcome"], "error")

    def test_rerun_adds_run_to_same_report(self):
        ids = self.queue("plain/pass.rst")
        self.worker.work_once()
        response = self.http.post(f"/reports/{ids['report_id']}/runs/{ids['run_id']}/rerun")
        self.assertEqual(response.status_code, 302)

        runs = store.list_runs(self.root, ids["report_id"])
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[1]["closure_hash"], runs[0]["closure_hash"])
        self.assertEqual(store.read_closure(self.root, ids["report_id"], runs[1]["id"]),
                         {"plain/core.rst": rvt("(environments) (uut)"),
                          "core.rst": ROOT_CORE,
                          "plain/pass.rst": PASSING})

        report_page = self.http.get(f"/reports/{ids['report_id']}")
        self.assertEqual(report_page.status_code, 200)
        self.assertIn(b"pending", report_page.data)

    def drift(self, worker, platform="something else"):
        """Make `worker`'s sim report a different fingerprint from now on"""
        sim = worker.host.environments["sim"]
        original = type(sim).fingerprint
        sim.fingerprint = lambda: {**original(sim), "platform": platform}
        worker.check_in()

    def test_identity_is_recorded_and_an_identical_rerun_matches_it(self):
        ids = self.queue("BRA/tc.rst")
        self.worker.work_once()
        run = store.load_run(self.root, ids["report_id"], ids["run_id"])
        self.assertEqual(run["fingerprint"]["environment"], "sim")
        self.assertIn("version", run["fingerprint"]["framework"])
        self.assertEqual(run["fingerprint_hash"], models.fingerprint_hash(run["fingerprint"]))
        self.assertEqual(len(run["identity"]), 64)

        # A worker whose sim differs can't take the pinned rerun
        other = Worker(ServerClient("http://server", "http://w2",
                                    session=FlaskSession(self.http, "http://server")),
                       Host.from_config({"environments": {"sim": {"workdir": str(self.simdir)}}}))
        other.check_in(started=True)
        self.drift(other)
        self.http.post(f"/reports/{ids['report_id']}/runs/{ids['run_id']}/rerun")
        self.assertIsNone(other.work_once())

        self.assertEqual(self.worker.work_once(), "pass")
        first, again = store.list_runs(self.root, ids["report_id"])
        self.assertEqual(again["rerun_of"], first["id"])
        self.assertEqual(again["identity"], first["identity"])
        self.assertNotIn("non_identical", again)

    def test_a_drifted_environment_refuses_the_rerun_unless_forced(self):
        ids = self.queue("BRA/tc.rst")
        self.worker.work_once()
        self.drift(self.worker)
        url = f"/reports/{ids['report_id']}/runs/{ids['run_id']}/rerun"

        page = self.http.post(url)
        self.assertEqual(page.status_code, 409)
        text = page.get_data(True)
        self.assertIn("can&#39;t be repeated exactly", text)
        self.assertIn("http://w1", text)
        self.assertIn('<td class="ui-mono">platform</td>', text)
        self.assertIn("something else", text)
        self.assertEqual(len(store.list_runs(self.root, ids["report_id"])), 1)

        self.assertEqual(self.http.post(url, data={"force": "1"}).status_code, 302)
        self.assertEqual(self.worker.work_once(), "pass")
        first, forced = store.list_runs(self.root, ids["report_id"])
        self.assertTrue(forced["non_identical"])
        self.assertNotEqual(forced["identity"], first["identity"])
        page = self.http.get(f"/reports/{ids['report_id']}/runs/{forced['id']}")
        self.assertIn("Not identical", page.get_data(True))

    def test_blocks_attach_files_to_their_run(self):
        ids = self.queue("BRA/snap.rst")
        self.assertEqual(self.worker.work_once(), "pass")
        self.assertEqual(store.list_files(self.root, ids["report_id"], ids["run_id"]),
                         ["state-2.csv", "state-2.svg", "state.csv",
                          "state.svg"])  # a taken name is numbered

        base = f"/reports/{ids['report_id']}/runs/{ids['run_id']}"
        page = self.http.get(base).get_data(True)
        self.assertIn(f'href="{base}/files/state.csv"', page)
        self.assertEqual(page.count('class="attachments'), 2)  # one per step
        # a plugin's directive in the report's document lists them too
        self.http.post(f"/reports/{ids['report_id']}/source",
                       data={"source": ".. attached-files::\n"})
        document = self.http.get(f"/reports/{ids['report_id']}").get_data(True)
        self.assertIn(f'href="{base}/files/state.csv"', document)
        self.assertIn('class="attached-files', document)
        snapshot = self.http.get(f"{base}/files/state.csv")
        self.assertEqual(snapshot.status_code, 200)
        self.assertTrue(snapshot.get_data(True).startswith("t_s,downrange_m,altitude_m"))
        self.assertEqual(self.http.get(f"{base}/files/../run.json").status_code, 404)

    def failing_worker(self, suffix, status, observers=(), **kw):
        session = FailingSession(self.http, "http://server", suffix, status, **kw)
        worker = Worker(ServerClient("http://server", "http://w1", session=session),
                        self.worker.host, observers)
        return worker, session

    def worker_status(self):
        with connect(self.tmp / "test.db") as conn:
            return models.get_worker(conn, "http://w1").status

    def job_status(self, job_id):
        with connect(self.tmp / "test.db") as conn:
            return models.get_job(conn, job_id).status

    def test_a_job_the_server_took_back_is_abandoned(self):
        ids = self.queue("plain/pass.rst")
        worker, session = self.failing_worker("/events", 409, times=99, after=1)
        self.assertEqual(worker.work_once(), LOST)
        self.assertFalse([p for p in session.posted if p.endswith("/complete")])
        self.assertEqual(self.worker_status(), "available")
        self.assertIsNone(store.load_run(self.root, ids["report_id"], ids["run_id"])
                          .get("outcome"))

    def test_a_job_the_server_took_back_runs_no_more_steps(self):
        self.queue("plain/fail.rst")  # (Wait 1) (Verify 1 = 2) (Wait 2)
        seen = Recorder()
        worker, _ = self.failing_worker("/events", 409, times=99, after=1, observers=[seen])
        self.assertEqual(worker.work_once(), LOST)
        # taken back at the first event after procedure_begin: no step runs
        self.assertEqual([kind for kind, _ in seen.events].count("step_start"), 0)

    def test_a_job_taken_back_while_attaching_stops_at_the_next_event(self):
        class Server:
            def attach(self, job_id, name, data):
                raise JobLost(job_id)

            def post_events(self, job_id, events):
                pass

        observer = worker_module.ReportObserver(Server(), "j1")
        with self.assertRaises(JobLost):
            observer.on_attach("log.txt", b"x")
        with self.assertRaises(JobLost):  # a block that caught it can't hide it
            observer.on_call_end(passed=True)

    def test_events_the_server_missed_are_sent_again(self):
        ids = self.queue("plain/pass.rst")
        worker, session = self.failing_worker("/events", 500, after=1)
        self.assertEqual(worker.work_once(), "pass")
        self.assertEqual(session.failed, 1)
        events = store.read_events(self.root, ids["report_id"], ids["run_id"])
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        self.assertEqual(events[-1]["kind"], "procedure_end")

    def test_a_job_that_cannot_start_goes_back_to_the_queue(self):
        ids = self.queue("plain/pass.rst")
        worker, _ = self.failing_worker("/start", 500)
        with self.assertRaises(AssertionError):  # the test session's HTTP error
            worker.work_once()
        self.assertEqual(self.job_status(ids["run_id"]), "pending")
        self.assertEqual(self.worker_status(), "available")
        self.assertEqual(worker.work_once(), "pass")

    def test_completing_is_retried(self):
        ids = self.queue("plain/pass.rst")
        worker, session = self.failing_worker("/complete", 500, times=2)
        with mock.patch.object(worker_module, "RETRY_DELAYS", (0, 0, 0)):
            self.assertEqual(worker.work_once(), "pass")
        self.assertEqual(session.failed, 2)
        run = store.load_run(self.root, ids["report_id"], ids["run_id"])
        self.assertEqual(run["outcome"], "pass")

    def test_only_the_worker_holding_a_job_attaches_to_it(self):
        ids = self.queue("plain/pass.rst")
        other = ServerClient("http://server", "http://w2",
                             session=FlaskSession(self.http, "http://server"))
        with self.assertRaises(JobLost):
            other.attach(ids["run_id"], "x.txt", b"x")
        self.assertEqual(store.list_files(self.root, ids["report_id"], ids["run_id"]), [])

    def test_fingerprint_diff(self):
        self.assertEqual(
            models.fingerprint_diff({"a": 1, "f": {"git": "x", "dev": False}},
                                    {"a": 1, "f": {"git": "y"}, "b": 2}),
            [("b", None, 2), ("f.dev", False, None), ("f.git", "x", "y")])

    def test_queue_and_reports_pages(self):
        self.queue("plain/pass.rst")
        self.assertEqual(self.http.get("/runner/").status_code, 200)
        self.assertEqual(self.http.get("/reports/").status_code, 200)

    def test_viewer_links_to_queue_dialog(self):
        page = self.http.get(f"/workspace/{self.branch}/view?path=BRA/modes.rst")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"under-limit?", page.data)
        self.assertIn(b'action="/runner/new"', page.data)
        self.assertIn(b'name="script" value="BRA/modes.rst"', page.data)
        details = page.data.split(b"data-ed-details-dialog")[1].split(b"</dialog>")[0]
        self.assertIn(b"<td>low</td>", details)  # every variation, as All is shown
        self.assertIn(b"<td>high</td>", details)

        page = self.http.get(f"/workspace/{self.branch}/view?path=plain/lint.rst")
        self.assertIn(b"must come before the first step", page.data)
        self.assertNotIn(b"/runner/new", page.data)

        # Static analysis: shown by the statement, with the name marked
        page = self.http.get(f"/workspace/{self.branch}/view?path=plain/unknown.rst")
        self.assertIn(b'aria-label="1 error, 1 warning"', page.data)  # counted by the breadcrumbs
        self.assertIn(b"can't be queued until they are fixed", page.data)  # in its dialog
        inline = page.data.split(b'class="diagnostic error')[1]
        self.assertIn(b"unknown name nope", inline)
        self.assertRegex(inline, rb"\| +\^\^\^\^")  # the name marked
        self.assertIn(b"the value of (- 1 1) is not used", page.data)

    def dialog(self, **params):
        return self.http.get("/runner/new", query_string={
            "workspace": self.branch, **params})

    def test_dialog_defaults_to_everything_runnable(self):
        page = self.dialog(requirement="R1")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"BRA/modes.rst", page.data)
        self.assertIn(b"mode=:low", page.data)
        self.assertIn(b"Queue 2 runs", page.data)

    def test_dialog_filter_and_ticks_narrow_the_runs(self):
        base = {"requirement": "R1", "configured": "1", "environment": "sim",
                "variation": ["BRA/modes.rst::low", "BRA/modes.rst::high"]}
        one_run = r"Queue 1 run\s*<"
        self.assertRegex(self.dialog(**base, filter="(= mode :high)").get_data(True),
                         one_run)
        self.assertRegex(self.dialog(**{**base, "variation": [
            "BRA/modes.rst::low"]}).get_data(True), one_run)
        page = self.dialog(**base, filter="(= mood :high)")
        self.assertIn(b"unknown symbol mood", page.data)

    def test_dialog_skips_scripts_without_selected_environment(self):
        page = self.dialog(requirement="R2", configured="1")  # no environment ticked
        self.assertIn(b"supports none of the selected environments", page.data)
        self.assertIn(b"disabled", page.data)

    def queue_requirements(self, **form):
        response = self.http.post("/runner/queue", data={
            "workspace": self.branch, "configured": "1", "environment": "sim", **form})
        self.assertEqual(response.status_code, 302, response.data)
        return response.headers["Location"].rstrip("/").split("/")[-1]

    def test_queue_by_requirement_runs_variations_and_rolls_up(self):
        report_id = self.queue_requirements(
            requirement=["R1", "R2"],
            variation=["BRA/modes.rst::low", "BRA/modes.rst::high"])
        outcomes = [self.worker.work_once() for _ in range(3)]
        self.assertEqual(sorted(outcomes), ["fail", "pass", "pass"])

        runs = store.list_runs(self.root, report_id)
        by_variation = {(r["variation"] or {}).get("name"): r for r in runs}
        self.assertEqual(by_variation["high"]["variation"]["values"],
                         {"mode": ":high", "level": "50"})
        self.assertEqual(by_variation["high"]["outcome"], "fail")
        self.assertEqual(by_variation[None]["script"], "BRA/tc.rst")

        report = store.load_report(self.root, report_id)
        rows = rollup.combinations(report, runs, lambda run: "pending")
        colors = {r["id"]: r["color"] for r in rollup.requirement_rollup(report, rows)}
        self.assertEqual(colors, {"R1": "red", "R2": "red"})

        page = self.http.get(f"/reports/{report_id}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b">Red<", page.data)

    def test_blocks_limited_to_variations(self):
        view = f"/workspace/{self.branch}/view?path=BRA/scoped.rst"
        page = self.http.get(view).get_data(True)
        self.assertIn("Only for", page)
        self.assertNotIn("Skipped for", page)
        self.assertIn("High only", page)
        self.assertIn('<span class="ed-variant__label">Only for</span> <code>high</code>', page)  # a variant card
        page = self.http.get(view + "&variation=low").get_data(True)
        self.assertNotIn("High only", page)  # the variant's prose and block
        self.assertNotIn("Level is high", page)
        page = self.http.get(view + "&variation=high").get_data(True)
        self.assertNotIn("Skipped for", page)
        details = page.split("data-ed-details-dialog")[1].split("</dialog>")[0]
        self.assertIn('<tr class="ui-row--selected"><td>high</td>', details)
        self.assertNotIn("<td>low</td>", details)  # only the selected one
        self.assertIn("<strong>Level is positive</strong>", page)

        report_id = self.queue_requirements(
            script="BRA/scoped.rst",
            variation=["BRA/scoped.rst::low", "BRA/scoped.rst::high"])
        self.assertEqual([self.worker.work_once() for _ in range(2)],
                         ["pass", "pass"])
        for run in store.list_runs(self.root, report_id):
            page = self.http.get(f"/reports/{report_id}/runs/{run['id']}")
            steps = page.get_data(True).count('class="step docutils')
            self.assertEqual(steps, {"low": 1, "high": 2}[run["variation"]["name"]])
            summary = page.get_data(True).split('<strong>Level is positive</strong>')[1]
            summary = summary.split("</summary>")[0]
            self.assertIn("ui-outcome--pass", summary)
            self.assertRegex(summary, r'class="duration">\d+ ms<')
            self.assertRegex(page.get_data(True),
                             r'class="result pass docutils container">\n<p><span class="duration">'
                             r'\d+ ms<')

    def test_preconditions_show_like_titled_blocks(self):
        for script, outcome, states in [("BRA/pre.rst", "pass", ["true"]),
                                        ("BRA/unmet.rst", "blocked", ["false"])]:
            ids = self.queue(script)
            self.assertEqual(self.worker.work_once(), outcome)
            page = self.http.get(
                f"/reports/{ids['report_id']}/runs/{ids['run_id']}").get_data(True)
            block = page.split('<details class="precondition collapsible"')[1]
            self.assertEqual(block.startswith(" open>"), outcome != "pass", script)
            summary, body = block.split("</details>")[0].split("</summary>", 1)
            self.assertIn('class="duration"', summary)
            self.assertNotIn("<pre", summary)  # output stays inside
            phases = [s.split(" docutils")[0] for s in body.split('class="result ')[1:]]
            self.assertEqual(phases, states, script)

    def new_report(self, name="Build 7", version="LUM099"):
        """A report on lm `version` (as if its first tests had set it), or
        on no versions yet if `version` is None"""
        response = self.http.post("/reports/new", data={
            "name": name, "workspace": self.branch})
        self.assertEqual(response.status_code, 302, response.get_data(True))
        report_id = response.headers["Location"].rstrip("/").split("/")[-1]
        if version:
            store.update_report(self.root, report_id, uut_versions={
                "lm": asdict(LunarModule().find_version(version))})
        return report_id

    def add(self, report_id, **form):
        response = self.http.post("/runner/queue", data={
            "report": report_id, "configured": "1", "environment": "sim", **form})
        self.assertEqual(response.status_code, 302, response.get_data(True))
        self.assertTrue(response.headers["Location"].endswith(report_id))

    def track_untested(self):
        """R9 is in the requirements database, but no script references it"""
        from automationv3.framework.requirement import Requirement
        from automationv3.services.requirements import models as requirement_models
        with connect(self.tmp / "test.db") as conn:
            requirement_models.insert(conn, [Requirement("R9", "Brakes shall not fade.",
                                                         "BRK")])

    def test_requirements_without_tests_are_tracked_until_scripts_reference_them(self):
        self.track_untested()
        report_id = self.new_report()
        dialog = self.http.get("/runner/new", query_string={
            "report": report_id, "requirement": "R9"}).get_data(True)
        self.assertIn("without tests yet", dialog)
        self.assertIn("Track 1 requirement in the report", dialog)
        self.add(report_id, requirement="R9")

        report = store.load_report(self.root, report_id)
        self.assertEqual(report["requirements"], {"R9": []})
        self.assertEqual(report["requirement_snapshots"]["R9"]["subsystem"], "BRK")
        self.assertEqual(store.list_runs(self.root, report_id), [])
        (r9,) = rollup.requirement_rollup(report, [])
        self.assertEqual(r9["color"], "untested")
        overview = self.http.get(f"/reports/{report_id}").get_data(True)
        self.assertIn("No script covers it yet.", overview)
        self.assertIn("Update tests", overview)
        self.assertIn("<em>no tests yet</em>", overview)

        # A script is written for it: updating the report's tests runs it
        self.commit({
            "BRA/fade.rst": doc("Fade :req:`R9`", rvt("(Verify (under-limit? 5))"))})
        dialog = self.http.get("/runner/new", query_string={
            "report": report_id, "requirement": "R9"}).get_data(True)
        self.assertIn("Add 1 run to the report", dialog)
        self.add(report_id, requirement="R9")
        self.assertEqual(self.worker.work_once(), "pass")
        report = store.load_report(self.root, report_id)
        self.assertEqual(report["requirements"], {"R9": ["BRA/fade.rst"]})
        rows = rollup.combinations(report, store.list_runs(self.root, report_id),
                                   lambda run: "pending")
        self.assertEqual(rollup.requirement_rollup(report, rows)[0]["color"], "green")

    def test_a_new_report_can_track_requirements_alone(self):
        self.track_untested()
        response = self.http.post("/runner/queue", data={
            "workspace": self.branch, "requirement": "R9"})
        self.assertEqual(response.status_code, 302, response.get_data(True))
        report_id = response.headers["Location"].rstrip("/").split("/")[-1]
        report = store.load_report(self.root, report_id)
        self.assertEqual((report["requirements"], report["uut_versions"]), ({"R9": []}, {}))

        # Its first runs give it its UUT versions
        self.add(report_id, requirement="R1", variation=["BRA/modes.rst::low"],
                 **{"version-lm": "LUM099"})
        self.assertEqual(store.load_report(self.root, report_id)["uut_versions"]["lm"]["id"],
                         "LUM099")
        page = self.http.get(f"/reports/{report_id}").get_data(True)
        self.assertNotIn("also lm", page)

    def test_nothing_to_run_or_track_is_refused(self):
        response = self.http.post("/runner/queue", data={
            "workspace": self.branch, "script": "plain/lint.rst"})
        self.assertIn("Nothing to run", response.get_data(True))
        self.assertEqual(store.list_reports(self.root), [])

    def test_subsystem_links_keep_the_chosen_report(self):
        self.track_untested()
        report_id = self.new_report()
        page = self.http.get("/requirements/", query_string={
            "workspace": self.branch, "report": report_id}).get_data(True)
        self.assertIn(f"/requirements/?subsystem=BRK&amp;workspace={self.branch}"
                      f"&amp;report={report_id}", page)
        page = self.http.get("/requirements/").get_data(True)
        self.assertIn(f"/requirements/?subsystem=BRK&amp;workspace={self.branch}\"", page)

    def test_every_requirement_can_be_picked(self):
        self.track_untested()
        page = self.http.get("/requirements/", query_string={
            "workspace": self.branch, "subsystem": "BRK"}).get_data(True)
        self.assertIn('value="R9"', page)
        self.assertNotIn("disabled", page.split('value="R9"')[1].split(">")[0])
        self.assertIn("Select all", page)

    def test_a_report_grows_by_requirements_and_single_tests(self):
        report_id = self.new_report()
        report = store.load_report(self.root, report_id)
        self.assertEqual((report["name"], report["workspace"]), ("Build 7", self.branch))
        self.assertEqual(report["uut_versions"]["lm"]["id"], "LUM099")
        self.assertIn("Nothing added yet", self.http.get(f"/reports/{report_id}").get_data(True))

        # A requirement adds every linked test and is tracked
        self.add(report_id, requirement="R1",
                 variation=["BRA/modes.rst::low", "BRA/modes.rst::high"])
        # A single test is added on its own: its requirement R2 isn't tracked
        self.add(report_id, script="BRA/tc.rst")
        report = store.load_report(self.root, report_id)
        self.assertEqual(list(report["requirements"]), ["R1"])
        self.assertEqual([a["requirements"] for a in report["additions"]], [["R1"], []])
        self.assertEqual(sorted(s["script"] for s in report["scripts"]),
                         ["BRA/modes.rst", "BRA/tc.rst"])
        runs = store.list_runs(self.root, report_id)
        self.assertEqual(len(runs), 3)
        self.assertEqual({r["uut_versions"]["lm"]["id"] for r in runs}, {"LUM099"})

        self.worker.work_until_idle()
        rows = rollup.combinations(report, store.list_runs(self.root, report_id),
                                   lambda run: "pending")
        (r1,) = rollup.requirement_rollup(report, rows)
        self.assertEqual((r1["id"], r1["passed"], r1["total"]), ("R1", 1, 2))

        page = self.http.get(f"/reports/{report_id}").get_data(True)
        self.assertIn("Build 7", page)
        self.assertIn(f"report={report_id}", page)  # the Add actions
        history = self.http.get(f"/reports/{report_id}/history").get_data(True)
        self.assertIn("Additions", history)

    def test_adding_leaves_out_what_already_passed(self):
        report_id = self.new_report()
        self.add(report_id, script="BRA/tc.rst")
        self.assertEqual(self.worker.work_once(), "pass")

        dialog = self.http.get("/runner/new", query_string={
            "report": report_id, "script": "BRA/tc.rst"}).get_data(True)
        self.assertIn("Run again what already passed", dialog)
        self.assertIn("Add 0 runs to the report", dialog)
        response = self.http.post("/runner/queue", data={
            "report": report_id, "configured": "1", "environment": "sim",
            "script": "BRA/tc.rst"})
        self.assertIn("Nothing to run", response.get_data(True))

        self.add(report_id, script="BRA/tc.rst", rerun="BRA/tc.rst")
        self.assertEqual(len(store.list_runs(self.root, report_id)), 2)

    def test_the_first_tests_added_set_the_reports_versions(self):
        report_id = self.new_report(version=None)
        self.assertEqual(store.load_report(self.root, report_id)["uut_versions"], {})
        self.assertNotIn("version-lm", self.http.get("/reports/new").get_data(True))
        self.add(report_id, script="BRA/tc.rst", **{"version-lm": "LUM099"})
        report = store.load_report(self.root, report_id)
        self.assertEqual(report["uut_versions"]["lm"]["id"], "LUM099")

        # Later additions run on the report's versions: no picking another
        dialog = self.http.get("/runner/new", query_string={
            "report": report_id, "script": "BRA/modes.rst"}).get_data(True)
        self.assertIn("The report's version", dialog)
        self.assertNotIn('name="version-lm"', dialog)
        self.add(report_id, script="BRA/modes.rst", variation=["BRA/modes.rst::low"],
                 **{"version-lm": "LUM210"})
        versions = {r["uut_versions"]["lm"]["id"] for r in store.list_runs(self.root, report_id)}
        self.assertEqual(versions, {"LUM099"})

    def test_the_header_shows_only_the_uuts_the_runs_use(self):
        report_id = self.new_report()
        store.update_report(self.root, report_id, uut_versions={
            **store.load_report(self.root, report_id)["uut_versions"],
            "rover": {"id": "2.0.0", "digest": "x"}})
        self.add(report_id, script="BRA/tc.rst")
        page = self.http.get(f"/reports/{report_id}").get_data(True)
        self.assertIn("lm LUM099", page)
        self.assertNotIn("rover 2.0.0", page)

    def test_changing_versions_outdates_runs_until_they_are_brought_up_to_date(self):
        report_id = self.new_report()
        self.add(report_id, script="BRA/tc.rst")
        self.assertEqual(self.worker.work_once(), "pass")
        (old,) = store.list_runs(self.root, report_id)

        form = self.http.get(f"/reports/{report_id}/versions",
                             query_string={"version-lm": "LUM210"}).get_data(True)
        self.assertIn("<strong>1</strong> combination will be outdated", form)
        partial = self.http.get(f"/reports/{report_id}/versions",  # as htmx asks for it
                                query_string={"version-lm": "LUM210"},
                                headers={"HX-Request": "true"})
        self.assertEqual(partial.status_code, 200)
        self.assertIn("<strong>1</strong> combination will be outdated", partial.get_data(True))
        response = self.http.post(f"/reports/{report_id}/versions",
                                  data={"version-lm": "LUM210"})
        self.assertEqual(response.status_code, 302, response.get_data(True))
        report = store.load_report(self.root, report_id)
        self.assertEqual(report["uut_versions"]["lm"]["id"], "LUM210")
        self.assertEqual(len(store.list_runs(self.root, report_id)), 1)  # nothing queued

        (row,) = rollup.combinations(report, [old], lambda run: "pending")
        self.assertEqual((row["state"], row["outdated"]), ("outdated", {"lm": "LUM099"}))
        page = self.http.get(f"/reports/{report_id}").get_data(True)
        self.assertIn(": pass on lm LUM099, not the report's versions", page)
        self.assertIn("1 outdated", page)
        self.assertEqual(report_runs.passed_combinations(self.root, report_id), {})
        dialog = self.http.get("/runner/new", query_string={
            "report": report_id, "script": "BRA/tc.rst"}).get_data(True)
        self.assertIn("Add 1 run to the report", dialog)

        # Rerun brings it up to date: the same closure, on the report's versions
        run_page = self.http.get(f"/reports/{report_id}/runs/{old['id']}").get_data(True)
        self.assertIn("Rerun on lm LUM210", run_page)
        self.http.post(f"/reports/{report_id}/runs/{old['id']}/rerun")
        new = store.list_runs(self.root, report_id)[-1]
        self.assertEqual(new["uut_versions"]["lm"]["id"], "LUM210")
        self.assertEqual(new["updated_from"]["lm"]["id"], "LUM099")
        self.assertEqual(self.worker.work_once(), "pass")
        rows = rollup.combinations(store.load_report(self.root, report_id),
                                   store.list_runs(self.root, report_id), lambda run: "x")
        self.assertEqual([r["state"] for r in rows], ["pass"])

    def test_versions_stay_while_runs_are_in_progress_or_frozen(self):
        report_id = self.new_report()
        self.add(report_id, script="BRA/tc.rst")
        response = self.http.post(f"/reports/{report_id}/versions",
                                  data={"version-lm": "LUM210"})
        self.assertEqual(response.status_code, 409)
        self.assertIn("in progress", response.get_data(True))
        self.worker.work_once()
        store.set_frozen(self.root, report_id, True)
        response = self.http.post(f"/reports/{report_id}/versions",
                                  data={"version-lm": "LUM210"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(store.load_report(self.root, report_id)["uut_versions"]["lm"]["id"],
                         "LUM099")

    def test_add_to_report_from_requirements_and_viewer(self):
        report_id = self.new_report()
        page = self.http.get("/requirements/", query_string={
            "workspace": self.branch, "report": report_id}).get_data(True)
        self.assertRegex(page, rf'<option value="{report_id}" selected')
        view = self.http.get(f"/workspace/{self.branch}/view", query_string={
            "path": "BRA/tc.rst", "report": report_id}).get_data(True)
        self.assertRegex(view, rf'<option value="{report_id}" selected')
        workspace = self.http.get(f"/workspace/{self.branch}",
                                  query_string={"report": report_id}).get_data(True)
        self.assertIn('id="target-report"', workspace)

    def scratch(self, *scripts, **form):
        response = self.http.post("/scratch/run", data={
            "workspace": self.branch, "script": list(scripts), "environment": "sim",
            **form})
        self.assertEqual(response.status_code, 302, response.get_data(True))

    def test_scratch_runs_stay_out_of_reports(self):
        self.scratch("BRA/modes.rst", "plain/pass.rst")
        runs = scratch_service.scratch_runs(self.root)
        self.assertEqual(sorted((r["script"], (r["variation"] or {}).get("name"))
                                for r in runs),
                         [("BRA/modes.rst", "high"), ("BRA/modes.rst", "low"),
                          ("plain/pass.rst", None)])
        self.assertEqual(store.list_reports(self.root), [])
        self.assertEqual(self.http.get("/reports/").status_code, 200)
        self.assertEqual(self.http.get("/reports/scratch").status_code, 302)

        self.assertEqual(sorted(self.worker.work_until_idle()), ["fail", "pass", "pass"])
        page = self.http.get("/scratch/").get_data(True)
        self.assertIn("BRA/modes.rst", page)
        self.assertIn("Clear finished runs", page)
        run = self.http.get(f"/reports/scratch/runs/{runs[0]['id']}").get_data(True)
        self.assertIn('href="/scratch/"', run)  # breadcrumbs back to scratch
        self.assertIn("Run again", run)
        self.assertIn("Queue in a report", run)
        self.assertNotIn("/rerun", run)

    def test_run_again_uses_the_script_as_it_is_now(self):
        self.scratch("plain/pass.rst")
        (first,) = scratch_service.scratch_runs(self.root)
        self.assertEqual(self.worker.work_once(), "pass")

        script = find_worktrees(self.gitdir / "rvts")[self.branch] / "plain/pass.rst"
        script.write_text(FAILING)  # an uncommitted edit
        response = self.http.post(f"/scratch/runs/{first['id']}/again")
        self.assertEqual(response.status_code, 302)
        again, _ = scratch_service.scratch_runs(self.root)
        self.assertNotEqual(again["closure_hash"], first["closure_hash"])
        self.assertEqual(self.worker.work_once(), "fail")

    def test_clearing_scratch_keeps_queued_runs(self):
        self.scratch("plain/pass.rst")
        self.worker.work_once()
        self.scratch("plain/fail.rst")
        self.http.post("/scratch/clear", data={"workspace": self.branch})
        (left,) = scratch_service.scratch_runs(self.root)
        self.assertEqual((left["script"], left["outcome"]), ("plain/fail.rst", None))

    def edit(self, path, text):
        """An edit on disk that isn't checked in"""
        (find_worktrees(self.gitdir / "rvts")[self.branch] / path).write_text(script(text))

    def view(self, path, **args):
        return self.http.get(f"/workspace/{self.branch}/view",
                             query_string={"path": path, **args}).get_data(True)

    def banner(self, path):
        """The in-work view's banner, which it asks for once it shows"""
        return self.http.get(f"/workspace/{self.branch}/in-work",
                             query_string={"path": path}).get_data(True)

    def test_the_viewer_shows_in_work_checked_in_or_the_changes(self):
        self.assertNotIn("Edited", self.banner("plain/pass.rst"))
        self.edit("plain/pass.rst", FAILING)
        in_work = self.view("plain/pass.rst")
        self.assertNotIn("Edited", in_work)  # not yet: the page asks for it
        self.assertIn("/in-work?path=plain/pass.rst", in_work)
        self.assertIn("Verify", in_work)
        self.assertIn("Edited", self.banner("plain/pass.rst"))
        checked_in = self.view("plain/pass.rst", files="checked in")
        self.assertNotIn("Verify", checked_in)
        changes = self.view("plain/pass.rst", files="changes")
        self.assertIn('class="is-added">+   (Verify 1 = 2)', changes)

    def test_an_edited_core_marks_the_scripts_that_load_it(self):
        self.edit("LIB/core.rst", "(def limit 1)")
        self.assertIn("LIB/core.rst", self.banner("BRA/imports.rst"))

    def test_scratch_runs_the_files_picked(self):
        self.edit("plain/pass.rst", FAILING)
        self.scratch("plain/pass.rst")
        self.assertEqual(self.worker.work_once(), "fail")
        self.scratch("plain/pass.rst", files="checked in")
        self.assertEqual(self.worker.work_once(), "pass")
        checked_in, in_work = scratch_service.scratch_runs(self.root)
        self.assertEqual((checked_in["source"], in_work["source"]), ("checked in", "in work"))
        self.http.post(f"/scratch/runs/{checked_in['id']}/again")
        self.assertEqual(self.worker.work_once(), "pass")  # still as checked in

    def test_scratch_runs_one_variation(self):
        self.scratch("BRA/modes.rst", variation="low")
        (run,) = scratch_service.scratch_runs(self.root)
        self.assertEqual(run["variation"]["name"], "low")

    def test_reports_run_the_files_on_disk_unless_asked_for_as_committed(self):
        self.edit("plain/pass.rst", FAILING)
        ids = self.queue("plain/pass.rst")
        self.assertEqual(self.worker.work_once(), "fail")  # the edit ran
        run = store.load_run(self.root, ids["report_id"], ids["run_id"])
        self.assertEqual(run["source"], "in work")

        ids = self.queue("plain/pass.rst", files="checked in")
        self.assertEqual(self.worker.work_once(), "pass")
        files = store.read_closure(self.root, ids["report_id"], ids["run_id"])
        self.assertNotIn("Verify", files["plain/pass.rst"])

    def test_the_queue_dialog_records_the_edits_a_run_had(self):
        self.edit("plain/pass.rst", FAILING)
        response = self.http.post("/runner/queue", data={
            "workspace": self.branch, "script": "plain/pass.rst"})
        self.assertEqual(response.status_code, 302, response.get_data(True))
        report_id = response.headers["Location"].rsplit("/", 1)[-1]
        (run,) = store.list_runs(self.root, report_id)
        self.assertEqual((run["source"], run["edited"]), ("in work", ["plain/pass.rst"]))
        self.assertRegex(run["commit"], "^[0-9a-f]{40}$")  # the commit the edits sit on
        self.assertEqual(self.worker.work_once(), "fail")
        page = self.http.get(f"/reports/{report_id}/runs/{run['id']}").get_data(True)
        self.assertIn("Uncommitted edits", page)
        self.assertIn("as on disk, with edits that weren", page)
        report = self.http.get(f"/reports/{report_id}").get_data(True)
        self.assertIn("<em>(uncommitted edits)</em>", report)  # in the scripts table

    def test_a_pass_with_other_files_doesnt_count(self):
        response = self.http.post("/runner/queue", data={
            "workspace": self.branch, "script": "plain/pass.rst"})
        report_id = response.headers["Location"].rsplit("/", 1)[-1]
        self.assertEqual(self.worker.work_once(), "pass")
        again = {"report": report_id, "script": "plain/pass.rst"}
        self.assertIn("Run again what already passed",
                      self.http.get("/runner/new", query_string=again).get_data(True))
        self.edit("plain/pass.rst", "(Verify 2 = 2)")
        self.assertNotIn("Run again what already passed",
                         self.http.get("/runner/new", query_string=again).get_data(True))

    def test_a_script_never_checked_in_runs_unless_asked_for_as_committed(self):
        self.edit("plain/new.rst", PASSING)
        query = {"workspace": self.branch, "script": "plain/new.rst"}
        self.assertIn("Queue 1 run", self.http.get("/runner/new", query_string=query).get_data(True))
        committed = self.http.get("/runner/new", query_string={**query, "files": "checked in"})
        self.assertIn("not checked in yet", committed.get_data(True))

    def test_a_run_page_rolls_up_the_time_of_what_is_nested(self):
        self.edit("plain/rows.rst", rvt(
            '("a"\n  ["one" [1]\n   "two" [2]])\n(Verify a > 0)', "table"))
        self.scratch("plain/rows.rst")
        self.assertEqual(self.worker.work_once(), "pass")
        (run,) = scratch_service.scratch_runs(self.root)
        page = self.http.get(f"/reports/scratch/runs/{run['id']}").get_data(True)
        self.assertRegex(page, r'<strong>Row</strong> one · a = 1 <span class="duration">')
        self.assertRegex(page, r'2 rows <span class="duration">\d+ ms')  # the table

    def test_scratch_reports_what_cant_run(self):
        response = self.http.post("/scratch/run", data={
            "workspace": self.branch, "script": "plain/lint.rst"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("must come before the first step", response.get_data(True))

    def test_unqueued_variations_leave_requirement_partial(self):
        report_id = self.queue_requirements(
            requirement="R1", variation="BRA/modes.rst::low")
        self.assertEqual(self.worker.work_once(), "pass")
        self.assertIsNone(self.worker.work_once())

        report = store.load_report(self.root, report_id)
        runs = store.list_runs(self.root, report_id)
        rows = rollup.combinations(report, runs, lambda run: "pending")
        (r1,) = rollup.requirement_rollup(report, rows)
        self.assertEqual((r1["color"], r1["passed"], r1["total"]), ("partial", 1, 2))
        self.assertEqual({c["variation"]: c["state"] for c in r1["cells"]},
                         {"low": "pass", "high": "not run"})

        # A rerun of the queued variation keeps it, and the rollup uses it
        (low,) = runs
        self.http.post(f"/reports/{report_id}/runs/{low['id']}/rerun")
        self.worker.work_once()
        latest = store.list_runs(self.root, report_id)[-1]
        self.assertEqual(latest["variation"]["name"], "low")

    def test_queue_with_nothing_to_run_shows_errors(self):
        response = self.http.post("/runner/queue", data={
            "workspace": self.branch, "configured": "1", "requirement": "R1"})
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Nothing to run", response.data)

    def test_requirements_page_lists_linked_scripts(self):
        page = self.http.get(f"/requirements/?workspace={self.branch}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"?path=BRA/modes.rst\">BRA/modes.rst</a>", page.data)
        self.assertIn(b'value="R2"', page.data)


class TestPlanning(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        write_tree(self.root, {
            "core.rst": "(environments :sim :lms) (uut :lm) (def base 5)",
            "a.rst": '(variations "mode n" ["x" [:x base] "y" [:y 2]]) (Wait 1)',
            "b.rst": "(environments :lms) (Wait 1)",
            "c.rst": '(variations [other] ["only" [1]]) (Wait 1)',
        })

    def tearDown(self):
        shutil.rmtree(self.root)

    def runs(self, **kw):
        plan = build_plan("w", self.root, ["a.rst", "b.rst", "c.rst"], **kw)
        return plan, [(s.script, e, v) for s, e, v in plan.runs()]

    def test_fan_out(self):
        plan, runs = self.runs()
        self.assertEqual(len(runs), 2 * 2 + 1 + 2)
        self.assertEqual(plan.uut_versions["lm"]["id"], "LUM210")
        self.assertEqual(plan.scripts[0].variations[0].values, {"mode": ":x", "n": "5"})

    def test_environment_intersection(self):
        plan, runs = self.runs(environments=["sim"])
        self.assertNotIn("b.rst", [r[0] for r in runs])
        self.assertIn("supports none", plan.scripts[1].skipped)
        self.assertEqual(plan.scripts[1].expected(), [(None, None)])

    def test_filter_excludes_variations_missing_symbols(self):
        plan, runs = self.runs(environments=["sim"], filter_source="(= mode :y)")
        self.assertEqual(runs, [("a.rst", "sim", "y")])
        self.assertEqual(plan.errors, [])
        # c.rst's variation lacks `mode`, so it is left out but still expected
        self.assertEqual(plan.scripts[2].expected(), [("sim", "only")])

    def test_unknown_filter_symbol_is_an_error(self):
        plan, _ = self.runs(filter_source="(= nope 1)")
        self.assertEqual(plan.errors, ["Variation filter uses unknown symbol nope"])

    def test_a_filter_function_may_call_itself(self):
        plan, runs = self.runs(environments=["sim"],
                               filter_source="((fn f [m] (if (= m :x) (f :y) (= m mode))) :x)")
        self.assertEqual(plan.errors, [])
        self.assertEqual(runs, [("a.rst", "sim", "y")])

    def test_a_filter_may_destructure(self):
        plan, runs = self.runs(environments=["sim"],
                               filter_source="(let [[m & _] [mode] {:keys [want] :or {want :y}} {}] (= m want))")
        self.assertEqual(plan.errors, [])
        self.assertEqual(runs, [("a.rst", "sim", "y")])
        plan, _ = self.runs(filter_source="(let [{:keys [a] :or {a nope}} {}] a)")
        self.assertEqual(plan.errors, ["Variation filter uses unknown symbol nope"])


class TestRollupColor(unittest.TestCase):
    def test_color(self):
        self.assertEqual(rollup.color(["pass", "pass"]), "green")
        self.assertEqual(rollup.color(["pass", "not run"]), "partial")
        self.assertEqual(rollup.color(["pass", "error"]), "partial")
        self.assertEqual(rollup.color(["fail", "not run"]), "red")
        self.assertEqual(rollup.color([]), "partial")


if __name__ == "__main__":
    unittest.main()
