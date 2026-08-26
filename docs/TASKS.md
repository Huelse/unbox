# Unbox 实施任务与决策记录

> 本文档随开发同步更新：左侧为 README §11 的阶段清单，下方记录**与 README 规格不一致的取舍**、
> 以及附录 B「待确认清单」的核对结果。最终汇总给用户。

## 一、平台事实核对结果（附录 B 回填）

核对来源：`https://developer.fnnas.com/llms-full.txt`（150KB 官方全文档快照，2026-08 抓取）+ 本机 `fnpack v1.2.3`。

| 附录 B 待确认项 | 核对结果 |
|---|---|
| manifest 字段与依赖声明写法 | 依赖用 `install_dep_apps=python312`（冒号分隔多个，`>` 声明最低版本）。JS SDK 需 `micro_app=true`。网关应用不需要 `service_port`。 |
| python312 解释器绝对路径 | `/var/apps/python312/target/bin`（官方「运行时环境」文档明确给出） |
| `config/privilege` schema | `{"defaults":{"run-as":"package"},"username":..,"groupname":..,"join-groups":[..]}`。`run-as` 取 `package`/`root`。共享目录访问**不在此声明**。 |
| `config/resource` 网关路由 / Unix Socket 声明方式 | **不在 `config/resource`**。网关在 `app/ui/config` 里用 `gatewayPrefix` + `gatewaySocket` 声明。`config/resource` 只有 `data-share` / `usr-local-linker` / `docker-project` / `api-scope`。 |
| 网关注入的身份头 | 确为 `X-Trim-Userid`，另有 `X-Trim-Isadmin`、`X-Trim-Username`。 |
| 系统通知 API | 官方开放 API 清单中**没有**通知能力，用应用内任务面板兜底。 |
| 文件管理器右键菜单 / 文件类型关联 | **支持**。`app/ui/config` 入口加 `fileTypes: ["zip",...]` + `noDisplay: true`，系统打开时追加 `?path=<绝对路径>`。 |
| 解压产物属主 | 固定为应用运行用户（`run-as: package`）。用户文件访问靠「授权」把 ACL 授予应用用户，不跟随发起用户。需在 UI 明示。 |
| `@apptemp` 等实际路径 | 安装后以软链暴露：`/var/apps/Unbox/{target,etc,var,tmp,home,shares}` → `/vol{n}/@app{center,conf,data,temp,home}/Unbox`。环境变量 `TRIM_APPDEST/TRIM_PKGETC/TRIM_PKGVAR/TRIM_PKGTMP/TRIM_PKGHOME`。 |
| 上架审核要求 | 文档未列硬性清单；按最小权限 + 只声明实际用到的 `api-scope` 执行。 |

## 二、与 README 规格的偏差（取舍）

编号对应下方「三、阶段进度」中的实现。

### D1 — 目录布局：用 `app/server` + `app/www`，不用 `app/bin`
README §3 规划 `app/bin/server.py` 与 `app/bin/static/`。实际 `fnpack create` 脚手架（仓库已有）与官方 Native 示例都用 `app/server`（后端）。
**取舍**：Python 代码放 `app/server/`，前端静态放 `app/www/`，自带二进制放 `app/bin/7zz`。安装后分别是
`${TRIM_APPDEST}/server`、`${TRIM_APPDEST}/www`、`${TRIM_APPDEST}/bin/7zz`。
**影响**：仅路径命名，无功能差异。

### D2 — 仓库根即打包源目录，不引入 `src/`
README §3 画了 `src/` 一层。仓库现状（`fnpack create` 产物）是根目录即包目录。
**取舍**：保持现状；`scripts/build.sh` 把包内容复制到 `build/pkg-<arch>/` 干净暂存目录再 `fnpack build`，
以免 `7-zip/`、`tests/`、`scripts/`、`docs/` 被打进 fpk。

### D3 — 访问模型：统一网关 + Unix Socket（README 猜想已被证实）
`app/ui/config` 声明 `gatewayPrefix=/app/Unbox`、`gatewaySocket=app.sock`，服务监听 `${TRIM_APPDEST}/app.sock`。
`protocol`/`port` 字段在网关模式下被忽略，因此 manifest 不写 `service_port`，`checkport=false`。

### D4 — 目录浏览必须建立在「授权」之上，README §5 的 `/api/fs/list` 语义因此收窄
README 把 `/api/fs/list` 描述成「NAS 目录浏览，只返回当前用户可读项」，隐含「应用能看到整个 NAS」。
实际平台模型是：应用以独立应用用户运行，**默认看不到任何用户数据**，必须由用户/管理员授权后
系统才把目标路径的 ACL 授予应用用户。
**取舍**：`/api/fs/list` 不传 `path` 时返回**授权根目录列表**而非 `/`；传 `path` 时强制校验其位于
授权根之内（`security.validate_read_path`）。授权入口靠前端 JS SDK 的 `pickUserFile`（P1 接入）。
**影响**：用户首次使用需要先授权一次目录，这是平台强制的，无法绕过；已在错误码
`no_authorized_path` / `path_not_authorized` 中给出明确中文引导。

### D5 — 双重权限校验：授权根 + 发起用户 ACL
授权把 ACL 给的是**应用运行用户**，不代表发起请求的用户本人有权限。因此在授权根校验之外，
再按 `X-Trim-Userid` 调 `trim.file.checkUserACL`（`access.ensure_readable/ensure_writable`）。
**取舍**：平台接口不可用时（本地开发、老系统）该检查**降级为放行**并记日志，
但授权根校验永远生效，是不可绕过的第一道闸。

### D6 — 编码探测：在 README §6 的「优先级顺序」之上加了两层打分
README §6 步骤 3 是「依次尝试候选编码整体 decode，无异常者按优先级取第一个」。
实测这条规则不够用：GBK 的码位空间很密，Big5 / Shift_JIS / EUC-KR 的字节几乎总能被 GBK
无异常解码，结果是「不报错但全是生僻字」。
**取舍**：保留候选优先级作为**同分裁决**，在它之前加两层信号——
1. **常用字区判定**：各东亚字符集都把最常用的几千字排在连续区里（GB2312 一级字库首字节
   `0xB0–0xD7`、Big5 常用字 `0xA4–0xC6`、JIS 第一水准 `0x88–0x9F`、KS X 1001 `0xB0–0xC8`）。
   把解出的表意文字按候选编码回编码，落在常用区给满分，落在生僻区折价到 0.15。
2. **书写体系连贯度**：真实文件名的文字成段出现（`ドキュメント`、`工作文档`），
   解错编码则逐字符在西里尔/拉丁之间跳变（`ГhГLГЕ`）。按跳变率折算系数。
**效果**：GBK / Big5 / Shift_JIS / CP866 / 中英混排 全部判对（见 `tests/test_encoding.py`）。
**已知缺口**：**EUC-KR 韩文包会被判成 GBK**——EUC-KR 的常用音节区 `0xB0–0xC8` 完全落在
GBK 常用字区 `0xB0–0xD7` 内，两者得分与连贯度都一样，只能靠优先级裁决。
考虑到 NAS 场景以中文为主，这里刻意让 GBK 胜出，韩文包用户通过 UI 的「切换编码」手动改正
（该功能本就是核心卖点之一）。

### D7 — 单个不安全条目「跳过并警告」，而不是让整个任务失败
README §7 写的是「非法则抛 SecurityError」。字面执行会导致：一个几千文件的包里混进一条
`../x`，整个解压任务失败，用户什么都拿不到。
**取舍**：路径穿越 / 符号链接 / 硬链接 / 设备文件等**单条目**问题一律**跳过 + 记警告 + 计数**，
任务继续；解压炸弹与磁盘空间不足仍然**中止整个任务**（那是包级别的判定，继续下去只会更糟）。
拦截数 `blocked` 单独回报，前端据此显示醒目提示。
**绝不放宽的底线**：未通过 `validate_dest` 的条目**一个字节都不写盘**。测试
`test_traversal_entries_are_blocked_but_rest_extracted` 断言目标目录之外零文件产生。

### D8 — tar 条目名归一化：不能用 `lstrip("./")`
实现中一处 `member.name.lstrip("./")` 会把 `../evil` 悄悄变成 `evil`（`lstrip` 按字符集剥离，
不是按前缀），等于把穿越条目伪装成正常文件送进安全层——既掩盖了攻击，也可能覆盖同名正常文件。
已改为只剥离 `./` 前缀的循环实现，并加了针对性用例。

## 三、阶段进度

### P0 — 可运行骨架 ✅
- [x] `server.py` / `unbox.server`：http.server 多线程 + Unix Socket 与 TCP 双模式 + 优雅停止（清理 socket）
- [x] `unbox.router`：路由表 + 统一网关前缀归一化（`/app/Unbox/x` 与 `/x` 等价，且不误伤 `/app/Unboxer`）
- [x] `unbox.auth`：`X-Trim-Userid` / `X-Trim-Isadmin` / `X-Trim-Username` 解析，开发模式回退 `dev`
- [x] `unbox.security`：路径穿越 / 链接逃逸 / 炸弹 / 授权根 校验层，**24 条单测全绿**
- [x] `unbox.access` + `unbox.openapi`：授权路径解析、平台后端 API（Unix Socket + `TRIM_API_TOKEN`）
- [x] `unbox.formats`：扩展名 + 魔数双路径格式识别（含分卷命名规则）
- [x] `unbox.capabilities`：7zz / unrar / zstd / 标准库模块 探测，输出格式可用性矩阵
- [x] `unbox.cache`：SQLite 索引缓存 + 任务表 schema（v1，含迁移落点）
- [x] `unbox.sessions`：密码会话（纯内存、按 uid + 包路径隔离）
- [x] `/api/capabilities`、`/api/session`、`/api/fs/list`、`/api/health`、静态文件服务
- 验收：`python3 app/server/server.py --port 8099` 可浏览授权目录；`--socket` 模式经 curl 验证；
  越权路径返回 `path_not_authorized`；`/api/` 下未知路径返回 JSON 404 而非 SPA 回退。

### P1（后端）— zip/tar 核心 ✅
- [x] `unbox.encoding` + `unbox.engines.zip_engine`：GBK/Big5/Shift_JIS 探测与解码
- [x] `unbox.engines.tar_engine`：tar / tar.gz / tar.bz2 / tar.xz + 单文件压缩
- [x] `unbox.archive`：授权校验 → 选引擎 → 列条目 → SQLite 缓存（key = 文件指纹 + 编码）
- [x] `unbox.tasks`：threading + queue 任务队列，状态机、进度、取消回滚、按 uid 隔离、
      重启后遗留任务标记「已中断」、`shutdown` 有超时预算
- [x] API：`/api/archive/list`、`/api/archive/password`、`/api/archive/encodings`、
      `/api/tasks/extract`、`/api/tasks`、`/api/tasks/{id}`、`/api/tasks/{id}/cancel`
- 验收（端到端 curl 实测）：
  - GBK zip 列目录不乱码、切换编码生效、非法编码被拒；
  - GBK 文件名正确落盘（`工作文档/年度报告.docx`）；
  - 恶意穿越包：解出 2 个正常文件、拦截 3 条、目标目录外零泄漏；
  - 解压炸弹：状态 `bomb_suspected`，半成品已回滚，目标目录为空。
- 单测 70 条全绿（security 25 / encoding 14 / engines 20 / tasks 11）

### D9 — 炸弹采样间隔必须 ≤ 判定下限
`BombGuard` 原本固定每 64MiB 采样一次，而判定下限是 1GiB。当下限被调低（环境变量或测试）
时，第一个采样点永远到不了，判定形同虚设。已改为 `check_interval = min(64MiB, min_written)`，
并在每个条目写完后补一次 `check()`——单个超大文件可能一次都没跨过采样点。
同时把 `UNBOX_BOMB_RATIO` / `UNBOX_BOMB_MIN_WRITTEN` 开放为环境变量，便于小容量设备调严。

### P1（前端）— 条目浏览 + 解压 + 任务面板 ✅
- [x] 零构建原生 ES Module：`util.js` / `api.js` / `sdk.js` / `ui.js` / `app.js`
- [x] 压缩包浏览页：面包屑、条目表格（勾选、目录下钻、单文件预览）、工具栏
      （解压全部 / 解压所选 / 全选本层 / 编码切换 / 密码 / 刷新）
- [x] 任务面板：进度条、按状态着色、拦截条目详情、取消、清空历史；
      有活跃任务时 1 秒轮询，空闲退到 6 秒
- [x] 目录选择弹窗与压缩包选择弹窗，均带「授权新目录 / 授权压缩文件」入口
- [x] 密码弹窗、通用模态框、轻提示
- [x] `?path=` 直达（对应文件管理器「用 Unbox 打开」）
- [x] 明暗主题跟随、移动端窄屏适配、全中文界面
- 验收：`scripts/check.sh` 一键跑通「Python 单测 + 启动自检 + 前端 import 图校验 +
  前端渲染冒烟（首屏 / 打开 GBK 包两屏断言）」

### D10 — 前端零构建，直接内联官方 JS SDK 的 ESM 产物
授权能力（`pickUserFile` / `authorizeUserFile`）来自官方 npm 包 `@trimjs/web-app`，
但本项目坚持零构建、不引入 node_modules 与打包工具。
**取舍**：把该包 0.4.2 的 `dist/index.js`（自包含、无 import、无运行时依赖）
原样放进 `app/www/vendor/trim-web-app.js`，由浏览器直接 `import`。升级方式写在
`app/www/vendor/README.md` 里。SDK 加载/初始化失败时前端整体降级为
「引导用户去应用设置里手动授权」，功能不中断。

### D11 — 前端渲染测试用自写 DOM 垫片，不用 jsdom / playwright
开发机上的 headless Chrome 缺 `libnspr4` 等系统库无法启动，而装 jsdom 又违反零 node_modules。
**取舍**：写了约 150 行的 `tests/frontend/domshim.mjs`，覆盖 `el()` / `mount()` 用到的全部
DOM API，配合把 `file://` 请求重写回真实 HTTP 服务的 fetch 垫片，在 Node 里跑真实前端代码。
**收获**：这套检查真的抓到了问题——SDK 初始化时的宿主握手会在独立浏览器环境里产生一个
接不到的 rejected promise，已改为「只构造实例、不在初始化阶段握手」。

### D12 — preview.py 提前到 P1 交付
README 把单文件预览排在 P2。但前端的条目表格点击文件名就应该能看内容，
否则 P1 的界面是残的。
**取舍**：`preview.py` 与 `/api/archive/preview` 在 P1 一并实现（文本探测编码转 UTF-8、
限 5MB、截断置 `X-Truncated`；图片透传限 32MB；其余类型明确拒绝并给中文说明）。
P2 只需为 7z/rar 引擎补上流式读取即可复用同一套逻辑。

### P2 — 7zz 引擎与全格式 ✅
- [x] `unbox.engines.sevenzip_engine`：`l -slt` 解析（含分卷的嵌套属性块）、
      `x -so` 流式读取、`-bsp1` 进度、密码、暂存目录 + 校验后搬移的解压
- [x] `unbox.engines.rar_engine`：系统 unrar 的完整实现（列目录 / 流式 / 解压），
      作为 7zz 缺失时的兜底
- [x] AES 加密 zip：`zipfile` 检出 `method=99` 后由 `archive.open_engine` 自动切 7zz
- [x] 分卷：`Type = Split` + `Volumes = N` 解析，缺卷时报「压缩包不完整」
- [x] 密码会话 `/api/archive/password`（内存、按 uid + 包路径隔离）
- [x] 24 种格式在有 7zz 时全部可用
- 验收（实测）：7z / 加密 7z / 头加密 7z / AES-zip / 分卷 7z 全部可列可解；
  密码流程端到端跑通（校验 → token → 列目录 → 解压）；错密码不留残渣。
- 单测 89 条全绿（新增 19 条 7zz 用例，7zz 不可用时自动跳过）

### D13 — RAR 默认走自带 7zz，系统 unrar 只作兜底（与 README §4 相反）
README §4 写的是「rar → 系统 `unrar` → 7zz 兜底」。
**取舍**：反过来——**有 7zz 就用 7zz**，只有 7zz 缺失才用 unrar。理由：
1. 自带 7zz 是随包分发的**已知版本**（26.02），rar5 支持完整，与其他 20 多种格式
   共用同一条已测过的代码路径；
2. 系统上的 `unrar` 版本未知，很可能是完全不支持 rar5、命令行也不兼容的 `unrar-free`；
3. 开发环境里没有 unrar，unrar 路径**无法实测**。把未经测试的实现放在默认路径上，
   风险高于收益。
`rar_engine.py` 仍然完整实现（列目录 / 流式 / 解压 / 密码 / 分卷错误翻译），
但需要在装有 unrar 的机器上验证后才建议提优先级。

### D14 — 7zz 解压走「暂存目录 + 校验后搬移」，不让 7zz 直接写目标目录
硬性规则要求「所有写盘必须过安全校验层」，但 7zz 是自己写盘的。
若直接 `7zz x -o<目标目录>`，写盘路径就完全绕过了 `security.validate_dest`。
**做法**：① 先列目录，剔除未通过 `sanitize_entry_name` 的条目，用 `-i@列表文件`
明确告诉 7zz 只解这些（配 `-spd` 关闭通配符匹配，避免文件名里的 `[`、`*` 被当模式）；
② 解到**目标目录内部**的私有暂存目录（保证同卷，搬移是 rename 而非跨设备复制）；
③ 遍历暂存目录，逐个文件过 `validate_dest` 再搬到最终位置，链接与特殊文件跳过；
④ `finally` 清理暂存目录。
同样的流程被 `rar_engine` 复用。

### D15 —（缺陷修复）加密压缩包的目录树曾会被缓存并泄漏给其他用户
索引缓存的键是「文件指纹 + 编码」，**与用户无关**。原实现在用户输入密码、成功列出
加密包目录后，把解密得到的目录树写进了缓存——另一个没有密码的用户随后请求同一个包，
就会直接命中缓存拿到完整目录树。
**修复**：只要这次请求用到了密码，**完全不走缓存**（既不读也不写）。已加回归验证。

### D16 —（缺陷修复）`-bse1` 把 7zz 的报错混进了数据流
7zz 用 `-bs{o|e|p}{0|1|2}` 控制流向，`1` 是 stdout、`2` 是 stderr。
最初写成 `-bse1`，等于把错误文本重定向到 stdout——对 `x -so` 来说就是**把
"ERROR: Wrong password" 当成文件内容写进了解压结果**，同时上层拿不到错误原因。
已全部改为 `-bse2`。

### D17 —（缺陷修复）子进程管道 fd 泄漏
`_ProcessStream.close()` 原来只在「进程仍在运行」时关闭 stdout。进程已自然退出时
管道不会被关，长期运行的服务预览几千个文件就会把 fd 用光。
已改为无条件关闭 stdout 与 stderr；测试以 `-W error::ResourceWarning` 复跑验证。

### P3 — FPK 打包上架 ✅
- [x] `manifest` 全字段（`micro_app=true` 供 JS SDK、`os_min_version=1.2.0401` 供授权接口、
      `ctl_stop=true`、`checkport=false`；网关模式不需要 `service_port`）
- [x] `cmd/main` start/stop/status + 解释器探测 + 启动快速失败检测；
      其余 8 个生命周期脚本全部实现并 `chmod +x`
- [x] `config/privilege` 非 root 运行用户 `unbox`；`config/resource` 声明三个 api-scope
- [x] `wizard/install` + `wizard/config`（并发数、默认冲突策略），值经 `unbox.settings`
      进入服务并透出到 `/api/capabilities`，前端解压对话框用作默认值
- [x] `app/ui/config`：`gatewayPrefix=/app/Unbox` + `gatewaySocket=app.sock` +
      24 种 `fileTypes`（文件管理器右键「用 Unbox 打开」，系统追加 `?path=`）
- [x] `scripts/build.sh`：干净暂存目录 → 按架构放 7zz → `fnpack build` → 双架构出包，
      并自动做包结构校验
- [x] `scripts/cleanup-unbox.sh`：清 `@app*` 各目录、`/var/apps/Unbox`、userdel/groupdel
- [x] `scripts/install-test.sh`：在临时目录里模拟飞牛安装布局，把真包装一遍、跑全部
      生命周期脚本、经 Unix Socket 验证网关路由与授权拦截
- [x] 嵌套包预览（逐层物化到 `@apptemp`，深度 ≤ 3，LRU 淘汰，重启清扫）
- [x] 任务历史清理（`DELETE /api/tasks` + 每用户 100 条自动淘汰）、日志轮转（5MB × 5）
- [x] `app/LICENSES/`：7-Zip 许可全文 + 说明
- [x] `.github/workflows/build.yml`：CI 跑 Python 3.11 全量检查；打包 job 需要
      配置 `secrets.FNPACK_URL`（fnpack 只在飞牛 fnOS 上分发）
- 验收（实测）：双架构 fpk 出包成功并通过结构校验；安装模拟全绿——
  install_init/callback → status(3) → start → status(0) → 经 socket 访问
  `/app/Unbox/api/*` 与前端资源 → 未授权路径被拒 → stop（**1 秒**，预算 10 秒）→
  socket 已清理 → status(3) → upgrade → config_callback 重启 → uninstall_init。
- 单测 94 条全绿

### D18 — 不硬性声明 `install_dep_apps=python312`（README §2.1 选了 A，这里选 B + 探测）
README §2.1 推荐「声明依赖应用中心的 python312」。
**取舍**：默认**不声明**，`cmd/main` 与 `cmd/install_init` 按
`/var/apps/python312/target/bin/python3` → `/usr/local/python312/bin/python3` → 系统
`python3` 的顺序探测。理由：
1. 依赖 A 的收益主要是拿到 `tarfile.data_filter`，而本项目的安全校验完全自研、
   刻意不依赖它（README §7 也是这么要求的）；
2. 代码全程只用标准库且保持 3.11 兼容，系统自带的 3.11.2 完全够用；
3. **风险不对称**：若 `python312` 这个包名/版本在某些 fnOS 版本上对不上，
   **整个安装会直接失败**；而不声明的最坏情况只是跑在 3.11.2 上——这正是支持的配置。
   开发环境无法验证应用中心里是否真有这个包。
**切换方式**：实机确认后，`./scripts/build.sh --with-python312` 即可出带依赖声明的包，
无需改代码。

### D19 — 向导去掉 `tips` 字段（fnpack 1.2.3 不认）
官方文档把 `tips`（只读提示文本）列为向导字段类型之一，但 `fnpack 1.2.3` 的校验器
拒绝它：`Packing failed. File "install" is not valid due to JSON format or content
validation failure`。逐类型二分确认——`text` / `password` / `radio` / `checkbox` /
`select` / `switch` 都通过，只有 `tips` 失败；`stepTitle` 是必填项。
**取舍**：向导里去掉提示文本，把「Unbox 以独立应用用户运行、需要授权」这件事放到
manifest 的 `desc` 和应用内的空状态引导里说（后者本来就更醒目、更可操作）。

### D20 — 嵌套包只支持预览，且内层加密包暂不支持逐层输入密码
嵌套包的实现是「逐层物化到 `@apptemp` 的私有目录」，因此：
- **只做预览不做解压**：要解压内层包，请先把它本身解出来再打开——避免「解压一个
  并不真实存在于磁盘上的文件」这种容易让用户困惑的语义，前端已把按钮禁用并说明；
- **内层包如果自己也加密，当前无法输入密码**：密码会话按「uid + 压缩包真实路径」
  隔离，而内层包的路径是临时文件。要支持需要给会话加一层嵌套链维度，留到后续；
- 上限：单个内层包 2 GiB、物化区总量 4 GiB（LRU 淘汰）、深度 ≤ 3、服务重启清扫。

### D21 —（缺陷修复）存活探针曾因缺少网关身份头返回 401
原实现在路由匹配**之前**统一取身份，导致 `/api/health` 也要求网关头。
外部监控和安装自检拿不到这个头，探针就永远是 401。
（这是 `scripts/install-test.sh` 跑真包时发现的。）
**修复**：改为「先匹配路由、再按路由的 `public` 标记决定是否校验身份」，
目前只有 `/api/health` 是公开的——它不返回任何用户数据。其余接口一律要求网关身份，
安装模拟里加了「缺少身份头的数据接口必须 401」的断言。

## 四、收尾：对抗性复查

新增 `tests/test_adversarial.py`（9 条，一票否决级别）：15 种路径逃逸写法逐条
单独验证 + 合并验证、NUL 字节、80 层深路径、重复条目名、
「先放软链再穿过它写文件」的组合攻击、指向 `/etc/shadow` 的硬链接、
setuid/setgid 剥离、暂存目录命名唯一性。断言口径是**目标目录之外零文件产生**。

### D22 —（缺陷修复）并发解压到同一目录时暂存区会串台
7zz / unrar 的暂存目录原本以 pid 命名（`.unbox-staging-<pid>`）。worker 数默认为 2，
两个任务解压到**同一个目标目录**时就会共用这一个暂存区，`_move_into_place` 会把
对方解出来的文件一并搬走，两个任务互相污染。
**修复**：改为每次解压分配随机后缀的唯一暂存目录，并加了 3 线程并发解压到同一目录的
实测（各自 3 个文件、共 9 个落盘、无残留）与命名唯一性用例。

## 五、最终状态

- **单元测试 103 条全绿**（security 25 / encoding 14 / engines 25 / tasks 11 /
  7zz 19 / 对抗性 9）
- **`scripts/check.sh` 一键全绿**：单测 → 启动自检 → 前端 import 图校验 →
  前端渲染冒烟 → 打包 → 安装模拟
- **双架构 fpk 出包成功**并通过包结构校验
- **安装模拟全流程通过**，`main stop` 耗时 1 秒（应用中心预算 10 秒）

### 上真机前还需要确认的事项

1. `python312` 运行时包在应用中心里的实际存在性与包名——确认后可用
   `./scripts/build.sh --with-python312` 出带依赖声明的包（见 D18）。
2. `unrar` 路径未经实测（开发机上没有 unrar），目前它只在 7zz 缺失时才会被选中（见 D13）。
3. 解压产物的属主固定为应用运行用户 `unbox`，前端解压确认框里已明示；
   实机验证用户在文件管理器里的实际读写体验。
4. `cmd/uninstall_callback` 会执行 userdel/groupdel 并删除 `/var/apps/Unbox`，
   出于安全考虑没有在沙箱里实跑，需要在测试机上真卸载一次确认无残留。
5. 应用中心上架的审核要求（权限说明、隐私声明、第三方二进制分发是否需额外声明）——
   `app/LICENSES/` 已备好 7-Zip 许可全文与说明。
