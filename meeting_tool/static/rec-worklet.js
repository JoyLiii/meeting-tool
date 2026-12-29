// 手機收音的 AudioWorklet：只取第 0 聲道，低通（約 7 kHz）後換成 16 kHz、int16，
// 每 0.1 秒（1600 個樣本）交給主執行緒一塊 {pcm: Int16Array（轉移）, rms, zero}。
// 自己一個檔、不 import：瀏覽器用 audioWorklet.addModule 載入；node 測試用 vm 載入後拿 globalThis.MTRecDSP。
(function (g) {
  "use strict";

  const OUT_RATE = 16000;
  const BLOCK = 1600;         // 0.1 秒
  const CUTOFF = 7000;        // 低通的 -6 dB 點（Hz）
  const TRANSITION = 1500;    // 過渡帶寬（Hz）：6250 Hz 以下是通帶，7750 Hz 以上至少衰減 60 dB
  const ATTEN_DB = 60;
  const MAX_PHASES = 4096;    // 少見的取樣率（相位數很多）時，分數位置量化成 4096 格；位置本身仍用整數算，不會漂

  function gcd(a, b) { while (b) { const t = a % b; a = b; b = t; } return a; }

  function besselI0(x) {
    const q = x * x / 4;
    let sum = 1, term = 1, k = 1;
    do { term *= q / (k * k); sum += term; k++; } while (term > sum * 1e-12);
    return sum;
  }

  // 任意取樣率 → 16 kHz：加窗 sinc（Kaiser）低通 + 分數相位重新取樣。
  // 輸出第 k 個樣本對應輸入位置 k·M/L − W（W 是濾波器半寬，固定延遲約 1 毫秒），用整數 ipos + fnum/L 表示，
  // 所以長時間下來輸出樣本數永遠是 ceil(輸入數 × 16000 / 取樣率)，沒有累積誤差。
  class RecDSP {
    constructor(inRate, opts) {
      opts = opts || {};
      const rate = Math.round(Number(inRate));
      if (!(rate >= 1000 && rate <= 768000)) throw new RangeError("取樣率不對：" + inRate);
      this.inRate = rate;
      this.blockSize = opts.blockSize || BLOCK;
      const d = gcd(rate, OUT_RATE);
      this.L = OUT_RATE / d;           // 每 M 個輸入樣本對應 L 個輸出樣本
      this.M = rate / d;
      const tw = Math.min(TRANSITION, 0.1 * rate);
      const fc = Math.min(CUTOFF, 0.45 * rate);
      const order = Math.ceil((ATTEN_DB - 8) / (2.285 * 2 * Math.PI * tw / rate));
      const W = Math.max(2, Math.ceil(order / 2));
      this.W = W;
      this.taps = 2 * W;
      this.phases = this.L <= MAX_PHASES ? this.L : MAX_PHASES;
      const beta = 0.1102 * (ATTEN_DB - 8.7);
      const i0b = besselI0(beta);
      const T = this.taps, P = this.phases;
      const coef = new Float32Array(P * T);
      const w = 2 * fc / rate;
      for (let p = 0; p < P; p++) {
        const f = p / P;
        let sum = 0;
        const row = new Float64Array(T);
        for (let j = 0; j < T; j++) {
          const t = W - 1 - j + f;     // 輸出位置和第 j 個輸入樣本的距離（輸入樣本為單位）
          const r = t / W;
          let h = 0;
          if (r > -1 && r < 1) {
            const x = Math.PI * w * t;
            h = w * (x === 0 ? 1 : Math.sin(x) / x) * besselI0(beta * Math.sqrt(1 - r * r)) / i0b;
          }
          row[j] = h;
          sum += h;
        }
        for (let j = 0; j < T; j++) coef[p * T + j] = row[j] / sum;   // 每個相位的直流增益都是 1
      }
      this.coef = coef;
      // 輸入的歷史：buf[0] 是絕對位置 bufStart 的樣本；開頭補 2W−1 個零
      this.buf = new Float32Array(T + 8192);
      this.bufStart = -(T - 1);
      this.bufLen = T - 1;
      this.totalIn = 0;
      this.totalOut = 0;
      this.ipos = 0;    // 下一個輸出需要的最後一個輸入樣本（絕對位置）
      this.fnum = 0;    // 分數位置的分子（0 ≤ fnum < L）
      this.blk = new Int16Array(this.blockSize);
      this.blkLen = 0;
      this.sumSq = 0;
      this.nonzero = false;
    }

    // 送進一段 Float32（任意長度）；回傳這次湊滿的 0.1 秒區塊（通常 0 或 1 個）
    push(input) {
      const out = [];
      const n = input ? input.length : 0;
      if (!n) return out;
      if (this.bufLen + n > this.buf.length) {
        let cap = this.buf.length * 2;
        while (cap < this.bufLen + n) cap *= 2;
        const nb = new Float32Array(cap);
        nb.set(this.buf.subarray(0, this.bufLen));
        this.buf = nb;
      }
      this.buf.set(input, this.bufLen);
      this.bufLen += n;
      this.totalIn += n;
      const T = this.taps, L = this.L, M = this.M, P = this.phases, coef = this.coef, buf = this.buf;
      while (this.ipos < this.totalIn) {
        const base = this.ipos - T + 1 - this.bufStart;
        const ph = P === L ? this.fnum : Math.floor(this.fnum * P / L);
        const off = ph * T;
        let acc = 0;
        for (let j = 0; j < T; j++) acc += buf[base + j] * coef[off + j];
        this._emit(acc, out);
        this.fnum += M;
        if (this.fnum >= L) {
          const q = Math.floor(this.fnum / L);
          this.ipos += q;
          this.fnum -= q * L;
        }
      }
      let drop = this.ipos - T + 1 - this.bufStart;    // 之後用不到的舊樣本
      if (drop > this.bufLen) drop = this.bufLen;
      if (drop > 0) {
        buf.copyWithin(0, drop, this.bufLen);
        this.bufLen -= drop;
        this.bufStart += drop;
      }
      return out;
    }

    _emit(acc, out) {
      let v = Math.round(acc * 32768);
      if (v !== v) v = 0;                       // NaN
      else if (v > 32767) v = 32767;
      else if (v < -32768) v = -32768;
      this.blk[this.blkLen++] = v;
      this.sumSq += v * v;
      if (v !== 0) this.nonzero = true;
      this.totalOut++;
      if (this.blkLen === this.blockSize) out.push(this._take());
    }

    _take() {
      const n = this.blkLen;
      const pcm = n === this.blk.length ? this.blk : this.blk.slice(0, n);
      const res = { pcm: pcm, rms: Math.sqrt(this.sumSq / n) / 32768, zero: !this.nonzero };
      this.blk = new Int16Array(this.blockSize);
      this.blkLen = 0;
      this.sumSq = 0;
      this.nonzero = false;
      return res;
    }

    // 停止收音時：把還沒湊滿 0.1 秒的部分交出來（沒有就回 null）
    flush() { return this.blkLen ? this._take() : null; }
  }

  g.MTRecDSP = RecDSP;

  if (typeof g.registerProcessor === "function" && typeof g.AudioWorkletProcessor === "function") {
    class MTRecProcessor extends g.AudioWorkletProcessor {
      constructor(options) {
        super(options);
        const po = (options && options.processorOptions) || {};
        this.dsp = new RecDSP(g.sampleRate || po.sampleRate);
        this.alive = true;
        this.port.onmessage = (e) => {
          const d = e.data || {};
          if (d.cmd === "flush" && this.alive) {    // 主執行緒要停了：交出最後不滿 0.1 秒的部分，之後不再處理
            this.alive = false;
            const last = this.dsp.flush();
            if (last) this.port.postMessage(last, [last.pcm.buffer]);
            this.port.postMessage({ flushed: true });
          }
        };
      }

      process(inputs) {
        if (!this.alive) return false;
        const ch = inputs && inputs[0] && inputs[0][0];   // 只取第 0 聲道
        if (ch && ch.length) {
          const blocks = this.dsp.push(ch);
          for (let i = 0; i < blocks.length; i++) this.port.postMessage(blocks[i], [blocks[i].pcm.buffer]);
        }
        return true;
      }
    }
    g.registerProcessor("mt-rec", MTRecProcessor);
  }
})(globalThis);
