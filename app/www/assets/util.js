/**
 * 通用工具：DOM 构造、格式化、事件。
 *
 * 全站不引入任何框架与构建工具——飞牛应用经统一网关挂在 /app/Unbox 子路径下，
 * 原生 ES Module + 相对路径是最不容易出问题的方案。
 */

/** 创建元素：el('div.card', {onclick}, [子元素...]) */
export function el(spec, props = null, children = null) {
  const [tagAndId, ...classes] = String(spec).split('.');
  const [tag, id] = tagAndId.split('#');
  const node = document.createElement(tag || 'div');
  if (id) node.id = id;
  if (classes.length) node.className = classes.join(' ');

  if (props) {
    for (const [key, value] of Object.entries(props)) {
      if (value === null || value === undefined || value === false) continue;
      if (key.startsWith('on') && typeof value === 'function') {
        node.addEventListener(key.slice(2).toLowerCase(), value);
      } else if (key === 'text') {
        node.textContent = String(value);
      } else if (key === 'html') {
        node.innerHTML = value;
      } else if (key === 'dataset') {
        Object.assign(node.dataset, value);
      } else if (key in node && key !== 'list' && key !== 'style') {
        node[key] = value;
      } else {
        node.setAttribute(key, value === true ? '' : String(value));
      }
    }
  }

  appendChildren(node, children);
  return node;
}

function appendChildren(node, children) {
  if (children === null || children === undefined || children === false) return;
  if (Array.isArray(children)) {
    children.forEach((child) => appendChildren(node, child));
    return;
  }
  node.append(children instanceof Node ? children : document.createTextNode(String(children)));
}

/** 清空并填充容器 */
export function mount(container, children) {
  container.replaceChildren();
  appendChildren(container, children);
  return container;
}

const SIZE_UNITS = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];

/** 字节数 -> 人类可读 */
export function formatSize(bytes) {
  if (bytes === null || bytes === undefined) return '—';
  let value = Number(bytes);
  if (!Number.isFinite(value)) return '—';
  if (value < 1024) return `${Math.round(value)} B`;
  let unit = 0;
  while (value >= 1024 && unit < SIZE_UNITS.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(1)} ${SIZE_UNITS[unit]}`;
}

/** Unix 秒 -> 本地时间字符串 */
export function formatTime(seconds) {
  if (!seconds) return '—';
  const date = new Date(seconds * 1000);
  if (Number.isNaN(date.getTime())) return '—';
  const pad = (n) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
         `${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/** 相对时间，用于任务列表 */
export function formatAgo(seconds) {
  if (!seconds) return '';
  const delta = Date.now() / 1000 - seconds;
  if (delta < 60) return '刚刚';
  if (delta < 3600) return `${Math.floor(delta / 60)} 分钟前`;
  if (delta < 86400) return `${Math.floor(delta / 3600)} 小时前`;
  return formatTime(seconds);
}

/** 路径的最后一段 */
export function basename(path) {
  if (!path) return '';
  const trimmed = String(path).replace(/\/+$/, '');
  const index = trimmed.lastIndexOf('/');
  return index >= 0 ? trimmed.slice(index + 1) : trimmed;
}

/** 按扩展名给个图标字符（不引入图标字体） */
export function iconFor(entry) {
  if (entry.is_dir) return '📁';
  const name = (entry.name || '').toLowerCase();
  if (/\.(zip|7z|rar|tar|gz|bz2|xz|zst|iso|cab|wim)$/.test(name)) return '🗜️';
  if (/\.(png|jpe?g|gif|webp|bmp|svg|heic)$/.test(name)) return '🖼️';
  if (/\.(mp4|mkv|avi|mov|flv|webm)$/.test(name)) return '🎬';
  if (/\.(mp3|flac|wav|aac|ogg)$/.test(name)) return '🎵';
  if (/\.(txt|md|log|json|xml|ya?ml|ini|conf|csv)$/.test(name)) return '📄';
  if (/\.(pdf)$/.test(name)) return '📕';
  if (/\.(docx?|xlsx?|pptx?)$/.test(name)) return '📘';
  return '📄';
}

/** 简单防抖 */
export function debounce(fn, wait = 200) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), wait);
  };
}

/** 任务状态 -> 中文标签与样式类 */
export const TASK_STATES = {
  pending: { label: '排队中', tone: 'wait' },
  running: { label: '解压中', tone: 'run' },
  done: { label: '已完成', tone: 'ok' },
  failed: { label: '失败', tone: 'err' },
  canceled: { label: '已取消', tone: 'wait' },
  bomb_suspected: { label: '疑似解压炸弹', tone: 'err' },
  interrupted: { label: '已中断', tone: 'warn' },
};

export const CONFLICT_LABELS = {
  skip: '跳过已存在的文件',
  overwrite: '覆盖已存在的文件',
  rename: '自动重命名（追加序号）',
};
