"""切句、時間軸、暫存音檔、幻聽過濾、重複標記、即時會議、補做辨識。

不載入真的辨識模型和語音偵測模型：用音量判斷有沒有說話，用假的辨識器回傳固定文字。
"""
import os
import tempfile
import wave
from pathlib import Path

import numpy as np
import pytest

from meeting_tool import capture
from meeting_tool import store as st
from meeting_tool.analyzer import FakeLLM
from meeting_tool.build import build, build_live, finish_live
from meeting_tool.capture import SR, ChunkWriter, MeetingClock, StreamClock
from meeting_tool.live import DupFinder, recover
from meeting_tool.replay import compare_items, run_replay
from meeting_tool.segmenter import Segmenter
from meeting_tool.whisper_asr import check


# 用到這些測試工具的程式一律寫到暫存資料夾，不會寫進真的 data/。pytest 由下面的 data_dir 換成每個測試自己的資料夾；
# 直接 import 這些工具的腳本沒指定時也一樣，免得在真的 data/ 裡多出空的會議
os.environ.setdefault("MEETING_TOOL_DATA", str(Path(tempfile.gettempdir()) / "meeting_tool_test_data"))


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETING_TOOL_DATA", str(tmp_path / "data"))
    return tmp_path


class EnergyVAD:
    """測試用的語音偵測：每 512 個樣本一個視窗，音量夠大就算在說話。"""

    def __init__(self):
        self.rest = np.zeros(0, np.float32)

    def __call__(self, audio):
        a = np.concatenate([self.rest, audio.astype(np.float32)])
        n = len(a) // 512 * 512
        self.rest = a[n:]
        w = a[:n].reshape(-1, 512)
        return (np.sqrt((w ** 2).mean(axis=1)) > 0.05).astype(np.float32)


def seg_factory():
    return Segmenter(vad=EnergyVAD())


class FakeRecognizer:
    name = "fake-asr"
    sends_data = False
    language = "zh"

    def __init__(self):
        self.calls = 0

    def __call__(self, audio):
        self.calls += 1
        return f"聲音 {len(audio) / SR:.2f} 秒", {"avg_logprob": -0.2, "no_speech_prob": 0.01, "compression_ratio": 1.2, "proc_ms": 1}


# 說話（雜訊）與停頓交錯：(秒數, 有沒有說話)
PATTERN = [(1.0, False), (2.0, True), (1.0, False), (3.0, True), (0.8, False), (12.0, True), (2.0, False),
           (5.0, True), (0.4, False), (2.0, True), (1.5, False)]


def make_audio(pattern=PATTERN, seed=0):
    rng = np.random.default_rng(seed)
    parts = [rng.normal(0, 0.3 if on else 0.002, int(sec * SR)) for sec, on in pattern]
    return np.clip(np.concatenate(parts), -1, 1).astype(np.float32)


def write_wav(path, audio):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((audio * 32767).astype(np.int16).tobytes())


def no_cloud():
    raise AssertionError("測試不可以連到 Claude")


# ---- 切句 ----
def run_segmenter(audio, block=1600):
    s = Segmenter(vad=EnergyVAD())
    out = []
    for i in range(0, len(audio), block):
        out += s.feed(audio[i:i + block])
    return out + s.flush()


def test_segmenter_rules():
    utts = run_segmenter(make_audio())
    spans = [(round(u.start / SR, 1), round(u.end / SR, 1), u.reason) for u in utts]
    # 2 秒的話停 1 秒 → 切；3 秒停 0.8 → 切；12 秒不停 → 第 9 秒強制切；5 秒的話停 0.4 秒（超過 4 秒只要 0.3）→ 切
    assert spans[0][2] == "pause" and spans[0][0] == pytest.approx(1.0, abs=0.1)
    assert spans[1][2] == "pause"
    assert spans[2][2] == "max" and spans[2][1] - spans[2][0] == pytest.approx(9.0, abs=0.05)
    assert spans[3][0] == spans[2][1]                     # 被切開的後半段緊接著前半段
    assert [r for _, _, r in spans[4:]] == ["pause", "pause"]
    for u in utts:                                       # 前後各多帶 0.15 秒
        assert len(u.audio) == pytest.approx(u.end - u.start + 2 * int(0.15 * SR), abs=2 * 512)


def test_segmenter_same_result_for_any_block_size():
    audio = make_audio()
    a = [(u.start, u.end, u.reason) for u in run_segmenter(audio, 1600)]
    b = [(u.start, u.end, u.reason) for u in run_segmenter(audio, 4800)]
    c = [(u.start, u.end, u.reason) for u in run_segmenter(audio, 30 * SR)]  # 補做辨識時一次餵 30 秒
    assert a == b == c


def test_short_pause_under_four_seconds_does_not_cut():
    # 2 秒的話只停 0.4 秒（不到 4 秒要停 0.6 秒才切）→ 和後面接成一句
    utts = run_segmenter(make_audio([(0.5, False), (2.0, True), (0.4, False), (1.0, True), (1.5, False)]))
    assert len(utts) == 1
    assert utts[0].end / SR == pytest.approx(3.9, abs=0.1)


# ---- 時間軸 ----
def test_clock_late_burst_is_not_padded():
    c = StreamClock("sys")
    n = SR // 10
    t = 0.0
    for _ in range(20):
        t += 0.1
        assert c.place(n, t) == (0, False)
    # 回呼被擋住 0.4 秒，之後一口氣補送：聲音沒掉，不該補靜音
    late = t + 0.5
    for i in range(5):
        pad, reset = c.place(n, late + i * 0.001)
        assert pad == 0 and not reset
    for _ in range(20):
        late += 0.1
        c.place(n, late)
    assert c.pads == 0 and c.resets == 0


def test_clock_real_gap_is_padded_and_ahead_resets():
    c = StreamClock("sys")
    n = SR // 10
    assert c.place(n, 0.6) == (int(0.5 * SR), False)    # 第一塊直接對齊：前 0.5 秒沒有聲音
    t = 0.6
    for _ in range(10):
        t += 0.1
        c.place(n, t)
    t += 0.3                                           # 掉了 0.3 秒的聲音，之後持續落後
    pads = 0
    for _ in range(15):
        t += 0.1
        pads += c.place(n, t)[0]
    assert pads == pytest.approx(0.3 * SR, abs=10)
    assert c.time_of(c.count) == pytest.approx(t, abs=0.02)
    # 樣本比時間多出 0.6 秒（裝置時鐘跑太快）→ 重設起點
    pad, reset = c.place(int(0.7 * SR), t + 0.1)
    assert reset and c.resets == 1
    assert c.time_of(c.count) == pytest.approx(t + 0.1, abs=0.001)


def test_chunk_writer_splits_every_30_seconds(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        clock = StreamClock("sys")
        w = ChunkWriter(s, tmp_path / "audio", "sys", clock)
        pcm = np.arange(70 * SR, dtype=np.int64).astype(np.int16)
        clock.count = len(pcm)
        w.write(pcm, 0)
        w.close(len(pcm))
        rows = s.audio_chunks()
        assert [(r["t_start"], r["t_end"]) for r in rows] == [(0.0, 30.0), (30.0, 60.0), (60.0, 70.0)]
        back = np.concatenate([capture.read_chunk(tmp_path / r["path"]) for r in rows])
        assert np.array_equal(back, pcm)
    finally:
        s.close()


# ---- 幻聽過濾與重複標記 ----
GOOD = {"avg_logprob": -0.2, "no_speech_prob": 0.05, "compression_ratio": 1.3}


def test_hallucination_filter():
    assert check("", GOOD, 2.0, "zh") == "empty"
    assert check("謝謝觀看！", GOOD, 2.0, "zh") == "blacklist"
    assert check("Thank you for watching.", GOOD, 2.0, "en") == "blacklist"
    assert check("今天的進度謝謝觀看的各位，我們下週再來討論細節", GOOD, 4.0, "zh") is None  # 長句裡剛好出現不算
    assert check("好好好好好好好好好好好好好好好好好好好好好好", {**GOOD, "compression_ratio": 3.1}, 3.0, "zh") == "repetitive"
    assert check("嗯", {**GOOD, "avg_logprob": -1.3}, 0.6, "zh") == "short_low_conf"
    assert check("嗯", {**GOOD, "avg_logprob": -1.3}, 3.0, "zh") is None
    assert check("對", GOOD, 0.8, "en") == "wrong_language"
    assert check("OK", GOOD, 0.8, "zh") is None                                        # 中文會議裡的英文照常保留


def test_dup_finder_both_orders():
    d = DupFinder()
    sys1 = {"seg_id": 1, "source": "sys", "t_start": 10.0, "t_end": 14.0, "text": "我們下週三要上線新版本", "kind": "final"}
    mic1 = {"seg_id": 2, "source": "mic", "t_start": 10.2, "t_end": 14.1, "text": "我們下週三要上線新版", "kind": "final", "dup_of": None}
    assert d.add(sys1) == []
    assert d.add(mic1) == [(2, 1)] and mic1["dup_of"] == 1        # 麥克風那句後到：直接標記
    mic2 = {"seg_id": 3, "source": "mic", "t_start": 20.0, "t_end": 22.0, "text": "價格要再確認", "kind": "final", "dup_of": None}
    sys2 = {"seg_id": 4, "source": "sys", "t_start": 19.9, "t_end": 22.2, "text": "價格要再確認一下", "kind": "final"}
    assert d.add(mic2) == []
    assert d.add(sys2) == [(3, 4)]                                 # 麥克風那句先到：事後補標
    mic3 = {"seg_id": 5, "source": "mic", "t_start": 30.0, "t_end": 32.0, "text": "我覺得可以", "kind": "final", "dup_of": None}
    sys3 = {"seg_id": 6, "source": "sys", "t_start": 30.5, "t_end": 33.0, "text": "這個數字不對", "kind": "final"}
    assert d.add(mic3) == [] and d.add(sys3) == []                 # 同時說話但內容不同：不是重複


# ---- 即時會議 ----
def run_live(tmp_path, *, llm=None, speed=20.0):
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    rec = FakeRecognizer()
    devices = capture.FileSet({"sys": wav})
    built = build_live(devices=devices, recognize=rec, now=MeetingClock(speed), title="測試", llm=llm,
                       segmenter_factory=seg_factory)
    built.runner.start()
    assert devices.done.wait(30)
    assert finish_live(built)
    return built, rec


def test_live_meeting_end_to_end(tmp_path):
    built, rec = run_live(tmp_path)
    try:
        segs = built.store.segments()
        assert len(segs) == 6 and rec.calls == 6
        assert all(s["final_t"] >= s["t_end"] for s in segs)
        assert [s["cut_reason"] for s in segs].count("max") == 1
        # 第一句大約在第 1 秒開始說（允許收音起步的誤差）
        assert segs[0]["t_start"] == pytest.approx(1.0, abs=0.3)
        chunks = built.store.audio_chunks()
        assert len(chunks) == 2 and all(c["transcribed"] for c in chunks)
        folder = st.meeting_db(built.meeting_id).parent
        total = sum(len(capture.read_chunk(folder / c["path"])) for c in chunks)
        assert total == built.runner.asr.tracks["sys"].clock.count
        meta = built.store.meta()
        assert meta["mode"] == "live" and meta["asr_complete"] == "1" and "ended_at" in meta
        assert built.pipeline.status["running"] is False
    finally:
        built.close()


def test_live_meeting_replays_identically(tmp_path):
    built, _ = run_live(tmp_path, llm=FakeLLM())
    try:
        segs, items = built.store.segments(), built.store.items()
        assert items, "假的語言模型每輪都會產生條目"
    finally:
        built.close()
    rb = build("replay", source_id=built.meeting_id)
    try:
        run_replay(segs, rb.pipeline)              # 找不到對應的紀錄會丟出 MissingRecording
        assert compare_items(items, rb.store.items())
    finally:
        rb.close()


def test_recover_fills_in_missing_segments(tmp_path):
    built, _ = run_live(tmp_path)
    mid = built.meeting_id
    before = [(s["t_start"], s["text"]) for s in built.store.segments()]
    built.close()
    # 模擬程式在第 12 秒當掉：之後的句子沒有存、第二個暫存檔沒有標記、沒有結束時間
    import sqlite3
    con = sqlite3.connect(st.meeting_db(mid))
    con.execute("DELETE FROM segments WHERE t_start > 12")
    con.execute("UPDATE audio_chunks SET transcribed = 0 WHERE t_start >= 30")
    con.execute("DELETE FROM meta WHERE key = 'ended_at'")
    con.commit()
    con.close()
    s = st.Store(st.meeting_db(mid))
    try:
        res = recover(s, st.meeting_db(mid).parent, FakeRecognizer(), segmenter_factory=seg_factory)
        after = [(x["t_start"], x["text"]) for x in s.segments()]
        assert res["added"] == len(before) - 3 and res["skipped_existing"] == 3
        assert [round(t, 1) for t, _ in after] == [round(t, 1) for t, _ in before]
        assert [x for _, x in after] == [x for _, x in before]
        assert [x["kind"] for x in s.segments()] == ["final"] * 3 + ["recovered"] * (len(before) - 3)
        assert all(c["transcribed"] for c in s.audio_chunks())
    finally:
        s.close()


# ---- 伺服器 ----
def test_server_refuses_busy_port(capsys):
    """連接埠被占用（例如另一個面板還開著）：直接說清楚並結束，不印出用不了的網址。"""
    import socket

    from meeting_tool import server
    holder = socket.socket()
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # 和舊版（uvicorn 自己 bind）的設定一樣
    holder.bind(("127.0.0.1", 0))
    holder.listen()
    port = holder.getsockname()[1]
    try:
        with pytest.raises(OSError):
            server.bind_port(port)
        with pytest.raises(SystemExit) as e:
            server.main(["--port", str(port)])
        assert e.value.code == 1
        out = capsys.readouterr()
        assert "面板：" not in out.out and f"連接埠 {port} 已經被別的程式占用" in out.err
    finally:
        holder.close()
    sock = server.bind_port(port)   # 放掉之後就綁得到
    sock.close()


def test_server_live_unfinished_recover_discard(tmp_path):
    import sqlite3
    import time

    from fastapi.testclient import TestClient

    from meeting_tool.server import create_app

    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    app = create_app(8765, "t0ken", recognizer_factory=lambda lang: FakeRecognizer(),
                     devices_factory=lambda sources: capture.FileSet({"sys": wav}),
                     clock_factory=lambda: MeetingClock(20.0), live_kw={"segmenter_factory": seg_factory},
                     cloud_factory=no_cloud)
    H = {"X-Token": "t0ken"}
    c = TestClient(app, base_url="http://127.0.0.1:8765")

    def wait_until(cond, sec=30):
        end = time.time() + sec
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.1)
        return False

    with c:
        assert c.post("/api/live/start", json={"sources": ["usb"]}, headers=H).status_code == 400
        assert c.post("/api/live/start", json={"language": "jp"}, headers=H).status_code == 400
        assert c.post("/api/live/start", json={"glossary": "../secrets"}, headers=H).status_code == 400
        assert "llm" in c.get("/api/glossaries", headers=H).json()
        mid = c.post("/api/live/start", json={"title": "週會", "sources": ["sys"], "glossary": "llm", "analysis": "none"},
                     headers=H).json()["meeting_id"]
        assert wait_until(lambda: not c.get("/api/snapshot", headers=H).json()["status"]["running"])
        snap = c.get("/api/snapshot", headers=H).json()
        assert snap["meeting_id"] == mid and len(snap["segments"]) == 6
        assert snap["status"]["asr_lag"] == 0 and snap["status"]["llm"] == "none"
        assert c.get("/api/unfinished", headers=H).json() == []
        assert c.post("/api/live/skip", headers=H).status_code == 409   # 會議已結束

        # 模擬當掉：第 12 秒之後的句子沒存、沒有結束時間
        con = sqlite3.connect(st.meeting_db(mid))
        con.execute("DELETE FROM segments WHERE t_start > 12")
        con.execute("UPDATE audio_chunks SET transcribed = 0")
        con.execute("DELETE FROM meta WHERE key = 'ended_at'")
        con.commit()
        con.close()
        todo = c.get("/api/unfinished", headers=H).json()
        assert [u["id"] for u in todo] == [mid] and not todo[0]["ended"] and todo[0]["segments"] == 3
        assert c.post("/api/recover", json={"meeting_id": 999}, headers=H).status_code == 404
        assert c.post("/api/recover", json={"meeting_id": mid}, headers=H).status_code == 200
        assert wait_until(lambda: app.state.app.recovering is None)   # 補做中的那場不會出現在清單上
        assert c.get("/api/unfinished", headers=H).json() == []
        s = st.Store(st.meeting_db(mid), readonly=True)
        try:
            assert len(s.segments()) == 6 and "ended_at" in s.meta()
        finally:
            s.close()

        # 另一場當掉的會議選擇刪除
        mid2 = c.post("/api/live/start", json={"sources": ["sys"], "analysis": "none"}, headers=H).json()["meeting_id"]
        assert wait_until(lambda: not c.get("/api/snapshot", headers=H).json()["status"]["running"])
        assert c.post("/api/discard", json={"meeting_id": mid2}, headers=H).status_code == 404  # 正常結束的不能刪
        con = sqlite3.connect(st.meeting_db(mid2))
        con.execute("DELETE FROM meta WHERE key = 'ended_at'")
        con.commit()
        con.close()
        c.post("/api/replay", json={"source": mid, "speed": 0}, headers=H)   # 換掉目前的會議，放開資料庫
        assert c.post("/api/discard", json={"meeting_id": mid2}, headers=H).status_code == 200
        assert not st.meeting_db(mid2).parent.exists()


def test_server_device_probe_and_failed_start_leaves_nothing(tmp_path):
    """沒有麥克風：面板查得到；開始失敗時已打開的裝置、翻譯執行緒都收掉，也不留下空的會議。"""
    import threading

    from fastapi.testclient import TestClient

    from meeting_tool import store as st
    from meeting_tool.server import create_app
    from test_analysis import FakeTranslate, ScriptLLM

    class NoMic:
        """系統音訊開成功、麥克風失敗，和真的 DeviceSet 在沒有麥克風時一樣。"""
        watch = True
        names = {"sys": "假喇叭"}

        def __init__(self, sources):
            self.sources = sources
            self.done = threading.Event()
            self.opened = self.closed = False

        def open(self, on_data, now):
            self.opened = True
            if "mic" in self.sources:
                raise RuntimeError("找不到麥克風（Windows 沒有預設的錄音裝置）")
            return {"sys": (16000, 1)}

        def close(self):
            self.closed = True

    made, tr = [], FakeTranslate()

    def devices(sources):
        made.append(NoMic(sources))
        return made[-1]

    probe = {"mic": None, "sys": "喇叭 [Loopback]"}
    app = create_app(8765, "t0ken", recognizer_factory=lambda lang: FakeRecognizer(), devices_factory=devices,
                     live_kw={"segmenter_factory": seg_factory}, cloud_factory=lambda: (ScriptLLM(), tr),
                     device_probe=lambda: probe)
    H = {"X-Token": "t0ken"}
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        assert c.get("/api/devices").status_code == 401
        assert c.get("/api/devices", headers=H).json() == {"known": True, "mic": None, "sys": "喇叭 [Loopback]"}
        before = st.list_meetings()
        sent = []
        real = app.state.app.publish
        app.state.app.publish = lambda msg: (sent.append(msg), real(msg))
        r = c.post("/api/live/start", headers=H, json={"title": "t", "language": "en", "sources": ["sys", "mic"]})
        assert r.status_code == 500 and "找不到麥克風" in r.json()["detail"]
        # 收掉翻譯執行緒時推過「進行中」的狀態：最後要再送一次完整畫面，面板才會回到「尚未開始」（會議中的版面會收起開始按鈕）
        last = [m for m in sent if m.get("type") in ("status", "snapshot")][-1]
        assert last["type"] == "snapshot" and last["status"] is None and "找不到麥克風" in last["error"]
        assert last["error"] == "無法開始會議：" + r.json()["detail"]        # 和面板自己顯示的一樣
        app.state.app.publish = real
        assert made[-1].opened and made[-1].closed            # 已經打開的系統音訊也關掉了
        assert not [t for t in threading.enumerate() if t.name in ("asr", "translate") and t.is_alive()]
        assert st.list_meetings() == before                    # 沒有留下空的會議
        assert not [d for d in (tmp_path / "data" / "meetings").iterdir() if d.is_dir() and not any(
            m["id"] == int(d.name) for m in before)]
    app2 = create_app(8765, "t0ken", device_probe=lambda: (_ for _ in ()).throw(OSError("音訊系統壞了")))
    with TestClient(app2, base_url="http://127.0.0.1:8765") as c:
        assert c.get("/api/devices", headers=H).json() == {"known": False, "error": "OSError: 音訊系統壞了"}


def test_skip_to_now_marks_transcript_and_leaves_audio_for_recovery(tmp_path):
    import threading

    gate = threading.Event()

    class Blocked(FakeRecognizer):
        def __call__(self, audio):
            gate.wait(10)                 # 辨識卡住，句子在佇列裡越積越多
            return super().__call__(audio)

    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    devices = capture.FileSet({"sys": wav})
    built = build_live(devices=devices, recognize=Blocked(), now=MeetingClock(20.0), segmenter_factory=seg_factory)
    built.runner.start()
    assert devices.done.wait(30)
    asr = built.runner.asr
    assert asr.lag() > 5 and len(asr.worker.pending()) >= 4
    skipped = asr.skip_to_now()            # 正在辨識的第一句照常做完，其餘丟掉
    gate.set()
    assert finish_live(built)
    try:
        segs = built.store.segments()
        assert [s["kind"] for s in segs].count("skip") == 1 and skipped["sys"] > 10
        skip = next(s for s in segs if s["kind"] == "skip")
        assert "略過" in skip["text"]
        assert len([s for s in segs if s["kind"] == "final"]) < 6
        assert not all(c["transcribed"] for c in built.store.audio_chunks())   # 會後可以補做
        res = recover(built.store, st.meeting_db(built.meeting_id).parent, FakeRecognizer(), segmenter_factory=seg_factory)
        assert len([s for s in built.store.segments() if s["kind"] in ("final", "recovered")]) == 6
        assert res["added"] >= 4
    finally:
        built.close()


def test_device_dropout_reopens_and_pads_the_gap():
    import threading
    import time

    clock = MeetingClock(10.0)

    class FlakyDevices:
        """第一次開啟只送 1 秒的聲音就斷掉；重開之後正常。"""
        watch = True
        sources = ("sys",)
        names = {"sys": "假裝置"}

        def __init__(self):
            self.opens = 0
            self.ev = threading.Event()
            self.done = threading.Event()

        def open(self, on_data, now):
            self.opens += 1
            self.ev = ev = threading.Event()
            blocks = 10 if self.opens == 1 else 10_000
            t0 = now()

            def run():
                for i in range(blocks):
                    target = t0 + (i + 1) * 0.1
                    while now() < target:
                        if ev.wait(0.002):
                            return
                    on_data("sys", bytes(3200), now())

            threading.Thread(target=run, daemon=True).start()
            return {"sys": (SR, 1)}

        def close(self):
            self.ev.set()

    events = []
    devices = FlakyDevices()
    built = build_live(devices=devices, recognize=FakeRecognizer(), now=clock, segmenter_factory=seg_factory)
    built.runner.asr.on_event = lambda kind, msg: events.append(kind)
    built.runner.start()
    try:
        end = time.time() + 10
        while devices.opens < 2 and time.time() < end:
            time.sleep(0.02)
        time.sleep(0.3)                                   # 重開後再收 3 秒（會議時間）
        asr = built.runner.asr
        assert devices.opens == 2 and asr.reopens == 1 and "device" in events
        # 斷掉的那段（約 2 秒）由時間軸補成靜音，暫存音檔的時間才接得上
        assert asr.tracks["sys"].clock.padded_sec == pytest.approx(2.0, abs=0.5)
        assert asr.tracks["sys"].clock.time_of(asr.tracks["sys"].clock.count) == pytest.approx(clock(), abs=0.5)
    finally:
        finish_live(built)
        built.close()


def test_resampler_48k_stereo_to_16k_mono():
    r = capture.Resampler(48000, 2)
    t = np.arange(48000 * 2) / 48000
    tone = (np.sin(2 * np.pi * 440 * t) * 10000).astype(np.int16)
    stereo = np.stack([tone, tone], axis=1).ravel()
    out = np.concatenate([r(stereo[i:i + 9600].tobytes()) for i in range(0, len(stereo), 9600)])  # 每 0.1 秒一塊
    assert abs(len(out) - 2 * SR) <= 64                   # 轉換器內部會留一小段
    assert 9000 < np.abs(out[SR // 2:SR]).max() <= 10001     # 兩聲道平均，音量不變


def test_clock_reset_starts_a_new_chunk(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        clock = StreamClock("sys")
        w = ChunkWriter(s, tmp_path / "audio", "sys", clock)
        n = SR // 10
        t = 0.0
        for _ in range(50):                                # 5 秒正常
            t += 0.1
            k = clock.count
            clock.place(n, t)
            w.write(np.zeros(n, np.int16), k)
        k = clock.count
        pad, reset = clock.place(SR, t + 0.1)              # 一次多來 0.9 秒：超前，重設起點
        assert reset
        w.roll(k)
        w.write(np.zeros(SR, np.int16), k)
        w.close(clock.count)
        rows = s.audio_chunks()
        assert len(rows) == 2 and rows[0]["t_end"] == pytest.approx(5.0)
        assert rows[1]["t_start"] == pytest.approx(5.0 - 0.9, abs=0.01)   # 新檔的時間跟著重設後的起點
        assert rows[1]["t_end"] == pytest.approx(t + 0.1, abs=0.01)
    finally:
        s.close()
