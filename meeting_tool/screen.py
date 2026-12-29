"""畫面截圖：檔案、編碼、看畫面的執行緒。

- FrameSource：真正抓畫面的東西（wincap.WindowSource：使用者選的那一個視窗）；測試用假的。
  grab() 回傳（BGRA 陣列或 None, 狀態）。狀態 "ok" 才有畫面；"gone" 是視窗沒了（不會回來）；其他是暫時抓不到。
- ScreenWatcher：一條執行緒 "screen"。每秒抓一張、交給 screen_detect.ChangeDetector 判斷；要存才縮小、編碼、寫檔，
  檔案寫好之後才呼叫 on_shot（= Pipeline.on_screen，先存資料庫再推送）。收音、辨識、分析都不等它。
- ScreenControl：一場即時會議的畫面擷取。會議中可以開始、停止、換視窗；暫停、沒有面板連著時先停住（hold）。
- ScreenFiles：data/meetings/<編號>/screens/ 底下的檔案。內容一樣的圖只存一個檔。ClaudeLLM 送出前用 load() 讀回來並核對雜湊值。

沒有開畫面擷取的會議不會 import 這個檔。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from fractions import Fraction
from pathlib import Path
from typing import Callable, Protocol

from .analyzer import ScreenMissing
from .screen_detect import ChangeDetector, Params, to_grid

log = logging.getLogger(__name__)

FOLDER = "screens"
MEDIA = {".jpg": "image/jpeg", ".png": "image/png"}
EXT = {v: k for k, v in MEDIA.items()}
MAGIC = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n"}
MAX_W, MAX_H = 1920, 1080      # 存檔（也是送出）的大小上限：只縮小不放大（視窗通常比這小）
MAX_EDGE, MAX_VISUAL_TOKENS, PATCH = 2576, 4784, 28   # 超過這個大小 API 會自己縮圖：一律在本機擋下
MAX_BYTES = 3_000_000
MAX_FILES = 600           # 一場會議最多存幾個檔（每小時最多 240 張，約兩個半小時）；到了就停止擷取
PNG_MAX_BPP = 0.33        # PNG 每像素超過這麼多位元組（照片、影片畫面）就改存 JPEG 4:4:4
JPEG_Q = (3, 5, 8, 12)    # JPEG 的品質（數字越大檔案越小）：超過 MAX_BYTES 就降一級再編
KEEP_IN_MEMORY = 4
COVERED_POLLS = 10        # 視窗連續這麼多秒被完全蓋住，就在狀態列提醒


def image_tokens(width: int, height: int) -> int:
    return -(-width // PATCH) * -(-height // PATCH)


def fits(width: int, height: int) -> bool:
    return (-(-width // PATCH) * PATCH <= MAX_EDGE and -(-height // PATCH) * PATCH <= MAX_EDGE
            and image_tokens(width, height) <= MAX_VISUAL_TOKENS)


def shrink(bgra, max_w: int = MAX_W, max_h: int = MAX_H):
    """BGRA 陣列 → av.VideoFrame，放得進 max_w x max_h（等比例、只縮小）。
    放得進就照原大小，不重新取樣：差一個像素的縮放也會讓一像素寬的筆畫變成兩條灰線，小字就糊了。"""
    import av
    import numpy as np
    f = av.VideoFrame.from_ndarray(np.ascontiguousarray(bgra), format="bgra")
    s = min(max_w / f.width, max_h / f.height)
    if s < 1.0:
        f = f.reformat(width=max(2, int(f.width * s)), height=max(2, int(f.height * s)), format="bgra",
                       interpolation="AREA")
    return f


def _enc(f, codec: str, pix: str, opts: dict | None = None) -> bytes:
    import av
    c = av.CodecContext.create(codec, "w")
    c.width, c.height, c.pix_fmt, c.time_base = f.width, f.height, pix, Fraction(1, 1)
    if opts:
        c.options = opts
    g = f.reformat(format=pix)
    return b"".join(bytes(p) for p in c.encode(g)) + b"".join(bytes(p) for p in c.encode(None))


def encode(f) -> tuple[bytes, str]:
    """文字畫面存 PNG（不失真，同樣的畫面編出來的位元組也一樣）；照片、影片這類 PNG 會很大的畫面改存 JPEG 4:4:4。
    回傳（位元組, 媒體類型）。"""
    png = _enc(f, "png", "rgb24")
    if len(png) <= PNG_MAX_BPP * f.width * f.height:
        return png, "image/png"
    for q in JPEG_Q:
        jpg = _enc(f, "mjpeg", "yuvj444p", {"qmin": str(q), "qmax": str(q)})
        if len(jpg) <= MAX_BYTES:
            break
    return jpg, "image/jpeg"


def encode_frame(bgra) -> dict:
    """畫面 → 縮小、編碼。回傳 width、height、data、media_type。太大（不該發生）就丟 ValueError。"""
    f = shrink(bgra)
    if not fits(f.width, f.height):
        raise ValueError(f"截圖太大（{f.width}x{f.height}），不存也不送")
    data, media = encode(f)
    if len(data) > MAX_BYTES:
        raise ValueError(f"截圖太大（{len(data):,} bytes），不存也不送")
    return {"width": f.width, "height": f.height, "data": data, "media_type": media}


def crop_rel(frame, crop: tuple[float, float, float, float] | None):
    """crop 是裁掉的比例（上, 下, 左, 右），每邊 0 到 0.45。"""
    if not crop:
        return frame
    h, w = frame.shape[:2]
    top, bottom, left, right = (min(0.45, max(0.0, float(x))) for x in crop)
    return frame[int(h * top): h - int(h * bottom), int(w * left): w - int(w * right)]


class FrameSource(Protocol):
    describe: str   # 給狀態列看的名稱（執行檔名），不含視窗標題

    def open(self) -> None: ...
    def grab(self) -> tuple[object, str]: ...
    def close(self) -> None: ...


class TooMany(Exception):
    pass


class ScreenFiles:
    """一場會議的截圖檔。內容一樣（雜湊值相同）的圖只存一個檔；檔名是存檔的順序（0001.png）。"""

    def __init__(self, meeting_folder: Path, lookup: Callable[[int], dict | None] | None = None):
        self.root = Path(meeting_folder)
        self.lookup = lookup
        self._mem: dict[str, tuple[str, bytes]] = {}   # 最近幾張的內容，送出時不必再讀硬碟
        self._by_sha: dict[str, dict] = {}
        self._lock = threading.Lock()
        d = self.root / FOLDER
        self._count = max((int(p.stem) for p in d.glob("*") if p.stem.isdigit()), default=0) if d.exists() else 0

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._by_sha)

    def save(self, data: bytes, media: str) -> tuple[dict, bool]:
        """寫檔（tmp → fsync → 改名），寫好才回傳。回傳（檔案欄位, 是不是新寫的檔）。"""
        if media not in MAGIC or not data.startswith(MAGIC[media]):
            raise ValueError("不是認得的圖檔")
        if len(data) > MAX_BYTES:
            raise ValueError(f"截圖太大（{len(data):,} bytes）")
        sha = hashlib.sha256(data).hexdigest()
        with self._lock:
            got = self._by_sha.get(sha)
            if got is not None:
                return dict(got), False
            if len(self._by_sha) >= MAX_FILES:
                raise TooMany(f"這場會議已經存了 {MAX_FILES} 張截圖")
            self._count += 1
            rel = f"{FOLDER}/{self._count:04d}{EXT[media]}"
        dst = self.root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + ".tmp")
        try:
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, dst)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        row = {"path": rel, "sha": sha, "bytes": len(data), "media_type": media}
        with self._lock:
            self._by_sha[sha] = row
            self._mem[sha] = (media, data)
            for k in list(self._mem)[:-KEEP_IN_MEMORY]:
                del self._mem[k]
        return dict(row), True

    def discard(self, row: dict) -> None:
        """剛寫好、還沒登記就不要了（抓到一半被暫停或停止）：刪檔。"""
        with self._lock:
            self._by_sha.pop(row["sha"], None)
            self._mem.pop(row["sha"], None)
        (self.root / row["path"]).unlink(missing_ok=True)

    def resolve(self, rel: str) -> Path:
        """資料庫裡的相對路徑 → 檔案。只接受 screens/ 底下、認得的副檔名。"""
        p = (self.root / rel).resolve()
        if p.parent != (self.root / FOLDER).resolve() or p.suffix not in MEDIA:
            raise ScreenMissing(f"截圖的路徑不對：{rel}")
        return p

    def load(self, entry: dict) -> tuple[str, bytes]:
        """輸入裡的一張（編號、雜湊值）→（媒體類型, 位元組）。找不到或內容不對就丟 ScreenMissing，那一輪不送出。"""
        with self._lock:
            hit = self._mem.get(entry["sha"])
        if hit is not None:
            return hit
        row = self.lookup(entry["id"]) if self.lookup is not None else None
        if row is None or row["sha"] != entry["sha"]:
            raise ScreenMissing(f"找不到第 {entry['id']} 張截圖的紀錄")
        p = self.resolve(row["path"])
        try:
            data = p.read_bytes()
        except OSError as e:
            raise ScreenMissing(f"第 {entry['id']} 張截圖的檔案讀不到：{type(e).__name__}") from e
        if hashlib.sha256(data).hexdigest() != entry["sha"]:
            raise ScreenMissing(f"第 {entry['id']} 張截圖的檔案內容和紀錄不一樣")
        return MEDIA[p.suffix], data


REASONS = {"minimized": "視窗縮到最小了", "hidden": "視窗被隱藏了", "cloaked": "視窗在別的虛擬桌面", "too_small": "視窗太小",
           "protected": "視窗禁止擷取（畫面是黑的）", "blank": "抓到的畫面是全黑的",
           "title": "視窗標題變了（可能切到別的分頁），先不擷取；切回原本的畫面就會繼續",
           "failed": "抓不到畫面", "save": "截圖存不進硬碟（可能是硬碟滿了，或檔案被別的程式鎖住）", "gone": "視窗關掉了"}
HOLDS = {"pause": "暫停中", "nopanel": "面板沒有開著，先不擷取",
         "remote": "手機按了繼續，遠端不能讓擷取繼續；請在電腦上重新開始擷取"}
COVERED_NOTE = "視窗被別的視窗完全蓋住，畫面可能沒有更新（面板請放在另一個視窗）"


class ScreenWatcher:
    """一個視窗的擷取。鎖 _reg 只在「檢查旗標＋登記」這一小段拿著；抓圖、編碼、寫檔都不拿鎖。
    所以停住、停止不必等一張正在抓的畫面（就算目標視窗沒有回應）；那一張抓完之後看到旗標就丟掉，不登記。"""

    def __init__(self, source: FrameSource, files: ScreenFiles, now: Callable[[], float],
                 on_shot: Callable[[dict], dict | None], on_status: Callable[..., None] | None = None, *,
                 poll_sec: float = 1.0, fail_polls: int = 5, params: Params = Params(), log_path: Path | None = None,
                 holds: set[str] | frozenset = frozenset(), wait: Callable[[float], bool] | None = None):
        self.source, self.files, self.now, self.on_shot = source, files, now, on_shot
        self.on_status = on_status or (lambda **kw: None)
        self.poll_sec, self.fail_polls = poll_sec, fail_polls
        self.det = ChangeDetector(params)   # 只有 screen 這條執行緒碰它
        self.stop_ev = threading.Event()
        self.wait = wait or self.stop_ev.wait
        self.log_path = log_path
        self._reg = threading.Lock()
        self.thread: threading.Thread | None = None
        self.holds: set[str] = set(holds)   # 停住的原因（暫停、沒有面板）：有任何一個就不抓
        self.stopped = False
        self.state, self.error, self.note = "off", "", ""
        self.shots, self.last_t, self.skipped = 0, None, 0
        self._fails = 0                     # 連續幾次抓不到畫面（抓到就歸零）
        self._covered = 0
        self._self_stopped = False          # 是不是自己停的（視窗關掉了）
        self._unsaved = 0                   # 換頁了卻存不了的次數（存檔或登記失敗）：存成、或畫面回到存過的那一張才歸零
        self._off = True                    # 最後一筆是不是「畫面中斷」（開始時算是）
        self._off_err = ""                  # 存不進去的中斷記號（原因）：之後補記
        self._forget = False                # 中斷之後：下一次看畫面前先叫偵測器忘掉「螢幕上還是上一張」
        self._known = 0                     # 偵測器裡的頁面編號
        self._log = None

    @property
    def paused(self) -> bool:
        return bool(self.holds)

    # ---- 給 ScreenControl 用 ----
    def start(self) -> None:
        """打開來源（打不開就丟例外，什麼都沒開始），再起執行緒。"""
        self.source.open()
        if self.log_path is not None:   # 只有數字的偵測紀錄（給之後調門檻用），沒有影像、沒有標題
            self._log = open(self.log_path, "a", encoding="utf-8")
        with self._reg:
            self.state = "paused" if self.holds else "on"
        self._push()
        self.thread = threading.Thread(target=self._loop, name="screen", daemon=True)
        self.thread.start()

    def hold(self, reason: str) -> None:
        """停住（暫停、沒有面板）。這個方法回來之後不會再有畫面被登記，也已經留下一筆中斷記號。"""
        with self._reg:
            if self.stopped or reason in self.holds:
                return
            self.holds.add(reason)
            self._mark_off(reason)
            self.state = "paused"
            self.note, self._covered = "", 0   # 停住時這個提醒已經不準了
        self._push()

    def release(self, reason: str) -> None:
        with self._reg:
            if self.stopped or reason not in self.holds:
                return
            self.holds.discard(reason)
            if not self.holds:
                self._fails = self._unsaved = 0
                self.state, self.error = "on", ""
        self._push()

    def stop(self, reason: str = "end") -> None:
        """結束會議（end）、使用者按了停止擷取（stop）、換視窗（switch）。回來之後保證不會再登記畫面，
        而且留下一筆中斷記號（之前已經有記號就不重複）。"""
        with self._reg:
            first = not self.stopped
            if first:
                self.stopped = True
                self._mark_off(reason)
                self.state, self.note, self._covered = "stopped", "", 0
                if reason in ("end", "stop", "switch"):   # 使用者自己停的：之前的錯誤不必再顯示
                    self.error = ""
        self.stop_ev.set()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=2)     # 抓圖卡住也不多等；之後才回來的那一張因為 stopped 會被丟掉
        if first:
            self._close()
        self._push()

    def _close(self) -> None:
        try:
            self.source.close()
        except Exception:
            log.exception("關閉畫面擷取失敗")
        log_, self._log = self._log, None
        if log_:
            log_.close()

    def status(self) -> dict:
        return {"screen": self.source.describe, "screen_state": self.state, "screen_error": self.error,
                "screen_note": self.note, "screen_shots": self.shots, "screen_files": self.files.count,
                "screen_last_t": self.last_t, "screen_skipped": self.skipped,
                "screen_hold": HOLDS.get(next(iter(sorted(self.holds)), ""), "") if self.holds else ""}

    # ---- 執行緒 ----
    def _push(self) -> None:
        try:
            self.on_status(**self.status())
        except Exception:
            log.exception("回報畫面擷取的狀態失敗")

    def _mark_off(self, why: str, forget: bool = True) -> bool:
        """記一筆「畫面中斷」：之前的截圖不再送出。持有 self._reg。存不進去回傳 False。"""
        if forget:
            self._forget = True
        if self._off:
            return True
        try:
            self.on_shot({"kind": "off", "t": round(self.now(), 3), "reason": why})
        except Exception as e:   # 資料庫寫不進去：下一次失敗、或下一張登記之前再記一次
            if not self._off_err:
                log.warning("畫面中斷的記號存不進去：%s: %s", type(e).__name__, e)
            self._off_err = why
            return False
        self._off, self._off_err = True, ""
        return True

    def _note(self, line: dict) -> None:
        if self._log:
            try:
                self._log.write(json.dumps(line) + "\n")
            except ValueError:   # 檔案剛好被關掉
                pass

    def _loop(self) -> None:
        while not self.wait(self.poll_sec):
            if self.paused or self.stopped:
                continue
            try:
                changed = self._poll()
            except TooMany as e:
                with self._reg:
                    self.error = f"{e}，停止擷取"
                self.stop("cap")
                return
            except Exception as e:   # 畫面擷取出錯不能影響收音和分析；和抓不到一樣算次數，狀態列看得到
                if self._fails == 0:
                    log.exception("畫面擷取失敗")
                changed = self._failed(round(self.now(), 3), f"failed: {type(e).__name__}")
            if self.stopped:   # 自己停的（視窗關了）已經在 _failed 裡面設好狀態；被別人停的由 stop() 回報
                if changed and self._self_stopped:
                    self._push()
                return
            if changed:
                self._push()

    def _poll(self) -> bool:
        """看一次畫面。狀態有變就回傳 True。只在 screen 這條執行緒（或測試）呼叫。"""
        if self._forget:
            self._forget = False
            self.det.forget_current()       # 中斷之後畫面回來：就算和中斷前一樣也要重新登記一筆（用現在這一張）
        try:
            frame, st = self.source.grab()  # 不拿鎖：可能要幾十毫秒，視窗沒回應時更久
        except Exception as e:
            frame, st = None, f"failed: {type(e).__name__}"
        t = round(self.now(), 3)
        if frame is None:
            return self._failed(t, st)
        note = self._cover_note()
        s = self.det.feed(t, to_grid(frame))
        self._note({"t": t, "st": "ok", **{k: round(float(v), 4) for k, v in self.det.dbg.items()},
                    "band": list(self.det.band), "shot": s.reason if s else ""})
        row, fresh = None, False
        if s is not None:                   # 要存：一律用現在這一張（回到舊的一頁時，內容一樣就沿用同一個檔）
            try:
                enc = encode_frame(frame)
                saved, fresh = self.files.save(enc["data"], enc["media_type"])
            except TooMany:
                raise
            except Exception as e:          # 存不了：這一張沒有登記，下一秒偵測器會再提一次
                return self._unsaved_shot(t, "截圖存檔失敗", e)
            row = {"width": enc["width"], "height": enc["height"], **saved}
        err = None
        with self._reg:
            if self.paused or self.stopped:  # 抓到一半被停住或停止：這一張不登記
                if fresh:
                    self.files.discard(row)
                return False
            self._fails = 0                 # 抓得到畫面：連續抓不到的次數歸零
            if s is not None:
                try:                        # 檔案已經寫好，再登記（存資料庫、推送）
                    if self._off_err and not self._mark_off(self._off_err, forget=False):
                        raise OSError("畫面中斷的記號存不進去")   # 欠一筆中斷記號：先補記成功，才登記這一張
                    self.on_shot({"kind": "shot", "t": t, "reason": s.reason, **row})
                except Exception as e:      # 資料庫寫不進去：和存不了檔一樣，下一秒再試
                    err = e
                    if fresh:
                        self.files.discard(row)
                else:
                    self._off = False
                    self.shots, self.last_t = self.shots + 1, t
            if err is None:
                if s is not None or self.det.dbg.get("level") == 0:
                    self._unsaved = 0       # 存成了，或畫面回到已經存過的那一張：沒有還沒存的頁面
                keep = bool(self._unsaved) and self.error == REASONS["save"]   # 換頁了還沒存成：錯誤繼續顯示
                changed = note != self.note
                if not keep and (self.state == "error" or self.error):
                    self.state, self.error, changed = "on", "", True
                self.note = note
        if err is not None:
            return self._unsaved_shot(t, "截圖登記失敗", err)
        if s is None:
            return changed
        if s.kind == "new":
            self._known += 1
            self.det.commit(s, self._known)
        else:
            self.det.commit(s)
        return True

    def _cover_note(self) -> str:
        if getattr(self.source, "covered", False):
            self._covered += 1
        else:
            self._covered = 0
        return COVERED_NOTE if self._covered >= COVERED_POLLS else ""

    def _unsaved_shot(self, t: float, what: str, e: Exception) -> bool:
        if self._unsaved == 0:
            log.warning("%s：%s: %s", what, type(e).__name__, e)
        self._unsaved += 1
        return self._failed(t, f"save: {type(e).__name__}")

    def _failed(self, t: float, st: str) -> bool:
        key = st.split(":")[0]
        why = REASONS.get(key, REASONS["failed"])
        self._note({"t": t, "st": key})
        with self._reg:
            if self.paused or self.stopped:
                return False
            self.skipped += 1
            cleared = bool(self.note)
            self._covered, self.note = 0, ""
            if key != "save":                # 存不了檔另外算（_unsaved）：抓得到畫面不代表存得成
                self._fails += 1
            n = self._unsaved if key == "save" else self._fails
            if key == "gone":                # 視窗沒了：不會自己去找別的視窗，停在這裡
                self.stopped = self._self_stopped = True
                self._mark_off("gone")
                self.state, self.error = "stopped", why
                self.stop_ev.set()
            elif n >= self.fail_polls:
                if self.state == "error" and self.error == why:
                    if self._off_err and not self._off:   # 上一次中斷記號沒存成：再記一次
                        self._mark_off(self._off_err, forget=False)
                    return cleared
                self._mark_off("lost")
                self.state, self.error = "error", why
            else:
                return cleared
        if self.stopped:
            self._close()
        return True


class ScreenControl:
    """一場即時會議的畫面擷取：同一時間最多一個視窗。會議中隨時可以開始、停止、換視窗；
    停住的原因（暫停、沒有面板）記在這裡，換了視窗也照樣停住。"""

    def __init__(self, folder: Path, store, on_shot: Callable[[dict], dict | None], on_status: Callable[..., None],
                 now: Callable[[], float], **watcher_kw):
        self.folder = Path(folder)
        self.files = ScreenFiles(self.folder, store.screenshot)
        self.on_shot, self.on_status, self.now = on_shot, on_status, now
        self.watcher_kw = watcher_kw
        self.watcher: ScreenWatcher | None = None
        self.holds: set[str] = set()
        self.ended = False
        self.lock = threading.Lock()

    def start(self, source: FrameSource) -> None:
        """開始擷取 source（已經換過的話先停掉舊的）。來源打不開就丟例外，之前的擷取也已經停了。"""
        with self.lock:
            if self.ended:
                raise RuntimeError("會議已經結束")
            old, self.watcher = self.watcher, None
            if old is not None:
                old.stop("switch")
            w = ScreenWatcher(source, self.files, self.now, self.on_shot, self.on_status, holds=set(self.holds),
                              log_path=self.folder / "screen_detect.jsonl", **self.watcher_kw)
            try:
                w.start()
            except Exception as e:
                self.on_status(screen=source.describe, screen_state="stopped", screen_note="",
                               screen_error=f"畫面擷取開不起來：{type(e).__name__}: {e}")
                raise
            self.watcher = w

    def stop(self, reason: str = "stop") -> None:
        with self.lock:
            if reason == "end":
                self.ended = True
            w, self.watcher = self.watcher, None
        if w is not None:
            w.stop(reason)

    def hold(self, reason: str) -> None:
        with self.lock:
            self.holds.add(reason)
            w = self.watcher
        if w is not None:
            w.hold(reason)

    def release(self, reason: str) -> None:
        with self.lock:
            self.holds.discard(reason)
            w = self.watcher
        if w is not None:
            w.release(reason)

    @property
    def running(self) -> bool:
        w = self.watcher
        return w is not None and not w.stopped
