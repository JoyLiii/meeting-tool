// 手機收音的迴歸測試（手機那一邊）：
// - 電腦的程式重新啟動過（補傳回 state=late、why=restarted）：手機不自己結束，照錄、照送，畫面說清楚
// - 手機暫存（IndexedDB）寫入失敗一次就一直只放記憶體：之後定時再試，恢復了就整份重寫回去；儲存空間不夠時講清楚
// - 開始會議時請瀏覽器不要自動清掉存的錄音（navigator.storage.persist）
// - 電腦要的那一筆手機已經沒有了（只在記憶體、重新整理時不見）：補上缺號，不會一直照原速重送同一批
// - 電腦一直要同一筆：退避，不浪費行動數據
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { rig, play, startRec, until, settle } = require("./helpers.js");

const AUDIO = 1, STATUS = 6, INTERRUPT = 7;
const samples = (recs) => recs.filter((x) => x.type === AUDIO).reduce((n, x) => n + x.n, 0);

// 上傳的回應多帶幾個欄位（像真的電腦在補傳時回的 why）
function withReply(r, extra) {
  const base = r.server.handle.bind(r.server);
  r.server.handle = (req) => {
    const res = base(req);
    if (req.url === "/api/room/upload" && res && res.status === 200 && res.json && extra()) Object.assign(res.json, extra());
    return res;
  };
}

test("電腦的程式重新啟動過（late、why=restarted）：手機不自己結束，照錄、照送進那一場，畫面說清楚；按結束才結束", async () => {
  const r = rig();
  const { R } = r;
  await startRec(r);
  await play(r, 2000);
  let restarted = false;
  withReply(r, () => (restarted ? { why: "restarted" } : null));
  r.server.state = "late";
  restarted = true;
  await play(r, 10000);   // 課還在上：這 10 秒照樣要錄到、送到
  const st = r.rec.getState();
  assert.equal(st.state, "recording", "不能自己結束收音");
  assert.equal(st.pc_restarted, true);
  assert.equal(st.message, "");
  assert.equal(r.cap.last.stopped, false, "麥克風照開");
  assert.equal(r.server.byType(5).length, 0, "沒有自己送「結束」");
  assert.match(R.MSG.PC_RESTARTED, /重新啟動過/);
  assert.match(R.MSG.PC_RESTARTED, /按「結束」，再開始新的一場/);
  // 拿手機的人自己按結束：照一般的結束（送完才算），訊息是一般的「已結束」
  assert.equal(await until(r, r.rec.end()), true);
  await r.clock.advance(3000);
  const done = r.rec.getState();
  assert.equal(done.state, "ended");
  assert.equal(done.message, R.MSG.ENDED);
  assert.equal(done.pc_restarted, false);
  assert.equal(samples(r.server.recs), 12 * 16000, "電腦重新啟動之後錄的也一個樣本都沒少");
});

test("電腦按了停止（late、沒有 why）：照舊結束收音、送完剩下的，訊息是電腦已經結束", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  r.server.state = "late";
  await play(r, 600);
  await r.clock.advance(2000);
  const st = r.rec.getState();
  assert.equal(st.state, "ended");
  assert.equal(st.message, r.R.MSG.REMOTE_ENDED);
  assert.equal(st.pc_restarted, false);
  assert.equal(r.cap.last.stopped, true);
});

async function reloadOn(r) {
  r.rec.destroy();
  await settle();
  const r2 = rig({ idb: r.idb, server: r.server, clock: r.clock });
  await until(r2, r2.rec.init());
  return r2;
}

test("手機暫存寫入失敗一次、之後又能寫：定時再試，恢復後整份重寫，重新整理也不會少", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 2000);
  let fail = true;
  r.idb.txHook = (names, mode) => (fail && mode === "readwrite" && names.indexOf("records") >= 0 ? "fail" : undefined);
  await play(r, 1000);
  assert.equal(r.rec.getState().idb_ok, false);
  assert.match(r.rec.getState().idb_warning, /^手機暫存失效/);
  fail = false;
  r.server.down = true;   // 接下來 2 分鐘離線
  await play(r, 120000);
  const st = r.rec.getState();
  assert.equal(st.idb_ok, true, "恢復了");
  assert.equal(st.idb_warning, "");
  const inMem = r.rec.outbox.pending(r.rec.key).map((x) => x.seq);
  assert.ok(inMem.length > 200);
  const r2 = await reloadOn(r);   // 頁面重新整理（或 Safari 把分頁關掉）
  const back = r2.rec.outbox.pending(r.rec.key).map((x) => x.seq);
  assert.deepEqual(back.slice(0, inMem.length), inMem, "記憶體裡的每一筆都在手機暫存裡");
});

test("手機的儲存空間不夠：講清楚是空間不夠；清出空間之後自動恢復", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  let full = true;
  r.idb.txHook = (names, mode) => (full && mode === "readwrite" ? "quota" : undefined);
  r.server.down = true;
  await play(r, 3000);
  let st = r.rec.getState();
  assert.equal(st.idb_ok, false);
  assert.match(st.idb_warning, /^手機的儲存空間不夠/);
  assert.match(st.idb_warning, /還沒送出的 \d+ 秒，重新整理就會不見/);
  await play(r, 40000);   // 還是滿的：再試也一樣失敗，照樣講空間不夠
  st = r.rec.getState();
  assert.equal(st.idb_ok, false);
  assert.match(st.idb_warning, /^手機的儲存空間不夠/);
  full = false;           // 使用者清出空間
  await play(r, 31000);
  st = r.rec.getState();
  assert.equal(st.idb_ok, true);
  assert.equal(st.idb_warning, "");
  const inMem = r.rec.outbox.pending(r.rec.key).map((x) => x.seq);
  const r2 = await reloadOn(r);
  assert.deepEqual(r2.rec.outbox.pending(r.rec.key).map((x) => x.seq).slice(0, inMem.length), inMem);
});

test("一開始就沒有 IndexedDB（或先前存的沒讀完）：不會一直重寫", async () => {
  const r = rig({ noStore: true });
  await startRec(r);
  await play(r, 40000);
  assert.equal(r.rec.getState().idb_ok, false);
  assert.equal(r.rec.outbox.retrying, null);
});

test("開始會議時請瀏覽器不要自動清掉存的錄音（navigator.storage.persist），結果記在狀態裡；不支援也照常錄", async () => {
  const r = rig();
  let calls = 0;
  r.env.storage = { persist() { calls++; return Promise.resolve(false); } };
  await startRec(r);
  assert.equal(calls, 1);
  assert.equal(r.rec.getState().persisted, false);
  const r2 = rig();
  await startRec(r2);
  assert.equal(r2.rec.getState().persisted, null);
  assert.equal(r2.rec.getState().state, "recording");
});

test("電腦要的那一筆手機已經沒有了：補上缺號（最後一筆寫網頁重新整理或關閉），之後錄的都送得到，不會一直重送", async () => {
  const r = rig();
  r.server.autoDurable = false;   // 電腦還沒確認寫進硬碟：手機全部留著
  await startRec(r);
  await play(r, 5000);
  const pend = r.rec.outbox.pending(r.rec.key);
  assert.ok(pend.length > 8);
  // 電腦當掉，收到了、還沒確認的不見了（從 3 開始要）；手機上 3 到 5 只在記憶體、重新整理時也不見了
  Object.assign(r.server, { next: 3, durable: 2, autoDurable: true });
  r.server.recs = r.server.recs.filter((x) => x.seq < 3);
  const lost = pend.filter((x) => x.seq >= 3 && x.seq <= 5);
  for (const x of lost) pend.splice(pend.indexOf(x), 1);
  const firstAfter = pend.find((x) => x.seq > 5);
  let n = 0;
  r.server.override = (req) => {
    if (req.url !== "/api/room/upload") return undefined;
    n++;
    return n > 200 ? new TypeError("Load failed") : undefined;   // 沒修好時不會一直跑下去
  };
  await play(r, 3000);
  assert.ok(n < 40, `上傳了 ${n} 次`);
  const got = r.server.recs;
  assert.deepEqual(got.map((x) => x.seq), got.map((_, i) => i), "電腦收到的序號連續");
  assert.deepEqual(got.slice(3, 6).map((x) => x.type), [STATUS, STATUS, INTERRUPT]);
  const intr = got[5];
  assert.equal(intr.reason, 3, "網頁重新整理或關閉");
  assert.equal(intr.epoch, firstAfter.epoch);
  assert.equal(intr.s, firstAfter.s);
  assert.equal(got[3].text, "{}");
  await r.clock.advance(1500);
  assert.ok(r.server.next > firstAfter.seq + 5 && r.server.next === r.rec.seq, "之後錄的都送到了");
  assert.equal(r.rec.outbox.pending(r.rec.key).length, 0, "電腦都確認了");
  assert.equal(r.rec.getState().state, "recording");
});

test("電腦一直要同一筆（送了也沒有往前）：照失敗退避，不照原速一直重送", async () => {
  const r = rig();
  await startRec(r);
  await play(r, 1000);
  let n = 0;
  r.server.override = (req) => {
    if (req.url !== "/api/room/upload") return undefined;
    n++;
    if (n > 40) return undefined;   // 沒修好時（照原速一直重送）不讓測試卡住：之後照常回應，下面的次數照樣不對
    return { status: 200, json: { durable_seq: -1, next_seq: 0, need_from: 0, state: "live", cmd: null, s_now: r.server.sNow(), t0: 1000.5 } };
  };
  await play(r, 20000);
  assert.ok(n <= 12, `20 秒上傳了 ${n} 次`);
  assert.equal(r.rec.getState().state, "recording");
});
