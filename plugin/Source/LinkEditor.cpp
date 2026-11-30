#include "LinkEditor.h"
#include "LinkProcessor.h"

LinkEditor::LinkEditor (LinkProcessor& p)
    : juce::AudioProcessorEditor (p), proc (p)
{
    setSize (300, 96);
    startTimerHz (4);
}

void LinkEditor::timerCallback()
{
    const bool c = proc.getClient().isConnected(), w = proc.isWriting();
    if (c != wasConnected || w != wasWriting)
    {
        wasConnected = c;
        wasWriting = w;
        repaint();
    }
}

void LinkEditor::paint (juce::Graphics& g)
{
    g.fillAll (juce::Colour (0xff17181c));
    auto area = getLocalBounds().reduced (14, 12);

    g.setColour (juce::Colours::white);
    g.setFont (juce::FontOptions (16.0f, juce::Font::bold));
    g.drawText (JucePlugin_Name, area.removeFromTop (22), juce::Justification::left);

    const bool connected = proc.getClient().isConnected();
    const auto dot = area.removeFromTop (22);
    g.setColour (proc.isWriting() ? juce::Colour (0xffe0563b) : connected ? juce::Colour (0xff4cc38a) : juce::Colour (0xff7a7d85));
    g.fillEllipse (dot.toFloat().withWidth (10).withHeight (10).translated (0, 6));
    g.setColour (juce::Colour (0xffd0d2d8));
    g.setFont (juce::FontOptions (13.0f));
    const auto status = proc.isWriting() ? juce::String ("Writing")
                      : connected        ? juce::String ("Connected to Conductor")
                                         : juce::String ("Waiting for the Conductor app");
    g.drawText (status, dot.withTrimmedLeft (18), juce::Justification::left);

    g.setColour (juce::Colour (0xff7a7d85));
    g.setFont (juce::FontOptions (11.0f));
    const auto name = proc.getClient().getTrackName();
    const auto id = juce::String::toHexString ((juce::int64) proc.getClient().getUid()).substring (0, 8);
    g.drawText ((name.isNotEmpty() ? name + "  ·  " : juce::String()) + "id " + id,
                area.removeFromTop (20), juce::Justification::left);
}
