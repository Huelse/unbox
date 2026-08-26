#!/usr/bin/env bash
# Unbox 卸载残留清理。
#
# 由 cmd/uninstall_init 复制到 /tmp，再由 cmd/uninstall_callback 调用
# （卸载后阶段应用目录可能已经不存在，所以脚本必须先复制出去）。
# 也可以在卸载不干净时手工执行。
#
# 只清理 Unbox 自己的目录。用户解压出来的文件在用户自己的目录里，不属于本应用，
# 绝不触碰。

set -u

APPNAME="Unbox"
USERNAME="unbox"
GROUPNAME="unbox"

log() { echo "[cleanup-unbox] $*"; }

# 1. 各存储空间下的应用目录
for base in /vol*/@appconf /vol*/@appdata /vol*/@apptemp /vol*/@apphome /vol*/@appmeta /vol*/@appcenter; do
    target="${base}/${APPNAME}"
    if [ -d "${target}" ]; then
        log "删除 ${target}"
        rm -rf -- "${target}"
    fi
done

# 2. 安装根目录（含 target/etc/var/tmp/home 等软链）
if [ -d "/var/apps/${APPNAME}" ]; then
    log "删除 /var/apps/${APPNAME}"
    rm -rf -- "/var/apps/${APPNAME}"
fi

# 3. 应用用户与用户组
#    只在该用户确实没有其他进程时删除，避免误伤
if id "${USERNAME}" >/dev/null 2>&1; then
    if pgrep -u "${USERNAME}" >/dev/null 2>&1; then
        log "用户 ${USERNAME} 仍有进程在运行，跳过删除用户"
    else
        log "删除用户 ${USERNAME}"
        userdel "${USERNAME}" >/dev/null 2>&1 || true
    fi
fi
if getent group "${GROUPNAME}" >/dev/null 2>&1; then
    log "删除用户组 ${GROUPNAME}"
    groupdel "${GROUPNAME}" >/dev/null 2>&1 || true
fi

log "清理完成"
exit 0
