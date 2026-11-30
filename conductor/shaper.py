"""Turning an Intent into new CC1 / CC11 curves.

Edits are relative: the player's existing curve, with its small natural movements, is kept,
and the change is layered on top of it. Nothing gets flattened into a straight ruler line.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .model import Session, Track

GRID = 0.125                 # beats between written CC points (32nd notes)
LEAD_IN = 1.0                # beats to ease into an edit
TAIL = 1.0                   # beats to ease back to the original curve
CC_WEIGHTS = {1: 1.0, 11: 0.5}   # CC1 (dynamics) takes the full change, CC11 (expression) half
CC_DEFAULTS = {1: 64, 11: 100}   # assumed value when a lane has no data yet
FLOOR = 12                   # never fade a line all the way to silence


@dataclass
class Edit:
    track_id: str
    cc: int
    start: float              # punch-in (beats)
    end: float                # punch-out (beats)
    events: list[tuple[float, int]]


def _clamp(v: float) -> int:
    return max(0, min(127, int(round(v))))


def _ease(x: float) -> float:
    """Crescendo shape: starts gently, builds toward the end, like players actually do it."""
    x = max(0.0, min(1.0, x))
    return x ** 1.4


def _grid(start: float, end: float) -> list[float]:
    n = max(1, int(math.ceil((end - start) / GRID)))
    return [start + i * (end - start) / n for i in range(n + 1)]


def _dedupe(events: list[tuple[float, int]]) -> list[tuple[float, int]]:
    out: list[tuple[float, int]] = []
    for i, (b, v) in enumerate(events):
        if out and out[-1][1] == v and i != len(events) - 1:
            continue
        out.append((round(b, 4), v))
    return out


def _write(track: Track, cc: int, start: float, end: float, new_value) -> Edit:
    """Sample new_value(beat, old) over [start, end], easing in before and back out after."""
    default = CC_DEFAULTS.get(cc, 64)
    old_at = lambda b: track.cc_at(cc, b, default)
    p_in, p_out = max(0.0, start - LEAD_IN), end + TAIL
    off_in = new_value(start, old_at(start)) - old_at(start)
    off_out = new_value(end, old_at(end)) - old_at(end)
    events = []
    for b in _grid(p_in, p_out):
        if b < start:
            v = old_at(b) + off_in * (b - p_in) / max(1e-9, start - p_in)
        elif b > end:
            v = old_at(b) + off_out * (1 - (b - end) / TAIL)
        else:
            v = new_value(b, old_at(b))
        events.append((b, _clamp(v)))
    events.append((p_out, _clamp(track.cc_at(cc, p_out, default))))
    return Edit(track.id, cc, p_in, p_out, _dedupe(events))


def shape(session: Session, track_ids: list[str], spans: dict[str, list[tuple[float, float]]],
          action: str, amount: float, start: float, end: float) -> list[Edit]:
    """spans: per track, the parts of [start, end) it should be edited in (whole range unless melody-only)."""
    edits: list[Edit] = []
    for tid in track_ids:
        track = session.track(tid)
        for cc, weight in CC_WEIGHTS.items():
            default = CC_DEFAULTS.get(cc, 64)
            a = amount * 127 * weight
            for s0, s1 in spans.get(tid, [(start, end)]):
                old_vals = [track.cc_at(cc, b, default) for b in _grid(s0, s1)]
                hi, lo = max(old_vals), min(old_vals)

                if action == "crescendo":
                    # global ramp across the whole request, so a melody handed between
                    # instruments keeps one continuous crescendo
                    dip = max(0.0, hi + a - 127)     # no headroom: start lower instead of clipping
                    fn = lambda b, old, a=a, dip=dip: old - dip + a * _ease((b - start) / (end - start))
                elif action == "decrescendo":
                    lift = max(0.0, FLOOR - (lo - a))
                    fn = lambda b, old, a=a, lift=lift: old + lift - a * _ease((b - start) / (end - start))
                elif action == "louder":
                    fn = lambda b, old, a=a: old + a
                elif action == "softer":
                    fn = lambda b, old, a=a: max(FLOOR, old - a) if old > FLOOR else old
                elif action in ("bigger", "smaller"):
                    base = track.cc_at(cc, s0, default)
                    factor = 1 + 2 * amount if action == "bigger" else max(0.1, 1 - 1.5 * amount)
                    peak = base + (hi - base) * factor
                    floor = base + (lo - base) * factor
                    shift = -(peak - 127) if peak > 127 else (FLOOR - floor if floor < FLOOR and action == "bigger" else 0)
                    fn = lambda b, old, base=base, f=factor, sh=shift: base + (old - base) * f + sh
                else:
                    raise ValueError(action)
                edits.append(_write(track, cc, s0, s1, fn))
    return edits


def find_existing_shape(session: Session, track_ids: list[str], window: tuple[float, float]) -> tuple[float, float] | None:
    """Find the clearest existing swell or fade (CC1, averaged across tracks) inside window."""
    lo, hi = window
    tracks = [session.track(t) for t in track_ids if 1 in session.track(t).cc]
    if not tracks:
        return None
    beats = [lo + i * 0.25 for i in range(int((hi - lo) / 0.25) + 1)]
    curve = [sum(t.cc_at(1, b) for t in tracks) / len(tracks) for b in beats]
    # split into runs of rising / falling, ignoring tiny wiggles
    best, best_size = None, 0.0
    i = 0
    while i < len(curve) - 1:
        direction = 0
        j = i
        while j < len(curve) - 1:
            step = curve[j + 1] - curve[j]
            d = 1 if step > 0.5 else -1 if step < -0.5 else 0
            if d and direction and d != direction:
                break
            if d:
                direction = direction or d
            j += 1
        size = abs(curve[j] - curve[i])
        if size > best_size:
            best, best_size = (beats[i], beats[j]), size
        i = max(j, i + 1)
    return best if best_size >= 8 else None
