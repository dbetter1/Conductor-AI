# Conductor Link: one plugin, built for every slot a DAW might offer it.
#
# Every build is called "Conductor Link" in the DAW and runs the same code; only the slot differs:
#   ConductorLink            audio effect with MIDI in/out (VST3 + AU). The main one: on the master,
#                            a bus, or any insert. Audio passes through untouched.
#   ConductorLinkMidiFX      MIDI effect (AU only), for Logic's MIDI FX slot on each track: Logic
#                            never sends MIDI to the master.
#   ConductorLinkInstrument  instrument (VST3 only), for Cubase's instrument rack, in case a setup
#                            can't send MIDI to an insert.
#
#   cmake -B build -DCMAKE_BUILD_TYPE=Release
#   cmake --build build --config Release
#
# JUCE: uses plugin/external/JUCE if present, -DJUCE_DIR=/path/to/JUCE if given,
# otherwise fetches JUCE 8.0.15. JUCE is AGPLv3 / commercial: get the right licence before selling.
cmake_minimum_required(VERSION 3.22)

if(APPLE AND NOT CMAKE_OSX_DEPLOYMENT_TARGET)
    set(CMAKE_OSX_DEPLOYMENT_TARGET "11.0" CACHE STRING "")
endif()
option(CONDUCTOR_UNIVERSAL "Build arm64 + x86_64 on macOS" OFF)
if(APPLE AND CONDUCTOR_UNIVERSAL)
    set(CMAKE_OSX_ARCHITECTURES "arm64;x86_64" CACHE STRING "" FORCE)
endif()

project(ConductorLink VERSION 0.1.0 LANGUAGES C CXX)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

set(JUCE_DIR "" CACHE PATH "Path to a JUCE checkout")
if(JUCE_DIR)
    add_subdirectory(${JUCE_DIR} JUCE)
elseif(EXISTS ${CMAKE_CURRENT_SOURCE_DIR}/external/JUCE/CMakeLists.txt)
    add_subdirectory(external/JUCE)
else()
    include(FetchContent)
    FetchContent_Declare(JUCE GIT_REPOSITORY https://github.com/juce-framework/JUCE.git GIT_TAG 8.0.15 GIT_SHALLOW TRUE)
    FetchContent_MakeAvailable(JUCE)
endif()

option(CONDUCTOR_INSTALL_PLUGINS "Copy the built plugins into the user's plug-in folders" OFF)

# face: 0 instrument, 1 MIDI effect, 2 audio effect (CONDUCTOR_FACE in LinkProcessor.h)
function(conductor_link target file_name code face formats)
    if(face EQUAL 0)
        set(kind_args IS_SYNTH TRUE IS_MIDI_EFFECT FALSE VST3_CATEGORIES Instrument Tools
                      AU_MAIN_TYPE kAudioUnitType_MusicDevice)
    elseif(face EQUAL 1)
        set(kind_args IS_SYNTH FALSE IS_MIDI_EFFECT TRUE VST3_CATEGORIES Fx Tools
                      AU_MAIN_TYPE kAudioUnitType_MIDIProcessor)
    else()
        set(kind_args IS_SYNTH FALSE IS_MIDI_EFFECT FALSE VST3_CATEGORIES Fx Tools
                      AU_MAIN_TYPE kAudioUnitType_MusicEffect)
    endif()
    juce_add_plugin(${target}
        PRODUCT_NAME "${file_name}"
        PLUGIN_NAME "Conductor Link"
        COMPANY_NAME "Cadenza Tools"
        BUNDLE_ID "com.cadenzatools.${target}"
        PLUGIN_MANUFACTURER_CODE Cdza
        PLUGIN_CODE ${code}
        DESCRIPTION "Lets the Conductor app hear and write your MIDI"
        FORMATS ${formats}
        NEEDS_MIDI_INPUT TRUE
        NEEDS_MIDI_OUTPUT TRUE
        ${kind_args}
        EDITOR_WANTS_KEYBOARD_FOCUS FALSE
        COPY_PLUGIN_AFTER_BUILD ${CONDUCTOR_INSTALL_PLUGINS})

    target_sources(${target} PRIVATE
        Source/LinkProcessor.cpp
        Source/LinkClient.cpp
        Source/LinkEditor.cpp)

    target_compile_definitions(${target} PUBLIC
        CONDUCTOR_FACE=${face}
        JUCE_WEB_BROWSER=0
        JUCE_USE_CURL=0
        JUCE_VST3_CAN_REPLACE_VST2=0)

    target_link_libraries(${target}
        PRIVATE
            juce::juce_audio_utils
        PUBLIC
            juce::juce_recommended_config_flags
            juce::juce_recommended_lto_flags
            juce::juce_recommended_warning_flags)
endfunction()

if(APPLE)
    conductor_link(ConductorLink           "Conductor Link"            CdLk 2 "VST3;AU")
    conductor_link(ConductorLinkMidiFX     "Conductor Link MIDI FX"    CdLf 1 "AU")
else()
    conductor_link(ConductorLink           "Conductor Link"            CdLk 2 "VST3")
endif()
conductor_link(ConductorLinkInstrument     "Conductor Link Instrument" CdLi 0 "VST3")

# A tiny host that loads the built plugin and plays a MIDI file into it (tests/test_plugin.py).
option(CONDUCTOR_BUILD_HARNESS "Build the plugin test host" ON)
if(CONDUCTOR_BUILD_HARNESS)
    juce_add_console_app(LinkHarness PRODUCT_NAME "LinkHarness")
    target_sources(LinkHarness PRIVATE harness/LinkHarness.cpp)
    target_compile_definitions(LinkHarness PRIVATE
        JUCE_PLUGINHOST_VST3=1
        JUCE_PLUGINHOST_AU=0
        JUCE_WEB_BROWSER=0
        JUCE_USE_CURL=0)
    target_link_libraries(LinkHarness PRIVATE
        juce::juce_audio_processors
        juce::juce_recommended_config_flags
        juce::juce_recommended_warning_flags)
endif()
