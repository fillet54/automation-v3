// The requirements page (templates/requirements.html): a fuzzy search of the
// requirements shown (the selection: every one, a spec's or a subsystem's),
// Select all and Queue all tested over the rows the search leaves, and the
// workspace, report and search kept in the address and the side links.
(function () {
  "use strict";

  // Fuzzy matching. A query is words; a row matches when every word does.
  // A query word matches a word of the row's id or text when it is that word,
  // starts it or is in it, or is that word with a small typo, or its letters
  // come in order in a word not much longer. Better matches rank first.

  function words(text) {
    return (text.toLowerCase().match(/[\p{L}\p{N}]+(?:[-_.][\p{L}\p{N}]+)*/gu) || []);
  }

  // Edit distance, giving up past `most`
  function near(a, b, most) {
    if (Math.abs(a.length - b.length) > most) return false;
    var before = [], here, i, j;
    for (j = 0; j <= b.length; j++) before.push(j);
    for (i = 1; i <= a.length; i++) {
      here = [i];
      var best = i;
      for (j = 1; j <= b.length; j++) {
        var cost = a[i - 1] === b[j - 1] ? 0 : 1;
        here.push(Math.min(before[j] + 1, here[j - 1] + 1, before[j - 1] + cost));
        if (i > 1 && j > 1 && a[i - 1] === b[j - 2] && a[i - 2] === b[j - 1]) here[j] = Math.min(here[j], before[j - 2] + 1);
        best = Math.min(best, here[j]);
      }
      if (best > most) return false;
      before = here;
    }
    return before[b.length] <= most;
  }

  function inOrder(token, word) {
    var at = 0;
    for (var i = 0; i < word.length && at < token.length; i++) if (word[i] === token[at]) at++;
    return at === token.length;
  }

  // How well one query word matches one word of a row: 0 for not at all
  function score(token, word) {
    if (word === token) return 10;
    if (word.indexOf(token) === 0) return 8;
    if (word.indexOf(token) > 0) return 6;
    if (token.length >= 4) {
      var typos = token.length >= 8 ? 2 : 1;
      if (near(token, word, typos) || near(token, word.slice(0, token.length), typos)) return 4;
    }
    if (token.length >= 3 && word.length <= token.length * 2 && word[0] === token[0] && inOrder(token, word)) return 2;
    return 0;
  }

  // {score, hits: the row's words that matched} or null
  function match(tokens, row) {
    var total = 0, hits = [];
    for (var t = 0; t < tokens.length; t++) {
      var best = 0, hit = null;
      for (var w = 0; w < row.words.length; w++) {
        var s = score(tokens[t], row.words[w]);
        if (s > best) { best = s; hit = row.words[w]; if (s === 10) break; }
      }
      if (!best) return null;
      total += best;
      hits.push(hit);
    }
    if (tokens.length > 1 && row.flat.indexOf(tokens.join(" ")) >= 0) total += 5;  // the words together
    return { score: total, hits: hits };
  }

  // Highlighting: mark the words that matched in the text cell, and undo it
  function unmark(cell) {
    cell.querySelectorAll("mark.req-hit").forEach(function (mark) {
      mark.replaceWith(document.createTextNode(mark.textContent));
    });
    cell.normalize();
  }
  function mark(cell, hits) {
    if (!hits.length) return;
    var escaped = hits.map(function (h) { return h.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); });
    var pattern = new RegExp("(^|[^\\p{L}\\p{N}])(" + escaped.join("|") + ")(?=$|[^\\p{L}\\p{N}])", "giu");
    var walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT), nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    nodes.forEach(function (node) {
      var text = node.nodeValue, last = 0, found, out = document.createDocumentFragment();
      pattern.lastIndex = 0;
      while ((found = pattern.exec(text))) {
        var start = found.index + found[1].length;
        out.appendChild(document.createTextNode(text.slice(last, start)));
        var m = document.createElement("mark");
        m.className = "req-hit";
        m.textContent = found[2];
        out.appendChild(m);
        last = start + found[2].length;
      }
      if (!last) return;
      out.appendChild(document.createTextNode(text.slice(last)));
      node.replaceWith(out);
    });
  }

  // The page's rows, read once per drawing of the list
  var rows = null;
  function readRows() {
    var body = document.getElementById("req-rows");
    rows = body ? Array.prototype.map.call(body.querySelectorAll("[data-req-row]"), function (tr, n) {
      var id = tr.querySelector("[data-req-id]"), text = tr.querySelector("[data-req-text]");
      var all = ((id ? id.textContent : "") + " " + (text ? text.textContent : ""));
      var found = words(all);
      return { tr: tr, n: n, text: text, words: found, flat: found.join(" ") };
    }) : [];
  }

  function shown() { return (rows || []).filter(function (r) { return !r.tr.hidden; }); }

  function search(query) {
    if (!rows) readRows();
    var body = document.getElementById("req-rows");
    if (!body) return;
    var tokens = words(query || "");
    var found = [];
    rows.forEach(function (row) {
      if (row.text) unmark(row.text);
      var m = tokens.length ? match(tokens, row) : { score: 0, hits: [] };
      row.tr.hidden = !m;
      if (m) found.push({ row: row, score: m.score, hits: m.hits });
    });
    // best first; the page's own order when there is no query
    found.sort(function (a, b) { return b.score - a.score || a.row.n - b.row.n; });
    var none = body.querySelector("[data-req-none]");
    found.forEach(function (f) {
      body.insertBefore(f.row.tr, none);
      if (f.row.text && tokens.length) mark(f.row.text, f.hits);
    });
    if (none) none.hidden = found.length > 0 || !rows.length;
    var count = document.querySelector("[data-req-count]");
    if (count) count.textContent = tokens.length ? found.length + " of " + rows.length + " match" : "";
    keepInAddress();
    drawButtons();
  }

  // The buttons speak of the rows shown
  function drawButtons() {
    var visible = shown();
    var tested = visible.filter(function (r) { return r.tr.hasAttribute("data-tested"); }).length;
    var queueTested = document.querySelector("[data-queue-tested]");
    if (queueTested) {
      queueTested.disabled = !tested;
      queueTested.lastChild.textContent = "Queue " + (searching() ? "" : "all ") + tested + " tested…";
    }
    var checked = (rows || []).filter(function (r) { var b = box(r); return b && b.checked; }).length;
    var queueSelected = document.querySelector("[data-queue-selected]");
    if (queueSelected) queueSelected.lastChild.textContent = checked ? "Queue " + checked + " selected…" : "Queue selected…";
    var all = document.querySelector("[data-select-all]");
    if (all) {
      var boxes = visible.map(box).filter(Boolean);
      var on = boxes.filter(function (b) { return b.checked; }).length;
      all.checked = boxes.length > 0 && on === boxes.length;
      all.indeterminate = on > 0 && on < boxes.length;
    }
    var what = document.querySelector("[data-select-all-what]");
    if (what) {
      if (what.dataset.scope === undefined) what.dataset.scope = what.innerHTML;
      what.innerHTML = searching() ? " that match" : what.dataset.scope;
    }
  }
  function box(row) { return row.tr.querySelector("[data-select-requirement]"); }
  function searching() { var s = document.querySelector("[data-req-search]"); return !!(s && words(s.value).length); }

  // The workspace, report and search: kept in the address and in the side links
  function chosen(name) {
    var field = document.querySelector('#requirements [name="' + name + '"]');
    return field ? field.value : null;
  }
  function keep(url) {
    ["workspace", "report", "q"].forEach(function (name) {
      var value = chosen(name);
      if (value === null) return;
      if (value) url.searchParams.set(name, value);
      else url.searchParams.delete(name);
    });
    return url;
  }
  function keepInAddress() {
    var url = keep(new URL(window.location.href));
    if (url.toString() !== window.location.href) history.replaceState(history.state, "", url);
  }

  var typing = null;
  document.addEventListener("input", function (event) {
    if (!event.target.matches("[data-req-search]")) return;
    clearTimeout(typing);
    var value = event.target.value;
    typing = setTimeout(function () { search(value); }, 120);
  });
  document.addEventListener("keydown", function (event) {
    var field = document.querySelector("[data-req-search]");
    if (!field) return;
    if (event.key === "/" && !event.target.closest("input, textarea, select, [contenteditable]")) {
      event.preventDefault();
      field.focus();
      field.select();
    } else if (event.key === "Escape" && event.target === field && field.value) {
      field.value = "";
      search("");
    } else if (event.key === "Enter" && event.target === field) {
      event.preventDefault();  // it searches as it is typed; Enter mustn't queue anything
    }
  });
  document.addEventListener("click", function (event) {
    var link = event.target.closest("[data-requirements-nav] a");
    if (link) { link.href = keep(new URL(link.href, window.location.href)).toString(); return; }
    var tested = event.target.closest("[data-queue-tested]");
    if (tested) {
      var visible = shown();
      (rows || []).forEach(function (r) {
        var b = box(r);
        if (b) b.checked = visible.indexOf(r) >= 0 && r.tr.hasAttribute("data-tested");
      });
      var form = tested.closest("form");
      if (form.requestSubmit) form.requestSubmit(); else form.submit();
    }
  });
  document.addEventListener("change", function (event) {
    if (event.target.matches("[data-select-all]")) {
      var on = event.target.checked;
      shown().forEach(function (r) { var b = box(r); if (b) b.checked = on; });
    }
    if (event.target.matches("[data-select-all], [data-select-requirement]")) drawButtons();
  });

  function start() {
    rows = null;
    var field = document.querySelector("[data-req-search]");
    search(field ? field.value : "");
  }
  // The list drawn again (another workspace or report): search it again
  document.body.addEventListener("htmx:afterSettle", function () {
    var body = document.getElementById("req-rows");
    if (body && (!rows || !rows.length || !body.contains(rows[0].tr))) start();
  });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();

  window.requirementSearch = { words: words, score: score, match: match };  // for tests
})();
