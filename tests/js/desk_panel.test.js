// 公司小程式版的面板（index.html 在 <html> 有 data-desk 時的樣子）：分析的選項、收起來的功能、狀態列的格子、
// 「資料去向」的句子、會後摘要的對話框，以及最後的「走一遍」：畫面上看得到的字不可以提到 Claude、Anthropic、錢，
// 也不可以說「在這台電腦辨識」「不連網」（小程式版的語音一定會送到公司的模型服務）。
// 用 panel.test.js 的假 DOM 和 boot()；沒有瀏覽器、沒有網路。主機和模型的名字都是虛構的。
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { boot, connected, liveStatus, settle, plain } = require("./panel.test.js");

const HOST = "gw.example";
const ATTRS = { "data-desk": "1", "data-desk-host": HOST, "data-desk-http": "", "data-desk-stt": "whisper-test",
  "data-desk-chat": "qwen-test", "data-desk-sum": "qwen-sum" };
const URL_ = "http://127.0.0.1:18780/#token=t0ken";   // 只是假 location 裡的字串，不會真的連
const KEY = { configured: true, source: "keyring", host: HOST, desk: true };
const ASR = { provider: "gateway", host: HOST, model: "whisper-test", origin: "https://" + HOST };
const CHAT = { provider: "gateway", host: HOST, model: "qwen-test", origin: "https://" + HOST };
const DEV = { sys: "喇叭", mic: "麥克風" };
const OFFLINE = "連不上公司的模型服務（請確認這台電腦連著公司網路）";
const AUTH = "公司的模型服務不接受這把金鑰（可能打錯、過期或沒有權限）";
// 下面幾句和程式裡的一模一樣（meeting_tool/desk/shared.py 的 SETUP_HOW、CLAUDE_REPLY、CLAUDE_STOPPED，desk/chat.py 的 TOO_LONG、REFUSED）。
// 重新設定的指令寫的是 desk-start.cmd：公司的電腦上套件只裝在 .venv 裡，「python -m meeting_tool.desk」在那裡不能用
const SETUP_HOW = "在會議助手的資料夾開終端機，執行 .\\desk-start.cmd --setup";
const CLAUDE_SAID = "公司的模型服務回報這次是 Claude 回答的，已停止使用這個模型。要換模型請重新設定：" + SETUP_HOW;
const CLAUDE_STOPPED = "這個模型已經停用，這次沒有送出（公司的模型服務先前回報過是 Claude 回答的）。要換模型請重新設定：" + SETUP_HOW;
const SETUP_TIP = "還沒有設定公司的模型服務，或金鑰不見了。請關掉程式，" + SETUP_HOW;
const TOO_LONG = "這次要給模型讀的內容太長";
const REFUSED = "模型拒絕回答";
// 模型有回覆、但回覆不能用的那幾句（desk/chat.py、ask.py、summary.py）：這些才說「格式不對」「回覆不能用」
const ASK_FORMAT = ["不是合法的 JSON：Expecting value: line 1 column 1 (char 0)", "沒有回答", "模型的回覆不是約定的格式", "模型的回覆太長被截斷",
  "模型服務回覆的格式看不懂", "模型沒有正常結束：length"];
const SUM_FORMAT = ["會後摘要不是合法的 JSON：Expecting value: line 1 column 1 (char 0)", "會後摘要的格式不對：缺少欄位", "會後摘要是空的",
  "模型的回覆不是約定的格式", "模型的回覆太長被截斷", "模型沒有正常結束：length"];
const FORBIDDEN = ["Claude", "Anthropic", "$", "花費", "費用", "這台電腦辨識", "本機", "不連網"];
const EST = { meeting_id: 7, content_hash: "h1", host: HOST, model: "qwen-sum", needs_consent: true, key: KEY, reason: "", todo_sec: 0,
  marks: 1, questions: 1, terms: 2, llm: "qwen-test", estimate: { segments: 12, chars: 3400, masked: 1, tokens_in: 5200, usd_low: 0, usd_high: 0 } };

function deskBoot(opts) {
  opts = opts || {};
  const routes = Object.assign({ "GET /api/key": () => ({ status: 200, body: opts.key || KEY }) }, opts.routes || {});
  return boot({ url: URL_, attrs: Object.assign({}, ATTRS, opts.attrs || {}), routes, storage: opts.storage });
}
// 一則完整畫面（欄位和伺服器的 snapshot 一樣）
function snapshot(extra) {
  return Object.assign({ type: "snapshot", meeting_id: null, meta: {}, segments: [], items: [], hidden: [], translations: {}, questions: [],
    pins: [], project: null, searches: [], recaps: [], screens: [], screen_uses: [], marks: [], summary: null, after: null, view: false,
    status: null, error: "", summary_job: null, key: KEY, remote: { enabled: false },
    desk: { host: HOST, plain_http: false, stt_model: "whisper-test", chat_model: "qwen-test", summary_model: "qwen-sum" } }, extra || {});
}
async function deskPage(opts, snap) {
  const env = deskBoot(opts);
  await connected(env, snapshot(snap));
  return env;
}
async function show(env, extra) { env.ws().msg(snapshot(extra)); await settle(); }
const chips = (env) => env.$("status").children.map((c) => [c.textContent, c.className, c.title]);
const chip = (env, label) => chips(env).find(([t]) => t.startsWith(label + " "));
const liveDesk = (extra) => liveStatus(Object.assign({ devices: DEV, llm: "qwen-test", sends_data: true, dest: CHAT, asr_dest: ASR, ask: true,
  translate: "qwen-test", tr_pending: 0, tr_done: 3, last_round_t: 30, last_round_ok: true, last_error: "", consecutive_failures: 0,
  offline: false, unanalyzed: 0, segments: 8, items: 3, cost_usd: 0, cache_saved_usd: 0, recap: "rc-1",
  usage: { analysis: { input: 900, cache_write: 0, cache_read: 0 }, translate: { input: 300, cache_write: 0, cache_read: 0 } } }, extra || {}));
const viewStatus = (extra) => Object.assign({ view: true, running: false, mode: "live", llm: "qwen-test", duration: 600, segments: 12, items: 3,
  cost_meeting: 0, cost_summary: 0, cost_unknown: 7, asr_dest: ASR }, extra || {});
const afterRow = (extra) => Object.assign({ meeting_id: 7, title: "週會", started_at: "2026-12-19T06:00:00+00:00", mode: "live", llm: "qwen-test",
  dest: CHAT, asr_dest: ASR, replay_of: "", ended: true, duration: 600, reason: "" }, extra || {});
const summaryOf = (extra) => Object.assign({ data: { overview: [{ text: "操作手冊下週四發布", segs: [] }], topics: [], decisions: [], todos: [],
  open_questions: [], marks: [], spelling: [], transcript_notes: [] }, model: "qwen-sum", version: "sm-1", effort: "none", cost: null,
  created_at: "2026-12-19T07:10:00+00:00", dropped: {}, origin: "gateway", stale: false, note: "" }, extra || {});
const finished = (extra) => Object.assign({ meeting_id: 7, view: true, status: viewStatus(), after: afterRow(), summary: summaryOf() }, extra || {});

// ---- 走一遍：畫面上看得到的每一個字 ----
function isHidden(e) {
  for (let n = e; n && n.nodeType === 1; n = n.parentNode) {
    if (n.hasAttribute("hidden")) return true;
    // 程式設過 style.display 就看它（真的瀏覽器裡會蓋掉 HTML 寫的）；沒設過才看 HTML 裡寫的 style
    const d = n.style && n.style.display !== undefined ? n.style.display : (/display\s*:\s*none/.test(n.getAttribute("style") || "") ? "none" : "");
    if (d === "none") return true;
  }
  return false;
}
function visibleTexts(env) {
  const out = [];
  for (const e of env.doc.body.descendants()) {
    if (e.localName === "script" || e.localName === "style" || isHidden(e)) continue;
    for (const n of e.childNodes) if (n.nodeType === 3 && n.data.trim()) out.push([e.id || e.localName, n.data.trim()]);
    for (const a of ["title", "placeholder"]) if (e.getAttribute(a)) out.push([`${e.id || e.localName}@${a}`, e.getAttribute(a)]);
  }
  return out;
}
function walk(env, where) {
  const texts = visibleTexts(env);
  assert.ok(texts.length > 30, where + "：應該走得到畫面上的字");
  const bad = texts.filter(([, t]) => FORBIDDEN.some((w) => t.includes(w)));
  assert.deepEqual(bad, [], `${where}：畫面上有小程式版不該出現的字`);
}

// ================================================================ 開會前的設定
test("小程式版：分析的選項是公司的模型和只辨識，預設公司的模型；送出的是 analysis: company，記在自己的名字底下", async () => {
  const env = deskBoot({ storage: { analysis: "claude" }, routes: { "POST /api/live/start": () => ({ status: 200, body: { meeting_id: 9 } }) } });
  await connected(env, snapshot());
  const sel = env.$("analysis");
  assert.deepEqual(sel.options.map((o) => [o.value, o.textContent]), [["company", "公司的模型：分析＋翻譯"], ["none", "只辨識（不分析）"]]);
  assert.equal(sel.value, "company");                                      // 家用記著的 claude 不會讓這裡變成別的
  assert.equal(sel.parentElement.title, "選「公司的模型」時，逐字稿會送到公司的模型服務做分析和翻譯；選「只辨識」時只有語音會送去辨識");
  assert.deepEqual(env.fetches.map((f) => f.url).sort(), ["/api/devices", "/api/glossaries", "/api/key", "/api/meetings", "/api/unfinished"]);
  assert.equal(env.ws().url, "ws://127.0.0.1:18780/ws");
  assert.equal(env.scripts().length, 0);                                   // 不載入任何別的檔案
  env.$("title").value = "週會";
  env.$("live").click();
  await settle();
  const req = env.calls("/api/live/start")[0];
  assert.equal(req.body.analysis, "company");
  assert.deepEqual([req.body.pins, req.body.project, req.body.screen_send, req.body.sources], [[], null, false, ["sys", "mic"]]);
  assert.equal(req.headers["X-Token"], "t0ken");
  assert.equal(env.win.localStorage.getItem("desk-analysis"), "company");
  assert.equal(env.win.localStorage.getItem("analysis"), "claude");        // 家用的那個名字沒有被改寫
  assert.equal(env.text("error"), "");
});

test("小程式版：記著「只辨識」就留著；選了只辨識送出 analysis: none", async () => {
  const env = deskBoot({ storage: { "desk-analysis": "none" }, routes: { "POST /api/live/start": () => ({ status: 200, body: { meeting_id: 9 } }) } });
  await connected(env, snapshot());
  assert.equal(env.$("analysis").value, "none");
  assert.equal(env.$("analysis").options.length, 2);
  env.$("live").click();
  await settle();
  assert.equal(env.calls("/api/live/start")[0].body.analysis, "none");
  for (const keep of ["company", "claude", "別的", ""]) {                   // 記著別的（或沒記）：都是公司的模型
    const e2 = deskBoot({ storage: keep ? { "desk-analysis": keep } : {} });
    await settle();
    assert.equal(e2.$("analysis").value, "company", keep);
  }
});

test("小程式版：沒有設定分析用的模型時只有「只辨識」一個選項", async () => {
  const env = await deskPage({ attrs: { "data-desk-chat": "", "data-desk-sum": "" }, storage: { "desk-analysis": "company" } });
  assert.deepEqual(env.$("analysis").options.map((o) => [o.value, o.textContent]), [["none", "只辨識（不分析）"]]);
  assert.equal(env.$("analysis").value, "none");
  assert.equal(env.$("summary-head").title, "會議結束後由公司的模型整理整場逐字稿。點一下標題收合或展開");
  walk(env, "沒有分析模型的首頁");
});

test("小程式版：釘選檔案、專案資料夾、畫面、重播收起來；過去的會議和開啟還在", async () => {
  const env = await deskPage();
  for (const id of ["pin-btn", "proj-btn", "screen-send-l", "screen-btn", "start"]) {
    assert.ok(env.$(id).hidden, id);
    assert.ok(env.$(id).classList.contains("co-hide"), id);                // 樣式表裡有 display 的元素也一定收得起來
  }
  const speed = env.$("speed").parentElement;
  assert.ok(speed.localName === "label" && speed.hidden && speed.classList.contains("co-hide"));
  assert.equal(env.$("screen-send").checked, false);
  for (const id of ["pins", "proj", "screen"]) assert.equal(env.$(id).style.display, "none", id);
  for (const id of ["source", "open", "live", "terms-btn", "glossary", "language", "title", "src-sys", "src-mic", "tech", "zh", "exp-btn", "sum-btn"]) {
    const e = env.$(id);
    assert.ok(!e.hidden && !e.classList.contains("co-hide") && !(e.parentElement.hidden), id);
  }
  assert.equal(env.$("open").title, "開啟這場會議來看（不會改動、不會送出），可以產生會後摘要、下載紀錄");
});

// ================================================================ 狀態列
test("小程式版：沒有「Claude 金鑰」那一格，改成「公司模型」；還沒設定時寫出要執行什麼", async () => {
  const env = await deskPage();
  assert.deepEqual(chip(env, "公司模型"), ["公司模型 已設定（gw.example）", "chip ok", ""]);
  assert.ok(!chips(env).some(([t]) => /Claude|金鑰/.test(t)));
  assert.equal(chips(env).filter(([t]) => t.startsWith("連線 ")).length, 1);   // https：沒有「沒有加密」那一格
  // 會議進行中不顯示（和家用的金鑰那一格一樣），結束後、檢視時顯示
  await show(env, { meeting_id: 5, status: liveDesk() });
  assert.equal(chip(env, "公司模型"), undefined);
  await show(env, { meeting_id: 5, status: liveDesk({ running: false }) });
  assert.ok(chip(env, "公司模型"));
  await show(env, finished());
  assert.ok(chip(env, "公司模型"));

  const no = await deskPage({ key: { configured: false, source: null, host: HOST, desk: true } },
    { key: { configured: false, source: null, host: HOST, desk: true } });
  assert.deepEqual(chip(no, "公司模型"), ["公司模型 還沒設定", "chip bad", SETUP_TIP]);
  assert.equal(SETUP_TIP, "還沒有設定公司的模型服務，或金鑰不見了。請關掉程式，在會議助手的資料夾開終端機，執行 .\\desk-start.cmd --setup");
  assert.ok(!chips(no).some(([t]) => /Claude/.test(t)));
});

test("小程式版：模型服務是 http 時多一格「連線 沒有加密（http）」", async () => {
  const env = await deskPage({ attrs: { "data-desk-http": "1" } });
  assert.ok(chips(env).some(([t, c]) => t === "連線 沒有加密（http）" && c === "chip warn"));
  await show(env, finished());
  assert.ok(chips(env).some(([t, c]) => t === "連線 沒有加密（http）" && c === "chip warn"));
});

test("小程式版：「資料去向」照實寫語音和逐字稿送到哪裡（有專有名詞時也寫出來），都是提醒的顏色", async () => {
  const env = await deskPage();
  await show(env, { meeting_id: 5, status: liveDesk() });
  assert.deepEqual(chip(env, "資料去向").slice(0, 2),
    ["資料去向 語音和逐字稿送到公司的模型服務（gw.example）：whisper-test 辨識、qwen-test 分析與翻譯", "chip warn"]);
  await show(env, { meeting_id: 5, meta: { terms: JSON.stringify(["DemoTool", "範例平台"]) }, status: liveDesk() });
  assert.deepEqual(chip(env, "資料去向").slice(0, 2),
    ["資料去向 語音、專有名詞和逐字稿送到公司的模型服務（gw.example）：whisper-test 辨識、qwen-test 分析與翻譯", "chip warn"]);
  // 只辨識：語音還是會送出去，所以不是綠色
  const off = { llm: "none", sends_data: false, dest: null, translate: "", ask: false, last_round_t: null, usage: {} };
  await show(env, { meeting_id: 5, status: liveDesk(off) });
  assert.deepEqual(chip(env, "資料去向").slice(0, 2), ["資料去向 語音送到公司的模型服務（gw.example）辨識（whisper-test）；不分析", "chip warn"]);
  await show(env, { meeting_id: 5, meta: { terms: JSON.stringify(["DemoTool"]) }, status: liveDesk(off) });
  assert.deepEqual(chip(env, "資料去向").slice(0, 2),
    ["資料去向 語音和專有名詞送到公司的模型服務（gw.example）辨識（whisper-test）；不分析", "chip warn"]);
  // 專有名詞有沒有跟著語音送出去，看伺服器記下的實際情形（terms_sent），不是看有沒有列：公司的語音辨識不收的時候不能寫成有送
  const listed = { terms: JSON.stringify(["DemoTool", "範例平台"]) };
  await show(env, { meeting_id: 5, meta: listed, status: liveDesk({ terms_sent: false }) });
  assert.deepEqual(chip(env, "資料去向").slice(0, 2),
    ["資料去向 語音和逐字稿送到公司的模型服務（gw.example）：whisper-test 辨識、qwen-test 分析與翻譯", "chip warn"]);
  await show(env, { meeting_id: 5, meta: listed, status: liveDesk(Object.assign({ terms_sent: false }, off)) });
  assert.deepEqual(chip(env, "資料去向").slice(0, 2), ["資料去向 語音送到公司的模型服務（gw.example）辨識（whisper-test）；不分析", "chip warn"]);
  await show(env, { meeting_id: 5, meta: listed, status: liveDesk({ terms_sent: true }) });
  assert.match(chip(env, "資料去向")[0], /^資料去向 語音、專有名詞和逐字稿送到公司的模型服務/);
  assert.equal(chip(env, "專有名詞")[0], "專有名詞 2 個");                  // 列了幾個照樣顯示
  await show(env, finished({ meta: listed, status: viewStatus({ terms_sent: false }) }));   // 看已經結束的會議也一樣
  assert.ok(!chip(env, "資料去向") || !chip(env, "資料去向")[0].includes("專有名詞"));
  // 主機和模型看這場會議記下的，不是現在的設定；還沒有紀錄時才用設定的
  const was = { provider: "gateway", host: "old-gw.example", model: "whisper-old", origin: "https://old-gw.example" };
  await show(env, { meeting_id: 5, status: liveDesk({ asr_dest: was, dest: Object.assign({}, CHAT, { host: "old-gw.example", model: "qwen-old" }) }) });
  assert.equal(chip(env, "資料去向")[0], "資料去向 語音和逐字稿送到公司的模型服務（old-gw.example）：whisper-old 辨識、qwen-old 分析與翻譯");
  await show(env, { meeting_id: 5, status: liveDesk(Object.assign({}, off, { asr_dest: undefined })) });
  assert.equal(chip(env, "資料去向")[0], "資料去向 語音送到公司的模型服務（gw.example）辨識（whisper-test）；不分析");
  // 檢視已結束的會議
  await show(env, finished());
  assert.deepEqual(chip(env, "資料去向").slice(0, 2), ["資料去向 檢視已結束的會議，不會送出", "chip ok"]);
});

test("小程式版：沒有任何花費、快取的格子（已結束的會議有 cost_unknown: 7 也一樣）", async () => {
  const env = await deskPage();
  const money = () => chips(env).filter(([t]) => /花費|快取|\$|無法計算/.test(t));
  await show(env, { meeting_id: 5, status: liveDesk({ cost_usd: 1.2345, cache_saved_usd: 0.5,
    usage: { analysis: { input: 900, cache_write: 100, cache_read: 4000 } } }) });
  assert.deepEqual(money(), []);
  assert.ok(chip(env, "條目") && chip(env, "逐字稿"));
  await show(env, finished({ status: viewStatus({ cost_meeting: 0.42, cost_summary: 0.31, cost_unknown: 7 }) }));
  assert.deepEqual(money(), []);
  assert.ok(!chips(env).some(([t]) => t.startsWith("開會時的花費") || t.startsWith("會後摘要 ")));
  assert.doesNotMatch(env.text("sum-meta"), /花費|\$/);
  assert.match(env.text("sum-meta"), /^qwen-sum · sm-1 · none · /);
});

test("小程式版：分析連不上時寫「公司的模型服務」，原因放在提示；一輪失敗就寫出原因", async () => {
  const env = await deskPage();
  await show(env, { meeting_id: 5, status: liveDesk({ offline: true, unanalyzed: 4, last_round_ok: false, consecutive_failures: 2,
    last_error: "offline: " + OFFLINE }) });
  assert.deepEqual(chip(env, "分析"), ["分析 連不上公司的模型服務，逐字稿照常；4 句等恢復後補分析", "chip bad", OFFLINE]);
  await show(env, { meeting_id: 5, status: liveDesk({ last_round_ok: false, consecutive_failures: 1, last_error: "bad_output: " + AUTH }) });
  assert.deepEqual(chip(env, "分析").slice(0, 2), ["分析 這一輪沒有成功：" + AUTH, "chip bad"]);
  assert.deepEqual(chip(env, "上次分析").slice(0, 2), ["上次分析 00:30 失敗", "chip bad"]);
  await show(env, { meeting_id: 5, status: liveDesk({ last_round_ok: false, consecutive_failures: 1, last_error: "error: RuntimeError: " + "很長".repeat(60) }) });
  assert.equal(chip(env, "分析")[0], "分析 這一輪沒有成功：" + ("RuntimeError: " + "很長".repeat(60)).slice(0, 80));
  await show(env, { meeting_id: 5, status: liveDesk({ catching_up: true, offline: true, last_error: "offline: " + OFFLINE }) });
  assert.deepEqual(chip(env, "分析").slice(0, 2), ["分析 斷網後補分析中", "chip warn"]);
  await show(env, { meeting_id: 5, status: liveDesk() });                  // 上一輪成功：沒有這一格
  assert.equal(chip(env, "分析"), undefined);
});

test("小程式版：翻譯連不上、失敗時的格子", async () => {
  const env = await deskPage();
  await show(env, { meeting_id: 5, status: liveDesk({ tr_error: "offline: " + OFFLINE, tr_pending: 3 }) });
  assert.deepEqual(chip(env, "翻譯"), ["翻譯 連不上公司的模型服務，恢復後補翻（3 句）", "chip bad", OFFLINE]);
  await show(env, { meeting_id: 5, status: liveDesk({ tr_error: "error: BadOutput: " + AUTH + "，" + "補充".repeat(40) }) });
  assert.equal(chip(env, "翻譯")[0], "翻譯 失敗，稍後重試：" + ("BadOutput: " + AUTH + "，" + "補充".repeat(40)).slice(0, 60));
  await show(env, { meeting_id: 5, status: liveDesk() });
  assert.deepEqual(chip(env, "翻譯").slice(0, 2), ["翻譯 即時", "chip ok"]);
});

// ================================================================ 提問、會後摘要
test("小程式版：提問的提示字和沒有回答的原因", async () => {
  const env = await deskPage();
  assert.equal(env.$("ask").placeholder, "會議進行中、分析選「公司的模型」時可以提問");
  await show(env, { meeting_id: 5, status: liveDesk(), questions: [
    { id: 1, text: "sandbox 是什麼？", t: 12, status: "offline: " + OFFLINE },
    { id: 2, text: "第二題", t: 20, status: "bad_output: 格式不對" }] });
  assert.equal(env.$("ask").placeholder, "問公司的模型，例如：他剛剛說的 sandbox 是什麼？");
  const answers = env.$("qa-list").querySelectorAll(".a").map((a) => a.textContent);
  assert.deepEqual(answers, ["沒有回答：" + OFFLINE + "。可以再問一次。", "沒有回答：格式不對。"]);
});

test("小程式版：提問失敗的原因照實寫（金鑰、內容太長、回報是 Claude）；只有回覆真的不能用才說格式不對", async () => {
  const env = await deskPage();
  const ask = async (statuses) => {
    await show(env, { meeting_id: 5, status: liveDesk(), questions: statuses.map((s, i) => ({ id: i + 1, text: "第 " + (i + 1) + " 題", t: 10 + i, status: s })) });
    return env.$("qa-list").querySelectorAll(".a").map((a) => a.textContent);
  };
  assert.deepEqual(await ask(["bad_output: " + AUTH, "bad_output: " + CLAUDE_SAID, "bad_output: " + TOO_LONG, "bad_output: " + REFUSED]),
    ["沒有回答：" + AUTH + "。", "沒有回答：" + CLAUDE_SAID, "沒有回答：" + TOO_LONG + "。", "沒有回答：" + REFUSED + "。"]);
  // 再問一次也不會好的事，不叫人再問一次
  for (const a of env.$("qa-list").querySelectorAll(".a")) assert.ok(!a.textContent.includes("再問一次") && !a.textContent.includes("格式不對"), a.textContent);
  // 模型有回覆、但回覆不能用：照舊
  assert.deepEqual(await ask(ASK_FORMAT.map((s) => "bad_output: " + s)), ASK_FORMAT.map(() => "沒有回答：模型的回覆格式不對。可以再問一次。"));
  // 開關扳下之後才問的：沒有送出去，寫的是「已經停用、這次沒有送出」，不是「這次是 Claude 回答的」
  assert.deepEqual(await ask(["bad_output: " + CLAUDE_STOPPED]), ["沒有回答：" + CLAUDE_STOPPED]);
});

test("小程式版：這一題只讀了後面一段逐字稿時，回答下面寫從哪裡開始讀的", async () => {
  const env = await deskPage();
  const meta = () => env.$("qa-list").querySelectorAll(".m").map((m) => m.textContent);
  await show(env, { meeting_id: 5, status: liveDesk(), questions: [
    { id: 1, text: "第 1 項討論的是什麼？", t: 3300, status: "ok", answer: "後半段沒有提到。", source_segs: [], cut_t: 754.2 },
    { id: 2, text: "整場都讀得到的一題", t: 3310, status: "ok", answer: "有。", source_segs: [] }] });
  const [cut, whole] = meta();
  assert.ok(cut.includes("只讀了 12:34 之後的逐字稿"), cut);
  assert.ok(!whole.includes("只讀了"), whole);
  const note = env.$("qa-list").querySelectorAll(".m")[0].children.find((c) => c.textContent.startsWith("只讀了"));
  assert.equal(note.title, "會議比較長，模型一次讀不下整場：這一題只帶了最近的一段，更早的內容模型沒有看到");
  // 會議中推送過來的回答也一樣
  env.ws().msg({ type: "answer", question: { id: 3, text: "第三題", t: 3320, status: "ok", answer: "好。", source_segs: [], cut_t: 0 } });
  await settle();
  assert.ok(meta()[2].includes("只讀了 00:00 之後的逐字稿"), meta()[2]);
  for (const m of meta()) for (const w of FORBIDDEN) assert.ok(!m.includes(w), m);
});

test("家用：提問、會後摘要失敗的句子和以前一樣（小程式版的寫法不會跑到家用）", async () => {
  const env = boot({ url: URL_, routes: { "GET /api/key": () => ({ status: 200, body: { configured: true, source: "keyring", host: "api.anthropic.com" } }) } });
  await connected(env, Object.assign(snapshot(), { desk: undefined, key: { configured: true, source: "keyring", host: "api.anthropic.com" } }));
  const st = liveStatus({ devices: DEV, llm: "claude-haiku-4-5", sends_data: true, ask: true });
  env.ws().msg(Object.assign(snapshot(), { desk: undefined, meeting_id: 5, status: st, questions: [
    { id: 1, text: "一", t: 1, status: "bad_output: " + AUTH }, { id: 2, text: "二", t: 2, status: "bad_output: " + TOO_LONG },
    { id: 3, text: "三", t: 3, status: "offline: " + OFFLINE }, { id: 4, text: "四", t: 4, status: "error: RuntimeError: boom" }] }));
  await settle();
  assert.deepEqual(env.$("qa-list").querySelectorAll(".a").map((a) => a.textContent), [
    "沒有回答：模型的回覆格式不對。可以再問一次。", "沒有回答：模型的回覆格式不對。可以再問一次。",
    "沒有回答：連不上 Anthropic。網路恢復後可以再問一次。", "沒有回答：RuntimeError: boom"]);
  assert.ok(!env.$("qa-list").querySelectorAll(".m").some((m) => m.textContent.includes("只讀了")));   // 家用的問答沒有這一欄
  env.ws().msg(Object.assign(snapshot(), { desk: undefined, meeting_id: 7, view: true, status: viewStatus({ llm: "claude-haiku-4-5", asr_dest: undefined }),
    after: afterRow({ llm: "claude-haiku-4-5", dest: null, asr_dest: undefined }),
    summary: { data: null, last_error: { status: "bad_output: " + AUTH, model: "claude-opus-4-7", cost: null } } }));
  await settle();
  assert.equal(env.text("after-note"), "上一次沒有產生成功：模型的回覆不能用（" + AUTH + "），沒有存成摘要；可以再按一次（會再付一次費用）。");
});

test("小程式版：會後列和摘要失敗的說明沒有 Claude、沒有錢", async () => {
  const env = await deskPage();
  await show(env, finished({ summary: null }));
  assert.match(env.text("after-info"), /^#7 週會 · .* · 10 分鐘 · 開會時用 qwen-test 分析$/);
  assert.equal(env.$("sum-btn").title, "把整場逐字稿送給公司的模型（qwen-sum）整理；按了會先顯示要送出的內容");
  await show(env, finished({ after: afterRow({ dest: null, llm: "none" }), summary: null }));
  assert.match(env.text("after-info"), / · 開會時只辨識$/);
  // 上一次失敗：連不上
  await show(env, finished({ summary: { data: null, last_error: { status: "offline: " + OFFLINE, model: "qwen-sum", cost: 0.52 } } }));
  assert.equal(env.text("after-note"), "上一次沒有產生成功：沒有產生摘要：" + OFFLINE + "。可以再按一次。");
  // 上一次失敗：回覆不能用（家用的句子最後有「會再付一次」那一句，這裡沒有）
  await show(env, finished({ summary: { data: null, last_error: { status: "bad_output: 回覆被截斷", model: "qwen-sum", cost: null } } }));
  assert.equal(env.text("after-note"), "上一次沒有產生成功：沒有產生摘要：回覆被截斷。");
  for (const why of SUM_FORMAT) {        // 模型有回覆、但回覆不能用：照舊說「回覆不能用」、可以再按一次
    await show(env, finished({ summary: { data: null, last_error: { status: "bad_output: " + why, model: "qwen-sum", cost: null } } }));
    assert.equal(env.text("after-note"), `上一次沒有產生成功：模型的回覆不能用（${why}），沒有存成摘要；可以再按一次。`);
  }
  // 不是回覆的問題（金鑰不被接受、內容太長、回報是 Claude 回答的）：那一句就是原因，照實寫，不叫人再按一次
  for (const why of [AUTH, TOO_LONG, REFUSED]) {
    await show(env, finished({ summary: { data: null, last_error: { status: "bad_output: " + why, model: "qwen-sum", cost: null } } }));
    assert.equal(env.text("after-note"), "上一次沒有產生成功：沒有產生摘要：" + why + "。");
  }
  await show(env, finished({ summary: { data: null, last_error: { status: "bad_output: " + CLAUDE_SAID, model: "qwen-sum", cost: null } } }));
  assert.equal(env.text("after-note"), "上一次沒有產生成功：沒有產生摘要：" + CLAUDE_SAID);
  await show(env, finished({ summary: { data: null, last_error: { status: "bad_output: " + AUTH, model: "qwen-sum", cost: null } } }));
  await show(env, finished({ summary: { data: null, interrupted: true } }));
  assert.equal(env.text("after-note"), "上一次產生沒有留下結果（程式中途被關掉）；可以再按一次。");
  // 正在產生：寫出送到哪裡、哪個模型
  const job = { meeting_id: 7, state: "running", phase: "thinking", chars: 0, message: "", host: HOST, model: "qwen-sum", elapsed: 5 };
  await show(env, finished({ summary: null, summary_job: job }));
  assert.match(env.text("sum-prog"), /^產生中 0:0\d：模型正在思考…$/);
  assert.deepEqual(chip(env, "資料去向").slice(0, 2), ["資料去向 會後摘要：逐字稿正在送到 公司的模型服務（gw.example，qwen-sum）", "chip warn"]);
  assert.match(chip(env, "會後摘要")[0], /^會後摘要 產生中 0:0\d：第 7 場的逐字稿已送到 公司的模型服務（gw\.example，qwen-sum）$/);
  env.ws().msg({ type: "summary_job", job: Object.assign({}, job, { state: "failed", message: "offline: " + OFFLINE }) });
  await settle();
  assert.equal(env.text("after-note"), "沒有產生摘要：" + OFFLINE + "。可以再按一次。");
  walk(env, "會後摘要失敗之後");
});

test("小程式版：摘要對話框寫公司的模型服務、沒有預估費用；同意的那一句換成小程式版的", async () => {
  const env = await deskPage({ routes: { "GET /api/meetings/7/summary/estimate": () => ({ status: 200, body: EST }),
    "POST /api/meetings/7/summary": () => ({ status: 202, body: { ok: true } }) } }, finished({ summary: null }));
  assert.equal(env.$("sum-ok-l").textContent.trim(), "我確定要把這場的逐字稿送到公司的模型服務（gw.example）產生摘要。");
  assert.equal(env.$("sum-ok-l").children.length, 1);
  assert.equal(env.$("sum-ok-l").children[0], env.$("sum-ok"));            // 勾選框還在裡面
  env.$("sum-btn").click();
  await settle();
  assert.equal(env.$("sum-dlg").style.display, "block");
  const lines = env.$("sum-what").children.map((c) => [c.textContent, c.className]);
  assert.deepEqual(lines, [
    ["會送到 gw.example（公司的模型服務，qwen-sum）：主題、專有名詞 2 個、逐字稿 12 句（約 3,400 字）、★ 標記 1 個和備註、你在會議中問的 1 個問題、下面的備註（有填的話）。", ""],
    ["不會送出：錄音、面板上的提示、重點彙整、翻譯、提問的回答。", "n"],
    ["有 1 處疑似含密碼或金鑰（逐字稿的句子、★ 的備註、提問），已換成說明、不會送出（只認得常見的格式）。", "warn"]]);
  assert.equal(env.text("sum-cost"), "約需 1 到 5 分鐘（用的是公司的模型，這裡不算錢）。");
  assert.equal(env.text("sum-key"), "");
  assert.notEqual(env.$("sum-ok-l").style.display, "none");
  assert.equal(env.$("sum-go").disabled, true);                            // 還沒勾同意
  walk(env, "摘要對話框");
  env.$("sum-ok").click();
  await settle();
  assert.equal(env.$("sum-go").disabled, false);
  env.$("sum-go").click();
  await settle();
  assert.deepEqual(plain(env.calls("/api/meetings/7/summary").filter((f) => f.method === "POST")[0].body),
    { note: "", content_hash: "h1", consent: true, host: HOST, model: "qwen-sum" });
});

test("小程式版：摘要對話框在金鑰不見時寫怎麼重新設定，沒有家用的那個指令", async () => {
  const noKey = { configured: false, source: null, host: HOST, desk: true };
  const env = await deskPage({ key: noKey, routes: { "GET /api/meetings/7/summary/estimate": () => ({ status: 200, body: Object.assign({}, EST, { key: noKey }) }) } },
    finished({ summary: null, key: noKey }));
  env.$("sum-btn").click();
  await settle();
  assert.equal(env.text("sum-key"), SETUP_TIP);
  assert.equal(env.$("sum-key").querySelectorAll("button, code").length, 0);
  assert.equal(env.$("sum-go").disabled, true);
  walk(env, "摘要對話框（沒有金鑰）");
});

// ================================================================ 專有名詞、摘要的標題、補做辨識
test("小程式版：專有名詞的說明寫出會連同語音一起送到公司的模型服務；摘要標題的提示寫出用哪個模型", async () => {
  const env = await deskPage();
  const note = env.$("terms-box").querySelector(".n");
  assert.equal(note.textContent, "一行一個：人名、產品名、專案代號、縮寫（例如 DemoTool、範例平台）。辨識時會連同語音一起送到公司的模型服務（gw.example），"
    + "幫它寫對這些詞；會後摘要也照這些寫法。不會送進會議中的即時分析。英文會議建議只放英文詞。和「名詞表」不同：名詞表是名詞小卡的說明。");
  assert.equal(env.$("summary-head").title, "會議結束後由公司的模型（qwen-sum）整理整場逐字稿。點一下標題收合或展開");
});

test("小程式版：公司的語音辨識不收專有名詞時，說明照實寫（不會送出去、只用在會後摘要）；收的時候寫回來", async () => {
  const sent = "辨識時會連同語音一起送到公司的模型服務（gw.example）", kept = "公司的語音辨識不接受專有名詞，所以辨識時不會送出去、也幫不上辨識；只有會後摘要照這些寫法。";
  const env = await deskPage({ key: Object.assign({}, KEY, { stt_terms: false }) }, { key: Object.assign({}, KEY, { stt_terms: false }) });
  const note = env.$("terms-box").querySelector(".n");
  assert.equal(note.textContent, "一行一個：人名、產品名、專案代號、縮寫（例如 DemoTool、範例平台）。" + kept
    + "不會送進會議中的即時分析。英文會議建議只放英文詞。和「名詞表」不同：名詞表是名詞小卡的說明。");
  assert.ok(!note.textContent.includes("一起送到"));
  await show(env, { key: Object.assign({}, KEY, { stt_terms: true }) });   // 伺服器說收：寫回會送出去
  assert.ok(note.textContent.includes(sent) && !note.textContent.includes("不接受"));
  await show(env, { key: KEY });                                           // 舊的伺服器沒有這一欄：照原本的寫（會送出去）
  assert.ok(note.textContent.includes(sent));
  // 開會中才發現不收（伺服器的金鑰狀態跟著變）：下一次畫面更新，說明就改了
  await show(env, { meeting_id: 5, status: liveDesk(), key: Object.assign({}, KEY, { stt_terms: false }) });
  await show(env, { key: Object.assign({}, KEY, { stt_terms: false }) });
  assert.ok(note.textContent.includes(kept));
  walk(env, "專有名詞不送的說明");
});

test("小程式版：補做辨識的按鈕提示錄音會送到哪裡；「標記為已結束」的提示照舊", async () => {
  const env = await deskPage({ routes: { "GET /api/unfinished": () => ({ status: 200, body: [
    { id: 3, title: "週會", started_at: "2026-12-19T06:00:00+00:00", ended: false, segments: 4, todo_chunks: 2, todo_sec: 95, audio_mb: 1.2 },
    { id: 4, title: "另一場", started_at: "", ended: false, segments: 9, todo_chunks: 0, todo_sec: 0, audio_mb: 0.8 }] }) } });
  const buttons = env.$("unfinished").querySelectorAll("button").map((b) => [b.textContent, b.title]);
  assert.deepEqual(buttons.filter(([t]) => t === "補做辨識"), [["補做辨識", "錄音會送到公司的模型服務（gw.example）重新辨識"]]);
  assert.deepEqual(buttons.filter(([t]) => t === "標記為已結束"),
    [["標記為已結束", "不用辨識，只記下結束時間：之後不再列在這裡，逐字稿留著，可以開啟、產生摘要"]]);
  walk(env, "未完成的會議");
});

// ================================================================ 走一遍
test("小程式版：每個畫面上看得到的字都沒有 Claude、Anthropic、錢、「這台電腦辨識」「本機」「不連網」", async () => {
  const env = await deskPage({ routes: {
    "GET /api/unfinished": () => ({ status: 200, body: [
      { id: 3, title: "週會", started_at: "2026-12-19T06:00:00+00:00", ended: false, segments: 4, todo_chunks: 2, todo_sec: 95, audio_mb: 1.2 }] }),
    "GET /api/meetings": () => ({ status: 200, body: [
      { id: 7, title: "週會", mode: "live", started_at: "2026-12-19T06:00:00+00:00", duration: 600, segments: 12, has_summary: true, audio_mb: 3 }] }),
    "GET /api/meetings/7/summary/estimate": () => ({ status: 200, body: EST }),
    "POST /api/terms/check": () => ({ status: 200, body: { terms: ["DemoTool"], tokens: 4, max: 200, ok: true, error: "" } }) } });
  walk(env, "首頁");                                                        // 1. 還沒開會（下面有一場未完成的會議）
  assert.ok(env.$("unfinished").querySelectorAll("button").length >= 2);

  env.$("terms-btn").click();                                              // 2. 專有名詞的對話框開著
  env.$("terms").value = "DemoTool"; env.$("terms").oninput();
  await env.timers.advance(500);
  assert.equal(env.$("terms-box").style.display, "block");
  assert.match(env.text("terms-count"), /1 個詞/);
  walk(env, "專有名詞對話框");
  env.$("terms-close").click();

  const seg = (i, t, text) => ({ seg_id: i, source: "sys", t_start: t, t_end: t + 4, text, cut_reason: "pause", kind: "final", dup_of: null });
  const segments = [seg(1, 5, "我們先看上週的進度"), seg(2, 12, "the sandbox is ready")];
  const items = [{ id: 1, block: "discussion", text: "「發布日要不要延？」", source_seg: 1, source_t: 5, round_t: 30, kind: "live" },
    { id: 2, block: "tech", text: "sandbox：隔離的測試環境", source_seg: 2, source_t: 12, round_t: 30, kind: "live" }];
  const extra = { meeting_id: 5, meta: { title: "週會", terms: JSON.stringify(["DemoTool"]) }, segments, items, translations: { 2: "沙盒已經好了" },
    recaps: [{ id: 1, t_start: 0, t_end: 180, text: "看了上週進度" }], marks: [{ n: 1, t: 8, note: "要確認" }],
    questions: [{ id: 1, text: "sandbox 是什麼？", t: 14, status: "ok", answer: "隔離的測試環境", source_segs: [2] }] };
  await show(env, Object.assign({}, extra, { status: liveDesk() }));       // 3. 會議進行中
  assert.ok(chip(env, "資料去向") && chip(env, "翻譯") && chip(env, "上次分析") && chip(env, "專有名詞"));
  walk(env, "會議進行中");

  await show(env, Object.assign({}, extra, {                               // 4. 會議進行中，一輪分析失敗、翻譯連不上、提問沒有回答
    questions: [{ id: 1, text: "sandbox 是什麼？", t: 14, status: "offline: " + OFFLINE }],
    status: liveDesk({ last_round_ok: false, consecutive_failures: 3, last_error: "bad_output: " + AUTH, tr_error: "offline: " + OFFLINE,
      tr_pending: 2, tr_given_up: 1, gave_up_segments: 2, asr_error: OFFLINE, asr_filtered: 1, recap_error: "offline: 分析連不上，恢復後補上",
      paused: true, paused_at: 60, warning: "系統音訊沒有聲音" }) }));
  assert.ok(chip(env, "分析") && chip(env, "辨識錯誤") && chip(env, "翻譯放棄"));
  walk(env, "會議進行中（分析失敗）");
  await show(env, Object.assign({}, extra, { status: liveDesk({ offline: true, unanalyzed: 5, last_round_ok: false, last_error: "offline: " + OFFLINE }) }));
  walk(env, "會議進行中（連不上）");
  await show(env, Object.assign({}, extra, { status: liveDesk({ llm: "none", sends_data: false, dest: null, translate: "", ask: false,
    last_round_t: null, usage: {} }) }));
  walk(env, "會議進行中（只辨識）");
  await show(env, Object.assign({}, extra, { after: afterRow({ meeting_id: 5 }), status: liveDesk({ running: false }) }));
  walk(env, "會議剛結束");

  await show(env, Object.assign({}, extra, finished({ marks: extra.marks })));   // 5. 檢視已結束的會議（有摘要）
  assert.ok(env.$("summary").classList.contains("on"));
  walk(env, "已結束的會議");

  env.$("sum-btn").click();                                                // 6. 摘要對話框開著
  await settle();
  assert.equal(env.$("sum-dlg").style.display, "block");
  assert.match(env.text("sum-what"), /公司的模型服務/);
  walk(env, "已結束的會議＋摘要對話框");
});

test("走一遍的檢查抓得到東西：同樣的走法在家用的畫面上找得到 Claude 和錢", async () => {
  const env = boot({ hash: "#token=t0ken" });
  await connected(env, { remote: { enabled: false } });
  assert.ok(!visibleTexts(env).some(([, t]) => t.includes("這台電腦辨識")));   // 對話框收著的時候不算看得到
  env.$("terms-btn").click();
  await settle();
  const texts = visibleTexts(env).map(([, t]) => t);
  for (const w of ["Claude", "Anthropic", "這台電腦辨識", "不連網"]) assert.ok(texts.some((t) => t.includes(w)), w);
  env.ws().msg(snapshot({ meeting_id: 5, key: null, desk: undefined, status: liveStatus({ devices: DEV, llm: "claude-haiku-5-5", sends_data: true, cost_usd: 0.1234 }) }));
  await settle();
  assert.ok(visibleTexts(env).some(([, t]) => t.includes("$0.1234")));
});

// ================================================================ 沒有標記：家用的字一個都沒變
test("沒有小程式版的標記：專有名詞的說明、摘要標題的提示、分析的選項都是家用的", async () => {
  const env = boot({ hash: "#token=t0ken", storage: { "desk-analysis": "none" } });   // 小程式版記的東西家用不讀
  await connected(env, { remote: { enabled: false }, key: { configured: false, source: null, host: "api.anthropic.com" } });
  assert.deepEqual(env.$("analysis").options.map((o) => [o.value, o.textContent]), [["claude", "Claude 分析＋翻譯"], ["none", "不連網（只辨識）"]]);
  assert.equal(env.$("analysis").value, "claude");
  assert.equal(env.$("analysis").parentElement.title, "選 Claude 時，逐字稿會送到 Anthropic 做分析和翻譯；不連網時只在本機辨識");
  assert.match(env.$("terms-box").querySelector(".n").textContent, /^一行一個：人名、產品名、專案代號、縮寫（例如 DemoTool、範例平台）。辨識時會優先寫成這些寫法，會後摘要也照這些寫法；\s+只在這台電腦辨識時使用，不會送進會議中的即時分析。/);
  assert.equal(env.$("summary-head").title, "會議結束後由 Claude Opus 整理整場逐字稿。點一下標題收合或展開");
  assert.equal(env.$("open").title, "開啟這場會議來看（不會改動、不連網），可以產生會後摘要、下載紀錄");
  assert.match(env.$("sum-ok-l").textContent, /這場開會時沒有把逐字稿送到 Anthropic/);
  for (const id of ["pin-btn", "proj-btn", "screen-send-l", "screen-btn", "start", "speed"]) {
    assert.ok(!env.$(id).hidden && !env.$(id).classList.contains("co-hide") && !env.$(id).parentElement.hidden, id);
  }
  assert.ok(env.$("status").children.some((c) => c.textContent === "Claude 金鑰 沒有設定"));
  assert.ok(!env.$("status").children.some((c) => c.textContent.startsWith("公司模型")));
  assert.equal(env.$("ask").placeholder, "會議進行中、分析選「Claude 分析＋翻譯」時可以提問");
  env.$("live").click();
  await settle();
  assert.equal(env.calls("/api/live/start")[0].body.analysis, "claude");
  assert.equal(env.win.localStorage.getItem("analysis"), "claude");
  assert.equal(env.win.localStorage.getItem("desk-analysis"), "none");     // 沒有被家用的面板改寫
});
