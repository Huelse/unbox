# 开发、构建与安装

## 本地开发

```sh
# 允许本地浏览的目录（生产环境由飞牛的授权机制提供，开发时用环境变量模拟）
export UNBOX_DEV_ROOTS=/path/to/archives
python3 app/server/server.py --port 8080
# 打开 http://127.0.0.1:8080/app/Unbox/
```

开发用的 7zz 需要手动放一份（`app/bin/7zz` 已在 .gitignore 中，正式包由 build.sh 放入）：

```sh
install -D -m 0755 7-zip/x86_64/7z2602.7zzs app/bin/7zz   # arm 机器换 7-zip/arm64/
```

常用环境变量：

| 变量 | 作用 |
|---|---|
| `UNBOX_DEV_ROOTS` | 开发模式下允许浏览的根目录，冒号分隔（默认家目录） |
| `UNBOX_LOG_LEVEL` | 日志级别，默认 `INFO` |
| `UNBOX_BOMB_RATIO` | 解压炸弹的膨胀比阈值，默认 200 |
| `UNBOX_BOMB_MIN_WRITTEN` | 炸弹判定的已写出量下限，默认 1 GiB |
| `UNBOX_WORKERS` | 并发解压任务数（生产环境由安装向导的 `wizard_workers` 提供） |

## 检查

```sh
./scripts/check.sh
```

依次执行：Python 单元测试 → 服务启动自检 → 前端 import 图静态校验 →
前端渲染冒烟（在 Node 里用自写 DOM 垫片跑真实前端代码）→
（有 fnpack 时）打包 + 安装模拟。

单独跑某一项：

```sh
(cd tests && python3 -m unittest discover -t . -p 'test_*.py')   # 单测
python3 app/server/server.py --check                             # 启动自检
node tests/frontend/imports.mjs                                  # 前端 import 图
./scripts/install-test.sh                                        # 安装模拟
```

## 打包

`fnpack` 需要在飞牛 fnOS 机器上执行：

```sh
scp -r . user@nas:/tmp/unbox-src
ssh user@nas 'cd /tmp/unbox-src && git lfs pull && ./scripts/build.sh'
```

```sh
./scripts/build.sh                    # x86 与 arm 都出包
./scripts/build.sh x86                # 只出 x86
./scripts/build.sh --with-python312   # 额外声明依赖应用中心的 python312 运行时
```

产物在 `dist/`：`Unbox_<版本>_x86.fpk` / `Unbox_<版本>_arm.fpk`。
构建脚本会自动做一遍包结构校验（必备文件、生命周期脚本的执行位、7zz 架构、
manifest 的 platform、有无混进 `__pycache__`）。

## 安装验证

`scripts/install-test.sh` 在临时目录里模拟飞牛的安装布局
（`/var/apps/Unbox/{target,etc,var,tmp,home}` → `/vol1/@app*/Unbox` 软链 + `TRIM_*` 环境变量），
把出的包真的装一遍、跑一遍全部生命周期脚本，并经 Unix Socket 验证网关路由、
身份头解析、授权拦截、前端资源。不需要 root，也不会碰真实的 `/var/apps`。

装到真机上验证时的检查点：

- 应用中心能装上、显示「运行中」
- 桌面图标能打开页面（经统一网关 `/app/Unbox`）
- 首次打开压缩包时能弹出系统的文件授权界面
- 文件管理器里右键压缩包，能看到「用 Unbox 打开」并带上 `?path=`
- 停止应用能在 10 秒内完成
- 卸载后 `/var/apps/Unbox` 与各 `@app*/Unbox` 目录都不残留

## 目录结构

```
manifest              FPK 元数据
cmd/                  生命周期脚本（start/stop/status、安装、升级、卸载、配置）
config/               privilege（运行用户）+ resource（api-scope）
wizard/               安装与配置向导
app/ui/               桌面入口与图标（gatewayPrefix / gatewaySocket / fileTypes）
app/server/           Python 后端（零第三方依赖，3.11 兼容）
app/www/              前端（零构建，原生 ES Module）
app/bin/7zz           打包时按架构放入
app/LICENSES/         随包分发的第三方组件许可
7-zip/                7zz 源二进制（git-lfs，不进包）
scripts/              build.sh / check.sh / install-test.sh / cleanup-unbox.sh
tests/                单元测试与前端检查脚本（不进包）
docs/                 TASKS.md（取舍记录）与本文（不进包）
```
