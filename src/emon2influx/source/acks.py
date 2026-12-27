"""Manual acknowledgement of QoS 1 messages (doc/persistent-session.md).

A message is acknowledged only when its data is safe. An acknowledgement that belongs to an
earlier connection is not sent: the broker delivers that message again.
"""

import threading
import time
from collections.abc import Callable

Ack = Callable[[], None]


class AckTracker:
    """Thread-safe: the MQTT thread registers, the sink thread acknowledges."""

    def __init__(
        self, send: Callable[[int, int], object], clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._send = send
        self._clock = clock
        self._lock = threading.Lock()
        self._connection = 0
        self._pending: dict[int, float] = {}  # message id → time received

    def received(self, mid: int, qos: int) -> Ack | None:
        if qos == 0:
            return None
        with self._lock:
            connection = self._connection
            self._pending[mid] = self._clock()

        def ack() -> None:
            with self._lock:
                if connection != self._connection:
                    return
                self._pending.pop(mid, None)
            self._send(mid, qos)

        return ack

    def connection_lost(self) -> None:
        with self._lock:
            self._connection += 1
            self._pending.clear()

    def unacked(self) -> int:
        with self._lock:
            return len(self._pending)

    def oldest_s(self) -> float:
        with self._lock:
            if not self._pending:
                return 0.0
            return self._clock() - min(self._pending.values())
