"""A UUT's start options: (uut :name {...}) read by the closure, checked
by the analysis, and evaluated and handed to the UUT's start before a
script's statements (its first precondition)"""

import shutil
import tempfile
import unittest
from pathlib import Path

from automationv3.framework import edn
from automationv3.framework.closure import resolve
from automationv3.framework.executor import declared_uuts, execute_closure
from automationv3.framework.uut import KEPT, STARTED, StartRejected

from .rvt import doc, rvt
from .test_compose import Recorder

CORE = doc(rvt("(uut :lm)\n(def site :tranquility)"))


class Starts:
    """A start(name, options, given) that records what it was asked and
    answers `answer` (a value, or an exception to raise)"""

    def __init__(self, answer=STARTED):
        self.answer, self.asked = answer, []

    def __call__(self, name, options, given):
        self.asked.append((name, options, given))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def run(script, start, mode="normal", variation=None, core=CORE):
    recorder = Recorder()
    files = {"core.rst": core, "s.rst": script}
    outcome = execute_closure(files, ["core.rst", "s.rst"], recorder, variation=variation,
                              mode=mode, start=start)
    return outcome, recorder


class TestDeclaration(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "core.rst").write_text(CORE)

    def resolve(self, script):
        (self.root / "s.rst").write_text(script)
        return resolve(self.root, "s.rst")

    def test_the_scripts_declaration_and_its_options_win(self):
        closure = self.resolve(doc(rvt("(uut :lm {:start :pdi} :agc)"), rvt("(Wait 1)")))
        self.assertEqual(closure.uuts, ["lm", "agc"])
        self.assertEqual(list(closure.uut_options), ["lm"])
        self.assertEqual(closure.errors, [])
        closure = self.resolve(doc(rvt("(Wait 1)")))
        self.assertEqual((closure.uuts, closure.uut_options), (["lm"], {}))

    def test_options_must_follow_a_name_and_be_a_map(self):
        for form in ("(uut {:start :pdi})", "(uut :lm {:a 1} {:b 2})", "(uut :lm [:pdi])"):
            closure = self.resolve(doc(rvt(form), rvt("(Wait 1)")))
            self.assertTrue(any("uut" in e for e in closure.errors), (form, closure.errors))

    def test_an_unknown_name_in_the_options_is_an_error(self):
        closure = self.resolve(doc(rvt("(uut :lm {:start strat})"), rvt("(Wait 1)")))
        self.assertTrue(any("strat" in str(d) for d in closure.diagnostics
                            if d.severity == "error"), closure.diagnostics)

    def test_declared_uuts_reads_what_the_closure_does(self):
        files = {"core.rst": CORE, "s.rst": doc(rvt("(uut :lm {:start :pdi})"))}
        (name, options), = declared_uuts(files, ["core.rst", "s.rst"])
        self.assertEqual((name, edn.writes(options)), ("lm", "{:start :pdi}"))
        self.assertEqual(declared_uuts({"core.rst": CORE, "s.rst": doc(rvt("(Wait 0)"))},
                                       ["core.rst", "s.rst"]), [("lm", None)])


class TestStart(unittest.TestCase):
    SCRIPT = doc(
        rvt('(variations "mission" ["standard" [:standard] "extended" [:extended]])'),
        rvt("(uut :lm {:mission mission :site site :on-start {:crew :manual}})"),
        rvt("(Verify true)"))

    def test_options_are_evaluated_in_the_scripts_env_and_reported(self):
        starts = Starts(KEPT)
        outcome, recorder = run(self.SCRIPT, starts, variation="extended")
        self.assertEqual(outcome, "pass")
        self.assertEqual(starts.asked, [("lm", {"mission": "extended", "site": "tranquility",
                                                "on-start": {"crew": "manual"}}, True)])
        (event,) = recorder.of("uut_start")
        self.assertEqual((event["uut"], event["passed"], event["action"]), ("lm", True, KEPT))
        self.assertIn(":mission :extended", event["options"])
        kinds = [k for k, _ in recorder.events]
        self.assertLess(kinds.index("procedure_begin"), kinds.index("uut_start"))
        self.assertLess(kinds.index("uut_start"), kinds.index("step_start"))

    def test_a_uut_without_options_is_asked_with_none_given(self):
        starts = Starts(None)  # a warm run: nothing to do
        outcome, recorder = run(doc(rvt("(Verify true)")), starts)
        self.assertEqual((outcome, starts.asked), ("pass", [("lm", {}, False)]))
        self.assertEqual(recorder.of("uut_start"), [])  # did nothing: nothing reported

    def test_a_rejected_start_blocks_or_releases_before_any_step(self):
        for mode, expected in (("force", "blocked"), ("probe", "released")):
            outcome, recorder = run(self.SCRIPT, Starts(StartRejected("no extended loads")),
                                    mode=mode, variation="extended")
            self.assertEqual(outcome, expected)
            (event,) = recorder.of("uut_start")
            self.assertEqual((event["passed"], event["rejected"], event["message"]),
                             (False, True, "no extended loads"))
            self.assertEqual(recorder.of("step_start"), [])

    def test_a_start_that_raises_is_an_error(self):
        outcome, recorder = run(self.SCRIPT, Starts(RuntimeError("bench offline")),
                                variation="standard")
        self.assertEqual(outcome, "error")
        self.assertIn("bench offline", recorder.of("uut_start")[0]["message"])

    def test_without_start_nothing_is_started(self):
        recorder = Recorder()
        files = {"core.rst": CORE, "s.rst": self.SCRIPT}
        outcome = execute_closure(files, ["core.rst", "s.rst"], recorder, variation="standard")
        self.assertEqual((outcome, recorder.of("uut_start")), ("pass", []))


if __name__ == "__main__":
    unittest.main()
