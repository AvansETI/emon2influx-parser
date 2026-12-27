import json
import logging
import queue
import socket
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from emon2influx.diagnostics import ErrorReporter
from emon2influx.metrics import Metrics
from emon2influx.payload.registry import DecoderRegistry
from emon2influx.pipeline import Pipeline
from emon2influx.points import PointBuilder
from emon2influx.telegram.parser import TelegramParser
from emon2influx.watchdog import SystemdNotifier, Watchdog
from emon2influx.worker import Worker

from .telegrams import DSMR50_LINES, SIGNATURE, payload, with_crc

RECEIVED = datetime(2026, 11, 16, 17, 10, 30, tzinfo=UTC)
PREFIXES = ("2019-ETI-EMON-V01",)
GOOD = payload(with_crc(DSMR50_LINES))


class FlakyParser(TelegramParser):
    """Raises for the first `failures` telegrams, then behaves normally."""

    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures

    def parse(self, *args: Any, **kwargs: Any) -> Any:
        if self.failures > 0:
            self.failures -= 1
            raise ValueError("boom")
        return super().parse(*args, **kwargs)


class ListSink:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def add(self, lines: list[str], ack: object = None) -> None:
        self.lines.extend(lines)


class Summary:
    def __init__(self, fail: bool = False, on_call: Callable[[], None] | None = None) -> None:
        self.fail = fail
        self.on_call = on_call
        self.calls = 0

    def maybe_report(self) -> None:
        self.calls += 1
        if self.on_call:
            self.on_call()
        if self.fail:
            raise RuntimeError("summary broke")


class Health:
    def __init__(self, on_call: Callable[[], None]) -> None:
        self.on_call = on_call
        self.calls = 0

    def maybe_write(self) -> None:
        self.calls += 1
        self.on_call()
        raise RuntimeError("health broke")


def make(tmp_path: Path, failures: int = 1, limit: int = 5) -> tuple[Pipeline, Metrics, Path]:
    quarantine = tmp_path / "quarantine.jsonl"
    metrics = Metrics()
    reporter = ErrorReporter.create(metrics, limit_per_hour=limit, quarantine_file=quarantine)
    pipeline = Pipeline(
        DecoderRegistry(PREFIXES), FlakyParser(failures), PointBuilder("dsmr"), reporter, metrics
    )
    return pipeline, metrics, quarantine


def test_internal_error_is_contained(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    pipeline, metrics, quarantine = make(tmp_path)
    with caplog.at_level(logging.DEBUG, logger="emon2influx.errors"):
        assert pipeline.process(GOOD, RECEIVED) == []
    assert "category=internal" in caplog.text
    assert "ValueError: boom" in caplog.text
    assert "Traceback (most recent call last)" in caplog.text
    entry = json.loads(quarantine.read_text().splitlines()[0])
    assert entry["category"] == "internal"
    assert entry["signature"] == SIGNATURE
    assert metrics.snapshot().errors == {"internal": 1}
    # The next message is processed normally.
    assert pipeline.process(GOOD, RECEIVED) != []


def test_rate_limit_applies_to_traceback(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    pipeline, metrics, _ = make(tmp_path, failures=10, limit=2)
    with caplog.at_level(logging.DEBUG, logger="emon2influx.errors"):
        for _ in range(5):
            assert pipeline.process(GOOD, RECEIVED) == []
    assert caplog.text.count("Traceback (most recent call last)") == 2
    assert metrics.snapshot().errors == {"internal": 5}


def test_run_and_drain_survive_internal_error(tmp_path: Path) -> None:
    pipeline, _, _ = make(tmp_path, failures=2)
    messages: queue.Queue[tuple[bytes, datetime, None]] = queue.Queue()
    sink = ListSink()
    stop = threading.Event()
    summary = Summary(on_call=lambda: stop.set() if messages.empty() else None)
    worker = Worker(messages, pipeline, sink, summary)  # type: ignore[arg-type]
    for _ in range(3):
        messages.put((GOOD, RECEIVED, None))
    worker.run(stop)
    assert sink.lines  # the third message was written after two failures

    pipeline.parser.failures = 1  # type: ignore[attr-defined]
    messages.put((GOOD, RECEIVED, None))
    messages.put((GOOD, RECEIVED, None))
    before = len(sink.lines)
    assert worker.drain() == 2
    assert len(sink.lines) > before


def test_failing_housekeeping_does_not_end_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    pipeline, _, _ = make(tmp_path, failures=0)
    stop = threading.Event()
    now = [0.0]

    def advance() -> None:
        now[0] += 1000

    summary = Summary(fail=True, on_call=advance)
    health = Health(lambda: stop.set() if summary.calls >= 3 else None)
    worker = Worker(
        queue.Queue(),
        pipeline,
        ListSink(),  # type: ignore[arg-type]
        summary,  # type: ignore[arg-type]
        health,  # type: ignore[arg-type]
        clock=lambda: now[0],
    )
    with caplog.at_level(logging.ERROR, logger="emon2influx"):
        worker.run(stop)
    assert summary.calls == health.calls == 3
    # Three iterations of 1000 s: one log line per call site, not three.
    assert caplog.text.count("summary failed") == 1
    assert caplog.text.count("health failed") == 1


def test_watchdog_notifier_sends_datagram(tmp_path: Path) -> None:
    path = str(tmp_path / "notify")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(path)
        server.settimeout(2)
        SystemdNotifier(path).watchdog()
        assert server.recv(64) == b"WATCHDOG=1"


def test_watchdog_notifier_abstract_namespace() -> None:
    name = f"emon2influx-test-{threading.get_ident()}"
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind("\0" + name)
        server.settimeout(2)
        SystemdNotifier("@" + name).watchdog()
        assert server.recv(64) == b"WATCHDOG=1"


def test_watchdog_notifier_noop_without_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    SystemdNotifier().watchdog()


def test_watchdog_notifier_swallows_oserror(tmp_path: Path) -> None:
    SystemdNotifier(str(tmp_path / "missing")).watchdog()


def test_watchdog_throttled_to_30_seconds() -> None:
    class Counter:
        pings = 0

        def watchdog(self) -> None:
            self.pings += 1

    counter = Counter()
    now = [100.0]
    dog = Watchdog(counter, clock=lambda: now[0])  # type: ignore[arg-type]
    dog.maybe_ping()
    now[0] += 29
    dog.maybe_ping()
    assert counter.pings == 1
    now[0] += 1
    dog.maybe_ping()
    assert counter.pings == 2
