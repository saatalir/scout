"""Token budgets (scout/budgets.py): the ceiling by default (an explicit output limit, else 65536; never the context
alone; SCOUT_MAX_TOKENS caps it), one table per call kind, what the server's answers mean, refusals read by their
phrasing, a timed-out turn retried with a budget it can finish, and what the startup check says."""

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
    """A model server: `entry` is merged into the model's /v1/models entry; `props` (llama.cpp-style), `health`
    and `info` (LiteLLM /model/info entries) are served when given; `status` answers a path with that HTTP status
    instead; `down` paths raise a timeout. `limit` refuses any larger max_tokens with `message` (formatted with
    the limit, the value sent and the key the request carried: a server may echo it). Every request is kept."""

    def __init__(self, entry: dict | None = None, *, props: dict | None = None, health: dict | None = None,
                 info: list | None = None, limit: int | None = None,
                 message: str = "max_tokens must be at most {limit}", status: dict | None = None,
                 down: tuple = ()):
        self.entry, self.props, self.health, self.info = entry or {}, props, health, info
        self.limit, self.message, self.status, self.down = limit, message, status or {}, down
        self.requests: list[tuple[str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        self.requests.append((path, body))
        key = next((p for p in self.status if path.endswith(p)), None)
        if key is not None:
            return httpx.Response(self.status[key], json={"error": "status"})
        if any(path.endswith(p) for p in self.down):
            raise httpx.ReadTimeout("no answer", request=request)
        if path.endswith("/models"):
            return httpx.Response(200, json={"object": "list", "data": [
                {"id": "other", "object": "model", "max_model_len": 999999, "max_output_tokens": 999999},
                {"id": MODEL, "object": "model", **self.entry}]})
        if path == "/props" and self.props is not None:
            return httpx.Response(200, json=self.props)
        if path == "/health" and self.health is not None:
            return httpx.Response(200, json=self.health)
        if path == "/model/info" and self.info is not None:
            return httpx.Response(200, json={"data": self.info})
        if path.endswith("/chat/completions"):
            if self.limit is not None and body.get("max_tokens", 0) > self.limit:
                return refusal(self.message.format(limit=self.limit, sent=body.get("max_tokens"),
                                                   key=request.headers.get("authorization", "")))
            return answer()
        return httpx.Response(404, json={"error": "not found"})

    def sent(self) -> list[int]:
        return [b.get("max_tokens") for p, b in self.requests if p.endswith("/chat/completions")]

    def info_gets(self) -> list[str]:
        return [p for p, _ in self.requests if not p.endswith("/chat/completions")]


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


# -- the ceiling (F2): an explicit output limit, else 65536; never above the runtime context ------------------------

@pytest.mark.parametrize("entry, props, health, want, source", [
    ({"max_model_len": 32768}, None, None, 32768, "context"),                       # vLLM: a context, below 65536
    ({"max_completion_tokens": 8192, "context_length": 131072}, None, None, 8192, "server"),   # an output limit
    ({"max_output_tokens": 200000, "context_length": 32768}, None, None, 32768, "server"),    # never past the context
    ({"max_output_tokens": 30000, "max_tokens": 20000}, None, None, 20000, "server"),         # the smallest output
    ({"top_provider": {"max_completion_tokens": 16000, "context_length": 64000}}, None, None, 16000, "server"),
    ({"meta": {"n_ctx_train": 262144}}, {"default_generation_settings": {"n_ctx": 40960,
                                                                         "params": {"n_predict": -1}}}, None,
     40960, "context"),
    ({"meta": {"n_ctx_train": 262144}}, None, None, 65536, "default"),               # the trained length: never read
    ({}, {"default_generation_settings": {"n_ctx": 40960, "params": {"n_predict": 20000}}}, None, 20000, "server"),
    ({"context_length": 1048576}, None, None, 65536, "default"),                     # a context alone never raises it
    ({}, None, {"status": "ok", "max_context": 1048576}, 65536, "default"),          # our Strata's /health
])
def test_the_ceiling_is_an_output_limit_else_the_default(entry, props, health, want, source):
    server = Server(entry, props=props, health=health)
    llm = llm_for(server)
    assert (llm.max_output(), llm.ceiling().source) == (want, source)
    ask(llm)
    assert server.sent() == [want]


def test_litellm_reports_through_model_info():
    server = Server(info=[{"model_name": "planner", "model_info": {"max_output_tokens": 12000,
                                                                  "max_input_tokens": 128000}}])
    llm = llm_for(server, router="litellm")
    ask(llm)
    assert server.sent() == [12000]
    server = Server(info=[{"model_name": "planner", "litellm_params": {"model": "x", "max_tokens": 9000}}])
    ask(llm_for(server, router="litellm", litellm_base_url="http://proxy2.invalid/v1"))
    assert server.sent() == [9000]                                     # litellm_params is read too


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
    assert gets == ["/v1/models", "/props", "/health"]
    ask(llm)
    llm_for(server).max_output()                                    # another client in the same run: known
    assert server.info_gets() == gets and server.sent() == [32768, 32768]


def test_a_number_caps_every_call(monkeypatch):
    server = Server({"max_output_tokens": 32768})
    llm = llm_for(server, max_tokens=4096)
    ask(llm)
    ask(llm, max_tokens=24000)
    ask(llm, max_tokens=1000)                                        # below the cap: kept
    assert server.sent() == [4096, 4096, 1000] and llm.ceiling().source == "setting"
    big = Server({"max_output_tokens": 32768})
    ask(llm_for(big, strata_base_url="http://other.invalid/v1", max_tokens=100000))
    assert big.sent() == [32768]                                    # never above the server's maximum


def test_every_call_kind_gets_the_ceiling_by_default_and_a_number_is_kept_below_it(monkeypatch):
    llm = llm_for(Server({"max_output_tokens": 32768}))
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


# -- what the server's answers mean (F3) ----------------------------------------------------------------------------

@pytest.mark.parametrize("code", [404, 405, 501])
def test_a_path_the_server_does_not_serve_is_nothing_reported(code):
    server = Server(status={"/props": code, "/health": code})
    llm = llm_for(server)
    assert llm.ceiling().source == "default"
    server.status, server.props = {}, {"default_generation_settings": {"params": {"n_predict": 8000}}}
    assert llm.ceiling().source == "default"                           # answered: cached
    assert len(server.info_gets()) == 3


@pytest.mark.parametrize("code", [408, 425, 429, 500, 502, 503, 401, 403])
def test_a_busy_or_refusing_server_is_not_cached_as_reporting_nothing(monkeypatch, code):
    now = [1000.0]
    monkeypatch.setattr(budgets, "_clock", lambda: now[0])
    server = Server(status={"/props": code})
    llm = llm_for(server)
    assert llm.ceiling().source == "default"                           # for now
    server.status, server.props = {}, {"default_generation_settings": {"params": {"n_predict": 8000}}}
    asked = len(server.info_gets())
    llm.ceiling()
    assert len(server.info_gets()) == asked                            # not asked again within a minute
    now[0] += budgets.UNREACHABLE_SECONDS + 1
    assert (llm.ceiling().tokens, llm.ceiling().source) == (8000, "server")


def test_after_no_answer_on_the_model_list_nothing_more_is_asked():
    server = Server({"max_output_tokens": 8000}, down=("/models",))
    llm = llm_for(server)
    assert llm.ceiling().source == "default"
    assert server.info_gets() == ["/v1/models"]                        # not /props, not /health
    llm.ceiling()
    assert server.info_gets() == ["/v1/models"]                        # and not again within a minute


def test_an_unreachable_server_is_not_cached_as_reporting_nothing(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(budgets, "_clock", lambda: now[0])
    state = {"down": True}
    server = Server({"max_output_tokens": 32768})

    def h(request):
        if state["down"]:
            raise httpx.ConnectError("down", request=request)
        return server(request)
    llm = LLM(settings(), http_client=httpx.Client(transport=httpx.MockTransport(h)))
    assert llm.ceiling().source == "default"                          # for now, uncached
    state["down"] = False
    assert llm.ceiling().source == "default"                          # not asked again within a minute
    now[0] += budgets.UNREACHABLE_SECONDS + 1
    assert (llm.ceiling().tokens, llm.ceiling().source) == (32768, "server")


def test_an_unresolvable_model_does_not_raise_before_the_call(monkeypatch):
    def h(request):
        raise httpx.ConnectError("down", request=request)
    llm = LLM(settings(strata_model="auto"), http_client=httpx.Client(transport=httpx.MockTransport(h)))
    assert llm.max_output() == budgets.DEFAULT_MAX_TOKENS               # the outage surfaces in chat, not here
    with pytest.raises(openai.APIConnectionError):
        ask(llm, max_retries=0)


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


# -- a refused budget (F1): read only by the phrasing -------------------------------------------------------------

VLLM_NEW = ("'max_tokens' or 'max_completion_tokens' is too large: 65536. This model's maximum context length is "
            "32768 tokens and your request has 64 input tokens (65536 > 32768 - 64).")
VLLM_OLD = ("This model's maximum context length is 32768 tokens. However, you requested 65536 output tokens and your "
            "prompt contains at least 100 input tokens, for a total of at least 65636 tokens. Please reduce the "
            "length of the input prompt or the number of requested output tokens. (parameter=max_tokens, "
            "value=65536)")
OPENAI = ("This model's maximum context length is 32768 tokens. However, you requested 65600 tokens (64 in the "
          "messages, 65536 in the completion). Please reduce the length of the messages or completion.")
LLAMA = "request (5000 tokens) exceeds the available context size (8192 tokens), try increasing it"
PYDANTIC = ("Error code: 422 - {'detail': [{'type': 'less_than_equal', 'loc': ['body', 'max_tokens'], 'msg': "
            "'Input should be less than or equal to 8192', 'input': 65536, 'ctx': {'le': 8192}}]}")
LLAMA_BODY = ("the request exceeds the available context size, try increasing it {'code': 400, 'type': "
              "'exceed_context_size_error', 'n_prompt_tokens': 3000, 'n_ctx': 8192}")


@pytest.mark.parametrize("text, want", [
    ("max_tokens must be <= 8192", budgets.Retry(8192, True)),
    ("max_tokens must be less than or equal to 8192, got 65536", budgets.Retry(8192, True)),
    ("Invalid 'max_tokens': must be at most 4096 for model-2025 (port 8080)", budgets.Retry(4096, True)),
    ("The maximum value for max_tokens is 16384.", budgets.Retry(16384, True)),
    ("max_completion_tokens exceeds the limit of 32000", budgets.Retry(32000, True)),
    ("max_new_tokens: output limit of 20000 tokens", budgets.Retry(20000, True)),
    ("max_tokens is too large for model-2025 (port 8080)", budgets.Retry(32768, False)),       # no limit phrasing
    ("max_tokens 65536 is too large; try 1024 or 2048 after 3000 ms", budgets.Retry(32768, False)),
    (VLLM_NEW, budgets.Retry(32704, False)),
    (VLLM_OLD, budgets.Retry(32668, False)),
    (OPENAI, budgets.Retry(32704, False)),
    (LLAMA, budgets.Retry(3192, False)),
    (LLAMA_BODY, budgets.Retry(5192, False)),
    ("This model's maximum context length is 32768 tokens; reduce max_tokens", budgets.Retry(32768, False)),
    ("This model's maximum context length is 32768 tokens and your request has 32500 input tokens "
     "(max_tokens 65536)", None),                                                              # room < 512
    ("max_tokens must be at most 100", None),                                                 # a limit below 512
    ("max_tokens must be at most 70000", None),                                               # not below what was sent
    ("messages: invalid role 'robot' at 8192", None),                                         # not the budget
    # N2: the name and the limit in one clause; nothing about rates, batches, requests or time next to it
    ("Rate limit reached for max_tokens: limit of 10000 per minute", budgets.Retry(32768, False)),
    ("max_tokens: limit of 40000 tokens per minute", budgets.Retry(32768, False)),
    ("max_tokens is too large; the batch size must be at most 2048", budgets.Retry(32768, False)),
    ("max_tokens is invalid; at most 8192 requests may be queued", budgets.Retry(32768, False)),
    ("max_tokens is too large. Server limit is 8192", budgets.Retry(32768, False)),
    ("max_tokens is too large\nat most 8192 per batch", budgets.Retry(32768, False)),
    ("max_tokens: wait at most 3000 ms", budgets.Retry(32768, False)),
    ("max_tokens must be <= 8,192", budgets.Retry(8192, True)),                                # comma-grouped
    ("max_tokens must be at most 100,000", None),                                             # not below the sent
    (PYDANTIC, budgets.Retry(8192, True)),                                                    # FastAPI's 422 detail
    ("max_tokens (65536) exceeds the maximum of 8192", budgets.Retry(8192, True)),
    ("max_tokens exceeds maximum of 16,384", budgets.Retry(16384, True)),
    # N3: a context refusal without both numbers reads an output limit before halving
    ("max_tokens must be <= 4096 (model context length is 32768)", budgets.Retry(4096, True)),
    ("the request exceeds the available tokens {'n_prompt_tokens': 3000, 'n_ctx': 8192}", budgets.Retry(5192, False)),
])
def test_a_refusal_is_read_by_its_phrasing_only(text, want):
    assert budgets.after_refusal(text, 65536) == want


def test_a_refusal_says_how_its_retry_was_read():
    assert budgets.after_refusal("max_tokens must be <= 8192", 65536).kind == "limit"
    assert budgets.after_refusal(OPENAI, 65536).kind == "context"
    assert budgets.after_refusal("max_tokens is too large", 65536).kind == "half"


def test_a_rate_limit_message_does_not_set_a_lasting_ceiling():
    server = Server(limit=40000, message="Rate limit reached for max_tokens: limit of 10000 per minute")
    llm = llm_for(server)
    assert ask(llm).max_tokens == 32768
    assert server.sent() == [65536, 32768] and llm.ceiling().source == "default"
    server = Server(limit=40000, message="max_tokens is too large; the batch size must be at most 2048")
    llm = llm_for(server, strata_base_url="http://batch.invalid/v1")
    ask(llm)
    assert server.sent() == [65536, 32768] and llm.ceiling().source == "default"


def test_a_pydantic_refusal_states_a_lasting_limit():
    """FastAPI answers a refused field with 422 and a `detail` list (Pydantic's less_than_equal)."""
    sent = []

    def h(request):
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        n = json.loads(request.content)["max_tokens"]
        sent.append(n)
        if n > 8192:
            return httpx.Response(422, json={"detail": [{"type": "less_than_equal", "loc": ["body", "max_tokens"],
                                                         "msg": "Input should be less than or equal to 8192",
                                                         "input": n, "ctx": {"le": 8192}}]})
        return answer()
    llm = LLM(settings(), http_client=httpx.Client(transport=httpx.MockTransport(h)))
    assert ask(llm).max_tokens == 8192
    ask(llm)
    assert sent == [65536, 8192, 8192] and llm.ceiling().source == "refusal"


def test_nothing_is_retried_at_or_below_512():
    assert budgets.after_refusal("max_tokens must be at most 100", 512) is None
    assert budgets.after_refusal("max_tokens is too large", 900) == budgets.Retry(512, False)


def test_a_stated_output_limit_is_retried_once_and_lasts_for_the_run():
    server = Server(limit=8192)
    llm = llm_for(server)
    r = ask(llm)
    assert r.text == "ready" and r.max_tokens == 8192
    assert server.sent() == [65536, 8192]
    ask(llm)                                                           # learnt: no second refusal
    assert server.sent() == [65536, 8192, 8192] and llm.ceiling().source == "refusal"


def test_a_refusal_without_a_limit_phrasing_is_retried_with_half_for_that_call_only():
    server = Server(limit=40000, message="max_tokens is too large for model-2025 (port 8080)")
    llm = llm_for(server)
    assert ask(llm).max_tokens == 32768
    assert server.sent() == [65536, 32768] and llm.ceiling().source == "default"     # not lasting
    assert len(server.requests) == 3 + 2                               # one lookup, two calls


def test_a_context_length_refusal_leaves_room_for_the_prompt_for_that_call_only():
    server = Server({"context_length": 100}, limit=32704, message=OPENAI)
    llm = llm_for(server)
    assert ask(llm).max_tokens == 32704
    assert server.sent() == [65536, 32704]
    assert llm.ceiling().source == "default"                          # depends on the prompt: not learnt


def test_a_context_length_refusal_with_no_room_is_raised():
    server = Server(limit=100, message=("This model's maximum context length is 32768 tokens and your request has "
                                        "32500 input tokens (max_tokens={sent})"))
    with pytest.raises(openai.BadRequestError):
        ask(llm_for(server))
    assert server.sent() == [65536]


def test_a_second_refusal_is_raised_and_never_below_512():
    server = Server(limit=100, message="max_tokens is too large")
    with pytest.raises(openai.BadRequestError):
        ask(llm_for(server))
    assert server.sent() == [65536, 32768]                            # once, not a loop
    server = Server(limit=100, message="max_tokens must be at most 100")
    with pytest.raises(openai.BadRequestError):
        ask(llm_for(server, strata_base_url="http://b.invalid/v1"))
    assert server.sent() == [65536]                                   # a limit below 512: not retried
    with pytest.raises(openai.BadRequestError):
        ask(llm_for(server, strata_base_url="http://b.invalid/v1"), max_tokens=512)
    assert server.sent() == [65536, 512]                              # at 512: not retried


def test_another_bad_request_is_not_retried():
    def h(request):
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(400, json={"error": {"message": "messages: invalid role 'robot'"}})
        return httpx.Response(404)
    llm = LLM(settings(), http_client=httpx.Client(transport=httpx.MockTransport(h)))
    with pytest.raises(openai.BadRequestError):
        ask(llm)


def test_a_budget_refusal_with_think_off_is_not_sent_again_without_the_flag():
    server = Server(limit=100, message="max_tokens is too large")
    with pytest.raises(openai.BadRequestError):
        ask(llm_for(server), think=False)
    assert server.sent() == [65536, 32768]


# -- rule 2 (F7) ---------------------------------------------------------------------------------------------------

def test_an_explicit_budget_below_512_is_refused_and_nothing_goes_below_512():
    server = Server()
    with pytest.raises(ValueError, match="512"):
        ask(llm_for(server), max_tokens=511)
    assert server.requests == []
    budgets.learn(("u", "m"), 100)
    assert budgets.known(("u", "m")).tokens == 512
    assert budgets.capped(budgets.Ceiling(65536, "default"), 100).tokens == 512


# -- a turn that timed out (F2 with Q2) ------------------------------------------------------------------------------

@pytest.mark.parametrize("sent, timeout, speed, want", [
    (65536, 300, 84, 20160),          # what 300 s decode at 84 tok/s, x 0.8
    (20160, 300, 84, 10080),          # at least halving each time
    (65536, 300, None, 9600),         # no speed measured: DEFAULT_TOKENS_PER_SECOND (40)
    (9600, 300, None, 4800),
    (4800, 300, None, 4096),          # never below TIMEOUT_FLOOR
    (4096, 300, None, 4096),
    (2048, 300, None, 2048),          # never more than was sent
    (65536, 300, 1000, 32768),        # a fast server: halving
])
def test_the_budget_after_a_timeout(sent, timeout, speed, want):
    assert budgets.after_timeout(sent, timeout, speed) == want
    assert budgets.DEFAULT_TOKENS_PER_SECOND == 40.0


FINISH_CALL = {"id": "c1", "type": "function", "function": {"name": "finish",
                                                            "arguments": json.dumps({"report": "Nothing to report."})}}


def finish_answer() -> httpx.Response:
    return httpx.Response(200, json={"id": "c", "object": "chat.completion", "created": 0, "model": MODEL,
                                     "usage": {"prompt_tokens": 10, "completion_tokens": 100, "total_tokens": 110},
                                     "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                                         "role": "assistant", "content": None, "tool_calls": [FINISH_CALL]}}]})


def scout_over(transport, sleeps: list):
    from scout.agent import Scout
    from scout.resilience import RetryPolicy
    from scout.task import TaskRecord
    from test_phase1 import mock_client
    llm = LLM(settings(), http_client=httpx.Client(transport=httpx.MockTransport(transport)))
    policy = RetryPolicy(attempts=2, base=0, cap=0, max_elapsed=600, sleep=sleeps.append)
    return Scout(TaskRecord.create("Find papers on hydrogen.", tor=False), llm=llm, client_factory=mock_client,
                 model_policy=policy)


def test_a_timed_out_turn_is_retried_with_a_budget_it_can_finish(tmp_path, monkeypatch):
    """The server only answers within the request timeout when max_tokens <= 5000: the first try (65536) times
    out, the retry asks for what fits (after_timeout: 4096 at the default speed, 30 s timeout) and succeeds. The
    reduced budget is in the trace."""
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    from scout import trace
    sent, sleeps = [], []

    def h(request):
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        n = json.loads(request.content)["max_tokens"]
        sent.append(n)
        if n > 5000:
            raise httpx.ReadTimeout("too long to answer", request=request)
        return finish_answer()
    s = scout_over(h, sleeps)
    rec = s.run()
    assert rec.status == "done", rec.report
    assert sent[:2] == [65536, 4096] and sleeps == [30]
    events = trace.read(rec.dir)
    err = next(e for e in events if e.get("event") == "model_error" or e.get("kind") == "model_error")
    assert err["max_tokens"] == 65536 and err["retry_max_tokens"] == 4096
    assert any(e.get("max_tokens") == 4096 and (e.get("event") or e.get("kind")) == "model" for e in events)


def test_a_turn_that_keeps_timing_out_makes_one_lookup_not_one_per_try(tmp_path, monkeypatch):
    """The review's probe: every request times out. On f7f1b32 that was 22 requests (three info GETs before the
    turn and three before each of the four tries); now the turn's four tries and one lookup. The waits between the
    tries are not slept here, so no time passes: this shows the window of budgets.UNREACHABLE_SECONDS, not a real
    turn. In real time (30, 60 and 120 s between the tries) the server is asked again once the minute is over: at
    most one lookup a minute (the next test)."""
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    paths, sleeps = [], []

    def h(request):
        paths.append(request.url.path)
        raise httpx.ReadTimeout("no answer", request=request)
    rec = scout_over(h, sleeps).run()
    assert rec.status == "waiting" and rec.pause_reason == "model-timeout"
    chats = [p for p in paths if p.endswith("/chat/completions")]
    assert len(chats) == 4 and len(paths) <= len(chats) + 1, paths


def test_with_a_clock_that_advances_the_server_is_asked_at_most_once_a_minute(tmp_path, monkeypatch):
    """The same turn, with the waits between its tries (30, 60, 120 s) advancing the clock: the server is asked
    again only after budgets.UNREACHABLE_SECONDS, never more than once in any such window."""
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    now = [1000.0]
    monkeypatch.setattr(budgets, "_clock", lambda: now[0])
    lookups, chats = [], []

    def h(request):
        (chats if request.url.path.endswith("/chat/completions") else lookups).append(now[0])
        raise httpx.ReadTimeout("no answer", request=request)

    def sleep(seconds):
        now[0] += seconds
    s = scout_over(h, [])
    s.model_policy.sleep = sleep
    rec = s.run()
    assert rec.pause_reason == "model-timeout" and len(chats) == 4
    elapsed = now[0] - 1000.0
    assert elapsed == 30 + 60 + 120
    assert 2 <= len(lookups) <= 1 + elapsed // budgets.UNREACHABLE_SECONDS, lookups
    assert all(b - a >= budgets.UNREACHABLE_SECONDS for a, b in zip(lookups, lookups[1:])), lookups


def cut_answer() -> httpx.Response:
    return httpx.Response(200, json={"id": "c", "object": "chat.completion", "created": 0, "model": MODEL,
                                     "usage": {"prompt_tokens": 10, "completion_tokens": 4096, "total_tokens": 4106},
                                     "choices": [{"index": 0, "finish_reason": "length",
                                                  "message": {"role": "assistant", "content": ""}}]})


def model_events(rec) -> list[dict]:
    from scout import trace
    return [e for e in trace.read(rec.dir) if (e.get("event") or e.get("kind")) == "model"]


def test_the_turn_traces_the_accepted_budget_and_grows_only_below_the_refreshed_ceiling(tmp_path, monkeypatch):
    """The table asks 16384; the server states an output limit of 8192 and cuts the answer off there. The trace and
    the note give 8192 (what was accepted), and the cut-off answer is not retried bigger: the ceiling, looked up
    again, is now 8192."""
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setitem(budgets.BUDGETS, "planner-turn", budgets.Budget("planner", 16384))
    sent, answers = [], [cut_answer, finish_answer]

    def h(request):
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        n = json.loads(request.content)["max_tokens"]
        sent.append(n)
        if n > 8192:
            return refusal("max_tokens must be <= 8192")
        return answers.pop(0)()
    s = scout_over(h, [])
    notes = []
    s.notify = notes.append
    rec = s.run()
    assert rec.status == "done", rec.report
    assert [e["max_tokens"] for e in model_events(rec)] == [8192, 8192]
    assert any("cut off at max_tokens=8192; not retried" in n for n in notes), notes
    assert sent == [16384, 8192, 8192]


def test_after_a_timeout_the_turn_does_not_grow_past_what_fits(tmp_path, monkeypatch):
    """A retry after a timeout asks for 4096 and is cut off there: it is not doubled back into a timeout. The next
    turn starts from the table's budget again because what fits (budgets.run_fit) at the speed measured against
    this instant mock server is more than the table's budget."""
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    sent, answers = [], [cut_answer, finish_answer]

    def h(request):
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        n = json.loads(request.content)["max_tokens"]
        sent.append(n)
        if n > 5000:
            raise httpx.ReadTimeout("too long", request=request)
        return answers.pop(0)()
    rec = scout_over(h, []).run()
    assert sent[:3] == [65536, 4096, 65536]
    assert rec.status in ("done", "failed", "partial", "waiting")


def quick_answer() -> httpx.Response:
    """A finished turn too short to measure a speed (under budgets.SPEED_MIN_TOKENS)."""
    r = finish_answer()
    body = json.loads(r.content)
    body["usage"]["completion_tokens"] = 10
    return httpx.Response(200, json=body)


def turns(tmp_path, monkeypatch, limit: list):
    """A Scout whose server times out on any max_tokens above limit[0] and otherwise finishes at once."""
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    sent = []

    def h(request):
        if not request.url.path.endswith("/chat/completions"):
            return httpx.Response(404)
        n = json.loads(request.content)["max_tokens"]
        sent.append(n)
        if n > limit[0]:
            raise httpx.ReadTimeout("too long to answer", request=request)
        return quick_answer()
    s = scout_over(h, [])
    s.rec.messages = [{"role": "user", "content": "go"}]
    return s, sent


def test_the_run_fit(monkeypatch):
    assert budgets.run_fit(30, None) == budgets.TIMEOUT_FLOOR           # 40 x 30 x 0.85 = 1020: the floor
    assert budgets.run_fit(300, 84) == 21420                            # 84 x 300 x 0.85
    assert budgets.run_fit(30, 300) == 7650 and budgets.RUN_FIT_SHARE == 0.85


def test_a_run_that_never_timed_out_is_never_capped(tmp_path, monkeypatch):
    s, sent = turns(tmp_path, monkeypatch, [10 ** 9])
    s._model_turn()
    s._model_turn()
    assert sent == [65536, 65536] and not s._timeout_learnt


def test_a_timeout_retry_that_finished_starts_later_turns_at_what_fits(tmp_path, monkeypatch):
    """Turn one times out at 65536 and finishes at 4096; turn two starts at run_fit (the floor at the default
    speed and a 30 s timeout) instead of timing out at 65536 again."""
    s, sent = turns(tmp_path, monkeypatch, [5000])
    s._model_turn()
    assert sent == [65536, 4096] and s._timeout_learnt
    s._model_turn()
    assert sent == [65536, 4096, 4096]


def test_a_retry_that_finished_at_the_same_budget_learns_nothing(tmp_path, monkeypatch):
    """At the floor, the retry asks for what timed out (a passing stall): it finishing is not a smaller budget that
    fits, so later turns are not capped."""
    monkeypatch.setitem(budgets.BUDGETS, "planner-turn", budgets.Budget("planner", 4096))
    limit = [0]
    s, sent = turns(tmp_path, monkeypatch, limit)
    s.model_policy.sleep = lambda seconds: limit.__setitem__(0, 10 ** 9)    # the stall passes during the wait
    s._model_turn()
    assert sent == [4096, 4096] and not s._timeout_learnt


def test_a_faster_measured_speed_raises_what_fits(tmp_path, monkeypatch):
    limit = [5000]
    s, sent = turns(tmp_path, monkeypatch, limit)
    s._model_turn()
    assert s._timeout_learnt
    limit[0] = 10 ** 9
    s._tokens_per_s = 300.0                                              # 300 x 30 x 0.85
    s._model_turn()
    s._tokens_per_s = 400.0
    s._model_turn()
    assert sent[2:] == [7650, 10200]


def test_a_turn_that_still_times_out_at_what_fits_halves_locally(tmp_path, monkeypatch):
    s, sent = turns(tmp_path, monkeypatch, [5000])
    s._model_turn()
    s._tokens_per_s = 300.0
    s._model_turn()                                                      # 7650 times out, 4096 finishes
    assert sent[2:] == [7650, 4096]
    s._model_turn()                                                      # the halving was this turn's only
    assert sent[4:] == [7650, 4096]


# -- the startup check (F6) ----------------------------------------------------------------------------------------

def client_for(server) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(server))


def test_the_startup_check_reports_the_servers_maximum():
    b = startup.token_budget(settings(), http_client=client_for(Server({"max_output_tokens": 32768})))
    assert (b.tokens, b.ceiling, b.source, b.problem) == (32768, 32768, "server", None)
    assert "up to 32768 tokens" in b.note and "SCOUT_MAX_TOKENS" in b.note


def test_the_startup_check_says_when_the_server_reports_no_maximum():
    b = startup.token_budget(settings(), http_client=client_for(Server(health={"max_context": 1048576})))
    assert (b.source, b.ceiling, b.problem) == ("default", 65536, None)
    assert "reports no output limit" in b.note and "65536" in b.note and "SCOUT_MAX_TOKENS" in b.note
    b = startup.token_budget(settings(strata_base_url="http://c.invalid/v1"),
                             http_client=client_for(Server({"max_model_len": 32768})))
    assert (b.source, b.ceiling) == ("context", 32768) and "context length" in b.note


def test_the_startup_check_reports_the_value_that_works_after_a_refusal():
    b = startup.token_budget(settings(), http_client=client_for(Server(limit=8192)))
    assert (b.tokens, b.ceiling, b.source, b.problem) == (8192, 8192, "refusal", None)
    assert "refused max_tokens=65536" in b.note and "8192 works" in b.note and "SCOUT_MAX_TOKENS=8192" in b.note


def test_a_refusal_without_a_stated_limit_is_said_so_with_the_value_that_works():
    server = Server(limit=40000, message="max_tokens is too large for model-2025")
    b = startup.token_budget(settings(), http_client=client_for(server))
    assert (b.tokens, b.ceiling, b.source, b.problem) == (32768, 65536, "default", None)
    assert "refused max_tokens=65536 without stating a limit" in b.note and "accepted 32768" in b.note
    assert "SCOUT_MAX_TOKENS=32768" in b.note and "left room" not in b.note


def test_only_a_context_refusal_is_said_to_leave_room_for_the_prompt(monkeypatch):
    server = Server({"context_length": 100}, limit=32704, message=OPENAI)
    b = startup.token_budget(settings(), http_client=client_for(server))
    assert b.tokens == 32704 and "prompt left room for 32704" in b.note and "without stating" not in b.note
    monkeypatch.setitem(budgets.BUDGETS, "startup-probe", budgets.Budget("planner", 2048))    # below, not refused
    b = startup.token_budget(settings(strata_base_url="http://d.invalid/v1"),
                             http_client=client_for(Server({"max_output_tokens": 32768})))
    assert b.tokens == 2048 and "left room" not in b.note and "without stating" not in b.note


def test_the_startup_check_fails_when_no_budget_is_accepted_and_never_shows_the_key():
    server = Server(limit=100, message="max_tokens is too large (sent with {key})")
    b = startup.token_budget(settings(), http_client=client_for(server))
    assert b.problem and "Fix: set SCOUT_MAX_TOKENS" in b.problem
    assert "sk-secret-123" in server.message.format(limit=0, sent=0, key="Bearer sk-secret-123")
    assert "sk-secret-123" not in b.problem and "[key removed]" in b.problem


def test_a_probe_that_does_not_answer_is_a_note_that_the_server_may_be_loading():
    server = Server({"max_output_tokens": 32768}, down=("/chat/completions",))
    b = startup.token_budget(settings(), timeout=1, http_client=client_for(server))
    assert b.problem is None and b.tokens is None and "not confirmed" in b.note and "loading" in b.note


def test_a_probe_failure_is_a_note_never_a_crash():
    def h(request):
        raise httpx.ConnectError("down", request=request)
    b = startup.token_budget(settings(strata_model="auto"), http_client=httpx.Client(transport=httpx.MockTransport(h)))
    assert b.problem is None and b.tokens is None and "could not be checked" in b.note


def test_the_startup_check_reuses_the_model_list():
    server = Server({"max_output_tokens": 32768})
    seen: dict = {}
    assert startup.model_server_problem(settings(), http_client=client_for(server), seen=seen) is None
    before = len(server.info_gets())
    b = startup.token_budget(settings(), http_client=client_for(server), listing=seen["models"])
    assert b.ceiling == 32768
    assert server.info_gets()[before:] == ["/props", "/health"]          # the model list is not asked again


def test_with_strata_model_auto_the_startup_check_takes_the_model_from_the_listing():
    server = Server({"max_output_tokens": 8000})
    listing = [{"id": MODEL, "object": "model", "max_output_tokens": 8000}]
    b = startup.token_budget(settings(strata_model="auto"), http_client=client_for(server), listing=listing)
    assert b.ceiling == 8000 and b.problem is None
    assert "/v1/models" not in server.info_gets()


def test_with_strata_model_auto_an_unreachable_listing_is_asked_quickly_and_not_again_within_a_minute(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(budgets, "_clock", lambda: now[0])
    seen = []

    def h(request):
        seen.append((request.url.path, request.extensions.get("timeout", {}).get("read")))
        raise httpx.ConnectError("down", request=request)
    llm = LLM(settings(strata_model="auto", request_timeout=30.0),
              http_client=httpx.Client(transport=httpx.MockTransport(h)))
    assert llm.max_output() == budgets.DEFAULT_MAX_TOKENS
    assert llm.max_output() == budgets.DEFAULT_MAX_TOKENS
    assert seen == [("/v1/models", budgets.INFO_SECONDS)]               # no retry, the short timeout, cached
    now[0] += budgets.UNREACHABLE_SECONDS + 1
    llm.max_output()
    assert len(seen) == 2
    short = LLM(settings(strata_model="auto", request_timeout=3.0, strata_base_url="http://e.invalid/v1"),
                http_client=httpx.Client(transport=httpx.MockTransport(h)))
    short.max_output()
    assert seen[-1] == ("/v1/models", 3.0)                              # never longer than the request timeout


def test_through_litellm_each_roles_model_is_probed():
    server = Server(info=[{"model_name": "planner", "model_info": {"max_output_tokens": 12000}},
                          {"model_name": "vision", "model_info": {"max_output_tokens": 4000}}])
    b = startup.token_budget(settings(router="litellm"), http_client=client_for(server))
    assert b.ceiling == 12000 and b.problem is None
    assert sorted(set(server.sent())) == [4000, 12000, 65536]
    assert len(server.sent()) == len(config.ROLES)
    assert "vision" in b.note and "browser" in b.note


def test_the_cli_prints_the_budget_once(monkeypatch, capsys):
    from scout import doctor
    monkeypatch.setattr(scout.cli, "startup_check", REAL_STARTUP_CHECK)   # conftest stubs it
    seen = {}

    def budget(**kw):
        seen.update(kw)
        return startup.TokenBudget(None, 65536, "default", "the note")
    # the model server's probes (scout/doctor.py, N9) pass and hand on the listing they got
    monkeypatch.setattr(doctor, "startup", lambda: doctor.StartupReport(listing=["the listing"]))
    monkeypatch.setattr(startup, "token_budget", budget)
    assert scout.cli.startup_check() is None
    assert capsys.readouterr().err.count("note: the note") == 1
    assert seen == {"listing": ["the listing"]}
    monkeypatch.setattr(startup, "token_budget",
                        lambda **kw: startup.TokenBudget(None, 65536, "default", "", problem="the fix"))
    assert scout.cli.startup_check() == "the fix"
