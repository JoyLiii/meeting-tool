"""手機收音：假手機照協定送紀錄，接真的 RoomStream、RoomSet、LiveASR、切句器和暫存音檔。

不碰真的手機、網路、麥克風、辨識模型。電腦的會議時間（Now）和請求開始的時間（Mono）都由測試決定，
所以「網路慢、卡住、一次補送、重送」都只是送的時間和批次不同，結果必須一模一樣。
"""
import base64
import hashlib
import json
import threading
import time
import types

import numpy as np
import pytest

from helpers import room_vectors
from helpers.fake_phone import FakePhone, new_stream_id, tone
from meeting_tool import room as rm
from meeting_tool.build import build_live, finish_live
from meeting_tool.capture import SR
from meeting_tool.live import span_text

from test_live import FakeRecognizer, data_dir, seg_factory  # noqa: F401
from test_room_core import Disk, Now, blocking_segmenter, chunks_of, pcm_of, wait_until

SPEECH = [(1.0, False), (2.0, True), (0.7, False), (3.0, True), (1.3, False), (2.5, True), (1.5, False)]   # 12 秒


class Mono:
    """請求開始的時間（連線狀態用）。"""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def start(*, now=None, fsync=None, sync_sec=0.0, seg=seg_factory, label="iPhone", publish=None):
    now = now or Now()
    mono = Mono()
    phone = FakePhone()
    rs = rm.RoomStream(rm.stream_key(phone.stream_id), label=label, agc=False, mono=mono)
    room = rm.RoomSet(rs)
    kw = {} if fsync is None else {"fsync": fsync}
    built = build_live(devices=room, recognize=FakeRecognizer(), now=now, title="手機", segmenter_factory=seg,
                       sync_sec=sync_sec, publish=publish, **kw)
    if isinstance(fsync, Disk):
        fsync.asr = built.runner.asr
    built.runner.start()
    room.bind(built.meeting_id)
    return types.SimpleNamespace(built=built, rs=rs, room=room, phone=phone, now=now, mono=mono,
                                 asr=built.runner.asr)


def at(m, t):
    """電腦的會議時間和請求開始的時間都到 t。"""
    m.now.t = m.mono.t = t


def play(m, *, every=0.5, latency=0.05, limit=60, until=None, frm=0.0):
    """手機一邊錄一邊送：每 every 秒送一次已經錄好的，請求在錄好之後 latency 秒到電腦。"""
    until = m.phone.t if until is None else until
    t = frm
    while t < until - 1e-9:
        t = round(t + every, 6)
        at(m, t + latency)
        m.phone.post(m.rs, upto=t, limit=limit)


def end(m, *, timeout=20):
    e = m.phone.end()
    m.phone.flush(m.rs)
    assert m.room.done.wait(timeout)
    assert wait_until(lambda: m.rs.durable_seq == e)
    ok = finish_live(m.built)
    return e, ok


def clock_ok(m):
    c = m.asr.tracks["room"].clock
    assert c.padded_sec == 0 and c.pads == 0 and c.resets == 0
    st = m.asr.status()
    assert st["padded_sec"] == {"room": 0.0} and st["clock_resets"] == {"room": 0}


def result(m):
    cs = chunks_of(m.built)
    segs = m.built.store.segments()
    return {"chunks": [(c["t_start"], c["t_end"]) for c, _ in cs], "audio": [x.tobytes() for _, x in cs],
            "segs": [(s["t_start"], s["t_end"], s["kind"], s["cut_reason"], s["text"]) for s in segs],
            "actions": [(a["kind"], a["t"], a["payload"]) for a in m.built.store.actions()]}


# ---- 平常：寫進去的就是手機送的 ----
@pytest.mark.parametrize("t0", [0.0, 0.05])
def test_steady_stream_writes_exactly_the_samples_sent(tmp_path, t0):
    now = Now()
    now.t = t0   # 開始收音時的會議時間：T0。0.05 秒在 StreamClock 的容許範圍內，第一塊不會被補靜音
    m = start(now=now)
    try:
        pcm = pcm_of(SPEECH)
        m.phone.t = t0
        seqs = m.phone.audio(pcm)
        assert len(seqs) == 24
        play(m, frm=t0)
        assert m.phone.replies[0]["t0"] == t0 and m.phone.replies[0]["state"] == "live"
        assert all(r["need_from"] is None and r["cmd"] is None for r in m.phone.replies)
        assert m.phone.replies[-1]["s_now"] == round((m.now.t - t0) * SR)
        e, ok = end(m)
        assert ok
        res = result(m)
        # T0 在 StreamClock 的 0.1 秒容許範圍內：第一塊直接接上，不補靜音（時間差不到 0.1 秒）
        assert res["audio"] == [pcm.tobytes()] and res["chunks"] == [(pytest.approx(t0, abs=0.1),
                                                                      pytest.approx(t0 + 12.0, abs=0.1))]
        clock_ok(m)
        rs = m.rs.status()
        assert rs["zero_filled_sec"] == 0 and rs["gaps"] == 0 and rs["dup_records"] == 0
        assert rs["uploaded_mb"] == round(sum(len(r.data) for r in m.phone.recs) / 1e6, 2)
        said = [s for s in m.built.store.segments() if s["kind"] == "final"]
        assert len(said) == 3 and all(s["source"] == "room" for s in said)
        assert said[0]["t_start"] == pytest.approx(t0 + 1.0, abs=0.05 + t0)
        meta = m.built.store.meta()
        assert json.loads(meta["devices"]) == {"room": "iPhone（手機收音）"}
        assert json.loads(meta["room"]) == {"stream": m.rs.key, "t0": t0, "label": "iPhone", "agc": False, "codec": 0}
        acked = rm.acked_of(meta["room_acked"])
        assert acked["seq"] == e and acked["k"] == 12 * SR and acked["tl"] == 12 * SR and acked["t0"] == t0
        assert meta["asr_complete"] == "1" and m.built.store.synchronous == "FULL"
        assert m.rs.key == hashlib.sha256(m.phone.stream_id.encode()).hexdigest()
    finally:
        m.built.close()


def test_jitter_stall_and_catch_up_give_identical_files(tmp_path):
    """同一支手機錄的同一段：照時送、抖動（回應掉了、重送、批次大小不一）、卡 8 秒後用 1.5 倍速補送，
    暫存音檔、逐字稿、★ 都一模一樣；時間軸不補靜音、不重設。"""
    pcm = np.concatenate([pcm_of(SPEECH), pcm_of(SPEECH, seed=7)])   # 24 秒

    def record(m):
        m.phone.audio(pcm[:10 * SR])
        m.phone.mark("中間的標記", s=10 * SR + 1234)
        m.phone.audio(pcm[10 * SR:])

    def steady(m):
        play(m)

    def jitter(m):
        rng = np.random.default_rng(3)
        t = 0.0
        while t < m.phone.t:
            t = round(t + rng.uniform(0.3, 1.2), 3)
            at(m, max(m.now.t, t + rng.uniform(0.0, 0.9)))   # 會議時間不倒退
            m.phone.post(m.rs, upto=t, limit=int(rng.integers(1, 4)), drop_response=bool(rng.random() < 0.2),
                         duplicate=bool(rng.random() < 0.2))
        at(m, m.phone.t + 1)
        m.phone.flush(m.rs)

    def stall(m):
        play(m, until=5.0)
        at(m, 9.0)
        assert m.rs.status()["link"] == "slow"           # 最後一次請求在 5.05 秒
        at(m, 13.0)
        st = m.rs.status()
        assert st["behind_sec"] == pytest.approx(8.0, abs=0.1) and st["link"] == "slow"
        m.mono.t = 16.0
        assert m.rs.status()["link"] == "lost" and not m.rs.connected()
        t = 13.0
        while m.phone.send_from < m.phone.seq:           # 每秒送 3 筆（1.5 秒的聲音）：1.5 倍速補上
            assert t < 60
            at(m, t)
            m.phone.post(m.rs, upto=t, limit=3)
            t += 1.0
        assert m.rs.status()["link"] == "ok"

    out = []
    for how in (steady, jitter, stall):
        m = start()
        try:
            record(m)
            how(m)
            e, ok = end(m)
            assert ok
            clock_ok(m)
            out.append(result(m))
            if how is jitter:
                assert m.rs.status()["dup_records"] > 0
        finally:
            m.built.close()
    assert out[0]["audio"] == [pcm.tobytes()] and out[0]["chunks"] == [(0.0, 24.0)]
    assert out[0]["actions"] == [("mark", 10.1, {"note": "中間的標記"})]
    assert len([s for s in out[0]["segs"] if s[2] == "final"]) >= 6
    assert out[1] == out[0] and out[2] == out[0]


# ---- 去重、照序號 ----
def test_same_request_twice_is_written_once(tmp_path):
    m = start()
    try:
        pcm = pcm_of(SPEECH)
        m.phone.audio(pcm[:4 * SR])
        at(m, 4.1)
        first = m.phone.post(m.rs, limit=2, duplicate=True)              # 逾時重送和原本的都到了
        assert first["next_seq"] == 2 and m.rs.dup_records == 2
        lost = m.phone.post(m.rs, limit=2, drop_response=True)           # 回應掉了：手機再送一次同樣的
        assert lost["next_seq"] == 4 and m.phone.send_from == 2
        again = m.phone.post(m.rs, limit=2)
        assert again["next_seq"] == 4 and m.rs.dup_records == 4
        # 兩個請求同時到（兩條執行緒）：只寫一次。排進佇列時故意慢一點，讓兩條執行緒真的重疊
        m.phone.audio(pcm[4 * SR:])
        at(m, 12.1)
        feed = m.asr.feed

        def slow_feed(*a):
            time.sleep(0.01)
            feed(*a)

        m.asr.feed = slow_feed
        dups = 4
        while True:
            batch, body = m.phone.take(limit=2)
            if not batch:
                break
            dups += len(batch)
            gate, got = threading.Barrier(2), []

            def send():
                gate.wait()
                got.append(m.rs.ingest(body))

            ths = [threading.Thread(target=send) for _ in range(2)]
            for th in ths:
                th.start()
            for th in ths:
                th.join(10)
            assert len(got) == 2 and {r["next_seq"] for r in got} == {batch[-1].seq + 1}
        m.asr.feed = feed
        assert m.rs.next_seq == 24 and m.rs.dup_records == dups == 24
        e, ok = end(m)
        assert ok and result(m)["audio"] == [pcm.tobytes()]
        clock_ok(m)
        assert m.rs.status()["dup_records"] == 24
    finally:
        m.built.close()


def test_seq_jump_asks_for_the_missing_records(tmp_path):
    m = start()
    try:
        pcm = pcm_of(SPEECH)
        m.phone.audio(pcm[:6 * SR])
        at(m, 6.1)
        m.phone.take(limit=3)                                             # 第一批（還沒到）
        _, body2 = m.phone.take(limit=3)
        r = m.phone.send(m.rs, body2)                                     # 後面那批先到
        assert r["need_from"] == 0 and r["next_seq"] == 0 and m.phone.send_from == 0
        assert m.rs.tl == 0 and m.asr.q.qsize() == 0                      # 什麼都沒做
        # 同一個請求裡中間漏了一筆：漏掉之前的照做，之後的先不做
        hole = b"".join(x.data for x in m.phone.recs[:2] + m.phone.recs[3:5])
        r = m.rs.ingest(hole)
        assert r["need_from"] == 2 and r["next_seq"] == 2 and m.rs.tl == 2 * 8000
        m.phone._handle(r)
        m.phone.flush(m.rs)
        assert m.rs.next_seq == 12 and m.rs.tl == 6 * SR
        m.phone.audio(pcm[6 * SR:])
        play(m, frm=6.0)
        e, ok = end(m)
        assert ok and result(m)["audio"] == [pcm.tobytes()]
        clock_ok(m)
    finally:
        m.built.close()


# ---- 缺口 ----
def test_short_gap_is_filled_with_exactly_8000_zeros(tmp_path):
    m = start()
    try:
        a, b = tone(3.0), tone(2.0, freq=300)
        m.phone.audio(a)
        m.phone.wait(0.5)
        m.phone.interrupt(int(3.5 * SR), reason=1)                       # 0.5 秒沒錄到（切到背景）
        m.phone.audio(b)
        play(m)
        e, ok = end(m)
        assert ok
        res = result(m)
        assert res["audio"] == [np.concatenate([a, np.zeros(8000, np.int16), b]).tobytes()]
        assert res["chunks"] == [(0.0, 5.5)] and not [s for s in res["segs"] if s[2] == "pause"]
        clock_ok(m)
        st = m.rs.status()
        assert st["zero_filled_sec"] == 0.5 and st["gaps"] == 0 and m.asr.gaps == 0
        assert m.rs.reason is None                                       # 原因用掉了
    finally:
        m.built.close()


def test_long_gap_leaves_a_line_and_starts_a_new_chunk(tmp_path):
    m = start()
    try:
        a = pcm_of([(1.0, False), (5.4, True)])                          # 講到第 6.4 秒還在講
        b = pcm_of([(4.0, True), (1.0, False)], seed=4)
        c = tone(2.0)
        m.phone.audio(a)
        m.phone.wait(30.0)
        m.phone.interrupt(round(36.4 * SR), reason=2)                    # 來電 30 秒
        m.phone.audio(b)
        m.phone.wait(3.0)
        m.phone.resume(round(44.4 * SR))                                 # 沒有在暫停、沒說原因的重新開始：原因不明
        m.phone.audio(c)
        play(m)
        e, ok = end(m)
        assert ok
        res = result(m)
        gaps = [s for s in res["segs"] if s[2] == "pause"]
        assert gaps == [(6.4, 36.4, "pause", "gap", "〔手機收音中斷 30 秒（來電、Siri 或其他程式中斷），這段沒有錄到〕"),
                        (41.4, 44.4, "pause", "gap", f"〔手機收音中斷 {span_text(3.0)}（原因不明），這段沒有錄到〕")]
        assert res["chunks"] == [(0.0, 6.4), (pytest.approx(36.4), pytest.approx(41.4)),
                                 (pytest.approx(44.4), pytest.approx(46.4))]
        assert res["audio"] == [a.tobytes(), b.tobytes(), c.tobytes()]
        said = [s for s in res["segs"] if s[2] == "final"]
        assert said[0][1] == 6.4 and said[1][0] == pytest.approx(36.4, abs=0.05)   # 不接成一句
        clock_ok(m)
        st = m.rs.status()
        assert st["gaps"] == 2 and st["gap_sec"] == 33.0 and m.asr.gaps == 2
    finally:
        m.built.close()


def test_overlapping_new_epoch_is_shifted_not_cut(tmp_path):
    """手機重新開始收音時估的位置比已經寫到的早（時鐘慢了）：整段往後挪，一個樣本都不剪掉，時間一路往前。"""
    m = start()
    try:
        a, b, c, d = tone(5.0), tone(3.0, freq=300), tone(1.0, freq=500), tone(1.0, freq=700)
        m.phone.audio(a)
        m.phone.interrupt(4 * SR, reason=1)                              # 和前面重疊 1 秒
        m.phone.mark("挪過的標記", s=4 * SR + 8000)                       # 聲音之前按的：這個 epoch 的位置一起挪
        m.phone.audio(b)
        m.phone.audio(c, s=6 * SR + 100)                                 # 同一個 epoch 裡又重疊（手機出錯）：也往後挪
        assert m.phone.pos == 7 * SR + 100
        m.phone.pause()                                                  # 第 9 秒（挪過之後）暫停
        m.phone.wait(0.3)
        m.phone.resume(7 * SR + 100 + int(0.3 * SR))                     # 手機估的繼續位置比暫停的位置早
        m.phone.audio(d)
        play(m)
        assert m.rs.shifts == {0: 0, 1: SR + (8 * SR - (6 * SR + 100 + SR)), 2: 9 * SR - (7 * SR + 100 + int(0.3 * SR))}
        e, ok = end(m)
        assert ok
        res = result(m)
        assert res["audio"] == [np.concatenate([a, b, c]).tobytes(), d.tobytes()]
        assert res["chunks"] == [(0.0, 9.0), (9.0, 10.0)]
        assert res["actions"] == [("mark", 5.5, {"note": "挪過的標記"}), ("pause", 9.0, {}),
                                  ("resume", 9.0, {"paused_sec": 0.0})]
        starts = [s[0] for s in res["segs"]]
        assert starts == sorted(starts)
        clock_ok(m)
        assert m.rs.status()["zero_filled_sec"] == 0 and m.rs.gaps == 0 and m.rs.tl == 10 * SR
    finally:
        m.built.close()


# ---- 暫停、★、離線補送 ----
def test_offline_backlog_with_pause_in_the_middle(tmp_path):
    """離線時照錄、照按：連上後照順序補送。暫停之前的聲音全部寫進去，暫停那一行和 ★ 都在樣本的時間。"""
    sent = []
    m = start(publish=sent.append)
    try:
        before = np.concatenate([pcm_of(SPEECH), pcm_of(SPEECH, seed=2)])[:20 * SR]
        after = pcm_of([(3.0, True), (2.0, False)], seed=3)
        m.phone.audio(before[:12 * SR])
        m.phone.mark("離線時按的", s=12 * SR - 400)
        m.phone.audio(before[12 * SR:])
        p = m.phone.pause()
        m.phone.mark("暫停中按的", s=25 * SR)
        m.phone.wait(10.0)
        r = m.phone.resume(30 * SR)
        m.phone.audio(after)
        at(m, 40.0)
        assert m.phone.flush(m.rs, limit=60) == 1 and m.rs.next_seq == m.phone.seq     # 54 筆一次送完
        assert m.rs.paused is False and m.rs.tl == 35 * SR
        e, ok = end(m)
        assert ok and p < r
        res = result(m)
        assert res["chunks"] == [(0.0, 20.0), (30.0, 35.0)]
        assert res["audio"] == [before.tobytes(), after.tobytes()]
        assert [s[:4] for s in res["segs"] if s[2] == "pause"] == [(20.0, 30.0, "pause", "paused")]
        assert res["actions"] == [("mark", 12.0, {"note": "離線時按的"}), ("pause", 20.0, {}),
                                  ("mark", 25.0, {"note": "暫停中按的"}), ("resume", 30.0, {"paused_sec": 10.0})]
        marks = [x for x in sent if x["type"] == "marks"]
        assert [x["t"] for x in marks[-1]["marks"]] == [12.0, 25.0] and marks[-1]["meeting_id"] == m.built.meeting_id
        clock_ok(m)
        assert m.asr.dropped == 0 and m.rs.status()["behind_sec"] == 0.0
    finally:
        m.built.close()


def test_marks_land_at_their_sample_time(tmp_path):
    m = start()
    try:
        m.phone.audio(tone(2.0))
        m.phone.mark("", s=1 * SR + 3200)                                # 沒有備註
        m.phone.mark("  第二個\n★  ", s=2 * SR)
        m.phone.pause()
        m.phone.mark("暫停中", s=int(3.33 * SR))
        m.phone.wait(2.0)
        m.phone.resume(5 * SR)                                           # 新 epoch 的第一筆之後、聲音之前按的
        m.phone.mark("剛恢復", s=5 * SR + 160)
        m.phone.audio(tone(1.0))
        play(m)
        e, ok = end(m)
        assert ok
        acts = result(m)["actions"]
        assert acts == [("mark", 1.2, {"note": ""}), ("mark", 2.0, {"note": "第二個 ★"}), ("pause", 2.0, {}),
                        ("mark", 3.3, {"note": "暫停中"}), ("resume", 5.0, {"paused_sec": 3.0}),
                        ("mark", 5.0, {"note": "剛恢復"})]
        clock_ok(m)
    finally:
        m.built.close()


def test_new_epoch_audio_while_paused_resumes_instead_of_dropping(tmp_path):
    """暫停之後，同一個 epoch 的聲音照協定丟掉（照樣確認）；手機重新開了麥克風（新的 epoch）卻沒送「繼續」，
    就在那筆的位置繼續，不丟掉新錄的聲音。"""
    m = start()
    try:
        a, late, b = tone(2.0), tone(0.5, freq=900), tone(1.5, freq=300)
        m.phone.audio(a)
        m.phone.pause()
        m.phone.audio(late)                                              # 暫停之後才送到的同一個 epoch
        m.phone.wait(3.0)
        m.phone.new_epoch(6 * SR)
        m.phone.audio(b)
        play(m)
        e, ok = end(m)
        assert ok
        res = result(m)
        assert res["audio"] == [a.tobytes(), b.tobytes()] and res["chunks"] == [(0.0, 2.0), (6.0, 7.5)]
        assert [s[:2] for s in res["segs"] if s[2] == "pause"] == [(2.0, 6.0)]
        assert m.asr.dropped == 1 and m.asr.dropped_sec == 0.5
        clock_ok(m)
    finally:
        m.built.close()


# ---- 結束 ----
def test_end_sets_done_only_after_the_audio_before_it_is_written(tmp_path):
    factory, gate, entered = blocking_segmenter()
    disk = Disk()
    m = start(fsync=disk, sync_sec=3600, seg=factory)
    try:
        pcm = pcm_of([(0.5, False), (2.5, True)])
        m.phone.audio(pcm)
        e = m.phone.end()
        at(m, 3.2)
        r = m.phone.post(m.rs)
        assert r["state"] == "ended" and r["next_seq"] == e + 1
        assert entered.wait(5)
        assert not m.room.done.wait(0.3)                                 # 前面的聲音還沒寫完
        w = m.asr.tracks["room"].writer
        assert w.written_k < 3 * SR
        gate.set()
        assert m.room.done.wait(10)
        assert w.written_k == 3 * SR and disk.upto == 3 * SR
        assert wait_until(lambda: m.rs.durable_seq == e)
        # 結束之後才送到的新紀錄：不收（409），手機留著
        m.phone.mark("太晚了")
        late = m.phone.post(m.rs)
        assert isinstance(late, rm.RoomError) and late.code == 409 and late.body["state"] == "late"
        assert late.body["durable_seq"] == e and m.rs.next_seq == e + 1
        assert finish_live(m.built)
        assert m.rs.info() == {"current": False, "meeting_id": m.built.meeting_id, "t0": 0.0, "s_now": 3.2 * SR,
                               "durable_seq": e, "next_seq": e + 1, "state": "ended"}
        again = m.rs.ingest(b"".join(x.data for x in m.phone.recs[:e + 1]))   # 已經寫進去的重送：照樣回確認
        assert again["durable_seq"] == e and again["state"] == "ended"
    finally:
        gate.set()
        m.built.close()


# ---- 超前 ----
def test_future_epoch_is_realigned_and_later_records_get_429(tmp_path):
    m = start()
    try:
        a = tone(4.0)
        m.phone.audio(a)
        play(m)
        at(m, 10.0)
        m.phone.interrupt(30 * SR, reason=1)                             # 手機以為現在是第 30 秒：比電腦快 20 秒
        b = tone(8.0, freq=300)
        m.phone.audio(b)
        m.phone.t = 10.0
        err = m.phone.post(m.rs)
        assert isinstance(err, rm.RoomError) and err.code == 429 and "比電腦快" in err.detail
        assert err.body["s_now"] == 10 * SR and err.body["t0"] == 0.0
        assert m.rs.shifts[1] == 10 * SR - 30 * SR                       # 新的 epoch 挪到現在
        assert err.body["next_seq"] == 20                                # 挪過之後超前 5 秒以上的先不收（第 9–19 筆收了）
        assert m.rs.tl == int(15.5 * SR) and m.rs.gaps == 1
        at(m, 14.0)
        assert m.phone.flush(m.rs) >= 1 and m.rs.next_seq == m.phone.seq
        e, ok = end(m)
        assert ok
        res = result(m)
        assert res["chunks"] == [(0.0, 4.0), (pytest.approx(10.0), pytest.approx(18.0))]
        assert res["audio"] == [a.tobytes(), b.tobytes()]
        assert [s[:2] + s[3:] for s in res["segs"] if s[2] == "pause"] == [
            (4.0, 10.0, "gap", "〔手機收音中斷 6 秒（切到背景或鎖定螢幕），這段沒有錄到〕")]
        clock_ok(m)
    finally:
        m.built.close()


# ---- 確認 ----
def test_acks_never_pass_fsynced_data(tmp_path):
    disk = Disk()
    m = start(fsync=disk, sync_sec=3600)          # 只在第一次寫入、換檔、結束、關檔時同步
    bad, seen = [], []
    ends: dict[int, int] = {}

    def check(seq, info):
        k = info["k"]["room"]   # 確認的那一筆處理完時寫到第幾個樣本（room_acked 記的就是它）
        seen.append((seq, k, disk.upto))
        if k > disk.upto or info["synced"]["room"] > disk.upto or ends.get(seq, 0) > disk.upto:
            bad.append((seq, k, disk.upto))
        if seq in ends and k != ends[seq]:
            bad.append(("k", seq, k, ends[seq]))
        written(seq, info)
        meta = rm.acked_of(m.built.store.meta()["room_acked"])
        if meta["seq"] != seq or meta["k"] != k or meta["k"] > disk.upto:
            bad.append(("meta", meta))

    written, m.room.written = m.room.written, check
    real, order = m.room.store, []

    def set_meta(key, value):   # room_acked 先寫進硬碟，durable_seq 才給手機
        order.append((key, value["seq"] if key == "room_acked" else None, m.rs.durable_seq))
        real.set_meta(key, value)

    m.room.store = types.SimpleNamespace(set_meta=set_meta)
    try:
        k = 0
        for i, n in enumerate([8000] * 6):
            s = m.phone.audio(tone(0.5, start=k))[0]
            k += n
            ends[s] = k
        z = m.phone.interrupt(4 * SR, reason=1)                            # 1 秒的缺口：補 16000 個零
        ends[z] = k
        for _ in range(2):
            s = m.phone.audio(tone(0.5, start=k))[0]
            k += 8000
            ends[s] = k + SR
        p = m.phone.pause()
        ends[p] = k + SR
        play(m)
        for r in m.phone.replies:
            assert r["durable_seq"] == -1 or ends[r["durable_seq"]] <= disk.upto
        assert wait_until(lambda: m.rs.durable_seq == p)                   # 暫停換檔前一定同步
        e, ok = end(m)
        assert ok and bad == [] and [s for s, _, _ in seen] == sorted({s for s, _, _ in seen})
        assert m.rs.durable_seq == e and seen[-1][1] == 5 * SR
        meta = rm.acked_of(m.built.store.meta()["room_acked"])
        assert meta == {"seq": e, "epoch": 1, "shift": 0, "tl": 5 * SR, "s": 5 * SR, "paused": True, "ended": True,
                        "k": 5 * SR, "t0": 0.0}   # ended：補傳時「結束」之後的新紀錄照樣不收（test_room_late.py）
        assert rm.acked_of("7") == {"seq": 7} and rm.acked_of(None) is None
        assert order and all(k == "room_acked" and seq > durable for k, seq, durable in order)
    finally:
        m.built.close()


def test_frozen_acks_keep_recording_without_piling_up_snapshots(tmp_path):
    disk = Disk(fail_at=3)                                               # 第三次 fsync 失敗：這場不再確認
    m = start(fsync=disk)
    try:
        m.phone.audio(tone(3.0))
        play(m)
        assert wait_until(lambda: m.asr.ack_frozen)
        frozen = m.rs.durable_seq
        m.phone.audio(tone(2.0, freq=300))
        play(m, frm=3.0)
        st = m.rs.status()
        assert st["acks_frozen"] is True and m.rs.durable_seq == frozen and len(m.rs.snaps) == 0
        assert m.phone.replies[-1]["durable_seq"] == frozen and m.phone.replies[-1]["next_seq"] == 10
        m.phone.end()
        m.phone.flush(m.rs)
        assert m.room.done.wait(10)
        assert finish_live(m.built) and sum(len(x) for _, x in chunks_of(m.built)) == 5 * SR   # 聲音照樣寫進去
    finally:
        m.built.close()


def test_stream_outlives_the_meeting(tmp_path):
    """會議收掉之後（LiveASR 已經不在）：串流留著，已經寫進去的重送照樣回確認，新的不收（409，手機留著）。"""
    import gc
    m = start()
    m.phone.audio(tone(1.0))
    play(m)
    e, ok = end(m)
    assert ok
    m.built.close()
    rs, phone = m.rs, m.phone
    del m
    gc.collect()
    assert rs.live_asr() is None
    r = rs.ingest(b"".join(x.data for x in phone.recs))
    assert r["durable_seq"] == e and r["state"] == "ended" and rs.dup_records == e + 1
    phone.mark("之後才按的")
    late = phone.post(rs)
    assert late.code == 409 and late.body["state"] == "late" and rs.next_seq == e + 1
    assert rs.status()["acks_frozen"] is False and rs.status()["state"] == "ended"


# ---- 格式 ----
def test_malformed_bodies_are_400_and_change_nothing(tmp_path):
    m = start()
    try:
        m.phone.audio(tone(1.0))
        good = b"".join(r.data for r in m.phone.recs)
        vecs = [v for v in room_vectors.vectors() if not v["valid"]]
        assert len(vecs) >= 10
        at(m, 1.1)
        for v in vecs:
            with pytest.raises(rm.RoomError) as e:
                m.rs.ingest(good + bytes.fromhex(v["hex"]))                  # 前面合法的也不做
            assert e.value.code == 400, v["error"]
            assert m.rs.next_seq == 0 and m.asr.q.qsize() == 0 and m.rs.dup_records == 0
        for cut in (1, 23, 24 + 100):
            with pytest.raises(rm.RoomError) as e:
                m.rs.ingest(good[:-cut] if cut < 24 + 100 else good + good[:cut])
            assert e.value.code == 400
        with pytest.raises(rm.RoomError) as e:
            m.rs.ingest(b"\0" * (rm.MAX_BODY + 1))
        assert e.value.code == 413 and m.rs.next_seq == 0
        empty = m.rs.ingest(b"")                                             # 空的請求：拿指令、讓電腦知道連得上
        assert empty == {"durable_seq": -1, "next_seq": 0, "need_from": None, "state": "live", "cmd": None,
                         "s_now": int(1.1 * SR), "t0": 0.0}
        assert m.rs.ingest(good)["next_seq"] == 2
        for bad_id in ("", "short", "A" * 23, "A" * 21 + "+", "A" * 21 + "=", None, 5):
            with pytest.raises(rm.RoomError) as e:
                rm.stream_key(bad_id)
            assert e.value.code == 400
        with pytest.raises(rm.RoomError) as e:
            rm.RoomStream("k", codec=1)
        assert e.value.code == 400
        e2, ok = end(m)
        assert ok
    finally:
        m.built.close()


def test_room_vectors_round_trip_through_parse_body():
    path = room_vectors.OUT
    assert path.read_text(encoding="utf-8") == room_vectors.dumps()    # 檔案和產生的程式一致（改了協定要重新產生）
    vecs = json.loads(path.read_text(encoding="utf-8"))
    types_seen = set()
    for v in vecs:
        f, raw, data = v["fields"], base64.b64decode(v["payload_b64"]), bytes.fromhex(v["hex"])
        assert data == rm.pack_raw(magic=f["magic"].encode(), ver=f["ver"], type=f["type"], seq=f["seq"],
                                   epoch=f["epoch"], s=f["s"], n=f["n"], codec=f["codec"], reason=f["reason"],
                                   reserved=f["reserved"], payload=raw)
        if not v["valid"]:
            with pytest.raises(rm.RoomError) as e:
                rm.parse_body(data)
            assert e.value.code == 400
            continue
        (r,) = rm.parse_body(data)
        assert (r.type, r.seq, r.epoch, r.s, r.n, r.reason, r.payload) == (
            f["type"], f["seq"], f["epoch"], f["s"], f["n"], f["reason"], raw)
        assert rm.pack_record(r.type, r.seq, r.epoch, r.s, r.payload, reason=r.reason) == data
        types_seen.add(r.type)
    assert types_seen == set(range(1, 8))
    valid = [v for v in vecs if v["valid"]]
    assert max(v["fields"]["seq"] for v in valid) == 2 ** 32 - 1 and max(v["fields"]["s"] for v in valid) == 2 ** 32 - 1
    assert any(v["fields"]["type"] == 1 and v["fields"]["n"] == 8000 for v in valid)
    assert any(v["fields"]["type"] == 4 and v["fields"]["n"] == 0 for v in valid)
    assert any(v["fields"]["type"] == 4 and "數量".encode().hex() in v["hex"] for v in valid)
    assert any(v["fields"]["type"] == 6 and v["fields"]["n"] == 4000 for v in valid)
    whole = b"".join(bytes.fromhex(v["hex"]) for v in valid)                # 全部串成一個請求也照樣解析
    assert [r.seq for r in rm.parse_body(whole)] == [v["fields"]["seq"] for v in valid]
    with pytest.raises(ValueError):
        rm.pack_record(rm.PAUSE, 0, 0, 0, reason=1)
    with pytest.raises(ValueError):
        rm.pack_record(rm.AUDIO, 0, 0, 2 ** 32, np.zeros(1, np.int16))


# ---- 狀態、給手機的指令 ----
def test_status_link_and_commands_from_the_pc(tmp_path):
    factory, gate, entered = blocking_segmenter()
    m = start(seg=factory)
    try:
        assert m.rs.status()["link"] == "ok" and m.rs.connected()
        m.mono.t = 3.5
        assert m.rs.status()["link"] == "slow"
        m.phone.audio(tone(1.0))
        play(m)
        assert entered.wait(5)                                              # 收音執行緒卡在第一筆
        cid = m.rs.set_cmd("pause")
        with pytest.raises(ValueError):
            m.rs.set_cmd("jump")
        assert m.rs.status()["pending_cmd"]["text"] == "等手機暫停"
        r = m.rs.ingest(b"")
        assert r["cmd"] == {"id": cid, "kind": "pause"}                     # 手機回報收到之前，每個回應都帶著
        assert m.rs.ingest(b"")["cmd"] == r["cmd"]
        assert m.rs.wait_cmd(cid, 0.05) == "waiting"
        m.phone.pause()
        m.phone.status({"state": "paused", "unsent_sec": 0.5, "device": "iPhone 麥克風", "level_db": -40.5,
                        "wake_lock": True, "idb_ok": False, "cmd_ack": [cid], "extra": "不收", "level": float("nan")})
        r = m.phone.post(m.rs)
        assert r["cmd"] is None and r["state"] == "paused"
        assert m.rs.wait_cmd(cid, 1) == "received"
        st = m.rs.status()
        assert st["pending_cmd"]["text"] == "已暫停（補傳中）" and st["pending_cmd"]["state"] == "received"
        assert (st["phone_state"], st["phone_unsent_sec"], st["device"], st["level_db"], st["wake_lock"], st["idb_ok"]) == (
            "paused", 0.5, "iPhone 麥克風", -40.5, True, False)
        assert "extra" not in m.rs.phone
        gate.set()
        assert wait_until(lambda: m.rs.status()["pending_cmd"] is None)    # 那筆暫停寫進去了
        assert m.rs.cmd_state(cid) == "done"
        # 繼續：手機要使用者點一下
        c2 = m.rs.set_cmd("resume")
        m.phone.status({"state": "needs_tap", "cmd_ack": [cid, c2]})
        m.phone.post(m.rs)
        assert m.rs.status()["pending_cmd"]["text"] == "等手機按繼續收音"
        m.phone.wait(1.0)
        m.phone.resume(2 * SR)
        m.phone.audio(tone(0.5))
        at(m, m.phone.t + 0.1)
        m.phone.post(m.rs)
        assert wait_until(lambda: m.rs.status()["pending_cmd"] is None)
        assert m.rs.cmd_state(c2) == "done" and m.rs.cmd_state(cid) == "done" and m.rs.cmd_state("c99") == "unknown"
        # 新的取代舊的；狀態不是 JSON 物件：不收，照樣確認
        c3, c4 = m.rs.set_cmd("pause"), m.rs.set_cmd("stop")
        assert m.rs.cmd_state(c3) == "replaced" and m.rs.ingest(b"")["cmd"]["kind"] == "stop"
        m.phone._add(rm.STATUS, m.phone.pos, b"not json")
        m.phone._add(rm.STATUS, m.phone.pos, b"[1, 2]")
        m.phone.post(m.rs)
        assert m.rs.status()["pending_cmd"]["text"] == "等手機送完錄音"
        m.phone.status({"cmd_ack": c4})
        e, ok = end(m)
        assert ok and m.rs.cmd_state(c4) == "done" and m.rs.status()["pending_cmd"] is None
        m.mono.t = m.mono.t + 10.5
        st = m.rs.status()
        assert st["link"] == "lost" and st["state"] == "ended" and st["acks_frozen"] is False
        rs = m.asr.status()["remote"]
        assert rs["label"] == "iPhone" and rs["capture"]["durable_seq"] == e
    finally:
        gate.set()
        m.built.close()


def test_registry_start_info_and_room_set_interface(tmp_path):
    reg = rm.RoomStreams()
    sid = new_stream_id()
    rs = reg.create(sid, label="  我的\niPad  ", agc=True)
    assert reg.find(sid) is rs and rs.key == rm.stream_key(sid) and rs.label == "我的 iPad"
    with pytest.raises(rm.RoomError) as e:
        reg.create(sid)
    assert e.value.code == 409
    assert reg.find(new_stream_id()) is None
    with pytest.raises(rm.RoomError) as e:
        rs.ingest(b"")
    assert e.value.code == 409                                              # 還沒開始收音
    reg.remove(rs)
    assert reg.find(sid) is None
    room = rm.RoomSet(rm.RoomStream("k"))
    assert (room.stream, room.watch, room.sources, room.names) == (True, False, ("room",), {"room": "手機收音"})
    assert room.resume(None, None) == {"room": (SR, 1)} and room.pause() is None
    now = Now()
    now.t = 2.5
    m = start(now=now)
    try:
        assert m.rs.start_info() == {"meeting_id": m.built.meeting_id, "t0": 2.5, "s_now": 0}
        at(m, 4.0)
        assert m.rs.start_info()["s_now"] == int(1.5 * SR)                  # 重送開始會議：回同一場和現在的位置
        assert m.rs.info() == {"current": True, "meeting_id": m.built.meeting_id, "t0": 2.5, "s_now": int(1.5 * SR),
                               "durable_seq": -1, "next_seq": 0, "state": "live"}
        e, ok = end(m)
        assert ok and m.rs.info()["current"] is False
    finally:
        m.built.close()
