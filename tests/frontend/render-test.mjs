/**
 * 前端渲染冒烟测试。
 *
 * Node 不能直接 import http:// 模块，所以把 app/www 复制到临时目录后从磁盘导入；
 * 再把 fetch 里指向该目录的 file:// URL 重写回真实的 HTTP 服务，
 * 这样 api.js 的 BASE 推导逻辑（import.meta.url）保持原样不被测试改动。
 */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { installDom } from './domshim.mjs';

const serverBase = process.argv[2];          // http://127.0.0.1:8099/app/Unbox
const archive = process.argv[3];
const wwwSource = process.argv[4];           // 仓库里的 app/www

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'unbox-www-'));
fs.cpSync(wwwSource, tmp, { recursive: true });
const fileBase = pathToFileURL(tmp + '/').href;

const realFetch = globalThis.fetch;
globalThis.fetch = (input, init) => {
  const url = String(input instanceof URL ? input.href : input);
  if (url.startsWith(fileBase)) {
    return realFetch(serverBase.replace(/\/$/, '') + '/' + url.slice(fileBase.length), init);
  }
  return realFetch(input, init);
};

const errors = [];
process.on('uncaughtException', (e) => errors.push(e));
process.on('unhandledRejection', (e) => errors.push(e));

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function renderOnce(query, cacheBust) {
  const { root } = installDom(`${serverBase}/${query}`);
  await import(`${fileBase}assets/app.js${cacheBust}`);
  await sleep(1400);
  return root.toText().replace(/\s+/g, ' ').trim();
}

let bad = 0;
function expect(text, probe, label, required = true) {
  const ok = text.includes(probe);
  if (!ok && required) bad++;
  console.log(`  ${ok ? '✅' : required ? '❌' : '⚠️ '} ${label}`);
}

let text = await renderOnce('', '');
console.log('── 首屏 ──');
console.log('  ' + text.slice(0, 260));
expect(text, 'Unbox', '品牌');
expect(text, '打开压缩包', '打开按钮');
expect(text, '解压任务', '任务面板标题');
expect(text, '还没有打开压缩包', '空状态');
expect(text, '本地开发模式', '开发模式提示');
expect(text, '暂无解压任务', '任务空态');

text = await renderOnce(`?path=${encodeURIComponent(archive)}`, '?v=2');
console.log('\n── 打开 GBK 压缩包 ──');
console.log('  ' + text.slice(0, 320));
expect(text, '工作文档', 'GBK 目录名');
expect(text, '图片', 'GBK 目录名 2');
expect(text, '说明文件.txt', 'GBK 文件名');
expect(text, '解压全部', '解压按钮');
expect(text, '中文GBK包.zip', '面包屑显示包名');

fs.rmSync(tmp, { recursive: true, force: true });

const real = errors.filter((e) => e && !String(e.message || e).includes('AbortError'));
if (real.length) {
  console.log('\n❌ 运行时异常：');
  for (const e of real.slice(0, 5)) console.log('  ', e.stack || e.message || e);
  process.exit(1);
}
console.log(bad ? `\n❌ ${bad} 项断言失败` : '\n✅ 前端渲染检查通过');
process.exit(bad ? 1 : 0);
