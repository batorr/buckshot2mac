#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
buckshot2mac – build a native macOS .app from the Windows or Linux release of a
Godot game (primarily the itch.io release of Buckshot Roulette).

How it works:
  1. Unpacks the downloaded zip / installer and finds the game's data pack
     (.pck) – whether it is a separate file or embedded in the .exe / .x86_64.
  2. Reads the exact Godot version from the PCK header and the executable.
  3. Downloads the official Godot macOS export template (only macos.zip out of the
     large .tpz package, using HTTP Range requests), or uses a local template.
  4. Assembles the .app bundle (universal: Apple Silicon + Intel), carries over the
     Windows icon (macOS-styled for Buckshot Roulette), and signs it ad hoc.
  5. Optionally (--dmg) wraps it in a classic installer disk image: a window where
     the game is dragged into the Applications folder.

Game assets are not modified, only repackaged: the game runs on the official
macOS Godot engine. Only use it with your own, purchased copy.
Uses only the Python 3 standard library and tools built into macOS.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import mmap
import os
import plistlib
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

TOOL = "buckshot2mac"
TOOL_VERSION = "1.0"
UA = f"{TOOL}/{TOOL_VERSION} (python-urllib)"
MAGIC = b"GDPC"
CACHE_DIR = Path.home() / "Library" / "Caches" / TOOL
GODOT_LOCAL_TEMPLATES = Path.home() / "Library" / "Application Support" / "Godot" / "export_templates"
TEMPLATE_URLS = [
    # godot-builds has every release (rc/beta too); the main repo only has stable ones.
    "https://github.com/godotengine/godot-builds/releases/download/{tag}/Godot_v{tag}_export_templates.tpz",
    "https://github.com/godotengine/godot/releases/download/{tag}/Godot_v{tag}_export_templates.tpz",
]
TEMPLATE_MEMBERS = ("macos.zip", "osx.zip")  # Godot 4 / Godot 3

PACK_DIR_ENCRYPTED = 1 << 0
PACK_FILE_ENCRYPTED = 1 << 0
PACK_FILE_REMOVAL = 1 << 1
MARKER_KEY = "Buckshot2MacGenerated"
LEGACY_MARKER_KEYS = ("BSR2MacGenerated",)  # apps built before the rename to buckshot2mac


class PortError(Exception):
    """A clear, user-facing error message."""


# --------------------------------------------------------------------------- output

_TTY = sys.stderr.isatty()


def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if _TTY else s


def step(msg: str) -> None:
    print(_c("1;36", "==> ") + _c("1", msg), file=sys.stderr)


def info(msg: str) -> None:
    print("    " + msg, file=sys.stderr)


def warn(msg: str) -> None:
    print(_c("1;33", "  ! ") + msg, file=sys.stderr)


def hsize(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


class Progress:
    def __init__(self, total: Optional[int], label: str):
        self.total = total or 0
        self.label = label
        self.done = 0
        self.t0 = time.time()
        self.last = 0.0
        self.last_pct_step = -1

    def update(self, n: int) -> None:
        self.done += n
        now = time.time()
        pct = (self.done * 100.0 / self.total) if self.total else 0.0
        if _TTY:
            if now - self.last < 0.2 and self.done < self.total:
                return
            self.last = now
            speed = self.done / max(now - self.t0, 1e-6)
            tot = f" / {hsize(self.total)} ({pct:5.1f}%)" if self.total else ""
            sys.stderr.write(f"\r    {self.label}: {hsize(self.done)}{tot}  {hsize(speed)}/s   ")
            sys.stderr.flush()
        elif self.total:
            s = int(pct // 25)
            if s != self.last_pct_step:
                self.last_pct_step = s
                info(f"{self.label}: {pct:.0f}%")

    def finish(self) -> None:
        if _TTY:
            sys.stderr.write("\n")


# --------------------------------------------------------------------------- PCK handling


@dataclass
class PckEntry:
    path: str
    offset: int  # raw value as stored in the directory
    size: int
    md5: bytes
    flags: int
    ofs_pos: int  # absolute position of the offset field in the source file
    raw_path: str = ""  # the path exactly as stored in the pack


@dataclass
class Pck:
    src: Path
    start: int  # absolute position of the "GDPC" header in the source file
    length: int  # PCK length (without the embedding trailer)
    embedded: bool
    fmt: int
    ver: Tuple[int, int, int]
    flags: int = 0
    file_base_raw: int = 0
    dir_raw: Optional[int] = None
    base_abs: int = 0  # actual absolute base of the file data
    dir_abs: int = 0  # actual absolute position of the directory
    entries: List[PckEntry] = field(default_factory=list)
    md5_checked: int = 0

    def find(self, path: str) -> Optional[PckEntry]:
        for e in self.entries:
            if e.path == path and not e.flags & PACK_FILE_REMOVAL:
                return e
        return None

    def read_entry(self, e: PckEntry) -> bytes:
        with open(self.src, "rb") as f:
            f.seek(self.base_abs + e.offset)
            return f.read(e.size)


def _plausible_header(buf: bytes) -> bool:
    if len(buf) < 20 or buf[:4] != MAGIC:
        return False
    fmt, major, minor, patch = struct.unpack_from("<4I", buf, 4)
    return fmt in (1, 2, 3) and major in (3, 4) and minor < 50 and patch < 100


def locate_pck(path: Path) -> Optional[Tuple[int, int, bool]]:
    """(start, length, embedded) – a standalone .pck or a PCK appended to an executable."""
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size < 120:
        return None
    with open(path, "rb") as f:
        if _plausible_header(f.read(20)):
            return 0, size, False
        # Embedded: [exe][pck][uint64 pck_size]["GDPC"] at the end of the file
        f.seek(size - 12)
        tail = f.read(12)
        if tail[8:] == MAGIC:
            ds = struct.unpack_from("<Q", tail, 0)[0]
            start = size - 12 - ds
            if 0 <= start < size - 12:
                f.seek(start)
                if _plausible_header(f.read(20)):
                    return start, ds, True
    return None


def deep_locate_pck(path: Path) -> Optional[Pck]:
    """Last resort: scan the file for a PCK header (e.g. when there is no trailer)."""
    size = path.stat().st_size
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        pos = mm.rfind(MAGIC, 0, size - 12)
        while pos > 0:
            if _plausible_header(mm[pos:pos + 20]):
                try:
                    return parse_pck(path, pos, size - pos, True)
                except PortError:
                    pass
            pos = mm.rfind(MAGIC, 0, pos)
    return None


def _read_directory(f, pos: int, fmt: int) -> List[PckEntry]:
    f.seek(pos)
    count = struct.unpack("<I", f.read(4))[0]
    if count == 0 or count > 2_000_000:
        raise ValueError("implausible file count")
    out = []
    rec_len = 32 + (4 if fmt >= 2 else 0)
    for _ in range(count):
        sl = struct.unpack("<I", f.read(4))[0]
        if sl == 0 or sl > 8192:
            raise ValueError("implausible path length")
        raw = f.read(sl)
        if len(raw) != sl:
            raise ValueError("truncated directory")
        p = raw_p = raw.rstrip(b"\0").decode("utf-8")
        ofs_pos = f.tell()
        rec = f.read(rec_len)
        if len(rec) != rec_len:
            raise ValueError("truncated directory")
        ofs, size = struct.unpack_from("<QQ", rec, 0)
        flags = struct.unpack_from("<I", rec, 32)[0] if fmt >= 2 else 0
        if not p.startswith(("res://", "user://")):
            p = "res://" + p.lstrip("/")
        out.append(PckEntry(p, ofs, size, rec[16:32], flags, ofs_pos, raw_p))
    return out


def _check_base(f, entries: List[PckEntry], base: int, lo: int, hi: int) -> Tuple[bool, bool, int]:
    """(within bounds, md5 matches, number of files checked)"""
    live = [e for e in entries if not e.flags & PACK_FILE_REMOVAL]
    for e in live:
        a = base + e.offset
        if a < lo or a + e.size > hi:
            return False, False, 0
    sample = sorted(
        (e for e in live
         if 0 < e.size <= (4 << 20) and e.md5 != bytes(16) and not e.flags & PACK_FILE_ENCRYPTED),
        key=lambda e: e.size,
    )
    picks = sample[:2] + sample[len(sample) // 2:len(sample) // 2 + 1]
    picks += [e for e in sample if e.path == "res://project.binary" and e not in picks]
    n = 0
    for e in picks:
        f.seek(base + e.offset)
        if hashlib.md5(f.read(e.size)).digest() != e.md5:
            return True, False, n
        n += 1
    return True, True, n


def _uniq(xs):
    seen = []
    for x in xs:
        if x not in seen:
            seen.append(x)
    return seen


def parse_pck(path: Path, start: int, length: int, embedded: bool) -> Pck:
    end = start + length
    with open(path, "rb") as f:
        f.seek(start)
        hdr = f.read(112)
        if len(hdr) < 112 or hdr[:4] != MAGIC:
            raise PortError(f"Invalid PCK header: {path}")
        fmt, major, minor, patch = struct.unpack_from("<4I", hdr, 4)
        p = Pck(path, start, length, embedded, fmt, (major, minor, patch))
        off = 20
        if fmt >= 2:
            p.flags, p.file_base_raw = struct.unpack_from("<IQ", hdr, 20)
            off = 32
            if fmt >= 3:
                p.dir_raw = struct.unpack_from("<Q", hdr, 32)[0]
                off = 40
        off += 64  # 16 reserved uint32 fields
        if p.flags & PACK_DIR_ENCRYPTED:
            raise PortError(
                "The game data is encrypted (Godot PCK encryption). The official Godot template "
                "can't load it without the key, so this method won't work here.")

        dir_cands = [start + off] if fmt < 3 else [start + p.dir_raw, p.dir_raw]
        for dpos in _uniq(dir_cands):
            if not start <= dpos < end:
                continue
            try:
                p.entries = _read_directory(f, dpos, fmt)
                p.dir_abs = dpos
                break
            except (ValueError, struct.error, UnicodeDecodeError):
                continue
        else:
            raise PortError(f"Can't read the PCK file list ({path.name}).")

        base_cands = [start + p.file_base_raw, p.file_base_raw] if fmt >= 2 else [start, 0]
        bounds_only = []
        for base in _uniq(base_cands):
            in_bounds, md5_ok, n = _check_base(f, p.entries, base, start, end)
            if in_bounds and md5_ok:
                p.base_abs, p.md5_checked = base, n
                break
            if in_bounds:
                bounds_only.append(base)
        else:
            if len(bounds_only) == 1:
                warn("The md5 check did not match; continuing based on file boundaries.")
                p.base_abs = bounds_only[0]
            else:
                raise PortError("Could not determine where the files inside the PCK are stored.")
    return p


def _pad4(b: bytes) -> bytes:
    return b + b"\0" * ((4 - len(b) % 4) % 4)


def _align(n: int, a: int) -> int:
    return (n + a - 1) // a * a


def _copy_range(fi, fo, start: int, length: int, label: str) -> None:
    prog = Progress(length, label)
    fi.seek(start)
    left = length
    while left:
        chunk = fi.read(min(8 << 20, left))
        if not chunk:
            raise PortError("Unexpected end of file while copying the PCK.")
        fo.write(chunk)
        left -= len(chunk)
        prog.update(len(chunk))
    prog.finish()


def _rebuild_pck(p: Pck, dest: Path, replace: Dict[str, bytes]) -> None:
    """Rebuild a standalone PCK, replacing / adding the given files.
    Unchanged file data is copied in one block, keeping its original relative layout."""
    entries = p.entries
    abs_of = [p.base_abs + e.offset for e in entries]
    end = p.start + p.length
    if p.fmt == 3 and p.dir_abs > p.base_abs:
        d_lo, d_hi = p.base_abs, p.dir_abs  # v3: the directory comes after the data
    elif p.fmt == 2:
        d_lo, d_hi = p.base_abs, end
    else:  # v1: data starts after the directory
        d_lo, d_hi = min(abs_of, default=end), end
    full_paths = any(e.raw_path.startswith("res://") for e in entries) or not entries

    # record: [raw path, relative offset, size, md5, flags, new data or None]
    recs = []
    for e, a in zip(entries, abs_of):
        if e.path in replace:
            d = replace[e.path]
            recs.append([e.raw_path, 0, len(d), hashlib.md5(d).digest(), e.flags, d])
        else:
            recs.append([e.raw_path, a - d_lo, e.size, e.md5, e.flags, None])
    existing = {e.path for e in entries}
    for path, d in replace.items():
        if path not in existing:
            raw = path if full_paths else path[len("res://"):]
            recs.append([raw, 0, len(d), hashlib.md5(d).digest(), 0, d])
    pos = _align(d_hi - d_lo, 16)
    for r in recs:
        if r[5] is not None:
            r[1] = pos
            pos = _align(pos + r[2], 16)
    data_len = pos

    def dir_bytes(data_start: int) -> bytes:
        out = [struct.pack("<I", len(recs))]
        for raw, rel, size, md5, flags, _d in recs:
            pb = _pad4(raw.encode("utf-8"))
            ofs = data_start + rel if p.fmt == 1 else rel
            out.append(struct.pack("<I", len(pb)) + pb + struct.pack("<QQ", ofs, size) + md5)
            if p.fmt >= 2:
                out.append(struct.pack("<I", flags))
        return b"".join(out)

    hdr_len = 20 + (12 if p.fmt >= 2 else 0) + (8 if p.fmt >= 3 else 0) + 64
    if p.fmt == 3:
        data_start = _align(hdr_len, 16)
        dir_off = data_start + data_len
    else:
        data_start = _align(hdr_len + len(dir_bytes(0)), 16)
        dir_off = hdr_len
    hdr = MAGIC + struct.pack("<4I", p.fmt, *p.ver)
    if p.fmt >= 2:
        hdr += struct.pack("<IQ", p.flags, data_start)
        if p.fmt >= 3:
            hdr += struct.pack("<Q", dir_off)
    hdr += bytes(64)
    dbytes = dir_bytes(data_start)
    with open(p.src, "rb") as fi, open(dest, "wb") as fo:
        fo.write(hdr)
        if p.fmt != 3:
            fo.write(dbytes)
        fo.write(bytes(data_start - fo.tell()))
        _copy_range(fi, fo, d_lo, d_hi - d_lo, "copying game data")
        for r in recs:
            if r[5] is not None:
                fo.write(bytes(data_start + r[1] - fo.tell()))
                fo.write(r[5])
        fo.write(bytes(data_start + data_len - fo.tell()))
        if p.fmt == 3:
            fo.write(dbytes)


def write_standalone_pck(p: Pck, dest: Path, replace: Optional[Dict[str, bytes]] = None) -> None:
    """Write the (embedded) PCK to a standalone .pck file, fixing offsets where needed.
    replace: res:// path -> new content (replacement or new file)."""
    if replace:
        _rebuild_pck(p, dest, replace)
        _verify_standalone(p, dest, replace)
        return
    prog = Progress(p.length, "copying game data")
    with open(p.src, "rb") as fi, open(dest, "wb") as fo:
        fi.seek(p.start)
        left = p.length
        while left:
            chunk = fi.read(min(8 << 20, left))
            if not chunk:
                raise PortError("Unexpected end of file while copying the PCK.")
            fo.write(chunk)
            left -= len(chunk)
            prog.update(len(chunk))
        prog.finish()
        # In a standalone file the PCK starts at byte 0: rebase every reference to that.
        if p.fmt >= 2:
            new_base = p.base_abs - p.start
            if new_base != p.file_base_raw:
                fo.seek(24)
                fo.write(struct.pack("<Q", new_base))
            if p.fmt >= 3 and p.dir_raw is not None:
                new_dir = p.dir_abs - p.start
                if new_dir != p.dir_raw:
                    fo.seek(32)
                    fo.write(struct.pack("<Q", new_dir))
        elif p.base_abs != p.start:  # Godot 3, absolute offsets
            for e in p.entries:
                fo.seek(e.ofs_pos - p.start)
                fo.write(struct.pack("<Q", e.offset + p.base_abs - p.start))
    _verify_standalone(p, dest, {})


def _verify_standalone(p: Pck, dest: Path, replace: Dict[str, bytes]) -> None:
    """Self-check: parse the new file the same way Godot's loader will."""
    chk = parse_pck(dest, 0, dest.stat().st_size, False)
    expected = chk.file_base_raw if chk.fmt >= 2 else 0
    existing = {e.path for e in p.entries}
    want = len(p.entries) + sum(1 for k in replace if k not in existing)
    if chk.base_abs != expected or len(chk.entries) != want:
        raise PortError("Verification of the standalone PCK failed.")
    for path, data in replace.items():
        e = chk.find(path)
        if e is None or chk.read_entry(e) != data:
            raise PortError(f"Verification of the standalone PCK failed ({path}).")


def _variant_string(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("<II", 4, len(b)) + _pad4(b)


def patch_project_binary(data: bytes, values: Dict[str, str]) -> bytes:
    """Override / add string settings in project.binary."""
    if data[:4] != b"ECFG":
        raise PortError("Unknown project.binary format.")
    count = struct.unpack_from("<I", data, 4)[0]
    pos = 8
    items = []
    for _ in range(count):
        kl = struct.unpack_from("<I", data, pos)[0]
        key = data[pos + 4:pos + 4 + kl]
        pos += 4 + kl
        vl = struct.unpack_from("<I", data, pos)[0]
        val = data[pos + 4:pos + 4 + vl]
        pos += 4 + vl
        items.append([key, val])
    tail = data[pos:]
    for k, v in values.items():
        kb, vb = k.encode("utf-8"), _variant_string(v)
        for it in items:
            if it[0] == kb:
                it[1] = vb
                break
        else:
            items.append([kb, vb])
    out = [b"ECFG", struct.pack("<I", len(items))]
    for kb, vb in items:
        out += [struct.pack("<I", len(kb)), kb, struct.pack("<I", len(vb)), vb]
    out.append(tail)
    return b"".join(out)


def read_project_settings(p: Pck) -> Dict[str, object]:
    """String, bool and int settings from res://project.binary."""
    e = p.find("res://project.binary")
    if not e:
        return {}
    data = p.read_entry(e)
    out: Dict[str, object] = {}
    if data[:4] != b"ECFG":
        return out
    try:
        count = struct.unpack_from("<I", data, 4)[0]
        pos = 8
        for _ in range(count):
            kl = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            key = data[pos:pos + kl].decode("utf-8", "replace")
            pos += kl
            vl = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            vb = data[pos:pos + vl]
            pos += vl
            if len(vb) < 8:
                continue
            vtype = struct.unpack_from("<I", vb, 0)[0] & 0xFFFF
            if vtype == 4:  # String
                sl = struct.unpack_from("<I", vb, 4)[0]
                out[key] = vb[8:8 + sl].decode("utf-8", "replace")
            elif vtype == 1:  # bool
                out[key] = bool(struct.unpack_from("<I", vb, 4)[0])
            elif vtype == 2:  # int (32 or 64 bit)
                wide = struct.unpack_from("<I", vb, 0)[0] & (1 << 16)
                out[key] = struct.unpack_from("<q" if wide else "<i", vb, 4)[0]
    except struct.error:
        pass
    return out


# --------------------------------------------------------------------------- input


def is_pe_or_elf(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            head = f.read(4)
    except OSError:
        return False
    return head[:2] == b"MZ" or head == b"\x7fELF"


def _inside(base: Path, target: Path) -> bool:
    try:
        return os.path.commonpath([str(base), str(target)]) == str(base)
    except ValueError:
        return False


def safe_extract_zip(zpath: Path, dest: Path) -> None:
    dest = dest.resolve()
    with zipfile.ZipFile(zpath) as zf:
        members = zf.infolist()
        total = sum(m.file_size for m in members)
        prog = Progress(total, "extracting")
        for m in members:
            name = m.filename.replace("\\", "/")
            target = (dest / name).resolve()
            if not _inside(dest, target):
                warn(f"Skipping suspicious path: {m.filename}")
                continue
            if stat.S_ISLNK(m.external_attr >> 16):
                continue
            if name.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(m) as src, open(target, "wb") as out:
                while True:
                    chunk = src.read(4 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
                    prog.update(len(chunk))
        prog.finish()


def extract_with_bsdtar(archive: Path, dest: Path) -> None:
    # The tar built into macOS (libarchive) also handles 7z, rar, cab, etc.
    r = subprocess.run(["/usr/bin/tar", "-xf", str(archive), "-C", str(dest)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise PortError(f"Failed to extract: {archive.name}\n{r.stderr.strip()}")


def extract_installer(exe: Path, dest: Path) -> bool:
    """Unpack an Inno Setup / NSIS installer. True if it was an installer and unpacking worked."""
    with open(exe, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        inno = mm.find(b"Inno Setup Setup Data") != -1
        nsis = mm.find(b"NullsoftInst") != -1
    if inno:
        tool = shutil.which("innoextract")
        if not tool:
            raise PortError(
                f"{exe.name} is an Inno Setup installer. To unpack it, install innoextract:\n"
                "      brew install innoextract\n"
                "    then run this again. (Or pass the already extracted game folder.)")
        info(f"Unpacking Inno Setup installer: {exe.name}")
        r = subprocess.run([tool, "--silent", "--output-dir", str(dest), str(exe)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise PortError(f"innoextract reported an error:\n{r.stderr.strip()}")
        return True
    if nsis:
        tool = shutil.which("7zz") or shutil.which("7z")
        if not tool:
            raise PortError(
                f"{exe.name} is an NSIS installer. To unpack it, install 7-Zip:\n"
                "      brew install sevenzip\n"
                "    then run this again. (Or pass the already extracted game folder.)")
        info(f"Unpacking NSIS installer: {exe.name}")
        r = subprocess.run([tool, "x", "-y", f"-o{dest}", str(exe)], capture_output=True, text=True)
        if r.returncode != 0:
            raise PortError(f"7-Zip reported an error:\n{r.stderr.strip()}")
        return True
    return False


def prepare_input(inp: Path, work: Path) -> Path:
    if inp.is_dir():
        return inp
    if locate_pck(inp):  # the game itself (.pck, or .exe/.x86_64 with embedded data)
        return inp
    dest = work / "input"
    dest.mkdir()
    with open(inp, "rb") as f:
        head = f.read(8)
    low = inp.name.lower()
    if head.startswith(b"PK\x03\x04") or low.endswith(".zip"):
        info(f"Extracting zip: {inp.name}")
        safe_extract_zip(inp, dest)
    elif tarfile.is_tarfile(str(inp)):
        info(f"Extracting tar: {inp.name}")
        with tarfile.open(inp) as tf:
            try:
                tf.extractall(dest, filter="data")
            except TypeError:  # old Python
                for m in tf.getmembers():
                    if not _inside(dest.resolve(), (dest / m.name).resolve()) or m.issym() or m.islnk():
                        raise PortError("Suspicious tar archive.")
                tf.extractall(dest)
    elif head.startswith(b"7z\xbc\xaf\x27\x1c") or head.startswith(b"Rar!") or low.endswith((".7z", ".rar")):
        info(f"Extracting archive: {inp.name}")
        extract_with_bsdtar(inp, dest)
    elif head[:2] == b"MZ":
        if not extract_installer(inp, dest):
            raise PortError(
                f"{inp.name} is a Windows program, but it contains no Godot game data "
                "and is not a known installer format. Pass the downloaded zip or the extracted folder.")
    else:
        raise PortError(f"Unknown input format: {inp.name}")
    return dest


@dataclass
class Candidate:
    path: Path
    start: int
    length: int
    embedded: bool


def scan_for_pcks(root: Path) -> List[Candidate]:
    files = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink())
    out = []
    for p in files:
        loc = locate_pck(p)
        if loc:
            out.append(Candidate(p, *loc))
    return out


def find_candidates(root: Path, work: Path) -> List[Candidate]:
    cands = scan_for_pcks(root)
    if cands or root.is_file():
        return cands
    # No .pck: the zip may contain an installer.
    n = 0
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink() and is_pe_or_elf(p) and p.stat().st_size > (1 << 20):
            n += 1
            d = work / f"installer{n}"
            d.mkdir()
            if extract_installer(p, d):
                cands += scan_for_pcks(d)
    if cands:
        return cands
    # Last resort: deep scan of the executables.
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink() and is_pe_or_elf(p):
            pk = deep_locate_pck(p)
            if pk:
                cands.append(Candidate(p, pk.start, pk.length, True))
    return cands


def choose_main(cands: List[Candidate]) -> Candidate:
    if not cands:
        raise PortError(
            "No Godot game data found (no .pck file or embedded data). "
            "Are you sure this is the Windows/Linux release of a Godot game?")

    def score(c: Candidate):
        sibling_exe = (not c.embedded) and any(
            q.stem == c.path.stem and q != c.path and is_pe_or_elf(q) for q in c.path.parent.iterdir())
        return (1 if sibling_exe else 0, c.length)

    main = max(cands, key=score)
    others = [c for c in cands if c is not main]
    if others:
        warn("Found several game data packs; using: " + main.path.name)
        for c in others:
            warn(f"  skipped: {c.path.name} ({hsize(c.length)})")
    return main


def find_game_exe(c: Candidate) -> Optional[Path]:
    if c.embedded:
        return c.path
    d, stem = c.path.parent, c.path.stem
    sib = [q for q in d.iterdir() if q.is_file() and q != c.path and is_pe_or_elf(q)]
    same = [q for q in sib if q.stem == stem]
    if same:
        return same[0]
    if sib:
        return max(sib, key=lambda q: q.stat().st_size)
    return None


def detect_mono(c: Candidate, exe_build_mono: bool) -> bool:
    if exe_build_mono:
        return True
    for d in c.path.parent.glob("data_*"):
        if d.is_dir() and (any(d.rglob("*.dll")) or any(d.rglob("GodotSharp*"))):
            return True
    return False


# --------------------------------------------------------------------------- version

VER_RE = re.compile(
    rb"(?<![0-9A-Za-uw-z.])([34])\.([0-9]{1,2})(?:\.([0-9]{1,2}))?\."
    rb"(stable|rc[0-9]+|beta[0-9]+|alpha[0-9]+|dev[0-9]+)((?:\.mono)?)\.([A-Za-z0-9_]{2,40})")


def detect_exe_version(exe: Path, end: Optional[int] = None) -> Dict[tuple, int]:
    hits: Dict[tuple, int] = {}
    with open(exe, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
        for m in VER_RE.finditer(mm, 0, end if end else len(mm)):
            key = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0),
                   m.group(4).decode(), bool(m.group(5)), m.group(6).decode())
            hits[key] = hits.get(key, 0) + 1
    return hits


def godot_tag(major: int, minor: int, patch: int, status: str) -> str:
    v = f"{major}.{minor}" + (f".{patch}" if patch else "")
    return f"{v}-{status}"


def godot_cfg_name(major: int, minor: int, patch: int, status: str) -> str:
    v = f"{major}.{minor}" + (f".{patch}" if patch else "")
    return f"{v}.{status}"


def parse_version_arg(s: str) -> Tuple[int, int, int, str]:
    m = re.fullmatch(r"(\d+)\.(\d+)(?:\.(\d+))?(?:[-.](stable|rc\d+|beta\d+|alpha\d+|dev\d+))?", s.strip())
    if not m:
        raise PortError(f"Invalid version: {s} (example: 4.2.1 or 4.3-rc1)")
    return int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), m.group(4) or "stable"


# --------------------------------------------------------------------------- download


class RangeUnsupported(Exception):
    pass


def _request(url: str, rng: Optional[str] = None, timeout: int = 60):
    headers = {"User-Agent": UA}
    if rng:
        headers["Range"] = rng
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout)


class HttpRangeFile(io.RawIOBase):
    """Read-only, seekable file over an HTTP resource (using Range requests)."""

    def __init__(self, url: str):
        super().__init__()
        self.url = url
        self.pos = 0
        with _request(url, "bytes=0-0") as r:
            cr = r.headers.get("Content-Range", "")
            r.read()
            m = re.match(r"bytes\s+\d+-\d+/(\d+)", cr)
            if r.status != 206 or not m:
                raise RangeUnsupported()
            self.size = int(m.group(1))

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, off, whence=io.SEEK_SET):
        if whence == io.SEEK_SET:
            self.pos = off
        elif whence == io.SEEK_CUR:
            self.pos += off
        elif whence == io.SEEK_END:
            self.pos = self.size + off
        if self.pos < 0:
            raise ValueError("negative position")
        return self.pos

    def readinto(self, b):
        if self.pos >= self.size:
            return 0
        n = min(len(b), self.size - self.pos)
        for attempt in range(5):
            try:
                with _request(self.url, f"bytes={self.pos}-{self.pos + n - 1}") as r:
                    if r.status != 206:
                        raise RangeUnsupported()
                    data = r.read()
                break
            except (urllib.error.URLError, OSError, http.client.HTTPException):
                if attempt == 4:
                    raise
                time.sleep(1 + attempt)
        k = len(data)
        b[:k] = data
        self.pos += k
        return k


def http_stream(url: str, sink: Callable[[bytes], None], label: str,
                start: Optional[int] = None, length: Optional[int] = None) -> None:
    """Resumable download. start=None: whole file; otherwise [start, start+length)."""
    got = 0
    total = length
    prog: Optional[Progress] = None
    attempts = 0
    while total is None or got < total:
        if start is not None:
            rng = f"bytes={start + got}-{start + total - 1}"
        else:
            rng = f"bytes={got}-" if got else None
        try:
            with _request(url, rng) as r:
                if rng and r.status != 206:
                    raise PortError("The server does not support resumed downloads.")
                if total is None:
                    total = int(r.headers.get("Content-Length") or 0) or None
                if prog is None:
                    prog = Progress(total, label)
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    sink(chunk)
                    got += len(chunk)
                    prog.update(len(chunk))
            if total is None:
                break
            if got < total:
                raise ConnectionError("connection closed prematurely")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            attempts += 1
            if attempts > 5:
                raise
            time.sleep(2 * attempts)
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            attempts += 1
            if attempts > 5:
                raise PortError(f"Network error: {e}")
            if prog:
                prog.finish()
            warn(f"Network error ({e}), retrying...")
            time.sleep(2 * attempts)
    if prog:
        prog.finish()


class MemberWriter:
    """Decompress a zip member's data stream (stored/deflate) with a CRC check."""

    def __init__(self, out, method: int):
        if method not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise PortError(f"Unsupported compression in the template: {method}")
        self.out = out
        self.crc = 0
        self.d = zlib.decompressobj(-15) if method == zipfile.ZIP_DEFLATED else None

    def __call__(self, chunk: bytes) -> None:
        data = self.d.decompress(chunk) if self.d else chunk
        self.crc = zlib.crc32(data, self.crc)
        self.out.write(data)

    def close(self) -> None:
        if self.d:
            rest = self.d.flush()
            self.crc = zlib.crc32(rest, self.crc)
            self.out.write(rest)


def _find_template_member(names: List[str]) -> Optional[str]:
    for want in TEMPLATE_MEMBERS:
        for n in names:
            if n.rsplit("/", 1)[-1] == want:
                return n
    return None


def download_template_member(url: str, dest: Path, work: Path) -> None:
    part = dest.with_name(dest.name + ".part")
    try:
        raw = HttpRangeFile(url)
    except RangeUnsupported:
        info("The server doesn't support partial downloads; downloading the full template package.")
        tpz = work / "templates.tpz"
        with open(tpz, "wb") as out:
            http_stream(url, out.write, "downloading templates")
        extract_template_member_local(tpz, part)
        part.replace(dest)
        return
    info(f"Template package: {hsize(raw.size)} – downloading only the macOS part.")
    with zipfile.ZipFile(io.BufferedReader(raw, buffer_size=1 << 16)) as zf:
        name = _find_template_member(zf.namelist())
        if not name:
            raise PortError("The template package has no macOS template (macos.zip).")
        zi = zf.getinfo(name)
    raw.seek(zi.header_offset)
    lh = raw.read(30)
    if lh[:4] != b"PK\x03\x04":
        raise PortError("Corrupt template package (local header).")
    nlen, xlen = struct.unpack_from("<HH", lh, 26)
    data_start = zi.header_offset + 30 + nlen + xlen
    with open(part, "wb") as out:
        w = MemberWriter(out, zi.compress_type)
        http_stream(url, w, "downloading macOS template", start=data_start, length=zi.compress_size)
        w.close()
    if (w.crc & 0xFFFFFFFF) != zi.CRC:
        part.unlink()
        raise PortError("CRC check of the downloaded template failed, please try again.")
    part.replace(dest)


def extract_template_member_local(tpz: Path, dest: Path) -> None:
    with zipfile.ZipFile(tpz) as zf:
        name = _find_template_member(zf.namelist())
        if not name:
            raise PortError(f"{tpz.name} does not contain a macOS template (macos.zip).")
        with zf.open(name) as src, open(dest, "wb") as out:
            shutil.copyfileobj(src, out, 4 << 20)


def template_from_path(p: Path, work: Path) -> Path:
    p = p.expanduser()
    if p.is_dir():
        if p.suffix == ".app" and (p / "Contents" / "MacOS").is_dir():
            return p
        for n in TEMPLATE_MEMBERS:
            if (p / n).is_file():
                return p / n
        for sub in sorted(p.rglob("*.app")):
            if (sub / "Contents" / "MacOS").is_dir():
                return sub
        raise PortError(f"No macOS template in the given folder: {p}")
    if zipfile.is_zipfile(p):
        with zipfile.ZipFile(p) as zf:
            names = zf.namelist()
        if any(".app/Contents/MacOS/" in n for n in names):
            return p
        if _find_template_member(names):
            out = work / "template.zip"
            extract_template_member_local(p, out)
            return out
    raise PortError(f"Unrecognized template: {p} (expected a .tpz, macos.zip or template folder)")


def obtain_template(tag: str, cfg_name: str, explicit: Optional[Path], work: Path) -> Path:
    if explicit:
        t = template_from_path(explicit, work)
        info(f"Local template: {t}")
        return t
    cached = CACHE_DIR / tag / "macos_template.zip"
    if cached.is_file() and zipfile.is_zipfile(cached):
        info(f"From cache: {cached}")
        return cached
    for n in TEMPLATE_MEMBERS:
        local = GODOT_LOCAL_TEMPLATES / cfg_name / n
        if local.is_file():
            info(f"Using the installed Godot's template: {local}")
            return local
    cached.parent.mkdir(parents=True, exist_ok=True)
    errors = []
    for tmpl in TEMPLATE_URLS:
        if "/godot/releases/" in tmpl and not tag.endswith("-stable"):
            continue
        url = tmpl.format(tag=tag)
        info(f"Downloading: {url}")
        try:
            download_template_member(url, cached, work)
            return cached
        except urllib.error.HTTPError as e:
            errors.append(f"{url}: HTTP {e.code}")
        except (urllib.error.URLError, OSError, zipfile.BadZipFile, http.client.HTTPException) as e:
            errors.append(f"{url}: {e}")
    raise PortError(
        f"Failed to download the Godot {tag} macOS template:\n      " + "\n      ".join(errors) +
        "\n    You can download it manually (Godot_v…_export_templates.tpz) and pass it with: --templates PATH")


# --------------------------------------------------------------------------- icon


def extract_pe_icon(exe: Path) -> Optional[Tuple[str, bytes]]:
    """The largest icon in a Windows .exe: ("png"|"ico", data)."""
    try:
        with open(exe, "rb") as f:
            def rd(off: int, n: int) -> bytes:
                f.seek(off)
                return f.read(n)

            mz = rd(0, 64)
            if mz[:2] != b"MZ":
                return None
            pe = struct.unpack_from("<I", mz, 0x3C)[0]
            if rd(pe, 4) != b"PE\0\0":
                return None
            coff = rd(pe + 4, 20)
            nsec = struct.unpack_from("<H", coff, 2)[0]
            optsz = struct.unpack_from("<H", coff, 16)[0]
            opt = rd(pe + 24, optsz)
            magic = struct.unpack_from("<H", opt, 0)[0]
            dd = {0x10B: 96, 0x20B: 112}.get(magic)
            if dd is None or optsz < dd + 24:
                return None
            res_rva = struct.unpack_from("<I", opt, dd + 16)[0]
            if not res_rva:
                return None
            secs = rd(pe + 24 + optsz, 40 * nsec)
            sections = [struct.unpack_from("<IIII", secs, 40 * i + 8) for i in range(nsec)]

            def rva2off(rva: int) -> int:
                # VirtualSize is authoritative: Godot's "pck" section has e.g. VirtualSize=8,
                # but a raw size of hundreds of MB, which would overlap the other sections.
                for vsize, va, rsize, rptr in sections:
                    if va <= rva < va + (vsize or rsize) and rva - va < rsize:
                        return rptr + rva - va
                raise ValueError("RVA")

            base = rva2off(res_rva)

            def read_dir(off: int):
                hdr = rd(off, 16)
                nn, ni = struct.unpack_from("<HH", hdr, 12)
                ents = rd(off + 16, 8 * (nn + ni))
                return [struct.unpack_from("<II", ents, 8 * i) for i in range(nn + ni)]

            def leaf(ofs: int) -> bytes:
                while ofs & 0x80000000:
                    sub = read_dir(base + (ofs & 0x7FFFFFFF))
                    if not sub:
                        raise ValueError("empty")
                    ofs = sub[0][1]
                rva, size = struct.unpack_from("<II", rd(base + ofs, 8))
                return rd(rva2off(rva), size)

            types = {n: o for n, o in read_dir(base) if not n & 0x80000000}
            if 14 not in types or 3 not in types:
                return None
            groups = read_dir(base + (types[14] & 0x7FFFFFFF))
            if not groups:
                return None
            grp = leaf(groups[0][1])
            count = struct.unpack_from("<H", grp, 4)[0]
            best = None
            for i in range(count):
                w, h, cc, _r, planes, bpp, _sz, iid = struct.unpack_from("<BBBBHHIH", grp, 6 + 14 * i)
                w, h = w or 256, h or 256
                if best is None or (w * h, bpp) > best[0]:
                    best = ((w * h, bpp), iid, w, h, cc, planes, bpp)
            if best is None:
                return None
            img = None
            for n, o in read_dir(base + (types[3] & 0x7FFFFFFF)):
                if n == best[1]:
                    img = leaf(o)
                    break
            if not img:
                return None
            if img[:8] == b"\x89PNG\r\n\x1a\n":
                return "png", img
            _, _, w, h, cc, planes, bpp = best
            ico = struct.pack("<HHH", 0, 1, 1) + struct.pack(
                "<BBBBHHII", w % 256, h % 256, cc, 0, planes, bpp, len(img), 22) + img
            return "ico", ico
    except (ValueError, struct.error, OSError):
        return None


def icon_to_png(kind: str, data: bytes, work: Path) -> Optional[Path]:
    d = work / "icon"
    d.mkdir(exist_ok=True)
    src = d / f"src.{kind}"
    src.write_bytes(data)
    png = d / "icon.png"
    r = subprocess.run(["sips", "-s", "format", "png", str(src), "--out", str(png)], capture_output=True)
    return png if r.returncode == 0 and png.exists() else None


def png_to_icns(png: Path, dest: Path) -> bool:
    r = subprocess.run(["sips", "-g", "pixelWidth", str(png)], capture_output=True, text=True)
    m = re.search(r"pixelWidth:\s*(\d+)", r.stdout)
    top = max(256, int(m.group(1)) if m else 0)  # no point in going larger than the source
    iconset = png.parent / "icon.iconset"
    shutil.rmtree(iconset, ignore_errors=True)
    iconset.mkdir()
    for px, nm in [(16, "16x16"), (32, "16x16@2x"), (32, "32x32"), (64, "32x32@2x"),
                   (128, "128x128"), (256, "128x128@2x"), (256, "256x256"),
                   (512, "256x256@2x"), (512, "512x512"), (1024, "512x512@2x")]:
        if px > top:
            continue
        r = subprocess.run(["sips", "-z", str(px), str(px), str(png), "--out",
                            str(iconset / f"icon_{nm}.png")], capture_output=True)
        if r.returncode:
            return False
    r = subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(dest)], capture_output=True)
    return r.returncode == 0 and dest.exists()


# Turns Buckshot Roulette's round (shell base) icon into a macOS-style icon: rounded square, black
# background, brass rim, shadows. The icon is pixel art, so it is upscaled with crisp edges.
# Uses the AppKit / Core Image drawing built into macOS (osascript, JavaScript), so nothing has to be
# installed, and the tool contains no image from the game: the icon is always built from the .exe.
ICON_STYLE_JS = r'''
ObjC.import('AppKit');
ObjC.import('CoreImage');

function num(v) { return $.NSNumber.numberWithDouble(v); }
function rgba(r, g, b, a) { return $.NSColor.colorWithSRGBRedGreenBlueAlpha(r / 255, g / 255, b / 255, a); }
function circle(cx, cy, d) { return $.NSBezierPath.bezierPathWithOvalInRect($.NSMakeRect(cx - d / 2, cy - d / 2, d, d)); }
function filt(name, img, params) {
  var f = $.CIFilter.filterWithName(name);
  f.setValueForKey(img, 'inputImage');
  for (var k in params) f.setValueForKey(num(params[k]), k);
  return f.outputImage;
}

function run(argv) {
  var inp = argv[0], out = argv[1];
  var S = 1024, C = 512;
  var D = 668;          // diameter of the game icon disc
  var RING = 24;        // width of the metal rim

  // ---- source: upscale, slight contrast/saturation boost
  var src = $.CIImage.imageWithContentsOfURL($.NSURL.fileURLWithPath(inp));
  if (!src || src.isNil()) throw new Error('cannot read: ' + inp);
  var sw = src.extent.size.width, sh = src.extent.size.height;
  // The game icon is pixel art: first a crisp (nearest-neighbour) integer upscale,
  // then Lanczos to the final size. This keeps the pixels sharp instead of blurry.
  var k = Math.max(1, Math.ceil(D / Math.min(sw, sh)));
  var t = $.NSAffineTransform.transform; t.scaleBy(k);
  var af = $.CIFilter.filterWithName('CIAffineTransform');
  af.setValueForKey(src.imageBySamplingNearest, 'inputImage'); af.setValueForKey(t, 'inputTransform');
  var img = filt('CILanczosScaleTransform', af.outputImage, { inputScale: D / (Math.min(sw, sh) * k), inputAspectRatio: 1 });
  img = filt('CIColorControls', img, { inputSaturation: 1.10, inputContrast: 1.06, inputBrightness: 0.0 });
  var ext = img.extent;
  var cictx = $.CIContext.contextWithOptions($());
  var cg = cictx.createCGImageFromRect(img, ext);
  var disc = $.NSImage.alloc.initWithCGImageSize(cg, $.NSMakeSize(ext.size.width, ext.size.height));

  // ---- canvas
  var rep = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
    null, S, S, 8, 4, true, false, $.NSDeviceRGBColorSpace, 0, 0);
  var g = $.NSGraphicsContext.graphicsContextWithBitmapImageRep(rep);
  $.NSGraphicsContext.saveGraphicsState;
  $.NSGraphicsContext.setCurrentContext(g);
  g.imageInterpolation = $.NSImageInterpolationHigh;

  var body = $.NSBezierPath.bezierPathWithRoundedRectXRadiusYRadius($.NSMakeRect(100, 100, 824, 824), 185, 185);

  // icon drop shadow
  $.NSGraphicsContext.saveGraphicsState;
  var sh1 = $.NSShadow.alloc.init;
  sh1.shadowOffset = $.NSMakeSize(0, -12); sh1.shadowBlurRadius = 24; sh1.shadowColor = rgba(0, 0, 0, 0.4); sh1.set;
  rgba(0, 0, 0, 1).setFill; body.fill;
  $.NSGraphicsContext.restoreGraphicsState;

  $.NSGraphicsContext.saveGraphicsState;
  body.addClip;
  // background: black, very slightly lighter in the middle
  var bg = $.NSGradient.alloc.initWithColors($([rgba(20, 20, 20, 1), rgba(8, 8, 8, 1), rgba(0, 0, 0, 1)]));
  bg.drawFromCenterRadiusToCenterRadiusOptions($.NSMakePoint(C, C + 40), 0, $.NSMakePoint(C, C), 640, 0);
  // lamp light from above
  var lamp = $.NSGradient.alloc.initWithStartingColorEndingColor(rgba(255, 255, 255, 0.07), rgba(255, 255, 255, 0));
  lamp.drawFromCenterRadiusToCenterRadiusOptions($.NSMakePoint(C, 930), 0, $.NSMakePoint(C, 930), 520, 0);

  // disc drop shadow
  $.NSGraphicsContext.saveGraphicsState;
  var sh2 = $.NSShadow.alloc.init;
  sh2.shadowOffset = $.NSMakeSize(0, -22); sh2.shadowBlurRadius = 38; sh2.shadowColor = rgba(0, 0, 0, 0.85); sh2.set;
  rgba(0, 0, 0, 1).setFill; circle(C, C, D + 2 * RING).fill;
  $.NSGraphicsContext.restoreGraphicsState;

  // metal rim (brass, angled light) + inner groove
  var ring = $.NSGradient.alloc.initWithColors($([rgba(255, 244, 205, 1), rgba(200, 160, 80, 1), rgba(110, 78, 28, 1), rgba(40, 26, 8, 1), rgba(150, 112, 50, 1)]));
  ring.drawInBezierPathAngle(circle(C, C, D + 2 * RING), -60);
  var ringIn = $.NSGradient.alloc.initWithColors($([rgba(30, 20, 6, 1), rgba(120, 88, 36, 1), rgba(250, 230, 170, 1)]));
  ringIn.drawInBezierPathAngle(circle(C, C, D + 12), -60);
  rgba(0, 0, 0, 0.85).setFill; circle(C, C, D + 4).fill;

  // the game's own icon, clipped to a circle
  $.NSGraphicsContext.saveGraphicsState;
  circle(C, C, D).addClip;
  disc.drawInRectFromRectOperationFraction($.NSMakeRect(C - D / 2, C - D / 2, D, D), $.NSZeroRect, $.NSCompositingOperationSourceOver, 1);
  // dome effect: darker towards the edges
  var dome = $.NSGradient.alloc.initWithColors($([rgba(0, 0, 0, 0), rgba(0, 0, 0, 0), rgba(0, 0, 0, 0.18), rgba(0, 0, 0, 0.6)]));
  dome.drawFromCenterRadiusToCenterRadiusOptions($.NSMakePoint(C, C), 0, $.NSMakePoint(C, C), D / 2, 0);
  // specular highlight, top left
  var spec = $.NSGradient.alloc.initWithStartingColorEndingColor(rgba(255, 250, 235, 0.30), rgba(255, 250, 235, 0));
  spec.drawFromCenterRadiusToCenterRadiusOptions($.NSMakePoint(C - 150, C + 170), 0, $.NSMakePoint(C - 150, C + 170), 300, 0);
  $.NSGraphicsContext.restoreGraphicsState;
  // thin bright edge around the disc
  var edge = circle(C, C, D - 2); edge.lineWidth = 2; rgba(255, 240, 200, 0.22).setStroke; edge.stroke;

  // vignette towards the corners
  var vig = $.NSGradient.alloc.initWithColors($([rgba(0, 0, 0, 0), rgba(0, 0, 0, 0), rgba(0, 0, 0, 0.55)]));
  vig.drawFromCenterRadiusToCenterRadiusOptions($.NSMakePoint(C, C), 0, $.NSMakePoint(C, C), 600, 0);
  $.NSGraphicsContext.restoreGraphicsState;

  // subtle light rim along the icon edge
  var rim = $.NSBezierPath.bezierPathWithRoundedRectXRadiusYRadius($.NSMakeRect(101.5, 101.5, 821, 821), 183.5, 183.5);
  rim.lineWidth = 3; rgba(255, 255, 255, 0.10).setStroke; rim.stroke;

  $.NSGraphicsContext.restoreGraphicsState;
  var png = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $());
  if (!png.writeToFileAtomically(out, true)) throw new Error('cannot write: ' + out);
  return 'ok';
}
'''


def style_round_icon(png: Path, dest: Path, work: Path) -> bool:
    js = work / "icon_style.js"
    js.write_text(ICON_STYLE_JS, encoding="utf-8")
    try:
        r = subprocess.run(["osascript", "-l", "JavaScript", str(js), str(png), str(dest)],
                           capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and dest.exists()


# --------------------------------------------------------------------------- .app


def render_info_plist(template_plist: Path, values: Dict[str, str], overrides: Dict[str, object]) -> dict:
    d: dict = {}
    try:
        txt = template_plist.read_text("utf-8")
        txt = txt.replace("$highres", "<true/>")
        txt = re.sub(r"\$([a-z_][a-z0-9_]*)", lambda m: xml_escape(values.get(m.group(1), "")), txt)
        d = plistlib.loads(txt.encode("utf-8"))
    except Exception:
        d = {}
    for k in list(d):
        v = d[k]
        if (isinstance(v, str) and not v and k != "CFBundleSignature") or \
                (isinstance(v, dict) and any(isinstance(x, str) and not x for x in v.values())):
            del d[k]
    d.setdefault("CFBundleDevelopmentRegion", "en")
    d.setdefault("CFBundleInfoDictionaryVersion", "6.0")
    d.setdefault("LSMinimumSystemVersion", values.get("min_version", "10.13"))
    d.setdefault("NSPrincipalClass", "NSApplication")
    d.update(overrides)
    return d


def app_is_running(app: Path) -> bool:
    exe_dir = str(app.resolve() / "Contents" / "MacOS") + "/"
    r = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True)
    return any(line.startswith(exe_dir) for line in r.stdout.splitlines())


def is_our_app(app: Path) -> bool:
    try:
        with open(app / "Contents" / "Info.plist", "rb") as f:
            plist = plistlib.load(f)
        return any(plist.get(k) for k in (MARKER_KEY,) + LEGACY_MARKER_KEYS)
    except Exception:
        return False


def build_app(template: Path, out_app: Path, exe_name: str, plist_values: Dict[str, str],
              plist_overrides: Dict[str, object], use_debug: bool, work: Path) -> Path:
    if template.is_dir():
        src_app = template
    else:
        tdir = work / "template"
        tdir.mkdir()
        r = subprocess.run(["ditto", "-x", "-k", str(template), str(tdir)], capture_output=True, text=True)
        if r.returncode:
            raise PortError(f"Failed to extract the template: {r.stderr.strip()}")
        apps = sorted(p for p in tdir.rglob("*.app") if (p / "Contents" / "MacOS").is_dir())
        if not apps:
            raise PortError("The template contains no .app bundle.")
        src_app = apps[0]
    shutil.copytree(src_app, out_app, symlinks=True)
    shutil.rmtree(out_app / "Contents" / "_CodeSignature", ignore_errors=True)

    macos = out_app / "Contents" / "MacOS"
    bins = sorted(p for p in macos.iterdir() if p.is_file())
    want = "debug" if use_debug else "release"
    chosen = [p for p in bins if want in p.name.lower()] or bins
    if not chosen:
        raise PortError("The template contains no executable.")
    main_bin = chosen[0]
    for p in bins:
        if p != main_bin:
            p.unlink()
    target = macos / exe_name
    main_bin.rename(target)
    target.chmod(0o755)

    plist_path = out_app / "Contents" / "Info.plist"
    plist = render_info_plist(plist_path, plist_values, plist_overrides)
    with open(plist_path, "wb") as f:
        plistlib.dump(plist, f)
    (out_app / "Contents" / "PkgInfo").write_text("APPL????")
    (out_app / "Contents" / "Resources").mkdir(exist_ok=True)
    return target


def adhoc_sign(app: Path) -> bool:
    subprocess.run(["xattr", "-cr", str(app)], capture_output=True)
    r = subprocess.run(["codesign", "--force", "--deep", "--sign", "-", "--timestamp=none", str(app)],
                       capture_output=True, text=True)
    if r.returncode:
        warn("Ad-hoc signing failed: " + r.stderr.strip())
        return False
    v = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], capture_output=True, text=True)
    if v.returncode:
        warn("Signature verification: " + v.stderr.strip())
        return False
    return True


def sanitize_name(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9 _\-]+", "", name).strip()
    return re.sub(r"\s+", " ", s) or "Game"


LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework"
              "/Support/lsregister")


def refresh_app_icon(app: Path) -> None:
    """Make Finder and the Dock show the new icon after a rebuild.

    The bundle folder is copied from the Godot template together with its old date, and macOS caches
    app icons by path and date: a rebuilt app at the same place would keep the cached (Godot) icon.
    """
    os.utime(app)
    if os.path.exists(LSREGISTER):
        subprocess.run([LSREGISTER, "-f", str(app)], capture_output=True)


# --------------------------------------------------------------------------- installer disk image (.dmg)

DMG_MARKER_XATTR = f"local.{TOOL}.generated"
DMG_SIZE = (660, 400)             # content area of the installer window, in points
DMG_WINDOW_ORIGIN = (200, 280)    # from the bottom left of the screen
DMG_TITLEBAR = 32                 # Finder's window bounds include the title bar
DMG_BLEED = 16                    # extra background at the bottom, for shorter title bars
DMG_ICON_SIZE = 128
DMG_ICON_Y = 180                  # icon centres, measured from the top of the window
DMG_APP_X, DMG_APPS_X = 165, 495
DMG_CAPTION_Y = 335
HFS_EPOCH_OFFSET = 2082844800     # seconds from 1904-01-01 (HFS dates) to 1970-01-01 (Unix)


def _ds_record(name: str, code: bytes, kind: bytes, value) -> bytes:
    n = name.encode("utf-16-be")
    out = struct.pack(">I", len(n) // 2) + n + code + kind
    if kind == b"blob":
        return out + struct.pack(">I", len(value)) + value
    if kind == b"long":
        return out + struct.pack(">I", value)
    if kind == b"type":
        return out + value
    if kind == b"bool":
        return out + (b"\1" if value else b"\0")
    raise ValueError(f"unsupported .DS_Store value type: {kind!r}")


def build_ds_store(records: List[Tuple[str, bytes, bytes, object]]) -> bytes:
    """A Finder .DS_Store file holding the given (file name, code, type, value) records.

    The format is a B-tree stored in a buddy-allocated file. A handful of records fit in a single
    leaf node, so the file always has three blocks: the allocator's root block, the B-tree header
    ("DSDB") and the leaf.
    """
    page = 4096
    recs = sorted(records, key=lambda r: (r[0].lower(), r[1]))
    leaf = struct.pack(">II", 0, len(recs)) + b"".join(_ds_record(*r) for r in recs)
    if len(leaf) > page:
        raise ValueError(".DS_Store records do not fit in one B-tree node")

    # Buddy allocator over a 2 GiB address space. The 32-byte file header sits at address 0;
    # every other power-of-two block starts out free. A block's address is offset | log2(size).
    free: List[List[int]] = [[] for _ in range(32)]
    for w in range(5, 31):
        free[w].append(1 << w)

    def alloc(size: int) -> int:
        width = max(5, (size - 1).bit_length())
        w = width
        while not free[w]:
            w += 1
        while w > width:
            off = free[w].pop(0)
            w -= 1
            free[w] = sorted(free[w] + [off, off + (1 << w)])
        return free[width].pop(0) | width

    def root_block(offsets: List[int]) -> bytes:
        b = struct.pack(">II", len(offsets), 0) + struct.pack(f">{len(offsets)}I", *offsets)
        b += b"\0" * (4 * (-len(offsets) % 256))
        b += struct.pack(">IB4sI", 1, 4, b"DSDB", 1)  # table of contents: DSDB is block 1
        for fl in free:
            b += struct.pack(f">I{len(fl)}I", len(fl), *fl)
        return b

    header_addr = alloc(20)
    leaf_addr = alloc(page)
    root_addr = alloc(len(root_block([0, 0, 0])))
    offsets = [root_addr, header_addr, leaf_addr]  # block numbers 0, 1, 2
    root = root_block(offsets)
    if len(root) > 1 << (root_addr & 31):
        raise ValueError(".DS_Store root block overflow")

    def span(addr: int) -> Tuple[int, int]:
        return addr & ~31, 1 << (addr & 31)

    buf = bytearray(4 + max(sum(span(a)) for a in offsets))
    roff, rsize = span(root_addr)
    buf[:36] = struct.pack(">I4sIII16s", 1, b"Bud1", roff, rsize, roff,
                           bytes.fromhex("0000100c000000870000200b00000000"))
    for addr, data in [(root_addr, root),
                       (header_addr, struct.pack(">IIIII", 2, 0, len(recs), 1, page)),
                       (leaf_addr, leaf)]:
        off = span(addr)[0] + 4  # allocator addresses don't count the file's first 4 bytes
        buf[off:off + len(data)] = data
    return bytes(buf)


def alias_record(volume_name: str, volume_created: float, mount_point: str, rel_path: str,
                 file_id: int, parent_id: int, folder_ids: List[int], created: float) -> bytes:
    """A classic (version 2) Alias Manager record pointing at a file on a volume.

    Finder stores a folder's background picture this way. Dates are Unix timestamps; the ids are
    the HFS+ catalog node ids (inode numbers) of the file, its folder and the folders on its path.
    """
    parts = rel_path.strip("/").split("/")
    fname = parts[-1]
    folder = parts[-2] if len(parts) > 1 else volume_name
    vdate = volume_created + HFS_EPOCH_OFFSET
    cdate = created + HFS_EPOCH_OFFSET

    def carbon(s: str) -> bytes:
        return s.replace(":", "/").encode("utf-8")

    def tag(t: int, data: bytes) -> bytes:
        return struct.pack(">hH", t, len(data)) + data + (b"\0" if len(data) & 1 else b"")

    def utf16(t: int, s: str) -> bytes:
        u = s.replace(":", "/").encode("utf-16-be")
        return struct.pack(">hHH", t, len(u) + 2, len(u) // 2) + u

    body = struct.pack(">h28pI2shI64pII4s4shhI2s10s",
                       0,                               # kind: file
                       carbon(volume_name), int(vdate), b"H+", 0,  # volume, fixed disk
                       parent_id, carbon(fname), file_id, int(cdate),
                       b"\0" * 4, b"\0" * 4,            # creator, type
                       -1, -1, 0, b"\0\0", b"\0" * 10)
    body += tag(0, carbon(folder))
    body += struct.pack(">hHQhHQ", 16, 8, int(vdate * 65536), 17, 8, int(cdate * 65536))
    if folder_ids:
        body += tag(1, struct.pack(f">{len(folder_ids)}I", *folder_ids))
    body += tag(2, carbon(volume_name) + b":" + b":".join(carbon(p) for p in parts))
    body += utf16(14, fname) + utf16(15, volume_name)
    body += tag(18, ("/" + "/".join(parts)).encode("utf-8"))
    body += tag(19, mount_point.encode("utf-8"))
    body += struct.pack(">hH", -1, 0)
    return struct.pack(">4sHh", b"\0" * 4, 8 + len(body), 2) + body


def make_alias(target: Path, mount: Path, volume_name: str) -> bytes:
    rel = target.relative_to(mount)
    folder_ids = [os.stat(mount / p).st_ino for p in rel.parents if str(p) != "."]  # innermost first
    st = os.stat(target)
    return alias_record(volume_name, os.stat(mount).st_birthtime, str(mount), str(rel),
                        st.st_ino, os.stat(target.parent).st_ino, folder_ids, st.st_birthtime)


def dmg_ds_store(app_name: str, background_alias: Optional[bytes]) -> bytes:
    """Finder layout of the installer window: no toolbar or sidebar, large icons, the game on the
    left, the Applications folder on the right, and the background picture with the arrow."""
    w, h = DMG_SIZE
    x, y = DMG_WINDOW_ORIGIN
    bwsp = {
        "WindowBounds": "{{%d, %d}, {%d, %d}}" % (x, y, w, h + DMG_TITLEBAR),
        "ShowToolbar": False, "ShowStatusBar": False, "ShowPathbar": False, "ShowTabView": False,
        "ShowSidebar": False, "ContainerShowSidebar": False, "PreviewPaneVisibility": False,
        "SidebarWidth": 0,
    }
    icvp = {
        "viewOptionsVersion": 1, "arrangeBy": "none", "iconSize": float(DMG_ICON_SIZE),
        "textSize": 13.0, "labelOnBottom": True, "showIconPreview": True, "showItemInfo": False,
        "gridSpacing": 100.0, "gridOffsetX": 0.0, "gridOffsetY": 0.0,
        "scrollPositionX": 0.0, "scrollPositionY": 0.0,
        "backgroundType": 0, "backgroundColorRed": 1.0, "backgroundColorGreen": 1.0,
        "backgroundColorBlue": 1.0,
    }
    if background_alias:
        icvp["backgroundType"] = 2
        icvp["backgroundImageAlias"] = background_alias

    def bplist(d: dict) -> bytes:
        return plistlib.dumps(d, fmt=plistlib.FMT_BINARY)

    def iloc(px: int, py: int) -> bytes:
        return struct.pack(">IIII", px, py, 0xFFFFFFFF, 0xFFFF0000)

    return build_ds_store([
        (".", b"bwsp", b"blob", bplist(bwsp)),
        (".", b"icvp", b"blob", bplist(icvp)),
        (".", b"vSrn", b"long", 1),
        (".", b"vstl", b"type", b"icnv"),
        (app_name, b"Iloc", b"blob", iloc(DMG_APP_X, DMG_ICON_Y)),
        ("Applications", b"Iloc", b"blob", iloc(DMG_APPS_X, DMG_ICON_Y)),
    ])


# Background of the installer window: a soft gradient, an arrow from the game to the Applications
# folder and a one-line instruction. Finder draws the icon labels in black (light mode) or white
# (dark mode), so the picture follows the appearance the Mac is using when the image is built.
DMG_BACKGROUND_JS = r'''
ObjC.import('AppKit');

function rgba(r, g, b, a) { return $.NSColor.colorWithSRGBRedGreenBlueAlpha(r / 255, g / 255, b / 255, a); }

function run(argv) {
  var out = argv[0], W = +argv[1], H = +argv[2], s = +argv[3], dark = argv[4] === '1', caption = argv[5];
  // Finder measures from the top of the window, AppKit from the bottom.
  var x0 = +argv[6], x1 = +argv[7], y = H - +argv[8], capY = H - +argv[9];

  var rep = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
    null, W * s, H * s, 8, 4, true, false, $.NSDeviceRGBColorSpace, 0, 0);
  var g = $.NSGraphicsContext.graphicsContextWithBitmapImageRep(rep);
  $.NSGraphicsContext.saveGraphicsState;
  $.NSGraphicsContext.setCurrentContext(g);
  var t = $.NSAffineTransform.transform; t.scaleBy(s); t.concat;

  var top = dark ? rgba(46, 46, 50, 1) : rgba(252, 252, 253, 1);
  var bottom = dark ? rgba(26, 26, 29, 1) : rgba(229, 229, 234, 1);
  $.NSGradient.alloc.initWithStartingColorEndingColor(bottom, top).drawInRectAngle($.NSMakeRect(0, 0, W, H), 90);
  var glow = $.NSGradient.alloc.initWithStartingColorEndingColor(
    dark ? rgba(255, 255, 255, 0.05) : rgba(255, 255, 255, 0.7), rgba(255, 255, 255, 0));
  glow.drawFromCenterRadiusToCenterRadiusOptions($.NSMakePoint(W / 2, y), 0, $.NSMakePoint(W / 2, y), W * 0.45, 0);

  // arrow in a gentle arc, from the game towards the Applications folder
  var ink = dark ? rgba(255, 255, 255, 0.45) : rgba(0, 0, 0, 0.30);
  ink.setStroke;
  var lift = 14, third = (x1 - x0) / 3;
  var arc = $.NSBezierPath.bezierPath;
  arc.moveToPoint($.NSMakePoint(x0, y));
  arc.curveToPointControlPoint1ControlPoint2($.NSMakePoint(x1, y),
    $.NSMakePoint(x0 + third, y + lift), $.NSMakePoint(x1 - third, y + lift));
  // the head is part of the same path, so the translucent strokes don't darken where they meet
  var dir = Math.atan2(-lift, third), L = 17, spread = 0.65;
  arc.moveToPoint($.NSMakePoint(x1 - L * Math.cos(dir - spread), y - L * Math.sin(dir - spread)));
  arc.lineToPoint($.NSMakePoint(x1, y));
  arc.lineToPoint($.NSMakePoint(x1 - L * Math.cos(dir + spread), y - L * Math.sin(dir + spread)));
  arc.lineWidth = 5; arc.lineCapStyle = 1; arc.lineJoinStyle = 1; arc.stroke;

  var font = $.NSFont.systemFontOfSizeWeight(13, 0.23);
  var color = dark ? rgba(255, 255, 255, 0.62) : rgba(0, 0, 0, 0.55);
  var attrs = $.NSDictionary.dictionaryWithObjectsForKeys($([font, color]),
    $([$.NSFontAttributeName, $.NSForegroundColorAttributeName]));
  var str = $(caption);
  var size = str.sizeWithAttributes(attrs);
  str.drawAtPointWithAttributes($.NSMakePoint((W - size.width) / 2, capY - size.height / 2), attrs);

  $.NSGraphicsContext.restoreGraphicsState;
  rep.size = $.NSMakeSize(W, H);
  var png = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $());
  if (!png.writeToFileAtomically(out, true)) throw new Error('cannot write: ' + out);
  return 'ok';
}
'''

SET_FILE_ICON_JS = r'''
ObjC.import('AppKit');
function run(argv) {
  var img = $.NSImage.alloc.initWithContentsOfFile(argv[0]);
  if (!img || img.isNil()) throw new Error('cannot read: ' + argv[0]);
  if (!$.NSWorkspace.sharedWorkspace.setIconForFileOptions(img, argv[1], 0)) throw new Error('setIcon failed');
  return 'ok';
}
'''


def _osascript_js(script: str, args: List[str], work: Path, name: str) -> bool:
    js = work / name
    js.write_text(script, encoding="utf-8")
    try:
        r = subprocess.run(["osascript", "-l", "JavaScript", str(js), *args],
                           capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def render_dmg_background(dest: Path, caption: str, work: Path) -> bool:
    """Draws the window background at 1x and 2x (Retina) and combines them into one TIFF."""
    dark = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                          capture_output=True, text=True).stdout.strip() == "Dark"
    w, h = DMG_SIZE[0], DMG_SIZE[1] + DMG_BLEED
    pngs = []
    for scale in (1, 2):
        png = work / f"dmg_background@{scale}x.png"
        ok = _osascript_js(DMG_BACKGROUND_JS, [
            str(png), str(w), str(h), str(scale), "1" if dark else "0", caption,
            str(DMG_APP_X + 88), str(DMG_APPS_X - 88), str(DMG_ICON_Y), str(DMG_CAPTION_Y)],
            work, "dmg_background.js")
        if not ok or not png.exists():
            return False
        pngs.append(str(png))
    r = subprocess.run(["tiffutil", "-cathidpicheck", *pngs, "-out", str(dest)], capture_output=True)
    return r.returncode == 0 and dest.exists()


def _hdiutil(*args: str) -> subprocess.CompletedProcess:
    r = subprocess.run(["hdiutil", *args], capture_output=True)
    if r.returncode:
        msg = (r.stderr or r.stdout).decode("utf-8", "replace").strip()
        raise PortError(f"hdiutil {args[0]} failed: {msg}")
    return r


def attach_image(image: Path, *options: str) -> Path:
    r = _hdiutil("attach", "-plist", "-noverify", "-noautoopen", *options, str(image))
    for e in plistlib.loads(r.stdout).get("system-entities", []):
        if e.get("mount-point"):
            return Path(e["mount-point"])
    raise PortError(f"The disk image was attached, but no volume was mounted: {image}")


def detach_image(mount: Path) -> bool:
    for attempt in range(6):  # Spotlight or Finder may hold the volume for a moment
        cmd = ["diskutil", "eject", str(mount)] if attempt < 4 else ["hdiutil", "detach", "-force", str(mount)]
        if subprocess.run(cmd, capture_output=True).returncode == 0:
            return True
        time.sleep(1)
    return False


def image_mounts(image: Path) -> List[Path]:
    """Where the given disk image file is currently mounted."""
    r = subprocess.run(["hdiutil", "info", "-plist"], capture_output=True)
    try:
        images = plistlib.loads(r.stdout).get("images", [])
    except Exception:
        return []
    want = os.path.realpath(image)
    return [Path(e["mount-point"]) for img in images
            if os.path.realpath(img.get("image-path", "")) == want
            for e in img.get("system-entities", []) if e.get("mount-point")]


def is_our_dmg(path: Path) -> bool:
    return subprocess.run(["xattr", "-p", DMG_MARKER_XATTR, str(path)], capture_output=True).returncode == 0


def _tree_size(p: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(p):
        for f in files:
            total += os.lstat(os.path.join(root, f)).st_size
    return total


def make_dmg(app: Path, dest: Path, volume_name: str, icns: Optional[Path], work: Path) -> None:
    """Builds the classic drag-to-install disk image: the app, a link to /Applications, a background
    with an arrow, and the window layout, all on a compressed, read-only HFS+ volume."""
    rw = work / "installer-rw.dmg"
    size_mb = int(_tree_size(app) * 1.08 / 2**20) + 40
    _hdiutil("create", "-size", f"{size_mb}m", "-fs", "HFS+", "-volname", volume_name, "-ov", str(rw))
    mnt_root = work / "mnt"
    mnt_root.mkdir(exist_ok=True)
    mount = attach_image(rw, "-readwrite", "-nobrowse", "-mountrandom", str(mnt_root))
    try:
        r = subprocess.run(["ditto", str(app), str(mount / app.name)], capture_output=True, text=True)
        if r.returncode:
            raise PortError(f"Copying the app into the disk image failed: {r.stderr.strip()}")
        os.symlink("/Applications", mount / "Applications")
        (mount / ".metadata_never_index").touch()  # keep Spotlight from indexing the image

        bg = mount / ".background" / "background.tiff"
        bg.parent.mkdir()
        alias = None
        if render_dmg_background(bg, f"Drag {volume_name} into the Applications folder", work):
            alias = make_alias(bg, mount, volume_name)
        else:
            warn("Could not draw the installer window's background; the window will be plain.")
        (mount / ".DS_Store").write_bytes(dmg_ds_store(app.name, alias))

        if icns and icns.exists():  # volume icon: the game's icon
            shutil.copyfile(icns, mount / ".VolumeIcon.icns")
            subprocess.run(["xattr", "-wx", "com.apple.FinderInfo",
                            "0000000000000000040000000000000000000000000000000000000000000000",
                            str(mount)], capture_output=True)
    finally:
        detached = detach_image(mount)
    if not detached:
        raise PortError(f"Could not eject the temporary disk image at {mount}")

    final = work / "installer.dmg"
    _hdiutil("convert", str(rw), "-format", "UDZO", "-imagekey", "zlib-level=6", "-ov", "-o", str(final))
    rw.unlink()

    for m in image_mounts(dest):  # an earlier build of this image is still open
        if not detach_image(m):
            raise PortError(f"The previous {dest.name} is still open at {m}. Quit the game if it is running "
                            "from there, eject the disk image and run the converter again.")
    if dest.exists():
        info(f"Replacing previous disk image: {dest}")
        dest.unlink()
    shutil.move(str(final), str(dest))
    subprocess.run(["xattr", "-w", DMG_MARKER_XATTR, "1", str(dest)], capture_output=True)
    if icns and icns.exists():
        _osascript_js(SET_FILE_ICON_JS, [str(icns), str(dest)], work, "set_icon.js")
    info(f"Installer disk image: {dest.name}, {hsize(dest.stat().st_size)}")


def open_dmg(dmg: Path) -> None:
    """Mounts the disk image and shows its installer window, as double-clicking it would."""
    for m in image_mounts(dmg):
        detach_image(m)
    try:
        mount = attach_image(dmg)
    except PortError as e:
        warn(str(e))
        subprocess.run(["open", str(dmg)])
        return
    subprocess.run(["open", str(mount)])


# --------------------------------------------------------------------------- display


FIT_SCRIPT_PATH = "res://buckshot2mac_fit.gd"
FIT_AUTOLOAD_KEY = "autoload/Buckshot2MacFit"
# Godot 4 GDScript. In fill mode (stretch aspect = expand) the canvas is larger than the game's
# base size, so fixed-size full-screen layers (e.g. fade-to-black) would no longer cover all of it:
# this script stretches them to the screen edges, keeping any existing overhang.
FIT_SCRIPT = """extends Node
## buckshot2mac: in fill mode, extends the game's fixed-size full-screen overlay layers
## (e.g. fade-to-black) to cover the whole visible area.

const BASE := Vector2(%(w)d.0, %(h)d.0)
const TOL := 4.0
var _tracked := []

func _enter_tree() -> void:
\tget_tree().node_added.connect(_on_node_added)
\tget_tree().root.size_changed.connect(_refit_all, CONNECT_DEFERRED)
\t_scan.call_deferred(get_tree().root)

func _scan(n: Node) -> void:
\tfor c in n.get_children():
\t\t_on_node_added(c)
\t\t_scan(c)

func _on_node_added(n: Node) -> void:
\tif n is ColorRect or n is Panel or n is TextureRect or n is NinePatchRect:
\t\t_consider.call_deferred(n)

# An image only goes full screen if its edge is opaque (e.g. a black loading screen);
# text overlays with transparent edges stay where they are, together with their buttons.
var _edge_cache := {}

func _edges_cover(t: Texture2D) -> bool:
\tif t == null:
\t\treturn false
\tif t is ViewportTexture:
\t\treturn true
\tvar key := t.get_rid()
\tif _edge_cache.has(key):
\t\treturn _edge_cache[key]
\tvar res := false
\tvar img := t.get_image()
\tif img != null and not img.is_empty():
\t\tif img.is_compressed():
\t\t\timg = img.duplicate() as Image
\t\t\timg.decompress()
\t\tres = img.detect_alpha() == Image.ALPHA_NONE or _edge_opaque(img, true) or _edge_opaque(img, false)
\t_edge_cache[key] = res
\treturn res

func _edge_opaque(img: Image, bottom: bool) -> bool:
\tvar w := img.get_width()
\tvar h := img.get_height()
\tvar hits := 0
\tfor i in 64:
\t\tvar px: Color
\t\tif bottom:
\t\t\tpx = img.get_pixel(clampi(int((i + 0.5) * w / 64.0), 0, w - 1), h - 1)
\t\telse:
\t\t\tpx = img.get_pixel(w - 1, clampi(int((i + 0.5) * h / 64.0), 0, h - 1))
\t\tif px.a > 0.5:
\t\t\thits += 1
\treturn hits * 10 >= 64

func _consider(c: Control) -> void:
\tif not is_instance_valid(c) or not c.is_inside_tree() or c.has_meta("buckshot2mac_size"):
\t\treturn
\tif c.get_viewport() != get_tree().root or c.get_parent() is Container:
\t\treturn
\tif c.anchor_left != 0.0 or c.anchor_top != 0.0 or c.anchor_right != 0.0 or c.anchor_bottom != 0.0:
\t\treturn
\t# The rectangle it covers on screen (including scaling and parent transforms).
\tvar r := c.get_global_rect()
\tif r.position.x > TOL or r.position.y > TOL or r.end.x < BASE.x - TOL or r.end.y < BASE.y - TOL:
\t\treturn
\tif r.size.x > BASE.x * 3.0 or r.size.y > BASE.y * 3.0:
\t\treturn
\tvar v := get_tree().root.get_visible_rect()
\tif r.end.x >= v.end.x - TOL and r.end.y >= v.end.y - TOL:
\t\treturn
\tvar tr := c as TextureRect
\tif tr != null:
\t\tif not _edges_cover(tr.texture):
\t\t\treturn
\t\t# Cover proportionally so the image (e.g. the loading ring) is not stretched.
\t\tif tr.stretch_mode == TextureRect.STRETCH_SCALE:
\t\t\ttr.stretch_mode = TextureRect.STRETCH_KEEP_ASPECT_COVERED
\tc.set_meta("buckshot2mac_size", c.size)
\t_tracked.append(c)
\t_refit(c)
\tprint("[buckshot2mac] fit: ", c.get_path())

func _refit_all() -> void:
\tfor c in _tracked.duplicate():
\t\tif is_instance_valid(c):
\t\t\t_refit(c)
\t\telse:
\t\t\t_tracked.erase(c)

func _refit(c: Control) -> void:
\tvar orig: Vector2 = c.get_meta("buckshot2mac_size")
\tvar extra := get_tree().root.get_visible_rect().size - BASE
\tvar gs := c.get_global_transform().get_scale()
\tif is_zero_approx(gs.x) or is_zero_approx(gs.y):
\t\treturn
\tc.size = orig + Vector2(maxf(extra.x, 0.0) / absf(gs.x), maxf(extra.y, 0.0) / absf(gs.y))
"""


def display_patch(settings: Dict[str, object], major: int, name: str,
                  fill: Optional[bool], hd: bool) -> Tuple[Dict[str, str], Dict[str, bytes]]:
    """Fill (aspect ratio) and HD resolution: (project.binary settings, new files for the pack)."""
    mode = str(settings.get("display/window/stretch/mode") or "disabled")
    aspect = str(settings.get("display/window/stretch/aspect") or "keep")
    w = settings.get("display/window/size/viewport_width") or settings.get("display/window/size/width")
    h = settings.get("display/window/size/viewport_height") or settings.get("display/window/size/height")
    base = f"{w}×{h}" if w and h else "?"
    is_bsr = name.strip().lower() == "buckshot roulette"
    if fill is None:
        fill = is_bsr  # tested with Buckshot Roulette: both the UI and the 3D view fill the screen well
    patch: Dict[str, str] = {}
    files: Dict[str, bytes] = {}
    scaled = mode in ("viewport", "canvas_items", "2d")
    if fill and scaled and aspect != "expand":
        patch["display/window/stretch/aspect"] = "expand"
        info(f"Aspect ratio: fills the display (e.g. MacBook 16:10) without black bars (originally: {aspect})")
        if major >= 4 and isinstance(w, int) and isinstance(h, int):
            files[FIT_SCRIPT_PATH] = (FIT_SCRIPT % {"w": w, "h": h}).encode("utf-8")
            patch[FIT_AUTOLOAD_KEY] = "*" + FIT_SCRIPT_PATH
        else:
            warn("Fitting full-screen overlay layers is only supported on Godot 4; "
                 "a strip may remain at the screen edge during fades.")
    elif scaled and aspect != "expand":
        info(f"Aspect ratio: original ({aspect}) – to fill the screen: --fill")
    if hd:
        if mode == "viewport":
            patch["display/window/stretch/mode"] = "canvas_items" if major >= 4 else "2d"
            info(f"Resolution: HD – the 3D view renders at the display's native resolution (originally {base})")
        else:
            info("Resolution: the game already renders at display resolution; --hd changes nothing")
    elif mode == "viewport":
        info(f"Resolution: original {base} internal resolution (retro) – for a sharper image: --hd")
    return patch, files


# --------------------------------------------------------------------------- main flow


def run(args, work: Path) -> int:
    inp: Path = args.input.expanduser()
    if not inp.exists():
        raise PortError(f"Does not exist: {inp}")
    inp = inp.resolve()

    step("Inspecting input")
    root = prepare_input(inp, work)
    cand = choose_main(find_candidates(root, work))
    pck = parse_pck(cand.path, cand.start, cand.length, cand.embedded)
    where = f"embedded in {cand.path.name}" if cand.embedded else cand.path.name
    info(f"Game data: {where} – {hsize(pck.length)}, {len(pck.entries)} files, "
         f"PCK format v{pck.fmt}, md5 check: {pck.md5_checked} files OK")

    exe = find_game_exe(cand)
    hdr_v = pck.ver
    hits = detect_exe_version(exe, pck.start if (exe and cand.embedded) else None) if exe else {}
    best = None
    for key, _cnt in sorted(hits.items(), key=lambda kv: -kv[1]):
        if key[0] == hdr_v[0] and key[1] == hdr_v[1]:
            best = key
            break
    if best:
        major, minor, patch, status, mono, build = best
        info(f"Godot engine (from the executable): {major}.{minor}.{patch}.{status}"
             f"{'.mono' if mono else ''}.{build}")
    else:
        major, minor, patch = hdr_v
        status, mono, build = "stable", False, "official"
        info(f"Godot engine (from the PCK header): {major}.{minor}.{patch} – assuming release "
             f"status 'stable'")
    if args.godot_version:
        major, minor, patch, status = parse_version_arg(args.godot_version)
        info(f"Godot version set manually: {major}.{minor}.{patch}-{status}")
    if (major, minor) != (hdr_v[0], hdr_v[1]):
        warn(f"The PCK was made with Godot {hdr_v[0]}.{hdr_v[1]}, but the template is {major}.{minor} – "
             "with a different major/minor version it probably won't load.")

    if detect_mono(cand, mono):
        raise PortError(
            "This game was made with the .NET (C#) edition of Godot. Porting it would also need the "
            "macOS version of the .NET runtime, which this tool does not support.")
    if build not in ("official",):
        warn(f"The game uses a custom-built Godot engine ('{build}'). The official template usually "
             "still works, but if the game relies on custom engine modules, expect problems.")

    gdext = [e.path for e in pck.entries if e.path.endswith((".gdextension", ".gdnlib"))]
    ext_list = pck.find("res://.godot/extension_list.cfg")
    if gdext or ext_list:
        msg = ("The game uses native extensions (GDExtension/GDNative): " + ", ".join(gdext or ["?"]) +
               ". These need macOS libraries, which the Windows/Linux release does not include.")
        if not args.force:
            raise PortError(msg + " (You can try anyway with --force.)")
        warn(msg)

    settings = read_project_settings(pck)
    name = args.name or str(settings.get("application/config/name") or "") or cand.path.stem
    exe_name = sanitize_name(name)
    game_version = str(settings.get("application/config/version") or "1.0")
    renderer = settings.get("rendering/renderer/rendering_method")
    info(f"Game name: {name}" + (f", renderer: {renderer}" if renderer else ""))
    if pck.fmt == 1:
        info("Godot 3 game – support is experimental.")

    # Display settings for MacBooks: patch project.binary inside the pack.
    disp_patch, disp_files = display_patch(settings, pck.ver[0], name, args.fill, args.hd)
    replace = None
    if disp_patch:
        pb = pck.find("res://project.binary")
        if pb is None:
            warn("Can't change the display settings (no project.binary).")
        else:
            replace = {"res://project.binary": patch_project_binary(pck.read_entry(pb), disp_patch)}
            replace.update(disp_files)

    step("Getting the Godot macOS template")
    tag = godot_tag(major, minor, patch, status)
    template = obtain_template(tag, godot_cfg_name(major, minor, patch, status), args.templates, work)

    step("Assembling the macOS app")
    out_dir = (args.output_dir.expanduser() if args.output_dir else inp.parent).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{exe_name}.{'dmg' if args.dmg else 'app'}"

    def check_dest() -> None:
        if not dest.exists():
            return
        if args.dmg:
            if not (is_our_dmg(dest) or args.overwrite):
                raise PortError(f"Already exists: {dest} (to replace it: --overwrite)")
            return
        if app_is_running(dest):
            raise PortError(f"{dest.name} is running right now. Quit the game and run the converter again "
                            "(its data file must not be replaced while it is running).")
        if not (is_our_app(dest) or args.overwrite):
            raise PortError(f"Already exists: {dest} (to replace it: --overwrite)")

    check_dest()
    # The app is put together in the temporary folder and only moved into place when it is complete,
    # so Finder never sees (and caches the icon of) a half-built app.
    out_app = work / "build" / f"{exe_name}.app"
    out_app.parent.mkdir()

    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "game"
    plist_values = {
        "name": name, "binary": exe_name, "identifier": f"local.{TOOL}.{slug}",
        "short_version": game_version, "version": game_version, "signature": "????",
        "app_category": "games", "min_version": "10.13", "min_version_x86_64": "10.13",
        "min_version_arm64": "11.00", "info": name, "copyright": "",
    }
    overrides = {
        "CFBundleExecutable": exe_name,
        "CFBundleName": name,
        "CFBundleDisplayName": name,
        "CFBundleIdentifier": f"local.{TOOL}.{slug}",
        "CFBundleShortVersionString": game_version,
        "CFBundleVersion": game_version,
        "CFBundlePackageType": "APPL",
        "CFBundleIconFile": "icon.icns",
        "LSApplicationCategoryType": "public.app-category.games",
        "NSHighResolutionCapable": True,
        MARKER_KEY: True,
    }
    binary = build_app(template, out_app, exe_name, plist_values, overrides, args.debug_template, work)
    res = out_app / "Contents" / "Resources"
    write_standalone_pck(pck, res / f"{exe_name}.pck", replace)

    icon = extract_pe_icon(exe) if exe else None
    png = icon_to_png(icon[0], icon[1], work) if icon else None
    styled = False
    if png and name.strip().lower() == "buckshot roulette" and not args.plain_icon:
        styled_png = png.with_name("icon_mac.png")
        styled = style_round_icon(png, styled_png, work)
        if styled:
            png = styled_png
        else:
            warn("macOS icon styling failed; using the original icon.")
    icns: Optional[Path] = work / "game.icns"
    if png and png_to_icns(png, icns):
        shutil.copyfile(icns, res / "icon.icns")
        info("Icon taken from the Windows executable" + (", in macOS style." if styled else "."))
    else:
        icns = None
        info("No game icon found; keeping the default Godot icon.")

    step("Signing (ad hoc) and verifying")
    signed = adhoc_sign(out_app)
    r = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=60)
    engine = (r.stdout.strip().splitlines() or ["?"])[-1]
    if r.returncode != 0:
        warn(f"Engine test run reported an error (code {r.returncode}): {r.stderr.strip()[:400]}")
    else:
        info(f"The engine runs on this Mac: Godot {engine}")
    os.utime(out_app)  # the bundle folder still has the template's date (see refresh_app_icon)

    if args.dmg:
        step("Creating the installer disk image")
        check_dest()
        make_dmg(out_app, dest, exe_name, icns, work)
    else:
        check_dest()  # the game may have been started while the app was being built
        if dest.exists():
            info(f"Replacing previous build: {dest}")
            shutil.rmtree(dest)
        shutil.move(str(out_app), str(dest))
        refresh_app_icon(dest)

    user_dir = (str(settings.get("application/config/custom_user_dir_name") or name)
                if settings.get("application/config/use_custom_user_dir") else f"Godot/app_userdata/{name}")
    print(file=sys.stderr)
    print(_c("1;32", "Done! ") + str(dest), file=sys.stderr)
    if args.dmg:
        info("Open it and drag the game into the Applications folder, then start it from there.")
    else:
        info(f"Launch: double-click it, or:  open \"{dest}\"")
    info(f"Save files: ~/Library/Application Support/{user_dir}/")
    if not signed:
        warn("Signing failed; if macOS refuses to open the app, see the README.")
    if args.open:
        if args.dmg:
            open_dmg(dest)
        else:
            subprocess.run(["open", str(dest)])
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog=TOOL,
        description="Build a native macOS .app from the Windows/Linux release of a Godot game "
                    "(e.g. Buckshot Roulette from itch.io).")
    ap.add_argument("input", type=Path, nargs="?",
                    help="the downloaded zip / .exe / .x86_64 / .pck / installer, or the extracted game folder")
    ap.add_argument("-o", "--output-dir", type=Path,
                    help="where to put the .app or .dmg (default: next to the input)")
    ap.add_argument("--name", help="app name (default: the game's own name)")
    ap.add_argument("--templates", type=Path,
                    help="local Godot export templates: .tpz, macos.zip or template folder (otherwise downloaded)")
    ap.add_argument("--godot-version", help="force a Godot version, e.g. 4.2.1 or 4.3-rc1")
    ap.add_argument("--fill", dest="fill", action="store_const", const=True, default=None,
                    help="fill the display (MacBook 16:10) without black bars; "
                         "on by default for Buckshot Roulette")
    ap.add_argument("--no-fill", dest="fill", action="store_const", const=False,
                    help="keep the original aspect ratio (with black bars)")
    ap.add_argument("--hd", action="store_true",
                    help="sharp 3D rendering at native (Retina) resolution instead of the game's low internal resolution")
    ap.add_argument("--plain-icon", action="store_true",
                    help="use the Windows icon as is (for Buckshot Roulette a macOS-style icon "
                         "is made from it by default)")
    ap.add_argument("--debug-template", action="store_true",
                    help="use the debug engine (more error output in the console)")
    ap.add_argument("--overwrite", action="store_true", help="overwrite an existing .app with the same name")
    ap.add_argument("--force", action="store_true", help="continue despite warnings")
    ap.add_argument("--dmg", action="store_true",
                    help="make an installer disk image (.dmg) instead of a bare .app: it opens as the "
                         "classic window where you drag the game into the Applications folder")
    ap.add_argument("--open", action="store_true",
                    help="launch the app when done (with --dmg: open the installer window)")
    ap.add_argument("--keep-temp", action="store_true", help="keep temporary files (for debugging)")
    ap.add_argument("--clear-cache", action="store_true", help="delete downloaded templates from the cache")
    args = ap.parse_args(argv)
    if args.clear_cache:
        shutil.rmtree(CACHE_DIR, ignore_errors=True)
        info(f"Cache cleared: {CACHE_DIR}")
        if args.input is None:
            return 0
    if args.input is None:
        ap.error("please give the game file or folder")
    if sys.platform != "darwin":
        print("This tool must be run on macOS.", file=sys.stderr)
        return 2

    work = Path(tempfile.mkdtemp(prefix=f"{TOOL}-"))
    try:
        return run(args, work)
    except PortError as e:
        print(_c("1;31", "Error: ") + str(e), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    finally:
        if args.keep_temp:
            info(f"Temporary files: {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
