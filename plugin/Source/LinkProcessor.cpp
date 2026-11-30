#include "LinkProcessor.h"
#include "LinkEditor.h"

namespace
{
constexpr double kSegTolerance = 0.01;   // beats: a playhead further than this from where it should be is a jump
constexpr uint32_t kStateMagic = 0x434E444C; // "CNDL"

bool thruByDefault()
{
   #if CONDUCTOR_FACE == 0
    return false;                    // a hub: tracks record its output, so nothing may echo
   #elif CONDUCTOR_FACE == 1
    return true;                     // in the track's own MIDI path: the instrument needs the notes
   #else
    // Cubase never puts a third-party plugin in a track's MIDI path, so there it's always a hub.
    // Elsewhere it might sit in front of an instrument, and must never silence it.
    const juce::PluginHostType host;
    return ! (host.isCubase() || host.isNuendo());
   #endif
}
} // namespace

juce::AudioProcessor::BusesProperties LinkProcessor::busesForFace()
{
   #if CONDUCTOR_FACE == 0
    return BusesProperties().withOutput ("Output", juce::AudioChannelSet::stereo(), true);
   #elif CONDUCTOR_FACE == 1
    return {};
   #else
    return BusesProperties()
        .withInput ("Input", juce::AudioChannelSet::stereo(), true)
        .withOutput ("Output", juce::AudioChannelSet::stereo(), true);
   #endif
}

LinkProcessor::LinkProcessor()
    : juce::AudioProcessor (busesForFace()),
      client (CONDUCTOR_FACE == 1 ? link::ROLE_INLINE : link::ROLE_SEND, (uint8_t) CONDUCTOR_FACE, thruByDefault())
{
    // a duplicated track copies our saved id; the app hands out a fresh one, which we must save
    client.onUidChanged = [this] { triggerAsyncUpdate(); };
    client.start();
}

LinkProcessor::~LinkProcessor()
{
    cancelPendingUpdate();
}

void LinkProcessor::handleAsyncUpdate()
{
    updateHostDisplay (ChangeDetails().withNonParameterStateChanged (true));
}

bool LinkProcessor::isBusesLayoutSupported (const BusesLayout& layouts) const
{
   #if CONDUCTOR_FACE == 0
    const auto out = layouts.getMainOutputChannelSet();
    return out == juce::AudioChannelSet::stereo() || out == juce::AudioChannelSet::mono();
   #elif CONDUCTOR_FACE == 1
    return layouts.getMainOutputChannelSet().isDisabled() || layouts.getMainOutputChannels() <= 2;
   #else
    // any bus the DAW has, mono to immersive, as long as what goes in comes out
    const auto out = layouts.getMainOutputChannelSet();
    return ! out.isDisabled() && layouts.getMainInputChannelSet() == out;
   #endif
}

void LinkProcessor::prepareToPlay (double sr, int samplesPerBlock)
{
    sampleRate = sr > 0 ? sr : 44100.0;
    client.setSampleRate (sampleRate);
    outMidi.ensureSize ((size_t) juce::jmax (4096, samplesPerBlock * 8));
}

//==============================================================================
LinkProcessor::Play LinkProcessor::readPlayHead() const
{
    Play p;
    auto* head = getPlayHead();
    if (head == nullptr)
        return p;
    const auto pos = head->getPosition();
    if (! pos.hasValue())
        return p;

    p.playing = pos->getIsPlaying();
    p.recording = pos->getIsRecording();
    p.looping = pos->getIsLooping();
    if (const auto ppq = pos->getPpqPosition()) { p.ppq = *ppq; p.hasPpq = true; }
    if (const auto bpm = pos->getBpm()) if (*bpm > 0) p.bpm = *bpm;
    if (const auto ts = pos->getTimeSignature()) if (ts->numerator > 0 && ts->denominator > 0)
    {
        p.num = ts->numerator;
        p.den = ts->denominator;
    }
    const double qpb = p.num * 4.0 / p.den;
    if (const auto bar = pos->getPpqPositionOfLastBarStart())
        p.barStart = *bar;
    else
        p.barStart = std::floor (p.ppq / qpb + 1e-9) * qpb;   // host doesn't say: assume bars from 0
    if (const auto loop = pos->getLoopPoints()) { p.loopStart = loop->ppqStart; p.loopEnd = loop->ppqEnd; }
    if (const auto secs = pos->getTimeInSeconds()) p.seconds = *secs;
    return p;
}

uint8_t LinkProcessor::flagsFor (const Play& p) const
{
    return (uint8_t) ((p.playing ? link::F_PLAYING : 0) | (p.recording ? link::F_RECORDING : 0)
                    | (p.looping ? link::F_LOOPING : 0) | (isNonRealtime() ? link::F_OFFLINE : 0));
}

void LinkProcessor::pushTransport (const Play& p)
{
    LinkClient::Record r;
    r.kind = LinkClient::Record::Transport;
    r.a = flagsFor (p);
    r.u = (uint32_t) p.num;
    r.v = (uint32_t) p.den;
    r.x[0] = p.ppq;
    r.x[1] = p.bpm;
    r.x[2] = p.barStart;
    r.x[3] = p.loopStart;
    r.x[4] = p.loopEnd;
    r.x[5] = p.seconds;
    client.push (r);
    lastReport = { r.a, p.bpm, p.barStart, p.num, p.den };
    samplesSinceReport = 0;
}

void LinkProcessor::beginSegment (const Play& p)
{
    pushTransport (p);
    LinkClient::Record r;
    r.kind = LinkClient::Record::SegBegin;
    r.u = ++segId;
    r.x[0] = p.ppq;
    segLossy = ! client.push (r);
    segOpen = true;
    lastBpm = p.bpm;
}

void LinkProcessor::endSegment (double end)
{
    LinkClient::Record r;
    r.kind = LinkClient::Record::SegEnd;
    r.u = segId;
    r.x[0] = end;
    r.a = segLossy ? link::SEG_LOSSY : 0;
    client.push (r);
    segOpen = false;
}

void LinkProcessor::pushEvent (double ppq, const uint8_t* data, int size)
{
    if (size < 1 || data[0] < 0x80 || data[0] >= 0xF0)
        return;                                      // channel messages only (no SysEx, no realtime)
    LinkClient::Record r;
    r.kind = LinkClient::Record::Event;
    r.a = data[0];
    r.b = size > 1 ? data[1] : 0;
    r.c = size > 2 ? data[2] : 0;
    r.x[0] = ppq;
    if (! client.push (r) && segOpen)
        segLossy = true;                             // the app won't trust this segment
}

//==============================================================================
void LinkProcessor::takeSchedule()
{
    const int next = client.takePendingSchedule();
    if (next >= 0)
    {
        if (activeSlot >= 0)
            client.retire (activeSlot);
        activeSlot = next;
        client.slot (next).state.store (LinkClient::ScheduleSlot::Active);
        schedPos = 0;
        schedCursor = -1.0e300;
        emittedCount = 0;
        reportedWriting = false;
        pushWriteStatus (link::W_WAITING);
    }
    if (const auto cancel = client.takeCancel(); cancel != 0 && activeSlot >= 0 && client.slot (activeSlot).id == cancel)
    {
        pushWriteStatus (link::W_CANCELLED);
        client.retire (activeSlot);
        activeSlot = -1;
    }
}

void LinkProcessor::pushWriteStatus (uint8_t state)
{
    if (activeSlot < 0)
        return;
    const auto& s = client.slot (activeSlot);
    LinkClient::Record r;
    r.kind = LinkClient::Record::WriteStatus;
    r.u = s.id;
    r.a = state;
    r.x[0] = schedPos > 0 ? s.events[schedPos - 1].ppq : 0.0;
    r.v = emittedCount;
    r.w = (uint32_t) (s.events.size() - schedPos);
    client.push (r);
}

const LinkClient::ScheduleSlot* LinkProcessor::applyingSchedule (bool recording)
{
    if (activeSlot < 0)
        return nullptr;
    const auto& s = client.slot (activeSlot);
    return (s.flags & link::ONLY_WHILE_RECORDING) && ! recording ? nullptr : &s;
}

void LinkProcessor::passThrough (const juce::MidiBuffer& midi, double ppq0, double ppqPerSample,
                                 const LinkClient::ScheduleSlot* sched)
{
    for (const auto m : midi)
    {
        if (sched != nullptr && m.numBytes > 0)
        {
            const double ppq = ppq0 + m.samplePosition * ppqPerSample;
            if (ppq >= sched->start - 1e-9 && ppq < sched->end - 1e-9
                && sched->lanes.has (m.data[0], m.numBytes > 1 ? m.data[1] : 0))
                continue;                             // the old curve in a lane we're replacing
        }
        outMidi.addEvent (m.data, m.numBytes, m.samplePosition);
    }
}

void LinkProcessor::emitScheduled (double ppq0, double ppq1, double ppqPerSample, int numSamples)
{
    if (activeSlot < 0)
        return;
    auto& s = client.slot (activeSlot);
    const auto& ev = s.events;
    if (std::abs (ppq0 - schedCursor) > kSegTolerance) // a new pass, a locate, a punch: start where the host is
        schedPos = (size_t) (std::lower_bound (ev.begin(), ev.end(), ppq0 - 1e-9,
                                               [] (const link::Event& e, double p) { return e.ppq < p; })
                             - ev.begin());
    schedCursor = ppq1;
    bool any = false;
    while (schedPos < ev.size() && ev[schedPos].ppq < ppq1 - 1e-9)
    {
        const auto& e = ev[schedPos++];
        const int offset = juce::jlimit (0, juce::jmax (0, numSamples - 1),
                                         (int) std::lround ((e.ppq - ppq0) / ppqPerSample));
        const uint8_t bytes[3] { e.status, e.d1, e.d2 };
        const int size = ((e.status & 0xF0) == 0xC0 || (e.status & 0xF0) == 0xD0) ? 2 : 3;
        outMidi.addEvent (bytes, size, offset);
        ++emittedCount;
        any = true;
    }
    if (any && ! reportedWriting)
    {
        reportedWriting = true;
        writing.store (true);
        pushWriteStatus (link::W_WRITING);
    }
    if (schedPos >= ev.size() && reportedWriting && ppq1 >= s.end - 1e-9)
    {
        pushWriteStatus (link::W_DONE);               // the whole punch range has gone by
        client.retire (activeSlot);
        activeSlot = -1;
        writing.store (false);
    }
}

//==============================================================================
void LinkProcessor::processBlock (juce::AudioBuffer<float>& audio, juce::MidiBuffer& midi)
{
    juce::ScopedNoDenormals noDenormals;
   #if CONDUCTOR_FACE != 2
    audio.clear();                                    // the effect passes audio through untouched
   #endif
    outMidi.clear();
    takeSchedule();
    const bool thru = client.thru();

    const int numSamples = audio.getNumSamples();
    const Play p = readPlayHead();

    if (p.playing && p.hasPpq)
    {
        const double ppqPerSample = p.bpm / 60.0 / sampleRate;
        const double ppq0 = p.ppq;
        const double ppq1 = ppq0 + numSamples * ppqPerSample;

        if (segOpen && std::abs (ppq0 - expectedPpq) > kSegTolerance)
            endSegment (expectedPpq);                 // a jump: locate, cycle wrap, scrub
        if (! segOpen)
        {
            beginSegment (p);
        }
        else
        {
            if (std::abs (p.bpm - lastBpm) > 1e-6)
            {
                LinkClient::Record r;
                r.kind = LinkClient::Record::Tempo;
                r.x[0] = link::snapChange (prevBlockStart, ppq0);
                r.x[1] = p.bpm;
                client.push (r);
                lastBpm = p.bpm;
            }
            const Report now { flagsFor (p), p.bpm, p.barStart, p.num, p.den };
            if (now != lastReport)
                pushTransport (p);
        }

        for (const auto m : midi)
            pushEvent (ppq0 + m.samplePosition * ppqPerSample, m.data, m.numBytes);

        if (const auto* sched = applyingSchedule (p.recording))
        {
            if (thru)
                passThrough (midi, ppq0, ppqPerSample, sched);
            emitScheduled (ppq0, ppq1, ppqPerSample, numSamples);
        }
        else if (thru)
        {
            passThrough (midi, ppq0, ppqPerSample, nullptr);
        }
        prevBlockStart = ppq0;
        expectedPpq = ppq1;
    }
    else
    {
        if (segOpen)
            endSegment (expectedPpq);
        for (const auto m : midi)
            pushEvent (p.ppq, m.data, m.numBytes);   // auditioning while stopped: "live", not part of the piece
        if (thru)
            passThrough (midi, p.ppq, 0.0, nullptr);

        samplesSinceReport += numSamples;
        const Report now { flagsFor (p), p.bpm, p.barStart, p.num, p.den };
        const bool moved = std::abs (p.ppq - lastStoppedPpq) > 1e-6;
        if ((now != lastReport || moved) && samplesSinceReport > (int) (sampleRate * 0.05))
        {
            pushTransport (p);
            lastStoppedPpq = p.ppq;
        }
    }

    midi.swapWith (outMidi);                         // thru (if on) plus what we write
}

//==============================================================================
void LinkProcessor::getStateInformation (juce::MemoryBlock& destData)
{
    juce::MemoryOutputStream s (destData, false);
    s.writeInt ((int) kStateMagic);
    s.writeInt64 ((juce::int64) client.getUid());
}

void LinkProcessor::setStateInformation (const void* data, int sizeInBytes)
{
    juce::MemoryInputStream s (data, (size_t) sizeInBytes, false);
    if (sizeInBytes >= 12 && (uint32_t) s.readInt() == kStateMagic)
        client.setUid ((uint64_t) s.readInt64());
}

void LinkProcessor::updateTrackProperties (const TrackProperties& properties)
{
    client.setTrackInfo (properties.name, properties.colourARGB);
}

juce::AudioProcessorEditor* LinkProcessor::createEditor()
{
    return new LinkEditor (*this);
}

juce::AudioProcessor* JUCE_CALLTYPE createPluginFilter()
{
    return new LinkProcessor();
}
