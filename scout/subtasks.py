"""Q7: research_subtasks payloads, normalised and validated before any part fans out; and one part's controls.

The model sometimes sends the sub-task list in another shape: a JSON-encoded string, one string with numbered or
bulleted lines, objects with a text field, a list nested one level. What is unambiguous is repaired; what is not is
refused with its reason. Both go back to the model in the tool result (and so into the task record).

The parts that vary are named here: the accepted text fields, the limits, and the repairs (each a small function,
applied in the order listed).
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

TEXT_FIELDS = ("question", "subtask", "task", "query", "objective", "description", "text")
CONTAINER_FIELDS = ("subtasks", "questions", "parts", "items", "tasks")   # a payload wrapped in one object
MIN_WORDS = 2                   # a single word is not a question ("salt caverns" is a topic, with the parent's context)
MAX_CHARS = 1000                # longer is not one self-contained question
MAX_PARTS = 6                   # more valid questions: the first MAX_PARTS run, the rest are refused
MIN_PARTS = 2                   # fewer: nothing fans out
SUB_STALL_SECONDS = 600         # a part with no model turn finished and no step logged this long is given up

MARKER = re.compile(r"^\s*(?:\(?\d{1,2}[.):]|[-*•‣◦–])\s+")      # "1.", "2)", "(3)", "4:", bullets


@dataclass
class Normalised:
    questions: list[str] = field(default_factory=list)
    repaired: list[str] = field(default_factory=list)
    refused: list[dict] = field(default_factory=list)      # {"item": short text, "reason": ...}

    def for_model(self) -> dict:
        out: dict[str, Any] = {}
        if self.repaired:
            out["repaired"] = self.repaired
        if self.refused:
            out["refused"] = self.refused
        return out


# -- repairs of the whole payload, in order: (payload) -> (payload, note or None) ------------------------------

def decode_json_string(payload: Any) -> tuple[Any, str | None]:
    if isinstance(payload, str) and payload.strip()[:1] in ("[", "{"):
        try:
            return json.loads(payload), "the list came as a JSON-encoded string: decoded"
        except ValueError:
            return payload, None
    return payload, None


def unwrap_container(payload: Any) -> tuple[Any, str | None]:
    if isinstance(payload, dict):
        for k in CONTAINER_FIELDS:
            if isinstance(payload.get(k), (list, str)):
                return payload[k], f"the list came wrapped in an object under {k!r}: unwrapped"
        if any(isinstance(payload.get(k), str) for k in TEXT_FIELDS):
            return [payload], None                      # one object: an item like any other
    return payload, None


def split_lines(payload: Any) -> tuple[Any, str | None]:
    if isinstance(payload, str):
        lines = [l for l in payload.splitlines() if l.strip()]
        if len(lines) > 1 and all(MARKER.match(l) for l in lines):
            return lines, f"one string with {len(lines)} numbered or bulleted lines: split into questions"
        return [payload], None
    return payload, None


def flatten_one_level(payload: Any) -> tuple[Any, str | None]:
    if isinstance(payload, list) and any(isinstance(x, list) for x in payload):
        flat: list[Any] = []
        for x in payload:
            flat.extend(x if isinstance(x, list) else [x])
        return flat, "the list was nested one level: flattened"
    return payload, None


PAYLOAD_REPAIRS: tuple[Callable[[Any], tuple[Any, str | None]], ...] = (
    decode_json_string, unwrap_container, decode_json_string, split_lines, flatten_one_level)


# -- repairs of one item, in order: (item) -> (item, note or None) -----------------------------------------------

def text_from_object(item: Any) -> tuple[Any, str | None]:
    if isinstance(item, dict):
        found = [k for k in TEXT_FIELDS if isinstance(item.get(k), str)]
        for k in found:                       # the first field with text; an empty one only when all are empty
            if item[k].strip():
                return item[k], f"took the {k!r} field of an object"
        if found:
            return item[found[0]], f"took the {found[0]!r} field of an object"
    return item, None


def strip_marker(item: Any) -> tuple[Any, str | None]:
    if isinstance(item, str) and MARKER.match(item):
        return MARKER.sub("", item, count=1), "removed leading numbering or a bullet"
    return item, None


def collapse_whitespace(item: Any) -> tuple[Any, str | None]:
    if isinstance(item, str):
        return re.sub(r"\s+", " ", item).strip(), None
    return item, None


ITEM_REPAIRS: tuple[Callable[[Any], tuple[Any, str | None]], ...] = (text_from_object, strip_marker,
                                                                      collapse_whitespace)


def _short(item: Any) -> str:
    text = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False, default=str)
    return text if len(text) <= 120 else text[:120] + "…"


def refusal(text: str) -> str | None:
    """Why one repaired item is not a question, or None."""
    if not text:
        return "empty"
    if len(text.split()) < MIN_WORDS:
        return f"too short to be a question (fewer than {MIN_WORDS} words)"
    if len(text) > MAX_CHARS:
        return f"over {MAX_CHARS:,} characters: not one self-contained question"
    return None


def normalise(payload: Any) -> Normalised:
    out = Normalised()
    for repair in PAYLOAD_REPAIRS:
        payload, note = repair(payload)
        if note and note not in out.repaired:
            out.repaired.append(note)
    if not isinstance(payload, list):
        out.refused.append({"item": _short(payload), "reason": "subtasks must be a list of questions"})
        return out
    seen: set[str] = set()
    valid: list[str] = []
    for raw in payload:
        item, notes = raw, []
        for repair in ITEM_REPAIRS:
            item, note = repair(item)
            if note:
                notes.append(note)
        if not isinstance(item, str):
            reason = ("an object without a text field (" + ", ".join(TEXT_FIELDS) + ")" if isinstance(item, dict)
                      else f"not text ({type(item).__name__})")
            out.refused.append({"item": _short(raw), "reason": reason})
            continue
        why = refusal(item)
        if why:
            out.refused.append({"item": _short(raw), "reason": why})
            continue
        key = item.casefold()
        if key in seen:
            out.repaired.append(f"dropped an exact duplicate: {_short(item)}")
            continue
        seen.add(key)
        valid.append(item)
        out.repaired += [f"{n}: {_short(item)}" for n in notes]
    out.questions = valid[:MAX_PARTS]
    out.refused += [{"item": _short(q), "reason": f"over the limit of {MAX_PARTS}"} for q in valid[MAX_PARTS:]]
    return out


# -- one part of a fan-out --------------------------------------------------------------------------------------

class PartStopped(BaseException):
    """Raised inside a part's Scout when its parent has given it up. A BaseException, so no `except Exception`
    on the way keeps the part going."""


@dataclass
class Part:
    """What the parent and the part's thread share. `lock` orders the hand-over: the thread creates a record (and
    its run.json) only while the part is not stopped; the parent stops the part and freezes its record under the
    same lock, so after that the thread can neither start a record nor write one."""
    n: int
    question: str
    stop: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_progress: float = field(default_factory=time.monotonic)
    child: Any = None                   # the current attempt's TaskRecord
    result: Any = None                  # what the thread returned (a TaskRecord, or a dict for a part not started)
    done: bool = False
    thread: threading.Thread | None = None
    wait_checkpoint: Callable[[str], None] | None = None  # active only during a synchronous team wait

    def touch(self) -> None:
        self.last_progress = time.monotonic()

    def idle(self) -> float:
        return time.monotonic() - self.last_progress
