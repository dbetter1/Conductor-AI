"""The hybrid ears and voice, end to end, against a simulated DAW + plugin over real TCP.

    python3 tests/test_link.py

SimLink mirrors the plugin's audio-thread logic (plugin/Source/LinkProcessor.cpp), so these
tests pin down the behaviour the C++ must have: segments, exact stamping, chase handling,
coverage, tempo/meter learning, sample-accurate writing, echo suppression, persistence.
"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.pop("ANTHROPIC_API_KEY", None)

import mido  # noqa: E402

from conductor.app import ConductorApp  # noqa: E402
from conductor.capture import session_from_midi_file  # noqa: E402
from conductor.hands import (Hands, HandsState, HandsTrack, MUTED, SOLOED, mmc_locate, parse_bar_label,  # noqa: E402
                             read_text, sysex, text, H_TRACK, u14)
from conductor.identity import ActivityLearner, Identity  # noqa: E402
from conductor.link import protocol as P  # noqa: E402
from conductor.link.sim import SimDaw, SimLink  # noqa: E402
from conductor.timeline import Timeline  # noqa: E402
from tools.make_test_score import write as write_test_score  # noqa: E402

TOL = 2e-3   # beats


# ---------------------------------------------------------------- fixtures
def rich_score(path):
    """Mixed meters and tempi, and every kind of MIDI event a part can hold."""
    tpb = 480
    mid = mido.MidiFile(ticks_per_beat=tpb)
    conductor = mido.MidiTrack()
    # 4 bars 4/4 @100, 2 bars 3/4 @140, 2 bars 7/8 @140, then 4/4 @90
    conductor += [mido.MetaMessage("time_signature", numerator=4, denominator=4, time=0),
                  mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(100), time=0),
                  mido.MetaMessage("time_signature", numerator=3, denominator=4, time=16 * tpb),
                  mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(140), time=0),
                  mido.MetaMessage("time_signature", numerator=7, denominator=8, time=6 * tpb),
                  mido.MetaMessage("time_signature", numerator=4, denominator=4, time=7 * tpb),
                  mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(90), time=0)]
    mid.tracks.append(conductor)
    total = 16 + 6 + 7 + 16    # quarters

    def track(name, ch, notes, extra):
        tr = mido.MidiTrack()
        tr.append(mido.MetaMessage("track_name", name=name, time=0))
        evts = []
        for start, length, pitch, vel in notes:
            evts.append((int(start * tpb), mido.Message("note_on", channel=ch, note=pitch, velocity=vel)))
            evts.append((int((start + length) * tpb), mido.Message("note_off", channel=ch, note=pitch, velocity=40)))
        evts += [(int(b * tpb), m.copy(channel=ch)) for b, m in extra]
        evts.sort(key=lambda e: (e[0], e[1].type != "note_off"))
        last = 0
        for tick, msg in evts:
            tr.append(msg.copy(time=tick - last))
            last = tick
        mid.tracks.append(tr)

    melody = [(b * 0.5, 0.5, 72 + (b * 5) % 12, 80 + b % 20) for b in range(total * 2)]
    pad = [(0, 15.5, 60, 70), (16, 12.5, 62, 70), (29, 16, 64, 70)]
    cc = [(b * 0.25, mido.Message("control_change", control=1, value=40 + (b * 3) % 60)) for b in range(total * 4)]
    cc += [(0, mido.Message("control_change", control=11, value=100)),
           (0, mido.Message("program_change", program=5)),
           (20, mido.Message("program_change", program=7))]
    bends = [(b * 0.125, mido.Message("pitchwheel", pitch=(b * 512) % 16000 - 8000)) for b in range(64)]
    press = [(b * 0.5, mido.Message("aftertouch", value=(b * 7) % 128)) for b in range(40)]
    track("Violins 1", 0, melody, cc + bends)
    track("Horns", 1, pad, cc[:: 2] + press)
    track("Celli", 2, [(b, 1, 40 + b % 7, 90) for b in range(total)], [])
    mid.save(path)
    return path


def tmp_score(builder=rich_score):
    return builder(os.path.join(tempfile.mkdtemp(), "score.mid"))


def wait_for(cond, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.005)
    raise AssertionError("timed out")


def make_app(**kw):
    kw.setdefault("store", None)
    return ConductorApp(port=0, **kw).start()


def play(app, link, *args, **kw):
    """Play on the simulated host and wait until the app has merged every pass."""
    link.play(*args, **kw)
    marker = link._seg
    wait_for(lambda: app.server.connections.get(link.uid) is not None
             and app._last_seg.get(link.uid, 0) >= marker)


def instrument_app(app):
    """Count merged segments per instance, so tests can wait for the app."""
    app._last_seg = {}
    orig = app.link_pass

    def link_pass(conn, heard, end):
        orig(conn, heard, end)
        app._last_seg[conn.uid] = app._last_seg.get(conn.uid, 0) + 1
    app.link_pass = link_pass
    return app


def tracks_by_name(app, daw, uid):
    return {daw.names[int(tid.rsplit(":", 1)[1])]: t
            for tid, t in app.session.tracks.items() if tid.startswith(f"{uid:016x}:")}


def same_notes(a, b, start=0.0, end=1e9):
    na = [(round(n.start, 2), n.pitch, n.velocity, round(n.end, 2)) for n in a.notes if start <= n.start < end]
    nb = [(round(n.start, 2), n.pitch, n.velocity, round(n.end, 2)) for n in b.notes if start <= n.start < end]
    return na == nb, (na[:5], nb[:5], len(na), len(nb))


def lane_close(a, b, start=0.0, end=1e9):
    a = [(p, v) for p, v in a if start <= p < end]
    b = [(p, v) for p, v in b if start <= p < end]
    return len(a) == len(b) and all(abs(x[0] - y[0]) < TOL and x[1] == y[1] for x, y in zip(a, b)), (a[:4], b[:4], len(a), len(b))


# ---------------------------------------------------------------- unit tests
def test_protocol_roundtrip():
    msgs = [P.Hello(0x1234567890ABCDEF, P.ROLE_INLINE, 48000.0, "Cubase", "0.1"),
            P.Hello(7, P.ROLE_SEND, 44100.0, "Logic Pro", "0.2", face=P.FACE_EFFECT, thru=True), P.SetThru(P.THRU_OFF),
            P.TrackInfo("Violins 1", 0xFF336699), P.TrackInfo(None, None),
            P.Transport(P.PLAYING | P.LOOPING, 33.5, 128.25, 32.0, 7, 8, 8.0, 40.0, 61.3),
            P.SegBegin(4, 12.0), P.Events([(12.0, 0x90, 60, 100), (12.5, 0xB3, 1, 64)]),
            P.SegEnd(4, 20.0, P.LOSSY), P.WriteStatus(9, P.W_DONE, 19.875, 120, 0), P.Bye(),
            P.Schedule(9, P.ONLY_WHILE_RECORDING, 12.0, 20.0, [(12.0, 0xB0, 1, 30), (13.0, 0xB0, 1, 31)]),
            P.Cancel(9), P.Rekey(77), P.Welcome()]
    data = b"".join(P.encode(m) for m in msgs)
    dec = P.Decoder()
    out = []
    for i in range(0, len(data), 7):             # arrives in awkward pieces
        out += list(dec.feed(data[i:i + 7]))
    assert out == msgs, out


def test_timeline_mixed_meters_and_tempo():
    s = session_from_midi_file(tmp_score())
    tl = s.timeline
    assert [(m.beat, m.numerator, m.denominator) for m in tl.meters] == \
        [(0.0, 4, 4), (16.0, 3, 4), (22.0, 7, 8), (29.0, 4, 4)], tl.meters
    assert tl.bar_to_beat(5) == 16.0 and tl.bar_to_beat(7) == 22.0 and tl.bar_to_beat(9) == 29.0
    assert tl.beat_to_bar(25.5) == 8.0 and tl.next_bar_start(22.0) == 25.5
    assert abs(tl.beat_to_seconds(16) - 16 * 0.6) < 1e-9
    assert abs(tl.beat_to_seconds(29) - (9.6 + 13 * 60 / 140)) < 1e-4   # file tempi are whole microseconds
    assert abs(tl.seconds_to_beat(tl.beat_to_seconds(33.3)) - 33.3) < 1e-9
    tl.anchor_bar(16.0, 105)                   # DAW says that downbeat is bar 105 (bar offset)
    assert tl.beat_to_bar(16.0) == 105 and tl.bar_to_beat(101) == 0.0


def test_learner_matches_hub_channels_to_tracks():
    lr = ActivityLearner()
    t = 0.0
    import random
    rnd = random.Random(3)
    for step in range(400):
        t = step * 0.1
        lr.playing(t)
        for ch, idx in ((1, 10), (2, 11), (3, 12)):
            if rnd.random() < 0.3:
                lr.note(f"aa:{ch}", 60, True, t)
                lr.note(f"aa:{ch}", 60, False, t + 0.05)
                lr.meter(idx, 0.5, t)
        if rnd.random() < 0.3:
            lr.meter(13, 0.5, t)                # a track not on this hub
    assert lr.matches() == {"aa:1": 10, "aa:2": 11, "aa:3": 12}, lr.matches()


def test_bus_names_never_name_a_track():
    idn = Identity()
    on_master = idn.name("ab:3", inline=False, host_name="Stereo Out", channels_seen=1)
    assert on_master.name == "Stereo Out ch 3" and on_master.provisional, on_master
    assert idn.name("ab:1", inline=False, host_name="MASTER", channels_seen=1).provisional
    assert idn.name("ab:1", inline=False, host_name="Violins 1", channels_seen=1).name == "Violins 1"
    assert idn.name("ab:1", inline=False, host_name="Main Melody", channels_seen=1).name == "Main Melody"


def test_hands_codec():
    assert read_text(text("Violins 1 — div."), 0) == "Violins 1 — div."
    assert parse_bar_label(" 34. 1. 1.   0") == 34
    h = Hands()
    seen = []
    h.on_change = lambda k, v: seen.append((k, v))
    h.receive(sysex(H_TRACK, u14(130) + [MUTED] + text("Horns")))
    assert h.state.tracks[130].name == "Horns" and h.state.tracks[130].muted
    st = HandsState(tracks={1: HandsTrack(1, state=SOLOED), 2: HandsTrack(2)})
    assert st.audible(1) is True and st.audible(2) is False and st.audible(9) is None
    assert mmc_locate(3723.5).data[6:10] == (0x21, 2, 3, 12)


# ---------------------------------------------------------------- end to end
def test_full_pass_matches_the_project_exactly():
    path = tmp_score()
    truth = session_from_midi_file(path)
    daw = SimDaw.from_midi_file(path)
    app = instrument_app(make_app())
    link = SimLink(daw, app.server.port, name="Conductor Strings").connect()
    try:
        play(app, link, 0.0, 45.0, offline=True)        # an export: faster than real time
        got = tracks_by_name(app, daw, link.uid)
        want = {t.name: t for t in truth.tracks.values()}
        assert set(got) == set(want), (set(got), set(want))
        for name in want:
            ok, why = same_notes(got[name], want[name])
            assert ok, (name, why)
            for key in want[name].lane_keys():
                ok, why = lane_close(got[name].lane(key), want[name].lane(key))
                assert ok, (name, key, why)
        tl = app.session.timeline
        assert [(m.beat, m.numerator, m.denominator) for m in tl.meters] == \
            [(m.beat, m.numerator, m.denominator) for m in truth.timeline.meters], tl.meters
        assert [(round(b, 3), round(t, 3)) for b, t in tl.tempos] == \
            [(round(b, 3), round(t, 3)) for b, t in truth.timeline.tempos], tl.tempos
        assert app.session.heard().covers(0.0, 45.0)
    finally:
        link.close()
        app.stop()


def test_partial_passes_loops_and_edits_in_the_daw():
    path = tmp_score()
    truth = session_from_midi_file(path)
    want = {t.name: t for t in truth.tracks.values()}
    daw = SimDaw.from_midi_file(path)
    app = instrument_app(make_app())
    link = SimLink(daw, app.server.port).connect()
    try:
        play(app, link, 0.0, 8.0)
        play(app, link, 20.0, 30.0)
        play(app, link, 10.0, 0.0, loop=(10.0, 14.0), loops=2)  # cycle: wraps once
        heard = app.session.heard()
        assert [(round(a, 4), round(b, 4)) for a, b in heard.spans] == [(0.0, 8.0), (10.0, 14.0), (20.0, 30.0)], heard.spans
        vln = tracks_by_name(app, daw, link.uid)["Violins 1"]
        for a, b in heard.spans:
            ok, why = same_notes(vln, want["Violins 1"], a, b)
            assert ok, (a, b, why)
        assert not vln.notes_in(8.5, 9.5), "never heard there, so nothing is assumed"

        # the composer deletes bar-6 notes and redraws CC1 in the DAW, then plays it again
        ch = next(c for c, n in daw.names.items() if n == "Violins 1")
        doomed = [n for n in want["Violins 1"].notes if 20.0 <= n.start < 22.0]
        daw.channels[ch] = [e for e in daw.channels[ch] if not any(
            e[1] & 0xF0 in (0x80, 0x90) and e[2] == n.pitch and abs(e[0] - p) < 1e-9
            for n in doomed for p in (n.start, n.end))]
        daw.channels[ch] = [(p, s, a, 99 if (s & 0xF0) == 0xB0 and a == 1 and 23 <= p < 24 else b)
                            for p, s, a, b in daw.channels[ch]]
        play(app, link, 19.0, 25.0)
        vln = tracks_by_name(app, daw, link.uid)["Violins 1"]
        assert not [n for n in vln.notes if 20.0 <= n.start < 22.0]
        assert all(v == 99 for p, v in vln.cc[1] if 23 <= p < 24)
        ok, why = same_notes(vln, want["Violins 1"], 25.0, 30.0)
        assert ok, why                                     # untouched outside the replayed bars
    finally:
        link.close()
        app.stop()


def test_muted_track_is_not_erased_and_held_notes_keep_their_length():
    path = tmp_score()
    daw = SimDaw.from_midi_file(path)
    app = instrument_app(make_app())
    link = SimLink(daw, app.server.port).connect()
    try:
        play(app, link, 0.0, 45.0, offline=True)
        horns_ch = next(c for c, n in daw.names.items() if n == "Horns")
        saved = daw.channels.pop(horns_ch)                 # muted: its send goes quiet
        play(app, link, 4.0, 12.0)
        horns = tracks_by_name(app, daw, link.uid)["Horns"]
        assert horns.notes_in(4.0, 12.0), "a muted pass must not wipe the horns"
        daw.channels[horns_ch] = saved
        # start in the middle of the 15.5-beat pad: no note-on, only its note-off
        play(app, link, 6.0, 20.0)
        pad = [n for n in tracks_by_name(app, daw, link.uid)["Horns"].notes if n.pitch == 60]
        assert len(pad) == 1 and abs(pad[0].start) < TOL and abs(pad[0].end - 15.5) < TOL, pad
    finally:
        link.close()
        app.stop()


def test_crescendo_is_written_sample_accurately_and_echo_is_ignored():
    path = os.path.join(tempfile.mkdtemp(), "score.mid")
    write_test_score(path)
    daw = SimDaw.from_midi_file(path)
    uid = 0xC0FFEE
    names = {f"{uid:016x}:{ch}": {"id": f"{uid:016x}:{ch}", "name": nm} for ch, nm in daw.names.items()}
    app = instrument_app(make_app(identity=Identity(overrides=names)))
    link = SimLink(daw, app.server.port, uid=uid).connect()
    try:
        play(app, link, 0.0, 64.0, offline=True)
        msg = app.direct("the melody needs to crescendo at bar 9")
        assert msg and msg.startswith("Ready. Arm Violins 1"), msg     # no hands: tell the composer
        sched = link.wait_for_schedule()
        assert sched.flags & P.ONLY_WHILE_RECORDING
        link.play(28.0, 40.0)                       # playing without recording writes nothing
        assert link.recorded == []
        link.echo = True                            # MIDI thru on the armed track
        play(app, link, 28.0, 44.0, recording=True)
        vln_ch = next(c for c, n in daw.names.items() if n == "Violins 1")
        assert link.recorded and all((s & 0x0F) + 1 == vln_ch for _, s, _, _ in link.recorded)
        sr, bpm = daw.sample_rate, daw.timeline.tempo_at(32)
        one_sample = bpm / 60 / sr
        sent = {(round(p, 6), s, a, b) for p, s, a, b in sched.events}
        for p, s, a, b in link.recorded:            # every event within one sample of its target
            assert any(abs(p - q) <= one_sample and (s, a, b) == (s2, a2, b2) for q, s2, a2, b2 in sent)
        assert len(link.recorded) == len(sched.events)
        # after the record pass, the conductor's copy equals what it intended (echo ignored)
        vln = app.session.track(f"{uid:016x}:{vln_ch}")
        intended = [(p, v) for p, v in vln.cc[1] if 32 <= p < 40]
        play(app, link, 24.0, 48.0)                 # a normal pass hears the new curve in the DAW
        heard = [(p, v) for p, v in app.session.track(f"{uid:016x}:{vln_ch}").cc[1] if 32 <= p < 40]
        assert lane_close(heard, intended)[0], lane_close(heard, intended)[1]
        assert max(v for _, v in heard) >= 95
    finally:
        link.close()
        app.stop()


def template(n_tracks):
    """A big template: n tracks, each with its own phrase, spread over hubs of 16 channels each."""
    tl = Timeline()
    tl.set_meter(0.0, 4, 4)
    tl.set_tempo(0.0, 96.0)
    hubs = []
    for first in range(0, n_tracks, 16):
        channels = {}
        for k in range(first, min(first + 16, n_tracks)):
            ch = k - first + 1
            evts = []
            for beat in range(0, 16, 2):
                pitch = 36 + (k * 5 + beat) % 60
                evts += [(beat + 0.0, 0x90 | (ch - 1), pitch, 64 + k % 40), (beat + 1.5, 0x80 | (ch - 1), pitch, 0),
                         (beat + 0.5, 0xB0 | (ch - 1), 1, (k * 7 + beat * 3) % 128)]
            channels[ch] = evts
        hubs.append(SimDaw(tl, channels))
    return hubs


def test_links_on_the_master_hear_any_number_of_tracks():
    hubs = template(20)                       # 20 tracks: one Link hears 16, a second one the other 4
    app = instrument_app(make_app())
    links = [SimLink(daw, app.server.port, name="Stereo Out", host="Cubase", face=P.FACE_EFFECT).connect()
             for daw in hubs]
    try:
        for link in links:
            play(app, link, 0.0, 16.0)
        assert len(app.session.tracks) == 20, sorted(app.session.tracks)
        for link, daw in zip(links, hubs):
            conn = app.server.connections[link.uid]
            assert conn.face == P.FACE_EFFECT and not conn.thru
            for ch, evts in daw.channels.items():
                t = app.session.tracks[f"{link.uid:016x}:{ch}"]
                assert t.name == f"Stereo Out ch {ch}", t.name          # until the hands name it
                assert [(n.start, n.pitch) for n in t.notes] == [(p, a) for p, s, a, b in evts if s & 0xF0 == 0x90]
                assert [v for _, v in t.cc[1]] == [b for p, s, a, b in sorted(evts) if s & 0xF0 == 0xB0]
        assert app.session.heard().covers(0.0, 16.0)
        # the app can take thru over: an effect outside Cubase passes MIDI on until told otherwise
        conn = app.server.connections[links[0].uid]
        conn.set_thru(True)
        wait_for(lambda: links[0].poll() or links[0].thru)
        assert links[0].thru and conn.thru
    finally:
        for link in links:
            link.close()
        app.stop()


def test_inline_write_replaces_the_old_curve_and_keeps_the_notes():
    """Logic's MIDI FX slot: the plugin passes the track's MIDI on, and while it writes, the old
    events in the written lanes stay behind, so the DAW records the notes plus only the new curve."""
    path = os.path.join(tempfile.mkdtemp(), "score.mid")
    write_test_score(path)
    full = SimDaw.from_midi_file(path)
    vln = next(c for c, n in full.names.items() if n == "Violins 1")
    daw = SimDaw(full.timeline, {vln: full.channels[vln]})
    app = instrument_app(make_app())
    link = SimLink(daw, app.server.port, role=P.ROLE_INLINE, face=P.FACE_MIDI_FX, thru=True,
                   name="Violins 1", host="Logic Pro").connect()
    try:
        play(app, link, 0.0, 64.0)
        before = app.session.track(f"{link.uid:016x}")
        notes_before = [(n.start, n.pitch, n.velocity, n.end) for n in before.notes]
        old_cc = {(p, v) for p, v in before.cc[1]}
        msg = app.direct("the melody needs to crescendo at bar 9")
        assert msg and msg.startswith("Ready. Arm Violins 1"), msg
        sched = link.wait_for_schedule()
        play(app, link, sched.start - 4.0, sched.end + 4.0, recording=True)
        inside = [e for e in link.recorded if sched.start <= e[0] < sched.end]
        written = {(round(p, 6), s, a, b) for p, s, a, b in sched.events}
        cc1 = [e for e in inside if e[1] & 0xF0 == 0xB0 and e[2] == 1]
        assert cc1 and all(any(abs(e[0] - q) < 1e-4 and e[1:] == (s, a, b) for q, s, a, b in written) for e in cc1), \
            "only the new curve may leave the plugin in the written lane"
        assert any(e[1] & 0xF0 == 0x90 for e in inside), "the notes pass through to the instrument"
        assert any(s.state == P.W_DONE for s in link.statuses)
        play(app, link, 0.0, 64.0)                  # the next pass hears what the DAW recorded
        after = app.session.track(f"{link.uid:016x}")
        assert [(n.start, n.pitch, n.velocity, n.end) for n in after.notes] == notes_before
        heard = [(p, v) for p, v in after.cc[1] if sched.start <= p < sched.end]
        intended = [(p, b) for p, s, a, b in sched.events if s & 0xF0 == 0xB0 and a == 1]
        ok, why = lane_close(heard, intended)
        assert ok, why                              # the new curve, and nothing of the old one
        assert max(v for _, v in heard) >= 95 and set(heard) != old_cc
    finally:
        link.close()
        app.stop()


def test_duplicated_instance_gets_a_new_id_and_store_restores():
    store = tempfile.mkdtemp()
    path = tmp_score()
    daw = SimDaw.from_midi_file(path)
    app = instrument_app(make_app(store=store))
    a = SimLink(daw, app.server.port, uid=42).connect()
    b = SimLink(daw, app.server.port, uid=42).connect()     # copied with the track: same saved id
    try:
        wait_for(lambda: b.uid != 42 or (b.poll(wait=True, timeout=0.05) or b.uid != 42))
        assert b.uid != 42
        play(app, a, 0.0, 16.0)
    finally:
        a.close()
        b.close()
        app.stop()
    app2 = instrument_app(make_app(store=store))
    c = SimLink(daw, app2.server.port, uid=42).connect()     # project reopened next day
    try:
        wait_for(lambda: any(t.startswith(f"{42:016x}:") for t in app2.session.tracks))
        vln = tracks_by_name(app2, daw, 42)["Violins 1"]
        assert vln.notes_in(0.0, 16.0) and vln.heard.covers(0.0, 16.0)
    finally:
        c.close()
        app2.stop()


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
            except Exception as e:  # noqa: BLE001
                failed += 1
                import traceback
                traceback.print_exc()
                print(f"ERROR {name}: {e!r}")
    sys.exit(failed)
