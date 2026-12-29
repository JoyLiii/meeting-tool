"""tests/conftest.py 替公司小程式版加的圍欄真的裝上了，而且真的擋得住。

和 tests/test_conftest_fence.py 同一個想法。差別是這裡有幾個測試會故意撞圍欄：撞到的紀錄確認之後自己清掉
（no_real_side_effects 就是那份紀錄；沒清的話測試結束時一樣算失敗）。

shared.py 的三道之外，config、secret、setup、gateway、vad 各有自己的圍欄；這個檔不能有任何略過的測試。
"""
import importlib
import os
import socket
import sys
import webbrowser
from pathlib import Path

import pytest

from meeting_tool.desk import shared

from helpers.desk import TEST_KEY

FENCE = "no_real_side_effects.<locals>."          # 圍欄都是那個 fixture 裡面定義的函式
REAL_LOOKING = r"C:\Users\someone\AppData\Local\meeting_tool_desk\desk.json"


def mod(name: str):
    return importlib.import_module(f"meeting_tool.desk.{name}")


@pytest.fixture(scope="module", autouse=True)
def a_pc_that_has_the_variable():
    """假裝這台電腦真的設了 MEETING_TOOL_DESK（指向一個不存在的地方）：圍欄要在每個測試開始前把它拿掉。
    範圍是整個檔，所以比圍欄（每個測試一次）早設好；這個檔跑完就還原。"""
    old = os.environ.get("MEETING_TOOL_DESK")
    os.environ["MEETING_TOOL_DESK"] = REAL_LOOKING
    yield
    if old is None:
        os.environ.pop("MEETING_TOOL_DESK", None)
    else:
        os.environ["MEETING_TOOL_DESK"] = old


def fenced(owner, name: str) -> bool:
    return getattr(owner, name).__qualname__.startswith(FENCE)


# ---- 從一開始就有的三道（shared.py）----
def test_the_variable_is_removed_for_every_test():
    assert "MEETING_TOOL_DESK" not in os.environ


def test_guard_lets_local_hosts_through_and_refuses_everything_else(no_real_side_effects):
    guard = shared.TEST_GUARD
    assert guard is not None and guard.__qualname__.startswith(FENCE)
    for host in ("127.0.0.1", "localhost", "::1"):
        guard(host)
    assert no_real_side_effects == []
    outside = ["llm.example.internal", "api.anthropic.com", "192.0.2.1", "127.0.0.2", "localhost.example.com", ""]
    for host in outside:
        with pytest.raises(AssertionError):
            guard(host)
    assert no_real_side_effects == ["連到本機以外的模型服務"] * len(outside)
    no_real_side_effects.clear()   # 故意撞的：確認過了


def test_flag_step_1_a_test_that_forgets_to_clean_up():
    shared.activate({"假的設定": True})
    assert shared.active() is not None          # 故意不清掉：下一個測試要看到乾淨的


def test_flag_step_2_the_next_test_starts_clean():
    assert shared.active() is None


def test_browser_is_fenced(no_real_side_effects):
    assert fenced(webbrowser, "open")
    with pytest.raises(AssertionError):
        webbrowser.open("http://127.0.0.1:1/#token=x")
    assert no_real_side_effects == ["開真的瀏覽器"]
    no_real_side_effects.clear()


def test_the_fence_list_is_the_one_this_file_checks():
    """conftest 的清單多了一項，這個檔就要多一個測試。"""
    conftest = sys.modules["conftest"]
    assert sorted((m, a) for m, a, _ in conftest.DESK_FENCES) == [
        ("meeting_tool.desk.secret", "_backend"), ("meeting_tool.desk.setup", "_home_key_status"),
        ("meeting_tool.desk.vad", "session")]
    assert conftest.DESK_LOCAL_HOSTS == ("127.0.0.1", "localhost", "::1")


# ---- 各模組自己的圍欄 ----
def test_config_folder_is_a_temp_folder_and_the_variable_name_matches(tmp_path):
    config = mod("config")
    assert config.ENV == "MEETING_TOOL_DESK"                    # 圍欄拿掉的就是程式讀的那一個
    assert tmp_path in Path(config.DEFAULT_DIR).parents
    real = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "meeting_tool_desk"
    assert Path(config.DEFAULT_DIR) != real
    assert config.present() is False                            # 跑測試的電腦在測試裡不是小程式版
    assert not Path(config.DEFAULT_DIR).exists()                # 問了也不會建立資料夾
    assert tmp_path in Path(config.config_path()).parents
    config.forbid_claude()                                      # 家用：什麼都不做


def test_credential_manager_is_fenced(no_real_side_effects):
    secret = mod("secret")
    assert fenced(secret, "_backend") and callable(secret._backend.__wrapped__)
    assert not secret._backend.__wrapped__.__qualname__.startswith(FENCE)   # 原本的留著，真的要用的測試拿得回來
    with pytest.raises(AssertionError):
        secret._backend()
    assert no_real_side_effects == ["碰真的 Windows 認證管理員（小程式版的金鑰）"]
    no_real_side_effects.clear()


def test_home_key_status_is_fenced(no_real_side_effects):
    setup = mod("setup")
    assert fenced(setup, "_home_key_status") and callable(setup._home_key_status.__wrapped__)
    with pytest.raises(AssertionError):
        setup._home_key_status()
    assert no_real_side_effects == ["讀這台電腦真的 Claude 金鑰狀態"]
    no_real_side_effects.clear()


def test_voice_model_is_fenced_and_can_be_put_back(no_real_side_effects, monkeypatch):
    vad = mod("vad")
    assert fenced(vad, "session")
    real = vad.session.__wrapped__
    assert callable(real) and not getattr(real, "__qualname__", "").startswith(FENCE)
    with pytest.raises(AssertionError):
        vad.session()
    with pytest.raises(AssertionError):
        vad.segmenter_factory()                                 # 工廠也是透過同一個名稱拿模型
    assert no_real_side_effects == ["載入真的語音偵測模型"] * 2
    no_real_side_effects.clear()
    monkeypatch.setattr(vad, "session", real)                   # tests/test_desk_vad.py 的做法
    assert vad.session is real


def test_real_gateway_asks_the_guard_before_anything_leaves(no_real_side_effects, monkeypatch):
    """真的 Gateway 指到本機以外的位址：送出之前就被圍欄擋下，連線一次都沒有試。
    位址是文件範例用的網段（192.0.2.0/24），連線本身也另外擋住，圍欄就算壞了也不會真的連出去。"""
    gateway, secret = mod("gateway"), mod("secret")
    tried: list = []

    def no_connect(self, address, *a, **kw):
        tried.append(address)
        raise OSError("測試不可以連出去")
    monkeypatch.setattr(socket.socket, "connect", no_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", no_connect)
    gw = gateway.from_parts("http://192.0.2.1:9/v1", secret.Secret(TEST_KEY), True)
    try:
        with pytest.raises(Exception) as got:
            gw.models(timeout=2.0)
    finally:
        gw.close()
    assert no_real_side_effects == ["連到本機以外的模型服務"]
    assert tried == []
    assert TEST_KEY not in str(got.value) + repr(got.value)
    no_real_side_effects.clear()
