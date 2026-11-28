# CrossNext simulator patches: candidates for upstream

**Status:** not yet investigated upstream. This note is meant to be readable without any other context.

## Background

[xteiro](../README.md) tests its EPUB → highlight → Zotero round trip against the real reader firmware, **CrossNext** (`https://github.com/manuelx900/CrossNext`, branch `xteink`), using its **desktop simulator**. That simulator is a PlatformIO environment (`simulator_x4_pro`, defined in `platformio.sim.ini`) that compiles the firmware for the host machine. It links against a hardware-abstraction library fetched as a dependency:

```
simulator=https://github.com/crosspoint-reader/crosspoint-simulator#20e738038605ff4ead6c9fcfe932443d1e143691
```

That library is unpacked to `.pio/libdeps/simulator_x4_pro/simulator/`.

Building CrossNext at commit `cff0f52` with that pinned simulator, on macOS arm64 (and presumably any 64-bit host), needed four local patches. They live in `tools/sim/patch_sim.py`, which is idempotent and is run by `tools/sim/build_sim.sh`. None of them is specific to xteiro.

## The patches

### 1. Activity-size `static_assert`s fail on 64-bit hosts. Repo: CrossNext

Files:
- `src/apps_local/carnivoro/CarnivoroActivity.cpp`
- `src/apps_local/words/WordsActivity.cpp`

```cpp
static_assert(sizeof(CarnivoroActivity) <= 16 * 1024, "Carnivoro keeps a fixed activity workspace");
static_assert(sizeof(WordsActivity) <= 32 * 1024, "Keep the vocabulary workspace within its 32 KiB activity budget");
```

- **Problem:** these budgets are sized for the ESP32 (32-bit pointers). On a 64-bit host the classes are larger, so the asserts fire and the simulator doesn't compile.
- **Local fix:** multiply each limit by 4.
- **Better upstream fix:** keep the device budget exact and skip or scale the check only for host builds, e.g. guard it with the simulator's build define, or scale it by `sizeof(void*) / 4`.
- **Who it affects:** probably anyone building the simulator on a 64-bit machine, which is nearly everyone.

### 2. `HalMemory::reallocatePsram` missing from the simulator HAL. Repo: crosspoint-simulator, or CrossNext's pin

The firmware calls `HalMemory::reallocatePsram(void*, size_t)`, but the pinned simulator's `src/HalMemory.{h,cpp}` doesn't declare it, so linking fails. Local fix:

```cpp
// HalMemory.h
static void *reallocatePsram(void *buffer, size_t bytes);
// HalMemory.cpp
void *HalMemory::reallocatePsram(void *buffer, const size_t bytes) {
  return heap_caps_realloc(buffer, bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
}
```

### 3. `HalGPIO` methods missing from the simulator HAL. Repo: crosspoint-simulator, or CrossNext's pin

The firmware calls these, and the simulator's `src/HalGPIO.h` doesn't have them. Local fix, as stubs reporting "no such hardware":

```cpp
bool wasCapacitivePagePressed() const { return false; }
bool isCapacitivePagePressed(uint8_t) const { return false; }
bool getFactoryMac(char (&)[18]) const { return false; }
```

**Open question for #2 and #3:** is this a bug, or is CrossNext's pin simply behind? Check whether a newer `crosspoint-simulator` commit already provides these. If one does, the upstream change is just bumping the pin in CrossNext's `platformio.sim.ini`. If not, PR the additions to the simulator.

### 4. Scripted swipes can't drag. Repo: crosspoint-simulator

The simulator accepts an input script through the environment variable `CROSSPOINT_SIM_INPUT_SCRIPT`, for example `12500:TAP:28,64,900;14000:SWIPE:57,96,440,102,1200`.

- **Problem:** in `src/HalGPIO.cpp`, `SWIPE` queues only a `TouchDown` at the start point and a `TouchUp` at the end point. Gestures that need movement in between never see any, so a scripted test can't drag a text-selection handle.
- **Local fix:**
  - add a `SyntheticAction::TouchMove` enum value;
  - for swipes longer than 100 ms, queue interpolated `TouchMove` events every 40 ms between the start and end points;
  - handle `TouchMove` in `processSyntheticEvents()` by calling the existing `moveTouch(x, y)`.

  About 15 lines in all. The exact diff is in `tools/sim/patch_sim.py`, function `gpio_cpp`.
- **Value upstream:** a feature rather than a build fix. It makes selection, highlighting and any drag-based UI testable headlessly. A plain-swipe test, where only the endpoints matter, behaves the same as before.

## How to investigate (suggested steps)

1. Build a clean simulator **without** our patches and confirm each failure still occurs:
   - `git clone --branch xteink https://github.com/manuelx900/CrossNext.git`
   - `uvx --from platformio pio run -e simulator_x4_pro`
2. Check whether CrossNext's current `xteink` HEAD (newer than `cff0f52`) still fails the same way.
3. In `crosspoint-reader/crosspoint-simulator`, look at commits after `20e7380` for `reallocatePsram`, `isCapacitivePagePressed` and `getFactoryMac`, and for any touch-move support in the synthetic input script.
4. Search both repos' issues and PRs for "simulator", "static_assert", "64-bit" and "swipe".
5. Depending on what's found:
   - **#1:** issue or PR to CrossNext.
   - **#2 and #3:** a pin bump in CrossNext, or a PR to crosspoint-simulator.
   - **#4:** PR to crosspoint-simulator.
   - Note in each that they were found while building on macOS arm64 with PlatformIO via `uvx`.

Anything filed goes out under the repository owner's GitHub account, so decide on wording and scope before posting.

## After upstreaming

If the fixes land, update `COMMIT` in `tools/sim/build_sim.sh`. Then remove the corresponding sections from `tools/sim/patch_sim.py`: each edit is guarded, so stale ones are harmless no-ops, but they're clutter. Re-run `pytest --sim`.
