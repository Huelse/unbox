/**
 * Unbox 前端主程序。
 *
 * 三块界面（README §10）：
 * 1. 压缩包浏览：面包屑 + 条目表格 + 工具栏（解压 / 编码切换 / 密码 / 预览）
 * 2. 任务面板：轮询进度、取消、历史
 * 3. 目录选择弹窗：走 /api/fs/list + SDK 授权（见 ui.js）
 *
 * 支持 `?path=/vol1/xxx.zip` 直达——飞牛文件管理器通过 `fileTypes` 入口
 * 打开文件时就是追加这个参数。
 */

import { api, ApiError } from './api.js';
import * as sdk from './sdk.js';
import {
  askPassword, confirm, modal, pickArchive, pickDirectory, toast, toastError,
} from './ui.js';
import {
  CONFLICT_LABELS, TASK_STATES, el, formatAgo, formatSize, formatTime, iconFor, mount,
} from './util.js';

/* -- 状态 -------------------------------------------------------------- */

const state = {
  session: null,
  capabilities: null,
  archivePath: null,
  inner: '',
  chain: [],             // 嵌套压缩包的条目链（外 -> 内）
  encoding: '',          // '' = 自动
  passwordToken: null,
  info: null,
  entries: [],
  selection: new Set(),
  loading: false,
  tasks: [],
  tasksOpen: true,
  lastDest: null,
};

let listAbort = null;

/* -- 骨架 -------------------------------------------------------------- */

const dom = {};

function buildShell() {
  dom.crumbs = el('div.crumbs');
  dom.toolbar = el('div.toolbar');
  dom.notices = el('div');
  dom.listing = el('div.listing');
  dom.tasks = el('div.tasks');

  dom.taskCount = el('span.badge.wait', { text: '0' });
  dom.sidebar = el('aside.sidebar', {}, [
    el('h2', {}, [
      el('span', { text: '解压任务' }),
      dom.taskCount,
      el('span.spacer'),
      el('button.btn.small.ghost', { text: '清空历史', onclick: onClearTasks }),
      el('button.btn.small.ghost', { text: '✕', title: '收起', onclick: () => toggleTasks(false) }),
    ]),
    dom.tasks,
  ]);

  dom.toggleTasksButton = el('button.btn', { text: '任务面板', onclick: () => toggleTasks() });

  const shell = el('div.app', {}, [
    el('header.topbar', {}, [
      el('span.brand', {}, [el('span', { text: '🗜️' }), el('span', { text: 'Unbox' })]),
      el('button.btn', { text: '打开压缩包…', onclick: onOpenArchive }),
      el('span.spacer'),
      dom.whoLabel = el('span.who'),
      dom.toggleTasksButton,
    ]),
    el('div.main', {}, [
      el('div.content', {}, [dom.toolbar, dom.crumbs, dom.notices, dom.listing]),
      dom.sidebar,
    ]),
  ]);

  mount(document.getElementById('app'), shell);
}

function toggleTasks(force) {
  state.tasksOpen = force === undefined ? !state.tasksOpen : force;
  dom.sidebar.classList.toggle('hidden', !state.tasksOpen);
}

/* -- 渲染：工具栏 ------------------------------------------------------ */

function renderToolbar() {
  if (!state.archivePath) {
    mount(dom.toolbar, [
      el('button.btn.primary', { text: '打开压缩包…', onclick: onOpenArchive }),
      el('span.who', { text: '选择一个压缩包开始预览' }),
    ]);
    return;
  }

  const info = state.info || {};
  const selectedCount = state.selection.size;
  const canPreview = state.capabilities?.formats?.[info.format]?.available !== false;

  const encodingSelect = el('select.btn', {
    title: '文件名编码',
    onchange: (event) => {
      state.encoding = event.target.value;
      loadLevel(state.inner, { refresh: true });
    },
  }, [
    el('option', { value: '', text: `自动（${info.encoding_detected || '—'}）`,
                   selected: state.encoding === '' }),
    ...(info.encoding_candidates || []).map((name) => el('option', {
      value: name, text: name, selected: state.encoding === name,
    })),
  ]);
  // tar 系与 7z 的文件名本来就是 UTF-8，切换编码没有意义
  encodingSelect.disabled = !String(info.format || '').startsWith('zip');

  const nested = state.chain.length > 0;
  mount(dom.toolbar, [
    el('button.btn.primary', {
      text: selectedCount ? `解压所选 (${selectedCount})` : '解压全部',
      title: nested ? '内层压缩包需要先把它本身解压出来，再打开解压' : '',
      onclick: () => onExtract(selectedCount ? [...state.selection] : null),
      disabled: !canPreview || nested,
    }),
    el('button.btn', {
      text: '全选本层',
      onclick: () => {
        state.entries.forEach((entry) => state.selection.add(entry.path));
        renderListing();
        renderToolbar();
      },
    }),
    selectedCount ? el('button.btn.ghost', {
      text: '清除选择',
      onclick: () => { state.selection.clear(); renderListing(); renderToolbar(); },
    }) : null,
    el('span.spacer', { style: 'flex:1' }),
    encodingSelect,
    info.encrypted ? el('button.btn', {
      text: state.passwordToken ? '🔓 已解锁' : '🔒 输入密码',
      onclick: onEnterPassword,
    }) : null,
    el('button.btn.ghost', { text: '↻', title: '刷新', onclick: () => loadLevel(state.inner, { refresh: true }) }),
  ]);
}

/* -- 渲染：面包屑 ------------------------------------------------------ */

function renderCrumbs() {
  if (!state.archivePath) {
    mount(dom.crumbs, []);
    return;
  }
  const nodes = [
    el('button', {
      text: `🗜️ ${state.archivePath.split('/').pop()}`,
      onclick: () => enterNested([], ''),
    }),
  ];
  // 嵌套包各层：点任意一层可以退回到那一层
  state.chain.forEach((name, index) => {
    nodes.push(el('span.sep', { text: '›' }));
    nodes.push(el('button', {
      text: `🗜️ ${name.split('/').pop()}`,
      onclick: () => enterNested(state.chain.slice(0, index + 1), ''),
    }));
  });

  const parts = state.inner ? state.inner.split('/') : [];
  parts.forEach((part, index) => {
    const target = parts.slice(0, index + 1).join('/');
    nodes.push(el('span.sep', { text: '/' }));
    if (index === parts.length - 1) nodes.push(el('span.current', { text: part }));
    else nodes.push(el('button', { text: part, onclick: () => loadLevel(target) }));
  });
  mount(dom.crumbs, nodes);
}

/* -- 渲染：提示条 ------------------------------------------------------ */

function notice(tone, icon, body) {
  return el(`div.notice.${tone}`, {}, [
    el('span.icon', { text: icon }),
    el('div.body', {}, body),
  ]);
}

function renderNotices() {
  const items = [];
  const info = state.info;

  if (state.session?.dev_mode) {
    items.push(notice('info', '🛠️', '本地开发模式：未经过飞牛统一网关，身份为 dev 用户。'));
  }

  if (info) {
    if (info.encoding_confidence !== undefined && info.encoding_confidence < 0.55
        && String(info.format).startsWith('zip') && !state.encoding) {
      items.push(notice('warn', '🔤',
        `文件名编码判断得分较低（推测为 ${info.encoding_detected}）。如果显示为乱码，请用右上角的编码下拉框手动切换。`));
    }
    if (info.solid) {
      items.push(notice('info', '🐢',
        '这是固实压缩包：预览单个文件需要先解开它前面的内容，可能较慢；整包解压不受影响。'));
    }
    if (info.missing_volumes?.length) {
      items.push(notice('err', '🧩',
        `分卷不完整，缺少：${info.missing_volumes.join('、')}。请把所有分卷放到同一目录后重试。`));
    }
    if (state.chain.length) {
      items.push(notice('info', '🪆',
        `正在查看第 ${state.chain.length} 层嵌套压缩包（最多 ${info.nest_depth_limit || 3} 层）。`
        + '内层内容只能预览；要解压请先把这个内层包本身解压出来，再打开它。'));
    }
    if (info.encrypted && !state.passwordToken) {
      items.push(notice('warn', '🔒', [
        '压缩包内含加密文件，解压前需要输入密码。',
        el('button.btn.small', { text: '输入密码', onclick: onEnterPassword,
                                 style: 'margin-left:8px' }),
      ]));
    }
  }
  mount(dom.notices, items);
}

/* -- 渲染：条目表格 ---------------------------------------------------- */

function renderListing() {
  if (state.loading) {
    mount(dom.listing, el('div.empty', {}, [el('span.spinner'), ' 正在读取压缩包…']));
    return;
  }
  if (!state.archivePath) {
    mount(dom.listing, el('div.empty', {}, [
      el('span.big', { text: '🗜️' }),
      el('div', { text: '还没有打开压缩包' }),
      el('div', { text: '支持 zip / 7z / rar / tar / gz / iso 等格式，可在线预览目录、按需解压',
                  style: 'margin:6px 0 14px' }),
      el('button.btn.primary', { text: '打开压缩包…', onclick: onOpenArchive }),
    ]));
    return;
  }
  if (!state.entries.length) {
    mount(dom.listing, el('div.empty', {}, [
      el('span.big', { text: '📂' }), el('div', { text: '这一层是空的' }),
    ]));
    return;
  }

  const rows = state.entries.map((entry) => {
    const checked = state.selection.has(entry.path);
    const checkbox = el('input', {
      type: 'checkbox', checked,
      onclick: (event) => {
        event.stopPropagation();
        if (event.target.checked) state.selection.add(entry.path);
        else state.selection.delete(entry.path);
        row.classList.toggle('selected', event.target.checked);
        renderToolbar();
      },
    });

    // 包中包：点进去当作一个新的层级展开，而不是当普通文件预览
    const label = entry.is_dir
      ? el('span.label.clickable', { text: entry.name, onclick: () => loadLevel(entry.path) })
      : entry.is_archive
        ? el('span.label.clickable', {
            text: entry.name,
            title: '点击展开这个压缩包',
            onclick: () => enterNested([...state.chain, entry.path], ''),
          })
        : el('span.label.clickable', { text: entry.name, onclick: () => onPreview(entry) });

    const row = el(`tr${checked ? '.selected' : ''}`, {}, [
      el('td.check', {}, checkbox),
      el('td.name', {}, [
        el('span', { text: entry.encrypted ? '🔒' : iconFor(entry) }),
        label,
        entry.kind === 'symlink' ? el('span.badge.warn', { text: '链接' }) : null,
        entry.is_archive ? el('span.badge.run', { text: '可展开' }) : null,
      ]),
      el('td.num', { text: entry.is_dir ? `${entry.child_count ?? 0} 项` : formatSize(entry.size) }),
      el('td.num', { text: entry.is_dir ? '' : formatSize(entry.packed_size) }),
      el('td.time', { text: formatTime(entry.mtime) }),
    ]);
    return row;
  });

  mount(dom.listing, el('table.entries', {}, [
    el('thead', {}, el('tr', {}, [
      el('th.check'),
      el('th', { text: '名称' }),
      el('th.num', { text: '大小' }),
      el('th.num', { text: '压缩后' }),
      el('th.time', { text: '修改时间' }),
    ])),
    el('tbody', {}, rows),
  ]));
}

/* -- 数据加载 ---------------------------------------------------------- */

async function loadLevel(inner = '', options = {}) {
  if (!state.archivePath) return;
  listAbort?.abort();
  listAbort = new AbortController();

  state.loading = true;
  state.inner = inner;
  renderListing();
  renderCrumbs();

  try {
    const data = await api.listArchive(state.archivePath, {
      inner,
      nested: state.chain,
      encoding: state.encoding,
      passwordToken: state.passwordToken,
      refresh: options.refresh,
      signal: listAbort.signal,
    });
    state.info = { ...data.info, nest_depth_limit: data.nest_depth_limit };
    state.entries = data.entries;
    state.loading = false;
    renderListing();
    renderCrumbs();
    renderToolbar();
    renderNotices();
  } catch (error) {
    state.loading = false;
    if (error.name === 'AbortError') return;
    if (error instanceof ApiError && error.code === 'password_required') {
      // onEnterPassword 成功后会自行重载当前层级，这里不再重复请求
      await onEnterPassword();
      return;
    }
    if (error instanceof ApiError && error.code === 'path_not_authorized') {
      return renderAuthorizationPrompt(state.archivePath, error.message);
    }
    state.entries = [];
    renderListing();
    mount(dom.notices, notice('err', '⚠️', error.message || '读取压缩包失败'));
  }
}

/** 未授权时给出可操作的引导，而不是干巴巴一句「无权限」 */
function renderAuthorizationPrompt(path, message) {
  mount(dom.listing, el('div.empty', {}, [
    el('span.big', { text: '🔐' }),
    el('div', { text: message || '该路径尚未授权给 Unbox' }),
    el('div', {
      text: 'Unbox 以独立的应用用户运行，需要你先授权它访问对应的文件或目录。',
      style: 'margin:6px 0 14px',
    }),
    el('div', { style: 'display:flex;gap:8px;justify-content:center' }, [
      el('button.btn.primary', {
        text: '授权这个文件',
        onclick: async () => {
          const result = await sdk.authorizePath(path);
          if (result.ok) { toast('授权成功', 'ok'); openArchive(path); }
          else if (result.reason === 'sdk_unavailable') {
            toast('请到「应用中心 → Unbox → 设置」里添加授权目录后重试', 'err', 8000);
          }
        },
      }),
      el('button.btn', { text: '刷新授权状态', onclick: () => openArchive(path) }),
    ]),
  ]));
}

/** 切换到嵌套链的某一层（空数组表示回到最外层压缩包） */
function enterNested(chain, inner) {
  state.chain = chain;
  state.selection.clear();
  loadLevel(inner || '');
}

/* -- 动作 -------------------------------------------------------------- */

async function onOpenArchive() {
  const path = await pickArchive();
  if (path) openArchive(path);
}

function openArchive(path) {
  state.archivePath = path;
  state.inner = '';
  state.chain = [];
  state.encoding = '';
  state.passwordToken = null;
  state.info = null;
  state.selection.clear();
  sdk.setTitle(`${path.split('/').pop()} - Unbox`);
  // 让刷新页面后仍停在同一个包上，也便于用户复制链接
  const url = new URL(window.location.href);
  url.searchParams.set('path', path);
  window.history.replaceState(null, '', url);
  loadLevel('');
}

async function onEnterPassword(failed = false) {
  const password = await askPassword(state.archivePath, failed);
  if (!password) return false;
  try {
    const data = await api.submitPassword(state.archivePath, password);
    state.passwordToken = data.password_token;
    toast('密码正确', 'ok');
    await loadLevel(state.inner, { refresh: true });
    return true;
  } catch (error) {
    if (error instanceof ApiError && error.code === 'password_wrong') {
      return onEnterPassword(true);
    }
    toastError(error);
    return false;
  }
}

async function onPreview(entry) {
  if (entry.encrypted && !state.passwordToken) {
    const ok = await onEnterPassword();
    if (!ok) return;
  }
  const url = api.previewUrl(state.archivePath, entry.path, {
    nested: state.chain,
    encoding: state.encoding,
    passwordToken: state.passwordToken,
  });
  openPreview(entry, url);
}

function openPreview(entry, url) {
  const isImage = /\.(png|jpe?g|gif|webp|bmp|svg|avif)$/i.test(entry.name);
  const body = el('div', { style: 'min-height:180px' }, [el('span.spinner'), ' 正在读取…']);

  const handle = modal({
    title: entry.name,
    body,
    actions: (close) => [
      el('button.btn', { text: '关闭', onclick: () => close(null) }),
    ],
  });
  handle.box.style.width = 'min(880px, 100%)';

  if (isImage) {
    const img = el('img', {
      src: url, alt: entry.name,
      style: 'max-width:100%;max-height:60vh;object-fit:contain;display:block;margin:0 auto',
      onload: () => mount(body, img),
      onerror: () => mount(body, el('div.notice.err', {}, [
        el('span.icon', { text: '⚠️' }), el('div.body', { text: '无法预览该图片' }),
      ])),
    });
    return;
  }

  fetch(url)
    .then(async (response) => {
      const text = await response.text();
      if (!response.ok) {
        let message = '无法预览该文件';
        try { message = JSON.parse(text).error.message; } catch { /* 非 JSON 错误体 */ }
        throw new Error(message);
      }
      const truncated = response.headers.get('X-Truncated') === '1';
      mount(body, [
        truncated ? el('div.notice.warn', {}, [
          el('span.icon', { text: 'ℹ️' }),
          el('div.body', { text: '文件较大，仅显示开头部分。' }),
        ]) : null,
        el('pre', {
          text,
          style: 'margin:0;max-height:58vh;overflow:auto;background:var(--surface-2);' +
                 'padding:12px;border-radius:8px;white-space:pre-wrap;word-break:break-all',
        }),
      ]);
    })
    .catch((error) => mount(body, el('div.notice.err', {}, [
      el('span.icon', { text: '⚠️' }),
      el('div.body', { text: error.message || '无法预览该文件' }),
    ])));
}

async function onExtract(entries) {
  const info = state.info || {};
  if (info.encrypted && !state.passwordToken) {
    const ok = await onEnterPassword();
    if (!ok) return;
  }

  const dest = await pickDirectory(state.lastDest || '');
  if (!dest) return;
  state.lastDest = dest;

  // 默认值来自安装/配置向导（capabilities.settings.default_conflict）
  const defaultConflict = state.capabilities?.settings?.default_conflict || 'rename';
  const conflictSelect = el('select', {}, Object.entries(CONFLICT_LABELS).map(
    ([value, label]) => el('option', { value, text: label, selected: value === defaultConflict }),
  ));

  const confirmed = await new Promise((resolve) => {
    modal({
      title: '确认解压',
      body: [
        el('div.field', {}, [
          el('label', { text: '解压内容' }),
          el('div', { text: entries ? `已选中的 ${entries.length} 项` : '整个压缩包' }),
        ]),
        el('div.field', {}, [
          el('label', { text: '解压到' }),
          el('div', { text: dest, style: 'word-break:break-all' }),
        ]),
        el('div.field', {}, [
          el('label', { text: '同名文件处理' }),
          conflictSelect,
        ]),
        el('div.hint', {
          text: '解压出来的文件归属于 Unbox 的应用用户。若之后在文件管理器里遇到权限问题，'
              + '可在应用设置中调整该目录的授权。',
        }),
      ],
      actions: (close) => [
        el('button.btn', { text: '取消', onclick: () => close(false) }),
        el('button.btn.primary', { text: '开始解压', onclick: () => close(true) }),
      ],
      onClose: (value) => resolve(value === true),
    });
  });
  if (!confirmed) return;

  try {
    await api.extract({
      path: state.archivePath,
      dest,
      entries,
      conflict: conflictSelect.value,
      encoding: state.encoding || undefined,
      password_token: state.passwordToken || undefined,
    });
    toast('已加入解压队列', 'ok');
    toggleTasks(true);
    refreshTasks();
  } catch (error) {
    toastError(error);
  }
}

async function onClearTasks() {
  if (!(await confirm('清空任务历史', '将删除所有已结束的任务记录，正在进行的任务不受影响。', '清空'))) return;
  try {
    await api.clearTasks();
    refreshTasks();
  } catch (error) {
    toastError(error);
  }
}

/* -- 任务面板 ---------------------------------------------------------- */

function renderTasks() {
  const active = state.tasks.filter((task) => !task.finished).length;
  dom.taskCount.textContent = String(active);
  dom.taskCount.className = `badge ${active ? 'run' : 'wait'}`;

  if (!state.tasks.length) {
    mount(dom.tasks, el('div.empty', { text: '暂无解压任务' }));
    return;
  }

  mount(dom.tasks, state.tasks.map((task) => {
    const meta = TASK_STATES[task.state] || { label: task.state, tone: 'wait' };
    const percent = Math.round((task.progress || 0) * 100);
    return el('div.task', {}, [
      el('div.row', {}, [
        el('span.title', { text: task.archive_name, title: task.archive_path }),
        el('span.spacer'),
        el(`span.badge.${meta.tone}`, { text: meta.label }),
      ]),
      el('div.bar' + (task.state === 'done' ? '.ok' : ['failed', 'bomb_suspected'].includes(task.state) ? '.err' : ''),
         {}, el('i', { style: `width:${task.finished && task.state !== 'done' ? 100 : percent}%` })),
      el('div.meta', {
        text: task.state === 'running'
          ? `${percent}% · ${task.done_files}/${task.total_files} 个文件 · ${formatSize(task.done_bytes)}`
          : `${task.done_files} 个文件 · ${formatSize(task.done_bytes)} · ${formatAgo(task.updated_at)}`,
      }),
      el('div.meta', { text: `→ ${task.dest}` }),
      task.error ? el('div.notice.err', { style: 'margin:4px 0' }, [
        el('span.icon', { text: '⚠️' }), el('div.body', { text: task.error.message }),
      ]) : null,
      task.blocked ? el('div.notice.warn', { style: 'margin:4px 0' }, [
        el('span.icon', { text: '🛡️' }),
        el('div.body', {}, [
          el('div', { text: `已拦截 ${task.blocked} 个不安全条目（路径穿越 / 链接 / 特殊文件）` }),
          el('details', {}, [
            el('summary', { text: '查看详情' }),
            el('ul', { style: 'margin:4px 0;padding-left:18px' },
               (task.warnings || []).map((w) => el('li', { text: w }))),
          ]),
        ]),
      ]) : (task.warnings || []).length ? el('details.meta', {}, [
        el('summary', { text: `${task.warnings.length} 条提示` }),
        el('ul', { style: 'margin:4px 0;padding-left:18px' },
           task.warnings.map((w) => el('li', { text: w }))),
      ]) : null,
      el('div.row', {}, [
        task.finished ? null : el('button.btn.small.danger', {
          text: '取消', onclick: () => onCancelTask(task.id),
        }),
        task.state === 'done' ? el('button.btn.small.ghost', {
          text: '在文件管理器中查看',
          onclick: async () => {
            if (!(await sdk.openInFileManager(task.dest))) toast('当前环境不支持跳转文件管理器');
          },
        }) : null,
      ]),
    ]);
  }));
}

async function onCancelTask(taskId) {
  try {
    await api.cancelTask(taskId);
    toast('已请求取消，正在清理已写出的文件…');
    refreshTasks();
  } catch (error) {
    toastError(error);
  }
}

let pollTimer = null;

async function refreshTasks() {
  try {
    const data = await api.tasks();
    state.tasks = data.tasks || [];
    renderTasks();
  } catch (error) {
    if (!(error instanceof ApiError) || error.code === 'network_error') console.warn(error);
  } finally {
    schedulePoll();
  }
}

/** 有活跃任务时 1 秒轮询一次，空闲时退到 6 秒，避免长期占用 NAS 资源 */
function schedulePoll() {
  clearTimeout(pollTimer);
  const hasActive = state.tasks.some((task) => !task.finished);
  pollTimer = setTimeout(refreshTasks, hasActive ? 1000 : 6000);
}

/* -- 启动 -------------------------------------------------------------- */

async function boot() {
  buildShell();
  renderToolbar();
  renderListing();

  try {
    const [session, capabilities] = await Promise.all([api.session(), api.capabilities()]);
    state.session = session;
    state.capabilities = capabilities;
    dom.whoLabel.textContent = session.dev_mode ? '开发模式' : `${session.username}`;
  } catch (error) {
    mount(dom.notices, notice('err', '⚠️', error.message || '无法连接 Unbox 服务'));
  }

  renderNotices();
  refreshTasks();

  // 文件管理器「用 Unbox 打开」会带上 ?path=
  const initial = new URL(window.location.href).searchParams.get('path');
  if (initial) openArchive(initial);

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refreshTasks();
  });
}

boot();
