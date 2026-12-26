// SPDX-License-Identifier: AGPL-3.0-or-later
#include "audio/LiveSession.hpp"
#include "audio/TransportQueue.hpp"
#include "audio/AudioFile.hpp"
#include "audio/PreparedPlayback.hpp"
#include "audio/RecorderTap.hpp"
#include "audio/PipeWireMetadata.hpp"

#include <pipewire/pipewire.h>
#include <pipewire/filter.h>
#include <pipewire/extensions/metadata.h>
#include <spa/param/route.h>
#include <spa/pod/parser.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <charconv>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <limits>
#include <map>
#include <mutex>
#include <new>
#include <optional>
#include <stdexcept>
#include <string_view>
#include <utility>
#include <type_traits>
#include <vector>

namespace conflux::audio {
namespace {
using Clock = std::chrono::steady_clock;
constexpr std::size_t scratchFrames = 1024;
constexpr std::size_t publicationFrames = RenderCore::CueBlock::maxFrames;
using OutputPointers = std::array<float*, 4>;

bool callbackExpired(const spa_io_clock& current, const CallbackTiming::DriverClock& original) noexcept
{
    // A new graph cycle can reuse the driver's sample position.
    static_assert(std::atomic_ref<const std::uint32_t>::is_always_lock_free);
    static_assert(std::atomic_ref<const std::uint64_t>::is_always_lock_free);
    const bool clockChanged =
        std::atomic_ref<const std::uint32_t>(current.id).load(std::memory_order_relaxed) != original.id ||
        std::atomic_ref<const std::uint64_t>(current.position).load(std::memory_order_relaxed) != original.position ||
        std::atomic_ref<const std::uint64_t>(current.nsec).load(std::memory_order_relaxed) != original.nsec;
#ifdef SPA_IO_CLOCK_FLAG_XRUN_RECOVER
    return clockChanged || std::atomic_ref<const std::uint32_t>(current.cycle).load(std::memory_order_relaxed) != original.cycle;
#else
    return clockChanged;
#endif
}

constexpr std::array<const char*, 4> outputNames{"master_FL", "master_FR", "cue_FL", "cue_FR"};
constexpr std::uint32_t invalidId = PW_ID_ANY;

std::uint64_t number(const char* value, std::uint64_t fallback = 0) noexcept
{
    if (!value) return fallback;
    std::uint64_t result = 0;
    const auto end = value + std::strlen(value);
    const auto parsed = std::from_chars(value, end, result);
    return parsed.ec == std::errc{} && parsed.ptr == end ? result : fallback;
}
std::uint32_t objectId(const char* value) noexcept
{
    const auto result = number(value, invalidId);
    return result <= std::numeric_limits<std::uint32_t>::max() ? static_cast<std::uint32_t>(result) : invalidId;
}
bool flag(const char* value) noexcept
{ return value && (std::strcmp(value, "true") == 0 || std::strcmp(value, "1") == 0); }
const char* property(const spa_dict* properties, const char* key) noexcept
{ return properties ? spa_dict_lookup(properties, key) : nullptr; }
void updateString(std::string& output, const spa_dict* properties, const char* key)
{ if (const auto* value = property(properties, key)) output = value; }

CallbackTiming::ClockCapabilities clockCapabilities() noexcept
{
    CallbackTiming::ClockCapabilities result;
#ifdef SPA_IO_CLOCK_FLAG_DISCONT
    result.discontinuityFlag = SPA_IO_CLOCK_FLAG_DISCONT;
#endif
#ifdef SPA_IO_CLOCK_FLAG_XRUN_RECOVER
    result.cycle = true;
    result.xrunRecoveryFlag = SPA_IO_CLOCK_FLAG_XRUN_RECOVER;
#endif
    return result;
}

bool sameGraphBlock(const CallbackTiming::DriverClock& expected,
                    const CallbackTiming::DriverClock& observed) noexcept
{
    // PipeWire clears this per-node indication when its process callback
    // returns. Preserve it in timing observations but ignore it for PCM identity.
    const auto recoveryFlag = clockCapabilities().xrunRecoveryFlag;
    return expected.id == observed.id && expected.cycle == observed.cycle &&
        expected.position == observed.position && expected.duration == observed.duration &&
        expected.rateNum == observed.rateNum && expected.rateDenom == observed.rateDenom &&
        expected.nsec == observed.nsec && ((expected.flags ^ observed.flags) & ~recoveryFlag) == 0;
}

// Render owner writes fixed POD snapshots; GUI delay drops snapshots only.
class StateQueue {
public:
    bool push(const LiveSession::State& state) noexcept
    {
        const auto position = written_.load(std::memory_order_relaxed);
        if (position - read_.load(std::memory_order_acquire) >= states_.size()) return false;
        states_[position % states_.size()] = state;
        written_.store(position + 1U, std::memory_order_release);
        return true;
    }
    bool pop(LiveSession::State& state) noexcept
    {
        const auto position = read_.load(std::memory_order_relaxed);
        if (position == written_.load(std::memory_order_acquire)) return false;
        state = states_[position % states_.size()];
        read_.store(position + 1U, std::memory_order_release);
        return true;
    }
private:
    static_assert(std::atomic<std::uint32_t>::is_always_lock_free);
    static_assert(std::is_trivially_copyable_v<LiveSession::State>);
    std::array<LiveSession::State, LiveSession::stateQueueCapacity> states_{};
    std::atomic<std::uint32_t> written_{0}, read_{0};
};
} // namespace

class LiveSession::Impl {
public:
    Impl(std::span<const float> a, std::span<const float> b, const InitialState& initial)
        : renderer_(a.empty() && b.empty() ? RenderCore(false) : RenderCore(a, b))
    { initialize(initial); }

    static PlaybackSources makePlaybacks(PreparedSources sources)
    {
        PlaybackSources playbacks;
        for (std::size_t deck = 0; deck < playbacks.size(); ++deck) {
            if (!sources[deck]) continue;
            playbacks[deck] = std::make_unique<PreparedPlayback>(sources[deck]->descriptor(), sources[deck]->frames());
        }
        return playbacks;
    }
    static PlaybackSources primePlaybacks(PlaybackSources playbacks, const InitialState& initial,
                                           std::stop_token stop)
    {
        for (std::size_t deck = 0; deck < playbacks.size(); ++deck) {
            if (stop.stop_requested()) throw std::runtime_error("Playback installation cancelled");
            if (!playbacks[deck]) continue;
            const auto timeout = playbacks[deck]->isLive() ? PreparedPlayback::liveWait : std::chrono::seconds(2);
            const auto position = initial.preparedResumePosition[deck];
            const bool primed = position
                ? playbacks[deck]->resumeForSession(*position, timeout, stop)
                : playbacks[deck]->primeForSession(initial.sourceFrame[deck], timeout, stop);
            if (!primed)
                throw std::runtime_error("Cannot prime prepared PCM at the initial source position: " + playbacks[deck]->error());
        }
        return playbacks;
    }
    static RenderCore makeRenderer(const PlaybackSources& playbacks)
    {
        if (!playbacks[0] && !playbacks[1]) return RenderCore(false);
        return RenderCore(playbacks[0] ? playbacks[0]->sourceRef() : AudioSource{},
                          playbacks[1] ? playbacks[1]->sourceRef() : AudioSource{});
    }
    Impl(PreparedSources sources, const InitialState& initial)
        : Impl(makePlaybacks(sources), initial, {}) {}
    Impl(PlaybackSources sources, const InitialState& initial, std::stop_token stop)
        : playbacks_(primePlaybacks(std::move(sources), initial, stop)), renderer_(makeRenderer(playbacks_))
    { initialize(initial); }

    void initialize(const InitialState& initial)
    {
        for (const auto& playback : playbacks_)
            if (playback && !playback->configureStemRamps(0))
                throw std::invalid_argument("Cannot restore gains on an already-rendered stem bank");
        if (!renderer_.setMasterGain(initial.masterGain) || !renderer_.setCueGain(initial.cueGain))
            throw std::invalid_argument("Invalid initial master or cue gain");
        if (!renderer_.setCrossfader(initial.crossfader))
            throw std::invalid_argument("Invalid initial crossfader position");
        for (std::size_t deck = 0; deck < RenderCore::deckCount; ++deck) {
            activePlaybacks_[deck] = playbacks_[deck].get();
            if (!std::isfinite(initial.deckGain[deck]) || initial.deckGain[deck] < 0 || initial.deckGain[deck] > 1)
                throw std::invalid_argument("Invalid initial deck gain");
            for (std::size_t band = 0; band < RenderCore::eqBandCount; ++band)
                if (!renderer_.setEqGainDb(deck, band, initial.eqGainDb[deck][band]))
                    throw std::invalid_argument("Invalid initial channel EQ");
            for (std::size_t stem = 0; stem < RenderCore::stemCount; ++stem) {
                const auto gain = initial.stemGain[deck][stem];
                if (!std::isfinite(gain) || gain < 0.F || gain > 1.F)
                    throw std::invalid_argument("Invalid initial stem gain");
                if (renderer_.isStemBank(deck)) {
                    if (!renderer_.setStemGain(deck, stem, gain))
                        throw std::invalid_argument("Cannot restore initial stem gain");
                } else if (gain != 1.F) {
                    throw std::invalid_argument("Normal or unloaded deck cannot have stem gains");
                }
            }
            if (!renderer_.sourceFrames(deck)) {
                if (initial.sourceFrame[deck] || initial.cueFrame[deck] || initial.playing[deck] || initial.cueSelected[deck] ||
                    initial.preparedResumePosition[deck] || initial.residentHoldRangeId[deck] ||
                    initial.hotCues[deck] != RenderCore::HotCues{})
                    throw std::invalid_argument("Unloaded deck cannot have transport or cue selection");
                continue;
            }
            if (!renderer_.restoreHotCues(deck, initial.hotCues[deck]) ||
                !renderer_.setCueFrame(deck, initial.cueFrame[deck]) ||
                !renderer_.restorePrimedCursor(deck, initial.sourceFrame[deck], initial.preparedResumePosition[deck]) ||
                !renderer_.setDeckGain(deck, initial.deckGain[deck]) ||
                !renderer_.setPlaying(deck, initial.playing[deck]) ||
                !renderer_.setCueSelected(deck, initial.cueSelected[deck]))
                throw std::invalid_argument("Invalid initial deck state");
            if (initial.residentHoldRangeId[deck] && !renderer_.residentHoldControl(deck,
                AudioResidentHoldCommand::Arm,initial.residentHoldRangeId[deck],renderer_.transportRevision(deck)))
                throw std::invalid_argument("Invalid initial resident stem hold authorization");
        }
        if (!renderer_.configureRamps(240))
            throw std::invalid_argument("Cannot configure live transport ramps");
        // Restore targets while banks still use their exact zero-ramp default,
        // then enable live smoothing before any callback can borrow the owner.
        for (const auto& playback : playbacks_)
            if (playback && !playback->configureStemRamps(240))
                throw std::invalid_argument("Cannot configure live stem gain ramps");
        for (std::size_t index = 0; index < owned_.size(); ++index) {
            owned_[index].self = this;
            owned_[index].index = index;
        }
        stopped_ = capture();
    }
    ~Impl() { stop(); }

    struct NodeWatch {
        Impl* self = nullptr;
        std::uint32_t id = invalidId;
        std::uint64_t serial = 0;
        std::string name, description, mediaClass;
        std::uint32_t device = invalidId, profileDevice = invalidId;
        pw_node_state state = PW_NODE_STATE_CREATING;
        pw_node* proxy = nullptr;
        spa_hook hook{};
    };
    struct DeviceWatch {
        struct Route {
            std::vector<std::int32_t> devices;
            std::uint32_t availability = SPA_PARAM_AVAILABILITY_unknown;
        };
        struct ActiveRoute {
            std::int32_t index;
            std::uint32_t availability;
        };
        struct Routes {
            std::map<std::int32_t, Route> routes;
            std::map<std::int32_t, ActiveRoute> active;

            bool unavailable(std::int32_t profileDevice) const
            {
                if (const auto selected = active.find(profileDevice); selected != active.end()) {
                    const auto& selection = selected->second;
                    if (selection.availability == SPA_PARAM_AVAILABILITY_no) return true;
                    if (selection.availability == SPA_PARAM_AVAILABILITY_yes) return false;
                    if (const auto route = routes.find(selection.index); route != routes.end())
                        return route->second.availability == SPA_PARAM_AVAILABILITY_no;
                }
                // Some profiles expose nodes for unplugged ports without selecting a
                // route. Hide the node only if every reported route says unavailable.
                bool known = false;
                for (const auto& [index, route] : routes) {
                    (void)index;
                    if (std::ranges::find(route.devices, profileDevice) == route.devices.end()) continue;
                    if (route.availability != SPA_PARAM_AVAILABILITY_no) return false;
                    known = true;
                }
                return known;
            }
        };

        Impl* self = nullptr;
        pw_device* proxy = nullptr;
        spa_hook hook{};
        Routes current, pending;
        int syncSequence = -1;
        bool enumReadable = false, activeReadable = false, updated = false;
    };
    struct PortWatch {
        Impl* self = nullptr;
        PortIdentity identity;
        bool control = false;
        pw_port* proxy = nullptr;
        spa_hook hook{};
    };
    struct LinkWatch {
        Impl* self = nullptr;
        std::uint32_t id = invalidId, output = invalidId, input = invalidId;
        pw_link* proxy = nullptr;
        spa_hook hook{};
    };
    struct OwnedLink {
        Impl* self = nullptr;
        std::size_t index = 0;
        pw_link* proxy = nullptr;
        spa_hook infoHook{}, proxyHook{};
        std::uint32_t globalId = invalidId, output = invalidId, input = invalidId;
        pw_link_state state = PW_LINK_STATE_INIT;
        bool seen = false;
    };

    template<class Function> void control(Function&& function) noexcept
    {
        try { function(); }
        catch (...) { setError("Cannot update PipeWire routing discovery"); }
    }
    bool ready() const noexcept
    {
        return ready_.load(std::memory_order_acquire) && masterRouteValid();
    }
    bool masterRouteValid() const noexcept
    {
        return graphValid_.load(std::memory_order_acquire) &&
            masterBuffersReady_.load(std::memory_order_acquire) &&
            masterGate_.load(std::memory_order_acquire) && !bufferFault_.load(std::memory_order_relaxed) &&
            !graphFault_.load(std::memory_order_relaxed);
    }
    static constexpr std::uint32_t cueActive = 1, cuePublished = 2, cueBufferFault = 4;
    static constexpr std::uint32_t cueStateMask = cueActive | cuePublished | cueBufferFault;

    bool cueActivationOpen(std::uint32_t activation) const noexcept
    {
        const auto current = cueReadiness_.load(std::memory_order_acquire);
        return cueGate_.load(std::memory_order_acquire) &&
            ((current ^ activation) & ~cueStateMask) == 0 &&
            (current & (cueActive | cueBufferFault)) == cueActive;
    }
    void setCueGate(bool open) noexcept
    {
        cueGate_.store(open, std::memory_order_release);
    }
    void setCueActivity(bool active) noexcept
    {
        const auto current = cueReadiness_.load(std::memory_order_acquire);
        if (active == bool(current & cueActive)) return;
        // The control loop changes the generation. Audio may publish or fault
        // only the activation it observed at callback entry.
        const auto generation = (current & ~cueStateMask) + (cueStateMask + 1);
        cueReadiness_.store(generation | (active ? cueActive : 0), std::memory_order_release);
    }

    void markCueBufferFault(std::uint32_t activation) noexcept
    {
        // A buffer returned by a superseded callback cannot fail the new route.
        if (!(activation & cueActive)) return;
        auto expected = activation;
        cueReadiness_.compare_exchange_strong(expected, activation | cueBufferFault,
            std::memory_order_release, std::memory_order_relaxed);
    }

    CueRouteStatus cueRouteStatus(bool masterReady) const noexcept
    {
        const auto status = cueStatus_.load(std::memory_order_acquire);
        if (status == CueRouteStatus::Pending && masterReady &&
            cueGate_.load(std::memory_order_acquire) &&
            (cueReadiness_.load(std::memory_order_acquire) & cueStateMask) == (cueActive | cuePublished))
            return CueRouteStatus::Ready;
        return status;
    }
    void setError(const char* message) noexcept
    {
        if (!error_[0]) std::snprintf(error_.data(), error_.size(), "%s", message ? message : "PipeWire filter failed");
        ready_.store(false, std::memory_order_release);
        masterGate_.store(false, std::memory_order_release);
        setCueGate(false);
    }
    void failCue(CueRouteStatus status, const char* message)
    {
        setCueGate(false);
        cueFailed_ = true;
        cueStatus_.store(status, std::memory_order_release);
        cueError_ = message;
        // A sink removes both links before the client receives both remove_id
        // events. Wait for their ordering barrier before destroying the pair:
        // pw_proxy_destroy then frees removed proxies without a stale request.
        if (cueCleanupSequence_ < 0) {
            cueCleanupSequence_ = pw_core_sync(core_, PW_ID_CORE, 0);
            if (cueCleanupSequence_ < 0) setError("Cannot confirm cue link cleanup");
        }
    }
    void destroyOwnedCueLinks() noexcept
    {
        // Both proxies are ours and non-lingering. Any still-live partial pair
        // is rolled back on the control loop, with the cue gate already closed.
        for (std::size_t index = 2; index < owned_.size(); ++index) {
            auto& link = owned_[index];
            if (link.proxy) {
                spa_hook_remove(&link.infoHook);
                spa_hook_remove(&link.proxyHook);
                pw_proxy_destroy(reinterpret_cast<pw_proxy*>(link.proxy));
            }
            link = OwnedLink{.self = this, .index = index};
        }
    }

    static void updateNode(NodeWatch& node, const spa_dict* properties)
    {
        if (const auto* value = property(properties, PW_KEY_OBJECT_SERIAL)) node.serial = number(value);
        updateString(node.name, properties, PW_KEY_NODE_NAME);
        updateString(node.description, properties, PW_KEY_NODE_DESCRIPTION);
        if (const auto* value = property(properties, PW_KEY_DEVICE_ID)) node.device = objectId(value);
        if (const auto* value = property(properties, "card.profile.device")) node.profileDevice = objectId(value);
        updateString(node.mediaClass, properties, PW_KEY_MEDIA_CLASS);
    }
    static void updatePort(PortWatch& port, const spa_dict* properties)
    {
        auto& identity = port.identity;
        if (const auto* value = property(properties, PW_KEY_OBJECT_SERIAL)) identity.serial = number(value);
        if (const auto* value = property(properties, PW_KEY_NODE_ID)) identity.nodeId = objectId(value);
        if (const auto* value = property(properties, PW_KEY_PORT_DIRECTION)) identity.input = std::strcmp(value, "in") == 0;
        if (const auto* value = property(properties, PW_KEY_PORT_MONITOR)) identity.monitor = flag(value);
        if (const auto* value = property(properties, PW_KEY_PORT_CONTROL)) port.control = flag(value);
        if (const auto* value = property(properties, PW_KEY_FORMAT_DSP))
            identity.monoDsp = std::strcmp(value, "32 bit float mono audio") == 0;
        updateString(identity.portName, properties, PW_KEY_PORT_NAME);
        updateString(identity.channel, properties, PW_KEY_AUDIO_CHANNEL);
    }
    static void nodeInfo(void* data, const pw_node_info* info) noexcept
    {
        auto& node = *static_cast<NodeWatch*>(data);
        node.self->control([&] {
            updateNode(node, info->props);
            node.state = info->state;
            node.self->routingChanged();
        });
    }
    void requestDeviceRoutes(DeviceWatch& device)
    {
        if (shuttingDown_) return;
        device.pending = {};
        // Exported devices can announce changes in info without sending the
        // updated param payloads to subscribers. Request both tables explicitly
        // and validate routes only after both responses have reached the client.
        if ((device.enumReadable && pw_device_enum_params(device.proxy, 0, SPA_PARAM_EnumRoute,
                0, UINT32_MAX, nullptr) < 0) ||
            (device.activeReadable && pw_device_enum_params(device.proxy, 0, SPA_PARAM_Route,
                0, UINT32_MAX, nullptr) < 0)) {
            setError("Cannot enumerate audio device routes");
            return;
        }
        device.syncSequence = pw_core_sync(core_, PW_ID_CORE, 0);
        if (device.syncSequence < 0) setError("Cannot confirm audio device routes");
    }

    static void deviceInfo(void* data, const pw_device_info* info) noexcept
    {
        auto& device = *static_cast<DeviceWatch*>(data);
        device.self->control([&] {
            if (!(info->change_mask & PW_DEVICE_CHANGE_MASK_PARAMS)) return;
            device.enumReadable = device.activeReadable = false;
            for (std::uint32_t i = 0; i < info->n_params; ++i) {
                const auto& param = info->params[i];
                if (!(param.flags & SPA_PARAM_INFO_READ)) continue;
                if (param.id == SPA_PARAM_EnumRoute) device.enumReadable = true;
                if (param.id == SPA_PARAM_Route) device.activeReadable = true;
            }
            if (device.syncSequence >= 0) device.updated = true;
            else if (device.enumReadable || device.activeReadable ||
                     !device.current.routes.empty() || !device.current.active.empty())
                device.self->requestDeviceRoutes(device);
        });
    }

    static void deviceParam(void* data, int, std::uint32_t id, std::uint32_t, std::uint32_t,
                            const spa_pod* param) noexcept
    {
        auto& device = *static_cast<DeviceWatch*>(data);
        device.self->control([&] {
            if (device.syncSequence < 0 || !param ||
                (id != SPA_PARAM_EnumRoute && id != SPA_PARAM_Route)) return;
            std::int32_t route = -1, profileDevice = -1;
            std::uint32_t direction = SPA_DIRECTION_INPUT, availability = SPA_PARAM_AVAILABILITY_unknown;
            const spa_pod* devices = nullptr;
            if (spa_pod_parse_object(param, SPA_TYPE_OBJECT_ParamRoute, nullptr,
                    SPA_PARAM_ROUTE_index, SPA_POD_Int(&route),
                    SPA_PARAM_ROUTE_direction, SPA_POD_Id(&direction),
                    SPA_PARAM_ROUTE_device, SPA_POD_OPT_Int(&profileDevice),
                    SPA_PARAM_ROUTE_available, SPA_POD_OPT_Id(&availability),
                    SPA_PARAM_ROUTE_devices, SPA_POD_OPT_Pod(&devices)) < 0 ||
                direction != SPA_DIRECTION_OUTPUT || route < 0) return;
            if (id == SPA_PARAM_Route) {
                if (profileDevice >= 0) device.pending.active[profileDevice] = {route, availability};
                return;
            }
            DeviceWatch::Route detail;
            detail.availability = availability;
            if (devices && spa_pod_is_array(devices) && devices->size >= sizeof(spa_pod_array_body) &&
                SPA_POD_ARRAY_VALUE_TYPE(devices) == SPA_TYPE_Int &&
                SPA_POD_ARRAY_VALUE_SIZE(devices) == sizeof(std::int32_t)) {
                const auto* ids = static_cast<const std::int32_t*>(SPA_POD_ARRAY_VALUES(devices));
                detail.devices.assign(ids, ids + SPA_POD_ARRAY_N_VALUES(devices));
            }
            if (profileDevice >= 0) detail.devices.push_back(profileDevice);
            device.pending.routes[route] = std::move(detail);
        });
    }
    static void portInfo(void* data, const pw_port_info* info) noexcept
    {
        auto& port = *static_cast<PortWatch*>(data);
        port.self->control([&] {
            updatePort(port, info->props);
            port.identity.input = info->direction == PW_DIRECTION_INPUT;
            port.self->routingChanged();
        });
    }
    static void observedLinkInfo(void* data, const pw_link_info* info) noexcept
    {
        auto& link = *static_cast<LinkWatch*>(data);
        link.self->control([&] {
            link.output = info->output_port_id;
            link.input = info->input_port_id;
            link.self->refreshRouting();
        });
    }
    static void ownedLinkInfo(void* data, const pw_link_info* info) noexcept
    {
        auto& link = *static_cast<OwnedLink*>(data);
        link.self->control([&] {
            link.globalId = info->id;
            link.output = info->output_port_id;
            link.input = info->input_port_id;
            link.state = info->state;
            link.seen = true;
            link.self->refreshRouting();
        });
    }
    static void ownedBound(void* data, std::uint32_t id) noexcept
    {
        auto& link = *static_cast<OwnedLink*>(data);
        link.globalId = id;
    }
    static void ownedRemoved(void* data) noexcept
    {
        auto& link = *static_cast<OwnedLink*>(data);
        link.self->control([&] { link.state = PW_LINK_STATE_UNLINKED; link.self->refreshRouting(); });
    }
    static void ownedError(void* data, int, int, const char*) noexcept
    {
        auto& link = *static_cast<OwnedLink*>(data);
        link.self->control([&] { link.state = PW_LINK_STATE_ERROR; link.self->refreshRouting(); });
    }
    static int metadataProperty(void* data, std::uint32_t subject, const char* key, const char*, const char* value) noexcept
    {
        auto& self = *static_cast<Impl*>(data);
        self.control([&] {
            if (subject != PW_ID_CORE || (key && std::strcmp(key, "default.audio.sink") != 0)) return;
            std::array<char, 4096> name{};
            self.defaultSinkName_.clear();
            if (key && detail::parseDefaultSinkName(value, name))
                self.defaultSinkName_ = name.data();
            // A resolved route is pinned. Default changes apply at the next
            // explicit start, never by retargeting a running cue/master pair.
            self.routingChanged();
        });
        return 0;
    }
    static void global(void* data, std::uint32_t id, std::uint32_t, const char* type,
                       std::uint32_t version, const spa_dict* properties) noexcept
    {
        auto& self = *static_cast<Impl*>(data);
        self.control([&] {
            if (std::strcmp(type, PW_TYPE_INTERFACE_Node) == 0) {
                auto node = std::make_unique<NodeWatch>();
                node->self = &self; node->id = id;
                updateNode(*node, properties);
                node->proxy = static_cast<pw_node*>(pw_registry_bind(self.registry_, id, type,
                    std::min(version, std::uint32_t(PW_VERSION_NODE)), 0));
                if (!node->proxy) return;
                auto* record = node.get();
                self.nodes_.emplace(id, std::move(node));
                pw_node_add_listener(record->proxy, &record->hook, &nodeEvents(), record);
            } else if (std::strcmp(type, PW_TYPE_INTERFACE_Device) == 0) {
                auto device = std::make_unique<DeviceWatch>();
                device->self = &self;
                device->proxy = static_cast<pw_device*>(pw_registry_bind(self.registry_, id, type,
                    std::min(version, std::uint32_t(PW_VERSION_DEVICE)), 0));
                if (!device->proxy) return;
                auto* record = device.get();
                self.devices_.emplace(id, std::move(device));
                pw_device_add_listener(record->proxy, &record->hook, &deviceEvents(), record);
            } else if (std::strcmp(type, PW_TYPE_INTERFACE_Port) == 0) {
                auto port = std::make_unique<PortWatch>();
                port->self = &self; port->identity.globalId = id;
                updatePort(*port, properties);
                port->proxy = static_cast<pw_port*>(pw_registry_bind(self.registry_, id, type,
                    std::min(version, std::uint32_t(PW_VERSION_PORT)), 0));
                if (!port->proxy) return;
                auto* record = port.get();
                self.ports_.emplace(id, std::move(port));
                pw_port_add_listener(record->proxy, &record->hook, &portEvents(), record);
            } else if (std::strcmp(type, PW_TYPE_INTERFACE_Link) == 0) {
                auto link = std::make_unique<LinkWatch>();
                link->self = &self; link->id = id;
                link->output = objectId(property(properties, PW_KEY_LINK_OUTPUT_PORT));
                link->input = objectId(property(properties, PW_KEY_LINK_INPUT_PORT));
                link->proxy = static_cast<pw_link*>(pw_registry_bind(self.registry_, id, type,
                    std::min(version, std::uint32_t(PW_VERSION_LINK)), 0));
                if (!link->proxy) return;
                auto* record = link.get();
                self.links_.emplace(id, std::move(link));
                pw_link_add_listener(record->proxy, &record->hook, &observedLinkEvents(), record);
            } else if (std::strcmp(type, PW_TYPE_INTERFACE_Metadata) == 0 && !self.metadata_ &&
                       property(properties, PW_KEY_METADATA_NAME) &&
                       std::strcmp(property(properties, PW_KEY_METADATA_NAME), "default") == 0) {
                self.metadata_ = static_cast<pw_metadata*>(pw_registry_bind(self.registry_, id, type,
                    std::min(version, std::uint32_t(PW_VERSION_METADATA)), 0));
                if (self.metadata_) {
                    self.metadataId_ = id;
                    pw_metadata_add_listener(self.metadata_, &self.metadataHook_, &metadataEvents(), &self);
                }
            }
            self.routingChanged();
        });
    }
    template<class Record> static void destroyWatch(Record& record) noexcept
    {
        spa_hook_remove(&record.hook);
        if (record.proxy) pw_proxy_destroy(reinterpret_cast<pw_proxy*>(record.proxy));
    }
    static void globalRemove(void* data, std::uint32_t id) noexcept
    {
        auto& self = *static_cast<Impl*>(data);
        self.control([&] {
            if (const auto found = self.nodes_.find(id); found != self.nodes_.end()) {
                destroyWatch(*found->second); self.nodes_.erase(found);
            }
            if (const auto found = self.devices_.find(id); found != self.devices_.end()) {
                destroyWatch(*found->second); self.devices_.erase(found);
            }
            if (const auto found = self.ports_.find(id); found != self.ports_.end()) {
                destroyWatch(*found->second); self.ports_.erase(found);
            }
            if (const auto found = self.links_.find(id); found != self.links_.end()) {
                destroyWatch(*found->second); self.links_.erase(found);
            }
            for (auto& link : self.owned_)
                if (link.globalId == id) link.state = PW_LINK_STATE_UNLINKED;
            if (self.metadataId_ == id) {
                spa_hook_remove(&self.metadataHook_);
                pw_proxy_destroy(reinterpret_cast<pw_proxy*>(self.metadata_));
                self.metadata_ = nullptr; self.metadataId_ = invalidId; self.defaultSinkName_.clear();
            }
            self.routingChanged();
        });
    }
    static void coreDone(void* data, std::uint32_t id, int sequence) noexcept
    {
        auto& self = *static_cast<Impl*>(data);
        self.control([&] {
            if (id != PW_ID_CORE) return;
            for (const auto& [deviceId, device] : self.devices_) {
                (void)deviceId;
                if (device->syncSequence != sequence) continue;
                device->syncSequence = -1;
                if (std::exchange(device->updated, false)) {
                    self.requestDeviceRoutes(*device);
                } else {
                    device->current = std::move(device->pending);
                    self.routingChanged();
                }
                break;
            }
            if (sequence == self.discoverySequence_) {
                if (self.discoveryRound_++ == 0)
                    self.discoverySequence_ = pw_core_sync(self.core_, PW_ID_CORE, 0);
                else self.discoveryReady_ = true;
                self.routingChanged();
            }
            if (sequence == self.linksSequence_) {
                self.linksConfirmed_ = true;
                if (!self.cueReconfiguring_) self.cueLinksConfirmed_ = true;
                self.refreshRouting();
            }
            if (sequence == self.cueCleanupSequence_) {
                self.cueCleanupSequence_ = -1;
                self.destroyOwnedCueLinks();
                if (self.cueReconfiguring_) {
                    self.cueRetireSequence_ = pw_core_sync(self.core_, PW_ID_CORE, 0);
                    if (self.cueRetireSequence_ < 0) self.setError("Cannot retire the old cue links");
                }
            }
            if (sequence == self.cueRetireSequence_) {
                self.cueRetireSequence_ = -1;
                self.refreshRouting();
            }
            if (sequence == self.cueLinksSequence_) {
                self.cueLinksSequence_ = -1;
                self.cueLinksConfirmed_ = true;
                self.refreshRouting();
            }
        });
    }
    static void coreError(void* data, std::uint32_t id, int, int result, const char* message) noexcept
    {
        auto& self = *static_cast<Impl*>(data);
        self.control([&] {
            for (auto& link : self.owned_)
                if (link.proxy && pw_proxy_get_id(reinterpret_cast<pw_proxy*>(link.proxy)) == id) {
                    link.state = PW_LINK_STATE_ERROR; self.refreshRouting(); return;
                }
            if (id != PW_ID_CORE) return;
            // Native protocol errors for a vanished resource are reported on
            // the core. Keep the verified route only if the local proxy is
            // gone too. Link, filter and endpoint failures still gate audio.
            if (result == -ENOENT && self.ready() && message) {
                constexpr std::string_view prefix = "unknown resource ";
                constexpr std::string_view separator = " op:";
                const std::string_view detail(message);
                if (detail.starts_with(prefix)) {
                    std::uint32_t resource = PW_ID_ANY;
                    const auto end = detail.data() + detail.size();
                    const auto parsed = std::from_chars(detail.data() + prefix.size(), end, resource);
                    if (parsed.ec == std::errc{} && resource > PW_ID_CLIENT && resource != PW_ID_ANY &&
                        std::string_view(parsed.ptr, end).starts_with(separator)) {
                        unsigned opcode = 0;
                        const auto operation = std::from_chars(parsed.ptr + separator.size(), end, opcode);
                        if (operation.ec == std::errc{} && operation.ptr == end &&
                            !pw_core_find_proxy(self.core_, resource)) return;
                    }
                }
            }
            self.setError(message);
        });
    }
    static void filterState(void* data, pw_filter_state, pw_filter_state state, const char* error) noexcept
    {
        auto& self = *static_cast<Impl*>(data);
        self.control([&] {
            if (self.shuttingDown_) return;
            self.filterState_ = state;
            if (state == PW_FILTER_STATE_ERROR) self.setError(error);
            else if (state == PW_FILTER_STATE_UNCONNECTED && self.activated_)
                self.setError("PipeWire output filter disconnected");
            self.routingChanged();
        });
    }

    // PipeWire adds and removes buffers on the control loop. Size the
    // staging for each large negotiated plane before the callback uses it.
    static void addOutputBuffer(void*, void*, pw_buffer* buffer) noexcept
    {
        if (!buffer->buffer || buffer->buffer->n_datas != 1) return;
        const auto capacity = buffer->buffer->datas[0].maxsize / sizeof(float);
        if (capacity <= publicationFrames) return;
        try {
            buffer->user_data = new std::vector<float>(capacity);
        } catch (const std::bad_alloc&) {
            // An unstageable output follows the existing buffer-fault path.
        }
    }

    static void removeOutputBuffer(void*, void*, pw_buffer* buffer) noexcept
    {
        delete static_cast<std::vector<float>*>(buffer->user_data);
        buffer->user_data = nullptr;
    }

    // Event tables must outlive listener registration.
    static const pw_node_events& nodeEvents() { static const auto value = [] { pw_node_events v{}; v.version=PW_VERSION_NODE_EVENTS; v.info=nodeInfo; return v; }(); return value; }
    static const pw_device_events& deviceEvents() { static const auto value = [] { pw_device_events v{}; v.version=PW_VERSION_DEVICE_EVENTS; v.info=deviceInfo; v.param=deviceParam; return v; }(); return value; }
    static const pw_port_events& portEvents() { static const auto value = [] { pw_port_events v{}; v.version=PW_VERSION_PORT_EVENTS; v.info=portInfo; return v; }(); return value; }
    static const pw_link_events& observedLinkEvents() { static const auto value = [] { pw_link_events v{}; v.version=PW_VERSION_LINK_EVENTS; v.info=observedLinkInfo; return v; }(); return value; }
    static const pw_link_events& ownedLinkEvents() { static const auto value = [] { pw_link_events v{}; v.version=PW_VERSION_LINK_EVENTS; v.info=ownedLinkInfo; return v; }(); return value; }
    static const pw_proxy_events& ownedProxyEvents() { static const auto value = [] { pw_proxy_events v{}; v.version=PW_VERSION_PROXY_EVENTS; v.bound=ownedBound; v.removed=ownedRemoved; v.error=ownedError; return v; }(); return value; }
    static const pw_metadata_events& metadataEvents() { static const auto value = [] { pw_metadata_events v{}; v.version=PW_VERSION_METADATA_EVENTS; v.property=metadataProperty; return v; }(); return value; }
    static const pw_registry_events& registryEvents() { static const auto value = [] { pw_registry_events v{}; v.version=PW_VERSION_REGISTRY_EVENTS; v.global=global; v.global_remove=globalRemove; return v; }(); return value; }
    static const pw_core_events& coreEvents() { static const auto value = [] { pw_core_events v{}; v.version=PW_VERSION_CORE_EVENTS; v.done=coreDone; v.error=coreError; return v; }(); return value; }
    static const pw_filter_events& filterEvents()
    {
        static const auto value = [] {
            pw_filter_events events{};
            events.version = PW_VERSION_FILTER_EVENTS;
            events.state_changed = filterState;
            events.add_buffer = addOutputBuffer;
            events.remove_buffer = removeOutputBuffer;
            events.process = process;
            return events;
        }();
        return value;
    }

    RoutingSnapshot collectRouting() const
    {
        RoutingSnapshot snapshot;
        snapshot.defaultSinkName = defaultSinkName_;
        for (const auto& [id, watch] : ports_) {
            (void)id;
            auto identity = watch->identity;
            const auto node = nodes_.find(identity.nodeId);
            if (node == nodes_.end()) continue;
            identity.nodeSerial = node->second->serial;
            identity.nodeName = node->second->name;
            identity.nodeDescription = node->second->description;
            if (node->second->profileDevice <= std::uint32_t(std::numeric_limits<std::int32_t>::max())) {
                if (const auto device = devices_.find(node->second->device); device != devices_.end())
                    identity.unavailable = device->second->current.unavailable(static_cast<std::int32_t>(node->second->profileDevice));
            }
            identity.audioSink = node->second->mediaClass == "Audio/Sink" && node->second->state != PW_NODE_STATE_ERROR;
            identity.monitor |= watch->control;
            if (isPlaybackPort(identity)) snapshot.playbackPorts.push_back(std::move(identity));
        }
        return snapshot;
    }
    RoutingSnapshot routingSnapshotUnlocked() const
    {
        auto snapshot = collectRouting();
        snapshot.defaultMaster = resolveAudioRouting(snapshot, {}).master;
        snapshot.master = routes_.master; snapshot.cue = routes_.cue;
        snapshot.masterReady = ready();
        snapshot.cueStatus = cueRouteStatus(snapshot.masterReady);
        snapshot.cueReady = snapshot.cueStatus == CueRouteStatus::Ready;
        snapshot.masterError = error_[0] ? error_.data() : routes_.masterError;
        snapshot.cueError = cueError_;
        return snapshot;
    }
    RoutingSnapshot routingSnapshot() const
    {
        if (loopStarted_) pw_thread_loop_lock(loop_);
        try {
            auto result = routingSnapshotUnlocked();
            if (loopStarted_) pw_thread_loop_unlock(loop_);
            return result;
        } catch (...) {
            if (loopStarted_) pw_thread_loop_unlock(loop_);
            throw;
        }
    }
    bool reconfigureCue(const RoutingConfig& routing)
    {
        if (!loopStarted_) return false;
        pw_thread_loop_lock(loop_);
        try {
            const auto selected = resolveAudioRouting(collectRouting(), RoutingConfig{routing.master, {}});
            const bool accepted = ready() && routes_.master && selected.master &&
                samePortIdentity(routes_.master->left, selected.master->left) &&
                samePortIdentity(routes_.master->right, selected.master->right);
            const bool sameCue = (!routing.cue && !config_.cue) ||
                (routing.cue && config_.cue &&
                    samePortIdentity(routing.cue->left, config_.cue->left) &&
                    samePortIdentity(routing.cue->right, config_.cue->right));
            // A duplicate Apply must not restart link retirement or discard the
            // acknowledgement for the same pair that is currently being linked.
            const bool samePendingCue = sameCue && !cueFailed_ &&
                (cueReconfiguring_ || cueLinksSequence_ >= 0);
            if (accepted && !samePendingCue) {
                config_ = routing;
                setCueGate(false);
                setCueActivity(false);
                cueStatus_.store(CueRouteStatus::Pending, std::memory_order_release);
                cueError_.clear();
                routes_.cue.reset();
                cueLinksConfirmed_ = cueFailed_ = false;
                cueLinksSequence_ = -1;
                cueReconfiguring_ = true;
                cueResetRequest_.fetch_add(1, std::memory_order_release);
                if (cueCleanupSequence_ < 0 && cueRetireSequence_ < 0) {
                    cueCleanupSequence_ = pw_core_sync(core_, PW_ID_CORE, 0);
                    if (cueCleanupSequence_ < 0) setError("Cannot start cue link cleanup");
                }
            }
            pw_thread_loop_unlock(loop_);
            return accepted;
        } catch (...) {
            pw_thread_loop_unlock(loop_);
            throw;
        }
    }
    bool findOutputPorts()
    {
        const auto node = pw_filter_get_node_id(filter_);
        if (node == invalidId) return false;
        outputs_.fill(invalidId);
        for (const auto& [id, port] : ports_)
            if (port->identity.nodeId == node && !port->identity.input)
                for (std::size_t index = 0; index < outputNames.size(); ++index)
                    if (port->identity.portName == outputNames[index]) {
                        if (outputs_[index] != invalidId) { setError("Output filter port names are ambiguous"); return false; }
                        outputs_[index] = id;
                    }
        return std::all_of(outputs_.begin(), outputs_.end(), [](auto id) { return id != invalidId; });
    }
    std::uint32_t destination(std::size_t index) const noexcept
    {
        const auto& pair = index < 2 ? routes_.master : routes_.cue;
        if (!pair) return invalidId;
        return index % 2 ? pair->right.globalId : pair->left.globalId;
    }
    bool createLink(std::size_t index)
    {
        auto& link = owned_[index];
        auto* properties = pw_properties_new(PW_KEY_OBJECT_LINGER, "false", nullptr);
        if (!properties) return false;
        pw_properties_setf(properties, PW_KEY_LINK_OUTPUT_PORT, "%u", outputs_[index]);
        pw_properties_setf(properties, PW_KEY_LINK_INPUT_PORT, "%u", destination(index));
        link.proxy = static_cast<pw_link*>(pw_core_create_object(core_, "link-factory", PW_TYPE_INTERFACE_Link,
            PW_VERSION_LINK, &properties->dict, 0));
        pw_properties_free(properties);
        if (!link.proxy) return false;
        pw_proxy_add_listener(reinterpret_cast<pw_proxy*>(link.proxy), &link.proxyHook, &ownedProxyEvents(), &link);
        pw_link_add_listener(link.proxy, &link.infoHook, &ownedLinkEvents(), &link);
        return true;
    }
    bool routingDiscoveryReady() const
    {
        return discoveryReady_ && std::ranges::none_of(devices_, [](const auto& entry) {
            return entry.second->syncSequence >= 0;
        });
    }

    void routingChanged()
    {
        if (shuttingDown_ || !filter_) return;
        if (discoveryOnly_) return;
        if (!routesCreated_ && routingDiscoveryReady() && findOutputPorts()) {
            routes_ = resolveAudioRouting(collectRouting(), config_);
            cueStatus_.store(routes_.cueStatus, std::memory_order_release);
            cueError_ = routes_.cueError;
            if (!routes_.master) return;
            routesCreated_ = true;
            if (!createLink(0) || !createLink(1)) { setError("Cannot create the owned master links"); return; }
            if (routes_.cue && (!createLink(2) || !createLink(3)))
                failCue(CueRouteStatus::LinkError, "Cannot create both owned cue links; cue remains muted");
            linksSequence_ = pw_core_sync(core_, PW_ID_CORE, 0);
            if (linksSequence_ < 0) setError("Cannot confirm the owned output links");
        }
        refreshRouting();
    }
    static void cueResetComplete(void* data, std::uint64_t) noexcept
    {
        auto& self = *static_cast<Impl*>(data);
        self.control([&] {
            if (self.cueReconfiguring_) self.refreshRouting();
        });
    }

    void installPendingCue()
    {
        if (!cueReconfiguring_ || cueCleanupSequence_ >= 0 || cueRetireSequence_ >= 0 ||
            cueResetApplied_.load(std::memory_order_acquire) != cueResetRequest_.load(std::memory_order_relaxed))
            return;
        // The prior links are gone and the audio thread has discarded any cue
        // PCM retained for that route. Master publication never stopped.
        cueReconfiguring_ = false;
        setCueGate(false);
        auto selected = resolveAudioRouting(collectRouting(), RoutingConfig{routes_.master, config_.cue});
        cueStatus_.store(selected.cueStatus, std::memory_order_release);
        cueError_ = std::move(selected.cueError);
        routes_.cue = std::move(selected.cue);
        if (!routes_.cue) return;
        if (!createLink(2) || !createLink(3)) {
            failCue(CueRouteStatus::LinkError, "Cannot create both owned cue links; cue remains muted");
            return;
        }
        cueLinksSequence_ = pw_core_sync(core_, PW_ID_CORE, 0);
        if (cueLinksSequence_ < 0)
            failCue(CueRouteStatus::LinkError, "Cannot confirm the owned cue links");
    }
    void refreshRouting()
    {
        if (shuttingDown_ || !routesCreated_ || !routes_.master || error_[0]) return;
        installPendingCue();
        const auto check = resolveAudioRouting(collectRouting(), RoutingConfig{routes_.master, routes_.cue});
        if (!check.master) { setError("Master playback endpoint disappeared or changed; select it again"); return; }
        if (routes_.cue && !check.cue) {
            constexpr auto missingCue = "Cue playback endpoint disappeared or changed; select it again";
            if (!cueFailed_) {
                failCue(CueRouteStatus::MissingEndpoint, missingCue);
            } else if (check.cueStatus == CueRouteStatus::MissingEndpoint &&
                       cueStatus_.load(std::memory_order_relaxed) != CueRouteStatus::MissingEndpoint) {
                // Link removal can arrive before the sink disappears from the registry.
                // Update the diagnosis without restarting cue link cleanup.
                cueError_ = missingCue;
                cueStatus_.store(CueRouteStatus::MissingEndpoint, std::memory_order_release);
            }
        }
        for (std::size_t index = 0; index < owned_.size(); ++index) {
            const auto& link = owned_[index];
            if (!link.proxy || (index >= 2 && !routes_.cue)) continue;
            if (link.state < PW_LINK_STATE_INIT ||
                (link.seen && (link.output != outputs_[index] || link.input != destination(index)))) {
                if (index < 2) { setError("Owned master link failed or changed; select the output again"); return; }
                if (!cueFailed_) failCue(CueRouteStatus::LinkError, "Owned cue link failed or changed; select it again");
            }
        }
        if (cueLinksConfirmed_ && routes_.cue && !cueFailed_)
            for (const auto& [id, link] : links_)
                for (std::size_t index = 2; index < 4; ++index)
                    if (link->output == outputs_[index] &&
                        (id != owned_[index].globalId || link->input != destination(index)))
                        failCue(CueRouteStatus::UnexpectedLink, "Unexpected outgoing cue link; cue muted until explicitly reselected");
        const bool cueBufferFailed = cueReadiness_.load(std::memory_order_acquire) & cueBufferFault;
        if (routes_.cue && cueBufferFailed && !cueFailed_)
            failCue(CueRouteStatus::LinkError, "Cue output buffer became unavailable; cue remains muted");
        auto healthy = [&](std::size_t index) {
            const auto& link = owned_[index];
            return link.proxy && link.seen && link.state >= PW_LINK_STATE_PAUSED &&
                link.output == outputs_[index] && link.input == destination(index);
        };
        auto bound = [&](std::size_t index) {
            const auto& link = owned_[index];
            return link.proxy && link.globalId != invalidId && link.seen && link.state >= PW_LINK_STATE_INIT &&
                link.output == outputs_[index] && link.input == destination(index);
        };
        // PipeWire prepares links only while both endpoint nodes are active.
        // Activate the zero-producing filter after exact link identities are
        // confirmed; audio gates still require PAUSED/ACTIVE links below.
        if (linksConfirmed_ && bound(0) && bound(1) && !activated_) {
            activated_ = true;
            if (pw_filter_set_active(filter_, true) < 0) { setError("Cannot activate the routed output filter"); return; }
        }
        const bool master = linksConfirmed_ && healthy(0) && healthy(1);
        masterGate_.store(master, std::memory_order_release);
        const bool cue = master && cueLinksConfirmed_ && routes_.cue && !cueFailed_ && healthy(2) && healthy(3);
        // A paused link is still valid and can resume without reconfiguring
        // the filter. Keep its render gate open but withhold ready status.
        setCueActivity(cue && owned_[2].state == PW_LINK_STATE_ACTIVE &&
            owned_[3].state == PW_LINK_STATE_ACTIVE);
        setCueGate(cue);
        ready_.store(master && activated_ && filterState_ == PW_FILTER_STATE_STREAMING, std::memory_order_release);
    }

    bool hasObsoleteSourceBinding(const RenderCore::Command& command) const noexcept
    {
        using Type = RenderCore::Command::Type;
        switch (command.type) {
        case Type::SeekNextCue:
        case Type::ScratchBegin:
        case Type::ScratchMove:
        case Type::ScratchEnd:
        case Type::ResidentHoldArm:
        case Type::ResidentHoldEnter:
        case Type::ResidentHoldExit:
        case Type::ResidentHoldCancel:
        case Type::HotCue:
        case Type::HotCueClear:
            return command.deck >= sourceGeneration_.size() ||
                command.sourceGeneration != sourceGeneration_[command.deck];
        default:
            return false;
        }
    }

    bool acknowledgeRetiredScratchRelease(const RenderCore::Command& command) const noexcept
    {
        // A paired release of an already retired source is a safe no-op.
        return command.deck < sourceGeneration_.size() &&
            command.type == RenderCore::Command::Type::ScratchEnd && command.scratchToken != 0;
    }

    void consumeCommands(std::size_t limit = TransportQueue::capacity) noexcept
    {
        for (std::size_t count = 0; count < limit; ++count) {
            RenderCore::Command command;
            if (!commands_.tryPop(command)) break;
            const bool applied = hasObsoleteSourceBinding(command) ?
                acknowledgeRetiredScratchRelease(command) : renderer_.apply(command);
            applied ? ++applied_ : ++rejected_;
            lastCommandId_ = command.id;
        }
    }
    bool requestSourceReplacement(std::size_t deck, std::unique_ptr<PreparedPlayback>& candidate,
                                  std::uint64_t generation) noexcept
    {
        if (!ready() || !candidate || replacementPlayback_ || handoff_.busy() ||
            deck >= RenderCore::deckCount || generation <= lastRequestedGeneration_)
            return false;
        const auto source = candidate->sourceRef();
        if (!candidate->configureStemRamps(240)) return false;
        if (!handoff_.request({deck, source, candidate.get(), generation})) return false;
        replacementDeck_ = deck;
        replacementKind_ = SourceHandoff::Kind::Replacement;
        lastRequestedGeneration_ = generation;
        replacementPlayback_ = std::move(candidate);
        return true;
    }
    bool requestSourceContinuation(std::size_t deck, std::unique_ptr<PreparedPlayback>& candidate,
                                   std::uint64_t expectedSourceGeneration,
                                   std::uint64_t expectedTransportRevision, double position,
                                   std::uint64_t generation, std::uint64_t residentHoldRangeId) noexcept
    {
        if (!ready() || !candidate || candidate->isLive() || candidate->errorCode() ||
            replacementPlayback_ || handoff_.busy() || deck >= RenderCore::deckCount ||
            generation <= lastRequestedGeneration_ || generation <= expectedSourceGeneration ||
            !std::isfinite(position) || position < 0 || position >= double(candidate->frames()) ||
            expectedTransportRevision == std::numeric_limits<std::uint64_t>::max())
            return false;
        const auto source = candidate->sourceRef();
        if (!source.setStemGain || !source.stemGain || !candidate->configureStemRamps(240) ||
            !candidate->primedForContinuation(position)) return false;
        if (!handoff_.request({deck, source, candidate.get(), generation, SourceHandoff::Kind::Continuation,
                              expectedSourceGeneration, expectedTransportRevision, position, residentHoldRangeId}))
            return false;
        replacementDeck_ = deck;
        replacementKind_ = SourceHandoff::Kind::Continuation;
        lastRequestedGeneration_ = generation;
        replacementPlayback_ = std::move(candidate);
        return true;
    }
    std::optional<SourceReplacementResult> takeSourceReplacementResult() noexcept
    {
        SourceHandoff::Completion completion;
        if (!handoff_.takeCompletion(completion)) return std::nullopt;
        std::unique_ptr<PreparedPlayback> retired;
        if (completion.installed) {
            retired = std::move(playbacks_[completion.deck]);
            playbacks_[completion.deck] = std::move(replacementPlayback_);
        } else retired = std::move(replacementPlayback_);
        return SourceReplacementResult{completion, std::move(retired)};
    }
    bool submit(const RenderCore::Command& command) noexcept
    {
        if (!ready()) return false;
        const bool global = command.type == RenderCore::Command::Type::MasterGain ||
                            command.type == RenderCore::Command::Type::Crossfader ||
                            command.type == RenderCore::Command::Type::CrossfaderStep ||
                            command.type == RenderCore::Command::Type::CueGain;
        if (!global && handoff_.busy() && command.deck == replacementDeck_ &&
            replacementKind_ == SourceHandoff::Kind::Replacement) return false;
        return commands_.tryPush(command);
    }
    State capture() const noexcept
    {
        State state;
        state.outputFrame = renderer_.frameClock();
        for (std::size_t deck = 0; deck < RenderCore::deckCount; ++deck) {
            state.sourceFrame[deck] = renderer_.sourceFrame(deck);
            state.sourcePosition[deck] = renderer_.sourcePosition(deck);
            state.sourceFrames[deck] = renderer_.sourceFrames(deck);
            state.sourceGeneration[deck] = sourceGeneration_[deck];
            state.transportRevision[deck] = renderer_.transportRevision(deck);
            state.cueFrame[deck] = renderer_.cueFrame(deck);
            state.hotCues[deck] = renderer_.hotCues(deck);
            state.playing[deck] = renderer_.isPlaying(deck);
            state.cueHeld[deck] = renderer_.isCueHeld(deck);
            state.cuePreview[deck] = renderer_.isCuePreviewing(deck);
            state.cueSelected[deck] = renderer_.isCueSelected(deck);
            state.buffering[deck] = renderer_.isBuffering(deck);
            state.starvedFrames[deck] = renderer_.starvedFrames(deck);
            state.sourceReadErrorObserved[deck] = renderer_.readFailed(deck);
            state.scratch[deck] = renderer_.scratchState(deck);
            state.residentHold[deck] = renderer_.residentHoldState(deck);
            state.sourceReadError[deck] = activePlaybacks_[deck]
                ? bool(activePlaybacks_[deck]->errorCode()) ||
                    (state.scratch[deck].active && state.scratch[deck].errorCode != 0)
                : renderer_.readFailed(deck);
            state.deckGain[deck] = renderer_.deckGain(deck);
            for (std::size_t band = 0; band < RenderCore::eqBandCount; ++band)
                state.eqGainDb[deck][band] = renderer_.eqGainDb(deck, band);
            state.stemBank[deck] = renderer_.isStemBank(deck);
            state.loops[deck] = renderer_.loopState(deck);
            state.tempo[deck] = renderer_.tempoState(deck);
            for (std::size_t stem = 0; stem < RenderCore::stemCount; ++stem)
                state.stemGain[deck][stem] = renderer_.stemGain(deck, stem);
        }
        state.masterGain = renderer_.masterGain(); state.cueGain = renderer_.cueGain(); state.meters = meters_;
        state.crossfader = renderer_.crossfader();
        state.applied = applied_; state.rejected = rejected_; state.lastCommandId = lastCommandId_;
        state.callbacks = callbacks_; state.invalidBuffers = invalidBuffers_; state.snapshotDrops = snapshotDrops_;
        const auto& timing = timing_.counters();
        state.maxExecutionNs = timing.maxExecutionNs; state.deadlineMisses = timing.deadlineMisses;
        state.streamFramesMin = streamFramesMax_ ? streamFramesMin_ : 0; state.streamFramesMax = streamFramesMax_;
        state.ready = ready();
        state.cueRouteStatus = cueRouteStatus(state.ready);
        state.cueReady = state.cueRouteStatus == CueRouteStatus::Ready;
        state.graphRate = graphRate_.load(std::memory_order_relaxed);
        return state;
    }
    void accumulateMeters(const RenderCore::Meters& block) noexcept
    {
        auto add = [&](RenderCore::StereoMeter& total, const RenderCore::StereoMeter& part) {
            for (std::size_t channel = 0; channel < 2; ++channel) {
                total.peak[channel] = std::max(total.peak[channel], part.peak[channel]);
                total.rms[channel] += part.rms[channel] * part.rms[channel] * block.blockFrames;
                total.overrangeSamples[channel] = part.overrangeSamples[channel];
            }
        };
        for (std::size_t deck = 0; deck < 2; ++deck) add(meters_.deck[deck], block.deck[deck]);
        add(meters_.master, block.master); add(meters_.cue, block.cue);
        meters_.blockFrames += block.blockFrames;
    }
    void finishMeters() noexcept
    {
        if (!meters_.blockFrames) return;
        auto finish = [&](RenderCore::StereoMeter& meter) {
            for (auto& rms : meter.rms) rms = std::sqrt(rms / meters_.blockFrames);
        };
        for (auto& meter : meters_.deck) finish(meter);
        finish(meters_.master); finish(meters_.cue);
    }

    struct RetainedOutput {
        std::array<std::array<float, publicationFrames>, 4> samples{};
        RenderCore::CueBlock cueBlock;
        CallbackTiming::DriverClock clock;
        std::uint64_t fadingReplacementGeneration = 0;
        bool valid = false, includesCue = false, cueRemixable = false;
        bool retryPausedBlock = false;

        bool matches(const CallbackTiming::DriverClock& now) const noexcept
        {
            const auto capabilities = clockCapabilities();
            if (clock.id != now.id || clock.rateNum != now.rateNum ||
                clock.rateDenom != now.rateDenom || !now.duration ||
                clock.duration != now.duration || (now.flags & capabilities.discontinuityFlag) ||
                now.position < clock.position)
                return false;

            // A filter pause can interrupt publication without advancing
            // the graph. Only retry that exact, still-current cycle.
            if (now.position == clock.position)
                return retryPausedBlock && now.nsec && sameGraphBlock(clock, now);

            // PipeWire advances its cycle counter with the graph. A genuine
            // resync must not turn an old buffer into the first block of a
            // different clock sequence.
            const auto distance = now.position - clock.position;
            const auto cycles = static_cast<std::uint32_t>(now.cycle - clock.cycle);
            return distance % now.duration == 0 &&
                (!capabilities.cycle || distance / now.duration == cycles);
        }
    };

    bool restoreOutput(const CallbackTiming::DriverClock& clock, std::uint32_t frames,
                       const OutputPointers& outputs, bool cue, std::uint64_t replacementGeneration) noexcept
    {
        if (!std::exchange(retained_.valid, false) ||
            retained_.fadingReplacementGeneration != replacementGeneration || !retained_.matches(clock))
            return false;

        std::array<RenderCore::Command, TransportQueue::capacity> pending;
        const auto queued = std::span(pending).first(commands_.pending(pending));
        const auto finalId = queued.empty() ? 0 : queued.back().id;
        std::size_t cueCount = 0, retiredReleases = 0;
        bool deferBatch = false, applyBatch = false;
        std::array<bool, RenderCore::deckCount> markedCue{}, repositioned{};
        std::array<bool, RenderCore::deckCount> exitedLoop{}, latched{};
        // A clear followed by a pad press captures a point, while a
        // second press recalls it. Track occupancy in queue order without
        // editing the renderer before the whole batch is classified.
        std::array<std::array<bool, RenderCore::HotCues::count>, RenderCore::deckCount> pads;
        for (std::size_t deck = 0; deck < pads.size(); ++deck)
            pads[deck] = renderer_.hotCues(deck).set;
        // Compact the snapshot only. Audible jumps and playback changes
        // need a fresh block. Other edits can wait until the next render.
        for (const auto& command : queued) {
            if (hasObsoleteSourceBinding(command)) {
                retiredReleases += acknowledgeRetiredScratchRelease(command);
                continue;
            }
            using Type = RenderCore::Command::Type;
            switch (command.type) {
            case Type::CueOn:
            case Type::CueOff:
            case Type::CueToggle:
            case Type::CueGain:
                pending[cueCount++] = command;
                break;
            case Type::SeekNextCue:
                // RenderCore rejects a vocal cue already reached while
                // rendering the retained block.
                if (command.frame <= renderer_.sourceFrame(command.deck)) break;
                [[fallthrough]];
            case Type::Seek:
            case Type::Jog: {
                // Moving a silent deck must not skip the other deck's
                // recorded block. A CUE press in the same batch can start
                // an audition, so handle that combination on a fresh block.
                const auto deck = command.deck;
                if (deck >= markedCue.size() || markedCue[deck] || !renderer_.isDeckSilentForReplacement(deck))
                    return false;
                repositioned[deck] = true;
                deferBatch = true;
                break;
            }
            case Type::CuePress: {
                // Off its cue point, a paused deck only sets a mark. A
                // release and second press can audition it in this batch.
                const auto deck = command.deck;
                if (deck >= markedCue.size() || markedCue[deck] || repositioned[deck] || renderer_.isPlaying(deck) ||
                    renderer_.isCuePreviewing(deck) || renderer_.scratchState(deck).active ||
                    renderer_.sourceFrame(deck) == renderer_.cueFrame(deck)) return false;
                markedCue[deck] = true;
                deferBatch = true;
                break;
            }
            case Type::ScratchBegin:
            case Type::ScratchEnd: {
                // A stationary touch on a paused platter adds no sound.
                // Check both pre-fader peaks across the retained block so
                // a moving scratch or its release tail still stops promptly.
                const auto deck = command.deck; // Source binding checked above.
                const auto& peak = meters_.deck[deck].peak;
                if (renderer_.isPlaying(deck) || renderer_.isCuePreviewing(deck) || peak[0] != 0 || peak[1] != 0)
                    return false;
                applyBatch = true;
                break;
            }
            case Type::Play:
            case Type::TogglePlayback: {
                // PLAY during a held audition keeps the same audio moving.
                // A second toggle would stop it and needs a fresh render.
                const auto deck = command.deck;
                if (!renderer_.isCuePreviewing(deck) || latched[deck] || renderer_.scratchState(deck).active)
                    return false;
                latched[deck] = true;
                applyBatch = true;
                break;
            }
            case Type::CueRelease:
                if (renderer_.isCuePreviewing(command.deck)) {
                    if (!latched[command.deck]) return false;
                } else {
                    deferBatch = true;
                }
                break;
            case Type::HotCue:
            case Type::HotCueClear:
                // Source binding above has already checked the deck.
                if (command.hotCue < RenderCore::HotCues::count) {
                    auto& occupied = pads[command.deck][command.hotCue];
                    if (command.type == Type::HotCue && occupied) return false;
                    occupied = command.type == Type::HotCue;
                }
                deferBatch = true;
                break;
            case Type::LoopToggle: {
                // EXIT continues from the current frame. RELOOP jumps to IN,
                // including a second toggle on this deck in the same batch.
                const auto deck = command.deck;
                if (deck >= exitedLoop.size() || exitedLoop[deck] || !renderer_.loopState(deck).active)
                    return false;
                exitedLoop[deck] = true;
                deferBatch = true;
                break;
            }
            // Arming recovery and requesting a return at OUT only change
            // future reads. Publish the recorded block before either takes
            // effect. Entering or cancelling a hold still needs fresh PCM.
            case Type::ResidentHoldArm:
            case Type::ResidentHoldExit:
            case Type::LoopIn:
            case Type::TempoPercent:
            case Type::MasterTempo:
            case Type::TempoReset:
            case Type::StemGain:
            case Type::DeckGain:
            case Type::MasterGain:
            case Type::Crossfader:
            case Type::CrossfaderStep:
            case Type::EqGain:
                deferBatch = true;
                break;
            default:
                return false;
            }
        }
        if (applyBatch) {
            // Acknowledge the inspected touch or PLAY in order. A transport
            // revision change invalidates saved cue taps even on another
            // late cycle. Apply mixer edits to the next fresh render.
            consumeCommands(queued.size());
            retained_.cueRemixable = false;
        }
        const bool sendCue = cue && retained_.includesCue;
        const bool remixCue = sendCue && retained_.cueRemixable && !deferBatch && cueCount != 0;
        const auto fullCue = std::span(cueScratch_).first(frames * 2U);
        if (remixCue && !renderer_.remixCue(retained_.cueBlock, queued.first(cueCount), fullCue))
            return false;

        // A source handoff can split the render into two owners. Its final
        // cue samples are valid, but their taps cannot be remixed against one
        // owner. Apply queued cue adjustments with the next fresh render.
        for (std::size_t channel = 0; channel < 2; ++channel)
            std::copy_n(retained_.samples[channel].data(), frames, outputs[channel]);
        if (sendCue) {
            if (remixCue) {
                for (std::size_t frame = 0; frame < frames; ++frame) {
                    outputs[2][frame] = fullCue[frame * 2];
                    outputs[3][frame] = fullCue[frame * 2 + 1];
                }
            } else {
                for (std::size_t channel = 2; channel < outputs.size(); ++channel)
                    std::copy_n(retained_.samples[channel].data(), frames, outputs[channel]);
            }
        }
        if (remixCue) {
            commands_.consumePending(static_cast<std::uint32_t>(queued.size()));
            applied_ += cueCount + retiredReleases;
            rejected_ += queued.size() - cueCount - retiredReleases;
            lastCommandId_ = finalId;
            meters_.cue = renderer_.meters().cue;
        }
        return true;
    }

    static void process(void* data, spa_io_position* position) noexcept
    {
        auto& self = *static_cast<Impl*>(data);
        const auto began = Clock::now();
        const auto cueStateAtEntry = self.cueReadiness_.load(std::memory_order_acquire);
        const auto cueReset = self.cueResetRequest_.load(std::memory_order_acquire);
        const bool resettingCue = cueReset != self.cueResetApplied_.load(std::memory_order_relaxed);
        // Acknowledge only after this callback returns its buffers. Until then
        // the control loop cannot open another cue route on these ports.
        struct CueResetReceipt {
            Impl& self;
            std::uint32_t requested;
            bool pending;
            ~CueResetReceipt()
            {
                if (!pending) return;
                self.cueResetApplied_.store(requested, std::memory_order_release);
                // Without a wake-up, both link barriers can finish before this
                // callback and leave a cue-only rebuild waiting for unrelated I/O.
                pw_loop_signal_event(pw_thread_loop_get_loop(self.loop_), self.cueResetEvent_);
            }
        } cueResetReceipt{self, cueReset, resettingCue};
        const auto cueGeneration = cueStateAtEntry & ~cueStateMask;
        const bool activationChanged = cueGeneration != self.cueOutputGeneration_;
        self.cueOutputGeneration_ = cueGeneration;
        if (resettingCue || activationChanged) {
            self.cueMissedBlock_ = false;
            if (self.lastPublication_) self.lastPublication_->hasCueSamples = false;
            self.retained_.includesCue = self.retained_.cueRemixable = false;
        }
        SourceHandoff::Request replacement;
        const bool replacementPending = self.handoff_.readPending(replacement);
        bool replacementCompleted = false, replacementInstalled = false;
        SourceHandoff::RetiredState retiredState;
        ++self.callbacks_;
        CallbackTiming::DriverClock clock;
        if (position) {
            clock.id = std::atomic_ref<const std::uint32_t>(position->clock.id).load(std::memory_order_relaxed);
            clock.position = std::atomic_ref<const std::uint64_t>(position->clock.position).load(std::memory_order_relaxed);
            clock.nsec = std::atomic_ref<const std::uint64_t>(position->clock.nsec).load(std::memory_order_relaxed);
            clock.duration = position->clock.duration; clock.rateNum = position->clock.rate.num;
            clock.rateDenom = position->clock.rate.denom; clock.flags = position->clock.flags;
#ifdef SPA_IO_CLOCK_FLAG_XRUN_RECOVER
            clock.cycle = std::atomic_ref<const std::uint32_t>(position->clock.cycle).load(std::memory_order_relaxed);
#endif
        }
        const bool durationValid = position && clock.duration && clock.duration <= std::numeric_limits<std::uint32_t>::max();
        const auto frames = durationValid ? static_cast<std::uint32_t>(clock.duration) : 0;
        const bool rateValid = position && clock.rateNum &&
            std::uint64_t(clock.rateDenom) == std::uint64_t(clock.rateNum) * RenderCore::sampleRate;
        const bool canReplay = rateValid && frames && frames <= publicationFrames;
        // The graph may briefly call its former followers on their own clocks
        // during a driver handoff. Until the new graph clock arrives, return
        // empty buffers without consuming source or duplicating the recording.
        const bool unclockedHandoff = durationValid && !clock.nsec && !clock.position &&
            self.playbackInitialized_.load(std::memory_order_acquire);
        if (durationValid && callbackExpired(position->clock, clock)) {
            const auto elapsed = std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - began).count();
            self.timing_.observe(static_cast<std::uint64_t>(elapsed), 0, &clock);
            return;
        }
        // A second invocation for an already published graph cycle owns the
        // same output. Keep its staged PCM and leave transport at its next frame.
        const bool repeated = canReplay && clock.nsec && self.lastPublication_ &&
            sameGraphBlock(self.lastPublication_->clock, clock);
        // A clockless handoff returns empty buffers. Keep both the stamp
        // and its staged samples intact in case the old cycle is retried.
        const bool freshPublication = !repeated && !unclockedHandoff;
        if (freshPublication) self.lastPublication_.reset();

        self.tap_.beginBlock();
        if (position && clock.rateNum)
            self.graphRate_.store(clock.rateDenom / clock.rateNum, std::memory_order_relaxed);
        if (!rateValid && position) self.graphFault_.store(true, std::memory_order_relaxed);
        if (rateValid) self.graphValid_.store(true, std::memory_order_release);
        std::array<pw_buffer*, 4> buffers{};
        OutputPointers outputs{}, mapped{};
        std::array<bool, 4> valid{};
        // An inactive cue link can have buffers before it can consume them.
        // Leave both ports alone until this activation has a live stereo route.
        const bool acquireCue = !resettingCue && self.cueActivationOpen(cueStateAtEntry);
        for (std::size_t index = 0; index < 4; ++index) {
            if (index >= 2 && !acquireCue) continue;
            auto* buffer = buffers[index] = pw_filter_dequeue_buffer(self.portData_[index]);
            if (!buffer || !buffer->buffer || buffer->buffer->n_datas != 1) continue;
            auto& plane = buffer->buffer->datas[0];
            if (frames && plane.data && plane.chunk && frames <= plane.maxsize / sizeof(float) &&
                reinterpret_cast<std::uintptr_t>(plane.data) % alignof(float) == 0) {
                if (frames <= publicationFrames) {
                    outputs[index] = self.publishScratch_[index].data();
                } else {
                    auto* staged = static_cast<std::vector<float>*>(buffer->user_data);
                    if (!staged || frames > staged->size()) continue;
                    outputs[index] = staged->data();
                }
                mapped[index] = static_cast<float*>(plane.data);
                valid[index] = true;
                if (freshPublication) std::fill_n(outputs[index], frames, 0.F);
            }
        }
        // Missing buffers in a superseded callback cannot establish a route fault.
        // Return every buffer acquired here without consuming transport or retained PCM.
        const bool expiredDuringAcquire = durationValid &&
            (unclockedHandoff || callbackExpired(position->clock, clock));
        const bool masterValid = !expiredDuringAcquire && valid[0] && valid[1];
        const bool cueValid = !expiredDuringAcquire && valid[2] && valid[3];
        if (masterValid) self.masterBuffersReady_.store(true, std::memory_order_release);
        bool cue = acquireCue && self.cueActivationOpen(cueStateAtEntry);
        // Classify buffer misses, replay and fresh rendering against one
        // streaming state. Recheck it before publishing the samples.
        const bool playbackReady = self.ready();
        // A ready graph can temporarily lose its buffers while PipeWire
        // renegotiates the quantum. One missing block uses the allowance
        // until the required buffers are seen again.
        const bool readyForQuantum = !expiredDuringAcquire && durationValid && rateValid && playbackReady;
        // Count missing buffers by graph block. A callback can retry a block
        // that was already published or one that is still missing its pair.
        const bool sameMasterMiss = canReplay && clock.nsec && self.masterMissedBlock_ &&
            sameGraphBlock(*self.masterMissedBlock_, clock);
        // A short master buffer can recur until this resize block renders.
        // A different block cannot borrow its resize allowance.
        const bool changingQuantum = readyForQuantum && (!self.masterMissedBlock_ || sameMasterMiss) &&
            self.lastMasterQuantum_ && self.lastMasterQuantum_ != frames;
        // A cue miss must not erase the master's last valid size. Only the
        // cue pair needs a complete publication before another resize grace.
        const bool cueResize = changingQuantum && !self.cueMissedBlock_;
        const bool retryMaster = readyForQuantum && !masterValid &&
            (!self.masterMissedBlock_ || repeated || sameMasterMiss) &&
            self.playbackInitialized_.load(std::memory_order_acquire) &&
            (!buffers[0] || valid[0]) && (!buffers[1] || valid[1]);
        const bool duplicateMasterMiss = retryMaster && (repeated || sameMasterMiss);
        if (readyForQuantum && !repeated) {
            if (masterValid) {
                self.masterMissedBlock_.reset();
                self.lastMasterQuantum_ = frames;
            } else {
                self.masterMissedBlock_ = clock;
            }
        }
        if (cue && playbackReady && rateValid && masterValid && !cueValid) {
            // A paused link may become active before its first usable pair.
            // Once this activation has published stereo, allow one missing
            // block. A returned invalid buffer still faults at a steady quantum.
            const bool onlyMissing = (!buffers[2] || valid[2]) && (!buffers[3] || valid[3]);
            const bool missedPreviousBlock = !repeated && self.cueMissedBlock_;
            // A retry of the same resizing block may see the same short
            // mapping until its first complete stereo pair is published.
            const bool retryingResize = repeated && self.cueMissedBlock_ &&
                self.lastPublication_->cueResize;
            if (!cueResize && !retryingResize && (!onlyMissing ||
                (missedPreviousBlock && (cueStateAtEntry & cuePublished)))) {
                self.markCueBufferFault(cueStateAtEntry);
            }
            // A repeated callback can only replay this block's existing audio.
            if (!repeated) self.cueMissedBlock_ = true;
            cue = false;
        }
        // A recoverable cue miss may be followed by a complete retry of
        // this stamp. Stage its full stereo PCM even without mapped ports.
        bool stageCue = canReplay && acquireCue && self.cueActivationOpen(cueStateAtEntry);
        if (stageCue && !cueValid) {
            for (std::size_t channel = 2; channel < outputs.size(); ++channel)
                outputs[channel] = self.publishScratch_[channel].data();
        }
        std::uint64_t rendered = 0;
        bool capturedCue = false;
        // A continuation preserves the output timeline while it waits for
        // resident OUT. Publish already rendered audio before advancing it.
        // A queued replacement still has the old owners. Publish their
        // pending block before starting the fade. Only bind audio to the
        // replacement once the render thread has actually staged it.
        const auto fadingGeneration = [&]() noexcept {
            return replacementPending && !replacementCompleted && replacement.kind == SourceHandoff::Kind::Replacement &&
                self.stagedGeneration_ == replacement.generation ? replacement.generation : 0;
        };
        bool retainRenderedOutput = true;
        if (self.retained_.valid && (expiredDuringAcquire || clock.position != self.retained_.clock.position))
            self.retained_.retryPausedBlock = false;
        const bool resumed = !repeated && canReplay && playbackReady && masterValid &&
            self.restoreOutput(clock, frames, outputs, cue || stageCue, fadingGeneration());
        // Neither a recoverable buffer miss nor a paused filter advances
        // the renderer. Require the same route, graph and source owners.
        const bool awaitingMaster = self.retained_.valid &&
            (retryMaster || (!playbackReady && self.masterRouteValid())) &&
            self.retained_.fadingReplacementGeneration == fadingGeneration() && self.retained_.matches(clock);
        if (!repeated && !expiredDuringAcquire && !resumed && !awaitingMaster) self.retained_.valid = false;
        if (!durationValid || (!expiredDuringAcquire && playbackReady && !masterValid &&
                               !changingQuantum && !duplicateMasterMiss)) {
            ++self.invalidBuffers_;
            if (!retryMaster) self.bufferFault_.store(true, std::memory_order_relaxed);
        } else if (!repeated && !resumed && playbackReady && rateValid && masterValid) {
            self.consumeCommands(); self.meters_ = {};
            const auto tryContinuation = [&]() noexcept {
                if (!replacementPending || replacementCompleted || replacement.kind != SourceHandoff::Kind::Continuation)
                    return;
                // Commands drained first. A waiting range is revalidated before
                // every prefix; no control can make a stale request cut a loop.
                const auto* previous = self.activePlaybacks_[replacement.deck];
                const auto status = previous && replacement.playback &&
                    self.sourceGeneration_[replacement.deck] == replacement.expectedSourceGeneration &&
                    !replacement.playback->errorCode() && replacement.playback->primedForContinuation(replacement.position) ?
                    self.renderer_.continuationStatus(replacement.deck, replacement.source, replacement.position,
                        replacement.expectedTransportRevision, replacement.residentHoldRangeId) :
                    RenderCore::ContinuationStatus::Invalid;
                if (status == RenderCore::ContinuationStatus::WaitingForHoldOut) return;
                replacementCompleted = true;
                if (status == RenderCore::ContinuationStatus::Ready &&
                    replacement.playback->copyStemMixStateFrom(*previous)) {
                    retiredState = {self.renderer_.sourceFrame(replacement.deck),
                        self.renderer_.starvedFrames(replacement.deck), self.renderer_.readFailed(replacement.deck) ||
                        previous->errorCode()};
                    replacementInstalled = self.renderer_.continueSource(replacement.deck, replacement.source,
                        replacement.position, replacement.expectedTransportRevision, replacement.residentHoldRangeId);
                    if (replacementInstalled) {
                        self.activePlaybacks_[replacement.deck] = replacement.playback;
                        self.sourceGeneration_[replacement.deck] = replacement.generation;
                    }
                }
            };
            if (replacementPending) {
                if (replacement.kind == SourceHandoff::Kind::Continuation) tryContinuation();
                else {
                    if (self.stagedGeneration_ != replacement.generation) {
                        if (self.renderer_.sourceFrames(replacement.deck)) {
                            (void)self.renderer_.cueRelease(replacement.deck);
                            (void)self.renderer_.setPlaying(replacement.deck, false);
                        }
                        self.stagedGeneration_ = replacement.generation;
                    }
                    if (self.renderer_.isDeckSilentForReplacement(replacement.deck)) {
                        retiredState = {self.renderer_.sourceFrame(replacement.deck),
                            self.renderer_.starvedFrames(replacement.deck), self.renderer_.readFailed(replacement.deck) ||
                            (self.activePlaybacks_[replacement.deck] && self.activePlaybacks_[replacement.deck]->errorCode())};
                        replacementInstalled = self.renderer_.replaceSource(replacement.deck, replacement.source);
                        replacementCompleted = true;
                        retainRenderedOutput = replacementInstalled;
                    }
                    if (replacementInstalled) {
                        self.activePlaybacks_[replacement.deck] = replacement.playback;
                        self.sourceGeneration_[replacement.deck] = replacement.generation;
                    }
                }
            }
            for (std::uint32_t offset = 0; offset < frames;) {
                tryContinuation();
                auto count = std::min<std::uint32_t>(scratchFrames, frames - offset);
                const bool heldPrefix = replacementPending && !replacementCompleted && replacement.residentHoldRangeId;
                const auto beforeHold = heldPrefix ? self.renderer_.residentHoldState(replacement.deck) : AudioResidentHoldState{};
                const bool processedHold = heldPrefix && self.renderer_.tempoState(replacement.deck).active;
                if (heldPrefix) {
                    count = std::uint32_t(self.renderer_.continuationPrefixFrames(replacement.deck, count));
                    if (!count) {
                        replacementCompleted = true;
                        continue;
                    }
                }
                auto master = std::span(self.masterScratch_).first(count * 2U);
                auto cuePcm = std::span(self.cueScratch_).first(count * 2U);
                // Never append cue state across an in-block source handoff.
                const bool wholeCue = count == frames || (!replacementPending && (!offset || capturedCue));
                capturedCue = stageCue && self.cueActivationOpen(cueStateAtEntry) && retainRenderedOutput && wholeCue &&
                    (self.renderer_.sourceFrames(0) || self.renderer_.sourceFrames(1));
                const bool produced = capturedCue ?
                    self.renderer_.captureBuses(master, cuePcm, self.retained_.cueBlock, offset) :
                    self.renderer_.renderBuses(master, cuePcm);
                if (!produced) {
                    ++self.invalidBuffers_; self.bufferFault_.store(true, std::memory_order_relaxed); break;
                }
                if (heldPrefix) {
                    const auto afterHold = self.renderer_.residentHoldState(replacement.deck);
                    // A malformed/failed resident prefix cannot leave a borrowed
                    // candidate waiting forever. No wrap was allowed in this span.
                    const bool validAdvance = processedHold
                        ? afterHold.audibleFrame >= beforeHold.audibleFrame && afterHold.audibleFrame <= beforeHold.outFrame &&
                            afterHold.audibleFrame-beforeHold.audibleFrame <= std::uint64_t(std::ceil(1.06*count))+1
                        : afterHold.audibleFrame == beforeHold.audibleFrame+count;
                    if (!afterHold.active || !afterHold.ready || afterHold.rangeId != beforeHold.rangeId ||
                        afterHold.linearFrame != std::uint64_t(replacement.position) || !validAdvance)
                        replacementCompleted = true;
                }
                self.accumulateMeters(self.renderer_.meters());
                self.tap_.push(master);
                const bool cueOpen = self.cueActivationOpen(cueStateAtEntry);
                cue = cue && cueOpen;
                stageCue = stageCue && cueOpen;
                for (std::size_t frame = 0; frame < count; ++frame) {
                    outputs[0][offset + frame] = master[frame * 2];
                    outputs[1][offset + frame] = master[frame * 2 + 1];
                    if (cue || stageCue) {
                        outputs[2][offset + frame] = cuePcm[frame * 2];
                        outputs[3][offset + frame] = cuePcm[frame * 2 + 1];
                    }
                }
                rendered += count; offset += count;
            }
            self.finishMeters();
            if (rendered == frames) tryContinuation(); // OUT may be the last frame of this callback.
            self.streamFramesMin_ = std::min<std::uint64_t>(self.streamFramesMin_, rendered);
            self.streamFramesMax_ = std::max<std::uint64_t>(self.streamFramesMax_, rendered);
        }
        // A control-loop link notification may close the cue gate while this
        // block is rendered. Recheck before handing either cue buffer back.
        const bool cueOpen = acquireCue && self.cueActivationOpen(cueStateAtEntry);
        cue = cue && cueOpen;
        if (repeated && !cueOpen) self.lastPublication_->hasCueSamples = false;
        const bool copyCue = cue && (!repeated || self.lastPublication_->hasCueSamples) &&
            (!resumed || self.retained_.includesCue);

        bool expired = expiredDuringAcquire || (durationValid && callbackExpired(position->clock, clock));
        if (!expired) {
            for (std::size_t index = 0; index < outputs.size(); ++index) {
                if (!valid[index]) continue;
                // A retry can mute cue without changing the saved publication.
                if (index >= 2 && !copyCue) std::fill_n(mapped[index], frames, 0.F);
                else std::copy_n(outputs[index], frames, mapped[index]);
            }
            // The graph can advance during those copies. Only publish extents
            // once the mapped samples are ready and the clock is still current.
            expired = durationValid && callbackExpired(position->clock, clock);
        }
        const bool renderedPlayback = repeated || resumed || rendered != 0;
        std::array<spa_chunk*, 4> queuedChunks{};
        for (std::size_t index = 0; index < 4; ++index) {
            if (!buffers[index]) continue;
            auto* buffer = buffers[index];
            auto* chunk = buffer->buffer && buffer->buffer->n_datas == 1 ?
                buffer->buffer->datas[0].chunk : nullptr;
            buffer->size = 0;
            if (chunk) {
                chunk->offset = 0;
                chunk->stride = sizeof(float);
                chunk->flags = SPA_CHUNK_FLAG_NONE;
                chunk->size = 0;
            }
            if (pw_filter_queue_buffer(self.portData_[index], buffers[index]) < 0) {
                if (index < 2) { ++self.invalidBuffers_; self.bufferFault_.store(true, std::memory_order_relaxed); }
                else self.markCueBufferFault(cueStateAtEntry);
            } else if (valid[index]) {
                queuedChunks[index] = chunk;
            }
        }
        // With RT_PROCESS, PipeWire transfers queued IDs to port IO only
        // after this callback returns. Keep the extents empty while queueing
        // so a cycle change during a return cannot split the stereo block.
        expired = expired || (durationValid && callbackExpired(position->clock, clock));
        bool publishedSamples = false;
        if (!expired && (!renderedPlayback || (masterValid && self.ready()))) {
            // Publish neither channel when its stereo partner is missing.
            const bool publishMaster = queuedChunks[0] && queuedChunks[1];
            // A missing master pair leaves the renderer idle. Do not publish
            // the pre-cleared cue buffers as a block of prefader audio.
            const bool publishCue = publishMaster && queuedChunks[2] && queuedChunks[3] &&
                (copyCue || !renderedPlayback) && cueOpen && self.cueActivationOpen(cueStateAtEntry);
            for (std::size_t index = 0; index < queuedChunks.size(); ++index) {
                if (index < 2 ? publishMaster : publishCue) {
                    queuedChunks[index]->size = frames * sizeof(float);
                    buffers[index]->size = frames;
                    publishedSamples = true;
                }
            }
            if (durationValid && callbackExpired(position->clock, clock)) {
                expired = true;
                for (std::size_t index = 0; index < queuedChunks.size(); ++index) {
                    if (queuedChunks[index]) {
                        queuedChunks[index]->size = 0;
                        buffers[index]->size = 0;
                    }
                }
                publishedSamples = false;
            }
        }
        // Rearm the one-block allowance only after publishing a complete
        // stereo cue. Mapped ports alone can mask alternating master/cue
        // misses or a render that expired before publication.
        const bool confirmCue = !(cueStateAtEntry & cuePublished) || self.cueMissedBlock_;
        if (copyCue && !expired && (repeated || (confirmCue && (rendered == frames || resumed))) &&
            std::ranges::all_of(queuedChunks, [](const auto* chunk) { return chunk && chunk->size; })) {
            self.cueMissedBlock_ = false;
            if ((cueStateAtEntry & cueActive) && !(cueStateAtEntry & cuePublished)) {
                auto expected = cueStateAtEntry;
                self.cueReadiness_.compare_exchange_strong(expected, cueStateAtEntry | cuePublished,
                    std::memory_order_release, std::memory_order_relaxed);
            }
        }
        if (!repeated && !expired && canReplay && clock.nsec && (resumed || rendered == frames) &&
            publishedSamples && queuedChunks[0] && queuedChunks[0]->size && queuedChunks[1] && queuedChunks[1]->size) {
            const bool hasCueSamples = stageCue && self.cueActivationOpen(cueStateAtEntry) &&
                (!resumed || self.retained_.includesCue);
            self.lastPublication_ = PublishedOutput{clock, hasCueSamples, cueResize};
        }
        // A clock change or filter pause can prevent publication after
        // recording. Keep only a complete, wholly unpublished block. Losing
        // the route or failing a master buffer return rules out replay.
        if (!publishedSamples && canReplay && masterValid && retainRenderedOutput &&
            (resumed || rendered == frames) && self.masterRouteValid()) {
            // The recorder and source clocks already own this render. Reuse
            // its samples at the next valid callback without advancing them.
            self.retained_.clock = clock;
            self.retained_.retryPausedBlock = !expired;
            // Finish publishing the fade before installing this replacement.
            self.retained_.fadingReplacementGeneration = fadingGeneration();
            self.retained_.includesCue = stageCue && self.cueActivationOpen(cueStateAtEntry) &&
                (!resumed || self.retained_.includesCue);
            self.retained_.cueRemixable = self.retained_.includesCue &&
                (resumed ? self.retained_.cueRemixable : capturedCue);
            for (std::size_t channel = 0; channel < 2; ++channel)
                std::copy_n(outputs[channel], frames, self.retained_.samples[channel].data());
            // Cue can be rendered even when PipeWire is temporarily missing a
            // cue buffer. Keep that PCM with its matching master block.
            if (self.retained_.includesCue) {
                for (std::size_t channel = 2; channel < outputs.size(); ++channel)
                    std::copy_n(outputs[channel], frames, self.retained_.samples[channel].data());
            }
            self.retained_.valid = true;
        }
        // The deadline covers initial playback only. A later graph-state
        // transition must not turn an established session into a startup timeout.
        if (rendered && !self.bufferFault_.load(std::memory_order_relaxed))
            self.playbackInitialized_.store(true, std::memory_order_release);
        self.tap_.endBlock();
        if (!self.states_.push(self.capture())) ++self.snapshotDrops_;
        if (replacementCompleted)
            (void)self.handoff_.complete(replacementInstalled, retiredState, self.renderer_.frameClock());
        const auto elapsed = static_cast<std::uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now()-began).count());
        self.timing_.observe(elapsed, rendered, position ? &clock : nullptr);
        // PipeWire consumes these extents after the callback returns. A link
        // can pause and reactivate while this block is being published.
        if (queuedChunks[2] && queuedChunks[2]->size && !self.cueActivationOpen(cueStateAtEntry)) {
            for (std::size_t index = 2; index < queuedChunks.size(); ++index) {
                queuedChunks[index]->size = 0;
                buffers[index]->size = 0;
            }
        }
    }

    bool start(std::string& error, const RoutingConfig& config, bool discoveryOnly = false)
    {
        error.clear();
        if (readersStopped_ || startFailed_) { error="A stopped or failed session must be reconstructed before restarting"; return false; }
        if (loop_) {
            if (discoveryOnly != discoveryOnly_) {
                error="Stop the current session before changing discovery/playback mode"; return false;
            }
            error=currentError(); if (error.empty()) return true; failedStart(); return false;
        }
        static std::once_flag initialized;
        std::call_once(initialized, [] { pw_init(nullptr, nullptr); });
        config_=config; discoveryOnly_=discoveryOnly; error_.fill(0); routes_={}; cueError_.clear(); defaultSinkName_.clear();
        shuttingDown_=activated_=routesCreated_=linksConfirmed_=discoveryReady_=cueFailed_=false;
        discoveryRound_=0; discoverySequence_=linksSequence_=cueCleanupSequence_=-1; filterState_=PW_FILTER_STATE_UNCONNECTED;
        cueLinksConfirmed_=cueReconfiguring_=false;
        cueRetireSequence_=cueLinksSequence_=-1;
        cueResetRequest_.store(0); cueResetApplied_.store(0);
        ready_.store(false); masterGate_.store(false); cueGate_.store(false); graphValid_.store(false);
        masterBuffersReady_.store(false); cueReadiness_.store(0);
        masterMissedBlock_.reset();
        cueMissedBlock_ = false;
        playbackInitialized_.store(false);
        bufferFault_.store(false); graphFault_.store(false); graphRate_.store(0);
        cueStatus_.store(config.cue ? CueRouteStatus::Pending : CueRouteStatus::Disabled);
        started_=Clock::now();
        loop_=pw_thread_loop_new("conflux-audio", nullptr);
        if (!loop_) setError("Cannot create PipeWire thread loop");
        else if (!(cueResetEvent_ = pw_loop_add_event(pw_thread_loop_get_loop(loop_), cueResetComplete, this)))
            setError("Cannot register cue reset notification");
        else {
            filter_=pw_filter_new_simple(pw_thread_loop_get_loop(loop_), "CONFLUX manual audio",
                pw_properties_new(PW_KEY_MEDIA_TYPE,"Audio", PW_KEY_MEDIA_CATEGORY,"Filter", PW_KEY_MEDIA_ROLE,"DSP",
                    PW_KEY_MEDIA_CLASS,"Stream/Output/Audio", PW_KEY_NODE_NAME,"conflux-manual-audio",
                    PW_KEY_NODE_AUTOCONNECT,"false", PW_KEY_NODE_DONT_RECONNECT,"true",
                    PW_KEY_NODE_LATENCY,"256/48000", PW_KEY_NODE_RATE,"1/48000", nullptr), &filterEvents(),this);
            if (!filter_) setError("Cannot create PipeWire output filter");
            else {
                for (std::size_t index=0;index<4;++index) {
                    portData_[index]=pw_filter_add_port(filter_,PW_DIRECTION_OUTPUT,PW_FILTER_PORT_FLAG_MAP_BUFFERS,1,
                        pw_properties_new(PW_KEY_FORMAT_DSP,"32 bit float mono audio",PW_KEY_PORT_NAME,outputNames[index],
                            PW_KEY_AUDIO_CHANNEL,index%2 ? "FR":"FL","port.group",index<2 ? "master":"cue",nullptr),nullptr,0);
                    if (!portData_[index]) { setError("Cannot create four mono output ports"); break; }
                }
                if (!error_[0] && pw_filter_connect(filter_,static_cast<pw_filter_flags>(PW_FILTER_FLAG_RT_PROCESS|PW_FILTER_FLAG_INACTIVE),nullptr,0)<0)
                    setError("Cannot connect the inactive output filter");
                if (!error_[0]) {
                    core_=pw_filter_get_core(filter_);
                    if (!core_) setError("Cannot access the output filter core");
                    else {
                        pw_core_add_listener(core_,&coreHook_,&coreEvents(),this);
                        registry_=pw_core_get_registry(core_,PW_VERSION_REGISTRY,0);
                        if (!registry_) setError("Cannot discover audio playback ports");
                        else {
                            pw_registry_add_listener(registry_,&registryHook_,&registryEvents(),this);
                            discoverySequence_=pw_core_sync(core_,PW_ID_CORE,0);
                            if (discoverySequence_<0) setError("Cannot synchronize audio routing discovery");
                        }
                    }
                }
                if (!error_[0]) {
                    if (pw_thread_loop_start(loop_)<0) setError("Cannot start the audio routing loop");
                    else { loopStarted_=true; return true; }
                }
            }
        }
        error=currentError(); failedStart(); return false;
    }
    std::string currentError()
    {
        if (loopStarted_) pw_thread_loop_lock(loop_);
        try {
            if (graphFault_.load(std::memory_order_relaxed)) setError("Audio graph rate is not 48000 Hz; output muted");
            if (bufferFault_.load(std::memory_order_relaxed)) setError("PipeWire master output buffer validation or queueing failed");
            if (loopStarted_) {
                refreshRouting();
                const bool pending = discoveryOnly_ ? !routingDiscoveryReady() :
                    !playbackInitialized_.load(std::memory_order_acquire);
                if (pending && !error_[0] && Clock::now()-started_>=std::chrono::seconds(5))
                    setError(discoveryOnly_ ? "PipeWire routing discovery did not complete within five seconds" :
                        routes_.masterError.empty() ? "PipeWire output routing did not become ready within five seconds" : routes_.masterError.c_str());
            }
            std::string result=error_.data();
            if (loopStarted_) pw_thread_loop_unlock(loop_);
            return result;
        } catch (...) {
            if (loopStarted_) pw_thread_loop_unlock(loop_);
            throw;
        }
    }
    void failedStart() noexcept
    {
        // A start caller may be the GUI/control owner. Do not run producer stop
        // callbacks or join here; retain whole owners for off-thread retirement.
        quiesce();
        startFailed_ = true;
        stopped_ = capture();
    }
    void quiesce() noexcept
    {
        if (loopStarted_) pw_thread_loop_lock(loop_);
        shuttingDown_=true; ready_.store(false); masterGate_.store(false); setCueGate(false);
        if (filter_) pw_filter_set_active(filter_,false);
        for (auto& link:owned_) {
            if (link.proxy) { spa_hook_remove(&link.infoHook); spa_hook_remove(&link.proxyHook); pw_proxy_destroy(reinterpret_cast<pw_proxy*>(link.proxy)); }
            link.proxy=nullptr; link.globalId=invalidId; link.seen=false; link.state=PW_LINK_STATE_INIT;
        }
        if (registry_) {
            spa_hook_remove(&registryHook_);
            for (auto& [id,record]:links_) { (void)id; destroyWatch(*record); } links_.clear();
            for (auto& [id,record]:ports_) { (void)id; destroyWatch(*record); } ports_.clear();
            for (auto& [id,record]:nodes_) { (void)id; destroyWatch(*record); } nodes_.clear();
            for (auto& [id,record]:devices_) { (void)id; destroyWatch(*record); } devices_.clear();
            if (metadata_) { spa_hook_remove(&metadataHook_); pw_proxy_destroy(reinterpret_cast<pw_proxy*>(metadata_)); metadata_=nullptr; }
            metadataId_=invalidId; pw_proxy_destroy(reinterpret_cast<pw_proxy*>(registry_)); registry_=nullptr;
        }
        if (core_) { spa_hook_remove(&coreHook_); core_=nullptr; }
        if (filter_) { pw_filter_disconnect(filter_); pw_filter_destroy(filter_); filter_=nullptr; }
        if (cueResetEvent_) {
            pw_loop_destroy_source(pw_thread_loop_get_loop(loop_), cueResetEvent_);
            cueResetEvent_ = nullptr;
        }
        if (loopStarted_) { pw_thread_loop_unlock(loop_); pw_thread_loop_stop(loop_); loopStarted_=false; }
        if (loop_) { pw_thread_loop_destroy(loop_); loop_=nullptr; }
        retained_.valid = false;
        tap_.quiesce();
        handoff_.quiesce();
        consumeCommands();
        for (std::size_t deck=0;deck<RenderCore::deckCount;++deck)
            if (renderer_.sourceFrames(deck)) renderer_.cueRelease(deck);
        // Callback ownership is now exclusive, including queued transport/CUE
        // drain. Disarm all retained borrows: active, pending, or an installed
        // completion whose old owner has not yet been collected. Persistent
        // playing flags stay intact for a later explicit whole-owner rebuild.
        auto disarm = [](const auto& playback) noexcept {
            if (!playback) return;
            const auto source = playback->sourceRef();
            if (source.residentHoldControl)
                (void)source.residentHoldControl(source.context, AudioResidentHoldCommand::Cancel, 0, 0);
            if (source.setRenderActive) source.setRenderActive(source.context, false);
        };
        for (const auto& playback : playbacks_) disarm(playback);
        disarm(replacementPlayback_);
        State discarded; while (states_.pop(discarded)) {}
    }
    void stop() noexcept
    {
        if (detached_) return;
        quiesce();
        for (auto& playback:playbacks_) if (playback) { playback->stop(); readersStopped_=true; }
        if (replacementPlayback_) { replacementPlayback_->stop(); readersStopped_=true; }
        stopped_=capture();
    }
    StoppedPlaybacks stopAndTakePlaybacks() noexcept
    {
        if (detached_) return {};
        quiesce();
        stopped_ = capture(); // Every borrowed source/health callback is retained here.
        auto replacement = takeSourceReplacementResult();
        StoppedPlaybacks result{std::move(playbacks_), std::move(replacement)};
        activePlaybacks_.fill(nullptr);
        readersStopped_ = detached_ = true;
        return result;
    }

    PlaybackSources playbacks_;
    std::array<PreparedPlayback*,RenderCore::deckCount> activePlaybacks_{};
    std::array<std::uint64_t,RenderCore::deckCount> sourceGeneration_{};
    SourceHandoff handoff_;
    std::unique_ptr<PreparedPlayback> replacementPlayback_;
    std::size_t replacementDeck_ = 0;
    SourceHandoff::Kind replacementKind_ = SourceHandoff::Kind::Replacement;
    std::uint64_t stagedGeneration_ = 0, lastRequestedGeneration_ = 0;
    RenderCore renderer_;
    RecorderTap tap_;
    CallbackTiming timing_{clockCapabilities()};
    RenderCore::Meters meters_{};
    std::array<float, scratchFrames * 2> masterScratch_{};
    std::array<float, publicationFrames * 2> cueScratch_{};
    RetainedOutput retained_;
    std::uint32_t lastMasterQuantum_ = 0; // Real-time callback owned.
    std::optional<CallbackTiming::DriverClock> masterMissedBlock_; // Real-time callback owned.
    bool cueMissedBlock_ = false; // Real-time callback owned.
    std::uint32_t cueOutputGeneration_ = 0; // Real-time callback owned.
    // Keep the previous mapped payload intact until the new PCM is ready.
    std::array<std::array<float, publicationFrames>, 4> publishScratch_{};
    struct PublishedOutput {
        CallbackTiming::DriverClock clock;
        bool hasCueSamples, cueResize;
    };
    std::optional<PublishedOutput> lastPublication_;
    bool readersStopped_=false, detached_=false, startFailed_=false;
    TransportQueue commands_; StateQueue states_;
    pw_thread_loop* loop_=nullptr; pw_filter* filter_=nullptr; pw_core* core_=nullptr; pw_registry* registry_=nullptr;
    pw_metadata* metadata_=nullptr; std::uint32_t metadataId_=invalidId;
    spa_source* cueResetEvent_ = nullptr;
    spa_hook coreHook_{},registryHook_{},metadataHook_{};
    std::map<std::uint32_t,std::unique_ptr<NodeWatch>> nodes_;
    std::map<std::uint32_t,std::unique_ptr<DeviceWatch>> devices_;
    std::map<std::uint32_t,std::unique_ptr<PortWatch>> ports_;
    std::map<std::uint32_t,std::unique_ptr<LinkWatch>> links_;
    std::array<OwnedLink,4> owned_{}; std::array<void*,4> portData_{};
    std::array<std::uint32_t,4> outputs_{invalidId,invalidId,invalidId,invalidId};
    RoutingConfig config_; ResolvedRouting routes_;
    std::string defaultSinkName_,cueError_;
    std::array<char,256> error_{};
    bool loopStarted_=false,shuttingDown_=false,activated_=false,routesCreated_=false,linksConfirmed_=false,discoveryReady_=false,cueFailed_=false,discoveryOnly_=false;
    int discoveryRound_=0,discoverySequence_=-1,linksSequence_=-1,cueCleanupSequence_=-1;
    bool cueReconfiguring_=false,cueLinksConfirmed_=false;
    int cueRetireSequence_=-1,cueLinksSequence_=-1;
    pw_filter_state filterState_=PW_FILTER_STATE_UNCONNECTED;
    static_assert(std::atomic<bool>::is_always_lock_free);
    static_assert(std::atomic<CueRouteStatus>::is_always_lock_free);
    std::atomic<bool> ready_{false},masterGate_{false},graphValid_{false},bufferFault_{false},graphFault_{false};
    std::atomic<bool> cueGate_{false};
    std::atomic<bool> masterBuffersReady_{false};
    std::atomic<bool> playbackInitialized_{false};
    std::atomic<CueRouteStatus> cueStatus_{CueRouteStatus::Disabled};
    static_assert(std::atomic<std::uint32_t>::is_always_lock_free);
    std::atomic<std::uint32_t> graphRate_{0},cueResetRequest_{0},cueResetApplied_{0},cueReadiness_{0};
    Clock::time_point started_{};
    std::uint64_t applied_=0,rejected_=0,lastCommandId_=0,callbacks_=0,invalidBuffers_=0,snapshotDrops_=0;
    std::uint64_t streamFramesMin_=std::numeric_limits<std::uint64_t>::max(),streamFramesMax_=0;
    State stopped_{};
};

LiveSession::LiveSession(std::span<const float> a,std::span<const float> b):LiveSession(a,b,InitialState{}) {}
LiveSession::LiveSession(std::span<const float> a,std::span<const float> b,const InitialState& initial):impl_(std::make_unique<Impl>(a,b,initial)) {}
LiveSession::LiveSession(PreparedSources sources,const InitialState& initial):impl_(std::make_unique<Impl>(sources,initial)) {}
LiveSession::LiveSession(PlaybackSources sources,const InitialState& initial,std::stop_token stop):impl_(std::make_unique<Impl>(std::move(sources),initial,stop)) {}
LiveSession::~LiveSession()=default;
bool LiveSession::start(std::string& error) { return impl_->start(error,{}); }
bool LiveSession::start(std::string& error,const RoutingConfig& routing) { return impl_->start(error,routing); }
bool LiveSession::startDiscovery(std::string& error) { return impl_->start(error,{},true); }
bool LiveSession::reconfigureCue(const RoutingConfig& routing) { return impl_->reconfigureCue(routing); }
bool LiveSession::ready()const noexcept { return impl_->ready(); }
std::string LiveSession::error() { return impl_->currentError(); }
bool LiveSession::submit(const RenderCore::Command& command)noexcept { return impl_->submit(command); }
bool LiveSession::requestSourceReplacement(std::size_t deck,std::unique_ptr<PreparedPlayback>& candidate,std::uint64_t generation)noexcept
{ return impl_->requestSourceReplacement(deck,candidate,generation); }
bool LiveSession::requestSourceContinuation(std::size_t deck,std::unique_ptr<PreparedPlayback>& candidate,
    std::uint64_t expectedSourceGeneration,std::uint64_t expectedTransportRevision,double position,
    std::uint64_t generation,std::uint64_t residentHoldRangeId)noexcept
{ return impl_->requestSourceContinuation(deck,candidate,expectedSourceGeneration,expectedTransportRevision,position,generation,residentHoldRangeId); }
bool LiveSession::sourceReplacementPending()const noexcept { return impl_->handoff_.busy(); }
std::optional<LiveSession::SourceReplacementResult> LiveSession::takeSourceReplacementResult()noexcept
{ return impl_->takeSourceReplacementResult(); }
bool LiveSession::pollState(State& state)noexcept
{
    if (!impl_->states_.pop(state)) return false;
    state.ready=impl_->ready(); return true;
}
RoutingSnapshot LiveSession::routingSnapshot()const { return impl_->routingSnapshot(); }
CallbackTiming::Summary LiveSession::stoppedTimingSummary()const
{
    if (impl_->loop_) throw std::logic_error("Timing summary requires a stopped audio session");
    return impl_->timing_.summary();
}
bool LiveSession::requestRecorder(StereoRecorder* recorder)noexcept { return !impl_->detached_ && !impl_->startFailed_ && impl_->tap_.request(recorder); }
bool LiveSession::recorderChangePending()const noexcept { return impl_->tap_.changePending(); }
bool LiveSession::recorderAttached()const noexcept { return impl_->tap_.attached(); }
void LiveSession::stop()noexcept { impl_->stop(); }
LiveSession::StoppedPlaybacks LiveSession::stopAndTakePlaybacks()noexcept { return impl_->stopAndTakePlaybacks(); }
LiveSession::State LiveSession::stoppedState()const noexcept { return impl_->stopped_; }

} // namespace conflux::audio
