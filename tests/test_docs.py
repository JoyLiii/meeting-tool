"""專案根目錄的文件和啟動用的批次檔：程式的訊息會叫人去看的地方，真的要在。只讀檔，不執行任何東西。"""
import re
from pathlib import Path

from meeting_tool import whisper_asr
from meeting_tool.desk import vad

ROOT = Path(__file__).resolve().parent.parent
DOCS = ("README.md", "ARCHITECTURE.md", "SECURITY.md")


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def headings(text: str) -> list[str]:
    return [line.lstrip("#").strip() for line in text.splitlines() if line.startswith("#")]


def test_the_root_documents_are_there():
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md", "README.md", "ARCHITECTURE.md", "SECURITY.md", ".gitattributes",
                 ".gitignore"):
        assert (ROOT / name).is_file(), name
    notices = read("THIRD_PARTY_NOTICES.md")
    assert "silero_vad_v6.onnx" in notices and vad.MODEL_SHA256 in notices   # 附的模型檔和它的授權聲明寫在一起
    assert read("LICENSE").startswith("MIT License\n")


def test_the_readme_has_the_sections_that_messages_point_to():
    readme = read("README.md")
    heads = headings(readme)
    for title in ("取得語音辨識模型", "需要什麼", "公司小程式版"):
        assert any(title in h for h in heads), title
    assert "desk-start.cmd --setup" in readme
    for message in (whisper_asr.MODEL_HELP, whisper_asr.NEEDS_GPU):        # 訊息裡寫的 README「…」是真的有的標題
        named = re.findall(r"README「([^」]+)」", message)
        assert named, message
        for title in named:
            assert any(title in h for h in heads), title


def test_the_home_start_script():
    raw = (ROOT / "start.cmd").read_bytes()
    text = raw.decode("ascii")                                             # 只放英文：中文在某些電腦的主控台會變成亂碼
    lines = raw.split(b"\n")
    assert lines[-1] == b"" and all(line.endswith(b"\r") for line in lines[:-1])   # 每一行都是 CRLF
    assert "-m meeting_tool.server %*" in text and "meeting_tool.desk" not in text
    assert "MEETING_TOOL_MODEL" in text and "models\\breeze-asr-25-ct2" in text


def test_the_documents_never_tell_people_to_run_bare_python():
    """套件只裝在資料夾的 .venv 裡：文件裡的指令都寫 start.cmd、desk-start.cmd 或 .venv\\Scripts\\python.exe。"""
    for name in DOCS:
        assert "python -m meeting_tool" not in read(name), name
