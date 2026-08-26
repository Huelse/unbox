/** 静态校验：每个 `import { a, b } from './x.js'` 的名字在目标模块里确实被导出。 */
import fs from 'node:fs';
import path from 'node:path';

const root = 'app/www/assets';
const files = fs.readdirSync(root).filter((f) => f.endsWith('.js')).map((f) => path.join(root, f));
files.push('app/www/vendor/trim-web-app.js');

const exportsOf = new Map();
for (const file of files) {
  const src = fs.readFileSync(file, 'utf8');
  const names = new Set();
  for (const m of src.matchAll(/^export\s+(?:async\s+)?(?:function|class|const|let|var)\s+([A-Za-z0-9_$]+)/gm)) names.add(m[1]);
  for (const m of src.matchAll(/export\s*{([^}]*)}/g)) {
    for (const part of m[1].split(',')) {
      const name = part.trim().split(/\s+as\s+/).pop().trim();
      if (name) names.add(name);
    }
  }
  exportsOf.set(path.resolve(file), names);
}

let bad = 0;
for (const file of files) {
  const src = fs.readFileSync(file, 'utf8');
  for (const m of src.matchAll(/import\s*{([^}]*)}\s*from\s*['"]([^'"]+)['"]/g)) {
    const target = path.resolve(path.dirname(file), m[2]);
    const available = exportsOf.get(target);
    if (!available) { console.log('⚠ 找不到模块', m[2], '(来自', file, ')'); bad++; continue; }
    for (const raw of m[1].split(',')) {
      const name = raw.trim().split(/\s+as\s+/)[0].trim();
      if (name && !available.has(name)) {
        console.log('❌', file, '导入了', target.split('/').pop(), '中不存在的', name);
        bad++;
      }
    }
  }
}
console.log(bad ? `发现 ${bad} 处问题` : '✅ 所有 import 都能对应到导出');
process.exit(bad ? 1 : 0);
