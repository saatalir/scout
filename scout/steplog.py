"""Q4: `--log FILE`: one line per step, appended and flushed to disk as each step is logged, so a person (or a
script) can follow a run with `tail -f`. The task record (task.json) and events.jsonl stay the source of truth;
this file is only a view of them. Writing it never fails a task.

    2026-12-16T21:30:05 20261216-212950-find-papers-1a2b [3] search_papers ok 1.2s {"query": "…"} -> 8 results …
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path


class StepLog:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path).expanduser()
        if self.path.parent:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._f = open(self.path, "a", encoding="utf-8")

    @staticmethod
    def line(rec, step) -> str:
        from .redact import of_record                   # S3: never a secret sign_in used; the id and tool kept
        secrets = of_record(rec)
        a, summary = step.args, str(step.summary)
        if secrets is not None:
            a, summary = secrets.scrubbed(a), secrets.scrub(summary)
        when = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(step.at))
        args = json.dumps(a, ensure_ascii=False)
        args = args if len(args) <= 160 else args[:160] + "…"
        summary = " ".join(summary.split())[:200]
        from .progress import step_tag                  # V2 N12: a step that added nothing new is marked
        return (f"{when} {rec.id} [{step.n}] {step.tool} {'ok' if step.ok else 'ERR'} {step.seconds:.1f}s "
                f"{args} -> {summary}{step_tag(rec, step)}")

    def __call__(self, rec, step) -> None:
        self._f.write(self.line(rec, step) + "\n")
        self._f.flush()
        try:
            os.fsync(self._f.fileno())          # on disk before the next step starts
        except OSError:
            pass

    def note(self, rec, text: str) -> None:
        """A line that is not a step (V2 N12: a no-progress guard action), flushed as the steps are."""
        from .redact import of_record
        secrets = of_record(rec)
        text = secrets.scrub(str(text)) if secrets is not None else str(text)
        when = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
        self._f.write(f"{when} {rec.id} [guard] {' '.join(text.split())[:200]}\n")
        self._f.flush()

    def close(self) -> None:
        try:
            self._f.close()
        except OSError:
            pass
