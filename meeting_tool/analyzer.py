"""分析：每 30 秒一輪，無狀態的單次呼叫，只新增條目。

語言模型是可替換的接縫：claude.ClaudeLLM（真的呼叫）、RecordedLLM（重播已存的輸出）、FakeLLM（測試用）、NullLLM（不分析）。

有兩套規則，看 Pipeline 的 version：
- "p1-0"：最早的骨架。每個區塊每輪各 1 則，沒有前文。舊會議重播時沿用，結果才對得上。
- "p3-0"：p0-8 的規則。可討論的點和相關知識每輪合計 1 則、每三分鐘最多 4 則；
  輸入加上 90 秒前文和已經解釋過的名詞；名詞小卡由模型另外回報（terms），程式檢查長度、重複、是否真的出現在逐字稿。
- "p3-1"：p3-0 改成兩個區塊各自有名額：每輪可討論的點、相關知識各最多 1 則，
  每三分鐘各最多 2 則（合計仍是 4 則）。合計 1 則時模型每次都挑可討論的點，相關知識一則都沒有。
- "p3-2"：p3-1 加上獨立的重複檢查（處理換句話說的重複）：本輪收下的條目和面板上已有的
  可討論的點、相關知識，另外問一次模型是不是在講同一件事，是的就丟掉。檢查失敗時照常收下。每次檢查存在 dedup_calls，
  重播時沿用。
- "p3-3"：p3-2 的重複檢查改版（dd-2）：提示加上兩條「不算重複」（相關知識回答了面板上的問題、不同系統問同一種
  問題），並改成 effort medium（low 的判定每次不太一樣）。
- "p3-4"：p3-3 加上斷網後補分析：斷網、逾時、服務忙碌（Transient）時逐字稿照常累積；恢復後先把之前
  每個三分鐘的內容各補分析一次（由舊到新，每區最多 1 則，條目標成 catchup），再跑本輪。同一個三分鐘內的短暫
  中斷照舊併到下一輪。格式錯誤這類失敗，補分析的那一段失敗 3 次就放棄。
- "p3-5"：p3-4 加上專案資料夾：每輪固定帶 README 和專案大綱，另外帶本輪搜到的片段
  （程式先用新逐字稿直接搜，模型上一輪提出的 lookups 當補充）。條目的出處要是本輪送出的片段、README 或釘選檔案；
  同一個片段引用過就不再收；條目提到的專案名稱（檔名、類別、文件編號）要在本輪送出的內容裡找得到，找不到整則丟掉。
  只有指定了專案資料夾的會議用這個版本。
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, Protocol

import logging

from . import dest

log = logging.getLogger(__name__)

PROMPT_VERSION = "p1-0"   # 舊規則
P3 = "p3-0"               # p0-8 的提示與規則，接到即時會議
P3_1 = "p3-1"             # 同上，但兩個區塊各自有名額
P3_2 = "p3-2"             # 同上，再加上獨立的重複檢查
P3_3 = "p3-3"             # 同上，重複檢查改版
P3_4 = "p3-4"             # 同上，加上斷網後補分析
P3_5 = "p3-5"             # 同上，加上專案資料夾
P3_6 = "p3-6"             # 同上，加上畫面截圖（只有開會時選了「截圖可以送給 Claude」的會議用；有沒有專案資料夾都可以）
P3_ALL = (P3, P3_1, P3_2, P3_3, P3_4, P3_5, P3_6)
DEDUP_VERSIONS = {P3_2: "dd-1", P3_3: "dd-2", P3_4: "dd-2", P3_5: "dd-2", P3_6: "dd-2"}  # 分析規則 → 重複檢查的版本
CATCHUP_VERSIONS = (P3_4, P3_5, P3_6)
PROJECT_VERSIONS = (P3_5, P3_6)
SCREEN_VERSIONS = (P3_6,)
SCREENS_PER_ROUND = 2     # 每輪帶最新的幾張截圖
ITEM_MAX_CHARS = 200      # p3-6：條目超過這麼長就丟掉（之前的 671 則最長 156 字）


def screen_ref(shot_id: int) -> str:
    """截圖的出處寫法。條目根據畫面寫的時候，project_ref 要和這個完全一樣（和釘選檔案、專案片段同一套比對）。"""
    return f"畫面#{shot_id}"


def pick_screens(shots: list[dict], round_t: float, before_t: float, n: int = SCREENS_PER_ROUND,
                 bad: frozenset | set = frozenset()) -> list[dict]:
    """第 round_t 秒這一輪要帶的截圖。只看存下來的欄位，即時和重播算出來一樣。
    1. 只看這一輪組輸入之前就登記的列（after_round < round_t；after_round 是登記當下已經組好輸入的最後一輪）。
    2. 最後一個「畫面中斷」記號（暫停、停止擷取、換視窗、視窗不見、會議結束）之前的截圖一律不帶：
       擷取停了之後才組的輸入不再帶畫面。被退回過的截圖（bad 記的是雜湊值）和中斷記號一樣，只取它之後的。
    3. 剩下的取擷取時間在 before_t（這一輪最後一句講完）之前的最新 n 張。"""
    rows = sorted((x for x in shots if x["after_round"] < round_t), key=lambda x: x["id"])
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].get("kind", "shot") != "shot" or rows[i]["sha"] in bad:
            rows = rows[i + 1:]
            break
    return [x for x in rows if x["t"] < before_t][-n:]


def screen_guard(text: str) -> str | None:
    """p3-6 的條目把關：畫面上的文字是別人的內容，可能含金鑰或叫模型做事的長段落。太長、疑似含金鑰的整則丟掉。"""
    from .pins import prose_secret
    if len(text) > ITEM_MAX_CHARS:
        return "too_long"
    if prose_secret(text):
        return "secret"
    return None


def term_guard(t: dict) -> str | None:
    """名詞小卡的把關：長度看整張卡；金鑰分開看名詞和解釋（「token：cl100k_base 切出來的單位」不是金鑰）。"""
    if len(f"{t['term']}：{t['gloss']}") > ITEM_MAX_CHARS:
        return "too_long"
    return screen_guard(t["term"]) or screen_guard(t["gloss"])


def grounded_lookups(lookups: list[str], inp: dict, outline: str) -> list[str]:
    """p3-6：模型想查的詞要是逐字稿講過的，或專案大綱裡本來就有的；畫面上的字不能指揮專案搜尋。"""
    said = " ".join(x["text"] for x in inp["context"] + inp["segments"]).casefold()
    outline = outline.casefold()
    return [q for q in lookups if q.casefold() in said or q.casefold() in outline]
CATCHUP_MAX_TRIES = 3   # 補分析的一段遇到「不是斷網」的失敗幾次就放棄
DEDUP_BLOCKS = ("discussion", "knowledge")
ROUND_SEC = 30
SETTLE_SEC = 3  # 每一輪只取這一輪開始前 3 秒就已定稿的句子，兩路晚到的留給下一輪
BLOCKS = ("discussion", "knowledge", "tech")
QUOTA = {"discussion": 1, "knowledge": 1, "tech": 1}
TOTAL_PER_ROUND = 1   # p3：可討論的點和相關知識每輪合計
WINDOW_SEC = 180
WINDOW_CAP = 4        # p3：每三分鐘最多幾則（名詞小卡不算）
BLOCK_ROUND_CAP = 1   # p3-1：每個區塊每輪
BLOCK_WINDOW_CAP = 2  # p3-1：每個區塊每三分鐘
CONTEXT_SEC = 90      # p3：前文，只供理解脈絡
TERMS_PER_ROUND = 1
TERM_MAX_CHARS = 60
# 美元／百萬 token（提示在 10 萬 token 以內）
PRICE = {"claude-haiku-5-5": {"input": 0.10, "cache_write": 0.125, "cache_read": 0.01, "output": 0.50},
         # 會後摘要用的模型：輸入 4、輸出 20、5 分鐘快取寫入 5、快取讀取 0.20（美元／百萬 token）
         "claude-opus-5-5": {"input": 4.00, "cache_write": 5.00, "cache_read": 0.20, "output": 20.00}}


class MissingRecording(Exception):
    """重播時找不到這份輸入對應的已存輸出。預設就是報錯，不自動重新呼叫 API。"""


class Transient(Exception):
    """暫時性的失敗：斷網、逾時、服務忙碌。等網路恢復後補做，不算放棄的次數。"""


class RecordedFailure(Exception):
    """重播時重現來源當時的失敗，狀態文字照原樣記下；格式錯這類失敗當時也有花錢，用量一起帶回來。"""

    def __init__(self, status: str, model: str | None = None, usage: dict | None = None):
        super().__init__(status)
        self.status, self.model, self.usage = status, model, usage


class BadOutput(Exception):
    """模型的回覆不能用（格式錯、拒答、沒有正常結束）。有回覆就有花錢：model、usage 一起帶回來記帳。"""

    def __init__(self, msg: str = "", model: str | None = None, usage: dict | None = None):
        super().__init__(msg)
        self.model, self.usage = model, usage


class ScreenMissing(BadOutput):
    """這一輪要帶的截圖讀不到或內容和紀錄不一樣：整輪不送出（狀態記成 not_sent）。"""


@dataclass
class LLMResult:
    raw: str
    model: str
    usage: dict


class LLM(Protocol):
    name: str
    sends_data: bool  # 這個實作會不會把資料送出電腦

    def analyze(self, inp: dict, input_hash: str) -> LLMResult: ...


class RecordedLLM:
    """從另一場會議的資料庫讀出已存的輸出。不連網、不花錢。"""
    name = "recorded"
    sends_data = False

    def __init__(self, source_store):
        self.source = source_store
        self._used: dict[str, int] = {}  # 同一個輸入用到第幾次（同一段可能先失敗、之後才成功）

    def analyze(self, inp: dict, input_hash: str) -> LLMResult:
        rows = self.source.find_calls_by_hash(input_hash)
        k = self._used.get(input_hash, 0)
        self._used[input_hash] = k + 1
        if k >= len(rows):
            raise MissingRecording(
                f"第 {inp['round_t']:.0f} 秒這一輪的輸入（{input_hash[:12]}）在來源資料庫裡沒有對應的輸出。"
                "提示或處理流程改過之後，舊的紀錄就對不上；要重新產生必須明確指定用真的模型。")
        row = rows[k]
        if row["status"] != "ok":  # 當時失敗（斷網、格式錯）：重播也照樣失敗，之後的補分析才會一樣
            raise RecordedFailure(row["status"], row["model"], row["usage"] or None)
        return LLMResult(row["output"], row["model"], row["usage"])

    def check_duplicates(self, inp: dict, input_hash: str) -> LLMResult:
        row = self.source.find_dedup_by_hash(input_hash)
        if row is None:
            raise MissingRecording(f"重複檢查的輸入（{input_hash[:12]}）在來源資料庫裡沒有對應的輸出。")
        if row["status"] != "ok":  # 當時檢查失敗、照常收下；重播也一樣（狀態、用量照原樣）
            raise RecordedFailure(row["status"], row["model"], row["usage"] or None)
        return LLMResult(row["output"], row["model"], row["usage"])


class NullLLM:
    """不分析，每輪回傳空的結果。名詞表照常顯示。"""
    name = "none"
    sends_data = False

    def analyze(self, inp: dict, input_hash: str) -> LLMResult:
        return LLMResult('{"items": []}', "none", {})


class FakeLLM:
    """測試用：每輪針對第一句產生一則固定格式的條目。"""
    name = "fake"
    sends_data = False

    def analyze(self, inp: dict, input_hash: str) -> LLMResult:
        seg = inp["segments"][0]
        items = [{"block": "discussion", "text": f"（假資料）關於第 {seg['seg_id']} 句可以問什麼？",
                  "source_seg": seg["seg_id"], "project_ref": ""}]
        return LLMResult(json.dumps({"items": items}, ensure_ascii=False), "fake", {})

    def check_duplicates(self, inp: dict, input_hash: str) -> LLMResult:
        res = [{"candidate": i + 1, "reason": "", "duplicate_of": 0} for i in range(len(inp["candidates"]))]
        return LLMResult(json.dumps({"results": res}), "fake", {})


def build_input(round_t: float, new_segs: list[dict], panel: list[dict]) -> dict:
    return {
        "prompt_version": PROMPT_VERSION,
        "round_t": round_t,
        "quota": QUOTA,
        "panel": [{"id": p["id"], "block": p["block"], "text": p["text"]} for p in panel],
        "segments": [{"seg_id": s["seg_id"], "source": s["source"], "t_start": s["t_start"], "text": s["text"]} for s in new_segs],
    }


def input_hash(inp: dict) -> str:
    return hashlib.sha256(json.dumps(inp, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def parse_output(raw: str) -> list[dict]:
    """格式檢查。不合格就整輪丟棄，下一輪自然會涵蓋。"""
    try:
        d = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as e:
        raise BadOutput(f"不是合法的 JSON：{e}") from e
    if not isinstance(d, dict) or not isinstance(d.get("items"), list):
        raise BadOutput("缺少 items 陣列")
    out = []
    for it in d["items"]:
        if not isinstance(it, dict) or it.get("block") not in BLOCKS or not isinstance(it.get("text"), str):
            raise BadOutput(f"條目格式不對：{str(it)[:80]}")
        seg = it.get("source_seg")
        out.append({"block": it["block"], "text": it["text"].strip(),
                    "source_seg": seg if isinstance(seg, int) else None,
                    "project_ref": it.get("project_ref") if isinstance(it.get("project_ref"), str) else ""})
    return out


def _norm(text: str) -> str:
    return re.sub(r"[\s，。、；：！？,.;:!?「」『』（）()\"']+", "", text).lower()


def accept_items(raw_items: list[dict], panel: list[dict], seg_by_id: dict[int, dict]) -> tuple[list[dict], dict]:
    """程式端的把關：空白、配額、重複、來源句。編號由資料庫給。"""
    accepted: list[dict] = []
    stats = {"empty": 0, "over_quota": 0, "duplicate": 0, "bad_seg": 0}
    count = {b: 0 for b in BLOCKS}
    for it in raw_items:
        n = _norm(it["text"])
        if not n:
            stats["empty"] += 1
            continue
        if count[it["block"]] >= QUOTA[it["block"]]:
            stats["over_quota"] += 1
            continue
        if any(p["block"] == it["block"] and difflib.SequenceMatcher(None, n, _norm(p["text"])).ratio() > 0.85
               for p in panel + accepted):
            stats["duplicate"] += 1
            continue
        it = dict(it)
        seg = seg_by_id.get(it["source_seg"])
        if seg is None:
            stats["bad_seg"] += 1
            it["source_seg"] = None
        it["source_t"] = seg["t_start"] if seg else None
        count[it["block"]] += 1
        accepted.append(it)
    return accepted, stats


def parse_terms(raw: str) -> list[dict]:
    """p3 的輸出另有 terms（名詞小卡）。沒有就是空的；格式不對整輪丟棄。"""
    d = json.loads(raw)
    out = []
    for t in d.get("terms") or []:
        if not isinstance(t, dict) or not isinstance(t.get("term"), str) or not isinstance(t.get("gloss"), str):
            raise BadOutput(f"名詞格式不對：{str(t)[:80]}")
        seg = t.get("source_seg")
        out.append({"term": t["term"].strip(), "gloss": t["gloss"].strip(), "source_seg": seg if isinstance(seg, int) else None})
    return out


def term_key(text: str) -> str:
    return re.sub(r"[\s\-_./]+", "", text).lower()


def term_aliases(term: str) -> set[str]:
    """「Cache（快取）」→ {"cache", "快取"}。CI/CD 這種寫法不拆開。"""
    parts = re.split(r"[（）()／]| / ", term)
    return {term_key(x) for x in parts if term_key(x)}


def near_repeat(aliases: set[str], explained: set[str]) -> bool:
    """拼法幾乎一樣的名詞當作已經解釋過，例如辨識錯的 Vector Databass 對上 Vector Database。
    一個包含另一個的不算（deterministic 和 non-deterministic 是不同的東西）。"""
    return any(min(len(a), len(k)) >= 6 and abs(len(a) - len(k)) <= 2 and a not in k and k not in a
               and difflib.SequenceMatcher(None, a, k).ratio() >= 0.85 for a in aliases for k in explained)


def accept_terms(raw_terms: list[dict], seg_by_id: dict[int, dict], explained: set[str]) -> tuple[list[dict], dict]:
    """名詞小卡：數量、長度、已解釋過、名詞真的出現在送出的逐字稿（新逐字稿或前文）裡。"""
    accepted: list[dict] = []
    stats = {"empty": 0, "over_quota": 0, "too_long": 0, "repeat_term": 0, "not_in_transcript": 0, "bad_seg": 0}
    heard = term_key(" ".join(s["text"] for s in seg_by_id.values()))
    for t in raw_terms:
        aliases = term_aliases(t["term"])
        why = None
        if not aliases or not t["gloss"]:
            why = "empty"
        elif len(accepted) >= TERMS_PER_ROUND:
            why = "over_quota"
        elif len(t["gloss"]) > TERM_MAX_CHARS:
            why = "too_long"
        elif aliases & explained or near_repeat(aliases, explained):
            why = "repeat_term"
        elif not any(a in heard for a in aliases):  # 模型自己改寫或猜的名詞
            why = "not_in_transcript"
        if why:
            stats[why] += 1
            continue
        seg = seg_by_id.get(t["source_seg"])
        if seg is None:
            stats["bad_seg"] += 1
        explained |= aliases
        accepted.append({"block": "tech", "kind": "llm", "text": f"{t['term']}：{t['gloss']}", "term": t["term"],
                         "source_seg": seg["seg_id"] if seg else None, "source_t": seg["t_start"] if seg else None,
                         "project_ref": ""})
    return accepted, stats


def accept_items_p3(raw_items: list[dict], panel: list[dict], seg_by_id: dict[int, dict], total_cap: int | None = None,
                    caps: dict[str, int] | None = None, refs: set[str] = frozenset(),
                    verify: Callable[[dict], str | None] | None = None) -> tuple[list[dict], dict]:
    """p3-0：兩個區塊合計 total_cap 則；p3-1：每個區塊各 caps[區塊] 則。
    有出處的條目，出處要和本輪送出的釘選檔案或專案片段（refs）完全一樣，對不上的整則丟掉。
    沒有釘選檔案也沒有專案資料時 refs 是空的，有出處的條目一律丟掉。
    verify 是專案資料夾的查證（p3-5）：回傳丟掉的原因，沒問題回傳 None。被丟掉的不佔名額。"""
    accepted: list[dict] = []
    stats = {"empty": 0, "over_quota": 0, "duplicate": 0, "bad_seg": 0, "bad_ref": 0, "wrong_block": 0}
    for it in raw_items:
        if it["block"] not in ("discussion", "knowledge"):
            stats["wrong_block"] += 1
            continue
        n = _norm(it["text"])
        if not n:
            stats["empty"] += 1
            continue
        same = sum(1 for a in accepted if a["block"] == it["block"])
        full = same >= caps.get(it["block"], 0) if caps is not None else (len(accepted) >= total_cap or same > 0)
        if full:
            stats["over_quota"] += 1
            continue
        if any(p["block"] == it["block"] and difflib.SequenceMatcher(None, n, _norm(p["text"])).ratio() > 0.85
               for p in panel + accepted):
            stats["duplicate"] += 1
            continue
        if it.get("project_ref") and it["project_ref"].strip() not in refs:
            stats["bad_ref"] += 1
            continue
        why = verify(it) if verify is not None else None
        if why:
            stats[why] = stats.get(why, 0) + 1
            continue
        it = dict(it)
        it["project_ref"] = (it.get("project_ref") or "").strip()
        seg = seg_by_id.get(it["source_seg"])
        if seg is None:
            stats["bad_seg"] += 1
            it["source_seg"] = None
        it["source_t"] = seg["t_start"] if seg else None
        accepted.append(it)
    return accepted, stats


def dedup_input(panel: list[dict], cands: list[dict], version: str) -> dict:
    """重複檢查的輸入：面板上的可討論的點、相關知識，加上本輪的候選條目。"""
    return {"prompt_version": version,
            "panel": [{"id": p["id"], "block": p["block"], "text": p["text"]} for p in panel if p["block"] in DEDUP_BLOCKS],
            "candidates": [{"block": c["block"], "text": c["text"]} for c in cands]}


def parse_dedup(raw: str, n: int, panel_ids: set[int]) -> dict[int, int]:
    """回傳 {候選的索引（從 0 起）: 重複的面板條目編號}。編號對不上的判定不算。"""
    data = json.loads(raw)
    res = data.get("results") if isinstance(data, dict) else None
    if not isinstance(res, list):
        raise BadOutput("重複檢查的輸出沒有 results")
    out: dict[int, int] = {}
    for r in res:
        if not isinstance(r, dict):
            continue
        c, d = r.get("candidate"), r.get("duplicate_of")
        if type(c) is int and 1 <= c <= n and type(d) is int and d in panel_ids:
            out[c - 1] = d
    return out


def cost_of(model: str, usage: dict | None) -> float:
    p = PRICE.get(model)
    if not p or not usage:
        return 0.0
    return sum(usage.get(k, 0) * p[k] for k in p) / 1e6


def cost_known(model: str, usage: dict | None) -> float | None:
    """和 cost_of 一樣，但模型不在價格表時回 None（花費「無法計算」，不能當成 0）。沒有用量就是 0。"""
    if not usage:
        return 0.0
    if model not in PRICE:
        return None
    return cost_of(model, usage)


def stored_cost(store) -> dict:
    """從資料庫算這場的花費：會議中的呼叫、會後摘要分開，價格表沒有的模型記次數（檢視已結束的會議時用）。"""
    out = {"meeting": 0.0, "summary": 0.0, "unknown": 0}
    for r in store.usage_rows():
        c = cost_known(r["model"], r["usage"])
        if c is None:
            out["unknown"] += 1
            continue
        out["summary" if r["kind"] == "summary" else "meeting"] += c
    return out


TOKEN_KEYS = ("input", "cache_write", "cache_read", "output")
USAGE_KINDS = ("analysis", "dedup", "translate", "ask", "recap")


def cache_saving(model: str, usage: dict | None) -> float:
    """和完全不用快取相比省下的錢。寫入快取比一般輸入貴，只寫不讀時是負的。"""
    p = PRICE.get(model)
    if not p or not usage:
        return 0.0
    cw, cr = usage.get("cache_write", 0), usage.get("cache_read", 0)
    return ((cw + cr) * p["input"] - cw * p["cache_write"] - cr * p["cache_read"]) / 1e6


class Pipeline:
    """on_segment() 依序做「存檔、推送、排入待分析」；tick() 在會議時間跨過 30 秒的倍數時跑一輪分析。

    重播時兩者由同一條執行緒依序呼叫。即時會議時 on_segment() 在辨識執行緒、tick() 在計時執行緒；
    tick() 呼叫語言模型時不持有鎖，辨識不會被分析拖住（原則 2）。

    即時會議傳入 now（會議時鐘），每句定稿時記下 final_t。tick(R) 只取 t_end < R 而且 final_t < R + 3 的句子，
    重播時依 final_t 的順序餵句子，就能重現即時會議每一輪的輸入。
    """

    def __init__(self, store, llm: LLM, publish: Callable[[dict], None] | None = None, glossary=None,
                 now: Callable[[], float] | None = None, version: str = PROMPT_VERSION, translator=None):
        if version not in (PROMPT_VERSION, *P3_ALL):
            raise ValueError(f"不認得的分析規則版本：{version}")
        if version in DEDUP_VERSIONS and not hasattr(llm, "check_duplicates"):
            raise ValueError(f"{version} 需要能做重複檢查的模型")
        self.version = version
        self.translator = translator  # translate.Translator；英文句子另外翻成中文，不影響分析
        self.asker = None              # ask.Asker / RecordedAsker；手動提問，不影響分析
        self.recapper = None           # recap.Recapper / RecordedRecapper；每三分鐘的重點彙整，不影響分析
        self.after_replay = None       # 重播：逐字稿都送完、最後幾輪跑完之後要做的事（重做會後補分析、沿用會後摘要）
        self.replay_marks = None       # 重播：summary 的 RecordedMarks，★ 標記在當時的會議時間照樣出現
        self.pins: list[dict] = []     # 釘選檔案（pins.meta：檔名、雜湊值、出處、token 數）：開會前選好、會議中不變，每輪都帶
        self.pin_texts: dict[str, str] = {}   # 釘選檔案的全文（雜湊值 → 文字）：查證條目提到的專案名稱時用
        self.project = None            # project.Project：專案資料夾（p3-5）。每輪固定帶 README 與大綱，另外搜尋片段
        self._lookups: list[str] = []  # p3-5：模型上一輪想查的詞，下一輪搜尋時用
        self._cited: set[str] = set()  # p3-5：已經被條目引用過的專案片段，同一段不再收
        self.screens: list[dict] = []  # p3-6：截圖與「畫面中斷」記號（store.SHOT_COLS），依登記的先後
        self.replay_screens: list[dict] | None = None   # 重播：來源會議的截圖列，由 replay.run_replay 照時間送進來
        self._shot_id = 0              # 最後一筆截圖列的編號
        self._round_seen = 0.0         # 已經組好輸入的最後一輪；截圖登記時記下來，之後才組輸入的輪次看得到它
        self._screens_bad: set[str] = set()   # 帶過、而那次呼叫不是因為斷網而失敗的截圖：之後不再帶（不讓一張圖卡住每一輪）
        self.seen: list[dict] = []       # p3：所有送去分析的句子，用來取前文
        self.explained: set[str] = set()  # p3：已經解釋過的名詞（比對用的寫法）
        self.explained_names: list[str] = []
        self.window: dict[tuple[int, str], int] = {}  # p3：（第幾個三分鐘, 區塊）已經收了幾則
        self._catchup_tries: dict[int, int] = {}       # p3-4：補分析的某個三分鐘「不是斷網」的失敗次數
        self._failed_ids: set[int] = set()              # 分析失敗（或因斷網沒送出）、還沒補上的句子
        self.store = store
        self.now = now
        self.llm = llm
        self.publish = publish or (lambda msg: None)
        self.glossary = glossary  # glossary.Matcher：固定名詞表，由程式直接產生名詞小卡
        self._glossary_done: set[int] = set()
        self._lock = threading.Lock()
        self.pending: list[dict] = []
        self.panel: list[dict] = []
        self.status = {
            "meeting_t": 0.0, "segments": 0, "items": 0, "rounds": 0,
            "last_round_t": None, "last_round_ok": None, "consecutive_failures": 0, "last_error": "",
            "llm": llm.name, "sends_data": llm.sends_data or bool(translator and translator.sends_data),
            "dest": dest.of(llm),   # 送到哪一家、哪一台主機（不連網、重播是 None）：面板照這個寫資料去向
            "cost_usd": 0.0, "running": True, "dedup_errors": 0,
            "usage": {k: dict.fromkeys(TOKEN_KEYS, 0) for k in USAGE_KINDS}, "cache_saved_usd": 0.0,
            "offline": False, "unanalyzed": 0, "catching_up": False, "gave_up_segments": 0,
            "ask": False,   # 現在能不能手動提問（即時會議、用 Claude 分析時）
            "translate": translator.name if translator else "",
            "recap": "", "recap_error": "", "recap_given_up": 0, "recaps": 0,   # 重點彙整：版本（沒開是空字串）、失敗、則數
            "paused": False, "paused_at": None,   # 即時會議暫停中（沒有在收音），從第幾秒開始
            # 畫面截圖：這場會議的截圖會不會送給 Claude（p3-6）、被退回而不再帶的張數。擷取的狀態（screen_state 等）由
            # screen.ScreenWatcher 開始擷取之後才放進來，沒開過就沒有這些欄位
            "screen_send": version in SCREEN_VERSIONS, "screen_rejected": 0,
        }
        self._tick_lock = threading.Lock()  # 同時只跑一輪
        self._last_tick: float | None = None   # 跑過的最後一輪（flush_rounds 不重跑同一輪）
        self.replay_flush_from: float | None = None   # 重播：來源會議收尾的第一輪（meta flush_from），由 build 放進來

    def _push_status(self) -> None:
        self.publish({"type": "status", "status": dict(self.status)})

    def update_status(self, **kw) -> None:
        with self._lock:
            self.status.update(kw)
            self._push_status()

    def add_usage(self, kind: str, model: str, usage: dict | None) -> None:
        """翻譯的用量也算進本場會議的累計花費。"""
        with self._lock:
            self._add_usage(kind, model, usage)

    def _add_usage(self, kind: str, model: str, usage: dict | None) -> None:
        """累計花費、各類呼叫的 token 數、快取省下的錢。持有 self._lock。
        用量換成新的 dict 而不是原地改，推送出去的狀態不會在別的執行緒裡被改到。"""
        if not usage:
            return
        self.status["cost_usd"] = round(self.status["cost_usd"] + cost_of(model, usage), 6)
        self.status["cache_saved_usd"] = round(self.status["cache_saved_usd"] + cache_saving(model, usage), 6)
        old = self.status["usage"]
        self.status["usage"] = {**old, kind: {t: old[kind][t] + int(usage.get(t) or 0) for t in TOKEN_KEYS}}

    def on_segment(self, seg: dict) -> None:
        translate = recap = False
        with self._lock:
            if self.now is not None and seg.get("final_t") is None:
                seg = {**seg, "final_t": round(self.now(), 3)}
            self.store.add_segment(seg)                       # 先存檔
            self.status["segments"] += 1
            self.status["meeting_t"] = max(self.status["meeting_t"], seg["t_end"])
            self.publish({"type": "segment", "segment": seg})  # 再推送
            if seg.get("kind", "final") == "final" and seg.get("dup_of") is None:
                self.pending.append(seg)                      # 最後排入待分析；重複和「略過」的不分析
                self.seen.append(seg)
                translate = self.translator is not None
                recap = self.recapper is not None
        if translate:
            self.translator.submit(seg)  # 放鎖之後才交給翻譯：它會回報狀態，回報要拿這把鎖
        if recap:
            self.recapper.submit(seg)

    def on_screen(self, shot: dict) -> dict:
        """畫面擷取的執行緒呼叫（檔案已經寫好）；重播時由 replay.run_replay 照來源的順序呼叫。
        編號和 after_round 在鎖裡面給：之後才組輸入的輪次才看得到這一筆（pick_screens）。"""
        with self._lock:
            if shot.get("id") is None:
                shot = {**shot, "id": self._shot_id + 1}
            if shot.get("after_round") is None:   # 重播沿用來源的
                shot = {**shot, "after_round": self._round_seen}
            # 時間一律存成小數：從資料庫讀回來也是小數，重播時輸入的雜湊才對得上
            shot = {"kind": "shot", "path": "", "sha": "", "width": 0, "height": 0, "bytes": 0, "media_type": "",
                    "reason": "", **shot, "t": float(shot["t"]), "after_round": float(shot["after_round"])}
            self.store.add_screenshot(shot)                    # 先存檔：寫不進去就丟例外，什麼都沒改
            self._shot_id = max(self._shot_id, int(shot["id"]))
            self.screens.append(shot)
            try:
                self.publish({"type": "screen", "screen": shot})   # 再推送：推不出去不影響登記
            except Exception:
                log.exception("推送截圖失敗")
        return shot

    def mark_dup(self, seg_id: int, dup_of: int) -> None:
        """麥克風那一路的句子事後發現和系統音訊重複：標記、不刪，之後的分析略過它。"""
        with self._lock:
            self.store.set_dup(seg_id, dup_of)
            self.pending = [s for s in self.pending if s["seg_id"] != seg_id]
            self.publish({"type": "dup", "seg_id": seg_id, "dup_of": dup_of})
        if self.recapper is not None:
            self.recapper.discard(seg_id)

    def tick(self, round_t: float) -> dict | None:
        with self._tick_lock:
            self._last_tick = round_t if self._last_tick is None else max(self._last_tick, round_t)
            res = self._tick(round_t)
            self._recap(lambda r: r.on_tick(round_t))   # 滿三分鐘就整理一段重點；這一輪的條目已經推送出去了
            return res

    def _recap(self, fn: Callable) -> None:
        if self.recapper is None:
            return
        try:
            fn(self.recapper)
        except Exception as e:   # 重點彙整出錯不能拖垮分析
            log.exception("重點彙整失敗")
            self.update_status(recap_error=f"error: {type(e).__name__}: {e}")

    def _tick(self, round_t: float) -> dict | None:
        with self._lock:
            self.status["meeting_t"] = max(self.status["meeting_t"], round_t)
            new = [s for s in self.pending if s["t_end"] < round_t
                   and (s.get("final_t") is None or s["final_t"] < round_t + SETTLE_SEC)]
            if not new:
                self._push_status()
                return None
            new.sort(key=lambda s: (s["t_start"], s["seg_id"]))  # 兩路依開始時間合併
            cards = []
            if self.glossary is not None:  # 先跑名詞表：不連網，模型失敗也照樣顯示
                cards = self.glossary.feed([s for s in new if s["seg_id"] not in self._glossary_done], round_t)
                self._glossary_done |= {s["seg_id"] for s in new}
            seen = list(self.seen)   # 這次所有輸入的前文都用同一份，晚到的句子不會讓重播對不上
            chunks = self._catchup_chunks(round_t, new) if self.version in CATCHUP_VERSIONS else []
        if not chunks:
            return self._round(round_t, new, cards, seen)
        # p3-4：斷網恢復後，先由舊到新把之前每個三分鐘補分析一次，再跑本輪
        later = {s["seg_id"] for _, segs in chunks for s in segs}
        live = [s for s in new if s["seg_id"] not in later]
        result = None
        self.update_status(catching_up=True)
        try:
            for w, segs in chunks:
                result = self._round(round_t, segs, cards, seen, catchup=w)
                cards = []
                if result["status"].startswith("offline:"):
                    with self._lock:  # 網路還沒好：剩下的段落和本輪都留著，下一輪再補
                        self._failed_ids |= {s["seg_id"] for s in new}
                    return result
                if result["status"] != "ok":
                    self._catchup_failed(w, segs, result["status"])
        finally:
            self.update_status(catching_up=False)
        if live:
            result = self._round(round_t, live, cards, seen)
        return result

    def _catchup_chunks(self, round_t: float, new: list[dict]) -> list[tuple[int, list[dict]]]:
        """之前分析失敗、而且屬於本輪之前的三分鐘的句子，依三分鐘分段。持有 self._lock。
        只看失敗過的句子：辨識落後才晚到的句子照舊併進本輪，不會變成補分析。"""
        cur = int((round_t - ROUND_SEC) // WINDOW_SEC)
        by: dict[int, list[dict]] = {}
        for s in new:
            w = int(s["t_end"] // WINDOW_SEC)
            if w < cur and s["seg_id"] in self._failed_ids:
                by.setdefault(w, []).append(s)
        return sorted(by.items())

    def _catchup_failed(self, w: int, segs: list[dict], status: str) -> None:
        """補分析的一段遇到不是斷網的失敗（例如格式錯）：重試幾次後放棄，不讓同一段卡住後面。"""
        with self._lock:
            self._catchup_tries[w] = self._catchup_tries.get(w, 0) + 1
            if self._catchup_tries[w] < CATCHUP_MAX_TRIES:
                return
            ids = {s["seg_id"] for s in segs}
            self.pending = [s for s in self.pending if s["seg_id"] not in ids]
            self._failed_ids -= ids
            self.status["gave_up_segments"] += len(ids)
            self.status["unanalyzed"] = len(self.pending)
            log.warning("第 %d 個三分鐘補分析失敗 %d 次，放棄 %d 句：%s", w, CATCHUP_MAX_TRIES, len(ids), status)
            self._push_status()

    def _round(self, round_t: float, new: list[dict], cards: list[dict], seen: list[dict],
               catchup: int | None = None, why: str = "catchup") -> dict:
        """跑一次分析並存檔。catchup 是補分析時那一段的三分鐘編號；why 是補分析的原因
        （"catchup" 斷網後補分析、"recovered" 會後補辨識的句子），條目的 kind 就填它。"""
        proj = None
        if self.project is not None and self.version in PROJECT_VERSIONS:   # 搜尋不持有鎖，辨識照常存句子
            with self._lock:
                lookups = list(self._lookups)
            proj = self.project.for_round(round_t, new, lookups)
        with self._lock:
            if self.version in P3_ALL:
                inp, ctx, w = self._input_p3(round_t, new, seen, catchup, why, proj)
            else:
                inp, ctx, w = build_input(round_t, new, self.panel), [], None
            h = input_hash(inp)
        # 呼叫語言模型時不持有鎖，辨識執行緒照常存句子
        t0 = time.perf_counter()
        raw, model, usage, status, accepted, stats, terms = None, self.llm.name, None, "ok", [], {}, []
        latency, dd = None, None
        try:
            res = self.llm.analyze(inp, h)
            latency = int((time.perf_counter() - t0) * 1000)
            raw, model, usage = res.raw, res.model, res.usage
            if self.version in P3_ALL:
                with self._lock:
                    refs = {p["ref"] for p in inp.get("pinned", [])} | {screen_ref(x["id"]) for x in inp.get("screens", [])}
                    if proj is not None:
                        refs |= self.project.fixed_refs() | {x["ref"] for x in proj["snippets"]}
                    accepted, stats = accept_items_p3(parse_output(raw), self.panel, {s["seg_id"]: s for s in new},
                                                      inp.get("total_cap"), inp.get("caps"), refs,
                                                      self._verify_fn(inp, proj))
                    raw_terms = parse_terms(raw)
                    if self.version in SCREEN_VERSIONS:   # 名詞小卡也不能夾帶畫面上的金鑰
                        raw_terms = [t for t in raw_terms if not term_guard(t)]
                    terms, tstats = accept_terms(raw_terms, {s["seg_id"]: s for s in ctx + new}, self.explained)
                    stats = {**stats, **{"term_" + k: v for k, v in tstats.items()}}
                    panel_dk = [p for p in self.panel if p["block"] in DEDUP_BLOCKS]
                if self.version in DEDUP_VERSIONS:
                    accepted, dd = self._dedup(accepted, panel_dk)
                    stats["semantic_duplicate"] = dd["dropped"] if dd else 0
            else:
                accepted, stats = accept_items(parse_output(raw), self.panel, {s["seg_id"]: s for s in new})
        except MissingRecording:
            raise
        except ScreenMissing as e:     # 截圖讀不到：整輪沒有送出
            status = f"not_sent: {e}"
        except RecordedFailure as e:   # 重播：當時的失敗照原樣重現
            status, model, usage = e.status, e.model or model, e.usage
        except Transient as e:          # 斷網、逾時、服務忙碌：恢復後補分析
            status = f"offline: {e}"
        except (BadOutput, json.JSONDecodeError) as e:
            status = f"bad_output: {e}"
            if getattr(e, "usage", None):   # 拒答、沒有正常結束：也有計費
                model, usage = e.model or model, e.usage
        except Exception as e:  # 其他錯誤：放棄這一輪，逐字稿不受影響
            status = f"error: {type(e).__name__}: {e}"
        if latency is None:
            latency = int((time.perf_counter() - t0) * 1000)
        with self._lock:
            call_id = self.store.add_llm_call(round_t=round_t, input_hash=h, prompt_version=self.version, model=model,
                                              input=inp, output=raw, status=status, latency_ms=latency, usage=usage)
            ok = status == "ok"
            self._add_usage("analysis", model, usage)   # 格式錯的那次也有花錢
            if ok and dd is not None:
                self.store.add_dedup_call(call_id=call_id, **{k: dd[k] for k in (
                    "input_hash", "prompt_version", "model", "input", "output", "status", "dropped", "latency_ms", "usage")})
                self._add_usage("dedup", dd["model"], dd["usage"])
                if dd["status"] != "ok":
                    self.status["dedup_errors"] += 1
            rows: list[dict] = []
            if ok:
                if catchup is not None:   # 補分析的條目在面板上標出來，時間是原本講到的時候
                    for it in accepted + terms:
                        it["kind"] = why
                rows = self.store.add_items(call_id, accepted + terms) if accepted or terms else []
                if w is not None:
                    for it in accepted:
                        self.window[(w, it["block"])] = self.window.get((w, it["block"]), 0) + 1
                self.explained_names += [t["term"] for t in terms]
                if proj is not None:   # 模型想查的詞下一輪用；引用過的片段記下來
                    from .project import clean_lookups
                    try:
                        self._lookups = clean_lookups(json.loads(raw).get("lookups"))
                        if inp.get("screens"):   # 這一輪看了畫面：畫面上的字不能指揮搜尋
                            self._lookups = grounded_lookups(self._lookups, inp, self.project.outline)
                    except (json.JSONDecodeError, AttributeError):
                        self._lookups = []
                    snip = {x["ref"] for x in proj["snippets"]}
                    self._cited |= {it["project_ref"] for it in accepted if it.get("project_ref") in snip}
                if self.glossary is not None:  # 模型解釋過的名詞，名詞表就不再顯示
                    for it in accepted + terms:
                        if it["block"] == "tech":
                            self.glossary.mark_known(it["text"].split("：", 1)[0])
                done = {s["seg_id"] for s in new}
                self.pending = [s for s in self.pending if s["seg_id"] not in done]
                self._failed_ids -= done
                self.status["consecutive_failures"] = 0
                self.status["last_error"] = ""
                self.status["offline"] = False
            else:  # 這一輪的句子留在待分析清單，下一輪一起涵蓋（p3-4 跨過三分鐘的話分段補分析）
                self._failed_ids |= {s["seg_id"] for s in new}
                self.status["consecutive_failures"] += 1
                self.status["last_error"] = status
                self.status["offline"] = status.startswith("offline:")
                if inp.get("screens") and not status.startswith("offline:"):
                    # 模型拒答、截圖讀不到、格式錯：下一輪同樣的句子不帶這幾張重試，回到同一頁也不再帶。
                    # 只看存下來的狀態，重播算出來一樣
                    self._screens_bad |= {x["sha"] for x in inp["screens"]}
                    self.status["screen_rejected"] = len(self._screens_bad)
            if cards:
                rows += self.store.add_items(call_id, cards)
            self.panel += rows
            self.status.update(rounds=self.status["rounds"] + 1, last_round_t=round_t, last_round_ok=ok,
                               items=len(self.panel), unanalyzed=len(self.pending))
            if rows:
                self.publish({"type": "items", "round_t": round_t, "items": rows})
            if inp.get("screens"):   # 面板標出這一輪帶了哪幾張截圖、有沒有送出去（成功或失敗都推送）
                from .store import screen_use_status
                self.publish({"type": "screens_sent", "use": {"call_id": call_id, "t": round_t,
                                                               "ids": [x["id"] for x in inp["screens"]],
                                                               "status": screen_use_status(status)}})
            if proj is not None:   # 面板列出這一輪的查詢詞和送出的片段
                self.publish({"type": "search", "search": {"id": f"round:{call_id}", "t": round_t, "kind": "round",
                                                            "queries": proj["queries"],
                                                            "refs": [x["ref"] for x in proj["snippets"]]}})
            self._push_status()
            return {"call_id": call_id, "status": status, "items": rows, "filter_stats": stats}

    def _verify_fn(self, inp: dict, proj: dict | None) -> Callable[[dict], str | None] | None:
        """條目的查證：專案資料夾的（p3-5 起）加上畫面截圖版本的把關（p3-6）。呼叫時持有 self._lock。
        p3-6：太長、疑似含金鑰的丟掉；這一輪帶了截圖時，來源句不是本輪新逐字稿的也丟掉（只根據畫面寫的條目不收）。"""
        pv = self._verifier(inp, proj) if proj is not None else None
        if self.version not in SCREEN_VERSIONS:
            return pv
        ids = {x["seg_id"] for x in inp["segments"]} if inp.get("screens") else None

        def verify(it: dict) -> str | None:
            why = screen_guard(it["text"])
            if why is None and ids is not None and it.get("source_seg") not in ids:
                why = "no_seg"
            return why or (pv(it) if pv is not None else None)
        return verify

    def _verifier(self, inp: dict, proj: dict) -> Callable[[dict], str | None]:
        """專案資料夾的查證。呼叫時持有 self._lock。
        - 同一個片段已經被面板上的條目引用過：不再收（同一段規定不會一寫再寫）。
        - 條目提到專案裡的名稱（檔名、類別、函式、文件編號），本輪送出的內容和逐字稿裡卻找不到：
          模型只在大綱看到名字、沒看到內容，講的沒辦法查證，整則丟掉。"""
        from .project import unverified
        snip = {x["ref"] for x in proj["snippets"]}
        sent = "\n".join(
            [f"{x['ref']} {x['title']}\n{x['body']}" for x in proj["snippets"]]
            + [self.project.readme["ref"] + "\n" + self.project.readme["text"] if self.project.readme else ""]
            + [f"{p['name']}\n{self.pin_texts.get(p['sha'], '')}" for p in inp.get("pinned", [])]
            + [x["text"] for x in inp["context"]] + [x["text"] for x in inp["segments"]])
        names, cited = self.project.names, self._cited
        shots = {screen_ref(x["id"]) for x in inp.get("screens", [])}

        def verify(it: dict) -> str | None:
            ref = (it.get("project_ref") or "").strip()
            if ref in snip and ref in cited:
                return "repeat_ref"
            if ref not in shots and unverified(it["text"], names, sent):   # 根據畫面寫的：名稱出現在畫面上，查不到
                return "unverified"
            return None
        return verify

    def _dedup(self, accepted: list[dict], panel_dk: list[dict]) -> tuple[list[dict], dict | None]:
        """p3-2 起：另外問一次模型，候選條目是不是在講面板上已經有的事，是的就丟掉。
        檢查失敗時照常收下：寧可偶爾重複，也不要因為斷線就少了條目。不持有鎖。"""
        cands = [it for it in accepted if it["block"] in DEDUP_BLOCKS]
        if not cands or not panel_dk:
            return accepted, None
        dinp = dedup_input(panel_dk, cands, DEDUP_VERSIONS[self.version])
        rec = {"input": dinp, "input_hash": input_hash(dinp), "prompt_version": dinp["prompt_version"], "model": self.llm.name,
               "output": None, "usage": None, "status": "ok", "dropped": 0}
        t0 = time.perf_counter()
        try:
            res = self.llm.check_duplicates(dinp, rec["input_hash"])
            rec.update(output=res.raw, model=res.model, usage=res.usage)
            dups = parse_dedup(res.raw, len(cands), {p["id"] for p in panel_dk})
        except MissingRecording:
            raise
        except RecordedFailure as e:   # 重播：當時的失敗照原樣重現
            rec["status"], dups = e.status, {}
            if e.usage:
                rec.update(model=e.model or rec["model"], usage=e.usage)
        except (BadOutput, json.JSONDecodeError) as e:
            rec["status"], dups = f"bad_output: {e}", {}
            if getattr(e, "usage", None):   # 拒答、沒有正常結束：也有計費
                rec.update(model=e.model or rec["model"], usage=e.usage)
        except Exception as e:  # 逾時、斷網等
            rec["status"], dups = f"error: {type(e).__name__}: {e}", {}
        rec["latency_ms"] = int((time.perf_counter() - t0) * 1000)
        drop = {id(cands[i]) for i in dups}
        rec["dropped"] = len(drop)
        return [it for it in accepted if id(it) not in drop], rec

    def _input_p3(self, round_t: float, new: list[dict], seen: list[dict], catchup: int | None = None,
                  why: str = "catchup", proj: dict | None = None) -> tuple[dict, list[dict], int]:
        """p0-8 的輸入：面板、前文、新逐字稿、已解釋過的名詞、本輪名額。呼叫時持有 self._lock。
        補分析時名額算在那一段原本的三分鐘，前文取那一段之前的 90 秒。"""
        if catchup is None:
            lo = round_t - ROUND_SEC
            w = int(lo // WINDOW_SEC)
        else:
            lo = min(s["t_start"] for s in new)
            w = catchup
        ids = {s["seg_id"] for s in new}
        ctx = [s for s in seen if s["seg_id"] not in ids and lo - CONTEXT_SEC <= s["t_end"] < lo]
        ctx.sort(key=lambda s: (s["t_start"], s["seg_id"]))
        names = list(self.explained_names)
        if self.glossary is not None:  # 名詞表顯示過或正在排隊的，也算已經解釋過
            for e in self.glossary.known():
                self.explained |= {term_key(a) for a in e.aliases}
                if e.term not in names:
                    names.append(e.term)
        inp = {
            "prompt_version": self.version, "round_t": round_t,
            "panel": [{"id": p["id"], "block": p["block"], "text": p["text"]} for p in self.panel if p["block"] != "tech"],
            "context": [{"seg_id": s["seg_id"], "t_start": s["t_start"], "text": s["text"]} for s in ctx],
            "segments": [{"seg_id": s["seg_id"], "source": s["source"], "t_start": s["t_start"], "text": s["text"]} for s in new],
            "explained": names,
            "terms_cap": TERMS_PER_ROUND, "tech_on": True,
        }
        if self.pins:   # 沒有釘選檔案時不加這一欄，舊會議的輸入雜湊不變
            inp["pinned"] = [{k: p[k] for k in ("name", "sha", "ref")} for p in self.pins]
        if proj is not None:   # p3-5：固定帶的內容只記雜湊值（全文在 project_data 表）；片段整包存進輸入，重播不必重新搜尋
            inp["project"] = self.project.meta()
            inp["queries"] = proj["queries"]
            inp["snippets"] = proj["snippets"]
        if self.version in SCREEN_VERSIONS and catchup is None:   # 補分析（斷網後、會後）不帶截圖
            shots = pick_screens(self.screens, round_t, max(s["t_end"] for s in new), bad=self._screens_bad)
            self._round_seen = max(self._round_seen, float(round_t))   # 這之後才登記的截圖，這一輪看不到
            if shots:   # 沒有截圖的輪次不加這一欄
                inp["screens"] = [{"id": x["id"], "t": x["t"], "sha": x["sha"], "w": x["width"], "h": x["height"]}
                                  for x in shots]
        if catchup is not None:
            inp["catchup"] = {"from": round(min(s["t_start"] for s in new), 1), "to": round(max(s["t_end"] for s in new), 1)}
            if why != "catchup":   # 斷網後補分析的輸入不變
                inp["catchup"]["why"] = why
        if self.version == P3:
            used = sum(v for (ww, _), v in self.window.items() if ww == w)
            inp["total_cap"] = max(0, min(TOTAL_PER_ROUND, WINDOW_CAP - used))
        else:
            inp["caps"] = {b: max(0, min(BLOCK_ROUND_CAP, BLOCK_WINDOW_CAP - self.window.get((w, b), 0)))
                           for b in ("discussion", "knowledge")}
        return inp, ctx, w

    def flush_rounds(self, next_round: float) -> float:
        """會議結束：從 next_round 起一輪一輪跑，直到某一輪涵蓋了所有還沒分析的句子。回傳下一輪的時間。
        即時會議和重播都用這個收尾，兩邊的最後幾輪才會一樣。
        即時會議結束時分析執行緒可能還在跑某一輪：先等它做完，從它的下一輪開始，不重跑同一輪。
        從哪一輪開始收尾記在 meta flush_from：重播在這之前照即時會議一樣每 30 秒跑一輪（replay.run_replay）。"""
        with self._tick_lock:
            if self._last_tick is not None:
                next_round = max(next_round, self._last_tick + ROUND_SEC)
        self.store.set_meta("flush_from", str(float(next_round)))
        while True:
            with self._lock:
                covered = all(s["t_end"] < next_round and (s.get("final_t") is None or s["final_t"] < next_round + SETTLE_SEC)
                              for s in self.pending)
            self.tick(next_round)
            next_round += ROUND_SEC
            if covered:
                with self._tick_lock:
                    self._recap(lambda r: r.finish())   # 最後不滿三分鐘的那一段也整理
                return next_round

    def finish(self) -> None:
        with self._lock:
            self.status["running"] = False
            self._push_status()
