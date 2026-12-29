"""暫停與繼續：暫停中不收音、時間軸跳過暫停的那一段、逐字稿留一行、暫停前後的話不接成一句、
暫停中直接結束、裝置開不起來時維持暫停、重播、補做辨識、伺服器的兩個端點。

不載入真的辨識模型，也不開真的收音裝置：用音檔模擬收音。
"""
import sqlite3
import time

import numpy as np
import pytest

from meeting_tool import capture
from meeting_tool import store as st
from meeting_tool.analyzer import P3_4, FakeLLM, Pipeline
from meeting_tool.build import attach_recap, build, build_live, finish_live
from meeting_tool.capture import SR, MeetingClock, StreamClock
from meeting_tool.live import recover, span_text
from meeting_tool.replay import compare_items, run_replay
from meeting_tool.segmenter import Segmenter

from test_analysis import AskLLM, seg
from test_live import EnergyVAD, FakeRecognizer, data_dir, make_audio, no_cloud, seg_factory, write_wav  # noqa: F401
from test_recap import RecapLLM

SPEED = 20.0   # 會議時間 1 秒 = 實際 0.05 秒


def wait_until(cond, sec=20):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


def start(tmp_path, *, llm=None, devices=None):
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())   # 30.7 秒；第 7.8 到 19.8 秒是一段沒有停頓的話
    devices = devices or capture.FileSet({"sys": wav})
    built = build_live(devices=devices, recognize=FakeRecognizer(), now=MeetingClock(SPEED), title="測試", llm=llm,
                       segmenter_factory=seg_factory)
    built.runner.start()
    return built, devices


def paused_meeting(tmp_path, llm=None):
    """講到一半（第 10 秒左右）暫停，過 20 秒以上再繼續，放完音檔後結束。回傳（會議, 暫停的時間, 繼續的時間, 暫停中的樣本數）。"""
    built, devices = start(tmp_path, llm=llm)
    runner, asr = built.runner, built.runner.asr
    assert wait_until(lambda: runner.now() >= 10)
    t0 = runner.pause()
    assert t0 is not None and runner.pause() is None            # 已經暫停：再按一次沒有作用
    assert built.pipeline.status["paused"] is True and built.pipeline.status["paused_at"] == t0
    count = asr.tracks["sys"].clock.count
    time.sleep(1.0)                                             # 會議時間過了 20 秒
    assert asr.tracks["sys"].clock.count == count               # 暫停中沒有聲音進來
    assert asr.reopens == 0 and built.pipeline.status["running"] is True
    got = runner.resume()
    assert got is not None and got[0] == t0 and runner.resume() is None
    assert built.pipeline.status["paused"] is False
    assert devices.done.wait(30)
    assert finish_live(built)
    return built, t0, got[1], count


def test_segmenter_gap_starts_a_new_sentence():
    s = Segmenter(vad=EnergyVAD())
    speech = make_audio([(1.0, False), (6.0, True), (1.0, False)])
    cut = 3 * SR + 100                           # 講到一半、不在視窗邊界上
    a = s.feed(speech[:cut]) + s.gap()
    b = s.feed(speech[cut:]) + s.flush()
    assert len(a) == 1 and len(b) == 1
    assert a[0].start == pytest.approx(SR, abs=600) and a[0].end <= cut
    assert b[0].start >= cut and b[0].end == pytest.approx(7 * SR, abs=600)   # 中斷後的那一句不會回頭接上前面的聲音


def test_clock_jumps_over_the_pause_without_padding():
    c = StreamClock("sys")
    for i in range(20):                          # 先收 2 秒
        assert c.place(1600, (i + 1) * 0.1) == (0, False)
    c.restart(jump=True)
    k = c.count
    assert c.place(1600, 100.0) == (0, True)     # 暫停後的第一塊：不補靜音，時間直接跳過去
    assert c.count == k + 1600 and c.padded_sec == 0 and c.pads == 0
    assert c.time_of(k - 1) == pytest.approx(2.0, abs=0.01) and c.time_of(k) == pytest.approx(99.9, abs=0.01)
    assert c.end_time(k) == pytest.approx(2.0, abs=0.001)   # 剛好在暫停的位置結束的那一句：算在暫停之前
    assert c.end_time(k + 1600) == pytest.approx(100.0, abs=0.001) and c.end_time(0) == 0.0
    assert c.place(1600, 100.1) == (0, False)    # 之後照常


def test_clock_keeps_the_jump_when_the_device_is_reopened_before_the_first_block():
    """繼續之後、第一塊聲音來之前，看門狗又重開了裝置（restart()）：照樣跳過暫停，不補靜音。"""
    c = StreamClock("sys")
    for i in range(20):
        c.place(1600, (i + 1) * 0.1)
    c.restart(jump=True)                         # 繼續
    c.restart()                                  # 2 秒沒聲音，看門狗重開裝置
    k, anchors = c.count, len(c.anchors)
    assert c.place(1600, 300.0) == (0, True)     # 第一塊照樣跳過去，不是補 298 秒的零
    assert c.count == k + 1600 and c.padded_sec == 0 and c.pads == 0 and len(c.anchors) == anchors + 1
    assert c.time_of(k - 1) == pytest.approx(2.0, abs=0.01) and c.time_of(k) == pytest.approx(299.9, abs=0.01)
    assert c.place(1600, 300.1) == (0, False)
    c.restart()                                  # 之後裝置真的斷掉再重開：照舊補靜音，不會再跳一次
    pad, reset = c.place(1600, 303.2)
    assert not reset and pad == pytest.approx(3.0 * SR, abs=2) and c.pads == 1
    c2 = StreamClock("sys")                      # 沒有暫停過：重開裝置照舊補靜音
    c2.place(1600, 0.1)
    c2.restart()
    assert c2.place(1600, 1.2) == (16000, False) and len(c2.anchors) == 1


def test_watchdog_reopen_right_after_resume_does_not_fill_the_pause_with_zeros(tmp_path):
    """繼續時開的裝置一直沒送聲音（例如藍牙耳機還在連），2 秒後看門狗重開裝置，之後才收到第一塊：
    暫停的那一段照樣跳過，暫存音檔裡的樣本數和裝置真的送來的一樣多，沒有補一整段零。
    （修好之前，看門狗的 restart() 蓋掉「暫停後跳過」，模擬中 298 秒的暫停變成 476 萬個零樣本。）"""
    import threading

    class Devices:
        watch = True
        sources = ("sys",)
        names = {"sys": "假裝置"}

        def __init__(self):
            self.gate = threading.Lock()   # 送聲音時拿著：測試拿著它按暫停，就不會有聲音排在暫停後面被丟掉
            self.ev = threading.Event()
            self.done = threading.Event()
            self.delivered = 0             # 真的送出去的樣本數
            self.opens = self.resumes = 0

        def open(self, on_data, now):      # 開始和看門狗重開：每 0.1 秒一塊
            self.opens += 1
            self.ev = ev = threading.Event()
            t0 = now()

            def run():
                i = 0
                while True:
                    i += 1
                    while now() < t0 + i * 0.1:
                        if ev.wait(0.002):
                            return
                    with self.gate:
                        if ev.is_set():
                            return
                        on_data("sys", bytes(3200), now())
                        self.delivered += 1600

            threading.Thread(target=run, daemon=True).start()
            return {"sys": (SR, 1)}

        def resume(self, on_data, now):    # 繼續時開的裝置一直沒有聲音
            self.resumes += 1
            self.ev = threading.Event()
            return {"sys": (SR, 1)}

        def pause(self):
            self.ev.set()

        def close(self):
            with self.gate:                # 關掉之後不會再有聲音進來
                self.ev.set()

    devices = Devices()
    built = build_live(devices=devices, recognize=FakeRecognizer(), now=MeetingClock(5.0), title="測試",
                       segmenter_factory=seg_factory)
    runner, asr = built.runner, built.runner.asr
    runner.start()
    try:
        assert wait_until(lambda: runner.now() >= 3)
        with devices.gate:
            t0 = runner.pause()
        assert t0 is not None
        k = asr.tracks["sys"].clock.count
        time.sleep(1.2)                                          # 暫停 6 秒（會議時間）
        got = runner.resume()
        assert got is not None and got[1] - t0 >= 5
        assert wait_until(lambda: asr.reopens >= 1)              # 繼續之後一直沒聲音：看門狗重開裝置
        n = devices.delivered
        assert wait_until(lambda: devices.delivered >= n + 20 * 1600)   # 重開之後再收 2 秒
        assert finish_live(built)
        clock = asr.tracks["sys"].clock
        folder = st.meeting_db(built.meeting_id).parent
        written = sum(len(capture.read_chunk(folder / c["path"])) for c in built.store.audio_chunks())
        assert written == clock.count == devices.delivered     # 暫停的那段沒有補成零
        assert clock.padded_sec == 0 and clock.pads == 0 and clock.resets == 0
        assert devices.resumes == 1 and devices.opens == 2 and asr.reopens == 1
        assert clock.time_of(k - 1) == pytest.approx(t0, abs=0.3)
        assert clock.time_of(k) >= got[1] + 1.9                  # 暫停後的第一個樣本在看門狗重開之後
        marks = [s for s in built.store.segments() if s["kind"] == "pause"]
        assert [(m["t_start"], m["t_end"]) for m in marks] == [(t0, got[1])]
    finally:
        built.close()


def test_span_text():
    assert span_text(8.4) == "8 秒" and span_text(217) == "3 分 37 秒" and span_text(-1) == "0 秒"


def test_pause_stops_capture_and_resume_continues_the_same_meeting(tmp_path):
    built, t0, t1, count = paused_meeting(tmp_path, llm=FakeLLM())
    try:
        asr, segs = built.runner.asr, built.store.segments()
        assert t1 - t0 >= 15
        marks = [s for s in segs if s["kind"] == "pause"]
        assert len(marks) == 1 and (marks[0]["t_start"], marks[0]["t_end"]) == (t0, t1)
        assert marks[0]["text"] == f"〔暫停 {span_text(t1 - t0)}，這段時間沒有收音〕"
        said = [s for s in segs if s["kind"] == "final"]
        assert all(s["t_end"] <= t0 + 0.05 or s["t_start"] >= t1 - 0.05 for s in said)   # 沒有一句橫跨暫停
        assert any(s["t_end"] == pytest.approx(t0, abs=0.3) for s in said)               # 講到一半的話在暫停時送出
        assert any(s["t_start"] == pytest.approx(t1, abs=0.5) for s in said)             # 繼續後接著講的是新的一句
        # 暫存音檔：暫停的那 20 秒沒有錄，也沒有補成靜音
        clock = asr.tracks["sys"].clock
        chunks = built.store.audio_chunks()
        folder = st.meeting_db(built.meeting_id).parent
        assert sum(len(capture.read_chunk(folder / c["path"])) for c in chunks) == clock.count
        assert clock.count / SR == pytest.approx(30.7, abs=0.3) and clock.padded_sec < 0.5
        assert clock.time_of(count - 1) == pytest.approx(t0, abs=0.3) and clock.time_of(count) == pytest.approx(t1, abs=0.3)
        before, after = [c for c in chunks if c["t_start"] < t0], [c for c in chunks if c["t_start"] >= t0]
        assert before[-1]["t_end"] == pytest.approx(t0, abs=0.3) and after[0]["t_start"] == pytest.approx(t1, abs=0.3)
        assert all(c["transcribed"] for c in chunks)
        acts = [(a["kind"], a["t"]) for a in built.store.actions() if a["kind"] in ("pause", "resume")]
        assert acts == [("pause", t0), ("resume", t1)]                                   # 使用者的操作有紀錄
        items = built.store.items()
        assert items and all(i["source_seg"] != marks[0]["seg_id"] for i in items)       # 那一行不是講的話，不分析
    finally:
        built.close()
    rb = build("replay", source_id=built.meeting_id)
    try:
        run_replay(segs, rb.pipeline)
        assert compare_items(items, rb.store.items())
        assert [s["text"] for s in rb.store.segments() if s["kind"] == "pause"] == [marks[0]["text"]]
    finally:
        rb.close()


def test_stopping_while_paused_still_leaves_the_marker(tmp_path):
    built, devices = start(tmp_path)
    try:
        assert wait_until(lambda: built.runner.now() >= 5)
        t0 = built.runner.pause()
        time.sleep(0.3)
        assert finish_live(built)
        marks = [s for s in built.store.segments() if s["kind"] == "pause"]
        assert len(marks) == 1 and marks[0]["t_start"] == t0 and marks[0]["t_end"] >= t0 + 5
        assert built.runner.asr.paused_at is None and built.runner.pause() is None       # 結束後不能再暫停
        assert built.store.meta()["asr_complete"] == "1" and all(c["transcribed"] for c in built.store.audio_chunks())
        assert max(s["t_end"] for s in built.store.segments() if s["kind"] == "final") <= t0 + 0.05
    finally:
        built.close()


def test_resume_failure_stays_paused_and_can_retry(tmp_path):
    class Unplugged(capture.FileSet):
        fails = 1

        def resume(self, on_data, now):
            if self.fails:
                self.fails -= 1
                raise RuntimeError("找不到麥克風（Windows 沒有預設的錄音裝置）")
            return super().resume(on_data, now)

    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    built, devices = start(tmp_path, devices=Unplugged({"sys": wav}))
    try:
        assert wait_until(lambda: built.runner.now() >= 5)
        t0 = built.runner.pause()
        with pytest.raises(RuntimeError, match="找不到麥克風"):
            built.runner.resume()
        assert built.runner.asr.paused_at == t0 and built.runner.asr.status()["paused"] is True
        assert [s for s in built.store.segments() if s["kind"] == "pause"] == []
        assert built.runner.resume() is not None                 # 接好之後再按一次就可以
        assert devices.done.wait(30)
    finally:
        finish_live(built)
        built.close()
    assert len([s for s in built_segments(built) if s["kind"] == "pause"]) == 1


def built_segments(built):
    s = st.Store(st.meeting_db(built.meeting_id), readonly=True)
    try:
        return s.segments()
    finally:
        s.close()


def test_recover_does_not_join_speech_across_the_pause(tmp_path):
    built, t0, t1, _ = paused_meeting(tmp_path)
    mid = built.meeting_id
    kinds = ("final", "recovered")
    before = [(s["t_start"], s["t_end"], s["text"]) for s in built.store.segments() if s["kind"] in kinds]
    built.close()
    con = sqlite3.connect(st.meeting_db(mid))   # 模擬繼續之後才當掉：暫停之後的句子都沒存
    con.execute("DELETE FROM segments WHERE kind = 'final' AND t_start >= ?", (t1 - 1,))
    con.execute("UPDATE audio_chunks SET transcribed = 0 WHERE t_start >= ?", (t1 - 1,))
    con.execute("DELETE FROM meta WHERE key = 'ended_at'")
    con.commit()
    con.close()
    s = st.Store(st.meeting_db(mid))
    try:
        kept = len([x for x in s.segments() if x["kind"] == "final"])
        res = recover(s, st.meeting_db(mid).parent, FakeRecognizer(), segmenter_factory=seg_factory)
        after = sorted((x["t_start"], x["t_end"], x["text"]) for x in s.segments() if x["kind"] in kinds)
        assert res["added"] == len(before) - kept > 0              # 沒有多出句子，也沒有少
        for (a0, a1, _), (b0, b1, _) in zip(after, sorted(before)):
            assert a0 == pytest.approx(b0, abs=0.3) and a1 == pytest.approx(b1, abs=0.3)
        assert all(b <= t0 + 0.05 or a >= t1 - 0.05 for a, b, _ in after)   # 暫停前後各自成句，沒有一句橫跨暫停
    finally:
        s.close()


def test_recover_sentence_ending_exactly_at_the_pause_keeps_its_time(tmp_path):
    """暫停剛好切在一句話的最後一個樣本上（收音每 0.1 秒一塊，大約八次有一次）：
    補做辨識時那一句要結束在暫停之前，不能被算成繼續之後的時間。"""
    audio = (make_audio([(1.0, False), (6.0, True), (1.0, False)]) * 32767).astype(np.int16)
    cut = 94 * 512                               # 3.008 秒，講到一半，而且在語音偵測的視窗邊界上
    folder = tmp_path / "m"
    (folder / "audio").mkdir(parents=True)
    s = st.Store(folder / "meeting.db")
    try:
        for name, pcm, t in [("sys_0000.pcm", audio[:cut], 0.0), ("sys_0001.pcm", audio[cut:], 30.0)]:   # 暫停了 27 秒
            pcm.tofile(folder / "audio" / name)
            s.finish_audio_chunk(s.add_audio_chunk("sys", f"audio/{name}", t, t), t + len(pcm) / SR)
        res = recover(s, folder, FakeRecognizer(), segmenter_factory=seg_factory)
        got = [(x["t_start"], x["t_end"]) for x in s.segments()]
        assert res["added"] == 2 and len(got) == 2
        assert got[0][0] == pytest.approx(1.0, abs=0.05) and got[0][1] == pytest.approx(cut / SR, abs=0.001)
        assert got[1][0] == pytest.approx(30.0, abs=0.001) and got[1][1] == pytest.approx(30.0 + 7 - cut / SR, abs=0.05)
    finally:
        s.close()


def test_pause_marker_is_not_asked_about_or_recapped(tmp_path):
    from meeting_tool.ask import Asker

    s = st.Store(tmp_path / "m.db")
    try:
        llm = type("Both", (AskLLM, RecapLLM), {})()
        RecapLLM.__init__(llm)
        llm.asks, llm.fail = [], set()
        p = Pipeline(s, llm, version=P3_4)
        r = attach_recap(s, p, llm)
        p.on_segment({**seg(1, 0), "t_start": 0.0, "t_end": 4.0})
        p.on_segment({**seg(2, 10), "t_start": 10.0, "t_end": 250.0, "kind": "pause", "cut_reason": "paused",
                      "text": "〔暫停 4 分 0 秒，這段時間沒有收音〕"})
        p.tick(30.0)
        asker = Asker(s, p, llm, title="測試")
        asker.ask("剛剛說了什麼？")
        assert asker.drain(5)
        assert [x["seg_id"] for x in llm.asks[0]["transcript"]] == [1]   # 提問不帶那一行
        assert [x["seg_id"] for x in r._pending] == [1]                  # 重點彙整也不看
        assert all(x["seg_id"] != 2 for i in llm.inputs for x in i["segments"])
    finally:
        s.close()


def test_server_pause_and_resume(tmp_path):
    from fastapi.testclient import TestClient

    from meeting_tool.server import create_app

    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    app = create_app(8765, "t0ken", recognizer_factory=lambda lang: FakeRecognizer(),
                     devices_factory=lambda sources: capture.FileSet({"sys": wav}),
                     clock_factory=lambda: MeetingClock(SPEED), live_kw={"segmenter_factory": seg_factory},
                     cloud_factory=no_cloud)
    H = {"X-Token": "t0ken"}
    c = TestClient(app, base_url="http://127.0.0.1:8765")
    status = lambda: c.get("/api/snapshot", headers=H).json()["status"]   # noqa: E731
    with c:
        assert c.post("/api/live/pause", headers=H).status_code == 409     # 還沒開始
        assert c.post("/api/live/pause").status_code in (401, 403)         # 沒有通行碼
        c.post("/api/live/start", json={"title": "週會", "sources": ["sys"], "analysis": "none"}, headers=H)
        r = c.post("/api/live/pause", headers=H).json()
        assert r["paused"] is True and r["t"] is not None and status()["paused"] is True
        assert c.post("/api/live/pause", headers=H).json() == {"paused": True, "t": None}
        time.sleep(0.5)
        r = c.post("/api/live/resume", headers=H).json()
        assert r["paused"] is False and r["paused_sec"] >= 8 and status()["paused"] is False
        assert c.post("/api/live/resume", headers=H).json() == {"paused": False, "paused_sec": None}
        assert wait_until(lambda: not status()["running"], 30)
        snap = c.get("/api/snapshot", headers=H).json()
        assert [s["kind"] for s in snap["segments"]].count("pause") == 1
        assert len([s for s in snap["segments"] if s["kind"] == "final"]) >= 6
        assert c.post("/api/live/resume", headers=H).status_code == 409    # 會議已結束
