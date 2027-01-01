"""Logs problems that raise no error, such as a source that is connected but silent."""

import logging
import threading

from applog import FailureLog

log = logging.getLogger(__name__)

_CHECK_INTERVAL = 15.0


class HealthMonitor(threading.Thread):
    def __init__(self, receiver, gpsd):
        super().__init__(daemon=True, name="health-monitor")
        self._receiver = receiver
        self._gpsd = gpsd
        self._stop_event = threading.Event()
        self._failures: dict = {}

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        while not self._stop_event.wait(_CHECK_INTERVAL):
            try:
                self.check()
            except Exception:
                log.exception("Health check failed")

    def check(self) -> None:
        status = self._receiver.status()
        receivers = status.get("receivers") or {"": status}
        for name, s in receivers.items():
            self._report(f"Receiver {name}".strip(), s.get("stalled"), s.get("connected"))
        self._report("Location", self._gpsd.stalled, self._gpsd.connected)

    def _report(self, label: str, problem, connected) -> None:
        failure = self._failures.setdefault(label, FailureLog(log, label))
        if problem:
            failure.fail(problem, key="stalled")   # the text holds a running time
        elif connected:   # a lost connection is not a recovery; it is logged by its owner
            failure.ok("problem cleared")
