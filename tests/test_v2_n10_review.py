"""V2 N10, the second model's review (GPT Sol, 2026-12-25): one test (or more) per finding, each failing before its
fix. Offline: the in-process model gateway of tests/test_v2_n10.py (httpx.MockTransport), extended here to record
every request's body, to list per-model fields, and to misbehave per model."""

from __future__ import annotations

import dataclasses
import json
import threading

import httpx
import pytest

from scout import doctor, models, trace, vision
from scout.llm import LLM
from test_v2_n10 import GOOD, SEARCH, Gateway, call, client, llm_on, settings
from timing import quiet, wait_for


@pytest.fixture
def probing(monkeypatch):
    monkeypatch.setattr(models, "probe", models.real_probe)


class Gw(Gateway):
    """The test gateway, also recording each chat request's body (`bodies`), listing `fields` per model (e.g. its
    output limit), and per model: `status` (an error status and message for every chat request), `hold` (an Event
    its tool probe waits on), `cut` (tool probe replies cut off by the length limit, empty), `image_error` (a 400 for
    an image)."""

    def __init__(self, models_: dict, **kw):
        super().__init__(models_, **kw)
        self.bodies: list[dict] = []

    def listing(self) -> list[dict]:
        out = super().listing()
        for e in out:
            e.update(self.models[e["id"]].get("fields") or {})
        return out

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content)
            self.bodies.append(body)
            spec = self.models.get(body["model"]) or {}
            tools = [t["function"]["name"] for t in body.get("tools") or []]
            if spec.get("status") and not spec.get("gone"):
                code, message = spec["status"]
                self.sent.append(body["model"])
                return httpx.Response(code, json={"error": {"message": message}})
            if "ready" in tools and spec.get("hold") is not None:
                spec["hold"].wait(30)
            if "ready" in tools and spec.get("cut"):
                self.sent.append(body["model"])
                return httpx.Response(200, json={
                    "id": "c", "object": "chat.completion", "created": 0, "model": body["model"],
                    "choices": [{"index": 0, "finish_reason": "length",
                                 "message": {"role": "assistant", "content": spec.get("partial", "")}}]})
            last = (body.get("messages") or [{}])[-1].get("content")
            if spec.get("image_error") and isinstance(last, list):
                self.sent.append(body["model"])
                return httpx.Response(400, json={"error": {"message": spec["image_error"]}})
        return super().__call__(request)

    def asked_of(self, model: str, *, probes: bool = True) -> list[dict]:
        """The bodies sent for `model`; probes=False: only those that are no ability probe."""
        out = [b for b in self.bodies if b["model"] == model]
        if not probes:
            out = [b for b in out if not _is_probe(b)]
        return out


def _is_probe(body: dict) -> bool:
    text = json.dumps(body.get("messages"))
    return any(w in text for w in ("Call the tool `ready`", "What colour is this image", "black square",
                                   "Reply with the single word: ready"))


def chat(llm, role="planner", **kw):
    return llm.chat(role, [{"role": "user", "content": "hi"}], max_retries=0, **kw)


# -- #1: an ability probe never shows the API key -------------------------------------------------------------------

SECRET = "sk-test-0123456789abcdefSECRET"


def test_a_probe_s_failure_never_shows_the_key(probing, monkeypatch):
    """A gateway that echoes the key it was sent in a 401 (and another that echoes it deep in a 400): the ability
    summary keeps the status and class of the 401 only, and the 400's text with the key removed before it is cut."""
    gw = Gw({"wanted": {**GOOD, "status": (401, f"Incorrect API key provided: {SECRET}")}})
    llm = llm_on(gw, strata_api_key=SECRET)
    ab = models.probe(llm, "wanted")
    shown = ab.summary() + json.dumps(ab.sources)
    assert SECRET not in shown and SECRET[:10] not in shown
    assert "AuthenticationError (HTTP 401)" in ab.sources["tools"]

    deep = "x" * 45 + f" bad request for key {SECRET} padding"     # a plain cut at 120 would end inside the key
    gw = Gw({"wanted": {**GOOD, "status": (400, deep)}})
    ab = models.probe(llm_on(gw, strata_api_key=SECRET), "wanted")
    shown = ab.summary() + json.dumps(ab.sources)
    assert SECRET[:12] not in shown and "[key" in shown         # removed whole, then cut: no fragment left

    # the doctor's abilities result, which the startup check prints and a task trace keeps
    monkeypatch.setenv("SCOUT_ROUTER", "direct")
    monkeypatch.setenv("STRATA_BASE_URL", "http://gateway.invalid/v1")
    monkeypatch.setenv("STRATA_API_KEY", SECRET)
    monkeypatch.setenv("STRATA_MODEL", "wanted")
    monkeypatch.setenv("STRATA_BASE_URL_ALTERNATES", "")
    gw = Gw({"wanted": {**GOOD, "status": (401, f"Incorrect API key provided: {SECRET}")}})   # lists, refuses
    ctx = doctor.Context(http_client=client(gw), http_seconds=5.0, answer_seconds=5.0)
    chosen = tuple(p for p in doctor.PROBES if p.name in ("settings", "model-server", "api-key", "model", "abilities"))
    results = {p.name: r for p, r in doctor.run(ctx, chosen)}
    for r in results.values():
        assert SECRET not in (r.detail or "") + (r.fix or "")


# -- #2: a switch never recurses, and a probe is pinned to its candidate --------------------------------------------

class Alternating(Gw):
    """Every chat request is refused as "model not found"; the /models answer lists the other of a and b than the
    one last asked for (a gateway swapping between two models)."""

    def __init__(self):
        super().__init__({"a": dict(GOOD), "b": dict(GOOD)})
        self.last = "a"

    def __call__(self, request):
        if request.url.path.endswith("/models"):
            mid = "b" if self.last == "a" else "a"
            return httpx.Response(200, json={"object": "list", "data": [{"id": mid, "object": "model"}]})
        body = json.loads(request.content)
        self.bodies.append(body)
        self.last = body["model"]
        return httpx.Response(404, json={"error": {"message": f"model '{body['model']}' not found"}})


def test_a_switch_is_bounded_and_never_switches_inside_a_probe(probing):
    gw = Alternating()
    llm = llm_on(gw, strata_model="a")
    with pytest.raises(models.NoModel):
        chat(llm, max_tokens=1024)
    assert [b["model"] for b in gw.bodies] == ["a", "b"]   # the call, and b's tool probe (pinned: it stops there)
    assert models.cached("a") is None and models.cached("b") is None


def test_a_candidate_gone_in_its_probe_is_passed_over_and_its_abilities_never_kept_under_another(probing):
    """a goes away; b is listed (active) but its probe is told it is not served; c works: the run uses c, c's
    abilities are kept under c, nothing under b, and the call is retried on c (never on the rejected b)."""
    gw = Gw({"a": {**GOOD, "gone": True}, "b": {**GOOD, "active": True,
                                                  "status": (404, "model 'b' not found")}, "c": dict(GOOD)})
    llm = llm_on(gw, strata_model="a")
    r = chat(llm, max_tokens=1024)
    assert r.text and llm.current_model() == "c"
    assert models.cached("b") is None and models.cached("c")["abilities"]["tools"]["value"] is True
    assert models.known_for(llm).model == "c"
    assert not gw.asked_of("b", probes=False)                  # b was only ever probed
    assert gw.asked_of("c", probes=False)[-1]["messages"][0]["content"] == "hi"


# -- #3: a replacement is used only once it passed its probe ---------------------------------------------------------

def test_a_parallel_call_never_uses_the_replacement_before_its_probe_passed(probing):
    hold = threading.Event()
    gw = Gw({"a": {**GOOD, "gone": True}, "b": {**GOOD, "tools": False, "hold": hold}})
    llm = llm_on(gw, strata_model="a")
    errors: dict[str, BaseException] = {}

    def run(role):
        try:
            chat(llm, role, max_tokens=1024)
        except BaseException as e:  # noqa: BLE001
            errors[role] = e
    first = threading.Thread(target=run, args=("planner",))
    first.start()
    wait_for(lambda: any(b["model"] == "b" for b in gw.bodies), timeout=10)     # b's tool probe is held
    second = threading.Thread(target=run, args=("extractor",))
    second.start()
    quiet(0.5)
    assert not gw.asked_of("b", probes=False)                  # the extractor call waits for the switch
    hold.set()
    first.join(20)
    second.join(20)
    assert isinstance(errors.get("planner"), models.ModelUnusable)
    assert isinstance(errors.get("extractor"), models.NoModel)
    assert not gw.asked_of("b", probes=False) and "b" not in llm.answered     # b never answered a run's call
    assert llm.current_model() != "b"


# -- #4: readiness over listing, and the model just rejected is not picked again ------------------------------------

def test_a_configured_model_the_gateway_has_not_loaded_does_not_evict_the_loaded_one(probing):
    gw = Gw({"cold": {**GOOD, "active": False}, "hot": {**GOOD, "active": True}})
    llm = llm_on(gw, strata_model="cold")
    note = llm.pick_model()
    assert llm.model_for("planner") == "hot"
    assert "STRATA_MODEL=cold is listed" in note and "not loaded" in note and "Load cold there" in note
    assert "STRATA_MODEL=hot in .env" in note
    chat(llm, max_tokens=1024)
    assert "cold" not in gw.sent and gw.models["hot"]["active"] is True


def test_a_model_rejected_by_name_but_still_listed_is_not_picked_again(probing):
    gw = Gw({"wanted": {**GOOD, "status": (404, "model 'wanted' not found")}, "other": dict(GOOD)})
    llm = llm_on(gw)
    r = chat(llm, max_tokens=1024)
    assert r.text and llm.current_model() == "other"
    assert [b["model"] for b in gw.bodies if not _is_probe(b)] == ["wanted", "other"]


# -- #5: only definite answers are cached ---------------------------------------------------------------------------

@pytest.mark.parametrize("error", ["image preprocessing failed, try again", "image cannot be decoded right now"])
def test_a_temporary_image_error_is_not_cached_as_no_images(probing, error):
    gw = Gw({"m": {**GOOD, "image_error": error}})
    llm = llm_on(gw, strata_model="m")
    ab = models.probe(llm, "m")
    assert ab.values["images"] is False and ab.sources["images"].startswith("fallback")
    assert "images" not in (models.cached("m") or {}).get("abilities", {})
    del gw.models["m"]["image_error"]                          # recovered
    ab = models.probe(llm, "m")
    assert ab.values["images"] is True and ab.sources["images"] == "probed"
    # a refusal of images is definite: cached as no
    gw2 = Gw({"t": {**GOOD, "image_error": "image input is not supported by this model"}})
    ab = models.probe(llm_on(gw2, strata_model="t"), "t")
    assert ab.values["images"] is False and ab.sources["images"] == "probed"
    assert models.cached("t")["abilities"]["images"]["value"] is False


@pytest.mark.parametrize("partial", ["", "I will call"])
def test_cut_off_tool_replies_never_make_a_model_unusable(probing, partial):
    gw = Gw({"m": {**GOOD, "cut": True, "partial": partial}})
    llm = llm_on(gw, strata_model="m")
    ab = models.probe(llm, "m")
    assert ab.problem is None and ab.sources["tools"].startswith("fallback")
    assert "tools" not in (models.cached("m") or {}).get("abilities", {})
    models.prepare(llm)                                         # the run goes on
    gw.models["m"]["cut"] = False
    assert models.probe(llm, "m").sources["tools"] == "probed"


def test_an_unrelated_400_is_not_a_refusal_of_tools(probing):
    class Odd:
        def chat(self, role, messages, tools=None, **kw):
            import openai
            raise openai.BadRequestError("max_tokens exceeds the function limit of the engine", response=httpx.Response(
                400, request=httpx.Request("POST", "http://x")), body=None)
    ab = models.probe(Odd(), "m", only=("tools",))
    assert ab.problem is None and ab.sources["tools"].startswith("fallback")


# -- #6: the retry after a switch is built for the new model --------------------------------------------------------

def test_the_retry_after_a_switch_uses_the_new_model_s_budget(probing):
    gw = Gw({"a": {**GOOD, "fields": {"max_output_tokens": 8192}}, "b": {**GOOD, "fields": {"max_output_tokens": 1024}}})
    llm = llm_on(gw, strata_model="a")
    chat(llm)                                                    # at a's ceiling
    assert gw.asked_of("a", probes=False)[-1]["max_tokens"] == 8192
    gw.models["a"]["gone"] = True
    chat(llm)
    assert llm.current_model() == "b"
    assert gw.asked_of("b", probes=False)[-1]["max_tokens"] <= 1024


def test_an_image_is_not_resent_to_a_replacement_that_reads_none(probing):
    gw = Gw({"a": {**GOOD, "gone": True},
             "b": {"tools": True, "images": False, "image_error": "image input is not supported"}})
    llm = llm_on(gw, strata_model="a")
    png = models._red_png()
    import base64
    msg = [{"role": "user", "content": [{"type": "image_url", "image_url": {
        "url": "data:image/png;base64," + base64.b64encode(png).decode()}}, {"type": "text", "text": "Describe it."}]}]
    with pytest.raises(models.ModelSwitched):
        llm.chat("vision", msg, max_retries=0, max_tokens=1024)
    assert llm.current_model() == "b"
    assert not gw.asked_of("b", probes=False)                    # nothing but its probe was sent to b


def test_the_planner_turn_is_built_again_after_a_switch(probing, tmp_path, monkeypatch):
    """A desktop frame in the transcript; the model goes away; the replacement reads no images: the planner's next
    request to it holds no image (the frame is one line), and its budget is the new model's ceiling."""
    from scout.agent import Scout
    from scout.resilience import RetryPolicy
    from scout.task import TaskRecord
    from test_phase1 import mock_client
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    gw = Gw({"wanted": {**GOOD, "fields": {"max_output_tokens": 8192}},
             "next": {"tools": True, "images": False, "image_error": "image input is not supported",
                      "fields": {"max_output_tokens": 2048}}},
            script=[SEARCH, SEARCH], flip=1, then={"wanted": {"gone": True}})
    rec = TaskRecord.create("Find papers on hydrogen storage.", tor=False)
    frame = tmp_path / "frame.png"
    frame.write_bytes(models._red_png())
    rec.messages = [{"role": "system", "content": "You are Scout."},
                    {"role": "user", "content": rec.objective},
                    {"role": "user", "content": "[Scout] the desktop", "scout_frame": {"paths": [str(frame)],
                                                                                         "what": "a desktop"}}]
    rec.save()
    s = Scout(rec, llm=llm_on(gw), client_factory=mock_client,
              model_policy=RetryPolicy(attempts=2, base=0, cap=0, max_elapsed=60, sleep=lambda s: None))
    out = s.run()
    assert out.status == "done", out.report
    planner = [b for b in gw.asked_of("next", probes=False) if "finish" in json.dumps(b.get("tools") or [])]
    assert planner and not any("image_url" in json.dumps(b["messages"]) for b in planner)
    assert all(b["max_tokens"] <= 2048 for b in planner)
    assert any("image_url" in json.dumps(b["messages"]) for b in gw.asked_of("wanted", probes=False))


# -- #7: open vision helpers follow the model in use ----------------------------------------------------------------

def test_open_vision_helpers_read_the_new_model_s_convention(probing, monkeypatch):
    from scout.approvals import ApprovalPolicy
    from scout.computer.fake import FakeBackend
    from scout.computer.loop import ComputerSession
    monkeypatch.delenv("SCOUT_VISION_COORDS", raising=False)
    gw = Gw({"a": {**GOOD, "coords": "pixels"}, "b": dict(GOOD)})
    llm = llm_on(gw, strata_model="a")
    models.prepare(llm)
    tools = vision.VisionTools(llm, lambda: None, lambda a: True)
    session = ComputerSession(FakeBackend(), llm=llm, policy=ApprovalPolicy("auto"))
    assert tools.coords == "pixels" and session.coords == "pixels"
    gw.models["a"]["gone"] = True
    chat(llm, max_tokens=1024)
    assert llm.current_model() == "b"
    assert tools.coords == "grid" and session.coords == "grid"
    got = vision.locate(llm, models.spot_png(), models.SPOT_TARGET, tools.coords)
    assert models.spot_hit(got)                                 # the new model's grid answer, read as grid
    assert vision.VisionTools(llm, lambda: None, lambda a: True, coords="pixels").coords == "pixels"   # given: kept


def test_a_replacement_with_no_known_convention_gets_the_default_not_the_old_one(probing, monkeypatch):
    monkeypatch.delenv("SCOUT_VISION_COORDS", raising=False)
    gw = Gw({"a": {**GOOD, "coords": "pixels"}, "b": {"tools": True, "images": False}})
    llm = llm_on(gw, strata_model="a")
    models.prepare(llm)
    assert vision.coords_for(llm) == "pixels"
    gw.models["a"]["gone"] = True
    chat(llm, max_tokens=1024)
    assert llm.current_model() == "b" and vision.coords_for(llm) == "grid"


# -- #8: the cache is per serving endpoint, and a fingerprint probes an unfingerprinted entry again -----------------

def test_a_model_id_behind_another_endpoint_is_probed_again(probing):
    here = Gw({"m": dict(GOOD)})
    models.probe(llm_on(here, strata_model="m"), "m")                       # no fingerprint
    there = Gw({"m": {**GOOD, "tools": False}})
    llm = LLM(settings(strata_model="m", strata_base_url="http://other.invalid/v1"), http_client=client(there))
    ab = models.probe(llm, "m", fingerprint={"model": "m", "template_sha256": "t2"})
    assert ab.sources["tools"] == "probed" and ab.values["tools"] is False
    assert models.cached("m", "http://gateway.invalid/v1")["abilities"]["tools"]["value"] is True   # kept apart


def test_a_fingerprint_now_known_probes_an_entry_that_had_none(probing):
    gw = Gw({"m": dict(GOOD)})
    llm = llm_on(gw, strata_model="m")
    models.probe(llm, "m")
    calls = len(gw.bodies)
    models.probe(llm, "m")
    assert len(gw.bodies) == calls                                         # no fingerprint either time: cached
    ab = models.probe(llm, "m", fingerprint={"model": "m", "slots": 1})
    assert len(gw.bodies) > calls and ab.sources["tools"] == "probed"


def test_an_older_models_file_still_loads(probing):
    p = models.path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"version": 1, "models": {"m": {
        "abilities": {"tools": {"value": True, "at": "x"}, "images": {"value": False, "at": "x"}},
        "fingerprint": None, "probed_at": "2026-12-23T10:00:00"}}}))
    gw = Gw({"m": dict(GOOD)})
    ab = models.probe(llm_on(gw, strata_model="m"), "m", only=("tools", "images"))
    assert ab.sources["tools"] == "probed" and ab.values["images"] is True and gw.bodies
    assert models.forget("m") and models.cached("m") is None


# -- #9: a gate from a task that used two models pins nothing --------------------------------------------------------

def test_a_task_answered_by_two_models_pins_nothing(tmp_path, monkeypatch):
    from evals import phase_tasks as pt
    from scout import strata_info
    pin = tmp_path / "pin.json"
    monkeypatch.setattr(strata_info, "PIN", pin)
    gw = Gw({"a": dict(GOOD), "b": dict(GOOD)})
    llm = llm_on(gw, strata_model="a")

    def run_one(t, llm_, rigor):
        chat(llm_, max_tokens=1024)
        if t["id"] == "t1" and not gw.models["a"].get("gone"):
            gw.models["a"]["gone"] = True                        # the engine swaps its model during t1
        chat(llm_, max_tokens=1024)
        return pt.Outcome(t["id"], 3, status="done", passed=True)
    monkeypatch.setattr(pt, "run_one", run_one)
    monkeypatch.setattr(pt, "_strata", lambda: ({"model": "b", "slots": 1}, "fpid"))
    tasks = [{"id": "t1", "phase": 3}, {"id": "t2", "phase": 3}]
    outcomes = []
    for rep in (1, 2, 3):
        outcomes += pt.run_set(tasks, llm, set(), tmp_path, rep)
    assert outcomes[0].models == ["a", "b"] and outcomes[1].models == ["b"]

    class A:
        phase, repeats = 3, 3
    pt.summarise(outcomes, A, llm, tmp_path)
    text = (tmp_path / "summary.md").read_text()
    assert "no pin" in text and "`a`, `b`" in text
    assert strata_info.pin_for("b", pin) is None and strata_info.pin_for("a", pin) is None


# -- #10: switch notices go to the task running ----------------------------------------------------------------------

def test_a_reused_client_tells_the_task_running_now(probing, tmp_path, monkeypatch):
    from scout.agent import Scout
    from scout.resilience import RetryPolicy
    from scout.task import TaskRecord
    from test_phase1 import mock_client
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    gw = Gw({"wanted": dict(GOOD), "next": dict(GOOD)}, script=[], flip=1, then={"wanted": {"gone": True}})
    llm = llm_on(gw)
    told: dict[str, list] = {"one": [], "two": []}

    def task(name):
        return Scout(TaskRecord.create(f"Task {name}.", tor=False), llm=llm, client_factory=mock_client,
                     model_policy=RetryPolicy(attempts=2, base=0, cap=0, max_elapsed=60, sleep=lambda s: None),
                     notify=told[name].append)
    one = task("one")
    r1 = one.run()
    assert r1.status == "done" and llm.on_model_change is None          # released at the run's end
    gw.script = [SEARCH]
    r2 = task("two").run()
    assert llm.current_model() == "next"
    assert any("now uses next" in t for t in told["two"]) and not any("now uses next" in t for t in told["one"])
    first = [e.get("text", "") for e in trace.read(r1.dir) if e.get("kind") == "note"]
    second = [e.get("text", "") for e in trace.read(r2.dir) if e.get("kind") == "note"]
    assert not any(n.startswith("model: next") for n in first) and any(n.startswith("model: next") for n in second)


def test_a_switch_during_budget_lookup_keeps_the_selected_models_ceiling(probing, monkeypatch):
    gw = Gw({"a": {**GOOD, "fields": {"max_output_tokens": 8192}},
             "b": {**GOOD, "fields": {"max_output_tokens": 1024}}})
    llm = llm_on(gw, strata_model="a")
    original = llm.max_output
    selected, switched = threading.Event(), threading.Event()

    def ceiling(role="planner"):
        if role == "extractor":
            selected.set()
            assert switched.wait(10)
        return original(role)

    def switch():
        assert selected.wait(10)
        llm.switch_from("a")
        switched.set()

    monkeypatch.setattr(llm, "max_output", ceiling)
    worker = threading.Thread(target=switch)
    worker.start()
    try:
        chat(llm, "extractor")
    finally:
        worker.join(10)
    assert llm.current_model() == "b"
    assert gw.asked_of("a", probes=False)[0]["max_tokens"] == 8192
    assert llm.max_output() == 1024


def test_replacement_probes_during_preparation_hold_the_runs_slot(probing, tmp_path, monkeypatch):
    from scout import engine
    eng = engine.Engine(tmp_path)
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "1")
    seen = []

    class Checked(Gw):
        def __call__(self, request):
            if request.url.path.endswith("/chat/completions"):
                seen.append((json.loads(request.content)["model"], eng.in_flight()))
            return super().__call__(request)

    gw = Checked({"a": {**GOOD, "gone": True}, "b": dict(GOOD)})
    llm = engine.EngineLLM(llm_on(gw, strata_model="a"), "task", eng, wait=1)
    assert models.prepare(llm).model == "b"
    assert set(seen) == {("a", 1), ("b", 1)}
    assert eng.in_flight() == 0


@pytest.mark.parametrize("queued", [False, True])
def test_location_rebuilds_the_prompt_and_decodes_with_the_replacement(probing, monkeypatch, queued):
    monkeypatch.delenv("SCOUT_VISION_COORDS", raising=False)
    gw = Gw({"a": {**GOOD, "coords": "pixels"}, "b": dict(GOOD)})
    llm = llm_on(gw, strata_model="a")
    models.prepare(llm)
    gw.models["a"]["gone"] = True
    if queued:
        original = llm.chat

        def switch_before_send(*args, **kwargs):
            monkeypatch.setattr(llm, "chat", original)
            llm.switch_from("a")
            return original(*args, **kwargs)
        monkeypatch.setattr(llm, "chat", switch_before_send)
    got = vision.locate(llm, models.spot_png(), "the black square marked test-location")
    assert got["coords"] == "grid" and models.spot_hit(got)
    prompts = [b["messages"][-1]["content"][-1]["text"] for b in gw.asked_of("b")
               if "test-location" in json.dumps(b)]
    assert len(prompts) == 1 and "0-1000 grid" in prompts[0]


def test_location_does_not_resend_an_image_to_a_text_only_replacement(probing, monkeypatch):
    monkeypatch.delenv("SCOUT_VISION_COORDS", raising=False)
    gw = Gw({"a": {**GOOD, "gone": True}, "b": {**GOOD, "images": "refuse"}})
    llm = llm_on(gw, strata_model="a")
    with pytest.raises(models.ModelSwitched):
        vision.locate(llm, models.spot_png(), "test-location")
    assert not gw.asked_of("b", probes=False)


@pytest.mark.parametrize("override, expected", [(None, (962, 234)), ("pixels", (752, 293))])
def test_vision_click_keeps_only_an_explicit_override_on_switch(probing, monkeypatch, override, expected):
    from test_v2_q9 import FakeScreen
    monkeypatch.delenv("SCOUT_VISION_COORDS", raising=False)
    gw = Gw({"a": {**GOOD, "coords": "pixels"}, "b": dict(GOOD)})
    llm = llm_on(gw, strata_model="a")
    models.prepare(llm)
    screen = FakeScreen()
    tools = vision.VisionTools(llm, lambda: screen, lambda a: True, coords=override)
    assert tools.coords == "pixels"
    gw.models["a"]["gone"] = True
    tools.click({"target": "black square"})
    assert screen.clicks == [expected]  # 752,293 on a grid maps to 962,234 on the fake 1280x800 screen
