# Conductor Link protocol (v1)

How the plugin (Conductor Link, inside the DAW) and the app talk. Python side:
`conductor/link/protocol.py`. C++ side: `plugin/Source/Protocol.h`. The reference behaviour of the
plugin's audio thread is `conductor/link/sim.py`, and `tests/test_link.py` pins it down.

## Transport

- TCP on `127.0.0.1`, port **47823** (override with `CONDUCTOR_LINK_PORT` on both sides).
- The app is the server. Every plugin instance is one connection, and it reconnects every second
  while the app isn't running. Nothing is buffered while it's disconnected.
- Frame: `u32 length` (counts the type byte and payload), `u8 type`, then the payload.
  Little-endian throughout. `str` is a `u16` byte count followed by UTF-8. `event` is
  `f64 ppq, u8 status, u8 data1, u8 data2` (11 bytes).
- Both sides skip frame types they don't know, so a newer plugin can talk to an older app and the
  other way round.

## Plugin → app

| type | name | payload | when |
|---|---|---|---|
| 0x01 | HELLO | u16 version, u64 uid, u8 role, f64 sample_rate, str host, str plugin_version, u8 face, u8 thru | on connect |
| 0x02 | TRACK | u8 has_name, str name, u32 argb (0 = unknown) | on connect, and when the host renames or recolours the track |
| 0x03 | TRANSPORT | u8 flags, f64 ppq, f64 bpm, f64 bar_start, u16 num, u16 den, f64 loop_start, f64 loop_end, f64 seconds | at each segment start, when any of flags/bpm/bar_start/meter change (so at least once per bar while playing), and while stopped when the cursor moves (at most every 50 ms) |
| 0x04 | SEG_BEGIN | u32 seg, f64 start_ppq | playback starts, or resumes after a jump |
| 0x05 | EVENTS | u16 count, count × event | MIDI that reached the plugin. Between SEG_BEGIN and SEG_END: part of the piece. Outside a segment: played while stopped ("live"), with ppq = cursor |
| 0x06 | SEG_END | u32 seg, f64 end_ppq, u8 flags (1 = lossy) | stop, or a jump (locate, cycle wrap, scrub) |
| 0x07 | WRITE_STATUS | u32 schedule, u8 state, f64 last_ppq, u32 sent, u32 remaining | a schedule was taken (0 waiting), started (1 writing), finished (2 done) or cancelled (3) |
| 0x08 | BYE | — | the instance is going away |
| 0x09 | TEMPO | f64 ppq, f64 bpm | the tempo changed inside a segment |

`flags`: 1 playing, 2 recording, 4 looping, 8 offline (export/render).
`role` says how tracks are told apart: 0 = hub (one track per MIDI channel: the effect on the
master or a bus, or the instrument), 1 = inline (the MIDI FX build in one track's MIDI path: all
it hears is that track).
`face` says which build it is: 0 instrument, 1 MIDI FX, 2 audio effect. All are "Conductor Link"
in the DAW. `thru` says whether MIDI that reaches the plugin also leaves it (see SET_THRU).
An older plugin sends neither: read them as instrument, thru off.

### Segments

A segment is one unbroken stretch of playback. The plugin tracks where the next block should
start (`ppq + samples × bpm / 60 / sample_rate`). If the host reports a position more than
**0.01 beat** away from that, the plugin ends the segment at the expected position and opens a
new one. Each event's ppq is `block_ppq + sample_offset × bpm / 60 / sample_rate`, so it's exact
to the sample.

The app treats each segment as authoritative for `[start, end)` on every track the instance
carries. For each one it replaces notes, all lanes, tempo and meter inside that range, and leaves
everything outside it alone. Rules, all in `conductor/model.py` and `conductor/hearing.py`:

- **Position grid.** Positions are snapped to a 1/3840-beat grid. DAWs store MIDI on 480, 960,
  1920 or 3840 PPQ grids, and sample stamping is accurate to well under half a step.
- **Chase.** Hosts send the current controller state when playback starts. A chased value that
  only repeats what is already stored isn't kept as an event.
- **Held notes.** A note-off with no note-on in the segment ends the latest earlier note on that
  key, provided that note was still sounding at the segment start. A note still held when the
  segment ends lasts at least to the segment end, or keeps its known length if it's the same note.
- **Silence.** If a track sent nothing for a whole segment but has data stored there, it was
  probably muted or soloed away, so its data is kept. It's only erased when the hands confirm the
  track was audible.
- **Unrecorded edits.** Lanes holding edits the DAW hasn't recorded yet are kept. This includes
  lanes being recorded right now, whose MIDI-thru echo arrives on the input.
- **Lossy segments.** A segment flagged lossy (the plugin's queue overflowed) is discarded.

### Tempo and meter

Hosts report tempo once per audio block. When it changes, the plugin places the change on the
coarsest grid point (bar of 4, 2, 1, ½, ¼, ⅛ or 1/16 beat) inside `(previous block start,
this block start]`, and sends TEMPO. `bar_start` is the host's own downbeat for the current bar,
so every bar heard confirms the meter map exactly.

## App → plugin

| type | name | payload |
|---|---|---|
| 0x81 | SCHEDULE | u32 id, u8 flags, f64 start, f64 end, u32 count, count × event |
| 0x82 | CANCEL | u32 id |
| 0x83 | REKEY | u64 new uid |
| 0x84 | WELCOME | u16 version |
| 0x85 | SET_THRU | u8 mode: 0 off, 1 on, 2 the plugin's own default |

**SCHEDULE** carries the final state of every lane the edit touches, across the whole punch
range `[start, end)`, with the value at punch-in stated outright. It never carries the edits as
deltas. With flag 1 (*only while recording*) the plugin emits nothing until the host is
recording. Then each event leaves the plugin's MIDI output at its exact sample. A new schedule
replaces the old one. The audio thread takes it from one of four preallocated slots, so it never
locks or allocates.

While the schedule writes, MIDI thru (if on) drops the incoming events in the lanes the
schedule writes, inside `[start, end)`, so only the new curve leaves the plugin; notes and other
lanes pass as usual. Each pass, locate or punch, the plugin starts from the first event at the
host's position, so a punch can be recorded again. It reports done once every event is out and
the playhead has passed `end`.

**SET_THRU.** By default thru is on wherever the plugin might sit in front of an instrument (the
MIDI FX build, and the effect outside Cubase/Nuendo), and off where its output is only recorded
(the instrument, and the effect in Cubase/Nuendo). The app can override it per instance.

**REKEY.** Each instance saves a random 64-bit id in the project, so the same track has the same
id next session. Duplicating a track copies that id. The app notices two live connections with the
same id and sends the newer one a fresh id. The plugin adopts it and marks its state dirty, so the
host saves it.

## Versioning

`HELLO.version` and `WELCOME.version` are both 1. Add fields only at the end of a payload, and add
frame types instead of changing existing ones.
