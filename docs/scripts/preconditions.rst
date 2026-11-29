Preconditions
=============

.. rst-class:: lead

   Say what must hold before the steps run, and how to get there. Workers use
   this to run scripts on hardware that is already in the right state.

.. _uut-start:

Starting the UUT
----------------

The first thing a script needs is its UUT started the right way. Say how on
its ``uut`` declaration, as a map of options after the UUT's name:

.. code-block:: clojure

   (uut :lm {:mission :standard :start :high-gate})

This acts as the script's first precondition, checked before any other. The
UUT's plugin decides what the options mean and when a UUT is already
started compatibly with them:

- **Warm** (the job is probed against the environment as it is): a UUT
  started compatibly is **kept** as it is; otherwise it is **started**
  again with these options. The check is the plugin's, and so is the heal.
- **Fresh** (force mode, or a console restart): the UUT is always started
  again, with these options.

The options are evaluated when the script runs, so they may use definitions
and variation symbols:

.. code-block:: clojure

   (variations "mission"
     ["standard" [:standard]
      "extended" [:extended]])

   (uut :lm {:mission mission :start :pdi})

A plugin may also take options only used when it really starts, never
compared. The lunar module reads them under ``:on-start``: here the
manual crew is how it boots, but a flight booted otherwise at PDI with the
same load and vehicle is kept:

.. code-block:: clojure

   (uut :lm {:mission load :vehicle vehicle :start :pdi
             :on-start {:crew :manual}})

If the UUT can't be started that way (LUM099 rejects an extended mission's
load), the run is :status:`blocked`, as for a failed precondition. A run page
shows how each UUT was started (kept or started) above the script.

A UUT declared without options isn't touched on a warm run, and is started
with its defaults in force mode.

Writing a precondition
----------------------

Other state a script needs, beyond how its UUT was started, is a
precondition:

.. code-block:: clojure

   (Precondition "Master arm on"
     (= (Read panel.master-arm) true)
     :heal "Switch master arm on"
     (SetValue panel.master-arm true))

The parts, in order:

1. **The description**: what must hold, in words. This is what the script
   page shows.
2. **The check**: a step form whose value is truthy if the state holds.
   Unlike a step, a check is judged by its value: it holds if nothing in it
   failed and its value is truthy.
3. ``:heal``, optionally followed by **a description of the heal**.
4. **The heal**: a step form that establishes the state.

The heal is optional; without it, a failing check can't be fixed:

.. code-block:: clojure

   (Precondition "The installed software flies extended missions"
     (.supports_extended lm))

Preconditions go before the first regular step (after definitions and
directives). A script may have several; they are checked in order.

How preconditions run
---------------------

A worker runs each precondition's check. If it fails and there is a heal, the
worker runs the heal and checks again. If the check still fails, the run is
:status:`blocked`: the environment couldn't be put into the state the script
needs, which is different from the test failing.

.. mermaid::
   :caption: Each precondition, in order, before the first step

   flowchart TB
     check{{Check}} -- holds --> next["The next precondition,<br/>then the steps"]:::success
     check -- fails --> heal{{A heal?}}
     heal -- yes --> run[Run the heal]
     run --> again{{Check again}}
     again -- holds --> next
     again -- fails --> stop["blocked<br/>(released, when probing)"]:::warning
     heal -- no --> stop

Workers schedule **warm-first**:

1. Every pending job the worker can run is **probed** against the
   environment as it is: its UUTs are kept or started as its ``uut``
   options ask, and its preconditions are checked and healed, without
   reinstalling anything.
2. The first job whose preconditions hold, or heal, runs.
3. Only if none does, the oldest job runs in **force mode**: its UUT versions
   are installed and the UUTs started fresh (with the script's options), then
   its preconditions run.

So ``uut`` options and preconditions that state exactly what the script
needs, with a cheap heal, let jobs that need the same state run back to back
on a warm bench.
A script with no preconditions always runs in force mode.

How they are reported
---------------------

On the script page a precondition shows its description, with a subtle mark
when it has a heal. Expanded, it shows the check and, after "If not, heal
by", the heal's description and form.

On a run page a precondition is reported like a titled block: collapsed to its
description and badge, and expanded to show each phase (check, heal, check
again) with the blocks it called.

Preconditions and variations
----------------------------

``uut`` options and preconditions can use variation symbols, so each
variation states its own needs:

.. code-block:: clojure

   (uut :lm {:mission mission :start start})

Runs of the same variation then reuse a booted lunar module, while runs of
another variation boot it again. When it can't be started that way
(LUM099 rejects an extended mission's load), the run is blocked, not
failed: the test never ran.
