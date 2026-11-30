"""The conductor: one direction in, CC edits out. Says something only when it has to."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .intent import Intent, Interpreter
from .melody import find_melody
from .model import Session
from .shaper import Edit, find_existing_shape, shape

DEFAULT_SPAN_BARS = 2


@dataclass
class Result:
    edits: list[Edit] = field(default_factory=list)
    message: str | None = None        # None = silent success


class Conductor:
    def __init__(self, session: Session, interpreter: Interpreter | None = None):
        self.session = session
        self.interpreter = interpreter or Interpreter()
        self._pending: tuple[Intent, tuple[float, float], list[str], dict] | None = None

    # ---------------------------------------------------------------- public
    def handle(self, text: str) -> Result:
        if self._pending:
            answered = self._answer_pending(text)
            if answered is not None:
                return answered
        intent = self.interpreter.interpret(text, self.session.describe())
        if intent.question:
            return Result(message=intent.question)
        return self._run(intent)

    # ---------------------------------------------------------------- steps
    def _run(self, intent: Intent) -> Result:
        s = self.session
        pool = self._target_pool(intent)
        if isinstance(pool, Result):
            return pool

        rng = self._resolve_range(intent, pool)
        if isinstance(rng, Result):
            return rng
        start, end = rng

        spans: dict[str, list[tuple[float, float]]] = {}
        if intent.target == "melody":
            mel = find_melody(s, start, end, among=pool)
            if not mel.segments:
                return Result(message="Nothing is playing there.")
            if mel.ambiguous:
                bar, line_a, line_b = mel.ambiguous[0]
                self._pending = (intent, (start, end), [line_a, line_b], _spans(mel.segments))
                return Result(message=f"Two lines at bar {bar}: {self._names(line_a)} and {self._names(line_b)}. Which one, or both?")
            spans = _spans(mel.segments)
            track_ids = list(spans)
        else:
            track_ids = [t for t in pool if s.track(t).notes_in(start, end)]
            if not track_ids:
                return Result(message="Nothing is playing there.")
        return self._apply(intent, track_ids, spans, start, end)

    def _apply(self, intent, track_ids, spans, start, end) -> Result:
        edits = shape(self.session, track_ids, spans, intent.action, intent.amount, start, end)
        for e in edits:  # keep our copy of the piece in step with what gets written
            self.session.track(e.track_id).replace_cc(e.cc, e.start, e.end, e.events)
        return Result(edits=edits)

    def _target_pool(self, intent: Intent) -> list[str] | Result:
        s = self.session
        pitched = [t.id for t in s.tracks.values() if not t.is_percussion]
        if intent.target == "tracks":
            missing = [t for t in intent.track_ids if t not in s.tracks]
            if missing or not intent.track_ids:
                return Result(message="I can't find that instrument in the track map.")
            return intent.track_ids
        if intent.target == "section":
            ids = [t.id for t in s.tracks.values() if t.section in intent.sections]
            if not ids:
                return Result(message=f"No {' or '.join(intent.sections)} tracks are mapped.")
            return ids
        return pitched  # melody and all

    def _resolve_range(self, intent: Intent, pool: list[str]) -> tuple[float, float] | Result:
        s, tl = self.session, self.session.timeline
        if intent.range_kind == "bars" and intent.start_bar is not None:
            end_bar = intent.end_bar if intent.end_bar is not None else intent.start_bar + DEFAULT_SPAN_BARS - 1
            window = (tl.bar_to_beat(intent.start_bar), tl.bar_to_beat(end_bar + 1))
        elif intent.range_kind == "end":
            last = s.length_bars
            span = 4 if intent.action in ("bigger", "smaller") else DEFAULT_SPAN_BARS
            window = (tl.bar_to_beat(max(1, last - span + 1)), tl.bar_to_beat(last + 1))
        elif s.cycle:
            window = s.cycle
        elif s.playhead > 0:
            # "here": the bars leading into where the composer stopped
            stop_bar = math.ceil(tl.beat_to_bar(s.playhead) - 1e-6)
            window = (max(0.0, tl.bar_to_beat(stop_bar - DEFAULT_SPAN_BARS)), tl.bar_to_beat(stop_bar))
        else:
            return Result(message="Where? Give me a bar number.")

        if intent.action in ("bigger", "smaller"):
            pad = 2 * tl.meter_at(window[0]).quarters_per_bar
            found = find_existing_shape(s, pool, window if intent.range_kind != "here" else
                                        (max(0, window[0] - pad), window[1] + pad))
            if not found:
                return Result(message="I don't see a swell or fade there to change.")
            return found
        return window

    # ---------------------------------------------------------------- clarification
    def _answer_pending(self, text: str) -> Result | None:
        intent, (start, end), lines, spans = self._pending
        self._pending = None
        t = text.lower().strip()
        if any(w in t.split() for w in ("both", "all", "everyone", "each")):
            chosen_lines = lines
        else:
            chosen_lines = [line for line in lines
                            if any(self.session.track(i).name.lower() in t or
                                   self.session.track(i).name.lower().split()[0] in t for i in line)]
        if not chosen_lines:
            return None   # not an answer: treat it as a new direction
        chosen = [i for line in chosen_lines for i in line]
        # the composer pointed at these lines, so they get the whole range
        return self._apply(intent, chosen, {i: [(start, end)] for i in chosen}, start, end)

    def _names(self, ids: list[str]) -> str:
        names = [self.session.track(i).name for i in ids]
        return names[0] if len(names) == 1 else f"{names[0]} (with {', '.join(names[1:])})"


def _spans(segments) -> dict[str, list[tuple[float, float]]]:
    out: dict[str, list[tuple[float, float]]] = {}
    for seg in segments:
        out.setdefault(seg.track_id, []).append((seg.start, seg.end))
    return out
