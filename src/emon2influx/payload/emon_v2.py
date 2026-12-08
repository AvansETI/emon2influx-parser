"""V02 kits: V01's shape plus `datagram.timestamp`, Unix seconds (UTC) from the kit's NTP clock."""

from datetime import UTC, datetime, timedelta

from ..errors import Category, RejectedMessage
from .base import Payload, PayloadDecoder

MAX_AHEAD = timedelta(minutes=5)
# Generous: QoS 1 messages are redelivered after an outage.
MAX_AGE = timedelta(days=30)


class EmonV2Decoder(PayloadDecoder):
    name = "emon-v2"

    def matches(self, message: object) -> bool:
        return isinstance(message, dict) and isinstance(message.get("datagram"), dict)

    def decode(self, message: object, received_at: datetime) -> Payload:
        assert isinstance(message, dict)
        datagram = message["datagram"]
        p1 = datagram.get("p1")
        signature = datagram.get("signature")
        if not isinstance(p1, str) or not p1:
            raise RejectedMessage(Category.PAYLOAD_SHAPE, "datagram.p1 missing or not a string")
        if not isinstance(signature, str):
            raise RejectedMessage(Category.SIGNATURE, "datagram.signature missing")
        # s0 and s1 (pulse inputs) are not stored.
        measured_at, state = parse_timestamp(datagram.get("timestamp", None), received_at)
        return Payload(signature, p1, received_at, measured_at, state)


def parse_timestamp(value: object, received_at: datetime) -> tuple[datetime | None, str]:
    if value is None:
        return None, "missing"
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None, "invalid"
    try:
        measured_at = datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None, "implausible"
    if measured_at - received_at > MAX_AHEAD or received_at - measured_at > MAX_AGE:
        return None, "implausible"
    return measured_at, "ok"
