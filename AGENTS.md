# Operating workflow — Switch test pipeline (READ THIS FIRST)

This repo drives a real Switch Lite (sys-autopilot MCP on port 4150) to
install NSMBW builds and measure them. The standing pipeline, in order:

1. `./switch/tools/install-nsp.sh <version>` — reinstalls the NSP via DBI.
   Fixed blind sequence (cursor must already be on DBI — screenshot-confirm
   first): A(5s), A(.3s), DOWNx12, A, DOWNx3, A, DOWNxN, A, A(10s), with
   .1s gaps on DOWNs. N = minor+1 (1.1.15->16, 1.1.26->27). No prompts,
   no screenshots; ends with a screenshot to confirm the version.
2. Screenshot-check that the installed version is the intended one
   (read the "Installing .../aaa-nsmbw-v<VER>-sd-assets.nsp" line and the
   "Installation complete" screen). If the WRONG version got installed,
   install the right one yourself — do not ask, do not wait.
3. `./switch/tools/play-test.sh` — gameplay run, no screenshots:
   HOME(1s), RIGHT(.3s), A x450, RIGHT(1s), A(15s), B x175, HOME(1s), X(.3s), A(.3s).
4. Pull `/switch/aaa-nsmbw/frame-deko3d.log` (+ `cpu-site-profile.log`
   when the flag was set) and report performance: FPS, game-thread ms,
   GPU ms, slow frames, hitches.

Rules:
- NEVER stop after step 2 to ask for a go-ahead. Install -> verify ->
  gameplay -> logs is one continuous run.
- NEVER start any script, press any button, or change anything on the SD
  card unless explicitly told to. No self-started experiments — not even
  "quick" ones. Propose first, wait for approval.
- HOME-menu LEFT/RIGHT taps MUST use short holds (30ms): 80-100ms holds
  key-repeat and overshoot (e.g. NSMBW -> Nine Sols, or opening the All
  Software grid). Inside DBI, 100ms is fine (no repeat there).
- The autopilot bearer token lives in `config.ini` on the SD card and is
  baked into both scripts as fallback (env `--token` / SYS_AUTOPILOT_TOKEN
  override). NEVER commit, share, or print it.
- Game data, keys, NSPs, logs from the console must NEVER enter the repo.
- Do not commit anything without being asked.
