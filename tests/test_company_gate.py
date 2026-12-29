"""公司模式（create_app(company=...)）擋掉什麼：每個路由都決定過、沒有通行碼一律 401、不能用的 403 加上原因、
開始會議的內容規則、不連到 Claude 的三道（get_client、_create／summarize、App 自己的預設值）、補做辨識不補分析。

不開真的連接埠（TestClient）、不載入真的辨識模型、不碰真的收音裝置和認證管理員、不連網。設定都在 tmp_path；
公司的設定直接用 from_dict 做出來傳給 create_app（不靠整個程式共用的 current()），需要「整個程式都是公司模式」的測試
才把 DEFAULT_PATH 指到暫存資料夾裡的 server.json。
"""
import json
import sys
import time

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient

from helpers.company import PORT, TOKEN, company_dict, make_cfg, use_fake_acl
from meeting_tool import claude
from meeting_tool import remote as remote_mod
from meeting_tool import run_live
from meeting_tool import server as server_mod
from meeting_tool import server_config as sc
from meeting_tool import store as st
from meeting_tool import whisper_asr
from meeting_tool.analyzer import P3_4
from meeting_tool.remote import RemoteConfig
from meeting_tool.server import (COMPANY_ABSENT, COMPANY_ANALYSIS, COMPANY_ASK, COMPANY_DEVICES, COMPANY_EXTRAS,
                                 COMPANY_NO_DEVICES, COMPANY_OTHER, COMPANY_PINS, COMPANY_PROJECT, COMPANY_REPLAY,
                                 COMPANY_ROUTES, COMPANY_SCREEN, COMPANY_SOURCES, COMPANY_SUMMARY, PC_FILES, create_app)
from meeting_tool.server import _company_hotword_counter as REAL_HOTWORDS   # conftest 換掉之前的（這一行在收集測試時執行）
from meeting_tool.server import _company_recognizer as REAL_RECOGNIZER
from meeting_tool.server_config import CompanyBlocked
from test_live import FakeRecognizer, data_dir, make_audio, seg_factory, write_wav  # noqa: F401
from test_remote_gate import concrete, route_keys
from test_room_core import wait_until

BASE = f"http://127.0.0.1:{PORT}"
H = {"X-Token": TOKEN}
BAD_TOKEN = {"detail": "通行碼不對"}
STUB_KEY = {"configured": False, "source": None, "host": "", "company": True}
# 不經過 guard 的七個路由：各自處理，不用通行碼
NO_GUARD = {("GET", "/"), ("WS", "/ws"), *(("GET", f"/{n}") for n in PC_FILES), *COMPANY_ABSENT}
REFUSED = {
    ("GET", "/api/devices"): "公司版不使用伺服器的麥克風或喇叭，請在瀏覽器選麥克風",
    **{k: "公司版不能擷取畫面" for k in [
        ("GET", "/api/screen/windows"), ("POST", "/api/screen/preview"), ("GET", "/api/screen/preview/{preview_id}"),
        ("POST", "/api/screen/preview/drop"), ("POST", "/api/screen/start"), ("POST", "/api/screen/stop"),
        ("GET", "/api/screens/{shot_id}")]},
    **{k: "公司版不能使用專案資料夾" for k in [("POST", "/api/project/check"), ("GET", "/api/projects"),
                                              ("POST", "/api/project/delete")]},
    ("POST", "/api/pins/check"): "公司版這一版只做逐字稿，不能釘選檔案",
    ("POST", "/api/ask"): "公司版這一版只做逐字稿，不能提問",
    **{k: "公司版這一版只做逐字稿，還不能產生會後摘要" for k in [("GET", "/api/meetings/{mid}/summary/estimate"),
                                                              ("POST", "/api/meetings/{mid}/summary")]},
    ("POST", "/api/replay"): "公司版不能重播",
}
ALLOWED = {
    ("GET", "/"), ("WS", "/ws"), ("GET", "/recorder.js"), ("GET", "/rec-worklet.js"), ("GET", "/pc-capture.js"),
    ("GET", "/api/meetings"), ("GET", "/api/snapshot"), ("GET", "/api/glossaries"), ("POST", "/api/live/start"),
    ("POST", "/api/live/pause"), ("POST", "/api/live/resume"), ("POST", "/api/live/skip"), ("POST", "/api/stop"),
    ("POST", "/api/mark"), ("POST", "/api/terms/check"), ("GET", "/api/key"), ("GET", "/api/unfinished"),
    ("POST", "/api/recover"), ("POST", "/api/discard"), ("POST", "/api/open"), ("POST", "/api/action"),
    ("GET", "/api/meetings/{mid}/export"), ("POST", "/api/room/upload"), ("GET", "/api/room/state"),
    ("POST", "/api/room/abandon"),
}


class Spy:
    """公司模式不該用到的東西：被呼叫就記下來並丟錯。"""

    def __init__(self):
        self.called: list[str] = []

    def factory(self, name):
        def refuse(*a, **kw):
            self.called.append(name)
            raise AssertionError(f"公司模式不該用到 {name}")
        return refuse

    def kw(self) -> dict:
        class Capture:
            windows = staticmethod(self.factory("screen_capture.windows"))
            source = staticmethod(self.factory("screen_capture.source"))
        return {"recognizer_factory": self.factory("recognizer_factory"), "devices_factory": self.factory("devices_factory"),
                "cloud_factory": self.factory("cloud_factory"), "summarizer_factory": self.factory("summarizer_factory"),
                "hotword_counter": self.factory("hotword_counter"), "key_status": self.factory("key_status"),
                "device_probe": self.factory("device_probe"), "screen_capture": Capture()}


def make(tmp_path, spy=None, **kw):
    cfg = make_cfg(tmp_path)
    app = create_app(PORT, TOKEN, company=cfg, **{**(spy.kw() if spy else {}), **kw})
    return app, TestClient(app, base_url=BASE)


def call(c, method, path, headers, **kw):
    return c.request(method, concrete(path), headers=headers, **({"json": {}} if method == "POST" and not kw else kw))


def http_routes(app):
    return sorted((m, r.path) for r in app.routes for m in (getattr(r, "methods", None) or ()))


@pytest.fixture
def company_wide(tmp_path, monkeypatch):
    """整個程式都是公司模式：DEFAULT_PATH 指到暫存資料夾裡一份可以用的 server.json。"""
    use_fake_acl(monkeypatch)   # 不讀真的 Windows 權限
    root = tmp_path / "program"
    root.mkdir()
    (root / "server.json").write_text(json.dumps(company_dict(tmp_path)), encoding="utf-8")
    monkeypatch.setattr(sc, "DEFAULT_PATH", root / "server.json")
    sc.reset()
    assert sc.current() is not None
    return root


# ---- 每個路由都決定過 ----
def test_every_route_is_in_exactly_one_table(tmp_path):
    app, _ = make(tmp_path)
    keys = route_keys(app)
    assert keys == set(COMPANY_ROUTES) | set(COMPANY_ABSENT) and not set(COMPANY_ROUTES) & set(COMPANY_ABSENT)
    assert COMPANY_ABSENT == (("GET", "/remote.js"), ("GET", "/api/remote/token"))
    assert {k for k, v in COMPANY_ROUTES.items() if v is None} == ALLOWED          # 能用的就這些
    assert {k: v for k, v in COMPANY_ROUTES.items() if v is not None} == REFUSED   # 不能用的和各自的原因
    assert len(keys) == 43 and COMPANY_OTHER == "公司版沒有這個功能"
    # 家用的路由一個都不多：只差公司模式才有的 /pc-capture.js
    home = create_app(PORT, TOKEN)
    assert route_keys(home) == keys - {("GET", "/pc-capture.js")}


def test_company_and_remote_cannot_be_combined(tmp_path):
    with pytest.raises(ValueError, match="公司模式不開手機／平板連線"):
        create_app(PORT, TOKEN, company=make_cfg(tmp_path),
                   remote=RemoteConfig(host="pc.example.ts.net", owner="owner@example.com", port=PORT + 1))


def test_create_app_does_not_read_the_process_wide_config(tmp_path, monkeypatch):
    def boom():
        raise AssertionError("create_app 不可以讀 server.json")
    monkeypatch.setattr(sc, "current", boom)
    app, c = make(tmp_path)
    assert app.state.app.company is not None and c.get("/api/snapshot", headers=H).status_code == 200
    assert create_app(PORT, TOKEN).state.app.company is None


# ---- 沒有通行碼：401；Host、來源不對：403；順序是 403 Host → 401 通行碼 → 403 公司版不能用 ----
def test_every_guarded_route_needs_the_token_and_refusals_come_after_it(tmp_path):
    spy = Spy()
    app, c = make(tmp_path, spy)
    guarded = [k for k in http_routes(app) if k not in NO_GUARD]
    assert len(guarded) == 43 - 7
    with c:
        for method, path in guarded:
            where = (method, path)
            for headers in ({}, {"X-Token": ""}, {"X-Token": "t0ken"}, {"X-Token": TOKEN + "x"}, {"X-Token": TOKEN[:-1]}):
                r = call(c, method, path, headers)
                assert r.status_code == 401 and r.json() == BAD_TOKEN, (where, headers, r.status_code, r.text)
            # Host、來源不對：就算通行碼對、就算這個路由公司版本來就不能用，也是先回 403 Host／來源
            r = call(c, method, path, {**H, "host": "evil.example"})
            assert r.status_code == 403 and r.json() == {"detail": "不允許的 Host"}, where
            r = call(c, method, path, {"host": f"127.0.0.1:{PORT + 1}"})
            assert r.status_code == 403 and r.json() == {"detail": "不允許的 Host"}, where
            r = call(c, method, path, {**H, "origin": "https://evil.example"})
            assert r.status_code == 403 and r.json() == {"detail": "不允許的來源"}, where
            # 通行碼對
            r = call(c, method, path, H)
            if where in REFUSED:
                assert r.status_code == 403 and r.json() == {"detail": REFUSED[where]}, (where, r.status_code, r.text)
            else:
                body = r.json()
                detail = body.get("detail") if isinstance(body, dict) else None
                assert r.status_code != 401 and detail not in [*REFUSED.values(), COMPANY_OTHER], (
                    where, r.status_code, r.text)
    # 沒有走到收音裝置、視窗、Claude、辨識模型的任何一個工廠。key_status 是能用的 /api/key、/api/snapshot 問的
    # （公司版的預設值固定回「沒有金鑰」，不讀認證管理員，見 test_default_factories_...）
    assert set(spy.called) <= {"key_status"}


def test_refused_routes_with_real_bodies_never_reach_a_factory(tmp_path):
    """帶著合格的內容（不是空的 {}）也一樣 403：不是因為內容不對才沒做事。"""
    spy = Spy()
    app, c = make(tmp_path, spy)
    with c:
        for method, path, body, why in [
                ("GET", "/api/devices", None, COMPANY_DEVICES),
                ("GET", "/api/screen/windows", None, COMPANY_SCREEN),
                ("POST", "/api/screen/preview", {"hwnd": 1}, COMPANY_SCREEN),
                ("POST", "/api/screen/start", {"preview_id": "abc", "send": False}, COMPANY_SCREEN),
                ("POST", "/api/screen/stop", {}, COMPANY_SCREEN),
                ("GET", "/api/screens/1", None, COMPANY_SCREEN),
                ("POST", "/api/project/check", {"path": str(tmp_path)}, COMPANY_PROJECT),
                ("GET", "/api/projects", None, COMPANY_PROJECT),
                ("POST", "/api/project/delete", {"id": "x"}, COMPANY_PROJECT),
                ("POST", "/api/pins/check", {"name": "a.md", "text": "內容"}, COMPANY_PINS),
                ("POST", "/api/ask", {"question": "這段在說什麼？"}, COMPANY_ASK),
                ("GET", "/api/meetings/1/summary/estimate", None, COMPANY_SUMMARY),
                ("POST", "/api/meetings/1/summary", {}, COMPANY_SUMMARY),
                ("POST", "/api/replay", {"source": "recorded", "speed": 0}, COMPANY_REPLAY)]:
            r = c.request(method, path, headers=H, json=body)
            assert r.status_code == 403 and r.json() == {"detail": why}, (method, path, r.status_code, r.text)
            assert r.headers["content-type"] == "application/json"
    assert spy.called == [] and st.list_meeting_ids() == []      # 沒有建立任何會議、沒有碰任何工廠


def test_absent_routes_are_404_like_the_home_pc_port(tmp_path):
    app, c = make(tmp_path)
    home = TestClient(create_app(PORT, TOKEN), base_url=BASE)
    for path in ("/remote.js", "/api/remote/token"):
        for headers in ({}, H, {**H, "x-remote": "1"}):
            r, r0 = c.get(path, headers=headers), home.get(path, headers=headers)
            assert r.status_code == 404 and r.json() == {"detail": "Not Found"}, path
            assert (r.status_code, r.content, r.headers["content-type"]) == (r0.status_code, r0.content, r0.headers["content-type"])
    for path in ("/nope", "/index.html", "/static/pc-capture.js", "/PC-CAPTURE.JS", "/docs", "/openapi.json", "/api"):
        assert c.get(path, headers=H).status_code == 404, path
    assert c.post("/api/meetings", headers=H, json={}).status_code == 405   # 沒有這個方法：和以前一樣


def test_a_route_added_later_is_refused_until_it_is_listed(tmp_path):
    """之後新增、沒列進 COMPANY_ROUTES 的路由：有通行碼也是 403「公司版沒有這個功能」，不會不小心開放。"""
    app, c = make(tmp_path)
    guard = next(r for r in app.routes if r.path == "/api/snapshot").dependencies[0].dependency
    ran = []
    app.add_api_route("/api/brand-new/{x}", lambda x: ran.append(x) or {"ok": True}, methods=["GET", "POST"],
                      dependencies=[Depends(guard)])
    for method in ("GET", "POST"):
        r = c.request(method, "/api/brand-new/1")
        assert r.status_code == 401 and r.json() == BAD_TOKEN
        r = c.request(method, "/api/brand-new/1", headers=H)
        assert r.status_code == 403 and r.json() == {"detail": "公司版沒有這個功能"}
    assert ran == []


def test_non_ascii_or_odd_tokens_are_401_not_500(tmp_path):
    app, c = make(tmp_path)
    with c:
        for raw in ("通行碼".encode("utf-8"), b"\xff\xfe", TOKEN.encode() + b"\xe9", b" " + TOKEN.encode() + b"x"):
            r = c.get("/api/snapshot", headers={"X-Token": raw})
            assert r.status_code == 401 and r.json() == BAD_TOKEN, raw
            r = c.get("/api/devices", headers={"X-Token": raw})          # 不能用的路由也一樣先 401
            assert r.status_code == 401 and r.json() == BAD_TOKEN, raw
        assert c.get("/api/snapshot", headers=H).status_code == 200


# ---- 開始會議的內容規則 ----
ROOM = {"stream_id": "A" * 22, "label": "", "agc": False, "codec": 0}


def test_live_start_body_rules(tmp_path):
    spy = Spy()
    app, c = make(tmp_path, spy)
    ok = {"title": "週會", "language": "zh", "sources": ["room"], "room": ROOM, "analysis": "none"}
    cases = [
        ({"analysis": "claude"}, COMPANY_ANALYSIS), ({"analysis": "qwen"}, COMPANY_ANALYSIS), ({"analysis": ""}, COMPANY_ANALYSIS),
        ({"sources": ["sys", "mic"]}, COMPANY_SOURCES), ({"sources": ["mic"]}, COMPANY_SOURCES), ({"sources": []}, COMPANY_SOURCES),
        ({"sources": ["room", "mic"]}, COMPANY_SOURCES), ({"sources": ["room", "room"]}, COMPANY_SOURCES),
        ({"room": None}, COMPANY_SOURCES),
        ({"pins": [{"name": "a.md", "data": "eA=="}]}, COMPANY_EXTRAS),
        ({"project": {"path": str(tmp_path), "sha": "0" * 64}}, COMPANY_EXTRAS),
        ({"screen_send": True}, COMPANY_EXTRAS), ({"glossary": "llm"}, COMPANY_EXTRAS), ({"glossary": "../x"}, COMPANY_EXTRAS),
        ({"glossary": ""}, COMPANY_EXTRAS),
    ]
    with c:
        for change, why in cases:
            r = c.post("/api/live/start", json={**ok, **change}, headers=H)
            assert r.status_code == 403 and r.json() == {"detail": why}, (change, r.status_code, r.text)
        # 什麼都沒寫（家用的預設是電腦收音＋Claude）：公司版不會照那個預設開始
        r = c.post("/api/live/start", json={}, headers=H)
        assert r.status_code == 403 and r.json() == {"detail": COMPANY_SOURCES}
        # 沒寫 analysis：當成 none，不是 Claude（這裡因為別的原因被擋，原因不是「不會連到 Claude」）
        r = c.post("/api/live/start", json={k: v for k, v in ok.items() if k != "analysis"} | {"screen_send": True}, headers=H)
        assert r.json() == {"detail": COMPANY_EXTRAS}
        # 分析先看、再看來源、再看其他
        r = c.post("/api/live/start", json={**ok, "analysis": "claude", "sources": ["mic"], "screen_send": True}, headers=H)
        assert r.json() == {"detail": COMPANY_ANALYSIS}
        # 語言、room 的檢查照舊（400）
        assert c.post("/api/live/start", json={**ok, "language": "jp"}, headers=H).status_code == 400
        r = c.post("/api/live/start", json={**ok, "room": {**ROOM, "stream_id": "短"}}, headers=H)
        assert r.status_code == 400
        r = c.post("/api/live/start", json={**ok, "room": {**ROOM, "codec": 1}}, headers=H)
        assert r.status_code == 400 and "codec 0" in r.json()["detail"]
        # 沒有通行碼：401，不管內容
        assert c.post("/api/live/start", json={**ok, "analysis": "claude"}).status_code == 401
    assert spy.called == [] and st.list_meeting_ids() == [] and app.state.app.built is None


def test_live_start_without_analysis_is_transcript_only_and_starts(tmp_path):
    """沒寫 analysis 的開始會議：照 none 開始（用假的辨識；收音的部分在 test_company_room.py）。"""
    from test_power import FakeKernel32
    spy = Spy()
    app, c = make(tmp_path, spy, recognizer_factory=lambda lang: FakeRecognizer(), kernel32=FakeKernel32(),
                  key_status=lambda: dict(STUB_KEY), live_kw={"segmenter_factory": seg_factory, "sync_sec": 0.0})
    with c:
        r = c.post("/api/live/start", json={"sources": ["room"], "room": ROOM, "terms": []}, headers=H)
        assert r.status_code == 200, r.text
        snap = c.get("/api/snapshot", headers=H).json()
        assert snap["status"]["llm"] == "none" and snap["status"]["sends_data"] is False
        assert c.post("/api/stop", json={"meeting_id": r.json()["meeting_id"], "force": True}, headers=H).status_code == 200
        assert wait_until(lambda: not app.state.app.live_running())
    assert spy.called == []


# ---- Claude：第一道（get_client）、第二道（_create、summarize）----
class Untouchable:
    """假的 client：碰任何屬性都算失敗。"""

    def __init__(self):
        object.__setattr__(self, "touched", [])

    def __getattr__(self, name):
        self.touched.append(name)
        raise AssertionError(f"公司模式不可以用到 Claude 的 client（{name}）")


def test_get_client_is_blocked_before_the_sdk_or_the_key(company_wide, monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)   # 真的去 import 會是 ImportError，不是 CompanyBlocked
    monkeypatch.setitem(sys.modules, "keyring", None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-a-real-key")
    with pytest.raises(CompanyBlocked) as e:
        claude.get_client()
    assert str(e.value) == "公司版不會連到 Claude（Anthropic）"
    with pytest.raises(CompanyBlocked):
        claude.ClaudeSummarizer()                          # 沒給 client：走 get_client
    assert claude.key_status() == STUB_KEY                 # 不 import keyring、不看環境變數裡的金鑰


def test_injected_clients_are_blocked_before_they_are_touched(company_wide, monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)
    client = Untouchable()
    with pytest.raises(CompanyBlocked, match="公司版不會連到 Claude"):
        claude._create(client, 5.0, model="claude-x", max_tokens=1, messages=[])
    summ = claude.ClaudeSummarizer(client)
    with pytest.raises(CompanyBlocked, match="公司版不會連到 Claude"):
        summ.summarize({"prompt_version": claude.SUMMARY_VERSION, "model": "claude-x", "effort": "low"})
    assert client.touched == []


@pytest.mark.parametrize("name,text", [("server.json", "{"), ("server.json.txt", "{}"), ("server (1).json", "{}")])
def test_a_broken_or_misnamed_config_also_blocks_claude(tmp_path, monkeypatch, name, text):
    root = tmp_path / "program"
    root.mkdir()
    (root / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(sc, "DEFAULT_PATH", root / "server.json")
    sc.reset()
    monkeypatch.setitem(sys.modules, "anthropic", None)
    monkeypatch.setitem(sys.modules, "keyring", None)
    client = Untouchable()
    for blocked in (claude.get_client, lambda: claude._create(client, 5.0),
                    lambda: claude.ClaudeSummarizer(client).summarize({"prompt_version": claude.SUMMARY_VERSION})):
        with pytest.raises(CompanyBlocked) as e:
            blocked()
        assert str(e.value).startswith("公司設定檔有問題，不連到 Claude：")
    assert claude.key_status() == STUB_KEY and client.touched == []


def test_home_mode_is_not_blocked(monkeypatch):
    """沒有設定檔：forbid_claude 什麼都不做，get_client 照舊往下走（這裡用假的 SDK，看它有沒有被用到）。"""
    assert sc.current() is None
    made = []

    class FakeSDK:
        class Anthropic:
            def __init__(self, **kw):
                made.append(sorted(kw))
    monkeypatch.setitem(sys.modules, "anthropic", FakeSDK)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-a-real-key")
    assert isinstance(claude.get_client(), FakeSDK.Anthropic) and made == [["api_key", "max_retries"]]


# ---- Claude：第三道（App 自己的預設值，只看 company=，不看 current()）----
def test_default_factories_of_a_company_app_block_without_the_process_wide_config(tmp_path, monkeypatch):
    assert sc.current() is None                                   # 整個程式看起來是家用
    monkeypatch.setitem(sys.modules, "anthropic", None)
    monkeypatch.setitem(sys.modules, "keyring", None)
    app, c = make(tmp_path)                                       # 什麼都沒注入
    state = app.state.app
    for f in (state.cloud_factory, state.summarizer_factory):
        with pytest.raises(CompanyBlocked) as e:
            f()
        assert str(e.value) == "公司版不會連到 Claude（Anthropic）"
    for f in (state.device_probe, lambda: state.devices_factory(("mic",)), state.screen_capture.windows,
              lambda: state.screen_capture.source(1, (0, 0, 1, 1))):
        with pytest.raises(RuntimeError) as e:
            f()
        assert str(e.value) == COMPANY_NO_DEVICES == "公司版不使用伺服器的收音裝置／視窗"
    assert state.key_status() == STUB_KEY
    with c:
        r = c.get("/api/key", headers=H)
        assert r.status_code == 200 and r.json() == STUB_KEY     # 面板問金鑰：固定回「沒有」，不讀認證管理員
        snap = c.get("/api/snapshot", headers=H).json()
        assert snap["remote"] == {"enabled": False} and snap["key"] == STUB_KEY
        assert "手機" not in json.dumps(snap, ensure_ascii=False)
    assert state.remote is None and state.remote_token is None and state.health_thread is None


def test_default_recognizer_and_hotword_counter_follow_the_config(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(server_mod, "_company_recognizer", lambda cfg, language: seen.append(("asr", cfg, language)) or "REC")
    monkeypatch.setattr(server_mod, "_company_hotword_counter", lambda cfg, text: seen.append(("hot", cfg, text)) or 7)
    app, _ = make(tmp_path)
    state, cfg = app.state.app, app.state.app.company
    assert seen == []                                             # 建立 App 時還不載入
    assert state.recognizer_factory("en") == "REC" and state.hotword_counter("Kubernetes") == 7
    assert seen == [("asr", cfg, "en"), ("hot", cfg, "Kubernetes")]
    # 真的那兩個函式：照 server.json 的 asr（資料夾、裝置、第幾張顯示卡、精度）
    made = []

    class Rec:
        def __init__(self, model_dir, **kw):
            made.append((model_dir, kw))
    monkeypatch.setattr(whisper_asr, "Recognizer", Rec)
    monkeypatch.setattr(whisper_asr, "hotword_tokens", lambda text, model_dir: made.append((text, model_dir)) or 3)
    cfg2 = make_cfg(tmp_path, asr={"model_dir": (tmp_path / "co-model").as_posix(), "device": "cpu", "device_index": 2,
                                   "compute_type": "int8"})
    assert isinstance(REAL_RECOGNIZER(cfg2, "zh"), Rec) and REAL_HOTWORDS(cfg2, "名詞") == 3
    assert made == [(tmp_path / "co-model", {"language": "zh", "device": "cpu", "device_index": 2, "compute_type": "int8"}),
                    ("名詞", tmp_path / "co-model")]


def test_recognizer_passes_device_index_to_the_model(tmp_path, monkeypatch):
    """whisper_asr.Recognizer 多了 device_index（預設 0，和 faster-whisper 自己的預設一樣）。用假的 faster_whisper，不載入模型。"""
    made = []

    class WhisperModel:
        def __init__(self, path, **kw):
            made.append((path, kw))

        def transcribe(self, audio, **kw):
            return iter(()), None

    class FakeFW:
        pass
    FakeFW.WhisperModel = WhisperModel
    monkeypatch.setitem(sys.modules, "faster_whisper", FakeFW)
    whisper_asr.Recognizer(tmp_path / "m", device="cpu", compute_type="int8", device_index=3)
    whisper_asr.Recognizer(tmp_path / "m", device="cpu", compute_type="int8")
    assert [kw["device_index"] for _, kw in made] == [3, 0]
    assert made[0] == (str(tmp_path / "m"), {"device": "cpu", "device_index": 3, "compute_type": "int8", "local_files_only": True})


# ---- 補做辨識：只補逐字稿，不補分析 ----
def unfinished_claude_meeting():
    """一場記著用過 Claude 的會議（例如從家裡複製到 data_dir 的），還有一段錄音沒辨識。"""
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    try:
        for k, v in {"title": "從家裡複製來的", "mode": "live", "llm": "claude-sonnet-4-5", "prompt_version": P3_4,
                     "translate": "claude-haiku-4-5", "language": "zh", "started_at": "2026-12-01T10:00:00+08:00"}.items():
            s.set_meta(k, v)
        folder = st.meeting_db(mid).parent / "audio"
        folder.mkdir(exist_ok=True)
        write_wav(folder / "sys-0001.wav", make_audio())
        s.add_audio_chunk("sys", "audio/sys-0001.wav", 0.0, 30.7)
    finally:
        s.close()
    return mid


def recover_and_wait(app, c, mid):
    state, msgs = app.state.app, []
    real = state.publish
    state.publish = lambda m: (msgs.append(m), real(m))[-1]
    with c:
        assert [u["id"] for u in c.get("/api/unfinished", headers=H).json()] == [mid]
        r = c.post("/api/recover", json={"meeting_id": mid}, headers=H)
        assert r.status_code == 200, r.text
        end = time.monotonic() + 30
        while state.recovering is not None and time.monotonic() < end:
            time.sleep(0.02)
        assert state.recovering is None
        assert c.get("/api/unfinished", headers=H).json() == []
    return msgs


def test_recover_in_company_mode_never_tries_to_analyze(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)
    monkeypatch.setitem(sys.modules, "keyring", None)
    mid = unfinished_claude_meeting()
    # cloud_factory、summarizer_factory 用預設值（公司版自己的那道）；辨識用假的
    app, c = make(tmp_path, recognizer_factory=lambda lang: FakeRecognizer(), live_kw={"segmenter_factory": seg_factory})
    called = []
    real_cloud = app.state.app.cloud_factory
    app.state.app.cloud_factory = lambda: (called.append("cloud"), real_cloud())[1]
    msgs = recover_and_wait(app, c, mid)
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        segs, meta = s.segments(), s.meta()
    finally:
        s.close()
    added = [x for x in segs if x["kind"] == "recovered"]
    assert len(added) >= 3 and "ended_at" in meta and "recovered_analysis" not in meta
    notices = [m["message"] for m in msgs if m["type"] == "notice" and "補做完成" in m["message"]]
    assert notices == [f"第 {mid} 場補做完成：新增 {len(added)} 句，已有的 0 句略過"]     # 就這一句，後面沒有「沒有補分析」
    assert not any(m["type"] == "error" for m in msgs) and called == []                # 連 cloud_factory 都沒呼叫
    assert sys.modules["anthropic"] is None and sys.modules["keyring"] is None          # 什麼都沒載入
    assert not any("Claude" in json.dumps(m, ensure_ascii=False) or "Anthropic" in json.dumps(m, ensure_ascii=False)
                   for m in msgs)


def test_recover_in_home_mode_still_tries(tmp_path):
    """對照：家用的 App 對同一種會議照舊會去補分析（這裡的 cloud_factory 是假的，只看有沒有被呼叫）。"""
    mid = unfinished_claude_meeting()
    called = []

    def cloud():
        called.append("cloud")
        raise RuntimeError("測試用：不連網")
    app = create_app(PORT, TOKEN, recognizer_factory=lambda lang: FakeRecognizer(), cloud_factory=cloud,
                     live_kw={"segmenter_factory": seg_factory})
    msgs = recover_and_wait(app, TestClient(app, base_url=BASE), mid)
    assert called == ["cloud"] and any("沒有補分析：RuntimeError" in m.get("message", "") for m in msgs)


# ---- 命令列 ----
@pytest.mark.parametrize("broken", [False, True])
def test_run_live_and_remote_cli_exit_78_in_company_mode(company_wide, capsys, monkeypatch, broken):
    if broken:   # 設定檔壞掉也算公司模式
        (company_wide / "server.json").write_text("{", encoding="utf-8")
        sc.reset()
    monkeypatch.setattr(sys, "argv", ["run_live", "--device"])
    with pytest.raises(SystemExit) as e:
        run_live.main()
    assert e.value.code == 78
    out, err = capsys.readouterr()
    assert out == "" and err.strip() == "公司模式只從面板使用"

    def no_tailscale(*a, **kw):
        raise AssertionError("公司模式不可以執行 tailscale")
    for argv in (["setup"], ["status"], []):
        with pytest.raises(SystemExit) as e:
            remote_mod.main(argv, run=no_tailscale, ask=no_tailscale, out=no_tailscale)
        assert e.value.code == 78
        out, err = capsys.readouterr()
        assert out == "" and err.strip() == "公司模式不開手機／平板連線"


def test_remote_cli_is_unchanged_in_home_mode(capsys):
    """沒有設定檔：remote.main 照舊（這裡只看它走到自己的參數檢查，不是被公司模式擋掉）。"""
    with pytest.raises(SystemExit) as e:
        remote_mod.main([])
    assert e.value.code == 2 and "公司模式" not in capsys.readouterr().err
