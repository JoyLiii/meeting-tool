"""tests/conftest.py 的圍欄真的裝上了：每個預設值都已經換成圍欄。只看是哪個函式，不呼叫任何一個。"""
from meeting_tool import power as power_mod
from meeting_tool import remote as remote_mod
from meeting_tool import server as server_mod
from meeting_tool import server_config
from meeting_tool import store as st

FENCED = [(server_mod, "_default_recognizer"), (server_mod, "_default_devices"), (server_mod, "_default_probe"),
          (server_mod, "_default_cloud"), (server_mod, "_default_summarizer"), (server_mod._WindowCapture, "windows"),
          (server_mod._WindowCapture, "source"), (remote_mod, "_run"), (power_mod, "_load_kernel32"),
          (server_mod, "_company_recognizer"), (server_mod, "_company_hotword_counter"), (server_config, "_load_asr")]


def test_every_default_is_fenced(no_real_side_effects):
    assert no_real_side_effects == []
    not_fenced = [name for owner, name in FENCED
                  if not getattr(owner, name).__qualname__.startswith("no_real_side_effects.<locals>.fence")]
    assert not_fenced == []


def test_company_config_is_fenced(no_real_side_effects, tmp_path):
    """開發的電腦上真的有 server.json 也不會把測試變成公司模式；會議資料、預設的通行碼檔都在暫存資料夾裡。"""
    import os
    assert server_config.ENV not in os.environ
    assert server_config.current() is None and not server_config.company_mode()
    assert tmp_path in server_config.DEFAULT_PATH.parents
    assert tmp_path in server_config.default_token_file().parents
    assert tmp_path in st.data_root().parents
    assert os.environ["HF_HUB_OFFLINE"] == "1"
    server_config.forbid_claude()   # 家用模式：什麼都不做
