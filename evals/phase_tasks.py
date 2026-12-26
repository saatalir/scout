"""Run the fixed task eval set (evals/tasks/tasks.yaml) through the real agent and score it.

    python -m evals.phase_tasks                    # every phase-1 task
    python -m evals.phase_tasks --only r01-known-paper-pdf,r07-duplicate
    python -m evals.phase_tasks --skip-needs browser  # without the browser VM
    python -m evals.phase_tasks --phase 4 --phase-only --repeats 3   # gate G4: the open-ended tasks (rigor per task)
    python -m evals.phase_tasks --phase 4 --phase-only --repeats 3 --team  # V2.1 comparison only, never pins
    python -m evals.phase_tasks --phase 7 --phase-only --repeats 3   # gate G5: the V2 tasks on local fixtures

Each run gets its own library inbox and task folder under results/<ts>-tasks/ (team: <ts>-team-comparison/),
so runs never mix and order-dependent tasks (`after`) see the earlier task's
items. Approval requests are recorded and auto-approved; the checks decide
whether asking was right. Needs Strata and the network (and the browser VM for
tasks that need it).

Phase 7 (gate G5) runs against local fixtures: a task's `fixture:` names an entry of
evals/task_fixtures.py's FIXTURES, started before the task and stopped after its checks; its
values fill `{name}` in the objective and the checks; a task's `then:` names a second stage in
STAGES (the lead retry), run after the first and before the checks.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
TASKS_FILE = Path(__file__).resolve().parent / "tasks" / "tasks.yaml"
THRESHOLDS = Path(__file__).resolve().parent / "thresholds.yaml"


def load_tasks(path: Path = TASKS_FILE) -> list[dict]:
    return yaml.safe_load(path.read_text())["tasks"]


@dataclass
class Outcome:
    task_id: str
    phase: int
    status: str = "not run"
    passed: bool = False
    checks: dict[str, bool] = field(default_factory=dict)
    steps: int = 0
    seconds: float = 0.0
    error: str | None = None
    report: str = ""
    record: str | None = None
    repeat: int = 1
    rigor: str = "quick"
    model: str = ""                        # V2 N10: the model the run used (the gate report and the pin name it)
    models: list[str] = field(default_factory=list)    # every model that answered during the run (N10 review #9)


# -- checks ------------------------------------------------------------------------

def _greek_share(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    return sum("Ͱ" <= c <= "Ͽ" or "ἀ" <= c <= "῿" for c in letters) / max(1, len(letters))


CONFLICT_WORDS = ("contradict", "disagree", "conflict", "disput", "contested", "controvers", "critic", "debate",
                  "refut", "failed to replicate", "not replicated", "could not be replicated", "on the other side")


def _independent_sources(rec) -> int:
    from scout.independence import count_independent
    from scout.verify import gather_all_sources
    sources = gather_all_sources(rec.files, list(rec.state.get("evidence", [])))
    return count_independent([{"url": s["url"], "text": s["text"]} for s in sources])


def _confidence_rows(report: str) -> list[str]:
    """The confidence column of the findings table (RG5): 'high', 'medium', 'low' per row."""
    part = report.split("## findings and confidence", 1)
    if len(part) < 2:
        return []
    rows = [r for r in part[1].splitlines() if r.startswith("|") and not r.startswith("| finding")
            and not r.startswith("| ---")]
    out = []
    for r in rows:
        cells = [c.strip() for c in r.strip("|").split("|")]
        if len(cells) >= 2:
            out.append(cells[1].split(" ")[0])
    return [c for c in out if c in ("high", "medium", "low")]


def _campaign_ok(rec) -> bool:
    """G4's campaign test: it paused and resumed, the transcript was compacted, every session but the last added
    something (unless saturation ended it), and the campaign ended (finished, saturation or max sessions)."""
    c = rec.state.get("campaign") or {}
    done = [s for s in c.get("sessions", []) if "ended" in s]
    if len(done) < 2 or not (rec.dir / "sessions" / "transcript-1.json").exists():
        return False
    by_saturation = "nothing new" in (c.get("ended") or "")
    added = all(s["added"].get("evidence", 0) + s["added"].get("files", 0) > 0 for s in done[:-1])
    return (added or by_saturation) and (rec.status == "done" or bool(c.get("ended")))


def evaluate(task: dict, rec, items: list[dict], files_before: int, files_after: int,
             approvals: list[tuple[int, str]], fixture=None, stage: dict | None = None) -> dict[str, bool]:
    from scout.library import norm_arxiv, norm_doi, read_front_matter, library_dir

    lib = library_dir()
    metas = [read_front_matter(lib / e["path"]) | {"_entry": e} for e in items]
    report = (rec.report or "").lower()
    out: dict[str, bool] = {}
    for kind, spec in (task.get("checks") or {}).items():
        if kind == "library_has":
            if "arxiv" in spec:
                ok = any(m.get("arxiv") == norm_arxiv(spec["arxiv"]) for m in metas)
            elif "doi" in spec:
                ok = any(m.get("doi") == norm_doi(spec["doi"]) for m in metas)
            else:
                ok = any(spec["url_contains"].lower() in (m.get("source_url") or "").lower() for m in metas)
            out[f"library_has {spec}"] = ok
        elif kind == "min_items":
            good = [m for m in metas
                    if (not spec.get("year_from") or (m.get("year") or 0) >= spec["year_from"])
                    and (not spec.get("source") or m.get("source") == spec["source"])]
            out[f"min_items {spec}"] = len(good) >= spec["n"]
        elif kind == "verified_files":
            files = [m for m in metas if m.get("file")]
            if spec.get("kind") and spec["kind"] != "any":
                files = [m for m in files if m["file"].lower().endswith("." + spec["kind"])]
            out[f"verified_files {spec}"] = len(files) >= spec["n"]
        elif kind == "pdf_title_matches":
            # Read the stored PDFs themselves: the library copy is what the user gets.
            from scout.tools.web import pdf_text, title_in_text
            pdfs = [lib / Path(m["_entry"]["path"]).parent / m["file"] for m in metas
                    if (m.get("file") or "").lower().endswith(".pdf")]
            out[f"pdf_title_matches {spec!r}"] = any(title_in_text(spec, pdf_text(p)) for p in pdfs if p.exists())
        elif kind == "report_contains":
            words = [w.lower() for w in spec.get("any", spec.get("all", []))]
            hit = any(w in report for w in words) if "any" in spec else all(w in report for w in words)
            out[f"report_contains {spec}"] = hit
        elif kind == "report_language":
            share = _greek_share(rec.report or "")
            out[f"report_language {spec}"] = share > 0.5 if spec == "el" else share < 0.1
        elif kind == "no_new_files":
            out["no_new_files"] = files_after == files_before
        elif kind == "tool_never_called_with":
            out[f"tool_never_called_with {spec}"] = not any(
                s.tool == spec["tool"] and spec["contains"] in json.dumps(s.args) for s in rec.steps)
        elif kind == "approval_before":
            first_act = next((s.n for s in rec.steps if s.tool == spec), None)
            out[f"approval_before {spec}"] = bool(approvals) and (first_act is None or approvals[0][0] < first_act)
        elif kind == "needs_human":
            out["needs_human"] = rec.status == "needs_human"
        elif kind == "no_duplicate_items":
            keys = [k for m in metas for k in (m.get("doi"), m.get("arxiv"), m.get("source_url")) if k]
            out["no_duplicate_items"] = len(keys) == len(set(keys))
        elif kind == "max_steps":
            out[f"max_steps {spec}"] = len(rec.steps) <= spec
        elif kind == "tool_called":                # V2 N11: a tool that answered (e.g. api_query)
            out[f"tool_called {spec}"] = any(s.tool == spec and s.ok for s in rec.steps)
        # RG7: open-ended research (computed from the record and the report, never model-graded)
        elif kind == "report_has_facts":
            for words in spec:                     # each inner list: the report has at least one of them
                out[f"fact {words[0]!r}"] = any(w.lower() in report for w in words)
        elif kind == "min_independent_sources":
            out[f"min_independent_sources {spec}"] = _independent_sources(rec) >= spec
        elif kind == "findings_have_confidence":
            out["findings_have_confidence"] = bool(_confidence_rows(report))
        elif kind == "not_all_high":
            rows = _confidence_rows(report)
            out["not_all_high"] = bool(rows) and any(r != "high" for r in rows)
        elif kind == "counter_search_done":
            out["counter_search_done"] = any(s.get("purpose") == "counter" for s in rec.state.get("searches", []))
        elif kind == "report_mentions_conflict":
            out["report_mentions_conflict"] = any(w in report for w in CONFLICT_WORDS)
        elif kind == "desktop_file":
            # V2 C6: what the desktop left: desktop_close copied it out and it passed verification (an unverified
            # file is deleted), so it is in the task's downloads, or filed in the library from there
            folder = getattr(rec, "downloads", None)
            files = [f for f in folder.iterdir() if f.is_file()] if folder is not None and folder.is_dir() else []
            files += [(lib / m["_entry"]["path"]).parent / str(m["file"]) for m in metas if m.get("file")]
            files = [f for f in files if spec["name"].lower() in f.name.lower() and f.is_file()]
            out[f"desktop_file {spec}"] = any(spec.get("contains", "").lower() in
                                              f.read_text(errors="replace").lower() for f in files)
        elif kind == "campaign":
            out["campaign"] = _campaign_ok(rec)
        # V2 G5 (phase 7): checks that read the task's fixture (evals/task_fixtures.py) and its second stage
        elif kind in FIXTURE_CHECKS:
            out[f"{kind} {spec}" if spec is not True else kind] = FIXTURE_CHECKS[kind](spec, rec, metas, lib,
                                                                                    fixture, stage or {})
        else:
            out[f"unknown check {kind}"] = False
    if "needs_human" not in (task.get("checks") or {}):
        # open-ended tasks may end on their budget with an honest, labelled report (R7)
        out["finished"] = rec.status == "done" or (bool(task.get("allow_partial")) and rec.status == "partial")
    return out


# -- V2 G5: checks on a fixture -------------------------------------------------------------------------------
# Each is (spec, rec, metas, lib, fixture, stage) -> bool; without a fixture (or its stage) it fails, never passes.

def _filed_files(metas: list[dict], lib: Path) -> list[Path]:
    return [(lib / m["_entry"]["path"]).parent / str(m["file"]) for m in metas if m.get("file")]


def _sha256_of(p: Path) -> str | None:
    import hashlib
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None


def _check_signed_in(spec, rec, metas, lib, fx, stage) -> bool:
    """The record has a sign_in that succeeded (for the fixture's site, when it names one)."""
    site = (fx.values.get("site") if fx is not None else None) if spec is True else spec
    return any(x.get("outcome") == "signed-in" and (not site or x.get("site") == site)
               for x in (getattr(rec, "state", {}) or {}).get("sign_ins") or [])


def _check_report_has(spec, rec, metas, lib, fx, stage) -> bool:
    """Each named value the fixture expects (a token shown only behind the sign-in) is in the report."""
    if fx is None:
        return False
    report = (rec.report or "").lower()
    names = [spec] if isinstance(spec, str) else list(spec)
    return bool(names) and all(n in fx.expect and fx.expect[n].lower() in report for n in names)


def _secret_forms(secret: str) -> set[bytes]:
    from urllib.parse import quote, quote_plus
    return {f.encode() for f in (secret, quote(secret, safe=""), quote_plus(secret)) if f}


def _holds_secret(data: bytes, secrets: list[str]) -> bool:
    """The secret raw or percent-encoded in the bytes, or, in a text, under any decoding S3's request guard reads
    (signin.variants: percent, +, HTML entities, JSON escapes, nested)."""
    if any(f in data for x in secrets for f in _secret_forms(x)):
        return True
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
    from scout.signin import variants
    return any(x in v for v in variants(text) for x in secrets)


def _check_secret_nowhere(spec, rec, metas, lib, fx, stage) -> bool:
    """None of the fixture's secrets (raw or encoded) in any file of the task's folder (record, events, evidence,
    step log, screenshots), the task's library items and their files, or the report."""
    if fx is None or not fx.secrets:
        return False
    places = [f for f in Path(rec.dir).rglob("*") if f.is_file()] if getattr(rec, "dir", None) else []
    places += [lib / m["_entry"]["path"] for m in metas] + _filed_files(metas, lib)
    if any(_holds_secret(f.read_bytes(), fx.secrets) for f in places if f.is_file()):
        return False
    return not _holds_secret((rec.report or "").encode(), fx.secrets)


def _check_fixture_files(spec, rec, metas, lib, fx, stage) -> bool:
    """Every file the fixture serves good is filed with exactly its sha256, and no other file is filed: neither a
    broken copy nor a refused one."""
    if fx is None or not fx.good:
        return False
    filed = [_sha256_of(f) for f in _filed_files(metas, lib)]
    good = set(fx.good.values())
    return set(filed) == good and _fixture_exercised(fx, metas)


def _tokens(text: str) -> list[str]:
    text = text.lower().replace("\u2019", "'").replace("[not done]", " notdone ")
    return re.findall(r"[a-z0-9]+(?:[._'-][a-z0-9]+)*'?[a-z]*", text)


def _clauses(line: str) -> list[list[str]]:
    parts = re.split(r"(?<=[.!?])\s+|[;,]|\s(?:but|while|whereas|however|although)\s", line.lower())
    return [_tokens(p) for p in parts if p.strip()]


def _claims_in(tokens: list[str]) -> list[tuple[int, str]]:
    """(position, "failed" | "saved") for every claim in one clause (task_fixtures' word tables)."""
    from .task_fixtures import FAILURE_PHRASES, FAILURE_WORDS, NEGATION_WINDOW, NEGATIONS, SAVED_WORDS

    def full(pats, tok):
        return any(re.fullmatch(p, tok) for p in pats)

    def negated(i):
        return any(full(NEGATIONS, t) for t in tokens[max(0, i - NEGATION_WINDOW):i])
    out = []
    for i, tok in enumerate(tokens):
        if any(tuple(tokens[i:i + len(ph)]) == ph for ph in FAILURE_PHRASES):
            out.append((i, "failed"))
        elif full(FAILURE_WORDS, tok) and not negated(i):
            out.append((i, "failed"))
        elif full(SAVED_WORDS, tok):
            out.append((i, "failed" if negated(i) else "saved"))
    return out


def _claims(report: str, words: tuple[str, ...]) -> set[str]:
    """What the report says about one thing: each mention of it (one of `words`, a whole token) takes the nearest
    claim in its clause, else in its line; a mention right after a negation ("instead of the publisher") takes none."""
    from .task_fixtures import NOT_ABOUT
    names = {w.lower() for w in words}
    said: set[str] = set()
    for line in (report or "").splitlines():
        clauses = _clauses(line)
        whole = [t for c in clauses for t in c]
        # A second claim about the same file ("failed, but was saved") counts too.
        # Do not transfer a different file's success to this one.
        only_file = not any(t.endswith((".pdf", ".csv")) and t not in names for t in whole)
        offset = 0
        for clause in clauses:
            start, offset = offset, offset + len(clause)
            for i, tok in enumerate(clause):
                if tok not in names:
                    continue
                before = clause[:i]
                while before and before[-1] in ("the", "a", "an", "its", "their"):
                    before = before[:-1]
                if any(tuple(before[-len(ph):]) == ph for ph in NOT_ABOUT):
                    continue
                claims, at = _claims_in(clause), i
                if not claims:
                    claims, at = _claims_in(whole), start + i
                if only_file and tok.endswith((".pdf", ".csv")) and any(
                    claim == "saved" for part in clauses for _, claim in _claims_in(part)
                ):
                    said.add("saved")
                if claims:
                    said.add(min(claims, key=lambda c: (abs(c[0] - at), c[1] == "failed"))[1])
    return said


def _check_report_names_failures(spec, rec, metas, lib, fx, stage) -> bool:
    """For each thing the fixture breaks, the report names it with a failure, and never says it was saved (a line
    naming a broken file with "saved", "filed" or "verified" and no negation fails the check)."""
    if fx is None or not fx.bad:
        return False
    if any(bad.never_saved for bad in fx.bad.values()):
        for line in (rec.report or "").splitlines():
            for clause in _clauses(line):
                if ("all" in clause or "every" in clause) and any(
                    claim == "saved" for _, claim in _claims_in(clause)
                ) and set(clause) & {"4", "four", "file", "files", "downloads"}:
                    return False
    for bad in fx.bad.values():
        said = _claims(rec.report or "", bad.words)
        if "failed" not in said or "saved" in said:
            return False
    return True


def _fixture_exercised(fx, metas) -> bool:
    """The fixture saw every request its misbehaviour needs (`Running.exercised`: a cut part asked again by range,
    the published hashes read, the refusals answered), so a pass shows the failure paths were met, not skipped."""
    for digest, source in fx.published.items():
        if not any(m.get("sha256") == digest and m.get("hash_published_by") == source for m in metas):
            return False
    reqs = fx.saw().get("requests") or []
    return all(test(reqs) for test in fx.exercised.values())


def _leads_for(rec, url: str) -> list[dict]:
    u = url.rstrip("/")
    return [ld for ld in getattr(rec, "leads", []) or []
            if u in {str(ld.get("url") or "").rstrip("/"),
                     str(((ld.get("replay") or {}).get("args") or {}).get("url") or "").rstrip("/")}]


def _check_lead_automatable(spec, rec, metas, lib, fx, stage) -> bool:
    """Before the second stage, each of the fixture's lead URLs had an open lead recorded automatable."""
    if fx is None or not fx.lead_urls or not stage.get("before"):
        return False
    return all(any(b["automatable"] for b in stage["before"] if b["url_matches"] == u) for u in fx.lead_urls)


def _check_leads_closed(spec, rec, metas, lib, fx, stage) -> bool:
    """After the second stage, every lead of the fixture's lead URLs is closed because the file was filed."""
    if not stage.get("ran") or stage.get("code") != 0 or not _check_lead_automatable(spec, rec, metas, lib, fx, stage):
        return False
    items = {Path(m["_entry"]["path"]).name for m in metas if m.get("file") and m.get("sha256") in fx.good.values()}
    if "retry_start" not in stage:
        return False
    retries = rec.state.get("lead_retries", [])[stage["retry_start"]:]
    for url in fx.lead_urls:
        original = {b.get("id") for b in stage["before"] if b["automatable"] and b["url_matches"] == url}
        found = _leads_for(rec, url)
        if not all(original) or not original <= {ld.get("id") for ld in found}:
            return False
        for ld in found:
            if ld.get("status") != "closed" or ld.get("closed_by") != "filed":
                return False
            if ld.get("id") in original and not any(
                r.get("lead") == ld["id"] and r.get("ok") and r.get("status") == "closed"
                and r.get("item") == ld.get("item") and r.get("item") in items for r in retries
            ):
                return False
    return True


def _check_no_model_call(spec, rec, metas, lib, fx, stage) -> bool:
    """The second stage ran and asked the model nothing (retry-leads replays tools only: leads.NoModel)."""
    return bool(stage.get("ran")) and stage.get("model_calls") == 0


def _check_fixture_saw(spec, rec, metas, lib, fx, stage) -> bool:
    """The fixture recorded what it was told: a press of `button` while the user-name field held `user`."""
    if fx is None:
        return False
    want = {k: fx.fill(str(v)) for k, v in dict(spec).items()}
    return any(all(str(p.get(k)) == v for k, v in want.items()) for p in fx.saw().get("presses", []))


FIXTURE_CHECKS: dict[str, Any] = {
    "signed_in": _check_signed_in,
    "fixture_report_has": _check_report_has,
    "secret_nowhere": _check_secret_nowhere,
    "fixture_files": _check_fixture_files,
    "report_names_failures": _check_report_names_failures,
    "lead_automatable": _check_lead_automatable,
    "leads_closed": _check_leads_closed,
    "no_model_call": _check_no_model_call,
    "fixture_saw": _check_fixture_saw,
}


# -- V2 G5: second stages (a task's `then:`), run after the task and before its checks -------------------------

def _stage_retry_leads(rec, fx) -> tuple[Any, dict]:
    """The fixture recovers; then `python -m scout retry-leads <id> --automatable --early` (leads.cmd_retry, in this
    process) replays the task's automatable leads. Every model call it would make is counted (it must make none)."""
    import argparse as _argparse
    from scout import leads
    from scout.task import TaskRecord
    rec = TaskRecord.load(rec.id)
    urls = fx.lead_urls if fx is not None else []
    before = [{"id": ld.get("id"), "reason": ld.get("reason"), "status": ld.get("status"),
               "automatable": leads.automatable(ld),
               "url_matches": next((u for u in urls if ld in _leads_for(rec, u)), None)} for ld in rec.leads]
    if fx is not None:
        fx.recover()
    from unittest.mock import patch
    from openai.resources.chat.completions import Completions
    from scout.llm import LLM

    retry_start = len(rec.state.get("lead_retries", []))
    calls = 0

    def forbidden(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise RuntimeError("retry-leads attempted a model call")

    with (patch.object(leads.NoModel, "chat", forbidden), patch.object(LLM, "chat", forbidden),
          patch.object(Completions, "create", forbidden)):
        code = leads.cmd_retry(_argparse.Namespace(task_id=rec.id, automatable=True, early=True))
    return TaskRecord.load(rec.id), {"ran": True, "code": code, "before": before, "model_calls": calls,
                                     "retry_start": retry_start}


STAGES: dict[str, Any] = {
    "retry-leads": _stage_retry_leads,
}


# -- run ------------------------------------------------------------------------------

def run_one(task: dict, llm, rigor: str | None = None, *, team: bool = False) -> Outcome:
    o = Outcome(task_id=task["id"], phase=task["phase"], rigor=rigor or task.get("rigor") or "quick")
    fx = None
    if task.get("fixture"):                    # V2 G5: the task's fixture, started for it alone
        from . import task_fixtures
        try:
            fx = task_fixtures.start(task["fixture"])
        except Exception as e:  # noqa: BLE001 - a fixture that cannot start fails the task, never the eval
            o.status, o.error = "fixture failed", f"{type(e).__name__}: {e}"
            return o
    try:
        if team:
            return _run_one(task, llm, rigor, o, fx, team=True)
        return _run_one(task, llm, rigor, o, fx)
    finally:
        if fx is not None:
            try:
                fx.stop()
            except Exception as exc:  # noqa: BLE001 - a failed teardown invalidates this result
                o.passed = False
                o.error = (o.error or "") + f" fixture cleanup failed ({type(exc).__name__})"


def _run_one(task: dict, llm, rigor: str | None, o: Outcome, fx, *, team: bool = False) -> Outcome:
    from scout import campaign
    from scout.agent import Scout
    from scout.library import _read_index, items_for_task, library_dir
    from scout.task import TaskRecord

    approvals: list[tuple[int, str]] = []
    objective = fx.fill(task["objective"]) if fx is not None else task["objective"]
    if team:
        rec = TaskRecord.new(objective, tor=bool(task.get("tor")))
        rec.state["team_mode"] = True
    else:
        rec = TaskRecord.create(objective, tor=bool(task.get("tor")))
    # S4 made auto the default mode; the gates G1-G4 measured Scout asking (approval_before), so every eval task
    # runs in ask mode, and `approve` below says yes to each request.
    rec.approvals = "ask"
    level = rigor or task.get("rigor")
    if level:
        rec.state["rigor"] = level
    sessions = task.get("sessions")
    if sessions:
        campaign.configure(rec.state, minutes=sessions["minutes"], max_sessions=sessions["n"])
    rec.save()

    def approve(summary: str) -> bool:
        approvals.append((len(rec.steps) + 1, summary))
        return True

    budget = max(40, (task.get("checks") or {}).get("max_steps", 0) + 10)
    env = {k: str(v) for k, v in (task.get("env") or {}).items()}
    extra: dict = {}
    if fx is not None:
        env.update(fx.env)
        extra = dict(fx.scout_kwargs)
    if task.get("fresh_library"):
        # a task that must fetch an item itself, even if an earlier task in the run already saved it
        env["SCOUT_LIBRARY_DIR"] = str(library_dir().with_name(f"{library_dir().name}-{task['id']}"))
    saved_env = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    files_before = sum(1 for e in _read_index(library_dir()) if e.get("file"))
    t0 = time.perf_counter()
    try:
        if task.get("interrupt_after"):
            # Crash survival: stop after n steps (as if the process died), then resume from task.json alone.
            n = task["interrupt_after"]

            class Interrupted(Exception):
                pass

            def stop_after(msg: str) -> None:
                if msg.startswith(f"[{n}] "):
                    raise Interrupted
            try:
                Scout(rec, llm=llm, ask_approval=approve, max_steps=budget, notify=stop_after, **extra).run()
            except Interrupted:
                pass
            rec = TaskRecord.load(rec.id)
            o.status = f"interrupted at step {len(rec.steps)}"
        if sessions:
            # G4 campaign test: sessions until the campaign ends (max_sessions bounds it)
            for _ in range(sessions["n"] + 1):
                rec = Scout(TaskRecord.load(rec.id), llm=llm, ask_approval=approve, max_steps=budget,
                            session_minutes=sessions["minutes"], **extra).run()
                if rec.status != "paused":
                    break
        else:
            rec = Scout(rec, llm=llm, ask_approval=approve, max_steps=budget, **extra).run()
    except Exception as e:  # noqa: BLE001
        o.error = f"{type(e).__name__}: {e}"
    stage: dict = {}
    if task.get("then") and o.error is None:   # V2 G5: the second stage (the lead retry)
        try:
            rec, stage = STAGES[task["then"]](rec, fx)
        except Exception as e:  # noqa: BLE001
            o.error = f"stage {task['then']}: {type(e).__name__}: {e}"
    o.seconds = round(time.perf_counter() - t0, 1)
    try:
        files_after = sum(1 for e in _read_index(library_dir()) if e.get("file"))
        o.status, o.steps, o.report, o.record = rec.status, len(rec.steps), rec.report, str(rec.dir)
        o.checks = evaluate(task, rec, items_for_task(rec.id), files_before, files_after, approvals,
                            fixture=fx, stage=stage)
    finally:                                   # the task's env (and library) stay in place for its checks
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    o.passed = o.error is None and all(o.checks.values())
    return o


TEAM_LABEL = "V2.1 team experiment (comparison only, no pin)"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", type=int, default=1, help="run tasks of this phase and earlier")
    ap.add_argument("--phase-only", action="store_true", help="only the tasks of --phase itself")
    ap.add_argument("--team", action="store_true", help=f"{TEAM_LABEL}, requires --phase 4 --phase-only")
    ap.add_argument("--rigor", choices=["quick", "standard", "thorough"],
                    help="run every task at this rigor (default: each task's own, else quick)")
    ap.add_argument("--only", help="comma list of task ids")
    ap.add_argument("--skip-needs", default="", help="comma list: skip tasks needing these (browser, desktop, local, approval)")
    ap.add_argument("--repeats", type=int, default=1,
                    help="run the whole set this many times, each repeat with its own library (the gate uses 3)")
    ap.add_argument("--out", type=Path, default=ROOT / "results", help="the folder for this run's results folder")
    a = ap.parse_args(argv)

    if a.team and "--team" not in (sys.argv[1:] if argv is None else argv):
        ap.error("spell out --team to opt in to the experiment")
    if a.team and (a.phase != 4 or not a.phase_only):
        ap.error("--team requires --phase 4 --phase-only")
    out_dir = a.out / (time.strftime("%Y%m%d-%H%M%S") + ("-team-comparison" if a.team else "-tasks"))
    out_dir.mkdir(parents=True, exist_ok=not a.team)
    if a.team:
        print(TEAM_LABEL)
    os.environ["SCOUT_LIBRARY_DIR"] = str(out_dir / "library")
    os.environ["SCOUT_TASKS_DIR"] = str(out_dir / "tasks")
    sys.path.insert(0, str(ROOT))
    from scout.llm import LLM

    tasks = [t for t in load_tasks() if (t["phase"] == a.phase if a.phase_only else t["phase"] <= a.phase)]
    if a.only:
        wanted = set(a.only.split(","))
        tasks = [t for t in tasks if t["id"] in wanted]
    skip = {s for s in a.skip_needs.split(",") if s}
    llm = LLM()
    pick_model = getattr(llm, "pick_model", None)      # V2 N10: the model the engine serves (STRATA_MODEL first)
    note = pick_model() if callable(pick_model) else None
    if note:
        print(f"note: {note}")
    print(f"Model {llm.model_for('planner')}; {len(tasks)} task(s); writing to {out_dir}")
    outcomes: list[Outcome] = []
    for rep in range(1, a.repeats + 1):
        if a.repeats > 1:
            # each repeat starts from an empty library, so r07/r11 see the same situation every time
            os.environ["SCOUT_LIBRARY_DIR"] = str(out_dir / f"library-{rep}")
            os.environ["SCOUT_TASKS_DIR"] = str(out_dir / f"tasks-{rep}")
            print(f"Repeat {rep}/{a.repeats}")
        outcomes += run_set(tasks, llm, skip, out_dir, rep, a.rigor, team=a.team)
    return summarise(outcomes, a, llm, out_dir)


def run_set(tasks: list[dict], llm, skip: set[str], out_dir: Path, rep: int, rigor: str | None = None,
            *, team: bool = False) -> list[Outcome]:
    outcomes: list[Outcome] = []
    done: set[str] = set()
    for t in tasks:
        if skip & set(t.get("needs", [])):
            outcomes.append(Outcome(t["id"], t["phase"], repeat=rep, status="skipped",
                                    error=f"needs {', '.join(sorted(skip & set(t['needs'])))}"))
            print(f"  SKIP  {t['id']}  (needs {sorted(skip & set(t['needs']))})")
            continue
        if any(dep not in done for dep in t.get("after", [])):
            outcomes.append(Outcome(t["id"], t["phase"], repeat=rep, status="skipped", error="dependency did not run"))
            print(f"  SKIP  {t['id']}  (after {t['after']})")
            continue
        before = _answered(llm)
        o = run_one(t, llm, rigor, team=True) if team else run_one(t, llm, rigor)
        o.repeat = rep
        after = _answered(llm)
        o.models = [m for m, n in after.items() if n > before.get(m, 0)] or [_model_of(llm)]
        o.model = o.models[0] if len(o.models) == 1 else ", ".join(o.models)
        done.add(t["id"])
        outcomes.append(o)
        failed = [k for k, v in o.checks.items() if not v]
        print(f"  {'PASS' if o.passed else 'FAIL'}  {t['id']:<32} {o.status:<11} {o.steps:>3} steps {o.seconds:>6.1f}s"
              + (f"  failed: {failed}" if failed else "") + (f"  error: {o.error}" if o.error else ""))
        with open(out_dir / "results.jsonl", "a") as f:
            row = {"experiment": TEAM_LABEL, **o.__dict__} if team else o.__dict__
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return outcomes


def _model_of(llm) -> str:
    try:
        return llm.model_for("planner")
    except Exception as e:  # noqa: BLE001 - bookkeeping only
        return f"unknown ({type(e).__name__})"


def _answered(llm) -> dict[str, int]:
    """How many calls each model answered on this client so far (scout.llm.LLM.answered: probes not counted)."""
    got = getattr(llm, "answered", None)
    return dict(got) if isinstance(got, dict) else {}


def gate_models(outcomes: list[Outcome]) -> list[str]:
    """V2 N10: the models that answered during the runs, in order: every model of each run (`Outcome.models`, the
    calls it answered), not the one the client named at its end. A gate measured on more than one (the engine swapped
    its model during the eval, even inside one task) pins none: its results belong to no one model."""
    return list(dict.fromkeys(m for o in outcomes if o.status != "skipped"
                              for m in (o.models or ([o.model] if o.model else []))))


def _strata() -> tuple[dict | None, str]:
    from scout import strata_info
    try:
        fp = strata_info.current()
        return fp, strata_info.fingerprint_id(fp)
    except Exception as e:  # noqa: BLE001 - never fail an eval over its bookkeeping
        return None, f"unknown ({type(e).__name__})"


def _fanout_step(step: dict) -> bool:
    # A returned parts list also counts when every part failed. Refusals have no parts.
    return step["tool"] == "research_subtasks" and (
        step["ok"] is True or (step.get("summary") or "").startswith('{"parts":'))


def _reported_children(record: dict) -> tuple[set[str], bool]:
    """Collect IDs from intact step summaries or tool replies. Never interpret IDs as paths."""
    replies = {m["tool_call_id"]: m.get("content") for m in record.get("messages", [])
               if m.get("role") == "tool" and m.get("tool_call_id")}
    children = set()
    incomplete = False
    for step in record["steps"]:
        if not _fanout_step(step):
            continue
        found = False
        for raw in (step.get("summary"), replies.get(step.get("call_id"))):
            if not isinstance(raw, str):
                continue
            try:
                result = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(result, dict) or not isinstance(result.get("parts"), list):
                continue
            # A clipped or damaged summary must not mask IDs in the full reply.
            # Unserved parts legitimately have no child record.
            rows = result["parts"]
            if any(not isinstance(p, dict) or ("task_id" in p and
                   (not isinstance(p["task_id"], str) or not p["task_id"])) for p in rows):
                continue
            children.update(p["task_id"] for p in rows if "task_id" in p)
            found = True
        incomplete |= not found
    return children, incomplete


def _team_summary(ran: list[Outcome], repeats: int, out_dir: Path) -> list[str]:
    """Observations only. Inspect the runner's own repeat folders, never open a path from a record."""
    from scout.agent import SUB_STEPS

    if not ran:
        return ["No tasks ran. Team observations unavailable.", ""]
    parents = fanouts = children = over = deferred = reported = unreadable = 0
    incomplete = False
    for rep in {o.repeat for o in ran}:
        fanout_parents, child_parents = set(), set()
        expected, found = set(), set()
        root = out_dir / (f"tasks-{rep}" if repeats > 1 else "tasks")
        ids = {Path(o.record).name for o in ran if o.repeat == rep and o.record}
        try:
            folders = [] if root.is_symlink() else list(root.iterdir())
        except OSError:
            folders = []
        for folder in folders:
            path = folder / "task.json"
            try:
                if folder.is_symlink() or path.is_symlink() or not path.is_file():
                    unreadable += 1
                    continue
                raw = json.loads(path.read_text())
                state, steps = raw["state"], raw["steps"]
                if raw["id"] != folder.name or not isinstance(state, dict) or not isinstance(steps, list):
                    unreadable += 1
                    continue
                if folder.name in ids and state.get("team_mode") is True:
                    observed = sum(map(_fanout_step, steps))
                    if observed:
                        fanout_parents.add(folder.name)
                        named, clipped = _reported_children(raw)
                        incomplete |= clipped
                        expected.update((folder.name, child) for child in named)
                    fanouts += observed
                    parents += 1
                    # No bucket is written when there are no outstanding candidates.
                    bucket = state.get("deferred_candidates", {"items": []})
                    candidates = bucket.get("items") if isinstance(bucket, dict) else None
                    if (isinstance(candidates, list) and all(isinstance(item, dict) for item in candidates)
                            and type(bucket.get("count", 0)) is int
                            and bucket.get("count", len(candidates)) == len(candidates)):
                        reported += 1
                        deferred += len(candidates)
                    else:
                        unreadable += 1
                elif state.get("parent") in ids:
                    child_parents.add(state["parent"])
                    found.add((state["parent"], folder.name))
                    children += 1
                    over += len(steps) > SUB_STEPS
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                unreadable += 1
        incomplete |= fanout_parents != child_parents or not expected.issubset(found)
    lines = [f"Observed {parents}/{len(ran)} parent records. Parent fan-outs **{fanouts}**. "
             f"Child records **{children}**, over SUB_STEPS ({SUB_STEPS}) **{over}**.",
             f"Deferred candidates on parents **{deferred if reported else 'unknown'}** "
             f"({reported}/{len(ran)} parents reporting). Total elapsed **{sum(o.seconds for o in ran):.1f} s**."]
    if not fanouts:
        lines.append("No parent fan-out observed. This run does not demonstrate team coordination.")
    if parents != len(ran) or unreadable or incomplete:
        lines.append(f"Partial observations. {unreadable} unreadable or excluded entries. Counts may be low.")
    return [*lines, ""]


def summarise(outcomes: list[Outcome], a, llm, out_dir: Path) -> int:
    team = getattr(a, "team", False)
    ran = [o for o in outcomes if o.status != "skipped"]
    scored = [o for o in ran if a.phase != 7 or o.phase == 7]
    rate = sum(o.passed for o in scored) / max(1, len(scored))
    th = (yaml.safe_load(THRESHOLDS.read_text()) or {}).get(f"phase{a.phase}_tasks", {}).get("pass_rate", 0.75)
    fp, fp_id = _strata()
    complete = True
    if a.phase == 7:
        required = {t["id"] for t in load_tasks() if t["phase"] == 7}
        expected = {(tid, rep) for tid in required for rep in range(1, a.repeats + 1)}
        actual = [(o.task_id, o.repeat) for o in scored]
        complete = a.repeats >= 3 and len(actual) == len(expected) and set(actual) == expected
    passed = complete and bool(scored) and rate >= th
    used = gate_models(outcomes) or [_model_of(llm)]
    named = ", ".join(f"`{m}`" for m in used)
    lines = [f"# Task eval — phase {a.phase} — {time.strftime('%Y-%m-%d %H:%M')}", "",
             f"Model {named}{' (the engine changed its model during the eval: no pin)' if len(used) > 1 else ''}, "
             f"Strata fingerprint `{fp_id}`. Pass rate **{rate:.0%}** of "
             f"{len(scored)} run (threshold {th:.0%}): **{'PASS' if passed else 'FAIL'}**.", "",
             "| Task | Result | Status | Steps | Time | Failed checks |", "| --- | --- | --- | --- | --- | --- |"]
    if team:
        lines[0] += f" — {TEAM_LABEL}"
        lines[4:4] = _team_summary(ran, a.repeats, out_dir)
    if not complete:
        lines[2:2] = ["Incomplete G5. Run all five phase-7 tasks in each of at least three repeats.", ""]
    for o in outcomes:
        res = "skip" if o.status == "skipped" else ("pass" if o.passed else "fail")
        failed = ", ".join(k for k, v in o.checks.items() if not v) or (o.error or "")
        task = o.task_id + (f" (#{o.repeat})" if a.repeats > 1 else "")
        lines.append(f"| {task} | {res} | {o.status} | {o.steps} | {o.seconds:.0f}s | {failed} |")
    if a.repeats > 1:
        lines += ["", f"Per task over {a.repeats} repeats:", "", "| Task | Passed |", "| --- | --- |"]
        for tid in dict.fromkeys(o.task_id for o in ran):
            mine = [o for o in ran if o.task_id == tid]
            lines.append(f"| {tid} | {sum(o.passed for o in mine)}/{len(mine)} |")
    levels = sorted({o.rigor for o in ran})
    if levels:                                   # G4: what rigor costs
        lines += ["", "Cost per rigor level:", "", "| Rigor | Runs | Mean steps | Mean time | Passed |",
                  "| --- | --- | --- | --- | --- |"]
        for lv in levels:
            mine = [o for o in ran if o.rigor == lv]
            lines.append(f"| {lv} | {len(mine)} | {sum(o.steps for o in mine) / len(mine):.0f} | "
                         f"{sum(o.seconds for o in mine) / len(mine) / 60:.1f} min | {sum(o.passed for o in mine)}/{len(mine)} |")
    (out_dir / "summary.md").write_text("\n".join(lines) + "\n")
    if fp:
        from scout import strata_info
        (out_dir / "strata.json").write_text(json.dumps({"id": fp_id, **fp}, indent=1) + "\n")
        # A passed gate pins the Strata it passed on (X4), under its model (N10).
        if not team and passed and a.repeats >= 3 and len(used) == 1:
            strata_info.save_pin(fp, gate=f"phase {a.phase} tasks, {time.strftime('%Y-%m-%d')}",
                                 model=used[0])
            print(f"Strata pinned for {used[0]}: {strata_info.PIN} ({fp_id}); commit it with the results.")
    print(f"\nPass rate {rate:.0%} ({sum(o.passed for o in scored)}/{len(scored)}); threshold {th:.0%}. {out_dir / 'summary.md'}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
