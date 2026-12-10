"""Unit tests for buckshot2mac's PCK handling, using small synthetic Godot packs (no game files)."""

import contextlib
import hashlib
import io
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


if __name__ == "__main__":
    unittest.main()
