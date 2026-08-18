# Unbox — fnOS 压缩包预览解压工具 实现方案

> 本文档是完整的实现规格说明，供 Claude Code 直接读取并按阶段实施。
> 阅读顺序：先读「环境约束」「硬性规则」「fnOS 平台能力」，再按「实施阶段」逐步开发。

- **应用英文名 / appname**：`Unbox`（fpk manifest 中的 appname）

---

## 1. 项目概述

为 fnOS（飞牛OS，基于 Debian 12 定制的 NAS 系统）开发一个 Web 应用，功能：

1. **在线预览**压缩包内部目录结构（不落盘、懒加载、支持超大包）
2. **文件级预览**：不解压整包，流式取出单个文件在线查看（文本/图片）
3. **选择性解压**：整包或勾选部分条目，异步任务解压到 NAS 指定目录
4. **中文乱码治理**：自动探测 GBK/Big5 等编码的 zip 文件名，支持手动切换
5. **加密包 / 分卷包 / 嵌套包**支持
6. 最终打包为 fnOS 的 `.fpk` 应用包，通过应用中心分发

参考项目（架构范本）：`https://github.com/Huelse/HashFile`（app/server/server.py）
— 该项目证明了 fnOS 应用可用「纯 Python 标准库 + subprocess」模式运行。

飞牛OS官方参考：`llms.txt` 

---

## 2. 环境约束（实测确认，不得违反）

| 项 | 实测值 | 结论 |
|---|---|---|
| 系统 | fnOS（Debian 12 bookworm 定制） | 按 Debian 12 假设 |
| Python | 3.11.2（系统自带，未魔改） | 只用标准库，禁止 pip 安装 |
| pip 环境 | PEP 668 externally-managed | 禁止 `pip install` 到系统环境 |
| 已确认存在的命令 | `unzip` `zip` `unrar` `tar` | 可作为 fallback 使用 |
| 不存在 | 任何 Web 框架（无 FastAPI/flask/uvicorn） | 用 `http.server` 标准库 |
| tarfile 安全过滤器 | 3.11.2 **可能没有** PEP 706 (`filter='data'`) | 安全校验必须自己实现，见 §7 |
| zipfile AES 支持 | 标准库不支持 AES 加密 zip | AES zip 走 7zz 兜底 |
| 可选运行时 | 应用中心提供 `python312` 应用包，FPK 可声明依赖 | 见 §2.1，**推荐依赖它** |

### 2.1 运行时选型（二选一，默认选 A）

**A. 依赖应用中心的 `python312`（推荐）**
fnOS 应用中心提供独立的 `python312` 运行时应用，FPK 可在 manifest 中声明依赖，安装时由应用中心自动拉取（真实案例：fnos-fan-control 即声明 `依赖 python312`）。好处：脱离系统 Python 版本漂移；拿到 3.12，`tarfile.data_filter`（PEP 706）**确定存在**，`zipfile` 也更完善。代价：用户需多装一个包（应用中心自动处理）。

**B. 直接用系统 `/usr/bin/python3`（3.11.2）**
零依赖、装包最轻，但要按 §7 自行兜底 tarfile 安全过滤器。

**代码必须两种都能跑**：启动时按顺序探测解释器，写在 `cmd/main` 里：
```sh
PY=$(ls /usr/local/python312/bin/python3 2>/dev/null || true)   # 路径以实际安装为准，需实机确认
[ -x "$PY" ] || PY=$(command -v python3)
exec "$PY" "$APP_DIR/app/bin/server.py"
```
Python 侧不得使用任何 3.12 独有语法，保持 3.11 兼容。

### 硬性规则（每次编码前自检）

1. **零第三方 Python 依赖**。只允许 Python 3.11 标准库。不写 requirements.txt。
2. **不调用 apt / pip**。所有额外二进制随 fpk 自带。
3. **7zz 使用自带的静态二进制**（官方 7-Zip Linux 版中的 `7zzs`，改名为 `bin/7zz` 打入包内），x86_64 与 arm64 各备一份，构建时按架构选择。
4. subprocess 一律 `subprocess.run/Popen` 传参数列表，**永远不用 `shell=True`**；文件路径参数前加 `--` 防止被当作选项解析。
5. 所有解压写盘操作必须先经过 §7 的安全校验层，无例外。
6. 用户身份只信任 fnOS 网关注入的 `X-Trim-Userid` 请求头。
7. 密码只存内存（会话级 dict），禁止写盘、写日志、写 SQLite。

---

## 3. 目录结构（遵循 FPK 规范，见 §附录 A）

```
Unbox/                            # 源码仓库根
├── src/                          # ← 这一层是 fpk 打包源目录，fnpack 在此构建
│   ├── manifest                  # FPK 元数据，key=value，等号两侧无空格
│   ├── cmd/                      # 生命周期脚本（必须可执行 chmod +x）
│   │   ├── main                  # start / stop / status 三合一入口（必须）
│   │   ├── install_init          # 安装前：架构检查、依赖探测
│   │   ├── install_callback      # 安装后：chmod +x app/bin/7zz、建数据目录
│   │   ├── uninstall_init        # 卸载前：停任务、释放清理脚本到 /tmp
│   │   ├── uninstall_callback    # 卸载后：清理 @appdata/@apptemp 残留
│   │   ├── upgrade_init          # 更新前：备份配置、停服务
│   │   └── upgrade_callback      # 更新后：迁移 SQLite schema
│   ├── config/
│   │   ├── privilege             # 运行用户/组、所需权限（JSON）
│   │   └── resource              # 资源与能力声明：端口/网关路由/共享目录（JSON）
│   ├── wizard/
│   │   ├── install               # 安装向导（JSON）：选择默认解压目录、并发数
│   │   └── config                # 配置向导（JSON）：修改上述设置
│   └── app/
│       ├── ui/
│       │   ├── config            # 桌面图标与入口，.url key 使用 unbox 前缀
│       │   └── images/           # 图标 64x64 与 256x256 两种尺寸（必须）
│       ├── bin/
│       │   ├── 7zz               # 官方 7zzs 静态二进制（按架构打入 x86/arm 包）
│       │   ├── server.py         # 入口：http.server + 路由分发
│       │   ├── router.py         # 路由表 + 网关前缀归一化
│       │   ├── auth.py           # X-Trim-Userid 解析、会话
│       │   ├── engines/
│       │   │   ├── base.py       # ArchiveEngine 抽象接口
│       │   │   ├── zip_engine.py # 标准库 zipfile（含编码探测）
│       │   │   ├── tar_engine.py # 标准库 tarfile
│       │   │   ├── sevenzip_engine.py  # 自带 7zz 子进程
│       │   │   └── rar_engine.py # 系统 unrar，不可用时降级 7zz
│       │   ├── security.py       # 路径穿越/symlink/炸弹 校验层
│       │   ├── encoding.py       # zip 文件名编码探测（纯标准库）
│       │   ├── tasks.py          # 解压任务队列（threading + queue）
│       │   ├── cache.py          # SQLite 目录索引缓存
│       │   ├── preview.py        # 单文件流式预览
│       │   └── static/           # 前端静态文件（index.html + assets）
│       └── LICENSES/
│           └── 7-Zip-License.txt # LGPL + unRAR restriction，随包分发
├── tests/                        # unittest（目标机不依赖，仅开发用）
├── 7-zip/                        # 7-zip 二进制可执行文件目录
│   ├── arm64/
│   └── x86_64/
├── scripts/
│   ├── build.sh                  # 下载 7zzs、按架构组装 src/、调用 fnpack
│   └── cleanup-unbox.sh          # 卸载残留清理脚本（安装时释放到 /tmp）
└── .github/workflows/build.yml   # CI 双架构出包
```

**运行时路径约定**（实机验证后固化到 `paths.py`）：

| 用途 | 路径 |
|---|---|
| 应用安装根 | `/var/apps/Unbox/`（环境变量 `TRIM_APPDEST` 亦指向应用目录，优先读环境变量） |
| 配置 | `/vol*/@appconf/Unbox/` |
| 数据（SQLite 缓存、任务库） | `/vol*/@appdata/Unbox/` |
| 临时解压区 | `/vol*/@apptemp/Unbox/` |
| 日志 | `@appdata/Unbox/logs/` |

**临时区必须落在 `@apptemp` 而非 `/tmp`**：`/tmp` 通常在系统盘且容量小，解压大包会撑爆系统盘。且临时区应与目标解压目录同卷，才能用 `os.rename` 原子移动而非跨设备复制——实现时按 `dest` 所在卷选择对应 `@apptemp`。

**监听方式**：优先 Unix Socket（路径写入 `config/resource` 供网关转发）；`server.py` 提供 `--port` 参数用于本地开发 TCP 监听。绝不直接对外暴露端口，一律经统一网关。

---

## 4. 引擎分工矩阵（实现时严格遵守）

| 格式 | 引擎 | 列目录 | 单文件预览 | 解压 | 说明 |
|---|---|---|---|---|---|
| zip (无加密/ZipCrypto) | `zipfile` 标准库 | ZipInfo 原始字节 | `zf.open()` 流式 | 逐条目 | **必须**拿原始文件名字节做编码探测，禁止走 unzip 命令 |
| zip (AES 加密) | 自带 7zz | `7zz l -slt` | `7zz x -so` | `7zz x` | zipfile 检出 AES flag 后自动切换 |
| tar/.gz/.bz2/.xz | `tarfile` 标准库 | ✓ | ✓ | 逐条目 | 校验层见 §7；`filter='data'` 存在时叠加使用 |
| tar.zst | 系统 `zstd` 管道 或 7zz | — | — | — | 启动时探测 `shutil.which("zstd")`，无则 7zz |
| 7z | 自带 7zz | `-slt` 解析 | `-so` stdout 管道 | ✓ | 固实包预览慢，响应头加提示标记 |
| rar/rar5 | 系统 `unrar` → 7zz 兜底 | `unrar vt` | `unrar p` | `unrar x` | 启动时 `unrar` 探测版本，不支持 rar5 则整体切 7zz |
| iso/cab/wim 等 | 自带 7zz | ✓ | ✓ | ✓ | |
| 分卷 (.001/.part1.rar) | 7zz / unrar | 自动识别 | — | ✓ | 缺卷时报错并列出缺失卷文件名 |
| gz/xz/bz2 单文件 | `gzip/lzma/bz2` 标准库 | 单条目 | 流式 | ✓ | |

**7zz 探测函数**（放 `engines/sevenzip_engine.py`）：

```python
def find_7z():
    bundled = os.path.join(APP_DIR, "bin", "7zz")
    if os.access(bundled, os.X_OK):
        return bundled
    for name in ("7zz", "7z", "7za"):
        p = shutil.which(name)
        if p:
            return p
    return None   # 启动时若为 None，7z 系格式在能力表中标记不可用
```

**7zz 调用约定**：列目录用 `[SEVEN_ZIP, "l", "-slt", "-sccUTF-8", "--", path]`，解析 `-slt` 的 `Key = Value` 块（空行分隔条目）；解压进度用 `-bsp1` 从 stdout 解析百分比行；密码用 `-p<pwd>` 参数传入（注意进程列表可见性，可接受，因 NAS 单用户信任域；更严格可用 stdin 交互，P2 再做）。

---

## 5. HTTP API 规格

所有路由挂在应用前缀下，需处理 fnOS 网关的 `/app/<AppName>` 前缀归一化（参照 HashFile 的 `_normalize_path` 思路：strip 前缀后再匹配路由，兼容网关转发与直连两种访问）。

```
GET  /api/capabilities
     → {formats: {...}, engines: {"7zz": "23.x", "unrar": "6.x"|null}}

GET  /api/fs/list?path=/vol1/xxx
     → NAS 目录浏览（目录选择器用），只返回当前用户可读项

GET  /api/archive/list?path=&inner=&encoding=&password_token=
     → 懒加载列出压缩包内某层目录
     → 返回 {entries:[{name,is_dir,size,packed_size,mtime,encrypted}], encoding_detected, solid}

POST /api/archive/password   {path, password}
     → 校验后返回 password_token（内存会话，进程重启失效）

GET  /api/archive/preview?path=&entry=&password_token=
     → 单文件流式返回；文本类先探测编码转 UTF-8，限前 5MB
     → 响应头 X-Solid-Warning: 1 表示固实包（前端提示慢）

POST /api/tasks/extract
     body: {path, entries:[]|null(全部), dest, conflict: skip|overwrite|rename,
            encoding, password_token}
     → {task_id}

GET  /api/tasks                       → 任务列表（按 uid 隔离）
GET  /api/tasks/{id}                  → 详情+进度（前端 1s 轮询；WebSocket 留 P2）
POST /api/tasks/{id}/cancel           → kill 子进程/置取消标志 + 清理半成品
GET  /api/static/*                    → static/ 静态文件（路径全相对，适配网关子路径）
```

**身份**：每个请求从 `X-Trim-Userid` 取 uid；缺失时（本地开发模式）回退 `dev`。任务记录、密码会话均以 uid 为 key 隔离。

---

## 6. 编码探测（encoding.py，纯标准库）

zip 文件名乱码是核心卖点，实现要求：

1. 从 `ZipInfo` 判断 UTF-8 flag（`zinfo.flag_bits & 0x800`）：有 flag 直接按 UTF-8。
2. 无 flag 时，收集**全部**条目的原始文件名字节（`zipfile` 内部按 cp437 解码过，需还原：`name.encode('cp437')` 取回原始字节）。
3. 依次尝试候选编码 `["utf-8", "gbk", "big5", "shift_jis", "cp866"]` 对合并后的字节整体 decode，无异常者按优先级取第一个；均失败则 `errors='replace'` 按 GBK。
4. 不引入 chardet（系统里的属系统包不可依赖，且违反零依赖原则）；上述启发式对 NAS 场景（中文为主）足够。
5. API 返回 `encoding_detected` 字段；用户在 UI 切换编码时，list 接口带 `encoding=` 参数重新渲染，解压时同样按该编码落盘文件名。

---

## 7. 安全校验层（security.py，最高优先级实现）

**所有写盘路径必须过 `validate_dest(entry_path, dest_dir)`：**

```python
def validate_dest(entry_name: str, dest_dir: str) -> str:
    """返回校验后的绝对落盘路径，非法则抛 SecurityError"""
    # 1. 拒绝绝对路径、Windows 盘符、空名
    # 2. 逐段处理: 拒绝 '..'；剥离前导 '/'
    # 3. os.path.realpath(join(dest, cleaned)) 必须以 realpath(dest)+os.sep 开头
```

其余规则：

- **symlink/hardlink**：tar/7z 条目类型为链接的，默认跳过并记录到任务警告列表（不失败整个任务）。
- **炸弹防护**：
  - 任务开始前：`sum(声明解压大小)` 对比 `shutil.disk_usage(dest).free`，不足直接拒绝；
  - 进行中：每写 64MB 检查一次实际累计写出量，若 `实际/压缩包大小 > 200` 且已写出 > 1GB → 中止、清理、任务标记 `bomb_suspected`；
  - 嵌套预览深度 ≤ 3。
- **7zz/unrar 子进程**：`preexec_fn` 中 `os.nice(10)`；设置 `timeout`（列目录 120s，解压不设总超时但受取消控制）。
- **临时区**：`DATA_DIR/tmp/<task_id>/`，任务结束（含失败/取消）finally 清理；启动时清扫遗留。
- **tarfile**：存在 `tarfile.data_filter` 时叠加 `filter='data'`，但自研校验永远执行（不依赖系统补丁状态）。

---

## 8. 任务系统（tasks.py）

- `threading` + `queue.Queue`，worker 数默认 2（可配置），避免打满机械盘 IO。
- Task 状态机：`pending → running → done | failed | canceled | bomb_suspected`。
- 进度来源：zipfile/tarfile 引擎按已处理字节自行累计；7zz 解析 `-bsp1` 百分比；unrar 按条目数估算。
- 取消：内存 Event 标志（进程内引擎每条目检查）+ 子进程 `terminate()`；取消后删除本任务已写出的文件（记录已写文件清单用于回滚）。
- 任务元数据落 SQLite（uid、路径、参数、状态、错误、时间），密码不落库。
- 冲突策略实现：`skip` 存在即跳过；`overwrite` 覆盖；`rename` 追加 ` (1)` 序号。

## 9. 缓存（cache.py）

- SQLite 表 `archive_index(key TEXT PRIMARY KEY, json BLOB, created_at)`；
- key = `sha1(realpath + str(mtime) + str(size))`；
- 命中直接返回缓存树；容量上限 200 条 LRU 淘汰；
- 提供 `?refresh=1` 强制重建。

## 10. 前端（app/bin/static/）

- 无构建依赖优先：原生 ES Module + 少量手写组件即可（也可用 Vite 构建后只提交 dist 产物到 static/）。
- 页面：① 压缩包打开页（支持 `?path=` 直达）——左侧树/面包屑 + 条目表格 + 工具栏（解压/下载/编码切换/密码）；② 任务面板（轮询进度条、取消、历史）；③ 目录选择器弹窗（走 /api/fs/list）。
- 文本预览用 `<pre>` + 简单高亮即可；图片直接 `<img src=preview接口>`。
- 中文界面。

---

## 11. 实施阶段（按序执行，每阶段可独立验收）

### P0 — 可运行骨架
- [ ] server.py：http.server 多线程版 + 路由 + 网关前缀归一化 + Unix Socket/TCP 双模式启动
- [ ] auth.py：X-Trim-Userid 提取
- [ ] /api/fs/list、静态文件服务
- [ ] security.py 完整实现 + 单元测试（穿越/绝对路径/symlink/炸弹用例）
- 验收：本地 `python3 server.py --port 8080` 可浏览 NAS 目录

### P1 — zip/tar 核心（标准库引擎）
- [ ] zip_engine + encoding.py（GBK 探测）
- [ ] tar_engine（含 gz/xz/bz2）
- [ ] /api/archive/list 懒加载 + cache.py
- [ ] tasks.py + /api/tasks/*（解压、进度、取消、冲突策略）
- [ ] 前端条目浏览 + 解压 + 任务面板
- 验收：GBK zip 不乱码列出并正确解压；构造的穿越/炸弹样本被拦截

### P2 — 7zz 引擎与全格式
- [ ] 集成自带 7zz（find_7z、-slt 解析、-bsp1 进度、-so 流式）
- [ ] rar_engine（unrar 探测 + 7zz 兜底）、AES-zip 切换、分卷、iso
- [ ] 密码会话 /api/archive/password
- [ ] preview.py 单文件预览（文本/图片）+ 固实包提示
- 验收：7z/rar5/AES-zip/分卷 全部可列可解；加密包密码流程可用

### P3 — FPK 打包上架
- [ ] `manifest` 全字段填写（key=value 无空格，appname=Unbox，声明 python312 依赖）
- [ ] `cmd/main` 实现 start/stop/status；其余生命周期脚本按 §附录 A.2 补齐，全部 `chmod +x`
- [ ] `config/privilege` 声明非 root 运行用户；`config/resource` 声明网关路由与共享目录访问
- [ ] `wizard/install` 安装向导（默认解压目录、并发数）
- [ ] `app/ui/config` 桌面入口 + `app/ui/images/` 64/256 图标
- [ ] `scripts/build.sh`：下载官方 7zzs（x64/arm64）→ 组装 → `fnpack build` 出双架构包
- [ ] 卸载清理脚本（userdel/groupdel、清 `@app*` 各目录、删 `/var/apps/Unbox`）
- [ ] 嵌套包预览、任务历史清理、日志轮转
- 验收：应用中心「手动安装」上传 fpk → 显示运行中 → 桌面图标经网关打开 → 全流程可用；卸载后无残留

---

## 12. 测试要求

- `tests/` 下为 security.py、encoding.py、各 engine 编写 pytest 风格测试（本地开发机可装 pytest；目标机上不依赖）。
- 必备测试夹具（fixtures 脚本生成，不提交二进制）：GBK 文件名 zip、UTF-8 flag zip、含 `../` 条目的恶意 zip、symlink tar、高压缩比炸弹样本（小体积生成）、AES zip、rar5、7z 固实、zip 分卷。
- 每个引擎的列目录结果需与 `unzip -l`/`7zz l` 人工比对一次。

## 13. 编码规范

- Python 3.11 语法，全量 type hints，模块级 docstring 说明职责。
- 日志用 `logging`，输出到 `DATA_DIR/logs/`，禁止打印密码与用户文件内容。
- 错误响应统一 `{"error": {"code": str, "message": str}}`，HTTP 状态码语义正确。
- 所有面向用户的字符串（错误提示等）用中文。

---

# 附录 A：fnOS 开放平台能力清单

> 来源：官方文档 https://developer.fnnas.com/docs/guide（社区每日同步镜像 github.com/ckcoding/fnnas-docs，
> 含 ALL_DOCS.md 单文件合集，便于整份喂给 Claude Code）+ 已上架 FPK 项目实证
> （AriesOxO/fnos-fan-control、IamAyang233/fnos-openvpn、conversun/fnos-apps）。
> **本附录字段名需在开工前用官方文档核对一遍**，见 §附录 B 待确认清单。

## A.1 FPK 包结构（安装后落到 /var/apps/<appname>）

```
/var/apps/<appname>
├── cmd/                 生命周期脚本（必须，需 chmod +x）
├── config/
│   ├── privilege        权限声明（JSON）
│   └── resource         资源/能力声明（JSON）
├── wizard/
│   ├── install / uninstall / upgrade / config    各阶段向导（JSON）
├── app/
│   ├── ui/config        桌面图标与入口
│   ├── ui/images/       图标，需 64 与 256 两种尺寸
│   └── ...              应用自身内容（bin / lib / static）
└── manifest             应用元数据
```

**manifest**：`key=value` 格式，**等号两侧不能有空格**。核心字段：`appname`（须与第三方源
JSON 的键名一致，只允许字母数字点下划线短横线，字母或数字开头，区分大小写）、`version`、
`displayname`、`description`、`arch`（x86 / arm）、依赖声明（如 `python312`）。

## A.2 生命周期脚本（cmd/）

| 脚本 | 触发时机 | Unbox 中的用途 |
|---|---|---|
| `main` | 启停与状态检查（必须） | `start` 拉起 server.py；`stop` 优雅停止（等待/取消运行中任务）；`status` 探活 |
| `install_init` | 安装前 | 校验架构、探测 python 解释器、检查 unrar 版本 |
| `install_callback` | 安装后 | `chmod +x app/bin/7zz`、创建 @appdata/@apptemp 目录、初始化 SQLite |
| `uninstall_init` | 卸载前 | 停止所有解压任务，释放 cleanup 脚本到 /tmp |
| `uninstall_callback` | 卸载后 | 清理 @appconf/@appdata/@apptemp/@apphome 下的 Unbox 目录 |
| `upgrade_init` | 更新前 | 停服务、备份配置与任务库 |
| `upgrade_callback` | 更新后 | SQLite schema 迁移、重建缓存 |
| `config_init` / `config_callback` | 配置向导前后 | 应用新的默认解压目录/并发数并重载服务 |

要点：脚本缺执行权限是最常见的打包失败原因；`main` 的 stop 分支必须能在超时内退出，
否则应用中心会判定停止失败——解压任务要响应 SIGTERM，标记为「已中断」并落库，而不是硬杀。

## A.3 权限模型（config/privilege）

- 声明应用的运行用户/组；安装时平台会创建同名用户（卸载残留时需 `userdel`/`groupdel` 清理）。
- **Unbox 必须以非 root 普通用户运行**。这是与 openvpn 那类需要 TUN/nft 的应用的本质区别：
  解压工具没有任何需要特权的操作，申请 root 会显著提高审核风险，也违背最小权限原则。
- 由此带来的直接约束：目标目录选择器只能列出该运行用户有权访问的共享目录；写入失败要
  给出「无权限」的明确提示，而不是笼统报错。fnOS 的文件 ACL 由内核 FilesACL 模块实现，
  权限判定以实际写入结果为准，不要在应用层自行推断。
- 解压产物的属主策略需实机验证：确认产物是落成运行用户属主，还是能跟随发起用户身份。
  若只能是运行用户，需在 UI 明示，避免用户后续在文件管理器里遇到权限困惑。

## A.4 统一网关与用户身份

- 所有第三方应用的 Web 界面统一经网关暴露在 `/app/<appname>`（如 `/app/Unbox`），
  应用自身只监听 Unix Socket 或本机回环，**不对外开端口**。
- 路由实现必须做前缀归一化：strip 掉 `/app/Unbox` 前缀后再匹配，同时兼容开发时的直连访问。
- 网关注入用户身份头（HashFile 使用的是 `X-Trim-Userid`）。**只信任网关注入的值**，
  应用内不做二次登录。开发模式下缺失该头时回退为 `dev` 用户。
- 前端资源路径一律用相对路径，否则挂在网关子路径下会 404。

## A.5 资源与桌面入口

- `config/resource` 声明应用需要的资源与能力（端口/网关路由/共享目录访问等）。
- `app/ui/config` 定义桌面图标与点击入口，`.url` key 下使用 `<appname>` 前缀。
- `app/ui/images/` 必须同时提供 64 和 256 两种尺寸图标。
- 图标点击后经网关打开 Web 界面。Unbox 应支持 `?path=/vol1/xxx.zip` 的直达参数，
  为将来接入文件管理器右键菜单预留（右键菜单注册能力当前不确定，见附录 B）。

## A.6 打包与分发

- 打包工具 `fnpack`：`fnpack build` / `fnpack pack`，**需在 fnOS 机器上执行**
  （典型做法：`scp -r src/ user@nas:/tmp/fpk-src && ssh user@nas 'cd /tmp/fpk-src && fnpack build'`）。
- 产物 `.fpk` 实质是压缩包，可解压自检结构是否正确——本项目正好可以拿自己解自己做冒烟测试。
- 双架构分别出包：`Unbox_<version>_x86.fpk` / `Unbox_<version>_arm.fpk`，7zz 二进制按架构选。
- 分发渠道：应用中心「手动安装」上传；或发布到第三方源（第三方源仓库用 `fnpack.json`
  描述，schema_version 2 结构为 `{schema_version, source_info, apps:{<appname>:{...}}}`，
  `apps` 的键名必须与 manifest 的 appname 一致）。
- CI 可在 GitHub Actions 上构建（fan-control 即为此模式），但 fnpack 需自备环境。

## A.7 平台约定对 Unbox 设计的具体影响（汇总）

1. 临时区改用 `@apptemp` 而非 `/tmp`，并按目标卷选择，保证同卷 rename。
2. 非 root 运行 → 目录选择器与错误提示必须体现权限边界。
3. `main stop` 需在超时内完成 → 任务必须可中断、状态可持久化、重启后能显示「已中断」。
4. 网关子路径 → 路由前缀归一化 + 前端全相对路径。
5. 依赖 python312 → 解释器探测逻辑写在 `cmd/main`，Python 代码保持 3.11 兼容。
6. 卸载要干净 → 卸载脚本清理 `@appconf/@appdata/@apptemp/@apphome/@appmeta` 下的 Unbox
   目录及 `/var/apps/Unbox`，并 userdel/groupdel。

---

# 附录 B：开工前待确认清单（需实机或官方文档核对）

以下项目基于社区资料整理，**动手前逐条确认，确认结果直接回填本文档**：

- [ ] `manifest` 完整字段清单与依赖声明的确切写法（如何声明依赖 python312）
- [ ] `python312` 应用包安装后的解释器绝对路径
- [ ] `config/privilege` 的 JSON schema：如何声明非 root 运行用户、如何申请共享目录读写
- [ ] `config/resource` 中网关路由与 Unix Socket 的声明方式
- [ ] 网关注入的用户身份头名称是否确为 `X-Trim-Userid`（HashFile 实证），是否有配套的用户信息查询接口
- [ ] 是否存在系统通知 API（解压完成/失败推送），若无则用应用内消息中心兜底
- [ ] 是否开放文件管理器右键菜单/文件类型关联注册（决定「右键压缩包 → 用 Unbox 打开」能否实现）
- [ ] 解压产物的属主：能否跟随发起用户，还是固定为应用运行用户
- [ ] `@apptemp` 等目录的实际路径规则与配额限制
- [ ] 应用中心上架的审核要求（权限说明、隐私声明、第三方二进制分发是否需额外声明）

**核对方式**：`git clone https://github.com/ckcoding/fnnas-docs`，把 `ALL_DOCS.md`（约 116KB）
整份放进项目供 Claude Code 检索；同时在 NAS 上跑 `ls /var/apps/`、`ls /vol1/@app*`、
`which fnpack`、`fnpack --help` 取实机信息。
