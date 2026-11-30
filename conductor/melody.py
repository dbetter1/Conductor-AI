"""Finding who carries the melody.

Works bar by bar, so a melody handed from flute to violins mid-phrase is followed.
For each bar:
  1. Score every pitched track on how melodic it is there: moving notes, varied pitch, register.
     Sustained pads score low even when they sit on top of the texture.
  2. The best-scoring track is the lead.
  3. Tracks that play the same rhythm on the same pitch classes (unisons, octave doublings)
     join the lead.
  4. If a different, independent line scores almost as high, the bar is ambiguous
     (melody vs. countermelody) and we ask instead of guessing.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .model import Note, Session, Track

ONSET_TOLERANCE = 0.08     # beats
DOUBLING_MATCH = 0.7       # share of matching onsets/pitch classes to count as a doubling
AMBIGUITY_RATIO = 0.85     # runner-up score / lead score above this -> ask


@dataclass
class MelodySegment:
    track_id: str
    start: float
    end: float


@dataclass
class MelodyResult:
    segments: list[MelodySegment] = field(default_factory=list)
    ambiguous: list[tuple[int, list[str], list[str]]] = field(default_factory=list)  # (bar, line A ids, line B ids)

    @property
    def track_ids(self) -> list[str]:
        seen: list[str] = []
        for s in self.segments:
            if s.track_id not in seen:
                seen.append(s.track_id)
        return seen


def _top_line(notes: list[Note]) -> list[Note]:
    """Reduce chords to their top note, so divisi/double-stops behave like one line."""
    by_onset: dict[float, Note] = {}
    for n in notes:
        key = round(n.start / ONSET_TOLERANCE)
        if key not in by_onset or n.pitch > by_onset[key].pitch:
            by_onset[key] = n
    return sorted(by_onset.values(), key=lambda n: n.start)


def _features(line: list[Note], start: float, end: float) -> dict:
    length = end - start
    onsets = [n for n in line if start <= n.start < end]
    sounding_time = sum(min(n.end, end) - max(n.start, start) for n in line)
    return {
        "onset_rate": len(onsets) / length,
        "pitch_variety": len({n.pitch for n in onsets}),
        "height": sum(n.pitch for n in line) / len(line),
        "coverage": min(1.0, sounding_time / length),
    }


def _score(f: dict, max_height: float, min_height: float) -> float:
    span = max(1.0, max_height - min_height)
    height = (f["height"] - min_height) / span
    movement = min(f["onset_rate"], 3.0) / 3.0          # cap at ~eighth notes in 4/4
    variety = min(f["pitch_variety"], 5) / 5
    if f["onset_rate"] == 0:                            # sustained through the bar: not melodic here
        return 0.1 * height
    return 0.40 * movement + 0.30 * variety + 0.30 * height


def _is_doubling(a: list[Note], b: list[Note], start: float, end: float) -> bool:
    on_a = [n for n in a if start <= n.start < end]
    on_b = [n for n in b if start <= n.start < end]
    if not on_a or not on_b:
        return False
    matched = 0
    pc_matched = 0
    for n in on_a:
        partner = next((m for m in on_b if abs(m.start - n.start) <= ONSET_TOLERANCE), None)
        if partner:
            matched += 1
            if partner.pitch % 12 == n.pitch % 12:
                pc_matched += 1
    rhythm = matched / max(len(on_a), len(on_b))
    # one shared downbeat (a held chord tone) is not a doubling; a doubled line shares a rhythm
    return rhythm >= DOUBLING_MATCH and matched >= 2 and pc_matched / matched >= DOUBLING_MATCH


def find_melody(session: Session, start: float, end: float, among: list[str] | None = None) -> MelodyResult:
    """Return which tracks carry the melody in [start, end), bar by bar."""
    tl = session.timeline
    candidates: list[Track] = [
        t for t in session.tracks.values()
        if not t.is_percussion and (among is None or t.id in among)
    ]
    result = MelodyResult()
    bar_start = start
    while bar_start < end - 1e-9:
        bar_end = min(end, tl.next_bar_start(bar_start))
        lines = {t.id: _top_line(t.notes_in(bar_start, bar_end)) for t in candidates}
        lines = {k: v for k, v in lines.items() if v}
        if lines:
            feats = {k: _features(v, bar_start, bar_end) for k, v in lines.items()}
            hi = max(f["height"] for f in feats.values())
            lo = min(f["height"] for f in feats.values())
            scores = {k: _score(f, hi, lo) for k, f in feats.items()}
            ranked = sorted(scores, key=scores.get, reverse=True)
            lead = ranked[0]
            group = [lead] + [k for k in ranked[1:] if _is_doubling(lines[lead], lines[k], bar_start, bar_end)]
            # an independent line almost as melodic as the lead -> ambiguous
            rivals = [k for k in ranked[1:] if k not in group and scores[k] >= AMBIGUITY_RATIO * scores[lead]
                      and feats[k]["onset_rate"] > 0]
            if rivals and scores[lead] > 0.2:
                rival = rivals[0]
                rival_group = [rival] + [k for k in ranked if k not in group and k != rival
                                         and _is_doubling(lines[rival], lines[k], bar_start, bar_end)]
                result.ambiguous.append((int(tl.beat_to_bar(bar_start) + 1e-6), group, rival_group))
            for tid in group:
                _extend(result.segments, tid, bar_start, bar_end)
        bar_start = bar_end
    return result


def _extend(segments: list[MelodySegment], tid: str, start: float, end: float) -> None:
    """Merge consecutive bars for the same track into one segment."""
    for s in segments:
        if s.track_id == tid and abs(s.end - start) < 1e-9:
            s.end = end
            return
    segments.append(MelodySegment(tid, start, end))
