"""手動提問：會議中打字問 Claude，另外呼叫一次馬上回答，不等每 30 秒一輪的分析。

提問是獨立的呼叫，不放進下一輪分析的輸入：
- 回答不必等下一輪，也不和分析的名額、規則搶位置；分析的提示一字不改。
- 分析每一輪的輸入和提問的時機無關，重播照樣對得上。

問題存在 user_actions（kind="ask"），每次回答的完整輸入、輸出、用量存在 ask_calls。
重播時不重新組輸入：當時看得到哪些句子和條目，和按下送出的那一刻有關，重組會對不上。
所以重播直接沿用來源會議的問答，在同一個會議時間顯示（RecordedAsker），和翻譯的重播方式一樣。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Callable

from . import dest
from .analyzer import BadOutput, Transient, input_hash

log = logging.getLogger(__name__)

QA_VERSION = "qa-5"   # qa-1、qa-2 已經不用；qa-4 = qa-3 加上釘選檔案；qa-5 再加上專案資料夾的搜尋。
MAX_QUESTION = 500          # 問題最多幾個字
TRANSCRIPT_CHARS = 50_000   # 逐字稿最多帶多少字（從最新的往前取），整個提示遠低於 8 萬 token 的上限
MIN_TRANSCRIPT = 10_000     # 有釘選檔案時逐字稿讓出位置，但至少留這麼多字（約 40 分鐘的中文）
HISTORY = 5                 # 帶上最近幾則問答，接著問「那它跟 X 差在哪」才看得懂
RECENT_SEC = 90             # 提問時搜尋專案資料夾：問題之外，再用最近這麼多秒的逐字稿補搜
HITS_TOKENS = 4000          # 專案片段的上限（和 project.HITS_TOKENS 相同；這裡不匯入 project，避免循環）
MAX_SOURCES = 5


_SEG_REF = re.compile(r"seg\s*(\d+(?:\s*[-–~、,，]\s*\d+)*)", re.IGNORECASE)


def _mmss(t: float) -> str:
    return f"{int(t // 60):02d}:{int(t % 60):02d}"


def seg_refs_to_times(text: str, times: dict[int, float]) -> str:
    """模型偶爾還是在回答裡寫「seg 33」「seg 67-68」：換成那一句的時間，使用者看得懂。"""
    def one(m: re.Match) -> str:
        if not any(int(d) in times for d in re.findall(r"\d+", m.group(1))):
            return m.group(0)   # 都對不上就照原樣
        return re.sub(r"\d+", lambda d: _mmss(times[int(d.group())]) if int(d.group()) in times else d.group(), m.group(1))
    return _SEG_REF.sub(one, text)


def parse_answer(raw: str, seg_ids: set[int] | dict[int, float]) -> dict:
    """{"answer": 文字, "source_segs": [句子編號]}；不在本次逐字稿裡的編號丟掉。
    seg_ids 給 {句子編號: 開始時間} 時，回答裡的 seg 編號換成時間。"""
    try:
        d = json.loads(raw)
    except json.JSONDecodeError as e:
        raise BadOutput(f"不是合法的 JSON：{e}") from e
    ans = d.get("answer") if isinstance(d, dict) else None
    if not isinstance(ans, str) or not ans.strip():
        raise BadOutput("沒有回答")
    if isinstance(seg_ids, dict):
        ans = seg_refs_to_times(ans, seg_ids)
    src: list[int] = []
    for x in d.get("source_segs") or []:
        if type(x) is int and x in seg_ids and x not in src:
            src.append(x)
    return {"answer": ans.strip(), "source_segs": src[:MAX_SOURCES]}


def cut_note(inp, t: float) -> dict:
    """公司小程式版：模型一次讀得少，這一題只帶了最近的一段逐字稿時，回傳 {"cut_t": 帶的第一句的時間}，
    面板和匯出在回答旁邊寫「只讀了 MM:SS 之後的逐字稿」；整場都帶了是空的。一句都沒帶時用提問的時間 t。
    家用的會議不呼叫這裡（問答的內容和以前一樣，沒有多這一欄）。"""
    if not (isinstance(inp, dict) and inp.get("truncated")):
        return {}
    lines = inp.get("transcript") or []
    first = lines[0].get("t_start") if lines and isinstance(lines[0], dict) else None
    return {"cut_t": first if type(first) in (int, float) else t}


def question_row(action: dict, call: dict | None, cut: bool = False) -> dict:
    """面板顯示用：問題加上最後一次回答的結果。cut：公司小程式版的會議才是 True（多一欄 cut_t，見 cut_note）。"""
    q = {"id": action["id"], "t": action["t"], "text": action["payload"]["text"],
         "status": "pending", "answer": "", "source_segs": []}
    if call is not None:
        q["status"] = call["status"]
        if call["status"] == "ok" and call.get("output"):
            try:
                q.update(parse_answer(call["output"], call.get("seg_times") or {}))
                if cut:
                    q.update(cut_note(call.get("input"), action["t"]))
            except BadOutput:
                q["status"] = "bad_output: 存檔的回答讀不出來"
    return q


def questions(store) -> list[dict]:
    """這場會議的所有提問和回答，給面板的完整畫面用。"""
    calls = {c["action_id"]: c for c in store.ask_calls()}   # 同一題有多次時取最後一次
    asks = [a for a in store.actions() if a["kind"] == "ask"]
    cut = bool(asks) and dest.is_gateway(store.meta())   # 公司小程式版開的會議才標「只讀了後面一段」
    return [question_row(a, calls.get(a["id"]), cut) for a in asks]


class Asker:
    """即時會議用。ask() 在呼叫端的執行緒裡記下問題、組好輸入，回答在另一條執行緒做，做完推送給面板。"""

    def __init__(self, store, pipeline, llm, publish: Callable[[dict], None] | None = None, title: str = ""):
        self.store, self.pipeline, self.llm, self.title = store, pipeline, llm, title
        self.publish = publish or (lambda msg: None)
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._history: list[dict] = []   # 已經回答的問答，依先後
        self._cut = getattr(llm, "provider", "") == dest.GATEWAY   # 公司小程式版：逐字稿沒有整場帶上時要告訴使用者

    def ask(self, text: str) -> dict:
        text = text.strip()
        if not text or len(text) > MAX_QUESTION:
            raise ValueError(f"問題要有內容，最多 {MAX_QUESTION} 個字")
        t = round(self.pipeline.status["meeting_t"], 1)
        aid = self.store.add_action("ask", {"text": text}, t)
        q = {"id": aid, "t": t, "text": text, "status": "pending", "answer": "", "source_segs": []}
        inp = self._input(q)   # 按下送出這一刻看得到的內容
        self.publish({"type": "question", "question": q})
        if "snippets" in inp:   # 面板列出這次提問的查詢詞和送出的片段
            self.publish({"type": "search", "search": {"id": f"ask:{aid}", "t": t, "kind": "ask", "queries": inp["queries"],
                                                        "refs": [x["ref"] for x in inp["snippets"]]}})
        th = threading.Thread(target=self._answer, args=(q, inp), name="ask", daemon=True)
        with self._lock:
            self._threads = [x for x in self._threads if x.is_alive()] + [th]
        th.start()
        return q

    def _input(self, q: dict) -> dict:
        segs = [s for s in self.store.segments() if s["kind"] not in ("skip", "pause") and s.get("dup_of") is None]
        segs.sort(key=lambda s: (s["t_start"], s["seg_id"]))
        pinned = self.pipeline.pins
        project = self.pipeline.project
        proj = None
        if project is not None:   # 專案資料夾：用這個問題搜，還有空位再用最近 90 秒的逐字稿搜（先做提問時搜尋）
            recent = [s["text"] for s in segs if s["t_end"] >= q["t"] - RECENT_SEC]
            proj = project.for_question(q["text"], recent)
        # 字數一定不少於粗估的 token 數，用字數管就不會超過；釘選檔案最多 4 萬 token，加上逐字稿仍在 8 萬以內
        fixed = sum(p["tokens"] for p in pinned) + (project.tokens() + HITS_TOKENS if project is not None else 0)
        cap = getattr(self.llm, "transcript_chars", TRANSCRIPT_CHARS)   # 模型一次讀得比較少的（小程式版）自己帶上限
        budget = min(cap, max(min(MIN_TRANSCRIPT, cap), cap - fixed))
        keep, used = [], 0
        for s in reversed(segs):   # 從最新的往前取
            used += len(s["text"])
            if used > budget:
                break
            keep.append(s)
        keep.reverse()
        with self.pipeline._lock:
            panel = [{"block": p["block"], "text": p["text"]} for p in self.pipeline.panel]
        with self._lock:
            history = self._history[-HISTORY:]
        return {
            "prompt_version": getattr(self.llm, "qa_version", QA_VERSION), "t": q["t"], "title": self.title,
            "panel": panel,
            "transcript": [{"seg_id": s["seg_id"], "source": s["source"], "t_start": s["t_start"], "text": s["text"]}
                           for s in keep],
            "truncated": len(keep) < len(segs),
            "history": history, "question": q["text"],
            **({"pinned": [{k: p[k] for k in ("name", "sha", "ref")} for p in pinned]} if pinned else {}),
            **({"project": project.meta(), "queries": proj["queries"], "snippets": proj["snippets"]} if proj else {}),
        }

    def _answer(self, q: dict, inp: dict) -> None:
        ids = {s["seg_id"]: s["t_start"] for s in inp["transcript"]}
        t0 = time.perf_counter()
        raw, model, usage, status, ans = None, self.llm.name, None, "ok", None
        try:
            res = self.llm.answer(inp)
            raw, model, usage = res.raw, res.model, res.usage
            ans = parse_answer(raw, ids)
        except Transient as e:
            status = f"offline: {e}"
        except BadOutput as e:
            status = f"bad_output: {e}"
            if e.usage:   # 拒答、沒有正常結束：也有計費
                model, usage = e.model or model, e.usage
        except Exception as e:  # 回答失敗不能拖垮會議
            status = f"error: {type(e).__name__}: {e}"
        latency = int((time.perf_counter() - t0) * 1000)
        try:
            self.store.add_ask_call(action_id=q["id"], t=q["t"], input_hash=input_hash(inp),
                                    prompt_version=inp["prompt_version"], model=model, input=inp, output=raw,
                                    status=status, latency_ms=latency, usage=usage)
        except Exception:
            log.exception("提問的回答存檔失敗")
        self.pipeline.add_usage("ask", model, usage)
        if ans is not None:
            with self._lock:
                self._history.append({"q": q["text"], "a": ans["answer"]})
        note = cut_note(inp, q["t"]) if self._cut and ans is not None else {}
        self.publish({"type": "answer", "question": {**q, "status": status, **(ans or {}), **note}})
        self.pipeline.update_status()   # 花費變了

    def drain(self, timeout: float = 30.0) -> bool:
        """會議結束時等還在回答的問題做完，之後才關資料庫。"""
        end = time.monotonic() + timeout
        with self._lock:
            threads = list(self._threads)
        for th in threads:
            th.join(max(0.0, end - time.monotonic()))
        return not any(th.is_alive() for th in threads)


class RecordedAsker:
    """重播用：來源會議的問答在同一個會議時間照樣顯示，不連網、不花錢。"""

    def __init__(self, store, source_store, pipeline, publish: Callable[[dict], None] | None = None):
        self.store, self.pipeline = store, pipeline
        self.publish = publish or (lambda msg: None)
        calls = {c["action_id"]: c for c in source_store.ask_calls()}   # 同一題有多次時取最後一次
        self.todo = [(a, calls.get(a["id"])) for a in source_store.actions() if a["kind"] == "ask"]
        self._cut = bool(self.todo) and dest.is_gateway(source_store.meta())

    def advance(self, t: float) -> None:
        """會議時間走到 t：問在 t 之前的問題都顯示出來。"""
        while self.todo and (self.todo[0][0]["t"] or 0) <= t:
            a, call = self.todo.pop(0)
            aid = self.store.add_action("ask", a["payload"], a["t"])
            q = question_row({**a, "id": aid}, None)
            self.publish({"type": "question", "question": q})
            if call is None:   # 當時還沒回答就結束了
                continue
            self.store.add_ask_call(action_id=aid, t=a["t"], input_hash=call["input_hash"],
                                    prompt_version=call["prompt_version"], model=call["model"], input=call["input"],
                                    output=call["output"], status=call["status"], latency_ms=call["latency_ms"],
                                    usage=call["usage"])
            self.pipeline.add_usage("ask", call["model"], call["usage"])
            inp = call["input"] if isinstance(call["input"], dict) else {}
            if "snippets" in inp:   # 當時為這一題搜了專案：面板的搜尋紀錄照樣列出
                self.publish({"type": "search", "search": {"id": f"ask:{aid}", "t": a["t"], "kind": "ask",
                                                            "queries": inp.get("queries", {}),
                                                            "refs": [x["ref"] for x in inp["snippets"]]}})
            self.publish({"type": "answer", "question": question_row({**a, "id": aid}, call, self._cut)})

    def drain(self, timeout: float = 30.0) -> bool:
        return True

