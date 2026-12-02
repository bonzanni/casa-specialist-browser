"""A request started from the specialist's own chat session (`CASA_SESSION_KIND=main`) is
marked before its first run is created. Such a request has no turn bound and no step bound,
Casa is never asked to continue it, it is driven only from that kind of session, and it
belongs to the plugin process that last passed the gate for one of its runs. A request
started from any other session keeps the rules it has, and each kind refuses to drive the
other's runs."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time

import pytest

import continuation
import copy_text
import state
import tooling
import tools_run
from conftest import SERVER, admitted_run

BIND_B = "casa-bind-" + "b" * 32
CODE = "48-15Ax"
REASONS = ("operator_answer", "next_run", "sweep")

ASK = {"verdict": "ask", "category": "payment", "reason": "It pays the invoice.",
       "question": {"text": "Pay €84.20 for the October invoice to Utility Co?",
                    "confirm_label": "Pay €84.20", "extra_options": [],
                    "screenshot": "required", "highlight": ["€84.20"],
                    "text_incomplete": False}}


def _session(monkeypatch, main: bool) -> None:
    """The kind of session the calls that follow are made from."""
    if main:
        monkeypatch.setenv("CASA_SESSION_KIND", "main")
    else:
        monkeypatch.delenv("CASA_SESSION_KIND", raising=False)


def _leases() -> list[tuple]:
    con = state._connect()
    try:
        return con.execute("SELECT run_id, pid, start_time, taken_at FROM leases "
                           "ORDER BY run_id").fetchall()
    finally:
        con.close()


def _gone_process() -> int:
    """The process id of a process that has ended."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(30)
    return child.pid


def _left_behind(runs, pid: int) -> list[tuple]:
    """The owner of every run's request, and every run's lease, name a process that is gone;
    the lease rows as they then stand."""
    with state._tx() as con:
        for run in runs:
            con.execute("INSERT OR REPLACE INTO leases (run_id, pid, start_time, taken_at) "
                        "VALUES (?, ?, '1', ?)", (run, pid, time.time()))
            con.execute("UPDATE admissions SET owner_pid = ?, owner_start = '1' WHERE tree = 1 "
                        "AND request_key = (SELECT request_group FROM intents WHERE run_id = ?)",
                        (pid, run))
    assert not any(state.owner_alive(run) for run in runs)
    return _leases()


def _owner(key: str) -> tuple:
    """The process a request's admission row names as its owner: (pid, start time)."""
    con = state._connect()
    try:
        return con.execute("SELECT owner_pid, owner_start FROM admissions "
                           "WHERE request_key = ?", (key,)).fetchone()
    finally:
        con.close()


def _batch(n: int) -> list[dict]:
    return [{"mode": "account", "sites": [{"site_id": "s1", "access": "account"}],
             "task_kind": "invoice", "task_text": f"Download invoice {i}.",
             "result_expectation": "A PDF."} for i in range(n)]


def _finish(env, run: str) -> str:
    return json.loads(env.ok("run_finish", run_id=run, summary="Done.", file_ids=[],
                             source_ids=[], expectation_status="matched"))["note"]


def _stop_list(env, monkeypatch) -> list[dict]:
    """The requests Casa lists under the operator's Stop, asked in a process that serves no
    session."""
    with monkeypatch.context() as outside:
        outside.delenv("CASA_SESSION_KIND", raising=False)
        return json.loads(env.ok("stop_runs"))["requests"]


def _continues(env) -> list[tuple]:
    return [(b["binding_ref"], b["run_ref"], b["reason"]) for p, b in env.casa.calls
            if p.endswith("/continue")]


_CHILD = r"""
import sys, json
sys.path.insert(0, {server!r})
import browser_server, tooling
print(json.dumps(tooling.call({name!r}, {args!r})))
"""


def _in_another_process(name: str, args: dict, *, main: bool) -> tuple[str, bool]:
    """One tool call made by a plugin process of its own."""
    child_env = dict(os.environ)
    child_env.pop("CASA_SESSION_KIND", None)
    if main:
        child_env["CASA_SESSION_KIND"] = "main"
    out = subprocess.run([sys.executable, "-c",
                          _CHILD.format(server=str(SERVER), name=name, args=args)],
                         capture_output=True, text=True, env=child_env, timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    text, is_error = json.loads(out.stdout.strip().splitlines()[-1])
    return text, is_error


# -- the mark and the owner ----------------------------------------------------------------

def test_start_runs_marks_the_request(env, monkeypatch):
    monkeypatch.setattr(continuation, "_driven", None)
    _session(monkeypatch, True)
    runs = admitted_run(env, n=2)
    for run in runs:
        assert state.run_in_tree(run) and state.owner_alive(run)
    # the request itself is this process's, whatever becomes of its runs' leases
    key = state.run_binding(runs[0]).request_group
    assert _owner(key) == (os.getpid(), state._start_time(os.getpid()))
    with state._tx() as con:
        con.execute("DELETE FROM leases")
    assert all(state.owner_alive(run) for run in runs)
    env.ok("continue_run", run_ref=runs[0])
    assert continuation._driven is None          # no run is handed on at a turn's end there
    b = state.run_binding(runs[0])
    cid = state.admission(b.request_group).confirmation_id
    for ref in (runs[1], f"request:{b.request_group}", f"intent:{b.request_id}",
                f"admission:{cid}"):
        assert state.ref_in_tree(ref), ref
    assert [row[1] for row in _leases()] == [os.getpid()] * 2

    _session(monkeypatch, False)
    (other,) = admitted_run(env)
    b = state.run_binding(other)
    cid = state.admission(b.request_group).confirmation_id
    for ref in (other, f"request:{b.request_group}", f"intent:{b.request_id}",
                f"admission:{cid}", "nope", "request:nope", "intent:nope", "admission:nope"):
        assert not state.ref_in_tree(ref), ref
    assert not state.run_in_tree(other) and not state.run_in_tree("nope")
    assert _owner(b.request_group) == (None, None)        # no owner outside that session
    assert continuation._driven == other
    assert all(state.run_in_tree(run) for run in runs)        # the first request's stays


def _between_creates(monkeypatch, then) -> None:
    """`then()` runs once: after the first run of the next request was created, and before
    its second is."""
    real = tools_run._post_run
    created: list[str] = []

    def post(client, body):
        if len(created) == 1:
            then()
        created.append(real(client, body))
        return created[-1]
    monkeypatch.setattr(tools_run, "_post_run", post)


def _swept_from_outside(monkeypatch) -> dict:
    """One pass of Casa's sweep, two minutes on, in a process that serves no session."""
    with monkeypatch.context() as outside:
        outside.delenv("CASA_SESSION_KIND", raising=False)
        return continuation.sweep_answer(time.time() + continuation.STALE_S + 10)


def test_a_request_is_marked_and_owned_before_its_second_run(env, monkeypatch):
    """Casa's sweep passes while a request of two runs is half created, and the app has
    already started the first: the request is marked and that run owned, so the sweep names
    nothing of it for a turn of its own."""
    _session(monkeypatch, True)
    seen: dict = {}

    def sweep() -> None:
        (first,) = env.app.runs
        env.app.set_state(first, "running")      # the app starts a run as soon as it has it
        seen["marked"] = state.run_in_tree(first)
        seen["owned"] = state.owner_alive(first)
        seen["swept"] = _swept_from_outside(monkeypatch)
    _between_creates(monkeypatch, sweep)
    first, second = admitted_run(env, n=2)
    assert seen == {"marked": True, "owned": True, "swept": {"runs": []}}
    assert state.run_in_tree(second) and state.owner_alive(second)
    assert _continues(env) == []


def test_a_request_created_in_part_is_marked_and_owned(env, monkeypatch):
    """The second run's create fails: the request is marked all the same and its first run
    is this process's, so the helper that started it carries that run on and no turn is ever
    asked for it."""
    _session(monkeypatch, True)
    env.app.fail_creates = {2}
    text = env.ok("start_runs", runs=_batch(2))
    (first,) = env.app.runs
    # nothing there creates the rest later, and the result does not say that anything will
    assert text == (f"Started 1 of 2 run(s): {first}. The others could not be started. Carry "
                    f"on with run {first}, and say in your result which part of the task was "
                    "not started.")
    assert text == copy_text.TREE_FORM["SUBMIT_PARTIAL"].format(done=1, total=2, ids=first,
                                                                first=first)
    key = state.run_binding(first).request_group
    assert state.run_in_tree(first) and state.ref_in_tree(f"request:{key}")
    assert state.owner_alive(first) and [row[1] for row in _leases()] == [os.getpid()]
    env.app.set_state(first, "running")
    assert _swept_from_outside(monkeypatch) == {"runs": []}
    observed = env.ok("run_observe", run_id=first)
    assert observed != copy_text.DRIVEN_BY_TURNS and "Invoices" in observed
    assert _continues(env) == []


def test_a_part_started_request_is_the_runs_that_started(env, monkeypatch):
    """The third of three creates fails. From there the request is its two runs: the result
    names them, finishing the first names the second and finishing the second names nothing,
    Casa's Stop list shows it by a run's state and drops it when both have ended, and the
    sweep then names it as ended."""
    _session(monkeypatch, True)
    env.app.fail_creates = {3}
    text = env.ok("start_runs", runs=_batch(3))
    r1, r2 = env.app.runs
    assert text == (f"Started 2 of 3 run(s): {r1}, {r2}. The others could not be started. "
                    f"Carry on with run {r1}, and say in your result which part of the task "
                    "was not started.")
    b = state.run_binding(r1)
    key = b.request_group
    assert state.admission(key).status == "submitted"
    status = json.loads(env.ok("browser_status"))["note"]
    assert f"- {r1}: queued" in status and f"- {r2}: queued" in status
    assert "not created yet" not in status
    env.app.set_state(r1, "running")
    assert _stop_list(env, monkeypatch) == [
        {"ref": f"request:{key}", "state": "running",
         "tasks": ["invoice: Download invoice 0.", "invoice: Download invoice 1."]}]
    assert "ended" not in _swept_from_outside(monkeypatch)

    env.casa.calls.clear()
    note = _finish(env, r1)
    assert f" The next run of this request is {r2}: carry on with it." in note
    env.app.set_state(r2, "running")
    note = _finish(env, r2)
    assert "next run" not in note and "intent:" not in note and "carry on" not in note
    assert note.startswith(copy_text.FINISHED.format(status="matched")
                           + copy_text.TREE_FORM["SPEAK_TO_THE_OPERATOR"])
    assert _continues(env) == []
    assert state.next_in_group(key) is None
    assert _stop_list(env, monkeypatch) == []
    assert _swept_from_outside(monkeypatch) == {
        "runs": [], "ended": [{"ref": f"request:{key}", "binding_ref": b.binding_ref}]}
    assert len(env.app.posts("/v1/runs")) == 3            # the third was asked for once


def test_a_request_none_of_whose_runs_started_is_over(env, monkeypatch):
    _session(monkeypatch, True)
    env.app.fail_creates = {1}
    text = env.ok("start_runs", runs=_batch(2))
    assert text == "None of the 2 run(s) could be started. Say so in your result."
    assert text == copy_text.NONE_STARTED.format(total=2)
    assert env.app.runs == {} and len(env.app.posts("/v1/runs")) == 1
    (key,) = state.tree_requests()
    row = state.admission(key)
    assert row.status == "submitted"
    status = json.loads(env.ok("browser_status"))["note"]
    assert "not created yet" not in status and "Runs for this request" not in status
    assert _stop_list(env, monkeypatch) == []
    # Casa posted the request's card when it admitted it: the sweep names the request as
    # ended, so that card does not stay as if something were going
    assert _swept_from_outside(monkeypatch) == {
        "runs": [], "ended": [{"ref": f"request:{key}", "binding_ref": row.binding_ref}]}
    assert _continues(env) == []


def test_outside_that_session_a_part_started_request_waits_for_its_turn(env, monkeypatch):
    """As it was: the request stays open, its missing run is named for a turn that creates
    it, and Casa's Stop list shows it as starting."""
    _session(monkeypatch, False)
    env.app.fail_creates = {2}
    text = env.ok("start_runs", runs=_batch(2))
    assert text == "Started 1 of 2 run(s); the rest are recorded and continue later."
    (first,) = env.app.runs
    b = state.run_binding(first)
    key = b.request_group
    assert state.admission(key).status == "submitting"
    missing = state.admission(key).request_ids[1]
    assert f"- request {missing}: not created yet" in json.loads(
        env.ok("browser_status"))["note"]
    env.app.set_state(first, "running")
    env.casa.calls.clear()
    assert copy_text.NEXT_QUEUED in _finish(env, first)
    assert _continues(env) == [(b.binding_ref, f"intent:{missing}", "next_run")]
    assert _stop_list(env, monkeypatch) == [
        {"ref": f"request:{key}", "state": "starting",
         "tasks": ["invoice: Download invoice 0.", "invoice: Download invoice 1."]}]
    out = continuation.sweep_answer(time.time() + continuation.STALE_S + 10)
    assert {"run_ref": f"intent:{missing}", "binding_ref": b.binding_ref} in out["runs"]
    assert "ended" not in out


def test_outside_that_session_a_request_is_never_marked(env, monkeypatch):
    _session(monkeypatch, False)
    monkeypatch.setattr(continuation, "_driven", None)
    seen: dict = {}

    def look() -> None:
        (first,) = env.app.runs
        seen["marked"] = state.run_in_tree(first) or bool(state.tree_requests())
        seen["leases"] = _leases()
    _between_creates(monkeypatch, look)
    first, second = admitted_run(env, n=2)
    assert seen == {"marked": False, "leases": []}
    assert not state.tree_requests()
    assert not state.run_in_tree(first) and not state.run_in_tree(second)
    # the turn's lease on the run it drives, written when every run exists, as it was
    assert [row[0] for row in _leases()] == [first] and continuation._driven == first


def test_the_mark_is_added_to_a_database_made_before_it(plugin_data):
    """A store written by the released plugin gets the column in place, and its requests read
    as started outside the specialist's own chat session."""
    import sqlite3
    con = sqlite3.connect(str(plugin_data / "fido.sqlite"))
    con.executescript("""
CREATE TABLE admissions (
    request_key TEXT PRIMARY KEY, binding_ref TEXT NOT NULL, requester_id TEXT NOT NULL,
    requester_kind TEXT NOT NULL, specs TEXT NOT NULL, request_ids TEXT NOT NULL,
    digests TEXT NOT NULL, status TEXT NOT NULL, confirmation_id TEXT UNIQUE,
    admissions TEXT, claimed_at REAL, created_at REAL NOT NULL, swept_at REAL);
INSERT INTO admissions VALUES ('k1', 'casa-bind-%s', 'assistant', 'operator_resident', '[]',
    '[]', '[]', 'submitted', 'conf-1', NULL, NULL, 1.0, NULL);
PRAGMA user_version = 1;
""" % ("a" * 32))
    con.close()
    assert not state.ref_in_tree("request:k1") and not state.ref_in_tree("admission:conf-1")
    state.set_request_tree("k1", True)
    assert state.ref_in_tree("request:k1") and state.ref_in_tree("admission:conf-1")
    assert state.admission("k1").status == "submitted"
    assert _owner("k1") == (os.getpid(), state._start_time(os.getpid()))
    state.set_request_tree("k1", False)
    assert _owner("k1") == (None, None)


# -- what does not apply ---------------------------------------------------------------------

def test_no_turn_bound_and_no_step_bound_in_a_tree(env, monkeypatch):
    _session(monkeypatch, True)
    (run,) = admitted_run(env)
    _session(monkeypatch, False)
    (other,) = admitted_run(env)
    monkeypatch.setattr(continuation, "_STARTED",
                        continuation._STARTED - continuation.TURN_BOUND_S - 60)
    env.casa.calls.clear()

    _session(monkeypatch, True)
    tooling.calls_made = continuation.STEP_BOUND + 5
    text = env.ok("run_observe", run_id=run)
    assert text.startswith("page p1 generation 1") and "Invoices" in text
    assert continuation.turn_remaining() == float("inf")
    assert _continues(env) == [] and env.casa.queue == set()

    _session(monkeypatch, False)
    tooling.calls_made = continuation.STEP_BOUND + 5
    assert env.ok("run_observe", run_id=other) == copy_text.END_TURN_BOUND
    assert continuation.turn_remaining() < 0


def test_the_loop_catch_still_applies_in_a_tree(tree):
    (run,) = admitted_run(tree)
    with state._tx() as con:
        con.execute("INSERT INTO run_calls (run_id, n) VALUES (?, ?)",
                    (run, continuation.LOOP_BOUND))
    tree.app.calls.clear()
    assert tree.ok("run_observe", run_id=run) == copy_text.FINISH_NOW
    assert tree.app.calls == []


def test_nothing_asks_casa_to_continue_a_marked_request(env, monkeypatch):
    _session(monkeypatch, True)
    r1, r2 = admitted_run(env, n=2)
    b = state.run_binding(r1)
    cid = state.admission(b.request_group).confirmation_id
    env.casa.calls.clear()
    for main in (True, False):               # without: a tap's process, and the sweep's
        _session(monkeypatch, main)
        for ref in (r1, r2, f"request:{b.request_group}", f"intent:{b.request_id}",
                    f"admission:{cid}"):
            for reason in REASONS:
                assert continuation.queue(b.binding_ref, ref, reason) is None
    assert env.casa.calls == [] and env.casa.queue == set()
    # a request started from any other session is still handed to a new turn
    (other,) = admitted_run(env)
    own = state.run_binding(other).binding_ref
    env.casa.calls.clear()
    for main in (False, True):
        _session(monkeypatch, main)
        assert continuation.queue(own, other, "sweep") in ("queued", "already_queued")
    assert _continues(env) == [(own, other, "sweep")] * 2


def test_continue_run_has_no_turn_ending_in_a_tree(env, monkeypatch):
    _session(monkeypatch, True)
    (run,) = admitted_run(env)
    text = env.ok("continue_run", run_ref=run)
    assert f"Run {run}: queued." in text and copy_text.CONTINUATION_ENDING not in text
    assert env.ok("continue_run", run_ref="nope") == copy_text.UNKNOWN_RUN
    text, is_error = env.call("continue_run")                 # a refused argument too
    assert is_error and copy_text.CONTINUATION_ENDING not in text

    _session(monkeypatch, False)
    (other,) = admitted_run(env)
    assert env.ok("continue_run", run_ref=other).endswith("\n" + copy_text.CONTINUATION_ENDING)
    assert env.ok("continue_run", run_ref="nope") == \
        f"{copy_text.UNKNOWN_RUN}\n{copy_text.CONTINUATION_ENDING}"


def test_a_run_in_a_tree_is_never_stopped_for_stalling(env, monkeypatch):
    """Outside a tree a second continuation that finds the run running, with nothing done on
    it since the first, stops it. In a tree one process carries the run, a continuation is
    only a look at where it stands, and no wake is recorded."""
    import tools_run
    _session(monkeypatch, True)
    (run,) = admitted_run(env)
    env.app.set_state(run, "running")
    for _ in range(2):
        tools_run._WOKEN.clear()
        assert f"Run {run}: running." in env.ok("continue_run", run_ref=run)
    assert env.app.runs[run]["state"] == "running" and not env.app.posts("/cancel")
    assert state.last_wake(run) is None

    _session(monkeypatch, False)
    (other,) = admitted_run(env)
    env.app.set_state(run, "queued")
    env.app.set_state(other, "running")
    tools_run._WOKEN.clear()
    assert f"Run {other}: running." in env.ok("continue_run", run_ref=other)
    tools_run._WOKEN.clear()
    assert env.ok("continue_run", run_ref=other).startswith(copy_text.STALLED)


# -- each kind drives only its own -----------------------------------------------------------

def test_a_run_is_driven_only_the_way_it_started(env, monkeypatch):
    _session(monkeypatch, False)
    (turns,) = admitted_run(env)
    _session(monkeypatch, True)
    (chat,) = admitted_run(env)
    of_turns, of_chat = state.run_binding(turns), state.run_binding(chat)
    rows = _leases()
    env.app.calls.clear()
    env.casa.calls.clear()

    # from the specialist's own chat session, a run that its own turns carry on
    for name, args in (("continue_run", {"run_ref": turns}),
                       ("run_observe", {"run_id": turns}),
                       ("run_wait", {"run_id": turns, "max_wait_s": 1}),
                       ("continue_run", {"run_ref": f"request:{of_turns.request_group}"}),
                       ("continue_run", {"run_ref": f"intent:{of_turns.request_id}"})):
        assert env.ok(name, **args) == copy_text.DRIVEN_BY_TURNS, name
    # and there a reference of its own kind of request is not a run
    cid = state.admission(of_chat.request_group).confirmation_id
    for ref in (f"request:{of_chat.request_group}", f"intent:{of_chat.request_id}",
                f"admission:{cid}"):
        assert env.ok("continue_run", run_ref=ref) == copy_text.NAME_THE_RUN, ref
    assert env.app.calls == [] and env.casa.calls == [] and _leases() == rows

    # from any other session, a run the specialist's own chat session carries on
    _session(monkeypatch, False)
    for name, args in (("continue_run", {"run_ref": chat}),
                       ("run_observe", {"run_id": chat}),
                       ("run_wait", {"run_id": chat, "max_wait_s": 1}),
                       ("continue_run", {"run_ref": f"request:{of_chat.request_group}"}),
                       ("continue_run", {"run_ref": f"admission:{cid}"})):
        assert env.ok(name, **args).split("\n")[0] == copy_text.DRIVEN_IN_CHAT, name
    assert env.app.calls == [] and env.casa.calls == [] and _leases() == rows
    assert state.run_in_tree(chat) and not state.run_in_tree(turns)
    assert {r["state"] for r in env.app.runs.values()} == {"queued"}


def test_a_reference_that_names_no_request_is_not_left_to_turns(env, monkeypatch):
    """In the specialist's own chat session a run is named by its id. A reference to a request
    this plugin has no record of gets that answer too: nothing carries on what it names."""
    _session(monkeypatch, True)
    env.app.calls.clear()
    env.casa.calls.clear()
    for ref in ("request:nope", "intent:nope", "admission:nope"):
        assert env.ok("continue_run", run_ref=ref) == copy_text.NAME_THE_RUN, ref
    assert env.app.calls == [] and env.casa.calls == []
    # outside it such a reference is answered as it was
    _session(monkeypatch, False)
    assert env.ok("continue_run", run_ref="request:nope").split("\n")[0] == \
        copy_text.ADMISSION_UNKNOWN
    assert env.ok("continue_run", run_ref="intent:nope").split("\n")[0] == copy_text.UNKNOWN_RUN


def test_a_refused_call_leaves_the_other_kinds_run_as_it_was(env, monkeypatch):
    _session(monkeypatch, False)
    r1, r2 = admitted_run(env, n=2)
    env.app.set_state(r1, "running")
    with state._tx() as con:
        con.execute("UPDATE leases SET taken_at = taken_at - 700")
    now = time.time()
    before = continuation.sweep_answer(now)
    assert [r["run_ref"] for r in before["runs"]] == [r1]
    rows = _leases()
    assert [row[0] for row in rows] == [r1]

    _session(monkeypatch, True)
    env.casa.requester["binding_ref"] = BIND_B
    assert env.ok("run_observe", run_id=r2) == copy_text.DRIVEN_BY_TURNS
    env.app.set_state(r1, "live")                # the operator is in its live view
    assert env.ok("run_cancel", run_id=r1) == copy_text.LIVE_IS_OPERATORS
    env.app.set_state(r1, "running")
    assert _leases() == rows

    _session(monkeypatch, False)
    assert continuation.sweep_answer(now) == before
    assert _leases() == rows


def test_the_fido_the_person_talks_to_can_cancel_either_kind(env, monkeypatch):
    _session(monkeypatch, False)
    t1, t2 = admitted_run(env, n=2)
    own = state.run_binding(t1).binding_ref
    _session(monkeypatch, True)
    env.casa.requester["binding_ref"] = BIND_B
    c1, c2 = admitted_run(env, n=2)
    rows = _leases()
    env.casa.calls.clear()
    for run in (c1, t1):
        assert env.ok("run_cancel", run_id=run).startswith(copy_text.CANCELLED)
        assert env.app.runs[run]["state"] == "cancelled" and state.is_terminal(run)
    # the next run of the request its own turns carry on is handed to a new turn; the other's
    # is not
    assert _continues(env) == [(own, t2, "next_run")]
    assert [row for row in _leases() if row[0] in (t1, t2)] == \
        [row for row in rows if row[0] in (t1, t2)]


# -- the owner ---------------------------------------------------------------------------------

def test_every_call_claims_the_requests_runs(tree):
    r1, r2 = admitted_run(tree, n=2)
    tree.app.set_state(r1, "running")
    gone = _gone_process()

    _left_behind((r1, r2), gone)
    assert "Invoices" in tree.ok("run_observe", run_id=r1)
    assert state.owner_alive(r1) and state.owner_alive(r2)

    _left_behind((r1, r2), gone)
    assert f"Run {r1}: running." in tree.ok("continue_run", run_ref=r1)
    assert state.owner_alive(r1) and state.owner_alive(r2)

    # a helper resumed after a restart that only checks where its run stands
    _left_behind((r1, r2), gone)
    state.put_code_hold(r1, "s1", "ctoken", "assistant", "operator_resident", time.time())
    assert tree.ok("continue_run", run_ref=r1) == copy_text.TREE_FORM["CODE_WAITING"]
    assert state.owner_alive(r1) and state.owner_alive(r2)
    assert [row[1] for row in _leases()] == [os.getpid()] * 2


def test_a_run_that_ended_is_not_claimed(tree):
    r1, r2 = admitted_run(tree, n=2)
    tree.ok("run_cancel", run_id=r1)
    rows = _left_behind((r1, r2), _gone_process())
    tree.ok("run_observe", run_id=r2)
    # the request is this process's again; the lease of the run that ended is not rewritten
    assert state.owner_alive(r2)
    assert [row for row in _leases() if row[0] == r1] == [row for row in rows if row[0] == r1]


def test_looking_claims_nothing(tree):
    r1, r2 = admitted_run(tree, n=2)
    rows = _left_behind((r1, r2), _gone_process())
    text, is_error = _in_another_process("browser_status", {}, main=True)
    assert not is_error and f"- {r1}: queued" in json.loads(text)["note"]
    assert _leases() == rows
    assert not state.owner_alive(r1) and not state.owner_alive(r2)


def test_a_resumed_helper_claims_its_run_first(tree):
    r1, r2 = admitted_run(tree, n=2)
    tree.app.set_state(r1, "running")
    _left_behind((r1, r2), _gone_process())
    assert f"Run {r2}: queued." in tree.ok("continue_run", run_ref=r2)
    assert state.owner_alive(r1) and state.owner_alive(r2)
    now = time.time()
    tree.app.calls.clear()
    for later in (700, 2 * 3600):
        continuation.sweep_answer(now + later)
    assert not tree.app.posts("/cancel")
    assert (tree.app.runs[r1]["state"], tree.app.runs[r2]["state"]) == ("running", "queued")
    assert not state.is_terminal(r1) and not state.is_terminal(r2)


def test_a_tap_leaves_a_marked_runs_owner_alone(tree):
    (run,) = admitted_run(tree)
    tree.app.judge = True
    tree.app.question_shot = "shot1"
    tree.app.screenshots[(run, "shot1")] = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
    tree.casa.judge_script = [ASK]
    tree.ok("run_act", run_id=run, kind="click", handle="e1",
            generation=tree.app.observation["generation"])
    assert tree.app.runs[run]["state"] == "waiting_approval"
    assert json.loads(tree.ok("post_question", run_id=run))["card"]
    rows = _leases()
    assert [(row[0], row[1]) for row in rows] == [(run, os.getpid())]
    tree.casa.calls.clear()
    # the tap's stored call runs in a process of its own, which is not the session's
    text, is_error = _in_another_process(
        "apply_tap", {"t": tree.token(tree.card(), "Not now")}, main=False)
    assert not is_error and json.loads(text)["receipt"]
    assert tree.app.posts("/answer")                      # the answer went to the app
    assert _leases() == rows and state.owner_alive(run)
    assert _continues(tree) == []


# -- whoever calls in the tree ------------------------------------------------------------------

def _hold_lapsed(run: str, ago: float) -> None:
    with state._tx() as con:
        con.execute("UPDATE code_holds SET until = ? WHERE run_id = ?",
                    (time.time() - ago, run))


def test_a_tree_call_may_work_on_any_tree_run(tree):
    (run,) = admitted_run(tree)
    tree.app.set_state(run, "running")
    tree.casa.requester["binding_ref"] = BIND_B        # another caller of the same session
    assert "Invoices" in tree.ok("run_observe", run_id=run)
    assert f"Run {run}: running." in tree.ok("continue_run", run_ref=run)
    assert state.run_binding(run).binding_ref != BIND_B

    # a sign-in code is entered with no request token
    tree.app.code_sites[run] = "s1"
    assert tree.ok("request_login_code", run_id=run).startswith("End now with exactly this line")
    tree.casa.calls.clear()
    assert tree.ok("run_login_code", run_id=run, code=CODE) == copy_text.CODE_SIGNED_IN
    assert tree.app.codes == [CODE] and len(tree.app.posts("/login-code")) == 1
    assert state.code_hold(run) is None

    # also long after the request for it lapsed, while the site still waits for the code
    tree.app.code_sites[run] = "s1"
    tree.ok("request_login_code", run_id=run)
    _hold_lapsed(run, 900)
    assert tree.ok("run_login_code", run_id=run, code=CODE) == copy_text.CODE_SIGNED_IN
    assert tree.app.codes == [CODE, CODE] and len(tree.app.posts("/login-code")) == 2
    assert _continues(tree) == []
    assert tree.ok("run_login_code", run_id="nope", code=CODE) == copy_text.UNKNOWN_RUN


def test_a_code_for_a_run_its_own_turns_carry_on_still_needs_its_request(env, monkeypatch):
    """A code asked for by a run started outside the specialist's own chat session can come
    back in a turn that session serves: the request's token and the requester decide, as
    anywhere, and nothing else of the run is reachable from there."""
    _session(monkeypatch, False)
    (run,) = admitted_run(env)
    env.app.set_state(run, "running")
    env.app.code_sites[run] = "s1"
    asked = env.ok("request_login_code", run_id=run)
    token = re.search(r"request (c[A-Za-z0-9_-]{16}), code <the code>", asked).group(1)
    own = state.run_binding(run).binding_ref
    env.casa.requester["binding_ref"] = BIND_B
    assert env.ok("run_observe", run_id=run) == copy_text.NOT_YOUR_RUN     # as it is today

    _session(monkeypatch, True)
    env.casa.calls.clear()
    assert env.ok("run_login_code", run_id=run, code=CODE) == copy_text.NOT_YOUR_RUN
    assert env.app.codes == []
    assert env.ok("run_login_code", run_id=run, code=CODE, request=token) == \
        copy_text.CODE_HANDED.format(site="Utility Co")
    assert env.app.codes == [CODE] and len(env.app.posts("/login-code")) == 1
    assert _continues(env) == [(own, run, "operator_answer")]
    assert env.ok("run_observe", run_id=run) == copy_text.DRIVEN_BY_TURNS
    assert env.ok("run_login_code", run_id="nope", code=CODE) == copy_text.UNKNOWN_RUN
    assert not state.run_in_tree(run)


# -- the run a call serves ----------------------------------------------------------------------

@pytest.fixture
def probe():
    """A throwaway tool that passes the gate for a run and says what the call then serves."""
    inside, let_go = threading.Event(), threading.Event()

    def fn(args: dict) -> str:
        continuation.require_binding(args["run_id"])
        seen = f"{tooling.served_run()} {tooling.in_flight(args['run_id'])}"
        if args.get("hold"):
            inside.set()
            let_go.wait(10)
        if args.get("cancelled"):
            raise tooling.Cancelled()
        return seen

    tooling.tool("_probe", "A test's own tool.", tooling.obj(
        ["run_id"], run_id=tooling.ID, hold={"type": "boolean"},
        cancelled={"type": "boolean"}))(fn)

    class Probe:
        entered = inside
        release = let_go
    yield Probe
    let_go.set()
    tooling.TOOLS.pop("_probe", None)


def test_a_call_serves_its_run_until_it_ends(env, monkeypatch, probe):
    _session(monkeypatch, True)
    (run,) = admitted_run(env)
    _session(monkeypatch, False)
    (other,) = admitted_run(env)

    _session(monkeypatch, True)
    assert not tooling.in_flight(run) and tooling.served_run() is None
    assert env.ok("_probe", run_id=run) == f"{run} True"
    assert not tooling.in_flight(run) and tooling.served_run() is None   # the call has ended
    # a refused call serves nothing; neither does a call for a run of the other kind
    assert env.ok("_probe", run_id=other) == copy_text.DRIVEN_BY_TURNS
    assert not tooling.in_flight(other)
    # a cancelled call lets go of its run
    with pytest.raises(tooling.Cancelled):
        env.call("_probe", run_id=run, cancelled=True)
    assert not tooling.in_flight(run) and tooling.served_run() is None

    # while another thread's call is open, it is in flight for every thread and served by one
    box: dict = {}
    worker = threading.Thread(
        target=lambda: box.update(out=env.call("_probe", run_id=run, hold=True)), daemon=True)
    worker.start()
    assert probe.entered.wait(10)
    assert tooling.in_flight(run) and tooling.served_run() is None
    assert not tooling.in_flight(other)
    probe.release.set()
    worker.join(10)
    assert box["out"] == (f"{run} True", False)
    assert not tooling.in_flight(run)

    _session(monkeypatch, False)
    assert env.ok("_probe", run_id=other) == "None False"     # outside a tree nothing is served
