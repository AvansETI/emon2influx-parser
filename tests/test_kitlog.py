import json
import queue
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from emon2influx.container import build
from emon2influx.kitlog import LogPipeline, looks_like_log
from emon2influx.metrics import Metrics
from emon2influx.sink.writer import DryRunWriter
from emon2influx.source.mqtt import MqttSource
from emon2influx.summary import SummaryReporter
from emon2influx.worker import Worker

from .telegrams import DSMR50_LINES, payload, with_crc
from .test_structure import settings

SIGNATURE = "2026-MNEXT-EMON-V02-A1B2C3-000000"
RECEIVED = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)
KIT_TS = 1796723000  # within MAX_AGE of RECEIVED


def log_message(**overrides: Any) -> bytes:
    body: dict[str, Any] = {
        "signature": SIGNATURE,
        "level": "warning",
        "message": "wifi lost",
        "uptime_ms": 123456,
        "timestamp": KIT_TS,
        "fw": "2026.12.4",
    }
    body.update(overrides)
    body = {k: v for k, v in body.items() if v is not None}
    return json.dumps({"log": body}).encode()


def pipeline() -> tuple[LogPipeline, Metrics]:
    metrics = Metrics()
    return LogPipeline("kit_log", ("2019-ETI-EMON-V01", "2026-MNEXT-EMON-V02"), metrics), metrics


class TestRecognition:
    @pytest.mark.parametrize(
        "raw", [b'{"log": {}}', b'  {"log":{}}', b'{ "log" : 1}', log_message()]
    )
    def test_log(self, raw: bytes) -> None:
        assert looks_like_log(raw)

    @pytest.mark.parametrize("raw", [b"1", b'{"datagram": {}}', b'{"x": {"log": 1}}', b""])
    def test_not_log(self, raw: bytes) -> None:
        assert not looks_like_log(raw)


class TestLogPipeline:
    def test_point(self) -> None:
        p, metrics = pipeline()
        (line,) = p.process(log_message(), RECEIVED)
        assert line.startswith(f"kit_log,level=warning,signature={SIGNATURE} ")
        assert 'message="wifi lost"' in line
        assert 'fw="2026.12.4"' in line
        assert "uptime_ms=123456i" in line
        assert line.endswith(f" {KIT_TS * 10**9}")
        assert metrics.total("log_rejected") == 0

    def test_receive_time_without_kit_timestamp(self) -> None:
        p, _ = pipeline()
        (line,) = p.process(log_message(timestamp=None), RECEIVED)
        assert line.endswith(f" {int(RECEIVED.timestamp()) * 10**9}")

    def test_same_second_stays_distinct(self) -> None:
        p, _ = pipeline()
        first = p.process(log_message(), RECEIVED)[0].rsplit(" ", 1)[1]
        second = p.process(log_message(), RECEIVED)[0].rsplit(" ", 1)[1]
        assert int(second) > int(first)

    def test_burst_keeps_counting_within_the_second(self) -> None:
        p, _ = pipeline()
        times = [int(p.process(log_message(), RECEIVED)[0].rsplit(" ", 1)[1]) for _ in range(1000)]
        assert times == sorted(set(times))
        assert times[-1] - times[0] == 999 * 1000

    def test_clock_jumping_back_is_not_pushed_forward(self) -> None:
        p, _ = pipeline()
        p.process(log_message(timestamp=KIT_TS), RECEIVED)
        (line,) = p.process(log_message(timestamp=KIT_TS - 3600), RECEIVED)
        assert line.endswith(f" {(KIT_TS - 3600) * 10**9}")

    @pytest.mark.parametrize(
        "raw",
        [
            b"\xff",
            b"[]",
            b'{"log": 1}',
            log_message(level="fatal"),
            log_message(message=7),
            log_message(message="x" * 2000),
            log_message(fw=None),
            log_message(uptime_ms=-1),
            log_message(uptime_ms=True),
            log_message(signature="2019-ETI-EMON-V01-A1B2C3-000000"),  # V01 kits do not log
            log_message(signature="nonsense"),
            log_message(message="x" * 3000),
        ],
    )
    def test_rejected_is_counted_not_raised(self, raw: bytes) -> None:
        p, metrics = pipeline()
        assert p.process(raw, RECEIVED) == []
        assert metrics.total("log_rejected") == 1
        assert metrics.total("rejected") == 0

    def test_prefix_must_be_configured(self) -> None:
        p = LogPipeline("kit_log", ("2019-ETI-EMON-V01",), Metrics())
        assert p.process(log_message(), RECEIVED) == []


class FakeClient:
    def __getattr__(self, name: str) -> Any:
        return lambda *a, **k: None


def message(payload_bytes: bytes) -> Any:
    return SimpleNamespace(payload=payload_bytes, qos=0, mid=0, dup=False)


def test_source_routes_by_shape(tmp_path: Path) -> None:
    meters: queue.Queue[Any] = queue.Queue(maxsize=2)
    logs: queue.Queue[Any] = queue.Queue(maxsize=2)
    drops: list[str] = []
    source = MqttSource(
        settings(tmp_path),
        meters,
        lambda: drops.append("meter"),
        logs,
        lambda: drops.append("log"),
    )
    source._on_message(None, None, message(b'{"datagram": {}}'))  # type: ignore[arg-type]
    for i in range(3):  # overflow the log queue only
        source._on_message(None, None, message(log_message(message=str(i))))  # type: ignore[arg-type]
    assert meters.qsize() == 1
    assert logs.qsize() == 2
    assert drops == ["log"]


def test_worker_writes_logs_and_leaves_meter_data_alone(tmp_path: Path) -> None:
    c = build(settings(tmp_path, HEALTH_FILE=""), writer=DryRunWriter())
    c.messages.put((payload(with_crc(DSMR50_LINES)), RECEIVED, None))
    c.messages.put((b"1", RECEIVED, None))
    c.logs.put((log_message(), RECEIVED, None))
    c.logs.put((b'{"log": {"level": "info"}}', RECEIVED, None))  # malformed
    worker = Worker(
        c.messages, c.pipeline, c.sink, c.summary, logs=c.logs, log_pipeline=c.log_pipeline
    )
    assert worker.drain() == 2
    c.sink.tick()
    line = SummaryReporter(c.metrics, c.spool).report()
    assert "messages=2 kits=1 points=2 rejected=1 written=3" in line
    assert "logs=2 log_rejected=1 log_dropped=0" in line
    assert (
        not (tmp_path / "logs" / "quarantine.jsonl").exists()
        or not (tmp_path / "logs" / "quarantine.jsonl").read_text().strip()
    )
