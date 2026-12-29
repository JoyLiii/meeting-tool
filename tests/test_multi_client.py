"""兩台裝置同時開著：

- 即時會議進行中、暫停中、正在結束時，開始會議和重播回 409，不會悄悄把進行中的會議結束；
  已經結束的即時會議、重播、開啟的舊會議照常換掉。
- 暫停、繼續、停止、★、跳到現在可以帶 meeting_id（內容或 ?mid=），不是目前那場就回 409；不帶就和以前一樣。

不載入真的辨識模型，也不開真的收音裝置：用音檔模擬收音、假的辨識器。
"""
import threading
import time

import pytest
from fastapi.testclient import TestClient

from meeting_tool import capture
from meeting_tool import server as server_mod
from meeting_tool.capture import MeetingClock
from meeting_tool.server import INDEX, LIVE_BUSY, STALE, create_app
from test_live import FakeRecognizer, data_dir, make_audio, no_cloud, seg_factory, write_wav  # noqa: F401
from test_skeleton import make_source

H = {"X-Token": "t0ken"}
LIVE = {"title": "週會", "sources": ["sys"], "analysis": "none"}


def wait_until(cond, sec=30):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def make(tmp_path, speed=1.0, recognizer=None):
    """音檔約 30 秒；speed 1.0 時會議一直進行到按停止（測試裡的檢查遠比 30 秒快）。"""
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    app = create_app(8765, "t0ken", recognizer_factory=lambda lang: recognizer or FakeRecognizer(),
                     devices_factory=lambda sources: capture.FileSet({"sys": wav}),
                     clock_factory=lambda: MeetingClock(speed), live_kw={"segmenter_factory": seg_factory},
                     cloud_factory=no_cloud)
    return app, TestClient(app, base_url="http://127.0.0.1:8765")


def snap(c):
    return c.get("/api/snapshot", headers=H).json()


def test_start_or_replay_while_live_is_refused_and_the_meeting_keeps_running(tmp_path):
    src, _ = make_source()
    app, c = make(tmp_path)
    state = app.state.app
    with c:
        mid = c.post("/api/live/start", json=LIVE, headers=H).json()["meeting_id"]
        thread = state.thread
        r = c.post("/api/live/start", json={**LIVE, "title": "另一台按的"}, headers=H)
        assert r.status_code == 409 and r.json()["detail"] == LIVE_BUSY
        r = c.post("/api/replay", json={"source": src, "speed": 0}, headers=H)
        assert r.status_code == 409 and r.json()["detail"] == LIVE_BUSY
        s = snap(c)
        assert s["meeting_id"] == mid and s["status"]["running"] is True and not state.stop.is_set()
        assert state.thread is thread and thread.is_alive() and state.starting is False
        # 暫停中也算進行中
        assert c.post("/api/live/pause", json={"meeting_id": mid}, headers=H).status_code == 200
        assert c.post("/api/live/start", json=LIVE, headers=H).status_code == 409
        assert c.post("/api/replay", json={"source": src, "speed": 0}, headers=H).status_code == 409
        assert snap(c)["status"]["paused"] is True and snap(c)["meeting_id"] == mid
        assert c.post("/api/live/resume", json={"meeting_id": mid}, headers=H).status_code == 200
        assert c.post("/api/stop", json={"meeting_id": mid}, headers=H).status_code == 200
        assert wait_until(lambda: snap(c)["after"] is not None)
        # 已經結束的即時會議：照常換掉
        rid = c.post("/api/replay", json={"source": src, "speed": 0}, headers=H).json()["meeting_id"]
        assert rid != mid and snap(c)["meeting_id"] == rid
    assert not thread.is_alive()


def test_stopping_meeting_also_blocks_until_it_has_ended(tmp_path):
    gate = threading.Event()

    class Slow(FakeRecognizer):
        def __call__(self, audio):
            gate.wait(20)                 # 辨識卡住：結束時要等它把剩下的句子做完
            return super().__call__(audio)
    src, _ = make_source()
    app, c = make(tmp_path, speed=20.0, recognizer=Slow())
    with c:
        mid = c.post("/api/live/start", json=LIVE, headers=H).json()["meeting_id"]
        # 音檔放完（約 1.5 秒）就開始結束，第一句還卡在辨識：一直停在「正在結束」
        assert wait_until(lambda: snap(c)["status"].get("stopping") is True, 20)
        r = c.post("/api/live/start", json=LIVE, headers=H)
        assert r.status_code == 409 and r.json()["detail"] == LIVE_BUSY
        assert c.post("/api/replay", json={"source": src, "speed": 0}, headers=H).status_code == 409
        assert snap(c)["meeting_id"] == mid
        gate.set()
        assert wait_until(lambda: snap(c)["after"] is not None)
        assert c.post("/api/live/start", json=LIVE, headers=H).status_code == 200   # 結束之後就能開始下一場
        c.post("/api/stop", headers=H)
        assert wait_until(lambda: snap(c)["after"] is not None)


def test_replay_and_opened_meeting_are_still_replaced(tmp_path):
    """只有即時會議會擋：重播中、開啟舊會議時開始會議，照以前一樣換掉。"""
    src, _ = make_source()
    app, c = make(tmp_path)
    with c:
        rid = c.post("/api/replay", json={"source": src, "speed": 1.0}, headers=H).json()["meeting_id"]   # 慢慢重播
        assert snap(c)["status"]["running"] is True
        rid2 = c.post("/api/replay", json={"source": src, "speed": 1.0}, headers=H).json()["meeting_id"]
        assert rid2 != rid and snap(c)["meeting_id"] == rid2
        mid = c.post("/api/live/start", json=LIVE, headers=H).json()["meeting_id"]
        assert snap(c)["meeting_id"] == mid
        c.post("/api/stop", json={"meeting_id": mid}, headers=H)
        assert wait_until(lambda: snap(c)["after"] is not None)
        assert c.post("/api/open", json={"meeting_id": src}, headers=H).status_code == 200
        assert snap(c)["view"] is True
        mid2 = c.post("/api/live/start", json=LIVE, headers=H).json()["meeting_id"]
        assert snap(c)["meeting_id"] == mid2 and snap(c)["view"] is False
        c.post("/api/stop", headers=H)
        assert wait_until(lambda: snap(c)["after"] is not None)


def test_replay_start_holds_the_start_slot(tmp_path, monkeypatch):
    """重播開始到一半時，另一台按開始會議：等它開始完（409），不會兩邊同時換掉目前的會議。"""
    src, _ = make_source()
    app, c = make(tmp_path)
    building, go = threading.Event(), threading.Event()
    real = server_mod.build

    def slow_build(*a, **kw):
        building.set()
        go.wait(10)
        return real(*a, **kw)
    monkeypatch.setattr(server_mod, "build", slow_build)
    with c:
        got = {}
        t = threading.Thread(target=lambda: got.update(r=c.post("/api/replay", json={"source": src, "speed": 0}, headers=H)))
        t.start()
        try:
            assert building.wait(10)
            r = c.post("/api/live/start", json=LIVE, headers=H)
            assert r.status_code == 409 and "正在開始" in r.json()["detail"]
            assert c.post("/api/replay", json={"source": src, "speed": 0}, headers=H).status_code == 409
        finally:
            go.set()
            t.join(10)
        assert got["r"].status_code == 200 and app.state.app.starting is False
        assert snap(c)["meeting_id"] == got["r"].json()["meeting_id"]


def test_controls_check_the_meeting_id(tmp_path):
    app, c = make(tmp_path)
    with c:
        mid = c.post("/api/live/start", json=LIVE, headers=H).json()["meeting_id"]
        other = mid + 100
        # 不帶 meeting_id：和以前一樣
        assert c.post("/api/live/pause", headers=H).json()["paused"] is True
        assert c.post("/api/live/resume", headers=H).json()["paused"] is False
        assert c.post("/api/live/pause", json={}, headers=H).status_code == 200
        assert c.post("/api/live/resume", json={"meeting_id": None}, headers=H).status_code == 200
        # 帶了別場：409，這場沒被動到
        for path in ("/api/live/pause", "/api/live/resume", "/api/live/skip", "/api/stop"):
            r = c.post(path, json={"meeting_id": other}, headers=H)
            assert r.status_code == 409 and r.json()["detail"] == STALE, path
            r = c.post(f"{path}?mid={other}", headers=H)
            assert r.status_code == 409 and r.json()["detail"] == STALE, path
        r = c.post("/api/mark", json={"note": "x", "meeting_id": other}, headers=H)
        assert r.status_code == 409 and r.json()["detail"] == STALE
        assert c.post(f"/api/mark?mid={other}", json={}, headers=H).status_code == 409
        s = snap(c)
        assert s["status"]["running"] is True and s["status"]["paused"] is False and s["marks"] == []
        assert not app.state.app.stop.is_set()
        # 帶了這場：照常
        assert c.post("/api/live/pause", json={"meeting_id": mid}, headers=H).json()["paused"] is True
        r = c.post("/api/mark", json={"meeting_id": mid}, headers=H)
        assert r.status_code == 409 and "暫停中" in r.json()["detail"]                 # 原本的檢查照舊
        assert c.post(f"/api/live/resume?mid={mid}", headers=H).json()["paused"] is False
        r = c.post("/api/mark", json={"note": "重點", "meeting_id": mid}, headers=H)
        assert r.status_code == 200 and r.json()["n"] == 1
        assert c.post(f"/api/mark?mid={mid}", json={"note": "第二個"}, headers=H).json()["n"] == 2
        assert "skipped" in c.post("/api/live/skip", json={"meeting_id": mid}, headers=H).json()
        assert c.post("/api/stop", json={"meeting_id": mid}, headers=H).json() == {"ok": True}
        assert wait_until(lambda: snap(c)["after"] is not None)
        assert [m["note"] for m in snap(c)["marks"]] == ["重點", "第二個"]
        # 這場已經結束：帶 meeting_id 的說「已經結束或換了一場」，不帶的照舊
        r = c.post("/api/live/pause", json={"meeting_id": mid}, headers=H)
        assert r.status_code == 409 and r.json()["detail"] == STALE
        r = c.post("/api/live/pause", headers=H)
        assert r.status_code == 409 and r.json()["detail"] == "目前沒有進行中的會議"
        assert c.post("/api/mark", json={"meeting_id": mid}, headers=H).json()["detail"] == STALE
        assert c.post("/api/stop", json={"meeting_id": mid}, headers=H).status_code == 200   # 停止已經結束的這場：沒事
        assert c.post("/api/stop", headers=H).status_code == 200


def test_stop_with_meeting_id_works_for_replays(tmp_path):
    """電腦面板的停止也用在重播：帶的是重播那一場的編號。"""
    src, _ = make_source()
    app, c = make(tmp_path)
    with c:
        rid = c.post("/api/replay", json={"source": src, "speed": 1.0}, headers=H).json()["meeting_id"]
        r = c.post("/api/stop", json={"meeting_id": src}, headers=H)
        assert r.status_code == 409 and r.json()["detail"] == STALE
        assert snap(c)["status"]["running"] is True
        assert c.post("/api/stop", json={"meeting_id": rid}, headers=H).status_code == 200
        assert wait_until(lambda: snap(c)["after"] is not None, 10)
        assert snap(c)["meeting_id"] == rid


def in_background(c, path, body):
    """在另一條執行緒送出請求（另一台裝置同時按）。回傳（執行緒, 放回應的 dict）。"""
    got = {}
    t = threading.Thread(target=lambda: got.update(r=c.post(path, json=body, headers=H)))
    t.start()
    return t, got


@pytest.mark.parametrize("path", ["/api/recover", "/api/discard"])
def test_recover_and_discard_hold_the_start_slot(tmp_path, monkeypatch, path):
    """補做辨識、刪除未結束的會議：檢查（掃描未完成的會議）時另一台按開始會議、重播、開啟，一律等它做完（409）。
    以前補做辨識掃描的那段時間開始會議會成功，接著兩邊同時用同一個辨識模型（或各自載入一份）。"""
    src, _ = make_source()
    app, c = make(tmp_path)
    state = app.state.app
    scanning, go = threading.Event(), threading.Event()

    def slow_unfinished():
        scanning.set()
        go.wait(10)
        return []
    monkeypatch.setattr(state, "unfinished", slow_unfinished)
    with c:
        t, got = in_background(c, path, {"meeting_id": src})
        try:
            assert scanning.wait(10)
            for p, body in (("/api/live/start", LIVE), ("/api/replay", {"source": src, "speed": 0}),
                            ("/api/open", {"meeting_id": src}), ("/api/recover", {"meeting_id": src})):
                r = c.post(p, json=body, headers=H)
                assert r.status_code == 409 and "正在開始" in r.json()["detail"], p
            assert state.built is None and state.view is None and state.recognizer is None
        finally:
            go.set()
            t.join(10)
        assert got["r"].status_code == 404 and state.starting is False   # 這裡沒有未完成的會議
        mid = c.post("/api/live/start", json=LIVE, headers=H).json()["meeting_id"]   # 做完之後照常
        c.post("/api/stop", json={"meeting_id": mid}, headers=H)
        assert wait_until(lambda: snap(c)["after"] is not None)


def test_open_holds_the_start_slot(tmp_path, monkeypatch):
    """開啟舊會議換掉目前的會議到一半時，另一台按開始會議：409。以前會開始成功，接著被開啟的這邊關掉。"""
    src, _ = make_source()
    app, c = make(tmp_path)
    state = app.state.app
    real, calls = state.stop_current, []
    closing, go = threading.Event(), threading.Event()

    def slow_stop():
        calls.append(1)
        if len(calls) == 1:   # 開啟的那一次：關掉目前的會議時卡一下
            closing.set()
            go.wait(10)
        real()
    monkeypatch.setattr(state, "stop_current", slow_stop)
    with c:
        t, got = in_background(c, "/api/open", {"meeting_id": src})
        try:
            assert closing.wait(10)
            r = c.post("/api/live/start", json=LIVE, headers=H)
            assert r.status_code == 409 and "正在開始" in r.json()["detail"]
            assert c.post("/api/discard", json={"meeting_id": src}, headers=H).status_code == 409
        finally:
            go.set()
            t.join(10)
        assert got["r"].status_code == 200 and state.starting is False and len(calls) == 1
        s = snap(c)
        assert s["view"] is True and s["meeting_id"] == src


def test_hide_and_ask_check_the_meeting_id(tmp_path):
    """隱藏條目、提問可以帶 meeting_id：條目編號每場各自從 1 開始，畫面上還是別場時不會藏到、問到這場。"""
    app, c = make(tmp_path)
    with c:
        mid = c.post("/api/live/start", json=LIVE, headers=H).json()["meeting_id"]
        hide = {"kind": "hide_item", "payload": {"item_id": 1}}
        r = c.post("/api/action", json={**hide, "meeting_id": mid + 100}, headers=H)
        assert r.status_code == 409 and r.json()["detail"] == STALE
        assert snap(c)["hidden"] == []
        with c.websocket_connect("/ws", headers={"host": "127.0.0.1:8765"}) as ws:
            ws.send_text("t0ken")
            assert ws.receive_json()["type"] == "snapshot"
            assert c.post("/api/action", json={**hide, "meeting_id": mid}, headers=H).status_code == 200
            for _ in range(20):   # 會議還在進行，狀態每 0.5 秒推送一次：收不到也會在 10 秒內結束，不會一直等
                m = ws.receive_json()
                if m["type"] == "action":
                    break
            assert m == {"type": "action", "kind": "hide_item", "payload": {"item_id": 1}, "meeting_id": mid}
        assert snap(c)["hidden"] == [1]
        r = c.post("/api/action", json={"kind": "unhide_item", "payload": {"item_id": 1}}, headers=H)   # 不帶：和以前一樣
        assert r.status_code == 200 and snap(c)["hidden"] == []
        r = c.post("/api/ask", json={"text": "剛剛說什麼？", "meeting_id": mid + 100}, headers=H)
        assert r.status_code == 409 and r.json()["detail"] == STALE
        r = c.post("/api/ask", json={"text": "剛剛說什麼？", "meeting_id": mid}, headers=H)   # 這場：原本的檢查照舊
        assert r.status_code == 409 and r.json()["detail"] == "會議進行中、分析選 Claude 時才能提問"
        c.post("/api/stop", json={"meeting_id": mid}, headers=H)
        assert wait_until(lambda: snap(c)["after"] is not None)
        r = c.post("/api/action", json={**hide, "meeting_id": mid + 100}, headers=H)   # 結束之後看的是別場：一樣 409
        assert r.status_code == 409 and r.json()["detail"] == STALE


# ---- 面板（index.html）：沒有瀏覽器，直接看程式碼裡送出的內容 ----
def panel_script() -> str:
    html = INDEX.read_text(encoding="utf-8")
    return html[html.index("<script>") + len("<script>"):html.rindex("</script>")]


def handler(js: str, button: str) -> str:
    start = js.index(f'$("{button}").onclick = async () => {{')
    return js[start:js.index("\n};", start)]


def test_panel_sends_the_meeting_id_with_every_control():
    """面板的暫停、繼續、停止、★、跳到現在、隱藏、提問都帶畫面上那一場的編號（伺服器才擋得下別台換過的場）。"""
    js = panel_script()
    for path in ("/api/live/skip", "/api/live/pause", "/api/live/resume", "/api/mark", "/api/stop", "/api/action",
                 "/api/ask"):
        calls = [x for x in js.splitlines() if f'"{path}"' in x and "api(" in x]
        assert calls, path
        assert all("meeting_id: meetingId" in x for x in calls), (path, calls)


def test_panel_adds_messages_from_the_snapshot_window_only_once():
    """連上時先加進推送名單再組完整畫面：那段時間推送的可能已經在畫面裡，依編號只加一次；別場的隱藏不套用。"""
    js = panel_script()
    for line in ('if (!shots.some((x) => x.id === msg.screen.id)) shots.push(msg.screen);',
                 'if (!uses.some((x) => x.call_id === msg.use.call_id)) uses.push(msg.use);',
                 'if (!msg.search.id || !searches.some((x) => x.id === msg.search.id)) searches.push(msg.search);',
                 'if (msg.meeting_id != null && msg.meeting_id !== meetingId) return;'):
        assert line in js, line


def test_panel_disables_start_replay_and_open_while_one_is_in_flight():
    """開始會議、開始重播、開啟：送出到收到回應之間三個按鈕都不能按（連按會看到「正在開始」）。"""
    js = panel_script()
    for button, path in (("live", "/api/live/start"), ("start", "/api/replay"), ("open", "/api/open")):
        h = handler(js, button)
        assert f'"{path}"' in h, button
        assert '$("live").disabled = $("open").disabled = $("start").disabled = true;' in h, button
        assert 'finally { $("live").disabled = false; $("open").disabled = $("start").disabled = ' \
               '!$("source").options.length; }' in h, button
