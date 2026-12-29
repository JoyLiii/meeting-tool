"""會後摘要（sm-1）：會議結束後，使用者按了才把整場逐字稿送給 Claude Opus 整理成一份紀錄。

- 只寫會議裡說過的話：每一則都要引用逐字稿的句子編號，程式查得到才收（出處對不上整則丟掉）；
  負責人、期限、「可能聽錯的詞」也要在引用的原文附近查得到。時間由程式依句子編號算，不讓模型寫。
- 輸入只有逐字稿、主題、專有名詞、★ 標記、會議中問過的問題、這次的備註。不帶面板條目、重點彙整、翻譯、
  提問的回答（Haiku 即時寫的，可能有錯，不讓錯誤擴散進摘要），也不帶截圖、釘選檔案、專案資料。
- 每次呼叫的完整輸入與輸出都存檔（原則 4）；重播時依雜湊沿用，絕不重新呼叫。
- 開會時沒有選 Claude 的會議，要使用者另外勾選同意才送（絕不自動跨越隱私邊界）；送出的內容就是
  使用者在對話框看過的那一份（content_hash 綁定）。疑似密碼、金鑰的句子先換成說明再送。
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from typing import Callable

from . import dest
from . import pins as pins_mod
from .analyzer import PRICE, BadOutput, Transient, cost_known, input_hash
from .ask import seg_refs_to_times

log = logging.getLogger(__name__)

SUMMARY_VERSION = "sm-1"
SUMMARY_MODEL = "claude-opus-5-5"
SUMMARY_EFFORT = "medium"
MAX_TOKENS = 64_000          # 思考也算在裡面；只是上限，用多少付多少
READ_TIMEOUT = 600.0         # 串流中兩個封包之間最多等多久
WALL_SEC = 900               # 整次呼叫的上限
MAX_INPUT_TOKENS = 200_000   # 估計超過就不送（大約七、八個小時的會議）
MIN_CHARS = 300              # 逐字稿太短不需要摘要
MAX_NOTE = 500
MASKED = "（這一句疑似含密碼或金鑰，沒有送出）"
SYSTEM_TOKENS = 2_500        # 系統提示加輸出格式，估計用
ANTHROPIC_HOST = dest.ANTHROPIC_HOST

# 程式把關的上限（模型沒照規則寫時，整則丟掉或截掉）
LEN = {"text": 300, "title": 40, "owner": 20, "due": 30, "spell": 60}
COUNT = {"overview": 6, "topics": 20, "points": 8, "decisions": 30, "todos": 40, "open_questions": 20,
         "marks": 50, "spelling": 30, "transcript_notes": 10}
MAX_SEGS = 5
NEAR_SEC = 60.0              # 負責人、期限、聽錯的詞：引用的句子前後這麼多秒內查得到就算
LISTS = ("overview", "topics", "decisions", "todos", "open_questions", "marks", "spelling", "transcript_notes")


# 口語講出來的密碼（「測試帳號的密碼 Qwe67890!x」「密碼就是…」「password for staging is…」「PIN 是 7531」）：
# pins.prose_secret 只認「關鍵字：值」和常見的金鑰格式，逐字稿裡的密碼通常沒有冒號。關鍵字後面 PW_WINDOW 個字內
# 出現像密碼的值就算：英數符號至少 4 個字，含數字或符號；全是數字的要 6 位以上（PIN 類 4 位以上），
# 才不會把「密碼要記得改」「密碼長度要 12 位」「密碼政策 2020 年改過」算進來。
_PW_KEY = re.compile(r"密碼|密码|口令|通行碼|(?<![A-Za-z])(?:password|passwd|pwd|passcode)(?![A-Za-z])"
                     r"|(?<![A-Za-z])pin(?:\s*code)?(?![A-Za-z])|pin\s*碼", re.I)
_PW_VAL = re.compile(r"[A-Za-z0-9!@#$%^&*._+=?~\-]{4,}")
PW_WINDOW = 24


def _spoken_pw(text: str) -> bool:
    for k in _PW_KEY.finditer(text):
        pin = k.group(0).lower().startswith("pin")
        for v in _PW_VAL.finditer(text[k.end(): k.end() + PW_WINDOW]):
            tok = v.group(0).strip("._-")
            if tok.isdigit():
                if len(tok) >= (4 if pin else 6):
                    return True
            elif re.search(r"[0-9!@#$%^&*]", tok) and re.search(r"[A-Za-z]", tok) and len(tok) >= 4:
                return True
    return False


def secret_line(text: str) -> bool:
    """逐字稿的一句（或摘要的一則、使用者打的備註）是不是疑似含密碼或金鑰。只認得常見的格式。"""
    return bool(text) and (pins_mod.prose_secret(text) or _spoken_pw(text))


def _mask(text: str) -> str:
    return MASKED if secret_line(text) else text


# ---- 輸入 ----
def marks(store) -> list[dict]:
    """★ 標記，依時間編號（n 從 1 起）。不用動作的編號：重播後編號才對得上。"""
    rows = sorted((a for a in store.actions() if a["kind"] == "mark"),
                  key=lambda a: (a["t"] if a["t"] is not None else 0.0, a["id"]))
    return [{"id": a["id"], "n": i + 1, "t": a["t"], "note": a["payload"].get("note", "")} for i, a in enumerate(rows)]


class RecordedMarks:
    """重播：來源的 ★ 標記在當時的會議時間照樣出現（內容和時間都一樣，依時間編號所以編號也一樣）。"""

    def __init__(self, store, source, publish: Callable[[dict], None] | None = None, meeting_id: int | None = None):
        self.store, self.meeting_id = store, meeting_id
        self.publish = publish or (lambda msg: None)
        self.todo = [a for a in sorted((a for a in source.actions() if a["kind"] == "mark"),
                                       key=lambda a: (a["t"] if a["t"] is not None else 0.0, a["id"]))]

    def advance(self, t: float) -> None:
        added = False
        while self.todo and (self.todo[0]["t"] if self.todo[0]["t"] is not None else 0.0) <= t:
            a = self.todo.pop(0)
            self.store.add_action("mark", a["payload"], a["t"])
            added = True
        if added:
            self.publish({"type": "marks", "meeting_id": self.meeting_id, "marks": marks(self.store)})


def _terms(meta: dict) -> list[str]:
    try:
        v = json.loads(meta.get("terms") or "[]")
    except json.JSONDecodeError:
        return []
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


def filled(skip: dict, segs: list[dict]) -> bool:
    """沒辨識的那一段（略過、辨識失敗）會後補上了沒有：同一路有補上的句子，重疊超過較短那個的一半。
    不能只看句子從哪裡開始：重新切句時，開頭可能早個幾十毫秒。"""
    return any(r.get("kind") == "recovered" and r["source"] == skip["source"]
               and min(r["t_end"], skip["t_end"]) - max(r["t_start"], skip["t_start"])
               > 0.5 * min(r["t_end"] - r["t_start"], skip["t_end"] - skip["t_start"]) for r in segs)


def build_input(store, *, note: str = "", model: str = SUMMARY_MODEL, effort: str = SUMMARY_EFFORT) -> dict:
    """這場會議送給模型的輸入。同一份資料組出來的雜湊永遠相同（重播後也相同，才能沿用）。"""
    meta = store.meta()
    rows = store.segments()
    spoken = sorted((s for s in rows if s.get("kind", "final") in ("final", "recovered") and s.get("dup_of") is None),
                    key=lambda s: (s["t_start"], s["seg_id"]))
    segs = [{"seg_id": s["seg_id"], "source": s["source"], "t_start": s["t_start"],
             "text": _mask(s["text"])} for s in spoken]
    gaps = []
    for s in sorted(rows, key=lambda s: (s["t_start"], s["seg_id"])):
        if s.get("kind") == "pause":   # cut_reason 是 gap：手機收音中斷，不是暫停；電腦收音的會議沒有這種
            gaps.append({"kind": "gap" if s.get("cut_reason") == "gap" else "pause", "from": s["t_start"], "to": s["t_end"]})
        elif s.get("kind") == "skip" and not filled(s, spoken):
            gaps.append({"kind": "skip", "from": s["t_start"], "to": s["t_end"]})   # 補做辨識過的地方已經有逐字稿
    return {
        "prompt_version": SUMMARY_VERSION, "model": model, "effort": effort,
        # 重播的會議用來源的主題（沒有主題的會議也一樣，所以看有沒有這個鍵，不看值）
        "title": _mask(meta["source_title"] if "source_title" in meta else meta.get("title", "")),
        "duration": round(max((s["t_end"] for s in rows), default=0.0), 1),
        # 只用麥克風，或用手機在現場收音（room）：分不出是誰說的，沒有「我：」
        "mic_only": bool(segs) and all(s["source"] in ("mic", "room") for s in segs),
        # 使用者打的字（主題、專有名詞、★ 的備註、提問、這次的備註）也一樣遮：開會時不連網的會議，這些都是第一次送出
        "terms": [_mask(t) for t in _terms(meta)], "note": _mask(" ".join(note.split())[:MAX_NOTE]),
        "redact_version": pins_mod.REDACT_VERSION,
        "segments": segs, "gaps": gaps,
        "marks": [{"n": m["n"], "t": m["t"], "note": _mask(m["note"])} for m in marks(store)],
        "questions": [{"t": a["t"], "text": _mask(a["payload"].get("text", ""))}
                      for a in store.actions() if a["kind"] == "ask"],
    }


def content_hash(store) -> str:
    """對話框顯示時和按下「開始產生」時各算一次：不同就是內容在使用者確認之後變了，不送。"""
    return input_hash(build_input(store))


def needs_consent(meta: dict, host: str) -> bool:
    """開會時沒有把逐字稿送到同一台主機的會議（不連網、匯入、送到別家的），或模型連到的不是 Anthropic：要另外勾選同意。"""
    was = dest.recorded(meta)
    return was is None or was["host"] != host or host != ANTHROPIC_HOST


def masked_count(inp: dict) -> int:
    """遮掉幾處：逐字稿的句子，加上主題、專有名詞、★ 的備註、提問、備註。"""
    return (sum(1 for s in inp["segments"] if s["text"] == MASKED) + (inp["title"] == MASKED) + (inp["note"] == MASKED)
            + sum(1 for t in inp["terms"] if t == MASKED) + sum(1 for m in inp["marks"] if m["note"] == MASKED)
            + sum(1 for q in inp["questions"] if q["text"] == MASKED))


def estimate(inp: dict) -> dict:
    """送出前的估計，不呼叫 API（count_tokens 也會把逐字稿送出去）。實際花費以 Anthropic 回報的用量為準。"""
    from .claude import render_summary
    chars = sum(len(s["text"]) for s in inp["segments"])
    tokens_in = pins_mod.est_tokens(render_summary(inp)) + SYSTEM_TOKENS
    p = PRICE.get(inp["model"]) or {"input": 0.0, "output": 0.0}
    lo_out, hi_out = 4000 + 0.1 * tokens_in, 8000 + 0.3 * tokens_in
    return {"segments": len(inp["segments"]), "chars": chars, "masked": masked_count(inp), "tokens_in": tokens_in,
            "usd_low": round((tokens_in * p["input"] + lo_out * p["output"]) / 1e6, 2),
            "usd_high": round((tokens_in * p["input"] + hi_out * p["output"]) / 1e6, 2)}


def too_short_or_long(inp: dict, max_tokens: int = MAX_INPUT_TOKENS) -> str | None:
    """max_tokens：模型一次讀得下多少（小程式版照設定的模型給比較小的數字）。"""
    if sum(len(s["text"]) for s in inp["segments"]) < MIN_CHARS:
        return "逐字稿太短，不需要摘要"
    if estimate(inp)["tokens_in"] > max_tokens:
        return f"逐字稿太長（估計超過 {max_tokens:,} tokens），這個版本沒辦法一次整理"
    return None


# ---- 輸出的把關 ----
def _norm(s: str) -> str:
    return "".join(s.split()).lower()


def _clean(s) -> str:
    return " ".join(s.split()) if isinstance(s, str) else ""


_YOU = re.compile(r"[你妳](?![們们好])|(?<![A-Za-z])you(?![A-Za-z])", re.I)   # 「你們」「你好」「your」不算


class _Checker:
    def __init__(self, inp: dict):
        self.segs = {s["seg_id"]: s for s in inp["segments"]}
        self.order = [s["seg_id"] for s in inp["segments"]]
        self.times = {k: s["t_start"] for k, s in self.segs.items()}
        self.terms = [_norm(t) for t in inp.get("terms", [])]
        self.mic_only = bool(inp.get("mic_only"))
        self.dropped: dict[str, int] = {}

    def drop(self, why: str) -> None:
        self.dropped[why] = self.dropped.get(why, 0) + 1

    def segs_of(self, x) -> list[int]:
        out: list[int] = []
        for v in x if isinstance(x, list) else []:
            if type(v) is int and v in self.segs and v not in out:
                out.append(v)
        return out[:MAX_SEGS]

    def close(self, ids: list[int]) -> list[dict]:
        """引用的句子和它前後各一句：負責人「你」、期限要在這裡查得到（前後一分鐘太寬，幾乎都會有人說「你」）。"""
        pos = {k: i for i, k in enumerate(self.order)}
        keep = sorted({j for i in ids for j in (pos[i] - 1, pos[i], pos[i] + 1) if 0 <= j < len(self.order)})
        return [self.segs[self.order[j]] for j in keep]

    def near(self, ids: list[int]) -> list[dict]:
        """引用的句子加上前後 NEAR_SEC 秒內的句子：負責人、期限常常在前一兩句才講。"""
        lo, hi = min(self.times[i] for i in ids) - NEAR_SEC, max(self.times[i] for i in ids) + NEAR_SEC
        return [s for s in self.segs.values() if lo <= s["t_start"] <= hi]

    def text(self, s, limit: int = LEN["text"]) -> str | None:
        """文字整理；太長或疑似含金鑰回 None（整則丟掉，不截斷）。模型偶爾寫的「seg 12」換成時間。"""
        t = _clean(s)
        if not t:
            return None
        if len(t) > limit:
            self.drop("too_long")
            return None
        if secret_line(t):
            self.drop("secret")
            return None
        return seg_refs_to_times(t, self.times)

    def first_t(self, ids: list[int]) -> float:
        return min(self.times[i] for i in ids)


def parse_summary(raw: str, inp: dict) -> tuple[dict, dict]:
    """模型的輸出 → （收下的摘要, 依原因統計被丟掉或清空的則數）。格式不對丟 BadOutput，整份不收。"""
    try:
        d = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as e:
        raise BadOutput(f"會後摘要不是合法的 JSON：{e}") from e
    if not isinstance(d, dict) or any(not isinstance(d.get(k), list) for k in LISTS):
        raise BadOutput("會後摘要的格式不對：缺少欄位")
    c = _Checker(inp)
    out: dict[str, list] = {k: [] for k in LISTS}

    def items(key: str) -> list[dict]:
        rows = [x for x in d[key] if isinstance(x, dict)]
        if len(rows) > COUNT[key]:
            for _ in rows[COUNT[key]:]:
                c.drop("over_limit")
        return rows[:COUNT[key]]

    def cited(x: dict) -> list[int] | None:
        ids = c.segs_of(x.get("segs"))
        if not ids:
            c.drop("no_source")
            return None
        return ids

    for key in ("overview", "open_questions", "transcript_notes"):
        for x in items(key):
            if (ids := cited(x)) is None or (t := c.text(x.get("text"))) is None:
                continue
            out[key].append({"text": t, "segs": ids, "t": c.first_t(ids)})

    for x in items("decisions"):
        if (ids := cited(x)) is None or (t := c.text(x.get("text"))) is None:
            continue
        cert = x.get("certainty") if x.get("certainty") in ("firm", "tentative") else "tentative"
        out["decisions"].append({"text": t, "certainty": cert, "segs": ids, "t": c.first_t(ids)})

    for x in items("todos"):
        if (ids := cited(x)) is None or (t := c.text(x.get("task"))) is None:
            continue
        near = c.near(ids)
        owner, due = _clean(x.get("owner")), _clean(x.get("due"))
        if owner:
            if len(owner) > LEN["owner"]:
                owner = ""
                c.drop("owner_cleared")
            elif owner == "你":
                cites = [c.segs[i] for i in ids]
                if not ((not c.mic_only and any(s["source"] == "mic" for s in cites))
                        or any(_YOU.search(s["text"]) for s in c.close(ids))):
                    owner = ""
                    c.drop("owner_cleared")
            elif not any(_norm(owner) in _norm(s["text"]) for s in near) and _norm(owner) not in c.terms:
                owner = ""
                c.drop("owner_cleared")
        if due and (len(due) > LEN["due"] or not any(_norm(due) in _norm(s["text"]) for s in c.close(ids))):
            due = ""
            c.drop("due_cleared")
        out["todos"].append({"task": t, "owner": owner, "due": due, "segs": ids, "t": c.first_t(ids)})

    known_marks = {m["n"] for m in inp["marks"]}
    for x in items("marks"):
        n = x.get("n")
        if type(n) is not int or n not in known_marks or any(m["n"] == n for m in out["marks"]):
            c.drop("bad_mark")
            continue
        if (ids := cited(x)) is None or (t := c.text(x.get("text"))) is None:
            continue
        out["marks"].append({"n": n, "text": t, "segs": ids, "t": c.first_t(ids)})
    out["marks"].sort(key=lambda m: m["n"])

    for x in items("spelling"):
        if (ids := cited(x)) is None:
            continue
        heard, written = _clean(x.get("heard")), _clean(x.get("written"))
        if heard and written and _norm(heard) == _norm(written):
            continue   # 只差空白或大小寫（Demo Board → demoboard）：不是錯，也不必列出來，不算略過
        if (not heard or not written or len(heard) > LEN["spell"] or len(written) > LEN["spell"]
                or not any(_norm(heard) in _norm(s["text"]) for s in c.near(ids))):
            c.drop("bad_spelling")   # 摘要裡改過的拼法都要看得到原文，不出聲地改字
            continue
        out["spelling"].append({"heard": heard, "written": written, "segs": ids, "t": c.first_t(ids)})

    topics = items("topics")
    for x in topics:
        pts = x.get("points") if isinstance(x.get("points"), list) else []
        pts = [p for p in pts if isinstance(p, dict)]
        for _ in pts[COUNT["points"]:]:
            c.drop("over_limit")
        kept = []
        for p in pts[:COUNT["points"]]:
            if (ids := cited(p)) is None or (t := c.text(p.get("text"))) is None:
                continue
            kept.append({"text": t, "segs": ids, "t": c.first_t(ids)})
        title = c.text(x.get("title"), LEN["title"])
        if not kept or title is None:
            if kept:
                c.drop("topic_title")
            continue
        start = x.get("start_seg")
        if type(start) is not int or start not in c.segs:
            start = kept[0]["segs"][0]
        out["topics"].append({"title": title, "start_seg": start, "t": c.times[start], "points": kept})
    out["topics"].sort(key=lambda x: x["t"])

    if not any(out[k] for k in LISTS):
        raise BadOutput("會後摘要是空的")
    return out, c.dropped


# ---- 執行 ----
def run_summary(store, summarizer, inp: dict, *, start_payload: dict | None = None,
                on_progress: Callable[..., None] | None = None) -> dict:
    """呼叫一次並存檔：先記下開始（程式被關掉時才知道可能已計費），呼叫，不論成敗都存呼叫紀錄，成功才存摘要。
    回傳 {"status", "call_id", "summary"（成功時）, "usage", "model"}。不推送，由呼叫端在存完之後推送。"""
    aid = store.add_action("summary_start", start_payload or {"input_hash": input_hash(inp)})
    h = input_hash(inp)
    t0 = time.perf_counter()
    raw, model, usage, status, data, dropped = None, inp["model"], None, "ok", None, {}
    try:
        res = summarizer.summarize(inp, on_progress=on_progress)
        raw, model, usage = res.raw, res.model, res.usage
        data, dropped = parse_summary(raw, inp)
    except Transient as e:
        status = f"offline: {e}"
    except BadOutput as e:
        status = f"bad_output: {e}"
        if e.usage:   # 拒答、被截斷、格式錯：也有計費
            model, usage = e.model or model, e.usage
    except Exception as e:   # 金鑰無效、請求被拒等：照實記下，不重試
        status = f"error: {type(e).__name__}: {e}"
        log.warning("會後摘要失敗：%s", status)
    request = getattr(summarizer, "request", lambda i: {"model": i["model"], "effort": i["effort"]})(inp)
    call_id = store.add_summary_call(start_action_id=aid, input_hash=h, prompt_version=inp["prompt_version"],
                                     model=model, request=request, input=inp, output=raw, status=status,
                                     origin=getattr(summarizer, "origin", "claude"),   # 公司的模型服務是 gateway
                                     latency_ms=int((time.perf_counter() - t0) * 1000), usage=usage)
    out = {"status": status, "call_id": call_id, "usage": usage, "model": model}
    if status == "ok":
        sid = store.add_summary(call_id, h, data, dropped)
        out["summary"] = latest(store)
        out["summary_id"] = sid
    return out


def latest(store, *, running: bool = False) -> dict | None:
    """面板與匯出用：最新一份成功的摘要，加上 stale（之後逐字稿或標記變了）、interrupted（上次沒有產生完）、
    last_error（最近一次失敗的原因，比最新一份成功的還新時才有）。沒有任何紀錄就回 None。"""
    calls = store.summary_calls()
    starts = [a for a in store.actions() if a["kind"] == "summary_start"]
    done = {c["start_action_id"] for c in calls}
    last = max((c["start_action_id"] or 0 for c in calls), default=0)   # 之後又成功或失敗過，就不再提舊的中斷
    interrupted = any(a["id"] > last and a["id"] not in done for a in (starts[:-1] if running else starts))
    sums = store.summaries()
    by_call = {c["id"]: c for c in calls}
    if not sums and not calls and not interrupted:
        return None
    out: dict = {"interrupted": interrupted, "data": None}
    if sums:
        s = sums[-1]
        c = by_call.get(s["call_id"], {})
        inp = c.get("input") or {}
        try:
            now = input_hash(build_input(store, note=inp.get("note", ""), model=inp.get("model", SUMMARY_MODEL),
                                         effort=inp.get("effort", SUMMARY_EFFORT)))
        except Exception:   # 唯讀開啟的舊會議資料不齊：當作沒變
            now = s["input_hash"]
        out.update({"id": s["id"], "data": s["data"], "dropped": s["dropped"], "created_at": s["created_at"],
                    "model": c.get("model", ""), "version": c.get("prompt_version", ""), "effort": inp.get("effort", ""),
                    "note": inp.get("note", ""), "usage": c.get("usage"), "origin": c.get("origin", "claude"),
                    "cost": cost_known(c.get("model", ""), c.get("usage")), "stale": now != s["input_hash"]})
    fails = [c for c in calls if c["status"] != "ok" and (not sums or c["id"] > sums[-1]["call_id"])]
    if fails:
        out["last_error"] = {"status": fails[-1]["status"], "model": fails[-1]["model"], "usage": fails[-1]["usage"],
                             "cost": cost_known(fails[-1]["model"], fails[-1]["usage"]), "created_at": fails[-1]["created_at"]}
    return out


def replay_summaries(store, source, publish: Callable[[dict], None] | None = None, meeting_id: int | None = None) -> dict:
    """重播的最後：來源每一份同版本的摘要，用它的備註、模型、effort 和重播出來的資料重組輸入；雜湊相同就照抄，
    不同就記下來。絕不呼叫 API。"""
    copied = mismatch = 0
    src_sums: dict[int, list[dict]] = {}
    for s in source.summaries():
        src_sums.setdefault(s["call_id"], []).append(s)
    src_id = (source.path.parent.name or "").lstrip("0") or "?"
    for c in source.summary_calls():
        if c["prompt_version"] != SUMMARY_VERSION:
            continue
        inp = c["input"]
        h = input_hash(build_input(store, note=inp.get("note", ""), model=inp.get("model", SUMMARY_MODEL),
                                   effort=inp.get("effort", SUMMARY_EFFORT)))
        if h != c["input_hash"]:
            mismatch += 1
            continue
        call_id = store.add_summary_call(start_action_id=None, input_hash=h, prompt_version=c["prompt_version"],
                                         model=c["model"], request=c["request"], input=inp, output=c["output"],
                                         status=c["status"], origin=f"recorded:{src_id}", latency_ms=c["latency_ms"],
                                         usage=c["usage"])
        for s in src_sums.get(c["id"], []):
            store.add_summary(call_id, s["input_hash"], s["data"], s["dropped"])
        copied += 1
    if copied or mismatch:
        store.set_meta("summary_replay", {"copied": copied, "mismatch": mismatch})
        if publish is not None:
            publish({"type": "summary", "meeting_id": meeting_id, "summary": latest(store),
                     "replay": {"copied": copied, "mismatch": mismatch}})
    return {"copied": copied, "mismatch": mismatch}


# ---- 命令列 ----
def main(argv: list[str] | None = None) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    from . import store as st
    from .analyzer import cost_known
    ap = argparse.ArgumentParser(description="產生一場會議的會後摘要（會把逐字稿送到 Anthropic，要花錢）")
    ap.add_argument("--meeting", type=int, required=True)
    ap.add_argument("--dry-run", action="store_true", help="只印出要送出的全文和估計，不送")
    ap.add_argument("--effort", choices=["low", "medium", "high"], default=SUMMARY_EFFORT)
    ap.add_argument("--note", default="")
    ap.add_argument("--yes-send", action="store_true", help="開會時沒有送到 Anthropic 的會議，確定要送出")
    args = ap.parse_args(argv)
    from .claude import render_summary
    s = st.Store(st.meeting_db(args.meeting), readonly=args.dry_run)
    try:
        inp = build_input(s, note=args.note, effort=args.effort)
        est = estimate(inp)
        print(f"會議 {args.meeting}：{est['segments']} 句、{est['chars']} 字，遮掉 {est['masked']} 處；"
              f"估計輸入約 {est['tokens_in']:,} tokens，${est['usd_low']}–{est['usd_high']}")
        if args.dry_run:
            print(render_summary(inp))
            return
        if (why := too_short_or_long(inp)) is not None:
            raise SystemExit(why)
        from .claude import ClaudeSummarizer
        summarizer = ClaudeSummarizer()
        host = dest.host_of(summarizer)
        if not host:
            raise SystemExit("查不到模型會連到哪一台主機，沒有送出")
        if needs_consent(s.meta(), host) and not args.yes_send:
            raise SystemExit("這場開會時沒有把逐字稿送到 Anthropic（或連到的不是 Anthropic）：確定要送出請加 --yes-send")
        t0 = time.monotonic()
        res = run_summary(s, summarizer, inp, start_payload={
            "input_hash": input_hash(inp), "consent": bool(args.yes_send), "host": host, "model": inp["model"],
            "effort": inp["effort"], "via": "cli"},
            on_progress=lambda phase, chars, sec: print(f"\r{phase} {sec:.0f} 秒，{chars} 字", end="", flush=True))
        cost = cost_known(res["model"], res["usage"])
        print(f"\n{res['status']}，用時 {time.monotonic() - t0:.0f} 秒，花費 "
              + (f"${cost:.4f}" if cost is not None else "無法計算"))
    finally:
        s.close()


if __name__ == "__main__":
    main()
