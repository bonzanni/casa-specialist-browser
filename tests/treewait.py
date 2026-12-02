"""What the tests of waiting in the specialist's own chat session share: a run with a
question and its card, the server's pipe with calls that wait, and a tap applied by a
process of its own, which a test can hold at a point of its work.

Not a test module."""
from __future__ import annotations

import json
import os
import queue
import secrets
import subprocess
import sys
import time

import copy_text
import state
import tooling
from conftest import SERVER, admitted_run
from test_server_threads import CANCEL, Server, text_of

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
SAME = {"verdict": "same", "reason": "Nothing material changed.", "text_incomplete": False}
CHANGED = {"verdict": "changed", "reason": "A fee appeared.", "text_incomplete": False}
ASK = {"verdict": "ask", "category": "payment", "reason": "It pays the invoice.",
       "question": {"text": "Pay €84.20 for the October invoice to Utility Co?",
                    "confirm_label": "Pay €84.20", "extra_options": [],
                    "screenshot": "required", "highlight": ["€84.20"],
                    "text_incomplete": False}}
CONFIRM = "Yes, pay €84.20"
NOT_NOW = "Not now"
LIVE = "Open live view"
HA = "https://ha.example/hassio/ingress/abc_casa_browser"
#: how every line that tells an answer begins
ANSWER = "The operator's last answer"


def asked(env, run: str | None = None) -> tuple[str, str]:
    """A run (a new one unless given) whose clicked step the check asked about: the run and
    the question's id."""
    if run is None:
        (run,) = admitted_run(env)
    env.app.judge = True
    env.app.question_shot = "shot1"
    env.app.screenshots[(run, "shot1")] = PNG
    env.casa.judge_script = [ASK]
    env.ok("run_act", run_id=run, kind="click", handle="e1",
           generation=env.app.observation["generation"])
    qid = env.app.runs[run]["pending_question"]
    assert qid and env.app.runs[run]["state"] == "waiting_approval"
    return run, qid


def posted(env, run: str, status: str | None = "delivered") -> dict:
    """The run's question posted as its card, and what Casa then says became of it (None:
    nothing yet); the card."""
    out = json.loads(env.ok("post_question", run_id=run))
    assert out["card"], out
    if status is not None:
        env.casa.deliver(out["card"], status)
    return env.card()


def with_card(env) -> tuple[str, str, dict]:
    """A run that waits for the operator's answer to a question whose card they have."""
    run, qid = asked(env)
    return run, qid, posted(env, run)


def told(run: str) -> list[int]:
    """The `told` mark of each of the run's answers, in the order they were asked."""
    con = state._connect()
    try:
        return [r[0] for r in con.execute(
            "SELECT t.told FROM taps t JOIN cards c ON c.grp = t.grp WHERE c.run_id = ? "
            "AND t.progress IS NOT NULL ORDER BY c.seq", (run,))]
    finally:
        con.close()


def answer_line(answer: str, receipt: str) -> str:
    """The line that tells an answer just settled: what the operator answered, and the
    receipt they read, without its markdown escapes."""
    return copy_text.LAST_ANSWER.format(ago=" (0 min ago)", answer=answer,
                                        receipt=receipt.replace("\\", ""))


def answer_lines(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.startswith(ANSWER)]


def tap(env, card: dict, label: str) -> str:
    """The operator's tap on a button of the card, applied in this process the way its
    server runs a call (alone); the receipt they read."""
    with tooling.LOCK:
        return json.loads(env.ok("apply_tap", t=env.token(card, label)))["receipt"]


def gone_process() -> int:
    """The process id of a process that has ended."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(30)
    return child.pid


def let_go(run: str, timeout: float = 5.0) -> None:
    """Wait until no call of this process serves the run any more."""
    deadline = time.monotonic() + timeout
    while tooling.in_flight(run):
        assert time.monotonic() < deadline, "a call still serves the run"
        time.sleep(0.01)


def lease_aged(run: str, ago: float) -> None:
    """The run's lease as if it had last been written `ago` seconds back."""
    with state._tx() as con:
        con.execute("UPDATE leases SET taken_at = ? WHERE run_id = ?", (time.time() - ago, run))


class Pipe(Server):
    """The server of the specialist's own chat session over its pipe, with calls that wait:
    each call names a progress token unless told not to, as the client does."""

    def __init__(self, monkeypatch):
        super().__init__(monkeypatch)
        self._ids = 0

    def ask(self, name: str, *, progress: bool = True, **arguments) -> int:
        self._ids += 1
        self.call(self._ids, name, meta={"progressToken": self._ids} if progress else None,
                  **arguments)
        return self._ids

    def waits(self, rid: int, seconds: float) -> bool:
        """Whether request `rid` is still unanswered `seconds` from now."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                message = self._lines.get(timeout=max(deadline - time.monotonic(), 0.01))
            except queue.Empty:
                break
            assert message is not None, "the server's stdout closed"
            self.seen.append(message)
        return rid not in self.ids()

    def answer(self, rid, timeout: float = 5.0) -> dict:
        """The response to request `rid`, read already or still to come."""
        for message in self.seen:
            if message.get("id") == rid:
                return message
        return super().answer(rid, timeout)

    def text(self, rid: int, timeout: float = 10.0) -> str:
        """The text request `rid` is answered with."""
        return text_of(self.answer(rid, timeout))

    def cancel(self, rid: int) -> None:
        """The caller lets go of request `rid`; returns once the server has read the notice
        (it reads its input in order, and answers a listing itself)."""
        self.send({"jsonrpc": "2.0", "method": CANCEL, "params": {"requestId": rid}})
        self._ids += 1
        self.send({"jsonrpc": "2.0", "id": self._ids, "method": "tools/list"})
        self.answer(self._ids)

    def end(self) -> None:
        """Every call still waiting is let go, and the server returns."""
        for rid in range(1, self._ids + 1):
            self.send({"jsonrpc": "2.0", "method": CANCEL, "params": {"requestId": rid}})
        self.close()
        self.main.join(10)


_CHILD = r"""
import json, os, sys, time
sys.path.insert(0, {server!r})
import browser_server, state, tooling, tools_ops


def held(module, name):
    real = getattr(module, name)

    def waiting(*args, **kwargs):
        open({here!r}, "w").close()
        while not os.path.exists({go!r}):
            time.sleep(0.02)
        return real(*args, **kwargs)
    setattr(module, name, waiting)


if {hold!r} == "before_receipt":
    held(state, "finish_answer")
elif {hold!r} == "before_post":
    held(tools_ops, "_post_answer")
print(json.dumps(tooling.call({name!r}, {args!r})))
"""


class Child:
    """One tool call made by a plugin process of its own, which is not the specialist's
    own chat session's: a tap's stored call, or Casa's stop.

    `hold`: the process stops at that point of an answer's work until `release`:
    `before_post` (the token is redeemed and the answer recorded in progress, nothing sent to
    the app yet) or `before_receipt` (the app has the answer, the receipt is not written)."""

    def __init__(self, tmp_path, name: str, args: dict, hold: str | None = None):
        tag = secrets.token_hex(4)
        self._here = tmp_path / f"child-{tag}-here"
        self._go = tmp_path / f"child-{tag}-go"
        env = dict(os.environ)
        env.pop("CASA_SESSION_KIND", None)
        code = _CHILD.format(server=str(SERVER), here=str(self._here), go=str(self._go),
                             hold=hold, name=name, args=args)
        self.proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, env=env)

    def held(self, timeout: float = 30.0) -> None:
        """Wait until the process is at its hold."""
        deadline = time.monotonic() + timeout
        while not self._here.exists():
            assert self.proc.poll() is None, self.proc.stderr.read()[-2000:]
            assert time.monotonic() < deadline, "the process never reached its hold"
            time.sleep(0.02)

    def release(self) -> None:
        self._go.touch()

    def result(self, timeout: float = 60.0) -> str:
        """Let the process go on, and the text its call answered."""
        self.release()
        out, err = self.proc.communicate(timeout=timeout)
        assert self.proc.returncode == 0, err[-2000:]
        text, is_error = json.loads(out.strip().splitlines()[-1])
        assert not is_error, text
        return text

    def end(self) -> None:
        self.release()
        try:
            self.proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.communicate()
