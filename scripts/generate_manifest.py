#!/usr/bin/env python3
"""
Assemble `manifest.json` and `UPSTREAM_SOURCES.md` from built/mirrored tool `.zip` files
and their `.meta.json` sidecars. Verifies archive integrity and computes SHA-256 hashes.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import zipfile


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _verify_zip(path: Path, expected_binary: str) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError(f"Archive missing or empty: {path}")
    with zipfile.ZipFile(path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise RuntimeError(f"Corrupted entry `{bad}` in `{path.name}`")
        names = {n.replace("\\", "/").lstrip("/") for n in zf.namelist()}
        if expected_binary not in names:
            raise RuntimeError(
                f"Expected binary `{expected_binary}` not found in `{path.name}` (entries: {sorted(names)[:10]})"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate volundr-tools manifest.json and UPSTREAM_SOURCES.md.")
    parser.add_argument("--dist-dir", type=Path, required=True, help="Directory holding *.zip and *.meta.json")
    parser.add_argument("--repo", required=True, help="GitHub repo slug (e.g. YoungLordAce/volundr-tools)")
    parser.add_argument("--release-tag", required=True, help="GitHub release tag (e.g. tools-2026.12.03)")
    args = parser.parse_args()

    dist_dir = args.dist_dir
    meta_files = sorted(dist_dir.glob("*.meta.json"))
    if not meta_files:
        raise RuntimeError(f"No `*.meta.json` files found in `{dist_dir}`")

    platforms: dict[str, dict[str, dict[str, dict]]] = {}
    md_rows: list[tuple[str, str, str, str, str, str, str]] = []

    for mf in meta_files:
        meta = json.loads(mf.read_text(encoding="utf-8"))
        plat = meta["platform"]
        arch = meta["arch"]
        tool_key = meta["tool_key"]
        filename = meta["filename"]
        zip_path = dist_dir / filename

        _verify_zip(zip_path, meta["binary"])
        sha256 = _sha256_file(zip_path)
        size = zip_path.stat().st_size
        download_url = f"https://github.com/{args.repo}/releases/download/{args.release_tag}/{filename}"

        entry = {
            "version": meta["version"],
            "filename": filename,
            "url": download_url,
            "sha256": sha256,
            "size": size,
            "layout": meta["layout"],
            "binary": meta["binary"],
            "dest_subdir": meta["dest_subdir"],
            "upstream_repo": meta["upstream_repo"],
            "upstream_url": meta["upstream_url"],
            "license": meta["license"],
        }
        platforms.setdefault(plat, {}).setdefault(arch, {})[tool_key] = entry
        md_rows.append((plat, arch, tool_key, meta["version"], meta["upstream_repo"], meta["license"], sha256[:16]))

    manifest = {
        "schema_version": 1,
        "release_tag": args.release_tag,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": args.repo,
        "platforms": platforms,
    }

    manifest_path = dist_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=False) + "\n", encoding="utf-8")

    # Write human-readable upstream attribution & checksums file for release notes + GPL compliance
    lines = [
        f"# Völundr Tools Release `{args.release_tag}`",
        "",
        "Prebuilt, SHA-256 verified external CLI tools for [Völundr](https://github.com/YoungLordAce/volundr).",
        "Console decryption keys and license databases are **never** included.",
        "",
        "| Platform | Arch | Tool | Version / Ref | Upstream | License | SHA-256 (prefix) |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for plat, arch, tkey, ver, repo_slug, lic, sha_pre in sorted(md_rows):
        lines.append(
            f"| `{plat}` | `{arch}` | `{tkey}` | `{ver}` | [{repo_slug}](https://github.com/{repo_slug}) | {lic} | `{sha_pre}…` |"
        )
    lines.append("")
    (dist_dir / "UPSTREAM_SOURCES.md").write_text("\n".join(lines), encoding="utf-8")

    # Clean `.meta.json` sidecars out of `dist/`? Keep them out of release upload glob (workflow uploads *.zip + manifest.json + UPSTREAM_SOURCES.md)
    print(f"Generated `{manifest_path}` with {len(md_rows)} verified tool artifacts.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
