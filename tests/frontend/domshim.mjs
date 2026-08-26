/**
 * 极简 DOM 垫片：让 app.js 能在 Node 里跑起来，用于在没有可用浏览器的环境下
 * 验证「首屏渲染 + 各视图函数」不会抛异常，并能把渲染结果转成文本做断言。
 */

export class Node {
  constructor(tag = '#text', text = '') {
    this.tagName = String(tag).toUpperCase();
    this.nodeValue = text;
    this.childNodes = [];
    this.parentNode = null;
    this.attributes = {};
    this.listeners = {};
    this.style = {};
    this.dataset = {};
    // 预置常见属性，让 el() 的 `key in node` 判定与浏览器一致
    this.id = '';
    this.className = '';
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.selected = false;
    this.title = '';
    this.type = '';
    this.src = '';
    this.alt = '';
    this.href = '';
    this.placeholder = '';
    this.autofocus = false;
    this.onclick = null;
    this._innerHTML = '';
  }

  get classList() {
    const self = this;
    const parts = () => (self.className ? self.className.split(/\s+/).filter(Boolean) : []);
    return {
      add: (c) => { const p = parts(); if (!p.includes(c)) { p.push(c); self.className = p.join(' '); } },
      remove: (c) => { self.className = parts().filter((x) => x !== c).join(' '); },
      toggle: (c, force) => {
        const has = parts().includes(c);
        const want = force === undefined ? !has : Boolean(force);
        if (want && !has) self.classList.add(c);
        if (!want && has) self.classList.remove(c);
      },
      contains: (c) => parts().includes(c),
    };
  }

  set innerHTML(v) { this._innerHTML = v; this.childNodes = []; }
  get innerHTML() { return this._innerHTML; }

  set textContent(v) { this.childNodes = [new Node('#text', String(v))]; }
  get textContent() {
    if (this.tagName === '#TEXT') return this.nodeValue;
    return this.childNodes.map((c) => c.textContent).join('');
  }

  append(...nodes) {
    for (const n of nodes) {
      const node = n instanceof Node ? n : new Node('#text', String(n));
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }

  replaceChildren(...nodes) { this.childNodes = []; this.append(...nodes); }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.childNodes.indexOf(this);
    if (idx >= 0) this.parentNode.childNodes.splice(idx, 1);
  }

  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  removeEventListener(type, fn) {
    this.listeners[type] = (this.listeners[type] || []).filter((f) => f !== fn);
  }

  dispatch(type, event = {}) {
    for (const fn of this.listeners[type] || []) fn({ target: this, ...event });
    if (type === 'click' && typeof this.onclick === 'function') this.onclick({ target: this });
  }

  /** 深度优先找出第一个满足条件的后代 */
  find(predicate) {
    for (const child of this.childNodes) {
      if (child.tagName !== '#TEXT' && predicate(child)) return child;
      const hit = child.find?.(predicate);
      if (hit) return hit;
    }
    return null;
  }

  findAll(predicate, acc = []) {
    for (const child of this.childNodes) {
      if (child.tagName !== '#TEXT' && predicate(child)) acc.push(child);
      child.findAll?.(predicate, acc);
    }
    return acc;
  }

  toText(depth = 0) {
    if (this.tagName === '#TEXT') return this.nodeValue;
    return this.childNodes.map((c) => c.toText(depth + 1)).join('');
  }
}

export function installDom(baseUrl) {
  const document = new Node('#document');
  const registry = new Map();
  document.createElement = (tag) => new Node(tag);
  document.createTextNode = (text) => new Node('#text', text);
  document.getElementById = (id) => registry.get(id) || document.find((n) => n.id === id);
  document.body = new Node('body');
  document.documentElement = new Node('html');
  document.hidden = false;
  document.title = '';
  document.append(document.documentElement, document.body);

  const root = new Node('div');
  root.id = 'app';
  registry.set('app', root);
  document.body.append(root);

  globalThis.Node = Node;
  globalThis.document = document;
  globalThis.window = {
    location: new URL(baseUrl),
    history: { replaceState() {} },
    addEventListener() {},
    removeEventListener() {},
    postMessage() {},
    opener: null,
  };
  // 独立浏览器标签页里 window.parent === window，SDK 的握手要用到
  globalThis.window.parent = globalThis.window;
  globalThis.window.top = globalThis.window;

  globalThis.sessionStorage = {
    _d: {},
    getItem(k) { return this._d[k] ?? null; },
    setItem(k, v) { this._d[k] = v; },
  };
  return { document, root };
}
