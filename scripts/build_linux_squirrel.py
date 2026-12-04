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
import shutil
import stat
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
    even if upstream scripts inspect `__file__` or `sys.executable`.
    """
    hook_code = """\
import os
import sys

# When frozen with PyInstaller --onefile, `sys.executable` lives in `tools/nscb/ztools/squirrel`.
# Ensure `ztools/` and its parent `nscb/` are accessible and avoid crashing on Windows-only modules.
if getattr(sys, "frozen", False):
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    if exe_dir not in sys.path:
        sys.path.insert(0, exe_dir)
"""
    hook_path.write_text(hook_code, encoding="utf-8")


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

        # Upstream `squirrel.py` calls `os.chdir(os.path.dirname(os.path.abspath(__file__)))`.
        # Inside PyInstaller --onefile, `__file__` points to `/tmp/_MEIxxxxx/`, breaking
        # `keys.txt` and `../zconfig` lookup! Anchor frozen binaries to `sys.executable`.
        sq_src = squirrel_py.read_text(encoding="utf-8", errors="replace")
        patched_chdir = (
            "os.chdir(os.path.dirname(os.path.abspath("
            "sys.executable if getattr(sys, 'frozen', False) else __file__)))"
        )
        old_chdir = "os.chdir(os.path.dirname(os.path.abspath(__file__)))"
        if old_chdir not in sq_src:
            raise RuntimeError("Could not find expected `os.chdir(...)` line in upstream squirrel.py")
        squirrel_py.write_text(sq_src.replace(old_chdir, patched_chdir, 1), encoding="utf-8")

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

        # Smoke test 2: Exercise the full `-t xci` import graph (sq_tools, Fs, nutFs, nutdb,
        # googletrans) and verify `keys.txt` beside `ztools/squirrel` is actually loaded!
        dummy_keys = stage / "ztools" / "keys.txt"
        dummy_mlist = tmp_path / "empty_mlist.txt"
        dummy_out = tmp_path / "smoke_out"
        dummy_out.mkdir()
        dummy_mlist.write_text("", encoding="utf-8")
        dummy_keys.write_text(
            "\n".join([
                "header_key = " + "0" * 64,
                "aes_kek_generation_source = " + "1" * 32,
                "aes_key_generation_source = " + "2" * 32,
                "key_area_key_application_source = " + "3" * 32,
                "key_area_key_ocean_source = " + "4" * 32,
                "key_area_key_system_source = " + "5" * 32,
                "titlekek_source = " + "6" * 32,
                "master_key_00 = " + "7" * 32,
            ]) + "\n",
            encoding="utf-8",
        )
        try:
            proc2 = subprocess.run(
                [
                    str(stage / "ztools" / "squirrel"),
                    "-t", "xci",
                    "-o", str(dummy_out),
                    "-tfile", str(dummy_mlist),
                ],
                cwd=str(stage),
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )
            combined = f"{proc2.stdout}\n{proc2.stderr}"
            print(f"Smoke test (-t xci imports & keys) exit code: {proc2.returncode}")
            if "ModuleNotFoundError" in combined or "ImportError" in combined:
                print(combined, file=sys.stderr)
                raise RuntimeError("Built `squirrel` hit a missing module during `-t xci` smoke test!")
            if "keys.txt missing" in combined.lower():
                print(combined, file=sys.stderr)
                raise RuntimeError("Built `squirrel` failed to locate `ztools/keys.txt` (keys.txt missing)!")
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
