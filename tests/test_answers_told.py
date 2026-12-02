"""In the specialist's own chat session an answer of the operator is told once: as the first
line of the next result of a call for the answer's run, written when that result is
finalised. A call that is cancelled, a call for another run, a tool whose result Casa may
replace and a cancel leave the answer for the next call. An answer still being applied is
said as that, never as settled. Outside that session nothing changes."""
from __future__ import annotations

import json
import threading
import time

import pytest

import cards
import copy_text
import state
import tooling
import tools_run
import wire
from treewait import (ANSWER, CONFIRM, NOT_NOW, SAME, Child, Pipe, answer_line, answer_lines,
                      asked, gone_process, let_go, posted, tap, told, with_card)

DECLINED = copy_text.R_DECLINED.format(label=cards.md("Pay €84.20"))
#: every sentence that says an answer is still being applied, or was applied by this call
OTHER_WORDS = (copy_text.ANSWER_IN_PROGRESS, copy_text.ANSWER_APPLIED.split("{")[0])


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(tools_run, "POLL_S", 0.05)
    monkeypatch.setattr(tools_run, "SETTLE_POLL_S", 0.05)


@pytest.fixture
def pipe(tree, monkeypatch):
    made: list[Pipe] = []

    def start() -> Pipe:
        made.append(Pipe(monkeypatch))
        return made[-1]
    yield start
    for one in made:
        one.end()


@pytest.fixture
def child(env, tmp_path):
    made: list[Child] = []

    def start(name: str, args: dict, hold: str | None = None) -> Child:
        made.append(Child(tmp_path, name, args, hold))
        return made[-1]
    yield start
    for one in made:
        one.end()


def test_an_answer_is_the_first_line_of_the_next_result(tree):
    run, _, card = with_card(tree)
    receipt = tap(tree, card, NOT_NOW)
    assert receipt == DECLINED and told(run) == [0]
    lines = tree.ok("run_observe", run_id=run).split("\n")
    assert lines[0] == answer_line("Not now", receipt)
    assert lines[1].startswith("page p1 generation")
    assert told(run) == [1]
    assert ANSWER not in tree.ok("run_observe", run_id=run)


def test_a_cancelled_call_leaves_the_answer_untold(tree, pipe, monkeypatch):
    """A call whose request was cancelled answers nothing, so it tells nothing: the answer is
    left for the next call. So for a wait that was cancelled, and for a call that never
    waited and was at work when the cancel came."""
    monkeypatch.setattr(tools_run, "POLL_S", 5.0)        # the wait is inside one long pause
    run, _, card = with_card(tree)
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.5)
    receipt = tap(tree, card, NOT_NOW)                   # settled while the call waits
    srv.cancel(waiting)
    let_go(run)
    assert told(run) == [0]
    lines = srv.text(srv.ask("run_observe", run_id=run)).split("\n")
    assert lines[0] == answer_line("Not now", receipt) and told(run) == [1]

    # a call with no wait on its path, held just after its read of the app came back
    _, _ = asked(tree, run)
    card = posted(tree, run)
    inside, go = threading.Event(), threading.Event()
    real = wire.is_observation

    def held(reply):
        inside.set()
        go.wait(10)
        return real(reply)

    monkeypatch.setattr(wire, "is_observation", held)
    observing = srv.ask("run_observe", run_id=run)
    assert inside.wait(10)
    monkeypatch.setattr(wire, "is_observation", real)
    # the tap's own process applies it meanwhile (the held call is not running plugin code)
    receipt = json.loads(tree.ok("apply_tap", t=tree.token(card, NOT_NOW)))["receipt"]
    srv.cancel(observing)
    go.set()
    let_go(run)
    assert told(run) == [1, 0]
    text = srv.text(srv.ask("run_observe", run_id=run))
    assert text.split("\n")[0] == answer_line("Not now", receipt)
    assert len(answer_lines(text)) == 1 and told(run) == [1, 1]
    assert waiting not in srv.ids() and observing not in srv.ids()


def test_continue_run_tells_the_answer(tree):
    """A helper was stopped while its run waited; the operator then answered. The helper that
    carries on calls `continue_run` first: its result opens with the answer, once."""
    run, _, card = with_card(tree)
    receipt = tap(tree, card, NOT_NOW)
    text = tree.ok("continue_run", run_ref=run)
    lines = text.split("\n")
    assert lines[0] == answer_line("Not now", receipt)
    assert lines[1] == f"Run {run}: running."
    assert len(answer_lines(text)) == 1 and told(run) == [1]
    assert ANSWER not in tree.ok("run_observe", run_id=run)


def test_a_cancel_the_app_refuses_leaves_the_answer_for_the_helper(tree):
    run, _, card = with_card(tree)
    receipt = tap(tree, card, NOT_NOW)
    tree.app.overrides[("POST", f"/v1/runs/{run}/cancel")] = (
        409, {"error": "conflict"}, "application/json")
    text = tree.ok("run_cancel", run_id=run)
    assert text == f"{copy_text.BY_CODE['conflict']} (conflict)"
    assert told(run) == [0] and tree.app.runs[run]["state"] == "running"
    del tree.app.overrides[("POST", f"/v1/runs/{run}/cancel")]
    assert tree.ok("run_observe", run_id=run).split("\n")[0] == answer_line("Not now", receipt)


def test_an_answer_goes_to_a_call_for_its_own_run_only(tree):
    first, _, card = with_card(tree)
    tap(tree, card, NOT_NOW)                             # the first run runs again
    results = [tree.ok("browser_status"), tree.ok("run_records", since_days=1)]
    before = set(tree.app.runs)
    results.append(tree.ok("start_runs", runs=[{
        "mode": "account", "sites": [{"site_id": "s1", "access": "account"}],
        "task_kind": "invoice", "task_text": "Download the other invoice.",
        "result_expectation": "A PDF."}]))
    (second,) = set(tree.app.runs) - before
    results.append(tree.ok("run_wait", run_id=second, max_wait_s=1))
    assert f"Run {second}: queued." in results[-1]
    assert not any(ANSWER in text for text in results) and told(first) == [0]
    two = [tree.ok("run_observe", run_id=first), tree.ok("run_observe", run_id=first)]
    assert [text.startswith(ANSWER) for text in two] == [True, False]
    assert sum(len(answer_lines(text)) for text in two) == 1


def test_a_delivering_tool_does_not_use_up_the_answer(tree):
    """Casa replaces the result of a tool that deposits when it withholds the deposit, so
    such a result never carries the answer."""
    run, _, card = with_card(tree)
    receipt = tap(tree, card, NOT_NOW)
    out = json.loads(tree.ok("progress", run_id=run, text="Still reading."))
    assert out == {"beat": out["beat"], "note": copy_text.BEAT_SENT} and out["beat"]
    assert told(run) == [0]
    assert tree.ok("run_observe", run_id=run).split("\n")[0] == answer_line("Not now", receipt)


def test_the_stopped_sentence_carries_no_answer(tree, pipe, monkeypatch):
    """The operator answers and then stops the request, both while a call waits: the call's
    result is the stopped sentence alone, and nothing is marked told."""
    monkeypatch.setattr(tools_run, "POLL_S", 1.0)
    run, _, card = with_card(tree)
    key = state.run_binding(run).request_group
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    with tooling.LOCK:                                   # between two looks of the wait
        tree.ok("apply_tap", t=tree.token(card, NOT_NOW))
        assert json.loads(tree.ok("stop_runs", ref=f"request:{key}"))["outcome"] == "stopped"
    assert srv.text(waiting, 5) == copy_text.TREE_FORM["STOPPED"]
    assert told(run) == [0]


def test_a_failing_call_still_tells_the_answer(tree):
    run, _, card = with_card(tree)
    receipt = tap(tree, card, NOT_NOW)
    tree.app.overrides[("POST", f"/v1/runs/{run}/observe")] = (
        409, {"error": "conflict"}, "application/json")
    assert tree.ok("run_observe", run_id=run).split("\n") == [
        answer_line("Not now", receipt), f"{copy_text.BY_CODE['conflict']} (conflict)"]
    assert told(run) == [1]
    del tree.app.overrides[("POST", f"/v1/runs/{run}/observe")]
    assert ANSWER not in tree.ok("run_observe", run_id=run)


def test_a_recovered_answer_is_reported_once(tree):
    """The process that was applying an answer is gone and left it in progress: the next
    call for the run applies it, with the same body, and tells it as any other answer."""
    run, _, card = with_card(tree)
    tree.app.lose_answer_replies = 3
    assert tap(tree, card, NOT_NOW) == copy_text.R_LATER
    (left,) = state.answers_in_progress(run)
    with state._tx() as con:
        con.execute("UPDATE taps SET owner_pid = ?, owner_start = '1', owner_at = ? "
                    "WHERE hash = ?", (gone_process(), time.time(), left.hash))
    sent = len(tree.app.answers)
    text = tree.ok("run_observe", run_id=run)
    assert len(tree.app.answers) == sent + 1
    assert all(body == left.body for body in tree.app.answers)
    assert state.answers_in_progress(run) == [] and told(run) == [1]
    assert text.split("\n")[0] == answer_line("Not now", DECLINED)
    assert text.count(DECLINED.replace("\\", "")) == 1 and DECLINED not in text
    assert not any(words in text for words in (*OTHER_WORDS,
                                               copy_text.TREE_FORM["ANSWER_IN_PROGRESS"]))


def test_an_answer_still_being_applied_is_said_once_and_not_as_settled(tree, child):
    run, _, card = with_card(tree)
    tapping = child("apply_tap", {"t": tree.token(card, NOT_NOW)}, hold="before_receipt")
    tapping.held()
    applying = copy_text.TREE_FORM["ANSWER_IN_PROGRESS"]
    text = tree.ok("run_observe", run_id=run)
    assert text.split("\n")[0] == applying and text.count(applying) == 1
    assert ANSWER not in text and told(run) == [0]
    assert not any(words in text for words in OTHER_WORDS)
    receipt = json.loads(tapping.result())["receipt"]
    text = tree.ok("run_observe", run_id=run)
    assert text.split("\n")[0] == answer_line("Not now", receipt)
    assert applying not in text and not any(words in text for words in OTHER_WORDS)


def test_outside_a_tree_nothing_is_added(env):
    """A session that is not the specialist's own chat session reads what it read before:
    `continue_run` opens with the newest answer every time, no other result names it, and
    nothing is marked told."""
    run, _, card = with_card(env)
    env.casa.judge_script = [SAME]
    receipt = tap(env, card, CONFIRM)
    assert receipt == copy_text.R_DONE.format(label=cards.md("Pay €84.20"))
    assert ANSWER not in env.ok("run_observe", run_id=run)
    assert env.ok("run_wait", run_id=run, max_wait_s=1).split("\n") == [
        f"Run {run}: running.", "Running for 0 min."]
    for _ in range(2):
        lines = env.ok("continue_run", run_ref=run).split("\n")
        assert lines[0] == answer_line("Yes, Pay €84.20", receipt)
        assert lines[1] == f"Run {run}: running."
        assert lines[-1] == copy_text.CONTINUATION_ENDING
        assert len([line for line in lines if line.startswith(ANSWER)]) == 1
    assert told(run) == [0]
    assert tooling.served_run() is None
