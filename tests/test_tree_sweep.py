"""Casa's once-a-minute sweep and a request the specialist's own chat session carries on (a
marked request). The sweep never names one for a driver: the session's own process drives it.
Everything else the sweep does (a Stop the app did not take, a finish that is owed, the
requests that ended) applies to it as to any request. And the sweep ends a marked run whose
owner process has been gone for eleven minutes; while the owner lives, no clock ends anything,
however quiet the run is."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

import continuation
import copy_text
import state
import tools_run
from conftest import SERVER, admitted_run
from test_tree_mode import _in_another_process
from treewait import Child, gone_process, lease_aged, with_card

_OWNER = ("import sys; sys.path.insert(0, %r); import state; state.own(%r); "
          "print('ok', flush=True); sys.stdin.readline()")


class Owner:
    """A plugin process of its own that owns a run's request until it is ended: the
    specialist's own chat session's server, as the store sees it."""

    def __init__(self, run: str):
        self.proc = subprocess.Popen([sys.executable, "-c", _OWNER % (str(SERVER), run)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                     env=dict(os.environ))
        assert self.proc.stdout.readline().strip() == "ok"
        assert state.owner_alive(run)

    def end(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(30)
        self.proc.stdin.close()
        self.proc.stdout.close()


@pytest.fixture
def owner():
    made: list[Owner] = []

    def start(run: str) -> Owner:
        made.append(Owner(run))
        return made[-1]
    yield start
    for one in made:
        one.end()


def _disown(*runs: str) -> None:
    """The owner of every run's request, and every run's lease, name a process that has
    ended."""
    pid = gone_process()
    with state._tx() as con:
        for run in runs:
            con.execute("INSERT OR REPLACE INTO leases (run_id, pid, start_time, taken_at) "
                        "VALUES (?, ?, '1', ?)", (run, pid, time.time()))
            con.execute("UPDATE admissions SET owner_pid = ?, owner_start = '1' WHERE tree = 1 "
                        "AND request_key = (SELECT request_group FROM intents WHERE run_id = ?)",
                        (pid, run))
    assert not any(state.owner_alive(run) for run in runs)


def _pass(env, monkeypatch, now: float) -> dict:
    """One pass of Casa's sweep at `now`, in a process that serves no session; its answer."""
    with monkeypatch.context() as outside:
        outside.delenv("CASA_SESSION_KIND", raising=False)
        env.casa.calls.clear()
        out = continuation.sweep_answer(now)
        assert env.casa.calls == []                   # the sweep never calls Casa
    assert set(out) <= {"runs", "sweep_again_s", "ended"}
    return out


def _cancels(env, run: str) -> int:
    """How often the app was asked to cancel the run itself."""
    return len(env.app.posts(f"/v1/runs/{run}/cancel"))


def _request(run: str) -> dict:
    b = state.run_binding(run)
    return {"ref": f"request:{b.request_group}", "binding_ref": b.binding_ref}


def _untouched(env, run: str, app_state: str) -> None:
    assert _cancels(env, run) == 0 and env.app.runs[run]["state"] == app_state
    assert not state.is_terminal(run) and not state.owner_gone_ended(run)


# -- never named for a driver ------------------------------------------------------------------

NEEDS = ("running", "waiting_approval", "starting", "ended", "file", "intent", "admission")


def _in_need(env, need: str) -> tuple[str, str, str, str]:
    """A marked run whose owner is gone, in a condition for which the sweep names an unmarked
    request for a driver: the reference it would name, the request's key, the run and its
    binding."""
    (run,) = admitted_run(env)
    b = state.run_binding(run)
    assert state.run_in_tree(run)
    ref = run
    if need in ("running", "starting"):
        env.app.set_state(run, need)
    elif need == "waiting_approval":
        env.app.set_state(run, "waiting_approval", "q1")        # a question with no card
    elif need == "ended":
        env.app.set_state(run, "completed")                     # an ending nothing heard
    elif need == "file":
        env.app.set_state(run, "waiting_live")                  # by itself needs no driver
        state.put_delivery("casa-cap-" + "f" * 32, "file", run, "f1", None, None)
        state.settle_delivery("casa-cap-" + "f" * 32, "unknown")
    elif need == "intent":
        del env.app.runs[run]                                   # its create never answered
        with state._tx() as con:
            con.execute("UPDATE intents SET run_id = NULL WHERE run_id = ?", (run,))
        ref = f"intent:{b.request_id}"
    elif need == "admission":
        with state._tx() as con:
            con.execute("UPDATE admissions SET status = 'admitted' WHERE request_key = ?",
                        (b.request_group,))
        ref = f"request:{b.request_group}"
    _disown(run)
    return ref, b.request_group, run, b.binding_ref


@pytest.mark.parametrize("need", NEEDS)
def test_a_tree_run_is_never_named_for_a_driver(tree, monkeypatch, need):
    _in_need(tree, need)
    out = _pass(tree, monkeypatch, time.time() + continuation.STALE_S + 10)
    assert out["runs"] == [] and "sweep_again_s" not in out


@pytest.mark.parametrize("need", NEEDS)
def test_an_unmarked_run_is_named_as_before(tree, monkeypatch, need):
    """The same store rows, without the mark: today's whole answer."""
    ref, key, run, bref = _in_need(tree, need)
    state.set_request_tree(key, False)
    out = _pass(tree, monkeypatch, time.time() + continuation.STALE_S + 10)
    named = [{"binding_ref": bref, "run_ref": r}
             for r in ([run, ref] if need == "admission" else [ref])]
    expected = {"runs": named}
    if need == "ended":
        expected["ended"] = [{"binding_ref": bref, "ref": f"request:{key}"}]
    assert out == expected


# -- while the owner lives, nothing is ended ----------------------------------------------------

@pytest.mark.parametrize("how", ["running", "waiting_approval", "code_hold", "queued"])
def test_a_quiet_run_with_a_living_owner_is_never_ended(tree, monkeypatch, owner, how):
    (run,) = admitted_run(tree)
    app_state = "running" if how == "code_hold" else how
    tree.app.set_state(run, app_state, "q1" if how == "waiting_approval" else None)
    now = time.time()
    if how == "code_hold":                            # a sign-in code that never came
        state.put_code_hold(run, "s1", "ctoken", "assistant", "operator_resident",
                            now - 2 * 3600)
        assert state.code_hold(run).until < now
    owner(run)
    lease_aged(run, 2 * 3600)                         # its last call was two hours ago
    for later in (700, 2 * 3600, 24 * 3600):
        out = _pass(tree, monkeypatch, now + later)
        assert out["runs"] == []
        _untouched(tree, run, app_state)


# -- the owner is gone ---------------------------------------------------------------------------

@pytest.mark.parametrize("app_state", ["running", "waiting_approval", "waiting_live",
                                       "queued"])
def test_a_run_whose_owner_is_gone_is_ended_after_eleven_minutes(tree, monkeypatch, owner,
                                                                 app_state):
    assert continuation.OWNER_GONE_S == 660.0
    (run,) = admitted_run(tree)
    tree.app.set_state(run, app_state, "q1" if app_state == "waiting_approval" else None)
    alive = owner(run)
    now = time.time()
    _pass(tree, monkeypatch, now - 3600)              # a pass while the owner lived
    alive.end()
    assert not state.owner_alive(run)
    for later in (0, 600):                            # the first pass records it
        out = _pass(tree, monkeypatch, now + later)
        assert out["runs"] == [] and "ended" not in out
        _untouched(tree, run, app_state)
    out = _pass(tree, monkeypatch, now + 700)
    assert _cancels(tree, run) == 1 and tree.app.runs[run]["state"] == "cancelled"
    assert state.is_terminal(run) and state.owner_gone_ended(run)
    assert out["runs"] == []
    assert out["ended"] == [_request(run)]            # Casa marks its status card ended
    _pass(tree, monkeypatch, now + 760)
    assert _cancels(tree, run) == 1


def test_an_app_error_leaves_it_for_the_next_pass(tree, monkeypatch):
    (run,) = admitted_run(tree)
    tree.app.set_state(run, "running")
    _disown(run)
    now = time.time()
    _pass(tree, monkeypatch, now)
    tree.app.fail_next[("POST", f"/v1/runs/{run}/cancel")] = 1
    out = _pass(tree, monkeypatch, now + 700)
    assert _cancels(tree, run) == 1 and tree.app.runs[run]["state"] == "running"
    assert not state.is_terminal(run) and not state.owner_gone_ended(run)
    assert out["runs"] == []
    _pass(tree, monkeypatch, now + 760)
    assert _cancels(tree, run) == 2 and tree.app.runs[run]["state"] == "cancelled"
    assert state.is_terminal(run) and state.owner_gone_ended(run)


def test_a_run_its_own_turns_carry_on_is_never_ended_here(env, monkeypatch):
    """Beside a marked run that is ended, a run started outside the specialist's own chat
    session and as long without a driver is named for one, as it always was, and not ended."""
    (turns,) = admitted_run(env)
    monkeypatch.setenv("CASA_SESSION_KIND", "main")
    (chat,) = admitted_run(env)
    env.app.set_state(turns, "running")
    _disown(turns, chat)
    now = time.time()
    for later in (0, 700):
        out = _pass(env, monkeypatch, now + later)
        assert [r["run_ref"] for r in out["runs"]] == [turns]
    assert _cancels(env, chat) == 1 and state.owner_gone_ended(chat)
    assert _cancels(env, turns) == 0 and env.app.runs[turns]["state"] == "running"
    assert not state.is_terminal(turns) and not state.owner_gone_ended(turns)


def test_a_new_owner_in_time_keeps_the_run(tree, monkeypatch, owner):
    r1, r2 = admitted_run(tree, n=2)
    tree.app.set_state(r1, "running")
    first = owner(r1)
    first.end()
    now = time.time()
    _pass(tree, monkeypatch, now)
    owner(r2)                                         # 300 s later: a call for any of its runs
    assert state.owner_alive(r1) and state.owner_alive(r2)
    for later in (700, 2 * 3600):
        _pass(tree, monkeypatch, now + later)
        _untouched(tree, r1, "running")
        _untouched(tree, r2, "queued")


def test_the_eleven_minutes_start_again_after_a_later_owner(tree, monkeypatch, owner):
    """An owner that came and went between two passes: the time counts from the pass that
    first finds the run without it, not from the earlier owner's end."""
    (run,) = admitted_run(tree)
    tree.app.set_state(run, "running")
    _disown(run)
    now = time.time()
    _pass(tree, monkeypatch, now)
    owner(run).end()
    assert not state.owner_alive(run)
    _pass(tree, monkeypatch, now + 700)
    _untouched(tree, run, "running")
    _pass(tree, monkeypatch, now + 1300)
    _untouched(tree, run, "running")
    _pass(tree, monkeypatch, now + 1400)
    assert _cancels(tree, run) == 1 and state.owner_gone_ended(run)


def test_the_operator_in_the_live_view_is_never_ended(tree, monkeypatch):
    (run,) = admitted_run(tree)
    tree.app.set_state(run, "live")
    _disown(run)
    now = time.time()
    for later in (0, 700, 2 * 3600):
        out = _pass(tree, monkeypatch, now + later)
        # nothing is asked to look again sooner either: their Done ends the session's own wait
        assert out == {"runs": []}
        _untouched(tree, run, "live")
    # a run its own turns carry on still asks for the extra pass
    state.set_request_tree(state.run_binding(run).request_group, False)
    assert _pass(tree, monkeypatch, now + 2 * 3600)["sweep_again_s"] == \
        continuation.SWEEP_AGAIN_S


def test_a_stopped_request_is_left_to_its_stop(tree, monkeypatch):
    (run,) = admitted_run(tree)
    tree.app.set_state(run, "running")
    _disown(run)
    key = state.run_binding(run).request_group
    assert state.seal_request(key)                    # the operator's Stop, which the app has
    state.settle_stop(key)                            # taken and not yet carried out
    now = time.time()
    for later in (0, 700, 2 * 3600):
        out = _pass(tree, monkeypatch, now + later)
        assert out == {"runs": []}
        _untouched(tree, run, "running")
    assert tree.app.posts("/cancel") == []


# -- a run the sweep attaches --------------------------------------------------------------------
# The app keeps a run before it answers its create. When that answer is lost, `start_runs`
# counts the run as not started and this plugin does not know its id; the sweep finds it in
# the app's listing a minute later. It belongs to the session that started its request.

_ONE = [{"mode": "account", "sites": [{"site_id": "s1", "access": "account"}],
         "task_kind": "invoice", "task_text": "Download the invoice.",
         "result_expectation": "A PDF."}]


def _attached_by_the_sweep(env, monkeypatch, now: float) -> str:
    """The one run the app holds, which this plugin did not know: a pass of the sweep
    attaches it to its request; the run."""
    (run,) = env.app.runs
    assert state.run_binding(run) is None and state.tree_requests()
    env.app.set_state(run, "running")                 # the app starts a run as soon as it has it
    assert _pass(env, monkeypatch, now) == {"runs": []}
    assert state.run_binding(run) is not None and state.run_in_tree(run)
    return run


def test_a_run_attached_later_belongs_to_the_session_that_started_its_request(tree, monkeypatch):
    tree.app.lose_create_replies = 1
    assert tree.ok("start_runs", runs=_ONE) == copy_text.NONE_STARTED.format(total=1)
    now = time.time()
    run = _attached_by_the_sweep(tree, monkeypatch, now)
    assert state.owner_alive(run)                     # this process started the request
    for later in (700, 2 * 3600):
        assert _pass(tree, monkeypatch, now + later) == {"runs": []}
        _untouched(tree, run, "running")


def test_a_run_attached_later_is_ended_once_that_session_is_gone(tree, monkeypatch):
    tree.app.lose_create_replies = 1
    # the session's own process starts the request, and ends
    text, is_error = _in_another_process("start_runs", {"runs": _ONE}, main=True)
    assert not is_error and text == copy_text.NONE_STARTED.format(total=1)
    now = time.time()
    run = _attached_by_the_sweep(tree, monkeypatch, now)      # the pass that first misses it
    assert not state.owner_alive(run)
    _pass(tree, monkeypatch, now + 600)
    _untouched(tree, run, "running")
    out = _pass(tree, monkeypatch, now + 700)
    assert _cancels(tree, run) == 1 and tree.app.runs[run]["state"] == "cancelled"
    assert state.is_terminal(run) and state.owner_gone_ended(run)
    assert out == {"runs": [], "ended": [_request(run)]}
    _pass(tree, monkeypatch, now + 760)
    assert _cancels(tree, run) == 1


# -- what the sweep still does for a marked request ----------------------------------------------

def test_the_ended_list_still_names_a_tree_request(tree, monkeypatch):
    r1, r2 = admitted_run(tree, n=2)
    tree.app.set_state(r1, "completed")
    tree.app.set_state(r2, "running")
    _disown(r1, r2)
    now = time.time()
    assert _pass(tree, monkeypatch, now) == {"runs": []}        # one run still goes
    assert state.is_terminal(r1)                                # the end the app made is kept
    tree.app.set_state(r2, "failed")
    assert _pass(tree, monkeypatch, now + 60) == {"runs": [], "ended": [_request(r1)]}
    assert _cancels(tree, r1) == 0 and _cancels(tree, r2) == 0
    assert not state.owner_gone_ended(r1) and not state.owner_gone_ended(r2)


def test_an_owed_finish_is_still_retried(tree, monkeypatch):
    (run,) = admitted_run(tree)
    tree.app.set_state(run, "running")
    finish = {"summary_masked": "It opens at 9:00.", "file_ids": [], "source_ids": ["src0"],
              "expectation_status": "matched"}
    state.record_answer("casa-cap-" + "a" * 32, run, finish, ended=False)
    _disown(run)
    now = time.time()
    tree.app.fail_next[("POST", f"/v1/runs/{run}/finish")] = 1
    assert _pass(tree, monkeypatch, now) == {"runs": []}
    assert len(tree.app.posts("/finish")) == 1 and tree.app.runs[run]["state"] == "running"
    # the retry finishes it, in the pass that would otherwise end it for its owner's absence
    out = _pass(tree, monkeypatch, now + 700)
    assert len(tree.app.posts("/finish")) == 2 and tree.app.runs[run]["finish"] == finish
    assert tree.app.runs[run]["state"] == "completed" and state.is_terminal(run)
    assert _cancels(tree, run) == 0 and not state.owner_gone_ended(run)
    assert out == {"runs": [], "ended": [_request(run)]}


# -- after the sweep ended a run -----------------------------------------------------------------

def _ended_for_its_owner(env, monkeypatch, run: str) -> float:
    """The sweep ends the run, whose owner has been gone for eleven minutes; the time of the
    pass that did."""
    _disown(run)
    now = time.time()
    _pass(env, monkeypatch, now)
    _pass(env, monkeypatch, now + 700)
    assert env.app.runs[run]["state"] == "cancelled" and state.owner_gone_ended(run)
    return now + 700


def test_a_tap_on_an_ended_runs_card_says_so(tree, monkeypatch, tmp_path):
    run, qid, card = with_card(tree)
    own = state.run_binding(run).binding_ref
    _ended_for_its_owner(tree, monkeypatch, run)
    tree.app.questions[qid]["state"] = "lapsed"       # the app closes an ended run's question
    con = state._connect()
    leases = con.execute("SELECT run_id, pid, start_time FROM leases").fetchall()
    con.close()
    tree.casa.calls.clear()
    # the tap's stored call runs in a process of its own, which serves no session
    tap = Child(tmp_path, "apply_tap", {"t": tree.token(card, "Not now")})
    try:
        out = json.loads(tap.result())
    finally:
        tap.end()
    assert out == {"receipt": copy_text.R_NOT_CURRENT}
    assert not [b for p, b in tree.casa.calls if p.endswith("/continue")]
    assert tree.casa.queue == set()
    assert tree.app.runs[run]["state"] == "cancelled" and _cancels(tree, run) == 1
    con = state._connect()
    assert con.execute("SELECT run_id, pid, start_time FROM leases").fetchall() == leases
    con.close()
    assert own == state.run_binding(run).binding_ref


def test_the_helper_is_told_why_it_ended(tree, monkeypatch):
    assert copy_text.OWNER_GONE_ENDED == (
        "It was ended because the session that was working on it had been closed for more "
        "than ten minutes. If the task is still wanted, start it again.")
    monkeypatch.setattr(tools_run, "POLL_S", 0.05)
    run, other = (admitted_run(tree)[0] for _ in range(2))
    tree.app.set_state(run, "running")
    now = _ended_for_its_owner(tree, monkeypatch, run)
    ended = copy_text.RUN_ENDED.format(state="cancelled")
    for _ in range(2):                                # each time it asks
        lines = tree.ok("run_wait", run_id=run, max_wait_s=1).split("\n")
        assert lines[0] == f"Run {run}: cancelled."
        assert lines[-2:] == [ended, copy_text.OWNER_GONE_ENDED]
    assert tree.ok("continue_run", run_ref=run) == " ".join([
        copy_text.ALREADY_FINISHED.format(state="cancelled"), copy_text.OWNER_GONE_ENDED])
    # a run that ended any other way says nothing of the kind
    tree.app.set_state(other, "cancelled")
    lines = tree.ok("run_wait", run_id=other, max_wait_s=1).split("\n")
    assert lines[-1] == ended and copy_text.OWNER_GONE_ENDED not in lines
    assert copy_text.OWNER_GONE_ENDED not in tree.ok("continue_run", run_ref=other)
    # the reason is kept for a day, as the sweep's other records of an end are
    _pass(tree, monkeypatch, now + 23 * 3600)
    assert state.owner_gone_ended(run)
    _pass(tree, monkeypatch, now + 25 * 3600)
    assert not state.owner_gone_ended(run)
