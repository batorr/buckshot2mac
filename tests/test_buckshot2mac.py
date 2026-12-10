"""Unit tests for buckshot2mac's PCK handling, using small synthetic Godot packs (no game files)."""

import contextlib
import hashlib
import io
import os
import plistlib
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import buckshot2mac as b  # noqa: E402


def v_str(s: str) -> bytes:
    return b._variant_string(s)


def v_int(n: int) -> bytes:
    return struct.pack("<Ii", 2, n)


def v_bool(x: bool) -> bytes:
    return struct.pack("<II", 1, int(x))


def ecfg(items: dict) -> bytes:
    """A Godot project.binary (ECFG) with the given key -> encoded Variant pairs."""
    out = [b"ECFG", struct.pack("<I", len(items))]
    for k, v in items.items():
        kb = k.encode("utf-8")
        out += [struct.pack("<I", len(kb)), kb, struct.pack("<I", len(v)), v]
    return b"".join(out)


def make_pck_v2(files: dict, ver=(4, 1, 1)) -> bytes:
    """A Godot 4 (format v2) PCK; file offsets are relative to file_base."""
    names = list(files)
    offsets, pos = [], 0
    for n in names:
        offsets.append(pos)
        pos = b._align(pos + len(files[n]), 16)

    def dir_bytes() -> bytes:
        out = [struct.pack("<I", len(names))]
        for n, ofs in zip(names, offsets):
            pb = b._pad4(n.encode("utf-8"))
            d = files[n]
            out.append(struct.pack("<I", len(pb)) + pb + struct.pack("<QQ", ofs, len(d))
                       + hashlib.md5(d).digest() + struct.pack("<I", 0))
        return b"".join(out)

    hdr_len = 4 + 16 + 12 + 64
    base = b._align(hdr_len + len(dir_bytes()), 16)
    data = bytearray(b"GDPC" + struct.pack("<4I", 2, *ver) + struct.pack("<IQ", 0, base) + bytes(64))
    data += dir_bytes()
    for n, ofs in zip(names, offsets):
        data += bytes(base + ofs - len(data))
        data += files[n]
    return bytes(data)


def embed(pck: bytes, exe_prefix: bytes) -> bytes:
    """[exe][pck][uint64 pck_size]["GDPC"], the way Godot embeds a pack in an executable."""
    return exe_prefix + pck + struct.pack("<Q", len(pck)) + b"GDPC"


SETTINGS = {
    "application/config/name": v_str("Buckshot Roulette"),
    "application/config/version": v_str("1.2.3"),
    "display/window/size/viewport_width": v_int(960),
    "display/window/size/viewport_height": v_int(540),
    "display/window/stretch/mode": v_str("viewport"),
    "display/window/stretch/aspect": v_str("keep"),
    "application/run/low_processor_mode": v_bool(False),
}
FILES = {
    "res://project.binary": ecfg(SETTINGS),
    "res://scenes/main.tscn": b"[gd_scene format=3]\n" * 50,
    "res://icon.png": bytes(range(256)) * 8,
}
EXE_PREFIX = b"MZ" + bytes(4094) + b"4.1.1.stable.official.bd6af8e0e\0" + bytes(32)


class PckTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.pck_bytes = make_pck_v2(FILES)
        self.exe = self.tmp / "Game.exe"
        self.exe.write_bytes(embed(self.pck_bytes, EXE_PREFIX))
        # The tool reports progress on stderr; keep test output clean.
        self._quiet = contextlib.redirect_stderr(io.StringIO())
        self._quiet.__enter__()

    def tearDown(self):
        self._quiet.__exit__(None, None, None)
        self._tmp.cleanup()

    def parsed(self) -> "b.Pck":
        loc = b.locate_pck(self.exe)
        self.assertIsNotNone(loc)
        return b.parse_pck(self.exe, *loc)

    def test_locate_embedded_pck(self):
        self.assertEqual(b.locate_pck(self.exe), (len(EXE_PREFIX), len(self.pck_bytes), True))

    def test_locate_standalone_pck(self):
        p = self.tmp / "Game.pck"
        p.write_bytes(self.pck_bytes)
        self.assertEqual(b.locate_pck(p), (0, len(self.pck_bytes), False))

    def test_not_a_pck(self):
        p = self.tmp / "random.bin"
        p.write_bytes(b"MZ" + bytes(1000))
        self.assertIsNone(b.locate_pck(p))

    def test_parse_and_read_entries(self):
        pck = self.parsed()
        self.assertEqual(pck.fmt, 2)
        self.assertEqual(pck.ver, (4, 1, 1))
        self.assertEqual(len(pck.entries), len(FILES))
        self.assertGreater(pck.md5_checked, 0)
        for path, data in FILES.items():
            self.assertEqual(pck.read_entry(pck.find(path)), data)

    def test_read_project_settings(self):
        s = b.read_project_settings(self.parsed())
        self.assertEqual(s["application/config/name"], "Buckshot Roulette")
        self.assertEqual(s["display/window/size/viewport_width"], 960)
        self.assertIs(s["application/run/low_processor_mode"], False)

    def test_write_standalone_unchanged(self):
        dest = self.tmp / "out.pck"
        b.write_standalone_pck(self.parsed(), dest)
        out = b.parse_pck(dest, 0, dest.stat().st_size, False)
        for path, data in FILES.items():
            self.assertEqual(out.read_entry(out.find(path)), data)

    def test_display_patch_fill_and_hd(self):
        pck = self.parsed()
        settings = b.read_project_settings(pck)
        patch, files = b.display_patch(settings, 4, "Buckshot Roulette", None, True)
        self.assertEqual(patch["display/window/stretch/aspect"], "expand")
        self.assertEqual(patch["display/window/stretch/mode"], "canvas_items")
        self.assertEqual(patch[b.FIT_AUTOLOAD_KEY], "*" + b.FIT_SCRIPT_PATH)
        self.assertIn(b"const BASE := Vector2(960.0, 540.0)", files[b.FIT_SCRIPT_PATH])

        replace = {"res://project.binary": b.patch_project_binary(pck.read_entry(pck.find("res://project.binary")), patch)}
        replace.update(files)
        dest = self.tmp / "patched.pck"
        b.write_standalone_pck(pck, dest, replace)

        out = b.parse_pck(dest, 0, dest.stat().st_size, False)
        s = b.read_project_settings(out)
        self.assertEqual(s["display/window/stretch/aspect"], "expand")
        self.assertEqual(s["display/window/stretch/mode"], "canvas_items")
        self.assertEqual(s["application/config/name"], "Buckshot Roulette")  # untouched
        self.assertEqual(out.read_entry(out.find(b.FIT_SCRIPT_PATH)), files[b.FIT_SCRIPT_PATH])
        self.assertEqual(out.read_entry(out.find("res://icon.png")), FILES["res://icon.png"])

    def test_no_fill_for_other_games_by_default(self):
        settings = b.read_project_settings(self.parsed())
        patch, files = b.display_patch(settings, 4, "Some Other Game", None, False)
        self.assertEqual(patch, {})
        self.assertEqual(files, {})

    def test_detect_exe_version(self):
        hits = b.detect_exe_version(self.exe, len(EXE_PREFIX))
        self.assertIn((4, 1, 1, "stable", False, "official"), hits)


class HelperTests(unittest.TestCase):
    def test_parse_version_arg(self):
        self.assertEqual(b.parse_version_arg("4.2.1"), (4, 2, 1, "stable"))
        self.assertEqual(b.parse_version_arg("4.3-rc1"), (4, 3, 0, "rc1"))
        with self.assertRaises(b.PortError):
            b.parse_version_arg("four")

    def test_godot_tag(self):
        self.assertEqual(b.godot_tag(4, 1, 1, "stable"), "4.1.1-stable")
        self.assertEqual(b.godot_tag(4, 2, 0, "stable"), "4.2-stable")
        self.assertEqual(b.godot_cfg_name(4, 3, 0, "rc1"), "4.3.rc1")

    def test_is_our_app_accepts_current_and_legacy_marker(self):
        import plistlib
        with tempfile.TemporaryDirectory() as d:
            for keys, expected in [({b.MARKER_KEY: True}, True),
                                   ({"BSR2MacGenerated": True}, True),
                                   ({"CFBundleName": "Other"}, False)]:
                app = Path(d) / "Game.app"
                (app / "Contents").mkdir(parents=True, exist_ok=True)
                with open(app / "Contents" / "Info.plist", "wb") as f:
                    plistlib.dump(keys, f)
                self.assertIs(b.is_our_app(app), expected, keys)
            self.assertFalse(b.is_our_app(Path(d) / "missing.app"))

    def test_sanitize_name(self):
        self.assertEqual(b.sanitize_name("Buckshot Roulette"), "Buckshot Roulette")
        self.assertEqual(b.sanitize_name("Weird: Game/Name!"), "Weird GameName")
        self.assertEqual(b.sanitize_name("!!!"), "Game")


def read_ds_store(data: bytes):
    """Minimal .DS_Store reader: (allocated block addresses, free lists, DSDB header, records)."""
    assert data[:8] == b"\0\0\0\1Bud1"
    roff, _rsize, roff2 = struct.unpack_from(">III", data, 8)
    assert roff == roff2
    pos = roff + 4
    count, _ = struct.unpack_from(">II", data, pos)
    pos += 8
    offsets = list(struct.unpack_from(f">{count}I", data, pos))
    pos += 4 * ((count + 255) // 256 * 256)
    toc = {}
    for _ in range(struct.unpack_from(">I", data, pos)[0]):
        n = data[pos + 4]
        name = data[pos + 5:pos + 5 + n]
        toc[name] = struct.unpack_from(">I", data, pos + 5 + n)[0]
        pos += 5 + n
    pos += 4
    free = []
    for _ in range(32):
        c = struct.unpack_from(">I", data, pos)[0]
        free.append(list(struct.unpack_from(f">{c}I", data, pos + 4)))
        pos += 4 + 4 * c

    def at(addr):
        return (addr & ~31) + 4

    header = struct.unpack_from(">IIIII", data, at(offsets[toc[b"DSDB"]]))
    pos = at(offsets[header[0]])
    leaf_flag, n = struct.unpack_from(">II", data, pos)
    assert leaf_flag == 0
    pos += 8
    recs = []
    for _ in range(n):
        ln = struct.unpack_from(">I", data, pos)[0]
        name = data[pos + 4:pos + 4 + 2 * ln].decode("utf-16-be")
        pos += 4 + 2 * ln
        code, kind = data[pos:pos + 4], data[pos + 4:pos + 8]
        pos += 8
        if kind == b"blob":
            ln = struct.unpack_from(">I", data, pos)[0]
            val, pos = data[pos + 4:pos + 4 + ln], pos + 4 + ln
        elif kind == b"long":
            val, pos = struct.unpack_from(">I", data, pos)[0], pos + 4
        elif kind == b"type":
            val, pos = data[pos:pos + 4], pos + 4
        else:
            val, pos = data[pos] == 1, pos + 1
        recs.append((name, code, kind, val))
    return offsets, free, header, recs


class DiskImageTests(unittest.TestCase):
    def test_ds_store_roundtrip(self):
        records = [
            ("Zeta.app", b"Iloc", b"blob", struct.pack(">IIII", 1, 2, 0xFFFFFFFF, 0xFFFF0000)),
            (".", b"vstl", b"type", b"icnv"),
            ("applications", b"Iloc", b"blob", b"x" * 16),
            (".", b"bwsp", b"blob", b"plist"),
            (".", b"vSrn", b"long", 1),
            ("Ölü", b"BKGD", b"bool", True),
        ]
        data = b.build_ds_store(records)
        offsets, free, header, recs = read_ds_store(data)
        self.assertEqual(header[1:], (0, len(records), 1, 4096))  # levels, records, nodes, page size
        self.assertEqual([(r[0], r[1]) for r in recs],
                         [(".", b"bwsp"), (".", b"vSrn"), (".", b"vstl"), ("applications", b"Iloc"),
                          ("Zeta.app", b"Iloc"), ("Ölü", b"BKGD")])
        self.assertEqual(set(recs), set(records))
        # The used blocks (plus the 32-byte file header) and the free blocks tile the address space.
        spans = sorted([(0, 32)] + [(a & ~31, 1 << (a & 31)) for a in offsets] +
                       [(a, 1 << w) for w, fl in enumerate(free) for a in fl])
        pos = 0
        for start, size in spans:
            self.assertEqual(start, pos)
            self.assertEqual(start % size, 0)  # buddy blocks are aligned to their size
            pos += size
        self.assertEqual(pos, 1 << 31)
        self.assertGreaterEqual(len(data), max(s + n for s, n in spans[:4]) + 4)

    def test_alias_record(self):
        rec = b.alias_record("Buckshot Roulette", 1_700_000_000, "/Volumes/dmg.abc",
                             ".background/background.tiff", file_id=25, parent_id=20,
                             folder_ids=[20], created=1_700_000_100)
        size, version = struct.unpack_from(">Hh", rec, 4)
        self.assertEqual((size, version), (len(rec), 2))
        self.assertEqual(rec[10], len("Buckshot Roulette"))
        self.assertEqual(rec[11:11 + rec[10]], b"Buckshot Roulette")
        self.assertEqual(struct.unpack_from(">I", rec, 38)[0], 1_700_000_000 + b.HFS_EPOCH_OFFSET)
        self.assertEqual(rec[42:44], b"H+")
        self.assertEqual(struct.unpack_from(">I", rec, 46)[0], 20)
        self.assertEqual(rec[51:51 + rec[50]], b"background.tiff")
        self.assertEqual(struct.unpack_from(">I", rec, 114)[0], 25)
        tags, pos = {}, 150
        while True:
            t, ln = struct.unpack_from(">hH", rec, pos)
            if t == -1:
                break
            tags[t] = rec[pos + 4:pos + 4 + ln]
            pos += 4 + ln + (ln & 1)
        self.assertEqual(pos + 4, len(rec))
        self.assertEqual(tags[0], b".background")
        self.assertEqual(tags[1], struct.pack(">I", 20))
        self.assertEqual(tags[2], b"Buckshot Roulette:.background:background.tiff")
        self.assertEqual(tags[14][2:].decode("utf-16-be"), "background.tiff")
        self.assertEqual(tags[18], b"/.background/background.tiff")
        self.assertEqual(tags[19], b"/Volumes/dmg.abc")

    def test_dmg_layout(self):
        _, _, _, recs = read_ds_store(b.dmg_ds_store("Buckshot Roulette.app", b"alias"))
        by_key = {(r[0], r[1]): r[3] for r in recs}
        x, y = struct.unpack_from(">II", by_key[("Buckshot Roulette.app", b"Iloc")])
        self.assertEqual((x, y), (b.DMG_APP_X, b.DMG_ICON_Y))
        x, y = struct.unpack_from(">II", by_key[("Applications", b"Iloc")])
        self.assertEqual((x, y), (b.DMG_APPS_X, b.DMG_ICON_Y))
        icvp = plistlib.loads(by_key[(".", b"icvp")])
        self.assertEqual((icvp["backgroundType"], icvp["backgroundImageAlias"]), (2, b"alias"))
        self.assertEqual(icvp["iconSize"], float(b.DMG_ICON_SIZE))
        bwsp = plistlib.loads(by_key[(".", b"bwsp")])
        self.assertFalse(bwsp["ShowToolbar"] or bwsp["ShowSidebar"])
        plain = plistlib.loads({(r[0], r[1]): r[3] for r in read_ds_store(
            b.dmg_ds_store("Game.app", None))[3]}[(".", b"icvp")])
        self.assertEqual(plain["backgroundType"], 0)
        self.assertNotIn("backgroundImageAlias", plain)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("hdiutil"), "needs macOS")
    def test_make_dmg(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            app = d / "Tiny Game.app"
            (app / "Contents" / "MacOS").mkdir(parents=True)
            (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleName": "Tiny Game"}))
            work = d / "work"
            work.mkdir()
            dest = d / "Tiny Game.dmg"
            with contextlib.redirect_stderr(io.StringIO()):
                b.make_dmg(app, dest, "Tiny Game", None, work)
            self.assertTrue(b.is_our_dmg(dest))
            self.assertEqual(b.image_mounts(dest), [])
            mount = b.attach_image(dest, "-nobrowse", "-mountrandom", str(d))
            try:
                self.assertTrue((mount / "Tiny Game.app" / "Contents" / "Info.plist").exists())
                self.assertEqual(os.readlink(mount / "Applications"), "/Applications")
                recs = read_ds_store((mount / ".DS_Store").read_bytes())[3]
                self.assertIn(("Tiny Game.app", b"Iloc"), {(r[0], r[1]) for r in recs})
            finally:
                self.assertTrue(b.detach_image(mount))


if __name__ == "__main__":
    unittest.main()
