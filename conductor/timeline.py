"""The piece's time grid: tempo map and meter map, so beats, bars and seconds convert anywhere.

Positions are quarter-note beats from the start of the timeline (ppq 0.0 = bar 1, beat 1).

Where the data comes from:
  * Conductor Link (the plugin) reports tempo, time signature and the ppq of the current bar's
    downbeat on every audio block. Each heard stretch of the piece fills in its part of the maps.
  * A MIDI file carries both maps outright.
  * The hands (Cubase MIDI Remote) can report the DAW's own bar label at the playhead, which pins
    bar numbers even when a bar offset or an unheard meter change sits earlier in the piece.

Between heard stretches the last known tempo and meter carry on, which is what DAWs do too.
"""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field

EPS = 1e-6


@dataclass(frozen=True)
class MeterChange:
    beat: float            # ppq of a downbeat where this meter starts
    numerator: int
    denominator: int

    @property
    def quarters_per_bar(self) -> float:
        return self.numerator * 4 / self.denominator


@dataclass
class Timeline:
    tempos: list[tuple[float, float]] = field(default_factory=lambda: [(0.0, 120.0)])   # (beat, bpm)
    meters: list[MeterChange] = field(default_factory=lambda: [MeterChange(0.0, 4, 4)])
    bar_anchor: tuple[float, float] = (0.0, 1.0)   # (downbeat ppq, bar number there), from the DAW
    seconds_offset: float = 0.0                     # project time (s) at ppq 0
    _heard_meter: bool = False

    # ------------------------------------------------------------ meter
    def meter_at(self, beat: float) -> MeterChange:
        i = bisect.bisect_right([m.beat for m in self.meters], beat + EPS) - 1
        return self.meters[max(0, i)]

    @property
    def numerator(self) -> int:              # compatibility with the old constant Meter
        return self.meters[0].numerator

    @property
    def denominator(self) -> int:
        return self.meters[0].denominator

    @property
    def quarters_per_bar(self) -> float:
        return self.meters[0].quarters_per_bar

    def set_meter(self, downbeat: float, numerator: int, denominator: int) -> None:
        """Record that a bar in this meter starts at `downbeat` (as the plugin reports it)."""
        downbeat = round(downbeat, 6)
        if not self._heard_meter:            # the default 4/4 was only a placeholder
            self._heard_meter = True
            qpb = numerator * 4 / denominator
            self.meters = [MeterChange(0.0, numerator, denominator)]
            if not _on_grid(downbeat, 0.0, qpb):
                self.meters.append(MeterChange(downbeat, numerator, denominator))
            return
        cur = self.meter_at(downbeat)
        if (cur.numerator, cur.denominator) == (numerator, denominator) and \
                _on_grid(downbeat, cur.beat, cur.quarters_per_bar):
            return                                        # already consistent
        keep = [m for m in self.meters if abs(m.beat - downbeat) > EPS]
        keep.append(MeterChange(downbeat, numerator, denominator))
        self.meters = _normalise(keep)

    def replace_meters(self, start: float, end: float, changes: list[MeterChange]) -> None:
        """A heard stretch [start, end) is authoritative for the meter changes inside it."""
        if self._heard_meter:
            self.meters = _normalise([m for m in self.meters if not (start + EPS < m.beat < end - EPS)])
        for c in changes:
            self.set_meter(c.beat, c.numerator, c.denominator)

    # ------------------------------------------------------------ bars
    def _bars_before(self, beat: float) -> float:
        """Bars (fractional) from ppq 0 to `beat`, walking the meter map."""
        bars = 0.0
        for i, m in enumerate(self.meters):
            nxt = self.meters[i + 1].beat if i + 1 < len(self.meters) else math.inf
            if beat <= m.beat:
                break
            if beat < nxt:
                bars += (beat - m.beat) / m.quarters_per_bar
                break
            # a bar cut short by the next change still counts as one bar
            bars += math.ceil((nxt - m.beat) / m.quarters_per_bar - 1e-4)
        return bars

    def _bar_offset(self) -> float:
        beat, label = self.bar_anchor
        return label - 1 - self._bars_before(beat)

    def beat_to_bar(self, beat: float) -> float:
        """1-indexed, fractional bar number at `beat`, as the DAW ruler shows it."""
        return self._bars_before(beat) + 1 + self._bar_offset()

    def bar_to_beat(self, bar: float) -> float:
        target = bar - 1 - self._bar_offset()     # bars from ppq 0
        if target <= 0:
            m = self.meters[0]
            return target * m.quarters_per_bar
        bars = 0.0
        for i, m in enumerate(self.meters):
            nxt = self.meters[i + 1].beat if i + 1 < len(self.meters) else math.inf
            span = math.ceil((nxt - m.beat) / m.quarters_per_bar - 1e-4) if nxt < math.inf else math.inf
            if bars + span > target + EPS or nxt == math.inf:
                return m.beat + (target - bars) * m.quarters_per_bar
            bars += span
        return self.meters[-1].beat  # unreachable

    def bar_start(self, beat: float) -> float:
        m = self.meter_at(beat)
        n = math.floor((beat - m.beat) / m.quarters_per_bar + EPS)
        return m.beat + n * m.quarters_per_bar

    def next_bar_start(self, beat: float) -> float:
        m = self.meter_at(beat)
        start = self.bar_start(beat)
        nxt = start + m.quarters_per_bar
        later = [c.beat for c in self.meters if beat + EPS < c.beat < nxt - EPS]
        return min(later) if later else nxt

    def anchor_bar(self, downbeat: float, label: float) -> None:
        """The DAW says the bar starting at `downbeat` is called `label`."""
        self.bar_anchor = (downbeat, label)

    # ------------------------------------------------------------ tempo
    def tempo_at(self, beat: float) -> float:
        i = bisect.bisect_right([t[0] for t in self.tempos], beat + EPS) - 1
        return self.tempos[max(0, i)][1]

    def set_tempo(self, beat: float, bpm: float) -> None:
        if abs(self.tempo_at(beat) - bpm) < 1e-3:
            return
        self.tempos = sorted([t for t in self.tempos if abs(t[0] - beat) > EPS] + [(round(beat, 6), bpm)])
        if self.tempos[0][0] > EPS:
            self.tempos.insert(0, (0.0, self.tempos[0][1]))

    def replace_tempos(self, start: float, end: float, points: list[tuple[float, float]]) -> None:
        before = self.tempo_at(start)
        self.tempos = [t for t in self.tempos if not (start + EPS < t[0] < end - EPS)] or [(0.0, before)]
        for beat, bpm in points:
            self.set_tempo(beat, bpm)
        # collapse repeats
        out: list[tuple[float, float]] = []
        for t in sorted(self.tempos):
            if out and abs(out[-1][1] - t[1]) < 1e-3:
                continue
            out.append(t)
        self.tempos = out

    def beat_to_seconds(self, beat: float) -> float:
        secs, i = 0.0, 0
        pts = self.tempos
        while i < len(pts):
            b0, bpm = pts[i]
            b1 = pts[i + 1][0] if i + 1 < len(pts) else math.inf
            if beat <= b1:
                return self.seconds_offset + secs + (beat - b0) * 60 / bpm
            secs += (b1 - b0) * 60 / bpm
            i += 1
        return self.seconds_offset + secs

    def seconds_to_beat(self, seconds: float) -> float:
        t = seconds - self.seconds_offset
        secs = 0.0
        for i, (b0, bpm) in enumerate(self.tempos):
            b1 = self.tempos[i + 1][0] if i + 1 < len(self.tempos) else math.inf
            span = (b1 - b0) * 60 / bpm
            if t <= secs + span:
                return b0 + (t - secs) * bpm / 60
            secs += span
        return self.tempos[-1][0]

    # ------------------------------------------------------------ serialisation
    def to_dict(self) -> dict:
        return {
            "tempos": self.tempos,
            "meters": [(m.beat, m.numerator, m.denominator) for m in self.meters],
            "bar_anchor": self.bar_anchor,
            "seconds_offset": self.seconds_offset,
            "heard_meter": self._heard_meter,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Timeline":
        return cls(
            tempos=[tuple(t) for t in d["tempos"]],
            meters=[MeterChange(*m) for m in d["meters"]],
            bar_anchor=tuple(d.get("bar_anchor", (0.0, 1.0))),
            seconds_offset=d.get("seconds_offset", 0.0),
            _heard_meter=d.get("heard_meter", True),
        )

    def describe(self) -> list[dict]:
        """Meter changes as bar numbers, for the language model."""
        return [{"bar": round(self.beat_to_bar(m.beat), 2), "meter": f"{m.numerator}/{m.denominator}"}
                for m in self.meters]


def _normalise(changes: list[MeterChange]) -> list[MeterChange]:
    """Sort, and drop entries that only continue the previous meter on its own grid."""
    out: list[MeterChange] = []
    for m in sorted(changes, key=lambda c: c.beat):
        if out and (out[-1].numerator, out[-1].denominator) == (m.numerator, m.denominator) \
                and _on_grid(m.beat, out[-1].beat, out[-1].quarters_per_bar):
            continue
        out.append(m)
    if not out or out[0].beat > EPS:
        first = out[0] if out else MeterChange(0.0, 4, 4)
        out.insert(0, MeterChange(0.0, first.numerator, first.denominator))
    return out


def _on_grid(beat: float, origin: float, qpb: float) -> bool:
    if beat < origin - EPS:
        return False
    r = (beat - origin) / qpb
    return abs(r - round(r)) < 1e-4
