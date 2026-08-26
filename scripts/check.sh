#!/usr/bin/env bash
# 本地全量检查：Python 单测 + 前端静态检查 + 前端渲染冒烟。
# 需要开发机上有 python3；前端渲染检查额外需要 node（目标机上都不需要）。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "== Python 单元测试 =="
(cd tests && python3 -m unittest discover -t . -p 'test_*.py')

echo
echo "== 服务启动自检 =="
python3 app/server/server.py --check >/dev/null
echo "路由注册与依赖检查通过"

if ! command -v node >/dev/null 2>&1; then
  echo
  echo "== 跳过前端检查（未安装 node）=="
  exit 0
fi

echo
echo "== 前端 import 图静态校验 =="
node --no-warnings tests/frontend/imports.mjs

echo
echo "== 前端渲染冒烟 =="
WORK="$(mktemp -d)"
PORT="${UNBOX_CHECK_PORT:-8099}"
cleanup() {
  [ -n "${SRV:-}" ] && kill "$SRV" 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT

mkdir -p "$WORK/archives" "$WORK/var"
PYTHONPATH="app/server:tests" python3 - "$WORK" <<'PY'
import sys, os
import fixtures
fixtures.legacy_encoded_zip(
    os.path.join(sys.argv[1], 'archives', '中文GBK包.zip'), fixtures.GBK_NAMES, 'gbk'
)
PY

UNBOX_DEV_ROOTS="$WORK" TRIM_PKGVAR="$WORK/var" TRIM_PKGTMP="$WORK/tmp" \
  python3 app/server/server.py --port "$PORT" >"$WORK/server.log" 2>&1 &
SRV=$!

for _ in $(seq 40); do
  curl -sf "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1 && break
  python3 -c "import time; time.sleep(0.15)"
done

node --no-warnings tests/frontend/render-test.mjs \
  "http://127.0.0.1:$PORT/app/Unbox" "$WORK/archives/中文GBK包.zip" "$ROOT/app/www"

if command -v fnpack >/dev/null 2>&1 && [ -x app/bin/7zz ]; then
  echo
  echo "== 打包与安装模拟 =="
  ./scripts/build.sh x86 >/dev/null
  ./scripts/install-test.sh | tail -n 3
else
  echo
  echo "== 跳过打包检查（没有 fnpack 或 app/bin/7zz）=="
fi

echo
echo "== 全部检查通过 =="
