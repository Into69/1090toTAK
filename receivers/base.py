import threading
import time
import logging
from abc import ABC, abstractmethod

from applog import FailureLog, duration, explain
from aircraft.registry import AircraftRegistry
from config import AppConfig

log = logging.getLogger(__name__)


# Connected but silent for this long is reported as a problem. Quiet skies can
# also cause it, so the message says what to check rather than what is broken.
STALL_SECONDS = 300.0


class BaseReceiver(threading.Thread, ABC):
    def __init__(self, registry: AircraftRegistry, config: AppConfig):
        super().__init__(daemon=True, name=self.__class__.__name__)
        self.registry = registry
        self.config = config
        self._stop_event = threading.Event()
        self._reconnect_event = threading.Event()
        self._connected = False
        self._was_connected = False     # since the current attempt began
        self._last_activity = 0.0       # monotonic: connected, or last message
        self._heard_message = False     # since connecting
        self._message_count = 0
        self.connected = False
        self.error_count = 0
        self.last_error = ""

    @property
    def connected(self) -> bool:
        return self._connected

    @connected.setter
    def connected(self, value: bool) -> None:
        if value and not self._connected:
            self._last_activity = time.monotonic()
            self._heard_message = False
            self._was_connected = True
        self._connected = value

    @property
    def message_count(self) -> int:
        return self._message_count

    @message_count.setter
    def message_count(self, value: int) -> None:
        self._message_count = value
        self.mark_activity()

    def mark_activity(self) -> None:
        """Note that the source sent a message, even one that is not counted."""
        self._last_activity = time.monotonic()
        self._heard_message = True

    def target(self) -> str:
        """The address this receiver connects to, or "" if it has none."""
        return ""

    @property
    def stalled(self) -> str:
        """What to tell the user if the source is connected but silent, else ""."""
        if not self.connected:
            return ""
        silent = time.monotonic() - self._last_activity
        if silent < STALL_SECONDS:
            return ""
        what = (f"no messages for {duration(silent)}" if self._heard_message
                else f"no messages since connecting {duration(silent)} ago")
        target = self.target()
        if target:
            return (f"Connected to {target}, but {what}. If aircraft should be in range, the radio "
                    "behind it may have stopped: check its USB cable and restart readsb/dump1090")
        return f"The radio is running, but {what}. If aircraft should be in range, check the antenna and gain"

    def stop(self) -> None:
        self._stop_event.set()

    def stopped(self) -> bool:
        return self._stop_event.is_set()

    def reconnect(self) -> None:
        """Signal the receiver to drop its current connection and reconnect."""
        self._reconnect_event.set()

    @abstractmethod
    def run(self) -> None:
        pass

    def _reconnect_loop(self, connect_fn, label: str) -> None:
        delay = 1.0
        max_delay = 60.0
        attempt = 0
        failure = FailureLog(log, label)
        self._failure = failure
        while not self.stopped():
            self._reconnect_event.clear()
            try:
                # Log first attempt at INFO; subsequent retries at DEBUG
                if attempt == 0:
                    log.info("%s: connecting...", label)
                else:
                    log.debug("%s: reconnecting (attempt %d)...", label, attempt + 1)
                attempt += 1
                self._was_connected = False
                connect_fn()
                if not self.stopped() and not self._reconnect_event.is_set():
                    target = self.target()
                    raise ConnectionError(f"{target or label} closed the connection (did it stop or restart?)")
                attempt = 0  # reset on requested disconnect so next connect logs at INFO
                delay = 1.0
            except Exception as e:
                self.connected = False
                if self._was_connected:
                    delay = 1.0
                if not self.stopped() and not self._reconnect_event.is_set():
                    self.error_count += 1
                    self.last_error = explain(e, self.target())
                    failure.fail(self.last_error)
                    log.debug("%s: %r, retrying in %.0fs", label, e, delay)
                    self._stop_event.wait(delay)
                    delay = min(delay * 2, max_delay)
            # Config change requested an immediate reconnect — skip backoff
            if self._reconnect_event.is_set():
                self.connected = False
                delay = 1.0

    def _connection_ok(self) -> None:
        """Call once connected: clears the last error and logs the recovery."""
        self.connected = True
        self.last_error = ""
        failure = getattr(self, "_failure", None)
        if failure:
            failure.ok("connected again")

    def status(self) -> dict:
        stalled = self.stalled
        s = {
            "type": self.__class__.__name__,
            "source": self.config.receiver.type,
            "connected": self.connected,
            "messages": self.message_count,
            "errors": self.error_count,
            "last_error": self.last_error,
            "stalled": stalled,
            "problem": stalled or ("" if self.connected else self.last_error),
        }
        target = self.target()
        if target:
            s["url"] = f"tcp://{target}"
        return s
