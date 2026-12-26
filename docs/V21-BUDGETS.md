# V2.1: Strict Per-Action Budgets and Deferred Candidates

## Overview

Previously, `Scout._handle_calls()` executed an entire batch of tool calls from a single planner turn while the outer loop in `Scout.run()` checked `self._used() >= self.max_steps` and `self.deadline.expired` only at the start of the turn. A turn containing five `save_to_library` calls with `max_steps=2` therefore performed and logged five saves.

V2.1 closes that gap without changing defaults, config, routes, approvals, stop handling, verification, no-progress guards, or redaction invariants.

## Per-Action Budget Enforcement

Before **every** call in a batch in `Scout._handle_calls()` (after `self._check_stop()` and before JSON parsing or dispatch — covering normal tools, `save_to_library`, `download_file`, `finish`, `hand_to_human`, `request_approval`, `research_subtasks`, `sign_in`, `sign_up`, browser/desktop tools, and invalid calls):

1. `Scout._budget_exhausted()` checks:
   - `self._used() >= self.max_steps` → `("step-cap", ...)`
   - `self.deadline.expired` → `("wall", ...)`
2. If exhausted, `Scout._skip_remaining_calls()` runs via `Scout._reply_not_run()`:
   - No further actions, approvals, hand-offs, verification calls, side effects, or logged steps (`rec.log`) occur.
   - Already-started transactions complete with their existing safety semantics (including `PublicationPending`, redaction, proof checks, and lead updates).
   - Every unrun call's raw arguments in the recorded assistant message are replaced with `"{}"` (including bad JSON and calls with tokens/URLs/notes) so final reports, persisted records, and resume see only the safe candidate view/reason.
   - Every unrun call ID in the batch receives **one matching adjacent `role: "tool"` reply** directly after the assistant turn (and before any flushed frames, nudges, or reports), beginning with `NOT RUN:`.
   - Any eligible skipped `save_to_library` or `download_file` call is checked against filed metadata (with a `(mtime_ns, size)` front-matter cache) and recorded as a safe unfiled deferred candidate with a truthful reply (`kept`, `merged`, `dropped`, or `already-filed`).
   - Pending desktop frames are flushed after all tool replies (`self._flush_frames()`).
   - One trace `note` event (not a `tool` event or step) records how many calls were skipped.
   - The run closes through the existing ending pathway: `self._end_session(why)` for campaigns (`pause_reason="session-end"`), or `self._final_report(why, kind)` for direct, child, and resumed runs (`pause_reason="step-cap"` or `"wall"`).
   - `rec.save()` persists the record before returning.

When a batch ends early on a terminal call (`finish`, `hand_to_human`, an automatic `sign_in`/`sign_up` hand-off, or a mid-batch `RouteUnavailable`), remaining calls are answered by the same `_reply_not_run()` helper with `record_deferred=False` (`"{}"` args, adjacent `NOT RUN:` replies, no execution, no phantom step, preserving the earlier terminal result rather than turning it into a budget pause). Automatic hand-offs after the final allowed `sign_in`/`sign_up` step keep full hand-off/approval record semantics without logging a synthetic extra `hand_to_human` step.

Because every `tool_call_id` is answered in the transcript, `_repair_transcript()` on resume does not see unanswered calls and does not silently replay anything.

## Transient Remaining-Step Context

On regular planner turns (`not final` and not finish-only `tools=[finish]`), `Scout._model_turn()` passes a short transient budget note to `Scout._prompt_messages(budget_note=...)`:

```text
[Scout] Budget: <left> step(s) remaining (<used>/<max> used).
```

(Or `session step(s)` during campaign sessions.)

- Placed at the **end** of the transient prompt (never in the system prompt, never mutating `rec.messages`, and never splitting tool replies) so earlier conversation prefixes stay cacheable across turns.
- When the prompt already ends with a string user nudge/context message after the objective (excluding carried denial-hint blocks once turns exist, so repeated turns leave hint text unchanged), appends to a shallow copy of that message to preserve `["system", "user", "user"]` roles and existing nudge checks; otherwise appends to the last transient note message or as a transient final `user` message.
- Omitted on final-report-only turns (`final=True`, e.g., `_final_report` and `_end_session`) and `finish_only_next`.

## Deferred Unfiled Candidates (`scout/deferred.py`)

Skipped `save_to_library` and `download_file` calls are preserved in the optional field `record.state["deferred_candidates"]`:

```json
{
  "items": [
    {
      "tool": "save_to_library",
      "reason": "step-cap",
      "status": "unfiled",
      "title": "Example Paper",
      "doi": "10.1234/example",
      "kind": "paper"
    }
  ],
  "count": 1,
  "dropped": 0
}
```

Safety and bounding rules:

- Only `save_to_library` and `download_file` with a parsed JSON object (`dict`) are eligible. Invalid JSON, non-dict payloads, and other tools record nothing.
- Never stores raw URLs (`url`, `source_url`), filesystem paths (`download_path`, `filename`), notes, authors, or arbitrary tool arguments.
- Titles are passed through the task scrubber (`self._secrets.scrub`), control characters and newlines are collapsed, URLs (`http://`, `https://`, `ftp://`, `file://`), credentialed authorities (`user:pass@host`), bearer/JWT/API-key/password/token/`session_id` patterns (including quoted values and JSON-style `"key": "value"`) are stripped/redacted, and length is capped at `MAX_TITLE_CHARS` (200). Placeholder-only titles are dropped.
- File-needed intent (`download_file` or a non-empty `url`/`download_path` on `save_to_library`) is tracked only as boolean `needs_file: True` (never storing the URL or path). Metadata-only saves do not clear file-needed candidates.
- DOIs and arXiv IDs are scrubbed, rejected if they contain `@`, `?`, `#`, whitespace, control chars, secret patterns, `[secret]`, or non-canonical URL prefixes, normalized, and validated against strict regexes.
- `kind` is restricted to `ALLOWED_KINDS`.
- Entries without any surviving `title`, `doi`, or `arxiv` are discarded.
- Malformed entries (including unhashable `tool` values like `[]`) and invalid `source` tags are rejected safely.
- `status` is always `"unfiled"`: candidates are never treated as saved, downloaded, verified, or campaign progress/saturation evidence.
- Deduplicated by DOI, arXiv ID, or NFKC/casefolded Unicode normalized title (preserving Greek/CJK/etc.; a candidate with a strong identifier is never cleared or merged by title alone against an item lacking that identifier). Duplicate matches enrich missing safe fields (and OR `needs_file`) without inflating `count` or `dropped`.
- Bounded to `MAX_CANDIDATES` (50); distinct new entries beyond the cap increment `dropped` and receive a truthful dropped notice instead of claiming they were recorded.

### Inspection, Resume, Campaigns, and Children

- **`scout show <id>`**: prints `deferred.for_show(r.state)` when present (kept count, dropped count when > 0, and `NOT saved or verified`).
- **Reports**: `Scout._record_line()` appends `deferred.for_report(self.rec.state)` (empty when none exist).
- **Resume**: `Scout._show_deferred()` nudges once per run with `deferred.for_model(rec.state)`, framing candidates as quoted `UNTRUSTED DATA` that are not saved/verified and will not be auto-replayed.
- **Campaigns**: `campaign.compacted()` carries deferred candidates across session compaction (setting `_deferred_shown = True` to avoid duplicating the nudge in the same session). `deferred_candidates` is never cleared by `_begin_session()` and never counts toward campaign saturation/progress.
- **Sub-agents / children**: `Scout._merge()` calls `deferred.merge(self.rec.state, child.state, child_id=child.id)` (storing only a bounded hashed reference `child-<sha256[:8]>` or `part-<n>`, never raw IDs) followed by `deferred.prune_filed(self.rec.state, self.rec.files, cache=self._filed_meta_cache)`. Child discoveries survive on the parent, child `dropped` counts are preserved, and already-filed items are pruned in either direction.
- **Later filing**: `Scout._leads_filed()` and the `already_in_library` branch of `Scout._save()` call `deferred.mark_filed(...)` so stale unfiled claims are cleared once filed.
- **Historical records**: records without `deferred_candidates` remain fully compatible and load/resume unchanged.

## Verification

Offline tests live in [`tests/test_v21_budgets.py`](../tests/test_v21_budgets.py):

```bash
python -m pytest -q tests/test_v21_budgets.py
```

Live end-to-end checks against a real model server are not run by this offline suite.
