"""Kit event logs on the raw topic (doc/architecture.md §3.5): recognised by shape in the MQTT
thread, decoded here, written to their own measurement. Never touches the meter-data rejection
path (no quarantine, no `rejected` counter)."""

import json
import logging
import re
from datetime import UTC, datetime, timedelta

from influxdb_client.client.write.point import Point
from influxdb_client.domain.write_precision import WritePrecision

from .errors import RejectedMessage
from .metrics import Metrics
from .payload.emon_v2 import parse_timestamp
from .signature import Signature

log = logging.getLogger("emon2influx")

# Only kits that send these signatures publish logs.
LOG_PREFIXES = ("2026-MNEXT-EMON-V02",)
LEVELS = frozenset({"debug", "info", "warning", "error"})
MAX_PAYLOAD_BYTES = 2048
MAX_MESSAGE_CHARS = 1024
MAX_FW_CHARS = 32
_START = re.compile(rb'\s*\{\s*"log"\s*:')
# Points of one series closer than this are a burst; each is moved 1 µs after the previous one.
SAME_BURST_NS = 1_000_000_000
STEP_NS = 1000
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def looks_like_log(raw: bytes) -> bool:
    """Cheap check for the MQTT thread: the object starts with the key `log`."""
    return _START.match(raw, 0, 64) is not None


def _ns(moment: datetime) -> int:
    return (moment - _EPOCH) // timedelta(microseconds=1) * 1000


class LogRejected(Exception):
    """A log message that is dropped and counted; never reaches the meter-data error path."""


class LogPipeline:
    def __init__(self, measurement: str, prefixes: tuple[str, ...], metrics: Metrics) -> None:
        self.measurement = measurement
        self.prefixes = tuple(p for p in LOG_PREFIXES if p in prefixes)
        self.metrics = metrics
        # InfluxDB overwrites a point with the same series and time; keep them distinct.
        self._last_ns: dict[tuple[str, str], int] = {}

    def process(self, raw: bytes, received_at: datetime) -> list[str]:
        self.metrics.incr("logs")
        try:
            line = self._build(raw, received_at)
        except (LogRejected, RejectedMessage) as rejected:
            self.metrics.incr("log_rejected")
            log.debug("kit log rejected: %s", rejected)
            return []
        except Exception:  # a bug must never stop meter data
            self.metrics.incr("log_rejected")
            log.exception("kit log failed unexpectedly; dropped")
            return []
        return [line]

    def _build(self, raw: bytes, received_at: datetime) -> str:
        if len(raw) > MAX_PAYLOAD_BYTES:
            raise LogRejected("payload too large")
        try:
            body = json.loads(raw.decode("utf-8")).get("log")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            raise LogRejected("not a JSON object") from None
        if not isinstance(body, dict):
            raise LogRejected("log is not an object")
        signature = Signature.parse(body.get("signature"), self.prefixes)
        level = body.get("level")
        message = body.get("message")
        fw = body.get("fw")
        uptime = body.get("uptime_ms")
        if level not in LEVELS:
            raise LogRejected("unknown level")
        if not isinstance(message, str) or len(message) > MAX_MESSAGE_CHARS:
            raise LogRejected("message missing or too long")
        if not isinstance(fw, str) or len(fw) > MAX_FW_CHARS:
            raise LogRejected("fw missing or too long")
        if isinstance(uptime, bool) or not isinstance(uptime, int) or uptime < 0:
            raise LogRejected("uptime_ms invalid")
        measured_at, _ = parse_timestamp(body.get("timestamp"), received_at)
        when = _ns(measured_at or received_at)
        key = (signature.value, level)
        last = self._last_ns.get(key)
        # Only nudge within the same burst; a clock that jumped far back is taken as it is.
        if last is not None and last - SAME_BURST_NS < when <= last:
            when = last + STEP_NS
        self._last_ns[key] = when
        point = (
            Point(self.measurement)
            .tag("signature", signature.value)
            .tag("level", level)
            .field("message", message)
            .field("fw", fw)
            .field("uptime_ms", uptime)
            .time(when, WritePrecision.NS)
        )
        line: str = point.to_line_protocol()
        return line
