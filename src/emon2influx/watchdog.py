"""systemd watchdog: `WATCHDOG=1` to `$NOTIFY_SOCKET` (doc/crash-resilience.md §2.3).

No dependency on a systemd library; a no-op when the service is not started by systemd.
"""

import logging
import os
import socket
import time
from collections.abc import Callable

log = logging.getLogger("emon2influx")

WATCHDOG_EVERY_S = 30.0


class SystemdNotifier:
    def __init__(self, address: str | None = None) -> None:
        self.address = address if address is not None else os.environ.get("NOTIFY_SOCKET")

    def watchdog(self) -> None:
        if not self.address:
            return
        # A leading '@' is the abstract namespace: the first byte is NUL.
        target = "\0" + self.address[1:] if self.address.startswith("@") else self.address
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.sendto(b"WATCHDOG=1", target)
        except OSError as error:
            log.warning("cannot notify systemd watchdog: %s", error)


class Watchdog:
    def __init__(
        self,
        notifier: SystemdNotifier | None = None,
        *,
        every_s: float = WATCHDOG_EVERY_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.notifier = notifier or SystemdNotifier()
        self.every_s = every_s
        self.clock = clock
        self._last: float | None = None

    def maybe_ping(self) -> None:
        if self._last is None or self.clock() - self._last >= self.every_s:
            self._last = self.clock()
            self.notifier.watchdog()
