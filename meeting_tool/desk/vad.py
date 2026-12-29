"""公司小程式版的語音偵測（切句用）：直接用 onnxruntime 載入 Silero VAD，不經過 faster-whisper。

家用版的切句（segmenter.StreamVAD）是向 faster-whisper 借它內附的 Silero 模型；這一版要能在沒有顯示卡的電腦上跑，
也不裝 faster-whisper、ctranslate2，所以這裡自己帶一份同樣的模型檔（assets/silero_vad_v6.onnx，
從 faster-whisper 1.2.1 內附的那一份原樣複製（MIT 授權，見專案根目錄的 THIRD_PARTY_NOTICES.md）），用同樣的設定載入。
切句的規則和計算還是 segmenter.py 那一份，兩個版本切出來的句子不會不一樣。

這個模組匯入時不載入任何東西：onnxruntime 和模型都是第一次呼叫 session() 才載入（之後共用同一份）。
測試會把 session 整個換掉（tests/conftest.py 的圍欄），所以 segmenter_factory 一定要在呼叫當下才去拿 session。
"""
from __future__ import annotations

import functools
import hashlib
from pathlib import Path

VAD_MISSING = "找不到語音偵測用的檔案（silero_vad_v6.onnx），程式不完整，請重新取得程式"
ASSET = Path(__file__).resolve().parent / "assets" / "silero_vad_v6.onnx"
MODEL_SHA256 = "4cbf549b8326f60f80f2536d9eefeb450a9abe83365a098031c89719f1be17d2"   # 1,245,151 位元組


def model_path() -> Path:
    """模型檔的位置。檔案不在、讀不到，或內容和當初放進來的不一樣（下載到一半、被換掉），都丟 RuntimeError。"""
    path = ASSET
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        raise RuntimeError(VAD_MISSING) from None
    if digest != MODEL_SHA256:
        raise RuntimeError(VAD_MISSING)
    return path


@functools.lru_cache(maxsize=1)
def session():
    """onnxruntime 的 InferenceSession，整個程式共用一份（每一路聲音各有自己的 StreamVAD 狀態，模型是同一個）。
    設定和 faster_whisper.vad.SileroVADModel 完全一樣：只用 CPU、單執行緒。"""
    path = model_path()
    import onnxruntime

    opts = onnxruntime.SessionOptions()
    opts.inter_op_num_threads = 1
    opts.intra_op_num_threads = 1
    opts.enable_cpu_mem_arena = False
    opts.log_severity_level = 4
    return onnxruntime.InferenceSession(str(path), providers=["CPUExecutionProvider"], sess_options=opts)


def segmenter_factory():
    """每一路聲音一個切句器（create_app 的 live_kw["segmenter_factory"]）。"""
    from ..segmenter import Segmenter, StreamVAD
    return Segmenter(vad=StreamVAD(session=session()))
