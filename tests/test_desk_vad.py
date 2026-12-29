"""公司小程式版的語音偵測（meeting_tool/desk/vad.py）：自己帶的 Silero 模型檔，直接用 onnxruntime 載入。

tests/conftest.py 把 vad.session 擋起來了（一般的測試不該載入真的模型）；這個檔是唯一真的要用的地方，
用 real_session 把原本的換回來。模型只有 1.2 MB、只用 CPU，載入不到一秒；不會載入 faster-whisper 的辨識模型。
"""
import hashlib
import importlib.util
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from meeting_tool.desk import vad
from meeting_tool.segmenter import SR, WIN, Segmenter, StreamVAD

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def real_session(monkeypatch):
    real = vad.session.__wrapped__          # 圍欄把原本的函式留在這裡
    monkeypatch.setattr(vad, "session", real)
    return real


def signal(seed: int = 0) -> np.ndarray:
    """1 秒很小的雜訊，再 1 秒很大聲的 300 Hz 加雜訊，再 1 秒很小的雜訊。"""
    rng = np.random.default_rng(seed)
    quiet = rng.normal(0.0, 0.001, SR)
    t = np.arange(SR) / SR
    loud = 0.6 * np.sin(2 * np.pi * 300.0 * t) * (1 + 0.5 * np.sin(2 * np.pi * 4.0 * t)) + rng.normal(0.0, 0.05, SR)
    return np.concatenate([quiet, loud, rng.normal(0.0, 0.001, SR)]).astype(np.float32)


def test_asset_is_the_copied_file():
    assert vad.ASSET == ROOT / "meeting_tool" / "desk" / "assets" / "silero_vad_v6.onnx"
    raw = vad.ASSET.read_bytes()
    assert len(raw) == 1_245_151
    assert hashlib.sha256(raw).hexdigest() == vad.MODEL_SHA256
    assert vad.model_path() == vad.ASSET


def test_asset_equals_the_one_inside_faster_whisper_when_installed():
    spec = importlib.util.find_spec("faster_whisper")     # 只找位置，不匯入
    if spec is None or not spec.origin:
        pytest.skip("這台沒有裝 faster-whisper")
    theirs = Path(spec.origin).parent / "assets" / "silero_vad_v6.onnx"
    if not theirs.is_file():
        pytest.skip("faster-whisper 換了內附的模型檔")
    assert hashlib.sha256(theirs.read_bytes()).hexdigest() == vad.MODEL_SHA256


def test_missing_or_altered_asset_is_refused(tmp_path, monkeypatch, real_session):
    real_session.cache_clear()
    monkeypatch.setattr(vad, "ASSET", tmp_path / "nowhere" / "silero_vad_v6.onnx")
    with pytest.raises(RuntimeError) as e:
        vad.model_path()
    assert str(e.value) == vad.VAD_MISSING == "找不到語音偵測用的檔案（silero_vad_v6.onnx），程式不完整，請重新取得程式"
    assert e.value.__cause__ is None

    bad = tmp_path / "silero_vad_v6.onnx"
    raw = bytearray((ROOT / "meeting_tool" / "desk" / "assets" / "silero_vad_v6.onnx").read_bytes())
    raw[1000] ^= 0xFF
    bad.write_bytes(bytes(raw))
    monkeypatch.setattr(vad, "ASSET", bad)
    with pytest.raises(RuntimeError, match="找不到語音偵測用的檔案"):
        vad.model_path()
    with pytest.raises(RuntimeError, match="找不到語音偵測用的檔案"):
        vad.session()                       # 壞掉的檔不會被載入
    with pytest.raises(RuntimeError, match="找不到語音偵測用的檔案"):
        vad.segmenter_factory()
    real_session.cache_clear()              # 失敗不會被記住，但還是清乾淨


def test_session_loads_on_cpu_with_the_same_settings(real_session):
    s = vad.session()
    assert s.get_providers() == ["CPUExecutionProvider"]
    assert [i.name for i in s.get_inputs()] == ["input", "h", "c"]
    opts = s.get_session_options()
    assert (opts.inter_op_num_threads, opts.intra_op_num_threads) == (1, 1)
    assert opts.enable_cpu_mem_arena is False and opts.log_severity_level == 4
    assert vad.session() is s               # 整個程式共用一份


def test_stream_vad_with_the_desk_session(real_session):
    v = StreamVAD(session=vad.session())
    assert v.session is vad.session()
    audio = signal()
    probs = np.concatenate([v(audio[i:i + 1600]) for i in range(0, len(audio), 1600)])
    assert probs.dtype == np.float32 and len(probs) == len(audio) // WIN
    assert np.all((probs >= 0.0) & (probs <= 1.0))
    per_sec = SR // WIN
    quiet, loud = probs[:per_sec - 2], probs[per_sec + 2:2 * per_sec - 2]
    assert quiet.max() < 0.2                # 安靜的那一秒：不是說話
    assert loud.max() > quiet.max()         # 大聲的那一秒：數字有反應
    assert not np.allclose(loud, loud[0])


def test_stream_result_does_not_depend_on_block_size(real_session):
    audio = signal(1)
    whole = StreamVAD(session=vad.session())(audio)
    v = StreamVAD(session=vad.session())
    parts = np.concatenate([v(audio[i:i + 700]) for i in range(0, len(audio), 700)])
    assert len(parts) == len(whole)
    np.testing.assert_allclose(parts, whole, atol=1e-5)


def test_same_numbers_as_the_home_path():
    """家用的 StreamVAD()（向 faster-whisper 借模型）和小程式版的（自己帶的檔）對同一段聲音算出一樣的機率，
    切出來的句子也一樣。另開一個程式跑：這邊的測試程式不必匯入 faster-whisper。
    載入的只有 faster-whisper 內附的語音偵測模型（1.2 MB），不是辨識模型。"""
    if importlib.util.find_spec("faster_whisper") is None:
        pytest.skip("這台沒有裝 faster-whisper（公司的會議電腦就是這樣）")
    code = ("import numpy as np\n"
            "from meeting_tool.desk import vad\n"
            "from meeting_tool.segmenter import SR, Segmenter, StreamVAD\n"
            "rng = np.random.default_rng(7)\n"
            "t = np.arange(4 * SR) / SR\n"
            "env = (np.sin(2 * np.pi * 0.4 * t) > 0) * (0.5 + 0.5 * np.sin(2 * np.pi * 5.0 * t))\n"
            "audio = (0.5 * env * np.sin(2 * np.pi * 220.0 * t) + rng.normal(0.0, 0.01, len(t))).astype(np.float32)\n"
            "home, desk = StreamVAD(), StreamVAD(session=vad.session())\n"
            "assert home.session is not desk.session\n"
            "same = True\n"
            "for i in range(0, len(audio), 1600):\n"
            "    a, b = home(audio[i:i + 1600]), desk(audio[i:i + 1600])\n"
            "    same = same and len(a) > 0 and np.array_equal(a, b)\n"
            "same = same and np.array_equal(home.h, desk.h) and np.array_equal(home.c, desk.c)\n"
            "cut = lambda seg: [(u.start, u.end, u.reason) for u in seg.feed(audio) + seg.flush()]\n"
            "print(same, cut(Segmenter()) == cut(vad.segmenter_factory()))\n")
    out = subprocess.run([sys.executable, "-X", "utf8", "-c", code], capture_output=True, text=True, encoding="utf-8",
                         timeout=180, cwd=str(ROOT))
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "True True"


def test_segmenter_factory_gives_independent_segmenters(real_session):
    a, b = vad.segmenter_factory(), vad.segmenter_factory()
    assert isinstance(a, Segmenter) and isinstance(a.vad, StreamVAD)
    assert a is not b and a.vad is not b.vad
    assert a.vad.session is b.vad.session is vad.session()
    assert a.feed(signal()) is not None and a.now == 3 * SR // WIN * WIN
    assert b.now == 0                        # 兩路各算各的
    a.flush()


def test_factory_uses_whatever_session_the_module_has_now(monkeypatch):
    """segmenter_factory 是在呼叫當下才去拿 session（圍欄、測試換掉的都會生效）。"""
    class Fake:
        def run(self, _, feed):
            n = len(feed["input"])
            return np.full((n, 1), 0.25, np.float32), feed["h"], feed["c"]
    fake = Fake()
    monkeypatch.setattr(vad, "session", lambda: fake)
    seg = vad.segmenter_factory()
    assert seg.vad.session is fake
    seg.feed(np.zeros(SR, np.float32))
    assert np.allclose(seg.probs, 0.25) and len(seg.probs) > 0


def test_default_is_fenced_in_tests(no_real_side_effects):
    with pytest.raises(AssertionError):
        vad.segmenter_factory()
    assert no_real_side_effects == ["載入真的語音偵測模型"]
    no_real_side_effects.clear()


def test_desk_path_never_imports_faster_whisper():
    code = ("import sys\n"
            "import numpy as np\n"
            "import meeting_tool.desk.vad as vad\n"
            "assert 'onnxruntime' not in sys.modules, '匯入時就載入了 onnxruntime'\n"
            "seg = vad.segmenter_factory()\n"
            "out = seg.feed(np.zeros(16000, np.float32)) + seg.flush()\n"
            "assert out == [] and seg.now == 15872, (out, seg.now)\n"
            "bad = sorted(m for m in sys.modules if m.split('.')[0] in\n"
            "             ('faster_whisper', 'ctranslate2', 'tokenizers', 'huggingface_hub', 'torch', 'anthropic', 'httpx'))\n"
            "print(bad, 'onnxruntime' in sys.modules)\n")
    out = subprocess.run([sys.executable, "-X", "utf8", "-c", code], capture_output=True, text=True, encoding="utf-8",
                         timeout=120, cwd=str(ROOT))
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[] True"


def test_home_stream_vad_signature_still_has_no_required_argument():
    import inspect
    p = inspect.signature(StreamVAD.__init__).parameters
    assert list(p) == ["self", "session"] and p["session"].default is None
