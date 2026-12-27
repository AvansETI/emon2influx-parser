"""Acknowledge after processing (#4, doc/persistent-session.md)."""

import queue
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from emon2influx.source.acks import AckTracker
from emon2influx.source.mqtt import MqttSource

from .test_sink import lines, make
from .test_structure import settings


class Log:
    def __init__(self) -> None:
        self.acked: list[str] = []

    def ack(self, name: str) -> Any:
        return lambda: self.acked.append(name)


def test_no_acknowledgement_before_the_write(tmp_path: Path) -> None:
    sink, _, _ = make(tmp_path)
    log = Log()
    sink.add(lines(0, 2), log.ack("a"))
    assert log.acked == []
    sink.tick()
    assert log.acked == ["a"]


def test_order_is_kept_for_messages_without_points(tmp_path: Path) -> None:
    sink, _, _ = make(tmp_path)
    log = Log()
    sink.add(lines(0, 1), log.ack("a"))
    sink.add([], log.ack("rejected"))
    assert log.acked == []
    sink.tick()
    assert log.acked == ["a", "rejected"]


def test_a_message_over_a_batch_border_waits_for_its_last_line(tmp_path: Path) -> None:
    sink, influx, _ = make(tmp_path)  # batch size 3
    log = Log()
    seen: list[int] = []
    sink.add(lines(0, 2), log.ack("a"))
    sink.add(lines(2, 3), lambda: seen.append(len(influx.accepted)))
    sink.tick()
    assert log.acked == ["a"]
    assert seen == [5]


def test_outage_acknowledges_after_the_spool(tmp_path: Path) -> None:
    sink, influx, _ = make(tmp_path)
    influx.up = False
    spooled: list[int] = []
    sink.add(lines(0, 2), lambda: spooled.append(sink.spool.count_files()))
    sink.tick()
    assert spooled == [1]


def test_rejected_data_is_acknowledged(tmp_path: Path) -> None:
    sink, influx, _ = make(tmp_path)
    influx.reject = 400
    log = Log()
    sink.add(lines(0, 2), log.ack("a"))
    sink.tick()
    assert log.acked == ["a"]


def test_spool_failure_keeps_the_data_and_the_ack(tmp_path: Path, monkeypatch: Any) -> None:
    sink, influx, clock = make(tmp_path)
    influx.up = False
    log = Log()

    def full(batch: list[str]) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(sink.spool, "append", full)
    sink.add(lines(0, 2), log.ack("a"))
    sink.tick()
    sink.tick()
    assert log.acked == []
    influx.up = True
    clock.now += 1000
    sink.tick()
    assert influx.accepted == lines(0, 2)
    assert log.acked == ["a"]


def test_ack_of_an_earlier_connection_is_not_sent() -> None:
    sent: list[int] = []
    tracker = AckTracker(lambda mid, qos: sent.append(mid), clock=lambda: 5.0)
    assert tracker.received(1, 0) is None
    old = tracker.received(2, 1)
    assert old and tracker.unacked() == 1
    tracker.connection_lost()
    assert tracker.unacked() == 0
    new = tracker.received(2, 1)
    old()
    assert sent == [] and tracker.unacked() == 1
    assert new
    new()
    assert sent == [2] and tracker.unacked() == 0


def message(mid: int, dup: bool = False) -> Any:
    return SimpleNamespace(payload=b"{}", qos=1, mid=mid, dup=dup)


def test_source_ignores_messages_while_stopping_and_counts_redeliveries(tmp_path: Path) -> None:
    meters: queue.Queue[Any] = queue.Queue()
    redelivered: list[int] = []
    source = MqttSource(
        settings(tmp_path), meters, lambda: None, on_redelivery=lambda: redelivered.append(1)
    )
    source._on_message(None, None, message(1, dup=True))  # type: ignore[arg-type]
    source.stop_receiving()
    source._on_message(None, None, message(2))  # type: ignore[arg-type]
    assert meters.qsize() == 1 and redelivered == [1]
    assert source.acks.unacked() == 1
