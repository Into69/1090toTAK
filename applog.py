"""
Logging: console, a rotating file (logs/1090toTAK.log) and the last lines in
memory for the web UI, plus helpers that turn errors into readable messages.
"""

import errno
import json
import logging
import logging.handlers
import os
import re
import socket
import sys
import threading
import time
import urllib.error
from collections import deque

LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
LOG_FILE = os.path.join(LOG_DIR, "1090toTAK.log")

_FILE_BYTES = 2_000_000
_FILE_BACKUPS = 4
_MEMORY_LINES = 2000

# API keys and webhook addresses can appear in URLs inside error messages
_SECRETS = [
    (re.compile(r"((?:appid|api_?key|key|token|password)=)[^&\s\"']+", re.I), r"\1***"),
    (re.compile(r"(/api/webhooks/)[^\s\"']+", re.I), r"\1***"),
]


def redact(text: str) -> str:
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class _MemoryHandler(logging.Handler):
    """Keeps the latest records for /api/logs."""

    def __init__(self):
        super().__init__()
        self.records: deque = deque(maxlen=_MEMORY_LINES)
        self.setFormatter(_RedactingFormatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.records.append({
                "time": record.created,
                "level": record.levelname,
                "levelno": record.levelno,
                "source": record.name,
                "message": self.format(record),
            })
        except Exception:
            self.handleError(record)


_memory = _MemoryHandler()


def recent(min_level: int = logging.INFO, limit: int = 300) -> list:
    """The latest log records of at least `min_level`, oldest first."""
    with _memory.lock:
        records = list(_memory.records)
    return [r for r in records if r["levelno"] >= min_level][-limit:]


def setup(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    root.setLevel(level)
    layout = "%(asctime)s %(levelname)-8s %(name)-20s %(message)s"

    console = logging.StreamHandler()
    console.setFormatter(_RedactingFormatter(layout, "%H:%M:%S"))
    root.addHandler(console)
    root.addHandler(_memory)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        file = logging.handlers.RotatingFileHandler(
            LOG_FILE, maxBytes=_FILE_BYTES, backupCount=_FILE_BACKUPS, encoding="utf-8")
        file.setFormatter(_RedactingFormatter(layout, "%Y-%m-%d %H:%M:%S"))
        root.addHandler(file)
    except OSError as e:
        root.warning("Cannot write the log file %s: %s", LOG_FILE, e)

    # Without these, a crashed thread or a crash at startup only reaches the terminal
    def log_crash(kind, value, trace):
        if issubclass(kind, KeyboardInterrupt):
            sys.__excepthook__(kind, value, trace)
        else:
            root.critical("Unexpected crash", exc_info=(kind, value, trace))

    def log_thread_crash(args):
        if args.exc_type is not SystemExit:
            root.error("Thread %s crashed", args.thread.name if args.thread else "?",
                       exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = log_crash
    threading.excepthook = log_thread_crash


def explain(exc: BaseException, where: str = "") -> str:
    """Say what a network error means. `where` is the address, e.g. "10.0.0.5:30005"."""
    at = f" at {where}" if where else ""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code} {exc.reason}{at}"
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
        return explain(exc.reason, where)
    if isinstance(exc, ConnectionRefusedError):
        return f"Connection refused{at}: nothing is listening there. Is the program running, and is the port right?"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return f"No answer{at}: check the address, the network and any firewall"
    if isinstance(exc, socket.gaierror):
        return f"Host name not found{at}: check the spelling or use an IP address"
    if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)) and exc.errno:
        return f"The other side dropped the connection{at}"
    if isinstance(exc, OSError) and exc.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH):
        return f"Host unreachable{at}: is it switched on and on the same network?"
    if isinstance(exc, json.JSONDecodeError):
        return f"The answer{at} is not valid JSON: is this the right port?"
    return str(exc) or type(exc).__name__


def explain_bind(exc: BaseException, port: int) -> str:
    """Say why a server could not open its port."""
    code = getattr(exc, "errno", None)
    if code == errno.EADDRINUSE:
        return (f"Port {port} is already used by another program "
                "(often readsb or dump1090 on this computer). Choose another port")
    if code == errno.EACCES:
        return f"Not allowed to open port {port} (reserved, or in use by another program). Choose another port, above 1023"
    if isinstance(exc, OverflowError):
        return f"{port} is not a valid port. Choose one from 1024 to 65535"
    return f"Port {port} could not be opened: {getattr(exc, 'strerror', None) or exc}"


def duration(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        return f"{s // 3600} h {s % 3600 // 60} min"
    return f"{s // 86400} d {s % 86400 // 3600} h"


class FailureLog:
    """
    Logs a failure that keeps repeating once, then a reminder at intervals, and
    once more when it is over, instead of filling the log with the same line.
    """

    _REMIND_S = 1800.0

    def __init__(self, log: logging.Logger, label: str):
        self._log = log
        self._label = label
        self._lock = threading.Lock()
        self._key = None
        self._since = 0.0
        self._logged = 0.0
        self._count = 0

    def fail(self, message: str, key: str = "") -> None:
        """`key` identifies the failure when `message` itself changes, e.g. holds a time."""
        key = key or message
        now = time.monotonic()
        with self._lock:
            if self._key is None:
                self._since, self._count = now, 0
            self._count += 1
            new = key != self._key
            if not new and now - self._logged < self._REMIND_S:
                return
            self._key, self._logged = key, now
            count, lasted = self._count, now - self._since
        if new:
            self._log.warning("%s: %s", self._label, message)
        else:
            self._log.warning("%s: still failing after %s (%d times): %s",
                              self._label, duration(lasted), count, message)

    def ok(self, message: str = "working again") -> None:
        if self._key is None:
            return
        with self._lock:
            if self._key is None:
                return
            self._key, lasted = None, time.monotonic() - self._since
        self._log.info("%s: %s after %s", self._label, message, duration(lasted))
