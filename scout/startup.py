"""Q1: the startup check. Before the first step of `run` or `resume`, the model server must answer and list the
model Scout is configured to use, so a wrong `.env` fails at once with its fix instead of after a task record
was made and the first model turn timed out.

    problem = model_server_problem()      # None when the server is fine, else the cause and the fix
    answer = ask_models(settings)         # the same, by kind (scout doctor, V2 N9, reads it)
    budget = token_budget()               # the answer length the server accepts, with a note for the person

The CLI calls it through `scout.cli.startup_check`, with the drift probes of scout/doctor.py (V2 N9), which tests
(and any caller that has its own model, such as the eval runner, which builds `Scout` directly) can replace. The
key is never printed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import budgets
from .config import Settings, load_settings

CHECK_SECONDS = 20.0       # a server that does not list its models within this is not ready for a task


# Settings whose errors name them (scout/config.py); a float() error names nothing and is the request timeout.
# A new checked setting is one entry here.
SETTING_VARIABLES = ("SCOUT_ROUTER", "SCOUT_VISION_COORDS", "SCOUT_MAX_TOKENS")


def _without_keys(text: str, settings: Settings) -> str:
    """The text with every configured key removed ("none" is the placeholder for a server that wants no key). The
    longest key goes first, so a key that begins another cannot leave the rest of the longer one in view."""
    for key in sorted({settings.strata_api_key, settings.litellm_api_key} - {None, ""}, key=len, reverse=True):
        if key and key.lower() != "none" and len(key) >= 4:
            text = text.replace(key, "[key removed]")
    return text


def settings_problem(e: ValueError) -> str:
    """A bad value in .env, named by the variable it came from (a float() error names nothing: the request timeout)."""
    var = next((v for v in SETTING_VARIABLES if v in str(e)), "SCOUT_REQUEST_TIMEOUT (a number of seconds)")
    return f"the settings could not be read: {e}. Fix {var} in .env."


# What a model server's /v1/models answer was (ask_models). A new kind is one name here and its message below.
ANSWER_KINDS = ("ok", "unreachable", "timeout", "key", "error", "no-planner", "empty", "not-listed")


@dataclass(frozen=True)
class ModelsAnswer:
    """One model server's answer to the model list (V2 N9: scout doctor reads it by kind; Q1's check by message)."""
    kind: str                       # one of ANSWER_KINDS
    url: str                        # the /models URL asked
    message: str | None = None      # None when kind is ok: the cause and the fix, the keys removed
    models: tuple[str, ...] = ()    # the ids listed
    listing: list | None = None     # the entries as the server sent them (token_budget reuses them)
    cause: str = ""                 # the error's text (with what it wraps), the keys removed: read by doctor.CAUSES
    status: int | None = None       # the HTTP status of a refused answer

    @property
    def answered(self) -> bool:
        """The server answered HTTP at all (it is there), whatever it said."""
        return self.kind not in ("unreachable", "timeout")


def error_text(e: BaseException) -> str:
    """The error's message and those of the errors it wraps (an OpenAI connection error says only "Connection
    error."; the socket's reason is in what it wraps), one per line, each once."""
    seen, parts, cur = set(), [], e
    while cur is not None and id(cur) not in seen and len(parts) < 6:
        seen.add(id(cur))
        text = str(cur).strip()
        if text and text not in parts:
            parts.append(text)
        cur = cur.__cause__ or cur.__context__
    return "\n".join(parts)


def served_hint(models: list[str] | tuple[str, ...]) -> str:
    """What STRATA_MODEL would use the model served now, and whether the last passed gate was measured on it
    (evals/strata_pin.json). Scout never switches by itself (AGENTS.md rule 1: the model is pinned in .env)."""
    if not models:
        return ""
    served = models[0]
    text = f" STRATA_MODEL={served} would use the model it serves now; Scout never switches by itself."
    from . import strata_info
    pin = strata_info.load_pin() or {}
    pinned = (pin.get("fingerprint") or {}).get("model")
    if pinned and pinned != served:
        text += (f" The last passed gate ({pin.get('gate') or 'evals/strata_pin.json'}) was measured on {pinned!r}, "
                 f"not {served!r}: rerun the gates (python -m evals.run --repeats 3) before trusting results on it.")
    return text


def ask_models(settings: Settings, *, timeout: float = CHECK_SECONDS, http_client: Any = None) -> ModelsAnswer:
    """The model server's model list, judged: does it answer, accept the key, list what Scout asks for? Respects
    SCOUT_ROUTER: through LiteLLM the proxy must list the role `planner` (Scout's main loop asks for it); directly,
    Strata must list STRATA_MODEL, or only answer when STRATA_MODEL=auto."""
    from openai import OpenAI
    url = f"{settings.base_url}/models"
    litellm = settings.router == "litellm"
    url_var = "LITELLM_BASE_URL" if litellm else "STRATA_BASE_URL"
    key_var = "LITELLM_API_KEY" if litellm else "STRATA_API_KEY"
    what = "the LiteLLM proxy" if litellm else "the model server (Strata)"
    client = None
    listing = None
    try:
        client = OpenAI(base_url=settings.base_url, api_key=settings.api_key, timeout=timeout, max_retries=0,
                        **({"http_client": http_client} if http_client is not None else {}))
        raw = client.models.with_raw_response.list()
        models = [m.id for m in raw.parse().data]
        try:
            listing = raw.http_response.json().get("data")
        except Exception:  # noqa: BLE001 - only a shortcut: token_budget asks again
            listing = None
    except Exception as e:  # noqa: BLE001 - every failure is reported with its fix
        import openai
        # a server may echo the key it refused: the configured keys are taken out before anything is cut or shown
        text = _without_keys(str(e), settings)
        cause = f"{type(e).__name__}: {text.splitlines()[0][:160] if text else ''}".rstrip(": ")
        status = getattr(e, "status_code", None)
        if isinstance(e, openai.AuthenticationError | openai.PermissionDeniedError):
            kind, fix = "key", f"check {key_var} in .env (the server refused the key)"
        elif isinstance(e, openai.APITimeoutError):
            kind = "timeout"
            fix = (f"the server did not answer within {timeout:.0f}s: check that it is running and that {url_var} "
                   "in .env points at it")
        else:
            kind = "error" if isinstance(e, openai.APIStatusError) else "unreachable"
            fix = f"check that {what} is running and that {url_var} in .env points at it"
        return ModelsAnswer(kind, url, f"{what} did not answer at {url} ({cause}). Fix: {fix}.",
                            cause=_without_keys(error_text(e), settings), status=status)
    finally:
        if client is not None and http_client is None:      # our own connection pool: not kept for the whole run
            client.close()
    found = dict(url=url, models=tuple(models), listing=listing)
    if litellm:
        if "planner" not in models:
            return ModelsAnswer("no-planner", message=(
                f"the LiteLLM proxy at {url} does not list the role 'planner' (it lists: "
                f"{', '.join(models[:8]) or 'nothing'}). Fix: render and load config/litellm.template.yaml, "
                "or set SCOUT_ROUTER=direct in .env."), **found)
        return ModelsAnswer("ok", **found)
    wanted = settings.strata_model
    if not wanted or wanted == "auto":
        if not models:
            return ModelsAnswer("empty", message=(
                f"the model server at {url} lists no models. Fix: load a model in Strata, or check {url_var} in "
                ".env."), **found)
        return ModelsAnswer("ok", **found)
    if wanted not in models:
        return ModelsAnswer("not-listed", message=(
            f"the model server at {url} does not list STRATA_MODEL={wanted!r} (it lists: "
            f"{', '.join(models[:8]) or 'nothing'}). Fix: set STRATA_MODEL in .env to a listed model, or load "
            f"{wanted!r} in Strata.{served_hint(models)}"), **found)
    return ModelsAnswer("ok", **found)


def model_server_problem(settings: Settings | None = None, *, timeout: float = CHECK_SECONDS,
                         http_client: Any = None, seen: dict | None = None) -> str | None:
    """None when the model server answers and lists the configured model; otherwise one message with the cause
    and the fix (which `.env` variable, which URL was tried): ask_models' message. `seen`: a dict that gets the
    listing's entries as the server sent them (`seen["models"]`), so token_budget does not ask for them again."""
    try:
        settings = settings or load_settings()
    except ValueError as e:                                 # a bad value in .env: name the variable it came from
        return settings_problem(e)
    answer = ask_models(settings, timeout=timeout, http_client=http_client)
    if seen is not None and answer.listing is not None:
        seen["models"] = answer.listing
    return answer.message


# -- the token budget (scout/budgets.py) ---------------------------------------------------------------------------

PROBE = [{"role": "user", "content": "Reply with the single word: ready"}]


@dataclass(frozen=True)
class TokenBudget:
    tokens: int | None         # the budget a call was answered with (None: the probe did not answer)
    ceiling: int               # what the run uses (for the planner's model)
    source: str                # budgets.Ceiling.source: server, context, default, setting, refusal
    note: str                  # one line for the person
    problem: str | None = None
    failure: str = ""          # what failed, alone (the error's text, the keys removed): scout doctor reads its cause


def _cause(e: BaseException, settings: Settings | None, n: int = 120) -> str:
    """`Type: first line of the message`, the configured keys removed."""
    text = _without_keys(str(e), settings) if settings is not None else str(e)
    return f"{type(e).__name__}: {text.splitlines()[0][:n] if text else ''}".rstrip(": ")


def token_budget(settings: Settings | None = None, *, timeout: float = CHECK_SECONDS, http_client: Any = None,
                 listing: list | None = None) -> TokenBudget:
    """After the server answered (model_server_problem): the longest answer the run may ask for. The ceiling is
    read from the server once (scout/budgets.py; the run shares it in this process; `listing` is the /v1/models
    answer model_server_problem already has), then one short call is made with it for each distinct model the
    roles map to (one directly; through LiteLLM, each role's): a server that refuses it is asked once more with a
    value it accepts (LLM._create), and the value that works is reported. A server that reports no output limit
    is said so, with the default used and the setting that changes it. A problem only when even a budget the
    server should accept is refused; anything else that fails (a probe that times out, a model that cannot be
    resolved) is a note, and the run goes on with the budget unconfirmed."""
    from .config import ROLES
    from .llm import LLM
    var = budgets.SETTING
    llm = None
    try:
        settings = settings or load_settings()
        llm = LLM(settings, timeout=timeout, http_client=http_client)
        llm.use_listing(listing)                 # STRATA_MODEL=auto: the model list is not asked for again
        groups: dict[str, list[str]] = {}
        for role in ROLES:
            groups.setdefault(llm.model_for(role), []).append(role)
        results = [_probe(llm, settings, model, roles, timeout, listing, several=len(groups) > 1)
                   for model, roles in groups.items()]
    except Exception as e:  # noqa: BLE001 - the check must never stop a run that the server list let through
        cause = _cause(e, settings if isinstance(settings, Settings) else None)
        return TokenBudget(None, budgets.DEFAULT_MAX_TOKENS, "default",
                           f"the answer budget could not be checked ({cause}): the run uses the ceiling it finds "
                           f"(default {budgets.DEFAULT_MAX_TOKENS}; {var} caps it).", failure=cause)
    finally:
        if llm is not None and http_client is None:
            llm.client.close()
    problems = [r.problem for r in results if r.problem]
    first = results[0]
    note = " ".join(r.note for r in results)
    failure = "\n".join(r.failure for r in results if r.failure)
    return TokenBudget(first.tokens, first.ceiling, first.source, note, problem=problems[0] if problems else None,
                       failure=failure)


def _probe(llm: Any, settings: Settings, model: str, roles: list[str], timeout: float, listing: list | None,
           *, several: bool) -> TokenBudget:
    """One model's ceiling and one short call at it."""
    import openai
    var = budgets.SETTING
    role = roles[0]
    who = f"{model} ({', '.join(roles)})" if several else model
    llm.server_ceiling(role, listing=listing)
    before = llm.ceiling(role)
    failed = ""
    works: int | None = None
    refused, refusal = None, ""          # the budget refused first and how the retry's was read (budgets.Retry)
    try:
        from .engine import engine
        with engine().slot("startup check", wait=timeout):     # V2 N8: one of the engine's slots, as every call
            r = llm.chat(role, PROBE, max_tokens=budgets.tokens("startup-probe", llm, top=before.tokens),
                         think=False, max_retries=0)
        works, refused, refusal = r.max_tokens, getattr(r, "refused", None), getattr(r, "refusal", "")
    except (openai.BadRequestError, openai.UnprocessableEntityError) as e:
        if budgets.NAMES_BUDGET.search(budgets.error_text(e)):
            return TokenBudget(None, before.tokens, before.source, "", problem=(
                f"the model server refuses the answer budget for {who} even after a retry "
                f"({_cause(e, settings, 200)}). Fix: set {var} in .env to a number the server accepts (at least "
                f"{budgets.MIN_TOKENS})."))
        failed = _cause(e, settings)
    except openai.APITimeoutError:
        failed = (f"no answer within {timeout:.0f}s: the server may still be loading the model (the first call "
                  "after a restart is slow)")
    except Exception as e:  # noqa: BLE001 - the server answered its model list: the run goes on, unconfirmed
        failed = _cause(e, settings)
    after = llm.ceiling(role)
    if after.source == "default":
        note = (f"the model server reports no output limit for {who}: answers may use the default "
                f"{budgets.DEFAULT_MAX_TOKENS} tokens (DEFAULT_MAX_TOKENS). Set {var} in .env to a number to change "
                "it.")
    elif after.source == "context":
        note = (f"the model server reports no output limit for {who}: answers may use up to {after.tokens} tokens "
                f"(its context length, below the default {budgets.DEFAULT_MAX_TOKENS}; {var} caps it).")
    elif after.source == "setting":
        note = f"model answers for {who}: up to {after.tokens} tokens ({var}={after.tokens})."
    elif after.source == "refusal":
        note = (f"the model server refused max_tokens={before.tokens} for {who}; {after.tokens} works and is used "
                f"for this run (set {var}={after.tokens} in .env to skip the retry).")
    else:
        note = f"model answers for {who}: up to {after.tokens} tokens (the server's output limit; {var} caps it)."
    if works is not None and refusal == "context":
        note += f" This call's prompt left room for {works} (the context length bounds each call)."
    elif works is not None and refusal == "half":
        note += (f" The server refused max_tokens={refused} without stating a limit and accepted {works} for this "
                 f"call: set {var}={works} in .env to ask for that from the start (otherwise each larger call is "
                 "refused once and retried).")
    if failed:
        note += f" The probe call did not answer ({failed}): the budget is not confirmed."
    return TokenBudget(works, after.tokens, after.source, note, failure=failed)
