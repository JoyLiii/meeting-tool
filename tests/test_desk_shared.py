"""公司小程式版各模組共用的東西：meeting_tool/desk/shared.py，還有測試共用的假物件 tests/helpers/desk.py。

不連網、不碰認證管理員：這裡的東西都只用標準函式庫。
"""
import ast
import copy
import dataclasses
import json
import logging
import pickle
import subprocess
import sys
import threading
import traceback
from pathlib import Path

import pytest

from meeting_tool.desk import shared
from meeting_tool.desk.shared import (CLAUDE_REPLY, CLAUDE_SAID, CLAUDE_STOPPED, SETUP_CMD, SETUP_HOW, HINTS, KINDS, MESSAGES, THINK_RESERVE, TRANSIENT, ChatConfig, ClaudeLatch,
                                      DeskRefused, GatewayError, Reply, SttConfig, looks_like_claude)

from helpers import desk as hd
from helpers.desk import TEST_KEY, FakeVault, StubGateway

ROOT = Path(__file__).resolve().parent.parent
DESK = ROOT / "meeting_tool" / "desk"

# 這幾句一個字都不能變（面板、主控台、匯出都直接顯示）
SENTENCES = {
    "timeout": "公司的模型服務太久沒有回應",
    "network": "連不上公司的模型服務（請確認這台電腦連著公司網路）",
    "cert": "公司模型服務的安全憑證這台電腦不認得（請找 IT）",
    "redirect": "公司的模型服務要把連線轉到別的網址，為了安全沒有跟過去（請確認網址）",
    "auth": "公司的模型服務不接受這把金鑰（可能打錯、過期或沒有權限）",
    "not_found": "公司的模型服務找不到這個功能或模型（請確認網址和模型名稱）",
    "too_large": "這段內容太大，公司的模型服務不收",
    "rate_limit": "公司的模型服務說用得太頻繁，請稍後再試",
    "bad_request": "公司的模型服務不接受這個請求的格式",
    "server": "公司的模型服務自己出錯了",
    "html": "回來的是網頁，不是模型服務的回覆（網址可能不對，或要先登入公司網路）",
    "bad_json": "模型服務回覆的格式看不懂",
    "blocked": "這個請求不是送往設定的模型服務，已擋下",
}


# ---- 錯誤與回覆 ----
def test_kinds_and_sentences_are_the_spec_table():
    assert KINDS == ("timeout", "network", "cert", "redirect", "auth", "not_found", "too_large",
                     "rate_limit", "bad_request", "server", "html", "bad_json", "blocked")
    assert TRANSIENT == frozenset({"timeout", "network", "rate_limit", "server"})
    assert MESSAGES == SENTENCES and list(MESSAGES) == list(KINDS)
    assert HINTS == ("context", "response_format", "json_schema", "prompt", "language", "temperature",
                     "chat_template_kwargs", "enable_thinking", "reasoning_effort", "max_completion_tokens", "max_tokens",
                     "content-type")
    assert THINK_RESERVE == 4000


@pytest.mark.parametrize("kind", KINDS)
def test_gateway_error_is_a_fixed_sentence(kind):
    e = GatewayError(kind, status=418, retry_after=3, hint="prompt")
    want = SENTENCES[kind] + ("（參數：prompt）" if kind == "bad_request" else "")
    assert str(e) == want and e.args == (want,)
    assert e.plain is True and GatewayError.plain is True
    assert e.kind == kind and e.status == 418 and e.hint == "prompt" and e.retry_after == 3.0
    assert e.transient is (kind in ("timeout", "network", "rate_limit", "server"))
    assert e.__cause__ is None and e.__suppress_context__ is True
    assert isinstance(e, Exception) and repr(e) == f"GatewayError({want!r})"


def test_gateway_error_defaults_and_bad_kind():
    e = GatewayError("server")
    assert (e.status, e.retry_after, e.hint) == (None, None, "")
    assert str(GatewayError("bad_request")) == "公司的模型服務不接受這個請求的格式"
    with pytest.raises(ValueError):
        GatewayError("teapot")
    with pytest.raises(TypeError):
        GatewayError("server", 500)   # 其他欄位只能用名稱給


@pytest.mark.parametrize("hint", HINTS)
def test_every_known_hint_is_shown_for_bad_request(hint):
    e = GatewayError("bad_request", status=400, hint=hint)
    assert e.hint == hint and str(e) == f"公司的模型服務不接受這個請求的格式（參數：{hint}）"


@pytest.mark.parametrize("hint", ["", None, "Prompt", "foo", 7, f"invalid api key {TEST_KEY}",
                                  "我們在會議裡說了機密的事 response_format"])
def test_anything_else_given_as_hint_is_dropped(hint):
    """hint 會顯示給使用者：只收固定的那幾個詞，回覆的內容（可能含金鑰、逐字稿）不會從這裡漏出來。"""
    e = GatewayError("bad_request", status=400, hint=hint)
    assert e.hint == "" and str(e) == "公司的模型服務不接受這個請求的格式"
    assert TEST_KEY not in str(e) + repr(e) + repr(e.args) and "機密" not in str(e)


@pytest.mark.parametrize("given, want", [(None, None), (7, 7.0), (0, 0.0), ("3.5", 3.5), (0.05, 0.05), (60, 60.0),
                                         (61, 60.0), (10 ** 9, 60.0), (-5, 0.0), ("soon", None), (float("nan"), None),
                                         (float("inf"), None), (True, None), ([], None)])
def test_retry_after_is_seconds_capped_at_sixty(given, want):
    assert GatewayError("rate_limit", status=429, retry_after=given).retry_after == want


def test_gateway_error_never_shows_what_it_was_made_from(caplog):
    """從別的例外轉過來：traceback 和記錄裡都不會有原本那個例外的文字（裡面可能有標頭的值，也就是金鑰）。"""
    leak = f"Illegal header value b'Bearer {TEST_KEY} '"
    for explicit in (True, False):
        try:
            try:
                raise RuntimeError(leak)
            except RuntimeError:
                if explicit:
                    raise GatewayError("network") from None
                raise GatewayError("network")   # 忘了寫 from None：照樣不顯示前一個例外
        except GatewayError as e:
            assert e.__cause__ is None and e.__suppress_context__ is True
            text = "".join(traceback.format_exception(e))
            assert TEST_KEY not in text and "RuntimeError" not in text and "During handling" not in text
            with caplog.at_level(logging.DEBUG):
                logging.getLogger("meeting_tool.desk.test").exception("辨識失敗")
    assert len(caplog.records) == 2
    for rec in caplog.records:
        assert rec.exc_info is not None
        shown = logging.Formatter().format(rec)
        assert "GatewayError" in shown and TEST_KEY not in shown and "RuntimeError" not in shown


def test_gateway_error_survives_copy_and_pickle():
    e = GatewayError("bad_request", status=422, retry_after=9, hint="language")
    for other in (copy.copy(e), copy.deepcopy(e), pickle.loads(pickle.dumps(e))):
        assert other is not e and type(other) is GatewayError
        assert (other.kind, other.status, other.retry_after, other.hint, str(other)) == (
            "bad_request", 422, 9.0, "language", str(e))
        assert other.__suppress_context__ is True


def test_reply_and_config_shapes():
    r = Reply(status=200, content_type="application/json", text="{}", json={}, ms=12)
    assert [f.name for f in dataclasses.fields(Reply)] == ["status", "content_type", "text", "json", "ms"]
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.status = 500
    s = SttConfig(model="whisper")
    assert dataclasses.asdict(s) == {"model": "whisper", "response_format": "verbose_json", "mime": "audio/wav",
                                     "send_language": True, "send_prompt": True, "timeout_sec": 20.0}
    c = ChatConfig(model="qwen-main", context_tokens=32000)
    assert dataclasses.asdict(c) == {"model": "qwen-main", "context_tokens": 32000, "summary_model": "",
                                     "json_mode": "json_schema", "thinking_off": "chat_template_kwargs", "thinks": False,
                                     "timeout_sec": 60.0}
    for obj in (s, c):
        with pytest.raises(dataclasses.FrozenInstanceError):
            obj.model = "x"
    with pytest.raises(TypeError):
        ChatConfig(model="qwen-main")          # context_tokens 一定要給
    with pytest.raises(TypeError):
        SttConfig()
    assert dataclasses.replace(s, send_prompt=False).send_prompt is False and s.send_prompt is True


# ---- Claude 的規則 ----
@pytest.mark.parametrize("text, want", [
    ("claude-3", True), ("Claude", True), ("CLAUDE-OPUS-5-5", True), ("anthropic/some-model", True),
    ("api.ANTHROPIC.com", True), ("company-claude-proxy", True), ("bedrock.anthropic.claude-v2", True),
    ("qwen-chat", False), ("whisper", False), ("breeze-asr-25", False), ("", False), ("clau de", False),
    ("anthropi", False), (None, False), (3, False),
    # 看起來一樣的寫法：全形字、上標、夾著看不到的字元、疊在字上的符號
    ("ｃｌａｕｄｅ", True), ("ＣＬＡＵＤＥ－３", True), ("ⓒⓛⓐⓤⓓⓔ", True), ("c\u200blaude", True), ("cl\x00aude", True),
    ("cla\u00adude", True), ("c\u0336laude", True), ("ａｎｔｈｒｏｐｉｃ", True), ("clau\u2060de\ufeff", True),
    # Claude 各系列的名字：獨立的一個詞才算
    ("sonnet-4", True), ("opus", True), ("Haiku", True), ("vertex/opus-4.1", True), ("my_sonnet", True),
    ("opus4", True), ("big haiku", True), ("ｓｏｎｎｅｔ", True),
    ("octopus", False), ("opusmt", False), ("sonnets", False), ("haikunator", False), ("qwen-opusculum", False),
    ("magnumopus", False), ("corpus", False),
    # 帶重音之類符號的字母：先拆成「字母＋符號」再把符號拿掉（事先合成一個字的寫法也一樣）
    ("cla\u0301ude", True), ("c\u0301laude", True), ("clau\u0308de", True), ("cl\u00e1ude", True), ("o\u0300pus", True),
    ("\u00f2pus-4", True), ("s\u00f6nnet", True),
    # 前面緊接著數字的系列名稱也算（3.5sonnet、v2opus）；前面是別的英文字母才不算
    ("3.5sonnet", True), ("v2opus", True), ("4haiku", True),
    (["claude"], False), ({"id": "claude"}, False),          # 不是文字的不算（回覆裡的這種欄位由 chat.py 先轉成文字）
])
def test_looks_like_claude(text, want):
    assert looks_like_claude(text) is want


def test_claude_reply_text_and_desk_refused():
    assert SETUP_CMD == ".\\desk-start.cmd --setup"
    assert SETUP_HOW == "在會議助手的資料夾開終端機，執行 .\\desk-start.cmd --setup"
    assert CLAUDE_REPLY == ("公司的模型服務回報這次是 Claude 回答的，已停止使用這個模型。"
                            "要換模型請重新設定：在會議助手的資料夾開終端機，執行 .\\desk-start.cmd --setup")
    # 開關扳下之後被擋住的（沒有送出去）是另一句，而且不含「這次是 Claude 回答的」那一段：
    # 會議資料靠那一段分辨哪一次真的到了 Claude（dest.said_claude）
    assert CLAUDE_STOPPED == ("這個模型已經停用，這次沒有送出（公司的模型服務先前回報過是 Claude 回答的）。"
                              "要換模型請重新設定：在會議助手的資料夾開終端機，執行 .\\desk-start.cmd --setup")
    assert CLAUDE_SAID == "公司的模型服務回報這次是 Claude 回答的"
    assert CLAUDE_REPLY.startswith(CLAUDE_SAID) and CLAUDE_SAID not in CLAUDE_STOPPED
    e = DeskRefused(CLAUDE_REPLY)
    assert isinstance(e, RuntimeError) and e.plain is True and str(e) == CLAUDE_REPLY
    assert not isinstance(e, GatewayError)


def test_latch_trips_once_and_logs_once(caplog):
    a, b = ClaudeLatch(), ClaudeLatch()
    assert a.tripped is False and b.tripped is False
    with caplog.at_level(logging.DEBUG):
        a.trip()
        a.trip()
        a.trip()
    assert a.tripped is True and b.tripped is False          # 每個開關各管各的（設定精靈每個模型用一個新的）
    got = [(r.name, r.levelno, r.getMessage()) for r in caplog.records]
    assert got == [("meeting_tool.desk", logging.WARNING, CLAUDE_REPLY)]
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        b.trip()
    assert b.tripped is True and len(caplog.records) == 1


def test_latch_tells_whoever_listens_once_and_survives_a_listener_that_fails(caplog):
    """第一次扳下來時呼叫 on_trip 一次（desk.app 接到面板的提醒）；它丟例外也不影響開關，例外不會傳給呼叫的人。"""
    latch, told = ClaudeLatch(), []
    latch.on_trip = lambda: told.append("說了")
    latch.trip()
    latch.trip()
    assert latch.tripped and told == ["說了"]

    def broken():
        raise RuntimeError("面板關了")
    other = ClaudeLatch()
    other.on_trip = broken
    with caplog.at_level(logging.ERROR, logger="meeting_tool.desk"):
        other.trip()
    assert other.tripped
    assert ClaudeLatch().on_trip is None                     # 沒有人聽：只寫記錄


def test_latch_from_many_threads_logs_once(caplog):
    latch = ClaudeLatch()
    start = threading.Barrier(16)

    def go():
        start.wait(5)
        latch.trip()
    with caplog.at_level(logging.DEBUG):
        threads = [threading.Thread(target=go) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
    assert latch.tripped is True
    assert [r.getMessage() for r in caplog.records if r.name == "meeting_tool.desk"] == [CLAUDE_REPLY]


# ---- 這個程式是不是小程式版 ----
def test_activate_active_deactivate():
    assert shared.active() is None                 # 圍欄在每個測試前都清掉
    cfg = object()
    shared.activate(cfg)
    assert shared.active() is cfg
    other = object()
    shared.activate(other)
    assert shared.active() is other
    shared.deactivate()
    assert shared.active() is None
    shared.deactivate()                            # 再清一次也沒事
    with pytest.raises(ValueError):
        shared.activate(None)                      # 「沒有設定的小程式版」不存在
    assert shared.active() is None


# ---- 只用標準函式庫 ----
def top_level_imports(path: Path) -> set[str]:
    """這個檔最外層（不在函式、類別裡）匯入的模組名稱。"""
    names: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add("." * node.level + (node.module or ""))
    return names


def all_imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add("." * node.level + (node.module or ""))
    return names


def test_shared_imports_only_the_standard_library():
    names = all_imports(DESK / "shared.py")
    assert names and all(n.split(".")[0] in sys.stdlib_module_names for n in names), names


def test_package_init_has_no_imports_and_no_code():
    body = ast.parse((DESK / "__init__.py").read_text(encoding="utf-8")).body
    assert len(body) == 1 and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
    assert isinstance(body[0].value.value, str)


def test_importing_shared_loads_nothing_else_and_starts_clean():
    """另開一個程式：匯入 shared 之後多出來的模組只有標準函式庫和它自己；一開始沒有標記、沒有測試用的檢查。"""
    code = (
        "import sys, json\n"
        "before = set(sys.modules)\n"
        "from meeting_tool.desk import shared\n"
        "new = sorted(set(sys.modules) - before)\n"
        "print(json.dumps({'new': new, 'guard': shared.TEST_GUARD is None, 'active': shared.active() is None}))\n")
    out = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=ROOT, capture_output=True, text=True,
                         encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got["guard"] is True and got["active"] is True
    ours = {"meeting_tool", "meeting_tool.desk", "meeting_tool.desk.shared"}
    assert ours <= set(got["new"])
    extra = [m for m in got["new"] if m not in ours and m.split(".")[0] not in sys.stdlib_module_names]
    assert extra == []


def test_helpers_import_only_the_standard_library_and_shared_at_the_top():
    """tests/helpers/desk.py 最外層只匯入標準函式庫和 shared：匯入它不會連帶載入小程式版的其他模組。"""
    names = top_level_imports(ROOT / "tests" / "helpers" / "desk.py")
    other = {n for n in names if n.split(".")[0] not in sys.stdlib_module_names}
    assert other == {"meeting_tool.desk", "meeting_tool.desk.shared"}


# ---- 測試共用的假物件 ----
def test_test_key_is_the_spec_constant_and_a_legal_key():
    assert TEST_KEY == "sk-desk-test-0123456789abcdefghijklmnopqrstuv"
    assert 1 <= len(TEST_KEY) <= 4096 and all(0x21 <= ord(ch) <= 0x7E for ch in TEST_KEY)
    assert hd.no_home_key() == {"configured": False, "source": None, "host": ""}
    assert hd.free_port() not in (8765, 8766, 8780)


def test_fake_vault_keeps_passwords_out_of_the_call_log():
    v = FakeVault()
    assert v.get_password("meeting_tool_desk", "https://gw.example") is None
    v.set_password("meeting_tool_desk", "https://gw.example", TEST_KEY)
    assert v.get_password("meeting_tool_desk", "https://gw.example") == TEST_KEY
    assert v.get_password("meeting_tool_desk", "https://other.example") is None      # 每個位址各一把
    v.delete_password("meeting_tool_desk", "https://gw.example")
    assert v.data == {}
    from keyring.errors import PasswordDeleteError
    with pytest.raises(PasswordDeleteError):
        v.delete_password("meeting_tool_desk", "https://gw.example")
    assert [c[0] for c in v.calls] == ["get", "set", "get", "get", "delete", "delete"]
    assert TEST_KEY not in repr(v.calls)
    assert FakeVault({("s", "u"): "x"}).get_password("s", "u") == "x"


def test_stub_gateway_has_the_gateway_attributes():
    gw = StubGateway()
    assert (gw.base_url, gw.origin, gw.host) == ("http://127.0.0.1:9/v1", "http://127.0.0.1:9", "127.0.0.1")
    other = StubGateway("https://gw.example.internal:8443/v1/")
    assert (other.base_url, other.origin, other.host) == (
        "https://gw.example.internal:8443/v1", "https://gw.example.internal:8443", "gw.example.internal")
    assert gw.calls == [] and gw.closed is False
    gw.close()
    assert gw.closed is True


def test_stub_gateway_script_order_and_last_one_repeats():
    gw = StubGateway()
    ok1, ok2 = hd.stt_reply("第一句"), hd.stt_reply("第二句")
    assert gw.script("transcribe", hd.gw_error("server", status=500), ok1, ok2) is gw
    with pytest.raises(GatewayError) as first:
        gw.transcribe(b"RIFFxxxx", {"model": "whisper"}, timeout=10.0)
    assert first.value.kind == "server" and first.value.status == 500
    assert gw.transcribe(b"RIFFyyyy", {"model": "whisper", "language": "zh"}, mime="application/octet-stream") is ok1
    assert gw.transcribe(b"a", {}) is ok2 and gw.transcribe(b"b", {}) is ok2      # 最後一個一直重複
    assert [m for m, _ in gw.calls] == ["transcribe"] * 4
    assert gw.calls[0][1] == {"wav": b"RIFFxxxx", "fields": {"model": "whisper"}, "mime": "audio/wav", "timeout": 10.0}
    assert gw.calls[1][1]["mime"] == "application/octet-stream" and gw.calls[1][1]["timeout"] == 20.0
    assert gw.sent("transcribe") == [d for _, d in gw.calls] and gw.sent("chat") == []
    gw.script("transcribe", ok1)                                                  # 重排：換掉剩下的
    assert gw.transcribe(b"c", {}) is ok1


def test_stub_gateway_raises_a_fresh_error_each_time():
    gw = StubGateway().script("chat", hd.gw_error("rate_limit", status=429, retry_after=7))
    seen = []
    for _ in range(3):
        with pytest.raises(GatewayError) as got:
            gw.chat({"model": "qwen"})
        seen.append(got.value)
    assert len({id(e) for e in seen}) == 3
    assert all((e.kind, e.retry_after, e.__cause__) == ("rate_limit", 7.0, None) for e in seen)
    gw.script("chat", RuntimeError("別的錯"))
    with pytest.raises(RuntimeError, match="別的錯"):
        gw.chat({})


def test_stub_gateway_callable_sees_what_was_sent_and_calls_are_copies():
    gw = StubGateway()

    def by_body(d):
        if "response_format" in d["body"]:
            return hd.gw_error("bad_request", status=400, hint="response_format")
        return hd.chat_reply({"items": []}, model="qwen-real")
    gw.script("chat", by_body)
    body = {"model": "qwen", "messages": [{"role": "user", "content": "嗨"}], "response_format": {"type": "json_object"}}
    with pytest.raises(GatewayError) as e:
        gw.chat(body, timeout=45.0)
    assert e.value.hint == "response_format"
    del body["response_format"]
    body["messages"][0]["content"] = "改過了"
    r = gw.chat(body)
    assert r.json["model"] == "qwen-real" and json.loads(r.json["choices"][0]["message"]["content"]) == {"items": []}
    first, second = gw.sent("chat")
    assert "response_format" in first["body"] and first["body"]["messages"][0]["content"] == "嗨"   # 記下的是當時的內容
    assert first["timeout"] == 45.0 and second["timeout"] == 60.0


def test_stub_gateway_unscripted_call_is_loud():
    gw = StubGateway()
    with pytest.raises(AssertionError):
        gw.chat({"model": "qwen"})
    with pytest.raises(AssertionError):
        gw.models()
    assert gw.unscripted == ["chat", "models"] and [m for m, _ in gw.calls] == ["chat", "models"]
    with pytest.raises(ValueError):
        gw.script("get", hd.reply({}))
    with pytest.raises(ValueError):
        gw.script("chat")


def test_stub_gateway_models_and_streams():
    gw = StubGateway()
    models = [{"id": "whisper", "context": None}, {"id": "qwen-main", "context": 32000}]
    gw.script("models", models)
    got = gw.models(timeout=5.0)
    assert got == models and got is not models and gw.sent("models") == [{"timeout": 5.0}]
    chunks = hd.stream_chunks({"overview": []}, model="qwen-main", usage=(100, 20))
    gw.script("chat_stream", chunks, [chunks[0], hd.gw_error("network")], hd.gw_error("auth", status=401), chunks)
    assert list(gw.chat_stream({"stream": True}, idle_timeout=30.0)) == chunks
    it = gw.chat_stream({"stream": True})
    assert next(it) == chunks[0]
    with pytest.raises(GatewayError) as mid:      # 中途斷掉
        next(it)
    assert mid.value.kind == "network"
    it = gw.chat_stream({"stream": True})         # 一開始就失敗：和真的一樣，開始讀才丟
    with pytest.raises(GatewayError) as early:
        next(it)
    assert early.value.kind == "auth"
    it = gw.chat_stream({"stream": True})
    next(it)
    it.close()                                    # 讀到一半被關掉
    assert gw.streams == ["done", "error", "error", "closed"]
    assert gw.sent("chat_stream")[0] == {"body": {"stream": True}, "idle_timeout": 30.0}
    assert gw.sent("chat_stream")[1]["idle_timeout"] == 120.0


def test_reply_builders():
    r = hd.stt_reply("大家好", [hd.stt_segment("大家好", avg_logprob=-0.3)])
    assert r.status == 200 and r.json["text"] == "大家好" and r.json["segments"][0]["avg_logprob"] == -0.3
    assert json.loads(r.text) == r.json and "segments" not in hd.stt_reply("嗨").json
    c = hd.chat_reply("純文字", usage=None, finish="length", reasoning="想了一下")
    msg = c.json["choices"][0]
    assert msg["message"]["content"] == "純文字" and msg["message"]["reasoning_content"] == "想了一下"
    assert msg["finish_reason"] == "length" and "usage" not in c.json and "model" not in c.json
    assert hd.chat_reply({}, usage=(5, 7)).json["usage"] == {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}
    text = json.dumps({"overview": [{"text": "重點"}]}, ensure_ascii=False)
    chunks = hd.stream_chunks(text, model="m", pieces=4, reasoning="先想", usage=(9, 3))
    assert chunks[0]["model"] == "m" and chunks[1]["choices"][0]["delta"] == {"reasoning_content": "先想"}
    assert "".join(x["choices"][0]["delta"].get("content", "") for x in chunks if x["choices"]) == text
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop" and chunks[-1]["usage"]["prompt_tokens"] == 9
    assert all("stream_options" not in json.dumps(x) for x in chunks)
    cut = hd.stream_chunks("abc", finish=None)
    assert all(x["choices"][0]["finish_reason"] is None for x in cut)
    assert isinstance(hd.reply({"a": 1}, status=201, ms=5), Reply) and hd.reply(text="<html>", content_type="text/html").json is None


def test_fake_cfg_looks_like_the_real_config():
    cfg = hd.fake_cfg()
    assert cfg.public() == {"host": "gw.example.internal", "plain_http": False, "stt_model": "whisper-test",
                            "chat_model": "qwen-test", "summary_model": "qwen-test"}
    assert (cfg.origin, cfg.host, cfg.plain_http, cfg.allow_http) == ("https://gw.example.internal", "gw.example.internal",
                                                                      False, False)
    assert isinstance(cfg.stt, SttConfig) and isinstance(cfg.chat, ChatConfig)
    # 預算的數字：32000 不想 → 提問讀最後 12,061 個字；24000 會想 → 6,276
    assert (cfg.summary_out_tokens, cfg.summary_input_limit, cfg.ask_fixed, cfg.ask_chars) == (8000, 15000, 8000, 12061)
    small = hd.fake_cfg(context_tokens=24_000, thinks=True, summary_model="qwen-big")
    assert (small.summary_out_tokens, small.summary_input_limit, small.ask_fixed, small.ask_chars) == (6000, 7307, 6000, 6276)
    assert small.summary_model == "qwen-big" and small.public()["summary_model"] == "qwen-big"
    big = hd.fake_cfg(chat={"context_tokens": 200_000})
    assert (big.summary_out_tokens, big.ask_fixed, big.ask_chars) == (8000, 10_000, 50_000)
    plain = hd.fake_cfg(base_url=StubGateway.base_url, chat=None, stt_model="breeze")
    assert plain.public() == {"host": "127.0.0.1", "plain_http": True, "stt_model": "breeze", "chat_model": "",
                              "summary_model": ""}
    assert plain.chat is None and plain.summary_model == "" and plain.summary_input_limit == 0 and plain.ask_chars == 0
    assert plain.origin == StubGateway.origin and plain.allow_http is True
    assert hd.fake_cfg(stt=SttConfig(model="x", send_prompt=False)).stt.send_prompt is False
    assert hd.fake_cfg(stt={"mime": "application/octet-stream"}).stt.mime == "application/octet-stream"
    with pytest.raises(TypeError):
        hd.fake_cfg(no_such_field=1)


def test_config_dict_and_write_config_stay_in_the_temp_folder(tmp_path):
    d = hd.config_dict(tmp_path, StubGateway.base_url)
    assert d["version"] == 1 and d["gateway"] == StubGateway.base_url and d["allow_http"] is True
    assert d["port"] not in (8765, 8766, 8780) and 1024 <= d["port"] <= 65535
    assert tmp_path in Path(d["data_dir"]).parents
    assert set(d) == {"version", "gateway", "allow_http", "port", "data_dir", "stt", "chat"}
    assert set(d["stt"]) == {"model", "response_format", "mime", "send_language", "send_prompt", "timeout_sec"}
    assert set(d["chat"]) == {"model", "summary_model", "context_tokens", "json_mode", "thinking_off", "thinks", "timeout_sec"}
    https = hd.config_dict(tmp_path, "https://gw.example.internal/v1", chat=None, port=18999, stt={"send_prompt": False})
    assert "chat" not in https and https["allow_http"] is False and https["port"] == 18999
    assert https["stt"]["send_prompt"] is False and https["stt"]["model"] == "whisper-test"
    assert hd.config_dict(tmp_path, StubGateway.base_url, chat={"thinks": True})["chat"]["context_tokens"] == 32_000
    path = hd.write_config(tmp_path, d)
    assert path.name == "desk.json" and tmp_path in path.parents and not path.name.startswith("server")
    raw = path.read_bytes()
    assert json.loads(raw.decode("utf-8")) == d and TEST_KEY.encode() not in raw and b"\r\n" not in raw
