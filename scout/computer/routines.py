"""V2 C9: routines. A desktop flow that succeeded twice becomes a proposed playbook of role-and-name steps.

Ported in design from Freefall's routines (`src/freefall/tasks/routines.py`, MIT, walidboulanouar/freefall at
67d3757): portable steps learnt from a task that went through, never a raw command, a coordinate or a typed value;
an element found again by role and name in the current table, exactly one enabled match or nothing; a step that
cannot be replayed is handed to the model. Scout learns from C6's turn records (`state["desktop_turns"]`: each acting
line's verb with the role and name of the element it acted on, `loop._TracingGate`) and goes through D4's path
(`scout/promote.py`): traces of successful tasks, grouped by flow, proposed in `playbooks/proposed/` (inactive,
git-ignored) for the person to review; `scout promote` writes them; nothing is promoted on its own.

Learning (`learn`, `LEARN_RULES`, one ordered table, the first rule that matches decides): a line that was refused,
failed, timed out, was stopped or skipped is not part of the flow; a line that acts on nothing (wait, inspect, point,
note, done, copy) is left out; an element line (press #N, focus #N, type #N, a plain left click, a double click, a
key pressed into a known focus, typing into a known focus) becomes a step by its kind, the element's role and name;
an `open` keeps its app, folder or link (a link without its query and fragment); anything else that acted (a
coordinate the table does not name, a drag, a scroll, a held key, a key that types a character) becomes a `model`
step: the replay hands back there. Typed text is never in a turn record: a type step's text is always a parameter
of the proposal. Two flows are the same when their steps match by kind, role, name (and keys or target) and their
app is the same.

Replaying (`run_routine`): each step is one `computer_act` turn on the open desktop (`ComputerSession.act`: the
parser, the driver, every gate, the approval policy), built from the element found by role and name in the table as
it is now; a step whose element is missing, ambiguous, disabled or not where the focus is, a `model` step, a
missing value or a line that did not run ends the replay with the screen and the steps left, for the model to
continue by hand. A key step's focus is checked on the live screen, read just before the keys are posted
(`focus_expected`, the driver's `expect`): focus that moved hands back.

An element whose name holds a value typed in the session (an app that echoes typed text into a label; the values
are kept in memory from before they are typed, `loop._TracingGate`) is recorded without its name and never becomes
a selector: that line is a `model` step.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

import yaml

from .. import vision_coords
from . import commands as c
from . import keys as keytable
from .prompt import plain

KIND = "desktop"
TRACE_FILE = "desktop-trace.yaml"
MAX_STEPS = 40
ROLE_CHARS, NAME_CHARS = 40, 60            # as the turn record keeps them (loop._TracingGate)
RAN = ("done", "no-input")                 # the line statuses that count as run (C2's executor)
NOT_ACTING = ("wait", "inspect", "point", "note", "done", "copy")
VERB_WORDS = ("hold mouse", "release mouse", "press #", "type #", "focus #", "move", "click", "double", "drag",
              "scroll", "type", "press", "hold", "release", "wait", "inspect", "open", "copy", "point", "done",
              "note")


class RoutineError(ValueError):
    """A desktop playbook this build cannot read or replay: which step and why."""


# -- one line of a turn record ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class LineSeen:
    raw: str                                 # the line as recorded (`shown()`: typed text by its length)
    status: str
    acted: tuple[dict, ...]                  # {"verb", "role", "name"} of the elements it acted on
    app: str | None

    @property
    def verb(self) -> str:
        if self.acted:
            return str(self.acted[0].get("verb") or "")
        return verb_of(self.raw)

    def element(self) -> dict | None:
        """The one element it acted on, or None (none, more than one: ambiguous, or one whose name held a typed
        value: `loop._TracingGate`; a selector that depends on what was typed is the model's step)."""
        if any(a.get("typed_label") for a in self.acted):
            return None
        named = [a for a in self.acted if a.get("role") and a.get("name")]
        if len(self.acted) != 1 or len(named) != 1:
            return None
        return {"role": plain(named[0]["role"], ROLE_CHARS), "name": plain(named[0]["name"], NAME_CHARS)}


def verb_of(raw: str) -> str:
    text = " ".join(str(raw or "").split()).lower()
    for v in VERB_WORDS:
        if text == v or text.startswith(v + (" " if not v.endswith("#") else "")):
            return v.replace(" #", " #N")
    return ""


def _keys(raw: str) -> str | None:
    parts = str(raw or "").split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "press" or parts[1].startswith("#"):
        return None
    chord = parts[1].strip()
    try:
        names = [keytable.lookup(k).name for k in chord.split("+")]
    except keytable.KeyNameError:
        return None
    return "+".join(names)


def _parsed(raw: str) -> c.Command | None:
    """A recorded line parsed again (positions are not kept: any convention that reads it will do)."""
    for coords in vision_coords.CONVENTIONS:
        try:
            return c.parse_line(raw, c.Context(coords, (16384, 16384), None))
        except Exception:  # noqa: BLE001 - not this convention, or not a line
            continue
    return None


def _open_target(raw: str) -> tuple[str, str] | None:
    cmd = _parsed(raw)
    if not isinstance(cmd, c.Open):
        return None
    target = cmd.target
    if cmd.kind == "url":                    # never a query or a fragment: they may hold personal data
        parts = urlsplit(target)
        target = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    return cmd.kind, target


def _left_click(raw: str) -> bool:
    cmd = _parsed(raw)
    return isinstance(cmd, c.Click) and cmd.button == "left" and cmd.count == 1


# -- the step kinds ------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class LearnRule:
    name: str
    meaning: str
    learn: Callable[[LineSeen], "dict | str | None"]   # a step, SKIP, or None: the next rule decides


SKIP = "skip"


def _not_run(l: LineSeen):
    return SKIP if l.status not in RAN else None


def _not_acting(l: LineSeen):
    return SKIP if l.verb in NOT_ACTING else None


def _element_step(kind: str, verbs: tuple[str, ...], test: Callable[[LineSeen], bool] = lambda l: True):
    def learn(l: LineSeen):
        if l.verb not in verbs or not test(l):
            return None
        el = l.element()
        return {kind: el} if el else None
    return learn


def _key_step(l: LineSeen):
    if l.verb != "press":
        return None
    chord = _keys(l.raw)
    el = l.element()
    if chord is None or el is None or keytable.enters_text(chord.split("+")):
        return None                          # a key that types a character, or into an unknown focus: by hand
    return {"key": {"keys": chord, **el}}


def _open_step(l: LineSeen):
    if l.verb != "open":
        return None
    got = _open_target(l.raw)
    return {"open": {"kind": got[0], "target": got[1]}} if got else None


def _model_step(l: LineSeen):
    return {"model": l.verb or "an action"}


LEARN_RULES: tuple[LearnRule, ...] = (
    LearnRule("not-run", "a line refused, failed, timed out, stopped or skipped is not part of the flow", _not_run),
    LearnRule("not-acting", "wait, inspect, point, note, done and copy act on nothing: left out", _not_acting),
    LearnRule("type", "typing into one named element (type #N, or type into the known focus): its text a param",
              _element_step("type", ("type #N", "type"))),
    LearnRule("press", "press #N, or a plain left click on one named element", _element_step(
        "press", ("press #N", "click"), lambda l: l.verb == "press #N" or _left_click(l.raw))),
    LearnRule("double", "a double click on one named element", _element_step("double", ("double",))),
    LearnRule("focus", "focus #N", _element_step("focus", ("focus #N",))),
    LearnRule("key", "a key or shortcut pressed into one named, focused element (never one that types a character)",
              _key_step),
    LearnRule("open", "open an app, a folder or a link (without its query and fragment)", _open_step),
    LearnRule("model", "anything else that acted (coordinates, a drag, a scroll, a held key): the model does it",
              _model_step),
)


def learn(line: LineSeen) -> dict | None:
    """The step a line that ran is in a flow, or None when it is not part of one."""
    for rule in LEARN_RULES:
        got = rule.learn(line)
        if got == SKIP:
            return None
        if got is not None:
            return got
    return None                              # pragma: no cover - the last rule always decides


@dataclass(frozen=True)
class StepKind:
    name: str
    meaning: str
    element: bool                            # found by role and name in the current table before it runs


STEP_KINDS: tuple[StepKind, ...] = (
    StepKind("press", "press the element (an accessibility action, else a click on it)", True),
    StepKind("double", "double-click the element's centre", True),
    StepKind("focus", "move the focus to the element", True),
    StepKind("type", "type a param's value into the element: {name} in `text`", True),
    StepKind("key", "press keys while the element has the focus", True),
    StepKind("open", "open an app, a folder or a link", False),
    StepKind("model", "a step the runs did by hand: the replay hands back to the model here", False),
)
STEP_NAMES = tuple(k.name for k in STEP_KINDS)


def step_kind(step: Any) -> str | None:
    kinds = [k for k in step if k in STEP_NAMES] if isinstance(step, dict) else []
    return kinds[0] if len(kinds) == 1 else None


def check_steps(steps: list, where: str = "desktop playbook") -> None:
    """Every step is one of STEP_KINDS with what it needs; RoutineError naming the step otherwise."""
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise RoutineError(f"{where}: needs 1-{MAX_STEPS} steps")
    for i, s in enumerate(steps, 1):
        kind = step_kind(s)
        if kind is None:
            raise RoutineError(f"{where}: step {i} must have exactly one of {', '.join(STEP_NAMES)}: {s!r}")
        spec = s[kind]
        if next(k for k in STEP_KINDS if k.name == kind).element:
            if not isinstance(spec, dict) or not spec.get("role") or not spec.get("name"):
                raise RoutineError(f"{where}: step {i} ({kind}) needs the element's role and name")
        if kind == "type" and not re.fullmatch(r"\{[a-z0-9_]+\}", str(spec.get("text") or "")):
            raise RoutineError(f"{where}: step {i} types only a param ({{name}}), never a value")
        if kind == "key" and not isinstance(spec.get("keys"), str):
            raise RoutineError(f"{where}: step {i} (key) needs its keys")
        if kind == "open" and (not isinstance(spec, dict) or not spec.get("target")):
            raise RoutineError(f"{where}: step {i} (open) needs its target")


# -- traces of a task ------------------------------------------------------------------------------------------

def flows_of(turns: list[dict]) -> list[dict]:
    """The flows of a task's desktop turn records: one per desktop session (a turn 0 starts one), each
    {"app", "steps"}; consecutive model steps are one."""
    flows: list[dict] = []
    current: dict | None = None
    for t in turns or []:
        if not isinstance(t, dict):
            continue
        if t.get("turn") == 0 or current is None:
            current = {"app": t.get("app") if t.get("turn") == 0 else None, "steps": []}
            flows.append(current)
            if t.get("turn") == 0:
                continue
        lines = t.get("lines") or []
        acted = t.get("acted") or []
        for i, r in enumerate(t.get("results") or []):
            if not isinstance(r, dict):
                continue
            seen = LineSeen(raw=str(lines[i]) if i < len(lines) else "", status=str(r.get("status") or ""),
                            acted=tuple(a for a in acted if isinstance(a, dict) and a.get("line") == r.get("line")),
                            app=t.get("app"))
            step = learn(seen)
            if step is None:
                continue
            if not current["app"] and seen.app:
                current["app"] = seen.app
            if "model" in step and current["steps"] and "model" in current["steps"][-1]:
                continue
            current["steps"].append(step)
    return [f for f in flows if any(step_kind(s) not in ("model", None) for s in f["steps"])
            and len(f["steps"]) <= MAX_STEPS]


def write_trace(path: Path, turns: list[dict]) -> Path | None:
    """The desktop trace of a successful task (its flows), in the task folder; every value scrubbed of the secrets
    sign_in used in the task (scout/redact.py), as D4's browser trace."""
    flows = flows_of(turns)
    if not flows:
        return None
    from ..redact import lookup
    data: Any = {"kind": KIND, "flows": flows}
    secrets = lookup(path.parent)
    if secrets is not None:
        data = secrets.scrubbed(data, skip=frozenset())
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    return path


def load_traces(tasks_dir: Path) -> list[tuple[Path, dict]]:
    """Every flow of every desktop trace under the tasks folder: (the trace's path, the flow)."""
    out: list[tuple[Path, dict]] = []
    if not tasks_dir.is_dir():
        return out
    for p in sorted(tasks_dir.glob(f"*/{TRACE_FILE}")):
        try:
            data = yaml.safe_load(p.read_text())
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict) or data.get("kind") != KIND:
            continue
        for flow in data.get("flows") or []:
            if isinstance(flow, dict) and isinstance(flow.get("steps"), list) and flow["steps"]:
                out.append((p, flow))
    return out


def _shape(step: dict) -> tuple:
    kind = step_kind(step)
    spec = step.get(kind) if kind else None
    if kind == "model":
        return ("model",)
    if not isinstance(spec, dict):
        return (kind,)
    return (kind, str(spec.get("role") or ""), str(spec.get("name") or ""), str(spec.get("keys") or ""),
            str(spec.get("kind") or ""), str(spec.get("target") or ""))


def flow_key(flow: dict) -> tuple:
    from ..notes import app_key
    return (app_key(str(flow.get("app") or "")), tuple(_shape(s) for s in flow.get("steps") or []))


def _slug(text: str, used: set[str], fallback: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")[:40] or fallback
    name, n = base, 2
    while name in used:
        name, n = f"{base}_{n}", n + 1
    used.add(name)
    return name


def _generalise(group: list[tuple[Path, dict]], name: str) -> dict:
    flow = group[0][1]
    app = str(flow.get("app") or "")
    params: dict[str, dict] = {}
    used: set[str] = set()
    steps: list[dict] = []
    for i, step in enumerate(flow["steps"], 1):
        kind = step_kind(step)
        spec = dict(step[kind]) if isinstance(step.get(kind), dict) else step[kind]
        if kind == "type":                   # typed values are always params: the record never kept them
            pname = _slug(spec.get("name"), used, f"text_{i}")
            spec = {"role": spec["role"], "name": spec["name"], "text": f"{{{pname}}}"}
            params[pname] = {"description": f'typed into the {spec["role"]} "{spec["name"]}"', "required": True}
        steps.append({kind: spec})
    return {"name": name, "kind": KIND,
            "description": (f"Proposed from {len(group)} successful runs: a desktop flow in {app or 'an app'}. Review "
                            "the steps and the params; add match words to offer it for an objective, then move it "
                            "up into the playbooks folder.")[:300],
            "match": {"apps": [app] if app else [], "words": []}, "params": params, "steps": steps}


def propose(traces: list[tuple[Path, dict]], min_runs: int = 2) -> list[dict]:
    """Proposals from flows seen in at least `min_runs` successful tasks (by flow_key)."""
    groups: dict[tuple, list[tuple[Path, dict]]] = {}
    for item in traces:
        groups.setdefault(flow_key(item[1]), []).append(item)
    used: set[str] = set()
    out = []
    for key, group in groups.items():
        if len({p for p, _ in group}) < min_runs:      # two runs of one task's trace count once
            continue
        app = re.sub(r"[^a-z0-9]+", "-", key[0]).strip("-")[:40] or "app"
        name = "proposed-desktop-" + app
        n = 2
        while name in used:
            name, n = f"proposed-desktop-{app}-{n}", n + 1
        used.add(name)
        out.append(_generalise(group, name))
    return out


def write_proposals(proposals: list[dict], out_dir: Path, active: list[Any]) -> list[Path]:
    """Write each proposal unless an active desktop playbook already has its steps."""
    out_dir.mkdir(parents=True, exist_ok=True)
    have = {tuple(_shape(s) for s in pb.steps) for pb in active if getattr(pb, "kind", "") == KIND}
    written = []
    for p in proposals:
        if tuple(_shape(s) for s in p["steps"]) in have:
            continue
        path = out_dir / f"{p['name']}.yaml"
        path.write_text("# Proposed from successful desktop runs; review, then move it to playbooks/ to activate.\n"
                        + yaml.safe_dump(p, sort_keys=False, allow_unicode=True))
        written.append(path)
    return written


# -- replaying ---------------------------------------------------------------------------------------------------

def _find(obs: Any, role: str, name: str) -> tuple[Any, str | None]:
    """The one enabled element listed with this role and name, or (None, why not)."""
    if obs is None or obs.table is None:
        return None, "the element table could not be read"
    hits = [e for e in obs.listed.values()
            if plain(e.role, ROLE_CHARS) == role and plain(e.name, NAME_CHARS) == name]
    if not hits:
        cut = " (the table was cut: it may be further down)" if getattr(obs, "cut", False) else ""
        return None, f'no {role} named "{name}" is on the screen{cut}'
    if len(hits) > 1:
        return None, f'{len(hits)} elements are a {role} named "{name}": which one is not clear'
    if not hits[0].enabled:
        return None, f'the {role} "{name}" is disabled'
    return hits[0], None


def _centre(obs: Any, el: Any, coords: str) -> tuple[float, float]:
    x, y, w, h = obs.shot.display_rect(el.rect)
    cx, cy = min(obs.shot.width - 1, x + w // 2), min(obs.shot.height - 1, y + h // 2)
    return vision_coords.convention(coords).from_pixels(cx, cy, obs.shot.width, obs.shot.height)


def line_for(kind: str, spec: Any, el: Any, obs: Any, values: dict, coords: str) -> str:
    """The computer_act line for one step on the element found; RoutineError when it cannot be built."""
    if kind == "press":
        return f"press #{el.id}"
    if kind == "focus":
        return f"focus #{el.id}"
    if kind == "double":
        x, y = _centre(obs, el, coords)
        return f"double {x:g} {y:g}"
    if kind == "type":
        pname = str(spec["text"])[1:-1]
        value = values.get(pname)
        if not isinstance(value, str) or not value:
            raise RoutineError(f"no value for {{{pname}}}")
        return f"type #{el.id} {c.quote(value)}"
    if kind == "key":
        if not el.focused:
            raise RoutineError(f'the focus is not on the {spec["role"]} "{spec["name"]}"')
        return f"press {spec['keys']}"          # the focus is checked again on the live screen: focus_expected
    if kind == "open":
        return f"open {c.quote(str(spec['target']))}"
    raise RoutineError(f"a {kind} step is not replayed")


def focus_expected(role: str, name: str) -> Callable[[Any, Any], "str | None"]:
    """For a key step: on the screen read just before the keys are posted (the driver's fresh table), the focus must
    be on exactly the element the step names; else the line is refused and the replay hands back."""
    def check(cmd: Any, situation: Any) -> str | None:
        if situation is None or situation.elements is None:
            return "the element table could not be read: the focus is not known"
        focused = [e for e in situation.elements if e.focused]
        if len(focused) == 1 and plain(focused[0].role, ROLE_CHARS) == role \
                and plain(focused[0].name, NAME_CHARS) == name:
            return None
        now = (f'the {plain(focused[0].role, ROLE_CHARS)} "{plain(focused[0].name, NAME_CHARS)}"' if len(focused) == 1
               else "not known" if not focused else "on several elements")
        return f'the focus moved: it is {now}, not on the {role} "{name}"'
    return check


def run_routine(pb: Any, params: dict, session: Any, *, remember: Callable[[Any], Any] = lambda t: None) -> dict:
    """Replay a desktop playbook on the open desktop, one step a turn through `session.act` (every gate)."""
    from ..playbooks import check_params
    params = dict(params or {})
    missing = check_params(pb, params)
    if missing:
        return {"playbook": pb.name, "error": f"missing params: {', '.join(missing)}",
                "params": pb.for_model()["params"]}
    log: list[str] = []

    def hand_back(n: int, step: dict, why: str, last: dict | None = None) -> dict:
        obs = session.last
        out = {"playbook": pb.name, "completed": n - 1, "of": len(pb.steps), "log": log,
               "failed_step": {"n": n, "step": step, "error": why},
               "next": "The playbook stopped here. Continue by hand with computer_act from this screen (the steps "
                       "left are listed); do not start over.",
               "steps_left": list(pb.steps[n - 1:])[:12]}
        if last:
            out["last_turn"] = {k: v for k, v in last.items() if k in ("lines", "decisions", "refused", "warning")}
        if obs is not None:
            out["elements"] = obs.listing
        return out

    for n, step in enumerate(pb.steps, 1):
        kind = step_kind(step)
        spec = step.get(kind)
        if kind == "model":
            return hand_back(n, step, f"in the runs this was learnt from, the model did this step by hand ({spec})")
        if session.last is None:
            session.observe(force=True)
        obs = session.last
        el = None
        if next(k for k in STEP_KINDS if k.name == kind).element:
            el, why = _find(obs, str(spec.get("role")), str(spec.get("name")))
            if el is None:
                return hand_back(n, step, why)
        try:
            line = line_for(kind, spec, el, obs, params, session.coords)
        except RoutineError as e:
            return hand_back(n, step, str(e))
        t = (session.act(line, expect=focus_expected(str(spec["role"]), str(spec["name"]))) if kind == "key"
             else session.act(line))
        remember(t)
        if not t.ok:
            return hand_back(n, step, "its line did not run (see last_turn)", t.result)
        log.append(f"{n}. {kind} {_brief(spec)}: ok")
    obs = session.last
    return {"playbook": pb.name, "done": True, "completed": len(pb.steps), "of": len(pb.steps), "log": log,
            **({"elements": obs.listing} if obs is not None else {})}


def _brief(spec: Any) -> str:
    if isinstance(spec, dict):
        return repr(f'{spec.get("role") or spec.get("kind") or ""} {spec.get("name") or spec.get("target") or ""}'
                    .strip()[:60])
    return repr(str(spec)[:60])
