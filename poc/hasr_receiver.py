#!/usr/bin/env python3
"""Receive one host's raw guest-memory delta stream over UDP (throwaway POC client).

Protocol (little-endian, matches runtime/src/hasr_poc.cpp):
  28-byte header: magic 'HASR' (0x48415352), frame, seq, seq_count, total_size,
                  payload_len, crc32
  1200-byte chunks of the serialized delta: repeated { u32 page_id, 4096 bytes data }.
The CRC is zlib.crc32 over the whole serialized delta. A keyframe file (the flattening of
MEM1 24 MiB + MEM2 128 MiB) reconstructs the host's state; deltas are applied to it and the
final memory CRC is compared with the host's final CRC.
"""
from __future__ import annotations

import argparse
import pathlib
import signal
import socket
import struct
import sys
import time
import zlib

HEADER = struct.Struct("<IIIIIII")
MAGIC = 0x48415352
PAGE_SIZE = 4096
TOTAL_PAGES = (24 + 128) * 1024 * 1024 // PAGE_SIZE


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=53100)
    ap.add_argument("--report", default="/tmp/hasr-recv.csv")
    ap.add_argument("--keyframe", default="/tmp/hasr-keyframe.bin")
    ap.add_argument("--final-crc", default="/tmp/hasr-keyframe.bin.final_crc32")
    ap.add_argument("--idle-timeout", type=float, default=5.0)
    ap.add_argument("--wait-keyframe", type=float, default=25.0)
    args = ap.parse_args()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
    except OSError:
        pass
    sock.bind((args.bind, args.port))
    sock.settimeout(0.25)

    memory: bytearray | None = None
    keyframe_path = pathlib.Path(args.keyframe)
    if args.keyframe:
        deadline = time.monotonic() + args.wait_keyframe
        while time.monotonic() < deadline:
            if keyframe_path.exists() and keyframe_path.stat().st_size == TOTAL_PAGES * PAGE_SIZE:
                break
            time.sleep(0.05)
        if keyframe_path.exists() and keyframe_path.stat().st_size == TOTAL_PAGES * PAGE_SIZE:
            memory = bytearray(keyframe_path.read_bytes())
            print(f"keyframe loaded: {len(memory)} bytes", flush=True)
        else:
            print(f"keyframe not found (expected {TOTAL_PAGES * PAGE_SIZE} bytes); deltas only", flush=True)
    if memory is None:
        memory = bytearray(TOTAL_PAGES * PAGE_SIZE)

    stop = False

    def on_signal(_signum, _frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    report = open(args.report, "w")
    report.write("frame,total_bytes,chunks,pages,crc_ok,apply_us\n")
    pending: dict[int, dict] = {}
    frames_done = 0
    pages_applied = 0
    bytes_applied = 0
    max_delta = 0
    max_packets = 0
    crc_failures = 0
    last_packet = time.monotonic()
    last_log = time.monotonic()
    started = time.monotonic()

    while not stop:
        try:
            data, _addr = sock.recvfrom(65535)
        except socket.timeout:
            if pending and time.monotonic() - last_packet > args.idle_timeout:
                print(f"incomplete frames at idle: {sorted(pending)[:8]}", flush=True)
                pending.clear()
            if frames_done and last_packet and time.monotonic() - last_packet > args.idle_timeout:
                break
            continue
        last_packet = time.monotonic()
        if len(data) < HEADER.size:
            continue
        magic, frame, seq, seq_count, total_size, payload_len, crc = HEADER.unpack_from(data)
        if magic != MAGIC or seq >= seq_count or payload_len > len(data) - HEADER.size:
            continue
        entry = pending.get(frame)
        if entry is None:
            entry = {"count": seq_count, "total": total_size, "crc": crc,
                     "parts": {}, "bytes": 0}
            pending[frame] = entry
        entry["parts"][seq] = data[HEADER.size:HEADER.size + payload_len]
        if len(entry["parts"]) != entry["count"]:
            continue
        parts = [entry["parts"][i] for i in range(entry["count"])]
        delta = b"".join(parts)
        del pending[frame]
        if len(delta) != entry["total"]:
            crc_ok = False
        else:
            crc_ok = (zlib.crc32(delta) & 0xFFFFFFFF) == entry["crc"]
        if not crc_ok:
            crc_failures += 1
            report.write(f"{frame},{len(delta)},{len(parts)},0,0,0\n")
            report.flush()
            continue
        t0 = time.perf_counter()
        pages = 0
        off = 0
        while off + 4 <= len(delta):
            page_id = int.from_bytes(delta[off:off + 4], "little")
            off += 4
            if off + PAGE_SIZE > len(delta) or page_id >= TOTAL_PAGES:
                break
            memory[page_id * PAGE_SIZE:(page_id + 1) * PAGE_SIZE] = delta[off:off + PAGE_SIZE]
            off += PAGE_SIZE
            pages += 1
        apply_us = int((time.perf_counter() - t0) * 1e6)
        frames_done += 1
        pages_applied += pages
        bytes_applied += len(delta)
        max_delta = max(max_delta, len(delta))
        max_packets = max(max_packets, len(parts))
        report.write(f"{frame},{len(delta)},{len(parts)},{pages},1,{apply_us}\n")
        if frames_done <= 3 or frames_done % 60 == 0:
            report.flush()
        if time.monotonic() - last_log >= 2.0:
            last_log = time.monotonic()
            print(f"recv frames={frames_done} last_frame={frame} delta={len(delta)} pages={pages}", flush=True)

    sock.close()
    report.flush()
    report.close()
    print(f"summary frames={frames_done} pages={pages_applied} bytes={bytes_applied} "
          f"max_delta={max_delta} max_packets={max_packets} crc_failures={crc_failures}", flush=True)

    if args.final_crc and pathlib.Path(args.final_crc).exists():
        expected = pathlib.Path(args.final_crc).read_text().strip().lower()
        actual = f"{zlib.crc32(memory) & 0xFFFFFFFF:08x}"
        print(f"final_crc expected={expected} actual={actual} match={expected == actual}", flush=True)
        if expected != actual:
            return 1
    else:
        print(f"final_crc file {args.final_crc} not found; skipped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
