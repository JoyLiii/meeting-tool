"""會後摘要（sm-1）的輸入、程式把關、呼叫與存檔、重播沿用，以及匯出（ex-1）。

不連網：Claude 換成假的 summarizer 或假的串流 client。
"""
import json
import time
from datetime import datetime, timedelta, timezone

from types import SimpleNamespace

import pytest

from meeting_tool import export as ex
from meeting_tool import store as st
from meeting_tool import summary as sm
from meeting_tool.analyzer import BadOutput, LLMResult, Transient, input_hash
from meeting_tool.asr import make_segment


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETING_TOOL_DATA", str(tmp_path / "data"))
    return tmp_path


LINES = [
    ("sys", "大家好，週會開始，先確認上次的待辦事項，再看這個月要辦的活動。"),
    ("sys", "範例平台的操作手冊新版已經改完了，下週一發布好了。"),
    ("sys", "不對，下週一是 walkthrough，我講錯了，是下週四發布，上午十點以後。"),
    ("mic", "那報名表單我來處理，我會把 SampleApp 的步驟整理成文件。"),
    ("sys", "小華負責場地佈置，週三前要完成，活動前要彩排一次。"),
    ("sys", "問卷要不要改成活動當天發？這個我們再討論，先不要動。"),
    ("sys", "市範看板前面的座位怎麼安排，總務那邊還沒有回覆，目前沒有結論。"),
    ("sys", "測試帳號的密碼 Qwe67890!x，大家先用這個登入看看。"),
    ("mic", "錄音的時候不要念密碼啦，等一下再個別傳給大家。"),
    ("sys", "報名超過五十人就分成兩梯次，確定之後寄信通知，這個就這樣決定。"),
    ("sys", "好，那今天就先到這裡，下週四發布前我們再對一次清單。"),
]


def make_meeting(lines=LINES, *, title="週會", llm="claude-haiku-5-5", mode="live", ended=True, terms=None,
                 marks=(), asks=(), extra=()):
    """直接寫一場會議的資料庫：每句 10 秒一句。marks、asks 是 (t, 文字)；extra 是額外的句子（暫停、略過、補辨識）。"""
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    try:
        s.set_meta("title", title)
        s.set_meta("mode", mode)
        s.set_meta("llm", llm)
        s.set_meta("started_at", "2026-12-19T06:00:00+00:00")
        if ended:
            s.set_meta("ended_at", "2026-12-19T07:00:00+00:00")
        if terms is not None:
            s.set_meta("terms", list(terms))
        for i, (src, text) in enumerate(lines):
            s.add_segment(make_segment(i + 1, src, i * 10.0, i * 10.0 + 8.0, text))
        for seg in extra:
            s.add_segment(seg)
        for t, note in marks:
            s.add_action("mark", {"note": note}, t)
        for t, text in asks:
            s.add_action("ask", {"text": text}, t)
    finally:
        s.close()
    return mid


def open_store(mid, readonly=False):
    return st.Store(st.meeting_db(mid), readonly=readonly)


def good_output(**over):
    d = {
        "overview": [{"text": "操作手冊新版下週四發布", "segs": [3]}],
        "topics": [{"title": "操作手冊發布", "start_seg": 2, "points": [{"text": "發布日從週一改成週四", "segs": [2, 3]}]},
                   {"title": "開場", "start_seg": 1, "points": [{"text": "先確認上次的待辦", "segs": [1]}]}],
        "decisions": [{"text": "下週四上午十點以後發布", "certainty": "firm", "segs": [3]},
                      {"text": "問卷改成活動當天發", "certainty": "maybe", "segs": [6]}],
        "todos": [{"task": "整理 SampleApp 操作文件", "owner": "你", "due": "", "segs": [4]},
                  {"task": "佈置場地", "owner": "小華", "due": "週三前", "segs": [5]},
                  {"task": "通知總務", "owner": "阿強", "due": "明天", "segs": [7]}],
        "open_questions": [{"text": "座位怎麼安排", "segs": [7]}],
        "marks": [{"n": 1, "text": "發布日改了", "segs": [3]}],
        "spelling": [{"heard": "市範看板", "written": "示範看板", "segs": [7]}],
        "transcript_notes": [],
    }
    d.update(over)
    return json.dumps(d, ensure_ascii=False)


USAGE = {"input": 20000, "cache_write": 0, "cache_read": 0, "output": 6000}


class FakeSummarizer:
    name = sm.SUMMARY_MODEL
    provider = "anthropic"
    sends_data = True
    client = SimpleNamespace(base_url="https://api.anthropic.com")   # 不會連線，只給程式看會送到哪一台

    def __init__(self, raw=None, exc=None):
        self.raw, self.exc, self.inputs = raw, exc, []

    def request(self, inp):
        return {"model": inp["model"], "effort": inp["effort"], "max_tokens": sm.MAX_TOKENS}

    def summarize(self, inp, on_progress=None):
        self.inputs.append(inp)
        if on_progress is not None:
            on_progress("writing", 12, 1.0)
        if self.exc is not None:
            raise self.exc
        return LLMResult(self.raw if self.raw is not None else good_output(), inp["model"], USAGE)


# ---- 輸入 ----
def test_build_input_contents_and_masking():
    pause = {**make_segment(90, "sys", 200.0, 260.0, "（暫停 60 秒）"), "kind": "pause"}
    skip = {**make_segment(91, "sys", 300.0, 330.0, "（略過 30 秒）"), "kind": "skip"}
    skip2 = {**make_segment(92, "sys", 400.0, 420.0, "（略過 20 秒）"), "kind": "skip"}
    rec = {**make_segment(93, "sys", 405.0, 410.0, "補辨識出來的一句話。"), "kind": "recovered"}
    dup = {**make_segment(94, "mic", 0.5, 7.0, "大家好"), "dup_of": 1}
    mid = make_meeting(terms=["SampleApp", "示範看板"], marks=[(25.0, "回去再查一次"), (5.0, "")],
                       asks=[(30.0, "walkthrough 是什麼？")], extra=[pause, skip, skip2, rec, dup])
    s = open_store(mid)
    try:
        inp = sm.build_input(s, note="  重點放在\n發布時程 ")
        again = sm.build_input(s, note="重點放在 發布時程")
    finally:
        s.close()
    assert inp["prompt_version"] == "sm-1" and inp["model"] == "claude-opus-5-5" and inp["effort"] == "medium"
    assert inp["title"] == "週會" and inp["terms"] == ["SampleApp", "示範看板"] and inp["note"] == "重點放在 發布時程"
    assert input_hash(inp) == input_hash(again)                    # 備註的空白不影響
    ids = [x["seg_id"] for x in inp["segments"]]
    assert 94 not in ids and 90 not in ids and 91 not in ids       # 重複、暫停、略過的不算逐字稿
    assert ids == sorted(ids, key=lambda i: next(x["t_start"] for x in inp["segments"] if x["seg_id"] == i))
    assert 93 in ids
    texts = {x["seg_id"]: x["text"] for x in inp["segments"]}
    assert texts[8] == sm.MASKED and "Qwe67890" not in json.dumps(inp, ensure_ascii=False)
    assert sm.masked_count(inp) == 1
    assert inp["gaps"] == [{"kind": "pause", "from": 200.0, "to": 260.0}, {"kind": "skip", "from": 300.0, "to": 330.0}]
    assert [(m["n"], m["t"], m["note"]) for m in inp["marks"]] == [(1, 5.0, ""), (2, 25.0, "回去再查一次")]
    assert inp["questions"] == [{"t": 30.0, "text": "walkthrough 是什麼？"}]
    assert inp["duration"] == 420.0 and inp["mic_only"] is False


def test_secret_line_spoken_passwords():
    assert sm.secret_line("測試帳號的密碼 Qwe67890!x")
    assert sm.secret_line("the password is hunter2")
    assert sm.secret_line("api key 是 sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789")
    for ok in ("密碼要記得改", "密碼長度要 12 位", "我們用 password 登入", "password policy 要改", "密碼 2FA 設定"):
        assert not sm.secret_line(ok), ok
    for bad in ("密碼就是 Qwe67890!x", "password for staging is Qwe67890!x", "密碼設定成 Qwe67890", "PIN 是 7531",
                "密碼是 123456", "wifi 密碼 abcd1234"):                        # 其他常見的講法
        assert sm.secret_line(bad), bad
    for ok in ("密碼政策 2020 年改過", "pin 住這個 issue", "spinning 2020", "password reset 流程在 v2 改了",
               "密碼錯三次會鎖 30 分鐘"):
        assert not sm.secret_line(ok), ok


def test_user_typed_text_is_masked_too():
    """開會時不連網的會議，★ 的備註、提問、主題、專有名詞、這次的備註也是第一次送出：一樣遮。"""
    pw = "staging 密碼：Qwe67890!x"
    mid = make_meeting(title="週會 " + pw, llm="none", terms=["SampleApp", "密碼是 Qwe67890!x"], marks=[(25.0, pw)],
                       asks=[(30.0, pw)])
    s = open_store(mid)
    try:
        inp = sm.build_input(s, note=pw)
        from meeting_tool.claude import render_summary
        assert "Qwe67890" not in render_summary(inp) and "Qwe67890" not in json.dumps(inp, ensure_ascii=False)
        assert sm.masked_count(inp) == 1 + 5                      # 逐字稿 1 句，加上主題、專有名詞、★、提問、備註
        assert inp["terms"][0] == "SampleApp"
    finally:
        s.close()


def test_needs_consent_and_estimate():
    assert not sm.needs_consent({"llm": "claude-haiku-5-5"}, "api.anthropic.com")
    assert sm.needs_consent({"llm": "none"}, "api.anthropic.com")
    assert sm.needs_consent({"llm": "transcript-import"}, "api.anthropic.com")
    assert sm.needs_consent({"llm": "claude-haiku-5-5"}, "proxy.example.com")
    mid = make_meeting()
    s = open_store(mid)
    try:
        inp = sm.build_input(s)
        assert sm.content_hash(s) == input_hash(inp)
    finally:
        s.close()
    e = sm.estimate(inp)
    assert e["segments"] == len(LINES) and e["masked"] == 1 and e["tokens_in"] > sm.SYSTEM_TOKENS
    assert 0 < e["usd_low"] < e["usd_high"]
    assert sm.too_short_or_long(inp) is None
    assert sm.too_short_or_long({**inp, "segments": inp["segments"][:2]}) == "逐字稿太短，不需要摘要"


# ---- 程式把關 ----
def _inp(**kw):
    mid = make_meeting(marks=[(25.0, "")], **kw)
    s = open_store(mid)
    try:
        return sm.build_input(s)
    finally:
        s.close()


def test_parse_summary_keeps_valid_and_checks_sources():
    inp = _inp()
    data, dropped = sm.parse_summary(good_output(), inp)
    assert [d["certainty"] for d in data["decisions"]] == ["firm", "tentative"]   # 不認得的當作「可能」
    assert data["decisions"][0]["t"] == 20.0
    todos = {t["task"]: t for t in data["todos"]}
    assert todos["整理 SampleApp 操作文件"]["owner"] == "你"                      # 引用的是麥克風那一句
    assert todos["佈置場地"]["owner"] == "小華" and todos["佈置場地"]["due"] == "週三前"
    assert todos["通知總務"]["owner"] == "" and todos["通知總務"]["due"] == ""   # 原文附近沒有：清掉
    assert dropped["owner_cleared"] == 1 and dropped["due_cleared"] == 1
    assert [t["title"] for t in data["topics"]] == ["開場", "操作手冊發布"]       # 依時間排
    assert data["spelling"] == [{"heard": "市範看板", "written": "示範看板", "segs": [7], "t": 60.0}]
    assert data["marks"][0]["n"] == 1


def test_parse_summary_drops_bad_items():
    inp = _inp()
    raw = good_output(
        overview=[{"text": "沒有出處", "segs": [999]}, {"text": "沒有引用", "segs": []}, {"text": "x" * 400, "segs": [1]},
                  {"text": "密碼是 Qwe67890!x", "segs": [8]}, {"text": "在 seg 3 決定發布日", "segs": [3, 3, 2]}],
        marks=[{"n": 7, "text": "沒有這個標記", "segs": [3]}, {"n": 1, "text": "發布日", "segs": [3]},
               {"n": 1, "text": "重複", "segs": [3]}],
        spelling=[{"heard": "不存在的詞", "written": "X", "segs": [7]}, {"heard": "市範看板", "written": "市範看板", "segs": [7]},
                  {"heard": "", "written": "示範看板", "segs": [7]}, {"heard": "Demo Board", "written": "demoboard", "segs": [7]}],
        topics=[{"title": "沒有重點", "start_seg": 1, "points": []},
                {"title": "起點不對", "start_seg": 999, "points": [{"text": "發布", "segs": [3]}]}],
    )
    data, dropped = sm.parse_summary(raw, inp)
    assert [o["text"] for o in data["overview"]] == ["在 00:20 決定發布日"]       # 「seg 3」換成時間
    assert data["overview"][0]["segs"] == [3, 2]                                 # 去掉重複
    assert dropped["no_source"] == 2 and dropped["too_long"] == 1 and dropped["secret"] == 1
    assert dropped["bad_mark"] == 2 and dropped["bad_spelling"] == 2   # 只差空白、大小寫的兩則不列出、也不算略過
    assert data["spelling"] == []
    assert [m["text"] for m in data["marks"]] == ["發布日"]
    assert data["topics"] == [{"title": "起點不對", "start_seg": 3, "t": 20.0,
                               "points": [{"text": "發布", "segs": [3], "t": 20.0}]}]


def test_parse_summary_rejects_bad_json_and_empty():
    inp = _inp()
    with pytest.raises(BadOutput):
        sm.parse_summary("not json", inp)
    with pytest.raises(BadOutput):
        sm.parse_summary(json.dumps({"overview": []}), inp)
    empty = {k: [] for k in sm.LISTS}
    with pytest.raises(BadOutput, match="空的"):
        sm.parse_summary(json.dumps(empty), inp)
    with pytest.raises(BadOutput, match="空的"):   # 每一則都沒有出處，也是空的
        sm.parse_summary(json.dumps({**empty, "overview": [{"text": "a", "segs": [999]}]}), inp)


def test_owner_you_needs_mic_or_you_nearby():
    lines = [("sys", "今天先講部署的事情，大家看一下清單，這一段只有對方在講話。" * 2)] * 12 + [("sys", "說明文件要更新，誰有空再弄。")]
    inp = _inp(lines=lines)
    raw = good_output(todos=[{"task": "更新說明文件", "owner": "你", "due": "", "segs": [13]}], marks=[], spelling=[],
                      decisions=[], topics=[], open_questions=[])
    data, dropped = sm.parse_summary(raw, inp)
    assert data["todos"][0]["owner"] == "" and dropped["owner_cleared"] == 1


def test_owner_you_and_due_look_only_at_cited_and_adjacent_sentences():
    """一分鐘內有人說「你們」不算；期限也要在引用的句子或前後一句。只用麥克風的會議，麥克風的句子不能當證據。"""
    lines = [("sys", "你們先看一下上週的清單，有問題再提出來。"), ("sys", "第二項是監控，大家都看過了。"),
             ("sys", "第三項是報表，下個月再說。"), ("sys", "小華負責場地佈置，活動前要完成。"),
             ("sys", "週三前要彩排一次。")]
    raw = good_output(todos=[{"task": "佈置場地", "owner": "你", "due": "週三前", "segs": [4]},
                             {"task": "彩排", "owner": "", "due": "下週一", "segs": [4]}],
                      marks=[], spelling=[], decisions=[], topics=[], open_questions=[], overview=[{"text": "x", "segs": [1]}])
    data, dropped = sm.parse_summary(raw, _inp(lines=lines))
    assert [(t["owner"], t["due"]) for t in data["todos"]] == [("", "週三前"), ("", "")]
    assert dropped["owner_cleared"] == 1 and dropped["due_cleared"] == 1
    mic = [("mic", "場地要有人佈置。"), ("mic", "好，活動前要完成。")]
    raw = good_output(todos=[{"task": "佈置場地", "owner": "你", "due": "", "segs": [1]}], marks=[], spelling=[],
                      decisions=[], topics=[], open_questions=[], overview=[{"text": "x", "segs": [1]}])
    assert sm.parse_summary(raw, _inp(lines=mic))[0]["todos"][0]["owner"] == ""          # 只用麥克風：分不出是誰說的
    assert sm.parse_summary(raw, _inp(lines=[("sys", "這個你來做好了。")] + mic[1:]))[0]["todos"][0]["owner"] == "你"


# ---- 呼叫與存檔 ----
def test_run_summary_ok_then_stale_and_latest():
    mid = make_meeting(marks=[(25.0, "")])
    s = open_store(mid)
    try:
        inp = sm.build_input(s, note="重點放在發布")
        res = sm.run_summary(s, FakeSummarizer(), inp, start_payload={"input_hash": input_hash(inp), "consent": False})
        assert res["status"] == "ok" and res["summary"]["data"]["decisions"]
        calls = s.summary_calls()
        assert len(calls) == 1 and calls[0]["status"] == "ok" and calls[0]["input"] == inp
        assert calls[0]["request"]["max_tokens"] == 64000 and calls[0]["usage"] == USAGE
        lt = sm.latest(s)
        assert lt["stale"] is False and lt["note"] == "重點放在發布" and lt["model"] == "claude-opus-5-5"
        assert lt["cost"] == pytest.approx((20000 * 4 + 6000 * 20) / 1e6) and not lt["interrupted"]
        s.add_action("mark", {"note": "後來補的"}, 70.0)                      # 標記變了：摘要過期
        assert sm.latest(s)["stale"] is True
    finally:
        s.close()


def test_run_summary_failures_are_recorded():
    mid = make_meeting()
    s = open_store(mid)
    try:
        inp = sm.build_input(s)
        r1 = sm.run_summary(s, FakeSummarizer(exc=Transient("ConnectionError")), inp)
        r2 = sm.run_summary(s, FakeSummarizer(exc=BadOutput("模型沒有正常結束：refusal", "claude-opus-5-5", USAGE)), inp)
        r3 = sm.run_summary(s, FakeSummarizer(raw="{}"), inp)
        r4 = sm.run_summary(s, FakeSummarizer(exc=RuntimeError("401 invalid x-api-key")), inp)
        assert r1["status"].startswith("offline:") and r2["status"].startswith("bad_output:")
        assert r3["status"].startswith("bad_output:") and r4["status"].startswith("error:")
        assert r2["usage"] == USAGE                                     # 拒答也有計費，照記
        assert [c["status"].split(":")[0] for c in s.summary_calls()] == ["offline", "bad_output", "bad_output", "error"]
        assert s.summaries() == []
        lt = sm.latest(s)
        assert lt["data"] is None and lt["last_error"]["status"].startswith("error:") and not lt["interrupted"]
        s.add_action("summary_start", {"input_hash": "x"})               # 程式在呼叫中途被關掉
        assert sm.latest(s)["interrupted"] is True
        assert sm.latest(s, running=True)["interrupted"] is False        # 正在產生的那一次不算中斷
        sm.run_summary(s, FakeSummarizer(), inp, start_payload={"input_hash": input_hash(inp)})
        lt = sm.latest(s)                                                # 之後又成功了：不再提舊的中斷
        assert lt["data"] is not None and lt["interrupted"] is False and "last_error" not in lt
    finally:
        s.close()


def test_latest_none_and_readonly_old_meeting():
    mid = make_meeting()
    s = open_store(mid, readonly=True)
    try:
        assert sm.latest(s) is None and sm.marks(s) == []
    finally:
        s.close()


# ---- 真的 Claude 呼叫的形狀（假的串流 client）----
class _Ev:
    def __init__(self, type_, **kw):
        self.type = type_
        self.__dict__.update(kw)


class _Delta:
    def __init__(self, type_, text=""):
        self.type, self.text = type_, text


class _Block:
    def __init__(self, text):
        self.type, self.text = "text", text


class _Usage:
    input_tokens, output_tokens, cache_creation_input_tokens, cache_read_input_tokens = 21000, 7000, 0, 0


class _Msg:
    def __init__(self, text, stop="end_turn"):
        self.content, self.stop_reason, self.usage, self.model = [_Block(text)], stop, _Usage(), "claude-opus-5-5"
        self.stop_details = None


class _Stream:
    def __init__(self, events, msg, err=None):
        self.events, self.msg, self.err = events, msg, err

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        for e in self.events:
            yield e
        if self.err is not None:
            raise self.err

    def get_final_message(self):
        return self.msg


class FakeClient:
    base_url = "https://api.anthropic.com"

    def __init__(self, text, stop="end_turn", err=None):
        self.kw, self.opts = None, None
        self._text, self._stop, self._err = text, stop, err
        self.messages = self

    def with_options(self, **kw):
        self.opts = kw
        return self

    def stream(self, **kw):
        self.kw = kw
        evs = [_Ev("message_start"), _Ev("content_block_delta", delta=_Delta("thinking_delta")),
               _Ev("content_block_delta", delta=_Delta("text_delta", self._text))]
        return _Stream(evs, _Msg(self._text, self._stop), self._err)


def test_claude_summarizer_request_shape():
    from meeting_tool.claude import SM_SCHEMA, SM_SYSTEM, ClaudeSummarizer, render_summary
    inp = _inp(terms=["SampleApp"])
    cl = FakeClient(good_output())
    res = ClaudeSummarizer(cl).summarize(inp, on_progress=lambda *a: None)
    kw = cl.kw
    assert cl.opts == {"timeout": sm.READ_TIMEOUT}
    assert kw["model"] == "claude-opus-5-5" and kw["max_tokens"] == 64000
    assert "thinking" not in kw and "temperature" not in kw                 # Opus 5.5：思考一律開著，不傳
    assert kw["output_config"] == {"effort": "medium", "format": {"type": "json_schema", "schema": SM_SCHEMA}}
    assert kw["system"] == [{"type": "text", "text": SM_SYSTEM}]
    assert kw["messages"] == [{"role": "user", "content": render_summary(inp)}]
    assert res.model == "claude-opus-5-5" and res.usage["input"] == 21000 and res.usage["output"] == 7000
    text = render_summary(inp)
    assert "[seg 4 | 00:30] 我：" in text and "SampleApp" in text and "★" in text and "Qwe67890" not in text


def test_claude_summarizer_failures():
    import anthropic
    import httpx

    from meeting_tool.claude import ClaudeSummarizer
    inp = _inp()
    with pytest.raises(BadOutput, match="refusal"):
        ClaudeSummarizer(FakeClient("", stop="refusal")).summarize(inp)
    with pytest.raises(BadOutput, match="max_tokens"):
        ClaudeSummarizer(FakeClient("{", stop="max_tokens")).summarize(inp)
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    with pytest.raises(Transient, match="部分費用"):   # 串流開始之後斷線
        ClaudeSummarizer(FakeClient("{", err=anthropic.APIConnectionError(request=req))).summarize(inp)
    overloaded = anthropic.APIStatusError("overloaded", response=httpx.Response(200, request=req),
                                          body={"type": "error", "error": {"type": "overloaded_error"}})
    with pytest.raises(Transient):                     # 串流中途的錯誤事件（HTTP 狀態 200）
        ClaudeSummarizer(FakeClient("{", err=overloaded)).summarize(inp)
    bad = anthropic.APIStatusError("invalid", response=httpx.Response(200, request=req),
                                   body={"type": "error", "error": {"type": "invalid_request_error"}})
    with pytest.raises(anthropic.APIStatusError):
        ClaudeSummarizer(FakeClient("{", err=bad)).summarize(inp)
    with pytest.raises(BadOutput):
        ClaudeSummarizer(FakeClient("{}")).summarize({**inp, "prompt_version": "sm-0"})
    import httpx2                                       # 這版 SDK 串流讀到一半斷線時，直接丟出 httpx2 的錯誤
    for err in (httpx2.ReadTimeout("read timed out"), httpx2.RemoteProtocolError("peer closed connection")):
        with pytest.raises(Transient, match="部分費用"):
            ClaudeSummarizer(FakeClient("{", err=err)).summarize(inp)


# ---- 重播 ----
def test_replay_copies_marks_and_summary_without_calling():
    from meeting_tool.build import build
    from meeting_tool.replay import run_replay
    src = build("fake", title="週會")
    segs = [make_segment(i + 1, s, i * 10.0, i * 10.0 + 8.0, t) for i, (s, t) in enumerate(LINES)]
    try:
        run_replay(segs, src.pipeline, speed=0)
        src.store.add_action("mark", {"note": "要確認"}, 25.0)
        src.store.add_action("mark", {"note": ""}, 95.0)
        src.store.set_meta("terms", ["SampleApp"])
        inp = sm.build_input(src.store)
        assert sm.run_summary(src.store, FakeSummarizer(), inp)["status"] == "ok"
        assert sm.run_summary(src.store, FakeSummarizer(exc=Transient("x")), inp)["status"].startswith("offline")
        src_id = src.meeting_id
    finally:
        src.close()
    msgs = []
    rep = build("replay", source_id=src_id, publish=msgs.append, title="重播：週會")
    try:
        run_replay(rep.store.segments() or segs, rep.pipeline, speed=0)
        assert [(m["n"], m["t"], m["note"]) for m in sm.marks(rep.store)] == [(1, 25.0, "要確認"), (2, 95.0, "")]
        meta = rep.store.meta()
        assert meta["source_title"] == "週會" and json.loads(meta["terms"]) == ["SampleApp"]
        assert json.loads(meta["summary_replay"]) == {"copied": 2, "mismatch": 0}
        calls = rep.store.summary_calls()
        assert [c["origin"] for c in calls] == [f"recorded:{src_id}"] * 2
        lt = sm.latest(rep.store)
        assert lt["data"] is not None and lt["stale"] is False and lt["origin"] == f"recorded:{src_id}"
        assert any(m["type"] == "marks" for m in msgs) and any(m["type"] == "summary" for m in msgs)
    finally:
        rep.close()


def test_replay_untitled_meeting_still_copies_summary():
    """沒有主題的會議：重播的主題是「重播：」，摘要的輸入要用來源的主題（空字串），雜湊才對得上。"""
    from meeting_tool.build import build
    from meeting_tool.replay import run_replay
    src = build("fake", title="")
    segs = [make_segment(i + 1, s, i * 10.0, i * 10.0 + 8.0, t) for i, (s, t) in enumerate(LINES)]
    try:
        run_replay(segs, src.pipeline, speed=0)
        assert sm.run_summary(src.store, FakeSummarizer(), sm.build_input(src.store))["status"] == "ok"
        src_id = src.meeting_id
    finally:
        src.close()
    rep = build("replay", source_id=src_id, title="重播：")
    try:
        run_replay(segs, rep.pipeline, speed=0)
        assert json.loads(rep.store.meta()["summary_replay"]) == {"copied": 1, "mismatch": 0}
    finally:
        rep.close()


def test_replay_summary_mismatch_is_not_copied():
    from meeting_tool.build import build
    from meeting_tool.replay import run_replay
    src = build("fake", title="週會")
    segs = [make_segment(i + 1, s, i * 10.0, i * 10.0 + 8.0, t) for i, (s, t) in enumerate(LINES)]
    try:
        run_replay(segs, src.pipeline, speed=0)
        inp = sm.build_input(src.store)
        sm.run_summary(src.store, FakeSummarizer(), inp)
        src_id = src.meeting_id
    finally:
        src.close()
    import sqlite3
    con = sqlite3.connect(st.meeting_db(src_id))                       # 當時的輸入和現在組出來的對不上（例如程式改過）
    con.execute("UPDATE summary_calls SET input_hash = 'old'")
    con.commit()
    con.close()
    rep = build("replay", source_id=src_id, title="重播")
    try:
        run_replay(segs, rep.pipeline, speed=0)
        assert json.loads(rep.store.meta()["summary_replay"]) == {"copied": 0, "mismatch": 1}
        assert rep.store.summary_calls() == [] and sm.latest(rep.store) is None
    finally:
        rep.close()


# ---- 匯出 ----
TZ = timezone(timedelta(hours=8))


def _with_summary(**kw):
    mid = make_meeting(marks=[(25.0, "回去再查一次")], asks=[(30.0, "walkthrough 是什麼？")], terms=["SampleApp"], **kw)
    s = open_store(mid)
    try:
        sm.run_summary(s, FakeSummarizer(), sm.build_input(s), start_payload={"consent": False})
    finally:
        s.close()
    return mid


def test_export_markdown_with_summary():
    pause = {**make_segment(90, "sys", 120.0, 150.0, "（暫停）"), "kind": "pause"}
    mid = _with_summary(extra=[pause])
    md = ex.render_markdown(mid, tz=TZ, now=datetime(2026, 12, 19, 16, 0, tzinfo=TZ))
    assert md.startswith("# 週會\n")
    assert "2026-12-19 14:00" in md and "專有名詞：SampleApp" in md and "會後摘要由 claude-opus-5-5 產生" in md
    for h in ("## 重點摘要", "## 決議", "## 待辦", "## 還沒有結論的問題", "## ★ 你標記的時刻", "## 內容（依時間）",
              "## 可能聽錯的詞", "## 你在會議中問的問題", "## 逐字稿"):
        assert h in md, h
    assert "- （可能）問卷改成活動當天發（00:50）" in md
    assert "- [ ] 你：整理 SampleApp 操作文件（00:30）" in md
    assert "### ★1 00:25　備註：回去再查一次" in md and "> [00:20] 對方：不對" in md
    assert "- 〔02:00–02:30 暫停，這段時間沒有收音〕" in md
    assert "- [00:30] 我：那報名表單我來處理" in md
    assert "Qwe67890" in md                                             # 本機的匯出照原文（送出時才遮）
    assert "## 會議中的提示" not in md
    assert md.rstrip().endswith("由會議助手匯出（匯出格式 ex-1、會後摘要 sm-1，2026-12-19 16:00）。")
    no_tr = ex.render_markdown(mid, transcript=False, tz=TZ)
    assert "## 逐字稿" not in no_tr and "## 重點摘要" in no_tr


def test_export_without_summary_and_copy_part():
    mid = make_meeting(llm="none")
    md = ex.render_markdown(mid, tz=TZ)
    assert "會後摘要：還沒有產生" in md and "這場還沒有會後摘要。" in md and "開會時不連網" in md
    assert ex.render_summary_part(mid, tz=TZ) == ""
    mid2 = _with_summary()
    part = ex.render_summary_part(mid2, tz=TZ)
    assert part.startswith("週會（2026-12-19 14:00，") and "決議\n- 下週四上午十點以後發布" in part
    assert "★ 你標記的時刻" in part and "（00:" not in part.split("★")[0].split("決議")[1]   # 複製的版本不帶時間


def test_export_filename_and_hms():
    assert ex.export_filename({"title": 'a/b:c*?"<>|', "started_at": "2026-12-19T06:00:00+00:00"}, 3, TZ) == "2026-12-19 a_b_c______.md"
    assert ex.export_filename({"title": "", "created_at": "2026-12-19T06:00:00+00:00"}, 7, TZ) == "2026-12-19 會議 #7.md"
    assert ex.export_filename({"title": "重播：x", "source_title": "週會"}, 7) == "週會.md"
    assert len(ex.export_filename({"title": "長" * 100}, 1)) == 63
    assert ex.hms(59) == "00:59" and ex.hms(3725) == "1:02:05"


def test_list_meetings_fields():
    mid = _with_summary()
    mid2 = make_meeting(ended=False)
    rows = {m["id"]: m for m in st.list_meetings()}
    assert rows[mid]["has_summary"] is True and rows[mid]["duration"] == 108.0 and rows[mid]["ended"] is True
    assert rows[mid2]["has_summary"] is False and rows[mid2]["ended"] is False and rows[mid2]["audio_mb"] == 0.0


def test_export_tells_the_truth_about_where_data_went():
    """按過「開始產生」但失敗，逐字稿還是送出去了；重播、匯入的會議不能寫成「開會時不連網」。"""
    mid = make_meeting(llm="none")
    s = open_store(mid)
    try:
        inp = sm.build_input(s)
        sm.run_summary(s, FakeSummarizer(exc=Transient("ReadTimeout")), inp,
                       start_payload={"consent": True, "host": "api.anthropic.com"})
    finally:
        s.close()
    md = ex.render_markdown(mid, tz=TZ)
    assert "開會時不連網" in md and "會後摘要：逐字稿已送到 Anthropic" in md and "使用者同意後送出" in md
    assert "但沒有產生成功" in md and "會後摘要：還沒有產生" in md
    rep = make_meeting(llm="recorded", mode="replay")
    s = open_store(rep)
    try:
        s.set_meta("replay_of", "7")
    finally:
        s.close()
    md = ex.render_markdown(rep, tz=TZ)
    assert "重播第 7 場，重播時不連網" in md and "開會時不連網" not in md
    imp = make_meeting(llm="transcript-import", mode="custom")
    assert "匯入的資料" in ex.render_markdown(imp, tz=TZ)


def test_export_glossary_skip_and_copied_mark_time():
    skip = {**make_segment(90, "sys", 120.0, 150.0, ""), "kind": "skip"}
    rec = {**make_segment(91, "sys", 125.0, 130.0, "補做辨識的一句"), "kind": "recovered"}
    skip2 = {**make_segment(92, "sys", 200.0, 210.0, ""), "kind": "skip"}
    mid = _with_summary(extra=[skip, rec, skip2])
    s = open_store(mid)
    try:
        s.add_items(0, [{"block": "tech", "kind": "glossary", "text": "MCP：模型和工具之間的協定", "source_seg": 1,
                            "source_t": 0.0},
                           {"block": "tech", "kind": "card", "text": "SampleApp：示範用的報名系統", "source_seg": 4, "source_t": 30.0}])
    finally:
        s.close()
    md = ex.render_markdown(mid, items=True, tz=TZ)
    assert "## 名詞表（本機的固定名詞表，不是模型產生的）\n- 00:00　MCP：模型和工具之間的協定" in md
    head = md.split("## 會議中的提示")[1].split("\n## ")[0]
    assert "SampleApp：示範用的報名系統" in head and "MCP：" not in head
    assert "〔02:00–02:30 略過的語音，會後已補做辨識〕" in md and "〔03:20–03:30 略過的語音，會後可補做辨識〕" in md
    part = ex.render_summary_part(mid, tz=TZ)
    assert "- ★1 00:25（備註：回去再查一次） 發布日改了" in part   # 按下 ★ 的時間和備註，和 .md 一樣（不是引用的第一句 00:20）
