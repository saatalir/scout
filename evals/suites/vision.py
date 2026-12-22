"""Vision on real UI screenshots: reading text, comparing values, and click grounding.

Fixture pages are rendered locally with Playwright at 1280x800, so element
bounding boxes are known exactly and grounding answers can be scored.

The cases go through Scout's own vision code (V2 Q9): text cases through
`scout.vision.look`, point cases through `scout.vision.locate`, so the suite
measures the prompt, the parser and the coordinate conversion the agent uses.
The token budget is the suite's own, `EVAL_TOKENS` (2048, the budget the gate
was measured with before scout/budgets.py gave Scout the model's maximum), so
results stay comparable with the earlier runs; Scout itself keeps "max". Point cases run under the convention of
`SCOUT_VISION_COORDS` (the model client's settings), recorded in each result.

Cases marked `gated=False` (the small targets) are reported on their own line
and left out of the suite's gate score until V2.md §7 question 4 is decided.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from scout import vision

from ..core import CaseResult, Meter, guarded, norm, strip_thinking

NAME = "vision"
W, H = 1280, 800
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
CACHE = Path(__file__).resolve().parent.parent / ".cache"
EVAL_TOKENS = 2048   # the vision gate's budget (comparable runs); never below 512 (AGENTS.md §3 rule 2)
APART = "small target: reported apart, not in the gate, until V2.md §7 question 4 is decided"


@dataclass
class Case:
    name: str
    page: str            # fixture file stem
    question: str
    kind: str            # "text" | "point"
    expected: str = ""   # substring for text answers
    target: str = ""     # element id for point answers
    gated: bool = True   # False: reported apart, left out of the gate score


CASES = [
    Case("read_primary_button", "form", "What text is on the blue primary button? Reply with the button text only.",
         "text", expected="submit application"),
    Case("read_field_value", "form", "What is the value in the Email field? Reply with the value only.",
         "text", expected="n.georgiou@example.org"),
    Case("read_error_message", "form", "Is there a validation error on the page? Quote it exactly.",
         "text", expected="must start with +30"),
    Case("compare_table_values", "table",
         "Which dataset has the highest monthly price? Reply with the dataset name only.",
         "text", expected="flowmap gas nominations"),
    Case("ground_next_button", "table", "Where should I click to go to the next page of results?",
         "point", target="next"),
    Case("ground_email_input", "form", "Where should I click to edit the Email field?",
         "point", target="email"),
    Case("ground_reject_cookies", "cookies",
         "Where should I click to decline non-essential cookies?", "point", target="reject"),
    # Small targets (16 px or less on a side): apart from the gate until V2.md §7 question 4 is decided.
    Case("ground_small_close", "small", "Where should I click to close the maintenance notice at the top?",
         "point", target="close", gated=False),
    Case("ground_small_checkbox", "small",
         "Where should I click to tick the box 'Email me when this dataset changes'?",
         "point", target="watch", gated=False),
]


class _Metered:
    """The model client, with every call added to the case's meter and the last answer kept for the result."""

    def __init__(self, llm, meter: Meter):
        self.llm, self.meter, self.last = llm, meter, ""
        self.settings = getattr(llm, "settings", None)

    def __getattr__(self, name):          # max_output, model_for, ...: the model client's own
        if name == "llm":
            raise AttributeError(name)
        return getattr(self.llm, name)

    def chat(self, role, messages, **kw):
        r = self.llm.chat(role, messages, **kw)
        self.meter.add(r)
        self.last = r.text or ""
        return r


def render_fixtures() -> dict[str, dict]:
    """Render each fixture to PNG once (cached by content hash) and record element boxes."""
    CACHE.mkdir(exist_ok=True)
    out: dict[str, dict] = {}
    todo = []
    for html in sorted(FIXTURES.glob("*.html")):
        digest = hashlib.sha1(html.read_bytes()).hexdigest()[:12]
        png, meta = CACHE / f"{html.stem}-{digest}.png", CACHE / f"{html.stem}-{digest}.json"
        if png.exists() and meta.exists():
            out[html.stem] = {"png": png.read_bytes(), "boxes": json.loads(meta.read_text())}
        else:
            todo.append((html, png, meta))
    if todo:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": W, "height": H}, device_scale_factor=1)
            for html, png, meta in todo:
                page.goto(html.resolve().as_uri())
                boxes = page.evaluate(
                    "() => Object.fromEntries([...document.querySelectorAll('[id]')].map(e => {"
                    "const r = e.getBoundingClientRect(); return [e.id, [r.x, r.y, r.width, r.height]]; }))")
                data = page.screenshot(full_page=False)
                png.write_bytes(data)
                meta.write_text(json.dumps(boxes))
                out[html.stem] = {"png": data, "boxes": boxes}
            browser.close()
    return out


def _inside(x: float, y: float, box: list[float], tol: float = 6) -> bool:
    bx, by, bw, bh = box
    return bx - tol <= x <= bx + bw + tol and by - tol <= y <= by + bh + tol


def _run_case(llm, case: Case, fixtures: dict, coords: str):
    def fn(meter: Meter) -> CaseResult:
        fx = fixtures[case.page]
        eyes = _Metered(llm, meter)
        extra: dict = {} if case.gated else {"apart": APART}

        if case.kind == "text":
            answer = vision.look(eyes, fx["png"], case.question, max_tokens=EVAL_TOKENS)
            ok = case.expected in norm(answer)
            return CaseResult(suite=NAME, case=case.name, passed=ok, score=float(ok), gated=case.gated,
                              detail="correct" if ok else f"expected '{case.expected}', got {answer[:100]!r}",
                              extra={"answer": answer[:300], **extra})

        box = fx["boxes"][case.target]
        cx, cy = box[0] + box[2] / 2, box[1] + box[3] / 2
        where = vision.locate(eyes, fx["png"], case.question, coords, max_tokens=EVAL_TOKENS)
        extra.update({"answer": strip_thinking(eyes.last)[:200], "convention": coords, "target_box": box})
        if "x" not in where:
            why = "a CAPTCHA was reported" if where.get("captcha") else where.get("missing", "no position")
            return CaseResult(suite=NAME, case=case.name, passed=False, score=0.0, gated=case.gated,
                              detail=f"missed ({coords}): {why}; target centre ({cx:.0f},{cy:.0f})"[:300],
                              extra=extra)
        x, y = where["x"], where["y"]
        ok = _inside(x, y, box)
        extra["point"] = [x, y]
        return CaseResult(
            suite=NAME, case=case.name, passed=ok, score=float(ok), gated=case.gated,
            detail=(f"hit ({coords})" if ok else
                    f"missed ({coords}): answered {where['answer']} -> ({x},{y}), target centre ({cx:.0f},{cy:.0f})"),
            extra=extra,
        )
    return fn


def run(llm, repeats: int = 1) -> list[CaseResult]:
    fixtures = render_fixtures()
    coords = vision.coords_for(llm)
    out = []
    for i in range(repeats):
        for case in CASES:
            name = case.name if repeats == 1 else f"{case.name}#{i + 1}"
            res = guarded(NAME, name, _run_case(llm, case, fixtures, coords))
            res.case = name
            res.gated = case.gated                 # also when the case raised (guarded builds a fresh result)
            if not case.gated:
                res.extra.setdefault("apart", APART)
            if case.kind == "point":
                res.extra.setdefault("convention", coords)
            out.append(res)
    return out
