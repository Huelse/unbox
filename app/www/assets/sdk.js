/**
 * 飞牛 fnOS 前端 SDK 包装。
 *
 * SDK 提供的关键能力是**授权**：应用以独立应用用户运行，默认看不到任何用户数据，
 * 必须由用户通过 `pickUserFile` 选择目录/文件，系统才把对应路径的 ACL 授予应用用户。
 *
 * 这里做三件事：
 * 1. 惰性初始化，SDK 加载或初始化失败时整体降级，不让页面白屏；
 * 2. 屏蔽「宿主环境内嵌」与「独立浏览器页面」两种调用路径的差异
 *    （后者要走 `openAppAuth` + 回调页）；
 * 3. 把返回值统一成 `{ok, paths, reason}`。
 */

import { api } from './api.js';

const APP_NAME = 'Unbox';
const AUTH_MESSAGE_TYPE = 'unbox:auth-result';
const STATE_KEY = 'unbox.authState';

let sdkPromise = null;

/** 惰性加载 SDK；失败时返回 null，调用方据此降级 */
async function loadSdk() {
  if (sdkPromise) return sdkPromise;
  sdkPromise = (async () => {
    try {
      const module = await import('../vendor/trim-web-app.js');
      const TrimApp = module.TrimApp || module.default;
      if (!TrimApp) return null;
      // 只构造实例，不在初始化阶段做宿主握手：页面在独立浏览器里打开时，
      // 握手会在 SDK 内部产生一个我们接不到的 rejected promise（控制台报错但无害）。
      // 每个具体方法本来就各自 try/catch，能力可用性在调用时才有意义。
      return new TrimApp();
    } catch (error) {
      console.warn('[Unbox] 飞牛 JS SDK 不可用，已降级为手动授权流程', error);
      return null;
    }
  })();
  return sdkPromise;
}

export async function available() {
  return (await loadSdk()) !== null;
}

/** 页面是否运行在独立浏览器里（而非 fnOS 桌面窗口内） */
async function isStandalone() {
  const sdk = await loadSdk();
  return Boolean(sdk && sdk.isStandaloneWeb);
}

function newAuthState() {
  const state = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
  try {
    sessionStorage.setItem(STATE_KEY, state);
  } catch {
    /* 隐私模式下 sessionStorage 可能不可用，state 校验降级为不校验 */
  }
  return state;
}

/**
 * 等待回调页通过 postMessage 传回授权结果。
 *
 * 移动端/平板浏览器里 `_blank` 可能被打开成新标签页，`window.opener` 不存在，
 * 回调页通知不到本页——因此这里带超时，并由界面上的「刷新授权状态」按钮兜底。
 */
function waitForCallback(timeoutMs = 180000) {
  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      window.removeEventListener('message', onMessage);
      resolve(null);
    }, timeoutMs);

    function onMessage(event) {
      if (event.origin !== window.location.origin) return;
      if (!event.data || event.data.type !== AUTH_MESSAGE_TYPE) return;
      const expected = (() => {
        try {
          return sessionStorage.getItem(STATE_KEY);
        } catch {
          return null;
        }
      })();
      const got = event.data.result && event.data.result.state;
      if (expected && got && expected !== got) return;  // 不是本次请求的结果
      clearTimeout(timer);
      window.removeEventListener('message', onMessage);
      resolve(event.data.result || null);
    }

    window.addEventListener('message', onMessage);
  });
}

function normalize(result) {
  if (!result) return { ok: false, paths: [], reason: 'canceled' };
  if (result.code !== undefined && result.code !== 0) {
    return { ok: false, paths: [], reason: result.msg || '授权未完成' };
  }
  const paths = Array.isArray(result.data) ? result.data : [];
  return { ok: paths.length > 0, paths, reason: paths.length ? null : 'canceled' };
}

/**
 * 让用户选择并授权目录或文件。
 * @param {{directory?: boolean, accept?: string[], title?: string, okText?: string}} options
 */
export async function pickUserFile(options = {}) {
  const sdk = await loadSdk();
  if (!sdk) return { ok: false, paths: [], reason: 'sdk_unavailable' };

  const params = {
    directory: Boolean(options.directory),
    title: options.title || (options.directory ? '选择要授权的目录' : '选择压缩文件'),
    okText: options.okText || '确认授权',
    sidebarGroup: ['myFiles', 'otherShare', 'favorites', 'external'],
  };
  if (options.accept && options.accept.length) params.accept = options.accept;

  try {
    if (await isStandalone()) {
      const state = newAuthState();
      const pending = waitForCallback();
      await sdk.openAppAuth(
        'pickUserFile',
        {
          ...params,
          appName: APP_NAME,
          redirectUri: new URL('callback.html', new URL('./', import.meta.url).href).pathname,
          state,
        },
        { target: '_blank', features: 'width=750,height=630' },
      );
      return normalize(await pending);
    }
    return normalize(await sdk.pickUserFile(params));
  } catch (error) {
    console.warn('[Unbox] 授权选择失败', error);
    return { ok: false, paths: [], reason: error && error.message };
  }
}

/** 对已知路径重新申请授权（授权被移除、或从文件管理器直接跳转进来时用） */
export async function authorizePath(path) {
  const sdk = await loadSdk();
  if (!sdk) return { ok: false, paths: [], reason: 'sdk_unavailable' };
  try {
    if (await isStandalone()) {
      const state = newAuthState();
      const pending = waitForCallback();
      await sdk.openAppAuth(
        'authorizeUserFile',
        {
          appName: APP_NAME,
          path,
          redirectUri: new URL('callback.html', new URL('./', import.meta.url).href).pathname,
          state,
        },
        { target: '_blank', features: 'width=750,height=630' },
      );
      return normalize(await pending);
    }
    return normalize(await sdk.authorizeUserFile(path));
  } catch (error) {
    console.warn('[Unbox] 重新授权失败', error);
    return { ok: false, paths: [], reason: error && error.message };
  }
}

/** 设置宿主窗口标题（宿主环境外静默失败） */
export async function setTitle(title) {
  const sdk = await loadSdk();
  try {
    await sdk?.setTitle?.(title);
  } catch {
    /* 非宿主环境不支持，忽略 */
  }
  document.title = title;
}

/** 在文件管理器中打开路径（用于「解压完成 → 去看看」） */
export async function openInFileManager(path) {
  const sdk = await loadSdk();
  if (!sdk || typeof sdk.openFile !== 'function') return false;
  try {
    await sdk.openFile({ path });
    return true;
  } catch {
    return false;
  }
}

/** 刷新后端记录的授权目录（用户在应用设置里手动授权后调用） */
export async function refreshAuthorizedRoots() {
  return api.listDir('', { refresh: true });
}
