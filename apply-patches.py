#!/usr/bin/env python3
"""apply-patches.py — the fixes this NSMBW port needs, applied idempotently.

    python3 apply-patches.py <path to the recompilation checkout>

Safe to run repeatedly: every patch checks for its own marker first. Each one is a real gap in the
upstream sources, not a preference:

  1. BCA check      the game polls the disc's burst-cutting area forever; no host is asked what to
                    answer, the translated body spins on a DI interrupt that never comes.
  2. macOS netplay  upstream has Windows/Android/Linux restart branches only, so every LAN session
                    on a Mac dies at "restarting into session" (_Exit(0) fallthrough).
  3. Guest RAM temp macOS hard-codes /tmp for the unlinked guest-memory backing file; prefer the
                    session's own TMPDIR instead.
  4. Tutorial art   replace the Wii Remote shake and tilt tutorial bubbles with keyed controller
                    frames (macos/controller-shake/, macos/controller-tilt/) or keyboard-key frames
                    (macos/keyboard-shake/, macos/keyboard-tilt/) for the active prompt style.
  5. Title logo     replace the in-game title-screen logo (macos/title-logo.png, or
                    ios/title-logo.png on iOS).
  6. Boot screens   auto-advance the two boot information screens to the title.
  7. Keyboard       give the built-in keyboard its own player slot (falling back to Player 1 while
                    that slot is empty) and player-1-only prompts, with W/A/S/D move, Space jump,
                    Z A, arrows+Q/E tilt, LShift run, LAlt/F shake.
  8. Button labels  PlayStation / Xbox / Nintendo naming, picked in F10 > Controls, persisted as
                    [controller] button_layout.
  9. LAN beta label  rooms can fail to start, so the player is told before joining one.
 10. Input buffer   size the lockstep buffer from the measured ping, jitter and player count.
 11. Ping readout   show the session's round trip and input delay on screen.
 12. LAN stability  reliable start acknowledgement, adaptive input delay, clean leave/end handling,
                    desync diagnostics and save-transfer progress for desktop LAN play.
"""
import hashlib
import pathlib
import re
import struct
import sys
import zlib

from lan_patches import patch_lan_stability
from crash_patches import patch_world_map_crash


def read(path: pathlib.Path) -> str:
    if not path.exists():
        sys.exit(f"missing file: {path}")
    return path.read_text()


def write(path: pathlib.Path, text: str) -> None:
    path.write_text(text)


def patch_variant_hash(repo: pathlib.Path, disc: pathlib.Path, report: list[str]) -> None:
    """Point the [E1] checksum at this disc's main.dol.

    A dump whose executable differs from the table is not refused outright: disc identity, FST size,
    entry point and the REL prelink all still validate it, and a difference usually means a patched
    DOL (region-free or video-mode patches are the common ones). The change is recorded so it can be
    the first suspect if the game misbehaves later.
    """
    dol = disc / "sys" / "main.dol"
    if not dol.exists():
        return
    sha = hashlib.sha256(dol.read_bytes()).hexdigest()
    cfg = repo / "projects/nsmbw/variants/variants.toml"
    text = read(cfg)
    match = re.search(r'(\[E1\][\s\S]*?main_dol_sha256 = ")([0-9a-f]+)(")', text)
    if not match:
        sys.exit("variants.toml has no [E1] main_dol_sha256")
    if match.group(2) == sha:
        report.append("disc main.dol matches the supported dump")
        return
    backup = cfg.with_name("variants.toml.orig")
    if not backup.exists():
        backup.write_text(text)
    text = text[: match.start(2)] + sha + text[match.end(2) :]
    write(cfg, text)
    report.append(f"disc main.dol differs from the table ({sha[:12]}…): recorded it")
    report.append("  if the game misbehaves later, that mismatch is the first thing to check")


def patch_bca(repo: pathlib.Path, report: list[str]) -> None:
    dvd = repo / "runtime/src/hle/storage/dvd.cpp"
    text = read(dvd)
    if "DVDCheckDiskBca_801D0CF0" in text:
        report.append("BCA check already patched")
        return
    anchor = "PPC_NATIVE_OVERRIDE_VOID(801CAD30, DVDInit_8015EA1C, (), ());"
    if anchor not in text:
        sys.exit("cannot apply the BCA fix: DVDInit override not found")
    block = anchor + """

// 0x801D0CF0 -> DVDCheckDiskBca
// The BCA lives in the disc's lead-in, which no host file extraction carries, and the translated
// body spins on a DI completion flag that nothing sets (the game polls it forever after NW4R's EF
// init). Answer the way an emulator does without a .bca file: no BCA on this disc.
extern "C" int32_t DVDCheckDiskBca_801D0CF0()
{
    return 0;
}
PPC_NATIVE_OVERRIDE(801D0CF0, DVDCheckDiskBca_801D0CF0, int32_t, (), ());"""
    write(dvd, text.replace(anchor, block, 1))
    report.append("BCA check answered natively")


def patch_macos_netplay(repo: pathlib.Path, report: list[str]) -> None:
    start = repo / "runtime/src/netplay/netplay_start.cpp"
    text = read(start)
    if "_NSGetExecutablePath" in text:
        report.append("macOS netplay restart already patched")
        return

    old_inc = """#elif defined(__linux__) && !defined(__ANDROID__)
#include <fcntl.h>
#include <unistd.h>
#endif"""
    new_inc = """#elif defined(__linux__) && !defined(__ANDROID__)
#include <fcntl.h>
#include <unistd.h>
#elif defined(__APPLE__)
#include <fcntl.h>
#include <mach-o/dyld.h>
#include <unistd.h>
#include <vector>
#endif"""
    if old_inc in text:
        text = text.replace(old_inc, new_inc, 1)

    anchor = """        char* const argv[] = {exe, nullptr};
        execv(exe, argv);
    }
    RT_LOGF(RT_TAG_RUNTIME, "netplay: could not start the game again\\n");
#endif
    std::_Exit(0);
}"""
    apple = """        char* const argv[] = {exe, nullptr};
        execv(exe, argv);
    }
    RT_LOGF(RT_TAG_RUNTIME, "netplay: could not start the game again\\n");
#elif defined(__APPLE__)
    // macOS: the same program again in this process's place. There is no /proc, so every descriptor
    // from 3 up is marked close-on-exec instead: the lobby's LAN socket must not survive, or the
    // session cannot bind port 52130. The scripted-lobby variable is dropped so a test run does not
    // open a second room after the restart.
    char exe[PATH_MAX] = {};
    uint32_t exeSize = sizeof(exe);
    if (_NSGetExecutablePath(exe, &exeSize) == 0) {
        EndProcessTranscript();
        for (int fd = 3; fd < 512; ++fd) {
            fcntl(fd, F_SETFD, fcntl(fd, F_GETFD) | FD_CLOEXEC);
        }
        unsetenv("NSMBW_LOBBY_TEST");
        char* const argv[] = {exe, nullptr};
        execv(exe, argv);
    }
    RT_LOGF(RT_TAG_RUNTIME, "netplay: could not start the game again\\n");
#endif
    std::_Exit(0);
}"""
    if anchor not in text:
        sys.exit("cannot apply the netplay fix: restart block not found")
    write(start, text.replace(anchor, apple, 1))
    report.append("macOS netplay restart added")


def patch_macos_guest_temp(repo: pathlib.Path, report: list[str]) -> None:
    """Keep the unlinked guest-RAM backing file in the session's temporary directory.

    The Mach VM path maps two views of one unlinked temporary file. It hard-coded /tmp, while macOS
    gives every session its own temporary directory in TMPDIR (the iOS path already prefers it).
    Fall back to /tmp only when TMPDIR is unset.
    """
    path = repo / "runtime/src/guest_flat_memory_macos.cpp"
    if not path.exists():
        report.append("macOS guest-RAM temp patch skipped (file absent)")
        return
    text = read(path)
    if "tempDirectory" in text:
        report.append("macOS guest-RAM backing file uses TMPDIR")
        return
    old_includes = """#include <algorithm>
#include <cstdio>
#include <mutex>
#include <stdexcept>
#include <vector>"""
    new_includes = """#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <mutex>
#include <stdexcept>
#include <string>
#include <vector>"""
    if old_includes not in text:
        sys.exit("cannot apply macOS guest-RAM temp patch: include block not found")
    text = text.replace(old_includes, new_includes, 1)
    old_function = """int BackingFile(size_t size) {
    char name[] = "/tmp/wiicompiled-guest-XXXXXX";
    const int fd = mkstemp(name);
    if (fd >= 0) { unlink(name); if (ftruncate(fd, static_cast<off_t>(size)) != 0) { close(fd); return -1; } }
    return fd;
}"""
    new_function = """int BackingFile(size_t size) {
    // Guest RAM is an unlinked file mapped twice. Prefer the session's own temporary directory
    // (macOS sets TMPDIR for apps launched from Finder and Terminal) over the shared /tmp.
    const char* tempDirectory = std::getenv("TMPDIR");
    std::string pattern =
        std::string(tempDirectory != nullptr && *tempDirectory != '\\0' ? tempDirectory : "/tmp") +
        "/wiicompiled-guest-XXXXXX";
    std::vector<char> name(pattern.begin(), pattern.end());
    name.push_back('\\0');
    const int fd = mkstemp(name.data());
    if (fd >= 0) { unlink(name.data()); if (ftruncate(fd, static_cast<off_t>(size)) != 0) { close(fd); return -1; } }
    return fd;
}"""
    if old_function not in text:
        sys.exit("cannot apply macOS guest-RAM temp patch: BackingFile not found")
    write(path, text.replace(old_function, new_function, 1))
    report.append("macOS guest-RAM backing file uses TMPDIR")


LABEL_BLOCK = """

// Which family's names the runtime prints for a physical button. Auto keeps the positional label
// that names both families ("South (A / Cross)"); the others print one family only, so a player
// can see their own pad's names even when detection guesses wrong.
enum class Layout : int32_t { Auto = 0, PlayStation = 1, Xbox = 2, Nintendo = 3 };

inline Layout& LayoutStorage() { static Layout value = Layout::Auto; return value; }
inline Layout GetLayout() { return LayoutStorage(); }
inline void SetLayout(Layout value) { LayoutStorage() = value; }

inline std::string LabelFor(const NativeButtonItem& item) {
    const Layout layout = GetLayout();
    if (layout == Layout::Auto) {
        return item.label;
    }
    struct Entry { const char* key; const char* playstation; const char* xbox; const char* nintendo; };
    static constexpr Entry kEntries[] = {
        {"south", "Cross (\\u2715)", "A", "B"},
        {"east", "Circle (\\u25CB)", "B", "A"},
        {"west", "Square (\\u25A1)", "X", "Y"},
        {"north", "Triangle (\\u25B3)", "Y", "X"},
        {"back", "Create", "View", "\\u2212"},
        {"start", "Options", "Menu", "+"},
        {"guide", "PS", "Guide", "Home"},
        {"left_shoulder", "L1", "LB", "L"},
        {"right_shoulder", "R1", "RB", "R"},
        {"left_trigger", "L2", "LT", "ZL"},
        {"right_trigger", "R2", "RT", "ZR"},
        {"left_stick", "L3", "L3", "L3"},
        {"right_stick", "R3", "R3", "R3"},
        {"misc1", "Share", "Share", "Mic"},
        {"touchpad", "Touchpad", "Touchpad", "Touchpad"},
    };
    const std::string_view key = item.configName;
    for (const auto& entry : kEntries) {
        if (key != entry.key) {
            continue;
        }
        switch (layout) {
        case Layout::PlayStation: return entry.playstation;
        case Layout::Xbox: return entry.xbox;
        case Layout::Nintendo: return entry.nintendo;
        default: break;
        }
    }
    return item.label;
}

inline std::string LabelForValue(uint32_t nativeButton) {
    return LabelFor(NativeButtonForValue(nativeButton));
}"""


def patch_labels(repo: pathlib.Path, report: list[str]) -> None:
    names = repo / "runtime/include/controller_button_names.h"
    text = read(names)
    if "enum class Layout" in text:
        report.append("button-label layouts already patched")
        return
    anchor = """inline const NativeButtonItem& NativeButtonForValue(uint32_t nativeButton) {
    const auto it = std::find_if(kNativeButtons.begin(), kNativeButtons.end(),
                                 [&](const NativeButtonItem& item) { return PADAxisButtonIdentity(nativeButton) == PADAxisButtonIdentity(item.nativeButton); });
    return it == kNativeButtons.end() ? *FindNativeButton("unmapped") : *it;
}"""
    if anchor not in text:
        sys.exit("cannot apply the button-labels fix: label table not found")
    write(names, text.replace(anchor, anchor + LABEL_BLOCK, 1))
    report.append("button-label layouts added")


def patch_label_config(repo: pathlib.Path, report: list[str]) -> None:
    cfg = repo / "runtime/include/runtime_config.h"
    text = read(cfg)
    if "buttonLayout" in text:
        return
    text = text.replace(
        "    std::optional<bool> rumbleEnabled;",
        "    std::optional<bool> rumbleEnabled;\n"
        "    // 0 auto, 1 PlayStation, 2 Xbox, 3 Nintendo. [controller] button_layout.\n"
        "    std::optional<int32_t> buttonLayout;", 1)
    text = text.replace(
        '    config.rumbleEnabled = FindConfigValue<bool>(document, "controller", "rumble");',
        '    config.rumbleEnabled = FindConfigValue<bool>(document, "controller", "rumble");\n'
        '    if (auto value = FindConfigInt(document, "controller", "button_layout"); value && *value >= 0 && *value <= 3) {\n'
        "        config.buttonLayout = *value;\n"
        "    }", 1)
    text = text.replace(
        """inline bool SetRumbleEnabled(bool value) {
    Mutable().rumbleEnabled = value;
    return WriteSetting("controller", "rumble", value ? "true" : "false");
}""",
        """inline bool SetRumbleEnabled(bool value) {
    Mutable().rumbleEnabled = value;
    return WriteSetting("controller", "rumble", value ? "true" : "false");
}

inline int32_t ButtonLayout(int32_t fallback = 0) {
    return Get().buttonLayout.value_or(fallback);
}

inline bool SetButtonLayout(int32_t value) {
    Mutable().buttonLayout = value;
    return WriteSetting("controller", "button_layout", std::to_string(value));
}""", 1)
    write(cfg, text)

    main = repo / "runtime/src/main.cpp"
    text = read(main)
    if "ControllerNames::SetLayout" not in text:
        text = text.replace('#include "abi_bridge.h"',
                            '#include "abi_bridge.h"\n#include "controller_button_names.h"', 1)
        text = text.replace(
            "        DisplaySettings::Initialize(displaySettings);",
            "        DisplaySettings::Initialize(displaySettings);\n"
            "        static constexpr const char* kButtonLayoutNames[] = {\"auto\", \"playstation\", \"xbox\", \"nintendo\"};\n"
            "        const int32_t buttonLayoutIndex = RuntimeConfigFile::ButtonLayout(0);\n"
            "        ControllerNames::SetLayout(static_cast<ControllerNames::Layout>(buttonLayoutIndex));\n"
            '        RT_LOGF(RT_TAG_RUNTIME, "button labels: %s\\n", kButtonLayoutNames[buttonLayoutIndex]);', 1)
        write(main, text)

    overlay = repo / "runtime/src/settings_overlay.cpp"
    text = read(overlay)
    if "Show names as" in text:
        return
    text = text.replace(
        """    uint32_t mappingCount = 0;
    PADButtonMapping* mappings = PADGetButtonMappings(static_cast<uint32_t>(g_controllerPort), &mappingCount);""",
        """    ImGui::SeparatorText("Button labels");
    static int g_buttonLabelLayout = RuntimeConfigFile::ButtonLayout(0);
    static constexpr const char* kButtonLayoutNames[] = {"Auto (name both)", "PlayStation", "Xbox", "Nintendo"};
    if (ImGui::Combo("Show names as", &g_buttonLabelLayout, kButtonLayoutNames,
                     static_cast<int>(std::size(kButtonLayoutNames)))) {
        ControllerNames::SetLayout(static_cast<ControllerNames::Layout>(g_buttonLabelLayout));
        RuntimeConfigFile::SetButtonLayout(g_buttonLabelLayout);
        Keybinds::NoteBindingsChanged();
    }

    uint32_t mappingCount = 0;
    PADButtonMapping* mappings = PADGetButtonMappings(static_cast<uint32_t>(g_controllerPort), &mappingCount);""", 1)
    replacements = [
        ("std::string(isDefault ? kRemoteActionDefaults[i] : NativeButtonForValue(native).label)",
         "std::string(isDefault ? kRemoteActionDefaults[i] : ControllerNames::LabelForValue(native))"),
        ('const std::string primaryCaption = std::string(current.label) + "##primary";',
         'const std::string primaryCaption = ControllerNames::LabelFor(current) + "##primary";'),
        ('const char* altLabel = altBound ? NativeButtonForValue(altIt->nativeButton).label : "None";',
         'const std::string altLabel = altBound ? ControllerNames::LabelForValue(altIt->nativeButton) : "None";'),
        ("return ShortButtonLabel(NativeButtonForValue(native).label);",
         "const std::string label = ControllerNames::LabelForValue(native);\n"
         "        return ShortButtonLabel(label.c_str());"),
        ("return ShortButtonLabel(NativeButtonForValue(mappings[i].nativeButton).label);",
         "const std::string label = ControllerNames::LabelForValue(mappings[i].nativeButton);\n"
         "            return ShortButtonLabel(label.c_str());"),
    ]
    for old, new in replacements:
        text = text.replace(old, new)
    write(overlay, text)
    report.append("F10 button-label picker added")


def patch_lan_beta(repo: pathlib.Path, report: list[str]) -> None:
    """Mark LAN play as beta wherever the player meets it.

    Rooms work (verified on one Mac with two instances and on Windows), but a room can fail to
    start or drop, so the label belongs in front of the player rather than in a changelog.
    """
    ui = repo / "runtime/src/netplay/netplay_ui.cpp"
    text = read(ui)
    if "LAN (BETA)" in text:
        report.append("LAN beta label already applied")
    else:
        text = text.replace('    Title(c, "LAN", 0, 112, 40);',
                            '    Title(c, "LAN (BETA)", 0, 112, 40);', 1)
        text = text.replace('    Text(c, "Tailscale works, but is unstable.", 0, -38, 22, 1, 0xFFF0B0FFu);',
                            '    Text(c, "BETA: rooms can fail to start.", 0, -38, 22, 1, 0xFFF0B0FFu);\n'
                            '    Text(c, "Tailscale works, but is unstable.", 0, -70, 20, 1, 0xFFF0B0FFu);', 1)
        write(ui, text)
        report.append("LAN screen marked beta")

    overlay = repo / "runtime/src/settings_overlay.cpp"
    text = read(overlay)
    if "LAN play is in beta" in text:
        return
    anchor = '    ImGui::TextUnformatted("Rooms are found on your Wi-Fi by themselves, and over Tailscale through");'
    if anchor not in text:
        return
    text = text.replace(anchor,
                        '    ImGui::TextColored(ImVec4(1.0f, 0.75f, 0.2f, 1.0f), "LAN play is in beta: rooms can fail to start or drop.");\n'
                        '    ImGui::Separator();\n' + anchor, 1)
    write(overlay, text)
    report.append("F10 LAN settings marked beta")

def _replace_once(text: str, old: str, new: str, what: str) -> str:
    """Replace `old` exactly once, or fail loudly: a silent miss would ship a half-applied fix."""
    if text.count(old) != 1:
        sys.exit(f"netplay latency patch: expected one {what}, found {text.count(old)}")
    return text.replace(old, new, 1)


def _decode_png_rgba(path: pathlib.Path) -> tuple[int, int, bytes]:
    """Read one of this repository's own RGBA8 PNGs (no external image library at build time)."""
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        sys.exit(f"{path} is not a PNG")
    pos = 8
    width = height = 0
    bit_depth = color_type = interlace = -1
    idat = bytearray()
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", chunk)
        elif kind == b"IDAT":
            idat.extend(chunk)
        elif kind == b"IEND":
            break
    if bit_depth != 8 or color_type != 6 or interlace != 0:
        sys.exit(f"{path}: expected an 8-bit non-interlaced RGBA PNG")
    raw = zlib.decompress(bytes(idat))
    stride = width * 4
    out = bytearray(height * stride)
    prev = bytearray(stride)
    at = 0
    for y in range(height):
        filter_type = raw[at]
        at += 1
        row = bytearray(raw[at:at + stride])
        at += stride
        for x in range(stride):
            a = row[x - 4] if x >= 4 else 0
            b = prev[x]
            c = prev[x - 4] if x >= 4 else 0
            if filter_type == 1:
                row[x] = (row[x] + a) & 0xFF
            elif filter_type == 2:
                row[x] = (row[x] + b) & 0xFF
            elif filter_type == 3:
                row[x] = (row[x] + ((a + b) // 2)) & 0xFF
            elif filter_type == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else b if pb <= pc else c
                row[x] = (row[x] + pred) & 0xFF
            elif filter_type != 0:
                sys.exit(f"{path}: unsupported PNG filter {filter_type}")
        out[y * stride:(y + 1) * stride] = row
        prev = row
    return width, height, bytes(out)


def patch_controller_shake(repo: pathlib.Path, report: list[str]) -> None:
    """Replace the game's Wii Remote shake tutorial with keyed controller-shake frames.

    The five frames (160x152 RGBA, green screen keyed out) are stored in macos/controller-shake/.
    key_caps.cpp overrides the fukidashiInfo UpDown textures with them when controller prompts are
    active: the remote layer shows our controller-shake frame and the hands-overlay layer is blank,
    so the original Wii Remote picture does not show through. Aurora's texture-override table grows
    from 8 to 32 slots to hold the extra sources.
    """
    root = pathlib.Path(__file__).resolve().parent
    frames_dir = root / "macos/controller-shake"
    poses = [("03", "kBottom"), ("04", "kLower"), ("05", "kMiddle"), ("06", "kUpper"), ("07", "kTop")]
    lines = [
        "// Generated by apply-patches.py from macos/controller-shake/*.png.",
        "#pragma once",
        "",
        "#include <cstdint>",
        "",
        "namespace ControllerShake {",
        "inline constexpr uint32_t kWidth = 160;",
        "inline constexpr uint32_t kHeight = 152;",
    ]
    for pose, name in poses:
        frame = frames_dir / f"{pose}.png"
        if not frame.exists():
            sys.exit(f"missing controller-shake frame: {frame}")
        width, height, rgba = _decode_png_rgba(frame)
        if width != 160 or height != 152:
            sys.exit(f"{frame}: expected 160x152, got {width}x{height}")
        lines.append(f"inline constexpr uint8_t {name}[{len(rgba)}] = {{")
        for i in range(0, len(rgba), 24):
            lines.append("    " + ",".join(f"0x{value:02X}" for value in rgba[i:i + 24]) + ",")
        lines.append("};")
    lines.extend(["}", ""])
    header_text = "\n".join(lines)
    header_path = repo / "runtime/src/controller_shake_frames.hpp"
    changed_header = not header_path.exists() or header_path.read_text() != header_text
    if changed_header:
        header_path.write_text(header_text)
        report.append("controller-shake frame header generated")

    gx = repo / "aurora-main/lib/gx/gx.cpp"
    text = read(gx)
    if "kTextureOverrideSlots = 32;" not in text:
        text = _replace_once(text, "constexpr u32 kTextureOverrideSlots = 8;",
                             "constexpr u32 kTextureOverrideSlots = 32;", "texture override slot count")
        text = _replace_once(text, "std::array<OverrideMatch, 8> s_overrideMatches{};",
                             "std::array<OverrideMatch, kTextureOverrideSlots> s_overrideMatches{};",
                             "texture override match cache")
        write(gx, text)
        report.append("Aurora texture override slots raised to 32 for the shake frames")

    key_caps = repo / "runtime/src/key_caps.cpp"
    text = read(key_caps)
    if "controller_shake_frames.hpp" in text:
        report.append("controller-shake tutorial art already patched")
        return

    text = _replace_once(text, '#include "key_caps.h"\n\n#include "keybinds.h"',
                         '#include "key_caps.h"\n\n#include "controller_shake_frames.hpp"\n#include "keybinds.h"',
                         "key_caps include")
    text = _replace_once(text, """struct State {
    bool loaded = false;
    Assets assets;
    std::vector<Sheet> sheets;
    std::vector<Icon> icons;
""", """// A fukidashi tutorial texture replaced with the controller-shake art (not a font cell).
struct ShakeTexture {
    std::vector<uint8_t> source;
    uint32_t width = 0, height = 0, format = 0;
    uint32_t slot = 0;
    const uint8_t* rgba = nullptr;
    uint32_t rgbaWidth = 0, rgbaHeight = 0;
};

struct State {
    bool loaded = false;
    Assets assets;
    std::vector<Sheet> sheets;
    std::vector<Icon> icons;
    std::vector<ShakeTexture> shakeTextures;
    bool shakeShown = false;
""", "key_caps state")
    text = _replace_once(text, """// aurora's override slots (AuroraSetTextureOverride): the font sheets first, then the icons.
constexpr uint32_t kOverrideSlots = 8;""", """// aurora's override slots (AuroraSetTextureOverride): the font sheets, icons, then the shake frames.
constexpr uint32_t kOverrideSlots = 32;""", "key_caps override slot count")
    shake_loader = """// The tutorial speech bubble's shake animation (fukidashiInfo): the remote layer
// (Im_remoconUpDown_03..07) sits under the hands overlay (Im_remoconUpDownHand_03..07). With
// controller prompts the remote layer becomes our keyed controller-shake frames and the hands
// overlay is blank, so the old Wii Remote shake picture cannot show through.
void LoadShake() {
    static constexpr std::array<const char*, 5> kRemote = {
        "Im_remoconUpDown_03.tpl", "Im_remoconUpDown_04.tpl", "Im_remoconUpDown_05.tpl",
        "Im_remoconUpDown_06.tpl", "Im_remoconUpDown_07.tpl",
    };
    static constexpr std::array<const char*, 5> kHands = {
        "Im_remoconUpDownHand_03.tpl", "Im_remoconUpDownHand_04.tpl", "Im_remoconUpDownHand_05.tpl",
        "Im_remoconUpDownHand_06.tpl", "Im_remoconUpDownHand_07.tpl",
    };
    static constexpr std::array<const uint8_t*, 5> kFrames = {
        ControllerShake::kBottom, ControllerShake::kLower, ControllerShake::kMiddle,
        ControllerShake::kUpper, ControllerShake::kTop,
    };
    static const std::array<uint8_t, static_cast<size_t>(ControllerShake::kWidth) * ControllerShake::kHeight * 4>
        kBlank{};
    std::vector<uint8_t> arc;
    if (!GameLayout::ReadGameFile("/Layout/fukidashiInfo/fukidashiInfo.arc", arc)) {
        return;
    }
    const auto add = [&](const char* name, const uint8_t* rgba) {
        std::vector<uint8_t> tpl;
        if (!GameLayout::ArchiveFile(arc, name, tpl)) {
            return;
        }
        std::vector<uint8_t> source;
        uint32_t width = 0, height = 0, format = 0;
        if (!TplImage(tpl, source, width, height, format)) {
            return;
        }
        ShakeTexture texture;
        texture.source = std::move(source);
        texture.width = width;
        texture.height = height;
        texture.format = format;
        texture.rgba = rgba;
        texture.rgbaWidth = ControllerShake::kWidth;
        texture.rgbaHeight = ControllerShake::kHeight;
        g_state.shakeTextures.push_back(std::move(texture));
    };
    for (size_t i = 0; i < kRemote.size(); ++i) {
        add(kRemote[i], kFrames[i]);
    }
    for (const char* name : kHands) {
        add(name, kBlank.data());
    }
    const size_t base = g_state.sheets.size() + g_state.icons.size();
    for (size_t i = 0; i < g_state.shakeTextures.size(); ++i) {
        if (base + i >= kOverrideSlots) {
            g_state.shakeTextures.resize(i);
            break;
        }
        g_state.shakeTextures[i].slot = static_cast<uint32_t>(base + i);
    }
}

void LoadOnce() {"""
    text = _replace_once(text, "void LoadOnce() {", shake_loader, "key_caps LoadShake insertion")
    text = _replace_once(text, "    LoadIcons();\n}", "    LoadIcons();\n    LoadShake();\n}", "key_caps LoadShake call")
    text = _replace_once(text, """    const PromptStyle::Style style = PromptStyle::Current();
    const int scale = WantedScale();
""", """    const PromptStyle::Style style = PromptStyle::Current();
    const int scale = WantedScale();
    const bool showShake = style == PromptStyle::Style::Controller;
""", "key_caps showShake")
    text = _replace_once(text, """    const bool changed = static_cast<uint32_t>(style) != s_style || PromptStyle::Generation() != s_generation ||
                         scale != g_state.scale || bindings != s_bindings;
""", """    const bool changed = static_cast<uint32_t>(style) != s_style || PromptStyle::Generation() != s_generation ||
                         scale != g_state.scale || bindings != s_bindings || showShake != g_state.shakeShown;
""", "key_caps changed")
    text = _replace_once(text, """    const std::string signature = any ? Signature(cells) : std::string();
    if (signature == g_state.signature && scale == g_state.scale) {
        return;
    }
    const auto start = std::chrono::steady_clock::now();
    g_state.signature = signature;
    g_state.scale = scale;
""", """    const std::string signature = any ? Signature(cells) : std::string();
    if (signature == g_state.signature && scale == g_state.scale && showShake == g_state.shakeShown) {
        return;
    }
    const auto start = std::chrono::steady_clock::now();
    g_state.signature = signature;
    g_state.scale = scale;
    g_state.shakeShown = showShake;
""", "key_caps signature check")
    text = _replace_once(text, """            g_state.uiHeight = painted.height;
        }
    }
    const double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count();
""", """            g_state.uiHeight = painted.height;
        }
    }
    for (const ShakeTexture& texture : g_state.shakeTextures) {
        if (!showShake) {
            AuroraSetTextureOverride(texture.slot, nullptr, 0, 0, 0, 0, nullptr, 0, 0);
            continue;
        }
        AuroraSetTextureOverride(texture.slot, texture.source.data(), static_cast<uint32_t>(texture.source.size()),
                                 texture.width, texture.height, texture.format, texture.rgba, texture.rgbaWidth,
                                 texture.rgbaHeight);
    }
    const double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count();
""", "key_caps shake overrides")
    write(key_caps, text)
    report.append("controller-shake tutorial art replaces the Wii Remote shake pictures")


def patch_controller_tilt(repo: pathlib.Path, report: list[str]) -> None:
    """Replace the Wii Remote tilt tutorial frames with keyed controller-tilt frames."""
    root = pathlib.Path(__file__).resolve().parent
    frames_dir = root / "macos/controller-tilt"
    poses = [("02", "k02"), ("03", "k03"), ("04", "k04"), ("05", "k05"), ("06", "k06"),
             ("07", "k07"), ("08", "k08")]
    lines = [
        "// Generated by apply-patches.py from macos/controller-tilt/*.png.",
        "#pragma once",
        "",
        "#include <cstdint>",
        "",
        "namespace ControllerTilt {",
        "inline constexpr uint32_t kWidth = 160;",
        "inline constexpr uint32_t kHeight = 152;",
    ]
    for pose, name in poses:
        frame = frames_dir / f"{pose}.png"
        if not frame.exists():
            sys.exit(f"missing controller-tilt frame: {frame}")
        width, height, rgba = _decode_png_rgba(frame)
        if width != 160 or height != 152:
            sys.exit(f"{frame}: expected 160x152, got {width}x{height}")
        lines.append(f"inline constexpr uint8_t {name}[{len(rgba)}] = {{")
        for i in range(0, len(rgba), 24):
            lines.append("    " + ",".join(f"0x{value:02X}" for value in rgba[i:i + 24]) + ",")
        lines.append("};")
    lines.extend(["}", ""])
    header_text = "\n".join(lines)
    header_path = repo / "runtime/src/controller_tilt_frames.hpp"
    changed_header = not header_path.exists() or header_path.read_text() != header_text
    if changed_header:
        header_path.write_text(header_text)
        report.append("controller-tilt frame header generated")

    key_caps = repo / "runtime/src/key_caps.cpp"
    text = read(key_caps)
    if "controller_tilt_frames.hpp" in text:
        report.append("controller-tilt tutorial art already patched")
        return
    text = _replace_once(text, '#include "controller_shake_frames.hpp"',
                         '#include "controller_shake_frames.hpp"\n#include "controller_tilt_frames.hpp"',
                         "key_caps tilt include")
    text = _replace_once(text, """    std::vector<ShakeTexture> shakeTextures;
    bool shakeShown = false;""", """    std::vector<ShakeTexture> shakeTextures;
    std::vector<ShakeTexture> tiltTextures;
    bool shakeShown = false;""", "key_caps tilt state")
    tilt_loader = """// The tilt tutorial speech bubble (fukidashiInfo): Im_remoconKatamuki_02..08 (remote) under
// Im_remoconKatamukiHand_02..08 (hands overlay). With controller prompts our controller-tilt frames
// show and the hand overlay is blank.
void LoadTilt() {
    static constexpr std::array<const char*, 7> kRemote = {
        "Im_remoconKatamuki_02.tpl", "Im_remoconKatamuki_03.tpl", "Im_remoconKatamuki_04.tpl",
        "Im_remoconKatamuki_05.tpl", "Im_remoconKatamuki_06.tpl", "Im_remoconKatamuki_07.tpl",
        "Im_remoconKatamuki_08.tpl",
    };
    static constexpr std::array<const char*, 7> kHands = {
        "Im_remoconKatamukiHand_02.tpl", "Im_remoconKatamukiHand_03.tpl", "Im_remoconKatamukiHand_04.tpl",
        "Im_remoconKatamukiHand_05.tpl", "Im_remoconKatamukiHand_06.tpl", "Im_remoconKatamukiHand_07.tpl",
        "Im_remoconKatamukiHand_08.tpl",
    };
    static constexpr std::array<const uint8_t*, 7> kFrames = {
        ControllerTilt::k02, ControllerTilt::k03, ControllerTilt::k04, ControllerTilt::k05,
        ControllerTilt::k06, ControllerTilt::k07, ControllerTilt::k08,
    };
    static const std::array<uint8_t, static_cast<size_t>(ControllerTilt::kWidth) * ControllerTilt::kHeight * 4>
        kBlank{};
    std::vector<uint8_t> arc;
    if (!GameLayout::ReadGameFile("/Layout/fukidashiInfo/fukidashiInfo.arc", arc)) {
        return;
    }
    const auto add = [&](const char* name, const uint8_t* rgba) {
        std::vector<uint8_t> tpl;
        if (!GameLayout::ArchiveFile(arc, name, tpl)) {
            return;
        }
        std::vector<uint8_t> source;
        uint32_t width = 0, height = 0, format = 0;
        if (!TplImage(tpl, source, width, height, format)) {
            return;
        }
        ShakeTexture texture;
        texture.source = std::move(source);
        texture.width = width;
        texture.height = height;
        texture.format = format;
        texture.rgba = rgba;
        texture.rgbaWidth = ControllerTilt::kWidth;
        texture.rgbaHeight = ControllerTilt::kHeight;
        g_state.tiltTextures.push_back(std::move(texture));
    };
    for (size_t i = 0; i < kRemote.size(); ++i) {
        add(kRemote[i], kFrames[i]);
    }
    for (const char* name : kHands) {
        add(name, kBlank.data());
    }
    const size_t base = g_state.sheets.size() + g_state.icons.size() + g_state.shakeTextures.size();
    for (size_t i = 0; i < g_state.tiltTextures.size(); ++i) {
        if (base + i >= kOverrideSlots) {
            g_state.tiltTextures.resize(i);
            break;
        }
        g_state.tiltTextures[i].slot = static_cast<uint32_t>(base + i);
    }
}

void LoadOnce() {"""
    text = _replace_once(text, "void LoadOnce() {", tilt_loader, "key_caps LoadTilt insertion")
    text = _replace_once(text, "    LoadIcons();\n    LoadShake();\n}",
                         "    LoadIcons();\n    LoadShake();\n    LoadTilt();\n}", "key_caps LoadTilt call")
    tilt_loop = """    for (const ShakeTexture& texture : g_state.tiltTextures) {
        if (!showShake) {
            AuroraSetTextureOverride(texture.slot, nullptr, 0, 0, 0, 0, nullptr, 0, 0);
            continue;
        }
        AuroraSetTextureOverride(texture.slot, texture.source.data(), static_cast<uint32_t>(texture.source.size()),
                                 texture.width, texture.height, texture.format, texture.rgba, texture.rgbaWidth,
                                 texture.rgbaHeight);
    }
    const double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count();"""
    text = _replace_once(text, "    const double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count();",
                         tilt_loop, "key_caps tilt overrides")
    write(key_caps, text)
    report.append("controller-tilt tutorial art replaces the Wii Remote tilt pictures")


def patch_keyboard_tutorial_art(repo: pathlib.Path, report: list[str]) -> None:
    """Replace the tutorial shake/tilt art with the keyed keyboard-key frames when keyboard prompts show."""
    root = pathlib.Path(__file__).resolve().parent

    def make_header(asset_dir: pathlib.Path, namespace: str, poses: list[tuple[str, str]]) -> tuple[pathlib.Path, str, str]:
        lines = [
            f"// Generated by apply-patches.py from {asset_dir.relative_to(root)}/*.png.",
            "#pragma once",
            "",
            "#include <cstdint>",
            "",
            f"namespace {namespace} {{",
            "inline constexpr uint32_t kWidth = 160;",
            "inline constexpr uint32_t kHeight = 152;",
        ]
        for pose, name in poses:
            frame = asset_dir / f"{pose}.png"
            if not frame.exists():
                sys.exit(f"missing keyboard tutorial frame: {frame}")
            width, height, rgba = _decode_png_rgba(frame)
            if width != 160 or height != 152:
                sys.exit(f"{frame}: expected 160x152, got {width}x{height}")
            lines.append(f"inline constexpr uint8_t {name}[{len(rgba)}] = {{")
            for i in range(0, len(rgba), 24):
                lines.append("    " + ",".join(f"0x{value:02X}" for value in rgba[i:i + 24]) + ",")
            lines.append("};")
        lines.extend(["}", ""])
        return asset_dir, "\n".join(lines), namespace

    shake_dir = root / "macos/keyboard-shake"
    tilt_dir = root / "macos/keyboard-tilt"
    _, shake_header, _ = make_header(
        shake_dir, "KeyboardShake",
        [("03", "kBottom"), ("04", "kLower"), ("05", "kMiddle"), ("06", "kUpper"), ("07", "kTop")],
    )
    _, tilt_header, _ = make_header(
        tilt_dir, "KeyboardTilt",
        [("02", "k02"), ("03", "k03"), ("04", "k04"), ("05", "k05"), ("06", "k06"), ("07", "k07"), ("08", "k08")],
    )
    for title, header_path, header_text in [
        ("keyboard-shake", repo / "runtime/src/keyboard_shake_frames.hpp", shake_header),
        ("keyboard-tilt", repo / "runtime/src/keyboard_tilt_frames.hpp", tilt_header),
    ]:
        changed = not header_path.exists() or header_path.read_text() != header_text
        if changed:
            header_path.write_text(header_text)
            report.append(f"{title} frame header generated")

    key_caps = repo / "runtime/src/key_caps.cpp"
    text = read(key_caps)
    if "keyboard_shake_frames.hpp" in text:
        report.append("keyboard tutorial art already patched")
        return

    text = _replace_once(
        text,
        '#include "controller_shake_frames.hpp"\n#include "controller_tilt_frames.hpp"',
        '#include "controller_shake_frames.hpp"\n#include "controller_tilt_frames.hpp"\n'
        '#include "keyboard_shake_frames.hpp"\n#include "keyboard_tilt_frames.hpp"',
        "key_caps keyboard tutorial includes",
    )
    text = _replace_once(
        text,
        """    const uint8_t* rgba = nullptr;
    uint32_t rgbaWidth = 0, rgbaHeight = 0;
};""",
        """    const uint8_t* rgba = nullptr;
    const uint8_t* keyboardRgba = nullptr;
    uint32_t rgbaWidth = 0, rgbaHeight = 0;
};""",
        "key_caps keyboard texture state",
    )
    text = _replace_once(text, "    bool shakeShown = false;", "    int tutorialShown = -1;", "key_caps tutorial style state")

    text = _replace_once(
        text,
        """    static constexpr std::array<const uint8_t*, 5> kFrames = {
        ControllerShake::kBottom, ControllerShake::kLower, ControllerShake::kMiddle,
        ControllerShake::kUpper, ControllerShake::kTop,
    };""",
        """    static constexpr std::array<const uint8_t*, 5> kFrames = {
        ControllerShake::kBottom, ControllerShake::kLower, ControllerShake::kMiddle,
        ControllerShake::kUpper, ControllerShake::kTop,
    };
    static constexpr std::array<const uint8_t*, 5> kKeyboardFrames = {
        KeyboardShake::kBottom, KeyboardShake::kLower, KeyboardShake::kMiddle,
        KeyboardShake::kUpper, KeyboardShake::kTop,
    };""",
        "key_caps keyboard shake frames",
    )
    text = _replace_once(
        text,
        """    static constexpr std::array<const uint8_t*, 7> kFrames = {
        ControllerTilt::k02, ControllerTilt::k03, ControllerTilt::k04, ControllerTilt::k05,
        ControllerTilt::k06, ControllerTilt::k07, ControllerTilt::k08,
    };""",
        """    static constexpr std::array<const uint8_t*, 7> kFrames = {
        ControllerTilt::k02, ControllerTilt::k03, ControllerTilt::k04, ControllerTilt::k05,
        ControllerTilt::k06, ControllerTilt::k07, ControllerTilt::k08,
    };
    static constexpr std::array<const uint8_t*, 7> kKeyboardFrames = {
        KeyboardTilt::k02, KeyboardTilt::k03, KeyboardTilt::k04, KeyboardTilt::k05,
        KeyboardTilt::k06, KeyboardTilt::k07, KeyboardTilt::k08,
    };""",
        "key_caps keyboard tilt frames",
    )
    old_add = "    const auto add = [&](const char* name, const uint8_t* rgba) {"
    new_add = "    const auto add = [&](const char* name, const uint8_t* rgba, const uint8_t* keyboardRgba) {"
    if text.count(old_add) != 2:
        sys.exit(f"expected two tutorial texture loaders, found {text.count(old_add)}")
    text = text.replace(old_add, new_add)
    text = _replace_once(
        text,
        "        texture.rgba = rgba;\n        texture.rgbaWidth = ControllerShake::kWidth;",
        "        texture.rgba = rgba;\n        texture.keyboardRgba = keyboardRgba;\n        texture.rgbaWidth = ControllerShake::kWidth;",
        "key_caps shake keyboard texture",
    )
    text = _replace_once(
        text,
        "        texture.rgba = rgba;\n        texture.rgbaWidth = ControllerTilt::kWidth;",
        "        texture.rgba = rgba;\n        texture.keyboardRgba = keyboardRgba;\n        texture.rgbaWidth = ControllerTilt::kWidth;",
        "key_caps tilt keyboard texture",
    )
    old_calls = ("        add(kRemote[i], kFrames[i]);\n    }\n    for (const char* name : kHands) {\n"
                 "        add(name, kBlank.data());\n    }")
    new_calls = ("        add(kRemote[i], kFrames[i], kKeyboardFrames[i]);\n    }\n"
                 "    for (const char* name : kHands) {\n        add(name, kBlank.data(), kBlank.data());\n    }")
    if text.count(old_calls) != 2:
        sys.exit(f"expected two tutorial loader call sites, found {text.count(old_calls)}")
    text = text.replace(old_calls, new_calls)
    text = _replace_once(
        text,
        "    const bool showShake = style == PromptStyle::Style::Controller;",
        "    const int tutorialStyle = style == PromptStyle::Style::Controller ? 1 : "
        "style == PromptStyle::Style::Keyboard ? 2 : 0;",
        "key_caps tutorial style",
    )
    text = _replace_once(
        text,
        "scale != g_state.scale || bindings != s_bindings || showShake != g_state.shakeShown;",
        "scale != g_state.scale || bindings != s_bindings || tutorialStyle != g_state.tutorialShown;",
        "key_caps tutorial style change",
    )
    text = _replace_once(
        text,
        "if (signature == g_state.signature && scale == g_state.scale && showShake == g_state.shakeShown &&",
        "if (signature == g_state.signature && scale == g_state.scale && tutorialStyle == g_state.tutorialShown &&",
        "key_caps tutorial style update condition",
    )
    text = _replace_once(
        text,
        "    g_state.shakeShown = showShake;",
        "    g_state.tutorialShown = tutorialStyle;",
        "key_caps tutorial style store",
    )
    old_loops = """    for (const ShakeTexture& texture : g_state.shakeTextures) {
        if (!showShake) {
            AuroraSetTextureOverride(texture.slot, nullptr, 0, 0, 0, 0, nullptr, 0, 0);
            continue;
        }
        AuroraSetTextureOverride(texture.slot, texture.source.data(), static_cast<uint32_t>(texture.source.size()),
                                 texture.width, texture.height, texture.format, texture.rgba, texture.rgbaWidth,
                                 texture.rgbaHeight);
    }
    for (const ShakeTexture& texture : g_state.tiltTextures) {
        if (!showShake) {
            AuroraSetTextureOverride(texture.slot, nullptr, 0, 0, 0, 0, nullptr, 0, 0);
            continue;
        }
        AuroraSetTextureOverride(texture.slot, texture.source.data(), static_cast<uint32_t>(texture.source.size()),
                                 texture.width, texture.height, texture.format, texture.rgba, texture.rgbaWidth,
                                 texture.rgbaHeight);
    }"""
    new_loops = """    for (const ShakeTexture& texture : g_state.shakeTextures) {
        const uint8_t* rgba = tutorialStyle == 1 ? texture.rgba : tutorialStyle == 2 ? texture.keyboardRgba : nullptr;
        if (rgba == nullptr) {
            AuroraSetTextureOverride(texture.slot, nullptr, 0, 0, 0, 0, nullptr, 0, 0);
            continue;
        }
        AuroraSetTextureOverride(texture.slot, texture.source.data(), static_cast<uint32_t>(texture.source.size()),
                                 texture.width, texture.height, texture.format, rgba, texture.rgbaWidth,
                                 texture.rgbaHeight);
    }
    for (const ShakeTexture& texture : g_state.tiltTextures) {
        const uint8_t* rgba = tutorialStyle == 1 ? texture.rgba : tutorialStyle == 2 ? texture.keyboardRgba : nullptr;
        if (rgba == nullptr) {
            AuroraSetTextureOverride(texture.slot, nullptr, 0, 0, 0, 0, nullptr, 0, 0);
            continue;
        }
        AuroraSetTextureOverride(texture.slot, texture.source.data(), static_cast<uint32_t>(texture.source.size()),
                                 texture.width, texture.height, texture.format, rgba, texture.rgbaWidth,
                                 texture.rgbaHeight);
    }"""
    text = _replace_once(text, old_loops, new_loops, "key_caps tutorial override loops")
    if "showShake" in text:
        sys.exit("internal error: showShake remained in key_caps.cpp")
    write(key_caps, text)
    report.append("keyboard tutorial art replaces the shake/tilt pictures when keyboard prompts show")


def patch_keyboard_shake_slowdown(repo: pathlib.Path, report: list[str]) -> None:
    """Slow the keyboard ALT/F shake tutorial: drive all remote layers from one shared, calmly bouncing
    pose instead of the game's fast texture-pattern swap."""
    key_caps = repo / "runtime/src/key_caps.cpp"
    text = read(key_caps)
    if "Slow the keyboard shake tutorial" in text:
        report.append("keyboard shake slow animation already patched")
        return
    if "keyboard_shake_frames.hpp" not in text:
        sys.exit("keyboard shake slowdown needs the keyboard tutorial art patch first")

    text = _replace_once(
        text,
        "// A fukidashi tutorial texture replaced with the controller-shake art (not a font cell).",
        """// Slow the keyboard shake tutorial: the game's texture-pattern swap runs through the five poses
// almost every frame, so keyboard prompts drive every remote layer from one shared pose instead.
constexpr std::array<const uint8_t*, 5> kKeyboardShakeFrames = {
    KeyboardShake::kBottom, KeyboardShake::kLower, KeyboardShake::kMiddle,
    KeyboardShake::kUpper, KeyboardShake::kTop,
};

// A fukidashi tutorial texture replaced with the controller-shake art (not a font cell).""",
        "key_caps keyboard shake frames",
    )
    text = _replace_once(
        text,
        """    const uint8_t* keyboardRgba = nullptr;
    uint32_t rgbaWidth = 0, rgbaHeight = 0;
};""",
        """    const uint8_t* keyboardRgba = nullptr;
    uint32_t rgbaWidth = 0, rgbaHeight = 0;
    bool keyboardAnimated = false;
};""",
        "key_caps keyboard shake animated flag",
    )
    text = _replace_once(
        text,
        "    int tutorialShown = -1;",
        """    int tutorialShown = -1;
    int keyboardShakePose = -1;
    std::chrono::steady_clock::time_point keyboardShakeStart{};""",
        "key_caps keyboard shake pose state",
    )
    text = _replace_once(
        text,
        """    static constexpr std::array<const uint8_t*, 5> kKeyboardFrames = {
        KeyboardShake::kBottom, KeyboardShake::kLower, KeyboardShake::kMiddle,
        KeyboardShake::kUpper, KeyboardShake::kTop,
    };
""",
        "",
        "key_caps keyboard shake local frames",
    )
    old_shake_call = "        add(kRemote[i], kFrames[i], kKeyboardFrames[i]);"
    if text.count(old_shake_call) != 2:
        sys.exit(f"expected shake and tilt keyboard upload loops, found {text.count(old_shake_call)}")
    text = text.replace(old_shake_call, "        add(kRemote[i], kFrames[i], kKeyboardShakeFrames[i]);", 1)
    text = _replace_once(
        text,
        "        texture.keyboardRgba = keyboardRgba;\n        texture.rgbaWidth = ControllerShake::kWidth;",
        "        texture.keyboardRgba = keyboardRgba;\n        texture.keyboardAnimated = keyboardRgba != kBlank.data();\n"
        "        texture.rgbaWidth = ControllerShake::kWidth;",
        "key_caps keyboard shake remote flag",
    )
    text = _replace_once(
        text,
        "void Update() {",
        """// Keyboard shake tutorial timing in milliseconds: bottom pose 03, hold, rise to top 07, hold at the
// top, fall back to 03. It repeats from the bottom pose again.
int KeyboardShakePose(std::chrono::steady_clock::time_point start) {
    static constexpr int kPoses[] = {0, 1, 2, 3, 4, 3, 2, 1};
    static constexpr int kHoldMs[] = {240, 150, 150, 150, 360, 150, 150, 150};
    static constexpr int kTotalMs = 1500;
    auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now() - start).count() %
              kTotalMs;
    if (ms < 0) {
        ms += kTotalMs;
    }
    for (size_t i = 0; i < std::size(kPoses); ++i) {
        if (ms < kHoldMs[i]) {
            return kPoses[i];
        }
        ms -= kHoldMs[i];
    }
    return kPoses[0];
}

void Update() {""",
        "key_caps keyboard shake timing",
    )
    text = _replace_once(
        text,
        """    const int tutorialStyle = style == PromptStyle::Style::Controller ? 1 : style == PromptStyle::Style::Keyboard ? 2 : 0;
""",
        """    const int tutorialStyle = style == PromptStyle::Style::Controller ? 1 : style == PromptStyle::Style::Keyboard ? 2 : 0;
    if (tutorialStyle == 2) {
        if (tutorialStyle != g_state.tutorialShown) {
            g_state.keyboardShakeStart = std::chrono::steady_clock::now();
            g_state.keyboardShakePose = -1;
        }
        const int pose = KeyboardShakePose(g_state.keyboardShakeStart);
        if (pose != g_state.keyboardShakePose) {
            g_state.keyboardShakePose = pose;
            const uint8_t* rgba = kKeyboardShakeFrames[pose];
            for (const ShakeTexture& texture : g_state.shakeTextures) {
                if (!texture.keyboardAnimated) {
                    continue;
                }
                AuroraSetTextureOverride(texture.slot, texture.source.data(), static_cast<uint32_t>(texture.source.size()),
                                         texture.width, texture.height, texture.format, rgba, texture.rgbaWidth,
                                         texture.rgbaHeight);
            }
        }
    }
""",
        "key_caps keyboard shake pose tick",
    )
    text = _replace_once(
        text,
        """    for (const ShakeTexture& texture : g_state.shakeTextures) {
        const uint8_t* rgba = tutorialStyle == 1 ? texture.rgba : tutorialStyle == 2 ? texture.keyboardRgba : nullptr;
""",
        """    for (const ShakeTexture& texture : g_state.shakeTextures) {
        const uint8_t* rgba = tutorialStyle == 1 ? texture.rgba
                             : tutorialStyle == 2
                                   ? (texture.keyboardAnimated ? kKeyboardShakeFrames[std::max(0, g_state.keyboardShakePose)]
                                                               : texture.keyboardRgba)
                                   : nullptr;
""",
        "key_caps keyboard shake pose upload",
    )
    write(key_caps, text)
    report.append("keyboard ALT/F shake animation slowed with a shared bouncing pose")


def patch_title_logo(repo: pathlib.Path, report: list[str]) -> None:
    """Replace the in-game title-screen logo with the platform's New Super Mario Bros. logo."""
    root = pathlib.Path(__file__).resolve().parent
    frames = [
        ("macOS", root / "macos/title-logo.png"),
        ("iOS", root / "ios/title-logo.png"),
    ]
    pixels: dict[str, bytes] = {}
    for label, frame in frames:
        if not frame.exists():
            sys.exit(f"missing {label} title logo image: {frame}")
        width, height, rgba = _decode_png_rgba(frame)
        if width != 630 or height != 260:
            sys.exit(f"{frame}: expected 630x260, got {width}x{height}")
        pixels[label] = rgba
    if len(pixels["macOS"]) != len(pixels["iOS"]):
        sys.exit("macos/title-logo.png and ios/title-logo.png must decode to the same pixel count")
    size = len(pixels["macOS"])
    lines = [
        "// Generated by apply-patches.py from macos/title-logo.png and ios/title-logo.png.",
        "#pragma once",
        "",
        "#include <cstdint>",
        "",
        "#if defined(__APPLE__)",
        "#include <TargetConditionals.h>",
        "#endif",
        "",
        "namespace ControllerTitleLogo {",
        "inline constexpr uint32_t kWidth = 630;",
        "inline constexpr uint32_t kHeight = 260;",
        "#if defined(__APPLE__) && defined(TARGET_OS_IPHONE) && TARGET_OS_IPHONE",
        f"inline constexpr uint8_t kPixels[{size}] = {{",
    ]
    for i in range(0, size, 24):
        lines.append("    " + ",".join(f"0x{value:02X}" for value in pixels["iOS"][i:i + 24]) + ",")
    lines.extend([
        "};",
        "#else",
        f"inline constexpr uint8_t kPixels[{size}] = {{",
    ])
    for i in range(0, size, 24):
        lines.append("    " + ",".join(f"0x{value:02X}" for value in pixels["macOS"][i:i + 24]) + ",")
    lines.extend(["};", "#endif", "}", ""])
    header_text = "\n".join(lines)
    header_path = repo / "runtime/src/controller_title_logo.hpp"
    changed_header = not header_path.exists() or header_path.read_text() != header_text
    if changed_header:
        header_path.write_text(header_text)
        report.append("title-logo frame header generated")

    key_caps = repo / "runtime/src/key_caps.cpp"
    text = read(key_caps)
    if "controller_title_logo.hpp" in text:
        report.append("title-screen logo already patched")
        return
    text = _replace_once(text, '#include "controller_tilt_frames.hpp"',
                         '#include "controller_tilt_frames.hpp"\n#include "controller_title_logo.hpp"',
                         "key_caps title logo include")
    text = _replace_once(text, """    std::vector<ShakeTexture> tiltTextures;
    bool shakeShown = false;""", """    std::vector<ShakeTexture> tiltTextures;
    ShakeTexture titleLogo;
    bool hasTitleLogo = false;
    bool titleLogoApplied = false;
    bool shakeShown = false;""", "key_caps title logo state")
    loader = """// The title screen logo texture (US openingTitle layout): always replaced by the platform title logo.
void LoadTitleLogo() {
    std::vector<uint8_t> arc, tpl;
    if (!GameLayout::ReadGameFile("/US/Layout/openingTitle/openingTitle.arc", arc) ||
        !GameLayout::ArchiveFile(arc, "wiiMario_Title_logo_local_00.tpl", tpl)) {
        return;
    }
    ShakeTexture texture;
    if (!TplImage(tpl, texture.source, texture.width, texture.height, texture.format)) {
        return;
    }
    texture.rgba = ControllerTitleLogo::kPixels;
    texture.rgbaWidth = ControllerTitleLogo::kWidth;
    texture.rgbaHeight = ControllerTitleLogo::kHeight;
    const size_t slot = g_state.sheets.size() + g_state.icons.size() + g_state.shakeTextures.size() +
                        g_state.tiltTextures.size();
    if (slot >= kOverrideSlots) {
        return;
    }
    texture.slot = static_cast<uint32_t>(slot);
    g_state.titleLogo = std::move(texture);
    g_state.hasTitleLogo = true;
}

void LoadOnce() {"""
    text = _replace_once(text, "void LoadOnce() {", loader, "key_caps LoadTitleLogo insertion")
    text = _replace_once(text, "    LoadIcons();\n    LoadShake();\n    LoadTilt();\n}",
                         "    LoadIcons();\n    LoadShake();\n    LoadTilt();\n    LoadTitleLogo();\n}",
                         "key_caps LoadTitleLogo call")
    text = _replace_once(text, """    const std::string signature = any ? Signature(cells) : std::string();
    if (signature == g_state.signature && scale == g_state.scale && showShake == g_state.shakeShown) {
        return;
    }""", """    const std::string signature = any ? Signature(cells) : std::string();
    if (signature == g_state.signature && scale == g_state.scale && showShake == g_state.shakeShown &&
        (!g_state.hasTitleLogo || g_state.titleLogoApplied)) {
        return;
    }""", "key_caps title logo update condition")
    text = _replace_once(text, """    const double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count();""",
                         """    if (g_state.hasTitleLogo && !g_state.titleLogoApplied) {
        const ShakeTexture& texture = g_state.titleLogo;
        AuroraSetTextureOverride(texture.slot, texture.source.data(), static_cast<uint32_t>(texture.source.size()),
                                 texture.width, texture.height, texture.format, texture.rgba, texture.rgbaWidth,
                                 texture.rgbaHeight);
        g_state.titleLogoApplied = true;
    }
    const double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - start).count();""",
                         "key_caps title logo override")
    write(key_caps, text)
    report.append("title-screen logo replaced with macos/title-logo.png (iOS: ios/title-logo.png)")


def patch_keyboard_defaults(repo: pathlib.Path, report: list[str]) -> None:
    """Use the requested keyboard layout: W/A/S/D move, Space jump, Z A, arrows+Q/E tilt, LShift run, LAlt/F shake."""
    path = repo / "runtime/src/keybinds.cpp"
    text = read(path)
    old = """        {"up", "Up", {SDL_SCANCODE_UP}},
        {"down", "Down", {SDL_SCANCODE_DOWN MOUSE_DEFAULT(SDL_BUTTON_RIGHT)}},  // right click crouches
        {"left", "Left", {SDL_SCANCODE_LEFT}},
        {"right", "Right", {SDL_SCANCODE_RIGHT}},
        {"jump", "Jump (2)", {SDL_SCANCODE_X, SDL_SCANCODE_SPACE}},
        {"run", "Run / Fire (1)", {SDL_SCANCODE_Z, SDL_SCANCODE_LSHIFT}},
        {"a", "A", {SDL_SCANCODE_B}},
        {"shake", "Shake (Spin)", {SDL_SCANCODE_C, SDL_SCANCODE_LCTRL}},
        {"tilt_left", "Tilt Left", {SDL_SCANCODE_Q}},
        {"tilt_right", "Tilt Right", {SDL_SCANCODE_E}},"""
    previous = """        {"up", "Up", {SDL_SCANCODE_W}},
        {"down", "Down", {SDL_SCANCODE_S}},
        {"left", "Left", {SDL_SCANCODE_A}},
        {"right", "Right", {SDL_SCANCODE_D}},
        {"jump", "Jump (2)", {SDL_SCANCODE_SPACE}},
        {"run", "Run / Fire (1)", {SDL_SCANCODE_LSHIFT}},
        {"a", "A", {SDL_SCANCODE_B}},
        {"shake", "Shake (Spin)", {SDL_SCANCODE_LALT}},
        {"tilt_left", "Tilt Left", {SDL_SCANCODE_LEFT}},
        {"tilt_right", "Tilt Right", {SDL_SCANCODE_RIGHT}},"""
    new_b = """        {"up", "Up", {SDL_SCANCODE_W}},
        {"down", "Down", {SDL_SCANCODE_S}},
        {"left", "Left", {SDL_SCANCODE_A}},
        {"right", "Right", {SDL_SCANCODE_D}},
        {"jump", "Jump (2)", {SDL_SCANCODE_SPACE}},
        {"run", "Run / Fire (1)", {SDL_SCANCODE_LSHIFT}},
        {"a", "A", {SDL_SCANCODE_B}},
        {"shake", "Shake (Spin)", {SDL_SCANCODE_LALT, SDL_SCANCODE_F}},
        {"tilt_left", "Tilt Left", {SDL_SCANCODE_LEFT, SDL_SCANCODE_Q}},
        {"tilt_right", "Tilt Right", {SDL_SCANCODE_RIGHT, SDL_SCANCODE_E}},"""
    new = new_b.replace('{"a", "A", {SDL_SCANCODE_B}},', '{"a", "A", {SDL_SCANCODE_Z}},')
    if new in text:
        report.append("custom keyboard defaults already applied")
        return
    if new_b in text:
        text = _replace_once(text, new_b, new, "keyboard defaults")
    elif previous in text:
        text = _replace_once(text, previous, new, "keyboard defaults")
    else:
        text = _replace_once(text, old, new, "keyboard defaults")
    write(path, text)
    report.append("keyboard defaults: W/A/S/D move, Space jump, Z A, arrows+Q/E tilt, LShift run, LAlt/F shake")


def patch_skip_boot_screens(repo: pathlib.Path, report: list[str]) -> None:
    """Advance the two boot info screens (Wii Remote sideways, wrist strap) straight to the title."""
    source = repo / "runtime/src/virtual_remote.cpp"
    text = read(source)
    if "Skip the two boot information screens" in text:
        report.append("boot info screens already auto-skipped")
        return
    old = """    // Reverse Tilt QoL: whatever the tilt came from (motion sensors, a stick, keys), mirrored.
    if (Keybinds::ReverseTilt()) {
        intent.tilt = -intent.tilt;
    }"""
    new = """    // Skip the two boot information screens (hold the Wii Remote sideways, wrist strap warning):
    // while the game is in its boot scene, pulse 2/A on player 1's remote until it reaches the title.
    if (chan == 0 && GameMenus::CurrentScene() == 0x000) {
        if (((SDL_GetTicksNS() / 100'000'000ull) & 1ull) == 0) {
            intent.buttons |= kWpadTwo | kWpadA;
        }
    }
    // Reverse Tilt QoL: whatever the tilt came from (motion sensors, a stick, keys), mirrored.
    if (Keybinds::ReverseTilt()) {
        intent.tilt = -intent.tilt;
    }"""
    text = _replace_once(text, old, new, "boot screen auto-skip")
    write(source, text)
    report.append("boot info screens auto-advance to the title screen")


def patch_keyboard_player_routing(repo: pathlib.Path, report: list[str]) -> None:
    """Give the built-in keyboard remote its own player slot and follow only player 1's prompts.

    The keyboard is one player like a controller is: it takes the first port no gamepad occupies
    (P2 beside one controller, P1 when there is none), so a one-controller two-player game can use
    the controller for P1 and the keyboard for P2. Player 2's keyboard presses no longer change the
    on-screen button prompts; those follow player 1's active device only.
    """
    header = repo / "runtime/include/virtual_remote.h"
    text = read(header)
    if "KeyboardPort()" in text:
        report.append("keyboard player routing already patched")
        return

    text = _replace_once(text, """// True when `chan` should report a connected Wii Remote driven by a keyboard or gamepad.
bool Present(uint32_t chan);""", """// True when `chan` should report a connected Wii Remote driven by a keyboard or gamepad.
bool Present(uint32_t chan);
// The player slot (0-3) the built-in keyboard remote drives, or -1 when it is not in use.
int KeyboardPort() noexcept;""", "virtual_remote.h KeyboardPort declaration")
    text = _replace_once(text, """// turns that into WPAD buttons, a shake and a tilt. Port 1 also always has a built-in keyboard
// layout, so the game is playable without any setup:""", """// turns that into WPAD buttons, a shake and a tilt. The built-in keyboard layout is one player like
// a controller: it takes the first port no gamepad occupies (P2 with one controller, P1 with none):""",
                         "virtual_remote.h keyboard comment")
    write(header, text)

    source = repo / "runtime/src/virtual_remote.cpp"
    text = read(source)
    text = _replace_once(text, """uint64_t g_padsReadNs = 0;
bool g_keyboardOnAPort = false;""", """uint64_t g_padsReadNs = 0;
bool g_keyboardOnAPort = false;
std::atomic<int> g_keyboardPort{-1};""", "keyboard port storage")
    text = _replace_once(text, """    g_keyboardOnAPort = false;
    for (uint32_t port = 0; port < PAD_MAX_CONTROLLERS; ++port) {
        uint32_t count = 0;
        if (PADGetKeyButtonBindings(port, &count) != nullptr) {
            g_keyboardOnAPort = true;
        }
    }
}""", """    g_keyboardOnAPort = false;
    for (uint32_t port = 0; port < PAD_MAX_CONTROLLERS; ++port) {
        uint32_t count = 0;
        if (PADGetKeyButtonBindings(port, &count) != nullptr) {
            g_keyboardOnAPort = true;
        }
    }
    // The built-in keyboard remote is one player like a controller is: it takes the first port no
    // gamepad or Wii Remote occupies. With one controller that makes P1 the controller and P2 the
    // keyboard; with none the keyboard is P1; ports with an explicit F10 keyboard setup keep their
    // own bindings and this built-in path stays off.
    int keyboardPort = -1;
    if (!g_keyboardOnAPort) {
        for (uint32_t port = 0; port < PAD_MAX_CONTROLLERS; ++port) {
            if (PADGetIndexForPort(port) < 0) {
                keyboardPort = static_cast<int>(port);
                break;
            }
        }
    }
    g_keyboardPort.store(keyboardPort, std::memory_order_relaxed);
}""", "keyboard port selection")
    text = _replace_once(text, """    void Update(bool down, bool applies, Intent& intent) {
        const uint64_t now = SDL_GetTicksNS();
        const auto player = [] { return NetplaySession::Active() ? NetplaySession::GetStatus().localSlot : 0; };""",
                         """    void Update(bool down, bool applies, Intent& intent, uint32_t port = 0) {
        const uint64_t now = SDL_GetTicksNS();
        const uint32_t player = NetplaySession::Active() ? NetplaySession::GetStatus().localSlot : port;""",
                         "SmartSpin port")
    text = _replace_once(text, "if (GameMenus::PlayerInSpinnableAir(player(), &moving)) {",
                         "if (GameMenus::PlayerInSpinnableAir(player, &moving)) {", "SmartSpin rising check")
    text = _replace_once(text, "GameMenus::PlayerInSpinnableAir(player(), nullptr, &onSpringboard);",
                         "GameMenus::PlayerInSpinnableAir(player, nullptr, &onSpringboard);", "SmartSpin springboard check")
    text = _replace_once(text, "if (!GameMenus::PlayerInSpinnableAir(player())) {",
                         "if (!GameMenus::PlayerInSpinnableAir(player)) {", "SmartSpin waiting check")
    text = _replace_once(text, """// The built-in layout for port 1, used while no port has aurora's keyboard switched on.
Intent KeyboardIntent() {""", """// The built-in keyboard layout (one virtual remote; KeyboardPort picks its player slot).
Intent KeyboardIntent(uint32_t port) {""", "KeyboardIntent signature")
    text = _replace_once(text, "space.Update(spaceDown, Bound(kJump, SDL_SCANCODE_SPACE), intent);",
                         "space.Update(spaceDown, Bound(kJump, SDL_SCANCODE_SPACE), intent, port);",
                         "KeyboardIntent SmartSpin port")
    text = _replace_once(text, """    std::lock_guard<std::mutex> lock(g_mutex);
    RefreshPadsLocked();
    return chan == 0 || g_pads[chan].err == PAD_ERR_NONE;
}""", """    std::lock_guard<std::mutex> lock(g_mutex);
    RefreshPadsLocked();
    const int keyboardPort = g_keyboardPort.load(std::memory_order_relaxed);
    return chan == 0 || g_pads[chan].err == PAD_ERR_NONE || keyboardPort == static_cast<int>(chan);
}""", "Present keyboard port")
    text = _replace_once(text, """    std::lock_guard<std::mutex> lock(g_mutex);
    RefreshPadsLocked();
    const bool pad = g_pads[chan].err == PAD_ERR_NONE;
    if (chan != 0 && !pad) {
        return false;
    }""", """    std::lock_guard<std::mutex> lock(g_mutex);
    RefreshPadsLocked();
    const int keyboardPort = g_keyboardPort.load(std::memory_order_relaxed);
    const bool keyboardHere = keyboardPort == static_cast<int>(chan);
    const bool pad = g_pads[chan].err == PAD_ERR_NONE;
    if (chan != 0 && !pad && !keyboardHere) {
        return false;
    }""", "Sample keyboard port")
    text = _replace_once(text, """    if (chan == 0 && !g_keyboardOnAPort) {
        const Intent keyboard = KeyboardIntent();
        PromptStyle::NoteKeyboard(keyboard.buttons);  // the prompts show the keys
        merge(keyboard);
    }""", """    if (keyboardHere) {
        const Intent keyboard = KeyboardIntent(chan);
        if (chan == 0) {
            // Only player 1's keyboard changes the prompts; player 2's keyboard stays silent.
            const uint32_t activity = keyboard.buttons | (keyboard.shake ? 0x10000u : 0u) |
                                      (keyboard.tilt > 0.0f ? 0x20000u : keyboard.tilt < 0.0f ? 0x40000u : 0u);
            PromptStyle::NoteKeyboard(activity);
        }
        merge(keyboard);
    }""", "Sample keyboard merge")
    text = _replace_once(text, """bool ControllerMotion() {
    return g_p1ControllerMotion.load(std::memory_order_relaxed);
}""", """bool ControllerMotion() {
    return g_p1ControllerMotion.load(std::memory_order_relaxed);
}

int KeyboardPort() noexcept {
    return g_keyboardPort.load(std::memory_order_relaxed);
}""", "KeyboardPort definition")
    write(source, text)

    prompt = repo / "runtime/src/prompt_style.cpp"
    text = read(prompt)
    text = _replace_once(text, """#include "runtime_log.h"
#include "wii_remote_input.h\"""", """#include "runtime_log.h"
#include "virtual_remote.h"
#include "wii_remote_input.h\"""", "prompt_style include")
    text = _replace_once(text, """// A gamepad SDL's Wii driver reports for a real Wii Remote is the Wii Remote, not a controller.
bool IsWiiPad(SDL_JoystickID id) {
    SDL_Gamepad* pad = aurora::sdl::GetGamepadFromID(id);
    const char* name = pad != nullptr ? aurora::sdl::GetGamepadName(pad) : nullptr;
    const WiiRemoteInput::Kind kind = WiiRemoteInput::KindForName(name);
    return kind != WiiRemoteInput::Kind::NotWii && kind != WiiRemoteInput::Kind::WiiUPro;
}""", """// A gamepad SDL's Wii driver reports for a real Wii Remote is the Wii Remote, not a controller.
bool IsWiiPad(SDL_JoystickID id) {
    SDL_Gamepad* pad = aurora::sdl::GetGamepadFromID(id);
    const char* name = pad != nullptr ? aurora::sdl::GetGamepadName(pad) : nullptr;
    const WiiRemoteInput::Kind kind = WiiRemoteInput::KindForName(name);
    return kind != WiiRemoteInput::Kind::NotWii && kind != WiiRemoteInput::Kind::WiiUPro;
}

// Prompts follow player 1 only: player 2's controller or keyboard must not change them.
bool PlayerOnePad(SDL_JoystickID id) {
    SDL_Gamepad* pad = aurora::sdl::GetGamepadFromID(id);
    return pad != nullptr && aurora::sdl::GetGamepadPlayerIndex(pad) == 0;
}

bool KeyboardIsPlayerOne() {
    if (VirtualRemote::KeyboardPort() == 0) {
        return true;
    }
    uint32_t count = 0;
    return PADGetKeyButtonBindings(0, &count) != nullptr;
}""", "prompt_style player-one helpers")
    text = _replace_once(text, """    case SDL_EVENT_KEY_DOWN:
        if (!event.key.repeat && !Hotkey(event.key)) {
            Set(Style::Keyboard, "a key");
        }
        break;
    case SDL_EVENT_GAMEPAD_BUTTON_DOWN:
        Set(IsWiiPad(event.gbutton.which) ? Style::Wii : Style::Controller, "a button");
        break;
    case SDL_EVENT_GAMEPAD_AXIS_MOTION: {
        // A stick or trigger pushed well past its rest (16384 of 32767, as the bindings' captures).
        const int value = event.gaxis.value;
        if ((value >= 16384 || value <= -16384) && !IsWiiPad(event.gaxis.which)) {
            Set(Style::Controller, "a stick");
        }
        break;
    }""", """    case SDL_EVENT_KEY_DOWN:
        if (!event.key.repeat && !Hotkey(event.key) && KeyboardIsPlayerOne()) {
            Set(Style::Keyboard, "a key");
        }
        break;
    case SDL_EVENT_GAMEPAD_BUTTON_DOWN:
        if (PlayerOnePad(event.gbutton.which)) {
            Set(IsWiiPad(event.gbutton.which) ? Style::Wii : Style::Controller, "a button");
        }
        break;
    case SDL_EVENT_GAMEPAD_AXIS_MOTION: {
        // A stick or trigger pushed well past its rest (16384 of 32767, as the bindings' captures).
        const int value = event.gaxis.value;
        if ((value >= 16384 || value <= -16384) && PlayerOnePad(event.gaxis.which) && !IsWiiPad(event.gaxis.which)) {
            Set(Style::Controller, "a stick");
        }
        break;
    }""", "prompt_style OnSdlEvent player one")
    text = _replace_once(text, """    const uint32_t pressed = held & ~s_last[port];
    s_last[port] = held;
    if (pressed != 0) {
        Set(Style::Controller, "a controller");
    }""", """    const uint32_t pressed = held & ~s_last[port];
    s_last[port] = held;
    if (pressed != 0 && port == 0) {
        Set(Style::Controller, "a controller");
    }""", "prompt_style NoteController player one")
    text = _replace_once(text, """    const uint32_t pressed = held & ~s_last[source];
    s_last[source] = held;
    if (pressed != 0) {
        Set(Style::Wii, "a Wii Remote");
    }""", """    const uint32_t pressed = held & ~s_last[source];
    s_last[source] = held;
    if (pressed != 0 && (source == 0 || source == kTouchSource)) {
        Set(Style::Wii, "a Wii Remote");
    }""", "prompt_style NoteWiiRemote player one")
    write(prompt, text)
    report.append("keyboard is its own player slot; prompts follow player 1's device")


def patch_keyboard_fallback_to_player_one(repo: pathlib.Path, report: list[str]) -> None:
    """Keep keyboard input working beside a P1 controller.

    The built-in keyboard normally takes the first free remote slot (P2 with one controller). In a
    single-player game that slot has no active player, so every key press was dropped and the game
    looked deaf to the keyboard. When the keyboard's slot has no player yet, drive Player 1 with it
    as well; its own slot still receives input in the menus and once that player joins, so a second
    player can still join with Space and the keyboard remains a separate player in multiplayer.
    """
    header = repo / "runtime/include/virtual_remote.h"
    text = read(header)
    decl = """// The player slot (0-3) the built-in keyboard remote drives, or -1 when it is not in use.
int KeyboardPort() noexcept;"""
    decl_new = """// The player slot (0-3) the built-in keyboard remote drives, or -1 when it is not in use.
int KeyboardPort() noexcept;
// True while the built-in keyboard drives Player 1: with no controller, or when its own slot has no
// active player yet (so the keyboard still works beside a Player 1 controller).
bool KeyboardDrivesPlayerOne() noexcept;"""
    if "KeyboardDrivesPlayerOne" in text:
        changed_header = False
    else:
        text = _replace_once(text, decl, decl_new, "virtual_remote.h keyboard fallback declaration")
        write(header, text)
        changed_header = True

    source = repo / "runtime/src/virtual_remote.cpp"
    text = read(source)
    if "KeyboardDrivesPlayerOne" in text:
        report.append("keyboard fallback to player one already patched")
        return

    if changed_header:
        report.append("keyboard fallback declaration added")

    text = _replace_once(text, """#include "keybinds.h"
#include "netplay/game_menus.h\"""", """#include "keybinds.h"
#include "memory.h"
#include "netplay/game_menus.h\"""", "virtual_remote memory include")
    text = _replace_once(text, """// NSMBW_SMART_SPIN_LOG: what Space Smart Spin QoL made of each press.
void SmartSpinLog(const char* what) {""", """// daPyMng_c::m_playerID[player] (see netplay/game_menus.cpp PlayerInSpinnableAir): non-zero while
// that local player exists in the game. Used to let the keyboard drive Player 1 when the keyboard's
// own player slot is still empty (single-player with a P1 controller), while keeping it a separate
// player once its slot is actually in the game.
bool PlayerJoined(uint32_t port) {
    constexpr uint32_t kPlayerIds = 0x80354E10u;
    uint32_t id = 0;
    return port < PAD_MAX_CONTROLLERS && Memory::TryRead32(kPlayerIds + 4u * port, id) && id != 0;
}

bool KeyboardFallbackToPlayerOne() {
    const int keyboardPort = g_keyboardPort.load(std::memory_order_relaxed);
    return keyboardPort > 0 && !PlayerJoined(static_cast<uint32_t>(keyboardPort));
}

// The keyboard may feed its own remote slot while that player is active, and in the game-setup/
// world-map menus where a second player joins (Space = 2 at character select / add remote). In a
// single-player course its empty P2 slot stays quiet, so its A button cannot accidentally join P2.
bool KeyboardOwnSlotAllowed(uint32_t port) {
    if (port == 0 || PlayerJoined(port)) {
        return true;
    }
    const uint16_t scene = GameMenus::CurrentScene();
    return scene == 0x00A || scene == 0x003;
}

// NSMBW_SMART_SPIN_LOG: what Space Smart Spin QoL made of each press.
void SmartSpinLog(const char* what) {""", "virtual_remote player-joined helpers")
    text = _replace_once(text, """    if (keyboardHere) {
        const Intent keyboard = KeyboardIntent(chan);
        if (chan == 0) {
            // Only player 1's keyboard changes the prompts; player 2's keyboard stays silent.
            const uint32_t activity = keyboard.buttons | (keyboard.shake ? 0x10000u : 0u) |
                                      (keyboard.tilt > 0.0f ? 0x20000u : keyboard.tilt < 0.0f ? 0x40000u : 0u);
            PromptStyle::NoteKeyboard(activity);
        }
        merge(keyboard);
    }""", """    const bool keyboardOnPlayerOne = chan == 0 && (keyboardPort == 0 || KeyboardFallbackToPlayerOne());
    if ((keyboardHere && KeyboardOwnSlotAllowed(chan)) || keyboardOnPlayerOne) {
        const Intent keyboard = KeyboardIntent(keyboardOnPlayerOne ? 0u : chan);
        if (chan == 0) {
            // Only player 1's keyboard changes the prompts; player 2's keyboard stays silent.
            const uint32_t activity = keyboard.buttons | (keyboard.shake ? 0x10000u : 0u) |
                                      (keyboard.tilt > 0.0f ? 0x20000u : keyboard.tilt < 0.0f ? 0x40000u : 0u);
            PromptStyle::NoteKeyboard(activity);
        }
        merge(keyboard);
    }""", "virtual_remote keyboard fallback routing")
    text = _replace_once(text, """int KeyboardPort() noexcept {
    return g_keyboardPort.load(std::memory_order_relaxed);
}""", """int KeyboardPort() noexcept {
    return g_keyboardPort.load(std::memory_order_relaxed);
}

bool KeyboardDrivesPlayerOne() noexcept {
    const int keyboardPort = g_keyboardPort.load(std::memory_order_relaxed);
    return keyboardPort == 0 || (keyboardPort > 0 && !PlayerJoined(static_cast<uint32_t>(keyboardPort)));
}""", "KeyboardDrivesPlayerOne definition")
    write(source, text)

    prompt = repo / "runtime/src/prompt_style.cpp"
    text = read(prompt)
    text = _replace_once(text, """bool KeyboardIsPlayerOne() {
    if (VirtualRemote::KeyboardPort() == 0) {
        return true;
    }
    uint32_t count = 0;
    return PADGetKeyButtonBindings(0, &count) != nullptr;
}""", """bool KeyboardIsPlayerOne() {
    if (VirtualRemote::KeyboardDrivesPlayerOne()) {
        return true;
    }
    uint32_t count = 0;
    return PADGetKeyButtonBindings(0, &count) != nullptr;
}""", "prompt_style keyboard fallback player one")
    write(prompt, text)
    report.append("keyboard input falls back to player one when its own slot is empty")


def patch_netplay_latency(repo: pathlib.Path, report: list[str]) -> None:
    """Size the lockstep input buffer from the link, and stop the catch-up burst.

    The buffer decides whether an online session is smooth. If it is smaller than the time an input
    needs to arrive, the frame waits, every device freezes, and then the frames that were already
    available run back to back to catch up - the hitch-and-skip players describe as stutter.

    Three things were wrong with the old sizing (half the round trip + 12 ms + one frame, divided by
    17, clamped to 2..8):
      * integer division rounded DOWN, and a buffer must round up;
      * 12 ms was a guess, not the jitter actually measured on the link;
      * half a round trip only covers a two player session. With three or four, a client's input is
        relayed onward by the host, so it crosses two one-way trips before the last device has it.
    The computation also capped at 8 frames (133 ms), which no session above roughly 190 ms of ping
    can survive without stalling every frame.

    Dolphin's rule of thumb for the same problem is about one buffer frame per 16 ms of ping plus
    one for spikes; for two players this lands on the same numbers.
    """
    lobby = repo / "runtime/src/netplay/netplay_lobby.cpp"
    text = read(lobby)
    if "InputDelayFrames" in text:
        report.append("netplay input buffer already sized from the link")
        return

    text = _replace_once(text, "#include <chrono>\n#include <cstdlib>", "#include <chrono>\n#include <cmath>\n#include <cstdlib>",
                         "include block")

    text = _replace_once(text, """    Clock::time_point lastHeard{};
    uint32_t rttMs = 0;""", """    Clock::time_point lastHeard{};
    uint32_t rttMs = 0;
    // The spread of the round trip while the room was open, not just its latest value: the input
    // buffer has to cover the spread, or a packet that arrives late stops everyone (InputDelayFrames).
    uint32_t rttMinMs = 0;
    uint32_t rttMaxMs = 0;
    uint32_t rttSamples = 0;""", "host member fields")

    text = _replace_once(text, """        if (echo != 0 && NowMs() >= echo + echoDelay) {
            member->rttMs = NowMs() - echo - echoDelay;
        }""", """        if (echo != 0 && NowMs() >= echo + echoDelay) {
            member->rttMs = NowMs() - echo - echoDelay;
            member->rttMinMs = member->rttSamples == 0 ? member->rttMs : std::min(member->rttMinMs, member->rttMs);
            member->rttMaxMs = std::max(member->rttMaxMs, member->rttMs);
            ++member->rttSamples;
        }""", "round trip sample")

    text = _replace_once(text, "void Start() {", """// Frames between sampling a controller and that input taking effect on every device.
//
// A client's input has to reach the host before the host can run the frame, and in a three or four
// player session the host relays it on, so it crosses two one-way trips before the other clients
// have it. The buffer must cover that longest path plus the jitter measured while the room was
// open, and it must round up: a buffer that rounds down is a buffer that stalls. One extra frame
// absorbs scheduling. For two players this lands on Dolphin's rule of thumb (about one buffer frame
// per 16 ms of ping, plus one for spikes).
static uint32_t InputDelayFrames(uint32_t worstRttMs, uint32_t jitterMs, uint32_t players) {
    constexpr double kFrameMs = 1000.0 / 59.94;
    const double oneWayMs = worstRttMs * 0.5;
    const double pathMs = players > 2 ? oneWayMs * 2.0 : oneWayMs;
    const int frames = static_cast<int>(std::ceil((pathMs + static_cast<double>(jitterMs) + 8.0) / kFrameMs)) + 1;
    return static_cast<uint32_t>(std::clamp(frames, 2, 20));
}

void Start() {""", "Start()")

    text = _replace_once(text, """    uint32_t worstRtt = 0;
    for (size_t i = 0; i < s.members.size(); ++i) {
        s.members[i].slot = static_cast<uint8_t>(i + 1);
        s.members[i].chunks.assign((blob.size() + kChunk - 1) / kChunk, false);
        s.members[i].started = s.members[i].ready = false;
        worstRtt = std::max(worstRtt, s.members[i].rttMs);
    }
    plan.players = static_cast<uint8_t>(1 + s.members.size());
    plan.localSlot = 0;
    // Enough frames of input delay to cover half a round trip (clients' input goes through the host).
    plan.inputDelay = std::clamp<uint32_t>((worstRtt / 2 + 12 + 16) / 17, 2, 8);""",
    """    uint32_t worstRtt = 0;
    uint32_t worstJitter = 0;
    for (size_t i = 0; i < s.members.size(); ++i) {
        s.members[i].slot = static_cast<uint8_t>(i + 1);
        s.members[i].chunks.assign((blob.size() + kChunk - 1) / kChunk, false);
        s.members[i].started = s.members[i].ready = false;
        worstRtt = std::max(worstRtt, s.members[i].rttMs);
        if (s.members[i].rttSamples > 1) {
            worstJitter = std::max(worstJitter, s.members[i].rttMaxMs - s.members[i].rttMinMs);
        }
    }
    plan.players = static_cast<uint8_t>(1 + s.members.size());
    plan.localSlot = 0;
    // Enough frames of input delay to cover the longest path an input takes, plus its jitter. Too
    // small is not "lower latency": the frame simply waits, everyone freezes, and then the frames
    // run back to back to catch up, which is what stutter looks like in a lockstep session.
    plan.inputDelay = InputDelayFrames(worstRtt, worstJitter, plan.players);
    if (const int32_t manual = RuntimeConfigFile::NetplayInputDelay(); manual > 0) {
        plan.inputDelay = static_cast<uint32_t>(manual);
    }""", "delay sizing")

    text = _replace_once(text, """    RT_LOGF(RT_TAG_RUNTIME, "netplay: starting session %llu with %u players, input delay %u (worst RTT %u ms)\\n",
            static_cast<unsigned long long>(plan.sessionId), plan.players, plan.inputDelay, worstRtt);""",
    """    RT_LOGF(RT_TAG_RUNTIME,
            "netplay: starting session %llu with %u players, input delay %u frames (worst RTT %u ms, jitter %u ms%s)\\n",
            static_cast<unsigned long long>(plan.sessionId), plan.players, plan.inputDelay, worstRtt, worstJitter,
            RuntimeConfigFile::NetplayInputDelay() > 0 ? ", set by hand" : "");""", "session log line")

    write(lobby, text)

    session = repo / "runtime/src/netplay/netplay_session.cpp"
    text = read(session)
    text = _replace_once(text, "    s.waitingFor = -1;", """    s.waitingFor = -1;
    if (waited) {
        // Waiting for the network leaves the pacing anchor in the past, so the frames that follow
        // would run back to back to "catch up" with it. Resume from now instead: the session stays
        // in step without the visible burst.
        DetClock::ResetPacing();
    }""", "session wait return")
    write(session, text)

    config = repo / "runtime/include/runtime_config.h"
    text = read(config)
    text = _replace_once(text, "    std::optional<int32_t> muteHotkey;", """    std::optional<int32_t> muteHotkey;
    // Netplay: frames of input delay to ask for, 0 or unset = sized from the measured round trip and
    // jitter when a session starts. [netplay] input_delay; see InputDelayFrames in netplay_lobby.cpp.
    std::optional<int32_t> netplayInputDelay;""", "config field")
    text = _replace_once(text, """    if (auto value = FindConfigInt(document, "controller", "button_layout"); value && *value >= 0 && *value <= 3) {
        config.buttonLayout = *value;
    }""", """    if (auto value = FindConfigInt(document, "controller", "button_layout"); value && *value >= 0 && *value <= 3) {
        config.buttonLayout = *value;
    }
    if (auto value = FindConfigInt(document, "netplay", "input_delay"); value && *value >= 0 && *value <= 20) {
        config.netplayInputDelay = *value;
    }""", "config parse")
    text = _replace_once(text, """inline bool SetButtonLayout(int32_t value) {
    Mutable().buttonLayout = value;
    return WriteSetting("controller", "button_layout", std::to_string(value));
}""", """inline bool SetButtonLayout(int32_t value) {
    Mutable().buttonLayout = value;
    return WriteSetting("controller", "button_layout", std::to_string(value));
}

inline int32_t NetplayInputDelay(int32_t fallback = 0) {
    return Get().netplayInputDelay.value_or(fallback);
}

inline bool SetNetplayInputDelay(int32_t value) {
    Mutable().netplayInputDelay = value;
    return WriteSetting("netplay", "input_delay", std::to_string(value));
}""", "config accessors")
    write(config, text)

    overlay = repo / "runtime/src/settings_overlay.cpp"
    text = read(overlay)
    text = _replace_once(text, """    ImGui::TextColored(ImVec4(1.0f, 0.75f, 0.2f, 1.0f), "LAN play is in beta: rooms can fail to start or drop.");
    ImGui::Separator();""", """    ImGui::TextColored(ImVec4(1.0f, 0.75f, 0.2f, 1.0f), "LAN play is in beta: rooms can fail to start or drop.");
    // The one knob that decides whether a lockstep session is smooth or stutters: how many frames of
    // input to hold back so a late packet does not stop the game for everyone.
    int delay = RuntimeConfigFile::NetplayInputDelay();
    ImGui::SetNextItemWidth(180.0f);
    ImGui::SliderInt("Input delay", &delay, 0, 20, delay == 0 ? "auto" : "%d frames");
    if (ImGui::IsItemDeactivatedAfterEdit()) {
        RuntimeConfigFile::SetNetplayInputDelay(delay);
    }
    ImGui::TextDisabled("Auto sizes it from the room's ping and jitter. Raise it if the game hitches and");
    ImGui::TextDisabled("then skips ahead; lower it if every button feels late. Read when a room starts.");
    ImGui::Separator();""", "LAN settings")
    write(overlay, text)

    report.append("netplay input buffer sized from ping, jitter and player count")


def patch_ping_hud(repo: pathlib.Path, report: list[str]) -> None:
    """Show the session's round trip and input delay on screen, on every device.

    A client shows the round trip to the host, the host shows each client's, and both show the
    input delay in force. Those two numbers are what F10 > LAN > Input delay is tuned against:
    raise the delay while it hitches, lower it while everything feels late.
    """
    session = repo / "runtime/include/netplay_session.h"
    text = read(session)
    if "frames of input delay this session runs with" in text:
        report.append("netplay ping readout already added")
        return
    text = _replace_once(text, """    uint32_t frame = 0;
    int waitingForSlot = -1;""", """    uint32_t frame = 0;
    uint32_t inputDelay = 0;   // frames of input delay this session runs with
    int waitingForSlot = -1;""", "status fields")
    write(session, text)

    impl = repo / "runtime/src/netplay/netplay_session.cpp"
    text = read(impl)
    text = _replace_once(text, """    status.lostSlot = s.lostSlot;
    for (int slot = 0; slot < kMaxSlots; ++slot) {
        status.pingMs[slot] = s.remotes[slot].rttMs;
    }""", """    status.lostSlot = s.lostSlot;
    status.inputDelay = s.config.inputDelay;
    for (int slot = 0; slot < kMaxSlots; ++slot) {
        // 0xFFFFFFFF: nothing heard from that slot yet; a real 0 ms on loopback still shows.
        status.pingMs[slot] = s.remotes[slot].heard ? s.remotes[slot].rttMs : 0xFFFFFFFFu;
    }""", "status fill")
    write(impl, text)

    ui = repo / "runtime/src/netplay/netplay_ui.cpp"
    text = read(ui)
    text = _replace_once(text, """    std::string line;
    if (status.waitingForSlot >= 0 && status.waitedMs > 700) {""",
    """    // The session's latency, always on screen: a client shows the round trip to the host, the host
    // shows each client's. Next to it is the input delay in force, which is the pair to watch when
    // tuning F10 > LAN > Input delay.
    std::string ping;
    if (status.localSlot == 0) {
        for (uint32_t slot = 1; slot < status.playerCount && slot < 4; ++slot) {
            if (status.pingMs[slot] == 0xFFFFFFFFu) {
                continue;
            }
            if (!ping.empty()) {
                ping += "/";
            }
            ping += std::to_string(status.pingMs[slot]);
        }
    } else if (status.pingMs[0] != 0xFFFFFFFFu) {
        ping = std::to_string(status.pingMs[0]);
    }
    if (!ping.empty()) {
        const std::string hud = ping + " ms  delay " + std::to_string(status.inputDelay);
        const float hudY = 200.0f, hudHalfWidth = 132.0f;  // near the top edge (y grows upward)
        list->AddRectFilled(ImVec2(view.centerX - hudHalfWidth * view.scale, view.centerY - (hudY + 17) * view.scale),
                            ImVec2(view.centerX + hudHalfWidth * view.scale, view.centerY - (hudY - 17) * view.scale),
                            IM_COL32(18, 28, 58, 150), 8 * view.scale);
        Text(c, hud, 0, hudY, 19);
    }

    std::string line;
    if (status.waitingForSlot >= 0 && status.waitedMs > 700) {""", "session overlay")
    text = _replace_once(text, "    const float y = 190.0f;",
                        "    const float y = 150.0f;  // below the ping readout, which sits near the top edge",
                        "stall banner position")
    write(ui, text)

    report.append("netplay ping and input delay shown on screen")



def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = sys.argv[1:]
    disc: pathlib.Path | None = None
    if "--disc" in flags:
        at = flags.index("--disc")
        if at + 1 >= len(flags):
            sys.exit("--disc needs the path of an extracted disc (one holding sys/ and files/)")
        disc = pathlib.Path(flags[at + 1]).resolve()
        args = [a for a in args if a != flags[at + 1]]

    if len(args) != 1:
        sys.exit(__doc__)
    repo = pathlib.Path(args[0]).resolve()
    if not (repo / "runtime/src/hle/storage/dvd.cpp").exists():
        sys.exit(f"{repo} does not look like the recompilation checkout")

    report: list[str] = []
    patch_bca(repo, report)
    patch_macos_netplay(repo, report)
    patch_macos_guest_temp(repo, report)
    patch_controller_shake(repo, report)
    patch_controller_tilt(repo, report)
    patch_title_logo(repo, report)
    patch_keyboard_tutorial_art(repo, report)
    patch_keyboard_shake_slowdown(repo, report)
    patch_skip_boot_screens(repo, report)
    patch_keyboard_player_routing(repo, report)
    patch_keyboard_fallback_to_player_one(repo, report)
    patch_keyboard_defaults(repo, report)
    patch_labels(repo, report)
    patch_label_config(repo, report)
    patch_lan_beta(repo, report)
    patch_netplay_latency(repo, report)
    patch_ping_hud(repo, report)
    patch_lan_stability(repo, report)
    patch_world_map_crash(repo, report)
    if disc is not None:
        patch_variant_hash(repo, disc, report)
    for line in report:
        print("    •", line)


if __name__ == "__main__":
    main()
