"""python -m meeting_tool.desk（公司小程式版的入口）：什麼時候啟動、什麼時候不啟動、主控台印什麼。

不開真的面板：uvicorn.Server、uvicorn.Config 換成假的（只記下收到的 app 和連接埠，和 test_main_remote.py 一樣）。
公司的模型服務是開在本機臨時連接埠的假伺服器（helpers/fake_gateway.py），或不開連線的替身（StubGateway）；
Windows 認證管理員是假的（FakeVault）；設定檔寫在暫存資料夾；瀏覽器換成只記下網址的假函式。
金鑰只用 helpers/desk.py 的那把假的。每一次執行印出來的東西都會檢查不含那把金鑰。
"""
import importlib.util
import json
import logging
import os
import socket
import sys
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import uvicorn

import helpers.desk as hd
from helpers.fake_gateway import FakeGateway, contains
from meeting_tool import server as server_mod
from meeting_tool import server_config
from meeting_tool.desk import __main__ as desk_main
from meeting_tool.desk import app as desk_app
from meeting_tool.desk import chat as desk_chat
from meeting_tool.desk import config as desk_config
from meeting_tool.desk import gateway as desk_gateway
from meeting_tool.desk import secret as desk_secret
from meeting_tool.desk import setup as desk_setup
from meeting_tool.desk import shared
from meeting_tool.desk import stt as desk_stt
from test_live import data_dir  # noqa: F401  （MEETING_TOOL_DATA 先指到暫存資料夾；main 改掉的值測試結束會還原）

ROOT = Path(__file__).resolve().parent.parent
EMPTY_ITEMS = {"items": [], "terms": [], "lookups": []}
EMPTY_SUMMARY = {"topics": [], "decisions": [], "todos": [], "open_questions": [], "marks": [], "spelling": [],
                 "transcript_notes": [], "overview": []}
CLAUDE_MODEL = "claude-test-model"   # 假的模型服務回報的模型名稱（假設公司的服務把別名轉給了 Claude）


class Desk:
    """一次測試用的小程式版環境：假的模型服務、設定檔、認證管理員、瀏覽器、uvicorn。"""

    def __init__(self, tmp_path, monkeypatch, capsys, caplog):
        self.tmp, self.mp, self.capsys, self.caplog = tmp_path, monkeypatch, capsys, caplog
        self.gw = FakeGateway()
        self.gw.on_stt(self.gw.stt_ok(""))
        self.gw.on_chat(self.gw.chat_by_schema({"items": EMPTY_ITEMS, "summary": EMPTY_SUMMARY}))
        self.vault = hd.use_vault(monkeypatch)
        self.opened: list[str] = []          # 瀏覽器被叫去開的網址
        self.wizard: list[dict] = []         # 設定精靈被呼叫的參數
        self.made: list = []                 # gateway.from_config 做出來的連線
        self.uv: dict = {}                   # 假的 uvicorn 收到的東西
        self.during = None                   # 面板「開著」的時候要做的事（在假的 uvicorn.run 裡呼叫）
        self.bound: list[int] = []
        self.out = self.err = ""
        self.cfg_path: Path | None = None
        self.terminal = False

    # ---- 準備 ----
    def configure(self, base_url: str | None = None, *, key: str | None = hd.TEST_KEY, **over) -> dict:
        """寫一份設定檔、把環境變數指過去、把金鑰存在那個位址底下（key=None 就不存）。"""
        base_url = base_url or self.gw.base_url
        d = hd.config_dict(self.tmp, base_url, **over)
        self.cfg_path = hd.write_config(self.tmp, d)
        self.mp.setenv(desk_config.ENV, str(self.cfg_path))
        if key is not None:
            self.vault.data[(desk_secret.SERVICE, _origin(base_url))] = key
        return d

    def stub(self, base_url: str = "https://gw.example.internal/v1") -> hd.StubGateway:
        """不開連線的替身，當成 gateway.from_config 的結果（測 https 的設定用）。預設三種請求都成功。"""
        stub = hd.StubGateway(base_url)
        stub.script("models", [{"id": hd.STT_MODEL}, {"id": hd.CHAT_MODEL}])
        stub.script("transcribe", hd.stt_reply("", []))
        stub.script("chat", hd.chat_reply(EMPTY_ITEMS, model=hd.CHAT_MODEL))
        stub.script("chat_stream", hd.stream_chunks(EMPTY_SUMMARY, model=hd.CHAT_MODEL))

        def from_config(cfg, key, **kw):
            self.made.append(stub)
            return stub
        self.mp.setattr(desk_gateway, "from_config", from_config)
        return stub

    # ---- 執行 ----
    def run(self, *args: str) -> int | None:
        """執行一次 main。正常回來是 None；用 sys.exit 結束的回傳那個代碼。印出來的東西放在 out、err。"""
        self.capsys.readouterr()
        code = None
        try:
            desk_main.main(list(args))
        except SystemExit as e:
            code = e.code
        got = self.capsys.readouterr()
        self.out, self.err = got.out, got.err
        for text in (self.out, self.err, self.caplog.text, *self.opened):
            assert hd.TEST_KEY not in text
        return code

    @property
    def lines(self) -> list[str]:
        return self.out.splitlines()

    @property
    def state(self):
        return self.uv["app"].state.app

    @property
    def started(self) -> bool:
        return "sockets" in self.uv

    def url(self) -> str:
        return f"http://127.0.0.1:{self.state.port}/#token={self.state.token}"


def _origin(base_url: str) -> str:
    u = urlsplit(base_url)
    return f"{u.scheme}://{u.netloc}"


@pytest.fixture
def desk(tmp_path, monkeypatch, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    d = Desk(tmp_path, monkeypatch, capsys, caplog)
    d.gw.start()

    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **kw: d.opened.append(url) or True)
    monkeypatch.setattr(desk_main, "_is_terminal", lambda: d.terminal)

    def no_wizard(**kw):
        raise AssertionError("這個測試不應該跑設定精靈")
    monkeypatch.setattr(desk_setup, "run", no_wizard)

    real_from_config = desk_gateway.from_config

    def from_config(cfg, key, **kw):
        gw = real_from_config(cfg, key, **kw)
        d.made.append(gw)
        return gw
    monkeypatch.setattr(desk_gateway, "from_config", from_config)

    real_bind = server_mod.bind_port

    def bind_port(port):
        assert port not in hd.FORBIDDEN_PORTS, port
        d.bound.append(port)
        return real_bind(port)
    monkeypatch.setattr(server_mod, "bind_port", bind_port)

    class Config:
        def __init__(self, app, **kw):
            d.uv["app"], d.uv["config"] = app, kw

    class Server:
        def __init__(self, config):
            d.uv["server"] = config

        def run(self, sockets=None):
            d.uv["sockets"] = [s.getsockname() for s in sockets]
            d.uv["active"] = shared.active()
            d.uv["data_env"] = os.environ.get("MEETING_TOOL_DATA")
            if d.during is not None:
                d.during()
    monkeypatch.setattr(uvicorn, "Config", Config)
    monkeypatch.setattr(uvicorn, "Server", Server)
    yield d
    d.gw.stop()
    for gw in d.made:          # main 一定會關；這裡只是保險
        gw.close()


def refused(d: Desk) -> None:
    """不啟動的共同檢查：沒有開面板、沒有佔連接埠、沒有開瀏覽器、沒有送任何請求、沒有標成小程式版以外的模式。"""
    assert not d.started and "app" not in d.uv
    assert d.bound == [] and d.opened == []
    assert d.gw.requests == []
    assert "面板：" not in d.out and d.out == ""


# ---- 正常啟動 ----
def test_normal_start_prints_exactly_these_lines(desk):
    d = desk.configure("https://gw.example.internal/v1")
    stub = desk.stub()
    assert desk.run() is None
    port, origin = d["port"], "https://gw.example.internal"
    assert desk.lines == [
        "會議助手・公司小程式版",
        f"語音和逐字稿只會送到：{origin}（語音辨識 {hd.STT_MODEL}；分析 {hd.CHAT_MODEL}）",
        f"會議資料放在這台電腦：{Path(d['data_dir'])}",
        "正在檢查公司的模型服務……",
        "公司的模型服務：連線正常",
        f"語音辨識（{hd.STT_MODEL}）：可以用",
        f"分析（{hd.CHAT_MODEL}）：可以用",
        f"面板：http://127.0.0.1:{port}/#token={desk.state.token}",
        "這個網址含通行碼，只在這台電腦上有效，每次啟動都會換。",
        "要結束：先在面板按「停止」結束會議，再回到這個視窗按 Ctrl+C。",
        "面板已關閉。",
    ]
    assert desk.err == ""
    assert desk.uv["sockets"] == [("127.0.0.1", port)] and desk.uv["config"] == {"log_level": "warning"}
    assert desk.opened == [desk.url()]                       # 瀏覽器只開一次，開的就是印出來的那個網址
    assert len(desk.state.token) >= 20 and desk.state.port == port
    assert stub.closed                                       # 結束時把連線關掉
    # 啟動時的檢查只送固定的測試內容：一次模型清單、一次辨識、一次分析格式的對話（會後摘要的格式是 --check 才試）
    assert [m for m, _ in stub.calls] == ["models", "transcribe", "chat"]
    body = stub.sent("chat")[0]["body"]
    assert [m["content"] for m in body["messages"]][-1] == desk_chat.PROBE_USER


def test_started_app_is_the_desk_app(desk):
    d = desk.configure()
    assert desk.run("--no-browser") is None
    state = desk.state
    assert desk.uv["active"] is state.desk and state.desk.origin == desk.gw.origin   # 程式已經標成小程式版
    assert state.key_status() == {"configured": True, "source": state.key_status()["source"],
                                  "host": "127.0.0.1", "desk": True, "stt_terms": True}
    assert hd.TEST_KEY not in json.dumps(state.key_status(), ensure_ascii=False)
    assert isinstance(state.screen_capture, server_mod._NoCapture)
    # 會議資料夾：照設定檔，而且已經建好
    assert desk.uv["data_env"] == str(Path(d["data_dir"])) and Path(d["data_dir"]).is_dir()
    # 分析、翻譯、摘要的來源做出來的都是走公司模型服務的，同一個開關、同一份送法
    llm, tr = state.cloud_factory()
    sm = state.summarizer_factory()
    assert {type(x).__name__ for x in (llm, tr, sm)} == {"GatewayLLM", "GatewayTranslate", "GatewaySummarizer"}
    assert llm.transcript_chars == state.desk.ask_chars
    rec = state.recognizer_factory("zh")
    assert type(rec).__name__ == "GatewayRecognizer"


def test_http_gateway_prints_the_plain_text_warning(desk):
    desk.configure()
    assert desk.run() is None
    assert desk.lines[:8] == [
        "會議助手・公司小程式版",
        f"語音和逐字稿只會送到：{desk.gw.origin}（語音辨識 {hd.STT_MODEL}；分析 {hd.CHAT_MODEL}）",
        f"會議資料放在這台電腦：{desk.state.desk.data_dir}",
        "注意：這個網址沒有加密（http）。金鑰和會議內容在公司網路上是明碼傳送。",
        "正在檢查公司的模型服務……",
        "公司的模型服務：連線正常",
        f"語音辨識（{hd.STT_MODEL}）：可以用",
        f"分析（{hd.CHAT_MODEL}）：可以用",
    ]
    # 每一個請求帶的都是那把金鑰，而且只放在 Authorization 標頭
    assert [r["kind"] for r in desk.gw.requests] == ["models", "stt", "chat"]
    assert all(r["headers"]["authorization"] == f"Bearer {hd.TEST_KEY}" for r in desk.gw.requests)
    assert desk.gw.key_outside_header() == [] and desk.gw.unscripted == []


def test_no_chat_model_configured(desk):
    desk.configure(chat=None)
    assert desk.run() is None
    assert desk.lines[1] == f"語音和逐字稿只會送到：{desk.gw.origin}（語音辨識 {hd.STT_MODEL}；沒有設定分析）"
    assert f"語音辨識（{hd.STT_MODEL}）：可以用" in desk.lines
    assert not [x for x in desk.lines if x.startswith("分析")]
    assert [r["kind"] for r in desk.gw.requests] == ["models", "stt"]
    with pytest.raises(shared.DeskRefused) as e:             # 分析的來源直接說沒有設定
        desk.state.cloud_factory()
    assert str(e.value) == server_mod.DESK_NO_CHAT
    with pytest.raises(shared.DeskRefused):
        desk.state.summarizer_factory()


def test_gateway_down_still_starts(desk):
    desk.configure()
    desk.gw.stop()
    assert desk.run() is None
    down = [x for x in desk.lines if x.startswith("公司的模型服務：")]
    assert len(down) == 1
    kinds = (shared.MESSAGES["network"], shared.MESSAGES["timeout"])   # Windows 上連到沒人聽的連接埠兩種都可能
    assert down[0] in [f"公司的模型服務：現在連不上（{k}）。面板還是會開，連上公司網路之後就能用。" for k in kinds]
    assert not [x for x in desk.lines if x.startswith(("語音辨識（", "分析（"))]   # 下面兩行不印
    assert desk.started and desk.opened == [desk.url()]
    assert desk.lines[-1] == "面板已關閉。"


def test_speech_model_failing_still_starts(desk):
    desk.configure()
    desk.gw.on_stt(desk.gw.error(500, "boom"))
    assert desk.run() is None
    assert f"語音辨識（{hd.STT_MODEL}）：現在不能用（{shared.MESSAGES['server']}）" in desk.lines
    assert f"分析（{hd.CHAT_MODEL}）：可以用" in desk.lines
    assert desk.started and "boom" not in desk.out + desk.err   # 模型服務回的錯誤內容不顯示


def test_chat_model_failing_still_starts(desk):
    desk.configure()
    desk.gw.on_chat(desk.gw.error(404, "no such model"))
    assert desk.run() is None
    assert f"語音辨識（{hd.STT_MODEL}）：可以用" in desk.lines
    assert f"分析（{hd.CHAT_MODEL}）：現在不能用（{shared.MESSAGES['not_found']}）" in desk.lines
    assert desk.started and "no such model" not in desk.out + desk.err
    llm, _ = desk.state.cloud_factory()                      # 不是 Claude：之後模型服務修好了照樣可以用
    assert type(llm).__name__ == "GatewayLLM"


def test_wrong_key_is_reported_and_still_starts(desk):
    """模型服務不收這把金鑰：照樣啟動（面板上會看到同一句話），不會把金鑰或服務的回覆印出來。"""
    desk.gw.echo_key = True
    desk.gw.key = "sk-desk-another-0123456789abcdefghijklmnop"
    desk.configure()
    assert desk.run() is None
    assert "公司的模型服務：連線正常" in desk.lines             # 連得上，只是不收這把金鑰
    assert f"語音辨識（{hd.STT_MODEL}）：現在不能用（{shared.MESSAGES['auth']}）" in desk.lines
    assert f"分析（{hd.CHAT_MODEL}）：現在不能用（{shared.MESSAGES['auth']}）" in desk.lines
    assert desk.started and desk.err == ""


def test_step_down_at_start_prints_the_hint_and_keeps_the_new_dialect(desk):
    desk.configure()
    desk.gw.on_stt(desk.gw.reject("prompt"), desk.gw.stt_ok(""))
    assert desk.run() is None
    stepped = desk_stt.STT_STEPPED.format(what="prompt")
    assert stepped in desk.err and desk.err.count("\n") == 1        # 記錄印的那一行（在 stderr，前面有時間）
    i = desk.lines.index(desk_app.STEP_HINT)
    assert desk.lines[i - 1] == "公司的模型服務：連線正常"           # 緊接在那行警告後面、這一項的結果前面
    assert desk.lines[i + 1] == f"語音辨識（{hd.STT_MODEL}）：可以用"
    assert desk.lines.count(desk_app.STEP_HINT) == 1
    # 之後整個程式都照改過的送：新做出來的辨識物件不再送 prompt
    stt_requests = desk.gw.sent("stt")
    assert contains(stt_requests[0], "prompt") and not contains(stt_requests[-1], "prompt")
    rec = desk.state.recognizer_factory("zh")
    assert rec.dialect.send_prompt is False
    rec.hotwords = "DemoTool"
    assert rec.sends_terms is False                          # 列了專有名詞也送不出去
    assert desk.state.key_status()["stt_terms"] is False     # 面板「專有名詞」的說明照這個寫，不說成會送出去


def test_chat_step_down_at_start(desk):
    desk.configure()
    desk.gw.on_chat(desk.gw.reject("json_schema"),
                    desk.gw.chat_by_schema({"items": EMPTY_ITEMS, "summary": EMPTY_SUMMARY}))
    assert desk.run() is None
    assert desk_chat.CHAT_STEPPED.format(what="json_schema") in desk.err
    i = desk.lines.index(desk_app.STEP_HINT)
    assert desk.lines[i + 1] == f"分析（{hd.CHAT_MODEL}）：可以用"
    llm, _ = desk.state.cloud_factory()
    assert llm.dialect.json_mode == "json_object"


def test_no_hint_when_nothing_stepped(desk):
    desk.configure()
    assert desk.run() is None
    assert desk_app.STEP_HINT not in desk.out and desk.err == ""


def test_claude_reply_at_start_turns_analysis_off(desk):
    desk.configure()
    desk.gw.on_chat(desk.gw.chat_ok(EMPTY_ITEMS, model=CLAUDE_MODEL))
    assert desk.run() is None
    assert f"分析（{hd.CHAT_MODEL}）：{shared.CLAUDE_REPLY}" in desk.lines
    assert f"語音辨識（{hd.STT_MODEL}）：可以用" in desk.lines        # 逐字稿照常
    assert desk.started
    sent = len(desk.gw.requests)
    for factory in (desk.state.cloud_factory, desk.state.summarizer_factory):
        with pytest.raises(shared.DeskRefused) as e:
            factory()
        assert str(e.value) == shared.CLAUDE_STOPPED         # 沒有送出：和「這一次的回覆是 Claude」不同的句子
    assert len(desk.gw.requests) == sent                     # 之後不再送任何東西給那個模型
    # 送出去的只有固定的測試內容
    body = desk.gw.sent("chat")[0]["json"]
    assert [m["content"] for m in body["messages"]][-1] == desk_chat.PROBE_USER


# ---- 不啟動的情況----
def test_refuses_when_a_company_web_config_is_present(desk):
    desk.configure()
    server_config.DEFAULT_PATH.parent.mkdir(parents=True, exist_ok=True)
    server_config.DEFAULT_PATH.write_text("{}", encoding="utf-8")
    desk.terminal = True
    for args in ((), ("--setup",), ("--check",)):
        assert desk.run(*args) == 78
        assert desk.err.splitlines() == [desk_main.DESK_AND_WEB]
        refused(desk)
    assert desk.vault.calls == []                            # 連金鑰都沒去拿


def test_refuses_when_the_web_config_variable_points_nowhere(desk, tmp_path, monkeypatch):
    desk.configure()
    monkeypatch.setenv(server_config.ENV, str(tmp_path / "gone" / "server.json"))
    assert desk.run() == 78
    assert desk.err.splitlines() == [desk_main.DESK_AND_WEB]
    refused(desk)


def test_no_config_and_not_a_terminal(desk):
    assert desk.run() == 78
    assert desk.err.splitlines() == [desk_main.DESK_NO_CONFIG]
    refused(desk)
    assert shared.active() is None


def test_no_config_in_a_terminal_runs_the_wizard_then_starts(desk, monkeypatch):
    desk.terminal = True

    def wizard(**kw):
        desk.wizard.append(kw)
        desk.configure()                                     # 精靈做的事：寫設定檔、存金鑰
    monkeypatch.setattr(desk_setup, "run", wizard)
    assert desk.run() is None
    assert desk.wizard == [{"dev": False}]
    # 設定完不會停下來：先說一聲接著就啟動（不用再執行一次），再印平常啟動的那幾行
    assert desk.started and desk.lines[:4] == ["", desk_main.SETUP_THEN_START, "", "會議助手・公司小程式版"]
    assert desk_main.SETUP_THEN_START == "接下來直接啟動，不用再執行一次。"
    assert desk.state.desk.origin == desk.gw.origin


def test_setup_option_runs_the_wizard_even_with_a_config(desk, monkeypatch):
    desk.configure()
    desk.terminal = True
    monkeypatch.setattr(desk_setup, "run", lambda **kw: desk.wizard.append(kw))
    assert desk.run("--setup", "--no-browser") is None
    assert desk.wizard == [{"dev": False}] and desk.started
    assert desk.run("--setup", "--dev", "--no-browser") is None
    assert desk.wizard[-1] == {"dev": True}


def test_setup_option_without_a_terminal(desk):
    desk.configure()
    assert desk.run("--setup") == 78
    assert desk.err.splitlines() == [desk_main.SETUP_NEEDS_TERMINAL]
    refused(desk)


@pytest.mark.parametrize("code", [78, 1])
def test_wizard_that_gives_up_ends_the_program(desk, monkeypatch, code):
    desk.terminal = True

    def wizard(**kw):
        sys.exit(code)
    monkeypatch.setattr(desk_setup, "run", wizard)
    assert desk.run() == code
    assert not desk.started and desk.gw.requests == []


@pytest.mark.parametrize("stopped", [KeyboardInterrupt, EOFError])
def test_ctrl_c_in_the_wizard(desk, monkeypatch, stopped):
    desk.terminal = True

    def wizard(**kw):
        raise stopped
    monkeypatch.setattr(desk_setup, "run", wizard)
    assert desk.run() == 1
    assert desk_main.SETUP_CANCELLED in desk.lines and "Traceback" not in desk.err
    assert not desk.started


def test_empty_input_is_not_a_terminal(monkeypatch):
    """被別的程式或排程啟動時，輸入常常是「什麼都沒有」（NUL）。Windows 上它的 isatty() 也是 True，
    但那裡沒有人可以回答問題：不能當成終端機去跑設定精靈（否則會一路跑進精靈）。"""
    with open(os.devnull, encoding="utf-8") as nothing:
        monkeypatch.setattr(sys, "stdin", nothing)
        assert desk_main._is_terminal() is False
    monkeypatch.setattr(sys, "stdin", None)                  # 沒有主控台的程式（pythonw）
    assert desk_main._is_terminal() is False


def _break_json(p: Path) -> None:
    p.write_text("{ 這不是 JSON", encoding="utf-8")


def _unknown_key(p: Path) -> None:
    d = json.loads(p.read_text(encoding="utf-8"))
    d["api_key"] = "x"
    p.write_text(json.dumps(d), encoding="utf-8")


def _claude_host(p: Path) -> None:
    d = json.loads(p.read_text(encoding="utf-8"))
    d["gateway"] = "https://api.anthropic.com/v1"
    p.write_text(json.dumps(d), encoding="utf-8")


def _remove(p: Path) -> None:
    p.unlink()


@pytest.mark.parametrize("damage", [_break_json, _unknown_key, _claude_host, _remove])
def test_bad_config_never_falls_back(desk, damage):
    desk.configure()
    damage(desk.cfg_path)
    desk.terminal = True                                     # 就算在終端機裡也不會自動重新設定
    assert desk.run() == 78
    lines = desk.err.splitlines()
    assert len(lines) == 2 and lines[1] == desk_main.DESK_STOP
    assert lines[0].startswith(f"無法啟動：公司小程式版的設定檔 {desk.cfg_path} 有問題：")
    refused(desk)
    assert shared.active() is None and desk.vault.calls == []


def test_misnamed_config_in_the_default_folder_is_an_error_not_a_fresh_start(desk, tmp_path, monkeypatch):
    """預設的資料夾裡有 desk.json.txt（記事本存錯檔名）：這台算是設定過的，不會當成新電腦重新設定，也不會讀那個檔。"""
    folder = tmp_path / "default-dir"
    folder.mkdir()
    monkeypatch.setattr(desk_config, "DEFAULT_DIR", folder)
    (folder / "desk.json.txt").write_text(json.dumps(hd.config_dict(tmp_path, desk.gw.base_url)), encoding="utf-8")
    desk.terminal = True
    assert desk.run() == 78
    assert desk.err.splitlines()[1] == desk_main.DESK_STOP and "找不到這個檔" in desk.err
    refused(desk)


def test_config_in_the_default_folder_is_used(desk, tmp_path, monkeypatch):
    folder = tmp_path / "default-dir"
    folder.mkdir()
    monkeypatch.setattr(desk_config, "DEFAULT_DIR", folder)
    d = hd.config_dict(tmp_path, desk.gw.base_url)
    (folder / "desk.json").write_text(json.dumps(d), encoding="utf-8")
    desk.vault.data[(desk_secret.SERVICE, desk.gw.origin)] = hd.TEST_KEY
    assert desk.run("--no-browser") is None
    assert desk.started and desk.state.port == d["port"]


def test_no_key_stored(desk):
    desk.configure(key=None)
    assert desk.run() == 78
    assert desk.err.splitlines() == [desk_main.DESK_NO_KEY.format(origin=desk.gw.origin)]
    refused(desk)
    assert desk.vault.calls == [("get", desk_secret.SERVICE, desk.gw.origin)]
    assert shared.active() is None


def test_key_stored_for_another_address_is_not_used(desk):
    """設定檔的網址被改過：金鑰是存在原本那個位址底下的，新的位址拿不到，也就不會把金鑰送到別的地方。"""
    desk.configure(key=None)
    desk.vault.data[(desk_secret.SERVICE, "https://gw.example.internal")] = hd.TEST_KEY
    assert desk.run() == 78
    assert desk.err.splitlines() == [desk_main.DESK_NO_KEY.format(origin=desk.gw.origin)]
    refused(desk)


@pytest.mark.parametrize("stored", ["sk bad key\n", "", "短", "sk-" + "é" * 30])
def test_stored_value_that_cannot_be_a_key(desk, stored):
    desk.configure(key=stored)
    assert desk.run() == 78
    assert desk.err.splitlines() == [desk_main.DESK_NO_KEY.format(origin=desk.gw.origin)]
    refused(desk)                                            # 一個請求都沒送：那個值沒有離開這台電腦
    if stored.strip():
        assert stored.strip() not in desk.out + desk.err + desk.caplog.text


def test_stored_key_with_a_trailing_newline_is_trimmed(desk):
    desk.configure(key=hd.TEST_KEY + "\n")
    assert desk.run("--no-browser") is None
    assert desk.started and len(desk.gw.requests) == 3
    assert {r["headers"]["authorization"] for r in desk.gw.requests} == {f"Bearer {hd.TEST_KEY}"}
    assert all(r["auth_ok"] for r in desk.gw.requests)


def test_port_busy(desk):
    d = desk.configure()
    with socket.socket() as held:                            # 別的程式（例如已經開著的會議助手）佔著這個連接埠
        held.bind(("127.0.0.1", d["port"]))
        held.listen(1)
        assert desk.run() == 1
    assert desk.err.splitlines() == [desk_main.DESK_PORT_BUSY.format(port=d["port"])]
    assert not desk.started and desk.opened == [] and "面板：" not in desk.out
    assert desk.bound == [d["port"]] and len(desk.made) == 1


def test_data_folder_that_cannot_be_created(desk, tmp_path):
    blocker = tmp_path / "a-file"
    blocker.write_text("x", encoding="utf-8")
    desk.configure(data_dir=str(blocker / "data"))
    assert desk.run() == 78
    lines = desk.err.splitlines()
    assert lines[0].startswith("無法啟動：會議資料的資料夾") and lines[1] == desk_main.DESK_STOP
    assert not desk.started and desk.gw.requests == []


# ---- --check ----
def test_check_all_good(desk, monkeypatch):
    desk.configure()
    monkeypatch.setattr(desk_main, "_claude_package_installed", lambda: False)
    assert desk.run("--check") == 0
    assert desk.lines == [
        "正在檢查公司的模型服務……",
        "公司的模型服務：連線正常",
        f"語音辨識（{hd.STT_MODEL}）：可以用",
        f"分析（{hd.CHAT_MODEL}）：可以用",
    ]
    # 什麼都不開：沒有面板、沒有佔連接埠、沒有瀏覽器
    assert not desk.started and desk.bound == [] and desk.opened == []
    # 比啟動時多試一次會後摘要的格式（串流）
    chats = desk.gw.sent("chat")
    assert [bool(r["json"].get("stream")) for r in chats] == [False, True]
    assert desk.made and desk.gw.unscripted == []


def test_check_fails_when_an_item_fails(desk, monkeypatch):
    desk.configure()
    monkeypatch.setattr(desk_main, "_claude_package_installed", lambda: False)
    desk.gw.on_stt(desk.gw.error(404))
    assert desk.run("--check") == 1
    assert f"語音辨識（{hd.STT_MODEL}）：現在不能用（{shared.MESSAGES['not_found']}）" in desk.lines
    assert f"分析（{hd.CHAT_MODEL}）：可以用" in desk.lines
    assert not desk.started


def test_check_when_the_gateway_is_down(desk, monkeypatch):
    desk.configure()
    monkeypatch.setattr(desk_main, "_claude_package_installed", lambda: False)
    desk.gw.stop()
    assert desk.run("--check") == 1
    assert len(desk.lines) == 2 and desk.lines[1].startswith("公司的模型服務：現在連不上（")
    assert desk.lines[1].endswith("）") and "面板" not in desk.out   # 這裡不會開面板，所以不說「面板還是會開」


def test_check_reports_a_claude_reply(desk, monkeypatch):
    desk.configure()
    monkeypatch.setattr(desk_main, "_claude_package_installed", lambda: False)
    desk.gw.on_chat(desk.gw.chat_ok(EMPTY_ITEMS, model=CLAUDE_MODEL))
    assert desk.run("--check") == 1
    assert desk.lines[-1] == f"分析（{hd.CHAT_MODEL}）：{shared.CLAUDE_REPLY}"
    assert len(desk.gw.sent("chat")) == 1                    # 一發現就停：摘要的格式不再送


def test_check_without_a_chat_model(desk, monkeypatch):
    desk.configure(chat=None)
    monkeypatch.setattr(desk_main, "_claude_package_installed", lambda: False)
    assert desk.run("--check") == 0
    assert desk.lines == ["正在檢查公司的模型服務……", "公司的模型服務：連線正常", f"語音辨識（{hd.STT_MODEL}）：可以用"]


@pytest.mark.parametrize("installed", [True, False])
def test_check_mentions_the_claude_package_without_loading_it(desk, monkeypatch, installed):
    desk.configure()
    asked: list[str] = []
    real = importlib.util.find_spec
    loaded_before = "anthropic" in sys.modules

    def find_spec(name, *a, **kw):
        if name == "anthropic":
            asked.append(name)
            return object() if installed else None
        return real(name, *a, **kw)
    monkeypatch.setattr(importlib.util, "find_spec", find_spec)
    assert desk.run("--check") == 0
    assert asked == ["anthropic"]
    assert (desk.lines[-1] == desk_main.CHECK_ANTHROPIC) is installed
    assert (desk_main.CHECK_ANTHROPIC in desk.out) is installed
    assert ("anthropic" in sys.modules) is loaded_before     # 只查找不找得到，沒有載入


def test_check_still_refuses_without_config_or_key(desk):
    assert desk.run("--check") == 78
    assert desk.err.splitlines() == [desk_main.DESK_NO_CONFIG]
    desk.configure(key=None)
    assert desk.run("--check") == 78
    assert desk.err.splitlines() == [desk_main.DESK_NO_KEY.format(origin=desk.gw.origin)]
    assert desk.gw.requests == []


# ---- 選項 ----
def test_port_option(desk):
    d = desk.configure()
    port = hd.free_port()
    assert port != d["port"]
    assert desk.run("--port", str(port)) is None
    assert desk.uv["sockets"] == [("127.0.0.1", port)] and desk.state.port == port
    assert f"面板：http://127.0.0.1:{port}/#token={desk.state.token}" in desk.lines
    assert desk.opened == [f"http://127.0.0.1:{port}/#token={desk.state.token}"]


@pytest.mark.parametrize("port", ["80", "1023", "65536", "abc"])
def test_port_option_out_of_range(desk, port):
    desk.configure()
    assert desk.run("--port", port) == 2
    assert not desk.started and desk.gw.requests == []


def test_no_browser_option(desk):
    desk.configure()
    assert desk.run("--no-browser") is None
    assert desk.opened == [] and desk.started
    assert f"面板：{desk.url()}" in desk.lines             # 網址照樣印出來


def test_browser_that_cannot_be_opened_does_not_stop_the_program(desk, monkeypatch):
    desk.configure()

    def broken(url, *a, **kw):
        raise OSError("沒有瀏覽器")
    monkeypatch.setattr(webbrowser, "open", broken)
    assert desk.run() is None
    assert desk.started and desk_main.BROWSER_FAILED in desk.lines and desk.lines[-1] == "面板已關閉。"


def test_browser_can_connect_before_the_server_accepts(desk, monkeypatch):
    """開瀏覽器的時候連接埠已經在排隊收連線：瀏覽器比伺服器早一步連過來也不會被拒絕。"""
    desk.configure()
    connected: list[bool] = []

    def opening(url, *a, **kw):
        port = int(url.split(":")[2].split("/")[0])
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            connected.append(True)
        return True
    monkeypatch.setattr(webbrowser, "open", opening)
    assert desk.run() is None
    assert connected == [True]


def test_ctrl_c_closes_quietly(desk):
    desk.configure()

    def ctrl_c():
        raise KeyboardInterrupt
    desk.during = ctrl_c
    assert desk.run("--no-browser") is None
    assert desk.lines[-1] == "面板已關閉。" and "Traceback" not in desk.err
    port = desk.state.port
    with socket.socket() as s:                               # 連接埠已經放掉
        s.bind(("127.0.0.1", port))


def test_ctrl_c_during_the_check(desk, monkeypatch):
    desk.configure()

    def interrupted(*a, **kw):
        raise KeyboardInterrupt
    monkeypatch.setattr(desk_app, "health", interrupted)
    assert desk.run() == 1
    assert desk.lines[-1] == desk_main.CANCELLED and not desk.started


def test_token_changes_every_start(desk):
    desk.configure()
    assert desk.run("--no-browser") is None
    first = desk.state.token
    assert desk.run("--no-browser") is None
    assert desk.state.token != first


# ---- 主控台的記錄 ----
def _log_a_failure():
    try:
        raise ValueError("裡面的細節")
    except ValueError:
        logging.getLogger("meeting_tool.some_part").exception("補做第 3 場失敗")


def test_logged_errors_print_one_line_without_traceback(desk):
    desk.configure()
    desk.during = _log_a_failure
    before = list(logging.getLogger().handlers)
    assert desk.run("--no-browser") is None
    lines = desk.err.splitlines()
    assert len(lines) == 1 and lines[0].endswith("補做第 3 場失敗（ValueError）")
    assert "Traceback" not in desk.err and "裡面的細節" not in desk.err
    assert lines[0][:4].isdigit()                            # 前面是時間
    assert logging.getLogger().handlers == before            # 結束後拆掉，不留在程式裡


def test_debug_option_prints_the_traceback(desk):
    desk.configure()
    desk.during = _log_a_failure
    level = logging.getLogger().level
    assert desk.run("--no-browser", "--debug") is None
    assert "補做第 3 場失敗" in desk.err and "Traceback" in desk.err and "裡面的細節" in desk.err
    assert logging.getLogger().level == level


def test_ordinary_messages_are_not_printed_without_debug(desk):
    desk.configure()
    desk.during = lambda: logging.getLogger("meeting_tool.live").info("濾掉（no_speech）sys 1.0：測試")
    assert desk.run("--no-browser") is None
    assert desk.err == ""


def test_gateway_error_in_a_log_never_carries_the_key(desk):
    """模型服務的錯誤被記下來（log.exception）時，印出來的只有那句固定的話和類別名稱。"""
    desk.configure()

    def fail():
        gw = desk.made[-1]
        desk.gw.on_chat(desk.gw.leak(400))
        try:
            gw.chat({"model": hd.CHAT_MODEL, "messages": [{"role": "user", "content": "測試"}]})
        except shared.GatewayError:
            logging.getLogger("meeting_tool.x").exception("分析失敗")
    desk.during = fail
    for args in (("--no-browser",), ("--no-browser", "--debug")):
        desk.gw.on_chat(desk.gw.chat_by_schema({"items": EMPTY_ITEMS}))
        assert desk.run(*args) is None                       # run 裡面會檢查印出來的東西不含金鑰
        assert "分析失敗" in desk.err and f"分析（{hd.CHAT_MODEL}）：可以用" in desk.lines
        assert ("Traceback" in desk.err) is ("--debug" in args)
        assert "Bearer" not in desk.err and "authorization" not in desk.err.lower()


# ---- 專案根目錄的兩個檔 ----
def test_start_script():
    raw = (ROOT / "desk-start.cmd").read_bytes()
    assert raw.decode("ascii").split("\r\n") == [
        "@echo off", "chcp 65001 >nul", 'cd /d "%~dp0"',
        # 還沒安裝（沒有 .venv）：說要先做哪一步，不是只有系統那句「找不到路徑」
        'if not exist ".venv\\Scripts\\python.exe" echo Not installed yet: .venv\\Scripts\\python.exe is not in this folder.'
        ' & echo Do step 1 of README.md first. In this folder run: uv sync --only-group desk --python 3.12'
        ' & pause & exit /b 1',
        '".venv\\Scripts\\python.exe" -m meeting_tool.desk %*', "if errorlevel 1 pause", ""]
    assert raw.count(b"\n") == raw.count(b"\r\n")            # 每一行都是 CRLF


def test_example_config_is_valid_and_holds_no_key(tmp_path):
    raw = (ROOT / "desk.example.json").read_bytes()
    assert b"\r" not in raw
    d = json.loads(raw.decode("utf-8"))
    cfg = desk_config.parse(dict(d), tmp_path / "desk.json")
    assert cfg.origin == "https://llm.example.internal" and cfg.port == desk_config.DEFAULT_PORT == 8780
    assert cfg.stt.model == "whisper" and cfg.chat.model == "chat-model-example" and not cfg.plain_http
    assert d["_說明"] == desk_config.NOTE
    assert not [k for k in d if "key" in k.lower() or "金鑰" in k and k != "_說明"]
    assert "sk-" not in raw.decode("utf-8").replace("desk-start.cmd", "")   # 說明裡的檔名 desk-start.cmd 不是金鑰
    assert d["_說明"].endswith(shared.SETUP_HOW)
    # 檔名不會讓這台電腦被當成小程式版（那看的是另一個資料夾），也不會被當成公司網頁版的設定
    assert not (ROOT / "desk.json").exists()


# ---- 會後摘要另外設了模型：啟動檢查多一行，寫的是那個模型的名稱 ----
SUM_MODEL = "qwen-sum-test"


def _two_models(desk, main, summary):
    """分析的模型和摘要的模型各自怎麼回：值是回覆裡要寫的 model 名稱，或一個錯誤的狀態碼。"""
    ok = desk.gw.chat_by_schema({"items": EMPTY_ITEMS, "summary": EMPTY_SUMMARY})

    def step(request: dict) -> dict:
        how = summary if request["json"]["model"] == SUM_MODEL else main
        if isinstance(how, int):
            return desk.gw.error(how)
        return {"chat": {**ok(request)["chat"], "model": how}}
    desk.gw.on_chat(step)


def _chat_lines(desk) -> list[str]:
    return [x for x in desk.lines if x.startswith(("分析（", "會後摘要（"))]


def test_start_up_checks_a_separate_summary_model_on_its_own_line(desk):
    desk.configure(chat={"summary_model": SUM_MODEL})
    _two_models(desk, "qwen-real", "qwen-sum-real")
    assert desk.run("--no-browser") is None
    assert _chat_lines(desk) == [f"分析（{hd.CHAT_MODEL}）：可以用", f"會後摘要（{SUM_MODEL}）：可以用"]
    sent = desk.gw.sent("chat")
    assert [(r["json"]["model"], bool(r["json"].get("stream"))) for r in sent] == [(hd.CHAT_MODEL, False), (SUM_MODEL, False)]
    assert [m["content"] for m in sent[1]["json"]["messages"]] == [desk_chat.PROBE_SYSTEM, desk_chat.PROBE_USER]
    assert desk.started


def test_only_the_summary_model_is_claude_names_that_model(desk):
    """只有摘要用的名稱背後是 Claude：那一行要寫出是哪個名稱要換，不能掛在分析的模型名下。"""
    desk.configure(chat={"summary_model": SUM_MODEL})
    _two_models(desk, "qwen-real", CLAUDE_MODEL)
    assert desk.run("--no-browser") is None
    assert _chat_lines(desk) == [f"分析（{hd.CHAT_MODEL}）：可以用", f"會後摘要（{SUM_MODEL}）：{desk_app.SUMMARY_CLAUDE}"]
    assert desk_app.SUMMARY_CLAUDE == (
        "公司的模型服務回報這次是 Claude 回答的。這次執行已經停用分析、翻譯、提問和摘要（分析用的模型也一起停了）。"
        "要換掉的是會後摘要的模型（設定檔裡的 chat.summary_model）；重新設定一次，會後摘要就會改用分析的那個模型："
        "在會議助手的資料夾開終端機，執行 .\\desk-start.cmd --setup")
    assert desk.started
    sent = len(desk.gw.requests)
    for factory in (desk.state.cloud_factory, desk.state.summarizer_factory):
        with pytest.raises(shared.DeskRefused) as e:
            factory()
        assert str(e.value) == shared.CLAUDE_STOPPED
    assert len(desk.gw.requests) == sent


@pytest.mark.parametrize("main", [404, 500, 401])
def test_summary_model_is_asked_even_when_analysis_cannot_be_used(desk, main):
    """分析的模型現在不能用：摘要的模型照樣問（兩個是不同的名稱）。它背後是 Claude 就在這裡發現。"""
    desk.configure(chat={"summary_model": SUM_MODEL})
    _two_models(desk, main, CLAUDE_MODEL)
    assert desk.run("--no-browser") is None
    first, second = _chat_lines(desk)
    assert first.startswith(f"分析（{hd.CHAT_MODEL}）：現在不能用（") and "Claude" not in first
    assert second == f"會後摘要（{SUM_MODEL}）：{desk_app.SUMMARY_CLAUDE}"
    assert [r["json"]["model"] for r in desk.gw.sent("chat")][-1] == SUM_MODEL
    with pytest.raises(shared.DeskRefused):
        desk.state.summarizer_factory()


@pytest.mark.parametrize("summary, said", [(404, "公司的模型服務找不到這個功能或模型（請確認網址和模型名稱）"),
                                           (401, "公司的模型服務不接受這把金鑰（可能打錯、過期或沒有權限）")])
def test_a_summary_model_that_cannot_be_used_is_said_at_start_up(desk, summary, said):
    """摘要的模型名稱打錯、不能用：啟動時就印出來（寫它自己的名稱），不是等按了「產生摘要」才知道。面板照樣開。"""
    desk.configure(chat={"summary_model": SUM_MODEL})
    _two_models(desk, "qwen-real", summary)
    assert desk.run("--no-browser") is None
    assert _chat_lines(desk) == [f"分析（{hd.CHAT_MODEL}）：可以用", f"會後摘要（{SUM_MODEL}）：現在不能用（{said}）"]
    assert desk.started and desk.state.summarizer_factory() is not None


def test_the_analysis_model_is_claude_then_nothing_more_is_asked(desk):
    desk.configure(chat={"summary_model": SUM_MODEL})
    _two_models(desk, CLAUDE_MODEL, "qwen-sum-real")
    assert desk.run("--no-browser") is None
    assert _chat_lines(desk) == [f"分析（{hd.CHAT_MODEL}）：{shared.CLAUDE_REPLY}"]       # 全部都停了：沒有摘要那一行
    assert [r["json"]["model"] for r in desk.gw.sent("chat")] == [hd.CHAT_MODEL]


def test_check_with_a_separate_summary_model(desk, monkeypatch):
    monkeypatch.setattr(desk_main, "_claude_package_installed", lambda: False)
    desk.configure(chat={"summary_model": SUM_MODEL})
    _two_models(desk, "qwen-real", "qwen-sum-real")
    assert desk.run("--check") == 0
    assert _chat_lines(desk) == [f"分析（{hd.CHAT_MODEL}）：可以用", f"會後摘要（{SUM_MODEL}）：可以用"]
    # 分析的模型只送分析的格式；會後摘要的格式只送給摘要的模型（串流）
    assert [(r["json"]["model"], bool(r["json"].get("stream"))) for r in desk.gw.sent("chat")] == [
        (hd.CHAT_MODEL, False), (SUM_MODEL, True)]
    _two_models(desk, "qwen-real", 404)
    assert desk.run("--check") == 1
    assert _chat_lines(desk)[1].startswith(f"會後摘要（{SUM_MODEL}）：現在不能用（")
    assert not desk.started


# ---- 叫使用者做的指令，在公司的電腦上要真的能用 ----
def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, (tuple, list)):
        for x in obj:
            yield from _strings(x)


def test_no_message_tells_the_user_to_run_bare_python():
    """公司的電腦上套件只裝在專案資料夾的 .venv 裡，「python -m meeting_tool.desk」在那裡不能用
    （系統的 Python 沒有這些套件，甚至沒有 python 這個指令）。印給使用者看的每一句都要寫 desk-start.cmd。"""
    from meeting_tool.desk import gateway, probe, vad, zh_tw
    seen = 0
    for mod in (desk_main, desk_app, desk_chat, desk_config, desk_gateway, desk_secret, desk_setup, shared, desk_stt,
                gateway, probe, vad, zh_tw, server_mod):
        for name, value in vars(mod).items():
            if name.startswith("__"):
                continue
            for text in _strings(value):
                assert "python -m meeting_tool.desk" not in text and "python -m meeting_tool" not in text, (mod.__name__, name)
                seen += "desk-start.cmd" in text
    assert seen >= 12                                         # 真的有掃到那些句子
    for text in (desk_main.DESK_STOP, desk_main.DESK_NO_CONFIG, desk_main.DESK_NO_KEY.format(origin="o"),
                 desk_main.SETUP_NEEDS_TERMINAL, desk_app.STEP_HINT, desk_setup.DONE, shared.CLAUDE_REPLY,
                 shared.CLAUDE_STOPPED, desk_config.NOTE, server_mod.DESK_NO_CHAT):
        assert text.endswith(shared.SETUP_HOW), text
    assert "desk-start.cmd" in server_mod.HOME_REFUSED_DESK_PC[0]
    # 面板裡的那一句、設定檔的範例、說明文件也一樣
    page = (ROOT / "meeting_tool" / "static" / "index.html").read_text(encoding="utf-8")
    assert "請關掉程式，" + shared.SETUP_HOW.replace("\\", "\\\\") + '";' in page
    assert "meeting_tool.desk --" not in page
    for doc in ("README.md", "ARCHITECTURE.md", "desk.example.json"):
        text = (ROOT / doc).read_text(encoding="utf-8")
        assert "python -m meeting_tool.desk" not in text, doc
        assert "desk-start.cmd --setup" in text, doc
    # 指令裡的選項真的會交給程式：desk-start.cmd 把後面的參數原樣帶過去
    assert b'-m meeting_tool.desk %*\r\n' in (ROOT / "desk-start.cmd").read_bytes()
    assert shared.SETUP_CMD == ".\\desk-start.cmd --setup"


def test_usage_line_names_the_launcher(desk):
    assert desk.run("--help") == 0
    assert desk.out.startswith("usage: desk-start.cmd ") and "python -m" not in desk.out


def test_a_python_without_the_packages_gets_one_plain_sentence(tmp_path):
    """用系統的 Python（沒有裝小程式版的套件）執行：一句說明、結束代碼 1，不是一大段英文的追蹤。
    -S 讓這個 Python 看不到 .venv 裡裝的套件；設定和資料的位置都指到暫存資料夾（其實還沒走到那裡就結束了）。"""
    import subprocess
    env = {**os.environ, "LOCALAPPDATA": str(tmp_path / "local"), "MEETING_TOOL_DATA": str(tmp_path / "data"),
           "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}
    env.pop("MEETING_TOOL_DESK", None)
    for args in (["--setup"], ["--check"], []):
        r = subprocess.run([sys.executable, "-S", "-m", "meeting_tool.desk", *args], cwd=str(tmp_path), env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        err = r.stderr.decode("utf-8")
        assert r.returncode == 1 and r.stdout == b"", err
        assert err.splitlines() == [desk_main.NO_PACKAGES.format(name="fastapi")], err
        assert "Traceback" not in err and "desk-start.cmd" in err and "第 1 步" in err
    assert not (tmp_path / "local").exists() and not (tmp_path / "data").exists()


def test_after_the_wizard_it_says_what_happens_next(desk, monkeypatch):
    """設定精靈做完不會停下來：接著就啟動（或加了 --check 就檢查），要說一聲，不然照著說明再啟動一次會撞連接埠。"""
    desk.configure()
    desk.terminal = True
    monkeypatch.setattr(desk_setup, "run", lambda **kw: desk.wizard.append(kw))
    monkeypatch.setattr(desk_main, "_claude_package_installed", lambda: False)
    assert desk.run("--setup", "--no-browser") is None
    assert desk.lines[:4] == ["", "接下來直接啟動，不用再執行一次。", "", "會議助手・公司小程式版"]
    assert desk.run("--setup", "--check") == 0
    assert desk.lines[:4] == ["", "接下來檢查公司的模型服務。", "", "正在檢查公司的模型服務……"]
    assert not any("直接啟動" in x for x in desk.lines)
    desk.terminal = False
    assert desk.run("--no-browser") is None                  # 平常啟動沒有這一行
    assert desk.lines[0] == "會議助手・公司小程式版"
