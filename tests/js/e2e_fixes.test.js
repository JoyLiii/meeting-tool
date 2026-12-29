// 手機和電腦對不上時的迴歸測試（端到端的版本在 tests/test_room_e2e.py）：每個修正一個小測試（假電腦、假時鐘）。
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { loadRecorder, FakeIDB, FakeClock, rig, until, play, startRec, settle } = require("./helpers");

const R = loadRecorder();

test("開始會議：電腦還在載入辨識模型（409 加 starting）是暫時的，每 1 秒再問一次，開好就接上同一場", async () => {
  const r = rig();
  let busy = 3;
  const at = [];
  r.server.override = (req) => {
    if (req.url !== "/api/live/start") return undefined;
    at.push(r.clock.now());
    if (busy-- > 0) return { status: 409, json: { detail: "正在開始另一場會議，請稍候", starting: true } };
    return undefined;
  };
  const res = await startRec(r);
  assert.equal(res.meeting_id, 42);
  assert.equal(at.length, 4);
  for (let i = 1; i < at.length; i++) assert.ok(at[i] - at[i - 1] <= 1100, `第 ${i} 次隔了 ${at[i] - at[i - 1]} 毫秒`);
  assert.equal(r.rec.getState().state, "recording");
  assert.equal(r.rec.getState().error, "");
  // 沒有 starting 的 409（例如別台正在錄）照舊直接失敗
  const r2 = rig();
  r2.server.override = (req) => (req.url === "/api/live/start" ? { status: 409, json: { detail: "會議進行中" } } : undefined);
  await assert.rejects(until(r2, r2.rec.startMeeting({})), /會議進行中/);
  assert.equal(r2.rec.getState().state, "idle");
});

test("開始會議的回應掉了、重送才接上：第一筆聲音之前先寫「網路中斷」，逐字稿那一行不會寫原因不明", async () => {
  const r = rig();
  let first = true;
  r.server.override = (req) => {
    if (req.url === "/api/live/start" && first) {
      first = false;
      r.server.handle(req);   // 電腦收到了、開始了，回應掉了
      return new TypeError("Load failed");
    }
    return undefined;
  };
  await startRec(r);
  const sNow = r.server.startReplies[1].s_now;
  assert.ok(sNow > 0);
  await play(r, 1000);
  await r.clock.advance(600);
  const first0 = r.server.recs.find((x) => x.type === 7 || x.type === 1);
  assert.equal(first0.type, 7);
  assert.equal(first0.reason, 5);
  assert.equal(first0.epoch, 0);
  const a = r.server.byType(1)[0];
  assert.equal(a.s, first0.s, "中斷紀錄的位置就是第一筆聲音的位置");
  // 第一次就拿到回應（s_now 是 0）：不寫
  const r2 = rig();
  await startRec(r2);
  await play(r2, 1000);
  await r2.clock.advance(600);
  assert.equal(r2.server.byType(7).length, 0);
});

test("暫停中電腦關掉了那場（程式重啟過）：重新整理後補送一筆「結束」，電腦才知道這支手機沒有要補傳的", async () => {
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r);
  await play(r, 1000);
  assert.equal(await until(r, r.rec.pause()), true);
  await r.clock.advance(3000);
  await settle();
  const last = r.server.next - 1;
  assert.equal(r.server.durable, last, "暫停前的都確認了");
  r.rec.destroy();
  lockShared.holder = null;
  r.server.current = false;
  r.server.state = "ended";
  const r2 = rig({ idb, clock, server: r.server, lockShared });
  await until(r2, r2.rec.init());
  assert.equal(r2.rec.getState().state, "idle");
  await r2.clock.advance(2000);
  await settle();
  const end = r.server.byType(5);
  assert.equal(end.length, 1);
  assert.equal(end[0].seq, last + 1);
  assert.equal(idb.rows("records").length, 0);
  assert.equal(idb.rows("streams").length, 0);
  assert.equal(lockShared.holder, null);
  assert.equal(r2.rec.getState().error, "");
});

test("補的「結束」電腦早就有了（手機記的狀態是舊的）：409 的 next_seq 就是這筆，當作送到，不顯示錯誤", async () => {
  const idb = new FakeIDB();
  const clock = new FakeClock();
  const lockShared = { holder: null };
  const r = rig({ idb, clock, lockShared });
  await startRec(r);
  await play(r, 1000);
  await r.clock.advance(1000);
  await settle();
  r.rec.destroy();
  lockShared.holder = null;
  // 電腦那邊這場已經收到「結束」：之後的紀錄 409
  r.server.current = false;
  r.server.state = "ended";
  const endSeq = r.server.next;
  r.server.next = endSeq + 1;
  r.server.durable = endSeq;
  const refused = [];
  let durable = endSeq - 1;   // 第一次：電腦的「結束」還沒確認寫進硬碟
  r.server.override = (req) => {
    if (req.url !== "/api/room/upload") return undefined;
    const recs = req.body && req.body.length ? R.parseRecords(req.body) : [];
    refused.push(recs.map((x) => x.seq));
    const j = { detail: "這場會議已經結束", durable_seq: durable, next_seq: endSeq + 1, need_from: null, state: "late" };
    durable = endSeq;
    return { status: 409, json: j };
  };
  const r2 = rig({ idb, clock, server: r.server, lockShared });
  await until(r2, r2.rec.init());
  await r2.clock.advance(500);
  await settle();
  assert.deepEqual(refused, [[endSeq + 1]]);
  assert.equal(idb.rows("streams").length, 1, "電腦前面的還沒確認：先留著，等一下再送");
  await r2.clock.advance(3000);
  await settle();
  assert.deepEqual(refused, [[endSeq + 1], [endSeq + 1]]);
  assert.equal(idb.rows("streams").length, 0);
  assert.equal(r2.rec.getState().error, "");
});
