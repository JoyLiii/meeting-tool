// 收音程式的迴歸測試：每個修正一個小測試（假電腦、假時鐘、假 IndexedDB），拿掉修正就會失敗。
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { loadRecorder, FakeIDB, FakeClock, HANG, rig, until, play, startRec, settle } = require("./helpers");

const R = loadRecorder();
const statuses = (srv) => srv.byType(6).map((x) => JSON.parse(x.text));
// 假電腦照常處理（override 裡面用：不要再進一次 override）
function plainHandle(srv, req) { const o = srv.override; srv.override = null; try { return srv.handle(req); } finally { srv.override = o; } }

// 假電腦開下一場：編號、序號、指令都從頭來（和真的 RoomStream 一樣，指令編號每個串流從 c1 開始）
function nextMeeting(srv, mid) {
  Object.assign(srv, { streamId: null, started: null, recs: [], next: 0, durable: -1, recvAt: [], state: "live", cmds: [],
    meetingId: mid, current: true });
}

// 重新整理：同一個 IndexedDB、同一個電腦，開一個新的收音程式接回
async function reload(r) {
  r.rec.lifecycle("pagehide");
  await settle();
  r.rec.destroy();
  r.locks.shared.holder = null;
  const r2 = rig({ idb: r.idb, clock: r.clock, server: r.server, lockShared: r.locks.shared });
  await until(r2, r2.rec.init());
  return r2;
}

test("同一個頁面開第二場：電腦的指令編號又從 c1 開始，暫停照樣會做（不會被當成上一場做過的）", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  r.server.cmds.push({ id: "c1", kind: "stop" });   // 第一場：電腦按停止
  await play(r, 600);
  await r.clock.advance(3000);
  assert.equal(r.rec.getState().state, "ended");
  nextMeeting(r.server, 43);
  const res = await startRec(r);
  assert.equal(res.meeting_id, 43);
  await play(r, 1000);
  r.server.cmds.push({ id: "c1", kind: "pause" });  // 第二場的第一個指令
  await play(r, 600);
  await r.clock.advance(2000);
  assert.equal(r.rec.getState().state, "paused", "電腦按的暫停要做：麥克風要關掉");
  assert.equal(r.cap.last.stopped, true);
  assert.ok(statuses(r.server).some((d) => d.cmd_ack.includes("c1")), "回報收到了");
  assert.equal(r.server.byType(2).length, 1);
});

test("/ws 推來的指令：會議編號在外層（{type, meeting_id, cmd}），別場的不理", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  assert.equal(r.rec.handleCommand({ type: "room_cmd", meeting_id: 999, cmd: { id: "c7", kind: "pause" } }), false);
  await r.clock.advance(500);
  assert.equal(r.rec.getState().state, "recording");
  assert.equal(r.rec.handleCommand({ type: "room_cmd", meeting_id: 42, cmd: { id: "c7", kind: "pause" } }), true);
  await r.clock.advance(1000);
  assert.equal(r.rec.getState().state, "paused");
});

test("重新整理之後接回的：電腦或平板按繼續，手機不自己開麥克風，等拿著手機的人按「繼續收音」", async () => {
  // 使用者在手機上按了暫停，之後重新整理
  const r = rig({ idb: new FakeIDB(), clock: new FakeClock() });
  await startRec(r);
  await play(r, 1000);
  assert.equal(await until(r, r.rec.pause()), true);
  await r.clock.advance(1500);
  const r2 = await reload(r);
  assert.equal(r2.rec.getState().state, "paused");
  // /ws 推來的繼續
  assert.equal(r2.rec.handleCommand({ type: "room_cmd", meeting_id: 42, cmd: { id: "c1", kind: "resume" } }), true);
  await r2.clock.advance(2000);
  assert.equal(r2.cap.sessions.length, 0, "沒有人按，不能開麥克風");
  const st = r2.rec.getState();
  assert.equal(st.state, "needs_tap");
  assert.equal(st.message, R.MSG.REMOTE_RESUME);
  const last = statuses(r.server).filter((d) => d.cmd_ack.includes("c1"));
  assert.equal(last.length, 1, "回報收到了（電腦顯示「等手機按繼續收音」）");
  assert.equal(last[0].state, "needs_tap");
  // 按了才開，而且是在按下的當下
  assert.equal(r2.rec.tapResume(), true);
  assert.equal(r2.cap.sessions.length, 1);
  assert.equal(r2.cap.last.opts.gesture, true);
  await play(r2, 1000);
  await r2.clock.advance(600);
  assert.equal(r.server.byType(3).length, 1, "暫停之後接著錄：是「繼續」紀錄");

  // 上傳的回應帶來的繼續（重新整理時正在錄音 → 請按繼續收音）也一樣
  const q = rig({ idb: new FakeIDB(), clock: new FakeClock() });
  await startRec(q);
  await play(q, 1000);
  const q2 = await reload(q);
  assert.equal(q2.rec.getState().state, "needs_tap");
  q.server.cmds.push({ id: "c1", kind: "resume" });
  await q2.clock.advance(3000);
  assert.equal(q2.cap.sessions.length, 0);
  assert.equal(q2.rec.getState().state, "needs_tap");
  assert.ok(statuses(q.server).some((d) => d.cmd_ack.includes("c1")));
});

test("按過的頁面、但畫面看不到（切到別的 App、鎖螢幕）時電腦按繼續：不在背景開麥克風", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  assert.equal(await until(r, r.rec.pause()), true);
  r.setVisible(false);
  assert.equal(r.rec.handleCommand({ type: "room_cmd", meeting_id: 42, cmd: { id: "c4", kind: "resume" } }), true);
  await r.clock.advance(1000);
  assert.equal(r.cap.sessions.length, 1, "沒有再開");
  assert.equal(r.rec.getState().state, "needs_tap");
  // 畫面看得到、同一個頁面按過：照設計自己試著重開（沒有手勢）
  const v = rig();
  await startRec(v);
  await play(v, 1000);
  assert.equal(await until(v, v.rec.pause()), true);
  assert.equal(v.rec.handleCommand({ type: "room_cmd", meeting_id: 42, cmd: { id: "c4", kind: "resume" } }), true);
  assert.equal(v.cap.sessions.length, 2);
  assert.equal(v.cap.last.opts.gesture, false);
});

test("開始會議的回應卡住（電腦收到了、回應一直沒回來）：每次最多等 15 秒就再送，接上同一場", async () => {
  const r = rig();
  let first = true;
  const at = [];
  r.server.override = (req) => {
    if (req.url !== "/api/live/start") return undefined;
    at.push(r.clock.now());
    if (first) { first = false; plainHandle(r.server, req); return HANG; }   // 電腦開好了，回應卡在半路
    return undefined;
  };
  const t0 = r.clock.now();
  const res = await startRec(r);
  assert.equal(res.meeting_id, 42);
  assert.equal(at.length, 2);
  assert.ok(at[1] - t0 <= 17000, `第二次在 ${at[1] - t0} 毫秒才送`);
  assert.equal(r.rec.getState().state, "recording");
  await play(r, 1000);
  await r.clock.advance(600);
  const intr = r.server.byType(7);
  assert.equal(intr.length, 1);
  assert.equal(intr[0].reason, R.REASON.NETWORK, "前面沒錄到的那段是網路造成的");
});

test("第一次就拿到回應、但 s_now 不是 0（電腦開好到回應之間過了一點時間）：不寫「網路中斷」", async () => {
  const r = rig();
  r.server.override = (req) => {
    if (req.url !== "/api/live/start") return undefined;
    const out = plainHandle(r.server, req);
    out.json.s_now = 80;
    return out;
  };
  await startRec(r);
  await play(r, 1000);
  await r.clock.advance(600);
  assert.equal(r.server.byType(7).length, 0);
  assert.equal(r.server.byType(1)[0].s, 80);
});

// 兩個先前的串流都在手機上、重新整理時離線：第一個接回（目前這場），第二個只補傳。之後連上、電腦說第二個已經結束（late）
test("離線接回、沒有接成目前這場的先前串流：連上後上傳的回應說 late，手機補一筆「結束」再刪", async () => {
  const clock = new FakeClock();
  const idb = new FakeIDB();
  const idbB = new FakeIDB();
  for (const [db, seed, mid] of [[idb, 7, 41], [idbB, 9, 42]]) {
    const x = rig({ idb: db, clock, seed });
    x.server.meetingId = mid;
    await startRec(x);
    x.server.down = true;
    await play(x, 1000);
    x.rec.lifecycle("pagehide");
    await settle();
    x.rec.destroy();
  }
  const data = idb.dbs.get("mt-rec"), dataB = idbB.dbs.get("mt-rec");
  for (const name of ["streams", "records"]) {
    data.stores.get(name).rows.push(...dataB.stores.get(name).rows);
    data.stores.get(name).rows.sort((a, b) => (JSON.stringify(a.k) < JSON.stringify(b.k) ? -1 : 1));
  }
  const metas = idb.rows("streams");
  assert.equal(metas.length, 2);
  const srv = { recs: {}, next: {}, state: {} };
  for (const m of metas) {
    const seqs = idb.rows("records").filter((v) => v.key === m.key).map((v) => v.seq);
    srv.next[m.stream_id] = Math.min(...seqs);
    srv.recs[m.stream_id] = [];
    srv.state[m.stream_id] = "live";
  }
  let online = false;
  const r = rig({ idb, clock });
  r.server.override = (req) => {
    if (!online) return new TypeError("Load failed");
    if (req.url !== "/api/room/upload") return { status: 404, json: { detail: "沒有" } };
    const id = req.headers["X-Stream"];
    const got = R.parseRecords(req.body && req.body.length ? req.body : new Uint8Array(0));
    for (const x of got) { if (x.seq < srv.next[id]) continue; if (x.seq > srv.next[id]) break; srv.recs[id].push(x); srv.next[id]++; }
    return { status: 200, json: { durable_seq: srv.next[id] - 1, next_seq: srv.next[id], need_from: null, state: srv.state[id], cmd: null, s_now: 0, t0: 1 } };
  };
  await until(r, r.rec.init());
  const cur = r.rec.getState().stream_key;
  assert.ok(cur);
  const old = metas.find((m) => m.key !== cur);
  srv.state[old.stream_id] = "late";   // 電腦那邊那場已經不是進行中（強制停止過、程式重啟過）
  online = true;
  r.rec.lifecycle("online");
  await r.clock.advance(8000);
  await settle();
  const types = srv.recs[old.stream_id].map((x) => x.type);
  assert.equal(types[types.length - 1], 5, "補了一筆「結束」：電腦才知道這支手機沒有要補傳的了");
  assert.equal(types.filter((t) => t === 5).length, 1);
  assert.equal(idb.rows("streams").filter((m) => m.key === old.key).length, 0, "送完從手機刪掉");
});

test("電腦不收的先前錄音（那場刪掉了）：不算「還沒送到」，使用者確認之後可以從手機刪掉", async () => {
  const r = rig({ idb: new FakeIDB(), clock: new FakeClock() });
  await startRec(r);
  r.server.down = true;
  await play(r, 2000);
  r.server.down = false;
  r.server.override = (req) => (req.url === "/api/room/state" ? { status: 409, json: { detail: "這場會議已經刪除" } } : undefined);
  const r2 = await reload(r);
  let st = r2.rec.getState();
  assert.equal(st.state, "idle");
  assert.ok(st.refused_sec >= 1.5, "留在手機上");
  assert.equal(st.unsent_sec, 0, "不會補送，不算還沒送到（不會出現黃字、不攔返回）");
  assert.equal(st.refused_detail, "這場會議已經刪除");
  assert.ok(r.idb.rows("records").length > 0, "沒按就不刪");
  assert.equal(r2.rec.discardRefused(), 1);
  await settle();
  st = r2.rec.getState();
  assert.equal(st.refused_sec, 0);
  assert.equal(r.idb.rows("records").length, 0);
  assert.equal(r.idb.rows("streams").length, 0);
});

test("收音停了的大按鈕按「先暫停」：先寫中斷的原因再暫停（逐字稿寫得出那段為什麼沒錄到），之後按繼續收音照常", async () => {
  const r = rig({ idb: new FakeIDB(), clock: new FakeClock() });
  await startRec(r);
  await play(r, 1000);
  const r2 = await reload(r);
  assert.equal(r2.rec.getState().state, "needs_tap");
  await r2.clock.advance(4000);
  assert.equal(await until(r2, r2.rec.pause()), true);
  assert.equal(r2.rec.getState().state, "paused");
  await r2.clock.advance(1500);
  const recs = r.server.recs.filter((x) => x.type !== 6);
  const intr = recs[recs.length - 2], pause = recs[recs.length - 1];
  assert.equal(intr.type, 7);
  assert.equal(intr.reason, R.REASON.UNLOADED, "重新整理造成的");
  assert.equal(pause.type, 2);
  assert.equal(pause.s, intr.s);
  assert.equal(pause.epoch, intr.epoch);
  assert.ok(intr.epoch > r.server.byType(1).at(-1).epoch, "新的 epoch：不和停掉之前的聲音同一段");
  r2.rec.tapResume();
  await play(r2, 1000);
  await r2.clock.advance(600);
  const res = r.server.byType(3);
  assert.equal(res.length, 1);
  assert.ok(res[0].epoch > pause.epoch);
});
