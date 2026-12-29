import pytest

from meeting_tool import glossary as gl
from meeting_tool.asr import make_segment
from meeting_tool.build import build
from meeting_tool.replay import compare_items, run_replay


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETING_TOOL_DATA", str(tmp_path))
    return tmp_path


def terms(m, text):
    return [e.term for e, _ in m.find(text)]


def test_llm_glossary_loads():
    entries = gl.load("llm")
    assert len(entries) >= 50
    assert all(len(e.gloss) <= gl.MAX_GLOSS for e in entries)


def test_matching_rules():
    m = gl.Matcher(gl.load("llm"))
    # 複數、空格與連字號、中文寫法都算
    assert terms(m, "two LLMs and a multi agent setup") == ["LLM", "multi-agent"]
    assert terms(m, "這個大型語言模型會產生幻覺") == ["LLM", "hallucination"]
    assert terms(m, "nondeterministic") == ["non-deterministic"]
    # 長的詞優先，比到的範圍不再拿來比短的詞
    assert terms(m, "prompt injection in the system prompt") == ["prompt injection", "system prompt"]
    assert terms(m, "non-deterministic") == ["non-deterministic"]
    assert terms(m, "Claude Code") == ["Claude Code"]
    # 前後接著別的英文字母就不算
    assert terms(m, "agentic evaluation in ChatGPT") == ["agentic", "ChatGPT"]
    # 網址、套件路徑、程式名稱裡的字不算；句尾的句點不影響
    assert terms(m, "see example.org/llm/agent and agent.Client") == []
    assert terms(m, "count the token. Then the LLM.") == ["token", "LLM"]


def test_cap_queue_and_expiry():
    m = gl.Matcher(gl.load("llm"), per_round=2, queue_sec=90)
    seg = {"seg_id": 1, "t_start": 0.0, "text": "LLM agent token prompt"}
    first = m.feed([seg], 30)
    assert [c["term"] for c in first] == ["LLM", "agent"]
    assert first[0]["text"].startswith("LLM：") and first[0]["kind"] == "glossary" and first[0]["source_seg"] == 1
    assert [c["term"] for c in m.feed([], 60)] == ["token", "prompt"]
    # 顯示過的不再顯示
    assert m.feed([{"seg_id": 2, "t_start": 61.0, "text": "another LLM"}], 90) == []
    # 排隊太久就放棄，之後再聽到會重新排隊
    m2 = gl.Matcher(gl.load("llm"), per_round=1, queue_sec=90)
    m2.feed([{"seg_id": 1, "t_start": 0.0, "text": "LLM token"}], 30)
    assert m2.feed([], 120) == []
    assert [c["term"] for c in m2.feed([{"seg_id": 5, "t_start": 130.0, "text": "token"}], 150)] == ["token"]
    # 模型解釋過的名詞，名詞表就不再顯示
    m3 = gl.Matcher(gl.load("llm"))
    m3.mark_known("tokens")
    assert m3.feed([{"seg_id": 1, "t_start": 0.0, "text": "token"}], 30) == []


def test_pipeline_shows_cards_and_replay_keeps_them():
    segs = [make_segment(1, "sys", 0.0, 5.0, "We use an LLM agent"),
            make_segment(2, "sys", 40.0, 45.0, "it counts every token"),
            make_segment(3, "sys", 70.0, 75.0, "the LLM again")]
    b = build("fake", title="來源", glossary="llm")
    run_replay(segs, b.pipeline)
    items, mid = b.store.items(), b.meeting_id
    assert b.store.meta()["glossary"] == "llm"
    b.close()
    cards = [it for it in items if it["kind"] == "glossary"]
    assert [c["text"].split("：")[0] for c in cards] == ["LLM", "agent", "token"]
    # 重播沒指定名詞表時沿用來源的設定，結果一樣
    r = build("replay", source_id=mid, title="重播")
    run_replay(segs, r.pipeline)
    assert compare_items(r.store.items(), items)
    r.close()
