// SPDX-License-Identifier: AGPL-3.0-or-later
#include "CuePublication.hpp"
#include "PipeWireInputSamples.hpp"

#include <QJsonArray>
#include <pipewire/filter.h>
#include <pipewire/keys.h>
#include <algorithm>
#include <cmath>
#include <string_view>

namespace conflux::experiments {
namespace {
struct Channel {
    bool queued = false, readable = false;
    std::uint32_t bytes = 0;
    std::array<float, cueProbeFrames> samples{};
};

struct Publication {
    GraphClock start, end;
    std::uint64_t duration = 0;
    std::array<Channel, 2> channels;
    std::atomic<bool> ready{};
};

// Fixed storage for the four short EQ probes including their settling time.
// Never recycle a slot while a diagnostic can still be reading it.
std::array<Publication, 256> captured;
std::atomic<unsigned> reserved;
std::atomic<bool> observing;
std::array<std::atomic<void*>, 2> cuePorts;
using Returns = std::array<pw_buffer*, 2>;
thread_local Returns* returning;
static_assert(std::atomic<void*>::is_always_lock_free && std::atomic<unsigned>::is_always_lock_free);

void copyChannel(Channel& out, pw_buffer* buffer, std::uint64_t frames) noexcept
{
    if (!buffer) return;
    out.queued = true;
    const auto* view = buffer->buffer;
    const auto* plane = view && view->n_datas == 1 ? view->datas : nullptr;
    if (!plane || !plane->chunk) return;
    out.bytes = plane->chunk->size;
    if (frames > cueProbeFrames || frames != buffer->size || out.bytes != frames * sizeof(float)) return;
    if (const auto* samples = pipeWireInputSamples(plane, std::uint32_t(frames))) {
        std::copy_n(samples, frames, out.samples.data());
        out.readable = true;
    }
}
} // namespace

void observeCuePublications(bool active) noexcept
{
    observing.store(active, std::memory_order_release);
}

QJsonObject cuePublications(GraphClock clock, std::uint32_t frames,
                            std::uint32_t firstBad, std::uint32_t checked,
                            const std::array<float, 2>& expected, float tolerance)
{
    QJsonArray matches;
    for (const auto& block : captured) {
        if (!block.ready.load(std::memory_order_acquire) || block.start != clock || block.duration != frames) continue;
        QJsonArray channels;
        for (std::size_t i = 0; i < block.channels.size(); ++i) {
            const auto& channel = block.channels[i];
            QJsonObject info{{"queued", channel.queued}, {"bytes", qint64(channel.bytes)}, {"readable", channel.readable}};
            if (channel.readable && firstBad < checked && checked <= frames) {
                info["at_mismatch"] = QString::number(channel.samples[firstBad], 'g', 9);
                info["at_tail"] = QString::number(channel.samples[checked - 1], 'g', 9);
                // Mirror the receiver trace outside the realtime callback.
                QString trace;
                for (std::uint32_t j = 0; j < checked; ++j) {
                    const float sample = channel.samples[j];
                    const bool bad = !std::isfinite(sample) || std::abs(sample - expected[i]) > tolerance;
                    trace += sample == 0.F ? u'0' : bad ? u'!' : u'.';
                }
                info["sample_trace"] = trace;
            }
            channels.append(info);
        }
        matches.append(QJsonObject{{"clock_at_return", clockJson(block.end)}, {"channels", channels}});
    }
    return {{"capacity_exceeded", reserved.load() > captured.size()}, {"matches", matches}};
}

// Interpose only in the controller check executable. LiveSession queues empty
// extents, then publishes the stereo pair before returning from RT_PROCESS.
// Read the buffers there, before PipeWire transfers them to downstream nodes.
extern "C" {
decltype(pw_filter_new_simple) __real_pw_filter_new_simple;
decltype(pw_filter_add_port) __real_pw_filter_add_port;
decltype(pw_filter_queue_buffer) __real_pw_filter_queue_buffer;

void* __wrap_pw_filter_add_port(pw_filter* filter, pw_direction direction, pw_filter_port_flags flags,
    size_t size, pw_properties* props, const spa_pod** params, uint32_t n)
{
    const auto* name = props && direction == PW_DIRECTION_OUTPUT ? pw_properties_get(props, PW_KEY_PORT_NAME) : nullptr;
    const std::string_view port = name ? name : "";
    const int channel = port == "cue_FL" ? 0 : port == "cue_FR" ? 1 : -1;
    auto* data = __real_pw_filter_add_port(filter, direction, flags, size, props, params, n);
    if (channel >= 0) cuePorts[channel].store(data, std::memory_order_release);
    return data;
}

int __wrap_pw_filter_queue_buffer(void* port, pw_buffer* buffer)
{
    const int result = __real_pw_filter_queue_buffer(port, buffer);
    if (returning && result >= 0) {
        for (unsigned i = 0; i < cuePorts.size(); ++i)
            if (port == cuePorts[i].load(std::memory_order_acquire)) (*returning)[i] = buffer;
    }
    return result;
}

pw_filter* __wrap_pw_filter_new_simple(pw_loop* loop, const char* name, pw_properties* props,
    const pw_filter_events* events, void* data)
{
    if (!name || std::string_view(name) != "CONFLUX manual audio" || !events || !events->process)
        return __real_pw_filter_new_simple(loop, name, props, events, data);
    static const auto process = events->process;
    static const auto wrapped = [events] {
        auto copy = *events;
        copy.process = [](void* user, spa_io_position* position) {
            if (!position || !observing.load(std::memory_order_acquire)) return process(user, position);
            const auto index = reserved.fetch_add(1, std::memory_order_relaxed);
            if (index >= captured.size()) return process(user, position);
            auto& block = captured[index];
            block.start = readClock(position->clock);
            block.duration = std::atomic_ref(position->clock.duration).load(std::memory_order_relaxed);
            Returns buffers{};
            returning = &buffers;
            process(user, position);
            returning = nullptr;
            for (unsigned i = 0; i < buffers.size(); ++i)
                copyChannel(block.channels[i], buffers[i], block.duration);
            block.end = readClock(position->clock);
            block.ready.store(true, std::memory_order_release);
        };
        return copy;
    }();
    return __real_pw_filter_new_simple(loop, name, props, events->process == process ? &wrapped : events, data);
}
}
} // namespace conflux::experiments
