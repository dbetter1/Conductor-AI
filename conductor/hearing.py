"""One heard pass: everything the DAW played over one unbroken stretch of the timeline.

Every source of ears feeds the same Pass:
  * Conductor Link (the plugin) sends exact, sample-stamped events plus SEG_BEGIN / SEG_END.
  * The MIDI fallback listener (virtual port + MIDI clock) does the same, less precisely.

When the stretch ends (stop, a jump, a cycle wrap), `finish` makes the Session match what was heard
inside [start, end): notes, every lane, tempo and meter. Data outside the stretch is untouched.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from .model import LaneKey, Note, Session, Track, lane_slice
from .timeline import MeterChange

MIN_PASS = 0.05   # beats; anything shorter is a click on play/stop, not a pass
GRID = 1 / 3840   # DAWs store MIDI on 480/960/1920/3840 PPQ grids. Sample-stamped positions sit within
                  # half a sample of the real tick, far inside half this step, so snapping restores it.


@dataclass
class _TrackBuffer:
    notes: list[Note] = field(default_factory=list)
    open: dict[tuple[int, int], tuple[float, int]] = field(default_factory=dict)   # (ch, key) -> (beat, vel)
    lanes: dict[LaneKey, list[tuple[float, int]]] = field(default_factory=dict)
    offs: list[tuple[float, int, int]] = field(default_factory=list)                # orphan note-offs
    count: int = 0


class Pass:
    def __init__(self, start: float, recording: bool = False):
        self.start = start
        self.recording = recording
        self.tracks: dict[str, _TrackBuffer] = {}
        self.tempos: list[tuple[float, float]] = []
        self.meters: dict[float, MeterChange] = {}
        self.lossy = False

    # ------------------------------------------------------------ input
    def tempo(self, beat: float, bpm: float) -> None:
        if bpm > 0 and (not self.tempos or abs(self.tempos[-1][1] - bpm) > 1e-3):
            self.tempos.append((max(beat, self.start), bpm))

    def meter(self, bar_start: float, numerator: int, denominator: int) -> None:
        key = round(bar_start, 6)
        if key not in self.meters and numerator > 0 and denominator > 0:
            self.meters[key] = MeterChange(key, numerator, denominator)

    def transport(self, beat: float, bpm: float, bar_start: float, numerator: int, denominator: int) -> None:
        self.tempo(beat, bpm)
        self.meter(bar_start, numerator, denominator)

    def midi(self, track_id: str, beat: float, status: int, d1: int, d2: int) -> None:
        """One raw channel message, already stamped in beats."""
        beat = round(beat / GRID) * GRID
        buf = self.tracks.get(track_id)
        if buf is None:
            buf = self.tracks[track_id] = _TrackBuffer()
        kind, ch = status & 0xF0, (status & 0x0F) + 1
        buf.count += 1
        if kind == 0x90 and d2 > 0:
            prev = buf.open.pop((ch, d1), None)
            if prev:                                   # retrigger without a note-off
                buf.notes.append(Note(prev[0], beat, d1, prev[1], ch))
            buf.open[(ch, d1)] = (beat, d2)
        elif kind in (0x80, 0x90):
            started = buf.open.pop((ch, d1), None)
            release = d2 if kind == 0x80 else 64
            if started:
                buf.notes.append(Note(started[0], beat, d1, started[1], ch, release))
            else:
                buf.offs.append((beat, d1, ch))
        elif kind == 0xB0:
            buf.lanes.setdefault(("cc", d1), []).append((beat, d2))
        elif kind == 0xE0:
            buf.lanes.setdefault(("pb", 0), []).append((beat, (d2 << 7 | d1) - 8192))
        elif kind == 0xD0:
            buf.lanes.setdefault(("at", 0), []).append((beat, d1))
        elif kind == 0xA0:
            buf.lanes.setdefault(("poly", d1), []).append((beat, d2))
        elif kind == 0xC0:
            buf.lanes.setdefault(("pc", 0), []).append((beat, d1))

    # ------------------------------------------------------------ output
    def finish(self, session: Session, end: float, *,
               make_track: Callable[[str], Track],
               known: Callable[[], list[str]] = lambda: [],
               audible: Callable[[str], bool | None] = lambda tid: None,
               keep: Callable[[str], set] = lambda tid: set()) -> list[str]:
        """Merge into the session. Returns the ids of the tracks that changed.

        known:   ids of tracks this source normally carries (so silence on them can count).
        audible: True/False when the hands know a track's mute/solo state, None if unknown.
        keep:    per track, lanes to leave alone: our edits not yet recorded into the DAW, and
                 the lanes being recorded right now (whose MIDI-thru echo must not count).
        """
        if end - self.start < MIN_PASS or self.lossy:
            return []
        start = self.start
        tl = session.timeline
        if self.tempos:
            tl.replace_tempos(start, end, self.tempos)
        if self.meters:
            tl.replace_meters(start, end, sorted(self.meters.values(), key=lambda m: m.beat))

        changed = []
        for tid in dict.fromkeys(list(self.tracks) + list(known())):
            buf = self.tracks.get(tid) or _TrackBuffer()
            track = session.tracks.get(tid)
            if buf.count == 0:
                # Silence across a whole pass on a track that has data here usually means it was
                # muted or soloed away, not deleted. Believe it only if the hands say it was audible.
                if track is None or not _has_data(track, start, end) or audible(tid) is not True:
                    continue
            if track is None:
                track = session.tracks[tid] = make_track(tid)
            notes = buf.notes + [Note(b, float("inf"), key, vel, ch) for (ch, key), (b, vel) in buf.open.items()]
            track.replace_heard(start, end, notes, buf.lanes, buf.offs, keep(tid))
            changed.append(tid)
        session.last_pass = (start, end)
        session.playhead = end
        return changed


def _has_data(track: Track, start: float, end: float) -> bool:
    if track.notes_in(start, end):
        return True
    return any(lane_slice(track.lane(key), start, end) for key in track.lane_keys())
