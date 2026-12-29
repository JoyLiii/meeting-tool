"""切句：把一路 16 kHz 單聲道音訊切成一句一句送去辨識。

規則：
- 這段話不到 4 秒：停頓 0.6 秒就切。
- 4 到 6 秒：停頓 0.3 秒就切。
- 超過 6 秒：遇到 0.1 秒的停頓就切（cut_reason = forced）。
- 撐到 9 秒還沒停：直接在第 9 秒切開（cut_reason = max）。
送辨識時每句前後各多帶 0.15 秒。

語音偵測用 faster-whisper 內附的 Silero VAD，一段一段串流計算，結果和整段一次算完全相同。
所有位置都用「這一路第幾個樣本」表示，換成會議時間是呼叫端（StreamClock）的事。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import numpy as np

SR = 16000
WIN = 512                 # VAD 一個視窗 32 毫秒
TH, NEG = 0.5, 0.35       # 超過 TH 算開始說話；說話中低於 NEG 才算可能停了
MIN_SIL_WIN = 4           # 連續約 0.1 秒的靜音才算一段話結束（min_silence_duration_ms=100）
MIN_SPEECH_WIN = 4        # 不到約 0.1 秒的聲音不算一段話（min_speech_duration_ms=100）
PAD = int(0.15 * SR)
MAX = 9 * SR
SILENCE_KEEP = int(0.5 * SR)


class StreamVAD:
    """串流版的 Silero VAD：保留模型的內部狀態，每湊滿一個視窗算一次說話機率。"""

    def __init__(self, session=None) -> None:
        if session is None:   # 家用：向 faster-whisper 借它內附的模型；公司小程式版自己帶一份（meeting_tool/desk/vad.py）
            from faster_whisper.vad import get_vad_model
            session = get_vad_model().session
        self.session = session
        self.h = np.zeros((1, 1, 128), np.float32)
        self.c = np.zeros((1, 1, 128), np.float32)
        self.ctx = np.zeros(64, np.float32)
        self.rest = np.zeros(0, np.float32)

    def __call__(self, audio: np.ndarray) -> np.ndarray:
        a = np.concatenate([self.rest, audio.astype(np.float32, copy=False)])
        n = len(a) // WIN * WIN
        self.rest = a[n:]
        if n == 0:
            return np.zeros(0, np.float32)
        b = a[:n].reshape(-1, WIN)
        ctx = np.vstack([self.ctx[None, :], b[:-1, -64:]])
        out, self.h, self.c = self.session.run(None, {"input": np.hstack([ctx, b]), "h": self.h, "c": self.c})
        self.ctx = b[-1, -64:].copy()
        return out.ravel()


@dataclass
class Utterance:
    start: int          # 這一路第幾個樣本開始說話
    end: int            # 第幾個樣本結束（不含）
    audio: np.ndarray   # 送辨識的聲音，前後各多帶 0.15 秒
    reason: str         # pause、forced、max、flush


def regions(probs: np.ndarray, base: int) -> list[tuple[int, int]]:
    """說話機率 → 說話的區間（樣本位置）。最後一段如果還在說，結束位置就是目前位置。"""
    out: list[tuple[int, int]] = []
    triggered, start, temp_end = False, 0, None
    for i, p in enumerate(probs):
        if p >= TH:
            temp_end = None
            if not triggered:
                triggered, start = True, i
        elif p < NEG and triggered:
            if temp_end is None:
                temp_end = i
            if i - temp_end >= MIN_SIL_WIN:
                if temp_end - start >= MIN_SPEECH_WIN:
                    out.append(((base + start) * WIN, (base + temp_end) * WIN))
                triggered, temp_end = False, None
    if triggered:  # 還在說，或剛停不到 0.1 秒
        end = temp_end if temp_end is not None else len(probs)
        out.append(((base + start) * WIN, (base + end) * WIN))
    return out


def decide(regs: list[tuple[int, int]], now: int, final: bool) -> tuple[int, int, str] | None:
    """依停頓和長度的規則決定第一句要不要切、切在哪。now 是目前收到的最後一個樣本位置。"""
    cur = regs[0][0]
    for i, (s, e) in enumerate(regs):
        if e - cur > MAX:
            return (cur, cur + MAX, "max") if now >= cur + MAX + PAD or final else None
        dur = e - cur
        nxt = regs[i + 1][0] if i + 1 < len(regs) else None
        gap = (nxt if nxt is not None else now) - e
        need = int((0.6 if dur < 4 * SR else 0.3 if dur < 6 * SR else 0.1) * SR)
        if gap >= need:
            if nxt is None and now < e + PAD and not final:
                return None  # 等後面多帶的 0.15 秒收進來
            return cur, e, ("pause" if dur < 6 * SR else "forced")
        if nxt is None:
            return (cur, e, "flush") if final else None
    return None


class Segmenter:
    def __init__(self, vad: Callable[[np.ndarray], np.ndarray] | None = None) -> None:
        self.vad = vad or StreamVAD()
        self.buf = np.zeros(0, np.float32)
        self.buf0 = 0                       # buf[0] 是這一路第幾個樣本（一定是視窗的整數倍）
        self.probs = np.zeros(0, np.float32)
        self.consumed = 0                   # 這個位置之前的聲音已經送出或確定是靜音

    @property
    def now(self) -> int:
        return self.buf0 + len(self.probs) * WIN

    def feed(self, audio: np.ndarray) -> list[Utterance]:
        self.buf = np.concatenate([self.buf, audio.astype(np.float32, copy=False)])
        self.probs = np.concatenate([self.probs, self.vad(audio)])
        return self._cut(final=False)

    def flush(self) -> list[Utterance]:
        """收音結束：還在緩衝區裡的話全部送出。"""
        return self._cut(final=True)

    def gap(self) -> list[Utterance]:
        """收音中斷（暫停）：還在緩衝區裡的話全部送出。之後進來的聲音從新的一句開始，
        不會和中斷前的聲音接成同一句。"""
        out = self._cut(final=True)
        self.consumed = self.buf0 + len(self.buf)
        return out

    def _cut(self, final: bool) -> list[Utterance]:
        out: list[Utterance] = []
        while True:
            now = self.now
            regs = [(max(s, self.consumed), e) for s, e in regions(self.probs, self.buf0 // WIN) if e > self.consumed]
            regs = [(s, e) for s, e in regs if e - s >= MIN_SPEECH_WIN * WIN or e == now]
            if not regs:
                self.consumed = max(self.consumed, now - SILENCE_KEEP)
                self._trim(self.consumed - PAD)
                return out
            cut = decide(regs, now, final)
            if cut is None:
                self._trim(regs[0][0] - PAD)
                return out
            s, e, reason = cut
            out.append(Utterance(s, e, self._slice(s - PAD, e + PAD), reason))
            self.consumed = e
            self._trim(e - PAD)

    def _slice(self, a: int, b: int) -> np.ndarray:
        a, b = max(a, self.buf0) - self.buf0, min(b, self.buf0 + len(self.buf)) - self.buf0
        return self.buf[a:b].copy()

    def _trim(self, pos: int) -> None:
        """丟掉 pos 之前的聲音，只在視窗邊界上切，說話機率跟著一起丟。"""
        k = max(0, (pos - self.buf0) // WIN)
        k = min(k, len(self.probs))
        if k:
            self.buf = self.buf[k * WIN:]
            self.probs = self.probs[k:]
            self.buf0 += k * WIN
