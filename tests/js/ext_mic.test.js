// 「外接麥克風」選項：沒勾時照舊換回內建麥克風；勾了優先用外接的（有線、USB 先於藍牙），找不到就用原本的。
// 只有手機自己用（不送到電腦）；重新整理後接回時照開始時的選擇（原音也是）。
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { loadRecorder, FakeIDB, FakeClock, rig, until, play, startRec, settle, deferred, fakeLocks } = require("./helpers");

const R = loadRecorder();
const statuses = (r) => r.server.byType(6).map((x) => JSON.parse(x.text));

// ---------------------------------------------------------------- 挑哪一支
test("外接麥克風的分數：內建或沒有名稱 0；藍牙耳機和看不出來的 1；看得出是 USB、有線、麥克風、接收器的 2", () => {
  for (const l of ["iPhone 麥克風", "iPhone Microphone", "iPad Microphone", "iPad 麦克风", "内置麦克风", "Built-In Microphone", ""]) {
    assert.equal(R.externalScore(l), 0, l);
  }
  for (const l of ["AirPods Pro", "Bluetooth Headset", "Galaxy Buds2", "Powerbeats Pro", "WH-1000XM4", "Jabra Elite 85t",
    "Bose QC35 II", "小明的耳機", "Bluetooth Microphone", "AirPods Pro Microphone", "Sam's WH-1000XM4", "Shure AONIC 50",
    "Conference Speakerphone"]) assert.equal(R.externalScore(l), 1, l + "：藍牙耳機（常常只有型號）和看不出來的，不能排在接收器前面");
  for (const l of ["DJI MIC RX", "USB Audio CODEC", "Wireless GO II RX", "Wireless Microphone RX", "RODE Wireless PRO",
    "Hollyland Lark M2", "Headset Microphone", "耳機麥克風", "ヘッドセットマイク", "Shure MV88", "Shure MOTIV MV88", "BOYALINK",
    "BOYAMIC", "DJIMic"]) assert.equal(R.externalScore(l), 2, l);
  assert.equal(R.isBuiltInInput("Conference Speakerphone"), false, "外接的會議喇叭麥克風不是內建的（沒勾時照樣換回 iPhone 的）");
  const list = [
    { kind: "audioinput", label: "iPhone 麥克風", deviceId: "mic" },
    { kind: "audioinput", label: "AirPods Pro", deviceId: "bt" },
    { kind: "audiooutput", label: "USB 喇叭", deviceId: "out" },
    { kind: "audioinput", label: "DJI MIC RX", deviceId: "usb" },
  ];
  assert.equal(R.chooseExternal(list).deviceId, "usb");
  assert.equal(R.chooseExternal(list.slice(0, 3)).deviceId, "bt", "只有藍牙耳機就用藍牙耳機；喇叭不算");
  assert.equal(R.chooseExternal(list.slice(0, 1)), null);
  assert.equal(R.chooseExternal(null), null);
  assert.equal(R.chooseInput(list).deviceId, "mic", "沒勾時照舊挑內建的");
  const bt = [{ kind: "audioinput", label: "WH-1000XM4", deviceId: "sony" }, { kind: "audioinput", label: "Wireless GO II RX", deviceId: "lav" }];
  assert.equal(R.chooseExternal(bt).deviceId, "lav", "只有型號的藍牙耳機排在領夾麥克風的接收器後面，順序不影響");
  const tie = [{ kind: "audioinput", label: "AirPods Pro", deviceId: "ap" }, { kind: "audioinput", label: "WH-1000XM4", deviceId: "sony" }];
  assert.equal(R.chooseExternal(tie).deviceId, "ap", "一樣好的挑先列出的");
});

// ---------------------------------------------------------------- 瀏覽器那一層（假的 window）
function fakeWindow(first, devices) {
  const log = [], gum = [], tracks = {};
  for (const d of devices) {
    tracks[d.deviceId] = { label: d.label, kind: "audio", stopped: false, onmute: null, onunmute: null, onended: null,
      stop() { this.stopped = true; }, getSettings: () => ({ deviceId: d.deviceId }) };
  }
  class FakeCtx {
    constructor() { this.state = "running"; this.sampleRate = 48000; this.destination = {}; this.currentTime = 0;
      this.audioWorklet = { addModule: () => Promise.resolve() }; }
    resume() { this.state = "running"; return Promise.resolve(); }
    suspend() { return Promise.resolve(); }
    close() { this.state = "closed"; return Promise.resolve(); }
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
  }
  class FakeNode {
    constructor() { this.port = { onmessage: null, postMessage() {} }; }
    connect() {}
    disconnect() {}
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
          const t = tracks[c.audio.deviceId ? c.audio.deviceId.exact : first];
          return Promise.resolve({ id: t.label, getAudioTracks: () => [t], getTracks: () => [t] });
        },
        enumerateDevices: async () => { log.push("enumerate"); return devices.concat([{ kind: "audiooutput", label: "喇叭", deviceId: "o" }]); },
      },
    },
    setTimeout: (f, ms) => setTimeout(f, ms),
    clearTimeout: (t) => clearTimeout(t),
  };
  return { win, log, gum, tracks };
}
const MIC = { kind: "audioinput", label: "iPhone 麥克風", deviceId: "mic" };
const BT = { kind: "audioinput", label: "AirPods Pro", deviceId: "bt" };
const USB = { kind: "audioinput", label: "DJI MIC RX", deviceId: "usb" };

async function open(f, opts) {
  const sess = R.browserCapture(f.win).start(Object.assign({ agc: true, gesture: true }, opts), { block() {}, event() {} });
  const info = await sess.ready;
  sess.stop();
  return info;
}

test("勾了外接麥克風、iOS 先給內建的：換成外接的（USB 先於藍牙），原音的設定照樣帶過去", async () => {
  const f = fakeWindow("mic", [MIC, BT, USB]);
  const info = await open(f, { ext: true, agc: false });
  assert.equal(f.gum.length, 2);
  assert.equal(f.gum[1].audio.deviceId.exact, "usb");
  assert.equal(f.gum[1].audio.noiseSuppression, false);
  assert.equal(f.tracks.mic.stopped, true, "先開的內建麥克風關掉");
  assert.deepEqual([info.label, info.external], ["DJI MIC RX", true]);
});

test("勾了外接麥克風、iOS 先給藍牙耳機：有更好的（USB）就換，只有內建的就不換回內建", async () => {
  let f = fakeWindow("bt", [MIC, BT, USB]);
  let info = await open(f, { ext: true });
  assert.equal(f.gum[1].audio.deviceId.exact, "usb");
  assert.equal(info.label, "DJI MIC RX");
  f = fakeWindow("bt", [BT, MIC]);
  info = await open(f, { ext: true });
  assert.equal(f.gum.length, 1, "內建的不比藍牙耳機「更外接」：不換");
  assert.deepEqual([info.label, info.external], ["AirPods Pro", true]);
});

test("勾了外接麥克風、iOS 已經給外接的（USB）：不必再找；沒接外接的就照常用內建的並說明不是外接", async () => {
  let f = fakeWindow("usb", [MIC, BT, USB]);
  let info = await open(f, { ext: true });
  assert.equal(f.gum.length, 1);
  assert.deepEqual(f.log, [], "已經是最好的：不列裝置");
  assert.equal(info.external, true);
  f = fakeWindow("mic", [MIC]);
  info = await open(f, { ext: true });
  assert.equal(f.gum.length, 1);
  assert.deepEqual([info.label, info.external], ["iPhone 麥克風", false]);
});

test("勾了外接麥克風、iOS 先給只有型號的藍牙耳機：換成領夾麥克風的接收器", async () => {
  const SONY = { kind: "audioinput", label: "WH-1000XM4", deviceId: "sony" }, LAV = { kind: "audioinput", label: "Wireless GO II RX", deviceId: "lav" };
  let f = fakeWindow("sony", [MIC, SONY, LAV]);
  let info = await open(f, { ext: true });
  assert.equal(f.gum[1].audio.deviceId.exact, "lav");
  assert.equal(info.label, "Wireless GO II RX");
  f = fakeWindow("mic", [MIC, SONY, LAV]);
  info = await open(f, { ext: true });
  assert.equal(info.label, "Wireless GO II RX", "藍牙耳機列在前面也一樣");
});

test("勾了外接麥克風、一樣好的（兩支藍牙）：不換來換去", async () => {
  const BT2 = { kind: "audioinput", label: "Bluetooth Headset", deviceId: "bt2" };
  const f = fakeWindow("bt", [BT2, MIC, BT]);
  const info = await open(f, { ext: true });
  assert.equal(f.gum.length, 1);
  assert.equal(info.label, "AirPods Pro");
});

test("沒勾外接麥克風：照舊換回內建的（避免用到耳機上的麥克風）", async () => {
  let f = fakeWindow("bt", [BT, USB, MIC]);
  let info = await open(f, {});
  assert.equal(f.gum[1].audio.deviceId.exact, "mic");
  assert.deepEqual([info.label, info.external], ["iPhone 麥克風", false]);
  const SPK = { kind: "audioinput", label: "Conference Speakerphone", deviceId: "spk" };
  f = fakeWindow("spk", [SPK, MIC, BT]);
  info = await open(f, {});
  assert.equal(f.gum[1].audio.deviceId.exact, "mic", "名稱有 Speakerphone 的外接裝置也換回 iPhone 的");
});

test("列裝置的時候已經停了：不再開第二支麥克風", async () => {
  const f = fakeWindow("mic", [MIC, USB]);
  const md = f.win.navigator.mediaDevices, list = md.enumerateDevices;
  let sess = null;
  md.enumerateDevices = async () => { sess.stop(); return list(); };   // 使用者在 iOS 列裝置的期間按了暫停
  sess = R.browserCapture(f.win).start({ agc: true, gesture: true, ext: true }, { block() {}, event() {} });
  await assert.rejects(sess.ready, /已停止/);
  assert.equal(f.gum.length, 1);
  assert.equal(f.tracks.mic.stopped, true);
});

// ---------------------------------------------------------------- 收音的狀態機
test("開始會議帶 extMic：交給麥克風、狀態看得到；不送到電腦（開始的請求、手機狀態都沒有）", async () => {
  const r = rig();
  const orig = r.cap.start.bind(r.cap);
  r.cap.start = (o, s) => { const x = orig(o, s); x.ready = Promise.resolve({ label: "DJI MIC RX", sampleRate: 48000, external: true }); return x; };
  await startRec(r, { title: "課", agc: false, extMic: true });
  assert.equal(r.cap.last.opts.ext, true);
  assert.equal(r.cap.last.opts.agc, false);
  await play(r, 1000);
  await r.clock.advance(1000);
  const st = r.rec.getState();
  assert.deepEqual([st.ext_mic, st.ext_in_use, st.device], [true, true, "DJI MIC RX"]);
  const start = r.server.startCalls[0];
  assert.equal(start.body.extMic, undefined);
  assert.deepEqual(Object.keys(start.body.room).sort(), ["agc", "codec", "label", "stream_id"]);
  const doc = statuses(r)[0];
  assert.equal(doc.ext_mic, undefined);
  assert.equal(doc.device, "DJI MIC RX");
  // 暫停再繼續（接好外接麥克風之後就是這樣換過去）：一樣帶 ext
  await r.rec.pause();
  r.rec.tapResume();
  assert.equal(r.cap.last.opts.ext, true);
});

test("沒帶 extMic：預設不用外接的；ext_in_use 照麥克風回報的", async () => {
  const r = rig();
  await startRec(r, { title: "週會" });
  assert.equal(r.cap.last.opts.ext, false);
  const st = r.rec.getState();
  assert.deepEqual([st.ext_mic, st.ext_in_use], [false, false]);
});

async function reloadAfter(params) {
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r, params);
  await play(r, 1000);
  r.rec.lifecycle("pagehide");
  await settle();
  r.rec.destroy();
  lockShared.holder = null;
  const r2 = rig({ idb, clock, server: r.server, lockShared, seed: 7 });
  await until(r2, r2.rec.init());
  assert.equal(r2.rec.getState().state, "needs_tap");
  assert.ok(r2.rec.tapResume());
  return r2;
}

test("重新整理後接回：照開始時的選擇開麥克風（外接麥克風、原音），不是頁面剛載入的預設值", async () => {
  const r2 = await reloadAfter({ title: "課", agc: false, extMic: true });
  assert.equal(r2.cap.last.opts.ext, true);
  assert.equal(r2.cap.last.opts.agc, false, "原音：重新整理後也不開手機的降噪");
  assert.equal(r2.rec.getState().ext_mic, true);
  assert.equal(r2.rec.getState().agc, false);
  await play(r2, 1000);
  await r2.clock.advance(1000);
  assert.equal(statuses(r2).pop().agc, false, "電腦看到的也是原音");
});

test("重新整理後接回（沒勾）：照舊用內建的、開降噪", async () => {
  const r2 = await reloadAfter({ title: "週會" });
  assert.equal(r2.cap.last.opts.ext, false);
  assert.equal(r2.cap.last.opts.agc, true);
});

test("接回的會議結束後開新的一場：照這次的勾選，不沿用上一場的", async () => {
  const r2 = await reloadAfter({ title: "課", agc: false, extMic: true });
  await play(r2, 500);
  await until(r2, r2.rec.end());
  await r2.clock.advance(2000);
  await settle();
  assert.equal(r2.rec.getState().state, "ended");
  r2.server.streamId = null;   // 電腦那邊這一場已經結束，可以開下一場
  const prev = r2.rec.streamId;
  await startRec(r2, { title: "下一場", agc: true, extMic: false });
  assert.notEqual(r2.rec.streamId, prev);
  assert.equal(r2.cap.last.opts.ext, false);
  assert.equal(r2.cap.last.opts.agc, true);
});

test("暫停再繼續（接好外接麥克風之後）：麥克風開好之前 mic_ready 是 false，開好之後收音列跟著改成外接的", async () => {
  const r = rig();
  const orig = r.cap.start.bind(r.cap);
  let cur = { label: "iPhone 麥克風", external: false }, gate = null;
  r.cap.start = (o, s) => {
    const x = orig(o, s), info = { label: cur.label, sampleRate: 48000, external: cur.external };
    x.ready = gate ? gate.promise.then(() => info) : Promise.resolve(info);
    return x;
  };
  await startRec(r, { title: "課", extMic: true });
  await play(r, 500);
  assert.deepEqual([r.rec.getState().ext_in_use, r.rec.getState().device, r.rec.getState().mic_ready], [false, "iPhone 麥克風", true]);
  await until(r, r.rec.pause());
  cur = { label: "DJI MIC RX", external: true };
  gate = deferred();
  assert.ok(r.rec.tapResume());
  let st = r.rec.getState();
  assert.deepEqual([st.state, st.mic_ready, st.device], ["recording", false, "iPhone 麥克風"], "還在開：device 是上一次的，畫面不能拿來講");
  gate.resolve();
  await settle(); await r.clock.advance(100); await settle();
  st = r.rec.getState();
  assert.deepEqual([st.ext_in_use, st.device, st.mic_ready], [true, "DJI MIC RX", true]);
});

test("開始到一半失敗、改了勾選再按一次（同一個串流）：重新整理後照第二次的勾選", async () => {
  const idb = new FakeIDB(), clock = new FakeClock(), lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  let fail = true;
  const ids = [];
  r.server.override = (req) => {
    if (req.url !== "/api/live/start") return undefined;
    ids.push(JSON.parse(typeof req.body === "string" ? req.body : new TextDecoder().decode(req.body)).room.stream_id);
    return fail ? new TypeError("Load failed") : undefined;
  };
  await assert.rejects(until(r, r.rec.startMeeting({ title: "課", extMic: false, agc: true })));
  assert.equal(r.rec.getState().state, "idle");
  fail = false;
  await startRec(r, { title: "課", extMic: true, agc: false });
  assert.ok(ids.length >= 2);
  assert.equal(new Set(ids).size, 1, "用同一個 stream_id 重送");
  await play(r, 1000);
  r.rec.lifecycle("pagehide");
  await settle();
  r.rec.destroy();
  lockShared.holder = null;
  const r2 = rig({ idb, clock, server: r.server, lockShared, seed: 7 });
  await until(r2, r2.rec.init());
  assert.ok(r2.rec.tapResume());
  assert.deepEqual([r2.cap.last.opts.ext, r2.cap.last.opts.agc], [true, false]);
});

test("重新整理時有一場已結束但還沒送完、接回期間就按了開始：新的一場照這次的勾選，不沿用舊的", async () => {
  const idb = new FakeIDB(), clock = new FakeClock(), lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r, { title: "A", agc: false, extMic: true });
  await play(r, 1000);
  r.server.down = true;                 // 結束送不出去
  await until(r, r.rec.end());
  r.rec.lifecycle("pagehide"); await settle(); r.rec.destroy(); lockShared.holder = null;
  const gate = deferred(), server = r.server;
  const r2 = rig({ idb, clock, server, lockShared, seed: 7 });
  server.override = (req) => {
    if (req.url === "/api/room/state") return gate.promise.then(() => new TypeError("Load failed"));   // 接回時連不上
    if (req.url === "/api/live/start") { server.streamId = null; return undefined; }
    return undefined;
  };
  const initP = r2.rec.init();
  await settle();
  const p = r2.rec.startMeeting({ title: "B", agc: true, extMic: false });   // init 還沒完就按了開始
  gate.resolve();
  await settle();
  server.down = false;
  let err = null;
  await until(r2, p).catch((e) => { err = e; });
  assert.equal(err, null);
  const sc = server.startCalls[server.startCalls.length - 1];
  assert.equal(sc.body.title, "B");
  assert.equal(sc.body.room.agc, true, "電腦看到的是這次的勾選");
  assert.deepEqual([r2.rec.agc, r2.rec.extMic], [true, false]);
  const metaB = r2.rec.outbox.meta(r2.rec.key);
  assert.deepEqual([metaB.agc, metaB.ext_mic], [true, false]);
  await play(r2, 1000);
  await r2.rec.pause();
  r2.rec.tapResume();
  assert.deepEqual([r2.cap.last.opts.agc, r2.cap.last.opts.ext], [true, false], "暫停再繼續也照這次的");
  await initP;
});

// 上一場按了結束、還沒送完就重新整理；接回期間就按了開始。舊的那一場在背景送完時，新的這一場不能被改成已結束、
// 也不能沒有螢幕常亮或沒有鎖（另一個分頁會跟著錄）。
// mode：offline＝接回時連不上（新的開始一到，假電腦就不認得舊串流）；online＝接回時連得上、電腦還當舊的那一場是進行中，
// 舊的「結束」在新的開始回應到之前就送到（假電腦一次只認得一個串流：開始的回應到了才換成新的）
async function startWhileReattaching(mode) {
  const idb = new FakeIDB(), clock = new FakeClock(), lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r, { title: "A" });
  await play(r, 1000);
  r.server.down = true;
  await until(r, r.rec.end());
  const oldKey = r.rec.key, oldStream = r.rec.streamId;
  r.rec.lifecycle("pagehide"); await settle(); r.rec.destroy(); lockShared.holder = null;
  const gate = deferred(), startGate = deferred(), server = r.server;
  if (mode === "online") server.down = false;
  const r2 = rig({ idb, clock, server, lockShared, seed: 7 });
  const pass = (req) => { const o = server.override; server.override = null; try { return server.handle(req); } finally { server.override = o; } };
  server.override = (req) => {
    if (req.url === "/api/room/state") return gate.promise.then(() => (mode === "online" ? pass(req) : new TypeError("Load failed")));
    if (req.url === "/api/live/start") {
      if (mode === "online") return startGate.promise.then(() => { server.streamId = null; return pass(req); });
      server.streamId = null;
    }
    return undefined;
  };
  const initP = r2.rec.init();
  await settle();
  const states = [];
  r2.rec.on((st) => { if (states[states.length - 1] !== st.state) states.push(st.state); });
  const p = r2.rec.startMeeting({ title: "B" });
  gate.resolve();
  await settle();
  server.down = false;
  if (mode === "online") {
    await r2.clock.advance(3000); await settle();
    assert.equal(r2.rec.outbox.has(oldKey), false, "舊的那一場在新的開始回應到之前就送完了");
    assert.equal(r2.locks.held(), true, "送完時沒有把正在開始的這一場的鎖放掉");
    startGate.resolve();
  }
  await until(r2, p);
  await initP;
  assert.notEqual(r2.rec.streamId, oldStream, "新的一場是另一個串流");
  return { r2, states, lockShared };
}

for (const mode of ["offline", "online"]) {
  test(`接回期間按了開始、舊的那一場在背景送完（接回時${mode === "online" ? "連得上" : "連不上"}）：新的一場照常錄，有螢幕常亮也有鎖`, async () => {
    const { r2, states, lockShared } = await startWhileReattaching(mode);
    await play(r2, 1000);
    await r2.clock.advance(2000);
    await settle();
    const st = r2.rec.getState();
    assert.equal(st.state, "recording");
    assert.ok(!states.includes("ended"), "沒有出現過已結束：" + states.join("→"));
    assert.equal(st.wake_lock, true);
    assert.equal(r2.wake.held, true);
    assert.equal(r2.locks.held(), true);
    assert.equal(lockShared.holder != null, true);
    const other = require("./helpers").fakeLocks(lockShared);
    assert.equal(await other.acquire(), false, "另一個分頁拿不到鎖");
    const mine = r2.server.uploads.filter((q) => q.headers["X-Stream"] === r2.rec.streamId && q.body && q.body.length);
    assert.ok(mine.length > 0, "新的一場的錄音送到電腦了");
    assert.ok(mine.some((q) => r2.R.parseRecords(q.body).some((x) => x.type === 1)), "裡面有聲音");
  });
}

// ---------------------------------------------------------------- 開會中接上、拔掉（devicechange）
function envFor(trackLabel, list, extMic) {
  const listeners = {};
  const md = {
    addEventListener: (t, f) => { listeners[t] = f; },
    enumerateDevices: async () => list,
    getUserMedia: () => Promise.reject(new Error("no")),
  };
  const noop = () => {};
  const win = {
    navigator: { userAgent: "iPhone", maxTouchPoints: 5, mediaDevices: md },
    document: { addEventListener: noop, visibilityState: "visible" },
    addEventListener: noop, setTimeout, clearTimeout,
  };
  const env = R.browserEnv(win);
  const calls = [];
  const rec = { session: { track: { label: trackLabel } }, extMic: !!extMic, lifecycle: (k, v) => calls.push([k, v]) };
  env.listen(rec);
  return async () => { await listeners.devicechange(); return calls.pop(); };
}
const A = (label) => ({ kind: "audioinput", label, deviceId: label });

test("開會中接上裝置（勾了外接麥克風）：只提示比現在用的更好的", async () => {
  assert.deepEqual(await envFor("DJI MIC RX", [A("iPhone 麥克風"), A("USB Audio CODEC"), A("DJI MIC RX")], true)(), ["device", "DJI MIC RX"], "一樣好的不提示（暫停再繼續也不會換）");
  assert.deepEqual(await envFor("iPhone 麥克風", [A("iPhone 麥克風"), A("DJI MIC RX")], true)(), ["device", "iPhone 麥克風（偵測到 DJI MIC RX）"]);
  assert.deepEqual(await envFor("AirPods Pro", [A("iPhone 麥克風"), A("AirPods Pro"), A("DJI MIC RX")], true)(), ["device", "AirPods Pro（偵測到 DJI MIC RX）"]);
  assert.deepEqual(await envFor("DJI MIC RX", [A("iPhone 麥克風"), A("DJI MIC RX"), A("AirPods Pro")], true)(), ["device", "DJI MIC RX"]);
  assert.deepEqual(await envFor("iPhone 麥克風", [A("iPhone 麥克風")], true)(), ["device", "iPhone 麥克風"]);
});

test("開會中接上裝置（沒勾）：照舊提示偵測到耳機", async () => {
  assert.deepEqual(await envFor("iPhone 麥克風", [A("iPhone 麥克風"), A("AirPods Pro")], false)(), ["device", "iPhone 麥克風（偵測到 AirPods Pro）"]);
  assert.deepEqual(await envFor("iPhone 麥克風", [A("iPhone 麥克風"), A("DJI MIC RX")], false)(), ["device", "iPhone 麥克風"], "沒勾時不管看不出是耳機的");
});

test("接回時舊的那一場其實已經送完（只剩紀錄）、接回期間按了開始：鎖在接回時放掉了，開始前再要一次", async () => {
  const idb = new FakeIDB(), clock = new FakeClock(), lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r, { title: "A" });
  await play(r, 1000);
  r.server.down = true;
  await until(r, r.rec.end());
  r.rec.lifecycle("pagehide"); await settle(); r.rec.destroy(); lockShared.holder = null;
  idb.dbs.get("mt-rec").stores.get("records").rows.length = 0;   // 錄音都送到了，只是頁面關掉前沒來得及把串流刪掉
  const gate = deferred(), server = r.server;
  const r2 = rig({ idb, clock, server, lockShared, seed: 7 });
  server.override = (req) => {
    if (req.url === "/api/room/state") return gate.promise.then(() => new TypeError("Load failed"));
    if (req.url === "/api/live/start") server.streamId = null;
    return undefined;
  };
  const initP = r2.rec.init();
  await settle();
  const p = r2.rec.startMeeting({ title: "B" });
  gate.resolve();
  await settle();
  server.down = false;
  await until(r2, p);
  await initP;
  await play(r2, 500);
  const st = r2.rec.getState();
  assert.equal(st.state, "recording");
  assert.equal(r2.locks.held(), true, "另一個分頁不能跟著錄");
  assert.equal(st.wake_lock, true);
});

test("接回期間按了開始、開始被電腦拒絕；之後背景的舊串流也被拒收：沒在錄就放掉鎖（別的分頁才能錄）", async () => {
  const idb = new FakeIDB(), clock = new FakeClock(), lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r, { title: "A" });
  await play(r, 1000);
  r.server.down = true;
  await until(r, r.rec.end());
  r.rec.lifecycle("pagehide"); await settle(); r.rec.destroy(); lockShared.holder = null;
  const server = r.server, gate = deferred();
  let phase = 1;
  const r2 = rig({ idb, clock, server, lockShared, seed: 7 });
  server.down = false;
  server.override = (req) => {
    if (req.url === "/api/room/state") return gate.promise.then(() => new TypeError("Load failed"));
    if (req.url === "/api/live/start") return { status: 409, json: { detail: "會議進行中" } };
    if (req.url === "/api/room/upload") {
      if (phase === 1) return new TypeError("Load failed");
      server.streamId = "SOMEONE-ELSE";   // 電腦不收舊的串流了
    }
    return undefined;
  };
  const initP = r2.rec.init();
  await settle();
  const p = r2.rec.startMeeting({ title: "B" });
  gate.resolve();
  await assert.rejects(until(r2, p), /會議進行中/);
  await initP;
  assert.equal(r2.rec.getState().state, "idle");
  assert.equal(r2.locks.held(), true, "舊的還在送：先留著鎖");
  phase = 2;
  await r2.clock.advance(60000); await settle();
  assert.ok(r2.rec.uploader.streams.every((x) => x.stopped));
  assert.equal(r2.locks.held(), false);
  assert.equal(await fakeLocks(lockShared).acquire(), true, "另一個分頁拿得到鎖");
  r2.rec.destroy();
});

test("準備開始時（電腦還在載入）按了「刪除手機上這段錄音」：不放掉這一場的鎖", async () => {
  const idb = new FakeIDB(), clock = new FakeClock(), lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r, { title: "A" });
  r.server.down = true;
  await play(r, 3000);
  r.rec.lifecycle("pagehide"); await settle(); r.rec.destroy(); lockShared.holder = null;
  const server = r.server;
  server.down = false;
  server.streamId = "DELETED";   // 那場在電腦上刪掉了
  const r2 = rig({ idb, clock, server, lockShared, seed: 7 });
  await until(r2, r2.rec.init());
  assert.ok(r2.rec.getState().refused_sec > 0);
  const startGate = deferred();
  server.override = (req) => (req.url === "/api/live/start" ? startGate.promise.then(() => { server.override = null; server.streamId = null; return server.handle(req); }) : undefined);
  const p = r2.rec.startMeeting({ title: "B" });
  await r2.clock.advance(2000);
  assert.equal(r2.rec.getState().state, "starting");
  assert.equal(r2.rec.discardRefused(), 1);
  assert.equal(r2.locks.held(), true);
  startGate.resolve();
  await until(r2, p);
  await play(r2, 1000);
  assert.equal(r2.rec.getState().state, "recording");
  assert.equal(r2.locks.held(), true);
  assert.equal(await fakeLocks(lockShared).acquire(), false, "另一個分頁不能跟著錄");
  r2.rec.destroy();
});

test("螢幕常亮：連續要好幾次只送一個請求；放掉之後才回來的馬上放掉（螢幕不會在結束後一直亮著）", async () => {
  const reqs = [];
  const mk = () => ({ released: false, release() { this.released = true; return Promise.resolve(); }, addEventListener() {} });
  const w = R.browserWakeLock({ navigator: { wakeLock: { request: () => { const d = deferred(); reqs.push(d); return d.promise; } } } });
  const a = w.request(), b = w.request(), c = w.request();
  assert.equal(reqs.length, 1, "還沒回來的那一次共用");
  const s1 = mk();
  reqs[0].resolve(s1);
  assert.deepEqual(await Promise.all([a, b, c]), [true, true, true]);
  assert.equal(await w.request(), true);
  assert.equal(reqs.length, 1, "已經拿到了：不再要");
  w.release();
  assert.equal(s1.released, true);
  const d = w.request();
  assert.equal(reqs.length, 2);
  w.release();                       // 還沒回來就放掉（例如開始失敗）
  const s2 = mk();
  reqs[1].resolve(s2);
  assert.equal(await d, false);
  assert.equal(s2.released, true, "晚到的馬上放掉");
  const e = w.request();             // 之後再要：重新送
  assert.equal(reqs.length, 3);
  reqs[2].reject(new Error("NotAllowedError"));
  assert.equal(await e, false);
  const f = w.request();
  assert.equal(reqs.length, 4, "失敗之後可以再要");
  reqs[3].resolve(mk());
  assert.equal(await f, true);
});
