"""
TCP output servers — re-broadcast decoded aircraft data to connected clients.

SBSOutputServer : streams BaseStation/SBS MSG lines  (default port 30003)
AVROutputServer : streams raw AVR hex frames *HEX;\n (default port 30002)
BeastOutputServer : streams Beast binary frames      (default port 30005)

SBS format is always available (generated from the aircraft registry).
AVR format requires the active receiver to be an AVR/subprocess source;
frames are forwarded via AVRReceiver.frame_sink.
Beast works the same way via beast_sink, and also from a Beast source.
"""

import socket
import threading
import time
import logging
import queue
from datetime import datetime
from typing import Optional

from applog import FailureLog, duration, explain_bind

log = logging.getLogger(__name__)

# Seconds to wait on a blocked send before treating the client as dead.
_SEND_TIMEOUT = 5.0

# Seconds of no successful send before the watchdog forcibly disconnects a client.
# SBS broadcasts every second, so 30s means ~30 consecutive failed sends went
# undetected (shouldn't happen with _SEND_TIMEOUT, but guards AVR idle periods).
_IDLE_TIMEOUT = 30.0

# Watchdog check interval in seconds.
_WATCHDOG_INTERVAL = 10.0


class _ClientEntry:
    """Holds a connected client socket and associated metadata."""
    __slots__ = ("sock", "addr", "connected_at", "last_ok")

    def __init__(self, sock: socket.socket, addr: tuple):
        self.sock = sock
        self.addr = addr          # (host, port)
        self.connected_at = time.time()
        self.last_ok = time.time()

    def info(self) -> dict:
        now = time.time()
        return {
            "addr": f"{self.addr[0]}:{self.addr[1]}",
            "connected_for": int(now - self.connected_at),
            "idle": int(now - self.last_ok),
        }


# ---------------------------------------------------------------------------
# Base TCP output server
# ---------------------------------------------------------------------------

class _TCPOutputServer:
    """Accept TCP connections and broadcast text lines to all clients."""

    def __init__(self, name: str, port: int):
        self._name = name
        self._port = port
        self._clients: list[_ClientEntry] = []
        self._lock = threading.Lock()
        self._server_sock: Optional[socket.socket] = None
        self._stop_event = threading.Event()

    @property
    def port(self) -> int:
        return self._port

    @property
    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    @property
    def client_list(self) -> list:
        with self._lock:
            return [e.info() for e in self._clients]

    def start(self) -> None:
        self._stop_event.clear()
        self._server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server_sock.bind(("0.0.0.0", self._port))
        self._server_sock.listen(10)
        self._server_sock.settimeout(1.0)
        threading.Thread(
            target=self._accept_loop, daemon=True, name=f"{self._name}-accept"
        ).start()
        threading.Thread(
            target=self._watchdog_loop, daemon=True, name=f"{self._name}-watchdog"
        ).start()
        log.info("%s: listening on port %d", self._name, self._port)

    def stop(self) -> None:
        self._stop_event.set()
        if self._server_sock:
            try:
                self._server_sock.close()
            except Exception:
                pass
        with self._lock:
            for entry in list(self._clients):
                try:
                    entry.sock.close()
                except Exception:
                    pass
            self._clients.clear()
        log.info("%s: stopped", self._name)

    def broadcast(self, line: str) -> None:
        """Send one line to every connected client; drop dead connections."""
        self._send_all((line + "\r\n").encode("ascii", errors="ignore"))

    def _send_all(self, data: bytes) -> None:
        dead = []   # (client, why)
        with self._lock:
            clients = list(self._clients)
        # Send without the lock: a stuck client takes up to _SEND_TIMEOUT
        for entry in clients:
            try:
                entry.sock.sendall(data)
                entry.last_ok = time.time()
            except socket.timeout:
                dead.append((entry, f"did not read its data for {_SEND_TIMEOUT:.0f} s"))
            except Exception as e:
                dead.append((entry, getattr(e, "strerror", None) or str(e)))
        with self._lock:
            for entry, _ in dead:
                if entry in self._clients:   # the watchdog may have removed it
                    self._clients.remove(entry)
                try:
                    entry.sock.close()
                except Exception:
                    pass
        if self._stop_event.is_set():
            return
        for entry, why in dead:
            log.info("%s: client %s:%d disconnected after %s (%s)", self._name, *entry.addr[:2],
                     duration(time.time() - entry.connected_at), why)

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                client_sock, addr = self._server_sock.accept()
                client_sock.settimeout(_SEND_TIMEOUT)
                entry = _ClientEntry(client_sock, addr)
                with self._lock:
                    self._clients.append(entry)
                log.info("%s: client connected from %s:%d", self._name, addr[0], addr[1])
            except socket.timeout:
                continue
            except Exception:
                break

    def _watchdog_loop(self) -> None:
        """Periodically disconnect clients that have been idle too long."""
        while not self._stop_event.is_set():
            time.sleep(_WATCHDOG_INTERVAL)
            now = time.time()
            timed_out = []
            with self._lock:
                for entry in self._clients:
                    if now - entry.last_ok > _IDLE_TIMEOUT:
                        timed_out.append(entry)
                for entry in timed_out:
                    self._clients.remove(entry)
            for entry in timed_out:
                try:
                    entry.sock.close()
                except Exception:
                    pass
                log.info(
                    "%s: client %s:%d timed out (idle %.0fs), disconnected",
                    self._name, entry.addr[0], entry.addr[1],
                    now - entry.last_ok,
                )


# ---------------------------------------------------------------------------
# SBS / BaseStation output server
# ---------------------------------------------------------------------------

def _sbs_dt() -> str:
    now = datetime.now()
    d = now.strftime("%Y/%m/%d")
    t = now.strftime("%H:%M:%S.") + f"{now.microsecond // 1000:03d}"
    return f"{d},{t},{d},{t}"


class SBSOutputServer(_TCPOutputServer):
    """
    Streams BaseStation MSG lines generated from the aircraft registry.
    Broadcasts all aircraft state once per second.
    On new client connect, the current state is sent immediately.
    """

    def __init__(self, port: int, registry):
        super().__init__("SBS Output", port)
        self._registry = registry

    def start(self) -> None:
        super().start()
        threading.Thread(
            target=self._broadcast_loop, daemon=True, name="SBS-Output-bcast"
        ).start()

    def _accept_loop(self) -> None:
        """Override to send current state immediately on new connection."""
        while not self._stop_event.is_set():
            try:
                client_sock, addr = self._server_sock.accept()
                client_sock.settimeout(_SEND_TIMEOUT)
                entry = _ClientEntry(client_sock, addr)
                with self._lock:
                    self._clients.append(entry)
                log.info("%s: client connected from %s:%d", self._name, addr[0], addr[1])
                threading.Thread(
                    target=self._send_snapshot, args=(entry,),
                    daemon=True
                ).start()
            except socket.timeout:
                continue
            except Exception:
                break

    def _send_snapshot(self, entry: _ClientEntry) -> None:
        for ac in self._registry.get_all():
            for line in self._aircraft_lines(ac):
                try:
                    entry.sock.sendall((line + "\r\n").encode("ascii", errors="ignore"))
                    entry.last_ok = time.time()
                except Exception:
                    return

    def _broadcast_loop(self) -> None:
        while not self._stop_event.is_set():
            time.sleep(1.0)
            if self.client_count == 0:
                continue
            try:
                for ac in self._registry.get_all():
                    for line in self._aircraft_lines(ac):
                        self.broadcast(line)
                # Keep idle watchdog from firing during quiet periods (no aircraft).
                # The broadcast loop itself is proof the connection path is healthy.
                now = time.time()
                with self._lock:
                    for entry in self._clients:
                        if now - entry.last_ok > _IDLE_TIMEOUT / 2:
                            entry.last_ok = now
            except Exception as e:
                log.warning("%s: broadcast error: %s", self._name, e)

    def _aircraft_lines(self, ac) -> list:
        lines = []
        icao = ac.icao
        dt = _sbs_dt()
        gnd = "-1" if ac.on_ground else "0"

        if ac.callsign:
            lines.append(
                f"MSG,1,1,1,{icao},1,{dt},{ac.callsign},,,,,,,,,,,,{gnd}"
            )

        if ac.altitude is not None or ac.lat is not None:
            alt = ac.altitude if ac.altitude is not None else ""
            lat = f"{ac.lat:.6f}" if ac.lat is not None else ""
            lon = f"{ac.lon:.6f}" if ac.lon is not None else ""
            lines.append(
                f"MSG,3,1,1,{icao},1,{dt},,{alt},,,{lat},{lon},,,,,,{gnd}"
            )

        if any(v is not None for v in (ac.ground_speed, ac.track, ac.vertical_rate)):
            spd = ac.ground_speed if ac.ground_speed is not None else ""
            trk = f"{ac.track:.1f}" if ac.track is not None else ""
            vr  = ac.vertical_rate if ac.vertical_rate is not None else ""
            lines.append(
                f"MSG,4,1,1,{icao},1,{dt},,,{spd},{trk},,,{vr},,,,,{gnd}"
            )

        if ac.squawk:
            alt = ac.altitude if ac.altitude is not None else ""
            lines.append(
                f"MSG,6,1,1,{icao},1,{dt},,{alt},,,,,,{ac.squawk},,,,{gnd}"
            )

        return lines


# ---------------------------------------------------------------------------
# AVR Raw output server
# ---------------------------------------------------------------------------

class AVROutputServer(_TCPOutputServer):
    """
    Streams raw AVR-format frames: *<HEX>;\r\n
    Frames are pushed in real-time via push_frame() from the active receiver.
    """

    def __init__(self, port: int):
        super().__init__("AVR Output", port)

    def start(self) -> None:
        super().start()
        threading.Thread(
            target=self._keepalive_loop, daemon=True, name="AVR-Output-keepalive"
        ).start()

    def _keepalive_loop(self) -> None:
        """Touch last_ok periodically so idle watchdog doesn't fire during quiet skies."""
        while not self._stop_event.is_set():
            time.sleep(_WATCHDOG_INTERVAL)
            if self.client_count == 0:
                continue
            now = time.time()
            with self._lock:
                for entry in self._clients:
                    if now - entry.last_ok > _IDLE_TIMEOUT / 2:
                        entry.last_ok = now

    def push_frame(self, hex_msg: str) -> None:
        """Forward a validated ADS-B hex frame to all connected clients."""
        if self.client_count > 0:
            self.broadcast(f"*{hex_msg};")


# ---------------------------------------------------------------------------
# Beast binary output server
# ---------------------------------------------------------------------------

_BEAST_TYPE = {2: b"1", 7: b"2", 14: b"3"}   # Mode A/C, Mode S short, Mode S long
_NO_TIMESTAMP = bytes(6)

# An all-zero Mode A/C frame: what readsb sends as a heartbeat, ignored by clients.
_BEAST_HEARTBEAT = b"\x1a1" + bytes(9)


def encode_beast(data: bytes, timestamp: bytes = _NO_TIMESTAMP, signal: int = 0) -> bytes:
    """Build one Beast frame, or b"" if `data` is not the length of a known message."""
    kind = _BEAST_TYPE.get(len(data))
    if kind is None:
        return b""
    body = timestamp + bytes((signal,)) + data
    return b"\x1a" + kind + body.replace(b"\x1a", b"\x1a\x1a")


class BeastOutputServer(_TCPOutputServer):
    """
    Streams Beast binary frames, pushed in real time by the active receiver.

    Frames are queued and sent from a separate thread, so that a slow client
    cannot hold up the receiver.
    """

    _QUEUE_FRAMES = 20000   # several seconds of very busy traffic
    _HEARTBEAT_S = 10.0     # also finds clients that have gone away

    def __init__(self, port: int):
        super().__init__("Beast Output", port)
        self._queue: queue.Queue = queue.Queue(maxsize=self._QUEUE_FRAMES)
        self._overflow = FailureLog(log, self._name)

    def start(self) -> None:
        super().start()
        threading.Thread(
            target=self._send_loop, daemon=True, name="Beast-Output-send"
        ).start()

    def push_frame(self, data: bytes, timestamp: bytes = _NO_TIMESTAMP, signal: int = 0) -> None:
        """Queue one message. The timestamp stays zero ("none") if the source has none."""
        if self.client_count == 0:
            return
        frame = encode_beast(data, timestamp, signal)
        if frame:
            try:
                self._queue.put_nowait(frame)
            except queue.Full:
                # Drop frames, never block the receiver
                self._overflow.fail("a client reads too slowly, messages are being dropped")

    def push_frame_untimed(self, data: bytes, timestamp: bytes = _NO_TIMESTAMP, signal: int = 0) -> None:
        """For several receivers at once: their clocks differ, which would mislead MLAT."""
        self.push_frame(data, _NO_TIMESTAMP, signal)

    def _send_loop(self) -> None:
        last_sent = time.monotonic()
        while not self._stop_event.is_set():
            frames = []
            try:
                frames.append(self._queue.get(timeout=1.0))
                while len(frames) < 500:
                    frames.append(self._queue.get_nowait())
            except queue.Empty:
                pass
            if frames:
                self._send_all(b"".join(frames))
                if self._queue.empty():
                    self._overflow.ok("keeping up again")
                last_sent = time.monotonic()
            elif time.monotonic() - last_sent >= self._HEARTBEAT_S:
                self._send_all(_BEAST_HEARTBEAT)
                last_sent = time.monotonic()


# ---------------------------------------------------------------------------
# Server manager — lifecycle tied to config
# ---------------------------------------------------------------------------

class ServerManager:
    """Start/stop/restart output servers when configuration changes."""

    def __init__(self, config, registry, receiver=None):
        self._config = config
        self._registry = registry
        self._receiver = receiver
        self._sbs: Optional[SBSOutputServer] = None
        self._avr: Optional[AVROutputServer] = None
        self._beast: Optional[BeastOutputServer] = None
        self._errors: dict = {}   # server name -> why it could not start

    def _start(self, name: str, server: _TCPOutputServer):
        """Start a server. Returns None if its port is taken, so that the app keeps running."""
        self._errors.pop(name, None)
        try:
            server.start()
            return server
        except (OSError, OverflowError) as e:
            server.stop()
            self._errors[name] = explain_bind(e, server.port)
            log.error("%s output: %s", name.upper(), self._errors[name])
            return None

    def _active_receivers(self) -> list:
        """The running receivers, resolved through (Multi)ReceiverManager if needed."""
        many = getattr(self._receiver, "_receivers", None)
        if isinstance(many, dict):
            return list(many.values())
        active = getattr(self._receiver, "receiver", self._receiver)
        return [active] if active else []

    def _attach(self, attribute: str, sink) -> None:
        for receiver in self._active_receivers():
            if hasattr(receiver, attribute):
                setattr(receiver, attribute, sink)

    def apply(self) -> None:
        """Reconcile running servers with current config."""
        cfg = self._config.servers

        # --- SBS server ---
        if cfg.sbs_enabled:
            if self._sbs is None or self._sbs.port != cfg.sbs_port:
                if self._sbs:
                    self._sbs.stop()
                self._sbs = self._start("sbs", SBSOutputServer(cfg.sbs_port, self._registry))
        else:
            self._errors.pop("sbs", None)
            if self._sbs:
                self._sbs.stop()
                self._sbs = None

        # --- AVR server ---
        if cfg.avr_enabled:
            if self._avr is None or self._avr.port != cfg.avr_port:
                if self._avr:
                    self._avr.stop()
                self._avr = self._start("avr", AVROutputServer(cfg.avr_port))
        else:
            self._errors.pop("avr", None)
            if self._avr:
                self._avr.stop()
                self._avr = None
        self._attach("frame_sink", self._avr.push_frame if self._avr else None)

        # --- Beast server ---
        if cfg.beast_enabled:
            if self._beast is None or self._beast.port != cfg.beast_port:
                if self._beast:
                    self._beast.stop()
                self._beast = self._start("beast", BeastOutputServer(cfg.beast_port))
        else:
            self._errors.pop("beast", None)
            if self._beast:
                self._beast.stop()
                self._beast = None
        sink = None
        if self._beast:
            several = len(self._active_receivers()) > 1
            sink = self._beast.push_frame_untimed if several else self._beast.push_frame
        self._attach("beast_sink", sink)

    def errors(self) -> list:
        """Enabled outputs that could not start, and why."""
        names = {"sbs": "SBS", "avr": "AVR", "beast": "Beast"}
        return [f"{names[name]} output: {why}" for name, why in self._errors.items()]

    def stop(self) -> None:
        if self._sbs:
            self._sbs.stop()
        if self._avr:
            self._avr.stop()
        if self._beast:
            self._beast.stop()

    def status(self) -> dict:
        return {
            "sbs": {
                "enabled": self._sbs is not None,
                "port": self._config.servers.sbs_port,
                "clients": self._sbs.client_count if self._sbs else 0,
                "client_list": self._sbs.client_list if self._sbs else [],
                "error": self._errors.get("sbs"),
            },
            "avr": {
                "enabled": self._avr is not None,
                "port": self._config.servers.avr_port,
                "clients": self._avr.client_count if self._avr else 0,
                "client_list": self._avr.client_list if self._avr else [],
                "error": self._errors.get("avr"),
            },
            "beast": {
                "enabled": self._beast is not None,
                "port": self._config.servers.beast_port,
                "clients": self._beast.client_count if self._beast else 0,
                "client_list": self._beast.client_list if self._beast else [],
                "error": self._errors.get("beast"),
                # SBS and JSON sources deliver decoded data, not the messages themselves
                "source_ok": any(hasattr(r, "beast_sink") for r in self._active_receivers()),
            },
        }
