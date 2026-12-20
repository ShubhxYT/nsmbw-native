"""Desktop LAN play stability patches.

Applied after the original shared fixes in apply-patches.py. Each function is idempotent: it
rewrites only the upstream/patched source it expects and skips work once its marker is present.
"""

from __future__ import annotations

import pathlib


def _read(path: pathlib.Path) -> str:
    if not path.exists():
        raise SystemExit(f"missing expected source file: {path}")
    return path.read_text()


def _write(path: pathlib.Path, text: str) -> None:
    path.write_text(text)


def _replace_once(text: str, old: str, new: str, what: str) -> str:
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"lan patch: expected exactly one {what}, found {count}")
    return text.replace(old, new, 1)


def patch_lobby_start(repo: pathlib.Path, report: list[str]) -> None:
    """Reliable room start handoff, save-transfer progress/timeouts, and address fallback."""
    lobby_h = repo / "runtime/include/netplay_lobby.h"
    text = _read(lobby_h)
    if "bool adaptiveDelay = false;" not in text:
        text = _replace_once(
            text,
            """    std::string host;  // clients: the host's ip:port as this device reached it
    int saveFile = 0;
    std::vector<std::string> names;
    std::map<std::string, std::vector<uint8_t>> nandFiles;  // NAND path -> bytes
};""",
            """    std::string host;  // clients: the host's ip:port as this device reached it
    int saveFile = 0;
    bool adaptiveDelay = false;  // host: size input delay from the link and adapt it during play
    std::vector<std::string> names;
    std::map<std::string, std::vector<uint8_t>> nandFiles;  // NAND path -> bytes
};""",
            "netplay_lobby.h Plan adaptiveDelay",
        )
        _write(lobby_h, text)

    lobby = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = _read(lobby)
    if "LAN stability: acknowledged room start" not in text:
        text = _replace_once(
            text,
            """    kReady = 10,
    kGo = 11,
};""",
            """    kReady = 10,
    kGo = 11,
    kGoAck = 12,  // LAN stability: acknowledged room start
};""",
            "kGoAck enum",
        )
        text = _replace_once(
            text,
            """    std::vector<bool> chunks;
    bool started = false;
    bool ready = false;
    Clock::time_point lastRound{};
    Clock::time_point lastStart{};
};""",
            """    std::vector<bool> chunks;
    bool started = false;
    bool ready = false;
    bool ackedGo = false;
    Clock::time_point lastRound{};
    Clock::time_point lastStart{};
    Clock::time_point lastGoSent{};
};""",
            "HostMember start fields",
        )
        text = _replace_once(
            text,
            """    std::vector<uint32_t> joinHostIps;
    uint32_t nonce = 0;""",
            """    std::vector<uint32_t> joinHostIps;
    std::vector<Netplay::Address> joinCandidates;
    size_t joinCandidateIndex = 0;
    uint32_t nonce = 0;""",
            "State join candidates",
        )
        text = _replace_once(
            text,
            """    if (type == kLeave) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: %s left the room\\n", member->name.c_str());
        s.members.erase(member);
        for (const auto& m : s.members) {
            Send(s, m.address, kState, s.roomId, StateBody(s));
        }
        return;
    }
    if (type == kKeepAlive) {""",
            """    if (type == kLeave) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: %s left the room\\n", member->name.c_str());
        s.members.erase(member);
        for (const auto& m : s.members) {
            Send(s, m.address, kState, s.roomId, StateBody(s));
        }
        return;
    }
    if (type == kGoAck) {
        if (s.phase == Phase::Restarting && !member->ackedGo) {
            member->ackedGo = true;
            RT_LOGF(RT_TAG_RUNTIME, "netplay: %s acknowledged the start\\n", member->name.c_str());
        }
        return;
    }
    if (type == kKeepAlive) {""",
            "kGoAck host handling",
        )
        text = _replace_once(
            text,
            """        if (phase >= static_cast<uint8_t>(Phase::Starting)) {
            member->started = true;
            for (size_t i = 0; i < member->chunks.size(); ++i) {
                member->chunks[i] = i / 32 < bits.size() && (bits[i / 32] >> (i % 32)) & 1u;
            }
        }""",
            """        if (phase >= static_cast<uint8_t>(Phase::Starting)) {
            member->started = true;
            for (size_t i = 0; i < member->chunks.size(); ++i) {
                member->chunks[i] = i / 32 < bits.size() && (bits[i / 32] >> (i % 32)) & 1u;
            }
        }""",
            "keepalive progress",
        )
        old_start_block = """    if (s.phase == Phase::Starting) {
        bool allReady = true;
        for (auto& m : s.members) {
            if (!m.started && now - m.lastStart > 200ms) {
                m.lastStart = now;
                Send(s, m.address, kStart, s.roomId, StartBody(s, m));
            }
            // What it still lacks, at most every 120 ms (its acknowledgements come every 100 ms).
            if (!m.started || now - m.lastRound < 120ms) {
                allReady = allReady && m.ready;
                continue;
            }
            m.lastRound = now;
            for (size_t i = 0; i < m.chunks.size(); ++i) {
                if (m.chunks[i]) {
                    continue;
                }
                Writer w;
                w.U32(static_cast<uint32_t>(i * kChunk));
                const size_t n = std::min(kChunk, s.blob.size() - i * kChunk);
                w.U16(static_cast<uint16_t>(n));
                w.Raw(s.blob.data() + i * kChunk, n);
                Send(s, m.address, kData, s.roomId, w.data);
            }
            allReady = allReady && m.ready;
        }
        if (allReady) {
            s.phase = Phase::Restarting;
            s.goAt = now;
            s.goSent = 0;
            RT_LOGF(RT_TAG_RUNTIME, "netplay: everyone is ready; restarting into session %llu\\n",
                    static_cast<unsigned long long>(s.plan.sessionId));
        } else if (now - s.startedAt > 20s) {
            s.phase = Phase::Hosting;
            s.message = "A player didn't answer. Try starting again.";
            for (auto& m : s.members) {
                m.started = m.ready = false;
            }
        }
    }
    if (s.phase == Phase::Restarting && s.goSent < 10 && now - s.goAt >= std::chrono::milliseconds(60 * s.goSent)) {
        for (const auto& m : s.members) {
            Send(s, m.address, kGo, s.roomId);
        }
        if (++s.goSent == 10) {
            s.planReady = true;
        }
    }"""
        new_start_block = """    if (s.phase == Phase::Starting) {
        bool allReady = true;
        bool abort = false;
        std::string stalledName;
        size_t chunksNeeded = 0;
        size_t chunksHave = 0;
        for (auto& m : s.members) {
            if (!m.started && now - m.lastStart > 200ms) {
                m.lastStart = now;
                Send(s, m.address, kStart, s.roomId, StartBody(s, m));
            }
            if (!m.ready && now - m.lastHeard > kTimeout) {
                abort = true;
                stalledName = m.name;
                break;
            }
            allReady = allReady && m.ready;
            chunksNeeded += m.chunks.size();
            for (bool have : m.chunks) {
                chunksHave += have ? 1u : 0u;
            }
            // What it still lacks, at most every 120 ms (its acknowledgements come every 100 ms).
            if (!m.started || now - m.lastRound < 120ms) {
                continue;
            }
            m.lastRound = now;
            for (size_t i = 0; i < m.chunks.size(); ++i) {
                if (m.chunks[i]) {
                    continue;
                }
                Writer w;
                w.U32(static_cast<uint32_t>(i * kChunk));
                const size_t n = std::min(kChunk, s.blob.size() - i * kChunk);
                w.U16(static_cast<uint16_t>(n));
                w.Raw(s.blob.data() + i * kChunk, n);
                Send(s, m.address, kData, s.roomId, w.data);
            }
        }
        if (abort) {
            s.phase = Phase::Hosting;
            s.message = stalledName + " stopped answering. Try starting again.";
            for (auto& m : s.members) {
                m.started = m.ready = false;
            }
            RT_LOGF(RT_TAG_RUNTIME, "netplay: start cancelled: a player stopped answering\\n");
        } else if (allReady) {
            s.phase = Phase::Restarting;
            s.goAt = now;
            s.goSent = 0;
            s.message = "Everyone is ready. Starting...";
            for (auto& m : s.members) {
                m.ackedGo = false;
                m.lastGoSent = {};
            }
            RT_LOGF(RT_TAG_RUNTIME, "netplay: everyone is ready; restarting into session %llu\\n",
                    static_cast<unsigned long long>(s.plan.sessionId));
        } else if (now - s.startedAt > 30s) {
            s.phase = Phase::Hosting;
            s.message = "A player didn't answer. Try starting again.";
            for (auto& m : s.members) {
                m.started = m.ready = false;
            }
        } else {
            static Clock::time_point lastProgressLog{};
            if (now - lastProgressLog > 2s) {
                lastProgressLog = now;
                const int pct = chunksNeeded == 0 ? 100 : static_cast<int>((chunksHave * 100) / chunksNeeded);
                s.message = "Sending your save to everyone... " + std::to_string(pct) + "%";
                RT_LOGF(RT_TAG_RUNTIME, "netplay: save transfer %d%% (%zu/%zu chunks)\\n", pct, chunksHave,
                        chunksNeeded);
            }
        }
    }
    if (s.phase == Phase::Restarting) {
        bool allAcked = true;
        for (auto& m : s.members) {
            if (m.ackedGo) {
                continue;
            }
            allAcked = false;
            if (now - m.lastGoSent >= 60ms) {
                m.lastGoSent = now;
                Send(s, m.address, kGo, s.roomId);
            }
        }
        if (!s.planReady) {
            if (allAcked) {
                s.planReady = true;
                s.message = "Starting...";
                RT_LOGF(RT_TAG_RUNTIME, "netplay: every player acknowledged the start\\n");
            } else if (now - s.goAt > 5s) {
                // Never let one vanished device hold the whole room: start, and let the missing
                // device's own room timeout take it back out.
                s.planReady = true;
                RT_LOGF(RT_TAG_RUNTIME, "netplay: starting without an acknowledgement from every player\\n");
            }
        }
    }"""
        text = _replace_once(text, old_start_block, new_start_block, "HostTick starting/restarting")
        text = _replace_once(
            text,
            """void JoinLocked(State& s, const FoundRoom& room) {
    s.hostAddress = room.address;
    s.joinRoomId = room.room.id;
    s.joinHostIps = room.hostIps;""",
            """void JoinLocked(State& s, const FoundRoom& room) {
    s.hostAddress = room.address;
    s.joinRoomId = room.room.id;
    s.joinHostIps = room.hostIps;
    s.joinCandidates.clear();
    s.joinCandidates.push_back(room.address);
    for (const uint32_t ip : room.hostIps) {
        const Netplay::Address candidate{ip, Netplay::kDefaultPort};
        if (candidate.Valid() &&
            std::find(s.joinCandidates.begin(), s.joinCandidates.end(), candidate) == s.joinCandidates.end()) {
            s.joinCandidates.push_back(candidate);
        }
    }
    s.joinCandidateIndex = 0;""",
            "JoinLocked candidates",
        )
        text = _replace_once(
            text,
            """        std::memcpy(s.blob.data() + offset, r.p + r.pos, size);
        s.received[offset / kChunk] = true;
        return;
    }
    if (type == kGo && s.phase == Phase::Starting && s.memberReady) {
        s.phase = Phase::Restarting;
        s.planReady = true;
        return;
    }""",
            """        std::memcpy(s.blob.data() + offset, r.p + r.pos, size);
        s.received[offset / kChunk] = true;
        size_t got = 0;
        for (bool have : s.received) {
            got += have ? 1u : 0u;
        }
        const int pct = s.received.empty() ? 100 : static_cast<int>((got * 100) / s.received.size());
        s.message = "Getting the host's save... " + std::to_string(pct) + "%";
        return;
    }
    if (type == kGo && s.phase == Phase::Starting && s.memberReady) {
        s.phase = Phase::Restarting;
        s.goAt = Clock::now();
        s.message = "Starting...";
        RT_LOGF(RT_TAG_RUNTIME, "netplay: host is starting the session\\n");
        return;
    }""",
            "member save progress and kGo",
        )
        old_join_tick = """    if (s.phase == Phase::Joining && now - lastSend > 500ms) {
        lastSend = now;
        Writer w;
        w.Str(Netplay::DeviceName());
        w.U32(s.nonce);
        Send(s, s.hostAddress, kJoin, s.joinRoomId, w.data);
        if (now - s.startedAt > kTimeout) {
            s.phase = Phase::Failed;
            s.message = "The room didn't answer.";
        }
        return;
    }
    if (s.phase == Phase::InRoom || s.phase == Phase::Starting) {"""
        new_join_tick = """    if (s.phase == Phase::Joining && now - lastSend > 500ms) {
        lastSend = now;
        if (s.joinCandidates.size() > 1 &&
            now - s.startedAt > 1.5s * static_cast<int>(s.joinCandidateIndex + 1)) {
            s.joinCandidateIndex = (s.joinCandidateIndex + 1) % s.joinCandidates.size();
            s.hostAddress = s.joinCandidates[s.joinCandidateIndex];
            RT_LOGF(RT_TAG_RUNTIME, "netplay: trying host address %s\\n", Netplay::ToString(s.hostAddress).c_str());
        }
        Writer w;
        w.Str(Netplay::DeviceName());
        w.U32(s.nonce);
        Send(s, s.hostAddress, kJoin, s.joinRoomId, w.data);
        if (now - s.startedAt > kTimeout) {
            s.phase = Phase::Failed;
            s.message = "The room didn't answer.";
        }
        return;
    }
    if (s.phase == Phase::Restarting) {
        static Clock::time_point lastAck{};
        if (now - lastAck > 40ms) {
            lastAck = now;
            Send(s, s.hostAddress, kGoAck, s.joinRoomId);
        }
        if (now - s.goAt >= 180ms) {
            s.planReady = true;
        }
        return;
    }
    if (s.phase == Phase::InRoom || s.phase == Phase::Starting) {"""
        text = _replace_once(text, old_join_tick, new_join_tick, "member joining/restarting tick")
        text = _replace_once(
            text,
            """    s.joinRoomId = 0;
    s.members.clear();""",
            """    s.joinRoomId = 0;
    s.joinCandidates.clear();
    s.joinCandidateIndex = 0;
    s.members.clear();""",
            "StopLocked join candidates",
        )
        text = _replace_once(
            text,
            """        s.members[i].chunks.assign((blob.size() + kChunk - 1) / kChunk, false);
        s.members[i].started = s.members[i].ready = false;""",
            """        s.members[i].chunks.assign((blob.size() + kChunk - 1) / kChunk, false);
        s.members[i].started = s.members[i].ready = false;
        s.members[i].ackedGo = false;""",
            "Start reset ack",
        )
        text = _replace_once(
            text,
            """    plan.inputDelay = InputDelayFrames(worstRtt, worstJitter, plan.players);
    if (const int32_t manual = RuntimeConfigFile::NetplayInputDelay(); manual > 0) {
        plan.inputDelay = static_cast<uint32_t>(manual);
    }""",
            """    plan.inputDelay = InputDelayFrames(worstRtt, worstJitter, plan.players);
    plan.adaptiveDelay = RuntimeConfigFile::NetplayInputDelay() <= 0;
    if (const int32_t manual = RuntimeConfigFile::NetplayInputDelay(); manual > 0) {
        plan.inputDelay = static_cast<uint32_t>(manual);
    }""",
            "Start adaptiveDelay",
        )
        text = _replace_once(
            text,
            """            RuntimeConfigFile::NetplayInputDelay() > 0 ? ", set by hand" : "");""",
            """            RuntimeConfigFile::NetplayInputDelay() > 0 ? ", set by hand" : ", adapts during play");""",
            "Start log text",
        )
        _write(lobby, text)

    start = repo / "runtime/src/netplay/netplay_start.cpp"
    text = _read(start)
    if "bool RestartProcess()" not in text:
        old_restart_fn_start = text.index("[[noreturn]] void RestartProcess() {")
        old_restart_fn_end = text.index("\n}\n\n} // namespace", old_restart_fn_start) + 3
        new_restart_fn = """bool RestartProcess() {
#if defined(_WIN32)
    wchar_t exe[MAX_PATH] = {};
    if (GetModuleFileNameW(nullptr, exe, MAX_PATH) == 0) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: could not find this program to restart (error %lu)\\n", GetLastError());
        return false;
    }
    std::wstring command = L"\\"" + std::wstring(exe) + L"\\"";
    STARTUPINFOW si{};
    si.cb = sizeof(si);
    PROCESS_INFORMATION pi{};
    if (!CreateProcessW(exe, command.data(), nullptr, nullptr, FALSE, 0, nullptr, nullptr, &si, &pi)) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: could not start the game again (error %lu)\\n", GetLastError());
        return false;
    }
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    TerminateProcess(GetCurrentProcess(), 0);
    return false;
#elif defined(__ANDROID__)
    if (AndroidBridge::RestartGame()) {
        std::_Exit(0);
    }
    RT_LOGF(RT_TAG_RUNTIME, "netplay: could not restart the Android activity\\n");
    return false;
#elif defined(__linux__)
    // Desktop Linux: the same program again, in this process's place. execv keeps open descriptors,
    // so close them-on-exec first: nothing from the lobby may survive, or the session cannot bind
    // port 52130. If execv fails, return so the caller can report the real error instead of dying.
    char exe[4096] = {};
    const ssize_t length = readlink("/proc/self/exe", exe, sizeof(exe) - 1);
    if (length <= 0) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: could not find this program to restart\\n");
        return false;
    }
    EndProcessTranscript();
    std::vector<int> descriptors;
    std::error_code ec;
    for (std::filesystem::directory_iterator it("/proc/self/fd", ec), end; !ec && it != end; it.increment(ec)) {
        const int fd = std::atoi(it->path().filename().c_str());
        if (fd > 2) {
            descriptors.push_back(fd);
        }
    }
    for (const int fd : descriptors) {
        fcntl(fd, F_SETFD, fcntl(fd, F_GETFD) | FD_CLOEXEC);
    }
    char* const argv[] = {exe, nullptr};
    execv(exe, argv);
    RT_LOGF(RT_TAG_RUNTIME, "netplay: could not start the game again\\n");
    return false;
#elif defined(__APPLE__)
    // macOS: the same program again in this process's place. There is no /proc, so every descriptor
    // from 3 up is marked close-on-exec instead: the lobby's LAN socket must not survive. The test
    // driver's variable is dropped so a scripted lobby run does not open a second room after restart.
    char exe[PATH_MAX] = {};
    uint32_t exeSize = sizeof(exe);
    if (_NSGetExecutablePath(exe, &exeSize) != 0) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: could not find this program to restart\\n");
        return false;
    }
    EndProcessTranscript();
    for (int fd = 3; fd < 512; ++fd) {
        fcntl(fd, F_SETFD, fcntl(fd, F_GETFD) | FD_CLOEXEC);
    }
    unsetenv("NSMBW_LOBBY_TEST");
    char* const argv[] = {exe, nullptr};
    execv(exe, argv);
    RT_LOGF(RT_TAG_RUNTIME, "netplay: could not start the game again\\n");
    return false;
#else
    RT_LOGF(RT_TAG_RUNTIME, "netplay: restarting the game is not supported on this platform\\n");
    return false;
#endif
}"""
        text = text[:old_restart_fn_start] + new_restart_fn + text[old_restart_fn_end:]
        text = _replace_once(
            text,
            """    session << "delay=" << plan.inputDelay << "\\n";
    session << "host=" << plan.host << "\\n";""",
            """    session << "delay=" << plan.inputDelay << "\\n";
    session << "auto=" << (plan.adaptiveDelay ? 1 : 0) << "\\n";
    session << "host=" << plan.host << "\\n";""",
            "session auto line",
        )
        text = _replace_once(
            text,
            """    RT_LOGF(RT_TAG_RUNTIME, "netplay: restarting into session %llu as player %u of %u\\n",
            static_cast<unsigned long long>(plan.sessionId), plan.localSlot + 1, plan.players);
    WindowPlacementPersistence::Flush(true);
    RestartProcess();
}""",
            """    RT_LOGF(RT_TAG_RUNTIME, "netplay: restarting into session %llu as player %u of %u\\n",
            static_cast<unsigned long long>(plan.sessionId), plan.localSlot + 1, plan.players);
    WindowPlacementPersistence::Flush(true);
    if (!RestartProcess()) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: restarting into the session failed\\n");
        return false;
    }
    return true;
}""",
            "Restart failure return",
        )
        text = _replace_once(
            text,
            """void EndSession() {
    PrepareToLeave();
    WindowPlacementPersistence::Flush(true);
    RestartProcess();
}""",
            """void EndSession() {
    PrepareToLeave();
    WindowPlacementPersistence::Flush(true);
    if (!RestartProcess()) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: restarting after the session failed\\n");
    }
}""",
            "EndSession restart error log",
        )
        text = _replace_once(
            text,
            """    config.inputDelay = static_cast<uint32_t>(std::atoi(values["delay"].c_str()));
    config.host = values["host"];""",
            """    config.inputDelay = static_cast<uint32_t>(std::atoi(values["delay"].c_str()));
    config.adaptiveDelay = values["auto"] == "1";
    config.host = values["host"];""",
            "TakePendingSession auto",
        )
        text = _replace_once(
            text,
            """void PrepareToLeave() {
    // The host keeps what was played: the session's save goes back over the player's own.""",
            """void PrepareToLeave() {
    NetplaySession::Shutdown();  // say goodbye to the other players before the process goes away
    // The host keeps what was played: the session's save goes back over the player's own.""",
            "PrepareToLeave shutdown",
        )
        _write(start, text)
        report.append("LAN start: reliable start acknowledgement, transfer progress/timeouts, restart errors")

    ui = repo / "runtime/src/netplay/netplay_ui.cpp"
    text = _read(ui)
    if "g_ui.restarting = true;\n            NetplayLobby::Stop();" not in text:
        text = _replace_once(
            text,
            """        if (NetplayLobby::TakePlan(plan)) {
            g_ui.restarting = true;
            NetplayStart::Restart(plan);
        }""",
            """        if (NetplayLobby::TakePlan(plan)) {
            g_ui.restarting = true;
            NetplayLobby::Stop();
            if (!NetplayStart::Restart(plan)) {
                RT_LOGF(RT_TAG_RUNTIME, "netplay test: could not restart into the session\\n");
            }
        }""",
            "test driver restart stop",
        )
        text = _replace_once(
            text,
            """    if (lobby.phase == Phase::Restarting && !g_ui.restarting) {
        NetplayLobby::Plan plan;
        if (NetplayLobby::TakePlan(plan)) {
            g_ui.restarting = true;
            if (!NetplayStart::Restart(plan)) {
                g_ui.restarting = false;
                NetplayLobby::Stop();
                ShowMessage("Couldn't start the session on this device.", Screen::Lan);
            }
        }
    }""",
            """    if (lobby.phase == Phase::Restarting && !g_ui.restarting) {
        NetplayLobby::Plan plan;
        if (NetplayLobby::TakePlan(plan)) {
            g_ui.restarting = true;
            NetplayLobby::Stop();  // release the lobby socket before the process is replaced
            if (!NetplayStart::Restart(plan)) {
                g_ui.restarting = false;
                ShowMessage("Couldn't start the session on this device.", Screen::Lan);
            }
        }
    }""",
            "ui restart stop",
        )
        _write(ui, text)


def patch_session(repo: pathlib.Path, report: list[str]) -> None:
    """Adaptive input delay, clean leave/end handling and desync diagnostics for the session."""
    header = repo / "runtime/include/netplay_session.h"
    text = _read(header)
    if "bool adaptiveDelay = false;" not in text:
        text = _replace_once(
            text,
            """    bool autopilot = false;
    int saveFile = 0;
};""",
            """    bool autopilot = false;
    int saveFile = 0;
    bool adaptiveDelay = false;  // host may adjust inputDelay from measured stalls/jitter during play
};""",
            "netplay_session.h Config adaptiveDelay",
        )
        text = _replace_once(
            text,
            """    uint32_t desyncFrame = 0;  // first frame two devices disagreed on, 0 = none
    int lostSlot = -1;         // a player whose device stopped answering, -1 = none
    uint32_t pingMs[4] = {};   // round trip to each slot (host <-> client)
};""",
            """    uint32_t desyncFrame = 0;  // first frame two devices disagreed on, 0 = none
    int desyncSlot = -1;       // slot whose data disagreed, -1 = unknown
    bool adaptiveDelay = false;
    int lostSlot = -1;         // a player whose device stopped answering or left, -1 = none
    uint32_t pingMs[4] = {};   // round trip to each slot (host <-> client)
};""",
            "netplay_session.h Status fields",
        )
        text = _replace_once(
            text,
            """using StallHandler = void (*)();
void SetStallHandler(StallHandler handler);""",
            """using StallHandler = void (*)();
void SetStallHandler(StallHandler handler);

// Sends a clean leave to the other devices and stops the session network thread. Called before the
// process restarts out of a session (EndSession / PrepareToLeave).
void Shutdown();""",
            "netplay_session.h Shutdown declaration",
        )
        _write(header, text)

    impl = repo / "runtime/src/netplay/netplay_session.cpp"
    text = _read(impl)
    if "LAN stability: adaptive delay" in text:
        return

    text = _replace_once(
        text,
        "constexpr uint8_t kVersion = 2;  // 2: Exit Course in uncleared courses (hle/pause_exit.cpp)",
        "constexpr uint8_t kVersion = 3;  // 3: LAN stability inputs (adaptive delay + stall reports)",
        "session packet version",
    )
    text = _replace_once(
        text,
        "constexpr uint32_t kHashSlices = 64;     // one slice of guest memory fingerprinted per frame\nconstexpr size_t kMaxPacket = 1400;",
        """constexpr uint32_t kHashSlices = 64;     // one slice of guest memory fingerprinted per frame
constexpr size_t kMaxPacket = 1400;
// LAN stability: adaptive delay sizing. The window matches roughly 1.5 s at 59.94 Hz; the lead
// gives every client many input packets to see a schedule before the agreed sample frame.
constexpr uint32_t kStatWindowFrames = 90;
constexpr uint32_t kDelayLeadFrames = 90;
constexpr uint32_t kMinDelay = 2;
constexpr uint32_t kMaxDelay = 20;""",
        "session stability constants",
    )
    text = _replace_once(
        text,
        """    uint32_t rttMs = 0;
    Clock::time_point lastSent{};
};""",
        """    uint32_t rttMs = 0;
    uint32_t rttMinWindow = 0xFFFFFFFFu;
    uint32_t rttMaxWindow = 0;
    uint32_t rttWindowSamples = 0;
    uint32_t reportedStalls = 0;
    uint32_t reportedMaxWaitMs = 0;
    Clock::time_point lastSent{};
};""",
        "RemoteState stats fields",
    )
    text = _replace_once(
        text,
        """    uint32_t latestHashFrame = kNone;
    uint32_t desyncFrame = 0;
    uint32_t frame = 0;
    int waitingFor = -1;
    Clock::time_point waitStart{};
    int lostSlot = -1;
    std::atomic<bool> stop{false};""",
        """    uint32_t latestHashFrame = kNone;
    uint32_t desyncFrame = 0;
    int desyncSlot = -1;
    bool ignoreDesync = false;
    bool loggedDesync = false;
    uint32_t frame = 0;
    int waitingFor = -1;
    Clock::time_point waitStart{};
    int lostSlot = -1;
    // LAN stability: adaptive delay schedule and statistics.
    uint32_t currentDelay = 0;
    uint32_t pendingDelay = 0;
    uint32_t pendingDelayFrame = 0;
    uint32_t skipSampleUntil = 0;
    uint32_t lastOwnTarget = kNone;
    uint32_t statWindowFrames = 0;
    uint32_t recentStalls = 0;
    uint32_t recentMaxWaitMs = 0;
    uint32_t stableWindows = 0;
    uint32_t delayCooldownFrames = 0;
    bool shutdown = false;
    std::atomic<bool> stop{false};""",
        "Session stability fields",
    )
    text = _replace_once(
        text,
        """        if (w.overflow) {
            w.overflow = false;
            w.size = blockStart;
            break;
        }""",
        """        if (w.overflow || w.size > kMaxPacket - 96) {
            w.overflow = false;
            w.size = blockStart;
            break;
        }""",
        "input block tail reserve",
    )
    text = _replace_once(
        text,
        """    w.U32(s.desyncFrame);
    if (!w.overflow) {
        s.socket.SendTo(remote.address, w.data, w.size);
        remote.lastSent = Clock::now();
    }""",
        """    w.U32(s.desyncFrame);
    // LAN stability: adaptive delay schedule, receiver stall metrics.
    w.U8(static_cast<uint8_t>(s.pendingDelay));
    w.U32(s.pendingDelayFrame);
    w.U32(s.recentStalls);
    w.U32(s.recentMaxWaitMs);
    if (!w.overflow) {
        s.socket.SendTo(remote.address, w.data, w.size);
        remote.lastSent = Clock::now();
    }""",
        "input packet tail",
    )
    text = _replace_once(
        text,
        """void NoteHash(Session& s, uint32_t frame, uint64_t hash, int fromSlot) {
    if (frame == kNone || s.hashFrames[frame % kRing] != frame) {
        return;  // not computed here yet (or too old to compare)
    }
    if (s.hashes[frame % kRing] != hash && (s.desyncFrame == 0 || frame < s.desyncFrame)) {
        s.desyncFrame = frame == 0 ? 1 : frame;
        RT_LOGF(RT_TAG_RUNTIME, "netplay: DESYNC - player %d's memory differs from ours at frame %u\\n", fromSlot + 1,
                frame);
    }
}""",
        """void NoteHash(Session& s, uint32_t frame, uint64_t hash, int fromSlot) {
    if (frame == kNone || s.hashFrames[frame % kRing] != frame) {
        return;  // not computed here yet (or too old to compare)
    }
    if (s.hashes[frame % kRing] != hash && (s.desyncFrame == 0 || frame < s.desyncFrame)) {
        const uint32_t at = frame == 0 ? 1 : frame;
        const uint64_t mine = s.hashes[frame % kRing];
        if (s.ignoreDesync) {
            if (!s.loggedDesync) {
                s.loggedDesync = true;
                RT_LOGF(RT_TAG_RUNTIME,
                        "netplay: DESYNC ignored (test) - player %d differs at frame %u (local %016llx, theirs %016llx)\\n",
                        fromSlot + 1, at, static_cast<unsigned long long>(mine),
                        static_cast<unsigned long long>(hash));
            }
            return;
        }
        s.desyncFrame = at;
        s.desyncSlot = fromSlot;
        RT_LOGF(RT_TAG_RUNTIME,
                "netplay: DESYNC - player %d's memory differs from ours at frame %u (local %016llx, theirs %016llx)\\n",
                fromSlot + 1, at, static_cast<unsigned long long>(mine), static_cast<unsigned long long>(hash));
    }
}""",
        "NoteHash diagnostics",
    )
    text = _replace_once(
        text,
        """    if (type == kBye) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: player %u left\\n", fromSlot + 1);
        return;
    }""",
        """    if (type == kBye) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: player %u left the session\\n", fromSlot + 1);
        if (s.lostSlot < 0) {
            s.lostSlot = s.IsHost() ? fromSlot : 0;
            s.inputArrived.notify_all();
        }
        if (s.IsHost()) {
            // End the session cleanly for the remaining players instead of leaving them waiting for
            // inputs from someone who is already gone.
            for (int slot = 1; slot < s.config.playerCount; ++slot) {
                if (slot == fromSlot) {
                    continue;
                }
                RemoteState& r = s.remotes[slot];
                if (!r.address.Valid()) {
                    continue;
                }
                Writer w;
                WriteHeader(w, s, kBye);
                for (int i = 0; i < 3; ++i) {
                    s.socket.SendTo(r.address, w.data, w.size);
                }
            }
        }
        return;
    }""",
        "bye handling",
    )
    text = _replace_once(
        text,
        """    const uint32_t echoDelay = r.U32();
    const uint32_t reportedDesync = r.U32();
    if (r.bad) {
        return;
    }
    NoteHash(s, hashFrame, hash, fromSlot);
    if (!s.IsHost() && reportedDesync != 0 && s.desyncFrame == 0) {
        s.desyncFrame = reportedDesync;
        RT_LOGF(RT_TAG_RUNTIME, "netplay: DESYNC reported by the host at frame %u\\n", reportedDesync);
    }
    remote.theirTimeMs = theirTime;
    remote.theirTimeAt = Clock::now();
    if (echo != 0) {
        const uint32_t now = s.NowMs();
        if (now >= echo + echoDelay) {
            remote.rttMs = now - echo - echoDelay;
        }
    }""",
        """    const uint32_t echoDelay = r.U32();
    const uint32_t reportedDesync = r.U32();
    const uint8_t scheduledDelay = r.U8();
    const uint32_t scheduledDelayFrame = r.U32();
    const uint32_t reportedStalls = r.U32();
    const uint32_t reportedMaxWait = r.U32();
    if (r.bad) {
        return;
    }
    NoteHash(s, hashFrame, hash, fromSlot);
    if (!s.IsHost() && reportedDesync != 0 && s.desyncFrame == 0) {
        if (s.ignoreDesync) {
            if (!s.loggedDesync) {
                s.loggedDesync = true;
                RT_LOGF(RT_TAG_RUNTIME, "netplay: DESYNC ignored (test), host reported frame %u\\n", reportedDesync);
            }
        } else {
            s.desyncFrame = reportedDesync;
            s.desyncSlot = 0;
            RT_LOGF(RT_TAG_RUNTIME, "netplay: DESYNC reported by the host at frame %u\\n", reportedDesync);
        }
    }
    // LAN stability: the host publishes a pending schedule; clients apply it at the agreed frame.
    if (!s.IsHost() && scheduledDelay != 0) {
        if (s.pendingDelay == 0 && scheduledDelay != s.currentDelay) {
            if (scheduledDelayFrame > s.frame + 4) {
                s.pendingDelay = scheduledDelay;
                s.pendingDelayFrame = scheduledDelayFrame;
                RT_LOGF(RT_TAG_RUNTIME, "netplay: host scheduled input delay %u -> %u frames at frame %u\\n",
                        s.currentDelay, s.pendingDelay, scheduledDelayFrame);
            } else {
                RT_LOGF(RT_TAG_RUNTIME, "netplay: missed input delay change to %u at frame %u (now %u)\\n",
                        scheduledDelay, scheduledDelayFrame, s.frame);
            }
        }
    }
    remote.reportedStalls = std::max(remote.reportedStalls, reportedStalls);
    remote.reportedMaxWaitMs = std::max(remote.reportedMaxWaitMs, reportedMaxWait);
    remote.theirTimeMs = theirTime;
    remote.theirTimeAt = Clock::now();
    if (echo != 0) {
        const uint32_t now = s.NowMs();
        if (now >= echo + echoDelay) {
            const uint32_t sample = now - echo - echoDelay;
            remote.rttMs = sample;
            remote.rttMinWindow = std::min(remote.rttMinWindow, sample);
            remote.rttMaxWindow = std::max(remote.rttMaxWindow, sample);
            ++remote.rttWindowSamples;
        }
    }""",
        "packet tail parse and schedule",
    )
    helper = """// LAN stability: the same sizing rule the lobby uses, applied from live session measurements.
static uint32_t EstimatedDelay(uint32_t worstRttMs, uint32_t jitterMs, uint32_t players) {
    constexpr double kFrameMs = 1000.0 / 59.94;
    const double oneWayMs = worstRttMs * 0.5;
    const double pathMs = players > 2 ? oneWayMs * 2.0 : oneWayMs;
    const int frames = static_cast<int>(std::ceil((pathMs + static_cast<double>(jitterMs) + 8.0) / kFrameMs)) + 1;
    return std::clamp(static_cast<uint32_t>(frames), kMinDelay, kMaxDelay);
}

void FrameSource(uint32_t retrace, FrameInput::Frame& frame) {"""
    text = _replace_once(
        text,
        "void FrameSource(uint32_t retrace, FrameInput::Frame& frame) {",
        helper,
        "EstimatedDelay helper",
    )
    old_frame_prologue = """    Session& s = *g_session;

    // This frame's memory, as every device sees it at this same point.
    AxDspHle::JoinMixWorker();
    const uint64_t hash = HashSlice(retrace);

    const FrameInput::Frame local = FrameInput::SampleLocal();
    InputRecord mine;
    mine.connected = local[0].connected;
    mine.kind = KindCode(local[0].kind);
    mine.sample = local[0].sample;
    mine.sample.hold &= ~static_cast<uint32_t>(kWpadHome);  // the HOME Menu would pause one device only
    if (!mine.connected) {
        mine = Neutral();  // a player always has a remote in the session
    }

    std::unique_lock<std::mutex> lock(s.mutex);
    s.frame = retrace;
    s.hashes[retrace % kRing] = hash;
    s.hashFrames[retrace % kRing] = retrace;
    s.latestHashFrame = retrace;
    SlotState& own = s.slots[s.config.localSlot];
    if (own.contiguous == kNone) {
        own.contiguous = s.config.inputDelay - 1;  // frames below the delay are implicit
    }
    own.Put(retrace + s.config.inputDelay, mine);
    SendAllLocked(s);"""
    new_frame_prologue = """    Session& s = *g_session;

    // A desynced lockstep must not keep running divergent simulations. Hold the frame here while
    // the UI shows the diagnostic modal; the stall handler keeps presenting it until EndSession.
    for (;;) {
        {
            std::unique_lock<std::mutex> lock(s.mutex);
            if (s.desyncFrame == 0) {
                break;
            }
        }
        if (g_stallHandler != nullptr) {
            g_stallHandler();
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(16));
    }

    // This frame's memory, as every device sees it at this same point.
    AxDspHle::JoinMixWorker();
    const uint64_t hash = HashSlice(retrace);

    const FrameInput::Frame local = FrameInput::SampleLocal();
    InputRecord mine;
    mine.connected = local[0].connected;
    mine.kind = KindCode(local[0].kind);
    mine.sample = local[0].sample;
    mine.sample.hold &= ~static_cast<uint32_t>(kWpadHome);  // the HOME Menu would pause one device only
    if (!mine.connected) {
        mine = Neutral();  // a player always has a remote in the session
    }

    std::unique_lock<std::mutex> lock(s.mutex);
    s.frame = retrace;
    s.hashes[retrace % kRing] = hash;
    s.hashFrames[retrace % kRing] = retrace;
    s.latestHashFrame = retrace;
    SlotState& own = s.slots[s.config.localSlot];
    if (own.contiguous == kNone) {
        own.contiguous = s.config.inputDelay - 1;  // frames below the delay are implicit
    }

    // LAN stability: apply a host-announced input-delay change exactly at the agreed sample frame.
    // Every device makes the same transition. Increasing the delay fills the gap with the last
    // repeated input so the timeline stays gap-free; decreasing it drops samples whose target frames
    // the old, further-ahead buffer has already supplied, so no sent input is overwritten.
    if (s.pendingDelay != 0 && retrace >= s.pendingDelayFrame) {
        const uint32_t oldDelay = s.currentDelay;
        const uint32_t newDelay = s.pendingDelay;
        const uint32_t switchFrame = s.pendingDelayFrame;
        s.currentDelay = newDelay;
        s.pendingDelay = 0;
        s.pendingDelayFrame = 0;
        if (newDelay > oldDelay && s.lastOwnTarget != kNone) {
            const uint32_t target = retrace + newDelay;
            const InputRecord repeat = own.records[s.lastOwnTarget % kRing];
            for (uint32_t tf = s.lastOwnTarget + 1; tf < target; ++tf) {
                if (!own.Has(tf)) {
                    own.Put(tf, repeat);
                    s.lastOwnTarget = tf;
                }
            }
        } else if (newDelay < oldDelay) {
            s.skipSampleUntil = switchFrame + (oldDelay - newDelay);
        }
        RT_LOGF(RT_TAG_RUNTIME, "netplay: input delay %u -> %u frames at frame %u\\n", oldDelay, newDelay,
                switchFrame);
    }
    if (retrace >= s.skipSampleUntil) {
        const uint32_t target = retrace + s.currentDelay;
        if (!own.Has(target)) {
            own.Put(target, mine);
            s.lastOwnTarget = target;
        }
    }
    SendAllLocked(s);"""
    text = _replace_once(text, old_frame_prologue, new_frame_prologue, "FrameSource prologue")
    text = _replace_once(
        text,
        """        if (waitedFor > std::chrono::milliseconds(1000) && g_stallHandler != nullptr) {
            lock.unlock();
            g_stallHandler();
            lock.lock();
        }""",
        """        if ((waitedFor > std::chrono::milliseconds(1000) || s.lostSlot >= 0) && g_stallHandler != nullptr) {
            lock.unlock();
            g_stallHandler();
            lock.lock();
        }""",
        "stall handler during lost session",
    )
    text = _replace_once(
        text,
        """    s.waitingFor = -1;
    if (waited) {
        // Waiting for the network leaves the pacing anchor in the past, so the frames that follow
        // would run back to back to "catch up" with it. Resume from now instead: the session stays
        // in step without the visible burst.
        DetClock::ResetPacing();
    }
""",
        """    s.waitingFor = -1;
    if (waited) {
        // Waiting for the network leaves the pacing anchor in the past, so the frames that follow
        // would run back to back to "catch up" with it. Resume from now instead: the session stays
        // in step without the visible burst.
        DetClock::ResetPacing();
    }

    // LAN stability: measure stalls over a window and let the host adapt the input delay.
    if (waited) {
        const uint32_t waitedMs = static_cast<uint32_t>(
            std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now() - s.waitStart).count());
        ++s.recentStalls;
        s.recentMaxWaitMs = std::max(s.recentMaxWaitMs, waitedMs);
    }
    if (s.delayCooldownFrames > 0) {
        --s.delayCooldownFrames;
    }
    if (++s.statWindowFrames >= kStatWindowFrames) {
        s.statWindowFrames = 0;
        if (s.IsHost() && s.config.adaptiveDelay) {
            // The host combines its own waits with what each client reported: a client sees waits
            // caused by a host hitch, while the host sees waits caused by a slow client.
            uint32_t stalls = s.recentStalls;
            uint32_t maxWait = s.recentMaxWaitMs;
            uint32_t worstRtt = 0;
            uint32_t worstJitter = 0;
            for (int slot = 1; slot < s.config.playerCount; ++slot) {
                RemoteState& r = s.remotes[slot];
                stalls = std::max(stalls, r.reportedStalls);
                maxWait = std::max(maxWait, r.reportedMaxWaitMs);
                if (r.rttWindowSamples > 0) {
                    worstRtt = std::max(worstRtt, r.rttMaxWindow);
                    if (r.rttWindowSamples > 1 && r.rttMinWindow != 0xFFFFFFFFu) {
                        worstJitter = std::max(worstJitter, r.rttMaxWindow - r.rttMinWindow);
                    }
                }
            }
            const uint32_t estimate = EstimatedDelay(worstRtt, worstJitter, s.config.playerCount);
            uint32_t desired = s.currentDelay;
            if (stalls > 0) {
                s.stableWindows = 0;
                if (s.delayCooldownFrames == 0) {
                    const uint32_t step = (maxWait >= 100 || stalls >= 3) ? 2 : 1;
                    desired = std::clamp(std::max(estimate, s.currentDelay + step), kMinDelay, kMaxDelay);
                }
            } else if (s.currentDelay > std::max(kMinDelay, estimate + 1)) {
                ++s.stableWindows;
                if (s.stableWindows >= 3 && s.delayCooldownFrames == 0) {
                    desired = s.currentDelay - 1;
                    s.stableWindows = 0;
                }
            } else {
                s.stableWindows = 0;
            }
            if (desired != s.currentDelay && s.pendingDelay == 0) {
                s.pendingDelay = desired;
                s.pendingDelayFrame = retrace + kDelayLeadFrames;
                s.delayCooldownFrames = kStatWindowFrames;
                RT_LOGF(RT_TAG_RUNTIME,
                        "netplay: adaptive input delay %u -> %u frames at frame %u (stalls %u, max wait %u ms, "
                        "worst RTT %u ms, jitter %u ms, estimate %u)\\n",
                        s.currentDelay, desired, s.pendingDelayFrame, stalls, maxWait, worstRtt, worstJitter,
                        estimate);
            }
            for (int slot = 1; slot < s.config.playerCount; ++slot) {
                s.remotes[slot].rttMinWindow = 0xFFFFFFFFu;
                s.remotes[slot].rttMaxWindow = 0;
                s.remotes[slot].rttWindowSamples = 0;
                s.remotes[slot].reportedStalls = 0;
                s.remotes[slot].reportedMaxWaitMs = 0;
            }
        }
        s.recentStalls = 0;
        s.recentMaxWaitMs = 0;
    }
""",
        "adaptive delay evaluation",
    )
    text = _replace_once(
        text,
        """    config.autopilot = Field(text, "autopilot") == "1";
    config.saveFile = static_cast<int>(std::strtol(Field(text, "file").c_str(), nullptr, 10));""",
        """    config.autopilot = Field(text, "autopilot") == "1";
    config.adaptiveDelay = Field(text, "auto") == "1";
    config.saveFile = static_cast<int>(std::strtol(Field(text, "file").c_str(), nullptr, 10));""",
        "env adaptive parse",
    )
    text = _replace_once(
        text,
        """    auto* s = new Session();
    s->config = config;""",
        """    auto* s = new Session();
    s->config = config;
    s->currentDelay = config.inputDelay;
    if (const char* ignore = std::getenv("NSMBW_NETPLAY_DESYNC_IGNORE"); ignore != nullptr && std::string(ignore) == "1") {
        s->ignoreDesync = true;
    }""",
        "Start session init",
    )
    text = _replace_once(
        text,
        """    RT_LOGF(RT_TAG_RUNTIME,
            "netplay: session %llu, player %u of %u, input delay %u frames, UDP port %u%s%s\\n",
            static_cast<unsigned long long>(config.sessionId), config.localSlot + 1, config.playerCount,
            config.inputDelay, s->socket.LocalPort(), s->IsHost() ? "" : ", host ",
            s->IsHost() ? "" : Netplay::ToString(s->hostAddress).c_str());""",
        """    RT_LOGF(RT_TAG_RUNTIME,
            "netplay: session %llu, player %u of %u, input delay %u frames%s, UDP port %u%s%s\\n",
            static_cast<unsigned long long>(config.sessionId), config.localSlot + 1, config.playerCount,
            config.inputDelay, config.adaptiveDelay ? " (adaptive)" : "", s->socket.LocalPort(),
            s->IsHost() ? "" : ", host ", s->IsHost() ? "" : Netplay::ToString(s->hostAddress).c_str());""",
        "Start session log",
    )
    shutdown_impl = """void Shutdown() {
    if (g_session == nullptr) {
        return;
    }
    Session& s = *g_session;
    {
        std::lock_guard<std::mutex> lock(s.mutex);
        if (s.shutdown) {
            return;
        }
        s.shutdown = true;
        for (int slot = 0; slot < kMaxSlots; ++slot) {
            if (slot == s.config.localSlot) {
                continue;
            }
            RemoteState& r = s.remotes[slot];
            if (!r.address.Valid()) {
                continue;
            }
            Writer w;
            WriteHeader(w, s, kBye);
            for (int i = 0; i < 3; ++i) {
                s.socket.SendTo(r.address, w.data, w.size);
            }
        }
        s.stop.store(true, std::memory_order_relaxed);
        s.inputArrived.notify_all();
    }
    if (s.thread.joinable()) {
        s.thread.join();
    }
    s.socket.Close();
    g_active.store(false, std::memory_order_release);
}

Status GetStatus() {"""
    text = _replace_once(text, "Status GetStatus() {", shutdown_impl, "Shutdown implementation")
    text = _replace_once(
        text,
        """    status.desyncFrame = s.desyncFrame;
    status.lostSlot = s.lostSlot;
    status.inputDelay = s.config.inputDelay;""",
        """    status.desyncFrame = s.desyncFrame;
    status.desyncSlot = s.desyncSlot;
    status.adaptiveDelay = s.config.adaptiveDelay;
    status.lostSlot = s.lostSlot;
    status.inputDelay = s.currentDelay;""",
        "GetStatus fields",
    )
    # Mark the generated file once, so later runs of apply-patches.py are idempotent.
    text = text.replace("namespace NetplaySession {\nnamespace {\n", "namespace NetplaySession {\nnamespace {\n// LAN stability: adaptive delay + clean leave + desync diagnostics.\n", 1)
    _write(impl, text)
    report.append("LAN session: acknowledged leave, desync diagnostics, adaptive input delay")


def patch_ui_session(repo: pathlib.Path, report: list[str]) -> None:
    """Desync modal and adaptive-delay wording in the UI/settings."""
    ui = repo / "runtime/src/netplay/netplay_ui.cpp"
    text = _read(ui)
    changed = False
    if "LAN stability: desync modal" not in text:
        old = """    if (status.lostSlot >= 0) {
        // The game is frozen: read the remote directly.
        static uint32_t prevHold = ~0u;
        WiiRemoteInput::KpadSample sample;
        uint32_t hold = 0;
        if (WiiRemoteInput::ReadKpadSample(0, sample)) {
            hold = sample.hold;
        }
        const bool confirm = prevHold != ~0u && (hold & ~prevHold & (kTwo | kA)) != 0;
        prevHold = hold;
        ++g_ui.frame;
        Veil(c);
        Window(c, 300);
        Text(c, "Lost the connection to", 0, 50);
        Text(c, SlotName(status.lostSlot) + ".", 0, 15);
        Button(c, "OK", 0, -150 + 43.0f, 232, true, true, g_ui.frame);
        if (confirm) {
            NetplayStart::EndSession();
        }
        return;
    }"""
        new = """    if (status.lostSlot >= 0) {
        // The game is frozen: read the remote directly.
        static uint32_t prevHold = ~0u;
        WiiRemoteInput::KpadSample sample;
        uint32_t hold = 0;
        if (WiiRemoteInput::ReadKpadSample(0, sample)) {
            hold = sample.hold;
        }
        const bool confirm = prevHold != ~0u && (hold & ~prevHold & (kTwo | kA)) != 0;
        prevHold = hold;
        ++g_ui.frame;
        Veil(c);
        Window(c, 300);
        Text(c, UiText::Tr("Lost the connection to"), 0, 50);
        Text(c, SlotName(status.lostSlot) + ".", 0, 15);
        Button(c, "OK", 0, -150 + 43.0f, 232, true, true, g_ui.frame);
        if (confirm) {
            NetplayStart::EndSession();
        }
        return;
    }
    // LAN stability: desync modal. The session is frozen in FrameSource; OK leaves cleanly.
    if (status.desyncFrame != 0) {
        static uint32_t prevHoldDesync = ~0u;
        WiiRemoteInput::KpadSample sample;
        uint32_t hold = 0;
        if (WiiRemoteInput::ReadKpadSample(0, sample)) {
            hold = sample.hold;
        }
        const bool confirm = prevHoldDesync != ~0u && (hold & ~prevHoldDesync & (kTwo | kA)) != 0;
        prevHoldDesync = hold;
        ++g_ui.frame;
        Veil(c);
        Window(c, 300);
        Text(c, UiText::Tr("The game got out of sync"), 0, 50);
        std::string detail = "at frame " + std::to_string(status.desyncFrame);
        if (status.desyncSlot >= 0) {
            detail += " with " + SlotName(status.desyncSlot);
        }
        Text(c, detail, 0, 15);
        Button(c, "OK", 0, -150 + 43.0f, 232, true, true, g_ui.frame);
        if (confirm) {
            NetplayStart::EndSession();
        }
        return;
    }"""
        text = _replace_once(text, old, new, "desync modal")
        _write(ui, text)
        changed = True

    overlay = repo / "runtime/src/settings_overlay.cpp"
    text = _read(overlay)
    if "Auto adjusts during play" not in text:
        text = _replace_once(
            text,
            """    ImGui::TextDisabled("Auto sizes it from the room's ping and jitter. Raise it if the game hitches and");
    ImGui::TextDisabled("then skips ahead; lower it if every button feels late. Read when a room starts.");""",
            """    ImGui::TextDisabled("Auto sizes it from the room's ping and jitter. Auto adjusts during play if the");
    ImGui::TextDisabled("link stalls; raise it manually only to pin a fixed delay.");""",
            "LAN delay hint",
        )
        _write(overlay, text)
        changed = True
    if changed:
        report.append("LAN UI: desync diagnostics modal and adaptive-delay wording")


def patch_restart_env(repo: pathlib.Path, report: list[str]) -> None:
    """Test-only session environment must not leak across a process restart into a real session."""
    start = repo / "runtime/src/netplay/netplay_start.cpp"
    text = _read(start)
    changed = False
    if 'unsetenv("NSMBW_LOBBY_TEST");\n    unsetenv("NSMBW_NETPLAY");' not in text:
        text = _replace_once(
            text,
            """    for (const int fd : descriptors) {
        fcntl(fd, F_SETFD, fcntl(fd, F_GETFD) | FD_CLOEXEC);
    }
    char* const argv[] = {exe, nullptr};
    execv(exe, argv);
    RT_LOGF(RT_TAG_RUNTIME, "netplay: could not start the game again\\n");""",
            """    for (const int fd : descriptors) {
        fcntl(fd, F_SETFD, fcntl(fd, F_GETFD) | FD_CLOEXEC);
    }
    unsetenv("NSMBW_LOBBY_TEST");
    unsetenv("NSMBW_NETPLAY");
    char* const argv[] = {exe, nullptr};
    execv(exe, argv);
    RT_LOGF(RT_TAG_RUNTIME, "netplay: could not start the game again\\n");""",
            "Linux restart env cleanup",
        )
        changed = True
    if 'unsetenv("NSMBW_NETPLAY");\n    char* const argv[] = {exe, nullptr};\n    execv(exe, argv);\n    RT_LOGF(RT_TAG_RUNTIME, "netplay: could not start the game again\\n");\n    return false;\n#else' not in text:
        text = _replace_once(
            text,
            """    unsetenv("NSMBW_LOBBY_TEST");
    char* const argv[] = {exe, nullptr};
    execv(exe, argv);
    RT_LOGF(RT_TAG_RUNTIME, "netplay: could not start the game again\\n");
    return false;""",
            """    unsetenv("NSMBW_LOBBY_TEST");
    unsetenv("NSMBW_NETPLAY");
    char* const argv[] = {exe, nullptr};
    execv(exe, argv);
    RT_LOGF(RT_TAG_RUNTIME, "netplay: could not start the game again\\n");
    return false;""",
            "macOS restart env cleanup",
        )
        changed = True
    if changed:
        _write(start, text)
        report.append("LAN start: test environment does not leak across process restart")


def patch_lan_stability(repo: pathlib.Path, report: list[str]) -> None:
    patch_lobby_start(repo, report)
    patch_lobby_cancel(repo, report)
    patch_session(repo, report)
    patch_ui_session(repo, report)
    patch_restart_env(repo, report)
    patch_session_tuning(repo, report)
    patch_multicast(repo, report)
    patch_lobby_state_phase(repo, report)
    patch_lobby_diagnostics(repo, report)
    patch_adaptive_plan_and_headers(repo, report)
    patch_tailscale_posix(repo, report)
    patch_lobby_test_players(repo, report)
    patch_remaining_recovery_ui(repo, report)
    patch_ui_clipboard_include(repo, report)
    patch_mdns(repo, report)
    patch_input_delay_slider(repo, report)
    patch_posix_ios_guard(repo, report)
    patch_ios_manual_relaunch(repo, report)


def patch_lobby_cancel(repo: pathlib.Path, report: list[str]) -> None:
    """Cancel an in-progress start cleanly when a member leaves or stops answering."""
    lobby = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = _read(lobby)
    if "kStartCancel = 13" not in text:
        text = _replace_once(
            text,
            """    kGoAck = 12,  // LAN stability: acknowledged room start
};""",
            """    kGoAck = 12,  // LAN stability: acknowledged room start
    kStartCancel = 13,  // LAN stability: host cancelled a start in progress
};""",
            "kStartCancel enum",
        )
        text = _replace_once(
            text,
            """    if (type == kLeave) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: %s left the room\\n", member->name.c_str());
        s.members.erase(member);
        for (const auto& m : s.members) {
            Send(s, m.address, kState, s.roomId, StateBody(s));
        }
        return;
    }""",
            """    if (type == kLeave) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: %s left the room\\n", member->name.c_str());
        const std::string leftName = member->name;
        const bool duringStart = s.phase == Phase::Starting || s.phase == Phase::Restarting;
        s.members.erase(member);
        if (duringStart) {
            // Leaving during the handoff cancels the start cleanly: the host must not wait for a
            // departed player or launch a session with an unreachable slot.
            s.phase = Phase::Hosting;
            s.message = leftName + " left before the session started.";
            for (auto& m : s.members) {
                m.started = m.ready = false;
                m.ackedGo = false;
                Send(s, m.address, kStartCancel, s.roomId);
            }
        }
        for (const auto& m : s.members) {
            Send(s, m.address, kState, s.roomId, StateBody(s));
        }
        return;
    }""",
            "kLeave during start",
        )
        text = _replace_once(
            text,
            """        if (abort) {
            s.phase = Phase::Hosting;
            s.message = stalledName + " stopped answering. Try starting again.";
            for (auto& m : s.members) {
                m.started = m.ready = false;
            }
            RT_LOGF(RT_TAG_RUNTIME, "netplay: start cancelled: a player stopped answering\\n");
        } else if (allReady) {""",
            """        if (abort) {
            s.phase = Phase::Hosting;
            s.message = stalledName + " stopped answering. Try starting again.";
            for (auto& m : s.members) {
                m.started = m.ready = false;
                m.ackedGo = false;
                Send(s, m.address, kStartCancel, s.roomId);
            }
            RT_LOGF(RT_TAG_RUNTIME, "netplay: start cancelled: a player stopped answering\\n");
        } else if (allReady) {""",
            "abort start cancel packet",
        )
        text = _replace_once(
            text,
            """        } else if (now - s.startedAt > 30s) {
            s.phase = Phase::Hosting;
            s.message = "A player didn't answer. Try starting again.";
            for (auto& m : s.members) {
                m.started = m.ready = false;
            }
        } else {""",
            """        } else if (now - s.startedAt > 30s) {
            s.phase = Phase::Hosting;
            s.message = "A player didn't answer. Try starting again.";
            for (auto& m : s.members) {
                m.started = m.ready = false;
                m.ackedGo = false;
                Send(s, m.address, kStartCancel, s.roomId);
            }
        } else {""",
            "timeout start cancel packet",
        )
        text = _replace_once(
            text,
            """    if (type == kGo && s.phase == Phase::Starting && s.memberReady) {
        s.phase = Phase::Restarting;
        s.goAt = Clock::now();
        s.message = "Starting...";
        RT_LOGF(RT_TAG_RUNTIME, "netplay: host is starting the session\\n");
        return;
    }""",
            """    if (type == kStartCancel && (s.phase == Phase::Starting || s.phase == Phase::Restarting)) {
        s.phase = Phase::InRoom;
        s.planReady = false;
        s.memberReady = false;
        s.message = "The host cancelled the start.";
        RT_LOGF(RT_TAG_RUNTIME, "netplay: host cancelled the start\\n");
        return;
    }
    if (type == kGo && s.phase == Phase::Starting && s.memberReady) {
        s.phase = Phase::Restarting;
        s.goAt = Clock::now();
        s.message = "Starting...";
        RT_LOGF(RT_TAG_RUNTIME, "netplay: host is starting the session\\n");
        return;
    }""",
            "member start cancel handler",
        )
        _write(lobby, text)
        report.append("LAN lobby: start cancellation is clean when a player leaves or times out")



def patch_session_tuning(repo: pathlib.Path, report: list[str]) -> None:
    """Small follow-up tuning: don't treat sub-3ms lockstep jitter as a stall; version lobby."""
    session = repo / "runtime/src/netplay/netplay_session.cpp"
    text = _read(session)
    changed = False
    if "waitedMs >= 3" not in text:
        text = _replace_once(
            text,
            """    if (waited) {
        const uint32_t waitedMs = static_cast<uint32_t>(
            std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now() - s.waitStart).count());
        ++s.recentStalls;
        s.recentMaxWaitMs = std::max(s.recentMaxWaitMs, waitedMs);
    }""",
            """    if (waited) {
        const uint32_t waitedMs = static_cast<uint32_t>(
            std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now() - s.waitStart).count());
        if (waitedMs >= 3) {
            ++s.recentStalls;
            s.recentMaxWaitMs = std::max(s.recentMaxWaitMs, waitedMs);
        }
    }""",
            "stall measurement threshold",
        )
        changed = True
    if changed:
        _write(session, text)
        report.append("LAN session: ignore sub-3ms wait jitter when counting stalls")

    lobby = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = _read(lobby)
    if ("constexpr uint8_t kVersion = 3;  // 3: LAN stability packets" not in text
            and "constexpr uint8_t kVersion = 4;" not in text
            and "constexpr uint8_t kVersion = 5;" not in text):
        text = _replace_once(
            text,
            "constexpr uint8_t kVersion = 2;  // 2: Exit Course in uncleared courses (hle/pause_exit.cpp)",
            "constexpr uint8_t kVersion = 3;  // 3: LAN stability packets (start ack/cancel)",
            "lobby packet version",
        )
        _write(lobby, text)
        report.append("LAN lobby: packet version bumped for stability handshake")


def patch_multicast(repo: pathlib.Path, report: list[str]) -> None:
    """Add a best-effort IPv4 multicast discovery fallback beside UDP broadcast."""
    sock_h = repo / "runtime/src/netplay/net_socket.h"
    text = _read(sock_h)
    if "kDiscoveryMulticastIp" not in text:
        text = _replace_once(
            text,
            """// The well-known port rooms are discovered and played on.
inline constexpr uint16_t kDefaultPort = 52130;""",
            """// The well-known port rooms are discovered and played on.
inline constexpr uint16_t kDefaultPort = 52130;
// IPv4 multicast group used as a discovery fallback where broadcast is filtered (best effort).
inline constexpr uint32_t kDiscoveryMulticastIp = (239u << 24) | (255u << 16) | (42u << 8) | 99u;""",
            "multicast constant",
        )
        _write(sock_h, text)

    sock_cpp = repo / "runtime/src/netplay/net_socket.cpp"
    text = _read(sock_cpp)
    if "IP_ADD_MEMBERSHIP" not in text:
        text = _replace_once(
            text,
            """    m_socket = static_cast<intptr_t>(s);
    m_port = ntohs(bound.sin_port);
    m_bound = true;
    return true;
}""",
            """    m_socket = static_cast<intptr_t>(s);
    m_port = ntohs(bound.sin_port);
    m_bound = true;
    // Best effort: also listen on the discovery multicast group where the stack allows it.
    ip_mreq group{};
    group.imr_multiaddr.s_addr = htonl(kDiscoveryMulticastIp);
    group.imr_interface.s_addr = htonl(INADDR_ANY);
    setsockopt(s, IPPROTO_IP, IP_ADD_MEMBERSHIP, reinterpret_cast<const char*>(&group), sizeof(group));
    unsigned char ttl = 1;
    setsockopt(s, IPPROTO_IP, IP_MULTICAST_TTL, reinterpret_cast<const char*>(&ttl), sizeof(ttl));
    return true;
}""",
            "multicast socket join",
        )
        _write(sock_cpp, text)

    lobby = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = _read(lobby)
    if "Netplay::kDiscoveryMulticastIp, Netplay::kDefaultPort}, kRoomInfo" not in text:
        text = _replace_once(
            text,
            """        for (const auto& itf : Netplay::LocalInterfaces()) {
            if (itf.broadcast != 0) {
                Send(s, Netplay::Address{itf.broadcast, Netplay::kDefaultPort}, kRoomInfo, s.roomId, body);
            }
        }
    }
    static Clock::time_point lastState{};""",
            """        for (const auto& itf : Netplay::LocalInterfaces()) {
            if (itf.broadcast != 0) {
                Send(s, Netplay::Address{itf.broadcast, Netplay::kDefaultPort}, kRoomInfo, s.roomId, body);
            }
        }
        Send(s, Netplay::Address{Netplay::kDiscoveryMulticastIp, Netplay::kDefaultPort}, kRoomInfo, s.roomId, body);
    }
    static Clock::time_point lastState{};""",
            "host multicast announce",
        )
        text = _replace_once(
            text,
            """            for (const auto& itf : Netplay::LocalInterfaces()) {
                if (itf.broadcast != 0) {
                    Send(s, Netplay::Address{itf.broadcast, Netplay::kDefaultPort}, kDiscover, 0, shared.data);
                }
            }
            Send(s, Netplay::Address{0xFFFFFFFFu, Netplay::kDefaultPort}, kDiscover, 0, shared.data);""",
            """            for (const auto& itf : Netplay::LocalInterfaces()) {
                if (itf.broadcast != 0) {
                    Send(s, Netplay::Address{itf.broadcast, Netplay::kDefaultPort}, kDiscover, 0, shared.data);
                }
            }
            Send(s, Netplay::Address{Netplay::kDiscoveryMulticastIp, Netplay::kDefaultPort}, kDiscover, 0, shared.data);
            Send(s, Netplay::Address{0xFFFFFFFFu, Netplay::kDefaultPort}, kDiscover, 0, shared.data);""",
            "browser multicast discover",
        )
        _write(lobby, text)
        report.append("LAN discovery: multicast fallback beside UDP broadcast")


def patch_lobby_state_phase(repo: pathlib.Path, report: list[str]) -> None:
    """Carry the host phase in room state so a cancelled start recovers even if a packet is lost."""
    lobby = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = _read(lobby)
    if "const uint8_t hostPhase = r.U8();" in text:
        return
    text = _replace_once(
        text,
        """    w.Str(s.roomName);
    w.U32(NowMs());
    return w.data;
}""",
        """    w.Str(s.roomName);
    w.U32(NowMs());
    w.U8(static_cast<uint8_t>(s.phase));
    return w.data;
}""",
        "StateBody phase",
    )
    text = _replace_once(
        text,
        """        const std::string name = r.Str();
        const uint32_t hostTime = r.U32();
        if (r.bad) {
            return;
        }
        s.hostTime = hostTime;
        s.hostTimeAt = Clock::now();
        s.maxPlayers = maxPlayers;
        s.roomMembers = list;
        s.roomName = name;
        if (s.phase == Phase::InRoom &&
            std::none_of(list.begin(), list.end(), [&](const Member& m) { return m.slot == s.localSlot; })) {
            s.phase = Phase::Failed;
            s.message = "You are no longer in the room.";
        }
        return;
    }""",
        """        const std::string name = r.Str();
        const uint32_t hostTime = r.U32();
        const uint8_t hostPhase = r.U8();
        if (r.bad) {
            return;
        }
        s.hostTime = hostTime;
        s.hostTimeAt = Clock::now();
        s.maxPlayers = maxPlayers;
        s.roomMembers = list;
        s.roomName = name;
        if (hostPhase < static_cast<uint8_t>(Phase::Starting) &&
            (s.phase == Phase::Starting || s.phase == Phase::Restarting)) {
            s.phase = Phase::InRoom;
            s.planReady = false;
            s.memberReady = false;
            s.message = "The host cancelled the start.";
            RT_LOGF(RT_TAG_RUNTIME, "netplay: host is hosting again; start cancelled\\n");
            return;
        }
        if (s.phase == Phase::InRoom &&
            std::none_of(list.begin(), list.end(), [&](const Member& m) { return m.slot == s.localSlot; })) {
            s.phase = Phase::Failed;
            s.message = "You are no longer in the room.";
        }
        return;
    }""",
        "MemberPacket state phase",
    )
    _write(lobby, text)
    report.append("LAN lobby: state carries host phase so cancelled starts recover reliably")


def patch_lobby_diagnostics(repo: pathlib.Path, report: list[str]) -> None:
    """Log a corrupted save transfer instead of silently restarting it; clean up on launch failure."""
    lobby = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = _read(lobby)
    if "save transfer checksum mismatch" not in text:
        text = _replace_once(
            text,
            """            // Everything arrived: check it and keep it.
            if (XXH3_64bits(s.blob.data(), s.blob.size()) != s.blobHash) {
                std::fill(s.received.begin(), s.received.end(), false);
            } else {""",
            """            // Everything arrived: check it and keep it.
            if (XXH3_64bits(s.blob.data(), s.blob.size()) != s.blobHash) {
                RT_LOGF(RT_TAG_RUNTIME, "netplay: save transfer checksum mismatch; retrying chunks\\n");
                s.message = "The save arrived damaged. Trying again...";
                std::fill(s.received.begin(), s.received.end(), false);
            } else {""",
            "save checksum log",
        )
        _write(lobby, text)

    start = repo / "runtime/src/netplay/netplay_start.cpp"
    text = _read(start)
    if 'restarting into the session failed\\n");\n        return false;' in text:
        text = _replace_once(
            text,
            """    if (!RestartProcess()) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: restarting into the session failed\\n");
        return false;
    }""",
            """    if (!RestartProcess()) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: restarting into the session failed\\n");
        std::error_code cleanup;
        std::filesystem::remove(SessionFile(), cleanup);  // do not auto-enter a dead session later
        return false;
    }""",
            "restart failure session cleanup",
        )
        _write(start, text)
        report.append("LAN start: clean up pending session file when relaunch fails")


def patch_adaptive_plan_and_headers(repo: pathlib.Path, report: list[str]) -> None:
    """Include <cmath> in the session and carry adaptiveDelay in the start plan to every member."""
    session = repo / "runtime/src/netplay/netplay_session.cpp"
    text = _read(session)
    if "#include <cmath>\n" not in text:
        text = _replace_once(
            text,
            "#include <chrono>\n#include <condition_variable>",
            "#include <chrono>\n#include <cmath>\n#include <condition_variable>",
            "session cmath include",
        )
        _write(session, text)
        report.append("LAN session: include <cmath> explicitly")

    lobby = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = _read(lobby)
    if "plan.adaptiveDelay = r.U8() != 0;" not in text:
        text = _replace_once(
            text,
            """    w.U8(static_cast<uint8_t>(s.plan.inputDelay));
    w.U8(static_cast<uint8_t>(s.plan.saveFile));
    w.U8(static_cast<uint8_t>(s.plan.names.size()));""",
            """    w.U8(static_cast<uint8_t>(s.plan.inputDelay));
    w.U8(static_cast<uint8_t>(s.plan.saveFile));
    w.U8(s.plan.adaptiveDelay ? 1 : 0);
    w.U8(static_cast<uint8_t>(s.plan.names.size()));""",
            "StartBody adaptive flag",
        )
        text = _replace_once(
            text,
            """        plan.inputDelay = r.U8();
        plan.saveFile = r.U8();
        const uint8_t names = r.U8();""",
            """        plan.inputDelay = r.U8();
        plan.saveFile = r.U8();
        plan.adaptiveDelay = r.U8() != 0;
        const uint8_t names = r.U8();""",
            "member plan adaptive flag",
        )
        _write(lobby, text)
        report.append("LAN lobby: adaptive flag travels with the start plan to clients")


def patch_tailscale_posix(repo: pathlib.Path, report: list[str]) -> None:
    """Ask `tailscale status` for peers on macOS/Linux too, not just Windows."""
    lobby = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = _read(lobby)
    if "std::string TailscaleStatusJson()" in text:
        return
    if "#include <cstdio>\n" not in text:
        text = _replace_once(
            text,
            "#include <cmath>\n#include <cstdlib>",
            "#include <cmath>\n#include <cstdio>\n#include <cstdlib>",
            "lobby cstdio include",
        )
    old = """#else
std::vector<std::string> TailscalePeers() {
    return {};
}
#endif"""
    new = """#elif defined(__APPLE__) || (defined(__linux__) && !defined(__ANDROID__))
// Desktop POSIX: ask the installed Tailscale CLI, including the macOS app bundle path that a
// Finder-launched game does not have on PATH.
std::string TailscaleStatusJson() {
    static const char* const kCandidates[] = {
        "tailscale",
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
        "/usr/bin/tailscale",
        "/usr/local/bin/tailscale",
    };
    for (const char* program : kCandidates) {
        const std::string command = std::string("\\"") + program + "\\" status --json 2>/dev/null";
        FILE* pipe = popen(command.c_str(), "r");
        if (pipe == nullptr) {
            continue;
        }
        std::string json;
        char buffer[4096];
        size_t got = 0;
        while ((got = fread(buffer, 1, sizeof(buffer), pipe)) > 0) {
            json.append(buffer, got);
        }
        const int status = pclose(pipe);
        if (status == 0 && json.find("\\"Self\\"") != std::string::npos) {
            return json;
        }
    }
    return {};
}

std::vector<std::string> TailscalePeers() {
    const std::string json = TailscaleStatusJson();
    std::vector<std::string> peers;
    const size_t self = json.find("\\"Self\\"");
    const size_t selfEnd = self == std::string::npos ? std::string::npos
                                                    : json.find('}', json.find("\\"TailscaleIPs\\"", self));
    for (size_t pos = json.find("\\"TailscaleIPs\\""); pos != std::string::npos;
         pos = json.find("\\"TailscaleIPs\\"", pos + 1)) {
        if (self != std::string::npos && pos > self && pos < selfEnd) {
            continue;
        }
        const size_t open = json.find('[', pos);
        const size_t close = json.find(']', open);
        if (open == std::string::npos || close == std::string::npos) {
            break;
        }
        const std::string list = json.substr(open + 1, close - open - 1);
        for (size_t q = list.find('"'); q != std::string::npos; q = list.find('"', q + 1)) {
            const size_t end = list.find('"', q + 1);
            if (end == std::string::npos) {
                break;
            }
            const std::string ip = list.substr(q + 1, end - q - 1);
            Netplay::Address address;
            if (Netplay::ParseAddress(ip, Netplay::kDefaultPort, address)) {
                peers.push_back(ip);
            }
            q = end;
        }
    }
    return peers;
}
#else
std::vector<std::string> TailscalePeers() {
    return {};
}
#endif"""
    text = _replace_once(text, old, new, "POSIX Tailscale peer enumeration")
    _write(lobby, text)
    report.append("LAN discovery: macOS/Linux enumerate Tailscale peers via tailscale status")


def patch_lobby_test_players(repo: pathlib.Path, report: list[str]) -> None:
    """Let the headless lobby test driver open 3- and 4-player rooms: NSMBW_LOBBY_TEST=host:3/4."""
    ui = repo / "runtime/src/netplay/netplay_ui.cpp"
    text = _read(ui)
    if "static const bool hostMode" in text:
        return
    text = _replace_once(
        text,
        """// NSMBW_LOBBY_TEST (Android: debug.nsmbw.lobbytest) drives the lobby without the menus, to test
// rooms between devices: "host" opens a room for 2 and starts it once someone joins, "join" joins
// the first room it finds. The session then starts as it does from the menus.
bool LobbyTest() {
    static const std::string mode = [] {
        const char* value = std::getenv("NSMBW_LOBBY_TEST");
        return value != nullptr ? std::string(value) : std::string();
    }();
    if (mode != "host" && mode != "join") {
        return false;
    }
    static bool begun = false;
    if (!begun) {
        begun = true;
        RT_LOGF(RT_TAG_RUNTIME, "netplay test: %s\\n", mode.c_str());
        if (mode == "host") {
            NetplayLobby::Host(2, 0);
        } else {
            NetplayLobby::Browse();
        }
        return true;
    }
    const NetplayLobby::Snapshot lobby = NetplayLobby::Get();
    if (mode == "host" && lobby.phase == Phase::Hosting && lobby.members.size() >= 2) {
        NetplayLobby::Start();
    }
    if (mode == "join" && lobby.phase == Phase::Browsing && !lobby.rooms.empty()) {""",
        """// NSMBW_LOBBY_TEST (Android: debug.nsmbw.lobbytest) drives the lobby without the menus, to test
// rooms between devices: "host" opens a room for 2 and starts it once someone joins, "host:3" /
// "host:4" open a 3- or 4-player room, "join" joins the first room it finds. The session then starts
// as it does from the menus.
bool LobbyTest() {
    static const std::string mode = [] {
        const char* value = std::getenv("NSMBW_LOBBY_TEST");
        return value != nullptr ? std::string(value) : std::string();
    }();
    static const bool hostMode = mode == "host" || mode.rfind("host:", 0) == 0;
    static const int roomPlayers = [] {
        if (mode.rfind("host:", 0) == 0) {
            const int n = std::atoi(mode.c_str() + 5);
            return std::clamp(n, 2, 4);
        }
        return 2;
    }();
    if (!hostMode && mode != "join") {
        return false;
    }
    static bool begun = false;
    if (!begun) {
        begun = true;
        RT_LOGF(RT_TAG_RUNTIME, "netplay test: %s\\n", mode.c_str());
        if (hostMode) {
            NetplayLobby::Host(static_cast<uint8_t>(roomPlayers), 0);
        } else {
            NetplayLobby::Browse();
        }
        return true;
    }
    const NetplayLobby::Snapshot lobby = NetplayLobby::Get();
    if (hostMode && lobby.phase == Phase::Hosting &&
        lobby.members.size() >= static_cast<size_t>(roomPlayers)) {
        NetplayLobby::Start();
    }
    if (mode == "join" && lobby.phase == Phase::Browsing && !lobby.rooms.empty()) {""",
        "lobby test player count",
    )
    _write(ui, text)
    report.append("LAN test driver: NSMBW_LOBBY_TEST=host:3/4 opens 3- and 4-player rooms")


def patch_remaining_recovery_ui(repo: pathlib.Path, report: list[str]) -> None:
    """Return-to-lobby markers, fallback host UDP port, and tap-to-copy room address."""
    # --- netplay_start: remember room info and write/read the return-to-lobby request.
    start_h = repo / "runtime/include/netplay_start.h"
    text = _read(start_h)
    if "TakeReturnToLobby" not in text:
        text = _replace_once(
            text,
            """// The part of EndSession that keeps the host's save and forgets the session, for a front end that
// restarts the game itself (the Android menu).
void PrepareToLeave();""",
            """// The part of EndSession that keeps the host's save and forgets the session, for a front end that
// restarts the game itself (the Android menu).
void PrepareToLeave();

// After a clean session end, the next process can reopen the LAN lobby where it left off:
// hosts reopen a room with the same size/save, joiners go back to the room list.
bool TakeReturnToLobby(bool& host, int& players, int& saveFile);""",
            "return-to-lobby declaration",
        )
        _write(start_h, text)

    start = repo / "runtime/src/netplay/netplay_start.cpp"
    text = _read(start)
    if "return_to_lobby.txt" not in text:
        text = _replace_once(
            text,
            """std::vector<std::string> g_names;
bool g_isHost = false;""",
            """std::vector<std::string> g_names;
bool g_isHost = false;
int g_sessionPlayers = 2;
int g_sessionSaveFile = 0;""",
            "return-to-lobby globals",
        )
        text = _replace_once(
            text,
            """    g_names = names;
    g_isHost = config.localSlot == 0;""",
            """    g_names = names;
    g_isHost = config.localSlot == 0;
    g_sessionPlayers = config.playerCount;
    g_sessionSaveFile = saveFile;""",
            "remember session room info",
        )
        text = _replace_once(
            text,
            """void PrepareToLeave() {
    NetplaySession::Shutdown();  // say goodbye to the other players before the process goes away""",
            """bool TakeReturnToLobby(bool& host, int& players, int& saveFile) {
    const std::filesystem::path path = NetplayDirectory() / "return_to_lobby.txt";
    std::ifstream in(path);
    if (!in) {
        return false;
    }
    int h = 0, p = 2, f = 0;
    std::string line;
    while (std::getline(in, line)) {
        const size_t eq = line.find('=');
        if (eq == std::string::npos) {
            continue;
        }
        const std::string key = line.substr(0, eq);
        const int value = std::atoi(line.substr(eq + 1).c_str());
        if (key == "host") {
            h = value;
        } else if (key == "players") {
            p = value;
        } else if (key == "save") {
            f = value;
        }
    }
    in.close();
    std::error_code ec;
    std::filesystem::remove(path, ec);
    if (p < 2 || p > 4 || f < 0 || f > 2) {
        return false;
    }
    host = h != 0;
    players = p;
    saveFile = f;
    RT_LOGF(RT_TAG_RUNTIME, "netplay: returning to the LAN lobby as %s (%d players, save %d)\\n",
            host ? "host" : "joiner", players, saveFile);
    return true;
}

void PrepareToLeave() {
    NetplaySession::Shutdown();  // say goodbye to the other players before the process goes away
    if (!g_names.empty()) {
        std::ofstream out(NetplayDirectory() / "return_to_lobby.txt", std::ios::trunc);
        out << "host=" << (g_isHost ? 1 : 0) << "\\n";
        out << "players=" << g_sessionPlayers << "\\n";
        out << "save=" << g_sessionSaveFile << "\\n";
    }""",
            "write return-to-lobby request",
        )
        _write(start, text)

    # --- netplay_lobby: fallback host UDP port when 52130+ are occupied.
    lobby = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = _read(lobby)
    if "hosting on fallback UDP" not in text:
        text = _replace_once(
            text,
            """    if (!OpenSocket(s, Netplay::kDefaultPort)) {
        s.roomId = 0;
        return;
    }
    NoteOwnAddresses(s);""",
            """    bool opened = false;
    for (uint16_t candidate = Netplay::kDefaultPort; candidate < Netplay::kDefaultPort + 5; ++candidate) {
        if (s.socket.Open(candidate)) {
            opened = true;
            if (candidate != Netplay::kDefaultPort) {
                RT_LOGF(RT_TAG_RUNTIME, "netplay: port %u was busy; hosting on fallback UDP %u\\n",
                        Netplay::kDefaultPort, candidate);
            }
            break;
        }
    }
    if (!opened) {
        s.phase = Phase::Failed;
        s.message = "Another program is using the LAN play ports (UDP 52130-52134).";
        s.roomId = 0;
        return;
    }
    NoteOwnAddresses(s);""",
            "host port fallback",
        )
        _write(lobby, text)

    # --- netplay_ui: return to lobby after restart and tap-to-copy room address.
    ui = repo / "runtime/src/netplay/netplay_ui.cpp"
    text = _read(ui)
    changed = False
    if "kEvCopyAddress" not in text:
        text = _replace_once(
            text,
            """enum Event : uint32_t {
    kEvLeft = 1, kEvRight = 2, kEvUp = 4, kEvDown = 8, kEvConfirm = 16, kEvBack = 32,
    kEvTab0 = 64,  // a tap on a settings tab: kEvTab0 << tab
};""",
            """enum Event : uint32_t {
    kEvLeft = 1, kEvRight = 2, kEvUp = 4, kEvDown = 8, kEvConfirm = 16, kEvBack = 32,
    kEvTab0 = 64,  // a tap on a settings tab: kEvTab0 << tab
    kEvCopyAddress = 1u << 20,  // tap the room address to copy it
};""",
            "copy address event",
        )
        text = _replace_once(
            text,
            """    if (host && !lobby.hostAddresses.empty()) {
        // What another player types into Join > Direct Connection.
        std::string line = lobby.hostAddresses[0];
        if (lobby.hostAddresses.size() > 1) {
            line += "   " + lobby.hostAddresses[1];
        }
        Text(c, UiText::Tr("IP:Port") + "  " + line, 0, height / 2 - 72, 21, 1, 0xC8D2E6FFu);
    }""",
            """    if (host && !lobby.hostAddresses.empty()) {
        // What another player types into Join > Direct Connection. Tap the row to copy it.
        std::string line = lobby.hostAddresses[0];
        if (lobby.hostAddresses.size() > 1) {
            line += "   " + lobby.hostAddresses[1];
        }
        Text(c, UiText::Tr("IP:Port") + "  " + line, -36, height / 2 - 72, 21, 1, 0xC8D2E6FFu);
        Text(c, UiText::Tr("Copy"), 236, height / 2 - 72, 19, 1, 0x9FC0FFFFu);
        AddHitEvent(0, height / 2 - 72, 480, 34, -1, kEvCopyAddress);
    }""",
            "copy address button",
        )
        text = _replace_once(
            text,
            """    const bool left = ev & kEvLeft, right = ev & kEvRight, up = ev & kEvUp, down = ev & kEvDown;
    const bool confirm = ev & kEvConfirm, back = ev & kEvBack;""",
            """    const bool left = ev & kEvLeft, right = ev & kEvRight, up = ev & kEvUp, down = ev & kEvDown;
    const bool confirm = ev & kEvConfirm, back = ev & kEvBack;
    const bool copyAddress = ev & kEvCopyAddress;""",
            "copy address event flag",
        )
        text = _replace_once(
            text,
            """    case Screen::Room:
        if (lobby.phase == Phase::Starting || lobby.phase == Phase::Restarting) {
            break;
        }""",
            """    case Screen::Room:
        if (lobby.phase == Phase::Starting || lobby.phase == Phase::Restarting) {
            break;
        }
        if (copyAddress && lobby.hostAddresses.size() > 0) {
            SDL_SetClipboardText(lobby.hostAddresses[0].c_str());
            RT_LOGF(RT_TAG_RUNTIME, "netplay ui: copied room address %s\\n", lobby.hostAddresses[0].c_str());
            break;
        }""",
            "copy address handler",
        )
        text = _replace_once(
            text,
            """    if (LobbyTest()) {
        return;
    }

    // The game's own setup screens decide when the toggle shows and the LAN steps go away.""",
            """    if (LobbyTest()) {
        return;
    }
    // After a clean session end, the restarted process returns to the LAN lobby: the host reopens
    // its room with the same size/save, while a joiner goes back to the room list.
    {
        static bool returnChecked = false;
        if (!returnChecked) {
            returnChecked = true;
            bool returnHost = false;
            int returnPlayers = 2, returnSave = 0;
            if (NetplayStart::TakeReturnToLobby(returnHost, returnPlayers, returnSave)) {
                if (returnHost) {
                    NetplayLobby::Host(static_cast<uint8_t>(returnPlayers), returnSave);
                    Show(Screen::Room);
                } else {
                    NetplayLobby::Browse();
                    Show(Screen::Rooms);
                }
            }
        }
    }

    // The game's own setup screens decide when the toggle shows and the LAN steps go away.""",
            "return-to-lobby UI hook",
        )
        _write(ui, text)
        changed = True
    if changed:
        report.append("LAN recovery/UI: return-to-lobby after session end, fallback host UDP port, copy-address button")


def patch_ui_clipboard_include(repo: pathlib.Path, report: list[str]) -> None:
    ui = repo / "runtime/src/netplay/netplay_ui.cpp"
    text = _read(ui)
    if "#include <SDL3/SDL_clipboard.h>" not in text:
        text = _replace_once(
            text,
            "#include <SDL3/SDL_keyboard.h>",
            "#include <SDL3/SDL_clipboard.h>\n#include <SDL3/SDL_keyboard.h>",
            "clipboard header",
        )
        _write(ui, text)
        report.append("LAN UI: include SDL clipboard header")


def patch_mdns(repo: pathlib.Path, report: list[str]) -> None:
    """Minimal standard mDNS/DNS-SD service (_nsmbw._udp.local) responder and browser."""
    sock_h = repo / "runtime/src/netplay/net_socket.h"
    text = _read(sock_h)
    if "OpenSharedMulticast" not in text:
        text = _replace_once(
            text,
            "    bool Open(uint16_t port);\n    void Close();",
            "    bool Open(uint16_t port);\n    // Binds a shared multicast listener (SO_REUSEADDR/PORT) for mDNS discovery.\n    bool OpenSharedMulticast(uint16_t port, uint32_t groupIp);\n    void Close();",
            "multicast open declaration",
        )
        _write(sock_h, text)

    sock_cpp = repo / "runtime/src/netplay/net_socket.cpp"
    text = _read(sock_cpp)
    if "OpenSharedMulticast" not in text:
        text = _replace_once(
            text,
            """void UdpSocket::Close() {""",
            """bool UdpSocket::OpenSharedMulticast(uint16_t port, uint32_t groupIp) {
    Close();
    if (!EnsureWinsock()) {
        return false;
    }
    const NativeSocket s = ::socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (s == kInvalid) {
        return false;
    }
    const int one = 1;
    setsockopt(s, SOL_SOCKET, SO_REUSEADDR, reinterpret_cast<const char*>(&one), sizeof(one));
#ifndef _WIN32
    setsockopt(s, SOL_SOCKET, SO_REUSEPORT, reinterpret_cast<const char*>(&one), sizeof(one));
#endif
    sockaddr_in local{};
    local.sin_family = AF_INET;
    local.sin_addr.s_addr = htonl(INADDR_ANY);
    local.sin_port = htons(port);
    if (::bind(s, reinterpret_cast<sockaddr*>(&local), sizeof(local)) != 0) {
        CloseNative(s);
        return false;
    }
#ifdef _WIN32
    u_long nonBlocking = 1;
    ioctlsocket(s, FIONBIO, &nonBlocking);
#else
    fcntl(s, F_SETFL, fcntl(s, F_GETFL, 0) | O_NONBLOCK);
#endif
    ip_mreq group{};
    group.imr_multiaddr.s_addr = htonl(groupIp);
    group.imr_interface.s_addr = htonl(INADDR_ANY);
    setsockopt(s, IPPROTO_IP, IP_ADD_MEMBERSHIP, reinterpret_cast<const char*>(&group), sizeof(group));
    unsigned char ttl = 1;
    setsockopt(s, IPPROTO_IP, IP_MULTICAST_TTL, reinterpret_cast<const char*>(&ttl), sizeof(ttl));
    unsigned char loop = 1;
    setsockopt(s, IPPROTO_IP, IP_MULTICAST_LOOP, reinterpret_cast<const char*>(&loop), sizeof(loop));
    m_socket = static_cast<intptr_t>(s);
    m_port = port;
    m_bound = true;
    return true;
}

void UdpSocket::Close() {""",
            "multicast open implementation",
        )
        _write(sock_cpp, text)

    lobby = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = _read(lobby)
    if "kMdnsPort" not in text:
        if "#include <cctype>\n" not in text:
            text = _replace_once(text, "#include <chrono>\n", "#include <cctype>\n#include <chrono>\n", "cctype include")
        text = _replace_once(
            text,
            """constexpr uint32_t kMagic = 0x4C50574Eu;  // "NWPL\"""",
            """constexpr uint32_t kMagic = 0x4C50574Eu;  // "NWPL"
constexpr uint32_t kMdnsIp = (224u << 24) | (0u << 16) | (0u << 8) | 251u;  // 224.0.0.251
constexpr uint16_t kMdnsPort = 5353;
constexpr const char* kMdnsService = "_nsmbw._udp.local";""",
            "mdns constants",
        )
        text = _replace_once(
            text,
            "    Netplay::UdpSocket socket;\n    std::thread thread;",
            "    Netplay::UdpSocket socket;\n    Netplay::UdpSocket mdns;\n    std::thread thread;",
            "mdns socket field",
        )
        mdns_code = r'''constexpr const char* kMdnsService = "_nsmbw._udp.local";

void MdnsName(std::vector<uint8_t>& packet, const std::string& dotted) {
    size_t start = 0;
    while (start < dotted.size()) {
        const size_t dot = std::min(dotted.find('.', start), dotted.size());
        const size_t len = std::min<size_t>(dot - start, 63);
        packet.push_back(static_cast<uint8_t>(len));
        packet.insert(packet.end(), dotted.begin() + static_cast<std::ptrdiff_t>(start),
                      dotted.begin() + static_cast<std::ptrdiff_t>(start + len));
        if (dot >= dotted.size()) {
            break;
        }
        start = dot + 1;
        if (len == 0) {
            break;
        }
    }
    packet.push_back(0);
}

std::string MdnsHostStem() {
    std::string out = "nsmbw-";
    for (const char c : Netplay::DeviceName()) {
        if (std::isalnum(static_cast<unsigned char>(c)) != 0) {
            out.push_back(static_cast<char>(std::tolower(static_cast<unsigned char>(c))));
        } else if (out.back() != '-') {
            out.push_back('-');
        }
        if (out.size() >= 40) {
            break;
        }
    }
    while (!out.empty() && out.back() == '-') {
        out.pop_back();
    }
    return out.empty() ? std::string("nsmbw-host") : out;
}

void MdnsPut16(std::vector<uint8_t>& p, uint16_t v) {
    p.push_back(static_cast<uint8_t>(v >> 8));
    p.push_back(static_cast<uint8_t>(v & 0xFF));
}

void MdnsPut32(std::vector<uint8_t>& p, uint32_t v) {
    p.push_back(static_cast<uint8_t>(v >> 24));
    p.push_back(static_cast<uint8_t>((v >> 16) & 0xFF));
    p.push_back(static_cast<uint8_t>((v >> 8) & 0xFF));
    p.push_back(static_cast<uint8_t>(v & 0xFF));
}

std::vector<uint8_t> MdnsQueryPacket() {
    std::vector<uint8_t> p;
    MdnsPut16(p, 0);          // id
    MdnsPut16(p, 0);          // standard query
    MdnsPut16(p, 1);          // QDCOUNT
    MdnsPut16(p, 0);
    MdnsPut16(p, 0);
    MdnsPut16(p, 0);
    MdnsName(p, kMdnsService);
    MdnsPut16(p, 12);         // PTR
    MdnsPut16(p, 1);          // IN
    return p;
}

std::vector<uint8_t> MdnsResponsePacket(const State& s) {
    const std::string stem = MdnsHostStem();
    const std::string host = stem + ".local";
    const std::string instance = stem + "." + kMdnsService;
    const std::vector<uint32_t> ips(s.ownIps.begin(), s.ownIps.begin() + std::min<size_t>(s.ownIps.size(), 4));
    std::vector<uint8_t> p;
    MdnsPut16(p, 0);
    MdnsPut16(p, 0x8400);     // authoritative response
    MdnsPut16(p, 0);
    MdnsPut16(p, static_cast<uint16_t>(3 + ips.size()));
    MdnsPut16(p, 0);
    MdnsPut16(p, 0);
    // PTR _nsmbw._udp.local -> instance
    MdnsName(p, kMdnsService);
    MdnsPut16(p, 12);
    MdnsPut16(p, 1);
    MdnsPut32(p, 120);
    {
        std::vector<uint8_t> rdata;
        MdnsName(rdata, instance);
        MdnsPut16(p, static_cast<uint16_t>(rdata.size()));
        p.insert(p.end(), rdata.begin(), rdata.end());
    }
    // SRV instance -> host:port
    MdnsName(p, instance);
    MdnsPut16(p, 33);
    MdnsPut16(p, 0x8001);
    MdnsPut32(p, 120);
    {
        std::vector<uint8_t> rdata;
        MdnsPut16(rdata, 0);
        MdnsPut16(rdata, 0);
        MdnsPut16(rdata, s.socket.LocalPort() != 0 ? s.socket.LocalPort() : Netplay::kDefaultPort);
        MdnsName(rdata, host);
        MdnsPut16(p, static_cast<uint16_t>(rdata.size()));
        p.insert(p.end(), rdata.begin(), rdata.end());
    }
    // TXT "v=1"
    MdnsName(p, instance);
    MdnsPut16(p, 16);
    MdnsPut16(p, 0x8001);
    MdnsPut32(p, 120);
    MdnsPut16(p, 4);
    p.push_back(3);
    p.push_back('v');
    p.push_back('=');
    p.push_back('1');
    for (const uint32_t ip : ips) {
        MdnsName(p, host);
        MdnsPut16(p, 1);      // A
        MdnsPut16(p, 0x8001);
        MdnsPut32(p, 120);
        MdnsPut16(p, 4);
        MdnsPut32(p, ip);
    }
    return p;
}

struct MdnsParsed {
    bool queryService = false;
    bool sawPtr = false;
    uint16_t port = 0;
    std::vector<uint32_t> ips;
};

std::string MdnsReadName(const uint8_t* d, size_t n, size_t& pos) {
    std::string name;
    size_t p = pos;
    size_t after = pos;
    bool jumped = false;
    for (int guard = 0; guard < 64 && p < n; ++guard) {
        const uint8_t len = d[p];
        if (len == 0) {
            if (!jumped) {
                pos = p + 1;
            }
            return name;
        }
        if ((len & 0xC0) == 0xC0 && p + 1 < n) {
            if (!jumped) {
                after = p + 2;
            }
            p = static_cast<size_t>(((len & 0x3F) << 8) | d[p + 1]);
            jumped = true;
            continue;
        }
        if ((len & 0xC0) != 0 || p + 1 + len > n) {
            break;
        }
        if (!name.empty()) {
            name.push_back('.');
        }
        for (uint8_t i = 0; i < len; ++i) {
            name.push_back(static_cast<char>(std::tolower(d[p + 1 + i])));
        }
        p += 1 + len;
    }
    if (jumped) {
        pos = after;
    }
    return name;
}

MdnsParsed MdnsParse(const uint8_t* d, size_t n) {
    MdnsParsed out;
    if (n < 12) {
        return out;
    }
    const bool response = (d[2] & 0x80) != 0;
    const unsigned qd = (static_cast<unsigned>(d[4]) << 8) | d[5];
    const unsigned an = (static_cast<unsigned>(d[6]) << 8) | d[7];
    const unsigned ns = (static_cast<unsigned>(d[8]) << 8) | d[9];
    const unsigned ar = (static_cast<unsigned>(d[10]) << 8) | d[11];
    size_t pos = 12;
    for (unsigned i = 0; i < qd && pos < n; ++i) {
        const std::string name = MdnsReadName(d, n, pos);
        if (pos + 4 > n) {
            return out;
        }
        const uint16_t type = static_cast<uint16_t>((d[pos] << 8) | d[pos + 1]);
        pos += 4;
        if (!response && type == 12 && name == kMdnsService) {
            out.queryService = true;
        }
    }
    if (!response) {
        return out;
    }
    for (unsigned i = 0; i < an + ns + ar && pos < n; ++i) {
        (void)MdnsReadName(d, n, pos);
        if (pos + 10 > n) {
            break;
        }
        const uint16_t type = static_cast<uint16_t>((d[pos] << 8) | d[pos + 1]);
        const uint16_t rdlen = static_cast<uint16_t>((d[pos + 8] << 8) | d[pos + 9]);
        pos += 10;
        if (pos + rdlen > n) {
            break;
        }
        if (type == 12) {
            out.sawPtr = true;
        } else if (type == 33 && rdlen >= 6) {
            out.port = static_cast<uint16_t>((d[pos + 4] << 8) | d[pos + 5]);
        } else if (type == 1 && rdlen == 4) {
            const uint32_t ip = (static_cast<uint32_t>(d[pos]) << 24) | (static_cast<uint32_t>(d[pos + 1]) << 16) |
                                (static_cast<uint32_t>(d[pos + 2]) << 8) | d[pos + 3];
            out.ips.push_back(ip);
        }
        pos += rdlen;
    }
    return out;
}

void HandleMdnsPacketLocked(State& s, const uint8_t* data, size_t size) {
    const MdnsParsed parsed = MdnsParse(data, size);
    if (parsed.queryService) {
        if (s.roomId != 0 && s.phase == Phase::Hosting && s.mdns.IsOpen() && !TailscaleOnly()) {
            const auto response = MdnsResponsePacket(s);
            s.mdns.SendTo(Netplay::Address{kMdnsIp, kMdnsPort}, response.data(), response.size());
        }
        return;
    }
    if (!parsed.sawPtr || parsed.port == 0 || parsed.ips.empty() || s.roomId != 0) {
        return;
    }
    for (const uint32_t ip : parsed.ips) {
        if (Netplay::IsTailscaleIp(ip) && false) {
            continue;
        }
        if (std::find(s.ownIps.begin(), s.ownIps.end(), ip) != s.ownIps.end() || ip == 0) {
            continue;
        }
        const Netplay::Address address{ip, parsed.port};
        if (std::find(s.unicastTargets.begin(), s.unicastTargets.end(), address) == s.unicastTargets.end()) {
            s.unicastTargets.push_back(address);
            RT_LOGF(RT_TAG_RUNTIME, "netplay: mDNS found host %s\n", Netplay::ToString(address).c_str());
        }
    }
}

std::filesystem::path HostsFile() {'''
        # Remove duplicate kMdnsService definition in inserted block (already added as constexpr above):
        mdns_code = mdns_code.replace('constexpr const char* kMdnsService = "_nsmbw._udp.local";\n\n', '')
        text = _replace_once(text, "std::filesystem::path HostsFile() {", mdns_code, "mdns helpers")

        # Thread: drain mDNS packets.
        text = _replace_once(
            text,
            """        if (s.roomId != 0) {
            HostTickLocked(s);
        } else {
            MemberTickLocked(s);
        }""",
            """        if (s.mdns.IsOpen()) {
            Netplay::Address mdnsFrom;
            for (int i = 0; i < 16; ++i) {
                const int gotMdns = s.mdns.ReceiveFrom(mdnsFrom, buffer.data(), buffer.size(), 0);
                if (gotMdns <= 0) {
                    break;
                }
                if (!TailscaleOnly()) {
                    HandleMdnsPacketLocked(s, buffer.data(), static_cast<size_t>(gotMdns));
                }
            }
        }
        if (s.roomId != 0) {
            HostTickLocked(s);
        } else {
            MemberTickLocked(s);
        }""",
            "mdns receive loop",
        )
        text = _replace_once(
            text,
            """        Send(s, Netplay::Address{Netplay::kDiscoveryMulticastIp, Netplay::kDefaultPort}, kRoomInfo, s.roomId, body);
    }
    static Clock::time_point lastState{};""",
            """        Send(s, Netplay::Address{Netplay::kDiscoveryMulticastIp, Netplay::kDefaultPort}, kRoomInfo, s.roomId, body);
        if (s.mdns.IsOpen() && !TailscaleOnly()) {
            const auto response = MdnsResponsePacket(s);
            s.mdns.SendTo(Netplay::Address{kMdnsIp, kMdnsPort}, response.data(), response.size());
        }
    }
    static Clock::time_point lastState{};""",
            "mdns host announce",
        )
        text = _replace_once(
            text,
            """            Send(s, Netplay::Address{Netplay::kDiscoveryMulticastIp, Netplay::kDefaultPort}, kDiscover, 0, shared.data);
            Send(s, Netplay::Address{0xFFFFFFFFu, Netplay::kDefaultPort}, kDiscover, 0, shared.data);""",
            """            Send(s, Netplay::Address{Netplay::kDiscoveryMulticastIp, Netplay::kDefaultPort}, kDiscover, 0, shared.data);
            if (s.mdns.IsOpen() && !TailscaleOnly()) {
                const auto query = MdnsQueryPacket();
                s.mdns.SendTo(Netplay::Address{kMdnsIp, kMdnsPort}, query.data(), query.size());
            }
            Send(s, Netplay::Address{0xFFFFFFFFu, Netplay::kDefaultPort}, kDiscover, 0, shared.data);""",
            "mdns browser query",
        )
        text = _replace_once(
            text,
            """    s.socket.Close();
    s.stop = false;
    s.phase = Phase::Off;""",
            """    s.socket.Close();
    s.mdns.Close();
    s.stop = false;
    s.phase = Phase::Off;""",
            "mdns close",
        )
        text = _replace_once(
            text,
            """    NoteOwnAddresses(s);
    s.unicastTargets.clear();
    s.phase = Phase::Hosting;""",
            """    s.mdns.OpenSharedMulticast(kMdnsPort, kMdnsIp);
    NoteOwnAddresses(s);
    s.unicastTargets.clear();
    s.phase = Phase::Hosting;""",
            "mdns host open",
        )
        text = _replace_once(
            text,
            """    NoteOwnAddresses(s);
    s.phase = Phase::Browsing;""",
            """    s.mdns.OpenSharedMulticast(kMdnsPort, kMdnsIp);
    NoteOwnAddresses(s);
    s.phase = Phase::Browsing;""",
            "mdns browse open",
        )
        _write(lobby, text)
        report.append("LAN discovery: standard mDNS/DNS-SD responder and browser for _nsmbw._udp.local")


def patch_posix_ios_guard(repo: pathlib.Path, report: list[str]) -> None:
    """Keep the POSIX Tailscale CLI helper off iOS (no subprocess spawning in the sandbox)."""
    lobby = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = _read(lobby)
    old_cond = "#elif defined(__APPLE__) || (defined(__linux__) && !defined(__ANDROID__))"
    new_cond = "#elif (defined(__APPLE__) && !(defined(TARGET_OS_IPHONE) && TARGET_OS_IPHONE)) || (defined(__linux__) && !defined(__ANDROID__))"
    changed = False
    if old_cond in text:
        text = _replace_once(text, old_cond, new_cond, "exclude iOS from POSIX tailscale CLI")
        changed = True
    if new_cond in text and "#include <TargetConditionals.h>" not in text:
        marker = "#if defined(_WIN32)\n#ifndef WIN32_LEAN_AND_MEAN"
        insert = "#if defined(__APPLE__)\n#include <TargetConditionals.h>\n#endif\n\n#if defined(_WIN32)\n#ifndef WIN32_LEAN_AND_MEAN"
        text = _replace_once(text, marker, insert, "TargetConditionals include")
        changed = True
    if changed:
        _write(lobby, text)
        report.append("LAN discovery: iOS excluded from POSIX Tailscale subprocess helper")


def patch_ios_manual_relaunch(repo: pathlib.Path, report: list[str]) -> None:
    """iOS cannot execv itself: keep session files ready, show close/reopen message, and allow slow relaunch."""
    start_h = repo / "runtime/include/netplay_start.h"
    text = _read(start_h)
    if "ManualRelaunchRequired" not in text:
        text = _replace_once(
            text,
            """// Writes the session NAND and the pending-session file, then restarts the game. Returns only on
// failure.
bool Restart(const NetplayLobby::Plan& plan);""",
            """// Writes the session NAND and the pending-session file, then restarts the game. Returns only on
// failure.
bool Restart(const NetplayLobby::Plan& plan);

// True on iOS where execv is not allowed: Restart leaves the session files ready and the player
// closes/reopens the app to enter the session.
bool ManualRelaunchRequired();""",
            "iOS manual relaunch declaration",
        )
        _write(start_h, text)

    start = repo / "runtime/src/netplay/netplay_start.cpp"
    text = _read(start)
    if "ManualRelaunchRequired()" not in text:
        if "#include <TargetConditionals.h>" not in text:
            text = _replace_once(
                text,
                """#elif defined(__APPLE__)
#include <fcntl.h>
#include <mach-o/dyld.h>""",
                """#elif defined(__APPLE__)
#include <fcntl.h>
#include <TargetConditionals.h>
#include <mach-o/dyld.h>""",
                "TargetConditionals include in netplay_start",
            )
        text = _replace_once(
            text,
            """bool RestartProcess() {""",
            """bool IosManualRelaunchRequired() {
#if defined(__APPLE__) && defined(TARGET_OS_IPHONE) && TARGET_OS_IPHONE
    return true;
#else
    return false;
#endif
}

bool RestartProcess() {""",
            "ManualRelaunchRequired definition",
        )
        text = _replace_once(
            text,
            """    WindowPlacementPersistence::Flush(true);
    if (!RestartProcess()) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: restarting into the session failed\\n");""",
            """    WindowPlacementPersistence::Flush(true);
    if (IosManualRelaunchRequired()) {
        RT_LOGF(RT_TAG_RUNTIME,
                "netplay: session %llu files are ready; iOS must close and reopen the app to enter it\\n",
                static_cast<unsigned long long>(plan.sessionId));
        return true;
    }
    if (!RestartProcess()) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: restarting into the session failed\\n");""",
            "iOS manual relaunch after session file write",
        )
        text = _replace_once(
            text,
            """    if (created <= 0 || now - created > 120 || now < created - 5) {""",
            """    const long long sessionFreshness = IosManualRelaunchRequired() ? 600 : 120;
    if (created <= 0 || now - created > sessionFreshness || now < created - 5) {""",
            "iOS longer pending session freshness",
        )
        text = _replace_once(
            text,
            """void EndSession() {
    PrepareToLeave();
    WindowPlacementPersistence::Flush(true);
    if (!RestartProcess()) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: restarting after the session failed\\n");
    }
}""",
            """void EndSession() {
    PrepareToLeave();
    WindowPlacementPersistence::Flush(true);
    if (IosManualRelaunchRequired()) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: iOS session ended; exiting so the next launch can reopen the lobby\\n");
        std::_Exit(0);
    }
    if (!RestartProcess()) {
        RT_LOGF(RT_TAG_RUNTIME, "netplay: restarting after the session failed\\n");
    }
}""",
            "iOS EndSession exit cleanly",
        )
        _write(start, text)

    ui = repo / "runtime/src/netplay/netplay_ui.cpp"
    text = _read(ui)
    if "manualRelaunch" not in text:
        text = _replace_once(
            text,
            """    int countHintFrames = 0;
    bool restarting = false;""",
            """    int countHintFrames = 0;
    bool restarting = false;
    bool manualRelaunch = false;  // iOS: message screen whose OK exits so the app can be reopened""",
            "manualRelaunch UI field",
        )
        text = _replace_once(
            text,
            """            if (!NetplayStart::Restart(plan)) {
                g_ui.restarting = false;
                ShowMessage("Couldn't start the session on this device.", Screen::Lan);
            }""",
            """            if (NetplayStart::Restart(plan)) {
                if (NetplayStart::ManualRelaunchRequired()) {
                    g_ui.manualRelaunch = true;
                    ShowMessage("Room started. Close and reopen this app to join.", Screen::Lan);
                }
            } else {
                g_ui.restarting = false;
                ShowMessage("Couldn't start the session on this device.", Screen::Lan);
            }""",
            "iOS manual relaunch message",
        )
        text = _replace_once(
            text,
            """    case Screen::Message:
        if (confirm || back) {
            NetplayLobby::Stop();
            Show(g_ui.afterMessage);
        }
        break;""",
            """    case Screen::Message:
        if (confirm || back) {
            NetplayLobby::Stop();
            if (g_ui.manualRelaunch) {
                g_ui.manualRelaunch = false;
                RT_LOGF(RT_TAG_RUNTIME, "netplay ui: iOS manual relaunch; closing app\\n");
                std::_Exit(0);
            }
            Show(g_ui.afterMessage);
        }
        break;""",
            "manual relaunch message exit",
        )
        _write(ui, text)

    session = repo / "runtime/src/netplay/netplay_session.cpp"
    text = _read(session)
    if "const auto silenceLimit" not in text:
        text = _replace_once(
            text,
            """        const int path = s.IsHost() ? missing : 0;
        if (s.lostSlot < 0 && waitedFor > std::chrono::seconds(12) &&
            Clock::now() - s.remotes[path].lastHeard > std::chrono::seconds(12)) {""",
            """        const int path = s.IsHost() ? missing : 0;
        // A device never heard from yet may still be starting or manually reopening the app (iOS
        // manual relaunch); allow a longer initial join window than mid-session silence.
        const auto silenceLimit =
            s.remotes[path].heard ? std::chrono::seconds(12) : std::chrono::seconds(60);
        if (s.lostSlot < 0 && waitedFor > silenceLimit &&
            Clock::now() - s.remotes[path].lastHeard > silenceLimit) {""",
            "iOS initial join grace",
        )
        _write(session, text)

    # Make the public NetplayStart::ManualRelaunchRequired() wrapper available outside the anonymous namespace.
    text = _read(start)
    if "bool ManualRelaunchRequired() {\n    return IosManualRelaunchRequired();\n}" not in text:
        text = _replace_once(
            text,
            "} // namespace\n\nbool Restart(const NetplayLobby::Plan& plan) {",
            "} // namespace\n\nbool ManualRelaunchRequired() {\n    return IosManualRelaunchRequired();\n}\n\nbool Restart(const NetplayLobby::Plan& plan) {",
            "public ManualRelaunchRequired wrapper",
        )
        _write(start, text)

    report.append("LAN iOS: manual relaunch session files/message and longer initial join grace")


def patch_input_delay_slider(repo: pathlib.Path, report: list[str]) -> None:
    """Fix the LAN input-delay slider refusing to leave auto: save on change, not only on release."""
    overlay = repo / "runtime/src/settings_overlay.cpp"
    text = _read(overlay)
    if "ImGui::SliderInt(\"Input delay\", &delay, 0, 20, delay == 0 ? \"auto\" : \"%d frames\",\n" in text:
        return
    old = """    int delay = RuntimeConfigFile::NetplayInputDelay();
    ImGui::SetNextItemWidth(180.0f);
    ImGui::SliderInt("Input delay", &delay, 0, 20, delay == 0 ? "auto" : "%d frames");
    if (ImGui::IsItemDeactivatedAfterEdit()) {
        RuntimeConfigFile::SetNetplayInputDelay(delay);
    }"""
    new = """    int delay = RuntimeConfigFile::NetplayInputDelay();
    ImGui::SetNextItemWidth(180.0f);
    if (ImGui::SliderInt("Input delay", &delay, 0, 20, delay == 0 ? "auto" : "%d frames",
                         ImGuiSliderFlags_AlwaysClamp)) {
        RuntimeConfigFile::SetNetplayInputDelay(delay);
    }
    ImGui::SameLine();
    if (ImGui::SmallButton("-##input_delay")) {
        RuntimeConfigFile::SetNetplayInputDelay(std::max(0, delay - 1));
    }
    ImGui::SameLine();
    if (ImGui::SmallButton("+##input_delay")) {
        RuntimeConfigFile::SetNetplayInputDelay(std::min(20, delay + 1));
    }"""
    text = _replace_once(text, old, new, "input delay slider change handling")
    _write(overlay, text)
    report.append("LAN settings: input-delay slider saves live and has -/+ step buttons")
