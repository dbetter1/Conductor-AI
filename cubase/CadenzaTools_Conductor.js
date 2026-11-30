// Conductor hands for Cubase/Nuendo: a MIDI Remote script.
//
// Install: copy this file to
//   macOS:   ~/Documents/Steinberg/Cubase/MIDI Remote/Driver Scripts/Local/cadenzatools/conductor/
//   Windows: %USERPROFILE%\Documents\Steinberg\Cubase\MIDI Remote\Driver Scripts\Local\cadenzatools\conductor\
// then restart Cubase (or reload scripts). The Conductor app creates the "Conductor Hands" port
// pair, so the script finds it on its own.
//
// What it reports to the app (only Cubase knows these):
//   every track's name, in mixer order, with record-arm / mute / solo / selected state and meter
//   the transport state, and the primary time display (set it to Bars+Beats)
// What it does for the app:
//   arm and disarm tracks, start / stop / record, cycle, punch in/out, set locators at the cursor
//
// Messages are SysEx: F0 7D 43 4E <command> <payload> F7 (see conductor/hands.py).
// UNTESTED against a running Cubase: the API names below follow the MIDI Remote API v1
// documentation and need checking in Cubase 12+ (marked VERIFY).

var midiremote_api = require('midiremote_api_v1')

var deviceDriver = midiremote_api.makeDeviceDriver('Cadenza Tools', 'Conductor', 'Cadenza Tools')
var midiInput = deviceDriver.mPorts.makeMidiInput()
var midiOutput = deviceDriver.mPorts.makeMidiOutput()

deviceDriver.makeDetectionUnit().detectPortPair(midiInput, midiOutput)
    .expectInputNameEquals('Conductor Hands')
    .expectOutputNameEquals('Conductor Hands')

var SCRIPT_VERSION = 1
var BANK_SIZE = 128            // tracks visible at once; the app pages for bigger templates
var HEADER = [0xF0, 0x7D, 0x43, 0x4E]

// Cubase -> app
var H_HELLO = 0x01, H_TRACK = 0x02, H_STATE = 0x03, H_TRANSPORT = 0x04, H_TIME = 0x05, H_METER = 0x06,
    H_BANK = 0x07, H_SELECTED = 0x08
// app -> Cubase
var C_ARM = 0x41, C_TRANSPORT = 0x42, C_BANK = 0x43, C_REFRESH = 0x44
// state bits
var ARMED = 1, MUTED = 2, SOLOED = 4, SELECTED = 8, MONITOR = 16
var T_PLAYING = 1, T_RECORDING = 2, T_CYCLE = 4

// ------------------------------------------------------------------ encoding
function send(activeDevice, command, payload) {
    midiOutput.sendMidi(activeDevice, HEADER.concat([command]).concat(payload).concat([0xF7]))
}

function u14(n) { return [(n >> 7) & 0x7F, n & 0x7F] }

function text(s) {
    // UTF-8, then each byte as two nibbles
    var utf8 = unescape(encodeURIComponent(s || ''))
    var out = []
    for (var i = 0; i < utf8.length && i < 255; ++i) {
        var b = utf8.charCodeAt(i)
        out.push(b >> 4, b & 0x0F)
    }
    return out
}

// ------------------------------------------------------------------ surface + page
var surface = deviceDriver.mSurface
var page = deviceDriver.mMapping.makePage('Conductor')

var bankZone = page.mHostAccess.mMixConsole.makeMixerBankZone('Conductor tracks')
    .excludeInputChannels()
    .excludeOutputChannels()

var bankPage = 0
var tracks = []                 // per bank slot: { name, state, level, vars }

function stateOf(t) { return t.state }

function sendTrack(activeDevice, slot) {
    var t = tracks[slot]
    send(activeDevice, H_TRACK, u14(bankPage * BANK_SIZE + slot).concat([t.state & 0x7F]).concat(text(t.name)))
}

function setBit(activeDevice, slot, bit, on) {
    var t = tracks[slot]
    var before = t.state
    t.state = on ? (t.state | bit) : (t.state & ~bit)
    if (t.state !== before && t.name)
        send(activeDevice, H_STATE, u14(bankPage * BANK_SIZE + slot).concat([t.state & 0x7F]))
}

function makeSlot(slot) {
    var channel = bankZone.makeMixerBankChannel()
    var t = { name: '', state: 0, level: 0, vars: {} }
    tracks.push(t)

    function bindToggle(key, hostValue, bit) {
        var v = surface.makeCustomValueVariable('cn_' + key + '_' + slot)
        page.makeValueBinding(v, hostValue).setTypeToggle()
        v.mOnProcessValueChange = function (activeDevice, value) { setBit(activeDevice, slot, bit, value > 0.5) }
        t.vars[key] = v
    }
    bindToggle('arm', channel.mValue.mRecordEnable, ARMED)
    bindToggle('mute', channel.mValue.mMute, MUTED)
    bindToggle('solo', channel.mValue.mSolo, SOLOED)
    bindToggle('sel', channel.mValue.mSelected, SELECTED)
    bindToggle('mon', channel.mValue.mMonitorEnable, MONITOR)

    // the meter: MIDI activity on MIDI tracks, level on instrument tracks (VERIFY: mVUMeter)
    var meter = surface.makeCustomValueVariable('cn_vu_' + slot)
    page.makeValueBinding(meter, channel.mValue.mVUMeter)
    meter.mOnProcessValueChange = function (activeDevice, value) {
        var level = Math.round(value * 127)
        var crossed = (level > 2) !== (t.level > 2)
        if (crossed || Math.abs(level - t.level) >= 16) {
            t.level = level
            if (t.name)
                send(activeDevice, H_METER, u14(bankPage * BANK_SIZE + slot).concat([level & 0x7F]))
        }
    }

    channel.mOnTitleChange = function (activeDevice, activeMapping, objectTitle, valueTitle) {
        t.name = objectTitle || ''
        sendTrack(activeDevice, slot)
    }
}

for (var i = 0; i < BANK_SIZE; ++i)
    makeSlot(i)

// bank paging, for templates with more than BANK_SIZE tracks
var nextBank = surface.makeCustomValueVariable('cn_next_bank')
var resetBank = surface.makeCustomValueVariable('cn_reset_bank')
page.makeActionBinding(nextBank, bankZone.mAction.mNextBank)
page.makeActionBinding(resetBank, bankZone.mAction.mResetBank)          // VERIFY: mResetBank

// the selected track, by name
page.mHostAccess.mTrackSelection.mMixerChannel.mOnTitleChange = function (activeDevice, activeMapping, objectTitle) {
    send(activeDevice, H_SELECTED, text(objectTitle))
}

// ------------------------------------------------------------------ transport
var transport = page.mHostAccess.mTransport
var transportState = 0

function transportVar(key, hostValue, bit) {
    var v = surface.makeCustomValueVariable('cn_t_' + key)
    page.makeValueBinding(v, hostValue).setTypeToggle()
    v.mOnProcessValueChange = function (activeDevice, value) {
        if (!bit) return
        var before = transportState
        transportState = value > 0.5 ? (transportState | bit) : (transportState & ~bit)
        if (transportState !== before)
            send(activeDevice, H_TRANSPORT, [transportState & 0x7F])
    }
    return v
}
var tStart = transportVar('start', transport.mValue.mStart, T_PLAYING)
var tStop = transportVar('stop', transport.mValue.mStop, 0)
var tRecord = transportVar('record', transport.mValue.mRecord, T_RECORDING)
var tCycle = transportVar('cycle', transport.mValue.mCycleActive, T_CYCLE)

function commandVar(key, category, command) {
    var v = surface.makeCustomValueVariable('cn_c_' + key)
    page.makeCommandBinding(v, category, command)                       // VERIFY: command names
    return v
}
var cLeftHere = commandVar('left', 'Transport', 'Set Left Locator')
var cRightHere = commandVar('right', 'Transport', 'Set Right Locator')
var cToLeft = commandVar('toleft', 'Transport', 'To Left Locator')
var cPunchIn = commandVar('punchin', 'Transport', 'Punch In')
var cPunchOut = commandVar('punchout', 'Transport', 'Punch Out')
var punchIn = false, punchOut = false

// the primary time display, as text (set it to Bars+Beats). VERIFY: mOnChangeTime
transport.mTimeDisplay.mPrimary.mTransportLocator.mOnChangeTime = function (activeDevice, activeMapping, time) {
    send(activeDevice, H_TIME, text(time))
}

// ------------------------------------------------------------------ commands from the app
function press(activeDevice, v) {
    v.setProcessValue(activeDevice, 1)
    v.setProcessValue(activeDevice, 0)
}

function setToggle(activeDevice, v, on) {
    v.setProcessValue(activeDevice, on ? 1 : 0)
}

midiInput.mOnSysex = function (activeDevice, data) {
    // with or without the F0 / F7 framing (VERIFY which one Cubase passes)
    var d = []
    for (var i = 0; i < data.length; ++i) d.push(data[i])
    if (d[0] === 0xF0) d = d.slice(1)
    if (d[d.length - 1] === 0xF7) d = d.slice(0, d.length - 1)
    if (d.length < 4 || d[0] !== 0x7D || d[1] !== 0x43 || d[2] !== 0x4E)
        return
    var cmd = d[3]
    var b = d.slice(4)
    if (cmd === C_ARM) {
        var index = (b[0] << 7) | b[1]
        var slot = index - bankPage * BANK_SIZE
        if (slot >= 0 && slot < BANK_SIZE)
            setToggle(activeDevice, tracks[slot].vars.arm, b[2] === 1)
    } else if (cmd === C_TRANSPORT) {
        switch (b[0]) {
            case 1: press(activeDevice, tStart); break
            case 2: press(activeDevice, tStop); break
            case 3: setToggle(activeDevice, tRecord, true); break
            case 4: setToggle(activeDevice, tCycle, true); break
            case 5: setToggle(activeDevice, tCycle, false); break
            case 6: if (!punchIn) { press(activeDevice, cPunchIn); punchIn = true } break
            case 7: if (punchIn) { press(activeDevice, cPunchIn); punchIn = false } break
            case 8: if (!punchOut) { press(activeDevice, cPunchOut); punchOut = true } break
            case 9: if (punchOut) { press(activeDevice, cPunchOut); punchOut = false } break
            case 10: press(activeDevice, cLeftHere); break
            case 11: press(activeDevice, cRightHere); break
            case 12: press(activeDevice, cToLeft); break
        }
    } else if (cmd === C_BANK) {
        var wanted = (b[0] << 7) | b[1]
        press(activeDevice, resetBank)
        for (var k = 0; k < wanted; ++k)
            press(activeDevice, nextBank)
        bankPage = wanted
        send(activeDevice, H_BANK, u14(bankPage).concat(u14(BANK_SIZE)))
    } else if (cmd === C_REFRESH) {
        refresh(activeDevice)
    }
}

function refresh(activeDevice) {
    send(activeDevice, H_HELLO, [SCRIPT_VERSION])
    send(activeDevice, H_BANK, u14(bankPage).concat(u14(BANK_SIZE)))
    for (var s = 0; s < tracks.length; ++s)
        if (tracks[s].name)
            sendTrack(activeDevice, s)
    send(activeDevice, H_TRANSPORT, [transportState & 0x7F])
}

deviceDriver.mOnActivate = function (activeDevice) {
    refresh(activeDevice)
}
