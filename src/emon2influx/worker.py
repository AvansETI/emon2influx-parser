"""The processing loop: takes messages off the queue, runs them through the pipeline and hands
the points to the sink."""

import logging
import queue
import threading
import time
from collections.abc import Callable

from .health import HealthReporter
from .kitlog import LogPipeline
from .pipeline import Pipeline
from .sink.sink import InfluxSink
from .source.mqtt import Message
from .summary import SummaryReporter
from .watchdog import Watchdog

log = logging.getLogger("emon2influx")

LOG_FAILURE_EVERY_S = 3600.0
LOG_BURST = 50
LOG_QUEUE_DRAIN = 500


class Worker:
    def __init__(
        self,
        messages: "queue.Queue[Message]",
        pipeline: Pipeline,
        sink: InfluxSink,
        summary: SummaryReporter,
        health: HealthReporter | None = None,
        watchdog: Watchdog | None = None,
        clock: Callable[[], float] = time.monotonic,
        logs: "queue.Queue[Message] | None" = None,
        log_pipeline: LogPipeline | None = None,
    ) -> None:
        self.messages = messages
        self.pipeline = pipeline
        self.sink = sink
        self.summary = summary
        self.health = health
        self.watchdog = watchdog
        self.clock = clock
        self.logs = logs
        self.log_pipeline = log_pipeline
        self._logged: dict[str, float] = {}

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                raw, received_at, ack = self.messages.get(timeout=0.25)
            except queue.Empty:
                # Idle: this is when kit logs get their turn.
                self._process_logs(LOG_BURST)
            else:
                self.sink.add(self.pipeline.process(raw, received_at), ack)
                # One log per meter message, so logs cannot starve under constant load.
                self._process_logs(1)
            self._guarded("summary", self.summary.maybe_report)
            if self.health:
                self._guarded("health", self.health.maybe_write)
            if self.watchdog:
                self.watchdog.maybe_ping()

    def _process_logs(self, limit: int) -> None:
        if self.logs is None or self.log_pipeline is None:
            return
        for _ in range(limit):
            try:
                raw, received_at, ack = self.logs.get_nowait()
            except queue.Empty:
                return
            self.sink.add(self.log_pipeline.process(raw, received_at), ack)

    def _guarded(self, site: str, call: Callable[[], None]) -> None:
        """A failing housekeeping call must not stop the loop; logged once per hour per site."""
        try:
            call()
        except Exception:
            now = self.clock()
            last = self._logged.get(site)
            if last is None or now - last >= LOG_FAILURE_EVERY_S:
                self._logged[site] = now
                log.exception("%s failed; continuing", site)

    def drain(self) -> int:
        """Processes what was already received; returns the number of messages."""
        count = 0
        while True:
            try:
                raw, received_at, ack = self.messages.get_nowait()
            except queue.Empty:
                self._process_logs(LOG_QUEUE_DRAIN)
                return count
            self.sink.add(self.pipeline.process(raw, received_at), ack)
            count += 1
