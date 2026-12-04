"""The tool registry, the argument check every call passes first, and the
result envelope every delivering tool returns.

A tool is registered with `@tool(name, description, schema, slot=None)`:

* `schema` is a JSON Schema subset (`object` with `properties`, `required`,
  `additionalProperties: false` always; `string` with `maxLength`,
  `minLength`, `pattern`, `enum`; `integer` with `minimum`/`maximum`;
  `boolean`; `array` with `items`, `minItems`, `maxItems`). Arguments are
  checked against it before the tool runs; a failure is the only `isError`
  result besides the setup tool's "not paired", and the tool body is never
  reached — so a refused argument makes no app or Casa call.
* a tool with `slot` is a Casa capability tool: its function returns only
  the note; `call` wraps every outcome — argument errors included — into the
  envelope `{"<slot>": "<reference>", "note": "…"}` after a deposit, or
  `{"<slot>": null, "note": "…"}` when nothing was deposited (Casa's explicit
  no-post shape); any other result would make Casa withhold the post.

Failures become one fixed sentence plus the failure's code word, never text
the app or Casa wrote.

A process that serves several calls at once (the specialist's own chat session)
runs each on its own thread: the thread holds `LOCK` for the whole call, so the
plugin's code still runs on one thread at a time, and only `pause` lets go of
it. What belongs to one call (its notes, its picture, its run's count, its
cancel signal, the run it serves) is kept per thread.

In that session a result that is being written for the run its call served
opens with what the operator has answered since the last one (`result_head`).
"""
from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable

import copy_text
from app_client import AppError, sentence_for
from casa_broker import BrokerFailed, DepositFailed

TOOLS: dict[str, dict] = {}
#: the calls this process has served. A process outside the specialist's own chat session
#: serves one turn, so there this is the turn's count (the step bound); that session's process
#: serves every turn of the session, and the step bound does not apply in it
calls_made = 0
#: a longer result is cut: above 50,000 characters the CLI moves it to a file Fido cannot open
MAX_RESULT_CHARS = 48_000
#: held for the whole of every tool call that a thread serves, once; only `pause` lets go
LOCK = threading.RLock()
#: run id -> the lines its next result opens with (what the operator answered); the module
#: that knows the answers sets it when it is imported, as tools register themselves
result_head: Callable[[str], list[str]] | None = None


class _Call(threading.local):
    """What the thread serving a call keeps for it."""

    def __init__(self):
        #: this call's run, counted over all that run's turns (the loop catch); 0 for no run
        self.run_calls = 0
        #: sentences code wants on this call's result (delivery outcomes)
        self.notes: list[str] = []
        #: the picture this call returns beside its text, base64
        self.image: str | None = None
        #: set when the call's request is cancelled; None when the call cannot be
        self.cancel: threading.Event | None = None
        #: tells the caller a waiting call is alive; None when the caller gave no way to
        self.progress = None
        #: the run this call serves (`serve`), until the call ends
        self.run: str | None = None
        #: whether this call's result tells that run's answers
        self.tells = True


_CALL = _Call()
#: the threads now inside `pause`: they hold no lock
_PAUSED: set[int] = set()
#: thread -> the run its call serves now (`serve`)
_SERVED: dict[int, str] = {}


def __getattr__(name: str):
    # `tooling.run_calls`: the count of the call this thread serves
    if name == "run_calls":
        return _CALL.run_calls
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def note(sentence: str) -> None:
    """Add a sentence to the result of the tool call now running."""
    if sentence not in _CALL.notes:
        _CALL.notes.append(sentence)


def drop_note(sentence: str) -> None:
    """Take a sentence back off the result of the tool call now running."""
    if sentence in _CALL.notes:
        _CALL.notes.remove(sentence)


def attach_image(b64: str) -> None:
    """Return this picture beside the text of the tool call now running."""
    _CALL.image = b64


def take_image() -> str | None:
    """The picture of the call that just ended, once."""
    image, _CALL.image = _CALL.image, None
    return image


class Cancelled(BaseException):
    """The call's request was cancelled: the call ends and answers nothing."""


def bind(cancel: threading.Event | None, progress) -> None:
    """What the thread serving a call knows about it: the event set when its request is
    cancelled, and a function that tells the caller the call is alive (None when the request
    named no way to). The thread then runs the call holding `LOCK`. `bind(None, None)` clears
    both."""
    _CALL.cancel, _CALL.progress = cancel, progress


def has_progress() -> bool:
    """Whether the call this thread serves can tell its caller that it is alive."""
    return _CALL.progress is not None


def serve(run_id: str, *, tells: bool = True) -> None:
    """The call this thread is answering serves this run, from now until the call ends.
    `tells`: its result opens with what the operator has answered for the run; not so for a
    call that may come from someone who is not carrying the run on, and whose result must not
    use up an answer the one who does still needs."""
    _CALL.run, _CALL.tells = run_id, tells
    _SERVED[threading.get_ident()] = run_id


def served_run() -> str | None:
    """The run the call this thread is answering serves, or None."""
    return _CALL.run


def in_flight(run_id: str) -> bool:
    """Whether some call of this process serves the run now, on any thread."""
    return run_id in list(_SERVED.values())


def _served_no_more() -> None:
    _CALL.run, _CALL.tells = None, True
    _SERVED.pop(threading.get_ident(), None)


def paused(ident: int | None) -> bool:
    """Whether the thread `ident` is inside `pause` now."""
    return ident in _PAUSED


def pause(seconds: float) -> None:
    """Wait `seconds` inside a tool. For a call a thread serves, `LOCK` is let go for the
    wait, so other calls run meanwhile; the wait ends early when the call's request is
    cancelled, and `Cancelled` is then raised once the lock is held again, with nothing more
    told to the caller. With nothing bound (a process that answers one call at a time) it is
    `time.sleep`."""
    cancel = _CALL.cancel
    if cancel is None:
        time.sleep(seconds)
        return
    me = threading.get_ident()
    LOCK.release()
    _PAUSED.add(me)
    try:
        cancel.wait(seconds)
    finally:
        _PAUSED.discard(me)              # before the lock: a call that wants it is at work
        LOCK.acquire()
    if cancel.is_set():
        raise Cancelled()
    if _CALL.progress is not None:
        _CALL.progress()


UNKNOWN_MEMBER = "(an argument this tool does not take)"


class ToolError(Exception):
    """A fixed sentence returned with `isError: true`."""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text


class Refused(Exception):
    """A fixed sentence returned as an ordinary (non-error) result."""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text


class Delivery:
    """The deposit a capability tool made during this call, if any."""

    def __init__(self, slot: str):
        self.slot = slot
        self.reference: str | None = None

    def envelope(self, note: str) -> str:
        return json.dumps({self.slot: self.reference, "note": note}, ensure_ascii=False)


def failure_sentence(exc: BaseException) -> str:
    if isinstance(exc, AppError):
        return f"{sentence_for(exc)} ({exc.code})"
    if isinstance(exc, (BrokerFailed, DepositFailed)):
        return copy_text.CASA_FAILED.format(code=exc.code.split(":", 1)[0])
    if isinstance(exc, (Refused, ToolError)):
        return exc.text
    return copy_text.TOOL_FAILED


# -- argument check -------------------------------------------------------------------

def _check(value, schema: dict, path: str) -> str | None:
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            return path or "arguments"
        props = schema.get("properties", {})
        for key in value:
            if key not in props:
                # never the caller's own key: it may carry anything
                return f"{path}{UNKNOWN_MEMBER}"
        for key in schema.get("required", []):
            if key not in value:
                return f"{path}{key}"
        for key, sub in props.items():
            if key in value:
                why = _check(value[key], sub, f"{path}{key}.")
                if why:
                    return why
        return None
    name = path.rstrip(".") or "arguments"
    if kind == "string":
        if not isinstance(value, str):
            return name
        if len(value) > schema.get("maxLength", 10_000) or len(value) < schema.get(
                "minLength", 0):
            return name
        if "pattern" in schema and not re.fullmatch(schema["pattern"].strip("^$"), value):
            return name
        if "enum" in schema and value not in schema["enum"]:
            return name
        return None
    if kind == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            return name
        if value < schema.get("minimum", -2 ** 53) or value > schema.get("maximum", 2 ** 53):
            return name
        return None
    if kind == "boolean":
        return None if isinstance(value, bool) else name
    if kind == "array":
        if not isinstance(value, list):
            return name
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 1000):
            return name
        for i, item in enumerate(value):
            why = _check(item, schema["items"], f"{path.rstrip('.')}[{i}].")
            if why:
                return why
        return None
    return name


def check_arguments(arguments, schema: dict) -> str | None:
    """The first argument that does not fit, by name, or None."""
    return _check(arguments, schema, "")


# -- schema helpers ----------------------------------------------------------------------

ID = {"type": "string", "pattern": r"^[A-Za-z0-9_-]{1,64}$"}


def text(limit: int, minimum: int = 1) -> dict:
    return {"type": "string", "maxLength": limit, "minLength": minimum}


def enum(*values: str) -> dict:
    return {"type": "string", "enum": list(values)}


def ids(minimum: int, maximum: int) -> dict:
    return {"type": "array", "items": ID, "minItems": minimum, "maxItems": maximum}


def obj(required: list[str] | None = None, **props) -> dict:
    return {"type": "object", "properties": props, "required": required or list(props),
            "additionalProperties": False}


# -- registration and dispatch --------------------------------------------------------------

def tool(name: str, description: str, schema: dict, *, slot: str | None = None,
         ending: str | Callable[[], str | None] | None = None, receipt: bool = False):
    """Register a tool. `ending`, when given, is appended as the last line of
    EVERY result of the tool — argument errors and failures included; a function
    is asked at each result and may answer None (no last line this time). A
    `receipt` tool's result is JSON Casa itself parses: no note is added to it, and it is never
    cut."""
    def register(fn):
        TOOLS[name] = {"description": description, "schema": schema, "fn": fn, "slot": slot,
                       "ending": ending, "receipt": receipt}
        return fn
    return register


def call(name: str, arguments) -> tuple[str, bool]:
    """Run one tool: `(text, is_error)`. The ONLY producer of a tool's result:
    every outcome — an argument of any wrong type, a refusal, a failure, a
    result — goes through `_finish`, so a delivering tool always answers its
    envelope and a tool with an ending always ends with it. The run the call
    served (`serve`) is let go when it ends, answered or cancelled."""
    try:
        return _answer(name, arguments)
    finally:
        _served_no_more()


def _answer(name: str, arguments) -> tuple[str, bool]:
    global calls_made
    calls_made += 1                     # every call takes a model turn, refused or not
    _CALL.run_calls, _CALL.image = 0, None
    spec = TOOLS.get(name)
    if spec is None:
        return copy_text.UNKNOWN_TOOL, True
    if arguments is None:
        arguments = {}
    _CALL.notes.clear()
    delivery = Delivery(spec["slot"]) if spec["slot"] else None
    bad = check_arguments(arguments, spec["schema"])
    if bad is not None:
        sentence = (copy_text.UNKNOWN_ARGUMENT if UNKNOWN_MEMBER in bad
                    else copy_text.BAD_ARGUMENTS.format(name=bad))
        return _finish(spec, delivery, sentence, True)
    if isinstance(arguments.get("run_id"), str):
        _CALL.run_calls = _count(arguments["run_id"])
    try:
        if delivery is None:
            text_ = spec["fn"](arguments)
        else:
            text_ = spec["fn"](arguments, delivery)
        if _stopped(arguments):
            return _finish(spec, delivery, copy_text.say("STOPPED"), False, ending=False)
        return _finish(spec, delivery, text_, False)
    except ToolError as exc:
        if _stopped(arguments):
            return _finish(spec, delivery, copy_text.say("STOPPED"), False, ending=False)
        return _finish(spec, delivery, exc.text, True)
    except BaseException as exc:  # noqa: BLE001 — a fixed sentence, never the text
        if isinstance(exc, (KeyboardInterrupt, SystemExit, Cancelled)):
            raise                       # no result: the process ends, or the caller let go
        if ((isinstance(exc, Refused) and exc.text == copy_text.say("STOPPED"))
                or _stopped(arguments)):
            # refused before any app call (the seal of the operator's Stop), or the call the Stop cut: the
            # Stop's own classification keeps the run's ending, not this call
            return _finish(spec, delivery, copy_text.say("STOPPED"), False, ending=False)
        if (isinstance(exc, AppError) and exc.code == "interrupted"
                and isinstance(arguments.get("run_id"), str)):
            # the app answered that this run was interrupted; this turn has heard it
            import state
            try:
                state.heard_ending(arguments["run_id"])
            except Exception:  # noqa: BLE001 — the turn's answer stands; at worst told twice
                pass
        return _finish(spec, delivery, failure_sentence(exc), False)


def _count(run_id: str) -> int:
    """The loop catch's count; an unreadable count never costs the call its result."""
    import state
    try:
        return state.count_call(run_id)
    except Exception:  # noqa: BLE001
        return 0


def _stopped(arguments: dict) -> bool:
    """A call's result is rewritten to STOPPED only when the APP says the
    run's request was stopped (its `cancelled_requests` record, read as `stopped` on the run).
    The local seal only says whether to ask: with none, no Stop of this request ever began. An
    app that cannot be read leaves the result as it is."""
    run_id = arguments.get("run_id")
    if not isinstance(run_id, str):
        return False
    import state
    try:
        if not state.run_stopped(run_id):
            return False
        import app_client
        import wire
        client = app_client.client_from_env()
        return wire.parse_run(client.request("GET", f"/v1/runs/{run_id}")).get("stopped") is True
    except Exception:  # noqa: BLE001 — unreadable: the call's answer stands
        return False


def _answers_head(spec: dict, delivery: "Delivery | None", stopped: bool) -> list[str]:
    """What the operator has answered for the run this call served, for the top of its
    result; the answers are marked told here, as the result is written, and nowhere else.
    Nothing, and nothing marked, for a call that served no run of the specialist's own chat
    session, for the stopped sentence, for a receipt Casa itself parses, for a tool that
    deposits (Casa replaces that result when it withholds the deposit) and for a call whose
    result is not the one that tells (`serve`). A store that cannot be read costs the call
    nothing: the answer is told by the next one."""
    run = _CALL.run
    if (result_head is None or run is None or not _CALL.tells or stopped
            or delivery is not None or spec.get("receipt")):
        return []
    try:
        return result_head(run)
    except Exception:  # noqa: BLE001
        return []


def _finish(spec: dict, delivery: "Delivery | None", text_: str, is_error: bool, *,
            ending: bool = True) -> tuple[str, bool]:
    cancel = _CALL.cancel
    if cancel is not None and cancel.is_set():
        # the caller has let go, whether or not the call ever waited: nothing is answered,
        # so nothing is told
        raise Cancelled()
    notes = _CALL.notes
    stopped = text_ == copy_text.say("STOPPED")
    if stopped:
        notes.clear()                   # nothing more for this call: the operator's Stop says it
        _CALL.image = None
    if len(text_) > MAX_RESULT_CHARS and not spec.get("receipt"):
        text_ = text_[:MAX_RESULT_CHARS - len(copy_text.RESULT_CUT)] + copy_text.RESULT_CUT
    if notes and not spec.get("receipt"):
        text_ = "\n".join([text_, *dict.fromkeys(notes)])   # each note once, in order
    notes.clear()
    head = _answers_head(spec, delivery, stopped)
    if head:
        text_ = "\n".join([*head, text_])
    if delivery is not None:
        text_ = delivery.envelope(text_)
    last = spec.get("ending") if ending else None
    if callable(last):
        last = last()
    if last:
        text_ = f"{text_}\n{last}"
    return text_, is_error
