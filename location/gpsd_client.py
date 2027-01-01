"""
Minimal gpsd client — connects to gpsd over TCP, watches for TPV reports,
and updates config.location.lat / config.location.lon in place.

Protocol: gpsd JSON over TCP (port 2947).
Sends ?WATCH={"enable":true,"json":true} then reads newline-delimited JSON.
Only TPV reports with mode >= 2 (2-D fix) are used.
"""

import json
import logging
import socket
import threading
import time

from applog import FailureLog, duration, explain

log = logging.getLogger(__name__)

_WATCH_CMD = b'?WATCH={"enable":true,"json":true};\n'
_NO_FIX_SECONDS = 120  # connected without a position for this long is a problem
_RECONNECT_DELAY = 10  # seconds between reconnect attempts


class GpsdClient(threading.Thread):
    def __init__(self, config):
        super().__init__(daemon=True, name="gpsd-client")
        self.config = config
        self._stop_event = threading.Event()
        self._failure = FailureLog(log, "gpsd")
        self.connected = False
        self._last_fix = 0.0      # monotonic: connected, or last position
        self.last_error = ""

    @property
    def stalled(self) -> str:
        """What to tell the user if gpsd is connected but sends no position, else ""."""
        silent = time.monotonic() - self._last_fix
        if not self.connected or silent < _NO_FIX_SECONDS:
            return ""
        return (f"gpsd is connected but has sent no position for {duration(silent)}. "
                "Check that the GPS is plugged in and can see the sky")

    @property
    def problem(self) -> str:
        return self.stalled or self.last_error

    def stop(self):
        self._stop_event.set()

    def run(self):
        while not self._stop_event.is_set():
            if self.config.location.mode != "gpsd":
                self.last_error = ""
                time.sleep(2)
                continue
            try:
                self._connect()
            except Exception as e:
                where = f"{self.config.location.gpsd_host}:{self.config.location.gpsd_port}"
                self.last_error = f"gpsd: {explain(e, where)}"
                self._failure.fail(explain(e, where))
            finally:
                self.connected = False
            if not self._stop_event.is_set():
                time.sleep(_RECONNECT_DELAY)

    def _connect(self):
        host = self.config.location.gpsd_host
        port = self.config.location.gpsd_port
        log.debug("gpsd: connecting to %s:%d", host, port)
        with socket.create_connection((host, port), timeout=10) as sock:
            sock.settimeout(30)
            sock.sendall(_WATCH_CMD)
            log.info("gpsd: connected to %s:%d", host, port)
            self._last_fix = time.monotonic()
            self.connected = True
            self.last_error = ""
            self._failure.ok("connected again")
            buf = b""
            while not self._stop_event.is_set():
                if self.config.location.mode != "gpsd":
                    break
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    raise ConnectionError(f"{host}:{port} closed the connection (did gpsd stop or restart?)")
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    self._handle(line.decode("utf-8", errors="ignore").strip())

    def _handle(self, line: str):
        if not line:
            return
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return
        if msg.get("class") != "TPV":
            return
        mode = msg.get("mode", 0)
        if mode < 2:
            return
        lat = msg.get("lat")
        lon = msg.get("lon")
        if lat is not None and lon is not None:
            self._last_fix = time.monotonic()
            self.config.location.lat = float(lat)
            self.config.location.lon = float(lon)
            log.debug("gpsd: fix %.6f, %.6f (mode %d)", lat, lon, mode)
