"""Property and regression tests for SpiritCityTrainer.

Every bug previously fixed (soundscape label mapping, fireplace spot detection,
spirit condition decoding, GVAS framing, level curve math) plus the new fixes
(worker thread, command-channel race, save-file safety, heartbeat deadman
switch, static spirit cache, batched reads, config coercion) is expressed here
as a randomized property test where possible.

Run with:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import random
import struct
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import spirit_city_trainer as trainer  # noqa: E402
import ue_engine as ue  # noqa: E402


# ---------------------------------------------------------------------------
# Fake process-memory harness
# ---------------------------------------------------------------------------
class MemoryWorld:
    def __init__(self, base: int = 0x100000, size: int = 0x200000) -> None:
        self.base = base
        self.buf = bytearray(size)
        self.cursor = 0x1000

    def alloc(self, size: int) -> int:
        addr = self.base + self.cursor
        self.cursor += ((size + 15) // 16) * 16 + 16
        if self.cursor > len(self.buf):
            raise MemoryError("test world exhausted")
        return addr

    def off(self, addr: int) -> int:
        return addr - self.base

    def write(self, addr: int, data: bytes) -> None:
        o = self.off(addr)
        self.buf[o : o + len(data)] = data

    def read(self, addr: int, size: int) -> bytes:
        o = self.off(addr)
        return bytes(self.buf[o : o + size])

    def u64(self, addr: int, val: int) -> None:
        struct.pack_into("<Q", self.buf, self.off(addr), val)

    def u32(self, addr: int, val: int) -> None:
        struct.pack_into("<I", self.buf, self.off(addr), val)

    def i32(self, addr: int, val: int) -> None:
        struct.pack_into("<i", self.buf, self.off(addr), val)

    def u8(self, addr: int, val: int) -> None:
        self.buf[self.off(addr)] = val

    def f64(self, addr: int, val: float) -> None:
        struct.pack_into("<d", self.buf, self.off(addr), val)

    def tarray(self, addr: int, ptr: int = 0, count: int = 0, cap: int = 0) -> None:
        struct.pack_into("<QII", self.buf, self.off(addr), ptr, count, cap)


class MemoryEngine(ue.SpiritCityEngine):
    def __init__(self, world: MemoryWorld) -> None:
        super().__init__()
        self.world = world
        self.handle = 1
        self.pid = 4242
        self.base = world.base
        self.rpm_calls = 0
        self.wpm_calls = 0
        self.patch_writes = []

    def rpm(self, addr: int, size: int):
        self.rpm_calls += 1
        if addr < self.base:
            return None
        o = addr - self.base
        if o < 0 or o + size > len(self.world.buf):
            return None
        return bytes(self.world.buf[o : o + size])

    def wpm(self, addr: int, data: bytes) -> bool:
        self.wpm_calls += 1
        if addr < self.base:
            return False
        o = addr - self.base
        if o < 0 or o + len(data) > len(self.world.buf):
            return False
        self.world.buf[o : o + len(data)] = data
        return True

    def _patch_code(self, addr: int, data: bytes) -> None:
        self.patch_writes.append((addr, bytes(data)))
        self.wpm(addr, data)

    def is_alive(self) -> bool:
        return True


class SpiritFakeEngine(MemoryEngine):
    def __init__(self, world: MemoryWorld, sim: int, prop_offsets, tod: int = 0) -> None:
        super().__init__(world)
        self.sim = sim
        self.prop_offsets = dict(prop_offsets)
        self.tod = tod
        self.fname_map = {}
        self.fname_calls = 0

    def get_sim(self) -> int:
        return self.sim

    def get_tod_mgr(self) -> int:
        return self.tod

    def get_hud(self) -> int:
        return 0

    def get_pc(self) -> int:
        return 0

    def get_game_instance(self) -> int:
        return 0

    def _obj_cls(self, obj: int) -> int:
        return 0x7000

    def get_prop_offset(self, cls_ptr: int, prop_name: str) -> int:
        if prop_name in self.prop_offsets:
            return self.prop_offsets[prop_name]
        raise KeyError(prop_name)

    def get_fname(self, idx: int) -> str:
        self.fname_calls += 1
        return self.fname_map.get(idx, f"FName{idx}")

    @staticmethod
    def _get_spiritdex_sav_path() -> str:
        return os.path.join(tempfile.gettempdir(), "__spirit_trainer_no_such_file__.sav")


class SaveEngine(ue.SpiritCityEngine):
    sav_path = ""

    @staticmethod
    def _get_spiritdex_sav_path() -> str:
        return SaveEngine.sav_path


def make_spirit(**kw) -> ue.SpiritInfo:
    base = dict(
        spirit_id=1,
        code_name="Code",
        display_name="TestSpirit",
        discovered=False,
        luring=False,
        friendship=None,
        friendship_elem_addr=None,
    )
    base.update(kw)
    return ue.SpiritInfo(**base)


def make_room(**kw) -> dict:
    base = {
        "location_id": 0,
        "location_name": "Bedroom",
        "nook_id": 1,
        "nook_name": "Desk",
        "activity_id": 1,
        "activity_name": "Reading",
        "time_of_day_id": 0,
        "time_of_day_name": "Morning",
        "active_sounds": [],
        "equipped_companion": "",
    }
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# 1. AOB scanner + prologue recovery
# ---------------------------------------------------------------------------
class TestAobAndPrologue(unittest.TestCase):
    def test_aob_pattern_rejects_malformed(self):
        for bad in ("", "?", "?? ?", "GG", "1", "ABC", "zz"):
            with self.assertRaises(RuntimeError):
                ue.parse_aob_pattern(bad)

    def test_aob_scan_finds_first_match_property(self):
        rng = random.Random(20240101)
        for _ in range(120):
            length = rng.randint(2, 12)
            vals = [rng.randint(0, 255) for _ in range(length)]
            wild = [rng.random() < 0.4 for _ in range(length)]
            if all(wild):
                wild[rng.randrange(length)] = False
            buf = bytearray(rng.randint(0, 255) for _ in range(140))
            target = rng.randint(0, len(buf) - length)
            for i in range(length):
                if not wild[i]:
                    buf[target + i] = vals[i]
            pat = " ".join("??" if wild[i] else f"{vals[i]:02X}" for i in range(length))

            found_off = None
            for off in range(len(buf) - length + 1):
                ok = True
                for i in range(length):
                    if not wild[i] and buf[off + i] != vals[i]:
                        ok = False
                        break
                if ok:
                    found_off = off
                    break
            self.assertIsNotNone(found_off)
            base = rng.randint(0x10000, 0x70000000)
            self.assertEqual(ue._aob_scan(bytes(buf), base, pat), base + found_off)

    def test_aob_scan_not_found_raises(self):
        with self.assertRaises(RuntimeError):
            ue._aob_scan(b"\x00" * 32, 0x1000, "DE AD BE EF")

    def test_prologue_recovery_classification_property(self):
        orig = ue.SpiritCityEngine.ORIG_PLSF_BYTES
        self.assertEqual(orig, bytes.fromhex("48895c2420"))
        rng = random.Random(7)
        for _ in range(80):
            junk = bytes([rng.randint(0, 255) for _ in range(5)])
            self.assertEqual(ue.check_prologue_bytes(orig, orig), "ok")
            self.assertEqual(ue.check_prologue_bytes(b"\xe9" + junk[1:], orig), "recover")
            if junk[0] != 0xE9 and junk != orig:
                self.assertEqual(ue.check_prologue_bytes(junk, orig), "fail")
            self.assertEqual(ue.check_prologue_bytes(None, orig), "fail")
            self.assertEqual(ue.check_prologue_bytes(b"\x48\x89", orig), "fail")


# ---------------------------------------------------------------------------
# 2. TArray / condition header decoding
# ---------------------------------------------------------------------------
class TestConditionDecoding(unittest.TestCase):
    def test_decode_tarray_hdr_property(self):
        rng = random.Random(11)
        for _ in range(200):
            ptr = rng.randint(0, 2**48)
            cnt = rng.randint(0, 2**20)
            cap = rng.randint(0, 2**20)
            pad = rng.randint(0, 20)
            buf = bytearray(rng.randint(0, 255) for _ in range(pad))
            buf += struct.pack("<QII", ptr, cnt, cap)
            buf += bytes([rng.randint(0, 255) for _ in range(8)])
            self.assertEqual(ue.decode_tarray_hdr(bytes(buf), pad), (ptr, cnt, cap))
        self.assertEqual(ue.decode_tarray_hdr(b"", 0), (0, 0, 0))
        self.assertEqual(ue.decode_tarray_hdr(b"\x00" * 10, 0), (0, 0, 0))
        self.assertEqual(ue.decode_tarray_hdr(b"\x00" * 16, 1), (0, 0, 0))

    def test_decode_spirit_condition_headers_property(self):
        rng = random.Random(13)
        for _ in range(100):
            entry = bytearray(ue.SPIRIT_ENTRY_STRIDE)
            expected = {}
            for key, sub in ue.SPIRIT_COND_FIELDS.items():
                ptr, cnt, cap = rng.randint(0, 2**40), rng.randint(0, 60), rng.randint(0, 60)
                struct.pack_into("<QII", entry, ue.SPIRIT_COND_OFFSET + sub, ptr, cnt, cap)
                expected[key] = (ptr, cnt, cap)
            mins = rng.randint(-5, 500)
            struct.pack_into("<i", entry, ue.SPIRIT_COND_OFFSET + ue.SPIRIT_COND_MINUTES_OFFSET, mins)
            decoded = ue.decode_spirit_condition_headers(bytes(entry), 0)
            for key, val in expected.items():
                self.assertEqual(decoded[key], val)
            self.assertEqual(decoded["minutes"], mins)

        short = ue.decode_spirit_condition_headers(b"\x00" * 10, 0)
        for key in ue.SPIRIT_COND_FIELDS:
            self.assertEqual(short[key], (0, 0, 0))
        self.assertEqual(short["minutes"], 0)


# ---------------------------------------------------------------------------
# 3. Historical fix: exact Soundscape labels + case-insensitive matching
# ---------------------------------------------------------------------------
class TestSoundscapeMapping(unittest.TestCase):
    def test_exact_label_mapping_locked_in(self):
        expected = {
            "Rain": "Smooth Rain",
            "Fire": "Cozy Fireplace",
            "Vinyl": "Soft Vinyl Noise",
            "Thunder": "Rumbling Thunders",
            "Wind": "Soothing Wind",
            "NightForest": "Night Forest",
            "Snow": "Gentle Snowstorm",
            "Train": "Relaxing Rails",
            "AmbientChatter": "Ambient chatter",
            "Underwater": "Deep Sea Echoes",
            "BBQ": "Tasty Sizzling",
            "TastyBubbling": "Tasty Bubbling",
            "Cooking": "Kitchen Ambience",
            "Keyboard": "Keyboard Typing",
            "Typewriter": "Clicky Typewriter",
            "Birds": "Birds Singing",
            "ComfortingPurring": "Comforting purring",
            "WhisperingCreek": "Whispering creek",
            "OceanSerenade": "Ocean Serenade",
            "DistantCityscape": "Distant Cityscape",
            "Dishwasher": "Dishwasher",
            "WhiteNoise": "White Noise",
            "PinkNoise": "Pink Noise",
            "BrownNoise": "Brown Noise",
            "HolidayMelodies": "Holiday Melodies",
            "Seagulls": "Seagulls",
            "Chimes": "Meditative Chimes",
            "SummerCicadas": "Summer Cicadas",
            "JapaneseCicadas": "Japanese Cicadas",
            "Farm": "Bustling Farm",
            "Leaves": "Rustling Leaves",
            "Meditation": "Meditation",
            "Crispy Snow": "Crispy Snow",
        }
        self.assertEqual(ue.SOUND_DISPLAY_NAMES, expected)
        for key, label in expected.items():
            self.assertTrue(label.strip())
            self.assertEqual(ue.SOUND_DISPLAY_NAMES.get(key, key), label)

    def test_sound_name_equality_property(self):
        rng = random.Random(17)
        alphabet = "abcXYZ _-"
        for _ in range(300):
            s = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 12)))
            self.assertTrue(ue.sound_names_equal(s, s))
            self.assertTrue(ue.sound_names_equal("  " + s.upper() + " ", s.lower()))
            t = s + rng.choice("xyzQ")
            if s.strip().lower() != t.strip().lower():
                self.assertFalse(ue.sound_names_equal(s, t))


# ---------------------------------------------------------------------------
# 4. Historical fix: fireplace spot + room/activity label tables
# ---------------------------------------------------------------------------
class TestRoomLabelTables(unittest.TestCase):
    def test_fireplace_spot_and_room_tables(self):
        self.assertEqual(ue.NOOK_NAMES[4], "Fireplace")
        self.assertEqual(
            ue.LOC_NAMES,
            {0: "Bedroom", 1: "Library", 2: "Train", 3: "Terasse", 4: "Cafe", 5: "Garden"},
        )
        for i in range(15):
            self.assertIn(i, ue.NOOK_NAMES)
        for i in range(35):
            self.assertIn(i, ue.ACT_NAMES)
        for i in range(4):
            self.assertIn(i, ue.TOD_NAMES)
        # Bedroom specifically must expose the fireplace spot
        self.assertEqual(ue.NOOK_NAMES[4], "Fireplace")

    def test_location_condition_property(self):
        rng = random.Random(19)
        for _ in range(200):
            cur = rng.randint(0, 5)
            if rng.random() < 0.25:
                required = [4]
                self.assertTrue(ue.location_condition_met(required, cur))
            elif rng.random() < 0.2:
                self.assertTrue(ue.location_condition_met([], cur))
            else:
                required = [rng.randint(0, 5) for _ in range(rng.randint(1, 3))]
                expected = (4 in required) or (cur in required)
                self.assertEqual(ue.location_condition_met(required, cur), expected)
        self.assertEqual(ue.format_required_location([]), "Any Room")
        self.assertEqual(ue.format_required_location([4]), "Any Room")
        self.assertEqual(ue.format_required_location([0]), "Bedroom")
        self.assertEqual(ue.format_required_location([5]), "Garden")

    def test_validate_room_state_property(self):
        rng = random.Random(23)
        for _ in range(100):
            room = make_room(
                location_id=rng.choice(list(ue.LOC_NAMES)),
                nook_id=rng.choice(list(ue.NOOK_NAMES)),
                activity_id=rng.choice(list(ue.ACT_NAMES)),
                time_of_day_id=rng.choice(list(ue.TOD_NAMES)),
            )
            ok, msg = ue.validate_room_state(room)
            self.assertTrue(ok, msg)
            self.assertEqual(msg, "")
            self.assertFalse(ue.validate_room_state({})[0])
            bad_field = rng.choice(["location_id", "nook_id", "activity_id", "time_of_day_id"])
            room[bad_field] = 9999
            ok2, msg2 = ue.validate_room_state(room)
            self.assertFalse(ok2)
            self.assertTrue(msg2)


# ---------------------------------------------------------------------------
# 5. Spirit category + clue summary (condition decoding fix)
# ---------------------------------------------------------------------------
class TestSpiritCategoriesAndClues(unittest.TestCase):
    def test_category_ranges_property(self):
        rng = random.Random(29)
        expected_map = [
            (1, 25, "Bedroom"),
            (901, 902, "Bedroom"),
            (102, 113, "Kitchen"),
            (201, 211, "Train"),
            (301, 313, "Garden"),
            (401, 413, "Library"),
        ]
        for lo, hi, cat in expected_map:
            for sid in (lo, hi, rng.randint(lo, hi)):
                self.assertEqual(ue.classify_spirit_category(sid), cat)
        for _ in range(100):
            sid = rng.randint(-50, 1000)
            self.assertIn(ue.classify_spirit_category(sid), ("Bedroom", "Kitchen", "Train", "Garden", "Library"))

    def test_clue_summary_property(self):
        rng = random.Random(31)
        for _ in range(100):
            tods = [rng.choice(list(ue.TOD_NAMES))]
            nooks = [rng.choice(list(ue.NOOK_NAMES))]
            acts = [rng.choice(list(ue.ACT_NAMES))]
            sounds = [rng.choice(list(ue.SOUND_DISPLAY_NAMES))]
            eq = ["Dust Bunny"] if rng.random() < 0.5 else []
            wearing = ["Train_Background_City"] if rng.random() < 0.5 else []
            minutes = rng.randint(0, 60)
            if rng.random() < 0.25:
                tods, nooks, acts, sounds = [], [], [], []
            clues = ue.build_clues_summary("Bedroom", tods, nooks, acts, sounds, eq, wearing, minutes)
            if eq:
                self.assertIn("Equip: Dust Bunny", clues)
            if wearing:
                self.assertIn("Decor: Train_Background_City", clues)
            self.assertIn("Instant" if minutes <= 0 else f"{minutes}m", clues)
            if tods:
                self.assertIn(ue.TOD_NAMES[tods[0]], clues)
            else:
                self.assertIn("Any Time", clues)


# ---------------------------------------------------------------------------
# 6. GVAS Spiritdex framing + save-file safety (old + new fixes)
# ---------------------------------------------------------------------------
def build_spiritdex_blob(ids, friends, prefix=b"GVAS-PREFIX", mid=b"", trailing=b"TRAILING") -> bytes:
    p_disc = bytearray()
    p_disc += ue.SPIRITDEX_DISC_TAG
    p_disc += b"\x0e\x00\x00\x00ArrayProperty\x00"
    p_disc += b"\x01\x00\x00\x00"
    p_disc += b"\x0c\x00\x00\x00IntProperty\x00"
    p_disc += b"\x00\x00\x00\x00"
    p_disc += struct.pack("<IBI", 4 + len(ids) * 4, 0, len(ids))
    for sid in ids:
        p_disc += struct.pack("<i", sid)

    p_friend = bytearray()
    p_friend += ue.SPIRITDEX_FRIEND_TAG
    p_friend += b"\x0c\x00\x00\x00MapProperty\x00"
    p_friend += b"\x02\x00\x00\x00"
    p_friend += b"\x0c\x00\x00\x00IntProperty\x00\x00\x00\x00\x00"
    p_friend += b"\x0c\x00\x00\x00IntProperty\x00\x00\x00\x00\x00"
    p_friend += struct.pack("<IBII", 8 + len(friends) * 8, 0, 0, len(friends))
    for k, v in friends.items():
        p_friend += struct.pack("<ii", k, v)

    return bytes(prefix) + bytes(p_disc) + bytes(p_friend) + bytes(mid) + ue.SPIRITDEX_TERMINATOR + bytes(trailing)


class TestGvasSaveSafety(unittest.TestCase):
    def test_parse_rewrite_roundtrip_property(self):
        rng = random.Random(37)
        for _ in range(150):
            ids = [rng.randint(1, 900) for _ in range(rng.randint(0, 12))]
            friends = {rng.randint(1, 900): rng.randint(0, 999) for _ in range(rng.randint(0, 12))}
            prefix = bytes(rng.randint(0, 255) for _ in range(rng.randint(0, 30)))
            mid = bytes(rng.randint(0, 255) for _ in range(rng.randint(0, 8)))
            trailing = bytes(rng.randint(0, 255) for _ in range(rng.randint(0, 12)))
            blob = build_spiritdex_blob(ids, friends, prefix, mid, trailing)

            parsed_ids, parsed_friends, tail = ue.parse_spiritdex_bytes(blob)
            self.assertEqual(parsed_ids, ids)
            self.assertEqual(parsed_friends, friends)
            self.assertEqual(tail, mid + ue.SPIRITDEX_TERMINATOR + trailing)

            new_ids = [rng.randint(1, 900) for _ in range(rng.randint(0, 12))]
            new_friends = {rng.randint(1, 900): rng.randint(0, 999) for _ in range(rng.randint(0, 12))}
            rewritten = ue.rewrite_spiritdex_bytes(blob, new_ids, new_friends)
            self.assertTrue(rewritten.startswith(prefix))
            ids2, friends2, tail2 = ue.parse_spiritdex_bytes(rewritten)
            self.assertEqual(ids2, new_ids)
            self.assertEqual(friends2, new_friends)
            self.assertEqual(tail2, tail)  # unknown trailing properties/terminator preserved byte-for-byte

    def test_malformed_blobs_raise_and_never_parse_as_empty(self):
        rng = random.Random(41)
        base = build_spiritdex_blob([1, 2, 3], {1: 10, 2: 20}, b"PREFIX", b"", b"TAIL")
        tail_idx = base.find(ue.SPIRITDEX_TERMINATOR)
        for _ in range(120):
            cut = rng.randint(0, tail_idx + len(ue.SPIRITDEX_TERMINATOR) - 1)
            with self.assertRaises(ValueError):
                ue.parse_spiritdex_bytes(base[:cut])
            with self.assertRaises(ValueError):
                ue.rewrite_spiritdex_bytes(base[:cut], [1], {1: 5})
        for bad in (b"", b"random garbage", base.replace(ue.SPIRITDEX_DISC_TAG, b"X" * len(ue.SPIRITDEX_DISC_TAG))):
            with self.assertRaises(ValueError):
                ue.parse_spiritdex_bytes(bad)
        # Implausible count values must be rejected, not crash.
        huge = bytearray(base)
        idx = huge.find(ue.SPIRITDEX_DISC_TAG) + 68
        struct.pack_into("<I", huge, idx + 5, 0x7FFFFFFF)
        with self.assertRaises(ValueError):
            ue.parse_spiritdex_bytes(bytes(huge))

    def test_merge_helpers_property(self):
        rng = random.Random(43)
        for _ in range(150):
            existing = [rng.randint(1, 50) for _ in range(rng.randint(0, 10))]
            additions = [rng.randint(1, 50) for _ in range(rng.randint(0, 10))]
            merged = ue.merge_discovered_ids(existing, additions)
            self.assertEqual(len(merged), len(set(merged)))
            self.assertEqual(set(merged), set(existing) | set(additions))
            # preserve first-seen order
            seen = []
            for x in existing + additions:
                if x not in seen:
                    seen.append(x)
            self.assertEqual(merged, seen)

            base_map = {rng.randint(1, 50): rng.randint(0, 10) for _ in range(rng.randint(0, 8))}
            updates = {rng.randint(1, 50): rng.randint(0, 999) for _ in range(rng.randint(0, 8))}
            m = ue.merge_friendships(base_map, updates)
            for k, v in updates.items():
                self.assertEqual(m[k], v)
            for k, v in base_map.items():
                if k not in updates:
                    self.assertEqual(m[k], v)

    def test_engine_save_safety_backup_and_atomicity(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "SCLS_Spiritdex.sav")
            SaveEngine.sav_path = path
            try:
                blob = build_spiritdex_blob([1, 2], {1: 5, 2: 6}, b"PREFIX", b"", b"TRAIL")
                with open(path, "wb") as f:
                    f.write(blob)

                eng = SaveEngine()
                ok, ids, fmap, err = eng._load_spiritdex()
                self.assertTrue(ok, err)
                self.assertEqual(ids, [1, 2])
                self.assertEqual(fmap, {1: 5, 2: 6})

                self.assertTrue(eng._save_spiritdex_file([1, 2, 3], {1: 10, 2: 20, 3: 30}))
                with open(path, "rb") as f:
                    saved = f.read()
                ids2, fmap2, tail2 = ue.parse_spiritdex_bytes(saved)
                self.assertEqual(ids2, [1, 2, 3])
                self.assertEqual(fmap2, {1: 10, 2: 20, 3: 30})
                self.assertEqual(tail2, ue.SPIRITDEX_TERMINATOR + b"TRAIL")
                backups = [n for n in os.listdir(td) if ".trainer_backup_" in n]
                self.assertEqual(len(backups), 1)
                # Second save in same session must not create another backup.
                self.assertTrue(eng._save_spiritdex_file([1], {1: 1}))
                backups2 = [n for n in os.listdir(td) if ".trainer_backup_" in n]
                self.assertEqual(len(backups2), 1)

                # Corrupt file: load fails AND write refuses to overwrite.
                corrupt = b"NOT A REAL SAVE " + bytes(range(64))
                with open(path, "wb") as f:
                    f.write(corrupt)
                eng2 = SaveEngine()
                ok3, _, _, err3 = eng2._load_spiritdex()
                self.assertFalse(ok3)
                self.assertTrue(err3)
                self.assertEqual(eng2._read_spiritdex_file(), ([], {}))
                self.assertFalse(eng2._save_spiritdex_file([1], {1: 999}))
                self.assertTrue(eng2.last_save_error)
                with open(path, "rb") as f:
                    self.assertEqual(f.read(), corrupt)

                # Missing file is handled gracefully.
                os.remove(path)
                self.assertFalse(eng2._load_spiritdex()[0])
                self.assertFalse(eng2._save_spiritdex_file([1], {1: 1}))
            finally:
                SaveEngine.sav_path = ""


# ---------------------------------------------------------------------------
# 7. Level curve math
# ---------------------------------------------------------------------------
class TestLevelCurve(unittest.TestCase):
    def test_calc_level_progress_property(self):
        rng = random.Random(47)
        for _ in range(150):
            n = rng.randint(1, 12)
            levels = sorted(rng.sample(range(1, 60), n))
            curve = [(lvl, lvl * rng.randint(50, 200) + rng.randint(0, 50)) for lvl in levels]
            curve.sort(key=lambda p: p[0])
            lvl = rng.randint(0, 65)
            xp = rng.randint(0, 200000)
            norm, left, thresh = ue.calc_level_progress(curve, xp, lvl)
            self.assertGreaterEqual(norm, 0.0)
            self.assertLessEqual(norm, 1.0)
            self.assertGreaterEqual(left, 0)
            norm_hi, left_hi, _ = ue.calc_level_progress(curve, xp + 5000, lvl)
            self.assertGreaterEqual(norm_hi, norm - 1e-12)
            self.assertLessEqual(left_hi, left)
            self.assertEqual(ue.calc_level_progress([], xp, lvl), (0.0, 0, 0))

    def test_xp_for_level_monotonic_property(self):
        rng = random.Random(53)
        for _ in range(80):
            n = rng.randint(1, 10)
            levels = sorted(rng.sample(range(1, 40), n))
            curve = [(lvl, lvl * 100 + rng.randint(0, 40)) for lvl in levels]
            xs = [ue.xp_for_level(curve, t) for t in range(0, 45)]
            self.assertTrue(all(v is not None for v in xs))
            for a, b in zip(xs, xs[1:]):
                self.assertLessEqual(a, b)
            self.assertIsNone(ue.xp_for_level([], 5))
            self.assertEqual(ue.xp_for_level(curve, 0), curve[0][1])
            self.assertEqual(ue.xp_for_level(curve, 999), curve[-1][1])

    def test_engine_wrappers_delegate(self):
        eng = ue.SpiritCityEngine()
        eng._level_curve = [(1, 0), (2, 100), (3, 300)]
        self.assertEqual(eng._calc_level_progress(200, 2), ue.calc_level_progress(eng._level_curve, 200, 2))
        self.assertEqual(eng._xp_for_level(3), 300)


# ---------------------------------------------------------------------------
# 8. Spirit match diffing (old + new decor false-negative fix)
# ---------------------------------------------------------------------------
class TestSpiritMatch(unittest.TestCase):
    def test_all_empty_requirements_match(self):
        matched, msg = ue.evaluate_spirit_match(make_spirit(), make_room(), lambda sid: f"ID #{sid}")
        self.assertTrue(matched)
        self.assertTrue(msg.startswith("✅"))
        self.assertFalse(ue.evaluate_spirit_match(make_spirit(), {}, lambda sid: "")[0])

    def test_each_requirement_mismatch_is_reported(self):
        room = make_room(
            location_id=0, nook_id=1, activity_id=1, time_of_day_id=0,
            active_sounds=["Fire"], equipped_companion="Dust Bunny",
        )
        names = {55: "Dust Bunny"}

        def check(spirit, expected_snippet):
            matched, msg = ue.evaluate_spirit_match(spirit, room, lambda sid: names.get(sid, f"ID #{sid}"))
            self.assertFalse(matched, msg)
            self.assertIn(expected_snippet, msg)
            self.assertTrue(msg.startswith("⚠️"))

        check(make_spirit(required_locs=[5]), "Move to Room")
        check(make_spirit(required_rel_locs=[9]), "Move to Spot")
        check(make_spirit(required_tods=[3]), "Change Time of Day")
        check(make_spirit(required_acts=[14]), "Change Activity")
        check(make_spirit(required_sounds=["Rain"]), "Turn ON Soundscape")
        check(make_spirit(required_equipped_spirits=[99]), "Equip Companion")
        self.assertIn("ID #99", ue.evaluate_spirit_match(make_spirit(required_equipped_spirits=[99]), room, lambda sid: f"ID #{sid}")[1])

        # Matches when conditions hold, including sentinel loc 4 and case-insensitive sound/companion.
        ok_spirit = make_spirit(
            required_locs=[4], required_rel_locs=[1], required_tods=[0], required_acts=[1],
            required_sounds=["fire"], required_equipped_spirits=[55],
        )
        matched, msg = ue.evaluate_spirit_match(ok_spirit, room, lambda sid: names.get(sid, f"ID #{sid}"))
        self.assertTrue(matched, msg)

    def test_decor_requirement_no_false_negative(self):
        room = make_room()
        spirit = make_spirit(required_wearing=["Train_Background_Sky"])
        matched, msg = ue.evaluate_spirit_match(spirit, room, lambda sid: "")
        self.assertTrue(matched, msg)
        self.assertIn("Decor requirement", msg)
        # When the room does expose current decor, mismatches are reported.
        room_with = make_room(wearing=["Train_Background_City"])
        matched2, msg2 = ue.evaluate_spirit_match(spirit, room_with, lambda sid: "")
        self.assertFalse(matched2)
        self.assertIn("Equip Background", msg2)
        matched3, _ = ue.evaluate_spirit_match(spirit, make_room(wearing=["train_background_sky"]), lambda sid: "")
        self.assertTrue(matched3)

    def test_random_match_consistency_property(self):
        rng = random.Random(59)
        sound_pool = ["Fire", "Rain", "Birds", "Vinyl"]
        eq_pool = {1: "Dust Bunny", 2: "Goopii"}
        for _ in range(250):
            room = {
                "location_id": rng.choice(list(ue.LOC_NAMES)),
                "location_name": "R",
                "nook_id": rng.choice(list(ue.NOOK_NAMES)),
                "nook_name": "N",
                "activity_id": rng.choice(list(ue.ACT_NAMES)),
                "activity_name": "A",
                "time_of_day_id": rng.choice(list(ue.TOD_NAMES)),
                "time_of_day_name": "T",
                "active_sounds": rng.sample(sound_pool, rng.randint(0, len(sound_pool))),
                "equipped_companion": rng.choice(["", "Dust Bunny", "duct bunny", "Goopii", "Other"]),
            }
            if rng.random() < 0.5:
                room["wearing"] = rng.sample(["BgA", "BgB"], rng.randint(0, 2))
            req_locs = rng.sample([0, 1, 2, 5], rng.randint(0, 2))
            if rng.random() < 0.2:
                req_locs = [4]
            req_nooks = rng.sample([1, 2, 4, 9], rng.randint(0, 2))
            req_tods = rng.sample([0, 1, 2, 3], rng.randint(0, 2))
            req_acts = rng.sample([1, 2, 5, 14], rng.randint(0, 2))
            req_sounds = rng.sample(sound_pool, rng.randint(0, 2))
            req_eq = rng.sample([1, 2], rng.randint(0, 2))
            req_wear = rng.sample(["BgA", "BgB"], rng.randint(0, 2))
            spirit = make_spirit(
                required_locs=req_locs, required_rel_locs=req_nooks, required_tods=req_tods,
                required_acts=req_acts, required_sounds=req_sounds,
                required_equipped_spirits=req_eq, required_wearing=req_wear,
            )
            matched, msg = ue.evaluate_spirit_match(spirit, room, lambda sid: eq_pool.get(sid, f"ID #{sid}"))

            room_ok = ai_ok = tod_ok = nook_ok = loc_ok = sound_ok = eq_ok = wear_ok = True
            loc_ok = not req_locs or 4 in req_locs or room["location_id"] in req_locs
            nook_ok = not req_nooks or room["nook_id"] in req_nooks
            tod_ok = not req_tods or room["time_of_day_id"] in req_tods
            ai_ok = not req_acts or room["activity_id"] in req_acts
            if req_sounds:
                active = {s.lower() for s in room["active_sounds"]}
                sound_ok = all(s.lower() in active for s in req_sounds)
            if req_eq:
                cur = room["equipped_companion"].strip().lower()
                eq_ok = any(eq_pool[sid].lower() == cur for sid in req_eq)
            if req_wear and "wearing" in room:
                wear_ok = all(w.lower() in {x.lower() for x in room["wearing"]} for w in req_wear)
            expected = all([loc_ok, nook_ok, tod_ok, ai_ok, sound_ok, eq_ok, wear_ok])
            self.assertEqual(matched, expected, (room, spirit, msg))
            self.assertTrue(msg.startswith("✅" if expected else "⚠️"))


# ---------------------------------------------------------------------------
# 9. Static spirit cache + batched reads (performance regressions)
# ---------------------------------------------------------------------------
def build_spirit_world(n: int = 20):
    w = MemoryWorld()
    sim = w.alloc(0x100)
    prop = {
        "Spirit IDs discovered": 0x10,
        "Spirit IDs luring": 0x20,
        "Spirit IDs to Friendship score": 0x30,
        "All Spirit Entries": 0x40,
        "isLuring": 0x50,
    }
    disc_data = w.alloc(8 * 4)  # capacity 8 ints
    w.write(disc_data, struct.pack("<2i", 1, 3))
    w.tarray(sim + 0x10, disc_data, 2, 8)
    luring_data = w.alloc(4 * 4)
    w.write(luring_data, struct.pack("<i", 2))
    w.tarray(sim + 0x20, luring_data, 1, 4)
    fmap = w.alloc(8 * 16)  # capacity 8 elements of 16 bytes
    w.write(fmap, struct.pack("<iiii", 1, 42, 0, 0) + struct.pack("<iiii", 3, 77, 0, 0))
    w.tarray(sim + 0x30, fmap, 2, 8)

    entries = w.alloc(n * ue.SPIRIT_ENTRY_STRIDE)
    w.tarray(sim + 0x40, entries, n, n)
    for i in range(n):
        sid = i + 1
        entry = entries + i * ue.SPIRIT_ENTRY_STRIDE
        struct.pack_into("<QIIiI", w.buf, w.off(entry), 0, 1, 0, sid, 1000 + i)
        cond = entry + ue.SPIRIT_COND_OFFSET
        if i % 2 == 0:
            p = w.alloc(1)
            w.u8(p, 0)
            w.tarray(cond + ue.SPIRIT_COND_FIELDS["locs"], p, 1, 4)
        if i == 0:
            p = w.alloc(1)
            w.u8(p, 4)
            w.tarray(cond + ue.SPIRIT_COND_FIELDS["rel_locs"], p, 1, 4)
        p = w.alloc(1)
        w.u8(p, i % 4)
        w.tarray(cond + ue.SPIRIT_COND_FIELDS["tods"], p, 1, 4)
        p = w.alloc(1)
        w.u8(p, 1 + (i % 4))
        w.tarray(cond + ue.SPIRIT_COND_FIELDS["acts"], p, 1, 4)
        p = w.alloc(16)
        w.write(p, struct.pack("<QII", 0, 2000 + i, 0))
        w.tarray(cond + ue.SPIRIT_COND_FIELDS["sounds"], p, 1, 4)
        if i == 1:
            p = w.alloc(4)
            w.i32(p, 1)
            w.tarray(cond + ue.SPIRIT_COND_FIELDS["equipped"], p, 1, 4)
        if i == 2:
            p = w.alloc(16)
            w.write(p, struct.pack("<QII", 0, 3000, 0))
            w.tarray(cond + ue.SPIRIT_COND_FIELDS["wearing"], p, 1, 4)
        struct.pack_into(
            "<i", w.buf, w.off(cond + ue.SPIRIT_COND_MINUTES_OFFSET), 5 if i % 3 == 0 else 0
        )

    eng = SpiritFakeEngine(w, sim, prop)
    for i in range(n):
        eng.fname_map[1000 + i] = f"Spirit{i + 1}"
        eng.fname_map[2000 + i] = f"Sound{i + 1}"
    eng.fname_map[3000] = "DecorX"
    return eng, w, dict(sim=sim, entries=entries, disc_data=disc_data, luring_data=luring_data, fmap=fmap)


class TestSpiritCacheAndBatching(unittest.TestCase):
    def test_spirit_static_cache_speedup_and_correctness(self):
        eng, w, mem = build_spirit_world(20)
        eng.rpm_calls = 0
        first = eng.get_spirits()
        first_calls = eng.rpm_calls
        self.assertEqual(len(first), 20)
        by_id = {s.spirit_id: s for s in first}

        s1 = by_id[1]
        self.assertEqual(s1.display_name, "Spirit1")
        self.assertTrue(s1.discovered)
        self.assertEqual(s1.friendship, 42)
        self.assertEqual(s1.required_locs, [0])
        self.assertEqual(s1.required_rel_locs, [4])
        self.assertEqual(s1.required_tods, [0])
        self.assertEqual(s1.required_acts, [1])
        self.assertEqual(s1.required_sounds, ["Sound1"])
        self.assertEqual(s1.minutes, 5)
        s2 = by_id[2]
        self.assertEqual(s2.required_locs, [])
        self.assertEqual(s2.required_tods, [1])
        self.assertEqual(s2.required_acts, [2])
        self.assertEqual(s2.required_equipped_spirits, [1])
        self.assertTrue(s2.luring)
        self.assertFalse(s2.discovered)
        self.assertIn("Equip: Spirit1", s2.clues_summary)
        s3 = by_id[3]
        self.assertTrue(s3.discovered)
        self.assertEqual(s3.friendship, 77)
        s3 = by_id[3]
        self.assertEqual(s3.required_wearing, ["DecorX"])
        self.assertIn("Decor: DecorX", s3.clues_summary)
        self.assertEqual(ue.classify_spirit_category(1), "Bedroom")

        # Second call must hit the static cache: only dynamic state is read.
        eng.rpm_calls = 0
        second = eng.get_spirits()
        second_calls = eng.rpm_calls
        self.assertEqual([s.__dict__ for s in first], [s.__dict__ for s in second])
        self.assertLessEqual(second_calls, 8)
        self.assertGreaterEqual(first_calls, 5 * max(1, second_calls))
        self.assertLess(first_calls, 400)

        # Mutating dynamic state is reflected without re-reading static metadata.
        w.i32(mem["fmap"] + 4, 123)
        w.i32(mem["disc_data"] + 8, 4)
        w.u32(mem["sim"] + 0x10 + 8, 3)
        eng.rpm_calls = 0
        third = eng.get_spirits()
        self.assertLessEqual(eng.rpm_calls, 8)
        by_id3 = {s.spirit_id: s for s in third}
        self.assertEqual(by_id3[1].friendship, 123)
        self.assertTrue(by_id3[4].discovered)
        # Static records remain untouched
        self.assertFalse(eng._spirit_static[0].discovered)
        self.assertIsNone(eng._spirit_static[0].friendship)

    def test_add_discovered_ids_to_memory_property(self):
        eng, w, mem = build_spirit_world(5)
        added = eng._add_discovered_ids_to_memory([3, 4, 4, 5])
        self.assertEqual(added, 2)
        raw = w.read(mem["disc_data"], 4 * 4)
        self.assertEqual(list(struct.unpack("<4i", raw)), [1, 3, 4, 5])
        self.assertEqual(struct.unpack_from("<I", w.buf, w.off(mem["sim"] + 0x10) + 8)[0], 4)

        # Fill capacity to 8, then additions beyond capacity stop cleanly.
        added2 = eng._add_discovered_ids_to_memory([6, 7, 8, 9])
        self.assertEqual(added2, 4)
        raw = w.read(mem["disc_data"], 8 * 4)
        self.assertEqual(list(struct.unpack("<8i", raw)), [1, 3, 4, 5, 6, 7, 8, 9])
        self.assertEqual(eng._add_discovered_ids_to_memory([10]), 0)
        self.assertEqual(struct.unpack_from("<I", w.buf, w.off(mem["sim"] + 0x10) + 8)[0], 8)

    def test_room_state_batched_reads_and_validation(self):
        w = MemoryWorld()
        sim = w.alloc(0x600)
        hud = w.alloc(0x500)
        loc_mgr = w.alloc(0x400)
        tod_mgr = w.alloc(0x400)
        acm = w.alloc(0x400)
        editor = w.alloc(0x400)
        arr = w.alloc(2 * ue.SOUNDSCAPE_ENTRY_STRIDE)
        w.u64(sim + ue.SIM_OFF_HUD, hud)
        w.u64(sim + ue.SIM_OFF_LOCATION_MGR, loc_mgr)
        w.u64(sim + ue.SIM_OFF_ACTIVE_COMPANION_MGR, acm)
        w.write(loc_mgr + ue.LOCATION_MGR_OFF_STATE, bytes([0, 4, 1]))
        w.u8(tod_mgr + ue.TOD_MGR_OFF_CURRENT, 3)
        w.u64(hud + ue.HUD_OFF_SOUNDSCAPE_EDITOR, editor)
        w.tarray(editor + ue.SOUNDSCAPE_EDITOR_OFF_ENTRIES, arr, 2, 2)

        n0 = ("Fire\0").encode("utf-16le")
        p0 = w.alloc(len(n0) + 2)
        w.write(p0, n0)
        w.write(arr, struct.pack("<QII", p0, 5, 0))
        w.f64(arr + ue.SOUNDSCAPE_VOLUME_OFFSET, 0.5)
        n1 = ("Rain\0").encode("utf-16le")
        p1 = w.alloc(len(n1) + 2)
        w.write(p1, n1)
        w.write(arr + ue.SOUNDSCAPE_ENTRY_STRIDE, struct.pack("<QII", p1, 5, 0))
        w.f64(arr + ue.SOUNDSCAPE_ENTRY_STRIDE + ue.SOUNDSCAPE_VOLUME_OFFSET, 0.0)
        w.u32(acm + ue.ACTIVE_COMPANION_MGR_OFF_EQ_INDEX, 77)

        eng = SpiritFakeEngine(w, sim, {}, tod=tod_mgr)
        eng.fname_map[77] = "Dust Bunny"
        eng.rpm_calls = 0
        room = eng.get_room_state()
        first_calls = eng.rpm_calls
        self.assertEqual(room["location_id"], 0)
        self.assertEqual(room["location_name"], "Bedroom")
        self.assertEqual(room["nook_id"], 4)
        self.assertEqual(room["nook_name"], "Fireplace")
        self.assertEqual(room["activity_id"], 1)
        self.assertEqual(room["activity_name"], "Reading")
        self.assertEqual(room["time_of_day_id"], 3)
        self.assertEqual(room["time_of_day_name"], "Night")
        self.assertEqual(room["active_sounds"], ["Fire"])
        self.assertEqual(room["equipped_companion"], "Dust Bunny")
        self.assertTrue(room["valid"])
        self.assertLessEqual(first_calls, 12)

        eng.rpm_calls = 0
        room2 = eng.get_room_state()
        self.assertEqual(room2["active_sounds"], ["Fire"])
        self.assertLessEqual(eng.rpm_calls, 12)

        # Case-insensitive soundscape toggling updates volume without touching other entries.
        self.assertTrue(eng.set_soundscape_active("  fire ", active=True, volume=0.75, trigger_check=False))
        self.assertAlmostEqual(struct.unpack_from("<d", w.buf, w.off(arr + ue.SOUNDSCAPE_VOLUME_OFFSET))[0], 0.75)
        self.assertTrue(eng.set_soundscape_active("RAIN", active=True, volume=0.33, trigger_check=False))
        self.assertAlmostEqual(
            struct.unpack_from("<d", w.buf, w.off(arr + ue.SOUNDSCAPE_ENTRY_STRIDE + ue.SOUNDSCAPE_VOLUME_OFFSET))[0],
            0.33,
        )

        # Direct room state write updates bytes and is reflected by the next read.
        self.assertTrue(eng.set_room_state(location_id=5, nook_id=2))
        self.assertEqual(list(w.read(loc_mgr + ue.LOCATION_MGR_OFF_STATE, 3)), [5, 2, 1])
        self.assertEqual(eng.get_room_state()["location_name"], "Garden")

        # Invalid ids are surfaced via validate_room_state instead of crashing or lying.
        w.u8(loc_mgr + ue.LOCATION_MGR_OFF_STATE, 99)
        bad_room = eng.get_room_state()
        self.assertFalse(bad_room["valid"])
        self.assertIn("may have changed", bad_room["warning"])
        self.assertFalse(ue.validate_room_state(bad_room)[0])


class TestBatchedFieldReads(unittest.TestCase):
    def test_read_offsets_property(self):
        rng = random.Random(61)
        formats = [("i", lambda r: r.randint(-100000, 100000)), ("I", lambda r: r.randint(0, 4_000_000_000)),
                   ("B", lambda r: r.randint(0, 255)), ("Q", lambda r: r.randint(0, 2**50)),
                   ("d", lambda r: r.uniform(-1000, 1000)), ("f", lambda r: float(r.randint(-1000, 1000)))]
        for _ in range(80):
            w = MemoryWorld()
            eng = MemoryEngine(w)
            obj = w.alloc(0x4000)
            specs = []
            expected = []
            next_free = 0
            for j in range(rng.randint(1, 5)):
                fmt, gen = rng.choice(formats)
                off = next_free + rng.randint(0, 12)
                next_free = off + struct.calcsize("<" + fmt)
                val = gen(rng)
                struct.pack_into("<" + fmt, w.buf, w.off(obj + off), val)
                specs.append((off, fmt))
                expected.append(val)
            eng.rpm_calls = 0
            got = eng._read_offsets(obj, specs)
            self.assertEqual(eng.rpm_calls, 1)
            for g, e, (_, fmt) in zip(got, expected, specs):
                if fmt == "f":
                    self.assertAlmostEqual(g, e, places=3)
                else:
                    self.assertEqual(g, e)

        # Offsets too far apart fall back to one read per field.
        w = MemoryWorld()
        eng = MemoryEngine(w)
        obj = w.alloc(0x4000)
        struct.pack_into("<i", w.buf, w.off(obj), 111)
        struct.pack_into("<i", w.buf, w.off(obj + 5000), 222)
        eng.rpm_calls = 0
        got = eng._read_offsets(obj, [(0, "i"), (5000, "i")])
        self.assertEqual(got, (111, 222))
        self.assertEqual(eng.rpm_calls, 2)

        # Short batch read falls back to individual reads without crashing.
        w2 = MemoryWorld(size=0x2000)
        eng2 = MemoryEngine(w2)
        obj2 = w2.alloc(0x100)
        struct.pack_into("<i", w2.buf, w2.off(obj2), 5)
        old_len = len(w2.buf)
        got2 = eng2._read_offsets(obj2, [(0, "i"), (old_len, "i")])
        self.assertEqual(got2, (5, 0))

    def test_read_fstr_data_property(self):
        w = MemoryWorld()
        eng = MemoryEngine(w)
        rng = random.Random(67)
        for _ in range(80):
            text = "".join(rng.choice("abcdefghij KLMNO_") for _ in range(rng.randint(0, 40)))
            data = (text + "\0").encode("utf-16le")
            addr = w.alloc(len(data) + 2)
            w.write(addr, data)
            self.assertEqual(eng._read_fstr_data(addr, len(text) + 1), text)
        for ptr, num in ((0, 10), (w.base + 0x1000, 0), (w.base + 0x1000, 1), (w.base + 0x1000, 600), (0x10, 5)):
            self.assertEqual(eng._read_fstr_data(ptr, num), "")


# ---------------------------------------------------------------------------
# 10. Hook assembly + heartbeat deadman switch + hook restore
# ---------------------------------------------------------------------------
class TestHookAssembly(unittest.TestCase):
    def test_hook_code_contains_heartbeat_and_valid_fixups_property(self):
        eng = ue.SpiritCityEngine()
        eng.plsf_addr = 0x140001000
        eng.pe_addr = 0x140002000
        rng = random.Random(71)
        lengths = set()
        for _ in range(25):
            cave = rng.randint(0x140000000, 0x140F00000) & ~0xFFF
            data, code = eng.build_hook_code(cave, 0x1111, 0x2222, 0x3333, 0x4444, 0x5555)
            code_base = cave + 0x300
            lengths.add(len(code))
            self.assertEqual(len(data), 0x300)
            xp_mult, cr_mult, xp_on, cr_on, free_shop, fast_lure, lure_sec, _ = struct.unpack_from(
                "<ffIIIIfI", data, 0
            )
            self.assertEqual((xp_mult, cr_mult, xp_on, cr_on, free_shop, fast_lure), (1.0, 1.0, 1, 0, 0, 0))
            self.assertAlmostEqual(lure_sec, 0.05, places=5)
            self.assertEqual(struct.unpack_from("<QQQQQ", data, 0x20), (0x1111, 0x2222, 0x3333, 0x4444, 0x5555))
            self.assertEqual(struct.unpack_from("<QiiQQ", data, 0x48), (0, 0, 0, eng.pe_addr, eng.plsf_addr + 5))
            self.assertEqual(struct.unpack_from("<I", data, eng.OFF_HEARTBEAT)[0], eng.HEARTBEAT_TICKS)

            # Deadman switch: mov eax,[rip+HB]; test eax,eax; jz orig; dec dword [rip+HB]
            self.assertEqual(code[0:2], b"\x8b\x05")
            hb_disp = struct.unpack_from("<i", code, 2)[0]
            self.assertEqual(code_base + 6 + hb_disp, cave + eng.OFF_HEARTBEAT)
            self.assertEqual(code[6:10], b"\x85\xc0\x0f\x84")
            jz_disp = struct.unpack_from("<i", code, 10)[0]
            self.assertEqual(code[14:16], b"\xff\x0d")
            dec_disp = struct.unpack_from("<i", code, 16)[0]
            self.assertEqual(code_base + 20 + dec_disp, cave + eng.OFF_HEARTBEAT)

            orig_pos = code.find(eng.ORIG_PLSF_BYTES)
            self.assertGreater(orig_pos, 16)
            self.assertEqual(14 + jz_disp, orig_pos)
            self.assertEqual(code[orig_pos + 5 : orig_pos + 7], b"\xff\x25")
            # jmp qword ptr [rip+disp32] -> points at the stored return address slot.
            ret_disp = struct.unpack_from("<i", code, orig_pos + 7)[0]
            self.assertEqual(code_base + orig_pos + 11 + ret_disp, cave + eng.OFF_RETURN_ADDR)
        self.assertEqual(len(lengths), 1)

    def test_keep_alive_writes_heartbeat_and_uninstall_restores_plsf(self):
        w = MemoryWorld()
        eng = MemoryEngine(w)
        cave = w.alloc(0x400)
        eng.cave_addr = cave
        eng.keep_alive()
        self.assertEqual(eng.read_u(cave + eng.OFF_HEARTBEAT), eng.HEARTBEAT_TICKS)

        plsf = w.alloc(0x20)
        w.write(plsf, b"\xe9\x10\x20\x30\x40")
        eng.plsf_addr = plsf
        eng.hook_installed = True
        eng._uninstall_hook()
        self.assertEqual(w.read(plsf, 5), ue.SpiritCityEngine.ORIG_PLSF_BYTES)
        self.assertFalse(eng.hook_installed)


# ---------------------------------------------------------------------------
# 11. Command-channel timeout race
# ---------------------------------------------------------------------------
class CmdChannelEngine(ue.SpiritCityEngine):
    def __init__(self) -> None:
        super().__init__()
        self.hook_installed = True
        self.cave_addr = 0x200000
        self.mem = bytearray(0x400)
        self.state_writes = []

    def rpm(self, addr: int, size: int):
        o = addr - self.cave_addr
        if o < 0 or o + size > len(self.mem):
            return None
        return bytes(self.mem[o : o + size])

    def wpm(self, addr: int, data: bytes) -> bool:
        o = addr - self.cave_addr
        if o < 0 or o + len(data) > len(self.mem):
            return False
        self.mem[o : o + len(data)] = data
        return True

    def read_u(self, addr: int) -> int:
        o = addr - self.cave_addr
        if o < 0 or o + 4 > len(self.mem):
            return 0
        return struct.unpack_from("<I", self.mem, o)[0]

    def _write_fmt(self, addr: int, fmt: str, *vals) -> bool:
        data = struct.pack("<" + fmt, *vals)
        if addr == self.cave_addr + self.OFF_CMD_STATE:
            self.state_writes.append(struct.unpack("<I", data)[0])
        return self.wpm(addr, data)

    def set_state_direct(self, state: int) -> None:
        struct.pack_into("<I", self.mem, self.OFF_CMD_STATE, state)

    def get_state(self) -> int:
        return struct.unpack_from("<I", self.mem, self.OFF_CMD_STATE)[0]


def simulated_hook(eng: CmdChannelEngine, stop: threading.Event, delay: float = 0.0, response=None) -> None:
    while not stop.is_set():
        if eng.get_state() == 1:
            eng.set_state_direct(2)  # atomic claim by game thread
            parms = bytes(eng.mem[eng.OFF_CMD_PARMS : eng.OFF_CMD_PARMS + 512])
            if delay:
                time.sleep(delay)
            if response is not None:
                resp = response(parms)
                eng.mem[eng.OFF_CMD_PARMS : eng.OFF_CMD_PARMS + 512] = resp.ljust(512, b"\x00")[:512]
            eng.set_state_direct(0)  # done
        else:
            time.sleep(0.0005)


class TestCommandChannel(unittest.TestCase):
    def test_timeout_never_resets_a_running_command(self):
        eng = CmdChannelEngine()
        eng.set_state_direct(2)  # a previous command is already running on the game thread
        with self.assertRaises(TimeoutError):
            eng.call_ufunction(0x1234, 0x5678, b"", timeout_s=0.03)
        self.assertEqual(eng.state_writes, [])  # driver did not touch the state
        self.assertEqual(eng.get_state(), 2)
        eng.set_state_direct(0)

    def test_timeout_leaves_pending_command_for_hook_to_drain(self):
        eng = CmdChannelEngine()
        stop = threading.Event()
        responder = threading.Thread(
            target=simulated_hook, args=(eng, stop), kwargs={"delay": 0.09, "response": lambda p: b"R" * 8}
        )
        responder.start()
        try:
            with self.assertRaises(TimeoutError):
                eng.call_ufunction(0x1111, 0x2222, b"\x01\x02", timeout_s=0.03)
            # Only the pending write happened; state was never reset to 0 by the driver.
            self.assertEqual(eng.state_writes, [1])
            # Wait for the simulated game thread to finish draining it.
            deadline = time.time() + 2.0
            while eng.get_state() != 0 and time.time() < deadline:
                time.sleep(0.002)
            self.assertEqual(eng.get_state(), 0)
        finally:
            stop.set()
            responder.join(timeout=1.0)

    def test_normal_calls_and_serialization_property(self):
        eng = CmdChannelEngine()
        stop = threading.Event()

        def response(parms):
            obj, fn = struct.unpack_from("<QQ", eng.mem, eng.OFF_CMD_OBJ)
            return struct.pack("<QQ", obj ^ fn, parms[0])

        responder = threading.Thread(target=simulated_hook, args=(eng, stop), kwargs={"response": response})
        responder.start()
        results = {}
        errors = []

        def caller(i: int) -> None:
            try:
                obj = 0x1000 + i
                fn = 0x2000 + i
                out = eng.call_ufunction(obj, fn, bytes([i & 0xFF]), timeout_s=1.0)
                results[i] = out[:16]
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        try:
            for _ in range(4):
                threads = [threading.Thread(target=caller, args=(i,)) for i in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=3.0)
                self.assertFalse(errors, errors)
                for i in range(8):
                    expected = struct.pack("<QQ", (0x1000 + i) ^ (0x2000 + i), i & 0xFF)
                    self.assertEqual(results.pop(i), expected)
        finally:
            stop.set()
            responder.join(timeout=1.0)


# ---------------------------------------------------------------------------
# 12. Config coercion + persistence helpers
# ---------------------------------------------------------------------------
class TestConfigHelpers(unittest.TestCase):
    def test_coerce_number_property(self):
        rng = random.Random(79)
        for _ in range(200):
            lo, hi = sorted((rng.uniform(-1000, 0), rng.uniform(0, 1000)))
            default = rng.uniform(lo, hi)
            raw = rng.uniform(lo * 2, hi * 2)
            got = trainer.coerce_number(raw, default, lo, hi)
            self.assertGreaterEqual(got, lo)
            self.assertLessEqual(got, hi)
            if lo <= raw <= hi:
                self.assertAlmostEqual(got, raw)
            for bad in (None, "abc", float("nan"), float("inf"), float("-inf"), [], {}):
                self.assertEqual(trainer.coerce_number(bad, default, lo, hi), default)

    def test_coerce_bool_and_choice(self):
        for raw, default, expected in [
            (True, False, True), (False, True, False), (1, False, True), (0, True, False),
            ("YES", False, True), (" on ", False, True), ("false", True, False), ("0", True, False),
            ("garbage", True, True), (None, False, False), ([], True, True),
        ]:
            self.assertEqual(trainer.coerce_bool(raw, default), expected)
        choices = trainer.FILTER_VALUES
        for _ in range(50):
            c = random.choice(choices)
            self.assertEqual(trainer.coerce_choice(c, choices, "All"), c)
            self.assertEqual(trainer.coerce_choice("bogus", choices, "All"), "All")

    def test_json_config_roundtrip_and_corruption(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "trainer_config.json")
            self.assertEqual(trainer.load_json_config(path), {})
            data = {"xp_enabled": True, "xp_value": 12.5, "filter": "Lurable", "search": "rain"}
            self.assertTrue(trainer.save_json_config(path, data))
            self.assertEqual(trainer.load_json_config(path), data)
            for corrupt in (b"{not json", b"[1,2,3]", b"\"text\"", b""):
                with open(path, "wb") as f:
                    f.write(corrupt)
                self.assertEqual(trainer.load_json_config(path), {})


# ---------------------------------------------------------------------------
# 13. Background worker serialization
# ---------------------------------------------------------------------------
class TestEngineWorker(unittest.TestCase):
    def test_worker_runs_jobs_serially_off_main_thread(self):
        worker = trainer.EngineWorker()
        main_tid = threading.get_ident()
        tids = []
        results = []
        collected = []

        def make_fn(i):
            def fn():
                tids.append(threading.get_ident())
                time.sleep(0.001)
                if i == 7:
                    raise ValueError(f"boom-{i}")
                return i * 3
            return fn

        for i in range(12):
            worker.submit(f"job{i}", make_fn(i))
        deadline = time.time() + 4.0
        while len(collected) < 12 and time.time() < deadline:
            collected.extend(worker.drain())
            time.sleep(0.002)
        self.assertEqual(len(collected), 12)
        self.assertEqual(len(set(tids)), 1)
        self.assertNotEqual(tids[0], main_tid)
        self.assertEqual([r[0] for r in collected], [f"job{i}" for i in range(12)])
        for i, r in enumerate(collected):
            self.assertEqual(r[0], f"job{i}")
            if i == 7:
                self.assertFalse(r[1])
                self.assertIsInstance(r[5], ValueError)
            else:
                self.assertTrue(r[1])
                self.assertEqual(r[2], i * 3)

        ran_final = []
        self.assertTrue(worker.shutdown_with(lambda: ran_final.append(True), timeout=2.0))
        self.assertEqual(ran_final, [True])


# ---------------------------------------------------------------------------
# 14. Offline engine behavior + asset integrity (AGENTS.md verification)
# ---------------------------------------------------------------------------
class TestOfflineAndAssets(unittest.TestCase):
    def test_offline_snapshot_is_clean(self):
        eng = ue.SpiritCityEngine()
        snap = eng.get_snapshot()
        self.assertFalse(snap.attached)
        self.assertEqual(snap.pid, 0)
        self.assertFalse(snap.hook_installed)
        self.assertEqual(ue.SpiritCityEngine._get_spiritdex_sav_path().endswith("SCLS_Spiritdex.sav"), True)

    def test_cheat_engine_table_xml_parses(self):
        tree = ET.parse(os.path.join(ROOT, "SpiritCity_LofiSessions.CT"))
        entries = tree.getroot().findall(".//CheatEntry")
        self.assertEqual(len(entries), 41)


if __name__ == "__main__":
    unittest.main()
