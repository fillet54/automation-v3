"""Executes scripts, reporting progress to an observer

A script is an rst document (see source.py). Its statements are the
forms of its rvt blocks, in order (source.statements); prose isn't
run. Directives (import, uut, environments, variations) are skipped;
every other form is a step. A statement's index is its place among the
script's forms, which is how a report lines results up with the
rendered script.

Definitions (def, defn) are not steps. A script's definitions
section is loaded before anything runs, along with its core.rst files;
a definition elsewhere runs where it is, without being reported unless
it fails.

A step is run by `steps.run_statement`: a block written as the statement
is the step; anything else (a defn call, an if, ...) is evaluated as
Lisp, with the blocks it calls reported as calls of that step. Only
block calls fail a step; see steps.py for how they report and fail.

Blocks limited to other variations (`:variations:`, see source.py)
are skipped without being reported: their steps don't run and their
definitions aren't loaded.

A table block (an rvt block with :table:) runs its steps once per row,
with the row's symbols bound, each row reported between row_start and
row_end, and its steps' events tagged with the row. A failing row stops
only itself: the other rows run, and the block fails at the end.

Blocks can register cleanups (context.add_cleanup), e.g. SetFixedValue
releasing the value it holds. They run once the script ends, however it
ends, last registered first, each reported as a cleanup event; one that
fails makes the outcome "error" (unless the run was already blocked,
released or in error).

Steps not written yet, (TBD "..."), are reported as such and the run
goes on; a run that reached any can't pass: if nothing else stopped it,
its outcome is "incomplete".

The first failing step stops the script and later statements are not
reported. The outcome is "fail" if an assertion came out false, and
"error" if something raised: a block, or the script's own code (an
unknown name, a definition that couldn't be evaluated).

Before any statement, the UUTs are started as the script's (uut ...)
declaration asks, when the caller (a worker) gives `start`: each UUT's
options map is evaluated in the script's env (definitions and variation
symbols bound) and handed to start(name, options, given), which returns
what it did ("kept", "started", or None if it did nothing), reported as
a uut_start event. This is the script's first precondition: a UUT that
can't be started that way (uut.StartRejected) ends the script as a
failed precondition does, "released" when probing, else "blocked"; one
that raises anything else makes it an "error".

Preconditions run like steps: the check, then (if it failed and there
is one) the heal and the check again. A check holds only if nothing in
it failed and its value is truthy. Each of these is reported as a
phase of the precondition's step (phase_start / phase_end, with the
block calls it makes tagged with its phase), so pages can show a
precondition like a titled block. A precondition that still fails
ends the script before its steps. In "probe" mode the outcome is then
"released": the worker gives the job back because this environment
isn't ready for it. In any other mode the outcome is "blocked".
"""

import copy
import contextlib
import time
import traceback

from . import clock as clocks
from . import context, edn, lisp, source
from .paths import posix
from .block import BlockResult
from .language import (
    DEFINITIONS,
    PRECONDITION,
    head,
    is_definition,
    is_step,
    parse_precondition,
    parse_table,
    parse_uuts,
    parse_variations,
)
from .steps import (
    Runtime, elapsed, error_line, json_data, notify, printed, run_statement,
    running_statement,
)


def new_env():
    from .plugins import load_plugins
    load_plugins()
    return lisp.Env(outer=lisp.global_env)


def run_phase(action, form, env, runtime):
    """Run one phase (a check or the heal) of a precondition, reported as
    such. Returns a BlockResult. A check passes only if its value is
    truthy too."""
    runtime.phase = (runtime.phase or 0) + 1
    details = dict(index=runtime.index, phase=runtime.phase, action=action)
    runtime.observer.on_phase_start(form=edn.writes(form), **details)
    started = time.monotonic()
    result = run_statement(form, env, runtime)
    if action == "check" and result and not result.value:
        result.passed = False
        result.message = f"{edn.writes(form)} came out {edn.writes(result.value)}"
        span = edn.span_of(form)
        result.trace = [span] if span else []
    runtime.observer.on_phase_end(passed=bool(result), error=result.error,
                                  **failure_details(result), stdout=result.stdout,
                                  stderr=result.stderr, duration=elapsed(started),
                                  **details)
    return result


def run_precondition(form, env, runtime):
    """Check, heal if needed, check again. Returns a BlockResult."""
    parsed = parse_precondition(form)
    if parsed is None:
        result = BlockResult(False, stderr="Malformed Precondition")
        result.message, result.trace = "Malformed Precondition", []
        return result
    check, heal = parsed.check, parsed.heal
    result = run_phase("check", check, env, runtime)
    if result or heal is None:
        return result
    healed = run_phase("heal", heal, env, runtime)
    if not healed:  # the heal itself failed
        healed.stdout = result.stdout
        return healed
    result = run_phase("check", check, env, runtime)
    result.stdout = f"healed; {result.stdout}".strip("; ")
    return result


def load_definitions(env, text, keep=frozenset(), path=None):
    """Evaluate the definitions (def, defn) of a core.rst into `env`.

    Names in `keep` are already defined and are not overridden.
    """
    for statement in read(text, path):
        form = statement.form
        if head(form) in DEFINITIONS and form[1] not in keep:
            lisp.eval(form, env)


def load_script_definitions(env, statements, variation=None):
    """Evaluate the script's definitions section into `env`, leaving out
    blocks limited to other variations"""
    for statement in statements:
        if statement.definitions and is_definition(statement.form) \
                and statement.applies(variation):
            lisp.eval(statement.form, env)


def read(text, path=None):
    """The statements of `text`, each with a copy of its form: the
    parsed tree is cached and shared, and a run must not change it.
    Raises ValueError if a block can't be read."""
    tree = source.parse(text, path)
    problems = source.unreadable(tree)
    if problems:
        raise ValueError(problems[0].message)
    return [_copied(statement) for statement in source.statements(tree)]


def _copied(statement):
    found = copy.copy(statement)
    found.form = copy.deepcopy(statement.form)
    return found


def execute_script(text, observer, script=None, env=None, mode="normal",
                   variation=None, uuts=(), start=None):
    """Run the statements of `text` in order, as `variation` (a name) if
    given, after starting the `uuts` declared ([(name, options form or
    None)], see declared_uuts) through `start`, if given (see the top).

    Returns "pass", "fail", "error", "blocked", "incomplete" (it passed
    as far as it is written), or (in probe mode) "released".
    """
    env = env if env is not None else new_env()
    with context.running(env), context.cleanups() as registered:
        return _execute(text, observer, script, env, mode, variation, registered,
                        uuts if start is not None else (), start)


def plain(value):
    """An evaluated edn value as plain Python, for a plugin: keywords and
    symbols as their names, maps as dicts, vectors and lists as lists"""
    if isinstance(value, edn.Symbol):
        return value.qualified
    if isinstance(value, dict):
        return {plain(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return {plain(v) for v in value}
    return value


def start_uuts(uuts, env, start, observer, mode="normal"):
    """Start each of `uuts` ([(name, options form or None)]) through
    `start`, each reported as a uut_start event. Returns None if every
    one is started as asked, else the script's outcome: "blocked" (or
    "released" in probe mode) if one was rejected, "error" if one
    raised."""
    from .uut import StartRejected
    for name, form in uuts:
        details = dict(uut=name, options=edn.writes(form) if form is not None else "")
        started = time.monotonic()
        try:
            options = {}
            if form is not None:
                with running_statement(Runtime(observer, None)):
                    value = lisp.eval(form, env)
                details["options"] = edn.writes(value)
                options = plain(value)
            action = start(name, options, form is not None)
        except StartRejected as e:
            notify(observer, "uut_start", passed=False, rejected=True, message=str(e),
                   duration=elapsed(started), **details)
            return "released" if mode == "probe" else "blocked"
        except Exception as e:
            notify(observer, "uut_start", passed=False, message=error_line(e),
                   stderr=traceback.format_exc(), duration=elapsed(started), **details)
            return "error"
        if action is not None:
            notify(observer, "uut_start", passed=True, action=action,
                   duration=elapsed(started), **details)
    return None


class _Unfailing:
    """The observer while cleanups run. They put the unit back, so all of
    them must run even when reporting fails (e.g. the server took the
    job back): an event that raises is dropped and the first error kept,
    for run_cleanups to raise once they have run."""

    def __init__(self, observer):
        self.observer, self.error = observer, None

    def __getattr__(self, name):
        handler = getattr(self.observer, name)
        if not name.startswith("on_"):
            return handler

        def report(*args, **kw):
            try:
                return handler(*args, **kw)
            except Exception as e:
                self.error = self.error or e
        return report


def run_cleanups(registered, observer):
    """Run the cleanups blocks registered (e.g. SetFixedValue's), last
    first, each reported as a cleanup event. Returns whether all ran.
    Every one runs even if reporting fails; the first reporting error
    is raised after."""
    reporting = _Unfailing(observer)
    ok = True
    for key, (description, fn) in reversed(list(registered.items())):
        started = time.monotonic()
        try:
            with running_statement(Runtime(reporting, None)):
                fn()
            details = dict(passed=True, message="")
        except Exception as e:
            ok = False
            details = dict(passed=False, message=error_line(e),
                           stderr=traceback.format_exc())
        registered.pop(key, None)
        notify(reporting, "cleanup", description=description,
               duration=elapsed(started), **details)
    if reporting.error is not None:
        raise reporting.error
    return ok


def _execute(text, observer, script, env, mode, variation, registered, uuts, start):
    statements = read(text, script)
    try:
        outcome, placeholders = _run_statements(statements, observer, script, env, mode,
                                                variation, uuts, start)
    except BaseException:
        with contextlib.suppress(Exception):  # what is being raised says more
            run_cleanups(registered, observer)
        raise
    if not run_cleanups(registered, observer) and outcome in ("pass", "fail"):
        outcome = "error"
    if outcome == "pass" and placeholders:
        outcome = "incomplete"
    observer.on_procedure_end(outcome=outcome)
    return outcome


def _run_statements(statements, observer, script, env, mode, variation, uuts, start):
    observer.on_procedure_begin(script=script, statements=len(statements), mode=mode)
    stopped = start_uuts(uuts, env, start, observer, mode) if uuts else None
    if stopped is not None:
        return stopped, 0
    return run_statements(statements, observer, script, env, mode, variation)


def run_statements(statements, observer, script, env, mode="normal", variation=None,
                   redefine=False):
    """Run statements in order, as a script runs them: definitions,
    steps, preconditions and tables. Stops at the first that fails.
    Returns (outcome, TBD steps reached), the outcome as execute_script's
    before cleanups. A definitions section already loaded (with the
    closure) is skipped, unless `redefine` (the console, where running a
    definitions card again is how an edit takes effect)."""
    outcome = "pass"
    placeholders = 0
    in_table = set()
    for statement in statements:
        form, index = statement.form, statement.index
        if not statement.applies(variation) or index in in_table:
            continue
        if statement.table_rows:
            steps = source.table_steps(statements, index)
            in_table.update(steps)
            outcome, reached = _run_table(index, steps, statements, env, observer,
                                          variation, script)
            placeholders += reached
            if outcome != "pass":
                break
        elif is_definition(form):
            if statement.definitions and not redefine and env.has_local(form[1]):
                continue  # loaded with the closure
            if not define(form, env, observer, index):
                outcome = "error"
                break
        elif is_step(form):
            result = run_step(form, env, observer, index)
            placeholders += result.placeholders
            if not result:
                if head(form) == PRECONDITION:
                    outcome = "released" if mode == "probe" else "blocked"
                else:
                    outcome = "error" if result.error else "fail"
                break
    return outcome, placeholders


def serialize_trace(trace):
    return [span._asdict() if isinstance(span, edn.Span) else span
            for span in (trace or ()) if span is not None]


def failure_details(result):
    """What a failed step's report says about why and where"""
    if result:
        return {}
    from .block import AmbiguousBlock, NoBlock
    exc = result.exception
    details = {"message": result.message or "",
               "trace": serialize_trace(result.trace)}
    if isinstance(exc, context.Stopped):
        details["stopped"] = True
    if isinstance(exc, (lisp.UnboundName, NoBlock, AmbiguousBlock)):
        details["plain"] = True
    return details


def define(form, env, observer, index):
    """Evaluate a definition where it is in the script; only a failure is
    reported (as a step). Returns whether it succeeded."""
    try:
        with running_statement(Runtime(observer, index)):
            lisp.eval(form, env)  # a value may come from a block call
        return True
    except Exception as e:
        details = dict(index=index, definition=True)
        trace = lisp.trace(e) or [edn.span_of(form)]
        observer.on_step_start(form=edn.writes(form), **details)
        observer.on_step_end(passed=False, error=True, stdout="",
                             stderr=traceback.format_exc(), duration=0,
                             message=error_line(e),
                             trace=serialize_trace(trace), **details)
        return False


def _run_table(index, steps, statements, env, observer, variation, script):
    """Run a table block's steps once per row. Returns its outcome ("pass",
    "fail" or "error": the worst row's) and the TBD steps it reached."""
    errors = []
    rows = parse_table(script or "", statements[index].form, errors)
    if errors:
        observer.on_step_start(form=edn.writes(statements[index].form), index=index)
        observer.on_step_end(passed=False, error=True, stdout="", stderr="; ".join(errors),
                             message="; ".join(errors), trace=[], duration=0, index=index)
        return "error", 0
    observer.on_table_start(index=index, rows=[row.name for row in rows])
    outcome, placeholders = "pass", 0
    for row in rows:
        row_env = lisp.Env(outer=env)
        try:
            for symbol, value in zip(row.symbols, row.forms):
                row_env[edn.Symbol(symbol)] = lisp.eval(value, env)
        except Exception as e:
            observer.on_row_start(index=index, row=row.name, values={})
            observer.on_row_end(index=index, row=row.name, outcome="error",
                                message=error_line(e))
            outcome = "error"
            continue
        observer.on_row_start(index=index, row=row.name, values={
            symbol: edn.writes(row_env[edn.Symbol(symbol)]) for symbol in row.symbols})
        row_outcome = "pass"
        with context.running(row_env):
            for step in steps:
                statement = statements[step]
                if not statement.applies(variation) or not is_step(statement.form):
                    continue
                result = run_step(statement.form, row_env, observer, step, row=row.name)
                placeholders += result.placeholders
                if not result:
                    row_outcome = "error" if result.error else "fail"
                    break
        observer.on_row_end(index=index, row=row.name, outcome=row_outcome)
        if row_outcome == "error" or (row_outcome == "fail" and outcome == "pass"):
            outcome = row_outcome
    return outcome, placeholders


def run_step(form, env, observer, index, row=None):
    """Run and report one step (or Precondition). Returns its BlockResult."""
    precondition = head(form) == PRECONDITION
    details = dict(index=index, precondition=precondition)
    if row is not None:
        details["row"] = row
    observer.on_step_start(form=edn.writes(form), **details)
    started = time.monotonic()
    runtime = Runtime(observer, index, row)
    run = run_precondition if precondition else run_statement
    with running_statement(runtime):
        result = run(form, env, runtime)
    result.placeholders = runtime.placeholders
    output = printed(runtime)
    if output:
        details["printed"] = output
        result.stdout = output + ("\n" + result.stdout if result.stdout else "")
    if runtime.placeholders:
        details["placeholders"] = runtime.placeholders
    if result.data is not None:
        details["data"] = json_data(result.data)
    if result.returned:
        details["returned"] = True
    observer.on_step_end(passed=bool(result), error=result.error,
                         stdout=result.stdout, stderr=result.stderr,
                         duration=elapsed(started), **failure_details(result),
                         **details)
    return result


def _named(files, load_order, imports):
    """The closure's files, load order and imports with every path named
    the same way (see paths.py): a load order written on Windows may say
    ALM\\tc.rst where the files say ALM/tc.rst"""
    return ({posix(path): text for path, text in files.items()},
            [posix(path) for path in load_order], [posix(path) for path in imports])


def build_env(files, load_order, imports=(), variation=None):
    """An env holding the definitions of every core.rst in the closure,
    then the script's definitions section (as `variation`, if given).

    Files in `imports` only add definitions: they never override a name
    defined by the script's own core.rst chain. Only definition forms
    are evaluated, so building it never runs a step.
    """
    files, load_order, imports = _named(files, load_order, imports)
    env = new_env()
    chain_names = set()
    for path in load_order[:-1]:
        if path in imports:
            load_definitions(env, files[path], keep=chain_names, path=path)
        else:
            load_definitions(env, files[path], path=path)
            chain_names = set(env)
    script = load_order[-1]
    load_script_definitions(env, read(files[script], script), variation)
    return env


def variation_values(env, variation):
    """symbol -> value for a Variation, evaluated in `env`"""
    return {
        symbol: lisp.eval(form, env)
        for symbol, form in zip(variation.symbols, variation.forms)
    }


def declared_uuts(files, load_order, imports=()):
    """[(name, options form or None)] as the closure's (uut ...)
    declaration gives them: the last in the core.rst chain or the
    script (imports declare nothing), as closure.resolve reads it"""
    files, load_order, imports = _named(files, load_order, imports)
    found = []
    for path in load_order:
        if path in imports:
            continue
        for statement in read(files[path], path):
            if head(statement.form) == "uut":
                found = parse_uuts(statement.form)
    return found


def find_variation(text, name):
    for statement in source.statements(source.parse(text)):
        form = statement.form
        if head(form) == "variations":
            errors = []
            for variation in parse_variations("", form, errors):
                if variation.name == name:
                    return variation
    raise ValueError(f"No variation named {name}")


def execute_closure(files, load_order, observer, imports=(), variation=None,
                    bindings=None, mode="normal", clock=None, start=None):
    """Load the core.rst files in order, then run the script (last).

    With `variation` (a name), that variation's symbols are bound before
    the script runs. `bindings` (name -> value) are bound too, e.g. the
    handles scripts use to reach their UUTs. `clock` is the run's clock
    (see clock.py), by default the wall clock. `start(name, options,
    given)` starts each declared UUT first (see the top); without it no
    UUT is started.
    """
    files, load_order, imports = _named(files, load_order, imports)
    env = build_env(files, load_order, imports, variation)
    env.update({edn.Symbol(name): value for name, value in (bindings or {}).items()})
    script = load_order[-1]
    if variation is not None:
        values = variation_values(env, find_variation(files[script], variation))
        env.update({edn.Symbol(symbol): value for symbol, value in values.items()})
    uuts = declared_uuts(files, load_order, imports) if start is not None else ()
    with clocks.keeping(clock):
        return execute_script(files[script], observer, script=script, env=env,
                              mode=mode, variation=variation, uuts=uuts, start=start)
