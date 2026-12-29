// 面板（index.html 裡的程式）和手機版面（remote.js）：用假的 DOM、fetch、WebSocket、計時器、收音程式跑，不開瀏覽器。
// 看的是：電腦面板照舊（不多載入、不多連線）；遠端的通行碼、WebSocket 關閉碼、12 秒重連；開始會議和「繼續收音」在按下的當下
// 同步呼叫收音程式；電腦來的指令交給收音程式；分析第一次預設 Claude；remote.json 沒允許的選項不出現；status.remote 的文字；
// 注音選字的 Enter；返回鍵的攔截；iPhone 的分頁；分享紀錄。
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.resolve(__dirname, "..", "..");
const STATIC = path.join(ROOT, "meeting_tool", "static");
// MT_INDEX_HTML：換成別的 index.html（拿掉某個做法的副本），確認測試在沒有那個做法時會失敗
const HTML = fs.readFileSync(process.env.MT_INDEX_HTML ? path.resolve(process.env.MT_INDEX_HTML) : path.join(STATIC, "index.html"), "utf8");
const SCRIPT = HTML.slice(HTML.indexOf("<script>") + "<script>".length, HTML.lastIndexOf("</script>"));
// MT_REMOTE_JS：換成別的 remote.js（拿掉某個修正的副本），確認測試在沒有修正時會失敗
const REMOTE_JS = fs.readFileSync(process.env.MT_REMOTE_JS ? path.resolve(process.env.MT_REMOTE_JS) : path.join(STATIC, "remote.js"), "utf8");
const RECORDER_JS = fs.readFileSync(path.join(STATIC, "recorder.js"), "utf8");
const PC_CAPTURE_JS = fs.readFileSync(path.join(STATIC, "pc-capture.js"), "utf8");
const EDGE_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0";

// ---------------------------------------------------------------- 假的 DOM（只做面板用得到的部分）
const VOID = new Set(["meta", "input", "br", "img", "link", "hr"]);
const RAW = new Set(["style", "script", "textarea", "title"]);
const ENT = { "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"', "&#39;": "'", "&nbsp;": "\u00a0" };
const decode = (s) => s.replace(/&(amp|lt|gt|quot|#39|nbsp);/g, (m) => ENT[m]);
const BOOL_ATTRS = ["hidden", "disabled", "open", "multiple", "readOnly", "required"];
const STR_ATTRS = ["title", "type", "placeholder", "href", "download", "src", "name", "alt", "lang", "rel", "htmlFor"];

class FNode {
  constructor(doc) { this.ownerDocument = doc; this.parentNode = null; }
  get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; }
  get nextSibling() { const p = this.parentNode; if (!p) return null; return p.childNodes[p.childNodes.indexOf(this) + 1] || null; }
  remove() { if (this.parentNode) this.parentNode._drop(this); }
  after(...ns) {
    const p = this.parentNode; if (!p) return;
    let ref = this.nextSibling;
    for (const n of ns) p.insertBefore(p._node(n), ref);
  }
  before(...ns) { const p = this.parentNode; if (!p) return; for (const n of ns) p.insertBefore(p._node(n), this); }
}
class FText extends FNode {
  constructor(doc, data) { super(doc); this.nodeType = 3; this.data = String(data); }
  get textContent() { return this.data; }
  set textContent(v) { this.data = String(v); }
}

function classListOf(e) {
  const get = () => (e.getAttribute("class") || "").split(/\s+/).filter(Boolean);
  const set = (l) => e.setAttribute("class", l.join(" "));
  return {
    add: (...cs) => { const l = get(); for (const c of cs) if (!l.includes(c)) l.push(c); set(l); },
    remove: (...cs) => set(get().filter((x) => !cs.includes(x))),
    toggle: (c, force) => { const has = get().includes(c), on = force === undefined ? !has : !!force; if (on && !has) set([...get(), c]); if (!on && has) set(get().filter((x) => x !== c)); return on; },
    contains: (c) => get().includes(c),
    get length() { return get().length; },
  };
}

class FElement extends FNode {
  constructor(doc, tag) {
    super(doc);
    this.nodeType = 1; this.localName = tag.toLowerCase(); this.tagName = tag.toUpperCase();
    this.childNodes = []; this.attrs = new Map(); this.style = {}; this.listeners = [];
    this.scrollTop = 0; this.scrollHeight = 0; this.clientHeight = 0;
    this._value = null; this._checked = false; this._selected = false;
    this.classList = classListOf(this);
    const me = this;
    this.dataset = new Proxy({}, {
      get: (t, k) => me.getAttribute("data-" + String(k).replace(/[A-Z]/g, (c) => "-" + c.toLowerCase())) ?? undefined,
      set: (t, k, v) => { me.setAttribute("data-" + String(k).replace(/[A-Z]/g, (c) => "-" + c.toLowerCase()), String(v)); return true; },
    });
  }
  getAttribute(n) { return this.attrs.has(n) ? this.attrs.get(n) : null; }
  setAttribute(n, v) { this.attrs.set(n, String(v)); }
  hasAttribute(n) { return this.attrs.has(n); }
  removeAttribute(n) { this.attrs.delete(n); }
  get id() { return this.getAttribute("id") || ""; }
  set id(v) { this.setAttribute("id", v); }
  get className() { return this.getAttribute("class") || ""; }
  set className(v) { this.setAttribute("class", v); }
  get children() { return this.childNodes.filter((n) => n.nodeType === 1); }
  get firstChild() { return this.childNodes[0] || null; }
  get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; }
  get firstElementChild() { return this.children[0] || null; }
  get lastElementChild() { const c = this.children; return c[c.length - 1] || null; }
  get textContent() { return this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(v) { this.childNodes.forEach((n) => { n.parentNode = null; }); this.childNodes = []; if (v !== "" && v != null) this.append(String(v)); }
  get innerHTML() { throw new Error("面板不可以用 innerHTML"); }
  set innerHTML(v) { throw new Error("面板不可以用 innerHTML"); }
  _node(n) { return typeof n === "string" ? new FText(this.ownerDocument, n) : n; }
  _drop(n) { const i = this.childNodes.indexOf(n); if (i >= 0) this.childNodes.splice(i, 1); n.parentNode = null; }
  insertBefore(n, ref) {
    n = this._node(n);
    if (n.parentNode) n.parentNode._drop(n);
    const i = ref ? this.childNodes.indexOf(ref) : -1;
    if (i < 0) this.childNodes.push(n); else this.childNodes.splice(i, 0, n);
    n.parentNode = this;
    return n;
  }
  appendChild(n) { return this.insertBefore(n, null); }
  append(...ns) { for (const n of ns) this.insertBefore(n, null); }
  prepend(...ns) { const first = this.firstChild; for (const n of ns) this.insertBefore(n, first); }
  removeChild(n) { this._drop(n); return n; }
  replaceChildren(...ns) { this.childNodes.slice().forEach((n) => this._drop(n)); this.append(...ns); }
  contains(n) { for (; n; n = n.parentNode) if (n === this) return true; return false; }
  descendants() { const out = []; const walk = (e) => { for (const c of e.childNodes) if (c.nodeType === 1) { out.push(c); walk(c); } }; walk(this); return out; }
  querySelectorAll(sel) { const s = parseSel(sel); return this.descendants().filter((e) => matchSel(e, s)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  matches(sel) { return matchSel(this, parseSel(sel)); }
  closest(sel) { const s = parseSel(sel); for (let e = this; e && e.nodeType === 1; e = e.parentNode) if (matchSel(e, s)) return e; return null; }
  // 表單
  get value() {
    if (this.localName === "select") { const o = this.options[this.selectedIndex]; return o ? o.value : ""; }
    if (this.localName === "option") return this.hasAttribute("value") ? this.getAttribute("value") : this.textContent;
    if (this._value == null) return this.localName === "textarea" ? this.textContent : (this.getAttribute("value") || "");
    return this._value;
  }
  set value(v) {
    if (this.localName === "select") { const i = this.options.findIndex((o) => o.value === String(v)); this.options.forEach((o, j) => { o._selected = j === i; }); return; }
    if (this.localName === "option") { this.setAttribute("value", v); return; }
    this._value = String(v);
  }
  get options() { return this.descendants().filter((e) => e.localName === "option"); }
  get selectedIndex() { const o = this.options; const i = o.findIndex((x) => x._selected); return i >= 0 ? i : (o.length ? 0 : -1); }
  get checked() { return this._checked; }
  set checked(v) { this._checked = !!v; }
  get selected() { return this._selected; }
  set selected(v) { this._selected = !!v; }
  focus() { this.ownerDocument.activeElement = this; }
  blur() {} select() {} scrollIntoView() {}
  // 事件：先 capture（document 往下），再目標，再 bubble（往上到 window）
  addEventListener(type, fn, opt) { this.listeners.push({ type, fn, capture: opt === true || !!(opt && opt.capture) }); }
  removeEventListener(type, fn) { this.listeners = this.listeners.filter((l) => !(l.type === type && l.fn === fn)); }
  dispatchEvent(ev) { return dispatch(this, ev); }
  click() {
    if (this.hasAttribute("disabled")) return mkEvent("click");
    const ev = mkEvent("click", { bubbles: true, cancelable: true });
    const box = this.localName === "input" && (this.type === "checkbox");
    if (box) this.checked = !this.checked;
    dispatch(this, ev);
    if (box) dispatch(this, mkEvent("change", { bubbles: true }));
    return ev;
  }
}
for (const a of BOOL_ATTRS) {
  const attr = a.toLowerCase();
  Object.defineProperty(FElement.prototype, a, {
    get() { return this.hasAttribute(attr); },
    set(v) { if (v) this.setAttribute(attr, ""); else this.removeAttribute(attr); },
  });
}
for (const a of STR_ATTRS) {
  const attr = a === "htmlFor" ? "for" : a;
  Object.defineProperty(FElement.prototype, a, {
    get() { return this.getAttribute(attr) || (a === "type" && this.localName === "input" ? "text" : ""); },
    set(v) { this.setAttribute(attr, v); },
  });
}

function mkEvent(type, o) { return Object.assign({ type, bubbles: false, cancelable: false, results: [] }, o || {}); }
function listenersOf(n) { return n.listeners || (n === n.__win ? n.listeners : []); }
function dispatch(target, ev) {
  ev.target = target; ev.defaultPrevented = false; ev.results = ev.results || [];
  let stop = false, imm = false;
  ev.preventDefault = () => { if (ev.cancelable !== false) ev.defaultPrevented = true; };
  ev.stopPropagation = () => { stop = true; };
  ev.stopImmediatePropagation = () => { stop = true; imm = true; };
  const up = [];
  for (let n = target.parentNode; n; n = n.parentNode) up.push(n);
  const doc = target.ownerDocument || target;
  if (doc && doc.defaultView && target !== doc.defaultView) up.push(doc.defaultView);
  const run = (n, phase, prop) => {
    ev.currentTarget = n;
    for (const l of (n.listeners || []).slice()) {
      if (l.type !== ev.type || (phase === "capture" && !l.capture) || (phase === "bubble" && l.capture)) continue;
      ev.results.push(l.fn.call(n, ev));
      if (imm) return;
    }
    if (prop && typeof n["on" + ev.type] === "function") ev.results.push(n["on" + ev.type].call(n, ev));
  };
  for (const n of up.slice().reverse()) { run(n, "capture", false); if (stop) return !ev.defaultPrevented; }
  run(target, "target", true);
  if (stop) return !ev.defaultPrevented;
  if (ev.bubbles) for (const n of up) { run(n, "bubble", true); if (stop) break; }
  return !ev.defaultPrevented;
}

// 選擇器：tag、#id、.class、[attr]、[attr="v"]，空白（子孫）和 >（子）
function parseSel(sel) {
  return sel.split(",").map((one) => {
    const parts = [];
    const re = /\s*(>)?\s*([^\s>]+)/g;
    let m;
    while ((m = re.exec(one.trim()))) parts.push({ comb: m[1] ? ">" : " ", c: parseCompound(m[2]) });
    return parts;
  });
}
function parseCompound(s) {
  const c = { tag: null, ids: [], cls: [], attrs: [] };
  const re = /([a-zA-Z][\w-]*)|#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:="([^"]*)")?\]/g;
  let m;
  while ((m = re.exec(s))) {
    if (m[1]) c.tag = m[1].toLowerCase(); else if (m[2]) c.ids.push(m[2]); else if (m[3]) c.cls.push(m[3]);
    else c.attrs.push([m[4], m[5]]);
  }
  return c;
}
function matchCompound(e, c) {
  if (!e || e.nodeType !== 1) return false;
  if (c.tag && e.localName !== c.tag) return false;
  if (c.ids.some((i) => e.id !== i)) return false;
  if (c.cls.some((k) => !e.classList.contains(k))) return false;
  return c.attrs.every(([n, v]) => e.hasAttribute(n) && (v === undefined || e.getAttribute(n) === v));
}
function matchParts(e, parts, i) {
  if (!matchCompound(e, parts[i].c)) return false;
  if (i === 0) return true;
  if (parts[i].comb === ">") return matchParts(e.parentNode, parts, i - 1);
  for (let a = e.parentNode; a && a.nodeType === 1; a = a.parentNode) if (matchParts(a, parts, i - 1)) return true;
  return false;
}
function matchSel(e, groups) { return groups.some((parts) => matchParts(e, parts, parts.length - 1)); }

class FDocument {
  constructor() {
    this.nodeType = 9; this.listeners = []; this.visibilityState = "visible"; this.title = ""; this.activeElement = null;
    this.parentNode = null;
  }
  createElement(t) { return new FElement(this, t); }
  createTextNode(t) { return new FText(this, t); }
  get head() { return this.documentElement.querySelector("head"); }
  get body() { return this.documentElement.querySelector("body"); }
  getElementById(id) { return this.documentElement.descendants().find((e) => e.id === id) || null; }
  querySelectorAll(sel) { const s = parseSel(sel); return [this.documentElement, ...this.documentElement.descendants()].filter((e) => matchSel(e, s)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  addEventListener(type, fn, opt) { this.listeners.push({ type, fn, capture: opt === true || !!(opt && opt.capture) }); }
  removeEventListener(type, fn) { this.listeners = this.listeners.filter((l) => !(l.type === type && l.fn === fn)); }
  dispatchEvent(ev) { return dispatch(this, ev); }
}

function parseHTML(html, doc) {
  const root = { childNodes: [], node: null };
  const stack = [];
  let cur = null, i = 0;
  const add = (n) => { if (cur) cur.append(n); else root.childNodes.push(n); };
  const tagRe = /^<([a-zA-Z][\w-]*)((?:\s+[^\s=>/]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+))?)*)\s*\/?>/;
  while (i < html.length) {
    if (html.startsWith("<!--", i)) { i = html.indexOf("-->", i) + 3; continue; }
    if (html.startsWith("<!", i)) { i = html.indexOf(">", i) + 1; continue; }
    if (html.startsWith("</", i)) {
      const j = html.indexOf(">", i), name = html.slice(i + 2, j).trim().toLowerCase();
      while (stack.length) { const e = stack.pop(); if (e.localName === name) break; }
      cur = stack[stack.length - 1] || null; i = j + 1; continue;
    }
    const m = html[i] === "<" ? tagRe.exec(html.slice(i)) : null;
    if (m) {
      const e = doc.createElement(m[1]);
      const ar = /([^\s=>/]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;
      let a;
      while ((a = ar.exec(m[2]))) e.setAttribute(a[1].toLowerCase(), decode(a[2] ?? a[3] ?? a[4] ?? ""));
      if (e.hasAttribute("checked")) e._checked = true;
      if (e.hasAttribute("selected")) e._selected = true;
      add(e); i += m[0].length;
      if (RAW.has(e.localName)) {
        const end = html.indexOf("</" + e.localName, i);
        if (end > i) e.append(decode(html.slice(i, end)));
        i = html.indexOf(">", end) + 1;
      } else if (!VOID.has(e.localName)) { stack.push(e); cur = e; }
      continue;
    }
    const j = html.indexOf("<", i + 1), text = html.slice(i, j < 0 ? html.length : j);
    if (cur) cur.append(decode(text));
    i = j < 0 ? html.length : j;
  }
  return root.childNodes.find((n) => n.nodeType === 1 && n.localName === "html");
}

// ---------------------------------------------------------------- 假的瀏覽器環境
const plain = (x) => JSON.parse(JSON.stringify(x));   // 面板那邊（另一個 vm）做的物件，比對前先變成這邊的
async function settle(rounds) { for (let k = 0; k < (rounds || 25); k++) await new Promise((r) => setImmediate(r)); }

class Timers {
  constructor() { this.t = 100000; this.q = []; this.n = 1; }
  set(fn, ms, every) { const id = this.n++; this.q.push({ id, at: this.t + Math.max(0, Number(ms) || 0), fn, every }); return id; }
  clear(id) { this.q = this.q.filter((x) => x.id !== id); }
  async advance(ms) {
    const end = this.t + ms;
    for (let guard = 0; guard < 100000; guard++) {
      await settle();
      let best = null;
      for (const x of this.q) if (x.at <= end && (!best || x.at < best.at || (x.at === best.at && x.id < best.id))) best = x;
      if (!best) break;
      if (best.at > this.t) this.t = best.at;
      if (best.every) best.at = this.t + best.every; else this.clear(best.id);
      best.fn();
    }
    this.t = end;
    await settle();
  }
}

function storage(init) {
  const m = new Map(Object.entries(init || {}));
  return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => { m.set(k, String(v)); }, removeItem: (k) => { m.delete(k); }, _m: m };
}

class FakeRec {
  constructor(opts, log) {
    this.opts = opts; this.log = log; this.fns = [];
    this.st = { state: "idle", link: "ok", unsent_sec: 0, unsent_level: "ok", level_db: -100, device: "", wake_lock: true, idb_ok: true,
      idb_warning: "", agc: true, error: "", message: "", meeting_id: null, stream_key: null, refused_sec: 0, refused_detail: "" };
    this.startP = null;
  }
  on(fn) { this.fns.push(fn); return () => {}; }
  getState() { return Object.assign({}, this.st); }
  set(p) { Object.assign(this.st, p); for (const f of this.fns.slice()) f(this.getState()); }
  init() { this.log.push(["init"]); return Promise.resolve(); }
  startMeeting(p) { this.log.push(["startMeeting", p]); this.set({ state: "starting", message: "打開麥克風中" }); return this.startP || Promise.resolve({ meeting_id: 7 }); }
  tapResume() { this.log.push(["tapResume"]); if (!["paused", "interrupted", "needs_tap"].includes(this.st.state)) return false; this.set({ state: "recording" }); return true; }
  resume() { this.log.push(["resume"]); return true; }
  pause() { this.log.push(["pause"]); this.set({ state: "paused" }); return Promise.resolve(true); }
  mark(note) { this.log.push(["mark", note]); return true; }
  end() { this.log.push(["end"]); this.set({ state: "ending" }); return Promise.resolve(true); }
  handleCommand(m) { this.log.push(["handleCommand", m]); return true; }
  recheck() { this.log.push(["recheck"]); return Promise.resolve(true); }
  discardRefused() { this.log.push(["discardRefused"]); this.set({ refused_sec: 0, refused_detail: "" }); return 1; }
}

const HOST = "pc.example.ts.net";
// 預設的伺服器：遠端通行碼每拿一次換一組（rt-1、rt-2…），其他 GET 回空的清單
function defaultRoutes(env) {
  return {
    "GET /api/remote/token": (req) => (req.headers["X-Remote"] === "1" ? { status: 200, body: { token: "rt-" + (++env.tokens) } } : { status: 403, body: { detail: "缺少 X-Remote 標頭" } }),
    "GET /api/meetings": () => ({ status: 200, body: [] }),
    "GET /api/unfinished": () => ({ status: 200, body: [] }),
    "GET /api/key": () => ({ status: 200, body: { configured: false, source: null, host: "api.anthropic.com" } }),
    "GET /api/glossaries": () => ({ status: 200, body: ["llm"] }),
    "GET /api/devices": () => ({ status: 200, body: { known: true, mic: "麥克風", sys: "喇叭" } }),
  };
}

// opts: remote、url（網址）、width、height、storage、routes（覆蓋的路由）、share（navigator.share）、ua
// 公司版：company（伺服器加的 data-company、data-record；record: false 就只有前一個）、recCfg（data-rec-cfg，物件或字串）
function boot(opts) {
  opts = opts || {};
  const doc = new FDocument();
  const html = parseHTML(HTML, doc);
  doc.documentElement = html; html.parentNode = doc;
  if (opts.remote) html.setAttribute("data-remote", "1");   // 伺服器在遠端連接埠送出時加的（server.remote_index）
  if (opts.company) {                                        // 公司版的伺服器在本機連接埠送出時加的
    html.setAttribute("data-company", "1");
    if (opts.record !== false) html.setAttribute("data-record", "1");
    if (opts.recCfg !== undefined) html.setAttribute("data-rec-cfg", typeof opts.recCfg === "string" ? opts.recCfg : JSON.stringify(opts.recCfg));
  }
  for (const [k, v] of Object.entries(opts.attrs || {})) html.setAttribute(k, v);   // 其他版本（小程式版）在 <html> 上的標記
  const url = new URL(opts.url || (opts.remote ? `https://${HOST}/` : (opts.company ? "http://localhost:8443/" : "http://127.0.0.1:8765/") + (opts.hash || "")));
  const timers = new Timers();
  const env = { doc, timers, fetches: [], sockets: [], confirms: [], answer: true, tokens: 0, pushed: [], backs: 0, recLog: [], shares: [] };
  const routes = Object.assign(defaultRoutes(env), opts.routes || {});
  const win = {
    listeners: [], console,
    location: { protocol: url.protocol, host: url.host, hostname: url.hostname, pathname: url.pathname, hash: url.hash, href: url.href,
      reload() { env.reloaded = true; } },
    history: {
      replaceState(s, t, u) { env.replaced = u; win.location.hash = ""; },
      pushState(s) { env.pushed.push(s); },
      back() { env.backs++; },
    },
    localStorage: storage(opts.storage), sessionStorage: storage(opts.session),
    setTimeout: (f, ms) => timers.set(f, ms), clearTimeout: (id) => timers.clear(id),
    setInterval: (f, ms) => timers.set(f, ms, Math.max(1, ms)), clearInterval: (id) => timers.clear(id),
    performance: { now: () => timers.t },
    confirm: (m) => { env.confirms.push(m); return env.answer; },
    alert: () => {},
    matchMedia: (q) => {   // 只認 (max-width: N px)、(max-height: N px)，逗號是「或」
      const hit = q.split(",").some((one) => {
        const w = /max-width:\s*(\d+)px/.exec(one), h = /max-height:\s*(\d+)px/.exec(one);
        return (w && (opts.width || 1280) <= Number(w[1])) || (h && (opts.height || 900) <= Number(h[1]));
      });
      const mql = { media: q, matches: hit, listeners: [],
        addEventListener(t, f) { this.listeners.push(f); } };
      env.mql = mql; return mql;
    },
    navigator: Object.assign({ userAgent: opts.ua || (opts.company ? EDGE_UA : "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) Version/17.2 Mobile/15E148 Safari/604.1"),
      maxTouchPoints: opts.company ? 0 : 5 }, opts.navigator || {}),
    URL: { createObjectURL: () => "blob:fake", revokeObjectURL() {} },
    Blob, File,
    addEventListener(type, fn, opt) { win.listeners.push({ type, fn, capture: opt === true || !!(opt && opt.capture) }); },
    removeEventListener(type, fn) { win.listeners = win.listeners.filter((l) => !(l.type === type && l.fn === fn)); },
    dispatchEvent(ev) { return dispatch(win, ev); },
    fetch(u, init) {
      init = init || {};
      const req = { url: u, method: init.method || "GET", headers: Object.assign({}, init.headers || {}), body: init.body ? JSON.parse(init.body) : undefined };
      env.fetches.push(req);
      const key = `${req.method} ${String(u).split("?")[0]}`;
      const h = routes[key] || routes[`${req.method} ${u}`];
      return Promise.resolve().then(() => (h ? h(req) : { status: 404, body: { detail: "Not Found" } })).then((r) => ({
        ok: r.status >= 200 && r.status < 300, status: r.status,
        json: async () => { if (r.body === undefined) throw new SyntaxError("not json"); return JSON.parse(JSON.stringify(r.body)); },
        blob: async () => new Blob([]),
      }));
    },
    WebSocket: class {
      constructor(u) { this.url = u; this.sent = []; this.closed = false; env.sockets.push(this); }
      send(x) { this.sent.push(x); }
      close() { this.closed = true; }
      open() { if (this.onopen) this.onopen({}); }
      msg(o) { if (this.onmessage) this.onmessage({ data: JSON.stringify(o) }); }
      shut(code) { if (this.onclose) this.onclose({ code }); }
    },
  };
  win.window = win; win.self = win; doc.defaultView = win; win.document = doc;
  win.__win = win;
  const ctx = vm.createContext(win);
  env.win = win; env.ctx = ctx;
  env.$ = (id) => doc.getElementById(id);
  env.run = (code, name) => vm.runInContext(code, ctx, { filename: name || "test.js" });
  env.run(SCRIPT, "index.html");
  env.ws = () => env.sockets[env.sockets.length - 1];
  env.scripts = () => doc.head.children.filter((e) => e.localName === "script").map((e) => e);
  env.calls = (p) => env.fetches.filter((f) => String(f.url).startsWith(p));
  // 收音程式（假的，或真的 recorder.js）和 remote.js：照 index.html 加進 <head> 的順序「載入」
  env.loadRecorder = (real) => {
    const s = env.scripts().find((x) => x.src === "/recorder.js");
    if (real) env.run(RECORDER_JS, "recorder.js");
    else win.MTRecorder = { deviceKind: (ua) => (/iPad/.test(ua) ? "iPad" : /iPhone/.test(ua) ? "iPhone" : "瀏覽器"),
      captureError: (e) => "收音錯誤：" + (e && e.name),
      create: (o) => (env.rec = new FakeRec(o, env.recLog)) };
    if (s && s.onload) s.onload({});
    return env.rec;
  };
  // 公司版的第二個檔 pc-capture.js：假的（how 是要先設好的欄位）、真的（"real"）、或載入失敗（"fail"）
  env.loadPc = (how) => {
    const s = env.scripts().find((x) => x.src === "/pc-capture.js");
    if (how === "fail") { if (s && s.onerror) s.onerror({}); return null; }
    if (how === "real") env.run(PC_CAPTURE_JS, "pc-capture.js");
    else win.MTPcCapture = { create: (o) => (env.pc = new FakePc(o, env, how)) };
    if (s && s.onload) s.onload({});
    return env.pc;
  };
  env.loadRemote = () => { env.run(REMOTE_JS, "remote.js"); };
  env.text = (id) => env.$(id).textContent;
  return env;
}

// 連上（拿到通行碼、WebSocket 開了、收到完整畫面）
async function connected(env, snap) {
  await settle();
  const ws = env.ws();
  ws.open();
  ws.msg(Object.assign({ type: "snapshot", meeting_id: null, meta: {}, segments: [], items: [], hidden: [], translations: {}, questions: [],
    pins: [], project: null, searches: [], recaps: [], screens: [], screen_uses: [], marks: [], summary: null, after: null, view: false,
    status: null, error: "", summary_job: null, key: null,
    remote: { enabled: true, ok: true, checked_at: "2026-12-22T00:00:00+00:00", allow_pc_capture: false, allow_screen: false } }, snap || {}));
  await settle();
  return ws;
}
const ROOM_DEV = { room: "iPhone（手機收音）" };
function liveStatus(extra) {
  return Object.assign({ running: true, stopping: false, paused: false, asr_lag: 0.5, meeting_t: 65, segments: 0, items: 0, llm: "none",
    sends_data: false, cost_usd: 0, devices: ROOM_DEV, ask: false }, extra || {});
}
async function remoteWithRec(opts) {
  const env = boot(Object.assign({ remote: true }, opts || {}));
  const rec = env.loadRecorder();
  env.loadRemote();
  await settle();
  return { env, rec };
}

// ================================================================ 電腦面板
test("電腦面板：不載入任何檔案、不拿遠端通行碼、WebSocket 照舊 ws://，版面不多東西", async () => {
  const env = boot({ hash: "#token=t0ken" });
  await settle();
  assert.equal(env.scripts().length, 0);                                   // <head> 裡沒有多出任何 <script>
  const urls = env.fetches.map((f) => f.url).sort();
  assert.deepEqual(urls, ["/api/devices", "/api/glossaries", "/api/key", "/api/meetings", "/api/unfinished"]);
  assert.ok(env.fetches.every((f) => f.headers["X-Token"] === "t0ken" && !f.headers["X-Remote"]));
  assert.equal(env.sockets.length, 1);
  assert.equal(env.ws().url, "ws://127.0.0.1:8765/ws");
  env.ws().open();
  assert.deepEqual(env.ws().sent, ["t0ken"]);
  assert.ok(!env.doc.body.classList.contains("remote"));
  for (const id of ["src-room", "link-err", "rec-bar", "tabbar", "analysis-note"]) assert.equal(env.$(id), null, id);
  assert.equal(env.win.MTPanel, undefined);
  assert.equal(env.$("analysis").value, "claude");                         // 電腦的預設值不變
  assert.equal(env.win.listeners.filter((l) => l.type === "popstate" || l.type === "beforeunload").length, 0);
  // 電腦收音的會議：暫停的說明和 HTML 寫的一字不差；收到 room_cmd 也不會出錯
  const original = env.$("pause").getAttribute("title");
  env.ws().msg({ type: "snapshot", meeting_id: 3, segments: [], items: [], status: liveStatus({ devices: { sys: "喇叭", mic: "麥克風" } }),
    remote: { enabled: false } });
  env.ws().msg({ type: "room_cmd", meeting_id: 3, cmd: { id: "c1", kind: "pause" } });
  env.ws().msg({ type: "remote", remote: { enabled: false } });
  await settle();
  assert.equal(env.$("pause").title, original);
  assert.match(original, /麥克風和系統音訊/);
  assert.doesNotMatch(env.text("status"), /手機/);
  await env.timers.advance(60000);
  assert.equal(env.sockets.length, 1);                                     // 電腦面板沒有 12 秒的看門狗
  assert.equal(env.scripts().length, 0);
});

test("電腦面板：手機收音的會議顯示 status.remote（連線、還沒送到的秒數、中斷、等手機、寫入出錯），暫停的說明改寫", async () => {
  const env = boot({ hash: "#token=t0ken" });
  await settle();
  env.ws().open();
  const remote = { state: "live", label: "iPhone", link: "slow", last_rx_ago: 5.2, behind_sec: 12, phone_unsent_sec: 75, phone_state: "paused",
    device: "iPhone 麥克風", level_db: -30, wake_lock: false, idb_ok: false, gaps: 2, gap_sec: 14.4, zero_filled_sec: 0.5, dup_records: 1,
    uploaded_mb: 3.2, pending_cmd: { id: "c1", kind: "resume", state: "sent", text: "等手機按繼續收音", age: 2 }, acks_frozen: true, capture: {} };
  env.ws().msg({ type: "snapshot", meeting_id: 4, segments: [], items: [], status: liveStatus({ remote, paused: true, paused_at: 60 }),
    remote: { enabled: false } });
  await settle();
  const chips = env.$("status").children.map((c) => [c.textContent, c.className]);
  const find = (label) => chips.find(([t]) => t.startsWith(label + " "));
  assert.deepEqual(find("手機連線"), ["手機連線 慢，5 秒沒收到", "chip warn"]);
  assert.deepEqual(find("手機還沒送到"), ["手機還沒送到 1 分鐘", "chip warn"]);
  assert.deepEqual(find("聲音落後"), ["聲音落後 12 秒", "chip warn"]);
  assert.deepEqual(find("收音中斷"), ["收音中斷 2 次，共 14 秒", "chip warn"]);
  assert.ok(chips.some(([t]) => t === "手機 等手機按繼續收音"));
  assert.ok(chips.some(([t]) => t === "手機 已暫停"));
  assert.ok(chips.some(([t]) => t.startsWith("手機螢幕 可能會自動鎖定")));
  assert.ok(chips.some(([t, c]) => t.startsWith("手機暫存 失效") && c === "chip bad"));
  assert.ok(chips.some(([t, c]) => t.startsWith("電腦存錄音 出錯了") && c === "chip bad"));   // 確認凍結：紅字
  assert.doesNotMatch(env.$("pause").title, /麥克風和系統音訊/);
  assert.match(env.$("pause").title, /手機/);
  assert.equal(env.$("pause").textContent, "繼續");
  // 連線中斷、還沒送到超過 5 分鐘：紅字
  env.ws().msg({ type: "status", status: liveStatus({ remote: Object.assign({}, remote, { link: "lost", last_rx_ago: 95, phone_unsent_sec: 320, acks_frozen: false }) }) });
  await settle();
  const t2 = env.$("status").children.map((c) => [c.textContent, c.className]);
  assert.ok(t2.some(([t, c]) => t === "手機連線 中斷，2 分鐘沒收到" && c === "chip bad"));
  assert.ok(t2.some(([t, c]) => t === "手機還沒送到 5 分鐘" && c === "chip bad"));
  assert.ok(!t2.some(([t]) => t.startsWith("電腦存錄音")));
});

test("電腦面板：沒有正常結束的會議寫出 reason（手機補傳），Tailscale 對不上時照實寫", async () => {
  const reason = "手機上還有錄音補傳進來，請按「補做辨識」";
  const env = boot({ hash: "#token=t0ken", routes: { "GET /api/unfinished": () => ({ status: 200, body: [
    { id: 3, title: "課", started_at: "", ended: true, segments: 4, todo_chunks: 1, todo_sec: 30, audio_mb: 1, reason }] }) } });
  await settle();
  assert.match(env.text("unfinished"), /手機上還有錄音補傳進來/);
  assert.ok(env.$("unfinished").querySelector(".why"));
  env.ws().open();
  env.ws().msg({ type: "snapshot", meeting_id: null, segments: [], items: [], status: null,
    remote: { enabled: true, ok: false, reasons: ["名稱和設定檔不同"], checked_at: "2026-12-22T00:00:00+00:00" } });
  await settle();
  const c = env.$("status").children.find((x) => x.textContent.startsWith("手機、平板"));
  assert.ok(c && c.className === "chip bad" && c.title === "名稱和設定檔不同");
  env.ws().msg({ type: "remote", remote: { enabled: true, ok: true, reasons: [], checked_at: "2026-12-22T00:01:00+00:00" } });
  await settle();
  assert.ok(!env.$("status").children.some((x) => x.textContent.startsWith("手機、平板")));
});

// ================================================================ 遠端：通行碼、WebSocket
test("遠端：通行碼用 X-Remote 拿、只放記憶體，之後每個請求帶 X-Token；wss:// 第一則是通行碼；先載入 recorder.js 再載入 remote.js", async () => {
  const env = boot({ remote: true });
  assert.ok(env.doc.body.classList.contains("remote"));
  assert.deepEqual(env.scripts().map((s) => [s.src, s.async]), [["/recorder.js", false], ["/remote.js", false]]);
  await settle();
  const tok = env.calls("/api/remote/token");
  assert.equal(tok.length, 1);
  assert.equal(tok[0].headers["X-Remote"], "1");
  assert.equal(env.ws().url, `wss://${HOST}/ws`);
  assert.ok(!env.ws().url.includes("rt-"));
  env.ws().open();
  assert.deepEqual(env.ws().sent, ["rt-1"]);
  assert.equal(env.calls("/api/meetings").length, 0);                      // 還沒連上：先不讀
  env.ws().msg({ type: "snapshot", meeting_id: null, segments: [], items: [], status: null, remote: { enabled: true, ok: true } });
  await settle();
  for (const p of ["/api/meetings", "/api/unfinished", "/api/key", "/api/glossaries"]) {
    const c = env.calls(p);
    assert.equal(c.length, 1, p);
    assert.equal(c[0].headers["X-Token"], "rt-1", p);
  }
  assert.equal(env.calls("/api/devices").length, 0);                       // 電腦的收音沒開放：不偵測
  for (const s of [env.win.localStorage, env.win.sessionStorage]) for (const v of s._m.values()) assert.ok(!v.includes("rt-1"));
  assert.ok(!env.text("status").includes("rt-1"));
  assert.equal(env.$("status").firstElementChild.textContent, "連線 正常");
});

test("遠端：經過本機的測試代理（http）時用 ws://", async () => {
  const env = boot({ remote: true, url: "http://127.0.0.1:5123/" });
  await settle();
  assert.equal(env.ws().url, "ws://127.0.0.1:5123/ws");
});

test("遠端：API 回 401（電腦重新啟動過）就重拿通行碼再送一次", async () => {
  let n = 0;
  const env = boot({ remote: true, routes: { "GET /api/meetings": (req) => (++n === 1 ? { status: 401, body: { detail: "通行碼不對" } } : { status: 200, body: [] }) } });
  await connected(env);
  await settle();
  const c = env.calls("/api/meetings");
  assert.equal(c.length, 2);
  assert.deepEqual(c.map((x) => x.headers["X-Token"]), ["rt-1", "rt-2"]);
  assert.equal(env.calls("/api/remote/token").length, 2);
  assert.equal(env.$("error").style.display || "none", "none");
});

test("遠端 WebSocket：4401 重拿通行碼再連；4408 馬上重連", async () => {
  const env = boot({ remote: true });
  const ws = await connected(env);
  ws.shut(4401);
  await settle();
  assert.equal(env.calls("/api/remote/token").length, 2);
  assert.equal(env.sockets.length, 2);
  env.ws().open();
  assert.deepEqual(env.ws().sent, ["rt-2"]);
  env.ws().msg({ type: "ping" });
  env.ws().shut(4408);                                                     // 推送積太多被斷開
  await settle();
  assert.equal(env.sockets.length, 3);
  assert.equal(env.calls("/api/remote/token").length, 2);                  // 通行碼沒問題：不重拿
});

test("遠端 WebSocket：4403 寫出沒有權限，重新整理之前不再連", async () => {
  const env = boot({ remote: true });
  const ws = await connected(env);
  ws.shut(4403);
  await settle();
  assert.equal(env.text("link-err"), "這台裝置沒有權限，請確認 Tailscale 登入的是你自己的帳號");
  assert.equal(env.$("link-err").style.display, "block");
  await env.timers.advance(10 * 60000);
  assert.equal(env.sockets.length, 1);
  assert.match(env.$("status").firstElementChild.textContent, /沒有權限/);
});

test("遠端：拿通行碼就被擋（403，帳號不對）一樣停；503（Tailscale 有問題）30 秒再試", async () => {
  const env = boot({ remote: true, routes: { "GET /api/remote/token": () => ({ status: 403, body: { detail: "不允許的帳號" } }) } });
  await settle();
  assert.equal(env.sockets.length, 0);
  assert.match(env.text("link-err"), /沒有權限/);
  await env.timers.advance(120000);
  assert.equal(env.calls("/api/remote/token").length, 1);
  let down = true;
  const e2 = boot({ remote: true, routes: { "GET /api/remote/token": () => (down ? { status: 503, body: { detail: "手機／平板暫時不能連" } } : { status: 200, body: { token: "ok" } }) } });
  await settle();
  assert.match(e2.text("link-err"), /Tailscale 設定有問題/);
  await e2.timers.advance(29000);
  assert.equal(e2.calls("/api/remote/token").length, 1);
  down = false;
  await e2.timers.advance(1500);
  assert.equal(e2.calls("/api/remote/token").length, 2);
  assert.equal(e2.sockets.length, 1);
});

test("遠端 WebSocket：4503 寫出 Tailscale 設定有問題，30 秒後才重連", async () => {
  const env = boot({ remote: true });
  const ws = await connected(env);
  ws.shut(4503);
  await settle();
  assert.match(env.text("link-err"), /電腦的 Tailscale 設定有問題/);
  await env.timers.advance(29000);
  assert.equal(env.sockets.length, 1);
  await env.timers.advance(1500);
  assert.equal(env.sockets.length, 2);
  env.ws().open();
  env.ws().msg({ type: "snapshot", meeting_id: null, segments: [], items: [], status: null, remote: { enabled: true, ok: true } });
  await settle();
  assert.equal(env.$("link-err").style.display, "none");                   // 連上了：提示拿掉
});

test("遠端 WebSocket：12 秒沒收到任何訊息（ping 也算）就自己重連，不等 onclose", async () => {
  const env = boot({ remote: true });
  const ws = await connected(env);
  await env.timers.advance(6000);
  ws.msg({ type: "ping" });
  await env.timers.advance(11000);
  assert.equal(env.sockets.length, 1);                                     // ping 有到：不重連
  await env.timers.advance(1500);
  assert.equal(env.sockets.length, 2);
  assert.ok(ws.closed);
  assert.equal(ws.onmessage, null);                                        // 舊的那條之後再收到什麼都不算
  env.ws().open();
  assert.deepEqual(env.ws().sent, ["rt-1"]);
  // 回到前景時已經很久沒消息：馬上重連
  env.ws().msg({ type: "ping" });
  env.doc.visibilityState = "hidden";
  env.doc.dispatchEvent({ type: "visibilitychange" });
  env.timers.t += 20000;                                                   // 在背景時計時器沒有跑
  env.doc.visibilityState = "visible";
  env.doc.dispatchEvent({ type: "visibilitychange" });
  await settle();
  assert.equal(env.sockets.length, 3);
});

// ================================================================ 遠端：開會前的設定
test("遠端：分析第一次預設 Claude 並寫出資料去向；改了就記在這台裝置", async () => {
  const env = boot({ remote: true });
  assert.equal(env.$("analysis").value, "claude");
  assert.match(env.text("analysis-note"), /Anthropic/);
  assert.match(env.text("analysis-note"), /錄音不會送出/);
  env.$("analysis").value = "none";
  env.$("analysis").dispatchEvent({ type: "change", bubbles: true });
  assert.equal(env.win.localStorage.getItem("analysis"), "none");
  assert.match(env.text("analysis-note"), /只送到你自己的電腦/);
  const again = boot({ remote: true, storage: { analysis: "none" } });
  assert.equal(again.$("analysis").value, "none");
  assert.match(again.text("analysis-note"), /只送到你自己的電腦/);
});

test("遠端：電腦的麥克風、系統音訊、畫面擷取只有 remote.json 允許才出現", async () => {
  const env = boot({ remote: true });
  assert.ok(env.$("src-room").checked);
  assert.equal(env.$("src-room").parentElement.textContent.trim(), "現場（手機收音）");
  for (const id of ["src-sys", "src-mic"]) { assert.equal(env.$(id).parentElement.style.display, "none"); assert.equal(env.$(id).checked, false); }
  assert.equal(env.$("screen-btn").style.display, "none");
  assert.equal(env.$("screen-send-l").style.display, "none");
  const ws = await connected(env);
  assert.equal(env.calls("/api/devices").length, 0);
  ws.msg({ type: "remote", remote: { enabled: true, ok: true, allow_pc_capture: true, allow_screen: true } });
  await settle();
  for (const id of ["src-sys", "src-mic"]) assert.equal(env.$(id).parentElement.style.display, "");
  assert.equal(env.$("screen-btn").style.display, "");
  assert.equal(env.calls("/api/devices").length, 1);
  // 手機收音只能單獨選
  env.$("src-mic").click();
  assert.equal(env.$("src-room").checked, false);
  assert.equal(env.$("room-raw-l").style.display, "none");
  assert.equal(env.$("room-ext-l").style.display, "none");                  // 外接麥克風也只有手機收音才出現
  for (const id of ["room-raw-l", "room-ext-l"]) assert.ok(env.$(id).classList.contains("pre"), id);   // 開會中藏起來（改了也不影響這一場）
  assert.equal(env.$("room-ext-l").parentElement, env.$("room-raw-l").parentElement);
  env.$("src-room").click();
  assert.equal(env.$("src-mic").checked, false);
  assert.equal(env.$("room-raw-l").style.display, "");
  assert.equal(env.$("room-ext-l").style.display, "");
});

test("遠端：外接麥克風預設不勾；勾了就交給收音程式（extMic），並記在這台裝置", async () => {
  const { env } = await remoteWithRec();
  await connected(env);
  assert.equal(env.$("room-ext").checked, false);
  env.$("room-ext").click();
  assert.equal(env.win.localStorage.getItem("room-ext"), "1");
  env.recLog.length = 0;
  const ev = env.$("live").click();
  assert.equal(env.recLog[0][0], "startMeeting");
  assert.equal(plain(env.recLog[0][1]).extMic, true);
  assert.equal(plain(env.recLog[0][1]).agc, true);                          // 原音沒勾：照常用手機的降噪
  await Promise.all(ev.results);
  const again = await remoteWithRec({ storage: { "room-ext": "1" } });
  assert.equal(again.env.$("room-ext").checked, true);
});

test("收音列：勾了外接麥克風時寫出現在用哪一支；沒用到外接的就提醒；暫停、中斷時只叫你按「繼續收音」；沒勾時不多寫", async () => {
  const { env, rec } = await remoteWithRec();
  await connected(env);
  const bar = () => env.text("rec-bar");
  rec.set({ state: "recording", device: "DJI MIC RX", ext_mic: true, ext_in_use: true });
  assert.ok(bar().includes("收音：DJI MIC RX"));
  assert.ok(!bar().includes("外接麥克風"));
  rec.set({ device: "AirPods Pro（偵測到 DJI MIC RX）" });                // 用著藍牙耳機時接上更好的
  assert.ok(bar().includes("收音：AirPods Pro。偵測到 DJI MIC RX：要改用它，按「暫停」再按「繼續收音」"));
  rec.set({ device: "iPhone 麥克風", ext_in_use: false });
  assert.ok(bar().includes("沒有用到外接麥克風，正在用手機內建的（iPhone 麥克風）。接好之後按「暫停」再按「繼續收音」就會換過去"));
  rec.set({ device: "iPhone 麥克風（偵測到 DJI MIC RX）" });
  assert.ok(bar().includes("偵測到 DJI MIC RX，但現在用的是手機內建的（iPhone 麥克風）：按「暫停」再按「繼續收音」就會換過去"));
  for (const state of ["paused", "interrupted", "needs_tap"]) {          // 麥克風沒在用、「暫停」可能看不到
    rec.set({ state, device: "iPhone 麥克風", ext_in_use: false });
    assert.ok(bar().includes("剛才用的是手機內建的麥克風（iPhone 麥克風）：外接麥克風接好之後，按「繼續收音」就會改用外接的"), state);
    assert.ok(!bar().includes("「暫停」"), state);
    rec.set({ device: "DJI MIC RX", ext_in_use: true });
    assert.ok(!bar().includes("DJI MIC RX"), state + "：用著外接的就不多寫");
  }
  rec.set({ state: "recording", device: "", ext_in_use: false });           // 麥克風還沒開好
  for (const t of ["正在用手機內建的", "沒有用到外接麥克風", "收音："]) assert.ok(!bar().includes(t), t);
  rec.set({ device: "iPhone 麥克風（偵測到 DJI MIC RX）", mic_ready: false });   // 剛按「繼續收音」、新的麥克風還在開
  for (const t of ["正在用手機內建的", "偵測到", "收音："]) assert.ok(!bar().includes(t), t);
  assert.ok(bar().includes("正在打開麥克風…"));
  rec.set({ mic_ready: true, device: "麥克風（內建）（偵測到 USB 麥克風（立體聲））" });   // 名稱裡本來就有全形括號
  assert.ok(bar().includes("偵測到 USB 麥克風（立體聲），但現在用的是手機內建的（麥克風（內建））"));
  rec.set({ device: "Mic（L）", ext_in_use: true });
  assert.ok(bar().includes("收音：Mic（L）"));
  assert.ok(!bar().includes("要改用它"));
  rec.set({ device: "iPhone 麥克風", ext_mic: false });
  assert.ok(!bar().includes("外接麥克風"));
  assert.ok(!bar().includes("收音：iPhone"));
  for (const state of ["idle", "starting", "ending", "ended"]) {
    rec.set({ state, ext_mic: true, ext_in_use: false, device: "iPhone 麥克風" });
    assert.ok(!bar().includes("外接麥克風"), state);
  }
});

test("遠端：開始會議在按下的當下同步呼叫 startMeeting（中間沒有 await），面板自己不送 /api/live/start", async () => {
  const { env, rec } = await remoteWithRec();
  await connected(env);
  env.$("title").value = "週會";
  env.$("room-raw").click();                                               // 原音：關掉手機的降噪
  env.recLog.length = 0;
  const ev = env.$("live").click();
  assert.deepEqual(env.recLog.map((x) => x[0]), ["startMeeting"]);       // click() 回來之前就叫了
  const p = plain(env.recLog[0][1]);
  assert.deepEqual(Object.assign({}, p, { glossary: null }), { title: "週會", language: "zh", glossary: null, analysis: "claude", pins: [],
    project: null, screen_send: false, terms: [], agc: false, extMic: false });  // 手機第一次預設 Claude，和電腦一樣；外接麥克風預設不勾
  assert.equal(env.$("live").disabled, true);
  await Promise.all(ev.results);
  await settle();
  assert.equal(env.calls("/api/live/start").length, 0);
  assert.equal(env.$("live").disabled, false);
  assert.equal(rec.opts.getToken.length >= 0, true);
  // getToken 就是遠端的通行碼
  assert.equal(await rec.opts.getToken(false), "rt-1");
  assert.equal(await rec.opts.getToken(true), "rt-2");
});

test("遠端：開始失敗時收音列已經寫了原因就不重複；收音程式沒載入時照實寫", async () => {
  const { env, rec } = await remoteWithRec();
  await connected(env);
  rec.startP = Promise.reject(new Error("開始會議失敗：409"));
  rec.startP.catch(() => {});
  const orig = rec.startMeeting.bind(rec);
  rec.startMeeting = (p) => { const r = orig(p); rec.set({ state: "idle", error: "開始會議失敗：409" }); return r; };
  await Promise.all(env.$("live").click().results);
  assert.equal(env.text("error"), "");
  assert.ok(env.text("rec-bar").includes("開始會議失敗：409"));
  const bare = boot({ remote: true });                                     // recorder.js 載入失敗
  await connected(bare);
  await Promise.all(bare.$("live").click().results);
  assert.match(bare.text("error"), /手機收音的程式還沒載入/);
});

// ================================================================ 遠端：收音
test("收音列：繼續收音在按下的當下同步呼叫 tapResume；暫停、★（含備註）、結束都交給收音程式", async () => {
  const { env, rec } = await remoteWithRec();
  await connected(env);
  const bar = env.$("rec-bar");
  assert.equal(bar.hidden, true);                                          // 閒置：不佔位置
  rec.set({ state: "recording", meeting_id: 7, level_db: -30 });
  assert.equal(bar.hidden, false);
  const btn = (cls) => bar.querySelector("." + cls);
  assert.equal(btn("rb-resume").hidden, true);
  assert.equal(bar.querySelector(".rb-meter i").style.width, "50%");
  btn("rb-pause").click();
  assert.deepEqual(env.recLog.at(-1), ["pause"]);
  await settle();
  assert.equal(btn("rb-pause").hidden, true);
  assert.equal(btn("rb-resume").hidden, false);
  env.recLog.length = 0;
  btn("rb-resume").click();
  assert.deepEqual(env.recLog, [["tapResume"]]);                          // 同步：click() 回來之前就叫了
  btn("rb-note-btn").click();
  bar.querySelector(".rb-note input").value = "這段要確認";
  btn("rb-mark").click();
  assert.deepEqual(env.recLog.at(-1), ["mark", "這段要確認"]);
  assert.match(env.text("notice"), /已標記 ★/);
  env.answer = false;
  btn("rb-end").click();
  assert.equal(env.confirms.length, 1);
  assert.ok(!env.recLog.some((x) => x[0] === "end"));                     // 按了取消
  env.answer = true;
  btn("rb-end").click();
  assert.deepEqual(env.recLog.at(-1), ["end"]);
  assert.equal(env.calls("/api/live").length + env.calls("/api/stop").length + env.calls("/api/mark").length, 0);
});

test("收音停了（needs_tap）：一個不會錯過的大按鈕，按下的當下就繼續收音", async () => {
  const { env, rec } = await remoteWithRec();
  const cover = env.$("tap-cover");
  assert.equal(cover.hidden, true);
  rec.set({ state: "needs_tap", meeting_id: 7, message: "上次的收音中斷了（頁面重新載入），請按「繼續收音」" });
  assert.equal(cover.hidden, false);
  assert.match(cover.textContent, /頁面重新載入/);
  assert.equal(env.text("rec-bar").includes("請按「繼續收音」"), true);
  env.recLog.length = 0;
  cover.querySelector(".go").click();
  assert.deepEqual(env.recLog, [["tapResume"]]);
  assert.equal(cover.hidden, true);
  assert.ok(!env.recLog.some((x) => x[0] === "startMeeting"));            // 重新整理過也不會自己開始錄
});

test("收音列的文字：錄音中、連線中斷、還沒送到的黃字紅字、手機暫存失效、螢幕常亮、結束中、另一個分頁", async () => {
  const { env, rec } = await remoteWithRec();
  const bar = env.$("rec-bar"), state = () => bar.querySelector(".rb-text").textContent;
  rec.set({ state: "recording", meeting_id: 7 });
  assert.equal(state(), "錄音中");
  assert.ok(bar.classList.contains("on"));
  rec.set({ link: "down", unsent_sec: 75, unsent_level: "yellow" });
  assert.equal(state(), "連線中斷，錄音先存在手機");
  assert.ok(bar.querySelector(".rb-banner.yellow").textContent.includes("約 1 分鐘的錄音沒送到電腦"));
  assert.ok(bar.querySelector(".rb-unsent.yellow"));
  rec.set({ unsent_sec: 400, unsent_level: "red", idb_warning: "手機暫存失效，還沒送出的 400 秒重新整理就會不見" });
  assert.ok(bar.querySelector(".rb-banner.red").textContent.includes("約 7 分鐘的錄音沒送到電腦"));
  assert.ok(bar.textContent.includes("手機暫存失效"));
  assert.ok(!bar.textContent.includes("自動鎖定"));
  rec.set({ wake_lock: false });
  assert.ok(bar.textContent.includes("螢幕可能會自動鎖定；請把 iPhone 的「自動鎖定」設成「永不」或保持亮著"));
  rec.set({ state: "paused", link: "ok", unsent_sec: 0, unsent_level: "ok", idb_warning: "", wake_lock: true });
  assert.equal(state(), "已暫停");
  rec.set({ state: "ending" });
  assert.equal(state(), "結束中，還在送剩下的錄音");
  assert.equal(bar.querySelector(".rb-pause").hidden && bar.querySelector(".rb-resume").hidden && bar.querySelector(".rb-end").hidden, true);
  rec.set({ state: "ended", message: "已結束，錄音都送到電腦了" });
  assert.equal(state(), "已結束");
  bar.querySelector(".rb-hide").click();
  assert.equal(bar.hidden, true);
  rec.set({ state: "other_tab", error: "這支手機已經在別的分頁收音，這個分頁只能看" });
  assert.equal(bar.hidden, false);
  assert.equal(state(), "這場正在另一個分頁錄音");
  assert.ok(bar.textContent.includes("這個分頁只能看"));
  assert.ok(env.doc.body.classList.contains("rec-other"));                // 開始會議的按鈕藏起來（唯讀）
  bar.querySelector(".rb-check").click();
  assert.deepEqual(env.recLog.at(-1), ["recheck"]);
  // 看得到的字不用 epoch、seq 這類程式用語
  for (const s of ["recording", "paused", "needs_tap", "ending", "other_tab"]) {
    rec.set({ state: s, error: "" });
    const all = bar.textContent + env.$("tap-cover").textContent + env.$("help-sheet").textContent;
    assert.doesNotMatch(all, /epoch|seq|IndexedDB|worklet|token|stream/i, s);
  }
});

test("會議時間：畫面上那一場是這支手機錄的才顯示，兩則狀態之間自己往前走", async () => {
  const { env, rec } = await remoteWithRec();
  const ws = await connected(env, { meeting_id: 7, status: liveStatus({ meeting_t: 65 }) });
  rec.set({ state: "recording", meeting_id: 7 });
  const time = () => env.$("rec-bar").querySelector(".rb-time").textContent;
  assert.equal(time(), "01:05");
  await env.timers.advance(3000);
  assert.equal(time(), "01:08");
  ws.msg({ type: "status", status: liveStatus({ meeting_t: 70 }) });
  await settle();
  assert.equal(time(), "01:10");
  rec.set({ meeting_id: 8 });
  assert.equal(time(), "");
});

test("電腦或平板按的暫停、繼續、停止（room_cmd）交給收音程式", async () => {
  const { env } = await remoteWithRec();
  const ws = await connected(env);
  const msg = { type: "room_cmd", meeting_id: 7, cmd: { id: "c9", kind: "stop" } };
  ws.msg(msg);
  await settle();
  assert.deepEqual(plain(env.recLog.filter((x) => x[0] === "handleCommand").map((x) => x[1])), [msg]);
});

test("畫面上那一場是這支手機錄的：面板的暫停、繼續、停止、★ 不經過電腦；別台錄的照舊送給電腦", async () => {
  const { env, rec } = await remoteWithRec();
  const ws = await connected(env, { meeting_id: 7, status: liveStatus() });
  rec.set({ state: "recording", meeting_id: 7 });
  assert.ok(env.doc.body.classList.contains("rec-own"));                  // 面板原本的暫停、★、停止藏起來，用收音列的
  assert.equal(env.$("pause").textContent, "暫停");
  env.$("pause").click();
  assert.deepEqual(env.recLog.at(-1), ["pause"]);
  await settle();
  assert.equal(env.$("pause").textContent, "繼續收音");                   // 照手機自己的狀態，不等電腦
  env.recLog.length = 0;
  env.$("pause").click();
  assert.deepEqual(env.recLog, [["tapResume"]]);                          // 同步
  env.$("mark-note").value = "重點";
  await Promise.all(env.$("mark-btn").click().results);
  assert.deepEqual(env.recLog.at(-1), ["mark", "重點"]);
  assert.equal(env.$("mark-note").value, "");
  await Promise.all(env.$("stop").click().results);
  assert.deepEqual(env.recLog.at(-1), ["end"]);
  assert.equal(env.calls("/api/live/pause").length + env.calls("/api/live/resume").length + env.calls("/api/stop").length
    + env.calls("/api/mark").length, 0);
  // 別台（或別場）錄的：照舊送給電腦（電腦轉給收音的那台）
  rec.set({ state: "recording", meeting_id: 8 });
  ws.msg({ type: "status", status: liveStatus() });
  await settle();
  assert.ok(!env.doc.body.classList.contains("rec-own"));
  await Promise.all(env.$("pause").click().results);
  const c = env.calls("/api/live/pause");
  assert.equal(c.length, 1);
  assert.deepEqual(c[0].body, { meeting_id: 7 });
});

// ================================================================ 遠端：返回鍵、離開
test("錄音中、還有錄音沒送到時攔下返回：先問，取消就留下；送完之後一按就離開", async () => {
  const { env, rec } = await remoteWithRec();
  assert.equal(env.pushed.length, 0);
  rec.set({ state: "recording", meeting_id: 7 });
  assert.equal(env.pushed.length, 1);
  rec.set({ level_db: -20 });
  assert.equal(env.pushed.length, 1);                                      // 只放一筆
  const before = { type: "beforeunload", cancelable: true };
  env.win.dispatchEvent(before);
  assert.equal(before.defaultPrevented, true);
  env.answer = false;
  env.win.dispatchEvent({ type: "popstate" });
  assert.equal(env.confirms.length, 1);
  assert.match(env.confirms[0], /離開這一頁會停止收音/);
  assert.equal(env.pushed.length, 2);                                      // 留下：再放回去
  assert.equal(env.backs, 0);
  env.answer = true;
  env.win.dispatchEvent({ type: "popstate" });
  assert.equal(env.backs, 1);                                              // 確定要離開
  rec.set({ state: "ended", unsent_sec: 0 });
  const leave = { type: "beforeunload", cancelable: true };
  env.win.dispatchEvent(leave);
  assert.equal(leave.defaultPrevented, false);
  // 結束之後只剩沒送完的錄音也要攔
  rec.set({ state: "idle", unsent_sec: 3 });
  assert.equal(env.pushed.length, 3);
  rec.set({ unsent_sec: 0 });
  env.win.dispatchEvent({ type: "popstate" });
  assert.equal(env.confirms.length, 2);                                    // 不用再問
  assert.equal(env.backs, 2);
});

// ================================================================ remote.js：版面、提問、分享
test("iPhone：底部四個分頁、提醒搬到收音列下面；會議開始換到逐字稿；iPad 不分頁", async () => {
  const { env } = await remoteWithRec({ width: 390 });
  const body = env.doc.body;
  assert.ok(body.classList.contains("phone"));
  assert.deepEqual(env.$("tabbar").children.map((b) => b.textContent), ["逐字稿", "重點", "問答", "更多"]);
  assert.ok(body.classList.contains("tab-more"));                          // 沒有會議：開始會議在「更多」
  for (const id of ["error", "paused", "warning", "notice", "link-err"]) assert.equal(env.$(id).parentElement.id, "alerts", id);
  assert.equal(body.firstElementChild.id, "rec-bar");
  const kids = body.children;
  assert.equal(kids[kids.indexOf(env.$("alerts")) - 1].id, "rec-bar");      // 緊接在收音列下面
  const ws = await connected(env);
  ws.msg({ type: "status", status: liveStatus() });
  await settle();
  assert.ok(body.classList.contains("tab-tr"));
  env.$("tabbar").children[1].click();
  assert.ok(body.classList.contains("tab-sum") && !body.classList.contains("tab-tr"));
  ws.msg({ type: "status", status: liveStatus({ meeting_t: 80 }) });
  await settle();
  assert.ok(body.classList.contains("tab-sum"));                           // 使用者自己換的：不被拉回去
  const style = env.doc.head.children.find((e) => e.localName === "style" && e.textContent.includes("#rec-bar"));
  assert.ok(style && style.textContent.includes("overscroll-behavior: none") && style.textContent.includes("font-size: 16px"));
  assert.match(env.doc.querySelector('meta[name="viewport"]').getAttribute("content"), /viewport-fit=cover/);
  const pad = await remoteWithRec({ width: 1024, ua: "Mozilla/5.0 (iPad; CPU OS 17_2 like Mac OS X)" });
  assert.ok(!pad.env.doc.body.classList.contains("phone"));
  pad.rec.set({ state: "recording", wake_lock: false });
  assert.ok(pad.env.text("rec-bar").includes("請把 iPad 的「自動鎖定」"));
});

test("提問：注音選字時按的 Enter 不算送出，選完字再按 Enter 才送", async () => {
  const { env } = await remoteWithRec();
  await connected(env, { meeting_id: 7, status: liveStatus({ ask: true }) });
  const ask = env.$("ask"), form = env.$("askrow");
  ask.value = "他剛剛說的 sandbox 是什麼";
  ask.dispatchEvent({ type: "keydown", key: "Enter", keyCode: 229, isComposing: true, bubbles: true });
  const e1 = { type: "submit", bubbles: true, cancelable: true };
  form.dispatchEvent(e1);
  await Promise.all(e1.results); await settle();
  assert.equal(env.calls("/api/ask").length, 0);
  assert.equal(e1.defaultPrevented, true);
  await env.timers.advance(0);
  ask.dispatchEvent({ type: "keydown", key: "Enter", keyCode: 13, isComposing: false, bubbles: true });
  const e2 = { type: "submit", bubbles: true, cancelable: true };
  form.dispatchEvent(e2);
  await Promise.all(e2.results); await settle();
  const c = env.calls("/api/ask");
  assert.equal(c.length, 1);
  assert.deepEqual(c[0].body, { text: "他剛剛說的 sandbox 是什麼", meeting_id: 7 });
});

test("分享紀錄：有分享選單就用（檔案帶 .md）；太久被拒絕時，第二次按直接叫出分享；不支援就照原本的下載", async () => {
  const shared = [];
  let refuse = false;
  const navigator = {
    canShare: (d) => !!(d && d.files && d.files.length),
    share: async (d) => { if (refuse) { refuse = false; const e = new Error("no"); e.name = "NotAllowedError"; throw e; } shared.push(d); },
  };
  const routes = { "GET /api/meetings/5/export": () => ({ status: 200, body: { name: "2026-12-22 週會.md", text: "# 週會" } }) };
  const { env } = await remoteWithRec({ navigator, routes });
  await connected(env, { meeting_id: 5, after: { meeting_id: 5, title: "週會" }, status: liveStatus({ running: false }) });
  const btn = env.$("exp-btn");
  assert.equal(btn.textContent, "分享紀錄（.md）");
  await Promise.all(btn.click().results); await settle();
  assert.equal(shared.length, 1);
  assert.equal(shared[0].files[0].name, "2026-12-22 週會.md");
  assert.equal(await shared[0].files[0].text(), "# 週會");
  refuse = true;
  await Promise.all(btn.click().results); await settle();
  assert.equal(shared.length, 1);
  assert.equal(btn.textContent, "再按一次分享");
  const n = env.calls("/api/meetings/5/export").length;
  await Promise.all(btn.click().results); await settle();
  assert.equal(shared.length, 2);
  assert.equal(env.calls("/api/meetings/5/export").length, n);             // 第二次按不再下載，直接分享
  // 不支援分享：照原本的 <a download>
  const plain = await remoteWithRec({ routes });
  await connected(plain.env, { meeting_id: 5, after: { meeting_id: 5, title: "週會" }, status: liveStatus({ running: false }) });
  assert.equal(plain.env.$("exp-btn").textContent, "下載紀錄（.md）");
  await Promise.all(plain.env.$("exp-btn").click().results); await settle();
  assert.match(plain.env.text("notice"), /已下載/);
});

test("狀態列只寫在 title 裡的說明：手機上點一下就顯示", async () => {
  const { env } = await remoteWithRec();
  await connected(env, { meeting_id: 7, status: liveStatus({ remote: { link: "ok", last_rx_ago: 1, label: "iPhone", uploaded_mb: 1 } }) });
  const c = env.$("status").children.find((x) => x.textContent.startsWith("手機連線"));
  c.click();
  assert.equal(env.$("mt-tip").hidden, false);
  assert.match(env.text("mt-tip"), /斷線時手機照樣錄/);
  await env.timers.advance(6500);
  assert.equal(env.$("mt-tip").hidden, true);
  env.$("rec-bar").querySelector(".rb-help").click();
  assert.equal(env.$("help-sheet").hidden, false);
  assert.match(env.text("help-sheet"), /自動鎖定/);
});

test("真的 recorder.js：在面板裡建立、接回（沒有先前的錄音），閒置時收音列不出現", async () => {
  const env = boot({ remote: true });
  env.loadRecorder(true);
  env.loadRemote();
  await settle();
  assert.equal(typeof env.win.MTRecorder.create, "function");
  const st = env.run("recState");
  assert.equal(st.state, "idle");
  assert.equal(env.$("rec-bar").hidden, true);
  assert.equal(env.$("tap-cover").hidden, true);
});

// ================================================================ 迴歸測試
test("收音停了、按了繼續收音卻開不了（麥克風被拒、通話中）：原因寫在大按鈕上面；也可以先暫停", async () => {
  const { env, rec } = await remoteWithRec();
  const cover = env.$("tap-cover");
  const msg = cover.querySelector("p.n");
  rec.set({ state: "needs_tap", meeting_id: 7, message: "收音停了，請按「繼續收音」" });
  assert.equal(msg.textContent, "", "和標題一樣的話不重複");
  assert.match(cover.textContent, /接電話、切到別的 App/);
  rec.set({ error: "Safari 沒有允許這個網頁用麥克風。請按網址列的「大小」(aA) → 網站設定 → 麥克風 → 允許" });
  assert.match(msg.textContent, /Safari 沒有允許這個網頁用麥克風/);
  assert.ok(msg.classList.contains("bad"));
  assert.match(cover.textContent, /先照下面紅字的說明處理/);
  assert.doesNotMatch(cover.textContent, /按下面的按鈕就會接著錄/);
  rec.set({ error: "", message: "電腦或平板按了「繼續」：請在這支手機上按「繼續收音」才會接著錄" });
  assert.match(msg.textContent, /電腦或平板按了「繼續」/);
  assert.ok(!msg.classList.contains("bad"));
  env.recLog.length = 0;
  const later = cover.querySelector(".later");
  assert.equal(later.textContent, "先暫停（稍後再錄）");
  later.click();
  assert.deepEqual(env.recLog, [["pause"]]);
  await settle();
  assert.equal(cover.hidden, true);
});

test("閒置、但先前的會議還在補送：收音列看得到還有幾秒沒送到、連線狀態，不能收起；送完才收", async () => {
  const { env, rec } = await remoteWithRec();
  const bar = env.$("rec-bar");
  rec.set({ state: "idle", unsent_sec: 420, unsent_level: "red", link: "down" });
  assert.equal(bar.hidden, false);
  assert.equal(bar.querySelector(".rb-text").textContent, "補送先前的錄音");
  assert.match(bar.textContent, /先前的會議還有約 7 分鐘的錄音正在補送到電腦/);
  assert.match(bar.querySelector(".rb-link").textContent, /連線中斷/);
  assert.match(bar.querySelector(".rb-unsent").textContent, /還沒送到電腦 約 7 分鐘/);
  assert.equal(bar.querySelector(".rb-hide").hidden, true);
  rec.set({ unsent_sec: 0, unsent_level: "ok", link: "ok" });
  assert.equal(bar.hidden, true);
});

test("電腦的會議程式重新啟動過：收音列說清楚（照錄、照送、怎麼恢復即時逐字稿）；沒送到的錄音提醒 Safari 可能自動刪掉", async () => {
  const { env, rec } = await remoteWithRec();
  const bar = env.$("rec-bar");
  rec.set({ state: "recording", meeting_id: 7 });
  assert.equal(bar.querySelector(".rb-restarted"), null);
  rec.set({ pc_restarted: true });
  const b = bar.querySelector(".rb-banner.yellow.rb-restarted");
  assert.ok(b, "要有黃色的說明");
  assert.match(b.textContent, /電腦的會議程式重新啟動過/);
  assert.match(b.textContent, /照樣在錄/);
  assert.match(b.textContent, /按「結束」，再開始新的一場/);
  assert.equal(bar.querySelector(".rb-text").textContent, "錄音中");   // 還在錄，不是結束
  assert.equal(bar.querySelector(".rb-end").hidden, false);
  rec.set({ pc_restarted: false });
  assert.equal(bar.querySelector(".rb-restarted"), null);
  // 紅字（很多沒送到）和閒置時的補送：多一句 Safari 可能自動刪掉存的資料
  rec.set({ link: "down", unsent_sec: 400, unsent_level: "red" });
  assert.match(bar.querySelector(".rb-banner.red").textContent, /好幾天不打開這一頁的話，Safari 可能會自動刪掉/);
  rec.set({ state: "idle", meeting_id: null, unsent_sec: 420, unsent_level: "red" });
  assert.match(bar.textContent, /先前的會議還有約 7 分鐘的錄音正在補送到電腦.*Safari 可能會自動刪掉/);
  const help = env.$("help-sheet").textContent;
  assert.match(help, /電腦的會議程式重新啟動過/);
  assert.doesNotMatch(bar.textContent + help, /epoch|seq|IndexedDB|worklet|token|stream/i);
});

test("電腦不收的先前錄音：寫出來、問過才刪", async () => {
  const { env, rec } = await remoteWithRec();
  const bar = env.$("rec-bar");
  rec.set({ state: "idle", refused_sec: 12, refused_detail: "這場會議已經刪除" });
  assert.equal(bar.hidden, false);
  assert.match(bar.textContent, /電腦不收先前的錄音（這場會議已經刪除）：還有 12 秒留在這支手機上/);
  const del = bar.querySelector(".rb-discard");
  env.answer = false;
  del.click();
  assert.match(env.confirms.at(-1), /刪了就找不回來/);
  assert.ok(!env.recLog.some((x) => x[0] === "discardRefused"));
  env.answer = true;
  bar.querySelector(".rb-discard").click();
  assert.deepEqual(env.recLog.at(-1), ["discardRefused"]);
  assert.equal(bar.hidden, true);
});

test("iPhone 橫放（高度 500 px 以下）也用分頁版面，iPad 橫放不會", async () => {
  const land = await remoteWithRec({ width: 844, height: 390 });
  assert.ok(land.env.doc.body.classList.contains("phone"));
  const pad = await remoteWithRec({ width: 1024, height: 768, ua: "Mozilla/5.0 (iPad; CPU OS 17_2 like Mac OS X)" });
  assert.ok(!pad.env.doc.body.classList.contains("phone"));
});

test("遠端重連收到同一場的完整畫面：往上看到一半的逐字稿不被捲回最下面；換場才回到最下面", async () => {
  const { env } = await remoteWithRec();
  const segs = [{ seg_id: 1, source: "room", t_start: 1, t_end: 2, text: "第一句", kind: "speech" }];
  await connected(env, { meeting_id: 7, status: liveStatus(), segments: segs });
  const box = env.$("transcript");
  box.scrollHeight = 2000; box.clientHeight = 300; box.scrollTop = 100;   // 使用者往上捲了
  env.ws().shut(1006);                                                    // 斷線、重連
  await env.timers.advance(1500);
  await connected(env, { meeting_id: 7, status: liveStatus(), segments: segs });
  assert.equal(box.scrollTop, 100);
  box.scrollTop = 1700;                                                   // 本來就在最下面：照樣跟著
  env.ws().shut(1006);
  await env.timers.advance(1500);
  await connected(env, { meeting_id: 7, status: liveStatus(), segments: segs });
  assert.equal(box.scrollTop, 2000);
  box.scrollTop = 100;
  env.ws().shut(1006);
  await env.timers.advance(1500);
  await connected(env, { meeting_id: 8, status: liveStatus(), segments: segs });
  assert.equal(box.scrollTop, 2000, "換了一場：從最下面開始");
});

test("只能看的分頁（另一個分頁在錄）：不攔返回、不顯示另一個分頁還沒送到的秒數", async () => {
  const { env, rec } = await remoteWithRec();
  rec.set({ state: "other_tab", error: "這支手機已經在別的分頁收音，這個分頁只能看", unsent_sec: 5, unsent_level: "ok" });
  assert.equal(env.pushed.length, 0, "沒有多放一筆歷史紀錄");
  const ev = { type: "beforeunload", cancelable: true };
  env.win.dispatchEvent(ev);
  assert.equal(ev.defaultPrevented, false);
  const bar = env.$("rec-bar");
  assert.equal(bar.querySelector(".rb-unsent").textContent, "");
  rec.set({ unsent_sec: 75, unsent_level: "yellow" });
  assert.equal(bar.querySelector(".rb-banner"), null);
  assert.doesNotMatch(bar.textContent, /沒送到電腦/);
});

test("結束之後：收音列有「分享紀錄／會後摘要」，iPhone 上按了換到「更多」", async () => {
  const { env, rec } = await remoteWithRec({ width: 390 });
  const ws = await connected(env, { meeting_id: 7, status: liveStatus() });
  rec.set({ state: "recording", meeting_id: 7 });
  const btn = env.$("rec-bar").querySelector(".rb-after");
  assert.equal(btn.hidden, true);
  rec.set({ state: "ended", message: "已結束，錄音都送到電腦了" });
  ws.msg({ type: "status", status: liveStatus({ running: false }) });
  await settle();
  assert.equal(btn.hidden, false);
  env.$("tabbar").children[0].click();
  btn.click();
  assert.ok(env.doc.body.classList.contains("tab-more"));
});

test("這支手機錄的這場暫停中：暫停列照收音列上的按鈕寫（不提面板藏起來的「繼續」「停止」）；電腦面板照舊", async () => {
  const { env, rec } = await remoteWithRec();
  await connected(env, { meeting_id: 7, status: liveStatus({ paused: true, paused_at: 100 }) });
  rec.set({ state: "paused", meeting_id: 7 });
  env.ws().msg({ type: "status", status: liveStatus({ paused: true, paused_at: 100 }) });
  await settle();
  assert.equal(env.text("paused"), "已暫停（從 01:40 起）：這段時間不錄音。按上面的「繼續收音」接著錄，按「結束」結束這場會議。");
  const pc = boot({ hash: "#token=t0ken" });
  await settle();
  pc.ws().open();
  pc.ws().msg({ type: "snapshot", meeting_id: 7, meta: {}, segments: [], items: [], hidden: [], translations: {}, questions: [], pins: [],
    project: null, searches: [], recaps: [], screens: [], screen_uses: [], marks: [], summary: null, after: null, view: false,
    status: liveStatus({ paused: true, paused_at: 100 }), error: "", summary_job: null, key: null });
  await settle();
  assert.match(pc.text("paused"), /^手機已暫停收音（從 01:40 起）.*按「繼續」請手機接著收音/);
});

test("★ 的備註：Safari 選完注音的那一下 Enter（keyCode 229、isComposing 已經是 false）不算標記", async () => {
  const pc = boot({ hash: "#token=t0ken", routes: { "POST /api/mark": () => ({ status: 200, body: { ok: true, t: 12 } }) } });
  await settle();
  pc.ws().open();
  pc.ws().msg({ type: "snapshot", meeting_id: 7, meta: {}, segments: [], items: [], hidden: [], translations: {}, questions: [], pins: [],
    project: null, searches: [], recaps: [], screens: [], screen_uses: [], marks: [], summary: null, after: null, view: false,
    status: liveStatus({ devices: { sys: "喇叭" } }), error: "", summary_job: null, key: null });
  await settle();
  const note = pc.$("mark-note");
  note.value = "待確";
  note.dispatchEvent({ type: "keydown", key: "Enter", keyCode: 229, isComposing: false, bubbles: true, cancelable: true });
  await settle();
  assert.equal(pc.calls("/api/mark").length, 0);
  note.value = "待確認";
  note.dispatchEvent({ type: "keydown", key: "Enter", keyCode: 13, isComposing: false, bubbles: true, cancelable: true });
  await settle();
  assert.equal(pc.calls("/api/mark").length, 1);
});

test("手機版面的小地方：輸入框都是 16 px、選單不撐寬、iPad 開會表單有上限、觸控大小；說明寫低耗電模式和資料去向", async () => {
  const { env, rec } = await remoteWithRec();
  const css = env.doc.head.children.find((e) => e.localName === "style" && e.textContent.includes("#rec-bar")).textContent;
  assert.ok(css.includes("body.remote #screen input[type=number], body.remote #copy-box { font-size: 16px; }"));
  assert.ok(css.includes("body.remote.phone #bar > label.pre { flex: 1 1 100%; min-width: 0; max-width: 100%; }"));
  assert.ok(css.includes("body.remote:not(.phone) header { max-height: 45vh; overflow-y: auto; }"));
  assert.ok(css.includes("body.remote #ask-btn { min-width: 56px; }"));
  assert.match(css, /body\.remote \.chip\[title\] \{[^}]*padding: 6px 10px/);
  const help = env.text("help-sheet");
  for (const k of ["低耗電模式", "準備中", "收音中斷，正在試著恢復", "已結束", "畫面截圖", "釘選的檔案", "先暫停"]) assert.ok(help.includes(k), k);
  rec.set({ state: "recording", wake_lock: false });
  assert.match(env.text("rec-bar"), /低耗電模式/);
  rec.set({ state: "starting", message: "載入辨識模型中，還沒開始錄" });
  assert.match(env.text("rec-bar"), /等太久的話可以重新整理這一頁再試/);
});

test("少一點雜訊：正常在傳的 1、2 秒不顯示；句子裡沒有多的空格；手機上的提醒 10 秒後收掉（電腦面板照舊）", async () => {
  const { env, rec } = await remoteWithRec();
  const bar = env.$("rec-bar"), unsent = () => bar.querySelector(".rb-unsent").textContent;
  rec.set({ state: "recording", meeting_id: 7, unsent_sec: 0.6, link: "ok" });
  assert.equal(unsent(), "");
  rec.set({ unsent_sec: 4 });
  assert.equal(unsent(), "還沒送到電腦 4 秒");
  rec.set({ unsent_sec: 1, link: "slow" });
  assert.equal(unsent(), "還沒送到電腦 1 秒");
  rec.set({ unsent_sec: 75, unsent_level: "yellow" });
  assert.match(bar.textContent, /還有約 1 分鐘的錄音沒送到電腦/);
  rec.set({ unsent_sec: 400, unsent_level: "red" });
  assert.match(bar.textContent, /已經有約 7 分鐘的錄音沒送到電腦/);
  assert.doesNotMatch(bar.textContent, /有 約/);
  env.run('notice("已標記 ★ 02:19（送到電腦後會出現在逐字稿）")');
  await env.timers.advance(9000);
  assert.match(env.text("notice"), /已標記/);
  await env.timers.advance(1500);
  assert.equal(env.text("notice"), "");
  const pc = boot({ hash: "#token=t0ken" });
  await settle();
  pc.run('notice("已下載")');
  await pc.timers.advance(60000);
  assert.equal(pc.text("notice"), "已下載");
  // 電腦面板的「手機還沒送到」：正常在傳的 1–2 秒不顯示
  pc.ws().open();
  pc.ws().msg({ type: "status", status: liveStatus({ remote: { link: "ok", last_rx_ago: 0.4, phone_unsent_sec: 2 } }) });
  await settle();
  assert.ok(!pc.text("status").includes("手機還沒送到"));
  pc.ws().msg({ type: "status", status: liveStatus({ remote: { link: "ok", last_rx_ago: 0.4, phone_unsent_sec: 8 } }) });
  await settle();
  assert.ok(pc.text("status").includes("手機還沒送到"));
});

test("手機上沒有終端機：沒有設定金鑰時不叫人執行指令，請他回到電腦設定（電腦面板照舊給指令）", async () => {
  const est = { host: "api.anthropic.com", model: "m", estimate: { segments: 3, chars: 30, usd_low: 0.01, usd_high: 0.02, masked: 0 },
    key: { configured: false }, needs_consent: false };
  const routes = { "GET /api/meetings/5/summary/estimate": () => ({ status: 200, body: est }) };
  const snap = { meeting_id: 5, after: { meeting_id: 5, title: "週會" }, status: liveStatus({ running: false }) };
  const { env } = await remoteWithRec({ routes });
  await connected(env, snap);
  const keyChip = env.$("status").children.find((x) => x.textContent.startsWith("Claude 金鑰"));
  assert.ok(keyChip && !/keyring|終端機/.test(keyChip.title));
  env.$("sum-btn").click();
  await settle();
  assert.match(env.text("sum-key"), /請回到電腦設定/);
  assert.doesNotMatch(env.text("sum-key"), /keyring|終端機/);
  assert.equal(env.$("sum-key").querySelector("button"), null);
  const pc = boot({ hash: "#token=t0ken", routes });
  await settle();
  pc.ws().open();
  pc.ws().msg(Object.assign({ type: "snapshot", meta: {}, segments: [], items: [], hidden: [], translations: {}, questions: [], pins: [],
    project: null, searches: [], recaps: [], screens: [], screen_uses: [], marks: [], summary: null, view: false, error: "",
    summary_job: null, key: null }, snap));
  await settle();
  pc.$("sum-btn").click();
  await settle();
  assert.match(pc.text("sum-key"), /keyring/);
});

// ================================================================ 送到哪裡
test("記著的分析選擇這個版本不認得：改成不連網，不會悄悄變回 Claude", async () => {
  for (const remote of [false, true]) {
    const o = remote ? { remote: true } : { hash: "#token=t0ken" };
    assert.equal(boot({ ...o, storage: { analysis: "company" } }).$("analysis").value, "none");
    assert.equal(boot({ ...o, storage: { analysis: "claude" } }).$("analysis").value, "claude");
    assert.equal(boot(o).$("analysis").value, "claude");                    // 第一次照舊預設 Claude
  }
});

test("狀態列的資料去向照伺服器記下的主機寫；舊伺服器沒有這個欄位時照舊寫 Anthropic", async () => {
  const pc = boot({ hash: "#token=t0ken" });
  await settle();
  pc.ws().open();
  const where = async (over) => {
    pc.ws().msg({ type: "status", status: liveStatus({ sends_data: true, ...over }) });
    await settle();
    return pc.$("status").children.find((x) => x.textContent.startsWith("資料去向")).textContent;
  };
  const co = { provider: "company", host: "llm.example.com", model: "qwen-x" };
  assert.match(await where({ dest: co }), /送到 llm\.example\.com（qwen-x 分析與翻譯）/);
  assert.doesNotMatch(await where({ dest: co, screen_send: true, screen_state: "on" }), /Anthropic|Claude/);
  assert.match(await where({ dest: { provider: "company", host: "", model: "" } }), /不明的主機/);
  assert.match(await where({ dest: { provider: "anthropic", host: "api.anthropic.com", model: "claude-x" } }), /Anthropic（Claude/);
  assert.match(await where({}), /Anthropic（Claude/);
});

test("會後摘要送出時帶著對話框寫的主機和模型", async () => {
  const est = { host: "api.anthropic.com", model: "claude-x", content_hash: "h1", needs_consent: false, reason: "",
    estimate: { segments: 3, chars: 30, usd_low: 0.01, usd_high: 0.02, masked: 0 }, key: { configured: true } };
  let body = null;
  const { env } = await remoteWithRec({ routes: { "GET /api/meetings/5/summary/estimate": () => ({ status: 200, body: est }),
    "POST /api/meetings/5/summary": (req) => { body = typeof req.body === "string" ? JSON.parse(req.body) : req.body; return { status: 202, body: { ok: true } }; } } });
  await connected(env, { meeting_id: 5, after: { meeting_id: 5, title: "週會" }, status: liveStatus({ running: false }) });
  env.$("sum-btn").click(); await settle();
  env.$("sum-go").click(); await settle();
  assert.deepEqual([body.content_hash, body.host, body.model], ["h1", "api.anthropic.com", "claude-x"]);
});

// ================================================================ 公司版：只做逐字稿，用這個瀏覽器的麥克風收音
// 伺服器在 <html> 標上 data-company、data-record；通行碼貼在頁面上；兩個檔（recorder.js、pc-capture.js）載入之後才連線
const CO_TOKEN = "c0mpany-Tok_1";
class FakePc {
  constructor(o, env, init) {
    this.o = o; this.fns = { level: [], devices: [], problem: [] }; this.pumps = 0; this.sets = 0; this.log = [];
    this.list = []; this.perm = "prompt"; this.sel = { deviceId: "", label: "" }; this.previewing = false; this.previewErr = null;
    Object.assign(this, init || {});
    const timers = env.timers, me = this;
    this.env = { clock: { now: () => timers.t, wall: () => timers.t, setTimeout: (f, ms) => { me.sets++; return timers.set(f, ms); },
      clearTimeout: (id) => timers.clear(id) } };
    this.preview = {
      start() {
        me.log.push(["preview.start"]);
        if (me.previewErr) return Promise.reject(me.previewErr);
        me.previewing = true; me.perm = "granted";
        return Promise.resolve({ label: "x" });
      },
      stop() { me.log.push(["preview.stop"]); me.previewing = false; },
      active: () => me.previewing,
    };
  }
  devices() { return Promise.resolve(this.perm === "granted" ? this.list.slice() : []); }
  permission() { return Promise.resolve(this.perm); }
  select(id) { this.log.push(["select", id]); const d = this.list.find((x) => x.deviceId === id); this.sel = { deviceId: id, label: d ? d.label : "" }; }
  selected() { return this.sel; }
  on(kind, fn) { this.fns[kind].push(fn); }
  emit(kind, x) { for (const f of this.fns[kind]) f(x); }
  pump() { this.pumps++; }
}
const MICS = [{ deviceId: "default", label: "預設 - 桌上的麥克風" }, { deviceId: "usb1", label: "USB 麥克風" }];
// 公司版的頁面：兩個檔都載入了（假的收音程式、假的 pc-capture）。opts.noToken：這個瀏覽器還沒有通行碼
async function company(opts) {
  opts = opts || {};
  const env = boot(Object.assign({ company: true, session: opts.noToken ? {} : { "mt-token": CO_TOKEN } }, opts));
  env.loadRecorder();
  const pc = env.loadPc(opts.pc);                        // 兩個檔都到了才建立收音程式
  await settle();
  return { env, rec: env.rec, pc };
}
const coUp = (env, snap) => connected(env, Object.assign({ remote: { enabled: false } }, snap || {}));
const coStatus = (extra) => liveStatus(Object.assign({ devices: { room: "瀏覽器收音" } }, extra || {}));
const hiddenByCo = (e) => { for (; e && e.nodeType === 1; e = e.parentNode) if (e.classList.contains("co-hide")) return true; return false; };
const shown = (e) => !!e && e.style.display !== "none" && !hiddenByCo(e);
const change = (e) => dispatch(e, mkEvent("change", { bubbles: true }));
// 公司版的使用者看得到的字：沒有被收起來的元素的文字、說明（title）、輸入框的提示
function companyText(env) {
  const out = [];
  const walk = (e) => {
    if (e.nodeType === 3) { out.push(e.data); return; }
    if (e.nodeType !== 1 || ["script", "style"].includes(e.localName) || e.classList.contains("co-hide") || e.style.display === "none") return;
    for (const a of ["title", "placeholder"]) if (e.getAttribute(a)) out.push(e.getAttribute(a));
    e.childNodes.forEach(walk);
  };
  walk(env.doc.body);
  return out.join("\n");
}
const FORBIDDEN = /手機|電腦|Claude|Anthropic|Tailscale|Safari/;
// 固定的一句（「記住通行碼」旁邊的說明）本身有「電腦」：只有這一句例外
const KEEP_TIP = "不勾：關掉分頁就要再貼一次，比較安全。勾：存在這個瀏覽器裡，只在你自己一個人用的電腦上勾";
const cleanText = (env) => companyText(env).split(KEEP_TIP).join("");

test("公司版：旗標讀得到；兩個檔載入之前不連線、不打任何 API；之後只讀會議清單和沒結束的會議；通行碼不在網址上", async () => {
  const env = boot({ company: true, session: { "mt-token": CO_TOKEN }, recCfg: { ws_silent_sec: 20, auto_gain: false, nope: 1 } });
  assert.equal(env.run("COMPANY"), true);
  assert.equal(env.run("PC_REC"), true);
  assert.equal(env.run("REMOTE"), false);
  assert.ok(env.doc.body.classList.contains("company"));
  assert.ok(!env.doc.body.classList.contains("remote"));
  assert.deepEqual(env.scripts().map((s) => [s.src, s.async]), [["/recorder.js", false], ["/pc-capture.js", false]]);
  await settle();
  await env.timers.advance(5000);
  assert.equal(env.fetches.length, 0, "還沒載入：不打 API");
  assert.equal(env.sockets.length, 0, "還沒載入：不連線");
  const rec = env.loadRecorder();
  assert.equal(rec, undefined, "只載入一個還不建立收音程式");
  await settle();
  assert.equal(env.fetches.length + env.sockets.length, 0);
  const pc = env.loadPc();
  await settle();
  assert.deepEqual(env.fetches.map((f) => f.url).sort(), ["/api/meetings", "/api/unfinished"]);
  assert.ok(env.fetches.every((f) => f.headers["X-Token"] === CO_TOKEN && !f.headers["X-Remote"]));
  assert.equal(env.sockets.length, 1);
  assert.equal(env.ws().url, "ws://localhost:8443/ws");
  assert.ok(!env.ws().url.includes(CO_TOKEN));
  env.ws().open();
  assert.deepEqual(env.ws().sent, [CO_TOKEN]);
  // 收音程式：用 pc-capture 的 env、這一頁的說法；設定來自伺服器放在頁面上的那一份（缺的用預設值）
  assert.equal(env.rec.opts.env, pc.env);
  assert.equal(typeof env.rec.opts.getToken, "function");
  assert.equal(env.rec.opts.texts.ENDED, "已結束，錄音都送到伺服器了");
  assert.deepEqual(env.recLog, [["init"]]);
  assert.deepEqual(plain(pc.o.config), { pump: true, honor_visibility: false, echo_cancellation: false, noise_suppression: false, auto_gain: false,
    silent_warn_sec: 3, ws_ping_sec: 1, ws_silent_sec: 20 });
  await coUp(env);
  await env.timers.advance(3000);
  assert.deepEqual(env.fetches.map((f) => f.url).sort(), ["/api/meetings", "/api/unfinished"], "不問金鑰、不找伺服器的收音裝置、不讀名詞表、不拿遠端通行碼");
  assert.equal(env.scripts().length, 2);
  assert.equal(env.win.MTPanel, undefined);
  assert.equal(env.win.listeners.filter((l) => l.type === "popstate" || l.type === "beforeunload").length, 2);
  assert.equal(env.$("status").firstElementChild.textContent, "連線 正常");
  assert.ok(!env.text("status").includes("金鑰"));
});

test("公司版：頁面上的設定讀不懂就用預設值；沒有 data-record 的頁面不載入收音程式、沒有麥克風那一列，照樣連線", async () => {
  const bad = await company({ recCfg: "{壞的" });
  assert.deepEqual(plain(bad.pc.o.config), { pump: true, honor_visibility: false, echo_cancellation: false, noise_suppression: false, auto_gain: true,
    silent_warn_sec: 3, ws_ping_sec: 1, ws_silent_sec: 15 });
  const env = boot({ company: true, record: false, session: { "mt-token": CO_TOKEN } });
  assert.equal(env.run("COMPANY"), true);
  assert.equal(env.run("PC_REC"), false);
  await settle();
  assert.equal(env.scripts().length, 0);
  assert.equal(env.sockets.length, 1);
  assert.deepEqual(env.fetches.map((f) => f.url).sort(), ["/api/meetings", "/api/unfinished"]);
  for (const id of ["mic", "mic-l", "mic-test", "mic-meter", "mic-state"]) assert.equal(env.$(id), null, id);
  assert.ok(env.$("co-note") && env.$("rec-line") && env.$("token-box"));
  assert.equal(env.text("error"), "");
});

test("公司版：收音的程式載不到（通道斷了）：照實寫、不能開始會議，但頁面照樣連線、看得到清單；完整畫面來了這句話還在", async () => {
  for (const which of ["/recorder.js", "/pc-capture.js"]) {
    const env = boot({ company: true, session: { "mt-token": CO_TOKEN } });
    await settle();
    if (which === "/recorder.js") env.scripts().find((s) => s.src === which).onerror({});
    else { env.loadRecorder(); env.loadPc("fail"); }
    await settle();
    const MSG = "收音的程式載入失敗，這一頁只能看、不能錄音。請確認通道（SSH）還開著，再重新整理這一頁";
    assert.equal(env.text("error"), MSG, which);
    assert.equal(env.$("live").disabled, true);
    assert.equal(env.sockets.length, 1, "頁面照樣連線");
    assert.deepEqual(env.fetches.map((f) => f.url).sort(), ["/api/meetings", "/api/unfinished"]);
    assert.equal(env.run("pc"), null);
    await coUp(env);
    assert.equal(env.text("error"), MSG, "完整畫面會清掉錯誤列：這一句要留著");
    assert.equal(env.$("live").disabled, true);
    assert.equal(env.$("mic-test").disabled, true);
    if (which === "/recorder.js") {   // 晚到的 onload 不會再建立一次（pc 之後不換）
      env.loadRecorder(); env.loadPc();
      await settle();
      assert.equal(env.run("pc"), null);
      assert.equal(env.sockets.length, 1);
    }
    // 之後連線斷了照樣重連（用的是瀏覽器的計時器）
    env.ws().shut(1006);
    await env.timers.advance(1100);
    assert.equal(env.sockets.length, 2);
  }
});

test("公司版的版面：分析、名詞表、釘選、專案、畫面、重播、提示、摘要都收起來；留下主題、語言、專有名詞、麥克風、開始、過去的會議、下載", async () => {
  const { env } = await company({ storage: { analysis: "claude", glossary: "llm" } });
  await coUp(env);
  const HIDE = ["analysis", "glossary", "pin-btn", "proj-btn", "screen-send-l", "screen-btn", "src-sys", "src-mic", "speed", "start", "tech", "zh",
    "showhidden", "blocks", "recap", "qa", "sum-btn", "copy-btn", "exp-items", "sum-prog", "searches", "pins", "proj", "screen", "screens", "sum-dlg"];
  for (const id of HIDE) { assert.ok(env.$(id), id + " 要在"); assert.ok(hiddenByCo(env.$(id)), id + " 要收起來"); }
  const KEEP = ["title", "language", "terms-btn", "live", "pause", "mark-btn", "mark-note", "stop", "skip", "source", "open", "exp-btn", "exp-tr",
    "unfinished", "transcript", "status", "error", "notice", "paused", "terms-box", "terms"];
  for (const id of KEEP) assert.ok(!hiddenByCo(env.$(id)), id + " 要留著");
  for (const id of ["mic-l", "mic", "mic-test", "mic-meter", "mic-state", "co-note", "token-forget", "rec-line", "link-err", "rec-refused",
    "token-box", "token-in", "token-keep", "token-save", "token-msg"]) assert.ok(env.$(id), id + " 要有");
  // 位置：麥克風那一列在「開始會議」前面；說明、收音那一行、連線、不收的錄音在狀態列下面；通行碼的框在錯誤列下面
  const bar = env.$("bar").children, at = (id) => bar.indexOf(env.$(id));
  assert.deepEqual([at("mic-l"), at("mic-test"), at("mic-meter"), at("mic-state")].map((i) => i - at("live")), [-4, -3, -2, -1]);
  const kids = env.$("status").parentElement.children.map((e) => e.id);
  assert.deepEqual(kids.slice(kids.indexOf("status"), kids.indexOf("status") + 5), ["status", "co-note", "rec-line", "link-err", "rec-refused"]);
  assert.equal(env.$("error").nextSibling, env.$("token-box"));
  assert.equal(env.$("mic-l").className, "pre");
  assert.equal(env.$("mic-test").className, "pre");
  assert.ok(!env.$("mic-meter").classList.contains("pre"), "音量在會議中也看得到");
  assert.equal(env.$("mic-meter").firstElementChild.localName, "i");
  assert.equal(env.$("mic-state").className, "srcnote");
  assert.equal(env.$("mic").parentElement, env.$("mic-l"));
  // 強制的值：不分析、不用名詞表（這個瀏覽器記著別的也一樣）；匯出不附提示
  assert.equal(env.$("analysis").value, "none");
  assert.equal(env.$("glossary").value, "");
  assert.equal(env.$("exp-items").checked, false);
  assert.equal(env.$("exp-tr").checked, true);
  assert.match(env.text("co-note"), /^公司版：只做逐字稿。聲音從這個瀏覽器送到公司的伺服器辨識，不會送到公司以外。分析、翻譯、會後摘要這一版還沒有。/);
  assert.equal(env.$("token-forget").textContent, "忘記通行碼");
  assert.equal(env.$("open").title, "開啟這場會議來看，可以下載紀錄");
  assert.equal(env.$("pause").title, "暫停時麥克風停止收音，這段時間不錄、不辨識；會議時間照走。按「繼續收音」接著錄");
  assert.equal(env.$("terms-box").querySelector(".n").textContent, "一行一個：人名、產品名、專案代號、縮寫。辨識時會優先寫成這些寫法。只在公司的伺服器上辨識時使用。");
  // 通行碼的框：一般的文字框（不是密碼框，瀏覽器才不會問要不要存、同步出去），字用圓點遮住
  const ti = env.$("token-in");
  assert.equal(ti.localName, "input");
  assert.equal(ti.type, "text");
  assert.equal(ti.getAttribute("autocomplete"), "off");
  assert.equal(ti.getAttribute("spellcheck"), "false");
  assert.ok(ti.classList.contains("secret"));
  assert.match(HTML, /body\.company \.secret \{ -webkit-text-security: disc; \}/);
  assert.equal(env.$("token-keep").type, "checkbox");
  assert.equal(env.$("token-keep").checked, false);
  assert.equal(env.$("token-keep").parentElement.title, KEEP_TIP);
  assert.equal(env.$("token-save").textContent, "儲存");
  assert.notEqual(env.$("token-box").style.display, "block", "有通行碼：不問");
  // 檔案裡只有 .co-hide 和 body.company 底下的樣式是新的；公司的元素都是程式建立的
  assert.match(HTML, /\.co-hide \{ display: none !important; \}/);
  for (const id of ["mic", "co-note", "rec-line", "token-box", "token-in"]) assert.ok(!HTML.includes(`id="${id}"`), id);
});

test("公司版：開始會議在按下的當下同步呼叫 startMeeting，參數就是那幾項；面板自己不送 /api/live/start，也不記分析的選擇", async () => {
  const { env, rec } = await company({ storage: { analysis: "claude" } });
  await coUp(env);
  env.$("title").value = "週會";
  env.$("language").value = "en";
  env.$("terms").value = "DemoTool\n 範例平台 \n";
  env.recLog.length = 0;
  const ev = env.$("live").click();
  assert.deepEqual(env.recLog.map((x) => x[0]), ["startMeeting"]);       // click() 回來之前就叫了
  assert.deepEqual(plain(env.recLog[0][1]), { title: "週會", language: "en", glossary: null, analysis: "none", pins: [], project: null,
    screen_send: false, terms: ["DemoTool", "範例平台"], agc: true });
  assert.equal(env.$("live").disabled, true);
  await Promise.all(ev.results);
  await settle();
  assert.equal(env.calls("/api/live/start").length, 0);
  assert.equal(env.$("live").disabled, false);
  assert.equal(env.win.localStorage.getItem("analysis"), "claude", "這個瀏覽器記著的選擇不動");
  assert.equal(env.win.localStorage.getItem("glossary"), null);
  assert.equal(await rec.opts.getToken(false), CO_TOKEN);
  // 伺服器設定不要自動調整音量：照設定
  const b = await company({ recCfg: { auto_gain: false } });
  await coUp(b.env);
  b.env.recLog.length = 0;
  b.env.$("live").click();
  assert.equal(b.env.recLog[0][1].agc, false);
  assert.equal(b.env.recLog[0][1].title, "");
});

test("公司版的通行碼：網址上的不理會（照樣從網址列拿掉）；沒有就請使用者貼；不勾「記住」只放這個分頁，勾了才另外存", async () => {
  const { env } = await company({ noToken: true, hash: "#token=fromUrl123" });
  assert.equal(env.replaced, "/", "網址列上的拿掉");
  assert.equal(env.run("TOKEN"), "");
  assert.equal(env.sockets.length, 0);
  assert.equal(env.fetches.length, 0);
  const box = env.$("token-box");
  assert.equal(box.style.display, "block");
  assert.equal(env.text("token-msg"), "請貼上通行碼（在伺服器上執行 python -m meeting_tool.server_config url 會顯示）");
  assert.equal(env.$("status").firstElementChild.textContent, "連線 未連線");
  for (const s of [env.win.localStorage, env.win.sessionStorage]) assert.equal(s._m.size, 0);
  // 空的不存
  env.$("token-save").click();
  assert.equal(box.style.display, "block");
  assert.equal(env.sockets.length, 0);
  // 貼上、不勾：只放 sessionStorage
  env.$("token-in").value = "  " + CO_TOKEN + " \n";
  env.$("token-save").click();
  await settle();
  assert.equal(box.style.display, "none");
  assert.equal(env.$("token-in").value, "", "框裡不留著");
  assert.equal(env.win.sessionStorage.getItem("mt-token"), CO_TOKEN);
  assert.equal(env.win.localStorage.getItem("mt-token"), null);
  assert.equal(env.win.sessionStorage.getItem("token"), null, "家用的那個位置不用");
  assert.equal(env.sockets.length, 1);
  env.ws().open();
  assert.deepEqual(env.ws().sent, [CO_TOKEN]);
  assert.deepEqual(env.fetches.map((f) => [f.url, f.headers["X-Token"]]).sort(), [["/api/meetings", CO_TOKEN], ["/api/unfinished", CO_TOKEN]]);
  // 開著的分頁又被貼了帶通行碼的網址：只從網址列拿掉，不用它、也不重新載入（重新載入會停掉正在錄的收音）
  env.replaced = null;
  env.win.location.hash = "#token=another456";
  env.win.dispatchEvent(mkEvent("hashchange"));
  assert.equal(env.replaced, "/");
  assert.notEqual(env.reloaded, true);
  assert.equal(env.run("TOKEN"), CO_TOKEN);
  // 重新整理（同一個分頁）：不必再貼
  const again = await company({ noToken: true, session: { "mt-token": CO_TOKEN } });
  assert.notEqual(again.env.$("token-box").style.display, "block");
  assert.equal(again.env.sockets.length, 1);
  // 勾了「記住」：localStorage 也有；下次開新的分頁就用它
  const b = await company({ noToken: true });
  b.env.$("token-in").value = CO_TOKEN;
  b.env.$("token-keep").click();
  b.env.$("token-in").onkeydown({ key: "Enter", preventDefault() {} });   // 按 Enter 也可以
  await settle();
  assert.equal(b.env.win.sessionStorage.getItem("mt-token"), CO_TOKEN);
  assert.equal(b.env.win.localStorage.getItem("mt-token"), CO_TOKEN);
  const c = await company({ noToken: true, storage: { "mt-token": CO_TOKEN } });
  assert.equal(c.env.run("TOKEN"), CO_TOKEN);
  assert.equal(c.env.sockets.length, 1);
  // 之前勾過、這次不勾：localStorage 的拿掉
  const d = await company({ noToken: true, storage: { "mt-token": "old" }, session: {} });
  d.env.$("token-forget").click();
  d.env.$("token-in").value = CO_TOKEN;
  d.env.$("token-save").click();
  assert.equal(d.env.win.localStorage.getItem("mt-token"), null);
  // 貼到的不是通行碼（有空白、中文）：不存
  const e = await company({ noToken: true });
  e.env.$("token-in").value = "這不是 通行碼";
  e.env.$("token-save").click();
  assert.equal(e.env.$("token-box").style.display, "block");
  assert.equal(e.env.win.sessionStorage.getItem("mt-token"), null);
  assert.equal(e.env.sockets.length, 0);
});

test("公司版：「忘記通行碼」兩邊都清掉、斷線、不再重連，請使用者再貼；貼了新的就接著用", async () => {
  const { env, rec } = await company({ storage: { "mt-token": CO_TOKEN } });
  const ws = await coUp(env);
  env.$("token-forget").click();
  assert.equal(env.win.sessionStorage.getItem("mt-token"), null);
  assert.equal(env.win.localStorage.getItem("mt-token"), null);
  assert.equal(env.run("TOKEN"), "");
  assert.equal(ws.closed, true);
  assert.equal(env.$("token-box").style.display, "block");
  assert.match(env.text("token-msg"), /^請貼上通行碼/);
  assert.equal(env.$("status").firstElementChild.textContent, "連線 未連線");
  assert.equal(env.$("link-err").style.display || "none", "none");
  await env.timers.advance(60000);
  assert.equal(env.sockets.length, 1, "沒有通行碼：不重連");
  assert.equal(await rec.opts.getToken(false), "");
  env.$("token-in").value = "new-Tok_2";
  env.$("token-save").click();
  await settle();
  assert.equal(env.sockets.length, 2);
  env.ws().open();
  assert.deepEqual(env.ws().sent, ["new-Tok_2"]);
  assert.equal(await rec.opts.getToken(false), "new-Tok_2");
  assert.equal(env.calls("/api/meetings").length, 2);
});

test("公司版：API 回 401、WebSocket 4401、收音程式拿到 401（getToken(true)）：忘掉通行碼、請使用者貼新的，不重試；正在錄的不動", async () => {
  const BAD = "通行碼不對（可能換過了），請貼上新的通行碼";
  // API 回 401
  const a = await company({ storage: { "mt-token": CO_TOKEN }, routes: { "GET /api/meetings": () => ({ status: 401, body: { detail: "通行碼不對" } }) } });
  assert.equal(a.env.$("token-box").style.display, "block");
  assert.equal(a.env.text("token-msg"), BAD);
  assert.equal(a.env.win.sessionStorage.getItem("mt-token"), null);
  assert.equal(a.env.win.localStorage.getItem("mt-token"), null);
  assert.equal(a.env.calls("/api/meetings").length, 1, "不重送");
  assert.equal(a.env.ws().closed, true);
  assert.equal(a.env.text("error"), "", "不另外寫「讀不到會議清單」");
  await a.env.timers.advance(60000);
  assert.equal(a.env.sockets.length, 1);
  assert.equal(a.env.calls("/api/meetings").length, 1);
  // WebSocket 4401（伺服器不送任何東西就關掉）
  const b = await company();
  b.env.ws().open();
  assert.equal(b.env.$("status").firstElementChild.textContent, "連線 中斷，重連中", "還沒收到第一則：不算連上");
  b.env.ws().shut(4401);
  await settle();
  assert.equal(b.env.text("token-msg"), BAD);
  assert.equal(b.env.$("token-box").style.display, "block");
  assert.equal(b.env.win.sessionStorage.getItem("mt-token"), null);
  await b.env.timers.advance(60000);
  assert.equal(b.env.sockets.length, 1, "存好新的通行碼之前不重連");
  // 收音程式上傳時拿到 401：它會帶 force 再問一次
  const c = await company();
  await coUp(c.env, { meeting_id: 7, status: coStatus() });
  c.rec.set({ state: "recording", meeting_id: 7, unsent_sec: 4 });
  assert.equal(await c.rec.opts.getToken(true), "");
  assert.equal(c.env.text("token-msg"), BAD);
  assert.equal(c.env.ws().closed, true);
  assert.ok(!c.env.recLog.some((x) => ["pause", "end"].includes(x[0])), "正在錄的不動：錄音先留在這個瀏覽器");
  assert.equal(c.env.run("recState").state, "recording");
  // 已經在問了：再來一次不會把使用者正在貼的東西蓋掉
  c.env.$("token-in").value = "half-typed";
  await c.rec.opts.getToken(true);
  c.env.run("companyBadToken()");
  assert.equal(c.env.$("token-in").value, "half-typed");
  // 存好新的：重連，收音程式下次就拿到新的
  c.env.$("token-in").value = "new-Tok_3";
  c.env.$("token-save").click();
  await settle();
  assert.equal(c.env.sockets.length, 2);
  assert.equal(await c.rec.opts.getToken(false), "new-Tok_3");
  assert.equal(c.env.$("token-box").style.display, "none");
});

test("公司版連線：收到第一則訊息才算連上；每則訊息都帶動計時器（pump）；太久沒訊息就自己重連；ping 不當成內容", async () => {
  const { env, pc } = await company({ recCfg: { ws_silent_sec: 10 } });
  const ws = env.ws();
  const first = () => env.$("status").firstElementChild.textContent;
  ws.open();
  assert.equal(first(), "連線 中斷，重連中");
  assert.equal(env.run("connected"), false);
  assert.equal(pc.pumps, 0);
  ws.msg({ type: "ping" });
  assert.equal(env.run("connected"), true);
  assert.equal(first(), "連線 正常");
  assert.equal(pc.pumps, 1);
  ws.onmessage({ data: "不是 JSON{" });                                    // 壞的訊息不會讓頁面出錯，也算收到
  ws.onmessage({ data: "null" });
  assert.equal(pc.pumps, 3);
  assert.ok(pc.sets > 0, "看門狗、重連用的是 pc-capture 的時鐘（分頁被蓋住也會走）");
  // 9 秒沒訊息：還在；再一則 ping 重新算；10 秒都沒有：關掉重連
  await env.timers.advance(9000);
  assert.equal(env.sockets.length, 1);
  ws.msg({ type: "ping" });
  await env.timers.advance(9000);
  assert.equal(env.sockets.length, 1);
  await env.timers.advance(1100);
  assert.equal(env.sockets.length, 2, "不等 onclose");
  assert.equal(ws.closed, true);
  assert.equal(first(), "連線 中斷，重連中");
  assert.match(env.text("link-err"), /^和伺服器的連線中斷，正在重連…$/);
  ws.msg({ type: "ping" });                                                // 舊的那一條晚到的訊息不算
  assert.equal(env.run("connected"), false);
  // 新的那一條開了卻一直沒有訊息（通道接上了、伺服器沒回）：一樣 10 秒後換一條
  env.ws().open();
  await env.timers.advance(10100);
  assert.equal(env.sockets.length, 3);
  await coUp(env);
  assert.equal(first(), "連線 正常");
  assert.equal(env.$("link-err").style.display, "none");
});

test("公司版連線斷了：1、2、4、8、8 秒一直重試（1006 也一樣）；連上就從 1 秒重新算；4408 馬上重連；每次連上都重讀清單", async () => {
  const { env } = await company();
  let ws = await coUp(env);
  assert.equal(env.calls("/api/meetings").length, 1);
  ws.shut(1006);
  assert.equal(env.sockets.length, 1);
  const waits = [];
  for (let k = 0; k < 7; k++) {
    let ms = 0;
    const n = env.sockets.length;
    while (env.sockets.length === n && ms < 20000) { await env.timers.advance(100); ms += 100; }
    waits.push(ms / 1000);
    env.ws().shut(1006);                                                   // 通道還是斷的：連不上
  }
  assert.deepEqual(waits, [1, 2, 4, 8, 8, 8, 8]);
  assert.equal(env.calls("/api/meetings").length, 1, "沒連上：不讀");
  await env.timers.advance(8000);
  ws = await coUp(env);
  assert.equal(env.calls("/api/meetings").length, 2);
  assert.equal(env.calls("/api/unfinished").length, 2);
  // 連上過：下一次從 1 秒開始
  ws.shut(1001);
  await env.timers.advance(900);
  const n = env.sockets.length;
  await env.timers.advance(200);
  assert.equal(env.sockets.length, n + 1);
  ws = await coUp(env);
  // 4408（推送積太多被伺服器斷開）：馬上重連
  ws.shut(4408);
  await settle();
  assert.equal(env.sockets.length, n + 2);
  assert.equal(env.ws().closed, false);
  await coUp(env);
  assert.equal(env.calls("/api/meetings").length, 4);
});

test("公司版：回到這個分頁、網路恢復時沒有連線就馬上重連，並帶動計時器；有連線就不動", async () => {
  const { env, pc } = await company();
  const ws = await coUp(env);
  const n = pc.pumps;
  env.doc.dispatchEvent(mkEvent("visibilitychange"));
  assert.equal(pc.pumps, n + 1);
  assert.equal(env.sockets.length, 1, "連線好好的：不動");
  ws.shut(1006);
  for (let k = 0; k < 3; k++) { await env.timers.advance(8000); env.ws().shut(1006); }   // 等著 8 秒後再試
  const m = env.sockets.length;
  env.doc.visibilityState = "hidden";
  env.doc.dispatchEvent(mkEvent("visibilitychange"));
  assert.equal(env.sockets.length, m, "被蓋住的時候不搶著連");
  env.doc.visibilityState = "visible";
  env.doc.dispatchEvent(mkEvent("visibilitychange"));
  assert.equal(env.sockets.length, m + 1);
  env.ws().shut(1006);
  env.win.dispatchEvent(mkEvent("online"));
  assert.equal(env.sockets.length, m + 2);
  await env.timers.advance(9000);                                         // 先前排的 8 秒後重試已經取消
  assert.equal(env.sockets.length, m + 2, "不會多連一條");
});

test("公司版重連收到同一場的完整畫面：往上看到一半的逐字稿不被捲回最下面；斷線時寫清楚收音沒有停", async () => {
  const { env, rec } = await company();
  const segs = [{ seg_id: 1, source: "room", t_start: 1, t_end: 2, text: "第一句", kind: "speech" }];
  await coUp(env, { meeting_id: 7, status: coStatus(), segments: segs });
  rec.set({ state: "recording", meeting_id: 7 });
  const box = env.$("transcript");
  box.scrollHeight = 2000; box.clientHeight = 300; box.scrollTop = 100;   // 使用者往上捲了
  env.ws().shut(1006);
  assert.equal(env.text("link-err"), "和伺服器的連線中斷，正在重連…收音沒有停：錄音先存在這個瀏覽器，連上後自動補傳。請不要關掉這一頁，並確認通道（SSH）的視窗還開著。");
  assert.equal(env.$("link-err").style.display, "block");
  rec.set({ link: "down", unsent_sec: 42, unsent_level: "ok" });
  assert.equal(env.text("rec-line"), "收音中，但連不上伺服器：已經錄的 42 秒先存在這個瀏覽器，連上後自動補傳");
  await env.timers.advance(1100);
  await coUp(env, { meeting_id: 7, status: coStatus(), segments: segs });
  assert.equal(box.scrollTop, 100);
  assert.equal(env.$("link-err").style.display, "none");
  assert.equal(env.text("link-err"), "");
});

test("公司版麥克風那一列：允許之前只有「系統預設的麥克風」和一個按鈕；按了才問瀏覽器；清單、記住的那一支、試音、音量、提醒", async () => {
  const { env, pc } = await company({ pc: { list: MICS, sel: { deviceId: "usb1", label: "USB 麥克風" } } });
  const mic = env.$("mic"), btn = env.$("mic-test"), note = env.$("mic-state");
  assert.deepEqual(mic.options.map((o) => [o.value, o.textContent]), [["", "系統預設的麥克風"]]);
  assert.equal(btn.textContent, "允許使用麥克風");
  assert.equal(btn.disabled, false);
  assert.deepEqual(pc.log, []);
  btn.click();
  assert.deepEqual(pc.log, [["preview.start"]], "在按下去的當下呼叫（瀏覽器這時才問要不要允許）");
  await settle();
  assert.equal(btn.textContent, "停止試音");
  assert.deepEqual(mic.options.map((o) => [o.value, o.textContent]), [["default", "預設 - 桌上的麥克風"], ["usb1", "USB 麥克風"]]);
  assert.equal(mic.value, "usb1", "記住的那一支選著");
  // 音量：-60 dB 到 0 dB
  const bar = env.$("mic-meter").firstElementChild;
  pc.emit("level", { db: -30, silent: false });
  assert.equal(bar.style.width, "50%");
  pc.emit("level", { db: -100, silent: true });
  assert.equal(bar.style.width, "0%");
  pc.emit("level", { db: 3, silent: false });
  assert.equal(bar.style.width, "100%");
  // 換一支：記下來，正在試音就換成新的那一支
  mic.value = "default";
  change(mic);
  assert.deepEqual(pc.log.slice(1), [["select", "default"], ["preview.stop"], ["preview.start"]]);
  await settle();
  assert.equal(btn.textContent, "停止試音");
  btn.click();
  assert.deepEqual(pc.log.at(-1), ["preview.stop"]);
  assert.equal(btn.textContent, "試麥克風");
  mic.value = "usb1";
  change(mic);
  assert.deepEqual(pc.log.at(-1), ["select", "usb1"], "沒在試音：只記下來");
  // 提醒：沒有聲音、原本那支不見了
  pc.emit("problem", { kind: "silent", message: "麥克風沒有聲音（是不是按到靜音？）" });
  assert.equal(note.textContent, "麥克風沒有聲音（是不是按到靜音？）");
  assert.equal(note.className, "srcnote warn");
  pc.emit("problem", { kind: "silent_end", message: "" });
  assert.equal(note.textContent, "");
  assert.equal(note.className, "srcnote");
  pc.list = [MICS[0]]; pc.sel = { deviceId: "", label: "" };
  pc.emit("problem", { kind: "switched", message: "原本選的麥克風不見了，改用「預設 - 桌上的麥克風」" });
  assert.equal(note.textContent, "原本選的麥克風不見了，改用「預設 - 桌上的麥克風」");
  await settle();
  assert.deepEqual(mic.options.map((o) => o.value), ["default"]);
  pc.emit("problem", { kind: "silent_end", message: "" });
  assert.match(note.textContent, /不見了/, "別的提醒不會被「有聲音了」清掉");
  pc.emit("problem", { kind: "none", message: "" });
  assert.equal(note.textContent, "");
  // 插拔麥克風：清單跟著變
  pc.emit("devices", MICS);
  assert.equal(mic.options.length, 2);
});

test("公司版麥克風：瀏覽器早就允許了就直接列出來；試音開不了寫出原因（和收音程式同一句）；正在錄的時候不另外開", async () => {
  const { env, pc, rec } = await company({ pc: { list: MICS, perm: "granted" } });
  const btn = env.$("mic-test"), note = env.$("mic-state");
  assert.equal(btn.textContent, "試麥克風");
  assert.equal(env.$("mic").options.length, 2);
  assert.deepEqual(pc.log, []);
  const err = new Error("Permission denied"); err.name = "NotAllowedError";
  pc.previewErr = err;
  btn.click();
  await settle();
  assert.equal(note.textContent, "收音錯誤：NotAllowedError");            // 假的 MTRecorder.captureError
  assert.equal(note.className, "srcnote bad");
  assert.equal(btn.textContent, "試麥克風");
  pc.previewErr = null;
  btn.click();
  assert.equal(note.textContent, "", "再試一次：先前的錯誤拿掉");
  await settle();
  btn.click();
  assert.equal(btn.textContent, "試麥克風");
  // 正在錄：按了不另外開麥克風（音量本來就在動）
  rec.set({ state: "recording", meeting_id: 7 });
  const n = pc.log.length;
  btn.click();
  assert.equal(pc.log.length, n);
  // 還沒允許、但開會開成功了（開會時瀏覽器問過）：按鈕和清單跟著更新
  const b = await company({ pc: { list: MICS } });
  assert.equal(b.env.$("mic-test").textContent, "允許使用麥克風");
  b.pc.perm = "granted";
  b.rec.set({ state: "recording", meeting_id: 7 });
  await settle();
  assert.equal(b.env.$("mic-test").textContent, "試麥克風");
  assert.equal(b.env.$("mic").options.length, 2);
});

test("公司版收音那一行：每個狀態寫什麼、什麼顏色", async () => {
  const { env, rec } = await company();
  await coUp(env, { meeting_id: 7, status: coStatus() });
  const line = env.$("rec-line");
  const see = (p) => { rec.set(Object.assign({ state: "idle", link: "ok", unsent_sec: 0, unsent_level: "ok", error: "", message: "", meeting_id: 7,
    idb_warning: "", pc_restarted: false }, p)); return [line.style.display, env.run("RL").text.textContent, line.className]; };
  assert.notEqual(line.style.display, "block");
  assert.deepEqual(see({}), ["none", "", ""]);
  assert.deepEqual(see({ error: "瀏覽器沒有允許這個網頁用麥克風。" }), ["block", "瀏覽器沒有允許這個網頁用麥克風。", "bad"]);
  assert.deepEqual(see({ unsent_sec: 75.2 }), ["block", "先前的錄音還有 1 分鐘正在補傳到伺服器，請不要關掉這一頁", "warn"]);
  assert.deepEqual(see({ state: "starting", message: "打開麥克風中" }), ["block", "準備中：打開麥克風中", ""]);
  assert.deepEqual(see({ state: "recording" }), ["block", "收音中", "ok"]);
  assert.deepEqual(see({ state: "recording", unsent_sec: 4.9 }), ["block", "收音中", "ok"]);
  assert.deepEqual(see({ state: "recording", unsent_sec: 12.4 }), ["block", "收音中，還有 12 秒沒送到伺服器", "ok"]);
  assert.deepEqual(see({ state: "recording", link: "slow", unsent_sec: 8 }),
    ["block", "收音中，但連不上伺服器：已經錄的 8 秒先存在這個瀏覽器，連上後自動補傳", "warn"]);
  assert.deepEqual(see({ state: "recording", link: "down", unsent_sec: 400, unsent_level: "red" }),
    ["block", "收音中，但連不上伺服器：已經錄的 7 分鐘先存在這個瀏覽器，連上後自動補傳", "bad"]);
  assert.deepEqual(see({ state: "paused" }), ["block", "已暫停", "warn"]);
  assert.deepEqual(see({ state: "interrupted" }), ["block", "收音中斷，正在恢復", "warn"]);
  assert.deepEqual(see({ state: "needs_tap", error: "麥克風正被別的程式使用，或被拔掉了：請先處理好" }),
    ["block", "收音停了：麥克風正被別的程式使用，或被拔掉了：請先處理好", "bad"]);
  assert.deepEqual(see({ state: "needs_tap", message: "收音停了，請按「繼續收音」" }), ["block", "收音停了：請按「繼續收音」", "bad"]);
  assert.deepEqual(see({ state: "ending", unsent_sec: 6.1 }), ["block", "結束中：還有 7 秒的錄音要送到伺服器，請不要關掉這一頁", "warn"]);
  assert.deepEqual(see({ state: "ended", message: "已結束，錄音都送到伺服器了" }), ["block", "已結束，錄音都送到伺服器了", ""]);
  assert.deepEqual(see({ state: "ended", error: "伺服器不收這場的錄音" }), ["block", "伺服器不收這場的錄音", "bad"]);
  assert.deepEqual(see({ state: "other_tab" }), ["block", "這個瀏覽器已經有另一個分頁在收音，這個分頁只能看", "warn"]);
  // 另外兩句：瀏覽器的暫存失效（紅）、伺服器的程式重新啟動過（黃）
  see({ state: "recording", idb_warning: "這個瀏覽器的暫存失效，還沒送出的 12 秒重新整理就會不見", pc_restarted: true });
  const extra = env.run("RL").extra.children.map((e) => [e.className, e.textContent]);
  assert.equal(extra.length, 2);
  assert.deepEqual(extra[0], ["bad", "這個瀏覽器的暫存失效，還沒送出的 12 秒重新整理就會不見"]);
  assert.equal(extra[1][0], "warn");
  assert.match(extra[1][1], /^伺服器的程式重新啟動過：這一頁照樣在錄/);
  // 只有暫存的提醒也要看得到
  assert.equal(see({ idb_warning: "這個瀏覽器的儲存空間不夠" })[0], "block");
  assert.equal(see({})[0], "none");
});

test("公司版：開始會議被拒（麥克風沒允許、伺服器不收）時原因寫在收音那一行，不重複寫在錯誤列；收音程式沒載入時照實寫", async () => {
  const { env, rec } = await company();
  await coUp(env);
  rec.startP = Promise.reject(new Error("開始會議失敗：403"));
  rec.startP.catch(() => {});
  const orig = rec.startMeeting.bind(rec);
  rec.startMeeting = (p) => { const r = orig(p); rec.set({ state: "idle", error: "公司版這一版只做逐字稿" }); return r; };
  await Promise.all(env.$("live").click().results);
  assert.equal(env.text("error"), "");
  assert.equal(env.$("rec-line").style.display, "block");
  assert.equal(env.$("rec-line").className, "bad");
  assert.ok(env.text("rec-line").includes("公司版這一版只做逐字稿"));
  assert.equal(env.$("live").disabled, false);
  // 收音程式沒有錯誤訊息：照一般的寫
  rec.startMeeting = (p) => { orig(p); rec.set({ state: "idle", error: "" }); return Promise.reject(new Error("逾時")); };
  await Promise.all(env.$("live").click().results);
  assert.equal(env.text("error"), "無法開始會議：逾時");
  // 兩個檔還在載入就按了
  const early = boot({ company: true, session: { "mt-token": CO_TOKEN } });
  await Promise.all(early.$("live").click().results);
  assert.equal(early.text("error"), "無法開始會議：收音的程式還沒載入，請稍等或重新整理");
  assert.equal(early.calls("/api/live/start").length, 0);
});

test("公司版：另一個分頁在收音時這個分頁只能看，「重新檢查」交給收音程式", async () => {
  const { env, rec } = await company();
  await coUp(env);
  assert.equal(env.$("rec-check"), null, "用不到的按鈕不在畫面上");
  rec.set({ state: "other_tab" });
  const b = env.$("rec-check");
  assert.equal(b.textContent, "重新檢查");
  assert.ok(env.$("rec-line").contains(b));
  for (const id of ["rec-pause", "rec-resume", "rec-end"]) assert.equal(env.$(id), null, id);
  env.recLog.length = 0;
  b.click();
  assert.deepEqual(env.recLog, [["recheck"]]);
  rec.set({ state: "idle" });
  assert.equal(env.$("rec-check"), null);
});

test("公司版：畫面上不是正在錄的那一場（伺服器的程式重新啟動過）：收音那一行自己有暫停、繼續收音、結束；是同一場就用上面的按鈕", async () => {
  const { env, rec } = await company();
  await coUp(env, { meeting_id: null, status: null });
  rec.set({ state: "recording", meeting_id: 7 });
  const pause = env.$("rec-pause"), end = env.$("rec-end");
  assert.equal(pause.textContent, "暫停");
  assert.equal(end.textContent, "結束這場錄音");
  assert.equal(env.$("rec-resume"), null);
  assert.equal(env.$("stop").disabled, true, "上面的「停止」用不了（沒有狀態）");
  assert.equal(env.$("pause").style.display, "none");
  // 收音程式每 0.2 秒通知一次音量：按鈕不能每次都換新的（不然按不到）
  rec.set({ level_db: -20 }); rec.set({ level_db: -25, unsent_sec: 0.4 });
  assert.equal(env.$("rec-pause"), pause);
  assert.equal(env.$("rec-end"), end);
  env.recLog.length = 0;
  pause.click();
  assert.deepEqual(env.recLog, [["pause"]]);
  await settle();
  assert.equal(env.$("rec-pause"), null);
  const resume = env.$("rec-resume");
  assert.equal(resume.textContent, "繼續收音");
  assert.equal(env.$("rec-end"), end, "暫停中也能結束");
  env.recLog.length = 0;
  resume.click();
  assert.deepEqual(env.recLog, [["tapResume"]]);                          // 同步：click() 回來之前就叫了
  assert.equal(env.$("rec-resume"), null);
  // 結束：先問；取消就不動
  env.answer = false;
  env.$("rec-end").click();
  assert.equal(env.confirms.length, 1);
  assert.ok(!env.recLog.some((x) => x[0] === "end"));
  env.answer = true;
  env.$("rec-end").click();
  assert.deepEqual(env.recLog.at(-1), ["end"]);
  assert.equal(env.$("rec-end"), null, "結束中：不用再按");
  assert.equal(env.calls("/api/stop").length + env.calls("/api/live").length, 0, "不經過伺服器的暫停、停止");
  // 畫面上就是這一場：收音那一行不放這幾個按鈕，用上面的「暫停」「停止」（照樣交給收音程式）
  rec.set({ state: "recording", meeting_id: 7 });
  assert.ok(env.$("rec-end"));
  env.ws().msg({ type: "snapshot", meeting_id: 7, segments: [], items: [], status: coStatus(), remote: { enabled: false } });
  await settle();
  for (const id of ["rec-pause", "rec-resume", "rec-end", "rec-check"]) assert.equal(env.$(id), null, id);
  assert.equal(env.$("stop").disabled, false);
  env.recLog.length = 0;
  env.$("pause").click();
  await settle();
  assert.deepEqual(env.recLog.map((x) => x[0]), ["pause"]);
  assert.equal(env.$("pause").textContent, "繼續收音");
  env.$("stop").click();
  assert.deepEqual(env.recLog.at(-1), ["end"]);
  assert.equal(env.calls("/api/stop").length, 0);
  // 別的分頁錄的那一場（這一頁沒有在錄）：按鈕照舊送給伺服器
  const other = await company();
  await coUp(other.env, { meeting_id: 9, status: coStatus() });
  for (const id of ["rec-pause", "rec-resume", "rec-end"]) assert.equal(other.env.$(id), null, id);
  assert.notEqual(other.env.$("rec-line").style.display, "block");
});

test("公司版：收音停了（重新整理過、麥克風被拔掉）一定有「繼續收音」，按下的當下就開麥克風；這一頁還在錄上一場時不能開新的", async () => {
  const { env, rec } = await company();
  await coUp(env, { meeting_id: 7, status: coStatus() });
  rec.set({ state: "needs_tap", meeting_id: 7, message: "上次的收音中斷了（頁面重新載入），請按「繼續收音」" });
  const b = env.$("rec-resume");
  assert.ok(b, "畫面上是同一場也要有");
  assert.ok(b.classList.contains("primary"));
  assert.equal(env.$("rec-pause"), null);
  assert.equal(env.$("rec-end"), null);
  assert.match(env.text("rec-line"), /^收音停了：上次的收音中斷了（頁面重新載入），請按「繼續收音」/);
  env.recLog.length = 0;
  b.click();
  assert.deepEqual(env.recLog, [["tapResume"]]);
  assert.ok(!env.recLog.some((x) => x[0] === "startMeeting"), "重新整理過也不會自己開始錄");
  // 畫面上沒有這一場（伺服器的程式重新啟動過），這一頁還在錄：按「開始會議」不會開新的
  const o = await company();
  await coUp(o.env, { meeting_id: null, status: null });
  for (const st of ["recording", "paused", "interrupted", "needs_tap", "ending"]) {
    o.rec.set({ state: st, meeting_id: 7 });
    o.env.recLog.length = 0;
    await Promise.all(o.env.$("live").click().results);
    assert.equal(o.env.text("error"), "這一頁還在錄上一場：請先按「結束這場錄音」", st);
    assert.deepEqual(o.env.recLog, [], st);
    assert.equal(o.env.$("live").disabled, false);
    o.env.run('showError("")');
  }
  o.rec.set({ state: "ended", meeting_id: 7 });
  await Promise.all(o.env.$("live").click().results);
  assert.deepEqual(o.env.recLog.map((x) => x[0]), ["startMeeting"], "上一場結束了就可以");
});

test("公司版：伺服器不收的先前錄音寫出來、問過才刪", async () => {
  const { env, rec } = await company();
  await coUp(env);
  const box = env.$("rec-refused");
  assert.notEqual(box.style.display, "block");
  rec.set({ refused_sec: 95, refused_detail: "那場會議已經刪除" });
  assert.equal(box.style.display, "block");
  assert.match(box.textContent, /^伺服器不收先前的錄音（那場會議已經刪除）：還有 2 分鐘的錄音留在這個瀏覽器，不會再送。/);
  const b = env.$("rec-discard");
  assert.equal(b.textContent, "刪除這些錄音");
  rec.set({ level_db: -20 });
  assert.equal(env.$("rec-discard"), b);
  env.answer = false;
  b.click();
  assert.equal(env.confirms.length, 1);
  assert.match(env.confirms[0], /刪了就找不回來/);
  assert.ok(!env.recLog.some((x) => x[0] === "discardRefused"));
  env.answer = true;
  b.click();
  assert.deepEqual(env.recLog.at(-1), ["discardRefused"]);
  assert.equal(box.style.display, "none");
});

test("公司版的暫停列和狀態列：寫的是這個瀏覽器、收音的分頁、伺服器；資料去向寫只送到公司的伺服器", async () => {
  const { env, rec } = await company();
  const remote = { state: "live", label: "", link: "slow", last_rx_ago: 5.2, behind_sec: 12, phone_unsent_sec: 75, phone_state: "needs_tap",
    device: "USB 麥克風", level_db: -30, wake_lock: false, idb_ok: false, gaps: 2, gap_sec: 14.4, uploaded_mb: 3.2,
    pending_cmd: { id: "c1", kind: "resume", state: "sent", text: "等收音的分頁按繼續收音", age: 2 }, acks_frozen: true, capture: {} };
  await coUp(env, { meeting_id: 7, status: coStatus({ remote, paused: true, paused_at: 60 }) });
  // 別的分頁錄的：請到那個分頁按
  assert.equal(env.text("paused"), "收音的分頁已暫停（從 01:00 起）：這段時間不會有逐字稿。請到收音的那個分頁按「繼續收音」。");
  const chips = env.$("status").children.map((c) => [c.textContent, c.className]);
  const find = (label) => chips.find(([t]) => t.startsWith(label + " "));
  assert.deepEqual(find("資料去向"), ["資料去向 只送到公司的伺服器（在伺服器上辨識，不分析）", "chip ok"]);
  assert.deepEqual(find("收音連線"), ["收音連線 慢，5 秒沒收到", "chip warn"]);
  assert.deepEqual(find("還沒送到伺服器"), ["還沒送到伺服器 1 分鐘", "chip warn"]);
  assert.deepEqual(find("聲音落後"), ["聲音落後 12 秒", "chip warn"]);
  assert.deepEqual(find("收音中斷"), ["收音中斷 2 次，共 14 秒", "chip warn"]);
  assert.ok(chips.some(([t]) => t === "瀏覽器收音 等你按「繼續收音」"));
  assert.ok(chips.some(([t]) => t === "瀏覽器收音 等收音的分頁按繼續收音"));
  assert.ok(chips.some(([t, c]) => t.startsWith("瀏覽器暫存 失效") && c === "chip bad"));
  assert.ok(chips.some(([t, c]) => t.startsWith("伺服器存錄音 出錯了") && c === "chip bad"));
  assert.ok(!chips.some(([t]) => /螢幕|金鑰/.test(t)), "沒有螢幕常亮的提醒、沒有金鑰");
  assert.equal(env.$("pause").title, "暫停時麥克風停止收音，這段時間不錄、不辨識；會議時間照走。按「繼續收音」接著錄");
  assert.doesNotMatch(cleanText(env), FORBIDDEN);
  // 就是這一頁錄的
  rec.set({ state: "paused", meeting_id: 7 });
  env.ws().msg({ type: "status", status: coStatus({ remote, paused: true, paused_at: 125 }) });
  await settle();
  assert.equal(env.text("paused"), "已暫停（從 02:05 起）：這段時間不錄音。按「繼續收音」接著錄，按「停止」結束這場會議。");
  assert.equal(env.$("pause").textContent, "繼續收音");
  // 檢視已結束的會議
  env.ws().msg({ type: "snapshot", meeting_id: 3, segments: [], items: [], view: true, status: { view: true, duration: 600, segments: 12, items: 0 },
    after: { meeting_id: 3, title: "週會", started_at: "", duration: 600, llm: "none", mode: "live" }, remote: { enabled: false } });
  await settle();
  const view = env.$("status").children.map((c) => c.textContent);
  assert.ok(view.includes("資料去向 檢視已結束的會議，不會送出"));
  assert.match(env.text("after-info"), /只做逐字稿$/);
  assert.doesNotMatch(cleanText(env), FORBIDDEN);
});

test("公司版看得到的字：沒有手機、電腦、Claude、Anthropic、Tailscale、Safari（各種狀態都看過一遍）", async () => {
  const { env, rec, pc } = await company({ noToken: true, pc: { list: MICS, perm: "granted" } });
  const check = (what) => {
    const m = FORBIDDEN.exec(cleanText(env));
    assert.equal(m, null, `${what}：看得到「${m && m[0]}」：${m ? cleanText(env).slice(Math.max(0, m.index - 40), m.index + 40) : ""}`);
  };
  check("還沒有通行碼");
  env.$("token-in").value = CO_TOKEN;
  env.$("token-save").click();
  await coUp(env);
  check("連上、還沒開會");
  env.$("terms-btn").click();
  check("專有名詞打開");
  await coUp(env, { meeting_id: 7, status: coStatus({ paused: true, paused_at: 30, remote: { link: "lost", last_rx_ago: 99, phone_state: "paused", phone_unsent_sec: 400 } }) });
  for (const st of ["starting", "recording", "paused", "interrupted", "needs_tap", "ending", "ended", "other_tab", "idle"]) {
    rec.set({ state: st, meeting_id: 7, unsent_sec: 30, link: "down", idb_warning: env.rec.opts.texts.IDB_FULL_DONE, pc_restarted: true, refused_sec: 20,
      refused_detail: "那場已經刪除", message: env.rec.opts.texts.REMOTE_RESUME, error: st === "idle" ? env.rec.opts.texts.MIC_DENIED : "" });
    check("收音狀態 " + st);
  }
  env.$("mark-btn").click();
  check("★ 之後");
  env.ws().shut(1006);
  check("斷線");
  pc.emit("problem", { kind: "switched", message: "原本選的麥克風不見了，改用「預設 - 桌上的麥克風」" });
  env.run("companyBadToken()");
  check("通行碼不對");
  // 換掉的每一句（收音程式用的）也都沒有
  for (const [k, v] of Object.entries(env.rec.opts.texts)) {
    const s = typeof v === "function" ? v(12) : v;
    assert.doesNotMatch(s, FORBIDDEN, k);
  }
  // 離開前的確認、結束前的確認、標記
  rec.set({ state: "recording", meeting_id: 7, unsent_sec: 30 });
  env.answer = false;
  env.win.dispatchEvent(mkEvent("popstate"));
  env.run("roomEnd()");
  rec.set({ state: "ending", meeting_id: 7 });
  env.run("roomEnd()");
  assert.ok(env.confirms.length >= 2);
  for (const c of env.confirms) assert.doesNotMatch(c, FORBIDDEN);
  assert.doesNotMatch(env.text("notice"), FORBIDDEN);
  assert.match(env.text("notice"), /這個瀏覽器正在把剩下的錄音送到伺服器/);
});

test("公司版：還在錄、還有錄音沒送到時離開這一頁會先問（說的是伺服器、這個瀏覽器）；★ 交給收音程式", async () => {
  const { env, rec } = await company();
  await coUp(env, { meeting_id: 7, status: coStatus() });
  rec.set({ state: "recording", meeting_id: 7, unsent_sec: 3 });
  await settle();
  const ev = mkEvent("beforeunload", { cancelable: true });
  env.win.dispatchEvent(ev);
  assert.equal(ev.defaultPrevented, true);
  env.answer = false;
  env.win.dispatchEvent(mkEvent("popstate"));
  assert.equal(env.confirms.at(-1), "還在錄音，或還有錄音沒送到伺服器。離開這一頁會停止收音（還沒送到的先留在這個瀏覽器）。確定要離開嗎？");
  env.$("mark-note").value = "這段要確認";
  env.$("mark-btn").click();
  assert.deepEqual(env.recLog.at(-1), ["mark", "這段要確認"]);
  assert.match(env.text("notice"), /^已標記 ★.*（送到伺服器後會出現在逐字稿）$/);
  assert.equal(env.calls("/api/mark").length, 0);
});

test("公司版：真的 recorder.js 和 pc-capture.js 在面板裡接得起來；收音程式的話換成這一頁的說法，換掉的鍵它都認得", async () => {
  const env = boot({ company: true, session: { "mt-token": CO_TOKEN } });
  env.loadRecorder(true);
  env.loadPc("real");
  await settle();
  assert.equal(typeof env.win.MTPcCapture.create, "function");
  assert.notEqual(env.run("pc"), null, "建立成功（PC_TEXTS 有收音程式不認得的鍵就會失敗）");
  assert.notEqual(env.run("rec"), null);
  assert.equal(env.text("error"), "");
  assert.equal(env.$("live").disabled, false);
  assert.equal(env.run("recState").state, "idle");
  assert.notEqual(env.$("rec-line").style.display, "block");
  assert.equal(env.sockets.length, 1);
  const R = env.win.MTRecorder;
  const denied = new Error("x"); denied.name = "NotAllowedError";
  assert.equal(R.captureError(denied), "瀏覽器沒有允許這個網頁用麥克風。請按網址列左邊的圖示 → 網站設定 → 麥克風 → 允許，然後重新整理這一頁");
  assert.notEqual(R.MSG.MIC_DENIED, R.captureError(denied), "R.MSG 還是原本那一份");
  const texts = env.run("PC_TEXTS");
  for (const k of Object.keys(texts)) assert.equal(typeof texts[k], typeof R.MSG[k], k);
  assert.deepEqual(Object.keys(texts).sort(), ["ENDED", "IDB_DONE", "IDB_FULL_DONE", "IDB_LOAD_FAIL", "MIC_BUSY", "MIC_DENIED", "MIC_NONE", "NO_NET_RESTART",
    "NO_NET_START", "OTHER_TAB", "PC_RESTARTED", "REFUSED_OLD", "REMOTE_ENDED", "REMOTE_RESUME", "idbFail", "idbFull"]);
  assert.equal(env.run("pc.env.uaVer"), "PC Edge 140");
  assert.equal(env.run("pc.env.label"), "");
  // 沒有麥克風可以問（假的瀏覽器）：按鈕還是「允許使用麥克風」，按了寫出原因
  assert.equal(env.$("mic-test").textContent, "允許使用麥克風");
  env.$("mic-test").click();
  await settle();
  assert.equal(env.$("mic-state").className, "srcnote bad");
  assert.ok(env.text("mic-state").length > 0);
  // 連線的計時器用的是 pc-capture 的時鐘：伺服器的訊息會帶動它
  await coUp(env);
  assert.equal(env.$("status").firstElementChild.textContent, "連線 正常");
  env.ws().shut(1006);
  await env.timers.advance(1100);
  assert.equal(env.sockets.length, 2);
});

test("公司版的檔案規則：index.html 裡沒有公司的旗標字樣（伺服器送出時才加）、沒有 blob:；收音程式只從同一個來源用網址載入", () => {
  for (const s of ["data-company", "data-record", "data-rec-cfg", "blob:", "type=\"password\""]) assert.ok(!HTML.includes(s), s);
  const pcjs = PC_CAPTURE_JS.split("\n").map((l) => l.replace(/\/\/.*$/, "")).join("\n");   // 說明文字不算
  assert.ok(!/blob:|createObjectURL|https?:\/\/|\bfetch\(["'`]|XMLHttpRequest|WebSocket/.test(pcjs), "pc-capture.js 不自己連網路、不用 blob:");
  assert.match(pcjs, /addModule\(WORKLET\)/);
  assert.match(pcjs, /const WORKLET = "\/rec-worklet\.js";/);
  for (const f of ["index.html", "pc-capture.js", "recorder.js"]) assert.ok(!fs.readFileSync(path.join(STATIC, f), "utf8").includes("\r"), f + " 是 LF");
});
module.exports = { boot, connected, liveStatus, settle, plain };
