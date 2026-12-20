"""Stability fixes for crashes in the recompiled game."""

from __future__ import annotations

import pathlib
import re


def _read(path: pathlib.Path) -> str:
    return path.read_text()


def _write(path: pathlib.Path, text: str) -> None:
    path.write_text(text)


def patch_world_map_crash(repo: pathlib.Path, report: list[str]) -> None:
    """Keep Exit Course limited to courses the game allows, avoiding the world-map crash."""
    pause_exit = repo / "runtime/src/hle/pause_exit.cpp"
    text = _read(pause_exit)
    if "PauseExitPassthrough_800b4de0" not in text:
        _write(
            pause_exit,
            """// dGameCom::isNowCourseClear (0x800B4DE0) is left as the game wrote it.
//
// A previous port patch overrode it to return "cleared" for every non-ambush course so the pause
// menu's Exit Course was available in uncleared courses. That let pause-exit run from a course that
// had never been cleared (dScStage_c::m_exitMode 2); the world map then loaded with stale animation
// state and crashed in LytBase_c::AnimeStartSetup (0x800C92F0). Exit Course stays limited to the
// courses the game itself allows (cleared courses and the cannon course).
//
// This pass-through native is still registered at 0x800B4DE0 because the generated indirect
// dispatch profile for this build does not list that address; without a native winner, startup
// validation stops with "Generated indirect dispatch profile 'base' omits translated winner
// 0x800b4de0". It forwards to the game's own translated function and changes nothing.
#include "abi_bridge.h"

extern "C" void func_800B4DE0(CpuContext* ctx);  // the translated dGameCom::isNowCourseClear

extern "C" void PauseExitPassthrough_800b4de0(CpuContext* ctx) {
    func_800B4DE0(ctx);
}

REGISTER_NATIVE_FUNCTION_AS(0x800B4DE0, PauseExitPassthrough_800b4de0, "PauseExitPassthrough_800b4de0");
""",
        )
        report.append("world-map crash: restored original Exit Course gating (pass-through native at 0x800B4DE0)")

    lobby = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = _read(lobby)
    if "constexpr uint8_t kVersion = 4;" not in text:
        text, count = re.subn(
            r"constexpr uint8_t kVersion = 3;[^\n]*",
            "constexpr uint8_t kVersion = 4;  // 4: Exit Course restored to the game's cleared-course gating",
            text,
            count=1,
        )
        if count:
            _write(lobby, text)
            report.append("netplay lobby protocol version bumped to 4")

    session = repo / "runtime/src/netplay/netplay_session.cpp"
    text = _read(session)
    if "constexpr uint8_t kVersion = 4;" not in text:
        text, count = re.subn(
            r"constexpr uint8_t kVersion = 3;[^\n]*",
            "constexpr uint8_t kVersion = 4;  // 4: Exit Course restored to the game's cleared-course gating",
            text,
            count=1,
        )
        if count:
            _write(session, text)
            report.append("netplay session protocol version bumped to 4")
