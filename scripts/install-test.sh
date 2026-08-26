#!/usr/bin/env bash
# 在本机模拟飞牛的安装布局，跑一遍生命周期脚本，验证出的包真的能装能起。
#
# 模拟的是官方「应用框架」文档描述的目录结构：
#   <root>/var/apps/Unbox/{target,etc,var,tmp,home}  ->  <root>/vol1/@app*/Unbox
# 并注入 TRIM_* 环境变量。不需要 root，也不会碰真实的 /var/apps。

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PACKAGE="${1:-}"
if [ -z "${PACKAGE}" ]; then
    PACKAGE="$(ls -1 "${ROOT}"/dist/Unbox_*_x86.fpk 2>/dev/null | head -n 1)"
fi
[ -f "${PACKAGE}" ] || { echo "找不到 .fpk，请先运行 scripts/build.sh" >&2; exit 1; }

SANDBOX="$(mktemp -d)"
cleanup() {
    [ -n "${SANDBOX:-}" ] && [ -d "${SANDBOX}" ] && rm -rf "${SANDBOX}"
}
trap cleanup EXIT

APPROOT="${SANDBOX}/var/apps/Unbox"
VOL="${SANDBOX}/vol1"
mkdir -p "${APPROOT}" \
         "${VOL}/@appcenter/Unbox" "${VOL}/@appconf/Unbox" "${VOL}/@appdata/Unbox" \
         "${VOL}/@apptemp/Unbox" "${VOL}/@apphome/Unbox" \
         "${SANDBOX}/shared"

echo "== 解包到模拟安装目录 =="
tar --warning=no-timestamp -xzf "${PACKAGE}" -C "${APPROOT}"
tar --warning=no-timestamp -xzf "${APPROOT}/app.tgz" -C "${VOL}/@appcenter/Unbox"
rm -f "${APPROOT}/app.tgz"

ln -s "${VOL}/@appcenter/Unbox" "${APPROOT}/target"
ln -s "${VOL}/@appconf/Unbox"   "${APPROOT}/etc"
ln -s "${VOL}/@appdata/Unbox"   "${APPROOT}/var"
ln -s "${VOL}/@apptemp/Unbox"   "${APPROOT}/tmp"
ln -s "${VOL}/@apphome/Unbox"   "${APPROOT}/home"

export TRIM_APPNAME="Unbox"
export TRIM_APPVER="1.0.0"
export TRIM_APPDEST="${APPROOT}/target"
export TRIM_PKGETC="${APPROOT}/etc"
export TRIM_PKGVAR="${APPROOT}/var"
export TRIM_PKGTMP="${APPROOT}/tmp"
export TRIM_PKGHOME="${APPROOT}/home"
export TRIM_DATA_ACCESSIBLE_PATHS="${SANDBOX}/shared"
export TRIM_TEMP_LOGFILE="${SANDBOX}/temp.log"
export wizard_workers="2"
export wizard_conflict="rename"

step() { printf '\n== %s ==\n' "$1"; }

step "install_init"
"${APPROOT}/cmd/install_init" && echo "  ✓ 退出码 0"

step "install_callback"
"${APPROOT}/cmd/install_callback" && echo "  ✓ 退出码 0"
[ -x "${TRIM_APPDEST}/bin/7zz" ] && echo "  ✓ 7zz 有执行权限"

step "main status（未启动，应为 3）"
set +e
"${APPROOT}/cmd/main" status; code=$?
set -e
[ "${code}" = "3" ] && echo "  ✓ 退出码 3" || { echo "  ✗ 退出码 ${code}，应为 3" >&2; exit 1; }

step "main start"
"${APPROOT}/cmd/main" start && echo "  ✓ 退出码 0"
[ -S "${TRIM_APPDEST}/app.sock" ] && echo "  ✓ 已创建 app.sock"

step "main status（已启动，应为 0）"
"${APPROOT}/cmd/main" status && echo "  ✓ 退出码 0"

step "经 socket 访问网关路由"
python3 - "${TRIM_APPDEST}/app.sock" <<'PY'
import http.client
import json
import socket
import sys


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=10)
        self._path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


def call(path, headers=None):
    conn = UnixConnection(sys.argv[1])
    conn.request("GET", path, headers=headers or {})
    response = conn.getresponse()
    body = response.read().decode("utf-8")
    conn.close()
    return response.status, body


status, body = call("/app/Unbox/api/health")
assert status == 200 and json.loads(body)["ok"], (status, body)
print("  ✓ /app/Unbox/api/health")

# 网关会给每个转发请求都带上身份头，包括静态资源；这里如实模拟
GATEWAY = {"X-Trim-Userid": "1000", "X-Trim-Username": "admin", "X-Trim-Isadmin": "true"}

status, body = call("/app/Unbox/api/capabilities", GATEWAY)
caps = json.loads(body)
assert status == 200, (status, body)
usable = sum(1 for v in caps["formats"].values() if v["available"])
print("  ✓ /app/Unbox/api/capabilities：7zz=%s，可用格式 %d/%d"
      % (caps["engines"]["7zz"], usable, len(caps["formats"])))
assert caps["engines"]["7zz"], "包内 7zz 不可用"
assert caps["settings"]["workers"] == 2, caps["settings"]
print("  ✓ 安装向导设置已生效：%s" % caps["settings"])

status, body = call("/app/Unbox/api/session", GATEWAY)
session = json.loads(body)
assert session["uid"] == "1000" and session["username"] == "admin", session
print("  ✓ 网关身份头解析：%s(%s)" % (session["username"], session["uid"]))

status, body = call("/app/Unbox/", GATEWAY)
assert status == 200 and "Unbox" in body, status
print("  ✓ 前端页面可访问")

status, body = call("/app/Unbox/assets/app.js", GATEWAY)
assert status == 200 and "Unbox" in body, status
print("  ✓ 前端静态资源可访问")

status, body = call("/app/Unbox/vendor/trim-web-app.js", GATEWAY)
assert status == 200 and "TrimApp" in body, status
print("  ✓ 飞牛 JS SDK 已随包分发")

status, body = call("/app/Unbox/api/capabilities")
assert status == 401, (status, body)
print("  ✓ 缺少网关身份头的数据接口被拒绝")

status, body = call("/app/Unbox/api/fs/list?path=/etc", GATEWAY)
assert status == 403, (status, body)
print("  ✓ 未授权路径被拒绝：%s" % json.loads(body)["error"]["code"])
PY

step "main stop"
start_ts=$(date +%s)
"${APPROOT}/cmd/main" stop && echo "  ✓ 退出码 0"
echo "  ✓ 耗时 $(( $(date +%s) - start_ts )) 秒（应用中心的超时预算通常是 10 秒）"
[ -S "${TRIM_APPDEST}/app.sock" ] && { echo "  ✗ socket 未清理" >&2; exit 1; }
echo "  ✓ socket 已清理"

step "main status（已停止，应为 3）"
set +e
"${APPROOT}/cmd/main" status; code=$?
set -e
[ "${code}" = "3" ] && echo "  ✓ 退出码 3" || { echo "  ✗ 退出码 ${code}" >&2; exit 1; }

step "upgrade_init / upgrade_callback"
"${APPROOT}/cmd/upgrade_init" && echo "  ✓ upgrade_init 退出码 0"
[ -f "${TRIM_TEMP_UPGRADE_FOLDER:-/tmp}/unbox-backup/unbox.db" ] 2>/dev/null && echo "  ✓ 任务库已备份"
"${APPROOT}/cmd/upgrade_callback" && echo "  ✓ upgrade_callback 退出码 0"

step "config_callback（改并发数后重启）"
export wizard_workers="4"
"${APPROOT}/cmd/config_callback" && echo "  ✓ 退出码 0"
"${APPROOT}/cmd/main" status && echo "  ✓ 服务已重新拉起"
"${APPROOT}/cmd/main" stop >/dev/null

step "uninstall_init / uninstall_callback"
"${APPROOT}/cmd/uninstall_init" && echo "  ✓ uninstall_init 退出码 0"
[ -x /tmp/cleanup-unbox.sh ] && echo "  ✓ 清理脚本已释放到 /tmp"
rm -f /tmp/cleanup-unbox.sh   # 沙箱里不执行 uninstall_callback，它会动真实的 /var/apps
echo "  （跳过 uninstall_callback：它会清理真实的 /var/apps 与系统用户，不在沙箱里跑）"

step "服务日志"
tail -n 6 "${TRIM_PKGVAR}/app.log" 2>/dev/null | sed 's/^/  /'

printf '\n== 安装模拟全部通过 ==\n'
