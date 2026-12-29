"""語音辨識的接縫。即時的實作是 live.LiveASR（本機 Breeze-ASR-25）。

辨識只輸出定稿，一句一個字典：
    {seg_id, source, t_start, t_end, text, cut_reason, kind, dup_of}
- source 是 "mic"（我）或 "sys"（對方）；時間是「會議開始後第幾秒」，以開始說話的時間為準。
- cut_reason：pause（停頓）、forced（講超過 6 秒後遇到小停頓就切）、max（第 9 秒硬切）、flush（會議結束時還在說）。
- kind 是 "final"；使用者按「跳到現在」時另有一句 "skip"，標示略過的秒數；暫停後繼續時另有一句 "pause"，標示暫停了多久；會後補做辨識的句子是 "recovered"。
  後兩種不送去分析。
- dup_of：麥克風錄到系統音訊的聲音時，指向重複的那句。
管線收到句子時會再加上 final_t（定稿時的會議時間），重播靠它重現每一輪的輸入。
"""
from __future__ import annotations

from typing import Callable, Protocol

Segment = dict
OnSegment = Callable[[Segment], None]


class ASR(Protocol):
    name: str
    sends_data: bool

    def start(self, on_segment: OnSegment) -> None: ...
    def stop(self) -> None: ...


def make_segment(seg_id: int, source: str, t_start: float, t_end: float, text: str,
                 cut_reason: str | None = None) -> Segment:
    return {"seg_id": seg_id, "source": source, "t_start": float(t_start), "t_end": float(t_end),
            "text": text, "cut_reason": cut_reason, "kind": "final", "dup_of": None}
