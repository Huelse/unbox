# 随包分发的第三方组件许可

## 7-Zip（`app/bin/7zz`）

`bin/7zz` 是 7-Zip 官方 Linux 版的静态可执行文件 `7zzs`（版本 26.02），
按目标架构（x86_64 / arm64）在打包时选入，未做任何修改。

许可全文见 `7-Zip-License.txt`：7-Zip 主体采用 **GNU LGPL**，其中的
**unRAR 代码另有限制**——不得用它逆向 RAR 压缩算法或编写 RAR 兼容压缩器。
本应用只把 7-Zip 当作独立子进程调用来**解压**，不链接其代码、不实现任何压缩器，
符合上述条件。

上游：<https://www.7-zip.org/> ・ 源码：<https://github.com/ip7z/7zip>

## @trimjs/web-app（`app/www/vendor/trim-web-app.js`）

飞牛 fnOS 官方前端 SDK 的 ESM 构建产物（版本 0.4.2），原样内联，用于在应用内
调起系统的文件/目录授权界面。说明与升级方式见 `app/www/vendor/README.md`。
