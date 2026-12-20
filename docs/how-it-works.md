# How it works

New Super Mario Bros. Wii is a Wii game: PowerPC CPU, big-endian, fixed-function GX graphics. This
kit does not emulate any of that at runtime. It translates the game ahead of time and compiles the
result, so the finished app runs native code on your CPU.

```
your disc
   │  nodtool extract
   ▼
sys/ + files/            extracted disc (338 MB)
   │  unpack_game.py      copies main.dol, unpacks the four boot RELs
   │  prelink_rels.py     links the RELs the way the game links them at boot
   ▼
game/                    main.dol + one synthetic nsmbw_linked.rel
   │  Translator.Cli     39,114 functions → C++
   ▼
generated/               function sources + build shards
   │  cmake + ninja      compiles shards + the runtime (Dawn, SDL3)
   ▼
WiiCompiled             the game, as a native program
   │  packaging
   ▼
.app (macOS)  /  .exe + game/ (Windows)
```

## The four moving parts

**1. The translator.** Reads the PowerPC executable and writes C++ where each instruction becomes a
plain statement against a CPU context. That is why the build takes tens of minutes: it is compiling a
game, not loading one. `--threads`/`-Jobs` control the parallelism.

**2. The runtime.** Stands in for the Wii's operating system (threads, timers, NAND, disc, audio,
controllers) and implements the GX graphics API on top of Dawn — Metal on macOS, D3D12 or Vulkan on
Windows. Upstream calls it WiiCompiled; the output binary keeps that name.

**3. The patches** (`apply-patches.py`). The fixes the game needs that upstream does not have:

| Patch | Why |
|---|---|
| BCA check | The game polls the disc's burst-cutting area (a lead-in area no host extraction carries) and spins on a DI interrupt that never comes. Answered natively as "no BCA". |
| macOS netplay restart | Upstream relaunches the process to enter a LAN session, but only has Windows/Android/Linux branches — on macOS it fell through to `_Exit(0)`, killing every session. |
| Guest RAM temp | The unlinked guest-memory backing file prefers the session's `TMPDIR` over a hard-coded `/tmp`. |
| Tutorial art | The shake and tilt tutorial bubbles show keyed controller frames (`macos/controller-shake/`, `macos/controller-tilt/`) instead of the Wii Remote pictures; Aurora's texture-override table grows from 8 to 32 slots to hold them. |
| Title logo | The title-screen logo is replaced with `macos/title-logo.png` on macOS and `ios/title-logo.png` on iOS. |
| Boot screens | The two boot information screens auto-advance to the title. |
| Keyboard player | The built-in keyboard takes the first free player slot as a normal Wii Remote, and prompts follow player 1's device only. |
| Keyboard defaults | W/A/S/D move, Space jump, Left/Right Arrows or Q/E tilt, Left Shift run, Left Alt or F shake. |
| Button labels | PlayStation / Xbox / Nintendo naming, selected in F10, saved as `[controller] button_layout`. |
| LAN beta label | Rooms can fail to start; the player is told before joining one. |
| Input buffer | Lockstep can only run as fast as the slowest input, so the buffer must cover the real ping and jitter. It was half the round trip plus a fixed 12 ms, rounded down, capped at 8 frames — too small for anything past a LAN, which shows up as a hitch followed by frames skipping to catch up. |
| Latency readout | A session shows `N ms  delay N` at the top of the screen — the worst round trip to each peer and the input delay in force — so the buffer can be tuned against the link. |
| LAN stability | Reliable start acknowledgement/cancellation, fallback host addresses and multicast discovery, save-transfer progress/timeouts, live adaptive input delay, clean leave/end handling and a paused desync diagnostic for desktop LAN sessions (`lan_patches.py`). |
| Host-authoritative LAN mode | Experimental opt-in host mode: host resolves inputs without waiting on slow clients and streams zstd-compressed MEM1/MEM2 keyframes/page deltas plus authoritative input frames to TCP mirror clients that apply them per VI retrace and verify memory digests; F10 LAN toggle, room-plan/session handoff, `HA` HUD marker (`host_authority.py`, `poc/runtime/hasr_live.cpp`). |

**4. The packaging.** On macOS the app is self-contained: the binary and its runtime assets
(`dsp_coef.bin`, pipeline cache, `cacert.pem`, bootstrap NAND seeds) live in `Contents/MacOS/bin`,
the extracted disc in `Contents/Resources/game`, and the launcher writes a `dvd_root` pointing at it
if the player has not set one. On Windows the exe sits beside `game\` and its DLLs, and the script
only copies what runs — not the compiler's libraries.

## Why a dump can differ

The sources pin a `main.dol` checksum per game version. A dump whose executable differs is usually a
patched one (region-free or video-mode patches), not a different game. The scripts check the rest of
the identity — disc ID, revision byte, FST size, entry point, and whether the REL prelink predicts
the same load addresses — and if all of that agrees, they record the new checksum and continue, with a
warning that names it as the first suspect for later misbehaviour.

## Network play

Rooms are discovered by UDP broadcast on port 52130, with multicast as a fallback, and by asking
devices in `tailscale status` and the remembered-device list. Joining tries the host's other
advertised addresses if the first is silent. Starting a room sends the host's save in chunks with
progress and checksum verification; every player must acknowledge the start, and a missing
acknowledgement is retransmitted until it arrives (a cancelled or failed start returns the room to
the lobby instead of hanging).

A session copies the host's save into a per-session NAND, restarts both programs into it and runs them
in lockstep with an input delay. On exit the host's session save is copied back over its own save; a
host that was killed has it recovered at next launch. Joiners keep no save — the host's world is the
session. Leaving sends a goodbye that ends the session cleanly for the other players, and if a device
disappears or the memory hashes disagree, the frame pauses and a modal reports the player/frame rather
than continuing out of sync.

An experimental **host-authoritative** mode is also available on this branch (F10 › LAN settings on
the host). Instead of exchanging only inputs, the host schedules all player inputs and streams
compressed MEM1/MEM2 keyframes and page deltas plus its authoritative input frames over TCP to
clients, which mirror the state at each VI retrace and verify full-memory digests. The host does not
wait for client simulation; if a client's exact input record is late it continues with that slot's
latest received input. See [host-authoritative-state-replication.md](host-authoritative-state-replication.md)
for the protocol, measurements, and remaining limits (late join/reconnect and real-device testing).

Because it is lockstep, latency is a buffer, not a prediction: every device must hold each frame until
every player's input for it has arrived. The automatic buffer starts from the worst measured round
trip and its spread, plus one extra one-way trip in three and four player sessions (the host relays a
client's input on to the others). During play the host also watches stalls/jitter reported by every
device: it raises the delay quickly when a frame waits, and lowers it slowly once the link is stable.
Every device switches at the same announced frame, filling an increase with the last held input and
dropping already-buffered samples on a decrease, so no sent input is overwritten. A manual value in
F10 › LAN pins a fixed delay instead.

Recovery and discovery details: an ended or desynced session is not mid-frame rejoined (no state
snapshot/rollback); the modal ends it cleanly, keeps the host's session save, restarts, and the
restarted process returns to the LAN lobby — the host reopens a room with the same size/save and a
joiner goes back to the room list. Discovery uses UDP broadcast, an IPv4 multicast fallback, a
standard mDNS/DNS-SD responder and browser (`_nsmbw._udp.local`), remembered devices and each
desktop's Tailscale peer list. If UDP 52130 is busy, the host tries the next ports up to 52134 and
reports that fallback in its room address; direct connection already supports an explicit port. The
room screen shows the host's `IP:Port` with a tap-to-copy action for the address.

## The iOS build

iOS runs the same translated code and the same runtime; three things differ, and each is explained in
[ios.md](ios.md):

- **Guest memory is based at launch, not at build time.** The generated code addresses guest memory
  through `MemoryInline::FlatRead32(offset)`, so the base is one macro. Desktop keeps it a constant;
  iOS reserves the arena wherever the kernel allows and publishes that address.
- **Guest RAM is an unlinked file** in the app's own temporary directory: iOS has no `memfd_create`
  and denies POSIX shared-memory objects, and the design needs one backing store mapped twice.
- **SDL owns the app lifecycle.** The product sets `SDL_MAIN_HANDLED`, so on iOS `main` hands control
  to `SDL_RunApp`, which runs `UIApplicationMain` and calls back into the runtime.

The app carries its disc data in the bundle (`game/`), writes config, logs and saves to
`Documents/WiiCompiled`, and is packaged as an unsigned IPA for LiveContainer.
