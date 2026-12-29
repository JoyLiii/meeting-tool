// 遠端（手機、平板）面板的版面和收音列：只有遠端才載入，電腦面板不載入這個檔。
// index.html 在遠端時先載入 recorder.js、再載入這個檔，透過 window.MTPanel 拿收音程式的狀態和按鈕要做的事。
// iPhone（寬 700 px 以下，含 iPad 的分割畫面窄的那邊；iPhone 橫放時高度 500 px 以下也算）：上方收音列、底部分頁
// （逐字稿／重點／問答／更多），對話框全螢幕。iPad（寬 700 px 以上）：上方收音列、兩欄（逐字稿｜提示）。按鈕至少 44 px，輸入框 16 px（iOS 才不會自動放大）。
// 不改 index.html 的結構：只在執行時把提醒搬到收音列下面、加上 class，版面都由這裡的 CSS 決定（只套用在 body.remote）。
(function () {
  "use strict";
  const P = window.MTPanel;
  if (!P || !document.body.classList.contains("remote")) return;
  const { $, el } = P;
  const PHONE = "(max-width: 700px), (max-height: 500px)";   // iPhone 橫放（844×390）兩欄的話逐字稿只剩三行
  const TABS = [["tr", "逐字稿"], ["sum", "重點"], ["qa", "問答"], ["more", "更多"]];
  const STATE = {
    idle: "還沒開始", starting: "準備中", recording: "錄音中", paused: "已暫停", interrupted: "收音中斷，正在試著恢復",
    needs_tap: "請按「繼續收音」", ending: "結束中，還在送剩下的錄音", ended: "已結束", other_tab: "這場正在另一個分頁錄音",
  };
  const LINK = { ok: "連線正常", slow: "連線慢", down: "連線中斷，錄音先存在手機" };
  const R = window.MTRecorder;
  const DEV = (R && R.deviceKind && R.deviceKind(navigator.userAgent, navigator.maxTouchPoints)) || "";
  const PHONE_NAME = DEV === "iPad" ? "iPad" : DEV === "iPhone" ? "iPhone" : "手機";
  const PN = PHONE_NAME === "手機" ? "手機" : ` ${PHONE_NAME} `;   // 句子裡：英文名稱前後空一格，中文不空
  const IOS = PHONE_NAME === "手機" ? "iPhone" : PHONE_NAME;
  const WAKE = `螢幕可能會自動鎖定；請把 ${IOS} 的「自動鎖定」設成「永不」或保持亮著（開著低耗電模式時只能選 30 秒，要先關掉）`;
  const NEEDS_TAP_MSG = (R && R.MSG && R.MSG.NEEDS_TAP) || "收音停了，請按「繼續收音」";
  const COVER_INTRO = `接電話、切到別的 App、鎖螢幕或 Siri 都會讓${PN}停掉網頁的麥克風。按下面的按鈕就會接著錄；停掉的那一段沒有錄到。`;
  const COVER_FIX = "先照下面紅字的說明處理，再按「繼續收音」。";
  const OTHER = "這個分頁只能看。同一支手機一次只能有一個分頁錄音：要在這裡錄，先回到那個分頁按「結束」或把它關掉，再按「重新檢查」。";
  // 還沒送到電腦的錄音只存在這個網頁裡：Safari 會自動清掉好幾天沒打開的網站存的資料
  const KEEP = "這些錄音只存在這個網頁裡，好幾天不打開這一頁的話，Safari 可能會自動刪掉：請盡快連上電腦送完";
  const PC_RESTARTED = (R && R.MSG && R.MSG.PC_RESTARTED) ||
    "電腦的會議程式重新啟動過：這支手機照樣在錄，錄音照樣送到電腦存起來，但這場不會再即時出現逐字稿。要恢復即時逐字稿：按「結束」，再開始新的一場";

  const CSS = `
html.mt-remote, body.remote { overscroll-behavior: none; }
body.remote { height: 100%; height: 100dvh; padding: env(safe-area-inset-top) env(safe-area-inset-right) 0 env(safe-area-inset-left);
  -webkit-text-size-adjust: 100%; }
body.remote .scroll, body.remote header, body.remote main, body.remote #left, body.remote #blocks, body.remote #dialogs,
body.remote #alerts, body.remote .list, body.remote pre { overscroll-behavior: none; }
body.remote button, body.remote select { min-height: 44px; padding: 6px 12px; touch-action: manipulation; }
body.remote input[type=text], body.remote input[type=number], body.remote select, body.remote textarea { font-size: 16px; min-height: 44px; }
body.remote textarea { min-height: 88px; }
body.remote label { min-height: 44px; }
body.remote input[type=checkbox] { width: 22px; height: 22px; flex: none; }
body.remote .item .m button, body.remote .qa .m button, body.remote .sm button, body.remote .recap button { min-height: 44px; min-width: 44px; }
body.remote details > summary { min-height: 44px; padding: 10px 0; }
body.remote #live { font-size: 17px; font-weight: 700; min-height: 48px; padding: 8px 20px; }
body.remote.rec-other #live { display: none; }
/* 這支手機錄的這一場：暫停、★、結束用上面的收音列，面板原本的那一組不重複出現 */
body.remote.rec-own #pause, body.remote.rec-own #mark-btn, body.remote.rec-own #mark-note, body.remote.rec-own #stop { display: none !important; }
body.remote label { font-size: 15px; }
#rec-bar { flex: none; background: var(--panel); border-bottom: 1px solid var(--line); padding: 6px 12px 8px; }
#rec-bar[hidden], #rec-bar [hidden], .mt-sheet[hidden], #mt-tip[hidden] { display: none !important; }
#rec-bar .rb-row { display: flex; align-items: center; gap: 8px 12px; flex-wrap: wrap; }
#rec-bar .rb-info { flex: 1 1 14em; min-width: 0; }
#rec-bar .rb-state { display: flex; align-items: center; gap: 8px; font-size: 17px; font-weight: 700; min-height: 44px; }
#rec-bar .rb-text { flex: 1; min-width: 0; }
#rec-bar .rb-dot { width: 12px; height: 12px; border-radius: 50%; background: var(--muted); flex: none; }
#rec-bar.on .rb-dot { background: var(--bad); animation: rb-blink 1.6s infinite; }
#rec-bar.down .rb-dot { background: var(--warn); }
#rec-bar.st-needs_tap .rb-text, #rec-bar.down .rb-text { color: var(--warn); }
@keyframes rb-blink { 50% { opacity: .3; } }
#rec-bar .rb-help { border: none; background: none; font-size: 20px; color: var(--accent); min-width: 44px; padding: 0; }
#rec-bar .rb-sub { display: flex; flex-wrap: wrap; gap: 2px 12px; font-size: 14px; color: var(--muted); font-variant-numeric: tabular-nums; }
#rec-bar .rb-sub span:empty { display: none; }
#rec-bar .rb-time { color: var(--ink); font-weight: 600; }
#rec-bar .rb-unsent.yellow { color: var(--warn); font-weight: 600; }
#rec-bar .rb-unsent.red { color: var(--bad); font-weight: 700; }
#rec-bar .rb-meter { height: 6px; background: var(--chip); border-radius: 3px; overflow: hidden; margin-top: 4px; }
#rec-bar .rb-meter i { display: block; height: 100%; width: 0; background: var(--ok); transition: width .15s; }
#rec-bar .rb-btns { display: flex; gap: 8px; flex: 0 1 auto; }
#rec-bar .rb-btns button { min-width: 44px; font-size: 16px; }
#rec-bar .rb-btns .big { font-size: 18px; font-weight: 700; min-width: 7em; }
#rec-bar .rb-note { display: flex; gap: 8px; margin-top: 6px; }
#rec-bar .rb-note input { flex: 1; width: auto; min-width: 0; }
#rec-bar .rb-msg { margin-top: 6px; font-size: 14px; }
#rec-bar .rb-msg.warn { color: var(--warn); }
#rec-bar .rb-msg.bad { color: var(--bad); }
#rec-bar .rb-banner { margin-top: 6px; padding: 6px 10px; border: 1px solid; border-radius: 6px; font-size: 14px; }
#rec-bar .rb-banner.yellow { border-color: var(--warn); color: var(--warn); }
#rec-bar .rb-banner.red { border-color: var(--bad); color: var(--bad); font-weight: 600; }
#alerts { flex: none; padding: 0 12px; max-height: 30vh; overflow-y: auto; }
#alerts > div { margin-bottom: 6px; }
#tabbar { display: none; }
.mt-sheet { position: fixed; inset: 0; z-index: 70; background: rgba(0, 0, 0, .5); display: flex; align-items: flex-end; justify-content: center; }
.mt-sheet .box { background: var(--panel); color: var(--ink); width: 100%; max-width: 40em; max-height: 88vh; overflow-y: auto;
  overscroll-behavior: none; border-radius: 12px 12px 0 0; padding: 16px 16px calc(16px + env(safe-area-inset-bottom)); }
.mt-sheet h3 { margin: 0 0 8px; font-size: 18px; }
.mt-sheet dt { font-weight: 700; margin-top: 12px; }
.mt-sheet dd { margin: 2px 0 0; }
.mt-sheet .close { width: 100%; margin-top: 16px; }
#tap-cover { z-index: 80; align-items: center; }
#tap-cover .box { border-radius: 12px; margin: 16px; text-align: center; padding: 20px 16px; }
#tap-cover p { margin: 0 0 12px; }
#tap-cover .go { display: block; width: 100%; min-height: 96px; font-size: 26px; font-weight: 700; margin: 8px 0 12px; }
#tap-cover .later, #tap-cover .stop2 { display: block; width: 100%; margin-top: 8px; }
#tap-cover p.bad { color: var(--bad); font-weight: 600; }
#rec-bar .rb-act { margin-top: 6px; }
#mt-tip { position: fixed; left: 12px; right: 12px; bottom: calc(68px + env(safe-area-inset-bottom)); z-index: 75; background: var(--ink);
  color: var(--bg); padding: 10px 14px; border-radius: 8px; font-size: 14px; white-space: pre-wrap; }
body.remote .chip[title] { text-decoration: underline dotted; text-underline-offset: 3px; padding: 6px 10px; display: inline-block; }
body.remote #ask-btn { min-width: 56px; }
/* 輸入框 16 px 以上 iOS 才不會放大（#screen 的 id 規則比 body.remote input 優先，要另外寫） */
body.remote #screen input[type=number], body.remote #copy-box { font-size: 16px; }
/* iPad、iPhone 橫放：兩欄 */
body.remote:not(.phone) main { grid-template-columns: minmax(0, 1fr) minmax(0, 1.2fr); grid-template-rows: none; overflow: hidden; }
body.remote:not(.phone) header { max-height: 45vh; overflow-y: auto; }   /* iPad 橫放看已結束的會議：逐字稿不被開會表單擠掉 */
body.remote:not(.phone).running header { max-height: 36vh; overflow-y: auto; }
body.remote:not(.phone) .mt-sheet { align-items: center; }
body.remote:not(.phone) .mt-sheet .box { border-radius: 12px; }
/* iPhone：上方收音列、底部分頁，一次看一個 */
body.remote.phone { padding-bottom: calc(56px + env(safe-area-inset-bottom)); font-size: 16px; }
body.remote.phone #tabbar { display: flex; position: fixed; left: 0; right: 0; bottom: 0; z-index: 50; background: var(--panel);
  border-top: 1px solid var(--line); padding: 0 env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left); }
#tabbar button { flex: 1; min-height: 56px; border: none; border-radius: 0; background: none; color: var(--muted); font-size: 15px; }
#tabbar button.on { color: var(--accent); font-weight: 700; box-shadow: inset 0 3px 0 var(--accent); }
body.remote.phone .chip { white-space: normal; }
body.remote.phone #rec-bar .rb-btns { flex: 1 1 100%; }
body.remote.phone #rec-bar .rb-btns button { flex: 1 1 0; padding: 6px 4px; }
body.remote.phone #rec-bar .rb-btns .big { flex: 2 1 0; min-width: 0; }
body.remote.phone header { display: none; border-bottom: none; }
body.remote.phone.tab-more header { display: block; flex: 1 1 auto; min-height: 0; overflow-y: auto; padding-bottom: 24px; }
body.remote.phone #bar > label.pre { flex: 1 1 100%; min-width: 0; max-width: 100%; }
body.remote.phone #bar > label.pre > input[type=text], body.remote.phone #bar > label.pre > select { flex: 1; min-width: 0; width: auto; }
body.remote.phone #bar #live { flex: 1 1 100%; }
body.remote.phone #dialogs, body.remote.phone.running #dialogs { max-height: none; overflow: visible; }
body.remote.phone #proj input[type=text] { min-width: 0; }
body.remote.phone main { display: flex; flex-direction: column; flex: 1 1 auto; min-height: 0; padding: 8px; gap: 8px; overflow: hidden; }
body.remote.phone.tab-more main { display: none; }
body.remote.phone #left, body.remote.phone #blocks { flex: 1 1 auto; min-height: 0; }
body.remote.phone.tab-tr #blocks, body.remote.phone.tab-tr #recap, body.remote.phone.tab-tr #qa { display: none; }
body.remote.phone.tab-qa #blocks, body.remote.phone.tab-qa #tr-sec, body.remote.phone.tab-qa #recap { display: none; }
body.remote.phone.tab-qa #qa { flex: 1 1 auto; max-height: none; }
body.remote.phone.tab-sum main { display: block; overflow-y: auto; }
body.remote.phone.tab-sum #tr-sec, body.remote.phone.tab-sum #qa { display: none; }
body.remote.phone.tab-sum #left, body.remote.phone.tab-sum #blocks { display: block; overflow: visible; }
body.remote.phone.tab-sum #recap.on { max-height: none; margin-bottom: 12px; }
body.remote.phone.tab-sum #blocks > section { margin-bottom: 12px; }
body.remote.phone.tab-sum .scroll { overflow: visible; }
body.remote.phone #terms-box, body.remote.phone #sum-dlg, body.remote.phone #screen { position: fixed; inset: 0; z-index: 60; margin: 0;
  border: none; border-radius: 0; overflow-y: auto; background: var(--panel); font-size: 15px;
  padding: calc(16px + env(safe-area-inset-top)) 16px calc(24px + env(safe-area-inset-bottom)); }
`;

  // ---- 版面：viewport-fit=cover（瀏海、圓角也排得進去）、樣式 ----
  const vp = document.querySelector('meta[name="viewport"]');
  if (vp && !/viewport-fit/.test(vp.getAttribute("content") || "")) vp.setAttribute("content", (vp.getAttribute("content") || "") + ", viewport-fit=cover");
  document.documentElement.classList.add("mt-remote");
  const style = el("style"); style.textContent = CSS; document.head.append(style);

  const dur = (sec) => sec < 60 ? `${Math.max(1, Math.ceil(sec))} 秒` : `約 ${Math.round(sec / 60)} 分鐘`;
  const durIn = (sec) => sec < 60 ? ` ${dur(sec)}` : dur(sec);   // 接在中文後面：「還有 5 秒」「還有約 2 分鐘」
  const meterPct = (db) => Math.max(0, Math.min(100, Math.round(((Number(db) || -100) + 60) / 60 * 100)));
  const imeKey = (e) => !!(e.isComposing || e.keyCode === 229);   // 注音、拼音選字中按的 Enter
  function button(cls, text, title) { const b = el("button", cls, text); b.type = "button"; if (title) b.title = title; return b; }
  function show(n, on) { n.hidden = !on; }

  // ---- 收音列：狀態、會議時間、音量、連線、還沒送到電腦的秒數，和暫停／繼續收音／★／結束 ----
  const bar = el("div"); bar.id = "rec-bar"; bar.hidden = true;
  const row = el("div", "rb-row"), info = el("div", "rb-info"), head = el("div", "rb-state");
  const dot = el("span", "rb-dot"), stateT = el("span", "rb-text");
  const bHelp = button("rb-help", "ⓘ", "每個狀態是什麼意思"); bHelp.setAttribute("aria-label", "狀態說明");
  head.append(dot, stateT, bHelp);
  const sub = el("div", "rb-sub"), timeT = el("span", "rb-time"), linkT = el("span", "rb-link"), unsentT = el("span", "rb-unsent");
  sub.append(timeT, linkT, unsentT);
  const meter = el("div", "rb-meter"), fill = el("i"); meter.append(fill); meter.title = "手機聽到的聲音大小";
  info.append(head, sub, meter);
  const btns = el("div", "rb-btns");
  const bPause = button("rb-pause", "暫停", "手機停止收音（麥克風會關掉），這段時間不會有逐字稿");
  const bResume = button("rb-resume big primary", "繼續收音");
  const bMark = button("rb-mark", "★ 標記", "記下現在這個時間點，會後摘要和匯出的紀錄會特別整理");
  const bNote = button("rb-note-btn", "✎", "★ 加一句備註"); bNote.setAttribute("aria-label", "★ 加備註");
  const bEnd = button("rb-end", "結束", "結束這場會議：手機先把剩下的錄音送完");
  const bCheck = button("rb-check", "重新檢查", "另一個分頁結束或關掉之後，按這裡改由這個分頁收音");
  const bHide = button("rb-hide", "收起");
  const bAfter = button("rb-after", "分享紀錄／會後摘要", "結束之後：分享這場的紀錄、產生會後摘要");
  btns.append(bPause, bResume, bMark, bNote, bEnd, bCheck, bAfter, bHide);
  row.append(info, btns);
  const noteRow = el("div", "rb-note"), noteIn = el("input");
  noteIn.type = "text"; noteIn.maxLength = 200; noteIn.placeholder = "★ 的備註（可不填），打完按「★ 標記」"; noteIn.enterKeyHint = "done";
  noteRow.append(noteIn); noteRow.hidden = true;
  const msgs = el("div", "rb-msgs");
  bar.append(row, noteRow, msgs);
  document.body.prepend(bar);

  // 下面幾個按鈕都直接在按下的事件裡呼叫收音程式（不 await）：iOS 要使用者剛按下才能開麥克風、螢幕常亮
  bResume.onclick = () => { P.roomResume(); };
  bPause.onclick = () => { P.roomPause(); };
  bMark.onclick = () => { if (P.roomMark(noteIn.value.trim())) { noteIn.value = ""; noteRow.hidden = true; } };
  bNote.onclick = () => { noteRow.hidden = !noteRow.hidden; if (!noteRow.hidden) noteIn.focus(); };
  noteIn.addEventListener("keydown", (e) => { if (e.key === "Enter" && !imeKey(e)) { e.preventDefault(); bMark.onclick(); } });
  bEnd.onclick = () => { P.roomEnd(); };
  bAfter.onclick = () => {   // iPhone 上「會後」在「更多」的開會表單下面：換過去、捲到那裡
    if (document.body.classList.contains("phone")) setTab("more");
    const a = $("after"); if (a && a.scrollIntoView) a.scrollIntoView({ block: "start" });
  };
  bCheck.onclick = () => { const r = P.rec(); if (r) r.recheck().catch((e) => P.showError("無法重新檢查：" + e.message)); };
  let dismissed = null;   // 按了「收起」時的狀態（已結束、錯誤）：狀態變了才再出現
  bHide.onclick = () => { const s = P.recState(); dismissed = s ? sig(s) : null; render(); };
  const sig = (s) => [s.state, s.error, s.idb_warning, s.refused_sec > 0].join("|");

  // 提醒（錯誤、暫停中、警告、通知、連線問題）搬到收音列下面：在哪一個分頁都看得到
  const alerts = el("div"); alerts.id = "alerts";
  for (const id of ["link-err", "error", "paused", "warning", "notice"]) { const n = $(id); if (n) alerts.append(n); }
  bar.after(alerts);

  // ---- 收音停了（接電話、切 App、鎖螢幕、重新整理過）：一個不可能錯過的大按鈕 ----
  const cover = el("div", "mt-sheet"); cover.id = "tap-cover"; cover.hidden = true;
  const coverBox = el("div", "box"), coverIntro = el("p", null, COVER_INTRO), coverMsg = el("p", "n");
  const bGo = button("go primary", "繼續收音"), bLater = button("later", "先暫停（稍後再錄）"), bStop = button("stop2", "結束會議");
  bLater.title = "現在不錄：變成已暫停，可以先看逐字稿、問答，要錄的時候按「繼續收音」";
  coverBox.append(el("h3", null, "收音停了"), coverIntro, coverMsg, bGo, bLater, bStop);
  cover.append(coverBox);
  document.body.append(cover);
  bGo.onclick = () => { P.roomResume(); };
  bLater.onclick = () => { P.roomPause(); };
  bStop.onclick = () => { P.roomEnd(); };

  // 勾了「外接麥克風」：寫出現在用哪一支（手機上看不到滑鼠提示）。「（偵測到 X）」是 recorder.js 收到 devicechange 時加的
  function micLine(s) {
    const st = s.state, m = /^(.*)（偵測到 (.+)）$/.exec(s.device), dev = m ? m[1] : s.device, found = m ? m[2] : "";
    if (st === "recording") {
      if (s.mic_ready === false) return [el("div", "rb-msg rb-mic", "正在打開麥克風…")];   // 剛按「繼續收音」：device 還是上一次的，不能拿來講
      if (s.ext_in_use) return [el("div", "rb-msg rb-mic", `收音：${dev}` + (found ? `。偵測到 ${found}：要改用它，按「暫停」再按「繼續收音」` : ""))];
      return [el("div", "rb-msg warn rb-mic", found ? `偵測到 ${found}，但現在用的是手機內建的（${dev}）：按「暫停」再按「繼續收音」就會換過去`
        : `沒有用到外接麥克風，正在用手機內建的（${dev}）。接好之後按「暫停」再按「繼續收音」就會換過去`)];
    }
    // 暫停、中斷、等你按：麥克風沒在用，按「繼續收音」時會再找一次外接麥克風
    if (P.REC_WAIT.has(st) && !s.ext_in_use) return [el("div", "rb-msg rb-mic", `剛才用的是手機內建的麥克風（${dev}）：外接麥克風接好之後，按「繼續收音」就會改用外接的`)];
    return [];
  }
  function lines(s) {
    const out = [], st = s.state, un = s.unsent_sec || 0, gone = s.refused_sec || 0;
    if (st === "other_tab") return [el("div", "rb-msg", OTHER)];   // 只能看：還沒送到的是另一個分頁的，不在這裡講
    if (s.unsent_level === "red") out.push(el("div", "rb-banner red", `已經有${durIn(un)}的錄音沒送到電腦！請確認網路，不要關掉這一頁，也不要清除 Safari 的網站資料。${KEEP}`));
    else if (s.unsent_level === "yellow") out.push(el("div", "rb-banner yellow", `還有${durIn(un)}的錄音沒送到電腦：先存在手機上，連上網路後會自動補送`));
    if (s.pc_restarted) out.push(el("div", "rb-banner yellow rb-restarted", PC_RESTARTED));
    if (st === "idle" && un > 0) out.push(el("div", "rb-msg warn", `先前的會議還有${durIn(un)}的錄音正在補送到電腦：送完之前請不要關掉這一頁。${KEEP}`));
    if (s.idb_warning) out.push(el("div", "rb-banner red", s.idb_warning));
    if (s.error) out.push(el("div", "rb-msg bad", s.error));
    if (s.message && st !== "needs_tap") out.push(el("div", "rb-msg", s.message));
    if (st === "starting") out.push(el("div", "rb-msg", "第一次開會電腦要先準備辨識，會等比較久；等太久的話可以重新整理這一頁再試"));
    if ((P.REC_LIVE.has(st) || st === "ending") && !s.wake_lock) out.push(el("div", "rb-msg warn", WAKE));
    if (s.ext_mic && s.device) out.push(...micLine(s));
    if (gone > 0) {   // 電腦不收的先前錄音（那場刪掉了等）：不會再送，使用者確認了才刪
      const box = el("div", "rb-msg warn rb-gone", `電腦不收先前的錄音${s.refused_detail ? `（${s.refused_detail}）` : ""}：還有${durIn(gone)}留在這支手機上，不會再送。`);
      const b = button("rb-discard", "刪除手機上這段錄音");
      b.onclick = () => {
        const r = P.rec();
        if (!r || !r.discardRefused) return;
        if (!confirm(`確定要刪除手機上這${durIn(gone)}的錄音嗎？電腦已經不收這段，刪了就找不回來。`)) return;
        r.discardRefused();
      };
      const act = el("div", "rb-act"); act.append(b);
      box.append(act);
      out.push(box);
    }
    return out;
  }
  function render() {
    const s = P.recState();
    if (!s) { bar.hidden = true; cover.hidden = true; return; }
    const st = s.state, live = P.REC_LIVE.has(st), down = s.link === "down";
    const un = s.unsent_sec || 0, catchup = st === "idle" && un > 0;   // 閒置、但先前的會議還在補送：收音列要看得到
    if (dismissed && dismissed !== sig(s)) dismissed = null;
    if (catchup) dismissed = null;
    bar.hidden = (st === "idle" && !s.error && !s.idb_warning && !catchup && !(s.refused_sec > 0)) || dismissed === sig(s);
    document.body.classList.toggle("rec-other", st === "other_tab");
    syncOwn();
    bar.className = `st-${st}` + (st === "recording" && !down ? " on" : "") + ((live || st === "ending") && down ? " down" : "");
    stateT.textContent = st === "recording" && down ? "連線中斷，錄音先存在手機" : catchup ? "補送先前的錄音" : STATE[st] || st;
    linkT.textContent = (live || st === "ending" || catchup) && !(st === "recording" && down) ? LINK[s.link] || "" : "";
    // 錄音中連線正常時一直有 0.5 到 2 秒在傳：3 秒以上、連線不好、或不在錄音時才寫（不然大家會以為出問題）
    const showUn = st !== "other_tab" && un > 0 && (un >= 3 || s.link !== "ok" || !live);
    unsentT.textContent = showUn ? `還沒送到電腦 ${dur(un)}` : "";
    unsentT.className = "rb-unsent " + (s.unsent_level || "");
    fill.style.width = st === "recording" ? meterPct(s.level_db) + "%" : "0%";
    sub.title = s.device ? "收音：" + s.device : "";
    show(bPause, st === "recording" || st === "interrupted");
    show(bResume, P.REC_WAIT.has(st));
    for (const b of [bMark, bNote, bEnd]) show(b, live);
    show(bCheck, st === "other_tab");
    show(bAfter, st === "ended");
    show(bHide, (st === "ended" || st === "idle") && !catchup);
    if (!live) noteRow.hidden = true;
    msgs.replaceChildren(...lines(s));
    cover.hidden = st !== "needs_tap";
    // 按了「繼續收音」卻開不了（麥克風被拒、通話中、沒有網路）：原因寫在大按鈕上面，不是藏在後面的收音列
    const err = st === "needs_tap" && s.error;
    coverIntro.textContent = err ? COVER_FIX : COVER_INTRO;
    coverMsg.textContent = err ? s.error : s.message && s.message !== NEEDS_TAP_MSG ? s.message : "";
    coverMsg.className = err ? "n bad" : "n";
    renderTime();
  }
  const OWN = new Set([...P.REC_LIVE, "ending"]);
  function syncOwn() { document.body.classList.toggle("rec-own", !!P.ownRoom(OWN)); }
  function renderTime() {   // 會議時間：只在畫面上那一場就是這支手機錄的時候顯示
    const s = P.recState(), m = P.status();
    const mine = !!(s && s.meeting_id != null && s.meeting_id === P.meetingId() && m && m.running);
    const t = mine ? P.meetingNow() : null;
    timeT.textContent = t != null ? P.mmss(t) : "";
  }

  // ---- ⓘ 狀態說明 ----
  const HELP = [
    ["準備中", "正在打開麥克風、電腦在準備辨識，還沒開始錄。第一次開會要等比較久。"],
    ["錄音中", "手機正在用自己的麥克風收音。錄音每半秒先存在手機上，再送到你的電腦辨識。錄音時請讓 Safari 停在這一頁、螢幕亮著。"],
    ["已暫停", "手機停止收音（麥克風關了），這段時間不會有逐字稿。按「繼續收音」接著錄，會議時間照走。"],
    ["收音中斷，正在試著恢復", "麥克風突然沒有聲音（例如被系統暫停），手機正在自己重開。幾秒內沒好就會請你按「繼續收音」。"],
    ["收音停了，請按「繼續收音」", `接電話、切到別的 App、鎖螢幕、Siri 都會讓${PN}停掉網頁的麥克風。回到這一頁按一下「繼續收音」就會接著錄；停掉的那一段沒有錄到，逐字稿會留一行說明。暫時不想錄，可以按「先暫停」。電腦或平板按「繼續」時，也要在這支手機上按一下才會開始錄。`],
    ["連線正常／慢／中斷", "手機和電腦之間的網路。中斷時照樣錄音，錄音先存在手機上，連上後自動補送，逐字稿只是晚一點出現。"],
    ["還沒送到電腦", "存在手機上、電腦還沒收到的錄音有多長。超過 1 分鐘變黃色、超過 5 分鐘變紅色；這時不要關掉這一頁，也不要清除 Safari 的網站資料。" +
      "這些錄音只存在這個網頁裡：好幾天不打開這一頁的話，Safari 可能會自動刪掉，請盡快連上電腦送完。"],
    ["手機暫存", "錄音先存在手機的瀏覽器裡，重新整理或 Safari 被關掉，下次打開這一頁會接著送。出現「手機暫存失效」或「手機的儲存空間不夠」時，" +
      "還沒送出的錄音只在記憶體裡，重新整理就會不見：先等它送完（儲存空間不夠的話，清出一些空間之後會自動恢復）。"],
    ["電腦的會議程式重新啟動過", "電腦的程式當掉、重新開機或被關掉又打開時，手機不會停：照樣錄、照樣把錄音送到電腦存起來，" +
      "只是這場不會再即時出現逐字稿，之後在電腦的「沒有正常結束的會議」按「補做辨識」。想要即時逐字稿，按「結束」再開始新的一場。"],
    ["螢幕可能會自動鎖定", `錄音時螢幕要一直亮著。請到 ${IOS} 的「設定 > 螢幕顯示與亮度 > 自動鎖定」選「永不」，開完會再改回來。如果開著低耗電模式，自動鎖定只能選 30 秒：開會前先到「設定 > 電池」把低耗電模式關掉。`],
    ["音量條", "手機聽到的聲音大小。講話時一直很低的話，把手機放近講話的人。"],
    ["結束中，還在送剩下的錄音", "按了結束之後，手機先把剩下的錄音送到電腦，送完才算結束。這段時間請不要關掉這一頁。"],
    ["已結束", "錄音都送到電腦了，可以關掉這一頁。按「分享紀錄／會後摘要」可以分享這場的紀錄。"],
    ["電腦不收先前的錄音", "那場會議在電腦上刪掉了（或不是這台電腦開的），留在手機上的錄音不會再送。確定不要了，可以按「刪除手機上這段錄音」。"],
    ["這場正在另一個分頁錄音", "同一支手機一次只能有一個分頁錄音，其他分頁只能看。"],
    ["原音", "開會前可以選。手機預設會降噪、自動調整音量；在大教室錄遠處的講者時，原音有時比較清楚。"],
    ["外接麥克風", "開會前可以選。手機接了外接麥克風（例如夾在講者身上的無線麥克風）才勾，會改用外接的；收音列會寫現在用哪一支。" +
      "沒勾時一律用手機內建的麥克風，不會用到耳機上的麥克風。藍牙耳機的麥克風音質較差：同時接著藍牙耳機和其他外接麥克風時，程式會盡量用另一支" +
      "（只能看裝置名稱判斷，不一定準，以收音列寫的為準）。"],
    ["資料去向", "不連網時，錄音和逐字稿只在你自己的電腦上。選 Claude 時，逐字稿（還有你同意送出的畫面截圖、釘選的檔案、專案資料夾的片段）會從電腦送到 Anthropic 分析和翻譯；錄音不會送出。"],
    ["狀態列上有虛線的項目", "點一下就會顯示更多說明。"],
  ];
  const helpSheet = el("div", "mt-sheet"); helpSheet.id = "help-sheet"; helpSheet.hidden = true;
  const helpBox = el("div", "box"), dl = el("dl");
  for (const [k, v] of HELP) dl.append(el("dt", null, k), el("dd", null, v));
  const bHelpClose = button("close primary", "知道了");
  helpBox.append(el("h3", null, "狀態說明"), dl, bHelpClose);
  helpSheet.append(helpBox);
  document.body.append(helpSheet);
  bHelp.onclick = () => { helpSheet.hidden = false; };
  bHelpClose.onclick = () => { helpSheet.hidden = true; };
  helpSheet.addEventListener("click", (e) => { if (e.target === helpSheet) helpSheet.hidden = true; });

  // ---- 手機上沒有滑鼠停留：狀態列只寫在 title 裡的說明，點一下就顯示 ----
  const tip = el("div"); tip.id = "mt-tip"; tip.hidden = true; document.body.append(tip);
  let tipTimer = 0;
  document.addEventListener("click", (e) => {
    const c = e.target && e.target.closest ? e.target.closest(".chip[title]") : null;
    if (!c || !c.title) { if (e.target !== tip) tip.hidden = true; return; }
    tip.textContent = c.title; tip.hidden = false;
    clearTimeout(tipTimer); tipTimer = setTimeout(() => { tip.hidden = true; }, 6000);
  });
  tip.onclick = () => { tip.hidden = true; };

  // ---- 提問：注音選字時按的 Enter 不算送出 ----
  let imeEnter = false;
  $("ask").addEventListener("keydown", (e) => {
    if ((e.key === "Enter" || e.keyCode === 229) && imeKey(e)) { imeEnter = true; setTimeout(() => { imeEnter = false; }, 0); }
  });
  document.addEventListener("submit", (e) => {   // 比面板自己的 onsubmit 先收到
    if (imeEnter && e.target && e.target.id === "askrow") { imeEnter = false; e.preventDefault(); e.stopPropagation(); }
  }, true);

  // ---- 下載紀錄：iPhone、iPad 用分享選單（存到「檔案」或傳給別的 App）；不支援就照原本的下載 ----
  const expBtn = $("exp-btn"), download = expBtn.onclick;
  const canShare = () => !!(navigator.share && navigator.canShare && typeof File === "function");
  let ready = null;   // 已經準備好的檔案：分享要在使用者剛按下時叫出來，準備太久被拒絕時，第二次按就直接分享
  const expKey = (a) => `${a.meeting_id}:${$("exp-tr").checked ? 1 : 0}:${$("exp-items").checked ? 1 : 0}`;
  async function share(file) {
    try { await navigator.share({ files: [file], title: file.name }); P.notice(`已分享「${file.name}」`); return true; }
    catch (e) {
      if (e && e.name === "AbortError") return true;   // 使用者自己取消
      if (e && e.name === "NotAllowedError") return false;
      throw e;
    }
  }
  if (canShare()) { expBtn.textContent = "分享紀錄（.md）"; expBtn.title = `用${PN}的分享選單存到「檔案」，或傳給別的 App`; }
  expBtn.onclick = async () => {
    const a = P.after();
    if (!a) return;
    if (!canShare()) return download && download();
    const key = expKey(a);
    if (ready && ready.key === key) {   // 第二次按：同步叫出分享選單
      const f = ready.file; ready = null; expBtn.textContent = "分享紀錄（.md）";
      try { if (!(await share(f))) P.showError("無法叫出分享選單，請再按一次"); } catch (e) { P.showError("無法分享紀錄：" + e.message); }
      return;
    }
    expBtn.disabled = true;
    try {
      const r = await P.api(`/api/meetings/${a.meeting_id}/export?transcript=${$("exp-tr").checked ? 1 : 0}&items=${$("exp-items").checked ? 1 : 0}`);
      let file = new File([r.text], r.name, { type: "text/markdown" });
      if (!navigator.canShare({ files: [file] })) file = new File([r.text], r.name, { type: "text/plain" });   // 有些版本不認得 .md 的類型
      if (!navigator.canShare({ files: [file] })) { expBtn.disabled = false; return download && download(); }
      if (!(await share(file))) {
        ready = { key, file }; expBtn.textContent = "再按一次分享";
        P.notice("紀錄準備好了，請再按一次「再按一次分享」");
      }
    } catch (e) { P.showError("無法分享紀錄：" + e.message); }
    finally { expBtn.disabled = false; }
  };
  for (const id of ["exp-tr", "exp-items"]) $(id).addEventListener("change", () => { ready = null; if (canShare()) expBtn.textContent = "分享紀錄（.md）"; });

  // ---- iPhone 的底部分頁 ----
  const tabbar = el("nav"); tabbar.id = "tabbar"; tabbar.setAttribute("aria-label", "切換內容");
  const tabBtns = {};
  for (const [k, label] of TABS) {
    const b = button("tab-" + k, label); b.onclick = () => setTab(k); tabBtns[k] = b; tabbar.append(b);
  }
  document.body.append(tabbar);
  let tab = null, lastRun = null, lastMid;
  function setTab(k) {
    tab = k;
    for (const [x] of TABS) {
      document.body.classList.toggle("tab-" + x, x === k);
      tabBtns[x].classList.toggle("on", x === k);
      tabBtns[x].setAttribute("aria-selected", x === k ? "true" : "false");
    }
  }
  const SHEETS = ["terms-box", "sum-dlg", "screen"];   // iPhone 上全螢幕的對話框（在「更多」裡）
  const sheetOpen = () => SHEETS.some((id) => $(id) && $(id).style.display === "block");
  function autoTab() {   // 沒有會議時先看「更多」（開始會議在那裡）；會議開始、開啟另一場時換到逐字稿。使用者自己換的照他的
    const s = P.status(), run = !!(s && s.running), mid = P.meetingId(), r = P.recState();
    if (tab == null) setTab(run || mid != null || (r && r.state !== "idle") ? "tr" : "more");
    else if (((run && lastRun === false) || (mid != null && lastMid !== undefined && mid !== lastMid)) && !(tab === "more" && sheetOpen())) setTab("tr");
    lastRun = run; lastMid = mid;
  }

  // ---- 窄的（iPhone）和寬的（iPad）版面 ----
  const mq = window.matchMedia ? window.matchMedia(PHONE) : null;
  function layout() { document.body.classList.toggle("phone", !!(mq && mq.matches)); }
  if (mq) { if (mq.addEventListener) mq.addEventListener("change", layout); else if (mq.addListener) mq.addListener(layout); }
  layout(); autoTab();

  P.on("rec", render);
  P.on("status", () => { autoTab(); syncOwn(); renderTime(); });
  setInterval(renderTime, 500);   // 會議時間每半秒走一次（遠端的狀態每 2 秒才一則）
  render();

  window.MTRemote = { setTab, tab: () => tab, render };   // 給測試和除錯用
})();
