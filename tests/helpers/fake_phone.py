"""假手機：照協定打包紀錄（meeting_tool.room.pack_record），交給真的 RoomStream.ingest。不碰真的網路、麥克風。

- 序號所有種類一起連續；聲音每筆最多 0.5 秒，同一個 epoch 裡頭尾相接；開始收音（繼續、中斷之後）時 epoch 加一。
- 每筆記下「手機什麼時候有這筆」（ready，電腦的會議時間）：聲音照手機自己的取樣時鐘算，drift > 1 表示手機的時鐘比電腦快。
- 網路：post() 一次送一批（從 send_from 開始、最多 limit 筆、只送已經錄好的）；可以讓回應掉了（drop_response）、
  同一個請求送兩次（duplicate），或用 take() 先取好幾批再照任意順序送（批次順序顛倒）。
- 收到回應時照 recorder.js 的做法：durable_seq 以前的刪掉，need_from 有值就從那裡重送，否則從 next_seq 接著送。
"""
from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass

import numpy as np

from meeting_tool import room as rm
from meeting_tool.capture import SR

BLOCK = SR // 2


def new_stream_id() -> str:
    return base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode("ascii")


def tone(sec: float, *, freq: float = 440.0, start: int = 0, amp: float = 0.3) -> np.ndarray:
    """測試用的正弦波（int16）。start：第一個樣本在整條聲音裡的位置，接起來的幾段才連續。"""
    k = np.arange(start, start + int(round(sec * SR)))
    return (np.sin(2 * np.pi * freq * k / SR) * amp * 32767).astype(np.int16)


@dataclass
class Rec:
    seq: int
    type: int
    epoch: int
    s: int
    n: int
    data: bytes      # 打包好的整筆
    ready: float     # 手機有這筆的時候（電腦的會議時間，秒）
    pcm: np.ndarray | None = None


class FakePhone:
    def __init__(self, *, stream_id: str | None = None, drift: float = 1.0, block: int = BLOCK):
        self.stream_id = stream_id or new_stream_id()
        self.drift, self.block = drift, block
        self.seq = 0
        self.epoch = 0
        self.pos = 0          # 下一個聲音樣本的位置（手機的座標）
        self.t = 0.0          # 手機現在錄到哪裡（電腦的會議時間，秒）
        self.recs: list[Rec] = []
        self.acked = -1       # 電腦確認寫進硬碟的最大序號
        self.send_from = 0
        self.replies: list[dict] = []
        self.errors: list[rm.RoomError] = []
        self.requests = 0

    # ---- 錄音 ----
    def _add(self, type: int, s: int, payload=b"", *, reason: int = 0, pcm=None) -> int:
        data = rm.pack_record(type, self.seq, self.epoch, s, payload, reason=reason)
        n = len(pcm) if pcm is not None else len(payload) if isinstance(payload, (bytes, bytearray)) else 0
        self.recs.append(Rec(self.seq, type, self.epoch, s, n, data, self.t, pcm))
        self.seq += 1
        return self.seq - 1

    def audio(self, pcm: np.ndarray, *, s: int | None = None) -> list[int]:
        """錄一段聲音：從 s（預設接著上一段）開始，每筆最多 block 個樣本。手機的時間照 drift 往前走。"""
        if s is not None:
            self.pos = s
        out = []
        for i in range(0, len(pcm), self.block):
            part = np.asarray(pcm[i:i + self.block], np.int16)
            self.t += len(part) / (SR * self.drift)
            out.append(self._add(rm.AUDIO, self.pos, part, pcm=part))
            self.pos += len(part)
        return out

    def wait(self, sec: float) -> None:
        """手機的時間過去，但沒有錄（例如暫停中、被中斷）。"""
        self.t += sec

    def pause(self, *, s: int | None = None) -> int:
        return self._add(rm.PAUSE, self.pos if s is None else s)

    def resume(self, s: int, *, reason: int = 0) -> int:
        """（重新）開始收音：新的 epoch，從 s 開始。"""
        self.epoch += 1
        self.pos = s
        return self._add(rm.RESUME, s, reason=reason)

    def interrupt(self, s: int, reason: int) -> int:
        """中斷之後重新開始收音：新的 epoch，先送中斷原因，聲音從 s 接著錄。"""
        self.epoch += 1
        self.pos = s
        return self._add(rm.INTERRUPT, s, reason=reason)

    def new_epoch(self, s: int) -> None:
        """不送任何紀錄就換 epoch（例如會議開始時，或測試不照協定的手機）。"""
        self.epoch += 1
        self.pos = s

    def mark(self, note: str = "", *, s: int | None = None) -> int:
        return self._add(rm.MARK, self.pos if s is None else s, note.encode("utf-8"))

    def status(self, doc: dict) -> int:
        return self._add(rm.STATUS, self.pos, json.dumps(doc, ensure_ascii=False).encode("utf-8"))

    def end(self) -> int:
        return self._add(rm.ENDED, self.pos)

    # ---- 送出 ----
    def pending(self) -> list[Rec]:
        """還沒確認的。"""
        return [r for r in self.recs if r.seq > self.acked]

    def take(self, *, limit: int = 60, upto: float | None = None, start: int | None = None) -> tuple[list[Rec], bytes]:
        """取一批：從 start（預設 send_from）開始、已經錄好的（ready <= upto）、最多 limit 筆。會推進 send_from。"""
        start = self.send_from if start is None else start
        batch = [r for r in self.recs if r.seq >= start and (upto is None or r.ready <= upto + 1e-9)][:limit]
        if batch:
            self.send_from = batch[-1].seq + 1
        return batch, b"".join(r.data for r in batch)

    def send(self, room: rm.RoomStream, body: bytes, *, drop_response: bool = False, started: float | None = None):
        """把一個請求交給電腦。回應（或 RoomError）；drop_response 時手機收不到（照樣回傳給測試看）。"""
        self.requests += 1
        try:
            res = room.ingest(body, started=started)
        except rm.RoomError as e:
            if not drop_response:
                self.errors.append(e)
                if e.body:
                    self._handle(e.body)
            return e
        if not drop_response:
            self.replies.append(res)
            self._handle(res)
        return res

    def post(self, room: rm.RoomStream, *, limit: int = 60, upto: float | None = None, drop_response: bool = False,
             duplicate: bool = False, started: float | None = None):
        """送一批。duplicate：同一個請求到了兩次（逾時重送和原本的都到了），手機看到的是第二個回應。"""
        sent_from = self.send_from
        _, body = self.take(limit=limit, upto=upto)
        if drop_response:   # 回應掉了：手機不知道送到沒，下次從同一個地方重送
            res = self.send(room, body, drop_response=True, started=started)
            self.send_from = sent_from
            return res
        if duplicate:
            self.send(room, body, drop_response=True, started=started)
        return self.send(room, body, started=started)

    def flush(self, room: rm.RoomStream, *, limit: int = 60, upto: float | None = None, max_requests: int = 1000) -> int:
        """一直送到沒有東西可送（或電腦不收）。回傳送了幾個請求。"""
        n = 0
        while n < max_requests:
            if not [r for r in self.recs if r.seq >= self.send_from and (upto is None or r.ready <= upto + 1e-9)]:
                return n
            res = self.post(room, limit=limit, upto=upto)
            n += 1
            if isinstance(res, rm.RoomError):
                return n
        raise AssertionError("送不完")

    def _handle(self, j: dict) -> None:
        if isinstance(j.get("durable_seq"), int) and j["durable_seq"] >= 0:
            self.acked = max(self.acked, j["durable_seq"])
        if isinstance(j.get("need_from"), int):
            self.send_from = j["need_from"]
        else:
            nxt = j.get("next_seq") if isinstance(j.get("next_seq"), int) else self.send_from
            self.send_from = max(nxt, self.acked + 1)

    # ---- 給測試核對 ----
    def audio_of(self, seqs=None) -> np.ndarray:
        """送出的聲音照序號接起來（seqs 不給就是全部）。"""
        parts = [r.pcm for r in self.recs if r.type == rm.AUDIO and (seqs is None or r.seq in seqs)]
        return np.concatenate(parts) if parts else np.zeros(0, np.int16)
