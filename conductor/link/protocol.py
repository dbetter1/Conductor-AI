"""Conductor Link wire protocol (plugin <-> app). The spec lives in docs/PROTOCOL.md.

Plain TCP on 127.0.0.1. Every frame: u32 length (of what follows), u8 type, payload.
All numbers little-endian. Strings: u16 byte length + UTF-8. The C++ side is plugin/Source/Protocol.h.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

VERSION = 1
DEFAULT_PORT = 47823

# plugin -> app
HELLO, TRACK, TRANSPORT, SEG_BEGIN, EVENTS, SEG_END, WRITE_STATUS, BYE, TEMPO = range(0x01, 0x0A)
# app -> plugin
SCHEDULE, CANCEL, REKEY, WELCOME, SET_THRU = range(0x81, 0x86)

# HELLO.role: how tracks are told apart
ROLE_SEND = 0      # a hub: hears tracks routed to it, one track per MIDI channel
ROLE_INLINE = 1    # sits in one track's MIDI path (Logic's MIDI FX slot): everything it hears is that track
# HELLO.face: which slot the build goes in. All of them are called "Conductor Link" in the DAW.
FACE_INSTRUMENT, FACE_MIDI_FX, FACE_EFFECT = 0, 1, 2
FACE_NAMES = {FACE_INSTRUMENT: "instrument", FACE_MIDI_FX: "MIDI FX", FACE_EFFECT: "effect"}
# SET_THRU.mode
THRU_OFF, THRU_ON, THRU_DEFAULT = 0, 1, 2

# TRANSPORT.flags
PLAYING, RECORDING, LOOPING, OFFLINE = 1, 2, 4, 8
# SEG_END.flags
LOSSY = 1
# SCHEDULE.flags
ONLY_WHILE_RECORDING = 1
# WRITE_STATUS.state
W_WAITING, W_WRITING, W_DONE, W_CANCELLED = range(4)

_EVENT = struct.Struct("<dBBB")     # ppq, status, data1, data2  (11 bytes)
_HEADER = struct.Struct("<IB")


@dataclass
class Hello:
    uid: int
    role: int
    sample_rate: float
    host: str
    plugin_version: str
    version: int = VERSION
    face: int = FACE_INSTRUMENT
    thru: bool = False         # whether MIDI reaching the plugin also leaves it


@dataclass
class TrackInfo:
    name: str | None
    color: int | None      # 0xAARRGGBB


@dataclass
class Transport:
    flags: int
    ppq: float
    bpm: float
    bar_start: float       # ppq of the downbeat of the bar the playhead is in
    numerator: int
    denominator: int
    loop_start: float
    loop_end: float
    seconds: float         # host project time at ppq

    @property
    def playing(self) -> bool:
        return bool(self.flags & PLAYING)

    @property
    def recording(self) -> bool:
        return bool(self.flags & RECORDING)

    @property
    def looping(self) -> bool:
        return bool(self.flags & LOOPING)


@dataclass
class Tempo:
    """A tempo change heard inside a segment. Hosts only report tempo per audio block, so the
    plugin places the change on the most musical grid point inside the block where it happened."""
    ppq: float
    bpm: float


@dataclass
class SegBegin:
    seg: int
    start: float


@dataclass
class Events:
    events: list[tuple[float, int, int, int]] = field(default_factory=list)   # (ppq, status, d1, d2)


@dataclass
class SegEnd:
    seg: int
    end: float
    flags: int = 0


@dataclass
class WriteStatus:
    schedule: int
    state: int
    last_ppq: float
    sent: int
    remaining: int


@dataclass
class Bye:
    pass


@dataclass
class Schedule:
    id: int
    flags: int
    start: float
    end: float
    events: list[tuple[float, int, int, int]]


@dataclass
class Cancel:
    id: int


@dataclass
class Rekey:
    uid: int


@dataclass
class Welcome:
    version: int = VERSION


@dataclass
class SetThru:
    mode: int                  # THRU_OFF, THRU_ON, or THRU_DEFAULT (where the plugin finds itself)


def lane_of(status: int, d1: int) -> tuple[int, int, int] | None:
    """The lane an event belongs to, as the plugin's LaneMask sees it: (channel 0-15, kind, number).
    Notes have no lane: they are never replaced by a schedule."""
    kind = status & 0xF0
    if kind == 0xB0:
        return (status & 0x0F, kind, d1)
    if kind in (0xE0, 0xD0, 0xC0, 0xA0):
        return (status & 0x0F, kind, 0)
    return None


def snap_change(after: float, at: float) -> float:
    """Where in (after, at] a change most likely sits: the coarsest grid point inside it.
    Bars and beats first, then down to 64th notes; `at` itself if nothing fits."""
    import math
    for grid in (4.0, 2.0, 1.0, 0.5, 0.25, 0.125, 0.0625):
        p = math.ceil((after + 1e-9) / grid) * grid
        if p <= at + 1e-9:
            return p
    return at


# ---------------------------------------------------------------- encoding
def _str(s: str) -> bytes:
    b = s.encode("utf-8")[:65535]
    return struct.pack("<H", len(b)) + b


def _frame(kind: int, payload: bytes) -> bytes:
    return _HEADER.pack(len(payload) + 1, kind) + payload


def _events(evts) -> bytes:
    return b"".join(_EVENT.pack(p, s, a, b) for p, s, a, b in evts)


def encode(msg) -> bytes:
    if isinstance(msg, Hello):
        return _frame(HELLO, struct.pack("<HQBd", msg.version, msg.uid, msg.role, msg.sample_rate)
                      + _str(msg.host) + _str(msg.plugin_version) + struct.pack("<BB", msg.face, msg.thru))
    if isinstance(msg, TrackInfo):
        return _frame(TRACK, struct.pack("<B", msg.name is not None) + _str(msg.name or "")
                      + struct.pack("<I", msg.color or 0))
    if isinstance(msg, Transport):
        return _frame(TRANSPORT, struct.pack("<BdddHHddd", msg.flags, msg.ppq, msg.bpm, msg.bar_start,
                                             msg.numerator, msg.denominator, msg.loop_start, msg.loop_end,
                                             msg.seconds))
    if isinstance(msg, Tempo):
        return _frame(TEMPO, struct.pack("<dd", msg.ppq, msg.bpm))
    if isinstance(msg, SegBegin):
        return _frame(SEG_BEGIN, struct.pack("<Id", msg.seg, msg.start))
    if isinstance(msg, Events):
        return _frame(EVENTS, struct.pack("<H", len(msg.events)) + _events(msg.events))
    if isinstance(msg, SegEnd):
        return _frame(SEG_END, struct.pack("<IdB", msg.seg, msg.end, msg.flags))
    if isinstance(msg, WriteStatus):
        return _frame(WRITE_STATUS, struct.pack("<IBdII", msg.schedule, msg.state, msg.last_ppq, msg.sent,
                                                msg.remaining))
    if isinstance(msg, Bye):
        return _frame(BYE, b"")
    if isinstance(msg, Schedule):
        return _frame(SCHEDULE, struct.pack("<IBddI", msg.id, msg.flags, msg.start, msg.end, len(msg.events))
                      + _events(msg.events))
    if isinstance(msg, Cancel):
        return _frame(CANCEL, struct.pack("<I", msg.id))
    if isinstance(msg, Rekey):
        return _frame(REKEY, struct.pack("<Q", msg.uid))
    if isinstance(msg, Welcome):
        return _frame(WELCOME, struct.pack("<H", msg.version))
    if isinstance(msg, SetThru):
        return _frame(SET_THRU, struct.pack("<B", msg.mode))
    raise TypeError(msg)


# ---------------------------------------------------------------- decoding
class Decoder:
    """Feed it bytes as they arrive; it yields whole messages."""

    MAX_FRAME = 64 << 20

    def __init__(self):
        self._buf = bytearray()

    def feed(self, data: bytes):
        self._buf += data
        while len(self._buf) >= 4:
            (length,) = struct.unpack_from("<I", self._buf)
            if length == 0 or length > self.MAX_FRAME:
                raise ValueError(f"bad frame length {length}")
            if len(self._buf) < 4 + length:
                return
            kind = self._buf[4]
            payload = bytes(self._buf[5:4 + length])
            del self._buf[:4 + length]
            msg = _decode(kind, payload)
            if msg is not None:
                yield msg


def _read_str(p: bytes, off: int) -> tuple[str, int]:
    (n,) = struct.unpack_from("<H", p, off)
    return p[off + 2:off + 2 + n].decode("utf-8", "replace"), off + 2 + n


def _read_events(p: bytes, off: int, count: int) -> list[tuple[float, int, int, int]]:
    return [_EVENT.unpack_from(p, off + i * _EVENT.size) for i in range(count)]


def _decode(kind: int, p: bytes):
    if kind == HELLO:
        version, uid, role, sr = struct.unpack_from("<HQBd", p)
        host, off = _read_str(p, 19)
        pv, off = _read_str(p, off)
        face, thru = struct.unpack_from("<BB", p, off) if len(p) >= off + 2 else (FACE_INSTRUMENT, 0)
        return Hello(uid, role, sr, host, pv, version, face, bool(thru))
    if kind == TRACK:
        has = p[0]
        name, off = _read_str(p, 1)
        (color,) = struct.unpack_from("<I", p, off)
        return TrackInfo(name if has else None, color or None)
    if kind == TRANSPORT:
        return Transport(*struct.unpack_from("<BdddHHddd", p))
    if kind == TEMPO:
        return Tempo(*struct.unpack_from("<dd", p))
    if kind == SEG_BEGIN:
        return SegBegin(*struct.unpack_from("<Id", p))
    if kind == EVENTS:
        (n,) = struct.unpack_from("<H", p)
        return Events(_read_events(p, 2, n))
    if kind == SEG_END:
        return SegEnd(*struct.unpack_from("<IdB", p))
    if kind == WRITE_STATUS:
        return WriteStatus(*struct.unpack_from("<IBdII", p))
    if kind == BYE:
        return Bye()
    if kind == SCHEDULE:
        sid, flags, start, end, n = struct.unpack_from("<IBddI", p)
        return Schedule(sid, flags, start, end, _read_events(p, 25, n))
    if kind == CANCEL:
        return Cancel(*struct.unpack_from("<I", p))
    if kind == REKEY:
        return Rekey(*struct.unpack_from("<Q", p))
    if kind == WELCOME:
        return Welcome(*struct.unpack_from("<H", p))
    if kind == SET_THRU:
        return SetThru(p[0])
    return None   # unknown frame types are skipped, so newer plugins can talk to older apps
