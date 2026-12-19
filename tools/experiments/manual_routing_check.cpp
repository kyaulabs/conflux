// SPDX-License-Identifier: AGPL-3.0-or-later
// Private-daemon integration only. Run through private_routing_check.py; this
// deliberately refuses an ordinary laptop PipeWire socket. No physical output.
#include "audio/LiveSession.hpp"
#include "audio/LiveStemBuffer.hpp"
#include "audio/StereoRecorder.hpp"
#include "PipeWireInputSamples.hpp"
#include <pipewire/filter.h>
#include <pipewire/pipewire.h>
#include <sndfile.h>
#include <algorithm>
#include <array>
#include <atomic>
#include <bit>
#include <chrono>
#include <spa/monitor/utils.h>
#include <spa/param/route.h>
#include <spa/pod/filter.h>
#include <cmath>
#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <future>
#include <iomanip>
#include <iostream>
#include <memory>
#include <optional>
#include <span>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>
#include <sys/stat.h>
#include <unistd.h>

using namespace std::chrono_literals;
using conflux::audio::CueRouteStatus;
using conflux::audio::LiveSession;
using conflux::audio::PreparedPlayback;
using conflux::audio::RenderCore;
using conflux::audio::RoutePair;
using conflux::audio::RoutingConfig;
using conflux::audio::RoutingSnapshot;
using conflux::audio::StereoRecorder;

namespace {
constexpr std::array<float, 2> masterValue{.0390625F, -.05859375F};
constexpr std::array<float, 2> cueValue{.046875F, .0234375F};
constexpr std::uint64_t startupWarmupFrames = 1024;
std::vector<std::string> checks;
std::filesystem::path diagnosticDirectory;
bool executionDeadlineGate = true;
void require(bool condition, const std::string& description)
{
    if (!condition) throw std::runtime_error(description);
    checks.push_back(description);
}
template<class Predicate> void wait(Predicate&& predicate, const char* description)
{
    const auto deadline = std::chrono::steady_clock::now() + 7s;
    while (!predicate()) {
        if (std::chrono::steady_clock::now() >= deadline) throw std::runtime_error(description);
        std::this_thread::sleep_for(5ms);
    }
}
std::string json(std::string_view value)
{
    std::string result = "\"";
    for (const unsigned char c : value) {
        if (c == '"' || c == '\\') { result += '\\'; result += char(c); }
        else if (c == '\n') result += "\\n";
        else if (c < 32) result += '?';
        else result += char(c);
    }
    return result + '"';
}
void writeChecks(std::ostream& output)
{
    output << '[';
    for (std::size_t i = 0; i < checks.size(); ++i) {
        if (i) output << ',';
        output << json(checks[i]);
    }
    output << ']';
}
void failureDiagnostic(LiveSession& session, const char* stage, const char* message) noexcept
{
    try {
        LiveSession::State state{};
        bool observed = false;
        while (session.pollState(state)) observed = true;
        const auto route = session.routingSnapshot();
        const auto temporary = diagnosticDirectory / "live-failure.json.tmp";
        std::ofstream output(temporary);
        output << "{\"stage\":" << json(stage) << ",\"error\":" << json(message)
               << ",\"execution_deadline_gate\":" << (executionDeadlineGate ? "true" : "false")
               << ",\"session_ready\":" << (session.ready() ? "true" : "false")
               << ",\"state_observed\":" << (observed ? "true" : "false")
               << ",\"state\":{\"callbacks\":" << state.callbacks << ",\"output_frame\":" << state.outputFrame
               << ",\"graph_rate\":" << state.graphRate << ",\"invalid_buffers\":" << state.invalidBuffers
               << ",\"execution_deadline_misses\":" << state.deadlineMisses
               << ",\"applied\":" << state.applied << ",\"rejected\":" << state.rejected
               << ",\"snapshot_drops\":" << state.snapshotDrops << ",\"source_frames\":["
               << state.sourceFrame[0] << ',' << state.sourceFrame[1] << "]}"
               << ",\"routing\":{\"master_ready\":" << (route.masterReady ? "true" : "false")
               << ",\"cue_ready\":" << (route.cueReady ? "true" : "false")
               << ",\"cue_status\":" << unsigned(route.cueStatus)
               << ",\"master_error\":" << json(route.masterError) << ",\"cue_error\":" << json(route.cueError)
               << ",\"default_sink\":" << json(route.defaultSinkName) << ",\"playback_ports\":[";
        for (std::size_t i = 0; i < route.playbackPorts.size(); ++i) {
            if (i) output << ',';
            const auto& port = route.playbackPorts[i];
            output << "{\"id\":" << port.globalId << ",\"serial\":" << port.serial
                   << ",\"node_id\":" << port.nodeId << ",\"node_serial\":" << port.nodeSerial
                   << ",\"node_name\":" << json(port.nodeName) << ",\"port_name\":" << json(port.portName)
                   << ",\"channel\":" << json(port.channel) << '}';
        }
        output << "]},\"checks\":";
        writeChecks(output);
        output << "}\n";
        output.close();
        std::filesystem::rename(temporary, diagnosticDirectory / "live-failure.json");
        // The runner can inspect the failing graph before stack unwinding
        // destroys it. This handshake never uses another PipeWire socket.
        if (std::getenv("CONFLUX_ROUTING_DIAGNOSTICS")) {
            const auto deadline = std::chrono::steady_clock::now() + 8s;
            while (!std::filesystem::exists(diagnosticDirectory / "release-failure") &&
                   std::chrono::steady_clock::now() < deadline)
                std::this_thread::sleep_for(20ms);
        }
    } catch (...) {
        std::cerr << "Could not preserve private live failure diagnostics\n";
    }
}

class Sink {
public:
    Sink(std::string name, std::size_t channels, bool cueOnly = false, std::uint32_t device = SPA_ID_INVALID, int profile = -1)
        : name_(std::move(name)), channels_(channels)
    {
        if (channels_ != 2 && channels_ != 4)
            throw std::invalid_argument("Private sink must have two or four channels");
        for (std::size_t channel = 0; channel < channels_; ++channel)
            expected_[channel] = channel >= 2 || cueOnly ? cueValue[channel % 2] : masterValue[channel % 2];
        loop_ = pw_thread_loop_new(name_.c_str(), nullptr);
        if (!loop_) throw std::runtime_error("Cannot create private sink loop");
        auto* props = pw_properties_new(PW_KEY_NODE_NAME, name_.c_str(), PW_KEY_MEDIA_CLASS, "Audio/Sink",
                PW_KEY_MEDIA_TYPE, "Audio", PW_KEY_MEDIA_CATEGORY, "Playback",
                PW_KEY_NODE_AUTOCONNECT, "false", "node.always-process", "true",
                PW_KEY_NODE_LATENCY, "256/48000", PW_KEY_NODE_RATE, "1/48000", nullptr);
        if (device!=SPA_ID_INVALID) {
            pw_properties_setf(props, PW_KEY_DEVICE_ID, "%u", device);
            pw_properties_setf(props, "card.profile.device", "%d", profile);
        }
        filter_ = pw_filter_new_simple(pw_thread_loop_get_loop(loop_), name_.c_str(), props, &events(), this);
        if (!filter_) { stop(); throw std::runtime_error("Cannot create private sink filter"); }
        for (std::size_t channel = 0; channel < channels_; ++channel) {
            const auto portName = "input_" + std::to_string(channel);
            ports_[channel] = pw_filter_add_port(filter_, PW_DIRECTION_INPUT,
                PW_FILTER_PORT_FLAG_MAP_BUFFERS, 1,
                pw_properties_new(PW_KEY_FORMAT_DSP, "32 bit float mono audio", PW_KEY_PORT_NAME,
                    portName.c_str(), PW_KEY_AUDIO_CHANNEL, channel % 2 ? "FR" : "FL", nullptr), nullptr, 0);
            if (!ports_[channel]) { stop(); throw std::runtime_error("Cannot create private sink port"); }
        }
        if (pw_filter_connect(filter_, PW_FILTER_FLAG_RT_PROCESS, nullptr, 0) < 0 || pw_thread_loop_start(loop_) < 0) {
            stop(); throw std::runtime_error("Cannot connect private sink");
        }
        started_ = true;
    }
    ~Sink() { stop(); }
    Sink(const Sink&) = delete;
    Sink& operator=(const Sink&) = delete;
    void stop() noexcept
    {
        if (!loop_) return;
        if (started_) pw_thread_loop_lock(loop_);
        if (filter_) { pw_filter_disconnect(filter_); pw_filter_destroy(filter_); filter_ = nullptr; }
        if (started_) { pw_thread_loop_unlock(loop_); pw_thread_loop_stop(loop_); }
        pw_thread_loop_destroy(loop_); loop_ = nullptr; started_ = false;
    }
    const std::string& name() const { return name_; }
    std::uint64_t received(std::size_t channel) const { return received_[channel].load(); }
    std::uint64_t zerosAfterSignal(std::size_t channel) const { return zerosAfterSignal_[channel].load(); }
    std::uint64_t unreadableAfterSignal(std::size_t channel) const { return unreadableAfterSignal_[channel].load(); }
    std::uint64_t clockBreaks() const { return clockBreaks_.load(); }
    bool continuousAfterSignal() const
    {
        if (clockBreaks()) return false;
        for (std::size_t channel = 0; channel < channels_; ++channel)
            if (zerosAfterSignal(channel) || unreadableAfterSignal(channel)) return false;
        return true;
    }
    std::uint64_t maxSignalCallbackGapNs(std::size_t channel) const { return maxSignalGapNs_[channel].load(); }
    std::uint64_t wrong() const { return wrong_.load(); }
    void validateSamples(bool armed)
    {
        if (armed) {
            validationState_.fetch_or(validationArmed, std::memory_order_release);
            return;
        }
        // Close admission first, then let the admitted callback finish before
        // the test owner stops or changes its route.
        const auto previous = validationState_.fetch_and(validationActive, std::memory_order_acq_rel);
        if (previous & validationActive)
            wait([this] { return !(validationState_.load(std::memory_order_acquire) & validationActive); },
                 "Private receiver validation did not finish before the route change");
        // The previous callback has retired. A deliberate disarmed interval
        // between routes must not count as missing audio on the new route.
        nextPosition_.reset();
    }
    void saveOperands(const std::filesystem::path& path) const
    {
        std::ofstream output(path);
        output << "{\"wrong_nonzero_samples\":" << wrong() << ",\"receiver_clock_breaks\":" << clockBreaks()
               << ",\"channels\":[";
        for (std::size_t channel = 0; channel < channels_; ++channel) {
            if (channel) output << ',';
            const auto bits = firstWrongBits_[channel].load(std::memory_order_acquire);
            output << "{\"received_nonzero\":" << received(channel)
                   << ",\"zeros_after_signal\":" << zerosAfterSignal(channel)
                   << ",\"unreadable_frames_after_signal\":" << unreadableAfterSignal(channel)
                   << ",\"first_wrong\":";
            if (!bits) output << "null";
            else output << "{\"expected_f32_bits\":" << (bits >> 32)
                        << ",\"actual_f32_bits\":" << std::uint32_t(bits)
                        << ",\"receiver_clock_position\":" << firstWrongPosition_[channel].load(std::memory_order_relaxed)
                        << ",\"quantum\":" << firstWrongQuantum_[channel].load(std::memory_order_relaxed)
                        << ",\"sample_index\":" << firstWrongIndex_[channel].load(std::memory_order_relaxed) << '}';
            output << '}';
        }
        output << "]}\n";
    }
private:
    using Position = std::pair<std::uint32_t, std::uint64_t>;
    static Position receiverPosition(const spa_io_clock& clock) noexcept
    {
        return {std::atomic_ref<const std::uint32_t>(clock.id).load(std::memory_order_relaxed),
                std::atomic_ref<const std::uint64_t>(clock.position).load(std::memory_order_relaxed)};
    }
    static void process(void* data, spa_io_position* position) noexcept
    {
        auto& self = *static_cast<Sink*>(data);
        if (!position || !position->clock.duration || position->clock.duration > 65536) return;
        const auto frames = std::uint32_t(position->clock.duration);
        const auto entry = receiverPosition(position->clock);
        auto expected = validationArmed;
        const bool validate = self.validationState_.compare_exchange_strong(
            expected, validationArmed | validationActive, std::memory_order_acquire, std::memory_order_relaxed);
        bool signal = false;
        for (std::size_t channel = 0; channel < self.channels_; ++channel) {
            auto* port = self.ports_[channel];
            auto* buffer = pw_filter_dequeue_buffer(port);
            const auto* view = buffer ? buffer->buffer : nullptr;
            const auto* plane = view && view->n_datas == 1 ? view->datas : nullptr;
            const auto* samples = conflux::experiments::pipeWireInputSamples(plane, frames);
            bool signalObserved = self.received_[channel].load(std::memory_order_relaxed) != 0;
            if (!validate || !samples) {
                if (validate && signalObserved)
                    self.unreadableAfterSignal_[channel].fetch_add(frames, std::memory_order_relaxed);
                if (buffer) (void)pw_filter_queue_buffer(port, buffer);
                continue;
            }
            std::uint64_t nonzero = 0, wrong = 0, zeros = 0;
            for (std::size_t frame = 0; frame < frames; ++frame) {
                const float sample = samples[frame];
                // Constant-sample validation is armed only after startup
                // settles. Fail-closed output can legitimately contain zeros.
                if (sample == 0.F) { zeros += signalObserved; continue; }
                signalObserved = true;
                ++nonzero;
                if (sample != self.expected_[channel]) {
                    ++wrong;
                    // One immutable bounded operand per channel. Publish its
                    // metadata before bits; the receiver is the sole writer.
                    if (!self.firstWrongBits_[channel].load(std::memory_order_relaxed)) {
                        self.firstWrongPosition_[channel].store(entry.second, std::memory_order_relaxed);
                        self.firstWrongQuantum_[channel].store(frames, std::memory_order_relaxed);
                        self.firstWrongIndex_[channel].store(frame, std::memory_order_relaxed);
                        const auto bits = (std::uint64_t(std::bit_cast<std::uint32_t>(self.expected_[channel])) << 32) |
                            std::bit_cast<std::uint32_t>(sample);
                        self.firstWrongBits_[channel].store(bits, std::memory_order_release);
                    }
                }
            }
            (void)pw_filter_queue_buffer(port, buffer);
            // Publish the error latch before fresh delivery. An acquire of a
            // new received count must also observe that block's wrong samples.
            self.wrong_.fetch_add(wrong, std::memory_order_relaxed);
            self.zerosAfterSignal_[channel].fetch_add(zeros, std::memory_order_relaxed);
            self.received_[channel].fetch_add(nonzero, std::memory_order_release);
            if (nonzero) {
                signal = true;
                const auto now = std::uint64_t(std::chrono::duration_cast<std::chrono::nanoseconds>(
                    std::chrono::steady_clock::now().time_since_epoch()).count());
                const auto previous = self.lastSignalNs_[channel].load(std::memory_order_relaxed);
                if (previous) self.maxSignalGapNs_[channel].store(
                    std::max(self.maxSignalGapNs_[channel].load(std::memory_order_relaxed), now - previous),
                    std::memory_order_relaxed);
                self.lastSignalNs_[channel].store(now, std::memory_order_relaxed);
            }
        }
        if (validate) {
            // Constant samples alone cannot expose an omitted or repeated
            // callback. All channels share this fixed-rate graph clock.
            if (signal || self.nextPosition_) {
                if ((self.nextPosition_ && *self.nextPosition_ != entry) || receiverPosition(position->clock) != entry)
                    self.clockBreaks_.fetch_add(1, std::memory_order_relaxed);
                self.nextPosition_ = Position{entry.first, entry.second + frames};
            }
            self.validationState_.fetch_and(validationArmed, std::memory_order_release);
        }
    }
    static const pw_filter_events& events()
    {
        static const auto value = [] { pw_filter_events e{}; e.version = PW_VERSION_FILTER_EVENTS; e.process = process; return e; }();
        return value;
    }
    std::string name_;
    std::size_t channels_;
    std::array<float, 4> expected_{};
    std::array<void*, 4> ports_{};
    std::array<std::atomic<std::uint64_t>, 4> received_{};
    std::array<std::atomic<std::uint64_t>, 4> zerosAfterSignal_{}, unreadableAfterSignal_{},
        lastSignalNs_{}, maxSignalGapNs_{};
    std::array<std::atomic<std::uint64_t>, 4> firstWrongBits_{}, firstWrongPosition_{};
    std::array<std::atomic<std::uint32_t>, 4> firstWrongQuantum_{}, firstWrongIndex_{};
    std::optional<Position> nextPosition_;
    std::atomic<std::uint64_t> clockBreaks_{0};
    std::atomic<std::uint64_t> wrong_{0};
    static constexpr std::uint32_t validationArmed = 1, validationActive = 2;
    std::atomic<std::uint32_t> validationState_{0};
    pw_thread_loop* loop_ = nullptr;
    pw_filter* filter_ = nullptr;
    bool started_ = false;
};

RoutePair pair(const RoutingSnapshot& snapshot, const std::string& node, unsigned left)
{
    auto find = [&](unsigned channel) {
        const auto name = "input_" + std::to_string(channel);
        for (const auto& port : snapshot.playbackPorts)
            if (port.nodeName == node && port.portName == name) return port;
        throw std::runtime_error("Private sink port missing from discovery: " + node + "/" + name);
    };
    return {find(left), find(left + 1)};
}
RoutingSnapshot discover(std::size_t expectedPorts)
{
    LiveSession discovery;
    std::string error;
    require(discovery.startDiscovery(error), "Inactive private discovery session connects");
    RoutingSnapshot result;
    wait([&] {
        result = discovery.routingSnapshot();
        return result.playbackPorts.size() >= expectedPorts;
    }, "Private playback port discovery timed out");
    discovery.stop();
    return result;
}
void awaitReady(LiveSession& session)
{
    try {
        wait([&] {
            const auto error = session.error();
            if (!error.empty()) throw std::runtime_error(error);
            return session.ready();
        }, "Explicit private master route did not become ready");
    } catch (const std::exception& error) {
        failureDiagnostic(session, "awaitReady", error.what());
        throw;
    }
}
std::uint64_t awaitSteadySamples(LiveSession& session)
{
    awaitReady(session);
    LiveSession::State state{};
    try {
        wait([&] {
            const auto error = session.error();
            if (!error.empty()) throw std::runtime_error(error);
            while (session.pollState(state)) {}
            return session.ready() && state.outputFrame >= startupWarmupFrames;
        }, "Private startup fade did not reach the steady validation window");
    } catch (const std::exception& error) {
        failureDiagnostic(session, "startup-warmup", error.what());
        throw;
    }
    return state.outputFrame;
}
void verifyRecording(const std::filesystem::path& path, std::uint64_t frames)
{
    SF_INFO info{};
    auto* input = sf_open(path.c_str(), SFM_READ, &info);
    require(input, "Post-master recording reopens after acknowledged detach");
    const auto guard = std::unique_ptr<SNDFILE, decltype(&sf_close)>(input, sf_close);
    require(info.channels == 2 && info.samplerate == 48000 && info.frames == sf_count_t(frames),
            "Recording geometry and drained frame count match accepted master PCM");
    std::array<float, 2048> samples{};
    sf_count_t total = 0;
    while (const auto count = sf_readf_float(input, samples.data(), samples.size() / 2)) {
        for (sf_count_t frame = 0; frame < count; ++frame)
            for (std::size_t channel = 0; channel < 2; ++channel)
                if (samples[std::size_t(frame) * 2 + channel] != masterValue[channel])
                    throw std::runtime_error("Recorded sample differs from post-master bus (cue must not be recorded)");
        total += count;
    }
    require(total == sf_count_t(frames) && sf_error(input) == SF_ERR_NO_ERROR,
            "Every recorded sample equals the independent post-master expectation, excluding cue");
}

void saveFailedRecordingOperands(LiveSession& session, StereoRecorder& recorder,
                                const std::filesystem::path& path, const std::filesystem::path& diagnostic)
{
    // Called after the runner captured the still-live failing graph. Validate
    // accepted engine output independently of the downstream receiver fault.
    session.stop();
    recorder.stop();
    std::string error;
    try {
        if (recorder.failed() || recorder.overflowCount() || recorder.writtenFrames() != recorder.acceptedFrames())
            throw std::runtime_error("Failed-run recorder did not drain cleanly");
        verifyRecording(path, recorder.acceptedFrames());
    } catch (const std::exception& failure) { error = failure.what(); }
    std::ofstream output(diagnostic);
    output << "{\"passed\":" << (error.empty() ? "true" : "false") << ",\"error\":" << json(error)
           << ",\"accepted_frames\":" << recorder.acceptedFrames()
           << ",\"written_frames\":" << recorder.writtenFrames()
           << ",\"overflow_count\":" << recorder.overflowCount() << "}\n";
}

struct ScenarioResult {
    std::string name;
    std::uint64_t frames = 0, callbacks = 0, recorded = 0;
    std::uint64_t graphDiscontinuities = 0, recoveryFlags = 0;
    bool recoveryFlagsAvailable = false;
    std::array<std::uint64_t, 4> warmupFrames{};
    std::uint64_t deadlineMisses = 0;
};
ScenarioResult runTopology(const std::filesystem::path& directory, bool twoDevices,
                           std::span<const float> a, std::span<const float> b)
{
    const std::string label = twoDevices ? "two-stereo-sinks" : "one-four-channel-sink";
    Sink master("conflux-routing-check-" + label + "-master", twoDevices ? 2 : 4);
    std::unique_ptr<Sink> cue;
    if (twoDevices) cue = std::make_unique<Sink>("conflux-routing-check-" + label + "-cue", 2, true);
    const auto snapshot = discover(4);
    RoutingConfig routing{pair(snapshot, master.name(), 0), pair(snapshot, cue ? cue->name() : master.name(), cue ? 0 : 2)};
    LiveSession::InitialState initial;
    initial.playing = {true, true}; initial.deckGain = {.5F, .25F}; initial.masterGain = .5F;
    initial.cueSelected = {false, true}; initial.cueGain = .75F;
    const auto path = directory / (label + ".wav");
    auto recorder = std::make_unique<StereoRecorder>(path);
    LiveSession session(a, b, initial);
    std::string error;
    const auto sessionStarted = std::chrono::steady_clock::now();
    require(session.start(error, routing), label + ": explicit session connects");
    std::array<std::uint64_t, 4> warmupFrames{};
    warmupFrames[0] = awaitSteadySamples(session);
    master.validateSamples(true);
    if (cue) cue->validateSamples(true);
    require(session.requestRecorder(recorder.get()), label + ": steady recorder attachment accepted after startup warmup");
    wait([&] {
        if (!session.error().empty()) throw std::runtime_error(session.error());
        return master.received(0) >= 4096 && master.received(1) >= 4096 &&
            (cue ? cue->received(0) >= 4096 && cue->received(1) >= 4096 :
                   master.received(2) >= 4096 && master.received(3) >= 4096) &&
            !session.recorderChangePending() && session.recorderAttached() && recorder->acceptedFrames() >= 4096;
    }, "Private master/cue samples or recorder acknowledgement timed out");
    require(master.wrong() == 0 && (!cue || cue->wrong() == 0),
            label + ": every validated steady nonzero master/cue sample matches independent asymmetric sums");
    require(session.requestRecorder(nullptr), label + ": recorder detach accepted");
    wait([&] { return !session.recorderChangePending() && !session.recorderAttached(); }, "Recorder detach timed out");
    const auto recorded = recorder->acceptedFrames();
    std::this_thread::sleep_for(40ms);
    require(recorded >= 4096 && recorder->acceptedFrames() == recorded,
            label + ": acknowledged detach prevents later callback writes");
    recorder->stop();
    require(!recorder->failed() && recorder->writtenFrames() == recorded,
            label + ": recorder drains and closes without overflow or storage error");
    recorder.reset(); // Deliberately free while the private audio graph runs.
    std::this_thread::sleep_for(20ms);
    verifyRecording(path, recorded);
    require(session.routingSnapshot().cueReady, label + ": independent cue route is ready");
    require(!executionDeadlineGate || (master.continuousAfterSignal() && (!cue || cue->continuousAfterSignal())),
            label + ": receiver clocks and samples remain continuous during steady recording");
    if (cue) {
        LiveSession::State observedState{};
        const auto lateDeadline = sessionStarted + 8s;
        for (;;) {
            const auto error = session.error();
            if (!error.empty()) {
                failureDiagnostic(session, "before-late-cue-removal", error.c_str());
                throw std::runtime_error(error);
            }
            while (session.pollState(observedState)) {}
            if (session.ready() && observedState.outputFrame >= 249600 &&
                std::chrono::steady_clock::now() - sessionStarted >= 5200ms)
                break;
            if (std::chrono::steady_clock::now() >= lateDeadline)
                throw std::runtime_error("Did not reach 5.2 seconds of rendered private playback before cue removal");
            std::this_thread::sleep_for(5ms);
        }
        // A stopped receiver leaves its last good samples and clock intact.
        // Require fresh stereo from both sinks after the startup deadline.
        const std::array lastMaster{master.received(0), master.received(1)};
        const std::array lastCue{cue->received(0), cue->received(1)};
        wait([&] {
            return master.received(0) > lastMaster[0] && master.received(1) > lastMaster[1] &&
                   cue->received(0) > lastCue[0] && cue->received(1) > lastCue[1];
        }, "Expected fresh stereo master and cue samples before cue removal");
        cue->validateSamples(false);
        cue->saveOperands(diagnosticDirectory / "before-removal-cue-receiver.json");
        master.saveOperands(diagnosticDirectory / "before-removal-master-receiver.json");
        require(master.wrong() == 0 && !cue->wrong(), label + ": exact private master/cue playback continues past the startup deadline");
        require(!executionDeadlineGate || (master.continuousAfterSignal() && cue->continuousAfterSignal()),
                label + ": both receivers remain continuous until cue removal");
        const std::array before{master.received(0), master.received(1)};
        const std::array zerosBefore{master.zerosAfterSignal(0), master.zerosAfterSignal(1)};
        const std::array gapsBefore{master.maxSignalCallbackGapNs(0), master.maxSignalCallbackGapNs(1)};
        const auto framesBefore = observedState.outputFrame;
        const auto began = std::chrono::steady_clock::now();
        const auto deadline = began + 7s;
        std::vector<std::string> observations;
        std::uint64_t unready = 0, readyTransitions = 0;
        std::array<std::uint64_t, 2> terminalReceived{};
        std::uint64_t terminalUs = 0, firstHealthyUs = 0;
        bool terminalObserved = false, healthyObserved = false;
        bool previousReady = true;
        while (session.pollState(observedState)) {}
        auto saveRemoval = [&](bool recovered, const std::string& error) {
            std::ofstream output(diagnosticDirectory / "cue-removal.json");
            output << "{\"recovered\":" << (recovered ? "true" : "false") << ",\"error\":" << json(error)
                   << ",\"elapsed_us\":" << std::chrono::duration_cast<std::chrono::microseconds>(
                        std::chrono::steady_clock::now() - began).count()
                   << ",\"unready_observations\":" << unready << ",\"observed_ready_transitions\":" << readyTransitions
                   << ",\"rendered_frames_before_removal\":" << framesBefore
                   << ",\"removal_after_session_start_us\":" << std::chrono::duration_cast<std::chrono::microseconds>(
                        began - sessionStarted).count()
                   << ",\"master_zero_samples_after_signal_before_removal\":[" << zerosBefore[0] << ',' << zerosBefore[1]
                   << "],\"maximum_master_signal_callback_gap_ns_before_removal\":[" << gapsBefore[0] << ',' << gapsBefore[1] << ']'
                   << ",\"terminal_cue_observed\":" << (terminalObserved ? "true" : "false")
                   << ",\"terminal_cue_us\":" << terminalUs
                   << ",\"healthy_master_observed\":" << (healthyObserved ? "true" : "false")
                   << ",\"first_healthy_master_us\":" << firstHealthyUs
                   << ",\"master_nonzero_samples_after_removal\":[" << master.received(0) - before[0] << ','
                   << master.received(1) - before[1] << "],\"master_zero_samples_after_signal_during_removal\":["
                   << master.zerosAfterSignal(0) - zerosBefore[0] << ',' << master.zerosAfterSignal(1) - zerosBefore[1]
                   << "],\"maximum_master_signal_callback_gap_ns_for_whole_scenario\":["
                   << master.maxSignalCallbackGapNs(0) << ',' << master.maxSignalCallbackGapNs(1)
                   << "],\"master_nonzero_samples_after_terminal_cue\":["
                   << (terminalObserved ? master.received(0) - terminalReceived[0] : 0) << ','
                   << (terminalObserved ? master.received(1) - terminalReceived[1] : 0)
                   << "],\"gap_scope\":\"Virtual receiver callback spacing; not physical latency or uninterrupted-audio proof\""
                   << ",\"observations\":[";
            for (std::size_t i = 0; i < observations.size(); ++i) {
                if (i) output << ',';
                output << observations[i];
            }
            output << "]}\n";
        };
        cue->stop();
        try {
            for (;;) {
                // Check errors before ready: a short-circuit readiness check
                // must not hide a latched buffer, rate or routing failure.
                const auto error = session.error();
                const auto route = session.routingSnapshot();
                const bool ready = session.ready();
                while (session.pollState(observedState)) {}
                unready += !ready;
                readyTransitions += ready != previousReady;
                previousReady = ready;
                observations.push_back("{\"elapsed_us\":" + std::to_string(std::chrono::duration_cast<std::chrono::microseconds>(
                    std::chrono::steady_clock::now() - began).count()) +
                    ",\"ready\":" + (ready ? "true" : "false") + ",\"error\":" + json(error) +
                    ",\"master_ready\":" + (route.masterReady ? "true" : "false") +
                    ",\"master_error\":" + json(route.masterError) +
                    ",\"cue_ready\":" + (route.cueReady ? "true" : "false") +
                    ",\"cue_status\":" + std::to_string(unsigned(route.cueStatus)) +
                    ",\"cue_error\":" + json(route.cueError) +
                    ",\"latest_state\":{\"callbacks\":" + std::to_string(observedState.callbacks) +
                    ",\"output_frame\":" + std::to_string(observedState.outputFrame) +
                    ",\"graph_rate\":" + std::to_string(observedState.graphRate) +
                    ",\"invalid_buffers\":" + std::to_string(observedState.invalidBuffers) +
                    ",\"deadline_misses\":" + std::to_string(observedState.deadlineMisses) +
                    ",\"max_execution_ns\":" + std::to_string(observedState.maxExecutionNs) +
                    ",\"snapshot_drops\":" + std::to_string(observedState.snapshotDrops) +
                    ",\"source_frame\":[" + std::to_string(observedState.sourceFrame[0]) + ',' +
                        std::to_string(observedState.sourceFrame[1]) + "]}" +
                    ",\"master_received\":[" + std::to_string(master.received(0)) + ',' +
                        std::to_string(master.received(1)) + "]}");
                if (!error.empty()) throw std::runtime_error("Cue removal latched session error: " + error);
                if (master.wrong()) throw std::runtime_error("Cue removal contaminated the exact master samples");
                // Link and endpoint removal notifications may arrive in either
                // order. PAUSED is a transient state, never a success by itself.
                const bool cueFailedClosed = !route.cueReady &&
                    (route.cueStatus == CueRouteStatus::MissingEndpoint || route.cueStatus == CueRouteStatus::LinkError);
                if (cueFailedClosed && !terminalObserved) {
                    terminalObserved = true;
                    terminalReceived = {master.received(0), master.received(1)};
                    terminalUs = std::uint64_t(std::chrono::duration_cast<std::chrono::microseconds>(
                        std::chrono::steady_clock::now() - began).count());
                }
                if (cueFailedClosed && ready && route.masterReady && !healthyObserved) {
                    healthyObserved = true;
                    firstHealthyUs = std::uint64_t(std::chrono::duration_cast<std::chrono::microseconds>(
                        std::chrono::steady_clock::now() - began).count());
                }
                if (cueFailedClosed && ready && route.masterReady && terminalObserved &&
                    master.received(0) >= terminalReceived[0] + 1024 && master.received(1) >= terminalReceived[1] + 1024)
                    break;
                if (std::chrono::steady_clock::now() >= deadline)
                    throw std::runtime_error("Master did not recover after cue removal with cue safely muted");
                std::this_thread::sleep_for(5ms);
            }
            saveRemoval(true, {});
        } catch (const std::exception& error) {
            saveRemoval(false, error.what());
            failureDiagnostic(session, "cue-removal", error.what());
            throw;
        }
        require(true, label + ": cue removal fails closed and master recovers with exact advancing samples");
    }
    master.validateSamples(false);
    session.stop();
    const auto final = session.stoppedState();
    require(final.outputFrame > 0 && final.sourceFrame[0] == final.outputFrame && final.sourceFrame[1] == final.outputFrame,
            label + ": two buses advance each source exactly once per output frame");
    require(!final.invalidBuffers && !final.rejected,
            label + ": no invalid output buffers or rejected controls");
    if (executionDeadlineGate)
        require(!final.deadlineMisses, label + ": no execution deadline misses");
    require(!session.recorderChangePending() && !session.recorderAttached(), label + ": stopped session releases recorder tap");
    const auto timing = session.stoppedTimingSummary();

    // Separate sessions isolate each failure policy. No invalid cue selection
    // may redirect cue into the still-valid master pair.
    std::size_t warmupIndex = 1;
    for (const auto mode : {"disabled", "overlap", "missing"}) {
        RoutingConfig config{routing.master, {}};
        CueRouteStatus expected = CueRouteStatus::Disabled;
        if (std::string_view(mode) == "overlap") { config.cue = config.master; expected = CueRouteStatus::InvalidSelection; }
        if (std::string_view(mode) == "missing") {
            config.cue = routing.cue; ++config.cue->left.serial; expected = CueRouteStatus::MissingEndpoint;
        }
        LiveSession rejectedCue(a, b, initial);
        require(rejectedCue.start(error, config), label + ": " + mode + " cue session connects");
        warmupFrames[warmupIndex++] = awaitSteadySamples(rejectedCue);
        const auto status = rejectedCue.routingSnapshot();
        require(!status.cueReady && status.cueStatus == expected && rejectedCue.error().empty(),
                label + ": " + mode + " cue stays disabled with valid independent master");
        const std::array receivedBefore{master.received(0), master.received(1)};
        const auto wrongBefore = master.wrong();
        const auto began = std::chrono::steady_clock::now();
        std::array<std::uint64_t, 2> receivedAfter{};
        std::uint64_t wrongAfter = 0;
        LiveSession::State observedState{};
        bool stateObserved = false, ready = false;
        std::string observedError;
        RoutingSnapshot observedRoute;
        auto observe = [&] {
            observedError = rejectedCue.error();
            ready = rejectedCue.ready();
            observedRoute = rejectedCue.routingSnapshot();
            while (rejectedCue.pollState(observedState)) stateObserved = true;
            receivedAfter = {master.received(0), master.received(1)};
            // Fresh received counts acquire the preceding wrong-sample latch.
            // These independent counters are not one coherent callback snapshot.
            wrongAfter = master.wrong();
        };
        auto healthyRoute = [&] {
            return ready && observedRoute.masterReady && !observedRoute.cueReady && observedRoute.cueStatus == expected;
        };
        auto freshSamples = [&] {
            return receivedAfter[0] > receivedBefore[0] && receivedAfter[1] > receivedBefore[1];
        };
        auto save = [&](bool passed, const std::string& failure) {
            const auto name = label + "-" + mode + "-cue-samples";
            master.saveOperands(diagnosticDirectory / (name + "-receiver.json"));
            std::ofstream output(diagnosticDirectory / (name + ".json"));
            output << "{\"passed\":" << (passed ? "true" : "false") << ",\"mode\":" << json(mode)
                   << ",\"failure\":" << json(failure)
                   << ",\"execution_deadline_gate\":" << (executionDeadlineGate ? "true" : "false")
                   << ",\"elapsed_us\":" << std::chrono::duration_cast<std::chrono::microseconds>(
                        std::chrono::steady_clock::now() - began).count()
                   << ",\"received_before\":[" << receivedBefore[0] << ',' << receivedBefore[1]
                   << "],\"received_after\":[" << receivedAfter[0] << ',' << receivedAfter[1]
                   << "],\"received_delta\":[" << receivedAfter[0] - receivedBefore[0] << ',' << receivedAfter[1] - receivedBefore[1]
                   << "],\"wrong_before\":" << wrongBefore << ",\"wrong_after\":" << wrongAfter
                   << ",\"session_error\":" << json(observedError) << ",\"session_ready\":" << (ready ? "true" : "false")
                   << ",\"state_observed\":" << (stateObserved ? "true" : "false")
                   << ",\"state\":{\"callbacks\":" << observedState.callbacks << ",\"output_frame\":" << observedState.outputFrame
                   << ",\"invalid_buffers\":" << observedState.invalidBuffers << ",\"deadline_misses\":" << observedState.deadlineMisses
                   << "},\"routing\":{\"master_ready\":" << (observedRoute.masterReady ? "true" : "false")
                   << ",\"cue_ready\":" << (observedRoute.cueReady ? "true" : "false")
                   << ",\"cue_status\":" << unsigned(observedRoute.cueStatus)
                   << ",\"expected_cue_status\":" << unsigned(expected)
                   << ",\"master_error\":" << json(observedRoute.masterError)
                   << ",\"cue_error\":" << json(observedRoute.cueError)
                   << "},\"counter_scope\":\"independently sampled cumulative receiver counters; not an atomic callback snapshot\"}\n";
        };
        master.validateSamples(true);
        try {
            if (executionDeadlineGate) {
                std::this_thread::sleep_for(30ms);
            } else {
                // Functional instrumentation must observe delivery, rather
                // than treating a fixed wall sleep as a receiver callback.
                wait([&] {
                    observe();
                    if (!observedError.empty()) throw std::runtime_error("Cue validation session error: " + observedError);
                    if (wrongAfter) throw std::runtime_error("Cue validation contaminated the exact master samples");
                    return healthyRoute() && freshSamples();
                }, "Fresh private master samples did not arrive with cue safely disabled");
            }
            observe();
            require(observedError.empty() && healthyRoute(), label + ": " + mode + " cue keeps the master route healthy");
            require(!wrongAfter, label + ": " + mode + " cue cannot contaminate exact steady master samples");
            require(freshSamples(), label + ": " + mode + " cue delivers fresh steady master samples on both channels");
            save(true, {});
        } catch (const std::exception& failure) {
            master.validateSamples(false);
            observe();
            save(false, failure.what());
            failureDiagnostic(rejectedCue, "rejected-cue-samples", failure.what());
            throw;
        }
        master.validateSamples(false);
        rejectedCue.stop();
    }
    return {label, final.outputFrame, final.callbacks, recorded, timing.counters.graphDiscontinuities,
            timing.counters.xrunRecoveryFlags, timing.capabilities.xrunRecoveryFlag != 0, warmupFrames,
            final.deadlineMisses};
}

struct HandoffStep {
    std::uint64_t generation = 0, beforeFrame = 0, ackFrame = 0, afterFrame = 0;
    std::uint64_t retiredSourceFrame = 0, recordedBefore = 0, recordedAfter = 0;
    bool retiredReaderFreed = false;
};
struct HandoffResult {
    std::uint64_t warmupFrames = 0, frames = 0, callbacks = 0, recorded = 0;
    std::uint64_t deadlineMisses = 0, wrongSamples = 0;
    std::array<HandoffStep, 2> steps{};
    std::array<std::uint64_t, 2> zeroSamples{}, maxSignalGapNs{};
};
void writeHandoff(std::ostream& output, const HandoffResult& result, bool passed, std::string_view error = {})
{
    output << "{\"passed\":" << (passed ? "true" : "false") << ",\"error\":" << json(error)
           << ",\"execution_deadline_gate\":" << (executionDeadlineGate ? "true" : "false")
           << ",\"virtual_sink_zero_gate\":" << (executionDeadlineGate ? "true" : "false")
           << ",\"wrong_nonzero_sink_samples\":" << result.wrongSamples
           << ",\"scope\":\"Two bounded callback source handoffs on one private virtual graph; muted target, exact audible peer, master recording attached continuously. Startup fade excluded after at least 1024 output frames. Hardware and sustained qualification remain separate.\""
           << ",\"warmup_output_frames\":" << result.warmupFrames << ",\"output_frames\":" << result.frames
           << ",\"callbacks\":" << result.callbacks << ",\"recorded_frames\":" << result.recorded
           << ",\"execution_deadline_misses\":" << (result.frames ? std::to_string(result.deadlineMisses) : "null")
           << ",\"zero_samples_after_signal\":[" << result.zeroSamples[0] << ',' << result.zeroSamples[1]
           << "],\"maximum_virtual_receiver_signal_gap_ns\":[" << result.maxSignalGapNs[0] << ',' << result.maxSignalGapNs[1]
           << "],\"steps\":[";
    for (std::size_t index = 0; index < result.steps.size(); ++index) {
        if (index) output << ',';
        const auto& step = result.steps[index];
        output << "{\"generation\":" << step.generation << ",\"before_output_frame\":" << step.beforeFrame
               << ",\"callback_end_ack_output_frame\":" << step.ackFrame << ",\"after_output_frame\":" << step.afterFrame
               << ",\"retired_source_frame\":" << step.retiredSourceFrame
               << ",\"retired_reader_freed_while_running\":" << (step.retiredReaderFreed ? "true" : "false")
               << ",\"recorded_before\":" << step.recordedBefore << ",\"recorded_after\":" << step.recordedAfter << '}';
    }
    output << "]}";
}

std::unique_ptr<PreparedPlayback> primedSyntheticSource(std::uint64_t frames, float left, float right,
                                                      bool stemBank = false)
{
    const auto closeFile = [](std::FILE* file) { if (file) (void)std::fclose(file); };
    const auto file = std::unique_ptr<std::FILE, decltype(closeFile)>(std::tmpfile(), closeFile);
    if (!file) throw std::runtime_error("Cannot create anonymous private handoff PCM");
    std::array<float, 8192> block{};
    for (std::size_t sample = 0; sample < block.size(); sample += 2) {
        block[sample] = stemBank ? left * .25F : left;
        block[sample + 1] = stemBank ? right * .25F : right;
    }
    for (std::uint64_t first = 0; first < frames;) {
        const auto count = std::size_t(std::min<std::uint64_t>(block.size() / 2, frames - first));
        if (std::fwrite(block.data(), sizeof(float), count * 2, file.get()) != count * 2)
            throw std::runtime_error("Cannot write anonymous private handoff PCM");
        first += count;
    }
    if (std::fflush(file.get())) throw std::runtime_error("Cannot flush anonymous private handoff PCM");
    // Four independent readers duplicate this anonymous quarter-amplitude
    // fixture; their coherent sum is the same desired quiet stereo constant.
    const auto fd = fileno(file.get());
    auto reader = stemBank
        ? std::make_unique<PreparedPlayback>(std::array<int, 4>{fd, fd, fd, fd}, frames)
        : std::make_unique<PreparedPlayback>(fd, frames);
    if (!reader->prime(0, 2s)) throw std::runtime_error("Cannot prime private handoff source: " + reader->error());
    return reader; // The reader owns its duplicate; no named spool is retained.
}

HandoffResult runSourceHandoff(const std::filesystem::path& directory, std::span<const float> oldTarget)
{
    HandoffResult result;
    Sink master("conflux-routing-check-source-handoff-master", 2);
    const auto snapshot = discover(2);
    const RoutingConfig routing{pair(snapshot, master.name(), 0), {}};
    std::vector<float> peer(oldTarget.size());
    for (std::size_t sample = 0; sample < peer.size(); sample += 2) {
        peer[sample] = masterValue[0]; peer[sample + 1] = masterValue[1];
    }
    const auto path = directory / "source-handoff.wav";
    auto recorder = std::make_unique<StereoRecorder>(path);
    LiveSession::InitialState initial;
    initial.playing = {true, true}; initial.deckGain = {0.F, 1.F}; initial.masterGain = 1.F;
    initial.cueFrame[0] = 96;
    LiveSession session(oldTarget, peer, initial);
    auto save = [&](bool passed, std::string_view error = {}) {
        master.saveOperands(diagnosticDirectory / "source-handoff-receiver.json");
        std::ofstream output(diagnosticDirectory / "source-handoff.json");
        writeHandoff(output, result, passed, error);
        output << '\n';
    };
    try {
        std::string error;
        require(session.start(error, routing), "source-handoff: one private session connects with cue disabled");
        result.warmupFrames = awaitSteadySamples(session);
        master.validateSamples(true);
        require(session.requestRecorder(recorder.get()), "source-handoff: recorder attachment accepted after startup warmup");
        LiveSession::State state{};
        auto observe = [&] {
            const auto error = session.error();
            if (!error.empty()) throw std::runtime_error(error);
            while (session.pollState(state)) {}
            if (master.wrong()) throw std::runtime_error("Source handoff changed the exact audible peer samples");
        };
        wait([&] {
            observe();
            return !session.recorderChangePending() && session.recorderAttached() &&
                recorder->acceptedFrames() >= 2048 && master.received(0) >= 2048 && master.received(1) >= 2048;
        }, "Handoff recorder/peer did not enter steady playback");
        std::uint32_t commandId = 1000;
        for (std::size_t index = 0; index < result.steps.size(); ++index) {
            const auto generation = std::uint64_t(index + 1);
            if (index) {
                // The installed deck starts at gain1, paused. Set its gain to0
                // and let that control ramp settle BEFORE playing its reader.
                require(session.submit({RenderCore::Command::Type::DeckGain, 0, 0, 0.F, ++commandId}),
                    "source-handoff: installed target accepts mute while paused");
                wait([&] { observe(); return state.lastCommandId == commandId && state.deckGain[0] == 0.F; },
                    "Installed target mute was not applied");
                const auto mutedAt = state.outputFrame;
                wait([&] { observe(); return state.outputFrame >= mutedAt + startupWarmupFrames; },
                    "Installed target gain ramp did not settle");
                require(session.submit({RenderCore::Command::Type::Play, 0, 0, 1.F, ++commandId}),
                    "source-handoff: first installed reader starts while muted");
                wait([&] { observe(); return state.sourceGeneration[0] == 1 && state.sourceFrame[0] >= 4096; },
                    "First installed reader did not actually deliver frames before replacement");
                require(!state.buffering[0] && !state.starvedFrames[0] && !state.sourceReadError[0] &&
                        !state.sourceReadErrorObserved[0], "source-handoff: first installed reader runs without starvation/read failure");
            }
            auto candidate = primedSyntheticSource(oldTarget.size() / 2,
                index ? -.3125F : .1875F, index ? .4375F : -.375F, index == 0);
            auto* const identity = candidate.get();
            require(!session.requestSourceReplacement(index ? 0 : 2, candidate, index ? 1 : generation) &&
                    candidate.get() == identity, "source-handoff: rejected deck/generation request retains candidate ownership");
            require(session.submit({RenderCore::Command::Type::CueRelease, 0, 0, 1.F, ++commandId}),
                "source-handoff: old target CUE release enters FIFO before source publication");
            observe();
            auto& step = result.steps[index];
            step.generation = generation; step.beforeFrame = state.outputFrame;
            step.recordedBefore = recorder->acceptedFrames();
            const auto oldCursor = state.sourceFrame[0];
            const std::array receivedBefore{master.received(0), master.received(1)};
            require(session.requestSourceReplacement(0, candidate, generation) && !candidate,
                "source-handoff: accepted publication consumes only the candidate owner");
            require(!session.submit({RenderCore::Command::Type::Play, 0, 0, 1.F, ++commandId}),
                "source-handoff: target transport is rejected until its handoff acknowledgement is collected");
            require(session.submit({RenderCore::Command::Type::Play, 1, 0, 1.F, ++commandId}) &&
                    session.submit({RenderCore::Command::Type::MasterGain, 0, 0, 1.F, ++commandId}),
                "source-handoff: peer and global commands remain accepted while target is pending");
            bool acknowledged = false;
            wait([&] {
                observe();
                if (!acknowledged) {
                    auto completion = session.takeSourceReplacementResult();
                    if (completion) {
                        require(completion->completion.installed && completion->completion.deck == 0 &&
                                completion->completion.generation == generation &&
                                completion->completion.outputFrame > step.beforeFrame &&
                                completion->completion.retired.sourceFrame >= oldCursor &&
                                !completion->completion.retired.starvedFrames && !completion->completion.retired.readFailed,
                            "source-handoff: callback-end acknowledgement retains exact generation/boundary and clean retired state");
                        require(bool(completion->retiredPlayback) == bool(index),
                            "source-handoff: only the second swap retires the first installed four-reader bank");
                        step.ackFrame = completion->completion.outputFrame;
                        step.retiredSourceFrame = completion->completion.retired.sourceFrame;
                        completion->retiredPlayback.reset(); // free whole owner while the graph keeps running
                        step.retiredReaderFreed = index != 0;
                        acknowledged = true;
                    }
                }
                return acknowledged && state.sourceGeneration[0] == generation &&
                    master.received(0) >= receivedBefore[0] + 1024 && master.received(1) >= receivedBefore[1] + 1024 &&
                    recorder->acceptedFrames() >= step.recordedBefore + 1024;
            }, "Source handoff/continuous peer or recorder progress timed out");
            require(!session.sourceReplacementPending() && session.ready() && session.recorderAttached() &&
                    state.outputFrame >= step.ackFrame &&
                    !session.recorderChangePending() && state.sourceFrame[0] == 0 && !state.playing[0] &&
                    state.cueFrame[0] == 0 && !state.cueHeld[0] && !state.cuePreview[0] && !state.cueSelected[0] &&
                    state.deckGain[0] == 1.F && state.sourceFrame[1] == state.outputFrame && state.playing[1] &&
                    state.deckGain[1] == 1.F && state.masterGain == 1.F && !state.sourceReadError[0] &&
                    !state.sourceReadErrorObserved[0] && !state.starvedFrames[0],
                "source-handoff: target reset and peer/output/recording state remain coherent on one live session");
            step.afterFrame = state.outputFrame; step.recordedAfter = recorder->acceptedFrames();
        }
        require(session.requestRecorder(nullptr), "source-handoff: recorder detaches after both live source swaps");
        wait([&] { observe(); return !session.recorderChangePending() && !session.recorderAttached(); },
            "Handoff recorder detach timed out");
        result.recorded = recorder->acceptedFrames();
        std::this_thread::sleep_for(40ms);
        require(recorder->acceptedFrames() == result.recorded, "source-handoff: acknowledged detach stops all later recorder writes");
        recorder->stop();
        require(!recorder->failed() && !recorder->overflowCount() && recorder->writtenFrames() == result.recorded,
            "source-handoff: continuous recording drains without overflow/storage failure");
        verifyRecording(path, result.recorded);
        observe();
        master.validateSamples(false);
        result.zeroSamples = {master.zerosAfterSignal(0), master.zerosAfterSignal(1)};
        result.maxSignalGapNs = {master.maxSignalCallbackGapNs(0), master.maxSignalCallbackGapNs(1)};
        result.wrongSamples = master.wrong();
        // Every recorded frame above stays an exact functional oracle. Keep
        // nonzero routing errors strict; downstream zero delivery also depends
        // on virtual graph execution deadlines, which instrumentation excludes.
        require(!result.wrongSamples && (!executionDeadlineGate || master.continuousAfterSignal()),
            "source-handoff: nonzero peer samples remain exact; virtual delivery gate follows execution mode (wrong=" +
                std::to_string(result.wrongSamples) + ", zeros=[" + std::to_string(result.zeroSamples[0]) + "," +
                std::to_string(result.zeroSamples[1]) + "], unreadable=[" +
                std::to_string(master.unreadableAfterSignal(0)) + "," +
                std::to_string(master.unreadableAfterSignal(1)) + "], receiver clock breaks=" +
                std::to_string(master.clockBreaks()) + ")");
        session.stop();
        const auto final = session.stoppedState();
        result.frames = final.outputFrame; result.callbacks = final.callbacks;
        result.deadlineMisses = final.deadlineMisses;
        require(final.sourceFrame[1] == final.outputFrame && final.sourceGeneration[0] == 2 &&
                !final.invalidBuffers && !final.rejected &&
                !final.sourceReadErrorObserved[0] && !final.sourceReadErrorObserved[1] &&
                !final.sourceReadError[0] && !final.sourceReadError[1] &&
                !final.starvedFrames[0] && !final.starvedFrames[1],
            "source-handoff: one peer/output clock advances without invalid buffers, rejected controls or source failures");
        if (executionDeadlineGate)
            require(!final.deadlineMisses, "source-handoff: no execution deadline misses");
        save(true);
        return result;
    } catch (const std::exception& error) {
        save(false, error.what());
        failureDiagnostic(session, "source-handoff", error.what());
        saveFailedRecordingOperands(session, *recorder, path, diagnosticDirectory / "source-handoff-failed-recording.json");
        throw;
    }
}

// Generated in-process producer only: no model, service child or hardware.
struct LiveOwnerProducer {
    std::atomic<unsigned> started{0}, exited{0};
    std::atomic<bool> induceFailure{false};
};
constexpr std::array<float, 2> liveOwnerValue{.1875F, -.375F};
std::unique_ptr<PreparedPlayback> liveOwnerFixture(std::uint64_t identity, std::uint64_t frames,
                                                 const std::shared_ptr<LiveOwnerProducer>& receipt,
                                                 std::optional<conflux::audio::AudioResidentHoldRange> range = {},
                                                 std::uint64_t cutoff = 0)
{
    using Buffer = conflux::audio::LiveStemBuffer;
    return PreparedPlayback::makeLive(identity, frames,
        [receipt, frames, cutoff](std::stop_token stop, PreparedPlayback::LiveProducerPort& port) {
            ++receipt->started;
            std::array<std::array<float, Buffer::blockFrames * 2>, 4> pcm{};
            for (auto& role : pcm)
                for (std::size_t frame = 0; frame < Buffer::blockFrames; ++frame) {
                    role[frame * 2] = liveOwnerValue[0] * .25F;
                    role[frame * 2 + 1] = liveOwnerValue[1] * .25F;
                }
            std::uint64_t epoch = 0, cursor = 0;
            while (!stop.stop_requested()) {
                if (receipt->induceFailure.load(std::memory_order_acquire)) {
                    port.fail(EIO);
                    // Remain owned/alive after failure until explicit retirement.
                    while (!stop.stop_requested()) std::this_thread::sleep_for(1ms);
                    break;
                }
                if (cutoff && !port.serviceRecovery()) break;
                Buffer::Request request;
                if (!port.tryRequest(request)) { std::this_thread::yield(); continue; }
                if (epoch != request.epoch) { epoch = request.epoch; cursor = request.firstFrame; }
                const auto end = cutoff ? cutoff : frames;
                if (cursor >= end) { std::this_thread::sleep_for(1ms); continue; }
                const auto count = std::size_t(std::min<std::uint64_t>(Buffer::blockFrames, end - cursor));
                Buffer::Packet packet{request.sourceId, epoch, cursor, count, cursor + count == frames, {}};
                for (std::size_t role = 0; role < 4; ++role)
                    packet.stems[role] = std::span(pcm[role]).first(count * 2);
                const auto result = port.tryPublish(packet);
                if (result == Buffer::PublishResult::Accepted) cursor += count;
                else if (result == Buffer::PublishResult::Invalid) {
                    Buffer::Request current;
                    if (port.tryRequest(current)) port.fail(EPROTO);
                    break;
                }
                else std::this_thread::sleep_for(1ms);
            }
            ++receipt->exited;
        }, range);
}

// Actual callback/state/owner integration. A is master-muted by the crossfader;
// every master/recorded sample remains the independent audible peer oracle.
// Audible target/CUE and in-flight DSP-ramp equality are covered by core tests,
// not inferred from this private graph's state/lifecycle evidence.
void runSourceContinuation(const std::filesystem::path& directory)
{
    using Kind = conflux::audio::SourceHandoff::Kind;
    constexpr std::uint64_t frames = 48000 * 30;
    constexpr std::uint64_t peerStart = 512;
    constexpr std::array<float, 4> targets{0.F, .25F, .5F, .75F};
    auto producer = std::make_shared<LiveOwnerProducer>();
    Sink master("conflux-routing-check-source-continuation-master", 2);
    const RoutingConfig routing{pair(discover(2), master.name(), 0), {}};
    LiveSession::PlaybackSources owners{};
    owners[0] = liveOwnerFixture(701, frames, producer);
    // B gain=.5 and master=.5 restore the existing exact masterValue oracle.
    owners[1] = primedSyntheticSource(frames, masterValue[0] * 4.F, masterValue[1] * 4.F);
    auto* const oldIdentity = owners[0].get();
    auto* const peerIdentity = owners[1].get();
    const auto recordingPath = directory / "source-continuation.wav";
    auto recorder = std::make_unique<StereoRecorder>(recordingPath);
    LiveSession::InitialState initial;
    initial.sourceFrame = {128, peerStart};
    initial.cueFrame = {96, 384};
    initial.playing = {true, true};
    initial.deckGain = {.375F, .5F};
    initial.stemGain[0] = targets;
    initial.eqGainDb[0] = {-12.F, 3.F, -6.F};
    initial.masterGain = .5F;
    initial.crossfader = 1.F;
    initial.cueSelected = {true, false};
    initial.cueGain = .25F;
    LiveSession session(std::move(owners), initial);
    auto expectedDeckGain = initial.deckGain;
    LiveSession::State state{};
    std::uint64_t failedFrame = 0, takeoverAck = 0, retainedStarved = 0;
    std::uint64_t recordedBefore = 0, recorded = 0, written = 0;
    bool staleGenerationRejected = false, staleRevisionRejected = false, pendingControlAccepted = false;
    bool takeoverObserved = false, retiredAfterAck = false, pendingReturned = false, pendingInstalled = false;
    auto save = [&](bool passed, std::string_view error = {}) {
        master.saveOperands(diagnosticDirectory / "source-continuation-receiver.json");
        std::ofstream output(diagnosticDirectory / "source-continuation.json");
        output << "{\"passed\":" << (passed ? "true" : "false") << ",\"error\":" << json(error)
               << ",\"scope\":\"Actual LiveSession callback takeover from generated failed live stems to the same generated finite four-bank PCM at exact F. Target A is master-muted; state, ownership, peer and master-record continuity only. Audible target/CUE and DSP-ramp equality belong to complementary core tests. No model, physical audio or qualification.\""
               << ",\"failed_source_frame\":" << failedFrame << ",\"callback_end_takeover_output_frame\":" << takeoverAck
               << ",\"stale_source_generation_rejected\":" << (staleGenerationRejected ? "true" : "false")
               << ",\"seek_away_back_revision_rejected\":" << (staleRevisionRejected ? "true" : "false")
               << ",\"pending_target_gain_accepted_and_applied\":" << (pendingControlAccepted ? "true" : "false")
               << ",\"finite_candidate_progress_observed\":" << (takeoverObserved ? "true" : "false")
               << ",\"old_owner_retired_after_ack\":" << (retiredAfterAck ? "true" : "false")
               << ",\"pending_stop_ownership_returned\":" << (pendingReturned ? "true" : "false")
               << ",\"pending_stop_installed\":" << (pendingReturned ? (pendingInstalled ? "true" : "false") : "null")
               << ",\"retained_starved_frames\":" << retainedStarved
               << ",\"output_frames\":" << state.outputFrame << ",\"callbacks\":" << state.callbacks
               << ",\"source_frames\":[" << state.sourceFrame[0] << ',' << state.sourceFrame[1] << ']'
               << ",\"source_generations\":[" << state.sourceGeneration[0] << ',' << state.sourceGeneration[1] << ']'
               << ",\"transport_revisions\":[" << state.transportRevision[0] << ',' << state.transportRevision[1] << ']'
               << ",\"last_command_id\":" << state.lastCommandId
               << ",\"recorded_before_takeover\":" << recordedBefore << ",\"recorded_frames\":" << recorded
               << ",\"written_frames\":" << written << ",\"execution_deadline_misses\":" << state.deadlineMisses
               << ",\"producer_starts\":" << producer->started.load() << ",\"producer_exits\":" << producer->exited.load()
               << ",\"execution_deadline_gate\":" << (executionDeadlineGate ? "true" : "false") << "}\n";
    };
    try {
        std::string error;
        require(session.start(error, routing), "source-continuation: isolated callback session connects");
        (void)awaitSteadySamples(session);
        master.validateSamples(true);
        require(session.requestRecorder(recorder.get()), "source-continuation: one recorder attaches before induced failure");
        auto observe = [&] {
            const auto error = session.error();
            if (!error.empty()) throw std::runtime_error(error);
            for (std::size_t count = 0; count < 32 && session.pollState(state); ++count) {}
            if (master.wrong()) throw std::runtime_error("Continuation changed the exact audible peer samples");
        };
        auto controlsMatch = [&] {
            return state.deckGain == expectedDeckGain && state.eqGainDb == initial.eqGainDb &&
                state.cueFrame == initial.cueFrame && state.cueSelected == initial.cueSelected &&
                state.masterGain == initial.masterGain && state.crossfader == initial.crossfader &&
                state.cueGain == initial.cueGain && state.stemGain[0] == targets &&
                state.cueHeld == std::array<bool, 2>{} && state.cuePreview == std::array<bool, 2>{} &&
                state.sourceFrame[1] == peerStart + state.outputFrame && state.playing[1];
        };
        wait([&] {
            observe();
            return !session.recorderChangePending() && session.recorderAttached() &&
                recorder->acceptedFrames() >= 2048 && master.received(0) >= 2048 && master.received(1) >= 2048;
        }, "Continuation recorder/peer did not enter steady playback");
        require(controlsMatch() && state.sourceGeneration[0] == 0 && state.playing[0] &&
                !state.sourceReadError[0] && !state.sourceReadErrorObserved[0],
            "source-continuation: distinct nondefault deck/EQ/CUE/stem controls precede failure");
        producer->induceFailure.store(true, std::memory_order_release);
        wait([&] {
            observe();
            return state.sourceReadError[0] && state.sourceReadErrorObserved[0] && state.buffering[0] &&
                state.sourceFrame[0] > 128 && state.sourceFrame[0] + 1 < frames;
        }, "Generated live failure did not freeze a nonzero affected cursor");
        failedFrame = state.sourceFrame[0];
        const auto failedAt = state.outputFrame;
        wait([&] { observe(); return state.outputFrame >= failedAt + 512; },
            "Peer/output did not continue after generated source failure");
        require(state.sourceFrame[0] == failedFrame && controlsMatch() && state.playing[0] &&
                !state.sourceReadError[1] && !state.sourceReadErrorObserved[1] && !state.starvedFrames[1] &&
                producer->started == 1 && !producer->exited,
            "source-continuation: failed A freezes exactly while peer/controls/old owner remain live");
        auto candidate = primedSyntheticSource(frames, liveOwnerValue[0], liveOwnerValue[1], true);
        constexpr auto primeBudget = 2s;
        require(candidate->prime(failedFrame, primeBudget) && candidate->primedForContinuation(failedFrame),
            "source-continuation: same generated finite bank primes exact F off callback");
        auto* const candidateIdentity = candidate.get();
        const auto unchangedCandidate = [&] {
            if (!candidate || candidate.get() != candidateIdentity ||
                !candidate->primedForContinuation(failedFrame) || candidate->errorCode()) return false;
            const auto source = candidate->sourceRef();
            for (std::size_t role = 0; role < 4; ++role)
                if (!source.stemGain || source.stemGain(source.context, role) != 1.F) return false;
            return true;
        };
        const auto revisionBeforeSeeks = state.transportRevision[0];
        require(session.requestSourceContinuation(0, candidate, 1, revisionBeforeSeeks, failedFrame, 2) && !candidate,
            "source-continuation: stale-source ticket reaches callback without stealing old owner");
        std::optional<LiveSession::SourceReplacementResult> completion;
        wait([&] { observe(); completion = session.takeSourceReplacementResult(); return bool(completion); },
            "Stale-source continuation completion timed out");
        require(!completion->completion.installed && completion->completion.kind == Kind::Continuation &&
                completion->completion.generation == 2 && completion->retiredPlayback.get() == candidateIdentity,
            "source-continuation: callback rejects stale source generation and returns exact candidate");
        candidate = std::move(completion->retiredPlayback); completion.reset();
        staleGenerationRejected = true;
        require(unchangedCandidate() && state.sourceGeneration[0] == 0 && state.sourceFrame[0] == failedFrame &&
                controlsMatch() && !producer->exited,
            "source-continuation: stale-source rejection leaves candidate prime/mix and old deck untouched");
        std::uint32_t commandId = 3000;
        require(session.submit({RenderCore::Command::Type::Seek, 0, failedFrame + 1, 1.F, ++commandId}) &&
                session.submit({RenderCore::Command::Type::Seek, 0, failedFrame, 1.F, ++commandId}),
            "source-continuation: human seek away/back enters FIFO before source publication");
        require(session.requestSourceContinuation(0, candidate, 0, revisionBeforeSeeks, failedFrame, 3) && !candidate,
            "source-continuation: old-revision same-F candidate reaches callback after queued controls");
        wait([&] { observe(); completion = session.takeSourceReplacementResult(); return bool(completion); },
            "Seek-away/back continuation completion timed out");
        require(!completion->completion.installed && completion->completion.kind == Kind::Continuation &&
                completion->completion.generation == 3 && completion->retiredPlayback.get() == candidateIdentity,
            "source-continuation: callback rejects stale revision even after source cursor returns to F");
        candidate = std::move(completion->retiredPlayback); completion.reset();
        wait([&] { observe(); return state.lastCommandId == commandId && state.sourceFrame[0] == failedFrame; },
            "Queued seek-away/back did not settle at the original failed cursor");
        staleRevisionRejected = true;
        require(unchangedCandidate() && state.transportRevision[0] >= revisionBeforeSeeks + 2 &&
                state.sourceGeneration[0] == 0 && controlsMatch() && !producer->exited,
            "source-continuation: stale-revision rejection preserves candidate prime and latest human controls");
        const auto takeoverRevision = state.transportRevision[0];
        const auto beforeOutput = state.outputFrame;
        recordedBefore = recorder->acceptedFrames();
        require(session.requestSourceContinuation(0, candidate, 0, takeoverRevision, failedFrame, 4) && !candidate,
            "source-continuation: fresh exact-F ticket transfers only the finite candidate owner");
        require(session.sourceReplacementPending() &&
                session.submit({RenderCore::Command::Type::DeckGain, 0, 0, .625F, ++commandId}),
            "source-continuation: target human gain remains accepted while continuation completion is uncollected");
        expectedDeckGain[0] = .625F;
        wait([&] {
            observe();
            return state.sourceGeneration[0] == 4 && state.sourceFrame[0] > failedFrame &&
                state.lastCommandId == commandId && state.deckGain == expectedDeckGain;
        }, "Finite bank and queued human gain did not progress before completion collection");
        pendingControlAccepted = true;
        require(session.sourceReplacementPending() && !producer->exited && session.recorderAttached() &&
                !session.recorderChangePending() && controlsMatch() && state.playing[0],
            "source-continuation: candidate renders while old owner and uncollected callback-end completion stay retained");
        wait([&] { observe(); completion = session.takeSourceReplacementResult(); return bool(completion); },
            "Successful continuation completion timed out");
        require(completion->completion.installed && completion->completion.kind == Kind::Continuation &&
                completion->completion.generation == 4 && completion->completion.deck == 0 &&
                completion->completion.outputFrame > beforeOutput && completion->completion.retired.sourceFrame == failedFrame &&
                completion->completion.retired.readFailed && completion->completion.retired.starvedFrames &&
                completion->retiredPlayback.get() == oldIdentity && !producer->exited,
            "source-continuation: callback-end acquire returns exact failed owner and original diagnostics at F");
        takeoverAck = completion->completion.outputFrame;
        retainedStarved = completion->completion.retired.starvedFrames;
        const auto progressed = state;
        wait([&] { observe(); return state.outputFrame >= progressed.outputFrame + 1024; },
            "Finite continuation did not progress after callback acknowledgement");
        require(state.sourceFrame[0] - progressed.sourceFrame[0] == state.outputFrame - progressed.outputFrame &&
                state.sourceFrame[0] > failedFrame && state.transportRevision[0] == takeoverRevision + 1 &&
                state.sourceGeneration[0] == 4 && !state.sourceReadError[0] && state.sourceReadErrorObserved[0] &&
                state.starvedFrames[0] == retainedStarved && !state.buffering[0] && controlsMatch() &&
                recorder->acceptedFrames() > recordedBefore && !recorder->failed() && !recorder->overflowCount(),
            "source-continuation: actual finite reads advance exact source/output deltas without resetting controls or historical faults");
        takeoverObserved = true;
        auto retirement = std::async(std::launch::async,
            [retired = std::move(completion->retiredPlayback)]() mutable { retired.reset(); });
        completion.reset(); retirement.get();
        require(producer->exited == 1, "source-continuation: failed live producer joins only after acquired retirement");
        retiredAfterAck = true;
        require(session.submit({RenderCore::Command::Type::Pause, 0, 0, 1.F, ++commandId}),
            "source-continuation: installed finite source still accepts human transport");
        wait([&] { observe(); return state.lastCommandId == commandId && !state.playing[0]; },
            "Finite source pause did not reach its stable cleanup cursor");
        const auto pendingFrame = state.sourceFrame[0];
        auto pending = primedSyntheticSource(frames, liveOwnerValue[0], liveOwnerValue[1], true);
        require(pending->prime(pendingFrame, primeBudget) && pending->primedForContinuation(pendingFrame),
            "source-continuation: cleanup candidate primes its exact paused cursor");
        auto* const pendingIdentity = pending.get();
        require(session.requestSourceContinuation(0, pending, 4, state.transportRevision[0], pendingFrame, 5) && !pending,
            "source-continuation: pending cleanup ticket retains a second exact finite owner");
        master.validateSamples(false); // Expected graph stop is outside receiver delivery gates.
        auto stopped = session.stopAndTakePlaybacks();
        state = session.stoppedState();
        require(stopped.replacement && stopped.replacement->completion.kind == Kind::Continuation &&
                stopped.replacement->completion.generation == 5 && stopped.replacement->completion.deck == 0,
            "source-continuation: quiescence returns the pending continuation completion exactly once");
        pendingInstalled = stopped.replacement->completion.installed;
        require(stopped.active[0].get() == (pendingInstalled ? pendingIdentity : candidateIdentity) &&
                stopped.replacement->retiredPlayback.get() == (pendingInstalled ? candidateIdentity : pendingIdentity) &&
                stopped.active[1].get() == peerIdentity && state.sourceGeneration[0] == (pendingInstalled ? 5U : 4U),
            "source-continuation: either stop race partitions all active/candidate owners without loss or early destruction");
        if (!pendingInstalled)
            require(stopped.replacement->retiredPlayback->primedForContinuation(pendingFrame),
                "source-continuation: uninstalled stop-race candidate returns with its unused exact prime");
        pendingReturned = true;
        recorded = recorder->acceptedFrames();
        require(!session.sourceReplacementPending() && !session.recorderAttached() && !session.recorderChangePending() &&
                state.sourceFrame[0] == pendingFrame && !state.playing[0] && controlsMatch() &&
                state.starvedFrames[0] == retainedStarved && state.sourceReadErrorObserved[0] && !state.sourceReadError[0] &&
                !state.sourceReadError[1] && !state.sourceReadErrorObserved[1] && !state.starvedFrames[1] &&
                !state.invalidBuffers && !state.rejected,
            "source-continuation: stopped callback state preserves both positions, controls, diagnostics and detached recorder");
        auto cleanup = std::async(std::launch::async, [stopped = std::move(stopped)]() mutable {
            stopped.active = {}; stopped.replacement.reset();
        });
        cleanup.get();
        session.stop();
        std::this_thread::sleep_for(40ms);
        LiveSession::State unexpected;
        require(!session.pollState(unexpected) && recorder->acceptedFrames() == recorded &&
                session.stoppedState().callbacks == state.callbacks,
            "source-continuation: quiesced ownership cleanup produces no later callback snapshots or recorder writes");
        recorder->stop(); written = recorder->writtenFrames();
        require(recorded && written == recorded && !recorder->failed() && !recorder->overflowCount(),
            "source-continuation: continuously attached master recording drains with no overflow or lost frame");
        verifyRecording(recordingPath, recorded);
        require(!master.wrong() && (!executionDeadlineGate ||
                master.continuousAfterSignal()),
            "source-continuation: peer receiver remains exact; delivery gate follows existing execution mode");
        if (executionDeadlineGate) require(!state.deadlineMisses, "source-continuation: no callback execution deadline misses");
        save(true);
    } catch (const std::exception& error) {
        save(false, error.what());
        failureDiagnostic(session, "source-continuation", error.what());
        saveFailedRecordingOperands(session, *recorder, recordingPath,
            diagnosticDirectory / "source-continuation-failed-recording.json");
        throw;
    }
}

// Direct callback integration only. Core recovery tests supply audible target
// marker/CUE/envelope/ramp proof. Here A is master-muted, preserving the existing
// exact audible peer and complete-recording oracle while real OUT/F/owner state
// proves the split in LiveSession::process, without controller or callback hooks.
void runResidentSourceContinuation(const std::filesystem::path& directory, std::string_view label)
{
    using Kind = conflux::audio::SourceHandoff::Kind;
    using Range = conflux::audio::AudioResidentHoldRange;
    constexpr std::uint64_t frames = 48000 * 30, reserve = 262144, rangeId = 771, peerStart = 512;
    constexpr std::uint64_t generation = 5;
    const bool interior = label == "interior";
    const bool entry = label == "entry";
    const std::string_view expectedInstallPhase = interior ? "callback_interior" :
        entry ? "callback_entry" : "callback_entry_or_end";
    const auto cutoff = reserve + (interior ? 17U : 0U);
    const std::string prefix = "resident-takeover-" + std::string(label);
    Range range{rangeId, 4096, 6144, 2048 * Range::bytesPerFrame, Range::Provenance::DjRange};
    auto producer = std::make_shared<LiveOwnerProducer>();
    // Prepare finite material before starting callbacks, so slow anonymous-file
    // creation cannot overflow the state queue needed for exact END snapshots.
    auto candidate = primedSyntheticSource(frames, liveOwnerValue[0], liveOwnerValue[1], true);
    require(candidate->prime(cutoff, 2s) && candidate->primedForContinuation(cutoff),
        prefix + ": finite same-fixture bank primes exact known F before callbacks");
    auto* const candidateIdentity = candidate.get();
    Sink master("conflux-routing-check-" + prefix + "-master", 2);
    const RoutingConfig routing{pair(discover(2), master.name(), 0), {}};
    LiveSession::PlaybackSources owners{};
    owners[0] = liveOwnerFixture(1701, frames, producer, range, cutoff);
    owners[1] = primedSyntheticSource(frames, masterValue[0] * 4.F, masterValue[1] * 4.F);
    auto* const oldIdentity = owners[0].get();
    auto* const peerIdentity = owners[1].get();
    const auto recordingPath = directory / (prefix + ".wav");
    auto recorder = std::make_unique<StereoRecorder>(recordingPath);
    LiveSession::InitialState initial;
    initial.sourceFrame = {0, peerStart}; // Output/F phase is intentional, unlike the legacy128-frame start.
    initial.cueFrame = {96, 384}; initial.playing = {true, true};
    initial.deckGain = {.375F, .5F}; initial.masterGain = .5F; initial.crossfader = 1.F;
    initial.eqGainDb[0] = {-12.F, 3.F, -6.F};
    initial.cueSelected = {true, false}; initial.cueGain = .25F;
    initial.stemGain[0] = {0.F, .25F, .5F, .75F}; initial.residentHoldRangeId[0] = rangeId;
    auto targets = initial.stemGain[0];
    LiveSession session(std::move(owners), initial);
    LiveSession::State state{};
    std::optional<LiveSession::State> firstInstalled;
    std::uint64_t revision = 0, beforeOutput = 0, beforeAudible = 0, beforePhase = 0;
    std::uint64_t ackOutput = 0, swapOutput = 0, suffixFrames = 0;
    std::string_view observedInstallPhase = "not_observed";
    std::uint64_t recordedBefore = 0, recorded = 0, written = 0;
    unsigned staleRejected = 0;
    bool retiredAfterAck = false, ownerBundleReturned = false;
    const auto save = [&](bool passed, std::string_view error = {}) {
        master.saveOperands(diagnosticDirectory / (prefix + "-receiver.json"));
        std::ofstream output(diagnosticDirectory / (prefix + ".json"));
        output << "{\"passed\":" << (passed ? "true" : "false") << ",\"qualified\":false,\"error\":" << json(error)
               << ",\"case\":" << json(label)
               << ",\"scope\":\"Actual private LiveSession range-bound callback split, parked F consumption, owner ACK, exact audible peer and complete master recording. A is master-muted; audible target/CUE/ramp equality is complementary core-test evidence. No model, physical audio or qualification.\""
               << ",\"fixed_quantum\":256,\"parked_F\":" << cutoff << ",\"hold_entry_output_frame\":" << cutoff
               << ",\"approved_range_frames\":2048,\"callback_end_ack_output_frame\":" << ackOutput
               << ",\"actual_swap_output_frame\":" << swapOutput << ",\"first_prepared_suffix_frames\":" << suffixFrames
               << ",\"expected_install_phase\":" << json(expectedInstallPhase)
               << ",\"observed_install_phase\":" << json(observedInstallPhase)
               << ",\"forced_entry_and_end_population\":false"
               << ",\"prepublication_output_frame\":" << beforeOutput << ",\"prepublication_audible_frame\":" << beforeAudible
               << ",\"prepublication_hold_offset_modulo\":" << beforePhase
               << ",\"stale_tickets_rejected\":" << staleRejected
               << ",\"old_owner_retired_after_ack\":" << (retiredAfterAck ? "true" : "false")
               << ",\"quiesced_active_owner_bundle_returned\":" << (ownerBundleReturned ? "true" : "false")
               << ",\"producer_failure_after_hold\":" << (interior ? "true" : "false")
               << ",\"producer_starts\":" << producer->started.load() << ",\"producer_exits\":" << producer->exited.load()
               << ",\"output_frames\":" << state.outputFrame << ",\"source_frame\":" << state.sourceFrame[0]
               << ",\"source_generation\":" << state.sourceGeneration[0] << ",\"transport_revision\":" << state.transportRevision[0]
               << ",\"historical_read_failure\":" << (state.sourceReadErrorObserved[0] ? "true" : "false")
               << ",\"starved_frames\":" << state.starvedFrames[0] << ",\"snapshot_drops\":" << state.snapshotDrops
               << ",\"recorded_before_takeover\":" << recordedBefore << ",\"recorded_frames\":" << recorded
               << ",\"written_frames\":" << written << ",\"execution_deadline_gate\":" << (executionDeadlineGate ? "true" : "false") << "}\n";
    };
    const auto observe = [&] {
        const auto error = session.error();
        if (!error.empty()) throw std::runtime_error(error);
        for (std::size_t index = 0; index < 32 && session.pollState(state); ++index)
            if (state.sourceGeneration[0] == generation && !firstInstalled) firstInstalled = state;
        if (master.wrong()) throw std::runtime_error("Resident takeover changed exact audible peer samples");
        if (state.snapshotDrops) throw std::runtime_error("Resident takeover lost callback END state population");
    };
    const auto controlsMatch = [&] {
        return state.deckGain == initial.deckGain && state.eqGainDb == initial.eqGainDb &&
            state.cueFrame == initial.cueFrame && state.cueSelected == initial.cueSelected &&
            state.masterGain == initial.masterGain && state.crossfader == initial.crossfader &&
            state.cueGain == initial.cueGain && state.stemGain[0] == targets &&
            state.sourceFrame[1] == peerStart + state.outputFrame && state.playing[0] && state.playing[1];
    };
    const auto unchangedCandidate = [&] {
        if (!candidate || candidate.get() != candidateIdentity || !candidate->primedForContinuation(cutoff) || candidate->errorCode())
            return false;
        const auto source = candidate->sourceRef();
        for (std::size_t role = 0; role < 4; ++role)
            if (source.stemGain(source.context, role) != 1.F) return false;
        return true;
    };
    try {
        std::string error;
        require(session.start(error, routing), prefix + ": isolated direct callback session connects");
        (void)awaitSteadySamples(session); master.validateSamples(true);
        require(session.requestRecorder(recorder.get()), prefix + ": recorder attaches after existing startup warmup");
        wait([&] { observe(); return session.recorderAttached() && !session.recorderChangePending() &&
            recorder->acceptedFrames() >= 2048; }, "Resident recorder did not settle");
        wait([&] { observe(); return state.residentHold[0].active && state.sourceFrame[0] == cutoff; },
            "Genuine generated cutoff did not enter resident hold at exact F");
        require(controlsMatch() && state.sourcePosition[0] == double(cutoff) && state.residentHold[0].rangeId == rangeId &&
            state.residentHold[0].ready && state.residentHold[0].armed && !state.residentHold[0].exitPending &&
            state.streamFramesMin == 256 && state.streamFramesMax == 256 && state.graphRate == 48000 &&
            !state.buffering[0] && !state.starvedFrames[0] && !state.sourceReadErrorObserved[0] &&
            !state.sourceReadError[0] && producer->started == 1 && !producer->exited,
            prefix + ": approved hold parks known F with exact quantum and no discarded/starved frames");
        revision = state.transportRevision[0];
        if (interior) {
            // F must be reached by real starvation first. Failing a producer as
            // soon as it publishes its cutoff would bypass buffered PCM early.
            producer->induceFailure.store(true, std::memory_order_release);
            wait([&] { observe(); return state.sourceReadError[0] && state.residentHold[0].errorCode == EIO; },
                "Held producer EIO did not become visible");
            require(!state.sourceReadErrorObserved[0] && !state.starvedFrames[0] && state.residentHold[0].active,
                prefix + ": resident PCM stays audible after independent producer error without fabricating a failed read");
        }
        std::optional<LiveSession::SourceReplacementResult> completion;
        for (unsigned bad = 0; bad < 3; ++bad) {
            require(session.requestSourceContinuation(0, candidate, bad == 0 ? 1 : 0,
                bad == 1 ? revision-1 : revision, cutoff, 2+bad, bad == 2 ? rangeId+1 : rangeId) && !candidate,
                prefix + ": stale source/revision/range ticket reaches the real callback");
            wait([&] { observe(); completion = session.takeSourceReplacementResult(); return bool(completion); },
                "Stale resident continuation completion timed out");
            require(!completion->completion.installed && completion->completion.kind == Kind::Continuation &&
                completion->completion.generation == 2+bad && completion->retiredPlayback.get() == candidateIdentity &&
                state.sourceGeneration[0] == 0 && state.sourceFrame[0] == cutoff && state.transportRevision[0] == revision &&
                state.residentHold[0].active && controlsMatch() && !producer->exited,
                prefix + ": callback rejects stale identity without replacing the current hold");
            candidate = std::move(completion->retiredPlayback); completion.reset();
            require(unchangedCandidate(), prefix + ": rejected owner returns with exact unused prime and unchanged mix");
            ++staleRejected;
        }
        if (entry) {
            // Observe one exact OUT snapshot, then publish once. This does not
            // lock callback timing; a different actual phase must fail below.
            wait([&] { observe(); return state.residentHold[0].active &&
                state.residentHold[0].rangeId == rangeId && state.sourceGeneration[0] == 0 &&
                state.sourceFrame[0] == cutoff && state.transportRevision[0] == revision &&
                state.residentHold[0].audibleFrame == range.outFrame; },
                "Exact aligned OUT snapshot did not arrive before the single entry publication");
        }
        beforeOutput = state.outputFrame; beforeAudible = state.residentHold[0].audibleFrame;
        require(beforeOutput >= cutoff && beforeOutput % 256 == 0 &&
            beforeAudible >= range.inFrame && beforeAudible <= range.outFrame,
            prefix + ": saved callback END and resident cursor admit bounded exact phase arithmetic");
        beforePhase = (beforeAudible-range.inFrame)%2048;
        require(beforePhase == (beforeOutput-cutoff)%2048 && beforePhase%256 == (interior ? 239U : 0U),
            prefix + ": saved audible phase matches parked F and exact output clock before publication");
        // A starts at source0 and reaches F without loss. Every later old span
        // advances audible offset with output, while each wrap subtracts 2048.
        // Since 2048 is divisible by 256, interior F%256==17 means every entry
        // remains 239 mod 256 into the hold: OUT is always 17 frames later within
        // the selected callback, regardless of priming, publication or wraps.
        recordedBefore = recorder->acceptedFrames();
        RenderCore::Command gain{RenderCore::Command::Type::StemGain, 0};
        gain.id = 6001; gain.stem = 0; gain.gain = .375F;
        require(session.submit(gain), prefix + ": current stem target enters FIFO before range publication");
        targets[0] = .375F;
        require(session.requestSourceContinuation(0, candidate, 0, revision, cutoff, generation, rangeId) && !candidate,
            prefix + ": fresh exact range transfers one primed finite owner to the existing mailbox");
        wait([&] { observe(); return firstInstalled.has_value(); }, "Actual resident OUT takeover did not publish a new generation");
        require(session.sourceReplacementPending() && !producer->exited && session.recorderAttached(),
            prefix + ": old owner stays alive through the uncollected installed callback END");
        wait([&] { observe(); completion = session.takeSourceReplacementResult(); return bool(completion); },
            "Resident installed callback completion timed out");
        require(completion->completion.installed && completion->completion.kind == Kind::Continuation &&
            completion->completion.generation == generation && completion->completion.deck == 0 &&
            completion->completion.retired.sourceFrame == cutoff && completion->completion.retired.starvedFrames == 0 &&
            completion->completion.retired.readFailed == interior && completion->retiredPlayback.get() == oldIdentity &&
            completion->completion.outputFrame == firstInstalled->outputFrame && !producer->exited,
            prefix + ": matching callback END acquire returns exactly the retained original owner and fault");
        ackOutput = completion->completion.outputFrame;
        require(firstInstalled->sourceFrame[0] >= cutoff && firstInstalled->sourceFrame[0]-cutoff <= 256,
            prefix + ": installed callback contains at most its one finite suffix");
        suffixFrames = firstInstalled->sourceFrame[0]-cutoff;
        require(ackOutput >= cutoff+suffixFrames && ackOutput%256 == 0 && ackOutput > beforeOutput,
            prefix + ": completion clock bounds subtraction and matches a later fixed-quantum END");
        swapOutput = ackOutput-suffixFrames;
        observedInstallPhase = suffixFrames == 0 ? "callback_end" :
            suffixFrames == 256 ? "callback_entry" : "callback_interior";
        // Aligned OUT may be observed first at callback ENTRY or reached by
        // the old prefix at callback END. Boundary accepts either exact phase;
        // entry requires the measured full suffix below. Never retry publication.
        require((swapOutput-cutoff)%2048 == 0 &&
            swapOutput%256 == (interior ? 17U : 0U) &&
            (interior ? suffixFrames == 239U : (suffixFrames == 0 || suffixFrames == 256)) &&
            firstInstalled->transportRevision[0] == revision+1 && firstInstalled->lastCommandId == gain.id &&
            firstInstalled->stemGain[0] == targets && !firstInstalled->residentHold[0].supported &&
            firstInstalled->sourceReadErrorObserved[0] == interior && !firstInstalled->sourceReadError[0],
            prefix + ": exact OUT/F/ACK clocks prove the observed interior or aligned takeover phase");
        if (entry) require(suffixFrames == 256 && observedInstallPhase == "callback_entry",
            prefix + ": single publication must install at callback ENTRY with a full 256-frame finite suffix");
        const auto progressed = state;
        wait([&] { observe(); return state.outputFrame >= progressed.outputFrame+1024 && state.sourceFrame[0] > cutoff; },
            "Finite resident takeover did not consume its exact F window");
        require(state.sourceFrame[0]-progressed.sourceFrame[0] == state.outputFrame-progressed.outputFrame &&
            state.sourceGeneration[0] == generation && state.transportRevision[0] == revision+1 && controlsMatch() &&
            state.sourceReadErrorObserved[0] == interior && !state.sourceReadError[0] &&
            !state.starvedFrames[0] && !state.starvedFrames[1] && !state.invalidBuffers && !state.rejected &&
            recorder->acceptedFrames() > recordedBefore && !recorder->failed() && !recorder->overflowCount(),
            prefix + ": exact finite/peer clocks, manual target, EQ/CUE and cumulative health remain intact");
        auto oldRef = completion->retiredPlayback->sourceRef();
        require(!oldRef.residentHoldState(oldRef.context).active &&
            completion->retiredPlayback->errorCode() == (interior ? EIO : 0),
            prefix + ": acknowledged old owner has no resident borrow and retains its original error");
        auto retirement = std::async(std::launch::async,
            [retired = std::move(completion->retiredPlayback)]() mutable { retired.reset(); });
        completion.reset(); retirement.get(); retiredAfterAck = true;
        require(producer->exited == 1, prefix + ": original producer joins only after acquired off-thread retirement");
        master.validateSamples(false);
        auto stopped = session.stopAndTakePlaybacks(); state = session.stoppedState();
        require(!stopped.replacement && stopped.active[0].get() == candidateIdentity &&
            stopped.active[1].get() == peerIdentity && !session.sourceReplacementPending() &&
            !session.recorderAttached() && !session.recorderChangePending(),
            prefix + ": quiescence returns both exact active owners and detaches the recorder");
        ownerBundleReturned = true; recorded = recorder->acceptedFrames();
        auto cleanup = std::async(std::launch::async, [stopped = std::move(stopped)]() mutable { stopped.active = {}; });
        cleanup.get(); session.stop();
        recorder->stop(); written = recorder->writtenFrames();
        require(recorded && written == recorded && !recorder->failed() && !recorder->overflowCount(),
            prefix + ": complete peer master recording drains without omitted frames");
        verifyRecording(recordingPath, recorded);
        require(!master.wrong() && (!executionDeadlineGate || master.continuousAfterSignal()),
            prefix + ": original exact peer receiver oracle remains strict");
        if (executionDeadlineGate) require(!state.deadlineMisses, prefix + ": no callback execution deadline misses");
        save(true);
    } catch (const std::exception& error) {
        save(false, error.what()); failureDiagnostic(session, prefix.c_str(), error.what());
        saveFailedRecordingOperands(session, *recorder, recordingPath, diagnosticDirectory / (prefix + "-failed-recording.json"));
        throw;
    }
}


void runProcessedResidentContinuation(const std::filesystem::path& directory, std::string_view label)
{
    using Kind = conflux::audio::SourceHandoff::Kind;
    using Range = conflux::audio::AudioResidentHoldRange;
    constexpr std::uint64_t frames = 48000 * 30, peerStart = 512, rangeId = 879, generation = 5;
    constexpr std::uint32_t tempoId = 6101, masterTempoId = 6102, armId = 6103, enterId = 6104, mixId = 6105;
    const bool forceAutomaticEntry = label == "tempo-master-fast-auto";
    const bool keyLock = label == "tempo-master-fast" || label == "tempo-master-slow" || forceAutomaticEntry;
    const double percent = label == "tempo-fast" || label == "tempo-master-fast" || forceAutomaticEntry ? 6. : -6.;
    const double rate = 1. + percent / 100.;
    const std::string prefix = "resident-takeover-" + std::string(label);
    const Range range{rangeId, 4096, 4096 + 8193, Range::retainedBytes(8193), Range::Provenance::DjRange};
    auto producer = std::make_shared<LiveOwnerProducer>();
    auto candidate = primedSyntheticSource(frames, liveOwnerValue[0], liveOwnerValue[1], true);
    auto* const candidateIdentity = candidate.get();
    Sink master("conflux-routing-check-" + prefix + "-master", 2);
    const RoutingConfig routing{pair(discover(2), master.name(), 0), {}};
    LiveSession::PlaybackSources owners{};
    owners[0] = liveOwnerFixture(1801, frames, producer, range);
    owners[1] = primedSyntheticSource(frames, masterValue[0] * 4.F, masterValue[1] * 4.F);
    auto* const oldIdentity = owners[0].get();
    auto* const peerIdentity = owners[1].get();
    const auto path = directory / (prefix + ".wav");
    auto recorder = std::make_unique<StereoRecorder>(path);
    LiveSession::InitialState initial;
    initial.sourceFrame = {0, peerStart};
    initial.cueFrame = {96, 384};
    initial.playing = {true, true};
    initial.deckGain = {.375F, .5F};
    initial.masterGain = .5F;
    initial.crossfader = 1.F;
    initial.eqGainDb[0] = {-12.F, 3.F, -6.F};
    initial.cueSelected = {true, false};
    initial.cueGain = .25F;
    initial.stemGain[0] = {0.F, .25F, .5F, .75F};
    auto targets = initial.stemGain[0];
    LiveSession session(std::move(owners), initial);
    LiveSession::State state{};
    std::optional<LiveSession::State> firstHeld, lastLinear, firstInstalled;
    bool retiredAfterAck = false, ownersReturned = false;
    std::uint64_t expectedRejected = 0;
    bool activeBeforeEnter = false;
    std::uint64_t beforeEnterOutput = 0, beforeEnterAudible = 0;
    double parked = 0;
    std::uint64_t revision = 0, baselineStarved = 0, holdEntryOutput = 0, ackOutput = 0, swapOutput = 0,
                  suffix = 0, holdStarved = 0, recorded = 0, written = 0;
    unsigned staleRejected = 0;
    const auto save = [&](bool passed, std::string_view error = {}) {
        master.saveOperands(diagnosticDirectory / (prefix + "-receiver.json"));
        std::ofstream out(diagnosticDirectory / (prefix + ".json"));
        out << "{\"passed\":" << (passed ? "true" : "false")
            << ",\"qualified\":false,\"case\":" << json(label)
            << ",\"scope\":\"Generated private LiveSession processed recovery OUT handoff; exact "
               "peer/recording and nominal clock metadata. A is master-muted; core tests cover its DSP PCM "
               "and both buses. Functional-only mode retains buffering but does not qualify its absence. "
               "No model, physical audio, musical, sustained or latency qualification.\""
            << ",\"error\":" << json(error) << ",\"percent\":" << percent
            << ",\"master_tempo\":" << (keyLock ? "true" : "false")
            << ",\"parked_nominal_position\":" << std::setprecision(17) << parked
            << ",\"hold_entry_output_frame\":" << holdEntryOutput
            << ",\"active_before_enter\":" << (activeBeforeEnter ? "true" : "false")
            << ",\"before_enter_output_frame\":" << beforeEnterOutput
            << ",\"before_enter_audible_frame\":" << beforeEnterAudible
            << ",\"first_held_audible_frame\":" << (firstHeld ? firstHeld->residentHold[0].audibleFrame : 0)
            << ",\"rejected_commands\":" << state.rejected
            << ",\"expected_rejected_commands\":" << expectedRejected
            << ",\"first_held_last_command_id\":" << (firstHeld ? firstHeld->lastCommandId : 0)
            << ",\"last_linear_output_frame\":" << (lastLinear ? lastLinear->outputFrame : 0)
            << ",\"last_linear_nominal_position\":" << (lastLinear ? lastLinear->sourcePosition[0] : 0)
            << ",\"callback_end_ack_output_frame\":" << ackOutput << ",\"swap_output_frame\":" << swapOutput
            << ",\"prepared_suffix_output_frames\":" << suffix
            << ",\"hold_starved_output_frames\":" << holdStarved
            << ",\"stale_tickets_rejected\":" << staleRejected
            << ",\"retired_after_ack\":" << (retiredAfterAck ? "true" : "false")
            << ",\"quiesced_owners_returned\":" << (ownersReturned ? "true" : "false")
            << ",\"historical_read_failure\":" << (state.sourceReadErrorObserved[0] ? "true" : "false")
            << ",\"pre_hold_starved_frames\":" << baselineStarved
            << ",\"final_starved_frames\":" << state.starvedFrames[0]
            << ",\"snapshot_drops\":" << state.snapshotDrops << ",\"recorded_frames\":" << recorded
            << ",\"written_frames\":" << written << ",\"producer_starts\":" << producer->started.load()
            << ",\"producer_exits\":" << producer->exited.load() << "}\n";
    };
    const auto observe = [&] {
        const auto error = session.error();
        if (!error.empty())
            throw std::runtime_error(error);
        for (std::size_t i = 0; i < 32 && session.pollState(state); ++i) {
            // An armed source may enter recovery itself while setup or the
            // manual entry command is waiting. Retain the actual first held
            // callback, including a possible linear prefix in that callback.
            if (!firstHeld && state.sourceGeneration[0] == 0) {
                if (state.lastCommandId >= armId && state.residentHold[0].active)
                    firstHeld = state;
                else
                    lastLinear = state;
            }
            if (!firstInstalled && state.sourceGeneration[0] == generation)
                firstInstalled = state;
        }
        if (master.wrong())
            throw std::runtime_error("Processed continuation changed the exact peer samples");
        if (state.snapshotDrops)
            throw std::runtime_error("Processed continuation lost callback END snapshots");
    };
    const auto controlsMatch = [&] {
        return state.deckGain == initial.deckGain && state.eqGainDb == initial.eqGainDb &&
               state.cueFrame == initial.cueFrame && state.cueSelected == initial.cueSelected &&
               state.cueGain == initial.cueGain && state.masterGain == initial.masterGain &&
               state.crossfader == initial.crossfader && state.stemGain[0] == targets &&
               state.sourceFrame[1] == peerStart + state.outputFrame && state.playing[0] &&
               state.playing[1] && state.tempo[0].active && state.tempo[0].percent == percent &&
               state.tempo[0].keyLock == keyLock;
    };
    try {
        std::string error;
        require(session.start(error, routing), prefix + ": private session connects");
        (void)awaitSteadySamples(session);
        master.validateSamples(true);
        RenderCore::Command tempo{RenderCore::Command::Type::TempoPercent, 0};
        tempo.id = tempoId;
        tempo.tempoPercent = percent;
        require(session.submit(tempo), prefix + ": real callback receives selected BPM change");
        if (keyLock) {
            RenderCore::Command command{RenderCore::Command::Type::MasterTempo, 0};
            command.id = masterTempoId;
            require(session.submit(command), prefix + ": real callback receives Master Tempo");
        }
        wait(
            [&] {
                observe();
                return state.lastCommandId >= (keyLock ? masterTempoId : tempoId) &&
                       state.sourceFrame[0] > 4096 && !state.buffering[0] &&
                       state.tempo[0].appliedPercent == percent && controlsMatch();
            },
            "Processed live source did not settle before recovery arm");
        RenderCore::Command arm{RenderCore::Command::Type::ResidentHoldArm, 0};
        arm.id = armId;
        arm.residentHoldToken = rangeId;
        arm.transportRevision = state.transportRevision[0];
        require(session.submit(arm), prefix + ": exact recovery range enters control FIFO");
        wait(
            [&] {
                observe();
                return state.lastCommandId == armId && state.residentHold[0].ready &&
                       state.residentHold[0].armed;
            },
            "Processed recovery range did not become ready");
        if (forceAutomaticEntry) {
            producer->induceFailure.store(true, std::memory_order_release);
            wait([&] { observe(); return firstHeld.has_value(); },
                 "Induced early automatic recovery did not enter");
        }
        require(session.requestRecorder(recorder.get()), prefix + ": recorder request accepted");
        wait(
            [&] {
                observe();
                return session.recorderAttached() && !session.recorderChangePending() &&
                       recorder->acceptedFrames() >= 2048;
            },
            "Processed recovery recorder did not attach");
        activeBeforeEnter = state.residentHold[0].active;
        beforeEnterOutput = state.outputFrame;
        beforeEnterAudible = state.residentHold[0].audibleFrame;
        require(!state.rejected, prefix + ": setup controls applied without rejection");
        RenderCore::Command enter{RenderCore::Command::Type::ResidentHoldEnter, 0};
        enter.id = enterId;
        enter.residentHoldToken = rangeId;
        enter.transportRevision = state.transportRevision[0];
        require(session.submit(enter), prefix + ": current recovery entry submitted");
        wait(
            [&] {
                observe();
                return firstHeld && state.lastCommandId == enterId;
            },
            "Processed hold did not enter through the actual callback");
        // Automatic entry before this FIFO command legitimately rejects the
        // now-redundant Enter, and no other control may be rejected.
        expectedRejected = firstHeld->lastCommandId < enterId ? 1 : 0;
        require(state.rejected == expectedRejected && (!forceAutomaticEntry || expectedRejected == 1),
                prefix + ": entry applies or is rejected only after observed automatic recovery");
        parked = firstHeld->sourcePosition[0];
        revision = firstHeld->transportRevision[0];
        require(lastLinear && firstHeld->outputFrame >= 256 && firstHeld->outputFrame % 256 == 0 &&
                    lastLinear->outputFrame + 256 == firstHeld->outputFrame &&
                    !lastLinear->residentHold[0].active,
                prefix + ": first held snapshot follows the last linear callback END");
        baselineStarved = lastLinear->starvedFrames[0];
        const double linearPrefix = (parked - lastLinear->sourcePosition[0]) / rate;
        require(std::isfinite(linearPrefix) && linearPrefix >= -1e-6 && linearPrefix < 256. &&
                    std::abs(linearPrefix - std::round(linearPrefix)) < 1e-6,
                prefix + ": parked cursor identifies the actual linear prefix before recovery");
        holdEntryOutput = lastLinear->outputFrame + std::uint64_t(std::llround(std::max(0., linearPrefix)));
        require(std::isfinite(parked) && parked >= 0 && parked < double(frames) &&
                    state.sourcePosition[0] == parked && state.sourceFrame[0] == std::uint64_t(parked) &&
                    state.streamFramesMin == 256 && state.streamFramesMax == 256 &&
                    state.graphRate == 48000 && controlsMatch() && !state.buffering[0] &&
                    state.residentHold[0].rangeId == rangeId && state.residentHold[0].ready &&
                    state.residentHold[0].armed && !state.residentHold[0].exitPending,
                prefix + ": actual processed hold parks F with unchanged manual controls");
        producer->induceFailure.store(true, std::memory_order_release);
        wait(
            [&] {
                observe();
                return state.sourceReadError[0] && state.residentHold[0].errorCode == EIO;
            },
            "Processed held producer EIO did not become visible");
        require(!state.sourceReadErrorObserved[0] &&
                    (!executionDeadlineGate || state.starvedFrames[0] == baselineStarved) &&
                    state.residentHold[0].active,
                prefix + ": independent producer failure leaves resident audio running");
        auto priming = std::async(std::launch::async, [&, mode = state.tempo[0]] {
            return candidate->primeContinuation(parked, mode, 2s);
        });
        wait(
            [&] {
                observe();
                return priming.wait_for(0ms) == std::future_status::ready;
            },
            "Processed continuation priming did not finish");
        require(priming.get() && candidate->primedForContinuation(parked),
                prefix + ": finite candidate primes exact nominal cursor and mode off callback");
        std::optional<LiveSession::SourceReplacementResult> completion;
        for (unsigned bad = 0; bad < 3; ++bad) {
            require(session.requestSourceContinuation(0, candidate, bad == 0 ? 1 : 0,
                                                      bad == 1 ? revision - 1 : revision, parked, 2 + bad,
                                                      bad == 2 ? rangeId + 1 : rangeId) &&
                        !candidate,
                    prefix + ": stale identity is published once to actual callback");
            wait(
                [&] {
                    observe();
                    completion = session.takeSourceReplacementResult();
                    return bool(completion);
                },
                "Processed stale-ticket completion timed out");
            require(!completion->completion.installed && completion->completion.kind == Kind::Continuation &&
                        completion->retiredPlayback.get() == candidateIdentity &&
                        state.sourcePosition[0] == parked && state.transportRevision[0] == revision &&
                        state.residentHold[0].active && controlsMatch() && !producer->exited,
                    prefix + ": stale ticket retains the live hold and exact candidate owner");
            candidate = std::move(completion->retiredPlayback);
            completion.reset();
            require(candidate->primedForContinuation(parked),
                    prefix + ": rejected candidate still has its unused prime");
            ++staleRejected;
        }
        const auto beforeOutput = state.outputFrame;
        RenderCore::Command gain{RenderCore::Command::Type::StemGain, 0};
        gain.id = mixId;
        gain.stem = 0;
        gain.gain = .375F;
        require(session.submit(gain), prefix + ": current stem target precedes the handoff in FIFO");
        targets[0] = gain.gain;
        require(session.requestSourceContinuation(0, candidate, 0, revision, parked, generation, rangeId) &&
                    !candidate,
                prefix + ": one current processed range continuation is published");
        wait(
            [&] {
                observe();
                return firstInstalled.has_value();
            },
            "Processed OUT handoff did not install");
        require(session.sourceReplacementPending() && !producer->exited && session.recorderAttached(),
                prefix + ": old owner survives uncollected callback END");
        wait(
            [&] {
                observe();
                completion = session.takeSourceReplacementResult();
                return bool(completion);
            },
            "Processed handoff ACK timed out");
        ackOutput = completion->completion.outputFrame;
        require(completion->completion.installed && completion->completion.kind == Kind::Continuation &&
                    completion->completion.generation == generation &&
                    completion->retiredPlayback.get() == oldIdentity &&
                    completion->completion.retired.sourceFrame == std::uint64_t(parked) &&
                    completion->completion.retired.readFailed && ackOutput == firstInstalled->outputFrame &&
                    ackOutput > beforeOutput,
                prefix + ": callback ACK returns the exact failed owner after final use");
        const double nominalSuffix = (firstInstalled->sourcePosition[0] - parked) / rate;
        require(std::isfinite(nominalSuffix) && nominalSuffix >= -1e-6 && nominalSuffix <= 256. + 1e-6,
                prefix + ": processed finite suffix fits one callback");
        suffix = std::uint64_t(std::llround(std::max(0., nominalSuffix)));
        require(std::abs(nominalSuffix - double(suffix)) < 1e-6 && suffix <= 256 && ackOutput >= suffix,
                prefix + ": consumed nominal clock identifies an integer output suffix");
        swapOutput = ackOutput - suffix;
        require(swapOutput > holdEntryOutput, prefix + ": old hold output precedes takeover");
        require(completion->completion.retired.starvedFrames >= baselineStarved &&
                    firstInstalled->starvedFrames[0] == completion->completion.retired.starvedFrames &&
                    !firstInstalled->buffering[0],
                prefix + ": primed suffix adds no missing frames to the retained old-owner counter");
        holdStarved = completion->completion.retired.starvedFrames - baselineStarved;
        require(holdStarved <= swapOutput - holdEntryOutput,
                prefix + ": missing held samples stay within the observed output interval");
        // Functional coverage may run slower than the private graph clock.
        // Only consumed resident samples advance its cursor; output silence
        // remains reported and the normal execution gate still rejects it.
        // A warmed 8,193-frame fixture has 7,729 output samples at +6%
        // and 8,716 at -6%. The cached period repeats that integer count.
        const auto delivered = swapOutput - holdEntryOutput - holdStarved;
        const std::uint64_t period = percent > 0 ? 7729 : 8716;
        require(delivered >= period && delivered % period == 0,
                prefix + ": takeover consumes exactly through a processed OUT sample, never an extra wrapped prefix");
        require(firstInstalled->transportRevision[0] == revision + 1 &&
                    firstInstalled->lastCommandId == mixId && firstInstalled->stemGain[0] == targets &&
                    !firstInstalled->residentHold[0].supported &&
                    firstInstalled->sourceReadErrorObserved[0] && !firstInstalled->sourceReadError[0],
                prefix + ": installed callback retains current role targets and original failure evidence");
        const auto progressed = state;
        wait(
            [&] {
                observe();
                return state.outputFrame >= progressed.outputFrame + 1024 && state.sourcePosition[0] > parked;
            },
            "Processed finite source did not advance");
        require(state.starvedFrames[0] >= progressed.starvedFrames[0] &&
                    state.starvedFrames[0] - progressed.starvedFrames[0] <= state.outputFrame - progressed.outputFrame,
                prefix + ": finite-source missing frames stay within their own output interval");
        const auto progressedFrames = state.outputFrame - progressed.outputFrame -
            (state.starvedFrames[0] - progressed.starvedFrames[0]);
        require(std::abs((state.sourcePosition[0] - progressed.sourcePosition[0]) -
                         double(progressedFrames) * rate) < 1e-6 &&
                    state.sourceGeneration[0] == generation && state.transportRevision[0] == revision + 1 &&
                    controlsMatch() && (!executionDeadlineGate || state.starvedFrames[0] == baselineStarved) &&
                    !state.starvedFrames[1] &&
                    !state.invalidBuffers && state.rejected == expectedRejected && state.sourceReadErrorObserved[0] &&
                    !state.sourceReadError[0] && !recorder->failed() && !recorder->overflowCount(),
                prefix +
                    ": processed and peer clocks, exact controls, role exclusions and recording stay intact");
        auto oldRef = completion->retiredPlayback->sourceRef();
        require(!oldRef.residentHoldState(oldRef.context).active &&
                    completion->retiredPlayback->errorCode() == EIO,
                prefix + ": retired owner has no resident borrow and retains its own failure");
        auto retirement =
            std::async(std::launch::async,
                       [retired = std::move(completion->retiredPlayback)]() mutable { retired.reset(); });
        completion.reset();
        retirement.get();
        retiredAfterAck = true;
        require(producer->exited == 1,
                prefix + ": off-thread retirement joins the original producer only after ACK");
        master.validateSamples(false);
        auto stopped = session.stopAndTakePlaybacks();
        state = session.stoppedState();
        require(!stopped.replacement && stopped.active[0].get() == candidateIdentity &&
                    stopped.active[1].get() == peerIdentity && !session.sourceReplacementPending() &&
                    !session.recorderAttached() && !session.recorderChangePending(),
                prefix + ": quiescence returns exact active owners and detaches recorder");
        ownersReturned = true;
        recorded = recorder->acceptedFrames();
        auto cleanup =
            std::async(std::launch::async, [stopped = std::move(stopped)]() mutable { stopped.active = {}; });
        cleanup.get();
        session.stop();
        recorder->stop();
        written = recorder->writtenFrames();
        require(recorded && written == recorded && !recorder->failed() && !recorder->overflowCount(),
                prefix + ": complete master recording drains");
        verifyRecording(path, recorded);
        require(!master.wrong() &&
                    (!executionDeadlineGate || master.continuousAfterSignal()),
                prefix + ": exact peer receiver remains strict");
        if (executionDeadlineGate)
            require(!state.deadlineMisses, prefix + ": no callback deadline misses");
        save(true);
    } catch (const std::exception& error) {
        save(false, error.what());
        failureDiagnostic(session, prefix.c_str(), error.what());
        saveFailedRecordingOperands(session, *recorder, path,
                                    diagnosticDirectory / (prefix + "-failed-recording.json"));
        throw;
    }
}

void runLiveOwnerDetach(const std::filesystem::path& directory, bool awaitInstalled)
{
    const std::string label = awaitInstalled ? "live-owner-installed" : "live-owner-immediate";
    constexpr std::uint64_t frames = 48000 * 30;
    constexpr std::array<float, 4> initialStemTargets{.125F, .25F, .5F, 1.F};
    auto oldProducer = std::make_shared<LiveOwnerProducer>();
    auto nextProducer = std::make_shared<LiveOwnerProducer>();
    Sink master("conflux-routing-check-" + label + "-master", 2);
    const auto routing = RoutingConfig{pair(discover(2), master.name(), 0), {}};
    LiveSession::PlaybackSources owners{};
    owners[0] = liveOwnerFixture(awaitInstalled ? 601 : 603, frames, oldProducer);
    owners[1] = primedSyntheticSource(frames, masterValue[0], masterValue[1]);
    const auto* oldIdentity = owners[0].get();
    const auto* peerIdentity = owners[1].get();
    const auto recordingPath = directory / (label + ".wav");
    auto recorder = std::make_unique<StereoRecorder>(recordingPath);
    LiveSession::InitialState initial;
    initial.playing = {true, true}; initial.deckGain = {0.F, 1.F};
    initial.stemGain[0] = initialStemTargets;
    LiveSession session(std::move(owners), initial);
    LiveSession::State state{};
    bool returned = false, installed = false;
    bool rebuiltOnce = false;
    std::uint64_t rebuiltFrames = 0;
    std::array<std::uint64_t, 2> rebuildCursor{}, rebuiltCursor{};
    std::uint64_t recorded = 0, written = 0, wrong = 0;
    std::array<std::uint64_t, 2> zeros{};
    // Instrumented functional runs check reserve/ownership, not setup latency.
    const auto candidatePrimeBudget = executionDeadlineGate ? 2s : 10s;
    bool candidatePrimeAttempted = false, candidatePrimeReady = false;
    std::int64_t candidatePrimeMs = 0;
    int candidatePrimeErrorCode = 0;
    std::string candidatePrimeError;
    std::array<unsigned, 2> primeProducerStarts{}, primeProducerExits{};
    auto save = [&](bool passed, std::string_view error = {}) {
        master.saveOperands(diagnosticDirectory / (label + "-receiver.json"));
        std::ofstream output(diagnosticDirectory / (label + ".json"));
        output << "{\"passed\":" << (passed ? "true" : "false") << ",\"error\":" << json(error)
               << ",\"scope\":\"Private virtual graph with generated live bank and exact audible PCM peer; no service child, model, physical audio or integrated delivery qualification\""
               << ",\"await_installed_before_detach\":" << (awaitInstalled ? "true" : "false")
               << ",\"ownership_returned\":" << (returned ? "true" : "false")
               << ",\"completion_installed\":" << (returned ? (installed ? "true" : "false") : "null")
               << ",\"immediate_detach_branch\":" << (awaitInstalled ? "null" : returned ? json(installed ? "installed" : "uninstalled") : "null")
               << ",\"active_recovery_reserve_gating\":false,\"prime_reserve_frames\":" << PreparedPlayback::liveReserveFrames
               << ",\"candidate_prime_budget_ms\":" << std::chrono::duration_cast<std::chrono::milliseconds>(candidatePrimeBudget).count()
               << ",\"candidate_prime_attempted\":" << (candidatePrimeAttempted ? "true" : "false")
               << ",\"candidate_prime_ready\":" << (candidatePrimeReady ? "true" : "false")
               << ",\"candidate_prime_elapsed_ms\":" << candidatePrimeMs
               << ",\"candidate_prime_error_code\":" << candidatePrimeErrorCode
               << ",\"candidate_prime_error\":" << json(candidatePrimeError)
               << ",\"producer_starts_at_prime_result\":[" << primeProducerStarts[0] << ',' << primeProducerStarts[1] << ']'
               << ",\"producer_exits_at_prime_result\":[" << primeProducerExits[0] << ',' << primeProducerExits[1] << ']'
               << ",\"output_frames\":" << state.outputFrame << ",\"callbacks\":" << state.callbacks
               << ",\"source_generation\":" << state.sourceGeneration[0]
               << ",\"recorded_frames\":" << recorded << ",\"written_frames\":" << written
               << ",\"wrong_nonzero_sink_samples_before_detach\":" << wrong
               << ",\"zero_samples_before_detach\":[" << zeros[0] << ',' << zeros[1] << ']'
               << ",\"virtual_sink_zero_gate\":" << (executionDeadlineGate ? "true" : "false")
               << ",\"execution_deadline_gate\":" << (executionDeadlineGate ? "true" : "false")
               << ",\"execution_deadline_misses\":" << state.deadlineMisses
               << ",\"rebuilt_rendered_owner\":" << (rebuiltOnce ? "true" : "false")
               << ",\"rebuild_startup_gap_excluded\":" << (rebuiltOnce ? "true" : "false")
               << ",\"rebuild_initial_cursor\":[" << rebuildCursor[0] << ',' << rebuildCursor[1] << ']'
               << ",\"rebuild_output_frames\":" << rebuiltFrames
               << ",\"rebuild_final_cursor\":[" << rebuiltCursor[0] << ',' << rebuiltCursor[1] << ']'
               << ",\"producer_starts\":[" << oldProducer->started.load() << ',' << nextProducer->started.load()
               << "],\"producer_exits\":[" << oldProducer->exited.load() << ',' << nextProducer->exited.load() << "]}\n";
    };
    try {
        std::string error;
        require(session.start(error, routing), label + ": live-bank session connects only to private master");
        const auto warmed = awaitSteadySamples(session);
        require(warmed >= startupWarmupFrames, label + ": startup transition excluded before exact checks");
        master.validateSamples(true);
        require(session.requestRecorder(recorder.get()), label + ": exact master writer attaches after warmup");
        auto observe = [&] {
            const auto error = session.error();
            if (!error.empty()) throw std::runtime_error(error);
            while (session.pollState(state)) {}
            if (master.wrong()) throw std::runtime_error("Live owner detach changed nonzero audible peer samples");
        };
        wait([&] {
            observe();
            return !session.recorderChangePending() && session.recorderAttached() &&
                   recorder->acceptedFrames() >= 2048 && master.received(0) >= 2048 && master.received(1) >= 2048;
        }, "Live-owner peer/recording did not reach steady playback");
        const auto oldStemTargets = state.stemGain[0];
        const auto oldCueFrame = state.cueFrame[0];
        auto candidate = liveOwnerFixture(awaitInstalled ? 602 : 604, frames, nextProducer);
        candidatePrimeAttempted = true;
        const auto primeStart = std::chrono::steady_clock::now();
        candidatePrimeReady = candidate->prime(0, candidatePrimeBudget);
        candidatePrimeMs = std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::steady_clock::now() - primeStart).count();
        candidatePrimeErrorCode = candidate->errorCode();
        candidatePrimeError = candidate->error();
        primeProducerStarts = {oldProducer->started.load(), nextProducer->started.load()};
        primeProducerExits = {oldProducer->exited.load(), nextProducer->exited.load()};
        require(candidatePrimeReady, label + ": generated candidate primes its exact reserve (elapsed_ms=" +
                std::to_string(candidatePrimeMs) + ", error=" + candidatePrimeError + ")");
        const auto* nextIdentity = candidate.get();
        require(session.requestSourceReplacement(0, candidate, 1) && !candidate,
                label + ": one pending whole live owner transfers to the session");
        if (awaitInstalled) {
            wait([&] { observe(); return state.sourceGeneration[0] == 1 && session.sourceReplacementPending(); },
                 "Installed live candidate did not remain pending control collection");
        }
        // Deliberately do not collect completion. Immediate detach may race
        // installation; both branches must preserve all three exact owners.
        master.validateSamples(false); // Expected output stop is outside the receiver gate.
        wrong = master.wrong(); zeros = {master.zerosAfterSignal(0), master.zerosAfterSignal(1)};
        require(!wrong && (!executionDeadlineGate || master.continuousAfterSignal()),
                label + ": steady receiver samples exact and delivery gate follows execution mode");
        auto stopped = session.stopAndTakePlaybacks();
        returned = true;
        state = session.stoppedState();
        require(stopped.replacement.has_value(), label + ": detached pending request retains its completion");
        installed = stopped.replacement->completion.installed;
        require((!awaitInstalled || installed) && stopped.replacement->completion.deck == 0 &&
                stopped.replacement->completion.generation == 1 && stopped.active[1].get() == peerIdentity &&
                stopped.active[0].get() == (installed ? nextIdentity : oldIdentity) &&
                stopped.replacement->retiredPlayback.get() == (installed ? oldIdentity : nextIdentity),
                label + ": installed/uninstalled branch returns each exact whole owner once");
        require(oldProducer->started == 1 && nextProducer->started == 1 && !oldProducer->exited && !nextProducer->exited,
                label + ": callback quiescence and ownership return do not stop either producer");
        require(state.callbacks && state.sourceFrame[1] == state.outputFrame &&
                state.sourceGeneration[0] == (installed ? 1U : 0U) &&
                !state.invalidBuffers && !state.rejected && !state.sourceReadError[0] && !state.sourceReadError[1] &&
                !state.sourceReadErrorObserved[0] && !state.sourceReadErrorObserved[1] &&
                !state.starvedFrames[0] && !state.starvedFrames[1] && !session.recorderAttached() &&
                !session.recorderChangePending() && !session.sourceReplacementPending() &&
                !session.takeSourceReplacementResult() && !session.requestRecorder(nullptr),
                label + ": active callbacks end with exact peer clock, strict source health and no pending tap/owner");
        if (executionDeadlineGate) require(!state.deadlineMisses, label + ": no execution deadline miss");
        recorded = recorder->acceptedFrames();
        LiveSession::StoppedPlaybacks rebuiltOwners;
        if (awaitInstalled) {
            require(stopped.replacement->completion.retired.sourceFrame > 0 &&
                    !stopped.replacement->retiredPlayback->configureStemRamps(0) && oldStemTargets == initialStemTargets,
                    label + ": retired bank actually rendered and retains the existing configureRamps guard");
            LiveSession::PlaybackSources continuing{};
            continuing[0] = std::move(stopped.replacement->retiredPlayback);
            continuing[1] = std::move(stopped.active[1]);
            rebuildCursor = {stopped.replacement->completion.retired.sourceFrame, state.sourceFrame[1]};
            LiveSession::InitialState resume;
            resume.sourceFrame = rebuildCursor;
            resume.cueFrame = {oldCueFrame, state.cueFrame[1]};
            resume.playing = {true, true}; resume.deckGain = {0.F, 1.F};
            resume.stemGain[0] = oldStemTargets; // Normal peer's row remains default1.
            LiveSession rebuilt(std::move(continuing), resume);
            require(rebuilt.stoppedState().sourceFrame == rebuildCursor &&
                    rebuilt.stoppedState().stemGain[0] == oldStemTargets &&
                    oldProducer->started == 1 && nextProducer->started == 1 && !oldProducer->exited && !nextProducer->exited,
                    label + ": new session restores exact cursor/targets without recreating either producer");
            require(rebuilt.start(error, routing), label + ": rebuilt whole owner reconnects on the same private route");
            awaitSteadySamples(rebuilt);
            master.validateSamples(true);
            const std::array resumeReceived{master.received(0), master.received(1)};
            // The same writer stays alive. Deliberate rebuild gap and initial
            // transition are omitted; all actually recorded steady frames stay exact.
            const auto beforeResumeRecording = recorder->acceptedFrames();
            require(rebuilt.requestRecorder(recorder.get()), label + ": same writer reattaches after rebuild startup");
            LiveSession::State resumed{};
            wait([&] {
                const auto failure = rebuilt.error();
                if (!failure.empty()) throw std::runtime_error(failure);
                while (rebuilt.pollState(resumed)) {}
                if (master.wrong()) throw std::runtime_error("Rebuilt live owner changed exact nonzero peer samples");
                return !rebuilt.recorderChangePending() && rebuilt.recorderAttached() &&
                    recorder->acceptedFrames() >= beforeResumeRecording + 2048 &&
                    master.received(0) >= resumeReceived[0] + 1024 && master.received(1) >= resumeReceived[1] + 1024;
            }, "Rebuilt owner and retained writer did not resume steady frames");
            master.validateSamples(false);
            wrong = master.wrong(); zeros = {master.zerosAfterSignal(0), master.zerosAfterSignal(1)};
            require(!wrong && (!executionDeadlineGate || master.continuousAfterSignal()),
                    label + ": rebuilt steady receiver windows preserve exact values and the selected delivery gate");
            rebuiltOwners = rebuilt.stopAndTakePlaybacks();
            resumed = rebuilt.stoppedState();
            require(rebuiltOwners.active[0].get() == oldIdentity && rebuiltOwners.active[1].get() == peerIdentity &&
                    !rebuiltOwners.replacement && resumed.sourceFrame[0] == rebuildCursor[0] + resumed.outputFrame &&
                    resumed.sourceFrame[1] == rebuildCursor[1] + resumed.outputFrame && resumed.stemGain[0] == oldStemTargets &&
                    resumed.stemBank[0] && !resumed.invalidBuffers && !resumed.rejected &&
                    !resumed.sourceReadError[0] && !resumed.sourceReadError[1] &&
                    !resumed.sourceReadErrorObserved[0] && !resumed.sourceReadErrorObserved[1] &&
                    !resumed.starvedFrames[0] && !resumed.starvedFrames[1],
                    label + ": reused rendered bank continues exact captured source offsets and targets with strict health");
            if (executionDeadlineGate) require(!resumed.deadlineMisses, label + ": rebuilt session has no execution deadline miss");
            rebuiltFrames = resumed.outputFrame; rebuiltCursor = resumed.sourceFrame; rebuiltOnce = true;
            require(oldProducer->started == 1 && nextProducer->started == 1 && !oldProducer->exited && !nextProducer->exited,
                    label + ": rendered-owner reuse preserves original producer lifetime until retirement");
            recorded = recorder->acceptedFrames();
            rebuilt.stop();
            std::this_thread::sleep_for(40ms);
            LiveSession::State unexpected;
            require(!rebuilt.pollState(unexpected) && recorder->acceptedFrames() == recorded &&
                    !rebuilt.recorderAttached() && rebuilt.stoppedState().callbacks == resumed.callbacks,
                    label + ": rebuilt detached session publishes no later snapshots or writer pushes");
        }
        auto retirement = std::async(std::launch::async,
            [stopped = std::move(stopped), rebuilt = std::move(rebuiltOwners)]() mutable {
            stopped.active = {};
            stopped.replacement.reset();
            rebuilt.active = {};
            rebuilt.replacement.reset();
        });
        retirement.get();
        require(oldProducer->exited == 1 && nextProducer->exited == 1,
                label + ": worker retirement joins both whole live producers");
        session.stop();
        std::this_thread::sleep_for(40ms);
        LiveSession::State unexpected;
        require(session.stoppedState().outputFrame == state.outputFrame && session.stoppedState().callbacks == state.callbacks &&
                recorder->acceptedFrames() == recorded && !session.recorderAttached() && !session.pollState(unexpected),
                label + ": returned ownership and detached-session destruction cannot produce later callbacks/writer pushes");
        recorder->stop(); written = recorder->writtenFrames();
        require(recorded && written == recorded && !recorder->failed() && !recorder->overflowCount(),
                label + ": strict writer drains after callback quiescence without skipped frames");
        verifyRecording(recordingPath, recorded); // Every frame remains the exact audible peer.
        save(true);
    } catch (const std::exception& error) {
        save(false, error.what());
        failureDiagnostic(session, label.c_str(), error.what());
        saveFailedRecordingOperands(session, *recorder, recordingPath,
            diagnosticDirectory / (label + "-failed-recording.json"));
        throw;
    }
}

void validatePrivateEnvironment(const std::filesystem::path& runtime)
{
    const auto env = [](const char* name) { const auto* value = std::getenv(name); return value ? std::string(value) : std::string{}; };
    const auto remote = env("PIPEWIRE_REMOTE");
    require(env("CONFLUX_PRIVATE_ROUTING_CHECK") == "1" && runtime.is_absolute() &&
            env("XDG_RUNTIME_DIR") == runtime.string() && env("PIPEWIRE_RUNTIME_DIR") == runtime.string() &&
            remote.starts_with("conflux-private-routing-"), "Explicit private runtime environment validated");
    struct stat info{};
    require(::lstat(runtime.c_str(), &info) == 0 && S_ISDIR(info.st_mode) && info.st_uid == ::getuid() &&
            (info.st_mode & 0777) == 0700, "Private runtime is owned and mode 0700");
    const auto socket = runtime / remote;
    require(::lstat(socket.c_str(), &info) == 0 && S_ISSOCK(info.st_mode) && info.st_uid == ::getuid(),
            "Explicit private daemon socket exists and is owned by this user");
}
enum class RouteReporting { Enumerated, ActiveOnly, Conflicting };

class TestRouteDevice {
public:
    explicit TestRouteDevice(RouteReporting reporting) : reporting_(reporting)
    {
        if (reporting == RouteReporting::ActiveOnly) {
            info_.params = params_ + 1;
            info_.n_params = 1;
        }
        try {
            start();
        } catch (...) {
            stop();
            throw;
        }
    }

    ~TestRouteDevice() { stop(); }

    static constexpr std::int32_t profile = 5;

    std::uint32_t id() const
    {
        pw_thread_loop_lock(loop_);
        const auto value = pw_proxy_get_bound_id(proxy_);
        pw_thread_loop_unlock(loop_);
        return value;
    }

    void set(bool first, bool second, std::int32_t selected)
    {
        pw_thread_loop_lock(loop_);
        available_[0] = first;
        available_[1] = second;
        selected_ = selected;
        for (auto& param : params_) param.flags ^= SPA_PARAM_INFO_SERIAL;
        spa_device_emit_info(&listeners_, &info_);
        pw_thread_loop_unlock(loop_);
    }

private:
    void start()
    {
        spa_hook_list_init(&listeners_);
        spa_.iface = SPA_INTERFACE_INIT(SPA_TYPE_INTERFACE_Device, SPA_VERSION_DEVICE, &methods(), this);
        loop_ = pw_thread_loop_new("private-route-notifications", nullptr);
        require(loop_ != nullptr, "Fake device loop created");
        context_ = pw_context_new(pw_thread_loop_get_loop(loop_), nullptr, 0);
        require(context_ != nullptr, "Fake device context created");
        core_ = pw_context_connect(context_, nullptr, 0);
        require(core_ != nullptr, "Fake device connected to the private core");
        auto* properties = pw_properties_new(PW_KEY_DEVICE_NAME, "conflux-route-notification-fixture",
            PW_KEY_DEVICE_DESCRIPTION, "Generated cue route device", PW_KEY_MEDIA_CLASS, "Audio/Device", nullptr);
        require(properties != nullptr, "Fake device properties allocated");
        proxy_ = pw_core_export(core_, SPA_TYPE_INTERFACE_Device, &properties->dict, &spa_, 0);
        pw_properties_free(properties);
        require(proxy_ != nullptr, "Fake SPA device exported");
        require(pw_thread_loop_start(loop_) == 0, "Fake device loop started");
        started_ = true;
        wait([&] { return id() != SPA_ID_INVALID; }, "Fake device global ID did not arrive");
    }

    void stop() noexcept
    {
        if (!loop_) return;
        if (started_) pw_thread_loop_lock(loop_);
        if (proxy_) pw_proxy_destroy(proxy_);
        if (core_) pw_core_disconnect(core_);
        if (context_) pw_context_destroy(context_);
        if (started_) {
            pw_thread_loop_unlock(loop_);
            pw_thread_loop_stop(loop_);
        }
        pw_thread_loop_destroy(loop_);
    }

    inline static const spa_dict_item properties_[] = {
        {PW_KEY_DEVICE_NAME, "conflux-route-notification-fixture"},
        {PW_KEY_DEVICE_DESCRIPTION, "Generated cue route device"},
        {PW_KEY_MEDIA_CLASS, "Audio/Device"}
    };
    const spa_dict dictionary_{SPA_DICT_INIT_ARRAY(properties_)};
    spa_param_info params_[2] = {
        SPA_PARAM_INFO(SPA_PARAM_EnumRoute, SPA_PARAM_INFO_READ),
        SPA_PARAM_INFO(SPA_PARAM_Route, SPA_PARAM_INFO_READ)
    };
    spa_device_info info_{.version=SPA_VERSION_DEVICE_INFO,
        .change_mask=SPA_DEVICE_CHANGE_MASK_PROPS|SPA_DEVICE_CHANGE_MASK_PARAMS,
        .flags=0, .props=&dictionary_, .params=params_, .n_params=2};
    RouteReporting reporting_;
    bool available_[2]{true,true};
    std::int32_t selected_ = 0;
    spa_hook_list listeners_{};
    spa_device spa_{};
    pw_thread_loop* loop_ = nullptr;
    pw_context* context_ = nullptr;
    pw_core* core_ = nullptr;
    pw_proxy* proxy_ = nullptr;
    bool started_ = false;

    static int listen(void* data, spa_hook* listener, const spa_device_events* events, void* object)
    {
        auto& self = *static_cast<TestRouteDevice*>(data);
        spa_hook_list original;
        spa_hook_list_isolate(&self.listeners_, &original, listener, events, object);
        spa_device_emit_info(&self.listeners_, &self.info_);
        spa_hook_list_join(&self.listeners_, &original);
        return 0;
    }

    static int sync(void* data, int sequence)
    {
        auto& self = *static_cast<TestRouteDevice*>(data);
        spa_device_emit_result(&self.listeners_, sequence, 0, 0, nullptr);
        return 0;
    }

    static int enumerate(void* data, int sequence, std::uint32_t id, std::uint32_t index,
                         std::uint32_t limit, const spa_pod* filter)
    {
        auto& self = *static_cast<TestRouteDevice*>(data);
        if (id != SPA_PARAM_Route && (id != SPA_PARAM_EnumRoute || self.info_.n_params == 1)) return -ENOENT;
        const auto routes = id == SPA_PARAM_Route ? 1u : 2u;
        for (std::uint32_t count=0; index<routes && count<limit; ++index) {
            const auto route = id == SPA_PARAM_Route ? self.selected_ : static_cast<std::int32_t>(index);
            std::array<std::uint8_t,384> wire{}, filtered{};
            spa_pod_builder builder = SPA_POD_BUILDER_INIT(wire.data(), wire.size());
            // A listed route can disagree with the current route snapshot.
            const bool invertListed = id == SPA_PARAM_EnumRoute &&
                self.reporting_ == RouteReporting::Conflicting && route == self.selected_;
            const bool available = self.available_[route] != invertListed;
            const auto availability = id == SPA_PARAM_Route && self.reporting_ == RouteReporting::Enumerated
                ? SPA_PARAM_AVAILABILITY_unknown
                : available ? SPA_PARAM_AVAILABILITY_yes : SPA_PARAM_AVAILABILITY_no;
            const auto* object = static_cast<spa_pod*>(spa_pod_builder_add_object(&builder,
                SPA_TYPE_OBJECT_ParamRoute, id,
                SPA_PARAM_ROUTE_index, SPA_POD_Int(route),
                SPA_PARAM_ROUTE_direction, SPA_POD_Id(SPA_DIRECTION_OUTPUT),
                SPA_PARAM_ROUTE_device, SPA_POD_Int(profile),
                SPA_PARAM_ROUTE_available, SPA_POD_Id(availability)));
            spa_pod_builder result = SPA_POD_BUILDER_INIT(filtered.data(), filtered.size());
            spa_pod* param = nullptr;
            if (!object || spa_pod_filter(&result, &param, object, filter)<0) continue;
            spa_result_device_params reply{id,index,index+1,param};
            spa_device_emit_result(&self.listeners_, sequence, 0, SPA_RESULT_TYPE_DEVICE_PARAMS, &reply);
            ++count;
        }
        return 0;
    }

    static const spa_device_methods& methods()
    {
        static const spa_device_methods implementation{
            .version=SPA_VERSION_DEVICE_METHODS, .add_listener=listen, .sync=sync, .enum_params=enumerate,
            .set_param=nullptr};
        return implementation;
    }
};

int unavailableChannels(const RoutingSnapshot& status, const std::string& name)
{
    return std::count_if(status.playbackPorts.begin(), status.playbackPorts.end(), [&](const auto& port) {
        return port.nodeName==name && port.unavailable;
    });
}

void runAvailabilityChange(const std::filesystem::path& directory, RouteReporting reporting)
{
    TestRouteDevice device(reporting);
    Sink master("conflux-routing-check-route-events-master",2);
    Sink cue("conflux-routing-check-route-events-cue",2,true,device.id(),TestRouteDevice::profile);
    device.set(true, false, 1);
    // Port announcements can precede the device's route parameters. Keep
    // one observer so a fresh, empty route table cannot look like restoration.
    LiveSession discovery;
    std::string error;
    require(discovery.startDiscovery(error), "Inactive private discovery session connects");
    RoutingSnapshot snapshot;
    const auto awaitCue = [&](int unavailable) {
        wait([&] {
            const auto failure = discovery.error();
            if (!failure.empty()) throw std::runtime_error(failure);
            snapshot = discovery.routingSnapshot();
            return snapshot.playbackPorts.size() == 4 &&
                unavailableChannels(snapshot, cue.name()) == unavailable;
        }, unavailable ? "Discovery missed cue unavailability" : "Discovery missed restored cue availability");
        return pair(snapshot, cue.name(), 0);
    };
    const auto hidden = awaitCue(2);
    require(hidden.left.unavailable && hidden.right.unavailable,
        "Discovery honors the selected cue route's unavailable status");
    device.set(true, true, 0);
    const auto restored = awaitCue(0);
    discovery.stop();
    require(conflux::audio::samePortIdentity(hidden.left, restored.left) &&
            conflux::audio::samePortIdentity(hidden.right, restored.right),
        "Discovery retains both cue port identities through restoration");
    require(!restored.left.unavailable && !restored.right.unavailable,
        reporting == RouteReporting::Conflicting
            ? "Discovery honors available active cue despite an unavailable listed route"
            : "Discovery observes the restored cue availability");
    auto routing=RoutingConfig{pair(snapshot,master.name(),0),restored};
    std::vector<float> a(48000*20*2), b(a.size());
    for (std::size_t i=0; i<a.size(); i+=2) {
        a[i]=.125F; a[i+1]=-.25F; b[i]=.0625F; b[i+1]=.03125F;
    }
    LiveSession::InitialState state;
    state.playing={true,true}; state.deckGain={.5F,.25F}; state.masterGain=.5F;
    state.cueSelected={false,true}; state.cueGain=.75F;
    const auto file = directory / (reporting == RouteReporting::Enumerated ? "route-notifications.wav" :
        reporting == RouteReporting::ActiveOnly ? "active-route-notifications.wav" : "conflicting-route-notifications.wav");
    StereoRecorder recorder(file);
    LiveSession session(a,b,state);
    require(session.start(error,routing), "Selected master and cue connected to generated sinks: "+error);
    awaitSteadySamples(session);
    master.validateSamples(true);
    cue.validateSamples(true);
    wait([&] { return session.routingSnapshot().cueReady &&
              master.received(0)>=2048 && master.received(1)>=2048 && cue.received(0)>=2048 && cue.received(1)>=2048; },
         "Both selected pairs did not start passing samples");
    require(session.requestRecorder(&recorder), "Recorder attachment accepted");
    wait([&] { return session.recorderAttached() && recorder.acceptedFrames()>=4096; }, "Recorder did not settle");
    device.set(false,true,1);
    std::this_thread::sleep_for(150ms);
    require(unavailableChannels(session.routingSnapshot(), cue.name()) == 0 && session.routingSnapshot().cueReady,
        "Changing the active parameter to another available route keeps cue active");
    const auto before=recorder.acceptedFrames();
    const std::array beforeMaster{master.received(0), master.received(1)};
    device.set(true,false,1);
    try {
        wait([&] { return unavailableChannels(session.routingSnapshot(), cue.name()) == 2; },
            "The server did not publish unavailability without changing sink identities");
    } catch (const std::exception& failure) {
        failureDiagnostic(session,"device-availability",failure.what());
        throw;
    }
    std::this_thread::sleep_for(250ms);
    auto unavailable = session.routingSnapshot();
    require(unavailable.masterReady && session.error().empty(), "Cue-only parameter change leaves master healthy");
    const auto currentPair=pair(unavailable,cue.name(),0);
    for (const auto& pair : {std::pair{currentPair.left,routing.cue->left},
                            std::pair{currentPair.right,routing.cue->right}}) {
        require(conflux::audio::samePortIdentity(pair.first,pair.second), "Cue port keeps its exact global ID and serial");
    }
    require(recorder.acceptedFrames() > before + 4096 && master.received(0) > beforeMaster[0] + 4096 &&
            master.received(1) > beforeMaster[1] + 4096 && master.wrong() == 0,
        "Master and recorder keep receiving samples during cue route loss");
    require(!unavailable.cueReady && unavailable.cueStatus == CueRouteStatus::MissingEndpoint,
        "A device availability change without port removal mutes both cue links");
    const std::array silenceAt{cue.received(0), cue.received(1)};
    std::this_thread::sleep_for(100ms);
    require(cue.received(0) == silenceAt[0] && cue.received(1) == silenceAt[1] && cue.wrong() == 0,
        "Neither cue channel publishes sound while the selected route is unavailable");
    device.set(true,true,1);
    wait([&]{ return unavailableChannels(session.routingSnapshot(), cue.name()) == 0; }, "The restored route was not observed");
    require(!session.routingSnapshot().cueReady, "Route restoration leaves cue muted until explicit selection");
    cue.validateSamples(false);
    require(cue.received(0) == silenceAt[0] && cue.received(1) == silenceAt[1],
        "Restoring availability alone keeps both cue channels silent until reselection");
    require(session.reconfigureCue(routing), "Explicit reselection accepted after availability returns");
    wait([&] { return session.routingSnapshot().cueReady; }, "Reselection did not publish cue readiness");
    std::this_thread::sleep_for(60ms);
    // The same receiver observed the intentional mute. Snapshot its counters
    // while disarmed so that only gaps in the restored stream count here.
    const std::array zerosBefore{cue.zerosAfterSignal(0), cue.zerosAfterSignal(1)};
    const std::array unreadableBefore{cue.unreadableAfterSignal(0), cue.unreadableAfterSignal(1)};
    const auto breaksBefore = cue.clockBreaks();
    const std::array masterAtRestore{master.received(0), master.received(1)};
    cue.validateSamples(true);
    wait([&] {
        return cue.received(0) > silenceAt[0] + 4096 && cue.received(1) > silenceAt[1] + 4096 &&
               master.received(0) > masterAtRestore[0] + 4096 && master.received(1) > masterAtRestore[1] + 4096;
    }, "Expected fresh stereo master and cue PCM after reselection");
    cue.validateSamples(false);
    master.validateSamples(false);
    master.saveOperands(diagnosticDirectory / (file.stem().string() + "-master-receiver.json"));
    cue.saveOperands(diagnosticDirectory / (file.stem().string() + "-cue-receiver.json"));
    require(cue.wrong()==0 && master.wrong()==0, "Restored cue and continuing master nonzero samples are exact");
    require(!executionDeadlineGate || master.continuousAfterSignal(),
        "Master receiver remains continuous through cue loss and reselection");
    const auto breaks = cue.clockBreaks() - breaksBefore;
    require(!executionDeadlineGate || !breaks, "Restored cue receiver clock breaks " + std::to_string(breaks));
    for (std::size_t channel = 0; channel < 2; ++channel) {
        const auto zeros = cue.zerosAfterSignal(channel) - zerosBefore[channel];
        const auto unreadable = cue.unreadableAfterSignal(channel) - unreadableBefore[channel];
        require(!executionDeadlineGate || (!zeros && !unreadable),
            "Restored cue channel " + std::to_string(channel) + " silent frames " + std::to_string(zeros) +
            ", unreadable frames " + std::to_string(unreadable));
    }
    require(session.requestRecorder(nullptr), "Recorder detach accepted");
    wait([&]{ return !session.recorderChangePending() && !session.recorderAttached(); }, "Recorder did not detach");
    recorder.stop();
    verifyRecording(file,recorder.writtenFrames());
}

} // namespace

int main(int argc, char** argv)
{
    std::vector<ScenarioResult> results;
    try {
        int index = 3;
        executionDeadlineGate = true;
        if (index < argc && std::string_view(argv[index]) == "--functional-only") {
            executionDeadlineGate = false; ++index;
        }
        const bool deviceRouteOnly = index < argc && std::string_view(argv[index]) == "--device-route-only";
        if (deviceRouteOnly) ++index;
        std::string residentCase;
        if (index < argc && std::string_view(argv[index]) == "--resident-takeover-case" && index+2 == argc) {
            residentCase = argv[index+1]; index += 2;
            if (residentCase != "interior" && residentCase != "boundary" && residentCase != "entry" &&
                residentCase != "tempo-fast" && residentCase != "tempo-slow" &&
                residentCase != "tempo-master-fast" && residentCase != "tempo-master-slow" &&
                residentCase != "tempo-master-fast-auto")
                throw std::runtime_error("Unknown resident takeover case");
        }
        if (argc < 3 || index != argc || (deviceRouteOnly && !residentCase.empty()))
            throw std::runtime_error("Usage: manual-routing-check PRIVATE_RUNTIME EMPTY_OUTPUT_DIRECTORY [--functional-only] [--device-route-only | --resident-takeover-case interior|boundary|entry|tempo-fast|tempo-slow|tempo-master-fast|tempo-master-slow|tempo-master-fast-auto]");
        validatePrivateEnvironment(argv[1]);
        const std::filesystem::path output(argv[2]);
        diagnosticDirectory = output.parent_path();
        require(output.is_absolute() && std::filesystem::is_directory(output) && std::filesystem::is_empty(output),
                "Fresh absolute recording output directory validated");
        pw_init(nullptr, nullptr);
        if (deviceRouteOnly) {
            runAvailabilityChange(output, RouteReporting::Enumerated);
            runAvailabilityChange(output, RouteReporting::ActiveOnly);
            runAvailabilityChange(output, RouteReporting::Conflicting);
            std::cout << "{\"passed\":true,\"qualified\":false,\"checks\":";
            writeChecks(std::cout);
            std::cout << "}\n";
            return 0;
        }
        if (!residentCase.empty()) {
            if (residentCase.starts_with("tempo-")) runProcessedResidentContinuation(output, residentCase);
            else runResidentSourceContinuation(output, residentCase);
            std::cout << "{\"passed\":true,\"qualified\":false,\"scope\":\"One generated private direct-session resident OUT takeover; no physical/model/audio qualification\",\"resident_takeover_case\":"
                      << json(residentCase) << ",\"execution_deadline_gate\":" << (executionDeadlineGate ? "true" : "false") << ",\"checks\":";
            writeChecks(std::cout); std::cout << "}\n";
            return 0;
        }
        std::vector<float> a(48000 * 10 * 2), b(a.size());
        for (std::size_t sample = 0; sample < a.size(); sample += 2) {
            a[sample] = .125F; a[sample + 1] = -.25F;
            b[sample] = .0625F; b[sample + 1] = .03125F;
        }
        results.push_back(runTopology(output, false, a, b));
        results.push_back(runTopology(output, true, a, b));
        const auto handoff = runSourceHandoff(output, a);
        runSourceContinuation(output);
        runLiveOwnerDetach(output, true);
        runLiveOwnerDetach(output, false);
        std::cout << "{\"passed\":true,\"scope\":\"Private virtual PipeWire graph only; no physical routing, latency or sustained qualification\""
                  << ",\"execution_deadline_gate\":" << (executionDeadlineGate ? "true" : "false")
                  << ",\"startup_sample_scope\":\"Receiver constant-sample validation and recorder attachment start only after ready and at least 1024 output frames. Startup fade samples are excluded; analytic ramp correctness is covered by core tests, not click-free qualification here. Receiver counters are never reset.\""
                  << ",\"startup_warmup_min_output_frames\":" << startupWarmupFrames
                  << ",\"startup_warmup_order\":[\"main\",\"disabled\",\"overlap\",\"missing\"],\"scenarios\":[";
        for (std::size_t i = 0; i < results.size(); ++i) {
            if (i) std::cout << ',';
            const auto& value = results[i];
            std::cout << "{\"name\":" << json(value.name) << ",\"output_frames\":" << value.frames
                      << ",\"callbacks\":" << value.callbacks << ",\"recorded_frames\":" << value.recorded
                      << ",\"execution_deadline_misses\":" << value.deadlineMisses
                      << ",\"driver_position_discontinuities\":" << value.graphDiscontinuities
                      << ",\"driver_recovery_flags\":" << value.recoveryFlags
                      << ",\"driver_recovery_flags_available\":" << (value.recoveryFlagsAvailable ? "true" : "false")
                      << ",\"startup_warmup_observed_output_frames\":[";
            for (std::size_t index = 0; index < value.warmupFrames.size(); ++index) {
                if (index) std::cout << ',';
                std::cout << value.warmupFrames[index];
            }
            std::cout << "]}";
        }
        std::cout << "],\"source_handoff\":";
        writeHandoff(std::cout, handoff, true);
        std::cout << ",\"source_continuation\":{\"passed\":true,\"evidence\":\"source-continuation.json\"}";
        std::cout << ",\"checks\":[";
        for (std::size_t i = 0; i < checks.size(); ++i) { if (i) std::cout << ','; std::cout << json(checks[i]); }
        std::cout << "]}\n";
        return 0;
    } catch (const std::exception& error) {
        std::cout << "{\"passed\":false,\"execution_deadline_gate\":" << (executionDeadlineGate ? "true" : "false")
                  << ",\"error\":" << json(error.what()) << ",\"completed_checks\":" << checks.size() << ",\"checks\":";
        writeChecks(std::cout);
        std::cout << "}\n";
        std::cerr << error.what() << '\n';
        return 1;
    }
}
