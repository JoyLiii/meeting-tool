// 瀏覽器那一層（假的 window）：按下的當下同步呼叫的順序、換成內建麥克風、worklet 的訊息、Web Locks、螢幕常亮
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { loadRecorder, settle } = require("./helpers");

const R = loadRecorder();

function fakeWindow(opts) {
  opts = opts || {};
  const log = [];
  const posted = [];
  const nodes = [];
  function mkTrack(label, id) {
    return { label: label, kind: "audio", muted: false, stopped: false, onmute: null, onunmute: null, onended: null,
      stop() { this.stopped = true; }, getSettings: () => ({ deviceId: id }) };
  }
  const tracks = { airpods: mkTrack("AirPods Pro", "bt"), builtin: mkTrack("iPhone 麥克風", "mic") };
  const gum = [];
  const ctxs = [];
  const net = { online: true };
  class FakeCtx {
    constructor() { log.push("ctx"); ctxs.push(this); this.state = opts.ctxState || "suspended"; this.sampleRate = 48000; this.destination = { name: "dest" };
      this.onstatechange = null;
      this.currentTime = 0;
      // rec-worklet.js 不快取：離線時載不到
      this.audioWorklet = { addModule: (u) => { log.push("addModule " + u); return net.online ? Promise.resolve() : Promise.reject(new TypeError("Load failed")); } }; }
    resume() { log.push("resume"); if (this.state !== "interrupted" || !opts.stuckInterrupted) this.state = "running"; return Promise.resolve(); }
    suspend() { log.push("suspend"); this.state = "suspended"; return Promise.resolve(); }
    close() { log.push("close"); this.state = "closed"; return Promise.resolve(); }
    createMediaStreamSource(s) { log.push("source " + s.id); return { connect: (n) => log.push("connect source"), disconnect: () => log.push("disconnect source") }; }
  }
  class FakeNode {
    constructor(ctx, name, o) {
      log.push("node " + name);
      this.opts = o;
      this.port = { onmessage: null, postMessage: (m) => {
        posted.push(m);
        if (m.cmd === "flush") setImmediate(() => { this.port.onmessage({ data: { pcm: new Int16Array(300), rms: 0, zero: true } }); this.port.onmessage({ data: { flushed: true } }); });
      } };
      nodes.push(this);
    }
    connect(d) { log.push("connect node " + d.name); }
    disconnect() { log.push("disconnect node"); }
  }
  const win = {
    AudioContext: FakeCtx,
    AudioWorkletNode: FakeNode,
    navigator: {
      userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) Version/17.2 Mobile/15E148 Safari/604.1",
      maxTouchPoints: 5,
      mediaDevices: {
        getUserMedia: (c) => {
          gum.push(c);
          log.push("gum");
          const t = c.audio.deviceId ? tracks.builtin : (opts.firstBuiltIn ? tracks.builtin : tracks.airpods);
          return Promise.resolve({ id: t.label, getAudioTracks: () => [t], getTracks: () => [t] });
        },
        enumerateDevices: async () => [
          { kind: "audioinput", label: "AirPods Pro", deviceId: "bt" },
          { kind: "audioinput", label: "iPhone 麥克風", deviceId: "mic" },
          { kind: "audiooutput", label: "喇叭", deviceId: "o" },
        ],
      },
    },
    setTimeout: (f, ms) => setTimeout(f, ms),
    clearTimeout: (t) => clearTimeout(t),
  };
  return { win, log, posted, nodes, tracks, gum, ctxs, net };
}

test("按下的當下（同步）：建立並 resume AudioContext、呼叫 getUserMedia、載入 worklet；之後才換成內建麥克風", async () => {
  const f = fakeWindow();
  const cap = R.browserCapture(f.win);
  const blocks = [], events = [];
  const sess = cap.start({ agc: true, gesture: true }, { block: (b) => blocks.push(b), event: (k, i) => events.push([k, i]) });
  assert.deepEqual(f.log.slice(0, 4), ["ctx", "resume", "gum", "addModule /rec-worklet.js"], "還沒有任何 await 就都呼叫了");
  assert.deepEqual(f.gum[0], { audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  const info = await sess.ready;
  assert.equal(info.label, "iPhone 麥克風");
  assert.equal(f.gum[1].audio.deviceId.exact, "mic", "接著 AirPods 時換成內建麥克風");
  assert.equal(f.gum[1].audio.echoCancellation, true);
  assert.equal(f.tracks.airpods.stopped, true);
  assert.ok(f.log.includes("node mt-rec"));
  assert.ok(f.log.includes("connect node dest"), "接到 destination，Safari 才會一直跑 process");
  const node = f.nodes[0];
  node.port.onmessage({ data: { pcm: new Int16Array(1600), rms: 0.1, zero: false } });
  assert.equal(blocks.length, 1);
  f.tracks.builtin.onmute();
  assert.deepEqual(events.pop(), ["muted", undefined]);
  await sess.flush();
  assert.deepEqual(f.posted, [{ cmd: "flush" }]);
  assert.equal(blocks.length, 2, "flush 交回最後不滿 0.1 秒的");
  sess.stop();
  assert.equal(f.tracks.builtin.stopped, true);
  assert.ok(f.log.includes("disconnect node"));
  // 第二次（例如暫停後繼續）沿用同一個 AudioContext、不重載 worklet
  const sess2 = cap.start({ agc: false, gesture: true }, { block() {}, event() {} });
  await sess2.ready;
  assert.equal(f.log.filter((x) => x === "ctx").length, 1);
  assert.equal(f.log.filter((x) => x.startsWith("addModule")).length, 1);
  assert.equal(f.gum[2].audio.autoGainControl, false);
  sess2.stop();
});

test("已經是內建麥克風就不換；AudioContext 卡在 interrupted（來電後）時，按下去重建一個", async () => {
  const f = fakeWindow({ firstBuiltIn: true });
  const cap = R.browserCapture(f.win);
  const s1 = cap.start({ agc: true, gesture: true }, { block() {}, event() {} });
  await s1.ready;
  assert.equal(f.gum.length, 1);
  s1.stop();
  f.ctxs[0].state = "interrupted";   // 來電把 AudioContext 卡住
  const s2 = cap.start({ agc: true, gesture: false }, { block() {}, event() {} });
  await s2.ready;
  s2.stop();
  assert.equal(f.ctxs.length, 1, "沒有使用者操作時沿用（只能試 resume）");
  f.ctxs[0].state = "interrupted";
  const s3 = cap.start({ agc: true, gesture: true }, { block() {}, event() {} });
  assert.equal(f.ctxs.length, 2, "使用者按下去時重建");
  assert.equal(f.ctxs[1].state, "running");
  await s3.ready;
  assert.equal(f.ctxs[0].state, "closed", "新的可以用了才關掉舊的");
  assert.equal(f.log.filter((x) => x.startsWith("addModule")).length, 2, "新的 AudioContext 要重新載入 worklet");
  s3.stop();
});

test("來電後 AudioContext 卡在 interrupted、而且沒有網路：新的載不到 worklet 時退回舊的（按下去時也 resume 過），照樣收音", async () => {
  const f = fakeWindow({ firstBuiltIn: true });
  const cap = R.browserCapture(f.win);
  const s1 = cap.start({ agc: true, gesture: true }, { block() {}, event() {} });
  await s1.ready;
  s1.stop();
  f.ctxs[0].state = "interrupted";
  f.net.online = false;
  const blocks = [];
  const s2 = cap.start({ agc: true, gesture: true }, { block: (b) => blocks.push(b), event() {} });
  assert.equal(f.ctxs.length, 2);
  const info = await s2.ready;
  assert.equal(info.label, "iPhone 麥克風");
  assert.equal(f.ctxs[1].state, "closed", "載不到 worklet 的新 AudioContext 關掉");
  assert.equal(f.ctxs[0].state, "running", "舊的在按下去時 resume 了");
  assert.equal(s2.ctxState(), "running");
  f.nodes[f.nodes.length - 1].port.onmessage({ data: { pcm: new Int16Array(1600), rms: 0.1, zero: false } });
  assert.equal(blocks.length, 1);
  s2.stop();

  // 第一次就離線（沒有可以退回的）：錯誤標成網路問題，recorder 顯示「沒有網路」而不是「拿不到麥克風」
  const g = fakeWindow({ firstBuiltIn: true });
  g.net.online = false;
  const s3 = R.browserCapture(g.win).start({ agc: true, gesture: true }, { block() {}, event() {} });
  await assert.rejects(s3.ready, (e) => e.network === true && e.message.startsWith(R.MSG.NO_NET_RESTART));
  assert.equal(g.tracks.builtin.stopped, true, "麥克風關掉");
});

test("AudioContext 顯示 running 卻停住（currentTime 不走，WebKit 263627）：看門狗先 suspend 再 resume；按繼續收音時換新的", async () => {
  const f = fakeWindow({ firstBuiltIn: true });
  const cap = R.browserCapture(f.win);
  const s1 = cap.start({ agc: true, gesture: true }, { block() {}, event() {} });
  await s1.ready;
  const c0 = f.ctxs[0];
  c0.currentTime = 2.0;
  f.nodes[0].port.onmessage({ data: { pcm: new Int16Array(1600), rms: 0.1, zero: false } });
  c0.currentTime = 3.5;                // 還在走：只是主執行緒忙，不動它
  s1.resumeContext(true);
  assert.equal(f.log.includes("suspend"), false);
  f.nodes[0].port.onmessage({ data: { pcm: new Int16Array(1600), rms: 0.1, zero: false } });
  s1.resumeContext(true);              // currentTime 停在 3.5：停住了
  await settle();
  assert.deepEqual(f.log.slice(-2), ["suspend", "resume"]);
  assert.equal(c0.state, "running");
  s1.stop();
  // 按「繼續收音」：換一個新的 AudioContext（recorder 傳 fresh，或這一層自己看到停住過）
  const s2 = cap.start({ agc: true, gesture: true }, { block() {}, event() {} });
  assert.equal(f.ctxs.length, 2);
  await s2.ready;
  assert.equal(c0.state, "closed");
  s2.stop();
  const s3 = cap.start({ agc: true, gesture: true, fresh: true }, { block() {}, event() {} });
  assert.equal(f.ctxs.length, 3, "recorder 說上一段是停住的：也換新的");
  await s3.ready;
  s3.stop();
  const s4 = cap.start({ agc: true, gesture: true }, { block() {}, event() {} });
  assert.equal(f.ctxs.length, 3, "一般的繼續沿用");
  await s4.ready;
  s4.stop();
});

test("沒有 AudioWorklet 或 getUserMedia 的瀏覽器：開始時直接丟錯（recorder 會顯示拿不到麥克風）", () => {
  const f = fakeWindow();
  delete f.win.AudioWorkletNode;
  assert.throws(() => R.browserCapture(f.win).start({ gesture: true }, { block() {}, event() {} }), /不能在網頁上收音/);
});

test("Web Locks：拿到的分頁一直拿著，別的分頁 ifAvailable 拿不到；放掉之後別的分頁就能拿", async () => {
  const held = new Set();
  const L = {
    request(name, opts, cb) {
      assert.equal(opts.ifAvailable, true);
      if (held.has(name)) return Promise.resolve(cb(null));
      held.add(name);
      return Promise.resolve(cb({ name: name })).then(() => { held.delete(name); });
    },
    query: async () => ({ held: [...held].map((n) => ({ name: n })) }),
  };
  const a = R.browserLocks({ navigator: { locks: L } });
  const b = R.browserLocks({ navigator: { locks: L } });
  const [x, y] = await Promise.all([a.acquire(), a.acquire()]);
  assert.equal(x && y, true, "同一個分頁同時要兩次都算拿到");
  assert.equal(await b.acquire(), false);
  assert.equal(await b.othersHold(), true);
  assert.equal(await a.othersHold(), false);
  a.release();
  await settle();
  assert.equal(await b.acquire(), true);
  assert.equal(R.browserLocks({ navigator: {} }), null, "沒有 Web Locks 就不擋");
});

test("螢幕常亮：要得到就記著，系統放掉時通知；沒有這個功能回 null", async () => {
  let listener = null;
  const sentinel = { released: false, addEventListener: (ev, fn) => { listener = fn; }, release: async () => { sentinel.released = true; } };
  const w = R.browserWakeLock({ navigator: { wakeLock: { request: async (t) => { assert.equal(t, "screen"); return sentinel; } } } });
  const changes = [];
  w.onchange = (v) => changes.push(v);
  assert.equal(await w.request(), true);
  listener();
  assert.deepEqual(changes, [false]);
  const denied = R.browserWakeLock({ navigator: { wakeLock: { request: async () => { throw new Error("NotAllowedError"); } } } });
  assert.equal(await denied.request(), false);
  assert.equal(R.browserWakeLock({ navigator: {} }), null);
});

test("window.MTRecorder：一般的 <script> 載入後掛在 window 上", () => {
  const fs = require("fs");
  const vm = require("vm");
  const path = require("path");
  const code = fs.readFileSync(path.join(__dirname, "..", "..", "meeting_tool", "static", "recorder.js"), "utf8");
  const win = { TextEncoder: TextEncoder };
  win.window = win;
  vm.createContext(win);
  vm.runInContext(code, win);
  assert.equal(typeof win.MTRecorder.create, "function");
  assert.equal(typeof win.MTRecorder.Recorder, "function");
  assert.equal(win.MTRecorder.MSG.LOADING, "載入辨識模型中，還沒開始錄");
});
