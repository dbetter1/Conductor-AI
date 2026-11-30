"""A simulated DAW + Conductor Link plugin, for tests and demos without a DAW.

`SimLink` is a line-by-line Python mirror of what plugin/Source/LinkProcessor.cpp does on the
audio thread: it walks the timeline block by block, opens and closes heard segments on play,
stop, jumps and cycle wraps, stamps every MIDI event with its exact ppq, passes MIDI through when
thru is on (dropping the old events in lanes being written), and emits scheduled edits
sample-accurately while the host records. `SimDaw` plays the part of the host: a project
with a tempo map, a meter map and MIDI on up to 16 channels, chasing controllers on start the
way Cubase does, and recording whatever the plugin outputs in Replace mode over a punch range.
"""
from __future__ import annotations

import bisect
import random
import socket
import threading

import mido

from ..timeline import Timeline
from . import protocol as P

SEG_TOLERANCE = 0.01    # beats; a playhead further than this from where it should be is a jump


class SimDaw:
    """The host: a project and its transport."""

    def __init__(self, timeline: Timeline, channels: dict[int, list[tuple[float, int, int, int]]],
                 sample_rate: float = 48000.0, block: int = 512):
        self.timeline = timeline
        self.channels = {ch: sorted(evts) for ch, evts in channels.items()}   # ch -> (ppq, status, d1, d2)
        self.sample_rate = sample_rate
        self.block = block
        self.names: dict[int, str] = {}

    @classmethod
    def from_midi_file(cls, path: str, max_channels: int = 16, **kw) -> "SimDaw":
        """Each (file track, channel) pair gets its own channel on the send, like MIDI sends in Cubase."""
        mid = mido.MidiFile(path)
        tl = Timeline()
        channels: dict[int, list] = {}
        names: dict[int, str] = {}
        slot: dict[tuple[int, int], int] = {}
        for ti, tr in enumerate(mid.tracks):
            tick = 0
            for msg in tr:
                tick += msg.time
                beat = tick / mid.ticks_per_beat
                if msg.type == "time_signature":
                    tl.set_meter(beat, msg.numerator, msg.denominator)
                elif msg.type == "set_tempo":
                    tl.set_tempo(beat, mido.tempo2bpm(msg.tempo))
                elif not msg.is_meta and hasattr(msg, "channel"):
                    key = (ti, msg.channel)
                    if key not in slot:
                        if len(slot) >= max_channels:
                            continue
                        slot[key] = len(slot) + 1
                        names[slot[key]] = tr.name or f"Track {ti}"
                    ch = slot[key]
                    b = msg.bytes()
                    status = (b[0] & 0xF0) | (ch - 1)
                    channels.setdefault(ch, []).append((beat, status, b[1] if len(b) > 1 else 0,
                                                        b[2] if len(b) > 2 else 0))
        daw = cls(tl, channels, **kw)
        daw.names = names
        return daw

    def events_between(self, a: float, b: float) -> list[tuple[float, int, int, int]]:
        out = []
        for evts in self.channels.values():
            i = bisect.bisect_left(evts, (a, -1, -1, -1))
            j = bisect.bisect_left(evts, (b, -1, -1, -1))
            out.extend(evts[i:j])
        return sorted(out)

    def chase(self, at: float) -> list[tuple[float, int, int, int]]:
        """Controller, pitch bend and pressure state at `at`, sent when playback starts there."""
        out = []
        for ch, evts in self.channels.items():
            state: dict[tuple[int, int], tuple[int, int, int]] = {}
            for p, s, a, b in evts:
                if p >= at:
                    break
                kind = s & 0xF0
                if kind == 0xB0:
                    state[(kind, a)] = (s, a, b)
                elif kind in (0xE0, 0xD0, 0xC0):
                    state[(kind, 0)] = (s, a, b)
            out.extend((at, s, a, b) for s, a, b in state.values())
        return out

    def record(self, start: float, end: float, recorded: list[tuple[float, int, int, int]]) -> None:
        """Replace mode over [start, end): recorded controller types replace what was there."""
        by_ch: dict[int, list] = {}
        for e in recorded:
            by_ch.setdefault((e[1] & 0x0F) + 1, []).append(e)
        for ch, evts in by_ch.items():
            kinds = {(e[1] & 0xF0, e[2] if e[1] & 0xF0 == 0xB0 else 0) for e in evts}
            old = self.channels.get(ch, [])
            keep = [e for e in old if not (start <= e[0] < end and
                                          (e[1] & 0xF0, e[2] if e[1] & 0xF0 == 0xB0 else 0) in kinds)]
            self.channels[ch] = sorted(keep + evts)


class SimLink:
    """The plugin instance, connected to the app over TCP like the real one."""

    def __init__(self, daw: SimDaw, port: int, uid: int | None = None, role: int = P.ROLE_SEND,
                 name: str | None = "Conductor Link", color: int | None = None, host: str = "SimDAW",
                 face: int = P.FACE_INSTRUMENT, thru: bool = False):
        self.daw = daw
        self.port = port
        self.uid = uid or random.getrandbits(63) | 1
        self.role = role
        self.face = face
        self.thru_default = thru
        self.thru = thru
        self.name, self.color, self.host = name, color, host
        self.sock: socket.socket | None = None
        self._dec = P.Decoder()
        self._schedule: P.Schedule | None = None
        self._lanes: set = set()
        self._sched_pos = 0
        self._sched_cursor = -1e300
        self._writing = False
        self._done = False
        self._seg = 0
        self.recorded: list[tuple[float, int, int, int]] = []
        self.statuses: list[P.WriteStatus] = []
        self.echo = False          # MIDI thru on the armed track: our output comes back in
        self._lock = threading.Lock()

    # ------------------------------------------------------------ connection
    def connect(self) -> "SimLink":
        self.sock = socket.create_connection(("127.0.0.1", self.port))
        self._send(P.Hello(self.uid, self.role, self.daw.sample_rate, self.host, "sim", face=self.face,
                           thru=self.thru))
        self._send(P.TrackInfo(self.name, self.color))
        self.poll(wait=True)
        return self

    def close(self) -> None:
        if self.sock:
            self._send(P.Bye())
            self.sock.close()
            self.sock = None

    def _send(self, msg) -> None:
        self.sock.sendall(P.encode(msg))

    def poll(self, wait: bool = False, timeout: float = 2.0) -> None:
        """Read whatever the app has sent (Welcome, Schedule, Rekey...)."""
        self.sock.settimeout(timeout if wait else 0.0)
        try:
            while True:
                data = self.sock.recv(1 << 16)
                if not data:
                    return
                got = False
                for msg in self._dec.feed(data):
                    got = True
                    self._handle(msg)
                if wait and got:
                    return
                self.sock.settimeout(0.0)
        except (BlockingIOError, socket.timeout):
            return
        finally:
            self.sock.settimeout(None)

    def wait_for_schedule(self, timeout: float = 2.0) -> P.Schedule:
        import time
        deadline = time.monotonic() + timeout
        while self._schedule is None and time.monotonic() < deadline:
            self.poll(wait=True, timeout=0.05)
        assert self._schedule is not None, "no schedule arrived"
        return self._schedule

    def _handle(self, msg) -> None:
        if isinstance(msg, P.Schedule):
            self._schedule, self._sched_pos, self._sched_cursor = msg, 0, -1e300
            self._lanes = {P.lane_of(s, a) for _, s, a, _ in msg.events} - {None}
            self._writing = self._done = False
            self.recorded = []
            self._status(P.W_WAITING)
        elif isinstance(msg, P.Cancel) and self._schedule and self._schedule.id == msg.id:
            self._status(P.W_CANCELLED)
            self._schedule = None
        elif isinstance(msg, P.SetThru):
            self.thru = self.thru_default if msg.mode == P.THRU_DEFAULT else msg.mode == P.THRU_ON
        elif isinstance(msg, P.Rekey):
            self.uid = msg.uid

    # ------------------------------------------------------------ the audio thread
    def play(self, start: float, end: float, *, recording: bool = False,
             loop: tuple[float, float] | None = None, loops: int = 1, offline: bool = False) -> None:
        """Run the transport from `start` to `end` (or around a cycle `loops` times), block by block."""
        tl, sr, n = self.daw.timeline, self.daw.sample_rate, self.daw.block
        flags = P.PLAYING | (P.RECORDING if recording else 0) | (P.LOOPING if loop else 0) | \
            (P.OFFLINE if offline else 0)
        seconds = tl.beat_to_seconds(start)
        ppq = start
        expected = None
        seg_open = False
        last_report = None
        last_bpm = None
        block_start = start
        wraps = 0
        out_events: list = []
        while True:
            if loop and ppq >= loop[1] - 1e-9:
                wraps += 1
                if wraps >= loops:
                    break
                ppq = loop[0]
                seconds = tl.beat_to_seconds(ppq)
            if not loop and ppq >= end - 1e-9:
                break
            bpm = tl.tempo_at(ppq)
            next_seconds = seconds + n / sr
            ppq1 = tl.seconds_to_beat(next_seconds)
            if loop:
                ppq1 = min(ppq1, loop[1])
            if not loop:
                ppq1 = min(ppq1, end)
            # --- what LinkProcessor::processBlock does ---
            if seg_open and abs(ppq - expected) > SEG_TOLERANCE:
                self._flush(out_events)
                self._send(P.SegEnd(self._seg, expected))
                seg_open = False
            meter = tl.meter_at(ppq)
            report = (flags, round(bpm, 6), round(tl.bar_start(ppq), 6), meter.numerator, meter.denominator)
            if not seg_open:
                self._seg += 1
                self._send(P.Transport(flags, ppq, bpm, tl.bar_start(ppq), meter.numerator, meter.denominator,
                                       loop[0] if loop else 0.0, loop[1] if loop else 0.0, seconds))
                self._send(P.SegBegin(self._seg, ppq))
                seg_open = True
                last_report = report
                chased = self.daw.chase(ppq)
                last_bpm = bpm
            else:
                chased = []
                if abs(bpm - last_bpm) > 1e-6:
                    self._flush(out_events)
                    self._send(P.Tempo(P.snap_change(block_start, ppq), bpm))
                    last_bpm = bpm
                if report != last_report:
                    self._flush(out_events)
                    self._send(P.Transport(flags, ppq, bpm, tl.bar_start(ppq), meter.numerator,
                                           meter.denominator, loop[0] if loop else 0.0,
                                           loop[1] if loop else 0.0, seconds))
                    last_report = report
            ppq_per_sample = bpm / 60.0 / sr
            block_in = []
            for p, s, a, b in chased + self.daw.events_between(ppq, ppq1):
                offset = round((p - ppq) / ppq_per_sample)          # the host hands us sample offsets
                block_in.append((ppq + offset * ppq_per_sample, s, a, b))
            out_events.extend(block_in)
            applying = self._schedule if recording and not self._done else None
            if self.thru:
                self._pass_through(block_in, applying)
            if applying:
                emitted = self._emit_scheduled(ppq, ppq1, ppq_per_sample)
                if self.echo:
                    out_events.extend(emitted)
            if len(out_events) > 1000:
                self._flush(out_events)
            expected = ppq1
            block_start = ppq
            ppq, seconds = ppq1, next_seconds
        self._flush(out_events)
        if seg_open:
            self._send(P.SegEnd(self._seg, expected))
        if recording and self._schedule:
            self.daw.record(self._schedule.start, self._schedule.end, self.recorded)
        self._send(P.Transport(0, ppq, tl.tempo_at(ppq), tl.bar_start(ppq), tl.meter_at(ppq).numerator,
                               tl.meter_at(ppq).denominator, 0.0, 0.0, seconds))

    def _pass_through(self, block_in: list, writing: P.Schedule | None) -> None:
        """MIDI thru. While writing, the old events in the written lanes stay behind. The DAW records
        what leaves the plugin inside the punch range."""
        for e in block_in:
            inside = writing is not None and writing.start - 1e-9 <= e[0] < writing.end - 1e-9
            if inside and P.lane_of(e[1], e[2]) in self._lanes:
                continue
            if inside:
                self.recorded.append(e)

    def _emit_scheduled(self, ppq0: float, ppq1: float, ppq_per_sample: float) -> list:
        sch = self._schedule
        if sch is None:
            return []
        evts = sch.events
        if abs(ppq0 - self._sched_cursor) > SEG_TOLERANCE:      # a new pass or a locate: start where we are
            self._sched_pos = bisect.bisect_left([e[0] for e in evts], ppq0 - 1e-9)
        self._sched_cursor = ppq1
        emitted = []
        while self._sched_pos < len(evts) and evts[self._sched_pos][0] < ppq1 - 1e-9:
            p, s, a, b = evts[self._sched_pos]
            offset = max(0, round((p - ppq0) / ppq_per_sample))
            emitted.append((ppq0 + offset * ppq_per_sample, s, a, b))
            self._sched_pos += 1
        self.recorded.extend(emitted)
        if emitted and not self._writing:
            self._writing = True
            self._status(P.W_WRITING)
        if self._sched_pos >= len(evts) and self._writing and ppq1 >= sch.end - 1e-9:
            self._status(P.W_DONE)                            # the whole punch range has gone by
            self._done = True
        return emitted

    def _status(self, state: int) -> None:
        sch = self._schedule
        last = sch.events[self._sched_pos - 1][0] if sch and self._sched_pos else 0.0
        st = P.WriteStatus(sch.id if sch else 0, state, last, self._sched_pos,
                           len(sch.events) - self._sched_pos if sch else 0)
        self.statuses.append(st)
        self._send(st)

    def _flush(self, out: list) -> None:
        while out:
            chunk, out[:] = out[:4000], out[4000:]
            self._send(P.Events(chunk))

    def live(self, events: list[tuple[int, int, int]]) -> None:
        """MIDI played while the transport is stopped (auditioning, a controller)."""
        self._send(P.Events([(0.0, s, a, b) for s, a, b in events]))
