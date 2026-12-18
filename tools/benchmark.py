"""Offline micro-benchmarks for the SpiritCityTrainer hot paths.

Run from the repository root:  python tools/benchmark.py
Uses the fake process-memory harness from tests/test_properties.py so no game
process is required.
"""

from __future__ import annotations

import os
import struct
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests import test_properties as T  # noqa: E402
import ue_engine as ue  # noqa: E402


def bench_spirit_refresh() -> None:
    eng, _w, _mem = T.build_spirit_world(76)
    eng.rpm_calls = 0
    t0 = time.perf_counter()
    eng.get_spirits()
    t1 = time.perf_counter()
    cold_calls = eng.rpm_calls
    eng.rpm_calls = 0
    t2 = time.perf_counter()
    eng.get_spirits()
    t3 = time.perf_counter()
    warm_calls = eng.rpm_calls
    old_estimate = 76 * (8 + 1 + 7) + 6  # headers + minutes + payload reads per spirit
    print(f"spirits(76) cold: {cold_calls} RPM calls in {(t1 - t0) * 1000:.2f} ms")
    print(f"spirits(76) warm: {warm_calls} RPM calls in {(t3 - t2) * 1000:.3f} ms")
    print(
        f"vs old implementation (~{old_estimate} RPM): "
        f"cold {old_estimate / max(1, cold_calls):.1f}x, warm {old_estimate / max(1, warm_calls):.0f}x fewer syscalls"
    )


def bench_command_latency() -> None:
    eng = T.CmdChannelEngine()
    stop = threading.Event()
    responder = threading.Thread(
        target=T.simulated_hook, args=(eng, stop), kwargs={"response": lambda p: b"x" * 8}
    )
    responder.start()
    try:
        iterations = 200
        t0 = time.perf_counter()
        for i in range(iterations):
            eng.call_ufunction(0x100 + i, 0x200 + i, b"\x00", timeout_s=1.0)
        t1 = time.perf_counter()
    finally:
        stop.set()
        responder.join(timeout=1.0)
    per_call_us = (t1 - t0) / iterations * 1e6
    print(f"call_ufunction round trip: {per_call_us:.0f} us/call")
    print(f"60-tick lure loop: {(t1 - t0) / iterations * 60 * 1000:.2f} ms (old sleep(0.01) poll floor ~600 ms)")


def bench_room_state() -> None:
    w = T.MemoryWorld()
    sim = w.alloc(0x600)
    hud = w.alloc(0x500)
    loc = w.alloc(0x400)
    tod = w.alloc(0x400)
    acm = w.alloc(0x400)
    editor = w.alloc(0x400)
    arr = w.alloc(2 * ue.SOUNDSCAPE_ENTRY_STRIDE)
    w.u64(sim + ue.SIM_OFF_HUD, hud)
    w.u64(sim + ue.SIM_OFF_LOCATION_MGR, loc)
    w.u64(sim + ue.SIM_OFF_ACTIVE_COMPANION_MGR, acm)
    w.write(loc + ue.LOCATION_MGR_OFF_STATE, bytes([0, 4, 1]))
    w.u8(tod + ue.TOD_MGR_OFF_CURRENT, 3)
    w.u64(hud + ue.HUD_OFF_SOUNDSCAPE_EDITOR, editor)
    w.tarray(editor + ue.SOUNDSCAPE_EDITOR_OFF_ENTRIES, arr, 2, 2)
    for i, name in enumerate(("Fire", "Rain")):
        data = (name + "\0").encode("utf-16le")
        p = w.alloc(len(data) + 2)
        w.write(p, data)
        w.write(arr + i * ue.SOUNDSCAPE_ENTRY_STRIDE, struct.pack("<QII", p, len(name) + 1, 0))
        w.f64(arr + i * ue.SOUNDSCAPE_ENTRY_STRIDE + ue.SOUNDSCAPE_VOLUME_OFFSET, 0.5 if i == 0 else 0.0)
    eng = T.SpiritFakeEngine(w, sim, {}, tod=tod)
    eng.fname_map[1] = "Dust Bunny"
    eng.rpm_calls = 0
    room = eng.get_room_state()
    print(
        f"room_state: {eng.rpm_calls} RPM calls, active_sounds={room['active_sounds']}, "
        f"nook={room['nook_name']} (old => ~12-16 reads, 2 per sound element)"
    )


def bench_gvas() -> None:
    ids = list(range(1, 77))
    friends = {i: 999 for i in ids}
    blob = T.build_spiritdex_blob(ids, friends)
    iterations = 500
    t0 = time.perf_counter()
    for _ in range(iterations):
        ue.rewrite_spiritdex_bytes(blob, ids, {i: 500 for i in ids})
    t1 = time.perf_counter()
    print(f"gvas rewrite (76 entries): {(t1 - t0) / iterations * 1000:.3f} ms each")


def main() -> None:
    bench_spirit_refresh()
    bench_command_latency()
    bench_room_state()
    bench_gvas()


if __name__ == "__main__":
    main()
