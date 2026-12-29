"""公司小程式版（create_app(desk=...)）擋掉什麼：程式裡每一個路由都決定過（沒列的一律 403）、Host／來源 → 通行碼 →
這個路由能不能用的順序、被擋掉的路由不會做任何事、家用的路由和回應沒有變、少給一個來源就不建立程式。

不開真的連接埠（TestClient）、不載入辨識模型、不碰收音裝置和認證管理員、不連網。小程式版的設定是 helpers.desk 的假設定，
不讀、不寫任何 desk.json。
"""
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from helpers import desk as hd
from meeting_tool import store as st
from meeting_tool.remote import RemoteConfig
from meeting_tool.server import (DESK_ABSENT, DESK_NEEDS, DESK_NO_FILES, DESK_NO_REPLAY, DESK_NO_SCREEN, DESK_NOT_WITH,
                                 DESK_OTHER, DESK_ROUTES, create_app)
from test_remote_gate import concrete, route_keys

PORT = 18780          # 只是數字：TestClient 不會真的綁連接埠
BASE = f"http://127.0.0.1:{PORT}"
WS_URL = f"ws://127.0.0.1:{PORT}/ws"
H = hd.H
BAD_TOKEN = {"detail": "通行碼不對"}
# 路由的表，逐條抄一次（和程式裡的 DESK_ROUTES 分開寫，兩邊對不上就是有人改了其中一邊）
ALLOWED = {
    ("GET", "/"), ("WS", "/ws"), ("GET", "/api/meetings"), ("GET", "/api/snapshot"), ("GET", "/api/devices"),
    ("GET", "/api/glossaries"), ("POST", "/api/live/start"), ("POST", "/api/live/skip"), ("POST", "/api/live/pause"),
    ("POST", "/api/live/resume"), ("POST", "/api/stop"), ("POST", "/api/mark"), ("POST", "/api/terms/check"),
    ("GET", "/api/key"), ("POST", "/api/ask"), ("GET", "/api/unfinished"), ("POST", "/api/recover"),
    ("POST", "/api/discard"), ("POST", "/api/open"), ("POST", "/api/action"),
    ("GET", "/api/meetings/{mid}/summary/estimate"), ("POST", "/api/meetings/{mid}/summary"),
    ("GET", "/api/meetings/{mid}/export"),
}
REFUSED = {
    ("POST", "/api/replay"): "小程式版沒有重播",
    **{k: "小程式版還不能用釘選檔案和專案資料夾" for k in [
        ("POST", "/api/pins/check"), ("POST", "/api/project/check"), ("GET", "/api/projects"),
        ("POST", "/api/project/delete")]},
    **{k: "小程式版還不能擷取畫面" for k in [
        ("GET", "/api/screen/windows"), ("POST", "/api/screen/preview"), ("GET", "/api/screen/preview/{preview_id}"),
        ("POST", "/api/screen/preview/drop"), ("POST", "/api/screen/start"), ("POST", "/api/screen/stop"),
        ("GET", "/api/screens/{shot_id}")]},
    ("POST", "/api/room/abandon"): "小程式版沒有這個功能",
}
ABSENT = {("GET", "/api/remote/token"), ("POST", "/api/room/upload"), ("GET", "/api/room/state"),
          ("GET", "/remote.js"), ("GET", "/recorder.js"), ("GET", "/rec-worklet.js")}
NO_GUARD = {("GET", "/"), ("WS", "/ws"), *ABSENT}   # 不經過 guard 的：各自處理
# 空的 {} 會真的做事的路由：改送一份一定被內容檢查擋下的（這裡要看的只是「有沒有被小程式版的表擋掉」）
BODIES = {("POST", "/api/live/start"): {"language": "jp"}}


class Spy:
    """記下哪些來源被用到。key_status、hotword_counter、device_probe 是能用的路由會問的，回假的值；其他的一被呼叫就丟錯。"""

    def __init__(self):
        self.called: list[str] = []

    def refuse(self, name):
        def f(*a, **kw):
            self.called.append(name)
            raise AssertionError(f"這個測試不該用到 {name}")
        return f

    def answer(self, name, value):
        def f(*a, **kw):
            self.called.append(name)
            return value() if callable(value) else value
        return f

    def kw(self) -> dict:
        class Capture:
            windows = staticmethod(self.refuse("screen_capture.windows"))
            source = staticmethod(self.refuse("screen_capture.source"))
        return {"recognizer_factory": self.refuse("recognizer_factory"), "devices_factory": self.refuse("devices_factory"),
                "cloud_factory": self.refuse("cloud_factory"), "summarizer_factory": self.refuse("summarizer_factory"),
                "hotword_counter": self.answer("hotword_counter", 3),
                "key_status": self.answer("key_status", lambda: {"configured": True, "source": "keyring",
                                                                 "host": "gw.example.internal", "desk": True}),
                "device_probe": self.answer("device_probe", lambda: {"sys": "假喇叭", "mic": "假麥克風"}),
                "screen_capture": Capture()}


def make(spy=None, **kw):
    spy = spy or Spy()
    app = create_app(PORT, hd.TOKEN, desk=hd.fake_cfg(port=PORT), **{**spy.kw(), **kw})
    return app, TestClient(app, base_url=BASE), spy


def call(c, method, path, headers):
    body = BODIES.get((method, path), {}) if method == "POST" else None
    return c.request(method, concrete(path), headers=headers, json=body)


def http_routes(app):
    return sorted((m, r.path) for r in app.routes for m in (getattr(r, "methods", None) or ()))


# ---- 每個路由都決定過 ----
def test_every_route_is_in_exactly_one_table():
    app, _, _ = make()
    keys = route_keys(app)
    assert keys == set(DESK_ROUTES) | set(DESK_ABSENT), (keys ^ (set(DESK_ROUTES) | set(DESK_ABSENT)))
    assert not set(DESK_ROUTES) & set(DESK_ABSENT)          # 表裡沒有不存在的路由，也沒有重複決定的
    assert {k for k, v in DESK_ROUTES.items() if v is None} == ALLOWED
    assert {k: v for k, v in DESK_ROUTES.items() if v is not None} == REFUSED
    assert set(DESK_ABSENT) == ABSENT
    assert (DESK_OTHER, DESK_NO_REPLAY, DESK_NO_FILES, DESK_NO_SCREEN) == (
        "小程式版沒有這個功能", "小程式版沒有重播", "小程式版還不能用釘選檔案和專案資料夾", "小程式版還不能擷取畫面")
    # 小程式版沒有多任何路由：和家用的一模一樣（公司網頁版才有的 /pc-capture.js 也沒有）
    assert route_keys(create_app(PORT, hd.TOKEN)) == keys and ("GET", "/pc-capture.js") not in keys


def test_a_route_added_later_is_refused_until_someone_lists_it():
    """沒列在表裡的路由：403「小程式版沒有這個功能」（就算它自己用了 guard）。"""
    from fastapi import Depends

    app, c, _ = make()
    guard = next(d.call for r in app.routes if getattr(r, "path", "") == "/api/meetings" for d in r.dependant.dependencies)
    hit = []

    @app.get("/api/new-thing", dependencies=[Depends(guard)])
    def new_thing():
        hit.append(1)
        return {"ok": True}
    assert c.get("/api/new-thing").status_code == 401                       # 通行碼還是先看
    r = c.get("/api/new-thing", headers=H)
    assert r.status_code == 403 and r.json() == {"detail": DESK_OTHER} and hit == []
    assert route_keys(app) != set(DESK_ROUTES) | set(DESK_ABSENT)           # 上面那個測試會逼人把它列進表裡


# ---- 順序：403 Host／來源 → 401 通行碼 → 403 小程式版不能用 ----
def test_every_guarded_route_checks_origin_then_token_then_the_table():
    app, c, spy = make()
    guarded = [k for k in http_routes(app) if k not in NO_GUARD]
    assert len(guarded) == len(ALLOWED) + len(REFUSED) - 2                  # 扣掉 GET / 和 WS /ws
    with c:
        for method, path in guarded:
            where = (method, path)
            for headers in ({}, {"X-Token": ""}, {"X-Token": "t0ken"}, {"X-Token": hd.TOKEN + "x"}, {"X-Token": hd.TOKEN[:-1]}):
                r = call(c, method, path, headers)
                assert r.status_code == 401 and r.json() == BAD_TOKEN, (where, headers, r.status_code, r.text)
            # Host、來源不對：就算通行碼對、就算這個路由小程式版本來就不能用，也是先回 403 Host／來源
            r = call(c, method, path, {**H, "host": "evil.example"})
            assert r.status_code == 403 and r.json() == {"detail": "不允許的 Host"}, where
            r = call(c, method, path, {"host": f"127.0.0.1:{PORT + 1}"})
            assert r.status_code == 403 and r.json() == {"detail": "不允許的 Host"}, where
            r = call(c, method, path, {**H, "origin": "https://evil.example"})
            assert r.status_code == 403 and r.json() == {"detail": "不允許的來源"}, where
            r = call(c, method, path, {"origin": "https://evil.example"})    # 來源不對又沒有通行碼：先講來源
            assert r.status_code == 403 and r.json() == {"detail": "不允許的來源"}, where
            # 通行碼對
            r = call(c, method, path, H)
            if where in REFUSED:
                assert r.status_code == 403 and r.json() == {"detail": REFUSED[where]}, (where, r.status_code, r.text)
            else:
                assert where in ALLOWED
                body = r.json()
                detail = body.get("detail") if isinstance(body, dict) else None
                assert r.status_code != 401 and detail not in [*REFUSED.values(), DESK_OTHER], (where, r.status_code, r.text)
    # 沒有走到辨識、收音、分析、摘要、畫面擷取的任何一個來源
    assert set(spy.called) <= {"key_status", "hotword_counter", "device_probe"}, spy.called
    assert st.list_meeting_ids() == []


def test_refused_routes_with_real_bodies_do_nothing(tmp_path):
    """帶著合格的內容（不是空的 {}）也一樣 403：不是因為內容不對才沒做事。"""
    app, c, spy = make()
    with c:
        for method, path, body, why in [
                ("POST", "/api/replay", {"source": "recorded", "speed": 0}, DESK_NO_REPLAY),
                ("POST", "/api/pins/check", {"name": "a.md", "text": "內容"}, DESK_NO_FILES),
                ("POST", "/api/project/check", {"path": str(tmp_path)}, DESK_NO_FILES),
                ("GET", "/api/projects", None, DESK_NO_FILES),
                ("POST", "/api/project/delete", {"id": "x"}, DESK_NO_FILES),
                ("GET", "/api/screen/windows", None, DESK_NO_SCREEN),
                ("POST", "/api/screen/preview", {"hwnd": 1}, DESK_NO_SCREEN),
                ("GET", "/api/screen/preview/abc", None, DESK_NO_SCREEN),
                ("POST", "/api/screen/preview/drop", {}, DESK_NO_SCREEN),
                ("POST", "/api/screen/start", {"preview_id": "abc", "send": False}, DESK_NO_SCREEN),
                ("POST", "/api/screen/stop", {}, DESK_NO_SCREEN),
                ("GET", "/api/screens/1", None, DESK_NO_SCREEN),
                ("POST", "/api/room/abandon", {"meeting_id": 1}, DESK_OTHER)]:
            r = c.request(method, path, headers=H, json=body)
            assert r.status_code == 403 and r.json() == {"detail": why}, (method, path, r.status_code, r.text)
            assert r.headers["content-type"] == "application/json"
    assert spy.called == [] and st.list_meeting_ids() == []      # 沒有建立任何會議、沒有碰任何來源
    assert not list(tmp_path.rglob("*.db"))


def test_absent_routes_are_404_like_the_home_port():
    app, c, _ = make()
    home = TestClient(create_app(PORT, hd.TOKEN), base_url=BASE)
    for method, path in sorted(ABSENT):
        for headers in ({}, H, {**H, "x-remote": "1", "x-stream": "s" * 32}):
            kw = {"content": b""} if method == "POST" else {}
            r, r0 = c.request(method, path, headers=headers, **kw), home.request(method, path, headers=headers, **kw)
            assert r.status_code == 404 and r.json() == {"detail": "Not Found"}, (method, path)
            assert (r.status_code, r.content, r.headers["content-type"]) == (r0.status_code, r0.content, r0.headers["content-type"])
    for path in ("/nope", "/index.html", "/pc-capture.js", "/static/recorder.js", "/docs", "/openapi.json", "/api"):
        assert c.get(path, headers=H).status_code == 404, path
    assert c.post("/api/meetings", headers=H, json={}).status_code == 405   # 沒有這個方法：和以前一樣


def test_page_and_websocket_have_the_same_checks_as_home():
    app, c, _ = make()
    assert c.get("/").status_code == 200                                     # 頁面本身不用通行碼（和家用一樣）
    for headers in ({"host": "evil.example"}, {"host": f"127.0.0.1:{PORT + 1}"}, {"origin": "https://evil.example"}):
        assert c.get("/", headers=headers).status_code == 403, headers
    with c:
        with pytest.raises(WebSocketDisconnect) as e:                        # 來源不對：握手就關掉
            with c.websocket_connect(WS_URL, headers={"origin": "https://evil.example"}) as ws:
                ws.receive_text()
        assert e.value.code == 4403
        with pytest.raises(WebSocketDisconnect) as e:                        # Host 不對也一樣
            with c.websocket_connect(f"ws://127.0.0.1:{PORT + 1}/ws", headers={"origin": BASE}) as ws:
                ws.receive_text()
        assert e.value.code == 4403
        with c.websocket_connect(WS_URL, headers={"origin": BASE}) as ws:    # 通行碼不對
            ws.send_text("t0ken")
            with pytest.raises(WebSocketDisconnect) as e:
                ws.receive_text()
            assert e.value.code == 4401
        with c.websocket_connect(WS_URL, headers={"origin": BASE}) as ws:
            ws.send_text(hd.TOKEN)
            snap = ws.receive_json()
            assert snap["type"] == "snapshot" and snap["meeting_id"] is None and "desk" in snap


# ---- 家用：同樣走一遍，回應和以前一樣（小程式版的表不會用到）----
def test_home_app_never_uses_the_desk_table():
    app = create_app(PORT, hd.TOKEN, key_status=lambda: {"configured": False, "source": None, "host": "api.anthropic.com"})
    assert app.state.app.desk is None and app.state.app.cloud_choice == "claude"
    c = TestClient(app, base_url=BASE)
    desk_words = [*REFUSED.values(), DESK_OTHER]
    with c:
        for method, path in [k for k in http_routes(app) if k not in NO_GUARD]:
            r = call(c, method, path, {})
            assert r.status_code == 401 and r.json() == BAD_TOKEN, (method, path)
            if (method, path) in {("GET", "/api/devices"), ("GET", "/api/screen/windows"), ("POST", "/api/screen/preview"),
                                  ("POST", "/api/project/check")}:
                continue   # 家用的這幾個會去問真的裝置、視窗、資料夾（conftest 擋著）：上面的 401 已經夠了
            r = call(c, method, path, H)
            body = r.json()
            detail = body.get("detail") if isinstance(body, dict) else None
            assert not (r.status_code == 403 and detail in desk_words), (method, path, r.text)
            assert not (isinstance(detail, str) and "小程式版" in detail), (method, path, r.text)
        # 幾個在小程式版被擋掉的，家用照常回答
        assert c.get("/api/projects", headers=H).status_code == 200
        r = c.post("/api/replay", headers=H, json={"source": "nope", "speed": 0})
        assert r.status_code != 403
        r = c.post("/api/room/abandon", headers=H, json={"meeting_id": 999})
        assert r.status_code == 404
        assert "desk" not in c.get("/api/snapshot", headers=H).json()


# ---- 建立程式時就拒絕的組合 ----
@pytest.mark.parametrize("missing", ["recognizer_factory", "cloud_factory", "summarizer_factory", "key_status",
                                     "hotword_counter"])
def test_desk_app_without_a_source_is_refused(missing):
    """少給一個就會默默用到家用的預設值（這台電腦的 Breeze、Claude）：直接不建立。"""
    kw = Spy().kw()
    del kw[missing]
    with pytest.raises(ValueError) as e:
        create_app(PORT, hd.TOKEN, desk=hd.fake_cfg(port=PORT), **kw)
    assert str(e.value) == DESK_NEEDS == "小程式版一定要給辨識、分析、摘要、金鑰狀態的來源"


def test_desk_app_with_no_sources_at_all_is_refused():
    with pytest.raises(ValueError, match="小程式版一定要給"):
        create_app(PORT, hd.TOKEN, desk=hd.fake_cfg(port=PORT))


def test_desk_cannot_be_combined_with_company_or_remote(tmp_path):
    from helpers.company import make_cfg

    remote = RemoteConfig(host="pc.example.ts.net", owner="owner@example.com", port=PORT + 1)
    for extra in ({"company": make_cfg(tmp_path)}, {"remote": remote}, {"company": make_cfg(tmp_path), "remote": remote}):
        with pytest.raises(ValueError) as e:
            create_app(PORT, hd.TOKEN, desk=hd.fake_cfg(port=PORT), **Spy().kw(), **extra)
        assert str(e.value) == DESK_NOT_WITH == "小程式版不能和公司網頁版或手機連線一起開"
