# SpiritCityTrainer — Agent Engineering & Maintenance Guidelines

## Project Overview

`SpiritCityTrainer` is a zero-dependency Windows x64 desktop trainer (`spirit_city_trainer.py` + `ue_engine.py`) and companion Cheat Engine 7.x table (`SpiritCity_LofiSessions.CT`) for **Spirit City: Lofi Sessions** (`SpiritCity-Win64-Shipping.exe`, Unreal Engine 5.7.3).

## Engineering & Verification Rules

1. **Zero-Dependency Stdlib Discipline**:
   - Keep `ue_engine.py` and `spirit_city_trainer.py` strictly on Python 3.10+ standard library modules (`ctypes`, `tkinter`, `ttk`, `struct`, `dataclasses`, `threading`, `shutil`). Do not add third-party `pip` requirements unless explicitly requested.
2. **ASLR-Safe Reflection, x64 Hook & GVAS Safety Invariants**:
   - Preserve PE `.text` bounded AOB scanning and RIP-relative resolution for `GWorld`, `FNamePool`, `GUObjectArray`, and `UObject::ProcessLocalScriptFunction` (`plsf_addr - 5` post-prologue anchor with stale `0xE9` recovery).
   - Keep the RWX code cave allocated within `+/-2 GB` (`+/-0x7FFF0000`) of `plsf_addr`, guard `call_ufunction()` with `_cmd_lock` and atomic `lock xchg` on `OFF_CMD_STATE`, and always restore `ORIG_PLSF_BYTES` (`48 89 5C 24 20`) via `_uninstall_hook()` in `detach()` / `_on_close()`.
   - Preserve byte-accurate GVAS marker framing (`Spirit IDs discovered`, `Spirit IDs to Friendship score`, and the 13-byte `None` terminator) in `_read_spiritdex_file()` / `_save_spiritdex_file()`.
3. **Mandatory Verification Before Completion**:
   - Run `python -m py_compile ue_engine.py spirit_city_trainer.py`, confirm `SpiritCityEngine().get_snapshot()` behaves cleanly offline, and validate `SpiritCity_LofiSessions.CT` XML parsing (`41` entries).
   - Perform live attach, multiplier, and Spiritdex inspection verification against a running `SpiritCity-Win64-Shipping.exe` process whenever modifying AOB patterns, UE offsets, GVAS serialization, or x64 code-cave assembly.
