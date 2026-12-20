# Host-authoritative state replication: research and POC

Status: **research / throwaway proof of concept** on branch
`feature/host-authoritative-state-replication`. Nothing here is integrated into production netplay
or `apply-patches.py`.

## Question

Our LAN mode is deterministic lockstep: every device runs the full recompiled game and exchanges
controller inputs. What would it take to replace or augment that with **host-authoritative state
replication**, where the host runs the authoritative simulation and clients receive authoritative
world state?

## Short answer

For New Super Mario Bros. Wii there is no engine-level entity/state model to replicate. The "game
server" is the complete translated Wii program plus the runtime's HLE devices and host-side
threading/GPU/audio state. So host-authoritative state replication splits into two hard problems:

1. **Getting the state out of the host and to the client.** The POC shows this is affordable for
   guest RAM using periodic snapshots plus page deltas: ~390 KiB/frame raw in a stage (~23 MiB/s at
   60 Hz), compressed to ~50 KiB/frame (~3 MiB/s) with `zstd -3`; a full 152 MiB keyframe
   compresses to ~17 MiB. A real UDP fragmentation/reassembly receiver reconstructed the stream
   byte-exactly over 120 frames with zero CRC errors.
2. **Making the client use that authoritative state.** This is the blocker. A passive receiver can
   reconstruct a byte-exact memory image. Making a *running client* display or continue from it
   requires either (a) restoring the complete game execution state (native fiber stacks, CPU
   contexts, HLE devices, GPU/audio state), (b) streaming the host's rendered output / GPU work
   instead of game logic, or (c) writing deep game-specific state hooks. None of those is solved by
   a memory delta stream alone.

Recommendation at the end: use the POC's memory delta pipeline first for **host-authoritative
checkpoints / recovery** around the existing lockstep, or prototype a thin-client streaming path if
the goal is a true single-authority "traditional" mode. A full client-side game-state restore is a
much larger project and should be scoped as its own spike.

## What exists today

- `runtime/src/netplay/netplay_session.cpp` / `netplay_lobby.cpp`: star-relayed deterministic
  lockstep. Every peer runs the full game; only input records and memory fingerprints are exchanged.
- `runtime/src/det_clock.cpp`: one virtual timeline for guest time, VI retraces, audio DMA and
  timers so peers make identical decisions.
- `runtime/src/frame_input.cpp`: all four controller channels latched at VI retrace.
- `runtime/src/hle/vi.cpp`: deterministic retrace hook runs `DetHash::OnRetrace` and
  `FrameInput::Latch`.
- There is **no save-state / snapshot-restore system** in the runtime. The `retro_rewind` product
  name in the code is a profile/build variant, not emulator rewind. `DetHash` only writes diagnostic
  memory images; crash handling only dumps `mem1.bin` / `mem1.bin.mem2`.

## What host-authoritative replication would need

### 1. Define and capture authoritative state

Guest-visible memory is the straightforward part:

| Domain | Size / location | Notes |
|---|---|---|
| MEM1 | 24 MiB at `0x80000000` | Mapped as cached/uncached/physical aliases; only one canonical copy changes. |
| MEM2 | 128 MiB at `0x90000000` | Same alias caution; game largely uses it, full bank mapped. |
| MEM1 Kamek overlay | 2 MiB at `0x81800000` | Small; POC does not include yet. |
| Locked cache | 8 KiB at `0xE0000000` | Small; POC does not include yet. |
| Host-side runtime state | scattered globals | Not in guest RAM; must be serialized or made deterministic/rebuildable. |

Host-side state that a full authoritative restore/replication implementation must account for:

- **Guest CPU/thread contexts:** `Fiber::GuestFiberManager` keeps one `CpuContext` per guest
  `OSThread` and maps them to host fibers. On macOS/Linux each guest fiber has a 1 MiB native host
  stack (`libco` / AArch64 assembly on Apple Silicon; Win32 fibers on Windows). A suspended guest
  thread can be parked inside an HLE call frame on its host stack. Guest RAM contains the guest
  stacks and `OSThread`/`OSContext` records, but not the native host call stacks.
- **Timing and VI:** `ViState` (`g_vi`), virtual retrace tick, `DetClock` global time and pacing
  anchor, frame input latch, pending retrace callbacks.
- **GX / GPU:** `g_hleGxState`, texture/binding caches, `g_TexObjMeta`, TEV/display-list recording
  state, and the live Aurora/Dawn GPU objects, textures, pipelines and in-flight frame worker.
  Guest memory alone does not recreate the GPU resource graph.
- **Audio:** AX/DSP state and the asynchronous mix worker (`AxDspHle`) that writes guest memory;
  the POC joins the mix worker before snapshotting, just like `DetHash`.
- **Storage and OS services:** open NAND/DVD file handles, async NAND callbacks, P-cache/FST
  tables, alarms/sleep timers, interrupts, input routing, settings/overlay state, and LAN session
  state.
- **Platform services:** netplay restart/session files, logging, Discord/updater, etc.

A faithful mid-frame restore therefore needs much more than copying MEM1/MEM2. Capturing native
fiber stacks is platform-specific and contains host pointers; serializing across Mac/Windows/Linux/iOS
is not viable as-is. Rebuilding guest threads from guest `OSThread` state still leaves the active
translated host call frames and pending HLE call locals unaccounted for. This is why rollback or
"client overwrites memory and keeps simulating" is not a drop-in solution.

### 2. Snapshot/delta encoding and transport

Needed in production:

- **Keyframe** at session start or late join (full authoritative state, compressed and checksummed).
- **Page-level deltas** per authoritative frame or at a lower rate, with absolute source frame
  numbers.
- **Reliable delivery:** ordering, fragmentation/reassembly, acknowledgements/retransmission or a
  reliable stream for keyframes, back-pressure, timeouts, join/resync handshake.
- **Compression** before network send (`zstd`/LZ4 style) because raw deltas are tens of MiB/s.
- **Checksums / desync detection** so a bad delta never silently corrupts client state.
- **A defined frame boundary:** snapshot at a stable retrace where audio/GPU workers are joined or
  excluded, not while guest memory is being mutated.

The POC implements the measurement path and a simple raw UDP fragment stream to validate the wire
format and reconstructability; it does **not** implement compression, retransmission, keyframe
transfer over the network, or a client handshake.

### 3. Client model

There are three distinct ways a client can consume authoritative state, and they have very
different costs:

| Model | What the client does | Requirement | Verdict |
|---|---|---|---|
| **Thin client / remote play** | Host simulates and renders; host streams video/audio or GPU work; client sends input back | Low-latency video encode/decode + input channel (or GPU command replication) | No game-state restore or determinism requirement; practical host-authoritative mode, but a separate streaming subsystem |
| **Client simulates + authoritative correction** | Client runs the game locally for rendering/prediction; host snapshots/deltas override diverged state | Full restore of memory + CPU/thread/fiber + HLE + GPU/audio state, or a client that does not locally mutate state | Hardest for this runtime; full memory delta alone is insufficient |
| **Entity/event replication** | Host sends transforms/enemies/items/events; client runs a custom game loop | Engine-level state schema and hooks into translated game functions | Very large reverse-engineering project tied to one game revision; not recommended |

A fourth, smaller option is **lockstep + host-authoritative checkpoints**: keep deterministic
lockstep for normal play and use snapshots/deltas for desync recovery, host migration/reconnect,
late join, or save-file rollback/replay. That reuses the POC's capture/delta/transport work without
requiring a playable client to run authoritative state mid-frame.

## POC implementation

Files added on the branch:

- `host_authority_poc.py` — applies the spike to a WiiCompiled checkout (`python3
  host_authority_poc.py ~/wii-port/nsmb-wither`) by copying `poc/runtime/hasr_poc.cpp` and adding one
  `HasrPoc::OnRetrace()` call at the deterministic VI retrace in `runtime/src/hle/vi.cpp`. It does
  not touch `apply-patches.py` or production netplay.
- `poc/runtime/hasr_poc.cpp` — host-side measurement/transport spike. At each sampled VI retrace it:
  1. joins the AX mix worker;
  2. scans MEM1 (24 MiB) + MEM2 (128 MiB) in 4 KiB pages against the last baseline;
  3. serializes changed pages as `{u32 page_id, 4096 bytes}`;
  4. applies the serialized delta to a shadow client buffer and verifies full memory equality
     periodically;
  5. optionally writes a full keyframe (`NSMBW_HASR_KEYFRAME_FILE`), sample raw deltas for offline
     compression checks, and sends each frame's delta as 1200-byte fragments over UDP
     (`NSMBW_HASR_UDP=127.0.0.1:53100`, 28-byte header + CRC32).
- `poc/hasr_receiver.py` — standalone UDP receiver: reassembles fragments, verifies the per-frame
  CRC32, applies page deltas to a 152 MiB memory image seeded from the keyframe file, and compares
  the final full-memory CRC32 with the host's written CRC.

### How to run the POC

```bash
# once, on a WiiCompiled checkout with the normal port patches:
python3 host_authority_poc.py ~/wii-port/nsmb-wither
cmake --build ~/wii-port/nsmb-wither/build-macos --target WiiCompiled -j

# receiver (separate process, loopback or LAN):
python3 poc/hasr_receiver.py --port 53100 \
  --keyframe /tmp/hasr-keyframe.bin \
  --final-crc /tmp/hasr-keyframe.bin.final_crc32

# host: takes effect only when NSMBW_HASR_POC is set; deterministic mode required:
HOME=/tmp/hasr-home NSMBW_DETERMINISTIC=1 NSMBW_HASR_POC=1 \
  NSMBW_HASR_START_RETRACE=800 NSMBW_HASR_MAX_FRAMES=120 \
  NSMBW_HASR_VERIFY_EVERY=30 NSMBW_HASR_REPORT=/tmp/hasr-report.csv \
  NSMBW_HASR_KEYFRAME_FILE=/tmp/hasr-keyframe.bin \
  NSMBW_HASR_UDP=127.0.0.1:53100 NSMBW_HASR_UDP_DELAY_MS=2000 \
  ~/wii-port/nsmb-wither/build-macos/WiiCompiled
```

(`NSMBW_HASR_UDP_DELAY_MS` is only a test convenience so the Python receiver can load the keyframe
file before the stream starts; production would use a ready/ack handshake.)

The harness is inert unless `NSMBW_HASR_POC` is set. Remove `runtime/src/hasr_poc.cpp` and the
`HasrPoc::OnRetrace` hook to revert the spike.

## POC results

Measured on a local Apple silicon Mac, deterministic mode, isolated temp NAND save booting into a
stage (`scene 0x005`), scripted controller input, no Wi-Fi/phone testing. Numbers are from the POC
logs/CSV; they are a feasibility signal, not a production benchmark.

### Snapshot / delta / reconstruction (host)

- Regions replicated: MEM1 24 MiB + MEM2 128 MiB = **152 MiB**, 38,912 pages of 4 KiB.
- Keyframe copy/init: **~10–24 ms** (cold vs warm); keyframe file 159,383,552 bytes.
- Stage (180 sampled frames, retrace 800–979):
  - average changed pages: **97.8** (~391 KiB/frame raw)
  - raw rate at 59.94 Hz: **22.9 MiB/s**
  - max changed pages: **111** (~444 KiB)
  - average capture/diff scan: **3.69 ms/frame** (max observed ~4 ms)
  - average apply into shadow: **0.02 ms/frame**
  - periodic full-memory verification: **0 mismatches**
- Offline `zstd -3` on four sampled stage deltas (397–405 KiB each): **49.8–50.4 KiB** each (~8×
  compression, ~2.9 MiB/s / ~24 Mbit/s at 60 Hz).
- Offline `zstd -3 -T0` on the 152 MiB keyframe: **~17 MiB**, ~0.03 s on this Mac.
- Mixed boot/course run (600 frames, retrace 400–999) also saw scene-transition spikes up to
  **1,277 pages / ~5.1 MiB** in one frame (raw), so a production protocol needs compression and
  burst handling/keyframe pacing.

### UDP end-to-end (host → Python receiver, loopback)

- 120 stage frames (retrace 800–919), raw delta stream:
  - receiver completed **120/120 frames**, **0 CRC failures**
  - **~47.9 MiB** total payload, average **~402 KiB/frame**, max **~455 KiB/frame**
  - **39,939 datagrams** total, max **380 datagrams/frame** at 1200-byte chunks
  - receiver final full-memory CRC32: **expected `1cbd2b46`, actual `1cbd2b46`, match**
  - receiver Python apply time: ~60–134 µs/frame

### What the POC proves

- Guest RAM snapshot/keyframe capture and page-delta capture work at VI retrace on the real game.
- Delta reconstruction is exact and cheap to apply on the receiver.
- Raw delta throughput is high, but compressing deltas makes guest-RAM state replication plausible
  on a LAN; scene transitions need special handling.
- A fragmented UDP delta + keyframe reconstruction path can be built over the existing runtime.

### What the POC does not prove

- It does not apply host state into a **live second game process** or render it there.
- It does not serialize/restore CPU contexts, native fiber stacks, VI/DetClock, GX/Aurora GPU
  objects, audio workers, file handles or other HLE state.
- It does not implement reliable transport, compression in the runtime, keyframe-over-network
  transfer, authentication or Wi-Fi/mobile measurements.
- It does not test a client that has locally diverged (the receiver is passive and starts from the
  host's keyframe).

## Recommended next steps

1. **If the goal is reliability/recovery on top of current LAN lockstep:** turn the POC into
   host/authority checkpoint transfer — compressed keyframe + deltas over a reliable channel,
   used for reconnect/desync recovery/late join/snapshot on host. This is the lowest-risk path and
   directly reuses the POC.
2. **If the goal is a true single-authority "traditional" mode with minimal risk:** prototype a
   **thin-client remote-play** spike (host encodes frames + audio, client decodes and sends input).
   It avoids serializing the game's execution state and is architecturally host-authoritative from
   day one; the cost is encode/decode latency, bandwidth and host GPU/encoder load.
3. **If full client-side game-state restoration is still wanted:** make a separate POC that tries to
   capture and restore a **live single-process retrace state** (all guest memory + all guest fiber
   `CpuContext`s + VI/DetClock/FrameInput + minimal GX/audio reset) and measures what breaks. Expect
   to encounter native fiber call stacks, GPU resource state and async workers; decide whether to
   constrain restore points or redesign those subsystems before committing.

Escalation criterion: proceed past this POC into client state replication only if a restore spike
can survive a real course transition and render coherent frames after restoring an earlier state;
otherwise use host checkpoints + lockstep or thin-client streaming.

## Evidence and limits

- Inspected local runtime sources: `runtime/src/fiber_manager.cpp`, `runtime/include/fiber_manager.h`,
  `runtime/src/hle/os/os_scheduler.cpp`, `runtime/src/hle/vi.cpp`, `runtime/src/det_clock.cpp`,
  `runtime/src/frame_input.cpp`, `runtime/src/det_hash.cpp`, `runtime/src/memory.cpp`,
  `runtime/include/memory.h`, `runtime/src/hle/gx/gx_internal.h`, `runtime/src/hle/audio/*`,
  `runtime/src/hle/storage/*`, `runtime/src/netplay/*`.
- No external network research was needed for this local feasibility spike; no claims about other
  games' current implementations are made here.
- All measurements are local macOS/Apple silicon, POC-instrumented build, loopback UDP, scripted
  input; iOS/Android/Windows performance and real Wi-Fi/Tailscale loss are unmeasured.
