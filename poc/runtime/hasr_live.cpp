// Host-authoritative state replication (live mode, experimental).
//
// Enabled from the host's [netplay] host_authoritative setting or NSMBW_HASR_LIVE=1. The host
// listens on TCP <local UDP port>; clients connect and receive a zstd-compressed 152 MiB keyframe
// (MEM1 + MEM2) followed by zstd-compressed page deltas + authoritative input frames, one per VI
// retrace. Clients apply state/input at each retrace and mirror the host; clients can request a
// full keyframe resync when a digest mismatches. Host input scheduling falls back to the latest
// received input for a slot instead of blocking on a slow client.
#include "hasr_live.h"

#include "det_clock.h"
#include "frame_input.h"
#include "hle/audio/ax_dsp.h"
#include "memory.h"
#include "netplay/net_socket.h"
#include "netplay_session.h"
#include "runtime_log.h"

#include <xxhash.h>
#include <zstd.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <map>
#include <memory>
#include <mutex>
#include <thread>
#include <type_traits>
#include <vector>

#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#else
#include <arpa/inet.h>
#include <cerrno>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
#include <unistd.h>
#endif

namespace HasrLive {
namespace {

using Clock = std::chrono::steady_clock;

constexpr size_t kPageSize = 4096;
constexpr size_t kMem1Size = 24u * 1024u * 1024u;
constexpr size_t kMem2Size = 128u * 1024u * 1024u;
constexpr size_t kTotalBytes = kMem1Size + kMem2Size;
constexpr uint32_t kMem1Pages = static_cast<uint32_t>(kMem1Size / kPageSize);
constexpr uint32_t kTotalPages = static_cast<uint32_t>(kTotalBytes / kPageSize);
constexpr uint32_t kMagic = 0x48534152u;  // "HASR"
constexpr uint8_t kVersion = 1;
constexpr uint8_t kTypeKeyframe = 1;
constexpr uint8_t kTypeDelta = 2;
constexpr size_t kHeaderSize = 32;
constexpr uint16_t kFlagDigest = 1;

#if defined(_WIN32)
using NativeSocket = SOCKET;
constexpr NativeSocket kInvalid = INVALID_SOCKET;
void CloseNative(NativeSocket s) { if (s != kInvalid) closesocket(s); }
bool EnsureSockets() {
    static const bool ok = [] {
        WSADATA data{};
        return WSAStartup(MAKEWORD(2, 2), &data) == 0;
    }();
    return ok;
}
void ConfigureSocket(NativeSocket s) {
    int one = 1;
    setsockopt(s, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char*>(&one), sizeof(one));
    int buffer = 4 * 1024 * 1024;
    setsockopt(s, SOL_SOCKET, SO_SNDBUF, reinterpret_cast<const char*>(&buffer), sizeof(buffer));
    setsockopt(s, SOL_SOCKET, SO_RCVBUF, reinterpret_cast<const char*>(&buffer), sizeof(buffer));
    DWORD timeout = 30000;
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char*>(&timeout), sizeof(timeout));
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, reinterpret_cast<const char*>(&timeout), sizeof(timeout));
}
#else
using NativeSocket = int;
constexpr NativeSocket kInvalid = -1;
void CloseNative(NativeSocket s) { if (s != kInvalid) ::close(s); }
bool EnsureSockets() { return true; }
void ConfigureSocket(NativeSocket s) {
    int one = 1;
    setsockopt(s, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    int buffer = 4 * 1024 * 1024;
    setsockopt(s, SOL_SOCKET, SO_SNDBUF, &buffer, sizeof(buffer));
    setsockopt(s, SOL_SOCKET, SO_RCVBUF, &buffer, sizeof(buffer));
#if !defined(_WIN32)
    timeval timeout{};
    timeout.tv_sec = 30;
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
#endif
#if defined(__APPLE__)
    setsockopt(s, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
#endif
}
#endif

bool SendAll(NativeSocket s, const void* data, size_t size) {
    const auto* p = static_cast<const uint8_t*>(data);
    while (size != 0) {
#if defined(_WIN32)
        const int n = ::send(s, reinterpret_cast<const char*>(p), static_cast<int>(size), 0);
#elif defined(MSG_NOSIGNAL)
        const ssize_t n = ::send(s, p, size, MSG_NOSIGNAL);
#else
        const ssize_t n = ::send(s, p, size, 0);
#endif
        if (n <= 0) {
            return false;
        }
        p += n;
        size -= static_cast<size_t>(n);
    }
    return true;
}

bool RecvAll(NativeSocket s, void* data, size_t size) {
    auto* p = static_cast<uint8_t*>(data);
    while (size != 0) {
        const auto n = ::recv(s, reinterpret_cast<char*>(p), static_cast<int>(size), 0);
        if (n <= 0) {
            return false;
        }
        p += n;
        size -= static_cast<size_t>(n);
    }
    return true;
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

void PutU16(uint8_t* p, uint16_t v) { std::memcpy(p, &v, 2); }
void PutU32(uint8_t* p, uint32_t v) { std::memcpy(p, &v, 4); }
void PutU64(uint8_t* p, uint64_t v) { std::memcpy(p, &v, 8); }
uint16_t GetU16(const uint8_t* p) { uint16_t v; std::memcpy(&v, p, 2); return v; }
uint32_t GetU32(const uint8_t* p) { uint32_t v; std::memcpy(&v, p, 4); return v; }
uint64_t GetU64(const uint8_t* p) { uint64_t v; std::memcpy(&v, p, 8); return v; }

struct Settings {
    bool enabled = false;
    uint32_t verifyEvery = 60;
    int zstdLevel = 1;
};

const Settings& GetSettings() {
    static const Settings s = [] {
        Settings out;
        if (const char* every = std::getenv("NSMBW_HASR_VERIFY_EVERY"); every != nullptr && *every != '\0') {
            out.verifyEvery = std::max(1u, static_cast<uint32_t>(std::strtoul(every, nullptr, 10)));
        }
        if (const char* level = std::getenv("NSMBW_HASR_ZSTD_LEVEL"); level != nullptr && *level != '\0') {
            out.zstdLevel = std::clamp(static_cast<int>(std::strtol(level, nullptr, 10)), 1, 19);
        }
        return out;
    }();
    return s;
}

struct ClientLink {
    NativeSocket fd = kInvalid;
    std::mutex mutex;
    std::condition_variable cv;
    std::deque<std::shared_ptr<const std::vector<uint8_t>>> queue;
    bool stop = false;
    bool failed = false;
    std::atomic_bool ready{false};
    std::atomic_bool controlStarted{false};
    std::atomic_bool resyncRequested{false};
};

struct Shared {
    bool configured = false;
    bool enabled = false;
    bool isHost = false;
    uint8_t playerCount = 2;
    uint32_t hostIp = 0;
    uint16_t hostPort = 0;
    uint16_t localUdpPort = 0;

    std::atomic_bool stop{false};

    // Host side.
    NativeSocket listenSocket = kInvalid;
    std::mutex clientsMutex;
    std::vector<std::shared_ptr<ClientLink>> clients;
    bool hostStarted = false;
    uint32_t hostFirstRetrace = 0;
    std::vector<uint8_t> baseline;
    std::vector<uint8_t> deltaRaw;
    uint64_t hostFrames = 0;
    uint64_t hostTotalRaw = 0;
    uint64_t hostTotalCompressed = 0;
    uint64_t hostMaxRaw = 0;
    uint64_t hostMaxCompressed = 0;
    uint64_t hostDigestMismatches = 0;
    uint64_t hostLastKeyframeCompressed = 0;
    uint64_t hostResyncKeyframes = 0;
    size_t lastCompressedSize = 0;
    uint32_t lastChangedPages = 0;

    // Client side.
    NativeSocket clientSocket = kInvalid;
    std::atomic_bool connected{false};
    bool clientStarted = false;
    uint32_t clientFirstRetrace = 0;
    std::mutex queueMutex;
    std::condition_variable queueCv;
    bool haveKeyframe = false;
    bool initialKeyframeReceived = false;
    std::vector<uint8_t> keyframe;
    uint64_t keyframeDigest = 0;
    struct FramePacket {
        uint32_t rawSize = 0;
        uint32_t compressedSize = 0;
        uint64_t digest = 0;
        bool hasDigest = false;
        std::vector<uint8_t> raw;
    };
    std::map<uint32_t, FramePacket> frames;
    std::map<uint32_t, FramePacket> resyncKeyframes;
    std::atomic_bool connectionLost{false};
    bool catchup = false;
    bool resyncPending = false;
    uint64_t clientFrames = 0;
    uint64_t clientTotalRaw = 0;
    uint64_t clientTotalCompressed = 0;
    uint64_t clientDigestMatches = 0;
    uint64_t clientDigestMismatches = 0;
    uint64_t clientMaxQueued = 0;
    uint64_t clientResyncRequests = 0;
    uint64_t clientResyncApplied = 0;
    uint64_t clientResyncVerified = 0;
};

Shared& State() {
    static Shared s;
    return s;
}

uint8_t* Mem1Ptr() { return Memory::GetPointer(0x80000000u, kMem1Size); }
uint8_t* Mem2Ptr() { return Memory::GetPointer(0x90000000u, kMem2Size); }

uint64_t HashMemory(const uint8_t* mem1, const uint8_t* mem2) {
    XXH3_state_t* state = XXH3_createState();
    XXH3_64bits_reset(state);
    XXH3_64bits_update(state, mem1, kMem1Size);
    XXH3_64bits_update(state, mem2, kMem2Size);
    const uint64_t digest = XXH3_64bits_digest(state);
    XXH3_freeState(state);
    return digest;
}

struct WireRemote {
    uint8_t connected = 0;
    uint8_t kind = 0;
    uint8_t hasNunchuk = 0;
    uint8_t hasClassic = 0;
    uint32_t hold = 0;
    float acc[3] = {};
    float stick[2] = {};
    float nunchukAcc[3] = {};
    uint32_t clHold = 0;
    float clLStick[2] = {};
    float clRStick[2] = {};
    int16_t clLStickRaw[2] = {};
    int16_t clRStickRaw[2] = {};
    uint8_t clTriggerL = 0;
    uint8_t clTriggerR = 0;
    uint16_t reserved = 0;
};
struct WireInputFrame {
    WireRemote remotes[4]{};
};
static_assert(std::is_trivially_copyable<WireInputFrame>::value, "wire input frame must be plain data");

WireInputFrame PackCurrentInput() {
    WireInputFrame out{};
    const FrameInput::Frame& frame = FrameInput::Current();
    for (size_t i = 0; i < 4 && i < frame.size(); ++i) {
        const FrameInput::Remote& src = frame[i];
        WireRemote& dst = out.remotes[i];
        dst.connected = src.connected ? 1 : 0;
        dst.kind = static_cast<uint8_t>(src.kind);
        dst.hasNunchuk = src.sample.hasNunchuk ? 1 : 0;
        dst.hasClassic = src.sample.hasClassic ? 1 : 0;
        dst.hold = src.sample.hold;
        std::memcpy(dst.acc, src.sample.acc, sizeof(dst.acc));
        std::memcpy(dst.stick, src.sample.stick, sizeof(dst.stick));
        std::memcpy(dst.nunchukAcc, src.sample.nunchukAcc, sizeof(dst.nunchukAcc));
        dst.clHold = src.sample.clHold;
        std::memcpy(dst.clLStick, src.sample.clLStick, sizeof(dst.clLStick));
        std::memcpy(dst.clRStick, src.sample.clRStick, sizeof(dst.clRStick));
        std::memcpy(dst.clLStickRaw, src.sample.clLStickRaw, sizeof(dst.clLStickRaw));
        std::memcpy(dst.clRStickRaw, src.sample.clRStickRaw, sizeof(dst.clRStickRaw));
        dst.clTriggerL = src.sample.clTriggerL;
        dst.clTriggerR = src.sample.clTriggerR;
    }
    return out;
}

void UnpackAndApplyInput(const WireInputFrame& in) {
    FrameInput::Frame frame{};
    for (size_t i = 0; i < 4; ++i) {
        FrameInput::Remote& dst = frame[i];
        const WireRemote& src = in.remotes[i];
        dst.connected = src.connected != 0;
        dst.kind = static_cast<WiiRemoteInput::Kind>(src.kind);
        dst.sample.hasNunchuk = src.hasNunchuk != 0;
        dst.sample.hasClassic = src.hasClassic != 0;
        dst.sample.hold = src.hold;
        std::memcpy(dst.sample.acc, src.acc, sizeof(dst.sample.acc));
        std::memcpy(dst.sample.stick, src.stick, sizeof(dst.sample.stick));
        std::memcpy(dst.sample.nunchukAcc, src.nunchukAcc, sizeof(dst.sample.nunchukAcc));
        dst.sample.clHold = src.clHold;
        std::memcpy(dst.sample.clLStick, src.clLStick, sizeof(dst.sample.clLStick));
        std::memcpy(dst.sample.clRStick, src.clRStick, sizeof(dst.sample.clRStick));
        std::memcpy(dst.sample.clLStickRaw, src.clLStickRaw, sizeof(dst.sample.clLStickRaw));
        std::memcpy(dst.sample.clRStickRaw, src.clRStickRaw, sizeof(dst.sample.clRStickRaw));
        dst.sample.clTriggerL = src.clTriggerL;
        dst.sample.clTriggerR = src.clTriggerR;
    }
    FrameInput::Replace(frame);
}

bool Compress(const std::vector<uint8_t>& raw, std::vector<uint8_t>& compressed, int level, double& ms) {
    const auto start = Clock::now();
    const size_t bound = ZSTD_compressBound(raw.size());
    compressed.resize(bound);
    const size_t result = ZSTD_compress(compressed.data(), compressed.size(), raw.data(), raw.size(), level);
    if (ZSTD_isError(result)) {
        compressed.clear();
        return false;
    }
    compressed.resize(result);
    ms = std::chrono::duration<double, std::milli>(Clock::now() - start).count();
    return true;
}

bool Decompress(const uint8_t* compressed, size_t compressedSize, uint32_t rawSize, std::vector<uint8_t>& raw) {
    if (rawSize == 0) {
        raw.clear();
        return true;
    }
    if (rawSize > kTotalBytes || compressedSize > ZSTD_compressBound(kTotalBytes)) {
        return false;
    }
    raw.resize(rawSize);
    const size_t result = ZSTD_decompress(raw.data(), raw.size(), compressed, compressedSize);
    if (ZSTD_isError(result) || result != rawSize) {
        raw.clear();
        return false;
    }
    return true;
}

std::shared_ptr<std::vector<uint8_t>> BuildPacket(uint8_t type, uint32_t frame, const std::vector<uint8_t>& raw,
                                                  uint32_t flags, uint64_t digest, int level, double& compressMs,
                                                  size_t& compressedSize) {
    std::vector<uint8_t> compressed;
    if (!Compress(raw, compressed, level, compressMs)) {
        RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host compress failed frame=%u type=%u\n", frame, type);
        compressedSize = 0;
        return nullptr;
    }
    compressedSize = compressed.size();
    uint8_t header[kHeaderSize] = {};
    PutU32(header + 0, kMagic);
    header[4] = kVersion;
    header[5] = type;
    PutU16(header + 6, static_cast<uint16_t>(flags));
    PutU32(header + 8, frame);
    PutU32(header + 12, static_cast<uint32_t>(raw.size()));
    PutU32(header + 16, static_cast<uint32_t>(compressed.size()));
    PutU32(header + 20, Crc32(compressed.data(), compressed.size()));
    PutU64(header + 24, digest);
    auto packet = std::make_shared<std::vector<uint8_t>>(kHeaderSize + compressed.size());
    std::memcpy(packet->data(), header, kHeaderSize);
    if (!compressed.empty()) {
        std::memcpy(packet->data() + kHeaderSize, compressed.data(), compressed.size());
    }
    return packet;
}

// Returns true when queued; false when the link is failed/stopped or fell too far behind.
bool EnqueueToLink(std::shared_ptr<ClientLink> link, const std::shared_ptr<const std::vector<uint8_t>>& packet) {
    std::lock_guard<std::mutex> linkLock(link->mutex);
    if (link->failed || link->stop) {
        return false;
    }
    if (link->queue.size() >= 600) {
        // A client that has fallen ~10 s behind must not back-pressure the host.
        link->failed = true;
        link->stop = true;
        link->cv.notify_all();
        return false;
    }
    link->queue.push_back(packet);
    link->cv.notify_one();
    return true;
}

void SendPacketToClients(uint8_t type, uint32_t frame, const std::vector<uint8_t>& raw,
                         uint32_t flags, uint64_t digest, int level, double& compressMs, double& sendMs) {
    Shared& st = State();
    size_t compressedSize = 0;
    auto packet = BuildPacket(type, frame, raw, flags, digest, level, compressMs, compressedSize);
    if (!packet) {
        return;
    }
    const auto sendStart = Clock::now();
    size_t dropped = 0;
    size_t delivered = 0;
    {
        std::lock_guard<std::mutex> lock(st.clientsMutex);
        for (auto it = st.clients.begin(); it != st.clients.end();) {
            if (EnqueueToLink(*it, packet)) {
                ++delivered;
                ++it;
            } else {
                ++dropped;
                it = st.clients.erase(it);
            }
        }
    }
    sendMs = std::chrono::duration<double, std::milli>(Clock::now() - sendStart).count();
    if (type == kTypeKeyframe) {
        st.hostLastKeyframeCompressed = compressedSize;
    }
    st.lastCompressedSize = compressedSize;
    st.hostTotalRaw += raw.size();
    st.hostTotalCompressed += compressedSize;
    st.hostMaxRaw = std::max<uint64_t>(st.hostMaxRaw, raw.size());
    st.hostMaxCompressed = std::max<uint64_t>(st.hostMaxCompressed, compressedSize);
    if (dropped != 0) {
        RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host dropped %zu slow state client(s) (delivered=%zu)\n", dropped, delivered);
    }
}

bool AnyResyncRequested() {
    Shared& st = State();
    std::lock_guard<std::mutex> lock(st.clientsMutex);
    for (const auto& link : st.clients) {
        if (link->resyncRequested.load(std::memory_order_acquire)) {
            return true;
        }
    }
    return false;
}

void SendResyncKeyframes(uint32_t retrace, uint64_t digest) {
    Shared& st = State();
    double compressMs = 0;
    size_t compressedSize = 0;
    auto packet = BuildPacket(kTypeKeyframe, retrace, st.baseline, kFlagDigest, digest, 3, compressMs, compressedSize);
    if (!packet) {
        return;
    }
    size_t delivered = 0;
    {
        std::lock_guard<std::mutex> lock(st.clientsMutex);
        for (auto it = st.clients.begin(); it != st.clients.end();) {
            auto link = *it;
            if (!link->resyncRequested.exchange(false, std::memory_order_acq_rel)) {
                ++it;
                continue;
            }
            if (EnqueueToLink(link, packet)) {
                ++delivered;
                ++it;
            } else {
                it = st.clients.erase(it);
            }
        }
    }
    st.hostResyncKeyframes += delivered;
    st.hostLastKeyframeCompressed = compressedSize;
    RT_LOGF(RT_TAG_RUNTIME,
            "hasr-live: host resync keyframe frame=%u clients=%zu raw=%.1fMiB zstd=%.1fMiB compress=%.2fms\n",
            retrace, delivered, st.baseline.size() / (1024.0 * 1024.0),
            compressedSize / (1024.0 * 1024.0), compressMs);
}

void ClientSendLoop(std::shared_ptr<ClientLink> link) {
    for (;;) {
        std::shared_ptr<const std::vector<uint8_t>> packet;
        {
            std::unique_lock<std::mutex> lock(link->mutex);
            link->cv.wait(lock, [&] { return link->stop || !link->queue.empty(); });
            if (link->stop) {
                break;
            }
            packet = link->queue.front();
            link->queue.pop_front();
        }
        if (!SendAll(link->fd, packet->data(), packet->size())) {
            break;
        }
    }
    {
        std::lock_guard<std::mutex> lock(link->mutex);
        link->failed = true;
        link->stop = true;
    }
    if (link->fd != kInvalid) {
        CloseNative(link->fd);
        link->fd = kInvalid;
    }
}

int RecvOneControlByte(NativeSocket fd, char& out) {
#if defined(_WIN32)
    const int n = ::recv(fd, &out, 1, 0);
    if (n == 1) return 1;
    if (n == 0) return -1;
    const int err = WSAGetLastError();
    if (err == WSAETIMEDOUT || err == WSAEWOULDBLOCK || err == WSAEINTR) return 0;
    return -1;
#else
    const ssize_t n = ::recv(fd, &out, 1, 0);
    if (n == 1) return 1;
    if (n == 0) return -1;
    if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) return 0;
    return -1;
#endif
}

void ClientControlLoop(std::shared_ptr<ClientLink> link) {
    while (true) {
        {
            std::lock_guard<std::mutex> lock(link->mutex);
            if (link->stop) {
                break;
            }
        }
        char byte = 0;
        const int result = RecvOneControlByte(link->fd, byte);
        if (result == 0) {
            continue;  // 30 s recv timeout: control channel is idle
        }
        if (result < 0) {
            std::lock_guard<std::mutex> lock(link->mutex);
            if (!link->stop) {
                link->failed = true;
                link->stop = true;
                link->cv.notify_all();
                RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host state control channel closed\n");
            }
            break;
        }
        if (byte == 'Q') {
            link->resyncRequested.store(true, std::memory_order_release);
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host got keyframe resync request\n");
        }
    }
}

void HostAcceptLoop() {
    Shared& st = State();
    while (!st.stop.load(std::memory_order_relaxed)) {
        NativeSocket s = accept(st.listenSocket, nullptr, nullptr);
        if (s == kInvalid) {
#if defined(_WIN32)
            Sleep(50);
#else
            std::this_thread::sleep_for(std::chrono::milliseconds(50));
#endif
            continue;
        }
        ConfigureSocket(s);
        auto link = std::make_shared<ClientLink>();
        link->fd = s;
        {
            std::lock_guard<std::mutex> lock(st.clientsMutex);
            if (st.hostStarted) {
                RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host refusing late state client (not supported yet)\n");
                CloseNative(s);
                continue;
            }
            st.clients.push_back(link);
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host accepted state client (%zu/%u)\n",
                    st.clients.size(), static_cast<unsigned>(st.playerCount) - 1);
        }
        std::thread(ClientSendLoop, link).detach();
    }
}

void HostCaptureBaseline() {
    Shared& st = State();
    st.baseline.resize(kTotalBytes);
    std::memcpy(st.baseline.data(), Mem1Ptr(), kMem1Size);
    std::memcpy(st.baseline.data() + kMem1Size, Mem2Ptr(), kMem2Size);
}

void HostBeginInputPayload() {
    Shared& st = State();
    st.deltaRaw.clear();
    const WireInputFrame input = PackCurrentInput();
    const size_t oldSize = st.deltaRaw.size();
    st.deltaRaw.resize(oldSize + 4u + sizeof(input));
    const uint32_t inputSize = static_cast<uint32_t>(sizeof(input));
    std::memcpy(st.deltaRaw.data() + oldSize, &inputSize, 4);
    std::memcpy(st.deltaRaw.data() + oldSize + 4u, &input, sizeof(input));
}

void HostSendDelta(uint32_t retrace, bool includeDigest) {
    Shared& st = State();
    const uint8_t* mem1 = Mem1Ptr();
    const uint8_t* mem2 = Mem2Ptr();
    HostBeginInputPayload();
    uint32_t changed = 0;
    for (uint32_t p = 0; p < kTotalPages; ++p) {
        const uint8_t* guestPage = p < kMem1Pages ? mem1 + p * kPageSize
                                                  : mem2 + (p - kMem1Pages) * kPageSize;
        const size_t offset = static_cast<size_t>(p) * kPageSize;
        uint8_t* basePage = st.baseline.data() + offset;
        if (std::memcmp(basePage, guestPage, kPageSize) == 0) {
            continue;
        }
        std::memcpy(basePage, guestPage, kPageSize);
        const size_t oldSize = st.deltaRaw.size();
        st.deltaRaw.resize(oldSize + 4u + kPageSize);
        std::memcpy(st.deltaRaw.data() + oldSize, &p, 4);
        std::memcpy(st.deltaRaw.data() + oldSize + 4u, guestPage, kPageSize);
        ++changed;
    }
    const uint64_t digest = includeDigest ? XXH3_64bits(st.baseline.data(), st.baseline.size()) : 0;
    if (AnyResyncRequested()) {
        const uint64_t resyncDigest = XXH3_64bits(st.baseline.data(), st.baseline.size());
        SendResyncKeyframes(retrace, resyncDigest);
    }
    double compressMs = 0, sendMs = 0;
    st.lastChangedPages = changed;
    SendPacketToClients(kTypeDelta, retrace, st.deltaRaw, includeDigest ? kFlagDigest : 0, digest,
                        GetSettings().zstdLevel, compressMs, sendMs);
    ++st.hostFrames;
    if (st.hostFrames <= 3 || st.hostFrames % 120 == 0) {
        size_t clientCount = 0;
        {
            std::lock_guard<std::mutex> lock(st.clientsMutex);
            clientCount = st.clients.size();
        }
        RT_LOGF(RT_TAG_RUNTIME,
                "hasr-live: host frame=%u changed=%u raw=%.1fKiB zstd=%.1fKiB compress=%.2fms "
                "send=%.2fms digest=%s clients=%zu\n",
                retrace, changed, st.deltaRaw.size() / 1024.0, st.lastCompressedSize / 1024.0,
                compressMs, sendMs, includeDigest ? "sent" : "-", clientCount);
    }
}

void HostStartAndSend() {
    Shared& st = State();
    // Wait until the expected state-replication clients connected (or 30 s).
    const auto deadline = Clock::now() + std::chrono::seconds(30);
    while (true) {
        {
            std::lock_guard<std::mutex> lock(st.clientsMutex);
            if (st.clients.size() >= static_cast<size_t>(st.playerCount - 1)) {
                break;
            }
        }
        if (Clock::now() > deadline) {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host timed out waiting for state clients\n");
            break;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
    AxDspHle::JoinMixWorker();
    const auto start = Clock::now();
    HostCaptureBaseline();
    const double captureMs = std::chrono::duration<double, std::milli>(Clock::now() - start).count();
    const uint64_t digest = XXH3_64bits(st.baseline.data(), st.baseline.size());
    double compressMs = 0, sendMs = 0;
    SendPacketToClients(kTypeKeyframe, st.hostFirstRetrace, st.baseline, kFlagDigest, digest,
                        3, compressMs, sendMs);
    RT_LOGF(RT_TAG_RUNTIME,
            "hasr-live: host keyframe frame=%u bytes=%zu digest=%016llx capture=%.2fms zstd=%.2fms "
            "send=%.2fms compressed=%llu\n",
            st.hostFirstRetrace, st.baseline.size(), static_cast<unsigned long long>(digest), captureMs,
            compressMs, sendMs, static_cast<unsigned long long>(st.hostLastKeyframeCompressed));
    // Gate the authoritative timeline on every client having applied and verified the keyframe, so
    // a slow device cannot accumulate a large delta backlog during boot. Clients send one 'R' byte.
    const auto readyDeadline = Clock::now() + std::chrono::seconds(30);
    for (;;) {
        std::vector<std::shared_ptr<ClientLink>> snapshot;
        {
            std::lock_guard<std::mutex> lock(st.clientsMutex);
            snapshot = st.clients;
        }
        size_t ready = 0;
        for (const auto& link : snapshot) {
            if (link->ready.load(std::memory_order_acquire)) {
                ++ready;
                continue;
            }
            char byte = 0;
            if (RecvAll(link->fd, &byte, 1) && byte == 'R') {
                link->ready.store(true, std::memory_order_release);
                ++ready;
            } else {
                std::lock_guard<std::mutex> linkLock(link->mutex);
                link->failed = true;
                link->stop = true;
                link->cv.notify_all();
                RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host lost state client before ready\n");
            }
        }
        if (ready >= snapshot.size() || Clock::now() >= readyDeadline) {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host clients ready %zu/%zu\n", ready, snapshot.size());
            for (const auto& link : snapshot) {
                if (!link->failed && !link->controlStarted.exchange(true)) {
                    std::thread(ClientControlLoop, link).detach();
                }
            }
            break;
        }
    }
    st.hostStarted = true;
}

void HostOnRetrace(uint32_t retrace) {
    Shared& st = State();
    if (!st.hostStarted) {
        st.hostFirstRetrace = retrace;
        HostStartAndSend();
    }
    AxDspHle::JoinMixWorker();
    const bool includeDigest = GetSettings().verifyEvery != 0 && (retrace % GetSettings().verifyEvery == 0);
    // First frame: keyframe already matches current state, send empty delta; subsequent frames send changes.
    if (retrace == st.hostFirstRetrace) {
        const uint64_t digest = includeDigest ? XXH3_64bits(st.baseline.data(), st.baseline.size()) : 0;
        double compressMs = 0, sendMs = 0;
        HostBeginInputPayload();
        SendPacketToClients(kTypeDelta, retrace, st.deltaRaw, includeDigest ? kFlagDigest : 0, digest,
                            GetSettings().zstdLevel, compressMs, sendMs);
        ++st.hostFrames;
        return;
    }
    HostSendDelta(retrace, includeDigest);
}

void ReportStateLost(Shared& st) {
    if (!st.connectionLost.exchange(true, std::memory_order_acq_rel)) {
        {
            std::lock_guard<std::mutex> lock(st.queueMutex);
            st.queueCv.notify_all();
        }
        DetClock::SetCatchUp(false);
        RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client state transport lost; reporting lost host\n");
        NetplaySession::NotifyStateConnectionLost();
    }
}

void RequestResync(Shared& st, const char* reason) {
    if (st.connectionLost.load(std::memory_order_acquire) || st.resyncPending) {
        return;
    }
    st.resyncPending = true;
    ++st.clientResyncRequests;
    const char request = 'Q';
    if (!SendAll(st.clientSocket, &request, 1)) {
        ReportStateLost(st);
        return;
    }
    RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client requested keyframe resync (%s)\n", reason);
}

void UpdateCatchUp(Shared& st, size_t queued) {
    st.clientMaxQueued = std::max<uint64_t>(st.clientMaxQueued, queued);
    const bool want = st.catchup ? queued > 4 : queued > 16;
    if (want == st.catchup) {
        return;
    }
    st.catchup = want;
    DetClock::SetCatchUp(want);
    if (!want) {
        DetClock::ResetPacing();
    }
    RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client catchup %s (queued=%zu)\n", want ? "on" : "off", queued);
}

void ClientReceiverLoop() {
    Shared& st = State();
    uint8_t header[kHeaderSize];
    while (!st.stop.load(std::memory_order_relaxed)) {
        if (!RecvAll(st.clientSocket, header, sizeof(header))) {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client state connection closed\n");
            ReportStateLost(st);
            break;
        }
        const uint32_t magic = GetU32(header + 0);
        const uint8_t version = header[4];
        const uint8_t type = header[5];
        const uint16_t flags = GetU16(header + 6);
        const uint32_t frame = GetU32(header + 8);
        const uint32_t rawSize = GetU32(header + 12);
        const uint32_t compressedSize = GetU32(header + 16);
        const uint32_t crc = GetU32(header + 20);
        const uint64_t digest = GetU64(header + 24);
        if (magic != kMagic || version != kVersion || compressedSize > 200u * 1024u * 1024u) {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client bad header magic=%08X ver=%u type=%u size=%u\n",
                    magic, version, type, compressedSize);
            ReportStateLost(st);
            break;
        }
        std::vector<uint8_t> compressed(compressedSize);
        if (compressedSize != 0 && !RecvAll(st.clientSocket, compressed.data(), compressedSize)) {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client truncated payload frame=%u\n", frame);
            ReportStateLost(st);
            break;
        }
        if (Crc32(compressed.data(), compressed.size()) != crc) {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client crc mismatch frame=%u type=%u\n", frame, type);
            continue;
        }
        std::vector<uint8_t> raw;
        if (!Decompress(compressed.data(), compressed.size(), rawSize, raw)) {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client zstd decode failed frame=%u type=%u raw=%u\n",
                    frame, type, rawSize);
            continue;
        }
        {
            std::lock_guard<std::mutex> lock(st.queueMutex);
            if (type == kTypeKeyframe) {
                if (!st.initialKeyframeReceived) {
                    st.keyframe = std::move(raw);
                    st.keyframeDigest = digest;
                    st.haveKeyframe = true;
                    st.initialKeyframeReceived = true;
                    RT_LOGF(RT_TAG_RUNTIME,
                            "hasr-live: client keyframe received raw=%zu compressed=%u digest=%016llx\n",
                            st.keyframe.size(), compressedSize, static_cast<unsigned long long>(digest));
                } else {
                    Shared::FramePacket packet;
                    packet.rawSize = rawSize;
                    packet.compressedSize = compressedSize;
                    packet.digest = digest;
                    packet.hasDigest = (flags & kFlagDigest) != 0;
                    packet.raw = std::move(raw);
                    st.resyncKeyframes[frame] = std::move(packet);
                    RT_LOGF(RT_TAG_RUNTIME,
                            "hasr-live: client resync keyframe queued frame=%u raw=%u compressed=%u\n",
                            frame, rawSize, compressedSize);
                }
            } else if (type == kTypeDelta) {
                Shared::FramePacket packet;
                packet.rawSize = rawSize;
                packet.compressedSize = compressedSize;
                packet.digest = digest;
                packet.hasDigest = (flags & kFlagDigest) != 0;
                packet.raw = std::move(raw);
                st.frames[frame] = std::move(packet);
            }
            st.queueCv.notify_all();
        }
    }
}

void ClientConnectLoop() {
    Shared& st = State();
    uint8_t attempts = 0;
    while (!st.stop.load(std::memory_order_relaxed)) {
        if (!EnsureSockets()) {
            std::this_thread::sleep_for(std::chrono::milliseconds(200));
            continue;
        }
        NativeSocket s = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (s == kInvalid) {
            std::this_thread::sleep_for(std::chrono::milliseconds(200));
            continue;
        }
        ConfigureSocket(s);
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_addr.s_addr = htonl(st.hostIp);
        addr.sin_port = htons(st.hostPort);
        if (connect(s, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0) {
            st.clientSocket = s;
            st.connected.store(true, std::memory_order_release);
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client connected to %s:%u\n",
                    Netplay::IpToString(st.hostIp).c_str(), st.hostPort);
            ClientReceiverLoop();
            st.connected.store(false, std::memory_order_release);
            return;
        }
        CloseNative(s);
        if (attempts++ % 20 == 0) {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client waiting for host %s:%u\n",
                    Netplay::IpToString(st.hostIp).c_str(), st.hostPort);
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
    }
}

void ApplyRawDelta(const uint8_t* data, size_t size, uint8_t* mem1, uint8_t* mem2,
                   size_t* pagesOut, bool* malformed) {
    size_t pages = 0;
    bool bad = false;
    size_t offset = 0;
    if (size < 4) {
        *pagesOut = 0;
        if (malformed) *malformed = true;
        return;
    }
    const uint32_t inputSize = GetU32(data);
    if (inputSize == sizeof(WireInputFrame) && 4u + inputSize <= size) {
        WireInputFrame input{};
        std::memcpy(&input, data + 4, sizeof(input));
        const char* noOverride = std::getenv("NSMBW_HASR_NO_INPUT_OVERRIDE");
        if (noOverride == nullptr || std::strcmp(noOverride, "0") == 0) {
            UnpackAndApplyInput(input);
        }
        offset = 4u + inputSize;
    } else {
        bad = true;
    }
    while (offset + 4 <= size) {
        const uint32_t pageId = GetU32(data + offset);
        offset += 4;
        if (offset + kPageSize > size || pageId >= kTotalPages) {
            bad = true;
            break;
        }
        uint8_t* dest = pageId < kMem1Pages
                            ? mem1 + static_cast<size_t>(pageId) * kPageSize
                            : mem2 + static_cast<size_t>(pageId - kMem1Pages) * kPageSize;
        std::memcpy(dest, data + offset, kPageSize);
        offset += kPageSize;
        ++pages;
    }
    *pagesOut = pages;
    if (malformed) *malformed = bad;
}

void ApplyClientTestCorruption(uint32_t retrace, uint8_t* mem1, uint8_t* mem2) {
    static const uint32_t corruptFrame = [] {
        const char* value = std::getenv("NSMBW_HASR_TEST_CORRUPT_FRAME");
        return value != nullptr && *value != '\0' ? static_cast<uint32_t>(std::strtoul(value, nullptr, 10)) : 0u;
    }();
    static const uint32_t corruptPage = [] {
        const char* value = std::getenv("NSMBW_HASR_TEST_CORRUPT_PAGE");
        return value != nullptr && *value != '\0' ? static_cast<uint32_t>(std::strtoul(value, nullptr, 10)) : 38900u;
    }();
    static bool done = false;
    if (corruptFrame == 0 || done || retrace != corruptFrame || corruptPage >= kTotalPages) {
        return;
    }
    done = true;
    uint8_t* dest = corruptPage < kMem1Pages
                        ? mem1 + static_cast<size_t>(corruptPage) * kPageSize
                        : mem2 + static_cast<size_t>(corruptPage - kMem1Pages) * kPageSize;
    dest[17] ^= 0x5A;
    RT_LOGF(RT_TAG_RUNTIME, "hasr-live: TEST client corrupted page %u at frame %u\n", corruptPage, retrace);
}

void ClientOnRetrace(uint32_t retrace) {
    Shared& st = State();
    uint8_t* mem1 = Mem1Ptr();
    uint8_t* mem2 = Mem2Ptr();
    if (!st.clientStarted) {
        st.clientFirstRetrace = retrace;
        st.clientStarted = true;
    }
    if (st.connectionLost.load(std::memory_order_acquire)) {
        return;
    }
    const auto waitStart = Clock::now();
    std::unique_lock<std::mutex> lock(st.queueMutex);
    if (retrace == st.clientFirstRetrace) {
        if (!st.queueCv.wait_for(lock, std::chrono::seconds(30),
                                 [&] { return st.haveKeyframe || st.connectionLost.load(); })) {
            lock.unlock();
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client timed out waiting for keyframe\n");
            ReportStateLost(st);
            return;
        }
        if (st.connectionLost.load()) {
            return;
        }
        if (st.keyframe.size() != kTotalBytes) {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client keyframe size mismatch %zu\n", st.keyframe.size());
            return;
        }
        std::memcpy(mem1, st.keyframe.data(), kMem1Size);
        std::memcpy(mem2, st.keyframe.data() + kMem1Size, kMem2Size);
        const uint64_t localDigest = HashMemory(mem1, mem2);
        bool initialDigestOk = true;
        if (localDigest != st.keyframeDigest) {
            ++st.clientDigestMismatches;
            initialDigestOk = false;
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client keyframe digest mismatch host=%016llx local=%016llx\n",
                    static_cast<unsigned long long>(st.keyframeDigest),
                    static_cast<unsigned long long>(localDigest));
        } else {
            ++st.clientDigestMatches;
        }
        char ready = 'R';
        SendAll(st.clientSocket, &ready, 1);
        st.keyframe.clear();
        st.keyframe.shrink_to_fit();
        st.haveKeyframe = false;
        if (!initialDigestOk) {
            lock.unlock();
            RequestResync(st, "initial keyframe digest mismatch");
            lock.lock();
        }
    }
    auto it = st.frames.find(retrace);
    if (!st.queueCv.wait_for(lock, std::chrono::seconds(10), [&] {
            it = st.frames.find(retrace);
            return it != st.frames.end() || st.connectionLost.load();
        })) {
        lock.unlock();
        RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client timed out waiting for frame %u\n", retrace);
        ReportStateLost(st);
        return;
    }
    if (st.connectionLost.load() && it == st.frames.end()) {
        return;
    }
    Shared::FramePacket packet = std::move(it->second);
    st.frames.erase(it);
    Shared::FramePacket resyncKeyframe;
    bool haveResyncKeyframe = false;
    auto kit = st.resyncKeyframes.find(retrace);
    if (kit != st.resyncKeyframes.end()) {
        resyncKeyframe = std::move(kit->second);
        st.resyncKeyframes.erase(kit);
        haveResyncKeyframe = true;
    }
    const size_t queued = st.frames.size();
    lock.unlock();

    const auto applyStart = Clock::now();
    bool resyncDigestOk = true;
    if (haveResyncKeyframe) {
        if (resyncKeyframe.raw.size() != kTotalBytes) {
            resyncDigestOk = false;
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client resync keyframe size mismatch %zu\n",
                    resyncKeyframe.raw.size());
        } else {
            std::memcpy(mem1, resyncKeyframe.raw.data(), kMem1Size);
            std::memcpy(mem2, resyncKeyframe.raw.data() + kMem1Size, kMem2Size);
            const uint64_t localDigest = HashMemory(mem1, mem2);
            resyncDigestOk = !resyncKeyframe.hasDigest || localDigest == resyncKeyframe.digest;
            if (resyncDigestOk) {
                ++st.clientResyncVerified;
                ++st.clientDigestMatches;
                st.resyncPending = false;
            } else {
                ++st.clientDigestMismatches;
            }
            ++st.clientResyncApplied;
            RT_LOGF(RT_TAG_RUNTIME,
                    "hasr-live: client resync keyframe applied frame=%u zstd=%.1fKiB digest=%s\n",
                    retrace, resyncKeyframe.compressedSize / 1024.0, resyncDigestOk ? "OK" : "MISMATCH");
            resyncKeyframe.raw.clear();
            resyncKeyframe.raw.shrink_to_fit();
        }
    }
    size_t pages = 0;
    bool malformed = false;
    ApplyRawDelta(packet.raw.data(), packet.raw.size(), mem1, mem2, &pages, &malformed);
    ApplyClientTestCorruption(retrace, mem1, mem2);
    bool digestOk = true;
    bool checked = false;
    if (packet.hasDigest) {
        checked = true;
        const uint64_t localDigest = HashMemory(mem1, mem2);
        digestOk = localDigest == packet.digest;
        if (digestOk) {
            ++st.clientDigestMatches;
        } else {
            ++st.clientDigestMismatches;
        }
    } else if (malformed) {
        digestOk = false;
    }
    if ((checked && !digestOk) || malformed || (haveResyncKeyframe && !resyncDigestOk)) {
        RequestResync(st, malformed ? "malformed delta" : "digest mismatch");
    }
    const double applyMs = std::chrono::duration<double, std::milli>(Clock::now() - applyStart).count();
    const double waitMs = std::chrono::duration<double, std::milli>(applyStart - waitStart).count();
    UpdateCatchUp(st, queued);
    ++st.clientFrames;
    st.clientTotalRaw += packet.raw.size();
    st.clientTotalCompressed += packet.compressedSize;
    if (st.clientFrames <= 3 || st.clientFrames % 120 == 0 || (checked && !digestOk) || haveResyncKeyframe) {
        RT_LOGF(RT_TAG_RUNTIME,
                "hasr-live: client frame=%u pages=%zu raw=%.1fKiB zstd=%.1fKiB apply=%.2fms wait=%.2fms "
                "queued=%zu digest=%s resync=%llu catchup=%s\n",
                retrace, pages, packet.raw.size() / 1024.0, packet.compressedSize / 1024.0, applyMs, waitMs,
                queued, checked ? (digestOk ? "OK" : "MISMATCH") : "-",
                static_cast<unsigned long long>(st.clientResyncApplied), st.catchup ? "on" : "off");
    }
}

} // namespace

void Configure(bool enabled, bool isHost, uint8_t playerCount, uint32_t hostIp, uint16_t hostPort,
               uint16_t localUdpPort) {
    if (!enabled) {
        return;
    }
    Shared& st = State();
    if (st.configured) {
        return;
    }
    st.configured = true;
    st.enabled = true;
    st.isHost = isHost;
    st.playerCount = playerCount;
    st.hostIp = hostIp;
    st.hostPort = hostPort;
    st.localUdpPort = localUdpPort;
    if (!EnsureSockets()) {
        RT_LOGF(RT_TAG_RUNTIME, "hasr-live: sockets unavailable\n");
        st.configured = false;
        return;
    }
    if (isHost) {
        NativeSocket listenFd = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (listenFd == kInvalid) {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host tcp socket failed\n");
            return;
        }
        int one = 1;
        setsockopt(listenFd, SOL_SOCKET, SO_REUSEADDR, reinterpret_cast<const char*>(&one), sizeof(one));
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_addr.s_addr = htonl(INADDR_ANY);
        addr.sin_port = htons(localUdpPort);
        if (bind(listenFd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0 || listen(listenFd, 4) != 0) {
            RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host tcp listen on port %u failed\n", localUdpPort);
            CloseNative(listenFd);
            return;
        }
        st.listenSocket = listenFd;
        RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host listening on TCP %u for %u client(s)\n", localUdpPort,
                static_cast<unsigned>(playerCount) - 1);
        std::thread(HostAcceptLoop).detach();
    } else {
        RT_LOGF(RT_TAG_RUNTIME, "hasr-live: client connecting to TCP %s:%u\n",
                Netplay::IpToString(hostIp).c_str(), hostPort);
        std::thread(ClientConnectLoop).detach();
    }
}

void OnRetrace(uint32_t retrace) {
    Shared& st = State();
    if (!st.configured || !st.enabled) {
        return;
    }
    if (st.isHost) {
        HostOnRetrace(retrace);
    } else {
        ClientOnRetrace(retrace);
    }
}

} // namespace HasrLive
