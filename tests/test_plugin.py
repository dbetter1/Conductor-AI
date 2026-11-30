"""The real, compiled Conductor Link plugin against the real app, in a minimal host.

    (cd plugin && cmake -B build -G Ninja -DCMAKE_BUILD_TYPE=Release && cmake --build build)
    python3 tests/test_plugin.py

plugin/harness/LinkHarness loads the built VST3, gives it a transport from a MIDI file (tempo and
meter maps included) and plays the file into it. These tests are skipped when it isn't built.
"""
import os
import socket
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
os.environ.pop("ANTHROPIC_API_KEY", None)

from conductor.app import ConductorApp  # noqa: E402
from conductor.capture import session_from_midi_file  # noqa: E402
from conductor.link import protocol as P  # noqa: E402
from conductor.link.sim import SimDaw  # noqa: E402
from test_link import instrument_app, lane_close, rich_score, same_notes, wait_for  # noqa: E402
from tools.make_test_score import write as write_test_score  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..", "plugin", "build")
HARNESS = os.path.join(ROOT, "LinkHarness_artefacts", "Release", "LinkHarness")
VST3 = os.path.join(ROOT, "ConductorLink_artefacts", "Release", "VST3", "Conductor Link.vst3")   # the effect
INSTRUMENT = os.path.join(ROOT, "ConductorLinkInstrument_artefacts", "Release", "VST3", "Conductor Link Instrument.vst3")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Host:
    def __init__(self, score, port, plugin=VST3):
        env = dict(os.environ, CONDUCTOR_LINK_PORT=str(port))
        self.p = subprocess.Popen([HARNESS, plugin, score], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, env=env)
        assert self._line() == "ready"

    def _line(self):
        line = self.p.stdout.readline()
        if not line:
            raise AssertionError("harness died: " + self.p.stderr.read())
        return line.strip()

    def cmd(self, text):
        self.p.stdin.write(text + "\n")
        self.p.stdin.flush()
        out = []
        while True:
            line = self._line()
            if line == "ok":
                return out
            if line.startswith("out "):
                _, ppq, s, a, b = line.split()
                out.append((float(ppq), int(s), int(a), int(b)))

    def audio(self):
        self.p.stdin.write("audio\n")
        self.p.stdin.flush()
        _, changed, total = self._line().split()
        assert self._line() == "ok"
        return int(changed), int(total)

    def close(self):
        try:
            self.cmd("quit")
        except Exception:  # noqa: BLE001
            pass
        self.p.wait(timeout=5)


def built():
    return os.path.exists(HARNESS) and os.path.exists(VST3)


def by_channel(app, daw):
    conn = next(iter(app.server.connections.values()))
    return {daw.names[int(tid.rsplit(":", 1)[1])]: t for tid, t in app.session.tracks.items()
            if tid.startswith(conn.key + ":")}


def wait_passes(app, n):
    wait_for(lambda: sum(app._last_seg.values()) >= n, timeout=10)


def test_plugin_on_the_master_hears_every_event_exactly():
    if not built():
        print("SKIP  plugin not built")
        return
    path = rich_score(os.path.join(tempfile.mkdtemp(), "score.mid"))
    truth = {t.name: t for t in session_from_midi_file(path).tracks.values()}
    daw = SimDaw.from_midi_file(path)
    port = free_port()
    app = instrument_app(ConductorApp(port=port, store=None).start())
    host = Host(path, port)
    try:
        wait_for(lambda: app.server.connections, timeout=5)
        conn = next(iter(app.server.connections.values()))
        assert conn.role == P.ROLE_SEND and conn.face == P.FACE_EFFECT and conn.sample_rate == 48000.0
        assert conn.thru, "outside Cubase the effect passes MIDI on by default"
        host.cmd("play 0 45")
        wait_passes(app, 1)
        got = by_channel(app, daw)
        assert set(got) == set(truth), (set(got), set(truth))
        for name, want in truth.items():
            ok, why = same_notes(got[name], want)
            assert ok, (name, why)
            for key in want.lane_keys():
                ok, why = lane_close(got[name].lane(key), want.lane(key))
                assert ok, (name, key, why)
        tl = app.session.timeline
        assert [(m.beat, m.numerator, m.denominator) for m in tl.meters] == \
            [(0.0, 4, 4), (16.0, 3, 4), (22.0, 7, 8), (29.0, 4, 4)], tl.meters
        assert [(round(b, 3), round(t, 2)) for b, t in tl.tempos] == [(0.0, 100.0), (16.0, 140.0), (29.0, 90.0)], tl.tempos

        host.cmd("play 10 14")                 # a partial pass changes nothing it didn't hear
        wait_passes(app, 2)
        ok, why = same_notes(by_channel(app, daw)["Violins 1"], truth["Violins 1"])
        assert ok, why
        changed, total = host.audio()
        assert total > 0 and changed == 0, f"the master's audio must pass untouched ({changed} of {total} changed)"
    finally:
        host.close()
        app.stop()


def crescendo_ready(thru):
    path = os.path.join(tempfile.mkdtemp(), "score.mid")
    write_test_score(path)
    port = free_port()
    app = instrument_app(ConductorApp(port=port, store=None).start())
    host = Host(path, port)
    wait_for(lambda: app.server.connections, timeout=5)
    next(iter(app.server.connections.values())).set_thru(thru)
    return app, host


def test_plugin_writes_the_crescendo_sample_accurately():
    """Thru off, as in Cubase: tracks record the plugin's output, so only the edit leaves it."""
    if not built():
        print("SKIP  plugin not built")
        return
    app, host = crescendo_ready(thru=False)
    try:
        host.cmd("play 0 64")
        wait_passes(app, 1)
        msg = app.direct("the melody needs to crescendo at bar 9")
        assert msg and msg.startswith("Ready."), msg
        sched = app.plan.jobs[0].schedule
        host.cmd("idle 20")                    # the schedule reaches the audio thread
        assert host.cmd("play 28 44") == [], "playing without recording must not write"
        out = host.cmd("record 28 44")
        assert len(out) == len(sched.events), (len(out), len(sched.events))
        one_sample = 120 / 60 / 48000
        for (p, s, a, b), (q, s2, a2, b2) in zip(out, sched.events):
            assert (s, a, b) == (s2, a2, b2) and abs(p - q) <= one_sample + 1e-9, ((p, s, a, b), (q, s2, a2, b2))
        wait_for(lambda: app.plan is None, timeout=5)   # WRITE_STATUS done + the record pass merged
    finally:
        host.close()
        app.stop()


def test_plugin_with_thru_replaces_only_the_written_lanes():
    """Thru on, as in front of an instrument: everything passes, except the old curve being replaced."""
    if not built():
        print("SKIP  plugin not built")
        return
    app, host = crescendo_ready(thru=True)
    try:
        host.cmd("play 0 64")
        wait_passes(app, 1)
        msg = app.direct("the melody needs to crescendo at bar 9")
        assert msg and msg.startswith("Ready."), msg
        sched = app.plan.jobs[0].schedule
        lanes = {P.lane_of(s, a) for _, s, a, _ in sched.events}
        host.cmd("idle 20")
        out = host.cmd("record 28 44")
        one_sample = 120 / 60 / 48000
        inside = [e for e in out if sched.start <= e[0] < sched.end]
        mine = [e for e in inside if P.lane_of(e[1], e[2]) in lanes]
        assert len(mine) == len(sched.events), (len(mine), len(sched.events))
        for (p, s, a, b), (q, s2, a2, b2) in zip(mine, sched.events):
            assert (s, a, b) == (s2, a2, b2) and abs(p - q) <= one_sample + 1e-9, ((p, s, a, b), (q, s2, a2, b2))
        assert any(e[1] & 0xF0 == 0x90 for e in inside), "notes pass through to the instrument"
        assert len(out) > len(mine), "the other tracks and lanes pass through too"
        wait_for(lambda: app.plan is None, timeout=5)
    finally:
        host.close()
        app.stop()


def test_instrument_build_hears_without_echo():
    """The instrument version, for Cubase's rack: same plugin, silent, never passes MIDI on."""
    if not (built() and os.path.exists(INSTRUMENT)):
        print("SKIP  plugin not built")
        return
    path = rich_score(os.path.join(tempfile.mkdtemp(), "score.mid"))
    truth = {t.name: t for t in session_from_midi_file(path).tracks.values()}
    daw = SimDaw.from_midi_file(path)
    port = free_port()
    app = instrument_app(ConductorApp(port=port, store=None).start())
    host = Host(path, port, plugin=INSTRUMENT)
    try:
        wait_for(lambda: app.server.connections, timeout=5)
        conn = next(iter(app.server.connections.values()))
        assert conn.face == P.FACE_INSTRUMENT and not conn.thru
        assert host.cmd("record 0 16") == [], "no schedule, no thru: nothing leaves it"
        wait_passes(app, 1)
        ok, why = same_notes(by_channel(app, daw)["Horns"], truth["Horns"], 0, 16)
        assert ok, why
    finally:
        host.close()
        app.stop()


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
                print(f"PASS  {name}")
            except AssertionError as e:
                failed += 1
                print(f"FAIL  {name}: {e}")
    sys.exit(failed)
