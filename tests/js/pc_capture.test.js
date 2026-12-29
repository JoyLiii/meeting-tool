// 公司版的瀏覽器收音（pc-capture.js）：用假的 window（AudioContext、mediaDevices、AudioWorkletNode、MessageChannel）跑，
// 不開瀏覽器、不碰真的麥克風。看的是：分頁被蓋住（計時器不跑）時上傳照樣往前走；選哪一支麥克風就用哪一支，
// 不見了改用系統預設的；全是 0 的聲音不當成中斷；44100 Hz 的電腦也照樣是 16 kHz、每 0.1 秒一塊。
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("path");
const H = require("./helpers");
const { settle, mkBlock } = H;

// MT_PC_CAPTURE_JS：換成別的 pc-capture.js（拿掉某個做法的副本），確認測試在沒有那個做法時會失敗
const PC = require(process.env.MT_PC_CAPTURE_JS ? path.resolve(process.env.MT_PC_CAPTURE_JS) : path.join(H.STATIC, "pc-capture.js"));
const R = H.loadRecorder();

const EDGE = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0";
const CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36";

function domErr(name, message) { const e = new Error(message || name); e.name = name; return e; }

// 假的瀏覽器。o.throttled：真的 setTimeout 一個都不會到（分頁被蓋住最糟的情況）；o.noChannel：沒有 MessageChannel
function world(o) {
  o = o || {};
  const w = {
    t: 1000, wall: 1.8e12, timers: [], nextTimer: 1, fired: 0, throttled: !!o.throttled, channels: 0, posts: 0,
    gum: [], ctxs: [], nodes: [], tracks: [], fetches: [],
    present: new Map([["default", "預設 - 桌上的麥克風"], ["usb1", "USB 麥克風"], ["hs1", "Headset 耳機麥克風"]]),
    extra: [], failModule: false, gumError: null, autoFlush: true, sampleRate: o.sampleRate || 48000, permission: o.permission,
    labels: o.labels !== false, makeNode: null,
  };
  const listeners = (list) => ({
    list: list,
    addEventListener(type, fn) { list.push({ type: type, fn: fn }); },
    removeEventListener(type, fn) { const i = list.findIndex((l) => l.type === type && l.fn === fn); if (i >= 0) list.splice(i, 1); },
  });
  w.fire = (target, type) => { for (const l of target.list.slice()) if (l.type === type) l.fn({ type: type }); };
  const winL = listeners([]), docL = listeners([]), mdL = listeners([]);
  w.winL = winL; w.docL = docL; w.mdL = mdL;

  class FakeAC {
    constructor() {
      this.state = "suspended"; this.sampleRate = w.sampleRate; this.closed = false; this.modules = []; this.resumes = 0;
      this.onstatechange = null; this.destination = { kind: "dest" };
      const me = this;
      this.audioWorklet = { addModule(url) { me.modules.push(url); return w.failModule ? Promise.reject(new TypeError("Failed to fetch")) : Promise.resolve(); } };
      w.ctxs.push(this);
    }
    _set(s) { this.state = s; if (this.onstatechange) this.onstatechange({}); }
    resume() { this.resumes++; if (this.state === "suspended") this._set("running"); return Promise.resolve(); }
    close() { this.closed = true; this.state = "closed"; return Promise.resolve(); }
    createMediaStreamSource(stream) { return { kind: "src", ctx: this, stream: stream, to: null, disc: false, connect(n) { this.to = n; }, disconnect() { this.disc = true; } }; }
    createGain() {
      return { kind: "gain", ctx: this, channelCount: 2, channelCountMode: "max", channelInterpretation: "discrete", to: null, disc: false,
        connect(n) { this.to = n; }, disconnect() { this.disc = true; } };
    }
  }
  class FakeNode {
    constructor(ctx, name, opts) {
      this.ctx = ctx; this.name = name; this.opts = opts; this.posted = []; this.to = null; this.disc = false;
      const me = this;
      this.port = { onmessage: null, postMessage(m) {
        me.posted.push(m);
        if (m && m.cmd === "flush" && w.autoFlush) setImmediate(() => me.emit({ flushed: true }));
      } };
      w.nodes.push(this);
      if (w.makeNode) w.makeNode(this);
    }
    connect(n) { this.to = n; }
    disconnect() { this.disc = true; }
    emit(d) { if (this.port.onmessage) this.port.onmessage({ data: d }); }
  }
  class FakeMC {
    constructor() {
      w.channels++;
      const mc = this;
      this.port1 = { onmessage: null };
      // 訊息不是計時器：分頁被蓋住也照樣送到（這裡用 setImmediate）
      this.port2 = { postMessage(x) { w.posts++; setImmediate(() => { if (mc.port1.onmessage) mc.port1.onmessage({ data: x }); }); } };
    }
  }
  w.mkStream = (label) => {
    const track = { kind: "audio", label: label, stopped: false, onended: null, onmute: null, onunmute: null, stop() { this.stopped = true; } };
    w.tracks.push(track);
    return { track: track, getTracks: () => [track], getAudioTracks: () => [track] };
  };
  const md = Object.assign(mdL, {
    getUserMedia(c) {
      w.gum.push(JSON.parse(JSON.stringify(c)));
      if (w.gumError) return Promise.reject(w.gumError);
      const id = c.audio.deviceId && c.audio.deviceId.exact;
      if (id && !w.present.has(id)) return Promise.reject(domErr(w.goneName || "OverconstrainedError"));
      if (!id && !w.present.has("default")) return Promise.reject(domErr("NotFoundError", "Requested device not found"));
      return Promise.resolve(w.mkStream(w.present.get(id || "default")));
    },
    enumerateDevices() {
      const list = [];
      for (const [id, label] of w.present) list.push({ kind: "audioinput", deviceId: w.labels ? id : "", label: w.labels ? label : "" });
      return Promise.resolve(list.concat(w.extra));
    },
  });
  const store = new Map(Object.entries(o.storage || {}));
  w.store = store;
  w.doc = Object.assign(docL, { visibilityState: "visible" });
  w.win = Object.assign(winL, {
    performance: { now: () => w.t },
    Date: { now: () => w.wall + w.t },
    setTimeout(fn, ms) { const id = w.nextTimer++; w.timers.push({ id: id, at: w.t + Math.max(0, Number(ms) || 0), fn: fn }); return id; },
    clearTimeout(id) { const i = w.timers.findIndex((x) => x.id === id); if (i >= 0) w.timers.splice(i, 1); },
    navigator: { userAgent: o.ua || EDGE, mediaDevices: o.noMedia ? undefined : md },
    document: w.doc,
    localStorage: { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => { store.set(k, String(v)); }, removeItem: (k) => { store.delete(k); } },
    AudioContext: FakeAC, AudioWorkletNode: FakeNode,
    fetch(u, i) { w.fetches.push([u, i]); return Promise.resolve({ status: 200, json: async () => ({}) }); },
  });
  if (!o.noChannel) w.win.MessageChannel = FakeMC;
  if (w.permission !== undefined) {
    w.win.navigator.permissions = { query(q) {
      w.asked = q;
      return w.permission instanceof Error ? Promise.reject(w.permission) : Promise.resolve({ state: w.permission });
    } };
  }
  // 時間往前走；真的計時器只有在沒被拖慢時才會到
  w.advance = async (ms) => {
    const end = w.t + ms;
    for (let guard = 0; guard < 1e5; guard++) {
      await settle();
      if (w.throttled) break;
      let best = null;
      for (const x of w.timers) if (x.at <= end && (!best || x.at < best.at || (x.at === best.at && x.id < best.id))) best = x;
      if (!best) break;
      w.timers.splice(w.timers.indexOf(best), 1);
      if (best.at > w.t) w.t = best.at;
      w.fired++;
      best.fn();
    }
    w.t = end;
    await settle();
  };
  return w;
}

function make(o, config) {
  const w = world(o);
  const pc = PC.create({ window: w.win, config: config });
  return { w, pc };
}
function sinkOf() {
  const s = { blocks: [], events: [] };
  s.block = (b) => s.blocks.push(b);
  s.event = (kind, info) => s.events.push(info === undefined ? [kind] : [kind, info]);
  return s;
}
async function open(pc, opts, sink) {
  sink = sink || sinkOf();
  const sess = pc.env.capture.start(opts || { gesture: true }, sink);
  const info = await sess.ready;
  return { sess, sink, info };
}
const last = (a) => a[a.length - 1];

// ================================================================ 計時器（PumpClock）
test("PumpClock：到期的計時器在 pump() 時跑，各一次、照到期的先後；一個出錯不影響其他的", () => {
  const { w, pc } = make({ throttled: true });
  const c = pc.env.clock, order = [];
  c.setTimeout(() => order.push("b"), 200);
  c.setTimeout(() => order.push("a"), 100);
  c.setTimeout(() => { order.push("boom"); throw new Error("計時器裡的錯"); }, 150);
  c.setTimeout(() => order.push("late"), 5000);
  const same1 = c.setTimeout(() => order.push("same1"), 300), same2 = c.setTimeout(() => order.push("same2"), 300);
  assert.ok(same2 > same1);
  pc.pump();
  assert.deepEqual(order, [], "還沒到期");
  w.t += 300;
  pc.pump();
  assert.deepEqual(order, ["a", "boom", "b", "same1", "same2"]);
  pc.pump(); pc.pump();
  assert.equal(order.length, 5, "每個只跑一次");
  assert.equal(c.pending(), 1);
  w.t += 5000;
  pc.pump();
  assert.equal(last(order), "late");
  assert.equal(w.fired, 0, "真的計時器一個都沒到");
  assert.equal(w.timers.length, 0, "跑過的，備用的真計時器也取消了");
  assert.equal(c.now(), w.t);
  assert.equal(c.wall(), w.wall + w.t);
});

test("PumpClock：計時器裡再呼叫 pump()、再排新的計時器，都在同一輪跑完；被前一個取消的不跑", () => {
  const { w, pc } = make({ throttled: true });
  const c = pc.env.clock, order = [];
  let victim = 0;
  c.setTimeout(() => {
    order.push("first");
    pc.pump();                                          // 重入：不會把後面的先跑掉，也不會跑兩次
    c.setTimeout(() => order.push("chained"), 0);
    c.clearTimeout(victim);
  }, 100);
  victim = c.setTimeout(() => order.push("victim"), 100);
  c.setTimeout(() => order.push("second"), 100);
  w.t += 100;
  pc.pump();
  assert.deepEqual(order, ["first", "second", "chained"]);
});

test("PumpClock：延遲 0 的靠 MessageChannel 跑（不是計時器，不會被拖慢）；有延遲的不會提早跑", async () => {
  const { w, pc } = make({ throttled: true });
  const c = pc.env.clock, order = [];
  assert.equal(w.channels, 1);
  c.setTimeout(() => order.push("zero"), 0);
  c.setTimeout(() => order.push("half"), 500);
  assert.deepEqual(order, [], "不是同步跑");
  await settle();
  assert.deepEqual(order, ["zero"]);
  assert.equal(w.fired, 0);
  w.t += 500;
  await settle();
  assert.deepEqual(order, ["zero"], "沒有東西帶動時，有延遲的要等");
  c.setTimeout(() => order.push("zero2"), 0);          // 之後任何一個延遲 0 的（上傳排下一筆）也會帶到到期的
  await settle();
  assert.deepEqual(order, ["zero", "half", "zero2"]);
});

test("PumpClock：真的計時器是備用（沒有別的東西帶動時也會到）；clearTimeout 之後不跑", async () => {
  const { w, pc } = make({ noChannel: true });
  const c = pc.env.clock, order = [];
  assert.equal(w.channels, 0);
  c.setTimeout(() => order.push("a"), 100);
  const id = c.setTimeout(() => order.push("cleared"), 100);
  c.setTimeout(() => order.push("zero"), 0);            // 沒有 MessageChannel：延遲 0 的也靠真的計時器
  assert.equal(w.timers.length, 3);
  c.clearTimeout(id);
  c.clearTimeout(id);
  c.clearTimeout(99999);
  assert.equal(w.timers.length, 2, "真的計時器也取消了");
  await w.advance(100);
  assert.deepEqual(order, ["zero", "a"]);
  assert.equal(c.pending(), 0);
  // 兩個時鐘差一點（真的計時器到了、performance.now 還差一點）：照樣跑，不會就這樣漏掉
  c.setTimeout(() => order.push("skew"), 100);
  const real = w.timers[0];
  w.timers.length = 0;
  w.t += 99;
  real.fn();
  assert.equal(last(order), "skew");
});

test("設定 pump: false：用瀏覽器原本的計時器（關掉這個對策的開關）", async () => {
  const { w, pc } = make({ throttled: true }, { pump: false });
  const c = pc.env.clock, order = [];
  assert.equal(w.channels, 0);
  assert.equal(c.pump, undefined);
  const id = c.setTimeout(() => order.push("x"), 0);
  assert.equal(w.timers.length, 1);
  assert.equal(w.timers[0].id, id);
  pc.pump();
  await settle();
  assert.deepEqual(order, [], "pump() 不做事：只有真的計時器會跑");
  c.clearTimeout(id);
  assert.equal(w.timers.length, 0);
  assert.equal(c.now(), w.t);
  assert.equal(pc.config.pump, false);
});

test("設定：缺的、型別不對的、不是正數的都用預設值；不認得的鍵不理會", () => {
  assert.deepEqual(PC.normConfig(null), PC.DEFAULTS);
  assert.deepEqual(PC.normConfig("x"), PC.DEFAULTS);
  assert.deepEqual(PC.DEFAULTS, { pump: true, honor_visibility: false, echo_cancellation: false, noise_suppression: false, auto_gain: true,
    silent_warn_sec: 3, ws_ping_sec: 1, ws_silent_sec: 15 });
  const c = PC.normConfig({ pump: "no", honor_visibility: true, auto_gain: false, silent_warn_sec: 0, ws_ping_sec: "2", ws_silent_sec: 30, other: 1 });
  assert.deepEqual(c, Object.assign({}, PC.DEFAULTS, { honor_visibility: true, auto_gain: false, ws_silent_sec: 30 }));
  assert.ok(Object.isFrozen(PC.DEFAULTS));
});

// ================================================================ env 的其他成員
test("env：只換掉 capture、clock、visible、listen、label、uaVer、fetch；label 是空的；沒有 prefetch", () => {
  const { pc } = make();
  assert.deepEqual(Object.keys(pc.env).sort(), ["capture", "clock", "fetch", "label", "listen", "uaVer", "visible"]);
  assert.equal(pc.env.label, "");
  assert.equal(pc.env.uaVer, "PC Edge 140");
  assert.equal(pc.env.capture.prefetch, undefined);
  assert.equal(make({ ua: CHROME }).pc.env.uaVer, "PC Chrome 139");
  assert.equal(PC.uaVersion("Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0"), "PC Firefox 130");
  assert.equal(PC.uaVersion(""), "PC 瀏覽器");
  assert.ok(PC.uaVersion("Chrome/" + "9".repeat(200)).length <= 60);
});

test("env.visible：預設一直當成看得到（分頁被蓋住也自己恢復）；honor_visibility 才照瀏覽器說的", () => {
  const a = make();
  a.w.doc.visibilityState = "hidden";
  assert.equal(a.pc.env.visible(), true);
  const b = make({}, { honor_visibility: true });
  assert.equal(b.pc.env.visible(), true);
  b.w.doc.visibilityState = "hidden";
  assert.equal(b.pc.env.visible(), false);
});

test("env.listen：分頁被蓋住、回來、離開、網路恢復都轉給收音程式（hidden 也要：之後漏的那段才寫得出原因）", () => {
  const { w, pc } = make();
  const got = [];
  pc.env.listen({ lifecycle: (k) => got.push(k) });
  w.doc.visibilityState = "hidden"; w.fire(w.docL, "visibilitychange");
  w.doc.visibilityState = "visible"; w.fire(w.docL, "visibilitychange");
  w.fire(w.winL, "pagehide"); w.fire(w.winL, "pageshow"); w.fire(w.winL, "online");
  assert.deepEqual(got, ["hidden", "visible", "pagehide", "visible", "online"]);
});

test("env.fetch：照樣交給瀏覽器的 fetch；回應到了之後，到期的計時器馬上跑（不等真的計時器）", async () => {
  const { w, pc } = make({ throttled: true });
  const order = [];
  const init = { method: "POST" };
  const p = pc.env.fetch("/api/room/upload", init);
  assert.deepEqual(w.fetches, [["/api/room/upload", init]]);
  pc.env.clock.setTimeout(() => order.push("due"), 50);
  w.t += 50;
  assert.equal((await p).status, 200);
  await settle();
  assert.deepEqual(order, ["due"]);
  // 失敗的請求也一樣（重試的計時器才排得到）
  w.win.fetch = () => Promise.reject(new TypeError("Failed to fetch"));
  const q = pc.env.fetch("/x");
  pc.env.clock.setTimeout(() => order.push("after-fail"), 10);
  w.t += 10;
  await assert.rejects(q, TypeError);
  await settle();
  assert.deepEqual(order, ["due", "after-fail"]);
});

// ================================================================ 開麥克風
test("開麥克風：選哪一支就用哪一支（exact），處理照設定；不看名稱猜內建還是外接；單聲道的混音點接到收音程式", async () => {
  const { w, pc } = make();
  await pc.devices();
  pc.select("hs1");                                                        // 名稱像耳機也照用：手機的規則這裡沒有
  const { sess, info } = await open(pc, { gesture: true, ext: true, agc: false });
  assert.deepEqual(w.gum, [{ audio: { channelCount: { ideal: 1 }, echoCancellation: false, noiseSuppression: false, autoGainControl: true,
    deviceId: { exact: "hs1" } } }]);
  assert.deepEqual(info, { label: "Headset 耳機麥克風", sampleRate: 48000, external: false });
  assert.equal(w.ctxs.length, 1);
  const ctx = w.ctxs[0], node = w.nodes[0];
  assert.deepEqual(ctx.modules, ["/rec-worklet.js"], "收音程式用網址載入（公司版的 CSP 不允許 blob:）");
  assert.equal(ctx.state, "running");
  assert.equal(node.name, "mt-rec");
  assert.deepEqual(node.opts, { numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1] });
  const src = sess.sources[0].node, bus = src.to;
  assert.equal(sess.sources.length, 1);
  assert.equal(sess.sources[0].kind, "mic");
  assert.equal(src.kind, "src");
  assert.equal(bus.kind, "gain");
  assert.deepEqual([bus.channelCount, bus.channelCountMode, bus.channelInterpretation], [1, "explicit", "speakers"]);
  assert.equal(bus.to, node);
  assert.equal(node.to, ctx.destination);
  assert.equal(sess.ctxState(), "running");
  for (const k of ["ready", "stop", "flush", "resumeContext", "ctxState"]) assert.ok(k in sess, k);
  // 系統預設的：不帶 deviceId；設定改了就照設定
  const b = make({}, { echo_cancellation: true, noise_suppression: true, auto_gain: false });
  await open(b.pc);
  assert.deepEqual(b.w.gum, [{ audio: { channelCount: { ideal: 1 }, echoCancellation: true, noiseSuppression: true, autoGainControl: false } }]);
});

test("AudioContext 整個頁面只有一個：停了再開、試音再開會都用同一個，收音程式只載入一次；stop 不關它", async () => {
  const { w, pc } = make();
  const a = await open(pc);
  a.sess.stop();
  assert.equal(w.tracks[0].stopped, true);
  assert.equal(w.nodes[0].disc, true);
  assert.equal(w.ctxs[0].closed, false);
  a.sess.stop();                                                           // 再停一次不出錯
  w.nodes[0].emit(mkBlock(500));
  assert.equal(a.sink.blocks.length, 0, "停了之後的聲音不收");
  const b = await open(pc, { gesture: false });
  assert.equal(w.ctxs.length, 1);
  assert.deepEqual(w.ctxs[0].modules, ["/rec-worklet.js"]);
  assert.equal(w.nodes[1].ctx, w.ctxs[0]);
  // 只有 fresh（沒有使用者操作）不換新的
  b.sess.stop();
  await open(pc, { gesture: false, fresh: true });
  assert.equal(w.ctxs.length, 1);
  // 被關掉了（closed）就建新的
  w.ctxs[0].close();
  await open(pc, { gesture: false });
  assert.equal(w.ctxs.length, 2);
  assert.deepEqual(w.ctxs[1].modules, ["/rec-worklet.js"]);
});

test("聲音：每一塊都交給收音程式，zero 一律是 false；全是 0 超過設定的秒數只提醒（silent），有聲音就解除", async () => {
  const { w, pc } = make({}, { silent_warn_sec: 2 });
  const problems = [], levels = [];
  pc.on("problem", (p) => problems.push(p));
  pc.on("level", (l) => levels.push(l));
  const { sink } = await open(pc);
  const node = w.nodes[0];
  const feed = (v) => { w.t += 100; node.emit(mkBlock(v)); };
  for (let i = 0; i < 5; i++) feed(1000);
  for (let i = 0; i < 19; i++) feed(0);
  assert.deepEqual(problems, [], "1.9 秒：還不提醒");
  feed(0);
  assert.deepEqual(problems, [{ kind: "silent", message: "麥克風沒有聲音（是不是按到靜音？）" }]);
  for (let i = 0; i < 30; i++) feed(0);
  assert.equal(problems.length, 1, "只提醒一次");
  assert.equal(last(levels).silent, true);
  assert.equal(last(levels).db, -100);
  feed(2000);
  assert.deepEqual(problems[1], { kind: "silent_end", message: "" });
  assert.equal(last(levels).silent, false);
  assert.equal(sink.blocks.length, 56, "靜音的也照錄：時間軸不斷");
  assert.ok(sink.blocks.every((b) => b.zero === false), "zero 一律 false：手機的「2 秒全是 0 就中斷」在這裡不會發生");
  assert.ok(sink.blocks.every((b) => b.pcm.length === 1600));
  assert.equal(sink.blocks[5].rms, 0);
  assert.deepEqual(sink.events, []);
  // 短的靜音不算
  for (let i = 0; i < 10; i++) feed(0);
  feed(100);
  for (let i = 0; i < 10; i++) feed(0);
  assert.equal(problems.length, 2);
});

test("音量：最多 0.1 秒通知一次，-60 dB 到 0 dB；停止收音時歸零", async () => {
  const { w, pc } = make();
  const levels = [];
  const off = pc.on("level", (l) => levels.push(l));
  const { sess } = await open(pc);
  const node = w.nodes[0];
  for (let i = 0; i < 5; i++) node.emit(mkBlock(3277));                    // 同一個 0.1 秒內來了 5 塊
  assert.equal(levels.length, 1);
  assert.deepEqual(levels[0], { db: -20, silent: false });
  w.t += 100;
  node.emit(mkBlock(32768 / 2));
  assert.equal(levels.length, 2);
  assert.equal(levels[1].db, -6);
  sess.stop();
  assert.deepEqual(last(levels), { db: -100, silent: false });
  off();
  const n = levels.length;
  await open(pc);
  w.t += 100;
  w.nodes[1].emit(mkBlock(1000));
  assert.equal(levels.length, n, "on() 回傳的函式可以取消");
  assert.throws(() => pc.on("nope", () => {}), /沒有這種事件/);
});

test("收音程式的每一則訊息都帶動計時器：分頁被蓋住時，上傳和看門狗靠聲音往前走", async () => {
  const { w, pc } = make({ throttled: true });
  const order = [];
  await open(pc);
  pc.env.clock.setTimeout(() => order.push("tick"), 250);
  for (let i = 0; i < 2; i++) { w.t += 100; w.nodes[0].emit(mkBlock(1000)); }
  assert.deepEqual(order, []);
  w.t += 100; w.nodes[0].emit(mkBlock(1000));
  assert.deepEqual(order, ["tick"]);
  assert.equal(w.fired, 0);
});

test("事件：麥克風被拔掉（ended）、AudioContext 狀態轉給收音程式；靜音、取消靜音不轉", async () => {
  const { w, pc } = make();
  const { sess, sink } = await open(pc);
  const track = w.tracks[0];
  assert.equal(track.onmute, null);
  assert.equal(track.onunmute, null);
  w.ctxs[0]._set("suspended");
  assert.deepEqual(sink.events, [["ctxstate", "suspended"]]);
  sess.resumeContext(true);                                                // stall 參數用不到：就是 resume
  assert.equal(sess.ctxState(), "running");
  assert.deepEqual(last(sink.events), ["ctxstate", "running"]);
  track.onended();
  assert.deepEqual(last(sink.events), ["ended"]);
  sess.stop();
  const n = sink.events.length;
  track.onended(); w.ctxs[0]._set("suspended");
  assert.equal(sink.events.length, n, "停了之後不再通知");
});

test("選的麥克風不見了（第一次開就不見）：改用系統預設的，告訴收音程式和畫面；不讓會議停在這裡", async () => {
  const saved = JSON.stringify({ deviceId: "gone9", label: "昨天那支" });
  for (const name of ["OverconstrainedError", "NotFoundError"]) {
    const { w, pc } = make({ storage: { "pc-mic": saved } });
    w.goneName = name;
    const problems = [];
    pc.on("problem", (p) => problems.push(p));
    assert.deepEqual(pc.selected(), { deviceId: "gone9", label: "昨天那支" });
    const { sink, info } = await open(pc);
    assert.equal(w.gum.length, 2, name);
    assert.deepEqual(w.gum[0].audio.deviceId, { exact: "gone9" });
    assert.ok(!("deviceId" in w.gum[1].audio), "第二次不指定：系統預設的");
    assert.equal(info.label, "預設 - 桌上的麥克風");
    assert.deepEqual(sink.events, [["device", "預設 - 桌上的麥克風"]]);
    assert.deepEqual(problems, [{ kind: "switched", message: "原本選的麥克風不見了，改用「預設 - 桌上的麥克風」" }]);
    assert.deepEqual(pc.selected(), { deviceId: "", label: "" });
    assert.equal(JSON.parse(w.store.get("pc-mic")).deviceId, "gone9", "記住的不改：接回來就再用它");
  }
});

test("選的麥克風開會中被拔掉：重開時改用系統預設的；接回來再開就用回原本那支", async () => {
  const { w, pc } = make();
  await pc.devices();
  pc.select("usb1");
  const problems = [];
  pc.on("problem", (p) => problems.push(p));
  const a = await open(pc);
  assert.equal(a.info.label, "USB 麥克風");
  assert.deepEqual(a.sink.events, []);
  w.present.delete("usb1");
  w.tracks[0].onended();
  assert.deepEqual(a.sink.events, [["ended"]]);
  a.sess.stop();
  const b = await open(pc, { gesture: false });                            // 收音程式自己重開的那一次
  assert.equal(b.info.label, "預設 - 桌上的麥克風");
  assert.deepEqual(b.sink.events, [["device", "預設 - 桌上的麥克風"]]);
  assert.equal(problems.length, 1);
  assert.equal(problems[0].kind, "switched");
  b.sess.stop();
  w.present.set("usb1", "USB 麥克風");
  const c = await open(pc, { gesture: true });
  assert.equal(c.info.label, "USB 麥克風");
  assert.deepEqual(c.sink.events, []);
  assert.deepEqual(last(problems), { kind: "none", message: "" });
  assert.deepEqual(pc.selected(), { deviceId: "usb1", label: "USB 麥克風" });
});

test("連系統預設的也開不了：ready 帶著那個錯誤失敗（收音程式換成看得懂的話）；被拒絕的不重試", async () => {
  const a = make({ storage: { "pc-mic": JSON.stringify({ deviceId: "gone9", label: "x" }) } });
  a.w.present.clear();
  const sa = a.pc.env.capture.start({ gesture: true }, sinkOf());
  const ea = await sa.ready.then(() => null, (e) => e);
  assert.equal(ea.name, "NotFoundError");
  assert.equal(a.w.gum.length, 2);
  assert.equal(R.captureError(ea), R.MSG.MIC_NONE);
  // 瀏覽器不允許：原本的錯誤原封不動，不再試系統預設的
  const b = make({ storage: { "pc-mic": JSON.stringify({ deviceId: "usb1", label: "USB 麥克風" }) } });
  b.w.gumError = domErr("NotAllowedError", "Permission denied");
  const sb = b.pc.env.capture.start({ gesture: true }, sinkOf());
  await assert.rejects(sb.ready, (e) => e === b.w.gumError);
  assert.equal(b.w.gum.length, 1);
  assert.equal(R.captureError(b.w.gumError), R.MSG.MIC_DENIED);
  // 之後允許了：再開就好（同一個 AudioContext）
  b.w.gumError = null;
  const ok = await open(b.pc);
  assert.equal(ok.info.label, "USB 麥克風");
  assert.equal(b.w.ctxs.length, 1);
});

test("收音卡住之後按「繼續收音」（gesture＋fresh）：換新的 AudioContext，新的可以用了才關舊的", async () => {
  const { w, pc } = make();
  const a = await open(pc);
  a.sess.stop();
  const sess = pc.env.capture.start({ gesture: true, fresh: true }, sinkOf());
  assert.equal(w.ctxs.length, 2, "在按下去的當下就建好");
  assert.equal(w.ctxs[0].closed, false, "新的還沒確定能用：舊的先留著");
  await sess.ready;
  assert.equal(w.ctxs[0].closed, true);
  assert.equal(w.ctxs[1].closed, false);
  assert.deepEqual(w.ctxs[1].modules, ["/rec-worklet.js"]);
  assert.equal(last(w.nodes).ctx, w.ctxs[1]);
  assert.equal(sess.ctxState(), "running");
  // 之後照常用新的那一個
  sess.stop();
  await open(pc);
  assert.equal(w.ctxs.length, 2);
  assert.equal(last(w.nodes).ctx, w.ctxs[1]);
});

test("換新的 AudioContext 時載不到收音程式（通道斷了）：退回舊的（已經載好），照樣收音", async () => {
  const { w, pc } = make();
  const a = await open(pc);
  a.sess.stop();
  w.failModule = true;
  const sink = sinkOf();
  const sess = pc.env.capture.start({ gesture: true, fresh: true }, sink);
  const info = await sess.ready;
  assert.equal(info.label, "預設 - 桌上的麥克風");
  assert.equal(w.ctxs.length, 2);
  assert.equal(w.ctxs[1].closed, true, "新的不能用：關掉");
  assert.equal(w.ctxs[0].closed, false);
  assert.equal(last(w.nodes).ctx, w.ctxs[0]);
  assert.equal(sess.ctxState(), w.ctxs[0].state);
  w.t += 100; last(w.nodes).emit(mkBlock(1000));
  assert.equal(sink.blocks.length, 1);
  w.ctxs[0]._set("suspended");
  assert.deepEqual(last(sink.events), ["ctxstate", "suspended"], "之後看的是舊的那一個");
  // 麥克風也拿不到時：新的不要了，舊的留著下次用
  sess.stop();
  w.failModule = false; w.gumError = domErr("NotReadableError");
  const bad = pc.env.capture.start({ gesture: true, fresh: true }, sinkOf());
  await assert.rejects(bad.ready, (e) => e.name === "NotReadableError");
  assert.equal(w.ctxs.length, 3);
  assert.equal(w.ctxs[2].closed, true);
  assert.equal(w.ctxs[0].closed, false);
  w.gumError = null;
  await open(pc);
  assert.equal(last(w.nodes).ctx, w.ctxs[0]);
});

test("完全載不到收音程式（第一次開就連不上）：錯誤帶 network，寫的是連不上、不是麥克風的問題；下次再載一次", async () => {
  const { w, pc } = make();
  w.failModule = true;
  const sess = pc.env.capture.start({ gesture: true }, sinkOf());
  const e = await sess.ready.then(() => null, (x) => x);
  assert.equal(e.network, true);
  assert.match(e.message, /載不到收音的程式/);
  assert.equal(R.captureError(e), R.MSG.NO_NET_RESTART);
  assert.equal(w.tracks[0].stopped, true, "麥克風不留著");
  assert.equal(w.nodes.length, 0);
  w.failModule = false;
  const ok = await open(pc);
  assert.equal(ok.info.sampleRate, 48000);
  assert.equal(w.ctxs.length, 1);
  assert.deepEqual(w.ctxs[0].modules, ["/rec-worklet.js", "/rec-worklet.js"]);
});

test("不能在網頁上收音的瀏覽器（沒有 mediaDevices）：start 直接丟錯，清單是空的", async () => {
  const { pc } = make({ noMedia: true });
  assert.throws(() => pc.env.capture.start({ gesture: true }, sinkOf()), /不能在網頁上收音/);
  assert.deepEqual(await pc.devices(), []);
  assert.equal(await pc.permission(), "unknown");
  await assert.rejects(pc.preview.start(), /不能在網頁上收音/);
});

test("flush：請收音程式交出最後不滿 0.1 秒的部分，收到 flushed 才算完；沒有回應就等 0.3 秒", async () => {
  const { w, pc } = make({ throttled: true });
  const { sess, sink } = await open(pc);
  const node = w.nodes[0];
  w.autoFlush = false;
  let done = false;
  sess.flush().then(() => { done = true; });
  assert.deepEqual(node.posted, [{ cmd: "flush" }]);
  await settle();
  assert.equal(done, false);
  node.emit(mkBlock(700, 800));                                            // 最後那一段
  node.emit({ flushed: true });
  await settle();
  assert.equal(done, true);
  assert.equal(last(sink.blocks).pcm.length, 800);
  assert.equal(pc.env.clock.pending(), 0, "等的計時器取消了");
  // 沒有回應：0.3 秒後照樣往下（用的是 pc 的時鐘，分頁被蓋住時也會到）
  done = false;
  sess.flush().then(() => { done = true; });
  w.t += 299; pc.pump(); await settle();
  assert.equal(done, false);
  w.t += 1; pc.pump(); await settle();
  assert.equal(done, true);
  // 停了之後：馬上完成，不再送訊息
  sess.stop();
  const n = node.posted.length;
  await sess.flush();
  assert.equal(node.posted.length, n);
});

// ================================================================ 麥克風清單、記住的選擇
test("清單：瀏覽器還沒允許時是空的；允許之後只列收音裝置，去掉重複的 communications，default 排第一", async () => {
  const a = make({ labels: false });
  assert.deepEqual(await a.pc.devices(), []);
  const { w, pc } = make();
  w.present = new Map([["usb1", "USB 麥克風"], ["communications", "通訊 - 桌上的麥克風"], ["default", "預設 - 桌上的麥克風"], ["hs1", "Headset 耳機麥克風"]]);
  w.extra = [{ kind: "audiooutput", deviceId: "spk", label: "喇叭" }, { kind: "videoinput", deviceId: "cam", label: "攝影機" }];
  assert.deepEqual(await pc.devices(), [{ deviceId: "default", label: "預設 - 桌上的麥克風" }, { deviceId: "usb1", label: "USB 麥克風" },
    { deviceId: "hs1", label: "Headset 耳機麥克風" }]);
  // 插拔麥克風：通知畫面新的清單
  const got = [];
  pc.on("devices", (l) => got.push(l.map((d) => d.deviceId)));
  w.present.delete("hs1");
  w.fire(w.mdL, "devicechange");
  await settle();
  assert.deepEqual(got, [["default", "usb1"]]);
});

test("permission：問得到就照瀏覽器說的；問不到時，清單有名稱就是允許了，否則不知道", async () => {
  for (const st of ["granted", "prompt", "denied"]) {
    const { w, pc } = make({ permission: st });
    assert.equal(await pc.permission(), st);
    assert.deepEqual(w.asked, { name: "microphone" });
  }
  assert.equal(await make({ permission: new TypeError("not supported") }).pc.permission(), "granted");   // 有名稱
  assert.equal(await make({ permission: new TypeError("not supported"), labels: false }).pc.permission(), "unknown");
  assert.equal(await make({ labels: false }).pc.permission(), "unknown");
  assert.equal(await make().pc.permission(), "granted");
});

test("選擇記在這個瀏覽器（pc-mic）：下次開頁面還是那一支；代號換了但名稱一樣也認得；都找不到就先用系統預設的", async () => {
  const a = make();
  assert.deepEqual(a.pc.selected(), { deviceId: "", label: "" });
  await a.pc.devices();
  a.pc.select("usb1");
  assert.deepEqual(JSON.parse(a.w.store.get("pc-mic")), { deviceId: "usb1", label: "USB 麥克風" });
  assert.deepEqual(a.pc.selected(), { deviceId: "usb1", label: "USB 麥克風" });
  const saved = { "pc-mic": a.w.store.get("pc-mic") };
  // 重新開頁面
  const b = make({ storage: saved });
  assert.deepEqual(b.pc.selected(), { deviceId: "usb1", label: "USB 麥克風" });
  await b.pc.devices();
  assert.deepEqual(b.pc.selected(), { deviceId: "usb1", label: "USB 麥克風" });
  // 瀏覽器把裝置代號換掉了（清過網站資料）：照名稱找回來，記成新的代號
  const c = make({ storage: saved });
  c.w.present = new Map([["default", "預設 - 桌上的麥克風"], ["usb-new", "USB 麥克風"]]);
  const pc3 = [];
  c.pc.on("problem", (p) => pc3.push(p));
  await c.pc.devices();
  assert.deepEqual(c.pc.selected(), { deviceId: "usb-new", label: "USB 麥克風" });
  assert.equal(JSON.parse(c.w.store.get("pc-mic")).deviceId, "usb-new");
  assert.deepEqual(pc3, []);
  // 找不到：先用系統預設的，告訴畫面；接回來就解除
  const d = make({ storage: saved });
  d.w.present.delete("usb1");
  const pd = [];
  d.pc.on("problem", (p) => pd.push(p));
  await d.pc.devices();
  assert.deepEqual(d.pc.selected(), { deviceId: "", label: "" });
  assert.deepEqual(pd, [{ kind: "switched", message: "原本選的麥克風不見了，改用「系統預設的麥克風」" }]);
  await d.pc.devices();
  assert.equal(pd.length, 1, "不重複提醒");
  d.w.present.set("usb1", "USB 麥克風");
  await d.pc.devices();
  assert.deepEqual(d.pc.selected(), { deviceId: "usb1", label: "USB 麥克風" });
  assert.deepEqual(last(pd), { kind: "none", message: "" });
  // 改回系統預設的
  d.pc.select("");
  assert.deepEqual(JSON.parse(d.w.store.get("pc-mic")), { deviceId: "", label: "" });
  // 存的東西壞了：當成沒選
  assert.deepEqual(make({ storage: { "pc-mic": "{壞的" } }).pc.selected(), { deviceId: "", label: "" });
  assert.deepEqual(make({ storage: { "pc-mic": "[1]" } }).pc.selected(), { deviceId: "", label: "" });
});

// ================================================================ 試音
test("試音：同一套開法、沒有收音程式；有音量；停了麥克風就關掉；開會時先停掉試音、重新開麥克風", async () => {
  const { w, pc } = make();
  const levels = [];
  pc.on("level", (l) => levels.push(l));
  assert.equal(pc.preview.active(), false);
  const p = pc.preview.start();
  assert.equal(pc.preview.active(), true);
  assert.deepEqual(await p, { label: "預設 - 桌上的麥克風" });
  assert.equal(w.gum.length, 1);
  w.t += 100; w.nodes[0].emit(mkBlock(3277));
  assert.deepEqual(last(levels), { db: -20, silent: false });
  // 開會：試音那一次停掉，麥克風重新開（已經允許了，不會再問）
  const { sink } = await open(pc);
  assert.equal(pc.preview.active(), false);
  assert.equal(w.tracks[0].stopped, true);
  assert.equal(w.gum.length, 2);
  assert.equal(w.ctxs.length, 1);
  w.t += 100; w.nodes[1].emit(mkBlock(1000));
  assert.equal(sink.blocks.length, 1);
  // 開會中按試音：不另外開，回現在這一支
  assert.deepEqual(await pc.preview.start(), { label: "預設 - 桌上的麥克風" });
  assert.equal(w.gum.length, 2);
  assert.equal(pc.preview.active(), false);
  pc.preview.stop();                                                       // 不會停掉開會的收音
  assert.equal(w.tracks[1].stopped, false);
});

test("試音：停止試音關掉麥克風；試音中麥克風被拔掉自己停；失敗時是原本的錯誤（畫面用 captureError 換成一句話）", async () => {
  const { w, pc } = make();
  await pc.preview.start();
  pc.preview.stop();
  assert.equal(w.tracks[0].stopped, true);
  assert.equal(pc.preview.active(), false);
  pc.preview.stop();
  await pc.preview.start();
  w.tracks[1].onended();
  assert.equal(pc.preview.active(), false);
  assert.equal(w.tracks[1].stopped, true);
  w.gumError = domErr("NotAllowedError", "Permission denied");
  await assert.rejects(pc.preview.start(), (e) => e === w.gumError);
  assert.equal(pc.preview.active(), false);
  assert.equal(R.captureError(w.gumError), R.MSG.MIC_DENIED);
  // 載不到收音程式：帶 network
  const b = make();
  b.w.failModule = true;
  const e = await b.pc.preview.start().then(() => null, (x) => x);
  assert.equal(e.network, true);
  assert.equal(b.pc.preview.active(), false);
});

// ================================================================ 分頁被蓋住（計時器不跑）時的上傳：真的 Recorder
// 真的 setTimeout 一個都不會到；回應晚 0.1 秒才到（rtt）。能帶動計時器的只有：聲音、MessageChannel、測試模擬的伺服器訊息
function recRig(config, o) {
  o = o || {};
  const w = world({ throttled: true });
  const server = new H.RoomServer({ now: () => w.t }, R);
  const sent = [], waiting = [];
  w.win.fetch = H.makeFetch((req) => {
    if (req.url === "/api/room/upload") sent.push({ at: w.t, n: req.body ? req.body.length : 0 });
    if (!o.rtt) return server.handle(req);
    return new Promise((resolve) => waiting.push(() => resolve(server.handle(req))));
  });
  const pc = PC.create({ window: w.win, config: config || {} });
  let rnd = 7;
  const env = Object.assign({
    AbortController: AbortController, locks: H.fakeLocks(),
    random: (n) => { const b = new Uint8Array(n); for (let i = 0; i < n; i++) { rnd = (rnd * 1103515245 + 12345) >>> 0; b[i] = rnd >>> 24; } return b; },
    wakeLock: { held: false, onchange: null, request() { this.held = true; return Promise.resolve(true); }, release() { this.held = false; } },
  }, pc.env);
  const rec = new R.Recorder({ env: env, store: new R.IDBStore(new H.FakeIDB(), H.FakeKeyRange), getToken: async () => "tok" });
  const r = { w, pc, rec, server, sent };
  // 過 ms 毫秒，每 0.1 秒一步：audio＝有聲音進來；ping＝每幾毫秒模擬一則伺服器的訊息（頁面收到就呼叫 pc.pump()）
  r.run = async (ms, how) => {
    how = how || {};
    for (let k = 0; k < ms / 100; k++) {
      w.t += 100;
      for (const f of waiting.splice(0)) f();
      const node = last(w.nodes);
      if (how.audio && node && node.port.onmessage) node.emit(mkBlock(1000));
      if (how.ping && w.t % how.ping === 0) pc.pump();
      await settle();
    }
  };
  r.start = async () => {
    const p = rec.startMeeting({ title: "週會", analysis: "none" });
    let done = false;
    p.then(() => { done = true; }, () => { done = true; });
    for (let k = 0; k < 50 && !done; k++) await r.run(100, {});
    return p;
  };
  return r;
}
const gaps = (list) => list.slice(1).map((x, i) => x.at - list[i].at);

test("分頁被蓋住（a）：只靠進來的聲音，每一筆錄音都送到、都確認；關掉這個對策就一筆都送不出去", async () => {
  const r = recRig({});
  const res = await r.start();
  assert.equal(res.meeting_id, 42);
  assert.equal(r.rec.getState().state, "recording");
  await r.run(10000, { audio: true });
  const audio = r.server.byType(1);
  assert.ok(audio.length >= 19, `10 秒的聲音（20 筆）應該都送到了，只到 ${audio.length} 筆`);
  for (let i = 1; i < audio.length; i++) assert.equal(audio[i].s, audio[i - 1].s + audio[i - 1].n, "聲音連續");
  assert.equal(r.server.durable, r.server.next - 1);
  assert.equal(r.server.byType(7).length, 0, "沒有中斷");
  const st = r.rec.getState();
  assert.equal(st.state, "recording");
  assert.equal(st.link, "ok");
  assert.ok(st.unsent_sec <= 1, `還沒確認的只剩 ${st.unsent_sec} 秒`);
  assert.equal(st.device, "預設 - 桌上的麥克風");
  assert.equal(r.w.fired, 0, "真的計時器一個都沒到");
  assert.equal(r.server.startCalls[0].body.room.label, "", "label 是空的：伺服器寫成「瀏覽器收音」");
  // 對照：pump: false（瀏覽器原本的計時器）在同樣的情況下，上傳一個都不會開始
  const off = recRig({ pump: false });
  await off.start();
  await off.run(10000, { audio: true });
  assert.equal(off.rec.getState().state, "recording");
  assert.equal(off.sent.length, 0);
  assert.ok(off.rec.getState().unsent_sec >= 9);
});

test("分頁被蓋住（b）：暫停中沒有聲音，只靠伺服器每秒一則的訊息，心跳最多隔 2 秒一次（伺服器看到的連線一直正常）", async () => {
  const r = recRig({}, { rtt: true });
  await r.start();
  await r.run(2000, { audio: true });
  let paused = false;
  r.rec.pause().then(() => { paused = true; });
  await r.run(1000, { ping: 1000 });
  assert.equal(paused, true);
  assert.equal(r.rec.getState().state, "paused");
  assert.equal(r.w.tracks[0].stopped, true, "暫停：麥克風關掉，沒有聲音帶動了");
  await r.run(3000, { ping: 1000 });                                       // 剩下的送完
  assert.equal(r.server.byType(2).length, 1);
  const from = r.sent.length, t0 = r.w.t;
  await r.run(30000, { ping: 1000 });
  const beats = r.sent.slice(from - 1);
  assert.ok(beats.length >= 15, `30 秒只有 ${beats.length - 1} 次心跳`);
  assert.ok(Math.max(...gaps(beats)) <= 2000, `心跳隔了 ${Math.max(...gaps(beats))} 毫秒`);
  assert.ok(r.w.t - last(beats).at <= 2000);
  assert.equal(r.w.t - t0, 30000);
  assert.equal(r.rec.getState().state, "paused");
  assert.equal(r.rec.getState().link, "ok");
  assert.equal(r.w.fired, 0);
  // 對照：沒有伺服器的訊息、也沒有聲音（通道斷了、分頁又被蓋住）：停在那裡，分頁一回來（pump）就接著走
  const n = r.sent.length;
  await r.run(10000, {});
  assert.ok(r.sent.length - n <= 1);
  r.pc.pump();
  await r.run(300, {});
  assert.ok(r.sent.length > n);
});

test("分頁被蓋住（c）：按了結束之後沒有聲音，只靠伺服器每秒一則的訊息，剩下的送完、變成已結束", async () => {
  const r = recRig({}, { rtt: true });
  await r.start();
  await r.run(3300, { audio: true });
  let ended = null;
  r.rec.end().then((v) => { ended = v; });
  assert.equal(r.rec.getState().state, "ending");
  await r.run(10000, { ping: 1000 });
  assert.equal(ended, true);
  assert.equal(r.rec.getState().state, "ended");
  assert.equal(r.rec.getState().message, R.MSG.ENDED);
  assert.equal(last(r.server.recs).type, 5, "最後一筆是「結束」");
  assert.equal(r.server.byType(5)[0].s, 3300 * 16);
  assert.equal(r.server.durable, r.server.next - 1);
  assert.equal(r.rec.getState().unsent_sec, 0);
  assert.equal(r.w.fired, 0);
});

// ================================================================ 44100 Hz 的電腦（有些電腦的 AudioContext 是 44100 Hz）：真的 rec-worklet.js 接在 pc-capture 後面
// 假的 AudioWorkletNode 裡面跑真的處理器（MTRecProcessor），照瀏覽器的方式每次給 128 個取樣
function workletWorld(sampleRate) {
  const w = world({ sampleRate: sampleRate });
  let reg = null;
  class AWP { constructor() { this.port = { onmessage: null, postMessage: null }; } }
  H.loadWorklet({ AudioWorkletProcessor: AWP, registerProcessor: (name, cls) => { reg = { name: name, cls: cls }; }, sampleRate: sampleRate });
  w.makeNode = (node) => {
    assert.equal(node.name, reg.name);
    const proc = new reg.cls({});
    proc.port.postMessage = (m) => node.emit(m);
    const post = node.port.postMessage;
    node.port.postMessage = (m) => { post(m); proc.port.onmessage({ data: m }); };
    node.proc = proc;
  };
  // 送 sec 秒、freq Hz、振幅 amp 的正弦波（amp 0 就是靜音）
  let phase = 0;
  w.fed = 0;                                             // 實際送進去幾個取樣（一次 128 個，所以會比要求的多一點）
  w.feedTone = (node, sec, freq, amp) => {
    const total = Math.round(sec * sampleRate);
    for (let done = 0; done < total; done += 128) {
      w.fed += 128;
      const q = new Float32Array(128);
      for (let i = 0; i < 128; i++) q[i] = amp * Math.sin(2 * Math.PI * freq * (phase++) / sampleRate);
      w.t += 128000 / sampleRate;
      assert.equal(node.proc.process([[q]], [[new Float32Array(128)]], {}), true);
    }
  };
  return w;
}
function crossings(blocks) {   // 由負變正的次數：每秒幾次就是幾 Hz
  let n = 0, prev = 0;
  for (const b of blocks) for (const v of b.pcm) { if (prev < 0 && v >= 0) n++; prev = v; }
  return n;
}

for (const rate of [44100, 48000]) {
  test(`${rate} Hz 的 AudioContext：經過真的 rec-worklet.js 之後是 16 kHz、每 0.1 秒一塊 1600 個取樣，長度和音高都對`, async () => {
    const w = workletWorld(rate);
    const pc = PC.create({ window: w.win, config: { silent_warn_sec: 1 } });
    const problems = [];
    pc.on("problem", (p) => problems.push(p.kind));
    const { sess, sink, info } = await open(pc);
    assert.equal(info.sampleRate, rate);
    const node = w.nodes[0];
    w.feedTone(node, 10, 1000, 0.5);
    // 10 秒進去、10 秒出來（不會越錄越短或越長：44100 → 16000 是 160/441，整數比，沒有累積誤差）
    const got = sink.blocks.reduce((a, b) => a + b.pcm.length, 0);
    assert.ok(sink.blocks.every((b) => b.pcm.length === 1600 && b.zero === false));
    assert.ok(Math.abs(got - 160000) <= 1600, `10 秒應該是 160000 個取樣，拿到 ${got}`);
    assert.ok(w.fed * 16000 / rate - got < 1600 + 40, "沒交出來的只有還不滿 0.1 秒的那一段");
    assert.ok(sink.blocks.length >= 99 && sink.blocks.length <= 100, `${sink.blocks.length} 塊`);
    // 音高沒變（1000 Hz 還是 1000 Hz）、音量沒變（0.5 的正弦波 rms 約 0.354）
    const body = sink.blocks.slice(5);
    const hz = crossings(body) / (body.length / 10);
    assert.ok(Math.abs(hz - 1000) <= 2, `應該是 1000 Hz，量到 ${hz}`);
    for (const b of body) assert.ok(Math.abs(b.rms - 0.3536) < 0.01, `rms ${b.rms}`);
    // 靜音 1 秒：提醒；flush：交出最後不滿 0.1 秒的那一段
    w.feedTone(node, 1.3, 1000, 0);
    assert.deepEqual(problems, ["silent"]);
    const before = sink.blocks.length;
    w.feedTone(node, 0.05, 1000, 0.5);
    await sess.flush();
    const tail = sink.blocks.slice(before);
    assert.ok(tail.length >= 1);
    assert.ok(last(tail).pcm.length > 0 && last(tail).pcm.length < 1600);
    const all = sink.blocks.reduce((a, b) => a + b.pcm.length, 0), want = w.fed * 16000 / rate;
    assert.ok(Math.abs(all - want) <= 40, `送進去 ${w.fed} 個取樣（${rate} Hz）應該變成 ${want} 個，拿到 ${all}`);
    assert.deepEqual(last(problems), "silent_end");
  });
}

test("44100 Hz：真的 Recorder 接在後面錄 5 秒，時間軸沒有漏（不會因為取樣率被當成聲音變少）", async () => {
  const w = workletWorld(44100);
  const server = new H.RoomServer({ now: () => w.t }, R);
  w.win.fetch = H.makeFetch((req) => server.handle(req));
  const pc = PC.create({ window: w.win, config: {} });
  const env = Object.assign({ AbortController: AbortController, locks: H.fakeLocks(), random: (n) => new Uint8Array(n).fill(9),
    wakeLock: { held: false, onchange: null, request() { return Promise.resolve(true); }, release() {} } }, pc.env);
  const rec = new R.Recorder({ env: env, store: new R.IDBStore(new H.FakeIDB(), H.FakeKeyRange), getToken: async () => "tok" });
  const p = rec.startMeeting({ title: "44100" });
  for (let k = 0; k < 30; k++) await w.advance(100);
  await p;
  assert.equal(rec.getState().state, "recording");
  for (let k = 0; k < 50; k++) { w.feedTone(last(w.nodes), 0.1, 440, 0.3); await w.advance(0); }
  for (let k = 0; k < 20; k++) await w.advance(100);
  const audio = server.byType(1);
  const total = audio.reduce((a, x) => a + x.n, 0);
  assert.ok(total >= 16000 * 4.4 && total <= 16000 * 5, `5 秒的聲音送到了 ${total / 16000} 秒`);
  for (let i = 1; i < audio.length; i++) assert.equal(audio[i].s, audio[i - 1].s + audio[i - 1].n);
  assert.equal(server.byType(7).length, 0, "沒有中斷、沒有開新的 epoch");
  assert.ok(audio.every((a) => a.epoch === 0));
  assert.equal(rec.getState().state, "recording");
});
