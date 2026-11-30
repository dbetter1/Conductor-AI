// The plugin's connection to the Conductor app.
//
// Threading:
//   audio thread   -> push() records into a lock-free FIFO; takes schedules from fixed slots
//   worker thread  -> drains the FIFO into frames, owns the socket, (re)connects, parses
//                     schedules from the app and publishes them to the audio thread
// The audio thread never locks, allocates or touches the socket.
#pragma once

#include <juce_core/juce_core.h>

#include <array>
#include <atomic>
#include <functional>
#include <optional>

#include "Protocol.h"

class LinkClient final : private juce::Thread
{
public:
    /** One thing that happened on the audio thread, on its way to the app. */
    struct Record
    {
        enum Kind : uint8_t { Event, Transport, SegBegin, SegEnd, Tempo, WriteStatus };
        Kind kind = Event;
        uint8_t a = 0, b = 0, c = 0;   // Event: status d1 d2 | Transport: flags | SegEnd: flags | WriteStatus: state
        uint32_t u = 0, v = 0, w = 0;  // ids, counts, time signature
        double x[6] {};                // positions, tempo, seconds
    };

    /** An edit schedule from the app, handed to the audio thread through a fixed slot. */
    struct ScheduleSlot
    {
        enum State { Free, Ready, Active, Retired };
        std::atomic<int> state { Free };
        uint32_t id = 0;
        uint8_t flags = 0;
        double start = 0, end = 0;
        std::vector<link::Event> events;
        link::LaneMask lanes;          // what the schedule writes, so MIDI thru in those lanes is dropped
    };

    /** role and face are fixed per build; thruByDefault is where the plugin finds itself (see LinkProcessor). */
    LinkClient (uint8_t role, uint8_t face, bool thruByDefault);
    ~LinkClient() override;

    void start();

    // ---- any thread
    void setUid (uint64_t newUid);
    uint64_t getUid() const noexcept                 { return uid.load(); }
    void setSampleRate (double sr) noexcept          { sampleRate.store (sr); }
    void setTrackInfo (std::optional<juce::String> name, std::optional<uint32_t> colour);
    bool isConnected() const noexcept                { return connected.load(); }
    /** Whether MIDI that reaches the plugin also leaves it. The app can override the default. */
    bool thru() const noexcept
    {
        const int m = thruMode.load();
        return m == link::THRU_DEFAULT ? thruByDefault : m == link::THRU_ON;
    }
    juce::String getTrackName() const;

    /** Called on the worker thread when the app gives this instance a new id (duplicated track). */
    std::function<void()> onUidChanged;

    // ---- audio thread
    bool push (const Record& r) noexcept;
    int takePendingSchedule() noexcept               { return pending.exchange (-1); }
    ScheduleSlot& slot (int i) noexcept              { return slots[(size_t) i]; }
    void retire (int i) noexcept                     { slots[(size_t) i].state.store (ScheduleSlot::Retired); }
    uint32_t takeCancel() noexcept                   { return cancelId.exchange (0); }

private:
    void run() override;
    bool tryConnect();
    void disconnect();
    void sendHello();
    void sendTrackInfo();
    void drain();
    void flush();
    void readIncoming();
    void handleFrame (uint8_t type, const uint8_t* p, size_t n);
    void publishSchedule (link::Reader& r);
    void sweepSlots();

    const uint8_t role, face;
    const bool thruByDefault;
    std::atomic<int> thruMode { link::THRU_DEFAULT };
    std::atomic<uint64_t> uid;
    std::atomic<bool> uidChanged { false }, trackInfoDirty { true }, connected { false };
    std::atomic<double> sampleRate { 0.0 };

    juce::SpinLock infoLock;
    std::optional<juce::String> trackName;
    std::optional<uint32_t> trackColour;

    static constexpr int fifoSize = 1 << 15;
    juce::AbstractFifo fifo { fifoSize };
    std::vector<Record> records;

    std::array<ScheduleSlot, 4> slots;
    std::atomic<int> pending { -1 };
    std::atomic<uint32_t> cancelId { 0 };

    juce::StreamingSocket socket;
    int port = link::kDefaultPort;
    juce::uint32 nextAttemptMs = 0;
    std::vector<uint8_t> out;
    link::FrameBuffer in;
    std::vector<link::Event> pendingEvents;

    JUCE_DECLARE_NON_COPYABLE_WITH_LEAK_DETECTOR (LinkClient)
};
