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
    if "constexpr uint8_t kVersion = 3;  // 3: LAN stability packets" not in text:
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
