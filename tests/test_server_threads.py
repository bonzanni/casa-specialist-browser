"""The server in the specialist's own chat session (`CASA_SESSION_KIND=main`): one process
serves that session and everything it starts, so each tool call is answered on its own
thread. The plugin's code still runs on one thread at a time; only a call that waits lets
another one in. Every other session keeps the loop that answers one request before it reads
the next.

The server runs in this process, on a thread, over a pipe pair for stdin and stdout; two
tests start it the way Casa does, as a process."""
from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time

import pytest

import browser_server
import casa_broker
import tooling
from conftest import SERVER, admitted_run
from tooling import obj

CANCEL = "notifications/cancelled"
PROGRESS = "notifications/progress"


class Server:
    """`browser_server.main()` on a thread, and what it writes, line by line."""

    def __init__(self, monkeypatch):
        r_in, w_in = os.pipe()
        r_out, w_out = os.pipe()
        self._to = os.fdopen(w_in, "w", encoding="utf-8")
        self._stdout = os.fdopen(w_out, "w", encoding="utf-8")
        self._from = os.fdopen(r_out, "r", encoding="utf-8")
        monkeypatch.setattr(sys, "stdin", os.fdopen(r_in, "r", encoding="utf-8"))
        monkeypatch.setattr(sys, "stdout", self._stdout)
        self._lines: queue.Queue = queue.Queue()
        #: every message read so far, in the order written
        self.seen: list[dict] = []
        self.main = threading.Thread(target=self._run, daemon=True)
        self._reader = threading.Thread(target=self._read, daemon=True)
        self.main.start()
        self._reader.start()

    def _run(self) -> None:
        try:
            browser_server.main()
        finally:
            self._stdout.close()

    def _read(self) -> None:
        for line in self._from:
            self._lines.put(json.loads(line))
        self._lines.put(None)

    def send(self, message: dict) -> None:
        self._to.write(json.dumps(message) + "\n")
        self._to.flush()

    def call(self, rid, name: str, meta: dict | None = None, **arguments) -> None:
        params = {"name": name, "arguments": arguments}
        if meta is not None:
            params["_meta"] = meta
        self.send({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": params})

    def next(self, timeout: float = 5.0) -> dict | None:
        """The next message written, or None once the server's stdout has closed."""
        try:
            message = self._lines.get(timeout=timeout)
        except queue.Empty:
            raise AssertionError(f"nothing was written within {timeout} s") from None
        if message is not None:
            self.seen.append(message)
        return message

    def answer(self, rid, timeout: float = 5.0) -> dict:
        """The response to request `rid`, also when it was read while another call's was
        awaited (two calls may answer in either order); what is written before it stays in
        `seen`."""
        for message in self.seen:
            if message.get("id") == rid:
                return message
        deadline = time.monotonic() + timeout
        while True:
            message = self.next(max(deadline - time.monotonic(), 0.01))
            assert message is not None, f"stdout closed before request {rid} was answered"
            if message.get("id") == rid:
                return message

    def close(self) -> None:
        """Stdin ends."""
        if not self._to.closed:
            self._to.close()

    def rest(self, timeout: float = 5.0) -> list[dict]:
        """Everything written from here until the server has returned."""
        out = []
        while True:
            message = self.next(timeout)
            if message is None:
                return out
            out.append(message)

    def ids(self) -> list:
        return [m["id"] for m in self.seen if "id" in m]

    def progress(self) -> list[dict]:
        return [m for m in self.seen if m.get("method") == PROGRESS]


def text_of(response: dict) -> str:
    return response["result"]["content"][0]["text"]


@pytest.fixture
def rig(monkeypatch):
    """Throwaway tools for one test and a server to call them through.

    `_hold` waits, in steps of 0.05 s, until `rig.hold` is set, then answers "held"; `_now`
    answers "now". `rig.start(main=False)` is a session that is not the specialist's own."""
    registered: list[str] = []
    servers: list[Server] = []

    class Rig:
        hold = threading.Event()
        #: set once a holding tool is inside its wait
        entered = threading.Event()
        #: the threads that ran a holding tool
        threads: list[threading.Thread] = []
        #: `threading.active_count()` as each tool saw it
        counts: list[int] = []

        @staticmethod
        def tool(name: str, fn) -> None:
            tooling.tool(name, "A test's own tool.", obj())(fn)
            registered.append(name)

        @staticmethod
        def wait() -> None:
            """What a holding tool does: wait until the test lets go."""
            Rig.threads.append(threading.current_thread())
            Rig.entered.set()
            while not Rig.hold.is_set():
                Rig.counts.append(threading.active_count())
                tooling.pause(0.05)

        @staticmethod
        def start(main: bool = True) -> Server:
            if main:
                monkeypatch.setenv("CASA_SESSION_KIND", "main")
            else:
                monkeypatch.delenv("CASA_SESSION_KIND", raising=False)
            servers.append(Server(monkeypatch))
            return servers[-1]

    def _hold(args: dict) -> str:
        Rig.wait()
        return "held"

    def _now(args: dict) -> str:
        Rig.counts.append(threading.active_count())
        return "now"

    Rig.tool("_hold", _hold)
    Rig.tool("_now", _now)
    yield Rig
    Rig.hold.set()                       # every waiting call ends
    for server in servers:
        server.close()
        server.main.join(10)
    for thread in Rig.threads:
        thread.join(10)
    for name in registered:
        tooling.TOOLS.pop(name, None)
    assert not [s for s in servers if s.main.is_alive()], "a server did not return"


def test_a_waiting_call_does_not_block_another(rig):
    srv = rig.start()
    srv.call(1, "_hold")
    srv.call(2, "_now")
    assert text_of(srv.answer(2)) == "now"
    assert srv.ids() == [2]                      # the first call is still waiting
    rig.hold.set()
    assert text_of(srv.answer(1)) == "held"


def test_plugin_code_never_runs_on_two_threads_at_once(rig):
    spans = []

    def busy(args: dict) -> str:
        start = time.monotonic()
        while time.monotonic() - start < 0.1:
            pass
        spans.append((start, time.monotonic(), threading.current_thread()))
        return "done"

    rig.tool("_busy", busy)
    srv = rig.start()
    srv.call(1, "_busy")
    srv.call(2, "_busy")
    assert {text_of(srv.answer(1)), text_of(srv.answer(2))} == {"done"}
    (_, first_end, first_thread), (second_start, _, second_thread) = sorted(
        spans, key=lambda s: s[0])
    assert first_thread is not second_thread     # each call has its own thread
    assert first_end <= second_start             # and they ran one after the other


def test_a_cancelled_call_ends_and_writes_no_response(rig):
    """Through the real dispatcher: a call whose request was cancelled stops at its next
    wait and answers nothing, and the server goes on serving."""
    srv = rig.start()
    srv.call(1, "_hold")
    assert rig.entered.wait(5)
    srv.send({"jsonrpc": "2.0", "method": CANCEL, "params": {"requestId": 1}})
    (thread,) = rig.threads
    thread.join(1)
    assert not thread.is_alive()
    assert not rig.hold.is_set()                 # the cancel ended it, not the test
    srv.call(2, "_now")
    assert text_of(srv.answer(2)) == "now"
    srv.close()
    srv.rest()
    assert srv.ids() == [2]


def test_a_call_cancelled_while_it_waits_its_turn_does_nothing(tree, rig):
    """A call that is let go of before the call ahead of it has ended never starts: nothing
    of it runs, the app and Casa hear nothing, and no response with its id is written."""
    (run,) = admitted_run(tree)
    busy, free, ran = threading.Event(), threading.Event(), []

    def hold_the_lock(args: dict) -> str:
        busy.set()
        free.wait(10)                    # at work, not waiting: no other call runs meanwhile
        return "done"

    def mark(args: dict) -> str:
        ran.append(threading.current_thread())
        return "ran"

    rig.tool("_hold_the_lock", hold_the_lock)
    rig.tool("_mark", mark)
    srv = rig.start()
    srv.call(1, "_hold_the_lock")
    assert busy.wait(5)
    tree.app.calls.clear()
    tree.casa.calls.clear()
    srv.call(2, "_mark")
    srv.call(3, "run_cancel", run_id=run)
    srv.call(4, "start_runs", runs=[{
        "mode": "account", "sites": [{"site_id": "s1", "access": "account"}],
        "task_kind": "invoice", "task_text": "Download the invoice.",
        "result_expectation": "A PDF."}])
    srv.call(5, "_nope")                 # no such tool: answered, when it is not cancelled
    for rid in (2, 3, 4, 5):
        srv.send({"jsonrpc": "2.0", "method": CANCEL, "params": {"requestId": rid}})
    srv.send({"jsonrpc": "2.0", "id": 6, "method": "tools/list"})
    srv.answer(6)                        # the server has read every cancel, the lock still held
    assert srv.ids() == [6] and not ran
    free.set()
    assert text_of(srv.answer(1)) == "done"
    srv.call(7, "_mark")                 # the server goes on serving
    assert text_of(srv.answer(7)) == "ran"
    srv.close()
    srv.rest()                           # every call has ended
    assert len(ran) == 1
    assert [(c.method, c.path) for c in tree.app.calls] == [] and tree.casa.calls == []
    assert tree.app.runs[run]["state"] == "queued" and len(tree.app.runs) == 1
    assert sorted(srv.ids()) == [1, 6, 7]


def test_a_cancelled_wait_tells_the_caller_nothing():
    """The caller has let go of a cancelled request: no progress line is sent for it."""
    told: list[int] = []
    cancel = threading.Event()
    tooling.bind(cancel, lambda: told.append(1))
    try:
        with tooling.LOCK:
            tooling.pause(0.01)
            assert told == [1]                   # a wait that goes on says so
            cancel.set()
            with pytest.raises(tooling.Cancelled):
                tooling.pause(5)
    finally:
        tooling.bind(None, None)
    assert told == [1]


def test_progress_goes_out_on_the_requests_token(rig, monkeypatch):
    monkeypatch.setattr(browser_server, "PROGRESS_EVERY_S", 0.1)

    def has(args: dict) -> str:
        return "yes" if tooling.has_progress() else "no"

    rig.tool("_has", has)
    srv = rig.start()
    srv.call(1, "_hold", meta={"progressToken": 7})
    first, second = srv.next(), srv.next()
    for message in (first, second):
        assert message == {"jsonrpc": "2.0", "method": PROGRESS, "params": {
            "progressToken": 7, "progress": message["params"]["progress"]}}
    assert 0 < first["params"]["progress"] < second["params"]["progress"]
    rig.hold.set()
    assert text_of(srv.answer(1)) == "held"
    srv.call(2, "_has", meta={"progressToken": "t-1"})
    assert text_of(srv.answer(2)) == "yes"
    # a token is a string or a number: with anything else, or none, nothing is sent
    sent = len(srv.progress())
    for rid, meta in enumerate([None, {}, {"progressToken": True}, {"progressToken": [7]},
                                {"progressToken": None}], start=3):
        srv.call(rid, "_has", meta=meta)
        assert text_of(srv.answer(rid)) == "no"
        rig.hold.clear()
        srv.call(rid + 100, "_hold", meta=meta)
        time.sleep(0.35)
        rig.hold.set()
        assert text_of(srv.answer(rid + 100)) == "held"
    assert len(srv.progress()) == sent
    assert tooling.has_progress() is False       # and nothing is bound outside a call


def test_notes_and_a_picture_stay_with_their_call(rig):
    def hold_noting(args: dict) -> str:
        tooling.note("A")
        rig.wait()
        return "held"

    def other(args: dict) -> str:
        tooling.note("B")
        tooling.attach_image("xx")
        return "other"

    rig.tool("_hold_noting", hold_noting)
    rig.tool("_other", other)
    srv = rig.start()
    srv.call(1, "_hold_noting")
    assert rig.entered.wait(5)
    srv.call(2, "_other")
    second = srv.answer(2)
    assert srv.ids() == [2]
    rig.hold.set()
    first = srv.answer(1)
    assert first["result"]["content"] == [{"type": "text", "text": "held\nA"}]
    assert second["result"]["content"] == [
        {"type": "text", "text": "other\nB"},
        {"type": "image", "data": "xx", "mimeType": "image/png"}]


def test_the_call_id_is_the_serving_threads(rig):
    inside = []

    def who(args: dict) -> str:
        before = casa_broker.call_id()
        inside.append(before)
        rig.wait()
        return f"{before} {casa_broker.call_id()}"

    rig.tool("_who", who)
    srv = rig.start()
    srv.call(1, "_who", meta={browser_server.CALL_ID_KEY: "toolu_a"})
    srv.call(2, "_who", meta={browser_server.CALL_ID_KEY: "toolu_b"})
    deadline = time.monotonic() + 5
    while len(inside) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sorted(inside) == ["toolu_a", "toolu_b"]      # both are inside their call at once
    rig.hold.set()
    assert text_of(srv.answer(1)) == "toolu_a toolu_a"
    assert text_of(srv.answer(2)) == "toolu_b toolu_b"


def test_a_short_wait_for_a_page_lets_other_calls_in(tree, rig):
    (run,) = admitted_run(tree)
    tree.app.set_state(run, "running")
    srv = rig.start()
    started = time.monotonic()
    srv.call(1, "run_wait", run_id=run, max_wait_s=5)
    time.sleep(0.2)
    srv.call(2, "browser_status")
    status = srv.answer(2, 10)
    assert srv.ids() == [2] and status["result"]["isError"] is False
    waited = srv.answer(1, 10)
    assert text_of(waited).startswith(f"Run {run}: running.")
    assert time.monotonic() - started >= 2       # it did wait for the page


@pytest.mark.parametrize("main", [True, False])
@pytest.mark.parametrize("name", ["_now", "_slow"])
def test_a_call_is_answered_when_stdin_closes_behind_it(rig, main, name):
    def slow(args: dict) -> str:
        time.sleep(0.2)                  # at work, not waiting: stdin has ended by its end
        return "now"

    rig.tool("_slow", slow)
    srv = rig.start(main=main)
    srv.call(1, name)
    srv.close()
    written = srv.rest()
    assert [m.get("id") for m in written] == [1]
    assert text_of(written[0]) == "now"


def test_a_waiting_call_does_not_keep_the_server_when_stdin_closes(rig):
    srv = rig.start()
    srv.call(1, "_hold")
    assert rig.entered.wait(5)
    srv.call(2, "_now")
    srv.close()
    assert [m.get("id") for m in srv.rest()] == [2]      # the server returned
    assert not rig.hold.is_set()


def test_outside_a_main_the_loop_is_todays(rig):
    srv = rig.start(main=False)
    timer = threading.Timer(0.3, rig.hold.set)
    timer.start()
    before = threading.active_count()
    srv.call(1, "_hold")
    srv.send({"jsonrpc": "2.0", "method": CANCEL, "params": {"requestId": 1}})
    srv.call(2, "_now")
    first, second = srv.next(), srv.next()
    assert (first["id"], text_of(first)) == (1, "held")          # the cancel was dropped
    assert (second["id"], text_of(second)) == (2, "now")
    assert len(rig.counts) > 2 and max(rig.counts) <= before     # no thread was started
    assert rig.threads == [srv.main]             # the call ran on the loop's own thread


#: The server as its own process. A test run started from a background shell inherits an
#: ignored interrupt signal, and Python then installs no handler for it; the handler Python
#: installs when the signal is at its default is set here, in the child itself, before the
#: server starts.
_LAUNCH = """
import runpy, signal, sys
signal.signal(signal.SIGINT, signal.default_int_handler)
sys.path.insert(0, {server!r})
runpy.run_path({script!r}, run_name="__main__")
"""


def _spawn(env: dict) -> subprocess.Popen:
    """The server as Casa starts it, with the interrupt signal at its default."""
    launch = _LAUNCH.format(server=str(SERVER), script=str(SERVER / "browser_server.py"))
    return subprocess.Popen(
        [sys.executable, "-c", launch], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, env=env)


def test_the_process_ends_on_sigint_while_a_call_waits(tree):
    """The client ends a server with an interrupt when its session closes: a call that
    waits must not keep the process."""
    (run,) = admitted_run(tree)
    tree.app.set_state(run, "running")
    tree.app.calls.clear()
    proc = _spawn(dict(os.environ))
    try:
        proc.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "run_wait", "arguments": {"run_id": run, "max_wait_s": 55}}})
            + "\n")
        proc.stdin.flush()
        deadline = time.monotonic() + 10
        while (not [c for c in tree.app.calls if c.path.endswith("/events")]
               and time.monotonic() < deadline):
            time.sleep(0.05)
        assert [c for c in tree.app.calls if c.path.endswith("/events")]
        time.sleep(0.3)                          # it is inside its wait now
        assert proc.poll() is None
        proc.send_signal(signal.SIGINT)
        proc.wait(2)
    finally:
        proc.kill()
        out, _ = proc.communicate(timeout=10)
    assert out == ""                             # the waiting call answered nothing
