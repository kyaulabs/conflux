// SPDX-License-Identifier: AGPL-3.0-or-later
#include "library/PreparedTrackStore.hpp"
#include "library/LiveStemObservations.hpp"
#include "audio/PreparedPlayback.hpp"
#include "audio/LiveSession.hpp"
#include "audio/RenderCore.hpp"
#include "audio/StemRateConverter.hpp"
#include "StemServiceFixture.hpp"

#include <QCryptographicHash>
#include <QDir>
#include <QFile>
#include <QFileInfo>
#include <QJsonDocument>
#include <QJsonObject>
#include <QTemporaryDir>
#include <QtTest>
#include <algorithm>
#include <array>
#include <atomic>
#include <bit>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <csignal>
#include <future>
#include <filesystem>
#include <iostream>
#include <optional>
#include <poll.h>
#include <span>
#include <stdexcept>
#include <stop_token>
#include <string>
#include <string_view>
#include <thread>
#include <vector>
#include <unistd.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <sys/wait.h>

namespace {
using conflux::audio::PreparedAudio;
using conflux::audio::PreparedPlayback;
using conflux::audio::LiveSession;
using conflux::audio::RenderCore;
using conflux::library::PreparedLiveStemTrack;
using conflux::library::PreparedTrackStore;
using conflux::test::StemServiceFixture;
using Clock = std::chrono::steady_clock;
constexpr std::uint64_t hop = 257985;
std::uint64_t nextToken() { static std::atomic<std::uint64_t> token{100}; return token.fetch_add(1) + 1; }

void require(bool condition, const char* message)
{ if (!condition) throw std::runtime_error(message); }
template<class F> void checked(F&& fn)
{ try { fn(); } catch (const std::exception& error) { QFAIL(error.what()); } }
template<class E, class F> bool rejects(F&& fn, const char* text = "")
{
    try { fn(); }
    catch (const std::exception& error) {
        return dynamic_cast<const E*>(&error) && std::string(error.what()).find(text) != std::string::npos;
    }
    return false;
}
template<class F> bool await(F&& fn, std::chrono::milliseconds timeout = std::chrono::seconds(10))
{
    const auto deadline = Clock::now() + timeout;
    do {
        if (fn()) return true; // A successful render predicate is never invoked twice.
        std::this_thread::sleep_for(std::chrono::milliseconds(2));
    } while (Clock::now() < deadline);
    return false;
}
void put32(QByteArray& bytes, std::uint32_t value)
{ for (unsigned shift = 0; shift < 32; shift += 8) bytes.append(char(value >> shift)); }
void put16(QByteArray& bytes, std::uint16_t value)
{ bytes.append(char(value)); bytes.append(char(value >> 8)); }
std::array<float, 2> original(std::uint64_t frame)
{
    return {1.5F + float(int(frame % 7) - 3) / 32.F,
            -.75F + float(int(frame % 11) - 5) / 64.F};
}
void writeAll(QFile& file, const QByteArray& bytes)
{ require(file.write(bytes) == bytes.size(), "Cannot write bounded bridge fixture"); }
void writeSource(const QString& path, std::uint64_t frames)
{
    QFile file(path); require(file.open(QIODevice::WriteOnly | QIODevice::NewOnly), "Cannot create bridge source");
    QByteArray header("RIFF", 4); put32(header, std::uint32_t(36 + frames * 8));
    header.append("WAVEfmt ", 8); put32(header, 16); put16(header, 3); put16(header, 2);
    put32(header, 44100); put32(header, 44100 * 8); put16(header, 8); put16(header, 32);
    header.append("data", 4); put32(header, std::uint32_t(frames * 8)); writeAll(file, header);
    for (std::uint64_t first = 0; first < frames;) {
        const auto count = std::min<std::uint64_t>(4096, frames - first);
        QByteArray bytes; bytes.reserve(qsizetype(count * 8));
        for (std::uint64_t f = 0; f < count; ++f)
            for (float sample : original(first + f)) put32(bytes, std::bit_cast<std::uint32_t>(sample));
        writeAll(file, bytes); first += count;
    }
    require(file.flush(), "Cannot flush bridge source");
}
QByteArray readBytes(const QString& path)
{
    QFile file(path); require(file.open(QIODevice::ReadOnly), "Cannot read bridge evidence");
    require(file.size() <= 256 * 1024, "Bridge fixture evidence exceeded its bound");
    return file.readAll();
}
QByteArray digestFile(const QString& path)
{
    QFile file(path); require(file.open(QIODevice::ReadOnly), "Cannot hash bridge fixture");
    QCryptographicHash hash(QCryptographicHash::Sha256);
    while (!file.atEnd()) { const auto bytes = file.read(32768); require(!bytes.isEmpty(), "Fixture hash read failed"); hash.addData(bytes); }
    return hash.result().toHex();
}
QByteArray inputDigest(std::uint64_t frames)
{
    QCryptographicHash hash(QCryptographicHash::Sha256);
    for (std::uint64_t first = 0; first < frames;) {
        const auto count = std::min<std::uint64_t>(4096, frames - first);
        QByteArray block; block.reserve(qsizetype(count * 8));
        for (std::uint64_t f = 0; f < count; ++f)
            for (float value : original(first + f)) put32(block, std::bit_cast<std::uint32_t>(value));
        hash.addData(block); first += count;
    }
    return hash.result().toHex();
}
std::vector<float> overview(std::uint64_t frames)
{
    const auto bins = std::min<std::uint64_t>(512, frames);
    std::vector<float> peaks(std::size_t(bins), 0.F); float maximum = 0;
    for (std::uint64_t b = 0; b < bins; ++b) {
        const auto begin = (b * frames + bins - 1) / bins;
        const auto end = ((b + 1) * frames + bins - 1) / bins;
        for (auto frame = begin; frame < end; ++frame)
            for (float value : original(frame)) peaks[std::size_t(b)] = std::max(peaks[std::size_t(b)], std::abs(value));
        maximum = std::max(maximum, peaks[std::size_t(b)]);
    }
    if (maximum > 0) for (auto& peak : peaks) peak /= maximum;
    return peaks;
}
std::vector<QJsonObject> trace(const StemServiceFixture& fixture)
{
    if (!QFileInfo::exists(fixture.marker(".trace"))) return {};
    std::vector<QJsonObject> result;
    const auto bytes = readBytes(fixture.marker(".trace"));
    const auto last = bytes.lastIndexOf('\n');
    if (last < 0) return {}; // Only the unfinished trailing fixture row is ignored.
    for (const auto& line : bytes.first(last + 1).split('\n')) {
        if (line.isEmpty()) continue;
        const auto document = QJsonDocument::fromJson(line);
        require(document.isObject(), "Fixture trace was truncated"); result.push_back(document.object());
    }
    return result;
}
std::size_t count(const StemServiceFixture& fixture, const char* key, const char* value)
{
    const auto rows = trace(fixture);
    return std::size_t(std::ranges::count_if(rows, [&](const auto& row) { return row.value(key).toString() == value; }));
}
PreparedTrackStore::Limits limits(bool large = false)
{
    PreparedTrackStore::Limits result;
    result.maxPreparedBytes = large ? 8 * 1024 * 1024 : 8192;
    result.maxCacheBytes = 128ULL * 1024 * 1024;
    return result;
}
void touch(const QString& path)
{ conflux::test::writeFixtureBytes(path, "release\n"); }
void assertGone(const QString& pidFile)
{
    const auto pid = readBytes(pidFile).trimmed().toLongLong();
    require(pid > 1, "Fixture did not record an owned PID");
    require(kill(pid_t(pid), 0) == -1 && errno == ESRCH, "Owned fixture process survived cleanup");
}
QStringList rootNames(const QString& root)
{ return QDir(root).entryList(QDir::AllEntries | QDir::Hidden | QDir::NoDotAndDotDot); }

// Complete-file converter is an independent reference for the live converter.
// Files and pread buffers remain bounded; no full-track float vector is needed.
std::vector<PreparedAudio> references(const QString& directory, std::uint64_t frames)
{
    std::vector<PreparedAudio> result; result.reserve(4);
    for (unsigned role = 0; role < 4; ++role) {
        QFile raw(QDir(directory).filePath(QString("reference-%1.f32").arg(role)));
        require(raw.open(QIODevice::ReadWrite | QIODevice::NewOnly), "Cannot create reference");
        for (std::uint64_t first = 0; first < frames;) {
            const auto n = std::min<std::uint64_t>(4096, frames - first);
            QByteArray bytes; bytes.reserve(qsizetype(n * 8));
            for (std::uint64_t f = 0; f < n; ++f)
                for (float value : original(first + f)) {
                    const auto scaled = float(double(value) * (role + 1) / 4.0);
                    put32(bytes, std::bit_cast<std::uint32_t>(scaled));
                }
            writeAll(raw, bytes); first += n;
        }
        require(raw.flush(), "Cannot flush reference");
        result.push_back(conflux::audio::prepareStemOutput(raw.handle(), frames,
            8 * 1024 * 1024, {}, std::filesystem::path(QFile::encodeName(directory).constData())));
    }
    return result;
}
void preadAll(int descriptor, std::uint64_t first, std::span<float> samples)
{
    std::size_t done = 0;
    while (done < samples.size_bytes()) {
        const auto n = pread(descriptor, reinterpret_cast<char*>(samples.data()) + done,
            samples.size_bytes() - done, off_t(first * 8 + done));
        if (n < 0 && errno == EINTR) continue;
        require(n > 0, "Cannot read exact reference PCM"); done += std::size_t(n);
    }
}
conflux::audio::AudioSource peer()
{
    return {1000000000, nullptr, nullptr,
        [](void*, std::uint64_t, std::span<float> output) noexcept {
            for (std::size_t i = 0; i < output.size(); i += 2) { output[i] = .0625F; output[i + 1] = -.03125F; }
            return conflux::audio::AudioReadResult{output.size() / 2, false};
        }, nullptr};
}
void selectRole(RenderCore& core, unsigned role)
{
    for (unsigned index = 0; index < 4; ++index)
        require(core.setStemGain(0, index, index == role ? 1.F : 0.F), "Cannot select real bank role");
}
std::size_t compareBlock(RenderCore& core, const PreparedAudio& reference, std::size_t frames)
{
    const auto before = core.sourceFrame(0), clock = core.frameClock();
    std::array<float, 1024 * 2> output{}, expected{};
    require(frames && frames <= 1024, "Invalid comparison block");
    require(core.render(std::span(output).first(frames * 2)), "Render rejected a valid block");
    const auto delivered = std::size_t(core.sourceFrame(0) - before);
    require(delivered <= frames, "Target cursor advanced past delivered prefix");
    if (delivered) preadAll(reference.descriptor(), before, std::span(expected).first(delivered * 2));
    for (std::size_t frame = 0; frame < frames; ++frame) {
        const float left = float((frame < delivered ? double(expected[frame * 2]) : 0.0) + .0625);
        const float right = float((frame < delivered ? double(expected[frame * 2 + 1]) : 0.0) - .03125);
        require(std::bit_cast<std::uint32_t>(output[frame * 2]) == std::bit_cast<std::uint32_t>(left) &&
            std::bit_cast<std::uint32_t>(output[frame * 2 + 1]) == std::bit_cast<std::uint32_t>(right),
            "Actual live bank/peer samples differ from independent reference; no mix substitution allowed");
    }
    require(core.frameClock() == clock + frames && core.sourceFrame(1) == core.frameClock(),
            "Independent peer/output clocks did not advance exactly once");
    return delivered;
}
void stop(PreparedLiveStemTrack& track)
{ track.playback->stop(); track.playback.reset(); }

using Observations = conflux::library::LiveStemObservations;
using Observation = Observations::Record;
using ObservationKind = Observations::Kind;
void drainObservations(const std::shared_ptr<Observations>& handle, std::vector<Observation>& rows)
{
    Observation row;
    for (std::size_t n = 0; n < Observations::capacity && handle->tryPop(row); ++n) rows.push_back(row);
}
const Observation& uniqueObservation(const std::vector<Observation>& rows, ObservationKind kind)
{
    const auto found = std::ranges::find_if(rows, [=](const auto& row) { return row.kind == kind; });
    require(found != rows.end() && std::ranges::count_if(rows, [=](const auto& row) { return row.kind == kind; }) == 1,
            "Missing or duplicated required observation");
    return *found;
}
QByteArray observationSha(const Observations::Sha256Hex& value)
{ return QByteArray(value.data(), qsizetype(value.size())); }
void checkEmptyObservation(const std::shared_ptr<Observations>& handle)
{
    Observation sentinel;
    sentinel.kind = ObservationKind::PacketDiscarded; sentinel.ordinal = 999;
    sentinel.observedNs = 123; sentinel.outputFrames48000 = 71;
    sentinel.hopServicePresent = true; sentinel.hopServiceMs = .125;
    require(!handle->tryPop(sentinel) && sentinel.kind == ObservationKind::PacketDiscarded && sentinel.ordinal == 999 &&
        sentinel.observedNs == 123 && sentinel.outputFrames48000 == 71 && sentinel.hopServicePresent && sentinel.hopServiceMs == .125,
        "Empty observation read modified its caller's output");
}

// Only these tests extend the existing independent pipe fixture. Its final
// computation/ACK and close remain real subprocess work, not observation mocks.
StemServiceFixture diagnosticDrainFixture(const QString& directory, const QByteArray& mode)
{
    auto fixture = conflux::test::makeStemServiceFixture(directory);
    auto script = readBytes(fixture.service);
    auto replace = [&](const QByteArray& before, const QByteArray& after) {
        require(script.count(before) == 1, "Diagnostic fixture anchor changed");
        script.replace(before, after);
    };
    script.prepend("DRAIN_MODE = '" + mode + "'\n");
    replace("    global cursor, sequence, chunks, saw_two\n", R"PY(    global cursor, sequence, chunks, saw_two
    if DRAIN_MODE == 'tail' and cursor:
        marker('.tail-wait').touch()
        while not marker('.tail-release').exists() and not stop and time.monotonic() < deadline:
            time.sleep(.005)
)PY");
    replace("    if MODE in ['timing', 'timing-no-hop', 'timing-partial', 'timing-zero']:\n", R"PY(    if DRAIN_MODE == 'tail':
        event.update(inference_reused=True, overlap_ms=.125, hop_service_ms=350.125 if chunks else .125)
        if chunks: event['preroll_request_id'] = 3
    if MODE in ['timing', 'timing-no-hop', 'timing-partial', 'timing-zero']:
)PY");
    replace("            elif kind == 'ack':\n", R"PY(            elif kind == 'ack':
                if DRAIN_MODE == 'tail' and command['sequence'] == 2:
                    marker('.ack-wait').touch()
                    while not marker('.ack-release').exists() and not stop and time.monotonic() < deadline:
                        time.sleep(.005)
)PY");
    replace("                accepted.update(lease, current_generation=generation)\n", R"PY(                accepted.update(lease, current_generation=generation)
                trace({'fixture': 'ack-settled', 'sequence': lease['sequence']})
)PY");
    replace("            elif kind == 'close': closing = True\n", R"PY(            elif kind == 'close':
                marker('.close-wait').touch()
                while DRAIN_MODE == 'held-close' and not stop and time.monotonic() < deadline:
                    time.sleep(.005)
                closing = True
)PY");
    script += "\nif DRAIN_MODE == 'exit-nonzero': sys.exit(7)\n";
    conflux::test::writeFixtureBytes(fixture.service, script);
    return fixture;
}

// Test-only cleanup independent of the product group path under test. Acquire
// a pidfd, then validate the fixture's recorded start identity before retaining
// it: a stale marker must never authorize a signal to a reused PID.
struct FixtureChildSafety {
    QString marker, startMarker; int descriptor = -1; pid_t process = -1; bool reaped = false;
    void capture() {
        if (descriptor >= 0 || !QFileInfo::exists(marker)) return;
        const auto pid = readBytes(marker).trimmed().toLongLong();
        const auto expected = readBytes(startMarker).trimmed().toULongLong();
        require(pid > 1, "Invalid fixture child PID");
        const int opened = int(syscall(SYS_pidfd_open, pid_t(pid), 0));
        require(opened >= 0, "Cannot retain fixture child identity");
        try {
            const auto stat = readBytes(QString("/proc/%1/stat").arg(pid));
            const auto closeName = stat.lastIndexOf(") ");
            require(closeName >= 0 && expected > 0, "Invalid fixture start identity");
            const auto fields = stat.mid(closeName + 2).simplified().split(' ');
            require(fields.size() > 19 && fields[19].toULongLong() == expected,
                    "Fixture child PID was reused before safety acquisition");
            descriptor = opened; process = pid_t(pid);
        } catch (...) { close(opened); throw; }
    }
    bool reapKnown() noexcept {
        if (reaped) return true;
        if (process <= 1) return false;
        int status = 0; pid_t result;
        errno = 0;
        do { result = waitpid(process, &status, WNOHANG); } while (result < 0 && errno == EINTR);
        if (result == process) reaped = true;
        return reaped;
    }
    ~FixtureChildSafety() noexcept {
        try { capture(); } catch (...) {}
        if (descriptor < 0) return;
        if (!reaped) {
            (void)syscall(SYS_pidfd_send_signal, descriptor, SIGKILL, nullptr, 0);
            pollfd exited{descriptor, POLLIN, 0};
            (void)poll(&exited, 1, 2000);
            const auto deadline = Clock::now() + std::chrono::seconds(2);
            do {
                if (reapKnown() || errno == ECHILD) break;
                std::this_thread::sleep_for(std::chrono::milliseconds(2));
            } while (Clock::now() < deadline);
        }
        close(descriptor);
    }
};
struct FixtureSubreaper {
    int previous = 0;
    FixtureSubreaper() {
        require(prctl(PR_GET_CHILD_SUBREAPER, &previous) == 0, "Cannot read test subreaper state");
        require(prctl(PR_SET_CHILD_SUBREAPER, 1) == 0, "Cannot establish test subreaper");
    }
    ~FixtureSubreaper() noexcept { (void)prctl(PR_SET_CHILD_SUBREAPER, previous); }
};
}

class LiveStemBridgeTest : public QObject {
    Q_OBJECT
private slots:
    void residentRangeBindsSourceAndExactCountBeforeLaunchingAndRetainsPayload()
    {
        checked([&] {
            QTemporaryDir directory;
            const auto source = directory.filePath("resident-source.wav"), root = directory.filePath("cache");
            constexpr std::uint64_t inputFrames = 8192, rawBytes = 2048 * 32;
            constexpr std::uint64_t bytes = 135264; // Raw plus the bounded slow-tempo period.
            writeSource(source, inputFrames);
            const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            const auto bounded = limits(true);
            const auto exactFrames = conflux::audio::StemRateConverter::countFrames(inputFrames,
                bounded.maxPreparedBytes / 8).outputFrames();
            conflux::library::LiveStemResidentHold request;
            request.sourceSha256 = QString::fromLatin1(digestFile(source));
            request.range.id = nextToken(); request.range.inFrame = exactFrames - 2048;
            request.range.outFrame = exactFrames; request.range.admittedBytes = bytes;
            request.range.provenance = conflux::audio::AudioResidentHoldRange::Provenance::DjRange;
            auto foreign = request;
            foreign.sourceSha256[0] = foreign.sourceSha256[0] == QLatin1Char('0') ? QLatin1Char('1') : QLatin1Char('0');
            require(rejects<std::runtime_error>([&] {
                (void)PreparedTrackStore(root, bounded).prepareLiveStem(source, fixture.engine,
                    fixture.service, nextToken(), {}, foreign);
            }, "source changed"), "Foreign source SHA admitted a recovery range");
            auto outside = request; ++outside.range.inFrame; ++outside.range.outFrame;
            require(rejects<std::invalid_argument>([&] {
                (void)PreparedTrackStore(root, bounded).prepareLiveStem(source, fixture.engine,
                    fixture.service, nextToken(), {}, outside);
            }, "exact live output"), "Range used approximate/original EOF instead of counted live output");
            auto shortBudget = request; --shortBudget.range.admittedBytes;
            require(rejects<std::length_error>([&] {
                (void)PreparedTrackStore(root, bounded).prepareLiveStem(source, fixture.engine,
                    fixture.service, nextToken(), {}, shortBudget);
            }, "PCM bytes"), "One-byte-short recovery admission still allocated an owner");
            require(trace(fixture).empty() && rootNames(root).isEmpty(),
                    "Rejected recovery intent started a service or retained a live job");
            auto normal = PreparedTrackStore(root, bounded).prepareLiveStem(source, fixture.engine,
                fixture.service, nextToken());
            const auto ordinaryCharge = normal.reservedDiskBytes;
            require(!normal.residentHold && normal.playback->residentHoldBytes() == 0,
                    "Ordinary live load silently enabled resident payload");
            stop(normal); assertGone(fixture.marker(".started"));
            const auto loadsBefore = count(fixture, "command", "load");
            auto opted = PreparedTrackStore(root, bounded).prepareLiveStem(source, fixture.engine,
                fixture.service, nextToken(), {}, request);
            require(opted.sourceSha256 == request.sourceSha256 && opted.outputFrames == exactFrames &&
                opted.residentHold && opted.residentHold->id == request.range.id &&
                opted.residentHold->outFrame == exactFrames && opted.playback->residentHoldBytes() == bytes &&
                opted.reservedDiskBytes == ordinaryCharge + bytes && count(fixture, "command", "load") == loadsBefore,
                "Approved source/range/extra reservation differs or factory inferred early");
            require(opted.playback->prime(0, std::chrono::seconds(10)), "Approved live range did not prime");
            auto sourceRef = opted.playback->sourceRef();
            const auto state = sourceRef.residentHoldState(sourceRef.context);
            require(state.ready && !state.armed && state.residentBytes == rawBytes &&
                state.inFrame == request.range.inFrame && state.outFrame == exactFrames,
                "Accepted raw packets did not capture the exact unarmed tail range");
            opted.playback->stop();
            require(opted.playback->residentHoldBytes() == bytes,
                    "Stopped but retained owner dropped its real resident payload charge");
            opted.playback.reset(); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty() && count(fixture, "command", "load") == loadsBefore + 1,
                    "Resident owner cleanup leaked a job or started an extra live load");
        });
    }

    void diagnosticDrainRetainsDelayedTailAndSettlesAckBeforeClose_data()
    {
        QTest::addColumn<unsigned>("beforeDrainDelayMs");
        QTest::newRow("pending-final-ack") << 0U;
        QTest::newRow("pending-final-ack-after-slow-consumer") << 2200U;
    }
    void diagnosticDrainRetainsDelayedTailAndSettlesAckBeforeClose()
    {
        QFETCH(unsigned, beforeDrainDelayMs);
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            constexpr auto frames = hop + 211;
            writeSource(source, frames); auto fixture = diagnosticDrainFixture(directory.path(), "tail");
            // This positive ordering test deliberately holds an ACK through
            // consumer work. Keep its ordinary reply allowance separate from
            // the diagnostic three-second close bound tested below.
            fixture.engine.requestTimeout = 10;
            auto reference = references(directory.path(), frames);
            auto live = PreparedTrackStore(root, limits(true)).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            const auto handle = live.observations; std::vector<Observation> rows;
            require(live.playback->configureStemRamps(0) && live.playback->prime(0, std::chrono::seconds(10)), "Cannot prime diagnostic tail");
            require(await([&] { return QFileInfo::exists(fixture.marker(".tail-wait")); }), "Final generated computation did not wait");
            drainObservations(handle, rows);
            const auto accepted = uniqueObservation(rows, ObservationKind::CommandAccepted);
            require(count(fixture, "fixture", "chunk") == 1 && !count(fixture, "fixture", "complete"), "Gated final computation was skipped");
            // Generated final computation outlives the normal bridge's 250ms stop
            // grace. It must finish before diagnostic close, without stopping
            // the owner or dropping the tail from PCM/latency observations.
            std::this_thread::sleep_for(std::chrono::milliseconds(350));
            require(!handle->counters().producerFinished && !live.playback->errorCode(), "Waiting for final computation retired the producer");
            touch(fixture.marker(".tail-release"));
            RenderCore core(live.playback->sourceRef(), peer()); selectRole(core, 0);
            require(await([&] {
                drainObservations(handle, rows);
                const auto remaining = live.outputFrames - core.sourceFrame(0);
                if (remaining) (void)compareBlock(core, reference[0], std::size_t(std::min<std::uint64_t>(1024, remaining)));
                return core.sourceFrame(0) == live.outputFrames;
            }), "Finite diagnostic tail did not render exact reference PCM to EOF");
            require(await([&] { drainObservations(handle, rows); return QFileInfo::exists(fixture.marker(".ack-wait")); }), "Final raw lease ACK was not pending");
            // An instrumented consumer may take longer than the fixture's
            // usual two-second ACK allowance before it requests the drain.
            std::this_thread::sleep_for(std::chrono::milliseconds(beforeDrainDelayMs));
            require(!live.playback->errorCode(), "Held ACK exhausted its ordinary reply deadline before diagnostic drain");
            const auto& raw = uniqueObservation(rows, ObservationKind::RawComplete);
            const auto& converted = uniqueObservation(rows, ObservationKind::ConverterComplete);
            require(raw.workerGeneration == accepted.workerGeneration && converted.workerGeneration == accepted.workerGeneration &&
                raw.providerEpoch == accepted.providerEpoch && converted.providerEpoch == accepted.providerEpoch,
                "Finite EOF proofs changed generation/epoch");
            const auto deadline = Clock::now() + std::chrono::seconds(8);
            require(handle->requestDiagnosticDrain(accepted.providerEpoch, accepted.workerGeneration, deadline), "Diagnostic finish request was rejected");
            std::this_thread::sleep_for(std::chrono::milliseconds(350));
            require(handle->diagnosticDrainStatus().state == Observations::DiagnosticDrainState::Requested,
                "Diagnostic drain failed while its final ACK was held");
            require(count(fixture, "command", "close") == 0, "Diagnostic close overtook the final ACK");
            require(!live.playback->errorCode(), "Held final ACK failed during diagnostic drain");
            touch(fixture.marker(".ack-release"));
            require(await([&] {
                drainObservations(handle, rows);
                return handle->diagnosticDrainStatus().state == Observations::DiagnosticDrainState::ReadyForStop;
            }, std::chrono::seconds(5)), "Completed generation did not close normally and park");
            const auto status = handle->diagnosticDrainStatus();
            require(status.providerEpoch == accepted.providerEpoch && status.workerGeneration == accepted.workerGeneration &&
                status.deadline == deadline && !handle->counters().producerFinished && !live.playback->errorCode(),
                "ReadyForStop lost its fixed identity/deadline or returned early with EPIPE");
            require(compareBlock(core, reference[0], 64) == 0 && !live.playback->errorCode(), "Parked finite owner failed its EOF/peer render");
            const auto commands = trace(fixture);
            const auto close = std::ranges::find_if(commands, [](const auto& row) { return row.value("command").toString() == "close"; });
            const auto finalAck = std::ranges::find_if(commands, [](const auto& row) {
                return row.value("fixture").toString() == "ack-settled" && row.value("sequence").toInt() == 2;
            });
            require(finalAck != commands.end() && close != commands.end() && finalAck < close &&
                count(fixture, "command", "load") == 1 && !count(fixture, "command", "seek") &&
                count(fixture, "fixture", "runtime") == 1 && count(fixture, "fixture", "chunk") == 2 &&
                count(fixture, "fixture", "complete") == 1 && count(fixture, "command", "close") == 1,
                "Diagnostic finish lost a tail request/ACK or launched another generation");
            const auto closed = std::ranges::find_if(commands, [](const auto& row) { return row.value("fixture").toString() == "closed"; });
            require(closed != commands.end() && closed->value("outstanding_slots").toInt() == 0, "Diagnostic close retained an unacknowledged raw lease");
            const auto& closeObservation = uniqueObservation(rows, ObservationKind::ServiceClosed);
            require(closeObservation.workerGeneration == accepted.workerGeneration,
                "Diagnostic finish omitted its actual service close receipt");
            require(closeObservation.nativeShutdown && closeObservation.nativeShutdown->exitStatus == 0 &&
                !closeObservation.nativeShutdown->killRequested,
                "Diagnostic finish lost the native child exit status");
            const auto tail = std::ranges::find_if(rows, [](const auto& row) { return row.kind == ObservationKind::ChunkValidated && row.requestId == 2; });
            require(tail != rows.end() && tail->inputFirst44100 == hop && tail->inputFrames44100 == 211 && tail->final &&
                tail->inferenceReused && tail->prerollRequestId == 3 &&
                tail->hopServicePresent && tail->hopServiceMs == 350.125 &&
                std::ranges::count_if(rows, [](const auto& row) { return row.kind == ObservationKind::ChunkValidated; }) == 2,
                "Delayed final raw hop/timing disappeared from the diagnostic evidence");
            live.playback->stop(); require(!live.playback->errorCode(), "Ordinary stop poisoned a successfully parked owner");
            live.playback.reset(); assertGone(fixture.marker(".started")); drainObservations(handle, rows);
            const auto counters = handle->counters();
            require(counters.producerFinished && !counters.droppedRecords && !counters.invalidClockReads &&
                counters.attemptedRecords == rows.size() && rootNames(root).isEmpty(), "Diagnostic finish did not join/clean its original owner and evidence");
        });
    }

    void diagnosticDrainRejectsWrongIdentityOrIncompleteInput_data()
    {
        QTest::addColumn<QByteArray>("failure");
        QTest::newRow("wrong-worker-generation") << QByteArray("generation");
        QTest::newRow("wrong-provider-epoch") << QByteArray("epoch");
        QTest::newRow("incomplete-finite-source") << QByteArray("incomplete");
    }
    void diagnosticDrainRejectsWrongIdentityOrIncompleteInput()
    {
        QFETCH(QByteArray, failure);
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            const bool incomplete = failure == "incomplete";
            const auto frames = incomplete ? hop + 211 : 211;
            writeSource(source, frames);
            const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), incomplete ? "gate-after-first" : "good");
            auto live = PreparedTrackStore(root, incomplete ? limits(true) : limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            const auto handle = live.observations; std::vector<Observation> rows;
            require(live.playback->prime(0, std::chrono::seconds(10)), "Cannot prime diagnostic rejection fixture");
            drainObservations(handle, rows);
            const auto accepted = uniqueObservation(rows, ObservationKind::CommandAccepted);
            if (!incomplete) {
                RenderCore core(live.playback->sourceRef(), peer()); std::array<float, 1024> output{};
                require(await([&] { drainObservations(handle, rows); return core.render(output) && core.sourceFrame(0) == live.outputFrames; }), "Rejection fixture failed to reach real EOF");
            }
            require(handle->requestDiagnosticDrain(accepted.providerEpoch + (failure == "epoch"),
                accepted.workerGeneration + (failure == "generation"), Clock::now() + std::chrono::seconds(5)),
                "Nonzero diagnostic rejection request was not submitted");
            require(await([&] { return handle->diagnosticDrainStatus().state == Observations::DiagnosticDrainState::Failed; }),
                "Wrong identity/incomplete source was accepted as a finite diagnostic finish");
            require(!count(fixture, "command", "close"), "Invalid finish request sent a graceful-close command");
            stop(live); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Rejected diagnostic request leaked its owned job");
        });
    }

    void diagnosticDrainTimeoutAndCancellationRemainBounded_data()
    {
        QTest::addColumn<QByteArray>("mode");
        QTest::newRow("three-second-close-timeout") << QByteArray("timeout");
        QTest::newRow("ordinary-stop-interrupts-diagnostic-wait") << QByteArray("stop");
        QTest::newRow("closed-receipt-with-nonzero-exit") << QByteArray("exit-nonzero");
    }
    void diagnosticDrainTimeoutAndCancellationRemainBounded()
    {
        QFETCH(QByteArray, mode);
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); auto fixture = diagnosticDrainFixture(directory.path(), mode == "exit-nonzero" ? mode : "held-close");
            fixture.engine.requestTimeout = 10; // The ordinary ACK timeout must not mask the diagnostic three-second bound.
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            const auto handle = live.observations; std::vector<Observation> rows;
            require(live.playback->prime(0, std::chrono::seconds(10)), "Cannot prime diagnostic close fixture");
            RenderCore core(live.playback->sourceRef(), peer()); std::array<float, 1024> output{};
            require(await([&] { drainObservations(handle, rows); return core.render(output) && core.sourceFrame(0) == live.outputFrames; }), "Close fixture failed to reach real EOF");
            const auto accepted = uniqueObservation(rows, ObservationKind::CommandAccepted);
            const auto began = Clock::now();
            require(handle->requestDiagnosticDrain(accepted.providerEpoch, accepted.workerGeneration, began + std::chrono::seconds(10)),
                "Cannot request actual diagnostic close");
            require(await([&] { return QFileInfo::exists(fixture.marker(".close-wait")); }), "Diagnostic request never reached the actual service close path");
            if (mode == "stop") {
                const auto beforeStop = Clock::now(); live.playback->stop();
                require(Clock::now() - beforeStop < std::chrono::seconds(3), "Ordinary cancellation waited for the diagnostic deadline");
            } else {
                require(await([&] { return handle->diagnosticDrainStatus().state == Observations::DiagnosticDrainState::Failed; }, std::chrono::seconds(5)),
                    "Missing clean close/normal0 exit did not fail within the diagnostic close bound");
                require(Clock::now() - began < std::chrono::seconds(5), "Diagnostic close reset or ignored its fixed three-second deadline");
                if (mode == "timeout") require(Clock::now() - began >= std::chrono::milliseconds(2500),
                    "Unrelated early failure masked the diagnostic three-second close deadline");
                live.playback->stop();
            }
            require(handle->diagnosticDrainStatus().state != Observations::DiagnosticDrainState::ReadyForStop,
                "Interrupted, timed-out or nonzero service exit was relabelled ready");
            live.playback.reset(); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Failed/cancelled diagnostic close leaked owned resources");
        });
    }

    void observationsPreservePinnedContextAndWireTiming_data()
    {
        QTest::addColumn<QByteArray>("mode");
        QTest::newRow("wire-hop-present") << QByteArray("timing");
        QTest::newRow("wire-hop-omitted") << QByteArray("timing-no-hop");
        QTest::newRow("wire-phases-partial") << QByteArray("timing-partial");
        QTest::newRow("wire-phases-present-zero") << QByteArray("timing-zero");
        QTest::newRow("wire-cached-inference") << QByteArray("timing-cached");
    }
    void observationsPreservePinnedContextAndWireTiming()
    {
        QFETCH(QByteArray, mode);
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), mode);
            const auto token = nextToken();
            auto track = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, token);
            auto handle = track.observations;
            require(bool(handle), "Real live factory did not publish observations");
            const auto setup = handle->setup();
            require(setup.factoryEntryNs && setup.factoryEntryNs <= setup.inputCapturedNs &&
                setup.inputCapturedNs <= setup.countCompleteNs && setup.countCompleteNs <= setup.factoryCommittedNs,
                "Factory milestones are missing or out of C++ steady-clock order");
            require(setup.sourceToken == token && setup.inputFrames44100 == track.inputFrames &&
                setup.outputFrames48000 == track.outputFrames && observationSha(setup.sourceSha256) == digestFile(source) &&
                observationSha(setup.inputSha256) == inputDigest(211) && observationSha(setup.modelSha256) == digestFile(fixture.engine.modelPath) &&
                observationSha(setup.runtimeSha256) == digestFile(fixture.engine.runtimePath) && observationSha(setup.serviceSha256) == digestFile(fixture.service),
                "Immutable setup conflates identities or exact frame geometry");
            require(count(fixture, "command", "load") == 0 && track.playback->prime(0, std::chrono::seconds(10)),
                    "Factory loaded early or first real prime failed");
            // The close receipt is required here. Ordinary stop can reap the
            // service before it replies, so render to EOF and drain first.
            RenderCore core(track.playback->sourceRef(), peer());
            std::array<float, 1024> output{};
            require(await([&] {
                return core.render(output) && core.sourceFrame(0) == track.outputFrames;
            }), "Timing fixture did not render through EOF");
            std::vector<Observation> rows;
            drainObservations(handle, rows);
            const auto acceptedCommand = uniqueObservation(rows, ObservationKind::CommandAccepted);
            const auto deadline = Clock::now() + std::chrono::seconds(5);
            require(handle->requestDiagnosticDrain(acceptedCommand.providerEpoch, acceptedCommand.workerGeneration, deadline),
                "Cannot request the timing fixture's close receipt");
            require(await([&] {
                const auto state = handle->diagnosticDrainStatus().state;
                return state == Observations::DiagnosticDrainState::ReadyForStop ||
                    state == Observations::DiagnosticDrainState::Failed;
            }, std::chrono::seconds(5)) &&
                handle->diagnosticDrainStatus().state == Observations::DiagnosticDrainState::ReadyForStop,
                "Timing fixture did not complete the diagnostic close");
            stop(track); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Retained observation handle kept job/process ownership alive");
            require(handle->failureDetail().empty(), "Normal playback/shutdown published a causal failure");
            drainObservations(handle, rows);
            const auto counters = handle->counters();
            require(counters.producerFinished && !counters.droppedRecords && !counters.invalidClockReads &&
                counters.attemptedRecords == rows.size(), "Final joined observation accounting is incomplete");
            for (std::size_t i = 0; i < rows.size(); ++i)
                require(rows[i].ordinal == rows.front().ordinal + i && rows[i].observedNs, "Record ordinal/time is missing");
            const auto& ready = uniqueObservation(rows, ObservationKind::ServiceReady);
            (void)uniqueObservation(rows, ObservationKind::RuntimeReady);
            const auto& request = uniqueObservation(rows, ObservationKind::RequestObserved);
            const auto& queued = uniqueObservation(rows, ObservationKind::CommandQueued);
            const auto& accepted = uniqueObservation(rows, ObservationKind::CommandAccepted);
            const auto& chunk = uniqueObservation(rows, ObservationKind::ChunkValidated);
            const auto& packet = uniqueObservation(rows, ObservationKind::PacketAccepted);
            const auto& complete = uniqueObservation(rows, ObservationKind::RawComplete);
            (void)uniqueObservation(rows, ObservationKind::ConverterComplete);
            const auto& closed = uniqueObservation(rows, ObservationKind::ServiceClosed);
            const auto commands = trace(fixture);
            const auto load = std::ranges::find_if(commands, [](const auto& row) { return row.value("command").toString() == "load"; });
            require(load != commands.end() && queued.commandId == load->value("id").toVariant().toULongLong() &&
                accepted.commandId == queued.commandId && accepted.workerGeneration == 1 && request.providerEpoch &&
                request.providerEpoch == queued.providerEpoch && queued.providerEpoch == accepted.providerEpoch &&
                queued.inputFirst44100 == 0 && accepted.inputFirst44100 == 0 && request.outputFirst48000 == 0 &&
                queued.outputFirst48000 == 0 && accepted.outputFirst48000 == 0 && queued.observedNs <= accepted.observedNs &&
                ready.observedNs <= setup.factoryCommittedNs, "Actual load lost exact command/epoch/anchor binding");
            require(chunk.workerGeneration == 1 && chunk.requestId == 1 && chunk.leaseSequence == 1 &&
                chunk.inputFirst44100 == 0 && chunk.inputFrames44100 == 211 && chunk.final &&
                chunk.observedNs <= chunk.validatedNs && chunk.workerReadySeconds == 1000.25 &&
                chunk.servicePublishedSeconds == 1000.375 && chunk.inferenceReused == (mode == "timing-cached") &&
                chunk.hopServicePresent == (mode == "timing" || mode == "timing-cached") &&
                (!chunk.hopServicePresent || chunk.hopServiceMs == 125.0), "Raw timing changed wire units/presence or lease geometry");
            if (mode != "timing-cached") {
                const auto& started = uniqueObservation(rows, ObservationKind::WorkerRequestStarted);
                require(started.requestId == chunk.requestId && started.workerGeneration == chunk.workerGeneration &&
                    started.providerEpoch == chunk.providerEpoch && started.inputFirst44100 == chunk.inputFirst44100 &&
                    accepted.observedNs <= started.observedNs && started.observedNs <= chunk.observedNs &&
                    started.workerStartedSeconds == 1000.125 && !started.workerPreroll,
                    "Worker request lost its validated identity, chronology or Python clock units");
            }
            const std::array phases{chunk.sourceReadMs, chunk.requestMs, chunk.overlapMs, chunk.nativeElapsedMs,
                chunk.nativeInferenceWallMs, chunk.nativeInferenceCpuMs, chunk.nativeFrontendMs, chunk.nativeGraphMs,
                chunk.nativeGraphUploadMs, chunk.nativeGraphComputeMs, chunk.nativeGraphReadbackMs,
                chunk.nativePostprocessMs, chunk.nativeGraphRebuildMs};
            for (std::size_t i = 0; i < phases.size(); ++i) {
                const bool present = mode == "timing" || mode == "timing-zero" ||
                    (mode == "timing-partial" && i % 2 == 0) || (mode == "timing-cached" && i == 2);
                const double expected = mode == "timing-zero" ? 0.0 : double(i) * .125;
                require(phases[i].has_value() == present && (!present || *phases[i] == expected),
                    "Phase timing changed exact value, original ms, omission or present zero");
            }
            require(packet.providerEpoch == request.providerEpoch && packet.workerGeneration == 1 &&
                packet.outputFirst48000 == 0 && packet.outputFrames48000 == track.outputFrames && packet.final &&
                packet.packetReadyNs && packet.packetReadyNs <= packet.publishBeginNs && packet.publishBeginNs <= packet.publishEndNs &&
                complete.serviceTelemetryDroppedPresent && complete.serviceTelemetryDropped == 7 &&
                closed.serviceTelemetryDroppedPresent && closed.serviceTelemetryDropped == 7,
                "Packet chronology or service telemetry loss was confused with local diagnostics");
            require(handle->setup().sourceToken == setup.sourceToken && handle->setup().factoryCommittedNs == setup.factoryCommittedNs &&
                handle->setup().sourceSha256 == setup.sourceSha256, "Published setup changed after retirement");
            checkEmptyObservation(handle);
        });
    }

    void malformedPhaseTimingNeverReachesObservations_data()
    {
        QTest::addColumn<QByteArray>("mode");
        for (const auto* field : {"source_read_ms", "request_ms", "overlap_ms", "hop_service_ms", "native_elapsed_ms",
             "native_inference_wall_ms", "native_inference_cpu_ms", "native_frontend_ms", "native_graph_ms",
             "native_graph_upload_ms", "native_graph_compute_ms", "native_graph_readback_ms", "native_postprocess_ms",
             "native_graph_rebuild_ms"})
            for (const auto* kind : {"bool", "string", "nan", "inf", "negative-inf", "negative"}) {
                const auto mode = QByteArray("timing-bad:") + field + ':' + kind;
                QTest::newRow(mode.constData()) << mode;
            }
        QTest::newRow("opaque-native-field") << QByteArray("timing-extra");
        QTest::newRow("cached-with-native-timing") << QByteArray("timing-cached-with-native");
        for (const auto* kind : {"bool", "string", "null", "array"}) {
            const auto mode = QByteArray("timing-container:") + kind;
            QTest::newRow(mode.constData()) << mode;
        }
    }
    void malformedPhaseTimingNeverReachesObservations()
    {
        QFETCH(QByteArray, mode);
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 17); const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), mode);
            auto track = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            auto handle = track.observations;
            require(!track.playback->prime(0, std::chrono::seconds(10)), "Malformed phase timing was accepted");
            stop(track); assertGone(fixture.marker(".started"));
            std::vector<Observation> rows; drainObservations(handle, rows);
            require(std::ranges::none_of(rows, [](const auto& row) {
                return row.kind == ObservationKind::ChunkValidated || row.kind == ObservationKind::PacketAccepted;
            }), "Malformed phase timing reached a validated or published observation");
            const auto counters = handle->counters();
            require(counters.producerFinished && !counters.droppedRecords && !counters.invalidClockReads && rootNames(root).isEmpty(),
                "Malformed phase timing left incomplete diagnostics or live ownership");
        });
    }

    void observationsFollowContiguousFullPacketsAndSupersedingSeek()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 2 * hop + 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto reference = references(directory.path(), 2 * hop + 211);
            auto track = PreparedTrackStore(root, limits(true)).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            auto handle = track.observations; require(bool(handle), "Missing real bridge observations");
            require(track.playback->configureStemRamps(0) && track.playback->prime(0, std::chrono::seconds(30)), "Cannot prime full fixture");
            std::vector<Observation> rows;
            auto packets = [&] { return std::ranges::count_if(rows, [](const auto& row) { return row.kind == ObservationKind::PacketAccepted; }); };
            require(await([&] { drainObservations(handle, rows); return packets() >= 72; }), "Ring never filled its fixed packet capacity");
            RenderCore core(track.playback->sourceRef(), peer()); selectRole(core, 0);
            bool sawFull = false;
            // Scheduling opportunities while holding the full ring are not
            // latency gates. Only actual recorded fullObserved proves Full.
            for (unsigned turn = 0; turn < 4 && !sawFull; ++turn) {
                std::this_thread::sleep_for(std::chrono::milliseconds(50));
                const auto before = packets();
                for (unsigned block = 0; block < 4; ++block)
                    require(compareBlock(core, reference[0], 1024) == 1024, "Full ring lost accepted PCM");
                require(await([&] { drainObservations(handle, rows); return packets() > before; }), "Freed packet slot was not reused");
                sawFull = std::ranges::any_of(rows, [](const auto& row) { return row.kind == ObservationKind::PacketAccepted && row.fullObserved; });
            }
            require(sawFull, "Full-ring phase produced no actual accepted Full-wait evidence");
            const auto oldEpoch = uniqueObservation(rows, ObservationKind::RequestObserved).providerEpoch;
            // This test observes a superseding worker request. Return to
            // an already retired packet and leave room for a full new reserve.
            constexpr std::uint64_t target = 1;
            require(core.seek(0, target), "Timing seek failed");
            require(await([&] { drainObservations(handle, rows); return compareBlock(core, reference[0], 1) == 1; }), "Seek did not restore exact PCM");
            stop(track); assertGone(fixture.marker(".started")); drainObservations(handle, rows);
            require(rootNames(root).isEmpty(), "Timing consumer retained live resources");
            const auto counters = handle->counters();
            require(counters.producerFinished && !counters.droppedRecords && !counters.invalidClockReads && counters.attemptedRecords == rows.size(),
                    "Full/seek evidence was lost despite draining");
            std::uint64_t next = 0, newNext = target, newEpoch = 0;
            for (const auto& row : rows) {
                if (row.kind == ObservationKind::RequestObserved && row.providerEpoch != oldEpoch) {
                    require(!newEpoch && row.outputFirst48000 == target, "Seek request changed target or duplicated epoch"); newEpoch = row.providerEpoch;
                }
                if (row.kind == ObservationKind::PacketDiscarded && row.providerEpoch == oldEpoch) {
                    require(row.outputFirst48000 == next && row.outputFrames48000 && row.outputFrames48000 <= 4096 &&
                        row.workerGeneration == 1, "Discard lost its old pending range/generation");
                }
                if (row.kind != ObservationKind::PacketAccepted) continue;
                require(!newEpoch || row.providerEpoch == newEpoch, "Old packet was accepted after the newer request was observed");
                auto& cursor = row.providerEpoch == oldEpoch ? next : newNext;
                require(row.providerEpoch == oldEpoch || row.providerEpoch == newEpoch, "Packet bound to unknown seek epoch");
                require(row.outputFirst48000 == cursor && row.outputFrames48000 && row.outputFrames48000 <= 4096 &&
                    (row.final || row.outputFrames48000 == 4096) && row.packetReadyNs &&
                    row.packetReadyNs <= row.publishBeginNs && row.publishBeginNs <= row.publishEndNs,
                    "Packets have gaps, overlap, short nonfinal output or invalid chronology");
                if (row.fullObserved) require(row.packetReadyNs <= row.firstFullNs && row.firstFullNs <= row.publishBeginNs, "Full stamp is outside wait/publication");
                cursor += row.outputFrames48000;
                require(row.workerGeneration == (row.providerEpoch == oldEpoch ? 1U : 2U), "Seek packet generation differs from accepted control");
            }
            require(newEpoch && newNext >= target + PreparedPlayback::liveReserveFrames,
                    "Seek did not bind its new contiguous reserve");
        });
    }

    void directSeekToEofDoesNotEnableOpeningReplay()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            constexpr auto frames = 2 * hop;
            writeSource(source, frames);
            const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), "gate-after-first");
            auto reference = references(directory.path(), frames);
            auto track = PreparedTrackStore(root, limits(true)).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            const auto handle = track.observations;
            require(handle && track.playback->configureStemRamps(0) && track.playback->prime(0, std::chrono::seconds(30)),
                    "Cannot prime the first hop before an explicit EOF seek");
            RenderCore core(track.playback->sourceRef(), peer()); selectRole(core, 0);
            std::vector<Observation> rows;
            // Wait for each acceptance so the rewind cannot coalesce with the EOF seek.
            const auto seek = [&](std::uint64_t target, std::uint64_t generation, std::uint64_t anchor) {
                require(core.seek(0, target) && await([&] {
                    drainObservations(handle, rows);
                    return std::ranges::any_of(rows, [&](const auto& row) {
                        if (row.kind != ObservationKind::CommandAccepted || row.workerGeneration != generation) return false;
                        require(row.outputFirst48000 == target && row.inputFirst44100 == anchor,
                                "Direct EOF seek incorrectly qualified the opening for replay");
                        return true;
                    });
                }), "Missing accepted seek generation");
            };
            seek(track.outputFrames, 2, frames);
            seek(0, 3, 0);
            require(compareBlock(core, reference[0], 17) == 0 && !track.playback->errorCode(),
                    "Rewind skipped the new source lease after an explicit EOF seek");
            touch(fixture.marker(".release"));
            require(await([&] { return compareBlock(core, reference[0], 17) == 17; }), "Rewind failed to resume exact PCM");
            stop(track); assertGone(fixture.marker(".started"));
            require(!handle->counters().droppedRecords && rootNames(root).isEmpty(), "Explicit EOF seek leaked a job or lost observations");
        });
    }

    void replayFromEofReusesOpeningAndContinuesAtReserve()
    {
        checked([&] {
            using conflux::audio::StemRateConverter;
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            // One lease covers the full first pass. Hold every replay lease
            // until the player has rendered the entire saved opening.
            constexpr auto frames = hop;
            writeSource(source, frames);
            const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), "gate-after-first");
            auto reference = references(directory.path(), frames);
            auto track = PreparedTrackStore(root, limits(true)).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            const auto handle = track.observations;
            require(bool(handle), "Missing replay observations");
            const auto plan = StemRateConverter::countFrames(frames, limits(true).maxPreparedBytes / 8);
            require(track.outputFrames == reference[0].frames() && track.outputFrames > PreparedPlayback::liveReserveFrames,
                    "Replay fixture needs a complete opening and a converted suffix");
            require(track.playback->configureStemRamps(0) && track.playback->prime(0, std::chrono::seconds(30)),
                    "Cannot prime replay opening");
            RenderCore core(track.playback->sourceRef(), peer());
            const auto playToEnd = [&](unsigned role) {
                while (core.sourceFrame(0) < track.outputFrames)
                    require(await([&] { return compareBlock(core, reference[role], 1024) != 0; }), "Replay fixture stalled");
                require(core.sourceFrame(0) == track.outputFrames && compareBlock(core, reference[role], 17) == 0 &&
                        !track.playback->errorCode(), "Replay lost the exact EOF boundary");
            };
            selectRole(core, 0);
            playToEnd(0);
            require(core.seek(0, 0) && core.sourceFrame(0) == 0, "Cannot replay from EOF");
            selectRole(core, 3); // A different solo must use the original unmixed stems.
            require(await([&] { return compareBlock(core, reference[3], 1024) == 1024; }),
                    "Replay waited for a new lease despite the saved opening");
            while (core.sourceFrame(0) < PreparedPlayback::liveReserveFrames)
                require(compareBlock(core, reference[3], 1024) == 1024, "Replay stalled within its opening");
            require(compareBlock(core, reference[3], 17) == 0 && core.sourceFrame(0) == PreparedPlayback::liveReserveFrames,
                    "Replay substituted audio beyond the saved opening");
            touch(fixture.marker(".release"));
            playToEnd(3);
            stop(track); assertGone(fixture.marker(".started"));
            std::vector<Observation> rows; drainObservations(handle, rows);
            require(!handle->counters().droppedRecords && rootNames(root).isEmpty(), "Replay lost observations or leaked a job");
            const auto anchor = StemRateConverter(plan, PreparedPlayback::liveReserveFrames).inputStartFrame();
            std::uint64_t epoch = 0, next = 0;
            for (const auto& row : rows) {
                if (row.kind == ObservationKind::CommandAccepted && row.workerGeneration == 2) {
                    require(!epoch && row.outputFirst48000 == 0 && row.inputFirst44100 == anchor,
                            "Replay must start output at zero and resume conversion at the opening boundary");
                    epoch = row.providerEpoch;
                }
                if (!epoch || row.kind != ObservationKind::PacketAccepted) continue;
                require(row.workerGeneration == 2 && row.providerEpoch == epoch && row.outputFirst48000 == next &&
                        row.outputFrames48000, "Replay packets crossed generations or skipped output");
                next += row.outputFrames48000;
                require(row.final == (next == track.outputFrames), "Replay final packet differs from true EOF");
            }
            require(epoch && next == track.outputFrames, "Replay did not cover the whole source");
        });
    }

    void observationOverflowDoesNotStopPcmAndFinalOrdinalsExposeLoss()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto reference = references(directory.path(), 211);
            auto track = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            auto handle = track.observations; require(bool(handle), "Missing overflow observations");
            require(track.playback->configureStemRamps(0), "Cannot configure actual overflow bank");
            for (unsigned attempt = 0; attempt < 48; ++attempt)
                require(track.playback->prime(0, std::chrono::seconds(10)) && !track.playback->errorCode(), "Observation pressure stopped actual prime");
            { RenderCore core(track.playback->sourceRef(), peer()); selectRole(core, 0); require(compareBlock(core, reference[0], 13) == 13, "Overflow corrupted PCM/peer"); }
            std::vector<Observation> rows; drainObservations(handle, rows);
            require(rows.size() == Observations::capacity, "Actual repeated bridge events did not fill diagnostics");
            const auto retainedEnd = rows.back().ordinal;
            require(track.playback->prime(0, std::chrono::seconds(10)) && !track.playback->errorCode(), "Drained diagnostics stopped continued prime");
            { RenderCore core(track.playback->sourceRef(), peer()); selectRole(core, 0); require(compareBlock(core, reference[0], 11) == 11, "PCM changed after diagnostics resumed"); }
            stop(track); assertGone(fixture.marker(".started")); drainObservations(handle, rows);
            const auto counters = handle->counters();
            require(counters.producerFinished && counters.droppedRecords && !counters.invalidClockReads &&
                counters.attemptedRecords == rows.size() + counters.droppedRecords, "Final retained-plus-dropped accounting differs");
            require(rows.size() > Observations::capacity && rows[Observations::capacity].ordinal > retainedEnd + 1,
                    "Drop-new loss did not expose an ordinal gap after refill");
            for (std::size_t i = 1; i < rows.size(); ++i) require(rows[i].ordinal > rows[i - 1].ordinal, "Ordinal was reused/reordered");
            require(rootNames(root).isEmpty(), "Retained diagnostics kept the worker job alive");
            checkEmptyObservation(handle);
        });
    }

    void sessionAdoptsUnusedLiveReserveWithoutRedundantSeek()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto reference = references(directory.path(), 211);
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(live.playback->prime(0, std::chrono::seconds(10)), "Cannot establish the initial candidate reserve");
            const auto borrowed = live.playback->sourceRef();
            const auto empty = borrowed.read(borrowed.context, 0, {});
            std::array<float, 1> odd{-.125F};
            const auto invalid = borrowed.read(borrowed.context, 0, odd);
            require(!empty.frames && !empty.failed && invalid.failed && odd[0] == -.125F,
                    "Empty/invalid candidate read did not preserve its valid reserve");
            require(live.playback->primeForSession(0, std::chrono::milliseconds(0)),
                    "Unused matching candidate did not reuse its already-ready reserve");
            auto* identity = live.playback.get();
            LiveSession::PlaybackSources owners{}; owners[0] = std::move(live.playback);
            LiveSession::InitialState initial; initial.stemGain[0] = {1.F, 0.F, 0.F, 0.F};
            {
                LiveSession session(std::move(owners), initial); // No start, output discovery or host connection.
                const auto state = session.stoppedState();
                require(state.sourceFrame[0] == 0 && state.sourceFrames[0] == live.outputFrames &&
                    state.stemBank[0] && state.stemGain[0] == initial.stemGain[0],
                    "Unstarted session did not adopt exact candidate metadata/gains");
                auto returned = session.stopAndTakePlaybacks();
                require(!returned.replacement && returned.active[0].get() == identity,
                        "Session replaced or lost the prepared whole live owner");
                owners = std::move(returned.active);
            }
            require(count(fixture, "command", "load") == 1 && count(fixture, "command", "seek") == 0 &&
                count(fixture, "fixture", "runtime") == 1, "Session constructor redundantly sought/reloaded its unused reserve");
            {
                RenderCore core(owners[0]->sourceRef(), peer()); selectRole(core, 0);
                require(compareBlock(core, reference[0], 13) == 13,
                        "Unused adoption consumed/repeated candidate samples before first render");
            }
            owners[0]->stop(); owners[0].reset(); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Unused candidate/session cleanup leaked its job");
        });
    }

    void sessionReusesLiveReserveAtStoppedCursor()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto reference = references(directory.path(), 211);
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(live.playback->configureStemRamps(0) && live.playback->prime(0, std::chrono::seconds(10)),
                    "Cannot prime the owner before actual consumption");
            {
                RenderCore core(live.playback->sourceRef(), peer()); selectRole(core, 0);
                require(compareBlock(core, reference[0], 17) == 17, "Fixture did not consume the candidate prefix");
            } // Quiesced: no old render borrow is used after session staging reset.
            // Ask for the SAME target as the original successful prime. The
            // epoch is unchanged but its views were consumed, so cursor/epoch
            // matching alone must not authorize reuse of the old reserve.
            require(live.playback->primeForSession(0, std::chrono::seconds(10)) &&
                    live.playback->configureStemRamps(0) && count(fixture, "command", "seek") == 1,
                    "Consumed owner reused an old prime at the same numeric target");
            {
                RenderCore core(live.playback->sourceRef(), peer()); selectRole(core, 0);
                require(compareBlock(core, reference[0], 17) == 17, "Re-prime did not reset consumed bank staging");
            }
            require(live.playback->primeForSession(17, std::chrono::milliseconds(0)),
                    "Ready live reserve could not transfer at its exact stopped cursor");
            LiveSession::PlaybackSources owners{}; owners[0] = std::move(live.playback);
            LiveSession::InitialState initial; initial.sourceFrame[0] = 17;
            initial.stemGain[0] = {1.F, 0.F, 0.F, 0.F};
            {
                LiveSession session(std::move(owners), initial);
                require(session.stoppedState().sourceFrame[0] == 17, "Session lost the exact stopped source cursor");
                auto returned = session.stopAndTakePlaybacks();
                require(!returned.replacement, "Unstarted session manufactured a replacement");
                owners = std::move(returned.active);
            }
            require(count(fixture, "command", "load") == 1 && count(fixture, "command", "seek") == 1 &&
                count(fixture, "fixture", "runtime") == 1, "Session redundantly sought or restarted the retained live owner");
            {
                RenderCore core(owners[0]->sourceRef(), peer()); selectRole(core, 0);
                require(core.restorePrimedCursor(0, 17) && compareBlock(core, reference[0], 11) == 11,
                        "Reused stopped owner did not resume exact independent PCM");
            }
            owners[0]->stop(); owners[0].reset(); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Consumed/reused owner cleanup leaked its job");
        });
    }

    void bufferedForwardSeekKeepsWorkerRequest()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav");
            const auto root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto reference = references(directory.path(), 211);
            auto track = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            auto& owner = track.playback;
            require(owner->prime(0, std::chrono::seconds(10)), "Cannot prime buffered seek fixture");
            {
                RenderCore core(owner->sourceRef(), peer()); selectRole(core, 0);
                require(compareBlock(core, reference[0], 17) == 17, "Cannot play buffered seek opening");
                require(core.seek(0, 123) && compareBlock(core, reference[0], 19) == 19 &&
                        count(fixture, "command", "seek") == 0,
                        "Buffered forward seek must render without a new worker seek");
                require(core.seek(0, 37), "Cannot seek back to previously consumed PCM");
                require(await([&] { return compareBlock(core, reference[0], 17) == 17; }) &&
                        count(fixture, "command", "seek") == 1,
                        "An unbuffered backward seek must start a new worker request");
            }
            require(owner->prime(101, std::chrono::seconds(10)) && count(fixture, "command", "seek") == 2,
                    "Explicit priming must request its own fresh epoch even when buffered");
            owner->stop(); owner.reset(); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Buffered seek fixture leaked its job");
        });
    }

    void sessionPrimeCannotBypassEpochValidationCancellationOrHealth()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto reference = references(directory.path(), 211);
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(live.playback->prime(0, std::chrono::seconds(10)), "Cannot prime the validation candidate");
            require(live.playback->primeForSession(0, std::chrono::milliseconds::max()) &&
                count(fixture, "command", "seek") == 0, "Live effective timeout cap changed during reuse");
            require(!live.playback->primeForSession(0, std::chrono::milliseconds(-1)) &&
                live.playback->errorCode() == EINVAL, "Ready fast path bypassed negative timeout validation");
            require(live.playback->prime(0, std::chrono::seconds(10)), "Explicit same-cursor prime failed");
            require(count(fixture, "command", "seek") == 1 &&
                live.playback->primeForSession(0, std::chrono::milliseconds(0)),
                "Explicit prime reused an older epoch or failed to establish a reusable new reserve");
            {
                RenderCore core(live.playback->sourceRef(), peer());
                require(core.restorePrimedCursor(0, 0) && core.retrySource(0),
                        "Same-cursor retry did not invalidate the source");
            }
            require(await([&] { return count(fixture, "command", "seek") == 2; }),
                    "Fixture never accepted the independently invalidated epoch");
            require(live.playback->primeForSession(0, std::chrono::seconds(10)) &&
                count(fixture, "command", "seek") == 3, "Session helper reused a stale same-cursor prime across RetrySource");
            require(live.playback->primeForSession(37, std::chrono::seconds(10)) &&
                count(fixture, "command", "seek") == 4, "Session helper reused a different target's reserve");
            std::stop_source cancelled; cancelled.request_stop();
            require(!live.playback->primeForSession(37, std::chrono::seconds(10), cancelled.get_token()) &&
                live.playback->errorCode() == ECANCELED, "Ready fast path ignored the new caller's cancellation");
            require(live.playback->prime(37, std::chrono::seconds(10)) &&
                live.playback->primeForSession(37, std::chrono::milliseconds(0)) &&
                count(fixture, "command", "seek") == 5, "Explicit prime after cancellation lost its own fresh reserve");
            require(!live.playback->prime(37, std::chrono::seconds(10), cancelled.get_token()) &&
                live.playback->errorCode() == ECANCELED, "Explicit cancelled prime did not fail");
            require(live.playback->primeForSession(37, std::chrono::seconds(10)) &&
                count(fixture, "command", "seek") == 6,
                "Failed explicit prime left an older success stamp reusable");
            // Existing finite behavior still validates the effective timeout,
            // then resets/primes actual file readers rather than caching a flag.
            {
                PreparedPlayback finite(reference[0].descriptor(), reference[0].frames());
                require(finite.prime(0, std::chrono::seconds(2)), "Cannot prime finite control");
                require(!finite.primeForSession(0, std::chrono::milliseconds::max()) &&
                    finite.errorCode() == EINVAL, "Finite timeout overflow was accepted");
                require(finite.primeForSession(17, std::chrono::seconds(2)), "Finite session preparation changed behavior");
                RenderCore core(finite.sourceRef(), peer());
                require(core.restorePrimedCursor(0, 17) && compareBlock(core, reference[0], 7) == 7,
                        "Finite session helper changed actual file PCM");
            }
            require(count(fixture, "command", "load") == 1 && count(fixture, "fixture", "runtime") == 1,
                    "Validation/retry paths restarted the persistent service");
            live.playback->stop();
            require(!live.playback->primeForSession(37, std::chrono::seconds(10)),
                    "Stopped owner reused a stale successful reserve");
            live.playback.reset(); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Validation owner cleanup leaked its job");

            QTemporaryDir faultDirectory; const auto faultSource = faultDirectory.filePath("source.wav");
            const auto faultRoot = faultDirectory.filePath("cache"); writeSource(faultSource, 211);
            const auto fault = conflux::test::makeStemServiceFixture(faultDirectory.path(), "stale-after-seek");
            auto failed = PreparedTrackStore(faultRoot, limits()).prepareLiveStem(
                faultSource, fault.engine, fault.service, nextToken());
            require(failed.playback->prime(0, std::chrono::seconds(10)), "Cannot establish healthy reserve before deterministic failure");
            {
                RenderCore core(failed.playback->sourceRef(), peer());
                require(core.restorePrimedCursor(0, 0) && core.retrySource(0), "Cannot trigger existing stale-generation fault");
            }
            require(await([&] { return failed.playback->errorCode() != 0; }), "Fault fixture never became terminal");
            const auto failure = failed.playback->errorCode();
            require(!failed.playback->primeForSession(0, std::chrono::seconds(10)) &&
                failed.playback->errorCode() == failure, "Session reuse erased terminal producer health");
            require(count(fault, "command", "load") == 1 && count(fault, "fixture", "runtime") == 1,
                    "Terminal source was silently restarted");
            stop(failed); assertGone(fault.marker(".started"));
            require(rootNames(faultRoot).isEmpty(), "Terminal owner cleanup leaked its job");
        });
    }

    void metadataDeferredLoadAndAllRoles()
    {
        checked([&] {
            QTemporaryDir directory; require(directory.isValid(), "No fixture directory");
            const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto sourceHash = digestFile(source);
            const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto reference = references(directory.path(), 211);
            std::stop_source factoryCancellation;
            auto track = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service,
                nextToken(), factoryCancellation.get_token());
            require(track.playback && track.playback->isLive(), "Factory did not return a whole live owner");
            require(track.sourceSha256.toLatin1() == sourceHash && track.inputSha256.toLatin1() == inputDigest(211) &&
                track.sourceSha256 != track.inputSha256 && track.modelSha256.toLatin1() == digestFile(fixture.engine.modelPath),
                "Original/input/model identities were conflated");
            require(track.inputFrames == 211 && track.outputFrames == reference.front().frames() &&
                track.playback->frames() == track.outputFrames && track.sourceOverview == overview(211),
                "Count/normalized source overview differs from actual source/reference");
            require(track.reservedDiskBytes > 30270240, "Live service/job storage was not reserved");
            require(count(fixture, "command", "load") == 0, "Factory dispatched an implicit default load");
            const auto capturedPath = directory.filePath("captured-source.wav");
            require(QFile::rename(source, capturedPath), "Cannot replace original path after completed preparation");
            writeSource(source, 212); const auto replacementHash = digestFile(source);
            factoryCancellation.request_stop(); // Detached loader token cannot stop installed lifetime.
            require(track.playback->configureStemRamps(0), "Cannot configure bank before rendering");
            require(track.playback->prime(0, std::chrono::seconds(10)), "First real prime failed");
            RenderCore core(track.playback->sourceRef(), peer());
            require(core.restorePrimedCursor(0, 0), "Cannot adopt exact primed cursor");
            for (unsigned role = 0; role < 4; ++role) {
                selectRole(core, role);
                if (role) require(core.seek(0, 0), "Cannot return to source start");
                require(await([&] { return compareBlock(core, reference[role], 1) == 1; }), "Role never became ready");
                while (core.sourceFrame(0) < track.outputFrames) {
                    const auto frames = std::size_t(std::min<std::uint64_t>(97, track.outputFrames - core.sourceFrame(0)));
                    const auto before = core.sourceFrame(0);
                    require(await([&] { return compareBlock(core, reference[role], frames) != 0; }), "Continuous role stalled");
                    require(core.sourceFrame(0) > before, "Reference comparison made no progress");
                }
                require(compareBlock(core, reference[role], 17) == 0 && core.sourceFrame(0) == track.outputFrames,
                        "EOF invented or omitted a source frame");
            }
            require(count(fixture, "command", "load") == 1 && count(fixture, "fixture", "runtime") == 1,
                    "Prime/seek restarted or duplicated the native load/runtime");
            stop(track); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty() && digestFile(capturedPath) == sourceHash && digestFile(source) == replacementHash,
                    "Completed raw snapshot was retargeted or cleanup modified either original path");
        });
    }

    void initialAnchorLeasesFullSeekAndExactTail()
    {
        checked([&] {
            QTemporaryDir directory; require(directory.isValid(), "No fixture directory");
            const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 2 * hop + 211);
            const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto reference = references(directory.path(), 2 * hop + 211);
            auto track = PreparedTrackStore(root, limits(true)).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(track.playback->configureStemRamps(0), "Cannot configure real bank");
            constexpr std::uint64_t target = 10000;
            require(track.playback->prime(target, std::chrono::seconds(30)), "Nonzero initial prime failed");
            const auto rows = trace(fixture);
            const auto first = std::ranges::find_if(rows, [](const auto& row) { return row.value("command").toString() == "load"; });
            require(first != rows.end() && first->value("frame").toDouble() == 4410 && count(fixture, "command", "load") == 1,
                    "Initial load used default0 instead of actual rational/preroll anchor");
            RenderCore core(track.playback->sourceRef(), peer());
            require(core.restorePrimedCursor(0, target), "Primed cursor was not adopted"); selectRole(core, 0);
            compareBlock(core, reference[0], 31);
            require(await([&] { return count(fixture, "fixture", "two_leases") != 0; }), "Fixture did not exercise bounded raw leases/Full");
            const auto oldSource = core.sourceFrame(0);
            require(core.retrySource(0) && core.sourceFrame(0) == oldSource, "Same-position retry moved cursor");
            require(core.seek(0, 280801), "Interior HOP-boundary seek rejected");
            require(await([&] { return compareBlock(core, reference[0], 1) == 1; }), "New epoch never became ready");
            require(core.sourceFrame(0) == 280802 && core.stemGain(0, 0) == 1 && core.stemGain(0, 1) == 0,
                    "Latest binding or authoritative gains were lost");
            const auto end = track.outputFrames;
            require(core.seek(0, end - 17), "Tail seek rejected");
            require(await([&] { return compareBlock(core, reference[0], 1) == 1; }), "Actual EOF tail never became ready");
            require(compareBlock(core, reference[0], 16) == 16 && compareBlock(core, reference[0], 19) == 0,
                    "Short exact tail was padded/truncated");
            require(core.sourceFrame(0) == end && !track.playback->errorCode(), "Tail coverage/owner health is wrong");
            require(count(fixture, "command", "ack") >= 2 && count(fixture, "fixture", "complete") >= 1 &&
                    count(fixture, "fixture", "runtime") == 1, "Old leases/final complete/runtime lifetime were not serviced");
            stop(track); assertGone(fixture.marker(".started")); require(rootNames(root).isEmpty(), "Full/seek cleanup leaked a job");
        });
    }

    void shortageNeverSubstitutesOriginalAndRecoveryPreservesPeer()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 2 * hop + 211);
            const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), "gate-after-first");
            auto reference = references(directory.path(), 2 * hop + 211);
            auto track = PreparedTrackStore(root, limits(true)).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(track.playback->configureStemRamps(0) && track.playback->prime(0, std::chrono::seconds(30)), "Cannot prime first raw hop");
            RenderCore core(track.playback->sourceRef(), peer()); selectRole(core, 0);
            bool partial = false;
            const auto maximumBlocks = (track.outputFrames + 1022) / 1023 + 1;
            for (std::uint64_t blocks = 0; blocks < maximumBlocks && !core.isBuffering(0); ++blocks) {
                // Published nonfinal packets have4096frames;1023 is coprime
                // and 4096*k%1023=4*k for at most72 slots. It must straddle
                // this gated finite prefix without guessing SRC lookahead.
                const auto delivered = compareBlock(core, reference[0], 1023);
                partial |= delivered > 0 && delivered < 1023;
                require(!track.playback->errorCode(), "Gated source failed before deliberate shortage");
            }
            require(core.isBuffering(0) && partial && core.sourceFrame(0) >= PreparedPlayback::liveReserveFrames && core.sourceFrame(0) < track.outputFrames,
                    "Valid partial raw/converter prefix was not preserved");
            const auto stalled = core.sourceFrame(0);
            require(compareBlock(core, reference[0], 31) == 0 && core.sourceFrame(0) == stalled,
                    "Closed recovery gate consumed target or substituted original mix");
            touch(fixture.marker(".release"));
            require(await([&] { return compareBlock(core, reference[0], 1) == 1; }), "Reserve did not reopen current source");
            require(core.sourceFrame(0) == stalled + 1 && count(fixture, "command", "seek") == 0,
                    "Underrun recovery restarted converter or moved the source");
            stop(track); assertGone(fixture.marker(".started")); require(rootNames(root).isEmpty(), "Recovery cleanup leaked a job");
        });
    }

    void sourceAliasRetargetBeforeReadyRejectsAndReapsService()
    {
        checked([&] {
            QTemporaryDir directory;
            const auto root = directory.filePath("cache");
            const auto original = directory.filePath("original.wav"), other = directory.filePath("other.wav");
            const auto alias = directory.filePath("alias.wav"), nextAlias = directory.filePath("next.wav");
            writeSource(original, 211);
            writeSource(other, 212);
            require(QFile::link(original, alias) && QFile::link(other, nextAlias), "Cannot create source aliases");
            auto fixture = conflux::test::makeStemServiceFixture(directory.path(), "ready-gate");
            std::stop_source cancellation;
            auto load = std::async(std::launch::async, [&] {
                return rejects<std::runtime_error>([&] {
                    (void)PreparedTrackStore(root, limits()).prepareLiveStem(alias, fixture.engine,
                        fixture.service, nextToken(), cancellation.get_token());
                }, "source path changed");
            });
            const bool started = await([&] { return QFileInfo::exists(fixture.marker(".started")); });
            const bool swapped = started &&
                rename(QFile::encodeName(nextAlias).constData(), QFile::encodeName(alias).constData()) == 0;
            if (swapped) conflux::test::writeFixtureBytes(fixture.marker(".release"), {});
            else cancellation.request_stop();
            const bool prompt = load.wait_for(std::chrono::seconds(6)) == std::future_status::ready;
            if (!prompt) cancellation.request_stop();
            const bool rejected = load.get();
            require(swapped && prompt && rejected, "Factory accepted an old live source at the changed alias");
            assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Rejected live source leaked a charged service job");
        });
    }

    void setupFailureWakesAndFactoryCancellationIsBounded_data()
    {
        QTest::addColumn<QByteArray>("mode");
        for (const auto* mode : {"start-failure", "exit-before-ready", "error-before-ready", "truncated-ready", "ready-model", "ready-source", "ready-helper", "ready-extra", "ready-missing", "ready-bool-frames", "ready-gate"})
            QTest::newRow(mode) << QByteArray(mode);
    }
    void setupFailureWakesAndFactoryCancellationIsBounded()
    {
        QFETCH(QByteArray, mode);
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); auto fixture = conflux::test::makeStemServiceFixture(directory.path(), mode);
            if (mode == "start-failure") {
                fixture.engine.pythonExecutable = directory.filePath("not-executable");
                conflux::test::writeFixtureBytes(fixture.engine.pythonExecutable, "not an executable\n");
                require(QFile::setPermissions(fixture.engine.pythonExecutable, QFileDevice::ReadOwner | QFileDevice::WriteOwner), "Cannot protect invalid executable");
            }
            std::stop_source cancellation;
            auto result = std::async(std::launch::async, [&] {
                return rejects<std::exception>([&] {
                    auto track = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken(), cancellation.get_token());
                });
            });
            if (mode != "start-failure")
                require(await([&] { return QFileInfo::exists(fixture.marker(".started")); }), "Fixture never started");
            if (mode == "ready-gate") cancellation.request_stop();
            const bool prompt = result.wait_for(std::chrono::seconds(10)) == std::future_status::ready;
            if (!prompt) cancellation.request_stop(); // Never leave the test-owned child alive after a failed oracle.
            require(result.wait_for(std::chrono::seconds(10)) == std::future_status::ready, "Factory ignored cancellation and failure");
            const auto rejected = result.get();
            require(prompt && rejected, "Known setup failure was hidden behind the60s ready deadline");
            if (mode != "start-failure") assertGone(fixture.marker(".started"));
            else require(!QFileInfo::exists(fixture.marker(".started")), "Failed executable unexpectedly ran fixture");
            require(rootNames(root).isEmpty(), "Setup failure leaked charged job");
        });
    }

    void badMetadataOrLeaseCannotPublishAnyPrefix_data()
    {
        QTest::addColumn<QByteArray>("mode");
        for (const auto* mode : {"accepted-gap", "runtime-future", "source-original", "wrong-hash", "wrong-origin", "wrong-final", "wrong-order", "sequence-gap", "chunk-bool-frames", "short", "changed-lease", "nonfinite", "fifo", "symlink", "complete-early", "error-then-clean", "unexpected-closed", "unknown-event", "stderr-flood"})
            QTest::newRow(mode) << QByteArray(mode);
    }

    void postReadyFailureRetainsCauseAndBoundedStderrAfterCleanup()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211);
            auto fixture = conflux::test::makeStemServiceFixture(directory.path(), "error-after-ready");
            fixture.engine.maxDiagnosticBytes = 8192;
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            const auto handle = live.observations;
            require(handle->failureDetail().empty(), "A healthy returned factory already reported failure");
            auto prime = std::async(std::launch::async, [&] { return live.playback->prime(0, std::chrono::seconds(10)); });
            require(await([&] { return QFileInfo::exists(fixture.marker(".failure-wait")); }),
                    "Post-ready failure fixture did not reach the real prime request");
            require(handle->failureDetail().empty(), "Failure was published before the controlled service fault");
            touch(fixture.marker(".failure-release"));
            require(prime.wait_for(std::chrono::seconds(10)) == std::future_status::ready && !prime.get() &&
                    live.playback->errorCode() == EIO, "Post-ready service error did not fail actual priming");
            const auto detail = handle->failureDetail();
            require(detail.starts_with("Live stem service: fixture post-ready primary error") &&
                    detail.find("Service stderr: ") != std::string::npos &&
                    detail.find("[truncated; last bytes follow]") != std::string::npos &&
                    detail.ends_with("fixture stderr causal tail\n") &&
                    detail.find("fixture stderr prefix") == std::string::npos &&
                    detail.size() == Observations::failureDetailCapacity,
                    "Failure lost its first cause, useful stderr tail or strict retained byte bound");
            stop(live); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty() && handle->counters().producerFinished && handle->failureDetail() == detail,
                    "Cleanup erased/replaced the causal failure or retained its live job");
        });
    }
    void badMetadataOrLeaseCannotPublishAnyPrefix()
    {
        QFETCH(QByteArray, mode);
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), mode);
            const auto sourceHash = digestFile(source), sentinel = readBytes(fixture.marker(".outside"));
            auto track = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(!track.playback->prime(0, std::chrono::seconds(10)) && track.playback->errorCode(), "Malformed service/lease was accepted");
            require(track.playback->errorCode() != ETIMEDOUT && track.playback->errorCode() != ECANCELED,
                    "Protocol/lease failure was hidden as a readiness timeout or cancellation");
            RenderCore core(track.playback->sourceRef(), peer()); selectRole(core, 0);
            std::array<float, 514> output{}; require(core.render(output), "Valid failure render rejected");
            require(core.sourceFrame(0) == 0 && core.sourceFrame(1) == 257 && core.readFailed(0), "Invalid prefix advanced source state");
            for (std::size_t f = 0; f < 257; ++f)
                require(output[f * 2] == .0625F && output[f * 2 + 1] == -.03125F,
                        "Invalid raw prefix or original mix leaked into target output");
            stop(track); assertGone(fixture.marker(".started"));
            require(digestFile(source) == sourceHash && readBytes(fixture.marker(".outside")) == sentinel,
                    "Failure cleanup modified original/outside file");
        });
    }

    void liveReservationIsSharedAndReleasedOnlyAfterCleanup()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto cap = limits(); auto live = PreparedTrackStore(root, cap).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            const auto reusableCap = live.reservedDiskBytes + 8192;
            cap.maxCacheBytes = live.reservedDiskBytes + live.outputFrames * 8 - 1;
            require(rejects<std::length_error>([&] { (void)PreparedTrackStore(root, cap).prepare(source); }, "budget"), "Normal preparation ignored live charge");
            require(rejects<std::length_error>([&] { (void)PreparedTrackStore(root, cap).prepareStemBank(source, fixture.engine); }, "budget"), "Offline stems ignored live charge");
            require(rejects<std::length_error>([&] { (void)PreparedTrackStore(root, cap).prepareLiveStem(source, fixture.engine, fixture.service, nextToken()); }, "budget"), "Second live job spent the same reservation");
            auto entryCap = limits(); entryCap.maxEntries = 1;
            require(rejects<std::length_error>([&] { (void)PreparedTrackStore(root, entryCap).prepare(source); }, "entry"), "Live job did not count toward shared entry ceiling");
            require(rejects<std::length_error>([&] { (void)PreparedTrackStore(root, entryCap).prepareLiveStem(source, fixture.engine, fixture.service, nextToken()); }, "entry"), "Live entry ceiling was bypassed");
            stop(live); require(rootNames(root).isEmpty(), "Retired owner did not release cleaned reservation");
            cap.maxCacheBytes = reusableCap;
            auto replacement = PreparedTrackStore(root, cap).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            stop(replacement); require(rootNames(root).isEmpty(), "Released headroom could not be reused");
        });
    }

    void reserveFromVerifiedLeasePrecedesNextValidation_data()
    {
        QTest::addColumn<bool>("corruptNext");
        QTest::newRow("valid-next") << false;
        QTest::newRow("corrupt-next") << true;
    }

    void reserveFromVerifiedLeasePrecedesNextValidation()
    {
        QFETCH(bool, corruptNext);
        checked([&] {
            QTemporaryDir directory;
            const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 2 * hop + 211);
            auto fixture = conflux::test::makeStemServiceFixture(directory.path(),
                corruptNext ? "coalesced-reserve-corrupt" : "coalesced-reserve");
            auto live = PreparedTrackStore(root, limits(true)).prepareLiveStem(
                source, fixture.engine, fixture.service, nextToken());
            const auto handle = live.observations;
            require(bool(handle), "Coalesced lease test requires observations");
            const bool primed = live.playback->prime(0, std::chrono::seconds(20));
            if (!corruptNext) require(primed, "Valid pair failed to prime");
            std::vector<Observations::Record> rows;
            using Kind = Observations::Kind;
            const auto findNext = [&] {
                return std::ranges::find_if(rows, [](const auto& row) {
                    return row.kind == Kind::ChunkValidated && row.leaseSequence == 2;
                });
            };
            require(await([&] {
                drainObservations(handle, rows);
                return corruptNext ? live.playback->errorCode() != 0 : findNext() != rows.end();
            }), "Second lease did not complete its validation path");
            drainObservations(handle, rows);
            const auto first = std::ranges::find_if(rows, [](const auto& row) {
                return row.kind == Kind::ChunkValidated && row.leaseSequence == 1;
            });
            require(first != rows.end(), "First lease was never fully validated");
            const auto reserve = conflux::audio::PreparedPlayback::liveReserveFrames;
            const auto cutoff = corruptNext ? rows.end() : findNext();
            std::uint64_t supplied = 0;
            for (auto row = first + 1; row != cutoff; ++row) {
                if (row->kind != Kind::PacketAccepted) continue;
                require(row->outputFirst48000 == supplied, "Published reserve is not contiguous");
                supplied += row->outputFrames48000;
            }
            if (corruptNext) {
                require(findNext() == rows.end() &&
                    handle->failureDetail().find("Live lease contains non-finite PCM") != std::string::npos,
                    "Corrupt next lease passed validation or lost its causal error");
                require(supplied <= reserve, "Corrupt next lease contributed output");
            }
            require(supplied == reserve, "Second lease validation overtook the verified reserve");
            if (!corruptNext) {
                const auto reference = references(directory.path(), 2 * hop + 211);
                RenderCore core(live.playback->sourceRef(), peer());
                selectRole(core, 0);
                require(compareBlock(core, reference[0], 113) == 113, "Priority changed the expected PCM");
            }
            stop(live);
            assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Coalesced lease test leaked the owned job");
        });
    }

    void activeSeekPublishesVerifiedReserveBeforeNextLease_data()
    {
        QTest::addColumn<bool>("corruptNext");
        QTest::newRow("valid-next") << false;
        QTest::newRow("corrupt-next") << true;
    }

    void activeSeekPublishesVerifiedReserveBeforeNextLease()
    {
        QFETCH(bool, corruptNext);
        checked([&] {
            QTemporaryDir directory;
            const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            constexpr std::uint64_t frames = 3 * hop + 211;
            constexpr std::uint64_t target = 280800 + 32 * 160; // Seek's raw anchor is exactly HOP.
            writeSource(source, frames);
            const auto reference = references(directory.path(), frames);
            const auto fixture = conflux::test::makeStemServiceFixture(directory.path(),
                corruptNext ? "coalesced-seek-corrupt" : "coalesced-seek");
            auto live = PreparedTrackStore(root, limits(true)).prepareLiveStem(
                source, fixture.engine, fixture.service, nextToken());
            const auto handle = live.observations;
            require(bool(handle), "Active seek test requires observations");
            require(live.playback->configureStemRamps(0) && live.playback->prime(0, std::chrono::seconds(20)),
                    "Cannot prime previous live generation");
            RenderCore core(live.playback->sourceRef(), peer());
            selectRole(core, 0);
            require(compareBlock(core, reference[0], 113) == 113, "Original deck did not begin playback");
            require(core.seek(0, target) && core.sourceFrame(0) == target, "Active seek missed its exact target");
            std::vector<Observation> rows;
            const auto refresh = [&] { drainObservations(handle, rows); };
            const auto findSequence = [&](std::uint64_t sequence) {
                return std::ranges::find_if(rows, [sequence](const auto& row) {
                    return row.kind == ObservationKind::ChunkValidated && row.leaseSequence == sequence;
                });
            };
            require(await([&] {
                refresh();
                require(compareBlock(core, reference[0], 64) == 0, "Stale deck samples leaked before seek release");
                return count(fixture, "command", "seek") == 1;
            }), "Active deck's seek was not acknowledged");
            for (unsigned block = 0; block < 4; ++block)
                require(compareBlock(core, reference[0], 64) == 0, "Stopped transport or stale data affected the peer");
            touch(fixture.marker(".second-generation-release"));
            if (corruptNext) {
                require(await([&] { refresh(); return live.playback->errorCode() != 0; }),
                        "Corrupt seek successor was not rejected");
                require(handle->failureDetail().find("Live lease contains non-finite PCM") != std::string::npos &&
                    findSequence(3) == rows.end(), "Corrupt seek successor became visible or lost its causal error");
            } else {
                require(await([&] { refresh(); return findSequence(3) != rows.end(); }),
                        "Valid seek successor was not validated");
                require(await([&] { return compareBlock(core, reference[0], 113) == 113; }),
                        "Verified seek did not return exact independent PCM at the target");
            }
            refresh();
            const auto first = findSequence(2);
            require(first != rows.end() && first->inputFirst44100 == hop && first->workerGeneration == 2,
                    "Seek did not rebase to the expected verified lease");
            const auto newEpoch = first->providerEpoch;
            auto next = target;
            const auto limit = corruptNext ? rows.end() : findSequence(3);
            for (auto row = first + 1; row != limit; ++row) {
                if (row->kind != ObservationKind::PacketAccepted) continue;
                require(row->providerEpoch == newEpoch && row->workerGeneration == 2 &&
                    row->outputFirst48000 == next, "An old or discontinuous packet crossed the seek");
                next += row->outputFrames48000;
            }
            require(next-target == PreparedPlayback::liveReserveFrames,
                    "Successor validation overtook the active seek reserve");
            require(count(fixture, "command", "load") == 1 && count(fixture, "command", "seek") == 1,
                    "Active seek duplicated its worker request");
            stop(live);
            assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Active seek fixture leaked its owned job");
        });
    }

    void longCorruptLeaseIsRejectedWithoutObservedRenderedPrefix()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 2 * hop + 211);
            const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), "late-nonfinite");
            auto live = PreparedTrackStore(root, limits(true)).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            // Hash/geometry are correct. The last sample of role2 in the first
            // HOP is NaN, beyond enough early input to fill the initial reserve.
            // This observes rejection/no rendered prefix. Source review must
            // separately prove whole-lease validation precedes publication:
            // terminal health can mask an earlier transient ring publication.
            require(!live.playback->prime(0, std::chrono::seconds(30)) && live.playback->errorCode() &&
                live.playback->errorCode() != ETIMEDOUT, "Long corrupt lease was not rejected before prime succeeded");
            RenderCore core(live.playback->sourceRef(), peer()); selectRole(core, 0);
            std::array<float, 514> output{}; require(core.render(output), "Valid failed-bank render rejected");
            require(core.sourceFrame(0) == 0 && core.readFailed(0), "Late invalid lease leaked a rendered prefix");
            for (std::size_t f = 0; f < 257; ++f)
                require(output[f * 2] == .0625F && output[f * 2 + 1] == -.03125F,
                        "Late invalid lease/original mix contaminated independent peer");
            stop(live); assertGone(fixture.marker(".started"));
        });
    }

    void startupRuntimeMayNameKnownOlderOrSupersedingGeneration_data()
    {
        QTest::addColumn<QByteArray>("mode");
        QTest::newRow("old-startup-tag") << QByteArray("late-runtime-old");
        QTest::newRow("superseding-startup-tag") << QByteArray("late-runtime-current");
    }
    void startupRuntimeMayNameKnownOlderOrSupersedingGeneration()
    {
        QFETCH(QByteArray, mode);
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), mode);
            auto reference = references(directory.path(), 211);
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(live.playback->configureStemRamps(0), "Cannot configure pending startup bank");
            std::stop_source firstCancellation;
            auto first = std::async(std::launch::async, [&] {
                return live.playback->prime(0, std::chrono::seconds(30), firstCancellation.get_token());
            });
            const bool requested = await([&] { return QFileInfo::exists(fixture.marker(".load-wait")); });
            firstCancellation.request_stop();
            require(requested && !first.get() && live.playback->errorCode() == ECANCELED,
                    "First startup could not be cancelled without terminating the owner");
            require(live.playback->prime(0, std::chrono::seconds(30)), "Known delayed startup tag was rejected");
            RenderCore core(live.playback->sourceRef(), peer()); selectRole(core, 0);
            require(compareBlock(core, reference[0], 17) == 17 && !live.playback->errorCode(),
                    "Delayed lifetime runtime tag did not lead to the current audio binding");
            require(count(fixture, "command", "load") == 1 && count(fixture, "fixture", "runtime") == 1,
                    "Cancellation silently restarted the runtime");
            stop(live); require(rootNames(root).isEmpty(), "Delayed startup cleanup leaked a job");
        });
    }

    void runtimeReplacementIsBoundToRetiredGeneration_data()
    {
        QTest::addColumn<QByteArray>("mode");
        QTest::addColumn<bool>("accepted");
        QTest::newRow("older-fault-same-runtime") << QByteArray("runtime-restart") << true;
        QTest::newRow("duplicate-without-proof") << QByteArray("runtime-restart-no-proof") << false;
        QTest::newRow("replaces-current-generation") << QByteArray("runtime-restart-current") << false;
        QTest::newRow("changed-runtime-revision") << QByteArray("runtime-restart-changed") << false;
        QTest::newRow("older-fault-after-source") << QByteArray("runtime-restart-after-source") << true;
        QTest::newRow("changed-runtime-after-source") << QByteArray("runtime-restart-changed-after-source") << false;
    }
    void runtimeReplacementIsBoundToRetiredGeneration()
    {
        QFETCH(QByteArray, mode);
        QFETCH(bool, accepted);
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211);
            const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), mode);
            auto reference = references(directory.path(), 211);
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(live.playback->configureStemRamps(0) && live.playback->prime(0, std::chrono::seconds(10)),
                    "Cannot establish initial runtime and reserve");
            const bool primed = live.playback->prime(37, std::chrono::seconds(10));
            require(primed == accepted, "Replacement runtime admission differs from its retired-generation proof");
            if (accepted) {
                RenderCore core(live.playback->sourceRef(), peer()); selectRole(core, 0);
                require(core.restorePrimedCursor(0, 37) && compareBlock(core, reference[0], 17) == 17,
                        "Replacement runtime did not preserve seek PCM and source clock");
                require(count(fixture, "fixture", "runtime") == 2 && count(fixture, "command", "seek") == 1,
                        "Unexpected replacement receipt or seek count");
            } else {
                require(live.playback->errorCode() != 0, "Rejected replacement left the owner healthy");
            }
            stop(live); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Replacement verification leaked a job");
        });
    }

    void olderOrdinaryEventAfterNewAcceptedControlIsFatal_data()
    {
        QTest::addColumn<QByteArray>("mode");
        QTest::newRow("ordinary-stale") << QByteArray("stale-after-seek");
        QTest::newRow("accepted-reset") << QByteArray("accepted-reset");
    }
    void olderOrdinaryEventAfterNewAcceptedControlIsFatal()
    {
        QFETCH(QByteArray, mode);
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), mode);
            auto reference = references(directory.path(), 211);
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(live.playback->configureStemRamps(0) && live.playback->prime(0, std::chrono::seconds(10)), "Cannot prime valid initial generation");
            RenderCore core(live.playback->sourceRef(), peer()); selectRole(core, 0);
            require(compareBlock(core, reference[0], 1) == 1 && core.seek(0, 0), "Cannot supersede initial source");
            require(await([&] { return live.playback->errorCode() != 0; }), "Old ordinary event after accepted seek was silently rebound");
            require(compareBlock(core, reference[0], 31) == 0 && core.readFailed(0), "Failed generation leaked old queued PCM");
            stop(live);
        });
    }

    void unacceptedAckRemainsOutstandingDuringSignalCleanup()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), "ack-held");
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            std::stop_source priming;
            auto prime = std::async(std::launch::async, [&] {
                return live.playback->prime(0, std::chrono::seconds(30), priming.get_token());
            });
            const bool held = await([&] { return QFileInfo::exists(fixture.marker(".held")); });
            priming.request_stop(); const bool primed = prime.get();
            require(held, "Fixture did not retain an unaccepted ACK");
            const int prior = live.playback->errorCode();
            require((primed && prior == 0) || (!primed && prior == ECANCELED), "Unaccepted ACK was treated as corrupt audio");
            live.playback->stop();
            require(live.playback->errorCode() == prior, "Signal closed count synthesized an ACK or poisoned clean cancellation");
            const auto rows = trace(fixture);
            const auto closed = std::ranges::find_if(rows, [](const auto& row) { return row.value("fixture").toString() == "closed"; });
            require(closed != rows.end() && closed->value("outstanding_slots").toDouble() == 1,
                    "Fixture failed to preserve the actually unaccepted lease");
            live.playback.reset(); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Stopped ACK lease was not cleaned after whole-group proof");
        });
    }

    void acceptedAckAndClosedCountsMustMatchActualLeases_data()
    {
        QTest::addColumn<QByteArray>("mode");
        QTest::newRow("normal-accepted-ack") << QByteArray("good");
        QTest::newRow("wrong-accepted-ack") << QByteArray("bad-ack");
        QTest::newRow("wrong-closed-count") << QByteArray("bad-closed-count");
        QTest::newRow("legacy-closed") << QByteArray("legacy-closed");
        QTest::newRow("native-kill") << QByteArray("native-signal");
        QTest::newRow("ambiguous-native-shutdown") << QByteArray("bad-native-shutdown");
    }
    void acceptedAckAndClosedCountsMustMatchActualLeases()
    {
        QFETCH(QByteArray, mode);
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), mode);
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            const bool primed = live.playback->prime(0, std::chrono::seconds(10));
            require(await([&] { return count(fixture, "command", "ack") != 0; }), "No consumed-input ACK was issued");
            if (mode == "bad-ack")
                require(await([&] { return live.playback->errorCode() != 0; }), "Wrong accepted ACK identity was ignored");
            else require(primed && !live.playback->errorCode(), "Valid prefix failed before closing");
            const bool valid = mode == "good" || mode == "legacy-closed" || mode == "native-signal";
            const auto handle = live.observations;
            std::vector<Observation> rows;
            if (mode != "good" && mode != "bad-ack") {
                // Ordinary cancellation may reap the child before a receipt arrives.
                // Exercise close-packet validation through the finite diagnostic drain.
                RenderCore core(live.playback->sourceRef(), peer());
                std::array<float, 1024> output{};
                require(await([&] {
                    return core.render(output) && core.sourceFrame(0) == live.outputFrames;
                }), "Close receipt fixture did not render through EOF");
                drainObservations(handle, rows);
                const auto accepted = uniqueObservation(rows, ObservationKind::CommandAccepted);
                require(handle->requestDiagnosticDrain(accepted.providerEpoch, accepted.workerGeneration,
                    Clock::now() + std::chrono::seconds(5)), "Cannot request a finite close receipt");

                using DrainState = Observations::DiagnosticDrainState;
                require(await([&] {
                    const auto state = handle->diagnosticDrainStatus().state;
                    return state == DrainState::ReadyForStop || state == DrainState::Failed;
                }, std::chrono::seconds(5)), "Finite close receipt did not resolve");
                require(handle->diagnosticDrainStatus().state ==
                    (valid ? DrainState::ReadyForStop : DrainState::Failed),
                    "Close receipt admission differed from its expected wire validity");
            }
            live.playback->stop();
            require(valid == (live.playback->errorCode() == 0),
                "Closing message erased an error or accepted invalid telemetry");
            if (mode == "bad-closed-count")
                require(handle->failureDetail().find("Unexpected stem close or outstanding lease count") != std::string::npos,
                    "Wrong outstanding lease count did not reach close-packet validation");
            if (mode == "bad-native-shutdown")
                require(handle->failureDetail().find("Ambiguous native shutdown status") != std::string::npos,
                    "Ambiguous native shutdown did not reach close-packet validation");
            if (mode == "legacy-closed" || mode == "native-signal") {
                drainObservations(handle, rows);
                const auto& closed = uniqueObservation(rows, ObservationKind::ServiceClosed);
                if (mode == "legacy-closed")
                    require(!closed.nativeShutdown, "Legacy close invented a native status");
                else
                    require(closed.nativeShutdown && closed.nativeShutdown->exitStatus == -9 &&
                        closed.nativeShutdown->killRequested, "Bridge lost the native signal or kill request");
            }
            live.playback.reset(); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Proven group cleanup did not remove known safe job");
        });
    }

    void continuingJsonlIsBoundedByUnreadDataNotLifetimeBytes()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto reference = references(directory.path(), 211);
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(live.playback->configureStemRamps(0) && live.playback->prime(0, std::chrono::seconds(10)), "Cannot prime continuing stream");
            RenderCore core(live.playback->sourceRef(), peer()); selectRole(core, 0);
            for (unsigned cycle = 0; cycle < 64; ++cycle) {
                if (cycle) require(core.seek(0, 0), "Repeated seek rejected");
                require(await([&] { return compareBlock(core, reference[0], 1) == 1; }), "Consumed JSONL bytes were retained as a lifetime cap");
            }
            live.playback->stop(); require(!live.playback->errorCode(), "Finite continuing stream became a diagnostic overflow");
            const auto rows = trace(fixture);
            const auto closed = std::ranges::find_if(rows, [](const auto& row) { return row.value("fixture").toString() == "closed"; });
            require(closed != rows.end() && closed->value("wire_bytes_before_closed").toDouble() > 65536 &&
                count(fixture, "command", "load") == 1 && count(fixture, "fixture", "runtime") == 1,
                "Fixture did not actually exceed one-shot output capacity with one runtime");
            live.playback.reset(); require(rootNames(root).isEmpty(), "Continuing protocol cleanup leaked a job");
        });
    }

    void liveInputAdmissionChargesOnlyOneDecodedCopy()
    {
        checked([&] {
            QTemporaryDir directory;
            const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211);
            const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto cap = limits();
            auto observed = PreparedTrackStore(root, cap).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            const auto serviceOverhead = observed.reservedDiskBytes - observed.observations->setup().inputFrames44100 * 8;
            stop(observed);
            cap.maxPreparedBytes = 64 * 1024 * 1024;
            cap.maxCacheBytes = cap.maxPreparedBytes + serviceOverhead - 1;
            require(rejects<std::length_error>([&] {
                (void)PreparedTrackStore(root, cap).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            }), "Live factory overspent its one-copy bound");
            ++cap.maxCacheBytes;
            auto admitted = PreparedTrackStore(root, cap).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(admitted.playback->prime(0, std::chrono::seconds(10)), "Direct live input did not pass service verification");
            stop(admitted);
            require(rootNames(root).isEmpty(), "Direct live preparation retained a private job");
        });
    }

    void optionalReplayReservationSharesLiveBudget()
    {
        checked([&] {
            QTemporaryDir directory;
            const auto source = directory.filePath("long.wav"), root = directory.filePath("cache");
            writeSource(source, 17 * 257985ULL + 137);
            const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto cap = limits();
            cap.maxPreparedBytes = 48 * 1024 * 1024;
            cap.maxCacheBytes = 1024ULL * 1024 * 1024;
            auto first = PreparedTrackStore(root, cap).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            cap.maxCacheBytes = first.reservedDiskBytes + 100 * 1024 * 1024;
            auto second = PreparedTrackStore(root, cap).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(first.reservedDiskBytes == second.reservedDiskBytes + 264245248,
                    "An optional replay reservation was skipped or charged to both jobs");
            require(second.playback->prime(0, std::chrono::seconds(10)), "Live playback failed under the smaller budget");
            stop(first);
            stop(second);
            require(rootNames(root).isEmpty(), "Replay reservation retained its job after shutdown");
        });
    }

    void concurrentLiveAdmissionsCannotOverspend()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto cap = limits(); auto measured = PreparedTrackStore(root, cap).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            cap.maxCacheBytes = measured.reservedDiskBytes * 2 - 1; stop(measured);
            auto start = [&](std::uint64_t token) -> std::optional<PreparedLiveStemTrack> {
                try { return PreparedTrackStore(root, cap).prepareLiveStem(source, fixture.engine, fixture.service, token); }
                catch (const std::length_error&) { return std::nullopt; }
                catch (const std::runtime_error& error) {
                    if (std::string_view(error.what()) == "Prepared cache is busy") return std::nullopt;
                    throw;
                }
            };
            auto a = std::async(std::launch::async, [&] { return start(nextToken()); });
            auto b = std::async(std::launch::async, [&] { return start(nextToken()); });
            auto left = a.get(), right = b.get();
            require(bool(left) != bool(right), "Cooperating factories overspent one remaining job slot");
            if (left) stop(*left); if (right) stop(*right);
            require(rootNames(root).isEmpty(), "Concurrent admission leaked a reservation");
        });
    }

    void liveAndExistingPreparationShareOneAdmission_data()
    {
        QTest::addColumn<bool>("stems");
        QTest::newRow("normal-versus-live") << false;
        QTest::newRow("offline-bank-versus-live") << true;
    }
    void liveAndExistingPreparationShareOneAdmission()
    {
        QFETCH(bool, stems);
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 1025); const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto cap = limits(); cap.maxPreparedBytes = 16384;
            auto measured = PreparedTrackStore(root, cap).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            // Both operations fit alone. Their actual live reservation + PCM
            // alone cannot fit together, independently of private JSON layout.
            cap.maxCacheBytes = measured.reservedDiskBytes + measured.outputFrames * 8 * (stems ? 4 : 1) - 1;
            stop(measured);
            auto live = std::async(std::launch::async, [&]() -> std::optional<PreparedLiveStemTrack> {
                try { return PreparedTrackStore(root, cap).prepareLiveStem(source, fixture.engine, fixture.service, nextToken()); }
                catch (const std::length_error&) { return std::nullopt; }
                catch (const std::runtime_error& error) {
                    if (std::string_view(error.what()) == "Prepared cache is busy") return std::nullopt;
                    throw;
                }
            });
            auto prior = std::async(std::launch::async, [&] {
                try {
                    if (stems) (void)PreparedTrackStore(root, cap).prepareStemBank(source, fixture.engine);
                    else (void)PreparedTrackStore(root, cap).prepare(source);
                    return true;
                } catch (const std::length_error&) { return false; }
                catch (const std::runtime_error& error) {
                    if (std::string_view(error.what()) == "Prepared cache is busy") return false;
                    throw;
                }
            });
            auto owner = live.get(); const bool cached = prior.get();
            require(bool(owner) != cached, "Normal/offline and live admissions both spent incompatible headroom");
            if (owner) stop(*owner);
            if (cached) {
                if (stems) require(PreparedTrackStore(root, cap).prepareStemBank(source, fixture.engine).cacheHit, "Race damaged complete bank entry");
                else require(PreparedTrackStore(root, cap).prepare(source).cacheHit, "Race damaged complete normal entry");
            } else require(rootNames(root).isEmpty(), "Losing admission leaked a private job");
        });
    }

    void unsafeCleanupPreservesItsChargeAndValidCacheBytes()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), "preserve-job");
            auto cap = limits();
            auto offline = PreparedTrackStore(root, cap).prepareStemBank(source, fixture.engine);
            const auto key = offline.artifactKey;
            const auto manifestPath = QDir(root).filePath(key + "/manifest.json");
            const auto manifest = readBytes(manifestPath);
            auto live = PreparedTrackStore(root, cap).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            const auto charge = live.reservedDiskBytes;
            const auto serviceJob = QString::fromUtf8(readBytes(fixture.marker(".job")));
            stop(live); assertGone(fixture.marker(".started"));
            require(QFileInfo::exists(serviceJob + "/unknown-owner"), "Unsafe live tree was silently deleted");
            auto tighter = cap; tighter.maxCacheBytes = charge - 1;
            require(rejects<std::exception>([&] { (void)PreparedTrackStore(root, tighter).prepare(source); }), "New store ignored preserved live reservation");
            require(readBytes(manifestPath) == manifest, "Tighter budget deleted valid normal entry");
            const auto reservationPath = QFileInfo(serviceJob).dir().filePath("reservation.json");
            conflux::test::writeFixtureBytes(reservationPath, "{\"schema\":1,\"bytes\":1}\n");
            require(rejects<std::exception>([&] { (void)PreparedTrackStore(root, cap).prepare(source); }),
                    "Implausibly small preserved live reservation was admitted");
            require(readBytes(manifestPath) == manifest, "Invalid live reservation changed valid cache entry");
        });
    }

    void separateServicePinPreservesFiveAssetOfflineIdentity()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            auto offline = PreparedTrackStore(root, limits()).prepareStemBank(source, fixture.engine);
            const auto prefix = fixture.engine.exporterPath.left(fixture.engine.exporterPath.size() - 3);
            const auto calls = readBytes(prefix + ".calls");
            require(QFile::remove(prefix + ".prefix"), "Cannot clear offline description marker");
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(live.artifactKey == offline.artifactKey && live.artifactKey.size() == 64 &&
                    live.sourceSha256 == offline.sourceSha256,
                    "Live setup did not capture the existing prepared-bank identity");
            require(!QFileInfo::exists(prefix + ".prefix") && readBytes(prefix + ".calls") == calls &&
                    count(fixture, "command", "load") == 0 && count(fixture, "fixture", "runtime") == 0,
                    "Capturing live identity started another description/export/inference request");
            stop(live);
            const auto alternative = directory.filePath("alternative-service.py");
            conflux::test::writeFixtureBytes(alternative, readBytes(fixture.service) + "\n# distinct service bytes\n");
            auto other = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, alternative, nextToken());
            require(other.artifactKey == live.artifactKey && other.artifactKey == offline.artifactKey &&
                    other.observations->setup().serviceSha256 != live.observations->setup().serviceSha256,
                    "Service-only identity changed the compatible prepared-bank key");
            require(!QFileInfo::exists(prefix + ".prefix") && readBytes(prefix + ".calls") == calls,
                    "Service-only key capture launched a redundant exporter process");
            stop(other);
            auto reused = PreparedTrackStore(root, limits()).prepareStemBank(source, fixture.engine);
            require(reused.cacheHit && reused.artifactKey == offline.artifactKey,
                    "Separate service identity changed the existing five-asset offline cache identity");
        });
    }

    void missingCapturedBankDoesNotDescribeWhileLiveJobExists()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            PreparedTrackStore store(root, limits());
            auto live = store.prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            const auto prefix = fixture.engine.exporterPath.left(fixture.engine.exporterPath.size() - 3) + ".prefix";
            require(!QFileInfo::exists(prefix), "Live setup unexpectedly started the exporter descriptor");
            require(!store.findPreparedStemBank(source, fixture.engine, {}, live.artifactKey),
                    "Live-only job was accepted as a prepared bank");
            require(!QFileInfo::exists(prefix), "Missing captured bank restarted the Python descriptor during live playback");
            stop(live); assertGone(fixture.marker(".started"));
            require(rootNames(root).isEmpty(), "Miss lookup changed live-job cleanup");
        });
    }

    void capturedPreparedIdentityRejectsChangedPipeline_data()
    {
        QTest::addColumn<QByteArray>("changed");
        QTest::newRow("runtime-bytes") << QByteArray("runtime");
        QTest::newRow("model-bytes") << QByteArray("model");
        QTest::newRow("backend") << QByteArray("backend");
        QTest::newRow("threads") << QByteArray("threads");
    }
    void capturedPreparedIdentityRejectsChangedPipeline()
    {
        QFETCH(QByteArray, changed);
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); auto fixture = conflux::test::makeStemServiceFixture(directory.path());
            PreparedTrackStore store(root, limits());
            auto originalBank = store.prepareStemBank(source, fixture.engine);
            auto live = store.prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            const auto capturedKey = live.artifactKey;
            require(capturedKey == originalBank.artifactKey, "Initial live and prepared identities differ");
            stop(live); assertGone(fixture.marker(".started"));
            if (changed == "runtime") conflux::test::writeFixtureBytes(fixture.engine.runtimePath, "changed runtime fixture\n");
            else if (changed == "model") conflux::test::writeFixtureBytes(fixture.engine.modelPath, "changed model fixture\n");
            else if (changed == "backend") fixture.engine.backend = "cpu";
            else ++fixture.engine.threads;
            const auto callsPath = fixture.engine.exporterPath.left(fixture.engine.exporterPath.size() - 3) + ".calls";
            const auto calls = readBytes(callsPath);
            require(!store.findPreparedStemBank(source, fixture.engine, {}, capturedKey) && readBytes(callsPath) == calls,
                    "Changed pipeline reused the old bank or started an exporter during discovery");
            auto changedBank = store.prepareStemBank(source, fixture.engine);
            require(live.artifactKey == capturedKey && changedBank.artifactKey != capturedKey &&
                    changedBank.sourceSha256 == live.sourceSha256,
                    "Captured live identity followed changed paths/configuration or accepted another pipeline");
            require(!store.findPreparedStemBank(source, fixture.engine, {}, capturedKey),
                    "Captured lookup adopted another pipeline's bank");
            auto reused = store.findPreparedStemBank(source, fixture.engine, {}, changedBank.artifactKey);
            require(reused && reused->artifactKey == changedBank.artifactKey && reused->artifactKey != capturedKey,
                    "New pipeline lookup did not remain distinct from the active captured identity");
        });
    }

    void stopReapsRealInheritedChildAndPreCancelledDoesNotSpawn()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211); const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), "descendant");
            FixtureChildSafety nativeSafety{fixture.marker(".native"), fixture.marker(".native-start")};
            require(rejects<std::invalid_argument>([&] {
                (void)PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, 0);
            }), "Zero ring identity was admitted");
            auto tiny = limits(); tiny.maxPreparedBytes = 211 * 8;
            require(rejects<std::length_error>([&] {
                (void)PreparedTrackStore(root, tiny).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            }, "budget"), "Actual48k output count was not checked before spawn");
            std::stop_source cancelled; cancelled.request_stop();
            require(rejects<std::runtime_error>([&] { (void)PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken(), cancelled.get_token()); }, "cancel"), "Already-cancelled factory spawned a child");
            require(!QFileInfo::exists(fixture.marker(".started")), "Cancelled preparation started service");
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(await([&] { return QFileInfo::exists(fixture.marker(".native")); }), "No real inherited child was created");
            nativeSafety.capture();
            const auto servicePid = readBytes(fixture.marker(".started")).trimmed().toLongLong();
            const auto nativePid = readBytes(fixture.marker(".native")).trimmed().toLongLong();
            require(servicePid > 1 && nativePid > 1 && getpgid(pid_t(nativePid)) == servicePid,
                    "Fake native escaped the caller-owned process session");
            stop(live); assertGone(fixture.marker(".started")); assertGone(fixture.marker(".native"));
            require(rootNames(root).isEmpty(), "Known-group cleanup did not release job");
        });
    }

    void exitedServiceLeaderStillFinishesAndReapsItsKnownGroup()
    {
        checked([&] {
            QTemporaryDir directory; const auto source = directory.filePath("source.wav"), root = directory.filePath("cache");
            writeSource(source, 211);
            FixtureSubreaper subreaper; // Outlives service and identity-bound fallback cleanup.
            const auto fixture = conflux::test::makeStemServiceFixture(directory.path(), "dead-leader");
            FixtureChildSafety nativeSafety{fixture.marker(".native"), fixture.marker(".native-start")};
            auto live = PreparedTrackStore(root, limits()).prepareLiveStem(source, fixture.engine, fixture.service, nextToken());
            require(await([&] { return QFileInfo::exists(fixture.marker(".native")); }), "No real child before leader exit");
            nativeSafety.capture();
            const auto servicePid = readBytes(fixture.marker(".started")).trimmed().toLongLong();
            require(servicePid > 1 && getpgid(nativeSafety.process) == servicePid,
                    "Leader-exit child did not start in the owned session");
            conflux::test::writeFixtureBytes(fixture.marker(".exit"), "exit direct leader now\n");
            // Reap ONLY this previously identity-bound child while the product
            // checks its known group. No waitpid(-1), PID scan or reap thread.
            require(await([&] { return nativeSafety.reapKnown(); }),
                    "Exited leader's surviving child was not terminated by owned-group cleanup");
            require(await([&] { return live.playback->errorCode() != 0; }), "Unexpected leader exit was not a terminal producer failure");
            stop(live);
            assertGone(fixture.marker(".started")); assertGone(fixture.marker(".native"));
            require(rootNames(root).isEmpty(), "Dead-leader group proof did not release the safe job/reservation");
            // Product assertions finish before fallback safety can signal.
        });
    }
};
QTEST_GUILESS_MAIN(LiveStemBridgeTest)
#include "live_stem_bridge_test.moc"
