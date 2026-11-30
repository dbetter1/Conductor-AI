// A minimal host for testing the built Conductor Link plugin without a DAW.
//
//   LinkHarness <plugin.vst3|component> <score.mid>
//
// Loads the real plugin binary, gives it a transport (tempo and meter maps from the MIDI file),
// and plays the file into it block by block, sending each (track, channel) pair on its own
// channel like MIDI sends. Commands on stdin, one per line:
//   play <from_ppq> <to_ppq>      play a stretch (chasing controllers at the start, like Cubase)
//   record <from_ppq> <to_ppq>    the same, with the host recording; prints what the plugin outputs
//   audio                         how many audio samples the plugin changed so far: "audio <changed> <total>"
//   quit
// Replies "ok" after each command. Recorded output lines: "out <ppq> <status> <d1> <d2>".
// While playing, the audio buffer carries a test signal, so an effect's pass-through can be checked.
#include <juce_audio_processors/juce_audio_processors.h>

#include <iostream>
#include <map>
#include <string>

namespace
{
struct Ev { double ppq; uint8_t s, a, b; };

struct Score
{
    std::vector<std::pair<double, double>> tempos { { 0.0, 120.0 } };   // ppq, bpm
    std::vector<std::tuple<double, int, int>> meters { { 0.0, 4, 4 } }; // ppq, num, den
    std::vector<Ev> events;

    double tempoAt (double ppq) const
    {
        double bpm = tempos.front().second;
        for (auto& t : tempos) if (t.first <= ppq + 1e-9) bpm = t.second;
        return bpm;
    }

    double ppqToSeconds (double ppq) const
    {
        double secs = 0;
        for (size_t i = 0; i < tempos.size(); ++i)
        {
            const double b0 = tempos[i].first, bpm = tempos[i].second;
            const double b1 = i + 1 < tempos.size() ? tempos[i + 1].first : 1e18;
            if (ppq <= b1) return secs + (ppq - b0) * 60.0 / bpm;
            secs += (b1 - b0) * 60.0 / bpm;
        }
        return secs;
    }

    double secondsToPpq (double s) const
    {
        double secs = 0;
        for (size_t i = 0; i < tempos.size(); ++i)
        {
            const double b0 = tempos[i].first, bpm = tempos[i].second;
            const double b1 = i + 1 < tempos.size() ? tempos[i + 1].first : 1e18;
            const double span = (b1 - b0) * 60.0 / bpm;
            if (s <= secs + span) return b0 + (s - secs) * bpm / 60.0;
            secs += span;
        }
        return tempos.back().first;
    }

    std::tuple<double, int, int> meterAt (double ppq) const
    {
        auto m = meters.front();
        for (auto& x : meters) if (std::get<0> (x) <= ppq + 1e-9) m = x;
        return m;
    }

    double barStart (double ppq) const
    {
        auto [origin, num, den] = meterAt (ppq);
        const double qpb = num * 4.0 / den;
        return origin + std::floor ((ppq - origin) / qpb + 1e-9) * qpb;
    }
};

Score loadScore (const juce::File& f)
{
    Score sc;
    juce::FileInputStream in (f);
    juce::MidiFile mf;
    mf.readFrom (in);
    const double tpq = mf.getTimeFormat();
    std::map<std::pair<int, int>, int> slot;
    bool tempoSeen = false, meterSeen = false;
    for (int t = 0; t < mf.getNumTracks(); ++t)
    {
        const auto* seq = mf.getTrack (t);
        for (int i = 0; i < seq->getNumEvents(); ++i)
        {
            const auto& m = seq->getEventPointer (i)->message;
            const double ppq = m.getTimeStamp() / tpq;
            if (m.isTempoMetaEvent())
            {
                const double bpm = 60.0 / m.getTempoSecondsPerQuarterNote();
                if (! tempoSeen && ppq < 1e-9) sc.tempos = { { 0.0, bpm } };
                else sc.tempos.push_back ({ ppq, bpm });
                tempoSeen = true;
            }
            else if (m.isTimeSignatureMetaEvent())
            {
                int num = 4, den = 4;
                m.getTimeSignatureInfo (num, den);
                if (! meterSeen && ppq < 1e-9) sc.meters = { { 0.0, num, den } };
                else sc.meters.push_back ({ ppq, num, den });
                meterSeen = true;
            }
            else if (m.getChannel() > 0 && ! m.isMetaEvent() && ! m.isSysEx())
            {
                const auto key = std::make_pair (t, m.getChannel());
                if (slot.find (key) == slot.end())
                {
                    if (slot.size() >= 16) continue;
                    const int next = (int) slot.size() + 1;
                    slot[key] = next;
                }
                const auto* raw = m.getRawData();
                const uint8_t status = (uint8_t) ((raw[0] & 0xF0) | (slot[key] - 1));
                uint8_t a = m.getRawDataSize() > 1 ? raw[1] : 0, b = m.getRawDataSize() > 2 ? raw[2] : 0;
                if ((status & 0xF0) == 0x90 && b == 0) { /* note-on velocity 0 = note-off, kept as is */ }
                sc.events.push_back ({ ppq, status, a, b });
            }
        }
    }
    std::stable_sort (sc.events.begin(), sc.events.end(), [] (const Ev& x, const Ev& y)
    {
        if (std::abs (x.ppq - y.ppq) > 1e-12) return x.ppq < y.ppq;
        return x.s < y.s;     // note-offs (0x8n) before note-ons (0x9n) at the same tick
    });
    return sc;
}

class Head final : public juce::AudioPlayHead
{
public:
    juce::Optional<PositionInfo> getPosition() const override { return info; }
    PositionInfo info;
};
} // namespace

int main (int argc, char** argv)
{
    juce::ScopedJuceInitialiser_GUI juceInit;
    if (argc < 3) { std::cerr << "usage: LinkHarness <plugin> <score.mid>\n"; return 2; }

    juce::AudioPluginFormatManager formats;
    juce::addDefaultFormatsToManager (formats);
    juce::OwnedArray<juce::PluginDescription> found;
    juce::KnownPluginList list;
    for (auto* fmt : formats.getFormats())
        list.scanAndAddFile (juce::File (argv[1]).getFullPathName(), true, found, *fmt);
    if (found.isEmpty()) { std::cerr << "no plugin in " << argv[1] << "\n"; return 3; }

    const double sr = 48000.0;
    const int block = 512;
    juce::String err;
    auto plugin = formats.createPluginInstance (*found[0], sr, block, err);
    if (plugin == nullptr) { std::cerr << "load failed: " << err << "\n"; return 4; }

    const Score score = loadScore (juce::File (argv[2]));
    Head head;
    plugin->setPlayHead (&head);
    plugin->enableAllBuses();
    plugin->prepareToPlay (sr, block);
    const int numChannels = juce::jmax (2, plugin->getTotalNumInputChannels(), plugin->getTotalNumOutputChannels());
    juce::AudioBuffer<float> audio (numChannels, block);
    juce::MidiBuffer midi;
    long long audioChanged = 0, audioTotal = 0, signalPos = 0;
    auto signal = [] (int ch, long long i) { return (float) (0.5 * std::sin (0.01 * (double) i + ch)); };

    auto setHead = [&] (double ppq, bool playing, bool recording)
    {
        auto [origin, num, den] = score.meterAt (ppq);
        juce::ignoreUnused (origin);
        juce::AudioPlayHead::PositionInfo p;
        p.setIsPlaying (playing);
        p.setIsRecording (recording);
        p.setPpqPosition (ppq);
        p.setBpm (score.tempoAt (ppq));
        p.setTimeSignature (juce::AudioPlayHead::TimeSignature { num, den });
        p.setPpqPositionOfLastBarStart (score.barStart (ppq));
        p.setTimeInSeconds (score.ppqToSeconds (ppq));
        head.info = p;
    };

    auto idle = [&] (int blocks)        // stopped blocks: lets the plugin close segments and report
    {
        for (int i = 0; i < blocks; ++i)
        {
            midi.clear();
            plugin->processBlock (audio, midi);
            juce::Thread::sleep (2);
        }
    };

    auto run = [&] (double from, double to, bool recording)
    {
        double seconds = score.ppqToSeconds (from);
        bool first = true;
        int n = 0;
        while (true)
        {
            const double ppq0 = score.secondsToPpq (seconds);
            if (ppq0 >= to - 1e-9) break;
            const double ppq1 = score.secondsToPpq (seconds + block / sr);
            const double pps = score.tempoAt (ppq0) / 60.0 / sr;
            setHead (ppq0, true, recording);
            midi.clear();
            if (first)    // chase controller / bend / pressure / program state, like Cubase
            {
                std::map<std::pair<int, int>, Ev> state;
                for (auto& e : score.events)
                {
                    if (e.ppq >= ppq0) break;
                    const int kind = e.s & 0xF0;
                    if (kind == 0xB0) state[{ e.s, e.a }] = e;
                    else if (kind == 0xE0 || kind == 0xD0 || kind == 0xC0) state[{ e.s, -1 }] = e;
                }
                for (auto& [k, e] : state)
                {
                    const uint8_t bytes[3] { e.s, e.a, e.b };
                    midi.addEvent (bytes, ((e.s & 0xF0) == 0xC0 || (e.s & 0xF0) == 0xD0) ? 2 : 3, 0);
                }
                first = false;
            }
            for (auto& e : score.events)
            {
                if (e.ppq < ppq0 - 1e-12) continue;
                if (e.ppq >= ppq1 - 1e-12) break;
                const int off = juce::jlimit (0, block - 1, (int) std::lround ((e.ppq - ppq0) / pps));
                const uint8_t bytes[3] { e.s, e.a, e.b };
                midi.addEvent (bytes, ((e.s & 0xF0) == 0xC0 || (e.s & 0xF0) == 0xD0) ? 2 : 3, off);
            }
            for (int ch = 0; ch < numChannels; ++ch)
                for (int i = 0; i < block; ++i)
                    audio.setSample (ch, i, signal (ch, signalPos + i));
            plugin->processBlock (audio, midi);
            for (int ch = 0; ch < plugin->getTotalNumOutputChannels(); ++ch)
                for (int i = 0; i < block; ++i, ++audioTotal)
                    if (audio.getSample (ch, i) != signal (ch, signalPos + i))
                        ++audioChanged;
            signalPos += block;
            if (recording)
                for (const auto m : midi)
                    std::cout << "out " << juce::String (ppq0 + m.samplePosition * pps, 9) << " "
                              << (int) m.data[0] << " " << (int) m.data[1] << " "
                              << (m.numBytes > 2 ? (int) m.data[2] : 0) << "\n";
            seconds += block / sr;
            if (++n % 8 == 0)
                juce::Thread::sleep (1);   // let the plugin's worker thread keep up
        }
        setHead (to, false, false);
        idle (30);
    };

    setHead (0.0, false, false);
    idle (5);
    std::cout << "ready" << std::endl;

    std::string line;
    while (std::getline (std::cin, line))
    {
        juce::StringArray t;
        t.addTokens (juce::String (line), " ", "");
        t.removeEmptyStrings();
        if (t.isEmpty()) continue;
        if (t[0] == "quit") break;
        if ((t[0] == "play" || t[0] == "record") && t.size() >= 3)
            run (t[1].getDoubleValue(), t[2].getDoubleValue(), t[0] == "record");
        else if (t[0] == "audio")
            std::cout << "audio " << audioChanged << " " << audioTotal << "\n";
        else if (t[0] == "idle")
            idle (t.size() > 1 ? t[1].getIntValue() : 50);
        std::cout << "ok" << std::endl;
    }
    plugin->releaseResources();
    plugin = nullptr;
    return 0;
}
