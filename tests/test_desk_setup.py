"""公司小程式版的設定精靈（meeting_tool/desk/setup.py）。

全部是假的：使用者的輸入是排好的清單（Console），模型清單來自本機臨時連接埠上的假模型服務（FakeGateway，
用真的 gateway.from_parts 去連），認證管理員是 FakeVault，測語音辨識和分析的函式是替身（真的那兩個在各自的測試裡），
「這台電腦有沒有 Claude 金鑰」是傳進去的 home_key。設定檔一律寫在 tmp_path 底下。
"""
import dataclasses
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from meeting_tool import analyzer
from meeting_tool.desk import config, gateway, secret, setup, shared
from meeting_tool.desk.shared import ChatConfig, ClaudeLatch, GatewayError, SttConfig

from helpers import desk as hd
from helpers.desk import TEST_KEY
from helpers.fake_gateway import FakeGateway

ROOT = Path(__file__).resolve().parents[1]
CHAT_FOUND = {"json_mode": "json_schema", "thinking_off": "chat_template_kwargs", "thinks": False, "weak": False,
              "ms": 1234, "tried": []}


@pytest.fixture(scope="module")
def server():
    with FakeGateway() as fake:
        yield fake


@pytest.fixture
def fake(server):
    return server.reset()


@pytest.fixture
def vault(monkeypatch):
    return hd.use_vault(monkeypatch)


@pytest.fixture
def target(tmp_path):
    return tmp_path / "pc" / "meeting_tool_desk" / "desk.json"


class Console:
    """排好的使用者輸入。answers 是一般的輸入、secrets 是看不到字的輸入；放一個例外就是在那一步丟出來（例如按了 Ctrl+C）。
    沒排到就被問：丟 AssertionError（測試寫錯，或精靈多問了）。"""

    def __init__(self, answers=(), secrets=(TEST_KEY,)):
        self.answers, self.secrets = list(answers), list(secrets)
        self.lines: list[str] = []
        self.prompts: list[str] = []
        self.secret_prompts: list[str] = []

    @staticmethod
    def _next(queue: list, prompt: str):
        if not queue:
            raise AssertionError(f"沒有排好這一題的回答：{prompt}")
        answer = queue.pop(0)
        if isinstance(answer, BaseException) or (isinstance(answer, type) and issubclass(answer, BaseException)):
            raise answer
        return answer

    def ask(self, prompt=""):
        self.prompts.append(prompt)
        return self._next(self.answers, prompt)

    def ask_secret(self, prompt=""):
        self.secret_prompts.append(prompt)
        return self._next(self.secrets, prompt)

    def out(self, line=""):
        self.lines.append(str(line))

    @property
    def text(self) -> str:
        return "\n".join(self.lines + self.prompts + self.secret_prompts)

    def done(self) -> bool:
        return not self.answers and not self.secrets

    def count(self, prompt: str) -> int:
        return self.prompts.count(prompt)


class Probes:
    """測語音辨識、測分析的替身。stt／chat 各給一串步驟，照順序用，最後一個一直重複：
    - stt 的步驟：dict（要改掉的設定）或例外；
    - chat 的步驟：dict（回傳的結果）、例外、"claude"（扳下給它的開關再回傳）、"claude-raise"（扳下再丟錯誤）。"""

    def __init__(self, stt=({},), chat=(CHAT_FOUND,)):
        self._stt, self._chat = list(stt), list(chat)
        self.stt_calls: list[tuple] = []
        self.chat_calls: list[tuple] = []

    @staticmethod
    def _step(queue: list):
        return queue[0] if len(queue) == 1 else queue.pop(0)

    def stt(self, gw, cfg):
        self.stt_calls.append((gw, cfg))
        step = self._step(self._stt)
        if isinstance(step, BaseException):
            raise step
        return dataclasses.replace(cfg, **step), ["verbose_json"]

    def chat(self, gw, cfg, *, guard):
        self.chat_calls.append((gw, cfg, guard))
        step = self._step(self._chat)
        if isinstance(step, BaseException):
            raise step
        if step == "claude":
            guard.trip()
            return dict(CHAT_FOUND)
        if step == "claude-raise":
            guard.trip()
            raise shared.DeskRefused(shared.CLAUDE_REPLY)
        return dict(step)


def wizard(console, target, probes=None, *, home_key=hd.no_home_key, make_gateway=gateway.from_parts, **kw):
    probes = probes if probes is not None else Probes()
    return setup.run(ask=console.ask, ask_secret=console.ask_secret, out=console.out, make_gateway=make_gateway,
                     probe_stt=probes.stt, probe_chat=probes.chat, home_key=home_key, path=target, **kw)


def happy(fake, *after_url) -> list:
    """一路按 Enter 的回答：網址、y（http）、語音辨識用建議的、分析用建議的、token 用預設、資料夾用預設。"""
    return [fake.base_url, "y", *(after_url or ("", "", "", ""))]


def nothing_saved(target: Path, vault) -> bool:
    return (not target.exists() and not target.parent.exists() and vault.data == {}
            and all(c[0] == "get" for c in vault.calls))


def saved(target: Path) -> dict:
    return json.loads(target.read_text(encoding="utf-8"))


# ---- 一路順利 ----
def test_happy_path_writes_a_valid_config_and_stores_the_key(fake, vault, target):
    console, probes = Console(happy(fake)), Probes()
    cfg = wizard(console, target, probes)
    assert console.done()
    assert target.is_file() and cfg == config.load(target)
    assert (cfg.base_url, cfg.origin, cfg.host, cfg.allow_http) == (fake.base_url, fake.origin, "127.0.0.1", True)
    assert cfg.port == config.DEFAULT_PORT == 8780
    assert cfg.data_dir == target.parent / "data"
    assert cfg.stt == SttConfig(model=hd.STT_MODEL)
    assert cfg.chat == ChatConfig(model=hd.CHAT_MODEL, context_tokens=32_000)
    assert cfg.summary_model == hd.CHAT_MODEL                 # 摘要沒有另外設：和分析同一個模型
    assert vault.data == {("meeting_tool_desk", fake.origin): TEST_KEY}       # 金鑰存在這個位址底下
    assert fake.paths() == ["/v1/models"] and fake.saw_key()    # 精靈自己只問了模型清單
    assert not (target.parent / "data").exists()              # 資料夾等真的開會才建


def test_what_the_user_sees(fake, vault, target):
    console = Console(happy(fake))
    wizard(console, target)
    lines = console.lines
    assert tuple(lines[:3]) == setup.INTRO
    wanted = [setup.STEP1, setup.WILL_USE.format(base_url=fake.base_url), setup.SETUP_HTTP_WARN, setup.STEP2,
              setup.KEY_PASTE, setup.KEY_HOW, setup.KEY_GOT.format(n=len(TEST_KEY)), setup.STEP3,
              setup.CONNECTING.format(host="127.0.0.1"), setup.LIST_OK.format(n=2), setup.STT_TITLE,
              f"  1. {hd.STT_MODEL}{setup.SUGGESTED}", setup.CHAT_TITLE, f"  0. {setup.CHAT_ZERO}",
              f"  1. {hd.CHAT_MODEL}{setup.SUGGESTED}", setup.CHAT_OK.format(sec="1.2"),
              setup.SETUP_SHORT_CONTEXT.format(minutes=44, ask_minutes=43), setup.STEP4,
              setup.DATA_WHERE.format(folder=target.parent / "data"), setup.DONE]
    places = [lines.index(w) for w in wanted]                 # 每一句都有，而且照這個順序
    assert places == sorted(places)
    assert lines[-1] == setup.DONE
    assert any(line.startswith("語音辨識：可以用（") and line.endswith("準不準要實際開會才知道。") for line in lines)
    assert console.prompts == [setup.ASK_URL, setup.ASK_HTTP, setup.PICK_SUGGESTED, setup.PICK_SUGGESTED,
                               setup.SETUP_ASK_CONTEXT, setup.ASK_DATA]
    assert console.secret_prompts == [setup.KEY_PROMPT]
    assert setup.SETUP_JSON_WEAK not in lines and setup.SETUP_THINKS not in lines


def test_saved_file_shape(fake, vault, target):
    wizard(Console(happy(fake)), target)
    raw = target.read_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n")
    d = saved(target)
    assert list(d) == ["_說明", "version", "gateway", "allow_http", "port", "data_dir", "stt", "chat"]
    assert d["version"] == 1 and d["gateway"] == fake.base_url and d["allow_http"] is True and d["port"] == 8780
    assert d["stt"] == {"model": hd.STT_MODEL, "response_format": "verbose_json", "mime": "audio/wav",
                        "send_language": True, "send_prompt": True, "timeout_sec": 20}
    assert d["chat"] == {"model": hd.CHAT_MODEL, "summary_model": "", "context_tokens": 32000,
                         "json_mode": "json_schema", "thinking_off": "chat_template_kwargs", "thinks": False,
                         "timeout_sec": 60}
    assert sorted(p.name for p in target.parent.iterdir()) == ["desk.json"]      # 沒有留下暫存檔


def test_probes_get_the_gateway_the_chosen_model_and_a_fresh_latch(fake, vault, target):
    made = []

    def make(base_url, key, allow_http):
        made.append((base_url, key, allow_http, gateway.from_parts(base_url, key, allow_http)))
        return made[-1][3]
    probes = Probes()
    wizard(Console(happy(fake)), target, probes, make_gateway=make)
    assert len(made) == 1
    base_url, key, allow_http, gw = made[0]
    assert (base_url, allow_http) == (fake.base_url, True)
    assert isinstance(key, secret.Secret) and key.reveal() == TEST_KEY       # 金鑰是包起來交出去的
    assert gw._chat.is_closed and gw._stt.is_closed                           # 用完就關
    assert probes.stt_calls == [(gw, SttConfig(model=hd.STT_MODEL))]
    (got_gw, chat_cfg, guard), = probes.chat_calls
    assert got_gw is gw
    assert chat_cfg == ChatConfig(model=hd.CHAT_MODEL, summary_model="", context_tokens=config.MIN_CONTEXT, thinks=True)
    assert isinstance(guard, ClaudeLatch) and guard.tripped is False


def test_what_the_probes_found_is_what_is_saved(fake, vault, target):
    probes = Probes(stt=[{"send_prompt": False, "response_format": "json", "mime": "application/octet-stream"}],
                    chat=[{**CHAT_FOUND, "json_mode": "json_object", "thinking_off": "none", "thinks": True,
                           "weak": True, "ms": 2500}])
    console = Console(happy(fake))
    cfg = wizard(console, target, probes)
    d = saved(target)
    assert d["stt"]["send_prompt"] is False and d["stt"]["response_format"] == "json"
    assert d["stt"]["mime"] == "application/octet-stream" and d["stt"]["send_language"] is True
    assert (d["chat"]["json_mode"], d["chat"]["thinking_off"], d["chat"]["thinks"]) == ("json_object", "none", True)
    assert cfg.stt.send_prompt is False and cfg.chat.json_mode == "json_object" and cfg.chat.thinks is True
    assert setup.CHAT_OK.format(sec="2.5") in console.lines
    assert setup.SETUP_JSON_WEAK in console.lines and setup.SETUP_THINKS in console.lines
    # 會先想的模型：留給內容的空間少一些，提醒的分鐘數也跟著少
    assert setup.SETUP_SHORT_CONTEXT.format(minutes=(cfg.summary_input_limit - 2500) // 280,
                                            ask_minutes=cfg.ask_chars // 280) in console.lines
    assert cfg.summary_input_limit == int((32000 - 8000 - shared.THINK_RESERVE - 4500) / 1.3)
    assert (cfg.ask_chars, cfg.ask_chars // 280) == (9600, 34)   # 提問讀得到的也跟著少（不會想的 32k 模型是 43 分鐘）


def test_the_key_is_never_shown_and_never_written_to_a_file(fake, vault, target, tmp_path, capsys, caplog):
    console = Console(happy(fake), secrets=["  " + TEST_KEY + "\r\n"])       # 貼上的時候帶了空白和換行
    with caplog.at_level("DEBUG"):
        wizard(console, target)
    assert TEST_KEY not in console.text and TEST_KEY[:10] not in console.text
    assert setup.KEY_GOT.format(n=len(TEST_KEY)) in console.lines            # 只說有幾個字
    assert vault.data == {(secret.SERVICE, fake.origin): TEST_KEY}           # 存進去的是清乾淨的
    for p in tmp_path.rglob("*"):
        if p.is_file():
            assert TEST_KEY.encode() not in p.read_bytes(), p
    printed = capsys.readouterr()
    assert TEST_KEY not in printed.out + printed.err + caplog.text
    assert fake.key_outside_header() == []


def test_default_ask_functions_are_the_terminal_ones():
    import getpass
    import inspect
    p = inspect.signature(setup.run).parameters
    assert all(v.kind is inspect.Parameter.KEYWORD_ONLY for v in p.values())
    assert p["ask"].default is input and p["ask_secret"].default is getpass.getpass and p["out"].default is print
    assert p["home_key"].default is None and p["path"].default is None and p["dev"].default is False


# ---- 中途取消 ----
@pytest.mark.parametrize("step", range(6))
def test_ctrl_c_at_any_question_saves_nothing(fake, vault, target, step):
    answers = happy(fake)
    answers[step] = KeyboardInterrupt
    console = Console(answers[:step + 1], secrets=[TEST_KEY] if step >= 2 else [])     # 前兩題還沒問到金鑰
    with pytest.raises(KeyboardInterrupt):
        wizard(console, target)
    assert console.done()                                     # 真的走到那一題才取消
    assert nothing_saved(target, vault)


def test_ctrl_c_at_the_key_saves_nothing(fake, vault, target):
    console = Console([fake.base_url, "y"], secrets=[KeyboardInterrupt()])
    with pytest.raises(KeyboardInterrupt):
        wizard(console, target)
    assert nothing_saved(target, vault) and fake.requests == []


@pytest.mark.parametrize("where", ["stt", "chat"])
def test_ctrl_c_while_testing_a_model_saves_nothing_and_closes_the_connection(fake, vault, target, where):
    made = []

    def make(*a):
        made.append(gateway.from_parts(*a))
        return made[-1]
    probes = Probes(stt=[KeyboardInterrupt()]) if where == "stt" else Probes(chat=[KeyboardInterrupt()])
    with pytest.raises(KeyboardInterrupt):
        wizard(Console(happy(fake)), target, probes, make_gateway=make)
    assert nothing_saved(target, vault)
    assert made[0]._chat.is_closed and made[0]._stt.is_closed


# ---- 網址 ----
def test_http_needs_the_explicit_y(fake, vault, target):
    url = fake.base_url
    console = Console([url, "", url, "n", url, "yes", url, "ｙ", url, "y", "", "", "", ""])
    cfg = wizard(console, target)
    assert console.count(setup.ASK_URL) == 5 and console.count(setup.ASK_HTTP) == 5
    assert console.lines.count(setup.SETUP_HTTP_WARN) == 5
    assert cfg.allow_http is True and saved(target)["allow_http"] is True
    assert len(fake.requests) == 1                             # 說「要」之前一次都沒連


def test_http_declined_then_ctrl_c_contacts_nothing(fake, vault, target):
    console = Console([fake.base_url, "", KeyboardInterrupt])
    with pytest.raises(KeyboardInterrupt):
        wizard(console, target)
    assert fake.requests == [] and nothing_saved(target, vault) and console.secret_prompts == []


def stub_gateway(models=None):
    made = []

    def make(base_url, key, allow_http):
        gw = hd.StubGateway(base_url)
        gw.script("models", models if models is not None else [{"id": "breeze-asr-25", "context": None},
                                                               {"id": "qwen-chat", "context": 131072}])
        made.append((gw, base_url, key, allow_http))
        return gw
    return make, made


def test_https_address_is_not_asked_about_encryption(vault, target):
    make, made = stub_gateway()
    console = Console(["  https://LLM.Example.internal/v1/chat/completions/  ", "", "", ""])
    cfg = wizard(console, target, make_gateway=make)
    assert setup.ASK_HTTP not in console.prompts and setup.SETUP_HTTP_WARN not in console.lines
    assert setup.WILL_USE.format(base_url="https://llm.example.internal/v1") in console.lines     # 整理過的網址先給使用者看
    assert setup.CONNECTING.format(host="llm.example.internal") in console.lines
    gw, base_url, key, allow_http = made[0]
    assert (base_url, allow_http) == ("https://llm.example.internal/v1", False) and gw.closed
    assert (cfg.base_url, cfg.allow_http, cfg.plain_http) == ("https://llm.example.internal/v1", False, False)
    assert saved(target)["allow_http"] is False
    assert vault.data == {(secret.SERVICE, "https://llm.example.internal"): TEST_KEY}
    assert cfg.stt.model == "breeze-asr-25" and cfg.chat.model == "qwen-chat"


@pytest.mark.parametrize("url", ["https://api.anthropic.com/v1", "https://API.Anthropic.com", "https://claude.ai/v1",
                                 "https://gateway.claude.com/v1", "http://api.anthropic.com/v1"])
def test_claude_address_is_refused(vault, target, url):
    make, made = stub_gateway()
    console = Console([url, "https://llm.example.internal/v1", "", "", ""])
    cfg = wizard(console, target, make_gateway=make)
    assert console.lines.count(setup.SETUP_CLAUDE_HOST) == 1
    assert setup.ASK_HTTP not in console.prompts               # 連「要不要用 http」都不會問
    assert len(made) == 1 and made[0][1] == "https://llm.example.internal/v1"
    assert cfg.host == "llm.example.internal" and "anthropic" not in target.read_text(encoding="utf-8")


@pytest.mark.parametrize("url", ["", "   ", "llm.example.internal/v1", "ftp://llm.example.internal/v1",
                                 "https://user:pw@llm.example.internal/v1", "https://llm.example.internal/v1?key=abc",
                                 "https://", "https://llm example.internal/v1", "https://llm.example.internal:99999/v1"])
def test_bad_address_is_asked_again(vault, target, url):
    make, made = stub_gateway()
    console = Console([url, "https://llm.example.internal/v1", "", "", ""])
    wizard(console, target, make_gateway=make)
    assert console.lines.count(setup.SETUP_BAD_URL) == 1 and console.count(setup.ASK_URL) == 2
    assert len(made) == 1
    assert "user:pw" not in console.text and "abc" not in target.read_text(encoding="utf-8")


# ---- 金鑰 ----
def test_odd_keys_are_asked_again(fake, vault, target):
    odd = ["a b", "", "   ", "中文金鑰", "sk-abc def", "k" * 5000]
    console = Console(happy(fake), secrets=[*odd, TEST_KEY])
    wizard(console, target)
    assert console.lines.count(setup.SETUP_KEY_ODD) == len(odd)
    assert len(console.secret_prompts) == len(odd) + 1
    assert vault.data == {(secret.SERVICE, fake.origin): TEST_KEY}
    assert [c[0] for c in vault.calls].count("set") == 1       # 只存了最後那一把
    for text in odd:
        if text.strip():
            assert text not in console.text                    # 打錯的也不會被印出來


def test_a_wrong_key_can_be_typed_again(fake, vault, target):
    wrong = "sk-wrong-key-00000000000000000000"
    answers = [fake.base_url, "y", "r", fake.base_url, "y", "", "", "", ""]
    console = Console(answers, secrets=[wrong, TEST_KEY])
    cfg = wizard(console, target)
    assert setup.FAILED.format(sentence=shared.MESSAGES["auth"]) in console.lines
    assert console.count(setup.SETUP_RETRY) == 1 and console.count(setup.ASK_URL) == 2
    assert wrong not in console.text and TEST_KEY not in console.text
    assert vault.data == {(secret.SERVICE, fake.origin): TEST_KEY}             # 不能用的那一把沒有存
    assert [c[0] for c in vault.calls].count("set") == 1
    assert cfg.chat.model == hd.CHAT_MODEL


def test_a_failed_connection_and_enter_leaves_without_saving(fake, vault, target):
    console = Console([fake.base_url, "y", ""], secrets=["sk-wrong-key-00000000000000000000"])
    with pytest.raises(SystemExit) as got:
        wizard(console, target)
    assert got.value.code == 1
    assert nothing_saved(target, vault)
    assert setup.DONE not in console.lines


@pytest.mark.parametrize("kind", ["server", "html", "redirect", "rate_limit"])
def test_connection_problems_show_the_fixed_sentence(fake, vault, target, kind):
    fake.on_models({"server": fake.error(503, "upstream exploded: SECRET-DETAIL"), "html": fake.html(),
                    "redirect": fake.redirect("http://127.0.0.1:9/elsewhere"), "rate_limit": fake.rate_limit(3)}[kind])
    console = Console([fake.base_url, "y", ""])
    with pytest.raises(SystemExit):
        wizard(console, target)
    assert setup.FAILED.format(sentence=shared.MESSAGES[kind]) in console.lines
    assert "SECRET-DETAIL" not in console.text and "elsewhere" not in console.text
    assert nothing_saved(target, vault)


# ---- 模型清單 ----
def test_claude_models_are_listed_but_cannot_be_chosen(fake, vault, target):
    fake.on_models(fake.models_ok("whisper-main", "claude-sonnet-4", "qwen-chat", "anthropic/claude-opus",
                                  "bge-embed", "Claude-Whisper-Proxy", "llama-3"))
    console = Console([fake.base_url, "y", "", "3", "9", "claude-sonnet-4", "-1", "2", "", ""])
    probes = Probes()
    cfg = wizard(console, target, probes)
    lines = console.lines
    stt_at, chat_at = lines.index(setup.STT_TITLE), lines.index(setup.CHAT_TITLE)
    assert lines[stt_at + 1:stt_at + 3] == [f"  1. whisper-main{setup.SUGGESTED}",
                                            f"     Claude-Whisper-Proxy{setup.CLAUDE_ID}"]
    assert lines[chat_at + 1:chat_at + 7] == [
        f"  0. {setup.CHAT_ZERO}", f"  1. qwen-chat{setup.SUGGESTED}", "  2. llama-3",
        f"     claude-sonnet-4{setup.CLAUDE_ID}", f"     anthropic/claude-opus{setup.CLAUDE_ID}",
        f"     Claude-Whisper-Proxy{setup.CLAUDE_ID}"]
    assert lines.count(setup.PICK_AGAIN) == 4                  # 3、9、打名稱、-1 都不行：Claude 的沒有編號
    assert cfg.chat.model == "llama-3" and cfg.stt.model == "whisper-main"
    assert [c[1].model for c in probes.chat_calls] == ["llama-3"]              # 從頭到尾沒有拿 Claude 的名稱去試
    d = saved(target)
    assert "claude" not in json.dumps([d["stt"], d["chat"], d["gateway"]]).lower()


def test_only_claude_models_for_chat_leaves_only_zero(fake, vault, target):
    fake.on_models(fake.models_ok("whisper-main", "claude-sonnet-4"))
    console = Console([fake.base_url, "y", "", "", "1", "0", ""])
    probes = Probes()
    cfg = wizard(console, target, probes)
    assert console.prompts[3] == setup.PICK                    # 沒有建議的：直接按 Enter 不算選
    assert console.lines.count(setup.PICK_AGAIN) == 2
    assert cfg.chat is None and probes.chat_calls == []
    assert "chat" not in saved(target)


def test_no_speech_looking_model_lists_everything(fake, vault, target):
    fake.on_models(fake.models_ok("model-a", "model-b", "claude-x"))
    console = Console([fake.base_url, "y", "", "2", "1", "", ""])
    cfg = wizard(console, target)
    at = console.lines.index(setup.STT_TITLE)
    assert console.lines[at + 1:at + 4] == ["  1. model-a", "  2. model-b", f"     claude-x{setup.CLAUDE_ID}"]
    assert console.prompts[2] == setup.PICK and console.lines.count(setup.PICK_AGAIN) == 1
    assert (cfg.stt.model, cfg.chat.model) == ("model-b", "model-a")


def test_breeze_is_suggested_over_whisper(fake, vault, target):
    fake.on_models(fake.models_ok("whisper-main", "Breeze-ASR-25", "open-chat", "Qwen-Chat", "qwen-small"))
    console = Console([fake.base_url, "y", "", "", "", ""])
    cfg = wizard(console, target)
    assert f"  2. Breeze-ASR-25{setup.SUGGESTED}" in console.lines and "  1. whisper-main" in console.lines
    assert f"  2. Qwen-Chat{setup.SUGGESTED}" in console.lines and "  3. qwen-small" in console.lines
    assert (cfg.stt.model, cfg.chat.model) == ("Breeze-ASR-25", "Qwen-Chat")


@pytest.mark.parametrize("step", ["404", "not-a-list", "empty"])
def test_no_model_list_leads_to_typed_names(fake, vault, target, step):
    fake.on_models({"404": fake.error(404, "Not Found"), "not-a-list": {"json": {"detail": "no"}},
                    "empty": fake.models_ok() | {"json": {"object": "list", "data": []}}}[step])
    console = Console([fake.base_url, "y", "", "bad\tname", "claude-asr", " whisper-main ",
                       "anthropic.claude-3", "x" * 300, "qwen-chat", "40,000", ""])
    probes = Probes()
    cfg = wizard(console, target, probes)
    assert setup.LIST_NONE in console.lines and setup.STT_TITLE not in console.lines
    assert console.prompts[2:9] == [setup.STT_TYPE] * 4 + [setup.CHAT_TYPE] * 3
    assert console.lines.count(setup.NAME_ODD) == 3            # 空的、中間有 Tab、太長
    assert f"claude-asr{setup.CLAUDE_ID}" in console.lines and f"anthropic.claude-3{setup.CLAUDE_ID}" in console.lines
    assert (cfg.stt.model, cfg.chat.model, cfg.chat.context_tokens) == ("whisper-main", "qwen-chat", 40000)
    assert [c[1].model for c in probes.stt_calls] == ["whisper-main"]
    assert [c[1].model for c in probes.chat_calls] == ["qwen-chat"]


def test_typed_names_and_enter_means_transcript_only(fake, vault, target):
    fake.on_models(fake.error(404))
    console = Console([fake.base_url, "y", "whisper-main", "", ""])
    probes = Probes()
    cfg = wizard(console, target, probes)
    assert cfg.chat is None and "chat" not in saved(target) and probes.chat_calls == []
    assert cfg.public()["chat_model"] == "" and cfg.summary_model == ""


# ---- 這個模型其實是 Claude ----
@pytest.mark.parametrize("how", ["claude", "claude-raise"])
def test_a_model_that_answers_as_claude_is_refused_and_zero_saves_without_chat(fake, vault, target, how):
    console = Console([fake.base_url, "y", "", "", "1", "", "0", ""])
    probes = Probes(chat=[how])
    cfg = wizard(console, target, probes)
    lines = console.lines
    assert lines.count(setup.SETUP_CLAUDE_REPLY) == 1
    assert lines.count(setup.CHAT_TITLE) == 2
    again = len(lines) - 1 - lines[::-1].index(setup.CHAT_TITLE)             # 第二次列出來：那個模型不能選了
    assert lines[again + 1:again + 3] == [f"  0. {setup.CHAT_ZERO}", f"     {hd.CHAT_MODEL}{setup.CLAUDE_ID}"]
    assert lines.count(setup.PICK_AGAIN) == 2                  # 選 1、直接按 Enter 都不行
    assert len(probes.chat_calls) == 1 and probes.chat_calls[0][2].tripped
    assert cfg.chat is None
    d = saved(target)
    assert "chat" not in d and hd.CHAT_MODEL not in target.read_text(encoding="utf-8")
    assert not any(line.startswith("分析：可以用") for line in lines)
    assert d["stt"]["model"] == hd.STT_MODEL                   # 逐字稿照樣可以用


def test_after_a_claude_reply_another_model_can_be_chosen_with_a_new_latch(fake, vault, target):
    fake.on_models(fake.models_ok("whisper-main", "qwen-chat", "open-chat"))
    console = Console([fake.base_url, "y", "", "", "1", "", ""])
    probes = Probes(chat=["claude", CHAT_FOUND])
    cfg = wizard(console, target, probes)
    assert [c[1].model for c in probes.chat_calls] == ["qwen-chat", "open-chat"]
    first, second = probes.chat_calls[0][2], probes.chat_calls[1][2]
    assert first is not second and first.tripped and not second.tripped       # 每個模型用自己的開關
    assert cfg.chat.model == "open-chat"
    lines = console.lines
    again = len(lines) - 1 - lines[::-1].index(setup.CHAT_TITLE)
    assert lines[again + 1:again + 4] == [f"  0. {setup.CHAT_ZERO}", "  1. open-chat", f"     qwen-chat{setup.CLAUDE_ID}"]


def test_claude_reply_with_typed_names(fake, vault, target):
    fake.on_models(fake.error(404))
    console = Console([fake.base_url, "y", "whisper-main", "internal-llm", "internal-llm", "other-llm", "", ""])
    probes = Probes(chat=["claude", CHAT_FOUND])
    cfg = wizard(console, target, probes)
    assert console.lines.count(setup.SETUP_CLAUDE_REPLY) == 1
    assert f"internal-llm{setup.CLAUDE_ID}" in console.lines   # 再打一次同一個名稱：不行
    assert [c[1].model for c in probes.chat_calls] == ["internal-llm", "other-llm"]
    assert cfg.chat.model == "other-llm"


# ---- 測試沒過 ----
def test_a_failing_speech_probe_says_why_and_asks_again(fake, vault, target):
    fake.on_models(fake.models_ok("whisper-main", "breeze-asr-25", "qwen-chat"))
    probes = Probes(stt=[GatewayError("not_found", status=404), GatewayError("bad_request", status=400),
                         RuntimeError(f"verbose_json rejected with key {TEST_KEY}"), {}])
    console = Console([fake.base_url, "y", "", "", "1", "", "1", "", "", "", "", ""])   # 每次不行之後按 Enter：重新選
    cfg = wizard(console, target, probes)
    lines = console.lines
    assert console.count(setup.STT_NEXT) == 3
    assert setup.STT_BAD.format(sentence=shared.MESSAGES["not_found"]) in lines
    assert setup.STT_BAD.format(sentence=shared.MESSAGES["bad_request"]) in lines
    assert "語音辨識：不行：程式出了問題（RuntimeError）" in lines
    assert all("不行：" in line for line in lines if line.startswith("語音辨識：不"))
    assert lines.count(setup.STT_TITLE) == 4                   # 每次不行都重新讓使用者選
    assert [c[1].model for c in probes.stt_calls] == ["breeze-asr-25", "whisper-main", "whisper-main",
                                                      "breeze-asr-25"]
    for word in ("verbose_json", "response_format", "json_schema", "rejected", TEST_KEY):
        assert word not in console.text                        # 不說送法的細節，也不照抄例外的內容
    assert cfg.stt.model == "breeze-asr-25"


def test_a_speech_probe_that_keeps_failing_can_be_left(fake, vault, target):
    """清單上只有一個語音辨識的模型、測試又一直不過：以前只能一直按 Enter 重試同一個，除了 Ctrl+C 沒有別的路。
    現在每次不過都問：重選、自己輸入別的名稱、重新輸入網址和金鑰、離開。"""
    probes = Probes(stt=[GatewayError("not_found", status=404)])                  # 怎麼試都不行
    console = Console([fake.base_url, "y", "", "", "", "q"])
    with pytest.raises(SystemExit) as e:
        wizard(console, target, probes)
    assert e.value.code == 1 and console.done() and nothing_saved(target, vault)
    assert console.count(setup.STT_NEXT) == 2 and len(probes.stt_calls) == 2
    assert console.lines.count(setup.STT_BAD.format(sentence=shared.MESSAGES["not_found"])) == 2
    assert "q 離開" in setup.STT_NEXT and "r 重新輸入網址和金鑰" in setup.STT_NEXT


def test_after_a_failed_speech_probe_another_name_can_be_typed(fake, vault, target):
    probes = Probes(stt=[GatewayError("not_found", status=404), {}])
    console = Console([fake.base_url, "y", "", "Claude-Voice", " bad\tname", "whisper-second", "", "", ""])
    cfg = wizard(console, target, probes)
    assert [c[1].model for c in probes.stt_calls] == [hd.STT_MODEL, "whisper-second"]
    assert cfg.stt.model == "whisper-second" and saved(target)["stt"]["model"] == "whisper-second"
    assert f"Claude-Voice{setup.CLAUDE_ID}" in console.lines and console.lines.count(setup.NAME_ODD) == 1
    assert console.count(setup.STT_NEXT) == 3 and console.lines.count(setup.STT_TITLE) == 1   # 沒有再列一次清單
    assert console.done()


def test_after_a_failed_speech_probe_the_address_and_key_can_be_typed_again(fake, vault, target):
    probes = Probes(stt=[GatewayError("auth", status=401), {}])
    console = Console([fake.base_url, "y", "", "R", fake.base_url, "y", "", "", "", ""], secrets=[TEST_KEY, TEST_KEY])
    cfg = wizard(console, target, probes)
    assert console.count(setup.ASK_URL) == 2 and len(console.secret_prompts) == 2 and console.done()
    assert setup.STT_BAD.format(sentence=shared.MESSAGES["auth"]) in console.lines
    assert cfg.stt.model == hd.STT_MODEL and vault.data == {(secret.SERVICE, fake.origin): TEST_KEY}
    assert [c[0] for c in vault.calls].count("set") == 1


def test_a_failing_chat_probe_says_why_and_asks_again(fake, vault, target):
    probes = Probes(chat=[GatewayError("timeout"), analyzer.Transient("公司的模型服務太久沒有回應"),
                          analyzer.BadOutput("模型的回覆不是要求的格式", "qwen-test", {}),
                          GatewayError("bad_request", status=400, hint="response_format"),
                          shared.DeskRefused("小程式版不做這件事"), ValueError("json_schema detail: zzz-private"),
                          CHAT_FOUND])
    console = Console([fake.base_url, "y", "", *[""] * 7, "", ""])
    cfg = wizard(console, target, probes)
    lines = console.lines
    assert lines.count(setup.CHAT_BAD.format(sentence=shared.MESSAGES["timeout"])) == 2
    assert setup.CHAT_BAD.format(sentence="模型的回覆不是要求的格式") in lines
    assert setup.CHAT_BAD.format(sentence=shared.MESSAGES["bad_request"] + "（參數：response_format）") in lines
    assert setup.CHAT_BAD.format(sentence="小程式版不做這件事") in lines
    assert "分析：不行：程式出了問題（ValueError）" in lines
    assert "json_schema" not in console.text
    assert "zzz-private" not in console.text
    assert setup.SETUP_CLAUDE_REPLY not in lines               # 一般的失敗不會被說成 Claude
    assert lines.count(setup.CHAT_TITLE) == 7 and len(probes.chat_calls) == 7
    assert lines.count(f"  1. {hd.CHAT_MODEL}{setup.SUGGESTED}") == 7      # 失敗的模型還是可以再選
    assert cfg.chat.model == hd.CHAT_MODEL


def test_chat_fails_and_user_goes_on_without_it(fake, vault, target):
    console = Console([fake.base_url, "y", "", "", "0", ""])
    cfg = wizard(console, target, Probes(chat=[GatewayError("server", status=500)]))
    assert cfg.chat is None and setup.CHAT_BAD.format(sentence=shared.MESSAGES["server"]) in console.lines
    assert target.is_file() and vault.data == {(secret.SERVICE, fake.origin): TEST_KEY}


# ---- 一次能讀多少 ----
def test_context_from_the_model_list_is_not_asked(fake, vault, target):
    fake.on_models(fake.models_ok("whisper-main", {"id": "qwen-chat", "max_model_len": 131072}))
    console = Console([fake.base_url, "y", "", "", ""])
    cfg = wizard(console, target)
    assert cfg.chat.context_tokens == 131072 and setup.SETUP_ASK_CONTEXT not in console.prompts
    assert not any(line.startswith("提醒：這個模型一次能讀的內容不多") for line in console.lines)


@pytest.mark.parametrize("typed, want, short", [
    ([""], 32000, True), (["40000"], 40000, True), ([" 40,000 "], 40000, True), (["64_000"], 64000, False),
    (["200000"], 200000, False), (["abc", "３２０００", "-5", "3.2e4", "48000"], 48000, True),
    (["99999999999"], config.MAX_CONTEXT, False), (["24000"], 24000, True),
])
def test_context_typed_or_default(fake, vault, target, typed, want, short):
    console = Console([fake.base_url, "y", "", "", *typed, ""])
    cfg = wizard(console, target)
    assert cfg.chat.context_tokens == want == saved(target)["chat"]["context_tokens"]
    assert console.count(setup.SETUP_ASK_CONTEXT) == len(typed)
    assert console.lines.count(setup.SETUP_CONTEXT_ODD) == len(typed) - 1
    minutes, ask_minutes = (cfg.summary_input_limit - 2500) // 280, cfg.ask_chars // 280
    assert (setup.SETUP_SHORT_CONTEXT.format(minutes=minutes, ask_minutes=ask_minutes) in console.lines) is short
    assert minutes >= 17                                       # 最小的模型也還有十幾分鐘
    assert ask_minutes >= 31                                   # 提問最少也讀得到最近半小時


def test_short_context_minutes_for_the_smallest_thinking_model(fake, vault, target):
    console = Console([fake.base_url, "y", "", "", "24000", ""])
    cfg = wizard(console, target, Probes(chat=[{**CHAT_FOUND, "thinks": True}]))
    assert (cfg.summary_out_tokens, cfg.summary_input_limit) == (6000, 7307)
    assert setup.SETUP_SHORT_CONTEXT.format(minutes=17, ask_minutes=22) in console.lines
    assert cfg.ask_chars == 6276


def test_context_too_small_cannot_be_used(fake, vault, target):
    fake.on_models(fake.models_ok("whisper-main", {"id": "qwen-short", "max_model_len": 8192}, "open-chat"))
    console = Console([fake.base_url, "y", "", "", "2", "8000", "2", "", ""])
    cfg = wizard(console, target)
    assert console.lines.count(setup.SETUP_CONTEXT_SMALL.format(n=24000)) == 2      # 清單說的太小、自己打的也太小
    assert cfg.chat == ChatConfig(model="open-chat", context_tokens=32000)
    assert "qwen-short" not in target.read_text(encoding="utf-8")


def test_context_too_small_and_zero(fake, vault, target):
    console = Console([fake.base_url, "y", "", "", "100", "0", ""])
    cfg = wizard(console, target)
    assert cfg.chat is None and "chat" not in saved(target)


def test_dev_config_in_the_project_folder_does_not_share_the_home_data_folder(fake, vault, tmp_path, monkeypatch):
    """開發時設定檔可能就放在專案資料夾裡（.gitignore 也替它留了位置）。那裡的 data 是家用版放會議的資料夾：
    小程式版試開的會議不能編進家用的會議清單。預設的位置不會撞到；硬要指定那個資料夾也不收。"""
    project = tmp_path / "project"                             # 假裝是專案資料夾
    monkeypatch.setattr(config, "HOME_DATA", project / "data")
    env_path = project / "desk.json"
    monkeypatch.setenv(config.ENV, str(env_path))
    cfg = wizard(Console(happy(fake)), None, dev=True)         # 資料夾那一題直接按 Enter
    assert cfg.data_dir == project / "desk-data"
    assert not config.inside(str(cfg.data_dir), str(config.HOME_DATA))

    good = tmp_path / "elsewhere"
    console = Console([*happy(fake)[:-1], str(project / "data"), str(project / "DATA" / "sub"), str(good)])
    cfg = wizard(console, None, dev=True)
    assert console.lines.count(setup.SETUP_HOME_DATA) == 2 and cfg.data_dir == good
    assert not (project / "data").exists()


def test_home_data_folder_is_refused_without_dev_too(fake, vault, target, tmp_path, monkeypatch):
    home = tmp_path / "repo" / "data"
    monkeypatch.setattr(config, "HOME_DATA", home)
    good = tmp_path / "meetings"
    console = Console([*happy(fake)[:-1], str(home), str(good)])
    cfg = wizard(console, target)
    assert console.lines.count(setup.SETUP_HOME_DATA) == 1 and cfg.data_dir == good
    assert setup.SETUP_HOME_DATA == "這個資料夾是家用版放會議資料的地方，小程式版的會議要另外放。請選別的位置。"


# ---- 資料放哪裡 ----
@pytest.mark.parametrize("var", ["OneDrive", "OneDriveConsumer", "OneDriveCommercial"])
def test_onedrive_folder_is_refused(fake, vault, target, tmp_path, monkeypatch, var):
    for name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        monkeypatch.delenv(name, raising=False)
    cloud = tmp_path / "OneDrive - Company"
    monkeypatch.setenv(var, str(cloud))
    good = tmp_path / "meetings"
    console = Console([fake.base_url, "y", "", "", "", str(cloud / "meetings"), str(cloud), "meetings", f'"{good}"'])
    cfg = wizard(console, target)
    assert console.lines.count(setup.SETUP_ONEDRIVE) == 2
    assert console.lines.count(setup.SETUP_BAD_DIR) == 1       # 不是完整的路徑
    assert cfg.data_dir == good and Path(saved(target)["data_dir"]) == good
    assert not cloud.exists() and not good.exists()            # 只是記下來，還沒建


def test_default_data_folder_inside_onedrive_is_refused_too(fake, vault, tmp_path, monkeypatch):
    cloud = tmp_path / "OneDrive"
    monkeypatch.setenv("OneDrive", str(cloud))
    target = cloud / "Documents" / "desk.json"                # 設定檔放在 OneDrive 裡：預設的資料夾也會在裡面
    good = tmp_path / "local" / "meetings"
    console = Console([fake.base_url, "y", "", "", "", "", str(good)])
    cfg = wizard(console, target)
    assert console.lines.count(setup.SETUP_ONEDRIVE) == 1 and cfg.data_dir == good


def test_chosen_data_folder_is_saved(fake, vault, target, tmp_path):
    where = tmp_path / "會議 資料"
    cfg = wizard(Console([fake.base_url, "y", "", "", "", f"  {where}  "]), target)
    assert cfg.data_dir == where
    assert saved(target)["data_dir"] == where.as_posix()       # 存成正斜線：JSON 裡不用跳脫


# ---- 存檔失敗 ----
def test_config_write_failure_takes_the_key_back(fake, vault, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("這是檔案，不是資料夾", encoding="utf-8")
    target = blocker / "desk.json"                            # 上一層是檔案：建不了資料夾
    console = Console(happy(fake))
    with pytest.raises(SystemExit) as got:
        wizard(console, target)
    assert got.value.code == 1
    assert vault.data == {}                                    # 剛存的金鑰收回了
    assert [c[0] for c in vault.calls if c[0] != "get"] == ["set", "delete"]
    failed = [line for line in console.lines if line.startswith("存檔失敗（")]
    assert len(failed) == 1 and failed[0].endswith(f"請確認這個資料夾可以寫入：{blocker}")
    assert "Error）" in failed[0] and "什麼都沒有存" in failed[0]
    assert setup.DONE not in console.lines and TEST_KEY not in console.text
    assert blocker.read_text(encoding="utf-8") == "這是檔案，不是資料夾"


def test_config_replace_failure_leaves_no_file_and_no_key(fake, vault, target, monkeypatch):
    def refuse(src, dst, **kw):
        raise PermissionError(13, f"denied {TEST_KEY}")
    monkeypatch.setattr(os, "replace", refuse)
    console = Console(happy(fake))
    with pytest.raises(SystemExit) as got:
        wizard(console, target)
    assert got.value.code == 1 and vault.data == {}
    assert setup.SETUP_SAVE_FAILED.format(reason="PermissionError", dir=target.parent) in console.lines
    assert list(target.parent.iterdir()) == []                 # 沒有設定檔，也沒有暫存檔
    assert TEST_KEY not in console.text


def test_failure_on_a_re_run_puts_the_old_key_back(fake, vault, target, monkeypatch):
    old, new = "sk-old-key-000000000000000000000000", "sk-new-key-111111111111111111111111"
    vault.data[(secret.SERVICE, fake.origin)] = old
    monkeypatch.setattr(config, "save", lambda d, path: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(fake, "key", new)                      # 模型服務這邊也換成新的金鑰
    console = Console(happy(fake), secrets=[new])
    with pytest.raises(SystemExit):
        wizard(console, target)
    assert vault.data == {(secret.SERVICE, fake.origin): old}  # 新的收回，原本的放回去
    assert setup.SETUP_SAVE_FAILED.format(reason="OSError", dir=target.parent) in console.lines
    assert old not in console.text and new not in console.text and not target.exists()


def test_failure_with_a_kept_key_does_not_touch_the_stored_key(fake, vault, target, monkeypatch):
    vault.data[(secret.SERVICE, fake.origin)] = TEST_KEY
    monkeypatch.setattr(config, "save", lambda d, path: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(SystemExit):
        wizard(Console(happy(fake), secrets=[""]), target)
    assert vault.data == {(secret.SERVICE, fake.origin): TEST_KEY}
    assert all(c[0] == "get" for c in vault.calls)


def test_credential_manager_failure_writes_no_config(fake, target, monkeypatch):
    class ReadOnlyVault(hd.FakeVault):
        def set_password(self, service, username, password):
            self.calls.append(("set", service, username))
            raise OSError(f"cannot store {password}")
    vault = hd.use_vault(monkeypatch, ReadOnlyVault())
    console = Console(happy(fake))
    with pytest.raises(SystemExit) as got:
        wizard(console, target)
    assert got.value.code == 1 and not target.exists() and not target.parent.exists() and vault.data == {}
    failed = [line for line in console.lines if line.startswith("存檔失敗（")]
    assert len(failed) == 1 and "Windows 認證管理員存不進去" in failed[0]
    assert TEST_KEY not in console.text


def test_an_unexpected_error_while_saving_still_takes_the_key_back(fake, vault, target, monkeypatch):
    monkeypatch.setattr(config, "save", lambda d, path: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):                      # 剛好在寫檔的時候按了 Ctrl+C
        wizard(Console(happy(fake)), target)
    assert vault.data == {} and not target.exists()


# ---- 家裡的電腦 ----
@pytest.mark.parametrize("status", [{"configured": True, "source": "env", "host": "api.anthropic.com"},
                                    {"configured": True, "source": "credential-manager", "host": ""}])
def test_home_pc_is_refused_before_anything_is_asked(fake, vault, target, status):
    console, made = Console([]), []
    with pytest.raises(SystemExit) as got:
        wizard(console, target, home_key=lambda: status, make_gateway=lambda *a: made.append(a))
    assert got.value.code == 78 == setup.EXIT_CONFIG
    assert console.lines[-1] == setup.SETUP_HOME_PC
    assert console.prompts == [] and console.secret_prompts == [] and made == []
    assert vault.calls == [] and fake.requests == []
    assert not target.exists() and not target.parent.exists()
    assert not config.present()


def test_without_home_key_the_default_check_is_the_fenced_one(fake, vault, target, no_real_side_effects):
    console = Console(happy(fake))
    with pytest.raises(AssertionError, match="讀這台電腦真的 Claude 金鑰狀態"):
        setup.run(ask=console.ask, ask_secret=console.ask_secret, out=console.out, path=target)
    assert no_real_side_effects == ["讀這台電腦真的 Claude 金鑰狀態"]         # 撞到圍欄：預設真的會去看這台電腦
    no_real_side_effects.clear()
    assert console.prompts == [] and nothing_saved(target, vault) and fake.requests == []
    assert vault.calls == []


def test_the_real_home_key_check_is_the_one_claude_py_uses():
    real = setup._home_key_status.__wrapped__                 # 圍欄記著原本的函式；只看，不呼叫
    assert "claude" in real.__code__.co_names and "key_status" in real.__code__.co_names


# ---- --dev ----
def test_dev_needs_the_env_var(fake, vault, target, monkeypatch):
    for value in (None, "", "relative/desk.json", str(config.DEFAULT_DIR / "desk.json"),
                  str(config.DEFAULT_DIR / "sub" / ".." / "desk.json")):
        if value is None:
            monkeypatch.delenv(config.ENV, raising=False)
        else:
            monkeypatch.setenv(config.ENV, value)
        console = Console([])
        with pytest.raises(SystemExit) as got:
            wizard(console, None, dev=True)
        assert got.value.code == 78 and console.lines[-1] == setup.SETUP_DEV_ENV
        assert console.prompts == [] and vault.calls == []
    assert not config.DEFAULT_DIR.exists()


def test_dev_writes_only_to_the_env_path(fake, vault, tmp_path, monkeypatch):
    env_path = tmp_path / "dev" / "desk-dev.json"
    monkeypatch.setenv(config.ENV, str(env_path))
    home = []

    def home_key():
        home.append(1)
        return {"configured": True}
    console = Console(happy(fake))
    cfg = wizard(console, None, home_key=home_key, dev=True)   # 家裡的電腦也可以：--dev 就是為了這個
    assert home == [] and setup.SETUP_HOME_PC not in console.lines
    assert cfg.path == env_path and env_path.is_file()
    # 預設的資料夾也跟著那個檔，不是平常的位置；名字是 desk-data，不是 data（見下一個測試）
    assert cfg.data_dir == env_path.parent / "desk-data"
    assert setup.DATA_WHERE.format(folder=env_path.parent / "desk-data") in console.lines
    assert not config.DEFAULT_DIR.exists()                     # 平常放設定的資料夾連建都沒建
    assert sorted(p.name for p in env_path.parent.iterdir()) == ["desk-dev.json"]
    assert config.load() == cfg                                # 環境變數還在的時候，讀到的就是這一份


def test_dev_refuses_a_different_path(fake, vault, tmp_path, monkeypatch):
    env_path = tmp_path / "dev" / "desk.json"
    monkeypatch.setenv(config.ENV, str(env_path))
    with pytest.raises(ValueError):
        wizard(Console([]), tmp_path / "elsewhere" / "desk.json", dev=True)
    cfg = wizard(Console(happy(fake)), env_path, dev=True)     # 一樣的路徑可以
    assert cfg.path == env_path and not (tmp_path / "elsewhere").exists()


def test_without_dev_and_without_path_the_target_is_the_usual_place(fake, vault):
    cfg = wizard(Console(happy(fake)), None)                   # conftest 已經把平常的位置換成暫存資料夾
    assert cfg.path == config.DEFAULT_DIR / "desk.json" == config.config_path()
    assert cfg.data_dir == config.DEFAULT_DIR / "data"
    assert config.present() and config.marker() == "folder"    # 設定好之後這台電腦就是小程式版


# ---- 再設定一次 ----
def test_re_run_keeps_the_stored_key_on_enter(fake, vault, target):
    first = wizard(Console(happy(fake)), target)
    sets = [c for c in vault.calls if c[0] == "set"]
    fake.reset()
    fake.on_models(fake.models_ok("whisper-test", "qwen-test", "open-chat"))
    console = Console([fake.base_url, "y", "", "2", "50000", ""], secrets=["  \r\n"])
    second = wizard(console, target)
    assert setup.KEY_PASTE + setup.KEY_STORED in console.lines and setup.KEY_KEPT in console.lines
    assert not any(line.startswith("收到了（共") for line in console.lines)
    assert [c for c in vault.calls if c[0] == "set"] == sets   # 沒有再存一次
    assert vault.data == {(secret.SERVICE, fake.origin): TEST_KEY}
    assert fake.saw_key()                                      # 沿用的那一把真的拿去連了
    assert first.chat.model == hd.CHAT_MODEL and second.chat == ChatConfig(model="open-chat", context_tokens=50000)
    assert config.load(target) == second and TEST_KEY not in console.text


def test_re_run_with_a_new_key_replaces_it(fake, vault, target, monkeypatch):
    wizard(Console(happy(fake)), target)
    monkeypatch.setattr(fake, "key", "sk-rotated-key-222222222222222222222")
    console = Console(happy(fake), secrets=["sk-rotated-key-222222222222222222222"])
    wizard(console, target)
    assert setup.KEY_KEPT not in console.lines
    assert vault.data == {(secret.SERVICE, fake.origin): "sk-rotated-key-222222222222222222222"}
    assert "sk-rotated" not in console.text


def test_a_key_stored_for_another_address_is_not_offered(fake, vault, target):
    vault.data[(secret.SERVICE, "https://old.example.internal")] = "sk-old-address-key-3333333333333333"
    console = Console(happy(fake), secrets=["", TEST_KEY])
    wizard(console, target)
    assert setup.KEY_PASTE in console.lines and setup.KEY_KEPT not in console.lines
    assert console.lines.count(setup.SETUP_KEY_ODD) == 1       # 這個位址沒有存過：直接按 Enter 不行
    assert vault.data == {(secret.SERVICE, "https://old.example.internal"): "sk-old-address-key-3333333333333333",
                          (secret.SERVICE, fake.origin): TEST_KEY}
    assert not any(r["headers"].get("authorization", "").endswith("3333") for r in fake.requests)


def test_a_stored_value_that_is_not_a_key_is_not_offered(fake, vault, target):
    vault.data[(secret.SERVICE, fake.origin)] = "sk bad key"
    console = Console(happy(fake), secrets=["", TEST_KEY])
    wizard(console, target)
    assert setup.KEY_KEPT not in console.lines and console.lines.count(setup.SETUP_KEY_ODD) == 1
    assert vault.data == {(secret.SERVICE, fake.origin): TEST_KEY}


# ---- 沒傳進來的東西用哪一個 ----
def test_defaults_are_the_real_gateway_and_the_real_probes(fake, vault, target, monkeypatch):
    """make_gateway、probe_stt、probe_chat 不給的時候：gateway.from_parts、stt.probe、chat.probe，而且用到才匯入。
    辨識和分析那兩個模組這裡換成替身（它們自己的測試在別的檔）。"""
    import meeting_tool.desk as desk_pkg
    probes = Probes()
    for name, fn in (("stt", probes.stt), ("chat", probes.chat)):
        module = types.ModuleType(f"meeting_tool.desk.{name}")
        module.probe = fn
        monkeypatch.setitem(sys.modules, f"meeting_tool.desk.{name}", module)
        monkeypatch.setattr(desk_pkg, name, module, raising=False)
    console = Console(happy(fake))
    cfg = setup.run(ask=console.ask, ask_secret=console.ask_secret, out=console.out, home_key=hd.no_home_key, path=target)
    assert cfg == config.load(target) and fake.paths() == ["/v1/models"]
    (gw, stt_cfg), = probes.stt_calls
    assert isinstance(gw, gateway.Gateway) and gw.base_url == fake.base_url and stt_cfg.model == hd.STT_MODEL
    assert probes.chat_calls[0][0] is gw and isinstance(probes.chat_calls[0][2], ClaudeLatch)


def test_importing_the_wizard_loads_nothing_heavy(tmp_path):
    code = ("import sys\n"
            "from meeting_tool.desk import setup\n"
            "heavy = ('httpx', 'keyring', 'anthropic', 'numpy', 'onnxruntime', 'meeting_tool.claude',\n"
            "         'meeting_tool.desk.gateway', 'meeting_tool.desk.stt', 'meeting_tool.desk.chat')\n"
            "print([m for m in heavy if m in sys.modules])\n")
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in ("MEETING_TOOL_DESK", "MEETING_TOOL_SERVER", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL")}
    env.update({"PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8", "LOCALAPPDATA": str(tmp_path / "local")})
    done = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=str(ROOT), env=env, capture_output=True,
                          text=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "[]"
    assert not (tmp_path / "local").exists()                   # 匯入不會建任何資料夾


# ---- 設定精靈的句子 ----
def test_fixed_strings():
    assert setup.SETUP_HOME_PC == ("這台電腦已經設定了 Claude 的金鑰，看起來是家裡的電腦。"
                                   "公司小程式版只在公司的會議電腦上設定，這裡不會存任何東西。")
    assert setup.SETUP_KEY_ODD == "這看起來不像金鑰（是空的、太長，或裡面有空白或中文字）。請再貼一次。"
    assert setup.SETUP_CLAUDE_HOST == "這個網址是 Anthropic（Claude）的。小程式版只連公司自己的模型服務，請換成 IT 給的網址。"
    assert setup.SETUP_CLAUDE_REPLY == ("這個模型名稱在公司的模型服務上其實是 Claude 在回答，小程式版不會用它。"
                                        "請選別的模型，或選 0 先不用。")
    assert setup.SETUP_ONEDRIVE == "這個資料夾在 OneDrive 裡，會議資料會被同步到雲端。請選別的位置。"
    assert setup.SETUP_SAVE_FAILED == "存檔失敗（{reason}），什麼都沒有存。請確認這個資料夾可以寫入：{dir}"
    assert setup.SETUP_ASK_CONTEXT == "這個模型一次最多能讀多少 token？不知道就直接按 Enter（用 32000）："
    assert setup.DEFAULT_CONTEXT == 32000 and setup.EXIT_CONFIG == 78
    assert setup.FAILED == "不行：{sentence}" and setup.STT_BAD.endswith(setup.FAILED) and setup.CHAT_BAD.endswith(setup.FAILED)


def test_a_name_that_only_looks_like_claude_is_not_called_claude(fake, vault, target):
    """清單上名稱剛好有 opus 的別家模型也不能選（規則寧可多擋），但畫面上寫的是「名稱看起來是」，不是「這是 Claude」。"""
    assert setup.CLAUDE_ID == "（不能選：名稱看起來是 Claude 的模型，小程式版不會用）"
    fake.on_models(fake.models_ok("whisper-main", "whisper-opus", "qwen-chat"))
    console = Console(happy(fake))
    wizard(console, target)
    assert f"     whisper-opus{setup.CLAUDE_ID}" in console.lines
    assert not any("這是 Claude" in line for line in console.lines)


def test_done_and_the_short_context_reminder_say_things_that_are_true():
    assert setup.DONE == "設定完成。之後要改：在會議助手的資料夾開終端機，執行 .\\desk-start.cmd --setup"
    assert setup.SETUP_SHORT_CONTEXT.format(minutes=44, ask_minutes=43) == (
        "提醒：這個模型一次能讀的內容不多。會議超過大約 44 分鐘時，會後摘要可能做不出來（程式會直接告訴你，不會亂做）。"
        "會議中提問時，只會讀最近大約 43 分鐘的逐字稿（回答下面會寫是從哪裡開始讀的）。")
