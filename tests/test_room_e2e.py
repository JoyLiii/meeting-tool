"""手機收音從頭到尾：真的 recorder.js（node）經過真的 HTTP，連到真的伺服器（uvicorn、臨時連接埠），
中間是假的 tailscale serve（加上 serve 會加的標頭）。見 tests/helpers/e2e.py。

每個情境都比對存下來的聲音和手機麥克風給的（逐樣本：沒有少、沒有重複、沒有亂序，補零只在協定說的地方），
以及暫停、繼續、★、中斷那一行的會議時間。不碰真的辨識模型、收音裝置、Claude、tailscale、kernel32；沒有 node 就跳過。
"""
import json
import os
import threading

import pytest

from helpers.e2e import (Phone, Server, VMeetingClock, VTime, check_audio, default_opts, meta, phone_records, room_chunks,
                         table, wait_until)
from meeting_tool import room as rm
from meeting_tool.capture import SR
from test_live import data_dir  # noqa: F401  （每個測試自己的資料夾）


class E2E:
    def __init__(self, **opts):
        self.vt = VTime()
        self.clocks: list[VMeetingClock] = []
        self.servers: list[Server] = []
        self.server = self.new_server(**opts)
        self.phone = Phone(self.server.remote_base)

    def clock_factory(self):
        c = VMeetingClock(self.vt)
        self.clocks.append(c)
        return c

    def new_server(self, **kw) -> Server:
        s = Server(self.vt, default_opts(self.vt, clock_factory=self.clock_factory, **kw))
        self.servers.append(s)
        return s

    def close(self):
        try:
            self.phone.close()
        finally:
            for s in self.servers:
                if s.thread.is_alive():
                    s.stop()


@pytest.fixture
def e2e(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETING_TOOL_REMOTE", str(tmp_path / "cfg" / "remote.json"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    made = []

    def make(**opts):
        x = E2E(**opts)
        made.append(x)
        return x

    yield make
    for x in made:
        x.close()


def ended(server: Server, sec: float = 30.0) -> bool:
    th = server.state.thread
    return th is not None and wait_until(lambda: not th.is_alive(), sec)


def actions(mid):
    return [(a["kind"], a["payload"], a["t"]) for a in table(mid, "actions") if a["kind"] in ("pause", "resume", "mark")]


def marker_lines(mid):
    return [(s["t_start"], s["t_end"], s["cut_reason"], s["text"]) for s in table(mid, "segments") if s["kind"] == "pause"]


def phone_done(p: Phone):
    """手機：已結束、沒有還沒送的、IndexedDB 清空、分頁鎖和螢幕常亮都放掉。"""
    sn = p.snap
    assert sn["state"]["state"] == "ended", sn["state"]
    assert sn["state"]["unsent_sec"] == 0 and sn["pending"] == [] and sn["uploader"] == []
    assert sn["idb_records"] == 0 and sn["idb_streams"] == 0
    assert not sn["lock_held"] and not sn["wake_held"]
    assert sn["rec_mismatch"] == 0, "手機紀錄裡的聲音和麥克風給的不同"


# ---- a. 開始 → 錄音 → ★ → 暫停 → 繼續 → 結束 ----
def test_a_start_mark_pause_resume_end(e2e):
    x = e2e()
    s, p = x.server, x.phone
    r = p("start")
    mid = r["result"]["meeting_id"]
    assert p.state["state"] == "recording" and p.state["meeting_id"] == mid
    p("play", ms=3000)
    assert p("call", method="mark", args=["這裡 很重要"])["value"] is True
    p("play", ms=2000)
    assert p("call", method="pause")["value"] is True
    p("play", ms=2500)
    assert p("call", method="tapResume")["value"] is True
    p("play", ms=3000)
    assert p("call", method="end")["value"] is True
    p.until("ended", max_ms=30000)
    assert ended(s), "手機送了「結束」，會議要自己結束"
    lg = p.log()
    info = check_audio(mid, lg, p.snap["mic_n"])
    assert info["zeros"] == 0 and p.snap["mic_n"] >= 8 * SR
    pause, = phone_records(lg, rm.PAUSE)
    resume, = phone_records(lg, rm.RESUME)
    mark, = phone_records(lg, rm.MARK)
    end, = phone_records(lg, rm.ENDED)
    tp, tr = round(pause["s"] / SR, 3), round(resume["s"] / SR, 3)
    assert 4.9 <= tp <= 5.2 and tr - tp >= 2.4
    assert actions(mid) == [("mark", {"note": "這裡 很重要"}, round(mark["s"] / SR, 1)), ("pause", {}, tp),
                            ("resume", {"paused_sec": round(tr - tp, 1)}, tr)]
    assert 2.9 <= mark["s"] / SR <= 3.2
    assert [(a, b, c) for a, b, c, _ in marker_lines(mid)] == [(tp, tr, "paused")]
    mt = meta(mid)
    assert json.loads(mt["room_acked"])["seq"] == end["seq"] and "room_pending" not in mt and "ended_at" in mt
    asr = s.state.built.runner.asr
    c = asr.tracks["room"].clock
    assert c.padded_sec == 0 and c.resets == 0 and asr.gaps == 0 and asr.dropped == 0
    assert any(x["kind"] == "final" for x in table(mid, "segments"))
    phone_done(p)
    assert p.state["link"] in ("idle", "ok") and p.state["error"] == ""


def link_path(hist):
    """連線狀態的變化（去掉連續重複的）。"""
    out = []
    for x in hist:
        if not out or out[-1] != x:
            out.append(x)
    return out


def in_order(seq, want):
    it = iter(seq)
    return all(any(x == w for x in it) for w in want)


def room_of(s: Server):
    """電腦上目前（或最後）那場手機收音的串流（RoomStream）。"""
    return s.state.built.runner.asr.devices.room


def crashed(mid):
    """把結束了的會議改成當掉時的樣子：沒有結束時間、沒有 room_pending（和 tests/test_room_late.py 一樣）。"""
    from meeting_tool import store as st
    s = st.Store(st.meeting_db(mid))
    try:
        for k in ("ended_at", "asr_complete", "room_pending"):
            rm.drop_meta(s, k)
    finally:
        s.close()


# ---- b. 網路斷了約 20 秒（先是送不出去，再來是電腦收到了、回應掉了），恢復後全部補上 ----
def test_b_network_outage_then_recovery(e2e):
    x = e2e()
    s, p = x.server, x.phone
    mid = p("start")["result"]["meeting_id"]
    p("play", ms=4000)
    assert p.state["link"] == "ok"
    p("net", mode="down")
    p("play", ms=10000)
    assert p.state["link"] == "down" and p.state["unsent_sec"] >= 9
    p("net", mode="drop")   # 電腦收到了、回應在路上掉了：之後重送的會被電腦當成重複
    p("play", ms=10000)
    assert p.state["link"] == "down" and p.state["unsent_sec"] >= 19
    assert room_of(s).status()["link"] == "ok"   # 電腦這邊一直有收到請求
    p("net", mode="up")
    p("play", ms=9000)   # 失敗之後等 1、2、4、8 秒再試：最晚 8 秒後連上
    assert p.state["link"] == "ok" and p.state["error"] == ""
    p("play", ms=2000)
    assert p.state["unsent_sec"] <= 1.0, p.state
    rs = room_of(s)
    assert rs.status()["dup_records"] > 0, "回應掉了的那段，重送的要被當成重複"
    assert p("call", method="end")["value"] is True
    p.until("ended", max_ms=30000)
    assert ended(s)
    lg = p.log()
    info = check_audio(mid, lg, p.snap["mic_n"])
    assert info["zeros"] == 0 and table(mid, "segments")
    assert marker_lines(mid) == []   # 斷線不是收音中斷：逐字稿沒有缺口
    assert in_order(link_path(p.snap["link_hist"]), ["ok", "slow", "down", "ok"]), p.snap["link_hist"]
    c = s.state.built.runner.asr.tracks["room"].clock
    assert c.padded_sec == 0 and c.resets == 0
    phone_done(p)


# ---- c. 會議中重新整理頁面：接回同一場、按「繼續收音」、逐字稿留一行中斷（原因 3），接著錄 ----
def test_c_page_reload_mid_meeting(e2e):
    x = e2e()
    s, p = x.server, x.phone
    mid = p("start")["result"]["meeting_id"]
    p("play", ms=4050)
    p("reload")
    st_ = p.state
    assert st_["state"] == "needs_tap" and st_["meeting_id"] == mid and st_["message"] == "上次的收音中斷了（頁面重新載入），請按「繼續收音」"
    p("play", ms=2000)
    assert p("call", method="tapResume")["value"] is True
    p("play", ms=3000)
    assert p("call", method="end")["value"] is True
    p.until("ended", max_ms=30000)
    assert ended(s) and s.state.built.meeting_id == mid
    lg = p.log()
    check_audio(mid, lg, p.snap["mic_n"])
    intr, = phone_records(lg, rm.INTERRUPT)
    assert intr["reason"] == 3
    last = [r for r in phone_records(lg, rm.AUDIO) if r["gen"] == 1][-1]
    t0, t1 = round((last["s"] + last["n"]) / SR, 3), round(intr["s"] / SR, 3)
    assert t1 - t0 >= 2.0
    (a, b, cut, text), = marker_lines(mid)
    assert (a, b, cut) == (t0, t1, "gap") and "網頁重新整理或關閉" in text and text.startswith("〔手機收音中斷")
    assert s.state.built.runner.asr.gaps == 1
    phone_done(p)


# ---- d. 電腦面板按暫停、繼續、停止：指令經過上傳的回應（和 /ws）到手機，手機照做、回報收到 ----
def test_d_pc_buttons_reach_the_phone(e2e):
    x = e2e()
    s, p = x.server, x.phone
    mid = p("start")["result"]["meeting_id"]
    p("ws", on=True)
    p("play", ms=3000)
    rs = room_of(s)
    r = s.post("/api/live/pause", meeting_id=mid)
    assert r.status_code == 200 and r.json()["forwarded"] is True and r.json()["cmd"]["kind"] == "pause", r.text
    assert rs.status()["pending_cmd"]["text"] == "等手機暫停"
    p("play", ms=1500)
    assert p.state["state"] == "paused"
    p("play", ms=2000)
    assert wait_until(lambda: rs.status()["pending_cmd"] is None, 10), rs.status()
    assert rs.state() == "paused"
    # 電腦按繼續：iOS 不讓沒有使用者操作就開麥克風 → 手機顯示「繼續收音」，電腦顯示等手機按
    p("mic", deny_auto=True)
    r = s.post("/api/live/resume", meeting_id=mid)
    assert r.status_code == 200 and r.json()["cmd"]["kind"] == "resume", r.text
    p("play", ms=7000)
    assert p.state["state"] == "needs_tap", p.state
    assert rs.status()["pending_cmd"]["text"] == "等手機按繼續收音"
    p("mic", deny_auto=False)
    assert p("call", method="tapResume")["value"] is True
    p("play", ms=3000)
    assert wait_until(lambda: rs.status()["pending_cmd"] is None, 10), rs.status()
    assert p.state["state"] == "recording" and rs.state() == "live"
    # 再一次：這次 iOS 讓它自己開（不用按）
    assert s.post("/api/live/pause", meeting_id=mid).status_code == 200
    p("play", ms=2000)
    assert p.state["state"] == "paused"
    assert s.post("/api/live/resume", meeting_id=mid).status_code == 200
    p("play", ms=3000)
    assert p.state["state"] == "recording"
    # 電腦按停止：手機送完、送「結束」，會議才結束
    r = s.post("/api/stop", meeting_id=mid)
    assert r.status_code == 200 and r.json() == {"ok": True, "forwarded": True}, r.text
    p.until("ended", max_ms=30000)
    assert ended(s)
    lg = p.log()
    info = check_audio(mid, lg, p.snap["mic_n"])
    assert info["zeros"] == 0
    pauses, resumes = phone_records(lg, rm.PAUSE), phone_records(lg, rm.RESUME)
    assert len(pauses) == 2 and len(resumes) == 2
    assert actions(mid) == [("pause", {}, round(pauses[0]["s"] / SR, 3)),
                            ("resume", {"paused_sec": round((resumes[0]["s"] - pauses[0]["s"]) / SR, 1)}, round(resumes[0]["s"] / SR, 3)),
                            ("pause", {}, round(pauses[1]["s"] / SR, 3)),
                            ("resume", {"paused_sec": round((resumes[1]["s"] - pauses[1]["s"]) / SR, 1)}, round(resumes[1]["s"] / SR, 3))]
    acks = [a for r in phone_records(lg, rm.STATUS) for a in json.loads(r["text"])["cmd_ack"]]
    assert sorted(acks) == sorted(set(acks)) and len(acks) == 5, acks   # 每個指令回報一次
    assert set(rs.cmd_results.values()) == {"done"} and len(rs.cmd_results) == 5
    assert "room_cmd" in p.snap["ws_msgs"], "推送（/ws）也收到指令"
    assert "room_pending" not in meta(mid)
    phone_done(p)


# ---- e. 手機離線時電腦按「仍要結束」：手機回來後，離線時錄的補傳進同一場 ----
def test_e_force_stop_while_the_phone_is_offline(e2e):
    x = e2e()
    s, p = x.server, x.phone
    mid = p("start")["result"]["meeting_id"]
    p("play", ms=4000)
    p("net", mode="down")
    p("play", ms=12000)
    x.vt.at_least(p.snap["t"] / 1000)   # 電腦這邊的時間也走了 12 秒
    r = s.post("/api/stop", meeting_id=mid)
    assert r.status_code == 409 and r.json()["need_force"] is True, r.text
    r = s.post("/api/stop", meeting_id=mid, force=True)
    assert r.status_code == 200, r.text
    assert ended(s)
    assert "room_pending" in meta(mid)
    live_chunks = len(room_chunks(mid))
    p("play", ms=3000)   # 手機不知道，照錄
    p("net", mode="up")
    p.until("ended", max_ms=60000)
    assert p.state["message"] == "電腦已經結束這場會議，剩下的錄音補傳完就好"
    lg = p.log()
    info = check_audio(mid, lg, p.snap["mic_n"])
    assert info["zeros"] == 0
    late = room_chunks(mid)[live_chunks:]
    assert late and all(c["transcribed"] == 0 for c, _ in late)
    mt = meta(mid)
    assert "room_pending" not in mt and json.loads(mt["room_late"])["ended"]
    assert json.loads(mt["room_acked"])["seq"] == phone_records(lg, rm.ENDED)[0]["seq"]
    states = [q["state"] for q in lg["requests"] if q["url"] == "/api/room/upload" and "state" in q]
    assert "late" in states
    phone_done(p)


# ---- f. 會議中電腦的程式重啟（收到了、還沒確認就當掉）：手機留著資料，補傳時 need_from 往回、重送，一個樣本都不多不少 ----
class Freeze:
    """RoomSet.written 停住：聲音已經寫進硬碟，確認（meta room_acked、回給手機的 durable_seq）還沒記下就當掉。"""

    def __init__(self):
        self.on = False

    def factory(self, rs):
        f = self

        class Frozen(rm.RoomSet):
            def written(self, seq, info):
                if not f.on:
                    super().written(seq, info)
        return Frozen(rs)


def test_f_server_restart_mid_meeting(e2e):
    fr = Freeze()
    x = e2e(room_factory=fr.factory)
    s, p = x.server, x.phone
    mid = p("start")["result"]["meeting_id"]
    p("play", ms=4000)
    fr.on = True
    p("play", ms=3000)
    rs = room_of(s)
    acked, received = rs.durable_seq, rs.next_seq
    assert received - acked > 3
    s.stop()          # 程式關掉（會議收尾，但確認一直沒有記下）
    crashed(mid)      # 改成當掉時的樣子
    p("net", mode="down")
    p("play", ms=2000)   # 電腦重新開機中：手機照錄
    s2 = x.new_server()
    s2.state.late_now = lambda m: x.clocks[0]   # 重啟過：那場的會議時鐘（本來照 started_at 估）
    p("base", base=s2.remote_base)
    p("net", mode="up")
    # 電腦按的不是停止：手機不自己結束，照錄、照送進那一場（補傳），畫面說電腦的程式重新啟動過
    p.until(None, acked=True, max_ms=20000)   # 離線時錄的都補傳進那一場了
    p("play", ms=5000)   # 課還在上
    assert p.state["state"] == "recording" and p.state["pc_restarted"] is True, p.state
    assert p("call", method="end")["value"] is True   # 拿手機的人自己按結束
    p.until("ended", max_ms=60000)
    assert p.state["message"] == "已結束，錄音都送到電腦了" and p.state["pc_restarted"] is False
    lg = p.log()
    info = check_audio(mid, lg, p.snap["mic_n"])   # 重啟之後錄的 5 秒也一個樣本都沒少
    assert info["zeros"] == 0
    ups = [q for q in lg["requests"] if q["url"] == "/api/room/upload" and q.get("status") == 200]
    assert any(q.get("need_from") == acked + 1 for q in ups), "補傳要從電腦確認過的下一筆重送（need_from 往回）"
    assert any(q.get("state") == "late" and q.get("why") == "restarted" for q in ups), "電腦說的是程式重新啟動過"
    assert 401 in s2.serve.statuses("/api/room/upload") and True in p.snap["tokens"], "重啟後通行碼換了：重拿一次"
    mt = meta(mid)
    assert json.loads(mt["room_late"])["truncated"], "沒確認過的尾巴要截掉重寫"
    assert json.loads(mt["room_acked"])["seq"] == phone_records(lg, rm.ENDED)[0]["seq"]
    phone_done(p)


# ---- g. 會議中 IndexedDB 失效，離線時重新整理：只在記憶體的那段照實不見（手機警告過），之後錄的先不送，
#          電腦回 next_seq 再改號，一個都沒少；逐字稿那一行寫網頁重新整理 ----
def test_g_idb_failure_then_reload_offline(e2e):
    x = e2e()
    s, p = x.server, x.phone
    mid = p("start")["result"]["meeting_id"]
    p("play", ms=3000)
    p("idb", broken=True)
    p("play", ms=2000)   # 還連得上：照樣送到、確認
    assert p.state["idb_ok"] is False and p.state["idb_warning"].startswith("手機暫存失效")
    p("net", mode="down")
    p("play", ms=2000)   # 離線：這 2 秒只在記憶體
    st_ = p.state
    n_before = p.snap["mic_n"]
    # 照實警告：重新整理或關掉就會不見（算上送出了、電腦還沒確認的，寧可多講）
    warned = int(st_["idb_warning"].split("還沒送出的 ")[1].split(" 秒")[0])
    assert 2 <= warned <= 3, st_["idb_warning"]
    p("reload", idb_ok=True)
    assert p.state["state"] == "needs_tap"
    p("play", ms=1000)
    assert p("call", method="tapResume")["value"] is True
    p("play", ms=4000)
    assert p.state["unsent_sec"] >= 3.5
    assert any(u["holdFrom"] is not None for u in p.snap["uploader"]), "序號還沒對過：先不送"
    p("net", mode="up")
    p("play", ms=3000)
    assert p("call", method="end")["value"] is True
    p.until("ended", max_ms=60000)
    assert ended(s)
    lg = p.log()
    # 不見的只有離線時只在記憶體的那 2 秒（結尾那段）；之後錄的一個都不能少
    info = check_audio(mid, lg, p.snap["mic_n"], lost=(n_before - int(2.1 * SR), n_before))
    assert 1.9 * SR <= info["missing"] <= min(2.1, warned) * SR, info
    intr, = [r for r in phone_records(lg, rm.INTERRUPT) if r["gen"] == 2]
    assert intr["reason"] == 3
    kept = [c for c, _ in room_chunks(mid)]
    (a, b, cut, text), = marker_lines(mid)
    assert cut == "gap" and b == round(intr["s"] / SR, 3) and b - a >= 2.9 and "網頁重新整理或關閉" in text
    assert a == kept[0]["t_end"], "那一行從送到的最後一段接著寫"
    phone_done(p)


# ---- h. 電腦重啟過（通行碼換了）：接回、上傳都重拿通行碼；暫停中被關掉的那場，手機補一筆「結束」，電腦不用再等它 ----
def test_h_token_refetch_after_restart(e2e):
    x = e2e()
    s, p = x.server, x.phone
    mid = p("start")["result"]["meeting_id"]
    p("play", ms=3000)
    assert p("call", method="pause")["value"] is True
    p("play", ms=2000)
    p.until(None, acked=True, max_ms=5000)
    s.stop()   # 程式關掉、重新開（正常關：會議照常收尾，手機還沒送「結束」：記下等手機補傳）
    assert "room_pending" in meta(mid)
    s2 = x.new_server()
    s2.state.late_now = lambda m: x.clocks[0]
    p("base", base=s2.remote_base)
    p("reload", keep_token=True)   # 新的頁面先用舊的通行碼
    assert s2.serve.statuses("/api/room/state")[:2] == [401, 200], s2.serve.log
    assert p.snap["tokens"].count(True) == 1, "401 只重拿一次"
    assert p.state["state"] == "idle" and p.state["error"] == ""   # 那場電腦已經結束了：不接回、不開麥克風
    p.until(None, drained=True, max_ms=10000)
    assert 200 in s2.serve.statuses("/api/room/upload")
    lg = p.log()
    check_audio(mid, lg, p.snap["mic_n"])
    end, = phone_records(lg, rm.ENDED)
    assert end["gen"] == 2 and end["seq"] == max(r["seq"] for r in lg["records"] if r["gen"] == 1) + 1
    mt = meta(mid)
    assert "room_pending" not in mt, "手機沒有要補傳的了：電腦不必再等它"
    assert json.loads(mt["room_acked"])["seq"] == end["seq"]
    assert s2.state.unfinished() == []
    sn = p.snap
    assert sn["idb_records"] == 0 and sn["idb_streams"] == 0 and not sn["lock_held"] and sn["rec_mismatch"] == 0


# ---- 開始會議的回應掉了、電腦還在載入辨識模型：重送拿到 409（starting），手機等一下再送，最後接上同一場 ----
def test_start_retry_while_the_model_loads(e2e):
    from test_live import FakeRecognizer
    gate = threading.Event()

    def slow(lang):   # 第一次載入辨識模型要一陣子
        assert gate.wait(30)
        return FakeRecognizer()

    x = e2e(recognizer_factory=slow)
    s, p = x.server, x.phone
    p("net", mode="drop_start_slow")   # 第一個開始會議的請求送到了、回應掉了（電腦還在載入辨識模型）
    p("start", wait=False)
    assert wait_until(lambda: s.state.starting, 5)
    p("play", ms=8000)
    starts = [q for q in p.log()["requests"] if q["url"] == "/api/live/start"]
    assert len(starts) >= 2 and all(q["status"] == 409 and q.get("starting") is True for q in starts), starts
    assert p.state["state"] == "starting" and p.state["error"] == "", p.state
    gate.set()
    p.until("recording", max_ms=30000)
    lg = p.log()
    ok = [q for q in lg["requests"] if q["url"] == "/api/live/start" and q["status"] == 200]
    assert len(ok) == 1 and ok[0]["s_now"] > 0, "重送拿到的是同一場、現在的位置"
    mid = s.state.built.meeting_id
    assert p.state["meeting_id"] == mid and len(s.state.unfinished()) == 0
    p("play", ms=3000)
    assert p("call", method="end")["value"] is True
    p.until("ended", max_ms=30000)
    assert ended(s)
    lg = p.log()
    info = check_audio(mid, lg, p.snap["mic_n"])
    # 開好之後 1 秒內就問到：開頭只少 1 秒以內（補零），逐字稿沒有中斷那一行
    assert info["zeros"] <= SR and marker_lines(mid) == []
    intr, = phone_records(lg, rm.INTERRUPT)
    assert intr["reason"] == 5 and intr["s"] == ok[0]["s_now"]
    phone_done(p)


# ---- 開始會議的回應掉了，重送也失敗了幾次：接上之後，開頭沒錄到的那段寫「網路中斷」 ----
def test_start_response_lost_then_network_down(e2e):
    x = e2e()
    s, p = x.server, x.phone
    p("net", mode="drop_start")
    p("start", wait=False)
    # 電腦開好這場（收音執行緒開始走會議時間）之後，手機這邊的時間才往前走
    assert wait_until(lambda: s.state.built is not None and room_of(s).opened, 10)
    p("net", mode="down")
    p("play", ms=2500)   # 1 秒後重送：失敗；再 2 秒後
    assert p.state["state"] == "starting"
    p("net", mode="up")
    p.until("recording", max_ms=10000)
    mid = s.state.built.meeting_id
    p("play", ms=3000)
    assert p("call", method="end")["value"] is True
    p.until("ended", max_ms=30000)
    assert ended(s)
    lg = p.log()
    ok, = [q for q in lg["requests"] if q["url"] == "/api/live/start"]
    assert ok["status"] == 200 and ok["s_now"] >= 2.5 * SR
    check_audio(mid, lg, p.snap["mic_n"])
    (a, b, cut, text), = marker_lines(mid)
    assert (a, b, cut) == (0.0, round(ok["s_now"] / SR, 3), "gap") and "網路中斷" in text
    phone_done(p)


# ---- i. 會議中寫硬碟出錯一次（這場之後不再確認）：手機留著沒確認的；結束後電腦回的 next_seq 往回，補傳時重寫，一個樣本都不多不少 ----
class Flaky:
    """fsync 出錯一次（磁碟出錯）。"""

    def __init__(self):
        self.fail = False

    def __call__(self, fd):
        if self.fail:
            self.fail = False
            raise OSError("磁碟出錯")
        os.fsync(fd)


def test_i_acks_frozen_then_late_rewrite(e2e):
    from test_live import seg_factory
    fl = Flaky()
    x = e2e(live_kw={"segmenter_factory": seg_factory, "sync_sec": 0.0, "fsync": fl})
    s, p = x.server, x.phone
    mid = p("start")["result"]["meeting_id"]
    p("play", ms=3000)
    fl.fail = True
    p("play", ms=4000)
    rs = room_of(s)
    assert rs.status()["acks_frozen"] is True
    frozen_at = rs.durable_seq
    assert p.snap["pending"][0]["n"] >= 8, "沒確認的都留在手機上"
    assert p("call", method="end")["value"] is True
    p.until("ended", max_ms=30000)
    assert ended(s)
    lg = p.log()
    ups = [q for q in lg["requests"] if q["url"] == "/api/room/upload" and q["status"] == 200]
    top = max(q["next_seq"] for q in ups)
    down = [q for q in ups if q["state"] == "late" and q["next_seq"] < top]
    assert down and down[0]["next_seq"] == frozen_at + 1, "結束之後電腦回的 next_seq 往回到確認過的下一筆"
    info = check_audio(mid, lg, p.snap["mic_n"])
    assert info["zeros"] == 0
    mt = meta(mid)
    assert json.loads(mt["room_acked"])["seq"] == phone_records(lg, rm.ENDED)[0]["seq"] and "room_pending" not in mt
    assert json.loads(mt["room_late"])["truncated"]
    phone_done(p)


# ---- j. 重新整理之後電腦按繼續，手機不自己開麥克風，等拿著手機的人按 ----
def test_j_reload_then_pc_resume_waits_for_a_tap(e2e):
    x = e2e()
    s, p = x.server, x.phone
    mid = p("start")["result"]["meeting_id"]
    p("ws", on=True)
    p("play", ms=2000)
    assert p("call", method="pause")["value"] is True   # 使用者在手機上按暫停（例如要講私事）
    p("play", ms=1000)
    p("reload")
    assert p.state["state"] == "paused"
    p("play", ms=1000)
    rs = room_of(s)
    mic0, sess0 = p.snap["mic_n"], p.snap["state"]["state"]
    r = s.post("/api/live/resume", meeting_id=mid)
    assert r.status_code == 200 and r.json()["cmd"]["kind"] == "resume", r.text
    p("play", ms=4000)
    assert (sess0, p.state["state"]) == ("paused", "needs_tap")
    assert p.snap["mic_n"] == mic0, "沒有人按，麥克風不能開"
    assert p.state["message"] == "電腦或平板按了「繼續」：請在這支手機上按「繼續收音」才會接著錄"
    assert rs.status()["pending_cmd"]["text"] == "等手機按繼續收音"
    assert p("call", method="tapResume")["value"] is True
    p("play", ms=3000)
    assert p.state["state"] == "recording" and p.snap["mic_n"] > mic0
    assert wait_until(lambda: rs.status()["pending_cmd"] is None, 10), rs.status()
    assert p("call", method="end")["value"] is True
    p.until("ended", max_ms=30000)
    assert ended(s)
    lg = p.log()
    check_audio(mid, lg, p.snap["mic_n"])
    assert len(phone_records(lg, rm.RESUME)) == 1
    phone_done(p)


# ---- k. 同一個頁面開第二場，電腦的指令編號又從 c1 開始，手機照樣做 ----
def test_k_second_meeting_on_the_same_page_obeys_the_pc(e2e):
    x = e2e()
    s, p = x.server, x.phone
    mid1 = p("start")["result"]["meeting_id"]
    p("ws", on=True)
    p("play", ms=3000)
    r = s.post("/api/stop", meeting_id=mid1)
    assert r.status_code == 200 and r.json()["forwarded"] is True, r.text
    p.until("ended", max_ms=30000)
    assert ended(s)
    mid2 = p("start")["result"]["meeting_id"]
    assert mid2 != mid1
    p("play", ms=3000)
    rs2 = room_of(s)
    r = s.post("/api/live/pause", meeting_id=mid2)
    assert r.status_code == 200 and r.json()["cmd"] == {"id": "c1", "kind": "pause"}, r.text
    p("play", ms=3000)
    assert p.state["state"] == "paused", "電腦按的暫停要做（麥克風要關掉）"
    assert wait_until(lambda: rs2.status()["pending_cmd"] is None, 10), rs2.status()
    assert [a[0] for a in actions(mid2)] == ["pause"]
    r = s.post("/api/stop", meeting_id=mid2)
    assert r.status_code == 200 and r.json() == {"ok": True, "forwarded": True}, r.text
    p.until("ended", max_ms=30000)
    assert ended(s)
    assert "room_pending" not in meta(mid2)
    phone_done(p)


# ---- l. 重新整理後「收音停了」的大按鈕按「先暫停」：停掉的那段寫得出原因，之後照常接著錄 ----
def test_l_pause_from_the_tap_cover_keeps_the_reason(e2e):
    x = e2e()
    s, p = x.server, x.phone
    mid = p("start")["result"]["meeting_id"]
    p("play", ms=3050)
    p("reload")
    assert p.state["state"] == "needs_tap"
    p("play", ms=3000)
    assert p("call", method="pause")["value"] is True
    p("play", ms=2000)
    assert p("call", method="tapResume")["value"] is True
    p("play", ms=2000)
    assert p("call", method="end")["value"] is True
    p.until("ended", max_ms=30000)
    assert ended(s)
    lg = p.log()
    check_audio(mid, lg, p.snap["mic_n"])
    intr, = phone_records(lg, rm.INTERRUPT)
    pause, = phone_records(lg, rm.PAUSE)
    resume, = phone_records(lg, rm.RESUME)
    assert intr["reason"] == 3 and intr["s"] == pause["s"]
    last = [r for r in phone_records(lg, rm.AUDIO) if r["gen"] == 1][-1]
    t0, tp, tr = round((last["s"] + last["n"]) / SR, 3), round(pause["s"] / SR, 3), round(resume["s"] / SR, 3)
    lines = marker_lines(mid)
    assert [(a, b, cut) for a, b, cut, _ in lines] == [(t0, tp, "gap"), (tp, tr, "paused")], lines
    assert "網頁重新整理或關閉" in lines[0][3]
    phone_done(p)


# ---- m. 回應一直沒到（不是馬上失敗）：手機 15 秒後自己放棄、重送；電腦收過的當成重複，一個樣本都不多不少 ----
def test_m_upload_replies_hang_then_recover(e2e):
    x = e2e()
    s, p = x.server, x.phone
    mid = p("start")["result"]["meeting_id"]
    p("play", ms=3000)
    p("net", mode="hang")
    p("play", ms=40000)
    assert p.state["link"] in ("slow", "down") and p.state["unsent_sec"] >= 30, p.state
    hung = [q for q in p.log()["requests"] if q.get("hung") and q["url"] == "/api/room/upload"]
    assert len(hung) >= 2 and all(q["status"] == 200 for q in hung), "電腦每一個都收到了"
    p("net", mode="up")
    p("play", ms=30000)   # 失敗之後等 1、2、4、8 秒再試，連上之後補完積下來的 40 秒
    assert p.state["link"] == "ok" and p.state["unsent_sec"] <= 1.0, p.state
    assert room_of(s).status()["dup_records"] > 0, "逾時重送的，電腦當成重複"
    assert p("call", method="end")["value"] is True
    p.until("ended", max_ms=30000)
    assert ended(s)
    lg = p.log()
    info = check_audio(mid, lg, p.snap["mic_n"])
    assert info["zeros"] == 0 and marker_lines(mid) == []
    phone_done(p)


# ---- n. 開始會議的回應一直沒到：每次最多等 15 秒就重送（不是等滿 180 秒），接上同一場；開頭沒錄到的寫「網路中斷」 ----
def test_n_start_reply_hangs_then_retry_same_meeting(e2e):
    x = e2e()
    s, p = x.server, x.phone
    p("net", mode="hang")
    p("start", wait=False)
    p("play", ms=14000)
    assert p.state["state"] == "starting"
    p("net", mode="up")
    p.until("recording", max_ms=10000)
    assert p.snap["t"] - 100000 <= 18000, "第一次 15 秒沒回應就重送"
    lg = p.log()
    first, = [q for q in lg["requests"] if q["url"] == "/api/live/start" and q.get("hung")]
    ok, = [q for q in lg["requests"] if q["url"] == "/api/live/start" and not q.get("hung")]
    assert first["status"] == 200 and ok["status"] == 200 and ok["s_now"] >= 14 * SR
    mid = s.state.built.meeting_id
    assert p.state["meeting_id"] == mid and len(s.state.unfinished()) == 0
    p("play", ms=3000)
    assert p("call", method="end")["value"] is True
    p.until("ended", max_ms=30000)
    assert ended(s)
    lg = p.log()
    check_audio(mid, lg, p.snap["mic_n"])
    intr, = phone_records(lg, rm.INTERRUPT)
    assert intr["reason"] == 5 and intr["s"] == ok["s_now"]
    (a, b, cut, text), = marker_lines(mid)
    assert (a, b, cut) == (0.0, round(ok["s_now"] / SR, 3), "gap") and "網路中斷" in text
    phone_done(p)
