"""V2 N10: plug-and-play models. Scout runs whatever model the engine serves (scout/models.py's PICK_RULES), probes
what each model can do once (ABILITIES, $SCOUT_HOME/models.json), picks again when the model goes away mid-run, and
reads the eval pin as a note, never a gate.

Offline: a model gateway over httpx.MockTransport (as tests/mock_server.py: an OpenAI-compatible server, here
in-process), listing models each marked active or not with their own port, answering only for a model it lists."""

from __future__ import annotations

import json
import os
import stat

import httpx
import pytest

import scout.cli
from scout import budgets, doctor, models, startup, strata_info, trace, vision, vision_coords
from scout.config import ROOT, Settings
from scout.llm import LLM


@pytest.fixture
def probing(monkeypatch):
    """The real abilities probe (tests/conftest.py stubs it for every other test)."""
    monkeypatch.setattr(models, "probe", models.real_probe)


@pytest.fixture
def pin(tmp_path, monkeypatch):
    p = tmp_path / "strata_pin.json"
    monkeypatch.setattr(strata_info, "PIN", p)
    return p


# -- the gateway ----------------------------------------------------------------------------------------------------

GOOD = {"tools": True, "images": True, "coords": "grid", "reasons": True}


class Gateway:
    """An OpenAI-compatible model gateway. `models`: id -> how that model behaves: `active` (True, False, or
    missing: the entry says nothing), `tools`, `images`, `coords` ("grid" / "pixels": how it answers positions),
    `reasons` (reasoning content in its replies). A model not listed, or `gone`, answers 404 "model … not found".
    `script`: the planner's tool calls, one per planner turn (then finish). `flip`: after that many planner turns,
    apply `then` (a dict of changes to `models`)."""

    def __init__(self, models: dict[str, dict], *, script: list | None = None, flip: int | None = None,
                 then: dict | None = None):
        self.models = {k: dict(v) for k, v in models.items()}
        self.script = list(script or [])
        self.flip, self.then = flip, then or {}
        self.sent: list[str] = []                  # the model of every chat request, in order
        self.asked: list[str] = []                 # each chat request's messages, as JSON
        self.paths: list[str] = []
        self.planner_turns = 0

    def listing(self) -> list[dict]:
        out = []
        for i, (mid, spec) in enumerate(self.models.items()):
            if spec.get("gone"):
                continue
            entry = {"id": mid, "object": "model", "port": 9100 + i}
            if "active" in spec:
                entry["active"] = spec["active"]
            out.append(entry)
        return out

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if path.endswith("/models"):
            return httpx.Response(200, json={"object": "list", "data": self.listing()})
        if not path.endswith("/chat/completions"):
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        body = json.loads(request.content)
        mid = body["model"]
        self.sent.append(mid)
        self.asked.append(json.dumps(body.get("messages")))
        spec = self.models.get(mid)
        if spec is None or spec.get("gone"):
            return httpx.Response(404, json={"error": {"message": f"model '{mid}' not found"}})
        if spec.get("images") == "refuse" and isinstance((body.get("messages") or [{}])[-1].get("content"), list):
            return httpx.Response(400, json={"error": {"message": "image input is not supported"}})
        if spec.get("active") is False:            # a swap gateway loads it on request: Scout must never ask
            spec["active"] = True
            for other, s in self.models.items():
                if other != mid and s.get("active"):
                    s["active"] = False
        message = self.reply(spec, body)
        return httpx.Response(200, json={
            "id": "c", "object": "chat.completion", "created": 0, "model": mid,
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            "choices": [{"index": 0, "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
                         "message": message}]})

    def reply(self, spec: dict, body: dict) -> dict:
        msgs = body.get("messages") or []
        content = msgs[-1].get("content") if msgs else ""
        tools = [t["function"]["name"] for t in body.get("tools") or []]
        msg: dict = {"role": "assistant", "content": "ready"}
        if spec.get("reasons"):
            msg["reasoning_content"] = "Let me think about it."
        if isinstance(content, list):
            text = json.dumps(content)
            if not spec.get("images"):
                return {**msg, "content": "I see no picture."}
            if "colour" in text:
                return {**msg, "content": "Red."}
            if "black square" in text:
                if spec.get("coords") == "pixels":
                    return {**msg, "content": '{"x": 300, "y": 70, "label": "square"}'}
                return {**msg, "content": '{"x": 752, "y": 293, "label": "square"}'}
            return {**msg, "content": "A screen."}
        if "ready" in tools:
            if not spec.get("tools"):
                return msg
            return {**msg, "content": None, "tool_calls": [call("ready", word="yes")]}
        if "finish" in tools:                      # a planner turn
            self.planner_turns += 1
            if self.flip is not None and self.planner_turns == self.flip + 1:
                for mid, change in self.then.items():
                    self.models.setdefault(mid, {}).update(change)
                return self.reply(self.models[body["model"]], body) if not self.models[body["model"]].get(
                    "gone") else {"role": "assistant", "content": "unused"}
            nxt = self.script.pop(0) if self.script else call("finish", report="Nothing more to find.")
            return {**msg, "content": None, "tool_calls": [nxt]}
        return msg


def call(name: str, **args) -> dict:
    return {"id": f"c-{name}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def settings(**kw) -> Settings:
    base = dict(strata_base_url="http://gateway.invalid/v1", strata_api_key="none", strata_model="wanted",
                router="direct", litellm_base_url="http://proxy.invalid/v1", litellm_api_key="none",
                request_timeout=30.0)
    return Settings(**{**base, **kw})


def client(gw: Gateway) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(gw))


def llm_on(gw: Gateway, **kw) -> LLM:
    return LLM(settings(**kw), http_client=client(gw))


# -- picking the model ----------------------------------------------------------------------------------------------

def test_the_pick_rule_table_is_well_formed_and_in_the_brief_s_order():
    assert [r.name for r in models.PICK_RULES] == ["configured", "active", "only", "measured", "first"]
    assert all(r.meaning and callable(r.choose) for r in models.PICK_RULES)


@pytest.mark.parametrize("configured, entries, measured, model, rule", [
    # STRATA_MODEL served: it, whatever else is listed
    ("b", [{"id": "a"}, {"id": "b"}], (), "b", "configured"),
    ("b", [{"id": "a", "active": False}, {"id": "b", "active": True}], (), "b", "configured"),
    # served but not loaded, nothing else loaded either: it (whatever is asked for is loaded then)
    ("b", [{"id": "a", "active": False}, {"id": "b", "active": False}], (), "b", "configured"),
    # served but not loaded while the gateway has another loaded: the loaded one (review N10 #4: asking for the
    # configured one would make the gateway evict the loaded model)
    ("b", [{"id": "a", "active": True}, {"id": "b", "active": False}], (), "a", "active"),
    # not served, behind a gateway that marks one active: that one (never an unloaded one)
    ("gone", [{"id": "a", "active": False}, {"id": "b", "active": True}, {"id": "c", "active": False}], (), "b",
     "active"),
    # several active: the one a gate was measured on, else the first active
    ("gone", [{"id": "a", "active": True}, {"id": "b", "active": True}], ("b",), "b", "active"),
    ("gone", [{"id": "a", "active": True}, {"id": "b", "active": True}], (), "a", "active"),
    # another way a gateway says it: a status object
    ("gone", [{"id": "a", "status": {"value": "unloaded"}}, {"id": "b", "status": {"value": "loaded"}}], (), "b",
     "active"),
    # only one listed
    ("gone", [{"id": "solo"}], ("other",), "solo", "only"),
    # the model the last passed gate was measured on, if listed
    ("gone", [{"id": "a"}, {"id": "m"}, {"id": "z"}], ("m",), "m", "measured"),
    ("gone", [{"id": "a"}, {"id": "m"}], ("not-listed", "m"), "m", "measured"),
    # else the first listed, with a note
    ("gone", [{"id": "a"}, {"id": "z"}], ("q",), "a", "first"),
    # STRATA_MODEL=auto follows the same table
    ("auto", [{"id": "a", "active": False}, {"id": "b", "active": True}], (), "b", "active"),
    ("", [{"id": "solo"}], (), "solo", "only"),
    ("auto", ["x", "y"], ("y",), "y", "measured"),
])
def test_each_pick_rule(configured, entries, measured, model, rule):
    p = models.pick(configured, entries, measured)
    assert (p.model, p.rule) == (model, rule)
    assert p.switched == (rule != "configured")
    if p.switched:
        note = p.note("http://gw/v1")
        assert f"this run uses {model}" in note and f"STRATA_MODEL={model} in .env" in note
        cold = any(e.get("id") == configured and e.get("active") is False for e in entries if isinstance(e, dict))
        assert ("not served at http://gw/v1" in note) == (configured not in ("", "auto") and not cold)
        assert (f"STRATA_MODEL={configured} is listed at http://gw/v1 but not loaded" in note) == cold


def test_nothing_listed_is_no_pick_and_a_stop():
    assert models.pick("wanted", [], ()) is None
    a = startup.ask_models(settings(), http_client=client(Gateway({})))
    assert a.kind == "empty" and not a.usable and "lists no models" in a.message and "STRATA_BASE_URL" in a.message


def test_every_pick_rule_is_reachable():
    """Each rule decides some listing (none is hidden behind the ones before it)."""
    reached = {models.pick(c, e, m).rule for c, e, m in [
        ("x", ["x"], ()), ("q", [{"id": "a", "active": True}, "b"], ()), ("q", ["a"], ()), ("q", ["a", "b"], ("b",)),
        ("q", ["a", "b"], ())]}
    assert reached == {r.name for r in models.PICK_RULES}


def test_the_measured_rule_reads_the_pins_newest_first(pin):
    strata_info.save_pin({"model": "old"}, "phase 1", pin)
    strata_info.save_pin({"model": "new"}, "phase 3", pin)
    assert strata_info.measured_models() == ["new", "old"]
    assert models.pick("gone", ["a", "old", "new"]).model == "new"


def test_a_gateway_s_answer_picks_its_loaded_model_and_the_run_starts(monkeypatch):
    gw = Gateway({"big": {"active": False}, "loaded": {"active": True}, "small": {"active": False}})
    a = startup.ask_models(settings(), http_client=client(gw))
    assert a.kind == "picked" and a.usable and a.message is None and a.pick.model == "loaded"
    assert startup.model_server_problem(settings(), http_client=client(gw)) is None


def test_old_env_values_behave_as_before(monkeypatch):
    """STRATA_MODEL set to a served model: OK, no note, nothing set for the run, and the client resolves it without
    asking the server (the ceiling's own lookup, scout/budgets.py, is as before)."""
    gw = Gateway({"other": {}, "wanted": {}})
    a = startup.ask_models(settings(), http_client=client(gw))
    assert a.kind == "ok" and a.pick.model == "wanted" and not a.pick.switched
    gw.paths.clear()
    llm = llm_on(gw)
    assert llm.model_for("planner") == "wanted" and gw.paths == []
    llm.chat("planner", [{"role": "user", "content": "hi"}], max_tokens=1024)
    assert gw.sent == ["wanted"] and llm.model_notes == []


# -- the doctor and the startup check -------------------------------------------------------------------------------

@pytest.fixture
def server_env(monkeypatch):
    monkeypatch.setenv("SCOUT_ROUTER", "direct")
    monkeypatch.setenv("STRATA_BASE_URL", "http://gateway.invalid/v1")
    monkeypatch.setenv("STRATA_API_KEY", "none")
    monkeypatch.setenv("STRATA_MODEL", "wanted")
    monkeypatch.setenv("STRATA_BASE_URL_ALTERNATES", "")


MODEL_PROBES = ("settings", "model-server", "api-key", "model", "abilities")


def model_results(gw: Gateway, **kw) -> dict[str, doctor.Result]:
    ctx = doctor.Context(http_client=client(gw), http_seconds=5.0, answer_seconds=5.0, **kw)
    chosen = tuple(p for p in doctor.PROBES if p.name in MODEL_PROBES)
    return {p.name: r for p, r in doctor.run(ctx, chosen)}


def test_the_startup_check_uses_the_gateway_s_model_for_this_process_only(server_env, pin, probing, monkeypatch):
    gw = Gateway({"other": {**GOOD, "active": False}, "loaded": {**GOOD, "active": True}})
    env_before = (ROOT / ".env").read_text() if (ROOT / ".env").exists() else None
    r = model_results(gw)
    m = r["model"]
    assert m.status == "WARN" and m.use == {"STRATA_MODEL": "loaded"}
    assert "STRATA_MODEL=wanted is not served" in m.detail and "the gateway has loaded" in m.detail
    assert "STRATA_MODEL=loaded in .env" in m.fix
    assert r["abilities"].status == "OK" and "tools yes" in r["abilities"].detail
    assert set(gw.sent) == {"loaded"}                        # never an unloaded model
    ctx = doctor.Context(http_client=client(gw), http_seconds=5.0, answer_seconds=5.0)
    report = doctor.startup(ctx)
    assert report.problem is None and os.environ["STRATA_MODEL"] == "loaded"
    assert any("STRATA_MODEL=loaded" in n and ".env is unchanged" in n for n in report.notes)
    assert ((ROOT / ".env").read_text() if (ROOT / ".env").exists() else None) == env_before


def test_a_model_that_calls_no_tools_stops_the_run_with_the_cause(server_env, pin, probing):
    gw = Gateway({"wanted": {**GOOD, "tools": False}})
    r = model_results(gw)
    assert r["model"].status == "OK"
    ab = r["abilities"]
    assert ab.status == "FAIL" and "does not call tools" in ab.detail and "tool_choice=required" in ab.detail
    assert "models --forget wanted" in ab.fix
    report = doctor.startup(doctor.Context(http_client=client(gw), http_seconds=5.0, answer_seconds=5.0))
    assert report.problem and "does not call tools" in report.problem


def test_the_pin_is_a_note_naming_the_model_measured_and_the_one_running(server_env, pin, probing):
    strata_info.save_pin({"model": "measured-one"}, "phase 3 tasks, 2026-12-22", pin)
    gw = Gateway({"wanted": dict(GOOD)})
    r = model_results(gw)
    m = r["model"]
    assert m.status == "WARN" and not m.use
    assert "measured on measured-one (phase 3 tasks, 2026-12-22), running wanted" in m.detail.lower()
    report = doctor.startup(doctor.Context(http_client=client(gw), http_seconds=5.0, answer_seconds=5.0))
    assert report.problem is None                            # never a gate
    assert any("running wanted" in n for n in report.notes)
    strata_info.save_pin({"model": "wanted"}, "phase 4 tasks", pin)
    m = model_results(gw)["model"]
    assert m.status == "OK" and "measured on wanted (phase 4 tasks)" in m.detail


# -- the pin, per model ---------------------------------------------------------------------------------------------

def test_the_pin_keeps_one_entry_per_model_and_switching_back_finds_its_results(pin):
    a = {"model": "a", "n_ctx": 4096, "slots": 1}
    strata_info.save_pin(a, "phase 3 a", pin)
    strata_info.save_pin({"model": "b", "n_ctx": 8192}, "phase 3 b", pin)
    assert strata_info.latest_model(pin) == "b" and strata_info.load_pin(pin)["gate"] == "phase 3 b"
    assert strata_info.pin_for("a", pin)["gate"] == "phase 3 a"
    assert strata_info.differences(a, strata_info.pin_for("a", pin)) == []
    assert strata_info.measured_note("a", pin) == (True, "the gates were measured on a (phase 3 a)")
    measured, said = strata_info.measured_note("c", pin)
    assert not measured and "measured on b (phase 3 b), running c" in said
    strata_info.save_pin({"model": "x"}, "phase 2", pin, model="served-id")   # the id the run sent decides
    assert strata_info.pin_for("served-id", pin)["fingerprint"]["model"] == "x"


def test_an_older_one_pin_file_reads_as_its_model_s(pin):
    pin.write_text(json.dumps({"gate": "old gate", "id": "abc", "fingerprint": {"model": "m1"}}))
    assert strata_info.load_pins(pin) == {"m1": {"gate": "old gate", "id": "abc", "fingerprint": {"model": "m1"}}}
    assert strata_info.load_pin(pin)["gate"] == "old gate" and strata_info.measured_models(pin) == ["m1"]
    strata_info.save_pin({"model": "m2"}, "new gate", pin)
    assert set(strata_info.load_pins(pin)) == {"m1", "m2"}


def test_the_repository_pin_is_in_the_per_model_format_and_keeps_the_measured_entry():
    path = ROOT / "evals" / "strata_pin.json"
    raw = json.loads(path.read_text())
    assert set(raw) == {"latest", "models"} and raw["latest"] in raw["models"]
    entry = raw["models"][raw["latest"]]
    assert entry["id"] == strata_info.fingerprint_id(entry["fingerprint"])
    assert "qwen4-35b-a3b-ud-q5_k_xl" in raw["models"]


def test_the_eval_runner_pins_the_model_it_measured_and_never_a_mix(pin, tmp_path, monkeypatch):
    from evals import phase_tasks as pt

    class A:
        phase, repeats = 3, 3

    class L:
        def model_for(self, role):
            return "measured-model"
    monkeypatch.setattr(pt, "_strata", lambda: ({"model": "alias", "slots": 1}, "fpid"))
    one = [pt.Outcome("t1", 3, status="done", passed=True, model="measured-model") for _ in range(3)]
    assert pt.summarise(one, A, L(), tmp_path) == 0
    assert "`measured-model`" in (tmp_path / "summary.md").read_text()
    assert strata_info.pin_for("measured-model", pin)["gate"].startswith("phase 3 tasks")
    mixed = [pt.Outcome("t1", 3, status="done", passed=True, model=m) for m in ("x", "y", "x")]
    out = tmp_path / "mixed"
    out.mkdir()
    pt.summarise(mixed, A, L(), out)
    assert "no pin" in (out / "summary.md").read_text() and "`x`, `y`" in (out / "summary.md").read_text()
    assert strata_info.pin_for("x", pin) is None and strata_info.latest_model(pin) == "measured-model"


# -- what the model can do ------------------------------------------------------------------------------------------

def test_the_ability_table_is_well_formed():
    names = [a.name for a in models.ABILITIES]
    assert names == ["tools", "images", "coords", "limits", "reasons", "slots"]
    for a in models.ABILITIES:
        assert a.meaning and a.fallback_means and callable(a.probe)
        assert all(n in names[:names.index(a.name)] for n in a.after)
    for kind in ("tools-probe", "reasoning-probe", "coords-probe"):
        assert kind in budgets.BUDGETS


def test_the_abilities_are_probed_once_and_cached_and_again_after_a_fingerprint_change(probing):
    gw = Gateway({"wanted": dict(GOOD)})
    llm = llm_on(gw)
    ab = models.probe(llm, "wanted", fingerprint={"model": "wanted", "slots": 2})
    assert ab.values["tools"] is True and ab.values["images"] is True and ab.values["coords"] == "grid"
    assert ab.values["reasons"] is True and ab.values["slots"] == 2
    assert ab.values["limits"]["output"] == budgets.DEFAULT_MAX_TOKENS
    assert all(ab.sources[n] == "probed" for n in ("tools", "images", "coords", "reasons", "slots"))
    calls = len(gw.sent)
    assert calls >= 3                          # tools, images, coords (reasons read from the image reply)
    p = models.path()
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and str(ROOT) not in str(p)
    again = models.probe(llm, "wanted", fingerprint={"model": "wanted", "slots": 2})
    assert len(gw.sent) == calls and again.values == ab.values                  # cached: no call
    assert again.sources["tools"] == "cached"
    models.probe(llm, "wanted", fingerprint={"model": "wanted", "slots": 2, "template_sha256": "new"})
    assert len(gw.sent) == 2 * calls                                             # another engine: probed again
    with pytest.raises(models.CandidateGone):     # review N10 #2: a probe is pinned to the model it is for, and a
        models.probe(llm, "another", fingerprint=None)    # model that is not served is not kept under another name
    assert gw.sent[-1] == "another" and models.cached("another") is None
    assert llm.model_for("planner") == "wanted"              # the pin was this probe's only


def test_each_fallback(probing):
    class Down:
        def chat(self, *a, **k):
            raise RuntimeError("the engine is restarting")
    ab = models.probe(Down(), "m")
    for a in models.ABILITIES:
        assert ab.values[a.name] == a.fallback, a.name
        assert ab.sources[a.name].startswith(("fallback", "skipped")), a.name
    assert ab.problem is None                               # a failed probe never stops a run
    assert ab.values["tools"] is True and ab.values["images"] is False and ab.values["coords"] is None
    assert models.cached("m") is None                       # never cached: asked again next time

    gw = Gateway({"m": {"tools": True, "images": False}})
    ab = models.probe(llm_on(gw, strata_model="m"), "m")
    assert ab.values["images"] is False and ab.sources["images"] == "probed"
    assert ab.sources["coords"].startswith("skipped") and "reads no images" in ab.sources["coords"]


def test_an_engine_that_does_not_answer_is_asked_once_not_once_per_ability(probing):
    import openai
    calls = []

    class Hung:
        def chat(self, *a, **k):
            calls.append(1)
            raise openai.APITimeoutError(request=httpx.Request("POST", "http://x"))
    ab = models.probe(Hung(), "m")
    assert len(calls) == 1 and ab.problem is None
    assert ab.sources["images"].startswith("skipped") and "did not answer the tools probe" in ab.sources["images"]
    assert models.cached("m") is None


def test_no_tools_cannot_run(probing):
    gw = Gateway({"m": {**GOOD, "tools": False}})
    llm = llm_on(gw, strata_model="m")
    with pytest.raises(models.ModelUnusable, match="does not call tools"):
        models.prepare(llm)
    assert sum("Call the tool" in a for a in gw.asked) == 2           # asked twice: the second with required


def test_a_server_that_refuses_tools_is_no_tools(probing):
    class Refuses:
        def chat(self, role, messages, tools=None, **kw):
            import openai
            if tools:
                raise openai.BadRequestError("tools are not supported by this template", response=httpx.Response(
                    400, request=httpx.Request("POST", "http://x")), body=None)
            return type("R", (), {"tool_calls": [], "text": "ready", "message": None})()
    ab = models.probe(Refuses(), "m", only=("tools",))
    assert ab.values["tools"] is False and ab.problem and "does not call tools" in ab.problem


def test_the_vision_convention_is_chosen_by_the_probe(probing, monkeypatch):
    monkeypatch.delenv("SCOUT_VISION_COORDS", raising=False)
    gw = Gateway({"m": {**GOOD, "coords": "pixels"}})
    llm = llm_on(gw, strata_model="m")
    ab = models.prepare(llm)
    assert ab.values["coords"] == "pixels" and vision.coords_for(llm) == "pixels"
    gw2 = Gateway({"g": dict(GOOD)})
    llm2 = llm_on(gw2, strata_model="g")
    models.prepare(llm2)
    assert vision.coords_for(llm2) == "grid"


def test_the_setting_wins_over_the_probe(probing, monkeypatch):
    monkeypatch.setenv("SCOUT_VISION_COORDS", "grid")
    gw = Gateway({"m": {**GOOD, "coords": "pixels"}})
    llm = llm_on(gw, strata_model="m", vision_coords="grid")
    ab = models.prepare(llm)
    assert ab.sources["coords"].startswith("skipped") and "setting wins" in ab.sources["coords"]
    assert vision.coords_for(llm) == "grid"
    assert not any("black square" in a for a in gw.asked)          # the square was never asked
    monkeypatch.delenv("SCOUT_VISION_COORDS")
    ab = models.prepare(llm_on(gw, strata_model="m"))              # unset later: only the missing ability is asked
    assert ab.sources["coords"] == "probed" and ab.values["coords"] == "pixels"
    assert ab.sources["tools"] == "cached"


def test_reasoning_is_read_from_the_image_reply_else_asked_once(probing):
    """The image probe's reply (made without the no-think flag, as a run's calls are) shows whether the model
    reasons; a model without images is asked one short question of its own."""
    for spec, extra_calls in (({**GOOD, "reasons": True}, 0), ({**GOOD, "reasons": False}, 0),
                              ({"tools": True, "images": "refuse", "reasons": True}, 1)):
        gw = Gateway({"m": spec})
        llm = llm_on(gw, strata_model="m")
        ab = models.probe(llm, "m", only=("images", "reasons"))
        assert ab.values["reasons"] is spec["reasons"] and ab.values["images"] is (spec["images"] is True)
        assert len(gw.sent) == 1 + extra_calls
        models.forget("m")


def test_the_coordinate_picture_tells_the_conventions_apart():
    png = models.spot_png()
    assert vision.png_size(png) == (models.SPOT_W, models.SPOT_H)
    cx, cy, _ = models.SPOT
    answers = {name: vision_coords.from_pixels(name, cx, cy, models.SPOT_W, models.SPOT_H)
               for name in vision_coords.CONVENTIONS}
    assert len(set(answers.values())) == len(answers)
    for name, (ax, ay) in answers.items():           # each convention's right answer, read in every convention
        for other in vision_coords.CONVENTIONS:
            px, py = vision_coords.to_pixels(other, ax, ay, models.SPOT_W, models.SPOT_H)
            assert models.spot_hit({"x": px, "y": py}) == (other == name), (name, other)


def test_the_image_ability_tells_the_agent_and_no_per_run_call_is_made(probing):
    from scout.agent import Scout
    from scout.task import TaskRecord
    from test_phase1 import mock_client
    gw = Gateway({"wanted": {**GOOD, "images": False}})
    llm = llm_on(gw)
    s = Scout(TaskRecord.create("x", tor=False), llm=llm, client_factory=mock_client)
    s.run()
    sent = len(gw.sent)
    assert s._sees_images("planner") is False and len(gw.sent) == sent        # from the abilities: no call


# -- the model changing mid-run -------------------------------------------------------------------------------------

def scout_on(gw: Gateway, objective: str = "Find papers on hydrogen storage.", **kw):
    from scout.agent import Scout
    from scout.resilience import RetryPolicy
    from scout.task import TaskRecord
    from test_phase1 import mock_client
    told: list[str] = []
    s = Scout(TaskRecord.create(objective, tor=False), llm=llm_on(gw, **kw), client_factory=mock_client,
              model_policy=RetryPolicy(attempts=2, base=0, cap=0, max_elapsed=60, sleep=lambda s: None),
              notify=told.append)
    return s, told


SEARCH = call("search_papers", query="hydrogen storage", source="arxiv")


def test_a_run_never_names_two_models(probing, tmp_path, monkeypatch):
    """STRATA_MODEL is not served; the gateway has one model loaded and two that are not: every request of the
    run, every role, names the loaded one, and the unloaded ones are never asked for (no swap)."""
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    gw = Gateway({"cold-a": {**GOOD, "active": False}, "hot": {**GOOD, "active": True},
                  "cold-b": {**GOOD, "active": False}}, script=[SEARCH, SEARCH])
    ctx = doctor.Context(http_client=client(gw), http_seconds=5.0, answer_seconds=5.0)
    chosen = tuple(p for p in doctor.PROBES if p.name in ("settings", "model-server", "api-key", "model"))
    monkeypatch.setenv("STRATA_BASE_URL", "http://gateway.invalid/v1")
    monkeypatch.setenv("STRATA_MODEL", "wanted")
    monkeypatch.setenv("SCOUT_ROUTER", "direct")
    m = dict((p.name, r) for p, r in doctor.run(ctx, chosen))["model"]     # what the startup check sets
    assert m.use == {"STRATA_MODEL": "hot"} and "this run uses hot" in m.detail
    s, told = scout_on(gw, strata_model=m.use["STRATA_MODEL"])
    rec = s.run()
    assert rec.status == "done", rec.report
    assert gw.sent and set(gw.sent) == {"hot"}
    assert gw.models["cold-a"]["active"] is False and gw.models["cold-b"]["active"] is False
    notes = [e.get("text", "") for e in trace.read(rec.dir) if e.get("kind") == "note"]
    assert sum(n.startswith("model: ") for n in notes) == 1 and any(n.startswith("model: hot") for n in notes)


def test_a_run_without_the_startup_check_moves_to_the_served_model_at_its_first_call(probing, tmp_path, monkeypatch):
    """Scout built directly (no startup check): the first call asks STRATA_MODEL, is told it is not served, and
    every later request names the model picked then; the person is told once."""
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    gw = Gateway({"cold": {**GOOD, "active": False}, "hot": {**GOOD, "active": True}}, script=[SEARCH])
    s, told = scout_on(gw)
    rec = s.run()
    assert rec.status == "done", rec.report
    assert gw.sent[0] == "wanted" and set(gw.sent[1:]) == {"hot"} and "cold" not in gw.sent
    assert sum("now uses hot" in t for t in told) == 1


def test_the_model_going_away_mid_run_is_picked_again_with_a_note_and_probed_first(probing, tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    gw = Gateway({"wanted": dict(GOOD), "next": {**GOOD, "coords": "pixels"}}, script=[SEARCH, SEARCH],
                 flip=1, then={"wanted": {"gone": True}})
    s, told = scout_on(gw)
    rec = s.run()
    assert rec.status == "done", rec.report
    switch = gw.sent.index("next")
    assert set(gw.sent[:switch]) == {"wanted"} and set(gw.sent[switch:]) == {"next"}   # no alternation
    assert any("no longer served" in t and "now uses next" in t for t in told)
    # the new model's abilities were probed before its first planner answer: the cache holds it
    assert models.cached("next")["abilities"]["tools"]["value"] is True
    assert models.known_for(s.llm).model == "next" and vision.coords_for(s.llm) == "pixels"
    notes = [e.get("text", "") for e in trace.read(rec.dir) if e.get("kind") == "note"]
    assert any(n.startswith("model: next (was wanted)") for n in notes)


def test_nothing_served_mid_run_pauses_the_task(probing, tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    gw = Gateway({"wanted": dict(GOOD)}, script=[SEARCH, SEARCH], flip=1, then={"wanted": {"gone": True}})
    s, told = scout_on(gw)
    rec = s.run()
    assert (rec.status, rec.pause_reason) == ("waiting", "model-timeout")
    assert "no model this run can use" in rec.report and "lists no model" in rec.report
    assert "python -m scout resume" in rec.report


def test_a_new_model_that_calls_no_tools_pauses_the_task_with_the_cause(probing, tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    gw = Gateway({"wanted": dict(GOOD), "plain": {**GOOD, "tools": False}}, script=[SEARCH, SEARCH],
                 flip=1, then={"wanted": {"gone": True}})
    s, told = scout_on(gw)
    rec = s.run()
    assert (rec.status, rec.pause_reason) == ("waiting", "model-timeout")
    assert "does not call tools" in rec.report


def test_the_gone_recogniser():
    def err(status, message):
        import openai
        resp = httpx.Response(status, request=httpx.Request("POST", "http://x/v1/chat/completions"))
        cls = {400: openai.BadRequestError, 404: openai.NotFoundError, 503: openai.InternalServerError}[status]
        return cls(message, response=resp, body={"error": {"message": message}})
    assert models.gone(err(404, "model 'x' not found"))
    assert models.gone(err(400, "unknown model: x"))
    assert models.gone(err(404, "The model `x` does not exist"))
    assert not models.gone(err(404, "Not Found"))                          # a wrong URL is not a model gone
    assert not models.gone(err(400, "model x is loading, try again"))      # still loading: an outage
    assert not models.gone(err(503, "model x not loaded"))                 # an outage status: retried as one
    assert not models.gone(err(400, "max_tokens must be at most 4096"))


def test_through_litellm_nothing_is_picked():
    gw = Gateway({"planner": dict(GOOD), "browser": dict(GOOD)})
    llm = llm_on(gw, router="litellm")
    assert llm.pick_model() is None and llm.model_for("vision") == "vision"
    assert models.key_for(llm, "planner").startswith("litellm:planner@")


def test_auto_picks_by_the_table_not_the_first_listed():
    gw = Gateway({"cold": {**GOOD, "active": False}, "hot": {**GOOD, "active": True}})
    llm = llm_on(gw, strata_model="auto")
    assert llm.model_for("planner") == "hot" and llm.model_for("extractor") == "hot"
    assert any("STRATA_MODEL=auto: this run uses hot" in n for n in llm.model_notes)


def test_the_eval_runners_ask_for_the_pick_first():
    gw = Gateway({"cold": {**GOOD, "active": False}, "hot": {**GOOD, "active": True}})
    llm = llm_on(gw)
    note = llm.pick_model()
    assert llm.model_for("planner") == "hot" and "STRATA_MODEL=wanted is not served" in note
    assert llm_on(Gateway({"wanted": {}})).pick_model() is None
    with pytest.raises(models.NoModelServed):
        llm_on(Gateway({})).pick_model()


# -- python -m scout models -----------------------------------------------------------------------------------------

def test_scout_models_lists_what_is_served_and_what_scout_knows(probing, monkeypatch, capsys):
    gw = Gateway({"cold": {**GOOD, "active": False}, "hot": {**GOOD, "active": True}})
    models.probe(llm_on(gw, strata_model="hot"), "hot", fingerprint={"slots": 1})
    real = models.report
    monkeypatch.setattr(models, "report", lambda **kw: real(settings(), http_client=client(gw)))
    assert scout.cli.main(["models"]) == 0
    out = capsys.readouterr().out
    assert " * hot [active]: tools yes; images yes; coords grid" in out
    assert "   cold [not loaded]: not probed yet" in out
    assert "a run uses hot (the model the gateway has loaded" in out and "STRATA_MODEL=hot in .env" in out
    assert scout.cli.main(["models", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["pick"]["model"] == "hot" and [r["active"] for r in data["models"]] == [False, True]
    assert scout.cli.main(["models", "--forget", "hot"]) == 0
    assert "forgot" in capsys.readouterr().out and models.cached("hot") is None
    assert gw.sent.count("cold") == 0                         # listing never asks for a model


def test_the_doctor_shows_the_picked_model_and_its_abilities(server_env, pin, probing, capsys, monkeypatch):
    gw = Gateway({"hot": {**GOOD, "active": True}})
    monkeypatch.setattr(doctor, "PROBES", tuple(p for p in doctor.PROBES if p.name in MODEL_PROBES))
    real_context = doctor.Context
    monkeypatch.setattr(doctor, "Context", lambda **kw: real_context(http_client=client(gw), **kw))
    scout.cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "this run uses hot" in out and "abilities" in out and "hot: tools yes" in out


def test_the_image_probe_picture_is_large_enough_for_an_image_encoder():
    # The orchestrator's fix (2026-12-23): a 16x16 picture reached a model that reads images well as white (its
    # encoder pads tiny images), so Scout sent it text instead of screenshots. The probe's picture is at least 64 px.
    from scout import models
    from scout.computer.capture import decode
    img = decode(models._red_png()).image
    assert img.width >= 64 and img.height >= 64
