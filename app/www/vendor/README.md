# 第三方前端资源

## trim-web-app.js

飞牛 fnOS 官方前端 SDK `@trimjs/web-app` 的 ESM 构建产物（`dist/index.js`），
版本 **0.4.2**，直接取自 npm 包，未做任何修改。

之所以把产物直接放进仓库而不是走 npm 依赖：本项目坚持**零构建**（原生 ES Module
直接由 `http.server` 提供），仓库里不引入 node_modules 与打包工具。该文件是自包含的
（无 `import` 语句、无运行时依赖），可被浏览器直接 `import`。

升级方式：

```sh
curl -sSL https://registry.npmjs.org/@trimjs/web-app/-/web-app-<版本>.tgz \
  | tar xz -O package/dist/index.js > app/www/vendor/trim-web-app.js
```

SDK 用途见 `app/www/assets/sdk.js`：调用 `pickUserFile` / `authorizeUserFile`
让用户在应用内完成目录/文件授权。SDK 不可用时前端自动降级为「引导用户去应用设置里
手动授权」，功能不中断。
