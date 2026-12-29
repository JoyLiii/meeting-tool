"""資料儲存：每場會議一個 SQLite 檔，只追加。

所有讀寫都經過同一條執行緒，寫入提交之後才回傳，呼叫端因此可以遵守「先存檔再顯示」。
"""
from __future__ import annotations

import json
import os
import queue
import sqlite3
import threading
from concurrent.futures import Future
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCHEMA_VERSION = 10  # 2：segments 加上 final_t（這句定稿時的會議時間）；3：加上翻譯；4：加上重複檢查；5：加上手動提問；6：加上釘選檔案；7：加上專案資料夾；8：加上重點彙整；9：加上畫面截圖；10：加上會後摘要

DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audio_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, path TEXT NOT NULL,
    t_start REAL NOT NULL, t_end REAL NOT NULL, transcribed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS segments (
    seg_id INTEGER PRIMARY KEY, source TEXT NOT NULL, t_start REAL NOT NULL, t_end REAL NOT NULL,
    text TEXT NOT NULL, cut_reason TEXT, kind TEXT NOT NULL DEFAULT 'final', dup_of INTEGER, final_t REAL);
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, round_t REAL NOT NULL, input_hash TEXT NOT NULL,
    prompt_version TEXT NOT NULL, model TEXT NOT NULL, input TEXT NOT NULL, output TEXT,
    status TEXT NOT NULL, latency_ms INTEGER, usage TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS llm_calls_hash ON llm_calls (input_hash);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT, call_id INTEGER NOT NULL, block TEXT NOT NULL, text TEXT NOT NULL,
    kind TEXT, source_seg INTEGER, source_t REAL, project_ref TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS translations (seg_id INTEGER PRIMARY KEY, text TEXT NOT NULL, call_id INTEGER);
CREATE TABLE IF NOT EXISTS translate_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL, prompt_version TEXT NOT NULL, model TEXT NOT NULL, input TEXT NOT NULL,
    output TEXT, status TEXT NOT NULL, latency_ms INTEGER, usage TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dedup_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, call_id INTEGER NOT NULL, input_hash TEXT NOT NULL, prompt_version TEXT NOT NULL,
    model TEXT NOT NULL, input TEXT NOT NULL, output TEXT, status TEXT NOT NULL, dropped INTEGER NOT NULL,
    latency_ms INTEGER, usage TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ask_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, action_id INTEGER NOT NULL, t REAL, input_hash TEXT NOT NULL,
    prompt_version TEXT NOT NULL, model TEXT NOT NULL, input TEXT NOT NULL, output TEXT, status TEXT NOT NULL,
    latency_ms INTEGER, usage TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, sha TEXT NOT NULL, text TEXT NOT NULL,
    lines INTEGER NOT NULL, tokens INTEGER NOT NULL, redacted TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS project_data (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS recap_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL, t_start REAL NOT NULL, t_end REAL NOT NULL, input_hash TEXT NOT NULL,
    prompt_version TEXT NOT NULL, model TEXT NOT NULL, input TEXT NOT NULL, output TEXT, status TEXT NOT NULL,
    latency_ms INTEGER, usage TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS recaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT, call_id INTEGER NOT NULL, t REAL, t_start REAL NOT NULL, t_end REAL NOT NULL,
    source_seg INTEGER, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS screenshots (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'shot', t REAL NOT NULL, after_round REAL NOT NULL,
    path TEXT NOT NULL DEFAULT '', sha TEXT NOT NULL DEFAULT '', width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0, bytes INTEGER NOT NULL DEFAULT 0, media_type TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS user_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL, kind TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS summary_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, start_action_id INTEGER, input_hash TEXT NOT NULL,
    prompt_version TEXT NOT NULL, model TEXT NOT NULL, request TEXT NOT NULL, input TEXT NOT NULL, output TEXT,
    status TEXT NOT NULL, origin TEXT NOT NULL DEFAULT 'claude', latency_ms INTEGER, usage TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS summary_calls_hash ON summary_calls (input_hash);
CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT, call_id INTEGER NOT NULL, input_hash TEXT NOT NULL,
    data TEXT NOT NULL, dropped TEXT NOT NULL, created_at TEXT NOT NULL);
"""

SEG_COLS = ("seg_id", "source", "t_start", "t_end", "text", "cut_reason", "kind", "dup_of", "final_t")
# 畫面截圖：kind 是 shot（截圖，檔案已經寫好）或 off（畫面中斷的記號：暫停、停止擷取、視窗不見、會議結束）。
# after_round 是登記當下「已經組好輸入的最後一輪」：一輪只看得到 after_round 比它早的列，即時和重播才一樣。
SHOT_COLS = ("id", "kind", "t", "after_round", "path", "sha", "width", "height", "bytes", "media_type", "reason")
ITEM_COLS = ("id", "call_id", "block", "text", "kind", "source_seg", "source_t", "project_ref")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path, *, readonly: bool = False, synchronous: str = "NORMAL"):
        """synchronous="FULL"：每次提交都等硬碟同步，整台斷電也不會少（手機收音的會議）。平常用 NORMAL。"""
        if synchronous not in ("NORMAL", "FULL"):
            raise ValueError(f"synchronous 只能是 NORMAL 或 FULL：{synchronous}")
        self.path = Path(path)
        self.readonly = readonly
        self.synchronous = synchronous
        if readonly and not self.path.exists():
            raise FileNotFoundError(self.path)
        self._q: queue.Queue = queue.Queue()
        self._ready: Future = Future()
        self._thread = threading.Thread(target=self._run, name=f"store-{self.path.parent.name}", daemon=True)
        self._thread.start()
        self._ready.result()

    # ---- 執行緒 ----
    def _run(self) -> None:
        try:
            if self.readonly:
                conn = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True)
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(self.path)
                # 每句各自提交。WAL 加 NORMAL 讓提交不必每次等硬碟同步（原本一句約 80 毫秒）；
                # 程式當掉不會掉資料，只有整台電腦斷電時可能少掉最後幾筆，資料庫不會損壞。
                # 手機收音的會議用 FULL：寫進去才回確認，手機收到確認就刪掉那段錄音。
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(f"PRAGMA synchronous={self.synchronous}")
                conn.executescript(DDL)
                if "final_t" not in {r[1] for r in conn.execute("PRAGMA table_info(segments)")}:
                    conn.execute("ALTER TABLE segments ADD COLUMN final_t REAL")  # 版本 1 的檔
                conn.execute("INSERT INTO meta VALUES ('schema_version', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                             (str(SCHEMA_VERSION),))
                conn.execute("INSERT OR IGNORE INTO meta VALUES ('created_at', ?)", (_now(),))
                conn.commit()
            conn.row_factory = sqlite3.Row
        except Exception as e:  # 開檔失敗要讓建構式知道
            self._ready.set_exception(e)
            return
        self._ready.set_result(True)
        while True:
            fn, fut = self._q.get()
            if fn is None:
                conn.close()
                fut.set_result(None)
                return
            try:
                res = fn(conn)
                conn.commit()
                fut.set_result(res)
            except Exception as e:
                conn.rollback()
                fut.set_exception(e)

    def _call(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        fut: Future = Future()
        self._q.put((fn, fut))
        return fut.result()

    def close(self) -> None:
        if self._thread.is_alive():
            fut: Future = Future()
            self._q.put((None, fut))
            fut.result()
            self._thread.join()

    # ---- 寫入 ----
    def set_meta(self, key: str, value: Any) -> None:
        v = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        self._call(lambda c: c.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, v)))

    def add_segment(self, seg: dict) -> None:
        row = (seg["seg_id"], seg["source"], seg["t_start"], seg["t_end"], seg["text"],
               seg.get("cut_reason"), seg.get("kind", "final"), seg.get("dup_of"), seg.get("final_t"))
        self._call(lambda c: c.execute(f"INSERT OR IGNORE INTO segments ({', '.join(SEG_COLS)}) VALUES (?,?,?,?,?,?,?,?,?)", row))

    def set_dup(self, seg_id: int, dup_of: int) -> None:
        """標記重複。只改這個欄位，句子不刪。"""
        self._call(lambda c: c.execute("UPDATE segments SET dup_of = ? WHERE seg_id = ?", (dup_of, seg_id)))

    def add_audio_chunk(self, source: str, path: str, t_start: float, t_end: float) -> int:
        return self._call(lambda c: c.execute(
            "INSERT INTO audio_chunks (source, path, t_start, t_end) VALUES (?,?,?,?)", (source, path, t_start, t_end)).lastrowid)

    def finish_audio_chunk(self, chunk_id: int, t_end: float) -> None:
        self._call(lambda c: c.execute("UPDATE audio_chunks SET t_end = ? WHERE id = ?", (t_end, chunk_id)))

    def mark_transcribed(self, chunk_ids: list[int]) -> None:
        if chunk_ids:
            self._call(lambda c: c.executemany("UPDATE audio_chunks SET transcribed = 1 WHERE id = ?",
                                               [(i,) for i in chunk_ids]))

    def add_llm_call(self, *, round_t: float, input_hash: str, prompt_version: str, model: str, input: dict,
                     output: str | None, status: str, latency_ms: int | None, usage: dict | None) -> int:
        row = (round_t, input_hash, prompt_version, model, json.dumps(input, ensure_ascii=False), output, status,
               latency_ms, json.dumps(usage) if usage is not None else None, _now())
        return self._call(lambda c: c.execute(
            "INSERT INTO llm_calls (round_t, input_hash, prompt_version, model, input, output, status, latency_ms, usage, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)", row).lastrowid)

    def add_items(self, call_id: int, items: list[dict]) -> list[dict]:
        def fn(c: sqlite3.Connection) -> list[dict]:
            out = []
            for it in items:
                cur = c.execute(
                    "INSERT INTO items (call_id, block, text, kind, source_seg, source_t, project_ref) VALUES (?,?,?,?,?,?,?)",
                    (call_id, it["block"], it["text"], it.get("kind"), it.get("source_seg"), it.get("source_t"),
                     it.get("project_ref", "")))
                out.append({"id": cur.lastrowid, "call_id": call_id, "block": it["block"], "text": it["text"],
                            "kind": it.get("kind"), "source_seg": it.get("source_seg"), "source_t": it.get("source_t"),
                            "project_ref": it.get("project_ref", "")})
            return out
        return self._call(fn)

    def add_translate_call(self, *, t: float | None, prompt_version: str, model: str, input: dict, output: str | None,
                           status: str, latency_ms: int | None, usage: dict | None) -> int:
        row = (t, prompt_version, model, json.dumps(input, ensure_ascii=False), output, status, latency_ms,
               json.dumps(usage) if usage is not None else None, _now())
        return self._call(lambda c: c.execute(
            "INSERT INTO translate_calls (t, prompt_version, model, input, output, status, latency_ms, usage, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)", row).lastrowid)

    def add_translations(self, call_id: int | None, pairs: dict[int, str]) -> None:
        if pairs:
            self._call(lambda c: c.executemany("INSERT OR REPLACE INTO translations (seg_id, text, call_id) VALUES (?,?,?)",
                                               [(k, v, call_id) for k, v in pairs.items()]))

    def translations(self) -> dict[int, str]:
        def fn(c: sqlite3.Connection) -> dict[int, str]:
            try:
                return {r["seg_id"]: r["text"] for r in c.execute("SELECT seg_id, text FROM translations")}
            except sqlite3.OperationalError:  # 唯讀開啟的舊會議沒有這張表
                return {}
        return self._call(fn)

    def add_dedup_call(self, *, call_id: int, input_hash: str, prompt_version: str, model: str, input: dict,
                       output: str | None, status: str, dropped: int, latency_ms: int | None, usage: dict | None) -> int:
        row = (call_id, input_hash, prompt_version, model, json.dumps(input, ensure_ascii=False), output, status, dropped,
               latency_ms, json.dumps(usage) if usage is not None else None, _now())
        return self._call(lambda c: c.execute(
            "INSERT INTO dedup_calls (call_id, input_hash, prompt_version, model, input, output, status, dropped, latency_ms,"
            " usage, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)", row).lastrowid)

    def find_dedup_by_hash(self, input_hash: str) -> dict | None:
        """重播用：失敗的那次也照樣找出來，重播時才會一樣照常收下。"""
        def fn(c: sqlite3.Connection) -> dict | None:
            try:
                r = c.execute("SELECT model, output, status, usage FROM dedup_calls WHERE input_hash = ? ORDER BY id LIMIT 1",
                              (input_hash,)).fetchone()
            except sqlite3.OperationalError:  # 唯讀開啟的舊會議沒有這張表
                return None
            return {"model": r["model"], "output": r["output"], "status": r["status"],
                    "usage": json.loads(r["usage"]) if r["usage"] else {}} if r else None
        return self._call(fn)

    def dedup_calls(self) -> list[dict]:
        def fn(c: sqlite3.Connection) -> list[dict]:
            try:
                rows = c.execute("SELECT id, call_id, prompt_version, model, input, output, status, dropped, latency_ms, usage"
                                 " FROM dedup_calls ORDER BY id").fetchall()
            except sqlite3.OperationalError:
                return []
            return [{**dict(r), "input": json.loads(r["input"]), "usage": json.loads(r["usage"]) if r["usage"] else None}
                    for r in rows]
        return self._call(fn)

    def translate_calls(self) -> list[dict]:
        def fn(c: sqlite3.Connection) -> list[dict]:
            out = []
            for r in c.execute("SELECT id, t, prompt_version, model, status, latency_ms, usage FROM translate_calls ORDER BY id"):
                d = dict(r)
                d["usage"] = json.loads(d["usage"]) if d.get("usage") else None
                out.append(d)
            return out
        return self._call(fn)

    def add_action(self, kind: str, payload: dict, t: float | None = None) -> int:
        row = (t, kind, json.dumps(payload, ensure_ascii=False), _now())
        return self._call(lambda c: c.execute(
            "INSERT INTO user_actions (t, kind, payload, created_at) VALUES (?,?,?,?)", row).lastrowid)

    def add_ask_call(self, *, action_id: int, t: float | None, input_hash: str, prompt_version: str, model: str,
                     input: dict, output: str | None, status: str, latency_ms: int | None, usage: dict | None) -> int:
        row = (action_id, t, input_hash, prompt_version, model, json.dumps(input, ensure_ascii=False), output, status,
               latency_ms, json.dumps(usage) if usage is not None else None, _now())
        return self._call(lambda c: c.execute(
            "INSERT INTO ask_calls (action_id, t, input_hash, prompt_version, model, input, output, status, latency_ms, "
            "usage, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)", row).lastrowid)

    # ---- 重點彙整 ----
    def add_recap_call(self, *, t: float | None, t_start: float, t_end: float, input_hash: str, prompt_version: str,
                       model: str, input: dict, output: str | None, status: str, latency_ms: int | None,
                       usage: dict | None) -> int:
        row = (t, t_start, t_end, input_hash, prompt_version, model, json.dumps(input, ensure_ascii=False), output, status,
               latency_ms, json.dumps(usage) if usage is not None else None, _now())
        return self._call(lambda c: c.execute(
            "INSERT INTO recap_calls (t, t_start, t_end, input_hash, prompt_version, model, input, output, status, "
            "latency_ms, usage, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row).lastrowid)

    def add_recaps(self, call_id: int, rows: list[dict]) -> list[dict]:
        """一次呼叫寫出的重點（0 到 2 則）。回傳加上編號的資料，給面板用。"""
        def fn(c: sqlite3.Connection) -> list[dict]:
            out = []
            for r in rows:
                rid = c.execute("INSERT INTO recaps (call_id, t, t_start, t_end, source_seg, text) VALUES (?,?,?,?,?,?)",
                                (call_id, r.get("t"), r["t_start"], r["t_end"], r.get("source_seg"), r["text"])).lastrowid
                out.append({"id": rid, "call_id": call_id, "t": r.get("t"), "t_start": r["t_start"], "t_end": r["t_end"],
                            "source_seg": r.get("source_seg"), "text": r["text"]})
            return out
        return self._call(fn) if rows else []

    def recaps(self) -> list[dict]:
        """所有重點，依講到的時間排。舊的會議沒有這張表就是空的。"""
        try:
            return self._call(lambda c: [dict(r) for r in c.execute(
                "SELECT id, call_id, t, t_start, t_end, source_seg, text FROM recaps ORDER BY t_start, id")])
        except sqlite3.OperationalError:
            return []

    def recap_calls(self) -> list[dict]:
        def fn(c: sqlite3.Connection) -> list[dict]:
            out = []
            for r in c.execute("SELECT * FROM recap_calls ORDER BY id"):
                d = dict(r)
                d["input"] = json.loads(d["input"])
                d["usage"] = json.loads(d["usage"]) if d.get("usage") else None
                out.append(d)
            return out
        try:
            return self._call(fn)
        except sqlite3.OperationalError:
            return []

    # ---- 會後摘要----
    def add_summary_call(self, *, start_action_id: int | None, input_hash: str, prompt_version: str, model: str,
                         request: dict, input: dict, output: str | None, status: str, origin: str = "claude",
                         latency_ms: int | None, usage: dict | None) -> int:
        row = (start_action_id, input_hash, prompt_version, model, json.dumps(request, ensure_ascii=False),
               json.dumps(input, ensure_ascii=False), output, status, origin, latency_ms,
               json.dumps(usage) if usage is not None else None, _now())
        return self._call(lambda c: c.execute(
            "INSERT INTO summary_calls (start_action_id, input_hash, prompt_version, model, request, input, output, status,"
            " origin, latency_ms, usage, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row).lastrowid)

    def add_summary(self, call_id: int, input_hash: str, data: dict, dropped: dict) -> int:
        """程式檢查過、收下的摘要（引用是句子編號，時間由程式算好）。"""
        row = (call_id, input_hash, json.dumps(data, ensure_ascii=False), json.dumps(dropped, ensure_ascii=False), _now())
        return self._call(lambda c: c.execute(
            "INSERT INTO summaries (call_id, input_hash, data, dropped, created_at) VALUES (?,?,?,?,?)", row).lastrowid)

    def summary_calls(self) -> list[dict]:
        """每次會後摘要的呼叫（不論成敗），依先後。唯讀開啟的舊會議沒有這張表就是空的。"""
        def fn(c: sqlite3.Connection) -> list[dict]:
            out = []
            for r in c.execute("SELECT * FROM summary_calls ORDER BY id"):
                d = dict(r)
                d["input"] = json.loads(d["input"])
                d["request"] = json.loads(d["request"])
                d["usage"] = json.loads(d["usage"]) if d.get("usage") else None
                out.append(d)
            return out
        try:
            return self._call(fn)
        except sqlite3.OperationalError:
            return []

    def summaries(self) -> list[dict]:
        def fn(c: sqlite3.Connection) -> list[dict]:
            return [{**dict(r), "data": json.loads(r["data"]), "dropped": json.loads(r["dropped"])}
                    for r in c.execute("SELECT * FROM summaries ORDER BY id")]
        try:
            return self._call(fn)
        except sqlite3.OperationalError:
            return []

    def usage_rows(self) -> list[dict]:
        """所有呼叫的（種類, 模型, 用量），算花費用。會議中的呼叫和會後摘要分開算。"""
        def fn(c: sqlite3.Connection) -> list[dict]:
            out = []
            for table, kind in (("llm_calls", "analysis"), ("dedup_calls", "dedup"), ("translate_calls", "translate"),
                                ("ask_calls", "ask"), ("recap_calls", "recap"), ("summary_calls", "summary")):
                try:
                    rows = c.execute(f"SELECT model, usage FROM {table} WHERE usage IS NOT NULL").fetchall()
                except sqlite3.OperationalError:
                    continue
                out += [{"kind": kind, "model": r["model"], "usage": json.loads(r["usage"])} for r in rows]
            return out
        return self._call(fn)

    def add_attachment(self, pin: dict) -> int:
        """釘選檔案：開會前選好、會議中不變。每輪分析的輸入只記檔名、雜湊值和出處。"""
        row = (pin["name"], pin["sha"], pin["text"], pin["lines"], pin["tokens"], json.dumps(pin["redacted"]), _now())
        return self._call(lambda c: c.execute(
            "INSERT INTO attachments (name, sha, text, lines, tokens, redacted, created_at) VALUES (?,?,?,?,?,?,?)",
            row).lastrowid)

    def add_screenshot(self, shot: dict) -> None:
        """畫面截圖或中斷記號。編號由管線依登記的先後給，重播時沿用來源的編號。"""
        row = tuple({"kind": "shot", "path": "", "sha": "", "width": 0, "height": 0, "bytes": 0, "media_type": "",
                     "reason": "", **shot}[k] for k in SHOT_COLS)
        self._call(lambda c: c.execute(
            f"INSERT INTO screenshots ({', '.join(SHOT_COLS)}, created_at) VALUES ({','.join('?' * len(SHOT_COLS))},?)",
            row + (_now(),)))

    def set_project_data(self, data: dict[str, str]) -> None:
        """專案資料夾每輪固定帶的內容（README、大綱）和查證用的名稱：會議開始時存一次，重播不需要原資料夾。"""
        self._call(lambda c: c.executemany(
            "INSERT INTO project_data VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", list(data.items())))

    # ---- 讀取 ----
    def project_data(self) -> dict[str, str]:
        def fn(c: sqlite3.Connection) -> dict[str, str]:
            try:
                return {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM project_data")}
            except sqlite3.OperationalError:   # 唯讀開啟的舊會議沒有這張表
                return {}
        return self._call(fn)

    def screenshots(self) -> list[dict]:
        """所有截圖與中斷記號，依登記的先後（重播照這個順序餵）。版本 8 以前的會議沒有這張表，就是空的。"""
        try:
            return self._call(lambda c: [dict(r) for r in c.execute(
                f"SELECT {', '.join(SHOT_COLS)} FROM screenshots ORDER BY id")])
        except sqlite3.OperationalError:
            return []

    def screenshot(self, shot_id: int) -> dict | None:
        try:
            r = self._call(lambda c: c.execute(
                f"SELECT {', '.join(SHOT_COLS)} FROM screenshots WHERE id = ? AND kind = 'shot'", (shot_id,)).fetchone())
        except sqlite3.OperationalError:
            return None
        return dict(r) if r else None

    def screen_uses(self) -> list[dict]:
        """每一輪分析帶了哪幾張截圖（從存下來的輸入算，不另外存一份）。只有分析會帶截圖。
        status：ok 送出且成功；not_sent 本機就擋下、沒有送出（圖檔讀不到或內容不對）；failed 送出了但那次呼叫失敗。"""
        def fn(c: sqlite3.Connection) -> list[dict]:
            out = []
            for r in c.execute("SELECT id, round_t, status, input FROM llm_calls WHERE input LIKE '%\"screens\"%' ORDER BY id"):
                shots = json.loads(r["input"]).get("screens")
                if shots:
                    out.append({"call_id": r["id"], "t": r["round_t"], "ids": [x["id"] for x in shots],
                                "status": screen_use_status(r["status"])})
            return out
        return self._call(fn)

    def searches(self) -> list[dict]:
        """這場會議每一次送出的專案片段：哪一輪（或哪一次提問）、查詢詞、送出的出處。給面板列出來。
        id 和推送的 search 訊息一樣（round:分析呼叫的編號、ask:提問的編號），面板連上時重複收到的只加一次。"""
        def fn(c: sqlite3.Connection) -> list[dict]:
            out = []
            for table, tcol, key, kind in (("llm_calls", "round_t", "id", "round"), ("ask_calls", "t", "action_id", "ask")):
                try:
                    rows = c.execute(f"SELECT {tcol} AS t, {key} AS k, input FROM {table} WHERE input LIKE '%\"snippets\"%' ORDER BY id").fetchall()
                except sqlite3.OperationalError:
                    continue
                for r in rows:
                    inp = json.loads(r["input"])
                    if "snippets" in inp:
                        out.append({"id": f"{kind}:{r['k']}", "t": r["t"], "kind": kind, "queries": inp.get("queries", {}),
                                    "refs": [x["ref"] for x in inp["snippets"]]})
            return sorted(out, key=lambda x: x["t"] or 0)
        return self._call(fn)

    def meta(self) -> dict[str, str]:
        return self._call(lambda c: {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM meta")})

    def segments(self) -> list[dict]:
        return self._call(lambda c: [dict(r) for r in c.execute("SELECT * FROM segments ORDER BY t_start, seg_id")])

    def audio_chunks(self) -> list[dict]:
        return self._call(lambda c: [dict(r) for r in c.execute("SELECT * FROM audio_chunks ORDER BY id")])

    def items(self) -> list[dict]:
        return self._call(lambda c: [dict(r) for r in c.execute("SELECT * FROM items ORDER BY id")])

    def actions(self) -> list[dict]:
        def fn(c: sqlite3.Connection) -> list[dict]:
            return [{**dict(r), "payload": json.loads(r["payload"])} for r in c.execute("SELECT * FROM user_actions ORDER BY id")]
        return self._call(fn)

    def llm_calls(self, *, with_io: bool = False) -> list[dict]:
        cols = "*" if with_io else "id, round_t, input_hash, prompt_version, model, status, latency_ms, usage, created_at"
        def fn(c: sqlite3.Connection) -> list[dict]:
            out = []
            for r in c.execute(f"SELECT {cols} FROM llm_calls ORDER BY id"):
                d = dict(r)
                d["usage"] = json.loads(d["usage"]) if d.get("usage") else None
                out.append(d)
            return out
        return self._call(fn)

    def find_calls_by_hash(self, input_hash: str) -> list[dict]:
        """同一個輸入的所有分析紀錄（不論成功失敗），依先後。重播時依序重現。"""
        def fn(c: sqlite3.Connection) -> list[dict]:
            rows = c.execute("SELECT model, output, usage, status FROM llm_calls WHERE input_hash = ? ORDER BY id",
                             (input_hash,)).fetchall()
            return [{"model": r["model"], "output": r["output"], "status": r["status"],
                     "usage": json.loads(r["usage"]) if r["usage"] else {}} for r in rows]
        return self._call(fn)

    def find_call_by_hash(self, input_hash: str) -> dict | None:
        def fn(c: sqlite3.Connection) -> dict | None:
            r = c.execute("SELECT model, output, usage FROM llm_calls WHERE input_hash = ? AND status = 'ok' ORDER BY id LIMIT 1",
                          (input_hash,)).fetchone()
            return {"model": r["model"], "output": r["output"], "usage": json.loads(r["usage"]) if r["usage"] else {}} if r else None
        return self._call(fn)

    def ask_calls(self) -> list[dict]:
        """手動提問的每次回答；舊資料沒有這張表就是空的。seg_ids 是當時送出的逐字稿句子編號。"""
        def fn(c: sqlite3.Connection) -> list[dict]:
            out = []
            for r in c.execute("SELECT * FROM ask_calls ORDER BY id"):
                d = dict(r)
                d["input"] = json.loads(d["input"])
                d["usage"] = json.loads(d["usage"]) if d.get("usage") else None
                d["seg_ids"] = [s["seg_id"] for s in d["input"].get("transcript", [])]
                d["seg_times"] = {s["seg_id"]: s["t_start"] for s in d["input"].get("transcript", [])}
                out.append(d)
            return out
        try:
            return self._call(fn)
        except sqlite3.OperationalError:
            return []

    def attachments(self, *, with_text: bool = True) -> list[dict]:
        """釘選檔案，依選擇的順序；舊資料沒有這張表就是空的。"""
        cols = "*" if with_text else "id, name, sha, lines, tokens, redacted"
        def fn(c: sqlite3.Connection) -> list[dict]:
            return [{**dict(r), "redacted": json.loads(r["redacted"])} for r in c.execute(f"SELECT {cols} FROM attachments ORDER BY id")]
        try:
            return self._call(fn)
        except sqlite3.OperationalError:
            return []

    def hidden_item_ids(self) -> list[int]:
        hidden: set[int] = set()
        for a in self.actions():
            if a["kind"] == "hide_item":
                hidden.add(a["payload"]["item_id"])
            elif a["kind"] == "unhide_item":
                hidden.discard(a["payload"]["item_id"])
        return sorted(hidden)

    def snapshot(self) -> dict:
        """面板連線時要的完整畫面。"""
        return {"meta": self.meta(), "segments": self.segments(), "items": self.items(),
                "hidden": self.hidden_item_ids(), "translations": self.translations(),
                "pins": self.attachments(with_text=False),
                "project": json.loads(self.project_data().get("info") or "null"), "searches": self.searches(),
                "recaps": self.recaps(), "screens": self.screenshots(), "screen_uses": self.screen_uses()}


def screen_use_status(status: str) -> str:
    return "ok" if status == "ok" else "not_sent" if status.startswith("not_sent:") else "failed"


# ---- 會議資料夾：用編號命名，不用會議主題（Windows 檔名限制） ----
def data_root() -> Path:
    env = os.environ.get("MEETING_TOOL_DATA")
    return Path(env) if env else Path(__file__).resolve().parent.parent / "data"


def meetings_dir() -> Path:
    return data_root() / "meetings"


def meeting_db(meeting_id: int) -> Path:
    return meetings_dir() / f"{meeting_id:04d}" / "meeting.db"


def list_meeting_ids() -> list[int]:
    d = meetings_dir()
    if not d.is_dir():
        return []
    return sorted(int(p.name) for p in d.iterdir() if p.is_dir() and p.name.isdigit() and (p / "meeting.db").exists())


def new_meeting_id() -> int:
    d = meetings_dir()
    d.mkdir(parents=True, exist_ok=True)
    used = [int(p.name) for p in d.iterdir() if p.is_dir() and p.name.isdigit()]
    n = max(used, default=0) + 1
    (d / f"{n:04d}").mkdir()
    return n


def _folder_mb(path: Path) -> float:
    total = 0
    try:
        with os.scandir(path) as it:
            for e in it:
                if e.is_file(follow_symlinks=False):
                    total += e.stat(follow_symlinks=False).st_size
    except OSError:
        return 0.0
    return round(total / 1e6, 1)


def list_meetings() -> list[dict]:
    """過去的會議（面板的清單）。只用 COUNT、MAX，不把每一句讀出來；唯讀開啟，檔案不變。"""
    out = []
    for mid in list_meeting_ids():
        s = Store(meeting_db(mid), readonly=True)
        try:
            m = s.meta()
            def fn(c: sqlite3.Connection) -> tuple:
                n_seg, dur = c.execute("SELECT COUNT(*), MAX(t_end) FROM segments"
                                       " WHERE kind IN ('final', 'recovered')").fetchone()
                end = c.execute("SELECT MAX(t_end) FROM segments").fetchone()[0]
                n_items = c.execute("SELECT COUNT(*) FROM items").fetchone()[0]
                try:
                    n_sum = c.execute("SELECT COUNT(*) FROM summaries").fetchone()[0]
                except sqlite3.OperationalError:
                    n_sum = 0
                return n_seg, max(dur or 0, end or 0), n_items, n_sum
            n_seg, dur, n_items, n_sum = s._call(fn)
        finally:
            s.close()
        out.append({"id": mid, "title": m.get("title", ""), "source_title": m.get("source_title", ""), "created_at": m.get("created_at", ""),
                    "started_at": m.get("started_at", ""), "origin": m.get("origin", ""), "mode": m.get("mode", ""),
                    "llm": m.get("llm", ""), "replay_of": m.get("replay_of", ""), "ended": "ended_at" in m,
                    "segments": n_seg, "items": n_items, "duration": round(dur or 0, 1), "has_summary": n_sum > 0,
                    "audio_mb": _folder_mb(meeting_db(mid).parent / "audio")})
    return out
