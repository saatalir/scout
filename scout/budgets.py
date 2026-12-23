"""Token budgets: how long a model answer may be, per call kind, in one table.

The user's hardware runs the model at full length, so by default no answer is capped below what the server
allows. One setting, `SCOUT_MAX_TOKENS`:

    max        (the default) the ceiling: an explicit output limit the server reports for the served model
               (`server_maximum()`; the smallest one reported), else DEFAULT_MAX_TOKENS (65536); in either case
               never more than the runtime context length when the server reports one. A context length alone
               never raises the ceiling: it is the prompt and the answer together, not a promise about the answer.
    <number>   at least MIN_TOKENS: every call is capped at that number (never above the ceiling)

Every call site takes its budget from BUDGETS (`tokens(kind, llm)`): one entry per call kind, "max" by default,
so a new call kind is one entry. A number in an entry is that call's own budget, still capped by the setting
and the server. Nothing below MIN_TOKENS (AGENTS.md §3 rule 2: the model reasons before it answers).

A server that refuses a max_tokens value is asked once more (`after_refusal()`), read only by the phrasing of
its error, never from any number in it:

    a context length with the prompt's size (vLLM, OpenAI, llama.cpp)
        the context less the prompt, for that call only (the room depends on the prompt); none when the room
        is under MIN_TOKENS (the prompt is the problem: the error stands)
    an output limit ("max_tokens must be <= N", "at most N", "less than or equal to N", "the maximum ... is N",
    "exceeds the maximum of N", "exceeds the limit of N"; N may be comma-grouped, 8,192), the budget named in
    the same clause (no ";", ". " or line break between them) and nothing about rates, batches, requests or
    time next to it
        N, when MIN_TOKENS <= N < the value sent; N is then the ceiling for the rest of the process (`learn()`)
    anything else that names the budget (also a context refusal without both numbers and without an output limit)
        half the value sent, at least MIN_TOKENS, for that call only

A turn that timed out at a large budget (`after_timeout()`) is tried again with what the server can decode
within the request timeout (the speed measured in the run, else DEFAULT_TOKENS_PER_SECOND), so a long answer
ends with finish_reason=length instead of timing out again. Once such a retry has finished where the larger
budget timed out, the run (scout/agent.py) starts each later turn at `run_fit()`: what decodes in the request
timeout at the speed measured so far (recomputed every turn).
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

SETTING = "SCOUT_MAX_TOKENS"
MAX = "max"
DEFAULT_MAX_TOKENS = 65536     # the ceiling when the server reports no output limit (said once by the startup check)
MIN_TOKENS = 512               # AGENTS.md §3 rule 2: never below this for a call that needs an answer

# A turn that timed out (scout/agent.py, Q2): the next try asks for what fits in the request timeout.
DEFAULT_TOKENS_PER_SECOND = 40.0   # decode speed assumed when the run has measured none yet
TIMEOUT_SHARE = 0.8                # of the request timeout, for decoding (the rest: the prompt, the network)
TIMEOUT_FLOOR = 4096               # a timed-out turn's budget is never cut below this (nor below MIN_TOKENS)
RUN_FIT_SHARE = 0.85               # of the request timeout, for a later turn of a run that learnt the timeout
SPEED_MIN_TOKENS = 64              # an answer at least this long measures the speed (its tokens / its seconds)

INFO_SECONDS = 10.0                # each request for the server's limits
UNREACHABLE_SECONDS = 60.0         # a server that gave no answer about its limits is not asked again for this long


@dataclass(frozen=True)
class Budget:
    role: str                  # the role the call asks for (its ceiling is that role's model's)
    tokens: int | str = MAX    # MAX, or a number >= MIN_TOKENS (still capped by the setting and the server)
    what: str = ""


# One entry per call kind. Every call that passes max_tokens in scout/ takes it from here.
BUDGETS: dict[str, Budget] = {
    "planner-turn": Budget("planner", what="one planner turn (a tool call or a short answer)"),
    "final-turn": Budget("planner", what="the closing report or a campaign session's notes"),
    "vision-look": Budget("vision", what="a question about the screen (vision.look)"),
    "vision-locate": Budget("vision", what="where an element is on the screen (vision.locate)"),
    "verify": Budget("extractor", what="claims checked against the saved sources (verify_report)"),
    "corroborate-claims": Budget("extractor", what="the report's claims listed (corroborate_report)"),
    "corroborate-judge": Budget("extractor", what="one batch of sources judged per claim (corroborate_report)"),
    "filecheck-claims": Budget("extractor", what="the report's claims about saved files listed (filecheck)"),
    "startup-probe": Budget("planner", what="the startup check's one call: the budget the server accepts"),
    "image-probe": Budget("planner", what="whether the planner's model reads images: one tiny image, once a run "
                                          "(V2 C6)"),
    "tools-probe": Budget("planner", what="whether the model calls tools: one tiny call, once per model (V2 N10)"),
    "reasoning-probe": Budget("planner", what="whether the model reasons before answering: one short call, once per "
                                              "model (V2 N10)"),
    "coords-probe": Budget("vision", what="the vision position convention the model answers right: one call per "
                                          "convention, once per model (V2 N10)"),
    "computer-question": Budget("extractor", what="a typed question about the desktop: step_done, needs_replan, "
                                                  "risk (V2 C7)"),
    "api-recipe": Budget("extractor", what="an API recipe proposed from a page's JSON calls (V2 N11)"),
}


def setting(value: str | None = None) -> int | None:
    """`SCOUT_MAX_TOKENS` (or `value`): None for "max" (also when unset or empty), else the number. A bad value
    raises ValueError naming the setting and its fix."""
    raw = os.getenv(SETTING, "") if value is None else value
    text = str(raw).strip().lower()
    if text in ("", MAX):
        return None
    try:
        n = int(text.replace("_", ""))
    except ValueError:
        raise ValueError(f"{SETTING} must be 'max' or a number of tokens (at least {MIN_TOKENS}), got {raw!r}. "
                         f"Fix: set {SETTING}=max (the model's own maximum) or a number such as 16384.") from None
    if n < MIN_TOKENS:
        raise ValueError(f"{SETTING} must be at least {MIN_TOKENS} (the model reasons before it answers, and a "
                         f"smaller budget leaves it no room to answer), got {n}. Fix: set {SETTING}=max or a "
                         f"number of at least {MIN_TOKENS}.")
    return n


def error_text(e: BaseException) -> str:
    """An API error's text with its body (where servers put the details), for reading a refusal."""
    return f"{e} {getattr(e, 'body', '') or ''}"


# -- what the server reports -------------------------------------------------------------------------------------

# Field names servers use, by meaning. A new server's field is one entry.
OUTPUT_FIELDS = ("max_output_tokens", "max_completion_tokens", "max_tokens", "max_new_tokens",
                 "n_predict")    # llama.cpp's server-wide n_predict (-1 = no limit: not usable)
# The runtime context length (what the server was started with; never the length the model was trained on).
CONTEXT_FIELDS = ("max_model_len", "context_length", "context_window", "max_context_length", "max_context",
                  "n_ctx")
NESTED = ("meta", "model_info", "litellm_params", "top_provider", "default_generation_settings", "params", "limits")

# An HTTP status that means "the server answered: it does not serve this path". Any other error status (408,
# 425, 429, 5xx, 401, 403) or no answer at all means the server's limits are unknown for now.
NOT_SERVED = (404, 405, 501)


@dataclass(frozen=True)
class Reported:
    output: int | None = None      # the smallest explicit output limit reported
    context: int | None = None     # the smallest runtime context length reported


def _ints(d: Any, names: tuple[str, ...], depth: int = 0) -> list[int]:
    """The usable values of the named fields in `d` and its known sub-objects (a value below MIN_TOKENS is not
    a usable limit: llama.cpp's n_predict -1 means "no limit")."""
    if not isinstance(d, dict) or depth > 2:
        return []
    out = [v for k in names for v in [d.get(k)] if isinstance(v, int) and not isinstance(v, bool)
           and v >= MIN_TOKENS]
    for k in NESTED:
        out += _ints(d.get(k), names, depth + 1)
    return out


def from_reports(reports: list[Any]) -> Reported:
    """What the server reported (a /v1/models entry, llama.cpp-style /props and /health, LiteLLM's /model/info
    entry): the smallest explicit output limit and the smallest runtime context length, each None when absent."""
    outputs = [n for r in reports for n in _ints(r, OUTPUT_FIELDS)]
    contexts = [n for r in reports for n in _ints(r, CONTEXT_FIELDS)]
    return Reported(min(outputs) if outputs else None, min(contexts) if contexts else None)


class Unreachable(Exception):
    """The server gave no usable answer about its limits (an outage, a busy or loading server, a refused key):
    not cached as "reports nothing". `partial` is what the paths that did answer reported."""

    def __init__(self, base_url: str, partial: Reported | None = None):
        super().__init__(base_url)
        self.partial = partial


def server_maximum(client: Any, base_url: str, model: str, *, litellm: bool = False,
                   timeout: float = INFO_SECONDS, listing: list | None = None) -> Reported:
    """Ask the server what it reports about the served model's limits. Every request goes through `client` (the
    run's own OpenAI client, so a test's fake transport serves it). `listing` is a /v1/models answer already in
    hand (the startup check's): it is not asked again. A path the server answers with 404/405/501, or a field it
    does not give, is "nothing reported"; Unreachable when any path gave no answer (after a connection error or
    a timeout, nothing more is asked in this lookup)."""
    import openai
    try:
        c = client.with_options(max_retries=0, timeout=timeout)
    except Exception:  # noqa: BLE001 - a client without the API (a test double): nothing reported
        return Reported()
    root = base_url.rstrip("/").removesuffix("/v1")
    reports: list[Any] = []

    class _Down(Exception):
        pass

    unknown = [False]

    def get(url: str) -> Any:
        try:
            return c.get(url, cast_to=object)
        except openai.APIStatusError as e:
            if e.status_code not in NOT_SERVED:          # busy, loading, rate-limited, refused: unknown for now
                unknown[0] = True
            return None
        except openai.APIConnectionError:                 # no answer (also a timeout): ask nothing more now
            raise _Down() from None
        except Exception:  # noqa: BLE001 - answered, but not JSON: nothing reported on this path
            return None

    try:
        if listing is None:
            got = get(base_url.rstrip("/") + "/models")
            listing = got.get("data") if isinstance(got, dict) else None
        if isinstance(listing, list):
            reports += [e for e in listing if isinstance(e, dict) and e.get("id") == model]
        if litellm:
            info = get(root + "/model/info")
            data = info.get("data") if isinstance(info, dict) else None
            if isinstance(data, list):
                reports += [e for e in data if isinstance(e, dict) and e.get("model_name") == model]
        else:
            for path in ("/props", "/health"):
                r = get(root + path)
                if isinstance(r, dict):
                    reports.append(r)
    except _Down:
        raise Unreachable(base_url, from_reports(reports)) from None
    if unknown[0]:
        raise Unreachable(base_url, from_reports(reports))
    return from_reports(reports)


# -- the ceiling, cached for the process (one run) ------------------------------------------------------------------

@dataclass(frozen=True)
class Ceiling:
    tokens: int
    source: str    # "server" (an explicit output limit), "context" (the default, lowered to the context length),
                   # "default" (no output limit reported), "setting", "refusal"
    context: int | None = field(default=None, compare=False)   # the context length reported, when one was (V2 N10)


_KNOWN: dict[tuple[str, str], Ceiling] = {}
_DOWN: dict[tuple[str, str], tuple[float, Ceiling]] = {}    # key -> (until, the ceiling to use meanwhile)
_LOCK = threading.Lock()
_clock = time.monotonic


def known(key: tuple[str, str]) -> Ceiling | None:
    """The ceiling found for `key`, or (while a server that gave no answer is not asked again) the one used
    meanwhile; None: ask the server."""
    with _LOCK:
        if key in _KNOWN:
            return _KNOWN[key]
        down = _DOWN.get(key)
        if down is not None:
            if _clock() < down[0]:
                return down[1]
            del _DOWN[key]
        return None


def remember(key: tuple[str, str], ceiling: Ceiling) -> Ceiling:
    with _LOCK:
        _DOWN.pop(key, None)
        return _KNOWN.setdefault(key, ceiling)


def unreachable(key: tuple[str, str], ceiling: Ceiling) -> Ceiling:
    """The server gave no answer about its limits: `ceiling` is used, uncached, for UNREACHABLE_SECONDS; then the
    server is asked again."""
    with _LOCK:
        _DOWN[key] = (_clock() + UNREACHABLE_SECONDS, ceiling)
    return ceiling


def learn(key: tuple[str, str], tokens: int) -> None:
    """A refusal showed the server's output limit is `tokens`: the ceiling for the rest of the process."""
    tokens = max(MIN_TOKENS, int(tokens))
    with _LOCK:
        _DOWN.pop(key, None)
        old = _KNOWN.get(key)
        if old is None or tokens < old.tokens:
            _KNOWN[key] = Ceiling(tokens, "refusal", old.context if old else None)


def forget() -> None:
    """Tests: start from nothing known."""
    with _LOCK:
        _KNOWN.clear()
        _DOWN.clear()


def resolve(reported: Reported | None) -> Ceiling:
    """The server's own ceiling: an explicit output limit, else DEFAULT_MAX_TOKENS; never above the runtime
    context length when one is known."""
    reported = reported or Reported()
    ctx = reported.context
    if reported.output is not None:
        return Ceiling(reported.output if ctx is None else min(reported.output, ctx), "server", ctx)
    if ctx is not None and ctx < DEFAULT_MAX_TOKENS:
        return Ceiling(ctx, "context", ctx)
    return Ceiling(DEFAULT_MAX_TOKENS, "default", ctx)


def capped(c: Ceiling, cap: int | None) -> Ceiling:
    """`c` under the setting (None = max: no cap); never below MIN_TOKENS."""
    if cap is not None:
        cap = max(MIN_TOKENS, int(cap))
        if cap < c.tokens:
            return Ceiling(cap, "setting", c.context)
    return c


def ceiling(llm: Any, role: str = "planner") -> int:
    """The largest budget a call may have through `llm`: its own `max_output(role)` (the real client), else (a
    wrapper or a test double without one) the setting, else DEFAULT_MAX_TOKENS. The real client clamps every
    call to its own ceiling in any case."""
    fn = getattr(llm, "max_output", None)
    if callable(fn):
        return int(fn(role))
    cap = getattr(getattr(llm, "settings", None), "max_tokens", None)
    if not isinstance(cap, int):
        cap = setting()
    return cap if cap is not None else DEFAULT_MAX_TOKENS


def tokens(kind: str, llm: Any, *, top: int | None = None) -> int:
    """The budget of one call of `kind` (a key of BUDGETS) through `llm`; `top` is a ceiling already looked up."""
    b = BUDGETS[kind]
    if top is None:
        top = ceiling(llm, b.role)
    return top if b.tokens == MAX else max(MIN_TOKENS, min(int(b.tokens), top))


# -- a turn that timed out ---------------------------------------------------------------------------------------

def after_timeout(sent: int, timeout_s: float, tokens_per_s: float | None = None) -> int:
    """The budget for the next try of a turn that timed out asking for `sent`: what the server can decode within
    the request timeout (`tokens_per_s` measured in the run, else DEFAULT_TOKENS_PER_SECOND) x TIMEOUT_SHARE, and
    at most half of `sent`; never below TIMEOUT_FLOOR (nor below MIN_TOKENS), and never more than `sent`."""
    speed = tokens_per_s if tokens_per_s and tokens_per_s > 0 else DEFAULT_TOKENS_PER_SECOND
    fits = int(speed * max(0.0, float(timeout_s)) * TIMEOUT_SHARE)
    floor = min(int(sent), max(TIMEOUT_FLOOR, MIN_TOKENS))
    return max(min(int(sent) // 2, fits), floor, MIN_TOKENS)


def run_fit(timeout_s: float, tokens_per_s: float | None = None) -> int:
    """Where a later turn of a run that learnt the timeout starts (a smaller budget finished where a larger one
    timed out): what decodes within the request timeout at `tokens_per_s` (measured in the run, else
    DEFAULT_TOKENS_PER_SECOND) x RUN_FIT_SHARE; never below TIMEOUT_FLOOR (nor MIN_TOKENS)."""
    speed = tokens_per_s if tokens_per_s and tokens_per_s > 0 else DEFAULT_TOKENS_PER_SECOND
    return max(TIMEOUT_FLOOR, MIN_TOKENS, int(speed * max(0.0, float(timeout_s)) * RUN_FIT_SHARE))


# -- a refused budget ---------------------------------------------------------------------------------------------

NAMES_BUDGET = re.compile(r"max_tokens|max_completion_tokens|max_new_tokens|n_predict|max_output_tokens|"
                          r"max_model_len|context[ _](?:length|size|window)|maximum context|\bn_ctx\b", re.I)

# An output limit: the error names the answer's budget ...
OUTPUT_NAME = re.compile(r"max_tokens|max_completion_tokens|max_new_tokens|max_output_tokens|n_predict|"
                         r"output (?:tokens|limit|length)|completion tokens", re.I)
# ... and states its limit in one of these phrasings (a new phrasing is one alternative); the number may be
# comma-grouped (8,192), never cut at its first comma.
LIMIT = re.compile(r"(?:must be\s*(?:<=|less than or equal to|at most|no (?:more|greater) than)|<=|\bat most|"
                   r"\bless than or equal to|\bno more than|\bcannot exceed|\bexceeds?\s+(?:the\s+)?maximum of|"
                   r"\bmaximum(?:\s+[a-z_'\"`]+){0,4}?\s+is|\blimit (?:of|is))"
                   r"\s*:?\s*(\d{1,3}(?:,\d{3})+(?!\d)|\d+)", re.I)
NAME_WINDOW = 100      # characters before a limit's number in which the budget must be named ...
CLAUSE_END = re.compile(r";|\.\s|\n")     # ... in the same clause: none of these between the name and the number
# A number about something else: a rate, a batch, requests or a time, in the clause before it or just after it.
NOT_OUTPUT = re.compile(r"\b(?:rate|batch|requests?|seconds?|secs?|ms|milliseconds?|minutes?|hours?|tpm|rpm)\b",
                        re.I)
AFTER_WORDS = re.compile(r"(?:[^\w.;\n]*[\w-]+){0,3}")   # the words after the number where NOT_OUTPUT is looked for

# A context-length refusal, and the two numbers it may state (a new server's phrasing is one entry).
CONTEXT_REFUSAL = re.compile(r"context[ _](?:length|size|window)|maximum context|max_model_len|n_ctx", re.I)
CONTEXT_STATED = (
    re.compile(r"context (?:length|size|window)(?: of| is|:)?\s*\(?(\d+)", re.I),     # OpenAI, vLLM, llama.cpp
    re.compile(r"max_model_len(?: of| is|=|:)?\s*(\d+)", re.I),
    re.compile(r"['\"]n_ctx['\"]\s*:\s*(\d+)"),                                         # llama.cpp's error body
)
PROMPT_STATED = (
    re.compile(r"request has (\d+) input tokens", re.I),                               # vLLM (newer)
    re.compile(r"prompt contains (?:at least )?(\d+) input tokens", re.I),             # vLLM (older)
    re.compile(r"(\d+) (?:tokens )?in the messages", re.I),                            # OpenAI
    re.compile(r"request \((\d+) tokens\) exceeds the available context size", re.I),  # llama.cpp
    re.compile(r"['\"]n_prompt_tokens['\"]\s*:\s*(\d+)"),                               # llama.cpp's error body
)


@dataclass(frozen=True)
class Retry:
    tokens: int
    lasting: bool              # an output limit (kept for the process) or not (this call only)
    kind: str = field(default="", compare=False)    # "limit", "context" (the prompt's room) or "half"


def _first(patterns: tuple[re.Pattern, ...], text: str) -> int | None:
    for p in patterns:
        m = p.search(text)
        if m:
            return int(m.group(1))
    return None


def output_limit(text: str) -> int | None:
    """The output limit an error states in a limit phrasing, the budget named in the same clause before the number,
    and no rate, batch, requests or time next to it; None when it states none."""
    for m in LIMIT.finditer(text):
        if "context" in m.group(0).lower():
            continue
        before = text[max(0, m.start() - NAME_WINDOW):m.start(1)]
        names = list(OUTPUT_NAME.finditer(before))
        if not names:
            continue
        clause = before[names[-1].start():]                       # from the last naming to the number
        if CLAUSE_END.search(clause):
            continue
        ends = list(CLAUSE_END.finditer(before))
        start = ends[-1].end() if ends else 0                       # the whole clause before the number
        after = text[m.end(1):AFTER_WORDS.match(text, m.end(1)).end()]
        if NOT_OUTPUT.search(before[start:]) or NOT_OUTPUT.search(after):
            continue
        return int(m.group(1).replace(",", ""))
    return None


def after_refusal(text: str, sent: int | None) -> Retry | None:
    """The budget to retry a refused call with, once; None when the error is not about the budget or no budget
    it allows is worth trying (see the module's docstring)."""
    if not sent or sent <= MIN_TOKENS or not text or not NAMES_BUDGET.search(text):
        return None
    half = Retry(max(MIN_TOKENS, sent // 2), False, "half")
    if CONTEXT_REFUSAL.search(text):
        context, prompt = _first(CONTEXT_STATED, text), _first(PROMPT_STATED, text)
        if context is not None and prompt is not None:
            room = context - prompt
            return Retry(room, False, "context") if MIN_TOKENS <= room < sent else None
    limit = output_limit(text)                     # also a context refusal without both numbers
    if limit is not None:
        return Retry(limit, True, "limit") if MIN_TOKENS <= limit < sent else None
    return half
