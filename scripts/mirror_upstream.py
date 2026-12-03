#!/usr/bin/env python3
"""
Fetch and re-package official upstream binary releases for Völundr's mirror (`volundr-tools`).

Preserves exact official upstream executable bytes (zero recompilation of Windows binaries),
repackages everything as clean `.zip` archives with `UPSTREAM.txt` attribution, and emits
`.meta.json` fragments consumed by `generate_manifest.py`.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

USER_AGENT = "Volundr-Tools-Mirror/1.0 (+https://github.com/YoungLordAce/volundr-tools)"


def _http_headers(*, github_api: bool = False) -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT}
    if github_api:
        headers["Accept"] = "application/vnd.github+json"
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"
    return headers


def _fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers=_http_headers(github_api="api.github.com" in url))
    with urllib.request.urlopen(req, timeout=30.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_text(url: str) -> str:
    req = urllib.request.Request(url, headers=_http_headers())
    with urllib.request.urlopen(req, timeout=30.0) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _download(url: str, dest: Path) -> Path:
    print(f"  Downloading {url}")
    headers = {"User-Agent": USER_AGENT}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and "github.com" in url:
        headers["Authorization"] = f"Bearer {token.strip()}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=180.0) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out, length=256 * 1024)
    return dest


def _get_release_json(repo: str, tag: str) -> dict:
    if tag == "latest":
        return _fetch_json(f"https://api.github.com/repos/{repo}/releases/latest")
    return _fetch_json(f"https://api.github.com/repos/{repo}/releases/tags/{tag}")


def _pick_asset(
    release_data: dict,
    patterns: tuple[str, ...],
    *,
    exclude: tuple[str, ...] = (),
) -> tuple[str, str, str]:
    """Return `(asset_name, download_url, resolved_tag)` for the first matching release asset."""
    tag = str(release_data.get("tag_name") or release_data.get("name") or "unknown").strip()
    assets = release_data.get("assets") or []
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for asset in assets:
            name = str(asset.get("name") or "")
            url = str(asset.get("browser_download_url") or "")
            if not name or not url:
                continue
            if any(re.search(ex, name, re.IGNORECASE) for ex in exclude):
                continue
            if rx.search(name):
                return name, url, tag
    avail = [str(a.get("name") or "") for a in assets]
    raise RuntimeError(f"No asset matched {patterns} in release `{tag}`. Available: {avail}")


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            norm = info.filename.replace("\\", "/").lstrip("/")
            if not norm:
                continue
            parts = PurePosixPath(norm).parts
            if ".." in parts:
                raise ValueError(f"Unsafe zip path: {info.filename!r}")
            target = (resolved / Path(*parts)).resolve()
            if not target.is_relative_to(resolved):
                raise ValueError(f"Zip escape: {info.filename!r}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=256 * 1024)


def _safe_extract_tar(tar_path: Path, dest_dir: Path) -> None:
    resolved = dest_dir.resolve()
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf.getmembers():
            norm = member.name.replace("\\", "/").lstrip("/")
            if not norm or member.issym() or member.islnk():
                continue
            parts = PurePosixPath(norm).parts
            if ".." in parts:
                raise ValueError(f"Unsafe tar path: {member.name!r}")
            target = (resolved / Path(*parts)).resolve()
            if not target.is_relative_to(resolved):
                raise ValueError(f"Tar escape: {member.name!r}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is not None:
                    with src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst, length=256 * 1024)


def _extract_7z(seven_zip: str, arc_path: Path, dest_dir: Path, members: list[str] | None = None) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    subcmd = "e" if members else "x"
    cmd = [seven_zip, subcmd, "-y", f"-o{dest_dir}", str(arc_path)]
    if members:
        cmd.extend(members)
    subprocess.run(cmd, check=True)


def _unwrap_single_dir(root: Path) -> Path:
    children = [p for p in root.iterdir() if p.name != "__MACOSX"]
    if len(children) == 1 and children[0].is_dir():
        return children[0]
    return root


def _find_matching_file(root: Path, regex: str) -> Path:
    rx = re.compile(regex, re.IGNORECASE)
    for cand in sorted(root.rglob("*")):
        if cand.is_file() and rx.fullmatch(cand.name):
            return cand
    raise FileNotFoundError(f"No file matching /{regex}/ found inside {root}")


def _write_zip(src_dir: Path, zip_path: Path) -> None:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for item in sorted(src_dir.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(src_dir).as_posix()
            st = item.stat()
            zi = zipfile.ZipInfo(rel)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = (stat.S_IFREG | stat.S_IMODE(st.st_mode)) << 16
            with item.open("rb") as fh:
                zf.writestr(zi, fh.read())


def _write_attribution(stage: Path, *, tool_cfg: dict, version: str, source_url: str) -> None:
    (stage / "UPSTREAM.txt").write_text(
        f"Tool: {tool_cfg['display_name']}\n"
        f"Upstream: {tool_cfg['upstream_url']}\n"
        f"Version/Tag: {version}\n"
        f"Source Asset: {source_url}\n"
        f"License: {tool_cfg['license']}\n",
        encoding="utf-8",
    )


def _emit_meta(
    out_dir: Path,
    *,
    platform_key: str,
    arch: str,
    tool_key: str,
    version: str,
    zip_name: str,
    layout: str,
    binary: str,
    tool_cfg: dict,
) -> None:
    meta = {
        "platform": platform_key,
        "arch": arch,
        "tool_key": tool_key,
        "version": version,
        "filename": zip_name,
        "layout": layout,
        "binary": binary,
        "dest_subdir": tool_cfg["dest_subdir"],
        "upstream_repo": tool_cfg["upstream_repo"],
        "upstream_url": tool_cfg["upstream_url"],
        "license": tool_cfg["license"],
    }
    (out_dir / f"{tool_key}-{platform_key}-{arch}.meta.json").write_text(
        json.dumps(meta, indent=2) + "\n",
        encoding="utf-8",
    )


def _find_dolphin_win_release(channel: str) -> tuple[str, str]:
    try:
        meta = _fetch_json(f"https://dolphin-emu.org/update/latest/{channel}")
        shortrev = str(meta.get("shortrev") or meta.get("version") or "").strip()
        if shortrev and re.fullmatch(r"[A-Za-z0-9._-]+", shortrev):
            return shortrev, f"https://dl.dolphin-emu.org/releases/{shortrev}/dolphin-{shortrev}-x64.7z"
    except Exception:
        pass
    html = _fetch_text("https://dolphin-emu.org/download/")
    matches = re.findall(r"https://dl\.dolphin-emu\.org/releases/([^\s\"'<>]+)/dolphin-[^\s\"'<>]+-x64\.7z", html)
    if not matches:
        raise RuntimeError("Could not locate latest Dolphin Windows x64 `.7z` URL")
    rev = matches[0]
    full = re.findall(r"https://dl\.dolphin-emu\.org/releases/[^\s\"'<>]+-x64\.7z", html)[0]
    return rev, full


def main() -> int:
    parser = argparse.ArgumentParser(description="Mirror verified upstream binaries for volundr-tools.")
    parser.add_argument("--versions", type=Path, required=True, help="Path to versions.json")
    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for zips + meta")
    parser.add_argument("--seven-zip", default="7zz", help="Path to 7zz/7z binary for extracting .7z/.exe SFX")
    args = parser.parse_args()

    versions_data = json.loads(args.versions.read_text(encoding="utf-8"))
    tools = versions_data["tools"]
    out_dir = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    seven_zip = shutil.which(args.seven_zip) or shutil.which("7zz") or shutil.which("7z")
    if not seven_zip:
        raise RuntimeError("`7zz` or `7z` must be installed to extract upstream MAME/Dolphin/7z/NSCB archives.")

    with tempfile.TemporaryDirectory(prefix="volundr_mirror_") as tmp:
        tmp_path = Path(tmp)

        # ------------------------------------------------------------------
        # 1. 7-Zip (Linux x64 `7zz` + Windows x64 portable `7z.exe`/`7z.dll`)
        # ------------------------------------------------------------------
        print("[1/9] Mirroring 7-Zip (Linux x64 & Windows x64)...")
        cfg_7z = tools["7z"]
        rel_7z = _get_release_json(cfg_7z["upstream_repo"], cfg_7z["release_tag"])

        # Linux x64 7zz
        name_l, url_l, tag_7z = _pick_asset(rel_7z, (r"7z.*linux-x64\.tar\.xz$",))
        arc_l = _download(url_l, tmp_path / name_l)
        ext_l = tmp_path / "7z_linux"
        _safe_extract_tar(arc_l, ext_l)
        stage_l = tmp_path / "stage_7z_linux"
        stage_l.mkdir()
        bin_7zz = _find_matching_file(ext_l, r"7zz")
        shutil.copy2(bin_7zz, stage_l / "7zz")
        (stage_l / "7zz").chmod(0o755)
        for lic in ext_l.rglob("License.txt"):
            shutil.copy2(lic, stage_l / "LICENSE.txt")
            break
        _write_attribution(stage_l, tool_cfg=cfg_7z, version=tag_7z, source_url=url_l)
        zip_name = "7z-linux-x64.zip"
        _write_zip(stage_l, out_dir / zip_name)
        _emit_meta(
            out_dir, platform_key="linux", arch="x64", tool_key="7z",
            version=tag_7z, zip_name=zip_name, layout="single_binary", binary="7zz", tool_cfg=cfg_7z,
        )

        # Windows x64 7z.exe + 7z.dll
        name_w, url_w, _ = _pick_asset(rel_7z, (r"7z\d+-x64\.exe$",), exclude=(r"arm",))
        arc_w = _download(url_w, tmp_path / name_w)
        ext_w = tmp_path / "7z_win"
        _extract_7z(seven_zip, arc_w, ext_w)
        stage_w = tmp_path / "stage_7z_win"
        stage_w.mkdir()
        shutil.copy2(_find_matching_file(ext_w, r"7z\.exe"), stage_w / "7z.exe")
        shutil.copy2(_find_matching_file(ext_w, r"7z\.dll"), stage_w / "7z.dll")
        for lic in ext_w.rglob("License.txt"):
            shutil.copy2(lic, stage_w / "LICENSE.txt")
            break
        _write_attribution(stage_w, tool_cfg=cfg_7z, version=tag_7z, source_url=url_w)
        zip_name = "7z-windows-x64.zip"
        _write_zip(stage_w, out_dir / zip_name)
        _emit_meta(
            out_dir, platform_key="windows", arch="x64", tool_key="7z",
            version=tag_7z, zip_name=zip_name, layout="tree", binary="7z.exe", tool_cfg=cfg_7z,
        )

        # ------------------------------------------------------------------
        # 2. chdman (Windows x64 — extracted 3 MB chdman.exe from MAME SFX!)
        # ------------------------------------------------------------------
        print("[2/9] Mirroring chdman (Windows x64)...")
        cfg_chd = tools["chdman"]
        rel_chd = _get_release_json(cfg_chd["upstream_repo"], cfg_chd["release_tag"])
        name_c, url_c, tag_chd = _pick_asset(rel_chd, (r"mame\d+b_x64\.exe$", r"mame\d+b_64bit\.exe$"))
        arc_c = _download(url_c, tmp_path / name_c)
        ext_c = tmp_path / "chdman_win"
        _extract_7z(seven_zip, arc_c, ext_c, members=["chdman.exe"])
        stage_c = tmp_path / "stage_chdman_win"
        stage_c.mkdir()
        shutil.copy2(_find_matching_file(ext_c, r"chdman\.exe"), stage_c / "chdman.exe")
        _write_attribution(stage_c, tool_cfg=cfg_chd, version=tag_chd, source_url=url_c)
        zip_name = "chdman-windows-x64.zip"
        _write_zip(stage_c, out_dir / zip_name)
        _emit_meta(
            out_dir, platform_key="windows", arch="x64", tool_key="chdman",
            version=tag_chd, zip_name=zip_name, layout="single_binary", binary="chdman.exe", tool_cfg=cfg_chd,
        )

        # ------------------------------------------------------------------
        # 3. DolphinTool (Windows x64 — repackaged as universal .zip)
        # ------------------------------------------------------------------
        print("[3/9] Mirroring DolphinTool (Windows x64)...")
        cfg_dol = tools["dolphin"]
        dol_ver, dol_url = _find_dolphin_win_release(cfg_dol.get("channel", "beta"))
        arc_d = _download(dol_url, tmp_path / Path(dol_url).name)
        ext_d = tmp_path / "dolphin_win"
        _extract_7z(seven_zip, arc_d, ext_d)
        inner_d = _unwrap_single_dir(ext_d)
        if not (inner_d / "DolphinTool.exe").is_file():
            raise FileNotFoundError(f"DolphinTool.exe not found inside {inner_d}")
        _write_attribution(inner_d, tool_cfg=cfg_dol, version=dol_ver, source_url=dol_url)
        zip_name = "dolphin-windows-x64.zip"
        _write_zip(inner_d, out_dir / zip_name)
        _emit_meta(
            out_dir, platform_key="windows", arch="x64", tool_key="dolphin",
            version=dol_ver, zip_name=zip_name, layout="tree", binary="DolphinTool.exe", tool_cfg=cfg_dol,
        )

        # ------------------------------------------------------------------
        # 4. PSXPackager (Linux x64 & Windows x64 CLI + Resources/)
        # ------------------------------------------------------------------
        print("[4/9] Mirroring PSXPackager (Linux x64 & Windows x64)...")
        cfg_psx = tools["psxpackager"]
        rel_psx = _get_release_json(cfg_psx["upstream_repo"], cfg_psx["release_tag"])
        for plat_key, pats, exe_name in (
            ("linux", (r"psxpackager.*linux.*x64.*\.(?:tar\.gz|zip)$", r"linux-x64.*\.(?:tar\.gz|zip)$"), "psxpackager"),
            ("windows", (r"psxpackager.*win.*x64.*\.zip$", r"win-x64.*\.zip$"), "psxpackager.exe"),
        ):
            name_p, url_p, tag_psx = _pick_asset(rel_psx, pats, exclude=(r"gui",))
            arc_p = _download(url_p, tmp_path / f"{plat_key}_{name_p}")
            ext_p = tmp_path / f"psx_{plat_key}"
            ext_p.mkdir()
            if arc_p.name.lower().endswith(".zip"):
                _safe_extract_zip(arc_p, ext_p)
            else:
                _safe_extract_tar(arc_p, ext_p)
            inner_p = _unwrap_single_dir(ext_p)
            exe_file = inner_p / exe_name
            if not exe_file.is_file():
                raise FileNotFoundError(f"{exe_name} not found inside {inner_p}")
            if plat_key == "linux":
                exe_file.chmod(0o755)
            _write_attribution(inner_p, tool_cfg=cfg_psx, version=tag_psx, source_url=url_p)
            zip_name = f"psxpackager-{plat_key}-x64.zip"
            _write_zip(inner_p, out_dir / zip_name)
            _emit_meta(
                out_dir, platform_key=plat_key, arch="x64", tool_key="psxpackager",
                version=tag_psx, zip_name=zip_name, layout="tree", binary=exe_name, tool_cfg=cfg_psx,
            )

        # ------------------------------------------------------------------
        # 5. NSC_Builder squirrel (Windows x64 — repackaged as .zip)
        # ------------------------------------------------------------------
        print("[5/9] Mirroring NSC_Builder squirrel (Windows x64)...")
        cfg_sq = tools["squirrel"]
        rel_sq = _get_release_json(cfg_sq["upstream_repo"], cfg_sq["release_tag"])
        name_sq, url_sq, tag_sq = _pick_asset(
            rel_sq,
            (r"NSCB.*x64.*\.zip$", r"NSCB.*\.zip$", r"NSCB.*x64.*\.7z$", r"NSCB.*\.7z$"),
        )
        arc_sq = _download(url_sq, tmp_path / name_sq)
        ext_sq = tmp_path / "nscb_win"
        ext_sq.mkdir()
        if arc_sq.suffix.lower() == ".zip":
            _safe_extract_zip(arc_sq, ext_sq)
        else:
            _extract_7z(seven_zip, arc_sq, ext_sq)
        inner_sq = _unwrap_single_dir(ext_sq)
        if not (inner_sq / "ztools" / "squirrel.exe").is_file():
            raise FileNotFoundError(f"ztools/squirrel.exe not found inside {inner_sq}")
        _write_attribution(inner_sq, tool_cfg=cfg_sq, version=tag_sq, source_url=url_sq)
        zip_name = "squirrel-windows-x64.zip"
        _write_zip(inner_sq, out_dir / zip_name)
        _emit_meta(
            out_dir, platform_key="windows", arch="x64", tool_key="squirrel",
            version=tag_sq, zip_name=zip_name, layout="tree", binary="ztools/squirrel.exe", tool_cfg=cfg_sq,
        )

        # ------------------------------------------------------------------
        # 6-9. Single-binary Windows CLI tools (zarchive, cdecrypt, pkg2zip, xdelta3)
        # ------------------------------------------------------------------
        single_win_specs = (
            (
                "zarchive",
                (r"zarchive.*win.*\.zip$", r"zarchive.*\.exe$", r"\.zip$"),
                (r"linux", r"mac", r"source"),
                r"zarchive\.exe",
                "zarchive.exe",
            ),
            (
                "cdecrypt",
                (r"cdecrypt.*win.*\.zip$", r"cdecrypt.*\.exe$", r"\.zip$"),
                (r"linux", r"mac", r"source"),
                r"cdecrypt\.exe",
                "cdecrypt.exe",
            ),
            (
                "pkg2zip",
                (r"pkg2zip.*win64.*\.zip$", r"pkg2zip.*x64.*\.zip$", r"pkg2zip.*win.*\.zip$", r"^pkg2zip\.zip$", r"pkg2zip.*\.zip$"),
                (r"linux", r"mac", r"darwin", r"arm", r"source"),
                r"pkg2zip\.exe",
                "pkg2zip.exe",
            ),
            (
                "xdelta3",
                (r"xdelta3.*x86_64.*\.zip$", r"xdelta3.*win.*64.*\.zip$", r"xdelta3.*win.*\.zip$", r"xdelta3.*64.*\.exe$"),
                (r"linux", r"mac", r"darwin", r"i686", r"source"),
                r"xdelta3.*\.exe",
                "xdelta3.exe",
            ),
        )

        for idx, (tkey, pats, excl, inner_rx, out_exe) in enumerate(single_win_specs, start=6):
            print(f"[{idx}/9] Mirroring {tkey} (Windows x64)...")
            tcfg = tools[tkey]
            rel_t = _get_release_json(tcfg["upstream_repo"], tcfg["release_tag"])
            aname, aurl, atag = _pick_asset(rel_t, pats, exclude=excl)
            dl = _download(aurl, tmp_path / f"{tkey}_{aname}")
            stage_t = tmp_path / f"stage_{tkey}_win"
            stage_t.mkdir()
            if dl.suffix.lower() == ".exe":
                shutil.copy2(dl, stage_t / out_exe)
            elif dl.suffix.lower() == ".zip":
                ext_t = tmp_path / f"ext_{tkey}_win"
                ext_t.mkdir()
                _safe_extract_zip(dl, ext_t)
                shutil.copy2(_find_matching_file(ext_t, inner_rx), stage_t / out_exe)
            else:
                raise RuntimeError(f"Unsupported Windows asset `{aname}` for {tkey}")
            _write_attribution(stage_t, tool_cfg=tcfg, version=atag, source_url=aurl)
            zip_name = f"{tkey}-windows-x64.zip"
            _write_zip(stage_t, out_dir / zip_name)
            _emit_meta(
                out_dir, platform_key="windows", arch="x64", tool_key=tkey,
                version=atag, zip_name=zip_name, layout="single_binary", binary=out_exe, tool_cfg=tcfg,
            )

    print("All upstream binaries mirrored cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
