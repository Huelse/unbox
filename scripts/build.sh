#!/usr/bin/env bash
# 构建 Unbox 的 .fpk 应用包（双架构分别出包）。
#
# 用法：
#   scripts/build.sh                    # 两种架构都打
#   scripts/build.sh x86                # 只打 x86
#   scripts/build.sh arm                # 只打 arm
#   scripts/build.sh --with-python312   # 声明依赖应用中心的 python312 运行时
#
# 之所以先把包内容复制到 build/pkg-<arch>/ 再调 fnpack，而不是直接在仓库根目录构建：
# 仓库根还放着 7-zip/ 源二进制、tests/、scripts/、docs/、.devrun/ 这些不该进包的东西，
# fnpack 会把整个目录打进去。

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

BUILD_DIR="${ROOT}/build"
DIST_DIR="${ROOT}/dist"
WITH_PYTHON312=0
TARGETS=()

for arg in "$@"; do
    case "${arg}" in
        --with-python312) WITH_PYTHON312=1 ;;
        x86|arm)          TARGETS+=("${arg}") ;;
        -h|--help)        sed -n '2,16p' "${BASH_SOURCE[0]}"; exit 0 ;;
        *)                echo "未知参数：${arg}" >&2; exit 1 ;;
    esac
done
[ ${#TARGETS[@]} -eq 0 ] && TARGETS=(x86 arm)

command -v fnpack >/dev/null 2>&1 || {
    echo "找不到 fnpack。它需要在飞牛 fnOS 机器上运行：" >&2
    echo "  scp -r . user@nas:/tmp/unbox-src && ssh user@nas 'cd /tmp/unbox-src && scripts/build.sh'" >&2
    exit 1
}

VERSION="$(sed -n 's/^version=//p' manifest | tr -d '[:space:]')"
[ -n "${VERSION}" ] || { echo "manifest 里没读到 version" >&2; exit 1; }

# 打包源里应当包含的内容；其余一律不进包
PACK_ITEMS=(manifest cmd config wizard app ICON.PNG ICON_256.PNG)

seven_zip_for() {
    case "$1" in
        x86) echo "7-zip/x86_64/7z2602.7zzs" ;;
        arm) echo "7-zip/arm64/7z2602.7zzs" ;;
    esac
}

build_one() {
    local arch="$1"
    local stage="${BUILD_DIR}/pkg-${arch}"
    local binary
    binary="$(seven_zip_for "${arch}")"

    echo "==> 构建 ${arch}（版本 ${VERSION}）"

    if [ ! -f "${binary}" ]; then
        echo "缺少 7zz 二进制：${binary}" >&2
        echo "该文件由 git-lfs 管理，请先执行 git lfs pull" >&2
        return 1
    fi
    # git-lfs 未拉取时留下的是几百字节的指针文件，直接打进包会在装机后才暴露
    if head -c 40 "${binary}" | grep -q 'git-lfs'; then
        echo "${binary} 是 git-lfs 指针文件而不是真正的二进制，请执行 git lfs pull" >&2
        return 1
    fi

    rm -rf "${stage}"
    mkdir -p "${stage}"
    for item in "${PACK_ITEMS[@]}"; do
        [ -e "${item}" ] || { echo "缺少打包内容：${item}" >&2; return 1; }
        cp -a "${item}" "${stage}/"
    done

    # 卸载清理脚本随包分发，安装后由 cmd/uninstall_init 复制到 /tmp
    mkdir -p "${stage}/app/scripts"
    cp -a scripts/cleanup-unbox.sh "${stage}/app/scripts/"

    # 按架构放入 7zz
    mkdir -p "${stage}/app/bin"
    cp -f "${binary}" "${stage}/app/bin/7zz"
    chmod +x "${stage}/app/bin/7zz"

    # 清掉不该进包的开发产物
    find "${stage}" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
    find "${stage}" -name '.DS_Store' -delete 2>/dev/null || true
    find "${stage}" -name '*.pyc' -delete 2>/dev/null || true
    rm -f "${stage}/app/app.sock"

    # 生命周期脚本没有执行位是最常见的打包失败原因
    chmod +x "${stage}"/cmd/*
    chmod +x "${stage}/app/server/server.py" "${stage}/app/scripts/cleanup-unbox.sh"

    # 架构与可选的运行时依赖写进 manifest
    sed -i "s/^platform=.*/platform=${arch}/" "${stage}/manifest"
    if [ "${WITH_PYTHON312}" = "1" ]; then
        if grep -q '^install_dep_apps=' "${stage}/manifest"; then
            sed -i "s/^install_dep_apps=.*/install_dep_apps=python312/" "${stage}/manifest"
        else
            echo "install_dep_apps=python312" >> "${stage}/manifest"
        fi
        echo "    已声明依赖 python312"
    fi

    ( cd "${stage}" && fnpack build )

    mkdir -p "${DIST_DIR}"
    local produced
    produced="$(find "${stage}" -maxdepth 1 -name '*.fpk' | head -n 1)"
    [ -n "${produced}" ] || { echo "fnpack 没有产出 .fpk" >&2; return 1; }

    local final="${DIST_DIR}/Unbox_${VERSION}_${arch}.fpk"
    mv -f "${produced}" "${final}"
    echo "    产物：${final}（$(du -h "${final}" | cut -f1)）"

    # 拿自己解自己做冒烟测试：fpk 本质是压缩包，结构不对这里就能发现
    verify_package "${final}" "${arch}"
}

verify_package() {
    # 拿自己解自己做冒烟测试。.fpk 是两层结构：外层 gzip(tar) 放 manifest / cmd /
    # config / wizard / ICON，应用自身的内容单独压在里面的 app.tgz 里。
    local package="$1"
    local check_dir="${BUILD_DIR}/verify"
    rm -rf "${check_dir}"
    mkdir -p "${check_dir}/app"

    if ! tar --warning=no-timestamp -xzf "${package}" -C "${check_dir}"; then
        echo "    ✗ 无法解开 .fpk（外层）" >&2
        return 1
    fi
    if [ ! -f "${check_dir}/app.tgz" ]; then
        echo "    ✗ 包内没有 app.tgz" >&2
        return 1
    fi
    if ! tar --warning=no-timestamp -xzf "${check_dir}/app.tgz" -C "${check_dir}/app"; then
        echo "    ✗ 无法解开 app.tgz" >&2
        return 1
    fi

    local missing=0
    local required
    for required in manifest cmd/main cmd/install_init cmd/uninstall_init \
                    config/privilege config/resource wizard/install \
                    app/ui/config app/ui/images/icon_64.png app/ui/images/icon_256.png \
                    app/server/server.py app/server/unbox/security.py \
                    app/www/index.html app/www/assets/app.js \
                    app/bin/7zz app/scripts/cleanup-unbox.sh \
                    app/LICENSES/7-Zip-License.txt
    do
        if [ ! -e "${check_dir}/${required}" ]; then
            echo "    ✗ 包内缺少 ${required}" >&2
            missing=1
        fi
    done

    # 生命周期脚本缺执行位是最常见的装机失败原因，必须在出包前就发现
    for required in cmd/main cmd/install_init cmd/install_callback cmd/uninstall_init \
                    cmd/uninstall_callback cmd/upgrade_init cmd/upgrade_callback \
                    cmd/config_init cmd/config_callback app/bin/7zz
    do
        if [ -e "${check_dir}/${required}" ] && [ ! -x "${check_dir}/${required}" ]; then
            echo "    ✗ ${required} 没有执行权限" >&2
            missing=1
        fi
    done

    # 打进包的 7zz 必须与目标架构一致
    local want_arch
    case "$2" in
        x86) want_arch="x86-64" ;;
        arm) want_arch="aarch64" ;;
    esac
    if command -v file >/dev/null 2>&1 && [ -n "${want_arch}" ]; then
        if ! file -b "${check_dir}/app/bin/7zz" | grep -q "${want_arch}"; then
            echo "    ✗ app/bin/7zz 不是 ${want_arch} 架构：$(file -b "${check_dir}/app/bin/7zz")" >&2
            missing=1
        fi
    fi

    # manifest 的架构声明也要对得上。
    # 注意 fnpack 会把 manifest 重排成 `key<若干空格>= value` 的对齐格式并追加
    # checksum 字段，所以这里不能按 `platform=x86` 精确匹配。
    if ! grep -Eq "^platform[[:space:]]*=[[:space:]]*$2[[:space:]]*$" "${check_dir}/manifest"; then
        echo "    ✗ manifest 的 platform 不是 $2" >&2
        missing=1
    fi

    # 开发产物不该进包
    if find "${check_dir}" -name '__pycache__' -o -name '.DS_Store' -o -name '*.pyc' \
        | grep -q .; then
        echo "    ✗ 包内混入了 __pycache__ / .DS_Store / *.pyc" >&2
        missing=1
    fi

    [ "${missing}" = "0" ] && echo "    ✓ 包结构校验通过"
    rm -rf "${check_dir}"
    return "${missing}"
}

rm -rf "${BUILD_DIR}"
for target in "${TARGETS[@]}"; do
    build_one "${target}"
done

echo
echo "全部完成，产物在 ${DIST_DIR}/"
ls -1 "${DIST_DIR}" 2>/dev/null || true
