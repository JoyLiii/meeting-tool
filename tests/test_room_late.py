"""手機收音的補傳：會議結束之後、或程式重啟過才送到的錄音，寫進原本那一場，之後由使用者按「補做辨識」。

經過真的 /api/room/upload、RoomStream.restore、LateRoom、LateWriter 和 live.recover；假手機（helpers/fake_phone.py）
照協定打包紀錄。不碰真的手機、網路、麥克風、辨識模型、Claude：辨識是假的，分析是 none，會議時間由測試決定。
「程式重啟」是在同一個資料夾上再建一個 create_app（第一個已經關掉，meta 改成當掉時的樣子）。
"""
import hashlib
import json
import shutil
import threading

import numpy as np

from helpers.fake_phone import FakePhone, new_stream_id, tone
from meeting_tool import capture
from meeting_tool import room as rm
from meeting_tool import store as st
from meeting_tool.capture import SR
from meeting_tool.server import LATE_BUSY, LATE_RECOVERING, LATE_TODO, LATE_TODO_SUMMARY, ROOM_USED
from test_live import FakeRecognizer, data_dir  # noqa: F401  （data_dir：每個測試自己的資料夾）
from test_remote_gate import PC, PCH
from test_room_core import pcm_of, wait_until
from test_room_server import SPEECH, M, meta

LATE1 = [(0.5, False), (2.0, True), (0.5, False)]               # 3 秒
LATE2 = [(0.5, False), (2.5, True), (1.0, False)]               # 4 秒


def chunks(mid):
    """room 這一路的暫存音檔：[(登記, 內容)]，照登記的順序。"""
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        cs = [c for c in s.audio_chunks() if c["source"] == "room"]
    finally:
        s.close()
    folder = st.meeting_db(mid).parent
    return [(c, capture.read_chunk(folder / c["path"])) for c in cs]


def table(mid, what):
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        return getattr(s, what)()
    finally:
        s.close()


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stopped_offline(m, phone, pcm=None):
    """開始一場手機收音的會議，說 12 秒、全部確認；手機斷線，電腦按「仍要結束」。回傳（會議, 確認到的序號）。"""
    r = m.start(phone)
    assert r.status_code == 200, r.text
    mid = r.json()["meeting_id"]
    rs, th = m.state.rooms.find(phone.stream_id), m.state.thread
    phone.audio(pcm_of(SPEECH) if pcm is None else pcm)
    m.clock.t = 13.0
    m.flush(phone)
    m.settle(phone, rs)
    m.mono.t += 11
    r = m.pc("/api/stop", meeting_id=mid, force=True)
    assert r.status_code == 200, r.text
    assert m.ended(th)
    return mid, phone.seq - 1


def unfinished(m):
    r = m.c.get(PC + "/api/unfinished", headers=PCH)
    assert r.status_code == 200
    return {u["id"]: u for u in r.json()}


def summary_reason(m, mid):
    return m.c.get(PC + f"/api/meetings/{mid}/summary/estimate", headers=PCH).json()["reason"]


def recover(m, mid):
    r = m.pc("/api/recover", meeting_id=mid)
    assert r.status_code == 200, r.text
    assert wait_until(lambda: m.state.recovering is None)


# ---- 按「仍要結束」之後手機才連上：新的錄音補傳進原本那一場，補做辨識照時間放 ----
def test_late_upload_after_force_stop_writes_new_chunks_and_recover_places_the_lines():
    with M() as m:
        phone = FakePhone()
        mid, acked = stopped_offline(m, phone)
        assert json.loads(meta(mid)["room_pending"])["durable_seq"] == acked
        old = {c["path"]: (c, sha(st.meeting_db(mid).parent / c["path"])) for c, _ in chunks(mid)}
        segs_before = table(mid, "segments")
        # 手機離線時繼續錄：3 秒、暫停 10 秒、繼續錄 4 秒、★、結束
        pcm2, pcm3 = pcm_of(LATE1, seed=1), pcm_of(LATE2, seed=2)
        phone.audio(pcm2)
        phone.pause()
        phone.wait(10)
        phone.resume(25 * SR)
        phone.audio(pcm3)
        phone.mark("後來 的重點")
        m.clock.t = 40.0
        m.msgs.clear()
        # 先送到結束之前：狀態是 late（不是目前那場），確認到最後一筆
        _, body = phone.take(limit=len(phone.recs))
        r = m.up(phone, body)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["state"] == "late" and j["durable_seq"] == phone.seq - 1 and j["next_seq"] == phone.seq
        assert j["need_from"] is None and j["t0"] == 0.0 and j["s_now"] == 40 * SR
        st_ = m.c.get("/api/room/state", headers={**m.h, "x-stream": phone.stream_id}).json()
        assert st_ == {"current": False, "meeting_id": mid, "t0": 0.0, "s_now": 40 * SR, "durable_seq": phone.seq - 1,
                       "next_seq": phone.seq, "state": "late"}
        assert json.loads(meta(mid)["room_acked"])["seq"] == phone.seq - 1   # 寫進硬碟才確認，照樣記下
        assert "room_pending" in meta(mid)                                       # 還沒送「結束」
        phone.end()
        r = m.up(phone)
        assert r.status_code == 200 and r.json()["state"] == "ended" and r.json()["durable_seq"] == phone.seq - 1
        mt = meta(mid)
        assert "room_pending" not in mt and json.loads(mt["room_late"])["ended"]
        # 舊的檔一個位元組都沒動；新的檔：12–15 秒、25–29 秒（暫停換新檔），標成還沒辨識
        cs = chunks(mid)
        for c, _ in cs[:len(old)]:
            assert c == old[c["path"]][0] and sha(st.meeting_db(mid).parent / c["path"]) == old[c["path"]][1]
        new = cs[len(old):]
        assert [(c["path"], c["t_start"], c["t_end"], c["transcribed"]) for c, _ in new] == [
            (f"audio/room_{len(old):04d}.pcm", 12.0, 15.0, 0), (f"audio/room_{len(old) + 1:04d}.pcm", 25.0, 29.0, 0)]
        assert np.array_equal(np.concatenate([a for _, a in cs]), phone.audio_of())   # 沒有重複、沒有少
        # 暫停那一行、暫停／繼續／★ 照樣記下（時間照樣本位置）；已經有的句子不動
        segs = table(mid, "segments")
        assert segs[:len(segs_before)] == segs_before
        assert [(s["kind"], s["source"], s["t_start"], s["t_end"], s["text"], s["cut_reason"]) for s in segs[len(segs_before):]] == [
            ("pause", "room", 15.0, 25.0, "〔暫停 10 秒，這段時間沒有收音〕", "paused")]
        acts = [(a["kind"], a["payload"], a["t"]) for a in table(mid, "actions") if a["kind"] in ("pause", "resume", "mark")]
        assert acts == [("pause", {}, 15.0), ("resume", {"paused_sec": 10.0}, 25.0), ("mark", {"note": "後來 的重點"}, 29.0)]
        # 不送出任何東西：只推送「沒有正常結束的會議」要重新整理
        assert m.msgs and all(x == {"type": "unfinished"} for x in m.msgs)
        # 「沒有正常結束的會議」列出來，講原因；會後摘要先等補做辨識
        u = unfinished(m)[mid]
        assert u["ended"] and u["todo_chunks"] == 2 and u["todo_sec"] == 7 and u["reason"] == LATE_TODO
        assert summary_reason(m, mid) == LATE_TODO_SUMMARY
        # 補做辨識：補上的句子在補傳的那兩段裡，不跨過暫停
        recover(m, mid)
        rec = [s for s in table(mid, "segments") if s["kind"] == "recovered"]
        assert any(12.0 <= s["t_start"] < s["t_end"] <= 15.0 for s in rec), rec
        assert any(25.0 <= s["t_start"] < s["t_end"] <= 29.0 for s in rec), rec
        assert all(12.0 <= s["t_start"] < s["t_end"] <= 15.0 or 25.0 <= s["t_start"] < s["t_end"] <= 29.0 for s in rec), rec
        assert mid not in unfinished(m) and m.state.summary_block_reason(mid, meta(mid)) == ""
        assert all(c["transcribed"] for c, _ in chunks(mid))
        # 「結束」之後的新紀錄照樣 409（留在手機上）；重送照樣回確認
        phone.audio(tone(0.5, start=29 * SR))
        r = m.up(phone)
        assert r.status_code == 409 and r.json()["state"] == "late" and r.json()["durable_seq"] == phone.seq - 2
        phone.send_from = 0
        r = m.up(phone, phone.take(limit=5)[1])
        assert r.status_code == 200 and r.json()["state"] == "ended"


# ---- 程式重啟：從 meta room_acked 接回，去重、截掉沒確認過的尾巴，沒有重複的聲音 ----
def crashed(mid):
    """把結束了的會議改成當掉時的樣子：沒有結束時間、沒有 room_pending。"""
    s = st.Store(st.meeting_db(mid))
    try:
        for k in ("ended_at", "asr_complete", "room_pending"):
            rm.drop_meta(s, k)
    finally:
        s.close()


def test_restart_rebuilds_from_room_acked_and_writes_no_duplicate_audio():
    phone = FakePhone()
    pcm1 = pcm_of(SPEECH)
    with M() as m1:
        r = m1.start(phone)
        mid = r.json()["meeting_id"]
        rs = m1.state.rooms.find(phone.stream_id)
        phone.audio(pcm1)
        m1.clock.t = 13.0
        m1.flush(phone)
        m1.settle(phone, rs)
        acked = phone.seq - 1
    # 當掉：沒有結束時間；最後一個檔多了一段沒確認過的（手機還留著）
    crashed(mid)
    folder = st.meeting_db(mid).parent
    cs = chunks(mid)
    last = folder / cs[-1][0]["path"]
    before = {c["path"]: sha(folder / c["path"]) for c, _ in cs}
    with open(last, "ab") as f:
        f.write(np.random.default_rng(5).integers(-9000, 9000, SR, dtype=np.int16).tobytes())
    ack = json.loads(meta(mid)["room_acked"])
    assert ack["seq"] == acked and ack["k"] == len(pcm1) and ack["tl"] == len(pcm1)
    with M() as m:
        m.state.late_now = lambda meta: (lambda: 100.0)   # 重啟過：照 started_at 估現在（這裡固定）
        h = {**m.h, "x-stream": phone.stream_id}
        # 不是目前那場：手機可以開新的一場接著錄，舊的照樣補傳
        assert m.state.built is None and m.state.rooms.find(phone.stream_id) is None
        # 沒有正常結束（電腦的程式重新啟動過）：多帶 why，手機照錄、照送，不自己結束
        assert m.c.get("/api/room/state", headers=h).json() == {
            "current": False, "meeting_id": mid, "t0": 0.0, "s_now": 100 * SR, "durable_seq": acked, "next_seq": acked + 1,
            "state": "late", "why": "restarted"}
        j = m.c.post("/api/room/upload", content=b"", headers=h).json()
        assert j["durable_seq"] == acked and j["state"] == "late" and j["why"] == "restarted"   # 只問確認：什麼檔都不動
        assert last.stat().st_size == len(cs[-1][1]) * 2 + 2 * SR
        # 手機從頭重送（確認過的照序號丟掉）；第一筆新的和確認過的位置重疊 1 秒（那 1 秒丟掉）；再 3 秒、結束
        phone.audio(pcm1[-SR:], s=len(pcm1) - SR)
        pcm2 = pcm_of(LATE1, seed=3)
        phone.audio(pcm2)
        phone.end()
        phone.send_from = 0
        m.flush(phone)
        assert phone.acked == phone.seq - 1
        cs2 = chunks(mid)
        # 截掉的只有沒確認過的那 1 秒：舊的檔回到原本的內容
        assert {c["path"]: sha(folder / c["path"]) for c, _ in cs2[:len(cs)]} == before
        assert np.array_equal(np.concatenate([a for _, a in cs2]), np.concatenate([pcm1, pcm2]))
        assert [(c["t_start"], c["t_end"], c["transcribed"]) for c, _ in cs2[len(cs):]] == [(12.0, 15.0, 0)]
        mt = meta(mid)
        late = json.loads(mt["room_late"])
        assert [(x["path"], x["bytes"], x["kept"]) for x in late["truncated"]] == [
            (cs[-1][0]["path"], len(cs[-1][1]) * 2 + 2 * SR, len(cs[-1][1]) * 2)]
        assert json.loads(mt["room_acked"])["seq"] == phone.seq - 1 and "ended_at" not in mt
        # 沒有正常結束（當掉）：照樣列出來，補做辨識之後就算結束
        u = unfinished(m)[mid]
        assert not u["ended"] and u["todo_chunks"] >= 1 and u["reason"] == LATE_TODO
        recover(m, mid)
        rec = [s for s in table(mid, "segments") if s["kind"] == "recovered"]
        assert rec and all(12.0 <= s["t_start"] < s["t_end"] <= 15.0 for s in rec), rec
        assert "ended_at" in meta(mid)


def test_restart_with_records_written_but_not_acknowledged_rewrites_them_once():
    """寫進去了、還沒確認就當掉（meta room_acked 停在 6 秒）：之後的聲音、★、暫停、繼續照樣重送。
    沒確認的截掉重寫（整個沒確認的檔截成空的），逐字稿那一行、★、暫停、繼續不會多一份；補做辨識不會多出重複的句子。"""
    phone = FakePhone()
    pcm1, after = pcm_of(SPEECH), pcm_of(LATE1, seed=7)
    with M() as m1:
        mid = m1.start(phone).json()["meeting_id"]
        rs = m1.state.rooms.find(phone.stream_id)
        phone.audio(pcm1[:6 * SR])
        m1.clock.t = 13.0
        m1.flush(phone)
        m1.settle(phone, rs)
        keep = meta(mid)["room_acked"]   # 確認到 6 秒
        phone.audio(pcm1[6 * SR:])
        phone.mark("當掉前的★")
        phone.pause()
        phone.wait(3)
        phone.resume(15 * SR)
        phone.audio(after)
        m1.clock.t = 20.0
        m1.flush(phone)
        m1.settle(phone, rs)
    crashed(mid)
    s = st.Store(st.meeting_db(mid), synchronous="FULL")
    s.set_meta("room_acked", keep)   # 後面的都寫進去了、還沒記下確認就當掉
    s.close()
    lines = [(x["t_start"], x["t_end"], x["cut_reason"]) for x in table(mid, "segments") if x["kind"] == "pause"]
    acts = [(a["kind"], a["payload"], a["t"]) for a in table(mid, "actions")]
    assert lines == [(12.0, 15.0, "paused")] and [k for k, _, _ in acts] == ["mark", "pause", "resume"]
    old = chunks(mid)
    assert [(c["t_start"], c["t_end"]) for c, _ in old] == [(0.0, 12.0), (15.0, 18.0)]
    phone.acked = json.loads(keep)["seq"]
    phone.send_from = phone.acked + 1
    with M() as m:
        m.state.late_now = lambda meta: (lambda: 100.0)
        m.flush(phone)
        assert phone.acked == phone.seq - 1
        cs = chunks(mid)
        assert np.array_equal(np.concatenate([a for _, a in cs]), np.concatenate([pcm1, after]))
        assert [(c["path"], c["t_start"], c["t_end"], len(a)) for c, a in cs] == [
            ("audio/room_0000.pcm", 0.0, 6.0, 6 * SR), ("audio/room_0001.pcm", 6.0, 6.0, 0),
            ("audio/room_0002.pcm", 6.0, 12.0, 6 * SR), ("audio/room_0003.pcm", 15.0, 18.0, 3 * SR)]
        assert [(x["t_start"], x["t_end"], x["cut_reason"]) for x in table(mid, "segments") if x["kind"] == "pause"] == lines
        assert [(a["kind"], a["payload"], a["t"]) for a in table(mid, "actions")] == acts
        m.mono.t += rm.LATE_IDLE + 1   # 手機沒有送「結束」：10 秒沒再送才能補做辨識
        recover(m, mid)
        segs = [x for x in table(mid, "segments") if x["kind"] in ("final", "recovered")]
        for i, a in enumerate(segs):   # 補上的句子不會和已經有的重複
            for b in segs[i + 1:]:
                d = min(a["t_end"] - a["t_start"], b["t_end"] - b["t_start"])
                assert min(a["t_end"], b["t_end"]) - max(a["t_start"], b["t_start"]) <= 0.5 * d, (a, b)
        assert "ended_at" in meta(mid)


def test_after_a_restart_the_phone_starts_a_new_meeting_and_still_uploads_the_old_one():
    """重啟過的那場不會自己接著開（current 是 False）；手機用新的串流開新的一場，舊的照樣補傳進舊的那場。"""
    old = FakePhone()
    with M() as m1:
        mid1 = m1.start(old).json()["meeting_id"]
        rs = m1.state.rooms.find(old.stream_id)
        old.audio(tone(2.0))
        m1.clock.t = 3.0
        m1.flush(old)
        m1.settle(old, rs)
    crashed(mid1)
    with M() as m:
        m.state.late_now = lambda meta: (lambda: 100.0)
        r = m.start(old)   # 舊的串流不能再開一場
        assert r.status_code == 409 and r.json()["detail"] == ROOM_USED and m.state.built is None
        new = FakePhone()
        r = m.start(new)
        assert r.status_code == 200, r.text
        mid2 = r.json()["meeting_id"]
        assert mid2 != mid1
        old.audio(tone(1.0, start=2 * SR))
        old.end()
        r = m.up(old)
        assert r.status_code == 200 and r.json()["state"] == "ended" and r.json()["durable_seq"] == old.seq - 1
        assert sum(len(a) for _, a in chunks(mid1)) == 3 * SR and chunks(mid2) == []
        h = lambda p: {**m.h, "x-stream": p.stream_id}
        assert m.c.get("/api/room/state", headers=h(old)).json()["meeting_id"] == mid1
        j = m.c.get("/api/room/state", headers=h(new)).json()
        assert j["current"] is True and j["meeting_id"] == mid2 and j["state"] == "live"
        new.audio(tone(1.0))
        new.end()
        m.clock.t = 2.0
        th = m.state.thread
        m.flush(new)
        assert m.ended(th) and m.state.late_seen == {rm.stream_key(old.stream_id)}   # 記的是串流，不是會議編號


# ---- 串流對不上 403；那場刪掉了、不在了 409 ----
def test_wrong_stream_is_403_and_an_unknown_or_deleted_meeting_is_409():
    with M() as m:
        phone = FakePhone()
        mid, acked = stopped_offline(m, phone)
        # 沒開過的串流
        other = new_stream_id()
        for r in (m.c.post("/api/room/upload", content=b"", headers={**m.h, "x-stream": other}),
                  m.c.get("/api/room/state", headers={**m.h, "x-stream": other})):
            assert r.status_code == 403
        # 那場的 meta room 記的是別的串流（例如編號被新的會議用掉了）：403，什麼都不寫
        s = st.Store(st.meeting_db(mid), synchronous="FULL")
        room = json.loads(s.meta()["room"])
        s.set_meta("room", {**room, "stream_sha256": "0" * 64, "stream": "0" * 64})
        s.close()
        phone.audio(tone(1.0, start=12 * SR))
        n = len(chunks(mid))
        r = m.up(phone)
        assert r.status_code == 403 and r.json()["detail"] == rm.NOT_THIS and len(chunks(mid)) == n
        s = st.Store(st.meeting_db(mid), synchronous="FULL")
        s.set_meta("room", room)
        s.close()
        # 那場不在了（資料夾被刪掉）：409，手機留著；不會建出一個新的空會議
        m.state.stop_current()
        shutil.rmtree(st.meeting_db(mid).parent)
        r = m.up(phone)
        assert r.status_code == 409 and r.json()["detail"] == rm.GONE
        r = m.c.get("/api/room/state", headers={**m.h, "x-stream": phone.stream_id})
        assert r.status_code == 409 and r.json()["detail"] == rm.GONE
        assert not st.meeting_db(mid).parent.exists()


def test_deleted_meeting_after_restart_is_409_and_discard_waits_for_the_upload():
    phone = FakePhone()
    with M() as m1:
        mid = m1.start(phone).json()["meeting_id"]
        rs = m1.state.rooms.find(phone.stream_id)
        phone.audio(tone(2.0))
        m1.clock.t = 3.0
        m1.flush(phone)
        m1.settle(phone, rs)
    crashed(mid)   # 沒有正常結束：可以刪除
    with M() as m:
        m.state.late_now = lambda meta: (lambda: 100.0)
        phone.audio(tone(1.0, start=2 * SR))
        assert m.up(phone).status_code == 200
        # 手機正在補傳：刪除要等它傳完
        r = m.pc("/api/discard", meeting_id=mid)
        assert r.status_code == 409 and r.json()["detail"] == LATE_BUSY.format("刪除")
        assert st.meeting_db(mid).exists()
        m.mono.t += rm.LATE_IDLE + 1
        r = m.pc("/api/discard", meeting_id=mid)
        assert r.status_code == 200, r.text
        assert m.state.late == {} and not st.meeting_db(mid).parent.exists()
        phone.audio(tone(1.0, start=3 * SR))
        r = m.up(phone)
        assert r.status_code == 409 and r.json()["detail"] == rm.GONE
        assert not st.meeting_db(mid).parent.exists()


# ---- 補做辨識和補傳不會同時做 ----
class GateRecognizer(FakeRecognizer):
    """gate 設了之後，辨識要等它打開（補做辨識卡在這裡）。"""

    def __init__(self):
        super().__init__()
        self.gate: threading.Event | None = None

    def __call__(self, audio):
        if self.gate is not None:
            assert self.gate.wait(20)
        return super().__call__(audio)


def test_recover_and_late_upload_wait_for_each_other():
    rec = GateRecognizer()
    with M(recognizer_factory=lambda lang: rec) as m:
        phone = FakePhone()
        mid, _ = stopped_offline(m, phone)
        m.clock.t = 40.0
        phone.audio(pcm_of(LATE1, seed=4))
        assert m.up(phone).status_code == 200
        # 手機剛送過（還沒送「結束」）：補做辨識、產生摘要要等
        r = m.pc("/api/recover", meeting_id=mid)
        assert r.status_code == 409 and r.json()["detail"] == LATE_BUSY.format("補做辨識")
        assert summary_reason(m, mid) == LATE_BUSY.format("產生")
        assert m.state.recovering is None
        # 手機 10 秒沒有再送：可以補做辨識（補傳關檔，之後從 meta 接回）
        m.mono.t += rm.LATE_IDLE + 1
        assert summary_reason(m, mid) == LATE_TODO_SUMMARY
        rec.gate = threading.Event()
        r = m.pc("/api/recover", meeting_id=mid)
        assert r.status_code == 200 and m.state.recovering == mid and mid not in m.state.late
        # 補做辨識中：補傳 503（暫時的：手機留著、稍後再送；409 的話手機就停下來不再送了），什麼都不寫
        n = len(chunks(mid))
        phone.audio(pcm_of(LATE2, seed=5), s=15 * SR)
        r = m.up(phone)
        assert r.status_code == 503 and r.json()["detail"] == LATE_RECOVERING and len(chunks(mid)) == n
        rec.gate.set()
        assert wait_until(lambda: m.state.recovering is None)
        # 補完之後照樣收，接在後面
        phone.send_from = phone.acked + 1
        r = m.up(phone)
        assert r.status_code == 200 and r.json()["durable_seq"] == phone.seq - 1
        cs = chunks(mid)
        assert len(cs) == n + 1 and cs[-1][0]["t_start"] == 15.0 and not cs[-1][0]["transcribed"]
        assert np.array_equal(np.concatenate([a for _, a in cs]), phone.audio_of())


# ---- 結束時還在收尾：請手機稍後再送（不是 409，手機不會停） ----
def test_late_upload_while_the_meeting_is_still_finishing_is_503():
    with M() as m:
        phone = FakePhone()
        mid, _ = stopped_offline(m, phone)
        phone.audio(tone(1.0, start=12 * SR))
        alive = threading.Event()
        m.state.thread = type("T", (), {"is_alive": lambda self: not alive.is_set()})()   # 工作執行緒還在收尾
        r = m.up(phone)
        assert r.status_code == 503 and mid not in m.state.late
        alive.set()
        phone.send_from = phone.acked + 1   # 手機照 recorder.js：沒拿到確認就從同一個地方重送
        r = m.up(phone)
        assert r.status_code == 200 and r.json()["durable_seq"] == phone.seq - 1


# ---- 不等手機了：清掉 room_pending（電腦、手機都可以按），之後送到的照樣收 ----
def test_abandon_clears_room_pending_and_late_uploads_still_work():
    with M() as m:
        phone = FakePhone()
        live = m.start(phone).json()["meeting_id"]
        r = m.pc("/api/room/abandon", meeting_id=live)
        assert r.status_code == 409   # 進行中
        m.mono.t += 11
        assert m.pc("/api/stop", meeting_id=live, force=True).status_code == 200
        assert m.ended(m.state.thread)
        pend = json.loads(meta(live)["room_pending"])
        r = m.c.post("/api/room/abandon", json={"meeting_id": live}, headers=m.h)   # 手機（遠端）
        assert r.status_code == 200 and r.json() == {"ok": True, "cleared": True}
        mt = meta(live)
        assert "room_pending" not in mt and {k: v for k, v in json.loads(mt["room_abandoned"]).items() if k != "at"} == pend
        assert m.pc("/api/room/abandon", meeting_id=live).json() == {"ok": True, "cleared": False}   # 電腦；再按一次沒事
        assert m.pc("/api/room/abandon", meeting_id=999).status_code == 404
        phone.audio(tone(1.0))
        m.clock.t = 5.0
        r = m.up(phone)
        assert r.status_code == 200 and r.json()["state"] == "late" and r.json()["durable_seq"] == phone.seq - 1
        # 正在補傳：不能按
        r = m.pc("/api/room/abandon", meeting_id=live)
        assert r.status_code == 409 and r.json()["detail"] == LATE_BUSY.format("按")
    # 不是手機收音的會議
    s = st.Store(st.meeting_db(live), synchronous="FULL")
    rm.drop_meta(s, "room")
    s.close()
    with M() as m:
        assert m.pc("/api/room/abandon", meeting_id=live).status_code == 409


# ---- 寫進硬碟失敗：不確認；下一個請求從 meta 重來，沒確認的截掉重寫 ----
def test_write_failure_is_not_acknowledged_and_the_retry_rewrites_cleanly():
    with M() as m:
        phone = FakePhone()
        mid, acked = stopped_offline(m, phone)
        key = rm.stream_key(phone.stream_id)
        phone.audio(pcm_of(LATE1, seed=6))
        _, body = phone.take(limit=len(phone.recs))

        def broken(fd):
            raise OSError("磁碟滿了")
        lr = rm.LateRoom(mid, key, now=lambda: 40.0, fsync=broken)
        try:
            lr.ingest(body)
        except OSError:
            pass
        else:
            raise AssertionError("fsync 失敗時不可以確認")
        assert lr.broken and lr.closed and json.loads(meta(mid)["room_acked"])["seq"] == acked
        written = sum(len(a) for _, a in chunks(mid))
        assert written > SR * 12   # 寫進去了，只是沒有確認
        r = m.up(phone, body)
        assert r.status_code == 200 and r.json()["durable_seq"] == phone.seq - 1
        assert np.array_equal(np.concatenate([a for _, a in chunks(mid)]), phone.audio_of())
        assert json.loads(meta(mid)["room_late"])["truncated"]


# ---- 只有序號、沒有時間軸的確認紀錄：接不回，409，什麼都不動 ----
def test_room_acked_without_a_timeline_is_409():
    with M() as m:
        phone = FakePhone()
        mid, acked = stopped_offline(m, phone)
        s = st.Store(st.meeting_db(mid), synchronous="FULL")
        s.set_meta("room_acked", str(acked))
        s.close()
        n = [(c["path"], len(a)) for c, a in chunks(mid)]
        phone.audio(tone(1.0, start=12 * SR))
        r = m.up(phone)
        assert r.status_code == 409 and r.json()["detail"] == rm.NO_TIMELINE
        assert [(c["path"], len(a)) for c, a in chunks(mid)] == n and "room_late" not in meta(mid)


# ---- RoomStream.restore：暫停中結束的會議，接回之後聲音照協定丟掉、繼續才寫 ----
def test_restore_keeps_the_pause_and_the_gap_line():
    with M() as m:
        phone = FakePhone()
        r = m.start(phone)
        mid = r.json()["meeting_id"]
        rs, th = m.state.rooms.find(phone.stream_id), m.state.thread
        phone.audio(tone(2.0))
        phone.pause()
        m.clock.t = 3.0
        m.flush(phone)
        m.settle(phone, rs)
        ack = json.loads(meta(mid)["room_acked"])
        assert ack["paused"] is True and "pause_epoch" not in ack and "ended" not in ack
        m.mono.t += 11
        assert m.pc("/api/stop", meeting_id=mid, force=True).status_code == 200
        assert m.ended(th)
        n = len(chunks(mid))
        before = [s for s in table(mid, "segments") if s["kind"] == "pause"]
        # 暫停中錄到的（不照協定）丟掉；繼續之後 1 秒、手機中斷 3 秒、再 1 秒
        phone.audio(tone(0.5, start=2 * SR))
        phone.resume(10 * SR)
        phone.audio(tone(1.0, start=10 * SR))
        phone.interrupt(14 * SR, 2)
        phone.audio(tone(1.0, start=14 * SR))
        m.clock.t = 30.0
        m.flush(phone)
        cs = chunks(mid)[n:]   # 最後一個檔還開著（請求之間留著），結束時間照樣記下
        assert [(c["t_start"], c["t_end"]) for c, _ in cs] == [(10.0, 11.0), (14.0, 15.0)]
        m.state.close_late()   # 程式結束：關檔
        assert [c for c, _ in chunks(mid)[n:]] == [c for c, _ in cs]
        # 結束時已經留了暫停的前半段（2–3 秒，按停止的時候）：只補後半段；中斷那一行照樣
        assert [(s["t_start"], s["t_end"], s["cut_reason"]) for s in before] == [(2.0, 3.0, "paused")]
        lines = [(s["t_start"], s["t_end"], s["cut_reason"], s["text"]) for s in table(mid, "segments") if s["kind"] == "pause"]
        assert lines[1:] == [(3.0, 10.0, "paused", "〔暫停 7 秒，這段時間沒有收音〕"),
                             (11.0, 14.0, "gap", f"〔手機收音中斷 3 秒（{rm.REASONS[2]}），這段沒有錄到〕")]
        acts = [(a["kind"], a["payload"], a["t"]) for a in table(mid, "actions") if a["kind"] in ("pause", "resume")]
        assert acts == [("pause", {}, 2.0), ("resume", {"paused_sec": 8.0}, 10.0)]


def test_late_half_of_a_sentence_is_recovered_even_when_an_earlier_one_failed():
    """最後一個檔裡有一句辨識失敗（那個檔沒標成已辨識）：會議結束時講到一半的話，補傳的後半句照樣要補回來。"""
    from test_dest import FailAt
    rec = FailAt(1)
    with M(recognizer_factory=lambda lang: rec) as m:
        phone = FakePhone()
        mid, _ = stopped_offline(m, phone, pcm_of([(1.0, False), (2.0, True), (2.0, False), (7.0, True)]))
        assert [s["kind"] for s in table(mid, "segments")] == ["skip", "final"]
        assert not chunks(mid)[-1][0]["transcribed"]
        phone.audio(pcm_of([(3.0, True), (1.0, False)], seed=3))
        phone.end()
        m.clock.t = 40.0
        assert m.up(phone).status_code == 200
        recover(m, mid)
        got = sorted((round(s["t_start"], 1), round(s["t_end"], 1)) for s in table(mid, "segments") if s["kind"] == "recovered")
        assert len(got) == 2 and got[0][0] < 1.2 and got[0][1] > 2.8, got       # 失敗的那一句
        assert 11.9 <= got[1][0] <= 12.2 and got[1][1] >= 14.8, got             # 補傳的後半句
