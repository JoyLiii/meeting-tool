"""本機語音辨識：Breeze-ASR-25（faster-whisper），在一條專用執行緒上一句一句辨識。

辨識設定固定：int8_float16、beam 5、不用前一句當提示、不另做 VAD（切句已經做過）。
模型只從本機資料夾載入（預設是程式資料夾裡的 models/breeze-asr-25-ct2，環境變數 MEETING_TOOL_MODEL 可以改），
並關掉 Hugging Face 的連網下載。
"""
from __future__ import annotations

import collections
import logging
import os
import re
import site
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
MODEL_ENV = "MEETING_TOOL_MODEL"
DEFAULT_MODEL_DIR = ROOT / "models" / "breeze-asr-25-ct2"
MODEL_FILES = ("model.bin", "config.json", "tokenizer.json")
MODEL_HELP = ("請照 README「取得語音辨識模型」把轉好的 Breeze-ASR-25 放進這個資料夾，"
              "或用環境變數 MEETING_TOOL_MODEL 指到模型所在的資料夾。")
NEEDS_GPU = "載入語音辨識模型失敗（{why}）。家用版的本機辨識需要 NVIDIA 顯示卡和新版的驅動程式，見 README「需要什麼」。"
SR = 16000

log = logging.getLogger("meeting_tool.asr")


class ModelMissing(FileNotFoundError):
    """找不到本機的辨識模型；str(e) 是給人看的一句話。"""
    plain = True


class ModelLoadError(RuntimeError):
    """模型資料夾在，但載入失敗（多半是沒有可用的 NVIDIA 顯示卡，或驅動程式太舊）；str(e) 是給人看的一句話。"""
    plain = True


def default_model_dir() -> Path:
    """辨識模型的資料夾：環境變數 MEETING_TOOL_MODEL 有設就用它，不然是程式資料夾裡的 models/breeze-asr-25-ct2。
    每次用到才看，不在匯入時決定。"""
    v = os.environ.get(MODEL_ENV, "").strip()
    return Path(v).expanduser() if v else DEFAULT_MODEL_DIR


def require_model(folder: Path, files: tuple[str, ...] = MODEL_FILES) -> Path:
    """資料夾和必要的檔都在才回傳；少了就丟 ModelMissing。
    （路徑不存在時 faster-whisper 會把它當成模型名稱，錯誤訊息看不懂。）"""
    folder = Path(folder)
    if not folder.is_dir():
        raise ModelMissing(f"找不到語音辨識模型的資料夾：{folder}。{MODEL_HELP}")
    for name in files:
        if not (folder / name).is_file():
            raise ModelMissing(f"語音辨識模型的資料夾裡找不到 {name}：{folder}。{MODEL_HELP}")
    return folder

# 這類模型在安靜、音樂、鍵盤聲裡常憑空產生的句子。只有整句幾乎就是這些字時才濾掉。
BLACKLIST = (
    "謝謝觀看", "感謝觀看", "謝謝收看", "感謝收看", "多謝觀看", "謝謝大家觀看", "請不吝點贊", "點贊訂閱", "訂閱轉發",
    "訂閱我的頻道", "歡迎訂閱", "字幕由", "字幕提供", "中文字幕", "優優獨播劇場", "明鏡與點點", "amara.org",
    "thank you for watching", "thanks for watching", "please subscribe", "subscribe to my channel",
)
CJK = re.compile(r"[㐀-鿿]")


def add_cuda_dlls() -> None:
    """Windows 上 pip 安裝的 NVIDIA 函式庫不在 DLL 搜尋路徑裡，要手動加入。"""
    for sp in site.getsitepackages():
        for sub in ("nvidia/cublas/bin", "nvidia/cudnn/bin", "nvidia/cuda_nvrtc/bin"):
            d = Path(sp) / sub
            if d.is_dir():
                os.add_dll_directory(str(d))
                os.environ["PATH"] = str(d) + os.pathsep + os.environ["PATH"]


def _norm(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text.lower())


def check(text: str, info: dict, dur: float, language: str) -> str | None:
    """回傳濾掉的原因；None 表示保留。門檻刻意放寬，寧可留下來讓人看到，被濾掉的都記在日誌。"""
    if info.get("reject"):        # 遠端辨識自己判定要濾掉（meeting_tool/desk/stt.py）；本機辨識的 info 沒有這個欄位
        return str(info["reject"])
    n = _norm(text)
    if not n:
        return "empty"
    for b in BLACKLIST:
        nb = _norm(b)
        if nb in n and len(n) <= len(nb) + 6:
            return "blacklist"
    if info["compression_ratio"] > 2.4:
        return "repetitive"
    if info["no_speech_prob"] > 0.6 and info["avg_logprob"] < -0.7:
        return "no_speech"
    if dur < 1.0 and info["avg_logprob"] < -1.0:
        return "short_low_conf"
    if language == "en" and dur < 1.5 and CJK.search(text):
        return "wrong_language"
    return None


class Recognizer:
    """一句聲音 → 文字與信心指標。"""

    name = "breeze-asr-25"
    sends_data = False

    def __init__(self, model_dir: Path | None = None, *, language: str = "zh", hotwords: str | None = None,
                 device: str = "cuda", compute_type: str = "int8_float16", device_index: int = 0):
        if model_dir is None:            # 家用的預設位置：先確認模型在
            model_dir = require_model(default_model_dir())
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        if device == "cuda":
            add_cuda_dlls()
        from faster_whisper import WhisperModel
        try:
            self.model = WhisperModel(str(model_dir), device=device, device_index=device_index, compute_type=compute_type,
                                      local_files_only=True)
        except (RuntimeError, OSError, ValueError) as e:
            if device != "cuda":         # 其他裝置的錯誤照原樣丟出去
                raise
            raise ModelLoadError(NEEDS_GPU.format(why=f"{type(e).__name__}: {e}")) from e
        self.language = language
        self.hotwords = hotwords
        self.lock = threading.Lock()   # 同一個模型同時只跑一句
        try:
            self.model.transcribe(np.zeros(SR, np.float32), language=language, beam_size=5, vad_filter=False)  # 暖機
        except (RuntimeError, OSError, ValueError) as e:
            if device != "cuda":         # 其他裝置的錯誤照原樣丟出去
                raise
            raise ModelLoadError(NEEDS_GPU.format(why=f"{type(e).__name__}: {e}")) from e

    def __call__(self, audio: np.ndarray) -> tuple[str, dict]:
        t0 = time.perf_counter()
        with self.lock:
            segs, _ = self.model.transcribe(audio, language=self.language, beam_size=5, vad_filter=False,
                                            condition_on_previous_text=False, hotwords=self.hotwords)
            segs = list(segs)
        text = "".join(s.text for s in segs).strip()
        n = max(1, len(segs))
        info = {
            "avg_logprob": round(sum(s.avg_logprob for s in segs) / n, 3) if segs else 0.0,
            "no_speech_prob": round(max((s.no_speech_prob for s in segs), default=0.0), 3),
            "compression_ratio": round(max((s.compression_ratio for s in segs), default=0.0), 2),
            "proc_ms": int((time.perf_counter() - t0) * 1000),
        }
        return text, info


def load_hotwords(path: Path | None) -> str | None:
    if path is None:
        return None
    terms = [t.strip() for t in Path(path).read_text(encoding="utf-8").splitlines()]
    return " ".join(t for t in terms if t and not t.startswith("#")) or None


# ---- 會前列的專有名詞：交給辨識當 hotwords ----
# 列出的詞辨識時會優先寫成這些寫法；沒列的詞不受影響。
# faster-whisper 的 hotwords 達到 224 token 時會不出聲地截斷（transcribe.py get_prompt），這裡留一點餘裕、超過就請使用者刪。
HOTWORD_MAX = 220
MAX_TERMS = 60
MAX_TERM_CHARS = 40
_tokenizer = None


def clean_terms(lines) -> list[str]:
    """一行一個詞：去掉前後空白；空行和 # 開頭的行略過；不分大小寫去重。太多、太長丟 ValueError（訊息給使用者看）。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in lines:
        t = " ".join(str(raw).split())
        if not t or t.startswith("#"):
            continue
        if len(t) > MAX_TERM_CHARS:
            raise ValueError(f"「{t[:20]}…」太長了：一個詞最多 {MAX_TERM_CHARS} 個字")
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    if len(out) > MAX_TERMS:
        raise ValueError(f"專有名詞太多（{len(out)} 個），最多 {MAX_TERMS} 個")
    return out


def make_hotwords(terms: list[str]) -> str | None:
    return " ".join(terms) or None


def hotword_tokens(text: str, model_dir: Path | None = None) -> int:
    """和 faster-whisper 相同的算法：模型資料夾的 tokenizer.json，編碼「空白＋文字」，不加特殊 token。"""
    global _tokenizer
    if _tokenizer is None:
        folder = Path(model_dir) if model_dir is not None else default_model_dir()
        require_model(folder, ("tokenizer.json",))
        from tokenizers import Tokenizer   # faster-whisper 的相依套件
        _tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
    return len(_tokenizer.encode(" " + text.strip(), add_special_tokens=False).ids)


@dataclass
class Job:
    source: str
    audio: np.ndarray
    t_start: float
    t_end: float
    cut_reason: str
    k_start: int
    k_end: int
    meta: dict = field(default_factory=dict)


class ASRWorker:
    """辨識執行緒：一個先進先出的佇列，兩路共用。佇列不設上限、也不自動丟，
    落後太多時由使用者按「跳到現在」。"""

    def __init__(self, recognize: Callable[[np.ndarray], tuple[str, dict]],
                 on_result: Callable[[Job, str, dict], None], on_failed: Callable[[Job], None] | None = None):
        self.recognize = recognize
        self.on_result = on_result
        self.on_failed = on_failed   # 這句沒辨識成（在它離開待辨識清單之前呼叫）：那段錄音不能標成已辨識
        self.q: collections.deque[Job] = collections.deque()
        self.cv = threading.Condition()
        self.current: Job | None = None
        self.stopping = False
        self.error = ""
        self.done_jobs = 0
        self.thread = threading.Thread(target=self._run, name="asr", daemon=True)
        self.thread.start()

    def submit(self, job: Job) -> None:
        with self.cv:
            self.q.append(job)
            self.cv.notify_all()

    def pending(self) -> list[Job]:
        with self.cv:
            return ([self.current] if self.current else []) + list(self.q)

    def lag(self, now: float) -> float:
        """最早一句還沒辨識完的聲音，結束到現在幾秒。沒有待辨識的句子時是 0。"""
        p = self.pending()
        return max(0.0, now - min(j.t_end for j in p)) if p else 0.0

    def skip(self, before: Callable[[list[Job]], None] | None = None) -> list[Job]:
        """丟掉佇列裡還沒開始的句子（正在辨識的那句照常完成）。只由使用者觸發。
        before 在這些句子離開清單之前呼叫：記下哪些沒辨識，收音執行緒才不會在中間把那段錄音標成已辨識。"""
        with self.cv:
            jobs = list(self.q)
            if before is not None:
                before(jobs)
            self.q.clear()
            self.cv.notify_all()
            return jobs

    def drain(self, timeout: float) -> bool:
        end = time.monotonic() + timeout
        with self.cv:
            while self.q or self.current:
                remain = end - time.monotonic()
                if remain <= 0:
                    return False
                self.cv.wait(remain)
            return True

    def stop(self) -> None:
        with self.cv:
            self.stopping = True
            self.cv.notify_all()
        self.thread.join(timeout=30)

    def _run(self) -> None:
        while True:
            with self.cv:
                while not self.q and not self.stopping:
                    self.cv.wait()
                if not self.q and self.stopping:
                    return
                job = self.current = self.q.popleft()
            try:
                text, info = self.recognize(job.audio)
                self.on_result(job, text, info)
                if self.error and getattr(self.recognize, "clears_error", False):   # 遠端辨識：恢復了就把錯誤收掉
                    self.error = ""
            except Exception as e:  # 一句失敗不能讓整條執行緒死掉
                if getattr(e, "plain", False):    # 遠端辨識的錯誤本身就是給人看的句子：不加類別名稱，記錄也只記一行
                    self.error = str(e)
                    log.warning("辨識失敗：%s %.1f–%.1f：%s", job.source, job.t_start, job.t_end, e)
                else:
                    self.error = f"{type(e).__name__}: {e}"
                    log.exception("辨識失敗：%s %.1f–%.1f", job.source, job.t_start, job.t_end)
                try:
                    if self.on_failed is not None:
                        self.on_failed(job)
                except Exception:
                    log.exception("記下辨識失敗的句子時出錯")
            finally:
                with self.cv:
                    self.current = None
                    self.done_jobs += 1
                    self.cv.notify_all()
