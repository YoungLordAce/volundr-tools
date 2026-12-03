# Völundr Tools Mirror (`volundr-tools`)

Prebuilt, SHA-256 verified external CLI tool bundles for **[Völundr](https://github.com/YoungLordAce/volundr)** (Linux `x64` & Windows `x64`, with schema support for `arm64` in the future).

This repository **does not fork or store third-party source code**. Instead, a manual GitHub Actions workflow ([`build-tools.yml`](.github/workflows/build-tools.yml)) fetches pinned, verified upstream releases and builds portable Linux binaries in the cloud:

- **Linux (`x64`)**:
  - **Static `musl` ELF binaries** (zero shared-library dependencies; runs on Fedora, Ubuntu, Debian, Arch, SteamOS, Bazzite, NixOS, Docker): `zarchive`, `cdecrypt`, `pkg2zip`, `xdelta3`
  - **Standalone PyInstaller binary** (built on glibc 2.35 / Python 3.11 so it runs on bleeding-edge distros like Fedora 45 / Python 3.15 without needing older Python or compilers): `squirrel` (NSC_Builder + `zconfig/`)
  - **Mirrored official upstream binaries**: `7zz`, `psxpackager`
  - *(Note: `chdman` and `dolphin-tool` on Linux continue to be installed via your distro package manager: `mame-tools` and `dolphin-emu-tool`.)*
- **Windows (`x64`)**:
  - **Mirrored official upstream binaries** (exact upstream executables re-packaged as standard `.zip` archives with SHA-256 checksums, serving as a fast mirror for `chdman.exe` and an automatic fallback whenever an upstream URL changes or hits GitHub API rate limits): `7z`, `chdman`, `dolphin`, `psxpackager`, `squirrel`, `zarchive`, `cdecrypt`, `pkg2zip`, `xdelta3`.

> **Important:** Console decryption keys (`prod.keys`, `keys.txt`, `aes_keys.txt`, `boot9.bin`, `seeddb.bin`) and license databases (`PSV_*.tsv`) are **never** hosted or bundled here. Users must supply their own files dumped from hardware they own.

## Manifest URL

Völundr fetches the latest tool manifest directly (zero `api.github.com` calls):

```text
https://github.com/YoungLordAce/volundr-tools/releases/latest/download/manifest.json
```

## Updating the Mirror

1. (Optional) Edit [`versions.json`](versions.json) if you want to pin a specific upstream tag or commit.
2. Open the **Actions** tab on GitHub → select **Build & Publish Völundr Tools** → click **Run workflow**.
3. The workflow compiles the Linux tools, mirrors the Windows releases, runs container smoke tests, generates `manifest.json` + `UPSTREAM_SOURCES.md`, and publishes a dated GitHub Release.

## Upstream Projects & Licenses

All tools remain the copyright and license of their respective authors. Every release archive includes upstream attribution and license details (`UPSTREAM.txt`).

| Tool | Upstream Repository | License |
| :--- | :--- | :--- |
| **7-Zip** (`7z` / `7zz`) | https://github.com/ip7z/7zip | LGPL-2.1-or-later + unRAR |
| **chdman** (MAME) | https://github.com/mamedev/mame | GPL-2.0-or-later |
| **DolphinTool** | https://github.com/dolphin-emu/dolphin | GPL-2.0-or-later |
| **PSXPackager** | https://github.com/RupertAvery/PSXPackager | MIT |
| **NSC_Builder** (`squirrel`) | https://github.com/julesontheroad/NSC_BUILDER | MIT |
| **ZArchive** | https://github.com/Exzap/ZArchive | MIT |
| **CDecrypt** | https://github.com/VitaSmith/cdecrypt | GPL-3.0-or-later |
| **pkg2zip** | https://github.com/lusid1/pkg2zip | Unlicense |
| **xdelta3** | https://github.com/jmacd/xdelta-gpl | GPL-2.0-or-later |
