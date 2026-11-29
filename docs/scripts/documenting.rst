Writing scripts that read well
==============================

.. rst-class:: lead

   A script is reviewed as a document. These features exist so the rendered
   page reads like a test procedure, not like code.

Write the prose first
---------------------

Say what the test checks and why before showing how. The prose between
``rvt`` blocks is always shown, whichever variation is selected, so it should
make sense on its own. Use the conventional headings ("Requirements",
"Variations", "UUT", "Preconditions", "Steps"; see :doc:`first-script`) so
every script has the same shape and the page can be skimmed.

Title the blocks
----------------

An ``rvt`` block can take a title. A titled block collapses its forms behind
the title, so the page reads as a list of named steps. The titles are the
procedure, so they can come first, with ``(TBD)`` standing in for steps not
written yet (see :doc:`planning`):

.. code-block:: rst

   .. rvt:: Redesignate past the boulders

      (TBD)

   .. rvt:: Verify the touchdown is within the landing gear's limits

      (TBD)

When a step is written, its block keeps the title. Expanding the title shows
the forms. On a run page the title carries the block's overall result and
duration. An untitled block shows its steps as they are. Each block is a
section of the page of its own, as it is a card in the editor.

Describe heals
--------------

Give a precondition's heal a description, so the page says what it does in
words:

.. code-block:: clojure

   (Precondition "LM at low gate, flown by the script"
     (lm-ready-for? :standard :low-gate :manual)
     :heal "Boot a standard mission at low gate with a manual crew"
     (boot-for :standard :low-gate :manual))

Keep variation-specific prose with its code
-------------------------------------------

Use ``.. rvt-variant::`` so the explanation of a variation-specific check is
hidden along with the check when another variation is selected. See
:doc:`variations`.

Let blocks render themselves
----------------------------

Blocks can render their arguments readably: ``StartLM`` shows its
configuration as a table, ``Keys`` the DSKY's keys as they are labelled, ``Verify`` as a sentence. Prefer a block with a good
rendering over a ``defn`` that hides the same logic. If a block shows as raw
code and could read better, ask its developer to give it an ``as_rst``
(:doc:`../blocks/rendering`).

Keep definitions out of the way
-------------------------------

Put a script's own definitions in a ``:definitions:`` block at the top, where
the page collapses them, and shared ones in ``core.rst`` with prose explaining
them.
