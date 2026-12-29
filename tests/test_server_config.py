"""公司版的設定檔（server_config.py）：怎麼找到它、每一條內容規則和訊息、讀不到就不啟動、只能連到清單上的位址。

設定檔、資料夾都在 tmp_path；權限用假的後端（helpers/company.py），不讀寫真的 Windows 權限、不碰真的 %LOCALAPPDATA%。
通行碼和「只有你能讀」的規則在 tests/test_company_token.py。
"""
import json
import os

import pytest

from helpers.company import PORT, USERS, company_dict, use_fake_acl, write_config
from meeting_tool import server_config as sc
from meeting_tool.server_config import CompanyBlocked, ConfigError


@pytest.fixture(autouse=True)
def acl(monkeypatch):
    return use_fake_acl(monkeypatch)


def reason(d, tmp_path) -> str:
    """from_dict 拒絕的原因（一定要拒絕）。"""
    with pytest.raises(ConfigError) as e:
        sc.from_dict(d, tmp_path / "server.json")
    return str(e.value)


def load_reason(tmp_path, d, **kw) -> str:
    p = write_config(tmp_path, d)
    with pytest.raises(ConfigError) as e:
        sc.load(p, **kw)
    assert str(e.value) == f"公司設定檔 {p} 有問題：{e.value.reason}"
    return e.value.reason


# ---- 內容：預設值 ----
def test_minimal_config_gets_the_defaults(tmp_path):
    d = company_dict(tmp_path, token_file=...)
    cfg = sc.load(write_config(tmp_path, d))
    assert cfg.path == tmp_path / "co-cfg" / "server.json"
    assert (cfg.port, cfg.tunnel_port, cfg.public_port) == (PORT, None, PORT)
    assert cfg.data_dir == tmp_path / "co-data" and cfg.asr.model_dir == tmp_path / "co-model"
    assert (cfg.asr.device, cfg.asr.device_index, cfg.asr.compute_type) == ("cuda", 0, "int8_float16")
    assert cfg.recorder == {"pump": True, "honor_visibility": False, "echo_cancellation": False, "noise_suppression": False,
                            "auto_gain": True, "silent_warn_sec": 3, "ws_ping_sec": 1, "ws_silent_sec": 15}
    assert cfg.outbound_allow == () and cfg.llm is None
    assert cfg.token_file == sc.default_token_file() == tmp_path / "fence" / "panel-token.txt"   # conftest 的圍欄
    with pytest.raises(Exception):   # 不能改
        cfg.port = 1


def test_every_key_of_the_example_file(tmp_path):
    """server.example.json 的每個欄位都認得（路徑換成暫存資料夾）。"""
    from pathlib import Path
    example = json.loads((Path(sc.__file__).resolve().parent.parent / "server.example.json").read_text(encoding="utf-8"))
    assert set(example) == set(sc.TOP_KEYS) - {"token_file"}
    assert set(example["asr"]) == set(sc.ASR_KEYS) and set(example["recorder"]) == set(sc.REC_KEYS)
    assert example["recorder"] == sc.REC_DEFAULT
    base = company_dict(tmp_path)
    d = {**example, "data_dir": base["data_dir"], "asr": {**example["asr"], "model_dir": base["asr"]["model_dir"]},
         "port": PORT, "tunnel_port": PORT + 1, "token_file": base["token_file"]}
    cfg = sc.load(write_config(tmp_path, d))
    assert (cfg.port, cfg.tunnel_port, cfg.public_port) == (PORT, PORT + 1, PORT + 1) and cfg.llm == {}
    assert cfg.token_file == tmp_path / "co-token" / "panel-token.txt"


def test_tunnel_port_and_recorder_overrides(tmp_path):
    d = company_dict(tmp_path, tunnel_port=19000, recorder={"pump": False, "ws_ping_sec": 0.5, "ws_silent_sec": 8,
                                                             "silent_warn_sec": 60, "_why": "測試"},
                     asr={"model_dir": (tmp_path / "co-model").as_posix(), "device": "cpu", "device_index": 1,
                          "compute_type": "int8"})
    cfg = sc.from_dict(d, tmp_path / "server.json")
    assert cfg.public_port == 19000 and cfg.recorder["pump"] is False and cfg.recorder["auto_gain"] is True
    assert (cfg.recorder["ws_ping_sec"], cfg.recorder["ws_silent_sec"], cfg.recorder["silent_warn_sec"]) == (0.5, 8, 60)
    assert "_why" not in cfg.recorder and list(cfg.recorder) == list(sc.REC_KEYS)
    assert (cfg.asr.device, cfg.asr.device_index, cfg.asr.compute_type) == ("cpu", 1, "int8")


# ---- 內容：每一條規則和訊息 ----
def test_shape_and_required_keys(tmp_path):
    for bad in ([], "x", 3, None):
        assert reason(bad, tmp_path) == "最外層要是 { } 包起來的設定"
    for key in ("version", "port", "data_dir", "asr"):
        assert reason(company_dict(tmp_path, **{key: ...}), tmp_path) == f"缺少必填的「{key}」"
    assert reason(company_dict(tmp_path, asr={}), tmp_path) == "缺少必填的「asr.model_dir」"
    assert reason(company_dict(tmp_path, asr=[]), tmp_path) == "asr 要是 { } 包起來的設定"
    assert reason(company_dict(tmp_path, recorder=[]), tmp_path) == "recorder 要是 { } 包起來的設定"


def test_unknown_keys_are_refused_and_underscore_notes_are_ignored(tmp_path):
    top = "、".join(sc.TOP_KEYS)
    assert reason(company_dict(tmp_path, prot=1), tmp_path) == f"不認得的設定「prot」。可以用的：{top}（備註請用 _ 開頭的名稱）"
    assert top == "version、port、tunnel_port、data_dir、token_file、asr、recorder、outbound_allow、llm"
    m = (tmp_path / "co-model").as_posix()
    assert reason(company_dict(tmp_path, asr={"model_dir": m, "gpu": 0}), tmp_path) == (
        "不認得的設定「asr.gpu」。可以用的：model_dir、device、device_index、compute_type（備註請用 _ 開頭的名稱）")
    assert reason(company_dict(tmp_path, recorder={"agc": True}), tmp_path).startswith("不認得的設定「recorder.agc」。可以用的：pump、")
    d = company_dict(tmp_path, _note="這台是伺服器", asr={"model_dir": m, "_note": {"任何": ["東西"]}},
                     recorder={"_note": 1})
    cfg = sc.from_dict(d, tmp_path / "server.json")
    assert cfg.recorder == sc.REC_DEFAULT


def test_llm_must_be_an_object_but_its_content_is_not_read(tmp_path):
    cfg = sc.from_dict(company_dict(tmp_path, llm={"任何": 1, "base_url": "http://10.0.0.5:8000/v1", "x": [1, {"y": None}]}),
                       tmp_path / "server.json")
    assert cfg.llm["x"] == [1, {"y": None}]
    for bad in ([], "qwen", 1, None, True):
        assert reason(company_dict(tmp_path, llm=bad), tmp_path) == "llm 要是 { } 包起來的設定（這一版還不會用到）"


def test_version_and_ports(tmp_path):
    for bad in (2, 0, "1", 1.0, True, None):
        assert reason(company_dict(tmp_path, version=bad), tmp_path) == f"version 要是 1，現在是 {bad!r}"
    for key in ("port", "tunnel_port"):
        for bad in (1023, 65536, 0, -1, "8765", 8765.0, True, None):
            assert reason(company_dict(tmp_path, **{key: bad}), tmp_path) == f"{key} 要是 1024 到 65535 的整數，現在是 {bad!r}"
        for ok in (1024, 65535):
            sc.from_dict(company_dict(tmp_path, **{key: ok}), tmp_path / "server.json")


def test_paths_must_be_absolute(tmp_path):
    for bad in ("meeting_data", "./data", "", "  ", 5, None, True, ["D:/x"]):
        assert reason(company_dict(tmp_path, data_dir=bad), tmp_path) == f"data_dir 要是完整路徑（例如 D:/meeting_data），現在是 {bad!r}"
        assert reason(company_dict(tmp_path, token_file=bad), tmp_path) == f"token_file 要是完整路徑（例如 D:/meeting_data），現在是 {bad!r}"
        assert reason(company_dict(tmp_path, asr={"model_dir": bad}), tmp_path) == (
            f"asr.model_dir 要是完整路徑（例如 D:/meeting_data），現在是 {bad!r}")


def test_asr_rules(tmp_path):
    m = (tmp_path / "co-model").as_posix()
    asr = lambda **kw: company_dict(tmp_path, asr={"model_dir": m, **kw})   # noqa: E731
    for bad in ("auto", "gpu", "CUDA", "", 0, None, True):   # 這一版沒有 auto
        assert reason(asr(device=bad), tmp_path) == f"asr.device 只能是 cuda、cpu，現在是 {bad!r}"
    for bad in (True, False, -1, 1.0, "0", None):   # true 不能悄悄變成第 1 張顯示卡
        assert reason(asr(device_index=bad), tmp_path) == f"asr.device_index 要是 0 以上的整數，現在是 {bad!r}"
    names = "default、auto、int8、int8_float32、int8_float16、int8_bfloat16、int16、float16、bfloat16、float32"
    for bad in ("float64", "INT8", "", 8, None):
        assert reason(asr(compute_type=bad), tmp_path) == f"asr.compute_type 只能是 {names}，現在是 {bad!r}"
    for ok in sc.COMPUTE_TYPES:
        assert sc.from_dict(asr(compute_type=ok), tmp_path / "server.json").asr.compute_type == ok


def test_recorder_rules(tmp_path):
    rec = lambda **kw: company_dict(tmp_path, recorder=kw)   # noqa: E731
    for key in ("pump", "honor_visibility", "echo_cancellation", "noise_suppression", "auto_gain"):
        for bad in ("false", 0, 1, None, []):
            assert reason(rec(**{key: bad}), tmp_path) == f"recorder.{key} 要是 true 或 false，現在是 {bad!r}"
    for key, lo, hi in (("silent_warn_sec", 1, 60), ("ws_ping_sec", 0.5, 5), ("ws_silent_sec", 8, 120)):
        for bad in (True, False, "3", None, lo - 0.1, hi + 0.1, float("nan")):
            got = reason(rec(**{key: bad}), tmp_path)
            assert got == f"recorder.{key} 要是 {lo} 到 {hi} 的數字，現在是 {bad!r}", (key, bad)
    # ws_silent_sec 至少要是 ws_ping_sec 的 3 倍（面板要漏掉好幾則 ping 才當成斷線）
    too_short = "recorder.ws_silent_sec 至少要是 ws_ping_sec 的 3 倍"
    assert reason(rec(ws_ping_sec=5, ws_silent_sec=14.9), tmp_path) == too_short
    assert reason(rec(ws_ping_sec=3, ws_silent_sec=8.9), tmp_path) == too_short
    assert sc.from_dict(rec(ws_ping_sec=5), tmp_path / "server.json").recorder["ws_silent_sec"] == 15   # 預設的 15 剛好 3 倍
    assert sc.from_dict(rec(ws_ping_sec=3, ws_silent_sec=9), tmp_path / "server.json").recorder["ws_ping_sec"] == 3


def test_outbound_allow_rules(tmp_path):
    ok = ["http://10.0.0.5:8000", "https://qwen.corp.example", "HTTP://Qwen.Corp.Example:8443", "http://[fd00::5]:8000"]
    cfg = sc.from_dict(company_dict(tmp_path, outbound_allow=ok), tmp_path / "server.json")
    assert cfg.outbound_allow == ("http://10.0.0.5:8000", "https://qwen.corp.example", "http://qwen.corp.example:8443",
                                  "http://[fd00::5]:8000")
    for bad in ("http://10.0.0.5:8000/", "http://10.0.0.5:8000/v1", "http://10.0.0.5:8000?x=1", "http://u:p@10.0.0.5",
                "http://u@10.0.0.5", "10.0.0.5:8000", "ftp://10.0.0.5", "http://", "http://10.0.0.5:99999",
                "http://10.0.0.5:8000#x", "", 5, None, ["http://10.0.0.5"]):
        assert reason(company_dict(tmp_path, outbound_allow=[bad]), tmp_path) == (
            f"outbound_allow 的每一項只寫到主機和連接埠（例如 http://10.0.0.5:8000），現在是 {bad!r}"), bad
    assert reason(company_dict(tmp_path, outbound_allow="http://10.0.0.5"), tmp_path).startswith("outbound_allow 的每一項")


# ---- 讀檔 ----
def test_bom_is_accepted_and_broken_json_says_where(tmp_path):
    text = json.dumps(company_dict(tmp_path))
    assert sc.load(write_config(tmp_path, b"\xef\xbb\xbf" + text.encode("utf-8"))).port == PORT   # 記事本存的
    got = load_reason(tmp_path, '{\n  "version": 1,\n  "data_dir": "D:\\meeting_data"\n}')
    assert got == "不是正確的 JSON（第 3 行第 18 欄）。路徑請用 / 不要用 \\，文字要用雙引號"
    assert load_reason(tmp_path, "{'version': 1}").startswith("不是正確的 JSON（第 1 行第 2 欄）。")
    assert load_reason(tmp_path, "").startswith("不是正確的 JSON（第 1 行第 1 欄）。")
    assert load_reason(tmp_path, b"\xff\xfe\x00{") == "讀不到（UnicodeDecodeError）"
    assert load_reason(tmp_path, "[1]") == "最外層要是 { } 包起來的設定"
    with pytest.raises(ConfigError) as e:
        sc.load(tmp_path / "co-cfg" / "nope.json")
    assert e.value.reason == "找不到這個檔"


def test_a_repeated_key_is_refused_at_any_level(tmp_path):
    text = json.dumps(company_dict(tmp_path))
    assert load_reason(tmp_path, text[:-1] + ', "port": 9000}') == "「port」寫了兩次"
    m = (tmp_path / "co-model").as_posix()
    twice = text.replace('"asr": {', '"asr": {"device": "cpu", "device": "cuda", ', 1)
    assert twice != text and m in twice
    assert load_reason(tmp_path, twice) == "「device」寫了兩次"
    assert load_reason(tmp_path, text[:-1] + ', "llm": {"a": {"b": 1, "b": 2}}}') == "「b」寫了兩次"   # 不讀內容的 llm 也一樣


def test_folders_are_checked_when_loading(tmp_path, acl):
    d = company_dict(tmp_path)
    gone = (tmp_path / "nope").as_posix()
    assert load_reason(tmp_path, {**d, "data_dir": gone}) == (
        f"data_dir 指到的資料夾不存在：{tmp_path / 'nope'}。請先建立，或改成正確的路徑")
    a_file = tmp_path / "a-file"
    a_file.write_text("x")
    assert load_reason(tmp_path, {**d, "data_dir": a_file.as_posix()}).startswith("data_dir 指到的資料夾不存在：")
    assert load_reason(tmp_path, {**d, "asr": {"model_dir": gone}}) == f"asr.model_dir 指到的資料夾不存在：{tmp_path / 'nope'}"
    for name in ("model.bin", "config.json", "tokenizer.json"):
        (tmp_path / "co-model" / name).unlink()
        assert load_reason(tmp_path, d) == (
            f"asr.model_dir 裡找不到 {name}：{tmp_path / 'co-model'}（要放 Breeze-ASR-25 轉好的模型）")
        (tmp_path / "co-model" / name).touch()
    assert load_reason(tmp_path, {**d, "token_file": (tmp_path / "nope" / "t.txt").as_posix()}) == (
        f"token_file 所在的資料夾不存在，或不是只有你能讀寫：{tmp_path / 'nope'}（找不到這個資料夾）。"
        "請拿掉 token_file 這一行（用預設位置），或放到只有你能讀寫的資料夾")
    cfg = sc.load(write_config(tmp_path, d))
    assert sorted(p.name for p in cfg.data_dir.iterdir()) == []   # 試寫的檔刪掉了


def test_data_dir_must_be_writable(tmp_path, monkeypatch):
    d = company_dict(tmp_path)
    monkeypatch.setattr(sc, "_writable", lambda folder: False)
    assert load_reason(tmp_path, d) == f"data_dir 不能寫入：{tmp_path / 'co-data'}"


def test_the_default_token_folder_may_be_missing_but_must_be_private_when_it_exists(tmp_path, acl):
    d = company_dict(tmp_path, token_file=...)
    folder = sc.default_token_file().parent
    assert not folder.exists()
    assert sc.load(write_config(tmp_path, d)).token_file == folder / "panel-token.txt"
    assert not folder.exists()                      # 讀設定不會建立它
    folder.mkdir(parents=True)
    acl.set(folder, extra=[(0, 3, 0x1200A9, USERS)])
    got = load_reason(tmp_path, d)
    assert got.startswith(f"放通行碼的資料夾不是只有你能讀寫：{folder}（BUILTIN\\Users 也能用）")
    assert sc.load(write_config(tmp_path, d), privacy=False).port == PORT   # protect 用的：不檢查「只有你能讀」


# ---- 怎麼找到設定檔 ----
@pytest.fixture
def home(tmp_path, monkeypatch):
    """假的程式資料夾（pyproject.toml 旁邊）：DEFAULT_PATH 指到裡面的 server.json。"""
    root = tmp_path / "program"
    (root / "meeting_tool").mkdir(parents=True)
    monkeypatch.setattr(sc, "DEFAULT_PATH", root / "server.json")
    sc.reset()
    return root


def test_no_file_is_home_mode(home):
    (home / "server.example.json").write_text("{}")          # 範例檔不算
    (home / "pyproject.toml").write_text("")
    (home / "servers.md").write_text("")
    (home / "server.json.d").mkdir()                          # 資料夾不算
    (home / "meeting_tool" / "server.py").write_text("")
    assert sc.config_path() is None and sc.current() is None and sc.company_mode() is False
    sc.forbid_claude()
    sc.check_outbound("https://api.anthropic.com/v1/messages")   # 家用模式：什麼都不做


EXAMPLE_COPIES = ["server.example - 複製.json", "server.example - Copy.json", "server.example (1).json",
                  "server.example.json.bak", "server.example.json~", "server.example.json.txt", "Server.Example.JSON.orig",
                  "server.example"]


@pytest.mark.parametrize("name", EXAMPLE_COPIES)
def test_a_copy_of_the_example_file_is_still_home_mode(home, tmp_path, name):
    """範例檔本來就在程式資料夾：檔案總管複製一份、編輯器留下備份，家用模式不能因此變成「設定有問題」。
    內容就算是一份完整的公司設定也一樣（要用就得改名成 server.json）。"""
    (home / "server.example.json").write_text("{}")
    (home / name).write_text(json.dumps(company_dict(tmp_path)), encoding="utf-8")
    assert sc._near_miss() is None
    assert sc.config_path() is None and sc.current() is None and sc.company_mode() is False
    sc.forbid_claude()
    sc.check_outbound("https://api.anthropic.com/v1/messages")


def test_a_real_near_miss_is_still_found_next_to_example_copies(home, tmp_path):
    """範例檔的複本不算，但不會蓋掉旁邊真的打錯檔名的設定檔。"""
    for name in EXAMPLE_COPIES:
        (home / name).write_text("{}")
    (home / "server.json.txt").write_text("{}")
    with pytest.raises(ConfigError, match="檔名要剛好是 server.json"):
        sc.config_path()
    assert sc._near_miss() == home / "server.json.txt" and sc.company_mode() is True


def test_the_fixed_path_is_company_mode_and_the_result_is_cached(home, tmp_path):
    (home / "server.json").write_text(json.dumps(company_dict(tmp_path)), encoding="utf-8")
    assert sc.config_path() == home / "server.json"
    cfg = sc.current()
    assert cfg is not None and cfg.path == home / "server.json" and sc.company_mode()
    (home / "server.json").unlink()
    assert sc.current() is cfg                # 讀到之後整個程式共用一份
    sc.reset()
    assert sc.current() is None


@pytest.mark.parametrize("name", ["server.json.txt", "server (1).json", "Server.JSON.bak", "server-copy.json", "server.txt",
                                  "server", "meeting_tool/server.json"])
def test_near_miss_names_are_errors(home, tmp_path, name):
    p = home / name
    p.write_text(json.dumps(company_dict(tmp_path)), encoding="utf-8")
    with pytest.raises(ConfigError) as e:
        sc.config_path()
    assert str(e.value) == (f"找到 {p}，但公司設定檔的檔名要剛好是 server.json，而且放在 {home}。"
                            "請改好檔名；如果它不是設定檔，請改成別的名字")
    with pytest.raises(ConfigError):
        sc.current()
    assert sc.company_mode() is True          # 檔名差一點也算公司模式：不能當成家用
    with pytest.raises(CompanyBlocked, match="公司設定檔有問題，不連到 Claude"):
        sc.forbid_claude()
    p.rename(home / "server.json")            # 改好檔名就好了（錯誤不會被記住）
    assert sc.current().port == PORT


def test_the_right_name_wins_over_a_near_miss(home, tmp_path):
    (home / "server.json").write_text(json.dumps(company_dict(tmp_path)), encoding="utf-8")
    (home / "server.json.bak").write_text("{}")
    assert sc.config_path() == home / "server.json"


def test_env_var_overrides_and_a_missing_file_is_an_error(home, tmp_path, monkeypatch):
    p = write_config(tmp_path, company_dict(tmp_path, port=PORT + 5))
    monkeypatch.setenv(sc.ENV, str(p))
    (home / "server.json.txt").write_text("{}")   # 有環境變數就不看旁邊的檔
    assert sc.config_path() == p and sc.current().port == PORT + 5
    sc.reset()
    missing = tmp_path / "co-cfg" / "missing.json"
    monkeypatch.setenv(sc.ENV, str(missing))
    with pytest.raises(ConfigError) as e:
        sc.current()
    assert str(e.value) == f"公司設定檔 {missing} 有問題：找不到這個檔（環境變數 MEETING_TOOL_SERVER 指到它）"
    assert sc.company_mode() is True          # 不會退回家用模式
    monkeypatch.setenv(sc.ENV, "")            # 空的等於沒設
    (home / "server.json.txt").unlink()
    assert sc.current() is None


def test_a_broken_file_is_an_error_every_time_not_home_mode(home):
    (home / "server.json").write_text("{", encoding="utf-8")
    for _ in range(2):
        with pytest.raises(ConfigError, match="不是正確的 JSON"):
            sc.current()
    assert sc.company_mode() is True


# ---- 只能連到清單上的位址 ----
def test_check_outbound(home, tmp_path):
    sc.check_outbound("https://anything.example/x")   # 家用：不管
    (home / "server.json").write_text(json.dumps(company_dict(
        tmp_path, outbound_allow=["http://10.0.0.5:8000", "https://qwen.corp.example"])), encoding="utf-8")
    sc.reset()
    sc.check_outbound("http://10.0.0.5:8000/v1/chat/completions?x=1")
    sc.check_outbound("HTTPS://QWEN.corp.example/v1")
    for url, origin in (("http://10.0.0.5:8001/v1", "http://10.0.0.5:8001"), ("https://10.0.0.5:8000/", "https://10.0.0.5:8000"),
                        ("http://10.0.0.5/v1", "http://10.0.0.5"), ("https://api.anthropic.com/v1/messages", "https://api.anthropic.com"),
                        ("http://qwen.corp.example/", "http://qwen.corp.example"),
                        ("http://10.0.0.5:8000@evil.example/", "http://evil.example")):
        with pytest.raises(CompanyBlocked) as e:
            sc.check_outbound(url)
        assert str(e.value) == f"公司版不連到 {origin}（不在 outbound_allow 清單上）"
    (home / "server.json").write_text("{", encoding="utf-8")
    sc.reset()
    with pytest.raises(CompanyBlocked, match="公司設定檔有問題"):   # 設定壞了：一律不連
        sc.check_outbound("http://10.0.0.5:8000/v1")


def test_forbid_claude_in_company_mode(home, tmp_path):
    (home / "server.json").write_text(json.dumps(company_dict(tmp_path)), encoding="utf-8")
    with pytest.raises(CompanyBlocked) as e:
        sc.forbid_claude()
    assert str(e.value) == "公司版不會連到 Claude（Anthropic）" and isinstance(e.value, RuntimeError)


# ---- 命令列 ----
@pytest.mark.parametrize("cmd", [["check"], ["check", "--asr"], ["protect"], ["url"], ["rotate"]])
def test_cli_without_a_config_exits_78(home, capsys, cmd):
    with pytest.raises(SystemExit) as e:
        sc.main(cmd)
    assert e.value.code == 78
    out, err = capsys.readouterr()
    assert out == "" and err.strip() == f"找不到公司設定檔：{home / 'server.json'}（或環境變數 MEETING_TOOL_SERVER 指到的檔）"


@pytest.mark.parametrize("cmd", [["check"], ["protect"], ["url"], ["rotate"]])
def test_cli_with_a_bad_config_exits_78(home, capsys, cmd):
    (home / "server.json.txt").write_text("{}")
    with pytest.raises(SystemExit) as e:
        sc.main(cmd)
    assert e.value.code == 78
    out, err = capsys.readouterr()
    assert out == "" and "檔名要剛好是 server.json" in err


def test_cli_check_prints_a_summary_without_the_token(home, tmp_path, capsys):
    from helpers.company import TOKEN, put_token
    d = company_dict(tmp_path, tunnel_port=PORT + 1)
    (home / "server.json").write_text(json.dumps(d), encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        sc.main(["check"])
    out, err = capsys.readouterr()
    assert e.value.code == 0 and err == ""
    lines = out.splitlines()
    assert lines[0] == f"公司設定檔：{home / 'server.json'}"
    assert f"  面板網址：http://localhost:{PORT + 1}/" in lines and f"  會議資料：{tmp_path / 'co-data'}" in lines
    assert "  資料夾只有你能讀：是" in lines and lines[-1] == "結果：設定沒有問題"
    assert any(x.startswith("  通行碼：還沒建立") for x in lines)
    put_token(sc.load(home / "server.json"))
    with pytest.raises(SystemExit) as e:
        sc.main(["check"])
    out, err = capsys.readouterr()
    assert e.value.code == 0 and "  通行碼：已建立" in out.splitlines() and TOKEN not in out + err


def test_cli_check_asr_uses_the_loader_and_reports(home, tmp_path, capsys, monkeypatch):
    (home / "server.json").write_text(json.dumps(company_dict(
        tmp_path, asr={"model_dir": (tmp_path / "co-model").as_posix(), "device": "cpu", "device_index": 2,
                       "compute_type": "int8"})), encoding="utf-8")
    seen = []

    class Loaded:   # 假的：不載入真的模型
        class model:
            class model:
                device, compute_type = "cpu", "int8"

    monkeypatch.setattr(sc, "_load_asr", lambda cfg: (seen.append(cfg.asr), Loaded())[1])
    with pytest.raises(SystemExit) as e:
        sc.main(["check", "--asr"])
    out, err = capsys.readouterr()
    assert e.value.code == 0 and err == ""
    assert [(a.device, a.device_index, a.compute_type) for a in seen] == [("cpu", 2, "int8")]
    assert "辨識模型載入成功：用的是 cpu（第 2 個），int8" in out.splitlines()

    def boom(cfg):
        raise ValueError("Requested int8_float16 compute type, but the target device or backend do not support it")
    monkeypatch.setattr(sc, "_load_asr", boom)
    with pytest.raises(SystemExit) as e:
        sc.main(["check", "--asr"])
    out, err = capsys.readouterr()
    assert e.value.code == 1 and "結果：設定沒有問題" not in out
    assert err.splitlines() == ["辨識模型載入失敗：ValueError: Requested int8_float16 compute type, but the target device or "
                                "backend do not support it", "請把 asr.compute_type 改成 float16 或 int8 再試"]


def test_cli_check_without_asr_never_loads_the_model(home, tmp_path, capsys, no_real_side_effects):
    (home / "server.json").write_text(json.dumps(company_dict(tmp_path)), encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        sc.main(["check"])
    assert e.value.code == 0 and no_real_side_effects == []
    assert "載入辨識模型" not in capsys.readouterr().out


def test_nothing_here_touched_the_real_places(tmp_path):
    assert tmp_path in sc.DEFAULT_PATH.parents and tmp_path in sc.default_token_file().parents
    assert sc.ENV not in os.environ
