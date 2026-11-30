"""App side of Conductor Link: accepts plugin instances and turns their streams into heard passes.

Each plugin instance is one TCP connection. The server only does protocol and bookkeeping;
what to do with a finished pass (naming tracks, merging into the session) is the sink's job,
so the same server runs inside the app, in tests, and in tools.
"""
from __future__ import annotations

import random
import socket
import threading
from typing import Protocol as _Protocol

from ..hearing import Pass
from . import protocol as P


def track_id(uid: int, role: int, channel: int) -> str:
    """Stable id for one source track. Inline instances are one track whatever the channel."""
    return f"{uid:016x}" if role == P.ROLE_INLINE else f"{uid:016x}:{channel}"


class Sink(_Protocol):
    def link_connected(self, conn: "LinkConnection") -> None: ...
    def link_track_info(self, conn: "LinkConnection") -> None: ...
    def link_transport(self, conn: "LinkConnection", t: P.Transport) -> None: ...
    def link_pass(self, conn: "LinkConnection", heard: Pass, end: float) -> None: ...
    def link_live(self, conn: "LinkConnection", events: list[tuple[float, int, int, int]]) -> None: ...
    def link_heard_events(self, conn: "LinkConnection", events: list[tuple[float, int, int, int]]) -> None: ...
    def link_write_status(self, conn: "LinkConnection", status: P.WriteStatus) -> None: ...
    def link_disconnected(self, conn: "LinkConnection") -> None: ...


class LinkConnection:
    def __init__(self, server: "LinkServer", sock: socket.socket):
        self.server = server
        self.sock = sock
        self.uid = 0
        self.role = P.ROLE_SEND
        self.face = P.FACE_INSTRUMENT
        self.thru = False                      # whether MIDI reaching the plugin also leaves it
        self._thru_default = False
        self.host = ""
        self.plugin_version = ""
        self.sample_rate = 0.0
        self.track_name: str | None = None
        self.track_color: int | None = None
        self.transport: P.Transport | None = None
        self.channels: set[int] = set()        # channels this instance has carried
        self.heard: Pass | None = None
        self._send_lock = threading.Lock()
        self.alive = True

    @property
    def key(self) -> str:
        return f"{self.uid:016x}"

    def track_id(self, channel: int) -> str:
        return track_id(self.uid, self.role, channel)

    def known_tracks(self) -> list[str]:
        if self.role == P.ROLE_INLINE:
            return [self.key]
        return [self.track_id(ch) for ch in sorted(self.channels)]

    def set_thru(self, on: bool | None) -> None:
        """Override where the plugin sends the MIDI it hears (None: back to its own default)."""
        self.send(P.SetThru(P.THRU_DEFAULT if on is None else P.THRU_ON if on else P.THRU_OFF))
        if on is not None:
            self.thru = on
        else:
            self.thru = self._thru_default

    def describe(self) -> str:
        where = f" on {self.track_name}" if self.track_name else ""
        return (f"Conductor Link ({P.FACE_NAMES.get(self.face, '?')}){where} in {self.host or 'a host'}, "
                f"thru {'on' if self.thru else 'off'}")

    def send(self, msg) -> None:
        data = P.encode(msg)
        with self._send_lock:
            try:
                self.sock.sendall(data)
            except OSError:
                self.alive = False

    # ------------------------------------------------------------ protocol
    def handle(self, msg) -> None:
        sink = self.server.sink
        if isinstance(msg, P.Hello):
            self.uid, self.role, self.sample_rate = msg.uid, msg.role, msg.sample_rate
            self.host, self.plugin_version = msg.host, msg.plugin_version
            self.face, self.thru = msg.face, msg.thru
            self._thru_default = msg.thru
            if self.server.claim(self) is False:
                # same id as a live instance: a duplicated track copied the plugin state
                self.uid = random.getrandbits(63) | 1
                self.send(P.Rekey(self.uid))
                self.server.claim(self)
            self.send(P.Welcome())
            sink.link_connected(self)
        elif isinstance(msg, P.TrackInfo):
            self.track_name, self.track_color = msg.name, msg.color
            sink.link_track_info(self)
        elif isinstance(msg, P.Transport):
            self.transport = msg
            if self.heard is not None:
                self.heard.meter(msg.bar_start, msg.numerator, msg.denominator)
            sink.link_transport(self, msg)
        elif isinstance(msg, P.Tempo):
            if self.heard is not None:
                self.heard.tempo(msg.ppq, msg.bpm)
        elif isinstance(msg, P.SegBegin):
            rec = bool(self.transport and self.transport.recording)
            self.heard = Pass(msg.start, recording=rec)
            if self.transport:
                t = self.transport
                self.heard.tempo(msg.start, t.bpm)
                self.heard.meter(t.bar_start, t.numerator, t.denominator)
        elif isinstance(msg, P.Events):
            if self.heard is None:
                sink.link_live(self, msg.events)
                return
            for ppq, status, d1, d2 in msg.events:
                if status < 0x80 or status >= 0xF0:
                    continue
                ch = (status & 0x0F) + 1
                self.channels.add(ch)
                self.heard.midi(self.track_id(ch), ppq, status, d1, d2)
            sink.link_heard_events(self, msg.events)
        elif isinstance(msg, P.SegEnd):
            heard, self.heard = self.heard, None
            if heard is not None:
                heard.lossy = bool(msg.flags & P.LOSSY)
                sink.link_pass(self, heard, msg.end)
        elif isinstance(msg, P.WriteStatus):
            sink.link_write_status(self, msg)
        elif isinstance(msg, P.Bye):
            self.alive = False

    def run(self) -> None:
        dec = P.Decoder()
        try:
            while self.alive:
                data = self.sock.recv(1 << 16)
                if not data:
                    break
                for msg in dec.feed(data):
                    self.handle(msg)
        except (OSError, ValueError):
            pass
        finally:
            self.alive = False
            try:
                self.sock.close()
            except OSError:
                pass
            self.server.release(self)
            self.heard = None             # a pass cut off by a disconnect is not trustworthy
            self.server.sink.link_disconnected(self)


class LinkServer:
    def __init__(self, sink: Sink, port: int = P.DEFAULT_PORT, host: str = "127.0.0.1"):
        self.sink = sink
        self.host = host
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, port))
        self._sock.listen(64)
        self.port = self._sock.getsockname()[1]
        self.connections: dict[int, LinkConnection] = {}
        self._lock = threading.Lock()
        self._running = False

    def claim(self, conn: LinkConnection) -> bool:
        with self._lock:
            other = self.connections.get(conn.uid)
            if other is not None and other is not conn and other.alive:
                return False
            self.connections[conn.uid] = conn
            return True

    def release(self, conn: LinkConnection) -> None:
        with self._lock:
            if self.connections.get(conn.uid) is conn:
                del self.connections[conn.uid]

    def connection_for(self, track_id: str) -> LinkConnection | None:
        uid = int(track_id.split(":")[0], 16)
        with self._lock:
            return self.connections.get(uid)

    def start(self) -> "LinkServer":
        self._running = True
        threading.Thread(target=self._accept, name="link-accept", daemon=True).start()
        return self

    def stop(self) -> None:
        self._running = False
        try:
            self._sock.close()
        except OSError:
            pass
        for c in list(self.connections.values()):
            try:
                c.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _accept(self) -> None:
        while self._running:
            try:
                sock, _ = self._sock.accept()
            except OSError:
                return
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn = LinkConnection(self, sock)
            threading.Thread(target=conn.run, name="link-conn", daemon=True).start()
