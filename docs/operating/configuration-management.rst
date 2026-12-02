Configuration management
========================

.. rst-class:: lead

   Every run records exactly what produced it, and a rerun either reproduces
   that or says it didn't.

What a run records
------------------

The closure
   The script and every ``core.rst`` and import it loaded, as they were
   queued, copied into the run's ``closure/`` folder and hashed. Changing
   any of those files later doesn't change what the run says it ran. The
   hash covers the whole text, prose included; only line endings don't
   count, so a Windows checkout (CRLF) is the same closure as LF.

Where the files came from
   The commit the workspace's branch had checked out, and which files
   (``source``): ``in work`` (as on disk), ``checked in`` (as committed) or
   ``uploaded`` (sent by a client or the API). A run whose files had edits
   that weren't committed lists them (``edited``), and its page says so.
   That is provenance only: the closure is what ran, and a run with edits
   counts the same as one without.

The variation
   Its name and the values it bound.

UUT versions
   Each UUT's version id and digest, and whether the worker installed it or
   found it already installed.

The environment fingerprint
   What the environment plugin reports about itself (see
   :doc:`../blocks/uuts-and-environments`), plus the framework's own
   fingerprint: its version, its git commit and whether that checkout has
   uncommitted changes (a ``dev`` install).

Identity
--------

The **identity** of a run is a hash of:

.. mermaid::
   :caption: What a run's identity is made of

   flowchart LR
     closure["Closure hash<br/>the script, its core.rst chain and imports"] --> identity
     variation["Variation values"] --> identity
     uuts["UUT versions and digests"] --> identity
     fingerprint["Fingerprint hash<br/>environment facts, framework version and commit"] --> identity
     identity((Identity)):::accent

Two runs with the same identity ran the same test text, the same way, on the
same software, in an environment that reported the same facts. The run page
shows the identity in its details.

Adding to a report leaves out what already passed there, but only for the
same closure: once a script or a file it loads changes, its passed
combinations are offered again.

Reruns
------

**Rerun** queues a run again exactly: the same stored closure (not the
workspace as it is now), environment, variation and UUT versions, as a new run
in the same report.

If any live worker's environment has the original fingerprint, the rerun is
**pinned** to such a worker, and gets the same identity.

If none does, the environment has **drifted**. The rerun is refused, and the
page shows, for each live worker, which fingerprint fields differ from the
original. From there you can:

- bring an environment back to the original configuration and rerun; or
- choose **Rerun anyway**, which queues it unpinned and marks the new run
  :status:`not identical`, linked to the run it reran.

.. mermaid::
   :caption: A rerun reproduces the original, or says it can't

   flowchart TB
     rerun([Rerun]) --> match{{"A live worker's environment<br/>has the original fingerprint?"}}
     match -- yes --> pinned["Queued, pinned to such a worker:<br/>the stored closure, variation and versions"]
     pinned --> same[The same identity]:::success
     match -- no --> drifted["Refused: drifted<br/>the page shows which fields differ"]:::warning
     drifted -- "an environment is brought back" --> match
     drifted -- Rerun anyway --> unpinned[Queued unpinned]
     unpinned --> other["not identical,<br/>linked to the run it reran"]:::warning

To test the current text of a script instead, add it to the report again
rather than rerunning.

.. note::

   The framework's git commit is part of the fingerprint, so on a development
   checkout any new commit counts as drift. Whether dev installs should
   ignore the commit is an open question.
