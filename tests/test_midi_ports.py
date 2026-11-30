"""The app's own virtual MIDI ports, through the real OS MIDI system (CoreMIDI on macOS).

    python3 tests/test_midi_ports.py

Plays the part of the Cubase MIDI Remote script on "Conductor Hands", and of a DAW without the
plugin on "Conductor Listen" / "Conductor Write" (MIDI clock + Song Position Pointer).
Skipped where the OS has no virtual MIDI ports (Windows without loopback drivers).
"""
import os
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.pop("ANTHROPIC_API_KEY", None)

import mido  # noqa: E402

from conductor.app import LISTEN_PORT, WRITE_PORT, ConductorApp  # noqa: E402
from conductor.hands import ARMED, C_ARM, H_HELLO, H_TIME, H_TRACK, Hands, sysex, text, u14  # noqa: E402
from conductor.shaper import Edit  # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def find(names, wanted):
    return next(n for n in names if n.startswith(wanted))


def wait_for(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    raise AssertionError("timed out")


def test_hands_and_midi_fallback_over_real_ports():
    if sys.platform == "win32":
        print("SKIP  no virtual ports")
        return
    app = ConductorApp(port=free_port(), store=None, hands=Hands(), listen=True).start()
    try:
        time.sleep(0.2)
        to_app = mido.open_output(find(mido.get_output_names(), "Conductor Hands"))
        from_app = mido.open_input(find(mido.get_input_names(), "Conductor Hands"))

        # the script says hello and reports a track
        to_app.send(sysex(H_HELLO, [1]))
        to_app.send(sysex(H_TRACK, u14(3) + [ARMED] + text("Violins 1")))
        to_app.send(sysex(H_TIME, text(" 34. 1. 1.   0")))
        wait_for(lambda: app.hands.state.connected and app.identity.hands_names.get(3) == "Violins 1")
        assert app.hands.state.tracks[3].armed and app.hands.state.bar_label.strip().startswith("34.")

        # the app arms a track through the script
        for _ in from_app.iter_pending():
            pass
        app.hands.arm(3, False)
        msg = None
        end = time.monotonic() + 2
        while msg is None and time.monotonic() < end:
            msg = next((m for m in from_app.iter_pending() if m.type == "sysex" and m.data[3] == C_ARM), None)
            time.sleep(0.01)
        assert msg is not None and list(msg.data[4:]) == [0, 3, 0], msg

        # a DAW without the plugin: clock + SPP + one track on channel 2
        daw = mido.open_output(find(mido.get_output_names(), LISTEN_PORT))
        daw.send(mido.Message("songpos", pos=16))           # bar 2 (16 sixteenths = 4 beats)
        daw.send(mido.Message("continue"))
        for beat in range(4):
            daw.send(mido.Message("note_on", channel=1, note=60 + beat, velocity=90))
            daw.send(mido.Message("control_change", channel=1, control=1, value=40 + beat))
            for _ in range(24):
                daw.send(mido.Message("clock"))
            daw.send(mido.Message("note_off", channel=1, note=60 + beat, velocity=0))
        daw.send(mido.Message("stop"))
        tid = f"{LISTEN_PORT}:2"
        wait_for(lambda: tid in app.session.tracks and len(app.session.tracks[tid].notes) == 4)
        t = app.session.tracks[tid]
        assert [(round(n.start, 3), n.pitch) for n in t.notes] == [(4.0, 60), (5.0, 61), (6.0, 62), (7.0, 63)]
        assert t.cc[1] == [(4.0, 40), (5.0, 41), (6.0, 42), (7.0, 43)]

        # and the fallback voice plays an edit back on Conductor Write, locked to that clock
        rec = mido.open_input(find(mido.get_input_names(), WRITE_PORT))
        app.midi_writer.load([Edit(tid, 1, 4.0, 6.0, [(4.0, 70), (5.0, 80)])], {tid: 2})
        daw.send(mido.Message("songpos", pos=16))
        daw.send(mido.Message("continue"))
        for _ in range(24 * 2 + 1):
            daw.send(mido.Message("clock"))
        daw.send(mido.Message("stop"))
        got = []
        end = time.monotonic() + 2
        while len(got) < 2 and time.monotonic() < end:
            got += [m for m in rec.iter_pending() if m.type == "control_change"]
            time.sleep(0.01)
        assert [(m.channel, m.control, m.value) for m in got] == [(1, 1, 70), (1, 1, 80)], got
        for p in (to_app, from_app, daw, rec):
            p.close()
    finally:
        app.stop()


if __name__ == "__main__":
    try:
        test_hands_and_midi_fallback_over_real_ports()
        print("PASS  test_hands_and_midi_fallback_over_real_ports")
    except AssertionError as e:
        print(f"FAIL  test_hands_and_midi_fallback_over_real_ports: {e}")
        sys.exit(1)
