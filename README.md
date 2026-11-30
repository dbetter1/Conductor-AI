# Conductor (working name)

Type a direction like a conductor would ("melody crescendo at bar 9", "make that crescendo at
the end bigger"), and the CC1/CC11 curves on the right instruments change, in the DAW's own parts.
It only says something when it has to.

## How it's built: the hybrid

Each branch gathers what it can get best. The full breakdown is in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), and the wire format in [docs/PROTOCOL.md](docs/PROTOCOL.md).

- **Conductor Link** (`plugin/`, a VST3/AU plugin inside the DAW, one plugin under one name). It
  goes on the master (Cubase: tracks MIDI-send to it) or, in Logic, in each track's MIDI FX slot.
  It knows the exact timeline, tempo, meter, every MIDI event to the sample, and which stretches
  were heard. It writes edits at their exact sample while the DAW records.
- **Hands** (`cubase/`, a Cubase MIDI Remote script). It knows the track list, names,
  arm/mute/solo state and the DAW's bar labels. It arms tracks and runs the record pass.
- **The app** (`conductor/`, Python core, Tauri shell later). It holds the whole piece, names
  tracks, runs the brain and plans the writes. It creates its own virtual MIDI ports, so there's
  no IAC setup.

## Layout

| Path | Job | Status |
|---|---|---|
| `plugin/` | Conductor Link (JUCE 8): effect (VST3 + AU), MIDI FX (AU), instrument (VST3) | Builds; tested in a minimal host, not yet in a DAW |
| `cubase/CadenzaTools_Conductor.js` | Hands: MIDI Remote script | Written, untested in Cubase |
| `conductor/app.py` | The app: wires Link, hands and fallback to the text box | Tested with simulated and real ports |
| `conductor/link/` | Protocol, server, simulated plugin + DAW | Tested |
| `conductor/model.py`, `timeline.py` | Notes, every lane, coverage, tempo and meter maps | Tested |
| `conductor/hearing.py` | One heard pass → session | Tested |
| `conductor/identity.py` | Track names: overrides, host names, activity matching | Tested (matcher on synthetic data) |
| `conductor/writer.py` | Edits → plugin schedules; MIDI-clock fallback | Tested |
| `conductor/hands.py` | App side of the hands (SysEx, MMC) | Tested over CoreMIDI with a fake script |
| `conductor/melody.py`, `intent.py`, `shaper.py`, `engine.py` | The brain | Tested |
| `conductor/capture.py` | MIDI files; MIDI fallback listener | Tested |
| `conductor/cli.py` | Offline: MIDI file in, edited MIDI file out | Tested |

## Setup

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Build the plugin (macOS; needs Xcode command line tools). JUCE is in `plugin/external/JUCE`, or it
gets fetched:

```
.venv/bin/pip install cmake ninja
cd plugin && ../.venv/bin/cmake -B build -G Ninja -DCMAKE_BUILD_TYPE=Release && ../.venv/bin/cmake --build build
```

To install the plugins into `~/Library/Audio/Plug-Ins`, add `-DCONDUCTOR_INSTALL_PLUGINS=ON`, or copy
`build/*_artefacts/Release/{VST3,AU}/*` there yourself.

## Run

```
.venv/bin/python -m conductor.app          # the text box; /status shows what it knows
```

## Tests

```
.venv/bin/python tests/test_conductor.py   # the brain, offline
.venv/bin/python tests/test_link.py        # plugin protocol and merging, against a simulated DAW + plugin
.venv/bin/python tests/test_plugin.py      # the compiled plugin in a minimal host, against the app
.venv/bin/python tests/test_midi_ports.py  # hands and MIDI fallback over real virtual ports
```

## Try it offline

```
.venv/bin/python tools/make_test_score.py demo/test_score.mid
.venv/bin/python -m conductor.cli demo/test_score.mid
> the melody needs to crescendo at bar 9
```

Drag `demo/test_score_conducted.mid` into Cubase and compare it with the original. Set
`ANTHROPIC_API_KEY` to have Claude interpret the directions instead of the rule parser.

## Open questions

The ones to check in Cubase are listed in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#open-questions-to-check-in-cubase).
Musical ones for Daniel:

- **After a crescendo ends**: the edit currently eases back to the original curve over 1 beat.
  The alternative is to hold the new level until the next phrase.
- **CC1 vs CC11 split**: currently CC1 takes the full change and CC11 takes half.
