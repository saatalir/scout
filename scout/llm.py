"""Role-based access to the model layer.

Agents never name a model. They ask for a role (planner, browser, vision,
extractor). In "direct" mode every role resolves to the model Strata serves;
in "litellm" mode the role name itself is sent and the proxy maps it.

Answers are not capped below the model's own maximum unless SCOUT_MAX_TOKENS says so (scout/budgets.py): a call
with no max_tokens gets the ceiling (`max_output`), a call with one gets at most the ceiling, and a server that
refuses the budget is asked once more with one it accepts.
"""

from __future__ import annotations

import openai

import time
from dataclasses import dataclass, field
from typing import Any

from openai import OpenAI

from . import budgets
from .config import ROLES, Settings, load_settings


@dataclass
class ChatResult:
    message: Any                  # openai ChatCompletionMessage
    latency_s: float
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    raw: Any = field(default=None, repr=False)
    max_tokens: int | None = None             # the budget the server accepted for this call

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

    # -- token budgets (scout/budgets.py) -----------------------------------------------------------------
    def _budget_key(self, role: str) -> tuple[str, str]:
        return (self.settings.base_url, self.model_for(role))

    def server_ceiling(self, role: str = "planner", *, listing: list | None = None) -> "budgets.Ceiling":
        """The served model's ceiling (an explicit output limit the server reports, else the default; never above
        its context length; lowered by a refusal), asked once per process and model. A server that gives no
        answer about its limits now (or a model that cannot be resolved yet) gives the default, uncached, and is
        not asked again for budgets.UNREACHABLE_SECONDS: the call itself then meets the outage under its
        caller's retry policy, without waiting on these requests each time. `listing`: a /v1/models answer
        already in hand (the startup check's)."""
        try:
            key = self._budget_key(role)
        except Exception:  # noqa: BLE001 - STRATA_MODEL=auto and the listing failed: the call will say why
            return budgets.resolve(None)
        found = budgets.known(key)
        if found is None:
            try:
                reported = budgets.server_maximum(self.client, self.settings.base_url, key[1],
                                                  litellm=self.settings.router == "litellm",
                                                  timeout=min(budgets.INFO_SECONDS, self.settings.request_timeout),
                                                  listing=listing)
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

    # -- model resolution -------------------------------------------------
    def list_models(self) -> list[str]:
        return [m.id for m in self.client.models.list().data]

    def model_for(self, role: str) -> str:
        if role not in ROLES:
            raise ValueError(f"Unknown role {role!r}; expected one of {ROLES}")
        if self.settings.router == "litellm":
            return role
        if self._resolved_model is None:
            configured = self.settings.strata_model
            if configured and configured != "auto":
                self._resolved_model = configured
            else:
                models = self.list_models()
                if not models:
                    raise RuntimeError(f"No models listed at {self.settings.base_url}/models")
                self._resolved_model = models[0]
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
        top = self.max_output(role)
        kwargs: dict[str, Any] = dict(
            model=self.model_for(role),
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
        resp, kwargs = self._create(client, kwargs, role)
        latency = time.perf_counter() - t0
        usage = getattr(resp, "usage", None)
        return ChatResult(
            message=resp.choices[0].message,
            latency_s=latency,
            prompt_tokens=getattr(usage, "prompt_tokens", None),
            completion_tokens=getattr(usage, "completion_tokens", None),
            raw=resp,
            max_tokens=kwargs.get("max_tokens"),
        )

    def _create(self, client: Any, kwargs: dict, role: str) -> tuple[Any, dict]:
        """One request. A server that refuses the budget is asked once more with the budget
        `budgets.after_refusal` reads from the phrasing of its error; an output limit learnt so is the ceiling from
        then on. Any other error, a refusal with no budget worth trying, or a second refusal, is raised."""
        try:
            return client.chat.completions.create(**kwargs), kwargs
        except (openai.BadRequestError, openai.UnprocessableEntityError) as e:
            retry = budgets.after_refusal(budgets.error_text(e), kwargs.get("max_tokens"))
            if retry is None:
                raise
        kwargs = {**kwargs, "max_tokens": retry.tokens}
        resp = client.chat.completions.create(**kwargs)
        if retry.lasting:
            budgets.learn(self._budget_key(role), retry.tokens)
        return resp, kwargs
