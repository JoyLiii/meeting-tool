"""會後補辨識的句子補分析、補翻譯：分段、還原狀態、只補一次、重播對得上、不連網的會議不補。

全部用假的模型與假的翻譯，不連網、不花錢。
"""
import json

from meeting_tool import store as st
from meeting_tool.analyzer import P3_4, Pipeline
from meeting_tool.build import build
from meeting_tool.claude import render_user
from meeting_tool.recovered import after_recover, passes
from meeting_tool.replay import run_replay

from test_analysis import FakeTranslate, ScriptLLM, data_dir, seg  # noqa: F401  data_dir 是 autouse fixture


def make_meeting():
    """一場用「Claude」分析過的會議：前 60 秒正常分析，之後的句子是會後補辨識的。"""
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    for k, v in {"title": "週會", "mode": "live", "llm": "script", "prompt_version": P3_4, "translate": "fake-tr"}.items():
        s.set_meta(k, v)
    p = Pipeline(s, ScriptLLM(), version=P3_4)
    for i in range(1, 5):   # 時間用小數：重播時從資料庫讀回來也是小數，輸入的雜湊才對得上
        p.on_segment({**seg(i, 0), "t_start": float(i * 12), "t_end": float(i * 12 + 4)})
    p.tick(30.0)
    p.flush_rounds(60.0)
    p.finish()
    for i, t in [(10, 200.0), (11, 230.0), (12, 250.0), (13, 400.0)]:   # 兩個三分鐘：第 1 段 3 句、第 2 段 1 句
        s.add_segment({**seg(i, t), "t_start": t, "t_end": t + 4.0, "kind": "recovered"})
    s.add_segment({**seg(14, 410.0), "t_start": 410.0, "t_end": 414.0, "kind": "recovered", "dup_of": 13})   # 重複的不補
    return mid, s


def test_recovered_sentences_get_analyzed_translated_and_replayed():
    mid, s = make_meeting()
    live_items = s.items()
    llm, tr = ScriptLLM(), FakeTranslate()
    res = after_recover(s, lambda: (llm, tr))
    assert (res["windows"], res["failed"], res["translate"], res["translated"]) == (2, 0, 4, 4)
    first, second = llm.inputs
    assert [x["seg_id"] for x in first["segments"]] == [10, 11, 12] and [x["seg_id"] for x in second["segments"]] == [13]
    assert first["catchup"] == {"from": 200.0, "to": 254.0, "why": "recovered"} and first["round_t"] == 360.0
    assert [x["id"] for x in first["panel"]] == [i["id"] for i in live_items if i["block"] != "tech"]   # 面板從資料庫還原
    assert first["explained"] == [i["text"].split("：")[0] for i in live_items if i["block"] == "tech"] != []   # 名詞也是
    assert [x["seg_id"] for x in second["context"]] == []   # 400 秒之前 90 秒內沒有別的句子
    new = [i for i in s.items() if i["kind"] == "recovered"]
    assert res["items"] == len(new) and {i["source_t"] for i in new} == {200.0, 400.0}
    assert set(s.translations()) == {10, 11, 12, 13} and tr.inputs[0]["title"] == "週會"
    assert passes(s) == [{"upto": 14, "windows": 2, "items": len(new), "failed": 0, "translate": 4}]
    assert after_recover(s, lambda: (_ for _ in ()).throw(AssertionError("不該再呼叫"))) is None   # 補過就不再補
    text = render_user(first)[-1]["text"]
    assert "（這段是 03:20–04:14 會議中沒辨識到、會後才補做辨識的內容，現在補上；照平常的規則寫。）" in text
    segs = s.segments()
    src_items = [(i["block"], i["text"], i["kind"], i["source_t"]) for i in s.items()]
    s.close()
    # 重播：會後補分析照樣重做（輸出用來源存下的），補翻譯也照樣出現
    b = build("replay", source_id=mid)
    try:
        run_replay(segs, b.pipeline)
        assert [(i["block"], i["text"], i["kind"], i["source_t"]) for i in b.store.items()] == src_items
        assert set(b.store.translations()) == {10, 11, 12, 13}
        assert json.loads(b.store.meta()["recovered_analysis"])[0]["upto"] == 14
    finally:
        b.close()


def test_meetings_without_claude_are_not_sent():
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    try:
        s.set_meta("llm", "none")
        s.set_meta("prompt_version", "p1-0")
        s.add_segment({**seg(1, 10.0), "kind": "recovered"})
        assert after_recover(s, lambda: (_ for _ in ()).throw(AssertionError("不連網的會議不該送出"))) is None
    finally:
        s.close()
