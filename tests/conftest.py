"""所有測試共用的圍欄：一律不碰真的辨識模型、收音裝置、Claude、電腦的視窗、tailscale 指令、讓電腦不睡的 kernel32。

每個測試要用的假物件自己注入（create_app 的 recognizer_factory、devices_factory 這些）。沒注入、一路走到
server 的預設值時，這裡換上的會丟 AssertionError；程式自己可能用 except Exception 接住（例如開始會議失敗只回 500），
所以另外記下來，測試結束時一樣算失敗。這樣不靠每個測試檔自己記得擋，改壞檢查或漏注入都不會真的載入第二份辨識模型、
開真的收音裝置或連網。

公司版（server.json）：開發的電腦上就算真的有 server.json、設了 MEETING_TOOL_SERVER，測試也不會變成公司模式；
預設的通行碼檔、會議資料都在每個測試自己的暫存資料夾裡（各測試檔自己的 data_dir 之後才執行，照樣蓋過）。
公司模式的 main() 會改 MEETING_TOOL_DATA、HF_HUB_OFFLINE：在這裡先登記，測試結束時還原。

公司小程式版（meeting_tool/desk）：開發用的電腦通常是家用版，測試絕不能碰真的小程式版設定資料夾
（%LOCALAPPDATA%\\meeting_tool_desk，有設定檔在那裡家用版就不啟動）、真的 Windows 認證管理員、真的模型服務、
這台電腦真的 Claude 金鑰狀態、真的瀏覽器。
- 連線：desk.shared.TEST_GUARD 換成「主機不是本機就丟例外」，gateway 送出每個請求之前都會問它，打錯網址也連不出去。
- 「這個程式是小程式版」的標記：每個測試前後都清掉；環境變數 MEETING_TOOL_DESK 一律拿掉。
- config、secret、setup、vad 各自的圍欄：模組裡那個名稱一定要有
  （改了名稱就每個測試都失敗，不會留下一道什麼都沒擋到的圍欄）。原本的函式留在圍欄的 __wrapped__，
  真的要用的測試（例如 tests/test_desk_vad.py）自己換回來。
- 故意撞圍欄的測試：收下 no_real_side_effects（就是那份紀錄），確認撞到之後自己清掉（hits.clear()）。
"""
import importlib
import importlib.util
import webbrowser

import pytest

from meeting_tool import power as power_mod
from meeting_tool import remote as remote_mod
from meeting_tool import server as server_mod
from meeting_tool import server_config
from meeting_tool.desk import shared as desk_shared

DESK_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")   # 測試只准連這幾個（假的模型服務都開在本機的臨時連接埠）
# 公司小程式版各模組的圍欄：（模組, 名稱, 擋的是什麼）
DESK_FENCES = (("meeting_tool.desk.secret", "_backend", "碰真的 Windows 認證管理員（小程式版的金鑰）"),
               ("meeting_tool.desk.setup", "_home_key_status", "讀這台電腦真的 Claude 金鑰狀態"),
               ("meeting_tool.desk.vad", "session", "載入真的語音偵測模型"))
_desk_modules: dict = {}


def desk_module(name: str):
    """小程式版的模組；檔案不存在是 None。找到了就記著，不用每個測試都找一次。"""
    if name not in _desk_modules:
        if importlib.util.find_spec(name) is None:
            return None
        _desk_modules[name] = importlib.import_module(name)
    return _desk_modules[name]


@pytest.fixture(autouse=True)
def no_real_side_effects(monkeypatch, tmp_path):
    hits: list[str] = []

    def fence(what):
        def refuse(*a, **kw):
            hits.append(what)
            raise AssertionError(f"測試不可以{what}：請注入假的")
        return refuse

    monkeypatch.setattr(server_mod, "_default_recognizer", fence("載入真的辨識模型"))
    monkeypatch.setattr(server_mod, "_default_devices", fence("開真的收音裝置"))
    monkeypatch.setattr(server_mod, "_default_probe", fence("偵測真的收音裝置"))
    monkeypatch.setattr(server_mod, "_default_cloud", fence("連到 Claude"))
    monkeypatch.setattr(server_mod, "_default_summarizer", fence("連到 Claude 產生會後摘要"))
    monkeypatch.setattr(server_mod._WindowCapture, "windows", fence("列出電腦上真的視窗"))
    monkeypatch.setattr(server_mod._WindowCapture, "source", fence("擷取電腦上真的視窗"))
    monkeypatch.setattr(remote_mod, "_run", fence("執行真的 tailscale 指令"))
    # 手機收音、從遠端開始的會議會讓電腦不睡（power.KeepAwake）：沒注入假的 kernel32 就會走到這裡
    monkeypatch.setattr(power_mod, "_load_kernel32", fence("呼叫真的 kernel32（讓電腦不睡）"))
    # 公司版：預設值會照 server.json 載入真的辨識模型
    monkeypatch.setattr(server_mod, "_company_recognizer", fence("照公司設定載入真的辨識模型"))
    monkeypatch.setattr(server_mod, "_company_hotword_counter", fence("讀公司設定的辨識模型資料夾"))
    monkeypatch.setattr(server_config, "_load_asr", fence("照公司設定載入真的辨識模型（check --asr）"))
    monkeypatch.delenv(server_config.ENV, raising=False)
    monkeypatch.setattr(server_config, "DEFAULT_PATH", tmp_path / "fence" / "server.json")
    monkeypatch.setattr(server_config, "default_token_file", lambda: tmp_path / "fence" / "panel-token.txt")
    monkeypatch.setenv("MEETING_TOOL_DATA", str(tmp_path / "fence-data"))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")

    # ---- 公司小程式版 ----
    def desk_guard(host):
        if host not in DESK_LOCAL_HOSTS:
            hits.append("連到本機以外的模型服務")
            raise AssertionError(f"測試不可以連到本機以外的模型服務（{host}）：請用假的")

    def desk_fence(mod, name, what):
        refuse = fence(what)
        refuse.__wrapped__ = getattr(mod, name)   # 模組在、名稱不在：AttributeError，每個測試都失敗
        monkeypatch.setattr(mod, name, refuse, raising=True)

    monkeypatch.setattr(desk_shared, "TEST_GUARD", desk_guard)
    monkeypatch.delenv("MEETING_TOOL_DESK", raising=False)
    monkeypatch.setattr(webbrowser, "open", fence("開真的瀏覽器"))
    desk_config = desk_module("meeting_tool.desk.config")
    if desk_config is not None:
        monkeypatch.setattr(desk_config, "DEFAULT_DIR", tmp_path / "fence" / "desk", raising=True)
    for mod_name, attr, what in DESK_FENCES:
        mod = desk_module(mod_name)
        if mod is not None:
            desk_fence(mod, attr, what)
    desk_shared.deactivate()
    server_config.reset()
    yield hits
    server_config.reset()
    desk_shared.deactivate()
    assert not hits, f"測試走到了真的東西：{'、'.join(dict.fromkeys(hits))}"
