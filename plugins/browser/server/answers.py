"""What a result says about the operator's answers.

In the specialist's own chat session a call waits while the operator answers, so
an answer is told by a result, once: the first result written for the answer's
run after the answer settled opens with it (`head`), and the answer is marked
told as that result is written (`tooling._finish`). A call that is cancelled, or
that serves another run, writes no such result and leaves the answer for the
next. Nothing else in that session writes an answer's receipt into a result.

Every other session reads the newest answer where it always did, in
`continue_run` (`line`), and marks nothing.
"""
from __future__ import annotations

import re
import string
import time

import copy_text
import state
import tooling

#: a character `cards.md` escaped, with the backslash it put before it
_ESCAPED = re.compile(r"\\([" + re.escape(string.punctuation) + "])")


def line(answer: state.SettledAnswer) -> str:
    """What the operator answered and what became of it, as one line. The list of a run's
    steps cannot say it: a long run's steps have moved on, and a compaction loses it."""
    label = answer.payload.get("label") or ""
    pressed = answer.payload.get("pressed") or copy_text.NOT_NOW
    said = {"q_confirm": f"Yes, {label}", "q_not_now": pressed}.get(answer.kind, label)
    ago = (f" ({int((time.time() - answer.settled_at) // 60)} min ago)"
           if answer.settled_at is not None else "")
    return copy_text.LAST_ANSWER.format(ago=ago, answer=" ".join(said.split()),
                                        receipt=_ESCAPED.sub(r"\1", answer.receipt))


def head(run_id: str) -> list[str]:
    """The top of the result now being written for the run: one line for each settled answer
    of the run that no result has told, oldest first, each marked told here; then, while an
    answer of the run is still being applied, the sentence that says so."""
    untold = state.untold_answers(run_id)
    lines = [line(answer) for answer in untold]
    # read before anything is marked: a read that fails then leaves every answer untold
    in_progress = bool(state.answers_in_progress(run_id))
    state.mark_answers_told([answer.hash for answer in untold])
    if in_progress:
        lines.append(copy_text.say("ANSWER_IN_PROGRESS"))
    return lines


tooling.result_head = head
