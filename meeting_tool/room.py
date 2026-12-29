"""手機收音：上傳協定的紀錄、每個串流的狀態（去重、時間軸、確認、給手機的指令），
以及電腦端的音源 RoomSet（照 capture.DeviceSet 的介面，接到 live.LiveASR）。

協定（手機的 recorder.js 打包出一模一樣的位元組；tests/data/room_vectors.json 是兩邊共用的測試向量）：
- 上傳的內容是一串紀錄。每筆 = 24 位元組小端序標頭 + 內容：
  magic "MT"、ver u8 = 1、type u8、seq u32、epoch u32、s u32、n u16、codec u8、reason u8、reserved u32 = 0。
- type：1 聲音、2 暫停、3 繼續、4 ★、5 結束、6 手機狀態、7 中斷原因。
- seq：每個串流從 0 開始，所有種類一起連續編號。epoch：手機每次（重新）開始收音加一，會議開始是 0。
- s：會議時間軸上的樣本位置（16 kHz）。聲音是第一個樣本的位置；事件是發生的位置。樣本 s 的會議時間 = T0 + s / 16000。
- n：聲音的樣本數 1..8000；★ 備註的 UTF-8 位元組數 <= 800；手機狀態的 UTF-8 JSON 位元組數 <= 4000；其他是 0。
- codec：0 = 16 kHz 單聲道 int16（其他一律 400）。reason：只有 3 和 7 能帶（REASONS），其他是 0。
- 同一個 epoch 裡的聲音頭尾相接。繼續（3）是新 epoch 的第一筆、帶這個 epoch 的起點；中斷原因（7）在中斷之後新 epoch 的
  第一段聲音之前，說明前面那段缺口的原因。暫停（2）：手機停麥克風。結束（5）：手機錄到的都送出了。
- 格式不對（magic、ver、長度、n、codec、保留欄位）整個請求回 400，什麼都不做。

時間軸（用樣本位置，不用抵達時間）：
- 每個 epoch 一個位移（樣本）。交給 LiveASR 的時間是 T0 + (位置 + 位移) / 16000，不看抵達時間，
  所以 StreamClock 不會補靜音、不會重設起點（網路慢、卡住、一次補送、重送都一樣）。
- 新 epoch 的第一筆比已經寫到的位置（tl）早：整段往後挪，不剪掉新錄的聲音。比 tl 晚：中間是缺口，
  1 秒以內補零，超過 1 秒交給 LiveASR 一個缺口（逐字稿一行、換新檔），原因用前面那筆中斷原因（7）。
- 新 epoch 的第一筆超前現在 5 秒以上：挪到現在（前面算缺口）；同一個 epoch 之後還超前 5 秒以上就回 429。
- T0 在 open() 取（LiveASR 剛把會議時間歸零，所以 T0 幾乎是 0，取到毫秒）。StreamClock 的第一塊因此落在它 0.1 秒的
  容許範圍內，不必先寫 T0 秒的零，也不會被補靜音。

確認：LiveASR 把聲音寫進暫存音檔並 fsync、事件存進資料庫之後才推進 durable_seq，回呼 RoomSet.written；
這裡先把那一筆處理完時的時間軸寫進 meta room_acked（資料庫是 synchronous=FULL），才把 durable_seq 回給手機。

伺服器怎麼用：
- 開始會議：streams.create(stream_id, label=, agc=, codec=) → RoomSet(rs) 當 devices 交給 build_live、runner.start()
  （LiveASR 會呼叫 attach、open），再 room.bind(meeting_id)，回應 rs.start_info()。開始失敗就 streams.remove(rs)。
  同一個 stream_id 重送：目前那場的 rs.key == stream_key(stream_id) 就回 rs.start_info()。
- 上傳：rs = streams.find(X-Stream)（None → 403），rs.ingest(body, started=請求開始的 mono 時間)；
  RoomError → 狀態碼 e.code、內容 {"detail": e.detail, **(e.body or {})}。
- 狀態：rs.info()。電腦、iPad 的按鈕：rs.connected()、rs.set_cmd(kind)、rs.wait_cmd(id, 秒)、rs.cmd_state(id)。

補傳（會議結束之後、或程式重啟過才送到的錄音）：
- 那一場不是進行中的會議時，上傳交給 LateRoom：從 meta room（串流的雜湊、T0）和 room_acked（確認到的那一筆之後的時間軸）
  接回一個 RoomStream（RoomStream.restore），聲音和事件改交給 LateWriter，直接寫進那一場：新的暫存音檔（xb、下一個沒用過的
  檔號、標成還沒辨識），暫停、繼續、缺口寫成逐字稿的那一行（時間照樣本位置），★ 照樣記下。不辨識、不分析、不送出任何東西，
  之後由使用者在「沒有正常結束的會議」按「補做辨識」（live.recover 靠檔案之間的時間差 GAP_SEC 分開）。
- 去重：序號 <= room_acked 的是重送；確認過的那個 epoch 在確認位置之前的樣本丟掉（不往後挪）。第一次真的要寫時，
  暫存音檔照登記的順序接起來超過確認的長度（k）的部分截掉：那一段沒確認過，手機還留著，會照樣重送。
- 每個請求寫完、fsync 之後才確認（回應裡的 durable_seq），照樣記進 meta room_acked。收到「結束」就關檔、清掉 room_pending。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import re
import struct
import threading
import time
import weakref
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import numpy as np

from . import store as st
from .asr import make_segment
from .capture import SR, ChunkWriter, StreamClock
from .live import ACK, END, GAP, MARK_AT, PAUSE_AT, RESUME_AT, span_text

log = logging.getLogger("meeting_tool.room")

HEADER = struct.Struct("<2sBBIIIHBBI")   # magic, ver, type, seq, epoch, s, n, codec, reason, reserved
assert HEADER.size == 24
MAGIC, VERSION = b"MT", 1
AUDIO, PAUSE, RESUME, MARK, ENDED, STATUS, INTERRUPT = range(1, 8)
TYPE_NAMES = {AUDIO: "audio", PAUSE: "pause", RESUME: "resume", MARK: "mark", ENDED: "end", STATUS: "status",
              INTERRUPT: "interrupt"}
AUDIO_MAX, MARK_MAX, STATUS_MAX = 8000, 800, 4000
U32 = 2 ** 32 - 1
MAX_BODY = 1_200_000          # 一個請求最多 1.2 MB（手機一次最多送 60 筆，約 1 MB）
FUTURE = 5 * SR               # 聲音的位置不能超前現在 5 秒以上
ZERO_FILL = SR                # 缺口 1 秒以內補零；超過就是缺口（逐字稿一行、換新檔）
LINK_SLOW, LINK_LOST = 3.0, 10.0   # 最後一次收到請求的開始時間：3 秒內正常、10 秒內慢、超過算中斷
CMD_KINDS = ("pause", "resume", "stop")
# 中斷原因（type 3、7 的 reason）：寫進逐字稿那一行「〔手機收音中斷 N（原因），這段沒有錄到〕」
REASONS = {0: "原因不明", 1: "切到背景或鎖定螢幕", 2: "來電、Siri 或其他程式中斷", 3: "網頁重新整理或關閉",
           4: "麥克風靜音或換了輸入裝置", 5: "網路中斷", 6: "其他原因"}
# 收音的是哪一種（RoomStream.kind，記在 meta room 的 recorder；沒記的是 phone）：
# phone 是手機、平板的瀏覽器（家用）；browser 是公司版會議電腦的瀏覽器。協定一樣，只有存下來、匯出的用字不同
KINDS = ("phone", "browser")
REASONS_BROWSER = {0: "原因不明", 1: "分頁被蓋住或縮到最小", 2: "收音被打斷", 3: "網頁重新整理或關閉",
                   4: "麥克風被拔掉或換了裝置", 5: "網路中斷", 6: "其他原因"}
# 手機狀態（type 6 的 JSON）只留這些欄位，型別不對就不收：面板看得到，不能讓手機塞任意內容進來
PHONE_TEXT = {"state": 40, "device": 120}
PHONE_NUM = ("unsent_sec", "level_db")
PHONE_BOOL = ("wake_lock", "idb_ok", "agc")
_STREAM_ID = re.compile(r"[A-Za-z0-9_-]{22}")
LATE = "這場會議已經結束，還沒送到的錄音留在手機上"
# 補傳
LATE_IDLE = 10.0   # 最後一個補傳請求之後這麼多秒內算「正在補傳」：補做辨識、刪除這場要等（伺服器看）
GONE = "這場會議已經不在了（刪除了），錄音留在手機上"
NOT_ROOM = "這場不是手機收音的會議"
NOT_THIS = "這個收音串流不是這場會議的"
NO_TIMELINE = "這場只記下確認到第幾筆、沒有時間軸，沒辦法接著補傳；錄音留在手機上"
RETRY = "補傳暫時寫不進去，請稍候再送"
# 補傳的回應（state 是 late）多帶 why：那一場沒有正常結束（沒有 ended_at）、也不是進行中，就是電腦的程式重新啟動過
# （當掉、重開機）。手機收到時不自己結束：照樣錄、照樣送進那一場（之後補做辨識），請使用者自己決定要不要開新的一場。
# 沒有 why 的 late 是電腦按了停止（手機離線時仍要結束）：手機結束收音、送完剩下的。
WHY_RESTARTED = "restarted"
_CHUNK = re.compile(r"room_(\d+)\.pcm")


class RoomError(Exception):
    """給伺服器轉成 HTTP 回應：code 是狀態碼，detail 是給人看的原因，body 是要一起回的欄位（例如 429 的 s_now）。"""

    def __init__(self, code: int, detail: str, body: dict | None = None):
        super().__init__(detail)
        self.code, self.detail, self.body = code, detail, body


class _TooEarly(Exception):
    def __init__(self, ahead: int):
        self.ahead = ahead


# ---- 紀錄 ----
@dataclass(frozen=True)
class Record:
    type: int
    seq: int
    epoch: int
    s: int
    n: int
    reason: int = 0
    payload: bytes = b""

    def pcm(self) -> np.ndarray:
        return np.frombuffer(self.payload, "<i2").astype(np.int16)

    def text(self) -> str:
        return self.payload.decode("utf-8", errors="replace")   # ★ 不因為一個壞掉的位元組就不見


def pack_raw(*, type: int, seq: int, epoch: int, s: int, n: int = 0, payload: bytes = b"", magic: bytes = MAGIC,
             ver: int = VERSION, codec: int = 0, reason: int = 0, reserved: int = 0) -> bytes:
    """照欄位原樣打包，不檢查（產生不合法的測試向量用）。"""
    return HEADER.pack(magic, ver, type, seq, epoch, s, n, codec, reason, reserved) + bytes(payload)


def pack_record(type: int, seq: int, epoch: int, s: int, payload=b"", *, reason: int = 0) -> bytes:
    """打包一筆合法的紀錄。payload：聲音是 int16 的陣列（或已經是小端序的位元組），★ 和狀態是文字或位元組。
    欄位超出範圍丟 ValueError。"""
    if type not in TYPE_NAMES:
        raise ValueError(f"紀錄種類不對：{type}")
    for name, v in (("seq", seq), ("epoch", epoch), ("s", s)):
        if not isinstance(v, int) or not 0 <= v <= U32:
            raise ValueError(f"{name} 要是 0 到 2^32-1 的整數：{v}")
    if isinstance(payload, np.ndarray):
        payload = payload.astype("<i2").tobytes()
    elif isinstance(payload, str):
        payload = payload.encode("utf-8")
    payload = bytes(payload)
    if type == AUDIO:
        if len(payload) % 2 or not 1 <= len(payload) // 2 <= AUDIO_MAX:
            raise ValueError("聲音要 1 到 8000 個樣本")
        n = len(payload) // 2
    elif type in (MARK, STATUS):
        n = len(payload)
        if n > (MARK_MAX if type == MARK else STATUS_MAX):
            raise ValueError(f"內容太長：{n} 位元組")
    else:
        if payload:
            raise ValueError("這種紀錄沒有內容")
        n = 0
    if not 0 <= reason <= 6 or (reason and type not in (RESUME, INTERRUPT)):
        raise ValueError(f"原因代碼不對：{reason}")
    return pack_raw(type=type, seq=seq, epoch=epoch, s=s, n=n, payload=payload, reason=reason)


def _bad(msg: str) -> RoomError:
    return RoomError(400, f"上傳的資料格式不對：{msg}")


def parse_body(body: bytes) -> list[Record]:
    """解析一個上傳請求。任何一筆格式不對就整個丟 RoomError(400)，呼叫端什麼都還沒做。空的請求是 0 筆。"""
    body = bytes(body)
    out: list[Record] = []
    o = 0
    while o < len(body):
        if len(body) - o < HEADER.size:
            raise _bad(f"第 {len(out) + 1} 筆的標頭不完整")
        magic, ver, typ, seq, epoch, s, n, codec, reason, reserved = HEADER.unpack_from(body, o)
        if magic != MAGIC:
            raise _bad(f"第 {len(out) + 1} 筆的開頭不是 MT")
        if ver != VERSION:
            raise _bad(f"不支援的版本 {ver}")
        if typ not in TYPE_NAMES:
            raise _bad(f"不認得的紀錄種類 {typ}")
        if codec != 0:
            raise _bad(f"不支援的編碼 {codec}（只收 16 kHz 單聲道 PCM）")
        if reserved != 0:
            raise _bad("保留欄位不是 0")
        if reason > 6 or (reason and typ not in (RESUME, INTERRUPT)):
            raise _bad(f"原因代碼不對：{reason}")
        if typ == AUDIO:
            if not 1 <= n <= AUDIO_MAX:
                raise _bad(f"聲音的樣本數 {n} 不在 1 到 {AUDIO_MAX} 之間")
            size = 2 * n
        elif typ == MARK:
            if n > MARK_MAX:
                raise _bad(f"★ 的備註太長（{n} 位元組）")
            size = n
        elif typ == STATUS:
            if n > STATUS_MAX:
                raise _bad(f"手機狀態太長（{n} 位元組）")
            size = n
        else:
            if n:
                raise _bad(f"{TYPE_NAMES[typ]} 不能帶內容")
            size = 0
        if len(body) - o - HEADER.size < size:
            raise _bad(f"第 {len(out) + 1} 筆的內容不完整")
        payload = body[o + HEADER.size:o + HEADER.size + size]
        out.append(Record(typ, seq, epoch, s, n, reason, payload))
        o += HEADER.size + size
    return out


def stream_key(stream_id) -> str:
    """stream_id（手機產生的 16 位元組亂數，base64url、不補等號）→ 伺服器唯一存的 sha256 雜湊。格式不對丟 400。"""
    if not isinstance(stream_id, str) or not _STREAM_ID.fullmatch(stream_id):
        raise RoomError(400, "stream_id 格式不對")
    if len(base64.urlsafe_b64decode(stream_id + "==")) != 16:
        raise RoomError(400, "stream_id 格式不對")
    return hashlib.sha256(stream_id.encode("ascii")).hexdigest()


def acked_of(value: str | None) -> dict | None:
    """讀 meta room_acked：RoomSet 寫的是 JSON（seq、epoch、位移、時間軸……）；只有序號的是音源沒有 written() 時
    LiveASR 寫的（手機收音不會有）。"""
    if not value:
        return None
    v = json.loads(value)
    return {"seq": v} if isinstance(v, int) else v


def phone_status(payload: bytes) -> dict | None:
    """手機狀態紀錄的 JSON，只留認得的欄位。不是 JSON 物件就回 None（照樣確認，不讓一筆狀態卡住整個串流）。"""
    try:
        doc = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    out: dict = {}
    for k, limit in PHONE_TEXT.items():
        if isinstance(doc.get(k), str):
            out[k] = doc[k][:limit]
    for k in PHONE_NUM:
        v = doc.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            out[k] = v
    for k in PHONE_BOOL:
        if isinstance(doc.get(k), bool):
            out[k] = doc[k]
    acks = doc.get("cmd_ack")
    if isinstance(acks, str):
        acks = [acks]
    out["cmd_ack"] = [a for a in acks if isinstance(a, str)][:100] if isinstance(acks, list) else []
    return out


def clean_label(label) -> str:
    return " ".join(str(label or "").split())[:40]


def link_of(ago: float) -> str:
    return "ok" if ago < LINK_SLOW else "slow" if ago <= LINK_LOST else "lost"


def kind_of(room: dict | None) -> str:
    """meta room 記的收音種類；沒記（家用的會議、舊的會議）是 phone。"""
    k = room.get("recorder") if isinstance(room, dict) else None
    return k if k in KINDS else "phone"


def source_name(kind: str, label: str = "") -> str:
    """收音列、meta devices 顯示的名稱。"""
    what = "瀏覽器收音" if kind == "browser" else "手機收音"
    return f"{label}（{what}）" if label else what


def gap_reason(kind: str, why: int | None) -> str:
    table = REASONS_BROWSER if kind == "browser" else REASONS
    return table.get(why or 0, table[0])


def gap_line(kind: str, span: str, why: str) -> str:
    """逐字稿裡收音中斷的那一行。span 是 span_text() 的結果。"""
    what = "瀏覽器收音中斷" if kind == "browser" else "手機收音中斷"
    return f"〔{what} {span}（{why}），這段沒有錄到〕"


# ---- 一個串流 ----
class RoomStream:
    """一支手機的一個串流（以 stream_id 的雜湊為鍵）。會議結束後留在記憶體到程式結束：重送照樣去重、回確認。

    ingest() 由伺服器的請求執行緒呼叫，整個在這個串流的鎖裡做：解析之後去重、照序號套用、排進 LiveASR 的收音佇列，
    排進去之後才推進 next_seq（逾時重送和原本的請求同時到也只寫一次）。只排進佇列，不等收音執行緒。"""

    def __init__(self, key: str, *, label: str = "", agc: bool = True, codec: int = 0,
                 mono: Callable[[], float] = time.monotonic, kind: str = "phone"):
        if codec != 0:
            raise RoomError(400, "只支援 codec 0（16 kHz 單聲道 PCM）")
        self.key, self.label, self.agc, self.codec = key, clean_label(label), bool(agc), codec
        self.kind = kind if kind in KINDS else "phone"   # 手機（家用）或公司版的瀏覽器：只影響存下來的用字
        self.mono = mono
        self.lock = threading.Condition()
        self.meeting_id: int | None = None
        self._asr = None                 # LiveASR 的弱參照：會議收掉之後不留著整個辨識的東西
        self.now: Callable[[], float] | None = None
        self.t0: float | None = None
        self.opened = self.closed = self.ended = False
        self.next_seq, self.durable_seq = 0, -1
        self.shifts: dict[int, int] = {}  # epoch → 位移（樣本）
        self.tl = 0                       # 時間軸寫到哪裡（樣本，從 T0 算）；暫停中是暫停的位置
        self.paused, self.pause_epoch = False, 0
        self.reason: int | None = None    # 中斷原因（7）：給下一個缺口用
        self.snaps: deque[dict] = deque() # 每筆處理完時的時間軸，確認時寫進 meta room_acked
        self.gaps = self.gap_samples = self.zero_samples = self.dup_records = self.rx_bytes = self.requests = 0
        self.progress = 0                 # 收進來的紀錄裡不是手機狀態的筆數（按了停止之後看手機還有沒有在送錄音）
        self.last_rx = mono()             # 開始會議的請求也算收到
        self.phone: dict = {}
        self.cmd: dict | None = None
        self.cmd_n = 0
        self.cmd_results: dict[str, str] = {}   # 已經不在等的指令：done 或 replaced
        self.late = False                 # 補傳（restore 接回來的）：不是目前那場，狀態是 late（送過「結束」是 ended）
        self.floor_epoch: int | None = None   # 補傳：確認過的那個 epoch，在 floor（時間軸位置）之前的樣本已經寫過
        self.floor = 0

    @classmethod
    def restore(cls, key: str, room: dict, acked: dict | None, *, now: Callable[[], float],
                mono: Callable[[], float] = time.monotonic) -> RoomStream:
        """補傳：照 meta room（T0、名稱）和 room_acked（確認到的那一筆處理完時的時間軸）接回這個串流。
        沒有確認過任何一筆：從序號 0、時間軸 0 開始。只有序號（舊的格式）時接不回時間軸：RoomError(409)。"""
        rs = cls(key, label=room.get("label", ""), agc=room.get("agc", True), codec=room.get("codec", 0), mono=mono,
                 kind=kind_of(room))
        rs.late, rs.now, rs.t0, rs.opened = True, now, float(room.get("t0") or 0.0), True
        seq = acked["seq"] if acked else -1
        if seq >= 0:
            if not isinstance(acked.get("tl"), int) or not isinstance(acked.get("k"), int):
                raise RoomError(409, NO_TIMELINE)
            ep = int(acked.get("epoch", 0))
            rs.next_seq, rs.durable_seq = seq + 1, seq
            rs.tl = rs.floor = acked["tl"]
            if not acked.get("unshifted"):   # 位移還沒定下來的 epoch：照新的 epoch 算（和前面重疊就往後挪，不丟）
                rs.shifts = {ep: int(acked.get("shift", 0))}
                rs.floor_epoch = ep
            rs.paused = bool(acked.get("paused"))
            rs.pause_epoch = int(acked.get("pause_epoch", ep))
            rs.reason = acked.get("reason")
            rs.ended = bool(acked.get("ended"))
        return rs

    # ---- 和 LiveASR 接上（RoomSet 呼叫）----
    def attach(self, asr) -> None:
        self._asr = weakref.ref(asr)

    def open(self, now: Callable[[], float]) -> None:
        with self.lock:
            self.now = now
            self.t0 = round(now(), 3)
            self.opened = True

    def close(self) -> None:
        """之後不再排進收音佇列（LiveASR 結束時要等佇列處理完，佇列不能一直長）。已經寫進去的重送照樣回確認。"""
        with self.lock:
            self.closed = True
            self.lock.notify_all()

    def live_asr(self):
        return self._asr() if self._asr is not None else None

    # ---- 時間 ----
    def _s_now(self) -> int:
        return max(0, round((self.now() - self.t0) * SR))

    def _t(self, p: int) -> float:
        return self.t0 + p / SR

    def state(self) -> str:
        if self.closed or self.ended:
            return "ended"
        return "late" if self.late else "paused" if self.paused else "live"

    # ---- 上傳 ----
    def ingest(self, body: bytes, *, started: float | None = None) -> dict:
        """一個上傳請求。started：請求開始的時間（mono），連線狀態看它。回傳給手機的 JSON；
        格式不對、太大、超前、會議已經結束時丟 RoomError（429、409 的 body 照樣帶 s_now 這些欄位）。"""
        started = self.mono() if started is None else started
        with self.lock:   # 格式不對的請求也代表手機連得上
            self.last_rx = max(self.last_rx, started)
            self.requests += 1
            self.rx_bytes += len(body)
        if len(body) > MAX_BODY:
            raise RoomError(413, f"一次最多送 {MAX_BODY // 1000} KB")
        recs = parse_body(body)   # 格式不對：什麼都還沒做
        with self.lock:
            if not self.opened:
                raise RoomError(409, "還沒開始收音，請稍候")
            asr = self.live_asr()   # 會議收掉之後可能已經沒有了：重送照樣回確認，新的不收
            s_now = self._s_now()
            need, err = None, None
            if asr is not None and asr.ack_frozen:   # 這場不再確認：不必留著每筆的時間軸
                self.snaps.clear()
            for r in sorted(recs, key=lambda r: r.seq):
                if r.seq < self.next_seq:      # 已經收過（重送）
                    self.dup_records += 1
                    continue
                if self.closed or self.ended or asr is None:
                    err = RoomError(409, LATE)
                    break
                if r.seq > self.next_seq:      # 中間漏了：從漏掉的那筆重送，後面的先不做
                    need = self.next_seq
                    break
                try:
                    self._apply(asr, r, s_now)
                except _TooEarly as e:
                    err = RoomError(429, f"手機的時間比電腦快了 {e.ahead / SR:.1f} 秒，晚一點再送")
                    break
            out = self._reply(need, s_now)
            if err is not None:
                if err.code == 409:
                    out["state"] = "late"
                err.body = out
                raise err
            return out

    def _reply(self, need: int | None, s_now: int) -> dict:
        cmd = None
        if self.cmd is not None and self.cmd["state"] == "waiting":
            cmd = {"id": self.cmd["id"], "kind": self.cmd["kind"]}
        return {"durable_seq": self.durable_seq, "next_seq": self.next_seq, "need_from": need, "state": self.state(),
                "cmd": cmd, "s_now": s_now, "t0": self.t0}

    def _shift(self, r: Record, s_now: int) -> tuple[int, bool]:
        """這筆所在 epoch 的位移。回傳（位移, 是不是這筆才定下來的）。和前面重疊時由呼叫端再往後挪。"""
        sh = self.shifts.get(r.epoch)
        if sh is not None:
            return sh, False
        return (s_now - r.s if r.s - s_now > FUTURE else 0), True   # 新的 epoch 超前現在太多：挪到現在，前面算缺口

    def _gap(self, tl: int, p: int, why: int | None) -> tuple[tuple, int, int]:
        """時間軸從 tl 跳到 p（p > tl）：1 秒以內補零，超過就交給 LiveASR 一個缺口。回傳（佇列項目, 補零樣本數, 缺口樣本數）。"""
        g = p - tl
        if g <= ZERO_FILL:
            return ("feed", np.zeros(g, np.int16).tobytes(), self._t(p), None), g, 0
        return ("cmd", GAP, (self._t(tl), self._t(p), gap_reason(self.kind, why)), None), 0, g

    def _apply(self, asr, r: Record, s_now: int) -> None:
        """套用一筆（seq == next_seq）。先算好要排進佇列的項目和新的狀態，全部排進去之後才改狀態、推進 next_seq。"""
        tl, paused, pause_epoch, reason = self.tl, self.paused, self.pause_epoch, self.reason
        zeros = gap = 0
        items: list[tuple] = []
        sh, new = None, False
        ended = self.ended

        def check(p: int) -> None:   # 同一個 epoch 之後還超前 5 秒以上：手機的時間不對，晚一點再送
            if not new and p - s_now > FUTURE:
                raise _TooEarly(p - s_now)

        def reach(p: int, why: int | None) -> None:   # 時間軸接到 p：中間有缺口就補零或留一行
            nonlocal tl, zeros, gap, reason
            if p > tl:
                item, z, g = self._gap(tl, p, why)
                items.append(item)
                zeros, gap = zeros + z, gap + g
            reason = None
            tl = max(tl, p)

        if r.type == AUDIO:
            sh, new = self._shift(r, s_now)
            p = r.s + sh
            check(p)
            pcm, n, dup = r.payload, r.n, False
            if r.epoch == self.floor_epoch and p < self.floor:   # 補傳：確認過的位置之前已經在硬碟上（重送）：丟掉，不往後挪
                cut = min(n, self.floor - p)
                pcm, n, p, dup = pcm[2 * cut:], n - cut, p + cut, cut == n
            if dup:
                items.append(("cmd", ACK, None, r.seq))
            else:
                if paused and r.epoch > pause_epoch:   # 暫停之後手機重新開了麥克風卻沒送「繼續」：當作在這裡繼續，不丟聲音
                    if p < tl:                         # 和前面重疊：整段往後挪，不剪掉新錄的聲音
                        sh, p = sh + tl - p, tl
                    items.append(("cmd", RESUME_AT, self._t(p), None))
                    paused, tl, reason = False, p, None
                if paused:   # 暫停之後才送到的聲音：LiveASR 照協定丟掉（照樣確認、另外計數），時間軸不動
                    items.append(("feed", pcm, self._t(p + n), r.seq))
                else:
                    if p < tl:                         # 和前面重疊（新的 epoch，或手機出錯）：整段往後挪，不剪掉
                        sh, p = sh + tl - p, tl
                    reach(p, reason)
                    items.append(("feed", pcm, self._t(p + n), r.seq))
                    tl = p + n
        elif r.type == PAUSE:
            sh, new = self._shift(r, s_now)
            p = r.s + sh
            check(p)
            if paused:
                items.append(("cmd", ACK, None, r.seq))
            else:
                p = max(p, tl)
                reach(p, reason)
                items.append(("cmd", PAUSE_AT, self._t(p), r.seq))
                paused, pause_epoch = True, r.epoch
        elif r.type in (RESUME, INTERRUPT):
            sh, new = self._shift(r, s_now)
            p = r.s + sh
            check(p)
            if p < tl:   # 新的 epoch 從比已經寫到（或暫停）的位置早的地方開始：整個 epoch 往後挪
                sh, p = sh + tl - p, tl
            if r.type == INTERRUPT:   # 缺口留給下一段（聲音、暫停、繼續）
                reason = r.reason
                items.append(("cmd", ACK, None, r.seq))
            elif paused:
                items.append(("cmd", RESUME_AT, self._t(p), r.seq))
                paused, tl, reason = False, p, None
            else:   # 沒有在暫停：中斷之後重新開始收音
                reach(p, r.reason or reason)
                items.append(("cmd", ACK, None, r.seq))
        elif r.type == MARK:   # ★ 在它的樣本位置（暫停中也照樣記下）；不影響時間軸
            known = self.shifts.get(r.epoch)
            if known is None:   # 這個 epoch 還沒有時間軸上的紀錄：只做超前的校正，不定下位移
                p = s_now if r.s - s_now > FUTURE else r.s
            else:
                p = max(0, r.s + known)
                if p - s_now > FUTURE:
                    raise _TooEarly(p - s_now)
            items.append(("cmd", MARK_AT, (self._t(p), r.text()), r.seq))
        elif r.type == ENDED:
            items.append(("cmd", END, None, r.seq))
            ended = True
        elif r.type == STATUS:
            doc = phone_status(r.payload)
            items.append(("cmd", ACK, None, r.seq))
        # 全部排進收音佇列（不會失敗、不等），再改狀態
        for item in items:
            if item[0] == "feed":
                asr.feed("room", item[1], item[2], item[3])
            else:
                asr.command(item[1], item[2], item[3])
        if sh is not None:
            self.shifts[r.epoch] = sh
        if r.type == STATUS:
            self._phone(doc, r.seq)
        was_paused = self.paused
        self.tl, self.paused, self.pause_epoch, self.reason, self.ended = tl, paused, pause_epoch, reason, ended
        self.zero_samples += zeros
        if gap:
            self.gaps += 1
            self.gap_samples += gap
        self._cmd_effect(r, was_paused)
        self.next_seq = r.seq + 1
        if r.type != STATUS:   # 手機狀態在收音時每 5 秒一筆：不算有在送錄音
            self.progress += 1
        if not asr.ack_frozen:   # 補傳時靠這些接回時間軸（restore）；後面幾個只在和預設不同時才記
            ep_shift = self.shifts.get(r.epoch, 0)
            snap = {"seq": r.seq, "epoch": r.epoch, "shift": ep_shift, "tl": self.tl, "s": self.tl - ep_shift,
                    "paused": self.paused}
            if r.epoch not in self.shifts:   # 這個 epoch 還沒定下位移（只有 ★、手機狀態、結束）
                snap["unshifted"] = True
            if self.paused and self.pause_epoch != r.epoch:
                snap["pause_epoch"] = self.pause_epoch
            if self.reason is not None:
                snap["reason"] = self.reason
            if self.ended:
                snap["ended"] = True
            self.snaps.append(snap)

    # ---- 確認（收音執行緒經由 RoomSet.written）----
    def acked(self, seq: int) -> dict:
        """確認推進到 seq：回傳那一筆處理完時的時間軸（寫進 meta room_acked）。"""
        with self.lock:
            snap = {"seq": seq}
            while self.snaps and self.snaps[0]["seq"] <= seq:
                snap = self.snaps.popleft()
            return snap

    def set_durable(self, seq: int) -> None:
        with self.lock:
            if seq > self.durable_seq:
                self.durable_seq = seq
                self._cmd_done()
                self.lock.notify_all()

    # ---- 手機狀態與給手機的指令 ----
    def _phone(self, doc: dict | None, seq: int) -> None:
        if doc is None:
            return
        acks = doc.pop("cmd_ack", [])
        self.phone.update(doc)
        c = self.cmd
        if c is not None and c["state"] == "waiting" and c["id"] in acks:
            c["state"] = "received"   # 手機收到就算成功；之後等它的紀錄寫進去
            c["until"] = max(c["until"], seq)
            if self._cmd_holds(c["kind"]):   # 手機在回報之前就已經做了（例如本來就暫停了）
                c["effect"] = True
            self.lock.notify_all()

    def _cmd_effect(self, r: Record, was_paused: bool) -> None:
        """指令真的生效的那一筆（開始暫停、從暫停繼續、結束）：等到它也寫進硬碟，面板才不再顯示「補傳中」。"""
        c = self.cmd
        if c is None:
            return
        if (c["kind"] == "pause" and self.paused and not was_paused) or \
                (c["kind"] == "resume" and was_paused and not self.paused) or (c["kind"] == "stop" and r.type == ENDED):
            c["until"] = max(c["until"], r.seq)
            c["effect"] = True
        self._cmd_done()

    def _cmd_holds(self, kind: str) -> bool:
        return self.paused if kind == "pause" else not self.paused if kind == "resume" else self.ended

    def _cmd_done(self) -> None:
        c = self.cmd
        if c is not None and c["state"] == "received" and c["effect"] and self.durable_seq >= c["until"]:
            self.cmd_results[c["id"]] = "done"
            self.cmd = None
            self.lock.notify_all()

    def set_cmd(self, kind: str) -> str:
        """電腦或 iPad 按的暫停、繼續、停止：放在上傳的回應裡給手機，直到手機在狀態紀錄的 cmd_ack 回報收到。
        同時只有一個：新的取代舊的。回傳指令的 id。"""
        if kind not in CMD_KINDS:
            raise ValueError(f"不認得的指令：{kind}")
        with self.lock:
            if self.cmd is not None:
                self.cmd_results[self.cmd["id"]] = "replaced"
            self.cmd_n += 1
            self.cmd = {"id": f"c{self.cmd_n}", "kind": kind, "state": "waiting", "at": self.mono(), "until": -1,
                        "effect": False}
            self.lock.notify_all()
            return self.cmd["id"]

    def cmd_state(self, cmd_id: str) -> str:
        """waiting（手機還沒收到）、received（手機收到了，等它的紀錄寫進去）、done（做完了）、replaced（被新的取代）、
        unknown（沒有這個指令）。"""
        with self.lock:
            return self._cmd_state(cmd_id)

    def _cmd_state(self, cmd_id: str) -> str:
        if self.cmd is not None and self.cmd["id"] == cmd_id:
            return self.cmd["state"]
        return self.cmd_results.get(cmd_id, "unknown")

    def wait_cmd(self, cmd_id: str, timeout: float) -> str:
        """等手機收到指令（最多 timeout 秒），回傳 cmd_state。"""
        with self.lock:
            self.lock.wait_for(lambda: self._cmd_state(cmd_id) != "waiting" or self.closed, timeout)
            return self._cmd_state(cmd_id)

    def connected(self) -> bool:
        with self.lock:
            return self.mono() - self.last_rx <= LINK_LOST

    def _pending_cmd(self) -> dict | None:
        c = self.cmd
        if c is None:
            return None
        waiting = c["state"] == "waiting"
        browser = self.kind == "browser"
        if c["kind"] == "pause":
            text = "已暫停（補傳中）" if c["effect"] else "等收音的分頁暫停" if browser else "等手機暫停"
        elif c["kind"] == "resume":
            if c["effect"]:
                text = "已繼續（補傳中）"
            elif browser:
                text = "等收音的分頁繼續收音" if waiting else "等你在收音的分頁按繼續收音"
            else:
                text = "等手機繼續收音" if waiting else "等手機按繼續收音"
        elif browser:
            text = "等收音的分頁送完錄音" if waiting else "收音的分頁正在送完剩下的錄音"
        else:
            text = "等手機送完錄音" if waiting else "手機正在送完剩下的錄音"
        return {"id": c["id"], "kind": c["kind"], "state": c["state"], "text": text,
                "age": round(max(0.0, self.mono() - c["at"]), 1)}

    # ---- 面板用 ----
    def status(self) -> dict:
        """面板的狀態列（電腦和手機都看得到）。LiveASR.status() 放在 "remote" 底下，再加上收音執行緒那邊的。"""
        with self.lock:
            ago = max(0.0, self.mono() - self.last_rx)
            live = self.opened and self.state() == "live"
            asr = self.live_asr()
            return {
                "state": self.state(), "label": self.label,
                "link": link_of(ago), "last_rx_ago": round(ago, 1),
                "behind_sec": round(max(0, self._s_now() - self.tl) / SR, 1) if live else 0.0,
                "phone_unsent_sec": self.phone.get("unsent_sec"), "phone_state": self.phone.get("state"),
                "device": self.phone.get("device"), "level_db": self.phone.get("level_db"),
                "wake_lock": self.phone.get("wake_lock"), "idb_ok": self.phone.get("idb_ok"),
                "gaps": self.gaps, "gap_sec": round(self.gap_samples / SR, 1),
                "zero_filled_sec": round(self.zero_samples / SR, 2), "dup_records": self.dup_records,
                "uploaded_mb": round(self.rx_bytes / 1e6, 2), "pending_cmd": self._pending_cmd(),
                "acks_frozen": bool(asr.ack_frozen) if asr is not None else False,
            }

    def start_info(self) -> dict:
        """開始會議的回應（重送同一個 stream_id 時回同一場）。s_now 是現在的位置：第一次回應時幾乎是 0。"""
        with self.lock:
            return {"meeting_id": self.meeting_id, "t0": self.t0, "s_now": self._s_now() if self.opened else 0}

    def info(self) -> dict:
        """GET /api/room/state：重新整理過的頁面用它接回這個串流。"""
        with self.lock:
            return {"current": self.opened and not self.closed and not self.late, "meeting_id": self.meeting_id, "t0": self.t0,
                    "s_now": self._s_now() if self.opened else 0, "durable_seq": self.durable_seq,
                    "next_seq": self.next_seq, "state": self.state()}


# ---- 電腦端的音源 ----
class RoomSet:
    """手機收音的音源（照 capture.DeviceSet 的介面）。聲音和事件不是從回呼進來，是 RoomStream.ingest 排進 LiveASR。"""

    stream = True
    watch = False             # 2 秒沒聲音的看門狗重開不了手機的麥克風，在行動網路上也一定誤判
    sources = ("room",)

    def __init__(self, room: RoomStream):
        self.room = room
        self.names = {"room": source_name(room.kind, room.label)}
        self.done = threading.Event()   # 手機送了「結束」、前面的都處理完時，LiveASR 設起來
        self.store = None

    def attach(self, asr) -> None:
        """LiveASR.start 在 open() 之前呼叫。"""
        self.store = asr.store
        self.room.attach(asr)

    def open(self, on_data, now) -> dict[str, tuple[int, int]]:
        self.room.open(now)
        if self.store is not None:   # 會議結束之後才送到的錄音（補傳）靠這筆對得上串流和時間軸
            self.store.set_meta("room", {"stream": self.room.key, "t0": self.room.t0, "label": self.room.label,
                                         "agc": self.room.agc, "codec": self.room.codec,
                                         **({"recorder": self.room.kind} if self.room.kind != "phone" else {})})
        return {"room": (SR, 1)}

    def gap_line(self, span: str, why: str) -> str:
        """逐字稿裡收音中斷的那一行（LiveASR 用；live.py 不能 import 這個檔）。"""
        return gap_line(self.room.kind, span, why)

    def bind(self, meeting_id: int) -> None:
        self.room.meeting_id = meeting_id

    def pause(self) -> None:   # 手機收音由手機暫停（LiveASR 不會呼叫）
        return None

    def resume(self, on_data, now) -> dict[str, tuple[int, int]]:
        return {"room": (SR, 1)}

    def close(self) -> None:
        self.room.close()

    def written(self, seq: int, info: dict) -> None:
        """（收音執行緒）durable_seq 前進：先把那一筆的時間軸寫進 meta room_acked（資料庫是 FULL；只有這裡寫，一次寫完），
        再回給手機。k 是那一筆處理完時寫到第幾個樣本（補傳時照它截掉沒確認的尾巴）。"""
        snap = self.room.acked(seq)
        k = (info.get("k") or {}).get("room", 0)
        if self.store is not None:
            self.store.set_meta("room_acked", {**snap, "seq": seq, "k": k, "t0": self.room.t0})
        self.room.set_durable(seq)

    def status(self) -> dict:
        return self.room.status()


class RoomStreams:
    """（伺服器）每個 stream_id 一個 RoomStream，保留到程式結束。只存雜湊。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._d: dict[str, RoomStream] = {}

    def create(self, stream_id: str, **kw) -> RoomStream:
        key = stream_key(stream_id)
        with self._lock:
            if key in self._d:
                raise RoomError(409, "這個串流已經用過了")
            rs = self._d[key] = RoomStream(key, **kw)
            return rs

    def find(self, stream_id: str) -> RoomStream | None:
        key = stream_key(stream_id)
        with self._lock:
            return self._d.get(key)

    def remove(self, rs: RoomStream) -> None:
        """開始會議失敗：放掉這個串流，手機可以用同一個 stream_id 再試。"""
        with self._lock:
            if self._d.get(rs.key) is rs:
                del self._d[rs.key]


# ---- 補傳：會議結束之後、或程式重啟過才送到的錄音 ----
def room_meta(meta: dict, key: str) -> dict:
    """那一場的 meta room（開始會議時記下的串流雜湊、T0、名稱）。不是手機收音的會議 409；串流的雜湊對不上 403
    （例如那一場刪掉之後，同一個編號給了新的會議）。"""
    try:
        room = json.loads(meta.get("room") or "null")
    except ValueError:
        room = None
    if not isinstance(room, dict):
        raise RoomError(409, NOT_ROOM)
    if (room.get("stream_sha256") or room.get("stream")) != key:
        raise RoomError(403, NOT_THIS)
    return room


def meeting_now(meta: dict) -> Callable[[], float]:
    """程式重啟過、沒有那場的會議時鐘：用開始的時間（started_at，牆上時鐘）估現在是會議的第幾秒。
    started_at 比會議時間歸零早一點點，估出來的只會偏晚（「超前現在 5 秒」的檢查只會放寬）。"""
    try:
        w0 = datetime.fromisoformat(meta["started_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return lambda: 1e7
    return lambda: time.time() - w0


def late_info(meta: dict, key: str, mid: int, now: Callable[[], float] | None = None) -> dict:
    """GET /api/room/state（那一場不是進行中的會議）：照 meta 回確認到哪裡。不開檔、不寫入。"""
    room = room_meta(meta, key)
    acked = acked_of(meta.get("room_acked")) or {"seq": -1}
    now = now or meeting_now(meta)
    t0 = float(room.get("t0") or 0.0)
    out = {"current": False, "meeting_id": mid, "t0": t0, "s_now": max(0, round((now() - t0) * SR)),
           "durable_seq": acked["seq"], "next_seq": acked["seq"] + 1, "state": "ended" if acked.get("ended") else "late"}
    return with_why(out, meta)


def with_why(out: dict, meta: dict) -> dict:
    """補傳的回應：那一場沒有正常結束（電腦的程式重新啟動過）時加上 why（見 WHY_RESTARTED）。"""
    if out.get("state") == "late" and "ended_at" not in meta:
        out["why"] = WHY_RESTARTED
    return out


def drop_meta(store, key: str) -> None:
    """清掉一筆 meta。store.py 只有寫入；手機收音只有 room_pending（手機上還有錄音沒送到）需要清掉。"""
    store._call(lambda c: c.execute("DELETE FROM meta WHERE key = ?", (key,)))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class LateWriter:
    """補傳的寫入端：照 LiveASR 的 feed()／command() 介面，RoomStream.ingest 排進來（只排進清單、不會失敗），
    flush() 照順序寫進那一場，和收音執行緒做的一樣，只是不切句、不辨識：
    - 聲音：新的暫存音檔（ChunkWriter durable、xb、下一個沒用過的檔號、標成還沒辨識），時間照樣本位置（StreamClock 跳過暫停）。
    - 暫停、繼續、缺口：換新檔，逐字稿留那一行（kind 是 pause，cut_reason 是 paused 或 gap）；★ 照樣記下。
      當掉前已經寫過的（那一筆還沒確認就當掉了）不再寫一次；結束時已經留了暫停的前半段，只補後半段。
    - 結束：同步到硬碟。
    第一次真的要寫時才準備（_prepare）：只有重送或手機狀態的請求，什麼檔都不動。"""

    ack_frozen = False   # RoomStream.ingest 看這個。寫入失敗時整個 LateRoom 不用了（下一個請求從 meta 重來），不必凍結

    def __init__(self, store, folder: Path, *, k: int, paused_at: float | None, fsync: Callable[[int], None] = os.fsync,
                 on_start: Callable[[], None] | None = None, kind: str = "phone"):
        self.store, self.folder, self.k_acked = store, Path(folder), k
        self.kind = kind                  # 收音的是手機還是公司版的瀏覽器：中斷那一行的用字
        self.paused_at = paused_at        # 確認到的那一筆時正在暫停：從哪裡開始暫停（會議時間）
        self.fsync = fsync
        self.on_start = on_start or (lambda: None)
        self.q: list[tuple] = []
        self.ready = False
        self.clock: StreamClock | None = None
        self.writer: ChunkWriter | None = None
        self.next_id = 1
        self.markers: list[tuple[float, float, str, int]] = []   # 已經有的那幾行（t_start, t_end, cut_reason, seg_id）
        self.done_actions: set[tuple] = set()
        self.dropped = self.gaps = 0

    # ---- RoomStream.ingest 呼叫（照 LiveASR 的介面）----
    def feed(self, name: str, pcm: bytes, t: float, seq: int | None = None) -> None:
        self.q.append(("feed", (pcm, float(t)), seq))

    def command(self, kind: str, payload=None, seq: int | None = None) -> None:
        if kind not in (PAUSE_AT, RESUME_AT, MARK_AT, GAP, END, ACK):
            raise ValueError(f"不認得的指令：{kind}")
        self.q.append((kind, payload, seq))

    @property
    def k(self) -> int:
        """room 這一路已經在硬碟上的樣本數（暫存音檔照登記的順序接起來），記進 meta room_acked。"""
        return self.writer.synced_k if self.writer is not None else self.k_acked

    # ---- 寫入 ----
    def flush(self) -> int | None:
        """照順序寫，最後 fsync。回傳處理完的最後一筆序號（沒有就是 None）。出錯就丟例外（呼叫端不確認）。"""
        last = None
        while self.q:
            what, data, seq = self.q.pop(0)
            if what != ACK and not self.ready:
                self._prepare()
            if what == "feed":
                self._feed(*data)
            else:
                self._command(what, data)
            if seq is not None:
                last = seq
        if last is not None and self.writer is not None:
            self.writer.sync(force=True)
            cur = self.writer.cur
            if cur is not None:   # 還開著的檔也記下目前的結束時間（請求之間檔留著，下一筆接著寫）
                self.store.finish_audio_chunk(cur["id"], cur["t_start"] + (self.writer.written_k - cur["k0"]) / SR)
        return last

    def close(self) -> None:
        """關檔（關之前 fsync），記下最後一個檔的結束時間。"""
        if self.writer is not None:
            self.writer.close(self.clock.count)

    def _prepare(self) -> None:
        """第一次真的要寫：截掉沒確認過的尾巴，找下一個沒用過的檔號，讀出已經有的那幾行和操作（去重用）。"""
        audio = self.folder / "audio"
        chunks = [c for c in self.store.audio_chunks() if c["source"] == "room"]
        k, cut = self._trim(chunks)
        used = [int(m.group(1)) for c in chunks if (m := _CHUNK.fullmatch(Path(c["path"]).name))]
        if audio.is_dir():   # 開了檔、還沒登記就當掉的也算用過（xb 不會蓋過）
            used += [int(m.group(1)) for p in audio.iterdir() if (m := _CHUNK.fullmatch(p.name))]
        self.clock = StreamClock("room")
        self.clock.count = k
        self.clock.restart(jump=True)   # 第一塊從它的樣本位置接下去（換新檔），不補靜音
        self.writer = ChunkWriter(self.store, audio, "room", self.clock, durable=True, fsync=self.fsync, sync_sec=0.0)
        self.writer.n = max(used, default=-1) + 1
        self.writer.written_k = self.writer.synced_k = k
        segs = self.store.segments()
        self.next_id = max((s["seg_id"] for s in segs), default=0) + 1
        self.markers = [(s["t_start"], s["t_end"], s["cut_reason"], s["seg_id"]) for s in segs if s["kind"] == "pause"]
        self.done_actions = {self._akey(a["kind"], a["payload"], a["t"]) for a in self.store.actions()
                             if a["kind"] in ("pause", "resume", "mark")}
        meta = self.store.meta()
        old = json.loads(meta.get("room_late") or "{}")
        if "ended_at" in meta:   # 那時講到一半的話已經送出辨識了：補做辨識時，補傳的從這個檔開始另起一句
            old.setdefault("first", f"{audio.name}/room_{self.writer.n:04d}.pcm")
        self.store.set_meta("room_late", {**old, "since": old.get("since") or _now_iso(), "last": _now_iso(),
                                          "truncated": old.get("truncated", []) + cut})
        self.ready = True
        self.on_start()

    def _trim(self, chunks: list[dict]) -> tuple[int, list[dict]]:
        """room 這一路的暫存音檔照登記的順序接起來，第 k_acked 個樣本之後的沒有確認過（手機還留著、會照樣重送）：截掉。
        整個檔都沒確認過的（截成空的）時間移到截斷的位置，補做辨識才不會把前後接得上的聲音當成中間暫停過。
        回傳（截完的總長, 截掉的紀錄）。"""
        pos, cut, t_cut = 0, [], None
        for c in chunks:
            path = self.folder / c["path"]
            size = path.stat().st_size if path.exists() else 0
            keep = max(0, min(size // 2, self.k_acked - pos))
            if keep * 2 < size:
                with open(path, "r+b") as f:
                    f.truncate(keep * 2)
                    f.flush()
                    self.fsync(f.fileno())
                cut.append({"path": c["path"], "bytes": size, "kept": keep * 2, "at": _now_iso()})
                log.warning("補傳：%s 沒確認過的尾巴截掉（%d → %d 位元組）", c["path"], size, keep * 2)
            if keep == 0 and size and t_cut is not None:
                self.store._call(lambda conn, t=t_cut, i=c["id"]: conn.execute(
                    "UPDATE audio_chunks SET t_start = ?, t_end = ? WHERE id = ?", (t, t, i)))
            elif keep * 2 < size or abs(c["t_end"] - (c["t_start"] + keep / SR)) > 1e-6:   # 當掉時還沒記下結束時間的也補上
                self.store.finish_audio_chunk(c["id"], c["t_start"] + keep / SR)
            if keep:
                t_cut = c["t_start"] + keep / SR
            pos += keep
        if pos < self.k_acked:
            log.warning("補傳：暫存音檔只有 %d 個樣本，比確認過的 %d 少", pos, self.k_acked)
        return pos, cut

    def _feed(self, pcm: bytes, t: float) -> None:
        if self.paused_at is not None:   # 暫停之後才送到的聲音：照協定丟掉（照樣確認）
            self.dropped += 1
            return
        a = np.frombuffer(pcm, "<i2").astype(np.int16)
        if not len(a):
            return
        k = self.clock.count
        pad, reset = self.clock.place(len(a), t)
        if reset:   # 第一塊、暫停或缺口之後的第一塊：換新檔，一個檔裡的時間是連續的
            self.writer.roll(k)
        if pad:
            self.writer.write(np.zeros(pad, np.int16), k)
        self.writer.write(a, k + pad)

    def _command(self, kind: str, payload) -> None:
        if kind == PAUSE_AT:
            if self.paused_at is not None:
                return
            self.paused_at = round(float(payload), 3)
            self.writer.roll(self.clock.count)
            self._action("pause", {}, self.paused_at)
        elif kind == RESUME_AT:
            if self.paused_at is None:
                return
            t0 = self.paused_at
            t1 = round(max(float(payload), t0), 3)
            self.clock.restart(jump=True)
            self.paused_at = None
            self._marker(t0, t1, "paused")
            self._action("resume", {"paused_sec": round(t1 - t0, 1)}, t1)
        elif kind == MARK_AT:
            t, note = payload
            self._action("mark", {"note": " ".join(str(note).split())}, round(float(t), 1))
        elif kind == GAP:
            t0, t1, why = payload
            if self.paused_at is not None:   # 暫停中：那一段算在暫停的那一行
                return
            t0 = round(float(t0), 3)
            t1 = round(max(float(t1), t0), 3)
            self.writer.roll(self.clock.count)
            self.clock.restart(jump=True)
            self._marker(t0, t1, "gap", why)
            self.gaps += 1
        elif kind == END:
            self.writer.sync(force=True)

    def _line(self, t0: float, t1: float, cut: str, why: str = "") -> str:
        return (gap_line(self.kind, span_text(t1 - t0), why) if cut == "gap"
                else f"〔暫停 {span_text(t1 - t0)}，這段時間沒有收音〕")

    def _marker(self, t0: float, t1: float, cut: str, why: str = "") -> None:
        """逐字稿那一行（和 LiveASR._pause_marker 一樣）。已經有涵蓋這段的就不寫；結束時已經留了前半段（同一個起點），只補後半段。
        結束時（電腦按停止）手機還在暫停，那一行寫到停止的時間；手機其實在那之前就繼續了（離線時按的）：縮短到繼續的位置，
        不然「這段時間沒有收音」會蓋在真的錄到的聲音上。"""
        for i, (a, b, c, sid) in enumerate(self.markers):
            if c != cut:
                continue
            if cut == "paused" and abs(a - t0) <= 1e-6 and b > t1 + 1e-6:
                text = self._line(t0, t1, cut)
                self.store._call(lambda conn: conn.execute("UPDATE segments SET t_end = ?, text = ? WHERE seg_id = ?",
                                                           (t1, text, sid)))
                self.markers[i] = (a, t1, c, sid)
                log.info("補傳：暫停那一行縮短到手機繼續的位置（%.1f–%.1f → %.1f）", a, b, t1)
                return
            if a <= t0 + 1e-6 and b >= t1 - 1e-6:
                return
            if abs(a - t0) <= 1e-6 and b < t1:
                t0 = b
        seg = make_segment(self.next_id, "room", t0, t1, self._line(t0, t1, cut, why), cut)
        seg["kind"] = "pause"
        self.store.add_segment(seg)
        self.next_id += 1
        self.markers.append((t0, t1, cut, seg["seg_id"]))

    @staticmethod
    def _akey(kind: str, payload: dict, t) -> tuple:
        return kind, None if t is None else round(float(t), 3), json.dumps(payload, ensure_ascii=False, sort_keys=True)

    def _action(self, kind: str, payload: dict, t: float) -> None:
        key = self._akey(kind, payload, t)
        if key in self.done_actions:   # 當掉前已經存過（那一筆還沒確認就當掉了）
            return
        self.store.add_action(kind, payload, t)
        self.done_actions.add(key)


class LateRoom:
    """一場已經不是進行中的手機收音會議的補傳（伺服器每場最多一個，請求之間留著）。第一個請求時從 meta 接回：
    meta room（串流的雜湊要對得上、T0）、room_acked（RoomStream.restore），聲音和事件交給 LateWriter。
    一次只處理一個請求；寫完、fsync 之後才確認，照樣記進 meta room_acked（下次、或程式重啟之後從這裡接）。
    收到「結束」：關檔、清掉 room_pending。寫入出錯就不再用（broken）：伺服器丟掉它，下一個請求從 meta 重來，
    沒確認的尾巴截掉重寫。資料庫用 synchronous=FULL。"""

    def __init__(self, mid: int, key: str, *, now: Callable[[], float] | None = None,
                 now_of: Callable[[dict], Callable[[], float]] = meeting_now,
                 mono: Callable[[], float] = time.monotonic, fsync: Callable[[int], None] = os.fsync,
                 on_change: Callable[[], None] | None = None):
        # now：那場的會議時鐘（這次程式開的會議）；沒有（程式重啟過）就照 meta 用 now_of 估
        self.mid, self.key, self._now, self.now_of, self.mono, self.fsync = mid, key, now, now_of, mono, fsync
        self.on_change = on_change or (lambda: None)   # 開始寫進那一場、收到「結束」時（伺服器推送給面板）
        self.lock = threading.Lock()
        self.users = 0            # 正在處理的請求數（伺服器在自己的鎖裡增減）
        self.used = mono()        # 最後一個請求結束的時間（伺服器記）
        self.store = None
        self.rs: RoomStream | None = None
        self.sink: LateWriter | None = None
        self.broken = self.done = self.closed = False
        self.meta: dict = {}      # 接回時讀到的 meta（回應的 why 看它有沒有 ended_at）

    def _open(self) -> None:
        db = st.meeting_db(self.mid)
        if not db.exists():   # 刪掉了：不能讓 Store 建出一個新的空會議
            raise RoomError(409, GONE)
        store = st.Store(db, synchronous="FULL")
        try:
            meta = store.meta()
            room = room_meta(meta, self.key)
            acked = acked_of(meta.get("room_acked"))
            rs = RoomStream.restore(self.key, room, acked, now=self._now or self.now_of(meta), mono=self.mono)
            rs.meeting_id = self.mid
            sink = LateWriter(store, db.parent, k=acked["k"] if rs.durable_seq >= 0 else 0,
                              paused_at=round(rs._t(rs.tl), 3) if rs.paused else None, fsync=self.fsync,
                              on_start=self.on_change, kind=rs.kind)
            rs.attach(sink)
        except BaseException:
            store.close()
            raise
        self.store, self.rs, self.sink, self.meta = store, rs, sink, meta

    def ingest(self, body: bytes, *, started: float | None = None) -> dict:
        """一個補傳的請求：去重、照時間軸寫、fsync、確認。回應和進行中的一樣（state 是 late，送過「結束」是 ended）；
        RoomError 照樣丟（429、409 的 body 帶寫完之後的 durable_seq）。"""
        with self.lock:
            if self.broken or self.closed:
                raise RoomError(503, RETRY)
            err = None
            try:
                if self.rs is None:
                    self._open()
                try:
                    out = self.rs.ingest(body, started=started)
                except RoomError as e:
                    if e.body is None:   # 太大、格式不對：什麼都還沒做
                        raise
                    out, err = e.body, e
                last = self.sink.flush()
                if last is not None:   # 聲音 fsync 了、資料庫是 FULL：記下確認到哪裡，才回給手機
                    snap = self.rs.acked(last)
                    self.store.set_meta("room_acked", {**snap, "seq": last, "k": self.sink.k, "t0": self.rs.t0})
                    self.rs.set_durable(last)
                if self.rs.ended:
                    self._finish()
            except RoomError:
                if self.rs is None:   # 接不回來（刪掉了、不是這場的串流……）：伺服器丟掉這個，下次重新看
                    self.broken = True
                raise
            except BaseException:
                log.exception("補傳寫不進去（第 %d 場）", self.mid)
                self.broken = True
                self._close()
                raise
            out["durable_seq"] = self.rs.durable_seq
            with_why(out, self.meta)
            if err is not None:
                err.body = out
                raise err
            return out

    def _finish(self) -> None:
        """手機送了「結束」而且寫進去了（或接回來時就已經是）：關檔，清掉 room_pending（手機上沒有要補傳的了）。"""
        if self.done:
            return
        self.sink.close()
        meta = self.store.meta()
        if self.sink.ready:
            old = json.loads(meta.get("room_late") or "{}")
            self.store.set_meta("room_late", {**old, "ended": _now_iso()})
        if "room_pending" in meta:
            drop_meta(self.store, "room_pending")
        self.done = True
        if self.sink.ready or "room_pending" in meta:   # 只有重送：清單沒有變
            self.on_change()

    def info(self) -> dict | None:
        """GET /api/room/state：已經接回來的就用它（current 是 False、state 是 late 或 ended）；還沒接回來是 None。"""
        with self.lock:
            return with_why(self.rs.info(), self.meta) if self.rs is not None and not (self.broken or self.closed) else None

    def close(self) -> None:
        with self.lock:
            self._close()

    def _close(self) -> None:
        self.closed = True
        try:
            if self.sink is not None:
                self.sink.close()
        except Exception:
            log.exception("補傳關檔失敗（第 %d 場）", self.mid)
        finally:
            if self.store is not None:
                self.store.close()
                self.store = None
