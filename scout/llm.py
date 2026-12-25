"""Role-based access to the model layer.

Agents never name a model. They ask for a role (planner, browser, vision,
extractor). In "direct" mode every role resolves to the one model the run uses
(V2 N10, scout/models.py: STRATA_MODEL when it is served, else the pick of
models.PICK_RULES); in "litellm" mode the role name itself is sent and the
proxy maps it. When the model goes away mid-run, the next call picks again
(`_model_gone`, `switch_from`), every role at once: each candidate's abilities are
probed pinned to it (`pinned`: no switch inside a probe), and the new model is
used by any call only once it passed (a model the server just rejected, or one that
failed its probe, is not picked again in that switch; at most SWITCH_CANDIDATES).

Answers are not capped below the model's own maximum unless SCOUT_MAX_TOKENS says so (scout/budgets.py): a call
with no max_tokens gets the ceiling (`max_output`), a call with one gets at most the ceiling, and a server that
refuses the budget is asked once more with one it accepts.
"""

from __future__ import annotations

import openai

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable

from openai import OpenAI

from . import budgets, models
from .config import ROLES, Settings, load_settings


SWITCH_CANDIDATES = 3          # models one switch may try (each probed first) before the run pauses


def _holds_image(messages: list) -> bool:
    for m in messages or ():
        content = m.get("content") if isinstance(m, dict) else None
        if isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in content):
            return True
    return False


@dataclass
class ChatResult:
    message: Any                  # openai ChatCompletionMessage
    latency_s: float
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    raw: Any = field(default=None, repr=False)
    max_tokens: int | None = None             # the budget the server accepted for this call
    refused: int | None = None                # the budget the server refused first, when it did (one retry)
    refusal: str = ""                         # how the retry's budget was read: budgets.Retry.kind

    @property
    def text(self) -> str:
        return self.message.content or ""

    @property
    def tool_calls(self) -> list:
        return list(self.message.tool_calls or [])


class LLM:
    def __init__(self, settings: Settings | None = None, *, timeout: float | None = None, http_client: Any = None):
        self.settings = settings or load_settings()
        self.client = OpenAI(
            base_url=self.settings.base_url,
            api_key=self.settings.api_key,
            timeout=self.settings.request_timeout if timeout is None else timeout,
            max_retries=1,
            **({"http_client": http_client} if http_client is not None else {}),
        )
        self._resolved_model: str | None = None
        self.abilities: Any = None                  # V2 N10: models.Abilities of the model in use (models.prepare)
        self.on_model_change: Any = None            # (old, new, note) -> None: told when the model is picked again
        self.model_notes: list[str] = []            # what was said about the model this client uses (one per pick)
        self._told = 0                              # how many of them were taken (take_notes)
        self._switch = threading.RLock()            # one switch at a time; a call that meets one waits for it
        self._local = threading.local()             # this thread's pin (a probe) and rebuild flag (`pinned`, ...)
        self.answered: dict[str, int] = {}          # model sent -> calls it answered (not probes; directly only)
        self._count = threading.Lock()

    # -- token budgets (scout/budgets.py) -----------------------------------------------------------------
    def _budget_key(self, role: str) -> tuple[str, str]:
        return (self.settings.base_url, self.model_for(role))

    def _info_timeout(self) -> float:
        return min(budgets.INFO_SECONDS, self.settings.request_timeout)

    def _lists_for_model(self) -> bool:
        """STRATA_MODEL=auto, directly, and not resolved yet: the model is the first one the server lists."""
        configured = self.settings.strata_model
        return (self.settings.router != "litellm" and self._resolved_model is None
                and (not configured or configured == "auto"))

    def use_listing(self, listing: list | None) -> None:
        """STRATA_MODEL=auto: the model is the pick (models.PICK_RULES) from a /v1/models answer already in hand
        (the startup check's), so it is not asked for again."""
        if self._lists_for_model() and isinstance(listing, list):
            self._use_pick(models.pick(self.settings.strata_model, listing))

    def _use_pick(self, p: "models.Pick | None") -> None:
        if p is not None:
            self._resolved_model = p.model
            if p.switched:
                self.model_notes.append(p.note(self.settings.base_url))

    def server_ceiling(self, role: str = "planner", *, listing: list | None = None) -> "budgets.Ceiling":
        """The served model's ceiling (an explicit output limit the server reports, else the default; never above
        its context length; lowered by a refusal), asked once per process and model. A server that gives no
        answer about its limits now (or, with STRATA_MODEL=auto, about its models) gives the default, uncached,
        and is not asked again for budgets.UNREACHABLE_SECONDS: the call itself then meets the outage under its
        caller's retry policy, without waiting on these requests each time. Every request made here has no retry
        of its own and at most budgets.INFO_SECONDS (or the request timeout, when shorter). `listing`: a
        /v1/models answer already in hand (the startup check's)."""
        if role not in ROLES:
            return budgets.resolve(None)             # the call itself says why (model_for)
        self.use_listing(listing)
        if self._lists_for_model():
            pending = (self.settings.base_url, "")      # the model is not known yet
            found = budgets.known(pending)
            if found is not None:
                return found
            try:
                entries = models.listing(self.client, self._info_timeout())
            except Exception:  # noqa: BLE001 - no answer about the models: the call will say why
                return budgets.unreachable(pending, budgets.resolve(None))
            chosen = models.pick(self.settings.strata_model, entries)
            if chosen is None:
                return budgets.unreachable(pending, budgets.resolve(None))
            self._use_pick(chosen)
        key = self._budget_key(role)
        found = budgets.known(key)
        if found is None:
            try:
                reported = budgets.server_maximum(self.client, self.settings.base_url, key[1],
                                                  litellm=self.settings.router == "litellm",
                                                  timeout=self._info_timeout(), listing=listing)
            except budgets.Unreachable as e:
                return budgets.unreachable(key, budgets.resolve(e.partial))
            found = budgets.remember(key, budgets.resolve(reported))
        return found

    def ceiling(self, role: str = "planner") -> "budgets.Ceiling":
        """The ceiling under the setting (SCOUT_MAX_TOKENS), with where it came from."""
        return budgets.capped(self.server_ceiling(role), getattr(self.settings, "max_tokens", None))

    def max_output(self, role: str = "planner") -> int:
        """The largest budget a call for `role` may have."""
        return self.ceiling(role).tokens

    # -- V2 N10: a probe's pin and the caller that rebuilds ---------------------------------------------------------
    @contextmanager
    def pinned(self, model: str):
        """In this thread, every role sends `model` and a call whose model goes away is never switched (a probe of
        `model`: its caller decides what to do). Nothing for LiteLLM (the template decides)."""
        if self.settings.router == "litellm":
            yield
            return
        before = getattr(self._local, "pin", None)
        self._local.pin = model
        try:
            yield
        finally:
            self._local.pin = before

    def _pin(self) -> str | None:
        return getattr(self._local, "pin", None) if self.settings.router != "litellm" else None

    @contextmanager
    def rebuilt_on_switch(self):
        """In this thread, a call whose model goes away raises models.ModelSwitched once the new model is published,
        instead of being resent as it was (the planner turn: its messages and budget depend on the model)."""
        before = getattr(self._local, "rebuild", False)
        self._local.rebuild = True
        try:
            yield
        finally:
            self._local.rebuild = before

    def image_call(self, build: Callable[[], Any]) -> Any:
        """Build a coordinate-dependent call again once if the model changed, including while queued for a slot.
        Never hold the switch lock across the wrapper's slot acquisition. Pinned coordinate probes stay pinned."""
        if self._pin() is not None or self.settings.router == "litellm":
            return build()

        def attempt(previous: models.ModelSwitched | None = None):
            with self._switch:
                if previous is not None and not self._reads_images():
                    raise previous
                expected = self.model_for("vision")
            before = getattr(self._local, "expected", None)
            self._local.expected = expected
            try:
                with self.rebuilt_on_switch():
                    return build()
            finally:
                self._local.expected = before

        try:
            return attempt()
        except models.ModelSwitched as changed:
            return attempt(changed)

    # -- model resolution -------------------------------------------------
    def list_models(self) -> list[str]:
        return [m.id for m in self.client.models.list().data]

    def take_notes(self) -> list[str]:
        """The notes about the model not taken yet (each is told once: Scout._prepare_model, _model_changed)."""
        with self._switch:
            new, self._told = self.model_notes[self._told:], len(self.model_notes)
        return new

    def pick_model(self) -> str | None:
        """V2 N10: the model asked of the server now (one model list): STRATA_MODEL when it is served, else the pick
        of models.PICK_RULES, used by every role from now on. Returns the pick's note (None when STRATA_MODEL is
        served, and through LiteLLM, where the template decides). For callers that make no startup check (the eval
        runners); NoModelServed when nothing is listed."""
        if self.settings.router == "litellm":
            return None
        chosen = models.pick(self.settings.strata_model, models.listing(self.client, self._info_timeout()))
        if chosen is None:
            raise models.NoModelServed(f"No models listed at {self.settings.base_url}/models")
        self._resolved_model = None
        self._use_pick(chosen)
        return chosen.note(self.settings.base_url) if chosen.switched else None

    def current_model(self) -> str | None:
        """The model every role uses now (directly); None before it is known, and through LiteLLM."""
        return None if self.settings.router == "litellm" else self._resolved_model

    def model_for(self, role: str) -> str:
        if role not in ROLES:
            raise ValueError(f"Unknown role {role!r}; expected one of {ROLES}")
        if self.settings.router == "litellm":
            return role
        pin = self._pin()
        if pin is not None:
            return pin                                  # a probe of this model, in this thread
        if self._resolved_model is None:
            configured = self.settings.strata_model
            if configured and configured != "auto":
                self._resolved_model = configured       # the startup check put the pick here when it was not served
            else:
                chosen = models.pick(configured, models.listing(self.client, self.settings.request_timeout))
                if chosen is None:
                    raise models.NoModelServed(f"No models listed at {self.settings.base_url}/models")
                self._use_pick(chosen)
        return self._resolved_model

    # -- calls ------------------------------------------------------------
    def chat(
        self,
        role: str,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        tool_choice: str | dict | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        think: bool | None = None,
        max_retries: int | None = None,
        **extra: Any,
    ) -> ChatResult:
        """think=False asks the server to skip the model's reasoning (Qwen-style chat_template_kwargs), for
        calls that need a quick judgement rather than deliberation; a server that rejects it gets a plain call.
        max_retries overrides the client's own retry for this call: a caller that retries itself (the planner
        turn, Scout._model_turn) passes 0, so a timed-out request is not repeated twice over (rule 15).
        max_tokens: None = the ceiling (the model's maximum, or SCOUT_MAX_TOKENS); a number is kept below it, and
        a number below budgets.MIN_TOKENS is refused (AGENTS.md §3 rule 2: the model reasons first)."""
        if max_tokens is not None and max_tokens < budgets.MIN_TOKENS:
            raise ValueError(f"max_tokens={max_tokens} is below {budgets.MIN_TOKENS}: the model reasons before it "
                             "answers and would return an empty answer (AGENTS.md §3 rule 2)")
        if think is not None:
            body = dict(extra.pop("extra_body", None) or {})
            body["chat_template_kwargs"] = {**body.get("chat_template_kwargs", {}), "enable_thinking": think}
            try:
                return self.chat(role, messages, tools=tools, tool_choice=tool_choice, temperature=temperature,
                                 max_tokens=max_tokens, max_retries=max_retries, extra_body=body, **extra)
            except openai.BadRequestError as e:
                if budgets.NAMES_BUDGET.search(budgets.error_text(e)):   # the budget, not the flag: retried once
                    raise
        if self._pin() is None:
            with self._switch:                          # a switch in progress: its model, once it passed its probe
                model = self.model_for(role)
                expected = getattr(self._local, "expected", None)
                if expected is not None and expected != model:
                    raise models.ModelSwitched(expected, model)
        else:
            model = self.model_for(role)
        # A concurrent switch may publish a different model while we look up limits.
        with self.pinned(model):
            top = self.max_output(role)
        kwargs: dict[str, Any] = dict(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=top if max_tokens is None else min(max_tokens, top),
            **extra,
        )
        if tools:
            kwargs["tools"] = tools
            if tool_choice is not None:
                kwargs["tool_choice"] = tool_choice
        t0 = time.perf_counter()
        client = self.client if max_retries is None else self.client.with_options(max_retries=max_retries)
        try:
            resp, kwargs, retry = self._create(client, kwargs)
        except openai.APIStatusError as e:
            sent = kwargs["model"]
            now = self._model_gone(e, sent)
            if now is None:
                raise
            if getattr(self._local, "rebuild", False) or (_holds_image(messages) and not self._reads_images()):
                raise models.ModelSwitched(sent, now) from e     # built for the old model: the caller builds again
            with self.pinned(now):
                top = self.max_output(role)
            kwargs = {**kwargs, "model": now,           # the same call, once, on the model picked now
                      "max_tokens": top if max_tokens is None else min(max_tokens, top)}
            resp, kwargs, retry = self._create(client, kwargs)
        if self._pin() is None and self.settings.router != "litellm":
            with self._count:
                self.answered[kwargs["model"]] = self.answered.get(kwargs["model"], 0) + 1
        latency = time.perf_counter() - t0
        usage = getattr(resp, "usage", None)
        return ChatResult(
            message=resp.choices[0].message,
            latency_s=latency,
            prompt_tokens=getattr(usage, "prompt_tokens", None),
            completion_tokens=getattr(usage, "completion_tokens", None),
            raw=resp,
            max_tokens=kwargs.get("max_tokens"),
            refused=retry[0] if retry else None,
            refusal=retry[1].kind if retry else "",
        )

    def _reads_images(self) -> bool:
        """The model in use reads images, unless its abilities say definitely not (probed or cached)."""
        ab = self.abilities
        if ab is None or ab.sources.get("images") not in ("probed", "cached"):
            return True
        return ab.get("images") is not False

    def _model_gone(self, e: BaseException, sent: str) -> str | None:
        """V2 N10: the server says the model sent is not served (models.gone). Directly, the model is picked again
        (`switch_from`), for every role at once; returns the model to send the call to. None: not a model that went
        away (the error stands), through LiteLLM, or a probe (pinned: it never switches). Nothing usable served:
        models.NoModel (the agent pauses the task, model-timeout)."""
        if self.settings.router == "litellm" or self._pin() is not None or not models.gone(e):
            return None
        return self.switch_from(sent, e)

    def switch_from(self, sent: str, cause: BaseException | None = None) -> str:
        """The model `sent` is not served: the next one by models.PICK_RULES (STRATA_MODEL first), never `sent`
        itself nor a candidate this switch rejected, each assessed first (models.assess: probed pinned to it, no
        switch inside), at most SWITCH_CANDIDATES. The model is published (used by every call, its abilities applied,
        a note made: `model_notes`, `on_model_change`) only once it passed; until then other calls wait for the
        switch (`chat`) or meet the old model's error and wait here. A switch another call made already is used as
        it is."""
        with self._switch:
            if self._resolved_model is not None and self._resolved_model != sent:
                return self._resolved_model           # another call of this run switched already
            try:
                entries = models.listing(self.client, self._info_timeout())
            except Exception as err:  # noqa: BLE001 - no list now: the model is gone and nothing says what is served
                raise models.NoModelServed(f"the model {sent} is no longer served at {self.settings.base_url} and "
                                           f"the model list did not answer ({type(err).__name__})") from cause
            rejected: list[str] = [sent]
            last: BaseException | None = None
            chosen = ab = None
            for _ in range(SWITCH_CANDIDATES):
                chosen = models.pick(self.settings.strata_model, entries, exclude=rejected)
                if chosen is None:
                    break
                try:
                    ab = models.assess(self, chosen.model)
                    break
                except (models.CandidateGone, models.ModelUnusable) as err:
                    rejected.append(chosen.model)
                    last, chosen = err, None
            if chosen is None or ab is None:
                if isinstance(last, models.ModelUnusable):
                    raise last
                if not models.offers(entries):
                    raise models.NoModelServed(f"the model {sent} is no longer served at {self.settings.base_url}, "
                                               "and the server lists no model now: load one there") from cause
                raise models.NoModelServed(
                    f"the model {sent} is no longer served at {self.settings.base_url}, and no model it lists could be "
                    f"used (tried {', '.join(rejected[1:]) or 'none'}): load one there") from cause
            self._resolved_model = chosen.model
            models.apply(self, ab)                       # its abilities and its vision convention
            note = (f"the model {sent} is no longer served at {self.settings.base_url}: this run now uses "
                    f"{chosen.model} ({chosen.why}); every role uses it. Set STRATA_MODEL={chosen.model} in .env to "
                    "make it permanent.")
            self.model_notes.append(note)
        if callable(self.on_model_change):
            self.on_model_change(sent, chosen.model, note)
        return chosen.model

    def _create(self, client: Any, kwargs: dict) -> tuple[Any, dict, tuple | None]:
        """One request. A server that refuses the budget is asked once more with the budget
        `budgets.after_refusal` reads from the phrasing of its error; an output limit learnt so is the ceiling from
        then on. Any other error, a refusal with no budget worth trying, or a second refusal, is raised. The third
        value is (the budget refused, the budgets.Retry) when a refusal was retried, else None."""
        try:
            return client.chat.completions.create(**kwargs), kwargs, None
        except (openai.BadRequestError, openai.UnprocessableEntityError) as e:
            retry = budgets.after_refusal(budgets.error_text(e), kwargs.get("max_tokens"))
            if retry is None:
                raise
        refused = kwargs.get("max_tokens")
        kwargs = {**kwargs, "max_tokens": retry.tokens}
        resp = client.chat.completions.create(**kwargs)
        if retry.lasting:
            budgets.learn((self.settings.base_url, kwargs["model"]), retry.tokens)
        return resp, kwargs, (refused, retry)
