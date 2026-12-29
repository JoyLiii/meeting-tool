// rec-worklet.js：低通 + 重新取樣到 16 kHz、int16、每 0.1 秒一塊
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { loadWorklet } = require("./helpers");

const DSP = loadWorklet().MTRecDSP;

function lcg(seed) {
  let x = seed >>> 0;
  return () => { x = (Math.imul(x, 1664525) + 1013904223) >>> 0; return x / 4294967296; };
}

function sine(rate, f, amp, n) {
  const x = new Float32Array(n);
  for (let i = 0; i < n; i++) x[i] = amp * Math.sin(2 * Math.PI * f * i / rate + 0.3);
  return x;
}

// 用 sizes(k) 決定每次送多少（模擬 128 樣本的 render quantum 或奇怪的長度），回傳全部輸出（含最後不滿一塊的）
function runAll(dsp, x, sizes) {
  const parts = [];
  let i = 0, k = 0;
  while (i < x.length) {
    const n = typeof sizes === "function" ? sizes(k++) : sizes;
    for (const b of dsp.push(x.subarray(i, Math.min(x.length, i + n)))) parts.push(b.pcm);
    i += n;
  }
  const last = dsp.flush();
  if (last) parts.push(last.pcm);
  let len = 0;
  for (const p of parts) len += p.length;
  const out = new Int16Array(len);
  let o = 0;
  for (const p of parts) { out.set(p, o); o += p.length; }
  return out;
}

// 最小平方法量 f Hz 的振幅（整數個週期）
function amplitudeAt(y, f, from) {
  const per = 16000 / f;
  const n = Math.floor((y.length - from) / per) * per;
  let a = 0, b = 0;
  for (let i = 0; i < n; i++) {
    const w = 2 * Math.PI * f * i / 16000;
    a += y[from + i] * Math.sin(w);
    b += y[from + i] * Math.cos(w);
  }
  return Math.sqrt(a * a + b * b) * 2 / n / 32768;
}

function rmsOf(y, from) {
  let s = 0;
  for (let i = from; i < y.length; i++) s += y[i] * y[i];
  return Math.sqrt(s / (y.length - from)) / 32768;
}

test("沒有漂移：長時間下來輸出樣本數 = floor(輸入 × 16000 / 取樣率) ±1", () => {
  const plan = [[48000, 180], [44100, 180], [16000, 60], [24000, 60], [22050, 60], [8000, 30], [47999, 30]];
  for (const [rate, secs] of plan) {
    const dsp = new DSP(rate);
    const rnd = lcg(rate);
    const noise = new Float32Array(8192);
    for (let i = 0; i < noise.length; i++) noise[i] = (rnd() - 0.5) * 0.2;
    const total = rate * secs;
    let fed = 0, blocks = 0, worst = 0;
    while (fed < total) {
      const n = Math.min(total - fed, 1 + Math.floor(rnd() * 4096));
      for (const b of dsp.push(noise.subarray(0, n))) { assert.equal(b.pcm.length, 1600); blocks++; }
      fed += n;
      const want = Math.floor(fed * 16000 / rate);
      worst = Math.max(worst, Math.abs(dsp.totalOut - want));
    }
    assert.ok(worst <= 1, `${rate} Hz：最多差 ${worst} 個樣本`);
    assert.equal(blocks * 1600 + dsp.blkLen, dsp.totalOut, `${rate} Hz：區塊加上剩下的 = 全部輸出`);
    assert.ok(Math.abs(dsp.totalOut - secs * 16000) <= 1, `${rate} Hz：${secs} 秒應該是 ${secs * 16000} 個樣本，實際 ${dsp.totalOut}`);
  }
});

test("通帶：1 kHz 的振幅誤差小於 0.5 dB", () => {
  for (const rate of [48000, 44100, 24000, 16000, 22050]) {
    const y = runAll(new DSP(rate), sine(rate, 1000, 0.5, rate * 2), 128);
    const db = 20 * Math.log10(amplitudeAt(y, 1000, 400) / 0.5);
    assert.ok(Math.abs(db) < 0.5, `${rate} Hz：1 kHz 差 ${db.toFixed(3)} dB`);
  }
  const y = runAll(new DSP(48000), sine(48000, 6000, 0.5, 96000), 128);
  const db6 = 20 * Math.log10(amplitudeAt(y, 6000, 400) / 0.5);
  assert.ok(Math.abs(db6) < 0.5, `6 kHz 差 ${db6.toFixed(3)} dB`);
});

test("止帶：48 kHz 輸入的 10 kHz 衰減超過 40 dB（44.1 kHz 也是，8.5 kHz 以上不會折回來）", () => {
  const cases = [[48000, 10000], [44100, 10000], [48000, 8500], [44100, 9000], [48000, 15000], [24000, 11000]];
  for (const [rate, f] of cases) {
    const y = runAll(new DSP(rate), sine(rate, f, 0.5, rate * 2), 128);
    const out = rmsOf(y, 400);
    const db = out > 0 ? 20 * Math.log10(out / (0.5 / Math.SQRT2)) : -Infinity;
    assert.ok(db < -40, `${rate} Hz 輸入的 ${f} Hz 只衰減 ${(-db).toFixed(1)} dB`);
  }
});

test("超出範圍的值夾在 int16 以內，不會繞回", () => {
  const rate = 48000;
  const x = new Float32Array(rate);
  for (let i = 0; i < x.length; i++) x[i] = Math.floor(i / 4800) % 2 ? 2.5 : -2.5;   // ±2.5 的方波
  x[100] = NaN;
  x[200] = Infinity;
  const y = runAll(new DSP(rate), x, 128);
  let hi = 0, lo = 0;
  for (const v of y) {
    assert.ok(v >= -32768 && v <= 32767);
    if (v === 32767) hi++;
    if (v === -32768) lo++;
  }
  assert.ok(hi > 1000 && lo > 1000, `正負都要夾到上下限（${hi}、${lo}）`);
  const dc = runAll(new DSP(16000), new Float32Array(4000).fill(1.0), 128);
  assert.equal(dc[3000], 32767);
  const neg = runAll(new DSP(16000), new Float32Array(4000).fill(-1.0), 128);
  assert.equal(neg[3000], -32768);
});

test("連續：不管每次送多少（128、奇數長度、一次全部），輸出一模一樣", () => {
  for (const rate of [44100, 48000, 22050]) {
    const rnd = lcg(7 + rate);
    const x = new Float32Array(rate * 3);
    for (let i = 0; i < x.length; i++) x[i] = 0.4 * Math.sin(i * 0.013) + (rnd() - 0.5) * 0.3;
    const whole = runAll(new DSP(rate), x, x.length);
    const odd = [1, 7, 127, 129, 333, 1000, 3, 4097, 2, 511];
    const variants = [
      runAll(new DSP(rate), x, 128),
      runAll(new DSP(rate), x, (k) => odd[k % odd.length]),
      runAll(new DSP(rate), x, (k) => 1 + ((k * 7919) % 2000)),
    ];
    for (const v of variants) {
      assert.equal(v.length, whole.length);
      assert.deepEqual(Array.from(v), Array.from(whole), `${rate} Hz：分段送的結果和一次送不一樣`);
    }
  }
});

test("每塊 1600 個樣本，附上 rms；全是零的塊標成 zero", () => {
  const dsp = new DSP(16000);
  const zero = dsp.push(new Float32Array(1600));
  assert.equal(zero.length, 1);
  assert.equal(zero[0].zero, true);
  assert.equal(zero[0].rms, 0);
  const loud = [];
  for (let i = 0; i < 3; i++) loud.push(...dsp.push(new Float32Array(1600).fill(0.5)));
  assert.equal(loud.length, 3);
  const b = loud[2];
  assert.equal(b.zero, false);
  assert.ok(Math.abs(b.rms - 0.5) < 0.01, `rms ${b.rms}`);
  // 不滿一塊的留到 flush
  assert.equal(dsp.push(new Float32Array(1000)).length, 0);
  const rest = dsp.flush();
  assert.equal(rest.pcm.length, 1000);
  assert.equal(dsp.flush(), null);
});

test("不支援的取樣率直接丟錯", () => {
  // 沙盒裡的 RangeError 和這裡的不是同一個建構子，所以比名稱
  assert.throws(() => new DSP(0), (e) => e.name === "RangeError");
  assert.throws(() => new DSP(NaN), (e) => e.name === "RangeError");
});

test("AudioWorklet：註冊 mt-rec，每 0.1 秒送一塊（buffer 用轉移），flush 交出最後一段後停止", () => {
  const posted = [];
  let reg = null;
  class FakeAWP {
    constructor() { this.port = { onmessage: null, postMessage: (m, t) => posted.push({ m: m, t: t }) }; }
  }
  loadWorklet({ AudioWorkletProcessor: FakeAWP, registerProcessor: (name, cls) => { reg = { name: name, cls: cls }; }, sampleRate: 48000 });
  assert.equal(reg.name, "mt-rec");
  const p = new reg.cls({});
  const q = new Float32Array(128).fill(0.25);
  const right = new Float32Array(128).fill(-0.9);   // 第 1 聲道不用
  for (let i = 0; i < 750; i++) assert.equal(p.process([[q, right]], [[new Float32Array(128)]], {}), true);   // 2 秒
  assert.equal(posted.length, 20);
  for (const { m, t } of posted) {
    assert.equal(m.pcm.length, 1600);
    assert.equal(t.length, 1);
    assert.equal(t[0], m.pcm.buffer, "pcm 的 buffer 要轉移");
    assert.equal(m.zero, false);
    assert.ok(m.rms > 0.2 && m.rms < 0.3, `只取第 0 聲道（rms ${m.rms}）`);
  }
  assert.equal(p.process([[]], [[]], {}), true, "沒有輸入（麥克風斷了）時不出錯");
  for (let i = 0; i < 10; i++) p.process([[q]], [[new Float32Array(128)]], {});
  posted.length = 0;
  p.port.onmessage({ data: { cmd: "flush" } });
  assert.equal(posted.length, 2);
  assert.ok(posted[0].m.pcm.length > 400 && posted[0].m.pcm.length < 1600);
  assert.equal(posted[1].m.flushed, true);
  assert.equal(p.process([[q]], [[new Float32Array(128)]], {}), false, "flush 之後就停");
  p.port.onmessage({ data: { cmd: "flush" } });
  assert.equal(posted.length, 2, "第二次 flush 不再送");
});

test("沒有 AudioWorklet 的環境（node）只定義 MTRecDSP，不註冊", () => {
  const sb = loadWorklet();
  assert.equal(typeof sb.MTRecDSP, "function");
  assert.equal(sb.registerProcessor, undefined);
});
