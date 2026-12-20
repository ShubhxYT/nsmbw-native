# Known issues

Open problems, with everything that is known about them so far. Each one lists what was ruled out,
because that is usually the expensive part to rediscover.

## Crash returning to the world map after a course ends

**Status:** fixed. The trigger was the port's override of `dGameCom::isNowCourseClear`
(`runtime/src/hle/pause_exit.cpp`), which made Pause › Exit Course available in courses that had
never been cleared. Leaving an uncleared course that way set `dScStage_c::m_exitMode = 2`; the world
map then loaded with stale layout-animation state and stopped in:

```
Unhandled C++ exception: Memory access violation at 0x55440011 (+0x4) :: no mapped region
Active target: AnimeStartSetup__9LytBase_cFib (0x800C92F0)
Scene: WORLD_MAP, immediately after autosave: course left (exit mode 2)
```

The fix in `crash_patches.py` restores the game's original cleared-course / cannon-course gating
for Exit Course. Pause-menu Settings and every other port patch are unchanged. The port still
registers a pass-through native at `0x800B4DE0` that forwards to the translated
`dGameCom::isNowCourseClear`: the generated base indirect-dispatch table for this translation omits
that address, so without a native winner startup validation aborts with
`Generated indirect dispatch profile 'base' omits translated winner 0x800b4de0`.

The LAN lobby/session protocol versions were bumped to 4 because deterministic sessions must use
the same fallback behavior on every peer. Platforms with the old build need to rebuild/update.

The earlier logs showing exit modes 0 and 1 were incomplete; the captured macOS and iOS fault dumps
all show exit mode 2 immediately before the crash. Normal course completion and lost-course paths
remain unchanged.

## Controller gyro does not reach the app on iPadOS

**Status:** open, and not specific to this port.

A DualShock 4 or DualSense connected to an iPad delivers buttons, sticks and rumble, but no motion
data: `GCController.motion` never produces samples for the app. The game's shaking and tilting
gestures therefore do nothing.

Evidence that this is the platform, not this build:

- [Moonlight iOS issue #725](https://github.com/moonlight-stream/moonlight-ios/issues/725) — open
  since September 2026, reported on **iPadOS 27**: *"standard controls … and rumble function
  normally, gyro data (`GCMotion`) is not forwarded"*, and the reporter notes the app's source does
  handle `GCMotion`.
- [Moonlight PR #664](https://github.com/moonlight-stream/moonlight-ios/pull/664) — the community
  workaround is to use the **device's** gyro through CoreMotion, because the controller's is not
  available.

What this port does instead: **L1 / R1 roll the emulated remote** left and right, which is what the
tilting platforms and the other motion-driven spots read.

What would move it forward: a build that reads `GCController.motion` directly (bypassing SDL) and
logs raw samples. That has not been attempted here, because the reports above show mature apps doing
exactly that and still receiving nothing on current iPadOS.

## LiveContainer replaces the app's data container when the app is reinstalled

**This is not a bug in the port, but it loses saves if you are not ready for it.**

Under LiveContainer an app's data lives in `Data/Application/<uuid>/Documents/…`. Installing an IPA
over an existing install replaces that container: the app is given a new UUID, its data is migrated
into it, and the old container is deleted. Anything that lived only inside the old container is
gone — including, if the migration does not cover it, save files.

**Keep backups outside that folder.** Copy the save somewhere of your own (a folder such as
`Blip/` in the same container, or iCloud Drive) after a session:

| Platform | Save to copy |
|---|---|
| iPad / iPhone | `Documents/WiiCompiled/NAND/title/00010000/534d4e45/data/wiimj2d.sav` |
| macOS | `~/Library/Application Support/WiiCompiled/NAND/title/00010000/534d4e45/data/wiimj2d.sav` |
| Windows | `%USERPROFILE%\Documents\MarioWiiSaveData\NAND\title\00010000\534d4e45\data\wiimj2d.sav` |

The world map writes the save when a course ends, so copy it after returning to the map rather than
mid-course.

## LAN play is beta

Rooms can fail to start or drop. See [troubleshooting.md](troubleshooting.md#lan-play-rooms-are-not-found-or-fail-to-start)
for the buffer, discovery and tunnel notes. This is a known limitation of the mode, not a bug report.
