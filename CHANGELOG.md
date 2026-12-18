# Changelog

## v1.1.0 — Reliability, Performance & UX Overhaul

### Bug Fixes
- **Game-thread command race fixed**: `call_ufunction` no longer resets the command state when the hook is mid-execution; timed-out commands drain safely instead of clobbering the next command.
- **Hook deadman switch**: added a heartbeat counter to the x64 hook so a crashed/closed trainer can no longer leave multipliers stuck active in the game.
- **Spiritdex save protection**: strict GVAS parser with bounds checks; aborts writes on malformed saves, preserves prefix/trailing bytes, writes atomically, and creates one auto-backup per session before the first write.
- **Memory/save discovery sync**: discovered spirit IDs are appended to the in-memory array for both single and bulk discovery.
- **Decor requirement false negative fixed**: `required_wearing` is no longer reported as permanently missing when the active decor can't be read.
- **Robust AOB parsing**: malformed signatures rejected with clear errors; duplicate unreachable code in `get_spirits` removed.
- **Build-drift detection**: game memory offsets centralized; room state validated against label tables with a warning if values are unexpected; game exe version shown in status bar.
- **Sliders/toggles no longer fight snapshots**: user edits are debounced and snapshot refreshes don't overwrite pending toggles.

### New Features
- **🎯 Lurable Now filter**, **Match** column, live "Matched now: N / 76" count, and highlighted matched rows.
- **Companion search** across names, clues, categories, and soundscapes.
- **Live room & spirit refresh** every poll; auto-attach when Spirit City launches.
- **🪄 Auto-Setup All** for the selected companion (time of day + soundscapes + room/spot/activity).
- **Activity Log window**, persisted settings (`trainer_config.json`), DPI-aware UI scaling, confirm dialogs for destructive actions, and save-after-unlock for content packages.
- **Trimmed UI**: exact stat editors, cosmetic train/camera/playtime controls, and dev widgets live in collapsible Advanced sections; "Apply Timer Now" merged into "⚡ Lure Now".

### Performance
- All engine access moved to a single serialized background worker — the Tk UI never blocks on game-thread calls.
- Static spirit metadata cached per session; condition headers decoded from one buffered entry read; room pointers/soundscape elements batched; Spiritdex parse cached by mtime.
- Measured via `tools/benchmark.py`: 76-spirit refresh drops from ~1,222 RPM calls to **6 warm / 277 cold** (~204x fewer syscalls warm); 60-tick lure loop ~63 ms vs ~600 ms old polling floor.

### Packaging & Tests
- Added `build_exe.bat` (PyInstaller single-file windowed build) and hardened `Launch_Trainer.bat` (Python ≥3.10 check).
- Added `tests/test_properties.py` — 40 offline property/regression tests covering previous fixes (soundscape labels, fireplace spot, condition decoding, GVAS persistence) and the new fixes; plus `tools/benchmark.py`.

## v1.0.2
- Exact in-game soundscape labels, bedroom fireplace spot detection fix, Auto-Play Sound button, clearer luring match feedback.

## v1.0.1
- Spiritdex Live Inspector with clues, condition diffing, auto-match time of day, and save persistence.

## v1.0.0
- Initial release: EXP/credits multipliers, stat editors, world/time/Pomodoro controls, spirit luring tools, unlocks, Steam sync, and Cheat Engine table.
