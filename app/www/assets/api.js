/**
 * 后端接口封装。
 *
 * 基地址由本模块自身的 URL 反推：页面既可能挂在网关子路径 `/app/Unbox/`，
 * 也可能是本地开发时的 `http://127.0.0.1:8099/`，而 `/app/Unbox`（无尾斜杠）
 * 下的相对路径会解析到 `/app/`。用 `import.meta.url` 反推最稳。
 */

/** `.../assets/api.js` -> `.../` */
export const BASE = new URL('../', import.meta.url).href;

/** 统一错误对象：带后端的稳定 code，便于前端分支处理 */
export class ApiError extends Error {
  constructor(code, message, status, detail) {
    super(message || '请求失败');
    this.name = 'ApiError';
    this.code = code || 'unknown';
    this.status = status;
    this.detail = detail;
  }
}

function buildUrl(path, params) {
  const url = new URL(path.replace(/^\//, ''), BASE);
  if (params) {
    for (const [key, value] of Object.entries(params)) {
      if (value === null || value === undefined || value === '') continue;
      url.searchParams.set(key, String(value));
    }
  }
  return url;
}

async function request(method, path, { params, body, signal } = {}) {
  const url = buildUrl(path, params);
  const init = { method, signal, headers: {} };
  if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }

  let response;
  try {
    response = await fetch(url, init);
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new ApiError('network_error', '无法连接到 Unbox 服务，请确认应用正在运行', 0);
  }

  const text = await response.text();
  let payload = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = null;
    }
  }

  if (!response.ok) {
    const error = payload && payload.error ? payload.error : {};
    throw new ApiError(error.code, error.message, response.status, error.detail);
  }
  return { data: payload, headers: response.headers };
}

const get = (path, params, signal) => request('GET', path, { params, signal }).then((r) => r.data);
const post = (path, body) => request('POST', path, { body }).then((r) => r.data);
const del = (path) => request('DELETE', path).then((r) => r.data);

export const api = {
  capabilities: () => get('api/capabilities'),
  session: () => get('api/session'),

  listDir: (path, options = {}) =>
    get('api/fs/list', {
      path: path || '',
      refresh: options.refresh ? 1 : '',
      archives_only: options.archivesOnly ? 1 : '',
    }),

  listArchive: (path, options = {}) =>
    request('GET', 'api/archive/list', {
      params: {
        path,
        inner: options.inner || '',
        // 嵌套链用 | 分隔：条目名里逗号常见、斜杠必然出现，只有 | 足够安全
        nested: (options.nested || []).join('|'),
        encoding: options.encoding || '',
        password_token: options.passwordToken || '',
        refresh: options.refresh ? 1 : '',
      },
      signal: options.signal,
    }).then((r) => ({ ...r.data, solidWarning: r.headers.get('X-Solid-Warning') === '1' })),

  submitPassword: (path, password) => post('api/archive/password', { path, password }),

  previewUrl: (path, entry, options = {}) =>
    buildUrl('api/archive/preview', {
      path,
      entry,
      nested: (options.nested || []).join('|'),
      encoding: options.encoding || '',
      password_token: options.passwordToken || '',
    }).href,

  extract: (payload) => post('api/tasks/extract', payload),
  tasks: (limit = 50) => get('api/tasks', { limit }),
  task: (id) => get(`api/tasks/${encodeURIComponent(id)}`),
  cancelTask: (id) => post(`api/tasks/${encodeURIComponent(id)}/cancel`),
  clearTasks: () => del('api/tasks'),
};
