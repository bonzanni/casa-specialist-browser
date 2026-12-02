"""`run_wait` in the specialist's own chat session: it waits with the run until what the
operator is asked changes, with no deadline while the run holds, and its text is built from
a reading of the app made after the wait ended and after any answer of theirs has settled.
Outside that session it is the wait it was."""
from __future__ import annotations

import json
import time

import pytest

import cards
import continuation
import copy_text
import deliveries
import state
import tooling
import tools_ops
import tools_run
from conftest import admitted_run
from treewait import (ANSWER, CHANGED, ASK, CONFIRM, HA, LIVE, NOT_NOW, SAME, Child, Pipe,
                      answer_line, answer_lines, asked, lease_aged, let_go, posted, tap,
                      told, with_card)

DECLINED = copy_text.R_DECLINED.format(label=cards.md("Pay €84.20"))
APPLYING = ("The operator answered the question; Casa Browser is finishing it. Call run_wait: "
            "it returns with what happened.")
TASK = ["Task (invoice): Download invoice 0.", "A correct result: A PDF."]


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


@pytest.fixture
def live_page(monkeypatch):
    """Casa Browser's page has an address, and a question card opens the live view by its
    own button."""
    monkeypatch.setattr(tools_ops, "_page_url", lambda: HA)
    monkeypatch.setattr(tools_ops, "_live_url", lambda: None)


def _in_live_view(env, card: dict) -> None:
    """The operator presses [Open live view] on the question's card, and has the new card."""
    with tooling.LOCK:
        out = json.loads(env.ok("tap_live", t=env.token(card, LIVE)))
    assert out["card"], out
    env.casa.deliver(out["card"])


def _live_asked(env, status: str = "delivered") -> str:
    """A running run that asked the operator into its live view; the run."""
    (run,) = admitted_run(env)
    env.app.set_state(run, "running")
    out = json.loads(env.ok("request_live_view", run_id=run, purpose="assist",
                            reason="Set the pickup time to 19:30."))
    assert out["live"], out
    env.casa.deliver(out["live"], status)
    assert env.app.runs[run]["state"] == "waiting_live"
    return run


# -- the wait ends when what the operator is asked changes ---------------------------------

def test_it_returns_when_the_operator_answers(tree, pipe, child):
    run, _, card = with_card(tree)
    tree.casa.judge_script = [SAME]
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 1.5)               # past max_wait_s: no deadline while it holds
    receipt = json.loads(child("apply_tap", {"t": tree.token(card, CONFIRM)}).result())["receipt"]
    assert receipt == copy_text.R_DONE.format(label=cards.md("Pay €84.20"))
    text = srv.text(waiting)
    lines = text.split("\n")
    assert lines[0] == answer_line("Yes, Pay €84.20", receipt)
    assert lines[1:] == [f"Run {run}: running.", *TASK]
    assert len(answer_lines(text)) == 1 and told(run) == [1]


def test_it_waits_for_an_answer_still_being_applied(tree, pipe, child):
    """The tap's own process has given the app the answer and has not yet written what
    happened: the wait sees the run leave its state, and returns only with the receipt."""
    run, _, card = with_card(tree)
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    tapping = child("apply_tap", {"t": tree.token(card, NOT_NOW)}, hold="before_receipt")
    tapping.held()
    assert tree.app.runs[run]["state"] == "running" and state.answers_in_progress(run)
    assert srv.waits(waiting, 0.6)
    receipt = json.loads(tapping.result())["receipt"]
    text = srv.text(waiting)
    assert text.split("\n")[:2] == [answer_line("Not now", receipt), f"Run {run}: running."]
    assert text.count(receipt.replace("\\", "")) == 1 and len(answer_lines(text)) == 1
    assert APPLYING not in text and copy_text.ANSWER_IN_PROGRESS not in text


def test_a_wait_that_starts_after_the_app_moved_on(tree, pipe, child):
    run, _, card = with_card(tree)
    tapping = child("apply_tap", {"t": tree.token(card, NOT_NOW)}, hold="before_receipt")
    tapping.held()
    assert tree.app.runs[run]["state"] == "running"
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.6)
    receipt = json.loads(tapping.result())["receipt"]
    text = srv.text(waiting)
    assert text.split("\n")[:2] == [answer_line("Not now", receipt), f"Run {run}: running."]
    assert text.count(receipt.replace("\\", "")) == 1 and len(answer_lines(text)) == 1
    assert APPLYING not in text and copy_text.ANSWER_IN_PROGRESS not in text


def test_asked_again_without_a_change_of_state(tree, pipe, child):
    """The operator's Yes meets a page that changed: the app rechecks, presses nothing and
    asks a new question, and the run is in the same state before and after. The wait is
    woken by the answer's own record, and what it says is about the new question."""
    run, old, card = with_card(tree)
    tree.casa.judge_script = [CHANGED, ASK]
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    tapping = child("apply_tap", {"t": tree.token(card, CONFIRM)}, hold="before_post")
    tapping.held()
    assert srv.waits(waiting, 0.6)               # the app has heard nothing yet
    assert tree.app.answers == [] and tree.app.runs[run]["pending_question"] == old
    receipt = json.loads(tapping.result())["receipt"]
    assert receipt == copy_text.R_ASK_AGAIN
    new = tree.app.runs[run]
    assert new["state"] == "waiting_approval" and new["pending_question"] not in (None, old)
    lines = srv.text(waiting).split("\n")
    assert lines == [answer_line("Yes, Pay €84.20", receipt), f"Run {run}: waiting_approval.",
                     *TASK, copy_text.QUESTION_WAITING, copy_text.POST_CARD_FIRST]
    assert len(tree.app.answers) == 1


def test_a_new_question_in_the_same_state_ends_the_wait(tree, pipe):
    """The app can answer one question and ask another without the run's state moving; here
    the new question's card is already with the operator, so only the question differs."""
    run, _, _ = with_card(tree)
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    with tooling.LOCK:                           # between two looks of the wait
        state.mint_tap("q_not_now", {"run_id": run, "question_id": "q-next"}, "card-next")
        state.put_delivery("casa-cap-next", "card", run, None, None, "card-next")
        state.settle_delivery("casa-cap-next", "delivered")
        tree.app.set_state(run, "waiting_approval", "q-next")
    assert srv.text(waiting, 3).split("\n") == [
        f"Run {run}: waiting_approval.", *TASK, copy_text.TREE_FORM["QUESTION_OPEN"],
        copy_text.WAIT_AGAIN]


def test_a_tap_before_the_wait_is_still_told(tree):
    run, _, card = with_card(tree)               # post_question
    receipt = tap(tree, card, NOT_NOW)           # the tap, before any other call
    lines = tree.ok("run_wait", run_id=run, max_wait_s=1).split("\n")
    assert lines == [answer_line("Not now", receipt), f"Run {run}: running.", *TASK]


@pytest.mark.parametrize("how", ["the question lapses", "the live view opens"])
def test_an_earlier_answer_is_not_shown_as_this_ones(tree, pipe, live_page, how):
    run, _, card = with_card(tree)
    tree.casa.judge_script = [SAME]
    tap(tree, card, CONFIRM)
    assert tree.ok("run_observe", run_id=run).startswith(ANSWER) and told(run) == [1]
    _, second = asked(tree, run)
    card = posted(tree, run)
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    if how == "the question lapses":
        tree.app.questions[second]["state"] = "lapsed"
        tree.app.set_state(run, "running")
        now = "running"
    else:
        _in_live_view(tree, card)
        now = "waiting_live"
    text = srv.text(waiting)
    assert text.split("\n")[0] == f"Run {run}: {now}." and ANSWER not in text


def test_a_lapsed_question_ends_the_wait(tree, pipe):
    run, qid, _ = with_card(tree)
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    tree.app.questions[qid]["state"] = "lapsed"
    tree.app.add_event(run, "question_lapsed", text_masked="The question lapsed after an hour.")
    tree.app.set_state(run, "running")
    assert srv.text(waiting).split("\n") == [
        f"Run {run}: running.", *TASK, "Recent steps:",
        "#1 question_lapsed: The question lapsed after an hour."]


def _card_lapsed(run: str, ago: float) -> None:
    """The run's question card as if its hour had passed `ago` seconds back."""
    with state._tx() as con:
        con.execute("UPDATE cards SET expires_at = ? WHERE run_id = ? AND purpose = 'question'",
                    (time.time() - ago, run))


def test_a_card_whose_hour_just_passed_is_waited_with_until_the_app_lapses_it(tree, pipe):
    """The app lapses a question within its sweep of the hour, a few seconds after the card's
    hour: in those seconds the question is not posted again (the operator would get a second
    card for a question about to end); the wait goes on until the app has lapsed it."""
    run, qid, _ = with_card(tree)
    _card_lapsed(run, 1)
    cards_before = len([d for d in tree.casa.deposits if d["slot"] == "card"])
    # a call with no progress token returns at max_wait_s, in the seconds before the app lapses it
    assert tree.ok("run_wait", run_id=run, max_wait_s=1).split("\n") == [
        f"Run {run}: waiting_approval.", *TASK, copy_text.WAIT_AGAIN]
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 1.5)               # the app still lists the question
    tree.app.questions[qid]["state"] = "lapsed"
    tree.app.add_event(run, "question_expired",
                       text_masked="The question expired unanswered; nothing was done.")
    tree.app.set_state(run, "running")
    text = srv.text(waiting)
    assert text.split("\n") == [
        f"Run {run}: running.", *TASK, "Recent steps:",
        "#1 question_expired: The question expired unanswered; nothing was done."]
    assert copy_text.POST_CARD_FIRST not in text and copy_text.QUESTION_WAITING not in text
    assert "post_question" not in text
    assert len([d for d in tree.casa.deposits if d["slot"] == "card"]) == cards_before


def test_a_card_lapsed_past_the_grace_is_posted_again(tree):
    """An app that has not lapsed the question well after the card's hour is not waited on."""
    run, _, _ = with_card(tree)
    _card_lapsed(run, tools_run.LAPSE_GRACE_S + 1)
    started = time.monotonic()
    lines = tree.ok("run_wait", run_id=run, max_wait_s=30).split("\n")
    assert time.monotonic() - started < 0.5
    assert lines == [f"Run {run}: waiting_approval.", *TASK, copy_text.QUESTION_WAITING,
                     copy_text.POST_CARD_FIRST]


# -- nothing in front of the operator ------------------------------------------------------

def test_it_returns_at_once_without_a_card(tree):
    (run,) = admitted_run(tree)
    tree.app.set_state(run, "waiting_approval", "q1")
    started = time.monotonic()
    lines = tree.ok("run_wait", run_id=run, max_wait_s=30).split("\n")
    assert time.monotonic() - started < 0.5
    assert lines == [f"Run {run}: waiting_approval.", *TASK, copy_text.QUESTION_WAITING,
                     copy_text.POST_CARD_FIRST]


def test_a_withheld_card_is_not_waited_on(tree, pipe, monkeypatch):
    run, _ = asked(tree)
    posted(tree, run, "withheld")
    started = time.monotonic()
    lines = tree.ok("run_wait", run_id=run, max_wait_s=30).split("\n")
    assert time.monotonic() - started < 1
    assert lines == [f"Run {run}: waiting_approval.", *TASK, copy_text.QUESTION_WITHHELD,
                     copy_text.POST_CARD_FIRST]

    # Casa has not said yet what became of the card, and then says it withheld it
    monkeypatch.setattr(tools_run, "DELIVERY_POLL_S", 0.1)
    run, _ = asked(tree)
    posted(tree, run, None)
    (pending,) = [d for d in state.pending_deliveries() if d.run_id == run]
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    tree.casa.deliver(pending.reference, "withheld")
    lines = srv.text(waiting, 2).split("\n")
    assert lines == [f"Run {run}: waiting_approval.", *TASK, copy_text.QUESTION_WITHHELD,
                     copy_text.POST_CARD_FIRST]


STATUS_ROUTE = "/internal/broker/delivery-status"


def _asked_about(env, reference: str) -> int:
    """How often Casa was asked what became of the deposit."""
    return len([body for path, body in env.casa.calls
                if path == STATUS_ROUTE and body.get("reference") == reference])


def test_a_card_casa_has_forgotten_is_posted_again(tree, pipe):
    """Casa keeps a card's buttons in memory: once it has restarted, a card it had delivered
    takes no tap, and it answers `unknown` for it. A wait that begins on such a card asks,
    once, and says to post the question again; the operator gets a new card."""
    run, qid, _ = with_card(tree)
    assert tree.ok("run_wait", run_id=run, max_wait_s=1).split("\n")[-1] == copy_text.WAIT_AGAIN
    (old,) = state.question_cards(run, qid)
    reference = state.card_delivery(old.group).reference
    assert state.card_delivery_status(old.group) == "delivered"

    # Casa still has it: the wait asks once and goes on as it did
    tree.casa.calls.clear()
    started = time.monotonic()
    lines = tree.ok("run_wait", run_id=run, max_wait_s=1).split("\n")
    assert 0.8 <= time.monotonic() - started < 2.5
    assert lines == [f"Run {run}: waiting_approval.", *TASK,
                     copy_text.TREE_FORM["QUESTION_OPEN"], copy_text.WAIT_AGAIN]
    assert _asked_about(tree, reference) == 1

    # Casa cannot be asked: the card stays as it was
    tree.casa.overrides[STATUS_ROUTE] = (500, "boom")
    assert tree.ok("run_wait", run_id=run, max_wait_s=1).split("\n") == lines
    del tree.casa.overrides[STATUS_ROUTE]
    assert state.open_card(run, time.time(), "question").group == old.group

    # Casa has restarted
    tree.casa.delivery[reference] = {"status": "unknown", "repeat": False}
    tree.casa.calls.clear()
    started = time.monotonic()
    lines = tree.ok("run_wait", run_id=run, max_wait_s=30).split("\n")
    assert time.monotonic() - started < 1
    # one line says what happened to the card and what to do: nothing repeats it
    assert lines == [f"Run {run}: waiting_approval.", *TASK,
                     "The operator's card for this question stopped working when Casa "
                     "restarted: post the question again (post_question)."]
    assert lines[-1] == copy_text.CARD_FORGOTTEN
    assert tree.ok("continue_run", run_ref=run).split("\n")[-1] == copy_text.CARD_FORGOTTEN
    assert _asked_about(tree, reference) == 1
    assert state.open_card(run, time.time(), "question") is None
    assert tree.app.answers == [] and tree.app.runs[run]["pending_question"] == qid

    out = json.loads(tree.ok("post_question", run_id=run))
    assert out["card"] and out["card"] != reference
    tree.casa.deliver(out["card"])
    assert len([d for d in tree.casa.posted if d["slot"] == "card"]) == 2
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.5)               # the new card is waited on
    receipt = tap(tree, tree.card(), NOT_NOW)
    assert srv.text(waiting).split("\n")[:2] == [answer_line("Not now", receipt),
                                                 f"Run {run}: running."]


def test_a_live_link_that_did_not_arrive(tree, live_page):
    run = _live_asked(tree, "withheld")
    unsent = ("The live-view button did not reach the operator, and it cannot be sent again "
              "while the run waits for them: send one progress line saying the live view waits "
              "for them on Casa Browser's page, then call run_wait.")
    started = time.monotonic()
    lines = tree.ok("run_wait", run_id=run, max_wait_s=30).split("\n")
    assert time.monotonic() - started < 1
    assert lines == [f"Run {run}: waiting_live.", *TASK, "Recent steps:",
                     "#1 live_requested assist", unsent]
    assert len(tree.app.posts("/live")) == 1     # the app takes no second request for a view


def test_it_waits_once_the_operator_was_told_where_the_view_is(tree, pipe, live_page,
                                                               monkeypatch):
    """The button to the live view did not arrive, and the wait said so. Once a progress line
    has gone out after it, the operator knows where the view waits: the next wait waits."""
    run = _live_asked(tree, "withheld")
    unsent = copy_text.TREE_FORM["LIVE_UNSENT"]
    assert tree.ok("run_wait", run_id=run, max_wait_s=30).split("\n")[-1] == unsent
    out = json.loads(tree.ok("progress", run_id=run,
                             text="The live view waits for you on Casa Browser's page."))
    assert out["beat"] and out["note"] == copy_text.BEAT_SENT
    # a caller that cannot be told the call is alive gets its answer within max_wait_s
    started = time.monotonic()
    lines = tree.ok("run_wait", run_id=run, max_wait_s=1).split("\n")
    assert time.monotonic() - started >= 0.8
    assert lines[0] == f"Run {run}: waiting_live." and unsent not in lines
    assert lines[-2:] == [copy_text.TREE_FORM["LIVE_WAITING"], copy_text.WAIT_AGAIN]
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    tree.app.set_state(run, "live")              # they found the view
    assert srv.waits(waiting, 0.3)
    tree.app.set_state(run, "running")           # Done
    assert srv.text(waiting).split("\n")[0] == f"Run {run}: running."
    assert len(tree.app.posts("/live")) == 1

    # outside that session a progress line changes nothing: the turn is told once more
    monkeypatch.delenv("CASA_SESSION_KIND")
    run = _live_asked(tree, "withheld")
    tree.ok("progress", run_id=run, text="Still on it.")
    assert copy_text.LIVE_UNSENT in tree.ok("continue_run", run_ref=run).split("\n")


# -- a run that waits its turn -------------------------------------------------------------

def test_a_queued_run_is_waited_for(tree, pipe):
    (ahead,) = admitted_run(tree)
    tree.app.set_state(ahead, "running")
    (run,) = admitted_run(tree)
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 1.4)
    tree.app.set_state(ahead, "completed")
    tree.app.set_state(run, "running")
    assert srv.text(waiting).split("\n") == [f"Run {run}: running.", *TASK]


def test_a_run_queued_behind_a_task_nothing_works_on_is_handed_back(tree, pipe, monkeypatch):
    monkeypatch.setattr(continuation, "_driven", None)
    (ahead,) = admitted_run(tree)
    tree.app.set_state(ahead, "running")
    (run,) = admitted_run(tree)
    lease_aged(ahead, 700)
    started = time.monotonic()
    lines = tree.ok("run_wait", run_id=run, max_wait_s=30).split("\n")
    assert time.monotonic() - started < 1
    assert lines == [f"Run {run}: queued.", *TASK,
                     copy_text.WAIT_BLOCKED.format(run_id=ahead, minutes=11)]
    assert not tree.app.posts("/cancel") and tree.app.runs[ahead]["state"] == "running"
    waits_on = [f"Run {run}: queued.", *TASK, copy_text.WAIT_QUEUED]

    # a helper called for the run ahead a minute ago
    lease_aged(ahead, 60)
    assert tree.ok("run_wait", run_id=run, max_wait_s=1).split("\n") == waits_on

    # a call for the run ahead is open, however long ago it began
    srv = pipe()
    working = srv.ask("run_wait", run_id=ahead, max_wait_s=30)
    assert srv.waits(working, 0.3)
    lease_aged(ahead, 700)
    assert srv.text(srv.ask("run_wait", progress=False, run_id=run,
                            max_wait_s=1)).split("\n") == waits_on
    srv.cancel(working)
    let_go(ahead)

    # a run its own turns carry on, whose question the operator has: its lease says nothing
    tree.app.set_state(ahead, "completed")
    monkeypatch.delenv("CASA_SESSION_KIND")
    old, _, _ = with_card(tree)
    deliveries.settle_deliveries()
    monkeypatch.setenv("CASA_SESSION_KIND", "main")
    lease_aged(old, 720)
    assert not state.run_in_tree(old) and tree.app.runs[old]["state"] == "waiting_approval"
    assert tree.ok("run_wait", run_id=run, max_wait_s=1).split("\n") == waits_on
    assert not tree.app.posts("/cancel")


def test_a_run_queued_behind_its_own_request_is_not_waited_for(tree):
    first, second = admitted_run(tree, n=2)
    tree.app.set_state(first, "running")
    started = time.monotonic()
    lines = tree.ok("run_wait", run_id=second, max_wait_s=30).split("\n")
    assert time.monotonic() - started < 0.5
    assert lines == [f"Run {second}: queued.", "Task (invoice): Download invoice 1.", TASK[1],
                     copy_text.WAIT_OWN_FIRST.format(run_id=first)]


# -- a stop ----------------------------------------------------------------------------------

def test_a_stop_from_another_process_ends_the_wait(tree, pipe, child):
    run, _, _ = with_card(tree)
    key = state.run_binding(run).request_group
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    out = json.loads(child("stop_runs", {"ref": f"request:{key}"}).result())
    assert out["outcome"] == "stopped" and tree.app.runs[run]["state"] == "cancelled"
    assert srv.text(waiting) == (
        "The operator stopped this browsing themselves and has been told. Make no more calls "
        "for it. End now; your result is one line saying they stopped it.")


# -- the live view ---------------------------------------------------------------------------

def test_the_live_view_is_waited_through(tree, pipe, live_page):
    run = _live_asked(tree)
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    tree.app.set_state(run, "live")              # the operator opens the view
    assert srv.waits(waiting, 0.3)
    tree.app.set_state(run, "running")           # and presses Done
    assert srv.text(waiting).split("\n")[0] == f"Run {run}: running."

    # a view opened from a question: Done brings the question back
    run, qid, card = with_card(tree)
    _in_live_view(tree, card)
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    tree.app.set_state(run, "live", qid)
    assert srv.waits(waiting, 0.3)
    tree.app.set_state(run, "waiting_approval", qid)
    assert srv.text(waiting).split("\n") == [
        f"Run {run}: waiting_approval.", *TASK,
        "The operator's question about this is open. Call run_wait: it returns when they have "
        "answered.", copy_text.WAIT_AGAIN]


def test_the_question_lapses_while_the_view_is_open(tree, pipe, live_page):
    run, qid, card = with_card(tree)
    _in_live_view(tree, card)
    tree.app.set_state(run, "live", qid)
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    tree.app.questions[qid]["state"] = "lapsed"  # its hour passed; they still hold the page
    tree.app.set_state(run, "live")
    assert srv.waits(waiting, 1.2)
    tree.app.set_state(run, "running")           # Done
    assert srv.text(waiting).split("\n")[0] == f"Run {run}: running."


def test_an_answer_while_the_view_is_open_is_told(tree, pipe, live_page):
    """The operator taps Yes on the question while its live view is open: the app takes no
    answer and nothing about the run changes. The wait still returns, to say what they were
    told."""
    run, qid, card = with_card(tree)
    _in_live_view(tree, card)
    tree.app.set_state(run, "live", qid)
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    assert tap(tree, tree.card(), CONFIRM) == copy_text.R_LIVE_FIRST
    assert tree.app.runs[run]["state"] == "live"
    assert srv.text(waiting, 3).split("\n") == [
        answer_line("Yes, Pay €84.20", copy_text.R_LIVE_FIRST), f"Run {run}: live.", *TASK,
        copy_text.QUESTION_WAITING, copy_text.TREE_FORM["LIVE_WAITING"], copy_text.WAIT_AGAIN]


def test_the_whole_text_after_a_move_to_the_live_view(tree, live_page):
    run, _, card = with_card(tree)
    _in_live_view(tree, card)
    text = tree.ok("run_wait", run_id=run, max_wait_s=1)
    assert text.split("\n") == [
        f"Run {run}: waiting_live.",
        "Task (invoice): Download invoice 0.",
        "A correct result: A PDF.",
        "The operator's question about this is open. Call run_wait: it returns when they have "
        "answered.",
        "The operator has the live view. Call run_wait: it returns when they have pressed "
        "Done, or when the view has expired unopened.",
        "The run waits for the operator. Call run_wait again: it returns when they have acted."]
    assert not any(words in text for words in ("End your turn", "end your turn", "<silent/>"))


# -- an answer that takes long, and a caller that cannot be told the call is alive ----------

def test_an_answer_that_does_not_settle_in_time(tree, pipe, child, monkeypatch):
    """The tap's process is alive and has not finished the answer when the time to wait for
    it is over: the result says that and nothing about what to do with the question."""
    monkeypatch.setattr(tools_run, "ANSWER_SETTLE_S", 0.3)
    run, _, card = with_card(tree)
    tree.app.add_event(run, "action", text_masked="Opened the invoice.")
    whole = [APPLYING, f"Run {run}: waiting_approval.", *TASK, "Recent steps:",
             "#1 action: Opened the invoice."]
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    tapping = child("apply_tap", {"t": tree.token(card, NOT_NOW)}, hold="before_post")
    tapping.held()
    # the answer's record alone ends the wait: the app has heard nothing
    assert srv.text(waiting, 3).split("\n") == whole
    assert tree.app.answers == [] and told(run) == [0]
    # and a wait that starts now does not wait for the operator either
    started = time.monotonic()
    assert srv.text(srv.ask("run_wait", run_id=run, max_wait_s=30), 3).split("\n") == whole
    assert 0.3 <= time.monotonic() - started < 2
    receipt = json.loads(tapping.result())["receipt"]
    lines = tree.ok("run_wait", run_id=run, max_wait_s=1).split("\n")
    assert lines[0] == answer_line("Not now", receipt) and APPLYING not in lines


def test_a_look_at_the_app_that_fails_is_one_round(tree, pipe):
    """The app failing to answer a look or two ends no wait; three in a row end it, with
    the app's failure as the result."""
    run, _, _ = with_card(tree)
    srv = pipe()
    waiting = srv.ask("run_wait", run_id=run, max_wait_s=1)
    assert srv.waits(waiting, 0.3)
    tree.app.fail_next[("GET", "/v1/runs")] = 2
    assert srv.waits(waiting, 0.5) and tree.app.fail_next[("GET", "/v1/runs")] == 0
    tree.app.fail_next[("GET", "/v1/runs")] = 3
    assert srv.text(waiting, 3) == f"{copy_text.UNEXPECTED} (bad_response)"


def test_without_a_progress_token_it_answers_within_max_wait(tree):
    run, _, _ = with_card(tree)
    started = time.monotonic()
    lines = tree.ok("run_wait", run_id=run, max_wait_s=1).split("\n")
    assert 0.8 <= time.monotonic() - started < 2.5
    assert lines[0] == f"Run {run}: waiting_approval." and lines[-1] == copy_text.WAIT_AGAIN
    assert copy_text.WAIT_AGAIN == ("The run waits for the operator. Call run_wait again: it "
                                    "returns when they have acted.")


def test_a_wait_shorter_than_one_look_still_waits(tree, monkeypatch):
    """A wait as long as the time between two looks at the app lasts its `max_wait_s`: it
    does not return at once, call after call."""
    monkeypatch.setattr(tools_run, "POLL_S", 2.0)
    (run,) = admitted_run(tree)
    tree.app.set_state(run, "running")
    started = time.monotonic()
    lines = tree.ok("run_wait", run_id=run, max_wait_s=2).split("\n")
    assert 1.9 <= time.monotonic() - started < 4
    assert lines == [f"Run {run}: running.", *TASK]
    # and a question the operator has, with a caller that cannot be told the call is alive
    run, _, _ = with_card(tree)
    started = time.monotonic()
    assert tree.ok("run_wait", run_id=run, max_wait_s=1).split("\n")[-1] == copy_text.WAIT_AGAIN
    assert 0.9 <= time.monotonic() - started < 3


def test_outside_a_tree_nothing_changed(env):
    run, _, _ = with_card(env)
    started = time.monotonic()
    lines = env.ok("run_wait", run_id=run, max_wait_s=1).split("\n")
    assert 0.8 <= time.monotonic() - started < 2.5
    assert lines == [f"Run {run}: waiting_approval.", "Running for 0 min.",
                     copy_text.END_TURN_WAITING]
    state.void_run_cards(run, "question")                # the question has no card any more
    assert env.ok("run_wait", run_id=run, max_wait_s=1).split("\n") == [
        f"Run {run}: waiting_approval.", "Running for 0 min.", copy_text.END_TURN_WAITING,
        copy_text.POST_CARD_FIRST]
