"""The standalone app: one text box, wired to every branch.

    python -m conductor.app [--tracks tracks.json] [--no-hands] [--midi-fallback] [--port N]

Branches and what each is trusted for:
  Conductor Link (plugin, in the DAW)  exact timeline, tempo, meter, every MIDI event, coverage,
                                       its own track's name, sample-accurate writing
  Hands (Cubase MIDI Remote)           track list and names, arm/mute/solo, DAW position labels,
                                       arming and running the record pass
  MIDI fallback (virtual port)         ears for setups without the plugin
  This app                             the whole piece in memory (and on disk), naming, the brain

Like the product, the app prints nothing unless it has to ask, can't do something, or broke.
Lines starting with "/" are for us, not the conductor: /status, /tracks, /quit.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time

from .capture import guess_section
from .engine import Conductor, Result
from .hands import (CMD_LEFT_LOCATOR_HERE, CMD_PUNCH_IN_OFF, CMD_PUNCH_IN_ON, CMD_PUNCH_OUT_OFF,
                    CMD_PUNCH_OUT_ON, CMD_RECORD, CMD_RIGHT_LOCATOR_HERE, CMD_STOP, Hands,
                    parse_bar_label)
from .hearing import Pass
from .identity import Identity
from .intent import Interpreter
from .link import protocol as P
from .link.server import LinkConnection, LinkServer
from .model import Session, Track
from .writer import LinkWriter, WritePlan

PRE_ROLL_BARS = 1
LISTEN_PORT = "Conductor Listen"      # MIDI fallback: tracks send here, one channel each, plus clock + SPP
WRITE_PORT = "Conductor Write"        # MIDI fallback: tracks record from here, on their channel


def default_store() -> str:
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/Conductor")
    if sys.platform == "win32":
        return os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "Conductor")
    return os.path.expanduser("~/.local/share/conductor")


class ConductorApp:
    def __init__(self, port: int = P.DEFAULT_PORT, identity: Identity | None = None,
                 interpreter: Interpreter | None = None, store: str | None = None, hands: Hands | None = None,
                 listen: bool = False):
        self.session = Session()
        self.lock = threading.RLock()
        self.identity = identity or Identity()
        self.server = LinkServer(self, port)
        self.writer = LinkWriter(self.server)
        self.conductor = Conductor(self.session, interpreter)
        self.hands = hands
        self.store = store
        self.plans: list[WritePlan] = []      # edits waiting to be recorded; [0] is on the plugins now
        self.notices: list[str] = []          # things the app must tell the composer
        self._recorder: threading.Thread | None = None
        self.listener = None          # MIDI fallback ears + voice, for setups without the plugin
        self.midi_writer = None
        self._listen = listen

    def start(self) -> "ConductorApp":
        self.server.start()
        if self._listen:
            from .capture import MidiListener
            from .writer import MidiWriter
            names = {k: v for k, v in self.identity.overrides.items() if k.startswith(LISTEN_PORT + ":")}
            self.midi_writer = MidiWriter(WRITE_PORT)
            self.listener = MidiListener(self.session, None, [LISTEN_PORT], lock=self.lock,
                                         on_clock=self.midi_writer.clock)
            self.listener.track_map.update(names)
            self.listener.start()
        if self.hands is not None:
            self.hands.on_change = self._on_hands
            try:
                self.hands.open()
            except Exception as e:          # no virtual MIDI on this system: run without hands
                self.hands = None
                self.notices.append(f"Hands unavailable: {e}")
        return self

    def stop(self) -> None:
        self.server.stop()
        if self.listener:
            self.listener.stop()
        if self.hands:
            self.hands.close()

    # ================================================================ the text box
    def direct(self, text: str) -> str | None:
        with self.lock:
            result: Result = self.conductor.handle(text)
            if result.edits:
                msg = self.write(result)
                if msg:
                    return msg
            return result.message

    def write(self, result: Result) -> str | None:
        plan, missing = self.writer.plan(self.session, result.edits)
        fallback = [t for t in missing if t.startswith(LISTEN_PORT + ":")]
        if fallback and self.midi_writer is not None:
            edits = [e for e in result.edits if e.track_id in fallback]
            start, end = self.midi_writer.load(edits, {t: int(t.rsplit(":", 1)[1]) for t in fallback})
            names = ", ".join(f"{self.session.track(t).name} (from {WRITE_PORT} ch {t.rsplit(':', 1)[1]})"
                              for t in fallback)
            msg = f"Ready. Arm {names} and record {self._bars((start, end))} in Replace mode."
            return msg if not plan.jobs else msg + " " + (self._queue(plan) or "")
        if missing and not plan.jobs:
            return "I can't reach the plugin on those tracks, so nothing was written."
        return self._queue(plan)

    def _queue(self, plan: WritePlan) -> str | None:
        self.plans.append(plan)
        if len(self.plans) == 1:
            return self._activate(plan)
        return f"Queued {self._bars(plan.punch)}; it records after {self._bars(self.plans[0].punch)}."

    @property
    def plan(self) -> WritePlan | None:
        return self.plans[0] if self.plans else None

    def _activate(self, plan: WritePlan) -> str | None:
        """Hand the plan to the plugins, then record it with the hands, or ask the composer to."""
        self.writer.send(plan)
        bars = self._bars(plan.punch)
        if self.hands is None or not self.hands.state.connected:
            names = ", ".join(self.session.track(t).name for t in plan.track_ids)
            return f"Ready. Arm {names} and record {bars} in Replace mode."
        unmapped = [t for t in plan.track_ids
                    if self.identity.hands_index(t, self.session.track(t).name) is None]
        if unmapped:
            names = ", ".join(self.session.track(t).name for t in unmapped)
            return f"Ready, but I can't arm {names} myself. Arm and record {bars} in Replace mode."
        self._recorder = threading.Thread(target=self._record_pass, args=(plan,), daemon=True)
        self._recorder.start()
        return None

    def _protected(self, tid: str) -> set:
        """Lanes holding our edits that the DAW hasn't recorded yet: a pass must not undo them."""
        out: set = set()
        for plan in self.plans:
            out |= plan.lanes().get(tid, set())
        return out

    def _bars(self, rng: tuple[float, float] | None) -> str:
        if not rng:
            return ""
        tl = self.session.timeline
        a, b = tl.beat_to_bar(rng[0]), tl.beat_to_bar(rng[1])
        return f"bars {int(a)}–{max(int(a), int(b - 1e-6))}"

    def _record_pass(self, plan: WritePlan) -> None:
        """Hands: arm the targets, punch over the edit, run a pre-roll and record, then tidy up."""
        h, tl = self.hands, self.session.timeline
        start, end = plan.punch
        indices = [self.identity.hands_index(t, self.session.track(t).name) for t in plan.track_ids]
        step = lambda: time.sleep(0.05)
        for i in indices:
            h.arm(i, True)
            step()
        h.locate(tl.beat_to_seconds(start))
        step()
        h.transport(CMD_LEFT_LOCATOR_HERE)
        h.locate(tl.beat_to_seconds(end))
        step()
        h.transport(CMD_RIGHT_LOCATOR_HERE)
        h.transport(CMD_PUNCH_IN_ON)
        h.transport(CMD_PUNCH_OUT_ON)
        pre = tl.bar_to_beat(max(1, tl.beat_to_bar(start) - PRE_ROLL_BARS))
        h.locate(tl.beat_to_seconds(pre))
        step()
        h.transport(CMD_RECORD)
        deadline = time.monotonic() + tl.beat_to_seconds(end) - tl.beat_to_seconds(pre) + 10
        while not plan.done and time.monotonic() < deadline:
            time.sleep(0.05)
        h.transport(CMD_STOP)
        h.transport(CMD_PUNCH_IN_OFF)
        h.transport(CMD_PUNCH_OUT_OFF)
        for i in indices:
            h.arm(i, False)
        if not plan.done:
            self.writer.cancel(plan)
            self.notices.append("The record pass didn't finish; the edit may be partly written.")

    # ================================================================ Link sink
    def link_connected(self, conn: LinkConnection) -> None:
        with self.lock:
            self._restore(conn)
            self._rename(conn)

    def link_track_info(self, conn: LinkConnection) -> None:
        with self.lock:
            self._rename(conn)

    def link_transport(self, conn: LinkConnection, t: P.Transport) -> None:
        with self.lock:
            s = self.session
            s.playing, s.recording = t.playing, t.recording
            s.cycle = (t.loop_start, t.loop_end) if t.looping and t.loop_end > t.loop_start else None
            if not t.playing:
                s.playhead = t.ppq
                if t.bpm > 0 and t.seconds >= 0:
                    tl = s.timeline
                    tl.seconds_offset += t.seconds - tl.beat_to_seconds(t.ppq)
                self._anchor_bars()
            else:
                self.identity.learner.playing(time.monotonic())

    def link_heard_events(self, conn: LinkConnection, events) -> None:
        now = time.monotonic()
        learner = self.identity.learner
        for _, status, d1, d2 in events:
            kind = status & 0xF0
            if kind in (0x80, 0x90):
                learner.note(conn.track_id((status & 0x0F) + 1), d1, kind == 0x90 and d2 > 0, now)

    def link_pass(self, conn: LinkConnection, heard: Pass, end: float) -> None:
        with self.lock:
            def make(tid: str) -> Track:
                ch = None if conn.role == P.ROLE_INLINE else int(tid.rsplit(":", 1)[1])
                return Track(tid, "", channel=ch)

            changed = heard.finish(self.session, end, make_track=make, known=conn.known_tracks,
                                   audible=self._audible, keep=self._protected)
            if heard.recording and self.plans and self.plans[0].done:
                # written and recorded: from now on, hearing the DAW is the truth again
                self.plans.pop(0)
                self.writer.clear_finished()
                if self.plans:
                    msg = self._activate(self.plans[0])
                    if msg:
                        self.notices.append(msg)
            if self.identity.relearn() or changed:
                self._rename(conn)
            self._save(conn)

    def link_live(self, conn: LinkConnection, events) -> None:
        pass

    def link_write_status(self, conn: LinkConnection, status: P.WriteStatus) -> None:
        with self.lock:
            self.writer.on_status(status)

    def link_disconnected(self, conn: LinkConnection) -> None:
        pass

    # ================================================================ hands
    def _on_hands(self, kind: str, value) -> None:
        if kind == "meter":
            self.identity.learner.meter(value.index, value.level, time.monotonic())
            return
        with self.lock:
            if kind == "track":
                self.identity.hands_names[value.index] = value.name
                for conn in list(self.server.connections.values()):
                    self._rename(conn)
            elif kind == "time":
                self._anchor_bars()

    def _audible(self, tid: str) -> bool | None:
        if self.hands is None:
            return None
        idx = self.identity.hands_index(tid, self.session.tracks[tid].name if tid in self.session.tracks else "")
        return None if idx is None else self.hands.state.audible(idx)

    def _anchor_bars(self) -> None:
        """While stopped, the DAW's bar label at the playhead pins our bar numbering."""
        h = self.hands
        if h is None or not h.state.bar_label or self.session.playing:
            return
        label = parse_bar_label(h.state.bar_label)
        if label is not None:
            tl = self.session.timeline
            tl.anchor_bar(tl.bar_start(self.session.playhead), label)

    # ================================================================ naming and storage
    def _rename(self, conn: LinkConnection) -> None:
        for tid in conn.known_tracks():
            t = self.session.tracks.get(tid)
            if t is None:
                continue
            nm = self.identity.name(tid, inline=conn.role == P.ROLE_INLINE, host_name=conn.track_name,
                                    channels_seen=len(conn.channels))
            if t.name != nm.name:
                t.name, t.section = nm.name, nm.section or guess_section(nm.name)
            if conn.role == P.ROLE_INLINE and conn.track_color:
                t.color = conn.track_color

    def _store_path(self, conn: LinkConnection) -> str | None:
        return os.path.join(self.store, f"{conn.key}.json") if self.store else None

    def _save(self, conn: LinkConnection) -> None:
        path = self._store_path(conn)
        if not path:
            return
        os.makedirs(self.store, exist_ok=True)
        tracks = [self.session.tracks[t].to_dict() for t in conn.known_tracks() if t in self.session.tracks]
        data = {"timeline": self.session.timeline.to_dict(), "tracks": tracks, "channels": sorted(conn.channels)}
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)

    def _restore(self, conn: LinkConnection) -> None:
        """Reopening a project: what this instance heard last time comes back without a replay."""
        path = self._store_path(conn)
        if not path or not os.path.exists(path):
            return
        with open(path) as f:
            data = json.load(f)
        conn.channels.update(data.get("channels", []))
        for td in data.get("tracks", []):
            if td["id"] not in self.session.tracks:
                self.session.tracks[td["id"]] = Track.from_dict(td)
        if not self.session.heard():
            from .timeline import Timeline
            self.session.timeline = Timeline.from_dict(data["timeline"])

    # ================================================================ debugging
    def status(self) -> str:
        with self.lock:
            s = self.session
            tl = s.timeline
            lines = [f"link instances: {len(self.server.connections)}  port {self.server.port}"]
            lines += [f"  {c.describe()}: {len(c.known_tracks())} tracks" for c in self.server.connections.values()]
            lines += [f"hands: {'connected' if self.hands and self.hands.state.connected else 'no'}",
                      f"meters: {tl.describe()}  tempo at 0: {tl.tempo_at(0):.2f}",
                      f"heard bars: {s.describe()['heard_bars']}"]
            for t in s.tracks.values():
                lines.append(f"  {t.id:<22} {t.name:<24} {len(t.notes):>5} notes  cc {sorted(t.cc)}")
            return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Conductor: one text box for your DAW.")
    ap.add_argument("--port", type=int, default=P.DEFAULT_PORT)
    ap.add_argument("--tracks", help="optional track names, tracks.json")
    ap.add_argument("--no-hands", action="store_true", help="don't open the Cubase MIDI Remote port")
    ap.add_argument("--no-store", action="store_true", help="don't remember what was heard between runs")
    ap.add_argument("--listen", action="store_true",
                    help="also listen on the 'Conductor Listen' MIDI port (setups without the plugin)")
    args = ap.parse_args(argv)

    app = ConductorApp(port=args.port, identity=Identity.load(args.tracks),
                       store=None if args.no_store else default_store(),
                       hands=None if args.no_hands else Hands(), listen=args.listen).start()
    try:
        for line in iter(lambda: input("> "), None):
            line = line.strip()
            for n in app.notices:
                print(n)
            app.notices.clear()
            if not line:
                continue
            if line in ("/quit", "/exit"):
                break
            if line.startswith("/status") or line.startswith("/tracks"):
                print(app.status())
                continue
            msg = app.direct(line)
            if msg:
                print(msg)
    except (EOFError, KeyboardInterrupt):
        pass
    finally:
        app.stop()


if __name__ == "__main__":
    main()
