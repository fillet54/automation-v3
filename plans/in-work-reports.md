# Reports take files with uncommitted edits

Decided 2026-12-01 (grill-me). Drops the "reports run only what is
checked in" rule; the run's stored files and closure hash are the record,
the commit only provenance.

## Decisions

- **All modes.** Single-user reads the files on disk. The local client
  uploads its files into central reports, as Run in scratch does. This
  reverses the central-server plan's "uploads are scratch-only". The
  central server's own dialog has no working copy, so it runs what was
  pushed.
- **Client stages, central dialog** (revised from "client hosts the dialog"
  while building, to avoid a second dialog). The client's Queue… uploads
  the closures as on disk and as committed, which are edited, and the
  commit (POST /api/uploads, services/uploads.py, kept a day, the stager's
  only), then opens central's dialog on the upload. The report is picked
  there.
- **Default: files as on disk**, with one toggle for the whole queue
  ("as on disk / as committed"), as scratch has. Never-committed scripts
  run on disk; as committed they're skipped as today.
- **Quiet note on the run.** It records the branch, the HEAD it was on and
  the edited files. The run page says "uncommitted changes" and lists the
  files; report rows get a small chip. It has no effect on the verdict
  or the summary.
- **Freeze freely.** The frozen site and PDF keep the note.
- **Uploads are accepted as they are.** An unknown or unpushed commit is
  recorded and marked "not on the server".
- **Same branch only.** Runs added to a report come from its workspace's
  branch; a client on another branch is told to switch.
- **Closure hash normalizes line endings** (CRLF→LF) before hashing.
  Prose stays in the hash; hashing directives only was rejected, because
  a false "same test" is worse than a needless rerun. Hashes of LF runs
  are unchanged.
- **No banners.** The in-work banner in the script view becomes an
  "Edited" badge in the script bar's toolbar (a fixed slot, so nothing
  shifts when it loads). Its dialog lists the edited files, says what
  scratch and reports will run, and holds the In work / Checked in /
  Changes switch. In the queue dialog, edited rows get the same badge
  (click: which files) instead of the list.

## Status

Done on branch in-work-reports (bbdf7a6 single-user + badge, 826e63d client
uploads); not merged. Passes now count only for the same closure hash.

## Where

- web/jobs.py `plan_from` (checked_in_root → disk or HEAD per toggle),
  `in_work`, `queue`, `/jobs` (text override = uploaded)
- framework/closure.py `Closure.hash` (line endings)
- partials/in_work.html, script_view.html, queue_form.html (badge + dialog)
- services/uploads.py, web/api.py POST /api/uploads, web/jobs.py `stage`
  (client) and `staged_upload` (central dialog), services/client.py `stage`
- services/reports/runs.py (record source / edited files / commit)
- reports run page, report rows, frozen site theme (the note)
