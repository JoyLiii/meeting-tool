// 公司網頁版：會議電腦的瀏覽器收音。只有公司版的頁面才載入，一般的 <script>（不是 module），
// 和 recorder.js 一起用：這裡負責選麥克風、開麥克風、音量，還有「分頁被蓋住時計時器變慢」的對策；
// 存錄音、上傳、狀態機都是 recorder.js 原本的（手機那一套），這裡不重寫，也不自己連網路。
// 介面：window.MTPcCapture（node 是 module.exports）。
//   const pc = MTPcCapture.create({ config });            // config：伺服器放在頁面上的收音設定
//   const rec = MTRecorder.create({ env: pc.env, getToken, texts });
(function (root, factory) {
  "use strict";
  const api = factory();
  if (typeof module === "object" && module && module.exports) module.exports = api;
  if (root) root.MTPcCapture = api;
})(typeof window !== "undefined" ? window : null, function () {
  "use strict";

  const WORKLET = "/rec-worklet.js";   // 只從同一個來源、用網址載入（公司版的 CSP 不允許 blob:）
  const STORE_KEY = "pc-mic";
  const FLUSH_TIMEOUT = 300;
  const LEVEL_EVERY = 100;
  // 和伺服器的 server.json（recorder 那一段）同一組預設值：頁面上沒有設定、或設定壞了就用這些
  const DEFAULTS = Object.freeze({
    pump: true, honor_visibility: false, echo_cancellation: false, noise_suppression: false, auto_gain: true,
    silent_warn_sec: 3, ws_ping_sec: 1, ws_silent_sec: 15,
  });
  const TEXT = Object.freeze({
    SILENT: "麥克風沒有聲音（是不是按到靜音？）",
    DEFAULT_MIC: "系統預設的麥克風",
    GONE: "原本選的麥克風不見了，改用",
    NO_AUDIO: "這個瀏覽器不能在網頁上收音",
    NO_WORKLET: "載不到收音的程式",
    STOPPED: "已停止",
  });

  function normConfig(c) {
    const out = Object.assign({}, DEFAULTS);
    if (!c || typeof c !== "object") return out;
    for (const k of Object.keys(DEFAULTS)) {
      const v = c[k];
      if (typeof v !== typeof DEFAULTS[k]) continue;
      if (typeof v === "number" && !(Number.isFinite(v) && v > 0)) continue;
      out[k] = v;
    }
    return out;
  }

  function levelDb(rms) {
    if (!(rms > 0)) return -100;
    return Math.max(-100, Math.round(200 * Math.log10(rms)) / 10);
  }

  function errText(e) {
    if (!e) return "不明的錯誤";
    if (typeof e === "string") return e;
    const name = e.name && e.name !== "Error" ? e.name + "：" : "";
    return name + (e.message || String(e));
  }

  // 「PC Edge 140」「PC Chrome 139」這樣的字：寫進收音狀態，出問題時看得出是哪個瀏覽器
  function uaVersion(ua) {
    ua = String(ua || "");
    const edge = /Edg\/(\d+)/.exec(ua), chrome = /Chrome\/(\d+)/.exec(ua), fx = /Firefox\/(\d+)/.exec(ua);
    const s = edge ? "PC Edge " + edge[1] : chrome ? "PC Chrome " + chrome[1] : fx ? "PC Firefox " + fx[1] : "PC 瀏覽器";
    return s.slice(0, 60);
  }

  function plainClock(win) {
    const perf = win.performance;
    const D = win.Date || Date;
    return {
      now: () => perf.now(),
      wall: () => D.now(),
      setTimeout: (f, ms) => win.setTimeout(f, ms),
      clearTimeout: (t) => win.clearTimeout(t),
    };
  }

  // 分頁被蓋住時瀏覽器會把 setTimeout 拖慢（最慢一分鐘才一次），recorder.js 的上傳、看門狗全靠計時器。
  // 所以計時器自己記：到期的在 pump() 裡跑。pump() 由不會被拖慢的事情帶動：收音程式每 0.1 秒的訊息、
  // 伺服器每秒的訊息（頁面呼叫）、MessageChannel；真的 setTimeout 只是備用。
  function pumpClock(win) {
    const perf = win.performance;
    const D = win.Date || Date;
    const timers = new Map();          // id → {id, at, fn, real}
    let nextId = 1;
    let running = false, again = false;
    let chan = null, posted = false;
    function pump() {
      if (running) { again = true; return; }   // 計時器裡又呼叫 pump()：這一輪跑完再跑一輪
      running = true;
      try {
        do {
          again = false;
          const now = perf.now();
          const due = [];
          for (const t of timers.values()) if (t.at <= now) due.push(t);
          due.sort((a, b) => a.at - b.at || a.id - b.id);
          for (const t of due) {
            if (!timers.has(t.id)) continue;     // 前一個計時器把它取消了
            timers.delete(t.id);
            win.clearTimeout(t.real);
            try { t.fn(); } catch (e) { /* 一個計時器出錯不影響其他的 */ }
          }
        } while (again);
      } finally {
        running = false;
      }
    }
    if (typeof win.MessageChannel === "function") {
      try {
        chan = new win.MessageChannel();
        chan.port1.onmessage = () => { posted = false; pump(); };
      } catch (e) { chan = null; }
    }
    // 「等一下就跑」：訊息不算計時器，分頁被蓋住也不會被拖慢
    function soon() {
      if (!chan || posted) return;
      posted = true;
      try { chan.port2.postMessage(0); } catch (e) { posted = false; }
    }
    return {
      now: () => perf.now(),
      wall: () => D.now(),
      setTimeout(fn, ms) {
        ms = Math.max(0, Number(ms) || 0);
        const t = { id: nextId++, at: perf.now() + ms, fn: fn, real: null };
        timers.set(t.id, t);
        // 備用：真的計時器到了也跑（它到的時候一定算到期，不管兩個時鐘差多少）
        t.real = win.setTimeout(() => { if (timers.has(t.id)) t.at = Math.min(t.at, perf.now()); pump(); }, ms);
        if (ms <= 0) soon();
        return t.id;
      },
      clearTimeout(id) {
        const t = timers.get(id);
        if (!t) return;
        timers.delete(id);
        win.clearTimeout(t.real);
      },
      pump: pump,
      soon: soon,
      pending: () => timers.size,
    };
  }

  // opts = {window?, config?}
  function create(opts) {
    opts = opts || {};
    const win = opts.window || (typeof window !== "undefined" ? window : null);
    if (!win) throw new Error("沒有 window");
    const cfg = normConfig(opts.config);
    const nav = win.navigator || {};
    const doc = win.document;
    const clock = cfg.pump ? pumpClock(win) : plainClock(win);
    const pump = () => { if (clock.pump) clock.pump(); };
    const soon = () => { if (clock.soon) clock.soon(); };
    const quiet = (p) => { if (p && typeof p.catch === "function") p.catch(() => {}); };
    const md = () => nav.mediaDevices || null;

    // ------------------------------------------------ 事件
    const handlers = { level: [], devices: [], problem: [] };
    function on(kind, fn) {
      if (!handlers[kind]) throw new Error("沒有這種事件：" + kind);
      handlers[kind].push(fn);
      return () => { handlers[kind] = handlers[kind].filter((f) => f !== fn); };
    }
    function emit(kind, x) {
      for (const f of handlers[kind].slice()) { try { f(x); } catch (e) { /* 畫面的錯不影響收音 */ } }
    }

    // ------------------------------------------------ 選哪一支麥克風（記在這個瀏覽器）
    let chosen = { deviceId: "", label: "" };   // 使用者選的；"" 是系統預設
    let missing = false;                        // 選的那一支現在找不到：先用系統預設的
    let known = [];
    try {
      const raw = win.localStorage ? win.localStorage.getItem(STORE_KEY) : null;
      const j = raw ? JSON.parse(raw) : null;
      if (j && typeof j.deviceId === "string") chosen = { deviceId: j.deviceId, label: typeof j.label === "string" ? j.label : "" };
    } catch (e) { /* 沒有記住的，或讀不到：用系統預設 */ }
    function save() {
      try { if (win.localStorage) win.localStorage.setItem(STORE_KEY, JSON.stringify(chosen)); } catch (e) { /* 存不了就算了 */ }
    }
    function select(deviceId) {
      deviceId = String(deviceId == null ? "" : deviceId);
      const hit = known.find((d) => d.deviceId === deviceId);
      chosen = { deviceId: deviceId, label: deviceId ? (hit ? hit.label : "") : "" };
      const was = missing;
      missing = false;
      save();
      if (was) emit("problem", { kind: "none", message: "" });
    }
    function selected() { return missing ? { deviceId: "", label: "" } : { deviceId: chosen.deviceId, label: chosen.label }; }

    // 拿到清單之後對一下記住的那一支：裝置代號一樣就是它；代號換了但名稱一樣也算；都找不到就先用系統預設的
    function reconcile(list) {
      if (!chosen.deviceId || !list.length) return;
      let hit = list.find((d) => d.deviceId === chosen.deviceId);
      if (hit) {
        if (hit.label && hit.label !== chosen.label) { chosen.label = hit.label; save(); }
      } else if (chosen.label) {
        hit = list.find((d) => d.label === chosen.label);
        if (hit) { chosen = { deviceId: hit.deviceId, label: hit.label }; save(); }
      }
      if (hit) {
        if (missing) { missing = false; emit("problem", { kind: "none", message: "" }); }
      } else if (!missing) {
        missing = true;
        emit("problem", { kind: "switched", message: TEXT.GONE + "「" + TEXT.DEFAULT_MIC + "」" });
      }
    }

    // 只列收音裝置。瀏覽器還沒允許麥克風時名稱都是空的：回空的清單（頁面顯示「系統預設的麥克風」和一個按鈕）
    async function devices() {
      const m = md();
      if (!m || typeof m.enumerateDevices !== "function") return [];
      let all;
      try { all = await m.enumerateDevices(); } catch (e) { return []; }
      const ins = (all || []).filter((d) => d && d.kind === "audioinput" && d.deviceId !== "communications");   // Windows 上重複的那一項
      if (!ins.some((d) => d.label)) { known = []; return []; }
      const list = ins.map((d) => ({ deviceId: String(d.deviceId || ""), label: String(d.label || "") }));
      const first = list.filter((d) => d.deviceId === "default");
      known = first.concat(list.filter((d) => d.deviceId !== "default"));
      reconcile(known);
      return known.map((d) => ({ deviceId: d.deviceId, label: d.label }));
    }

    async function permission() {
      const p = nav.permissions;
      if (p && typeof p.query === "function") {
        try {
          const r = await p.query({ name: "microphone" });
          if (r && (r.state === "granted" || r.state === "prompt" || r.state === "denied")) return r.state;
        } catch (e) { /* 這個瀏覽器不能這樣問：看名稱 */ }
      }
      const m = md();
      if (m && typeof m.enumerateDevices === "function") {
        try {
          const all = await m.enumerateDevices();
          if ((all || []).some((d) => d && d.kind === "audioinput" && d.label)) return "granted";
        } catch (e) { /* 不知道 */ }
      }
      return "unknown";
    }

    // ------------------------------------------------ 開麥克風（試音和開會用同一套）
    let ctx = null;        // AudioContext：整個頁面通常就這一個
    let mod = null;        // 這個 AudioContext 載入 rec-worklet.js 的 promise（失敗就清掉，下次再載）
    let active = null;     // 現在開著的那一次（試音或開會）
    let previewSess = null;
    let levelSlot = -1;
    const closeCtx = (x) => { try { quiet(x.close && x.close()); } catch (e) { /* 已經關了 */ } };
    const stopTracks = (s) => { if (s) s.getTracks().forEach((t) => { try { t.stop(); } catch (e) { /* 已停 */ } }); };

    function constraints(deviceId) {
      const audio = {
        channelCount: { ideal: 1 },
        echoCancellation: cfg.echo_cancellation, noiseSuppression: cfg.noise_suppression, autoGainControl: cfg.auto_gain,
      };
      if (deviceId) audio.deviceId = { exact: deviceId };   // 選了哪一支就用哪一支，不看名稱猜內建還是外接
      return { audio: audio };
    }

    // sink 是 recorder.js 給的 {block, event}；試音時沒有（null）
    function open(o, sink) {
      const AC = win.AudioContext || win.webkitAudioContext;
      const m = md();
      if (!AC || !m || typeof m.getUserMedia !== "function" || !win.AudioWorkletNode) throw new Error(TEXT.NO_AUDIO);
      if (active) active.stop();   // 同時只開一次麥克風
      // 使用者按下去的當下（同步）：AudioContext 建立並 resume、getUserMedia、載入收音程式。
      // 平常一直用同一個 AudioContext；收音卡住過（顯示 running 卻不出聲音）之後按「繼續收音」才換一個新的。
      // 舊的先留著：通道斷了的話新的載不到 rec-worklet.js，就退回舊的（已經載好）
      let old = null;
      if (ctx && ctx.state !== "closed" && o.gesture && o.fresh) {
        old = { ctx: ctx, mod: mod };
        ctx = null;
      }
      if (!ctx || ctx.state === "closed") { ctx = new AC(); mod = null; }
      let c = ctx;
      try { quiet(c.resume()); } catch (e) { /* 等一下再試 */ }
      const want = chosen.deviceId;
      let fellBack = false;
      const ask = (id) => { try { return Promise.resolve(m.getUserMedia(constraints(id))); } catch (e) { return Promise.reject(e); } };
      // 選的那一支不見了（拔掉了、換了電腦）：改用系統預設的，不讓會議停在這裡
      const gum = !want ? ask("") : ask(want).catch((e) => {
        if (!(e && (e.name === "OverconstrainedError" || e.name === "NotFoundError"))) throw e;
        fellBack = true;
        return ask("");
      });
      quiet(gum);
      if (!mod) {
        let m0;
        try { m0 = Promise.resolve(c.audioWorklet.addModule(WORKLET)); } catch (e) { m0 = Promise.reject(e); }
        mod = m0;
        m0.catch(() => { if (mod === m0) mod = null; });
      }
      let loaded = mod;
      let stream = null, src = null, bus = null, node = null, stopped = false, flushDone = null;
      let zeroMs = 0, silent = false;
      const dropOld = () => { if (old) { closeCtx(old.ctx); old = null; } };
      // 這一次沒開成（麥克風拿不到、開到一半就停了）：新的 AudioContext 不要了，留著舊的（收音程式已經載好）
      const keepOld = () => {
        if (!old) return;
        const bad = c;
        if (ctx === bad) { ctx = old.ctx; mod = old.mod; }
        old = null;
        closeCtx(bad);
      };
      const watch = (x) => { x.onstatechange = () => { if (x === c && !stopped && sink) sink.event("ctxstate", x.state); }; };
      const sess = {
        label: "",
        sources: [],   // 接到混音點的來源：這一版只有麥克風（之後系統音訊也接在這裡）
        ctxState: () => c.state,
        resumeContext() {   // 傳進來的參數（WebKit 才需要的做法）用不到
          try { if (c.state !== "running") quiet(c.resume()); } catch (e) { /* 需要使用者操作 */ }
        },
        flush() {
          if (!node || stopped) return Promise.resolve();
          return new Promise((resolve) => {
            const t = clock.setTimeout(() => done(), FLUSH_TIMEOUT);
            function done() { clock.clearTimeout(t); flushDone = null; resolve(); }
            flushDone = done;
            try { node.port.postMessage({ cmd: "flush" }); } catch (e) { done(); }
          });
        },
        stop() {   // 麥克風關掉，AudioContext 留著
          if (stopped) return;
          stopped = true;
          if (flushDone) flushDone();
          if (node) { node.port.onmessage = null; try { node.disconnect(); } catch (e) { /* 已斷 */ } }
          if (bus) { try { bus.disconnect(); } catch (e) { /* 已斷 */ } }
          if (src) { try { src.disconnect(); } catch (e) { /* 已斷 */ } }
          stopTracks(stream);
          sess.sources = [];
          if (active === sess) active = null;
          if (previewSess === sess) previewSess = null;
          if (silent) { silent = false; emit("problem", { kind: "silent_end", message: "" }); }
          emit("level", { db: -100, silent: false });
        },
      };
      active = sess;
      watch(c);

      function onBlock(d) {
        // 全是 0（硬體靜音、裝置沒有訊號）不當成中斷：照錄，時間軸才不會斷；只提醒使用者
        if (d.zero) zeroMs += d.pcm.length / 16; else zeroMs = 0;
        if (d.zero && !silent && zeroMs >= cfg.silent_warn_sec * 1000) {
          silent = true;
          emit("problem", { kind: "silent", message: TEXT.SILENT });
        } else if (!d.zero && silent) {
          silent = false;
          emit("problem", { kind: "silent_end", message: "" });
        }
        const slot = Math.floor(clock.now() / LEVEL_EVERY);
        if (slot !== levelSlot) { levelSlot = slot; emit("level", { db: levelDb(d.rms), silent: silent }); }
        if (sink) sink.block({ pcm: d.pcm, rms: d.rms, zero: false });
      }

      sess.ready = (async () => {
        try {
          stream = await gum;
        } catch (e) {
          keepOld();
          if (active === sess) active = null;
          throw e;   // 原本的錯誤（NotAllowedError…）：recorder.js 的 captureError 會換成看得懂的話
        }
        if (stopped) { keepOld(); stopTracks(stream); throw new Error(TEXT.STOPPED); }
        const track = stream.getAudioTracks()[0];
        try {
          await loaded;
        } catch (e) {
          let back = false;
          if (old && old.mod && old.ctx.state !== "closed") {
            try { await old.mod; back = true; } catch (e2) { back = false; }
          }
          if (!back) {
            dropOld();
            stopTracks(stream);
            if (active === sess) active = null;
            const err = new Error(TEXT.NO_WORKLET + "：" + errText(e));
            err.network = true;   // 不是麥克風的問題：連不上伺服器
            throw err;
          }
          // 退回舊的 AudioContext（收音程式已經載好）
          const bad = c;
          c = old.ctx;
          loaded = old.mod;
          if (ctx === bad) { ctx = c; mod = loaded; }
          old = null;
          closeCtx(bad);
          watch(c);
          try { quiet(c.resume()); } catch (e3) { /* 等一下再試 */ }
        }
        dropOld();   // 新的可以用：舊的關掉
        if (stopped) { stopTracks(stream); throw new Error(TEXT.STOPPED); }
        src = c.createMediaStreamSource(stream);
        // 混音點：不管麥克風是幾聲道，這裡先合成單聲道，收音程式只讀第 0 聲道
        bus = c.createGain();
        bus.channelCount = 1;
        bus.channelCountMode = "explicit";
        bus.channelInterpretation = "speakers";
        node = new win.AudioWorkletNode(c, "mt-rec", { numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1] });
        node.port.onmessage = (e) => {
          const d = e.data;
          if (d && d.pcm) onBlock(d);
          else if (d && d.flushed && flushDone) flushDone();
          pump();   // 每 0.1 秒一則：分頁被蓋住時，上傳和看門狗靠這個往前走
        };
        src.connect(bus);
        bus.connect(node);
        node.connect(c.destination);   // 輸出全是 0；接到 destination，瀏覽器才會一直呼叫 process
        sess.sources = [{ kind: "mic", node: src, stream: stream }];
        // 麥克風被拔掉。靜音、取消靜音不轉給 recorder：靜音只是一段沒有聲音。試音時沒有 recorder：自己停
        track.onended = () => { if (stopped) return; if (sink) sink.event("ended"); else sess.stop(); };
        sess.label = track.label || "";
        sess.track = track;
        sess.resumeContext();
        if (fellBack) {
          missing = true;
          if (sink) sink.event("device", sess.label);
          emit("problem", { kind: "switched", message: TEXT.GONE + "「" + (sess.label || TEXT.DEFAULT_MIC) + "」" });
        } else if (missing && want) {
          missing = false;   // 選的那一支回來了
          emit("problem", { kind: "none", message: "" });
        }
        return { label: sess.label, sampleRate: c.sampleRate, external: false };
      })();
      quiet(sess.ready);
      return sess;
    }

    const capture = {
      // recorder.js 在使用者按下去的事件裡同步呼叫。opts.ext（手機的「外接麥克風」）用不到
      start(o, sink) {
        o = o || {};
        return open({ gesture: !!o.gesture, fresh: !!o.fresh }, sink);
      },
    };

    const preview = {
      // 一定要在按下去的事件裡呼叫（第一次會問要不要允許麥克風）。開會中不另外開：音量本來就在動
      start() {
        if (active && active !== previewSess) return active.ready.then((info) => ({ label: info.label }));
        let sess;
        try { sess = open({ gesture: true, fresh: false }, null); } catch (e) { return Promise.reject(e); }
        previewSess = sess;
        return sess.ready.then((info) => ({ label: info.label }), (e) => {
          if (previewSess === sess) previewSess = null;
          throw e;
        });
      },
      stop() { const s = previewSess; previewSess = null; if (s) s.stop(); },
      active: () => !!previewSess,
    };

    // ------------------------------------------------ recorder.js 的 env（其他的用它自己的 browserEnv）
    const realVisible = () => !doc || doc.visibilityState !== "hidden";
    const env = {
      capture: capture,
      clock: clock,
      // 預設當成一直看得到：分頁被蓋住時照樣自己恢復、看門狗照跑（設定 honor_visibility 才照瀏覽器說的）
      visible: cfg.honor_visibility ? realVisible : () => true,
      label: "",                         // 伺服器會把來源寫成「瀏覽器收音」
      uaVer: uaVersion(nav.userAgent),
      fetch(url, init) {
        const p = win.fetch(url, init);
        if (p && typeof p.then === "function") p.then(soon, soon);   // 回應到了：到期的計時器馬上跑
        return p;
      },
      // 把頁面的事件接到 recorder。hidden 也要傳：之後如果漏了一段，逐字稿會寫「分頁被蓋住或縮到最小」
      listen(rec) {
        if (doc) doc.addEventListener("visibilitychange", () => rec.lifecycle(doc.visibilityState === "hidden" ? "hidden" : "visible"));
        win.addEventListener("pagehide", () => rec.lifecycle("pagehide"));
        win.addEventListener("pageshow", () => rec.lifecycle("visible"));
        win.addEventListener("online", () => rec.lifecycle("online"));
      },
    };

    const m0 = md();
    if (m0 && typeof m0.addEventListener === "function") {
      m0.addEventListener("devicechange", () => { devices().then((list) => emit("devices", list), () => {}); });   // 插拔麥克風：清單變了
    }

    return {
      env: env, config: cfg,
      devices: devices, permission: permission, select: select, selected: selected,
      preview: preview, on: on, pump: pump,
    };
  }

  return { create, DEFAULTS, TEXT, normConfig, pumpClock, plainClock, uaVersion, levelDb };
});
