"""階段性的重點彙整：每三分鐘把剛剛那一段逐字稿整理成一兩句，給分心或晚進來的人看「剛剛講了什麼」。

每輪分析不寫重點彙整（占版面、開會當下只是複述、容易寫錯），但會議中途還是需要一個地方看前面講了什麼。
所以這裡另外做：另外一次呼叫、每三分鐘一段、一段最多兩句，面板上是一個可以收合的區域。

- 和每輪分析分開：分析的提示、輸入、名額都不變；重點不會回饋給分析，也不看釘選檔案和專案資料夾。
- 在分析那條執行緒裡、每一輪分析之後順便檢查（Pipeline.tick），逐字稿不等它（原則 2）。
- 句子照「還沒整理過的」來算，不是照時間切：辨識落後而晚到的句子會併進下一段，不會漏掉。
- 連不上時句子留著，恢復後依三分鐘一段、由舊到新補上；格式錯的重試 MAX_TRIES 次後放棄並照實顯示（原則 5）。
- 每次呼叫的輸入與輸出都存檔（原則 4）；重播時沿用存下的結果，在當時的會議時間顯示。
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from typing import Callable

from .analyzer import BadOutput, Transient, input_hash

log = logging.getLogger(__name__)

RECAP_VERSION = "rc-1"
PERIOD_SEC = 180       # 幾秒整理一次
MIN_CHARS = 120        # 一段的逐字稿少於這麼多字（大約半分鐘的話）先不整理，併到下一段
FINAL_MIN_CHARS = 30   # 會議結束時剩下的內容至少要這麼多字才整理
PREVIOUS = 6           # 附上前幾則重點當前文，避免重複
MAX_POINTS = 2         # 一段最多幾則
MAX_CHARS = 160        # 一則最多幾個字元（提示要求中文 40 個字以內，英文術語另計；超過這個數就是沒照規則寫，不收）
MAX_TRIES = 2          # 同一段「不是斷網」的失敗幾次就放棄


def _key(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


def parse_recap(raw: str, seg_ids: set[int], previous: list[str] = ()) -> list[dict]:
    """模型的輸出 → 收下的重點。出處不是這一段的句子就不附出處；和前面寫過的一字不差的不收。"""
    try:
        points = json.loads(raw)["points"]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        raise BadOutput(f"重點彙整的輸出格式不對：{e}") from e
    if not isinstance(points, list):
        raise BadOutput("重點彙整的輸出格式不對：points 不是清單")
    seen = {_key(t) for t in previous}
    out: list[dict] = []
    for p in points:
        text = p.get("text") if isinstance(p, dict) else None
        if not isinstance(text, str):
            continue
        text = " ".join(text.split())
        if not text or len(text) > MAX_CHARS or _key(text) in seen:
            continue
        seen.add(_key(text))
        seg = p.get("source_seg")
        out.append({"text": text, "source_seg": seg if isinstance(seg, int) and seg in seg_ids else None})
        if len(out) >= MAX_POINTS:
            break
    return out


class Recapper:
    """llm 要有 recap(inp) -> LLMResult（claude.ClaudeLLM 有）。不開執行緒：由 Pipeline.tick 在每輪分析之後呼叫。"""
    name = RECAP_VERSION

    def __init__(self, store, llm, *, publish: Callable[[dict], None] | None = None,
                 add_usage: Callable[[str, dict], None] | None = None, on_status: Callable[..., None] | None = None,
                 now: Callable[[], float] | None = None, is_offline: Callable[[], bool] | None = None,
                 title: str = "", period: int = PERIOD_SEC):
        self.store, self.llm, self.title, self.period = store, llm, title, period
        self.publish = publish or (lambda msg: None)
        self.add_usage = add_usage or (lambda model, usage: None)
        self.on_status = on_status or (lambda **kw: None)
        self.now = now
        self.is_offline = is_offline or (lambda: False)   # 分析那邊剛連不上：這一輪不試，免得再等一次逾時
        self._lock = threading.Lock()
        self._pending: list[dict] = []   # 還沒整理進重點的句子
        self._prev: list[dict] = []      # 已經寫出的重點
        self._tries: dict[int, int] = {}
        self._done: set[int] = set()     # 這場會議中已經整理過的三分鐘：之後才晚到的句子併進下一段，不另外寫一次
        self.error = ""
        self.given_up = 0
        self.count = 0

    # ---- 逐字稿進來 ----
    def submit(self, seg: dict) -> None:
        with self._lock:
            self._pending.append({k: seg[k] for k in ("seg_id", "source", "t_start", "t_end", "text")})

    def discard(self, seg_id: int) -> None:
        """事後發現是麥克風錄到對方的聲音（重複）：不整理。"""
        with self._lock:
            self._pending = [s for s in self._pending if s["seg_id"] != seg_id]

    def restore(self, segments: list[dict]) -> None:
        """會議結束後才補的（會後補辨識）：從資料庫還原已經寫過的重點，沒整理過的句子都排進來。"""
        covered = {s["seg_id"] for c in self.store.recap_calls() if c["status"] == "ok" for s in c["input"]["segments"]}
        with self._lock:
            self._prev = [{"t_start": r["t_start"], "text": r["text"]} for r in self.store.recaps()]
            self.count = len(self._prev)
            self._pending = [{k: s[k] for k in ("seg_id", "source", "t_start", "t_end", "text")} for s in segments
                             if s["kind"] in ("final", "recovered") and s.get("dup_of") is None and s["seg_id"] not in covered]

    # ---- 整理 ----
    def on_tick(self, t: float) -> None:
        """會議時間走到 t（每輪分析之後）：已經滿三分鐘的段落整理出來。"""
        self._run(math.floor(t / self.period) * self.period, t)

    def finish(self) -> None:
        """會議結束：剩下還沒整理的也整理。"""
        self._run(None, None)

    def _groups(self, upto: float | None) -> list[list[dict]]:
        """還沒整理的句子依三分鐘分段；內容太少的段落併到下一段。會議中最後一段還太少就先留著。"""
        with self._lock:
            segs = sorted((s for s in self._pending if upto is None or s["t_end"] < upto),
                          key=lambda s: (s["t_start"], s["seg_id"]))
        by: dict[int, list[dict]] = {}
        for s in segs:
            by.setdefault(int(s["t_start"] // self.period), []).append(s)
        groups: list[list[dict]] = []
        cur: list[dict] = []
        for w in sorted(by):
            cur += by[w]
            if w not in self._done and sum(len(s["text"]) for s in cur) >= MIN_CHARS:
                groups.append(cur)
                cur = []
        if cur and upto is None:
            if sum(len(s["text"]) for s in cur) >= FINAL_MIN_CHARS:
                groups.append(cur)
            else:   # 結束前的一兩句寒暄：不整理
                self._cover(cur)
        return groups

    def _cover(self, segs: list[dict]) -> None:
        ids = {s["seg_id"] for s in segs}
        with self._lock:
            self._pending = [s for s in self._pending if s["seg_id"] not in ids]

    def _run(self, upto: float | None, t: float | None) -> None:
        for segs in self._groups(upto):
            if upto is not None and self.is_offline():   # 會議結束時不管旗標，再試一次
                self._report("offline: 分析連不上，恢復後補上")
                return
            status = self._one(segs, t)
            if status == "ok":
                self._done |= {int(s["t_start"] // self.period) for s in segs}
                self._cover(segs)
                self._report("")
                continue
            key = segs[0]["seg_id"]
            if not status.startswith("offline:"):
                self._tries[key] = self._tries.get(key, 0) + 1
                if self._tries[key] >= MAX_TRIES:   # 放棄這一段，後面的照常整理
                    self.given_up += 1
                    self._cover(segs)
                    self._report(status)
                    continue
            self._report(status)
            return   # 留著，下一輪再試；後面的段落等這一段，順序才不會亂

    def _report(self, error: str) -> None:
        self.error = error
        self.on_status(recap_error=error, recap_given_up=self.given_up, recaps=self.count)

    def _one(self, segs: list[dict], t: float | None) -> str:
        """整理一段。回傳狀態：ok、offline: …、bad_output: …、error: …。"""
        with self._lock:
            previous = [dict(p) for p in self._prev[-PREVIOUS:]]
        t_start, t_end = segs[0]["t_start"], max(s["t_end"] for s in segs)
        inp = {"prompt_version": RECAP_VERSION, "title": self.title, "from": t_start, "to": t_end, "previous": previous,
               "segments": [{"seg_id": s["seg_id"], "source": s["source"], "t_start": s["t_start"], "text": s["text"]}
                            for s in segs]}
        t0 = time.perf_counter()
        raw, model, usage, status, points = None, getattr(self.llm, "name", ""), None, "ok", []
        try:
            res = self.llm.recap(inp)
            raw, model, usage = res.raw, res.model, res.usage
            points = parse_recap(raw, {s["seg_id"] for s in segs}, [p["text"] for p in self._prev])
        except Transient as e:
            status = f"offline: {e}"
        except BadOutput as e:
            status = f"bad_output: {e}"
            if e.usage:   # 拒答、沒有正常結束：也有計費
                model, usage = e.model or model, e.usage
        except Exception as e:   # 其他錯誤：這一段之後再試，逐字稿和分析不受影響
            status = f"error: {type(e).__name__}: {e}"
            log.warning("重點彙整失敗：%s", status)
        when = round(self.now(), 1) if self.now is not None else t
        call_id = self.store.add_recap_call(t=when, t_start=t_start, t_end=t_end, input_hash=input_hash(inp),
                                            prompt_version=RECAP_VERSION, model=model, input=inp, output=raw, status=status,
                                            latency_ms=int((time.perf_counter() - t0) * 1000), usage=usage)
        if usage:   # 格式錯的那次也有花錢
            self.add_usage(model, usage)
        if status != "ok":
            return status
        rows = self.store.add_recaps(call_id, [                      # 先存檔；時間是這一段涵蓋的範圍
            {"t": when, "t_start": t_start, "t_end": t_end, "source_seg": p["source_seg"], "text": p["text"]}
            for p in points])
        if rows:
            with self._lock:
                self._prev += [{"t_start": r["t_start"], "text": r["text"]} for r in rows]
                self.count += len(rows)
            self.publish({"type": "recaps", "recaps": rows})         # 再推送
        return status


class RecordedRecapper:
    """重播用：來源會議的重點在當時的會議時間照樣顯示，不連網、不花錢。"""
    name = "recorded"

    def __init__(self, store, source_store, *, publish: Callable[[dict], None] | None = None,
                 add_usage: Callable[[str, dict], None] | None = None):
        self.store = store
        self.publish = publish or (lambda msg: None)
        self.add_usage = add_usage or (lambda model, usage: None)
        rows: dict[int, list[dict]] = {}
        for r in source_store.recaps():
            rows.setdefault(r["call_id"], []).append(r)
        self.todo = sorted(((c, rows.get(c["id"], [])) for c in source_store.recap_calls()),
                           key=lambda x: (x[0]["t"] if x[0]["t"] is not None else math.inf, x[0]["id"]))

    def submit(self, seg: dict) -> None:
        pass

    def discard(self, seg_id: int) -> None:
        pass

    def on_tick(self, t: float) -> None:
        pass

    def finish(self) -> None:
        pass

    def advance(self, t: float) -> None:
        """會議時間走到 t：在 t 之前寫出的重點都顯示出來。"""
        while self.todo and (self.todo[0][0]["t"] if self.todo[0][0]["t"] is not None else math.inf) <= t:
            c, rows = self.todo.pop(0)
            call_id = self.store.add_recap_call(**{k: c[k] for k in (
                "t", "t_start", "t_end", "input_hash", "prompt_version", "model", "input", "output", "status",
                "latency_ms", "usage")})
            if c["usage"]:
                self.add_usage(c["model"], c["usage"])
            new = self.store.add_recaps(call_id, rows)
            if new:
                self.publish({"type": "recaps", "recaps": new})
