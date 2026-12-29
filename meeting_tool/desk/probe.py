"""問公司的模型服務「有哪些模型」「現在連不連得上」，以及從模型清單裡挑出設定精靈要列給使用者選的。

這裡不測模型「收哪些參數」：那是 stt.probe、chat.probe 的事（用真的辨識、分析程式送固定的測試內容，
它們自己會一步一步退到模型服務接受的送法）。設定精靈、啟動時的檢查、--check 都用同一套，沒有第二套要維護。

只用標準函式庫和 shared.py；連線的物件（gw）是呼叫的人給的。
"""
from __future__ import annotations

import re

from .shared import GatewayError, looks_like_claude

QUICK_SEC = 5.0
QUICK_OK = "連線正常"
# 這幾種算「連不上」：其他的錯誤（金鑰不對、沒有模型清單、伺服器出錯……）至少表示對面真的是模型服務
UNREACHABLE = frozenset({"timeout", "network", "cert", "redirect", "html"})
# 名稱看起來像語音辨識模型的
STT_NAMES = re.compile(r"whisper|asr|speech|stt|breeze|sensevoice|paraformer|transcri", re.IGNORECASE)
NOT_CHAT = re.compile(r"embed|bge|rerank|tts|image|vision-only", re.IGNORECASE)


def list_models(gw) -> list[dict]:
    """模型清單：[{"id": 名稱, "context": 一次能讀多少 token 或 None}]。失敗丟 GatewayError。"""
    return gw.models()


def quick(gw) -> tuple[bool, str]:
    """很快問一次（GET /models，最多 5 秒）：（連不連得上, 一句話）。
    連得上的時候那句話是「連線正常」；連不上的時候是原因（固定的句子）。
    沒有模型清單（404）、金鑰被拒絕這些都算連得上：後面各項檢查會說出真正的問題。"""
    try:
        gw.models(timeout=QUICK_SEC)
    except GatewayError as e:
        if e.kind in UNREACHABLE:
            return False, str(e)
    return True, QUICK_OK


def ids_of(models: list[dict]) -> list[str]:
    out: list[str] = []
    for m in models or []:
        mid = m.get("id") if isinstance(m, dict) else None
        if isinstance(mid, str) and mid and mid not in out:
            out.append(mid)
    return out


def _first(ids: list[str], word: str) -> str | None:
    return next((i for i in ids if word in i.lower()), None)


def stt_candidates(models: list[dict]) -> tuple[list[str], str | None]:
    """可以拿來做語音辨識的模型（名稱看起來像的），和建議的那一個：
    名稱有 breeze 的優先，再來是 whisper，都沒有就第一個。Claude 的模型不列。"""
    ids = [i for i in ids_of(models) if STT_NAMES.search(i) and not looks_like_claude(i)]
    return ids, (_first(ids, "breeze") or _first(ids, "whisper") or (ids[0] if ids else None))


def chat_candidates(models: list[dict]) -> tuple[list[str], str | None, list[str]]:
    """可以拿來分析的模型、建議的那一個（名稱有 qwen 的第一個；沒有就是 None）、
    還有 Claude 的模型（只列出來給使用者看，不能選）。語音辨識、embedding、rerank、語音合成、畫圖的不列。"""
    every = ids_of(models)
    ids = [i for i in every if not STT_NAMES.search(i) and not NOT_CHAT.search(i) and not looks_like_claude(i)]
    return ids, _first(ids, "qwen"), [i for i in every if looks_like_claude(i)]
