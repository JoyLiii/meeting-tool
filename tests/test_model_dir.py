"""本機辨識模型放在哪裡（預設的資料夾、環境變數 MEETING_TOOL_MODEL），以及找不到模型、顯示卡不能用時的說明。

全部用暫存資料夾和假的 faster_whisper，不載入任何模型。
"""
import sys
from pathlib import Path

import pytest

from meeting_tool import server, whisper_asr

FILES = ("model.bin", "config.json", "tokenizer.json")


def model_folder(tmp_path, *, without: str = "") -> Path:
    """一個看起來像模型資料夾的暫存資料夾（檔案內容是假的）。"""
    folder = tmp_path / "model"
    folder.mkdir()
    for name in FILES:
        if name != without:
            (folder / name).write_text("x", encoding="utf-8")
    return folder


@pytest.fixture
def fake_fw(monkeypatch):
    """假的 faster_whisper：記下 WhisperModel 被怎麼建立；fail 有設的話建立時就丟那個例外。"""
    state = {"made": [], "fail": None}

    class WhisperModel:
        def __init__(self, path, **kw):
            state["made"].append((path, kw))
            if state["fail"] is not None:
                raise state["fail"]

        def transcribe(self, audio, **kw):
            return iter(()), None

    class FakeFW:
        pass
    FakeFW.WhisperModel = WhisperModel
    monkeypatch.setitem(sys.modules, "faster_whisper", FakeFW)
    monkeypatch.setattr(whisper_asr, "add_cuda_dlls", lambda: None)
    return state


def test_default_folder_and_the_environment_variable(tmp_path, monkeypatch):
    monkeypatch.delenv("MEETING_TOOL_MODEL", raising=False)
    assert whisper_asr.default_model_dir() == whisper_asr.ROOT / "models" / "breeze-asr-25-ct2"
    monkeypatch.setenv("MEETING_TOOL_MODEL", "   ")                     # 空白等於沒設
    assert whisper_asr.default_model_dir() == whisper_asr.ROOT / "models" / "breeze-asr-25-ct2"
    monkeypatch.setenv("MEETING_TOOL_MODEL", str(tmp_path / "elsewhere"))   # 匯入之後才設也算數：每次用到才看
    assert whisper_asr.default_model_dir() == tmp_path / "elsewhere"


def test_a_missing_folder_is_reported_in_plain_words(tmp_path, monkeypatch, fake_fw):
    missing = tmp_path / "no-such-folder"
    monkeypatch.setenv("MEETING_TOOL_MODEL", str(missing))
    with pytest.raises(whisper_asr.ModelMissing) as e:
        whisper_asr.Recognizer()
    assert fake_fw["made"] == []                                        # 還沒有去載入
    text = str(e.value)
    assert str(missing) in text and "README" in text and "MEETING_TOOL_MODEL" in text
    assert isinstance(e.value, FileNotFoundError) and e.value.plain is True


@pytest.mark.parametrize("name", FILES)
def test_a_folder_without_one_of_the_files_names_that_file(tmp_path, monkeypatch, fake_fw, name):
    folder = model_folder(tmp_path, without=name)
    monkeypatch.setenv("MEETING_TOOL_MODEL", str(folder))
    with pytest.raises(whisper_asr.ModelMissing) as e:
        whisper_asr.Recognizer()
    assert name in str(e.value) and str(folder) in str(e.value)
    assert fake_fw["made"] == []


def test_a_complete_folder_is_handed_to_the_model(tmp_path, monkeypatch, fake_fw):
    folder = model_folder(tmp_path)
    monkeypatch.setenv("MEETING_TOOL_MODEL", str(folder))
    whisper_asr.Recognizer(device="cpu", compute_type="int8")
    path, kw = fake_fw["made"][0]
    assert path == str(folder) and kw["local_files_only"] is True and kw["device"] == "cpu"


def test_counting_hotword_tokens_without_a_tokenizer(tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("MEETING_TOOL_MODEL", str(empty))
    monkeypatch.setattr(whisper_asr, "_tokenizer", None)
    with pytest.raises(FileNotFoundError) as e:
        whisper_asr.hotword_tokens("x")
    assert isinstance(e.value, whisper_asr.ModelMissing) and "tokenizer.json" in str(e.value)


def test_an_explicit_folder_is_not_checked_first(tmp_path, fake_fw):
    """明確給了資料夾（未完成的公司網頁版會這樣做，它有自己的檢查）：原樣交給模型，不先檢查。"""
    whisper_asr.Recognizer(tmp_path / "not-there", device="cpu", compute_type="int8")
    assert fake_fw["made"][0][0] == str(tmp_path / "not-there")


def test_a_failure_on_the_graphics_card_is_explained(tmp_path, monkeypatch, fake_fw):
    monkeypatch.setenv("MEETING_TOOL_MODEL", str(model_folder(tmp_path)))
    fake_fw["fail"] = RuntimeError("CUDA failed")
    with pytest.raises(whisper_asr.ModelLoadError) as e:
        whisper_asr.Recognizer()                                        # 預設用顯示卡
    assert e.value.plain is True and "NVIDIA" in str(e.value) and "CUDA failed" in str(e.value)
    assert isinstance(e.value.__cause__, RuntimeError)


def test_a_failure_on_another_device_is_left_alone(tmp_path, monkeypatch, fake_fw):
    monkeypatch.setenv("MEETING_TOOL_MODEL", str(model_folder(tmp_path)))
    fake_fw["fail"] = RuntimeError("CUDA failed")
    with pytest.raises(RuntimeError) as e:
        whisper_asr.Recognizer(device="cpu")
    assert type(e.value) is RuntimeError and str(e.value) == "CUDA failed"


def test_the_terms_dialog_shows_the_plain_sentence():
    def no_model(text):
        raise whisper_asr.ModelMissing("句子")

    def broken(text):
        raise RuntimeError("x")
    got = server.check_terms(["A"], no_model)
    assert got["ok"] is False and got["error"] == "句子" and got["terms"] == ["A"]
    got = server.check_terms(["A"], broken)
    assert got["ok"] is False and got["error"] == "算不出專有名詞的長度（RuntimeError），請先清空專有名詞再開始"
