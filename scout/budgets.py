"""Token budgets: how long a model answer may be, per call kind, in one table.

The user's hardware runs the model at full length, so by default no answer is capped below the model's own
maximum. One setting, `SCOUT_MAX_TOKENS`:

    max        (the default) the model's own maximum output, as the server reports it for the served model
               (`server_maximum()`); a server that reports nothing usable: DEFAULT_MAX_TOKENS
    <number>   at least MIN_TOKENS: every call is capped at that number (never above the server's maximum)

Every call site takes its budget from BUDGETS (`tokens(kind, llm)`): one entry per call kind, "max" by default,
so a new call kind is one entry. A number in an entry is that call's own budget, still capped by the setting
and the server. Nothing below MIN_TOKENS (AGENTS.md §3 rule 2: the model reasons before it answers).

A server that refuses a max_tokens value (an error naming max_tokens or the context length) is retried once
(`after_refusal()`): with the largest allowed value the error states (for a context-length refusal that names
the prompt's size: the context less the prompt), else with half; never below MIN_TOKENS. An output limit learnt
that way lowers the ceiling for the rest of the process (`learn()`); a context-length one holds for that call
only, since the room left depends on the prompt.
"""

from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass
from typing import Any

SETTING = "SCOUT_MAX_TOKENS"
MAX = "max"
DEFAULT_MAX_TOKENS = 65536     # "max" when the server reports no maximum (said once by the startup check)
MIN_TOKENS = 512               # AGENTS.md §3 rule 2: never below this for a call that needs an answer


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


# -- what the server reports -------------------------------------------------------------------------------------

# Field names servers use, by meaning. A new server's field is one entry.
OUTPUT_FIELDS = ("max_output_tokens", "max_completion_tokens", "max_tokens", "max_new_tokens",
                 "n_predict")    # llama.cpp's server-wide n_predict (-1 = no limit: not usable)
CONTEXT_FIELDS = ("max_model_len", "context_length", "context_window", "max_context_length", "max_context",
                  "n_ctx", "n_ctx_train")
NESTED = ("meta", "model_info", "top_provider", "default_generation_settings", "params", "limits")


def _ints(d: Any, names: tuple[str, ...], depth: int = 0) -> list[int]:
    """The usable values of the named fields in `d` and its known sub-objects (a value below MIN_TOKENS is not
    a usable maximum: llama.cpp's n_predict -1 means "no limit")."""
    if not isinstance(d, dict) or depth > 2:
        return []
    out = [v for k in names for v in [d.get(k)] if isinstance(v, int) and not isinstance(v, bool)
           and v >= MIN_TOKENS]
    for k in NESTED:
        out += _ints(d.get(k), names, depth + 1)
    return out


def from_reports(reports: list[Any]) -> int | None:
    """The model's maximum output from what the server reported (a /v1/models entry, llama.cpp-style /props and
    /health, LiteLLM's /model/info entry): the largest output field, never more than the smallest context
    length; with no output field, the context length; None when nothing is usable."""
    outputs = [n for r in reports for n in _ints(r, OUTPUT_FIELDS)]
    contexts = [n for r in reports for n in _ints(r, CONTEXT_FIELDS)]
    if outputs:
        return min([max(outputs), *contexts]) if contexts else max(outputs)
    return min(contexts) if contexts else None


class Unreachable(Exception):
    """No request for the server's maximum got an answer (an outage, not "nothing reported"): not cached."""


def server_maximum(client: Any, base_url: str, model: str, *, litellm: bool = False,
                   timeout: float = 10.0) -> int | None:
    """Ask the server what the served model's maximum output is. Every request goes through `client` (the run's
    own OpenAI client, so a test's fake transport serves it). A path the server does not serve, or a field it
    does not give, is "nothing reported" (None); Unreachable when no request was answered at all."""
    import openai
    try:
        c = client.with_options(max_retries=0, timeout=timeout)
    except Exception:  # noqa: BLE001 - a client without the API (a test double): nothing reported
        return None
    root = base_url.rstrip("/").removesuffix("/v1")
    reports: list[Any] = []
    answered = [False]

    def get(url: str) -> Any:
        try:
            out = c.get(url, cast_to=object)
            answered[0] = True
            return out
        except openai.APIStatusError:           # the server answered: it does not serve this path
            answered[0] = True
            return None
        except Exception:  # noqa: BLE001 - no answer (connection, timeout) or not JSON
            return None

    listing = get(base_url.rstrip("/") + "/models")
    entries = listing.get("data") if isinstance(listing, dict) else None
    if isinstance(entries, list):
        reports += [e for e in entries if isinstance(e, dict) and e.get("id") == model]
    if litellm:
        info = get(root + "/model/info")
        data = info.get("data") if isinstance(info, dict) else None
        if isinstance(data, list):
            reports += [e for e in data if isinstance(e, dict) and e.get("model_name") == model]
    else:
        reports += [r for r in (get(root + "/props"), get(root + "/health")) if isinstance(r, dict)]
    if not answered[0]:
        raise Unreachable(base_url)
    return from_reports(reports)


# -- the ceiling, cached for the process (one run) ------------------------------------------------------------------

@dataclass(frozen=True)
class Ceiling:
    tokens: int
    source: str                # "server", "default" (the server reported nothing), "setting", "refusal"


_KNOWN: dict[tuple[str, str], Ceiling] = {}
_LOCK = threading.Lock()


def known(key: tuple[str, str]) -> Ceiling | None:
    with _LOCK:
        return _KNOWN.get(key)


def remember(key: tuple[str, str], ceiling: Ceiling) -> Ceiling:
    with _LOCK:
        return _KNOWN.setdefault(key, ceiling)


def learn(key: tuple[str, str], tokens: int) -> None:
    """A refusal showed the server's output limit is `tokens`: the ceiling for the rest of the process."""
    with _LOCK:
        old = _KNOWN.get(key)
        if old is None or tokens < old.tokens:
            _KNOWN[key] = Ceiling(tokens, "refusal")


def forget() -> None:
    """Tests: start from nothing known."""
    with _LOCK:
        _KNOWN.clear()


def resolve(reported: int | None) -> Ceiling:
    """The server's own ceiling: what it reported, else DEFAULT_MAX_TOKENS."""
    return Ceiling(reported, "server") if reported is not None else Ceiling(DEFAULT_MAX_TOKENS, "default")


def capped(c: Ceiling, cap: int | None) -> Ceiling:
    """`c` under the setting (None = max: no cap)."""
    return Ceiling(cap, "setting") if cap is not None and cap < c.tokens else c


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


def tokens(kind: str, llm: Any) -> int:
    """The budget of one call of `kind` (a key of BUDGETS) through `llm`."""
    b = BUDGETS[kind]
    top = ceiling(llm, b.role)
    return top if b.tokens == MAX else max(MIN_TOKENS, min(int(b.tokens), top))


# -- a refused budget ---------------------------------------------------------------------------------------------

NAMES_BUDGET = re.compile(r"max_tokens|max_completion_tokens|max_new_tokens|n_predict|context[ _]length|"
                          r"context window|maximum context|max_model_len|max_output_tokens", re.I)
CONTEXT_AND_PROMPT = re.compile(r"maximum context length is (\d+).*?(\d+) (?:tokens )?in the (?:messages|prompt|input)",
                                re.I | re.S)


@dataclass(frozen=True)
class Retry:
    tokens: int
    lasting: bool              # an output limit (kept for the process) or the room one prompt leaves (this call)


def after_refusal(text: str, sent: int | None) -> Retry | None:
    """The budget to retry a refused call with, once; None when the error is not about the budget or the budget
    cannot go lower."""
    if not sent or sent <= MIN_TOKENS or not NAMES_BUDGET.search(text or ""):
        return None
    m = CONTEXT_AND_PROMPT.search(text)
    if m:
        room = int(m.group(1)) - int(m.group(2))
        if MIN_TOKENS <= room < sent:
            return Retry(room, False)
    stated = [n for n in (int(x) for x in re.findall(r"(?<![\w.])(\d{3,9})(?![\w.])", text))
              if MIN_TOKENS <= n < sent]
    if stated:
        return Retry(max(stated), True)
    return Retry(max(MIN_TOKENS, sent // 2), True)
