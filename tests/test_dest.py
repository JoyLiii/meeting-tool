"""一場會議的內容送到哪裡：開會時記下，會後只送到同一個地方；對不上、不知道的一律不送。

全部用假的模型，不連網。主機都是虛構的。
"""
import json
import time
from types import SimpleNamespace

import pytest

from meeting_tool import capture, dest
from meeting_tool import export as ex
from meeting_tool import store as st
from meeting_tool import summary as sm
from meeting_tool.build import build_live, finish_live
from meeting_tool.capture import MeetingClock
from meeting_tool.live import recover
from meeting_tool.recovered import after_recover

from test_after import H, app_for, client, seen
from test_analysis import FakeTranslate, ScriptLLM, data_dir  # noqa: F401  data_dir 是 autouse fixture
from test_live import FakeRecognizer, make_audio, seg_factory, write_wav
from test_recovered import make_meeting as make_recovered
from test_summary import FakeSummarizer
from test_summary import make_meeting as make_ended

COMPANY = {"provider": "company", "host": "llm.example.com", "model": "qwen-x"}
ANT = {"provider": "anthropic", "host": "api.anthropic.com", "model": "claude-haiku-5-5"}


def cloud(cls, d, **kw):
    """會把資料送到 d 的假模型（真的呼叫都記在 inputs，不連線）。"""
    m = cls(**kw)
    m.name, m.provider, m.sends_data = d["model"], d["provider"], True
    m.client = SimpleNamespace(base_url=f"https://{d['host']}/v1" if d["host"] else "")
    return m


def test_recorded_reads_old_new_and_broken_records():
    assert dest.recorded({"llm": "none"}) is None and dest.recorded({}) is None and dest.recorded({"llm": "recorded"}) is None
    assert dest.recorded({"llm": "claude-haiku-5-5"}) == ANT                       # 有這筆紀錄以前的會議
    assert dest.recorded({"llm": "qwen-x", "dest": json.dumps(COMPANY)}) == COMPANY
    broken = dest.recorded({"llm": "claude-haiku-5-5", "dest": "{壞掉"})
    assert broken["host"] == "" and dest.label(broken) == "不明的主機"               # 壞掉了不能當成 Anthropic
    assert not dest.same(broken, broken) and not dest.same(None, ANT)              # 不知道的主機不算同一個
    assert dest.same(ANT, {**ANT, "model": "claude-other"}) and not dest.same(COMPANY, {**COMPANY, "host": "b.example.com"})
    assert not dest.same(ANT, {**ANT, "provider": "company"})


def test_live_meeting_records_where_it_was_sent(tmp_path):
    def run(llm):
        wav = tmp_path / "talk.wav"
        write_wav(wav, make_audio())
        devices = capture.FileSet({"sys": wav})
        b = build_live(devices=devices, recognize=FakeRecognizer(), now=MeetingClock(20.0), llm=llm, segmenter_factory=seg_factory)
        b.runner.start()
        assert devices.done.wait(30) and finish_live(b)
        meta, status = b.store.meta(), dict(b.pipeline.status)
        b.close()
        return meta, status

    meta, status = run(cloud(ScriptLLM, COMPANY))
    assert json.loads(meta["dest"]) == COMPANY and status["dest"] == COMPANY
    meta, status = run(None)
    assert "dest" not in meta and status["dest"] is None


@pytest.mark.parametrize("was, now, ok", [
    (COMPANY, COMPANY, True), (ANT, ANT, True), (None, ANT, False),
    (COMPANY, ANT, False),                                      # 公司的會議不能補到 Claude
    (ANT, COMPANY, False), (COMPANY, {**COMPANY, "host": "other.example.com"}, False),
    (COMPANY, {**COMPANY, "host": ""}, False),
])
@pytest.mark.parametrize("part", ["both", "translate"])
def test_recovery_only_goes_back_to_the_same_place(was, now, ok, part):
    _, s = make_recovered()
    try:
        if was is not None:
            s.set_meta("dest", was)
        llm = cloud(ScriptLLM, now if part == "both" else was) if part == "both" or was else ScriptLLM()
        tr = cloud(FakeTranslate, now)
        before = len(s.items())
        if ok:
            assert after_recover(s, lambda: (llm, tr))["windows"] == 2 and llm.inputs and tr.inputs
        else:
            with pytest.raises(dest.DestMismatch, match="沒有把內容送過去"):
                after_recover(s, lambda: (llm, tr))
            assert llm.inputs == [] and tr.inputs == [] and len(s.items()) == before
            assert "recovered_analysis" not in s.meta()         # 之後連對了還可以再補
    finally:
        s.close()


def test_server_recover_never_sends_a_company_meeting_to_claude(tmp_path):
    mid, s = make_recovered()
    s.set_meta("dest", COMPANY)
    s.close()
    folder = st.meeting_db(mid).parent / "audio"
    folder.mkdir(exist_ok=True)
    write_wav(folder / "sys-0001.wav", make_audio())
    s = st.Store(st.meeting_db(mid))
    s.add_audio_chunk("sys", "audio/sys-0001.wav", 1000.0, 1030.0)
    s.close()
    llm, tr = cloud(ScriptLLM, ANT), cloud(FakeTranslate, ANT)
    app, _, _ = app_for(tmp_path)
    state = app.state.app
    state.cloud_factory = lambda: (llm, tr)
    msgs = []
    real = state.publish
    state.publish = lambda m: (msgs.append(m), real(m))
    with client(app) as c:
        assert c.post("/api/recover", json={"meeting_id": mid}, headers=H).status_code == 200
        end = time.monotonic() + 20
        while state.recovering is not None and time.monotonic() < end:
            time.sleep(0.02)
    text = " ".join(m.get("message", "") for m in msgs)
    assert "沒有補分析：這場開會時送到 llm.example.com，現在連到的是 Anthropic" in text
    assert "送到 Anthropic）" not in text and llm.inputs == [] and tr.inputs == []


# ---- 會後摘要 ----
def summary_app(tmp_path, *, key_host="api.anthropic.com", client_url="https://api.anthropic.com"):
    summ = FakeSummarizer()
    summ.client = SimpleNamespace(base_url=client_url)
    return (*app_for(tmp_path, summarizer=summ, key={"configured": True, "source": "keyring", "host": key_host})[:1], summ)


def test_summary_refuses_unknown_host(tmp_path):
    mid = make_ended()
    app, summ = summary_app(tmp_path, key_host="", client_url="")
    with client(app) as c:
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        assert est["host"] == "" and "查不到" in est["reason"]
        r = c.post(f"/api/meetings/{mid}/summary", json={**seen(est), "consent": True}, headers=H)
        assert r.status_code == 400 and "查不到" in r.json()["detail"] and summ.inputs == []


@pytest.mark.parametrize("change", [{"host": "api.other.example"}, {"model": "m2"}, {"host": ""}, {"host": None}])
def test_summary_must_go_where_the_user_confirmed(tmp_path, change):
    mid = make_ended()
    app, summ = summary_app(tmp_path)
    with client(app) as c:
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        body = {**seen(est), "consent": True, **change}
        r = c.post(f"/api/meetings/{mid}/summary", json={k: v for k, v in body.items() if v is not None}, headers=H)   # None：舊頁面沒有帶
        assert r.status_code == 409 and "變了" in r.json()["detail"] and summ.inputs == []


def test_company_meeting_needs_consent_before_a_claude_summary(tmp_path):
    mid = make_ended()
    s = st.Store(st.meeting_db(mid))
    s.set_meta("dest", COMPANY)
    assert sm.needs_consent(s.meta(), "api.anthropic.com")
    s.close()
    app, summ = summary_app(tmp_path)
    with client(app) as c:
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        assert est["needs_consent"] is True
        r = c.post(f"/api/meetings/{mid}/summary", json=seen(est), headers=H)
        assert r.status_code == 400 and summ.inputs == []


# ---- 匯出 ----
def test_export_says_where_it_went():
    def line(**meta):
        mid = make_ended()
        s = st.Store(st.meeting_db(mid))
        for k, v in meta.items():
            s.set_meta(k, v)
        s.close()
        return "\n".join(x for x in ex.render_markdown(mid).splitlines() if x.startswith(("- 資料去向", "> 這份紀錄")))

    text = line(llm="qwen-x", dest=COMPANY, screen_send="1")
    assert "送到 llm.example.com（qwen-x 分析與翻譯）" in text and "截圖也送給 qwen-x" in text
    assert "由本機語音辨識和 qwen-x 自動產生" in text
    assert "不連網" not in text and "Claude" not in text and "Anthropic" not in text
    assert "不連網" not in line(llm="qwen-x")                    # 沒有記下主機：不能寫成不連網
    assert "送到 Anthropic（Claude 分析與翻譯）" in line(llm="claude-haiku-5-5")
    assert "開會時不連網" in line(llm="none")


# ---- 辨識失敗的句子 ----
def test_failed_sentence_is_marked_and_recovered(tmp_path):
    class Flaky(FakeRecognizer):
        def __call__(self, audio):
            r = super().__call__(audio)
            if self.calls == 2:
                raise RuntimeError("CUDA out of memory")
            return r

    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    devices = capture.FileSet({"sys": wav})
    b = build_live(devices=devices, recognize=Flaky(), now=MeetingClock(20.0), segmenter_factory=seg_factory)
    b.runner.start()
    assert devices.done.wait(30) and finish_live(b)
    mid = b.meeting_id
    segs = b.store.segments()
    lost = [x for x in segs if x["kind"] == "skip"]
    assert len(lost) == 1 and "辨識失敗" in lost[0]["text"] and len(segs) == 6
    assert [c["transcribed"] for c in b.store.audio_chunks()] == [0, 1]      # 只有含那一句的檔要補
    b.close()
    s = st.Store(st.meeting_db(mid))
    try:
        rec = FakeRecognizer()
        res = recover(s, st.meeting_db(mid).parent, rec, segmenter_factory=seg_factory)
        assert res["added"] == 1 and rec.calls == 1                         # 只補失敗的那一句，其他的不重做
        got = next(x for x in s.segments() if x["kind"] == "recovered")
        assert got["t_start"] == pytest.approx(lost[0]["t_start"], abs=0.1)
        assert all(c["transcribed"] for c in s.audio_chunks())
    finally:
        s.close()


class FailAt(FakeRecognizer):
    """第 n 次辨識失敗。"""

    def __init__(self, *n):
        super().__init__()
        self.fail = n

    def __call__(self, audio):
        r = super().__call__(audio)
        if self.calls in self.fail:
            raise RuntimeError("CUDA out of memory")
        return r


def live(tmp_path, audio, rec):
    wav = tmp_path / "talk.wav"
    write_wav(wav, audio)
    devices = capture.FileSet({"sys": wav})
    b = build_live(devices=devices, recognize=rec, now=MeetingClock(20.0), segmenter_factory=seg_factory)
    b.runner.start()
    assert devices.done.wait(30) and finish_live(b)
    mid = b.meeting_id
    b.close()
    return mid


@pytest.mark.parametrize("bad", [(8,), (2,), (4, 5), (10,)])
def test_failed_sentence_inside_continuous_speech_is_fully_recovered(tmp_path, bad):
    """連續講話每 9 秒切一刀：補做時從前一個檔重新切，切點會移動；失敗的那一段還是要整段補回來、不重複。"""
    mid = live(tmp_path, make_audio([(1, 0), (100, 1), (2, 0)]), FailAt(*bad))
    s = st.Store(st.meeting_db(mid))
    try:
        lost = [x for x in s.segments() if x["kind"] == "skip"]
        assert len(lost) == len(bad)
        recover(s, st.meeting_db(mid).parent, FakeRecognizer(), segmenter_factory=seg_factory)
        segs = s.segments()
        got = [x for x in segs if x["kind"] == "recovered"]
        have = [x for x in segs if x["kind"] == "final"]
        for x in lost:
            covered = sum(max(0, min(g["t_end"], x["t_end"]) - max(g["t_start"], x["t_start"])) for g in got)
            assert covered > (x["t_end"] - x["t_start"]) - 0.15 and sm.filled(x, segs)
        assert all(min(g["t_end"], h["t_end"]) - max(g["t_start"], h["t_start"]) < 0.35 for g in got for h in have)
        assert sm.build_input(s)["gaps"] == []
    finally:
        s.close()
    md = ex.render_markdown(mid)
    assert md.count("辨識失敗的語音，會後已補做辨識") == len(bad) and "略過的語音" not in md


def test_filled_allows_a_slightly_earlier_start_but_needs_the_same_source():
    skip = {"source": "sys", "t_start": 80.288, "t_end": 82.368}
    rec = {"kind": "recovered", "source": "sys", "t_start": 80.272, "t_end": 82.384}
    assert sm.filled(skip, [rec])
    assert not sm.filled(skip, [{**rec, "source": "mic"}]) and not sm.filled(skip, [{**rec, "kind": "final"}])
    assert not sm.filled(skip, [{**rec, "t_start": 82.3, "t_end": 88.0}])       # 只是前後相鄰的下一句


def test_skipped_ranges_are_noted_before_the_jobs_leave_the_queue():
    import threading

    from meeting_tool.whisper_asr import ASRWorker, Job
    gate, seen_pending = threading.Event(), []
    w = ASRWorker(lambda a: (gate.wait(5), ("", {}))[1], lambda *a: None)
    try:
        for i in range(3):
            w.submit(Job("sys", None, i, i + 1, "pause", i * 10, i * 10 + 10))
        while w.current is None:
            time.sleep(0.01)
        jobs = w.skip(lambda js: seen_pending.append((len(js), len(w.q))))
        assert len(jobs) == 2 and seen_pending == [(2, 2)] and len(w.pending()) == 1
    finally:
        gate.set()
        w.stop()
