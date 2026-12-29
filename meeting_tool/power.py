"""開會時讓電腦不進入閒置睡眠：Windows 的 SetThreadExecutionState。

手機收音、或從遠端開始的會議，進行中電腦不能睡著，結束時清掉。

SetThreadExecutionState 的效果屬於**呼叫它的那條執行緒**：開始和結束要在同一條執行緒上做
（會議的工作執行緒；那條執行緒結束時 Windows 也會自動清掉）。在別條執行緒「結束」什麼都清不掉，
所以 KeepAwake 記下開始的執行緒，在別條執行緒結束會丟例外。同一條執行緒的狀態不會累計，
先結束的那個會把兩個都清掉，所以一條執行緒同時只能有一個 KeepAwake。

只讓系統不睡，不要求螢幕常亮（沒有設 ES_DISPLAY_REQUIRED）。不是 Windows 時什麼都不做，
但一樣檢查執行緒，用錯的地方在哪裡都看得出來。

用法（在會議的工作執行緒裡）：
    with KeepAwake():
        ...開會...
"""
from __future__ import annotations

import logging
import os
import threading

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

log = logging.getLogger("meeting_tool.power")

_active: set[int] = set()   # 有 KeepAwake 在作用中的執行緒
_lock = threading.Lock()


def _is_windows() -> bool:
    return os.name == "nt"


def _load_kernel32():
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)   # 自己的一份，設定參數型別不影響別人
    k.SetThreadExecutionState.argtypes = [ctypes.c_uint32]
    k.SetThreadExecutionState.restype = ctypes.c_uint32
    return k


class KeepAwake:
    """start() 和 stop() 要在同一條執行緒呼叫；也可以用 with。kernel32 給測試換成假的。"""

    def __init__(self, kernel32=None):
        self._k = kernel32
        self.thread: int | None = None   # 開始的執行緒
        self.active = False              # Windows 接受了（不是 Windows 或呼叫失敗時是 False）

    def start(self) -> bool:
        """開始讓電腦不睡。回傳 Windows 有沒有接受；不是 Windows 或失敗時回傳 False，會議照常進行。"""
        me = threading.get_ident()
        with _lock:
            if self.thread is not None:
                raise RuntimeError("KeepAwake 已經開始了")
            if me in _active:
                raise RuntimeError("這條執行緒已經有一個 KeepAwake（Windows 不會累計，先結束的會把兩個都清掉）")
            _active.add(me)
            self.thread = me
        k = self._kernel32()
        if k is None:
            return False
        try:
            self.active = bool(k.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED))
        except Exception:
            log.exception("SetThreadExecutionState 失敗")
        if not self.active:
            log.warning("沒辦法讓電腦不睡，開會時電腦仍可能進入睡眠")
        return self.active

    def stop(self) -> None:
        """清掉，電腦恢復可以睡。沒開始或已經結束時什麼都不做；在別條執行緒呼叫會丟例外（那樣清不掉）。"""
        if self.thread is None:
            return
        if threading.get_ident() != self.thread:
            raise RuntimeError("KeepAwake 要在開始的那條執行緒結束（SetThreadExecutionState 只對呼叫它的執行緒有效）")
        try:
            k = self._kernel32()
            if k is not None and not k.SetThreadExecutionState(ES_CONTINUOUS):
                log.warning("清除 SetThreadExecutionState 失敗")
        except Exception:   # 收尾不丟例外，免得蓋掉會議本身的錯誤
            log.exception("清除 SetThreadExecutionState 失敗")
        finally:
            with _lock:
                _active.discard(self.thread)
            self.thread = None
            self.active = False

    def _kernel32(self):
        if self._k is None and _is_windows():
            try:
                self._k = _load_kernel32()
            except Exception:
                log.exception("載入 kernel32 失敗")
        return self._k

    def __enter__(self) -> "KeepAwake":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


def keep_awake(kernel32=None) -> KeepAwake:
    """with keep_awake(): ...  進入時開始、離開時（包括出錯）清掉，兩者都在同一條執行緒。"""
    return KeepAwake(kernel32)
