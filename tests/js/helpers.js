// node 測試共用的假物件：假時鐘、假 fetch、假的電腦（照協定收紀錄）、假麥克風、假 IndexedDB。
// 都不碰網路、不碰真的麥克風。
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.resolve(__dirname, "..", "..");
const STATIC = path.join(ROOT, "meeting_tool", "static");

// MT_RECORDER_JS：換成別的 recorder.js（拿掉某個修正的副本），確認測試在沒有修正時會失敗
function loadRecorder() {
  return require(process.env.MT_RECORDER_JS ? path.resolve(process.env.MT_RECORDER_JS) : path.join(STATIC, "recorder.js"));
}

// rec-worklet.js 在 vm 的沙盒裡跑（和 AudioWorkletGlobalScope 一樣只有自己的全域）
function loadWorklet(extra) {
  const code = fs.readFileSync(path.join(STATIC, "rec-worklet.js"), "utf8");
  const sandbox = Object.assign({}, extra || {});
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox, { filename: "rec-worklet.js" });
  return sandbox;
}

// 讓已經排好的 promise、setImmediate 都跑完
async function settle(rounds) {
  for (let i = 0; i < (rounds || 12); i++) await new Promise((r) => setImmediate(r));
}

class FakeClock {
  constructor(start) {
    this.t = start == null ? 50000 : start;
    this.wallOffset = 1.8e12;
    this.timers = [];
    this.nextId = 1;
  }
  now() { return this.t; }
  wall() { return this.wallOffset + this.t; }
  setTimeout(fn, ms) {
    const id = this.nextId++;
    this.timers.push({ id: id, at: this.t + Math.max(0, Number(ms) || 0), fn: fn });
    return id;
  }
  clearTimeout(id) {
    const i = this.timers.findIndex((x) => x.id === id);
    if (i >= 0) this.timers.splice(i, 1);
  }
  async advance(ms) {
    const end = this.t + ms;
    for (let guard = 0; guard < 1e6; guard++) {
      await settle();
      let best = null;
      for (const x of this.timers) if (x.at <= end && (!best || x.at < best.at || (x.at === best.at && x.id < best.id))) best = x;
      if (!best) break;
      this.timers.splice(this.timers.indexOf(best), 1);
      if (best.at > this.t) this.t = best.at;
      best.fn();
    }
    this.t = end;
    await settle();
  }
}

const HANG = Symbol("hang");

// 假 fetch：handler(req) 回 {status, json}、HANG（只有逾時中止才會結束）、Error（網路錯誤）或 promise
function makeFetch(handler) {
  const calls = [];
  const fn = (url, init) => {
    init = init || {};
    const req = { url: url, method: init.method || "GET", headers: init.headers || {}, body: init.body, signal: init.signal };
    calls.push(req);
    return new Promise((resolve, reject) => {
      const onAbort = () => { const e = new Error("The operation was aborted."); e.name = "AbortError"; reject(e); };
      if (req.signal) {
        if (req.signal.aborted) { onAbort(); return; }
        req.signal.addEventListener("abort", onAbort);
      }
      Promise.resolve().then(() => handler(req)).then((r) => {
        if (r === HANG) return;
        if (r instanceof Error) { reject(r); return; }
        resolve({
          status: r.status == null ? 200 : r.status,
          json: async () => { if (r.json === undefined) throw new SyntaxError("not json"); return r.json; },
        });
      }, reject);
    });
  };
  fn.calls = calls;
  return fn;
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((a, b) => { resolve = a; reject = b; });
  return { promise: promise, resolve: resolve, reject: reject };
}

// 假的電腦：照協定收紀錄（照 seq 順序、去重、缺號要求重送），收下就算寫進硬碟（autoDurable）。
// durableLag > 0：像真的 room.py，回應時只確認收到 durableLag 毫秒以上的（寫硬碟、fsync 比回應晚）
class RoomServer {
  constructor(clock, R) {
    this.clock = clock;
    this.R = R;
    this.recs = [];
    this.next = 0;
    this.durable = -1;
    this.autoDurable = true;
    this.durableLag = 0;
    this.recvAt = [];
    this.state = "live";
    this.cmds = [];
    this.started = null;
    this.startCalls = [];
    this.startReplies = [];
    this.stateCalls = [];
    this.uploads = [];
    this.down = false;
    this.meetingId = 42;
    this.current = true;
    this.streamId = null;
    this.override = null;
  }
  sNow() { return this.started == null ? 0 : Math.round((this.clock.now() - this.started) * 16); }
  _advance() {
    if (!this.durableLag) return;
    const now = this.clock.now();
    while (this.durable + 1 < this.next && now - this.recvAt[this.durable + 1] >= this.durableLag) this.durable++;
  }
  handle(req) {
    if (this.override) {
      const r = this.override(req);
      if (r !== undefined) return r;
    }
    if (this.down) return new TypeError("Load failed");
    if (req.url === "/api/live/start") {
      const body = JSON.parse(req.body);
      this.startCalls.push({ body: body, headers: req.headers });
      if (this.streamId && this.streamId !== body.room.stream_id) return { status: 409, json: { detail: "會議進行中" } };
      this.streamId = body.room.stream_id;
      if (this.started == null) this.started = this.clock.now();
      // 和 room.py 的 start_info 一樣：第一次是 0，同一個 stream_id 重送時是現在的位置
      const json = { meeting_id: this.meetingId, t0: 1000.5, s_now: this.sNow() };
      this.startReplies.push(json);
      return { status: 200, json: json };
    }
    if (req.url === "/api/room/upload") {
      this.uploads.push(req);
      if (req.headers["X-Stream"] !== this.streamId) return { status: 409, json: { detail: "已改由別台收音" } };
      const recs = req.body && req.body.length ? this.R.parseRecords(req.body) : [];
      this._advance();
      let need = null;
      for (const r of recs) {
        if (r.seq < this.next) continue;
        if (r.seq > this.next) { need = this.next; break; }
        this.recs.push(r);
        this.recvAt[r.seq] = this.clock.now();
        this.next++;
      }
      if (this.autoDurable && !this.durableLag) this.durable = this.next - 1;
      const cmd = this.cmds.length ? this.cmds.shift() : null;
      return {
        status: 200,
        json: { durable_seq: this.durable, next_seq: this.next, need_from: need, state: this.state, cmd: cmd, s_now: this.sNow(), t0: 1000.5 },
      };
    }
    if (req.url === "/api/room/state") {
      this.stateCalls.push(req);
      this._advance();
      const mine = req.headers["X-Stream"] === this.streamId;
      if (!mine) return { status: 403, json: { detail: "這個收音串流不是這台電腦開的會議" } };   // 和 server.py 的 room_stream 一樣
      return {
        status: 200,
        json: {
          current: this.current, meeting_id: this.meetingId, t0: 1000.5, s_now: this.sNow(),
          durable_seq: this.durable, next_seq: this.next, state: this.state,
        },
      };
    }
    return { status: 404, json: { detail: "沒有這個網址" } };
  }
  byType(t) { return this.recs.filter((r) => r.type === t); }
}

// 假麥克風：測試自己用 sess.sink.block(...) 餵 0.1 秒的區塊
class FakeCapture {
  constructor() {
    this.sessions = [];
    this.failNext = null;
    this.hangNext = false;
    this.ctx = "running";
    this.label = "iPhone 麥克風";
  }
  get last() { return this.sessions[this.sessions.length - 1] || null; }
  start(opts, sink) {
    const cap = this;
    const sess = {
      opts: opts, sink: sink, stopped: false, flushes: 0, resumes: 0, stallResumes: 0, partial: null, label: this.label,
      ctxState: () => cap.ctx,
      resumeContext(stall) { sess.resumes++; if (stall) sess.stallResumes++; },
      flush() {
        sess.flushes++;
        if (sess.partial) { const p = sess.partial; sess.partial = null; sink.block(p); }
        return Promise.resolve();
      },
      stop() { sess.stopped = true; },
    };
    if (this.failNext) { const e = this.failNext; this.failNext = null; sess.ready = Promise.reject(e); }
    else if (this.hangNext) { this.hangNext = false; sess.ready = new Promise(() => {}); }
    else sess.ready = Promise.resolve({ label: this.label, sampleRate: 48000 });
    this.sessions.push(sess);
    return sess;
  }
}

function mkBlock(value, n) {
  n = n || 1600;
  const pcm = new Int16Array(n).fill(value);
  return { pcm: pcm, rms: Math.abs(value) / 32768, zero: value === 0 };
}

// ---------------------------------------------------------------- 假 IndexedDB（只做 recorder.js 用到的部分）
function cmpKey(a, b) {
  const rank = (x) => (Array.isArray(x) ? 2 : typeof x === "string" ? 1 : 0);
  const ra = rank(a), rb = rank(b);
  if (ra !== rb) return ra - rb;
  if (ra === 2) {
    for (let i = 0; i < Math.min(a.length, b.length); i++) {
      const c = cmpKey(a[i], b[i]);
      if (c) return c;
    }
    return a.length - b.length;
  }
  return a < b ? -1 : a > b ? 1 : 0;
}

class FakeIDB {
  constructor() {
    this.dbs = new Map();
    this.broken = false;     // transaction() 直接丟錯（iOS：Connection to Indexed Database server lost）
    this.failTx = false;     // transaction 失敗（onerror）
    this.hang = false;       // transaction 永遠不完成
    this.failOpen = false;
    this.txCount = 0;
    this.txHook = null;      // (stores, mode) → "hang" | "fail" | "quota" | undefined：只讓某些 transaction 卡住或失敗
    this.getAllCounts = [];  // 每次 getAll 要幾筆（看是不是分批讀）
  }
  open(name, version) {
    const req = { result: null, error: null, onsuccess: null, onerror: null, onupgradeneeded: null, onblocked: null };
    setImmediate(() => {
      if (this.failOpen) { req.error = new Error("open failed"); if (req.onerror) req.onerror(); return; }
      let data = this.dbs.get(name);
      if (!data) { data = { version: 0, stores: new Map() }; this.dbs.set(name, data); }
      req.result = new FakeDB(this, data);
      if (version > data.version) { data.version = version; if (req.onupgradeneeded) req.onupgradeneeded(); }
      if (req.onsuccess) req.onsuccess();
    });
    return req;
  }
  rows(store) {
    const data = this.dbs.get("mt-rec");
    return data && data.stores.get(store) ? data.stores.get(store).rows.map((r) => r.v) : [];
  }
}

class FakeDB {
  constructor(idb, data) {
    this.idb = idb;
    this.data = data;
    this.onclose = null;
    this.onversionchange = null;
    this.objectStoreNames = { contains: (n) => data.stores.has(n) };
  }
  createObjectStore(name, opts) { this.data.stores.set(name, { keyPath: opts.keyPath, rows: [] }); }
  close() {}
  transaction(names, mode) {
    const idb = this.idb, data = this.data;
    if (idb.broken) {
      const e = new Error("Connection to Indexed Database server lost. Refresh the page to try again");
      e.name = "UnknownError";
      throw e;
    }
    idb.txCount++;
    names = Array.isArray(names) ? names : [names];
    const tx = { oncomplete: null, onerror: null, onabort: null, error: null };
    const ops = [];
    tx.objectStore = (n) => {
      const st = data.stores.get(n);
      if (!st || names.indexOf(n) < 0) throw new Error("NotFoundError: " + n);
      const keyOf = (v) => (Array.isArray(st.keyPath) ? st.keyPath.map((k) => v[k]) : v[st.keyPath]);
      const mk = (fn) => { const r = { result: undefined }; ops.push(() => { r.result = fn(); }); return r; };
      const inRange = (k, q) => {
        if (q && typeof q === "object" && !Array.isArray(q) && ("lower" in q || "upper" in q)) {
          if (q.lower !== undefined) { const c = cmpKey(k, q.lower); if (c < 0 || (c === 0 && q.lowerOpen)) return false; }
          if (q.upper !== undefined) { const c = cmpKey(k, q.upper); if (c > 0 || (c === 0 && q.upperOpen)) return false; }
          return true;
        }
        return cmpKey(k, q) === 0;
      };
      return {
        put(v) {
          if (mode !== "readwrite") throw new Error("ReadOnlyError");
          const val = structuredClone(v);
          return mk(() => {
            const k = keyOf(val);
            const i = st.rows.findIndex((r) => cmpKey(r.k, k) === 0);
            if (i >= 0) st.rows[i] = { k: k, v: val };
            else { st.rows.push({ k: k, v: val }); st.rows.sort((a, b) => cmpKey(a.k, b.k)); }
            return k;
          });
        },
        delete(q) {
          if (mode !== "readwrite") throw new Error("ReadOnlyError");
          return mk(() => { st.rows = st.rows.filter((r) => !inRange(r.k, q)); });
        },
        getAll(q, count) {
          idb.getAllCounts.push(count);
          return mk(() => {
            let rows = q === undefined || q === null ? st.rows : st.rows.filter((r) => inRange(r.k, q));
            if (count) rows = rows.slice(0, count);
            return rows.map((r) => structuredClone(r.v));
          });
        },
      };
    };
    const how = idb.txHook ? idb.txHook(names, mode) : undefined;
    setImmediate(() => {
      if (idb.hang || how === "hang") return;
      if (idb.failTx || how === "fail") { tx.error = new Error("tx failed"); if (tx.onerror) tx.onerror(); return; }
      if (how === "quota") {   // 手機的儲存空間滿了
        tx.error = new Error("The quota has been exceeded.");
        tx.error.name = "QuotaExceededError";
        if (tx.onabort) tx.onabort();
        return;
      }
      for (const op of ops) op();
      if (tx.oncomplete) tx.oncomplete();
    });
    return tx;
  }
}

const FakeKeyRange = {
  bound: (lower, upper) => ({ lower: lower, upper: upper }),
  lowerBound: (lower, open) => ({ lower: lower, lowerOpen: !!open }),
};

// 一個分頁一把的假 Web Locks（只有 acquire/release）
function fakeLocks(shared) {
  shared = shared || { holder: null };
  const me = {};
  return {
    shared: shared,
    acquire: () => {
      if (shared.holder && shared.holder !== me) return Promise.resolve(false);
      shared.holder = me;
      return Promise.resolve(true);
    },
    release: () => { if (shared.holder === me) shared.holder = null; },
    held: () => shared.holder === me,
  };
}

// 組一套：假時鐘、假電腦、假麥克風、假 IndexedDB、Recorder
function rig(o) {
  o = o || {};
  const R = loadRecorder();
  const clock = o.clock || new FakeClock();
  const idb = o.idb || new FakeIDB();
  const server = o.server || new RoomServer(clock, R);
  const cap = new FakeCapture();
  const fetch = makeFetch((req) => server.handle(req));
  let visible = true;
  const wake = {
    held: false, onchange: null, requests: 0, releases: 0,
    request() { this.requests++; this.held = true; return Promise.resolve(true); },
    release() { this.releases++; this.held = false; },
  };
  const locks = o.locks === undefined ? fakeLocks(o.lockShared) : o.locks;
  let rnd = o.seed || 1;
  const env = {
    clock: clock, fetch: fetch, AbortController: AbortController,
    random: (n) => { const b = new Uint8Array(n); for (let i = 0; i < n; i++) { rnd = (rnd * 1103515245 + 12345) >>> 0; b[i] = rnd >>> 24; } return b; },
    visible: () => visible, capture: cap, wakeLock: wake, locks: locks,
    uaVer: "iPhone iOS 17.2 Safari 17.2", label: "iPhone",
  };
  const tokens = [];
  const getToken = async (force) => { tokens.push(!!force); return force ? "tok2" : "tok1"; };
  const store = o.noStore ? null : new R.IDBStore(idb, FakeKeyRange);
  const rec = new R.Recorder({ env: env, store: store, getToken: getToken });
  const r = { R, clock, idb, server, cap, fetch, wake, locks, env, rec, tokens, setVisible: (v) => { visible = v; } };
  return r;
}

// 等一個 promise 完成，期間讓假時鐘往前走
async function until(r, p, maxMs) {
  let done = false, val, err;
  p.then((v) => { done = true; val = v; }, (e) => { done = true; err = e; });
  for (let t = 0; !done && t < (maxMs || 400000); t += 10) await r.clock.advance(10);
  if (!done) throw new Error("promise 沒有完成");
  if (err) throw err;
  return val;
}

// 每 100 毫秒餵一塊（目前的麥克風 session）
async function play(r, ms, value) {
  for (let t = 0; t < ms; t += 100) {
    await r.clock.advance(100);
    const s = r.cap.last;
    if (s && !s.stopped) s.sink.block(mkBlock(value == null ? 1000 : value));
  }
}

async function startRec(r, params) {
  const p = r.rec.startMeeting(params || { title: "測試" });
  return until(r, p);
}

module.exports = {
  ROOT, STATIC, loadRecorder, loadWorklet, settle, FakeClock, HANG, makeFetch, deferred, RoomServer, FakeCapture,
  mkBlock, FakeIDB, FakeKeyRange, fakeLocks, rig, until, play, startRec, cmpKey,
};
