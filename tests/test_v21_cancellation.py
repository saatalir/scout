"""Work cannot be admitted after a deadline, or published after a stall."""
import threading
import time

from scout import agent, engine, library, resilience
from scout.subtasks import Part
from scout.task import TaskRecord
from test_v21_budgets import make_scout, save_call
from timing import SLOW, TEST_BROWSER_TIMEOUT


def test_saturated_pool_checkpoints_at_task_deadline(monkeypatch):
    pool = resilience.DaemonPool(1)
    occupied, release = threading.Event(), threading.Event()

    def hold():
        occupied.set()
        release.wait(TEST_BROWSER_TIMEOUT)

    first = pool.submit(hold)
    assert occupied.wait(TEST_BROWSER_TIMEOUT)
    try:
        # Keep model and report work on the normal pool. Only the tool is queued.
        original = agent.run_watched

        def queued(*args, **kw):
            with monkeypatch.context() as m:
                m.setattr(resilience, "_POOL", pool)
                scout.deadline.started = scout.deadline.clock()
                scout.deadline.seconds = 0.06
                return original(*args, **kw)

        monkeypatch.setattr(agent, "run_watched", queued)
        rec = TaskRecord.create("Busy pool", tor=False)
        scout, _ = make_scout(rec, [[save_call(1)], "Not filed"])
        scout.tool_seconds = 8 * SLOW
        start = time.monotonic()
        result = scout.run()
        assert time.monotonic() - start < 4 * SLOW
        assert not result.steps and result.pause_reason == "wall"
        assert TaskRecord.load(rec.id).state["deferred_candidates"]["count"] == 1
    finally:
        release.set()
        first.result(timeout=TEST_BROWSER_TIMEOUT)
    pool.submit(lambda: None).result(timeout=TEST_BROWSER_TIMEOUT)
    assert library.find_existing(doi="10.1234/paper-1") is None


def test_stalled_part_cannot_start_publication_during_stop_grace(monkeypatch):
    parent, _ = make_scout(TaskRecord.create("Parent", tor=False), [])
    rec = TaskRecord.create("Worker", tor=False)
    rec.state["parent"] = parent.rec.id
    rec.save()
    part = Part(1, "Worker", child=rec)
    scout, _ = make_scout(rec, [])
    scout.stop = part.stop
    paused, release = threading.Event(), threading.Event()
    real = library.begin_commit

    def before_publication():
        paused.set()
        assert release.wait(TEST_BROWSER_TIMEOUT)
        real()

    monkeypatch.setattr(library, "begin_commit", before_publication)
    monkeypatch.setattr(agent.stopping, "STOP_WAIT_SECONDS", TEST_BROWSER_TIMEOUT)
    errors = []

    def attempt():
        token = engine.current_part.set(part)
        try:
            scout._run_tool(30, None, "save_to_library", {"title": "Sample", "doi": "10.1234/frozen"})
        except resilience.DeadlineExceeded as exc:
            errors.append(str(exc))
        finally:
            engine.current_part.reset(token)

    worker = threading.Thread(target=attempt, daemon=True)
    worker.start()
    try:
        assert paused.wait(TEST_BROWSER_TIMEOUT)
        assert parent._give_up(part)["status"] == "stalled"
    finally:
        release.set()
        worker.join(timeout=TEST_BROWSER_TIMEOUT)
    assert errors and "before publication" in errors[0]
    assert not parent.rec.files and not TaskRecord.load(rec.id).files
    assert library.find_existing(doi="10.1234/frozen") is None


def test_sibling_cannot_publish_while_parent_cleanup_is_blocked(monkeypatch):
    from scout import stop

    parent, _ = make_scout(TaskRecord.create("Parent", tor=False), [[save_call(1)], "Stopped"])
    parent._stop_watch = stop.Watcher.for_run(parent.rec.dir)
    first, second = Part(1, "First sibling"), Part(2, "Second sibling")
    original = library.begin_commit
    outcomes = []

    def interrupted():
        # Simulate the parent observing the stop before the first sibling
        # releases its startup lock. Neither per-part flag has been set yet.
        with first.lock:
            request = stop.write(parent.rec.dir, who="fixture", reason="end research")
            parent._stop_watch.trigger(request, "sub-agents")
            assert not second.stop.is_set()
            try:
                original()
            except resilience.DeadlineExceeded:
                outcomes.append("cancelled")
                raise
            outcomes.append("published")

    monkeypatch.setattr(library, "begin_commit", interrupted)
    parent._run_sub(second)
    assert outcomes == ["cancelled"]
    assert library.find_existing(doi="10.1234/paper-1") is None
