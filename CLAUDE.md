# Conductor: project context for Claude Code

AI "conductor" for DAWs. The composer types a direction ("melody crescendo at bar 34",
"make that crescendo at the end bigger"), and the CC1/CC11 curves change on the right instruments.
Planned as a Cadenza Tools product.

## Product decisions (from Daniel)
- Must work on other people's Macs and PCs, and in more DAWs than Cubase. Cubase comes first.
- Everything happens in-DAW. No export/re-import round trip.
- The app is ONE text box. No editor, piano roll or faders. Hand edits happen in the DAW.
- The AI stays silent unless it has to ask (ambiguity), can't do something, or something broke.
- Keep it lightweight: a small native app (Tauri planned), not Electron.
- CC1 (dynamics) and CC11 (expression) are standard enough across libraries to assume.
- **Hybrid architecture (decided 2026-11-06)**: a plugin + the standalone app + DAW control
  scripts, each branch gathering what it can get best. See docs/ARCHITECTURE.md.

## Architecture (docs/ARCHITECTURE.md has the who-gathers-what table)
- **Conductor Link** (`plugin/`, JUCE 8.0.15, VST3+AU): the ears and the precise voice. It reports
  the transport, tempo, meter, every MIDI event sample-stamped, and heard segments. It writes
  uploaded schedules at their exact sample while the host records. One plugin, "Conductor Link"
  in every DAW, built per menu (face): audio effect for the master/buses (VST3+AU, the main one),
  MIDI FX (AU, Logic's per-track slot), instrument (VST3, Cubase rack fallback). Daniel wants it
  to work the same everywhere, on the master. No plugin format lets a plugin see other tracks'
  MIDI; on the master it hears what the DAW sends it (16 tracks per instance, by channel).
  MIDI thru: on where it may sit before an instrument, off in Cubase; while writing, thru drops
  the old events in the written lanes.
- **Hands** (`cubase/CadenzaTools_Conductor.js`, MIDI Remote): the track list, names,
  arm/mute/solo, DAW bar labels, and arming plus the record pass. SysEx over the app's own
  virtual "Conductor Hands" port.
- **App** (`conductor/app.py`): the Link TCP server (127.0.0.1:47823), the session, naming
  (`identity.py`), the brain (`melody/intent/shaper/engine`), and the writer (`writer.py`, which
  sends the final lane state over the whole punch range). Stores what it has heard per Link
  instance.
- **MIDI fallback** (`--listen`): the old clock+SPP ears and voice on the app's own virtual ports.
- `conductor/link/sim.py` is the Python mirror of the plugin's audio thread. Keep it and
  `LinkProcessor.cpp` in step, and `tests/test_link.py` pins the behaviour.

## Status
- Tests (use `.venv/bin/python`): `tests/test_conductor.py` 7/7, `tests/test_link.py` 12/12,
  `tests/test_plugin.py` 4/4 (the compiled VST3s in `plugin/harness`), `tests/test_midi_ports.py`
  1/1 (CoreMIDI).
- Not yet run in a real DAW: the plugin in Cubase or Logic, and the MIDI Remote script (its API
  names are marked VERIFY).
- The Claude interpreter path is untested (needs `ANTHROPIC_API_KEY`).
- Build: `cd plugin && PATH="$PWD/../.venv/bin:$PATH" cmake -B build -G Ninja -DCMAKE_BUILD_TYPE=Release && PATH="$PWD/../.venv/bin:$PATH" cmake --build build`
  (ninja must be on PATH for JUCE's VST3 helper step).

## Next steps
1. Load Conductor Link in Cubase: on the Stereo Out, MIDI sends from a few tracks, play, and
   check `/status` in the app. Check whether instrument tracks have MIDI sends.
2. Answer the Cubase questions in docs/ARCHITECTURE.md (Replace-mode scope, recording the
   plugin's MIDI out per channel, MIDI Remote API names, MMC locate, sends during export).
3. Install and debug the MIDI Remote script.
4. A Tauri shell around the app (the text box); the Python core stays as it is.
5. Windows: build the plugin (VST3), and decide how to do the hands port (Windows MIDI Services
   loopback, or loopMIDI).
6. CLAP build (clap-juce-extensions), for Bitwig and Reaper track info.

## Open musical questions for Daniel
- After a crescendo ends: ease back over 1 beat (current), or hold until the next phrase?
- CC1/CC11 split: currently CC1 at 100%, CC11 at 50%.
