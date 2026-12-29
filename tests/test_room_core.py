"""手機收音的核心：收音執行緒照順序做串流的紀錄、時間用樣本位置、寫進硬碟才確認序號。

不碰真的手機、網路、麥克風、辨識模型：假的音源（照 RoomSet 的介面）接真的 LiveASR、切句器和暫存音檔，
假手機照協定的順序送紀錄（序號連續、聲音照樣本位置）。
"""
import json
import sqlite3
import threading
import time

import numpy as np
import pytest

from meeting_tool import capture
from meeting_tool import store as st
from meeting_tool.analyzer import FakeLLM
from meeting_tool.build import build_live, finish_live
from meeting_tool.capture import SR, ChunkWriter, StreamClock
from meeting_tool.live import ACK, END, GAP, MARK_AT, PAUSE_AT, RESUME_AT, ROOM_FAILED, LiveASR, recover, span_text
from meeting_tool.segmenter import Segmenter

from test_live import EnergyVAD, FakeRecognizer, data_dir, make_audio, seg_factory, write_wav  # noqa: F401

BLOCK = SR // 2   # 手機每 0.5 秒一筆


def wait_until(cond, sec=20):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


def pcm_of(pattern, seed=0):
    return (make_audio(pattern, seed) * 32767).astype(np.int16)


class Now:
    """會議時間由測試決定（手機收音的時間都由樣本位置算，不看現在幾點）。"""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class FakeRoom:
    """照 room.RoomSet 的介面：stream、attach、open、close、written、status、done。"""
    stream = True
    watch = False
    sources = ("room",)
    names = {"room": "假手機"}

    def __init__(self):
        self.done = threading.Event()
        self.asr = None
        self.acks: list[tuple[int, dict]] = []
        self.closed = False
        self.check = None   # 每次確認時呼叫（seq, info）

    def attach(self, asr):
        self.asr = asr

    def open(self, on_data, now):
        return {"room": (SR, 1)}

    def close(self):
        self.closed = True

    def written(self, seq, info):
        if self.check is not None:
            self.check(seq, info)
        self.acks.append((seq, info))

    def status(self):
        return {"link": "ok"}


class Phone:
    """假手機：每筆紀錄的序號連續；聲音交給 LiveASR 的時間是這筆最後一個樣本的位置 (s + n) / 16000。
    ends[seq] 是這筆處理完時這一路寫到第幾個樣本（沒有被丟掉的聲音都算）。"""

    def __init__(self, room):
        self.room, self.seq, self.k = room, 0, 0
        self.ends: dict[int, int] = {}

    def audio(self, pcm, s):
        for i in range(0, len(pcm), BLOCK):
            part = pcm[i:i + BLOCK]
            self.room.asr.feed("room", part.tobytes(), (s + i + len(part)) / SR, self.seq)
            self.k += len(part)
            self.ends[self.seq] = self.k
            self.seq += 1
        return self.seq - 1

    def cmd(self, kind, payload=None):
        self.room.asr.command(kind, payload, self.seq)
        self.ends[self.seq] = self.k
        self.seq += 1
        return self.seq - 1


class Disk:
    """假的 fsync：記下每次同步時這一路寫到第幾個樣本。"""

    def __init__(self, fail_at=None):
        self.calls, self.upto, self.asr, self.fail_at = 0, 0, None, fail_at

    def __call__(self, fd):
        self.calls += 1
        if self.calls == self.fail_at:
            raise OSError("硬碟寫不進去")
        self.upto = self.asr.tracks["room"].writer.written_k


def start_room(*, fsync=None, sync_sec=0.0, seg=seg_factory, llm=None, publish=None):
    room = FakeRoom()
    kw = {} if fsync is None else {"fsync": fsync}
    built = build_live(devices=room, recognize=FakeRecognizer(), now=Now(), title="手機", llm=llm, publish=publish,
                       segmenter_factory=seg, sync_sec=sync_sec, **kw)
    if isinstance(fsync, Disk):
        fsync.asr = built.runner.asr
    built.runner.start()
    return built, room, Phone(room)


def blocking_segmenter():
    """第一次切句時卡住，等測試放行：模擬收音執行緒很忙。"""
    gate, entered = threading.Event(), threading.Event()

    class Slow(Segmenter):
        first = True

        def feed(self, audio):
            if Slow.first:
                Slow.first = False
                entered.set()
                gate.wait(20)
            return super().feed(audio)

    return (lambda: Slow(vad=EnergyVAD())), gate, entered


def chunks_of(built):
    folder = st.meeting_db(built.meeting_id).parent
    return [(c, capture.read_chunk(folder / c["path"])) for c in built.store.audio_chunks()]


class FakeScreen:
    def __init__(self):
        self.calls = []

    def hold(self, why):
        self.calls.append(("hold", why))

    def release(self, why):
        self.calls.append(("release", why))

    def stop(self, why="stop"):
        self.calls.append(("stop", why))


# ---- 暫停、★、繼續：照順序、時間用紀錄帶的 ----
def test_room_pause_mark_resume_run_in_order_at_the_record_times(tmp_path):
    sent = []
    built, room, phone = start_room(fsync=None, sync_sec=1.0, publish=sent.append)   # 真的 os.fsync（暫存資料夾）
    runner, asr = built.runner, built.runner.asr
    screen = runner.screen = FakeScreen()
    try:
        before = pcm_of([(1.0, False), (3.0, True), (1.0, False), (7.0, True)])        # 12 秒，講到一半暫停
        after = pcm_of([(3.0, True), (1.0, False), (4.0, True), (2.0, False)], seed=1)  # 第 20 秒繼續
        phone.audio(before, 0)
        p = phone.cmd(PAUSE_AT, 12.0)
        late = phone.audio(pcm_of([(0.5, True)], seed=2), 12 * SR)   # 暫停之後才送到的：丟掉，但照樣確認
        m = phone.cmd(MARK_AT, (15.04, "  暫停中\n也可以 標記 "))
        r = phone.cmd(RESUME_AT, 20.0)
        phone.audio(after, 20 * SR)
        end = phone.cmd(END)
        assert room.done.wait(10)
        assert wait_until(lambda: asr.durable_seq == end)
        assert p < late < m < r < end and [s for s, _ in room.acks] == sorted(s for s, _ in room.acks)
        assert asr.dropped == 1 and asr.dropped_sec == 0.5 and late in [s for s, _ in room.acks]   # 丟掉的也確認
        assert screen.calls == [("hold", "pause"), ("release", "pause")]
        assert any(x["type"] == "status" and x["status"]["paused"] and x["status"]["paused_at"] == 12.0 for x in sent)
        marks = [x for x in sent if x["type"] == "marks"]
        assert marks and marks[-1]["meeting_id"] == built.meeting_id
        assert marks[-1]["marks"] == [{"id": marks[-1]["marks"][0]["id"], "n": 1, "t": 15.0, "note": "暫停中 也可以 標記"}]
        assert finish_live(built)
        segs = built.store.segments()
        pauses = [s for s in segs if s["kind"] == "pause"]
        assert [(x["t_start"], x["t_end"], x["text"], x["cut_reason"], x["source"]) for x in pauses] == [
            (12.0, 20.0, "〔暫停 8 秒，這段時間沒有收音〕", "paused", "room")]
        said = [s for s in segs if s["kind"] == "final"]
        assert len(said) == 4 and all(s["source"] == "room" for s in said)
        assert all(s["t_end"] <= 12.0 or s["t_start"] >= 20.0 for s in said)       # 沒有一句橫跨暫停
        assert [s["t_end"] for s in said].count(12.0) == 1                           # 講到一半的話停在暫停的位置
        assert said[2]["t_start"] == pytest.approx(20.0, abs=0.05)
        acts = [(a["kind"], a["t"], a["payload"]) for a in built.store.actions()]
        assert acts == [("pause", 12.0, {}), ("mark", 15.0, {"note": "暫停中 也可以 標記"}),
                        ("resume", 20.0, {"paused_sec": 8.0})]
        cs = chunks_of(built)
        assert [(c["t_start"], c["t_end"]) for c, _ in cs] == [(0.0, 12.0), (20.0, 30.0)]   # 暫停的那一段沒有錄、沒有補零
        assert np.array_equal(np.concatenate([x for _, x in cs]), np.concatenate([before, after]))
        clock = asr.tracks["room"].clock
        assert clock.padded_sec == 0 and clock.pads == 0 and clock.resets == 0
        meta = built.store.meta()
        # 音源有 written() 時只有音源記 meta room_acked（連同時間軸一次寫完）：LiveASR 不先寫只有序號的
        assert "room_acked" not in meta and room.acks[-1][0] == end and meta["asr_complete"] == "1"
        assert built.store.synchronous == "FULL"
        assert built.store._call(lambda c: c.execute("PRAGMA synchronous").fetchone()[0]) == 2
    finally:
        built.close()


def test_busy_capture_thread_never_cancels_a_room_pause(tmp_path, monkeypatch):
    """電腦按暫停時，收音執行緒忙超過 COMMAND_WAIT 就取消；手機的暫停只排進佇列，晚一點照樣做、時間照紀錄。"""
    monkeypatch.setattr(LiveASR, "COMMAND_WAIT", 0.2)
    factory, gate, entered = blocking_segmenter()
    built, room, phone = start_room(fsync=Disk(), seg=factory)
    asr = built.runner.asr
    try:
        phone.audio(pcm_of([(0.5, False), (2.5, True)]), 0)
        assert entered.wait(5)
        t = time.perf_counter()
        p = phone.cmd(PAUSE_AT, 3.0)
        assert time.perf_counter() - t < 0.1                    # 不等收音執行緒
        time.sleep(0.5)                                         # 比 COMMAND_WAIT 久
        assert asr.paused_at is None and asr.durable_seq < p
        gate.set()
        assert wait_until(lambda: asr.durable_seq == p)
        assert asr.paused_at == 3.0
        phone.cmd(RESUME_AT, 7.5)
        phone.audio(pcm_of([(2.0, True), (1.0, False)], seed=3), int(7.5 * SR))
        phone.cmd(END)
        assert room.done.wait(10)
        assert finish_live(built)
        marks = [(s["t_start"], s["t_end"]) for s in built.store.segments() if s["kind"] == "pause"]
        assert marks == [(3.0, 7.5)]
        clock = asr.tracks["room"].clock
        assert clock.padded_sec == 0 and clock.resets == 0 and asr.status()["padded_sec"] == {"room": 0.0}
    finally:
        gate.set()
        built.close()


def test_pc_pause_and_resume_are_refused_for_room_meetings(tmp_path):
    built, room, phone = start_room(fsync=Disk())
    screen = built.runner.screen = FakeScreen()
    try:
        with pytest.raises(RuntimeError, match="手機"):
            built.runner.pause()
        assert screen.calls == []                                   # 畫面沒有先停住再放開
        with pytest.raises(RuntimeError, match="手機"):
            built.runner.asr.pause()
        with pytest.raises(RuntimeError, match="手機"):
            built.runner.asr.resume()
        with pytest.raises(ValueError):
            built.runner.asr.command("jump")
        assert built.runner.asr.paused_at is None and built.runner.asr.q.empty()
    finally:
        finish_live(built)
        built.close()


# ---- 中斷：換新檔、逐字稿一行、補做辨識在那裡分開 ----
def test_gap_rolls_the_chunk_leaves_a_line_and_recovery_splits_there(tmp_path):
    built, room, phone = start_room(fsync=Disk(), sync_sec=3600, llm=FakeLLM())   # 只在換檔、結束時同步
    asr = built.runner.asr
    try:
        phone.audio(pcm_of([(1.0, False), (5.4, True)]), 0)                         # 講到第 6.4 秒還在講
        g = phone.cmd(GAP, (6.4, 9.6, "來電"))
        assert wait_until(lambda: asr.durable_seq == g)                             # 缺口就換檔：前面的已經在硬碟上
        assert [(c["t_start"], c["t_end"]) for c in built.store.audio_chunks()] == [(0.0, 6.4)]
        phone.audio(pcm_of([(4.0, True), (1.5, False)], seed=4), int(9.6 * SR))     # 第 9.6 秒接著講
        phone.cmd(END)
        assert room.done.wait(10)
        assert finish_live(built)
        segs = built.store.segments()
        gaps = [s for s in segs if s["kind"] == "pause"]
        assert [(x["t_start"], x["t_end"], x["cut_reason"], x["text"]) for x in gaps] == [
            (6.4, 9.6, "gap", f"〔手機收音中斷 {span_text(3.2)}（來電），這段沒有錄到〕")]
        assert gaps[0]["text"] == "〔手機收音中斷 3 秒（來電），這段沒有錄到〕"
        said = [(s["t_start"], s["t_end"]) for s in segs if s["kind"] == "final"]
        assert len(said) == 2 and said[0][1] == 6.4 and said[1][0] == pytest.approx(9.6, abs=0.05)   # 不接成一句
        cs = chunks_of(built)
        assert [(c["t_start"], c["t_end"]) for c, _ in cs] == [(0.0, 6.4), (pytest.approx(9.6), pytest.approx(15.1))]
        assert asr.gaps == 1 and asr.gap_sec == pytest.approx(3.2) and asr.tracks["room"].clock.padded_sec == 0
        assert asr.durable_seq > g
        # 那一行不是講的話：不分析（和暫停的那一行一樣）
        sent_ids = {x["seg_id"] for c in built.store.llm_calls(with_io=True) for x in json.loads(c["input"])["segments"]}
        assert gaps[0]["seg_id"] not in sent_ids and sent_ids
        assert all(i["source_seg"] != gaps[0]["seg_id"] for i in built.store.items())
        mid = built.meeting_id
    finally:
        built.close()
    con = sqlite3.connect(st.meeting_db(mid))   # 模擬當掉：講的話都沒存
    con.execute("DELETE FROM segments WHERE kind = 'final'")
    con.execute("UPDATE audio_chunks SET transcribed = 0")
    con.commit()
    con.close()
    s = st.Store(st.meeting_db(mid))
    try:
        res = recover(s, st.meeting_db(mid).parent, FakeRecognizer(), segmenter_factory=seg_factory)
        got = [(x["t_start"], x["t_end"]) for x in s.segments() if x["kind"] == "recovered"]
        assert res["added"] == 2 and len(got) == 2
        assert got[0][1] == pytest.approx(6.4, abs=0.001) and got[1][0] == pytest.approx(9.6, abs=0.05)   # 不跨過缺口
    finally:
        s.close()


# ---- 結束：前面的都處理完才算 ----
def test_end_sets_done_only_after_the_audio_before_it_is_written(tmp_path):
    factory, gate, entered = blocking_segmenter()
    disk = Disk()
    built, room, phone = start_room(fsync=disk, sync_sec=3600, seg=factory)
    asr = built.runner.asr
    seen = {}

    class Probe(threading.Event):
        def set(self):
            w = asr.tracks["room"].writer
            seen.update(written=w.written_k, synced=w.synced_k, disk=disk.upto)
            super().set()

    room.done = Probe()
    try:
        last = phone.audio(pcm_of([(0.5, False), (2.5, True)]), 0)
        end = phone.cmd(END)
        assert entered.wait(5)
        time.sleep(0.2)
        assert not room.done.is_set()                            # 前面的聲音還沒寫完
        gate.set()
        assert room.done.wait(10)
        assert seen == {"written": 3 * SR, "synced": 3 * SR, "disk": 3 * SR}   # 寫完、也已經同步，才算結束
        assert wait_until(lambda: asr.durable_seq == end) and last < end
    finally:
        gate.set()
        finish_live(built)
        built.close()


# ---- 確認：只確認到已經 fsync 的樣本 ----
def test_acks_never_run_ahead_of_fsynced_samples(tmp_path):
    disk = Disk()
    built, room, phone = start_room(fsync=disk, sync_sec=3600)   # 只在第一次寫入、關檔和結束時同步
    asr = built.runner.asr
    bad = []
    room.check = lambda seq, info: bad.extend(
        x for x in [(seq, phone.ends[seq], disk.upto, info["k"])] if phone.ends[seq] > disk.upto
        or info["synced"]["room"] > disk.upto or info["k"] != {"room": phone.ends[seq]})   # k 是那一筆處理完時的位置
    try:
        phone.audio(pcm_of([(1.0, False), (4.0, True)]), 0)       # 10 筆
        a = phone.cmd(ACK)                                         # 手機狀態這類：只確認序號
        assert wait_until(lambda: asr.q.empty() and len(asr.acks) == 10)
        assert asr.durable_seq == 0 and disk.calls == 1            # 只有第一筆已經在硬碟上
        p = phone.cmd(PAUSE_AT, 5.0)                               # 換檔前一定同步
        assert wait_until(lambda: asr.durable_seq == p) and disk.calls == 2 and a < p
        m = phone.cmd(MARK_AT, (6.0, ""))                          # 暫停中：沒有新的聲音，存進資料庫就確認
        assert wait_until(lambda: asr.durable_seq == m)
        r = phone.cmd(RESUME_AT, 8.0)
        phone.audio(pcm_of([(2.0, True)], seed=5), 8 * SR)
        assert wait_until(lambda: asr.q.empty() and len(asr.acks) == 4)
        assert asr.durable_seq == r                                 # 新檔還沒同步：後面的聲音不確認
        end = phone.cmd(END)
        assert wait_until(lambda: asr.durable_seq == end)
        assert room.acks[-1][0] == end and "room_acked" not in built.store.meta()
        assert finish_live(built)
        assert bad == [] and [s for s, _ in room.acks] == sorted({s for s, _ in room.acks})
        assert disk.calls == 4                                     # 第一次寫入、暫停換檔、結束、最後關檔
    finally:
        built.close()


def test_failure_freezes_acks_but_keeps_recording(tmp_path):
    disk = Disk(fail_at=3)                                         # 第三次 fsync 失敗
    events = []
    built, room, phone = start_room(fsync=disk)
    asr = built.runner.asr
    asr.on_event = lambda kind, msg: events.append((kind, msg))
    try:
        phone.audio(pcm_of([(1.0, False), (4.0, True)]), 0)       # 10 筆，每筆都同步
        phone.cmd(MARK_AT, (5.0, "失敗之後的標記"))
        end = phone.cmd(END)
        assert room.done.wait(10)
        assert finish_live(built)
        assert asr.ack_frozen and asr.durable_seq == 1 and [s for s, _ in room.acks] == [0, 1]
        assert events == [("error", ROOM_FAILED)]                  # 只提醒一次
        assert "room_acked" not in built.store.meta()
        assert end > 1 and asr.status()["remote"]["capture"]["ack_frozen"] is True
        assert sum(len(x) for _, x in chunks_of(built)) == 5 * SR   # 聲音照樣寫進去、辨識
        assert [a["payload"]["note"] for a in built.store.actions() if a["kind"] == "mark"] == ["失敗之後的標記"]
    finally:
        built.close()


def test_a_malformed_command_freezes_acks(tmp_path):
    built, room, phone = start_room(fsync=Disk())
    asr = built.runner.asr
    try:
        phone.audio(pcm_of([(1.0, True)]), 0)
        phone.cmd(MARK_AT, None)                                    # 處理時丟例外
        end = phone.cmd(END)
        assert room.done.wait(10)
        assert asr.ack_frozen and asr.durable_seq == 1 and end == 3
    finally:
        finish_live(built)
        built.close()


# ---- 結束時等收音佇列處理完 ----
def test_stop_waits_for_the_whole_capture_queue(tmp_path):
    """按停止時收音執行緒還卡著：佇列裡的聲音、暫停、★、繼續都在停止之後照順序處理完，收尾由收音執行緒自己做。"""
    factory, gate, entered = blocking_segmenter()
    built, room, phone = start_room(fsync=Disk(), seg=factory)
    asr = built.runner.asr
    try:
        phone.audio(pcm_of([(0.5, False), (3.5, True)]), 0)
        phone.cmd(PAUSE_AT, 4.0)
        phone.cmd(MARK_AT, (5.0, "停止前按的"))
        phone.cmd(RESUME_AT, 6.0)
        last = phone.audio(pcm_of([(2.0, True), (1.0, False)], seed=6), 6 * SR)
        assert entered.wait(5)
        res = {}
        th = threading.Thread(target=lambda: res.update(ok=finish_live(built)))
        th.start()
        assert wait_until(lambda: asr.stopping.is_set())
        time.sleep(0.2)
        gate.set()
        th.join(30)
        assert res["ok"] is True and room.closed
        assert asr.durable_seq == last and asr.q.empty()
        assert [(s["t_start"], s["t_end"]) for s in built.store.segments() if s["kind"] == "pause"] == [(4.0, 6.0)]
        assert [a["kind"] for a in built.store.actions()] == ["pause", "mark", "resume"]
        cs = chunks_of(built)
        assert [(c["t_start"], c["t_end"]) for c, _ in cs] == [(0.0, 4.0), (6.0, 9.0)]
        assert all(c["transcribed"] for c, _ in cs) and sum(len(x) for _, x in cs) == 7 * SR
    finally:
        gate.set()
        built.close()


def test_stop_gives_up_on_a_stuck_queue_and_never_acks_the_rest(tmp_path):
    factory, gate, entered = blocking_segmenter()
    built, room, phone = start_room(fsync=Disk(), seg=factory)
    runner, asr = built.runner, built.runner.asr
    events = []
    asr.on_event = lambda kind, msg: events.append((kind, msg))
    try:
        last = phone.audio(pcm_of([(0.5, False), (4.5, True)]), 0)   # 10 筆，第一筆就卡住
        assert entered.wait(5)
        threading.Thread(target=lambda: asr.give_up.wait(10) and gate.set(), daemon=True).start()
        waited = []
        assert asr.stop(drain_timeout=2, progress=lambda: waited.append(1)) is False
        assert waited == [1, 1]                                      # 等的時候每秒回報一次
        assert asr.durable_seq == 0 and last == 9 and asr.q.qsize() == 9   # 沒處理的不確認
        assert [s for s, _ in room.acks] == [0]
        assert [k for k, _ in events] == ["error"] and "9 筆" in events[0][1]
        assert sum(len(x) for _, x in chunks_of(built)) == BLOCK
    finally:
        gate.set()
        runner.stop_ev.set()
        runner.thread.join(5)
        runner.status_thread.join(5)
        built.close()


# ---- 狀態 ----
def test_status_has_remote_only_for_sources_with_status(tmp_path):
    built, room, phone = start_room(fsync=Disk())
    try:
        rs = built.runner.asr.status()["remote"]
        assert rs == {"link": "ok", "capture": {"durable_seq": -1, "ack_frozen": False, "queue": 0, "dropped": 0,
                                                "dropped_sec": 0.0, "gaps": 0, "gap_sec": 0.0}}
    finally:
        finish_live(built)
        built.close()
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio([(1.0, False)]))
    pc = build_live(devices=capture.FileSet({"sys": wav}), recognize=FakeRecognizer(), now=Now(),
                    segmenter_factory=seg_factory)   # 不開始：只看狀態的欄位
    try:
        assert set(pc.runner.asr.status()) == {"asr_lag", "asr_queue", "asr_skip_offer", "asr_filtered", "asr_error",
                                               "paused", "paused_at", "devices", "device_reopens", "padded_sec",
                                               "clock_resets"}
        assert pc.store.synchronous == "NORMAL"                     # 電腦收音的會議照舊
        assert pc.store._call(lambda c: c.execute("PRAGMA synchronous").fetchone()[0]) == 1
        assert not pc.runner.asr.stream
    finally:
        pc.runner.asr.filter_log.close()
        pc.close()


# ---- 暫存音檔 ----
def test_chunk_writer_never_overwrites(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        (tmp_path / "audio").mkdir()
        (tmp_path / "audio" / "room_0000.pcm").write_bytes(b"old")
        w = ChunkWriter(s, tmp_path / "audio", "room", StreamClock("room"))
        with pytest.raises(FileExistsError):
            w.write(np.ones(100, np.int16), 0)
        assert (tmp_path / "audio" / "room_0000.pcm").read_bytes() == b"old" and s.audio_chunks() == []
    finally:
        s.close()


def test_chunk_writer_not_durable_never_fsyncs(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        clock = StreamClock("sys")
        w = ChunkWriter(s, tmp_path / "audio", "sys", clock, fsync=lambda fd: pytest.fail("電腦收音不 fsync"))
        k = 0
        for n in (SR, 35 * SR, SR // 3):
            w.write(np.zeros(n, np.int16), k)
            k += n
            assert w.synced_k == w.written_k == k
        w.roll(k)
        w.write(np.zeros(SR, np.int16), k)
        w.close(k + SR)
        assert len(s.audio_chunks()) == 3
    finally:
        s.close()


def test_chunk_writer_durable_syncs_at_most_once_a_second_and_before_close(tmp_path):
    with pytest.raises(ValueError):
        st.Store(tmp_path / "x.db", synchronous="OFF")
    normal = st.Store(tmp_path / "n.db")
    try:
        with pytest.raises(ValueError):
            ChunkWriter(normal, tmp_path / "a0", "room", StreamClock("room"), durable=True)
    finally:
        normal.close()
    s = st.Store(tmp_path / "m.db", synchronous="FULL")
    try:
        mono = {"t": 100.0}
        log = []

        def fsync(fd):   # 記下（時間, 同步到第幾個樣本, 那個檔是不是已經登記）
            log.append((mono["t"], w.written_k, w.cur["id"] in {c["id"] for c in s.audio_chunks()}))

        w = ChunkWriter(s, tmp_path / "audio", "room", StreamClock("room"), durable=True, fsync=fsync,
                        mono=lambda: mono["t"])
        k = 0
        for _ in range(25):                                      # 每 0.1 秒寫 0.1 秒，每次寫完都請它同步
            w.write(np.zeros(SR // 10, np.int16), k)
            k += SR // 10
            w.sync()
            assert w.synced_k <= w.written_k == k
            mono["t"] += 0.1
        times = [t for t, _, _ in log]
        assert len(times) == 3 and all(b - a >= 1.0 - 1e-9 for a, b in zip(times, times[1:]))
        assert w.synced_k == log[-1][1] < k                       # 最後那幾筆還沒同步
        mono["t"] += 0.05
        assert w.sync() is False                                  # 還不到一秒
        mono["t"] += 1.0
        assert w.sync() is True and w.synced_k == k
        w.write(np.zeros(SR, np.int16), k)
        w.roll(k + SR)                                            # 換檔前一定同步
        assert log[-1][1] == k + SR and w.synced_k == k + SR
        assert all(registered for _, _, registered in log)        # 同步時那個檔早就登記好了
    finally:
        s.close()


def test_gap_line_is_skipped_like_a_pause_line(tmp_path):
    """缺口那一行和暫停那一行走同一條路：不分析、不翻譯、不整理重點（都看 kind）。"""
    from meeting_tool.analyzer import Pipeline
    from meeting_tool.asr import make_segment

    s = st.Store(tmp_path / "m.db")
    try:
        got = []
        stub = type("Stub", (), {"submit": lambda self, x: got.append(x["seg_id"])})()
        p = Pipeline(s, FakeLLM())
        p.translator = p.recapper = stub
        gap = {**make_segment(1, "room", 6.4, 9.6, "〔手機收音中斷 3 秒（來電），這段沒有錄到〕", "gap"), "kind": "pause"}
        p.on_segment(gap)
        p.on_segment(make_segment(2, "room", 9.6, 12.0, "接著講", "pause"))
        assert got == [2, 2] and [x["seg_id"] for x in p.pending] == [2]
        assert [x["cut_reason"] for x in s.segments()] == ["gap", "pause"]
    finally:
        s.close()
