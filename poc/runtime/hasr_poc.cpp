// Host-authoritative state replication POC: measures guest-memory capture, page deltas and
// reconstruction cost at deterministic VI retraces on the real recompiled game.
//
//   NSMBW_HASR_POC=1                 enable the measurement harness
//   NSMBW_HASR_EVERY=<n>             sample every n retraces (default 1)
//   NSMBW_HASR_MAX_FRAMES=<n>        stop after n sampled frames (0 = unlimited)
//   NSMBW_HASR_VERIFY_EVERY=<n>      full reconstructed-memory check every n samples (default 30)
//   NSMBW_HASR_REPORT=<path>         CSV report path
//   NSMBW_HASR_DUMP_DIR=<path>       write sample raw deltas for offline compression tests
//   NSMBW_HASR_DUMP_COUNT=<n>        how many sample deltas to write (default 4)
//   NSMBW_HASR_DUMP_EVERY=<n>        sample a dump every n sampled frames (default 30)
//
// Nothing here is wired into production netplay: it is an isolated, throwaway spike branch.
#include "hle/audio/ax_dsp.h"
#include "memory.h"
#include "netplay/net_socket.h"
#include "runtime_log.h"

#include <xxhash.h>

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <string>
#include <thread>
#include <vector>

namespace HasrPoc {
namespace {

using Clock = std::chrono::steady_clock;

constexpr size_t kPageSize = 4096;
constexpr size_t kMem1Size = 24u * 1024u * 1024u;
constexpr size_t kMem2Size = 128u * 1024u * 1024u;

struct Region {
    const char* name;
    uint32_t base;
    size_t size;
    size_t logicalOffset;  // byte offset in the flattened snapshot
    uint8_t* guest;        // host-view pointer to guest memory
};

struct Settings {
    bool enabled = false;
    uint32_t every = 1;
    uint32_t maxFrames = 0;
    uint32_t verifyEvery = 30;
    uint32_t dumpEvery = 30;
    uint32_t dumpCount = 4;
    uint32_t startRetrace = 0;
    std::filesystem::path reportPath;
    std::filesystem::path dumpDir;
    std::filesystem::path keyframeFile;
    Netplay::Address udpDestination{};
    bool udpEnabled = false;
};

const Settings& GetSettings() {
    static const Settings settings = [] {
        Settings s;
        const char* enable = std::getenv("NSMBW_HASR_POC");
        s.enabled = enable != nullptr && enable[0] != '\0' && std::strcmp(enable, "0") != 0;
        if (!s.enabled) {
            return s;
        }
        const auto envU32 = [](const char* name, uint32_t fallback) {
            const char* v = std::getenv(name);
            if (v == nullptr || *v == '\0') return fallback;
            return static_cast<uint32_t>(std::strtoul(v, nullptr, 10));
        };
        s.every = std::max(1u, envU32("NSMBW_HASR_EVERY", s.every));
        s.maxFrames = envU32("NSMBW_HASR_MAX_FRAMES", s.maxFrames);
        s.verifyEvery = std::max(1u, envU32("NSMBW_HASR_VERIFY_EVERY", s.verifyEvery));
        s.dumpEvery = std::max(1u, envU32("NSMBW_HASR_DUMP_EVERY", s.dumpEvery));
        s.dumpCount = envU32("NSMBW_HASR_DUMP_COUNT", s.dumpCount);
        s.startRetrace = envU32("NSMBW_HASR_START_RETRACE", s.startRetrace);
        if (const char* report = std::getenv("NSMBW_HASR_REPORT"); report != nullptr && *report != '\0') {
            s.reportPath = std::filesystem::u8path(report);
        }
        if (const char* dump = std::getenv("NSMBW_HASR_DUMP_DIR"); dump != nullptr && *dump != '\0') {
            s.dumpDir = std::filesystem::u8path(dump);
        }
        if (const char* keyframe = std::getenv("NSMBW_HASR_KEYFRAME_FILE"); keyframe != nullptr && *keyframe != '\0') {
            s.keyframeFile = std::filesystem::u8path(keyframe);
        }
        if (const char* udp = std::getenv("NSMBW_HASR_UDP"); udp != nullptr && *udp != '\0') {
            if (Netplay::ParseAddress(udp, 53100, s.udpDestination)) {
                s.udpEnabled = true;
            }
        }
        return s;
    }();
    return settings;
}

struct State {
    bool initialized = false;
    bool stopped = false;
    std::vector<Region> regions;
    size_t totalBytes = 0;
    uint32_t totalPages = 0;

    // Authoritative baseline (last sampled host state) and the reconstructed client copy.
    std::vector<uint8_t> baseline;
    std::vector<uint8_t> reconstructed;

    std::vector<uint8_t> delta;  // serialized changed pages: u32 page id + kPageSize data
    std::vector<uint32_t> dirtyPages;
    Netplay::UdpSocket udpSender;
    uint64_t udpPackets = 0;
    uint64_t udpBytes = 0;
    uint64_t udpMaxPacketsPerFrame = 0;

    uint64_t samples = 0;
    uint64_t totalChangedPages = 0;
    uint64_t maxChangedPages = 0;
    uint64_t totalDeltaBytes = 0;
    uint64_t maxDeltaBytes = 0;
    uint64_t totalCaptureUs = 0;
    uint64_t maxCaptureUs = 0;
    uint64_t totalApplyUs = 0;
    uint64_t totalVerifyUs = 0;
    uint64_t verifyMismatches = 0;
    uint64_t dumpsWritten = 0;
    uint64_t firstRetrace = 0;
    uint64_t lastRetrace = 0;
    Clock::time_point startedAt{};

    std::ofstream report;
    bool reportOpened = false;

    bool haveDumpBaseline = false;
};

State& GetState() {
    static State state;
    return state;
}

uint32_t SceneNow() {
    uint32_t word = 0;
    return Memory::TryRead32(0x80428730u, word) ? (word & 0xFFFFu) : 0xFFFFu;
}

uint32_t Crc32(const uint8_t* data, size_t length) {
    static uint32_t table[256];
    static bool ready = false;
    if (!ready) {
        for (uint32_t i = 0; i < 256; ++i) {
            uint32_t c = i;
            for (int k = 0; k < 8; ++k) {
                c = (c & 1u) != 0 ? (0xEDB88320u ^ (c >> 1)) : (c >> 1);
            }
            table[i] = c;
        }
        ready = true;
    }
    uint32_t crc = 0xFFFFFFFFu;
    for (size_t i = 0; i < length; ++i) {
        crc = table[(crc ^ data[i]) & 0xFFu] ^ (crc >> 8);
    }
    return ~crc;
}

void PutU32(uint8_t* p, uint32_t v) { std::memcpy(p, &v, 4); }

// Sends one frame's raw delta as a stream of 1200-byte UDP datagrams. Header:
// magic(4) frame(4) seq(4) seqCount(4) totalSize(4) payloadLen(4) crc32(4) = 28 bytes.
// The CRC is over the whole serialized delta, matching zlib.crc32 in the Python receiver.
bool SendDeltaUdp(State& st, const Settings& cfg, uint32_t retrace, const std::vector<uint8_t>& delta) {
    constexpr uint32_t kMagic = 0x48415352u;  // "HASR"
    constexpr size_t kChunk = 1200;
    constexpr size_t kHeader = 28;
    const bool needEmpty = delta.empty();
    const size_t chunkCount = needEmpty ? 1u : (delta.size() + kChunk - 1) / kChunk;
    const uint32_t crc = Crc32(delta.data(), delta.size());
    uint8_t packet[kHeader + kChunk];
    uint64_t sent = 0;
    for (size_t i = 0; i < chunkCount; ++i) {
        const size_t offset = i * kChunk;
        const size_t payloadLen = needEmpty ? 0 : std::min(kChunk, delta.size() - offset);
        PutU32(packet + 0, kMagic);
        PutU32(packet + 4, retrace);
        PutU32(packet + 8, static_cast<uint32_t>(i));
        PutU32(packet + 12, static_cast<uint32_t>(chunkCount));
        PutU32(packet + 16, static_cast<uint32_t>(delta.size()));
        PutU32(packet + 20, static_cast<uint32_t>(payloadLen));
        PutU32(packet + 24, crc);
        if (payloadLen != 0) {
            std::memcpy(packet + kHeader, delta.data() + offset, payloadLen);
        }
        st.udpSender.SendTo(cfg.udpDestination, packet, kHeader + payloadLen);
        ++sent;
    }
    st.udpPackets += sent;
    st.udpBytes += delta.size();
    st.udpMaxPacketsPerFrame = std::max(st.udpMaxPacketsPerFrame, sent);
    return true;
}

bool Initialize(State& st) {
    const Settings& cfg = GetSettings();
    auto addRegion = [&](const char* name, uint32_t base, size_t size) -> bool {
        if (!Memory::Contains(base, size)) {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-poc: region %s (%08X, %zu bytes) not mapped\n", name, base, size);
            return false;
        }
        uint8_t* ptr = Memory::GetPointer(base, size);
        if (ptr == nullptr) {
            return false;
        }
        st.regions.push_back(Region{name, base, size, st.totalBytes, ptr});
        st.totalBytes += size;
        return true;
    };
    // The two guest RAM banks. MEM2 is 128 MiB mapped on this build; keep the full bank so the
    // measurement does not assume which half the game touches.
    if (!addRegion("MEM1", 0x80000000u, kMem1Size) || !addRegion("MEM2", 0x90000000u, kMem2Size)) {
        return false;
    }
    if (st.totalBytes % kPageSize != 0) {
        return false;
    }
    st.totalPages = static_cast<uint32_t>(st.totalBytes / kPageSize);
    st.baseline.resize(st.totalBytes);
    st.reconstructed.resize(st.totalBytes);
    st.delta.reserve(4u * 1024u * 1024u);
    st.dirtyPages.reserve(4096);

    // Keyframe: copy the full authoritative state and seed the reconstructed copy from it.
    const auto start = Clock::now();
    for (const Region& r : st.regions) {
        std::memcpy(st.baseline.data() + r.logicalOffset, r.guest, r.size);
    }
    std::memcpy(st.reconstructed.data(), st.baseline.data(), st.totalBytes);
    const auto keyframeMs = std::chrono::duration<double, std::milli>(Clock::now() - start).count();
    const uint64_t digest = XXH3_64bits(st.baseline.data(), st.baseline.size());
    if (!cfg.keyframeFile.empty()) {
        bool wrote = false;
        {
            std::ofstream keyframe(cfg.keyframeFile, std::ios::binary | std::ios::trunc);
            if (keyframe) {
                keyframe.write(reinterpret_cast<const char*>(st.baseline.data()),
                               static_cast<std::streamsize>(st.baseline.size()));
                keyframe.close();
                wrote = keyframe.good();
            }
        }
        RT_LOGF(RT_TAG_RUNTIME, "hasr-poc: keyframe %s %s (%zu bytes)\n",
                cfg.keyframeFile.string().c_str(), wrote ? "written" : "WRITE FAILED", st.baseline.size());
    }
    if (cfg.udpEnabled) {
        if (st.udpSender.Open(0)) {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-poc: udp sender -> %s (local port %u)\n",
                    Netplay::ToString(cfg.udpDestination).c_str(), st.udpSender.LocalPort());
        } else {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-poc: udp sender open failed\n");
        }
        if (const char* delay = std::getenv("NSMBW_HASR_UDP_DELAY_MS"); delay != nullptr && *delay != '\0') {
            const auto ms = static_cast<unsigned>(std::strtoul(delay, nullptr, 10));
            if (ms != 0) {
                RT_LOGF(RT_TAG_RUNTIME, "hasr-poc: waiting %u ms for receiver\n", ms);
                std::this_thread::sleep_for(std::chrono::milliseconds(ms));
            }
        }
    }

    if (!cfg.reportPath.empty()) {
        std::error_code ec;
        std::filesystem::create_directories(cfg.reportPath.parent_path(), ec);
        st.report.open(cfg.reportPath, std::ios::out | std::ios::trunc);
        if (st.report) {
            st.reportOpened = true;
            st.report << "retrace,scene,changed_pages,delta_bytes,capture_us,apply_us,verify_us,match\n";
            st.report.flush();
        }
    }
    if (!cfg.dumpDir.empty()) {
        std::error_code ec;
        std::filesystem::create_directories(cfg.dumpDir, ec);
    }
    st.initialized = true;
    st.startedAt = Clock::now();
    RT_LOGF(RT_TAG_RUNTIME,
            "hasr-poc: init regions=%zu total=%zu MiB pages=%u keyframe=%.2f ms digest=%016llx report=%s\n",
            st.regions.size(), st.totalBytes / (1024u * 1024u), st.totalPages, keyframeMs,
            static_cast<unsigned long long>(digest), cfg.reportPath.empty() ? "(none)" : cfg.reportPath.c_str());
    return true;
}

void WriteDump(State& st, const Settings& cfg, uint32_t retrace, uint32_t changedPages) {
    if (cfg.dumpDir.empty() || st.dumpsWritten >= cfg.dumpCount) {
        return;
    }
    // One file per sampled frame with changed page data only (page ids are negligible to ratio).
    std::error_code ec;
    std::filesystem::create_directories(cfg.dumpDir, ec);
    char name[64];
    std::snprintf(name, sizeof(name), "delta_%u.bin", retrace);
    std::ofstream out(cfg.dumpDir / name, std::ios::binary | std::ios::trunc);
    if (!out) {
        return;
    }
    const uint8_t* p = st.delta.data();
    const size_t entries = changedPages;
    for (size_t i = 0; i < entries; ++i) {
        out.write(reinterpret_cast<const char*>(p + 4u), static_cast<std::streamsize>(kPageSize));
        p += 4u + kPageSize;
    }
    ++st.dumpsWritten;
}

uint64_t VerifyFull(const State& st) {
    uint64_t mismatchedPages = 0;
    size_t offset = 0;
    for (const Region& r : st.regions) {
        const uint8_t* shadow = st.reconstructed.data() + r.logicalOffset;
        const size_t pages = r.size / kPageSize;
        for (size_t p = 0; p < pages; ++p) {
            if (std::memcmp(shadow + p * kPageSize, r.guest + p * kPageSize, kPageSize) != 0) {
                ++mismatchedPages;
            }
        }
        offset += r.size;
    }
    return mismatchedPages;
}

void Finish(State& st, const Settings& cfg) {
    const double seconds = std::chrono::duration<double>(Clock::now() - st.startedAt).count();
    const double avgPages = st.samples != 0 ? static_cast<double>(st.totalChangedPages) / st.samples : 0.0;
    const double avgBytes = st.samples != 0 ? static_cast<double>(st.totalDeltaBytes) / st.samples : 0.0;
    const double avgCaptureMs = st.samples != 0 ? (static_cast<double>(st.totalCaptureUs) / st.samples) / 1000.0 : 0.0;
    const double avgApplyMs = st.samples != 0 ? (static_cast<double>(st.totalApplyUs) / st.samples) / 1000.0 : 0.0;
    const double avgVerifyMs = st.samples != 0 ? (static_cast<double>(st.totalVerifyUs) / st.samples) / 1000.0 : 0.0;
    RT_LOGF(RT_TAG_RUNTIME,
            "hasr-poc: summary samples=%llu wall=%.1fs avg_changed_pages=%.1f (%.1f KiB) max_pages=%llu "
            "avg_delta=%.1f KiB/frame (%.2f MiB/s at 59.94 Hz) max_delta=%.1f KiB "
            "avg_capture=%.2f ms avg_apply=%.2f ms avg_verify=%.2f ms mismatches=%llu dumps=%llu\n",
            static_cast<unsigned long long>(st.samples), seconds, avgPages, avgPages * kPageSize / 1024.0,
            static_cast<unsigned long long>(st.maxChangedPages), avgBytes / 1024.0,
            avgBytes * 59.94 / (1024.0 * 1024.0), st.maxDeltaBytes / 1024.0, avgCaptureMs, avgApplyMs,
            avgVerifyMs, static_cast<unsigned long long>(st.verifyMismatches),
            static_cast<unsigned long long>(st.dumpsWritten));
    if (!cfg.keyframeFile.empty()) {
        const uint32_t finalCrc = Crc32(st.baseline.data(), st.baseline.size());
        std::ofstream crcOut(cfg.keyframeFile.string() + ".final_crc32", std::ios::out | std::ios::trunc);
        char hex[16];
        std::snprintf(hex, sizeof(hex), "%08x", finalCrc);
        crcOut << hex << "\n";
        RT_LOGF(RT_TAG_RUNTIME, "hasr-poc: final baseline crc32=%s\n", hex);
    }
    if (cfg.udpEnabled) {
        RT_LOGF(RT_TAG_RUNTIME,
                "hasr-poc: udp packets=%llu payload=%.1f MiB max_packets_per_frame=%llu\n",
                static_cast<unsigned long long>(st.udpPackets), st.udpBytes / (1024.0 * 1024.0),
                static_cast<unsigned long long>(st.udpMaxPacketsPerFrame));
    }
    if (st.reportOpened) {
        st.report.flush();
    }
    (void)cfg;
}

} // namespace

void OnRetrace(uint32_t retrace) {
    const Settings& cfg = GetSettings();
    if (!cfg.enabled) {
        return;
    }
    State& st = GetState();
    if (st.stopped) {
        return;
    }
    if (!st.initialized && retrace < cfg.startRetrace) {
        return;
    }
    if (!st.initialized) {
        if (!Initialize(st)) {
            st.stopped = true;
            return;
        }
        st.firstRetrace = retrace;
    }
    if (retrace % cfg.every != 0) {
        return;
    }
    if (cfg.maxFrames != 0 && st.samples >= cfg.maxFrames) {
        st.stopped = true;
        st.lastRetrace = retrace;
        Finish(st, cfg);
        return;
    }

    // Match DetHash: let the AX mix worker finish writing guest memory before reading it.
    AxDspHle::JoinMixWorker();

    const auto captureStart = Clock::now();
    st.dirtyPages.clear();
    st.delta.clear();
    for (const Region& r : st.regions) {
        const size_t pages = r.size / kPageSize;
        for (size_t p = 0; p < pages; ++p) {
            const size_t logical = r.logicalOffset + p * kPageSize;
            const uint8_t* guestPage = r.guest + p * kPageSize;
            if (std::memcmp(st.baseline.data() + logical, guestPage, kPageSize) == 0) {
                continue;
            }
            const uint32_t pageId = static_cast<uint32_t>(logical / kPageSize);
            st.dirtyPages.push_back(pageId);
            std::memcpy(st.baseline.data() + logical, guestPage, kPageSize);
            const size_t oldSize = st.delta.size();
            st.delta.resize(oldSize + 4u + kPageSize);
            std::memcpy(st.delta.data() + oldSize, &pageId, 4u);
            std::memcpy(st.delta.data() + oldSize + 4u, guestPage, kPageSize);
        }
    }
    const auto captureEnd = Clock::now();

    if (cfg.udpEnabled) {
        SendDeltaUdp(st, cfg, retrace, st.delta);
    }

    // Receiver side: apply the serialized delta to the reconstructed memory.
    const auto applyStart = Clock::now();
    const uint32_t changed = static_cast<uint32_t>(st.dirtyPages.size());
    {
        const uint8_t* p = st.delta.data();
        for (uint32_t id : st.dirtyPages) {
            (void)id;
            const size_t offset = static_cast<size_t>(*reinterpret_cast<const uint32_t*>(p)) * kPageSize;
            std::memcpy(st.reconstructed.data() + offset, p + 4u, kPageSize);
            p += 4u + kPageSize;
        }
    }
    const auto applyEnd = Clock::now();

    bool fullVerify = false;
    uint64_t mismatchedPages = 0;
    const auto verifyStart = Clock::now();
    if (st.samples % cfg.verifyEvery == 0) {
        fullVerify = true;
        mismatchedPages = VerifyFull(st);
        if (mismatchedPages != 0) {
            st.verifyMismatches += mismatchedPages;
        }
    }
    const auto verifyEnd = Clock::now();

    const uint64_t captureUs = static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::microseconds>(captureEnd - captureStart).count());
    const uint64_t applyUs = static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::microseconds>(applyEnd - applyStart).count());
    const uint64_t verifyUs = static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::microseconds>(verifyEnd - verifyStart).count());

    st.samples++;
    st.totalChangedPages += changed;
    st.maxChangedPages = std::max<uint64_t>(st.maxChangedPages, changed);
    st.totalDeltaBytes += st.delta.size();
    st.maxDeltaBytes = std::max<uint64_t>(st.maxDeltaBytes, st.delta.size());
    st.totalCaptureUs += captureUs;
    st.maxCaptureUs = std::max(st.maxCaptureUs, captureUs);
    st.totalApplyUs += applyUs;
    st.totalVerifyUs += verifyUs;
    st.lastRetrace = retrace;

    if (st.reportOpened) {
        st.report << retrace << ',' << SceneNow() << ',' << changed << ',' << st.delta.size() << ','
                  << captureUs << ',' << applyUs << ',' << verifyUs << ','
                  << (fullVerify ? (mismatchedPages == 0 ? 1 : 0) : -1) << '\n';
        st.report.flush();
    }
    if (cfg.dumpEvery != 0 && st.samples % cfg.dumpEvery == 0) {
        WriteDump(st, cfg, retrace, changed);
    }
    if (st.samples % 60 == 0) {
        RT_LOGF(RT_TAG_RUNTIME,
                "hasr-poc: frame %u scene=%03X changed_pages=%u delta=%.1f KiB capture=%.2f ms apply=%.2f ms%s\n",
                retrace, SceneNow(), changed, st.delta.size() / 1024.420, captureUs / 1000.0, applyUs / 1000.0,
                fullVerify ? (mismatchedPages == 0 ? " verify=OK" : " verify=MISMATCH") : "");
    }
    if (cfg.maxFrames != 0 && st.samples >= cfg.maxFrames) {
        st.stopped = true;
        Finish(st, cfg);
    }
}

} // namespace HasrPoc
