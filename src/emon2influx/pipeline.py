"""One MQTT message → line-protocol lines, with every problem reported (§6, §8)."""

import traceback
from datetime import datetime

from .diagnostics import ErrorEvent, ErrorReporter
from .errors import Category, RejectedMessage
from .metrics import Metrics
from .payload.registry import DecoderRegistry
from .points import PointBuilder
from .telegram.parser import TelegramParser


class Pipeline:
    def __init__(
        self,
        decoders: DecoderRegistry,
        parser: TelegramParser,
        builder: PointBuilder,
        reporter: ErrorReporter,
        metrics: Metrics,
    ) -> None:
        self.decoders = decoders
        self.parser = parser
        self.builder = builder
        self.reporter = reporter
        self.metrics = metrics

    def process(self, raw: bytes, received_at: datetime) -> list[str]:
        self.metrics.incr("messages")
        try:
            return self._process(raw, received_at)
        except Exception as error:  # a bug after parsing: a redelivery would hit it again
            self.metrics.incr("rejected")
            event = ErrorEvent(
                Category.INTERNAL,
                f"{type(error).__name__}: {error}",
                traceback=traceback.format_exc(),
            )
            self.reporter.report(event, raw=raw, quarantine=True)
            return []

    def _process(self, raw: bytes, received_at: datetime) -> list[str]:
        signature = None
        try:
            payload, signature = self.decoders.decode(raw, received_at)
            at = payload.measured_at or received_at
            reading = self.parser.parse(payload.p1, at)
        except RejectedMessage as rejected:
            self.metrics.incr("rejected")
            event = ErrorEvent(
                rejected.category,
                rejected.message,
                signature=signature.value if signature else None,
                line=rejected.line,
            )
            # The bare `1` and similar messages are expected noise.
            self.reporter.report(
                event, raw=raw, quarantine=rejected.category != Category.PAYLOAD_SHAPE
            )
            return []
        except Exception as error:  # a bug or an unexpected shape must not stop all kits
            self.metrics.incr("rejected")
            event = ErrorEvent(
                Category.INTERNAL,
                f"{type(error).__name__}: {error}",
                signature=signature.value if signature else None,
                traceback=traceback.format_exc(),
            )
            self.reporter.report(event, raw=raw, quarantine=True)
            return []

        self.metrics.kit(signature.value)
        if payload.timestamp_state in ("missing", "invalid", "implausible"):
            self.metrics.incr("untimed")
        if payload.timestamp_state in ("invalid", "implausible"):
            event = ErrorEvent(
                Category.TIMESTAMP,
                f"kit timestamp {payload.timestamp_state}; receive time used",
                signature=signature.value,
            )
            self.reporter.report(event, written=True)
        for issue in reading.issues:
            event = ErrorEvent(
                Category(issue.category),
                issue.message,
                signature=signature.value,
                meter=reading.manufacturer,
                version=reading.version,
                line=issue.line,
            )
            self.reporter.report(event, written=True)
        self.metrics.unknown_codes(reading.unknown_codes)
        lines = self.builder.build(signature, reading)
        self.metrics.incr("points", len(lines))
        return lines
