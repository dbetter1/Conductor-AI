// Conductor Link wire protocol, plugin side. Mirrors conductor/link/protocol.py; spec in docs/PROTOCOL.md.
//
// Plain TCP on 127.0.0.1. Every frame: u32 length (of what follows), u8 type, payload.
// Little-endian. Strings: u16 byte length + UTF-8.
#pragma once

#include <cmath>
#include <cstdint>
#include <cstring>
#include <string>
#include <vector>

namespace link
{
constexpr uint16_t kVersion = 1;
constexpr int kDefaultPort = 47823;

enum : uint8_t
{
    // plugin -> app
    HELLO = 0x01, TRACK = 0x02, TRANSPORT = 0x03, SEG_BEGIN = 0x04, EVENTS = 0x05,
    SEG_END = 0x06, WRITE_STATUS = 0x07, BYE = 0x08, TEMPO = 0x09,
    // app -> plugin
    SCHEDULE = 0x81, CANCEL = 0x82, REKEY = 0x83, WELCOME = 0x84, SET_THRU = 0x85
};

// role: how the app tells tracks apart. Hub: one track per MIDI channel. Inline: the instance's one track.
enum : uint8_t { ROLE_SEND = 0, ROLE_INLINE = 1 };
// face: which slot this build goes in (all of them are "Conductor Link" in the DAW)
enum : uint8_t { FACE_INSTRUMENT = 0, FACE_MIDI_FX = 1, FACE_EFFECT = 2 };
// SET_THRU modes
enum : uint8_t { THRU_OFF = 0, THRU_ON = 1, THRU_DEFAULT = 2 };
enum : uint8_t { F_PLAYING = 1, F_RECORDING = 2, F_LOOPING = 4, F_OFFLINE = 8 };
enum : uint8_t { SEG_LOSSY = 1 };
enum : uint8_t { ONLY_WHILE_RECORDING = 1 };
enum : uint8_t { W_WAITING = 0, W_WRITING = 1, W_DONE = 2, W_CANCELLED = 3 };

struct Event
{
    double ppq;
    uint8_t status, d1, d2;
};

/** The lanes a schedule writes: per channel, 128 controllers plus bend, pressure, program, poly.
    While a schedule writes, MIDI passing through in these lanes is dropped, so only the new curve
    leaves the plugin. Notes are never part of it. */
struct LaneMask
{
    uint32_t bits[16][5] {};

    static int slot (uint8_t status, uint8_t d1, int& bit)
    {
        switch (status & 0xF0)
        {
            case 0xB0: bit = d1 & 31; return (d1 & 127) >> 5;
            case 0xE0: bit = 0; return 4;
            case 0xD0: bit = 1; return 4;
            case 0xC0: bit = 2; return 4;
            case 0xA0: bit = 3; return 4;
            default:   return -1;
        }
    }

    void clear() { std::memset (bits, 0, sizeof (bits)); }

    void add (uint8_t status, uint8_t d1)
    {
        int bit = 0;
        const int w = slot (status, d1, bit);
        if (w >= 0)
            bits[status & 0x0F][w] |= 1u << bit;
    }

    bool has (uint8_t status, uint8_t d1) const
    {
        int bit = 0;
        const int w = slot (status, d1, bit);
        return w >= 0 && (bits[status & 0x0F][w] >> bit) & 1u;
    }
};

/** Where in (after, at] a change most likely sits: the coarsest grid point inside it. */
inline double snapChange (double after, double at)
{
    for (double grid : { 4.0, 2.0, 1.0, 0.5, 0.25, 0.125, 0.0625 })
    {
        const double p = std::ceil ((after + 1e-9) / grid) * grid;
        if (p <= at + 1e-9)
            return p;
    }
    return at;
}

//==============================================================================
class Writer
{
public:
    explicit Writer (std::vector<uint8_t>& out) : buf (out) {}

    void begin (uint8_t type)
    {
        start = buf.size();
        u32 (0);
        u8 (type);
    }

    void end()
    {
        const auto len = (uint32_t) (buf.size() - start - 4);
        std::memcpy (buf.data() + start, &len, 4); // little-endian hosts only (x86, arm64)
    }

    void u8 (uint8_t v)   { buf.push_back (v); }
    void u16 (uint16_t v) { raw (&v, 2); }
    void u32 (uint32_t v) { raw (&v, 4); }
    void u64 (uint64_t v) { raw (&v, 8); }
    void f64 (double v)   { raw (&v, 8); }

    void str (const std::string& s)
    {
        const auto n = (uint16_t) std::min<size_t> (s.size(), 65535);
        u16 (n);
        raw (s.data(), n);
    }

    void event (const Event& e)
    {
        f64 (e.ppq);
        u8 (e.status);
        u8 (e.d1);
        u8 (e.d2);
    }

private:
    void raw (const void* p, size_t n)
    {
        auto* b = static_cast<const uint8_t*> (p);
        buf.insert (buf.end(), b, b + n);
    }

    std::vector<uint8_t>& buf;
    size_t start = 0;
};

//==============================================================================
class Reader
{
public:
    Reader (const uint8_t* d, size_t n) : data (d), size (n) {}

    bool ok() const { return ! failed; }
    uint8_t  u8()  { uint8_t v = 0;  raw (&v, 1); return v; }
    uint16_t u16() { uint16_t v = 0; raw (&v, 2); return v; }
    uint32_t u32() { uint32_t v = 0; raw (&v, 4); return v; }
    uint64_t u64() { uint64_t v = 0; raw (&v, 8); return v; }
    double   f64() { double v = 0;   raw (&v, 8); return v; }

    Event event()
    {
        Event e;
        e.ppq = f64();
        e.status = u8();
        e.d1 = u8();
        e.d2 = u8();
        return e;
    }

private:
    void raw (void* p, size_t n)
    {
        if (pos + n > size) { failed = true; return; }
        std::memcpy (p, data + pos, n);
        pos += n;
    }

    const uint8_t* data;
    size_t size, pos = 0;
    bool failed = false;
};

/** Pulls whole frames out of a byte stream. */
class FrameBuffer
{
public:
    void append (const uint8_t* d, size_t n) { buf.insert (buf.end(), d, d + n); }

    /** Calls fn (type, payload, payloadSize) for each complete frame. Returns false on a corrupt stream. */
    template <typename Fn>
    bool drain (Fn&& fn)
    {
        size_t pos = 0;
        while (buf.size() - pos >= 4)
        {
            uint32_t len = 0;
            std::memcpy (&len, buf.data() + pos, 4);
            if (len == 0 || len > (64u << 20))
                return false;
            if (buf.size() - pos < 4 + (size_t) len)
                break;
            fn (buf[pos + 4], buf.data() + pos + 5, (size_t) len - 1);
            pos += 4 + len;
        }
        buf.erase (buf.begin(), buf.begin() + (std::ptrdiff_t) pos);
        return true;
    }

    void clear() { buf.clear(); }

private:
    std::vector<uint8_t> buf;
};
} // namespace link
