#include "LinkClient.h"

#include <juce_audio_processors/juce_audio_processors.h>

namespace
{
constexpr int kMaxEventsPerFrame = 4000;
constexpr int kReconnectMs = 1000;
constexpr int kIdleWaitMs = 2;

uint64_t randomUid()
{
    auto& r = juce::Random::getSystemRandom();
    return ((uint64_t) (uint32_t) r.nextInt() << 32 | (uint32_t) r.nextInt()) | 1u;
}
} // namespace

LinkClient::LinkClient (uint8_t r, uint8_t f, bool thruDefault)
    : juce::Thread ("Conductor Link"), role (r), face (f), thruByDefault (thruDefault), uid (randomUid())
{
    records.resize ((size_t) fifoSize);
    for (auto& s : slots)
        s.events.reserve (4096);
    out.reserve (1 << 16);
    pendingEvents.reserve (kMaxEventsPerFrame);

    const auto env = juce::SystemStats::getEnvironmentVariable ("CONDUCTOR_LINK_PORT", {});
    if (env.getIntValue() > 0)
        port = env.getIntValue();
}

LinkClient::~LinkClient()
{
    signalThreadShouldExit();
    stopThread (2000);
    disconnect();
}

void LinkClient::start()
{
    // give the host a moment to restore our saved id before the first HELLO
    nextAttemptMs = juce::Time::getMillisecondCounter() + 300;
    startThread (juce::Thread::Priority::low);
}

void LinkClient::setUid (uint64_t newUid)
{
    if (newUid == 0 || newUid == uid.load())
        return;
    uid.store (newUid);
    uidChanged.store (true);   // the worker reconnects with the new id
}

void LinkClient::setTrackInfo (std::optional<juce::String> name, std::optional<uint32_t> colour)
{
    {
        const juce::SpinLock::ScopedLockType l (infoLock);
        trackName = std::move (name);
        trackColour = colour;
    }
    trackInfoDirty.store (true);
}

juce::String LinkClient::getTrackName() const
{
    const juce::SpinLock::ScopedLockType l (infoLock);
    return trackName.value_or (juce::String());
}

//==============================================================================
bool LinkClient::push (const Record& r) noexcept
{
    const auto scope = fifo.write (1);
    if (scope.blockSize1 + scope.blockSize2 < 1)
        return false;
    records[(size_t) (scope.blockSize1 > 0 ? scope.startIndex1 : scope.startIndex2)] = r;
    return true;
}

//==============================================================================
void LinkClient::run()
{
    while (! threadShouldExit())
    {
        if (uidChanged.exchange (false) && socket.isConnected())
            disconnect();                                  // reconnect under the restored id

        if (! socket.isConnected() && juce::Time::getMillisecondCounter() >= nextAttemptMs)
            if (! tryConnect())
                nextAttemptMs = juce::Time::getMillisecondCounter() + kReconnectMs;

        if (socket.isConnected() && trackInfoDirty.exchange (false))
            sendTrackInfo();

        drain();
        flush();
        if (socket.isConnected())
            readIncoming();
        sweepSlots();
        wait (kIdleWaitMs);
    }
}

bool LinkClient::tryConnect()
{
    if (! socket.connect ("127.0.0.1", port, 200))
        return false;
    connected.store (true);
    in.clear();
    sendHello();
    trackInfoDirty.store (true);
    return true;
}

void LinkClient::disconnect()
{
    socket.close();
    connected.store (false);
    out.clear();
    pendingEvents.clear();
}

void LinkClient::sendHello()
{
    link::Writer w (out);
    w.begin (link::HELLO);
    w.u16 (link::kVersion);
    w.u64 (uid.load());
    w.u8 (role);
    w.f64 (sampleRate.load());
    w.str (juce::PluginHostType().getHostDescription());
    w.str (JucePlugin_VersionString);
    w.u8 (face);
    w.u8 (thru() ? 1 : 0);
    w.end();
}

void LinkClient::sendTrackInfo()
{
    std::optional<juce::String> name;
    std::optional<uint32_t> colour;
    {
        const juce::SpinLock::ScopedLockType l (infoLock);
        name = trackName;
        colour = trackColour;
    }
    link::Writer w (out);
    w.begin (link::TRACK);
    w.u8 (name.has_value() ? 1 : 0);
    w.str (name.value_or (juce::String()).toStdString());
    w.u32 (colour.value_or (0));
    w.end();
}

//==============================================================================
void LinkClient::drain()
{
    const bool live = socket.isConnected();
    link::Writer w (out);

    auto flushEvents = [&]
    {
        if (pendingEvents.empty())
            return;
        w.begin (link::EVENTS);
        w.u16 ((uint16_t) pendingEvents.size());
        for (const auto& e : pendingEvents)
            w.event (e);
        w.end();
        pendingEvents.clear();
    };

    const int ready = fifo.getNumReady();
    if (ready == 0)
        return;
    const auto scope = fifo.read (ready);

    auto handle = [&] (const Record& r)
    {
        if (! live)
            return;                                   // nobody listening: drop
        if (r.kind == Record::Event)
        {
            pendingEvents.push_back ({ r.x[0], r.a, r.b, r.c });
            if ((int) pendingEvents.size() >= kMaxEventsPerFrame)
                flushEvents();
            return;
        }
        flushEvents();                                // keep order: events before what follows
        switch (r.kind)
        {
            case Record::Transport:
                w.begin (link::TRANSPORT);
                w.u8 (r.a);
                w.f64 (r.x[0]);          // ppq
                w.f64 (r.x[1]);          // bpm
                w.f64 (r.x[2]);          // bar start
                w.u16 ((uint16_t) r.u);  // numerator
                w.u16 ((uint16_t) r.v);  // denominator
                w.f64 (r.x[3]);          // loop start
                w.f64 (r.x[4]);          // loop end
                w.f64 (r.x[5]);          // seconds
                w.end();
                break;
            case Record::SegBegin:
                w.begin (link::SEG_BEGIN);
                w.u32 (r.u);
                w.f64 (r.x[0]);
                w.end();
                break;
            case Record::SegEnd:
                w.begin (link::SEG_END);
                w.u32 (r.u);
                w.f64 (r.x[0]);
                w.u8 (r.a);
                w.end();
                break;
            case Record::Tempo:
                w.begin (link::TEMPO);
                w.f64 (r.x[0]);
                w.f64 (r.x[1]);
                w.end();
                break;
            case Record::WriteStatus:
                w.begin (link::WRITE_STATUS);
                w.u32 (r.u);
                w.u8 (r.a);
                w.f64 (r.x[0]);
                w.u32 (r.v);
                w.u32 (r.w);
                w.end();
                break;
            case Record::Event:
                break;
        }
    };

    for (int i = 0; i < scope.blockSize1; ++i)
        handle (records[(size_t) (scope.startIndex1 + i)]);
    for (int i = 0; i < scope.blockSize2; ++i)
        handle (records[(size_t) (scope.startIndex2 + i)]);
    flushEvents();
}

void LinkClient::flush()
{
    if (out.empty() || ! socket.isConnected())
    {
        out.clear();
        return;
    }
    size_t sent = 0;
    while (sent < out.size())
    {
        const int n = socket.write (out.data() + sent, (int) (out.size() - sent));
        if (n <= 0)
        {
            disconnect();
            nextAttemptMs = juce::Time::getMillisecondCounter() + kReconnectMs;
            return;
        }
        sent += (size_t) n;
    }
    out.clear();
}

void LinkClient::readIncoming()
{
    uint8_t buf[8192];
    while (socket.isConnected() && socket.waitUntilReady (true, 0) == 1)
    {
        const int n = socket.read (buf, (int) sizeof (buf), false);
        if (n <= 0)
        {
            disconnect();
            nextAttemptMs = juce::Time::getMillisecondCounter() + kReconnectMs;
            return;
        }
        in.append (buf, (size_t) n);
    }
    const bool ok = in.drain ([this] (uint8_t type, const uint8_t* p, size_t len) { handleFrame (type, p, len); });
    if (! ok)
        disconnect();
}

void LinkClient::handleFrame (uint8_t type, const uint8_t* p, size_t n)
{
    link::Reader r (p, n);
    switch (type)
    {
        case link::SCHEDULE:
            publishSchedule (r);
            break;
        case link::CANCEL:
            cancelId.store (r.u32());
            break;
        case link::SET_THRU:
        {
            const auto mode = r.u8();
            if (r.ok() && mode <= link::THRU_DEFAULT)
                thruMode.store (mode);
            break;
        }
        case link::REKEY:
        {
            const auto newUid = r.u64();
            if (r.ok() && newUid != 0)
            {
                uid.store (newUid);          // already registered under this id by the app
                if (onUidChanged)
                    onUidChanged();
            }
            break;
        }
        default:
            break;                           // WELCOME and anything newer
    }
}

void LinkClient::publishSchedule (link::Reader& r)
{
    sweepSlots();
    int index = -1;
    for (int i = 0; i < (int) slots.size(); ++i)
        if (slots[(size_t) i].state.load() == ScheduleSlot::Free) { index = i; break; }
    if (index < 0)
        return;                               // the app resends if nothing comes back

    auto& s = slots[(size_t) index];
    s.id = r.u32();
    s.flags = r.u8();
    s.start = r.f64();
    s.end = r.f64();
    const auto count = r.u32();
    s.events.clear();
    s.lanes.clear();
    for (uint32_t i = 0; i < count && r.ok(); ++i)
    {
        s.events.push_back (r.event());
        s.lanes.add (s.events.back().status, s.events.back().d1);
    }
    if (! r.ok())
        return;
    std::stable_sort (s.events.begin(), s.events.end(),
                      [] (const link::Event& a, const link::Event& b) { return a.ppq < b.ppq; });

    s.state.store (ScheduleSlot::Ready);
    const int old = pending.exchange (index);
    if (old >= 0)
        slots[(size_t) old].state.store (ScheduleSlot::Free);   // superseded before it was taken
}

void LinkClient::sweepSlots()
{
    for (auto& s : slots)
        if (s.state.load() == ScheduleSlot::Retired)
        {
            s.events.clear();
            s.state.store (ScheduleSlot::Free);
        }
}
