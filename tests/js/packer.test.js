// 打包紀錄（協定的 24 位元組標頭）、UTF-8 截斷、stream_id
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("fs");
const path = require("path");
const { loadRecorder, ROOT } = require("./helpers");

const R = loadRecorder();
const hex = (b) => Buffer.from(b.buffer, b.byteOffset, b.byteLength).toString("hex");

test("手算的位元組：聲音、暫停、中斷原因、★、狀態、結束", () => {
  const audio = R.packRecord({ type: 1, seq: 1, epoch: 2, s: 0x01020304, pcm: new Int16Array([1, -1, 0x1234]) });
  assert.equal(hex(audio), "4d54" + "01" + "01" + "01000000" + "02000000" + "04030201" + "0300" + "00" + "00" + "00000000" + "0100ffff3412");
  const pause = R.packRecord({ type: 2, seq: 5, epoch: 0, s: 16000, reason: 3 });   // 暫停不帶原因
  assert.equal(hex(pause), "4d540102" + "05000000" + "00000000" + "803e0000" + "0000" + "00" + "00" + "00000000");
  const intr = R.packRecord({ type: 7, seq: 0xFFFFFFFF, epoch: 3, s: 0, reason: 4 });
  assert.equal(hex(intr), "4d540107" + "ffffffff" + "03000000" + "00000000" + "0000" + "00" + "04" + "00000000");
  const resume = R.packRecord({ type: 3, seq: 6, epoch: 1, s: 20000 });
  assert.equal(hex(resume), "4d540103" + "06000000" + "01000000" + "204e0000" + "0000" + "00" + "00" + "00000000");
  const mark = R.packRecord({ type: 4, seq: 9, epoch: 1, s: 100, text: "重點" });
  assert.equal(hex(mark), "4d540104" + "09000000" + "01000000" + "64000000" + "0600" + "0000" + "00000000" + "e9878de9bb9e");
  const status = R.packRecord({ type: 6, seq: 10, epoch: 1, s: 0, text: '{"a":1}' });
  assert.equal(hex(status), "4d540106" + "0a000000" + "01000000" + "00000000" + "0700" + "0000" + "00000000" + Buffer.from('{"a":1}').toString("hex"));
  const end = R.packRecord({ type: 5, seq: 11, epoch: 1, s: 0xFFFFFFFF });
  assert.equal(hex(end), "4d540105" + "0b000000" + "01000000" + "ffffffff" + "0000" + "0000" + "00000000");
  assert.equal(audio.length, 24 + 6);
  assert.equal(R.HEADER_BYTES, 24);
});

test("一筆最多 8000 個樣本；超出範圍的欄位不打包", () => {
  const full = R.packRecord({ type: 1, seq: 0, epoch: 0, s: 0, pcm: new Int16Array(8000).fill(-32768) });
  assert.equal(full.length, 24 + 16000);
  const bad = [
    { type: 0, seq: 0, epoch: 0, s: 0 },
    { type: 8, seq: 0, epoch: 0, s: 0 },
    { type: 2, seq: -1, epoch: 0, s: 0 },
    { type: 2, seq: 0, epoch: 0, s: 2 ** 32 },
    { type: 2, seq: 0.5, epoch: 0, s: 0 },
    { type: 1, seq: 0, epoch: 0, s: 0, pcm: new Int16Array(0) },
    { type: 1, seq: 0, epoch: 0, s: 0, pcm: new Int16Array(8001) },
    { type: 4, seq: 0, epoch: 0, s: 0, payload: new Uint8Array(801) },
    { type: 6, seq: 0, epoch: 0, s: 0, payload: new Uint8Array(4001) },
    { type: 7, seq: 0, epoch: 0, s: 0, reason: 7 },
  ];
  for (const r of bad) assert.throws(() => R.packRecord(r), RangeError, JSON.stringify(r));
  assert.equal(R.packRecord({ type: 4, seq: 0, epoch: 0, s: 0, payload: new Uint8Array(800) }).length, 824);
  assert.equal(R.packRecord({ type: 6, seq: 0, epoch: 0, s: 0, payload: new Uint8Array(4000) }).length, 4024);
});

test("解析回來和打包的一樣（多筆串在一起）", () => {
  const recs = [
    R.packRecord({ type: 1, seq: 7, epoch: 1, s: 123456, pcm: Int16Array.from({ length: 8000 }, (_, i) => (i * 37) % 65536 - 32768) }),
    R.packRecord({ type: 4, seq: 8, epoch: 1, s: 131456, text: "★ 這裡要記" }),
    R.packRecord({ type: 7, seq: 9, epoch: 2, s: 200000, reason: 2 }),
  ];
  const out = R.parseRecords(R.concatBytes(recs));
  assert.equal(out.length, 3);
  assert.equal(out[0].pcm.length, 8000);
  assert.equal(out[0].pcm[1], (37 % 65536) - 32768);
  assert.equal(out[0].s, 123456);
  assert.equal(out[1].text, "★ 這裡要記");
  assert.equal(out[2].reason, 2);
  assert.deepEqual(out.map((r) => r.seq), [7, 8, 9]);
  assert.throws(() => R.parseRecords(new Uint8Array(10)), RangeError);
});

test("★ 的內容截到 800 位元組，不切在字的中間", () => {
  const dec = new TextDecoder("utf-8", { fatal: true });
  const cases = ["a" + "測".repeat(400), "ab" + "測".repeat(400), "x".repeat(799) + "😀😀", "測".repeat(266) + "ab😀"];
  for (const s of cases) {
    const b = R.truncUtf8(R.utf8(s), 800);
    assert.ok(b.length <= 800 && b.length >= 796, `長度 ${b.length}`);
    const back = dec.decode(b);   // fatal：不是合法的 UTF-8 會丟錯
    assert.ok(s.startsWith(back));
  }
  const short = R.utf8("短");
  assert.equal(R.truncUtf8(short, 800), short);
});

test("stream_id：16 個亂數位元組的 base64url（22 字、沒有 = + /）", () => {
  assert.equal(R.base64url(new Uint8Array([0xfb, 0xff])), "-_8");
  assert.equal(R.base64url(new Uint8Array([])), "");
  assert.equal(R.base64url(new Uint8Array([0x4d, 0x54, 0x01])), "TVQB");
  const bytes = new Uint8Array(16).map((_, i) => i * 17 + 3);
  const id = R.base64url(bytes);
  assert.equal(id.length, 22);
  assert.match(id, /^[A-Za-z0-9_-]{22}$/);
  assert.equal(Buffer.from(id, "base64url").toString("hex"), Buffer.from(bytes).toString("hex"));
  const k = R.streamKey(id);
  assert.match(k, /^[0-9a-f]{16}$/);
  assert.equal(k, R.streamKey(id));
  assert.notEqual(k, R.streamKey(id + "x"));
});

test("還沒送出的秒數：超過 60 秒黃字、超過 300 秒紅字", () => {
  assert.equal(R.UNSENT_YELLOW_SEC, 60);
  assert.equal(R.UNSENT_RED_SEC, 300);
  assert.equal(R.unsentLevel(0), "ok");
  assert.equal(R.unsentLevel(60), "ok");
  assert.equal(R.unsentLevel(60.5), "yellow");
  assert.equal(R.unsentLevel(300), "yellow");
  assert.equal(R.unsentLevel(301), "red");
});

// 伺服器那邊（Python）產生的測試向量：tests/data/room_vectors.json = [{fields, payload_b64, hex}, ...]
const VEC = process.env.MT_ROOM_VECTORS || path.join(ROOT, "tests", "data", "room_vectors.json");
const TYPE_NAMES = { audio: 1, pause: 2, resume: 3, mark: 4, end: 5, status: 6, phone_status: 6, interrupt: 7, interruption: 7, reason: 7 };

function fieldsOf(f, payload) {
  const type = typeof f.type === "string" ? TYPE_NAMES[f.type.toLowerCase()] : f.type;
  const n = f.n != null ? f.n : type === 1 ? payload.length / 2 : type === 4 || type === 6 ? payload.length : 0;
  return {
    magic: f.magic == null ? "MT" : f.magic, ver: f.ver == null ? (f.version == null ? 1 : f.version) : f.ver, type: type,
    seq: f.seq, epoch: f.epoch, s: f.s, n: n, codec: f.codec || 0, reason: f.reason || 0, reserved: f.reserved || 0,
  };
}

test("和伺服器產生的測試向量逐位元組相同", { skip: fs.existsSync(VEC) ? false : "tests/data/room_vectors.json 還沒有（伺服器那邊產生之後就會比對）" }, () => {
  const data = JSON.parse(fs.readFileSync(VEC, "utf8"));
  const vecs = Array.isArray(data) ? data : data.vectors || data.records || [];
  assert.ok(vecs.length > 0, "測試向量是空的");
  let checkedValid = 0;
  for (const v of vecs) {
    const payload = new Uint8Array(Buffer.from(v.payload_b64 || "", "base64"));
    const f = fieldsOf(v.fields || {}, payload);
    const want = String(v.hex).toLowerCase().replace(/\s+/g, "");
    assert.equal(hex(R.packRaw(f, payload)), want, JSON.stringify(v.fields));
    // 合法的紀錄：檢查過的打包也要一樣
    const valid = f.magic === "MT" && f.ver === 1 && f.codec === 0 && f.reserved === 0 && f.type >= 1 && f.type <= 7 &&
      (v.valid === undefined || v.valid === true);
    if (!valid) continue;
    let rec;
    try {
      const r = { type: f.type, seq: f.seq, epoch: f.epoch, s: f.s, reason: f.reason };
      if (f.type === 1) {
        const dv = new DataView(payload.buffer, payload.byteOffset, payload.byteLength);
        r.pcm = Int16Array.from({ length: payload.length / 2 }, (_, i) => dv.getInt16(i * 2, true));
      } else if (f.type === 4 || f.type === 6) r.payload = payload;
      rec = R.packRecord(r);
    } catch (e) {
      continue;   // 故意不合法的向量（例如太長）：packRecord 本來就不打包
    }
    if (f.n !== (f.type === 1 ? payload.length / 2 : f.type === 4 || f.type === 6 ? payload.length : 0)) continue;
    if ((f.type !== 3 && f.type !== 7) && f.reason) continue;
    assert.equal(hex(rec), want, "packRecord：" + JSON.stringify(v.fields));
    const back = R.parseRecords(rec)[0];
    assert.equal(back.seq, f.seq);
    assert.equal(back.s, f.s);
    checkedValid++;
  }
  assert.ok(checkedValid > 0, "至少要有一筆合法的向量");
});
