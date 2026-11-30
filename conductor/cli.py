"""Offline stand-in for the app: load a MIDI file, type directions, get an edited MIDI file back.

    python -m conductor.cli score.mid
    > melody crescendo at bar 9
    > make that crescendo at the end bigger

Prints nothing unless the conductor needs to say something. Each edit is saved to
<score>_conducted.mid, which you can drag into Cubase to hear and inspect.
"""
from __future__ import annotations

import sys

import mido

from .capture import session_from_midi_file
from .engine import Conductor
from .model import Session


def save(session: Session, src: str, dst: str) -> None:
    """Rewrite the source file with the session's current CC lanes."""
    mid = mido.MidiFile(src)
    tpb = mid.ticks_per_beat
    for ti, track in enumerate(mid.tracks):
        tick, events = 0, []
        for msg in track:
            tick += msg.time
            if msg.type == "control_change" and f"file:{ti}:{msg.channel + 1}" in session.tracks \
                    and msg.control in session.tracks[f"file:{ti}:{msg.channel + 1}"].cc:
                continue
            if msg.type == "end_of_track":
                continue
            events.append((tick, msg))
        for tid, t in session.tracks.items():
            _, file_ti, ch = tid.split(":")
            if int(file_ti) != ti:
                continue
            for number, lane in t.cc.items():
                for beat, value in lane:
                    events.append((int(round(beat * tpb)),
                                   mido.Message("control_change", channel=int(ch) - 1, control=number, value=value)))
        events.sort(key=lambda e: e[0])
        new = mido.MidiTrack()
        last = 0
        for tick, msg in events:
            new.append(msg.copy(time=tick - last))
            last = tick
        mid.tracks[ti] = new
    mid.save(dst)


def main() -> None:
    src = sys.argv[1]
    dst = src.rsplit(".", 1)[0] + "_conducted.mid"
    session = session_from_midi_file(src)
    conductor = Conductor(session)
    for line in sys.stdin if not sys.stdin.isatty() else iter(lambda: input("> "), None):
        line = line.strip()
        if not line:
            continue
        result = conductor.handle(line)
        if result.message:
            print(result.message)
        if result.edits:
            save(session, src, dst)


if __name__ == "__main__":
    main()
