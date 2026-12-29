"""手機、平板的連接埠：RemoteGate、遠端自己的通行碼、遠端頁面、Tailscale 檢查。

不開真的連接埠、不執行真的 tailscale、不開真的收音裝置、不列真的視窗：
- HTTP 用 TestClient(base_url="http://127.0.0.1:8766")，scope["server"] 的連接埠就是 8766（遠端）；
  電腦的請求在同一個 TestClient 裡用完整網址 http://127.0.0.1:8765/...。
- WebSocket 一律用完整網址 ws://127.0.0.1:8766/ws（TestClient 的 WebSocket 不會帶 base_url 的連接埠），
  而且驗證的是只有遠端那條路才會有的結果（帶 Origin 通過、不帶被擋；遠端通行碼才收得到畫面），不會因為走到電腦那條路而通過。
名稱和帳號都是虛構的（pc.example.ts.net、owner@example.com）。
"""
import json
import re
import threading
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from meeting_tool import capture
from meeting_tool import project as project_mod
from meeting_tool import remote as remote_mod
from meeting_tool.capture import MeetingClock
from meeting_tool.remote import RemoteConfig
from meeting_tool.screen_detect import Params
from meeting_tool.server import (CSP, CSP_REMOTE, INDEX, REMOTE_CAPTURE, REMOTE_FILES, REMOTE_PROJECT, REMOTE_RESUME,
                                 REMOTE_ROUTES, REMOTE_SCREEN, STATIC, create_app)
from test_live import FakeRecognizer, data_dir, make_audio, no_cloud, seg_factory, write_wav  # noqa: F401
from test_power import ON, FakeKernel32
from test_remote_config import FakeTailscale, serve_json, status_json
from test_screen import FakeCapture

HOST, OWNER = "pc.example.ts.net", "owner@example.com"
ORIGIN = "https://" + HOST
PC = "http://127.0.0.1:8765"
WS_REMOTE, WS_PC = "ws://127.0.0.1:8766/ws", "ws://127.0.0.1:8765/ws"
RH = {"host": HOST, "origin": ORIGIN, "tailscale-user-login": OWNER, "x-forwarded-for": "100.101.102.103"}
PCH = {"X-Token": "t0ken"}
NOT_FOUND = {"detail": "Not Found"}
KEY = {"configured": False, "source": None, "host": "api.anthropic.com"}
SECURITY = {"cache-control": "no-store", "x-content-type-options": "nosniff", "referrer-policy": "no-referrer",
            "permissions-policy": "microphone=(self)"}


@pytest.fixture(autouse=True)
def no_real_tailscale(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETING_TOOL_REMOTE", str(tmp_path / "cfg" / "remote.json"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    def refuse(cmd, timeout):
        raise AssertionError("測試不可以執行真的 tailscale")
    monkeypatch.setattr(remote_mod, "_run", refuse)


class NoWindows:
    """假的畫面擷取：沒有任何視窗，不碰真的桌面。"""

    def windows(self):
        return []

    def source(self, hwnd, crop):
        raise AssertionError("測試不可以擷取真的視窗")


def cfg(**kw):
    return RemoteConfig(**{"host": HOST, "owner": OWNER, "port": 8766, **kw})


def refuse(*a, **kw):
    raise AssertionError("測試不可以載入真的辨識模型、開真的收音裝置或連到 Claude")


# 檢查壞掉、請求一路走到開始會議時：一律丟錯，不會載入真的辨識模型、不會開真的收音裝置、不會連網
SAFE = {"recognizer_factory": refuse, "devices_factory": refuse, "cloud_factory": refuse, "summarizer_factory": refuse,
        "hotword_counter": refuse, "key_status": lambda: dict(KEY), "screen_capture": NoWindows(),
        "device_probe": lambda: {"mic": None, "sys": None}}


def make(config=None, **kw):
    app = create_app(8765, "t0ken", remote=config or cfg(), **{"ts_run": FakeTailscale(), **SAFE, **kw})
    return app, TestClient(app, base_url="http://127.0.0.1:8766")


def rtoken(c, **headers):
    r = c.get("/api/remote/token", headers={**RH, "x-remote": "1", **headers})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def remote_headers_ok(r):
    for k, v in SECURITY.items():
        assert r.headers.get_list(k) == [v], (k, r.headers.get_list(k))


def ws_rejected(c, url, headers):
    """還沒接受連線就被關掉：回傳關閉碼。"""
    with pytest.raises(WebSocketDisconnect) as e:
        with c.websocket_connect(url, headers=dict(headers)):
            pass
    return e.value.code


# ---- a. Host ----
def test_host_must_be_the_configured_name():
    app, c = make()
    assert c.get("/", headers=RH).status_code == 200
    assert c.get("/", headers={**RH, "host": HOST.upper()}).status_code == 200   # 名稱大小寫不分
    for bad in ("evil.example", "127.0.0.1:8766", "127.0.0.1:8765", "localhost:8766", HOST + ":443", HOST + ":8443",
                "x" + HOST, HOST + ".evil.example", "phone.example.ts.net", ""):
        r = c.get("/", headers={**RH, "host": bad})
        assert r.status_code == 403 and r.text == "不允許的 Host", bad
        remote_headers_ok(r)
    r = c.get("/api/remote/token", headers={**RH, "host": "evil.example", "x-remote": "1"})
    assert r.status_code == 403 and r.json() == {"detail": "不允許的 Host", "gate": True}
    # 電腦的連接埠：Host 照舊只認 127.0.0.1:8765、localhost:8765
    assert c.get(PC + "/", headers={"host": HOST}).status_code == 403
    assert c.get(PC + "/").status_code == 200


def test_public_port_other_than_443_needs_host_and_origin_with_the_port():
    app, c = make(cfg(public_port=8443))
    h = {**RH, "host": HOST + ":8443", "origin": ORIGIN + ":8443"}
    tok = rtoken(c, **{"host": HOST + ":8443", "origin": ORIGIN + ":8443"})
    r = c.post("/api/mark", json={}, headers={**h, "x-token": tok})
    assert r.status_code == 409 and r.json()["detail"] == "會議進行中才能標記"   # 過了所有檢查，到了處理的地方
    assert c.get("/", headers={**h, "host": HOST}).status_code == 403                    # 少了 :8443
    assert c.post("/api/mark", json={}, headers={**h, "origin": ORIGIN, "x-token": tok}).status_code == 403
    assert "wss://pc.example.ts.net:8443 https://pc.example.ts.net:8443" in c.get("/", headers=h).headers[
        "content-security-policy"]


# ---- b. Tailscale 帳號、Funnel ----
def test_only_the_owner_login_without_funnel():
    app, c = make()
    no_login = {k: v for k, v in RH.items() if k != "tailscale-user-login"}
    r = c.get("/api/remote/token", headers={**no_login, "x-remote": "1"})
    assert r.status_code == 403 and "沒有 Tailscale 帳號" in r.json()["detail"]
    for bad in ("someone@example.com", "Owner@example.com", OWNER + " ", "tagged-devices", ""):
        r = c.get("/api/remote/token", headers={**RH, "tailscale-user-login": bad, "x-remote": "1"})
        assert r.status_code == 403, bad
    r = c.get("/api/remote/token", headers={**RH, "tailscale-user-login": "someone@example.com", "x-remote": "1"})
    assert r.json() == {"detail": "Tailscale 帳號 someone@example.com 不能連這台電腦", "gate": True}   # 寫出連進來的帳號，不寫擁有者
    # 同一個標頭出現兩次（不是 serve 填的）：不接受
    two = [(k, v) for k, v in RH.items()] + [("tailscale-user-login", OWNER), ("x-remote", "1")]
    assert c.get("/api/remote/token", headers=two).status_code == 403
    # Funnel 的流量：帳號對也不接受
    for v in ("?1", "", "0"):
        r = c.get("/api/remote/token", headers={**RH, "tailscale-funnel-request": v, "x-remote": "1"})
        assert r.status_code == 403 and "Funnel" in r.json()["detail"], v
    assert ws_rejected(c, WS_REMOTE, {**RH, "tailscale-funnel-request": "?1"}) == 4403
    assert ws_rejected(c, WS_REMOTE, {**RH, "tailscale-user-login": "someone@example.com"}) == 4403


# ---- c. X-Forwarded-For ----
def test_forwarded_for_must_be_a_tailscale_address():
    app, c = make()
    for ok in ("100.64.0.1", "100.127.255.254", "100.101.102.103", "fd7a:115c:a1e0::1",
               "fd7a:115c:a1e0:ab12:4843:cd96:6258:b240", "::ffff:100.64.0.5", " 100.64.0.1 ", "100.64.0.1, 100.64.0.2"):
        assert c.get("/api/remote/token", headers={**RH, "x-forwarded-for": ok, "x-remote": "1"}).status_code == 200, ok
    no_xff = {k: v for k, v in RH.items() if k != "x-forwarded-for"}
    assert c.get("/api/remote/token", headers={**no_xff, "x-remote": "1"}).status_code == 403
    for bad in ("", "192.168.1.5", "127.0.0.1", "8.8.8.8", "100.63.255.255", "100.128.0.1", "fd7a:115c:a1e1::1",
                "::1", "garbage", "100.64.0.1:1234", "[fd7a:115c:a1e0::1]", "100.64.0.1, 8.8.8.8", "8.8.8.8, 100.64.0.1",
                "100.64.0.1,"):
        r = c.get("/api/remote/token", headers={**RH, "x-forwarded-for": bad, "x-remote": "1"})
        assert r.status_code == 403 and "Tailscale 的位址" in r.json()["detail"], bad


# ---- d. Origin ----
def test_post_and_websocket_need_the_https_origin():
    app, c = make()
    tok = rtoken(c)
    no_origin = {k: v for k, v in RH.items() if k != "origin"}
    assert c.post("/api/mark", json={}, headers={**RH, "x-token": tok}).status_code == 409   # 有 Origin：到了處理的地方
    r = c.post("/api/mark", json={}, headers={**no_origin, "x-token": tok})
    assert r.status_code == 403 and r.json() == {"detail": "不允許的來源", "gate": True}
    for bad in ("http://" + HOST, "https://evil.example", ORIGIN + ":443", ORIGIN + "/", "null", ORIGIN.upper(),
                "http://127.0.0.1:8765"):
        assert c.post("/api/mark", json={}, headers={**RH, "origin": bad, "x-token": tok}).status_code == 403, bad
        assert c.get("/api/snapshot", headers={**RH, "origin": bad, "x-token": tok}).status_code == 403, bad   # GET 有帶也要對
    assert c.get("/api/snapshot", headers={**no_origin, "x-token": tok}).status_code == 200   # GET 可以不帶
    two = list(RH.items()) + [("origin", ORIGIN), ("x-token", tok)]
    assert c.post("/api/mark", json={}, headers=two).status_code == 403
    # WebSocket：不帶或不對就在接受連線前拒絕；帶了對的才通過（電腦那條路對這個 Host 一定是 4403，所以通過只可能是遠端）
    assert ws_rejected(c, WS_REMOTE, no_origin) == 4403
    assert ws_rejected(c, WS_REMOTE, {**RH, "origin": "http://" + HOST}) == 4403
    with c:
        with c.websocket_connect(WS_REMOTE, headers=dict(RH)) as ws:
            ws.send_text(tok)
            assert ws.receive_json()["type"] == "snapshot"


# ---- 通行碼 ----
def test_each_port_only_takes_its_own_token():
    app, c = make()
    state = app.state.app
    tok = rtoken(c)
    assert tok == state.remote_token and tok != state.token and len(tok) == 24   # token_urlsafe(18)
    assert c.get("/api/snapshot", headers={**RH, "x-token": tok}).status_code == 200
    r = c.get("/api/snapshot", headers={**RH, "x-token": "t0ken"})   # 電腦的通行碼在遠端不能用
    assert r.status_code == 401 and r.json() == {"detail": "通行碼不對"}
    assert c.get("/api/snapshot", headers=RH).status_code == 401
    assert c.get("/api/snapshot", headers={**RH, "x-token": ("é" + tok).encode("latin-1")}).status_code == 401
    assert c.get(PC + "/api/snapshot", headers={"X-Token": tok}).status_code == 401   # 遠端的在電腦不能用
    assert c.get(PC + "/api/snapshot", headers=PCH).status_code == 200
    with c:
        with c.websocket_connect(WS_REMOTE, headers=dict(RH)) as ws:
            ws.send_text("t0ken")
            with pytest.raises(WebSocketDisconnect) as e:
                ws.receive_text()
            assert e.value.code == 4401
        with c.websocket_connect(WS_PC, headers={"host": "127.0.0.1:8765"}) as ws:
            ws.send_text(tok)
            with pytest.raises(WebSocketDisconnect) as e:
                ws.receive_text()
            assert e.value.code == 4401
        with c.websocket_connect(WS_REMOTE, headers=dict(RH)) as ws:
            ws.send_text(tok)
            assert ws.receive_json()["type"] == "snapshot"
            (cl,) = app.state.app.clients
            assert cl.remote is True
        with c.websocket_connect(WS_PC, headers={"host": "127.0.0.1:8765"}) as ws:
            ws.send_text("t0ken")
            assert ws.receive_json()["type"] == "snapshot"
    # 每次啟動都換
    other, _ = make()
    assert other.state.app.remote_token not in (tok, None)


def test_remote_token_only_on_the_remote_port_with_x_remote():
    app, c = make()
    for h in ({}, {"x-remote": "1"}, {**PCH, "x-remote": "1"}):
        r = c.get(PC + "/api/remote/token", headers=h)
        assert r.status_code == 404 and r.json() == NOT_FOUND and "token" not in r.text
    assert c.get(PC + "/api/no-such-thing").json() == NOT_FOUND   # 和沒有這個網址一模一樣
    for h in ({}, {"x-remote": "0"}, {"x-remote": "true"}, {"x-remote": ""}):
        r = c.get("/api/remote/token", headers={**RH, **h})
        assert r.status_code == 403 and "token" not in r.json(), h
    r = c.get("/api/remote/token", headers={**RH, "x-remote": "1"})
    assert r.status_code == 200 and r.json() == {"token": app.state.app.remote_token}
    remote_headers_ok(r)
    # 沒有遠端設定的程式：兩個連接埠都沒有這個網址
    plain = TestClient(create_app(8765, "t0ken", **SAFE), base_url=PC)
    assert plain.get("/api/remote/token", headers={"x-remote": "1"}).status_code == 404


def test_no_cors_preflight_on_either_port():
    app, c = make()
    pre = {"access-control-request-method": "POST", "access-control-request-headers": "x-remote, x-token"}
    for r in (c.options("/api/remote/token", headers={**RH, **pre, "origin": "https://evil.example"}),
              c.options("/api/remote/token", headers={**RH, **pre}),
              c.options("/api/snapshot", headers={**RH, **pre}),
              c.options(PC + "/api/snapshot", headers={**pre, "origin": "https://evil.example"}),
              c.options(PC + "/api/remote/token", headers=pre)):
        assert r.status_code >= 400, r.status_code
        assert not [k for k in r.headers if k.lower().startswith("access-control-")]


# ---- e. 遠端白名單 ----
def concrete(path):
    return re.sub(r"\{[^}]+\}", "1", path)


def call(c, method, route, headers):
    return c.request(method, concrete(route.path), headers=headers, json={} if method == "POST" else None)


def gate_404(r):
    return r.status_code == 404 and r.headers.get("content-type") == "application/json" and r.json() == NOT_FOUND


def route_keys(app):
    """程式裡每一個（方法, 路徑）；WebSocket 的方法寫成 "WS"，和 REMOTE_ROUTES 一樣。"""
    return {(m, r.path) for r in app.routes for m in (getattr(r, "methods", None) or {"WS"})}


# 遠端完全不開放、也不列進 REMOTE_ROUTES 的（方法, 路徑）：目前沒有。
# 之後新增的路由（包括在已經開放的路徑上加新的方法）要嘛加進 REMOTE_ROUTES，要嘛加在這裡，下面的測試才會過
NOT_REMOTE: set[tuple[str, str]] = set()


def test_every_route_is_allowlisted_or_404_remotely():
    """把程式裡每一個（方法, 路徑）都走一次：不在白名單上（或開關沒開）的一定 404；之後新增路由時，這裡會逼你決定要不要開放。"""
    app, c = make()
    tok = rtoken(c)
    h = {**RH, "x-token": tok}
    keys = route_keys(app)
    assert keys == set(REMOTE_ROUTES) | NOT_REMOTE and not set(REMOTE_ROUTES) & NOT_REMOTE   # 每一個都決定過
    denied = sorted(k for k in keys if REMOTE_ROUTES.get(k, "（沒列）") is not None)
    assert denied == [("GET", "/api/devices"), ("GET", "/api/screen/preview/{preview_id}"), ("GET", "/api/screen/windows"),
                      ("POST", "/api/screen/preview"), ("POST", "/api/screen/preview/drop"), ("POST", "/api/screen/start")]
    with c:
        for route in app.routes:
            if route.path == "/ws":
                assert REMOTE_ROUTES[("WS", "/ws")] is None   # WebSocket 另外測（上面）
                continue
            for method in sorted(route.methods):
                r = call(c, method, route, h)
                if (method, route.path) in denied:
                    assert gate_404(r), (method, route.path, r.status_code, r.text)
                    remote_headers_ok(r)
                else:
                    assert not gate_404(r), (method, route.path, r.status_code, r.text)
        for p in ("/nope", "/index.html", "/static/remote.js", "/REMOTE.JS", "/remote.css", "/api/remote", "/docs",
                  "/openapi.json"):
            assert gate_404(c.get(p, headers=h)), p
    # 開關打開時才開放的
    app2, c2 = make(cfg(allow_pc_capture=True, allow_screen=True))
    tok2 = rtoken(c2)
    with c2:
        for method, path in denied:
            route = next(r for r in app2.routes if r.path == path)
            r = call(c2, method, route, {**RH, "x-token": tok2})
            assert not gate_404(r), (method, path, r.status_code, r.text)
    assert c2.get("/api/screen/windows", headers={**RH, "x-token": tok2}).json() == {"windows": []}
    assert c2.get("/api/devices", headers={**RH, "x-token": tok2}).json()["known"] is True


def test_screen_routes_404_remotely_unless_allowed_but_stop_and_saved_shots_stay():
    app, c = make()
    h = {**RH, "x-token": rtoken(c)}
    assert gate_404(c.get("/api/screen/windows", headers=h))
    assert gate_404(c.post("/api/screen/preview", json={"hwnd": 1}, headers=h))
    assert gate_404(c.get("/api/screen/preview/abc", headers=h))
    assert gate_404(c.post("/api/screen/preview/drop", json={"preview_id": "abc"}, headers=h))
    assert gate_404(c.post("/api/screen/start", json={"preview_id": "abc", "send": False}, headers=h))
    assert gate_404(c.get("/api/devices", headers=h))
    r = c.post("/api/screen/stop", json={}, headers=h)   # 停止擷取：可以
    assert r.status_code == 409 and r.json()["detail"] == "目前沒有進行中的會議"
    r = c.get("/api/screens/1", headers=h)                # 會議裡存下的截圖：可以（這裡沒有會議）
    assert r.status_code == 404 and r.json()["detail"] == "沒有這張截圖"
    # 電腦面板照舊
    assert c.get(PC + "/api/screen/windows", headers=PCH).json() == {"windows": []}
    assert c.get(PC + "/api/devices", headers=PCH).json()["known"] is True


def test_a_new_method_on_an_open_path_is_404_remotely():
    """白名單是（方法, 路徑）：之後在已經開放的路徑上加新的方法（例如存金鑰、刪全部會議），不會自動開放給遠端。"""
    app, c = make()
    called = []

    @app.post("/api/key")
    def save_key() -> dict:
        called.append("key")
        return {"saved": True}

    @app.delete("/api/meetings")
    def wipe() -> dict:
        called.append("wipe")
        return {"wiped": True}
    h = {**RH, "x-token": rtoken(c)}
    assert gate_404(c.post("/api/key", json={}, headers=h))
    assert gate_404(c.delete("/api/meetings", headers=h))
    assert called == []
    assert c.get("/api/key", headers=h).json() == KEY                       # 原本開放的方法照舊
    assert ("POST", "/api/key") not in REMOTE_ROUTES and ("POST", "/api/key") in route_keys(app)
    assert c.post(PC + "/api/key", headers=PCH).json() == {"saved": True}   # 電腦面板照常
    assert called == ["key"]
    # 路徑對、方法不對：開放的路徑和以前一樣 405（路由器回的，不會執行任何處理）；沒開放的照樣 404
    r = c.put("/api/snapshot", headers=h)
    assert r.status_code == 405
    remote_headers_ok(r)
    assert gate_404(c.put("/api/devices", headers=h))                       # allow_pc_capture 沒開
    assert gate_404(c.post("/api/screen/windows", json={}, headers=h))      # allow_screen 沒開


# ---- f. Tailscale 的狀態 ----
def funnel_ts():
    return FakeTailscale(serve=serve_json(funnel={f"{HOST}:443": True}))


def test_mismatch_or_funnel_gives_503_to_every_remote_request():
    app, c = make()
    state = app.state.app
    tok = rtoken(c)
    state.ts_run = funnel_ts()
    ok, reasons, changed = state.check_remote()
    assert ok is False and changed and any("Funnel" in x for x in reasons)
    r = c.get("/", headers=RH)
    assert r.status_code == 503 and r.headers["content-type"].startswith("text/plain")
    assert "手機／平板暫時不能連" in r.text and "Funnel" in r.text
    remote_headers_ok(r)
    r = c.get("/api/snapshot", headers={**RH, "x-token": tok})
    assert r.status_code == 503 and r.json()["reasons"] == reasons
    assert c.get("/api/remote/token", headers={**RH, "x-remote": "1"}).status_code == 503
    assert c.get("/remote.js", headers=RH).status_code == 503
    assert ws_rejected(c, WS_REMOTE, RH) == 4503
    # 身分不對的照樣 403，看不到原因
    r = c.get("/", headers={**RH, "tailscale-user-login": "someone@example.com"})
    assert r.status_code == 403 and "Funnel" not in r.text
    # 電腦面板照常，而且看得到原因
    snap = c.get(PC + "/api/snapshot", headers=PCH).json()
    assert snap["remote"]["ok"] is False and snap["remote"]["reasons"] == reasons
    # 名稱對不上也一樣
    state.ts_run = FakeTailscale(status=status_json(dns="other.example.ts.net."))
    assert state.check_remote()[0] is False
    assert c.get("/", headers=RH).status_code == 503
    # 查不到（逾時）：上次讀到的問題還沒確認排除，照樣擋下（不會因為一次逾時就放行）
    state.ts_run = FakeTailscale(status=TimeoutError(), serve=TimeoutError())
    ok, reasons, _ = state.check_remote()
    assert ok is False and any("other.example.ts.net" in x for x in reasons) and any("逾時" in x or "超過" in x for x in reasons)
    assert c.get("/", headers=RH).status_code == 503
    # 都對得上
    state.ts_run = FakeTailscale()
    assert state.check_remote()[:2] == (True, [])
    assert c.get("/api/snapshot", headers={**RH, "x-token": tok}).status_code == 200


def test_tcp_forward_to_the_remote_port_gives_503():
    """serve 用 TCP 直接轉到遠端連接埠：Tailscale 不會填上身分標頭，連線的人自己寫的帳號、Host、Origin 都會過，
    所以 Tailscale 檢查看到就一律 503（就算正常的 HTTPS 轉發也在）。"""
    app, c = make()
    state = app.state.app
    tok = rtoken(c)
    serve = json.loads(serve_json())
    serve["TCP"]["8443"] = {"TCPForward": "127.0.0.1:8766", "TerminateTLS": HOST}
    state.ts_run = FakeTailscale(serve=json.dumps(serve))
    ok, reasons, _ = state.check_remote()
    assert ok is False and any("TCP 直接轉" in x for x in reasons)
    forged = {**RH, "tailscale-user-login": OWNER}   # 經過 TCP 轉發時這些都是連線的人自己寫的
    assert c.get("/api/remote/token", headers={**forged, "x-remote": "1"}).status_code == 503
    r = c.get("/api/snapshot", headers={**forged, "x-token": tok})
    assert r.status_code == 503 and r.json()["reasons"] == reasons
    assert ws_rejected(c, WS_REMOTE, forged) == 4503
    assert c.get(PC + "/api/snapshot", headers=PCH).json()["remote"]["ok"] is False   # 電腦面板看得到原因


def test_health_is_exposed_without_secrets():
    app, c = make()
    state = app.state.app
    tok = rtoken(c)
    snap = c.get(PC + "/api/snapshot", headers=PCH).json()
    assert snap["remote"] == {"enabled": True, "ok": None, "reasons": ["還沒檢查 Tailscale 的狀態"], "checked_at": None,
                              "public_url": "https://pc.example.ts.net/", "owner": OWNER,
                              "allow_pc_capture": False, "allow_screen": False}
    state.check_remote()
    for s in (c.get(PC + "/api/snapshot", headers=PCH).json(), c.get("/api/snapshot", headers={**RH, "x-token": tok}).json()):
        assert s["remote"]["ok"] is True and s["remote"]["reasons"] == [] and s["remote"]["checked_at"]
        text = json.dumps(s)
        assert tok not in text and "t0ken" not in text
    plain = TestClient(create_app(8765, "t0ken", **SAFE), base_url=PC)
    assert plain.get("/api/snapshot", headers=PCH).json()["remote"] == {"enabled": False}
    assert plain.app.state.app.start_remote_health() is None


def test_health_thread_checks_periodically_prints_changes_and_stops():
    calls = []

    class Counting(FakeTailscale):
        def __call__(self, cmd, timeout):
            calls.append(cmd)
            return super().__call__(cmd, timeout)
    ts = Counting()
    app, c = make(ts_run=ts)
    state = app.state.app
    published, lines = [], []
    state.publish = published.append
    t = state.start_remote_health(interval=0.05, out=lines.append)
    assert t is state.health_thread and t.daemon
    end = time.time() + 10
    while time.time() < end and len(calls) < 6:   # 三次檢查（每次 status、serve 各一）
        time.sleep(0.01)
    assert len(calls) >= 6
    assert lines == ["手機／平板連線檢查：正常"]          # 結果沒變就不再印
    assert [m["type"] for m in published] == ["remote"] and published[0]["remote"]["ok"] is True
    ts.out["serve"] = serve_json(funnel={f"{HOST}:443": True})
    end = time.time() + 10
    while time.time() < end and state.remote_health[0] is not False:
        time.sleep(0.01)
    time.sleep(0.2)
    assert state.remote_health[0] is False
    assert lines[1] == "手機／平板連線檢查：設定對不上，手機／平板一律回 503（電腦面板照常）"
    assert any("Funnel" in x for x in lines[2:]) and len(published) == 2
    state.health_stop.set()
    t.join(5)
    assert not t.is_alive()
    # 程式結束（lifespan 收尾）時也會停
    app2, c2 = make()
    with c2:
        assert not app2.state.app.health_stop.is_set()
    assert app2.state.app.health_stop.is_set()


# ---- g. 回應標頭、遠端頁面 ----
def test_pc_index_is_unchanged_and_remote_index_is_marked():
    plain = TestClient(create_app(8765, "t0ken", **SAFE), base_url=PC).get("/")
    app, c = make()
    r = c.get(PC + "/")
    assert r.status_code == 200 and r.content == plain.content == INDEX.read_text(encoding="utf-8").encode("utf-8")
    assert r.headers.raw == plain.headers.raw                         # 標頭一個字都不變
    assert r.headers["content-security-policy"] == CSP and "data-remote" not in r.text
    assert "permissions-policy" not in r.headers
    remote = c.get("/", headers=RH)
    assert remote.status_code == 200
    assert remote.text.startswith('<!doctype html>\n<html data-remote="1" lang="zh-Hant">')
    assert remote.text.replace(' data-remote="1"', "", 1) == r.text   # 只多這一個屬性
    assert "data-remote" not in INDEX.read_text(encoding="utf-8")     # 檔案本身不變
    assert "https://" not in remote.text
    csp = remote.headers["content-security-policy"]
    assert csp == CSP_REMOTE.format(host=HOST) == (
        "default-src 'none'; script-src 'self' blob: 'unsafe-inline'; style-src 'unsafe-inline'; img-src blob:; "
        "connect-src 'self' wss://pc.example.ts.net https://pc.example.ts.net; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'")
    remote_headers_ok(remote)


def test_remote_scripts_only_on_the_remote_port():
    app, c = make()
    for name in REMOTE_FILES:
        r = c.get("/" + name, headers=RH)
        assert r.status_code == 200 and r.content == (STATIC / name).read_bytes()
        assert r.headers["content-type"] == "text/javascript; charset=utf-8"
        remote_headers_ok(r)
        r = c.get(PC + "/" + name, headers=PCH)
        assert r.status_code == 404 and r.json() == NOT_FOUND
    assert sorted(REMOTE_FILES) == ["rec-worklet.js", "recorder.js", "remote.js"]


def test_every_remote_response_has_the_security_headers():
    app, c = make()
    tok = rtoken(c)
    for r in (c.get("/api/snapshot", headers={**RH, "x-token": tok}),            # 200
              c.get("/api/snapshot", headers=RH),                                 # 401
              c.post("/api/mark", json={}, headers={**RH, "x-token": tok}),     # 409
              c.get("/api/devices", headers={**RH, "x-token": tok}),             # 404（白名單）
              c.get("/", headers={**RH, "host": "evil.example"}),                # 403
              c.post("/api/replay", json={}, headers={**RH, "x-token": tok})):   # 422
        remote_headers_ok(r)
    r = c.get(PC + "/api/snapshot", headers=PCH)                                  # 電腦的回應照舊
    assert "permissions-policy" not in r.headers and "referrer-policy" not in r.headers


# ---- 遠端不能用電腦的收音、不能加新的專案資料夾 ----
LIVE = {"title": "週會", "sources": ["sys"], "analysis": "none"}


def test_remote_cannot_start_with_pc_capture_unless_allowed():
    app, c = make()
    h = {**RH, "x-token": rtoken(c)}
    for sources in (["sys"], ["mic"], ["sys", "mic"]):
        r = c.post("/api/live/start", json={**LIVE, "sources": sources}, headers=h)
        assert r.status_code == 403 and r.json()["detail"] == REMOTE_CAPTURE, sources
    assert "remote.json" in REMOTE_CAPTURE and "allow_pc_capture" in REMOTE_CAPTURE
    assert c.post("/api/live/start", json={"title": "x"}, headers=h).status_code == 403   # 預設是 sys＋mic
    assert app.state.app.built is None
    # 打開 allow_pc_capture：不再擋（這裡故意帶錯的分析，在開始之前就停下來）
    app2, c2 = make(cfg(allow_pc_capture=True))
    r = c2.post("/api/live/start", json={**LIVE, "analysis": "bogus"}, headers={**RH, "x-token": rtoken(c2)})
    assert r.status_code == 400 and r.json()["detail"] == "分析只能是 claude 或 none"
    # 電腦面板不受影響
    r = c.post(PC + "/api/live/start", json={**LIVE, "analysis": "bogus"}, headers=PCH)
    assert r.status_code == 400


def test_remote_runs_a_meeting_when_pc_capture_is_allowed(tmp_path):
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    k = FakeKernel32()   # 從遠端開始的會議：進行中電腦不睡
    app, c = make(cfg(allow_pc_capture=True), recognizer_factory=lambda lang: FakeRecognizer(),
                  devices_factory=lambda sources: capture.FileSet({"sys": wav}), clock_factory=lambda: MeetingClock(1.0),
                  live_kw={"segmenter_factory": seg_factory}, cloud_factory=no_cloud, kernel32=k)
    app.state.app.ping_sec = 0.2   # 遠端面板定時收到 ping：等不到時下面的迴圈照樣會看時間，不會一直卡在收訊息
    with c:
        h = {**RH, "x-token": rtoken(c)}
        with c.websocket_connect(WS_REMOTE, headers=dict(RH)) as ws:
            ws.send_text(h["x-token"])
            assert ws.receive_json()["meeting_id"] is None
            mid = c.post("/api/live/start", json=LIVE, headers=h).json()["meeting_id"]
            end = time.time() + 20
            while time.time() < end:
                m = ws.receive_json()
                if m["type"] == "snapshot" and m["meeting_id"] == mid:
                    break
            else:
                pytest.fail("遠端面板 20 秒內沒有收到新會議的完整畫面")
            assert c.post("/api/live/start", json=LIVE, headers=h).status_code == 409   # 進行中：不會被換掉
            assert c.post("/api/mark", json={"note": "手機按的", "meeting_id": mid}, headers=h).json()["n"] == 1
            assert c.post("/api/stop", json={"meeting_id": mid}, headers=h).json() == {"ok": True}
            end = time.time() + 30
            while time.time() < end:
                s = c.get("/api/snapshot", headers=h).json()
                if s["after"] is not None:
                    break
                time.sleep(0.05)
            assert s["meeting_id"] == mid and [x["note"] for x in s["marks"]] == ["手機按的"]
    assert [f for f, _ in k.calls] == [ON, 0x80000000] and len({t for _, t in k.calls}) == 1   # 開始、結束在同一條執行緒


class CountingFiles(capture.FileSet):
    """用音檔模擬電腦的收音裝置，記下被要求重新打開（繼續）幾次。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.resumed = 0

    def resume(self, on_data, now):
        self.resumed += 1
        return super().resume(on_data, now)


def until(cond, sec=10.0):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def pc_meeting(tmp_path, config, **kw):
    """電腦上開會（系統音訊用音檔模擬，假的辨識器）。回傳 app、TestClient 和開過的收音裝置。"""
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    made = []

    def devices(sources):
        made.append(CountingFiles({"sys": wav}))
        return made[-1]
    app, c = make(config, recognizer_factory=lambda lang: FakeRecognizer(), devices_factory=devices,
                  clock_factory=lambda: MeetingClock(1.0), live_kw={"segmenter_factory": seg_factory},
                  cloud_factory=no_cloud, **kw)
    return app, c, made


def snap_status(c):
    return c.get(PC + "/api/snapshot", headers=PCH).json()["status"]


def stop_and_wait(c, mid):
    assert c.post(PC + "/api/stop", json={"meeting_id": mid}, headers=PCH).status_code == 200
    assert until(lambda: c.get(PC + "/api/snapshot", headers=PCH).json()["after"] is not None, 30)


def test_remote_cannot_resume_pc_capture_unless_allowed(tmp_path):
    """電腦上開的會議在電腦上暫停：遠端按「繼續」會重新打開電腦的收音裝置，和遠端開始會議一樣要 allow_pc_capture。
    暫停、停止只會少收，照常可以。"""
    app, c, made = pc_meeting(tmp_path, cfg())
    with c:
        h = {**RH, "x-token": rtoken(c)}
        mid = c.post(PC + "/api/live/start", json=LIVE, headers=PCH).json()["meeting_id"]
        assert c.post(PC + "/api/live/pause", json={"meeting_id": mid}, headers=PCH).json()["paused"] is True
        for r in (c.post("/api/live/resume", json={"meeting_id": mid}, headers=h),
                  c.post("/api/live/resume", json={}, headers=h), c.post(f"/api/live/resume?mid={mid}", headers=h)):
            assert r.status_code == 403 and r.json()["detail"] == REMOTE_RESUME
        assert "allow_pc_capture" in REMOTE_RESUME and "remote.json" in REMOTE_RESUME
        assert made[0].resumed == 0 and snap_status(c)["paused"] is True
        r = c.post("/api/live/resume", json={"meeting_id": mid + 100}, headers=h)   # 別場：照舊先說換了一場
        assert r.status_code == 409
        assert c.post("/api/live/pause", json={"meeting_id": mid}, headers=h).status_code == 200   # 已經暫停：沒事
        assert c.post(PC + "/api/live/resume", json={"meeting_id": mid}, headers=PCH).json()["paused"] is False
        assert made[0].resumed == 1                                                  # 電腦上按：照常
        assert c.post("/api/live/pause", json={"meeting_id": mid}, headers=h).json()["paused"] is True   # 遠端暫停：可以
        stop_and_wait(c, mid)
    # 打開 allow_pc_capture：遠端可以讓它繼續
    app2, c2, made2 = pc_meeting(tmp_path, cfg(allow_pc_capture=True))
    with c2:
        h2 = {**RH, "x-token": rtoken(c2)}
        mid2 = c2.post(PC + "/api/live/start", json=LIVE, headers=PCH).json()["meeting_id"]
        assert c2.post("/api/live/pause", json={"meeting_id": mid2}, headers=h2).json()["paused"] is True
        assert c2.post("/api/live/resume", json={"meeting_id": mid2}, headers=h2).json()["paused"] is False
        assert made2[0].resumed == 1
        stop_and_wait(c2, mid2)


SCREEN_KW = {"poll_sec": 0.02, "params": Params(min_gap=2.0, settle=0.5)}


def start_capture(c):
    """電腦上預覽、同意、開始擷取那個假的視窗（只存本機）。"""
    pv = c.post(PC + "/api/screen/preview", json={"hwnd": 101}, headers=PCH).json()
    r = c.post(PC + "/api/screen/start", json={"preview_id": pv["preview_id"], "agreed": True, "send": False}, headers=PCH)
    assert r.status_code == 200, r.text


def test_remote_cannot_resume_pc_window_capture_unless_allowed(tmp_path):
    """電腦在擷取視窗時暫停：遠端按「繼續」會讓擷取恢復，要 allow_screen（只開 allow_pc_capture 不夠）。"""
    app, c, made = pc_meeting(tmp_path, cfg(allow_pc_capture=True), screen_capture=FakeCapture(), screen_kw=SCREEN_KW)
    state = app.state.app
    with c:
        h = {**RH, "x-token": rtoken(c)}
        mid = c.post(PC + "/api/live/start", json=LIVE, headers=PCH).json()["meeting_id"]
        start_capture(c)
        assert c.post(PC + "/api/live/pause", json={"meeting_id": mid}, headers=PCH).json()["paused"] is True
        r = c.post("/api/live/resume", json={"meeting_id": mid}, headers=h)
        assert r.status_code == 403 and r.json()["detail"] == REMOTE_SCREEN and "allow_screen" in REMOTE_SCREEN
        assert made[0].resumed == 0 and "pause" in state.built.runner.screen.holds
        assert snap_status(c)["screen_state"] == "paused"
        # 遠端停止擷取（只會少擷取）之後，就只剩收音：這場允許遠端用電腦收音，可以繼續
        assert c.post("/api/screen/stop", json={}, headers=h).json() == {"stopped": True}
        assert c.post("/api/live/resume", json={"meeting_id": mid}, headers=h).json()["paused"] is False
        assert made[0].resumed == 1
        stop_and_wait(c, mid)
    # 兩個開關都打開：擷取中也可以從遠端繼續，擷取跟著恢復
    app2, c2, made2 = pc_meeting(tmp_path, cfg(allow_pc_capture=True, allow_screen=True), screen_capture=FakeCapture(),
                                 screen_kw=SCREEN_KW)
    state2 = app2.state.app
    with c2:
        h2 = {**RH, "x-token": rtoken(c2)}
        mid2 = c2.post(PC + "/api/live/start", json=LIVE, headers=PCH).json()["meeting_id"]
        start_capture(c2)
        assert c2.post(PC + "/api/live/pause", json={"meeting_id": mid2}, headers=PCH).json()["paused"] is True
        assert c2.post("/api/live/resume", json={"meeting_id": mid2}, headers=h2).json()["paused"] is False
        assert "pause" not in state2.built.runner.screen.holds
        stop_and_wait(c2, mid2)


def test_remote_panel_does_not_restart_pc_window_capture_unless_allowed(tmp_path):
    """電腦面板關掉後擷取停住（沒有面板）；手機、平板連上不算「有人看得到正在擷取」，除非 allow_screen 打開。
    否則遠端連上就能讓電腦重新擷取畫面，再用 /api/screens/ 拿到新的截圖。"""
    for allow, want in ((False, "paused"), (True, "on")):
        app, c, made = pc_meeting(tmp_path, cfg(allow_pc_capture=True, allow_screen=allow), screen_capture=FakeCapture(),
                                  screen_kw=SCREEN_KW)
        state = app.state.app
        state.nopanel_sec = 0.3
        with c:
            tok = rtoken(c)
            mid = c.post(PC + "/api/live/start", json=LIVE, headers=PCH).json()["meeting_id"]
            assert until(lambda: "nopanel" in state.built.runner._screen_holds)   # 沒有任何面板連著
            start_capture(c)
            assert snap_status(c)["screen_state"] == "paused"
            with c.websocket_connect(WS_REMOTE, headers=dict(RH)) as ws:
                ws.send_text(tok)
                assert ws.receive_json()["type"] == "snapshot"
                assert until(lambda: snap_status(c)["screen_state"] == want, 3) or want == "paused"
                time.sleep(1.0)   # 看門的迴圈每 0.5 秒看一次：多看幾次
                st_ = snap_status(c)
                assert st_["screen_state"] == want, (allow, st_["screen_state"])
                if not allow:
                    assert st_.get("screen_shots", 0) == 0 and "nopanel" in state.built.runner._screen_holds
            if not allow:   # 電腦面板連上：照常恢復
                with c.websocket_connect(WS_PC, headers={"host": "127.0.0.1:8765"}) as ws:
                    ws.send_text("t0ken")
                    assert ws.receive_json()["type"] == "snapshot"
                    assert until(lambda: snap_status(c)["screen_state"] == "on", 5)
            stop_and_wait(c, mid)


def test_remote_can_only_pick_projects_already_indexed_on_the_pc(monkeypatch):
    known = r"D:\work\known-project"
    monkeypatch.setattr(project_mod, "list_indexes", lambda: [{"id": "0123456789ab", "root": known, "files": 3,
                                                                "updated_at": "", "size_mb": 0.1}])

    def no_touch(path):
        raise AssertionError("遠端給的路徑不可以先拿去碰檔案系統")
    monkeypatch.setattr(project_mod, "check_folder", no_touch)
    app, c = make(cfg(allow_pc_capture=True))
    state = app.state.app
    checked = []
    monkeypatch.setattr(state, "check_project", lambda path: checked.append(path) or {"root": path, "files": 3})
    h = {**RH, "x-token": rtoken(c)}
    for bad in (r"C:\Users", r"D:\work\known-project\..\other", r"d:\work\known-project", known + "\\", "", "..\\x"):
        r = c.post("/api/project/check", json={"path": bad}, headers=h)
        assert r.status_code == 403 and r.json()["detail"] == REMOTE_PROJECT, bad
    assert checked == []
    r = c.post("/api/project/check", json={"path": known}, headers=h)   # 電腦上加過的：可以（更新索引、看確認畫面）
    assert r.status_code == 200 and checked == [known]
    r = c.post("/api/live/start", json={**LIVE, "analysis": "claude", "project": {"path": r"C:\Windows", "sha": "x"}},
               headers=h)
    assert r.status_code == 403 and r.json()["detail"] == REMOTE_PROJECT
    assert state.built is None
    # 電腦面板照舊可以檢查任何資料夾
    assert c.post(PC + "/api/project/check", json={"path": r"C:\Users"}, headers=PCH).status_code == 200
    assert checked[-1] == r"C:\Users"


# ---- 其他 ----
def test_remote_port_without_config_rejects_everything():
    app = create_app(8765, "t0ken", **SAFE)
    app.state.app.remote_port = 8766   # 有遠端連接埠卻沒有設定（不該發生）：一律拒絕，電腦的通行碼也不能用
    c = TestClient(app, base_url="http://127.0.0.1:8766")
    r = c.get("/api/snapshot", headers={"host": "127.0.0.1:8765", "X-Token": "t0ken"})
    assert r.status_code == 403
    assert ws_rejected(c, WS_REMOTE, {"host": "127.0.0.1:8765"}) == 4403


def test_remote_port_must_differ_from_the_pc_port():
    with pytest.raises(ValueError):
        create_app(8766, "t0ken", remote=cfg())


def test_remote_detection_ignores_forwarding_headers():
    """遠端只看連接埠：電腦的連接埠上帶了遠端的標頭也還是電腦（照電腦的規則檢查），反過來也一樣。"""
    app, c = make()
    r = c.get(PC + "/api/snapshot", headers={**RH, "X-Token": "t0ken"})   # Host 是遠端的名稱：電腦的規則擋下
    assert r.status_code == 403 and r.json() == {"detail": "不允許的 Host"}
    r = c.get(PC + "/api/snapshot", headers={"x-forwarded-for": "100.64.0.1", "tailscale-user-login": OWNER,
                                             "x-forwarded-host": HOST, "X-Token": "t0ken"})
    assert r.status_code == 200 and "permissions-policy" not in r.headers
    r = c.get("/api/snapshot", headers={"host": "127.0.0.1:8765", "X-Token": "t0ken", "x-forwarded-port": "8765"})
    assert r.status_code == 403   # 遠端連接埠上帶電腦的 Host：遠端的規則擋下
