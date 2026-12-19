// SPDX-License-Identifier: AGPL-3.0-or-later
#include "audio/PreparedTempoSource.hpp"
#include "audio/TempoProcessor.hpp"

#include <algorithm>
#include <atomic>
#include <bit>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <fcntl.h>
#include <limits>
#include <new>
#include <stdexcept>
#include <system_error>
#include <thread>
#include <sys/stat.h>
#include <unistd.h>

namespace conflux::audio {
namespace {
constexpr std::uint64_t frameBytes = 2U * sizeof(float);
constexpr std::size_t continuationPrerollFrames = 1000;
constexpr auto maximumSerial = std::numeric_limits<std::uint64_t>::max() / 2U;
static_assert(sizeof(float) == 4 && std::numeric_limits<float>::is_iec559);
static_assert(sizeof(double) == sizeof(std::uint64_t));
static_assert(std::atomic<std::uint64_t>::is_always_lock_free);
static_assert(std::atomic<int>::is_always_lock_free);
static_assert(std::atomic<bool>::is_always_lock_free);
static_assert(PreparedTempoSource::blockFrames == TempoProcessor::maximumBlockFrames);

bool validPercent(double value) noexcept { return std::isfinite(value) && value >= -6 && value <= 6; }
bool sameFile(const struct stat& a, const struct stat& b) noexcept
{
    return S_ISREG(b.st_mode) && a.st_dev == b.st_dev && a.st_ino == b.st_ino && a.st_size == b.st_size &&
        a.st_mtim.tv_sec == b.st_mtim.tv_sec && a.st_mtim.tv_nsec == b.st_mtim.tv_nsec &&
        a.st_ctim.tv_sec == b.st_ctim.tv_sec && a.st_ctim.tv_nsec == b.st_ctim.tv_nsec;
}
} // namespace

class PreparedTempoSource::Impl {
public:
    struct Slot {
        std::array<std::array<float, blockFrames * 2U>, maximumLeaves> leaves{};
        std::uint64_t generation = 0, command = 0;
        std::size_t frames = 0;
        long double nominalStart = 0;
        double nominalStep = 1, requestedPercent = 0, appliedPercent = 0;
        int error = 0;
        bool terminal = false;
    };
    struct Request {
        std::uint64_t serial = 0, generation = 0, frame = 0, initialCommand = 0;
        std::uint64_t loopIn = 0, loopOut = 0;
        double initialPercent = 0, percent = 0, nominalStart = 0;
        bool enabled = false, keyLock = false;
    };

    Impl(std::span<const int> fds, std::uint64_t frames) : frames_(frames), leafCount_(fds.size())
    {
        if ((leafCount_ != 1 && leafCount_ != 4) || !frames_ || frames_ > (std::uint64_t{1} << 53U) ||
            frames_ > std::uint64_t(std::numeric_limits<off_t>::max()) / frameBytes)
            throw std::invalid_argument("Tempo source requires one/four exact nonempty addressable stereo leaves");
        try {
            for (std::size_t leaf = 0; leaf < leafCount_; ++leaf) {
                fds_[leaf] = fcntl(fds[leaf], F_DUPFD_CLOEXEC, 0);
                if (fds_[leaf] < 0)
                    throw std::system_error(errno, std::generic_category(), "Cannot duplicate tempo PCM");
                if (fstat(fds_[leaf], &identities_[leaf]) != 0)
                    throw std::system_error(errno, std::generic_category(), "Cannot inspect tempo PCM");
                const auto& identity = identities_[leaf];
                if (!S_ISREG(identity.st_mode) || identity.st_size < 0 ||
                    std::uint64_t(identity.st_size) != frames_ * frameBytes)
                    throw std::invalid_argument("Tempo PCM requires exact regular stereo geometry");
                const int flags = fcntl(fds_[leaf], F_GETFL);
                if (flags < 0) throw std::system_error(errno, std::generic_category(), "Cannot inspect tempo PCM access");
                if ((flags & O_ACCMODE) == O_WRONLY || (flags & O_PATH))
                    throw std::invalid_argument("Tempo PCM must be readable");
            }
            worker_ = std::jthread([this](std::stop_token stop) { run(stop); });
        } catch (...) {
            closeFiles();
            throw;
        }
    }
    Impl(StreamInput input) : frames_(input.frames), leafCount_(input.leafCount), stream_(input)
    {
        if ((leafCount_ != 1 && leafCount_ != 4) || !frames_ || frames_ > (std::uint64_t{1} << 53U) ||
            !stream_.context || !stream_.read || !stream_.errorCode)
            throw std::invalid_argument("Streaming tempo requires one/four nonempty raw leaves and bounded callbacks");
        if (stream_.cacheLoop) {
            if (!stream_.allowLoops || leafCount_ != maximumLeaves || frames_ < AudioResidentHoldRange::minimumFrames ||
                frames_ > AudioResidentHoldRange::maximumFrames)
                throw std::invalid_argument("Invalid processed recovery cache geometry");
            cycleCapacity_ = AudioResidentHoldRange::maximumProcessedFrames(frames_);
            for (std::size_t leaf = 0; leaf < leafCount_; ++leaf)
                cycle_[leaf] = std::make_unique_for_overwrite<float[]>(cycleCapacity_ * 2U);
        }
        worker_ = std::jthread([this](std::stop_token stop) { run(stop); });
    }
    ~Impl() { stop(); }

    bool outputConfigurationCurrent() const noexcept
    {
        return ownerEnabled_ && !stopped_.load(std::memory_order_relaxed) &&
            (ownerSerial_ == ownerInitialCommand_ || ownerAppliedCommand_ == ownerSerial_);
    }
    bool reserveCommand(bool newGeneration) noexcept
    {
        if (stopped_.load(std::memory_order_relaxed) || ownerError_.load(std::memory_order_relaxed)) return false;
        if (ownerSerial_ == maximumSerial || (newGeneration && ownerGeneration_ == maximumSerial)) {
            ownerEnabled_ = false;
            activeGeneration_.store(0, std::memory_order_seq_cst);
            ownerError_.store(EOVERFLOW, std::memory_order_relaxed);
            return false;
        }
        ++ownerSerial_;
        if (newGeneration) ++ownerGeneration_;
        return true;
    }
    void publish() noexcept
    {
        requestVersion_.store(ownerSerial_ * 2U - 1U, std::memory_order_seq_cst);
        requestGeneration_.store(ownerGeneration_, std::memory_order_seq_cst);
        requestFrame_.store(ownerFrame_, std::memory_order_seq_cst);
        requestNominalStart_.store(std::bit_cast<std::uint64_t>(ownerStartPosition_), std::memory_order_seq_cst);
        requestLoopIn_.store(ownerLoopIn_, std::memory_order_seq_cst);
        requestLoopOut_.store(ownerLoopOut_, std::memory_order_seq_cst);
        requestInitialCommand_.store(ownerInitialCommand_, std::memory_order_seq_cst);
        requestInitialPercent_.store(std::bit_cast<std::uint64_t>(ownerInitialPercent_), std::memory_order_seq_cst);
        requestPercent_.store(std::bit_cast<std::uint64_t>(ownerPercent_), std::memory_order_seq_cst);
        requestKeyLock_.store(ownerKeyLock_, std::memory_order_seq_cst);
        requestEnabled_.store(ownerEnabled_, std::memory_order_seq_cst);
        requestVersion_.store(ownerSerial_ * 2U, std::memory_order_seq_cst);
    }
    bool requestAt(double position, double percent, bool keyLock, bool continuation) noexcept
    {
        if (stream_.read || !std::isfinite(position) || position < 0 || position > double(frames_) ||
            !validPercent(percent)) return false;
        const auto frame = std::uint64_t(position);
        const auto earlier = std::uint64_t(std::lround(continuationPrerollFrames * (1 + percent / 100.)));
        const bool warm = continuation && keyLock && percent != 0 && frame >= earlier && frame < frames_;
        return request(frame, percent, keyLock, 0, 0, position, warm ? earlier : 0);
    }
    bool request(std::uint64_t frame, double percent, bool keyLock,
                 std::uint64_t loopIn, std::uint64_t loopOut, double position,
                 std::uint64_t inputPreroll = 0) noexcept
    {
        if (stream_.read && loopOut && !stream_.allowLoops) return false;
        if (stream_.cacheLoop && (frame != 0 || loopIn != 0 || loopOut != frames_)) return false;
        if (loopOut ? (loopOut > frames_ || loopIn >= loopOut || frame < loopIn || frame >= loopOut ||
                       loopOut - loopIn < AudioLoopState::minimumFrames ||
                       loopOut - loopIn > AudioLoopState::maximumFrames) : loopIn != 0)
            return false;
        if (frame > frames_ || !std::isfinite(position) || position < 0 || position > double(frames_) ||
            std::floor(position) != double(frame) || (loopOut && position != double(frame)) ||
            !validPercent(percent) || !reserveCommand(true)) return false;
        // The preceding synchronous borrow has ended. Invalidate before the
        // worker can observe a newer generation or recycle stale slots.
        ownerEnabled_ = false;
        offset_ = 0;
        ownerFrame_ = frame - inputPreroll;
        ownerStartPosition_ = position;
        ownerLoopIn_ = loopIn;
        ownerLoopOut_ = loopOut;
        ownerWraps_ = 0;
        ownerNominal_ = static_cast<long double>(position);
        ownerPercent_ = ownerInitialPercent_ = percent;
        ownerInitialCommand_ = ownerSerial_;
        ownerKeyLock_ = keyLock;
        ownerHasDsp_ = percent != 0;
        ownerFinished_ = false;
        ownerAppliedCommand_ = 0;
        ownerAppliedPercent_ = 0;
        activeGeneration_.store(ownerGeneration_, std::memory_order_seq_cst);
        ownerEnabled_ = true;
        publish();
        retireStale();
        return true;
    }
    bool tryExitLoop(std::uint64_t frame) noexcept
    {
        // Consuming the current command proves that this generation's
        // worker has reset the exit window and the old speed has drained.
        if (stream_.read || !ownerLoopOut_ || ownerAppliedCommand_ != ownerSerial_ ||
            ownerWraps_ >= exitClaimed || errorCode() || frame != std::uint64_t(nominalPosition()) ||
            !peek().frames) return false;
        auto wraps = ownerWraps_;
        if (!exitWindow_.compare_exchange_strong(wraps, exitClaimed)) return false;
        // OUT can fall inside the current packet. Its unread suffix is
        // already on the new pass. Rebase only this consumer-owned slot
        // before removing the loop mapping. Later slots start after IN.
        auto& slot = slots_[consumed_.load(std::memory_order_relaxed) % liveSlotCount];
        const auto elapsed = static_cast<long double>(offset_) * slot.nominalStep;
        if (slot.nominalStart + elapsed >= ownerLoopOut_)
            slot.nominalStart = ownerNominal_ - elapsed;
        ownerLoopIn_ = ownerLoopOut_ = ownerWraps_ = 0;
        return true;
    }
    bool requestSpeed(double percent) noexcept
    {
        if (!validPercent(percent) || !ownerEnabled_ || ownerFinished_ || errorCode() ||
            (!ownerHasDsp_ && percent != 0)) return false;
        if (percent == ownerPercent_) return !stopped_.load(std::memory_order_relaxed);
        if (stream_.cacheLoop || !reserveCommand(false)) return false;
        ownerPercent_ = percent;
        publish();
        return true;
    }
    bool cancel() noexcept
    {
        if (!reserveCommand(true)) return false;
        ownerEnabled_ = ownerFinished_ = ownerHasDsp_ = false;
        ownerPercent_ = ownerInitialPercent_ = ownerAppliedPercent_ = 0;
        ownerKeyLock_ = false;
        ownerLoopIn_ = ownerLoopOut_ = ownerWraps_ = 0;
        ownerAppliedCommand_ = 0;
        offset_ = 0;
        activeGeneration_.store(ownerGeneration_, std::memory_order_seq_cst);
        publish();
        retireStale();
        return true;
    }

    void retireStale() noexcept
    {
        for (std::size_t examined = 0; examined < liveSlotCount; ++examined) {
            const auto position = consumed_.load(std::memory_order_relaxed);
            if (position == written_.load(std::memory_order_acquire) ||
                (ownerEnabled_ && slots_[position % liveSlotCount].generation == ownerGeneration_)) break;
            offset_ = 0;
            consumed_.store(position + 1U, std::memory_order_release);
        }
    }
    View peek() noexcept
    {
        if (stream_.cacheLoop) {
            if (!ownerEnabled_ || stopped_.load(std::memory_order_relaxed) ||
                cycleGeneration_.load(std::memory_order_acquire) != ownerGeneration_) return {};
            View result;
            result.leafCount = leafCount_;
            result.frames = std::min(blockFrames, cycleFrames_ - offset_);
            result.generation = ownerGeneration_;
            result.nominalStart = nominalPosition();
            result.nominalStep = 1.0 + ownerPercent_ / 100.0;
            result.requestedPercent = result.appliedInputPercent = ownerPercent_;
            for (std::size_t leaf = 0; leaf < leafCount_; ++leaf)
                result.leaves[leaf] = {cycle_[leaf].get() + offset_ * 2U, result.frames * 2U};
            return result;
        }
        retireStale();
        if (!ownerEnabled_ || stopped_.load(std::memory_order_relaxed)) return {};
        const auto position = consumed_.load(std::memory_order_relaxed);
        if (position == written_.load(std::memory_order_acquire)) return {};
        const auto& slot = slots_[position % liveSlotCount];
        if (slot.generation != ownerGeneration_) return {};
        View result;
        result.leafCount = leafCount_;
        result.frames = slot.frames - offset_;
        result.generation = slot.generation;
        result.terminal = slot.terminal && !result.frames;
        result.errorCode = slot.error;
        result.nominalStart = reportedPosition(mapPosition(
            slot.nominalStart + static_cast<long double>(offset_) * slot.nominalStep,
            ownerLoopIn_, ownerLoopOut_), ownerLoopIn_, ownerLoopOut_);
        result.nominalStep = slot.nominalStep;
        result.requestedPercent = slot.requestedPercent;
        result.appliedInputPercent = slot.appliedPercent;
        for (std::size_t leaf = 0; leaf < leafCount_; ++leaf)
            result.leaves[leaf] = std::span<const float>(slot.leaves[leaf]).subspan(offset_ * 2U, result.frames * 2U);
        return result;
    }
    View peekPrepared() noexcept
    {
        const auto view = peek();
        if (!view || stream_.cacheLoop || preparedGeneration_ == ownerGeneration_) return view;
        const auto first = consumed_.load(std::memory_order_relaxed);
        const auto end = written_.load(std::memory_order_acquire);
        bool ready = end - first >= slotCount;
        for (auto cursor = first; cursor < end && cursor - first < slotCount; ++cursor) {
            const auto& slot = slots_[cursor % liveSlotCount];
            if (slot.generation != ownerGeneration_) return {};
            ready = ready || slot.terminal || slot.error;
        }
        if (!ready) return {};
        preparedGeneration_ = ownerGeneration_;
        return view;
    }
    bool canReadPreparedLinear(std::size_t frames) noexcept
    {
        if (stream_.cacheLoop || !frames || frames > blockFrames) return false;
        const auto view = peekPrepared();
        if (!view || view.errorCode || view.terminal) return false;
        if (view.frames >= frames) return true;

        const auto first = consumed_.load(std::memory_order_relaxed);
        const auto end = written_.load(std::memory_order_acquire);
        for (auto position = first; position < end && position - first < slotCount; ++position) {
            const auto& slot = slots_[position % liveSlotCount];
            if (slot.generation != ownerGeneration_ || slot.error) return false;
            const auto available = slot.frames - (position == first ? offset_ : 0U);
            if (available >= frames) return true;
            // A terminal packet with PCM needs another iteration to consume EOF.
            if (slot.terminal) return !available || position - first + 1U < slotCount;
            frames -= available;
        }
        return false;
    }
    bool consume(std::size_t frames) noexcept
    {
        const auto view = peek();
        if (!view || frames > view.frames) return false;
        if (stream_.cacheLoop) {
            if (!frames) return true;
            if (offset_ + frames == cycleFrames_) {
                if (ownerWraps_ == std::numeric_limits<std::uint64_t>::max()) {
                    ownerError_.store(EOVERFLOW, std::memory_order_relaxed);
                    return false;
                }
                ++ownerWraps_;
                offset_ = 0;
            } else {
                offset_ += frames;
            }
            ownerNominal_ = static_cast<long double>(offset_) * frames_ / cycleFrames_;
            ownerAppliedPercent_ = ownerPercent_;
            ownerAppliedCommand_ = ownerSerial_;
            return true;
        }
        const auto position = consumed_.load(std::memory_order_relaxed);
        const auto& slot = slots_[position % liveSlotCount];
        if (!view.frames) {
            if (frames) return false;
            if (slot.terminal && !slot.error) {
                ownerFinished_ = true;
                ownerNominal_ = static_cast<long double>(frames_);
            }
            offset_ = 0;
            consumed_.store(position + 1U, std::memory_order_release);
            return true;
        }
        if (!frames) return true;
        const auto next = slot.nominalStart + static_cast<long double>(offset_ + frames) * slot.nominalStep;
        if (ownerLoopOut_) {
            const auto length = static_cast<long double>(ownerLoopOut_ - ownerLoopIn_);
            const auto prior = slot.nominalStart + static_cast<long double>(offset_) * slot.nominalStep;
            const auto wraps = static_cast<std::uint64_t>(std::floor((next - ownerLoopIn_) / length) -
                std::floor((prior - ownerLoopIn_) / length));
            if (ownerWraps_ > std::numeric_limits<std::uint64_t>::max() - wraps) {
                ownerError_.store(EOVERFLOW, std::memory_order_relaxed);
                return false;
            }
            ownerWraps_ += wraps;
        }
        offset_ += frames;
        ownerNominal_ = mapPosition(next, ownerLoopIn_, ownerLoopOut_);
        ownerAppliedPercent_ = slot.appliedPercent;
        ownerAppliedCommand_ = slot.command;
        if (offset_ == slot.frames && !slot.terminal) {
            offset_ = 0;
            consumed_.store(position + 1U, std::memory_order_release);
        }
        return true;
    }
    AudioTempoState status() noexcept
    {
        const auto view = peek();
        AudioTempoState result;
        result.supported = true;
        result.active = ownerEnabled_ && !stopped_.load(std::memory_order_relaxed);
        result.percent = ownerPercent_;
        result.appliedPercent = ownerAppliedPercent_;
        result.generation = ownerGeneration_;
        result.errorCode = errorCode();
        result.finished = ownerFinished_;
        result.keyLock = ownerKeyLock_;
        result.pending = result.active && !result.finished && !result.errorCode &&
            (!view || ownerAppliedCommand_ != ownerSerial_);
        return result;
    }
    int errorCode() const noexcept
    {
        if (const int code = ownerError_.load(std::memory_order_relaxed)) return code;
        if (stopped_.load(std::memory_order_relaxed)) return 0;
        const auto current = activeGeneration_.load(std::memory_order_seq_cst);
        const auto before = errorGeneration_.load(std::memory_order_seq_cst);
        if (!current || before != current) return 0;
        const int code = workerError_.load(std::memory_order_seq_cst);
        return before == errorGeneration_.load(std::memory_order_seq_cst) &&
            current == activeGeneration_.load(std::memory_order_seq_cst) ? code : 0;
    }
    void stop() noexcept
    {
        if (stopped_.exchange(true, std::memory_order_relaxed)) return;
        worker_.request_stop();
        if (worker_.joinable()) worker_.join();
        ownerEnabled_ = false;
        closeFiles();
    }

    const std::uint64_t frames_;
    const std::size_t leafCount_;
    long double ownerNominal_ = 0;
    std::uint64_t ownerGeneration_ = 0, ownerLoopIn_ = 0, ownerLoopOut_ = 0, ownerWraps_ = 0;
    std::uint64_t preparedGeneration_ = 0;
    double nominalPosition() const noexcept
    { return reportedPosition(ownerNominal_, ownerLoopIn_, ownerLoopOut_); }

private:
    long double mapPosition(long double value, std::uint64_t in, std::uint64_t out) const noexcept
    {
        return out ? static_cast<long double>(in) + std::fmod(value - in, static_cast<long double>(out - in))
                   : std::min(static_cast<long double>(frames_), value);
    }
    static double reportedPosition(long double value, std::uint64_t in, std::uint64_t out) noexcept
    {
        const double result = static_cast<double>(value);
        // A fractional value immediately below a large integer OUT can round
        // up in double; a looping cursor must still remain strictly below OUT.
        return out && result >= double(out) ? std::nextafter(double(out), double(in)) : result;
    }
    bool readRequest(Request& result) const noexcept
    {
        const auto before = requestVersion_.load(std::memory_order_seq_cst);
        if (before & 1U) return false;
        result.generation = requestGeneration_.load(std::memory_order_seq_cst);
        result.frame = requestFrame_.load(std::memory_order_seq_cst);
        result.nominalStart = std::bit_cast<double>(requestNominalStart_.load(std::memory_order_seq_cst));
        result.loopIn = requestLoopIn_.load(std::memory_order_seq_cst);
        result.loopOut = requestLoopOut_.load(std::memory_order_seq_cst);
        result.initialCommand = requestInitialCommand_.load(std::memory_order_seq_cst);
        result.initialPercent = std::bit_cast<double>(requestInitialPercent_.load(std::memory_order_seq_cst));
        result.percent = std::bit_cast<double>(requestPercent_.load(std::memory_order_seq_cst));
        result.keyLock = requestKeyLock_.load(std::memory_order_seq_cst);
        result.enabled = requestEnabled_.load(std::memory_order_seq_cst);
        if (before != requestVersion_.load(std::memory_order_seq_cst)) return false;
        result.serial = before / 2U;
        return true;
    }
    bool current(std::uint64_t generation, std::stop_token stop) const noexcept
    {
        return !stop.stop_requested() && !stopped_.load(std::memory_order_relaxed) &&
            activeGeneration_.load(std::memory_order_seq_cst) == generation;
    }
    int unchanged(std::size_t leaf) const noexcept
    {
        struct stat now{};
        if (fstat(fds_[leaf], &now) != 0) return errno;
        return sameFile(identities_[leaf], now) ? 0 : ESTALE;
    }
    int allUnchanged() const noexcept
    {
        if (stream_.read) {
            const int code = stream_.errorCode(stream_.context);
            return code < 0 ? EINVAL : code;
        }
        for (std::size_t leaf = 0; leaf < leafCount_; ++leaf)
            if (const int code = unchanged(leaf)) return code;
        return 0;
    }
    int readInput(std::uint64_t generation, std::uint64_t frame, std::size_t count,
        std::span<float> packed, std::span<float> stereo, std::stop_token stop,
        std::size_t& actual) const noexcept
    {
        actual = 0;
        const auto channels = leafCount_ * 2U;
        if (stream_.read) {
            if (!current(generation, stop)) return ECANCELED;
            if (const int code = allUnchanged()) return code;
            auto destination = packed.first(count * channels);
            // Detect a provider claiming unwritten/stale samples. This bounded
            // sentinel initialization and all validation stay off callback.
            std::fill(destination.begin(), destination.end(), std::numeric_limits<float>::quiet_NaN());
            const auto part = stream_.read(stream_.context, generation, frame, destination);
            if (!current(generation, stop)) return ECANCELED;
            if (part.failed) {
                const int code = allUnchanged();
                return code ? code : EIO;
            }
            if (part.frames > count || part.positionValid || part.residentHold || part.loopWraps ||
                part.transitionFrame != AudioReadResult::noTransition ||
                (part.finished && frame + part.frames != frames_)) return EINVAL;
            for (const float value : destination.first(part.frames * channels))
                if (!std::isfinite(value)) return EILSEQ;
            if (const int code = allUnchanged()) return code;
            actual = part.frames;
            return 0;
        }
        for (std::size_t leaf = 0; leaf < leafCount_; ++leaf) {
            if (!current(generation, stop)) return ECANCELED;
            if (const int code = unchanged(leaf)) return code;
            const auto bytes = count * frameBytes;
            std::size_t received = 0;
            while (received < bytes) {
                if (!current(generation, stop)) return ECANCELED;
                const auto got = pread(fds_[leaf], reinterpret_cast<char*>(stereo.data()) + received,
                    bytes - received, static_cast<off_t>(frame * frameBytes + received));
                if (got < 0 && errno == EINTR) continue;
                if (got <= 0) return got < 0 ? errno : EIO;
                received += static_cast<std::size_t>(got);
            }
            if (!current(generation, stop)) return ECANCELED;
            for (std::size_t sample = 0; sample < count * 2U; ++sample) {
                if (sample % 256U == 0 && !current(generation, stop)) return ECANCELED;
                if (!std::isfinite(stereo[sample])) return EILSEQ;
                packed[(sample / 2U) * channels + leaf * 2U + sample % 2U] = stereo[sample];
            }
            if (!current(generation, stop)) return ECANCELED;
            if (const int code = unchanged(leaf)) return code;
        }
        actual = count;
        return 0;
    }
    void publishError(std::uint64_t generation, int code) noexcept
    {
        // Zero before replacing errno prevents an external sampler from
        // combining a prior generation with a newly written error value.
        errorGeneration_.store(0, std::memory_order_seq_cst);
        workerError_.store(code > 0 ? code : EIO, std::memory_order_seq_cst);
        errorGeneration_.store(generation, std::memory_order_seq_cst);
    }
    void run(std::stop_token stop) noexcept
    {
        std::unique_ptr<TempoProcessor> processor;
        std::array<float, blockFrames * maximumLeaves * 2U> input{}, output{};
        std::array<float, blockFrames * 2U> stereo{};
        std::uint64_t generation = 0, nextFrame = 0;
        std::uint64_t desiredRevision = 1, appliedRevision = 1, desiredCommand = 0, appliedCommand = 0;
        std::size_t inputFrames = 0, inputOffset = 0, stagedInput = 0;
        double desiredPercent = 0, appliedPercent = 0;
        long double nominal = 0;
        int terminalError = 0;
        bool terminalPending = false, generationDone = true;
        std::size_t partialFrames = 0, continuationDiscard = 0;
        std::size_t warmupFrames = 0, periodFrames = 0, generatedFrames = 0, capturedFrames = 0;
        std::uint64_t firstGenerationSlot = 0;
        bool livePitchLock = false, exited = false;
        std::uint64_t inputWraps = 0, outputWraps = 0;
        auto queueCapacity = [&](std::uint64_t consumed) noexcept {
            // Keep the initial fill at eight slots. Only extend the live R3
            // reserve after playback has retired its first output packet.
            return livePitchLock && consumed > firstGenerationSlot ? liveSlotCount : slotCount;
        };
        auto publishPartial = [&](bool terminal = false) {
            if (!partialFrames) return true;
            if (!current(generation, stop)) return false;
            const auto position = written_.load(std::memory_order_relaxed);
            auto& slot = slots_[position % liveSlotCount];
            slot.frames = partialFrames;
            // Keep the logical zero-frame EOF after the final PCM. Release
            // both together so a callback cannot see an empty queue between them.
            slot.terminal = terminal;
            written_.store(position + 1U, std::memory_order_release);
            partialFrames = 0;
            return true;
        };
        auto publishIfRunningLow = [&] {
            const auto consumed = consumed_.load(std::memory_order_acquire);
            // Keep the startup queue packed. During playback two queued slots
            // can drain before the next input fetch and DSP step finish.
            return !partialFrames || consumed <= firstGenerationSlot ||
                written_.load(std::memory_order_relaxed) - consumed > 2 || publishPartial();
        };
        // Only the worker waits. A metadata boundary can publish its partial
        // packet after DSP has already produced the next revision's samples.
        auto waitForSlot = [&] {
            while (current(generation, stop)) {
                const auto position = written_.load(std::memory_order_relaxed);
                if (position == std::numeric_limits<std::uint64_t>::max()) {
                    publishError(generation, EOVERFLOW);
                    generationDone = true;
                    return false;
                }
                const auto consumed = consumed_.load(std::memory_order_acquire);
                if (position - consumed < queueCapacity(consumed)) return true;
                if (stream_.service) stream_.service(stream_.context);
                std::this_thread::sleep_for(std::chrono::milliseconds(2));
            }
            return false;
        };
        auto initializeSlot = [&](Slot& slot, const Request& request) {
            slot.generation = generation;
            slot.command = appliedCommand;
            slot.frames = 0;
            slot.nominalStart = nominal;
            slot.nominalStep = 1.0 + appliedPercent / 100.0;
            slot.requestedPercent = request.percent;
            slot.appliedPercent = appliedPercent;
            slot.terminal = false;
            slot.error = 0;
        };
        while (!stop.stop_requested() && !stopped_.load(std::memory_order_relaxed)) {
            Request request;
            if (!readRequest(request) || !request.generation) {
                std::this_thread::sleep_for(std::chrono::milliseconds(2));
                continue;
            }
            if (request.generation != generation) {
                processor.reset();
                partialFrames = 0; // Unpublished old-generation audio is never reusable.
                generatedFrames = capturedFrames = 0;
                firstGenerationSlot = written_.load(std::memory_order_relaxed);
                generation = request.generation;
                inputWraps = outputWraps = 0;
                exited = false;
                exitWindow_.store(exitClosed);
                livePitchLock = stream_.read && !stream_.allowLoops && leafCount_ == maximumLeaves &&
                    request.keyLock && request.initialPercent != 0;
                nextFrame = request.frame;
                // The worker reads the earlier input, while every published
                // frame and the owner cursor still start at the requested join.
                continuationDiscard = request.frame < std::uint64_t(request.nominalStart)
                    ? continuationPrerollFrames : 0;
                inputFrames = inputOffset = stagedInput = 0;
                nominal = static_cast<long double>(request.nominalStart);
                desiredPercent = appliedPercent = request.initialPercent;
                desiredCommand = appliedCommand = request.initialCommand;
                desiredRevision = appliedRevision = 1;
                terminalError = 0;
                terminalPending = false;
                generationDone = !request.enabled;
                if (request.enabled && current(generation, stop)) {
                    try {
                        if (const int code = allUnchanged()) throw std::system_error(code, std::generic_category());
                        if (stream_.cacheLoop) {
                            const auto period = static_cast<long double>(frames_) / (1.0 + request.initialPercent / 100.0);
                            warmupFrames = std::size_t(std::ceil(period));
                            periodFrames = std::size_t(std::ceil(2 * period)) - warmupFrames;
                            if (!periodFrames || periodFrames > cycleCapacity_)
                                throw std::runtime_error("Processed recovery period exceeds its capacity");
                        }
                        if (request.frame == frames_) terminalPending = true;
                        else processor = std::make_unique<TempoProcessor>(TempoProcessor::Config{
                            leafCount_ * 2U, request.initialPercent, request.keyLock});
                    } catch (const std::bad_alloc&) { terminalError = ENOMEM; }
                      catch (const std::system_error& error) { terminalError = error.code().value(); }
                      catch (...) { terminalError = EIO; }
                    if (terminalError) {
                        terminalPending = true;
                        publishError(generation, terminalError);
                    }
                }
            }
            if (request.enabled && current(generation, stop) && stream_.service)
                stream_.service(stream_.context);
            if (generationDone || !current(generation, stop)) {
                std::this_thread::sleep_for(std::chrono::milliseconds(2));
                continue;
            }
            const auto position = written_.load(std::memory_order_relaxed);
            if (position == std::numeric_limits<std::uint64_t>::max()) {
                publishError(generation, EOVERFLOW);
                generationDone = true;
                continue;
            }
            const auto consumed = consumed_.load(std::memory_order_acquire);
            if (position - consumed >= queueCapacity(consumed)) {
                std::this_thread::sleep_for(std::chrono::milliseconds(2));
                continue; // No DSP/input feed while the bounded output ring is full.
            }
            std::size_t produced = 0;
            try {
                if (!terminalPending) {
                    if (processor->counts().inputFramesConsumed && processor->phase() == TempoProcessor::Phase::Running &&
                        (request.percent != desiredPercent || request.serial != desiredCommand)) {
                        desiredRevision = processor->requestSpeed(processor->generation(), request.percent);
                        desiredPercent = request.percent;
                        desiredCommand = request.serial;
                    }
                    if (request.loopOut && !stream_.read) {
                        // EXIT can reuse the queue only on the same pass as
                        // the reader and producer. The callback may claim it
                        // during this step, so neither the next input block
                        // nor a full output block at +6% may reach OUT.
                        if (!exited) {
                            const bool safe = inputWraps == outputWraps && inputWraps < exitClaimed &&
                                nextFrame + blockFrames < request.loopOut &&
                                nominal + 2 * blockFrames < request.loopOut;
                            exited = exitWindow_.exchange(safe ? inputWraps : exitClosed) == exitClaimed;
                        }
                        // The same generation can still carry old loop bounds.
                        if (exited) request.loopIn = request.loopOut = 0;
                    }
                    if (inputOffset == inputFrames && request.loopOut && nextFrame == request.loopOut) {
                        nextFrame = request.loopIn;
                        if (!stream_.read) ++inputWraps;
                    }
                    const auto inputEnd = request.loopOut ? request.loopOut : frames_;
                    bool inputUnavailable = false, inputStaged = false;
                    const auto channels = leafCount_ * 2U;
                    if (inputOffset == inputFrames && nextFrame < inputEnd) {
                        const auto wanted = static_cast<std::size_t>(std::min<std::uint64_t>(blockFrames, inputEnd - nextFrame));
                        inputOffset = inputFrames = 0;
                        std::size_t received = 0;
                        const int code = readInput(generation, nextFrame + stagedInput, wanted - stagedInput,
                            std::span(input).subspan(stagedInput * channels), stereo, stop, received);
                        if (code) throw std::system_error(code, std::generic_category());
                        stagedInput += received;
                        // Use stable input geometry for finite, linear R3 streams.
                        if (stream_.read && !request.loopOut && request.keyLock && request.initialPercent != 0 &&
                            stagedInput < wanted) {
                            inputUnavailable = !received;
                            inputStaged = received != 0;
                        } else {
                            inputFrames = stagedInput;
                            nextFrame += inputFrames;
                            stagedInput = 0;
                            inputUnavailable = !inputFrames;
                        }
                    }
                    const auto offered = std::span<const float>(input).subspan(inputOffset * channels,
                        (inputFrames - inputOffset) * channels);
                    const bool eof = !request.loopOut && nextFrame == frames_ && inputOffset == inputFrames;
                    // The consumer may have drained the ready queue during the input read.
                    // Release already processed audio before entering another DSP step.
                    if (!publishIfRunningLow()) continue;
                    const auto step = processor->process(processor->generation(), offered,
                        std::span(output).first((blockFrames - partialFrames) * channels), eof);
                    inputOffset += step.inputFramesUsed;
                    produced = step.outputFrames;
                    if (step.appliedInputConfiguration == desiredRevision &&
                        (step.appliedInputConfiguration != appliedRevision || step.inputFramesUsed)) {
                        appliedRevision = step.appliedInputConfiguration;
                        appliedPercent = desiredPercent;
                        appliedCommand = desiredCommand;
                    }
                    if (step.phase == TempoProcessor::Phase::Finished) {
                        if (const int code = allUnchanged()) throw std::system_error(code, std::generic_category());
                        terminalPending = true;
                    }
                    if (!step.internalProgress && !step.inputFramesUsed && !step.outputFrames && !terminalPending) {
                        if (inputStaged) continue;
                        if (inputUnavailable) {
                            // Empty input is a temporary gap. Pending DSP output
                            // was still allowed to drain above; no EOF or source
                            // advance is synthesized while awaiting a raw prefix.
                            // While the seek gate is closed, keep packing this
                            // slot instead of counting a fragment as a full block.
                            // A playing deck still needs every available prefix.
                            const bool waiting = stream_.reservePending &&
                                stream_.reservePending(stream_.context, generation);
                            if (!waiting && !publishPartial()) continue;
                            std::this_thread::sleep_for(std::chrono::milliseconds(2));
                            continue;
                        }
                        throw std::runtime_error("Prepared tempo worker made no progress");
                    }
                }
            } catch (const std::bad_alloc&) { terminalError = ENOMEM; produced = 0; terminalPending = true; }
              catch (const std::system_error& error) { terminalError = error.code().value(); produced = 0; terminalPending = true; }
              catch (...) { terminalError = EIO; produced = 0; terminalPending = true; }
            if (!current(generation, stop)) continue;
            if (terminalError) publishError(generation, terminalError);
            if (stream_.cacheLoop) {
                if (terminalPending) {
                    if (!terminalError) publishError(generation, EIO);
                    generationDone = true;
                    continue;
                }
                const auto first = generatedFrames < warmupFrames
                    ? std::min(produced, warmupFrames - generatedFrames) : 0U;
                const auto count = std::min(produced - first, periodFrames - capturedFrames);
                const auto channels = leafCount_ * 2U;
                for (std::size_t leaf = 0; leaf < leafCount_; ++leaf)
                    for (std::size_t frame = 0; frame < count; ++frame)
                        for (std::size_t channel = 0; channel < 2U; ++channel)
                            cycle_[leaf][(capturedFrames + frame) * 2U + channel] =
                                output[(first + frame) * channels + leaf * 2U + channel];
                generatedFrames += produced;
                capturedFrames += count;
                if (capturedFrames == periodFrames && current(generation, stop)) {
                    // Only the render owner can replace the generation. A new
                    // request ends its old borrow before the worker can refill.
                    cycleFrames_ = periodFrames;
                    cycleGeneration_.store(generation, std::memory_order_release);
                    generationDone = true;
                    processor.reset();
                }
                continue;
            }
            const auto preroll = std::min(produced, continuationDiscard);
            continuationDiscard -= preroll;
            produced -= preroll;
            if (!produced && !terminalPending) continue;
            if (!produced) {
                if (!terminalError && partialFrames) {
                    if (publishPartial(true)) generationDone = true;
                    continue;
                }
                if (!publishPartial() || !waitForSlot()) continue;
                const auto marker = written_.load(std::memory_order_relaxed);
                auto& slot = slots_[marker % liveSlotCount];
                initializeSlot(slot, request);
                slot.terminal = !terminalError;
                slot.error = terminalError;
                if (!current(generation, stop)) continue;
                written_.store(marker + 1U, std::memory_order_release);
                generationDone = true;
                continue;
            }
            const auto& pending = slots_[written_.load(std::memory_order_relaxed) % liveSlotCount];
            if (partialFrames && (pending.command != appliedCommand ||
                pending.appliedPercent != appliedPercent || pending.requestedPercent != request.percent)) {
                if (!publishPartial() || !waitForSlot()) continue;
            }
            auto& slot = slots_[written_.load(std::memory_order_relaxed) % liveSlotCount];
            if (!partialFrames) initializeSlot(slot, request);
            // Compatible DSP fragments share one existing slot. Small retrieves
            // must not consume the eight-slot reserve with mostly unused space.
            const auto channels = leafCount_ * 2U;
            for (std::size_t leaf = 0; leaf < leafCount_; ++leaf)
                for (std::size_t frame = 0; frame < produced; ++frame)
                    for (std::size_t channel = 0; channel < 2U; ++channel)
                        slot.leaves[leaf][(partialFrames + frame) * 2U + channel] =
                            output[(preroll + frame) * channels + leaf * 2U + channel];
            partialFrames += produced;
            const auto endPosition = nominal + static_cast<long double>(produced) * slot.nominalStep;
            if (request.loopOut && !stream_.read && endPosition >= request.loopOut)
                outputWraps += static_cast<std::uint64_t>(std::floor((endPosition - request.loopIn) /
                    (request.loopOut - request.loopIn)));
            nominal = mapPosition(endPosition, request.loopIn, request.loopOut);
            if (terminalPending) {
                if (publishPartial(true)) generationDone = true;
            } else if (partialFrames == blockFrames) {
                (void)publishPartial();
            } else {
                (void)publishIfRunningLow();
            }
        }
    }
    void closeFiles() noexcept
    {
        for (auto& fd : fds_) if (fd >= 0) { close(fd); fd = -1; }
    }

    const StreamInput stream_{};
    std::array<std::unique_ptr<float[]>, maximumLeaves> cycle_;
    std::size_t cycleCapacity_ = 0, cycleFrames_ = 0;
    std::atomic<std::uint64_t> cycleGeneration_{0};
    std::array<int, maximumLeaves> fds_{-1, -1, -1, -1};
    std::array<struct stat, maximumLeaves> identities_{};
    std::array<Slot, liveSlotCount> slots_{};
    static constexpr auto exitClosed = std::numeric_limits<std::uint64_t>::max();
    static constexpr auto exitClaimed = exitClosed - 1U;
    std::atomic<std::uint64_t> exitWindow_{exitClosed};
    std::atomic<std::uint64_t> written_{0}, consumed_{0};
    std::atomic<std::uint64_t> activeGeneration_{0}, errorGeneration_{0};
    std::atomic<int> workerError_{0}, ownerError_{0};
    std::atomic<bool> stopped_{false};
    std::atomic<std::uint64_t> requestVersion_{0}, requestGeneration_{0}, requestFrame_{0}, requestInitialCommand_{0};
    std::atomic<std::uint64_t> requestInitialPercent_{0}, requestPercent_{0}, requestNominalStart_{0};
    std::atomic<std::uint64_t> requestLoopIn_{0}, requestLoopOut_{0};
    std::atomic<bool> requestKeyLock_{false}, requestEnabled_{false};
    std::uint64_t ownerSerial_ = 0, ownerFrame_ = 0, ownerInitialCommand_ = 0, ownerAppliedCommand_ = 0;
    double ownerPercent_ = 0, ownerInitialPercent_ = 0, ownerAppliedPercent_ = 0, ownerStartPosition_ = 0;
    std::size_t offset_ = 0;
    bool ownerEnabled_ = false, ownerFinished_ = false, ownerKeyLock_ = false, ownerHasDsp_ = false;
    std::jthread worker_;
};

PreparedTempoSource::PreparedTempoSource(std::span<const int> fds, std::uint64_t frames)
    : impl_(std::make_unique<Impl>(fds, frames)) {}
PreparedTempoSource::PreparedTempoSource(StreamInput input)
    : impl_(std::make_unique<Impl>(input)) {}
PreparedTempoSource::~PreparedTempoSource() = default;
bool PreparedTempoSource::request(std::uint64_t frame, double percent, bool keyLock,
                                  std::uint64_t loopIn, std::uint64_t loopOut) noexcept
{ return impl_->request(frame, percent, keyLock, loopIn, loopOut, double(frame)); }
bool PreparedTempoSource::requestAt(double position, double percent, bool keyLock, bool continuation) noexcept
{ return impl_->requestAt(position, percent, keyLock, continuation); }
bool PreparedTempoSource::tryExitLoop(std::uint64_t frame) noexcept { return impl_->tryExitLoop(frame); }
bool PreparedTempoSource::requestSpeed(double percent) noexcept { return impl_->requestSpeed(percent); }
bool PreparedTempoSource::outputConfigurationCurrent() const noexcept { return impl_->outputConfigurationCurrent(); }
bool PreparedTempoSource::cancel() noexcept { return impl_->cancel(); }
PreparedTempoSource::View PreparedTempoSource::peek() noexcept { return impl_->peek(); }
PreparedTempoSource::View PreparedTempoSource::peekPrepared() noexcept { return impl_->peekPrepared(); }
bool PreparedTempoSource::canReadPreparedLinear(std::size_t frames) noexcept { return impl_->canReadPreparedLinear(frames); }
bool PreparedTempoSource::consume(std::size_t frames) noexcept { return impl_->consume(frames); }
double PreparedTempoSource::nominalPosition() const noexcept { return impl_->nominalPosition(); }
std::uint64_t PreparedTempoSource::loopWraps() const noexcept { return impl_->ownerWraps_; }
std::uint64_t PreparedTempoSource::generation() const noexcept { return impl_->ownerGeneration_; }
AudioTempoState PreparedTempoSource::status() noexcept { return impl_->status(); }
int PreparedTempoSource::errorCode() const noexcept { return impl_->errorCode(); }
void PreparedTempoSource::stop() noexcept { impl_->stop(); }

} // namespace conflux::audio
