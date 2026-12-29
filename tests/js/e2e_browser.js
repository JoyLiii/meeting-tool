// 公司版從頭到尾用的瀏覽器：tests/test_company_e2e.py 叫它跑一次（不是 node --test 的單元測試）。
// 真的 Chrome 或 Edge（headless），麥克風是假的（瀏覽器自己的假裝置，聲音來自 --wav 那個檔），用 DevTools 協定操作真的頁面：
// 貼通行碼 → 試麥克風 → 開始會議 → 出現逐字稿 → 暫停 → 繼續 → （有 --tunnel-ctl）通道斷約 12 秒再接回、不重新整理 → 停止 → 會後列。
//
//   node tests/js/e2e_browser.js --base http://127.0.0.1:<通道的連接埠> --token <通行碼> --wav <檔> --profile <空的資料夾>
//                                [--tunnel-ctl http://127.0.0.1:<控制的連接埠>] [--browser <exe>] [--ctx-rate <取樣率>]
//                                [--wrong-token <不對的通行碼>]
//
// 標準輸出的最後一行是一個 JSON：{"ok": true, "meeting_id": N, "states": [...], "unsent_max": 秒, ...}，
// 或 {"ok": false, "error": "…"}（結束碼 1），或 {"skipped": "no browser"}（結束碼 0）。過程寫在標準錯誤。
//
// - 一定帶 --use-fake-ui-for-media-stream、--use-fake-device-for-media-stream：少了就不啟動，所以不可能開到真的麥克風。
// - 瀏覽器用自己的暫存設定檔（--profile），所有對外的連線都指到一個不存在的代理（127.0.0.1:9），只有本機的連得到。
// - 自己開的瀏覽器一定自己關（照程式編號，連同它的子程式）；不碰別的瀏覽器。
// - 按鈕用頁面自己的 click()（當成使用者操作）；等待看的是頁面自己的狀態（rec.getState()、connected），不是畫面上的字。
// - --ctx-rate：頁面載入前把 AudioContext 換成固定取樣率的（例如 44100：有些電腦的 AudioContext 是 44100 Hz），其他都不動。
// - --wrong-token：先貼這組不對的 → 伺服器關掉連線（4401）、頁面再問一次，然後才貼對的。
"use strict";
const fs = require("fs");
const path = require("path");
const { spawn, spawnSync } = require("child_process");

const MUST = ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"];
const DEADLINE_MS = 210000;     // 整個流程最多這麼久：超過就關掉瀏覽器、回報失敗
const DOWN_MS = 12000;          // 通道斷著的時間
const BAD_WORDS = ["手機", "電腦", "平板", "Claude", "Anthropic", "Tailscale", "Safari"];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = (...a) => process.stderr.write("[e2e] " + a.join(" ") + "\n");

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const k = argv[i];
    if (!k.startsWith("--")) throw new Error("看不懂的參數：" + k);
    const name = k.slice(2);
    if (!["base", "token", "wav", "profile", "tunnel-ctl", "browser", "ctx-rate", "wrong-token"].includes(name)) throw new Error("看不懂的參數：" + k);
    if (i + 1 >= argv.length) throw new Error(k + " 後面要有值");
    out[name] = argv[++i];
  }
  for (const need of ["base", "token", "wav", "profile"]) if (!out[need]) throw new Error("少了 --" + need);
  return out;
}

function findBrowser(arg) {
  const pick = arg || process.env.MT_E2E_BROWSER;
  if (pick) return fs.existsSync(pick) ? pick : null;
  const env = process.env, list = [];
  if (process.platform === "win32") {
    for (const root of [env["ProgramFiles(x86)"], env.ProgramFiles, env.LOCALAPPDATA]) {
      if (!root) continue;
      list.push(path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"));   // Windows 內建 Edge，先找它
    }
    for (const root of [env.ProgramFiles, env["ProgramFiles(x86)"], env.LOCALAPPDATA]) {
      if (!root) continue;
      list.push(path.join(root, "Google", "Chrome", "Application", "chrome.exe"));
    }
  } else if (process.platform === "darwin") {
    list.push("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge");
  } else {
    list.push("/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/microsoft-edge");
  }
  return list.find((p) => fs.existsSync(p)) || null;
}

function browserArgs(a) {
  return ["--headless=new", ...MUST, "--use-file-for-fake-audio-capture=" + a.wav, "--user-data-dir=" + a.profile,
    "--remote-debugging-port=0", "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
    "--disable-component-update", "--disable-sync", "--disable-default-apps", "--disable-extensions", "--mute-audio",
    "--proxy-server=http://127.0.0.1:9", "about:blank"];
}

let child = null, childGone = null;
function launch(exe, args) {
  // 少了任何一個假裝置的旗標就不啟動：這支程式開的瀏覽器不可能用到真的麥克風
  for (const f of MUST) if (!args.includes(f)) throw new Error("沒有 " + f + "：不啟動瀏覽器");
  if (!args.some((x) => x.startsWith("--use-file-for-fake-audio-capture="))) throw new Error("沒有指定假麥克風的聲音檔：不啟動瀏覽器");
  if (!args.some((x) => x.startsWith("--user-data-dir="))) throw new Error("沒有指定暫存的設定檔資料夾：不啟動瀏覽器");
  child = spawn(exe, args, { stdio: "ignore" });
  childGone = new Promise((r) => { child.on("exit", r); child.on("error", r); });
  return child;
}
function killBrowser() {   // 只關自己開的那一個（和它的子程式）
  if (!child || !child.pid || child.exitCode !== null || child.signalCode !== null) return;
  if (process.platform === "win32") spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { stdio: "ignore" });
  else { try { process.kill(child.pid, "SIGKILL"); } catch (e) { /* 已經關了 */ } }
}
process.on("exit", killBrowser);
for (const sig of ["SIGINT", "SIGTERM", "SIGBREAK"]) { try { process.on(sig, () => process.exit(1)); } catch (e) { /* 這個系統沒有 */ } }

async function devtoolsUrl(profile) {   // 瀏覽器把自己挑的連接埠寫在設定檔資料夾裡
  const f = path.join(profile, "DevToolsActivePort");
  const end = Date.now() + 30000;
  while (Date.now() < end) {
    if (child.exitCode !== null) throw new Error("瀏覽器一啟動就結束了（結束碼 " + child.exitCode + "）");
    try {
      const [port, p] = fs.readFileSync(f, "utf8").trim().split(/\r?\n/);
      if (port && p) return `ws://127.0.0.1:${port}${p}`;
    } catch (e) { /* 還沒寫好 */ }
    await sleep(100);
  }
  throw new Error("等不到瀏覽器的 DevTools 連接埠");
}

class CDP {
  constructor(url) { this.url = url; this.id = 0; this.wait = new Map(); this.handlers = []; }
  open() {
    return new Promise((resolve, reject) => {
      const ws = this.ws = new WebSocket(this.url);
      ws.addEventListener("open", () => resolve(this));
      ws.addEventListener("error", () => reject(new Error("連不上瀏覽器的 DevTools")));
      ws.addEventListener("close", () => { for (const w of this.wait.values()) w.reject(new Error("瀏覽器的 DevTools 連線關了")); this.wait.clear(); });
      ws.addEventListener("message", (e) => {
        const m = JSON.parse(e.data);
        if (m.id != null) {
          const w = this.wait.get(m.id);
          if (!w) return;
          this.wait.delete(m.id);
          if (m.error) w.reject(new Error(w.method + "：" + m.error.message)); else w.resolve(m.result);
        } else for (const h of this.handlers) { try { h(m); } catch (err) { log("處理事件出錯", String(err)); } }
      });
    });
  }
  send(method, params, sessionId) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      this.wait.set(id, { resolve, reject, method });
      this.ws.send(JSON.stringify({ id, method, params: params || {}, sessionId }));
    });
  }
  on(fn) { this.handlers.push(fn); }
  close() { try { this.ws.close(); } catch (e) { /* 已關 */ } }
}

// 頁面載入前（只在 --ctx-rate 時）：AudioContext 一律用這個取樣率，並記下每一個建立出來的取樣率
function forceRate(rate) {
  return `(() => { const AC = window.AudioContext; if (!AC) return; const rates = window.__e2eRates = [];
    window.AudioContext = class extends AC { constructor(o) { super(Object.assign({}, o || {}, { sampleRate: ${rate} })); rates.push(this.sampleRate); } }; })();`;
}

async function main() {
  const a = parseArgs(process.argv.slice(2));
  const exe = findBrowser(a.browser);
  if (!exe) { console.log(JSON.stringify({ skipped: "no browser" })); return 0; }
  if (!fs.existsSync(a.wav)) throw new Error("找不到聲音檔：" + a.wav);
  fs.mkdirSync(a.profile, { recursive: true });
  const base = a.base.replace(/\/+$/, ""), ctl = a["tunnel-ctl"] ? a["tunnel-ctl"].replace(/\/+$/, "") : "";
  const rate = a["ctx-rate"] ? Number(a["ctx-rate"]) : 0;
  if (a["ctx-rate"] && !(Number.isInteger(rate) && rate >= 8000 && rate <= 96000)) throw new Error("--ctx-rate 要是 8000 到 96000 的整數");
  const out = { ok: false, browser: path.basename(exe), steps: [] };
  const pageErrors = [], netErrors = [];
  const wsStat = { sockets: 0, frames: 0, pings: 0, max_gap_ms: 0 }, wsLast = new Map();   // 每條連線上，兩則訊息之間最久隔多久
  let cdp = null, sid = null, timer = null;
  const t00 = Date.now();
  const step = (name) => { out.steps.push([name, Date.now() - t00]); log(name, "+" + (Date.now() - t00) + "ms"); };

  launch(exe, browserArgs(a));
  out.browser_pid = child.pid;
  const dead = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(`整個流程超過 ${DEADLINE_MS / 1000} 秒`)), DEADLINE_MS); });
  const flow = (async () => {
    cdp = await new CDP(await devtoolsUrl(a.profile)).open();
    const { targetId } = await cdp.send("Target.createTarget", { url: "about:blank" });
    sid = (await cdp.send("Target.attachToTarget", { targetId, flatten: true })).sessionId;
    const send = (method, params) => cdp.send(method, params, sid);
    cdp.on((m) => {
      if (m.sessionId !== sid) return;
      if (m.method === "Page.javascriptDialogOpening") {   // 「結束這場會議？」：按確定
        out.dialogs = (out.dialogs || []).concat([[m.params.type, m.params.message]]);
        send("Page.handleJavaScriptDialog", { accept: true }).catch(() => {});
      } else if (m.method === "Runtime.exceptionThrown") {
        const d = m.params.exceptionDetails;
        pageErrors.push("例外：" + ((d.exception && (d.exception.description || d.exception.value)) || d.text));
      } else if (m.method === "Log.entryAdded") {
        const e = m.params.entry;
        if (e.source === "security" || /Content Security Policy/i.test(e.text)) pageErrors.push("CSP：" + e.text);
        else if (e.level === "error") netErrors.push(e.source + "：" + e.text + (e.url ? " " + e.url : ""));
      } else if (m.method === "Network.webSocketFrameReceived") {   // 伺服器推送的每一則：沒事也要每秒一則 ping
        const t = m.params.timestamp * 1000, last = wsLast.get(m.params.requestId);
        if (last != null && t - last > wsStat.max_gap_ms) wsStat.max_gap_ms = Math.round(t - last);
        wsLast.set(m.params.requestId, t);
        wsStat.frames++;
        if (/^\{\s*"type"\s*:\s*"ping"\s*\}$/.test(m.params.response.payloadData)) wsStat.pings++;
      } else if (m.method === "Network.webSocketCreated") {
        wsStat.sockets++;
      } else if (m.method === "Network.webSocketClosed") {
        wsLast.delete(m.params.requestId);
      } else if (m.method === "Runtime.consoleAPICalled" && m.params.type === "error") {
        pageErrors.push("console.error：" + m.params.args.map((x) => x.value || x.description || "").join(" "));
      }
    });
    await send("Page.enable"); await send("Runtime.enable"); await send("Log.enable"); await send("Network.enable");
    if (rate) await send("Page.addScriptToEvaluateOnNewDocument", { source: forceRate(rate) });

    const ev = async (expression, gesture) => {
      const r = await send("Runtime.evaluate", { expression, returnByValue: true, userGesture: !!gesture, awaitPromise: true });
      if (r.exceptionDetails) {
        const d = r.exceptionDetails;
        throw new Error("頁面裡執行出錯：" + ((d.exception && d.exception.description) || d.text) + "\n  " + expression.slice(0, 200));
      }
      return r.result.value;
    };
    const look = () => ev(`(() => { const g = (id) => { const e = document.getElementById(id); return e ? e.textContent : null; };
      return { connected: typeof connected === "undefined" ? null : connected, meetingId: typeof meetingId === "undefined" ? null : meetingId,
        rec: typeof rec !== "undefined" && rec ? rec.getState() : null, error: g("error"), rec_line: g("rec-line"), link_err: g("link-err"),
        mic_state: g("mic-state"), token_msg: g("token-msg"), status: g("status") }; })()`).catch((e) => ({ look_failed: String(e.message) }));
    const until = async (what, expression, ms) => {
      const end = Date.now() + ms;
      for (;;) {
        const v = await ev(expression);
        if (v) return v;
        if (Date.now() > end) throw new Error(`等不到「${what}」（${ms / 1000} 秒）：` + JSON.stringify(await look()));
        await sleep(100);
      }
    };
    const click = (id) => ev(`(() => { const b = document.getElementById(${JSON.stringify(id)});
      if (!b) throw new Error("沒有 #${id}"); if (b.disabled) throw new Error("#${id} 不能按"); b.click(); return true; })()`, true);
    const words = async (tag) => {   // 畫面上看得到的字裡有沒有家用版的說法
      const text = await ev("document.body.innerText");
      for (const w of BAD_WORDS) { const at = text.indexOf(w); if (at >= 0) out.bad_words.push(`${tag}：${text.slice(Math.max(0, at - 30), at + 30).replace(/\s+/g, " ")}`); }
    };
    const FINALS = `[...segs.values()].filter((s) => s.kind === "final" && s.source === "room")`;
    out.bad_words = [];

    // 1. 開頁面：沒有通行碼 → 出現貼通行碼的框；收音的兩個檔都載入了
    await send("Page.navigate", { url: base + "/" });
    await until("頁面載入、問通行碼", `document.readyState === "complete" && typeof rec !== "undefined" && !!rec && !!pc
      && !!document.getElementById("token-box") && document.getElementById("token-box").style.display === "block"`, 30000);
    const mark = "m" + Date.now() + "-" + Math.floor(Math.random() * 1e9);
    await ev(`(() => { window.__e2e = { mark: ${JSON.stringify(mark)}, states: [], unsent: 0, level: -100 };
      rec.on((s) => { const x = window.__e2e, a = x.states; if (a[a.length - 1] !== s.state) a.push(s.state); if (s.unsent_sec > x.unsent) x.unsent = s.unsent_sec; });
      pc.on("level", (l) => { if (l.db > window.__e2e.level) window.__e2e.level = l.db; });
      return true; })()`);
    out.flags = await ev(`(() => { const d = document.documentElement.dataset; return { company: d.company, record: d.record, rec_cfg: d.recCfg, remote: d.remote || null }; })()`);
    out.ua = await ev("navigator.userAgent");
    out.connected_before_token = await ev("connected");
    await words("問通行碼");
    step("頁面載入");

    // 2. 貼通行碼、按儲存 → 收到第一則訊息才算連上
    await send("Page.bringToFront");
    const typeToken = async (text) => {
      await ev(`document.getElementById("token-in").focus()`);
      await send("Input.insertText", { text });
      out.token_typed = "insertText";
      if (await ev(`document.getElementById("token-in").value`) !== text) {
        out.token_typed = "value";
        await ev(`(() => { document.getElementById("token-in").value = ${JSON.stringify(text)}; return true; })()`);
      }
      await click("token-save");
    };
    if (a["wrong-token"]) {   // 不對的通行碼：框先收起來去連線，伺服器不認（4401／401）→ 框再出現、不再重連、通行碼沒留著
      await typeToken(a["wrong-token"]);
      await until("通行碼不對，再問一次", `document.getElementById("token-box").style.display === "block"
        && document.getElementById("token-msg").textContent.startsWith("通行碼不對") && document.getElementById("token-in").value === ""`, 20000);
      await sleep(1500);   // 不會自己再連
      out.wrong_token = await ev(`({ msg: document.getElementById("token-msg").textContent, connected: connected, socket: !!ws,
        session: sessionStorage.getItem("mt-token"), local: localStorage.getItem("mt-token"), error: document.getElementById("error").textContent })`);
      step("不對的通行碼被擋下");
    }
    await typeToken(a.token);
    await until("連上伺服器", "connected === true", 20000);
    out.token_store = await ev(`({ session: sessionStorage.getItem("mt-token") === ${JSON.stringify(a.token)}, local: localStorage.getItem("mt-token") })`);
    step("連上伺服器");

    // 3. 試麥克風：音量要動（假麥克風播的是聲音檔）
    await click("mic-test");
    await until("試麥克風有音量", `window.__e2e.level > -40 && parseFloat(document.getElementById("mic-meter").firstElementChild.style.width) > 0`, 20000);
    out.level_db = await ev("window.__e2e.level");
    out.mics = await until("麥克風清單", `(() => { const o = [...document.getElementById("mic").options].map((x) => x.textContent); return o.length && document.getElementById("mic-test").textContent === "停止試音" ? o : null; })()`, 10000);
    step("試麥克風");

    // 4. 開始會議 → 收音中、出現一行逐字稿
    await ev(`(() => { document.getElementById("title").value = "端到端測試"; return true; })()`);
    await click("live");
    await until("收音中", `rec.getState().state === "recording"`, 60000);
    const tRec = Date.now();
    out.meeting_id = await ev("rec.getState().meeting_id");
    await until("第一行逐字稿", `${FINALS}.length >= 1`, 40000);
    await until("畫面上是這一場", "ownRoom() && !!status && status.running === true", 15000);
    out.status_live = await ev(`({ llm: status.llm, sends_data: status.sends_data, devices: status.devices, remote_state: status.remote && status.remote.state })`);
    await words("收音中");
    step("第一行逐字稿");

    // 5. 暫停 → 繼續（上面那一顆按鈕：交給收音程式，不經過伺服器）
    await click("pause");
    const tPause = Date.now();
    await until("已暫停", `rec.getState().state === "paused"`, 15000);
    await until("伺服器也知道暫停了", "!!status && status.paused === true", 15000);
    out.paused_text = await ev(`document.getElementById("paused").textContent`);
    await words("暫停");
    await sleep(1500);
    await click("pause");
    await until("繼續收音", `rec.getState().state === "recording"`, 15000);
    const tResume = Date.now();
    await until("伺服器也知道繼續了", "!!status && status.paused === false", 15000);
    step("暫停、繼續");

    // 6. 通道斷約 12 秒：收音不停、錄音留在瀏覽器；接回之後不用重新整理，自己連上、補傳、逐字稿接著出現
    let known = await ev(`${FINALS}.map((s) => s.seg_id)`);
    if (ctl) {
      const post = async (p) => { const r = await fetch(ctl + p, { method: "POST" }); if (!r.ok) throw new Error("通道的控制 " + p + " 回 " + r.status); };
      await post("/down");
      const tDown = Date.now();
      await until("知道連線斷了", "connected === false", 20000);
      out.link_err_text = await until("畫面寫連線中斷", `document.getElementById("link-err").textContent`, 5000);
      await until("還沒送到的超過 5 秒", "rec.getState().unsent_sec > 5", 20000);
      out.down = { state: await ev("rec.getState().state"), link: await ev("rec.getState().link"), unsent: await ev("rec.getState().unsent_sec") };
      if (out.down.state !== "recording") throw new Error("通道斷的時候收音不該停：" + JSON.stringify(out.down));
      await words("通道斷了");
      const left = DOWN_MS - (Date.now() - tDown);
      if (left > 0) await sleep(left);
      known = await ev(`${FINALS}.map((s) => s.seg_id)`);
      const unsentAtUp = await ev("rec.getState().unsent_sec");
      await post("/up");
      const tUp = Date.now();
      out.tunnel = { down_ms: tUp - tDown, unsent_at_up: unsentAtUp };
      await until("通道接回後自己連上", "connected === true", 40000);
      out.tunnel.reconnect_ms = Date.now() - tUp;
      await until("補傳完", "rec.getState().unsent_sec < 2", 40000);
      out.tunnel.drained_ms = Date.now() - tUp;
      await until("通道接回後的逐字稿", `${FINALS}.some((s) => !${JSON.stringify(known)}.includes(s.seg_id))`, 40000);
      if (await ev("rec.getState().state") !== "recording") throw new Error("通道接回之後應該還在收音");
      step("通道斷了又接回");
    } else {
      await until("繼續之後的逐字稿（三行）", `${FINALS}.filter((s) => !${JSON.stringify(known)}.includes(s.seg_id)).length >= 3`, 60000);
      step("繼續之後的逐字稿");
    }

    // 7. 停止（問「結束這場會議？」→ 確定）→ 送完、已結束、出現會後列
    await click("stop");
    const tStop = Date.now();
    await until("已結束", `rec.getState().state === "ended"`, 60000);
    await until("會後列", `document.getElementById("after").classList.contains("on")`, 30000);
    await words("結束後");
    step("結束");

    const end = await ev(`({ mark: window.__e2e.mark, states: window.__e2e.states, unsent: window.__e2e.unsent, rates: window.__e2eRates || null,
      state: rec.getState(), finals: ${FINALS}.length, rows: document.querySelectorAll("#transcript .seg").length,
      after: document.getElementById("after-info").textContent, error: document.getElementById("error").textContent,
      rec_line: document.getElementById("rec-line").textContent, origin: performance.timeOrigin })`);
    if (end.mark !== mark) throw new Error("頁面中途重新載入過");
    out.no_reload = true;
    out.states = end.states; out.unsent_max = end.unsent; out.finals = end.finals; out.rows = end.rows;
    out.after = end.after; out.error_text = end.error; out.rec_line = end.rec_line; out.final_state = end.state;
    out.rec_ms = (tPause - tRec) + (tStop - tResume);
    // 頁面用的取樣率：指定了就看建立出來的每一個 AudioContext；沒指定就問這個瀏覽器預設給多少（頁面的就是這個）
    out.ctx_rate_forced = rate || null;
    out.sample_rate = rate ? end.rates : await ev(`(async () => { const c = new AudioContext(); const r = c.sampleRate; await c.close(); return [r]; })()`);
    out.page_errors = pageErrors; out.net_errors = netErrors.slice(0, 40); out.ws = wsStat;
    if (pageErrors.length) throw new Error("頁面有錯誤：" + pageErrors.slice(0, 5).join("｜"));
    out.ok = true;
  })();

  try {
    await Promise.race([flow, dead]);
  } catch (e) {
    out.ok = false; out.error = String((e && e.message) || e);
    out.page_errors = pageErrors; out.net_errors = netErrors.slice(0, 40);
  } finally {
    clearTimeout(timer);
    flow.catch(() => {});
    if (cdp) { try { await Promise.race([cdp.send("Browser.close"), sleep(2000)]); } catch (e) { /* 等一下照程式編號關 */ } cdp.close(); }
    await Promise.race([childGone, sleep(3000)]);
    killBrowser();
    await Promise.race([childGone, sleep(5000)]);
    out.browser_exited = child.exitCode !== null || child.signalCode !== null;
  }
  console.log(JSON.stringify(out));
  return out.ok ? 0 : 1;
}

main().then((code) => process.exit(code), (e) => {
  killBrowser();
  console.log(JSON.stringify({ ok: false, error: String((e && e.message) || e) }));
  process.exit(1);
});
