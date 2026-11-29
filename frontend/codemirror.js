// The CodeMirror the workspace editor uses (static/js/editor.js), as one
// global: CM.editor(parent, {text, language, onChange, keys}) makes an
// editor; the rest is exported for the language client, and `snippet`
// for inserting snippets (framework/snippets.py) with fields to step through.
//
// Rebuild after changing this file: npm install && npm run build
import { EditorState, Compartment } from "@codemirror/state";
import {
  EditorView, keymap, drawSelection, highlightSpecialChars, placeholder, tooltips, hoverTooltip,
} from "@codemirror/view";
import {
  defaultKeymap, history, historyKeymap, indentWithTab, undo, redo, undoDepth, redoDepth,
} from "@codemirror/commands";
import {
  StreamLanguage, bracketMatching, indentOnInput, syntaxHighlighting, HighlightStyle,
} from "@codemirror/language";
import {
  closeBrackets, closeBracketsKeymap, autocompletion, completionKeymap, snippet,
} from "@codemirror/autocomplete";
import { linter, setDiagnostics, lintKeymap } from "@codemirror/lint";
import { searchKeymap, highlightSelectionMatches } from "@codemirror/search";
import { clojure } from "@codemirror/legacy-modes/mode/clojure";
import { tags } from "@lezer/highlight";

// Colours come from the page's stylesheet (paper-ui's variables)
const theme = EditorView.theme({
  "&": { color: "var(--ui-ink)", backgroundColor: "transparent", fontSize: "var(--ui-text-sm)" },
  "&.cm-focused": { outline: "none" },
  ".cm-content": { fontFamily: "var(--ui-font-mono)", padding: "8px 0", caretColor: "var(--ui-ink)" },
  ".cm-line": { padding: "0 10px" },
  ".cm-cursor": { borderLeftColor: "var(--ui-ink)" },
  ".cm-selectionBackground, &.cm-focused .cm-selectionBackground": {
    backgroundColor: "color-mix(in srgb, var(--ui-accent) 22%, transparent)",
  },
  ".cm-tooltip": {
    backgroundColor: "var(--ui-paper)", color: "var(--ui-ink)", border: "1px solid var(--ui-rule)",
    borderRadius: "var(--ui-radius)", fontSize: "var(--ui-text-sm)",
  },
  ".cm-tooltip-autocomplete ul li[aria-selected]": {
    backgroundColor: "color-mix(in srgb, var(--ui-accent) 18%, var(--ui-paper))", color: "var(--ui-ink)",
  },
  ".cm-matchingBracket": { backgroundColor: "color-mix(in srgb, var(--ui-accent) 25%, transparent)", outline: "none" },
});

const highlight = HighlightStyle.define([
  { tag: tags.comment, color: "var(--ui-muted)", fontStyle: "italic" },
  { tag: [tags.string, tags.special(tags.string)], color: "var(--ui-success)" },
  { tag: [tags.number, tags.bool, tags.null, tags.atom], color: "var(--ui-warning)" },
  { tag: [tags.keyword, tags.definitionKeyword], color: "var(--ui-accent)", fontWeight: "500" },
  { tag: tags.bracket, color: "var(--ui-muted)" },
  { tag: tags.heading, color: "var(--ui-ink)", fontWeight: "600" },
  { tag: tags.meta, color: "var(--ui-muted)" },
  { tag: tags.strong, fontWeight: "600" },
  { tag: tags.emphasis, fontStyle: "italic" },
  { tag: tags.link, color: "var(--ui-accent)" },
]);

// A whole script file: reStructuredText, with each rvt block's code read
// as the script language (clojure). A block is its directive line, its
// options (":name:" lines up to the first blank one), and every line after
// indented more than the directive.
const UNDERLINE = /^([=\-~^"'`#*+:.])\1{2,}\s*$/;
const DIRECTIVE = /^\.\.\s+([\w-]+)::/;
const rst = {
  name: "rst",
  languageData: { closeBrackets: { brackets: ["(", "[", "{"] } },  // not quotes: prose has apostrophes
  startState: () => ({ block: null, options: false, clj: clojure.startState() }),
  copyState: (s) => ({ ...s, clj: { ...s.clj } }),
  blankLine(state) { if (state.block !== null) state.options = false; },
  token(stream, state) {
    if (stream.sol()) {
      const indent = stream.indentation();
      if (state.block !== null && indent <= state.block) state.block = null;
      if (state.block !== null && state.options) {
        stream.eatSpace();
        if (stream.match(/^:[\w-]+:/)) { stream.skipToEnd(); return "meta"; }
        state.options = false;
      }
    }
    if (state.block !== null && !state.options) {
      if (stream.sol()) { stream.eatSpace(); if (stream.eol()) return null; }
      return clojure.token(stream, state.clj);
    }
    if (stream.sol()) {
      const indent = stream.indentation();
      stream.eatSpace();
      const found = stream.match(DIRECTIVE, false);
      if (found) {
        stream.match(DIRECTIVE);
        if (found[1] === "rvt") {
          state.block = indent;
          state.options = true;
          state.clj = clojure.startState();
        }
        return "keyword";
      }
      if (stream.match(/^\.\.(\s|$)/)) { stream.skipToEnd(); return "comment"; }
      if (stream.match(UNDERLINE)) return "heading";
      if (stream.match(/^:[\w-]+:(\s|$)/)) return "meta";
    }
    if (stream.match(/^:[\w-]+:`[^`]*`/)) return "link";       // a role: :req:`ID`
    if (stream.match(/^``[^`]+``/)) return "string";           // inline code
    if (stream.match(/^\*\*[^*]+\*\*/)) return "strong";
    if (stream.match(/^\*[^*\s][^*]*\*/)) return "emphasis";
    if (stream.match(/^`[^`]+`_*/)) return "link";
    stream.next();
    stream.eatWhile(/[^:`*]/);
    return null;
  },
};

const languages = {
  rvt: () => StreamLanguage.define(clojure),
  rst: () => StreamLanguage.define(rst),
};

// An editor in `parent`. options: text; language ("rvt" for script code,
// "rst" for a whole script file, else plain text); onChange(text); onMove(view), called when the text
// or the cursor changes; keys ([{key, run}], tried first); placeholder;
// extensions (more CodeMirror extensions)
function editor(parent, options) {
  options = options || {};
  const extensions = [
    highlightSpecialChars(), history(), drawSelection(), indentOnInput(),
    syntaxHighlighting(highlight), highlightSelectionMatches(),
    keymap.of([...(options.keys || []), ...closeBracketsKeymap, ...defaultKeymap, ...historyKeymap,
               ...searchKeymap, ...completionKeymap, ...lintKeymap, indentWithTab]),
    EditorView.lineWrapping, theme, tooltips({ parent: document.body }),
    EditorView.updateListener.of((update) => {
      if (update.docChanged && options.onChange) options.onChange(update.state.doc.toString());
      if ((update.docChanged || update.selectionSet) && options.onMove) options.onMove(update.view);
    }),
  ];
  if (options.language && languages[options.language]) {
    extensions.push(languages[options.language](), bracketMatching(), closeBrackets());
  }
  if (options.placeholder) extensions.push(placeholder(options.placeholder));
  if (options.extensions) extensions.push(...options.extensions);
  const view = new EditorView({
    parent, state: EditorState.create({ doc: options.text || "", extensions }),
  });
  return view;
}

export {
  editor, EditorState, EditorView, Compartment, keymap, autocompletion, linter, setDiagnostics,
  hoverTooltip, snippet, undo, redo, undoDepth, redoDepth,
};
