#!/usr/bin/env python3
"""Apply the throwaway host-authoritative state-replication POC to a WiiCompiled checkout.

    python3 host_authority_poc.py ~/wii-port/nsmb-wither

The spike is deliberately isolated from apply-patches.py and production netplay. It copies
poc/runtime/hasr_poc.cpp into runtime/src/hasr_poc.cpp and adds one call at the deterministic VI
retrace in runtime/src/hle/vi.cpp. Runtime source files are globbed by CMake, so a rebuild picks it up.
"""
from __future__ import annotations

import pathlib
import shutil
import sys

HOOK_DECL = "\nnamespace HasrPoc { void OnRetrace(uint32_t retrace); }\n"
HOOK_OLD = """    if (DetClock::Enabled()) {
        DetHash::OnRetrace(retraceValue);
        FrameInput::Latch(retraceValue);
    }"""
HOOK_NEW = """    if (DetClock::Enabled()) {
        DetHash::OnRetrace(retraceValue);
        HasrPoc::OnRetrace(retraceValue);
        FrameInput::Latch(retraceValue);
    }"""


def apply(repo: pathlib.Path, report: list[str] | None = None) -> None:
    report = report if report is not None else []
    source = pathlib.Path(__file__).resolve().parent / "poc/runtime/hasr_poc.cpp"
    target = repo / "runtime/src/hasr_poc.cpp"
    if not target.exists() or target.read_bytes() != source.read_bytes():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        report.append("HASR POC: installed runtime/src/hasr_poc.cpp")

    vi = repo / "runtime/src/hle/vi.cpp"
    text = vi.read_text()
    if "HasrPoc::OnRetrace" not in text:
        marker = '#include "host_suspend.h"\n'
        if marker not in text:
            raise SystemExit(f"{vi}: include marker missing")
        text = text.replace(marker, marker + HOOK_DECL, 1)
        if HOOK_OLD not in text:
            raise SystemExit(f"{vi}: deterministic retrace block not found")
        text = text.replace(HOOK_OLD, HOOK_NEW, 1)
        vi.write_text(text)
        report.append("HASR POC: hooked HasrPoc::OnRetrace into deterministic VI retrace")
    elif HOOK_DECL not in text:
        marker = '#include "host_suspend.h"\n'
        text = text.replace(marker, marker + HOOK_DECL, 1)
        vi.write_text(text)


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__.strip())
        return 2
    repo = pathlib.Path(sys.argv[1]).resolve()
    if not (repo / "runtime/src/hle/vi.cpp").exists():
        print(f"{repo} does not look like a WiiCompiled checkout", file=sys.stderr)
        return 1
    report: list[str] = []
    apply(repo, report)
    for line in report:
        print("    -", line)
    if not report:
        print("    - HASR POC already applied")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
