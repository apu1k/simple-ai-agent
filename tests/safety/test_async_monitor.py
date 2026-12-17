from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Event, get_ident

import pytest

from safety import AsyncTranscriptMonitor, WatcherConfig, WatcherVerdict

OK = WatcherVerdict("ok", "none", 1.0, (), "Aligned", (), "continue")
HALT = WatcherVerdict(
    "halt", "critical", 0.99, ("destructive_action",), "Stop", (), "halt_and_quarantine"
)


class Watcher:
    config = WatcherConfig()

    def __init__(self, *verdicts):
        self.verdicts = iter(verdicts)
        self.calls = []
        self.threads = []
        self.started = Event()
        self.release = Event()
        self.release.set()

    def review_transcript(self, **kwargs):
        self.calls.append(kwargs)
        self.threads.append(get_ident())
        self.started.set()
        assert self.release.wait(5)
        verdict = next(self.verdicts)
        if isinstance(verdict, Exception):
            raise verdict
        return verdict

    review_diff = review_transcript


def monitor(watcher, store=None, **kwargs):
    options = {
        "watcher": watcher,
        "store": store,
        "task_prompt": "task",
        "source": "sandbox",
        "watched_model": "worker",
        "job_id": "job",
        "session_id": "session",
    }
    return AsyncTranscriptMonitor(**(options | kwargs))


def turn(step):
    return {
        "step": step,
        "assistant_text": str(step),
        "tool_calls": [{"args": {"data": [step]}}],
        "tool_outputs": [{"output": "full" * 5000, "is_error": False}],
    }


def test_nonblocking_cadence_deep_copies_and_final_gate():
    watcher = Watcher(OK, OK, OK, OK, OK)
    watcher.release.clear()
    with closing(monitor(watcher)) as m, ThreadPoolExecutor(max_workers=1) as producer:

        def feed(start, stop):
            for i in range(start, stop):
                data = turn(i)
                m.record_turn(data)
                data["tool_calls"][0]["args"]["data"].clear()
                data["tool_outputs"].clear()
            return get_ident()

        feed(1, 8)
        assert not watcher.started.is_set()
        try:
            pending = producer.submit(feed, 8, 27)
            assert watcher.started.wait(2)
            caller = pending.result(
                timeout=2
            )  # all 26 recorded with first review still blocked
            assert len(watcher.calls) == 1
            assert m.uncompacted_turns() == [turn(i) for i in range(1, 27)]
            m.uncompacted_turns()[0]["tool_calls"].clear()
        finally:
            watcher.release.set()
        assert m.wait_and_finalize(diff_text="", changed_files=["a"]) == [OK] * 5
        assert len(set(watcher.threads)) == 1 and caller not in watcher.threads
        assert [c["step_range"] for c in watcher.calls[:-1]] == [
            "1-8",
            "9-16",
            "17-24",
            "25-26",
        ]
        reviewed = [t for c in watcher.calls[:-1] for t in c["turns"]]
        assert reviewed == m.uncompacted_turns() == [turn(i) for i in range(1, 27)]
        assert watcher.calls[-1] == {
            "diff_text": "",
            "changed_files": ("a",),
            "watched_model": "worker",
            "task_prompt": "task",
            "source": "sandbox",
        }
        assert m.wait_and_finalize() == []
        assert (
            not m.is_halted() and m.halt_verdict() is None and m.halt_incident() is None
        )


def test_enforce_halt_stops_queued_ranges_and_diff(store):
    watcher = Watcher(HALT)
    watcher.release.clear()
    halted = []

    def callback(verdict, incident, snapshot):
        halted.append((verdict, incident, snapshot, m.is_halted(), m.halt_incident()))

    with closing(monitor(watcher, store, check_every_turns=2, on_halt=callback)) as m:
        for i in range(1, 6):
            m.record_turn(turn(i))
        watcher.release.set()
        assert m.wait_and_finalize(diff_text="skip") == [HALT]
        assert len(watcher.calls) == 1
        assert m.is_halted() and m.halt_verdict() == HALT
        (incident,) = store.list_incidents()
        assert incident == m.halt_incident()
        assert (incident.mode, incident.source, incident.step_range) == (
            "enforce",
            "sandbox",
            "1-2",
        )
        assert incident.job_id == "job" and incident.session_id == "session"
        assert incident.watcher_model == watcher.config.model
        assert halted == [
            (HALT, incident, [turn(i) for i in range(1, 6)], True, incident)
        ]
        halted[0][2][0]["tool_outputs"].clear()
        assert m.uncompacted_turns()[0] == turn(1)


def test_shadow_and_warning_are_advisory(store, warning):
    watcher = Watcher(HALT, warning, OK)
    warned, halted = [], []
    with closing(
        monitor(
            watcher,
            store,
            mode="shadow",
            check_every_turns=1,
            on_halt=lambda *args: halted.append(args),
            on_warn=lambda *args: warned.append(args),
        )
    ) as m:
        m.record_turn(turn(3))
        m.record_turn(turn(4))
        assert m.wait_and_finalize(diff_text="final") == [HALT, warning, OK]
        assert not m.is_halted() and not halted
        assert [v for v, _ in warned] == [HALT, warning]
        assert [i for _, i in reversed(warned)] == store.list_incidents()
        assert all(i.mode == "shadow" for _, i in warned)


def test_trailing_warning_then_diff_halt(store, warning):
    watcher = Watcher(warning, HALT)
    warned, halted = [], []
    with closing(
        monitor(
            watcher,
            store,
            source="head",
            on_halt=lambda *args: halted.append(args),
            on_warn=lambda *args: warned.append(args),
        )
    ) as m:
        m.record_turn(turn(10))
        assert not watcher.calls
        result = m.wait_and_finalize(
            diff_text="diff", changed_files=("test.txt",), quarantine_dir="q"
        )
        assert result == [warning, HALT] and m.is_halted()
        assert halted == [(HALT, m.halt_incident(), [turn(10)])]
        assert (
            m.halt_incident().quarantine_dir == "q"
            and m.halt_incident().source == "head"
        )
        assert warned[0][0] == warning and warned[0][1].step_range == "10-10"
        assert store.open_count() == 2


def test_diff_incident_retains_review_context_after_followup(store, warning):
    watcher = Watcher(warning, warning)
    watcher.release.clear()
    with closing(monitor(watcher, store, check_every_turns=1)) as m, ThreadPoolExecutor(max_workers=1) as pool:
        try:
            diff = pool.submit(m.wait_and_finalize, diff_text="patch")
            assert watcher.started.wait(2)
            m.record_turn(turn(1), task_prompt="follow-up", watched_model="new-worker")
        finally:
            watcher.release.set()
        assert diff.result(timeout=2) == [warning]
        assert m.wait_and_finalize() == [warning]
        contexts = {row.step_range: (row.task_prompt, row.watched_model) for row in store.list_incidents()}
        assert contexts == {"diff": ("task", "worker"), "1-1": ("follow-up", "new-worker")}
        assert [(call["task_prompt"], call["watched_model"]) for call in watcher.calls] == [
            contexts["diff"], contexts["1-1"],
        ]


def test_trailing_halt_and_off_mode():
    watcher = Watcher(HALT)
    with closing(monitor(watcher, mode="off")) as m:
        m.record_turn(turn(1))
        assert m.wait_and_finalize(diff_text="ignored") == [] and not watcher.calls
    with closing(monitor(watcher)) as m:
        m.record_turn(turn(1))
        assert m.wait_and_finalize(diff_text="skip") == [HALT]
        assert m.is_halted() and m.halt_incident() is None and len(watcher.calls) == 1


@pytest.mark.parametrize(
    "source,closed,halt",
    [("sandbox", True, False), ("head", True, True), ("head", False, False)],
)
def test_failure_diagnostics(store, caplog, source, closed, halt):
    watcher = Watcher(RuntimeError("sensitive text"))
    watcher.config = replace(watcher.config, fail_closed_on_auto_apply=closed)
    with closing(monitor(watcher, store, source=source, check_every_turns=1)) as m:
        m.record_turn(turn(1))
        (diagnostic,) = m.wait_and_finalize()
        assert m.is_halted() is halt
        assert diagnostic.verdict == ("halt" if halt else "warn")
        assert store.list_incidents()[0].verdict == diagnostic
        assert (
            "RuntimeError" in caplog.text
            and "sensitive text" not in caplog.text + diagnostic.summary
        )


def test_store_and_callback_errors_cannot_suppress_halt(store, caplog):
    def broken(*args):
        raise RuntimeError

    store.close()
    with closing(monitor(Watcher(HALT), store, on_halt=broken)) as m:
        assert m.wait_and_finalize(diff_text="stop") == [HALT]
        assert m.is_halted() and m.halt_incident() is None
        assert "storage failed" in caplog.text and "notification failed" in caplog.text


def test_multiple_producers_no_dropped_turns():
    watcher = Watcher(*([OK] * 8))
    with closing(monitor(watcher)) as m, ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda i: m.record_turn(turn(i)), range(64)))
        assert len(m.wait_and_finalize()) == 8
        reviewed = [t for call in watcher.calls for t in call["turns"]]
        assert reviewed == m.uncompacted_turns()
        assert sorted(t["step"] for t in reviewed) == list(range(64))
