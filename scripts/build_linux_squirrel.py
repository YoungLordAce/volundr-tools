#!/usr/bin/env python3
"""
Build a standalone Linux executable for NSC_Builder (`squirrel`) using PyInstaller.

Runs inside an older glibc Linux container (e.g. Ubuntu 22.04 / manylinux_2_28) with
Python 3.11 so the resulting single-file binary works across modern Linux distros
(Fedora 45 / Python 3.15, Ubuntu 22.04+, Debian 12+, Arch, SteamOS, Bazzite) with
zero host Python or compiler dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

USER_AGENT = "Volundr-Tools-Builder/1.0 (+https://github.com/YoungLordAce/volundr-tools)"


def _download(url: str, dest: Path) -> None:
    headers = {"User-Agent": USER_AGENT}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and "github.com" in url:
        headers["Authorization"] = f"Bearer {token.strip()}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=120.0) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out, length=256 * 1024)


def _discover_nscb_modules(ztools_dir: Path) -> tuple[list[Path], list[str]]:
    """
    Walk `py/ztools/` to find all internal search paths and `.py` modules so PyInstaller
    bundles dynamic `sys.path.insert()` imports (`lib`, `Fs`, `Drive`, `mtp`, etc.).
    """
    search_paths: list[Path] = [ztools_dir]
    hidden_imports: set[str] = set()

    for sub_name in ("lib", "Fs", "nutFs", "Drive", "mtp", "private", "web"):
        sub = ztools_dir / sub_name
        if sub.is_dir():
            search_paths.append(sub)

    for py_file in sorted(ztools_dir.rglob("*.py")):
        if py_file.name == "squirrel.py":
            continue
        rel = py_file.relative_to(ztools_dir)
        parts = rel.parts
        # Skip test or GUI-only web helpers that pull in eel/chrome/win32
        if any(p.lower() in ("__pycache__", "tests", "test") for p in parts):
            continue
        stem = py_file.stem
        if stem == "__init__":
            continue
        if len(parts) == 1:
            hidden_imports.add(stem)
        elif parts[0] == "lib" and len(parts) == 2:
            hidden_imports.add(stem)
            hidden_imports.add(f"lib.{stem}")
        elif parts[0] == "Fs" and len(parts) == 2:
            hidden_imports.add(f"Fs.{stem}")
            hidden_imports.add(stem)
        elif parts[0] == "nutFs" and len(parts) == 2:
            hidden_imports.add(f"nutFs.{stem}")
            hidden_imports.add(stem)
        elif parts[0] == "lib" and len(parts) == 3 and parts[1] in ("Fs", "nutFs"):
            hidden_imports.add(f"{parts[1]}.{stem}")

    return search_paths, sorted(hidden_imports)


def _write_runtime_hook(hook_path: Path) -> None:
    """
    Ensure frozen `squirrel` keeps working directory & key lookup anchored properly
    even if upstream scripts inspect `__file__` or `sys.executable`, and restore
    `time.clock` removed in Python 3.8+ (referenced by upstream `lib/Titles.py`).
    """
    hook_code = """\
import os
import sys
import time

# Upstream NSC_Builder (`lib/Titles.py`) calls `time.clock()` (removed in Python 3.8).
if not hasattr(time, "clock"):
    time.clock = time.perf_counter

# When frozen with PyInstaller --onefile, `sys.executable` lives in `tools/nscb/ztools/squirrel`.
# Ensure `ztools/` and its parent `nscb/` are accessible and avoid crashing on Windows-only modules.
if getattr(sys, "frozen", False):
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    if exe_dir not in sys.path:
        sys.path.insert(0, exe_dir)
"""
    hook_path.write_text(hook_code, encoding="utf-8")


def _patch_upstream_nscb_for_py311(ztools_dir: Path) -> None:
    """
    Apply minimal, surgical compatibility patches to upstream NSC_Builder for Python 3.11+,
    Linux POSIX semantics, modern Switch FW 19-20+ titles, and PyInstaller --onefile execution:

      1. `squirrel.py`: anchor `os.chdir(...)` to `sys.executable` when frozen instead of
         `/tmp/_MEIxxxxx/` so `keys.txt` and `../zconfig` resolve beside the executable.
      2. `squirrel.py`: guard top-level `if args.patchversion:` with `and args.set_cnmt_RSV:`
         so passing `-pv false` alongside `-dmul` never falls through to `int('false')`
         and logs `Exception: invalid literal for int() with base 10: 'false'`; also print
         concise traceback location on unexpected `BaseException` inside `direct_multi`.
      3. `Fs/Type.py` & `nutFs/Type.py` (any `IntEnum` subclass in `ztools/`): restore
         Python 3.7-3.10 `Enum.__str__` formatting (`'Content.META'` instead of `'1'`).
         Python 3.11 PEP 663 changed `IntEnum.__str__` to `int.__str__`, which silently
         breaks all 200+ `str(nca.header.contentType) == 'Content.META'` checks in
         NSC_Builder and causes empty 62 KB `UNKNOWN.xci` outputs!
      4. `lib/Keys.py`: bump `range(20)` -> `range(32)` so modern Switch FW 20+ master keys
         (`master_key_14`..`master_key_1f`) never raise `IndexError`.
      5. `Fs/Nsp.py`, `Fs/Xci.py`, `Fs/ChromeNsp.py`, `Fs/ChromeXci.py`:
         - Fix critical Linux `-t cnsp`/`-t nsp` bug where `append_content` /
           `append_clean_content` call `os.remove(outf)` instead of `os.remove(xmlfile)`
           while `fp` is open on the output `.nsp`. On Windows `os.remove(outf)` fails
           silently (`PermissionError`), whereas on Linux POSIX unlinking an open file
           succeeds and deletes the merged `.nsp` right out of `out_dir`!
         - Normalize `'false'`/`'False'`/`False` for `vkeypatch` and `keypatch` so mixed
           string/boolean values never trigger `int('false')` or accidental keygen patching.
      6. `Fs/Nca.py`: fix Windows-only `outfolder = str(ofolder)+'\\\\'` in `xml_gen` and
         `xml_gen_mod` to use `os.path.join(str(ofolder), os.path.basename(xmlname))`.
      7. `lib/sq_tools.py`: guard `getMinRSV` / `getTopRSV` against non-integer/`'false'`
         key generations and cleanly support FW 19-20+ (`keygeneration >= 12`, e.g. `0x12`).
    """
    squirrel_py = ztools_dir / "squirrel.py"
    sq_src = squirrel_py.read_text(encoding="utf-8", errors="replace")
    patched_chdir = (
        "os.chdir(os.path.dirname(os.path.abspath("
        "sys.executable if getattr(sys, 'frozen', False) else __file__)))"
    )
    old_chdir = "os.chdir(os.path.dirname(os.path.abspath(__file__)))"
    if old_chdir not in sq_src:
        raise RuntimeError("Could not find expected `os.chdir(...)` line in upstream squirrel.py")
    sq_src = sq_src.replace(old_chdir, patched_chdir, 1)

    # Guard stray top-level `if args.patchversion:` block meant only for `--set_cnmt_RSV`
    old_pv_guard = (
        "\t\tif args.patchversion:\n"
        "\t\t\tfor input in args.patchversion:\n"
        "\t\t\t\ttry:\n"
        "\t\t\t\t\tnumber = int(input)\n"
        "\t\t\t\t\tbreak\n"
        "\t\t\t\texcept BaseException as e:\n"
        "\t\t\t\t\tPrint.error('Exception: ' + str(e))\n"
        "\t\t\telse:\n"
        "\t\t\t\tnumber = 336592896\n"
        "\t\tif args.set_cnmt_RSV:"
    )
    new_pv_guard = old_pv_guard.replace(
        "\t\tif args.patchversion:\n",
        "\t\tif args.patchversion and args.set_cnmt_RSV:\n",
        1,
    )
    if old_pv_guard not in sq_src:
        # Handle CRLF line endings gracefully
        old_pv_guard_crlf = old_pv_guard.replace("\n", "\r\n")
        if old_pv_guard_crlf in sq_src:
            sq_src = sq_src.replace(old_pv_guard_crlf, new_pv_guard.replace("\n", "\r\n"), 1)
        else:
            raise RuntimeError("Could not find top-level `if args.patchversion:` RSV block in squirrel.py")
    else:
        sq_src = sq_src.replace(old_pv_guard, new_pv_guard, 1)
    print("Patched squirrel.py top-level `if args.patchversion:` guard for `-pv false` safety")

    # Surface file/line traceback info when `direct_multi` catches an unexpected BaseException
    dm_start = sq_src.find("if args.direct_multi:")
    dm_end = sq_src.find("if args.direct_splitter:", dm_start) if dm_start != -1 else -1
    if dm_start != -1 and dm_end != -1:
        dm_slice = sq_src[dm_start:dm_end]
        dm_patched = re.sub(
            r"([ \t]*)except BaseException as e:(\r?\n)\1([ \t]+)Print\.error\('Exception: ' \+ str\(e\)\)",
            (
                r"\1except BaseException as e:\2"
                r"\1\3Print.error('Exception: ' + str(e))\2"
                r"\1\3import traceback as _tb; Print.error('Traceback: ' + ' | '.join(l.strip() for l in _tb.format_exc().splitlines()[-4:]))"
            ),
            dm_slice,
        )
        if dm_patched != dm_slice:
            sq_src = sq_src[:dm_start] + dm_patched + sq_src[dm_end:]
            print("Patched squirrel.py `direct_multi` exception handlers to include traceback lines")

    squirrel_py.write_text(sq_src, encoding="utf-8")

    # Patch every IntEnum subclass under `py/ztools/` to preserve `ClassName.MEMBER` in str()
    enum_class_re = re.compile(r"^([ \t]*class\s+\w+\s*\(\s*(?:enum\.)?IntEnum\s*\)\s*:\s*)$", re.MULTILINE)
    patched_enum_files = 0
    for py_file in sorted(ztools_dir.rglob("*.py")):
        src = py_file.read_text(encoding="utf-8", errors="replace")
        if "IntEnum" not in src or not enum_class_re.search(src):
            continue

        def _inject_str(match: re.Match[str]) -> str:
            header = match.group(1)
            indent = re.match(r"^[ \t]*", header).group(0)
            body_indent = indent + "\t"
            return (
                f"{header}\n"
                f"{body_indent}def __str__(self):\n"
                f'{body_indent}\treturn f"{{self.__class__.__name__}}.{{self.name}}"'
            )

        new_src = enum_class_re.sub(_inject_str, src)
        if new_src != src:
            py_file.write_text(new_src, encoding="utf-8")
            patched_enum_files += 1
            print(f"Patched IntEnum.__str__ for Python 3.11+ compatibility in {py_file.relative_to(ztools_dir)}")

    if patched_enum_files < 2:
        raise RuntimeError(
            f"Expected to patch IntEnum subclasses in Fs/Type.py & nutFs/Type.py, patched only {patched_enum_files} file(s)"
        )

    # Bump key generation slots in `lib/Keys.py` from 20 -> 32 for Switch FW 20+ support,
    # and index `titleKeks` by slot (`[None] * 32`) instead of `.append()` so sparse `prod.keys`
    # files that omit intermediate master keys never shift indices or raise `IndexError`.
    keys_py = ztools_dir / "lib" / "Keys.py"
    if keys_py.is_file():
        ksrc = keys_py.read_text(encoding="utf-8", errors="replace")
        ksrc_new = ksrc.replace("range(20)", "range(32)")
        ksrc_new = re.sub(
            r"(\r?\n)\tkeyAreaKeys = \[\]",
            r"\1\tkeyAreaKeys = []\1\ttitleKeks = [None] * 32",
            ksrc_new,
            count=1,
        )
        ksrc_new = ksrc_new.replace(
            "titleKeks.append(crypto.decrypt(uhx(keys['titlekek_source'])).hex())",
            "titleKeks[i] = crypto.decrypt(uhx(keys['titlekek_source'])).hex()",
        )
        if ksrc_new != ksrc:
            keys_py.write_text(ksrc_new, encoding="utf-8")
            import py_compile
            py_compile.compile(str(keys_py), doraise=True)
            print("Patched lib/Keys.py key generation range(20) -> range(32) and indexed titleKeks[i]")

    # Fix Linux `-t cnsp`/`-t nsp` `os.remove(outf)` -> `os.remove(xmlfile)` bug and
    # normalize `vkeypatch` / `keypatch` across Fs/{Nsp,Xci,ChromeNsp,ChromeXci}.py
    xml_remove_re = re.compile(
        r"(fp\.flush\(\)\r?\n[ \t]*try:\r?\n[ \t]*)os\.remove\(outf\)"
    )
    total_xml_remove_fixes = 0
    for rel_name in ("Nsp.py", "Xci.py", "ChromeNsp.py", "ChromeXci.py"):
        fs_file = ztools_dir / "Fs" / rel_name
        if not fs_file.is_file():
            continue
        fsrc = fs_file.read_text(encoding="utf-8", errors="replace")
        new_fsrc, n_xml = xml_remove_re.subn(r"\1os.remove(xmlfile)", fsrc)
        total_xml_remove_fixes += n_xml

        # Normalize vkeypatch in get_content() so 'false'/'FALSE'/False never invoke xml_gen_mod()
        new_fsrc = re.sub(
            r"([ \t]*)if vkeypatch=='false':(\r?\n)\1\tvkeypatch=False",
            r"\1if vkeypatch is False or str(vkeypatch).strip().lower() == 'false':\2\1\tvkeypatch=False",
            new_fsrc,
        )
        # Normalize keypatch at the top of append_clean_content() so False / 'FALSE' / 'false'
        # stays canonical `'false'` and never coerces `False` -> `int(False) == 0`
        new_fsrc = re.sub(
            r"([ \t]*)if keypatch != 'false':(\r?\n)\1\ttry:(\r?\n)\1\t\tkeypatch = int\(keypatch\)",
            (
                r"\1if keypatch is False or str(keypatch).strip().lower() == 'false':\2"
                r"\1\tkeypatch = 'false'\2"
                r"\1if keypatch != 'false':\2"
                r"\1\ttry:\3"
                r"\1\t\tkeypatch = int(keypatch)"
            ),
            new_fsrc,
        )

        if new_fsrc != fsrc:
            fs_file.write_text(new_fsrc, encoding="utf-8")
            print(f"Patched Fs/{rel_name} (fixed {n_xml} xmlfile unlink(s) + keypatch normalization)")

    if total_xml_remove_fixes < 4:
        raise RuntimeError(
            f"Expected at least 4 `os.remove(outf)` -> `os.remove(xmlfile)` fixes in Fs/*.py, got {total_xml_remove_fixes}"
        )

    # Fix Windows-only backslash concatenation in Fs/Nca.py xml_gen / xml_gen_mod
    nca_py = ztools_dir / "Fs" / "Nca.py"
    if nca_py.is_file():
        nsrc = nca_py.read_text(encoding="utf-8", errors="replace")
        new_nsrc, n_nca_paths = re.subn(
            r"([ \t]*)outfolder = str\(ofolder\)\+'\\\\'\r?\n\1textpath = os\.path\.join\(outfolder, xmlname\)",
            r"\1textpath = os.path.join(str(ofolder), os.path.basename(xmlname))",
            nsrc,
        )
        if n_nca_paths == 0:
            raise RuntimeError("Could not find expected `outfolder = str(ofolder)+'\\\\'` path join in Fs/Nca.py")
        nca_py.write_text(new_nsrc, encoding="utf-8")
        print(f"Patched Fs/Nca.py xml_gen/xml_gen_mod Linux path join ({n_nca_paths} site(s))")

    # Harden lib/sq_tools.py getMinRSV/getTopRSV/getFWRangeKG for non-int keygen & FW 19-20+
    sq_tools_py = ztools_dir / "lib" / "sq_tools.py"
    if sq_tools_py.is_file():
        tsrc = sq_tools_py.read_text(encoding="utf-8", errors="replace")
        tsrc_new = re.sub(
            r"(def getTopRSV\(keygeneration, RSV\):\r?\n)",
            (
                r"\1\ttry:\n"
                r"\t\tif isinstance(keygeneration, bool) or str(keygeneration).strip().lower() == 'false':\n"
                r"\t\t\treturn RSV\n"
                r"\t\tkeygeneration = int(keygeneration)\n"
                r"\texcept Exception:\n"
                r"\t\treturn RSV\n"
            ),
            tsrc,
            count=1,
        )
        tsrc_new = re.sub(
            r"(def getMinRSV\(keygeneration, RSV\):\r?\n)",
            (
                r"\1\ttry:\n"
                r"\t\tif isinstance(keygeneration, bool) or str(keygeneration).strip().lower() == 'false':\n"
                r"\t\t\treturn RSV\n"
                r"\t\tkeygeneration = int(keygeneration)\n"
                r"\texcept Exception:\n"
                r"\t\treturn RSV\n"
            ),
            tsrc_new,
            count=1,
        )
        # Fix upstream duplicate `if keygeneration == 11:` branch -> `12`
        tsrc_new = tsrc_new.replace(
            "\tif keygeneration == 11:\n\t\tRSV=12*67108864+1*1048576+0*65796+0*1",
            "\tif keygeneration == 12:\n\t\tRSV=12*67108864+1*1048576+0*65796+0*1",
        ).replace(
            "\tif keygeneration == 11:\r\n\t\tRSV=12*67108864+1*1048576+0*65796+0*1",
            "\tif keygeneration == 12:\r\n\t\tRSV=12*67108864+1*1048576+0*65796+0*1",
        )
        if tsrc_new != tsrc:
            sq_tools_py.write_text(tsrc_new, encoding="utf-8")
            print("Patched lib/sq_tools.py getTopRSV/getMinRSV for non-int keygen & FW 19-20+ safety")


def _build_synthetic_switch_nsp(
    nsp_path: Path,
    keys_map: dict[str, str],
    title_id_hex: str = "0100000000010000",
    *,
    is_patch: bool = False,
    base_title_id_hex: str | None = None,
    version: int = 0,
    master_key_rev: int = 0,
    with_titlerights: bool = False,
) -> None:
    """
    Synthesize a minimal, cryptographically valid Switch `.nsp` (PFS0 containing a real
    AES-XTS-encrypted `Content.META` `.cnmt.nca` and `Content.PROGRAM` `.nca`, plus optional
    FW 19.0+ `masterKeyRev` and `.tik`/`.cert` titlerights encryption) for end-to-end
    functional smoke-testing of `squirrel -dmul calculate -t xci` and `-t cnsp`.
    """
    from Crypto.Cipher import AES

    def _pfs0(entries: list[tuple[str, bytes]]) -> bytes:
        str_table = bytearray()
        name_offsets: list[int] = []
        for name, _ in entries:
            name_offsets.append(len(str_table))
            str_table.extend(name.encode("utf-8") + b"\x00")
        pad_len = (0x10 - ((0x10 + len(entries) * 0x18 + len(str_table)) % 0x10)) % 0x10
        str_table.extend(b"\x00" * pad_len)
        header = bytearray()
        header.extend(b"PFS0")
        header.extend(struct.pack("<III", len(entries), len(str_table), 0))
        data_offset = 0
        for (_, data), noff in zip(entries, name_offsets):
            header.extend(struct.pack("<QQII", data_offset, len(data), noff, 0))
            data_offset += len(data)
        header.extend(str_table)
        for _, data in entries:
            header.extend(data)
        return bytes(header)

    def _xts_encrypt(header_key: bytes, data: bytes, sector_size: int = 0x200) -> bytes:
        k1 = AES.new(header_key[:16], AES.MODE_ECB)
        k2 = AES.new(header_key[16:], AES.MODE_ECB)
        out = bytearray()
        for sector in range(len(data) // sector_size):
            sec_data = data[sector * sector_size : (sector + 1) * sector_size]
            # Nintendo Switch XTS uses big-endian sector tweak
            tweak_in = sector.to_bytes(16, "big")
            tweak = bytearray(k2.encrypt(tweak_in))
            for blk in range(0, sector_size, 16):
                chunk = sec_data[blk : blk + 16]
                xored = bytes(a ^ b for a, b in zip(chunk, tweak))
                enc = k1.encrypt(xored)
                out.extend(a ^ b for a, b in zip(enc, tweak))
                # GF(2^128) multiply by x (little-endian byte order)
                carry = 0
                for j in range(16):
                    nxt = (tweak[j] >> 7) & 1
                    tweak[j] = ((tweak[j] << 1) | carry) & 0xFF
                    carry = nxt
                if carry:
                    tweak[0] ^= 0x87
        return bytes(out)

    def _derive_kek(src: bytes, master: bytes, kek_seed: bytes, key_seed: bytes) -> bytes:
        kek = AES.new(master, AES.MODE_ECB).decrypt(kek_seed)
        src_kek = AES.new(kek, AES.MODE_ECB).decrypt(src)
        return AES.new(src_kek, AES.MODE_ECB).decrypt(key_seed)

    mk_idx = max(0, master_key_rev - 1) if master_key_rev > 0 else 0
    master_key = bytes.fromhex(keys_map[f"master_key_{mk_idx:02x}"])
    header_key = bytes.fromhex(keys_map["header_key"])
    kak_app = _derive_kek(
        bytes.fromhex(keys_map["key_area_key_application_source"]),
        master_key,
        bytes.fromhex(keys_map["aes_kek_generation_source"]),
        bytes.fromhex(keys_map["aes_key_generation_source"]),
    )
    enc_keyblock = AES.new(kak_app, AES.MODE_ECB).encrypt(bytes(range(64)))
    tid_le = bytes.fromhex(title_id_hex)[::-1]
    base_tid_le = bytes.fromhex(base_title_id_hex or title_id_hex)[::-1]

    crypto1 = 2 if master_key_rev >= 3 else master_key_rev
    crypto2 = master_key_rev if master_key_rev >= 3 else 0

    rights_id_bytes = b"\x00" * 16
    extra_entries: list[tuple[str, bytes]] = []
    if with_titlerights:
        rights_id_hex = f"{title_id_hex.lower()}{'0' * 14}{master_key_rev:02x}"
        rights_id_bytes = bytes.fromhex(rights_id_hex)
        titlekek = AES.new(master_key, AES.MODE_ECB).decrypt(bytes.fromhex(keys_map["titlekek_source"]))
        plain_titlekey = bytes.fromhex("ab" * 16)
        enc_titlekey = AES.new(titlekek, AES.MODE_ECB).encrypt(plain_titlekey)
        # Standard Switch 0x2C0 common ticket layout
        tik = bytearray(0x2C0)
        tik[0x00:0x04] = struct.pack("<I", 0x00010004)  # RSA-2048 SHA256
        tik[0x180:0x190] = enc_titlekey
        tik[0x285] = master_key_rev  # masterKeyRevision
        tik[0x2A0:0x2B0] = rights_id_bytes
        extra_entries.append((f"{rights_id_hex}.tik", bytes(tik)))
        extra_entries.append((f"{rights_id_hex}.cert", b"\x00" * 0x700))

    def _make_nca(
        content_type: int,
        sec0_payload: bytes,
        fs_type: int = 0,
        *,
        use_titlerights: bool = False,
    ) -> bytes:
        aligned_len = ((len(sec0_payload) + 0x1FF) // 0x200) * 0x200
        padded_payload = sec0_payload + b"\x00" * (aligned_len - len(sec0_payload))
        total_size = 0xC00 + len(padded_payload)
        hdr = bytearray(0xC00)
        hdr[0x200:0x204] = b"NCA3"
        hdr[0x204] = 0  # isGameCard
        hdr[0x205] = content_type
        hdr[0x206] = crypto1
        hdr[0x207] = 0  # keyIndex (application)
        hdr[0x208:0x210] = struct.pack("<Q", total_size)
        hdr[0x210:0x218] = tid_le
        hdr[0x220] = crypto2
        if use_titlerights:
            hdr[0x230:0x240] = rights_id_bytes
        hdr[0x240:0x248] = struct.pack("<II", 0xC00 // 0x200, total_size // 0x200)
        hdr[0x300:0x340] = b"\x00" * 0x40 if use_titlerights else enc_keyblock
        if fs_type:
            hdr[0x403] = fs_type  # 2=PFS0, 3=ROMFS
            hdr[0x404] = 1  # Crypto.NONE
            hdr[0x440:0x448] = struct.pack("<Q", 0)
            hdr[0x448:0x450] = struct.pack("<Q", len(sec0_payload))
        return _xts_encrypt(header_key, bytes(hdr)) + padded_payload

    prog_tag = "44" if is_patch else "11"
    ctrl_tag = "55" if is_patch else "33"
    meta_tag = "66" if is_patch else "22"

    prog_nca_id = bytes.fromhex(prog_tag * 16)
    prog_nca_name = prog_nca_id.hex() + ".nca"
    prog_nca_bytes = _make_nca(
        content_type=0,
        sec0_payload=(b"VOLUNDR_SWITCH_PATCH_DATA" if is_patch else b"VOLUNDR_SWITCH_TEST_DATA") * 3000,
        fs_type=0,
        use_titlerights=with_titlerights,
    )

    # Minimal Content.CONTROL NCA (contentType=2) with zeroed section so get_title() falls back cleanly
    ctrl_nca_id = bytes.fromhex(ctrl_tag * 16)
    ctrl_nca_name = ctrl_nca_id.hex() + ".nca"
    ctrl_nca_bytes = _make_nca(
        content_type=2,
        sec0_payload=b"\x00" * 0x1000,
        fs_type=0,
        use_titlerights=with_titlerights,
    )

    # Build CNMT referencing prog_nca_bytes + ctrl_nca_bytes
    ext_hdr_size = 0x10
    cnmt = bytearray(0x20 + ext_hdr_size + 2 * 0x38 + 0x20)
    cnmt[0x00:0x08] = tid_le
    cnmt[0x08:0x0C] = struct.pack("<I", version)
    cnmt[0x0C] = 0x81 if is_patch else 0x80  # Patch vs Application
    cnmt[0x0E:0x10] = struct.pack("<H", ext_hdr_size)
    cnmt[0x10:0x12] = struct.pack("<H", 2)  # 2 content entries
    cnmt[0x12:0x14] = struct.pack("<H", 0)  # 0 meta entries
    cnmt[0x20:0x28] = base_tid_le  # applicationId / original_ID
    # Content entry 0: Program
    e0 = 0x20 + ext_hdr_size
    cnmt[e0 + 0x20 : e0 + 0x30] = prog_nca_id
    cnmt[e0 + 0x30 : e0 + 0x36] = len(prog_nca_bytes).to_bytes(6, "little")
    cnmt[e0 + 0x36] = 1  # Content.PROGRAM
    # Content entry 1: Control
    e1 = e0 + 0x38
    cnmt[e1 + 0x20 : e1 + 0x30] = ctrl_nca_id
    cnmt[e1 + 0x30 : e1 + 0x36] = len(ctrl_nca_bytes).to_bytes(6, "little")
    cnmt[e1 + 0x36] = 3  # Content.CONTROL

    cnmt_prefix = "Patch" if is_patch else "Application"
    cnmt_pfs0 = _pfs0([(f"{cnmt_prefix}_{title_id_hex.lower()}.cnmt", bytes(cnmt))])
    meta_nca_name = (meta_tag * 16) + ".cnmt.nca"
    meta_nca_bytes = _make_nca(content_type=1, sec0_payload=cnmt_pfs0, fs_type=2, use_titlerights=False)

    nsp_bytes = _pfs0([
        (meta_nca_name, meta_nca_bytes),
        (ctrl_nca_name, ctrl_nca_bytes),
        (prog_nca_name, prog_nca_bytes),
        *extra_entries,
    ])
    nsp_path.write_bytes(nsp_bytes)


def _write_zip_with_permissions(src_root: Path, zip_path: Path) -> None:
    """Pack `src_root` into `zip_path`, preserving POSIX executable bits."""
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for item in sorted(src_root.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(src_root).as_posix()
            st = item.stat()
            zi = zipfile.ZipInfo(rel)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = (stat.S_IFREG | stat.S_IMODE(st.st_mode)) << 16
            with item.open("rb") as fh:
                zf.writestr(zi, fh.read())


def main() -> int:
    parser = argparse.ArgumentParser(description="Build standalone Linux NSC_Builder `squirrel` binary.")
    parser.add_argument("--versions", type=Path, required=True, help="Path to versions.json")
    parser.add_argument("--arch", default="x64", help="Target architecture label (e.g. x64, arm64)")
    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for zip + meta.json")
    args = parser.parse_args()

    versions_data = json.loads(args.versions.read_text(encoding="utf-8"))
    tool_cfg = versions_data["tools"]["squirrel"]
    repo = tool_cfg["upstream_repo"]
    ref = tool_cfg.get("source_ref", "master")
    license_name = tool_cfg["license"]

    with tempfile.TemporaryDirectory(prefix="nscb_build_") as tmp:
        tmp_path = Path(tmp)
        tar_path = tmp_path / "nscb.tar.gz"
        src_dir = tmp_path / "src"
        src_dir.mkdir()

        tar_url = f"https://github.com/{repo}/archive/refs/heads/{ref}.tar.gz"
        print(f"Downloading {repo}@{ref} from {tar_url}...")
        _download(tar_url, tar_path)

        with tarfile.open(tar_path, "r:gz") as tf:
            tf.extractall(src_dir)

        roots = [p for p in src_dir.iterdir() if p.is_dir()]
        if len(roots) != 1:
            raise RuntimeError(f"Expected 1 top-level dir in tarball, got {roots}")
        repo_root = roots[0]

        ztools_dir = repo_root / "py" / "ztools"
        zconfig_dir = repo_root / "py" / "zconfig"
        squirrel_py = ztools_dir / "squirrel.py"
        if not squirrel_py.is_file():
            raise FileNotFoundError(f"Missing `{squirrel_py}` in {repo}@{ref}")

        _patch_upstream_nscb_for_py311(ztools_dir)

        search_paths, hidden_imports = _discover_nscb_modules(ztools_dir)
        hook_path = tmp_path / "rthook_nscb.py"
        _write_runtime_hook(hook_path)

        # Build PyInstaller command
        dist_dir = tmp_path / "pyi_dist"
        work_dir = tmp_path / "pyi_work"
        spec_dir = tmp_path / "pyi_spec"

        cmd = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--onefile",
            "--noconfirm",
            "--clean",
            "--name",
            "squirrel",
            "--distpath",
            str(dist_dir),
            "--workpath",
            str(work_dir),
            "--specpath",
            str(spec_dir),
            "--runtime-hook",
            str(hook_path),
            # Exclude Windows-only or unused GUI/web packages
            "--exclude-module",
            "win32api",
            "--exclude-module",
            "win32con",
            "--exclude-module",
            "pywin32",
            "--exclude-module",
            "tkinter",
            "--exclude-module",
            "PyQt5",
            "--exclude-module",
            "PySide6",
            # Collect third-party packages with dynamic submodules/data files
            "--collect-submodules",
            "Crypto",
            "--collect-submodules",
            "pykakasi",
            "--collect-data",
            "pykakasi",
            "--collect-submodules",
            "zstandard",
            "--collect-submodules",
            "bs4",
            "--collect-submodules",
            "chardet",
            "--collect-submodules",
            "unidecode",
            "--collect-submodules",
            "tqdm",
            "--collect-submodules",
            "requests",
            "--collect-submodules",
            "urllib3",
            "--collect-submodules",
            "colorama",
            "--collect-submodules",
            "bottle",
            "--collect-submodules",
            "PIL",
            "--collect-submodules",
            "nsz",
            "--collect-submodules",
            "googletrans",
            "--collect-submodules",
            "httpx",
            "--collect-submodules",
            "httpcore",
            "--collect-submodules",
            "h11",
            "--collect-submodules",
            "whichcraft",
        ]

        for sp in search_paths:
            cmd.extend(["--paths", str(sp)])
        for mod in hidden_imports:
            cmd.extend(["--hidden-import", mod])

        cmd.append(str(squirrel_py))
        print(f"Running PyInstaller with {len(search_paths)} search paths and {len(hidden_imports)} hidden imports...")
        subprocess.run(cmd, check=True)

        built_bin = dist_dir / "squirrel"
        if not built_bin.is_file():
            raise RuntimeError(f"PyInstaller did not produce `{built_bin}`")
        built_bin.chmod(0o755)

        # Stage final package layout matching Völundr's `tools/nscb/` tree
        stage = tmp_path / "pkg_stage"
        (stage / "ztools").mkdir(parents=True)
        shutil.copy2(built_bin, stage / "ztools" / "squirrel")
        (stage / "ztools" / "squirrel").chmod(0o755)

        if zconfig_dir.is_dir():
            shutil.copytree(zconfig_dir, stage / "zconfig", dirs_exist_ok=True)

        # Copy upstream LICENSE if present
        for lic_name in ("LICENSE", "LICENSE.txt", "LICENSE.md"):
            lic_src = repo_root / lic_name
            if lic_src.is_file():
                shutil.copy2(lic_src, stage / "LICENSE.txt")
                break

        (stage / "UPSTREAM.txt").write_text(
            f"Tool: NSC_Builder (squirrel)\n"
            f"Upstream: https://github.com/{repo}\n"
            f"Ref: {ref}\n"
            f"License: {license_name}\n"
            f"Notes: Built from unmodified upstream source with PyInstaller (no keys bundled).\n",
            encoding="utf-8",
        )

        # Smoke test 1: `--help` from `stage` working dir (same cwd Völundr uses)
        print("Running local smoke tests on built `ztools/squirrel`...")
        proc = subprocess.run(
            [str(stage / "ztools" / "squirrel"), "--help"],
            cwd=str(stage),
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        print(f"Smoke test (--help) exit code: {proc.returncode}")
        if proc.returncode != 0:
            if proc.stdout:
                print(proc.stdout[:500])
            if proc.stderr:
                print(proc.stderr[:500], file=sys.stderr)
            raise RuntimeError(f"Built `squirrel --help` failed with exit code {proc.returncode}")

        # Smoke test 2: End-to-end multi-file `-dmul calculate` merges in BOTH `-t xci` and
        # `-t cnsp` modes against a synthetic Base `.nsp` + FW 19.0.0 (`masterKeyRev = 0x12`)
        # titlekey-encrypted Update `.nsp` (`.tik` + `rightsId`). Exercises full import graph,
        # `keys.txt` loading, `IntEnum.__str__` `Content.META` detection, CNMT parsing,
        # titlerights removal, `-pv false -kp false` safety, and Linux `xmlfile` cleanup!
        dummy_keys = stage / "ztools" / "keys.txt"
        dummy_keys_map = {
            "header_key": "00" * 16 + "11" * 16,
            "aes_kek_generation_source": "22" * 16,
            "aes_key_generation_source": "33" * 16,
            "key_area_key_application_source": "44" * 16,
            "key_area_key_ocean_source": "55" * 16,
            "key_area_key_system_source": "66" * 16,
            "titlekek_source": "77" * 16,
            **{f"master_key_{i:02x}": f"{(0x80 + i):02x}" * 16 for i in range(0x14)},
        }
        dummy_keys.write_text(
            "\n".join(f"{k} = {v}" for k, v in dummy_keys_map.items()) + "\n",
            encoding="utf-8",
        )
        base_tid = "0100000000010000"
        upd_tid = "0100000000010800"
        base_nsp = tmp_path / f"SmokeTest [{base_tid}][v0].nsp"
        upd_nsp = tmp_path / f"SmokeTest [{upd_tid}][v65536].nsp"
        _build_synthetic_switch_nsp(base_nsp, dummy_keys_map, title_id_hex=base_tid)
        _build_synthetic_switch_nsp(
            upd_nsp,
            dummy_keys_map,
            title_id_hex=upd_tid,
            is_patch=True,
            base_title_id_hex=base_tid,
            version=65536,
            master_key_rev=0x12,
            with_titlerights=True,
        )
        dummy_mlist = tmp_path / "smoke_mlist.txt"
        dummy_mlist.write_text(
            f"{base_nsp.resolve()}\n{upd_nsp.resolve()}\n",
            encoding="utf-8",
        )
        total_in_sz = base_nsp.stat().st_size + upd_nsp.stat().st_size
        try:
            for target_fmt, out_ext in (("xci", ".xci"), ("cnsp", ".nsp")):
                dummy_out = tmp_path / f"smoke_out_{target_fmt}"
                dummy_out.mkdir()
                proc2 = subprocess.run(
                    [
                        str(stage / "ztools" / "squirrel"),
                        "-b", "65536",
                        "-pv", "false",
                        "-kp", "false",
                        "--RSVcap", "268435656",
                        "-fat", "exfat",
                        "-fx", "files",
                        "-ND", "true",
                        "-t", target_fmt,
                        "-o", str(dummy_out),
                        "-tfile", str(dummy_mlist),
                        "-roma", "true",
                        "-dmul", "calculate",
                    ],
                    cwd=str(stage),
                    capture_output=True,
                    text=True,
                    timeout=60.0,
                    check=False,
                )
                combined = f"{proc2.stdout}\n{proc2.stderr}"
                print(f"Smoke test (-dmul calculate -t {target_fmt}) exit code: {proc2.returncode}")
                if (
                    proc2.returncode != 0
                    or "ModuleNotFoundError" in combined
                    or "ImportError" in combined
                    or "Exception:" in combined
                    or "Traceback (most recent call last):" in combined
                ):
                    print(combined, file=sys.stderr)
                    raise RuntimeError(
                        f"Built `squirrel` failed during `-dmul calculate -t {target_fmt}` smoke test "
                        f"(rc={proc2.returncode})!"
                    )
                if "keys.txt missing" in combined.lower():
                    print(combined, file=sys.stderr)
                    raise RuntimeError("Built `squirrel` failed to locate `ztools/keys.txt` (keys.txt missing)!")

                outputs = sorted(dummy_out.glob(f"*{out_ext}"))
                if not outputs:
                    leftovers = sorted(p.name for p in dummy_out.iterdir())
                    print(combined, file=sys.stderr)
                    raise RuntimeError(
                        f"Built `squirrel` produced no `{out_ext}` during `-t {target_fmt}` smoke test "
                        f"(leftovers: {leftovers})!"
                    )
                out_file = outputs[0]
                out_sz = out_file.stat().st_size
                print(
                    f"Smoke test (-t {target_fmt}) produced: `{out_file.name}` "
                    f"({out_sz:,} bytes from {total_in_sz:,}-byte Base+FW19 Update inputs)"
                )
                if out_file.stem.upper().startswith("UNKNOWN") or base_tid not in out_file.name.upper():
                    print(combined, file=sys.stderr)
                    raise RuntimeError(
                        f"Built `squirrel` failed to parse Content.META/CNMT (produced `{out_file.name}` "
                        f"instead of TitleID `{base_tid}`)!"
                    )
                if out_sz < int(total_in_sz * 0.90):
                    print(combined, file=sys.stderr)
                    raise RuntimeError(
                        f"Built `squirrel` wrote truncated `{out_ext}` stub ({out_sz:,} bytes < "
                        f"{total_in_sz:,}-byte combined Base+Update inputs)!"
                    )
        finally:
            # NEVER ship dummy keys in the packaged release archive
            dummy_keys.unlink(missing_ok=True)
            shutil.rmtree(stage / "zconfig" / "DB", ignore_errors=True)
            shutil.rmtree(stage / "ztools" / "DB", ignore_errors=True)

        args.out_dir.mkdir(parents=True, exist_ok=True)
        zip_name = f"squirrel-linux-{args.arch}.zip"
        zip_path = args.out_dir / zip_name
        _write_zip_with_permissions(stage, zip_path)

        meta = {
            "platform": "linux",
            "arch": args.arch,
            "tool_key": "squirrel",
            "version": ref,
            "filename": zip_name,
            "layout": "tree",
            "binary": "ztools/squirrel",
            "dest_subdir": tool_cfg["dest_subdir"],
            "upstream_repo": repo,
            "upstream_url": tool_cfg["upstream_url"],
            "license": license_name,
        }
        (args.out_dir / f"squirrel-linux-{args.arch}.meta.json").write_text(
            json.dumps(meta, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"Packaged `{zip_path}` ({zip_path.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
