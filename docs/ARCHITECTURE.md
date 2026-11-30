# Conductor architecture: the hybrid

Three branches, each gathering what it can get best. The app holds them together.

```
 DAW ───────────────────────────────────────────────────────────────┐
 │  tracks ──MIDI send (1 ch each)──▶ Conductor Link on Stereo Out   │
 │  armed tracks ◀──record its MIDI out──┘     │ ▲                   │
 │                                              │ │ TCP 127.0.0.1    │
 │  MIDI Remote script (hands) ◀─SysEx/MMC─┐    │ │ :47823           │
 └─────────────────────────────────────────┼────┼─┼──────────────────┘
                                           │    ▼ │
                          "Conductor Hands"│  Conductor app (one text box)
                          virtual MIDI port└─▶ session · timeline · naming · brain · writer
```

## Where Conductor Link goes

It is one plugin, called Conductor Link in every DAW, and the same code everywhere. DAWs list
effects, instruments and MIDI effects in separate menus, and a plugin file can only appear in one
of them, so it is built once per menu. Each build works out where it is and behaves accordingly:

| Build | Slot | Formats | MIDI thru |
|---|---|---|---|
| Conductor Link | audio effect: the master, a bus, any insert. Audio passes through untouched | VST3, AU | off in Cubase/Nuendo, on elsewhere |
| Conductor Link (MIDI FX) | a track's MIDI FX slot (Logic) | AU | on |
| Conductor Link (instrument) | Cubase's instrument rack, if a setup can't send MIDI to an insert | VST3 | off |

**What no plugin can do.** A plugin only receives the MIDI the DAW routes to it. MIDI never
reaches the master bus on its own: by the time sound gets there it is mixed audio, and no plugin
format (VST3, AU, AAX, CLAP) lets a plugin look into other tracks. So on the master, Conductor
Link knows the timeline exactly with no setup, and it hears every track the DAW sends MIDI to it.
How a track sends it MIDI is the DAW's business, and it differs per DAW (below).

**How many tracks.** One instance tells tracks apart by MIDI channel, so it hears 16. A bigger
template stacks more instances on the master (or puts one on each section bus); the app joins
them up. Several MIDI ports per instance (Cubase supports them) would raise that, but JUCE has a
single MIDI port per plugin, so that is a later, deeper change.

**MIDI thru** is whether the MIDI the plugin hears also leaves it. It is on wherever the plugin
might sit in front of an instrument, so it never silences a track. It is off where the plugin's
output is only ever recorded, so nothing echoes back into a track. While a schedule writes, thru
drops the old events in the lanes being written, so only the new curve leaves the plugin. The app
can override thru per instance.

## Who gathers what

| Information | Best source | Why there | Fallback |
|---|---|---|---|
| Notes: pitch, velocity, release velocity, channel, exact start and end | **Link** | sample-stamped in the audio engine | MIDI listener (1/24 beat) |
| All 128 CCs, pitch bend, channel pressure, poly pressure, program changes | **Link** | same | MIDI listener |
| Playhead, play / record / loop state, loop points | **Link** | every audio block | MIDI clock + SPP (no loop or record state) |
| Tempo map | **Link** | host tempo per block, changes snapped to the grid | none (clock rate only) |
| Meter map and bar grid | **Link** | the host's own downbeat of every bar heard | none |
| Bar *numbers* as the DAW shows them (bar offset, unheard earlier changes) | **Hands** | the DAW's time display text, paired with Link's ppq while stopped | count from ppq 0 |
| Project seconds | **Link** | host time at ppq | tempo map |
| Which stretches have been heard, and when | **Link** | segments: unbroken playback, ended by stop or jump | clock start/stop |
| A track's name and colour, when Link sits on that track | **Link** | VST3 IInfoListener, AU context name. A master or bus name ("Stereo Out") never names a track | |
| The whole track list: names, order, arm / mute / solo / selected | **Hands** | only the DAW's control API knows | `tracks.json` |
| Which hub channel is which track | **App** | matches Link's note activity to the hands' per-track meters (`identity.py`) | `tracks.json` |
| Whether a silent track was muted or truly emptied | **Hands** | mute/solo state | keep the data (safe) |
| Writing CC (or any lane) into the part | **Link** | the edit is uploaded ahead, then emitted at its exact sample while the host records | MIDI writer on "Conductor Write" (clock-locked) |
| Arming tracks, punch range, running the record pass | **Hands** | MIDI Remote commands + MMC locate | the composer, prompted by one line |
| The whole piece over time, across sessions | **App** | merges every pass; saves per Link instance | |

## Everything needed to edit any part, anywhere, for any length

`conductor/model.py` keeps all of it, positioned in quarter-note beats:

- **Every event kind a MIDI part holds**: notes with exact lengths (including notes held across
  a pass boundary), all CC lanes, pitch bend, channel and poly pressure, program changes. Bank
  select comes in as CC0/32.
- **The grid**: the tempo map (beat ↔ seconds), the meter map (beat ↔ bar, including odd and
  changing meters), bar numbering pinned to the DAW's labels, and the seconds offset.
- **Coverage**: per track, which stretches were heard. That separates "silent here" from "never
  played here", so an edit never assumes data it doesn't have.
- **Identity**: stable track ids (Link's saved per-instance id + channel), names, sections,
  colours, DAW order, and the channel to write back on.

The writer can emit any lane kind (`writer.lane_events`). It always sends the final state of the
touched lanes across the whole punch range. Writing notes is the one gap left: see open questions.

## Hearing a pass

The plugin opens a segment when playback starts and closes it on stop or on any jump (locate,
cycle wrap, scrub). The app replaces exactly `[start, end)` of every track that instance carries
and leaves everything else alone. The details are in [PROTOCOL.md](PROTOCOL.md): grid snapping,
controller chase, held notes, muted tracks, unrecorded edits, lossy segments. An offline export
also runs through the plugin, faster than real time, so one export can capture a whole cue.

## Writing an edit

1. The engine applies the edit to the session (silent unless it has to ask).
2. `LinkWriter.plan` builds one schedule per Link instance: the final lane state over the punch
   range, on each target track's own channel (the same route it is heard on).
3. The schedule goes to the plugin ahead of time. It emits nothing until the host records.
4. With the hands connected, the app arms the targets, sets the locators and punch, starts a
   one-bar pre-roll, records, then stops and disarms when the plugin reports done. Without the
   hands, it says one line: "Ready. Arm Violins 1 and record bars 8–11 in Replace mode."
5. During that record pass, the written lanes are protected from their own MIDI-thru echo. The
   next normal pass hears the DAW's new data, and from then on the DAW is the truth again.
   Further directions queue up behind the first and record one at a time.

## Setting it up, per DAW

Set once in the template; after that nothing is set up per session.

- **Cubase / Nuendo**: *Conductor Link* on the Stereo Out (any insert slot). Give each track a
  MIDI send to it, each on its own channel; one instance per 16 tracks, stacked on the Stereo
  Out or one per section group. Each written track records from Conductor Link's MIDI output on
  that channel. Install the MIDI Remote script from `cubase/`. If Cubase won't offer the insert
  as a MIDI send destination, or won't record from it, put *Conductor Link* in the instrument
  rack instead (the instrument build) and send to that.
- **Logic**: *Conductor Link* in each track's MIDI FX slot. Logic never sends MIDI to the master,
  so this is the only way it can hear a track. It knows the track's name, so no sends are needed.
  Recording its output uses Logic's "Record MIDI to Track Here".
- **Reaper / Bitwig / Studio One**: *Conductor Link* on a bus with MIDI sends from the tracks, as
  in Cubase, or first in each track's chain, in front of the instrument (thru is on there).
  Reaper's own API could let the master instance read every track's MIDI straight from the
  project, with no sends and no playback; not built yet.
- **Anything else**: `python -m conductor.app --listen`, with tracks sending to "Conductor
  Listen" plus MIDI clock and SPP. Lower precision, and the meter is unknown.

## Open questions, to check in Cubase

1. **MIDI sends to the Stereo Out.** Does a track's MIDI send offer *Conductor Link* on the
   Stereo Out as a destination? (Cubase routes MIDI to insert effects for its own MIDI Gate, so
   it should.) And do **instrument tracks** have MIDI sends at all, or only MIDI tracks? If only
   MIDI tracks do, instrument tracks need another route.
2. **Recording the plugin's MIDI output** on a track, filtered to one channel, with several
   tracks armed at once. Does Cubase offer an insert effect's MIDI output as a track input, or
   only an instrument's? If only an instrument's, writing uses the instrument build.
3. **Replace mode scope.** Does recording CC in Replace mode erase notes (or other CCs) in the
   punch range? If it erases everything, the writer has to resend the full part content in the
   range. If it only replaces the recorded controller types, today's CC-only schedules are right.
4. **The MIDI Remote script**: check the API names marked VERIFY (`mVUMeter`, `mResetBank`,
   `mOnChangeTime`, command names, whether sysex arrives with F0/F7). Also check whether Cubase
   accepts MMC locate on the same port. The MMC timecode assumes the project starts at 00:00:00:00.
5. **Does Cubase send MIDI sends through to plugins during an offline export?** If it does,
   export = instant full capture.
6. **Hub channel names**: does the activity matcher get enough meter updates from MIDI Remote?
   `tracks.json` is the fallback.

## Code map

| Path | Branch | What |
|---|---|---|
| `plugin/Source/LinkProcessor.*` | Link | audio thread: transport, segments, stamping, thru, emitting schedules |
| `plugin/CMakeLists.txt` | Link | the builds: effect (VST3 + AU), MIDI FX (AU), instrument (VST3) |
| `plugin/Source/LinkClient.*` | Link | worker thread: FIFO → frames, socket, reconnect, schedule slots |
| `plugin/Source/Protocol.h`, `conductor/link/protocol.py` | both | the wire format |
| `plugin/harness/LinkHarness.cpp` | test | a minimal host that loads the built plugin |
| `cubase/CadenzaTools_Conductor.js` | hands | MIDI Remote script |
| `conductor/link/server.py` | app | accepts Link instances, turns streams into passes |
| `conductor/link/sim.py` | test | Python mirror of the plugin + a simulated DAW |
| `conductor/hearing.py` | app | one heard pass → session (merge rules) |
| `conductor/model.py`, `conductor/timeline.py` | app | the piece: tracks, lanes, coverage, tempo, meter |
| `conductor/identity.py` | app | names: overrides, host names, activity matching |
| `conductor/hands.py` | app | SysEx/MMC side of the hands |
| `conductor/writer.py` | app | edits → schedules (Link) or clock-locked MIDI (fallback) |
| `conductor/app.py` | app | wires it all to the text box |
| `conductor/capture.py` | app | MIDI files, and the MIDI fallback listener |
