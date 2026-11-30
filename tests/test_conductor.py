"""Runs the conductor against the test score. Offline: uses the rule parser, no API key needed."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.pop("ANTHROPIC_API_KEY", None)

from conductor.capture import session_from_midi_file  # noqa: E402
from conductor.engine import Conductor  # noqa: E402
from conductor.melody import find_melody  # noqa: E402
from tools.make_test_score import write  # noqa: E402


def fresh():
    path = os.path.join(tempfile.mkdtemp(), "score.mid")
    write(path)
    return session_from_midi_file(path)


def ids(session, *names):
    return {t.id for t in session.tracks.values() if t.name in names}


def names(session, track_ids):
    return sorted(session.track(i).name for i in track_ids)


def edited(result):
    return {e.track_id for e in result.edits}


def peak(result, track_id, cc=1):
    return max(v for e in result.edits if e.track_id == track_id and e.cc == cc for _, v in e.events)


def test_melody_doubling():
    s = fresh()
    m = find_melody(s, s.meter.bar_to_beat(1), s.meter.bar_to_beat(3))
    assert set(m.track_ids) == ids(s, "Flute", "Violins 1"), names(s, m.track_ids)


def test_high_pad_is_not_melody():
    s = fresh()
    m = find_melody(s, s.meter.bar_to_beat(9), s.meter.bar_to_beat(11))
    assert set(m.track_ids) == ids(s, "Violins 1"), names(s, m.track_ids)


def test_melody_crescendo_is_silent_and_targeted():
    s = fresh()
    r = Conductor(s).handle("the melody needs to crescendo at bar 9")
    assert r.message is None, r.message
    assert edited(r) == ids(s, "Violins 1"), names(s, edited(r))
    vln = next(iter(ids(s, "Violins 1")))
    assert peak(r, vln) >= 95   # ~60 baseline + 0.3 * 127


def test_bigger_existing_crescendo():
    s = fresh()
    before = s.track(next(iter(ids(s, "Horns")))).cc_at(1, s.meter.bar_to_beat(17) - 0.01)
    r = Conductor(s).handle("okay i need that crescendo at the end to be larger")
    assert r.message is None, r.message
    horns = next(iter(ids(s, "Horns")))
    assert horns in edited(r)
    assert peak(r, horns) > before + 10, (before, peak(r, horns))


def test_countermelody_asks_then_obeys():
    s = fresh()
    c = Conductor(s)
    r = c.handle("melody crescendo bars 13-14")
    assert r.message and "Which one" in r.message, r.message
    r2 = c.handle("both")
    assert r2.message is None
    assert ids(s, "Trumpet") <= edited(r2) and ids(s, "Violins 1") <= edited(r2)


def test_section_target():
    s = fresh()
    r = Conductor(s).handle("brass a little softer in bar 3")
    assert r.message is None
    assert edited(r) == ids(s, "Horns"), names(s, edited(r))   # trumpet is resting in bar 3


def test_speaks_only_when_needed():
    s = fresh()
    c = Conductor(s)
    assert c.handle("choir louder at bar 2").message        # nothing mapped
    assert "Where" in c.handle("crescendo here").message      # never played, no bar given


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
