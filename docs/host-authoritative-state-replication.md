# Host-authoritative state replication

Status: **experimental live implementation + research POC** on branch
`feature/host-authoritative-state-replication`. The legacy lockstep session remains the default;
host-authoritative mode is opt-in per host in **F10 › LAN › Host-authoritative state replication**
(saved as `[netplay] host_authoritative = true`).

## What is implemented

The branch adds a host-authoritative LAN mode on top of the existing room/save/restart flow:

1. **Authoritative frame input.** The host resolves each frame's input for every slot (its own local
   sample plus each client's latest input record). A client that lags no longer stalls the host: if
   an exact input record for a frame is missing, the host immediately falls back to the latest real
   input it received for that slot and puts that into the authoritative frame. The host's resolved
   four-channel input frame is sent to clients with every state delta; clients replace their locally
   latched frame with it before guest callbacks or game code run.
2. **Authoritative world state.** At every deterministic VI retrace, after the input latch and
   before waking guest retrace callbacks, the host:
   - snapshots MEM1 (24 MiB) + MEM2 (128 MiB) = 152 MiB on the first frame, compresses it with zstd,
     and sends a keyframe;
   - thereafter compares all 38,912 4 KiB pages against the previous baseline, serializes changed
     pages as `{u32 page_id, 4096 bytes}` plus the authoritative input frame, compresses with zstd,
     and sends one delta;
   - computes an XXH3-64 digest of the full 152 MiB baseline every `NSMBW_HASR_VERIFY_EVERY`
     frames (default 60) and includes it so clients can verify byte-exact convergence.
3. **Client mirroring.** Clients connect over TCP to the host on the same port number as the UDP
   session (the host listens TCP and UDP on that port). The client:
   - receives the keyframe, copies it into its own MEM1/MEM2, verifies the digest, and sends a
     one-byte ready acknowledgement; the host does not start the delta timeline until all expected
     clients are ready;
   - at each retrace waits for that frame's delta, applies changed pages and the authoritative input
     frame to its guest memory/input latch, then runs the frame;
   - computes the same full-memory digest on verification frames and logs `digest=OK` or
     `MISMATCH`.

The client still executes the same translated game code to render and advance its local GPU/audio
state, but its inputs and world state are driven by the host each frame. This avoids the runtime's
unsolved live full-state restore problem (native fiber stacks, HLE state, Aurora GPU resource graph)
while making the host the single source of truth for world state and inputs.

### Transport, threading and protocol

- **TCP, not UDP**, for state replication: ordered reliable delivery is a much better fit for
  keyframe+deltas than rebuilding reliability over UDP; input exchange keeps using the existing UDP
  lockstep packets.
- **Host sender threads:** each accepted state client has its own sender thread and queue (bounded at
  600 queued frames). The game thread only builds/compresses a frame and pushes a shared packet, so
  a slow client cannot back-pressure the host. A client that falls ~10 s behind is dropped.
- **No Nagle:** `TCP_NODELAY` is set; socket buffers and 30 s send/receive timeouts are configured.
- **Protocol versions:** lobby plan packets and session packets are bumped to **5** for the
  host-authoritative plan flag. Both ends must run the same build.
- **Mode handoff:** the host's room plan carries `hostAuthoritative` in the lobby start packet,
  `netplay_start.cpp` writes `ha=1` into the session file, and both host and clients read it back
  after restart. iOS manual relaunch works through the same session file.
- **Desync modal:** in host-authoritative mode the old lockstep desync check is ignored on the host
  side (`ignoreDesync`) because clients are authoritative mirrors; mismatches are instead visible as
  `hasr-live` digest checks and the existing session HUD shows `HA` beside ping/delay.
- **Direct test environ:** `NSMBW_NETPLAY="...;ha=1"` enables the same mode without the lobby UI;
  `NSMBW_HASR_LIVE=1` is kept as an environment fallback. `NSMBW_HASR_VERIFY_EVERY` and
  `NSMBW_HASR_ZSTD_LEVEL` tune verification frequency and delta compression level (keyframe uses
  level 3).

### Code layout on this branch

| File | Purpose |
|---|---|
| `host_authority.py` | Applies the live mode to a WiiCompiled checkout and is called by `apply-patches.py`. Copies/paches `runtime/src/hasr_live.{h,cpp}`, `frame_input`, `vi.cpp`, `runtime_config.h`, `netplay_session.*`, `netplay_lobby.*`, `netplay_start.cpp`, `settings_overlay.cpp`, `netplay_ui.cpp`, and the CMake zstd include path. Idempotent. |
| `poc/runtime/hasr_live.h`, `poc/runtime/hasr_live.cpp` | Live host/client module: TCP listener/connector, keyframe/delta zstd stream, per-client sender threads, retry/ready handshake, digest verification, authoritative input wire frame. |
| `host_authority_poc.py`, `poc/runtime/hasr_poc.cpp`, `poc/hasr_receiver.py` | Earlier throwaway measurement/reconstruction POC kept as the feasibility evidence below. |
| `apply-patches.py` | Calls `host_authority.apply(repo, report)` after the LAN and crash patches; adds config/UI/lobby/session gate. |

Build flow remains the normal one: `python3 apply-patches.py <checkout>`, then the usual build
script. The F10 checkbox writes `[netplay] host_authoritative`; hosts create rooms as before and
clients receive the mode automatically in the start plan.

## Verification evidence

All runs below used the patched Mac build with isolated per-process HOME/NAND directories, the
game booting into its saved course (deterministic scene sequence: BOOT → RESTART_CRSIN → CRSIN →
STAGE → GAME_SETUP → WORLD_MAP), on one Apple silicon Mac, loopback/TCP.

### Fresh patch application and idempotence

```text
$ python3 apply-patches.py <fresh upstream checkout>
first=0
  • HASR live: added [netplay] host_authoritative config
  • HASR live: added hostAuthoritative to NetplaySession config/status
  • HASR live: wired HasrLive::Configure and authoritative input scheduling into NetplaySession
  • HASR live: added hostAuthoritative to lobby plan packets
  • HASR live: carried hostAuthoritative through session restart files
  • HASR live: added F10 LAN settings toggle
  • HASR live: added HA marker to session latency HUD
  • HASR live: exposed zstd include path to runtime

$ python3 apply-patches.py <same checkout again>
second=0
  ...
  • netplay input buffer already sized from the link
```

### 2-player room/lobby flow (host config enabled, client default config)

Host had `[netplay] host_authoritative = true`; client did not. `NSMBW_LOBBY_TEST=host` and
`join` discovered the room, transferred the save, restarted both processes, and entered the
host-authoritative session:

```text
host:   hasr-live: host listening on TCP 52130 for 1 client(s)
host:   hasr-live: host accepted state client (1/1)
host:   hasr-live: host keyframe frame=1 bytes=159383552 digest=86b2cdcf32f500b2
                capture=11.56ms zstd=32.94ms compressed=1492991
host:   hasr-live: host clients ready 1/1
host:   hasr-live: host frame=360 changed=94 raw=376.7KiB zstd=50.5KiB compress=0.32ms
host:   hasr-live: host frame=480 changed=97 raw=388.7KiB zstd=51.5KiB compress=0.34ms
client: hasr-live: client keyframe received raw=159383552 compressed=1492991 digest=86b2cdcf32f500b2
client: hasr-live: client frame=120 pages=17 ... digest=OK
client: hasr-live: client frame=240 pages=42 ... digest=OK
client: hasr-live: client frame=360 pages=94 ... digest=OK
client: hasr-live: client frame=480 pages=97 ... digest=OK
client: hasr-live: client frame=600 pages=45 ... digest=OK
client: hasr-live: client frame=720 pages=36 ... digest=OK
client: hasr-live: client frame=840 pages=47 ... digest=OK
Mismatches/errors on both sides: 0
```

Both processes logged the same scene transitions at the same frames (`RESTART_CRSIN` 236, `CRSIN` 245,
`STAGE` 343, `GAME_SETUP` 573), and digest verification passed every 30 frames.

### 2-player divergent inputs + 1.5 s client stall

The host ran scripted inputs; the client ran a different script. The client process was stopped
with `SIGSTOP` for 1.5 s mid-session and resumed. The host continued emitting frames and used its
input fallback while the client lagged, then stopped falling back once the client caught up:

```text
host: hasr-live: host clients ready 1/1
host: hasr-live: host input fallback at frame 627 (total 1)
host: hasr-live: host input fallback at frame 656 (total 30)
...
host: hasr-live: host input fallback at frame 896 (total 270)
host: hasr-live: host frame=720 ... clients=1
host: hasr-live: host frame=840 ... clients=1
host: hasr-live: host frame=960 ... clients=1
host: hasr-live: host frame=1080 ... clients=1
host: hasr-live: host frame=1200 ... clients=1
client: hasr-live: client frame=720 ... queued=49 digest=OK
client: hasr-live: client frame=840 ... queued=22 digest=OK
client: hasr-live: client frame=960 ... queued=3 digest=OK
client: hasr-live: client frame=1080 ... queued=3 digest=OK
client: hasr-live: client frame=1200 ... queued=3 digest=OK
host/client scene: WORLD_MAP frame 1499 on both; errors/mismatches 0
```

### 3-player direct test

Host slot 0 plus two clients (slots 1 and 2), all with `ha=1` in `NSMBW_NETPLAY`:

```text
host: hasr-live: host accepted state client (1/2)
host: hasr-live: host accepted state client (2/2)
host: hasr-live: host keyframe frame=1 ... compressed=1492991
host: hasr-live: host clients ready 2/2
host: hasr-live: host frame=360 ... zstd=50.6KiB ... clients=2
host: hasr-live: host frame=840 ... zstd=24.7KiB ... clients=2
client 1/2: client frame=120 ... queued=3 digest=OK ... frame=840 ... queued=3 digest=OK
host/client scene: STAGE 343, GAME_SETUP 573 on both clients; errors/mismatches 0
```

## Original feasibility POC (still on branch)

Before writing the live mode, the branch carried a measurement-only POC that answered whether
full-memory state movement itself was affordable. It is still available via `host_authority_poc.py`,
`poc/runtime/hasr_poc.cpp` and `poc/hasr_receiver.py`.

- Replicated memory: 152 MiB = 24 MiB MEM1 + 128 MiB MEM2.
- Keyframe copy/init: ~10–24 ms; `zstd -3` full keyframe 152 MiB → ~17 MiB on disk sample.
- Stage deltas (180 sampled frames): average ~97.8 pages = ~391 KiB/frame raw (~22.9 MiB/s at
  59.94 Hz), max ~444 KiB; capture/diff scan ~3.69 ms/frame on Apple silicon; apply into shadow
  ~0.02 ms; periodic full-memory verification 0 mismatches.
- Offline `zstd -3` on four stage deltas (397–405 KiB raw): 49.8–50.4 KiB compressed (~8×).
- UDP loopback receiver: 120/120 frames, 0 CRC failures, final full-memory CRC32 matched
  `1cbd2b46`; raw stream peaked at 380 datagrams/frame at 1200-byte chunks.

## Research notes: what full host-authoritative replication requires

### Why not classic entity/client-server snapshot replication?

The "game server" is the full translated Wii program plus HLE devices and host-side threading. There
is no exposed entity/component schema. To move from host to client one must either:

1. serialize the complete execution state (guest RAM **plus** CPU/thread/fiber contexts, VI/virtual
   clock, GX/Aurora GPU resources, AX/DSP audio workers, NAND/DVD handles, etc.); or
2. drive clients as authoritative mirrors from host state + authoritative inputs (what this branch
   implements); or
3. render only on the host and stream video/audio/GPU work to thin clients (remote play).

There is no existing save-state/restore system in the runtime. `retro_rewind` is a product profile,
not emulator rewind. `DetHash` only hashes/dumps memory for diagnostics.

### Host-side state inventory inspected

- **Guest RAM:** MEM1 24 MiB (`0x80000000`), MEM2 128 MiB (`0x90000000`), cached/uncached/physical
  aliases; Kamek overlay 2 MiB; locked cache 8 KiB. The live mode replicates MEM1+MEM2; overlay and
  locked cache are not included yet (small, no observed gameplay divergence).
- **CPU/threads:** `Fiber::GuestFiberManager` maps each guest `OSThread` to a host fiber with a
  1 MiB native host stack (`libco`/AArch64 assembly on Apple Silicon, Win32 fibers on Windows).
  Suspended fibers can be parked inside HLE call frames; guest RAM alone cannot restore their host
  call stacks.
- **Timing/VI:** `ViState` (`g_vi`), deterministic retrace tick, `FrameInput` latch, retrace
  callbacks (`runtime/src/hle/vi.cpp`, `det_clock.cpp`, `frame_input.cpp`).
- **GX/GPU:** `g_hleGxState`, texture/TEV/display-list caches, `g_TexObjMeta`, Aurora/Dawn resource
  graph and frame worker.
- **Audio:** AX/DSP state plus `AxDspHle` mix worker thread (the POC joins it before snapshotting).
- **Storage/OS:** NAND/DVD open handles, async callbacks, sleep/alarm queues, interrupts, settings
  overlay, input.

### Client models considered

| Model | Feasibility |
|---|---|
| **Authoritative mirror with host state + inputs (implemented)** | Host runs the world; clients apply host deltas + authoritative input frames at each retrace and run the same code to render. No full state restore needed, low implementation risk, byte-exact digest verified in tests. Requires both ends to run the same deterministic game build; pages a client mutates while the host does not are not individually corrected (long-term stale-page correction/keyframe resync is future work). |
| **Thin client / remote play streaming** | Host renders; stream video/audio or GPU commands; clients send input. Avoids client simulation/determinism, but needs low-latency encoder/decoder or GPU command replication. Not implemented. |
| **Client simulation + rollback/restore** | Needs live full-state restore including native fiber stacks and GPU/HLE state; not practical without major runtime redesign. |
| **Entity/event replication** | Needs deep hooks into translated game functions for one game revision; very large reverse-engineering effort. |

### Remaining work / limitations of the branch implementation

- **Late join/reconnect/resync:** state clients currently connect during boot; after the first
  frame the host refuses late TCP state clients and does not resync/reconnect a dropped client. A
  production host-authoritative mode should add connection epochs, periodic keyframes or per-client
  ack/retransmit with resync, and allow a client to catch up from a full keyframe.
- **Stale client-only pages:** applying host deltas corrects pages the host changed; if a client's
  local simulation diverges on a page the host never changes, it is not individually resent. The
  deterministic mirror + authoritative input frame avoids this in tested runs (digest checks all OK),
  but a robust design should track client dirty pages or compare hashes per page and resync.
- **Client queue/backlog:** the client stores decompressed pending deltas in a `std::map` keyed by
  frame; bounded memory/backlog handling and catch-up policy are future work. The host sender queue
  is bounded (600 frames) and drops a ~10 s-lagging client.
- **Host-disconnect UX:** the client's state receiver logs connection close and retry/UI handling
  still rides on the existing session modal; a dedicated "host state lost" state is future work.
- **Performance on phones/Tailscale:** measurements are local Apple-silicon loopback. Host scans
  152 MiB per retrace (~3.7 ms), compresses delta ~0.3 ms, sends TCP sender-thread queue; client
  applies ~0.02 ms but hashes 152 MiB every 60 frames (~8.7 ms). Real Wi-Fi/Tailscale/iOS/Windows
  behavior and dirty-page optimization remain unmeasured.
- **Keyframe transfer:** currently compressed in memory in the host game thread (about 1.4 MiB at
  the early boot keyframe; later keyframes would be larger) and sent via the per-client sender
  thread; network streaming/chunked keyframe recovery is future work.
- **Protocol compatibility:** both host and clients must use this branch's protocol version 5 (or
  later); old lockstep builds will not join a host-authoritative room.

## Recommended next steps

1. Test the branch across real devices (Mac↔iOS via live container/manual relaunch, Mac↔Windows,
   Linux) and over Wi-Fi/Tailscale; measure frame pacing, digest match rate, and recovery.
2. Add late join/reconnect + periodic keyframe/resync and client dirty-page reconciliation.
3. Optimize the host capture path (dirty-page tracking instead of scanning all 152 MiB every frame)
   and client verification cadence, then consider adaptive delta rate when links are slow.
4. If a true thin-client experience (no client simulation/determinism requirement) is desired,
   prototype a remote-play streaming path separately; the state stream here is also directly useful
   for host-authoritative checkpoints/recovery around the existing lockstep mode.
