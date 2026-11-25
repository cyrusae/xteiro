"""Idempotent patches that let CrossNext's desktop simulator build on a 64-bit
host and drive touch selection from scripts. Safe to run repeatedly.

usage: python tools/sim/patch_sim.py <crossnext checkout>
"""

import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
sim = root / ".pio/libdeps/simulator_x4_pro/simulator/src"
changed = []


def edit(path: Path, fn):
    s = path.read_text()
    t = fn(s)
    if t != s:
        path.write_text(t)
        changed.append(str(path.relative_to(root)))


# 1. Activity workspace static_asserts assume 32-bit pointers.
for rel in ("src/apps_local/carnivoro/CarnivoroActivity.cpp", "src/apps_local/words/WordsActivity.cpp"):
    edit(root / rel, lambda s: re.sub(r"static_assert\(sizeof\((\w+Activity)\) <= (\d+) \* 1024",
                                      r"static_assert(sizeof(\1) <= 4 * \2 * 1024", s))

if not sim.exists():
    sys.exit(f"simulator library not fetched yet: {sim} (run `pio pkg install -e simulator_x4_pro` first)")

# 2. Simulator HAL lacks HalMemory::reallocatePsram.
edit(sim / "HalMemory.h", lambda s: s if "reallocatePsram" in s else s.replace(
    "  static PsramBuffer allocatePsram(size_t bytes);\n",
    "  static PsramBuffer allocatePsram(size_t bytes);\n  static void *reallocatePsram(void *buffer, size_t bytes);\n"))
edit(sim / "HalMemory.cpp", lambda s: s if "reallocatePsram" in s else s + (
    "\nvoid *HalMemory::reallocatePsram(void *buffer, const size_t bytes) {\n"
    "  return heap_caps_realloc(buffer, bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);\n}\n"))

# 3. Firmware calls these on HalGPIO; the simulator has no such hardware.
def gpio_h(s):
    for decl in ("bool wasCapacitivePagePressed() const { return false; }",
                 "bool isCapacitivePagePressed(uint8_t) const { return false; }",
                 "bool getFactoryMac(char (&)[18]) const { return false; }"):
        name = decl.split("(")[0].split()[-1]
        if name not in s:
            s = s.replace("  bool hasTouch() const;\n", f"  bool hasTouch() const;\n  {decl}\n")
    return s
edit(sim / "HalGPIO.h", gpio_h)

# 4. Scripted SWIPE only sent down/up, so selection handles couldn't be dragged:
#    add a TouchMove action and interpolate moves every 40 ms.
def gpio_cpp(s):
    if "SyntheticAction::TouchMove" in s:  # (upstream has an unrelated updateTouchMovement)
        return s
    s = s.replace("  TouchDown,\n", "  TouchDown,\n  TouchMove,\n", 1)
    s = s.replace(
        "              {atMs, SyntheticAction::TouchDown, -1, x1, y1});\n",
        "              {atMs, SyntheticAction::TouchDown, -1, x1, y1});\n"
        "          if (swipe && duration > 100) {\n"
        "            // xteiro patch: interpolate moves so drags (selection handles) work\n"
        "            const int steps = static_cast<int>(duration / 40);\n"
        "            for (int k = 1; k < steps; ++k) {\n"
        "              const float t = static_cast<float>(k) / steps;\n"
        "              syntheticEvents.push_back({atMs + duration * k / steps, SyntheticAction::TouchMove, -1,\n"
        "                                         x1 + (x2 - x1) * t, y1 + (y2 - y1) * t});\n"
        "            }\n"
        "          }\n", 1)
    s = s.replace(
        "    case SyntheticAction::TouchUp:\n",
        "    case SyntheticAction::TouchMove:\n      moveTouch(event.logicalNx, event.logicalNy);\n      break;\n"
        "    case SyntheticAction::TouchUp:\n", 1)
    assert s.count("SyntheticAction::TouchMove") == 2, "HalGPIO.cpp layout changed; update tools/sim/patch_sim.py"
    return s
edit(sim / "HalGPIO.cpp", gpio_cpp)

print("patched:", ", ".join(changed) if changed else "nothing (already applied)")
