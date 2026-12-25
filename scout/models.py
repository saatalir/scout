"""V2 N10: plug-and-play models. Scout runs whatever model the engine serves, and adapts to it.

The models on the engine host change often, sometimes behind a gateway that lists many models and loads one on
request (each entry marked active or not). Two tables carry what varies:

- PICK_RULES: which model a run uses, in order (the first that applies decides): STRATA_MODEL when the server serves
  it; else the one a gateway marks active; else the only model listed; else a model a passed gate was measured on
  (evals/strata_pin.json), if listed; else the first listed, with a note. A model that is not served is no longer a
  stop: the run uses the pick (in this process only, never written to .env) and says once what it used and why,
  with the setting that makes it permanent. A server that lists nothing is still a stop (scout/doctor.py says why).
- ABILITIES: what the picked model can do, probed once per model id and kept in $SCOUT_HOME/models.json (locked,
  atomic, 0600; a changed engine fingerprint probes again): tool calls, image input, the vision position convention
  (only while SCOUT_VISION_COORDS is unset: the setting wins), its answer limits (scout/budgets.py's ceiling, never a
  second way), whether it reasons before answering, the engine's slots (N8). Each entry has a fallback for when its
  probe fails, and says what Scout does then. No tools is the one ability Scout cannot run without.

Every role uses the one pick (AGENTS.md rule 1: code asks for roles; directly, every role is the picked model;
through LiteLLM the template decides and nothing here picks). When the picked model goes away mid-run, the next call
picks again (scout/llm.py, `LLM._model_gone`), with a note, and the new model's abilities are probed before it
answers; nothing served pauses the task (model-timeout). No safety gate reads anything here.

    python -m scout models            # what the server serves (active marked), what Scout knows of each
"""

from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

FILE = "models.json"
VERSION = 1
LIST_SECONDS = 10.0          # asking the server for its model list (a pick mid-run)


class NoModel(RuntimeError):
    """The run has no model it can use: nothing is served, or the model cannot do what Scout needs. The agent
    pauses the task (model-timeout) with this message; the startup check stops with it."""


class NoModelServed(NoModel):
    pass


class ModelUnusable(NoModel):
    pass


class CandidateGone(NoModelServed):
    """A probe of a model was told the model is not served (models.gone): the model asked for is not used, and a
    switch to it does not happen (scout/llm.py tries the next candidate). `error`: the server's error."""

    def __init__(self, model: str, error: BaseException):
        super().__init__(f"the model {model} is not served (it answered a probe: {type(error).__name__})")
        self.model, self.error = model, error


class ModelSwitched(RuntimeError):
    """The model went away during a call and the client picked another, but the call held what depends on the model
    (scout/llm.py: a caller that rebuilds its messages, or an image for a model that reads none): it is not resent as
    it was. The caller builds it again for `new` (Scout._model_turn does)."""

    def __init__(self, old: str, new: str):
        super().__init__(f"the model {old} went away; the client now uses {new}: build the call again for it")
        self.old, self.new = old, new


class Inconclusive(RuntimeError):
    """A probe's answer says nothing either way (a reply cut off by its length limit, an error that names neither the
    ability nor the model): the fallback holds for this time only, never cached."""


class ModelsError(RuntimeError):
    """models.json cannot be read (for `scout models`; a run then probes again and says so)."""


# -- the model list -------------------------------------------------------------------------------------------------

# How a gateway says an entry is loaded. A new way is one entry: a field that holds a bool, or a field whose text
# (or whose "value", when it is an object) is one of the words.
ACTIVE_FLAGS = ("active", "loaded", "running")
STATUS_FIELDS = ("status", "state")
LOADED_WORDS = ("loaded", "active", "running", "ready")
UNLOADED_WORDS = ("unloaded", "inactive", "stopped", "idle", "sleeping", "available", "not loaded", "offline")


@dataclass(frozen=True)
class Offer:
    id: str
    active: bool | None = None          # the gateway marks it loaded (True) or not (False); None: it says nothing
    entry: dict = field(default_factory=dict, compare=False, repr=False)


def active_of(entry: dict) -> bool | None:
    for name in ACTIVE_FLAGS:
        v = entry.get(name)
        if isinstance(v, bool):
            return v
    for name in STATUS_FIELDS:
        v = entry.get(name)
        if isinstance(v, dict):
            v = v.get("value")
        if isinstance(v, str):
            word = v.strip().lower()
            if word in LOADED_WORDS:
                return True
            if word in UNLOADED_WORDS:
                return False
    return None


def offers(listing: Any) -> list[Offer]:
    """The entries of a /v1/models answer's `data` (dicts as the server sent them, or plain ids), each id once."""
    out: dict[str, Offer] = {}
    for e in listing or ():
        if isinstance(e, str) and e:
            out.setdefault(e, Offer(e))
        elif isinstance(e, dict) and isinstance(e.get("id"), str) and e["id"]:
            out.setdefault(e["id"], Offer(e["id"], active_of(e), e))
    return list(out.values())


def listing(client: Any, timeout: float = LIST_SECONDS) -> list:
    """The server's /v1/models entries as it sent them (`client`: an openai.OpenAI), with no retry of its own."""
    quick = client.with_options(max_retries=0, timeout=timeout)
    raw = quick.models.with_raw_response.list()
    try:
        data = raw.http_response.json().get("data")
        if isinstance(data, list):
            return data
    except Exception:  # noqa: BLE001 - another shape: the ids the SDK read
        pass
    return [{"id": m.id} for m in raw.parse().data]


# How a server says the model asked for is not served (any more): a 400, 404 or 422 whose text names the model as
# not loaded, not found, unknown or gone. A server that says it is still loading is not one (it is an outage, retried
# where outages are). A new wording is one alternative here.
GONE = re.compile(r"^(?![\s\S]*\bloading\b)[\s\S]*(?:\bmodels?\b[^\n]{0,80}\b(?:not (?:loaded|found|available|served)|"
                  r"does not exist|doesn't exist|is unknown|unavailable|was removed)\b|\b(?:no such|unknown|invalid) model\b)",
                  re.I)
GONE_STATUS = (400, 404, 422)


def gone(e: BaseException) -> bool:
    """The error says the model asked for is not served (scout/llm.py then picks again)."""
    from . import budgets
    status = getattr(e, "status_code", None)
    return status in GONE_STATUS and bool(GONE.search(budgets.error_text(e)))


# -- picking the model ----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class PickContext:
    configured: str                     # STRATA_MODEL as set ("" or "auto": none named)
    offers: tuple[Offer, ...]
    measured: tuple[str, ...] = ()      # the models a passed gate was measured on, the latest first

    @property
    def named(self) -> str | None:
        c = (self.configured or "").strip()
        return None if c in ("", "auto") else c

    @property
    def ids(self) -> list[str]:
        return [o.id for o in self.offers]

    def offer(self, model: str | None) -> Offer | None:
        return next((o for o in self.offers if o.id == model), None)

    @property
    def named_cold(self) -> bool:
        """STRATA_MODEL is listed but the gateway marks it not loaded while it has another loaded: asking for it would
        make the gateway swap (load it, evict the loaded one)."""
        o = self.offer(self.named)
        return o is not None and o.active is False and any(x.active for x in self.offers)


@dataclass(frozen=True)
class PickRule:
    name: str
    meaning: str                         # why the model was used, as the note says it
    choose: Callable[[PickContext], str | None]


def _active(c: PickContext) -> str | None:
    on = [o.id for o in c.offers if o.active]
    if not on:
        return None
    return next((m for m in c.measured if m in on), on[0])     # several active: a measured one, else the first


PICK_RULES: tuple[PickRule, ...] = (
    PickRule("configured", "STRATA_MODEL, served (and loaded, when the gateway marks another one loaded)",
             lambda c: c.named if c.named in c.ids and not c.named_cold else None),
    PickRule("active", "the model the gateway has loaded", _active),     # several: a measured one, else the first
    PickRule("only", "the only model the server lists",
             lambda c: c.ids[0] if len(c.ids) == 1 else None),
    PickRule("measured", "a model the last passed gates were measured on (evals/strata_pin.json)",
             lambda c: next((m for m in c.measured if m in c.ids), None)),
    PickRule("first", "the first model the server lists (no rule before this one applied)",
             lambda c: c.ids[0] if c.ids else None),
)


@dataclass(frozen=True)
class Pick:
    model: str
    rule: str
    configured: str
    why: str
    configured_cold: bool = False        # STRATA_MODEL is listed, but not loaded while another one is (named_cold)

    @property
    def switched(self) -> bool:
        """The run uses another model than STRATA_MODEL names (or STRATA_MODEL=auto)."""
        return self.rule != "configured"

    def note(self, where: str = "") -> str:
        """One sentence for the person: what the run uses, why, and the setting that makes it permanent."""
        at = f" at {where}" if where else ""
        named = PickContext(self.configured, ()).named
        if named and self.configured_cold:
            return (f"STRATA_MODEL={named} is listed{at} but not loaded, and the gateway has {self.model} loaded: this "
                    f"run uses {self.model} ({self.why}), so the gateway swaps nothing. Load {named} there to use it, "
                    f"or set STRATA_MODEL={self.model} in .env to make this permanent (this run's choice is not "
                    "written anywhere).")
        head = (f"STRATA_MODEL={named} is not served{at}" if named else "STRATA_MODEL=auto")
        return (f"{head}: this run uses {self.model} ({self.why}). Set STRATA_MODEL={self.model} in .env to make it "
                "permanent (this run's choice is not written anywhere).")


def pick(configured: str, entries: Any, measured: tuple[str, ...] | list[str] | None = None, *,
         exclude: Any = ()) -> Pick | None:
    """The model a run uses, by PICK_RULES; None when the server lists nothing (or only models in `exclude`: the ones
    this switch already rejected, scout/llm.py). `entries`: the /v1/models entries (dicts, or ids); `measured`: the
    pins' models (default: evals/strata_pin.json's)."""
    from . import strata_info
    left = tuple(o for o in offers(entries) if o.id not in set(exclude or ()))
    ctx = PickContext(configured or "", left, tuple(strata_info.measured_models() if measured is None else measured))
    if not ctx.offers:
        return None
    for rule in PICK_RULES:
        got = rule.choose(ctx)
        if got:
            return Pick(got, rule.name, ctx.configured, rule.meaning, configured_cold=ctx.named_cold)
    return None


# -- what the model can do ------------------------------------------------------------------------------------------

@dataclass
class Probing:
    """What a probe gets: the real client (scout.llm.LLM, or a wrapper of it), the role it asks for, the engine's
    fingerprint (scout/strata_info.py) when the caller has it."""
    llm: Any
    role: str = "planner"
    fingerprint: dict | None = None
    values: dict[str, Any] = field(default_factory=dict)      # the abilities known so far, for `after`
    replies: list = field(default_factory=list)                # messages of probe calls made as a run makes them

    @property
    def inner(self) -> Any:
        return real_llm(self.llm)


class Skip(Exception):
    """The ability is not probed now (the setting decides, an ability it needs is missing); the fallback holds."""


@dataclass(frozen=True)
class Ability:
    name: str
    meaning: str
    probe: Callable[[Probing], Any]          # the value; Skip: not probed; any other exception: the probe failed
    fallback: Any                            # the value used when the probe fails or is skipped (never cached)
    fallback_means: str                      # what Scout does then
    after: tuple[str, ...] = ()              # abilities it needs first
    problem: Callable[[Any], str | None] | None = None    # a value Scout cannot run with: the cause
    calls: bool = True                       # it asks the model (False: read from what Scout already has)
    stored: bool = True                      # kept in models.json (False: read again each time)


TOOL = {"type": "function", "function": {
    "name": "ready", "description": "Say that you are ready.",
    "parameters": {"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"]}}}
TOOL_ASK = [{"role": "user", "content": "Call the tool `ready` with the word yes. Do not answer in text."}]
REASON_ASK = [{"role": "user", "content": "Reply with the single word: ready"}]
# A server that refuses tools says so: a word for tools and one for a refusal in one clause. Any other 400 says nothing
# about tools (Inconclusive: the fallback, never cached). A new wording is one alternative here.
TOOLS_REFUSED = re.compile(r"(?:\btools?\b|tool_choice|tool[ _]call|function[ _]call)[^\n.]{0,80}(?:not supported|"
                           r"unsupported|not enabled|disabled|not allowed|requires?\b|invalid|cannot|can't|does not|"
                           r"doesn't)|(?:not supported|unsupported|does not support|doesn't support|not enabled)"
                           r"[^\n.]{0,80}(?:\btools?\b|tool_choice|function)", re.I)
# The same for images: a refusal of image input (a model or server without vision). Anything else (an image that
# could not be decoded this time, a busy preprocessor) is Inconclusive.
IMAGES_REFUSED = re.compile(r"(?:\bimages?\b|image_url|vision|multimodal|multi-modal|mmproj)[^\n.]{0,80}(?:not supported|"
                            r"unsupported|not enabled|disabled|not allowed|only supported|does not|doesn't|cannot|"
                            r"can't)|(?:not supported|unsupported|does not support|doesn't support|not a multimodal|"
                            r"not multimodal)[^\n.]{0,80}(?:\bimages?\b|image_url|vision|multimodal|multi-modal)|"
                            r"content must be a string", re.I)


def _cut_off(r: Any) -> bool:
    """The reply ended at its length limit with nothing in it: it says nothing about the ability asked."""
    try:
        finish = r.raw.choices[0].finish_reason
    except Exception:  # noqa: BLE001 - a test double without the raw reply
        finish = getattr(r, "finish_reason", None)
    text = getattr(r, "text", None)
    if text is None:
        text = getattr(getattr(r, "message", None), "content", "") or ""
    return finish == "length" and not str(text or "").strip() and not (getattr(r, "tool_calls", None) or [])


def _probe_tools(p: Probing) -> bool:
    """One tiny call with one tool: a tool call back is yes. A plain answer is asked once more with
    tool_choice=required; a server that refuses tools (a 400 naming them) is no. No is only ever definite: a reply
    cut off by its length limit with nothing in it, or a 400 that names neither tools nor a refusal, is Inconclusive
    (the fallback, never cached)."""
    import openai
    from . import budgets
    cut = 0
    for extra in ({}, {"tool_choice": "required"}):
        try:
            r = p.llm.chat(p.role, TOOL_ASK, tools=[TOOL], think=False, max_retries=0,
                           max_tokens=budgets.tokens("tools-probe", p.llm), **extra)
        except (openai.BadRequestError, openai.UnprocessableEntityError) as e:
            if gone(e):
                raise
            if TOOLS_REFUSED.search(budgets.error_text(e)):
                return False
            raise Inconclusive(f"the tools probe was refused for another reason (HTTP "
                               f"{getattr(e, 'status_code', '?')})") from e
        if any(getattr(getattr(c, "function", None), "name", None) == "ready" for c in (r.tool_calls or [])):
            return True
        cut += _cut_off(r)
    if cut:
        raise Inconclusive("a tools probe reply was cut off by its length limit with nothing in it")
    return False


# The image probe's picture: plain red, large enough for any image encoder (a 16x16 one reached a model that reads
# images well as white: its encoder pads tiny images; measured 2026-12-23).
PROBE_SIDE = 128


def _red_png() -> bytes:
    from .computer.capture import Image, encode
    return encode(Image(PROBE_SIDE, PROBE_SIDE, 3, tuple(b"\xd0\x10\x10" * PROBE_SIDE for _ in range(PROBE_SIDE))))


def _sees_red(llm: Any, role: str, replies: list | None = None) -> bool:
    """One small image (`PROBE_SIDE` square, red) and a one-word question: an answer that sees the colour is yes. Raises what the
    call raises. `replies` gets the reply's message (the reasoning probe reads it)."""
    import base64
    from . import budgets
    msgs = [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(_red_png()).decode()}},
        {"type": "text", "text": "What colour is this image? Answer with one word."}]}]
    r = llm.chat(role, msgs, max_tokens=budgets.tokens("image-probe", llm))
    if replies is not None and getattr(r, "message", None) is not None:
        replies.append(r.message)
    if _cut_off(r):
        raise Inconclusive("the image probe's reply was cut off by its length limit with nothing in it")
    text = getattr(r, "text", None) or getattr(getattr(r, "message", None), "content", "") or ""
    return "red" in str(text).lower()


def reads_images(llm: Any, role: str = "planner") -> bool:
    """Whether the model behind `role` reads images. Never a model's name. A refusal, any failure, or an answer that
    does not see the colour is no. (C6's per-run question, moved here.)"""
    try:
        return _sees_red(llm, role)
    except Exception:  # noqa: BLE001 - a server that refuses images: no
        return False


def _probe_images(p: Probing) -> bool:
    """As reads_images, but only a refusal of images (a 400 or 422 whose text says the server takes no image input:
    IMAGES_REFUSED) is no; a failure that says nothing about images (a timeout, an outage, an image that could not be
    processed this time, a reply cut off) is the fallback, never cached."""
    import openai
    from . import budgets
    try:
        return _sees_red(p.llm, p.role, p.replies)
    except (openai.BadRequestError, openai.UnprocessableEntityError) as e:
        if gone(e):
            raise
        if IMAGES_REFUSED.search(budgets.error_text(e)):
            return False
        raise Inconclusive(f"the image probe was refused for another reason (HTTP "
                           f"{getattr(e, 'status_code', '?')})") from e


# The coordinate probe's picture: a black square on white, placed so that every convention's answer differs.
SPOT_W, SPOT_H = 400, 240
SPOT = (300, 70, 20)              # centre x, centre y, half the side
SPOT_SLACK = 30                   # pixels beyond the square that still count as right
SPOT_TARGET = "the black square"


def spot_png() -> bytes:
    from .computer.capture import Image, encode
    cx, cy, r = SPOT
    white, black = b"\xff\xff\xff", b"\x00\x00\x00"
    rows = []
    for y in range(SPOT_H):
        inside = cy - r <= y < cy + r
        rows.append(b"".join(black if inside and cx - r <= x < cx + r else white for x in range(SPOT_W)))
    return encode(Image(SPOT_W, SPOT_H, 3, tuple(rows)))


def spot_hit(got: dict) -> bool:
    cx, cy, r = SPOT
    x, y = got.get("x"), got.get("y")
    return (isinstance(x, (int, float)) and isinstance(y, (int, float))
            and abs(x - cx) <= r + SPOT_SLACK and abs(y - cy) <= r + SPOT_SLACK)


def coords_set() -> bool:
    """SCOUT_VISION_COORDS is set: the setting wins over the probe."""
    return bool(os.environ.get("SCOUT_VISION_COORDS", "").strip())


def _probe_coords(p: Probing) -> str:
    """Ask the vision role to point at the square in each convention (in CONVENTIONS order, the default first);
    keep the first it answers right. None right: the default, said so."""
    from . import budgets, vision, vision_coords
    if coords_set():
        raise Skip("SCOUT_VISION_COORDS is set: the setting wins")
    if getattr(getattr(p.inner, "settings", None), "router", "direct") == "litellm":
        raise Skip("through LiteLLM the template decides which model is the vision role")
    if p.values.get("images") is False:
        raise Skip("the model reads no images")
    png = spot_png()
    for name in vision_coords.CONVENTIONS:
        got = vision.locate(p.llm, png, SPOT_TARGET, coords=name, max_tokens=budgets.tokens("coords-probe", p.llm))
        if spot_hit(got):
            return name
    raise RuntimeError("the model pointed at the square right in no convention")


def _probe_limits(p: Probing) -> dict:
    """The ceiling scout/budgets.py found for the model (an output limit, its context length): reused, never
    asked a second way."""
    inner = p.inner
    if inner is None or not hasattr(inner, "server_ceiling"):
        raise Skip("no server client")
    c = inner.server_ceiling(p.role)
    return {"output": c.tokens, "source": c.source, "context": getattr(c, "context", None)}


def _reasoning(message: Any) -> bool:
    for name in ("reasoning_content", "reasoning", "thinking"):
        v = getattr(message, name, None)
        if v is None:
            v = (getattr(message, "model_extra", None) or {}).get(name)
        if isinstance(v, str) and v.strip():
            return True
    text = getattr(message, "content", None) or ""
    return "<think>" in str(text)


def _probe_reasons(p: Probing) -> bool:
    """Reasoning content (or a <think> block) in a reply made as the run makes its calls (no think flag): the image
    probe's reply when there is one, else one short call of its own."""
    from . import budgets
    if p.replies:
        return any(_reasoning(m) for m in p.replies)
    r = p.llm.chat(p.role, REASON_ASK, max_retries=0, max_tokens=budgets.tokens("reasoning-probe", p.llm))
    if _reasoning(getattr(r, "message", None)):
        return True
    if _cut_off(r):
        raise Inconclusive("the reasoning probe's reply was cut off by its length limit with nothing in it")
    return False


def _probe_slots(p: Probing) -> int:
    slots = (p.fingerprint or {}).get("slots")
    if isinstance(slots, int) and not isinstance(slots, bool) and slots > 0:
        return slots
    raise Skip("the engine reports no slots (SCOUT_ENGINE_SLOTS sets them)")


ABILITIES: tuple[Ability, ...] = (
    Ability("tools", "calls tools (one tiny call with one tool)", _probe_tools, True,
            "assumed for this run (not confirmed); the planner's first turn will show it",
            problem=lambda v: None if v else (
                "the model does not call tools (asked twice, the second time with tool_choice=required): Scout's "
                "planner works only through tool calls. Load a model that supports tool calling (with a chat "
                "template that has tools), or set STRATA_MODEL to one")),
    Ability("images", "reads images (one tiny red image)", _probe_images, False,
            "the vision role describes desktop frames in words (as C6 does for a model without images)"),
    Ability("coords", "the vision position convention it answers right (a square on a small picture)",
            _probe_coords, None, "SCOUT_VISION_COORDS, else the default convention", after=("images",)),
    Ability("limits", "its answer limit and context length (scout/budgets.py's ceiling)", _probe_limits, None,
            "the ceiling scout/budgets.py finds for each call", calls=False, stored=False),
    Ability("reasons", "reasons before answering (reasoning content in the image probe's reply, else a short one)",
            _probe_reasons, None,
            "unknown: budgets stay at the ceiling either way (AGENTS.md rule 2)"),
    Ability("slots", "the engine's parallel slots (N8, from the fingerprint)", _probe_slots, None,
            "SCOUT_ENGINE_SLOTS, else one slot", calls=False),
)


@dataclass
class Abilities:
    model: str
    values: dict[str, Any] = field(default_factory=dict)       # every ability: its value (probed, cached or fallback)
    sources: dict[str, str] = field(default_factory=dict)      # each: "probed", "cached", "fallback: <why>", "skipped"
    fingerprint: str | None = None
    probed_at: str | None = None

    def get(self, name: str) -> Any:
        return self.values.get(name)

    @property
    def problem(self) -> str | None:
        for a in ABILITIES:
            if a.problem is not None and self.sources.get(a.name, "").split(":")[0] in ("probed", "cached"):
                why = a.problem(self.values.get(a.name))
                if why:
                    return f"{self.model}: {why}"
        return None

    def summary(self) -> str:
        """One line: each ability and how it is known."""
        parts = []
        for a in ABILITIES:
            v = self.values.get(a.name)
            src = self.sources.get(a.name, "")
            shown = _shown(a.name, v)
            if src.startswith("fallback") or src.startswith("skipped"):
                shown += f" ({src})"
            parts.append(f"{a.name} {shown}")
        return "; ".join(parts)


def _shown(name: str, v: Any) -> str:
    if isinstance(v, bool):
        return "yes" if v else "no"
    if v is None:
        return "unknown"
    if isinstance(v, dict) and name == "limits":
        ctx = v.get("context")
        return f"answers up to {v.get('output')} ({v.get('source')})" + (f", context {ctx}" if ctx else "")
    return str(v)


# -- the file -------------------------------------------------------------------------------------------------------

_LOCK = threading.Lock()


def path() -> Path:
    from .config import outside_repository, scout_home
    return outside_repository(scout_home() / FILE, "the model abilities")


@contextmanager
def _locked(p: Path) -> Iterator[None]:
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _LOCK:
        fd = os.open(p.with_name(p.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def _read(p: Path) -> dict:
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise ModelsError(f"cannot read {p}: {e}. Fix: delete the file (Scout probes each model again)") from None
    entries = raw.get("models") if isinstance(raw, dict) else None
    return {k: v for k, v in (entries or {}).items() if isinstance(k, str) and isinstance(v, dict)}


def _write(p: Path, entries: dict) -> None:
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"version": VERSION, "models": entries}, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, p)


def load() -> dict:
    """Every model Scout probed: {model id: entry}. ModelsError when the file cannot be read."""
    p = path()
    with _locked(p):
        return _read(p)


# An entry is kept per model and serving endpoint (the base URL): the same model id behind another server may have
# another chat template. The key is "<model> @ <endpoint>"; an older file's keys (the model id alone, no endpoint)
# still load: such an entry is used only while no fingerprint is known (a fingerprint now probes again).
ENDPOINT_SEP = " @ "


def entry_key(model: str, endpoint: str | None) -> str:
    return f"{model}{ENDPOINT_SEP}{endpoint}" if endpoint else model


def model_of_key(key: str) -> str:
    return key.split(ENDPOINT_SEP, 1)[0]


def cached(model: str, endpoint: str | None = None) -> dict | None:
    """What models.json holds for `model` at `endpoint` (an older file's entry for the model alone, when there is no
    entry for the endpoint); with no endpoint, the model's entry wherever it was probed (the newest)."""
    try:
        entries = load()
    except (ModelsError, OSError):
        return None
    if endpoint:
        found = entries.get(entry_key(model, endpoint))
        if found is not None:
            return found
        old = entries.get(model)
        return old if old is not None and old.get("endpoint") in (None, endpoint) else None
    mine = [v for k, v in entries.items() if model_of_key(k) == model]
    return max(mine, key=lambda v: str(v.get("probed_at") or "")) if mine else None


def _store(model: str, entry: dict, endpoint: str | None = None) -> None:
    p = path()
    with _locked(p):
        try:
            entries = _read(p)
        except ModelsError:
            entries = {}                     # a damaged file is replaced by what is known now
        entries[entry_key(model, endpoint)] = {**entry, **({"endpoint": endpoint} if endpoint else {})}
        _write(p, entries)


def forget(model: str) -> bool:
    """Everything Scout knows of `model`, at every endpoint."""
    p = path()
    with _locked(p):
        entries = _read(p)
        mine = [k for k in entries if model_of_key(k) == model]
        if not mine:
            return False
        for k in mine:
            del entries[k]
        _write(p, entries)
    return True


# -- probing --------------------------------------------------------------------------------------------------------

def real_llm(llm: Any) -> Any:
    """The scout.llm.LLM under any wrappers (scout/engine.py, scout/redact.py); None for a test double."""
    from .llm import LLM
    seen = 0
    while llm is not None and seen < 10:
        if isinstance(llm, LLM):
            return llm
        try:
            llm = object.__getattribute__(llm, "_inner")
        except AttributeError:
            return None
        seen += 1
    return None


def key_for(llm: Any, role: str = "planner") -> str:
    """The name the abilities of `role`'s model are kept under: its model id (directly); through LiteLLM the role
    at the proxy (the template decides the model behind it)."""
    inner = real_llm(llm)
    settings = getattr(inner, "settings", None)
    if getattr(settings, "router", "direct") == "litellm":
        return f"litellm:{role}@{settings.base_url}"
    return inner.model_for(role)


def fingerprint_id(fp: dict | None) -> str | None:
    if not fp:
        return None
    from . import strata_info
    return strata_info.fingerprint_id(fp)


def endpoint_of(llm: Any) -> str | None:
    """The serving endpoint (the base URL) of the real client under `llm`; None for a test double."""
    inner = real_llm(llm)
    return getattr(getattr(inner, "settings", None), "base_url", None) if inner is not None else None


def diagnostic(e: BaseException, llm: Any = None) -> str:
    """What a failed probe says of its error, safe to store and show: an authentication or permission failure by its
    status and class only (a server may echo the key it was sent); any other error's first line, with every key the
    client holds removed before it is cut short."""
    import openai
    status = getattr(e, "status_code", None)
    if isinstance(e, (openai.AuthenticationError, openai.PermissionDeniedError)) or status in (401, 403, 407):
        return f"{type(e).__name__} (HTTP {status})" if status else type(e).__name__
    text = str(e)
    inner = real_llm(llm)
    keys = set()
    settings = getattr(inner, "settings", None)
    for name in ("api_key", "strata_api_key", "litellm_api_key"):
        try:
            keys.add(getattr(settings, name, None))
        except Exception:  # noqa: BLE001 - a settings object without that key
            pass
    keys.add(getattr(getattr(inner, "client", None), "api_key", None))
    for key in sorted((k for k in keys if isinstance(k, str) and len(k) >= 4 and k.lower() != "none"),
                      key=len, reverse=True):
        text = text.replace(key, "[key removed]")
    line = text.splitlines()[0][:120] if text else ""
    return f"{type(e).__name__}: {line}"


def _no_answer(e: BaseException) -> bool:
    """The model (or the engine) gave no answer: no more probe calls this time. An engine whose slots stayed busy
    (V2 N8's EngineBusy) is one: its fallbacks hold for this run, the probes are asked again next time."""
    import openai
    from .engine import EngineBusy
    from .resilience import is_transient
    return isinstance(e, (openai.APITimeoutError, openai.APIConnectionError, TimeoutError, ConnectionError,
                          EngineBusy)) or is_transient(e)


def probe(llm: Any, model: str, *, role: str = "planner", fingerprint: dict | None = None,
          force: bool = False, only: tuple[str, ...] | None = None) -> Abilities:
    """The abilities of `model` (the one `llm` sends for `role`): what models.json holds for it at this endpoint, the
    missing ones probed now and stored. Every probe call is pinned to `model` (scout/llm.py, `LLM.pinned`: no switch
    to another model inside a probe); a probe told the model is not served raises CandidateGone. A fingerprint other
    than the one stored, a fingerprint where the entry has none (or `force`) probes everything again. A probe that
    fails, or whose answer is inconclusive, gives its fallback for this time only (asked again next time)."""
    inner = real_llm(llm)
    if inner is not None and callable(getattr(inner, "pinned", None)):
        with inner.pinned(model):
            return _probe(llm, model, role=role, fingerprint=fingerprint, force=force, only=only)
    return _probe(llm, model, role=role, fingerprint=fingerprint, force=force, only=only)


def _probe(llm: Any, model: str, *, role: str, fingerprint: dict | None, force: bool,
           only: tuple[str, ...] | None) -> Abilities:
    fp_id = fingerprint_id(fingerprint)
    endpoint = endpoint_of(llm)
    entry = None if force else cached(model, endpoint)
    if entry is not None and fp_id and entry.get("fingerprint") != fp_id:
        entry = None                                   # another engine (template, context, version), or one that
                                                       # reports a fingerprint now where the entry had none: again
    known = dict((entry or {}).get("abilities") or {})
    out = Abilities(model, fingerprint=fp_id or (entry or {}).get("fingerprint"),
                    probed_at=(entry or {}).get("probed_at"))
    ctx = Probing(llm, role, fingerprint)
    inner = real_llm(llm)
    fresh = False
    silent = ""                                        # the model did not answer a probe: no more calls are made
    for a in ABILITIES:
        if only is not None and a.name not in only:
            continue
        if a.stored and a.name in known and "value" in known[a.name]:
            out.values[a.name] = ctx.values[a.name] = known[a.name]["value"]
            out.sources[a.name] = "cached"
            continue
        missing = [n for n in a.after if out.sources.get(n, "").split(":")[0] not in ("probed", "cached")]
        try:
            if missing:
                raise Skip(f"needs {', '.join(missing)}")
            if silent and a.calls:
                raise Skip(f"the model did not answer the {silent} probe")
            value = a.probe(ctx)
        except Skip as e:
            out.values[a.name] = ctx.values[a.name] = a.fallback
            out.sources[a.name] = f"skipped: {e}"
            continue
        except NoModel:
            raise
        except Exception as e:  # noqa: BLE001 - a failed probe: its fallback, this time only
            if gone(e) and (inner is None or inner.settings.router != "litellm"):
                raise CandidateGone(model, e) from e   # the model is not served: nothing is kept for it
            if _no_answer(e):
                silent = a.name                        # a hung or unreachable engine is not asked six times
            out.values[a.name] = ctx.values[a.name] = a.fallback
            out.sources[a.name] = f"fallback: {diagnostic(e, llm)}"
            continue
        out.values[a.name] = ctx.values[a.name] = value
        out.sources[a.name] = "probed"
        if a.stored:
            known[a.name] = {"value": value, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
            fresh = True
    if fresh:
        out.probed_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        try:
            _store(model, {"abilities": known, "fingerprint": out.fingerprint, "probed_at": out.probed_at},
                   endpoint)
        except OSError:
            pass                                       # kept for this run only
    return out


def apply(llm: Any, ab: Abilities) -> None:
    """What the run takes from the abilities: the vision convention (only while SCOUT_VISION_COORDS is unset) on the
    client's settings, and the abilities themselves on the client (`known_for` reads them)."""
    from . import vision_coords
    inner = real_llm(llm)
    if inner is None:
        return
    inner.abilities = ab
    if coords_set():
        return
    conv = ab.get("coords")
    if not (isinstance(conv, str) and conv in vision_coords.CONVENTIONS):
        conv = vision_coords.DEFAULT                   # a model whose convention is not known: the default, never
                                                       # the convention of the model before it
    if getattr(inner.settings, "vision_coords", None) != conv:
        inner.settings = dataclasses.replace(inner.settings, vision_coords=conv)


def assess(llm: Any, model: str, *, role: str = "planner", fingerprint: dict | None = None,
           force: bool = False) -> Abilities:
    """The abilities of `model`, probed pinned to it (probe), not applied: CandidateGone when it is not served,
    ModelUnusable when it cannot run Scout. A switch (scout/llm.py) publishes the model only after this passed."""
    ab = probe(llm, model, role=role, fingerprint=fingerprint, force=force)
    if ab.problem:
        raise ModelUnusable(ab.problem)
    return ab


def prepare(llm: Any, *, role: str = "planner", fingerprint: dict | None = None, force: bool = False
            ) -> Abilities | None:
    """Before a model's first turn: its abilities (cached, else probed), applied to the client. None for a test
    double (no real client underneath). ModelUnusable when the model cannot run Scout (no tool calls). A model that
    a probe finds not served is switched from (scout/llm.py, `LLM.switch_from`: the next pick, assessed first)."""
    inner = real_llm(llm)
    if inner is None:
        return None
    model = key_for(llm, role)
    try:
        ab = assess(llm, model, role=role, fingerprint=fingerprint, force=force)
    except CandidateGone as e:
        if not callable(getattr(inner, "switch_from", None)) or inner.settings.router == "litellm":
            raise
        inner.switch_from(model, e.error)               # publishes the new model and applies its abilities
        return inner.abilities
    apply(llm, ab)
    return ab


def rebuilt_on_switch(llm: Any):
    """A context in which a call whose model goes away is not resent as it was: ModelSwitched is raised once the new
    model is published, so the caller builds the call again (its messages, its budget) for that model. A no-op for
    a test double."""
    from contextlib import nullcontext
    inner = real_llm(llm)
    fn = getattr(inner, "rebuilt_on_switch", None) if inner is not None else None
    return fn() if callable(fn) else nullcontext()


def known_for(llm: Any, role: str = "planner") -> Abilities | None:
    """The abilities the client was prepared with, when they are of the model `role` uses now."""
    inner = real_llm(llm)
    ab = getattr(inner, "abilities", None) if inner is not None else None
    if ab is None:
        return None
    try:
        return ab if key_for(inner, role) == ab.model else None
    except Exception:  # noqa: BLE001
        return None


# -- python -m scout models -----------------------------------------------------------------------------------------

def report(settings: Any = None, *, http_client: Any = None, timeout: float = LIST_SECONDS) -> dict:
    """What the server serves (active marked), the model a run would pick and why, and what Scout knows of each."""
    from openai import OpenAI
    from . import strata_info
    from .config import load_settings
    s = settings or load_settings()
    client = OpenAI(base_url=s.base_url, api_key=s.api_key, timeout=timeout, max_retries=0,
                    **({"http_client": http_client} if http_client is not None else {}))
    try:
        entries = listing(client, timeout)
    finally:
        if http_client is None:
            client.close()
    chosen = None if s.router == "litellm" else pick(s.strata_model, entries)
    try:
        every = load()
    except ModelsError:
        every = {}
    pins = strata_info.load_pins()
    rows = []
    for o in offers(entries):
        old = every.get(o.id) or {}                       # an older file's entry (no endpoint)
        k = every.get(entry_key(o.id, s.base_url)) or (old if old.get("endpoint") in (None, s.base_url) else {})
        rows.append({"id": o.id, "active": o.active, "picked": bool(chosen and chosen.model == o.id),
                     "abilities": {n: v.get("value") for n, v in (k.get("abilities") or {}).items()},
                     "probed_at": k.get("probed_at"), "fingerprint": k.get("fingerprint"),
                     "gate": (pins.get(o.id) or {}).get("gate")})
    return {"server": s.base_url, "router": s.router, "configured": s.strata_model,
            "pick": dataclasses.asdict(chosen) if chosen else None,
            "note": chosen.note(s.base_url) if chosen and chosen.switched else None, "models": rows}


def render(data: dict) -> list[str]:
    lines = [f"{data['server']} ({data['router']}): {len(data['models'])} model(s); STRATA_MODEL={data['configured']}"]
    if data["router"] == "litellm":
        lines.append("  through LiteLLM the template maps the roles to models; Scout picks nothing")
    for r in data["models"]:
        mark = "*" if r["picked"] else " "
        state = {True: "active", False: "not loaded", None: ""}[r["active"]]
        order = [a.name for a in ABILITIES]
        held = sorted(r["abilities"].items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else len(order))
        known = "; ".join(f"{n} {_shown(n, v)}" for n, v in held) or "not probed yet"
        gate = f"; gate: {r['gate']}" if r["gate"] else ""
        when = (f" (probed {r['probed_at']}" + (f", engine {r['fingerprint']}" if r.get("fingerprint") else "") + ")"
                if r.get("probed_at") else "")
        lines.append(f" {mark} {r['id']}" + (f" [{state}]" if state else "") + f": {known}{when}{gate}")
    if data.get("pick"):
        p = data["pick"]
        lines.append(f"a run uses {p['model']} ({p['why']})")
    if data.get("note"):
        lines.append(f"note: {data['note']}")
    return lines


def cmd_models(a: Any) -> int:
    """`python -m scout models [--json]`; `--forget <id>`: what Scout knows of that model is removed (it is
    probed again before its next run), and the server is not asked."""
    if getattr(a, "forget", None):
        try:
            gone = forget(a.forget)
        except ModelsError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(f"forgot what Scout knew of {a.forget}" if gone else f"Scout knew nothing of {a.forget}")
        return 0
    try:
        data = report()
    except Exception as e:  # noqa: BLE001 - the server's failure, with where it was asked
        from .startup import _without_keys, error_text
        from .config import load_settings
        try:
            text = _without_keys(error_text(e), load_settings())
        except ValueError:
            text = error_text(e)
        print(f"error: the model list could not be read ({type(e).__name__}: {text.splitlines()[0][:200]}). "
              "`python -m scout doctor` names the cause and the fix.", file=sys.stderr)
        return 1
    if getattr(a, "json", False):
        print(json.dumps(data, indent=1))
    else:
        print("\n".join(render(data)))
    return 0
