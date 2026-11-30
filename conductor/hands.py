"""The hands: the app's side of the Cubase MIDI Remote script (cubase/ in this repo).

What the hands know best, and nothing else can tell us:
  * the DAW's track list: every track's name, order, record-arm, mute, solo, selection and meter
  * the DAW's own position labels (bars+beats, timecode), which pin bar numbers and SMPTE offsets
And what only they can do: arm and disarm tracks, punch in/out, set locators, run the transport.

MIDI Remote scripts can only talk over MIDI ports, so the app creates a virtual port pair named
"Conductor Hands" (no IAC setup) and the two sides exchange small SysEx messages:

    F0 7D 43 4E <command> <payload...> F7       (7D = non-commercial ID, 43 4E = "CN")

Text travels as UTF-8 split into nibbles (two 7-bit bytes per byte). Numbers up to 16383 are two
7-bit bytes, high first. Locating to an exact position uses standard MMC, which Cubase accepts
when the same port is enabled as its MMC input.
"""
from __future__ import annotations

import re
import sys
import threading
from dataclasses import dataclass, field
from typing import Callable

import mido

HEADER = [0x7D, 0x43, 0x4E]
PORT_NAME = "Conductor Hands"
SCRIPT_VERSION = 1

# Cubase -> app
H_HELLO, H_TRACK, H_STATE, H_TRANSPORT, H_TIME, H_METER, H_BANK, H_SELECTED = range(0x01, 0x09)
# app -> Cubase
C_ARM, C_TRANSPORT, C_BANK, C_REFRESH = range(0x41, 0x45)

# track state bits
ARMED, MUTED, SOLOED, SELECTED, MONITOR = 1, 2, 4, 8, 16
# transport bits
T_PLAYING, T_RECORDING, T_CYCLE, T_PUNCH_IN, T_PUNCH_OUT = 1, 2, 4, 8, 16
# transport commands
(CMD_START, CMD_STOP, CMD_RECORD, CMD_CYCLE_ON, CMD_CYCLE_OFF, CMD_PUNCH_IN_ON, CMD_PUNCH_IN_OFF,
 CMD_PUNCH_OUT_ON, CMD_PUNCH_OUT_OFF, CMD_LEFT_LOCATOR_HERE, CMD_RIGHT_LOCATOR_HERE,
 CMD_TO_LEFT_LOCATOR) = range(1, 13)


def u14(n: int) -> list[int]:
    return [(n >> 7) & 0x7F, n & 0x7F]


def read_u14(b: list[int], i: int) -> int:
    return (b[i] << 7) | b[i + 1]


def text(s: str) -> list[int]:
    out = []
    for byte in s.encode("utf-8")[:255]:
        out += [byte >> 4, byte & 0x0F]
    return out


def read_text(b: list[int], i: int) -> str:
    raw = bytes((b[k] << 4) | b[k + 1] for k in range(i, len(b) - 1, 2))
    return raw.decode("utf-8", "replace")


def sysex(command: int, payload: list[int]) -> mido.Message:
    return mido.Message("sysex", data=HEADER + [command] + payload)


def mmc_locate(seconds: float, fps: int = 25) -> mido.Message:
    """MMC LOCATE to a timecode (hours may include the project's start offset)."""
    seconds = max(0.0, seconds)
    hh, rem = divmod(seconds, 3600)
    mm, ss = divmod(rem, 60)
    frames = (ss - int(ss)) * fps
    rate = {24: 0, 25: 1, 30: 3}.get(fps, 1)
    return mido.Message("sysex", data=[0x7F, 0x7F, 0x06, 0x44, 0x06, 0x01, (rate << 5) | int(hh), int(mm),
                                       int(ss), int(frames), int((frames - int(frames)) * 100)])


@dataclass
class HandsTrack:
    index: int
    name: str = ""
    state: int = 0
    level: float = 0.0

    @property
    def armed(self) -> bool:
        return bool(self.state & ARMED)

    @property
    def muted(self) -> bool:
        return bool(self.state & MUTED)

    @property
    def soloed(self) -> bool:
        return bool(self.state & SOLOED)


@dataclass
class HandsState:
    connected: bool = False
    tracks: dict[int, HandsTrack] = field(default_factory=dict)
    transport: int = 0
    bar_label: str | None = None          # "34. 1. 1.   0" as the DAW shows it
    selected: str | None = None

    def audible(self, index: int) -> bool | None:
        t = self.tracks.get(index)
        if t is None:
            return None
        if t.muted:
            return False
        if any(o.soloed for o in self.tracks.values()):
            return t.soloed
        return True


def parse_bar_label(label: str) -> float | None:
    """'34. 1. 1.   0' -> 34 (bar of the playhead, as the DAW numbers it)."""
    m = re.match(r"\s*(-?\d+)\s*\.", label)
    return float(m.group(1)) if m else None


class Hands:
    def __init__(self, on_change: Callable[[str, object], None] | None = None, port_name: str = PORT_NAME):
        self.state = HandsState()
        self.on_change = on_change or (lambda kind, value: None)
        self.port_name = port_name
        self._out = None
        self._in = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------ ports
    def open(self) -> "Hands":
        virtual = sys.platform != "win32"
        self._out = mido.open_output(self.port_name, virtual=virtual)
        self._in = mido.open_input(self.port_name, virtual=virtual, callback=self.receive)
        self._send(C_REFRESH, [])
        return self

    def close(self) -> None:
        for p in (self._in, self._out):
            if p is not None:
                p.close()

    def _send(self, command: int, payload: list[int]) -> None:
        if self._out is not None:
            self._out.send(sysex(command, payload))

    # ------------------------------------------------------------ commands
    def arm(self, index: int, on: bool = True) -> None:
        self._send(C_ARM, u14(index) + [1 if on else 0])

    def transport(self, command: int) -> None:
        self._send(C_TRANSPORT, [command])

    def bank(self, page: int) -> None:
        self._send(C_BANK, u14(page))

    def locate(self, seconds: float, fps: int = 25) -> None:
        if self._out is not None:
            self._out.send(mmc_locate(seconds, fps))

    # ------------------------------------------------------------ input
    def receive(self, msg: mido.Message) -> None:
        if msg.type != "sysex":
            return
        d = list(msg.data)
        if d[:3] != HEADER or len(d) < 4:
            return
        cmd, b = d[3], d[4:]
        st = self.state
        with self._lock:
            if cmd == H_HELLO:
                st.connected = True
                self.on_change("hello", b[0] if b else 0)
            elif cmd == H_TRACK:
                idx = read_u14(b, 0)
                t = st.tracks.setdefault(idx, HandsTrack(idx))
                t.state, t.name = b[2], read_text(b, 3)
                self.on_change("track", t)
            elif cmd == H_STATE:
                idx = read_u14(b, 0)
                t = st.tracks.setdefault(idx, HandsTrack(idx))
                t.state = b[2]
                self.on_change("state", t)
            elif cmd == H_TRANSPORT:
                st.transport = b[0]
                self.on_change("transport", st.transport)
            elif cmd == H_TIME:
                st.bar_label = read_text(b, 0)
                self.on_change("time", st.bar_label)
            elif cmd == H_METER:
                idx = read_u14(b, 0)
                t = st.tracks.setdefault(idx, HandsTrack(idx))
                t.level = b[2] / 127
                self.on_change("meter", t)
            elif cmd == H_BANK:
                self.on_change("bank", (read_u14(b, 0), read_u14(b, 2)))
            elif cmd == H_SELECTED:
                st.selected = read_text(b, 0)
                self.on_change("selected", st.selected)
