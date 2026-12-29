// 手機收音：先存再送。遠端（手機、平板）和公司版的會議室電腦頁面（搭配 pc-capture.js）才載入，
// 一般的 <script>（不是 module）。
// 邏輯都寫成可以注入假物件的類別（node --test tests/js 直接測），瀏覽器才有的東西集中在 browserEnv()。
// 介面：window.MTRecorder（node 是 module.exports），UI 用 MTRecorder.create({getToken}) 拿到一個 Recorder。
(function (root, factory) {
  "use strict";
  const api = factory();
  if (typeof module === "object" && module && module.exports) module.exports = api;
  if (root) root.MTRecorder = api;
})(typeof window !== "undefined" ? window : null, function () {
  "use strict";

  // ---------------------------------------------------------------- 常數（協定和伺服器端一致）
  const SR = 16000;
  const BLOCK_SAMPLES = 1600;       // worklet 每 0.1 秒一塊
  const REC_SAMPLES = 8000;         // 每 0.5 秒一筆聲音紀錄
  const HEADER_BYTES = 24;
  const TYPE = Object.freeze({ AUDIO: 1, PAUSE: 2, RESUME: 3, MARK: 4, END: 5, STATUS: 6, INTERRUPT: 7 });
  const REASON = Object.freeze({ NONE: 0, HIDDEN: 1, INTERRUPTED: 2, UNLOADED: 3, MIC: 4, NETWORK: 5, OTHER: 6 });
  const LIMITS = Object.freeze({
    AUDIO_MAX: 8000, MARK_BYTES: 800, STATUS_BYTES: 4000,
    BATCH_RECORDS: 60, BATCH_BYTES: 1000000, BODY_BYTES: 1200000,
  });
  const TIMING = Object.freeze({
    MIN_GAP: 500,            // 兩個上傳請求的開始至少隔 0.5 秒（有積壓時不等）
    HEARTBEAT: 1000,         // 沒東西送時每 1 秒送一個空的請求（拿指令、讓電腦知道連線正常、拿還沒到的確認）
    REQUEST_TIMEOUT: 15000,
    TOKEN_TIMEOUT: 15000,    // 拿通行碼（UI 的 fetch）也有期限：卡住時照一般的失敗退避，上傳不會停在那裡
    BATCH_TARGET: 7500,      // 一批預計 7.5 秒內送完（逾時的一半）：上行慢時一批變小，不會每次都逾時
    BATCH_SMALL: 65536,      // 比這小的請求主要是延遲，不拿來縮小一批的大小
    BACKOFF: [1000, 2000, 4000, 8000],
    START_TIMEOUT: 180000,   // 第一次載入辨識模型可能要一陣子
    START_POLL: 1000,        // 電腦正在開始（409 starting）時每 1 秒再問一次：開好之後少漏一點聲音
    STATUS_EVERY: 5000, STATUS_MIN_GAP: 1000,
    STALL_RESUME: 1500, STALL_INTERRUPT: 3000,
    ZERO_MS: 2000,
    LINK_SLOW: 3000, LINK_DOWN: 10000,
    FLUSH_TIMEOUT: 300, TICK: 500, IDB_TIMEOUT: 10000, LEVEL_EMIT: 200,
    READY_TIMEOUT: 5000,     // 沒有使用者操作的重開，5 秒還拿不到麥克風就請使用者按
    PROBATION: 500,          // 聲音斷過又回來時，先觀察 0.5 秒再決定是不是真的漏了一段
    REF_SAVE: 10000,
    WALL_TRUST: 2000,        // 牆上時間比單調時鐘多走 2 秒以上：裝置睡過，單調時鐘停了
    IDB_RETRY: 30000,        // 手機暫存寫入失敗之後（例如儲存空間滿了）每 30 秒再試一次
  });
  const RESYNC_SAMPLES = SR;        // 聲音比經過的時間少 1 秒以上：中間漏了，開新的 epoch
  const IDB_PAGE = 200;             // 重新整理時一次從 IndexedDB 讀幾筆（約 3 MB）：大量積壓也不會一次讀到逾時
  const UNSENT_YELLOW_SEC = 60;
  const UNSENT_RED_SEC = 300;
  const STATES = Object.freeze(["idle", "starting", "recording", "paused", "interrupted", "needs_tap", "ending", "ended", "other_tab"]);
  const ACTIVE = new Set(["recording", "paused", "interrupted", "needs_tap"]);
  const MSG_DEFAULT = Object.freeze({
    LOADING: "載入辨識模型中，還沒開始錄",
    MIC_WAIT: "打開麥克風中",
    OTHER_TAB: "這支手機已經在別的分頁收音，這個分頁只能看",
    NEEDS_TAP: "收音停了，請按「繼續收音」",
    RECOVERING: "收音中斷，正在試著恢復",
    RELOADED: "上次的收音中斷了（頁面重新載入），請按「繼續收音」",
    NO_MIC: "拿不到麥克風：",
    START_FAIL: "開始會議失敗：",
    REMOTE_ENDED: "電腦已經結束這場會議，剩下的錄音補傳完就好",
    ENDING: "結束中：錄音補傳完才算結束",
    ENDED: "已結束，錄音都送到電腦了",
    IDB_DONE: "手機暫存失效，錄音都已送到，可以重新整理",
    IDB_LOAD_FAIL: "手機暫存讀取失敗：先前沒送出的錄音還留在手機上，請重新整理再試",
    NO_NET_RESTART: "沒有網路，無法重新開始收音（連上之後再按「繼續收音」）",
    REMOTE_RESUME: "電腦或平板按了「繼續」：請在這支手機上按「繼續收音」才會接著錄",
    NO_NET_START: "連不上電腦：請確認網路，還有電腦上的會議程式開著",
    MIC_DENIED: "Safari 沒有允許這個網頁用麥克風。請按網址列的「大小」(aA) → 網站設定 → 麥克風 → 允許，" +
      "或到「設定 > Safari > 麥克風」改成允許，然後重新整理這一頁",
    MIC_BUSY: "麥克風正被別的 App 或通話使用：結束通話或關掉那個 App 之後，再按「繼續收音」",
    MIC_NONE: "找不到麥克風",
    REFUSED_OLD: (sec) => "電腦不收先前的錄音（那場可能已經刪除）：還有 " + sec + " 秒留在手機上",
    idbFail: (sec) => "手機暫存失效，還沒送出的 " + sec + " 秒重新整理就會不見",
    idbFull: (sec) => "手機的儲存空間不夠，錄音沒辦法先存在手機上：請清出一些空間（例如刪掉用不到的影片、App）。" +
      "還沒送出的 " + sec + " 秒，重新整理就會不見",
    IDB_FULL_DONE: "手機的儲存空間不夠，錄音沒辦法先存在手機上：請清出一些空間（例如刪掉用不到的影片、App）",
    PC_RESTARTED: "電腦的會議程式重新啟動過：這支手機照樣在錄，錄音照樣送到電腦存起來，但這場不會再即時出現逐字稿" +
      "（之後在電腦的「沒有正常結束的會議」按「補做辨識」）。要恢復即時逐字稿：按「結束」，再開始新的一場",
  });
  // 畫面上的話：預設是手機的說法；公司版的頁面在 create({texts}) 換成自己的（只能換這裡有的，種類也要一樣）
  let MSG = MSG_DEFAULT;

  // ---------------------------------------------------------------- 小工具
  const encoder = typeof TextEncoder !== "undefined" ? new TextEncoder() : null;
  function utf8(s) { return encoder.encode(String(s == null ? "" : s)); }

  // 截到 max 個位元組以內，而且不切在一個字的中間（UTF-8 的接續位元組是 10xxxxxx）
  function truncUtf8(bytes, max) {
    if (bytes.length <= max) return bytes;
    let end = max;
    while (end > 0 && (bytes[end] & 0xC0) === 0x80) end--;
    return bytes.subarray(0, end);
  }

  const B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
  function base64url(bytes) {
    let out = "";
    for (let i = 0; i < bytes.length; i += 3) {
      const a = bytes[i], b = i + 1 < bytes.length ? bytes[i + 1] : 0, c = i + 2 < bytes.length ? bytes[i + 2] : 0;
      const n = (a << 16) | (b << 8) | c;
      out += B64[(n >> 18) & 63] + B64[(n >> 12) & 63];
      if (i + 1 < bytes.length) out += B64[(n >> 6) & 63];
      if (i + 2 < bytes.length) out += B64[n & 63];
    }
    return out;
  }

  // IndexedDB 裡用的串流鍵（不是秘密，只是比 stream_id 短；stream_id 本身只存在 streams 那一筆）
  function streamKey(id) {
    let h1 = 0x811c9dc5, h2 = 0x01000193 ^ 0x5bd1e995;
    const s = String(id);
    for (let i = 0; i < s.length; i++) {
      const c = s.charCodeAt(i);
      h1 = Math.imul(h1 ^ c, 0x01000193);
      h2 = Math.imul(h2 ^ c, 0x5bd1e995) ^ (h2 >>> 15);
    }
    return ("0000000" + (h1 >>> 0).toString(16)).slice(-8) + ("0000000" + (h2 >>> 0).toString(16)).slice(-8);
  }

  function u32ok(v) { return Number.isInteger(v) && v >= 0 && v <= 0xFFFFFFFF; }
  function clampU32(v) { v = Math.round(Number(v) || 0); return v < 0 ? 0 : v > 0xFFFFFFFF ? 0xFFFFFFFF : v; }

  function concatBytes(list) {
    let n = 0;
    for (const b of list) n += b.length;
    const out = new Uint8Array(n);
    let o = 0;
    for (const b of list) { out.set(b, o); o += b.length; }
    return out;
  }

  function levelDb(rms) {
    if (!(rms > 0)) return -100;
    return Math.max(-100, Math.round(200 * Math.log10(rms)) / 10);
  }

  function unsentLevel(sec) { return sec > UNSENT_RED_SEC ? "red" : sec > UNSENT_YELLOW_SEC ? "yellow" : "ok"; }

  function errText(e) {
    if (!e) return "不明的錯誤";
    if (typeof e === "string") return e;
    const name = e.name && e.name !== "Error" ? e.name + "：" : "";
    return name + (e.message || String(e));
  }

  // 開麥克風失敗的說明：載不到 worklet（沒有網路）不是麥克風的問題。瀏覽器的英文錯誤換成看得懂、知道怎麼處理的話
  function captureError(e) {
    if (e && e.network) return MSG.NO_NET_RESTART;
    const name = e && e.name;
    if (name === "NotAllowedError" || name === "SecurityError") return MSG.MIC_DENIED;
    if (name === "NotReadableError" || name === "AbortError") return MSG.MIC_BUSY;
    if (name === "NotFoundError" || name === "OverconstrainedError") return MSG.MIC_NONE;
    return MSG.NO_MIC + errText(e);
  }

  // 連不上電腦（fetch 丟的 TypeError、逾時、中止）：換成一句話；電腦回的說明（中文）照原文
  function netText(raw) {
    const s = String(raw || "");
    return /^(TypeError|AbortError|NetworkError)：|Load failed|Failed to fetch|NetworkError|逾時|aborted/i.test(s) ? MSG.NO_NET_START : s;
  }

  // p 在 ms 毫秒內沒有結果就算失敗（用注入的時鐘，測試可以控制）
  function withTimeout(clock, p, ms, msg) {
    return new Promise((resolve, reject) => {
      const t = clock.setTimeout(() => reject(new Error(msg || "逾時")), ms);
      Promise.resolve(p).then((v) => { clock.clearTimeout(t); resolve(v); }, (e) => { clock.clearTimeout(t); reject(e); });
    });
  }

  function detailOf(res) {
    const j = res && res.json;
    if (j && j.detail != null) return typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail);
    if (res && res.error) return res.error;
    return "HTTP " + (res ? res.status : "?");
  }

  // 收音程式自己說不收這個串流（那場刪掉了、改由別台收音）才算數：連線檢查擋的（Tailscale 帳號、來源，回應帶 gate）
  // 和 404 跟這個串流無關，之後可能就通了
  function refusedForGood(res) {
    return (res.status === 403 || res.status === 409) && !(res.json && res.json.gate);
  }

  // ---------------------------------------------------------------- 打包紀錄（24 位元組小端序標頭 + 內容）
  function pcmToBytes(pcm) {
    const out = new Uint8Array(pcm.length * 2);
    const dv = new DataView(out.buffer);
    for (let i = 0; i < pcm.length; i++) dv.setInt16(i * 2, pcm[i], true);
    return out;
  }

  // 照欄位原樣寫出（不檢查），和伺服器產生的測試向量逐位元組比對用
  function packRaw(f, payload) {
    payload = payload || new Uint8Array(0);
    const out = new Uint8Array(HEADER_BYTES + payload.length);
    const dv = new DataView(out.buffer);
    let magic = f.magic == null ? "MT" : f.magic;
    if (typeof magic === "string") magic = [magic.charCodeAt(0), magic.charCodeAt(1)];
    out[0] = magic[0]; out[1] = magic[1];
    dv.setUint8(2, f.ver == null ? 1 : f.ver);
    dv.setUint8(3, f.type);
    dv.setUint32(4, f.seq, true);
    dv.setUint32(8, f.epoch, true);
    dv.setUint32(12, f.s, true);
    dv.setUint16(16, f.n == null ? 0 : f.n, true);
    dv.setUint8(18, f.codec || 0);
    dv.setUint8(19, f.reason || 0);
    dv.setUint32(20, f.reserved || 0, true);
    out.set(payload, HEADER_BYTES);
    return out;
  }

  // 檢查過的打包：r = {type, seq, epoch, s, reason?, pcm?（聲音，Int16Array）, payload?（Uint8Array）或 text?（★、狀態）}
  function packRecord(r) {
    const type = r.type;
    if (!Number.isInteger(type) || type < 1 || type > 7) throw new RangeError("紀錄種類不對：" + type);
    for (const k of ["seq", "epoch", "s"]) if (!u32ok(r[k])) throw new RangeError(k + " 要是 0 到 2^32-1 的整數：" + r[k]);
    let payload = new Uint8Array(0);
    let n = 0;
    if (type === TYPE.AUDIO) {
      const pcm = r.pcm;
      if (!pcm || pcm.length < 1 || pcm.length > LIMITS.AUDIO_MAX) throw new RangeError("聲音要 1 到 8000 個樣本");
      payload = pcmToBytes(pcm);
      n = pcm.length;
    } else if (type === TYPE.MARK || type === TYPE.STATUS) {
      payload = r.payload != null ? r.payload : utf8(r.text);
      const max = type === TYPE.MARK ? LIMITS.MARK_BYTES : LIMITS.STATUS_BYTES;
      if (payload.length > max) throw new RangeError("內容太長：" + payload.length + " > " + max);
      n = payload.length;
    }
    const reason = type === TYPE.RESUME || type === TYPE.INTERRUPT ? (r.reason || 0) : 0;
    if (!Number.isInteger(reason) || reason < 0 || reason > 6) throw new RangeError("原因代碼不對：" + reason);
    return packRaw({ type: type, seq: r.seq, epoch: r.epoch, s: r.s, n: n, codec: 0, reason: reason }, payload);
  }

  // 改已經打包好的紀錄的 seq、epoch（標頭第 4、8 位元組），內容不動
  function patchHeader(bytes, seq, epoch) {
    const dv = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    dv.setUint32(4, seq, true);
    dv.setUint32(8, epoch, true);
  }

  // 解析一串紀錄（測試和除錯用）；格式不對就丟錯
  function parseRecords(bytes) {
    const out = [];
    const dv = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    let o = 0;
    while (o < bytes.length) {
      if (bytes.length - o < HEADER_BYTES) throw new RangeError("標頭不完整");
      if (bytes[o] !== 0x4D || bytes[o + 1] !== 0x54) throw new RangeError("開頭不是 MT");
      const rec = {
        ver: bytes[o + 2], type: bytes[o + 3], seq: dv.getUint32(o + 4, true), epoch: dv.getUint32(o + 8, true),
        s: dv.getUint32(o + 12, true), n: dv.getUint16(o + 16, true), codec: bytes[o + 18], reason: bytes[o + 19],
        reserved: dv.getUint32(o + 20, true),
      };
      const len = rec.type === TYPE.AUDIO ? rec.n * 2 : rec.type === TYPE.MARK || rec.type === TYPE.STATUS ? rec.n : 0;
      if (bytes.length - o - HEADER_BYTES < len) throw new RangeError("內容不完整");
      rec.payload = bytes.subarray(o + HEADER_BYTES, o + HEADER_BYTES + len);
      if (rec.type === TYPE.AUDIO) {
        rec.pcm = new Int16Array(rec.n);
        for (let i = 0; i < rec.n; i++) rec.pcm[i] = dv.getInt16(o + HEADER_BYTES + i * 2, true);
      } else if (rec.n) {
        rec.text = new TextDecoder().decode(rec.payload);
      }
      out.push(rec);
      o += HEADER_BYTES + len;
    }
    return out;
  }

  // ---------------------------------------------------------------- IndexedDB（db 'mt-rec'：streams、records 以 [串流鍵, seq] 為鍵）
  class IDBStore {
    constructor(idb, keyRange, name) {
      this.idb = idb;
      this.keyRange = keyRange;
      this.name = name || "mt-rec";
      this.db = null;
      this.onfail = null;
    }

    open() {
      if (this.db) return Promise.resolve();
      return new Promise((resolve, reject) => {
        let req;
        try { req = this.idb.open(this.name, 1); } catch (e) { reject(e); return; }
        req.onupgradeneeded = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains("streams")) db.createObjectStore("streams", { keyPath: "key" });
          if (!db.objectStoreNames.contains("records")) db.createObjectStore("records", { keyPath: ["key", "seq"] });
        };
        req.onsuccess = () => {
          const db = req.result;
          this.db = db;
          db.onclose = () => {   // 重新打開過（reset）之後，舊的連線才關掉：不影響新的
            if (this.db !== db) return;
            this.db = null;
            if (this.onfail) this.onfail(new Error("IndexedDB 連線被關閉"));
          };
          db.onversionchange = () => { try { db.close(); } catch (e) { /* 已經關了 */ } };
          resolve();
        };
        req.onerror = () => reject(req.error || new Error("打不開 IndexedDB"));
        req.onblocked = () => reject(new Error("IndexedDB 被別的分頁擋住"));
      });
    }

    // 在一個 transaction 裡做 fn(tx)；完成（oncomplete）才算數，回傳 fn 回傳的 getter 的值
    _tx(stores, mode, fn) {
      return new Promise((resolve, reject) => {
        if (!this.db) { reject(new Error("IndexedDB 沒有開著")); return; }
        let tx, get;
        try {
          tx = this.db.transaction(stores, mode);
          get = fn(tx);
        } catch (e) { reject(e); return; }
        tx.oncomplete = () => resolve(get ? get() : undefined);
        tx.onerror = () => reject(tx.error || new Error("IndexedDB 寫入失敗"));
        tx.onabort = () => reject(tx.error || new Error("IndexedDB 寫入中止"));
      });
    }

    loadStreams() {
      return this._tx(["streams"], "readonly", (tx) => {
        const a = tx.objectStore("streams").getAll();
        return () => a.result || [];
      });
    }

    // 照鍵的順序一次讀 count 筆，從 after（不含）之後開始；after 是 null 就從頭
    loadRecords(after, count) {
      return this._tx(["records"], "readonly", (tx) => {
        const st = tx.objectStore("records");
        const a = after ? st.getAll(this.keyRange.lowerBound(after, true), count) : st.getAll(undefined, count);
        return () => a.result || [];
      });
    }

    // 改號：把這個串流 seq ≥ fromSeq 的紀錄換成 values（新的 seq），和 meta 寫在同一個 transaction
    replaceFrom(meta, key, fromSeq, values) {
      return this._tx(["streams", "records"], "readwrite", (tx) => {
        const st = tx.objectStore("records");
        st.delete(this.keyRange.bound([key, fromSeq], [key, 0xFFFFFFFF]));
        for (const v of values) st.put(v);
        if (meta) tx.objectStore("streams").put(meta);
        return null;
      });
    }

    // 串流的 meta 和（可以沒有）一筆紀錄寫在同一個 transaction：兩個一起寫進去或一起沒寫
    put(meta, rec) {
      return this._tx(["streams", "records"], "readwrite", (tx) => {
        if (meta) tx.objectStore("streams").put(meta);
        if (rec) tx.objectStore("records").put(rec);
        return null;
      });
    }

    deleteUpTo(key, seq) {
      return this._tx(["records"], "readwrite", (tx) => {
        tx.objectStore("records").delete(this.keyRange.bound([key, 0], [key, seq]));
        return null;
      });
    }

    deleteStream(key) {
      return this._tx(["streams", "records"], "readwrite", (tx) => {
        tx.objectStore("streams").delete(key);
        tx.objectStore("records").delete(this.keyRange.bound([key, 0], [key, 0xFFFFFFFF]));
        return null;
      });
    }

    // 多筆紀錄和串流的 meta 寫在同一個 transaction（補上缺號用）
    putMany(meta, values) {
      return this._tx(["streams", "records"], "readwrite", (tx) => {
        const st = tx.objectStore("records");
        for (const v of values) st.put(v);
        if (meta) tx.objectStore("streams").put(meta);
        return null;
      });
    }

    // 寫入失敗之後恢復：dropped 的串流刪掉，streams（[{key, meta, values}]）每個整個換成記憶體裡的，同一個 transaction
    rewrite(dropped, streams) {
      return this._tx(["streams", "records"], "readwrite", (tx) => {
        const ss = tx.objectStore("streams"), rs = tx.objectStore("records");
        for (const k of dropped) { ss.delete(k); rs.delete(this.keyRange.bound([k, 0], [k, 0xFFFFFFFF])); }
        for (const x of streams) {
          rs.delete(this.keyRange.bound([x.key, 0], [x.key, 0xFFFFFFFF]));
          for (const v of x.values) rs.put(v);
          ss.put(x.meta);
        }
        return null;
      });
    }

    // 丟掉目前的連線，下次 open() 重新連（iOS 的「Connection to Indexed Database server lost」之後）
    reset() {
      const db = this.db;
      this.db = null;
      if (db) { try { db.close(); } catch (e) { /* 已經關了 */ } }
    }
  }

  function isQuota(e) { return !!e && (e.name === "QuotaExceededError" || /quota/i.test(String(e.message || ""))); }

  // 紀錄存進 IndexedDB 的樣子（bytes 要是自己的 ArrayBuffer）
  function idbValue(key, r) {
    const b = r.bytes;
    const buf = b.byteOffset === 0 && b.byteLength === b.buffer.byteLength ? b.buffer : b.slice().buffer;
    return { key: key, seq: r.seq, type: r.type, epoch: r.epoch, s: r.s, n: r.n, bytes: buf };
  }

  // ---------------------------------------------------------------- 待送區：IndexedDB 一份、記憶體一份；電腦確認寫進硬碟（durable_seq）才刪
  class Outbox {
    constructor(store, opts) {
      opts = opts || {};
      this.store = store || null;
      this.clock = opts.clock || null;
      this.streams = new Map();   // 串流鍵 → {meta, recs: [{seq, type, epoch, s, n, bytes}]}（照 seq 排）
      this.idbOk = false;
      this.everOk = false;
      this.loadFailed = false;    // 打開了、但先前存的沒有讀完（讀太久或讀到一半壞掉）：資料還在手機上，要重新整理再讀
      this.idbError = "";
      this.quota = false;         // 失效的原因是儲存空間不夠（QuotaExceededError）
      this.ver = 0;               // 記憶體裡的內容改過幾次（恢復時看重寫的期間有沒有新的改動）
      this.dropped = new Set();   // 失效期間刪掉的串流：恢復時一起從 IndexedDB 刪掉
      this.retrying = null;
      this.onchange = null;
      this._q = Promise.resolve();
    }

    async init() {
      if (!this.store) { this._fail(new Error("這個瀏覽器沒有 IndexedDB")); return; }
      let opened = false;
      try {
        await this._limit(this.store.open());
        opened = true;
        this.store.onfail = (e) => this._fail(e);
        const metas = await this._limit(this.store.loadStreams());
        for (const m of metas) {
          if (m && m.key && !this.streams.has(m.key)) this.streams.set(m.key, { meta: Object.assign({}, m), recs: [] });
        }
        // 分批讀：積壓了幾個小時也是一次約 3 MB，每一批各自有期限，舊手機讀得慢也不會整個當成壞掉
        let after = null;
        for (;;) {
          const page = await this._limit(this.store.loadRecords(after, IDB_PAGE));
          for (const v of page) {
            const s = this.streams.get(v.key);
            if (!s) continue;   // 沒有串流資料（沒有 stream_id）的紀錄送不出去
            s.recs.push({ seq: v.seq, type: v.type, epoch: v.epoch, s: v.s, n: v.n, bytes: new Uint8Array(v.bytes) });
          }
          if (page.length < IDB_PAGE) break;
          const last = page[page.length - 1];
          after = [last.key, last.seq];
        }
        this.idbOk = true;
        this.everOk = true;
      } catch (e) {
        if (opened) this.loadFailed = true;
        this._fail(e);
      }
      for (const s of this.streams.values()) s.recs.sort((a, b) => a.seq - b.seq);
    }

    _limit(p) {
      if (!this.clock) return p;
      return withTimeout(this.clock, p, TIMING.IDB_TIMEOUT, "IndexedDB 沒有回應");
    }

    // 寫入照順序一個一個來；任何一次失敗（iOS 的「Connection to Indexed Database server lost」）就改成只放記憶體
    _enqueue(fn) {
      if (!this.idbOk) return this._q;
      this._q = this._q.then(() => (this.idbOk ? this._limit(fn()) : null)).catch((e) => this._fail(e));
      return this._q;
    }

    _fail(e) {
      const was = this.idbOk || !this.idbError;
      this.idbOk = false;
      if (!this.idbError) this.idbError = errText(e);
      if (isQuota(e)) this.quota = true;
      if (was && this.onchange) this.onchange();
    }

    // 寫入失敗過、先前用得好好的（不是一開始就打不開，也不是先前存的還沒讀完）：記憶體裡的整份重寫一次，
    // 成功了才改回「存在手機上」。儲存空間滿了（確認刪掉一些之後有空間）、連線斷了（重新連）都可能恢復。
    // 排在先前的寫入後面做（那些在失效之後都不會寫）。
    retry() {
      if (this.idbOk || !this.everOk || this.loadFailed || !this.store) return Promise.resolve(false);
      if (this.retrying) return this.retrying;
      const p = this._q.then(() => this._rewriteAll()).catch((e) => {
        this.idbOk = false;
        this.idbError = errText(e);
        this.quota = isQuota(e);
        if (this.onchange) this.onchange();
        return false;
      });
      this._q = p.then(() => null);
      this.retrying = p.then((ok) => { this.retrying = null; return ok; });
      return this.retrying;
    }

    async _rewriteAll() {
      if (this.idbOk) return true;
      if (this.store.reset) this.store.reset();
      await this._limit(this.store.open());
      // 這一刻的整份（同步取，中間不會有改動）；同時改回「存在手機上」：之後的改動照常排隊，排在這次重寫後面
      const dropped = Array.from(this.dropped);
      const all = [];
      for (const [key, s] of this.streams) {
        all.push({ key: key, meta: Object.assign({}, s.meta), values: s.recs.map((r) => idbValue(key, r)) });
      }
      this.dropped.clear();
      this.idbOk = true;
      try {
        await this._limit(this.store.rewrite(dropped, all));
      } catch (e) {
        for (const k of dropped) if (!this.streams.has(k)) this.dropped.add(k);
        throw e;   // retry() 改回失效；排在後面的寫入看到失效就不寫
      }
      this.idbError = "";
      this.quota = false;
      if (this.onchange) this.onchange();
      return true;
    }

    flushed() { return this._q; }

    has(key) { return this.streams.has(key); }
    meta(key) { const s = this.streams.get(key); return s ? s.meta : null; }
    pending(key) { const s = this.streams.get(key); return s ? s.recs : []; }

    addStream(meta) {
      this.ver++;
      const m = Object.assign({}, meta);
      const old = this.streams.get(m.key);
      this.streams.set(m.key, { meta: m, recs: old ? old.recs : [] });
      const snap = Object.assign({}, m);
      this._enqueue(() => this.store.put(snap, null));
    }

    setMeta(key, patch) {
      const s = this.streams.get(key);
      if (!s) return;
      this.ver++;
      Object.assign(s.meta, patch);
      const snap = Object.assign({}, s.meta);
      this._enqueue(() => this.store.put(snap, null));
    }

    add(key, rec, metaPatch) {
      const s = this.streams.get(key);
      if (!s) return;
      this.ver++;
      s.recs.push(rec);
      if (metaPatch) Object.assign(s.meta, metaPatch);
      const snap = Object.assign({}, s.meta);
      const value = idbValue(key, rec);
      this._enqueue(() => this.store.put(snap, value));
    }

    // 插進幾筆（序號比最後一筆小也可以：補上缺號），照 seq 排好
    insert(key, recs, metaPatch) {
      const s = this.streams.get(key);
      if (!s || !recs.length) return;
      this.ver++;
      for (const r of recs) s.recs.push(r);
      s.recs.sort((a, b) => a.seq - b.seq);
      if (metaPatch) Object.assign(s.meta, metaPatch);
      const snap = Object.assign({}, s.meta);
      const values = recs.map((r) => idbValue(key, r));
      this._enqueue(() => this.store.putMany(snap, values));
    }

    // 電腦確認到 durable：seq ≤ durable 的都刪掉。回傳刪了幾筆
    ack(key, durable) {
      const s = this.streams.get(key);
      if (!s || !s.recs.length || s.recs[0].seq > durable) return 0;
      let i = 0;
      while (i < s.recs.length && s.recs[i].seq <= durable) i++;
      this.ver++;
      s.recs.splice(0, i);
      this._enqueue(() => this.store.deleteUpTo(key, durable));
      return i;
    }

    removeStream(key) {
      if (!this.streams.delete(key)) return;
      this.ver++;
      if (!this.idbOk) this.dropped.add(key);
      this._enqueue(() => this.store.deleteStream(key));
    }

    // 改號：seq ≥ fromSeq 的紀錄 seq 加 seqDelta、epoch ≥ fromEpoch 的加 epochDelta（標頭一起改），IndexedDB 整段換掉
    renumber(key, fromSeq, seqDelta, fromEpoch, epochDelta, metaPatch) {
      const s = this.streams.get(key);
      if (!s) return 0;
      this.ver++;
      const values = [];
      let n = 0;
      for (const r of s.recs) {
        if (r.seq < fromSeq) continue;
        r.seq += seqDelta;
        if (r.epoch >= fromEpoch) r.epoch += epochDelta;
        patchHeader(r.bytes, r.seq, r.epoch);
        values.push(idbValue(key, r));
        n++;
      }
      if (metaPatch) Object.assign(s.meta, metaPatch);
      const snap = Object.assign({}, s.meta);
      this._enqueue(() => this.store.replaceFrom(snap, key, fromSeq, values));
      return n;
    }

    unsentSamples(key) {
      let n = 0;
      const add = (s) => { for (const r of s.recs) if (r.type === TYPE.AUDIO) n += r.n; };
      if (key != null) { const s = this.streams.get(key); if (s) add(s); } else for (const s of this.streams.values()) add(s);
      return n;
    }
  }

  // ---------------------------------------------------------------- HTTP（每個請求各自逾時；不丟例外，回 {status, json, error}）
  async function httpCall(fetchFn, AC, clock, url, init, timeoutMs) {
    const ctl = AC ? new AC() : null;
    let timer = null;
    let timedOut = false;
    if (ctl) {
      init = Object.assign({}, init, { signal: ctl.signal });
      timer = clock.setTimeout(() => { timedOut = true; ctl.abort(); }, timeoutMs);
    }
    try {
      const r = await fetchFn(url, init);
      let json = null;
      try { json = await r.json(); } catch (e) { json = null; }
      return { status: r.status, json: json };
    } catch (e) {
      return { status: 0, json: null, error: timedOut ? "逾時" : errText(e), timedOut: timedOut };
    } finally {
      if (timer != null) clock.clearTimeout(timer);
    }
  }

  // ---------------------------------------------------------------- 上傳：同時只有一個請求
  class Uploader {
    constructor(o) {
      this.fetch = o.fetch;
      this.clock = o.clock;
      this.outbox = o.outbox;
      this.token = o.token;                       // async (force) → 通行碼
      this.AC = o.AbortController === undefined ? (typeof AbortController !== "undefined" ? AbortController : null) : o.AbortController;
      this.url = o.url || "/api/room/upload";
      this.hooks = o.hooks || {};
      // {key, streamId, sendFrom, current, heartbeat, stopped, maxRecords（413 之後的上限）, holdFrom, lastReq, noEmpty}
      // holdFrom：seq ≥ holdFrom 的紀錄是重新整理時連不上電腦、照手機自己記的序號寫的，電腦回了 next_seq 確認之前不送
      this.streams = [];
      this.inflight = null;
      this.timer = null;
      this.timerAt = 0;
      this.fails = 0;
      this.backoffUntil = 0;
      this.lastStart = -1e12;
      this.lastOk = null;
      this.firstTry = null;
      this.budget = LIMITS.BATCH_BYTES;   // 一批最多幾個位元組：照量到的上行速度調整
      this.running = true;
    }

    add(st) {
      const s = Object.assign({
        sendFrom: 0, current: false, heartbeat: false, stopped: false, maxRecords: LIMITS.BATCH_RECORDS,
        holdFrom: null, lastReq: -1e12, noEmpty: false, lastNeed: null, stuck: 0,
      }, st);
      this.remove(s.key);
      if (s.current) for (const o of this.streams) { o.current = false; o.heartbeat = false; }
      if (s.current) this.streams.unshift(s); else this.streams.push(s);
      this.kick();
      return s;
    }

    get(key) { return this.streams.find((s) => s.key === key) || null; }
    remove(key) { this.streams = this.streams.filter((s) => s.key !== key); }

    stop() {
      this.running = false;
      if (this.timer != null) { this.clock.clearTimeout(this.timer); this.timer = null; }
    }

    // 有新紀錄：退避中就等退避；積壓（2 筆以上）馬上送，不然最快在上一個請求開始 0.5 秒後送
    kick(force) {
      if (!this.running || this.inflight) return;
      const now = this.clock.now();
      if (force) { this.backoffUntil = 0; this._schedule(0); return; }
      if (now < this.backoffUntil) return;
      const d = this._nextDelay();
      if (d != null) this._schedule(d);
    }

    _schedule(delay) {
      if (!this.running) return;
      const at = this.clock.now() + delay;
      if (this.timer != null) {
        if (this.timerAt <= at) return;
        this.clock.clearTimeout(this.timer);
      }
      this.timerAt = at;
      this.timer = this.clock.setTimeout(() => { this.timer = null; this._run(); }, delay);
    }

    // 這個串流接下來要送的：從 sendFrom 開始、seq 連續，最多 60 筆、1 MB（上行慢時更少）；等確認的那段不送
    _batch(st) {
      const recs = this.outbox.pending(st.key);
      const out = [];
      let i = 0;
      while (i < recs.length && recs[i].seq < st.sendFrom) i++;
      let bytes = 0;
      const maxN = Math.min(LIMITS.BATCH_RECORDS, st.maxRecords || LIMITS.BATCH_RECORDS);
      const maxB = Math.min(LIMITS.BATCH_BYTES, this.budget);
      for (; i < recs.length && out.length < maxN; i++) {
        const r = recs[i];
        if (st.holdFrom != null && r.seq >= st.holdFrom) break;
        if (out.length && r.seq !== out[out.length - 1].seq + 1) break;
        if (out.length && bytes + r.bytes.length > maxB) break;
        out.push(r);
        bytes += r.bytes.length;
      }
      return out;
    }

    sendable() {
      let n = 0;
      for (const st of this.streams) {
        if (st.stopped) continue;
        const recs = this.outbox.pending(st.key);
        for (let i = recs.length - 1; i >= 0 && recs[i].seq >= st.sendFrom; i--) {
          if (st.holdFrom == null || recs[i].seq < st.holdFrom) n++;
        }
      }
      return n;
    }

    // 送出了、電腦還沒確認寫進硬碟（durable_seq 比較晚才跟上）
    _awaiting(st) {
      const recs = this.outbox.pending(st.key);
      return recs.length > 0 && recs[0].seq < st.sendFrom;
    }

    // 沒東西送也要問電腦：目前的串流（心跳）、等確認的、等 next_seq 才能送的。不然結束後最後幾筆永遠等不到確認
    _pollable(st) {
      return !st.stopped && !st.noEmpty && (st.heartbeat || st.holdFrom != null || this._awaiting(st));
    }

    _pick() {
      for (const st of this.streams) {
        if (st.stopped) continue;
        const recs = this._batch(st);
        if (recs.length) return { st: st, recs: recs };
      }
      const now = this.clock.now();
      let best = null;
      for (const st of this.streams) {
        if (this._pollable(st) && now - st.lastReq >= TIMING.HEARTBEAT - 5 && (!best || st.lastReq < best.lastReq)) best = st;
      }
      return best ? { st: best, recs: [] } : null;
    }

    _nextDelay() {
      const now = this.clock.now();
      const n = this.sendable();
      if (n >= 2) return 0;
      if (n === 1) return Math.max(0, this.lastStart + TIMING.MIN_GAP - now);
      let d = null;
      for (const st of this.streams) {
        if (!this._pollable(st)) continue;
        const w = Math.max(0, st.lastReq + TIMING.HEARTBEAT - now);
        if (d == null || w < d) d = w;
      }
      return d;
    }

    async _run() {
      if (!this.running || this.inflight) return;
      const job = this._pick();
      if (!job) {
        const d = this._nextDelay();
        if (d != null) this._schedule(d);
        return;
      }
      this.inflight = job;
      const t0 = this.clock.now();
      this.lastStart = t0;
      job.st.lastReq = t0;
      if (this.firstTry == null) this.firstTry = t0;
      let res;
      try {
        res = await this._send(job);
      } catch (e) {
        res = { status: 0, json: null, error: errText(e) };
      }
      this.inflight = null;
      try {
        this._after(job, res, this.clock.now() - t0);
      } catch (e) {
        this._schedule(TIMING.BACKOFF[0]);   // 不管哪裡出錯，上傳都不能就此停下
      }
    }

    // 通行碼也有期限（UI 的 fetch 可能卡在半開的連線上）：拿不到就當這次失敗，照退避再試
    _tok(force) {
      return withTimeout(this.clock, Promise.resolve().then(() => this.token(force)), TIMING.TOKEN_TIMEOUT, "拿不到通行碼（逾時）");
    }

    async _send(job) {
      const st = job.st;
      const body = concatBytes(job.recs.map((r) => r.bytes));
      job.bytes = body.length;
      let tok;
      try { tok = await this._tok(false); } catch (e) { return { status: 0, json: null, error: errText(e) }; }
      let res = await this._post(st, body, tok);
      if (res.status === 401) {       // 電腦重啟過：重拿一次通行碼再送
        try { tok = await this._tok(true); } catch (e) { return { status: 0, json: null, error: errText(e) }; }
        res = await this._post(st, body, tok);
      }
      return res;
    }

    // 一批的大小跟著上行速度走：逾時就減半；送成功的大批照速度算出 7.5 秒送得完的量（小請求只拿來放大）
    _tune(job, res, rtt) {
      const n = job.recs.length;
      const bytes = job.bytes || 0;
      if (!n || !bytes) return;
      if (res.timedOut) {
        if (n > 1) this.budget = Math.max(1, Math.floor(bytes / 2));
        return;
      }
      if (!(res.status >= 200 && res.status < 300)) return;
      const fit = Math.floor(bytes * TIMING.BATCH_TARGET / Math.max(rtt, 1));
      this.budget = Math.min(LIMITS.BATCH_BYTES, bytes >= TIMING.BATCH_SMALL ? fit : Math.max(this.budget, fit));
    }

    _post(st, body, tok) {
      return httpCall(this.fetch, this.AC, this.clock, this.url, {
        method: "POST", cache: "no-store", credentials: "same-origin",
        headers: { "X-Token": tok || "", "X-Stream": st.streamId, "Content-Type": "application/octet-stream" },
        body: body,
      }, TIMING.REQUEST_TIMEOUT);
    }

    _after(job, res, rtt) {
      const st = job.st;
      const s = res.status;
      const h = this.hooks;
      this._tune(job, res, rtt);
      if (s >= 200 && s < 300 && res.json && typeof res.json === "object") {
        this.fails = 0;
        this.backoffUntil = 0;
        this.lastOk = this.clock.now();
        const j = res.json;
        // 先讓 recorder 用 next_seq 確認（必要時改號），再照 durable_seq 刪：改號之前刪會把新錄的當成電腦已經有的
        if (h.confirm) h.confirm(st, j);
        if (st.holdFrom != null && Number.isInteger(j.next_seq)) st.holdFrom = null;
        if (Number.isInteger(j.durable_seq) && j.durable_seq >= 0) this.outbox.ack(st.key, j.durable_seq);
        const sentTo = job.recs.length ? job.recs[job.recs.length - 1].seq + 1 : st.sendFrom;
        let from;
        if (Number.isInteger(j.need_from)) from = j.need_from;
        else {
          from = Number.isInteger(j.next_seq) ? j.next_seq : sentTo;
          if (Number.isInteger(j.durable_seq)) from = Math.max(from, j.durable_seq + 1);
        }
        st.sendFrom = Math.max(0, from);
        // 電腦要的那一筆手機已經沒有了（只在記憶體的紀錄，頁面重新整理或被關掉時不見）：補上缺號，電腦才收得到後面的
        if (Number.isInteger(j.need_from) && h.hole) h.hole(st, j.need_from);
        if (h.response) h.response(st, j, rtt);
        // 電腦連著兩次要同一筆：這次送的沒有讓它往前。不要一直照原速重送（浪費行動數據），照失敗退避
        const need = Number.isInteger(j.need_from) ? j.need_from : null;
        st.stuck = need != null && need === st.lastNeed ? (st.stuck || 0) + 1 : 0;
        st.lastNeed = need;
        if (st.stuck > 0) {
          const wait = TIMING.BACKOFF[Math.min(st.stuck - 1, TIMING.BACKOFF.length - 1)];
          this.backoffUntil = this.clock.now() + wait;
          this._schedule(wait);
          return;
        }
        const d = this._nextDelay();
        if (d != null) this._schedule(d);
        return;
      }
      const known = (s === 403 || s === 409) && h.refused ? h.refused(st, s, res.json) : false;
      if (known) {   // 手機自己補的「結束」電腦早就有了：當作送到（電腦前面的還沒寫進硬碟時，退避之後再送一次這筆）
        if (h.response) h.response(st, res.json || {}, rtt);
        if (known === "wait") {
          this.fails++;
          const wait = TIMING.BACKOFF[Math.min(this.fails - 1, TIMING.BACKOFF.length - 1)];
          this.backoffUntil = this.clock.now() + wait;
          this._schedule(wait);
          return;
        }
        const d = this._nextDelay();
        if (d != null) this._schedule(d);
        return;
      }
      if (s === 403 || s === 409) {   // 電腦不收這個串流了（或改由別台收音）：停下來，照實顯示
        st.stopped = true;
        if (h.fatal) h.fatal(st, s, detailOf(res), refusedForGood(res));
        const d = this._nextDelay();
        if (d != null) this._schedule(d);
        return;
      }
      if (s === 413 && job.recs.length > 1) {
        st.maxRecords = Math.max(1, Math.floor(job.recs.length / 2));
        this._schedule(0);
        return;
      }
      if (s === 400 && !job.recs.length) {   // 電腦不接受空的請求：不送心跳，改靠狀態紀錄
        st.heartbeat = false;
        st.noEmpty = true;
        const d = this._nextDelay();
        if (d != null) this._schedule(d);
        return;
      }
      if (s === 429 && h.realign) h.realign(st, res.json || {}, rtt);
      this.fails++;
      const wait = TIMING.BACKOFF[Math.min(this.fails - 1, TIMING.BACKOFF.length - 1)];
      this.backoffUntil = this.clock.now() + wait;
      if (h.error) h.error(st, s, detailOf(res));
      this._schedule(wait);
    }

    // 連線狀態：最後一次成功的回應距今多久
    link(now) {
      if (!this.streams.some((s) => !s.stopped && (s.heartbeat || this.outbox.pending(s.key).length))) return "idle";
      const ref = this.lastOk != null ? this.lastOk : this.firstTry;
      if (ref == null) return "ok";
      const age = now - ref;
      return age < TIMING.LINK_SLOW ? "ok" : age < TIMING.LINK_DOWN ? "slow" : "down";
    }
  }

  // ---------------------------------------------------------------- 收音的狀態機
  class Recorder {
    // o = {env, store, getToken(force) → Promise<string>}
    // env = {clock:{now, wall, setTimeout, clearTimeout}, fetch, AbortController?, random(n), visible(),
    //        capture:{start(opts, sink) → session}, wakeLock?, locks?, uaVer, label}
    constructor(o) {
      this.env = o.env;
      this.clock = o.env.clock;
      this.getToken = o.getToken || (() => Promise.resolve(""));
      this.outbox = new Outbox(o.store || null, { clock: this.clock });
      this.outbox.onchange = () => { this._statusSoon(); this._emit(); };
      this.uploader = new Uploader({
        fetch: o.env.fetch, clock: this.clock, outbox: this.outbox, AbortController: o.env.AbortController,
        token: (force) => this._token(force),
        hooks: {
          confirm: (st, j) => this._confirm(st, j),
          response: (st, j, rtt) => this._onResponse(st, j, rtt),
          fatal: (st, status, detail, forGood) => this._onFatal(st, status, detail, forGood),
          refused: (st, status, j) => this._endRefused(st, status, j),
          error: () => this._emit(),
          realign: (st, j, rtt) => this._onRealign(st, j, rtt),
          hole: (st, from) => this._fillHole(st, from),
        },
      });
      this.listeners = [];
      this.st = { state: "idle", error: "", message: "", device: "", ext_in_use: false, wake_lock: false, level_db: -100 };
      this.agc = true;
      this.extMic = false;         // 「外接麥克風」：用接在手機上的麥克風，不換回內建的
      this.tokenCache = null;
      this.tapped = false;         // 這個頁面有人按過「開始會議」或「繼續收音」（重新整理之後接回的還沒有）
      this.refused = new Map();    // 電腦不收的先前串流（那場刪掉了、不是這台電腦的）：串流鍵 → 電腦的說明
      this.lockHeld = false;
      this.lockP = null;
      this.session = null;
      this.sessReady = false;
      this.sessGesture = false;
      this.capturing = false;
      this.autoTried = false;
      this.hiddenFlag = false;
      this.stopping = false;       // 正在停收音（暫停、結束、中斷都要先把 worklet 裡的聲音要回來）
      this.idleWaiters = [];       // 等停完才做的（停的期間按的暫停、結束，電腦來的指令）
      this.draining = false;
      this.stalled = false;        // 上一段是「畫面開著卻 3 秒沒有聲音」停的：按繼續收音時重建 AudioContext
      this.retryVisible = false;   // 在背景時停的：回到前景自己試一次重開
      this.lastStatusAt = -1e12;
      this.statusTimer = null;
      this.tickTimer = null;
      this.lastLevelEmit = -1e12;
      this.lastLink = "idle";
      this.lastRefSave = -1e12;
      this.lastIdbRetry = -1e12;
      this.persisted = null;       // navigator.storage.persist() 的結果（Safari 會不會自動清掉這個網站存的錄音）
      this.initP = null;
      this._resetStream();
      if (this.env.wakeLock) this.env.wakeLock.onchange = (held) => this._set({ wake_lock: !!held });
    }

    _resetStream() {
      // 電腦給的指令編號每個串流各自從 c1 開始：換串流（下一場、重新接回）就清掉，不然第二場的指令會被當成做過了
      this.handled = [];
      this.ackPending = [];
      this.key = null;
      this.streamId = null;
      this.meetingId = null;
      this.t0 = null;
      this.live = false;           // 電腦已經收下這個串流（開始會議的回應到了，或重新接上）
      this.seq = 0;
      this.epoch = 0;
      this.epochUsed = false;      // 這個 epoch 編號已經用在聲音或事件上（下一次開始收音要加一）
      this.epochOpen = false;
      this.epochStart = 0;
      this.epochSamples = 0;
      this.openMono = 0;
      this.firstLen = 0;
      this.minLag = 0;
      this.lastEnd = 0;
      this.ref = null;             // 伺服器最近回的 s_now：{s, mono（收到時的單調時鐘；重新載入後是 null）, wall}
      this.pendingOpen = null;     // 下一個 epoch 怎麼開始：{kind: "start"|"resume"|"interrupt", reason}
      this.acceptAudio = false;
      this.endWritten = false;
      this.mstate = "idle";
      this.recBuf = new Int16Array(REC_SAMPLES);
      this.recLen = 0;
      this.recS = 0;
      this.held = null;
      this.heldAt = 0;
      this.heldHidden = false;
      this.heldTimer = null;
      this.lastBlockAt = 0;
      this.watchFrom = 0;
      this.resumeTried = false;
      this.zeroMs = 0;
      this.retryVisible = false;
      this.pcRestarted = false;    // 電腦的程式重新啟動過：這場照錄、照送（補傳），但電腦不會再即時辨識
    }

    // ------------------------------------------------ 給 UI 的狀態
    on(fn) {
      this.listeners.push(fn);
      return () => { this.listeners = this.listeners.filter((f) => f !== fn); };
    }

    getState() {
      const all = this.outbox.unsentSamples() / SR;
      const refused = this._refusedSamples() / SR;
      const unsent = all - refused;   // 還會送的（電腦不收的另外算：不會自動補送，也不是「還沒送到」）
      const idbOk = this.outbox.idbOk;
      let warning = "";
      if (!idbOk && this.outbox.idbError) {
        const full = this.outbox.quota;
        if (all > 0) warning = full ? MSG.idbFull(Math.ceil(all)) : MSG.idbFail(Math.ceil(all));
        else if (this.outbox.loadFailed) warning = MSG.IDB_LOAD_FAIL;
        else if (full) warning = MSG.IDB_FULL_DONE;
        else if (this.outbox.everOk) warning = MSG.IDB_DONE;
      }
      return {
        state: this.st.state,
        link: this.uploader.link(this.clock.now()),
        unsent_sec: Math.round(unsent * 10) / 10,
        unsent_level: unsentLevel(unsent),
        level_db: this.st.level_db,
        device: this.st.device,
        wake_lock: this.st.wake_lock,
        idb_ok: idbOk,
        idb_warning: warning,
        agc: this.agc,
        ext_mic: this.extMic,
        ext_in_use: !!this.st.ext_in_use,
        mic_ready: !!this.sessReady,   // 這一次的麥克風開好了（device、ext_in_use 是這一次的）
        error: this.st.error,
        message: this.st.message,
        meeting_id: this.meetingId,
        stream_key: this.key,
        refused_sec: Math.round(refused * 10) / 10,
        refused_detail: this._refusedDetail(),
        pc_restarted: !!(this.pcRestarted && this.key && !this.endWritten),
        persisted: this.persisted,
      };
    }

    // 電腦不收的先前串流：還留在手機上的錄音（樣本數）、電腦的說明（第一個）
    _refusedSamples() {
      let n = 0;
      for (const k of this.refused.keys()) if (this.outbox.has(k)) n += this.outbox.unsentSamples(k);
      return n;
    }

    _refusedDetail() {
      for (const [k, d] of this.refused) if (this.outbox.has(k)) return d;
      return "";
    }

    // 電腦不收的先前錄音（那場刪掉了、不是這台電腦開的）：使用者在畫面上確認之後才從手機刪掉。回傳刪了幾個串流
    discardRefused() {
      let n = 0;
      for (const k of Array.from(this.refused.keys())) {
        this.refused.delete(k);
        if (!this.outbox.has(k)) continue;
        if (k === this.key) {
          if (!this.endWritten) continue;   // 還在錄的不刪
          this._detachCurrent();
        }
        this.uploader.remove(k);
        this.outbox.removeStream(k);
        n++;
      }
      this._releaseIfNoMeeting();
      this._emit();
      return n;
    }

    _emit() {
      if (!this.listeners.length) return;
      const snap = this.getState();
      for (const fn of this.listeners.slice()) {
        try { fn(snap); } catch (e) { /* UI 的錯不影響收音 */ }
      }
    }

    _set(patch) {
      let statusChange = false;
      for (const k of Object.keys(patch)) {
        if (this.st[k] === patch[k]) continue;
        if (k === "state" || k === "device" || k === "wake_lock") statusChange = true;
        this.st[k] = patch[k];
      }
      if (statusChange) this._statusSoon();
      this._emit();
    }

    // ------------------------------------------------ 開始
    // 一定要在使用者按下去的事件裡「同步」呼叫：先開麥克風、AudioContext、螢幕常亮，之後才有 await
    startMeeting(params) {
      params = Object.assign({}, params || {});
      const s = this.st.state;
      if (!(s === "idle" || s === "ended")) return Promise.reject(new Error("現在不能開始會議（" + s + "）"));
      if (this.key && (this.endWritten || !this.live)) this._detachCurrent();
      if (params.agc != null) this.agc = !!params.agc;
      if (params.extMic != null) this.extMic = !!params.extMic;
      this.tapped = true;
      const sess = this._openCapture(true);
      this._wake();
      this._persist();
      const lockP = this._lock();
      this._set({ state: "starting", message: MSG.MIC_WAIT, error: "" });
      return this._startFlow(params, sess, lockP);
    }

    async _startFlow(params, sess, lockP) {
      await this.init();
      if (this.key && this.live && !this.endWritten) {   // 頁面剛載入、接回了上次還沒結束的會議：不開新的一場
        if (this.session === sess) this._closeCapture();
        throw new Error("上次的會議還沒結束，請按「繼續收音」或先結束");
      }
      // init 期間接回了已經按結束、還沒送完的舊串流（_adopt 把它當成這個頁面的那一場）：改在背景送完。
      // 不然它送完時會把狀態改成已結束、放掉螢幕常亮和鎖，這一場就在沒有螢幕常亮、沒有鎖的情況下錄
      if (this.key && this.endWritten) {
        this._detachCurrent();
        this._set({ state: "starting", message: MSG.MIC_WAIT, error: "" });
        this._wake();
      }
      // 要開新的一場：照這次按下時的勾選（_adopt 可能換成舊串流的）
      if (params.agc != null) this.agc = !!params.agc;
      if (params.extMic != null) this.extMic = !!params.extMic;
      if (!(await lockP) || !(await this._lock())) {   // 鎖可能在接回時被放掉了：再要一次
        this._closeCapture();
        this._releaseWake();
        this._set({ state: "other_tab", message: "", error: MSG.OTHER_TAB });
        throw new Error(MSG.OTHER_TAB);
      }
      let info;
      try {
        info = await sess.ready;
      } catch (e) {
        this._closeCapture();
        this._releaseWake();
        this._releaseLockIfIdle();
        this._set({ state: "idle", message: "", error: captureError(e) });
        throw e;
      }
      this._set(Object.assign({ message: MSG.LOADING }, info && info.label ? { device: info.label, ext_in_use: !!info.external } : {}));
      // 上次開始到一半（回應掉了）的串流：用同一個 stream_id 重送，電腦會回同一場
      let meta = null;
      for (const x of this.outbox.streams.values()) {
        if (x.meta.state === "starting" && x.meta.stream_id && this.clock.wall() - (x.meta.created || 0) < 10 * 60e3) meta = x.meta;
      }
      const reused = !!meta;
      if (!meta) {
        const id = base64url(this.env.random(16));
        meta = {
          key: streamKey(id), stream_id: id, meeting_id: null, t0: null, label: params.label || this.env.label || "",
          agc: this.agc, ext_mic: this.extMic, created: this.clock.wall(), state: "starting", nextSeq: 0, epoch: 0, epochUsed: false, lastEnd: 0,
        };
        this.outbox.addStream(meta);
      } else {
        this.outbox.setMeta(meta.key, { agc: this.agc, ext_mic: this.extMic });   // 重新整理後接回時照這次的選擇開麥克風
      }
      const rest = Object.assign({}, params);
      delete rest.agc;
      delete rest.extMic;   // 只有手機自己用：不送到電腦
      delete rest.label;
      const body = Object.assign(rest, {
        sources: ["room"],
        room: { stream_id: meta.stream_id, label: meta.label, agc: this.agc, codec: 0 },
      });
      let j, retried;
      try {
        ({ j, retried } = await this._startRequest(body));
      } catch (e) {
        if (this.session === sess) this._closeCapture();
        this._releaseWake();
        if (e && e.refused) this.outbox.removeStream(meta.key);
        this._releaseLockIfIdle();
        this._set({ state: "idle", message: "", error: MSG.START_FAIL + (e && e.refused ? errText(e) : netText(errText(e))) });
        throw e;
      }
      const now = this.clock.now();
      this._resetStream();
      this.key = meta.key;
      this.streamId = meta.stream_id;
      this.meetingId = j.meeting_id == null ? null : j.meeting_id;
      this.t0 = j.t0 == null ? null : j.t0;
      this.ref = { s: Number(j.s_now) || 0, mono: now, wall: this.clock.wall() };
      // epoch 0 從回應到的那一刻開始：第一次回應 s_now 是 0；回應掉了重送時，電腦回的是現在的位置（不是 0）。
      // net：重送過（或接著上次開始到一半的）才是網路造成的，前面沒錄到的那段寫網路中斷
      this.pendingOpen = { kind: "start", s: clampU32(j.s_now), net: !!(retried || reused) };
      this.acceptAudio = true;
      this.live = true;
      this.mstate = "recording";
      this.watchFrom = now;
      this.lastBlockAt = now;
      this.outbox.setMeta(this.key, {
        meeting_id: this.meetingId, t0: this.t0, state: "recording", ref_s: this.ref.s, ref_wall: this.ref.wall,
      });
      this.uploader.add({ key: this.key, streamId: this.streamId, sendFrom: 0, current: true, heartbeat: true });
      this._set({ state: "recording", message: "", error: "" });
      this._startTick();
      return { meeting_id: this.meetingId, stream_key: this.key };
    }

    // 回傳 {j: 電腦的回應, retried: 送過不只一次（前一次失敗、逾時或電腦還在開始）}
    async _startRequest(body) {
      const deadline = this.clock.now() + TIMING.START_TIMEOUT;
      let attempt = 0;
      let refreshed = false;
      let retried = false;
      for (;;) {
        let r;
        let tok = null;
        try { tok = await this._token(false); } catch (e) { r = { status: 0, json: null, error: errText(e) }; }
        if (!r) {
          // 每次最多等 15 秒：回應卡住（半開的連線）時也會再送一次。重送是安全的：電腦還在開始時回 409 starting
          // （每 1 秒再問），開好了用同一個 stream_id 回同一場
          const left = Math.min(TIMING.REQUEST_TIMEOUT, Math.max(1000, deadline - this.clock.now()));
          r = await httpCall(this.env.fetch, this._AC(), this.clock, "/api/live/start", {
            method: "POST", cache: "no-store", credentials: "same-origin",
            headers: { "X-Token": tok || "", "Content-Type": "application/json" },
            body: JSON.stringify(body),
          }, left);
        }
        if (r.status === 401 && !refreshed) {
          refreshed = true;
          try { await this._token(true); } catch (e) { /* 下一輪照一般的失敗處理 */ }
          continue;
        }
        if (r.status >= 200 && r.status < 300 && r.json && typeof r.json === "object") return { j: r.json, retried: retried };
        // 同一個 stream_id 重送時電腦還在載入辨識模型（上一個回應掉了）：409 加 starting，是暫時的，等一下再問
        const busy = r.status === 409 && r.json && r.json.starting === true;
        if (r.status >= 400 && r.status < 500 && !busy) {
          const e = new Error(detailOf(r));
          e.refused = true;
          e.status = r.status;
          throw e;
        }
        if (this.clock.now() >= deadline) throw new Error(r.error || detailOf(r));
        retried = true;
        await this._sleep(busy ? TIMING.START_POLL : TIMING.BACKOFF[Math.min(attempt++, TIMING.BACKOFF.length - 1)]);
      }
    }

    _AC() {
      if (this.env.AbortController !== undefined) return this.env.AbortController;
      return typeof AbortController !== "undefined" ? AbortController : null;
    }

    _sleep(ms) { return new Promise((r) => this.clock.setTimeout(r, ms)); }

    // UI 給的 getToken 是一個 fetch：卡住（半開的連線）也不能讓上傳、開始會議、接回一直等，逾時就丟錯
    async _token(force) {
      if (!force && this.tokenCache) return this.tokenCache;
      const t = await withTimeout(this.clock, Promise.resolve().then(() => this.getToken(!!force)),
        TIMING.TOKEN_TIMEOUT, "拿不到通行碼（逾時）");
      this.tokenCache = t;
      return t;
    }

    // ------------------------------------------------ 重新整理之後接回
    init() {
      if (!this.initP) this.initP = this._init();
      return this.initP;
    }

    async _init() {
      this._prefetch();
      await this.outbox.init();
      this._emit();
      // 新的先接：連不上電腦時只能照手機自己記的接回一場，要接最近開的那一場（IndexedDB 是照串流鍵排的，等於隨機）
      const streams = Array.from(this.outbox.streams.values()).map((s) => s.meta).sort((a, b) => (b.created || 0) - (a.created || 0));
      if (!streams.length) {
        if (this.env.locks && this.env.locks.othersHold && (await this.env.locks.othersHold())) {
          this._set({ state: "other_tab", error: MSG.OTHER_TAB });
        }
        return;
      }
      if (!(await this._lock())) {
        this._set({ state: "other_tab", error: MSG.OTHER_TAB });
        return;
      }
      for (const meta of streams) {
        try { await this._reattach(meta); } catch (e) { /* 下一個串流照樣接 */ }
      }
      if (!this.key) this._releaseLockIfIdle();   // 只剩已經送完的：不佔著鎖，別的分頁才能錄
      this._startTick();
      this._emit();
    }

    // 其他分頁收音結束後，這個分頁可以再試一次
    async recheck() {
      if (this.st.state !== "other_tab") return false;
      this.initP = null;
      this._set({ state: "idle", error: "" });
      this.outbox.streams.clear();   // 這個分頁沒錄過：記憶體裡只是 IndexedDB 的副本，重新讀
      this.refused.clear();
      await this.init();
      return this.st.state !== "other_tab";
    }

    async _roomState(streamId) {
      let refreshed = false;
      for (;;) {
        let tok;
        try { tok = await this._token(refreshed); } catch (e) { return { status: 0, json: null, error: errText(e) }; }
        const r = await httpCall(this.env.fetch, this._AC(), this.clock, "/api/room/state", {
          method: "GET", cache: "no-store", credentials: "same-origin",
          headers: { "X-Token": tok || "", "X-Stream": streamId },
        }, TIMING.REQUEST_TIMEOUT);
        if (r.status === 401 && !refreshed) { refreshed = true; continue; }
        return r;
      }
    }

    async _reattach(meta) {
      const key = meta.key;
      if (!meta.stream_id) { this.outbox.removeStream(key); return; }
      const r = await this._roomState(meta.stream_id);
      const j = r.status >= 200 && r.status < 300 && r.json ? r.json : null;
      // 上次離線接回後寫的紀錄還沒確認過序號：先照電腦的 next_seq 改號，再照 durable_seq 刪（順序反了會刪掉新錄的）
      if (j && Number.isInteger(j.next_seq) && meta.hold) this._settleHold(key, j.next_seq);
      if (j && Number.isInteger(j.durable_seq) && j.durable_seq >= 0) this.outbox.ack(key, j.durable_seq);
      const holdFrom = () => (meta.hold ? meta.hold.seq : null);
      if (j) {
        if (meta.refused) this.outbox.setMeta(key, { refused: null });   // 連得上就照電腦這次的回答（還是不收的話，上傳時會再記一次）
        if (j.current && j.state !== "ended" && !this.key) { this._adopt(meta, j); return; }
        this._endOld(key, j);
        if (!this.outbox.pending(key).length) { this.outbox.removeStream(key); return; }
        const from = Number.isInteger(j.next_seq) ? j.next_seq : (Number.isInteger(j.durable_seq) ? j.durable_seq + 1 : 0);
        this.uploader.add({ key: key, streamId: meta.stream_id, sendFrom: Math.max(0, from), current: false, holdFrom: holdFrom() });
        return;
      }
      const pending = this.outbox.pending(key).length;
      if (r.status === 403 || r.status === 404 || r.status === 409) {   // 電腦不認得這個串流了：資料留著、不送（使用者可以刪）
        if (!pending) this.outbox.removeStream(key);
        else this._markRefused(key, detailOf(r), refusedForGood(r));
        this._emit();
        return;
      }
      // 連不上電腦（離線），但電腦先前說過不收這個串流：不接回來錄（新的錄音會全部送不進去）
      if (meta.refused) {
        if (!pending) this.outbox.removeStream(key);
        else this.refused.set(key, meta.refused);
        this._emit();
        return;
      }
      // 連不上電腦（離線）：照手機自己記的狀態接回，照錄、照存，連上後補送
      if ((meta.state === "recording" || meta.state === "paused" || meta.state === "ended") && !this.key) { this._adopt(meta, null); return; }
      if (!pending) { if (meta.state === "starting") this.outbox.removeStream(key); return; }
      const first = this.outbox.pending(key)[0].seq;
      this.uploader.add({ key: key, streamId: meta.stream_id, sendFrom: first, current: false, holdFrom: holdFrom() });
    }

    _adopt(meta, j) {
      this._resetStream();
      const now = this.clock.now();
      const recs = this.outbox.pending(meta.key);
      const maxSeq = recs.length ? recs[recs.length - 1].seq : -1;
      this.key = meta.key;
      this.streamId = meta.stream_id;
      // 重新整理後接回：照開始時的選擇開麥克風（原音、外接麥克風），不是頁面剛載入的預設值。
      // 已經按了結束的不會再開麥克風：不動（使用者可能正要用新的勾選開下一場）
      if (meta.state !== "ended") {
        if (typeof meta.agc === "boolean") this.agc = meta.agc;
        this.extMic = !!meta.ext_mic;
      }
      this.meetingId = j && j.meeting_id != null ? j.meeting_id : meta.meeting_id;
      this.t0 = j && j.t0 != null ? j.t0 : meta.t0;
      this.seq = Math.max(maxSeq + 1, meta.nextSeq || 0);
      this.epoch = meta.epoch || 0;
      this.epochUsed = !!meta.epochUsed;
      this.lastEnd = meta.lastEnd || 0;
      if (j) this.ref = { s: Number(j.s_now) || 0, mono: now, wall: this.clock.wall() };
      else this.ref = meta.ref_s != null && meta.ref_wall != null ? { s: meta.ref_s, mono: null, wall: meta.ref_wall } : null;
      // 手機記的序號、epoch 可能比電腦舊：IndexedDB 中途失效（之後只放記憶體，meta 沒再更新），或送出之後還沒寫進
      // IndexedDB 頁面就被關掉。照舊的編號寫，電腦會當成重送丟掉、還回確認，手機就刪了（悄悄掉音）。
      // 連得上：照電腦的 next_seq 往後跳，epoch 換成電腦沒看過的。連不上：之後寫的先不送，等電腦回 next_seq 再整批改號。
      const hold = { seq: this.seq, epoch: this.epoch };
      if (j && Number.isInteger(j.next_seq)) this._settleHold(this.key, j.next_seq, hold);
      else if (!meta.hold) this.outbox.setMeta(this.key, { hold: hold });
      const m = this.outbox.meta(this.key) || meta;
      const holdFrom = m.hold ? m.hold.seq : null;
      this.live = true;
      this.mstate = meta.state === "starting" ? "recording" : meta.state;
      const from = j && Number.isInteger(j.next_seq) ? j.next_seq : (recs.length ? recs[0].seq : this.seq);
      if (meta.state === "ended") {
        this.endWritten = true;
        this.uploader.add({ key: this.key, streamId: this.streamId, sendFrom: from, current: true, heartbeat: false, holdFrom: holdFrom });
        this._set({ state: "ending", message: MSG.ENDING, error: "" });
        this._wake();
        this._checkDone();
        return;
      }
      this.uploader.add({ key: this.key, streamId: this.streamId, sendFrom: from, current: true, heartbeat: true, holdFrom: holdFrom });
      if (meta.state === "paused") {
        this.pendingOpen = { kind: "resume" };
        this._set({ state: "paused", message: "", error: "" });
      } else {
        this.pendingOpen = { kind: "interrupt", reason: REASON.UNLOADED };
        this._set({ state: "needs_tap", message: MSG.RELOADED, error: "" });
      }
    }

    // 先前的串流（電腦那邊那場已經不是進行中：程式重啟過、按了仍要結束）：手機沒寫過「結束」就補一筆，送完了電腦才知道
    // 這支手機上沒有要補傳的了（清掉「等手機補傳」）。序號接在手機還沒送的和電腦收到的之後（不照手機記的 nextSeq：
    // 中間沒有紀錄的話電腦會一直要那幾筆）；電腦已經有「結束」（手機記的狀態是舊的）時，電腦回 409，
    // next_seq 正好是這筆：當作送到了（_endRefused）
    _endOld(key, j) {
      const meta = this.outbox.meta(key);
      if (!meta || meta.state === "ended" || key === this.key || !j || (j.state !== "late" && j.state !== "ended")) return false;
      const recs = this.outbox.pending(key);
      const got = Number.isInteger(j.next_seq) ? j.next_seq : (meta.nextSeq || 0);
      const seq = Math.max(recs.length ? recs[recs.length - 1].seq + 1 : 0, got);
      const epoch = meta.epoch || 0;
      const s = clampU32(meta.lastEnd || 0);
      const bytes = packRecord({ type: TYPE.END, seq: seq, epoch: epoch, s: s });
      this.outbox.add(key, { seq: seq, type: TYPE.END, epoch: epoch, s: s, n: 0, bytes: bytes }, { nextSeq: seq + 1, state: "ended", autoEnd: seq });
      this.uploader.kick();
      return true;
    }

    _endRefused(st, status, j) {
      const meta = this.outbox.meta(st.key);
      if (status !== 409 || st.key === this.key || !meta || !Number.isInteger(meta.autoEnd) || !j || j.next_seq !== meta.autoEnd) return false;
      if (!Number.isInteger(j.durable_seq) || j.durable_seq < meta.autoEnd - 1) return "wait";   // 前面的還沒確認寫進硬碟
      this.outbox.ack(st.key, meta.autoEnd);
      return true;
    }

    _detachCurrent() {
      const up = this.key ? this.uploader.get(this.key) : null;
      if (up) { up.current = false; up.heartbeat = false; }
      this._resetStream();
    }

    // 電腦回了 next_seq（N）：手機照自己記的編號寫的紀錄（seq ≥ h.seq）如果和電腦已經有的重疊，整批往後改號，
    // epoch 也換成電腦沒看過的（每個 epoch 至少一筆紀錄，所以電腦看過的 epoch 不會超過 N）。h 預設是 meta 裡存的
    _settleHold(key, N, h) {
      const meta = this.outbox.meta(key);
      const up = this.uploader.get(key);
      if (up) up.holdFrom = null;
      if (!meta) return;
      h = h || meta.hold;
      if (!h) return;
      const delta = N - h.seq;
      if (delta <= 0) {
        if (meta.hold) this.outbox.setMeta(key, { hold: null });
        return;
      }
      const eDelta = Math.max(0, N + 1 - (h.epoch || 0));
      const cur = key === this.key;
      if (cur) { this.seq += delta; this.epoch += eDelta; }
      const patch = cur
        ? { hold: null, nextSeq: this.seq, epoch: this.epoch, epochUsed: this.epochUsed }
        : { hold: null, nextSeq: (meta.nextSeq || 0) + delta, epoch: (meta.epoch || 0) + eDelta };
      this.outbox.renumber(key, h.seq, delta, h.epoch || 0, eDelta, patch);
    }

    // 上傳的回應（2xx），在照 durable_seq 刪之前
    _confirm(st, j) {
      if (!Number.isInteger(j.next_seq)) return;
      if (st.holdFrom != null) { this._settleHold(st.key, j.next_seq); return; }
      if (st.key === this.key && j.next_seq > this.seq) {
        // 電腦有這支手機沒編過的序號（照理不會發生）：之後的編號跳過去，至少接下來錄的不會被當成重送丟掉
        this.seq = j.next_seq;
        this.epoch = Math.max(this.epoch, j.next_seq + 1);
        this.epochUsed = true;
        this.outbox.setMeta(this.key, { nextSeq: this.seq, epoch: this.epoch, epochUsed: true });
      }
    }

    // ------------------------------------------------ 收音（麥克風 → worklet → 0.1 秒一塊）
    // 先抓好收音程式（rec-worklet.js）：之後離線時換新的 AudioContext 也載得到。不等它、失敗了下次再抓
    _prefetch() {
      const c = this.env.capture;
      if (!c || typeof c.prefetch !== "function") return;
      try { const p = c.prefetch(); if (p && typeof p.catch === "function") p.catch(() => {}); } catch (e) { /* 下次再抓 */ }
    }

    _openCapture(gesture) {
      this._closeCapture();
      let sess = null;
      const sink = {
        block: (b) => { if (this.session === sess) this._onBlock(b); },
        event: (kind, info) => { if (this.session === sess) this._onCaptureEvent(kind, info); },
      };
      try {
        // fresh：上一段是 AudioContext 顯示 running 卻不出聲音停的（WebKit 263627），按下去時換一個新的
        sess = this.env.capture.start({ agc: this.agc, ext: this.extMic, gesture: !!gesture, fresh: !!gesture && this.stalled }, sink);
      } catch (e) {
        sess = {
          ready: Promise.reject(e), stop() {}, flush() { return Promise.resolve(); },
          resumeContext() {}, ctxState() { return "closed"; },
        };
      }
      sess.ready.catch(() => {});
      if (gesture) this._prefetch();   // 麥克風、AudioContext 已經在這個事件裡開了：順便補抓（頁面載入時離線的話）
      this.session = sess;
      this.sessReady = false;
      this.sessGesture = !!gesture;
      this.capturing = true;
      const now = this.clock.now();
      this.lastBlockAt = now;
      this.watchFrom = now;
      this.resumeTried = false;
      this.zeroMs = 0;
      sess.ready.then((info) => {
        if (this.session !== sess) return;
        this.sessReady = true;
        this.watchFrom = this.clock.now();
        this._set(info && info.label ? { device: info.label, ext_in_use: !!info.external } : {});   // 沒有名稱也要通知畫面：開好了
      }, (e) => {
        if (this.session !== sess) return;
        this._captureFailed(e);
      });
      return sess;
    }

    _closeCapture() {
      const s = this.session;
      this.session = null;
      this.sessReady = false;
      this.capturing = false;
      this.st.level_db = -100;
      if (s) { try { s.stop(); } catch (e) { /* 已經停了 */ } }
    }

    _captureFailed(e) {
      if (this.st.state !== "recording" && this.st.state !== "interrupted") return;   // 開始會議時的失敗由 _startFlow 處理
      this._closeCapture();
      this._set({ state: "needs_tap", message: MSG.NEEDS_TAP, error: captureError(e) });
    }

    // 麥克風的問題（靜音、換裝置）；畫面看不到時 iOS 本來就會把音軌靜音，那是「切到背景或鎖定螢幕」
    _micReason() { return this.hiddenFlag || !this.env.visible() ? REASON.HIDDEN : REASON.MIC; }

    _onCaptureEvent(kind, info) {
      if (kind === "device") { this._set({ device: String(info || "") }); return; }
      if (this.st.state !== "recording" && this.st.state !== "interrupted") return;
      if (kind === "muted" || kind === "ended") { this._interrupt(this._micReason()); return; }
      if (kind === "ctxstate" && info !== "running" && this.session && this.env.visible()) this.session.resumeContext();
    }

    _onBlock(b) {
      if (!b || !b.pcm || !b.pcm.length) return;
      const now = this.clock.now();
      this.lastBlockAt = now;
      this.resumeTried = false;
      this.stalled = false;
      const wasHidden = this.hiddenFlag;   // 這段停頓中間畫面被蓋住過：原因寫 1
      if (this.env.visible()) this.hiddenFlag = false;
      const lv = levelDb(b.rms);
      this.st.level_db = lv;
      if (now - this.lastLevelEmit >= TIMING.LEVEL_EMIT) { this.lastLevelEmit = now; this._emit(); }
      this.zeroMs = b.zero ? this.zeroMs + b.pcm.length / 16 : 0;
      const st = this.st.state;
      if (!this.acceptAudio || !(st === "recording" || st === "interrupted" || this.draining)) return;   // 開始會議的回應還沒到：不錄
      if (st === "interrupted") this._set({ state: "recording", message: "" });   // 自己恢復了
      if (this.held) {
        this.held.push(b);
        if (this._heldLag(now) - this.minLag <= RESYNC_SAMPLES / 2) this._settleHeld();
      } else if (this.epochOpen) {
        const lag = (now - this.openMono) * 16 + this.firstLen - (this.epochSamples + b.pcm.length);
        if (lag - this.minLag > RESYNC_SAMPLES) {
          this.held = [b];
          this.heldAt = now;
          this.heldHidden = wasHidden;
          this.heldTimer = this.clock.setTimeout(() => { this.heldTimer = null; this._settleHeld(); }, TIMING.PROBATION);
        } else {
          this.minLag = Math.min(this.minLag + b.pcm.length * 0.001, lag);   // 基準慢慢跟上兩個時鐘的漂移
          this._append(b.pcm);
        }
      } else {
        this._openEpoch(b.pcm.length, now);
        this._append(b.pcm);
      }
      if (this.zeroMs > TIMING.ZERO_MS) this._interrupt(this._micReason());
    }

    _heldLag(now) {
      let h = 0;
      for (const x of this.held) h += x.pcm.length;
      return (now - this.openMono) * 16 + this.firstLen - (this.epochSamples + h);
    }

    // 聲音停過又回來：如果補上來的量跟得上經過的時間，是主執行緒忙（照常接上）；跟不上就是真的漏了一段，開新的 epoch
    _settleHeld() {
      if (!this.held) return;
      if (this.heldTimer != null) { this.clock.clearTimeout(this.heldTimer); this.heldTimer = null; }
      const lag = this._heldLag(this.clock.now());
      const blocks = this.held;
      this.held = null;
      if (lag - this.minLag <= RESYNC_SAMPLES / 2) {
        for (const b of blocks) this._append(b.pcm);
        return;
      }
      this._closeEpochAudio();
      if (!this.pendingOpen) this.pendingOpen = { kind: "interrupt", reason: this.heldHidden ? REASON.HIDDEN : REASON.INTERRUPTED };
      this._openEpoch(blocks[0].pcm.length, this.heldAt);
      for (const b of blocks) this._append(b.pcm);
    }

    // 估計伺服器現在的樣本位置：最近一次的 s_now + 之後經過的時間（單調時鐘；裝置睡過時改用牆上時間）
    _estimate(atMono) {
      const ref = this.ref;
      if (!ref) return this.lastEnd;
      const now = this.clock.now();
      const at = atMono == null ? now : atMono;
      const wallEl = this.clock.wall() - (now - at) - ref.wall;
      let el;
      if (ref.mono == null) el = wallEl;
      else {
        el = at - ref.mono;
        if (wallEl > el + TIMING.WALL_TRUST && wallEl < 12 * 3600e3) el = wallEl;
      }
      return clampU32(ref.s + el * 16);   // el 可以是負的：基準比要估的時間點還新（觀察期間收到回應）
    }

    _posNow() {
      if (this.epochOpen) return this.epochStart + this.epochSamples;
      return Math.max(this.lastEnd, this._estimate());
    }

    _openEpoch(firstLen, at) {
      const po = this.pendingOpen || { kind: "interrupt", reason: REASON.OTHER };
      if (this.epochUsed) this.epoch++;
      let s;
      if (po.kind === "start" && !this.epochUsed && this.epoch === 0) {
        // 會議開始：從開始會議的回應帶的 s_now（第一次是 0；回應掉了重送時是電腦現在的位置）。
        // 第一塊本來就在回應後 0.1 秒內到；晚了 0.5 秒以上（收音卡住）才照經過的時間往後放
        const base = po.s || 0;
        const est = this._estimate(at) - firstLen;
        s = est - base > RESYNC_SAMPLES / 2 ? est : base;
      } else {
        s = Math.max(this.lastEnd, this._estimate(at) - firstLen);
      }
      this.epochOpen = true;
      this.epochStart = s;
      this.epochSamples = 0;
      this.openMono = at;
      this.firstLen = firstLen;
      this.minLag = 0;
      this.recS = s;
      this.recLen = 0;
      this.pendingOpen = null;
      this.mstate = "recording";
      if (po.kind === "resume") this._add({ type: TYPE.RESUME, s: s, reason: REASON.NONE });
      else if (po.kind === "interrupt") this._add({ type: TYPE.INTERRUPT, s: s, reason: po.reason || REASON.OTHER });
      // 開始會議的回應掉了、重送才接上（電腦已經在走）：前面沒錄到的那段，逐字稿寫網路中斷（不是原因不明）。
      // 第一次就拿到回應的不寫（s_now 只是幾乎是 0，網路沒有問題）
      else if (po.kind === "start" && s > 0 && po.net) this._add({ type: TYPE.INTERRUPT, s: s, reason: REASON.NETWORK });
      this.epochUsed = true;
    }

    _append(pcm) {
      let off = 0;
      while (off < pcm.length) {
        const take = Math.min(REC_SAMPLES - this.recLen, pcm.length - off);
        this.recBuf.set(pcm.subarray(off, off + take), this.recLen);
        this.recLen += take;
        off += take;
        this.epochSamples += take;
        if (this.recLen === REC_SAMPLES) this._emitAudio();
      }
      if (this.autoTried && this.epochSamples > 10 * SR) this.autoTried = false;
    }

    _emitAudio() {
      if (!this.recLen) return;
      const pcm = this.recBuf.slice(0, this.recLen);
      const s = this.recS;
      this.recS += this.recLen;
      this.recLen = 0;
      this.lastEnd = this.recS;
      this._add({ type: TYPE.AUDIO, s: s, pcm: pcm });
    }

    _closeEpochAudio() {
      if (!this.epochOpen) return;
      this._emitAudio();
      this.lastEnd = this.epochStart + this.epochSamples;
      this.epochOpen = false;
    }

    // 寫一筆紀錄：記憶體 + IndexedDB（同一個 transaction 更新串流的 meta），然後叫上傳
    _add(r) {
      if (!this.key || !this.outbox.has(this.key)) return null;
      const seq = this.seq++;
      const rec = Object.assign({}, r, { seq: seq, epoch: r.epoch == null ? this.epoch : r.epoch, s: clampU32(r.s) });
      const bytes = packRecord(rec);
      const n = rec.type === TYPE.AUDIO ? rec.pcm.length : bytes.length - HEADER_BYTES;
      if (rec.type !== TYPE.MARK && rec.type !== TYPE.STATUS) this.epochUsed = true;
      this.outbox.add(this.key, { seq: seq, type: rec.type, epoch: rec.epoch, s: rec.s, n: n, bytes: bytes }, {
        nextSeq: this.seq, epoch: this.epoch, epochUsed: this.epochUsed, lastEnd: this.lastEnd, state: this.mstate,
      });
      this.uploader.kick();
      return seq;
    }

    // ------------------------------------------------ 暫停、繼續、★、結束
    // 停收音（暫停、結束、中斷）同時只有一個在做；做到一半按的暫停、結束、電腦的指令等它做完再做，不會悄悄沒做
    _idle() { return this.stopping ? new Promise((r) => this.idleWaiters.push(r)) : Promise.resolve(); }

    _stopDone() {
      this.stopping = false;
      const w = this.idleWaiters;
      this.idleWaiters = [];
      for (const f of w) f();
    }

    async pause() {
      if (!this.key) return false;
      if (this.stopping) { await this._idle(); return this.pause(); }
      if (!ACTIVE.has(this.st.state) || this.st.state === "paused") return false;
      this.stopping = true;
      try {
        if (this.session) await this._drain();
        const s = this.epochOpen ? this.epochStart + this.epochSamples : Math.max(this.lastEnd, this._estimate());
        this._closeEpochAudio();
        this._closeCapture();
        this.retryVisible = false;
        this.mstate = "paused";
        // 收音停了（請按繼續收音、重新整理過）之後才按暫停：先寫中斷的原因，停掉到暫停之間的那段逐字稿才寫得出為什麼沒錄到
        const po = this.pendingOpen;
        if (po && po.kind === "interrupt") {
          if (this.epochUsed) this.epoch++;
          this._add({ type: TYPE.INTERRUPT, s: s, reason: po.reason || REASON.OTHER });
        }
        this._add({ type: TYPE.PAUSE, s: s });
        this.pendingOpen = { kind: "resume" };
        this._set({ state: "paused", message: "", error: "" });
        return true;
      } finally {
        this._stopDone();
      }
    }

    // 「繼續收音」按鈕：一定要在使用者按下去的事件裡同步呼叫
    tapResume() {
      if (!this.key || !(this.st.state === "paused" || this.st.state === "interrupted" || this.st.state === "needs_tap")) return false;
      if (this.stopping) return false;
      this.tapped = true;
      this.autoTried = false;
      this.retryVisible = false;
      this._restart(true);
      return true;
    }

    // 電腦或平板按「繼續」：沒有使用者操作，iOS 可能不讓開麥克風，開不了就顯示大按鈕。
    // 重新整理之後接回的（這個頁面還沒有人按過）、或畫面看不到時：不自己開麥克風，請拿著手機的人按「繼續收音」
    resume() {
      if (!this.key || !(this.st.state === "paused" || this.st.state === "interrupted" || this.st.state === "needs_tap")) return false;
      if (this.stopping) return false;
      if (!this.tapped || !this.env.visible()) {
        this.retryVisible = false;
        if (!this.session) this._set({ state: "needs_tap", message: MSG.REMOTE_RESUME, error: "" });
        return true;
      }
      this.autoTried = true;
      this.retryVisible = false;
      this._restart(false);
      return true;
    }

    _restart(gesture, during) {
      const sess = this._openCapture(gesture);
      this.sessGesture = !!gesture;
      if (gesture) this._wake();
      this.acceptAudio = true;
      this._set({ state: during || "recording", message: during === "interrupted" ? MSG.RECOVERING : "", error: "" });
      sess.ready.then(() => {
        if (this.session !== sess) return;
        if (!gesture && sess.ctxState() !== "running") sess.resumeContext();
      }, () => {});
    }

    mark(note) {
      if (!this.key || this.endWritten || !ACTIVE.has(this.st.state)) return false;
      const bytes = truncUtf8(utf8(note == null ? "" : String(note)), LIMITS.MARK_BYTES);
      return this._add({ type: TYPE.MARK, s: this._posNow(), payload: bytes }) != null;
    }

    async end() {
      if (!this.key || this.endWritten) return false;
      if (this.stopping) { await this._idle(); return this.end(); }
      if (!ACTIVE.has(this.st.state)) return false;
      this.stopping = true;
      this.st.state = "ending";            // 畫面馬上換；狀態紀錄等一下和結束一起寫
      this.st.message = MSG.ENDING;
      this._emit();
      try {
        if (this.session) {
          this.draining = true;
          try { await this._drain(); } finally { this.draining = false; }
        }
        const s = this.epochOpen ? this.epochStart + this.epochSamples : Math.max(this.lastEnd, this._estimate());
        this._closeEpochAudio();
        this._closeCapture();
        this._status();                    // 最後一筆狀態（帶著指令的確認）在結束之前
        this.mstate = "ended";
        this._add({ type: TYPE.END, s: s });
        this.endWritten = true;
        this.retryVisible = false;
        const up = this.uploader.get(this.key);
        if (up) up.heartbeat = false;
        // 螢幕常亮留到「已結束」：還有沒送完的時候螢幕自動鎖定，Safari 會停掉這個頁面，錄音就卡在手機上
        this._emit();
        this._checkDone();
        return true;
      } finally {
        this._stopDone();
      }
    }

    // 停收音前：把 worklet 裡還沒滿 0.1 秒的部分要回來
    async _drain() {
      const sess = this.session;
      this._settleHeld();
      try {
        await Promise.race([
          Promise.resolve(sess.flush()),
          new Promise((r) => this.clock.setTimeout(r, TIMING.FLUSH_TIMEOUT + 50)),
        ]);
      } catch (e) { /* 拿不回來就算了 */ }
      this._settleHeld();
    }

    // 收音停了：這個 epoch 收尾；先自己試一次重開（不用使用者操作），不行就顯示「繼續收音」
    async _interrupt(reason) {
      const live = () => this.st.state === "recording" || this.st.state === "interrupted";
      if (!live() || this.stopping) return;
      this.stopping = true;
      try {
        if (this.session) await this._drain();
        if (!live()) return;
        this._closeEpochAudio();
        this._closeCapture();
        if (!this.pendingOpen) this.pendingOpen = { kind: "interrupt", reason: reason };
        this.acceptAudio = false;
        if (!this.autoTried && this.env.visible()) {
          this.autoTried = true;
          this._restart(false, "interrupted");
        } else {
          this.retryVisible = !this.env.visible();   // 在背景停的（鎖螢幕、切 App）：回到前景先自己試一次
          this._set({ state: "needs_tap", message: MSG.NEEDS_TAP });
        }
      } finally {
        this._stopDone();
      }
    }

    // ------------------------------------------------ 電腦來的指令（上傳的回應，或 /ws 的 {type:'room_cmd'}）
    handleCommand(c) {
      // /ws 推來的是 {type, meeting_id, cmd:{id, kind}}：會議編號在外層，要帶進來比對（不然別場的暫停、繼續也會照做）
      if (c && c.type === "room_cmd") {
        const inner = c.cmd && typeof c.cmd === "object" ? c.cmd : {};
        c = Object.assign({}, inner, inner.meeting_id == null && c.meeting_id != null ? { meeting_id: c.meeting_id } : {});
      }
      if (!c || c.id == null || !c.kind) return false;
      if (c.meeting_id != null && this.meetingId != null && c.meeting_id !== this.meetingId) return false;
      if (!this.key || !this.live) return false;
      if (this.handled.indexOf(c.id) >= 0) return false;
      this.handled.push(c.id);
      if (this.handled.length > 100) this.handled.splice(0, this.handled.length - 100);
      const kind = c.kind, id = c.id;
      const run = () => {
        this.ackPending.push(id);   // 真的要做的時候才回報收到（停的那一筆狀態紀錄要帶著它）
        let p = null;
        if (kind === "pause") p = this.pause();
        else if (kind === "resume") p = this.resume();
        else if (kind === "stop") p = this.end();
        Promise.resolve(p).then(() => this._statusSoon(), () => this._statusSoon());
      };
      // 正在停收音（中斷、暫停、結束的收尾，最多約 0.35 秒）：等它做完再做，不然回報收到了、其實沒做（手機還在錄）
      if (this.stopping) this._idle().then(run);
      else run();
      return true;
    }

    // ------------------------------------------------ 手機狀態紀錄
    _statusDoc() {
      const doc = {
        state: this.st.state,
        level_db: this.st.level_db,
        unsent_sec: Math.round(this.outbox.unsentSamples(this.key) / SR * 10) / 10,
        device: String(this.st.device || "").slice(0, 120),
        wake_lock: !!this.st.wake_lock,
        agc: !!this.agc,
        idb_ok: !!this.outbox.idbOk,
        cmd_ack: this.ackPending.slice(-20),
        ua_ver: String(this.env.uaVer || "").slice(0, 60),
      };
      return doc;
    }

    _status() {
      if (!this.key || !this.live || this.endWritten) return;
      if (this.statusTimer != null) { this.clock.clearTimeout(this.statusTimer); this.statusTimer = null; }
      const bytes = truncUtf8(utf8(JSON.stringify(this._statusDoc())), LIMITS.STATUS_BYTES);
      this.lastStatusAt = this.clock.now();
      if (this._add({ type: TYPE.STATUS, s: this._posNow(), payload: bytes }) != null) this.ackPending = [];
    }

    _statusSoon() {
      if (!this.key || !this.live || this.endWritten) return;
      const wait = this.lastStatusAt + TIMING.STATUS_MIN_GAP - this.clock.now();
      if (wait <= 0) { this._status(); return; }
      if (this.statusTimer == null) this.statusTimer = this.clock.setTimeout(() => { this.statusTimer = null; this._status(); }, wait);
    }

    // ------------------------------------------------ 上傳的回應
    _onResponse(st, j, rtt) {
      if (st.key === this.key) {
        if (j.s_now != null && Number.isFinite(Number(j.s_now))) this._takeRef(Number(j.s_now), rtt);
        if (j.cmd) this.handleCommand(j.cmd);
        const live = ACTIVE.has(this.st.state) && !this.endWritten;
        if (j.state === "late" && j.why === "restarted") {
          // 電腦的程式重新啟動過（不是電腦按了停止）：不自己結束。照錄、照送進那一場（電腦存起來，之後補做辨識），
          // 畫面上說清楚，要不要結束、開新的一場由拿手機的人決定
          if (live && !this.pcRestarted) { this.pcRestarted = true; this._emit(); }
        } else if ((j.state === "ended" || j.state === "late") && live) this._remoteEnded();
      } else this._endOld(st.key, j);
      this._checkDone();
      this._emit();
    }

    _onRealign(st, j, rtt) {
      if (st.key === this.key && j && j.s_now != null && Number.isFinite(Number(j.s_now))) this._takeRef(Number(j.s_now), rtt, true);
    }

    _takeRef(sNow, rtt, force) {
      const now = this.clock.now();
      const cand = { s: sNow, mono: now, wall: this.clock.wall() };
      // 回應走了很久的話，它帶的 s_now 已經舊了：只有比現在的估計還晚才採用
      if (force || !this.ref || rtt == null || rtt <= 2000 || sNow >= this._estimate()) this.ref = cand;
      if (now - this.lastRefSave >= TIMING.REF_SAVE) {
        this.lastRefSave = now;
        this.outbox.setMeta(this.key, { ref_s: this.ref.s, ref_wall: this.ref.wall });
      }
    }

    // 電腦要的 seq（from）手機已經沒有了、但有後面的：from 到下一筆之前補上缺號，電腦才會往下收。
    // 最後一筆是「中斷（網頁重新整理或關閉）」，epoch 和位置照下一筆：逐字稿那一段寫「沒有錄到」和原因；
    // 前面的是空的手機狀態（不影響時間軸）。不見的那段錄音找不回來，至少之後錄的都送得到
    _fillHole(st, from) {
      const recs = this.outbox.pending(st.key);
      let next = null;
      for (const r of recs) {
        if (r.seq === from) return false;
        if (r.seq > from) { next = r; break; }
      }
      if (!next) return false;
      const fill = [];
      for (let q = from; q < next.seq; q++) {
        const r = q === next.seq - 1
          ? { type: TYPE.INTERRUPT, seq: q, epoch: next.epoch, s: next.s, reason: REASON.UNLOADED }
          : { type: TYPE.STATUS, seq: q, epoch: next.epoch, s: next.s, payload: utf8("{}") };
        const bytes = packRecord(r);
        fill.push({ seq: q, type: r.type, epoch: r.epoch, s: r.s, n: bytes.length - HEADER_BYTES, bytes: bytes });
      }
      this.outbox.insert(st.key, fill);
      return true;
    }

    // 開始會議時（使用者剛按下）請瀏覽器不要自動清掉這個網站存的資料（還沒送到電腦的錄音在 IndexedDB 裡）。
    // Safari 不一定答應（通常要加到主畫面才會）：做不到也照常錄，結果記在狀態裡
    _persist() {
      const sto = this.env.storage;
      if (!sto || typeof sto.persist !== "function") return;
      let p;
      try { p = sto.persist(); } catch (e) { return; }
      Promise.resolve(p).then((ok) => { this.persisted = !!ok; this._emit(); }, () => {});
    }

    async _remoteEnded() {
      const ok = await this.end();
      if (ok) this._set({ message: MSG.REMOTE_ENDED });
    }

    // 電腦不收這個串流了：也記進 meta，重新整理時連不上電腦才知道不能接回這一場（只記收音程式自己拒收的）
    _markRefused(key, detail, forGood) {
      this.refused.set(key, detail);
      if (forGood && this.outbox.has(key)) this.outbox.setMeta(key, { refused: detail || "電腦不收這段錄音" });
    }

    _onFatal(st, status, detail, forGood) {
      this._markRefused(st.key, detail, forGood);
      if (st.key === this.key) {
        this._closeCapture();
        this._releaseWake();
        this.acceptAudio = false;
        this.endWritten = true;
        st.heartbeat = false;
        this._set({ state: "ended", message: "", error: detail });
        this._releaseLockIfIdle();
      } else {
        this._releaseIfNoMeeting();   // 背景的先前串流被拒收：沒在錄就放掉鎖（不然別的分頁一直只能看）
        this._emit();
      }
    }

    // 送完了：結束中的串流變成「已結束」，先前的串流從手機刪掉
    _checkDone() {
      for (const up of this.uploader.streams.slice()) {
        if (this.outbox.pending(up.key).length) continue;
        if (up.key === this.key) {
          if (this.endWritten && this.st.state === "ending") {
            this.uploader.remove(up.key);
            this.outbox.removeStream(up.key);
            this._releaseWake();
            this._set({ state: "ended", message: this.st.message === MSG.REMOTE_ENDED ? MSG.REMOTE_ENDED : MSG.ENDED });
            this._releaseLockIfIdle();
          }
        } else if (!up.stopped) {
          this.uploader.remove(up.key);
          this.outbox.removeStream(up.key);
        }
      }
      this._releaseIfNoMeeting();
    }

    // 這個頁面沒有在錄（也沒有正在開始新的一場）時放掉鎖。正在開始（還沒有 key）時不放：背景的舊串流送完、
    // 被電腦拒收、或使用者刪掉先前的錄音，都不能把這一場的鎖放掉（開始失敗時 _startFlow 自己會放）
    _releaseIfNoMeeting() {
      if ((!this.key && this.st.state !== "starting") || this.st.state === "ended") this._releaseLockIfIdle();
    }

    // ------------------------------------------------ 看門狗、定時狀態
    _startTick() {
      if (this.tickTimer == null) this.tickTimer = this.clock.setTimeout(() => { this.tickTimer = null; this._tick(); }, TIMING.TICK);
    }

    _tick() {
      const now = this.clock.now();
      const st = this.st.state;
      if ((st === "recording" || st === "interrupted") && this.session && !this.stopping && this.env.visible()) {
        const since = now - Math.max(this.lastBlockAt, this.watchFrom);
        if (this.sessReady) {
          if (since > TIMING.STALL_INTERRUPT) {
            this.stalled = true;   // 下次按「繼續收音」換一個新的 AudioContext
            this._interrupt(this.hiddenFlag ? REASON.HIDDEN : REASON.INTERRUPTED);
          } else if (since > TIMING.STALL_RESUME && !this.resumeTried) {
            this.resumeTried = true;
            this.session.resumeContext(true);   // true：顯示 running 卻停著時先 suspend 再 resume
          }
        } else if (!this.sessGesture && since > TIMING.READY_TIMEOUT) {
          // 沒有使用者操作時開麥克風一直沒有結果（iOS 在等使用者）：改成顯示「繼續收音」
          this.autoTried = true;
          this._interrupt(this.hiddenFlag ? REASON.HIDDEN : REASON.INTERRUPTED);
        }
      }
      if (this.key && this.live && !this.endWritten && now - this.lastStatusAt >= TIMING.STATUS_EVERY) this._status();
      if (!this.outbox.idbOk && now - this.lastIdbRetry >= TIMING.IDB_RETRY) {   // 手機暫存寫入失敗過：定時再試
        this.lastIdbRetry = now;
        this.outbox.retry().then((ok) => { if (ok) { this._statusSoon(); this._emit(); } }, () => {});
      }
      const link = this.uploader.link(now);
      if (link !== this.lastLink) { this.lastLink = link; this._emit(); }
      if ((this.key && this.st.state !== "ended") || this.uploader.streams.some((s) => !s.stopped)) this._startTick();
    }

    // 瀏覽器事件（browserEnv 接上）：hidden、visible、pagehide、online、devicechange
    lifecycle(kind, info) {
      if (kind === "hidden") {
        this.hiddenFlag = true;
        this._statusSoon();
      } else if (kind === "visible") {
        this.watchFrom = this.clock.now();
        if (this.session) this.session.resumeContext();
        const s = this.st.state;
        // 結束中也要螢幕常亮：還沒送完的要送完
        if (this.key && ((ACTIVE.has(s) && !this.endWritten) || s === "ending") && !this.st.wake_lock) this._wake();
        // 在背景時停的（鎖螢幕、切 App，iOS 把音軌靜音）：回到前景先自己試一次，不行（5 秒沒結果）才要使用者按
        if (this.retryVisible && s === "needs_tap" && !this.session && !this.stopping && this.key && !this.endWritten) {
          this.retryVisible = false;
          this.autoTried = true;
          this._restart(false, "interrupted");
        }
        this.uploader.kick(true);
        this._statusSoon();
      } else if (kind === "pagehide") {
        if (this.epochOpen) this._emitAudio();   // 還沒滿 0.5 秒的先寫下（不一定來得及進 IndexedDB）
      } else if (kind === "online") {
        this.uploader.kick(true);
      } else if (kind === "device") {
        this._set({ device: String(info || "") });
      }
    }

    // ------------------------------------------------ 螢幕常亮、同一支手機只有一個分頁收音
    _wake() {
      const w = this.env.wakeLock;
      if (!w) return;
      let p;
      try { p = w.request(); } catch (e) { p = Promise.resolve(false); }
      Promise.resolve(p).then((ok) => this._set({ wake_lock: !!ok }), () => this._set({ wake_lock: false }));
    }

    _releaseWake() {
      const w = this.env.wakeLock;
      if (w) { try { w.release(); } catch (e) { /* 沒拿到 */ } }
      if (this.st.wake_lock) this._set({ wake_lock: false });
    }

    _lock() {
      if (this.lockHeld) return Promise.resolve(true);
      if (this.lockP) return this.lockP;   // 同時要兩次（開始會議和接回）只問一次，不然第二次會被自己擋掉
      const L = this.env.locks;
      if (!L) { this.lockHeld = true; return Promise.resolve(true); }
      let p;
      try { p = L.acquire(); } catch (e) { p = Promise.resolve(true); }
      this.lockP = Promise.resolve(p).then((ok) => { this.lockP = null; this.lockHeld = !!ok; return !!ok; },
        () => { this.lockP = null; this.lockHeld = true; return true; });
      return this.lockP;
    }

    _releaseLockIfIdle() {
      if (!this.lockHeld || this.uploader.streams.some((s) => !s.stopped)) return;
      if (this.env.locks) { try { this.env.locks.release(); } catch (e) { /* 已經放掉 */ } }
      this.lockHeld = false;
    }

    destroy() {
      this._closeCapture();
      this.uploader.stop();
      for (const t of [this.tickTimer, this.statusTimer, this.heldTimer]) if (t != null) this.clock.clearTimeout(t);
      this.tickTimer = this.statusTimer = this.heldTimer = null;
      this.listeners = [];
    }
  }

  // ---------------------------------------------------------------- 瀏覽器（Safari 16.4+）
  const EXTERNAL_RE = /airpods|bluetooth|藍牙|headset|headphone|耳機|beats|hands-?free|buds|usb|carplay/i;
  const BUILTIN_RE = /iphone|ipad|built-?in|內建|内建|內置|内置|internal|default|預設/i;
  function isExternalInput(label) { return EXTERNAL_RE.test(String(label || "")); }
  function isBuiltInInput(label) { const l = String(label || ""); return !EXTERNAL_RE.test(l) && BUILTIN_RE.test(l); }
  function chooseInput(inputs) {
    for (const d of inputs || []) if (d && d.kind !== "audiooutput" && isBuiltInInput(d.label)) return d;
    return null;
  }
  // 勾「外接麥克風」時：不是內建的才算，只能看 iOS 給的名稱判斷。名稱看得出是有線、USB、麥克風
  // （無線領夾麥克風的接收器插在手機上，多半是這種）的優先＝2；藍牙耳機（通話模式、音質較差）和
  // 看不出來的外接裝置（藍牙耳機常常只有型號，例如 WH-1000XM4）＝1；內建或沒有名稱＝0
  const WIRELESS_RE = /airpods|bluetooth|藍牙|蓝牙|beats|hands-?free|buds/i;
  const WIRED_RE = /usb|codec|lightning|wired|有線|有线|\brx\b|receiver|接收器|wireless (go|pro|mic)|\blav(alier)?\b|領夾|领夹|microphone|麥克風|麦克风|マイク|마이크|\bmic\b|\bdji|\brode|hollyland|\blark|\bboya|saramonic|\bshure\b.*\bmv/i;
  function externalScore(label) {
    const l = String(label || "");
    if (!l || isBuiltInInput(l)) return 0;
    if (WIRELESS_RE.test(l)) return 1;
    return WIRED_RE.test(l) ? 2 : 1;
  }
  function chooseExternal(inputs) {
    let best = null, score = 0;
    for (const d of inputs || []) {
      if (!d || d.kind === "audiooutput") continue;
      const sc = externalScore(d.label);
      if (sc > score) { best = d; score = sc; }
    }
    return best;
  }

  function deviceKind(ua, touchPoints) {
    ua = String(ua || "");
    if (/iPad/.test(ua) || (/Macintosh/.test(ua) && touchPoints > 1)) return "iPad";
    if (/iPhone/.test(ua)) return "iPhone";
    if (/Android/.test(ua)) return "Android";
    if (/Macintosh/.test(ua)) return "Mac";
    return "瀏覽器";
  }

  function uaVersion(ua, touchPoints) {
    ua = String(ua || "");
    const os = /OS (\d+)[_.](\d+)/.exec(ua);
    const ver = /Version\/(\d+(?:\.\d+)?)/.exec(ua);
    let s = deviceKind(ua, touchPoints);
    if (os && /iPhone|iPad|iPod/.test(ua)) s += " iOS " + os[1] + "." + os[2];
    if (ver) s += " Safari " + ver[1];
    return s.slice(0, 60);
  }

  function browserCapture(win) {
    const WORKLET = "/rec-worklet.js";
    let ctx = null;
    let mod = null;        // 這個 AudioContext 載入 worklet 的 promise（失敗就清掉，下次再載）
    let frozen = false;    // 看門狗看到 AudioContext 顯示 running、currentTime 卻沒在走
    let blobUrl = null;    // 連得上時先抓好的 rec-worklet.js（Blob 網址）：離線時換新的 AudioContext 也載得到
    let fetching = null;
    const quiet = (p) => { if (p && typeof p.catch === "function") p.catch(() => {}); };
    const closeCtx = (x) => { try { quiet(x.close && x.close()); } catch (e) { /* 已經關了 */ } };
    // 先用 Blob 網址（不用連網）；被擋（瀏覽器不支援、CSP）就照原本的網址載
    const addWorklet = (c) => {
      if (!blobUrl) return c.audioWorklet.addModule(WORKLET);
      let p;
      try { p = Promise.resolve(c.audioWorklet.addModule(blobUrl)); } catch (e) { p = Promise.reject(e); }
      return p.catch(() => c.audioWorklet.addModule(WORKLET));
    };
    return {
      // 連得上的時候（頁面載入、開始會議）抓一次 rec-worklet.js 的內容。只有遠端頁面載入這個檔，它的 CSP 允許 script-src blob:
      prefetch() {
        if (blobUrl) return Promise.resolve(true);
        if (fetching) return fetching;
        if (typeof win.fetch !== "function" || typeof win.Blob !== "function" || !win.URL || typeof win.URL.createObjectURL !== "function") {
          return Promise.resolve(false);
        }
        fetching = (async () => {
          try {
            const r = await win.fetch(WORKLET, { cache: "no-store", credentials: "same-origin" });
            if (!r || !r.ok) return false;
            const src = await r.text();
            if (typeof src !== "string" || src.indexOf("registerProcessor") < 0) return false;
            blobUrl = win.URL.createObjectURL(new win.Blob([src], { type: "text/javascript" }));
            return true;
          } catch (e) {
            return false;   // 離線：下次再抓
          } finally {
            fetching = null;
          }
        })();
        return fetching;
      },
      start(opts, sink) {
        const AC = win.AudioContext || win.webkitAudioContext;
        const md = win.navigator.mediaDevices;
        if (!AC || !md || !md.getUserMedia || !win.AudioWorkletNode) throw new Error("這個瀏覽器不能在網頁上收音");
        // 使用者按下去的當下（同步）：AudioContext 建立並 resume、getUserMedia。
        // 來電之後常卡在 interrupted（WebKit 273511）；顯示 running 卻不出聲音（WebKit 263627）也一樣：按下去時換一個新的。
        // 舊的先留著（也在這裡 resume）：rec-worklet.js 不快取，離線時新的載不到 worklet（也沒有先抓好的）就退回舊的（已經載好）
        let old = null;
        if (ctx && ctx.state !== "closed" && opts.gesture && (ctx.state === "interrupted" || opts.fresh || frozen)) {
          old = { ctx: ctx, mod: mod };
          try { quiet(ctx.resume()); } catch (e) { /* 等一下再看 */ }
          ctx = null;
        }
        if (!ctx || ctx.state === "closed") { ctx = new AC(); mod = null; frozen = false; }
        let c = ctx;
        try { quiet(c.resume()); } catch (e) { /* 等一下再試 */ }
        const audio = { channelCount: 1, echoCancellation: !!opts.agc, noiseSuppression: !!opts.agc, autoGainControl: !!opts.agc };
        const gum = md.getUserMedia({ audio: audio });
        quiet(gum);
        if (!mod) {
          const m0 = addWorklet(c);
          mod = m0;
          m0.catch(() => { if (mod === m0) mod = null; });
        }
        let m = mod;
        let stream = null, src = null, node = null, stopped = false, flushDone = null, lastT = null;
        const stopTracks = (s) => { if (s) s.getTracks().forEach((t) => { try { t.stop(); } catch (e) { /* 已停 */ } }); };
        const dropOld = () => { if (old) { closeCtx(old.ctx); old = null; } };
        const watch = (x) => { x.onstatechange = () => { if (x === c) sink.event("ctxstate", x.state); }; };
        const sess = {
          label: "",
          ctxState: () => c.state,
          // stall：看門狗 1.5 秒沒聲音。顯示 running、currentTime 卻沒走（WebKit 263627）：resume() 沒有用，先 suspend 再 resume
          resumeContext: (stall) => {
            try {
              if (c.state !== "running") { quiet(c.resume()); return; }
              if (stall && typeof c.currentTime === "number" && lastT != null && c.currentTime <= lastT && c.suspend) {
                frozen = true;
                const x = c;
                quiet(Promise.resolve(x.suspend()).then(() => x.resume()));
              }
            } catch (e) { /* 需要使用者操作 */ }
          },
          flush() {
            if (!node || stopped) return Promise.resolve();
            return new Promise((resolve) => {
              const t = win.setTimeout(() => done(), TIMING.FLUSH_TIMEOUT);
              function done() { win.clearTimeout(t); flushDone = null; resolve(); }
              flushDone = done;
              try { node.port.postMessage({ cmd: "flush" }); } catch (e) { done(); }
            });
          },
          stop() {
            stopped = true;
            if (flushDone) flushDone();
            if (node) { node.port.onmessage = null; try { node.disconnect(); } catch (e) { /* 已斷 */ } }
            if (src) { try { src.disconnect(); } catch (e) { /* 已斷 */ } }
            stopTracks(stream);
          },
        };
        watch(c);
        sess.ready = (async () => {
          try {
            stream = await gum;
          } catch (e) {
            dropOld();
            throw e;
          }
          if (stopped) { dropOld(); stopTracks(stream); throw new Error("已停止"); }
          let track = stream.getAudioTracks()[0];
          // 有權限之後才看得到裝置名稱。預設優先用內建麥克風（接著耳機時 iOS 可能預設用耳機的）；
          // 勾了「外接麥克風」就反過來：優先用外接的，找不到才用原本的（多半是內建）
          const want = opts.ext ? (externalScore(track.label) < 2) : !isBuiltInInput(track.label);
          if (want && md.enumerateDevices) {
            let list = [];
            try { list = (await md.enumerateDevices()).filter((d) => d.kind === "audioinput"); } catch (e) { list = []; }
            let pick = opts.ext ? chooseExternal(list) : chooseInput(list);
            if (pick && opts.ext && externalScore(pick.label) <= externalScore(track.label)) pick = null;   // 沒有比較好的就不換
            const cur = track.getSettings ? track.getSettings().deviceId : "";
            if (pick && pick.deviceId && pick.deviceId !== cur && !stopped) {
              try {
                const s2 = await md.getUserMedia({ audio: Object.assign({}, audio, { deviceId: { exact: pick.deviceId } }) });
                stopTracks(stream);
                stream = s2;
                track = s2.getAudioTracks()[0];
              } catch (e) { /* 換不了就用原本的 */ }
            }
          }
          try {
            await m;
          } catch (e) {
            let back = false;
            if (old && old.mod && old.ctx.state !== "closed") {
              try { await old.mod; back = true; } catch (e2) { back = false; }
            }
            if (!back) {
              dropOld();
              stopTracks(stream);
              const err = new Error(MSG.NO_NET_RESTART + "：" + errText(e));
              err.network = true;   // 不是麥克風的問題
              throw err;
            }
            // 退回舊的 AudioContext（worklet 已經載好；剛才也在使用者按下去時 resume 過）
            const bad = c;
            c = old.ctx;
            m = old.mod;
            if (ctx === bad) { ctx = c; mod = m; }
            old = null;
            closeCtx(bad);
            watch(c);
          }
          dropOld();   // 新的可以用：舊的關掉
          if (stopped) { stopTracks(stream); throw new Error("已停止"); }
          src = c.createMediaStreamSource(stream);
          node = new win.AudioWorkletNode(c, "mt-rec", { numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1] });
          node.port.onmessage = (e) => {
            const d = e.data;
            if (!d) return;
            if (d.pcm) { lastT = c.currentTime; frozen = false; sink.block(d); }
            else if (d.flushed && flushDone) flushDone();
          };
          src.connect(node);
          node.connect(c.destination);   // 輸出全是 0；接到 destination，Safari 才會一直呼叫 process
          track.onmute = () => sink.event("muted");
          track.onunmute = () => sink.event("unmuted");
          track.onended = () => sink.event("ended");
          sess.label = track.label || "";
          sess.track = track;
          lastT = c.currentTime;
          sess.resumeContext();
          return { label: sess.label, sampleRate: c.sampleRate, external: externalScore(sess.label) > 0 };
        })();
        return sess;
      },
    };
  }

  function browserWakeLock(win) {
    const wl = win.navigator.wakeLock;
    if (!wl || typeof wl.request !== "function") return null;
    // 連續要好幾次（開始會議、接回、重新開始）時共用還沒回來的那一次；放掉之後才回來的馬上放掉，不然螢幕會一直亮著
    let sentinel = null, pending = null, wanted = false;
    const api = {
      onchange: null,
      request() {
        wanted = true;
        if (sentinel && !sentinel.released) return Promise.resolve(true);
        if (pending) return pending;
        const p = wl.request("screen").then((s) => {
          if (pending === p) pending = null;
          if (!wanted) { s.release().catch(() => {}); return false; }
          sentinel = s;
          s.addEventListener("release", () => { if (sentinel === s) sentinel = null; if (api.onchange) api.onchange(false); });
          return true;
        }, () => { if (pending === p) pending = null; return false; });
        pending = p;
        return p;
      },
      release() { wanted = false; const s = sentinel; sentinel = null; if (s) s.release().catch(() => {}); },
    };
    return api;
  }

  function browserLocks(win) {
    const L = win.navigator.locks;
    if (!L || typeof L.request !== "function") return null;   // 沒有 Web Locks：不擋（只能靠使用者別開兩個分頁）
    let release = null;
    let pending = null;
    return {
      acquire() {
        if (release) return Promise.resolve(true);
        if (pending) return pending;
        const p = new Promise((resolve) => {
          L.request("mt-recorder", { ifAvailable: true }, (lock) => {
            if (!lock) { resolve(false); return null; }
            resolve(true);
            return new Promise((r) => { release = r; });   // 收音期間一直拿著，release() 才放
          }).catch(() => resolve(true));
        });
        pending = p;
        p.then(() => { if (pending === p) pending = null; });
        return p;
      },
      release() { const r = release; release = null; if (r) r(); },
      othersHold: typeof L.query === "function" ? async () => {
        try {
          const q = await L.query();
          return !release && (q.held || []).some((l) => l.name === "mt-recorder");
        } catch (e) { return false; }
      } : null,
    };
  }

  function browserEnv(win) {
    const nav = win.navigator;
    const perf = win.performance;
    const env = {
      clock: {
        now: () => perf.now(),
        wall: () => Date.now(),
        setTimeout: (f, ms) => win.setTimeout(f, ms),
        clearTimeout: (t) => win.clearTimeout(t),
      },
      fetch: (url, init) => win.fetch(url, init),
      AbortController: win.AbortController || null,
      random: (n) => win.crypto.getRandomValues(new Uint8Array(n)),
      visible: () => win.document.visibilityState !== "hidden",
      capture: browserCapture(win),
      wakeLock: browserWakeLock(win),
      locks: browserLocks(win),
      storage: nav.storage && typeof nav.storage.persist === "function" ? nav.storage : null,
      uaVer: uaVersion(nav.userAgent, nav.maxTouchPoints),
      label: deviceKind(nav.userAgent, nav.maxTouchPoints),
      // 把頁面的事件接到 recorder
      listen(rec) {
        const doc = win.document;
        doc.addEventListener("visibilitychange", () => rec.lifecycle(doc.visibilityState === "hidden" ? "hidden" : "visible"));
        win.addEventListener("pagehide", () => rec.lifecycle("pagehide"));
        win.addEventListener("pageshow", () => rec.lifecycle("visible"));
        win.addEventListener("online", () => rec.lifecycle("online"));
        const md = nav.mediaDevices;
        if (md && md.addEventListener) {
          md.addEventListener("devicechange", async () => {
            const sess = rec.session;
            if (!sess || !sess.track || !md.enumerateDevices) return;
            let ext = "";
            const label = sess.track.label || "";
            try {
              const list = await md.enumerateDevices();
              // 勾了「外接麥克風」：只提示比現在用的更適合的外接麥克風（接好之後暫停再繼續就會換過去）
              const e = rec.extMic ? chooseExternal(list.filter((d) => d.kind === "audioinput"))
                : list.find((d) => d.kind === "audioinput" && isExternalInput(d.label));
              ext = e && (!rec.extMic || externalScore(e.label) > externalScore(label)) ? e.label : "";
            } catch (e) { ext = ""; }
            rec.lifecycle("device", ext && ext !== label ? label + "（偵測到 " + ext + "）" : label);
          });
        }
      },
    };
    return env;
  }

  // UI 用這個：const rec = MTRecorder.create({getToken: async (force) => 通行碼}); rec.on(render); rec.init();
  // opts.texts：換掉畫面上的話（公司版的頁面用）；沒給就是手機的說法
  function create(opts) {
    opts = opts || {};
    if (opts.texts) {
      for (const key of Object.keys(opts.texts)) {
        if (!Object.prototype.hasOwnProperty.call(MSG_DEFAULT, key) || typeof opts.texts[key] !== typeof MSG_DEFAULT[key]) {
          throw new Error("texts：不認得的訊息 " + key);
        }
      }
      MSG = Object.freeze(Object.assign({}, MSG_DEFAULT, opts.texts));
    } else MSG = MSG_DEFAULT;
    const win = opts.window || (typeof window !== "undefined" ? window : null);
    if (!win) throw new Error("沒有 window");
    const env = Object.assign(browserEnv(win), opts.env || {});
    const store = win.indexedDB && win.IDBKeyRange ? new IDBStore(win.indexedDB, win.IDBKeyRange) : null;
    const rec = new Recorder({ env: env, store: store, getToken: opts.getToken });
    if (env.listen) env.listen(rec);
    return rec;
  }

  return {
    SR, BLOCK_SAMPLES, REC_SAMPLES, HEADER_BYTES, TYPE, REASON, LIMITS, TIMING, STATES, MSG: MSG_DEFAULT,
    UNSENT_YELLOW_SEC, UNSENT_RED_SEC, RESYNC_SAMPLES,
    utf8, truncUtf8, base64url, streamKey, levelDb, unsentLevel, captureError,
    pcmToBytes, packRaw, packRecord, parseRecords, concatBytes,
    IDBStore, Outbox, Uploader, Recorder, httpCall,
    chooseInput, chooseExternal, externalScore, isBuiltInInput, isExternalInput, uaVersion, deviceKind,
    browserCapture, browserWakeLock, browserLocks, browserEnv, create,
  };
});
