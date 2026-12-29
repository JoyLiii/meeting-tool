"""手機收音經過伺服器：開始會議、上傳、查狀態、電腦或 iPad 按的暫停／繼續／停止、電腦不睡。

遠端的請求用 TestClient(base_url="http://127.0.0.1:8766")（scope["server"] 的連接埠就是遠端），帶 RemoteGate 要的標頭和
遠端通行碼；電腦的請求用完整網址 http://127.0.0.1:8765/...。假手機（helpers/fake_phone.py）照協定打包紀錄，經過真的
/api/room/upload 交給真的 RoomStream、RoomSet、LiveASR、切句器和暫存音檔。不碰真的手機、網路、麥克風、辨識模型、
Tailscale、kernel32：會議時間（Clock）和請求開始的時間（Mono）都由測試決定，kernel32 是假的。
"""
import hashlib
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from helpers.fake_phone import FakePhone, new_stream_id, tone
from meeting_tool import capture, power
from meeting_tool import room as rm
from meeting_tool import store as st
from meeting_tool.capture import SR, MeetingClock
from meeting_tool.power import ES_CONTINUOUS
from meeting_tool.server import (LIVE_BUSY, REMOTE_ROUTES, ROOM_OFFLINE, ROOM_ONLY, ROOM_PC, ROOM_STOP_OFFLINE, ROOM_USED, LiveReq,
                                 create_app)
from test_live import FakeRecognizer, data_dir, make_audio, no_cloud, seg_factory, write_wav  # noqa: F401
from test_power import ON, FakeKernel32
from test_remote_config import FakeTailscale
from test_remote_gate import KEY, PC, PCH, RH, NoWindows, cfg, rtoken
from test_room_core import chunks_of, pcm_of, wait_until

SPEECH = [(1.0, False), (2.0, True), (0.7, False), (3.0, True), (1.3, False), (2.5, True), (1.5, False)]   # 12 秒
STARTING = "正在開始另一場會議，請稍候"


class Clock:
    """會議時間由測試決定。LiveASR 開始收音時 reset() 歸零，所以 T0 是 0。"""

    def __init__(self):
        self.t = 0.0

    def reset(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class Mono:
    """請求開始的時間（手機的連線狀態）、停止時等手機的秒數。"""

    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def refuse(*a, **kw):
    raise AssertionError("手機收音的會議不可以開這台電腦的收音裝置")


class M:
    """一個測試用的伺服器：c 是遠端的 TestClient，h 是遠端的標頭（含通行碼），msgs 是推送過的訊息。"""

    def __init__(self, config=None, **kw):
        self.clock, self.mono, self.k = Clock(), Mono(), FakeKernel32()
        opts = {"recognizer_factory": lambda lang: FakeRecognizer(), "devices_factory": refuse,
                "clock_factory": lambda: self.clock, "live_kw": {"segmenter_factory": seg_factory, "sync_sec": 0.0},
                "cloud_factory": no_cloud, "summarizer_factory": no_cloud, "key_status": lambda: dict(KEY),
                "screen_capture": NoWindows(), "device_probe": lambda: {"mic": None, "sys": None},
                "kernel32": self.k, "mono": self.mono, **kw}
        self.app = create_app(8765, "t0ken", remote=config or cfg(), ts_run=FakeTailscale(), **opts)
        self.state = self.app.state.app
        self.c = TestClient(self.app, base_url="http://127.0.0.1:8766")
        self.msgs: list[dict] = []
        real = self.state.publish
        self.state.publish = lambda msg: (self.msgs.append(msg), real(msg))[-1]   # 記下推送給面板的
        self.h: dict = {}

    def __enter__(self):
        self.c.__enter__()
        self.h = {**RH, "x-token": rtoken(self.c)}
        return self

    def __exit__(self, *exc):
        return self.c.__exit__(*exc)

    def start(self, phone, *, label="iPhone", agc=False, **body):
        room = {"stream_id": phone.stream_id, "label": label, "agc": agc, "codec": 0}
        return self.c.post("/api/live/start", json={"title": "現場", "sources": ["room"], "analysis": "none",
                                                    "room": room, **body}, headers=self.h)

    def up(self, phone, body=None, *, stream=None, limit=60):
        """手機送一個請求（body 不給就從 send_from 取一批，沒有東西時是空的）。回應照 recorder.js 的做法處理。"""
        if body is None:
            _, body = phone.take(limit=limit)
        r = self.c.post("/api/room/upload", content=body, headers={**self.h, "x-stream": stream or phone.stream_id})
        if r.status_code in (200, 409, 429):
            phone._handle(r.json())
        return r

    def flush(self, phone):
        while any(x.seq >= phone.send_from for x in phone.recs):
            r = self.up(phone)
            assert r.status_code == 200, r.text

    def settle(self, phone, rs):
        """等最後一筆寫進硬碟，再送一個空的請求讓手機收到確認。"""
        assert wait_until(lambda: rs.durable_seq == phone.seq - 1), (rs.durable_seq, phone.seq)
        assert self.up(phone, b"").json()["durable_seq"] == phone.seq - 1

    def pc(self, path, **body):
        return self.c.post(PC + path, json=body, headers=PCH)

    def ended(self, thread, sec=30):
        return wait_until(lambda: not thread.is_alive(), sec)


def meta(mid):
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        return s.meta()
    finally:
        s.close()


# ---- 從頭到尾：開始 → 上傳說話 → 逐字稿 → 暫停 → 暫停中的聲音不寫 → 繼續 → ★ → 結束 ----
def test_room_meeting_from_start_to_end():
    with M() as m:
        phone = FakePhone()
        r = m.start(phone)
        assert r.status_code == 200, r.text
        mid = r.json()["meeting_id"]
        assert r.json() == {"meeting_id": mid, "t0": 0.0, "s_now": 0}
        b, rs, th = m.state.built, m.state.rooms.find(phone.stream_id), m.state.thread
        assert b.store.synchronous == "FULL" and b.runner.asr.tracks["room"].writer.durable   # 寫進硬碟才確認
        assert b.store._call(lambda c: c.execute("PRAGMA synchronous").fetchone()[0]) == 2
        # 說話：12 秒
        pcm1 = pcm_of(SPEECH)
        phone.audio(pcm1)
        m.clock.t = 13.0
        m.flush(phone)
        m.settle(phone, rs)
        assert wait_until(lambda: any(s["kind"] == "final" for s in m.c.get("/api/snapshot", headers=m.h).json()["segments"]))
        # 暫停：之後送到的聲音照協定丟掉（照樣確認）
        phone.pause()
        phone.audio(tone(1.0, freq=880))
        m.flush(phone)
        m.settle(phone, rs)
        assert b.runner.asr.paused_at == 12.0 and b.runner.asr.dropped == 2
        # 繼續（新的 epoch，從 15 秒開始）、說話、★、結束
        phone.resume(15 * SR)
        pcm2 = pcm_of([(0.5, False), (2.0, True), (1.0, False)], seed=1)
        phone.audio(pcm2)
        phone.mark("重點在這裡", s=16 * SR)
        end = phone.end()
        m.clock.t = 21.0
        m.flush(phone)
        assert m.ended(th), "手機送了「結束」、前面的都處理完之後，會議要自己結束"
        assert m.state.thread is th and not m.state.live_running()
        # 寫進去的就是手機送的（暫停中的那一秒沒有寫）
        cs = chunks_of(b)
        assert b"".join(x.tobytes() for _, x in cs) == pcm1.tobytes() + pcm2.tobytes()
        assert [(c["t_start"], c["t_end"]) for c, _ in cs] == [(0.0, 12.0), (15.0, 18.5)]
        segs = b.store.segments()
        assert [(s["t_start"], s["t_end"]) for s in segs if s["kind"] == "pause"] == [(12.0, 15.0)]
        assert any(s["kind"] == "final" and s["t_start"] >= 15.0 for s in segs)
        assert [(a["kind"], a["t"]) for a in b.store.actions()] == [("pause", 12.0), ("resume", 15.0), ("mark", 16.0)]
        assert m.c.get("/api/snapshot", headers=m.h).json()["marks"][0]["note"] == "重點在這裡"
        c = b.runner.asr.tracks["room"].clock
        assert c.padded_sec == 0 and c.resets == 0   # 時間用樣本位置，不補靜音、不重設起點
        # meta：音源、手機收音的設定、確認到哪裡；正常結束沒有 room_pending
        mt = meta(mid)
        assert json.loads(mt["devices"]) == {"room": "iPhone（手機收音）"}
        key = hashlib.sha256(phone.stream_id.encode("ascii")).hexdigest()
        assert json.loads(mt["room"]) == {"t0": 0.0, "stream_sha256": key, "stream": key, "label": "iPhone",
                                          "agc": False, "codec": 0, "started_remote": True}
        assert phone.stream_id not in json.dumps(mt, ensure_ascii=False)   # 只存雜湊
        assert json.loads(mt["room_acked"])["seq"] == end and "room_pending" not in mt
        assert mt["asr_complete"] == "1" and "ended_at" in mt
        # 電腦不睡：開始和結束都在會議的工作執行緒
        assert m.k.calls == [(ON, th.ident), (ES_CONTINUOUS, th.ident)] and th.ident != threading.get_ident()
        assert not power._active
        # 會議結束後：重送照樣去重、回確認；新的紀錄回 409（late），手機留著
        assert m.up(phone, b"").json()["durable_seq"] == end
        phone.send_from = 0
        while phone.send_from < phone.seq:
            r = m.up(phone)
            assert r.status_code == 200 and r.json()["durable_seq"] == end and r.json()["state"] == "ended", r.text
        assert rs.status()["dup_records"] >= end + 1
        phone.audio(tone(0.5))
        r = m.up(phone)
        assert r.status_code == 409 and r.json()["state"] == "late" and r.json()["durable_seq"] == end
        r = m.c.get("/api/room/state", headers={**m.h, "x-stream": phone.stream_id})
        assert r.json() == {"current": False, "meeting_id": mid, "t0": 0.0, "s_now": 21 * SR, "durable_seq": end,
                            "next_seq": end + 1, "state": "ended"}


# ---- 開始：只能從遠端、只能單獨選；同一個串流重送回同一場 ----
def test_start_checks_and_the_same_stream_gets_the_same_meeting():
    with M() as m:
        phone = FakePhone()
        room = {"stream_id": phone.stream_id, "label": "iPhone", "agc": True, "codec": 0}
        r = m.pc("/api/live/start", title="x", sources=["room"], analysis="none", room=room)
        assert r.status_code == 400 and r.json() == {"detail": ROOM_PC}   # 電腦的面板不能開手機收音
        for sources in (["room", "mic"], ["sys", "room"], ["room", "room"]):
            assert m.start(phone, sources=sources).json() == {"detail": ROOM_ONLY}, sources
        r = m.c.post("/api/live/start", json={"title": "x", "sources": ["sys"], "analysis": "none", "room": room},
                     headers=m.h)
        assert r.status_code == 400 and r.json() == {"detail": ROOM_ONLY}   # 帶了手機收音的設定卻選電腦的收音
        r = m.c.post("/api/live/start", json={"title": "x", "sources": ["room"], "analysis": "none"}, headers=m.h)
        assert r.status_code == 400 and "room" in r.json()["detail"]
        r = m.c.post("/api/live/start", json={"title": "x", "sources": ["room"], "analysis": "none",
                                              "room": {**room, "codec": 1}}, headers=m.h)
        assert r.status_code == 400 and "codec" in r.json()["detail"]
        for bad in ("short", "x" * 22 + "=", phone.stream_id + "A"):
            r = m.start(FakePhone(stream_id=bad))
            assert r.status_code == 400 and r.json() == {"detail": "stream_id 格式不對"}, bad
        assert m.state.built is None and st.list_meeting_ids() == [] and m.state.rooms.find(phone.stream_id) is None
        # 開始；回應在行動網路上掉了，手機用同一個 stream_id 重送：同一場，不是 409、不會多開一場
        first = m.start(phone, label=" 教室  前排 ").json()
        m.clock.t = 2.0
        again = m.start(phone)
        assert again.status_code == 200 and again.json() == {**first, "s_now": 2 * SR}
        assert st.list_meeting_ids() == [first["meeting_id"]]
        assert m.state.built.runner.asr.devices.names == {"room": "教室 前排（手機收音）"}
        # 別的串流、電腦的收音：進行中的會議不會被換掉
        assert m.start(FakePhone()).json() == {"detail": LIVE_BUSY}
        assert m.pc("/api/live/start", title="x", sources=["sys"], analysis="none").json() == {"detail": LIVE_BUSY}
        # 重新整理過的頁面用 X-Stream 接回來
        r = m.c.get("/api/room/state", headers={**m.h, "x-stream": phone.stream_id})
        assert r.json() == {"current": True, "meeting_id": first["meeting_id"], "t0": 0.0, "s_now": 2 * SR,
                            "durable_seq": -1, "next_seq": 0, "state": "live"}
        assert m.c.get("/api/room/state", headers={**m.h, "x-stream": new_stream_id()}).status_code == 403
        assert m.c.get("/api/room/state", headers={**m.h, "x-stream": "nope"}).status_code == 400
        assert m.c.get("/api/room/state", headers=m.h).status_code == 400
        assert m.c.get("/api/room/state", headers={**RH, "x-stream": phone.stream_id}).status_code == 401
        # 結束之後：用過的串流不能再開一場；新的串流可以
        th = m.state.thread
        assert m.c.post("/api/stop", json={"force": True}, headers=m.h).json() == {"ok": True}
        assert m.ended(th)
        assert m.start(phone).json() == {"detail": ROOM_USED}
        other = FakePhone()
        r = m.start(other)
        assert r.status_code == 200 and r.json()["meeting_id"] != first["meeting_id"]
        assert m.state.rooms.find(phone.stream_id) is not None   # 上一場的串流留著（會議結束後的重送）


def test_start_failure_frees_the_stream_for_a_retry():
    calls = []

    def flaky(rs):
        calls.append(rs)
        if len(calls) == 1:
            raise OSError("開不起來")
        return rm.RoomSet(rs)
    with M(room_factory=flaky) as m:
        phone = FakePhone()
        r = m.start(phone)
        assert r.status_code == 500 and "開不起來" in r.json()["detail"]
        assert m.state.rooms.find(phone.stream_id) is None
        assert m.start(phone).status_code == 200 and len(calls) == 2


def test_retry_while_the_model_loads_gets_a_starting_flag():
    """第一次載入辨識模型時開始要等比較久：同一個串流重送的拿到 409＋starting，等第一個開好再送就是同一場。"""
    loading, go = threading.Event(), threading.Event()

    def slow(lang):
        loading.set()
        assert go.wait(10)
        return FakeRecognizer()
    with M(recognizer_factory=slow) as m:
        phone = FakePhone()
        got = {}
        t = threading.Thread(target=lambda: got.update(r=m.start(phone)))
        t.start()
        try:
            assert loading.wait(10)
            r = m.start(phone)
            assert r.status_code == 409 and r.json() == {"detail": STARTING, "starting": True}
            r = m.pc("/api/live/start", title="x", sources=["sys"], analysis="none")
            assert r.status_code == 409 and r.json() == {"detail": STARTING}   # 電腦的回應和以前一模一樣
        finally:
            go.set()
            t.join(10)
        assert got["r"].status_code == 200
        r = m.start(phone)
        assert r.status_code == 200 and r.json()["meeting_id"] == got["r"].json()["meeting_id"]
        assert len(st.list_meeting_ids()) == 1


# ---- 上傳：只在遠端、X-Stream 對得上、大小有上限、不卡事件迴圈 ----
def test_upload_errors():
    with M() as m:
        phone = FakePhone()
        m.start(phone)
        rs = m.state.rooms.find(phone.stream_id)
        phone.audio(tone(0.5))
        _, body = phone.take()
        # 電腦的連接埠沒有這兩個網址（有沒有通行碼都一樣）
        for h in (PCH, {}):
            assert m.c.post(PC + "/api/room/upload", content=body, headers={**h, "x-stream": phone.stream_id}).status_code == 404
            assert m.c.get(PC + "/api/room/state", headers={**h, "x-stream": phone.stream_id}).status_code == 404
        assert REMOTE_ROUTES[("POST", "/api/room/upload")] is None and REMOTE_ROUTES[("GET", "/api/room/state")] is None
        up = lambda body, **h: m.c.post("/api/room/upload", content=body, headers={**m.h, **h})   # noqa: E731
        assert m.c.post("/api/room/upload", content=body, headers={**RH, "x-stream": phone.stream_id}).status_code == 401
        assert up(body, **{"x-stream": new_stream_id()}).status_code == 403   # 不是這場的串流
        assert up(body, **{"x-stream": "bad"}).status_code == 400
        assert up(body).status_code == 400   # 沒有 X-Stream
        # 太大：還沒交給串流就 413（有 Content-Length 的、沒有的都一樣）
        n = rs.requests
        big = b"\0" * (rm.MAX_BODY + 1)
        r = up(big, **{"x-stream": phone.stream_id})
        assert r.status_code == 413 and rs.requests == n
        r = up(iter([big[:700_000], big[700_000:]]), **{"x-stream": phone.stream_id})
        assert r.status_code == 413 and rs.requests == n
        # 格式不對：整個請求 400，什麼都不做
        r = up(b"XX" + body[2:], **{"x-stream": phone.stream_id})
        assert r.status_code == 400 and rs.next_seq == 0
        # 正常的
        r = up(body, **{"x-stream": phone.stream_id})
        assert r.status_code == 200 and r.json()["next_seq"] == 1 and r.json()["t0"] == 0.0
        assert set(r.json()) == {"durable_seq", "next_seq", "need_from", "state", "cmd", "s_now", "t0"}
        # 同一個 epoch 超前現在 5 秒以上：429，回應照樣帶 s_now
        phone.send_from = 1
        phone.audio(tone(0.5), s=10 * SR)
        m.clock.t = 1.0
        r = m.up(phone)
        assert r.status_code == 429 and r.json()["s_now"] == SR and r.json()["next_seq"] == 1


def test_upload_does_not_block_the_event_loop():
    """解析、排進佇列在工作執行緒做：一個上傳卡住時，其他請求照常回應。"""
    with M() as m:
        phone = FakePhone()
        m.start(phone)
        rs = m.state.rooms.find(phone.stream_id)
        inside, go = threading.Event(), threading.Event()
        real = rs.ingest

        def slow(body, *, started=None):
            inside.set()
            assert go.wait(10)
            return real(body, started=started)
        rs.ingest = slow
        got = {}
        t = threading.Thread(target=lambda: got.update(r=m.up(phone, b"")))
        t.start()
        try:
            assert inside.wait(10)
            other = {}
            t2 = threading.Thread(target=lambda: other.update(r=m.c.get("/api/room/state", headers={
                **m.h, "x-stream": phone.stream_id})))
            t2.start()
            t2.join(5)
            assert other.get("r") is not None and other["r"].status_code == 200, "上傳卡住時，事件迴圈也被卡住了"
        finally:
            go.set()
            t.join(10)
        assert got["r"].status_code == 200


# ---- 電腦或 iPad 按的暫停、繼續：轉給手機 ----
def test_pause_and_resume_from_the_pc_or_ipad_are_forwarded_to_the_phone():
    with M() as m:
        phone = FakePhone()
        mid = m.start(phone).json()["meeting_id"]
        b, rs = m.state.built, m.state.rooms.find(phone.stream_id)
        asr = b.runner.asr
        # 手機超過 3 秒沒有請求：請使用者在手機上按
        m.mono.t += 4
        r = m.pc("/api/live/pause", meeting_id=mid)
        assert r.status_code == 409 and r.json() == {"detail": ROOM_OFFLINE}
        assert m.c.post("/api/live/resume", json={}, headers=m.h).json() == {"detail": ROOM_OFFLINE}
        assert rs.cmd is None
        # 手機連著：轉給手機，馬上回應；收音不動
        phone.audio(tone(1.0))
        m.clock.t = 1.0
        m.flush(phone)
        r = m.pc("/api/live/pause", meeting_id=mid)
        assert r.status_code == 200 and r.json() == {"forwarded": True, "cmd": {"id": "c1", "kind": "pause"}}
        assert asr.paused_at is None and b.store.actions() == []
        assert {"type": "room_cmd", "meeting_id": mid, "cmd": {"id": "c1", "kind": "pause"}} in m.msgs
        pending = m.c.get(PC + "/api/snapshot", headers=PCH).json()["status"]["remote"]["pending_cmd"]
        assert (pending["id"], pending["text"]) == ("c1", "等手機暫停")
        # 手機在下一個回應拿到指令，回報收到並暫停（暫停紀錄寫進去之前面板一直顯示）
        assert m.up(phone, b"").json()["cmd"] == {"id": "c1", "kind": "pause"}
        phone.status({"cmd_ack": ["c1"], "state": "paused"})
        phone.pause()
        m.flush(phone)
        assert wait_until(lambda: rs.cmd_state("c1") == "done")
        assert asr.paused_at == 1.0 and [(a["kind"], a["t"]) for a in b.store.actions()] == [("pause", 1.0)]
        assert m.up(phone, b"").json()["cmd"] is None
        assert wait_until(lambda: m.c.get(PC + "/api/snapshot", headers=PCH).json()["status"]["remote"]["pending_cmd"] is None)
        # iPad（遠端）按繼續：這場只用手機收音，不需要 allow_pc_capture
        assert not m.state.remote.allow_pc_capture
        r = m.c.post("/api/live/resume", json={"meeting_id": mid}, headers=m.h)
        assert r.status_code == 200 and r.json() == {"forwarded": True, "cmd": {"id": "c2", "kind": "resume"}}
        assert asr.paused_at == 1.0
        phone.status({"cmd_ack": ["c2"]})
        phone.resume(3 * SR)
        phone.audio(tone(0.5, start=3 * SR))
        m.clock.t = 4.0
        m.flush(phone)
        assert wait_until(lambda: rs.cmd_state("c2") == "done")
        assert asr.paused_at is None
        assert [(a["kind"], a["t"]) for a in b.store.actions()] == [("pause", 1.0), ("resume", 3.0)]
        # 別場的按鈕照樣 409
        assert m.pc("/api/live/pause", meeting_id=mid + 1).status_code == 409


# ---- 停止 ----
def test_stop_asks_the_phone_and_ends_after_its_end_record():
    with M() as m:
        phone = FakePhone()
        mid = m.start(phone).json()["meeting_id"]
        rs, th = m.state.rooms.find(phone.stream_id), m.state.thread
        phone.audio(tone(2.0))
        m.clock.t = 3.0
        m.flush(phone)
        r = m.pc("/api/stop", meeting_id=mid)
        assert r.status_code == 200 and r.json() == {"ok": True, "forwarded": True}
        assert m.pc("/api/stop", meeting_id=mid).json() == {"ok": True, "forwarded": True}   # 按兩次：同一個指令
        assert [x for x in m.msgs if x["type"] == "room_cmd"] == [
            {"type": "room_cmd", "meeting_id": mid, "cmd": {"id": "c1", "kind": "stop"}}]
        cmd = m.up(phone, b"").json()["cmd"]
        assert cmd == {"id": "c1", "kind": "stop"}
        time.sleep(1.2)
        assert th.is_alive() and m.state.live_running()   # 等手機送完
        phone.audio(tone(0.5, start=2 * SR))   # 手機上還沒送的
        phone.status({"cmd_ack": ["c1"]})
        end = phone.end()
        m.flush(phone)
        assert m.ended(th)
        mt = meta(mid)
        assert "room_pending" not in mt and json.loads(mt["room_acked"])["seq"] == end
        assert sum(len(x) for _, x in chunks_of(m.state.built)) == int(2.5 * SR)


def test_stop_ends_when_the_phone_makes_no_progress_for_20_seconds():
    with M() as m:
        phone = FakePhone()
        mid = m.start(phone).json()["meeting_id"]
        rs, th = m.state.rooms.find(phone.stream_id), m.state.thread
        phone.audio(tone(1.0))
        m.clock.t = 2.0
        m.flush(phone)
        t0 = m.mono.t
        assert m.pc("/api/stop", meeting_id=mid).json() == {"ok": True, "forwarded": True}
        # 手機還在送：從最後一次有進展算 20 秒
        m.mono.t = t0 + 10
        phone.audio(tone(0.5, start=SR))
        m.flush(phone)
        assert wait_until(lambda: m.state.room_ctl["moved"] == t0 + 10)
        m.mono.t = t0 + 25
        time.sleep(1.2)
        assert th.is_alive()
        m.mono.t = t0 + 31
        assert m.ended(th)
        pend = json.loads(meta(mid)["room_pending"])
        assert set(pend) == {"since", "durable_seq", "next_seq"} and pend["next_seq"] == phone.seq
        assert pend["durable_seq"] == phone.seq - 1 and pend["since"].endswith("+00:00")
        assert any(x["type"] == "notice" and "20 秒" in x["message"] for x in m.msgs)


def test_stop_with_the_phone_offline_needs_force_and_the_server_never_ends_it_alone():
    with M() as m:
        phone = FakePhone()
        mid = m.start(phone).json()["meeting_id"]
        rs, th = m.state.rooms.find(phone.stream_id), m.state.thread
        phone.audio(tone(2.0))
        m.clock.t = 3.0
        m.flush(phone)
        m.settle(phone, rs)
        acked = phone.seq - 1
        # 手機沒有連線（最後一次請求超過 10 秒）
        m.mono.t += 11
        r = m.pc("/api/stop", meeting_id=mid)
        assert r.status_code == 409 and r.json() == {"detail": ROOM_STOP_OFFLINE, "need_force": True}
        assert rs.cmd is None
        # 手機一直不出現，伺服器也不會自己結束
        m.mono.t += 1000
        time.sleep(1.2)
        assert th.is_alive() and m.state.live_running()
        # 使用者確認「仍要結束」
        r = m.c.post(PC + "/api/stop", json={"meeting_id": mid, "force": True}, headers=PCH)
        assert r.status_code == 200 and r.json() == {"ok": True}
        assert m.ended(th)
        mt = meta(mid)
        pend = json.loads(mt["room_pending"])
        assert pend["durable_seq"] == acked and pend["next_seq"] == acked + 1 and "ended_at" in mt
        assert m.k.calls == [(ON, th.ident), (ES_CONTINUOUS, th.ident)]
        # 手機之後連上：已經寫進去的回確認；沒寫進去的補傳進這一場（新的暫存音檔，等補做辨識，見 test_room_late.py）
        phone.send_from = 0
        r = m.up(phone)
        assert r.status_code == 200 and r.json()["durable_seq"] == acked and r.json()["state"] == "ended"
        phone.audio(tone(0.5, start=2 * SR))
        r = m.up(phone)
        assert r.status_code == 200 and r.json()["state"] == "late" and r.json()["durable_seq"] == acked + 1


class StuckDone:
    """處理手機的「結束」時出錯，done 沒有設起來（會議不會自己結束）。"""

    def set(self):
        pass

    def is_set(self):
        return False


def test_stop_after_the_phone_sent_end_finishes_even_if_end_was_not_applied():
    def stuck(rs):
        room = rm.RoomSet(rs)
        room.done = StuckDone()
        return room
    with M(room_factory=stuck) as m:
        phone = FakePhone()
        mid = m.start(phone).json()["meeting_id"]
        rs, th = m.state.rooms.find(phone.stream_id), m.state.thread
        phone.audio(tone(1.0))
        phone.end()
        m.clock.t = 2.0
        m.flush(phone)
        m.settle(phone, rs)
        time.sleep(1.2)
        assert th.is_alive()
        m.mono.t += 100   # 手機送完就不再連線：不必要使用者確認
        assert m.pc("/api/stop", meeting_id=mid).json() == {"ok": True}
        assert m.ended(th)
        assert "room_pending" not in meta(mid) and rs.cmd is None


# ---- 電腦的會議不變 ----
def test_pc_meeting_is_unchanged_and_does_not_keep_the_pc_awake(tmp_path):
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    with M(devices_factory=lambda sources: capture.FileSet({"sys": wav}), clock_factory=lambda: MeetingClock(1.0)) as m:
        r = m.pc("/api/live/start", title="週會", sources=["sys"], analysis="none")
        assert r.status_code == 200 and set(r.json()) == {"meeting_id"}
        mid, th = r.json()["meeting_id"], m.state.thread
        assert m.state.live_room() is None
        assert m.pc("/api/live/pause", meeting_id=mid).json()["paused"] is True   # 照舊由電腦暫停
        assert m.pc("/api/live/resume", meeting_id=mid).json()["paused"] is False
        assert m.pc("/api/stop", meeting_id=mid).json() == {"ok": True}
        assert m.ended(th)
        mt = meta(mid)
        assert "room" not in mt and "room_pending" not in mt and m.state.built.store.synchronous == "NORMAL"
    assert m.k.calls == []   # 電腦上開始的會議：不碰 kernel32


def test_room_meeting_keeps_the_pc_awake_whatever_started_it():
    """手機收音的會議一律讓電腦不睡，不只看是不是從遠端連接埠開始的（HTTP 上只能從遠端開始，這裡直接呼叫）。"""
    with M() as m:
        phone = FakePhone()
        req = LiveReq(title="x", sources=["room"], analysis="none", room={"stream_id": phone.stream_id})
        assert set(m.state.start_live(req, remote=False)) == {"meeting_id", "t0", "s_now"}
        th = m.state.thread
        assert m.c.post("/api/stop", json={"force": True}, headers=m.h).json() == {"ok": True}
        assert m.ended(th)
    assert m.k.calls == [(ON, th.ident), (ES_CONTINUOUS, th.ident)]


@pytest.mark.parametrize("remote", [False, True])
def test_keep_awake_failure_does_not_stop_the_meeting(remote, tmp_path):
    """kernel32 回 0（Windows 不接受）：會議照常進行、結束。"""
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    with M(devices_factory=lambda sources: capture.FileSet({"sys": wav}), clock_factory=lambda: MeetingClock(1.0),
           config=cfg(allow_pc_capture=True)) as m:
        m.k.result = 0
        if remote:
            r = m.c.post("/api/live/start", json={"title": "x", "sources": ["sys"], "analysis": "none"}, headers=m.h)
        else:
            r = m.start(FakePhone())
        assert r.status_code == 200
        th = m.state.thread
        assert m.c.post("/api/stop", json={"force": True}, headers=m.h).json() == {"ok": True}
        assert m.ended(th)
    assert [f for f, _ in m.k.calls] == [ON, ES_CONTINUOUS] and not power._active


def test_remote_start_without_analysis_never_uses_claude():
    """遠端開始會議沒有寫要不要分析（例如之後改壞的手機程式少送一個欄位）：預設不連網，不會把逐字稿送到 Anthropic。
    電腦面板的預設照舊。"""
    calls = []

    def cloud():
        calls.append(1)
        raise AssertionError("測試不可以連到 Claude")
    with M(cloud_factory=cloud) as m:
        phone = FakePhone()
        room = {"stream_id": phone.stream_id, "label": "iPhone", "agc": True, "codec": 0}
        r = m.c.post("/api/live/start", json={"title": "x", "sources": ["room"], "room": room}, headers=m.h)
        assert r.status_code == 200, r.text
        assert calls == []
        assert m.state.snapshot()["status"]["llm"] == "none"
        th = m.state.thread
        assert m.c.post("/api/stop", json={"force": True}, headers=m.h).json() == {"ok": True}
        assert m.ended(th)
        # 電腦面板沒寫就照舊是 Claude（這裡沒有金鑰：開會前就講清楚）
        r = m.pc("/api/live/start", title="x", sources=["sys"])
        assert r.status_code == 400 and "無法使用 Claude" in r.json()["detail"] and calls == [1]
    assert LiveReq().analysis == "claude"
