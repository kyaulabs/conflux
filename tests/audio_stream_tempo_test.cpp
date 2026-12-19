// SPDX-License-Identifier: AGPL-3.0-or-later
#include "audio/PreparedTempoSource.hpp"
#include "audio/StemBankSource.hpp"
#include <algorithm>
#include <array>
#include <memory>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <functional>
#include <iostream>
#include <stdexcept>
#include <thread>
#include <vector>
using namespace conflux::audio;
namespace {
using Clock = std::chrono::steady_clock;
void require(bool value, const char* message) { if (!value) throw std::runtime_error(message); }
void await(const std::function<bool()>& condition)
{
    const auto end = Clock::now() + std::chrono::seconds(5);
    while (!condition()) {
        require(Clock::now() < end, "Stream worker did not reach the expected boundary");
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }
}
struct Input {
    std::uint64_t frames = 48000, failAfterFrame = 0;
    std::size_t leaves = 4, maximumRead = 1024;
    std::atomic<std::uint64_t> available{0}, calls{0}, services{0}, emptyReads{0};
    std::atomic<int> fault{0};
    std::atomic<bool> gateAfterFinalInput{false}, finalInputRead{false};
    std::atomic<std::uint64_t> tailStep{0}, releasedTailStep{0};
    const std::thread::id caller = std::this_thread::get_id();
    std::atomic<bool> wrongThread{false}, pauseWorker{false}, workerPaused{false};
    static float sample(std::uint64_t frame, std::size_t leaf, std::size_t channel)
    {
        return float(.06 * (leaf + 1) * std::sin((frame + 13 * leaf + 29 * channel) * .017));
    }
    PreparedTempoSource::StreamInput descriptor()
    {
        return {frames, leaves, this,
            [](void* context, std::uint64_t generation, std::uint64_t first, std::span<float> output) noexcept {
                auto& self = *static_cast<Input*>(context);
                self.calls.fetch_add(1);
                if (std::this_thread::get_id() == self.caller) self.wrongThread.store(true);
                if (!generation || first > self.frames) return AudioReadResult{0, true};
                const auto wanted = output.size() / (self.leaves * 2);
                if (self.fault.load() == 1) return AudioReadResult{wanted + 1, false};
                if (self.fault.load() == 2) return AudioReadResult{0, false, false, 0, true};
                if (self.fault.load() == 3) return AudioReadResult{0, true};
                if (self.fault.load() == 5) return AudioReadResult{1, false}; // Unwritten advertised sample.
                if (self.fault.load() == 6) return AudioReadResult{0, false, true, 0};
                if (self.failAfterFrame && first >= self.failAfterFrame) return AudioReadResult{0, true};
                const auto end = std::min({self.frames, self.available.load(),
                    self.failAfterFrame ? self.failAfterFrame : self.frames});
                const auto count = first < end ? std::min<std::uint64_t>({wanted, end - first, self.maximumRead}) : 0;
                if (!count) self.emptyReads.fetch_add(1);
                for (std::size_t f = 0; f < count; ++f)
                    for (std::size_t leaf = 0; leaf < self.leaves; ++leaf)
                        for (std::size_t channel = 0; channel < 2; ++channel)
                            output[f * self.leaves * 2 + leaf * 2 + channel] = sample(first + f, leaf, channel);
                if (self.fault.load() == 4 && count) output[0] = NAN;
                if (count && first + count == self.frames) self.finalInputRead.store(true);
                return AudioReadResult{std::size_t(count), false};
            },
            [](const void*) noexcept { return 0; },
            [](void* context) noexcept {
                auto& self = *static_cast<Input*>(context);
                self.services.fetch_add(1);
                if (std::this_thread::get_id() == self.caller) self.wrongThread.store(true);
                if (self.gateAfterFinalInput.load() && self.finalInputRead.load()) {
                    const auto step = ++self.tailStep;
                    while (self.gateAfterFinalInput.load() && self.releasedTailStep.load() < step)
                        std::this_thread::sleep_for(std::chrono::microseconds(100));
                }
                if (self.pauseWorker.load()) {
                    self.workerPaused.store(true);
                    while (self.pauseWorker.load())
                        std::this_thread::sleep_for(std::chrono::microseconds(100));
                    self.workerPaused.store(false);
                }
            }};
    }
};
PreparedTempoSource::View next(PreparedTempoSource& source)
{
    PreparedTempoSource::View view;
    await([&] { view = source.peek(); return bool(view); });
    return view;
}
void exact(const PreparedTempoSource::View& view, std::uint64_t first)
{
    require(view.frames && !view.errorCode && !view.terminal && view.nominalStart == double(first),
            "Unity stream packet lost its source position");
    for (std::size_t leaf = 0; leaf < view.leafCount; ++leaf)
        for (std::size_t f = 0; f < view.frames; ++f)
            for (std::size_t channel = 0; channel < 2; ++channel)
                require(view.leaves[leaf][f * 2 + channel] == Input::sample(first + f, leaf, channel),
                        "Unity streaming changed, reordered or substituted source PCM");
}
void rawStemInput()
{
    std::array<std::array<float, 16>, 4> pcm{};
    std::array<AudioSource, 4> descriptors{};
    for (std::size_t leaf = 0; leaf < 4; ++leaf) {
        std::fill(pcm[leaf].begin(), pcm[leaf].end(), float(leaf + 1));
        descriptors[leaf] = AudioSource::fromMemory(pcm[leaf]);
    }
    StemBankSource bank(descriptors);
    for (std::size_t leaf = 1; leaf < 4; ++leaf) require(bank.setGain(leaf, 0), "Initial stem mute rejected");
    require(bank.configureRamps(4) && bank.setGain(0, 0), "Stem ramp setup rejected");
    std::array<float, 16> packed{};
    const auto raw = bank.readUnmixed(0, packed);
    require(raw.frames == 2 && !raw.failed && bank.sourceFrame() == 2, "Raw stem input did not commit a common prefix");
    std::array<std::array<float, 4>, 4> leaves{};
    std::array<std::span<const float>, 4> views{};
    for (std::size_t leaf = 0; leaf < 4; ++leaf) {
        views[leaf] = leaves[leaf];
        for (std::size_t frame = 0; frame < 2; ++frame)
            for (std::size_t channel = 0; channel < 2; ++channel) {
                const auto value = packed[frame * 8 + leaf * 2 + channel];
                require(value == float(leaf + 1), "Raw DSP input applied a gain or reordered stems/channels");
                leaves[leaf][frame * 2 + channel] = value;
            }
    }
    std::array<float, 4> mixed{};
    require(bank.readCached(views, 0, mixed).frames == 2 && mixed[0] == .75F && mixed[2] == .5F,
            "Input prefetch advanced the render-owned stem ramp");
    require(bank.seekInput(0) && bank.readUnmixed(0, std::span(packed).first(8)).frames == 1,
            "Raw generation seek failed");
    require(bank.readCached(views, 0, std::span(mixed).first(2)).frames == 1 && mixed[0] == .25F,
            "Raw seek reset or advanced the render-owned stem ramp");
    require(!bank.seekInput(9) && bank.sourceFrame() == 1, "Invalid raw seek changed input state");
    const auto cursor = bank.sourceFrame();
    require(bank.readUnmixed(3, packed).failed && bank.sourceFrame() == cursor,
            "Wrong raw cursor implicitly sought or consumed input");
    require(bank.readUnmixed(cursor, std::span(packed).first(7)).failed && bank.sourceFrame() == cursor,
            "Partial four-stem frame changed input state");
}
PreparedTempoSource::View preparedNext(PreparedTempoSource& source)
{
    PreparedTempoSource::View view;
    await([&] { view = source.peekPrepared(); return bool(view); });
    return view;
}
void preparedStartup()
{
    Input input; input.leaves = 1; input.available.store(PreparedTempoSource::blockFrames);
    PreparedTempoSource source(input.descriptor());
    require(source.request(0, 0, false), "Prepared startup request rejected");
    auto view = next(source); exact(view, 0);
    require(view.frames == PreparedTempoSource::blockFrames && !source.peekPrepared() &&
                source.nominalPosition() == 0.,
            "One available packet prematurely qualified playback or advanced its cursor");
    input.available.store(PreparedTempoSource::slotCount * PreparedTempoSource::blockFrames);
    view = preparedNext(source); exact(view, 0);
    require(source.consume(512), "Prepared partial consume rejected");
    view = source.peekPrepared(); exact(view, 512);
    require(view.frames == 512 && source.nominalPosition() == 512. && source.consume(512),
            "Prepared partial read lost its exact source prefix");
    // No further input is available. A consumed slot leaves a shorter queue;
    // playback must continue without requiring another startup fill.
    view = source.peekPrepared(); exact(view, 1024);
    require(view.frames == PreparedTempoSource::blockFrames,
            "Prepared playback tried to reprime after startup consumption");
    input.available.store(PreparedTempoSource::blockFrames);
    const auto oldGeneration = source.generation();
    require(source.request(0, 0, false) && source.generation() != oldGeneration,
            "Prepared generation restart rejected");
    view = next(source); exact(view, 0);
    require(!source.peekPrepared() && source.nominalPosition() == 0.,
            "New generation reused an old startup proof");
    require(source.cancel() && !source.peekPrepared(), "Cancel retained a prepared view");
    source.stop();
    require(!source.peekPrepared() && !input.wrongThread.load(),
            "Prepared startup borrowed stopped PCM or performed input on the render owner");
}
// A full queue must retain useful audio time even when DSP returns small
// fragments. Interrupt the input during startup, then freeze the worker
// after prefill and consume the full reserve in callback-sized reads.
void preparedDspReserve(bool keyLock)
{
    constexpr auto protectedFrames = PreparedTempoSource::slotCount * PreparedTempoSource::blockFrames;
    Input input; input.available.store(protectedFrames); input.maximumRead = 37;
    auto stream = input.descriptor();
    stream.reservePending = [](const void* context, std::uint64_t) noexcept {
        const auto& provider = *static_cast<const Input*>(context);
        return provider.available.load() < provider.frames;
    };
    PreparedTempoSource source(stream);
    struct Resume { Input& input; ~Resume() { input.pauseWorker.store(false); } } resume{input};
    require(source.request(0, 6., keyLock), "Processed reserve request rejected");
    await([&] { return input.emptyReads.load() >= 3 || source.peekPrepared(); });
    require(!source.peekPrepared() && source.nominalPosition() == 0.,
            "An interrupted input qualified a short processed reserve");
    input.available.store(input.frames);
    (void)preparedNext(source);
    input.pauseWorker.store(true);
    await([&] { return input.workerPaused.load(); });
    std::size_t consumed = 0;
    while (consumed < protectedFrames) {
        const auto wanted = std::min<std::size_t>(256, protectedFrames-consumed);
        std::size_t copied = 0;
        while (copied < wanted) {
            const auto view = source.peekPrepared();
            require(bool(view) && view.frames && !view.errorCode && !view.terminal,
                    "An input gap left a partial startup block in the processed reserve");
            const auto count = std::min(wanted-copied, view.frames);
            for (std::size_t leaf=0; leaf<view.leafCount; ++leaf)
                for (float value : view.leaves[leaf].first(count*2))
                    require(std::isfinite(value), "Processed reserve supplied invalid PCM");
            require(source.consume(count), "Processed reserve consume rejected");
            copied += count;
        }
        consumed += copied;
    }
    require(std::abs(source.nominalPosition()-double(protectedFrames)*1.06)<1e-6,
            "Buffered DSP reserve changed the consumed source clock");
    input.pauseWorker.store(false);
    source.stop();
}
void liveDspSteadyReserve()
{
    Input input;
    input.frames = 128000;
    input.available.store(input.frames);
    PreparedTempoSource source(input.descriptor());
    struct Resume { Input& input; ~Resume() { input.pauseWorker.store(false); } } resume{input};
    constexpr auto startupFrames = PreparedTempoSource::slotCount * PreparedTempoSource::blockFrames;
    constexpr auto steadyFrames = 12 * PreparedTempoSource::blockFrames;

    auto freezeFilledWorker = [&] {
        auto reads = input.calls.load();
        auto services = input.services.load();
        // The full worker keeps servicing the provider without reading ahead.
        await([&] {
            const auto currentReads = input.calls.load();
            const auto currentServices = input.services.load();
            if (currentReads != reads) {
                reads = currentReads;
                services = currentServices;
            }
            return currentServices - services >= 8;
        });
        input.pauseWorker.store(true);
        await([&] { return input.workerPaused.load(); });
    };
    auto resumeWorker = [&] {
        input.pauseWorker.store(false);
        await([&] { return !input.workerPaused.load(); });
    };
    auto drainReserve = [&](std::uint64_t generation) {
        const auto start = source.nominalPosition();
        std::size_t frames = 0;
        while (const auto view = source.peekPrepared()) {
            require(view.generation == generation && view.frames && !view.terminal && !view.errorCode,
                    "Live reserve returned stale PCM, EOF or an error");
            const auto count = std::min<std::size_t>(256, view.frames);
            require(source.consume(count), "Live reserve rejected a callback-sized read");
            frames += count;
        }
        require(std::abs(source.nominalPosition() - start - static_cast<double>(frames) * 1.06) < 1e-6,
                "Live reserve changed the nominal tempo clock");
        return frames;
    };

    require(source.request(0, 6., true), "Live start rejected");
    const auto first = preparedNext(source);
    freezeFilledWorker();
    require(drainReserve(first.generation) == startupFrames, "Live startup prefilled beyond eight blocks");

    require(source.request(0, 6., true), "Live restart rejected");
    resumeWorker();
    const auto playing = preparedNext(source);
    require(playing.generation != first.generation && playing.frames == PreparedTempoSource::blockFrames &&
                source.consume(playing.frames), "Live restart failed to retire the first output block");
    freezeFilledWorker();
    require(drainReserve(playing.generation) == steadyFrames,
            "Steady live Master Tempo did not retain twelve blocks during a worker stall");

    resumeWorker();
    (void)preparedNext(source);
    freezeFilledWorker();
    require(source.request(48000, 6., true) && !source.peekPrepared(),
            "Live seek exposed queued audio from the previous generation");
    resumeWorker();
    const auto sought = preparedNext(source);
    require(sought.generation != playing.generation && sought.nominalStart == 48000.,
            "Live seek did not start at its requested source frame");
    freezeFilledWorker();
    require(drainReserve(sought.generation) == startupFrames, "Live seek prefilled beyond the startup reserve");
}
void readyPrefixAtLowReserve(std::size_t remainingSlots)
{
    constexpr auto reserve = PreparedTempoSource::slotCount * PreparedTempoSource::blockFrames;
    constexpr std::size_t readyFrames = 128;
    Input input;
    input.available.store(reserve + readyFrames);
    struct ReadBarriers {
        PreparedTempoSource::StreamInput input;
        std::atomic<unsigned> entered{0}, released{0};
    } barriers{input.descriptor()};
    PreparedTempoSource source({input.frames, input.leaves, &barriers,
        [](void* context, std::uint64_t generation, std::uint64_t frame, std::span<float> output) noexcept {
            auto& gates = *static_cast<ReadBarriers*>(context);
            const unsigned barrier = frame == reserve ? 1 : frame == reserve + readyFrames ? 2 : 0;
            if (barrier) {
                gates.entered.store(barrier);
                while (gates.released.load() < barrier)
                    std::this_thread::sleep_for(std::chrono::microseconds(100));
            }
            return gates.input.read(gates.input.context, generation, frame, output);
        }, [](const void*) noexcept { return 0; }});
    struct ReleaseOnExit {
        ReadBarriers& barriers;
        ~ReleaseOnExit() { barriers.released.store(2); }
    } release{barriers};

    require(source.request(0, 0, false), "Drained reserve request rejected");
    (void)preparedNext(source);
    const auto firstRetained = reserve - remainingSlots * PreparedTempoSource::blockFrames;
    for (std::size_t first = 0; first < firstRetained; first += PreparedTempoSource::blockFrames) {
        const auto view = source.peekPrepared();
        require(view.frames == PreparedTempoSource::blockFrames, "Initial reserve was fragmented");
        exact(view, first);
        require(source.consume(view.frames), "Cannot drain the initial reserve");
    }
    // Pause the worker at the next input boundary after it has processed a
    // short prefix. Playback must be able to use that PCM while input waits.
    await([&] { return barriers.entered.load() == 1; });
    require(bool(source.peekPrepared()) == (remainingSlots != 0), "Unexpected active reserve depth");
    barriers.released.store(1);
    await([&] { return barriers.entered.load() == 2; });
    for (std::size_t first = firstRetained; first < reserve; first += PreparedTempoSource::blockFrames) {
        const auto packet = source.peekPrepared();
        require(packet.frames == PreparedTempoSource::blockFrames, "Retained reserve was fragmented");
        exact(packet, first);
        if (first + packet.frames == reserve) {
            constexpr std::size_t suffix = 64;
            require(source.consume(packet.frames - suffix), "Cannot drain the continuous block prefix");
            const auto cursor = source.nominalPosition();
            require(source.canReadPreparedLinear(suffix + readyFrames) &&
                    !source.canReadPreparedLinear(suffix + readyFrames + 1) &&
                    source.nominalPosition() == cursor,
                    "Readiness did not add the current slot remainder and the fragmented next slot");
            require(source.consume(suffix), "Cannot drain the continuous block suffix");
        } else require(source.consume(packet.frames), "Cannot drain the retained reserve");
    }
    const auto view = source.peekPrepared();
    require(view.frames == readyFrames, "Ready prefix withheld when the active queue ran low");
    exact(view, reserve);
    require(source.canReadPreparedLinear(readyFrames) && !source.canReadPreparedLinear(readyFrames + 1) &&
            source.nominalPosition() == double(reserve),
            "Linear readiness counted missing PCM or consumed the fragment");
    require(source.consume(view.frames) && !source.peekPrepared() && !source.canReadPreparedLinear(1),
            "Ready prefix was duplicated");
}
void preparedTerminal()
{
    Input shortInput; shortInput.frames = 31; shortInput.leaves = 1; shortInput.available.store(31);
    PreparedTempoSource shortSource(shortInput.descriptor());
    require(shortSource.request(0, 0, false), "Short prepared request rejected");
    auto view = preparedNext(shortSource); exact(view, 0);
    require(view.frames == 31 && !view.terminal &&
            shortSource.canReadPreparedLinear(PreparedTempoSource::blockFrames) &&
            shortSource.nominalPosition() == 0 && shortSource.consume(31),
            "A short source was stranded waiting for a full startup queue");
    view = preparedNext(shortSource);
    require(view.terminal && !view.frames && shortSource.consume(0) && shortSource.status().finished,
            "Short prepared EOF was lost or consumed before its audio");
    require(shortSource.request(31, 0, false), "Exact prepared EOF request rejected");
    view = preparedNext(shortSource);
    require(view.terminal && !view.frames &&
            !shortSource.canReadPreparedLinear(PreparedTempoSource::blockFrames) &&
            shortSource.consume(0) && shortSource.status().finished,
            "An empty EOF counted as returnable PCM or waited for a full startup queue");
    shortSource.stop();

    Input partialFailure; partialFailure.leaves = 1; partialFailure.maximumRead = 37;
    partialFailure.failAfterFrame = 333; partialFailure.available.store(partialFailure.frames);
    PreparedTempoSource partial(partialFailure.descriptor());
    require(partial.request(0, 0, false), "Partial failure request rejected");
    std::uint64_t prefix = 0;
    for (;;) {
        view = preparedNext(partial);
        if (view.errorCode) {
            require(!view.frames && !view.terminal && view.errorCode == EIO && partial.consume(0),
                    "Partial-prefix failure was hidden or became successful EOF");
            break;
        }
        exact(view, prefix); prefix += view.frames;
        require(partial.consume(view.frames), "Valid prefix before error was not consumable");
    }
    require(prefix == 333 && !partial.status().finished && partial.errorCode() == EIO,
            "Worker error discarded a partially packed valid source prefix");
    partial.stop();

    Input broken; broken.leaves = 1; broken.available.store(PreparedTempoSource::blockFrames);
    PreparedTempoSource faulty(broken.descriptor());
    require(faulty.request(0, 0, false), "Prepared failure setup rejected");
    view = next(faulty); exact(view, 0);
    require(!faulty.peekPrepared(), "Failure fixture unexpectedly prefilled");
    broken.fault.store(3);
    await([&] { return faulty.errorCode() == EIO && bool(faulty.peekPrepared()); });
    view = faulty.peekPrepared(); exact(view, 0);
    require(view.frames == PreparedTempoSource::blockFrames && faulty.consume(view.frames),
            "A startup error discarded an already queued valid prefix");
    view = preparedNext(faulty);
    require(view.errorCode == EIO && !view.terminal && !view.frames && !faulty.canReadPreparedLinear(1) &&
                faulty.consume(0) && !faulty.status().finished && faulty.errorCode() == EIO,
            "Startup failure was hidden or reported as successful EOF");
    faulty.stop();
}
void gaps()
{
    Input input; input.frames = 17009;
    PreparedTempoSource source(input.descriptor());
    require(source.request(0, 0, false), "Stream request rejected");
    await([&] { return input.calls.load() >= 3; });
    require(!source.peek() && !source.status().finished && !source.errorCode() && source.nominalPosition() == 0,
            "Initial unavailable input changed transport or reported EOF/error");
    input.available.store(333);
    auto view = next(source); exact(view, 0);
    require(view.frames == 333 && source.consume(view.frames), "Partial live prefix was not delivered exactly");
    const auto calls = input.calls.load();
    await([&] { return input.calls.load() >= calls + 3; });
    require(!source.peek() && source.nominalPosition() == 333 && !source.status().finished && !source.errorCode(),
            "A temporary input gap flushed or advanced the stream");
    input.available.store(input.frames);
    std::uint64_t cursor = 333;
    for (;;) {
        view = next(source);
        if (view.terminal) { require(source.consume(0), "EOF marker rejected"); break; }
        exact(view, cursor); cursor += view.frames;
        require(source.consume(view.frames), "Contiguous stream packet rejected");
    }
    require(cursor == input.frames && source.status().finished && !input.wrongThread.load(),
            "Complete source extent or off-callback input ownership was lost");
    const auto service = input.services.load();
    await([&] { return input.services.load() >= service + 3; });
    require(source.nominalPosition() == double(input.frames) && source.status().finished,
            "Finished-stream activity service changed transport");
}
void outputRevisionAcrossGap()
{
    Input input;input.available.store(16384);
    PreparedTempoSource source(input.descriptor());
    require(source.request(0,6,false) && source.outputConfigurationCurrent(),
            "A fresh generation was confused with queued older control revisions");
    require(source.requestSpeed(-6) && !source.outputConfigurationCurrent(),
            "A pending speed revision was mistaken for current queued output");
    await([&] {
        const auto view=source.peek();
        if(view.frames)require(source.consume(view.frames),"Revision reference consume failed");
        return source.outputConfigurationCurrent();
    });
    const auto emptyReads=input.emptyReads.load();
    await([&] {
        const auto view=source.peek();
        if(view.frames)require(source.consume(view.frames),"Gap revision drain failed");
        return input.emptyReads.load()>=emptyReads+3 && !source.peek();
    });
    require(source.status().pending && source.outputConfigurationCurrent(),
            "A missing raw suffix revoked an already-applied output configuration");
    require(source.cancel() && !source.outputConfigurationCurrent(),"Cancelled output remained current");
    source.stop();require(!source.outputConfigurationCurrent(),"Stopped output remained current");
}
void seekAndCancel()
{
    Input input;
    PreparedTempoSource source(input.descriptor());
    require(source.request(0, 0, false), "Gap request rejected");
    await([&] { return input.calls.load() >= 2; });
    const auto old = source.generation();
    require(source.request(12345, 0, false) && source.generation() != old, "Seek did not change generation");
    input.available.store(input.frames);
    auto view = next(source); exact(view, 12345);
    require(source.request(4567, 0, false), "Seek with borrowed stale output rejected");
    view = next(source); exact(view, 4567);
    require(source.cancel() && !source.peek() && !source.status().active, "Cancellation retained stale output");
    input.available.store(0);
    require(source.request(0, 0, false), "Gap restart rejected");
    const auto before = input.calls.load(); await([&] { return input.calls.load() > before; });
    const auto begin = Clock::now(); source.stop();
    require(Clock::now() - begin < std::chrono::seconds(1), "Missing input prevented worker shutdown");
}
void malformed()
{
    for (int fault : {1, 2, 3, 4, 5, 6}) {
        Input input; input.available.store(input.frames); input.fault.store(fault);
        PreparedTempoSource source(input.descriptor());
        require(source.request(0, 0, false), "Malformed fixture request rejected prematurely");
        auto view = next(source);
        require(view.errorCode && !view.terminal && !view.frames && source.errorCode(),
                "Malformed or failed live input became valid audio or successful EOF");
        require(source.consume(0), "Failed marker was not consumable");
        input.fault.store(0);
        require(source.request(1024, 0, false), "New generation could not recover an old input failure");
        view = next(source); exact(view, 1024);
        require(!source.errorCode(), "Old-generation input failure contaminated the new stream");
    }
    Input input;
    for (std::size_t leaves : {0U, 2U, 3U, 5U}) {
        auto descriptor = input.descriptor(); descriptor.leafCount = leaves;
        bool rejected = false;
        try { PreparedTempoSource bad(descriptor); } catch (const std::invalid_argument&) { rejected = true; }
        require(rejected, "Invalid live role count accepted");
    }
    auto descriptor = input.descriptor(); descriptor.read = nullptr;
    bool rejected = false;
    try { PreparedTempoSource bad(descriptor); } catch (const std::invalid_argument&) { rejected = true; }
    require(rejected, "Absent streaming callback accepted");
    for (const auto frames : {std::uint64_t{0}, (std::uint64_t{1} << 53U) + 1}) {
        descriptor = input.descriptor(); descriptor.frames = frames; rejected = false;
        try { PreparedTempoSource bad(descriptor); } catch (const std::invalid_argument&) { rejected = true; }
        require(rejected, "Invalid streaming frame geometry accepted");
    }
    descriptor = input.descriptor(); descriptor.errorCode = [](const void*) noexcept { return -1; };
    PreparedTempoSource unhealthy(descriptor);
    require(unhealthy.request(0, 0, false), "Health fixture request rejected prematurely");
    require(next(unhealthy).errorCode == EINVAL && !input.calls.load(), "Invalid upstream health was ignored");
}
std::vector<float> drain(PreparedTempoSource& source)
{
    std::vector<float> result;
    for (;;) {
        const auto view = next(source);
        require(!view.errorCode, "DSP stream failed");
        if (view.terminal) { require(source.consume(0), "DSP EOF rejected"); return result; }
        for (std::size_t f = 0; f < view.frames; ++f)
            for (std::size_t leaf = 0; leaf < view.leafCount; ++leaf)
                for (std::size_t channel = 0; channel < 2; ++channel)
                    result.push_back(view.leaves[leaf][f * 2 + channel]);
        require(source.consume(view.frames), "DSP output prefix rejected");
    }
}
void finalPcmAndEofPublishedTogether()
{
    Input input;
    input.frames = 8193;
    input.available.store(input.frames);
    PreparedTempoSource source(input.descriptor());
    require(source.request(0, 6, true), "Reference key-lock request rejected");
    const auto expected = drain(source);
    require(!expected.empty() && expected.size() % (input.leaves * 2) == 0, "Reference PCM geometry");
    source.stop();

    Input gated;
    gated.frames = input.frames;
    gated.available.store(gated.frames);
    gated.gateAfterFinalInput.store(true);
    PreparedTempoSource delayed(gated.descriptor());
    struct ReleaseWorker {
        Input& input;
        ~ReleaseWorker() { input.gateAfterFinalInput.store(false); }
    } release{gated};
    require(delayed.request(0, 6, true), "Gated key-lock request rejected");
    std::size_t samples = 0;
    while (samples < expected.size()) {
        PreparedTempoSource::View view;
        await([&] {
            const auto step = gated.tailStep.load();
            view = delayed.peek();
            if (!view && step > gated.releasedTailStep.load()) gated.releasedTailStep.store(step);
            return bool(view);
        });
        require(!view.errorCode && !view.terminal && view.leafCount == gated.leaves &&
                    view.frames && view.frames * gated.leaves * 2 <= expected.size() - samples,
                "Gated worker ended early, lost a role or delivered extra PCM");
        for (std::size_t frame = 0; frame < view.frames; ++frame)
            for (std::size_t leaf = 0; leaf < view.leafCount; ++leaf)
                for (std::size_t channel = 0; channel < 2; ++channel)
                    require(view.leaves[leaf][frame * 2 + channel] == expected[samples++], "Gated PCM changed");
        require(delayed.consume(view.frames), "Could not consume final PCM");
    }

    await([&] { return gated.tailStep.load() > gated.releasedTailStep.load(); });
    const auto terminal = delayed.peek();
    require(terminal.terminal && !terminal.frames && !delayed.status().finished,
            "Final PCM left an empty queue before its EOF marker");
    require(delayed.consume(0) && delayed.status().finished && delayed.nominalPosition() == double(gated.frames),
            "EOF was not acknowledged after the last PCM");
}

void boundedPrefetch()
{
    Input input; input.available.store(input.frames);
    PreparedTempoSource source(input.descriptor());
    require(source.request(0, 0, false), "Bounded stream request rejected");
    await([&] { return input.calls.load() == PreparedTempoSource::slotCount; });
    const auto service = input.services.load();
    await([&] { return input.services.load() >= service + 3; });
    require(input.calls.load() == PreparedTempoSource::slotCount && !input.wrongThread.load(),
            "Full output ring consumed input or failed worker-side pause servicing");
    require(!source.request(256, 0, false, 256, 1024), "Sequential live input accepted a cached loop");
    auto view = next(source); exact(view, 0);
    require(source.request(4000, 0, false), "Full-ring stream seek rejected");
    view = next(source); exact(view, 4000);
}
struct FileCloser { void operator()(std::FILE* file) const noexcept { if (file) std::fclose(file); } };
void immutableLoopReference()
{
    constexpr std::uint64_t frames = 4096;
    struct Resident {
        std::array<std::vector<float>,4> leaves;
        std::atomic<bool> ready{false};
        std::uint64_t previous = 0, wraps = 0; // input worker, inspected after join
    };
    for (const bool keyLock : {false,true}) for (const double percent : {-6.,6.}) {
        Resident input;
        std::array<std::unique_ptr<std::FILE,FileCloser>,4> files;
        std::array<int,4> fds{};
        for (std::size_t role=0;role<4;++role) {
            auto& leaf = input.leaves[role];leaf.resize(frames*2);
            for (std::size_t f=0;f<frames;++f) for(std::size_t channel=0;channel<2;++channel)
                leaf[f*2+channel] = Input::sample(f,role,channel);
            files[role].reset(std::tmpfile());require(bool(files[role]),"Resident reference file failed");
            require(std::fwrite(leaf.data(),sizeof(float),leaf.size(),files[role].get())==leaf.size() &&
                    !std::fflush(files[role].get()),"Resident reference write failed");
            fds[role]=fileno(files[role].get());
        }
        PreparedTempoSource finite(fds,frames);
        PreparedTempoSource memory(PreparedTempoSource::StreamInput{
            frames,4,&input,
            [](void* context,std::uint64_t,std::uint64_t frame,std::span<float> output) noexcept {
                auto& resident=*static_cast<Resident*>(context);
                if (!resident.ready.load()) return AudioReadResult{};
                if (frame<resident.previous) ++resident.wraps;
                resident.previous=frame;
                const auto count=std::min<std::size_t>(output.size()/8,frames-frame);
                for(std::size_t f=0;f<count;++f) for(std::size_t role=0;role<4;++role)
                    for(std::size_t channel=0;channel<2;++channel)
                        output[f*8+role*2+channel]=resident.leaves[role][(frame+f)*2+channel];
                return AudioReadResult{count,false};
            },[](const void*) noexcept{return 0;},nullptr,true});
        require(finite.request(0,percent,keyLock,0,frames) && memory.request(0,percent,keyLock,0,frames),
                "Immutable resident loop request rejected");
        std::this_thread::sleep_for(std::chrono::milliseconds(5));
        require(!memory.peek() && !memory.errorCode() && !memory.status().finished,
                "Pending resident capture became silence, failure or EOF");
        input.ready.store(true);
        auto take=[](PreparedTempoSource& source) {
            std::vector<float> result;
            constexpr std::size_t wanted=20000;
            while(result.size()<wanted*8) {
                PreparedTempoSource::View view;
                await([&]{view=source.peek();return bool(view);});
                require(view.frames && !view.errorCode && !view.terminal,"Resident loop ended or failed");
                const auto count=std::min(view.frames,wanted-result.size()/8);
                for(std::size_t f=0;f<count;++f)for(std::size_t role=0;role<4;++role)
                    for(std::size_t channel=0;channel<2;++channel)result.push_back(view.leaves[role][f*2+channel]);
                require(source.consume(count),"Resident reference consume failed");
            }
            return result;
        };
        const auto expected=take(finite),actual=take(memory);
        require(expected==actual,"Resident memory-loop DSP differs from the same immutable file loop");
        finite.stop();memory.stop();require(input.wraps>0,"Resident reference did not wrap input");
    }
}
void completeRecoverySurvivesPausedWorker()
{
    for (const auto keyLock : {false, true}) {
        Input input;
        input.frames = 14579;
        input.available.store(input.frames);
        auto descriptor = input.descriptor();
        descriptor.allowLoops = true;
        descriptor.cacheLoop = true;
        PreparedTempoSource source(descriptor);
        struct Unpause {
            Input& input;
            ~Unpause() { input.pauseWorker.store(false); }
        } unpause{input};

        const double percent = keyLock ? 6. : -6.;
        require(!source.request(0,percent,keyLock) &&
                !source.request(1,percent,keyLock,0,input.frames),
                "Processed recovery accepted a partial or linear request");
        require(source.request(0,percent,keyLock,0,input.frames), "Recovery request failed");
        await([&] { return source.peekPrepared().frames != 0; });
        const auto generation = source.generation();
        input.pauseWorker.store(true);
        await([&] { return input.workerPaused.load(); });
        const auto reads = input.calls.load();

        auto takePeriod = [&](std::uint64_t wraps) {
            std::array<std::vector<float>, 4> samples;
            while (source.loopWraps() == wraps) {
                const auto view = source.peekPrepared();
                require(view.frames && view.generation == generation && !view.errorCode && !view.terminal,
                        "Resident period starved while its worker was paused");
                const auto count = std::min<std::size_t>(view.frames, 257);
                for (std::size_t role = 0; role < samples.size(); ++role)
                    samples[role].insert(samples[role].end(),view.leaves[role].begin(),
                                         view.leaves[role].begin() + count*2);
                require(samples[0].size()/2 <= AudioResidentHoldRange::maximumProcessedFrames(input.frames) &&
                        source.consume(count), "Resident period exceeded its bound or rejected a read");
            }
            require(source.nominalPosition() == 0. &&
                    samples[0].size()/2 > PreparedTempoSource::slotCount*PreparedTempoSource::blockFrames,
                    "Full recovery period did not cross the old reserve and return exactly to IN");
            return samples;
        };

        const auto first = takePeriod(0);
        require(first == takePeriod(1) && first == takePeriod(2) && input.calls.load() == reads,
                "Recovery changed its accepted four-stem period while the worker was paused");
        require(!source.requestSpeed(-percent) && source.cancel() && !source.peekPrepared(),
                "Recovery retained an old view or accepted an in-place tempo change");
        require(source.request(0,-percent,!keyLock,0,input.frames) && !source.peekPrepared(),
                "Rearm published an old recovery period");
        input.fault.store(3);
        input.pauseWorker.store(false);
        await([&] { return source.errorCode() != 0; });
        require(!source.peekPrepared(), "Failed processing published an incomplete period");
        input.fault.store(0);
        require(source.request(0,-percent,!keyLock,0,input.frames), "Recovery rearm after a failed preparation rejected");
        await([&] { return source.peekPrepared().frames != 0; });
        const auto replacement = source.peekPrepared();
        require(replacement.generation != generation && replacement.appliedInputPercent == -percent &&
                !input.wrongThread.load(), "Replacement period has stale mode or reads ran on render");
    }
}
void dspReference()
{
    for (const auto leaves : {1U, 4U}) for (const auto prefix : {0U, 3072U})
        for (bool keyLock : {false, true}) for (double percent : {-6., 6.}) {
        Input input; input.frames = 12011; input.leaves = leaves;
        // R3 should receive the same fixed input blocks when live reads fragment.
        if (keyLock) input.maximumRead = 389;
        std::array<std::unique_ptr<std::FILE, FileCloser>, 4> files;
        std::array<int, 4> fds{};
        for (std::size_t leaf = 0; leaf < leaves; ++leaf) {
            files[leaf].reset(std::tmpfile()); require(bool(files[leaf]), "Anonymous reference file failed");
            std::vector<float> pcm(input.frames * 2);
            for (std::size_t f = 0; f < input.frames; ++f)
                for (std::size_t c = 0; c < 2; ++c) pcm[f * 2 + c] = Input::sample(f, leaf, c);
            require(std::fwrite(pcm.data(), sizeof(float), pcm.size(), files[leaf].get()) == pcm.size() &&
                    !std::fflush(files[leaf].get()), "Reference write failed");
            fds[leaf] = fileno(files[leaf].get());
        }
        PreparedTempoSource finite{std::span(fds).first(leaves), input.frames};
        PreparedTempoSource live{input.descriptor()};
        input.available.store(prefix);
        require(finite.request(0, percent, keyLock) && live.request(0, percent, keyLock), "DSP requests rejected");
        await([&] { return input.emptyReads.load() >= 3; });
        require(!live.errorCode() && !live.status().finished, "Gap incorrectly finalized the DSP");
        input.available.store(input.frames);
        const auto expected = drain(finite), actual = drain(live);
        require(expected == actual && !actual.empty(), "Live DSP differs from the same complete finite source");
        require(!input.wrongThread.load(), "Live input ran on the caller thread");
    }
}
}
int main()
{
    try { rawStemInput(); preparedStartup(); preparedDspReserve(true); preparedDspReserve(false);
        liveDspSteadyReserve(); readyPrefixAtLowReserve(0); readyPrefixAtLowReserve(1); readyPrefixAtLowReserve(2); preparedTerminal(); gaps(); outputRevisionAcrossGap(); seekAndCancel(); malformed(); finalPcmAndEofPublishedTogether(); boundedPrefetch(); dspReference(); immutableLoopReference(); completeRecoverySurvivesPausedWorker();
        std::cout << "Streaming tempo gap, source-clock, generation, failure and real DSP checks passed\n"; return 0;
    } catch (const std::exception& error) { std::cerr << error.what() << '\n'; return 1; }
}
