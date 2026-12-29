// 待送區：IndexedDB（假的）＋記憶體；電腦確認才刪；IndexedDB 壞掉就改放記憶體
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { loadRecorder, FakeIDB, FakeKeyRange, FakeClock, settle } = require("./helpers");

const R = loadRecorder();

function audioRec(seq, s, n) {
  const bytes = R.packRecord({ type: 1, seq: seq, epoch: 0, s: s, pcm: new Int16Array(n || 8000).fill(seq) });
  return { seq: seq, type: 1, epoch: 0, s: s, n: n || 8000, bytes: bytes };
}

async function openBox(idb, clock) {
  const box = new R.Outbox(new R.IDBStore(idb, FakeKeyRange), { clock: clock || new FakeClock() });
  await box.init();
  return box;
}

test("寫進 IndexedDB：重新打開（重新整理）之後紀錄和串流資料都在", async () => {
  const idb = new FakeIDB();
  const box = await openBox(idb);
  assert.equal(box.idbOk, true);
  box.addStream({ key: "k1", stream_id: "SID", meeting_id: 3, state: "recording", nextSeq: 0 });
  for (let i = 0; i < 5; i++) box.add("k1", audioRec(i, i * 8000), { nextSeq: i + 1, lastEnd: (i + 1) * 8000 });
  box.add("k1", { seq: 5, type: 6, epoch: 0, s: 40000, n: 2, bytes: R.packRecord({ type: 6, seq: 5, epoch: 0, s: 40000, text: "{}" }) }, { nextSeq: 6 });
  await box.flushed();
  assert.equal(idb.rows("records").length, 6);
  const meta = idb.rows("streams")[0];
  assert.equal(meta.stream_id, "SID");
  assert.equal(meta.nextSeq, 6, "紀錄和串流的 meta 一起寫");
  assert.equal(box.unsentSamples("k1"), 40000, "只算聲音");

  const box2 = await openBox(idb);
  const recs = box2.pending("k1");
  assert.deepEqual(recs.map((r) => r.seq), [0, 1, 2, 3, 4, 5]);
  assert.deepEqual(Array.from(recs[2].bytes), Array.from(box.pending("k1")[2].bytes));
  assert.equal(box2.meta("k1").meeting_id, 3);
  assert.equal(R.parseRecords(recs[3].bytes)[0].pcm[0], 3);
});

test("電腦確認到 durable_seq 才刪：記憶體和 IndexedDB 一起", async () => {
  const idb = new FakeIDB();
  const box = await openBox(idb);
  box.addStream({ key: "k", stream_id: "S" });
  for (let i = 0; i < 10; i++) box.add("k", audioRec(i, i * 8000));
  assert.equal(box.ack("k", 3), 4);
  assert.equal(box.ack("k", 3), 0, "重複確認不再刪");
  await box.flushed();
  assert.deepEqual(box.pending("k").map((r) => r.seq), [4, 5, 6, 7, 8, 9]);
  assert.deepEqual(idb.rows("records").map((r) => r.seq), [4, 5, 6, 7, 8, 9]);
  box.removeStream("k");
  await box.flushed();
  assert.equal(idb.rows("records").length, 0);
  assert.equal(idb.rows("streams").length, 0);
});

test("寫入時 IndexedDB 斷線（iOS 背景之後）：改放記憶體、資料還在、旗標變 false", async () => {
  const idb = new FakeIDB();
  const box = await openBox(idb);
  let changes = 0;
  box.onchange = () => changes++;
  box.addStream({ key: "k", stream_id: "S" });
  box.add("k", audioRec(0, 0));
  await box.flushed();
  idb.broken = true;
  box.add("k", audioRec(1, 8000));
  box.add("k", audioRec(2, 16000));
  await box.flushed();
  assert.equal(box.idbOk, false);
  assert.match(box.idbError, /Indexed Database server lost/);
  assert.equal(changes, 1);
  assert.equal(box.pending("k").length, 3, "記憶體裡的照樣在，照樣上傳");
  assert.equal(idb.rows("records").length, 1);
  idb.broken = false;
  box.add("k", audioRec(3, 24000));
  await box.flushed();
  assert.equal(idb.rows("records").length, 1, "壞過一次就不再寫（要重新整理才恢復）");
});

test("transaction 失敗或一直沒有回應（10 秒）也一樣改放記憶體", async () => {
  const idb = new FakeIDB();
  const box = await openBox(idb);
  box.addStream({ key: "k", stream_id: "S" });
  idb.failTx = true;
  box.add("k", audioRec(0, 0));
  await box.flushed();
  assert.equal(box.idbOk, false);

  const idb2 = new FakeIDB();
  const clock = new FakeClock();
  const box2 = await openBox(idb2, clock);
  box2.addStream({ key: "k", stream_id: "S" });
  await box2.flushed();
  idb2.hang = true;
  box2.add("k", audioRec(0, 0));
  await settle();
  assert.equal(box2.idbOk, true);
  await clock.advance(10001);
  await box2.flushed();
  assert.equal(box2.idbOk, false);
  assert.match(box2.idbError, /沒有回應/);
});

test("打不開 IndexedDB（或瀏覽器沒有）：一開始就只放記憶體", async () => {
  const idb = new FakeIDB();
  idb.failOpen = true;
  const box = await openBox(idb);
  assert.equal(box.idbOk, false);
  box.addStream({ key: "k", stream_id: "S" });
  box.add("k", audioRec(0, 0));
  assert.equal(box.pending("k").length, 1);
  const none = new R.Outbox(null);
  await none.init();
  assert.equal(none.idbOk, false);
  assert.match(none.idbError, /沒有 IndexedDB/);
});

test("重新整理時分批讀（積壓幾個小時也一次只讀一批）；讀到一半卡住：資料留在手機上、標成「沒讀完」", async () => {
  const idb = new FakeIDB();
  const box = await openBox(idb);
  box.addStream({ key: "k", stream_id: "S", nextSeq: 0 });
  box.addStream({ key: "j", stream_id: "T", nextSeq: 0 });
  for (let i = 0; i < 450; i++) box.add("k", audioRec(i, i * 100, 100), { nextSeq: i + 1 });
  for (let i = 0; i < 30; i++) box.add("j", audioRec(i, i * 100, 100), { nextSeq: i + 1 });
  await box.flushed();
  idb.getAllCounts.length = 0;
  const box2 = await openBox(idb);
  assert.equal(box2.idbOk, true);
  assert.deepEqual(box2.pending("k").map((r) => r.seq), Array.from({ length: 450 }, (_, i) => i));
  assert.deepEqual(box2.pending("j").map((r) => r.seq), Array.from({ length: 30 }, (_, i) => i));
  assert.ok(idb.getAllCounts.filter((c) => c === 200).length >= 3, `一批最多 200 筆：${idb.getAllCounts}`);

  const clock = new FakeClock();
  idb.txHook = (names, mode) => (mode === "readonly" && names.includes("records") ? "hang" : undefined);
  const box3 = new R.Outbox(new R.IDBStore(idb, FakeKeyRange), { clock: clock });
  const p = box3.init();
  await clock.advance(10001);
  await p;
  assert.equal(box3.idbOk, false);
  assert.equal(box3.loadFailed, true, "打開了但沒讀完：和「壞掉」分開提示");
  assert.equal(idb.rows("records").length, 480, "手機上的一筆都沒刪");
});

test("改號：seq、epoch 一起往後挪（標頭也改），IndexedDB 的舊鍵換成新鍵", async () => {
  const idb = new FakeIDB();
  const box = await openBox(idb);
  box.addStream({ key: "k", stream_id: "S", nextSeq: 0 });
  for (let i = 0; i < 6; i++) box.add("k", audioRec(i, i * 8000));
  await box.flushed();
  assert.equal(box.renumber("k", 3, 10, 0, 7, { nextSeq: 16, hold: null }), 3);
  await box.flushed();
  assert.deepEqual(box.pending("k").map((r) => [r.seq, r.epoch]), [[0, 0], [1, 0], [2, 0], [13, 7], [14, 7], [15, 7]]);
  const back = box.pending("k").map((r) => R.parseRecords(r.bytes)[0]);
  assert.deepEqual(back.map((r) => [r.seq, r.epoch]), [[0, 0], [1, 0], [2, 0], [13, 7], [14, 7], [15, 7]]);
  assert.equal(back[3].pcm[0], 3, "內容不變");
  assert.deepEqual(idb.rows("records").map((r) => r.seq), [0, 1, 2, 13, 14, 15]);
  assert.equal(idb.rows("streams")[0].nextSeq, 16);
  const box2 = await openBox(idb);
  assert.equal(R.parseRecords(box2.pending("k")[4].bytes)[0].seq, 14);
});
