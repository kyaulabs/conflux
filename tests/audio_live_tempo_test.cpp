// SPDX-License-Identifier: AGPL-3.0-or-later
#include "audio/PreparedPlayback.hpp"
#include "audio/PreparedTempoSource.hpp"
#include "audio/RenderCore.hpp"
#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cstring>
#include <cerrno>
#include <cmath>
#include <cstdio>
#include <functional>
#include <iostream>
#include <limits>
#include <memory>
#include <stdexcept>
#include <string_view>
#include <thread>
#include <vector>
using namespace conflux::audio;
namespace {
using Clock = std::chrono::steady_clock;
constexpr std::uint64_t extent = 600000;
void require(bool value, const char* error) { if (!value) throw std::runtime_error(error); }
void await(const std::function<bool()>& condition)
{
    const auto end = Clock::now() + std::chrono::seconds(4);
    while (!condition()) {
        require(Clock::now() < end, "Live tempo fixture did not reach its boundary");
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }
}
float sample(std::size_t role, std::uint64_t frame, std::size_t channel)
{
    const float value = float((role + 1) * 16 + frame % 31) / 4096.F;
    return channel ? -value : value;
}
struct Control {
    std::atomic<std::uint64_t> allowance{extent}, target{0}, epoch{0}, published{0};
    std::atomic<bool> exited{false};
    std::atomic<std::uint64_t> observations{0};
    std::atomic<int> failure{0};
};
PreparedPlayback::LiveProducer producer(std::shared_ptr<Control> control, std::uint64_t sourceFrames = extent)
{
    return [control, sourceFrames](std::stop_token stop, PreparedPlayback::LiveProducerPort& port) {
        std::uint64_t epoch = 0, cursor = 0, target = 0;
        std::array<std::array<float, LiveStemBuffer::blockFrames * 2>, 4> leaves{};
        while (!stop.stop_requested()) {
            if (const int code = control->failure.load()) { port.fail(code); break; }
            if (!port.serviceRecovery()) break;
            LiveStemBuffer::Request request;
            if (!port.tryRequest(request)) { std::this_thread::sleep_for(std::chrono::milliseconds(1)); continue; }
            if (request.epoch != epoch) {
                epoch = request.epoch; cursor = target = request.firstFrame;
                control->target.store(target); control->epoch.store(epoch);
            }
            ++control->observations;
            const auto allowance = control->allowance.load();
            if (cursor == sourceFrames || cursor - target >= allowance) {
                std::this_thread::sleep_for(std::chrono::milliseconds(1)); continue;
            }
            const auto count = std::size_t(std::min<std::uint64_t>({sourceFrames - cursor, LiveStemBuffer::blockFrames, allowance - (cursor - target)}));
            for (std::size_t role = 0; role < 4; ++role)
                for (std::size_t f = 0; f < count; ++f)
                    for (std::size_t c = 0; c < 2; ++c) leaves[role][f * 2 + c] = sample(role, cursor + f, c);
            LiveStemBuffer::Packet packet{request.sourceId, epoch, cursor, count, cursor + count == sourceFrames, {}};
            for (std::size_t role = 0; role < 4; ++role) packet.stems[role] = std::span(leaves[role]).first(count * 2);
            const auto result = port.tryPublish(packet);
            if (result == LiveStemBuffer::PublishResult::Accepted) {
                cursor += count;
                control->published.store(cursor);
            }
            else if (result == LiveStemBuffer::PublishResult::Invalid) { port.fail(EPROTO); break; }
            else std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
        control->exited.store(true);
    };
}
AudioReadResult read(AudioSource source, double& cursor, std::span<float> output)
{
    AudioReadResult result;
    await([&] {
        result = source.read(source.context, std::uint64_t(std::floor(cursor)), output);
        require(!result.failed, "Healthy live tempo source reported failed audio");
        if (result.positionValid) cursor = result.nominalPosition;
        return result.frames != 0;
    });
    return result;
}
void cachedOpeningPlaysWhileTheLiveSuffixIsBlocked()
{
    // Leave a one-frame gap between the opening and the retained history at EOF.
    // Longer tracks add DSP work without exercising a different replay path.
    constexpr auto sourceFrames = PreparedPlayback::liveReserveFrames + PreparedPlayback::liveTempoHistoryFrames + 1;
    constexpr auto suffixLead = 4 * LiveStemBuffer::blockFrames;
    const auto openDeck = [&](std::uint64_t id, const std::shared_ptr<Control>& control) {
        auto owner = PreparedPlayback::makeLive(id, sourceFrames, producer(control, sourceFrames));
        require(owner->prime(0, std::chrono::seconds(4)), "Opening replay fixture did not prime");
        const auto source = owner->sourceRef();
        require(owner->configureStemRamps(0), "Opening replay gain setup rejected");
        for (std::size_t role = 0; role < 4; ++role)
            require(source.setStemGain(source.context, role, role == 1 ? 1.F : 0.F), "Opening replay solo gain rejected");
        source.setRenderActive(source.context, true);
        return owner;
    };
    const auto capture = [&](AudioSource source, Control& control, bool replay, std::uint64_t keptEpoch = 0) {
        constexpr std::size_t protectedFrames = 4 * 48000;
        // The producer allowance is relative to the start of the current request.
        const auto partial = keptEpoch ? PreparedPlayback::liveReserveFrames + suffixLead : suffixLead;
        // The opening's time-stretched output is shorter than its raw frame
        // count at +6%. Require enough audio to cross into the first packets.
        constexpr auto handoffFrames = PreparedPlayback::liveReserveFrames * 100 / 106 + 8192;
        std::array<float, 2048> block{};
        std::vector<float> pcm;
        // Check for a stall. A coverage build can take more than eight
        // seconds to process a full stream while PCM is still arriving.
        auto deadline = Clock::now() + std::chrono::seconds(8);
        double cursor = 0;
        for (;;) {
            const auto result = source.read(source.context, std::uint64_t(std::floor(cursor)), block);
            require(!result.failed && result.positionValid && result.nominalPosition >= cursor,
                    "Opening replay lost its exact source clock");
            cursor = result.nominalPosition;
            pcm.insert(pcm.end(), block.begin(), block.begin() + result.frames * 2);
            require(!keptEpoch || control.epoch.load() == keptEpoch,
                    "Early replay discarded the buffered suffix and restarted the producer");
            if (replay && !control.allowance.load() && pcm.size() / 2 >= protectedFrames) {
                require(control.target.load() == PreparedPlayback::liveReserveFrames,
                        "Opening replay did not start the live suffix at the cache boundary");
                control.allowance.store(suffixLead);
            }
            if (replay && control.allowance.load() == partial && pcm.size() / 2 >= handoffFrames)
                control.allowance.store(sourceFrames);
            if (result.finished) break;
            if (result.frames) deadline = Clock::now() + std::chrono::seconds(8);
            require(Clock::now() < deadline, !replay ? "Opening first pass stopped making progress" :
                !control.allowance.load() ? "Opening replay could not play four seconds with the suffix blocked" :
                control.allowance.load() == partial ? "Opening replay held ready suffix PCM until the full reserve" :
                "Opening replay did not finish after releasing the suffix");
            if (!result.frames) std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
        require(cursor == sourceFrames && control.allowance.load() == sourceFrames, "Opening replay did not consume exact EOF");
        return pcm;
    };

    auto control = std::make_shared<Control>();
    control->allowance.store(sourceFrames);
    auto owner = openDeck(5013, control);
    const auto source = owner->sourceRef();
    const auto openingEpoch = control->epoch.load();
    require(source.tempoControl(source.context, AudioTempoCommand::Set, 6, true, 0),
            "Opening replay Master Tempo rejected");
    const auto original = capture(source, *control, false);
    require(control->epoch.load() == openingEpoch, "Opening Master Tempo discarded the primed bank");
    const auto checkReplay = [&](AudioSource replaySource, Control& state, std::uint64_t keptEpoch = 0) {
        if (!keptEpoch) state.allowance.store(0);
        replaySource.discontinuity(replaySource.context, 0);
        const auto replayed = capture(replaySource, state, true, keptEpoch);
        require(original.size() == replayed.size() &&
                    !std::memcmp(original.data(), replayed.data(), original.size() * sizeof(float)),
                "Opening replay changed the rendered stem solo");
    };
    checkReplay(source, *control);
    owner->stop();
    require(control->exited.load(), "Opening replay producer did not retire");

    auto unityControl = std::make_shared<Control>();
    unityControl->allowance.store(PreparedPlayback::liveReserveFrames + suffixLead);
    auto unityOwner = openDeck(5014, unityControl);
    const auto unitySource = unityOwner->sourceRef();
    const auto primedEpoch = unityControl->epoch.load();
    std::array<float, 2048> block{};
    std::uint64_t rawCursor = 0;
    for (int i = 0; i < 4; ++i) {
        const auto raw = unitySource.read(unitySource.context, rawCursor, block);
        require(!raw.failed && raw.frames == 1024, "Opening unity playback lost its primed PCM");
        rawCursor += raw.frames;
    }
    require(unitySource.tempoControl(unitySource.context, AudioTempoCommand::Set, 6, true, rawCursor),
            "Master Tempo activation after unity playback rejected");
    double cursor = rawCursor;
    read(unitySource, cursor, block);
    require(cursor > rawCursor && unityControl->epoch.load() == primedEpoch,
            "Master Tempo activation discarded the available unity stem input");
    await([&] { return unityControl->published.load() == unityControl->allowance.load(); });
    checkReplay(unitySource, *unityControl, primedEpoch);
    unityOwner->stop();
    require(unityControl->exited.load(), "Unity-to-tempo replay producer did not retire");
}

void failedLiveSourceAcceptsUnityMasterTempo()
{
    auto control = std::make_shared<Control>();
    auto owner = PreparedPlayback::makeLive(5028, extent, producer(control));
    require(owner->prime(0, std::chrono::seconds(4)), "Failed-live mode fixture did not prime");
    auto source = owner->sourceRef();
    const auto initial = source.tempoState(source.context);
    require(initial.supported && !initial.active && initial.percent == 0,
            "Failed-live mode fixture must start at raw unity");
    control->failure.store(EIO);
    await([&] { return control->exited.load() && owner->errorCode() == EIO; });

    const bool keyLock = !initial.keyLock;
    require(source.tempoControl(source.context, AudioTempoCommand::Set, 0, keyLock, 0),
            "A failed live reader rejected a unity Master Tempo selection");
    const auto selected = source.tempoState(source.context);
    require(selected.keyLock == keyLock && !selected.active && selected.percent == 0 &&
            selected.generation == initial.generation && owner->errorCode() == EIO,
            "Selecting Master Tempo changed the failed reader or started DSP at raw unity");
    require(!source.tempoControl(source.context, AudioTempoCommand::Set, 6, keyLock, 0),
            "A failed live reader accepted a request requiring fresh audio");
    owner->stop();
}

void liveControls()
{
    auto control = std::make_shared<Control>();
    auto owner = PreparedPlayback::makeLive(5001, extent, producer(control));
    require(owner->prime(0, std::chrono::seconds(4)), "Live tempo fixture did not prime");
    auto source = owner->sourceRef();
    require(source.tempoControl && source.tempoState && source.tempoState(source.context).supported,
            "Live tempo hooks are unavailable");
    require(owner->configureStemRamps(0), "Live gain setup rejected");
    const std::array<float, 4> gains{1.F, .5F, 0.F, .25F};
    for (std::size_t leaf = 0; leaf < 4; ++leaf) require(source.setStemGain(source.context, leaf, gains[leaf]), "Stem target rejected");
    source.setRenderActive(source.context, true);
    std::array<float, 512> output{};
    const auto initial = source.read(source.context, 0, output);
    require(initial.frames == 256, "Initial raw live prefix unavailable");
    double cursor = 256;
    require(source.tempoControl(source.context, AudioTempoCommand::Set, 6, false, 256), "Live tempo increase rejected");
    const auto first = read(source, cursor, output);
    require(first.positionValid && cursor > 256 && std::ranges::any_of(output, [](float x) { return std::abs(x) > .0001F; }),
            "Live tempo lost its nominal source clock or audible signal");
    auto state = source.tempoState(source.context);
    const auto generation = state.generation;
    require(source.tempoControl(source.context, AudioTempoCommand::Set, -6, false, std::uint64_t(cursor)) &&
            source.tempoState(source.context).generation == generation, "Live speed adjustment unnecessarily reprimes");
    const auto nativeEpoch = control->epoch.load();
    require(source.tempoControl(source.context, AudioTempoCommand::Set, -6, true, std::uint64_t(cursor)) &&
            source.tempoState(source.context).generation != generation, "Master Tempo did not invalidate old PCM");
    cursor = std::floor(cursor); read(source, cursor, output);
    require(control->epoch.load() == nativeEpoch, "A tempo-mode change repeated separation of already available raw stems");
    for (std::size_t leaf = 0; leaf < 4; ++leaf) require(source.stemGain(source.context, leaf) == gains[leaf], "Live DSP changed a stem target");
    const auto unityAt = std::uint64_t(cursor);
    require(source.tempoControl(source.context, AudioTempoCommand::Reset, 0, true, unityAt), "Live tempo reset rejected");
    cursor = double(unityAt); const auto unity = read(source, cursor, output);
    for (std::size_t f = 0; f < unity.frames; ++f) for (std::size_t c = 0; c < 2; ++c) {
        double expected = 0;
        for (std::size_t leaf = 0; leaf < 4; ++leaf) expected += double(sample(leaf, unityAt + f, c)) * gains[leaf];
        require(output[f * 2 + c] == float(expected), "Live unity reset used stale/transformed PCM or double-applied gains");
    }
    source.discontinuity(source.context, 12345); cursor = 12345;
    const auto sought = read(source, cursor, output);
    require(sought.positionValid && cursor == 12345 + sought.frames, "Live processed seek lost its source position");
    // Advance beyond the entire bounded history, including physical ring wrap.
    while (cursor < 12345 + PreparedPlayback::liveTempoHistoryFrames + 4096) read(source, cursor, output);
    const auto recent = std::uint64_t(cursor) - 512;
    const auto retainedEpoch = control->epoch.load();
    source.discontinuity(source.context, recent); cursor = double(recent);
    const auto retained = read(source, cursor, output);
    require(control->epoch.load() == retainedEpoch, "Recent seek ignored retained raw stems");
    for (std::size_t f = 0; f < retained.frames; ++f) for (std::size_t c = 0; c < 2; ++c) {
        double expected = 0;
        for (std::size_t leaf = 0; leaf < 4; ++leaf) expected += double(sample(leaf, recent + f, c)) * gains[leaf];
        require(output[f * 2 + c] == float(expected), "Wrapped raw history returned stale or reordered PCM");
    }
    // Consume the suffix beyond retained history so a rewind really needs new input.
    while (cursor <= PreparedPlayback::liveReserveFrames + PreparedPlayback::liveTempoHistoryFrames)
        read(source, cursor, output);
    source.discontinuity(source.context, 0); cursor = 0;
    read(source, cursor, output);
    // Cached audio can reach playback before the producer observes its new request.
    await([&] { return control->epoch.load() != retainedEpoch; });
    require(control->target.load() == PreparedPlayback::liveReserveFrames,
            "Evicted raw frames did not request a fresh suffix at the opening boundary");
    require(source.tempoControl(source.context, AudioTempoCommand::Set, 6, true, std::uint64_t(cursor)), "Live mode restore setup rejected");
    require(owner->primeForSession(5000, std::chrono::seconds(4)), "Live tempo session reconstruction did not prime");
    source = owner->sourceRef(); state = source.tempoState(source.context);
    require(state.active && state.percent == 6 && state.keyLock, "Session reconstruction lost the live tempo selection");
    cursor = 5000; require(read(source, cursor, output).positionValid, "Restored live mode lost processed positions");
    control->allowance.store(0);
    source.discontinuity(source.context, 500000);
    await([&] { return control->target.load() == 500000; });
    const auto gap = source.read(source.context, 500000, output);
    require(!gap.frames && !gap.failed && gap.positionValid && gap.nominalPosition == 500000,
            "Missing live input inserted audio, moved transport or failed prematurely");
    const auto begin = Clock::now(); owner->stop();
    require(Clock::now() - begin < std::chrono::seconds(1) && control->exited.load(), "Stalled live tempo prevented complete owner shutdown");
}
void openingTempoEditRetainsPendingSuffix()
{
    constexpr auto reserve = PreparedPlayback::liveReserveFrames;
    constexpr auto sourceFrames = reserve + PreparedPlayback::liveTempoHistoryFrames + 1;
    constexpr auto replayStart = reserve / 4;
    constexpr auto partial = 2 * LiveStemBuffer::blockFrames;
    auto control = std::make_shared<Control>();
    control->allowance.store(sourceFrames);
    auto owner = PreparedPlayback::makeLive(5015, sourceFrames, producer(control, sourceFrames));
    require(owner->prime(0, std::chrono::seconds(4)), "Opening edit fixture did not prime");
    const auto source = owner->sourceRef();
    source.setRenderActive(source.context, true);
    require(source.tempoControl(source.context, AudioTempoCommand::Set, 6, true, 0),
            "Opening edit fixture rejected Master Tempo");
    std::array<float, 2048> output{};
    const auto finish = [&](double cursor) {
        auto deadline = Clock::now() + std::chrono::seconds(8);
        for (;;) {
            const auto result = source.read(source.context, std::uint64_t(cursor), output);
            require(!result.failed && result.positionValid && result.nominalPosition >= cursor,
                    "Opening edit lost its source clock");
            cursor = result.nominalPosition;
            if (result.finished) break;
            if (result.frames) deadline = Clock::now() + std::chrono::seconds(8);
            require(Clock::now() < deadline, "Opening edit did not finish");
            if (!result.frames) std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
        require(cursor == sourceFrames, "Opening edit finished at the wrong frame");
    };
    finish(0);
    const auto before = control->epoch.load();
    control->allowance.store(partial);
    source.discontinuity(source.context, replayStart);
    double cursor = replayStart;
    read(source, cursor, output);
    await([&] { return control->epoch.load() != before && control->target.load() == reserve &&
                       control->published.load() == reserve + partial; });
    const auto suffix = control->epoch.load();
    const auto revision = source.tempoState(source.context).generation;
    const auto editAt = std::uint64_t(cursor);
    require(editAt < reserve && source.tempoControl(source.context, AudioTempoCommand::Set, 6, false, editAt),
            "Could not change the DSP mode inside the cached opening");
    require(source.tempoState(source.context).generation != revision,
            "The key-lock change did not start a new DSP generation");
    cursor = double(editAt);
    read(source, cursor, output);
    const auto observed = control->observations.load();
    await([&] { return control->observations.load() > observed; });
    require(control->epoch.load() == suffix && control->published.load() == reserve + partial,
            "Changing Master Tempo inside the cached opening restarted its pending stem suffix");

    control->allowance.store(sourceFrames);
    finish(cursor);
    require(control->epoch.load() == suffix, "The retained stem suffix was requested again");

    // Restart at zero so the complete cached opening earns a short
    // suffix allowance. Jumping directly to its end loses that head start.
    const auto prior = control->epoch.load();
    control->allowance.store(8 * LiveStemBuffer::blockFrames);
    source.discontinuity(source.context, 0);
    cursor = 0;
    read(source, cursor, output);
    await([&] { return control->epoch.load() != prior && control->target.load() == reserve &&
                       control->published.load() == reserve + control->allowance.load(); });
    const auto replay = control->epoch.load();
    // A small jog no longer has a full cached reserve, but the raw PCM
    // after the opening still starts at the same source frame.
    for (const auto position : {4800U, 0U}) {
        source.discontinuity(source.context, position);
        cursor = position;
        read(source, cursor, output);
        const auto step = control->observations.load();
        await([&] { return control->observations.load() > step; });
        require(control->epoch.load() == replay && control->published.load() == reserve + control->allowance.load(),
                "Changing the cached replay length restarted the same stem request");
    }
    source.discontinuity(source.context, reserve);
    const auto start = control->observations.load();
    await([&] {
        const auto result = source.read(source.context, reserve, output);
        require(!result.failed && result.positionValid && !result.frames && result.nominalPosition == reserve,
                "A direct seek to the opening boundary inherited the short suffix allowance");
        return control->observations.load() >= start + 64;
    });
    control->allowance.store(sourceFrames);
    finish(reserve);
    require(control->epoch.load() == replay, "A boundary seek discarded the pending raw suffix");
    owner->stop();
    require(control->exited.load(), "Opening edit producer did not retire");
}
void repeatedProcessedSeekKeepsItsPendingGeneration()
{
    constexpr auto reserve = PreparedPlayback::liveReserveFrames;
    constexpr auto target = reserve + 18000;
    constexpr auto partial = 2 * LiveStemBuffer::blockFrames;
    constexpr auto replacement = target + partial + 1; // Outside the pending raw range.
    auto control = std::make_shared<Control>();
    control->allowance.store(reserve);
    auto owner = PreparedPlayback::makeLive(5092, extent, producer(control));
    require(owner->prime(0, std::chrono::seconds(4)), "Repeated processed seek fixture did not prime");
    const auto source = owner->sourceRef();
    require(source.tempoControl(source.context, AudioTempoCommand::Set, 6, true, 0),
            "Repeated seek fixture rejected Master Tempo");
    const std::vector<float> peer(1'100'000 * RenderCore::channels, .125F);
    RenderCore core(source, AudioSource::fromMemory(peer));
    require(core.configureRamps(0) && core.setPlaying(0, true) && core.setPlaying(1, true),
            "Repeated seek fixture could not start both decks");

    const auto seek = [&](std::uint64_t frame) {
        RenderCore::Command command;
        command.type = RenderCore::Command::Type::Seek;
        command.frame = frame;
        require(core.apply(command), "Processed Seek command rejected");
    };
    control->allowance.store(0);
    seek(target);
    const auto initial = core.tempoState(0);
    require(initial.active && initial.pending && !initial.errorCode,
            "Cold processed seek was not pending");
    const auto revision = core.transportRevision(0);
    seek(target);
    require(core.tempoState(0).generation == initial.generation,
            "Duplicate processed seek restarted an in-flight DSP generation");
    require(core.transportRevision(0) > revision, "Repeated seek did not invalidate earlier transport intent");
    await([&] { return control->target.load() == target; });
    control->allowance.store(partial);
    await([&] { return control->published.load() == target + partial; });
    const auto epoch = control->epoch.load();
    seek(target);
    require(core.tempoState(0).generation == initial.generation &&
                control->epoch.load() == epoch && control->published.load() == target + partial,
            "Duplicate processed seek discarded the partial reserve");
    std::array<float, 512> output;
    require(core.render(output) && core.sourceFrame(0) == target &&
                core.sourceFrame(1) == output.size() / 2 && core.isBuffering(0) && !core.readFailed(0) &&
                std::ranges::all_of(output, [](float sample) { return sample == .125F; }),
            "Waiting for the processed seek changed the peer audio or the held cursor");

    require(core.retrySource(0) && core.tempoState(0).generation > initial.generation,
            "Explicit same-cursor retry did not start a fresh DSP generation");
    const auto retry = core.tempoState(0).generation;
    seek(target);
    require(core.tempoState(0).generation > retry,
            "The first seek after explicit retry was incorrectly treated as a duplicate");

    control->allowance.store(0);
    const auto previous = core.tempoState(0).generation;
    seek(replacement);
    require(core.tempoState(0).generation > previous && core.sourceFrame(0) == replacement,
            "A different seek was incorrectly treated as a duplicate");
    await([&] { return control->target.load() == replacement && control->epoch.load() > epoch; });
    const auto replacementGeneration = core.tempoState(0).generation;
    seek(replacement);
    require(core.tempoState(0).generation == replacementGeneration,
            "Duplicate replacement seek restarted its DSP generation");
    control->allowance.store(reserve);
    await([&] { return control->published.load() == replacement + reserve; });
    const auto beforeRecovery = core.sourceFrame(1);
    const auto clockBeforeRecovery = core.frameClock();
    await([&] {
        require(core.render(output) && !core.readFailed(0), "Replacement processed seek reported an error");
        return core.sourceFrame(0) > replacement;
    });
    require(!core.isBuffering(0) && core.sourceFrame(1) == beforeRecovery + core.frameClock() - clockBeforeRecovery &&
                std::ranges::any_of(output, [](float sample) { return sample != .125F; }),
            "Replacement processed seek did not resume both decks");
    owner->stop();
    require(control->exited.load(), "Repeated processed seek producer did not retire");
}

void coldSeekRetainsItsAudibleReserve()
{
    constexpr auto replacement = extent - PreparedPlayback::liveReserveFrames + 123;
    constexpr auto required = PreparedPlayback::liveReserveFrames;
    constexpr auto partial = PreparedPlayback::liveTempoHistoryFrames + 2 * LiveStemBuffer::blockFrames;
    static_assert(replacement - partial > required);
    const auto collect = [&](std::uint64_t advance) {
        const auto target = replacement - advance;
        auto control = std::make_shared<Control>();
        control->allowance.store(required);
        auto owner = PreparedPlayback::makeLive(5091, extent, producer(control));
        require(owner->prime(0, std::chrono::seconds(4)), "Cold seek fixture did not prime");
        const auto source = owner->sourceRef();
        source.setRenderActive(source.context, true);
        require(source.tempoControl(source.context, AudioTempoCommand::Set, 6, true, 0),
                "Cold seek fixture rejected Master Tempo");
        const auto seek = [&](std::uint64_t frame) {
            source.discontinuity(source.context, frame);
            await([&] { return control->target.load() == frame; });
        };
        std::array<float, 512> output{};
        if (advance) {
            control->allowance.store(partial);
            seek(target);
            await([&] { return control->published.load() == target + partial; });
            const auto assertMuted = [&](std::uint64_t frame) {
                const auto muted = source.read(source.context, frame, output);
                require(!muted.failed && !muted.frames && muted.positionValid && muted.nominalPosition == double(frame),
                        "A partial cold seek reserve escaped to playback");
            };
            assertMuted(target);
            source.setRenderActive(source.context, false);
            source.setRenderActive(source.context, true);
            source.discontinuity(source.context, target);
            assertMuted(target);
            // Moving inside this partial reserve needs a new wait at the new
            // position, but the original producer can still supply the tail.
            const auto epoch = control->epoch.load();
            source.discontinuity(source.context, replacement);
            const auto start = control->observations.load();
            await([&] {
                assertMuted(replacement);
                require(control->epoch.load() == epoch, "Retargeting a pending seek restarted the producer");
                return control->observations.load() >= start + 32;
            });
            // Enough for the old target, one frame short at the replacement.
            control->allowance.store(extent - target - 1);
            await([&] { return control->epoch.load() != epoch || control->published.load() == extent - 1; });
            require(control->epoch.load() == epoch, "Retargeting a pending seek restarted the producer");
            assertMuted(replacement);
            // A restarted session must wait for the same reserve as the
            // render callback, even when processed audio is already queued.
            source.setRenderActive(source.context, false);
            require(!owner->resumeForSession(double(replacement), std::chrono::milliseconds(150), {}) &&
                        owner->errorCode() == ETIMEDOUT,
                    "Session resumed a processed seek before its last required frame");
            control->allowance.store(extent);
            require(owner->resumeForSession(double(replacement), std::chrono::seconds(4), {}) && !owner->errorCode(),
                    "A completed reserve could not resume the paused session");
            require(control->epoch.load() == epoch, "Session resume restarted the pending producer");
            source.setRenderActive(source.context, true);
        } else {
            control->allowance.store(extent);
            seek(replacement);
        }
        double cursor = replacement;
        std::vector<float> pcm;
        for (unsigned block = 0; block < 20; ++block) {
            const auto result = read(source, cursor, output);
            pcm.insert(pcm.end(), output.begin(), output.begin() + result.frames * 2);
        }
        require(cursor > replacement, "Released seek did not advance from its target");
        return pcm;
    };
    const auto continuous = collect(0);
    // Exercise the DSP input history and the raw frames ahead of that history.
    require(!continuous.empty() && collect(LiveStemBuffer::blockFrames) == continuous &&
                collect(partial - 777) == continuous && collect(partial) == continuous,
            "Retargeted seek changed PCM after releasing its reserve");
}
void bufferedForwardSeekKeepsTheProcessedReserve()
{
    constexpr auto required = PreparedPlayback::liveReserveFrames;
    constexpr auto target = required + 8192;
    constexpr auto bufferedThrough = target + LiveStemBuffer::blockFrames;
    const auto collect = [&](bool retained) {
        auto control = std::make_shared<Control>();
        control->allowance.store(retained ? bufferedThrough : required);
        auto owner = PreparedPlayback::makeLive(5092, extent, producer(control));
        require(owner->prime(0, std::chrono::seconds(4)), "Buffered tempo fixture did not prime");
        const auto source = owner->sourceRef();
        source.setRenderActive(source.context, true);
        require(source.tempoControl(source.context, AudioTempoCommand::Set, 6, true, 0),
                "Buffered tempo fixture rejected Master Tempo");
        std::array<float, 512> output{};
        double cursor = 0;
        read(source, cursor, output);
        await([&] { return control->published.load() == (retained ? bufferedThrough : required); });
        const auto epoch = control->epoch.load();
        const auto previousTempo = source.tempoState(source.context);
        source.discontinuity(source.context, target);
        if (!retained) await([&] { return control->target.load() == target; });

        control->allowance.store(retained ? target + required - 1 : required - 1);
        await([&] {
            return control->published.load() == target + required - 1 ||
                   (retained && control->epoch.load() != epoch);
        });
        require(control->epoch.load() == epoch + (retained ? 0 : 1),
                "Buffered Master Tempo seek restarted the stem worker");
        const auto waiting = source.read(source.context, target, output);
        const auto seeking = source.tempoState(source.context);
        require(!waiting.frames && !waiting.failed && waiting.positionValid && waiting.nominalPosition == double(target),
                "Processed seek played before the exact reserve was available");
        require(seeking.generation != previousTempo.generation && seeking.keyLock && seeking.percent == 6,
                "Processed seek did not reset DSP while retaining Master Tempo settings");

        control->allowance.store(retained ? target + required : required);
        cursor = double(target);
        std::array<float, 8192> result{};
        for (std::size_t start = 0; start < result.size();) {
            auto part = std::span(result).subspan(start, std::min(output.size(), result.size() - start));
            start += read(source, cursor, part).frames * 2;
        }
        require(cursor > target && control->epoch.load() == epoch + (retained ? 0 : 1),
                "Processed seek failed to resume from the target in the selected worker epoch");
        return result;
    };
    const auto cold = collect(false);
    const auto buffered = collect(true);
    require(cold == buffered && std::ranges::any_of(buffered, [](float value) { return value != 0; }),
            "Buffered seek mixed different Master Tempo audio than the fresh worker at the same position");
}

void seekIntoOpeningKeepsBufferedSuffix()
{
    // Exactly adjacent at EOF. The opening and raw history cover the whole source.
    constexpr auto sourceFrames = PreparedPlayback::liveReserveFrames + PreparedPlayback::liveTempoHistoryFrames;
    constexpr auto target = PreparedPlayback::liveReserveFrames - 22017;
    enum class Start { Cold, Forward, Rewind };
    const auto collect = [&](Start mode) {
        const bool buffered = mode != Start::Cold;
        const auto start = buffered ? 0 : target;
        auto control = std::make_shared<Control>();
        auto owner = PreparedPlayback::makeLive(5093, sourceFrames, producer(control, sourceFrames));
        require(owner->prime(start, std::chrono::seconds(4)), "Opening seek fixture did not prime");
        const auto source = owner->sourceRef();
        source.setRenderActive(source.context, true);
        require(source.tempoControl(source.context, AudioTempoCommand::Set, 6, true, start),
                "Opening seek fixture rejected Master Tempo");
        std::array<float, 2048> output{};
        double cursor = start;
        if (mode == Start::Forward) {
            // Free enough ring slots to publish the whole suffix before the jump.
            while (cursor < PreparedPlayback::liveTempoHistoryFrames) read(source, cursor, output);
        }
        if (mode == Start::Rewind) {
            // Bound stalls between blocks, as the first pass processes the full track.
            bool finished = false;
            while (!finished) {
                await([&] {
                    const auto result = source.read(source.context, std::uint64_t(cursor), output);
                    require(!result.failed && result.positionValid && result.nominalPosition >= cursor,
                            "Cannot play opening seek fixture to EOF");
                    cursor = result.nominalPosition;
                    finished = result.finished;
                    return result.frames || finished;
                });
            }
            require(cursor == sourceFrames, "Rewind fixture stopped short of EOF");
        }
        await([&] { return control->published.load() == sourceFrames; });
        const auto epoch = control->epoch.load();
        if (buffered) {
            // Every frame is resident. No replacement packets will arrive.
            control->allowance.store(0);
            source.discontinuity(source.context, target);
            cursor = target;
        }
        std::vector<float> pcm;
        await([&] {
            const auto result = source.read(source.context, std::uint64_t(cursor), output);
            require(control->epoch.load() == epoch, "Opening seek discarded the already buffered suffix");
            require(!result.failed && result.positionValid && result.nominalPosition >= cursor,
                    "Opening seek lost its source clock");
            cursor = result.nominalPosition;
            pcm.insert(pcm.end(), output.begin(), output.begin() + result.frames * 2);
            return result.finished;
        });
        require(cursor == sourceFrames && !pcm.empty(), "Opening seek failed to play through EOF");
        return pcm;
    };
    const auto cold = collect(Start::Cold);
    require(collect(Start::Forward) == cold, "Forward seek changed audio across the buffered suffix");
    require(collect(Start::Rewind) == cold, "Rewind changed audio across the retained suffix");
}

void renderCommands()
{
    auto control = std::make_shared<Control>();
    auto owner = PreparedPlayback::makeLive(5003, extent, producer(control));
    require(owner->prime(0, std::chrono::seconds(4)), "Render-command live fixture did not prime");
    AudioSource peer{10000000, nullptr, nullptr,
        [](void*, std::uint64_t, std::span<float> output) noexcept {
            std::fill(output.begin(), output.end(), .01F);
            return AudioReadResult{output.size()/2, false};
        }};
    RenderCore core(owner->sourceRef(), peer);
    require(core.setPlaying(0, true) && core.setPlaying(1, true) && core.setCueSelected(0, true) &&
            core.setDeckGain(0, .5F) && core.setCrossfader(.25F), "Render fixture controls rejected");
    std::array<float, 512> master{}, cue{};
    auto block = [&] {
        const auto clock = core.frameClock(), peerFrame = core.sourceFrame(1);
        require(core.renderBuses(master, cue) && !core.readFailed(0) && !core.readFailed(1),
                "Renderer rejected live tempo position/state metadata");
        require(core.frameClock() == clock+256 && core.sourceFrame(1) == peerFrame+256,
                "Live processing/buffering interrupted its peer or output clock");
        require(std::ranges::all_of(master, [](float x) { return std::isfinite(x); }) &&
                std::ranges::all_of(cue, [](float x) { return std::isfinite(x); }), "Live tempo emitted nonfinite buses");
    };
    auto advance = [&] {
        const double first = core.sourcePosition(0);
        await([&] { block(); return core.sourcePosition(0) >= first+1024; });
    };
    for (double percent : {6., -6.}) {
        require(core.setTempoPercent(0, percent), "Renderer rejected live BPM change");
        advance();
    }
    require(core.toggleMasterTempo(0) && core.tempoState(0).keyLock, "Renderer rejected live Master Tempo");
    advance();
    require(core.resetTempo(0) && core.tempoState(0).percent == 0 && core.tempoState(0).keyLock,
            "Renderer lost live unity reset or key-lock selection");
    advance();
    require(core.deckGain(0) == .5F && core.crossfader() == .25F && core.isCueSelected(0),
            "Live tempo commands changed manual gain/crossfader/cue controls");
    require(core.setPlaying(0, false), "Live pause rejected");
    const auto paused = core.sourcePosition(0); block();
    require(core.sourcePosition(0) == paused && core.setPlaying(0, true), "Pause consumed raw/processed source time");
    control->allowance.store(0);
    require(core.seek(0, 500000), "Renderer rejected a live processed seek");
    await([&] { return control->target.load() == 500000; });
    const auto starved = core.starvedFrames(0); block();
    require(core.sourcePosition(0) == 500000 && core.isBuffering(0) && core.starvedFrames(0) == starved+256,
            "A live gap advanced source time, became EOF or lost buffering accounting");
    require(core.setPlaying(0, false), "Final live pause rejected");
    owner->stop();
    require(control->exited.load(), "Render-command live owner did not retire its producer");
}

void preservesConfiguredRecovery()
{
    auto control = std::make_shared<Control>();
    AudioResidentHoldRange range;
    range.id = 87; range.inFrame = 0; range.outFrame = 2048;
    range.admittedBytes = 2048 * AudioResidentHoldRange::bytesPerFrame;
    range.provenance = AudioResidentHoldRange::Provenance::DjRange;
    auto owner = PreparedPlayback::makeLive(5002, extent, producer(control), range);
    require(owner->prime(0, std::chrono::seconds(4)), "Recovery fixture did not prime");
    const auto source = owner->sourceRef();
    require(source.tempoControl && source.tempoState && source.tempoState(source.context).supported &&
            source.residentHoldState && source.residentHoldControl,
            "Configured recovery requires tempo alongside its existing hold controls");
    require(source.residentHoldState(source.context).supported &&
            source.residentHoldControl(source.context, AudioResidentHoldCommand::Arm, range.id, 0) &&
            source.residentHoldState(source.context).armed, "Configured recovery range lost its authorization");
    source.setRenderActive(source.context, true);
    std::array<float, 512> output{};
    const auto result = source.read(source.context, 0, output);
    require(result.frames == 256 && !result.failed, "Configured recovery source lost ordinary live playback");
    owner->stop();
    require(control->exited.load(), "Configured recovery owner did not close");
}
struct CloseReference { void operator()(std::FILE* file) const noexcept { if (file) std::fclose(file); } };
struct ResidentReference {
    std::array<std::unique_ptr<std::FILE,CloseReference>,4> files;
    std::unique_ptr<PreparedTempoSource> processor;
    const std::uint64_t frames;
    std::vector<float> period;
    std::size_t offset = 0;
    ResidentReference(std::uint64_t firstFrame,std::uint64_t length,double percent,bool keyLock) : frames(length) {
        std::array<int,4> fds{};
        for(std::size_t role=0;role<4;++role) {
            files[role].reset(std::tmpfile()); require(bool(files[role]),"Recovery reference file failed");
            for(std::uint64_t frame=0;frame<frames;++frame) {
                const std::array<float,2> stereo{sample(role,firstFrame+frame,0),sample(role,firstFrame+frame,1)};
                require(std::fwrite(stereo.data(),sizeof(float),2,files[role].get())==2,"Recovery reference write failed");
            }
            require(!std::fflush(files[role].get()),"Recovery reference flush failed"); fds[role]=fileno(files[role].get());
        }
        processor=std::make_unique<PreparedTempoSource>(fds,frames);
        require(processor->request(0,percent,keyLock,0,frames), "Recovery reference loop request rejected");
        while (processor->loopWraps() < 2) {
            PreparedTempoSource::View view;
            await([&] { view=processor->peek(); return bool(view); });
            require(view.frames && !view.errorCode && !view.terminal, "Recovery reference failed or ended");
            const auto remaining=std::size_t(std::max(1.,std::ceil((double(frames)-view.nominalStart)/view.nominalStep)));
            const auto count=std::min(view.frames,remaining);
            if (processor->loopWraps() == 1)
                period.insert(period.end(),view.leaves[0].begin(),view.leaves[0].begin()+count*2);
            require(processor->consume(count), "Recovery reference prefix consume failed");
        }
        require(!period.empty(), "Independent reference had no second processed period");
        processor->stop();
    }
    void reset() { offset = 0; }
    void compare(std::span<const float> actual) {
        for (const auto sample : actual) {
            const float expected=float(double(period[offset])*.5);
            require(sample==expected,
                    "Processed recovery differs from the warmed selected-stem file-loop period");
            if (++offset == period.size()) offset = 0;
        }
    }
};
void recoveryAtSelectedTempo()
{
    for (const bool keyLock : {false, true}) for (const double percent : {-6., 6.}) {
        auto control = std::make_shared<Control>();
        const std::uint64_t recoveryIn=keyLock ? 1234 : 0;
        AudioResidentHoldRange range{89, recoveryIn, recoveryIn+8192, AudioResidentHoldRange::retainedBytes(8192),
                                     AudioResidentHoldRange::Provenance::DjRange};
        auto owner = PreparedPlayback::makeLive(5004, extent, producer(control), range);
        require(owner->prime(0, std::chrono::seconds(4)), "Selected-tempo recovery did not prime");
        auto source = owner->sourceRef();
        require(source.tempoControl && source.tempoState && source.tempoState(source.context).supported,
                "Configured recovery did not expose a compatible tempo path");
        require(source.setStemGain(source.context, 0, .5F), "Selected recovery stem gain rejected");
        for (std::size_t role = 1; role < 4; ++role)
            require(source.setStemGain(source.context, role, 0.F), "Recovery stem-only selection rejected");
        require(source.tempoControl(source.context, AudioTempoCommand::Set, percent, keyLock, 0),
                "Recovery-configured source rejected its selected BPM/key lock");
        source.setRenderActive(source.context, true);
        double cursor = 0;
        std::array<float, 512> output{};
        while (cursor < 1024) (void)read(source, cursor, output);
        const auto parked = cursor;
        ResidentReference reference(range.inFrame,range.outFrame-range.inFrame,percent,keyLock);
        require(source.residentHoldControl(source.context, AudioResidentHoldCommand::Arm, range.id,
                                          std::uint64_t(cursor)), "Processed recovery arm rejected");
        await([&] { return source.residentHoldState(source.context).ready; });
        require(source.residentHoldControl(source.context, AudioResidentHoldCommand::Enter, range.id,
                                          std::uint64_t(cursor)), "Processed recovery enter rejected");
        const auto epoch = control->epoch.load();
        std::size_t heldFrames = 0;
        while (heldFrames < 20000) {
            const auto part = read(source, cursor, output);
            require(part.frames == output.size()/2 && part.residentHold && part.positionValid &&
                    !part.finished && cursor == parked &&
                    source.residentHoldState(source.context).active,
                    "Processed resident recovery moved the linear cursor or became EOF");
            reference.compare(std::span(output).first(part.frames*2));
            const auto tempo = source.tempoState(source.context);
            require(tempo.active && tempo.percent == percent && tempo.keyLock == keyLock,
                    "Resident recovery reset selected BPM or Master Tempo");
            double energy = 0;
            for (const float value : std::span(output).first(part.frames * 2)) {
                require(std::isfinite(value) && std::abs(value) < .02F,
                        "Recovery emitted invalid audio or restored unwanted stem roles");
                energy += double(value) * value;
            }
            require(energy > 1e-12, "Recovery substituted silence for resident music");
            heldFrames += part.frames;
        }
        require(source.residentHoldControl(source.context, AudioResidentHoldCommand::Exit, range.id,
                                          std::uint64_t(cursor)), "Processed recovery exit rejected");
        await([&] {
            (void)read(source, cursor, output);
            return !source.residentHoldState(source.context).active;
        });
        require(cursor > parked && control->epoch.load() == epoch && source.stemGain(source.context, 0) == .5F,
                "Recovery return repeated separation, lost stem gain or failed to advance");
        require(source.tempoState(source.context).percent == percent &&
                source.tempoState(source.context).keyLock == keyLock, "Return lost selected tempo");
        // A terminal native producer fault must not invalidate accepted
        // resident PCM or restore an unwanted role. Exit remains pending until
        // an actual healthy return is possible; explicit Cancel retains fault.
        require(source.residentHoldControl(source.context, AudioResidentHoldCommand::Arm, range.id,
                                          std::uint64_t(cursor)), "Second processed recovery arm rejected");
        await([&] { return source.residentHoldState(source.context).ready; });
        reference.reset();
        const auto failedAt = cursor;
        control->failure.store(EIO);
        await([&] { return control->exited.load() && source.residentHoldState(source.context).errorCode == EIO; });
        const auto automatic = read(source,cursor,output);
        require(automatic.residentHold && !automatic.failed && cursor==failedAt &&
                source.residentHoldState(source.context).active,
                "Terminal live failure did not automatically enter the armed processed resident range");
        reference.compare(std::span(output).first(automatic.frames*2));
        require(source.residentHoldControl(source.context, AudioResidentHoldCommand::Exit, range.id,
                                          std::uint64_t(cursor)), "Faulted resident exit request rejected");
        for (std::size_t block=0;block<48;++block) {
            const auto part = read(source,cursor,output);
            require(part.frames == output.size()/2 && part.residentHold && !part.failed && cursor == failedAt &&
                    source.residentHoldState(source.context).active && source.residentHoldState(source.context).ready,
                    "Producer failure discarded healthy processed resident audio");
            reference.compare(std::span(output).first(part.frames*2));
        }
        require(source.residentHoldControl(source.context, AudioResidentHoldCommand::Cancel, range.id,
                                          std::uint64_t(cursor)), "Explicit processed recovery cancellation rejected");
        const auto failed = source.read(source.context,std::uint64_t(cursor),output);
        require(failed.failed && !failed.frames && owner->errorCode() == EIO,
                "Cancel concealed the original fault or restarted invalid live output");
        owner->stop();
        require(control->exited.load(), "Processed recovery failed to retire its input producer");
    }
}
void pendingTempoArm()
{
    auto control=std::make_shared<Control>();
    AudioResidentHoldRange range{93,0,4096,AudioResidentHoldRange::retainedBytes(4096),
                                 AudioResidentHoldRange::Provenance::DjRange};
    auto owner=PreparedPlayback::makeLive(5006,extent,producer(control),range);
    require(owner->prime(0,std::chrono::seconds(4)),"Pending-arm fixture did not prime");
    RenderCore core(owner->sourceRef(),{});
    require(core.setTempoPercent(0,6) && core.toggleMasterTempo(0) && core.setPlaying(0,true),
            "Pending tempo setup rejected");
    const auto revision=core.transportRevision(0);
    require(core.residentHoldControl(0,AudioResidentHoldCommand::Arm,range.id,revision),
            "Pending live tempo rejected its recovery arm");
    require(core.residentHoldState(0).armed && core.transportRevision(0)==revision+1,
            "Pending recovery arm lost its acknowledgement/revision");
    require(core.residentHoldControl(0,AudioResidentHoldCommand::Cancel,range.id,core.transportRevision(0)) &&
            !core.residentHoldState(0).armed,"Pending arm cancellation failed");
    owner->stop();require(control->exited.load(),"Pending-arm producer did not retire");
}
void rebuildAndStopDuringRecovery()
{
    for (const bool keyLock : {false,true}) {
        auto control=std::make_shared<Control>();
        AudioResidentHoldRange range{95,0,4096,AudioResidentHoldRange::retainedBytes(4096),
                                     AudioResidentHoldRange::Provenance::DjRange};
        auto owner=PreparedPlayback::makeLive(5007,extent,producer(control),range);
        require(owner->prime(0,std::chrono::seconds(4)),"Held rebuild fixture did not prime");
        auto source=owner->sourceRef();
        const double percent=keyLock ? -6. : 6.;
        require(source.tempoControl(source.context,AudioTempoCommand::Set,percent,keyLock,0),"Held rebuild tempo setup rejected");
        source.setRenderActive(source.context,true);
        double cursor=0;std::array<float,512> output{};
        while(cursor<1024)(void)read(source,cursor,output);
        auto enter=[&] {
            require(source.residentHoldControl(source.context,AudioResidentHoldCommand::Arm,range.id,std::uint64_t(cursor)),
                    "Held rebuild arm rejected");
            await([&]{return source.residentHoldState(source.context).ready;});
            require(source.residentHoldControl(source.context,AudioResidentHoldCommand::Enter,range.id,std::uint64_t(cursor)),
                    "Held rebuild entry rejected");
            require(read(source,cursor,output).residentHold,"Held rebuild did not consume resident audio");
        };
        enter();
        const auto resume=std::uint64_t(cursor);
        require(owner->primeForSession(resume,std::chrono::seconds(4)),"Active processed recovery could not reconstruct");
        source=owner->sourceRef();cursor=double(resume);
        const auto state=source.tempoState(source.context);
        const auto hold=source.residentHoldState(source.context);
        require(state.active && state.percent==percent && state.keyLock==keyLock &&
                hold.rangeId==range.id && !hold.armed && !hold.active,
                "Reconstruction lost selected tempo/range identity or silently restored recovery consent");
        source.setRenderActive(source.context,true);
        (void)read(source,cursor,output);
        enter();
        const auto began=Clock::now();owner->stop();
        require(control->exited.load() && Clock::now()-began<std::chrono::seconds(1),
                "Shutdown failed to join active live/resident processors and producer");
    }
}
void liveTempoRebuildMatchesUninterruptedOutput()
{
    constexpr std::array<float, 4> gains{1.F, .5F, 0.F, .25F};
    for (const bool keyLock : {false, true}) {
        const auto capture = [&](bool rebuild) {
            auto control = std::make_shared<Control>();
            auto owner = PreparedPlayback::makeLive(5111, extent, producer(control));
            require(owner->prime(0, std::chrono::seconds(4)), "Live rebuild owner did not prime");
            auto source = owner->sourceRef();
            const auto setGains = [&] {
                require(owner->configureStemRamps(0), "Live rebuild could not restore gain targets");
                for (std::size_t role = 0; role < gains.size(); ++role)
                    require(source.setStemGain(source.context, role, gains[role]), "Live rebuild rejected a stem target");
            };
            setGains();
            source.setRenderActive(source.context, true);
            require(source.tempoControl(source.context, AudioTempoCommand::Set, 5.123, keyLock, 0),
                    "Live rebuild tempo setup rejected");
            double cursor = 0;
            const auto consume = [&](std::span<float> output) {
                while (!output.empty()) {
                    const auto part = read(source, cursor, output);
                    require(part.positionValid && part.frames <= output.size() / 2, "Live tempo did not advance its nominal clock");
                    output = output.subspan(part.frames * 2);
                }
            };
            std::array<float, 513 * 2> prefix{}, resumed{};
            consume(prefix);
            const auto epoch = control->epoch.load();
            const auto generation = source.tempoState(source.context).generation;
            require(cursor > 513 && cursor != std::floor(cursor), "Rebuild fixture did not reach a fractional position");
            if (rebuild) {
                source.setRenderActive(source.context, false);
                require(owner->resumeForSession(cursor, std::chrono::seconds(4), {}), "Live tempo could not transfer its existing processor");
                source = owner->sourceRef();
                setGains();
                require(owner->configureStemRamps(240), "Live rebuild could not enable stem ramps");
                source.setRenderActive(source.context, true);
            }
            consume(resumed);
            require(control->epoch == epoch && source.tempoState(source.context).generation == generation,
                    "Live rebuild invalidated the provider or processor generation");
            owner->stop();
            return std::pair{cursor, resumed};
        };
        const auto uninterrupted = capture(false);
        require(capture(true) == uninterrupted, "Live route rebuild changed the PCM or fractional clock");
    }
}

void renderTempoContinuation()
{
    std::array<std::unique_ptr<std::FILE,CloseReference>,4> files;
    std::array<int,4> fds{};
    for(std::size_t role=0;role<4;++role) {
        files[role].reset(std::tmpfile());require(bool(files[role]),"Cannot create continuation bank fixture");
        for(std::uint64_t first=0;first<extent;first+=1024) {
            std::array<float,2048> block{};const auto count=std::min<std::uint64_t>(1024,extent-first);
            for(std::size_t f=0;f<count;++f)for(std::size_t channel=0;channel<2;++channel)
                block[f*2+channel]=sample(role,first+f,channel);
            require(std::fwrite(block.data(),sizeof(float),count*2,files[role].get())==count*2,
                    "Cannot write continuation bank fixture");
        }
        require(!std::fflush(files[role].get()),"Cannot flush continuation bank fixture");fds[role]=fileno(files[role].get());
    }
    for(const bool resident : {false,true})for(const bool keyLock : {false,true})for(const double percent : {-6.,6.}) {
        AudioResidentHoldRange range{92,1234,1234+8193,AudioResidentHoldRange::retainedBytes(8193),
            AudioResidentHoldRange::Provenance::DjRange};
        const auto rangeId=resident ? range.id : 0;
        auto control=std::make_shared<Control>();auto owner=PreparedPlayback::makeLive(5007,extent,producer(control),
            resident ? std::optional(range) : std::nullopt);
        require(owner->prime(0,std::chrono::seconds(4)),"Cannot prime live continuation fixture");
        AudioSource peer{10000000,nullptr,nullptr,[](void*,std::uint64_t,std::span<float> pcm)noexcept{
            std::fill(pcm.begin(),pcm.end(),.01F);return AudioReadResult{pcm.size()/2,false};}};
        RenderCore core(owner->sourceRef(),peer);
        require(core.setPlaying(0,true) && core.setPlaying(1,true) && core.setCueSelected(0,true) &&
                core.setDeckGain(0,.5F) && core.setCrossfader(.25F) &&
                core.setTempoPercent(0,percent) && (!keyLock || core.toggleMasterTempo(0)),
                "Cannot select continuation transport/mix mode");
        require(core.setStemGain(0,0,.5F),"Cannot select continuation drums");
        for(std::size_t role=1;role<4;++role)require(core.setStemGain(0,role,0),"Cannot mute unwanted continuation stem");
        std::array<float,514> master{},cue{};
        auto render=[&](std::size_t frames=257){const auto clock=core.frameClock(),peerFrame=core.sourceFrame(1);
            require(core.renderBuses(std::span(master).first(frames*2),std::span(cue).first(frames*2)) &&
                    core.frameClock()==clock+frames && core.sourceFrame(1)==peerFrame+frames,
                    "Continuation disturbed peer/output clocks");};
        await([&]{render();return core.sourcePosition(0)>512 && core.tempoState(0).appliedPercent==percent;});
        if(resident) {
            require(core.residentHoldControl(0,AudioResidentHoldCommand::Arm,range.id,core.transportRevision(0)),
                    "Cannot arm processed continuation recovery");
            await([&]{return core.residentHoldState(0).ready;});
            require(core.residentHoldControl(0,AudioResidentHoldCommand::Enter,range.id,core.transportRevision(0)),
                    "Cannot enter processed continuation recovery");
        }
        control->failure.store(EIO);await([&]{return control->exited.load();});render();
        const auto position=core.sourcePosition(0);
        require(position!=std::floor(position),"Continuation fixture did not retain a fractional source position");
        PreparedPlayback candidate(fds,extent);
        const auto previous = core.tempoState(0);
        const auto oldRevision = core.transportRevision(0);
        if (resident) {
            require(!core.toggleMasterTempo(0) && core.transportRevision(0) == oldRevision,
                    "An audible resident loop accepted a mode change");
        } else {
            require(owner->errorCode() == EIO && previous.active && previous.percent == percent &&
                    candidate.primeContinuation(position, previous, std::chrono::seconds(2)),
                    "Cannot stage the old-mode candidate for the failed processed source");
            require(core.toggleMasterTempo(0),
                    "A failed processed live reader rejected its same-speed Master Tempo selection");
            const auto selected = core.tempoState(0);
            require(selected.keyLock != previous.keyLock && selected.percent == percent &&
                    selected.generation == previous.generation && core.sourcePosition(0) == position &&
                    core.transportRevision(0) == oldRevision + 1 && owner->errorCode() == EIO &&
                    !core.setTempoPercent(0, -percent),
                    "The failed reader changed speed, moved, or restarted while selecting Master Tempo");
            require(core.continuationStatus(0,candidate.sourceRef(),position,oldRevision) ==
                        RenderCore::ContinuationStatus::Invalid &&
                    core.continuationStatus(0,candidate.sourceRef(),position,core.transportRevision(0)) ==
                        RenderCore::ContinuationStatus::Invalid && candidate.primedForContinuation(position),
                    "The old-mode prime survived the transport revision or key-lock validation");
            render();
            require(core.sourcePosition(0) == position && core.tempoState(0).keyLock == selected.keyLock &&
                    owner->errorCode() == EIO,
                    "The failed processor resumed or lost the user's selection before the saved bank");
        }
        const auto revision=core.transportRevision(0);
        const auto mode=core.tempoState(0);
        for(const bool wrongKeyLock : {false,true}) {
            auto mismatch=mode;
            if(wrongKeyLock)mismatch.keyLock=!mode.keyLock;
            else mismatch.percent=-mode.percent;
            require(candidate.primeContinuation(position,mismatch,std::chrono::seconds(2)),
                    "Cannot prime mismatched continuation fixture");
            require(core.continuationStatus(0,candidate.sourceRef(),position,revision,rangeId)==RenderCore::ContinuationStatus::Invalid &&
                    core.sourcePosition(0)==position && core.transportRevision(0)==revision &&
                    candidate.primedForContinuation(position),
                    "A prepared bank with another BPM or Master Tempo setting changed the live deck");
        }
        require(candidate.primeContinuation(position,mode,std::chrono::seconds(2)) &&
                candidate.primedForContinuation(position),"Cannot prime tempo-matched continuation bank");
        auto source=candidate.sourceRef();
        require(core.continuationStatus(0,source,position+.125,revision,rangeId)==RenderCore::ContinuationStatus::Invalid &&
                core.continuationStatus(0,source,position,revision+1,rangeId)==RenderCore::ContinuationStatus::Invalid,
                "Stale continuation ticket was accepted");
        require(core.continuationPrefixFrames(RenderCore::deckCount,257)==0 &&
                core.continuationPrefixFrames(0,0)==0,"Invalid recovery prefix request returned audio frames");
        if(resident) {
            require(core.continuationStatus(0,source,position,revision,rangeId)==RenderCore::ContinuationStatus::WaitingForHoldOut,
                    "Processed recovery continuation did not wait for its output boundary");
            await([&]{
                const auto before=core.residentHoldState(0);
                if(before.audibleFrame==before.outFrame)return true;
                const auto count=core.continuationPrefixFrames(0,257);
                require(count>0 && count<=257,"Processed recovery produced an invalid output prefix");
                render(count);
                const auto after=core.residentHoldState(0);
                require(after.active && after.audibleFrame>=before.audibleFrame &&
                        after.audibleFrame<=after.outFrame && core.sourcePosition(0)==position &&
                        candidate.primedForContinuation(position),
                        "Recovery passed OUT or consumed the candidate inside a purported safe output prefix");
                return after.audibleFrame==after.outFrame;
            });
            require(core.continuationPrefixFrames(0,257)==0,"Processed OUT sentinel allowed another old-source read");
        } else require(core.continuationPrefixFrames(0,257)==0,"Unconfigured recovery invented an output boundary");
        require(core.continuationStatus(0,source,position,revision,rangeId)==RenderCore::ContinuationStatus::Ready &&
                candidate.copyStemMixStateFrom(*owner) && core.continueSource(0,source,position,revision,rangeId),
                "Tempo-aware prepared handoff rejected a matching fractional cursor");
        require(core.sourcePosition(0)==position && core.transportRevision(0)==revision+1 &&
                core.tempoState(0).active && core.tempoState(0).percent==percent &&
                core.tempoState(0).keyLock==mode.keyLock && core.deckGain(0)==.5F && core.crossfader()==.25F &&
                core.isCueSelected(0) && source.stemGain(source.context,0)==.5F,
                "Prepared handoff changed position, mode or manual mixer state");
        for(std::size_t role=1;role<4;++role)require(source.stemGain(source.context,role)==0,
                "Prepared handoff restored an unwanted stem role");
        for(std::size_t block=0;block<8;++block){render();require(!candidate.errorCode(),"Prepared handoff source failed");}
        require(core.sourcePosition(0)>position && !candidate.primedForContinuation(position),
                "Prepared handoff failed to consume its primed output");
        candidate.stop();owner->stop();require(control->exited.load(),"Retired continuation producer remained live");
    }
}

void renderProcessedRecovery()
{
    for (const bool keyLock : {false,true}) {
        auto control = std::make_shared<Control>();
        AudioResidentHoldRange range{91,0,4096,AudioResidentHoldRange::retainedBytes(4096),
                                     AudioResidentHoldRange::Provenance::DjRange};
        auto owner = PreparedPlayback::makeLive(5005,extent,producer(control),range);
        require(owner->prime(0,std::chrono::seconds(4)), "Rendered processed recovery did not prime");
        AudioSource peer{10000000,nullptr,nullptr,
            [](void*,std::uint64_t,std::span<float> output) noexcept {
                std::fill(output.begin(),output.end(),.01F); return AudioReadResult{output.size()/2,false};
            }};
        RenderCore core(owner->sourceRef(),peer);
        require(core.setPlaying(0,true) && core.setPlaying(1,true) && core.setCueSelected(0,true) &&
                core.setDeckGain(0,.5F) && core.setCrossfader(.25F), "Processed recovery mix setup rejected");
        const double percent = keyLock ? -6. : 6.;
        require(core.setTempoPercent(0,percent) && (!keyLock || core.toggleMasterTempo(0)),
                "Rendered recovery tempo selection rejected");
        std::array<float,512> master{},cue{};
        auto block = [&] {
            const auto clock = core.frameClock(),beforePeer = core.sourceFrame(1);
            require(core.renderBuses(master,cue) && !core.readFailed(0) && !core.readFailed(1),
                    "RenderCore rejected processed resident metadata or audio");
            require(core.frameClock() == clock+256 && core.sourceFrame(1) == beforePeer+256,
                    "Processed recovery interrupted peer/output clocks");
            require(std::ranges::all_of(master,[](float x){return std::isfinite(x);}) &&
                    std::ranges::all_of(cue,[](float x){return std::isfinite(x);}), "Processed recovery emitted nonfinite buses");
        };
        await([&] { block(); return core.sourcePosition(0)>1024 &&
            core.tempoState(0).appliedPercent == percent; });
        require(core.residentHoldControl(0,AudioResidentHoldCommand::Arm,range.id,core.transportRevision(0)),
                "Rendered processed arm rejected");
        await([&] { return core.residentHoldState(0).ready; });
        require(core.residentHoldControl(0,AudioResidentHoldCommand::Enter,range.id,core.transportRevision(0)),
                "Rendered processed entry rejected");
        const auto parked = core.sourcePosition(0);
        const auto revision = core.transportRevision(0);
        require(!core.setTempoPercent(0,-percent) && core.sourcePosition(0)==parked &&
                core.transportRevision(0)==revision && core.tempoState(0).percent==percent,
                "An unsupported held tempo edit partially changed playback");
        for (std::size_t i=0;i<80;++i) {
            block();
            require(core.sourcePosition(0)==parked && core.residentHoldState(0).active,
                    "Rendered resident music advanced or lost the parked fractional cursor");
        }
        require(core.residentHoldControl(0,AudioResidentHoldCommand::Exit,range.id,core.transportRevision(0)),
                "Rendered processed exit rejected");
        await([&] { block(); return !core.residentHoldState(0).active; });
        require(core.sourcePosition(0)>parked && core.tempoState(0).percent==percent &&
                core.tempoState(0).keyLock==keyLock && core.deckGain(0)==.5F &&
                core.crossfader()==.25F && core.isCueSelected(0), "Rendered return changed tempo or manual mix state");
        owner->stop(); require(control->exited.load(), "Rendered recovery producer did not retire");
    }
}
}
int main(int argc, char** argv)
{
    try {
        if (argc == 2 && std::string_view(argv[1]) == "--opening-replay") {
            cachedOpeningPlaysWhileTheLiveSuffixIsBlocked();
            std::cout << "Live opening replay passed with immediate and delayed Master Tempo\n";
            return 0;
        }
        if (argc == 2 && std::string_view(argv[1]) == "--opening-suffix-edit") {
            openingTempoEditRetainsPendingSuffix();
            return 0;
        }
        if (argc == 2 && std::string_view(argv[1]) == "--repeat-processed-seek") {
            repeatedProcessedSeekKeepsItsPendingGeneration();
            std::cout << "Processed seek coalescing and explicit retry passed\n";
            return 0;
        }
        if (argc == 2 && std::string_view(argv[1]) == "--buffered-forward-seek") {
            bufferedForwardSeekKeepsTheProcessedReserve();
            seekIntoOpeningKeepsBufferedSuffix();
            return 0;
        }
        require(argc == 1, "Unknown live tempo test case");
        pendingTempoArm();
        liveControls();
        failedLiveSourceAcceptsUnityMasterTempo();
        openingTempoEditRetainsPendingSuffix();
        repeatedProcessedSeekKeepsItsPendingGeneration();
        coldSeekRetainsItsAudibleReserve();
        bufferedForwardSeekKeepsTheProcessedReserve();
        seekIntoOpeningKeepsBufferedSuffix();
        renderCommands();
        preservesConfiguredRecovery();
        recoveryAtSelectedTempo();
        rebuildAndStopDuringRecovery();
        liveTempoRebuildMatchesUninterruptedOutput();
        renderProcessedRecovery();
        renderTempoContinuation();
        std::cout << "Live tempo source-clock, gains, seeks, reconstruction and cancellation passed\n";
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
