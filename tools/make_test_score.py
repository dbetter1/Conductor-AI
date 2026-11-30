"""Builds a 16-bar orchestral test score with traps for the melody finder.

Bars 1-8   melody in Flute + Violins 1 (octave doubling)
Bars 9-16  melody in Violins 1 alone; Violins 2 holds high sustained notes ABOVE it (trap)
Bars 13-14 Trumpet plays an independent countermelody (should trigger a question)
Celli      walking quarter notes the whole time (moving, but a bass line)
Bars 15-16 existing CC1 crescendo on every track (for "make that crescendo bigger")
"""
import math
import sys

import mido

TPB = 480
BAR = 4 * TPB

# (pitch offset from C, duration in eighths) - 8 eighths per bar
PHRASE_A = [  # bars 1-8
    [(7, 2), (9, 1), (11, 1), (12, 2), (11, 2)], [(9, 2), (7, 2), (4, 4)],
    [(5, 1), (7, 1), (9, 2), (7, 2), (5, 2)], [(4, 6), (2, 2)],
    [(7, 2), (9, 1), (11, 1), (12, 2), (14, 2)], [(16, 2), (14, 2), (12, 4)],
    [(11, 1), (12, 1), (14, 2), (11, 2), (9, 2)], [(7, 8)],
]
PHRASE_B = [  # bars 9-16
    [(12, 2), (11, 2), (9, 2), (11, 2)], [(12, 4), (14, 2), (16, 2)],
    [(17, 2), (16, 1), (14, 1), (12, 2), (11, 2)], [(9, 6), (7, 2)],
    [(9, 2), (11, 2), (12, 2), (14, 2)], [(16, 4), (14, 4)],
    [(12, 2), (14, 2), (16, 2), (17, 2)], [(19, 8)],
]
COUNTER = [[(4, 3), (2, 1), (0, 2), (2, 2)], [(4, 2), (7, 3), (5, 1), (4, 2)]]  # bars 13-14, trumpet


def events_from_phrase(bars, base, first_bar):
    out = []
    for b, notes in enumerate(bars):
        t = (first_bar - 1 + b) * BAR
        for offset, eighths in notes:
            out.append((t, base + offset, eighths * TPB // 2, 88))
            t += eighths * TPB // 2
    return out


def held(pitches_per_bar, first_bar, vel=70):
    return [((first_bar - 1 + i) * BAR, p, BAR, vel) for i, p in enumerate(pitches_per_bar)]


def cc_lane(existing_cresc=True):
    """CC1 around 60 with natural wiggle, crescendo 60 -> 90 over bars 15-16. CC11 flat at 100."""
    events = [(0, 11, 100)]
    for step in range(16 * 16):              # every 16th note
        tick = step * TPB // 4
        bar = tick / BAR + 1
        v = 60 + 3 * math.sin(step / 5)
        if existing_cresc and bar >= 15:
            v = 60 + 30 * (bar - 15) / 2
        events.append((tick, 1, int(round(v))))
    return events


def write(path):
    mid = mido.MidiFile(ticks_per_beat=TPB)
    tracks = {
        "Flute": events_from_phrase(PHRASE_A, 72 + 12, 1),
        "Violins 1": events_from_phrase(PHRASE_A, 72, 1) + events_from_phrase(PHRASE_B, 72, 9),
        "Violins 2": held([64, 65, 64, 62, 64, 65, 64, 62], 1) + held([88, 89, 86, 84], 9) + held([67, 69, 67, 67], 13),
        "Violas": held([60, 60, 57, 59, 60, 60, 57, 55, 60, 62, 60, 59, 60, 62, 60, 59], 1),
        "Celli": [(i * TPB, [48, 52, 55, 52][i % 4], TPB, 80) for i in range(64)],
        "Horns": held([67, 65, 64, 67, 67, 65, 64, 67, 67, 65, 64, 67, 64, 67, 67, 67], 1),
        "Trumpet": events_from_phrase(COUNTER, 72, 13),
        "Timpani": [(i * TPB // 2, 43, TPB // 2, 70) for i in range(16 * 8)],
    }
    meta = mido.MidiTrack()
    meta.append(mido.MetaMessage("time_signature", numerator=4, denominator=4, time=0))
    meta.append(mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(100), time=0))
    mid.tracks.append(meta)
    for ch, (name, notes) in enumerate(tracks.items()):
        msgs = []
        for start, pitch, dur, vel in notes:
            msgs.append((start, 1, mido.Message("note_on", channel=ch, note=pitch, velocity=vel)))
            msgs.append((start + dur, 0, mido.Message("note_off", channel=ch, note=pitch, velocity=0)))
        for tick, cc, val in cc_lane():
            msgs.append((tick, 2, mido.Message("control_change", channel=ch, control=cc, value=val)))
        msgs.sort(key=lambda m: (m[0], m[1]))
        track = mido.MidiTrack()
        track.append(mido.MetaMessage("track_name", name=name, time=0))
        last = 0
        for tick, _, msg in msgs:
            track.append(msg.copy(time=tick - last))
            last = tick
        mid.tracks.append(track)
    mid.save(path)


if __name__ == "__main__":
    write(sys.argv[1] if len(sys.argv) > 1 else "test_score.mid")
