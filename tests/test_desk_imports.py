"""公司小程式版和家用版各自載入了哪些套件。

兩件事都要在全新的 Python 程式裡看（另開一個程式執行）：跑測試的這個程式早就被別的測試載入過一堆東西。
1. 小程式版：載入 desk.app、做完啟動檢查、建好伺服器、把辨識／分析／摘要的物件都做出來之後，
   Claude 的套件和這台電腦辨識用的那一大包（faster-whisper、ctranslate2、GPU 的函式庫）一個都沒有被載入。
   公司的電腦只裝 desk 那一組（`uv sync --only-group desk --python 3.12`）的套件，這幾個根本不在；載入了就代表在那裡會直接壞掉。
2. 家用版：載入 server、建好家用的伺服器之後，小程式版連到模型服務的那幾個模組一個都沒有被載入
   （家用的程式不會多出任何連線的程式碼）。desk.config、desk.shared 可以有：家用的啟動檢查要問它們。

另開的程式不在測試的圍欄裡，所以自己把會碰到真東西的地方換掉：認證管理員換成假的、模型服務用不開連線的替身、
資料夾和設定都指到暫存資料夾、Claude 的金鑰狀態換成假的函式。不開連接埠、不開連線。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HEAVY = ("anthropic", "httpx2", "faster_whisper", "ctranslate2", "tokenizers", "huggingface_hub", "torch", "nvidia")
DESK_ONLY = ("gateway", "stt", "chat", "secret", "setup", "app", "vad", "probe")   # 家用版不可以載入的 desk 模組

DESK_SCRIPT = r"""
import json, sys
from pathlib import Path
tmp = Path(sys.argv[1])

import meeting_tool.desk.app as desk_app
after_import = sorted(sys.modules)

import helpers.desk as hd
from meeting_tool.desk import secret
vault = hd.FakeVault()
secret._backend = lambda: vault                      # 不碰真的 Windows 認證管理員

empty_items = {"items": [], "terms": [], "lookups": []}
empty_summary = {k: [] for k in ("topics", "decisions", "todos", "open_questions", "marks", "spelling",
                                 "transcript_notes", "overview")}
stub = hd.StubGateway("https://gw.example.internal/v1")
stub.script("models", [{"id": hd.STT_MODEL}, {"id": hd.CHAT_MODEL}])
stub.script("transcribe", hd.stt_reply("", []))
stub.script("chat", hd.chat_reply(empty_items, model=hd.CHAT_MODEL))
stub.script("chat_stream", hd.stream_chunks(empty_summary, model=hd.CHAT_MODEL))
vault.data[(secret.SERVICE, stub.origin)] = hd.TEST_KEY

cfg = hd.load_config(tmp, stub.base_url)
parts = desk_app.parts(cfg)
health = desk_app.health(cfg, stub, parts, full=True)
app = desk_app.make_app(cfg, stub, parts=parts, token=hd.TOKEN)
state = app.state.app
made = [state.recognizer_factory("zh"), *state.cloud_factory(), state.summarizer_factory()]
status = state.key_status()
tokens = state.hotword_counter("專有名詞 ABC")
import meeting_tool.desk.__main__                    # 入口本身（只載入，不執行）
print(json.dumps({"after_import": after_import, "modules": sorted(sys.modules),
                  "health": [[label, ok] for label, ok, _ in health],
                  "made": [type(x).__name__ for x in made], "status": status, "tokens": tokens,
                  "desk": state.desk is cfg}, ensure_ascii=False))
"""

HOME_SCRIPT = r"""
import json, sys
import meeting_tool.server as server
after_import = sorted(sys.modules)
app = server.create_app(18765, "t0ken", key_status=lambda: {"configured": False, "source": None, "host": ""})
state = app.state.app
print(json.dumps({"after_import": after_import, "modules": sorted(sys.modules),
                  "desk": state.desk is None, "company": state.company is None,
                  "choice": state.cloud_choice}, ensure_ascii=False))
"""


def run(script: str, tmp_path) -> dict:
    """在全新的 Python 程式裡跑一段程式，回傳它印出來的 JSON。資料夾、設定全部指到暫存資料夾。"""
    env = {k: v for k, v in os.environ.items()
           if k not in ("MEETING_TOOL_DESK", "MEETING_TOOL_SERVER", "ANTHROPIC_API_KEY", "PYTHONSTARTUP")}
    env.update({"PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "tests")]),
                "MEETING_TOOL_DATA": str(tmp_path / "data"),
                "MEETING_TOOL_REMOTE": str(tmp_path / "remote.json"),
                "LOCALAPPDATA": str(tmp_path / "local"),
                "PYTHONIOENCODING": "utf-8"})
    done = subprocess.run([sys.executable, "-X", "utf8", "-c", script, str(tmp_path)], cwd=str(tmp_path), env=env,
                          capture_output=True, timeout=180)
    out, err = done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace")
    assert done.returncode == 0, err[-3000:]
    return json.loads(out.strip().splitlines()[-1])


def top_level(modules: list[str]) -> set[str]:
    return {m.split(".")[0] for m in modules}


def test_desk_app_loads_no_claude_and_no_local_speech_model(tmp_path):
    got = run(DESK_SCRIPT, tmp_path)
    # 真的走過一遍：檢查三項都過、伺服器是小程式版、四種物件都是走公司模型服務的
    assert got["health"] == [["公司的模型服務", True], ["語音辨識（whisper-test）", True], ["分析（qwen-test）", True]]
    assert got["desk"] is True and got["tokens"] > 0
    assert got["made"] == ["GatewayRecognizer", "GatewayLLM", "GatewayTranslate", "GatewaySummarizer"]
    assert got["status"]["configured"] is True and got["status"]["desk"] is True
    for stage in ("after_import", "modules"):
        loaded = top_level(got[stage])
        assert loaded.isdisjoint(HEAVY), sorted(loaded & set(HEAVY))
    # 小程式版自己的模組都在（確定上面看的真的是載入之後的清單）
    for name in ("app", "gateway", "stt", "chat", "probe", "secret", "vad", "config", "shared", "__main__"):
        assert f"meeting_tool.desk.{name}" in got["modules"]
    assert "httpx" in top_level(got["modules"])             # 連到模型服務用的那一個（整個 desk 只有 gateway.py 用）


def test_home_server_loads_no_desk_gateway_code(tmp_path):
    got = run(HOME_SCRIPT, tmp_path)
    assert got["desk"] is True and got["company"] is True and got["choice"] == "claude"   # 家用模式
    for stage in ("after_import", "modules"):
        loaded = set(got[stage])
        banned = {f"meeting_tool.desk.{name}" for name in DESK_ONLY}
        assert loaded.isdisjoint(banned), sorted(loaded & banned)
        # 建好家用的伺服器也還沒有載入 Claude 的套件和辨識模型（要用到才載入，和以前一樣）
        assert top_level(got[stage]).isdisjoint(HEAVY), sorted(top_level(got[stage]) & set(HEAVY))
    assert "meeting_tool.server" in got["modules"]
    # 家用版連 httpx 都不需要小程式版替它載入：desk 底下被載入的只有這兩個
    desk_loaded = sorted(m for m in got["modules"] if m.startswith("meeting_tool.desk."))
    assert set(desk_loaded) <= {"meeting_tool.desk.config", "meeting_tool.desk.shared"}, desk_loaded
