// SPDX-License-Identifier: AGPL-3.0-or-later
#pragma once

#include <QJsonObject>
#include <spa/node/io.h>
#include <array>
#include <atomic>
#include <cstdint>

namespace conflux::experiments {

inline constexpr std::uint64_t cueProbeFrames = 1024;

struct GraphClock {
    std::uint32_t id = 0;
    std::uint64_t position = 0, nsec = 0;
    bool operator==(const GraphClock&) const noexcept = default;
};

inline GraphClock readClock(const spa_io_clock& clock) noexcept
{
    return {std::atomic_ref<const std::uint32_t>(clock.id).load(std::memory_order_relaxed),
            std::atomic_ref<const std::uint64_t>(clock.position).load(std::memory_order_relaxed),
            std::atomic_ref<const std::uint64_t>(clock.nsec).load(std::memory_order_relaxed)};
}

inline QJsonObject clockJson(const GraphClock& clock)
{
    return {{"driver_id", qint64(clock.id)}, {"graph_position", qint64(clock.position)}, {"graph_nsec", qint64(clock.nsec)}};
}

// Only the generated EQ round in the controller check observes sender buffers.
void observeCuePublications(bool active) noexcept;
QJsonObject cuePublications(GraphClock clock, std::uint32_t frames,
                            std::uint32_t firstBad, std::uint32_t checked,
                            const std::array<float, 2>& expected, float tolerance);

} // namespace conflux::experiments
