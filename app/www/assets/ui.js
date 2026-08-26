/**
 * 通用 UI 组件：轻提示、模态框、确认框、目录选择器。
 */

import { api, ApiError } from './api.js';
import * as sdk from './sdk.js';
import { el, mount, formatSize, iconFor, basename } from './util.js';

/* -- 轻提示 ------------------------------------------------------------ */

let toastHost = null;

function ensureToastHost() {
  if (!toastHost) {
    toastHost = el('div.toasts');
    document.body.append(toastHost);
  }
  return toastHost;
}

export function toast(message, tone = '', timeout = 4000) {
  const node = el(`div.toast${tone ? '.' + tone : ''}`, { text: message });
  ensureToastHost().append(node);
  setTimeout(() => node.remove(), timeout);
  return node;
}

/** 统一的错误提示：把后端错误码翻译成可操作的中文提示 */
export function toastError(error) {
  if (error && error.name === 'AbortError') return;
  const message = error instanceof ApiError ? error.message : (error && error.message) || '操作失败';
  toast(message, 'err', 6000);
  if (!(error instanceof ApiError)) console.error(error);
}

/* -- 模态框 ------------------------------------------------------------ */

/**
 * 打开一个模态框。
 * @param {{title: string, body: Node|Node[], actions: (close) => Node[], onClose?: Function}} spec
 */
export function modal(spec) {
  const mask = el('div.mask');
  const close = (value) => {
    mask.remove();
    document.removeEventListener('keydown', onKey);
    spec.onClose?.(value);
  };
  function onKey(event) {
    if (event.key === 'Escape') close(null);
  }

  const box = el('div.modal', {}, [
    el('header', { text: spec.title }),
    el('div.body', {}, spec.body),
    el('footer', {}, spec.actions ? spec.actions(close) : [
      el('button.btn', { text: '关闭', onclick: () => close(null) }),
    ]),
  ]);

  mask.append(box);
  mask.addEventListener('click', (event) => {
    if (event.target === mask) close(null);
  });
  document.addEventListener('keydown', onKey);
  document.body.append(mask);
  return { close, box };
}

export function confirm(title, message, okText = '确定') {
  return new Promise((resolve) => {
    modal({
      title,
      body: el('p', { text: message }),
      actions: (close) => [
        el('button.btn', { text: '取消', onclick: () => close(false) }),
        el('button.btn.primary', { text: okText, onclick: () => close(true) }),
      ],
      onClose: (value) => resolve(value === true),
    });
  });
}

/* -- 目录选择器 -------------------------------------------------------- */

/**
 * 目录选择弹窗，走 /api/fs/list（只列授权范围内的目录）。
 * 顶部提供「授权新目录」按钮，走 SDK 的 pickUserFile。
 */
export function pickDirectory(initialPath = '') {
  return new Promise((resolve) => {
    let current = initialPath;
    let chosen = initialPath || null;

    const pathLabel = el('div.hint', { text: '未选择' });
    const list = el('div.picker');
    const upButton = el('button.btn.small', { text: '↑ 上一级', disabled: true });
    const okButton = el('button.btn.primary', { text: '选择此目录', disabled: true });

    async function render(path) {
      mount(list, el('div.item', {}, [el('span.spinner'), ' 加载中…']));
      try {
        const data = await api.listDir(path);
        current = data.path || '';
        chosen = data.is_root_level ? null : current;
        pathLabel.textContent = chosen ? chosen : '请选择一个目录';
        okButton.disabled = !chosen;
        upButton.disabled = data.is_root_level;
        upButton.onclick = () => render(data.parent || '');

        const dirs = data.entries.filter((entry) => entry.is_dir);
        if (!dirs.length) {
          mount(list, el('div.item', {
            text: data.is_root_level
              ? '还没有授权任何目录，请点击上方「授权新目录」'
              : '（该目录下没有子目录）',
          }));
          return;
        }
        mount(list, dirs.map((entry) => el('div.item', {
          onclick: () => render(entry.path),
        }, [el('span', { text: '📁' }), el('span', { text: entry.name })])));
      } catch (error) {
        mount(list, el('div.item', { text: error.message || '加载失败' }));
        okButton.disabled = true;
      }
    }

    const authorizeButton = el('button.btn.small', {
      text: '＋ 授权新目录',
      onclick: async () => {
        const result = await sdk.pickUserFile({ directory: true, title: '选择要授权给 Unbox 的目录' });
        if (result.ok) {
          toast('授权成功', 'ok');
          await render(result.paths[0] || '');
        } else if (result.reason === 'sdk_unavailable') {
          toast('当前环境无法在应用内授权，请到「应用中心 → Unbox → 设置」里添加授权目录', 'err', 8000);
        }
      },
    });

    modal({
      title: '选择解压到的位置',
      body: [
        el('div.row', { style: 'display:flex;gap:8px;align-items:center' }, [upButton, authorizeButton]),
        list,
        pathLabel,
      ],
      actions: (close) => [
        el('button.btn', { text: '取消', onclick: () => close(null) }),
        Object.assign(okButton, { onclick: () => close(chosen) }),
      ],
      onClose: (value) => resolve(value || null),
    });

    render(initialPath);
  });
}

/* -- 文件选择器（打开压缩包） ------------------------------------------ */

export function pickArchive() {
  return new Promise((resolve) => {
    let current = '';
    const list = el('div.picker');
    const upButton = el('button.btn.small', { text: '↑ 上一级', disabled: true });
    const pathLabel = el('div.hint', { text: '' });

    async function render(path) {
      mount(list, el('div.item', {}, [el('span.spinner'), ' 加载中…']));
      try {
        const data = await api.listDir(path, { archivesOnly: true });
        current = data.path || '';
        pathLabel.textContent = current || '已授权的位置';
        upButton.disabled = data.is_root_level;
        upButton.onclick = () => render(data.parent || '');

        if (!data.entries.length) {
          mount(list, el('div.item', {
            text: data.is_root_level
              ? '还没有授权任何目录，请点击「授权压缩文件」直接选文件'
              : '（该目录下没有压缩文件）',
          }));
          return;
        }
        mount(list, data.entries.map((entry) => el('div.item', {
          onclick: () => (entry.is_dir ? render(entry.path) : close(entry.path)),
        }, [
          el('span', { text: iconFor(entry) }),
          el('span', { text: entry.name, style: 'flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis' }),
          entry.is_dir ? null : el('span.hint', { text: formatSize(entry.size) }),
        ])));
      } catch (error) {
        mount(list, el('div.item', { text: error.message || '加载失败' }));
      }
    }

    let close = () => {};
    const handle = modal({
      title: '打开压缩包',
      body: [
        el('div', { style: 'display:flex;gap:8px;align-items:center' }, [
          upButton,
          el('button.btn.small', {
            text: '＋ 授权压缩文件',
            onclick: async () => {
              const result = await sdk.pickUserFile({ directory: false, title: '选择要打开的压缩文件' });
              if (result.ok) close(result.paths[0]);
              else if (result.reason === 'sdk_unavailable') {
                toast('当前环境无法在应用内授权，请到「应用中心 → Unbox → 设置」里添加授权目录', 'err', 8000);
              }
            },
          }),
        ]),
        list,
        pathLabel,
      ],
      actions: (closeFn) => [el('button.btn', { text: '取消', onclick: () => closeFn(null) })],
      onClose: (value) => resolve(value || null),
    });
    close = handle.close;
    render('');
  });
}

/* -- 密码输入 ---------------------------------------------------------- */

export function askPassword(archivePath, previousFailed = false) {
  return new Promise((resolve) => {
    const input = el('input', { type: 'password', placeholder: '请输入压缩包密码', autofocus: true });
    const body = [
      el('div.field', {}, [
        el('label', { text: basename(archivePath) }),
        input,
        el('div.hint', {
          text: '密码只保存在服务内存中，不会写入磁盘或日志；应用重启后需要重新输入。',
        }),
      ]),
    ];
    if (previousFailed) body.unshift(el('div.notice.err', {}, [
      el('span.icon', { text: '⚠️' }), el('div.body', { text: '密码不正确，请重试' }),
    ]));

    const handle = modal({
      title: '该压缩包已加密',
      body,
      actions: (close) => [
        el('button.btn', { text: '取消', onclick: () => close(null) }),
        el('button.btn.primary', { text: '确定', onclick: () => close(input.value) }),
      ],
      onClose: (value) => resolve(value || null),
    });
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') handle.close(input.value);
    });
    setTimeout(() => input.focus(), 30);
  });
}
