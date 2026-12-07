import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from emon2influx.errors import Category, RejectedMessage
from emon2influx.payload.base import Payload
from emon2influx.payload.emon_v2 import EmonV2Decoder
from emon2influx.payload.registry import DecoderRegistry
from emon2influx.pipeline import Pipeline

from .telegrams import DSMR50_LINES, SIGNATURE, with_crc
from .test_pipeline import RECEIVED
from .test_pipeline import make as make_pipeline
from .test_sink import make as make_sink

SIGNATURE_V2 = "2026-MNEXT-EMON-V02-A1B2C3-000000"
PREFIXES = ("2019-ETI-EMON-V01", "2026-MNEXT-EMON-V02")
RECEIVED_TS = int(RECEIVED.timestamp())
KIT_TS = RECEIVED_TS - 600  # redelivered ten minutes late


def message(p1: str = "/X", signature: str = SIGNATURE_V2, **extra: object) -> bytes:
    datagram = {"signature": signature, "p1": p1, **extra}
    return json.dumps({"datagram": datagram}).encode()


class TestDecoder:
    decoder = EmonV2Decoder()

    def decode(self, **extra: object) -> Payload:
        datagram = {"signature": SIGNATURE_V2, "p1": "/X", **extra}
        return self.decoder.decode({"datagram": datagram}, RECEIVED)

    def test_ok(self) -> None:
        payload = self.decode(timestamp=KIT_TS)
        assert payload.timestamp_state == "ok"
        assert payload.measured_at == datetime.fromtimestamp(KIT_TS, UTC)
        assert payload.received_at == RECEIVED

    def test_missing(self) -> None:
        payload = self.decode()
        assert (payload.timestamp_state, payload.measured_at) == ("missing", None)

    @pytest.mark.parametrize("value", [1.5e9, float(KIT_TS), "1794848430", True, 0, -5])
    def test_invalid(self, value: object) -> None:
        payload = self.decode(timestamp=value)
        assert (payload.timestamp_state, payload.measured_at) == ("invalid", None)

    @pytest.mark.parametrize("value", [RECEIVED_TS + 301, RECEIVED_TS - 31 * 86400, 10**15, 10**30])
    def test_implausible(self, value: int) -> None:
        payload = self.decode(timestamp=value)
        assert (payload.timestamp_state, payload.measured_at) == ("implausible", None)

    def test_limits_are_inclusive(self) -> None:
        assert self.decode(timestamp=RECEIVED_TS + 300).timestamp_state == "ok"
        assert self.decode(timestamp=RECEIVED_TS - 30 * 86400).timestamp_state == "ok"


class TestRegistry:
    registry = DecoderRegistry(PREFIXES)

    def test_selects_by_prefix(self) -> None:
        v2, signature = self.registry.decode(message(timestamp=KIT_TS), RECEIVED)
        assert signature.prefix == "2026-MNEXT-EMON-V02"
        assert v2.timestamp_state == "ok"
        v1, signature = self.registry.decode(message(signature=SIGNATURE), RECEIVED)
        assert signature.prefix == "2019-ETI-EMON-V01"
        assert v1.timestamp_state == "n/a"

    def test_v1_ignores_the_timestamp(self) -> None:
        payload, _ = self.registry.decode(message(signature=SIGNATURE, timestamp=KIT_TS), RECEIVED)
        assert (payload.measured_at, payload.timestamp_state) == (None, "n/a")

    @pytest.mark.parametrize(
        ("swapped", "signature"),
        [
            (("2019-ETI-EMON-V01",), SIGNATURE_V2),
            (("2026-MNEXT-EMON-V02",), SIGNATURE),
        ],
    )
    def test_other_generation_is_not_accepted(
        self, swapped: tuple[str, ...], signature: str
    ) -> None:
        with pytest.raises(RejectedMessage) as error:
            DecoderRegistry(swapped).decode(message(signature=signature), RECEIVED)
        assert error.value.category == Category.SIGNATURE

    def test_prefix_without_decoder_is_unsupported(self) -> None:
        registry = DecoderRegistry((*PREFIXES, "2027-XX-EMON-V03"))
        raw = message(signature="2027-XX-EMON-V03-A1B2C3-000000")
        with pytest.raises(RejectedMessage) as error:
            registry.decode(raw, RECEIVED)
        assert error.value.category == Category.PAYLOAD_UNSUPPORTED


class TestPipeline:
    def make(self, tmp_path: Path) -> Pipeline:
        pipeline, _ = make_pipeline(tmp_path)
        pipeline.decoders = DecoderRegistry(PREFIXES)
        return pipeline

    def test_electricity_uses_the_kit_time(self, tmp_path: Path) -> None:
        pipeline = self.make(tmp_path)
        lines = pipeline.process(message(with_crc(DSMR50_LINES), timestamp=KIT_TS), RECEIVED)
        assert lines[0].startswith(f"dsmr,signature={SIGNATURE_V2} ")
        assert lines[0].endswith(f" {KIT_TS}000000000")
        assert pipeline.metrics.snapshot().counters["untimed"] == 0

    def test_mbus_keeps_its_own_capture_time(self, tmp_path: Path) -> None:
        pipeline = self.make(tmp_path)
        electricity, gas = pipeline.process(
            message(with_crc(DSMR50_LINES), timestamp=KIT_TS), RECEIVED
        )
        assert electricity.endswith(f" {KIT_TS}000000000")
        assert gas.endswith(" 1794849000000000000")  # 18:10:00W from the telegram

    def test_missing_timestamp_uses_receive_time(self, tmp_path: Path) -> None:
        pipeline = self.make(tmp_path)
        lines = pipeline.process(message(with_crc(DSMR50_LINES)), RECEIVED)
        assert lines[0].endswith(f" {RECEIVED_TS}000000000")
        snap = pipeline.metrics.snapshot()
        assert snap.counters["untimed"] == 1
        assert snap.errors == {}

    @pytest.mark.parametrize("value", ["soon", 1.5, RECEIVED_TS + 3600, RECEIVED_TS - 90 * 86400])
    def test_bad_timestamp_uses_receive_time_and_is_reported(
        self, tmp_path: Path, value: object
    ) -> None:
        pipeline = self.make(tmp_path)
        lines = pipeline.process(message(with_crc(DSMR50_LINES), timestamp=value), RECEIVED)
        assert len(lines) == 2
        assert lines[0].endswith(f" {RECEIVED_TS}000000000")
        snap = pipeline.metrics.snapshot()
        assert snap.counters["untimed"] == 1
        assert snap.errors == {"timestamp": 1}

    def test_v1_is_not_untimed(self, tmp_path: Path) -> None:
        pipeline = self.make(tmp_path)
        lines = pipeline.process(message(with_crc(DSMR50_LINES), signature=SIGNATURE), RECEIVED)
        assert lines[0].endswith(f" {RECEIVED_TS}000000000")
        assert pipeline.metrics.snapshot().counters["untimed"] == 0

    def test_redelivery_gives_identical_lines_also_via_the_spool(self, tmp_path: Path) -> None:
        pipeline = self.make(tmp_path)
        raw = message(with_crc(DSMR50_LINES), timestamp=KIT_TS)
        first = pipeline.process(raw, RECEIVED)
        second = pipeline.process(raw, datetime.fromtimestamp(RECEIVED_TS + 120, UTC))
        assert first == second

        sink, influx, clock = make_sink(tmp_path / "sink")
        influx.up = False
        sink.add(first)
        sink.tick()
        sink.add(second)
        sink.tick()
        influx.up = True
        clock.now = 1000
        sink.tick()
        # Replayed twice, but series and timestamp are identical, so InfluxDB keeps one point each.
        assert len(influx.accepted) == 4
        assert len(set(influx.accepted)) == 2
