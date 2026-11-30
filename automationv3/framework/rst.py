"""Scripts as reStructuredText

Every statement becomes rst: prose as written, forms through their
BuildingBlock (see documents/script.py for a whole script as one
document). Scripts may reference requirements with the :req:`ID` role
(source.py reads it; RequirementReferences here writes it).
"""

import contextlib
import functools
import threading

import docutils.core
from docutils import nodes
from docutils.parsers.rst import Directive, directives
from docutils.transforms import Transform

from . import edn, markup
from .block import code_block, find_block
from .language import (
    PRECONDITION, head, is_table_rows, is_text, name_of, parse_precondition, parse_table,
    parse_uuts, parse_variations,
)
from .requirement import SHALL, Requirement
from .source import AnyOption, requirement_reference

# Sphinx directives requirement text and spec documents may use, which
# hold no words of their own: plain docutils doesn't know them, and would
# write its error message into the text
SPHINX_ONLY = ("toctree", "only", "index", "tabularcolumns", "highlight")


class Ignored(Directive):
    """A directive read and dropped (see SPHINX_ONLY)"""
    optional_arguments = 1
    final_argument_whitespace = True
    has_content = True
    option_spec = AnyOption()

    def run(self):
        return []


IGNORED = {name: Ignored for name in SPHINX_ONLY}
_directives_lock = threading.RLock()


@contextlib.contextmanager
def local_directives(found):
    """Parse with the directives `found` (name -> Directive) for the
    duration, then put docutils' own registry back as it was.

    docutils has one registry per process, so a parse on another thread
    meanwhile (one not in local_directives: the lock only orders these)
    sees these names too. Accepted: the window is one short parse, the
    names are spec-only ones nothing else uses, and seeing one just parses
    it instead of reporting "Unknown directive". Revisit with a
    per-thread overlay if a race ever shows up."""
    with _directives_lock:
        saved = {name: directives._directives.get(name) for name in found}
        directives._directives.update(found)
        try:
            yield
        finally:
            for name, previous in saved.items():
                if previous is None:
                    directives._directives.pop(name, None)
                else:
                    directives._directives[name] = previous


def words_of(text):
    """rst text as plain words, markup and line breaks gone (uncached;
    run it within local_directives to parse with more directives)"""
    try:
        with local_directives(IGNORED):
            tree = docutils.core.publish_doctree(text, settings_overrides={
                "report_level": 5, "halt_level": 5, "doctitle_xform": False,
                "file_insertion_enabled": False})
        return " ".join(tree.astext().split())
    except Exception:
        return " ".join(str(text).split())


@functools.lru_cache(maxsize=1024)
def plain_text(text):
    """A requirement's rst text as plain words, to show. (Its text hash
    is of rst_source.plain_text, which also knows spec directives.)"""
    return words_of(text)


def mark_shall(root, req_id, classes=("shall",)):
    """Mark every 'shall' in Text nodes under `root` with `req_id`"""
    for text_node in list(root.findall(nodes.Text)):
        if isinstance(text_node.parent, (nodes.literal, nodes.literal_block)):
            continue
        raw = str(text_node)
        parts = SHALL.split(f" {raw} ")
        if len(parts) == 1:
            continue
        replacement = []
        for n, part in enumerate(parts):
            if n % 2:
                strong = nodes.strong("", f"{part} [{req_id}]")
                if classes:
                    strong["classes"].extend(classes)
                replacement.append(strong)
            else:
                if n == 0:
                    part = part[1:]
                if n == len(parts) - 1:
                    part = part[:-1]
                if part:
                    replacement.append(nodes.Text(part))
        text_node.parent.replace(text_node, replacement)
    return root


def requirement_nodes(req, rawtext=""):
    """A requirement as inline nodes: its text (plain), each "shall"
    marked with its id; just its id if its text isn't known"""
    node = nodes.inline(rawtext, classes=["ui-requirement", "requirement"])
    if not req.text:
        node += nodes.strong("", f"[{req.id}]", classes=["shall"])
        return node
    node += nodes.Text(plain_text(req.text))
    return mark_shall(node, req.id)


class RequirementReferences(Transform):
    """Each :req: reference (a source.requirement_reference, which holds
    only the id) as the requirement's text, looked up now: rendering
    applies it, parsing never does (see documents/core.py and the
    reports' Sphinx extension)"""

    default_priority = 210

    def __init__(self, document, startnode=None, lookup=None):
        super().__init__(document, startnode=startnode)
        self.lookup = lookup

    def apply(self):
        lookup = self.lookup or getattr(self.document.settings, "requirement_lookup", None)
        for node in list(self.document.findall(requirement_reference)):
            found = lookup(node["id"]) if lookup else None
            req = found or Requirement(node["id"])
            node.replace_self(requirement_nodes(req, node.rawsource))


def repr_rst(form):
    """A statement as rst: documentation as written, language forms
    (variations, Precondition) readably, steps through their block"""
    if is_text(form):
        return form
    if not isinstance(form, list) or not form:  # a bare value: shown as code
        return code_block(edn.writes(form))
    name = head(form)
    if name == "variations" and (table := variations_rst(form)):
        return table
    if (written := DECLARATIONS.get(name)) and (found := written(form)):
        return found
    if is_table_rows(form) and (table := table_rst(form)):
        return table
    if name == PRECONDITION and parse_precondition(form):
        return precondition_rst(form)
    if block := find_block(form):
        return block.__repr_rst__()
    return code_block(edn.writes(form))


def variations_rst(form):
    """A variations form as a table, one row per variation"""
    errors = []
    variations = parse_variations("", form, errors)
    if errors or not variations:
        return None
    # No caption: the script's Variations heading says what it is. The
    # names read as text, the values as the code they are.
    return markup.table(
        ["Variation", *variations[0].symbols],
        [[markup.escape_text(v.name), *v.forms] for v in variations],
        classes="cases",
    )


def declaration(body):
    """A directive form as the page shows it: what it declares, not its code"""
    return markup.container("declaration", body)


def uut_rst(form):
    """(uut :name {options} ...): each UUT the script tests, with the
    options it is started with (see docs/scripts/preconditions.rst)"""
    errors = []
    uuts = parse_uuts(form, errors)
    if errors or not uuts:
        return None
    parts = []
    for name, options in uuts:
        if not options:
            parts.append(f"**UUT** {markup.literal(name)}")
            continue
        parts.append(f"**UUT** {markup.literal(name)}, started with")
        parts.append(options_rst(options))
    return declaration("\n\n".join(parts))


def options_rst(options):
    """Start options as a table of names and values: maps inside as
    tables of their own, everything else as the code it is"""
    rows = [[markup.escape_text(edn.writes(key).lstrip(":")),
             options_rst(value) if isinstance(value, dict) else markup.literal(edn.writes(value))]
            for key, value in options.items()]
    return markup.table(["Option", "Value"], rows, header=False, classes="options")


def import_rst(form):
    """(import FOLDER): the core.rst it loads"""
    if len(form) != 2:
        return None
    folder = name_of(form[1]).strip("/")
    return declaration(f"**Imports** {markup.literal(f'{folder}/core.rst' if folder else 'core.rst')}")


def environments_rst(form):
    """(environments :name ...): where the script runs"""
    names = [name_of(n) for n in form[1:]]
    if not names or not all(names):
        return None
    return declaration("**Runs in** " + " ".join(markup.literal(n) for n in names))


DECLARATIONS = {"uut": uut_rst, "import": import_rst, "environments": environments_rst}


def table_rst(form):
    """A table block's rows as a table, one row per case"""
    errors = []
    rows = parse_table("", form, errors)
    if errors or not rows:
        return None
    return markup.table(["Case", *rows[0].symbols],
                        [[markup.escape_text(r.name), *r.forms] for r in rows],
                        caption="For each row", classes="cases")


def precondition_rst(form):
    """The precondition's name. Pages show its check and heal themselves,
    like a titled block's steps (see documents/script.view)."""
    return f"**Precondition:** {parse_precondition(form).name}"
