The scratch space
=================

.. rst-class:: lead

   Run scripts while you write them, without adding anything to a report.

In work and checked in
----------------------

The workspace shows each branch's files as they are on disk. When a script,
or a ``core.rst`` or import it loads, has edits that aren't committed, its
page says so and offers three views:

**In work**
   The files as they are on disk, edits included.
**Checked in**
   The files as committed on the branch.
**Changes**
   What the edits change, file by file.

The page shows this as an **Edited** badge beside the file's name; it
opens a dialog listing the edited files, with the switch between the three
views. Nothing on the page moves when it appears.

Reports take in-work files too. **Queue…** builds from the files as they
are on disk by default, marks each script with edits, and offers **Files: as
committed** to leave the edits out (a script that was never committed is
then skipped). Each run notes the commit its files sat on and which of them
had edits; see :doc:`configuration-management`.

Running in scratch
------------------

**Run in scratch** on a script's page runs it outside any report: the
variation picked on the page (or every variation), in the environment picked
beside the button (or every environment it supports), with the newest UUT
versions. It runs the files you're looking at: in work, or as checked in.

**Scratch** in the navigation lists the runs, newest first, with the files
each used and a link back to its script. **Run again** re-reads the same
files as they are now (in work or checked in, as before), so the loop is:
edit, Run again, read the result. **Clear finished runs** deletes the
finished ones.

How it differs from a report
----------------------------

- They never appear in a report or a rollup.
- There is one scratch space. On a central server each run belongs to
  whoever ran it: **Scratch** shows your runs (**Everyone** shows the
  team's), and **Clear my finished runs** clears only yours.
- On the queue, scratch runs go ahead of reports' runs, so the edit, run,
  read loop stays quick while a long report is queued (see :doc:`workers`).

When the script works
---------------------

A scratch run can't be promoted into a report, because it may have run text
that was never committed. Commit the script, then use **Queue in a report…**
on the scratch run's page to run it properly.

From the command line
---------------------

``automation-v3 run`` is the offline equivalent: it runs scripts on your
machine with no server, prints each step and writes a report folder locally.
See :doc:`../reference/cli`.
