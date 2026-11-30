"""Core data model: everything the conductor knows about the piece, positioned in quarter-note beats.

All positions are floats in quarter notes from the start of the timeline (beat 0.0 = ppq 0).
Bars, meters, tempo and seconds live in `Timeline` (timeline.py), so a position can be turned
into "bar 34, beat 3" or "1:02.5" anywhere in the piece.

A Track holds every kind of MIDI data a part can contain, so any aspect can be edited anywhere:
  notes (pitch, velocity, release velocity, channel, exact start and end), all 128 CC lanes,
  pitch bend, channel pressure, poly pressure per key, and program changes.
It also knows which stretches of the timeline it has actually heard (`heard`), so the conductor
can tell "silent here" apart from "never played here".
"""
from __future__ import annotations

import bisect
import json
import math
from dataclasses import dataclass, field

from .timeline import Timeline

PERCUSSION_SECTIONS = {"percussion", "drums"}
EPS = 1e-6
_TOP = (math.inf, math.inf)

Lane = list  # list[tuple[float, int]], sorted by beat


@dataclass
class Note:
    start: float
    end: float
    pitch: int
    velocity: int
    channel: int = 1        # 1-16
    release: int = 64       # note-off velocity


# Lane keys, for generic access to every continuous kind of data a track carries.
#   ("cc", n)  ("pb", 0)  ("at", 0)  ("poly", key)  ("pc", 0)
LaneKey = tuple[str, int]


def lane_value_at(lane: Lane, beat: float, default: int) -> int:
    if not lane:
        return default
    i = bisect.bisect_right(lane, (beat + EPS, math.inf)) - 1
    return lane[i][1] if i >= 0 else default


def lane_slice(lane: Lane, start: float, end: float) -> Lane:
    """Events with start <= beat < end."""
    i = bisect.bisect_left(lane, (start - EPS, -math.inf))
    j = bisect.bisect_left(lane, (end - EPS, -math.inf))
    return lane[i:j]


def lane_replace(lane: Lane, start: float, end: float, events: Lane) -> Lane:
    i = bisect.bisect_left(lane, (start - EPS, -math.inf))
    j = bisect.bisect_left(lane, (end - EPS, -math.inf))
    return lane[:i] + sorted(events) + lane[j:]


class Coverage:
    """Merged list of [start, end) stretches of the timeline that have been heard."""

    def __init__(self, spans: list[tuple[float, float]] | None = None):
        self.spans: list[tuple[float, float]] = []
        for s, e in spans or []:
            self.add(s, e)

    def add(self, start: float, end: float) -> None:
        start, end = round(start, 6), round(end, 6)
        if end - start <= EPS:
            return
        out = []
        for s, e in self.spans:
            if e < start - EPS or s > end + EPS:
                out.append((s, e))
            else:
                start, end = min(s, start), max(e, end)
        out.append((start, end))
        self.spans = sorted(out)

    def covers(self, start: float, end: float) -> bool:
        return any(s <= start + EPS and e >= end - EPS for s, e in self.spans)

    def gaps(self, start: float, end: float) -> list[tuple[float, float]]:
        out, cur = [], start
        for s, e in self.spans:
            if e <= cur or s >= end:
                continue
            if s > cur + EPS:
                out.append((cur, s))
            cur = max(cur, e)
        if cur < end - EPS:
            out.append((cur, end))
        return out

    def __bool__(self) -> bool:
        return bool(self.spans)


@dataclass
class Track:
    id: str                 # stable key: "<link uid>:<channel>" live, "file:<track>:<channel>" offline
    name: str               # "Violins 1"
    section: str = ""       # strings / woodwinds / brass / percussion / keys / choir ...
    notes: list[Note] = field(default_factory=list)                 # sorted by start
    cc: dict[int, Lane] = field(default_factory=dict)               # cc number -> sorted (beat, value)
    pitchbend: Lane = field(default_factory=list)                   # (beat, -8192..8191)
    pressure: Lane = field(default_factory=list)                    # channel aftertouch
    poly: dict[int, Lane] = field(default_factory=dict)             # key -> poly aftertouch lane
    program: Lane = field(default_factory=list)                     # program changes
    channel: int | None = None      # MIDI channel the DAW sends this track on (live sources)
    color: int | None = None        # 0xAARRGGBB from the DAW, when it shares it
    order: int | None = None        # position in the DAW's track list (from the hands)
    heard: Coverage = field(default_factory=Coverage)

    @property
    def is_percussion(self) -> bool:
        return self.section.lower() in PERCUSSION_SECTIONS

    # ------------------------------------------------------------ notes
    def notes_in(self, start: float, end: float) -> list[Note]:
        return [n for n in self.notes if n.start < end and n.end > start]

    # ------------------------------------------------------------ lanes
    def lane(self, key: LaneKey) -> Lane:
        kind, n = key
        if kind == "cc":
            return self.cc.get(n, [])
        if kind == "poly":
            return self.poly.get(n, [])
        return {"pb": self.pitchbend, "at": self.pressure, "pc": self.program}[kind]

    def set_lane(self, key: LaneKey, events: Lane) -> None:
        kind, n = key
        if kind == "cc":
            if events:
                self.cc[n] = events
            else:
                self.cc.pop(n, None)
        elif kind == "poly":
            if events:
                self.poly[n] = events
            else:
                self.poly.pop(n, None)
        elif kind == "pb":
            self.pitchbend = events
        elif kind == "at":
            self.pressure = events
        elif kind == "pc":
            self.program = events

    def lane_keys(self) -> list[LaneKey]:
        keys: list[LaneKey] = [("cc", n) for n in self.cc] + [("poly", k) for k in self.poly]
        keys += [k for k, lane in ((("pb", 0), self.pitchbend), (("at", 0), self.pressure),
                                   (("pc", 0), self.program)) if lane]
        return keys

    def cc_at(self, number: int, beat: float, default: int = 64) -> int:
        lane = self.cc.get(number)
        if not lane:
            return default
        i = bisect.bisect_right(lane, (beat + EPS, math.inf)) - 1
        return lane[max(i, 0)][1]     # before the first event, the first value holds

    def replace_cc(self, number: int, start: float, end: float, events: Lane) -> None:
        """Replace one CC lane inside [start, end), as a punch-in in Replace mode does.
        Used for our own edits: the original value comes back right after the punch-out."""
        lane = self.cc.get(number, [])
        resume = self.cc_at(number, end) if lane else None
        new = lane_replace(lane, start, end, events)
        if resume is not None and not any(abs(e[0] - end) < 1e-9 for e in new):
            bisect.insort(new, (end, resume))
        self.cc[number] = new

    # ------------------------------------------------------------ merging what was heard
    def replace_heard(self, start: float, end: float, notes: list[Note], lanes: dict[LaneKey, Lane],
                      offs: list[tuple[float, int, int]] = (), keep: set[LaneKey] = frozenset()) -> None:
        """The DAW just played [start, end) of this track. Make our copy match it exactly.

        notes: notes that started inside the stretch (end may reach past `end` if still held).
        lanes: every continuous event heard, by lane key.
        offs:  note-offs heard for notes that started before the stretch (beat, pitch, channel);
               they fix the length of notes we already know about.
        keep:  lanes to leave as they are: our own edits that the DAW hasn't recorded yet.
        """
        held: list[Note] = []      # what we had inside the stretch (replaced by what was heard)
        kept = []
        for n in self.notes:
            if n.start < start - EPS or n.start >= end - EPS:
                kept.append(n)
            else:
                held.append(n)
        for beat, pitch, ch in offs:      # the latest earlier note on that key is the one ending here
            match = [n for n in kept if n.pitch == pitch and n.channel == ch and n.start < start
                     and n.end >= start - EPS]       # it must have been sounding into this stretch
            if match:
                max(match, key=lambda n: n.start).end = beat
        # a note still held when the stretch ended: keep the length we knew if it is the same note,
        # otherwise it lasts at least to the end of what we heard
        for n in notes:
            if n.end > end + EPS:
                old = next((o for o in held if o.pitch == n.pitch and o.channel == n.channel
                            and abs(o.start - n.start) < 1e-3), None)
                n.end = max(old.end, end) if old is not None and old.end < math.inf else end
        self.notes = sorted(kept + notes, key=lambda n: (n.start, n.pitch))

        for key in (set(self.lane_keys()) | set(lanes)) - set(keep):
            old = self.lane(key)
            new = list(lanes.get(key, []))
            # DAWs "chase" controller state when playback starts; a chased value that only
            # repeats what we already know is not a real event in the part
            if new and abs(new[0][0] - start) < 1e-4 and new[0][1] == lane_value_at(old, start - EPS, -1):
                new = new[1:]
            self.set_lane(key, lane_replace(old, start, end, new))
        self.heard.add(start, end)

    # ------------------------------------------------------------ serialisation
    def to_dict(self) -> dict:
        return {
            "id": self.id, "name": self.name, "section": self.section,
            "channel": self.channel, "color": self.color, "order": self.order,
            "notes": [(n.start, n.end, n.pitch, n.velocity, n.channel, n.release) for n in self.notes],
            "cc": {str(k): v for k, v in self.cc.items()},
            "pitchbend": self.pitchbend, "pressure": self.pressure,
            "poly": {str(k): v for k, v in self.poly.items()}, "program": self.program,
            "heard": self.heard.spans,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Track":
        lanes = lambda v: [tuple(e) for e in v]
        return cls(
            id=d["id"], name=d["name"], section=d.get("section", ""),
            channel=d.get("channel"), color=d.get("color"), order=d.get("order"),
            notes=[Note(*n) for n in d.get("notes", [])],
            cc={int(k): lanes(v) for k, v in d.get("cc", {}).items()},
            pitchbend=lanes(d.get("pitchbend", [])), pressure=lanes(d.get("pressure", [])),
            poly={int(k): lanes(v) for k, v in d.get("poly", {}).items()},
            program=lanes(d.get("program", [])),
            heard=Coverage([tuple(s) for s in d.get("heard", [])]),
        )


@dataclass
class Session:
    """Everything the conductor knows about the piece right now."""
    tracks: dict[str, Track] = field(default_factory=dict)
    timeline: Timeline = field(default_factory=Timeline)
    playhead: float = 0.0                        # where the transport last stopped
    last_pass: tuple[float, float] | None = None  # last region that was played or recorded
    cycle: tuple[float, float] | None = None      # loop/cycle range, when the host reports one
    playing: bool = False
    recording: bool = False

    @property
    def meter(self) -> Timeline:
        """Bar maths. Kept under the old name: session.meter.bar_to_beat(9) etc."""
        return self.timeline

    @property
    def length_beats(self) -> float:
        ends = [n.end for t in self.tracks.values() for n in t.notes]
        return max(ends) if ends else 0.0

    @property
    def length_bars(self) -> int:
        return max(1, math.ceil(self.timeline.beat_to_bar(self.length_beats) - 1 - 1e-6))

    def track(self, track_id: str) -> Track:
        return self.tracks[track_id]

    def heard(self) -> Coverage:
        cov = Coverage()
        for t in self.tracks.values():
            for s, e in t.heard.spans:
                cov.add(s, e)
        return cov

    def describe(self) -> dict:
        """Compact summary handed to the language model."""
        tl = self.timeline
        bar = lambda b: round(tl.beat_to_bar(b), 2)
        return {
            "meters": tl.describe(),
            "length_bars": self.length_bars,
            "playhead_bar": bar(self.playhead),
            "cycle_bars": [bar(b) for b in self.cycle] if self.cycle else None,
            "heard_bars": [[bar(s), bar(e)] for s, e in self.heard().spans],
            "tracks": [{"id": t.id, "name": t.name, "section": t.section} for t in self.tracks.values()],
        }

    def to_dict(self) -> dict:
        return {"timeline": self.timeline.to_dict(), "playhead": self.playhead,
                "tracks": [t.to_dict() for t in self.tracks.values()]}

    @classmethod
    def from_dict(cls, d: dict) -> "Session":
        s = cls(timeline=Timeline.from_dict(d["timeline"]), playhead=d.get("playhead", 0.0))
        for td in d["tracks"]:
            t = Track.from_dict(td)
            s.tracks[t.id] = t
        return s


def load_track_map(path: str) -> dict[str, dict]:
    """Optional names for live sources, keyed by track id ("<link uid>:<channel>" or "<port>:<channel>")."""
    with open(path) as f:
        data = json.load(f)
    out = {}
    for t in data["tracks"]:
        key = t.get("id") or f"{t['port']}:{t['channel']}"
        out[key] = t
    return out
