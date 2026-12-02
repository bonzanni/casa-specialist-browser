"""Fido's `browser` MCP server: newline-delimited JSON-RPC 2.0 over stdio.

Dispatch only. Every tool lives in its own module and registers itself in
`tooling.TOOLS`; `tooling.call` checks its arguments before it runs.

Nothing a caller sent, and no exception text, is echoed into a response:
an unknown tool, bad arguments or a failing tool each answer a fixed
sentence, so no secret, address or token can travel back through an error.
Standard library only (Casa runs plugin servers with the container's python3).

A process answers one request before it reads the next, except the process of
the specialist's own chat session (`session.in_tree`), which serves that
session and everything it starts: there each `tools/call` is answered on its
own thread, so a call that waits holds up no other. The plugin's code still
runs on one thread at a time (`tooling.LOCK`); only a call inside
`tooling.pause` lets another one in.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time

import casa_broker
import copy_text
import pairing
import session
import tooling
import tools_ops  # noqa: F401 — registers the cards, taps and screenshots
import tools_run  # noqa: F401 — registers the run tools
from tooling import ToolError, obj, tool

SERVER_NAME = "browser"
SERVER_VERSION = "0.1.0"


def server_version(root: str | None = None) -> str:
    """The version this server reports, followed by the revision Casa recorded when it
    installed this copy (`.casa-artifact.json` beside `server/`): the Claude CLI logs it
    at every connection, so a deploy can prove which code a turn actually ran."""
    path = os.path.join(root or os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        ".casa-artifact.json")
    try:
        with open(path, encoding="utf-8") as fh:
            revision = json.load(fh).get("revision")
    except (OSError, ValueError, AttributeError):
        return SERVER_VERSION
    if not isinstance(revision, str) or not revision:
        return SERVER_VERSION
    return f"{SERVER_VERSION}+{revision.removeprefix('git:')[:12]}"
DEFAULT_PROTOCOL = "2024-11-05"
#: where a `tools/call` request's metadata names the call
CALL_ID_KEY = "claudecode/toolUseId"
MAX_CALL_ID = 128
#: a call that waits tells its caller it is alive at most this often, in seconds
PROGRESS_EVERY_S = 20.0

log = logging.getLogger("browser.server")

#: name -> {"description", "schema", "fn", "slot"}
TOOLS = tooling.TOOLS


@tool("setup_browser",
      "Pair Fido with Casa Browser (the operator first presses Pair with Casa on the Casa "
      "Browser page). Safe to run again: it does nothing when already paired.", obj())
def setup_browser(args: dict) -> str:
    text, paired = pairing.setup_outcome()
    if not paired:
        # Casa counts only a non-error setup result as setup done
        raise ToolError(text)
    return text


def _tool_defs() -> list[dict]:
    return [{"name": name, "description": spec["description"],
             "inputSchema": spec["schema"]} for name, spec in TOOLS.items()]


def _call_id(params: dict) -> str | None:
    """The call's id from the request's metadata: a non-empty string of at most
    `MAX_CALL_ID` characters, else None (Casa's own calls send no metadata)."""
    meta = params.get("_meta")
    value = meta.get(CALL_ID_KEY) if isinstance(meta, dict) else None
    return value if isinstance(value, str) and 0 < len(value) <= MAX_CALL_ID else None


def _call(params: dict) -> tuple[str, bool]:
    name = params.get("name")
    if not isinstance(name, str):
        return copy_text.UNKNOWN_TOOL, True
    # kept for this call, and for the thread serving it, only
    casa_broker.set_call_id(_call_id(params))
    try:
        return tooling.call(name, params.get("arguments"))
    finally:
        casa_broker.set_call_id(None)


def handle(req) -> dict | None:
    if not isinstance(req, dict):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "invalid request"}}
    has_id = "id" in req
    rid = req.get("id")
    method = req.get("method")
    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": rid if has_id else None,
                "error": {"code": -32600, "message": "invalid request"}}
    if req.get("jsonrpc") != "2.0":
        if not has_id:
            return None
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32600, "message": "invalid jsonrpc version"}}
    params = req.get("params")
    if not isinstance(params, dict):
        params = {}
    if method == "initialize":
        if not has_id:
            return None
        wanted = params.get("protocolVersion")
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": wanted if isinstance(wanted, str) and wanted
            else DEFAULT_PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": server_version()}}}
    if method.startswith("notifications/"):
        return None
    if method == "tools/list":
        if not has_id:
            return None
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": _tool_defs()}}
    if method == "tools/call":
        text, is_error = _call(params)
        if not has_id:
            return None
        content = [{"type": "text", "text": text}]
        image = tooling.take_image()
        if image is not None:
            content.append({"type": "image", "data": image, "mimeType": "image/png"})
        return {"jsonrpc": "2.0", "id": rid, "result": {"content": content, "isError": is_error}}
    if not has_id:
        return None
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": -32601, "message": "unknown method"}}


def _reject_constant(name: str):
    raise ValueError("non-standard JSON constant")


def _id_like(value):
    """`value` when it is what JSON-RPC uses to name a request, a string or a number, else
    None."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    return value


def _progress_token(req: dict):
    """The request's progress token (`_meta.progressToken`), or None."""
    params = req.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    return _id_like(meta.get("progressToken")) if isinstance(meta, dict) else None


def _serve_calls_on_threads() -> None:
    """The loop of the specialist's own chat session. Each `tools/call` runs on a daemon
    thread of its own, under `tooling.LOCK`; every other method is answered here, on the
    reading thread. A `notifications/cancelled` ends the call it names at that call's next
    wait, with no response; a call still waiting for its turn then never starts. When stdin
    ends, the calls that are at work are waited for; a call inside `tooling.pause` is not
    (it may wait for an hour)."""
    out = sys.stdout
    writing = threading.Lock()
    #: request id -> the event that cancels its call, while the call is open
    cancels: dict = {}
    serving: list[threading.Thread] = []

    def write(message: dict) -> None:
        with writing:
            out.write(json.dumps(message) + "\n")
            out.flush()

    def answer(message: dict) -> None:
        """A call thread's write: a stream that has closed behind the call ends nothing."""
        try:
            write(message)
        except (OSError, ValueError) as exc:
            log.warning("not written (%s)", type(exc).__name__)

    def progress_on(token):
        sent = {"n": 0, "at": time.monotonic()}

        def progress() -> None:
            now = time.monotonic()
            if now - sent["at"] < PROGRESS_EVERY_S:
                return
            sent["n"], sent["at"] = sent["n"] + 1, now
            answer({"jsonrpc": "2.0", "method": "notifications/progress",
                    "params": {"progressToken": token, "progress": sent["n"]}})
        return progress

    def serve(req: dict, key, cancel: threading.Event) -> None:
        token = _progress_token(req)
        tooling.bind(cancel, progress_on(token) if token is not None else None)
        try:
            with tooling.LOCK:
                if cancel.is_set():
                    # let go of while it waited for its turn: nothing of it runs
                    raise tooling.Cancelled()
                resp = handle(req)
        except tooling.Cancelled:
            pass                                # the caller has let go: nothing is answered
        except Exception:  # noqa: BLE001 — never an exception's text
            answer({"jsonrpc": "2.0", "id": req.get("id"),
                    "error": {"code": -32603, "message": "internal error"}})
        else:
            if resp is not None:
                answer(resp)
        finally:
            tooling.bind(None, None)
            if key is not None and cancels.get(key) is cancel:
                del cancels[key]

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            write({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700, "message": "parse error"}})
            continue
        method = req.get("method") if isinstance(req, dict) else None
        if method == "tools/call":
            # a call whose request has no usable id runs the same way and cannot be cancelled
            key = _id_like(req.get("id"))
            cancel = threading.Event()
            if key is not None:
                cancels[key] = cancel
            serving[:] = [t for t in serving if t.is_alive()]
            thread = threading.Thread(target=serve, args=(req, key, cancel), daemon=True)
            serving.append(thread)
            thread.start()
            continue
        if method == "notifications/cancelled":
            params = req.get("params")
            wanted = _id_like(params.get("requestId")) if isinstance(params, dict) else None
            cancel = cancels.get(wanted) if wanted is not None else None
            if cancel is not None:
                cancel.set()
        try:
            resp = handle(req)
        except Exception:  # noqa: BLE001 — never crash the stdio loop
            resp = {"jsonrpc": "2.0", "id": None,
                    "error": {"code": -32603, "message": "internal error"}}
        if resp is not None:
            write(resp)
    while True:
        at_work = [t for t in serving if t.is_alive() and not tooling.paused(t.ident)]
        if not at_work:
            return
        at_work[0].join(0.05)


def main() -> None:
    # stderr only, code words only: no module logs a value, a body or a secret
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr,
                        format="%(name)s: %(message)s")
    if session.in_tree():
        _serve_calls_on_threads()
        return
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            resp = {"jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": "parse error"}}
        else:
            try:
                resp = handle(req)
            except Exception:  # noqa: BLE001 — never crash the stdio loop
                resp = {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32603, "message": "internal error"}}
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
