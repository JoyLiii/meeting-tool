"""一場會議的內容送到哪裡：哪一家、哪一台主機、哪個模型。

開會時記進會議資料（meta 的 dest），之後的補分析、會後摘要、匯出和畫面文字都看這筆紀錄，不用模型名稱猜，
也不看「現在」設定的是哪一家。對不上就不送，絕不自動換一家。"""
from __future__ import annotations

import json
from urllib.parse import urlsplit

ANTHROPIC, ANTHROPIC_HOST = "anthropic", "api.anthropic.com"
GATEWAY = "gateway"   # 公司小程式版：公司的模型服務。只有這一種紀錄多一欄 origin（scheme://host[:port]）
LOCAL = ("", "none", "fake", "recorded")   # 不會送出資料的模型名稱（analyzer.py 的 NullLLM、FakeLLM、RecordedLLM）


class DestMismatch(Exception):
    """現在連到的不是這場會議開會時送去的地方。"""


def host_of(llm) -> str:
    """模型實際連到哪一台主機（ANTHROPIC_BASE_URL 可能把位址改掉）。查不到是空字串，由呼叫端拒絕，不能當成 Anthropic。"""
    client = getattr(llm, "client", None)
    try:
        return (urlsplit(str(getattr(client, "base_url", ""))).hostname or "") if client is not None else ""
    except ValueError:
        return ""


def of(llm) -> dict | None:
    """這個模型會把資料送到哪裡；不會送出資料的是 None。"""
    if llm is None or not getattr(llm, "sends_data", False):
        return None
    d = {"provider": getattr(llm, "provider", ""), "host": host_of(llm), "model": getattr(llm, "name", "")}
    if d["provider"] == GATEWAY:   # 公司的模型服務：連位址一起記（同一個主機名稱換了連接埠、https 換成 http 都算另一個地方）
        d["origin"] = str(getattr(getattr(llm, "client", None), "origin", "") or "")
    return d


def _stored(raw: str) -> dict | None:
    """存在會議資料裡的一筆去向；讀不懂是 None。有 origin（公司的模型服務才有）就帶著，沒有的和以前一樣只有三欄。"""
    try:
        d = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    out = {k: str(d.get(k) or "") for k in ("provider", "host", "model")}
    if isinstance(d.get("origin"), str) and d["origin"]:
        out["origin"] = d["origin"]
    return out


def recorded(meta: dict) -> dict | None:
    """這場會議開會時送到哪裡；不連網、匯入、重播的是 None。
    有這筆紀錄以前的會議只有模型名稱：那時只有 Claude 一種，claude- 開頭的就是 Anthropic。"""
    raw = meta.get("dest")
    if raw:
        d = _stored(raw)
        if d is not None:
            return d
        return {"provider": "", "host": "", "model": meta.get("llm") or ""}   # 壞掉了：當成不知道，不能當成 Anthropic
    llm = meta.get("llm") or ""
    return {"provider": ANTHROPIC, "host": ANTHROPIC_HOST, "model": llm} if llm.startswith("claude-") else None


def same(a: dict | None, b: dict | None) -> bool:
    """同一家、同一台主機（模型可以不同）。不知道主機的一律不算。
    兩邊都記了位址（origin，公司的模型服務才有）時，位址也要一樣。"""
    if not (a and b and a["host"] and a["provider"] and (a["provider"], a["host"]) == (b["provider"], b["host"])):
        return False
    oa, ob = a.get("origin"), b.get("origin")
    return not (oa and ob) or oa == ob


def label(d: dict | None) -> str:
    """給人看的去向。"""
    if d is None:
        return "沒有送出"
    return "Anthropic" if d["host"] == ANTHROPIC_HOST else d["host"] or "不明的主機"


def _where(d: dict) -> str:
    """對不上時給人看的去向：有記位址的（公司的模型服務）寫位址，兩個位址哪裡不同才看得出來；其他和 label 一樣。"""
    return d.get("origin") or label(d)


def require_same(meta: dict, *models) -> None:
    """會後要替這場補分析、補翻譯之前檢查：每個會送出資料的模型都要連到開會時的那一家、那一台。"""
    want = recorded(meta)
    for m in models:
        got = of(m)
        if got is not None and not same(want, got):
            was = f"這場開會時送到 {_where(want)}" if want else "這場沒有記下開會時送到哪裡"
            raise DestMismatch(f"{was}，現在連到的是 {_where(got)}；沒有把內容送過去")


# ---- 語音送到哪裡（公司小程式版）----
def recorded_asr(meta: dict) -> dict | None:
    """這場會議開會時語音送到哪裡；在這台電腦辨識的是 None。壞掉的紀錄當成不知道（主機是空字串）。"""
    raw = meta.get("asr_dest")
    if not raw:
        return None
    d = _stored(raw)
    return d if d is not None else {"provider": "", "host": "", "model": meta.get("asr") or ""}


def asr_terms(meta: dict) -> str:
    """語音送出去辨識的會議，會前列的專有名詞有沒有跟著送："1" 都有、"part" 只有一部分的句子、"0" 沒有
    （模型服務不收）。沒有列專有名詞是空字串。沒有這筆紀錄的當成有送：寧可多寫，不能把送出去的寫成沒送。"""
    if not meta.get("hotwords"):
        return ""
    v = meta.get("hotwords_sent")
    return v if v in ("0", "part") else "1"


def said_claude(store) -> bool:
    """公司小程式版的會議：存下來的呼叫紀錄裡，有沒有哪一次是「模型服務回報這次是 Claude 回答的」。
    有的話，那一次送出去的內容已經交給 Claude 了（那次執行之內程式就不再送），匯出的「資料去向」要照實寫。
    只認那一次本身（CLAUDE_SAID）：開關扳下之後被擋住、根本沒有送出去的呼叫存的是另一句（CLAUDE_STOPPED），不算，
    不然別場會議觸發的停用會讓這一場被寫成「內容已經交給 Claude」。
    只有公司模型服務的會議才問（呼叫端先看 is_gateway）。"""
    from .desk.shared import CLAUDE_SAID
    return any(CLAUDE_SAID in (c.get("status") or "")
               for rows in (store.llm_calls(), store.translate_calls(), store.dedup_calls(), store.ask_calls(),
                            store.recap_calls(), store.summary_calls()) for c in rows)


def is_gateway(meta: dict) -> bool:
    """這場是公司小程式版開的（語音或逐字稿送到公司的模型服務）。"""
    return recorded_asr(meta) is not None or (recorded(meta) or {}).get("provider") == GATEWAY


def plain_http(d: dict | None) -> bool:
    """這筆去向是不是沒有加密的連線（只有公司的模型服務的紀錄才有 origin）。"""
    return bool(d) and str(d.get("origin", "")).startswith("http://")


def require_same_asr(meta: dict, recognizer) -> None:
    """補做辨識之前：會送出語音的辨識，一定要送到這場開會時的那一個位址。"""
    got = of(recognizer)
    if got is None:   # 在這台電腦辨識：不會送出，不用比
        return
    want = recorded_asr(meta)
    if same(want, got):
        return
    was = f"這場開會時語音送到 {_where(want)}" if want else "這場開會時語音沒有送出去（在電腦上辨識）"
    raise DestMismatch(f"{was}，現在會送到 {_where(got)}；沒有把錄音送過去")
