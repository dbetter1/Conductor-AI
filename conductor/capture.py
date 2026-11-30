"""Ears that are not the plugin: MIDI files (offline/testing) and the MIDI fallback listener.

The main ears are Conductor Link (see conductor/link/). This module covers:
  * session_from_midi_file: a standard MIDI file, with its tempo and meter maps, every event type.
  * MidiListener: fallback for hosts or setups without the plugin. Each DAW track sends its MIDI to
    a virtual port on its own channel, plus MIDI clock and Song Position Pointer. Positions come
    from counting clock ticks, so they are only accurate to 1/24 beat, and the meter is unknown.
    The app creates the port itself on macOS ("Conductor Listen"); no IAC setup is needed.
"""
from __future__ import annotations

import sys
import threading

import mido

from .hearing import Pass
from .model import Session, Track
from .timeline import Timeline

CLOCKS_PER_BEAT = 24  # MIDI clock resolution


def session_from_midi_file(path: str, track_map: dict[str, dict] | None = None) -> Session:
    """Load a standard MIDI file. Each (MIDI track, channel) pair becomes one Track."""
    mid = mido.MidiFile(path)
    tpb = mid.ticks_per_beat
    session = Session(timeline=Timeline())
    tl = session.timeline
    heard = Pass(0.0)
    names: dict[str, str] = {}
    end = 0.0
    for ti, mtrack in enumerate(mid.tracks):
        name = mtrack.name or f"Track {ti}"
        tick = 0
        for msg in mtrack:
            tick += msg.time
            beat = tick / tpb
            end = max(end, beat)
            if msg.type == "time_signature":
                tl.set_meter(beat, msg.numerator, msg.denominator)
            elif msg.type == "set_tempo":
                tl.set_tempo(beat, mido.tempo2bpm(msg.tempo))
            elif not msg.is_meta and hasattr(msg, "channel"):
                tid = f"file:{ti}:{msg.channel + 1}"
                names.setdefault(tid, name)
                status, *data = msg.bytes()
                heard.midi(tid, beat, status, data[0] if data else 0, data[1] if len(data) > 1 else 0)

    def make(tid: str) -> Track:
        info = (track_map or {}).get(tid, {})
        nm = info.get("name", names[tid])
        return Track(tid, nm, info.get("section", guess_section(nm)), channel=int(tid.rsplit(":", 1)[1]))

    heard.finish(session, end + 1e-3, make_track=make)
    session.playhead, session.last_pass = 0.0, None
    return session


def guess_section(name: str) -> str:
    n = f" {name.lower()} "
    table = {
        "woodwinds": ["flute", " fl ", "piccolo", "oboe", "clarinet", "bassoon", "cor anglais", "english horn"],
        "brass": ["horn", "trumpet", "tpt", "trombone", "tbn", "tuba", "cimbasso"],
        "strings": ["violin", "vln", "viola", "vla", "cello", " vc ", "bass", " cb ", "strings"],
        "percussion": ["timp", "perc", "drum", "cymbal", "snare", "taiko", "gong"],
        "keys": ["piano", "celesta", "harp", "organ"],
        "choir": ["choir", "soprano", "alto", "tenor", "chorus"],
    }
    for section, words in table.items():
        if any(w in n for w in words):
            return section
    return ""


_guess_section = guess_section   # old name


def open_listen_port(name: str, callback):
    """Our own virtual input on macOS/Linux; an existing port of that name on Windows."""
    if sys.platform != "win32":
        return mido.open_input(name, virtual=True, callback=callback)
    return mido.open_input(name, callback=callback)


class MidiListener:
    """Fallback ears over a virtual MIDI port, locked to MIDI clock + Song Position Pointer.

    Every pass (transport start -> stop) replaces what was stored for that region, so the
    conductor always reflects the latest take or edit.
    """

    def __init__(self, session: Session, track_map: dict[str, dict] | None, port_names: list[str],
                 on_pass=None, lock: threading.Lock | None = None, on_clock=None):
        self.session = session
        # no map: every channel of every listen port is a track, named "<port> ch N" until renamed
        self.track_map = track_map if track_map is not None else {
            f"{p}:{ch}": {"name": f"{p} ch {ch}"} for p in port_names for ch in range(1, 17)}
        self.on_clock = on_clock
        self.port_names = port_names
        self.on_pass = on_pass
        self.position = 0.0          # beats
        self.playing = False
        self._pass: Pass | None = None
        self._lock = lock or threading.Lock()
        self._ports = []

    def start(self) -> None:
        for name in self.port_names:
            self._ports.append(open_listen_port(name, lambda m, p=name: self._on_message(p, m)))

    def stop(self) -> None:
        for p in self._ports:
            p.close()

    def _on_message(self, port: str, msg: mido.Message) -> None:
        if self.on_clock and msg.type in ("songpos", "clock", "start", "continue", "stop"):
            self.on_clock(msg)
        with self._lock:
            if msg.type == "songpos":            # Song Position Pointer: 16th notes
                if self.playing:                  # a jump while playing ends the pass
                    self._end_pass()
                    self.playing = True
                    self._pass = Pass(msg.pos / 4)
                self.position = msg.pos / 4
            elif msg.type == "clock" and self.playing:
                self.position += 1 / CLOCKS_PER_BEAT
            elif msg.type in ("start", "continue"):
                if msg.type == "start":
                    self.position = 0.0
                self.playing = True
                self._pass = Pass(self.position)
            elif msg.type == "stop":
                self._end_pass()
            elif hasattr(msg, "channel") and self.playing and self._pass:
                tid = f"{port}:{msg.channel + 1}"
                if tid in self.track_map:
                    status, *data = msg.bytes()
                    self._pass.midi(tid, self.position, status, data[0] if data else 0,
                                    data[1] if len(data) > 1 else 0)

    def _end_pass(self) -> None:
        self.playing = False
        p, self._pass = self._pass, None
        if p is None:
            return

        def make(tid: str) -> Track:
            info = self.track_map[tid]
            return Track(tid, info["name"], info.get("section", guess_section(info["name"])),
                         channel=int(tid.rsplit(":", 1)[1]))

        heard_ids = [t for t in self.track_map if t in self.session.tracks]
        changed = p.finish(self.session, self.position, make_track=make, known=lambda: heard_ids)
        if self.on_pass:
            self.on_pass(changed)


LiveCapture = MidiListener   # old name
