"""手機收音的迴歸測試（電腦這一邊）：

- Tailscale 檢查變成擋下時，已經連著的遠端面板也要斷開（4503），不能繼續收到之後的會議內容
- 查不到 Tailscale（逾時）時，上次讀到的擋下照樣算；程式剛啟動、第一次檢查還沒做完時遠端先回 503
- 找 tailscale 指令時不用目前資料夾裡的（tailscale.cmd 之類）
- 手機上傳到一半斷線：安靜地回 400，不讓伺服器印一大段錯誤
- 擁有者帳號的大小寫：狀態檢查和每個請求的檢查一樣一字不差（見 test_remote_config.py）
- 建索引時暫時打不開的會議：之後再試，暫時回 503（不是 403，手機不會請使用者刪錄音）
- 補傳的回應帶 why：電腦的程式重新啟動過（見 test_room_late.py）；手機補上的缺號（空的狀態、中斷）伺服器照樣收

不開真的連接埠（TestClient、直接呼叫 ASGI）、不執行真的 tailscale、不開真的收音裝置、不連網。
"""
import asyncio
import json
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from helpers.fake_phone import FakePhone, new_stream_id, tone
from meeting_tool import remote as remote_mod
from meeting_tool import room as rm
from meeting_tool import store as st
from meeting_tool.capture import SR
from meeting_tool.server import HEALTH_PENDING, ROOM_INDEX_RETRY, create_app
from test_live import data_dir  # noqa: F401  （每個測試自己的資料夾）
from test_remote_config import FakeTailscale, serve_json
from test_remote_gate import (HOST, ORIGIN, OWNER, PC, PCH, RH, SAFE, WS_PC, WS_REMOTE, cfg, make, no_real_tailscale,  # noqa: F401
                              rtoken, ws_rejected)
from test_room_core import pcm_of, wait_until
from test_room_late import stopped_offline, table
from test_room_server import SPEECH, M

SECRET = "會議裡的一句話（不能推給已經被擋下的遠端面板）"


def tcp_forward_ts():
    serve = json.loads(serve_json())
    serve["TCP"]["8443"] = {"TCPForward": "127.0.0.1:8766", "TerminateTLS": HOST}
    return FakeTailscale(serve=json.dumps(serve))


def read_until_closed(ws, sec=5.0):
    """一直讀到連線被關掉（回傳關閉碼和讀到的訊息）；sec 秒內沒被關掉就回傳 None。遠端面板每 0.1 秒一則 ping，不會卡住。"""
    got, end = [], time.time() + sec
    try:
        while time.time() < end:
            got.append(ws.receive_json())
    except WebSocketDisconnect as e:
        return e.code, got
    return None, got


# ---- 擋下時，已經連著的遠端面板也斷開 ----
def test_open_remote_panel_is_closed_with_4503_when_the_check_blocks():
    app = create_app(8765, "t0ken", remote=cfg(), ts_run=FakeTailscale(), **SAFE)
    state = app.state.app
    state.ping_sec = 0.1
    with TestClient(app, base_url="http://127.0.0.1:8766") as c:
        assert state.check_remote()[0] is True
        with c.websocket_connect(WS_REMOTE, headers=dict(RH)) as rws, \
                c.websocket_connect(WS_PC, headers={"host": "127.0.0.1:8765"}) as pws:
            rws.send_text(state.remote_token)
            assert rws.receive_json()["type"] == "snapshot"
            pws.send_text("t0ken")
            assert pws.receive_json()["type"] == "snapshot"
            assert wait_until(lambda: len(state.clients) == 2)
            # serve 改成用 TCP 直接轉進來（身分標頭可以假造）：下一次檢查擋下
            state.ts_run = tcp_forward_ts()
            ok, reasons, _ = state.check_remote()
            assert ok is False
            state.publish({"type": "notice", "message": SECRET})
            code, got = read_until_closed(rws)
            assert code == 4503, "已經連著的遠端面板要斷開（手機每 30 秒再試，擋到恢復為止）"
            assert all(m.get("message") != SECRET for m in got)
            # 電腦面板照常收到
            for _ in range(20):
                m = pws.receive_json()
                if m.get("message") == SECRET:
                    break
            else:
                pytest.fail("電腦面板沒收到")
            assert [cl.remote for cl in state.clients] == [False]
        # 重連一樣被擋（RemoteGate）
        assert ws_rejected(c, WS_REMOTE, RH) == 4503


def test_panel_that_passed_the_gate_just_before_the_block_is_closed_too():
    """握手時檢查還沒擋下，送通行碼之前才擋下：加進推送名單時再看一次，不會漏掉這一個。"""
    app = create_app(8765, "t0ken", remote=cfg(), ts_run=FakeTailscale(), **SAFE)
    state = app.state.app
    state.ping_sec = 0.1
    with TestClient(app, base_url="http://127.0.0.1:8766") as c:
        with c.websocket_connect(WS_REMOTE, headers=dict(RH)) as ws:
            state.remote_health = (False, ["測試：剛剛擋下"], time.time())
            ws.send_text(state.remote_token)
            code, got = read_until_closed(ws)
            assert code == 4503 and got == []
        assert not state.clients


# ---- 查不到時照上次讀到的擋下；剛啟動時先擋 ----
def test_block_is_kept_while_tailscale_cannot_be_read():
    app, c = make()
    state = app.state.app
    state.ts_run = tcp_forward_ts()
    assert state.check_remote()[0] is False
    forged = {**RH, "x-remote": "1"}   # 經過 TCP 轉發時這些標頭都是連線的人自己寫的
    # 兩個指令都逾時：照樣擋下（以前會變成「無法確認、照常服務」，假造的標頭就進得來）
    state.ts_run = FakeTailscale(status=TimeoutError(), serve=TimeoutError())
    ok, reasons, _ = state.check_remote()
    assert ok is False and any("TCP 直接轉" in x for x in reasons) and any("還沒確認排除" in x for x in reasons)
    assert c.get("/api/remote/token", headers=forged).status_code == 503
    # 只有 serve 讀不到：一樣
    state.ts_run = FakeTailscale(serve=TimeoutError())
    assert state.check_remote()[0] is False
    assert c.get("/api/remote/token", headers=forged).status_code == 503
    # serve 讀到了、沒有 TCP 轉發：解除（status 讀不到只是警告）
    state.ts_run = FakeTailscale(status=TimeoutError())
    ok, reasons, _ = state.check_remote()
    assert ok is None and not any("TCP" in x for x in reasons)
    assert c.get("/api/remote/token", headers=forged).status_code == 200
    # 從來沒擋過：查不到照常服務（和以前一樣）
    app2, c2 = make(ts_run=FakeTailscale(status=TimeoutError(), serve=TimeoutError()))
    assert app2.state.app.check_remote()[0] is None
    assert c2.get("/", headers=RH).status_code == 200


def test_check_keep_is_per_command_and_the_cli_check_is_unchanged():
    keep = {}
    assert remote_mod.check(cfg(), FakeTailscale(status=FakeTailscale().out["status"].replace(OWNER, "x@example.com")),
                            keep=keep)[0] is False
    assert keep["status"] and keep["serve"] == []
    ok, reasons = remote_mod.check(cfg(), FakeTailscale(status=TimeoutError()), keep=keep)
    assert ok is False and "x@example.com" in reasons[0]
    # 一次性的檢查（python -m meeting_tool.remote status）沒有上次：查不到就是無法確認
    assert remote_mod.check(cfg(), FakeTailscale(status=TimeoutError()))[0] is None


def test_remote_is_503_until_the_first_check_finishes():
    gate = threading.Event()

    class Slow(FakeTailscale):
        def __call__(self, cmd, timeout):
            gate.wait(10)
            return super().__call__(cmd, timeout)
    app, c = make(ts_run=Slow())
    state = app.state.app
    t = state.start_remote_health(interval=100)
    try:
        r = c.get("/", headers=RH)
        assert r.status_code == 503 and HEALTH_PENDING in r.text
        r = c.get("/api/remote/token", headers={**RH, "x-remote": "1"})
        assert r.status_code == 503 and r.json()["reasons"] == [HEALTH_PENDING]
        assert ws_rejected(c, WS_REMOTE, RH) == 4503
        r = c.get("/", headers={**RH, "tailscale-user-login": "someone@example.com"})
        assert r.status_code == 403 and HEALTH_PENDING not in r.text   # 身分不對的照樣 403，看不到原因
        assert c.get(PC + "/api/snapshot", headers=PCH).status_code == 200   # 電腦面板照常
        gate.set()
        assert wait_until(lambda: state.remote_health[2] is not None)
        assert c.get("/", headers=RH).status_code == 200
    finally:
        gate.set()
        state.health_stop.set()
        t.join(5)


# ---- tailscale 指令：不用目前資料夾裡的 ----
def test_tailscale_lookup_ignores_the_current_folder(tmp_path, monkeypatch):
    """只找、不執行。目前資料夾放一個 tailscale.cmd：不能被當成 tailscale。"""
    here, bin_, pf = tmp_path / "here", tmp_path / "bin", tmp_path / "pf"
    for d in (here, bin_, pf):
        d.mkdir()
    (here / "tailscale.cmd").write_text("@echo {}\n", encoding="ascii")
    (here / "tailscale").write_text("#!/bin/sh\necho {}\n", encoding="ascii")
    os.chmod(here / "tailscale", 0o755)
    monkeypatch.chdir(here)
    monkeypatch.setenv("ProgramFiles", str(pf))
    monkeypatch.setenv("PATH", str(bin_))
    assert remote_mod.tailscale_exe() is None
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(here), str(bin_)]))   # PATH 裡有目前的資料夾也一樣
    assert remote_mod.tailscale_exe() is None
    if os.name == "nt":   # Windows：預設的安裝位置優先
        exe = pf / "Tailscale" / "tailscale.exe"
        exe.parent.mkdir()
        exe.write_bytes(b"")
        assert remote_mod.tailscale_exe() == str(exe)


# ---- 上傳到一半斷線 ----
def test_upload_cut_off_mid_body_is_a_quiet_400():
    """手機的上傳送到一半斷線（行動網路、手機 15 秒逾時放棄）：直接呼叫 ASGI，送一半就斷線。
    以前 starlette 的 ClientDisconnect 一路丟出去，uvicorn 每次印「Exception in ASGI application」和一大段錯誤。"""
    with M() as m:
        phone = FakePhone()
        assert m.start(phone).status_code == 200
        head = [(k.encode(), v.encode()) for k, v in {**m.h, "x-stream": phone.stream_id,
                                                      "content-type": "application/octet-stream"}.items()]
        msgs = [{"type": "http.request", "body": b"MT" + bytes(1022), "more_body": True}, {"type": "http.disconnect"}]
        sent = []

        async def receive():
            return msgs.pop(0) if msgs else {"type": "http.disconnect"}

        async def send(msg):
            sent.append(msg)

        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": "/api/room/upload", "raw_path": b"/api/room/upload", "query_string": b"", "root_path": "",
                 "headers": head, "server": ("127.0.0.1", 8766), "client": ("127.0.0.1", 50000)}
        asyncio.run(m.app(scope, receive, send))   # 沒修好時這裡丟 ClientDisconnect
        assert sent[0]["type"] == "http.response.start" and sent[0]["status"] == 400
        rs = m.state.rooms.find(phone.stream_id)
        assert rs.next_seq == 0, "斷掉的那一半什麼都沒寫"
        phone.audio(tone(1.0))
        m.clock.t = 2.0
        m.flush(phone)   # 手機重送：照常收
        assert rs.next_seq == phone.seq


# ---- 建索引時暫時打不開的會議 ----
def test_meeting_that_could_not_be_opened_while_indexing_is_retried(monkeypatch):
    phone = FakePhone()
    with M() as m:
        mid, _ = stopped_offline(m, phone)
    phone.audio(pcm_of([(3.0, True)], seed=4), s=12 * SR)   # 手機離線時又錄了 3 秒
    real = st.Store
    fails = {"n": 1}

    def flaky(path, *a, **kw):
        if kw.get("readonly") and fails["n"] and os.path.normpath(str(path)).endswith(os.path.join(f"{mid:04d}", "meeting.db")):
            fails["n"] -= 1
            import sqlite3
            raise sqlite3.OperationalError("unable to open database file")   # 備份或防毒軟體剛好鎖著
        return real(path, *a, **kw)
    with M() as m2:   # 程式重啟過
        m2.state.late_now = lambda meta: (lambda: 100.0)
        h = {**m2.h, "x-stream": phone.stream_id}
        monkeypatch.setattr(st, "Store", flaky)
        r = m2.c.post("/api/room/upload", content=b"", headers=h)
        assert r.status_code == 503 and r.json()["detail"] == ROOM_INDEX_RETRY, r.text   # 暫時的：手機稍後再送
        monkeypatch.setattr(st, "Store", real)
        r = m2.c.get("/api/room/state", headers=h)
        assert r.status_code == 200 and r.json()["meeting_id"] == mid, r.text
        m2.flush(phone)
        assert phone.acked == phone.seq - 1, "之後照常補傳進那一場"
        # 開始新的會議不受影響（新的串流不會是那幾場的）
        assert m2.state.room_meeting(rm.stream_key(new_stream_id()), retry_error=False) is None


def test_broken_meeting_file_is_not_retried_forever():
    """壞掉的會議檔（不是暫時打不開）：照舊當成不是手機收音的，不認得的串流照樣 403。"""
    with M() as m:
        bad = st.meetings_dir() / "0099"
        bad.mkdir(parents=True)
        (bad / "meeting.db").write_bytes(b"not a database" * 100)
        r = m.c.post("/api/room/upload", content=b"", headers={**m.h, "x-stream": new_stream_id()})
        assert r.status_code == 403, r.text
        assert m.state.room_index_retry == set()


# ---- 手機補上的缺號：伺服器照樣收，逐字稿那一行寫原因 ----
def test_phone_filler_records_for_lost_seqs_become_a_gap_line():
    """手機少了幾筆（只在記憶體、重新整理時不見）：那幾個序號補成空的手機狀態，最後一筆是中斷（網頁重新整理或關閉），
    epoch 和位置照下一筆。電腦收下、時間軸接在下一筆，缺口那一行寫原因。"""
    with M() as m:
        phone = FakePhone()
        mid, acked = stopped_offline(m, phone, pcm=pcm_of(SPEECH))   # 會議 12 秒，之後手機離線、電腦按了仍要結束
        segs_before = len(table(mid, "segments"))
        nxt = 15 * SR
        for _ in range(4):
            phone._add(rm.STATUS, nxt, b"{}")
        phone._add(rm.INTERRUPT, nxt, reason=3)
        phone.audio(tone(2.0, start=nxt), s=nxt)
        phone.end()
        m.clock.t = 40.0
        m.flush(phone)
        assert phone.acked == phone.seq - 1
        new = [(s["kind"], s["t_start"], s["t_end"], s["cut_reason"], s["text"]) for s in table(mid, "segments")[segs_before:]]
        assert len(new) == 1 and new[0][:4] == ("pause", 12.0, 15.0, "gap") and "網頁重新整理或關閉" in new[0][4], new
