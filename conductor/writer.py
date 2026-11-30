"""The voice: gets edits into the DAW's own MIDI parts.

Main path, LinkWriter: the app uploads each edit, ahead of time, to the Conductor Link instance
that hears the target track. The plugin emits every event from the audio thread at its exact
sample while the host records (Replace mode, punch range), so timing never depends on the app,
the OS or the network. Each target track records from that instance's MIDI output on its channel:
the same instance and channel it sends on, so listening and writing are one route.

Fallback, MidiWriter: plays the edits out of a virtual MIDI port locked to MIDI clock, for setups
without the plugin. Accurate to the clock (1/24 beat).
"""
from __future__ import annotations

import heapq
import sys
import threading
from collections import Counter
from dataclasses import dataclass, field

import mido

from .link import protocol as P
from .model import LaneKey, Session, lane_slice, lane_value_at
from .shaper import Edit

CLOCKS_PER_BEAT = 24
Event = tuple[float, int, int, int]     # (ppq, status, data1, data2)


def edit_lane(edit: Edit) -> LaneKey:
    return getattr(edit, "lane", None) or ("cc", edit.cc)


def lane_events(key: LaneKey, events: list[tuple[float, int]], channel: int) -> list[Event]:
    """A lane's (beat, value) points as raw MIDI on `channel` (1-16)."""
    kind, n = key
    ch = channel - 1
    if kind == "cc":
        return [(b, 0xB0 | ch, n, v) for b, v in events]
    if kind == "pb":
        return [(b, 0xE0 | ch, (v + 8192) & 0x7F, ((v + 8192) >> 7) & 0x7F) for b, v in events]
    if kind == "at":
        return [(b, 0xD0 | ch, v, 0) for b, v in events]
    if kind == "poly":
        return [(b, 0xA0 | ch, n, v) for b, v in events]
    if kind == "pc":
        return [(b, 0xC0 | ch, v, 0) for b, v in events]
    raise ValueError(key)


def edit_events(edit: Edit, channel: int) -> list[Event]:
    """One edit as raw MIDI on `channel` (1-16)."""
    kind = getattr(edit, "kind", "cc")
    ch = channel - 1
    if kind == "cc":
        return [(b, 0xB0 | ch, edit.cc, v) for b, v in edit.events]
    if kind == "pb":
        return [(b, 0xE0 | ch, (v + 8192) & 0x7F, ((v + 8192) >> 7) & 0x7F) for b, v in edit.events]
    if kind == "at":
        return [(b, 0xD0 | ch, v, 0) for b, v in edit.events]
    raise ValueError(kind)


def output_channel(session: Session, track_id: str) -> int:
    t = session.track(track_id)
    if t.channel:
        return t.channel
    counts = Counter(n.channel for n in t.notes)
    return counts.most_common(1)[0][0] if counts else 1


@dataclass
class WriteJob:
    schedule: P.Schedule
    conn_uid: int
    track_ids: list[str]
    lanes: dict[str, set] = field(default_factory=dict)     # track id -> lane keys written
    state: int = P.W_WAITING
    sent: int = 0

    @property
    def done(self) -> bool:
        return self.state in (P.W_DONE, P.W_CANCELLED)


@dataclass
class WritePlan:
    jobs: list[WriteJob] = field(default_factory=list)

    @property
    def punch(self) -> tuple[float, float] | None:
        if not self.jobs:
            return None
        return (min(j.schedule.start for j in self.jobs), max(j.schedule.end for j in self.jobs))

    @property
    def track_ids(self) -> list[str]:
        return [t for j in self.jobs for t in j.track_ids]

    def lanes(self) -> dict[str, set]:
        out: dict[str, set] = {}
        for j in self.jobs:
            for tid, keys in j.lanes.items():
                out.setdefault(tid, set()).update(keys)
        return out

    @property
    def done(self) -> bool:
        return all(j.done for j in self.jobs)


class LinkWriter:
    def __init__(self, server):
        self.server = server
        self._next = 1
        self.jobs: dict[int, WriteJob] = {}
        self._lock = threading.Lock()

    def plan(self, session: Session, edits: list[Edit], only_while_recording: bool = True) -> tuple[WritePlan, list[str]]:
        """Turn edits (already applied to the session) into one schedule per plugin instance.

        What gets sent is the session's final state of every touched lane across the whole punch
        range, not the edits themselves: overlapping edits can't interleave, and Replace mode over
        the punch range leaves each armed track exactly as the conductor intends.
        Returns (plan, track ids no plugin instance can reach).
        """
        if not edits:
            return WritePlan(), []
        start = min(e.start for e in edits)
        end = max(e.end for e in edits)
        touched: dict[str, set] = {}
        for e in edits:
            touched.setdefault(e.track_id, set()).add(edit_lane(e))
        by_conn: dict[int, tuple[object, list[Event], list[str], dict]] = {}
        missing: list[str] = []
        for tid, keys in touched.items():
            conn = None if tid.startswith("file:") else self.server.connection_for(tid)
            if conn is None:
                missing.append(tid)
                continue
            ch = output_channel(session, tid)
            track = session.track(tid)
            c, evts, tids, lanes = by_conn.setdefault(conn.uid, (conn, [], [], {}))
            lanes[tid] = set(keys)
            for key in sorted(keys):
                lane = track.lane(key)
                part = lane_slice(lane, start, end)
                first = lane_value_at(lane, start, None)
                if first is not None and (not part or part[0][0] > start + 1e-6):
                    part = [(start, first)] + part      # the value at punch-in, stated outright
                evts.extend(lane_events(key, part, ch))
            tids.append(tid)
        plan = WritePlan()
        flags = P.ONLY_WHILE_RECORDING if only_while_recording else 0
        for uid, (conn, evts, tids, lanes) in by_conn.items():
            with self._lock:
                sid, self._next = self._next, self._next + 1
            evts.sort(key=lambda ev: (ev[0], ev[1], ev[2]))
            plan.jobs.append(WriteJob(P.Schedule(sid, flags, start, end, evts), uid, tids, lanes))
        return plan, missing

    def send(self, plan: WritePlan) -> None:
        for job in plan.jobs:
            conn = self.server.connections.get(job.conn_uid)
            if conn is None:
                job.state = P.W_CANCELLED
                continue
            with self._lock:
                self.jobs[job.schedule.id] = job
            conn.send(job.schedule)

    def cancel(self, plan: WritePlan) -> None:
        for job in plan.jobs:
            conn = self.server.connections.get(job.conn_uid)
            if conn is not None:
                conn.send(P.Cancel(job.schedule.id))
            job.state = P.W_CANCELLED

    def on_status(self, status: P.WriteStatus) -> WriteJob | None:
        with self._lock:
            job = self.jobs.get(status.schedule)
            if job is None:
                return None
            job.state, job.sent = status.state, status.sent
            return job

    def clear_finished(self) -> None:
        with self._lock:
            self.jobs = {k: j for k, j in self.jobs.items() if not j.done}


class MidiWriter:
    """Fallback voice: a virtual MIDI port ("Conductor Write"), locked to the DAW's MIDI clock.
    The clock arrives on the listen port; the MidiListener feeds it here with `clock()`."""

    def __init__(self, write_port: str = "Conductor Write", channel_for: dict[str, int] | None = None, out=None):
        self.out = out or mido.open_output(write_port, virtual=sys.platform != "win32")
        self.channel_for = channel_for or {}
        self.position = 0.0
        self.playing = False
        self._queue: list[tuple[float, int, int, int]] = []
        self._lock = threading.Lock()

    def load(self, edits: list[Edit], channel_for: dict[str, int] | None = None) -> tuple[float, float]:
        chans = channel_for or self.channel_for
        with self._lock:
            for e in edits:
                for ev in edit_events(e, chans[e.track_id]):
                    heapq.heappush(self._queue, ev)
        return min(e.start for e in edits), max(e.end for e in edits)

    def clock(self, msg: mido.Message) -> None:
        with self._lock:
            if msg.type == "songpos":
                self.position = msg.pos / 4
                while self._queue and self._queue[0][0] < self.position - 1e-6:
                    heapq.heappop(self._queue)
            elif msg.type in ("start", "continue"):
                self.playing = True
                if msg.type == "start":
                    self.position = 0.0
            elif msg.type == "stop":
                self.playing = False
            elif msg.type == "clock" and self.playing:
                self.position += 1 / CLOCKS_PER_BEAT
                while self._queue and self._queue[0][0] <= self.position + 1e-6:
                    _, status, d1, d2 = heapq.heappop(self._queue)
                    data = [status, d1] if status & 0xF0 in (0xC0, 0xD0) else [status, d1, d2]
                    self.out.send(mido.Message.from_bytes(data))

    @property
    def done(self) -> bool:
        return not self._queue


LiveWriter = MidiWriter   # old name
