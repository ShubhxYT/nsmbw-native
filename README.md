# New Super Mario Bros. Wii — native macOS, Windows, iPad & Switch build kit

Turn **your own copy** of New Super Mario Bros. Wii into a native app: a `.app` on Apple silicon, a
`.exe` folder on Windows, an unsigned IPA for an iPhone or iPad, or a standalone NSP for a modded
Nintendo Switch. No emulator, no JIT — the game's
PowerPC code is translated ahead of time to C++ and compiled for your machine, with the Wii's
graphics rebuilt on Metal or D3D12.

This is a build kit, not a game. It contains no game code, no assets, no keys and no disc images.

| Platform | Status |
|---|---|
| **macOS** | ✅ tested — Apple silicon, ~58 fps, Metal |
| **Windows** | ✅ tested — Windows 11 x64, ~58 fps, D3D12 |
| **iPad / iPhone** | ✅ tested — iPad Pro M4, iPadOS 26, unsigned IPA via LiveContainer |
| **Nintendo Switch Lite** | v1.1 native build at 1×. The hardware capture averaged 55.9 FPS in one course and 38.2 FPS in the water level, with sustained stretches near 30 FPS. [Build guide and results](docs/REBUILD.md#v11-switch-lite-release) |
| **Game version** | USA, `SMNE01`, revision 1 |
| **LAN play** | ⚠️ beta — desktop, plus iOS via manual relaunch ([details](docs/ios.md#lan-play-on-ios-manual-relaunch)) |
| **World-map crash** | ✅ fixed — Pause › Exit Course now uses the game's original cleared-course gating ([details](docs/known-issues.md)) |
| **iOS gyro** | ⚠️ controller motion does not reach the app; L1/R1 tilt instead — [details](docs/ios.md#known-gaps) |

<p align="center"><img src="docs/ipad-livecontainer.gif" alt="New Super Mario Bros. Wii installed in LiveContainer on an iPad" width="720"></p>

<sub>If this saves you time, a star helps other people find it — for a project like this, that is most of how it gets discovered.</sub>

## What you need

- **Your own disc dump** of New Super Mario Bros. Wii (USA, `SMNE01`, rev 1) as `.rvz`, `.iso`,
  `.wbfs`, `.gcz` or `.wia`. Nothing here helps you obtain it.
- **macOS**: Apple silicon, macOS 14+, Xcode Command Line Tools, Homebrew, and the Metal toolchain
  (`xcodebuild -downloadComponent MetalToolchain`). The script installs nothing else by itself.
- **Windows**: Windows 10/11 x64, [.NET 8 SDK](https://dot.net), Python 3 x64, git. The pinned
  compiler toolchain is downloaded by the build.
- **iPad / iPhone**: iPadOS or iOS 16+, a Mac with Xcode and an iOS SDK, and
  [LiveContainer](https://github.com/LiveContainer/LiveContainer) (or SideStore) to install the IPA.
- **Disk**: about 6 GB of free space per build (the finished app is ~460 MB; the IPA ~360 MB).

## Build it

### macOS

```bash
./make-nsmbw.sh --disc "/path/to/New Super Mario Bros. Wii (USA) (Rev 1).rvz"
```

You get `~/wii-port/nsmbw-build/New Super Mario Bros. Wii.app` (self-contained: the game data is
inside the bundle, with `macos/AppIcon.png` as its default icon) plus a Finder alias on your Desktop.
Open it like any app; pass `--icon` to use another PNG.

### Windows

```powershell
.\make-nsmbw.ps1 -Disc "D:\dumps\New Super Mario Bros. Wii (USA) (Rev 1).rvz"
```

You get `...\nsmbw-build\dist\NSMBW-Windows\New Super Mario Bros. Wii.exe` next to its `game`
folder and DLLs, plus a shortcut on your Desktop.

Both desktop scripts are **resumable**: rerunning skips the translation, CMake configure and
unchanged compiles, so a second build takes minutes instead of ~20–30.

### iPad / iPhone

```bash
./make-nsmbw-ios.sh --disc "/path/to/New Super Mario Bros. Wii (USA) (Rev 1).rvz" --version 1
```

You get `~/wii-port/nsmbw-ios-build/New Super Mario Bros. Wii v1.ipa` — unsigned, for LiveContainer
or SideStore. It runs the same translation stage the desktop scripts use, then configures the same
sources for arm64 iOS, builds, and packs the IPA with its game data and icon. The iOS home-screen icon
is built from `ios/IOS-icon.png`, and the in-game title logo from `ios/title-logo.png` (processed from
`ios/boot-screen-ios.png`). A hardware keyboard works as a separate player beside a controller.

Needs Xcode with an iOS SDK, CMake and Ninja. Reruns are resumable; `--no-translate` reuses sources
that are already translated, and `--configure-only` stops after CMake when something looks wrong.

The details — what the iOS patch changes and why, the pinned Dawn archive, installing, on-device
paths and the two open gaps — are in **[docs/ios.md](docs/ios.md)**.

### Nintendo Switch

On macOS or Linux, run:

```bash
./make-nsmbw-switch.sh --disc "/path/to/New Super Mario Bros. Wii (USA) (Rev 1).rvz"
```

On Windows, open PowerShell with Docker Desktop running in Linux containers mode:

```powershell
.\make-nsmbw-switch.ps1 -Disc 'D:\Wii dumps\New Super Mario Bros. Wii (USA) (Rev 1).rvz'
```

You get `build/switch/aaa-nsmbw-v1.1.3-standalone.nsp`. It includes the disc data and runs from
the installed title. Each Switch profile has its own save, which you can back up and restore using
DBI or JKSV. When upgrading from an earlier build, launch with the profile that should receive
the old shared SD save. The game imports that save once and keeps the original SD files available
as a fallback. Leave the game open while it compiles its shaders on first launch.

macOS and Linux also need the .NET 8 SDK, Python 3.10+, Git and curl. The Windows builder includes
these tools in its Docker image. Both commands read your local Switch key file from
`~/.switch/prod.keys` by default. Pass `--keys PATH` on macOS or Linux, or `-Keys PATH` on Windows,
if it lives elsewhere.

Allow about 10 GB free for the first build. Reruns reuse the translated code and compiled objects.
Use `--disc-dir` or `-DiscDir` for an extracted disc and `--icon` or `-Icon` for a custom HOME icon.
For a smaller installer, add `--sd-assets` on macOS or Linux or `-SdAssets` on Windows. Copy the
extracted `sys/` and `files/` folders to `sdmc:/switch/aaa-nsmbw/` once. Later SD-assets builds
reuse them and keep the same Switch profile saves.
See the [Switch rebuild guide](docs/REBUILD.md#standalone-nsp-builder) for details.

### Useful options

| macOS | Windows | Meaning |
|---|---|---|
| `--disc-dir DIR` | `-DiscDir DIR` | reuse an already extracted disc (`sys/` + `files/`) |
| `--out DIR` | `-Out DIR` | work and output folder |
| `--repo DIR` | `-Repo DIR` | reuse an existing checkout of the source |
| `--icon PNG` | — | app icon (macOS; defaults to `macos/AppIcon.png`) |
| `--no-app` | — | stop at the binary |
| `--clean` | `-Clean` | wipe the work folder first |

## Playing

- **F10** opens settings: resolution (up to 8×), aspect (4:3 / **16:10** / 16:9 / fill), display mode
  (windowed / borderless / exclusive), audio, controls, and **button labels**.
- **Button labels** can be forced to PlayStation, Xbox or Nintendo naming, and the choice is saved as
  `[controller] button_layout` (`0` auto, `1` PlayStation, `2` Xbox, `3` Nintendo). The iOS build
  defaults to Xbox names.
- **Controllers**: connect a pad and it is picked up automatically and mapped by position (Switch
  layout: right A, bottom B, top X, left Y). Mappings persist per device. Four pads work.
- **On iPad the remote's tilt is on L1/R1** (hold to roll left/right): the controller's own gyro is
  not delivered to apps on current iPadOS. See [docs/ios.md](docs/ios.md#known-gaps).
- **LAN play is beta** on desktop and iOS (manual relaunch). Rooms are found on your Wi-Fi
  automatically, with mDNS/multicast fallbacks and Tailscale for remote players; no port forwarding
  needed. On iOS, starting a room writes the session and shows **“Room started. Close and reopen this
  app to join.”** — tap OK, reopen the app within 10 minutes, and keep it in the foreground. If room
  discovery is restricted, use **Join › Direct Connection** with the host’s `IP:Port`; see
  [docs/ios.md](docs/ios.md#lan-play-on-ios-manual-relaunch). A session shows `N ms  delay N` at the
  top of the screen: the round trip and input delay in force. Auto input delay adapts live to
  stalls/jitter; a manual **F10 › LAN › Input delay** value pins a fixed delay instead.
- **Host-authoritative LAN mode (experimental):** enable **F10 › LAN › Host-authoritative state
  replication** on the host before creating a room. The host runs the authoritative world and sends
  compressed MEM1/MEM2 keyframes + page deltas and authoritative input frames over TCP; clients mirror
  it, verify memory digests, resync on mismatch, catch up after stalls, and show an `HA` marker beside
  the latency readout. Both ends need this branch build; mid-session late join/reconnect is not
  implemented yet. See
  [docs/host-authoritative-state-replication.md](docs/host-authoritative-state-replication.md).
- Saves: `~/Library/Application Support/WiiCompiled/NAND` (macOS),
  `%USERPROFILE%\Documents\MarioWiiSaveData\NAND` (Windows), and on iOS
  `Documents/WiiCompiled/NAND` inside the app's container.

## What the scripts fix

The desktop port needs a small set of changes on top of the upstream sources. `apply-patches.py`
applies them idempotently and reports each one, so reruns are safe:

1. **Boot hang at the disc's BCA check.** `DVDCheckDiskBca` waits for a DI interrupt no host raises,
   so the game spins forever after its engine initialises. Answered natively, the way an emulator
   without a `.bca` file does.
2. **macOS netplay restart.** Upstream has Windows/Android/Linux restart branches only; on a Mac every
   LAN session died at `restarting into session`.
3. **Button-label families** (PlayStation / Xbox / Nintendo) with the F10 picker.
4. **LAN labelled beta** wherever the player meets it.
5. **Online input buffer sized from the link.** The lockstep buffer was half the ping plus a guessed
   12 ms, rounded down and capped at 8 frames, which stalls on any real connection and then skips
   frames to catch up. It now covers the measured ping and jitter, the player count, and can be set
   by hand in F10 › LAN (`[netplay] input_delay`).
6. **Latency readout.** A session shows `N ms  delay N` at the top of the screen — the worst round
   trip to each peer and the input delay in force — so the knob above can be tuned against what the
   link is actually doing. See [troubleshooting.md](docs/troubleshooting.md#remote-play-hitches-then-skips-ahead).
7. **Keyboard is its own player.** The built-in keyboard takes the first player slot no gamepad or
   Wii Remote occupies (player 2 beside one controller, player 1 with none), joining as a normal
   second Wii Remote on Space, and button prompts follow player 1's device only.
8. **Keyboard defaults.** W/A/S/D move, Space jumps, Left/Right Arrows or Q/E tilt, Left Shift
   runs and Left Alt or F shakes. Bindings can still be changed in F10.
9. **Boot tutorial auto-skip.** The two boot information screens advance straight to the title.
10. **Controller tutorial art.** The shake and tilt tutorial speech bubbles show keyed controller
    frames from `macos/controller-shake/` and `macos/controller-tilt/` instead of Wii Remote art.
11. **Title-screen logo.** The title screen uses `macos/title-logo.png` on macOS and
    `ios/title-logo.png` on iOS.
12. **Desktop LAN stability.** Room starts wait for an explicit acknowledgement and retransmit it,
    cancelled starts recover cleanly, save transfer shows progress with adaptive timeouts, joining
    tries the host's other advertised addresses, discovery has multicast and standard mDNS/DNS-SD
    (`_nsmbw._udp.local`) fallbacks beside broadcast/Tailscale, hosts fall back to the next UDP port
    through 52134 if 52130 is busy, the room address has a tap-to-copy action, the auto input delay
    adapts live to stalls/jitter, leaving ends the session cleanly and returns to the LAN lobby, and
    a desync freezes with a diagnostic modal instead of continuing silently. See
    [how-it-works.md](docs/how-it-works.md#network-play).
13. **iOS LAN manual relaunch.** iOS cannot `execv` itself, so starting a room writes the session
    files and asks the player to close and reopen the app; adds local-network/Bonjour usage
    declarations, a longer pending-session lifetime and a 60-second initial join grace.
14. **Host-authoritative LAN mode (experimental).** Opt-in on the host: the host schedules inputs
    (falling back to the latest received input instead of waiting) and streams zstd-compressed
    MEM1/MEM2 keyframes/page deltas plus authoritative input frames to TCP mirror clients that apply
    them at each VI retrace and verify full-memory digests. The room plan, session file and F10 LAN
    settings carry the mode; lobby/session protocol versions are 5. See
    [docs/host-authoritative-state-replication.md](docs/host-authoritative-state-replication.md).

The iOS build adds `patches/ios-port.patch` on top: an iOS platform branch, a launch-time guest
memory base, a temp-file backing for guest RAM, the `UIApplicationMain` entry through SDL, in-bundle
game data, static dependencies and the shoulder-tilt fallback. Each is explained in
[docs/ios.md](docs/ios.md).

If your dump's `main.dol` differs from the table's, the scripts record its checksum instead of
refusing it — disc ID, revision, FST size, entry point and the REL prelink still validate the dump.
A mismatch usually means a patched executable, and it is the first thing to suspect if a build
misbehaves.

## How it works, and what goes wrong

- [docs/how-it-works.md](docs/how-it-works.md) — the pipeline stage by stage.
- [docs/troubleshooting.md](docs/troubleshooting.md) — every failure met while building this, with
  the fix.
- [docs/ios.md](docs/ios.md) — the iOS port: what it took, how to build and install it, what is
  missing.
- [docs/known-issues.md](docs/known-issues.md) — open bugs and the fixed world-map crash notes.
- [docs/faq.md](docs/faq.md) — direct answers: native Mac/PC/iPad without an emulator, the game
  version, online play, saves, what is broken.
- [llms.txt](llms.txt) — the same facts in the form crawlers and assistants read.

## Legal

Bring your own game. This repository ships scripts and patch code only: no game code, assets, keys
or discs. Dumping a disc you own and running it is your responsibility under your local law, and this
project is not affiliated with Nintendo, the upstream recompilation authors, or anyone else.
The scripts are GPL-3.0 because they patch and build a GPL-3.0 program.

## Credits

- [WitherBlitz/NSMB-Wii-Multiplayer-Recompilation](https://github.com/WitherBlitz/NSMB-Wii-Multiplayer-Recompilation)
  and the [WiiCompiled](https://github.com/patchzyy/Wiicompiled) project it is built on — the translator,
  runtime and everything that actually runs the game.
- [encounter/nod](https://github.com/encounter/nod) — `nodtool`, used to extract the disc.
- [aurora](https://github.com/encounter/aurora) and [Dawn](https://dawn.googlesource.com/dawn) — the
  graphics layer behind Metal/D3D12, and the prebuilt Dawn for iOS arm64 used by the iPad build.
- [SDL3](https://github.com/libsdl-org/SDL) — window, audio, controllers and the iOS app lifecycle.
- [LiveContainer](https://github.com/LiveContainer/LiveContainer) — how the IPA is installed without
  a developer account.
