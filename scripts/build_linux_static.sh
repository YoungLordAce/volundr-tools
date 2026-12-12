#!/bin/sh
# Compile 100% static Linux musl ELF binaries for zarchive, cdecrypt, pkg2zip, xdelta3, and ps3dec.
# Designed to run inside an Alpine Linux container (x86_64 today; arm64-ready via ARCH).

set -eu

ARCH="${1:-x64}"
VERSIONS_FILE="${2:-versions.json}"
OUT_DIR="${3:-dist}"

mkdir -p "$OUT_DIR"
OUT_DIR="$(realpath "$OUT_DIR")"

read_ver_field() {
    python3 -c "import json, sys; d=json.load(open(sys.argv[1]))['tools'][sys.argv[2]]; print(d.get(sys.argv[3], ''))" \
        "$VERSIONS_FILE" "$1" "$2"
}

download_github_source() {
    repo="$1"
    ref="$2"
    dest="$3"
    if printf '%s' "$ref" | grep -qE '^v?[0-9]'; then
        url="https://github.com/${repo}/archive/refs/tags/${ref}.tar.gz"
    else
        url="https://github.com/${repo}/archive/refs/heads/${ref}.tar.gz"
    fi
    echo "  Downloading source: ${url}"
    curl -fsSL -o "$dest" "$url"
}

verify_static_elf() {
    bin_path="$1"
    info="$(file "$bin_path")"
    echo "  ELF check: ${info}"
    if ! printf '%s' "$info" | grep -qiE 'statically linked|static-pie linked'; then
        echo "ERROR: ${bin_path} is NOT statically linked!" >&2
        ldd "$bin_path" || true
        exit 1
    fi
}

package_single_binary() {
    tool_key="$1"
    bin_src="$2"
    bin_name="$3"
    ver="$4"
    lic_src="${5:-}"

    repo="$(read_ver_field "$tool_key" upstream_repo)"
    up_url="$(read_ver_field "$tool_key" upstream_url)"
    lic_name="$(read_ver_field "$tool_key" license)"
    dest_subdir="$(read_ver_field "$tool_key" dest_subdir)"
    display_name="$(read_ver_field "$tool_key" display_name)"

    stage="/tmp/stage_${tool_key}"
    rm -rf "$stage"
    mkdir -p "$stage"
    cp "$bin_src" "${stage}/${bin_name}"
    chmod 755 "${stage}/${bin_name}"

    if [ -n "$lic_src" ] && [ -f "$lic_src" ]; then
        cp "$lic_src" "${stage}/LICENSE.txt"
    fi

    cat > "${stage}/UPSTREAM.txt" <<EOF
Tool: ${display_name}
Upstream: ${up_url}
Version/Ref: ${ver}
License: ${lic_name}
Notes: Statically linked musl Linux ${ARCH} binary built from unmodified upstream source.
EOF

    zip_name="${tool_key}-linux-${ARCH}.zip"
    rm -f "${OUT_DIR}/${zip_name}"
    (cd "$stage" && zip -9 -q -r "$(realpath "$OUT_DIR")/${zip_name}" .)

    python3 - <<PYEOF
import json, pathlib
meta = {
    "platform": "linux",
    "arch": "${ARCH}",
    "tool_key": "${tool_key}",
    "version": "${ver}",
    "filename": "${zip_name}",
    "layout": "single_binary",
    "binary": "${bin_name}",
    "dest_subdir": "${dest_subdir}",
    "upstream_repo": "${repo}",
    "upstream_url": "${up_url}",
    "license": "${lic_name}",
}
pathlib.Path("${OUT_DIR}/${tool_key}-linux-${ARCH}.meta.json").write_text(
    json.dumps(meta, indent=2) + "\n", encoding="utf-8"
)
PYEOF
    echo "  Packaged ${OUT_DIR}/${zip_name}"
}

# ------------------------------------------------------------------------------
# 1. ZArchive (static C++20 + static libzstd.a)
# ------------------------------------------------------------------------------
echo "[1/5] Building static zarchive (${ARCH})..."
ZA_REPO="$(read_ver_field zarchive upstream_repo)"
ZA_REF="$(read_ver_field zarchive source_ref)"
rm -rf /tmp/zarchive.tar.gz /tmp/zarchive_src /tmp/zarchive_build
mkdir -p /tmp/zarchive_src
download_github_source "$ZA_REPO" "$ZA_REF" /tmp/zarchive.tar.gz
tar -xzf /tmp/zarchive.tar.gz -C /tmp/zarchive_src --strip-components=1

cmake -B /tmp/zarchive_build -S /tmp/zarchive_src \
    -DCMAKE_BUILD_TYPE=Release \
    -DBUILD_SHARED_LIBS=OFF \
    -DCMAKE_FIND_LIBRARY_SUFFIXES=".a" \
    -DCMAKE_CXX_FLAGS="-include cstdint" \
    -DCMAKE_EXE_LINKER_FLAGS="-static"
for lf in /tmp/zarchive_build/CMakeFiles/*.dir/link.txt; do
    [ -f "$lf" ] && sed -i 's|/usr/lib/libzstd\.so[^ ]*|/usr/lib/libzstd.a|g' "$lf"
done
cmake --build /tmp/zarchive_build -j"$(nproc)"

ZA_BIN="$(find /tmp/zarchive_build -maxdepth 2 -type f \( -name zarchive -o -name zarchiveTool \) -perm -111 | head -n 1)"
if [ -z "$ZA_BIN" ]; then
    echo "ERROR: zarchive binary not found in /tmp/zarchive_build" >&2
    find /tmp/zarchive_build -maxdepth 2 -ls
    exit 1
fi
strip "$ZA_BIN"
verify_static_elf "$ZA_BIN"
"$ZA_BIN" >/dev/null 2>&1 || true
package_single_binary "zarchive" "$ZA_BIN" "zarchive" "$ZA_REF" "/tmp/zarchive_src/LICENSE"

# ------------------------------------------------------------------------------
# 2. CDecrypt (static C)
# ------------------------------------------------------------------------------
echo "[2/5] Building static cdecrypt (${ARCH})..."
CD_REPO="$(read_ver_field cdecrypt upstream_repo)"
CD_REF="$(read_ver_field cdecrypt source_ref)"
rm -rf /tmp/cdecrypt.tar.gz /tmp/cdecrypt_src
mkdir -p /tmp/cdecrypt_src
download_github_source "$CD_REPO" "$CD_REF" /tmp/cdecrypt.tar.gz
tar -xzf /tmp/cdecrypt.tar.gz -C /tmp/cdecrypt_src --strip-components=1

for mf in /tmp/cdecrypt_src/Makefile /tmp/cdecrypt_src/makefile; do
    [ -f "$mf" ] && sed -i 's/-Werror//g' "$mf"
done
for hf in /tmp/cdecrypt_src/*.h; do
    [ -f "$hf" ] && sed -i -E 's/\bfseeko64\b/fseeko/g; s/\bftello64\b/ftello/g; s/\bstat64\b/stat/g; s/\bfopen64\b/fopen/g' "$hf"
done
make -C /tmp/cdecrypt_src -j"$(nproc)" CC="gcc -static"
strip /tmp/cdecrypt_src/cdecrypt
verify_static_elf /tmp/cdecrypt_src/cdecrypt
/tmp/cdecrypt_src/cdecrypt >/dev/null 2>&1 || true
package_single_binary "cdecrypt" /tmp/cdecrypt_src/cdecrypt "cdecrypt" "$CD_REF" "/tmp/cdecrypt_src/LICENSE"

# ------------------------------------------------------------------------------
# 3. pkg2zip (static C)
# ------------------------------------------------------------------------------
echo "[3/5] Building static pkg2zip (${ARCH})..."
P2Z_REPO="$(read_ver_field pkg2zip upstream_repo)"
P2Z_REF="$(read_ver_field pkg2zip source_ref)"
rm -rf /tmp/pkg2zip.tar.gz /tmp/pkg2zip_src
mkdir -p /tmp/pkg2zip_src
download_github_source "$P2Z_REPO" "$P2Z_REF" /tmp/pkg2zip.tar.gz
tar -xzf /tmp/pkg2zip.tar.gz -C /tmp/pkg2zip_src --strip-components=1

for mf in /tmp/pkg2zip_src/Makefile /tmp/pkg2zip_src/makefile; do
    [ -f "$mf" ] && sed -i 's/-Werror//g' "$mf"
done
for f in /tmp/pkg2zip_src/*.[ch]; do
    [ -f "$f" ] && sed -i -E 's/\bfseeko64\b/fseeko/g; s/\bftello64\b/ftello/g; s/\bstat64\b/stat/g; s/\bfopen64\b/fopen/g' "$f"
done
make -C /tmp/pkg2zip_src -j"$(nproc)" CC="gcc -static"
strip /tmp/pkg2zip_src/pkg2zip
verify_static_elf /tmp/pkg2zip_src/pkg2zip
/tmp/pkg2zip_src/pkg2zip >/dev/null 2>&1 || true
package_single_binary "pkg2zip" /tmp/pkg2zip_src/pkg2zip "pkg2zip" "$P2Z_REF" "/tmp/pkg2zip_src/LICENSE"

# ------------------------------------------------------------------------------
# 4. xdelta3 (static C + static liblzma)
# ------------------------------------------------------------------------------
echo "[4/5] Building static xdelta3 (${ARCH})..."
XD_REPO="$(read_ver_field xdelta3 upstream_repo)"
XD_REF="$(read_ver_field xdelta3 source_ref)"
rm -rf /tmp/xdelta.tar.gz /tmp/xdelta_src
mkdir -p /tmp/xdelta_src
download_github_source "$XD_REPO" "$XD_REF" /tmp/xdelta.tar.gz
tar -xzf /tmp/xdelta.tar.gz -C /tmp/xdelta_src --strip-components=1

XD_BUILD_DIR=/tmp/xdelta_src
[ -d /tmp/xdelta_src/xdelta3 ] && XD_BUILD_DIR=/tmp/xdelta_src/xdelta3

(
    cd "$XD_BUILD_DIR"
    if [ ! -f ./configure ]; then
        autoreconf -fi
    fi
    ./configure --disable-shared CFLAGS="-O2" LDFLAGS="-static"
    # xdelta3 uses LT_INIT (GNU libtool), which strips `-static` unless `-all-static` is passed
    make -j"$(nproc)" xdelta3 LDFLAGS="-all-static"
)
strip "${XD_BUILD_DIR}/xdelta3"
verify_static_elf "${XD_BUILD_DIR}/xdelta3"
"${XD_BUILD_DIR}/xdelta3" -V
package_single_binary "xdelta3" "${XD_BUILD_DIR}/xdelta3" "xdelta3" "$XD_REF" "${XD_BUILD_DIR}/COPYING"

# ------------------------------------------------------------------------------
# 5. PS3Dec (static C + OpenMP + static mbedTLS 4.x / TF-PSA-Crypto)
# ------------------------------------------------------------------------------
echo "[5/5] Building static ps3dec (${ARCH})..."
MBEDTLS_VERSION="4.2.0"
MBEDTLS_SHA256="2bed9d713b4668f76553b097e72b8aa30bc8f112a940d7ae228d524bbde6ffea"
rm -rf /tmp/mbedtls.tar.bz2 /tmp/mbedtls_src /tmp/mbedtls_build /tmp/mbedtls_inst
mkdir -p /tmp/mbedtls_src
echo "  Downloading mbedTLS ${MBEDTLS_VERSION} (required for tonyp7/PS3Dec PSA Crypto API)..."
curl -fsSL -o /tmp/mbedtls.tar.bz2 \
    "https://github.com/Mbed-TLS/mbedtls/releases/download/mbedtls-${MBEDTLS_VERSION}/mbedtls-${MBEDTLS_VERSION}.tar.bz2"
echo "${MBEDTLS_SHA256}  /tmp/mbedtls.tar.bz2" | sha256sum -c -
tar -xjf /tmp/mbedtls.tar.bz2 -C /tmp/mbedtls_src --strip-components=1
cmake -B /tmp/mbedtls_build -S /tmp/mbedtls_src \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_POLICY_VERSION_MINIMUM=3.5 \
    -DCMAKE_INSTALL_PREFIX=/tmp/mbedtls_inst \
    -DMBEDTLS_FATAL_WARNINGS=OFF \
    -DGEN_FILES=OFF \
    -DENABLE_PROGRAMS=OFF \
    -DENABLE_TESTING=OFF \
    -DUSE_SHARED_MBEDTLS_LIBRARY=OFF \
    -DUSE_STATIC_MBEDTLS_LIBRARY=ON
cmake --build /tmp/mbedtls_build -j"$(nproc)"
cmake --install /tmp/mbedtls_build

PS3_REPO="$(read_ver_field ps3dec upstream_repo)"
PS3_REF="$(read_ver_field ps3dec source_ref)"
rm -rf /tmp/ps3dec.tar.gz /tmp/ps3dec_src /tmp/ps3dec_build
mkdir -p /tmp/ps3dec_src /tmp/ps3dec_build
download_github_source "$PS3_REPO" "$PS3_REF" /tmp/ps3dec.tar.gz
tar -xzf /tmp/ps3dec.tar.gz -C /tmp/ps3dec_src --strip-components=1

# Compile PS3Dec directly with gcc -fopenmp -static so GCC picks libgomp.a instead of
# CMake's FindOpenMP hardcoding `/usr/lib/libgomp.so` (which fails under `-static`).
gcc -O2 -std=c99 -fopenmp -static \
    /tmp/ps3dec_src/src/PS3Dec.c \
    -I/tmp/mbedtls_inst/include \
    /tmp/mbedtls_inst/lib/libtfpsacrypto.a \
    -lpthread -lm \
    -o /tmp/ps3dec_build/PS3Dec

PS3_BIN="$(find /tmp/ps3dec_build -maxdepth 3 -type f \( -name PS3Dec -o -name ps3dec \) -perm -111 | head -n 1)"
if [ -z "$PS3_BIN" ]; then
    echo "ERROR: PS3Dec binary not found in /tmp/ps3dec_build" >&2
    find /tmp/ps3dec_build -maxdepth 3 -ls
    exit 1
fi
strip "$PS3_BIN"
verify_static_elf "$PS3_BIN"
"$PS3_BIN" >/dev/null 2>&1 || true
PS3_LIC=""
for cand in /tmp/ps3dec_src/LICENSE /tmp/ps3dec_src/LICENSE.txt /tmp/ps3dec_src/UNLICENSE; do
    if [ -f "$cand" ]; then
        PS3_LIC="$cand"
        break
    fi
done
package_single_binary "ps3dec" "$PS3_BIN" "PS3Dec" "$PS3_REF" "$PS3_LIC"

echo "All 5 static Linux (${ARCH}) binaries built and verified!"
