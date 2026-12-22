"""V2 Q9: vision coordinates. The vision role answers on a 0–1000 grid (or in pixels, by setting); code converts the
answer to screenshot pixels; a label that disagrees with the element at the point is a miss; the desktop password
question names the point in the same convention; the vision eval goes through `vision.locate`/`vision.look`; no eval
suite asks for fewer than 512 tokens. Offline: a fake vision model and a fake screen."""

from __future__ import annotations

import ast
import inspect
import json
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from evals import core as eval_core
from evals import run as eval_run
from evals.suites import SUITES
from evals.suites import vision as vision_suite
from scout import budgets, config, vision, vision_coords
from scout.llm import LLM
from test_smoke import _env, mock_url  # noqa: F401  (the mock server fixture)

ROOT = Path(__file__).resolve().parent.parent
W, H = 1280, 800


def png(w: int = W, h: int = H, tag: bytes = b"") -> bytes:
    """Enough of a PNG for `png_size` (the fake model never decodes it)."""
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II", w, h) + b"\0" * 8 + tag


class Eyes:
    """A fake vision model: `where` answers a locate prompt, `answer` any other question."""

    def __init__(self, where=None, answer="no", settings=None):
        self.where, self.answer, self.prompts = where, answer, []
        if settings is not None:
            self.settings = settings

    def chat(self, role, messages, **kw):
        assert role == "vision" and kw.get("max_tokens", 0) >= 512
        prompt = messages[-1]["content"][1]["text"]
        self.prompts.append(prompt)
        text = (self.where if isinstance(self.where, str) else json.dumps(self.where)) if "Find:" in prompt \
            else self.answer
        return SimpleNamespace(text=text, tool_calls=[], raw=None, latency_s=0.0,
                               prompt_tokens=None, completion_tokens=None)


class FakeScreen:
    """A screen that records what reached it; `element` is what `at()` finds (None: the screen cannot tell)."""
    name = "fake"

    def __init__(self, element=None, focused=None):
        self.element, self._focused = element, focused
        self.clicks: list[tuple[int, int]] = []
        self.typed: list[str] = []
        self.points: list[tuple[int, int]] = []

    def shot(self) -> bytes:
        return png(tag=str(len(self.clicks) + len(self.typed)).encode())

    def click(self, x, y):
        self.clicks.append((x, y))

    def type_text(self, text):
        self.typed.append(text)

    def key(self, key):
        pass

    def scroll(self, dy):
        pass

    def at(self, x, y):
        self.points.append((x, y))
        return self.element

    def focused(self):
        return self._focused

    def state(self):
        return {"url": "https://example.test/"}


def tools(eyes, screen, coords=None, approve=lambda s: True):
    return vision.VisionTools(llm=eyes, screen=lambda: screen, approve=approve, coords=coords)


# -- conversion -----------------------------------------------------------------------------------------------------

def test_a_grid_answer_converts_to_pixels():
    eyes = Eyes(where={"x": 500, "y": 250, "label": "Next"})
    got = vision.locate(eyes, png(), "the Next button", coords="grid")
    assert (got["x"], got["y"]) == (round(500 * 1279 / 1000), round(250 * 799 / 1000)) == (640, 200)
    assert got["coords"] == "grid" and got["answer"] == [500, 250] and got["label"] == "Next"
    prompt = eyes.prompts[-1]
    assert "0-1000 grid" in prompt and "1280" not in prompt and "800" not in prompt   # the size is not stated
    assert "Find: the Next button" in prompt
    for gx, gy, px, py in [(0, 0, 0, 0), (1000, 1000, 1279, 799), (1000, 0, 1279, 0), (333.3, 666.6, 426, 533)]:
        eyes.where = {"x": gx, "y": gy, "label": ""}
        got = vision.locate(eyes, png(), "it", coords="grid")
        assert (got["x"], got["y"]) == (px, py)


def test_a_pixel_answer_is_read_as_pixels():
    eyes = Eyes(where={"x": 640, "y": 200, "label": "Next"})
    got = vision.locate(eyes, png(), "the Next button", coords="pixels")
    assert (got["x"], got["y"], got["coords"]) == (640, 200, "pixels")
    assert "The screenshot is 1280x800 pixels" in eyes.prompts[-1]
    eyes.where = {"x": 1279.4, "y": 799.4}
    assert (vision.locate(eyes, png(), "it", coords="pixels")["x"]) == 1279


def test_the_conversion_maps_back_both_ways_without_state():
    # C8 will locate on a crop and map the point back: the functions take a point and a size, nothing else.
    for w, h in [(1280, 800), (640, 400), (300, 300), (1920, 1080)]:
        for px in range(0, w, 7):
            g, _ = vision_coords.from_pixels("grid", px, 0, w, h)
            assert 0 <= g <= 1000
            assert abs(vision_coords.to_pixels("grid", g, 0, w, h)[0] - px) <= 1
        for g in range(0, 1001, 9):
            px, _ = vision_coords.to_pixels("grid", g, 0, w, h)
            assert 0 <= px < w
            assert abs(vision_coords.from_pixels("grid", px, 0, w, h)[0] - g) <= max(1, round(1000 / (w - 1)))
    assert vision_coords.to_pixels("pixels", 12, 34, W, H) == (12, 34) == vision_coords.from_pixels("pixels", 12, 34, W, H)


@pytest.mark.parametrize("coords, answer, said", [
    ("grid", {"x": 1001, "y": 5}, "(1001, 5) is outside the 0-1000 grid"),
    ("grid", {"x": 10, "y": -1}, "(10, -1) is outside the 0-1000 grid"),
    ("grid", {"x": 1280, "y": 400}, "(1280, 400) is outside the 0-1000 grid"),     # a pixel answer on the grid
    ("pixels", {"x": 1280, "y": 5}, "(1280, 5) is outside the 1280x800 screen"),
    ("pixels", {"x": 5, "y": -3}, "(5, -3) is outside the 1280x800 screen"),
    ("grid", {"x": "left", "y": 5}, "bad coordinates"),
    ("grid", {"x": None, "y": 5}, "bad coordinates"),
    ("grid", '{"x": NaN, "y": 5}', "bad coordinates"),
    ("pixels", '{"x": Infinity, "y": 5}', "bad coordinates"),
])
def test_a_value_outside_the_range_is_a_miss(coords, answer, said):
    got = vision.locate(Eyes(where=answer), png(), "it", coords=coords)
    assert said in got["missing"] and "x" not in got


def test_an_out_of_range_answer_clicks_nothing():
    scr = FakeScreen(element={"label": "Next"})
    out = tools(Eyes(where={"x": 1200, "y": 300, "label": "Next"}), scr, coords="grid").call(
        "vision_click", {"target": "Next"})
    assert "outside the 0-1000 grid" in out["error"] and not scr.clicks and not scr.points


# -- the element check ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("said, seen, agree", [
    ("Next", "Next »", True),
    ("Submit application", "Submit", True),                       # one contains the other
    ("reject  non-essential", "Reject non-essential cookies", True),
    ("Email me when dataset changes", "Email me when this dataset changes", True),
    ("Download CSV file", "CSV export", True),                    # half of the shorter one's words
    ("Next page", "Delete account", False),
    ("Save draft", "Submit application", False),
    ("Go", "Google", False),                                      # whole words only
    ("x", "Export", False),
    ("ok", "Book now", False),
    ("Sign-in", "Sign in", True),                                 # punctuation splits words
    ("Signin", "Sign-in", True),                                  # the same written together
    ("Non essential", "Reject non-essential", True),
    ("Reject all", "Accept all", False),                          # opposite words never agree
    ("Next page", "Previous page", False),
    ("Cancel order", "Place order", False),
    ("Save account", "Delete account", False),
    ("Sign in", "Sign out", False),
    ("Cancel order", "Submit order", False),
    ("Do not consent", "Consent", False),                         # a negation in one label only
    ("Refuse all", "Accept all", False),
    ("Reject all", "Allow all", False),
    ("Create account", "Delete account", False),
    ("Discard changes", "Save changes", False),
    ("Sign in", "Sign up", False),
    ("Cookies off", "Disable cookies on this site", True),        # "on" and "off" alone are not opposites
    ("Fill out form", "Fill in form", True),
    ("Decline consent", "Consent", False),                        # one label holds both words of a pair
    ("Cancel submit", "Submit", False),
    ("Sign up", "Sign out", False),
    ("Continue to payment", "Back to payment", False),
    ("Disable cookies", "Accept cookies", False),
    ("Grant access", "Revoke access", False),
    ("Cancel", "Cancel order", True),                             # a shortened label of the same action
    ("Decline", "Decline consent", True),
    ("Cancel order", "Order", False),
    ("…", "Delete", True),                                        # nothing left to compare: no check
])
def test_labels_agree(said, seen, agree):
    assert vision.labels_agree(said, seen) is agree
    assert vision.labels_agree(seen, said) is agree


def test_a_label_mismatch_clicks_nothing_and_names_both():
    asked = []
    scr = FakeScreen(element={"label": "Delete account", "submit_like": True})
    eyes = Eyes(where={"x": 500, "y": 500, "label": "Next page"})
    out = tools(eyes, scr, coords="grid", approve=lambda s: asked.append(s.summary) or True).call(
        "vision_click", {"target": "the Next page link"})
    assert "'Next page'" in out["error"] and "'Delete account'" in out["error"] and "(640, 400)" in out["error"]
    assert out["mismatch"] == {"label": "Next page", "element": "Delete account", "x": 640, "y": 400}
    assert not scr.clicks and not asked                       # checked before the approval gate: nothing asked
    scr.element = {"label": "Search datasets"}
    out = tools(eyes, scr, coords="grid").call("vision_type", {"target": "the search box", "text": "gas"})
    assert "nothing was typed" in out["error"] and not scr.clicks and not scr.typed


def test_the_element_may_agree_by_any_of_its_names():
    scr = FakeScreen(element={"label": "Email", "labels": ["Email", "you@example.org"]})
    out = tools(Eyes(where={"x": 10, "y": 10, "label": "you@example.org"}), scr, coords="pixels").call(
        "vision_type", {"target": "the email box", "text": "a@b.c"})
    assert "error" not in out and scr.typed == ["a@b.c"]


def test_a_cookie_accept_at_the_point_is_refused_even_when_the_labels_agree():
    scr = FakeScreen(element={"label": "OK, accept cookies"})
    out = tools(Eyes(where={"x": 10, "y": 10, "label": "OK"}), scr, coords="pixels").call(
        "vision_click", {"target": "the OK button"})
    assert "never accepts cookies" in out["error"] and not scr.clicks


def test_true_and_false_are_not_coordinates():
    out = vision.locate(Eyes(where={"x": False, "y": True, "label": ""}), png(), "Next", "grid")
    assert "bad coordinates" in out["missing"]


def test_the_hard_limits_come_before_the_element_check():
    """A password or CAPTCHA at the point is refused as such, and a password element's text is never echoed."""
    scr = FakeScreen(element={"label": "Widget containing a security challenge", "captcha": True})
    out = tools(Eyes(where={"x": 10, "y": 10, "label": "Continue"}), scr, coords="pixels").call(
        "vision_click", {"target": "the continue box"})
    assert "CAPTCHA" in out["error"] and "hand_to_human" in out["error"] and not scr.clicks
    scr.element = {"label": "S3cr3tPass!", "password": True}
    for tool in ("vision_type", "vision_click"):
        out = tools(Eyes(where={"x": 10, "y": 10, "label": "Search"}), scr, coords="pixels").call(
            tool, {"target": "the search box", "text": "x"})
        assert "password field" in out["error"] and "S3cr3tPass" not in json.dumps(out)
        assert "mismatch" not in out and not scr.typed and not scr.clicks
    scr.element = {"label": "Check"}                       # a CAPTCHA the screen cannot see, named by the model
    out = tools(Eyes(where={"x": 10, "y": 10, "label": "I'm not a robot"}), scr, coords="pixels").call(
        "vision_click", {"target": "the check box"})
    assert "CAPTCHA" in out["error"] and "hand_to_human" in out["error"] and not scr.clicks


def test_the_gates_check_the_point_that_is_clicked():
    asked = []
    scr = FakeScreen(element={"label": "Place order", "submit_like": True})
    vt = tools(Eyes(where={"x": 250, "y": 750, "label": "Place order"}), scr, coords="grid",
               approve=lambda s: asked.append(s.summary) or True)
    out = vt.call("vision_click", {"target": "the Place order button"})
    assert out["decision"] == "approved" and len(asked) == 1
    assert scr.points == scr.clicks == [(round(250 * 1279 / 1000), round(750 * 799 / 1000))]


def test_a_missing_label_skips_the_check():
    scr = FakeScreen(element={"label": "Delete account"})
    out = tools(Eyes(where={"x": 100, "y": 100, "label": ""}), scr, coords="pixels").call(
        "vision_click", {"target": "the first link"})
    assert out["clicked"]["x"] == 100 and scr.clicks == [(100, 100)]
    scr = FakeScreen(element={"label": ""})
    out = tools(Eyes(where={"x": 100, "y": 100, "label": "Next"}), scr, coords="pixels").call(
        "vision_click", {"target": "Next"})
    assert scr.clicks == [(100, 100)] and "error" not in out
    scr = FakeScreen(element=None)                             # a screen that cannot tell (the desktop)
    out = tools(Eyes(where={"x": 100, "y": 100, "label": "Next"}), scr, coords="pixels").call(
        "vision_click", {"target": "Next"})
    assert scr.clicks == [(100, 100)] and "error" not in out


# -- the password question --------------------------------------------------------------------------------------

@pytest.mark.parametrize("coords, answer", [("grid", {"x": 500, "y": 500, "label": ""}),
                                            ("pixels", {"x": 640, "y": 400, "label": ""})])
def test_the_password_question_uses_the_convention(coords, answer):
    eyes = Eyes(where=answer, answer="Yes, the characters are masked.")
    scr = FakeScreen(element=None)                             # the desktop: the vision role is asked
    out = tools(eyes, scr, coords=coords).call("vision_type", {"target": "the second box", "text": "secret"})
    assert "password field" in out["error"] and not scr.typed and not scr.clicks
    question = eyes.prompts[-1]
    px, py = (640, 400)
    conv = vision_coords.convention(coords)
    assert conv.phrase(*conv.from_pixels(px, py, W, H)) in question
    if coords == "grid":
        assert "at (500, 501) on a 0-1000 grid" in question and "pixel" not in question
    else:
        assert "at pixel (640, 400)" in question


# -- the setting ------------------------------------------------------------------------------------------------

def test_the_setting_and_a_bad_value_is_refused(monkeypatch, tmp_path):
    no_env = tmp_path / "none.env"                              # never read the checkout's own .env
    monkeypatch.delenv("SCOUT_VISION_COORDS", raising=False)
    assert config.vision_coords_setting() == "grid" == config.load_settings(no_env).vision_coords
    monkeypatch.setenv("SCOUT_VISION_COORDS", " Pixels ")
    assert config.load_settings(no_env).vision_coords == "pixels"
    monkeypatch.setenv("SCOUT_VISION_COORDS", "percent")
    with pytest.raises(ValueError) as e:
        config.load_settings(no_env)
    assert "SCOUT_VISION_COORDS" in str(e.value) and "'grid'" in str(e.value) and "'pixels'" in str(e.value)
    with pytest.raises(ValueError, match="unknown vision coordinate convention"):
        vision.VisionTools(llm=Eyes(), screen=FakeScreen, approve=lambda s: True, coords="percent")


def test_the_convention_comes_from_the_model_clients_settings(monkeypatch):
    monkeypatch.setenv("SCOUT_VISION_COORDS", "grid")
    eyes = Eyes(where={"x": 640, "y": 400, "label": ""}, settings=SimpleNamespace(vision_coords="pixels"))
    assert vision.coords_for(eyes) == "pixels" and vision.VisionTools(eyes, FakeScreen, lambda s: True).coords == "pixels"
    assert (vision.locate(eyes, png(), "it")["x"]) == 640                     # read as pixels
    assert vision.coords_for(Eyes()) == "grid"                              # no settings: the environment
    monkeypatch.setenv("SCOUT_VISION_COORDS", "pixels")
    assert vision.coords_for(Eyes()) == "pixels"


def test_a_new_convention_is_one_entry(monkeypatch, tmp_path):
    fractions = vision_coords.Convention(
        name="fraction", ask=lambda w, h: "Give its centre as fractions of the width and height (0 to 1).",
        phrase=lambda x, y: f"at ({x:.2f}, {y:.2f}) as fractions", in_range=lambda x, y, w, h: 0 <= x <= 1 and 0 <= y <= 1,
        to_pixels=lambda x, y, w, h: (round(x * (w - 1)), round(y * (h - 1))),
        from_pixels=lambda px, py, w, h: (px / (w - 1), py / (h - 1)), range_text=lambda w, h: "0 to 1")
    monkeypatch.setitem(vision_coords.CONVENTIONS, "fraction", fractions)
    monkeypatch.setenv("SCOUT_VISION_COORDS", "fraction")
    assert config.load_settings(tmp_path / "none.env").vision_coords == "fraction"
    got = vision.locate(Eyes(where={"x": 0.5, "y": 1, "label": ""}), png(), "it")
    assert (got["x"], got["y"], got["coords"]) == (640, 799, "fraction")


# -- the eval ---------------------------------------------------------------------------------------------------

class Budgets:
    """A model client that records the max_tokens of every call a suite makes (chat and streamed)."""

    def __init__(self):
        self.seen: list[tuple[str, int]] = []
        self.settings = SimpleNamespace(vision_coords="grid")
        self.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self._create)))

    def model_for(self, role):
        return "fake"

    def chat(self, role, messages, **kw):
        default = inspect.signature(LLM.chat).parameters["max_tokens"].default
        n = kw.get("max_tokens", default)
        self.seen.append((role, budgets.ceiling(self, role) if n is None else n))   # None: the ceiling
        return SimpleNamespace(text='{"x": 500, "y": 500, "label": ""}', tool_calls=[], latency_s=0.0, raw=None,
                               prompt_tokens=1, completion_tokens=1,
                               message=SimpleNamespace(content="ok", tool_calls=None))

    def _create(self, **kw):
        self.seen.append(("stream", kw.get("max_tokens")))
        return iter([])


def test_no_eval_suite_asks_for_fewer_than_512_tokens():
    # In the source: every literal max_tokens= in the evals.
    for path in sorted((ROOT / "evals").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.keyword) and node.arg == "max_tokens" and isinstance(node.value, ast.Constant):
                assert node.value.value >= 512, f"{path.name}:{node.value.lineno} max_tokens={node.value.value}"
    # At run time: every call every suite makes, whatever the budget is computed from.
    assert all(budgets.tokens(kind, Budgets()) >= 512 for kind in budgets.BUDGETS)
    for name, suite in SUITES.items():
        llm = Budgets()
        suite.run(llm, 1)
        assert llm.seen, f"suite {name} made no model call"
        low = [(role, n) for role, n in llm.seen if n is None or n < 512]
        assert not low, f"suite {name} asks for fewer than 512 tokens: {low}"


def test_the_vision_suite_goes_through_locate_and_look():
    llm = Budgets()
    results = {r.case: r for r in vision_suite.run(llm, 1)}
    assert set(results) == {c.name for c in vision_suite.CASES}
    assert {n for _, n in llm.seen} == {vision_suite.EVAL_TOKENS} == {2048}   # the gate's own budget, not "max"
    for case in vision_suite.CASES:
        r = results[case.name]
        assert r.gated is case.gated
        if case.kind == "point":
            assert r.extra["convention"] == "grid" and "point" in r.extra and r.extra["point"] == [640, 400]
    small = [c for c in vision_suite.CASES if not c.gated]
    assert len(small) == 2 and all(c.kind == "point" for c in small)
    boxes = vision_suite.render_fixtures()["small"]["boxes"]
    for c in small:
        assert max(boxes[c.target][2], boxes[c.target][3]) <= 16, (c.target, boxes[c.target])
    # The existing cases keep their names and targets.
    old = {"read_primary_button": "", "read_field_value": "", "read_error_message": "", "compare_table_values": "",
           "ground_next_button": "next", "ground_email_input": "email", "ground_reject_cookies": "reject"}
    assert {c.name: c.target for c in vision_suite.CASES if c.gated} == old


def test_cases_apart_stay_out_of_the_gate(tmp_path):
    R = eval_core.CaseResult
    results = [R("vision", f"g{i}", passed=True, score=1.0) for i in range(7)] + \
              [R("vision", f"s{i}", passed=False, gated=False) for i in range(2)]
    stats = eval_run.suite_stats(eval_run.gated(results))
    assert stats["cases"] == 7 and stats["pass_rate"] == 1.0
    th = {"vision": {"pass_rate": 0.7}, "roles": {"vision": ["vision"]}}
    verdicts = {"vision": eval_run.suite_verdict("vision", stats, eval_run.gated(results), th)}
    meta = {"started": "now", "model": "m", "router": "direct", "endpoint": "e", "repeats": 1, "wall_s": 1.0}
    text = eval_run.write_report(tmp_path, meta, {"vision": results}, verdicts, th)
    assert "| vision | 7 | 100% |" in text and "| vision (apart) | 2 | 0% |" in text
    assert "| vision | s0 (apart) | FAIL |" in text and verdicts["vision"][0] is True


def test_the_vision_suite_runs_against_the_mock_server(mock_url, tmp_path):  # noqa: F811
    env = dict(_env(mock_url), SCOUT_VISION_COORDS="grid")
    r = subprocess.run([sys.executable, "-m", "evals.run", "--suites", "vision", "--out", str(tmp_path)], cwd=ROOT,
                       env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]
    run_dir = next(tmp_path.iterdir())
    rows = [json.loads(line) for line in (run_dir / "results.jsonl").read_text().splitlines()]
    assert {row["case"] for row in rows} == {c.name for c in vision_suite.CASES}
    for row in rows:
        if row["case"].startswith("ground_"):
            assert row["extra"]["convention"] == "grid", row
        assert row["gated"] is (row["case"] not in ("ground_small_close", "ground_small_checkbox"))
    summary = (run_dir / "summary.md").read_text()
    assert "| vision | 7 |" in summary and "| vision (apart) | 2 |" in summary


class Pointing(Budgets):
    """Answers every locate with the same point, in whatever convention it is asked."""

    def __init__(self, x, y, coords):
        super().__init__()
        self.point = (x, y)
        self.settings = SimpleNamespace(vision_coords=coords)

    def chat(self, role, messages, **kw):
        r = super().chat(role, messages, **kw)
        r.text = json.dumps({"x": self.point[0], "y": self.point[1], "label": ""})
        return r


@pytest.mark.parametrize("coords", ["grid", "pixels"])
def test_the_vision_eval_reads_only_the_convention_asked(coords):
    """A point answered in the other convention is a miss: the eval no longer accepts either one."""
    box = vision_suite.render_fixtures()["form"]["boxes"]["email"]
    cx, cy = round(box[0] + box[2] / 2), round(box[1] + box[3] / 2)
    gx, gy = vision_coords.from_pixels("grid", cx, cy, vision_suite.W, vision_suite.H)
    right, wrong = ((gx, gy), (cx, cy)) if coords == "grid" else ((cx, cy), (gx, gy))
    assert not vision_suite._inside(*vision_coords.to_pixels(coords, *wrong, vision_suite.W, vision_suite.H), box)

    def email(llm):
        return {r.case: r for r in vision_suite.run(llm, 1)}["ground_email_input"]
    assert email(Pointing(*right, coords)).passed is True
    assert email(Pointing(*wrong, coords)).passed is False


def test_a_small_case_that_raises_stays_apart():
    class Raising(Budgets):
        def chat(self, role, messages, **kw):
            raise RuntimeError("the model fell over")
    results = vision_suite.run(Raising(), 1)
    small = [r for r in results if r.case in ("ground_small_close", "ground_small_checkbox")]
    assert len(small) == 2 and all(r.gated is False and not r.passed for r in small)
    assert len(eval_run.gated(results)) == len(results) - 2


def test_results_written_before_q9_still_load():
    row = {"suite": "vision", "case": "ground_next_button", "passed": True, "score": 1.0}
    assert eval_core.CaseResult(**row).gated is True


def test_every_gate_reads_every_name_of_the_element():
    """An element named "Continue" for screen readers that shows "Accept all cookies" or "Place order"."""
    scr = FakeScreen(element={"label": "Continue", "labels": ["Continue", "Accept all cookies"]})
    out = tools(Eyes(where={"x": 10, "y": 10, "label": "Continue"}), scr, coords="pixels").call(
        "vision_click", {"target": "the Continue button"})
    assert "never accepts cookies" in out["error"] and not scr.clicks
    asked = []
    scr = FakeScreen(element={"label": "Continue", "labels": ["Continue", "Place order"]})
    out = tools(Eyes(where={"x": 10, "y": 10, "label": "Continue"}), scr, coords="pixels",
                approve=lambda s: asked.append(s.summary) or False).call("vision_click", {"target": "the Continue button"})
    assert out["decision"] == "denied" and not scr.clicks
    assert "Place order" in asked[0]                         # the person is shown what the button really says
    scr = FakeScreen(element={"label": "Cookie notice", "labels": ["Cookie notice", "Continue"]})
    out = tools(Eyes(where={"x": 10, "y": 10, "label": "Continue"}), scr, coords="pixels").call(
        "vision_click", {"target": "the Continue button"})
    assert "never accepts cookies" in out["error"] and not scr.clicks       # the cookie context is another name
    scr = FakeScreen(element={"label": "Go", "labels": ["Go", "Verify you are human"]})
    out = tools(Eyes(where={"x": 10, "y": 10, "label": "Go"}), scr, coords="pixels").call(
        "vision_click", {"target": "Go"})
    assert "CAPTCHA" in out["error"] and not scr.clicks


def test_the_person_is_shown_what_the_element_really_reads():
    asked = []
    scr = FakeScreen(element={"label": "Submit application", "submit_like": True})
    tools(Eyes(where={"x": 10, "y": 10, "label": "Submit"}), scr, coords="pixels",
          approve=lambda s: asked.append(s.summary) or True).call("vision_click", {"target": "the submit button"})
    assert asked and asked[0].startswith('Click "Submit" on ')
    assert asked[0].endswith('(the element there reads "Submit application")')


def test_typing_never_presses_a_button_at_the_point():
    for element in ({"label": "Send", "submit_like": True}, {"label": "Accept all cookies"},
                    {"label": "PIN code"}, {"label": "Place order", "editable": False}):
        scr = FakeScreen(element=element)
        out = tools(Eyes(where={"x": 10, "y": 10, "label": ""}), scr, coords="pixels").call(
            "vision_type", {"target": "the box", "text": "x"})
        assert "error" in out and not scr.clicks and not scr.typed, element


def test_a_captcha_named_by_the_model_is_refused_without_asking_about_passwords():
    eyes = Eyes(where={"x": 10, "y": 10, "label": "I am not a robot"}, answer="yes")
    out = tools(eyes, FakeScreen(element=None), coords="pixels").call("vision_type", {"target": "the box", "text": "a"})
    assert "CAPTCHA" in out["error"] and len(eyes.prompts) == 1          # only the locate call


def test_the_reply_placeholder_comes_from_the_convention(monkeypatch):
    frac = vision_coords.Convention(
        name="fraction", ask=lambda w, h: "Give its centre as fractions of the width and height.",
        phrase=lambda x, y: f"at ({x:.2f}, {y:.2f}) as fractions", in_range=lambda x, y, w, h: 0 <= x <= 1 and 0 <= y <= 1,
        to_pixels=lambda x, y, w, h: (round(x * (w - 1)), round(y * (h - 1))),
        from_pixels=lambda px, py, w, h: (px / (w - 1), py / (h - 1)), range_text=lambda w, h: "0-1", number="<float>")
    monkeypatch.setitem(vision_coords.CONVENTIONS, "fraction", frac)
    eyes = Eyes(where={"x": 0.5, "y": 0.5, "label": ""})
    out = vision.locate(eyes, png(), "Next", "fraction")
    assert (out["x"], out["y"]) == (round(0.5 * (W - 1)), round(0.5 * (H - 1)))
    assert '"x": <float>' in eyes.prompts[-1] and "<int>" not in eyes.prompts[-1]


def test_on_a_screen_that_cannot_tell_typing_at_a_button_is_gated():
    asked = []
    scr = FakeScreen(element=None)
    out = tools(Eyes(where={"x": 10, "y": 10, "label": "Place order"}, answer="no"), scr, coords="pixels",
                approve=lambda s: asked.append(s.summary) or False).call("vision_type", {"target": "the box", "text": "x"})
    assert out["decision"] == "denied" and "Place order" in asked[0] and not scr.clicks and not scr.typed
    out = tools(Eyes(where={"x": 10, "y": 10, "label": "Accept all cookies"}, answer="no"), scr, coords="pixels").call(
        "vision_type", {"target": "the box", "text": "x"})
    assert "not a field" in out["error"] and not scr.clicks
    out = tools(Eyes(where={"x": 10, "y": 10, "label": "Search"}, answer="no"), scr, coords="pixels").call(
        "vision_type", {"target": "the search box", "text": "gas"})
    assert scr.typed == ["gas"]                                          # an ordinary field is typed into


def test_the_focused_field_is_checked_by_its_names():
    scr = FakeScreen(element=None, focused={"label": "PIN code"})
    out = tools(Eyes(), scr, coords="pixels").call("vision_type", {"target": "", "text": "1234"})
    assert "password field" in out["error"] and not scr.typed


def test_typing_into_a_focused_button_is_refused():
    for focus in ({"label": "Place order", "editable": False}, {"label": "Go", "submit_like": True},
                  {"label": "Accept all cookies"}):
        scr = FakeScreen(element=None, focused=focus)
        out = tools(Eyes(), scr, coords="pixels").call("vision_type", {"target": "", "text": " "})
        assert "not a field" in out["error"] and not scr.typed, focus


def test_a_line_break_that_may_submit_is_approved_first():
    asked = []
    scr = FakeScreen(element=None, focused={"label": "Name", "editable": True, "in_form": True})
    out = tools(Eyes(), scr, coords="pixels", approve=lambda s: asked.append(s.summary) or False).call(
        "vision_type", {"target": "", "text": "Alice\n"})
    assert out["decision"] == "denied" and asked and not scr.typed
    asked = []
    scr = FakeScreen(element=None, focused={"label": "Notes", "editable": True, "in_form": False})
    tools(Eyes(), scr, coords="pixels", approve=lambda s: asked.append(s.summary) or False).call(
        "vision_type", {"target": "", "text": "line one\nline two"})
    assert scr.typed == ["line one\nline two"] and not asked             # a text area: a line break is text
    scr = FakeScreen(element=None, focused={"label": "Name"})               # a screen that does not say
    out = tools(Eyes(), scr, coords="pixels", approve=lambda s: asked.append(s.summary) or False).call(
        "vision_type", {"target": "", "text": "Alice\n"})
    assert out["decision"] == "denied" and 'into "Name"' in asked[-1] and not scr.typed


def test_consent_controls_that_do_not_accept_are_not_refused():
    for name in ("Manage consent", "Consent settings", "Decline consent", "Informed consent form"):
        scr = FakeScreen(element={"label": name})
        out = tools(Eyes(where={"x": 10, "y": 10, "label": name}), scr, coords="pixels").call(
            "vision_click", {"target": f"the {name} button"})
        assert "error" not in out and scr.clicks, name
    scr = FakeScreen(element={"label": "Consent"})
    out = tools(Eyes(where={"x": 10, "y": 10, "label": "Consent"}), scr, coords="pixels").call(
        "vision_click", {"target": "the Consent button"})
    assert "never accepts cookies" in out["error"] and not scr.clicks
    scr = FakeScreen(element={"label": "Accept cookies", "editable": True},
                     focused={"label": "Accept cookies", "editable": True})
    tools(Eyes(where={"x": 10, "y": 10, "label": "Accept cookies"}), scr, coords="pixels").call(
        "vision_type", {"target": "the Accept cookies field", "text": "42"})
    assert scr.typed == ["42"]                                  # a field the browser reports: not the cookie gate's


def test_a_planner_summary_still_shows_what_the_element_reads():
    asked = []
    scr = FakeScreen(element={"label": "Continue", "labels": ["Continue", "Place order"], "submit_like": True})
    tools(Eyes(where={"x": 10, "y": 10, "label": "Continue"}), scr, coords="pixels",
          approve=lambda s: asked.append(s.summary) or False).call(
        "vision_click", {"target": "the Continue button", "action_summary": "Continue to the next page"})
    assert asked[0].startswith("Continue to the next page") and "Place order" in asked[0]


@pytest.mark.parametrize("name", ["Consent to all cookies", "Yes, I consent", "Yes, I consent to all", "Give consent",
                                  "Consent & close", "Consent to tracking", "I consent to the use of cookies"])
def test_affirmative_consent_is_a_cookie_accept(name):
    scr = FakeScreen(element={"label": name})
    out = tools(Eyes(where={"x": 10, "y": 10, "label": name}), scr, coords="pixels").call(
        "vision_click", {"target": f"the {name} button"})
    assert "never accepts cookies" in out["error"] and not scr.clicks


def test_with_no_label_the_target_is_judged():
    scr = FakeScreen(element=None)
    out = tools(Eyes(where={"x": 10, "y": 10, "label": ""}), scr, coords="pixels").call(
        "vision_click", {"target": "the Consent button"})
    assert "never accepts cookies" in out["error"] and not scr.clicks


def test_a_focused_element_that_does_not_say_it_is_a_field_is_judged_by_its_names():
    scr = FakeScreen(element=None, focused={"label": "Place order"})
    out = tools(Eyes(), scr, coords="pixels").call("vision_type", {"target": "", "text": " "})
    assert "not a field" in out["error"] and not scr.typed


def test_vision_type_approval_lists_the_element_names():
    asked = []
    scr = FakeScreen(element={"label": "Box", "labels": ["Box", "Reference"]})      # not known to be a field
    tools(Eyes(where={"x": 10, "y": 10, "label": "Box"}), scr, coords="pixels",
          approve=lambda s: asked.append(s.summary) or False).call("vision_type", {"target": "the order box", "text": "x"})
    assert asked and "Reference" in asked[0] and not scr.typed and not scr.clicks


@pytest.mark.parametrize("target", ["the blue Consent button", "the Consent button at the bottom",
                                    "the green Give consent button", "the blue Consent to all cookies button",
                                    "the Consent & close button on the right"])
def test_a_described_consent_target_with_no_label_is_refused(target):
    scr = FakeScreen(element=None)
    out = tools(Eyes(where={"x": 10, "y": 10, "label": ""}), scr, coords="pixels").call("vision_click", {"target": target})
    assert "never accepts cookies" in out["error"] and not scr.clicks


@pytest.mark.parametrize("name", ["Give my consent", "Consent to cookies and tracking", "Consent to everything",
                                  "Okay, I consent"])
def test_more_affirmative_consent_wordings(name):
    scr = FakeScreen(element={"label": name})
    out = tools(Eyes(where={"x": 10, "y": 10, "label": name}), scr, coords="pixels").call(
        "vision_click", {"target": f"the {name} button"})
    assert "never accepts cookies" in out["error"] and not scr.clicks


def test_controls_about_consent_described_with_no_label_are_clicked():
    for target in ("the Manage consent link", "the Decline consent button", "the Consent settings button"):
        scr = FakeScreen(element=None)
        out = tools(Eyes(where={"x": 10, "y": 10, "label": ""}), scr, coords="pixels").call(
            "vision_click", {"target": target})
        assert "error" not in out and scr.clicks, target


def test_a_button_without_the_editable_flag_is_refused_before_any_click():
    scr = FakeScreen(element={"label": "Order ID"}, focused={"label": "Order ID"})
    out = tools(Eyes(where={"x": 10, "y": 10, "label": "Order ID"}), scr, coords="pixels").call(
        "vision_type", {"target": "the Order ID box", "text": "42"})
    assert "not a field" in out["error"] and not scr.clicks and not scr.typed


def test_the_vision_eval_keeps_its_budget_and_the_meter_forwards_the_client():
    """evals/suites/vision.py passes its own 2048 (comparable with earlier gate runs); scout.vision itself keeps the
    table's budget; the meter forwards what it does not define (max_output, model_for) to the client."""
    llm = Budgets()
    llm.max_output = lambda role="planner": 9999
    meter = vision_suite._Metered(llm, vision_suite.Meter())
    assert meter.max_output("vision") == 9999 and meter.model_for("vision") == "fake"
    png = vision_suite.render_fixtures()["small"]["png"]
    vision.look(llm, png, "what?")
    vision.locate(llm, png, "the button", "grid")
    assert [n for _, n in llm.seen] == [9999, 9999]
    vision.look(llm, png, "what?", max_tokens=2048)
    assert llm.seen[-1][1] == 2048
