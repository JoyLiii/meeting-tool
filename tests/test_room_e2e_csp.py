"""遠端頁面的 CSP 多允許 script-src blob:（recorder.js 先抓好 rec-worklet.js 做成 Blob 網址，離線時換新的 AudioContext 也載得到）。
電腦面板的 CSP 一個字都不變；遠端的只有 script-src 多了 blob:（和本來就多的 'self'、連回同一個名稱），其他指令和電腦的一樣。
經過真的 HTTP（uvicorn、臨時連接埠、假的 tailscale serve）拿回應標頭。"""
import httpx

from helpers.e2e import HOST, Server, VTime, default_opts
from meeting_tool.server import CSP, CSP_REMOTE
from test_live import data_dir  # noqa: F401  （每個測試自己的資料夾）

PC_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src blob:; "
          "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def directives(csp: str) -> dict[str, list[str]]:
    out = {}
    for part in csp.split(";"):
        words = part.split()
        assert words and words[0] not in out, csp
        out[words[0]] = words[1:]
    return out


def test_csp_pc_unchanged_remote_adds_blob_only_to_script_src(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETING_TOOL_REMOTE", str(tmp_path / "cfg" / "remote.json"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert CSP == PC_CSP   # 電腦面板的 CSP 一個位元組都不變
    vt = VTime()
    s = Server(vt, default_opts(vt))
    try:
        pc = s.get("/")
        assert pc.status_code == 200 and pc.headers["content-security-policy"] == PC_CSP
        with httpx.Client(trust_env=False, timeout=10) as c:
            remote = c.get(s.remote_base + "/")
            js = c.get(s.remote_base + "/rec-worklet.js")
    finally:
        s.stop()
    assert remote.status_code == 200, remote.text
    csp = remote.headers["content-security-policy"]
    assert csp == CSP_REMOTE.format(host=HOST)
    p, r = directives(PC_CSP), directives(csp)
    assert list(r) == list(p)
    assert r["script-src"] == ["'self'", "blob:", "'unsafe-inline'"]
    assert r["connect-src"] == ["'self'", f"wss://{HOST}", f"https://{HOST}"]
    for k in p:
        if k not in ("script-src", "connect-src"):
            assert r[k] == p[k], k
    assert [k for k, v in r.items() if "blob:" in v] == ["script-src", "img-src"]   # img-src blob: 本來就有（截圖）
    assert "blob:" not in p["script-src"]
    # Blob 網址的內容（recorder.js 先抓的那個）：遠端連接埠上拿得到、不快取
    assert js.status_code == 200 and "registerProcessor" in js.text and js.headers["cache-control"] == "no-store"
