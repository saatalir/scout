"""Token budgets (scout/budgets.py): the model's own maximum by default (SCOUT_MAX_TOKENS), one table per call
kind, the refusal fallback, and what the startup check says."""

from __future__ import annotations

import ast
import json
import re

import httpx
import openai
import pytest

import scout.cli
from scout import budgets, config, startup
from scout.config import ROOT, Settings
from scout.llm import LLM

MODEL = "the-model"
REAL_STARTUP_CHECK = scout.cli.startup_check       # taken at import, before conftest replaces it for each test


def settings(**kw) -> Settings:
    base = dict(strata_base_url="http://model.invalid/v1", strata_api_key="sk-secret-123", strata_model=MODEL,
                router="direct", litellm_base_url="http://proxy.invalid/v1", litellm_api_key="sk-proxy-456",
                request_timeout=30.0)
    return Settings(**{**base, **kw})


def answer(text: str = "ready") -> httpx.Response:
    return httpx.Response(200, json={"id": "c", "object": "chat.completion", "created": 0, "model": MODEL,
                                     "choices": [{"index": 0, "finish_reason": "stop",
                                                  "message": {"role": "assistant", "content": text}}]})


def refusal(message: str) -> httpx.Response:
    return httpx.Response(400, json={"error": {"message": message, "type": "invalid_request_error",
                                               "param": "max_tokens"}})


class Server:
    """A model server: `entry` is merged into the model's /v1/models entry, `props` (llama.cpp-style) and
    `info` (LiteLLM /model/info entries) are served when given; `limit` refuses any larger max_tokens with
    `message` (formatted with the limit); every request is kept."""

    def __init__(self, entry: dict | None = None, *, props: dict | None = None, info: list | None = None,
                 limit: int | None = None, message: str = "max_tokens must be at most {limit}"):
        self.entry, self.props, self.info, self.limit, self.message = entry or {}, props, info, limit, message
        self.requests: list[tuple[str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        self.requests.append((path, body))
        if path.endswith("/models"):
            return httpx.Response(200, json={"object": "list", "data": [
                {"id": "other", "object": "model", "max_model_len": 999999},
                {"id": MODEL, "object": "model", **self.entry}]})
        if path == "/props" and self.props is not None:
            return httpx.Response(200, json=self.props)
        if path == "/model/info" and self.info is not None:
            return httpx.Response(200, json={"data": self.info})
        if path.endswith("/chat/completions"):
            if self.limit is not None and body.get("max_tokens", 0) > self.limit:
                return refusal(self.message.format(limit=self.limit, sent=body.get("max_tokens")))
            return answer()
        return httpx.Response(404, json={"error": "not found"})

    def sent(self) -> list[int]:
        return [b.get("max_tokens") for p, b in self.requests if p.endswith("/chat/completions")]

    def info_gets(self) -> int:
        return sum(1 for p, _ in self.requests if not p.endswith("/chat/completions"))


def llm_for(server: Server, **kw) -> LLM:
    return LLM(settings(**kw), http_client=httpx.Client(transport=httpx.MockTransport(server)))


def ask(llm: LLM, **kw):
    return llm.chat("planner", [{"role": "user", "content": "hi"}], **kw)


# -- the setting ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, want", [(None, None), ("", None), ("max", None), (" MAX ", None), ("16384", 16384),
                                       ("512", 512), ("65_536", 65536)])
def test_the_setting(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv("SCOUT_MAX_TOKENS", raising=False)
    else:
        monkeypatch.setenv("SCOUT_MAX_TOKENS", raw)
    assert budgets.setting() == want


@pytest.mark.parametrize("raw, words", [("lots", "'max' or a number"), ("4k", "'max' or a number"),
                                        ("511", "at least 512"), ("0", "at least 512"), ("-1", "at least 512")])
def test_a_bad_setting_is_refused_with_its_fix(monkeypatch, tmp_path, raw, words):
    with pytest.raises(ValueError) as e:
        budgets.setting(raw)
    assert "SCOUT_MAX_TOKENS" in str(e.value) and words in str(e.value) and "Fix: set SCOUT_MAX_TOKENS" in str(e.value)
    monkeypatch.setenv("SCOUT_MAX_TOKENS", raw)
    with pytest.raises(ValueError):
        config.load_settings(tmp_path / "none.env")
    assert "Fix SCOUT_MAX_TOKENS in .env" in startup.model_server_problem()


def test_the_setting_reaches_the_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("SCOUT_MAX_TOKENS", "8192")
    assert config.load_settings(tmp_path / "none.env").max_tokens == 8192
    monkeypatch.setenv("SCOUT_MAX_TOKENS", "max")
    assert config.load_settings(tmp_path / "none.env").max_tokens is None


# -- the server's maximum ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("entry, props, want", [
    ({"max_model_len": 32768}, None, 32768),                                         # vLLM
    ({"max_completion_tokens": 8192, "context_length": 131072}, None, 8192),          # an output limit
    ({"max_output_tokens": 200000, "context_length": 32768}, None, 32768),           # never past the context
    ({"top_provider": {"max_completion_tokens": 16000, "context_length": 64000}}, None, 16000),
    ({"meta": {"n_ctx_train": 262144}}, {"default_generation_settings": {"n_ctx": 40960,
                                                                         "params": {"n_predict": -1}}}, 40960),
    ({}, {"default_generation_settings": {"n_ctx": 40960, "params": {"n_predict": 20000}}}, 20000),
])
def test_the_server_reported_maximum_is_used(entry, props, want):
    server = Server(entry, props=props)
    llm = llm_for(server)
    assert llm.ceiling().source == "server" and llm.max_output() == want
    ask(llm)
    assert server.sent() == [want]


def test_litellm_reports_through_model_info():
    server = Server(info=[{"model_name": "planner", "model_info": {"max_output_tokens": 12000,
                                                                  "max_input_tokens": 128000}}])
    llm = llm_for(server, router="litellm")
    ask(llm)
    assert server.sent() == [12000]


def test_the_default_when_the_server_reports_nothing():
    server = Server({"context_length": 100})                       # below 512: not a usable maximum
    llm = llm_for(server)
    assert (llm.ceiling().tokens, llm.ceiling().source) == (budgets.DEFAULT_MAX_TOKENS, "default")
    ask(llm)
    assert server.sent() == [65536] and budgets.DEFAULT_MAX_TOKENS == 65536


def test_the_ceiling_is_asked_once_per_run():
    server = Server({"max_model_len": 32768})
    llm = llm_for(server)
    ask(llm)
    gets = server.info_gets()
    ask(llm)
    llm_for(server).max_output()                                    # another client in the same run: known
    assert server.info_gets() == gets and server.sent() == [32768, 32768]


def test_a_number_caps_every_call(monkeypatch):
    server = Server({"max_model_len": 32768})
    llm = llm_for(server, max_tokens=4096)
    ask(llm)
    ask(llm, max_tokens=24000)
    ask(llm, max_tokens=1000)                                        # below the cap: kept
    assert server.sent() == [4096, 4096, 1000] and llm.ceiling().source == "setting"
    big = Server({"max_model_len": 32768})
    ask(llm_for(big, strata_base_url="http://other.invalid/v1", max_tokens=100000))
    assert big.sent() == [32768]                                    # never above the server's maximum


def test_every_call_kind_gets_the_ceiling_by_default_and_a_number_is_kept_below_it(monkeypatch):
    llm = llm_for(Server({"max_model_len": 32768}))
    assert all(budgets.tokens(kind, llm) == 32768 for kind in budgets.BUDGETS)
    monkeypatch.setitem(budgets.BUDGETS, "verify", budgets.Budget("extractor", 50000))
    assert budgets.tokens("verify", llm) == 32768
    monkeypatch.setitem(budgets.BUDGETS, "verify", budgets.Budget("extractor", 2048))
    assert budgets.tokens("verify", llm) == 2048


def test_a_test_double_gets_the_setting_or_the_default(monkeypatch):
    class Double:
        def chat(self, *a, **kw):
            raise AssertionError
    assert budgets.tokens("planner-turn", Double()) == budgets.DEFAULT_MAX_TOKENS
    monkeypatch.setenv("SCOUT_MAX_TOKENS", "3000")
    assert budgets.tokens("planner-turn", Double()) == 3000


# -- the table is the only source ------------------------------------------------------------------------------

def test_no_literal_max_tokens_number_is_left_in_scout():
    """Every call site takes its budget from budgets.BUDGETS: no max_tokens= with a number in it, no token budget
    constant outside scout/budgets.py, and LLM.chat's own default is the setting (None: the ceiling)."""
    import inspect
    found = []
    for path in sorted((ROOT / "scout").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "max_tokens":
                if any(isinstance(n, ast.Constant) and isinstance(n.value, int) for n in ast.walk(node.value)):
                    found.append(f"{path.name}:{node.value.lineno}")
        if path.name == "budgets.py":
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"tokens?\b.*=\s*\d{3,}|_TOKENS\s*=\s*\d|budget\s*=.*\b\d{3,}\b", line, re.I):
                found.append(f"{path.name}:{n}: {line.strip()}")
    assert not found, found
    assert inspect.signature(LLM.chat).parameters["max_tokens"].default is None


def test_every_call_kind_in_the_table_is_used_and_valid():
    source = "\n".join(p.read_text() for p in (ROOT / "scout").rglob("*.py") if p.name != "budgets.py")
    for kind, b in budgets.BUDGETS.items():
        assert f'"{kind}"' in source, f"budget {kind!r} is used by no call site"
        assert b.role in config.ROLES
        assert b.tokens == budgets.MAX or (isinstance(b.tokens, int) and b.tokens >= budgets.MIN_TOKENS)


# -- a refused budget ----------------------------------------------------------------------------------------------

def test_a_refused_budget_is_retried_once_with_the_value_the_error_states():
    server = Server(limit=8192)
    llm = llm_for(server)
    r = ask(llm)
    assert r.text == "ready" and r.max_tokens == 8192
    assert server.sent() == [65536, 8192]
    ask(llm)                                                           # learnt: no second refusal
    assert server.sent() == [65536, 8192, 8192] and llm.ceiling().source == "refusal"


def test_a_refusal_without_a_number_is_retried_with_half():
    server = Server(limit=40000, message="max_tokens is too large for this server")
    r = ask(llm_for(server))
    assert server.sent() == [65536, 32768] and r.max_tokens == 32768


def test_a_context_length_refusal_leaves_room_for_the_prompt_for_that_call_only():
    msg = ("This model's maximum context length is 32768 tokens. However, you requested 65600 tokens (64 in the "
           "messages, {sent} in the completion). Please reduce the length of the messages or completion.")
    server = Server({"context_length": 100}, limit=32704, message=msg)
    llm = llm_for(server)
    assert ask(llm).max_tokens == 32704
    assert server.sent() == [65536, 32704]
    assert llm.ceiling().source == "default"                          # depends on the prompt: not learnt


def test_a_second_refusal_is_raised_and_never_below_512():
    server = Server(limit=100, message="max_tokens is too large")
    with pytest.raises(openai.BadRequestError):
        ask(llm_for(server))
    assert server.sent() == [65536, 32768]                            # once, not a loop
    server = Server(limit=100, message="max_tokens must be at most 100")
    with pytest.raises(openai.BadRequestError):
        ask(llm_for(server, strata_base_url="http://b.invalid/v1"), max_tokens=512)
    assert server.sent() == [512]                                     # never below 512: not retried
    assert budgets.after_refusal("max_tokens must be at most 100", 900) == budgets.Retry(512, True)


def test_another_bad_request_is_not_retried():
    def h(request):
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(400, json={"error": {"message": "messages: invalid role 'robot'"}})
        return httpx.Response(404)
    llm = LLM(settings(), http_client=httpx.Client(transport=httpx.MockTransport(h)))
    with pytest.raises(openai.BadRequestError):
        ask(llm)


# -- the startup check -----------------------------------------------------------------------------------------

def test_the_startup_check_reports_the_servers_maximum():
    b = startup.token_budget(settings(), http_client=httpx.Client(transport=httpx.MockTransport(
        Server({"max_model_len": 32768}))))
    assert (b.tokens, b.ceiling, b.source, b.problem) == (32768, 32768, "server", None)
    assert "up to 32768 tokens" in b.note and "SCOUT_MAX_TOKENS" in b.note


def test_the_startup_check_says_when_the_server_reports_no_maximum():
    b = startup.token_budget(settings(), http_client=httpx.Client(transport=httpx.MockTransport(Server())))
    assert b.source == "default" and b.problem is None
    assert "reports no maximum" in b.note and "65536" in b.note and "SCOUT_MAX_TOKENS" in b.note


def test_the_startup_check_reports_the_value_that_works_after_a_refusal():
    b = startup.token_budget(settings(), http_client=httpx.Client(transport=httpx.MockTransport(Server(limit=8192))))
    assert (b.tokens, b.ceiling, b.source, b.problem) == (8192, 8192, "refusal", None)
    assert "refused max_tokens=65536; 8192 works" in b.note and "SCOUT_MAX_TOKENS=8192" in b.note


def test_the_startup_check_fails_when_no_budget_is_accepted():
    server = Server(limit=100, message="max_tokens is too large")
    b = startup.token_budget(settings(), http_client=httpx.Client(transport=httpx.MockTransport(server)))
    assert b.problem and "Fix: set SCOUT_MAX_TOKENS" in b.problem and "sk-secret-123" not in b.problem


def test_a_probe_that_does_not_answer_is_a_note_not_a_problem():
    def h(request):
        if request.url.path.endswith("/chat/completions"):
            raise httpx.ReadTimeout("slow", request=request)
        return Server({"max_model_len": 32768})(request)
    b = startup.token_budget(settings(), timeout=1, http_client=httpx.Client(transport=httpx.MockTransport(h)))
    assert b.problem is None and b.tokens is None and "not confirmed" in b.note


def test_the_cli_prints_the_budget_once(monkeypatch, capsys):
    monkeypatch.setattr(scout.cli, "startup_check", REAL_STARTUP_CHECK)   # conftest stubs it
    monkeypatch.setattr(startup, "model_server_problem", lambda: None)
    monkeypatch.setattr(startup, "token_budget", lambda: startup.TokenBudget(None, 65536, "default", "the note"))
    assert scout.cli.startup_check() is None
    assert capsys.readouterr().err.count("note: the note") == 1
    monkeypatch.setattr(startup, "token_budget",
                        lambda: startup.TokenBudget(None, 65536, "default", "", problem="the fix"))
    assert scout.cli.startup_check() == "the fix"


def test_an_unreachable_server_is_not_cached_as_reporting_nothing():
    state = {"down": True}
    server = Server({"max_model_len": 32768})

    def h(request):
        if state["down"]:
            raise httpx.ConnectError("down", request=request)
        return server(request)
    llm = LLM(settings(), http_client=httpx.Client(transport=httpx.MockTransport(h)))
    assert llm.ceiling().source == "default"                          # for now, uncached
    state["down"] = False
    assert (llm.ceiling().tokens, llm.ceiling().source) == (32768, "server")


def test_an_unresolvable_model_does_not_raise_before_the_call(monkeypatch):
    def h(request):
        raise httpx.ConnectError("down", request=request)
    llm = LLM(settings(strata_model="auto"), http_client=httpx.Client(transport=httpx.MockTransport(h)))
    assert llm.max_output() == budgets.DEFAULT_MAX_TOKENS               # the outage surfaces in chat, not here
    with pytest.raises(openai.APIConnectionError):
        ask(llm, max_retries=0)


def test_a_budget_refusal_with_think_off_is_not_sent_again_without_the_flag():
    server = Server(limit=100, message="max_tokens is too large")
    with pytest.raises(openai.BadRequestError):
        ask(llm_for(server), think=False)
    assert server.sent() == [65536, 32768]
