"""面板的遠端模式：遠端的 GET / 有 data-remote，電腦的沒有，而且電腦面板不載入任何外部的 .js。

面板裡的行為（通行碼、WebSocket 的關閉碼、收音列、iPhone 的分頁…）在 tests/js/panel.test.js 用 node 跑；
這裡看伺服器送出去的頁面，和兩段 JavaScript 的語法（沒有 node 就跳過語法檢查）。
不開真的連接埠、不執行真的 tailscale、不開收音裝置：沿用 test_remote_gate 的假物件。
"""
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from meeting_tool.server import CSP, INDEX, STATIC, create_app
from test_remote_gate import PC, PCH, RH, SAFE, make, no_real_tailscale  # noqa: F401

REMOTE_JS = STATIC / "remote.js"


def panel_script(html: str) -> str:
    return html[html.index("<script>") + len("<script>"):html.rindex("</script>")]


def test_remote_page_is_marked_and_pc_page_loads_no_script_files():
    app, c = make()
    remote = c.get("/", headers=RH)
    pc = c.get(PC + "/", headers=PCH)
    assert remote.status_code == pc.status_code == 200
    assert '<html data-remote="1"' in remote.text
    assert "data-remote" not in pc.text
    for page in (remote.text, pc.text):
        assert not re.search(r"<script[^>]*\bsrc\s*=", page, re.I)     # 檔案裡只有一段內嵌的程式
        assert page.count("<script>") == 1 and page.count("</script>") == 1
        assert "https://" not in page
    # 電腦面板的 CSP 沒有 script-src 'self'：就算程式出錯想載入 recorder.js 也會被瀏覽器擋下
    assert pc.headers["content-security-policy"] == CSP and "script-src 'self'" not in CSP
    # 沒有開遠端的電腦面板也一樣
    plain = TestClient(create_app(8765, "t0ken", **SAFE), base_url=PC).get("/")
    assert plain.text == pc.text and "data-remote" not in plain.text


def test_remote_mode_is_decided_only_by_the_attribute():
    html = INDEX.read_text(encoding="utf-8")
    js = panel_script(html)
    assert 'const REMOTE = document.documentElement.dataset.remote === "1";' in js
    assert "data-remote" not in html                                     # test_remote_gate：檔案本身不標
    # 遠端的檔案、通行碼的網址只在 startRemote／remoteToken 裡出現（電腦面板不會走到）
    loader = js[js.index("function loadRemoteScripts("):js.index("function initRec(")]
    outside = js.replace(loader, "")
    assert '"/recorder.js"' in loader and '"/remote.js"' in loader
    assert "/recorder.js" not in outside and "/remote.js" not in outside
    assert "loadRemoteScripts();" in js[js.index("function startRemote("):]
    assert js.count("loadRemoteScripts();") == 1                         # 只有 startRemote 呼叫
    assert js.count('"/api/remote/token"') == 1
    assert '"X-Remote": "1"' in js
    # 通行碼不放網址、不存起來
    assert not re.search(r"(localStorage|sessionStorage)\.setItem\([^)]*TOKEN", js.split("// ---- 手機、平板")[1])


def test_remote_js_is_served_only_remotely_and_has_no_outside_links():
    app, c = make()
    assert c.get("/remote.js", headers=RH).content == REMOTE_JS.read_bytes()
    assert c.get(PC + "/remote.js", headers=PCH).status_code == 404
    src = REMOTE_JS.read_text(encoding="utf-8")
    assert "https://" not in src and "http://" not in src
    assert "innerHTML" not in src and "eval(" not in src                # 文字一律用 textContent
    assert "window.MTPanel" in src


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("沒有 node：語法檢查要裝 Node.js 才跑得了")
    return node


def test_panel_and_remote_js_syntax(tmp_path):
    script = tmp_path / "panel.js"
    script.write_text(panel_script(INDEX.read_text(encoding="utf-8")), encoding="utf-8")
    for path in (script, REMOTE_JS):
        r = subprocess.run([_node(), "--check", str(path)], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
        assert r.returncode == 0, (path.name, r.stderr)
