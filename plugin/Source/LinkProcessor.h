// Conductor Link: the part of Conductor that lives inside the DAW.
//
// What it is trusted for (what only code in the audio engine knows exactly):
//   * the timeline on every block: ppq, tempo, time signature, the current bar's downbeat,
//     play/record/loop state, loop points, project seconds, offline render
//   * every MIDI event that reaches it, stamped to its sample, so its position is exact
//   * which stretches were heard unbroken (segments), so the app replaces exactly those
//   * its own track's name and colour, when the host shares them
//   * writing: scheduled edits leave its MIDI output at their exact sample while the host records
//
// One plugin, "Conductor Link" in every DAW, built for each slot a DAW might put it in
// (CONDUCTOR_FACE, see plugin/CMakeLists.txt):
//   2  audio effect: the master, a bus or any insert. Audio passes through untouched. It hears any
//      MIDI the DAW routes to it, one track per channel (Cubase: MIDI sends to the Stereo Out insert).
//   1  MIDI effect: one track's MIDI path (Logic's MIDI FX slot). That track is its one track.
//   0  instrument: Cubase's instrument rack, for setups that can't send MIDI to an insert.
//
// MIDI thru: whether MIDI that reaches the plugin also leaves it. On when the plugin may sit in a
// track's own MIDI path (MIDI FX, or the effect outside Cubase), so it never silences a track. Off
// where its output is only ever recorded (instrument, effect in Cubase), so nothing echoes back.
// While a schedule writes, thru drops the old events in the lanes being written, so only the new
// curve leaves the plugin. The app can override thru (SET_THRU).
#pragma once

#include <juce_audio_processors/juce_audio_processors.h>

#include "LinkClient.h"

#ifndef CONDUCTOR_FACE
 #define CONDUCTOR_FACE 2
#endif

class LinkProcessor final : public juce::AudioProcessor,
                            private juce::AsyncUpdater
{
public:
    LinkProcessor();
    ~LinkProcessor() override;

    void prepareToPlay (double sampleRate, int samplesPerBlock) override;
    void releaseResources() override {}
    bool isBusesLayoutSupported (const BusesLayout& layouts) const override;
    void processBlock (juce::AudioBuffer<float>&, juce::MidiBuffer&) override;
    using juce::AudioProcessor::processBlock;

    juce::AudioProcessorEditor* createEditor() override;
    bool hasEditor() const override                     { return true; }

    const juce::String getName() const override         { return JucePlugin_Name; }
    bool acceptsMidi() const override                   { return true; }
    bool producesMidi() const override                  { return true; }
    bool isMidiEffect() const override                  { return CONDUCTOR_FACE == 1; }
    double getTailLengthSeconds() const override        { return 0.0; }

    int getNumPrograms() override                       { return 1; }
    int getCurrentProgram() override                    { return 0; }
    void setCurrentProgram (int) override               {}
    const juce::String getProgramName (int) override    { return {}; }
    void changeProgramName (int, const juce::String&) override {}

    void getStateInformation (juce::MemoryBlock& destData) override;
    void setStateInformation (const void* data, int sizeInBytes) override;
    void updateTrackProperties (const TrackProperties& properties) override;

    LinkClient& getClient() noexcept                    { return client; }
    bool isWriting() const noexcept                     { return writing.load(); }

private:
    struct Play
    {
        bool playing = false, recording = false, looping = false, hasPpq = false;
        double ppq = 0, bpm = 120, barStart = 0, loopStart = 0, loopEnd = 0, seconds = -1;
        int num = 4, den = 4;
    };

    struct Report
    {
        uint8_t flags = 0;
        double bpm = 0, barStart = 0;
        int num = 0, den = 0;
        bool operator!= (const Report& o) const
        {
            return flags != o.flags || std::abs (bpm - o.bpm) > 1e-6 || std::abs (barStart - o.barStart) > 1e-6
                || num != o.num || den != o.den;
        }
    };

    static BusesProperties busesForFace();
    Play readPlayHead() const;
    uint8_t flagsFor (const Play& p) const;
    void pushTransport (const Play& p);
    void beginSegment (const Play& p);
    void endSegment (double end);
    void pushEvent (double ppq, const uint8_t* data, int size);
    void takeSchedule();
    const LinkClient::ScheduleSlot* applyingSchedule (bool recording);
    void passThrough (const juce::MidiBuffer& midi, double ppq0, double ppqPerSample, const LinkClient::ScheduleSlot* sched);
    void emitScheduled (double ppq0, double ppq1, double ppqPerSample, int numSamples);
    void pushWriteStatus (uint8_t state);
    void handleAsyncUpdate() override;

    LinkClient client;

    // ---- audio thread only
    double sampleRate = 44100.0;
    bool segOpen = false, segLossy = false;
    uint32_t segId = 0;
    double expectedPpq = 0, prevBlockStart = 0, lastBpm = 0;
    Report lastReport;
    double lastStoppedPpq = -1;
    int samplesSinceReport = 0;
    int activeSlot = -1;
    size_t schedPos = 0;
    double schedCursor = -1.0e300;     // where the last block that wrote ended
    uint32_t emittedCount = 0;
    bool reportedWriting = false;
    juce::MidiBuffer outMidi;

    std::atomic<bool> writing { false };

    JUCE_DECLARE_NON_COPYABLE_WITH_LEAK_DETECTOR (LinkProcessor)
};
