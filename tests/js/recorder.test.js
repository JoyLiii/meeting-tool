// 收音的狀態機：開始、時間軸（epoch、樣本位置）、暫停、中斷、指令、結束、重新整理、IndexedDB 失效、只有一個分頁收音。
// 假麥克風、假電腦（照協定收紀錄）、假 IndexedDB、假時鐘，不碰網路。
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const {
  loadRecorder, FakeIDB, FakeClock, rig, until, play, startRec, mkBlock, deferred, settle,
} = require("./helpers");

const R = loadRecorder();
const near = (a, b, tol, msg) => assert.ok(Math.abs(a - b) <= (tol == null ? 16 : tol), `${msg || ""} ${a} ≠ ${b}`);
const statuses = (r) => r.server.byType(6).map((x) => JSON.parse(x.text));
const audioOf = (r, epoch) => r.server.byType(1).filter((a) => epoch == null || a.epoch === epoch);

function assertContiguous(recs) {
  for (let i = 1; i < recs.length; i++) assert.equal(recs[i].s, recs[i - 1].s + recs[i - 1].n, `第 ${i} 筆聲音不連續`);
}

test("開始會議：按下的當下開麥克風、要螢幕常亮；回應到之前的聲音不錄；epoch 0 從 s=0、每 0.5 秒一筆", async () => {
  const r = rig();
  const gate = deferred();
  r.server.override = (req) => {
    if (req.url !== "/api/live/start") return undefined;
    r.server.override = null;
    return gate.promise.then(() => r.server.handle(req));
  };
  const p = r.rec.startMeeting({ title: "週會", analysis: "none", agc: false });
  // 還沒有任何 await：麥克風、螢幕常亮已經要了（Safari 要求在使用者操作的當下）
  assert.equal(r.cap.sessions.length, 1);
  assert.equal(r.cap.last.opts.gesture, true);
  assert.equal(r.cap.last.opts.agc, false);
  assert.equal(r.wake.requests, 1);
  assert.equal(r.rec.getState().state, "starting");
  await play(r, 1000);   // 電腦還在載入辨識模型
  assert.equal(r.rec.getState().message, R.MSG.LOADING);
  assert.equal(r.server.recs.length, 0);
  gate.resolve();
  const res = await until(r, p);
  assert.equal(res.meeting_id, 42);
  assert.equal(r.rec.getState().state, "recording");
  assert.equal(r.rec.getState().meeting_id, 42);
  await play(r, 2000);
  await r.clock.advance(1000);
  assert.deepEqual(audioOf(r).map((a) => [a.epoch, a.s, a.n]), [[0, 0, 8000], [0, 8000, 8000], [0, 16000, 8000], [0, 24000, 8000]]);
  const start = r.server.startCalls[0];
  assert.deepEqual(start.body.sources, ["room"]);
  assert.match(start.body.room.stream_id, /^[A-Za-z0-9_-]{22}$/);
  assert.deepEqual(Object.assign({}, start.body.room, { stream_id: "x" }), { stream_id: "x", label: "iPhone", agc: false, codec: 0 });
  assert.equal(start.body.title, "週會");
  assert.equal(start.body.analysis, "none");
  assert.equal(start.body.agc, undefined);
  assert.equal(start.headers["X-Token"], "tok1");
  assert.deepEqual(r.server.recs.map((x) => x.seq), r.server.recs.map((_, i) => i), "seq 從 0 連續（所有種類一起算）");
  const st = statuses(r)[0];
  assert.deepEqual(Object.keys(st).sort(), ["agc", "cmd_ack", "device", "idb_ok", "level_db", "state", "ua_ver", "unsent_sec", "wake_lock"]);
  assert.equal(st.state, "recording");
  assert.equal(st.idb_ok, true);
  assert.equal(st.wake_lock, true);
  assert.equal(st.device, "iPhone 麥克風");
  assert.equal(st.ua_ver, "iPhone iOS 17.2 Safari 17.2");
  assert.equal(r.server.uploads[0].headers["X-Stream"], start.body.room.stream_id);
  assert.equal(r.rec.getState().unsent_sec, 0);
  await settle();
  assert.equal(r.idb.rows("records").length, 0, "電腦確認之後手機上就刪");
  assert.equal(r.rec.getState().link, "ok");
});

test("暫停：先寫剩下的聲音和暫停紀錄再停麥克風；繼續：新的 epoch 以 resume 開頭，位置 = s_now + 經過的時間", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1200);
  const sess = r.cap.last;
  sess.partial = mkBlock(7, 500);   // worklet 裡還沒滿 0.1 秒的
  assert.equal(await until(r, r.rec.pause()), true);
  assert.equal(sess.flushes, 1);
  assert.equal(sess.stopped, true);
  assert.equal(r.rec.getState().state, "paused");
  await r.clock.advance(1000);
  const a0 = audioOf(r);
  assert.deepEqual(a0.map((a) => [a.s, a.n]), [[0, 8000], [8000, 8000], [16000, 3700]]);
  const pause = r.server.byType(2)[0];
  assert.equal(pause.s, 19700);
  assert.equal(pause.epoch, 0);
  assert.ok(pause.seq > a0[2].seq);
  const before = r.server.uploads.length;
  await r.clock.advance(10000);
  assert.ok(r.server.uploads.length - before >= 9, "暫停中每秒一個心跳");
  assert.equal(r.rec.tapResume(), true);
  assert.equal(r.cap.sessions.length, 2);
  assert.equal(r.cap.last.opts.gesture, true);
  const t1 = r.clock.now();
  await play(r, 1000);
  await r.clock.advance(600);
  const res = r.server.byType(3);
  assert.equal(res.length, 1);
  assert.equal(res[0].epoch, 1);
  assert.equal(res[0].reason, 0);
  near(res[0].s, (t1 + 100 - r.server.started) * 16 - 1600, 16, "resume 的位置");
  const a1 = audioOf(r, 1);
  assert.equal(a1[0].s, res[0].s);
  assert.ok(res[0].seq < a1[0].seq);
  assertContiguous(a1);
  assert.equal(r.server.byType(7).length, 0);
});

test("看門狗：畫面開著時 1.5 秒沒聲音先 resume、3 秒算中斷（自己重開一次）；再停就要使用者按「繼續收音」", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  const s1 = r.cap.last;
  await r.clock.advance(2100);
  assert.equal(s1.resumes, 1);
  assert.equal(r.rec.getState().state, "recording");
  await r.clock.advance(1500);
  assert.equal(s1.stopped, true);
  assert.equal(r.cap.sessions.length, 2, "自己試著重開一次");
  assert.equal(r.cap.last.opts.gesture, false);
  assert.equal(r.rec.getState().state, "interrupted");
  const tRe = r.clock.now();
  await play(r, 1000);
  assert.equal(r.rec.getState().state, "recording");
  await r.clock.advance(600);
  const intr = r.server.byType(7);
  assert.equal(intr.length, 1);
  assert.equal(intr[0].reason, R.REASON.INTERRUPTED);
  assert.equal(intr[0].epoch, 1);
  near(intr[0].s, (tRe + 100 - r.server.started) * 16 - 1600, 16, "重新開始的位置");
  const a0 = audioOf(r, 0);
  assert.equal(a0[a0.length - 1].s + a0[a0.length - 1].n, 16000);
  assert.ok(intr[0].s > 16000 + 2 * 16000, "中間是缺口（約 3 秒），不是接著");
  await r.clock.advance(3600);
  assert.equal(r.rec.getState().state, "needs_tap");
  assert.equal(r.cap.sessions.length, 2, "已經自己試過，不再自己重開");
  await r.clock.advance(1500);
  assert.ok(statuses(r).some((d) => d.state === "needs_tap"));
  assert.equal(r.rec.tapResume(), true);
  assert.equal(r.cap.last.opts.gesture, true);
  await play(r, 600);
  await r.clock.advance(600);
  const intr2 = r.server.byType(7);
  assert.equal(intr2.length, 2);
  assert.equal(intr2[1].epoch, 2);
  assert.ok(intr2[1].s >= intr[0].s + 16000);
});

test("連續 2 秒全是零、或音軌被靜音：算中斷，原因 4（麥克風）", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 500);
  await play(r, 2300, 0);
  assert.equal(r.cap.sessions[0].stopped, true);
  assert.equal(r.cap.sessions.length, 2);
  await play(r, 1000);
  await r.clock.advance(600);
  assert.equal(r.server.byType(7)[0].reason, R.REASON.MIC);
  assert.ok(audioOf(r, 0).filter((a) => a.pcm.every((v) => v === 0)).length >= 3, "零照實錄進去");
  r.cap.last.sink.event("muted");
  await r.clock.advance(500);
  assert.equal(r.rec.getState().state, "needs_tap");
  r.rec.tapResume();
  await play(r, 600);
  await r.clock.advance(600);
  const intr = r.server.byType(7);
  assert.equal(intr.length, 2);
  assert.equal(intr[1].reason, R.REASON.MIC);
});

test("主執行緒忙（聲音晚到、一次補上）不算中斷；聲音真的停過一段（AudioContext 停了又自己恢復）就開新的 epoch", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  await r.clock.advance(1400);
  for (let i = 0; i < 14; i++) r.cap.last.sink.block(mkBlock(1000));
  await play(r, 1000);
  await r.clock.advance(300);
  assert.equal(r.server.byType(7).length, 0);
  assert.ok(audioOf(r).every((a) => a.epoch === 0));
  assertContiguous(audioOf(r));
  assert.equal(audioOf(r).reduce((n, a) => n + a.n, 0), 48000, "34 塊（54400 個樣本）：滿 0.5 秒的 6 筆都送了，一塊都沒少");
  await r.clock.advance(1500);
  const tBack = r.clock.now();
  await play(r, 1500);
  await r.clock.advance(600);
  const intr = r.server.byType(7);
  assert.equal(intr.length, 1);
  assert.equal(intr[0].reason, R.REASON.INTERRUPTED);
  assert.equal(intr[0].epoch, 1);
  near(intr[0].s, (tBack + 100 - r.server.started) * 16 - 1600, 16, "新 epoch 的位置");
  assert.equal(r.cap.sessions.length, 1, "沒有重開麥克風");
  assertContiguous(audioOf(r, 1));
  assert.equal(audioOf(r, 0).reduce((n, a) => n + a.n, 0), 34 * 1600, "斷掉之前的 34 塊都在 epoch 0（最後不滿 0.5 秒的也寫了）");
  assert.equal(audioOf(r, 1).reduce((n, a) => n + a.n, 0), 15 * 1600, "恢復後的 15 塊都在新的 epoch");
});

test("切到背景再回來：聲音停了算中斷，原因 1；聲音自己回來也照實開新的 epoch（原因 1）", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  r.setVisible(false);
  r.rec.lifecycle("hidden");
  await r.clock.advance(20000);
  assert.equal(r.rec.getState().state, "recording", "看不到畫面時不判斷（計時器本來就會被擋）");
  r.setVisible(true);
  r.rec.lifecycle("visible");
  assert.equal(r.cap.last.resumes, 1, "回到前景馬上試著 resume");
  await r.clock.advance(3600);
  assert.equal(r.rec.getState().state, "interrupted");
  await play(r, 600);
  await r.clock.advance(600);
  assert.equal(r.server.byType(7)[0].reason, R.REASON.HIDDEN);

  const r2 = rig();
  await startRec(r2);
  await play(r2, 1000);
  r2.setVisible(false);
  r2.rec.lifecycle("hidden");
  await r2.clock.advance(30000);
  r2.setVisible(true);
  r2.rec.lifecycle("visible");
  const back = r2.clock.now();
  await play(r2, 1000);   // AudioContext 自己恢復了
  await r2.clock.advance(600);
  const intr = r2.server.byType(7);
  assert.equal(intr.length, 1);
  assert.equal(intr[0].reason, R.REASON.HIDDEN);
  near(intr[0].s, (back + 100 - r2.server.started) * 16 - 1600, 16);
  assert.equal(r2.cap.sessions.length, 1);
});

test("電腦的指令：暫停、繼續（不用按）、停止；處理過的指令編號放進下一筆狀態紀錄", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  r.server.cmds.push({ id: 11, kind: "pause" });
  await play(r, 600);
  await r.clock.advance(1500);
  assert.equal(r.rec.getState().state, "paused");
  const acked = statuses(r).filter((d) => d.cmd_ack.length);
  assert.deepEqual(acked[0].cmd_ack, [11]);
  assert.equal(acked[0].state, "paused");
  assert.equal(r.rec.handleCommand({ type: "room_cmd", cmd: { id: 11, kind: "pause" } }), false, "同一個指令不重複處理");
  assert.equal(r.rec.handleCommand({ type: "room_cmd", cmd: { id: 99, kind: "pause", meeting_id: 7 } }), false, "別場的指令不理");
  assert.equal(r.rec.handleCommand({ type: "room_cmd", cmd: { id: 12, kind: "resume" } }), true);
  assert.equal(r.cap.last.opts.gesture, false);
  await play(r, 1000);
  await r.clock.advance(1500);
  assert.equal(r.rec.getState().state, "recording");
  assert.equal(r.server.byType(3).length, 1);
  assert.ok(statuses(r).some((d) => d.cmd_ack.includes(12)));
  r.server.cmds.push({ id: 13, kind: "stop" });
  await play(r, 600);
  await r.clock.advance(2000);
  assert.equal(r.rec.getState().state, "ended");
  const recs = r.server.recs;
  const end = recs[recs.length - 1];
  assert.equal(end.type, 5);
  const last = JSON.parse(recs[recs.length - 2].text);
  assert.deepEqual(last.cmd_ack, [13]);
  assert.equal(last.state, "ending");
  const a = audioOf(r);
  assert.equal(end.s, a[a.length - 1].s + a[a.length - 1].n, "end 在最後一個樣本之後");
  assert.equal(r.cap.last.stopped, true);
  assert.equal(r.wake.held, false);
  assert.equal(r.locks.held(), false, "送完才放掉分頁鎖");
  const n = r.server.uploads.length;
  await r.clock.advance(10000);
  assert.equal(r.server.uploads.length, n, "結束後不再送");
});

test("電腦按繼續、但 iOS 不讓沒有使用者操作就開始收音：顯示「繼續收音」，狀態寫 needs_tap；按了之後是 resume 紀錄", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 600);
  await until(r, r.rec.pause());
  r.cap.ctx = "suspended";
  r.rec.handleCommand({ id: 21, kind: "resume" });
  await r.clock.advance(100);
  assert.ok(r.cap.last.resumes >= 1);
  await r.clock.advance(4000);
  assert.equal(r.rec.getState().state, "needs_tap");
  await r.clock.advance(1100);
  assert.equal(statuses(r).pop().state, "needs_tap");
  assert.equal(r.server.byType(3).length + r.server.byType(7).length, 0, "沒有收到聲音就不開 epoch");
  r.cap.ctx = "running";
  r.rec.tapResume();
  await play(r, 600);
  await r.clock.advance(600);
  assert.equal(r.server.byType(3).length, 1);
  assert.equal(r.server.byType(3)[0].epoch, 1);
  assert.equal(r.server.byType(7).length, 0);

  // 沒有使用者操作、麥克風一直沒回應（等使用者）：5 秒後改成顯示按鈕
  await until(r, r.rec.pause());
  r.cap.hangNext = true;
  r.rec.handleCommand({ id: 22, kind: "resume" });
  await r.clock.advance(6000);
  assert.equal(r.rec.getState().state, "needs_tap");
});

test("★：截到 800 位元組不切字、位置是目前的樣本；結束：end 在最後一筆聲音之後，全部送到才算結束", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 700);
  assert.equal(r.rec.mark("重".repeat(500)), true);
  await play(r, 300);
  const p = r.rec.end();
  assert.equal(r.rec.getState().state, "ending");
  assert.equal(await until(r, p), true);
  await r.clock.advance(2000);
  assert.equal(r.rec.getState().state, "ended");
  assert.equal(r.rec.getState().message, R.MSG.ENDED);
  const mark = r.server.byType(4)[0];
  assert.equal(mark.n, 798);
  assert.equal(mark.text, "重".repeat(266));
  assert.equal(mark.s, 7 * 1600);
  const end = r.server.byType(5)[0];
  assert.equal(end.s, 16000);
  assert.equal(r.server.recs[r.server.recs.length - 1].type, 5);
  assert.equal(r.rec.mark("x"), false);
  assert.equal(await r.rec.end(), false);
  await settle();
  assert.equal(r.idb.rows("streams").length, 0, "送完之後串流資料也刪掉");
});

test("重新整理：IndexedDB 裡沒送出的接著送、seq 接續；提供「繼續收音」，重新開始的原因是 3", async () => {
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r);
  await play(r, 1000);
  r.server.down = true;
  await play(r, 3000);
  r.rec.mark("斷線時按的");
  await play(r, 300);
  assert.ok(r.rec.getState().unsent_sec >= 3);
  r.rec.lifecycle("pagehide");
  await settle();
  r.rec.destroy();
  lockShared.holder = null;   // 分頁關掉，鎖跟著放掉
  const lastSeq = Math.max(...idb.rows("records").map((x) => x.seq));
  r.server.down = false;
  const r2 = rig({ idb, clock, server: r.server, lockShared });
  await until(r2, r2.rec.init());
  const st = r2.rec.getState();
  assert.equal(st.state, "needs_tap");
  assert.equal(st.message, R.MSG.RELOADED);
  assert.equal(st.meeting_id, 42);
  await r2.clock.advance(1000);
  assert.equal(r2.rec.getState().unsent_sec, 0);
  assert.deepEqual(r.server.recs.map((x) => x.seq), r.server.recs.map((_, i) => i), "全部照順序送到、沒有缺號");
  assert.equal(r.server.recs.length, lastSeq + 1 + statuses(r).filter((d) => d.state === "needs_tap").length);
  const a0 = audioOf(r, 0);
  assertContiguous(a0);
  assert.equal(a0.reduce((n, a) => n + a.n, 0), 43 * 1600, "pagehide 時不滿 0.5 秒的也寫了");
  assert.equal(r.server.byType(4)[0].text, "斷線時按的");
  r2.rec.tapResume();
  await play(r2, 1000);
  await r2.clock.advance(600);
  const intr = r.server.byType(7);
  assert.equal(intr.length, 1);
  assert.equal(intr[0].reason, R.REASON.UNLOADED);
  assert.equal(intr[0].epoch, 1);
  assert.ok(intr[0].s >= 43 * 1600);
  assert.ok(intr[0].seq > lastSeq);
  assertContiguous(audioOf(r, 1));
  await settle();
  assert.equal(idb.rows("records").length <= 2, true);
});

test("重新整理時連不上電腦：照手機記的狀態接回，照錄、照存，連上後補送", async () => {
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r);
  await play(r, 1000);
  await until(r, r.rec.pause());
  await r.clock.advance(500);
  r.rec.destroy();
  lockShared.holder = null;
  r.server.down = true;
  const r2 = rig({ idb, clock, server: r.server, lockShared });
  await until(r2, r2.rec.init());
  assert.equal(r2.rec.getState().state, "paused");
  r2.rec.tapResume();
  await play(r2, 2000);
  assert.ok(r2.rec.getState().unsent_sec >= 1.5);
  r.server.down = false;
  await play(r2, 9000);
  const res = r.server.byType(3);
  assert.equal(res.length, 1);
  assert.equal(res[0].epoch, 1);
  assert.deepEqual(r.server.recs.map((x) => x.seq), r.server.recs.map((_, i) => i));
});

test("電腦改由別台收音（409）：停止收音並顯示電腦的說明，沒送出的留在手機上、不再送", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  r.server.streamId = "OTHER";
  await play(r, 1000);
  await r.clock.advance(1000);
  const st = r.rec.getState();
  assert.equal(st.state, "ended");
  assert.equal(st.error, "已改由別台收音");
  assert.ok(st.refused_sec > 0, "電腦不收的另外算，留在手機上");
  assert.equal(st.unsent_sec, 0, "不會自動補送的不算「還沒送到」");
  assert.equal(st.refused_detail, "已改由別台收音");
  assert.equal(r.cap.last.stopped, true);
  const n = r.server.uploads.length;
  await r.clock.advance(20000);
  assert.equal(r.server.uploads.length, n);
});

test("電腦那邊會議已經結束（回應 state=ended）：手機停止收音、送完剩下的", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  r.server.state = "ended";
  await play(r, 600);
  await r.clock.advance(2000);
  assert.equal(r.rec.getState().state, "ended");
  assert.equal(r.rec.getState().message, R.MSG.REMOTE_ENDED);
  assert.equal(r.server.recs[r.server.recs.length - 1].type, 5);
  assert.equal(r.cap.last.stopped, true);
});

test("IndexedDB 失效：改放記憶體，提示「還沒送出的 N 秒重新整理就會不見」；送完改成可以重新整理", async () => {
  const r = rig();
  await startRec(r);
  r.server.down = true;
  await play(r, 2000);
  r.idb.broken = true;
  await play(r, 1000);
  let st = r.rec.getState();
  assert.equal(st.idb_ok, false);
  assert.equal(st.unsent_sec, 3);
  assert.equal(st.idb_warning, "手機暫存失效，還沒送出的 3 秒重新整理就會不見");
  r.server.down = false;
  await until(r, r.rec.pause());
  await r.clock.advance(9000);
  st = r.rec.getState();
  assert.equal(st.unsent_sec, 0);
  assert.equal(st.idb_warning, R.MSG.IDB_DONE);
  assert.equal(statuses(r).pop().idb_ok, false);
});

test("同一支手機只有一個分頁收音：拿不到鎖的分頁只能看，不開會、不上傳；沒有 Web Locks 就不擋", async () => {
  const shared = { holder: "別的分頁" };
  const r = rig({ lockShared: shared });
  await assert.rejects(until(r, r.rec.startMeeting({})), /別的分頁/);
  assert.equal(r.rec.getState().state, "other_tab");
  assert.equal(r.rec.getState().error, R.MSG.OTHER_TAB);
  assert.equal(r.cap.last.stopped, true);
  assert.equal(r.server.startCalls.length, 0);

  // 另一個分頁在錄（IndexedDB 裡有它的串流）：這個分頁打開時只能看，不碰它的資料
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const a = rig({ idb, clock, lockShared });
  await startRec(a);
  a.server.down = true;
  await play(a, 1000);
  const b = rig({ idb, clock, server: a.server, lockShared });
  await until(b, b.rec.init());
  assert.equal(b.rec.getState().state, "other_tab");
  assert.equal(b.fetch.calls.length, 0);

  const c = rig({ locks: null });
  await startRec(c);
  assert.equal(c.rec.getState().state, "recording");
});

test("開始會議的回應掉了：用同一個 stream_id 重送，電腦回同一場", async () => {
  const r = rig();
  let first = true;
  r.server.override = (req) => {
    if (req.url === "/api/live/start" && first) {
      first = false;
      r.server.handle(req);
      return new TypeError("Load failed");
    }
    return undefined;
  };
  const res = await startRec(r);
  assert.equal(res.meeting_id, 42);
  assert.equal(r.server.startCalls.length, 2);
  assert.equal(r.server.startCalls[0].body.room.stream_id, r.server.startCalls[1].body.room.stream_id);
  assert.equal(r.rec.getState().state, "recording");
});

test("開始會議被拒（409）：回到 idle 顯示原因、關掉麥克風；沒有麥克風權限：不送開始會議", async () => {
  const r = rig();
  r.server.override = (req) => (req.url === "/api/live/start" ? { status: 409, json: { detail: "會議進行中" } } : undefined);
  await assert.rejects(until(r, r.rec.startMeeting({})), /會議進行中/);
  const st = r.rec.getState();
  assert.equal(st.state, "idle");
  assert.equal(st.error, R.MSG.START_FAIL + "會議進行中");
  assert.equal(r.cap.last.stopped, true);
  assert.equal(r.wake.held, false);
  await settle();
  assert.equal(r.idb.rows("streams").length, 0);

  const r2 = rig();
  const e = new Error("The request is not allowed by the user agent");
  e.name = "NotAllowedError";
  r2.cap.failNext = e;
  await assert.rejects(until(r2, r2.rec.startMeeting({})), /not allowed/);
  assert.equal(r2.rec.getState().state, "idle");
  // 瀏覽器的英文錯誤換成看得懂、知道怎麼改的話（Safari 的設定在哪裡）
  assert.equal(r2.rec.getState().error, R.MSG.MIC_DENIED);
  assert.doesNotMatch(r2.rec.getState().error, /NotAllowedError|not allowed/);
  for (const [name, msg] of [["NotReadableError", R.MSG.MIC_BUSY], ["NotFoundError", R.MSG.MIC_NONE]]) {
    const rx = rig();
    const ex = new Error("x"); ex.name = name;
    rx.cap.failNext = ex;
    await assert.rejects(until(rx, rx.rec.startMeeting({})));
    assert.equal(rx.rec.getState().error, msg, name);
  }
  // 連不上電腦（iOS 離線時 fetch 丟 TypeError: Load failed）：不顯示英文
  const r4 = rig();
  r4.server.down = true;
  await assert.rejects(until(r4, r4.rec.startMeeting({}), 400000));
  assert.equal(r4.rec.getState().error, R.MSG.START_FAIL + R.MSG.NO_NET_START);
  assert.equal(r2.server.startCalls.length, 0);

  const r3 = rig();
  let n401 = 0;
  r3.server.override = (req) => (req.url === "/api/live/start" && req.headers["X-Token"] === "tok1" ? (n401++, { status: 401, json: { detail: "通行碼不對" } }) : undefined);
  await startRec(r3);
  assert.equal(n401, 1);
  assert.deepEqual(r3.tokens, [false, true], "401 重拿一次通行碼");
});

test("裝置睡過（單調時鐘停了、牆上時間有走）：新 epoch 的位置用牆上時間估計", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  await until(r, r.rec.pause());
  await r.clock.advance(1000);
  const wall0 = r.clock.wall();
  const s0 = r.server.sNow();
  r.server.down = true;   // 回來時還沒有新的 s_now
  r.clock.wallOffset += 60000;   // 鎖定 60 秒：performance.now() 沒走
  r.rec.tapResume();
  await play(r, 600);
  const recs = r.rec.outbox.pending(r.rec.key).map((x) => R.parseRecords(x.bytes)[0]);
  const res = recs.find((x) => x.type === 3);
  const expect = s0 + (r.clock.wall() - 600 + 100 - wall0) * 16 - 1600;
  near(res.s, expect, 32, "用牆上時間");
  assert.ok(res.s > s0 + 59 * 16000);
});

test("429：用回應的 s_now 重新對齊時間的基準，退避後重送", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 600);
  let once = true;
  r.server.override = (req) => {
    if (req.url === "/api/room/upload" && once) { once = false; return { status: 429, json: { detail: "聲音超前", s_now: 777777 } }; }
    return undefined;
  };
  await play(r, 600);
  assert.equal(r.rec.ref.s, 777777);
  await r.clock.advance(1500);
  assert.equal(r.rec.getState().unsent_sec, 0);
});

test("狀態紀錄：約每 5 秒一筆，內容小；螢幕常亮被系統放掉、回到前景再要一次", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 21000);
  const st = r.server.byType(6);
  assert.ok(st.length >= 4 && st.length <= 6, `${st.length} 筆`);
  for (const x of st) assert.ok(x.n < 400, `${x.n} 位元組`);
  assert.ok(JSON.parse(st[st.length - 1].text).level_db > -40);
  r.wake.held = false;
  r.wake.onchange(false);
  assert.equal(r.rec.getState().wake_lock, false);
  r.rec.lifecycle("visible");
  await settle();
  assert.equal(r.wake.requests, 2);
  assert.equal(r.rec.getState().wake_lock, true);
});

test("UI 收到狀態變化；還沒送出的秒數照門檻分顏色", async () => {
  const r = rig();
  const seen = [];
  r.rec.on((s) => seen.push(s.state));
  await startRec(r);
  r.server.down = true;
  await play(r, 62000);
  const st = r.rec.getState();
  assert.ok(st.unsent_sec > 60);
  assert.equal(st.unsent_level, "yellow");
  assert.equal(st.link, "down");
  assert.deepEqual([...new Set(seen)].slice(0, 2), ["starting", "recording"]);
});

test("輸入裝置：優先內建麥克風；瀏覽器版本字串", () => {
  const list = [
    { kind: "audioinput", label: "AirPods Pro", deviceId: "a" },
    { kind: "audioinput", label: "iPhone 麥克風", deviceId: "b" },
  ];
  assert.equal(R.chooseInput(list).deviceId, "b");
  assert.equal(R.chooseInput([{ kind: "audioinput", label: "iPad Microphone", deviceId: "c" }]).deviceId, "c");
  assert.equal(R.chooseInput([{ kind: "audioinput", label: "Bluetooth Headset", deviceId: "d" }]), null);
  assert.equal(R.isExternalInput("AirPods Pro"), true);
  const ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1";
  assert.equal(R.uaVersion(ua, 5), "iPhone iOS 17.2 Safari 17.2");
  const ipad = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15";
  assert.equal(R.uaVersion(ipad, 5), "iPad Safari 17.4");
  assert.equal(R.deviceKind(ipad, 0), "Mac");
});

test("電腦重啟過（不是目前那場）：先前沒送到的照樣補傳，送完從手機刪掉、放掉分頁鎖，可以開新的一場", async () => {
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r);
  r.server.down = true;
  await play(r, 2000);
  await settle();   // 最後一筆寫進 IndexedDB
  r.rec.destroy();
  lockShared.holder = null;
  r.server.down = false;
  r.server.current = false;
  r.server.state = "late";
  assert.equal(idb.rows("records").filter((x) => x.type === 1).reduce((n, x) => n + x.n, 0), 32000, "重新整理前手機上有 2 秒沒送出");
  const r2 = rig({ idb, clock, server: r.server, lockShared });
  await until(r2, r2.rec.init());
  assert.equal(r2.rec.getState().state, "idle");
  await r2.clock.advance(2000);
  assert.equal(r2.rec.getState().unsent_sec, 0);
  assert.equal(audioOf(r).reduce((n, a) => n + a.n, 0), 32000);
  await settle();
  assert.equal(idb.rows("records").length, 0);
  assert.equal(idb.rows("streams").length, 0);
  assert.equal(lockShared.holder, null, "送完就放掉鎖");
  r.server.streamId = null;
  r.server.current = true;
  r.server.state = "live";
  await startRec(r2);
  assert.equal(r2.rec.getState().state, "recording");
});

test("頁面剛載入就按開始、但接回了上次還沒結束的會議：不開新的一場，留在「繼續收音」", async () => {
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r);
  await play(r, 1000);
  r.rec.destroy();
  lockShared.holder = null;
  const r2 = rig({ idb, clock, server: r.server, lockShared });
  await assert.rejects(until(r2, r2.rec.startMeeting({})), /上次的會議還沒結束/);
  assert.equal(r2.rec.getState().state, "needs_tap");
  assert.equal(r2.cap.last.stopped, true);
  assert.equal(r.server.startCalls.length, 1);
  assert.equal(r2.rec.tapResume(), true);
});

test("開始會議失敗時放掉分頁鎖（別的分頁才能錄）", async () => {
  const r = rig();
  r.server.override = (req) => (req.url === "/api/live/start" ? { status: 403, json: { detail: "不行" } } : undefined);
  await assert.rejects(until(r, r.rec.startMeeting({})), /不行/);
  assert.equal(r.locks.held(), false);
});

test("估計位置：基準（s_now）比要估的時間點還新時往回推，不會把新的 epoch 放晚", async () => {
  const r = rig();
  await startRec(r);
  const t = r.clock.now();
  r.rec.ref = { s: 160000, mono: t + 300, wall: r.clock.wall() + 300 };
  assert.equal(r.rec._estimate(t), 160000 - 300 * 16);
  r.rec.ref = { s: 100, mono: t + 300, wall: r.clock.wall() + 300 };
  assert.equal(r.rec._estimate(t), 0, "不會變成負的");
});

// ---------------------------------------------------------------- 迴歸測試（每個測試在沒有修正時會失敗）

test("IndexedDB 失效後、離線時重新整理：之後錄的先不送，電腦回 next_seq 再整批改號，不會被當成重送丟掉", async () => {
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r);
  await play(r, 2000, 1000);
  await settle();
  idb.broken = true;                 // iOS：Connection to Indexed Database server lost，之後只放記憶體
  await play(r, 10000, 2000);        // 都送到、也確認了，但 IndexedDB 裡的序號停在失效那時
  await r.clock.advance(2000);
  const nextBefore = r.server.next;
  const maxEpochBefore = Math.max(...r.server.recs.map((x) => x.epoch));
  r.rec.destroy();
  lockShared.holder = null;
  idb.broken = false;                // 重新整理之後 IndexedDB 又能用了（內容是舊的）
  r.server.down = true;              // 重新整理時沒有網路
  const r2 = rig({ idb, clock, server: r.server, lockShared });
  await until(r2, r2.rec.init());
  assert.equal(r2.rec.getState().state, "needs_tap");
  r2.rec.tapResume();
  await play(r2, 5000, 3000);
  assert.ok(r2.rec.getState().unsent_sec >= 4.5, "離線時錄的留在手機上");
  r.server.down = false;
  await play(r2, 1000, 3000);
  await r2.clock.advance(3000);
  const fresh = audioOf(r).filter((a) => a.pcm[0] === 3000);
  assert.equal(fresh.reduce((n, a) => n + a.n, 0), 60 * 1600, "重新整理後錄的 6 秒全部送到電腦");
  assert.ok(fresh.every((a) => a.seq >= nextBefore && a.epoch > maxEpochBefore), "序號接在電腦後面、epoch 是新的");
  assert.ok(r.server.byType(7).some((x) => x.reason === R.REASON.UNLOADED && x.seq >= nextBefore), "中斷原因（重新整理）也送到");
  assert.deepEqual(r.server.recs.map((x) => x.seq), r.server.recs.map((_, i) => i));
  assertContiguous(fresh);
  assert.equal(r2.rec.getState().unsent_sec, 0);
});

test("離線接回、還沒確認過序號就又重新整理（這次連得上）：接回時先照電腦的 next_seq 改號再刪", async () => {
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r);
  await play(r, 1000, 1000);
  await settle();
  idb.broken = true;
  await play(r, 5000, 2000);
  await r.clock.advance(2000);
  r.rec.destroy();
  lockShared.holder = null;
  idb.broken = false;
  r.server.down = true;
  const r2 = rig({ idb, clock, server: r.server, lockShared });
  await until(r2, r2.rec.init());
  r2.rec.tapResume();
  await play(r2, 3000, 3000);
  await settle();
  assert.ok(idb.rows("streams")[0].hold, "還沒確認的起點記在 IndexedDB");
  r2.rec.destroy();
  lockShared.holder = null;
  r.server.down = false;
  const r3 = rig({ idb, clock, server: r.server, lockShared });
  await until(r3, r3.rec.init());
  await r3.clock.advance(3000);
  const fresh = audioOf(r).filter((a) => a.pcm[0] === 3000);
  assert.equal(fresh.reduce((n, a) => n + a.n, 0), 30 * 1600, "離線時錄的 3 秒全部送到");
  assert.deepEqual(r.server.recs.map((x) => x.seq), r.server.recs.map((_, i) => i));
  assert.equal(r3.rec.getState().unsent_sec, 0);
  await settle();
  assert.equal(idb.rows("streams")[0].hold, null);
});

test("IndexedDB 失效、暫停後重新整理（連得上）：新的 epoch 比電腦看過的都大（不會被當成暫停中的聲音丟掉）", async () => {
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r);
  await play(r, 1000);
  await settle();
  idb.broken = true;
  await until(r, r.rec.pause());
  r.rec.tapResume();                 // 只在記憶體裡開了 epoch 1
  await play(r, 2000);
  await until(r, r.rec.pause());
  await r.clock.advance(2000);
  const maxEpoch = Math.max(...r.server.recs.map((x) => x.epoch));
  const pauseEpoch = r.server.byType(2).pop().epoch;
  assert.equal(maxEpoch, 1);
  r.rec.destroy();
  lockShared.holder = null;
  idb.broken = false;
  const r2 = rig({ idb, clock, server: r.server, lockShared });
  await until(r2, r2.rec.init());
  r2.rec.tapResume();
  await play(r2, 2000, 3000);
  await r2.clock.advance(1000);
  const fresh = audioOf(r).filter((a) => a.pcm[0] === 3000);
  assert.ok(fresh.length >= 3);
  for (const a of fresh) assert.ok(a.epoch > maxEpoch && a.epoch > pauseEpoch, `epoch ${a.epoch} 和電腦看過的重複`);
  assert.deepEqual(r.server.recs.map((x) => x.seq), r.server.recs.map((_, i) => i));
});

test("電腦的確認比回應晚（寫進硬碟後才推進 durable_seq）：結束後照樣去問，最後一筆確認了才算已結束、放掉分頁鎖", async () => {
  const r = rig();
  r.server.durableLag = 1000;
  await startRec(r);
  await play(r, 3000);
  await until(r, r.rec.end());
  await r.clock.advance(5000);
  const st = r.rec.getState();
  assert.equal(st.state, "ended");
  assert.equal(st.unsent_sec, 0);
  assert.equal(r.locks.held(), false);
  assert.equal(r.wake.held, false);
  const n = r.server.uploads.length;
  await r.clock.advance(10000);
  assert.equal(r.server.uploads.length, n, "確認完就不再問");
  Object.assign(r.server, { streamId: null, next: 0, durable: -1, recs: [], recvAt: [] });
  await startRec(r);
  assert.equal(r.rec.getState().state, "recording", "可以開下一場");
});

test("電腦重啟過的先前串流、確認又比回應晚：送完之後照樣去問，確認了才從手機刪掉、放掉鎖", async () => {
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r);
  r.server.down = true;
  await play(r, 2000);
  await settle();
  r.rec.destroy();
  lockShared.holder = null;
  Object.assign(r.server, { down: false, current: false, state: "late", durableLag: 1000 });
  const r2 = rig({ idb, clock, server: r.server, lockShared });
  await until(r2, r2.rec.init());
  await r2.clock.advance(5000);
  assert.equal(r2.rec.getState().unsent_sec, 0);
  await settle();
  assert.equal(idb.rows("records").length, 0);
  assert.equal(lockShared.holder, null);
});

test("停收音收尾中（中斷要回 worklet 的聲音）收到暫停指令：等收尾完再暫停，回報收到時已經在暫停", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  const s1 = r.cap.last;
  s1.flush = () => new Promise(() => {});   // Safari：flush 的來回最多約 0.3 秒
  s1.sink.event("muted");                    // 收音中斷：開始收尾
  assert.equal(r.rec.stopping, true);
  assert.equal(r.rec.handleCommand({ id: "c1", kind: "pause" }), true);
  await play(r, 2000);
  await r.clock.advance(1500);
  assert.equal(r.rec.getState().state, "paused");
  const pauses = r.server.byType(2);
  assert.equal(pauses.length, 1);
  assert.equal(audioOf(r).filter((a) => a.seq > pauses[0].seq).length, 0, "暫停之後沒有再錄");
  const acked = statuses(r).filter((d) => d.cmd_ack.includes("c1"));
  assert.equal(acked.length, 1);
  assert.equal(acked[0].state, "paused");

  // 使用者自己在收尾中按暫停、結束：也是等收尾完照做，不會悄悄沒做
  const r2 = rig();
  await startRec(r2);
  await play(r2, 1000);
  r2.cap.last.flush = () => new Promise(() => {});
  r2.cap.last.sink.event("muted");
  const p = r2.rec.pause();
  assert.equal(await until(r2, p), true);
  assert.equal(r2.rec.getState().state, "paused");
});

test("拿通行碼卡住（UI 的 fetch 沒有回應）：開始會議不會一直停在「開始中」，逾時後再試", async () => {
  const r = rig();
  let n = 0;
  r.rec.getToken = () => (n++ === 0 ? new Promise(() => {}) : Promise.resolve("tok1"));
  const res = await startRec(r);
  assert.equal(res.meeting_id, 42);
  assert.equal(r.rec.getState().state, "recording");
});

test("開始會議的回應掉了、重送時電腦已經在走：epoch 0 從電腦回的位置開始，不是 0", async () => {
  const r = rig();
  let first = true;
  r.server.override = (req) => {
    if (req.url === "/api/live/start" && first) {
      first = false;
      r.server.handle(req);              // 電腦收到了、開始了，回應在行動網路上掉了
      return new TypeError("Load failed");
    }
    return undefined;
  };
  await startRec(r);
  const sNow = r.server.startReplies[1].s_now;
  assert.ok(sNow >= 15000, `重送時的 s_now ${sNow}`);
  await play(r, 1000);
  await r.clock.advance(600);
  const a = audioOf(r)[0];
  assert.equal(a.epoch, 0);
  near(a.s, sNow, 1600, "epoch 0 的起點");
});

test("鎖螢幕、切 App（iOS 在背景把音軌靜音）：原因寫 1（不是麥克風）；回到前景自己試一次重開，不用按", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  r.setVisible(false);
  r.rec.lifecycle("hidden");
  r.cap.last.sink.event("muted");
  await r.clock.advance(5000);
  assert.equal(r.rec.getState().state, "needs_tap");
  const n = r.cap.sessions.length;
  r.setVisible(true);
  r.rec.lifecycle("visible");
  assert.equal(r.cap.sessions.length, n + 1, "回到前景自己重開");
  assert.equal(r.cap.last.opts.gesture, false);
  assert.equal(r.rec.getState().state, "interrupted");
  await play(r, 1000);
  await r.clock.advance(600);
  assert.equal(r.rec.getState().state, "recording");
  const intr = r.server.byType(7);
  assert.equal(intr.length, 1);
  assert.equal(intr[0].reason, R.REASON.HIDDEN);

  // 重新整理之後（不是在這個頁面停的）不會自己開麥克風
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const a = rig({ idb, clock, lockShared });
  await startRec(a);
  await play(a, 1000);
  a.rec.destroy();
  lockShared.holder = null;
  const b = rig({ idb, clock, server: a.server, lockShared });
  await until(b, b.rec.init());
  b.rec.lifecycle("visible");
  assert.equal(b.cap.sessions.length, 0);
  assert.equal(b.rec.getState().state, "needs_tap");
});

test("結束時還有沒送完的：螢幕常亮留到送完（已結束）才放，結束中回到前景再要一次", async () => {
  const r = rig();
  await startRec(r);
  r.server.down = true;
  await play(r, 5000);
  await until(r, r.rec.end());
  assert.equal(r.rec.getState().state, "ending");
  assert.equal(r.wake.held, true, "結束中螢幕還要亮著");
  r.wake.held = false;
  r.wake.onchange(false);              // 系統放掉了
  r.rec.lifecycle("hidden");
  r.rec.lifecycle("visible");
  await settle();
  assert.equal(r.wake.held, true, "回到前景再要一次");
  r.server.down = false;
  await r.clock.advance(20000);
  assert.equal(r.rec.getState().state, "ended");
  assert.equal(r.wake.held, false);
});

test("看門狗：畫面開著卻 3 秒沒聲音停的，按「繼續收音」要換新的 AudioContext；1.5 秒時先用 stall 方式叫醒", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  const s1 = r.cap.last;
  await r.clock.advance(2000);
  assert.equal(s1.stallResumes, 1, "1.5 秒：告訴瀏覽器那層是停住了（running 也要 suspend 再 resume）");
  await r.clock.advance(8000);
  assert.equal(r.rec.getState().state, "needs_tap");
  assert.equal(r.rec.tapResume(), true);
  assert.equal(r.cap.last.opts.gesture, true);
  assert.equal(r.cap.last.opts.fresh, true, "換新的 AudioContext");
  await play(r, 1000);
  await until(r, r.rec.pause());
  r.rec.tapResume();
  assert.equal(r.cap.last.opts.fresh, false, "一般的繼續沿用");
});

test("載不到收音程式（離線）：顯示沒有網路，不是「拿不到麥克風」", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 600);
  await until(r, r.rec.pause());
  const e = new TypeError("Load failed");
  e.network = true;
  r.cap.failNext = e;
  r.rec.tapResume();
  await r.clock.advance(100);
  assert.equal(r.rec.getState().state, "needs_tap");
  assert.equal(r.rec.getState().error, R.MSG.NO_NET_RESTART);
});

test("重新整理時讀不完 IndexedDB（積壓太多、舊手機讀很久）：明確提示錄音還留在手機上", async () => {
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r);
  r.server.down = true;
  await play(r, 3000);
  await settle();
  r.rec.destroy();
  lockShared.holder = null;
  idb.txHook = (names, mode) => (mode === "readonly" && names.includes("records") ? "hang" : undefined);
  const r2 = rig({ idb, clock, server: r.server, lockShared });
  await until(r2, r2.rec.init());
  const st = r2.rec.getState();
  assert.equal(st.idb_ok, false);
  assert.equal(st.idb_warning, R.MSG.IDB_LOAD_FAIL);
  assert.ok(idb.rows("records").length >= 6, "手機上的沒有刪");
});

test("回應的 next_seq 比手機編到的還大（照理不會發生）：之後的編號跳過去，不和電腦已經有的重複", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  await r.clock.advance(600);
  const seq = r.rec.seq;
  r.rec._confirm(r.uploader ? r.uploader.get(r.rec.key) : r.rec.uploader.get(r.rec.key), { next_seq: seq + 50 });
  assert.equal(r.rec.seq, seq + 50);
  assert.ok(r.rec.epoch > seq + 50);
});

// ---------------------------------------------------------------- 離線重新整理時，手機上不只一場
async function twoMeetings(seed, first) {   // first(r)：第一場怎麼收尾；接著開第二場、斷線、重新整理（還是連不上）
  const idb = new FakeIDB(), clock = new FakeClock(), lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared, seed });
  await startRec(r, { title: "A" });
  const keyA = r.rec.key;
  await play(r, 1000);
  await first(r);
  r.server.override = null; r.server.streamId = null; r.server.meetingId = 43;
  await startRec(r, { title: "B" });
  const keyB = r.rec.key;
  assert.notEqual(keyA, keyB);
  await play(r, 1000);
  r.server.down = true;
  await play(r, 500);
  r.rec.lifecycle("pagehide"); await settle(); r.rec.destroy(); lockShared.holder = null;
  const reload = async () => {
    const x = rig({ idb, clock, server: r.server, lockShared, seed: seed + 1000 });
    await until(x, x.rec.init());
    return x;
  };
  return { r, reload, keyA, keyB, idb, lockShared };
}
const refusedA = async (r) => {   // 第一場改由別台收音：上傳回 409
  r.server.streamId = "someone-else";
  await play(r, 1000);
  await r.clock.advance(3000);
  assert.equal(r.rec.getState().state, "ended");
  assert.ok(r.rec.getState().refused_sec > 0);
};
const unsentA = async (r) => {   // 第一場按了結束，但是最後一段一直送不出去
  r.server.override = (req) => (req.url === "/api/room/upload" ? new TypeError("Load failed") : undefined);
  await play(r, 1000);
  await until(r, r.rec.end());
  r.rec.st.state = "ended";   // 直接擺成可以開下一場（實際上是重新整理後、接回期間就按了開始，見 ext_mic.test.js）
};

for (const [name, first] of [["被電腦拒收", refusedA], ["按了結束、還沒送完", unsentA]]) {
  test(`離線重新整理，先前有一場${name}：接回的一定是最近開的那一場`, async () => {
    for (let seed = 1; seed <= 8; seed++) {   // 串流鍵是亂數：不同的排列都要對
      const t = await twoMeetings(seed, first);
      const r2 = await t.reload();
      assert.equal(r2.rec.key, t.keyB, "seed " + seed);
      assert.equal(r2.rec.getState().state, "needs_tap");
      assert.equal(r2.rec.getState().meeting_id, 43);
      r2.rec.destroy();
    }
  });
}

test("離線重新整理，先前有一場被電腦拒收：之後錄的都送進正在開的那一場，結束也送到；被拒收的留著可以刪", async () => {
  const t = await twoMeetings(5, refusedA);
  const r2 = await t.reload();
  assert.ok(r2.rec.getState().refused_sec > 0, "照樣看得到有一段電腦不收");
  assert.equal(r2.rec.getState().refused_detail, "已改由別台收音");
  assert.ok(r2.rec.tapResume());
  await play(r2, 3000);
  const before = t.r.server.byType(1).length;
  r2.server.down = false;
  await play(r2, 7000);
  assert.ok(t.r.server.byType(1).length > before);
  assert.equal(r2.rec.getState().state, "recording");
  await until(r2, r2.rec.end());
  await r2.clock.advance(3000);
  assert.equal(r2.rec.getState().state, "ended");
  assert.equal(t.r.server.byType(5).length, 1);
  assert.equal(r2.rec.discardRefused(), 1);
  assert.equal(r2.rec.getState().refused_sec, 0);
});

test("只有一場、被電腦拒收後離線重新整理：不接回來錄；下次連得上而且電腦又收了，就照電腦的", async () => {
  const idb = new FakeIDB(), clock = new FakeClock(), lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r, { title: "A" });
  const keyA = r.rec.key, stream = r.rec.streamId;
  await play(r, 1000);
  await refusedA(r);
  r.server.down = true;
  r.rec.lifecycle("pagehide"); await settle(); r.rec.destroy(); lockShared.holder = null;
  const r2 = rig({ idb, clock, server: r.server, lockShared, seed: 7 });
  await until(r2, r2.rec.init());
  assert.equal(r2.rec.key, null);
  assert.equal(r2.rec.getState().state, "idle");
  assert.ok(r2.rec.getState().refused_sec > 0);
  assert.equal(r2.locks.held(), false, "沒在錄：別的分頁可以錄");
  r2.rec.destroy(); lockShared.holder = null;
  r.server.down = false;
  r.server.streamId = stream;
  const r3 = rig({ idb, clock, server: r.server, lockShared, seed: 8 });
  await until(r3, r3.rec.init());
  assert.equal(r3.rec.key, keyA);
  assert.equal(r3.rec.outbox.meta(keyA).refused, null);
  assert.equal(r3.rec.getState().refused_sec, 0);
});

test("重新整理時電腦說不收（那場刪掉了），之後又離線重新整理：還記得，不接回來錄", async () => {
  const idb = new FakeIDB(), clock = new FakeClock(), lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r, { title: "A" });
  r.server.down = true;
  await play(r, 3000);
  r.rec.lifecycle("pagehide"); await settle(); r.rec.destroy(); lockShared.holder = null;
  r.server.down = false;
  r.server.streamId = "DELETED";
  const r2 = rig({ idb, clock, server: r.server, lockShared, seed: 7 });
  await until(r2, r2.rec.init());
  assert.ok(r2.rec.getState().refused_sec > 0);
  await settle(); r2.rec.destroy(); lockShared.holder = null;
  r.server.down = true;
  const r3 = rig({ idb, clock, server: r.server, lockShared, seed: 8 });
  await until(r3, r3.rec.init());
  assert.equal(r3.rec.key, null);
  assert.ok(r3.rec.getState().refused_sec > 0);
});

for (const [name, resp, url] of [
  ["上傳被連線檢查擋下（403）", { status: 403, json: { detail: "連線來源不在 Tailscale 的位址範圍內", gate: true } }, "/api/room/upload"],
  ["重新整理時被連線檢查擋下（403）", { status: 403, json: { detail: "連線來源不在 Tailscale 的位址範圍內", gate: true } }, "/api/room/state"],
  ["上傳回 404", { status: 404, json: { detail: "Not Found" } }, "/api/room/upload"],
  ["重新整理時回 404", { status: 404, json: { detail: "Not Found" } }, "/api/room/state"],
]) {
  test(`${name}：不記成電腦不收，之後離線重新整理照樣接回正在開的那一場，連上後送得到`, async () => {
    const idb = new FakeIDB(), clock = new FakeClock(), lockShared = { holder: null };
    let r = rig({ idb, clock, lockShared });
    const server = r.server;
    await startRec(r, { title: "A" });
    const key = r.rec.key;
    await play(r, 1000);
    const leave = async () => { r.rec.lifecycle("pagehide"); await settle(); r.rec.destroy(); lockShared.holder = null; };
    const blocked = (req) => (req.url.startsWith(url) ? resp : undefined);
    if (url === "/api/room/state") {
      server.down = true;            // 先斷線，手機上才有還沒送的
      await play(r, 1000);
      await leave();
      server.down = false; server.override = blocked;
      r = rig({ idb, clock, server, lockShared, seed: 7 });
      await until(r, r.rec.init());
      assert.ok(r.rec.getState().refused_sec > 0, "這個頁面照實說電腦不收");
    } else {
      server.override = blocked;
      await play(r, 1000);
      await r.clock.advance(3000);
    }
    assert.ok(!r.rec.outbox.meta(key).refused, "不寫進 meta");
    await leave();
    server.override = null; server.down = true;
    const r2 = rig({ idb, clock, server, lockShared, seed: 8 });
    await until(r2, r2.rec.init());
    assert.equal(r2.rec.key, key);
    assert.equal(r2.rec.getState().state, "needs_tap");
    assert.ok(r2.rec.tapResume());
    await play(r2, 2000);
    const before = server.byType(1).length;
    server.down = false;
    await play(r2, 7000);
    assert.ok(server.byType(1).length > before);
  });
}

// ================================================================ 公司版的頁面：畫面上的話換掉（create 的 texts）
// 只有 create() 用得到的部分：假時鐘、假麥克風、假 fetch 由 env 帶進去
function textsWindow() {
  return {
    performance: { now: () => 0 }, setTimeout: () => 0, clearTimeout() {}, fetch: () => new Promise(() => {}),
    crypto: { getRandomValues: (b) => b }, document: { visibilityState: "visible", addEventListener() {} },
    navigator: { userAgent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/140.0.0.0 Edg/140.0.0.0", maxTouchPoints: 0 },
    addEventListener() {},
  };
}
function named(name) { const e = new Error("x"); e.name = name; return e; }

test("create({texts})：畫面上的話可以換掉（captureError 也是）；之後不帶 texts 的 create() 回到手機的說法；R.MSG 不變、還是凍結的", async () => {
  const before = JSON.stringify(Object.entries(R.MSG).map(([k, v]) => [k, typeof v === "function" ? v(7) : v]));
  assert.equal(typeof R.captureError, "function", "captureError 有匯出");
  assert.equal(R.captureError(named("NotAllowedError")), R.MSG.MIC_DENIED);
  const r = rig();   // 借它的假時鐘、假麥克風、假電腦
  const texts = { MIC_DENIED: "瀏覽器沒有允許這個網頁用麥克風。", MIC_NONE: "找不到麥克風：請確認麥克風已經接好", ENDED: "已結束，錄音都送到伺服器了",
    NO_NET_RESTART: "連不上伺服器，載不到收音的程式", idbFail: (sec) => `這個瀏覽器的暫存失效，還沒送出的 ${sec} 秒重新整理就會不見` };
  try {
    const rec = R.create({ window: textsWindow(), env: r.env, getToken: async () => "tok", texts: texts });
    // 沒換的照舊，換了的用新的；R.MSG（remote.js 拿來比對的那一份）不變
    assert.equal(R.captureError(named("NotAllowedError")), texts.MIC_DENIED);
    assert.equal(R.captureError(named("OverconstrainedError")), texts.MIC_NONE);
    assert.equal(R.captureError(named("NotReadableError")), R.MSG.MIC_BUSY);
    assert.equal(R.captureError(Object.assign(new Error("x"), { network: true })), texts.NO_NET_RESTART);
    assert.notEqual(R.MSG.MIC_DENIED, texts.MIC_DENIED);
    // 收音程式自己寫出來的話也是新的：麥克風被拒、結束
    r.cap.failNext = named("NotAllowedError");
    const bad = rec.startMeeting({ title: "x" });
    bad.catch(() => {});
    await assert.rejects(until(r, bad));
    assert.equal(rec.getState().state, "idle");
    assert.equal(rec.getState().error, texts.MIC_DENIED);
    await until(r, rec.startMeeting({ title: "x" }));
    for (let t = 0; t < 1000; t += 100) { await r.clock.advance(100); r.cap.last.sink.block(mkBlock(1000)); }
    assert.equal(await until(r, rec.end()), true);
    await r.clock.advance(2000);
    assert.equal(rec.getState().state, "ended");
    assert.equal(rec.getState().message, texts.ENDED);
    assert.notEqual(R.MSG.ENDED, texts.ENDED);
    rec.destroy();
  } finally {
    // 之後不帶 texts：回到手機的說法（同一頁不會兩種都用；這裡也讓後面的測試不受影響）
    const plain = R.create({ window: textsWindow(), env: rig().env, getToken: async () => "tok" });
    plain.destroy();
  }
  assert.equal(R.captureError(named("NotAllowedError")), R.MSG.MIC_DENIED);
  assert.equal(R.captureError(Object.assign(new Error("x"), { network: true })), R.MSG.NO_NET_RESTART);
  assert.equal(JSON.stringify(Object.entries(R.MSG).map(([k, v]) => [k, typeof v === "function" ? v(7) : v])), before, "R.MSG 一個字都沒變");
  assert.ok(Object.isFrozen(R.MSG));
  assert.throws(() => { "use strict"; R.MSG.ENDED = "x"; }, TypeError);
});

test("create({texts})：不認得的鍵、型別不對（字串和函式弄反）直接丟錯，原本的話不受影響", () => {
  const mk = (texts) => () => R.create({ window: textsWindow(), env: rig().env, texts: texts });
  assert.throws(mk({ NOT_A_MESSAGE: "x" }), /texts：不認得的訊息 NOT_A_MESSAGE/);
  assert.throws(mk({ ENDED: () => "x" }), /texts：不認得的訊息 ENDED/);
  assert.throws(mk({ idbFail: "x" }), /texts：不認得的訊息 idbFail/);
  assert.throws(mk({ MIC_DENIED: "可以", toString: "x" }), /texts：不認得的訊息 toString/);   // 物件原本就有的名字不算
  assert.throws(mk({ ENDED: null }), /texts：不認得的訊息 ENDED/);
  assert.equal(R.captureError(named("NotAllowedError")), R.MSG.MIC_DENIED, "丟錯的那幾次沒有換掉任何一句");
  // 空的 texts 沒問題
  R.create({ window: textsWindow(), env: rig().env, texts: {} }).destroy();
  R.create({ window: textsWindow(), env: rig().env }).destroy();
  assert.equal(R.captureError(named("NotAllowedError")), R.MSG.MIC_DENIED);
});
