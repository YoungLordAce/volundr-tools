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
    Apply minimal, surgical compatibility patches to upstream NSC_Builder for Python 3.11+
    and PyInstaller --onefile execution:

      1. `squirrel.py`: anchor `os.chdir(...)` to `sys.executable` when frozen instead of
         `/tmp/_MEIxxxxx/` so `keys.txt` and `../zconfig` resolve beside the executable.
      2. `Fs/Type.py` & `nutFs/Type.py` (any `IntEnum` subclass in `ztools/`): restore
         Python 3.7-3.10 `Enum.__str__` formatting (`'Content.META'` instead of `'1'`).
         Python 3.11 PEP 663 changed `IntEnum.__str__` to `int.__str__`, which silently
         breaks all 200+ `str(nca.header.contentType) == 'Content.META'` checks in
         NSC_Builder and causes empty 62 KB `UNKNOWN.xci` outputs!
      3. `lib/Keys.py`: bump `range(20)` -> `range(32)` so modern Switch FW 20+ master keys
         (`master_key_14`..`master_key_1f`) never raise `IndexError`.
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
    squirrel_py.write_text(sq_src.replace(old_chdir, patched_chdir, 1), encoding="utf-8")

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

    # Bump key generation slots in `lib/Keys.py` from 20 -> 32 for Switch FW 20+ support
    keys_py = ztools_dir / "lib" / "Keys.py"
    if keys_py.is_file():
        ksrc = keys_py.read_text(encoding="utf-8", errors="replace")
        if "range(20)" in ksrc:
            keys_py.write_text(ksrc.replace("range(20)", "range(32)"), encoding="utf-8")
            print("Patched lib/Keys.py key generation range(20) -> range(32)")


def _build_synthetic_switch_nsp(nsp_path: Path, keys_map: dict[str, str], title_id_hex: str = "0100000000010000") -> None:
    """
    Synthesize a minimal, cryptographically valid Switch `.nsp` (PFS0 containing a real
    AES-XTS-encrypted `Content.META` `.cnmt.nca` and a 64 KiB `Content.PROGRAM` `.nca`)
    for end-to-end functional smoke-testing of `squirrel -dmul calculate -t xci`.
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

    header_key = bytes.fromhex(keys_map["header_key"])
    kak_app = _derive_kek(
        bytes.fromhex(keys_map["key_area_key_application_source"]),
        bytes.fromhex(keys_map["master_key_00"]),
        bytes.fromhex(keys_map["aes_kek_generation_source"]),
        bytes.fromhex(keys_map["aes_key_generation_source"]),
    )
    enc_keyblock = AES.new(kak_app, AES.MODE_ECB).encrypt(bytes(range(64)))
    tid_le = bytes.fromhex(title_id_hex)[::-1]

    def _make_nca(content_type: int, sec0_payload: bytes, fs_type: int = 0) -> bytes:
        aligned_len = ((len(sec0_payload) + 0x1FF) // 0x200) * 0x200
        padded_payload = sec0_payload + b"\x00" * (aligned_len - len(sec0_payload))
        total_size = 0xC00 + len(padded_payload)
        hdr = bytearray(0xC00)
        hdr[0x200:0x204] = b"NCA3"
        hdr[0x204] = 0  # isGameCard
        hdr[0x205] = content_type
        hdr[0x206] = 0  # cryptoType
        hdr[0x207] = 0  # keyIndex (application)
        hdr[0x208:0x210] = struct.pack("<Q", total_size)
        hdr[0x210:0x218] = tid_le
        hdr[0x220] = 0  # cryptoType2
        hdr[0x240:0x248] = struct.pack("<II", 0xC00 // 0x200, total_size // 0x200)
        hdr[0x300:0x340] = enc_keyblock
        if fs_type:
            hdr[0x403] = fs_type  # 2=PFS0, 3=ROMFS
            hdr[0x404] = 1  # Crypto.NONE
            hdr[0x440:0x448] = struct.pack("<Q", 0)
            hdr[0x448:0x450] = struct.pack("<Q", len(sec0_payload))
        return _xts_encrypt(header_key, bytes(hdr)) + padded_payload

    prog_nca_id = bytes.fromhex("11" * 16)
    prog_nca_name = prog_nca_id.hex() + ".nca"
    prog_nca_bytes = _make_nca(content_type=0, sec0_payload=b"VOLUNDR_SWITCH_TEST_DATA" * 3000, fs_type=0)

    # Minimal Content.CONTROL NCA (contentType=2) with zeroed section so get_title() falls back cleanly
    ctrl_nca_id = bytes.fromhex("33" * 16)
    ctrl_nca_name = ctrl_nca_id.hex() + ".nca"
    ctrl_nca_bytes = _make_nca(content_type=2, sec0_payload=b"\x00" * 0x1000, fs_type=0)

    # Build CNMT referencing prog_nca_bytes + ctrl_nca_bytes
    cnmt = bytearray(0x30 + 2 * 0x38)
    cnmt[0x00:0x08] = tid_le
    cnmt[0x08:0x0C] = struct.pack("<I", 0)  # version 0
    cnmt[0x0C] = 0x80  # Application
    cnmt[0x0E:0x10] = struct.pack("<H", 0x10)  # extended header offset
    cnmt[0x10:0x12] = struct.pack("<H", 2)  # 2 content entries
    cnmt[0x12:0x14] = struct.pack("<H", 0)  # 0 meta entries
    # Content entry 0: Program
    cnmt[0x30 + 0x20 : 0x30 + 0x30] = prog_nca_id
    cnmt[0x30 + 0x30 : 0x30 + 0x36] = len(prog_nca_bytes).to_bytes(6, "little")
    cnmt[0x30 + 0x36] = 1  # Content.PROGRAM
    # Content entry 1: Control
    cnmt[0x68 + 0x20 : 0x68 + 0x30] = ctrl_nca_id
    cnmt[0x68 + 0x30 : 0x68 + 0x36] = len(ctrl_nca_bytes).to_bytes(6, "little")
    cnmt[0x68 + 0x36] = 3  # Content.CONTROL

    cnmt_pfs0 = _pfs0([(f"Application_{title_id_hex.lower()}.cnmt", bytes(cnmt))])
    meta_nca_name = ("22" * 16) + ".cnmt.nca"
    meta_nca_bytes = _make_nca(content_type=1, sec0_payload=cnmt_pfs0, fs_type=2)

    nsp_bytes = _pfs0([
        (meta_nca_name, meta_nca_bytes),
        (ctrl_nca_name, ctrl_nca_bytes),
        (prog_nca_name, prog_nca_bytes),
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

        # Smoke test 2: End-to-end `-dmul calculate -t xci` merge against a real AES-XTS
        # encrypted synthetic Switch `.nsp` (exercises full import graph, `keys.txt` loading,
        # `IntEnum.__str__` `Content.META` detection, CNMT parsing, and XCI payload assembly!).
        dummy_keys = stage / "ztools" / "keys.txt"
        dummy_keys_map = {
            "header_key": "00" * 16 + "11" * 16,
            "aes_kek_generation_source": "22" * 16,
            "aes_key_generation_source": "33" * 16,
            "key_area_key_application_source": "44" * 16,
            "key_area_key_ocean_source": "55" * 16,
            "key_area_key_system_source": "66" * 16,
            "titlekek_source": "77" * 16,
            "master_key_00": "88" * 16,
        }
        dummy_keys.write_text(
            "\n".join(f"{k} = {v}" for k, v in dummy_keys_map.items()) + "\n",
            encoding="utf-8",
        )
        test_tid = "0100000000010000"
        dummy_nsp = tmp_path / f"SmokeTest [{test_tid}][v0].nsp"
        _build_synthetic_switch_nsp(dummy_nsp, dummy_keys_map, title_id_hex=test_tid)
        dummy_mlist = tmp_path / "smoke_mlist.txt"
        dummy_mlist.write_text(str(dummy_nsp.resolve()) + "\n", encoding="utf-8")
        dummy_out = tmp_path / "smoke_out"
        dummy_out.mkdir()
        try:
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
                    "-t", "xci",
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
            print(f"Smoke test (-dmul calculate -t xci) exit code: {proc2.returncode}")
            if proc2.returncode != 0 or "ModuleNotFoundError" in combined or "ImportError" in combined:
                print(combined, file=sys.stderr)
                raise RuntimeError(f"Built `squirrel` failed during `-dmul calculate -t xci` smoke test (rc={proc2.returncode})!")
            if "keys.txt missing" in combined.lower():
                print(combined, file=sys.stderr)
                raise RuntimeError("Built `squirrel` failed to locate `ztools/keys.txt` (keys.txt missing)!")

            xcis = sorted(dummy_out.glob("*.xci"))
            if not xcis:
                print(combined, file=sys.stderr)
                raise RuntimeError("Built `squirrel` produced no `.xci` during end-to-end smoke test!")
            out_xci = xcis[0]
            out_sz = out_xci.stat().st_size
            in_sz = dummy_nsp.stat().st_size
            print(f"Smoke test produced: `{out_xci.name}` ({out_sz:,} bytes from {in_sz:,}-byte synthetic NSP)")
            if out_xci.stem.upper().startswith("UNKNOWN") or test_tid not in out_xci.name.upper():
                print(combined, file=sys.stderr)
                raise RuntimeError(
                    f"Built `squirrel` failed to parse Content.META/CNMT (produced `{out_xci.name}` instead of TitleID `{test_tid}`)!"
                )
            if out_sz < in_sz:
                print(combined, file=sys.stderr)
                raise RuntimeError(
                    f"Built `squirrel` wrote truncated/empty XCI stub ({out_sz:,} bytes < {in_sz:,}-byte input NSP)!"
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
