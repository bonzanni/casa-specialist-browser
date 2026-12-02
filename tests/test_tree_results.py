"""What the tools tell a helper in the specialist's own chat session: no result there tells it
to end its turn or to answer with the silence marker, since a call waits for the operator and
no turn ends to be continued. Each sentence that would has its form for that session in one
place (`copy_text.TREE_FORM`), or the reason it is never said there (`copy_text.NOT_IN_A_TREE`);
every result given there is checked by `conftest`'s autouse fixture. Outside that session each
sentence is the one it was."""
from __future__ import annotations

import json
import re

import pytest

import copy_text
import state
from conftest import TURN_END, admitted_run

TREE = copy_text.TREE_FORM
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
ASK = {"verdict": "ask", "category": "payment", "reason": "It pays the invoice.",
       "question": {"text": "Pay €84.20 for the October invoice to Utility Co?",
                    "confirm_label": "Pay €84.20", "extra_options": [],
                    "screenshot": "required", "highlight": ["€84.20"],
                    "text_incomplete": False}}
ANSWER = "The library opens at 9:00 on Saturdays."
CODE = "48-15Ax"


# -- check 1: one place decides ----------------------------------------------------------------

def _sentences() -> dict[str, str]:
    """Every string constant of `copy_text` and every string value of its dict constants (a
    dict value by `NAME['key']`), the two tables themselves left out."""
    out = {}
    for name, value in vars(copy_text).items():
        if not name.isupper() or name in ("TREE_FORM", "NOT_IN_A_TREE"):
            continue
        if isinstance(value, str):
            out[name] = value
        elif isinstance(value, dict):
            for key, item in value.items():
                if isinstance(item, str):
                    out[f"{name}[{key!r}]"] = item
    return out


def test_every_sentence_about_a_turns_end_has_its_tree_form_or_a_reason():
    caught = {name for name, text in _sentences().items() if TURN_END.search(text)}
    assert caught                                    # the pattern still reads the module
    for name in caught:
        assert (name in TREE) != (name in copy_text.NOT_IN_A_TREE), name
    assert not set(TREE) & set(copy_text.NOT_IN_A_TREE)
    for name, text in TREE.items():
        assert not TURN_END.search(text), name
        assert name in _sentences(), name           # a form of a sentence that exists
    for name, reason in copy_text.NOT_IN_A_TREE.items():
        assert name in _sentences() and reason, name


def test_say_reads_the_tree_form_only_in_a_tree(monkeypatch):
    monkeypatch.delenv("CASA_SESSION_KIND", raising=False)
    assert copy_text.say("QUESTION_OPEN") == copy_text.QUESTION_OPEN
    assert copy_text.say("ANSWER_SENT") == copy_text.HANDED_OVER_SILENT
    monkeypatch.setenv("CASA_SESSION_KIND", "main")
    assert copy_text.say("QUESTION_OPEN") == TREE["QUESTION_OPEN"]
    assert copy_text.say("UNKNOWN_RUN") == copy_text.UNKNOWN_RUN


# -- what each tool says -----------------------------------------------------------------------

def _asked(env) -> tuple[str, str]:
    """A run whose clicked step the check asked about: the run and what run_act said."""
    (run,) = admitted_run(env)
    env.app.judge = True
    env.app.question_shot = "shot1"
    env.app.screenshots[(run, "shot1")] = PNG
    env.casa.judge_script = [ASK]
    text = env.ok("run_act", run_id=run, kind="click", handle="e1",
                  generation=env.app.observation["generation"])
    assert env.app.runs[run]["state"] == "waiting_approval"
    return run, text


@pytest.mark.parametrize("in_tree", [True, False])
def test_a_posted_question_says_wait(env, monkeypatch, in_tree):
    if in_tree:
        monkeypatch.setenv("CASA_SESSION_KIND", "main")
    run, _ = _asked(env)
    out = json.loads(env.ok("post_question", run_id=run))
    ending = TREE["HANDED_OVER_SILENT"] if in_tree else copy_text.HANDED_OVER_SILENT
    assert out["note"] == copy_text.QUESTION_POSTED.format(ending=ending)
    env.casa.deliver(out["card"])
    text = env.ok("continue_run", run_ref=run)
    open_ = TREE["QUESTION_OPEN"] if in_tree else copy_text.QUESTION_OPEN
    assert open_ in text.split("\n")


@pytest.mark.parametrize("in_tree", [True, False])
def test_an_asked_step_says_post_then_wait(env, monkeypatch, in_tree):
    if in_tree:
        monkeypatch.setenv("CASA_SESSION_KIND", "main")
    _, text = _asked(env)
    asked = TREE["STEP_ASKED"] if in_tree else copy_text.STEP_ASKED
    assert asked in text.split("\n"), text
    if in_tree:
        assert TREE["STEP_ASKED"] == (
            "The operator must confirm this step: call post_question with run_id (it carries "
            "the page's picture), then call run_wait: it returns with their answer.")
        assert TREE["STEP_ASKED_PLAN"].endswith(
            "call post_question with run_id (it carries the page's picture), then call "
            "run_wait: it returns with their answer.")
        assert TREE["LOGIN_ASKED"] == (
            "Casa Browser asks the operator which 1Password login to use for this site: call "
            "post_question with run_id {run_id}, then call run_wait: it returns with their "
            "answer.")


@pytest.mark.parametrize("in_tree", [True, False])
def test_a_live_view_says_wait_for_done(env, monkeypatch, in_tree):
    import tools_ops
    monkeypatch.setattr(tools_ops, "_page_url", lambda: "https://ha.example/x")
    if in_tree:
        monkeypatch.setenv("CASA_SESSION_KIND", "main")
    (run,) = admitted_run(env)
    env.app.set_state(run, "running")
    out = json.loads(env.ok("request_live_view", run_id=run, purpose="assist",
                            reason="Set the pickup time to 19:30."))
    ending = TREE["HANDED_OVER_SILENT"] if in_tree else copy_text.HANDED_OVER_SILENT
    assert out["note"] == copy_text.LIVE_SENT.format(ending=ending)
    env.casa.deliver(out["live"])
    text = env.ok("continue_run", run_ref=run)
    waiting = TREE["LIVE_WAITING"] if in_tree else copy_text.LIVE_WAITING
    assert waiting in text.split("\n")
    if in_tree:
        assert TREE["LIVE_WAITING"] == (
            "The operator has the live view. Call run_wait: it returns when they have pressed "
            "Done, or when the view has expired unopened.")


@pytest.mark.parametrize("in_tree", [True, False])
def test_a_stopped_request_tells_the_helper_to_end(env, monkeypatch, in_tree):
    if in_tree:
        monkeypatch.setenv("CASA_SESSION_KIND", "main")
    (run,) = admitted_run(env)
    env.app.set_state(run, "running")
    env.ok("stop_runs", ref=f"request:{state.run_binding(run).request_group}")
    text = env.ok("run_observe", run_id=run)
    if in_tree:
        assert text == ("The operator stopped this browsing themselves and has been told. "
                        "Make no more calls for it. End now; your result is one line saying "
                        "they stopped it.")
    else:
        assert text == copy_text.STOPPED


def _finish(env, run) -> str:
    return json.loads(env.ok("run_finish", run_id=run, summary="Done.", file_ids=[],
                             source_ids=[], expectation_status="matched"))["note"]


def _continues(env) -> list:
    return [b for p, b in env.casa.calls if p.endswith("/continue")]


@pytest.mark.parametrize("in_tree", [True, False])
def test_finishing_names_the_next_run(env, monkeypatch, in_tree):
    if in_tree:
        monkeypatch.setenv("CASA_SESSION_KIND", "main")
    r1, r2 = admitted_run(env, n=2)
    env.app.set_state(r1, "running")
    env.casa.calls.clear()
    note = _finish(env, r1)
    if in_tree:
        assert f" The next run of this request is {r2}: carry on with it." in note
        assert _continues(env) == []
    else:
        assert copy_text.NEXT_QUEUED in note
        assert [b["run_ref"] for b in _continues(env)] == [r2]


def test_cancelling_a_run_its_own_turns_carry_on_names_the_next_one(env, monkeypatch):
    """The Fido the operator talks to cancels a run of a request started outside its chat
    session: the request's next run is handed to a new turn, as ever, and the result says
    whose it is."""
    r1, r2 = admitted_run(env, n=2)
    own = state.run_binding(r1).binding_ref
    monkeypatch.setenv("CASA_SESSION_KIND", "main")
    env.casa.requester["binding_ref"] = "casa-bind-" + "b" * 32
    env.casa.calls.clear()
    assert env.ok("run_cancel", run_id=r1) == (
        f"Cancelled the run. The next run of this request is {r2}; it is carried on by its "
        "own turns: leave it to them.")
    assert copy_text.NEXT_BY_TURNS == (" The next run of this request is {run_id}; it is "
                                       "carried on by its own turns: leave it to them.")
    assert [(b["binding_ref"], b["run_ref"], b["reason"]) for b in _continues(env)] == \
        [(own, r2, "next_run")]
    # with no next run, nothing is added
    assert env.ok("run_cancel", run_id=r2) == copy_text.CANCELLED


@pytest.mark.parametrize("in_tree", [True, False])
def test_finishing_says_who_reads_the_result(env, monkeypatch, in_tree):
    if in_tree:
        monkeypatch.setenv("CASA_SESSION_KIND", "main")
    (run,) = admitted_run(env)
    env.app.set_state(run, "running")
    note = _finish(env, run)
    if in_tree:
        assert note.startswith(copy_text.FINISHED.format(status="matched") + TREE[
            "SPEAK_TO_THE_OPERATOR"])
        assert TREE["SPEAK_TO_THE_OPERATOR"] == (
            " Your result goes to the Fido the operator talks to, not to the operator: say "
            "what you found or did, and what you showed them.")
    else:
        assert copy_text.SPEAK_TO_THE_OPERATOR in note


def _file(env, run, data=b"%PDF-1.4 x", name="invoice-march.pdf", mime="application/pdf"):
    fid = env.app.add_file(run, data, name, mime)
    state.put_file(fid, run, name, mime, len(data))
    return fid


@pytest.mark.parametrize("in_tree", [True, False])
def test_files_go_where_the_tool_says(env, monkeypatch, tmp_path, in_tree):
    handoff = tmp_path / "handoff"
    handoff.mkdir()
    monkeypatch.setenv("CASA_HANDOFF_DIR", str(handoff))
    import casa_handoff
    monkeypatch.setattr(casa_handoff, "root_dir", lambda: str(handoff))
    if in_tree:
        monkeypatch.setenv("CASA_SESSION_KIND", "main")
    assert env.casa.requester["requester_kind"] == "operator_resident"
    (run,) = admitted_run(env)
    fid = _file(env, run)
    out = json.loads(env.ok("deliver_file", run_id=run, file_id=fid, caption=""))
    assert out["file"] == env.casa.deposits[-1]["reference"]
    text = env.ok("handoff_files", run_id=run, file_ids=[fid])
    if in_tree:
        (published,) = (handoff / "browser").glob("*/invoice-march.pdf")
        assert text == copy_text.HANDED_OFF.format(items=f"invoice-march.pdf at {published}")
        assert published.read_bytes() == b"%PDF-1.4 x"
    else:
        assert text == copy_text.FILE_FOR_OPERATOR
        assert not (handoff / "browser").exists()


def test_the_tools_say_who_a_result_is_for():
    """A tool's description is read in every session. Which of the delivering tools to call
    is said by who receives the result, never by who the requester is (a helper's requester
    is Fido itself); and a request's runs start without a tap, so `start_runs` promises none.
    `deliver_file` states where a colleague's file goes as a rule that holds for every reader:
    `handoff_files` takes it in the specialist's own chat session, and outside it only for a
    request that came from that colleague; a file nobody can be handed is said in the result."""
    import browser_server  # noqa: F401 — registers every tool
    import tooling
    said = {name: tooling.TOOLS[name]["description"]
            for name in ("deliver_file", "show_sources", "handoff_files", "start_runs")}
    assert said["deliver_file"] == (
        "Send one of the run's files to the operator in Telegram, when the result is for the "
        "operator. A colleague's file goes through handoff_files: always in your own chat "
        "session, elsewhere only when the request came directly from that colleague. When "
        "whoever a file is for cannot receive it, say so in your result.")
    assert said["show_sources"].startswith(
        "Send the operator your answer to an open-web question with its sources beneath it, as "
        "one message, and finish the run, when the result is for the operator: answer is "
        "exactly what you would have replied;")
    assert said["start_runs"].startswith(
        "Start one or more Casa Browser runs for this request in one call. Each run: mode ")
    for name, description in said.items():
        assert "requester" not in description and "assistant" not in description, name
        assert "tap" not in description and "confirm" not in description, name


@pytest.mark.parametrize("in_tree", [True, False])
def test_sources_post_for_the_operator(env, monkeypatch, in_tree):
    if in_tree:
        monkeypatch.setenv("CASA_SESSION_KIND", "main")
    (run,) = admitted_run(env, mode="open_web", sites=[])
    env.app.set_state(run, "running")
    env.app.sources[run] = [{"source_id": "src0", "url": "https://a.example/1",
                             "title_masked": "Opening hours"}]
    out = json.loads(env.ok("show_sources", run_id=run, answer=ANSWER, source_ids=["src0"],
                            expectation_status="matched"))
    (dep,) = [d for d in env.casa.deposits if d["slot"] == "sources"]
    assert out["sources"] == dep["reference"] and ANSWER in dep["value"]
    sent = TREE["ANSWER_SENT"] if in_tree else copy_text.HANDED_OVER_SILENT
    assert out["note"] == copy_text.SOURCES_FINISHED.format(n=1, status="matched", after="",
                                                            ending=sent)
    env.casa.deliver(dep["reference"])
    note = _finish(env, run)
    assert note.endswith(copy_text.ANSWERED_WITH_SOURCES + " " + sent)
    if in_tree:
        assert TREE["ANSWER_SENT"] == ("The operator has the answer with its sources. Do not "
                                       "send it again; say in your result that it was sent.")
        assert "run_wait" not in out["note"] and "run_wait" not in note


def _code_run(env) -> str:
    (run,) = admitted_run(env)
    env.app.set_state(run, "running")
    env.app.code_sites[run] = "s1"
    env.app.add_event(run, "login_needed", outcome="needs_code",
                      text_masked="Utility Co asks for a sign-in code it sent.")
    return run


def test_a_sign_in_code_is_asked_for_as_the_result(tree):
    run = _code_run(tree)
    text = tree.ok("request_login_code", run_id=run)
    line = ("I need the sign-in code the Utility Co site just emailed (only an email from "
            f"Utility Co, received in the last few minutes), for run {run}. Resume me with the "
            "code.")
    assert text == ("End now with exactly this line as your whole result; you are resumed "
                    "with the code, and the run waits up to 10 minutes for it:\n" + line)
    hold = state.code_hold(run)
    assert hold is not None and hold.site_id == "s1" and not hold.redeemed
    waiting = tree.ok("continue_run", run_ref=run)
    assert waiting.split("\n")[0] == ("This run is still waiting for the sign-in code you "
                                      "asked for. End with one line saying you still need it.")
    tree.app.code_reply = {"outcome": "done"}
    assert tree.ok("run_login_code", run_id=run, code=CODE) == copy_text.CODE_SIGNED_IN
    assert state.code_hold(run) is None and tree.app.codes == [CODE]


def test_a_sign_in_code_is_asked_for_by_the_turn_outside_a_tree(env):
    run = _code_run(env)
    text = env.ok("request_login_code", run_id=run)
    assert text.startswith("End your turn now with exactly this line")
    assert re.search(rf"run {run}, request c[A-Za-z0-9_-]{{16}}, code <the code>", text)
