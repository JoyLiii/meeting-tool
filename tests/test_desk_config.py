"""公司小程式版的設定檔（meeting_tool/desk/config.py）：內容的每一條規則、網址怎麼整理、
「這台電腦是不是小程式版」的判斷、預算的算法、存檔，還有擋 Claude 的那道門。

設定資料夾在每個測試自己的暫存資料夾裡（conftest 把 config.DEFAULT_DIR 換掉了）；不碰真的 %LOCALAPPDATA%。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from meeting_tool import server_config
from meeting_tool.desk import config, shared
from meeting_tool.desk.shared import ChatConfig

from helpers import desk as hd

ROOT = Path(__file__).resolve().parent.parent
GW = "https://gw.example.internal/v1"


def write(tmp_path, d) -> Path:
    return hd.write_config(tmp_path, d)


def load(tmp_path, **over):
    return config.load(write(tmp_path, hd.config_dict(tmp_path, GW, **over)))


def reason_of(tmp_path, d) -> str:
    with pytest.raises(config.ConfigError) as got:
        config.load(write(tmp_path, d))
    return got.value.reason


# ---- 讀得進來 ----
def test_valid_file_loads(tmp_path):
    d = hd.config_dict(tmp_path, GW, port=8781)
    path = write(tmp_path, d)
    cfg = config.load(path)
    assert cfg.path == path
    assert (cfg.base_url, cfg.origin, cfg.host) == (GW, "https://gw.example.internal", "gw.example.internal")
    assert cfg.allow_http is False and cfg.plain_http is False
    assert cfg.port == 8781
    assert cfg.data_dir == Path(d["data_dir"])
    assert cfg.stt == shared.SttConfig(model=hd.STT_MODEL)
    assert cfg.chat == shared.ChatConfig(model=hd.CHAT_MODEL, context_tokens=32_000)
    assert cfg.summary_model == hd.CHAT_MODEL
    assert not cfg.data_dir.exists()                    # 讀設定不會建立資料夾


def test_defaults_when_only_the_required_keys_are_given(tmp_path):
    d = {"version": 1, "gateway": GW, "data_dir": str(tmp_path / "d"), "stt": {"model": "whisper"}}
    cfg = config.load(write(tmp_path, d))
    assert cfg.port == config.DEFAULT_PORT == 8780
    assert cfg.allow_http is False
    assert cfg.stt == shared.SttConfig(model="whisper", response_format="verbose_json", mime="audio/wav",
                                       send_language=True, send_prompt=True, timeout_sec=20.0)
    assert cfg.chat is None and cfg.summary_model == ""


def test_chat_defaults_and_explicit_values(tmp_path):
    cfg = config.load(write(tmp_path, {"version": 1, "gateway": GW, "data_dir": str(tmp_path / "d"),
                                       "stt": {"model": "w"}, "chat": {"model": "q", "context_tokens": 24_000}}))
    assert cfg.chat == ChatConfig(model="q", context_tokens=24_000, summary_model="", json_mode="json_schema",
                                  thinking_off="chat_template_kwargs", thinks=False, timeout_sec=60.0)
    cfg = load(tmp_path, stt={"response_format": "json", "mime": "application/octet-stream", "send_language": False,
                              "send_prompt": False, "timeout_sec": 5},
               chat={"summary_model": "qwen-big", "json_mode": "json_object", "thinking_off": "reasoning_effort",
                     "thinks": True, "timeout_sec": 300, "context_tokens": 2_000_000})
    assert cfg.stt == shared.SttConfig(hd.STT_MODEL, "json", "application/octet-stream", False, False, 5.0)
    assert cfg.chat == ChatConfig(hd.CHAT_MODEL, 2_000_000, "qwen-big", "json_object", "reasoning_effort", True, 300.0)
    assert cfg.summary_model == "qwen-big"


def test_http_needs_the_explicit_opt_in(tmp_path):
    d = hd.config_dict(tmp_path, "http://10.0.0.5:4000/v1")
    cfg = config.load(write(tmp_path, d))
    assert cfg.allow_http is True and cfg.plain_http is True
    assert (cfg.origin, cfg.host) == ("http://10.0.0.5:4000", "10.0.0.5")
    d["allow_http"] = False
    assert reason_of(tmp_path, d) == "http_not_allowed"
    del d["allow_http"]
    assert reason_of(tmp_path, d) == "http_not_allowed"


def test_bom_and_comment_keys_are_accepted(tmp_path):
    d = hd.config_dict(tmp_path, GW)
    d["_說明"] = "備註"
    d["stt"]["_note"] = "也是備註"
    d["chat"]["_note"] = {"任何": "東西"}
    path = tmp_path / "desk.json"
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps(d, ensure_ascii=False).encode("utf-8"))
    cfg = config.load(path)
    assert cfg.stt.model == hd.STT_MODEL and cfg.chat.model == hd.CHAT_MODEL


def test_error_message_names_the_file_and_has_a_reason_code(tmp_path):
    d = hd.config_dict(tmp_path, GW, port=80)
    path = write(tmp_path, d)
    with pytest.raises(config.ConfigError) as got:
        config.load(path)
    e = got.value
    assert e.reason == "bad_port"
    assert str(path) in str(e) and "port" in str(e)
    assert str(path) not in e.detail and "port" in e.detail
    assert e.__cause__ is None


# ---- 每一條規則 ----
def _set(path, value):
    def change(d):
        node = d
        for k in path[:-1]:
            node = node[k]
        node[path[-1]] = value
    return change


def _drop(*path):
    def change(d):
        node = d
        for k in path[:-1]:
            node = node[k]
        del node[path[-1]]
    return change


RULES = [
    # 不認得的名稱（包括第一版拿掉的那幾個）
    (_set(["ca_file"], "C:/ca.pem"), "unknown_key"),
    (_set(["detected"], {}), "unknown_key"),
    (_set(["proxy"], "http://proxy:3128"), "unknown_key"),
    (_set(["chat", "max_tokens_key"], "max_tokens"), "unknown_key"),
    (_set(["chat", "stream_usage"], True), "unknown_key"),
    (_set(["stt", "language"], "zh"), "unknown_key"),
    (_set(["key"], "sk-whatever"), "unknown_key"),
    # 版本
    (_set(["version"], 2), "bad_version"),
    (_set(["version"], "1"), "bad_version"),
    (_set(["version"], True), "bad_version"),
    (_set(["version"], 1.0), "bad_version"),
    (_drop("version"), "missing_key"),
    # 網址
    (_set(["gateway"], "http://gw.example.internal/v1"), "http_not_allowed"),
    (_set(["gateway"], "https://user:pw@gw.example.internal/v1"), "userinfo"),
    (_set(["gateway"], "https://user@gw.example.internal/v1"), "userinfo"),
    (_set(["gateway"], "https://gw.example.internal/v1?key=1"), "query"),
    (_set(["gateway"], "https://gw.example.internal/v1?"), "query"),
    (_set(["gateway"], "https://gw.example.internal/v1#x"), "query"),
    (_set(["gateway"], "gw.example.internal/v1"), "bad_gateway"),
    (_set(["gateway"], "ftp://gw.example.internal/v1"), "bad_gateway"),
    (_set(["gateway"], ""), "bad_gateway"),
    (_set(["gateway"], 5), "bad_gateway"),
    (_set(["gateway"], "https://gw.example.internal:0/v1"), "bad_gateway"),
    (_set(["gateway"], "https://gw.example.internal:99999/v1"), "bad_gateway"),
    (_set(["gateway"], "https://gw example.internal/v1"), "bad_gateway"),
    (_set(["gateway"], "https://gw.example.internal/v 1"), "bad_gateway"),
    (_set(["gateway"], "https://gw.example.internal\\v1"), "bad_gateway"),
    (_set(["gateway"], "https://ｇw.example.internal/v1"), "bad_gateway"),      # 全形字的主機名稱
    (_set(["gateway"], "https:///v1"), "bad_gateway"),
    (_drop("gateway"), "missing_key"),
    # Claude 的主機
    (_set(["gateway"], "https://api.anthropic.com/v1"), "claude_host"),
    (_set(["gateway"], "https://API.Anthropic.COM/v1"), "claude_host"),
    (_set(["gateway"], "https://api.anthropic.com./v1"), "claude_host"),
    (_set(["gateway"], "https://anthropic.com"), "claude_host"),
    (_set(["gateway"], "https://claude.ai/api"), "claude_host"),
    (_set(["gateway"], "https://console.claude.com/v1"), "claude_host"),
    # Claude 的模型名稱
    (_set(["stt", "model"], "claude-asr"), "claude_model"),
    (_set(["chat", "model"], "claude-opus-5-5"), "claude_model"),
    (_set(["chat", "model"], "bedrock/Anthropic.sonnet"), "claude_model"),
    (_set(["chat", "summary_model"], "CLAUDE-haiku"), "claude_model"),
    (_set(["chat", "model"], "sonnet-4"), "claude_model"),                    # 只寫系列的名字也算
    (_set(["chat", "summary_model"], "vertex/Opus"), "claude_model"),
    (_set(["chat", "model"], "ｃｌａｕｄｅ-x"), "claude_model"),                  # 全形字
    (_set(["chat", "model"], "cl\u200baude-x"), "claude_model"),               # 中間夾一個看不見的字元
    # 模型名稱不對
    (_set(["stt", "model"], ""), "bad_model"),
    (_set(["stt", "model"], " whisper"), "bad_model"),
    (_set(["stt", "model"], "whis\nper"), "bad_model"),
    (_set(["stt", "model"], "w" * 201), "bad_model"),
    (_set(["stt", "model"], 5), "bad_model"),
    (_set(["chat", "model"], ""), "bad_model"),
    (_set(["chat", "summary_model"], "q\x00"), "bad_model"),
    (_set(["chat", "summary_model"], None), "bad_model"),
    (_drop("stt", "model"), "missing_key"),
    (_drop("chat", "model"), "missing_key"),
    # 資料夾
    (_set(["data_dir"], "meeting_data"), "bad_data_dir"),
    (_set(["data_dir"], "./data"), "bad_data_dir"),
    (_set(["data_dir"], ""), "bad_data_dir"),
    (_set(["data_dir"], 5), "bad_data_dir"),
    (_drop("data_dir"), "missing_key"),
    # 一次能讀多少
    (_set(["chat", "context_tokens"], 23_999), "bad_context"),
    (_set(["chat", "context_tokens"], 2_000_001), "bad_context"),
    (_set(["chat", "context_tokens"], 32000.0), "bad_context"),
    (_set(["chat", "context_tokens"], "32000"), "bad_context"),
    (_set(["chat", "context_tokens"], True), "bad_context"),
    (_drop("chat", "context_tokens"), "missing_key"),
    # 只能是固定幾個值的
    (_set(["stt", "response_format"], "text"), "bad_enum"),
    (_set(["stt", "response_format"], None), "bad_enum"),
    (_set(["stt", "mime"], "audio/mpeg"), "bad_enum"),
    (_set(["chat", "json_mode"], "strict"), "bad_enum"),
    (_set(["chat", "json_mode"], True), "bad_enum"),
    (_set(["chat", "thinking_off"], "off"), "bad_enum"),
    # true／false
    (_set(["allow_http"], "false"), "bad_flag"),
    (_set(["allow_http"], 0), "bad_flag"),
    (_set(["stt", "send_language"], "true"), "bad_flag"),
    (_set(["stt", "send_prompt"], 1), "bad_flag"),
    (_set(["chat", "thinks"], None), "bad_flag"),
    # 連接埠
    (_set(["port"], 80), "bad_port"),
    (_set(["port"], 1023), "bad_port"),
    (_set(["port"], 65536), "bad_port"),
    (_set(["port"], "8780"), "bad_port"),
    (_set(["port"], True), "bad_port"),
    (_set(["port"], 8780.0), "bad_port"),
    # 秒數
    (_set(["stt", "timeout_sec"], 4), "bad_timeout"),
    (_set(["stt", "timeout_sec"], 121), "bad_timeout"),
    (_set(["stt", "timeout_sec"], "20"), "bad_timeout"),
    (_set(["stt", "timeout_sec"], True), "bad_timeout"),
    (_set(["chat", "timeout_sec"], 9.9), "bad_timeout"),
    (_set(["chat", "timeout_sec"], 301), "bad_timeout"),
    # 形狀
    (_set(["stt"], "whisper"), "not_object"),
    (_set(["chat"], ["qwen"]), "not_object"),
    (_set(["chat"], None), "not_object"),
    (_drop("stt"), "missing_key"),
]


@pytest.mark.parametrize("n", range(len(RULES)))
def test_each_rule_refuses_with_its_reason(tmp_path, n):
    change, reason = RULES[n]
    d = hd.config_dict(tmp_path, GW)
    change(d)
    assert reason_of(tmp_path, d) == reason
    with pytest.raises(config.ConfigError) as got:          # parse 和 load 是同一套檢查
        config.parse(d, tmp_path / "x.json")
    assert got.value.reason == reason


def test_boundary_values_are_accepted(tmp_path):
    cfg = load(tmp_path, port=1024, stt={"timeout_sec": 120, "model": "w" * 200},
               chat={"context_tokens": 24_000, "timeout_sec": 10})
    assert cfg.port == 1024 and cfg.stt.timeout_sec == 120.0 and cfg.chat.timeout_sec == 10.0
    assert load(tmp_path, port=65535, stt={"timeout_sec": 5.5}).stt.timeout_sec == 5.5


def test_not_json_duplicate_keys_nan_and_top_level_shape(tmp_path):
    path = tmp_path / "desk.json"
    good = json.dumps(hd.config_dict(tmp_path, GW))

    def reason(text: str) -> str:
        path.write_text(text, encoding="utf-8")
        with pytest.raises(config.ConfigError) as got:
            config.load(path)
        return got.value.reason

    assert reason("{ not json") == "bad_json"
    assert reason("") == "bad_json"
    assert reason("[" * 100_000) == "bad_json"
    assert reason("[]") == "not_object"
    assert reason('"desk"') == "not_object"
    assert reason(good[:-1] + ', "port": 8790, "port": 8791}') == "duplicate_key"
    assert reason(good.replace('"stt": {', '"stt": {"model": "a", ')) == "duplicate_key"
    assert reason(good.replace('"timeout_sec": 20', '"timeout_sec": NaN')) == "bad_timeout"
    assert reason(good.replace('"timeout_sec": 60', '"timeout_sec": Infinity')) == "bad_timeout"
    path.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(config.ConfigError) as got:
        config.load(path)
    assert got.value.reason == "unreadable"


def test_missing_file_is_an_error(tmp_path):
    with pytest.raises(config.ConfigError) as got:
        config.load(tmp_path / "nope" / "desk.json")
    assert got.value.reason == "missing"
    with pytest.raises(config.ConfigError) as got:          # 資料夾不是檔案
        config.load(tmp_path)
    assert got.value.reason in ("unreadable", "missing")


@pytest.mark.parametrize("name", config.ONEDRIVE_ENVS)
def test_data_dir_inside_onedrive_is_refused(tmp_path, monkeypatch, name):
    for other in config.ONEDRIVE_ENVS:
        monkeypatch.delenv(other, raising=False)
    cloud = tmp_path / "OneDrive - Company"
    monkeypatch.setenv(name, str(cloud))
    for inside in (cloud, cloud / "meetings" / "data", Path(str(cloud).upper()) / "x", Path(str(cloud) + "/a/../b")):
        assert reason_of(tmp_path, hd.config_dict(tmp_path, GW, data_dir=str(inside))) == "onedrive"
    for outside in (tmp_path / "OneDrive - Company 2", tmp_path / "data", tmp_path):   # 名字只是開頭一樣的不算
        assert load(tmp_path, data_dir=str(outside)).data_dir == outside
    assert config.in_onedrive(cloud / "x") and not config.in_onedrive(tmp_path)


def test_onedrive_variable_that_is_empty_or_relative_refuses_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("OneDrive", "")
    monkeypatch.setenv("OneDriveCommercial", "relative")
    monkeypatch.delenv("OneDriveConsumer", raising=False)
    assert load(tmp_path).data_dir == Path(tmp_path) / "desk-data"


def test_data_dir_must_not_be_the_home_data_folder(tmp_path):
    """家用版沒有另外指定時，會議放在專案資料夾裡的 data。小程式版的設定不能指到那裡（或它裡面）：
    不然小程式版的會議會出現在家用版的會議清單裡，編號也接在一起。只比路徑，不碰那個資料夾。"""
    import meeting_tool
    from meeting_tool import store

    repo = Path(meeting_tool.__file__).resolve().parent.parent
    assert config.HOME_DATA == repo / "data"
    assert config.HOME_DATA == Path(store.__file__).resolve().parent.parent / "data"   # 和 store.data_root() 預設的算法一樣
    for bad in (config.HOME_DATA, config.HOME_DATA / "meetings", Path(str(config.HOME_DATA).upper()),
                Path(str(repo) + "/tests/../data")):
        d = hd.config_dict(tmp_path, GW, data_dir=str(bad))
        assert reason_of(tmp_path, d) == "home_data"
        with pytest.raises(config.ConfigError) as got:
            config.parse(d, tmp_path / "desk.json")
        assert got.value.reason == "home_data" and "家用版" in str(got.value)
        with pytest.raises(config.ConfigError):               # 存也存不進去
            config.save(d, tmp_path / "out" / "desk.json")
        assert not (tmp_path / "out").exists()
    for fine in (repo / "desk-data", repo / "data2", repo.parent / "data", tmp_path / "data"):   # 名字像而已的不算
        assert load(tmp_path, data_dir=str(fine)).data_dir == fine


# ---- 網址怎麼整理 ----
@pytest.mark.parametrize("given, want", [
    ("https://llm.example.internal/v1", "https://llm.example.internal/v1"),
    ("  https://llm.example.internal/v1/  ", "https://llm.example.internal/v1"),
    ("https://llm.example.internal/v1///", "https://llm.example.internal/v1"),
    ("https://LLM.Example.Internal/V1", "https://llm.example.internal/V1"),
    ("HTTPS://llm.example.internal/v1", "https://llm.example.internal/v1"),
    ("https://llm.example.internal", "https://llm.example.internal/v1"),
    ("https://llm.example.internal/", "https://llm.example.internal/v1"),
    ("https://llm.example.internal/v1/audio/transcriptions", "https://llm.example.internal/v1"),
    ("https://llm.example.internal/v1/audio/translations", "https://llm.example.internal/v1"),
    ("https://llm.example.internal/v1/audio", "https://llm.example.internal/v1"),
    ("https://llm.example.internal/v1/chat/completions", "https://llm.example.internal/v1"),
    ("https://llm.example.internal/v1/chat/completions/", "https://llm.example.internal/v1"),
    ("https://llm.example.internal/v1/completions", "https://llm.example.internal/v1"),
    ("https://llm.example.internal/v1/models", "https://llm.example.internal/v1"),
    ("https://llm.example.internal/v1/Models", "https://llm.example.internal/v1"),
    ("https://llm.example.internal/models", "https://llm.example.internal/v1"),          # 拿掉之後空了：用 /v1
    ("https://llm.example.internal/chat/completions", "https://llm.example.internal/v1"),
    ("https://llm.example.internal/api/litellm/v1", "https://llm.example.internal/api/litellm/v1"),
    ("https://llm.example.internal:443/v1", "https://llm.example.internal/v1"),          # 預設的連接埠不寫
    ("https://llm.example.internal:8443/v1", "https://llm.example.internal:8443/v1"),
    ("http://llm.example.internal:80/v1", "http://llm.example.internal/v1"),
    ("http://llm.example.internal:443/v1", "http://llm.example.internal:443/v1"),
    ("http://10.0.0.5:4000", "http://10.0.0.5:4000/v1"),
    ("https://llm.example.internal./v1", "https://llm.example.internal/v1"),
    ("https://lite_llm.example.internal/v1", "https://lite_llm.example.internal/v1"),
    ("https://[::1]:8443/v1", "https://[::1]:8443/v1"),
    ("http://127.0.0.1:9/v1", "http://127.0.0.1:9/v1"),
])
def test_normalise_base(given, want):
    got = config.normalise_base(given)
    assert got == want
    assert config.normalise_base(got) == got                 # 整理過的再整理一次不會變
    assert not got.endswith("/")


def test_normalise_base_strips_only_one_endpoint():
    assert config.normalise_base("https://llm.example.internal/v1/models/models") == "https://llm.example.internal/v1/models"
    assert config.normalise_base("https://h/v1/audio/transcriptions/models") == "https://h/v1/audio/transcriptions"


@pytest.mark.parametrize("base, origin, host", [
    ("https://llm.example.internal/v1", "https://llm.example.internal", "llm.example.internal"),
    ("https://llm.example.internal:8443/api/v1", "https://llm.example.internal:8443", "llm.example.internal"),
    ("http://10.0.0.5:4000/v1", "http://10.0.0.5:4000", "10.0.0.5"),
    ("https://[::1]:8443/v1", "https://[::1]:8443", "::1"),
])
def test_origin_and_host(base, origin, host):
    assert config.split_base(base) == (origin, host)


def test_claude_host_rule():
    for host in ("anthropic.com", "api.anthropic.com", "API.ANTHROPIC.COM", "claude.ai", "www.claude.ai",
                 "claude.com", "console.claude.com", "api.anthropic.com."):
        assert config.claude_host(host), host
    for host in ("llm.example.internal", "anthropic.com.example.internal", "claude.example.internal", "", "10.0.0.5"):
        assert not config.claude_host(host), host
    assert config.looks_like_claude is shared.looks_like_claude


# ---- 這台電腦是不是小程式版 ----
def test_default_dir_is_fenced_and_missing_means_home(tmp_path):
    assert tmp_path in Path(config.DEFAULT_DIR).parents
    assert config.config_path() == Path(config.DEFAULT_DIR) / "desk.json"
    assert config.present() is False and config.marker() == ""
    assert not Path(config.DEFAULT_DIR).exists()             # 問了也不會建立資料夾
    assert not Path(config.DEFAULT_DIR).parent.exists()


def test_real_default_dir_is_under_localappdata(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert config._default_dir() == tmp_path / "Local" / "meeting_tool_desk"
    monkeypatch.delenv("LOCALAPPDATA")
    assert config._default_dir().name == "meeting_tool_desk"
    assert config._default_dir().parent.name == "Local"


@pytest.mark.parametrize("name", ["desk.json", "desk.json.txt", "desk (1).json", "Desk.JSON", "DESK.JSON.BAK",
                                  "desk - 複製.json", "desk.example.json", "desk.jsonc"])
def test_any_file_that_looks_like_the_config_marks_the_pc(name):
    folder = Path(config.DEFAULT_DIR)
    folder.mkdir(parents=True)
    assert config.present() is False                         # 空的資料夾不算
    (folder / name).write_text("{}", encoding="utf-8")
    assert config.present() is True and config.marker() == "folder"


@pytest.mark.parametrize("name", ["notes.txt", "desk.txt", "mydesk.json", "desk", "panel-token.txt", "json.desk"])
def test_unrelated_files_do_not_mark_the_pc(name):
    folder = Path(config.DEFAULT_DIR)
    folder.mkdir(parents=True)
    (folder / name).write_text("x", encoding="utf-8")
    assert config.present() is False


def test_sub_folders_do_not_mark_the_pc():
    folder = Path(config.DEFAULT_DIR)
    (folder / "desk.json.d").mkdir(parents=True)
    (folder / "data").mkdir()
    (folder / "data" / "desk.json").write_text("{}", encoding="utf-8")     # 在子資料夾裡的不算
    assert config.present() is False


def test_default_dir_that_is_a_file_is_not_a_marker():
    Path(config.DEFAULT_DIR).parent.mkdir(parents=True)
    Path(config.DEFAULT_DIR).write_text("x", encoding="utf-8")
    assert config.present() is False


def test_environment_variable_marks_the_pc(monkeypatch, tmp_path):
    monkeypatch.setenv(config.ENV, str(tmp_path / "anywhere" / "desk.json"))   # 檔案在不在都算
    assert config.present() is True and config.marker() == "env"
    assert config.config_path() == tmp_path / "anywhere" / "desk.json"
    monkeypatch.setenv(config.ENV, "")
    assert config.present() is False
    assert config.config_path() == Path(config.DEFAULT_DIR) / "desk.json"


@pytest.mark.parametrize("error", [PermissionError("no"), OSError("odd"), ValueError("embedded null")])
def test_a_folder_that_cannot_be_listed_counts_as_marked(monkeypatch, error):
    real = Path.iterdir

    def iterdir(self):
        if self == Path(config.DEFAULT_DIR):
            raise error
        return real(self)
    monkeypatch.setattr(Path, "iterdir", iterdir)
    assert config.present() is True                          # 讀不到：不能當成家裡的電腦
    with pytest.raises(config.DeskBlocked) as got:
        config.forbid_claude()
    assert str(config.DEFAULT_DIR) in str(got.value)         # 訊息說得出是哪個資料夾


def test_an_entry_that_cannot_be_examined_counts_as_marked(monkeypatch):
    folder = Path(config.DEFAULT_DIR)
    folder.mkdir(parents=True)
    (folder / "desk.json").write_text("{}", encoding="utf-8")
    real = Path.is_file

    def is_file(self, *a, **kw):
        if self.name == "desk.json":
            raise PermissionError("no")
        return real(self, *a, **kw)
    monkeypatch.setattr(Path, "is_file", is_file)
    assert config.present() is True


@pytest.mark.parametrize("error", [FileNotFoundError("gone"), NotADirectoryError("file")])
def test_a_missing_folder_is_home(monkeypatch, error):
    def iterdir(self):
        raise error
    monkeypatch.setattr(Path, "iterdir", iterdir)
    assert config.present() is False


# ---- 環境變數指定的設定檔 ----
def test_env_pointing_at_a_missing_file_is_an_error_not_a_fallback(tmp_path, monkeypatch):
    default = Path(config.DEFAULT_DIR) / "desk.json"
    default.parent.mkdir(parents=True)
    default.write_text(json.dumps(hd.config_dict(tmp_path, GW)), encoding="utf-8")
    assert config.load().path == default                     # 沒設環境變數：預設位置
    missing = tmp_path / "elsewhere" / "desk.json"
    monkeypatch.setenv(config.ENV, str(missing))
    with pytest.raises(config.ConfigError) as got:
        config.load()
    assert got.value.reason == "missing"
    assert config.ENV in str(got.value) and str(missing) in str(got.value)


def test_env_wins_over_the_default_location(tmp_path, monkeypatch):
    default = Path(config.DEFAULT_DIR) / "desk.json"
    default.parent.mkdir(parents=True)
    default.write_text(json.dumps(hd.config_dict(tmp_path, GW, port=8781)), encoding="utf-8")
    other = write(tmp_path, hd.config_dict(tmp_path, GW, port=8782))
    monkeypatch.setenv(config.ENV, str(other))
    cfg = config.load()
    assert cfg.path == other and cfg.port == 8782


# ---- 預算 ----
def budgets(context: int, thinks: bool) -> tuple[int, int, int, int]:
    """預算的算式，照抄一次。"""
    think = 4000 if thinks else 0
    out = min(8000, context // 4)
    limit = int((context - out - think - 4500) / 1.3)
    fixed = min(10_000, context // 4)
    chars = min(50_000, max(2_000, int(((context - 2_000 - think) / 1.3 - fixed) / 1.25)))
    return out, limit, fixed, chars


@pytest.mark.parametrize("thinks", [False, True])
@pytest.mark.parametrize("context", [24_000, 32_000, 40_000, 48_000, 64_000, 100_000, 128_000, 200_000, 2_000_000])
def test_budget_table(tmp_path, context, thinks):
    cfg = load(tmp_path, chat={"context_tokens": context, "thinks": thinks})
    assert (cfg.summary_out_tokens, cfg.summary_input_limit, cfg.ask_fixed, cfg.ask_chars) == budgets(context, thinks)
    fake = hd.fake_cfg(context_tokens=context, thinks=thinks)        # 伺服器測試用的假設定（helpers.desk.fake_cfg）算出來要一樣
    assert (fake.summary_out_tokens, fake.summary_input_limit, fake.ask_fixed, fake.ask_chars) == budgets(context, thinks)
    assert cfg.public() == fake.public()


def test_budget_values_the_spec_quotes(tmp_path):
    assert shared.THINK_RESERVE == 4000 and config.MIN_CONTEXT == 24_000
    small = load(tmp_path, chat={"context_tokens": 24_000, "thinks": True})
    assert (small.summary_out_tokens, small.summary_input_limit, small.ask_fixed, small.ask_chars) == (6000, 7307, 6000, 6276)
    assert (small.summary_input_limit - 2500) // 280 == 17            # 設定精靈說的「大約 17 分鐘」
    usual = load(tmp_path, chat={"context_tokens": 32_000})
    assert (usual.summary_out_tokens, usual.ask_fixed, usual.ask_chars) == (8000, 8000, 12_061)
    big = load(tmp_path, chat={"context_tokens": 200_000})
    assert (big.summary_out_tokens, big.ask_fixed, big.ask_chars) == (8000, 10_000, 50_000)


def test_budgets_never_go_below_their_floors_and_always_fit():
    """24,000 到 200,000、會想和不會想：
    - 摘要：估算通過上限的輸入，加上寫進提示的格式（1500）和輸出、想的空間，放得進模型；
    - 提問：逐字稿到上限（每行前面的編號、時間、來源算 1.25 倍），其他部分不超過 ask_fixed - 600，加上回答 2000 也放得進。"""
    for context in range(24_000, 200_001, 500):
        for thinks in (False, True):
            chat = ChatConfig(model="q", context_tokens=context, thinks=thinks)
            think = 4000 if thinks else 0
            out, limit = config.summary_out_tokens(chat), config.summary_input_limit(chat)
            fixed, chars = config.ask_fixed(chat), config.ask_chars(chat)
            assert (out, limit, fixed, chars) == budgets(context, thinks)
            assert out >= 6000 and limit >= 7307 and fixed >= 6000 and chars >= 6276
            assert chars >= 2000 and limit > 2500
            # 摘要的大小檢查：int(1.3 × 輸入的估算) + 送出的 max_tokens ≤ context
            assert int(1.3 * (limit + 1500 + 500)) + out + think <= context
            # 提問的大小檢查
            assert int(1.3 * (chars * 1.25 + fixed - 600)) + 2000 + think <= context


def test_budgets_without_chat_are_zero(tmp_path):
    cfg = load(tmp_path, chat=None)
    assert cfg.chat is None
    assert (cfg.summary_model, cfg.summary_out_tokens, cfg.summary_input_limit, cfg.ask_fixed, cfg.ask_chars) == ("", 0, 0, 0, 0)


# ---- 給面板看的部分 ----
def test_public_has_exactly_the_five_keys(tmp_path):
    cfg = load(tmp_path, chat={"summary_model": "qwen-big"})
    assert cfg.public() == {"host": "gw.example.internal", "plain_http": False, "stt_model": hd.STT_MODEL,
                            "chat_model": hd.CHAT_MODEL, "summary_model": "qwen-big"}
    http = config.load(write(tmp_path, hd.config_dict(tmp_path, "http://10.0.0.5:4000/secret-path/v1", chat=None)))
    assert http.public() == {"host": "10.0.0.5", "plain_http": True, "stt_model": hd.STT_MODEL, "chat_model": "",
                             "summary_model": ""}
    text = json.dumps(http.public())
    assert "secret-path" not in text and "4000" not in text and str(tmp_path) not in text


def test_config_is_frozen(tmp_path):
    cfg = load(tmp_path)
    with pytest.raises(Exception):
        cfg.port = 1
    with pytest.raises(Exception):
        cfg.stt.model = "x"


# ---- 存檔 ----
def test_save_then_load_round_trip(tmp_path):
    d = hd.config_dict(tmp_path, GW + "/chat/completions", port=8791,
                       stt={"send_prompt": False, "response_format": "json"},
                       chat={"json_mode": "json_object", "thinks": True, "context_tokens": 48_000})
    path = tmp_path / "new-folder" / "deeper" / "desk.json"
    config.save(d, path)
    cfg = config.load(path)
    assert cfg.base_url == GW and cfg.port == 8791
    assert cfg.stt.send_prompt is False and cfg.stt.response_format == "json"
    assert cfg.chat.json_mode == "json_object" and cfg.chat.thinks is True and cfg.chat.context_tokens == 48_000
    assert cfg == config.parse(d, path)                      # 存進去再讀出來，和直接檢查那份內容一樣
    assert [p.name for p in path.parent.iterdir()] == ["desk.json"]      # 沒有留下暫存檔


def test_saved_file_shape(tmp_path):
    path = tmp_path / "c" / "desk.json"
    config.save({"version": 1, "gateway": GW + "/", "data_dir": str(tmp_path / "d"), "stt": {"model": "whisper"}}, path)
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf") and raw.endswith(b"}\n") and b"\r" not in raw
    stored = json.loads(raw)
    assert list(stored) == ["_說明", "version", "gateway", "allow_http", "port", "data_dir", "stt"]
    assert stored["_說明"] == config.NOTE and "認證管理員" in stored["_說明"]
    assert stored["gateway"] == GW and stored["port"] == 8780 and stored["allow_http"] is False
    assert "\\" not in stored["data_dir"]                    # 路徑用 /，之後手改比較不會出錯
    assert list(stored["stt"]) == ["model", "response_format", "mime", "send_language", "send_prompt", "timeout_sec"]
    text = raw.decode("utf-8")
    assert hd.TEST_KEY not in text
    assert not any(k in text.lower() for k in ('"key"', "api_key", "authorization", "bearer", "token\""))


def test_saved_file_with_chat_has_the_documented_keys(tmp_path):
    path = tmp_path / "desk.json"
    config.save(hd.config_dict(tmp_path, GW), path)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert list(stored) == ["_說明", "version", "gateway", "allow_http", "port", "data_dir", "stt", "chat"]
    assert list(stored["chat"]) == ["model", "summary_model", "context_tokens", "json_mode", "thinking_off", "thinks",
                                    "timeout_sec"]
    assert config.to_dict(stored) == stored                  # 再整理一次不會變


def test_save_validates_first_and_writes_nothing_when_invalid(tmp_path):
    folder = tmp_path / "not-yet"
    for change in (_set(["gateway"], "https://api.anthropic.com/v1"), _set(["ca_file"], "x"),
                   _set(["chat", "stream_usage"], True), _set(["chat", "model"], "claude-3")):
        d = hd.config_dict(tmp_path, GW)
        change(d)
        with pytest.raises(config.ConfigError):
            config.save(d, folder / "desk.json")
    assert not folder.exists()


def test_save_replaces_an_existing_file_and_cleans_up_when_writing_fails(tmp_path, monkeypatch):
    path = tmp_path / "c" / "desk.json"
    config.save(hd.config_dict(tmp_path, GW, port=8781), path)
    config.save(hd.config_dict(tmp_path, GW, port=8782), path)
    assert config.load(path).port == 8782

    def no_replace(src, dst):
        raise PermissionError("檔案被別的程式開著")
    monkeypatch.setattr(os, "replace", no_replace)
    with pytest.raises(PermissionError):
        config.save(hd.config_dict(tmp_path, GW, port=8783), path)
    assert config.load(path).port == 8782                    # 舊的還在
    assert [p.name for p in path.parent.iterdir()] == ["desk.json"]


def test_a_failed_first_save_does_not_mark_the_pc(tmp_path, monkeypatch):
    def no_replace(src, dst):
        raise PermissionError("no")
    monkeypatch.setattr(os, "replace", no_replace)
    with pytest.raises(PermissionError):
        config.save(hd.config_dict(tmp_path, GW), Path(config.DEFAULT_DIR) / "desk.json")
    assert config.present() is False
    assert list(Path(config.DEFAULT_DIR).iterdir()) == []


@pytest.mark.parametrize("name", ["server.json", "Server.JSON", "server (1).json", "server.json.txt"])
def test_save_never_writes_a_web_version_config_name(tmp_path, name):
    with pytest.raises(config.ConfigError) as got:
        config.save(hd.config_dict(tmp_path, GW), tmp_path / name)
    assert got.value.reason == "bad_path"
    assert not (tmp_path / name).exists()


def test_no_desk_file_name_matches_the_web_version_pattern():
    import fnmatch
    assert not fnmatch.fnmatchcase(config.FILE_NAME, "server*.json*")
    assert fnmatch.fnmatchcase(config.FILE_NAME, config.MARKER)


# ---- 擋 Claude 的那道門 ----
def test_forbid_claude_does_nothing_at_home():
    config.forbid_claude()
    server_config.forbid_claude()


def test_forbid_claude_with_the_process_flag(tmp_path):
    config.activate(hd.fake_cfg())
    assert config.active() is shared.active() is not None
    with pytest.raises(config.DeskBlocked) as got:
        config.forbid_claude()
    assert str(got.value) == config.CLAUDE_BLOCKED == "公司小程式版不會連到 Claude（Anthropic）"
    with pytest.raises(server_config.CompanyBlocked) as got:     # 同一道門：claude.py 呼叫的是這個
        server_config.forbid_claude()
    assert isinstance(got.value, config.DeskBlocked)
    config.deactivate()
    config.forbid_claude()


def test_forbid_claude_with_the_marker(tmp_path, monkeypatch):
    monkeypatch.setenv(config.ENV, str(tmp_path / "desk.json"))
    with pytest.raises(config.DeskBlocked) as got:
        server_config.forbid_claude()
    assert str(got.value).startswith(config.CLAUDE_BLOCKED) and config.ENV in str(got.value)
    monkeypatch.delenv(config.ENV)
    server_config.forbid_claude()
    folder = Path(config.DEFAULT_DIR)
    folder.mkdir(parents=True)
    (folder / "desk.json.txt").write_text("", encoding="utf-8")
    with pytest.raises(config.DeskBlocked) as got:
        server_config.forbid_claude()
    assert str(got.value).startswith(config.CLAUDE_BLOCKED) and str(folder) in str(got.value)


def test_claude_entry_points_stop_before_anything_is_read(monkeypatch, tmp_path):
    """有小程式版的標記：claude.py 每個入口都在載入 Claude 的套件、讀金鑰之前就停。"""
    from meeting_tool import claude
    monkeypatch.setenv(config.ENV, str(tmp_path / "desk.json"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-a-real-key")
    before = "anthropic" in sys.modules
    with pytest.raises(config.DeskBlocked):
        claude.get_client()
    with pytest.raises(config.DeskBlocked):
        claude._create(object(), 1.0)
    assert ("anthropic" in sys.modules) == before


def run_python(code: str, env: dict) -> subprocess.CompletedProcess:
    full = {k: v for k, v in os.environ.items()
            if k.upper() not in ("MEETING_TOOL_DESK", "MEETING_TOOL_SERVER", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL")}
    full.update({"PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8", **env})
    return subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=str(ROOT), env=full, capture_output=True,
                          text=True, encoding="utf-8", timeout=120)


BLOCK_CODE = """
import sys
from meeting_tool import claude, server_config
from meeting_tool.desk import config
assert config.present(), "這個測試要有小程式版的標記"
try:
    claude.get_client()
except server_config.CompanyBlocked as e:
    print("BLOCKED", type(e).__name__, e)
else:
    print("NOT BLOCKED")
print("anthropic" in sys.modules, "keyring" in sys.modules, "httpx" in sys.modules,
      "meeting_tool.desk.gateway" in sys.modules, "meeting_tool.desk.secret" in sys.modules)
"""


def test_get_client_under_a_marker_never_imports_the_sdk_env(tmp_path):
    r = run_python(BLOCK_CODE, {"MEETING_TOOL_DESK": str(tmp_path / "desk.json"), "LOCALAPPDATA": str(tmp_path / "Local"),
                                "MEETING_TOOL_SERVER": ""})
    assert r.returncode == 0, r.stderr
    lines = r.stdout.strip().splitlines()
    assert lines[0].startswith("BLOCKED DeskBlocked 公司小程式版不會連到 Claude（Anthropic）")
    assert lines[1] == "False False False False False"


def test_get_client_under_a_marker_never_imports_the_sdk_folder(tmp_path):
    folder = tmp_path / "Local" / "meeting_tool_desk"
    folder.mkdir(parents=True)
    (folder / "Desk (1).json").write_text("{}", encoding="utf-8")
    r = run_python(BLOCK_CODE, {"LOCALAPPDATA": str(tmp_path / "Local")})
    assert r.returncode == 0, r.stderr
    lines = r.stdout.strip().splitlines()
    assert lines[0].startswith("BLOCKED DeskBlocked 公司小程式版不會連到 Claude（Anthropic）")
    assert str(folder) in lines[0]
    assert lines[1] == "False False False False False"


def test_config_module_needs_only_the_standard_library(tmp_path):
    code = """
import sys
before = set(sys.modules)
import meeting_tool.desk.config as c
new = sorted(m for m in set(sys.modules) - before if not m.startswith("meeting_tool"))
import importlib.util
outside = [m for m in new if "site-packages" in (getattr(sys.modules[m], "__file__", None) or "")]
print(outside)
print(sorted(m for m in sys.modules if m.startswith("meeting_tool")))
print(c.present())
"""
    r = run_python(code, {"LOCALAPPDATA": str(tmp_path / "Local")})
    assert r.returncode == 0, r.stderr
    lines = r.stdout.strip().splitlines()
    assert lines[0] == "[]"
    assert lines[1] == str(["meeting_tool", "meeting_tool.desk", "meeting_tool.desk.config", "meeting_tool.desk.shared",
                            "meeting_tool.server_config"])
    assert lines[2] == "False"
    assert not (tmp_path / "Local").exists()                 # 匯入、問一次，都不會建立任何東西


def test_re_exports_and_constants():
    assert config.SttConfig is shared.SttConfig and config.ChatConfig is shared.ChatConfig
    assert config.activate is shared.activate and config.active is shared.active
    assert config.deactivate is shared.deactivate
    assert (config.ENV, config.FILE_NAME, config.DEFAULT_PORT, config.MIN_CONTEXT) == (
        "MEETING_TOOL_DESK", "desk.json", 8780, 24_000)
    assert issubclass(config.DeskBlocked, server_config.CompanyBlocked)
    assert server_config.EXIT_CONFIG == 78


# ---- 家用版的會議資料夾換一種寫法：照實際的位置比 ----
@pytest.fixture
def home(tmp_path, monkeypatch):
    """把「家用版的會議資料夾」指到暫存資料夾裡真的存在的一個資料夾（不碰專案裡真的那一個）。"""
    real = tmp_path / "a home folder with a long name" / "data"
    real.mkdir(parents=True)
    monkeypatch.setattr(config, "HOME_DATA", real)
    return real


def _junction(link: Path, target: Path) -> bool:
    return subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True).returncode == 0


def _short_name(path: Path) -> str:
    import ctypes
    buf = ctypes.create_unicode_buffer(1024)
    n = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, 1024)
    return buf.value if 0 < n < 1024 else ""


def _reason(tmp_path, data_dir: str) -> str:
    with pytest.raises(config.ConfigError) as got:
        config.parse(hd.config_dict(tmp_path, GW, data_dir=data_dir), tmp_path / "desk.json")
    return got.value.reason


def test_odd_spellings_of_a_folder_are_refused(tmp_path, home):
    """Windows 會把這些寫法當成同一個資料夾，光比文字比不出來：結尾的句點和空白、冒號後面的別名、
    \\\\ 開頭的網路或裝置路徑（\\\\localhost\\D$\\… 其實就是本機的資料夾）。這幾種直接不收。"""
    h = str(home)
    unc = h.replace(":", "$", 1)
    for odd in (h + ".", h + " ", h + "...", h + ". .", h + "::$INDEX_ALLOCATION", h + ":stream", h + ".\\meetings",
                "\\\\?\\" + h, "\\\\.\\" + h, "//?/" + h.replace("\\", "/"), "\\\\localhost\\" + unc, "\\\\127.0.0.1\\" + unc,
                "//fileserver/share/meetings", str(tmp_path / "elsewhere."), str(tmp_path / "x " / "y")):
        assert _reason(tmp_path, odd) == "bad_data_dir", odd
        assert config.odd_spelling(odd), odd
    with pytest.raises(config.ConfigError) as got:
        config.parse(hd.config_dict(tmp_path, GW, data_dir="\\\\localhost\\" + unc), tmp_path / "desk.json")
    assert "不能是 \\\\ 開頭的網路或裝置路徑（會議資料只放在這台電腦的磁碟上）" in str(got.value)
    # 一般的寫法照樣可以：中間有句點或空白的名稱、還不存在的資料夾、相對的 . 和 ..
    for fine in (tmp_path / "data", tmp_path / "v1.2" / "data", tmp_path / "my data" / "meetings", tmp_path / ".hidden",
                 Path(str(tmp_path) + "/a/../b"), Path(str(tmp_path) + "/./c")):
        assert config.odd_spelling(str(fine)) == "", fine
        assert config.parse(hd.config_dict(tmp_path, GW, data_dir=str(fine)), tmp_path / "desk.json").data_dir == fine


@pytest.mark.skipif(sys.platform != "win32", reason="連結和短檔名是 Windows 的東西")
def test_a_link_or_short_name_of_the_home_data_folder_is_refused(tmp_path, home):
    """指到同一個資料夾的連結（junction）、8.3 的短檔名：文字不一樣，但就是家用版的那個資料夾。"""
    assert _reason(tmp_path, str(home)) == "home_data" and _reason(tmp_path, str(home / "meetings")) == "home_data"
    link, upper = tmp_path / "link-to-data", tmp_path / "link-to-parent"
    assert _junction(link, home) and _junction(upper, home.parent)
    for same in (link, link / "meetings" / "7", upper / "data", upper / "data" / "new"):
        assert config.within(same, home) and not config.inside(str(same), str(home))
        assert _reason(tmp_path, str(same)) == "home_data", same
    assert not config.within(upper / "other", home) and not config.within(upper, home)
    assert config.parse(hd.config_dict(tmp_path, GW, data_dir=str(upper / "other")), tmp_path / "desk.json")
    short = _short_name(home)
    if short and short.lower() != str(home).lower():          # 這個磁碟有開短檔名才測得到
        assert "~" in short and _reason(tmp_path, short) == "home_data"
        assert _reason(tmp_path, short + "\\meetings") == "home_data"
    # 只讀資料夾本身的資訊：沒有在裡面建立或留下任何東西
    assert list(home.iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="連結是 Windows 的東西")
def test_a_link_into_onedrive_is_refused(tmp_path, monkeypatch):
    for other in config.ONEDRIVE_ENVS:
        monkeypatch.delenv(other, raising=False)
    cloud = tmp_path / "OneDrive - Company"
    (cloud / "meetings").mkdir(parents=True)
    monkeypatch.setenv("OneDrive", str(cloud))
    link = tmp_path / "looks-local"
    assert _junction(link, cloud / "meetings")
    assert _reason(tmp_path, str(link)) == "onedrive" and _reason(tmp_path, str(link / "data")) == "onedrive"
    assert config.in_onedrive(link) and not config.in_onedrive(tmp_path / "local")


def test_within_never_creates_anything(tmp_path):
    a, b = tmp_path / "not-there" / "x", tmp_path / "also-not-there"
    assert not config.within(a, b) and config.within(b / "y", b) and config.within(b, b)
    assert not a.parent.exists() and not b.exists()


# ---- 名稱只是「看起來像」Claude 的：句子不能說它就是 ----
@pytest.mark.parametrize("name", ["Helsinki-NLP/opus-mt-zh-en", "whisper-opus", "haiku-poem-bot", "claude-3"])
def test_a_name_that_looks_like_claude_is_refused_with_a_true_sentence(name):
    """規則寧可多擋（opus-mt 這種別家的模型也會被擋），所以句子說的是「名稱看起來是」，並且說明這一版的規則和怎麼辦。"""
    with pytest.raises(config.ConfigError) as got:
        config.check_model(name, "stt.model")
    assert got.value.reason == "claude_model"
    assert str(got.value) == (
        f"stt.model 的名稱看起來是 Claude 的模型（{name}）。公司小程式版不會連到 Claude（Anthropic）；"
        "名稱裡有 claude、anthropic，或單獨出現的 sonnet、opus、haiku 的模型這一版都不接受"
        "（真的不是 Claude 的話，請 IT 在模型服務上替它另外取一個名稱）")
    assert f"stt.model 是 Claude 的模型（{name}）" not in str(got.value)
