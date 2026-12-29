"""畫面變化偵測。純函式核心：輸入只有時間和格子亮度，不碰螢幕、不碰檔案。
門檻是用合成情境調出來的（tests/data/screen_scenarios.npz，59 個情境；tests/test_screen_detect.py 會全部跑一遍）。

to_grid(frame)            一張畫面 → 96x54 格的平均亮度
ChangeDetector.feed(t, g) 每秒呼叫一次，回傳 None 或 Shot（要存的一張，或「回到存過的某一張」）
ChangeDetector.commit(s)  存檔成功後才呼叫；沒呼叫的話下一秒會再提一次

判斷方式：
1. 一格的平均亮度差超過 cell_th 算「這格變了」。
2. 和上一張存的比（level）：
   2 換頁：變了 big_frac 以上 → 畫面不動（變動不超過 still_frac）滿 settle 秒就存。
   1 小變化：變了 small_frac 以上，而且變的格子橫向連成一長條（多一行字）→ 這個差異持續 small_settle 秒才存。
     通知只出現 4、5 秒，等不到；縮圖裡的人動一下是一小塊，不是一長條。
   0 一樣。
3. 老是在動的格子（最近 60 秒有 4 個 5 秒桶動過）不參加比對；它們沿著某一邊排成一條時，整條都不比（視訊縮圖列）。
4. 存之前先和這場會議存過的每一張比，一樣就回報「回到舊的一張」，不另外存檔。
5. 一直在動（影片、捲動）時不存（force_sec 預設 0：影片畫面硬存下來也沒用，還會被送出去）。
   兩張至少隔 min_gap 秒；任何 60 秒內最多 max_per_min 張；全黑全白不存。
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

import numpy as np


@dataclass(frozen=True)
class Params:
    grid_w: int = 96
    grid_h: int = 54
    cell_th: float = 8.0          # 一格的平均亮度（0 到 255）差超過這麼多才算這格變了
    still_frac: float = 0.05      # 「不動」：和穩定起點那張比，變了的格子不超過這個比例（容許還沒認出來的縮圖、滑鼠）
    small_frac: float = 0.006     # 小變化至少要變這個比例
    big_frac: float = 0.08        # 超過這個比例是換頁
    settle: float = 1.5           # 要不動這麼久才存
    small_settle: float = 6.0     # 小變化要持續這麼久才存
    small_run: int = 16           # 小變化要有橫向連續這麼多格（寬度的六分之一，1080p 是 320 像素）
    warmup_sec: float = 15.0      # 開始後這麼久之內只存換頁，不存小變化（還在認哪些格子老是在動；至少要 (busy_buckets-1)*bucket_sec）
    min_gap: float = 10.0         # 兩張之間至少隔這麼久
    max_per_min: int = 4          # 任何 60 秒內最多存幾張
    force_sec: float = 0.0        # 一直在動時每隔這麼久硬存一張；0 = 不硬存
    max_churn_frac: float = 0.35  # 一秒內超過這個比例的格子在變：整個畫面在動，不拿來學「老是在動的格子」
    bucket_sec: float = 5.0       # 「老是在動」：把時間切成 5 秒一桶
    n_buckets: int = 12           # 看最近 12 桶（60 秒）
    busy_buckets: int = 4         # 其中 4 桶以上有動過 → 這格不參加比對
    bucket_min_hits: int = 1      # 一桶裡要動幾次才算這桶有動過
    release_sec: float = 10.0     # 不在邊條裡、老是在動的格子全部安靜這麼久 → 那是捲動停了，解除
    max_loose_frac: float = 0.10  # 不在邊條裡、老是在動的格子超過這個比例：畫面還在動（捲動、影片、大頭畫面），先不存
    band: bool = True             # 邊上整條（視訊縮圖列）一起不比
    band_line_frac: float = 0.10  # 一行（列）有這個比例的格子老是在動，就算那一行是縮圖列
    band_max_frac: float = 0.30   # 縮圖列最多佔畫面的這個比例
    band_hold: float = 120.0      # 縮圖列認定後至少維持這麼久
    band_pad: int = 1             # 縮圖列往內多算幾行（縮圖的邊框、發言框）
    suspect: int = 2              # 小變化不算「隔 5 秒以上又動」的格子（發言框、滑鼠）。0 關；1 開；2 開，換頁時歸零
    suspect_span: int = 2         # 最早和最晚動過的兩桶至少隔幾桶
    blank_range: float = 6.0      # 整張最亮和最暗的格子差不到這麼多：全黑或全白，不存
    min_valid_frac: float = 0.4   # 參加比對的格子少於這個比例：當成一直在動
    gap_sec: float = 5.0          # 兩次呼叫隔超過這麼久（暫停、擷取失敗）：穩定時間重新算


LUMA_BGR = np.array([0.114, 0.587, 0.299], np.float32)


@lru_cache(maxsize=16)
def _edges(h: int, w: int, gh: int, gw: int):
    ys = (np.arange(gh + 1) * h) // gh
    xs = (np.arange(gw + 1) * w) // gw
    area = ((ys[1:] - ys[:-1])[:, None] * (xs[1:] - xs[:-1])[None, :]).astype(np.float32)
    return ys[:-1].copy(), xs[:-1].copy(), area


def to_grid(frame: np.ndarray, gw: int = 96, gh: int = 54) -> np.ndarray:
    """畫面（高x寬 灰階，或 高x寬x4 的 BGRA）→ gh x gw 格的平均亮度，float32。畫面大小不限（至少 gw x gh 像素）。"""
    h, w = frame.shape[:2]
    ys, xs, area = _edges(h, w, gh, gw)
    s = np.add.reduceat(frame, ys, axis=0, dtype=np.uint32)
    s = np.add.reduceat(s, xs, axis=1)
    if s.ndim == 3:
        s = s[:, :, :3].astype(np.float32) @ LUMA_BGR
    return (s / area).astype(np.float32)


def signature(grid: np.ndarray) -> bytes:
    """存進資料庫的指紋：每格一個位元組，由左到右、由上到下。"""
    return np.clip(np.rint(grid), 0, 255).astype(np.uint8).tobytes()


def longest_run(m: np.ndarray) -> int:
    """布林格子裡橫向最長的一條；中間斷一格（字和字之間的空白）照樣算連著。"""
    c = m.copy()
    c[:, 1:-1] |= m[:, :-2] & m[:, 2:]
    best = 0
    run = np.zeros(c.shape[0], np.int32)
    for x in range(c.shape[1]):
        run = np.where(c[:, x], run + 1, 0)
        best = max(best, int(run.max()))
    return best


def edge_bands(busy: np.ndarray, line_frac: float, max_frac: float) -> tuple[int, int, int, int]:
    """老是在動的格子如果沿著某一邊排成一條，回傳那一條有幾行：（上, 下, 左, 右）。"""
    gh, gw = busy.shape

    def depth(lines: np.ndarray, n: int) -> int:
        limit = int(n * max_frac)
        d = 0
        for i in range(limit + 1):
            if lines[i]:
                if i == limit:
                    return 0          # 一路忙到上限之外：不是邊上的一條，是整片在動
                d = i + 1
            elif i - d >= 1:
                break                 # 連續兩行不忙：到此為止
        return d

    def find(b: np.ndarray, axis: int, n: int) -> tuple[int, int]:
        if b.size == 0:
            return 0, 0
        lines = b.mean(axis=axis) >= line_frac
        return depth(lines, n), depth(lines[::-1], n)

    top, bottom = find(busy, 1, gh)
    left, right = find(busy, 0, gw)
    # 把另一個方向的邊條拿掉再算一次：右邊直的一條才不會被當成上面也有一條
    top2, bottom2 = find(busy[:, left:gw - right], 1, gh)
    left2, right2 = find(busy[top:gh - bottom], 0, gw)
    return top2, bottom2, left2, right2


def compare(g: np.ndarray, ref: np.ndarray, both: np.ndarray, p: Params, fresh: np.ndarray | None = None) -> tuple[float, int]:
    """兩張格子圖比一比：回傳（變了的比例, 0 一樣／1 小變化／2 換頁）。both：兩張都可以比的格子；fresh：小變化只看這些格子。"""
    n = int(both.sum())
    if n < p.min_valid_frac * both.size:
        return 1.0, 2
    d = (np.abs(g - ref) > p.cell_th) & both
    f = int(d.sum()) / n
    if f >= p.big_frac:
        return f, 2
    if fresh is not None:
        d &= fresh
    if int(d.sum()) >= p.small_frac * n and longest_run(d) >= p.small_run:
        return f, 1
    return f, 0


@dataclass
class Known:
    id: int
    t: float
    grid: np.ndarray
    valid: np.ndarray


@dataclass
class Shot:
    t: float
    kind: str               # new：要存一張；revisit：畫面回到存過的某一張，不另外存檔
    reason: str             # first、page、small、moving、same
    frac: float             # 和上一張比，變了多少比例
    same_as: int | None     # revisit：回到哪一張
    grid: np.ndarray
    valid: np.ndarray       # False 的是當時認定的邊條（視訊縮圖列）
    band: tuple[int, int, int, int]   # 當時認定的邊條有幾行：上、下、左、右


class ChangeDetector:
    def __init__(self, p: Params = Params()):
        self.p = p
        shape = (p.grid_h, p.grid_w)
        self.t0: float | None = None                 # 第一次收到畫面的時間
        self.prev: np.ndarray | None = None
        self.prev_t = 0.0
        self.anchor: np.ndarray | None = None        # 「不動」的起點那一張
        self.still_since = 0.0
        self.motion_since: float | None = None
        self.small_since: float | None = None        # 小變化從什麼時候開始一直都在
        self.hits = np.zeros(shape, np.uint32)       # 每格一串位元：最近幾桶有沒有動過
        self.shits = np.zeros(shape, np.uint32)      # 同上，但換頁時歸零（只給小變化用）
        self.cnt = np.zeros(shape, np.uint8)         # 這一桶裡每格動了幾次
        self.bucket: int | None = None
        self.band = [0, 0, 0, 0]
        self.band_t = [-1e18] * 4
        self.loose_t = 0.0                           # 邊條以外、老是在動的格子上一次有動的時間
        self.known: list[Known] = []
        self.ref: Known | None = None                # 目前畫面對應的那一張
        self.shot_times: list[float] = []
        self.last_event_t = -1e18
        self.blank = False
        self.dbg: dict = {}
        n = 1 << p.n_buckets
        self._pop = np.array([bin(i).count("1") for i in range(n)], np.uint8)
        self._span = np.array([0 if i == 0 else i.bit_length() - (i & -i).bit_length() for i in range(n)], np.uint8)

    # ---- 外部呼叫 ----
    def gap(self) -> None:
        """暫停或擷取中斷之後：穩定時間重新算，存過的指紋留著。"""
        self.prev = None

    def forget_current(self) -> None:
        """畫面中斷之後（暫停、視窗一度抓不到）：不再假設螢幕上還是上一張。之後畫面穩定下來，
        和存過的某一張一樣就回報 revisit，不一樣就回報 new。存過的指紋都留著。"""
        self.ref = None
        self.prev = None

    def load(self, shot_id: int, t: float, sig: bytes, valid: np.ndarray | None = None) -> None:
        """程式重啟後把資料庫裡存過的指紋放回來（最後放的那一張當成目前的畫面）。"""
        g = np.frombuffer(sig, np.uint8).astype(np.float32).reshape(self.p.grid_h, self.p.grid_w)
        k = Known(shot_id, t, g, np.ones(g.shape, bool) if valid is None else valid)
        self.known.append(k)
        self.ref = k

    def commit(self, shot: Shot, shot_id: int | None = None) -> None:
        if shot.kind == "new":
            k = Known(len(self.known) + 1 if shot_id is None else shot_id, shot.t, shot.grid, shot.valid)
            self.known.append(k)
            self.ref = k
            self.shot_times.append(shot.t)
        else:
            self.ref = next(k for k in self.known if k.id == shot.same_as)
        self.last_event_t = shot.t
        self.small_since = None

    def feed(self, t: float, g: np.ndarray) -> Shot | None:
        p = self.p
        self.dbg = {}   # 這一次沒有比對（第一張、中斷之後）就是空的，不留上一次的數字
        if self.t0 is None:
            self.t0 = t
        if self.prev is None or t < self.prev_t or t - self.prev_t > p.gap_sec:
            self.prev, self.prev_t = g, t
            self.anchor, self.still_since, self.motion_since, self.small_since = g, t, None, None
            self.loose_t = t
            return None
        # 1. 和上一秒比：哪些格子變了，記進「老是在動」的紀錄
        changed = np.abs(g - self.prev) > p.cell_th
        frac_all = float(changed.mean())
        self._roll(t)
        if frac_all <= p.max_churn_frac:
            if p.bucket_min_hits <= 1:
                self.hits[changed] |= 1
            else:
                self.cnt[changed] += 1
                self.hits[self.cnt >= p.bucket_min_hits] |= 1
        if p.suspect == 2 and frac_all >= p.big_frac:
            self.shits[:] = 0                       # 換頁了：之前哪裡動過不算數
        elif frac_all <= p.max_churn_frac:
            self.shits[changed] |= 1
        self.prev, self.prev_t = g, t

        # 2. 哪些格子不比
        mask, band = self._mask(t)
        loose = mask & ~band
        if not loose.any() or (changed & loose).any():
            self.loose_t = t
        elif t - self.loose_t >= p.release_sec:
            self.hits[loose] = 0                    # 捲動停了：這些格子重新參加比對
            mask, band = self._mask(t)
            loose = mask & ~band
        valid = ~mask
        n_valid = int(valid.sum())

        # 3. 畫面有沒有在動
        whole = (frac_all > p.max_churn_frac or n_valid < p.min_valid_frac * valid.size
                 or float(loose.mean()) > p.max_loose_frac)
        moved = int(((np.abs(g - self.anchor) > p.cell_th) & valid).sum()) / max(1, n_valid)
        if whole or moved > p.still_frac:
            self.anchor, self.still_since = g, t
            if self.motion_since is None:
                self.motion_since = t
        still_for = t - self.still_since
        if still_for >= p.settle:
            self.motion_since = None

        # 4. 和目前對應的那一張比
        self.blank = float(g.max() - g.min()) < p.blank_range
        fresh = self._span[self.shits] < p.suspect_span if p.suspect else None
        frac, level = (1.0, 2) if self.ref is None else compare(g, self.ref.grid, valid & self.ref.valid, p, fresh)
        if level == 1 and t - self.t0 < p.warmup_sec:
            level = 0
        if level == 0 or self.blank:
            self.small_since = None
        elif self.small_since is None:
            self.small_since = t
        self.dbg = {"frac_all": frac_all, "moved": moved, "frac_ref": frac, "level": level,
                    "masked": 1 - n_valid / valid.size, "still_for": still_for,
                    "small_for": 0.0 if self.small_since is None else t - self.small_since}
        if self.blank or level == 0:
            return None
        if t - self.last_event_t < p.min_gap:
            return None
        if sum(1 for s in self.shot_times if t - s < 60.0) >= p.max_per_min:
            return None
        ready = still_for >= p.settle and (level == 2 or t - self.small_since >= p.small_settle)
        forced = (p.force_sec > 0 and level == 2 and self.motion_since is not None
                  and t - max(self.motion_since, self.last_event_t) >= p.force_sec)
        if not (ready or forced):
            return None

        # 5. 這場會議存過的每一張都比：回到舊的一頁不再存
        best, best_level, best_f = None, 3, 1.0
        for k in self.known:
            f, lv = compare(g, k.grid, valid & k.valid, p, fresh)
            if (lv, f) < (best_level, best_f):
                best, best_level, best_f = k, lv, f
        bands = (self.band[0], self.band[1], self.band[2], self.band[3])
        if best is not None and best_level == 0 and ready:
            return Shot(t, "revisit", "same", frac, best.id, g, ~band, bands)
        if not ready and best_level < 2:
            return None                           # 還在動，而且和某一張存過的差不多：等它停下來再說
        reason = "first" if self.ref is None else "moving" if not ready else "page" if level == 2 else "small"
        return Shot(t, "new", reason, frac, None, g, ~band, bands)

    # ---- 內部 ----
    def _roll(self, t: float) -> None:
        b = int(t // self.p.bucket_sec)
        if self.bucket is None:
            self.bucket = b
        if b != self.bucket:
            k = np.uint32(min(b - self.bucket, self.p.n_buckets))
            keep = np.uint32((1 << self.p.n_buckets) - 1)
            self.hits = (self.hits << k) & keep
            self.shits = (self.shits << k) & keep
            self.cnt[:] = 0
            self.bucket = b

    def _mask(self, t: float) -> tuple[np.ndarray, np.ndarray]:
        """回傳（不參加比對的格子, 其中屬於邊條的格子）。"""
        p = self.p
        busy = self._pop[self.hits] >= p.busy_buckets
        band = np.zeros(busy.shape, bool)
        if p.band:
            now = edge_bands(busy, p.band_line_frac, p.band_max_frac) if busy.any() else (0, 0, 0, 0)
            now = tuple(d + p.band_pad if d else 0 for d in now)
            for e in range(4):
                if now[e] >= self.band[e] or t - self.band_t[e] > p.band_hold:
                    self.band[e], self.band_t[e] = now[e], t
            top, bottom, left, right = self.band
            if top or bottom or left or right:
                gh, gw = busy.shape
                band[:top] = True
                band[gh - bottom:] = True
                band[:, :left] = True
                band[:, gw - right:] = True
        return busy | band, band
