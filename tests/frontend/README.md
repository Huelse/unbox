# 前端检查脚本

目标机上不需要 Node，这些脚本仅供开发机使用。

| 脚本 | 作用 |
|---|---|
| `imports.mjs` | 静态校验：每个 `import { a } from './x.js'` 的名字在目标模块里确实导出了 |
| `domshim.mjs` | 极简 DOM 垫片（约 150 行），让前端能在 Node 里跑起来 |
| `render-test.mjs` | 启一个真实后端后，渲染首屏与「打开 GBK 压缩包」两屏并断言关键文案 |

用法见仓库根的 `scripts/check.sh`（会自动起临时后端、造样本、跑完再收尾）。

之所以自己写垫片而不用 jsdom / playwright：本项目坚持零构建、零 node_modules，
而 CI 机器上的 headless Chrome 缺少 `libnspr4` 等系统库无法启动。垫片覆盖了
`el()` / `mount()` 用到的全部 DOM API，足以验证渲染路径不抛异常、文案正确。
