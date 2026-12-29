"""抓「使用者選的那一個視窗」的畫面。只用 ctypes 和 numpy，不需要另外安裝套件。

- 只抓一個視窗的內容區：PrintWindow(PW_CLIENTONLY | PW_RENDERFULLCONTENT) 畫進記憶體裡的點陣圖。
  視窗被別的視窗蓋住也抓得到它自己的內容，不會抓到蓋在上面的東西；GDI 不會畫出 Windows.Graphics.Capture 的黃框。
- 沒有任何抓整個螢幕或螢幕區域的程式（不取螢幕的 DC、不從螢幕複製像素）。視窗抓不到就回報原因，不會改抓別的。
- 視窗標題只用來檢查「還是同一個畫面」，只留在記憶體裡：不存檔、不寫記錄、不送出。

量測條件：Windows 10、單一 1920x1080 螢幕、100% 縮放，合成的 tkinter 與 D3D 視窗。
內容區 1600x900 每次約 20 ms、CPU 約 4 ms；被完全蓋住、目標視窗沒回應時照樣抓得到。尚未以實際的會議軟體視窗驗證。
"""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes as W
from pathlib import Path

import numpy as np

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

HANDLE = ctypes.c_void_p
DIB_RGB_COLORS = 0
BI_RGB = 0
PW_CLIENTONLY = 1
PW_RENDERFULLCONTENT = 2
GA_ROOT = 2
GW_OWNER = 4
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79
DPI_CTX_PER_MONITOR_V2 = -4

PANEL_TITLE = "會議助手"   # 面板的頁面標題（static/index.html）：標題含這幾個字的視窗一律不抓
MIN_SIDE = 200            # 內容區比這個小就不抓（也擋掉縮到最小時 160x28 的標題列）
COVER_STEP = 64           # 檢查「被完全蓋住」時每隔幾個像素取一個點


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", W.DWORD), ("biWidth", W.LONG), ("biHeight", W.LONG), ("biPlanes", W.WORD),
                ("biBitCount", W.WORD), ("biCompression", W.DWORD), ("biSizeImage", W.DWORD),
                ("biXPelsPerMeter", W.LONG), ("biYPelsPerMeter", W.LONG), ("biClrUsed", W.DWORD),
                ("biClrImportant", W.DWORD)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", W.DWORD * 3)]


WNDENUMPROC = ctypes.WINFUNCTYPE(W.BOOL, HANDLE, W.LPARAM)


def _proto(dll, name, restype, *argtypes):
    f = getattr(dll, name)
    f.restype = restype
    f.argtypes = list(argtypes)


# 64 位元：所有 handle 都用 c_void_p
_proto(user32, "GetSystemMetrics", ctypes.c_int, ctypes.c_int)
_proto(user32, "EnumWindows", W.BOOL, WNDENUMPROC, W.LPARAM)
_proto(user32, "IsWindow", W.BOOL, HANDLE)
_proto(user32, "IsWindowVisible", W.BOOL, HANDLE)
_proto(user32, "IsIconic", W.BOOL, HANDLE)
_proto(user32, "GetWindowTextLengthW", ctypes.c_int, HANDLE)
_proto(user32, "GetWindowTextW", ctypes.c_int, HANDLE, W.LPWSTR, ctypes.c_int)
_proto(user32, "GetClassNameW", ctypes.c_int, HANDLE, W.LPWSTR, ctypes.c_int)
_proto(user32, "GetWindowThreadProcessId", W.DWORD, HANDLE, ctypes.POINTER(W.DWORD))
_proto(user32, "GetWindowRect", W.BOOL, HANDLE, ctypes.POINTER(W.RECT))
_proto(user32, "GetClientRect", W.BOOL, HANDLE, ctypes.POINTER(W.RECT))
_proto(user32, "ClientToScreen", W.BOOL, HANDLE, ctypes.POINTER(W.POINT))
_proto(user32, "GetAncestor", HANDLE, HANDLE, W.UINT)
_proto(user32, "GetWindow", HANDLE, HANDLE, W.UINT)
_proto(user32, "WindowFromPoint", HANDLE, W.POINT)
_proto(user32, "GetWindowLongPtrW", ctypes.c_ssize_t, HANDLE, ctypes.c_int)
_proto(user32, "PrintWindow", W.BOOL, HANDLE, HANDLE, W.UINT)
_proto(user32, "GetWindowDisplayAffinity", W.BOOL, HANDLE, ctypes.POINTER(W.DWORD))
_proto(user32, "SetThreadDpiAwarenessContext", HANDLE, HANDLE)
_proto(gdi32, "CreateCompatibleDC", HANDLE, HANDLE)
_proto(gdi32, "CreateDIBSection", HANDLE, HANDLE, ctypes.POINTER(BITMAPINFO), W.UINT,
       ctypes.POINTER(ctypes.c_void_p), HANDLE, W.DWORD)
_proto(gdi32, "SelectObject", HANDLE, HANDLE, HANDLE)
_proto(gdi32, "DeleteObject", W.BOOL, HANDLE)
_proto(gdi32, "DeleteDC", W.BOOL, HANDLE)
_proto(gdi32, "GdiFlush", W.BOOL)
_proto(dwmapi, "DwmGetWindowAttribute", ctypes.c_long, HANDLE, W.DWORD, ctypes.c_void_p, W.DWORD)
_proto(kernel32, "OpenProcess", HANDLE, W.DWORD, W.BOOL, W.DWORD)
_proto(kernel32, "CloseHandle", W.BOOL, HANDLE)
_proto(kernel32, "QueryFullProcessImageNameW", W.BOOL, HANDLE, W.DWORD, W.LPWSTR, ctypes.POINTER(W.DWORD))
_proto(kernel32, "GetCurrentProcessId", W.DWORD)


class CaptureError(RuntimeError):
    pass


def _no_real_capture_in_tests() -> None:
    """自動測試不抓真的視窗、不列出真的視窗標題；要測真的擷取（對自己開的測試視窗）必須明確設環境變數。"""
    if "PYTEST_CURRENT_TEST" in os.environ and os.environ.get("MEETING_TOOL_SCREEN_TEST") != "1":
        raise CaptureError("自動測試時不擷取真的視窗（要測請設 MEETING_TOOL_SCREEN_TEST=1）")


class thread_dpi:
    """這條執行緒暫時用 per-monitor v2 的 DPI 設定，視窗大小和像素才是真的（不是被縮放過的）。離開時還原。"""

    def __enter__(self):
        self.old = user32.SetThreadDpiAwarenessContext(HANDLE(DPI_CTX_PER_MONITOR_V2))
        return self

    def __exit__(self, *exc):
        if self.old:
            user32.SetThreadDpiAwarenessContext(HANDLE(self.old))
        return False


def _rect(r: W.RECT) -> tuple[int, int, int, int]:
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def title_of(hwnd) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 2)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def class_of(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def pid_of(hwnd) -> int:
    pid = W.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def exe_of(pid: int) -> str:
    """執行檔名（例如 chrome.exe）；查不到就是空字串。"""
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = W.DWORD(1024)
        if not kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return ""
        return Path(buf.value).name
    finally:
        kernel32.CloseHandle(h)


def client_rect_screen(hwnd) -> tuple[int, int, int, int]:
    r = W.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(r)):
        raise CaptureError("視窗不見了")
    p = W.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(p))
    return p.x, p.y, r.right, r.bottom


def is_cloaked(hwnd) -> int:
    v = W.DWORD(0)
    if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(v), ctypes.sizeof(v)) != 0:
        return 0
    return v.value


def window_state(hwnd) -> str:
    """gone | hidden | minimized | cloaked | ok"""
    if not user32.IsWindow(hwnd):
        return "gone"
    if not user32.IsWindowVisible(hwnd):
        return "hidden"
    if user32.IsIconic(hwnd):
        return "minimized"
    if is_cloaked(hwnd):
        return "cloaked"
    return "ok"


def display_affinity(hwnd) -> int:
    v = W.DWORD(0)
    if not user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(v)):
        return 0
    return v.value


def _bmi(w: int, h: int) -> BITMAPINFO:
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h          # 由上往下
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB
    return bmi


def grab_client(hwnd) -> tuple[np.ndarray, bool]:
    """PrintWindow 把視窗的內容區畫進記憶體裡的點陣圖（不碰螢幕）。回傳（BGRA 陣列, PrintWindow 的結果）。"""
    _, _, w, h = client_rect_screen(hwnd)
    if w <= 0 or h <= 0:
        raise CaptureError(f"視窗大小是 {w}x{h}")
    hdc = gdi32.CreateCompatibleDC(None)
    if not hdc:
        raise CaptureError("CreateCompatibleDC 失敗")
    bits = ctypes.c_void_p()
    hbmp = gdi32.CreateDIBSection(hdc, ctypes.byref(_bmi(w, h)), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
    if not hbmp or not bits.value:
        gdi32.DeleteDC(hdc)
        raise CaptureError("CreateDIBSection 失敗")
    old = gdi32.SelectObject(hdc, hbmp)
    try:
        ok = bool(user32.PrintWindow(hwnd, hdc, PW_CLIENTONLY | PW_RENDERFULLCONTENT))
        gdi32.GdiFlush()
        arr = (ctypes.c_ubyte * (w * h * 4)).from_address(bits.value)
        out = np.ctypeslib.as_array(arr).reshape(h, w, 4).copy()
    finally:
        gdi32.SelectObject(hdc, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc)
    out[:, :, 3] = 255
    return out, ok


def looks_blank(a: np.ndarray, black_frac: float = 0.98) -> bool:
    sub = a[::8, ::8, :3]
    return bool((sub.max(axis=2) <= 2).mean() >= black_frac)


def visible_fraction(hwnd, step: int = COVER_STEP) -> float:
    """內容區裡，最上層就是這個視窗（或它的子視窗）的取樣點比例。0 表示完全被蓋住（或在螢幕外）。"""
    x, y, w, h = client_rect_screen(hwnd)
    g = user32.GetSystemMetrics
    vx, vy, vw, vh = g(SM_XVIRTUALSCREEN), g(SM_YVIRTUALSCREEN), g(SM_CXVIRTUALSCREEN), g(SM_CYVIRTUALSCREEN)
    n = hit = 0
    for py in range(y + step // 2, y + h, step):
        for px in range(x + step // 2, x + w, step):
            n += 1
            if not (vx <= px < vx + vw and vy <= py < vy + vh):
                continue
            top = user32.WindowFromPoint(W.POINT(px, py))
            if top and user32.GetAncestor(top, GA_ROOT) == hwnd:
                hit += 1
    return hit / n if n else 0.0


def list_windows() -> list[dict]:
    """給使用者挑的視窗：大致是 Alt-Tab 看得到的、內容區夠大、不是本程式、標題沒有「會議助手」。
    回傳 hwnd、標題、執行檔名、內容區大小。標題只回給本機的面板，不存、不記錄。"""
    _no_real_capture_in_tests()
    out: list[dict] = []
    me = kernel32.GetCurrentProcessId()

    def cb(hwnd, lparam):
        try:
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd) or is_cloaked(hwnd):
                return True
            ex = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
            if ex & WS_EX_TOOLWINDOW or (user32.GetWindow(hwnd, GW_OWNER) and not ex & WS_EX_APPWINDOW):
                return True
            title = title_of(hwnd)
            pid = pid_of(hwnd)
            if not title or PANEL_TITLE in title or pid == me:
                return True
            with thread_dpi():
                _, _, w, h = client_rect_screen(hwnd)
            if w < MIN_SIDE or h < MIN_SIDE:
                return True
            out.append({"hwnd": int(hwnd), "title": title, "exe": exe_of(pid), "w": w, "h": h})
        except Exception:
            pass
        return True

    if not user32.EnumWindows(WNDENUMPROC(cb), 0):
        raise CaptureError("列出視窗失敗")
    return out


# 自己在內容區畫分頁列、網址列的視窗：Chrome、Edge 與用 Chromium 做的程式（新版 Teams、Slack、VS Code…）、Firefox。
# 「只抓內容區」對它們沒有用，分頁的標題和網址會在截圖裡（預覽時提醒使用者用「上」裁掉）。
TABBED_CLASSES = ("Chrome_WidgetWin_1", "MozillaWindowClass")


class WindowSource:
    """screen.FrameSource 的實作：使用者選的那一個視窗。
    - 視窗關了，或同一個 hwnd 換成別的程式的視窗 → gone（不會改去找別的視窗）。
    - 縮到最小、隱藏、在別的虛擬桌面、太小、禁止擷取、全黑 → 這一秒跳過。
    - 標題含「會議助手」，或和預覽時不一樣（例如瀏覽器切到別的分頁）→ title，這一秒跳過；切回來就繼續。
    crop 是裁掉的比例（上, 下, 左, 右），用來裁掉與會者的視訊縮圖。"""

    def __init__(self, hwnd: int, crop: tuple[float, float, float, float] | None = None):
        _no_real_capture_in_tests()
        self.hwnd = HANDLE(int(hwnd)).value
        if not user32.IsWindow(self.hwnd):
            raise CaptureError("找不到這個視窗")
        self.pid, self.cls, self.title = pid_of(self.hwnd), class_of(self.hwnd), title_of(self.hwnd)
        if PANEL_TITLE in self.title or self.pid == kernel32.GetCurrentProcessId():
            raise CaptureError("不能擷取面板或本程式的視窗")
        self.describe = exe_of(self.pid) or "視窗"
        self.crop = crop
        self.covered = False
        self.tabbed = self.cls in TABBED_CLASSES

    def same_window(self) -> bool:
        return (bool(user32.IsWindow(self.hwnd)) and pid_of(self.hwnd) == self.pid
                and class_of(self.hwnd) == self.cls)

    def open(self) -> None:
        if not self.same_window():
            raise CaptureError("視窗已經關掉了")

    def close(self) -> None:
        pass

    def grab(self) -> tuple[np.ndarray | None, str]:
        from .screen import crop_rel
        if not self.same_window():
            return None, "gone"
        st = window_state(self.hwnd)
        if st != "ok":
            return None, st
        title = title_of(self.hwnd)
        if PANEL_TITLE in title or title != self.title:
            return None, "title"
        with thread_dpi():
            try:
                _, _, w, h = client_rect_screen(self.hwnd)
                if w < MIN_SIDE or h < MIN_SIDE:
                    return None, "too_small"
                img, ok = grab_client(self.hwnd)
            except CaptureError:
                return None, "gone" if not self.same_window() else "failed"
            if not ok:
                return None, "failed"
            if looks_blank(img):
                return None, "protected" if display_affinity(self.hwnd) else "blank"
            self.covered = visible_fraction(self.hwnd) < 0.02
        # 抓圖要幾十毫秒：這段時間切到別的分頁（或面板），抓到的就是別的內容。抓完再檢查一次，變了就丟掉
        if not self.same_window():
            return None, "gone"
        title = title_of(self.hwnd)
        if PANEL_TITLE in title or title != self.title:
            return None, "title"
        return crop_rel(img, self.crop), "ok"
