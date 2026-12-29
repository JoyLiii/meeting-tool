"""階段性的重點彙整：每三分鐘一段、晚到的句子、內容太少、斷網後補上、放棄、重播、會後補辨識、Claude 請求的組裝。

全部用假的模型與假的連線，不連網、不花錢。
"""
import json

import pytest

from meeting_tool import capture
from meeting_tool import store as st
from meeting_tool.analyzer import P3_4, BadOutput, LLMResult, Pipeline, RecordedLLM, Transient
from meeting_tool.build import attach_recap, build, build_live, finish_live
from meeting_tool.capture import MeetingClock
from meeting_tool.claude import RC_SCHEMA, RC_SYSTEM, ClaudeLLM
from meeting_tool.recap import MAX_CHARS, RECAP_VERSION, RecordedRecapper, Recapper, parse_recap
from meeting_tool.recovered import after_recover
from meeting_tool.replay import compare_items, run_replay

from test_analysis import EnglishRecognizer, FakeClient, FakeTranslate, ScriptLLM, data_dir, seg  # noqa: F401
from test_live import make_audio, seg_factory, write_wav

USAGE = {"input": 400, "cache_write": 0, "cache_read": 0, "output": 30}


class RecapLLM(ScriptLLM):
    """會整理重點的假模型。fail 裡的第幾次（從 1 起算）丟出斷網，bad 裡的第幾次回傳壞掉的格式。"""

    def __init__(self, fail=(), bad=()):
        super().__init__()
        self.recaps, self.fail, self.bad = [], set(fail), set(bad)

    def recap(self, inp):
        self.recaps.append(inp)
        n = len(self.recaps)
        if n in self.fail:
            raise Transient("APIConnectionError: Connection error.")
        if n in self.bad:
            return LLMResult("這不是 JSON", "claude-haiku-5-5", USAGE)
        first = inp["segments"][0]["seg_id"]
        out = {"points": [{"text": f"第 {n} 次整理，從第 {first} 句開始", "source_seg": first}]}
        return LLMResult(json.dumps(out, ensure_ascii=False), "claude-haiku-5-5", USAGE)


def talk(i, t, n=60):
    """一句 n 個字的話。時間用小數：重播時從資料庫讀回來也是小數。"""
    return {**seg(i, 0, (f"第 {i} 句在講示範系統的事情，" * 8)[:n]), "t_start": float(t), "t_end": float(t + 4)}


def ticks(p, start, end):
    for t in range(start, end + 1, 30):
        p.tick(float(t))


def ids(inp):
    return [s["seg_id"] for s in inp["segments"]]


def rows(store):
    return [(r["t"], r["t_start"], r["t_end"], r["source_seg"], r["text"]) for r in store.recaps()]


def test_recap_every_three_minutes_late_segments_and_finish(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        llm, msgs = RecapLLM(), []
        p = Pipeline(s, llm, msgs.append, version=P3_4)
        assert attach_recap(s, p, llm, msgs.append, title="週會") is not None
        assert s.meta()["recap"] == RECAP_VERSION and p.status["recap"] == RECAP_VERSION
        for i, t in [(1, 10), (2, 50), (3, 100), (4, 150)]:
            p.on_segment(talk(i, t))
        ticks(p, 30, 150)
        assert llm.recaps == []                       # 還沒滿三分鐘
        p.tick(180.0)
        assert [ids(x) for x in llm.recaps] == [[1, 2, 3, 4]]
        first = llm.recaps[0]
        assert set(first) == {"prompt_version", "title", "from", "to", "previous", "segments"}   # 沒有釘選檔案、專案、面板
        assert (first["prompt_version"], first["title"], first["from"], first["to"], first["previous"]) == (
            RECAP_VERSION, "週會", 10.0, 154.0, [])
        p.on_segment(talk(5, 170))                    # 辨識落後、過了三分鐘才到的句子：併進下一段
        p.on_segment(talk(6, 200))
        p.on_segment(talk(7, 300))
        ticks(p, 210, 330)
        assert len(llm.recaps) == 1                   # 同一個三分鐘不會為了晚到的一句再寫一次
        p.tick(360.0)
        assert ids(llm.recaps[1]) == [5, 6, 7]
        assert llm.recaps[1]["previous"] == [{"t_start": 10.0, "text": "第 1 次整理，從第 1 句開始"}]
        p.on_segment(talk(8, 370, 40))
        p.flush_rounds(390.0)                         # 會議結束：不滿三分鐘的最後一段也整理
        assert ids(llm.recaps[2]) == [8] and len(llm.recaps) == 3
        assert rows(s) == [(180.0, 10.0, 154.0, 1, "第 1 次整理，從第 1 句開始"),
                           (360.0, 170.0, 304.0, 5, "第 2 次整理，從第 5 句開始"),
                           (None, 370.0, 374.0, 8, "第 3 次整理，從第 8 句開始")]
        got = [m["recaps"][0]["text"] for m in msgs if m["type"] == "recaps"]
        assert got == [r[4] for r in rows(s)]         # 存檔之後才推送，一次一則
        assert s.snapshot()["recaps"] == s.recaps()
        assert p.status["usage"]["recap"] == {"input": 1200, "cache_write": 0, "cache_read": 0, "output": 90}
        assert (p.status["recaps"], p.status["recap_error"], p.status["recap_given_up"]) == (3, "", 0)
        assert all("previous" not in x and "recaps" not in x for x in llm.inputs)   # 分析的輸入不變，重點不回饋給分析
    finally:
        s.close()


def test_recap_waits_for_enough_content_and_skips_small_talk(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        llm = RecapLLM()
        p = Pipeline(s, llm, version=P3_4)
        r = attach_recap(s, p, llm)
        p.on_segment(talk(1, 20, 20))                 # 三分鐘只講了一句
        ticks(p, 30, 180)
        assert llm.recaps == []
        p.on_segment(talk(2, 200))
        p.on_segment(talk(3, 260))
        ticks(p, 210, 360)
        assert [ids(x) for x in llm.recaps] == [[1, 2, 3]]   # 太少的那一段併到下一段
        p.on_segment(talk(4, 370, 12))                # 結束前的一句寒暄
        p.on_segment(talk(5, 380))
        p.mark_dup(5, 4)                              # 麥克風錄到對方的聲音：不整理
        p.flush_rounds(390.0)
        assert len(llm.recaps) == 1 and r._pending == [] and len(s.recaps()) == 1
    finally:
        s.close()


def test_recap_outage_catches_up_in_order(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        llm = RecapLLM(fail={1, 2})
        p = Pipeline(s, llm, version=P3_4)
        attach_recap(s, p, llm)
        for i, t in [(1, 10), (2, 90)]:
            p.on_segment(talk(i, t))
        ticks(p, 30, 210)                             # 180 和 210 各試一次，都連不上
        assert len(llm.recaps) == 2 and s.recaps() == []
        assert p.status["recap_error"].startswith("offline:") and p.status["recap_given_up"] == 0
        for i, t in [(3, 200), (4, 290)]:
            p.on_segment(talk(i, t))
        ticks(p, 240, 360)                            # 240 恢復：先補第一段；360 再整理第二段
        assert [ids(x) for x in llm.recaps] == [[1, 2], [1, 2], [1, 2], [3, 4]]
        assert [r[1] for r in rows(s)] == [10.0, 200.0] and p.status["recap_error"] == ""
        assert [c["status"][:7] for c in s.recap_calls()] == ["offline", "offline", "ok", "ok"]   # 每次呼叫都有紀錄
    finally:
        s.close()


def test_recap_does_not_call_while_analysis_is_offline(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        llm, down = RecapLLM(), [True]
        r = Recapper(s, llm, is_offline=lambda: down[0])
        for i, t in [(1, 10), (2, 90), (3, 200), (4, 290)]:
            r.submit(talk(i, t))
        r.on_tick(360.0)
        assert llm.recaps == [] and r.error.startswith("offline:")   # 分析剛連不上：不再等一次逾時
        down[0] = False
        r.on_tick(390.0)
        assert [ids(x) for x in llm.recaps] == [[1, 2], [3, 4]]      # 恢復後依三分鐘一段、由舊到新補上
    finally:
        s.close()


def test_recap_gives_up_after_bad_outputs(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        llm = RecapLLM(bad={1, 2})
        p = Pipeline(s, llm, version=P3_4)
        attach_recap(s, p, llm)
        for i, t in [(1, 10), (2, 90), (3, 200), (4, 290)]:
            p.on_segment(talk(i, t))
        ticks(p, 30, 180)
        assert p.status["recap_error"].startswith("bad_output:") and p.status["recap_given_up"] == 0
        ticks(p, 210, 210)                            # 第二次還是壞的：放棄這一段
        assert p.status["recap_given_up"] == 1 and s.recaps() == []
        ticks(p, 240, 360)
        assert [ids(x) for x in llm.recaps] == [[1, 2], [1, 2], [3, 4]]   # 放棄的不再試，後面的照常
        assert len(s.recaps()) == 1 and p.status["recap_given_up"] == 1
        assert p.status["usage"]["recap"]["input"] == 1200   # 格式錯的那兩次也有花錢
    finally:
        s.close()


def test_parse_recap():
    raw = json.dumps({"points": [
        {"text": "  決定先修 CI，\n下週再談  ", "source_seg": 3},
        {"text": "已經寫過的重點", "source_seg": 3},
        {"text": "字" * (MAX_CHARS + 1), "source_seg": 3},
        {"text": "出處不在這一段", "source_seg": 99},
        {"text": "第三則不收", "source_seg": 4}]}, ensure_ascii=False)
    assert parse_recap(raw, {3, 4}, ["已經寫過的重點"]) == [
        {"text": "決定先修 CI， 下週再談", "source_seg": 3}, {"text": "出處不在這一段", "source_seg": None}]
    assert parse_recap('{"points": []}', {1}) == []    # 這一段沒有值得記的：可以是空的
    for bad in ("不是 JSON", '{"items": []}', '{"points": "x"}'):
        with pytest.raises(BadOutput):
            parse_recap(bad, {1})


def test_recap_replays_without_calling_the_model(tmp_path):
    a, b = st.Store(tmp_path / "a.db"), st.Store(tmp_path / "b.db")
    try:
        llm = RecapLLM(fail={2})
        p = Pipeline(a, llm, version=P3_4)
        attach_recap(a, p, llm)
        for i, t in [(1, 10), (2, 90), (3, 200), (4, 290), (5, 370)]:
            p.on_segment(talk(i, t))
        ticks(p, 30, 360)
        p.flush_rounds(390.0)
        p.finish()
        assert len(a.recaps()) == 3 and len(a.recap_calls()) == 4
        msgs = []
        q = Pipeline(b, RecordedLLM(a), msgs.append, version=P3_4)
        q.recapper = RecordedRecapper(b, a, publish=msgs.append,
                                      add_usage=lambda model, usage: q.add_usage("recap", model, usage))
        run_replay(a.segments(), q)
        assert rows(b) == rows(a) and compare_items(a.items(), b.items())
        assert [c["status"] for c in b.recap_calls()] == [c["status"] for c in a.recap_calls()]
        assert q.status["usage"]["recap"] == p.status["usage"]["recap"]
        order = [m["type"] for m in msgs if m["type"] in ("recaps", "segment")]
        assert order.count("recaps") == 3 and order.index("recaps") == 2   # 第一則在前兩句之後（第 180 秒），不是一開始就全部出現
    finally:
        a.close()
        b.close()


def test_live_meeting_with_recap_replays_identically(tmp_path):
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    llm = RecapLLM()
    built = build_live(devices=capture.FileSet({"sys": wav}), recognize=EnglishRecognizer(), now=MeetingClock(20.0),
                       title="測試", llm=llm, translate=FakeTranslate(), glossary="llm", segmenter_factory=seg_factory)
    built.runner.start()
    assert built.runner.asr.devices.done.wait(30)
    assert finish_live(built)
    try:
        segs, items, recaps = built.store.segments(), built.store.items(), rows(built.store)
        assert built.store.meta()["recap"] == RECAP_VERSION
        assert len(recaps) == 1 and ids(llm.recaps[0]) == [x["seg_id"] for x in segs]   # 會議不到三分鐘：結束時整理一次
        assert recaps[0][0] is not None                # 記下當時的會議時間，重播時在同一個時間出現
    finally:
        built.close()
    rb = build("replay", source_id=built.meeting_id)
    try:
        assert rb.pipeline.status["recap"] == "recorded"
        run_replay(segs, rb.pipeline)
        assert compare_items(items, rb.store.items()) and rows(rb.store) == recaps
    finally:
        rb.close()
    plain = build_live(devices=capture.FileSet({"sys": wav}), recognize=EnglishRecognizer(), now=MeetingClock(20.0),
                       title="測試", llm=ScriptLLM(), segmenter_factory=seg_factory)
    try:   # 模型不會整理重點（不連網的模式）：不掛、不記
        assert plain.pipeline.recapper is None and "recap" not in plain.store.meta() and plain.pipeline.status["recap"] == ""
    finally:
        plain.close()


def test_recovered_sentences_get_recapped_once():
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    try:
        for k, v in {"title": "週會", "mode": "live", "llm": "script", "prompt_version": P3_4}.items():
            s.set_meta(k, v)
        live = RecapLLM()
        p = Pipeline(s, live, version=P3_4)
        attach_recap(s, p, live, title="週會")
        for i, t in [(1, 10), (2, 20)]:
            p.on_segment(talk(i, t))
        p.tick(30.0)
        p.flush_rounds(60.0)
        p.finish()
        assert len(s.recaps()) == 1
        for i, t in [(10, 200), (11, 260), (12, 400), (13, 460)]:   # 會後補辨識的句子，分在兩個三分鐘
            s.add_segment({**talk(i, t), "kind": "recovered"})
        s.add_segment({**talk(14, 470), "kind": "recovered", "dup_of": 13})
        llm = RecapLLM()
        res = after_recover(s, lambda: (llm, None))
        assert res["recaps"] == 2 and [ids(x) for x in llm.recaps] == [[10, 11], [12, 13]]   # 已經整理過的、重複的不送
        assert llm.recaps[0]["previous"] == [{"t_start": 10.0, "text": "第 1 次整理，從第 1 句開始"}]
        assert [r["t_start"] for r in s.recaps()] == [10.0, 200.0, 400.0]
        assert after_recover(s, lambda: (_ for _ in ()).throw(AssertionError("不該再呼叫"))) is None
    finally:
        s.close()


def test_recovery_does_not_recap_meetings_that_had_none():
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    try:
        for k, v in {"title": "週會", "mode": "live", "llm": "script", "prompt_version": P3_4}.items():
            s.set_meta(k, v)
        for i, t in [(10, 200), (11, 260)]:
            s.add_segment({**talk(i, t), "kind": "recovered"})
        llm = RecapLLM()
        res = after_recover(s, lambda: (llm, None))
        assert res["recaps"] == 0 and llm.recaps == [] and s.recaps() == []   # 當時沒有重點彙整的會議：不補
    finally:
        s.close()


def test_claude_recap_request():
    inp = {"prompt_version": RECAP_VERSION, "title": "週會", "from": 180.0, "to": 355.0,
           "previous": [{"t_start": 5.0, "text": "決定先修 CI"}],
           "segments": [{"seg_id": 7, "source": "sys", "t_start": 181.0, "text": "we should run tests in parallel"},
                        {"seg_id": 8, "source": "mic", "t_start": 200.0, "text": "好，我來改"}]}
    c = FakeClient('{"points": [{"text": "測試改成平行跑，你負責改", "source_seg": 8}]}')
    res = ClaudeLLM(c).recap(inp)
    assert c.kw["model"] == "claude-haiku-5-5" and c.opts == {"timeout": 30.0}
    assert c.kw["system"] == [{"type": "text", "text": RC_SYSTEM, "cache_control": {"type": "ephemeral"}}]
    assert c.kw["output_config"] == {"effort": "low", "format": {"type": "json_schema", "schema": RC_SCHEMA}}
    user = c.kw["messages"][0]["content"]
    assert user == ("## 會議主題\n\n週會\n\n## 前面幾段的重點（已經顯示，不要重複）\n\n- 00:05 決定先修 CI\n\n"
                    "## 這一段的逐字稿（03:00–05:55）\n\n[seg 7 | 03:01] we should run tests in parallel\n"
                    "[seg 8 | 03:20] 我：好，我來改")
    assert parse_recap(res.raw, {7, 8}) == [{"text": "測試改成平行跑，你負責改", "source_seg": 8}]
    assert res.usage == {"input": 100, "cache_write": 0, "cache_read": 40, "output": 20}
    with pytest.raises(BadOutput):
        ClaudeLLM(c).recap({**inp, "prompt_version": "rc-0"})
