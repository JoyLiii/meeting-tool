// 端到端測試用的手機（tests/test_room_e2e.py 從標準輸入驅動，不是 node --test 的單元測試）：
// 真的 recorder.js，經過真的 HTTP 連到真的伺服器（遠端連接埠）。麥克風、IndexedDB、Web Locks、螢幕常亮是假的，
// 時間是虛擬的：只有在沒有請求在路上時才往前走（網路在虛擬時間裡是瞬間的），每個請求帶著手機的時間（X-E2E-Now），
// 測試那邊的 Serve 用它推進伺服器的會議時間，兩邊的時間軸一致，跑起來不用真的等。
// 麥克風每 0.1 秒一塊、樣本值是自己的位置（1 + i % 32767，永遠不是 0），伺服器存下來的可以逐樣本比對。
// 協定：一行一個 JSON 指令（{op, ...}），每個指令回一行 JSON（{ok, ...} 或 {ok:false, error}）。不印別的東西到標準輸出。
"use strict";
const readline = require("readline");
const H = require("./helpers");

const R = H.loadRecorder();
const ORIGIN = process.env.E2E_ORIGIN || "https://pc.example.ts.net";
const PERIOD = 32767;
const BLOCK = 1600;

function realSleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
async function settle() { for (let i = 0; i < 12; i++) await new Promise((r) => setImmediate(r)); }

// ---------------------------------------------------------------- 虛擬時鐘：有請求在路上時不往前走
class VClock {
  constructor() {
    this.t = 100000;
    this.wall0 = 1.8e12;
    this.timers = [];
    this.nextId = 1;
    this.inflight = new Set();
  }
  now() { return this.t; }
  wall() { return this.wall0 + this.t; }
  setTimeout(fn, ms) {
    const id = this.nextId++;
    this.timers.push({ id: id, at: this.t + Math.max(0, Number(ms) || 0), fn: fn });
    return id;
  }
  clearTimeout(id) {
    const i = this.timers.findIndex((x) => x.id === id);
    if (i >= 0) this.timers.splice(i, 1);
  }
  track(p) {
    this.inflight.add(p);
    const done = () => this.inflight.delete(p);
    p.then(done, done);
    return p;
  }
  // 等路上的請求都回來（真的時間，最多 20 秒），promise 都跑完
  async quiet() {
    const deadline = Date.now() + 20000;
    for (;;) {
      await settle();
      if (!this.inflight.size) {
        await settle();
        if (!this.inflight.size) return;
        continue;
      }
      if (Date.now() > deadline) throw new Error("伺服器 20 秒沒有回應");
      await Promise.race([...this.inflight].map((p) => p.catch(() => {})).concat([realSleep(50)]));
    }
  }
  async advance(ms) {
    const end = this.t + ms;
    for (;;) {
      await this.quiet();
      let best = null;
      for (const x of this.timers) if (x.at <= end && (!best || x.at < best.at || (x.at === best.at && x.id < best.id))) best = x;
      if (!best) break;
      this.timers.splice(this.timers.indexOf(best), 1);
      if (best.at > this.t) this.t = best.at;
      try { best.fn(); } catch (e) { process.stderr.write("timer: " + (e && e.stack) + "\n"); }
    }
    this.t = end;
    await this.quiet();
  }
}

// ---------------------------------------------------------------- 狀態
const clock = new VClock();
const idb = new H.FakeIDB();
const lockShared = { holder: null };
let base = null;          // 伺服器的遠端連接埠，例如 http://127.0.0.1:50123
const net = { mode: "up" };   // up；down（送不出去）；drop（電腦收到了、回應掉了）；drop_start、drop_start_slow（開始會議送到了、回應掉了）；
                              // hang（電腦收到了、做完了，回應一直沒到：手機自己逾時）
const reqLog = [];        // 每個真的送到電腦的請求：{url, status, t, ...upload 回應的欄位}
const tokenCalls = [];    // getToken(force) 的 force
let tokenCache = null;
let rec = null;
let locks = null;
let gen = 0;              // 第幾個頁面（重新整理一次加一）
const recLog = [];        // 手機寫下的每一筆紀錄（建立時）
let audioIdx = 0;         // 紀錄裡的聲音樣本數（照建立的順序）
let recMismatch = 0;      // 紀錄裡的聲音和麥克風給的不一樣（照位置算）的筆數
const linkHist = [];
const stateHist = [];
const wsMsgs = [];
let ws = null;

function sample(i) { return 1 + (i % PERIOD); }

// 假麥克風：每 0.1 秒一塊（虛擬時間），只在 recorder 目前的收音開著、而且不是「開始中」時給
const mic = {
  n: 0, sessions: [], denyAuto: false, label: "iPhone 麥克風",
  start(opts, sink) {
    const sess = {
      opts: opts, sink: sink, stopped: false, readyDone: false, label: mic.label,
      ctxState: () => "running", resumeContext() {}, flush() { return Promise.resolve(); },
      stop() { sess.stopped = true; },
    };
    if (!opts.gesture && mic.denyAuto) sess.ready = new Promise(() => {});   // iOS 等使用者按
    else sess.ready = Promise.resolve({ label: mic.label, sampleRate: 48000 }).then((v) => { sess.readyDone = true; return v; });
    mic.sessions.push(sess);
    return sess;
  },
};

function pump() {
  clock.setTimeout(pump, 100);
  const s = mic.sessions[mic.sessions.length - 1];
  if (!s || s.stopped || !s.readyDone || !rec || rec.session !== s || rec.st.state === "starting") return;
  const pcm = new Int16Array(BLOCK);
  for (let i = 0; i < BLOCK; i++) pcm[i] = sample(mic.n + i);
  mic.n += BLOCK;
  s.sink.block({ pcm: pcm, rms: 0.5, zero: false });
}

// ---------------------------------------------------------------- 網路：真的 fetch，像 Safari 一樣帶 Origin
function phoneFetch(url, init) {
  init = init || {};
  const method = init.method || "GET";
  const mode = net.mode;
  const headers = Object.assign({}, init.headers || {}, { "X-E2E-Now": String(clock.t) });
  if (method !== "GET") headers.Origin = ORIGIN;
  const send = () => fetch(base + url, { method: method, headers: headers, body: init.body, signal: init.signal });
  if ((mode === "drop_start" || mode === "drop_start_slow") && url === "/api/live/start") {   // 送出去了、連線馬上斷掉
    net.mode = "up";
    const done = send().then((r) => r.text());
    // drop_start：電腦那邊馬上做完（虛擬時間等它）；drop_start_slow：電腦要做很久（載入辨識模型），時間照走
    if (mode === "drop_start") clock.track(done); else done.catch(() => {});
    return Promise.reject(new TypeError("Load failed"));
  }
  if (mode === "hang" && init.signal) {   // 電腦照常收到、做完（虛擬時間等它）；手機這邊一直等到自己的逾時（15 秒）才放棄
    const done = send().then(async (r) => {
      const text = await r.text();
      let json = null;
      try { json = JSON.parse(text); } catch (e) { json = null; }
      const entry = { url: url, status: r.status, t: clock.t, gen: gen, bytes: init.body ? init.body.length : 0, hung: true };
      if (json && typeof json === "object") for (const k of ["durable_seq", "next_seq", "state", "s_now", "starting"]) if (k in json) entry[k] = json[k];
      reqLog.push(entry);
    });
    clock.track(done.catch(() => {}));
    return new Promise((resolve, reject) => {
      const fail = () => reject(new DOMException("The operation was aborted.", "AbortError"));
      if (init.signal.aborted) fail(); else init.signal.addEventListener("abort", fail);
    });
  }
  const p = (async () => {
    if (mode === "down") throw new TypeError("Load failed");
    const r = await send();
    const text = await r.text();
    let json;
    try { json = JSON.parse(text); } catch (e) { json = undefined; }
    const entry = { url: url, status: r.status, t: clock.t, gen: gen, bytes: init.body ? init.body.length : 0 };
    if (json && typeof json === "object") {
      for (const k of ["durable_seq", "next_seq", "need_from", "state", "why", "s_now", "starting", "detail", "current"]) if (k in json) entry[k] = json[k];
      if (json.cmd) entry.cmd = json.cmd;
    }
    reqLog.push(entry);
    if (mode === "drop") throw new TypeError("Load failed");   // 電腦收到了，回應在路上掉了
    return { status: r.status, json: async () => { if (json === undefined) throw new SyntaxError("not json"); return json; } };
  })();
  return clock.track(p);
}

// UI 的 getToken：快取著，force 才重拿（GET /api/remote/token，要帶 X-Remote: 1）
async function getToken(force) {
  tokenCalls.push(!!force);
  if (!force && tokenCache) return tokenCache;
  const r = await phoneFetch("/api/remote/token", { method: "GET", headers: { "X-Remote": "1" } });
  if (r.status !== 200) throw new Error("拿不到通行碼：HTTP " + r.status);
  tokenCache = (await r.json()).token;
  return tokenCache;
}

const wake = {
  held: false, onchange: null, requests: 0, releases: 0,
  request() { this.requests++; this.held = true; return Promise.resolve(true); },
  release() { this.releases++; this.held = false; },
};

function newRecorder() {
  gen++;
  locks = H.fakeLocks(lockShared);
  const env = {
    clock: clock, fetch: phoneFetch, AbortController: AbortController,
    random: (n) => require("crypto").randomBytes(n),
    visible: () => true, capture: mic, wakeLock: wake, locks: locks,
    uaVer: "iPhone iOS 17.2 Safari 17.2", label: "iPhone",
  };
  const store = new R.IDBStore(idb, H.FakeKeyRange);
  const r = new R.Recorder({ env: env, store: store, getToken: getToken });
  const add = r.outbox.add.bind(r.outbox);
  r.outbox.add = (key, x, patch) => {
    const p = R.parseRecords(x.bytes)[0];
    const e = { gen: gen, type: x.type, seq: x.seq, epoch: x.epoch, s: x.s, n: x.n, reason: p.reason };
    if (x.type === R.TYPE.AUDIO) {
      e.idx = audioIdx;
      for (let i = 0; i < p.pcm.length; i++) if (p.pcm[i] !== sample(audioIdx + i)) { recMismatch++; break; }
      audioIdx += p.pcm.length;
    } else if (p.text != null) e.text = p.text;
    recLog.push(e);
    return add(key, x, patch);
  };
  let last = null;
  r.on((s) => {
    if (s.link !== (last && last.link)) linkHist.push(s.link);
    if (s.state !== (last && last.state)) stateHist.push(s.state);
    last = s;
  });
  return r;
}

// 等一個 promise（期間讓虛擬時間往前走）
async function waitFor(p, maxMs) {
  let done = false, val, err;
  p.then((v) => { done = true; val = v; }, (e) => { done = true; err = e; });
  for (let t = 0; !done && t < maxMs; t += 100) await clock.advance(100);
  if (!done) throw new Error("等不到結果（" + maxMs + " 毫秒）");
  if (err) throw err;
  return val;
}

function snapshot() {
  const s = rec ? rec.getState() : null;
  const up = rec ? rec.uploader.streams.map((x) => ({ key: x.key, sendFrom: x.sendFrom, current: x.current, stopped: x.stopped, holdFrom: x.holdFrom })) : [];
  const pending = rec ? [...rec.outbox.streams.values()].map((x) => ({ key: x.meta.key, n: x.recs.length, first: x.recs.length ? x.recs[0].seq : null })) : [];
  return {
    t: clock.t, state: s, uploader: up, pending: pending, lock_held: locks ? locks.held() : false, wake_held: wake.held,
    mic_n: mic.n, audio_idx: audioIdx, rec_mismatch: recMismatch, idb_records: idb.rows("records").length,
    idb_streams: idb.rows("streams").length, tokens: tokenCalls.slice(), link_hist: linkHist.slice(), state_hist: stateHist.slice(),
    seq: rec ? rec.seq : null, epoch: rec ? rec.epoch : null, rec_len: rec ? rec.recLen : null, held: rec ? !!rec.held : null,
    ws_msgs: wsMsgs.slice(),
  };
}

// ---------------------------------------------------------------- 指令
const ops = {
  async setup(c) {
    base = c.base;
    clock.setTimeout(pump, 100);
    rec = newRecorder();
    await waitFor(rec.init(), 60000);
    return {};
  },
  async base(c) { base = c.base; return {}; },
  async net(c) { net.mode = c.mode; return {}; },
  async idb(c) { idb.broken = !!c.broken; return {}; },
  async mic(c) { if ("deny_auto" in c) mic.denyAuto = !!c.deny_auto; return {}; },
  async token(c) { if ("cache" in c) tokenCache = c.cache; return {}; },
  // 在使用者按下去的事件裡（同步）開始會議；wait=false 時不等結果（之後用 until 看）
  async start(c) {
    const p = rec.startMeeting(Object.assign({
      title: "e2e", language: "zh", glossary: null, analysis: "none", pins: [], project: null, screen_send: false, terms: [],
      label: "iPhone",
    }, c.params || {}));
    if (c.wait === false) { p.catch(() => {}); return {}; }
    try { return { result: await waitFor(p, c.max_ms || 200000) }; } catch (e) { return { error: String(e && e.message || e) }; }
  },
  async play(c) { await clock.advance(c.ms); return {}; },
  async call(c) {
    let v = rec[c.method].apply(rec, c.args || []);
    if (v && typeof v.then === "function") v = await waitFor(v, c.max_ms || 60000);
    return { value: v === undefined ? null : v };
  },
  // 一步 100 毫秒（虛擬），每步讓真的時間走一點（伺服器寫硬碟、確認），直到狀態對了
  async until(c) {
    const want = c.state;
    const ok = () => {
      const s = rec.getState();
      if (want && s.state !== want) return false;
      if (c.unsent0 && (s.unsent_sec !== 0 || rec.recLen !== 0 || rec.held)) return false;
      if (c.acked && rec.outbox.pending(rec.key).length) return false;
      if (c.drained && (rec.uploader.streams.length || rec.outbox.streams.size || idb.rows("streams").length)) return false;
      return true;
    };
    const max = c.max_ms || 60000;
    for (let t = 0; t <= max; t += 100) {
      if (ok()) return { met: true, waited: t };
      await clock.advance(100);
      await realSleep(c.sleep == null ? 3 : c.sleep);
    }
    return { met: ok(), waited: max };
  },
  // 重新整理：舊的頁面 pagehide、卸載（分頁鎖跟著放掉），新的頁面用同一個 IndexedDB 接回
  async reload(c) {
    rec.lifecycle("pagehide");
    await clock.quiet();
    rec.destroy();
    lockShared.holder = null;
    if (!c.keep_token) tokenCache = null;   // 新的頁面：UI 重新拿通行碼
    if (c.idb_ok) idb.broken = false;       // 重新整理之後 IndexedDB 又能用了（內容是失效前的）
    rec = newRecorder();
    await waitFor(rec.init(), 60000);
    return {};
  },
  async ws(c) {
    if (c.on) {
      const url = base.replace(/^http/, "ws") + "/ws";
      const tok = await getToken(false);
      ws = new WebSocket(url);
      await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = () => reject(new Error("WebSocket 連不上")); });
      ws.send(tok);
      ws.onmessage = (e) => {
        let m;
        try { m = JSON.parse(e.data); } catch (err) { return; }
        wsMsgs.push(m.type || "?");
        if (m.type === "room_cmd" && rec) rec.handleCommand(m);
      };
    } else if (ws) { ws.close(); ws = null; }
    return {};
  },
  async state() { return {}; },
  async log() { return { records: recLog, requests: reqLog }; },
  async exit() { setImmediate(() => process.exit(0)); return {}; },
};

const rl = readline.createInterface({ input: process.stdin });
let chain = Promise.resolve();
rl.on("line", (line) => {
  chain = chain.then(async () => {
    let c;
    try { c = JSON.parse(line); } catch (e) { return; }
    let out;
    try {
      const v = await ops[c.op](c);
      out = Object.assign({ ok: true }, v, c.op === "log" ? {} : { snap: snapshot() });
    } catch (e) {
      out = { ok: false, error: String(e && e.stack || e), snap: rec ? snapshot() : null };
    }
    process.stdout.write(JSON.stringify(out) + "\n");
  });
});
rl.on("close", () => process.exit(0));
