// 上傳：一次一個請求、批次上限、逾時、退避、401 重拿通行碼、403/409 停下、429、need_from
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { loadRecorder, FakeClock, makeFetch, HANG, deferred, settle } = require("./helpers");

const R = loadRecorder();

function setup(handler, opts) {
  opts = opts || {};
  const clock = new FakeClock();
  const box = new R.Outbox(null);
  box.addStream({ key: "k", stream_id: "SID" });
  const fetch = makeFetch(handler);
  const tokens = [];
  const events = { responses: [], fatal: [], errors: [], realign: [] };
  const up = new R.Uploader({
    fetch: fetch, clock: clock, outbox: box, AbortController: AbortController,
    token: opts.token || (async (force) => { tokens.push(!!force); return force ? "new" : "old"; }),
    hooks: {
      response: (st, j) => events.responses.push(j),
      fatal: (st, s, d) => events.fatal.push([s, d]),
      error: (st, s, d) => events.errors.push([s, d]),
      realign: (st, j) => events.realign.push(j),
    },
  });
  let seq = 0;
  const add = (n, kind) => {
    for (let i = 0; i < n; i++) {
      const s = seq * 8000;
      const bytes = kind === "status"
        ? R.packRecord({ type: 6, seq: seq, epoch: 0, s: s, text: '{"state":"recording"}' })
        : R.packRecord({ type: 1, seq: seq, epoch: 0, s: s, pcm: new Int16Array(8000) });
      box.add("k", { seq: seq, type: kind === "status" ? 6 : 1, epoch: 0, s: s, n: kind === "status" ? bytes.length - 24 : 8000, bytes: bytes });
      seq++;
    }
    up.kick();
  };
  const seqsOf = (req) => (req.body.length ? R.parseRecords(req.body).map((r) => r.seq) : []);
  return { clock, box, fetch, up, add, tokens, events, seqsOf };
}

// 一般的電腦：全部收下、全部確認
function okServer() {
  let next = 0;
  return (req) => {
    const recs = req.body.length ? R.parseRecords(req.body) : [];
    for (const r of recs) if (r.seq === next) next++;
    return { status: 200, json: { durable_seq: next - 1, next_seq: next, need_from: null, state: "live", cmd: null, s_now: 1234, t0: 1 } };
  };
}

test("標頭、內容；同時只有一個請求，前一個回來才送下一個", async () => {
  const gates = [];
  const base = okServer();
  const t = setup((req) => { const d = deferred(); gates.push(() => d.resolve(base(req))); return d.promise; });
  t.up.add({ key: "k", streamId: "SID", current: true });
  t.add(2);
  await t.clock.advance(10);
  assert.equal(t.fetch.calls.length, 1);
  const req = t.fetch.calls[0];
  assert.equal(req.url, "/api/room/upload");
  assert.equal(req.method, "POST");
  assert.equal(req.headers["X-Token"], "old");
  assert.equal(req.headers["X-Stream"], "SID");
  assert.equal(req.headers["Content-Type"], "application/octet-stream");
  assert.deepEqual(t.seqsOf(req), [0, 1]);
  t.add(3);
  await t.clock.advance(3000);
  assert.equal(t.fetch.calls.length, 1, "前一個還沒回來，不送第二個");
  gates.shift()();
  await t.clock.advance(10);
  assert.equal(t.box.pending("k").length, 3, "確認過的刪掉");
  assert.equal(t.fetch.calls.length, 2);
  assert.deepEqual(t.seqsOf(t.fetch.calls[1]), [2, 3, 4]);
  gates.shift()();
  await t.clock.advance(10);
  assert.equal(t.box.pending("k").length, 0);
});

test("平常 0.5 秒以上才送下一個；積壓時一次最多 60 筆、不超過 1 MB，馬上接著送", async () => {
  const t = setup(okServer());
  t.up.add({ key: "k", streamId: "SID", current: false });
  t.add(1);
  await t.clock.advance(1);
  assert.equal(t.fetch.calls.length, 1);
  t.add(1);
  await t.clock.advance(100);
  assert.equal(t.fetch.calls.length, 1, "上一個開始後不到 0.5 秒");
  await t.clock.advance(400);
  assert.equal(t.fetch.calls.length, 2);
  t.fetch.calls.length = 0;
  t.add(130);
  await t.clock.advance(50);
  const sizes = t.fetch.calls.map((c) => t.seqsOf(c).length);
  assert.deepEqual(sizes, [60, 60, 10]);
  for (const c of t.fetch.calls) assert.ok(c.body.length <= 1000000, `一次 ${c.body.length} 位元組`);
  assert.deepEqual(t.seqsOf(t.fetch.calls[1]).slice(0, 2), [62, 63]);
  t.fetch.calls.length = 0;
  t.add(150, "status");
  await t.clock.advance(50);
  assert.deepEqual(t.fetch.calls.map((c) => t.seqsOf(c).length), [60, 60, 30]);
});

test("網路斷了：1、2、4、8 秒後再試，之後每 8 秒，不放棄；恢復後從頭送", async () => {
  let down = true;
  const base = okServer();
  const starts = [];
  const t = setup((req) => { starts.push(t.clock.now()); return down ? new TypeError("Load failed") : base(req); });
  t.up.add({ key: "k", streamId: "SID", current: false });
  t.add(3);
  await t.clock.advance(60000);
  const gaps = starts.slice(1).map((v, i) => v - starts[i]);
  assert.deepEqual(gaps.slice(0, 6), [1000, 2000, 4000, 8000, 8000, 8000]);
  assert.ok(starts.length >= 9, `一分鐘試了 ${starts.length} 次`);
  assert.equal(t.box.pending("k").length, 3, "失敗時一筆都不刪");
  for (const c of t.fetch.calls) assert.deepEqual(t.seqsOf(c), [0, 1, 2], "每次都重送同一批");
  t.add(1);
  const n = t.fetch.calls.length;
  await t.clock.advance(100);
  assert.equal(t.fetch.calls.length, n, "退避中有新紀錄也不提早送");
  down = false;
  await t.clock.advance(8000);
  assert.equal(t.box.pending("k").length, 0);
  assert.ok(t.events.errors.length >= 6);
});

test("15 秒沒回應就中止，1 秒後重送", async () => {
  let hang = true;
  const base = okServer();
  const t = setup((req) => (hang ? HANG : base(req)));
  t.up.add({ key: "k", streamId: "SID", current: false });
  t.add(1);
  await t.clock.advance(14900);
  assert.equal(t.fetch.calls.length, 1);
  assert.equal(t.fetch.calls[0].signal.aborted, false);
  await t.clock.advance(200);
  assert.equal(t.fetch.calls[0].signal.aborted, true);
  assert.equal(t.events.errors[0][1], "逾時");
  hang = false;
  await t.clock.advance(1000);
  assert.equal(t.fetch.calls.length, 2);
  assert.equal(t.box.pending("k").length, 0);
});

test("401：重拿一次通行碼馬上重送", async () => {
  const base = okServer();
  const t = setup((req) => (req.headers["X-Token"] === "new" ? base(req) : { status: 401, json: { detail: "通行碼不對" } }));
  t.up.add({ key: "k", streamId: "SID", current: false });
  t.add(2);
  await t.clock.advance(10);
  assert.deepEqual(t.tokens, [false, true]);
  assert.equal(t.fetch.calls.length, 2);
  assert.equal(t.box.pending("k").length, 0);
  assert.equal(t.events.errors.length, 0);
});

test("403、409：停止這個串流並交出電腦的說明；之後不再送", async () => {
  for (const code of [403, 409]) {
    const t = setup(() => ({ status: code, json: { detail: "已改由別台收音" } }));
    t.up.add({ key: "k", streamId: "SID", current: true, heartbeat: true });
    t.add(2);
    await t.clock.advance(30000);
    assert.equal(t.fetch.calls.length, 1);
    assert.deepEqual(t.events.fatal, [[code, "已改由別台收音"]]);
    assert.equal(t.box.pending("k").length, 2, "資料留在手機上");
  }
});

test("回應的 durable_seq 刪掉確認過的、need_from 從那裡重送、cmd 和 s_now 交給 recorder", async () => {
  let n = 0;
  const t = setup((req) => {
    n++;
    if (n === 1) return { status: 200, json: { durable_seq: 1, next_seq: 4, need_from: 2, state: "live", cmd: { id: 5, kind: "pause" }, s_now: 999 } };
    return { status: 200, json: { durable_seq: 5, next_seq: 6, need_from: null, state: "live", cmd: null, s_now: 1999 } };
  });
  t.up.add({ key: "k", streamId: "SID", current: false });
  t.add(6);
  await t.clock.advance(10);
  assert.deepEqual(t.seqsOf(t.fetch.calls[0]), [0, 1, 2, 3, 4, 5]);
  assert.deepEqual(t.seqsOf(t.fetch.calls[1]), [2, 3, 4, 5], "need_from=2：從 2 重送（0、1 已確認刪掉）");
  assert.deepEqual(t.events.responses[0].cmd, { id: 5, kind: "pause" });
  assert.equal(t.events.responses[1].s_now, 1999);
  assert.equal(t.box.pending("k").length, 0);
});

test("next_seq 比送出的少：從 next_seq 補送（電腦只收了一部分）", async () => {
  let n = 0;
  const t = setup((req) => {
    n++;
    if (n === 1) return { status: 200, json: { durable_seq: -1, next_seq: 2, need_from: null, state: "live", s_now: 1 } };
    return { status: 200, json: { durable_seq: 4, next_seq: 5, need_from: null, state: "live", s_now: 1 } };
  });
  t.up.add({ key: "k", streamId: "SID" });
  t.add(5);
  await t.clock.advance(10);
  assert.deepEqual(t.seqsOf(t.fetch.calls[1]), [2, 3, 4]);
});

test("429：交出 s_now 讓 recorder 重新對齊，退避後重送", async () => {
  let n = 0;
  const base = okServer();
  const t = setup((req) => (++n === 1 ? { status: 429, json: { detail: "聲音超前太多", s_now: 4242 } } : base(req)));
  t.up.add({ key: "k", streamId: "SID" });
  t.add(1);
  await t.clock.advance(10);
  assert.equal(t.events.realign[0].s_now, 4242);
  assert.equal(t.fetch.calls.length, 1);
  await t.clock.advance(1000);
  assert.equal(t.fetch.calls.length, 2);
  assert.equal(t.box.pending("k").length, 0);
});

test("413：一次送的筆數減半", async () => {
  const base = okServer();
  const t = setup((req) => (R.parseRecords(req.body).length > 10 ? { status: 413, json: { detail: "太大" } } : base(req)));
  t.up.add({ key: "k", streamId: "SID" });
  t.add(40);
  await t.clock.advance(100);
  const sizes = t.fetch.calls.map((c) => t.seqsOf(c).length);
  assert.deepEqual(sizes.slice(0, 4), [40, 20, 10, 10]);
  assert.equal(t.box.pending("k").length, 0);
});

test("沒東西送時每秒一個空的請求（心跳）；電腦不收空請求（400）就不再送", async () => {
  const t = setup(okServer());
  t.up.add({ key: "k", streamId: "SID", current: true, heartbeat: true });
  await t.clock.advance(3500);
  const empties = t.fetch.calls.filter((c) => c.body.length === 0);
  assert.ok(empties.length >= 3 && empties.length <= 4, `心跳 ${empties.length} 次`);
  assert.equal(t.up.link(t.clock.now()), "ok");
  const t2 = setup((req) => (req.body.length ? okServer()(req) : { status: 400, json: { detail: "沒有紀錄" } }));
  t2.up.add({ key: "k", streamId: "SID", current: true, heartbeat: true });
  await t2.clock.advance(5000);
  assert.equal(t2.fetch.calls.length, 1);
  assert.equal(t2.events.errors.length, 0);
});

test("連線狀態：3 秒沒有成功的回應算慢、10 秒算斷", async () => {
  let down = false;
  const base = okServer();
  const t = setup((req) => (down ? new TypeError("offline") : base(req)));
  t.up.add({ key: "k", streamId: "SID", current: true, heartbeat: true });
  await t.clock.advance(1500);
  assert.equal(t.up.link(t.clock.now()), "ok");
  down = true;
  await t.clock.advance(3000);
  assert.equal(t.up.link(t.clock.now()), "slow");
  await t.clock.advance(8000);
  assert.equal(t.up.link(t.clock.now()), "down");
  down = false;
  await t.clock.advance(9000);
  assert.equal(t.up.link(t.clock.now()), "ok");
  await settle();
});

test("拿通行碼卡住（401 之後重拿，UI 的 fetch 沒有回應）：15 秒後當作失敗照退避再試，上傳不會停在那裡", async () => {
  const base = okServer();
  let forced = 0;
  const t = setup((req) => (req.headers["X-Token"] === "new" ? base(req) : { status: 401, json: { detail: "通行碼不對" } }), {
    token: (force) => {
      if (!force) return Promise.resolve("old");
      return ++forced === 1 ? new Promise(() => {}) : Promise.resolve("new");   // 第一次重拿卡在半開的連線上
    },
  });
  t.up.add({ key: "k", streamId: "SID", current: true, heartbeat: true });
  t.add(3);
  await t.clock.advance(14000);
  assert.equal(t.box.pending("k").length, 3);
  await t.clock.advance(30000);
  assert.equal(t.box.pending("k").length, 0, "逾時之後照樣再試、送完");
  assert.equal(t.up.inflight, null);
  assert.ok(t.events.errors.some((e) => /通行碼/.test(e[1])));
});

test("上行慢（45 KB/s，比即時需要的 32 KB/s 快一點）：一批 60 筆每次都逾時的話會減半、照速度調整，積壓會送完", async () => {
  const base = okServer();
  let t = null;
  let aborted = 0;
  // 傳完一個請求要 50 毫秒加上 位元組數 / 45 毫秒；逾時中止的請求電腦沒收到
  t = setup((req) => new Promise((resolve) => {
    t.clock.setTimeout(() => {
      if (req.signal && req.signal.aborted) { aborted++; return; }
      resolve(base(req));
    }, 50 + req.body.length / 45);
  }));
  t.up.add({ key: "k", streamId: "SID", current: true, heartbeat: true });
  t.add(80);                                  // 斷線 40 秒留下的積壓
  for (let i = 0; i < 1200; i++) {            // 之後 10 分鐘，每 0.5 秒錄一筆
    await t.clock.advance(500);
    t.add(1);
  }
  await t.clock.advance(3000);
  assert.ok(t.box.pending("k").length <= 3, `還有 ${t.box.pending("k").length} 筆沒送完（中止了 ${aborted} 次）`);
  assert.ok(aborted <= 3, `中止了 ${aborted} 次`);
});

test("確認比回應晚：送完之後還有沒確認的，沒有心跳也每秒問一次，直到確認；全部確認了就不再問", async () => {
  let next = 0, durable = -1;
  const t = setup((req) => {
    const recs = req.body.length ? R.parseRecords(req.body) : [];
    const was = durable;
    durable = next - 1;                     // 上一次收到的這次才確認（寫硬碟比回應晚）
    for (const r of recs) if (r.seq === next) next++;
    return { status: 200, json: { durable_seq: was, next_seq: next, need_from: null, state: "live", cmd: null, s_now: 1 } };
  });
  t.up.add({ key: "k", streamId: "SID", current: false, heartbeat: false });
  t.add(2);
  await t.clock.advance(3000);
  assert.equal(t.box.pending("k").length, 0, "空的請求拿到確認");
  const n = t.fetch.calls.length;
  await t.clock.advance(5000);
  assert.equal(t.fetch.calls.length, n, "沒有要確認的就不再問");
});
