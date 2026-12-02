"""Planning a queue request: which runs a selection turns into

A selection is a set of scripts (directly, or through the requirements
they reference), the environments to run in, one version per UUT type
and the variations to include. Each script runs once per environment it
supports among those selected, and once per selected variation.

Variations are included unless unticked, and an optional EDN filter
predicate further narrows them. The predicate sees each variation's
bound symbols plus `name` and `index`; a variation missing a symbol the
predicate uses is excluded. Scripts without variations ignore it. A
symbol that no variation in the request binds, and that isn't defined,
is an error rather than a silent exclusion.

The plan also lists every combination that *could* run (all declared
variations in the selected environments) so a report can count the
ones left out as not run.

When adding to a report, combinations whose latest run there already
passed are left out, unless the script is picked to run them again.
"""

from dataclasses import asdict, dataclass, field
from itertools import product

from . import edn, lisp
from .closure import resolve
from .executor import build_env, variation_values
from .uut import uut_types


@dataclass
class VariationChoice:
    name: str
    index: int
    values: dict  # symbol -> value as edn text
    selected: bool = True
    reason: str = ""


@dataclass
class ScriptPlan:
    script: str
    closure: object = None
    requirements: list = field(default_factory=list)
    environments: list = field(default_factory=list)  # selected and supported
    variations: list = field(default_factory=list)  # VariationChoice, [] if none
    skipped: str = ""
    passed: list = field(default_factory=list)  # (environment, variation) to leave out
    rerun_passed: bool = False  # run the passed combinations again anyway

    @property
    def variation_names(self):
        return [v.name for v in self.variations] or [None]

    def runs(self):
        if self.skipped:
            return []
        names = [v.name for v in self.variations if v.selected]
        if self.variations and not names:
            return []
        combos = product(self.environments or [None], names or [None])
        return [c for c in combos if self.rerun_passed or c not in self.passed]

    def expected(self):
        """Every (environment, variation) that a complete run would cover"""
        return list(product(self.environments or [None], self.variation_names))


@dataclass
class Plan:
    workspace: str
    scripts: list = field(default_factory=list)
    requirements: dict = field(default_factory=dict)  # id -> linked scripts
    environments: list = field(default_factory=list)  # selected
    available_environments: list = field(default_factory=list)
    uut_versions: dict = field(default_factory=dict)  # name -> {id, digest}
    uut_choices: dict = field(default_factory=dict)  # name -> [version ids]
    filter: str = ""
    errors: list = field(default_factory=list)

    def runs(self):
        return [
            (script_plan, environment, variation)
            for script_plan in self.scripts
            for environment, variation in script_plan.runs()
        ]

    def summary(self):
        """What a report records about the request"""
        return {
            "workspace": self.workspace,
            "requirements": self.requirements,
            "environments": self.environments,
            "uut_versions": self.uut_versions,
            "filter": self.filter,
            "scripts": [
                {
                    "script": s.script,
                    "requirements": s.requirements,
                    "environments": s.environments,
                    "variations": [asdict(v) for v in s.variations],
                    "expected": [list(combo) for combo in s.expected()],
                    "skipped": s.skipped,
                }
                for s in self.scripts
            ],
        }


def compile_filter(source, errors):
    if not source or not source.strip():
        return None
    try:
        return edn.read(source)
    except Exception as e:
        errors.append(f"Variation filter could not be read: {e}")
        return None


class UnknownSymbol(Exception):
    pass


def _pattern_symbols(pattern, local):
    """Free symbols of a binding pattern's :or defaults; adds the names it
    binds to `local`. A malformed pattern binds nothing."""
    from .language import pattern_defaults, pattern_names, pattern_problem
    if pattern_problem(pattern):
        return set()
    local.update(str(n) for n in pattern_names(pattern))
    return set().union(*(symbols_in(d, frozenset(local)) for d in pattern_defaults(pattern)))


def symbols_in(form, bound=frozenset()):
    """Free symbols referenced by `form`, respecting quote, let, fn and defn"""
    from .language import head, parse_fn_arities
    if isinstance(form, edn.Keyword):
        return set()
    if isinstance(form, edn.Symbol):
        name = str(form)
        return set() if name in bound else {name}
    if isinstance(form, dict):
        found = set()
        for k, v in form.items():
            found.update(symbols_in(k, bound))
            found.update(symbols_in(v, bound))
        return found
    if isinstance(form, (set, frozenset)):
        return set().union(*(symbols_in(item, bound) for item in form))
    if isinstance(form, edn.Vector):
        return set().union(*(symbols_in(item, bound) for item in form))
    if isinstance(form, list):
        if not form:
            return set()
        op = head(form)
        if op == "quote":
            return set()
        if op == "let" and len(form) >= 2 and isinstance(form[1], edn.Vector):
            local = set(bound)
            found = set()
            bindings = form[1]
            for i in range(0, len(bindings) - 1, 2):
                found.update(symbols_in(bindings[i + 1], frozenset(local)))
                found.update(_pattern_symbols(bindings[i], local))
            for item in form[2:]:
                found.update(symbols_in(item, frozenset(local)))
            return found
        if op in ("fn", "defn"):
            name, signatures = parse_fn_arities(form)
            own = {str(name)} if name is not None else set()  # it may call itself
            found = set()
            for sig in signatures:
                if isinstance(sig, list) and sig and isinstance(sig[0], edn.Vector):
                    params, *body = sig
                    local = set(bound) | own
                    found.update(_pattern_symbols(params, local))
                    for item in body:
                        found.update(symbols_in(item, frozenset(local)))
            return found
        # a method call's or special form's (if, do...) head isn't a symbol to look up
        special = op in lisp.special_forms and op not in bound
        start = 1 if (op and op.startswith(".") and len(op) > 1) or special else 0
        return set().union(*(symbols_in(item, bound) for item in form[start:]))
    return set()


def matches(predicate, env, values, name, index, variation_symbols):
    """True if the filter predicate holds for one variation.

    Raises UnknownSymbol for a symbol that is neither defined nor bound
    by any variation in the request.
    """
    scope = lisp.Env(outer=env)
    scope.update({edn.Symbol(k): v for k, v in values.items()})
    scope[edn.Symbol("name")] = name
    scope[edn.Symbol("index")] = index
    missing = {s for s in symbols_in(predicate) if edn.Symbol(s) not in scope}
    if missing - variation_symbols:
        raise UnknownSymbol(", ".join(sorted(missing - variation_symbols)))
    if missing:  # uses a symbol only other variations bind
        return False
    return bool(lisp.eval(predicate, scope))


def plan_variations(script_plan, selection, predicate, errors, variation_symbols):
    closure = script_plan.closure
    for index, variation in enumerate(closure.variations):
        env = build_env(closure.files, closure.load_order, closure.imports,
                        variation.name)
        try:
            values = variation_values(env, variation)
        except Exception as e:
            script_plan.skipped = (
                f"variation {variation.name} could not be evaluated: {e}"
            )
            script_plan.variations = []
            return
        choice = VariationChoice(
            variation.name,
            index,
            {k: edn.writes(v) for k, v in values.items()},
        )
        key = f"{script_plan.script}::{variation.name}"
        if selection is not None and key not in selection:
            choice.selected, choice.reason = False, "unticked"
        elif predicate is not None:
            try:
                if not matches(predicate, env, values, variation.name, index,
                               variation_symbols):
                    choice.selected, choice.reason = False, "filtered out"
            except UnknownSymbol as e:
                message = f"Variation filter uses unknown symbol {e}"
                if message not in errors:
                    errors.append(message)
                choice.selected, choice.reason = False, "filter failed"
            except Exception as e:
                errors.append(f"Variation filter failed on {key}: {e}")
                choice.selected, choice.reason = False, "filter failed"
        script_plan.variations.append(choice)


def passed_same(key, passed, closure):
    """Whether combination `key` already passed with the closure's files
    (with any files, for a plain set of keys)"""
    if key not in passed:
        return False
    return not isinstance(passed, dict) or passed[key] in (None, closure.hash)


def offered(uut, scratch):
    """The versions of `uut` a plan may use"""
    return uut.list_versions() if scratch else uut.report_versions()


def build_plan(workspace, root, scripts, requirements=None, environments=None,
               versions=None, variations=None, filter_source="", links=None,
               texts=None, passed=None, rerun_passed=(), scratch=False):
    """Plan a queue request.

    `links` maps requirement id -> scripts referencing it; requirements
    pull in their linked scripts. `environments` None selects every
    supported environment. `variations` is None (all) or a set of
    "script::name" keys. `versions` maps UUT name -> version id. `texts`
    overrides scripts' content on disk. `passed` holds the (script,
    environment, variation) already passed, left out unless the script
    is in `rerun_passed`; as a mapping to the closure hash each passed
    with, only those whose files are the same now are left out. A report's plan offers and takes only the
    versions a report may run on (UUT.report_versions); a `scratch` plan,
    every listed version.
    """
    passed = passed or set()
    links = links or {}
    texts = texts or {}
    plan = Plan(workspace, filter=filter_source or "")
    predicate = compile_filter(filter_source, plan.errors)

    from .paths import posix
    texts = {posix(path): text for path, text in texts.items()}
    wanted = list(dict.fromkeys(posix(s) for s in
        list(scripts or []) + [s for r in requirements or [] for s in links.get(r, [])]
    ))

    for script in wanted:
        script_plan = ScriptPlan(script, rerun_passed=script in rerun_passed)
        plan.scripts.append(script_plan)
        script_plan.requirements = sorted(r for r, s in links.items() if script in s)
        try:
            script_plan.closure = resolve(root, script, texts.get(script))
        except FileNotFoundError:
            script_plan.skipped = "script not found"
            continue
        closure = script_plan.closure
        if closure.errors:
            script_plan.skipped = "; ".join(closure.errors)
            continue
        for env in closure.environments:
            if env not in plan.available_environments:
                plan.available_environments.append(env)

    selected_envs = (
        plan.available_environments if environments is None else list(environments)
    )
    plan.environments = [e for e in plan.available_environments if e in selected_envs]

    variation_symbols = {
        symbol
        for s in plan.scripts
        if s.closure is not None
        for v in s.closure.variations
        for symbol in v.symbols
    }
    known = uut_types()
    for script_plan in plan.scripts:
        closure = script_plan.closure
        if script_plan.skipped:
            continue
        missing = [u for u in closure.uuts if u not in known]
        if missing:
            script_plan.skipped = f"no UUT plugin named {', '.join(missing)}"
            continue
        if closure.environments:
            script_plan.environments = [
                e for e in closure.environments if e in plan.environments
            ]
            if not script_plan.environments:
                script_plan.skipped = (
                    "supports none of the selected environments "
                    f"(it supports {', '.join(closure.environments)})"
                )
                continue
        for name in closure.uuts:
            if name not in plan.uut_choices:
                plan.uut_choices[name] = [v.id for v in offered(known[name](), scratch)]
        plan_variations(script_plan, variations, predicate, plan.errors,
                        variation_symbols)
        script_plan.passed = [combo for combo in script_plan.expected()
                              if passed_same((script_plan.script, *combo), passed, closure)]

    versions = versions or {}
    for name, ids in plan.uut_choices.items():
        uut = known[name]()
        version = uut.find_version(versions.get(name) or (ids[-1] if ids else ""),
                                   offered(uut, scratch))
        if version is None:
            plan.errors.append(f"UUT {name} has no version {versions.get(name)}")
            continue
        plan.uut_versions[name] = asdict(version)

    if requirements:
        plan.requirements = {r: list(links.get(r, [])) for r in requirements}
    else:
        for script_plan in plan.scripts:
            for r in script_plan.requirements:
                plan.requirements[r] = list(links.get(r, []))
    return plan
