#!/usr/bin/env python3
"""Apply the experimental live host-authoritative state-replication mode to a WiiCompiled checkout.

    python3 host_authority.py ~/wii-port/nsmb-wither

Adds runtime/src/hasr_live.{h,cpp}, hooks HasrLive::OnRetrace() after the deterministic frame
input latch in runtime/src/hle/vi.cpp, and calls HasrLive::Configure() from NetplaySession::Start.
Host enables it from F10 > LAN settings or NSMBW_HASR_LIVE=1; clients receive the mode in the room plan.
"""
from __future__ import annotations

import pathlib
import shutil
import sys

LIVE_INCLUDE = '#include "hasr_live.h"\n'


def copy_runtime(repo: pathlib.Path, report: list[str]) -> None:
    root = pathlib.Path(__file__).resolve().parent / "poc/runtime"
    for name in ("hasr_live.h", "hasr_live.cpp"):
        src = root / name
        dst = repo / "runtime/src" / name
        if not dst.exists() or dst.read_bytes() != src.read_bytes():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            report.append(f"HASR live: installed runtime/src/{name}")


def patch_vi(repo: pathlib.Path, report: list[str]) -> None:
    vi = repo / "runtime/src/hle/vi.cpp"
    text = vi.read_text()
    changed = False
    marker = '#include "host_suspend.h"\n'
    decl = "\nnamespace HasrLive { void OnRetrace(uint32_t retrace); }\n"
    if "HasrLive::OnRetrace" not in text:
        if marker not in text:
            raise SystemExit(f"{vi}: include marker missing")
        if decl not in text:
            text = text.replace(marker, marker + decl, 1)
        old = """    if (DetClock::Enabled()) {
        DetHash::OnRetrace(retraceValue);
        FrameInput::Latch(retraceValue);
    }"""
        new = """    if (DetClock::Enabled()) {
        DetHash::OnRetrace(retraceValue);
        FrameInput::Latch(retraceValue);
        HasrLive::OnRetrace(retraceValue);
    }"""
        if old not in text:
            raise SystemExit(f"{vi}: deterministic retrace block not found")
        text = text.replace(old, new, 1)
        changed = True
    if changed:
        vi.write_text(text)
        report.append("HASR live: hooked HasrLive::OnRetrace after FrameInput::Latch in deterministic retrace")


def patch_frame_input(repo: pathlib.Path, report: list[str]) -> None:
    header = repo / "runtime/include/frame_input.h"
    text = header.read_text()
    changed = False
    if "const Frame& Current();" not in text:
        marker = "void SetSource(Source source);\n"
        if marker not in text:
            raise SystemExit(f"{header}: SetSource marker missing")
        text = text.replace(marker, marker + "\n// Host-authoritative state replication: read/replace the frame latched for the current retrace.\nconst Frame& Current();\nvoid Replace(const Frame& frame);\n", 1)
        header.write_text(text)
        changed = True
    impl = repo / "runtime/src/frame_input.cpp"
    text = impl.read_text()
    if "const Frame& Current()" not in text:
        text += "\nnamespace FrameInput {\nconst Frame& Current() { return g_frame; }\nvoid Replace(const Frame& frame) { g_frame = frame; }\n} // namespace FrameInput\n"
        impl.write_text(text)
        changed = True
    if changed:
        report.append("HASR live: added FrameInput::Current/Replace for authoritative inputs")


def patch_config(repo: pathlib.Path, report: list[str]) -> None:
    path = repo / "runtime/include/runtime_config.h"
    text = path.read_text()
    changed = False
    if "netplayHostAuthoritative" not in text:
        marker = "    std::optional<int32_t> netplayInputDelay;\n"
        if marker not in text:
            raise SystemExit(f"{path}: netplayInputDelay field marker missing")
        text = text.replace(marker, marker + "    // NSMBW: [netplay] host_authoritative, host streams authoritative state to clients.\n    std::optional<bool> netplayHostAuthoritative;\n", 1)
        changed = True
    if 'FindConfigValue<bool>(document, "netplay", "host_authoritative")' not in text:
        marker = '    if (auto value = FindConfigInt(document, "netplay", "input_delay"); value && *value >= 0 && *value <= 20) {\n        config.netplayInputDelay = *value;\n    }\n'
        if marker not in text:
            raise SystemExit(f"{path}: input_delay parser marker missing")
        text = text.replace(marker, marker + '    config.netplayHostAuthoritative = FindConfigValue<bool>(document, "netplay", "host_authoritative");\n', 1)
        changed = True
    if "NetplayHostAuthoritative(" not in text:
        marker = """inline bool SetNetplayInputDelay(int32_t value) {
    Mutable().netplayInputDelay = value;
    return WriteSetting("netplay", "input_delay", std::to_string(value));
}
"""
        if marker not in text:
            raise SystemExit(f"{path}: SetNetplayInputDelay marker missing")
        text = text.replace(marker, marker + """
inline bool NetplayHostAuthoritative(bool fallback = false) {
    return Get().netplayHostAuthoritative.value_or(fallback);
}

inline bool SetNetplayHostAuthoritative(bool value) {
    Mutable().netplayHostAuthoritative = value;
    return WriteSetting("netplay", "host_authoritative", value ? "true" : "false");
}
""", 1)
        changed = True
    if changed:
        path.write_text(text)
        report.append("HASR live: added [netplay] host_authoritative config")


def patch_session(repo: pathlib.Path, report: list[str]) -> None:
    header = repo / "runtime/include/netplay_session.h"
    htext = header.read_text()
    changed_h = False
    if "hostAuthoritative" not in htext:
        marker = "    bool adaptiveDelay = false;  // host may adjust inputDelay from measured stalls/jitter during play\n"
        if marker not in htext:
            raise SystemExit(f"{header}: adaptiveDelay field marker missing")
        htext = htext.replace(marker, marker + "    bool hostAuthoritative = false;  // host streams authoritative state to mirror clients\n", 1)
        changed_h = True
    if "    bool hostAuthoritative = false;\n    int lostSlot = -1;" not in htext:
        status_marker = "    bool adaptiveDelay = false;\n    int lostSlot = -1;"
        if status_marker in htext:
            htext = htext.replace(status_marker, "    bool adaptiveDelay = false;\n    bool hostAuthoritative = false;\n    int lostSlot = -1;", 1)
            changed_h = True
    if "NotifyStateConnectionLost" not in htext:
        marker = "void Shutdown();\n"
        if marker not in htext:
            raise SystemExit(f"{header}: Shutdown declaration marker missing")
        htext = htext.replace(marker, marker + "\n// HasrLive: the state transport to the host closed; surface it as a lost host in the session UI.\nvoid NotifyStateConnectionLost();\n", 1)
        changed_h = True
    if changed_h:
        header.write_text(htext)
        report.append("HASR live: added hostAuthoritative / NotifyStateConnectionLost to NetplaySession header")

    path = repo / "runtime/src/netplay/netplay_session.cpp"
    text = path.read_text()
    changed = False
    if "HasrLive::Configure" not in text:
        if LIVE_INCLUDE not in text:
            marker = '#include "frame_input.h"\n'
            if marker not in text:
                raise SystemExit(f"{path}: frame_input include marker missing")
            text = text.replace(marker, marker + LIVE_INCLUDE, 1)
        marker = "    FrameInput::SetSource(&FrameSource);\n"
        if marker not in text:
            raise SystemExit(f"{path}: FrameInput::SetSource marker missing")
        call = """    const char* hasrEnv = std::getenv("NSMBW_HASR_LIVE");
    const bool hasrEnvEnabled = hasrEnv != nullptr && *hasrEnv != 0 && std::strcmp(hasrEnv, "0") != 0;
    HasrLive::Configure(config.hostAuthoritative || hasrEnvEnabled, config.localSlot == 0, config.playerCount,
                        config.localSlot == 0 ? 0u : s->hostAddress.ip,
                        config.localSlot == 0 ? 0u : s->hostAddress.port,
                        s->socket.LocalPort());
"""
        text = text.replace(marker, marker + call, 1)
        changed = True
    elif "HasrLive::Configure(config.localSlot == 0" in text:
        old_call = """    HasrLive::Configure(config.localSlot == 0, config.playerCount,
                        config.localSlot == 0 ? 0u : s->hostAddress.ip,
                        config.localSlot == 0 ? 0u : s->hostAddress.port,
                        s->socket.LocalPort());"""
        new_call = """    const char* hasrEnv = std::getenv("NSMBW_HASR_LIVE");
    const bool hasrEnvEnabled = hasrEnv != nullptr && *hasrEnv != 0 && std::strcmp(hasrEnv, "0") != 0;
    HasrLive::Configure(config.hostAuthoritative || hasrEnvEnabled, config.localSlot == 0, config.playerCount,
                        config.localSlot == 0 ? 0u : s->hostAddress.ip,
                        config.localSlot == 0 ? 0u : s->hostAddress.port,
                        s->socket.LocalPort());"""
        text = text.replace(old_call, new_call, 1)
        changed = True
    if 'Field(text, "ha")' not in text:
        marker = '    config.adaptiveDelay = Field(text, "auto") == "1";\n'
        if marker not in text:
            raise SystemExit(f"{path}: adaptiveDelay parse marker missing")
        text = text.replace(marker, marker + '    config.hostAuthoritative = Field(text, "ha") == "1";\n', 1)
        changed = True
    # Bump lockstep session packet version for the HA mode capability flag.
    if "constexpr uint8_t kVersion = 4;" in text:
        text = text.replace("constexpr uint8_t kVersion = 4;  // 4: Exit Course restored to the game's cleared-course gating",
                            "constexpr uint8_t kVersion = 5;  // 5: host-authoritative state replication support", 1)
        changed = True
    # Automatic desync ignore under HASR (or old env path).
    if "HASR live: ignoreDesync" not in text:
        marker = '    if (const char* ignore = std::getenv("NSMBW_NETPLAY_DESYNC_IGNORE"); ignore != nullptr && std::string(ignore) == "1") {'
        old_block = marker + "\n        s->ignoreDesync = true;\n    }"
        new_block = marker + """
        s->ignoreDesync = true;
    }
    // HASR live: ignoreDesync
    if (const char* ha = std::getenv("NSMBW_HASR_LIVE"); config.hostAuthoritative ||
        (ha != nullptr && *ha != 0 && std::strcmp(ha, "0") != 0)) {
        s->ignoreDesync = true;
    }"""
        if old_block in text:
            text = text.replace(old_block, new_block, 1)
            changed = True
    else:
        old_block = """    if (const char* ha = std::getenv("NSMBW_HASR_LIVE"); ha != nullptr && *ha != 0 && std::strcmp(ha, "0") != 0) {
        s->ignoreDesync = true;
    }"""
        new_block = """    if (const char* ha = std::getenv("NSMBW_HASR_LIVE"); config.hostAuthoritative ||
        (ha != nullptr && *ha != 0 && std::strcmp(ha, "0") != 0)) {
        s->ignoreDesync = true;
    }"""
        if old_block in text:
            text = text.replace(old_block, new_block, 1)
            changed = True
    # Host input timeout + client skip wait.
    if "HASR live: host input timeout" not in text:
        old_wait_start = """    // Wait for every slot's input for this frame.
    bool waited = false;
    for (;;) {
        int missing = -1;"""
        new_wait_start = """    // Wait for every slot's input for this frame.
    // HASR live: host input timeout (do not let a late client stall authority); a HASR client does
    // not wait for the lockstep input relay at all because authoritative inputs arrive with state.
    bool waited = false;
    const bool hasrLive = s.config.hostAuthoritative || [] {
        const char* value = std::getenv("NSMBW_HASR_LIVE");
        return value != nullptr && *value != 0 && std::strcmp(value, "0") != 0;
    }();
    const bool hasrHost = s.IsHost() && hasrLive;
    const bool hasrClient = !s.IsHost() && hasrLive;
    if (!hasrClient) for (;;) {
        int missing = -1;"""
        if old_wait_start in text:
            text = text.replace(old_wait_start, new_wait_start, 1)
            old_after = """        if (!waited) {
            waited = true;
            s.waitStart = Clock::now();
        }
        s.waitingFor = missing;"""
            new_after = """        if (!waited) {
            waited = true;
            s.waitStart = Clock::now();
        }
        if (hasrHost && Clock::now() - s.waitStart >= std::chrono::milliseconds(50)) {
            static bool loggedFallback = false;
            for (int slot = 0; slot < s.config.playerCount; ++slot) {
                if (retrace >= s.config.inputDelay && !s.slots[slot].Has(retrace)) {
                    InputRecord fallback = (retrace > 0 && s.slots[slot].Has(retrace - 1))
                        ? s.slots[slot].records[(retrace - 1) % kRing] : Neutral();
                    s.slots[slot].Put(retrace, fallback);
                }
            }
            if (!loggedFallback) {
                loggedFallback = true;
                RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host input timeout at frame %u; continuing with previous input\\n", retrace);
            }
            break;
        }
        s.waitingFor = missing;"""
            if old_after in text:
                text = text.replace(old_after, new_after, 1)
                changed = True
    old_live_check = """    const bool hasrLive = [] {
        const char* value = std::getenv("NSMBW_HASR_LIVE");
        return value != nullptr && *value != 0 && std::strcmp(value, "0") != 0;
    }();"""
    new_live_check = """    const bool hasrLive = s.config.hostAuthoritative || [] {
        const char* value = std::getenv("NSMBW_HASR_LIVE");
        return value != nullptr && *value != 0 && std::strcmp(value, "0") != 0;
    }();"""
    if old_live_check in text:
        text = text.replace(old_live_check, new_live_check, 1)
        changed = True
    # Immediate HA host input fallback using the latest real input record from each remote.
    fb_start = "        if (hasrHost && Clock::now() - s.waitStart >= std::chrono::milliseconds(50)) {"
    if fb_start in text:
        a = text.index(fb_start)
        tail = "\n        }\n        s.waitingFor = missing;"
        b = text.index(tail, a)
        end_block = b + len("\n        }")
        new_fb = r'''        if (hasrHost) {
            static uint64_t fallbackCount = 0;
            for (int slot = 0; slot < s.config.playerCount; ++slot) {
                if (retrace >= s.config.inputDelay && !s.slots[slot].Has(retrace)) {
                    InputRecord fallback = s.hasrHasLatestInput[slot] ? s.hasrLatestInput[slot] : Neutral();
                    s.slots[slot].Put(retrace, fallback);
                }
            }
            ++fallbackCount;
            if (fallbackCount == 1 || fallbackCount % 30 == 0) {
                RT_LOGF(RT_TAG_RUNTIME, "hasr-live: host input fallback at frame %u (total %llu)\n",
                        retrace, static_cast<unsigned long long>(fallbackCount));
            }
            break;
        }'''
        text = text[:a] + new_fb + text[end_block:]
        changed = True
    if "hasrLatestInput{};" not in text:
        marker = "    bool ignoreDesync = false;\n"
        if marker not in text:
            raise SystemExit(f"{path}: ignoreDesync field marker missing")
        text = text.replace(marker, marker + "    // HASR live: newest real input seen per remote slot (host fallback when a client lags).\n    std::array<InputRecord, kMaxSlots> hasrLatestInput{};\n    std::array<bool, kMaxSlots> hasrHasLatestInput{};\n", 1)
        marker2 = """            if (allowed && !s.slots[slot].Has(frame) && frame + kRing > s.frame + kRing / 2 &&
                frame >= s.config.inputDelay) {
                s.slots[slot].Put(frame, record);
                newInput = true;
            }"""
        new2 = """            if (allowed) {
                s.hasrLatestInput[slot] = record;
                s.hasrHasLatestInput[slot] = true;
            }
            if (allowed && !s.slots[slot].Has(frame) && frame + kRing > s.frame + kRing / 2 &&
                frame >= s.config.inputDelay) {
                s.slots[slot].Put(frame, record);
                newInput = true;
            }"""
        if marker2 not in text:
            raise SystemExit(f"{path}: HandlePacket input marker missing")
        text = text.replace(marker2, new2, 1)
        changed = True
    if "status.hostAuthoritative" not in text:
        marker = "    status.adaptiveDelay = s.config.adaptiveDelay;\n"
        if marker not in text:
            raise SystemExit(f"{path}: GetStatus adaptiveDelay marker missing")
        text = text.replace(marker, marker + "    status.hostAuthoritative = s.config.hostAuthoritative;\n", 1)
        changed = True
    if "Status GetStatus()" in text and "void NotifyStateConnectionLost()" not in text:
        marker = "Status GetStatus() {"
        if marker not in text:
            raise SystemExit(f"{path}: GetStatus definition marker missing")
        impl = """void NotifyStateConnectionLost() {
    Session* s = g_session;
    if (s == nullptr) {
        return;
    }
    std::lock_guard<std::mutex> lock(s->mutex);
    if (!s->IsHost() && s->lostSlot < 0) {
        s->lostSlot = 0;
        RT_LOGF(RT_TAG_RUNTIME, "netplay: lost the host (host-authoritative state connection closed)\\n");
    }
    s->inputArrived.notify_all();
}

"""
        text = text.replace(marker, impl + marker, 1)
        changed = True
    if changed:
        path.write_text(text)
        report.append("HASR live: wired HasrLive::Configure and authoritative input scheduling into NetplaySession")


def patch_lobby(repo: pathlib.Path, report: list[str]) -> None:
    header = repo / "runtime/include/netplay_lobby.h"
    text = header.read_text()
    changed = False
    if "hostAuthoritative" not in text:
        marker = "    bool adaptiveDelay = false;  // host: size input delay from the link and adapt it during play\n"
        if marker not in text:
            raise SystemExit(f"{header}: Plan adaptiveDelay marker missing")
        text = text.replace(marker, marker + "    bool hostAuthoritative = false;  // host streams authoritative state to mirror clients\n", 1)
        header.write_text(text)
        changed = True
    path = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = path.read_text()
    if "constexpr uint8_t kVersion = 4;" in text:
        text = text.replace("constexpr uint8_t kVersion = 4;  // 4: Exit Course restored to the game's cleared-course gating",
                            "constexpr uint8_t kVersion = 5;  // 5: host-authoritative state replication plan flag", 1)
        changed = True
    if "plan.hostAuthoritative ? 1 : 0" not in text:
        marker = "    w.U8(s.plan.adaptiveDelay ? 1 : 0);\n"
        if marker not in text:
            raise SystemExit(f"{path}: StartBody adaptiveDelay marker missing")
        text = text.replace(marker, marker + "    w.U8(s.plan.hostAuthoritative ? 1 : 0);\n", 1)
        changed = True
    if "plan.hostAuthoritative = r.U8() != 0;" not in text:
        marker = "        plan.adaptiveDelay = r.U8() != 0;\n"
        if marker not in text:
            raise SystemExit(f"{path}: plan receive adaptiveDelay marker missing")
        text = text.replace(marker, marker + "        plan.hostAuthoritative = r.U8() != 0;\n", 1)
        changed = True
    if "plan.hostAuthoritative = RuntimeConfigFile::NetplayHostAuthoritative" not in text:
        marker = "    plan.adaptiveDelay = RuntimeConfigFile::NetplayInputDelay() <= 0;\n"
        if marker not in text:
            raise SystemExit(f"{path}: plan start adaptiveDelay marker missing")
        text = text.replace(marker, marker + "    plan.hostAuthoritative = RuntimeConfigFile::NetplayHostAuthoritative(false);\n", 1)
        changed = True
    if changed:
        path.write_text(text)
        report.append("HASR live: added hostAuthoritative to lobby plan packets")


def patch_start(repo: pathlib.Path, report: list[str]) -> None:
    path = repo / "runtime/src/netplay/netplay_start.cpp"
    text = path.read_text()
    changed = False
    if 'session << "ha="' not in text:
        marker = '    session << "auto=" << (plan.adaptiveDelay ? 1 : 0) << "\\n";\n'
        if marker not in text:
            raise SystemExit(f"{path}: session auto write marker missing")
        text = text.replace(marker, marker + '    session << "ha=" << (plan.hostAuthoritative ? 1 : 0) << "\\n";\n', 1)
        changed = True
    if 'config.hostAuthoritative = values["ha"] == "1";' not in text:
        marker = '    config.adaptiveDelay = values["auto"] == "1";\n'
        if marker not in text:
            raise SystemExit(f"{path}: session auto read marker missing")
        text = text.replace(marker, marker + '    config.hostAuthoritative = values["ha"] == "1";\n', 1)
        changed = True
    if changed:
        path.write_text(text)
        report.append("HASR live: carried hostAuthoritative through session restart files")


def patch_ui(repo: pathlib.Path, report: list[str]) -> None:
    path = repo / "runtime/src/settings_overlay.cpp"
    text = path.read_text()
    if "Host-authoritative state replication" not in text:
        marker = '    ImGui::TextDisabled("link stalls; raise it manually only to pin a fixed delay.");\n'
        if marker not in text:
            raise SystemExit(f"{path}: input delay help marker missing")
        block = """    ImGui::Separator();
    bool hostAuthoritative = RuntimeConfigFile::NetplayHostAuthoritative(false);
    if (ImGui::Checkbox("Host-authoritative state replication", &hostAuthoritative)) {
        RuntimeConfigFile::SetNetplayHostAuthoritative(hostAuthoritative);
    }
    ImGui::TextDisabled("Host runs the world and streams authoritative state; clients mirror it.");
    ImGui::TextDisabled("Experimental: both ends must run the same build.");
"""
        text = text.replace(marker, marker + block, 1)
        path.write_text(text)
        report.append("HASR live: added F10 LAN settings toggle")
    ui_path = repo / "runtime/src/netplay/netplay_ui.cpp"
    ui_text = ui_path.read_text()
    if "status.hostAuthoritative ?" not in ui_text:
        old = '        const std::string hud = ping + " ms  delay " + std::to_string(status.inputDelay);'
        new = '        const std::string hud = std::string(status.hostAuthoritative ? "HA  " : "") + ping + " ms  delay " +\n                                std::to_string(status.inputDelay);'
        if old not in ui_text:
            raise SystemExit(f"{ui_path}: HUD line marker missing")
        ui_text = ui_text.replace(old, new, 1)
        ui_path.write_text(ui_text)
        report.append("HASR live: added HA marker to session latency HUD")


def patch_det_clock(repo: pathlib.Path, report: list[str]) -> None:
    header = repo / "runtime/include/det_clock.h"
    htext = header.read_text()
    changed_h = False
    if "SetCatchUp" not in htext:
        marker = "void ResetPacing() noexcept;\n"
        if marker not in htext:
            raise SystemExit(f"{header}: ResetPacing marker missing")
        htext = htext.replace(marker, "// HASR live: a catching-up client skips wall-clock pacing until its state queue drains.\nvoid SetCatchUp(bool enabled) noexcept;\n" + marker, 1)
        changed_h = True
    if changed_h:
        header.write_text(htext)
    impl = repo / "runtime/src/det_clock.cpp"
    text = impl.read_text()
    changed = False
    if "g_catchUp" not in text:
        marker = "std::atomic<uint64_t> g_now{0};\n"
        if marker not in text:
            raise SystemExit(f"{impl}: g_now marker missing")
        text = text.replace(marker, marker + "std::atomic_bool g_catchUp{false};\n", 1)
        changed = True
    if "if (g_catchUp.load(std::memory_order_relaxed))" not in text:
        marker = "void PaceTo(uint64_t ticks) {\n"
        if marker not in text:
            raise SystemExit(f"{impl}: PaceTo marker missing")
        text = text.replace(marker, marker + "    if (g_catchUp.load(std::memory_order_relaxed)) {\n        return;\n    }\n", 1)
        changed = True
    if "void SetCatchUp(bool enabled) noexcept" not in text:
        marker = "void ResetPacing() noexcept {\n"
        if marker not in text:
            raise SystemExit(f"{impl}: ResetPacing marker missing")
        text = text.replace(marker, "void SetCatchUp(bool enabled) noexcept {\n    g_catchUp.store(enabled, std::memory_order_relaxed);\n}\n\n" + marker, 1)
        changed = True
    if changed:
        impl.write_text(text)
    if changed_h or changed:
        report.append("HASR live: added DetClock catch-up pacing control")


def patch_cmake(repo: pathlib.Path, report: list[str]) -> None:
    path = repo / "runtime/cmake/PublicProducts.cmake"
    text = path.read_text()
    if "HASR_POC_ZSTD" not in text:
        marker = "add_library(mkw_runtime_common OBJECT ${SOURCES})\n"
        if marker not in text:
            raise SystemExit(f"{path}: mkw_runtime_common marker missing")
        block = """add_library(mkw_runtime_common OBJECT ${SOURCES})
# HASR_POC_ZSTD: the state-replication spike uses the zstd target aurora already provides.
if(TARGET libzstd_static)
    get_target_property(_hasr_zstd_inc libzstd_static INTERFACE_INCLUDE_DIRECTORIES)
    if(_hasr_zstd_inc)
        target_include_directories(mkw_runtime_common PRIVATE ${_hasr_zstd_inc})
    endif()
endif()
"""
        text = text.replace(marker, block, 1)
        path.write_text(text)
        report.append("HASR live: exposed zstd include path to runtime")


def apply(repo: pathlib.Path, report: list[str] | None = None) -> None:
    report = report if report is not None else []
    copy_runtime(repo, report)
    patch_vi(repo, report)
    patch_frame_input(repo, report)
    patch_config(repo, report)
    patch_session(repo, report)
    patch_lobby(repo, report)
    patch_start(repo, report)
    patch_ui(repo, report)
    patch_det_clock(repo, report)
    patch_cmake(repo, report)


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__.strip())
        return 2
    repo = pathlib.Path(sys.argv[1]).resolve()
    if not (repo / "runtime/src/hle/vi.cpp").exists():
        print(f"{repo} does not look like a WiiCompiled checkout", file=sys.stderr)
        return 1
    report: list[str] = []
    apply(repo, report)
    for line in report:
        print("    -", line)
    if not report:
        print("    - HASR live already applied")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
