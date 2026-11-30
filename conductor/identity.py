"""Which DAW track is behind each source, and what it is called.

Names come from whichever branch knows best, in this order:
  1. The composer's own overrides (tracks.json), if any.
  2. Conductor Link, when the instance sits on the track itself: the host tells the plugin the
     track's name and colour (VST3 IInfoListener, AU context name). On the master or a bus, the
     host name is the bus's, so it never names a track.
  3. The hands, for hub instances that hear many tracks through MIDI sends: the MIDI Remote script
     reports every track's name and its activity meter. `ActivityLearner` matches each hub channel
     to the track whose meter moves when that channel plays. No setup, no asking, after a pass or two.
  4. Until then, a provisional name: "<hub track name> ch 3".
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field

from .capture import guess_section

BIN = 0.1               # seconds per activity bin
MIN_ACTIVE_BINS = 15    # evidence needed before we trust a match
MIN_SCORE = 0.6
MIN_MARGIN = 0.2


BUS_WORDS = ("stereo out", "master", "main out", "main bus", "mix bus", "mixbus", "output", "bus", "group", "submix", "stem")


def is_bus_name(name: str) -> bool:
    """A master, output or bus channel's name (Cubase "Stereo Out", Reaper "MASTER", Studio One "Main")."""
    n = name.strip().lower()
    return n in ("mix", "out", "main") or any(w in n for w in BUS_WORDS)


@dataclass
class Name:
    name: str
    section: str
    provisional: bool = False


class ActivityLearner:
    """Matches hub channels to DAW tracks by when they are active.

    Both sides are binned on the app's own clock: Link note activity per source track, and the hands'
    per-track meters. Over a pass, a hub channel and its real track light up in the same bins.
    """

    def __init__(self):
        self.sources: dict[str, set[int]] = {}
        self.tracks: dict[int, set[int]] = {}
        self._sounding: dict[str, dict[int, float]] = {}     # tid -> key -> since (seconds)
        self.observed: set[int] = set()                      # bins during playback

    @staticmethod
    def _bin(t: float) -> int:
        return int(t / BIN)

    def playing(self, t: float) -> None:
        self.observed.add(self._bin(t))

    def note(self, tid: str, key: int, on: bool, t: float) -> None:
        snd = self._sounding.setdefault(tid, {})
        bins = self.sources.setdefault(tid, set())
        if on:
            snd[key] = t
            bins.add(self._bin(t))
        else:
            since = snd.pop(key, None)
            if since is not None:
                bins.update(range(self._bin(since), self._bin(t) + 1))

    def meter(self, index: int, level: float, t: float) -> None:
        if level > 0.02:
            self.tracks.setdefault(index, set()).add(self._bin(t))

    def matches(self) -> dict[str, int]:
        """Confident source -> track index matches (one track per source, best first)."""
        scored = []
        for tid, a in self.sources.items():
            a = a & self.observed if self.observed else a
            if len(a) < MIN_ACTIVE_BINS:
                continue
            ranked = sorted(((len(a & b) / math.sqrt(len(a) * len(b)), idx)
                             for idx, b in self.tracks.items() if b), reverse=True)
            if not ranked:
                continue
            best, idx = ranked[0]
            runner = ranked[1][0] if len(ranked) > 1 else 0.0
            if best >= MIN_SCORE and best - runner >= MIN_MARGIN:
                scored.append((best, tid, idx))
        out: dict[str, int] = {}
        taken: set[int] = set()
        for _, tid, idx in sorted(scored, reverse=True):
            if idx not in taken:
                out[tid] = idx
                taken.add(idx)
        return out


@dataclass
class Identity:
    overrides: dict[str, dict] = field(default_factory=dict)
    learned: dict[str, int] = field(default_factory=dict)          # tid -> hands track index
    hands_names: dict[int, str] = field(default_factory=dict)      # hands track index -> name
    learner: ActivityLearner = field(default_factory=ActivityLearner)

    @classmethod
    def load(cls, path: str | None) -> "Identity":
        if not path or not os.path.exists(path):
            return cls()
        with open(path) as f:
            data = json.load(f)
        return cls(overrides={t["id"]: t for t in data.get("tracks", []) if "id" in t})

    def name(self, tid: str, *, inline: bool, host_name: str | None, channels_seen: int) -> Name:
        if tid in self.overrides:
            o = self.overrides[tid]
            return Name(o["name"], o.get("section", guess_section(o["name"])))
        if tid in self.learned and self.learned[tid] in self.hands_names:
            nm = self.hands_names[self.learned[tid]]
            return Name(nm, guess_section(nm))
        if host_name and (inline or (channels_seen <= 1 and "conductor" not in host_name.lower()
                                     and not is_bus_name(host_name))):
            # the plugin sits on this very track (inline, or in front of its instrument)
            return Name(host_name, guess_section(host_name))
        ch = tid.rsplit(":", 1)[-1]
        return Name(f"{host_name or 'Conductor Link'} ch {ch}", "", provisional=True)

    def hands_index(self, tid: str, name: str) -> int | None:
        """The hands' index for a source track: learned, or by exact name."""
        if tid in self.learned:
            return self.learned[tid]
        hits = [i for i, n in self.hands_names.items() if n == name]
        return hits[0] if len(hits) == 1 else None

    def relearn(self) -> list[str]:
        """Adopt new confident matches. Returns the tids whose names changed."""
        changed = []
        for tid, idx in self.learner.matches().items():
            if tid not in self.overrides and self.learned.get(tid) != idx:
                self.learned[tid] = idx
                changed.append(tid)
        return changed
