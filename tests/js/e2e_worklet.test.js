// 收音程式（rec-worklet.js）先抓好做成 Blob 網址：離線時換新的 AudioContext 也載得到，不必退回舊的。
// 假的 window（AudioContext、getUserMedia、fetch、Blob、URL）；只看 browserCapture 怎麼載入 worklet。
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { loadRecorder, STATIC, rig, startRec, until } = require("./helpers");

const R = loadRecorder();
const SRC = fs.readFileSync(path.join(STATIC, "rec-worklet.js"), "utf8");

function fakeWindow(o) {
  o = o || {};
  const log = [];
  const net = { online: true };
  const fetches = [];
  const blobs = [];
  const ctxs = [];
  class FakeCtx {
    constructor() {
      log.push("ctx");
      ctxs.push(this);
      this.state = "suspended";
      this.sampleRate = 48000;
      this.destination = { name: "dest" };
      this.currentTime = 0;
      this.loaded = [];
      this.audioWorklet = {
        addModule: (u) => {
          log.push("addModule " + u);
          if (u.startsWith("blob:")) {   // Blob 網址不用連網；被擋（CSP、瀏覽器不支援）時失敗
            if (o.blobBlocked) return Promise.reject(new DOMException("blocked", "SecurityError"));
            this.loaded.push(u);
            return Promise.resolve();
          }
          if (!net.online) return Promise.reject(new TypeError("Load failed"));
          this.loaded.push(u);
          return Promise.resolve();
        },
      };
    }
    resume() { log.push("resume"); this.state = "running"; return Promise.resolve(); }
    suspend() { this.state = "suspended"; return Promise.resolve(); }
    close() { log.push("close"); this.state = "closed"; return Promise.resolve(); }
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
  }
  class FakeNode {
    constructor() { this.port = { onmessage: null, postMessage() {} }; }
    connect() {}
    disconnect() {}
  }
  const track = { label: "iPhone 麥克風", kind: "audio", muted: false, stop() {}, getSettings: () => ({ deviceId: "mic" }) };
  const win = {
    AudioContext: FakeCtx,
    AudioWorkletNode: FakeNode,
    navigator: {
      userAgent: "iPhone",
      mediaDevices: {
        getUserMedia: () => { log.push("gum"); return Promise.resolve({ id: "s", getAudioTracks: () => [track], getTracks: () => [track] }); },
        enumerateDevices: async () => [{ kind: "audioinput", label: "iPhone 麥克風", deviceId: "mic" }],
      },
    },
    fetch: (u, init) => {
      fetches.push({ u, init });
      log.push("fetch " + u);
      if (!net.online) return Promise.reject(new TypeError("Load failed"));
      const body = o.body == null ? SRC : o.body;
      return Promise.resolve({ ok: o.status == null || o.status === 200, status: o.status || 200, text: async () => body });
    },
    Blob: class { constructor(parts, opt) { this.parts = parts; this.type = opt && opt.type; blobs.push(this); } },
    URL: { createObjectURL: (b) => "blob:https://pc.example.ts.net/" + blobs.indexOf(b) },
    setTimeout: (f, ms) => setTimeout(f, ms),
    clearTimeout: (t) => clearTimeout(t),
  };
  return { win, log, net, fetches, blobs, ctxs };
}

const sinkOf = () => ({ block() {}, event() {} });

test("先抓好（連得上時）：Blob 網址做好之後，按下去時同步用它載入，離線換新的 AudioContext 也載得到", async () => {
  const f = fakeWindow();
  const cap = R.browserCapture(f.win);
  assert.equal(await cap.prefetch(), true);
  assert.deepEqual(f.fetches.map((x) => [x.u, x.init.cache, x.init.credentials]), [["/rec-worklet.js", "no-store", "same-origin"]]);
  assert.equal(f.blobs.length, 1);
  assert.equal(f.blobs[0].parts.join(""), SRC, "Blob 的內容就是 rec-worklet.js");
  assert.equal(f.blobs[0].type, "text/javascript");
  assert.equal(await cap.prefetch(), true);
  assert.equal(f.fetches.length, 1, "只抓一次");
  const s1 = cap.start({ agc: true, gesture: true }, sinkOf());
  assert.deepEqual(f.log.slice(-4), ["ctx", "resume", "gum", "addModule blob:https://pc.example.ts.net/0"], "還沒有任何 await 就都呼叫了");
  await s1.ready;
  s1.stop();
  // 離線、按「繼續收音」時換一個新的 AudioContext：Blob 網址不用連網，新的那個就能用，舊的關掉
  f.net.online = false;
  const s2 = cap.start({ agc: true, gesture: true, fresh: true }, sinkOf());
  await s2.ready;
  assert.equal(f.ctxs.length, 2);
  assert.deepEqual(f.ctxs[1].loaded, ["blob:https://pc.example.ts.net/0"]);
  assert.equal(f.ctxs[1].state, "running", "新的可以用");
  assert.equal(f.ctxs[0].state, "closed", "舊的關掉");
  assert.equal(s2.ctxState(), "running");
  s2.stop();
});

test("沒有先抓好的（頁面載入時就離線）：照舊用網址載入；第一次就離線時照實說是網路的問題", async () => {
  const f = fakeWindow();
  f.net.online = false;
  const cap = R.browserCapture(f.win);
  assert.equal(await cap.prefetch(), false);
  assert.equal(f.blobs.length, 0);
  const s = cap.start({ agc: true, gesture: true }, sinkOf());
  assert.equal(f.log[f.log.length - 1], "addModule /rec-worklet.js");
  await assert.rejects(s.ready, (e) => e.network === true && e.message.startsWith(R.MSG.NO_NET_RESTART));
  // 連上之後再抓就有了
  f.net.online = true;
  assert.equal(await cap.prefetch(), true);
  assert.equal(f.blobs.length, 1);
});

test("Blob 網址被擋（CSP、瀏覽器不支援）：退回用網址載入，照樣能錄", async () => {
  const f = fakeWindow({ blobBlocked: true });
  const cap = R.browserCapture(f.win);
  assert.equal(await cap.prefetch(), true);
  const s = cap.start({ agc: true, gesture: true }, sinkOf());
  await s.ready;
  assert.deepEqual(f.log.filter((x) => x.startsWith("addModule")), ["addModule blob:https://pc.example.ts.net/0", "addModule /rec-worklet.js"]);
  assert.deepEqual(f.ctxs[0].loaded, ["/rec-worklet.js"]);
  s.stop();
});

test("抓到的不是收音程式（錯誤頁、HTTP 錯誤）或沒有 fetch、Blob：不做 Blob 網址", async () => {
  for (const o of [{ body: "<html>出錯了</html>" }, { status: 503 }]) {
    const f = fakeWindow(o);
    const cap = R.browserCapture(f.win);
    assert.equal(await cap.prefetch(), false);
    assert.equal(f.blobs.length, 0);
    const s = cap.start({ agc: true, gesture: true }, sinkOf());
    assert.equal(f.log[f.log.length - 1], "addModule /rec-worklet.js");
    await s.ready;
    s.stop();
  }
  const g = fakeWindow();
  delete g.win.Blob;
  assert.equal(await R.browserCapture(g.win).prefetch(), false);
  assert.equal(g.fetches.length, 0);
});

test("收音程式：頁面載入（init）和按下開始會議時各請收音那一層先抓一次（不等它）", async () => {
  const r = rig();
  let n = 0;
  r.cap.prefetch = () => { n++; return Promise.reject(new Error("離線")); };   // 失敗也不影響
  await until(r, r.rec.init());
  assert.equal(n, 1);
  await startRec(r);
  assert.equal(n, 2);
  assert.equal(r.rec.getState().state, "recording");
});
