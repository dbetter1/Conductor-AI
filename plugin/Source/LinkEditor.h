// A status card, nothing to adjust: the app is the one text box.
#pragma once

#include <juce_audio_processors/juce_audio_processors.h>

class LinkProcessor;

class LinkEditor final : public juce::AudioProcessorEditor,
                         private juce::Timer
{
public:
    explicit LinkEditor (LinkProcessor&);
    ~LinkEditor() override = default;

    void paint (juce::Graphics&) override;

private:
    void timerCallback() override;

    LinkProcessor& proc;
    bool wasConnected = false, wasWriting = false;

    JUCE_DECLARE_NON_COPYABLE_WITH_LEAK_DETECTOR (LinkEditor)
};
