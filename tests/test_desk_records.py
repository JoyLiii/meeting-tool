"""公司小程式版留下的紀錄要照實：語音送到哪裡（asr_dest）、公司模型服務的位址（origin）、會後摘要是誰做的、
匯出的文字跟著紀錄寫；補做辨識只能送回開會時的那個位址。家用版的紀錄和匯出一個字都不變。

全部用假的模型和 helpers.desk.StubGateway，不開任何連線；主機名稱都是虛構的。
"""
import hashlib
import inspect
import json
import re
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from meeting_tool import ask as ask_mod
from meeting_tool import capture, dest
from meeting_tool import export as ex
from meeting_tool import store as st
from meeting_tool import summary as sm
from meeting_tool.analyzer import P3_4, LLMResult, Pipeline, Transient
from meeting_tool.asr import make_segment
from meeting_tool.build import build_live, finish_live
from meeting_tool.capture import MeetingClock
from meeting_tool.desk import chat as dc
from meeting_tool.desk.shared import MESSAGES, ChatConfig, ClaudeLatch

from helpers import desk as hd
from test_live import FakeRecognizer, make_audio, seg_factory, write_wav
from test_summary import TZ, FakeSummarizer, good_output, make_meeting, open_store

GW = "https://gw.example.internal"
NOW = datetime(2026, 12, 19, 16, 0, tzinfo=TZ)
NOT_IN_A_DESK_RECORD = ("Claude", "Anthropic", "不連網", "本機語音辨識", "$", "費用", "花費")
USAGE = {"input": 100, "cache_write": 0, "cache_read": 0, "output": 10}


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETING_TOOL_DATA", str(tmp_path / "data"))
    return tmp_path


def gw_dest(model: str, origin: str = GW) -> dict:
    return {"provider": "gateway", "host": urlsplit(origin).hostname, "model": model, "origin": origin}


class SendingRecognizer(FakeRecognizer):
    """會把聲音送到公司模型服務的辨識（和 desk.stt.GatewayRecognizer 一樣的幾個屬性；不連線）。"""

    name, provider, sends_data = hd.STT_MODEL, "gateway", True

    def __init__(self, base_url: str | None = None, model: str = hd.STT_MODEL):
        super().__init__()
        self.client, self.name = hd.StubGateway(base_url), model


def qwen(base_url: str | None = None, **chat_kw):
    gw = hd.StubGateway(base_url)
    chat = ChatConfig(**{"model": hd.CHAT_MODEL, "context_tokens": 32_000, **chat_kw})
    latch, dialect = ClaudeLatch(), dc.Dialect(chat)
    return SimpleNamespace(gw=gw, chat=chat, llm=dc.GatewayLLM(gw, chat, guard=latch, dialect=dialect),
                           summarizer=dc.GatewaySummarizer(gw, chat, guard=latch, dialect=dialect, out_tokens=8000))


# ---- 開會時記下語音送到哪裡 ----
def _live(tmp_path, recognize, llm=None):
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    devices = capture.FileSet({"sys": wav})
    b = build_live(devices=devices, recognize=recognize, now=MeetingClock(20.0), llm=llm, segmenter_factory=seg_factory)
    b.runner.start()
    assert devices.done.wait(30) and finish_live(b)
    meta, status = b.store.meta(), dict(b.pipeline.status)
    b.close()
    return meta, status


def _empty_reply(details):
    name = details["body"]["response_format"]["json_schema"]["name"]
    return hd.chat_reply({"items": [], "terms": [], "lookups": []} if name == "items" else {"points": []})


def test_live_meeting_records_where_the_audio_went(tmp_path):
    q = qwen()
    q.gw.script("chat", _empty_reply)
    meta, status = _live(tmp_path, SendingRecognizer(), q.llm)
    want = {"provider": "gateway", "host": "127.0.0.1", "model": hd.STT_MODEL, "origin": "http://127.0.0.1:9"}
    assert json.loads(meta["asr_dest"]) == want and status["asr_dest"] == want and meta["asr"] == hd.STT_MODEL
    chat = {**want, "model": hd.CHAT_MODEL}
    assert json.loads(meta["dest"]) == chat and status["dest"] == chat     # 對話模型的去向也多了位址
    assert dest.recorded_asr(meta) == want and dest.recorded(meta) == chat and dest.is_gateway(meta)
    assert dest.plain_http(dest.recorded_asr(meta)) is True
    # 只有語音送出去、不分析：dest 沒有，asr_dest 有
    meta, status = _live(tmp_path, SendingRecognizer(GW + "/v1"))
    assert json.loads(meta["asr_dest"]) == gw_dest(hd.STT_MODEL) and "dest" not in meta and status["dest"] is None
    assert dest.is_gateway(meta) and dest.recorded(meta) is None


class TermsRecognizer(SendingRecognizer):
    """多了 desk.stt.GatewayRecognizer 的 bind_meeting：記下被呼叫時拿到什麼，照 sends 寫紀錄。"""

    def __init__(self, sends: bool):
        super().__init__()
        self.sends, self.bound = sends, []

    def bind_meeting(self, store, publish=None, status=None, *, recovering=False):
        self.bound.append((dict(store.meta()), callable(publish), recovering))
        store.set_meta("hotwords_sent", "1" if self.sends else "0")
        status["terms_sent"] = self.sends


@pytest.mark.parametrize("sends", [True, False])
def test_live_meeting_asks_the_remote_recognizer_whether_terms_really_go_out(tmp_path, sends):
    """build_live 的接縫：語音送出去辨識的會議，專有名詞有沒有跟著送由辨識器自己照實記（它才知道模型服務收不收）。
    呼叫的時候這場的專有名詞已經寫進會議資料，狀態也已經有 asr_dest。"""
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    rec = TermsRecognizer(sends)
    b = build_live(devices=capture.FileSet({"sys": wav}), recognize=rec, now=MeetingClock(20.0), segmenter_factory=seg_factory,
                   terms=["SampleApp"], hotwords="SampleApp", hotword_tokens=3)
    try:
        assert len(rec.bound) == 1
        meta_then, has_publish, recovering = rec.bound[0]
        assert meta_then["hotwords"] == "SampleApp" and "asr_dest" in meta_then and has_publish and recovering is False
        assert b.store.meta()["hotwords_sent"] == ("1" if sends else "0")
        assert b.pipeline.status["terms_sent"] is sends and "asr_dest" in b.pipeline.status
    finally:
        b.close()


def test_home_meeting_records_nothing_new(tmp_path):
    meta, status = _live(tmp_path, FakeRecognizer())                       # 在這台電腦辨識
    assert "hotwords_sent" not in meta and "terms_sent" not in status
    assert "asr_dest" not in meta and "asr_dest" not in status and meta["asr"] == "fake-asr"
    assert dest.recorded_asr(meta) is None and not dest.is_gateway(meta)
    assert "dest" not in meta and status["dest"] is None


# ---- 讀紀錄 ----
def test_recorded_asr_present_absent_and_broken():
    assert dest.recorded_asr({}) is None and dest.recorded_asr({"asr": "breeze", "asr_dest": ""}) is None
    full = gw_dest(hd.STT_MODEL)
    assert dest.recorded_asr({"asr_dest": json.dumps(full)}) == full
    no_origin = {"provider": "gateway", "host": "gw.example.internal", "model": hd.STT_MODEL}
    assert dest.recorded_asr({"asr_dest": json.dumps(no_origin)}) == no_origin
    for raw in ("{壞掉", "[1, 2]", '"字串"', "12"):
        broken = dest.recorded_asr({"asr": "whisper-x", "asr_dest": raw})
        assert broken == {"provider": "", "host": "", "model": "whisper-x"}        # 壞掉：當成不知道，不能當成沒送
        assert dest.is_gateway({"asr_dest": raw}) and not dest.same(broken, broken)
    assert dest.recorded_asr({"asr_dest": "{壞掉"})["model"] == ""
    # origin 不是字串、是空的：不帶
    odd = dest.recorded_asr({"asr_dest": json.dumps({**no_origin, "origin": 5})})
    assert odd == no_origin and dest.recorded_asr({"asr_dest": json.dumps({**no_origin, "origin": ""})}) == no_origin


def test_is_gateway_and_plain_http():
    assert not dest.is_gateway({}) and not dest.is_gateway({"llm": "claude-haiku-5-5"}) and not dest.is_gateway({"llm": "none"})
    company = {"provider": "company", "host": "llm.example.com", "model": "qwen-x"}
    assert not dest.is_gateway({"llm": "qwen-x", "dest": json.dumps(company)})
    assert dest.is_gateway({"llm": hd.CHAT_MODEL, "dest": json.dumps(gw_dest(hd.CHAT_MODEL))})
    assert dest.is_gateway({"llm": "none", "asr_dest": json.dumps(gw_dest(hd.STT_MODEL))})
    assert dest.plain_http(gw_dest("m", "http://10.0.0.5:4000")) is True
    assert dest.plain_http(gw_dest("m")) is False and dest.plain_http(None) is False and dest.plain_http({}) is False
    assert dest.plain_http(company) is False and dest.plain_http({**company, "origin": 5}) is False


def test_home_records_keep_exactly_three_fields():
    """家用（和現有公司版）的紀錄：沒有 origin 這一欄，判斷和句子都和以前一樣。"""
    def cloud(d, **client):
        return SimpleNamespace(name=d["model"], provider=d["provider"], sends_data=True,
                               client=SimpleNamespace(base_url=f"https://{d['host']}/v1", **client))
    ant = {"provider": "anthropic", "host": "api.anthropic.com", "model": "claude-haiku-5-5"}
    company = {"provider": "company", "host": "llm.example.com", "model": "qwen-x"}
    assert dest.of(cloud(ant)) == ant and dest.of(cloud(company)) == company
    assert dest.of(cloud(company, origin="https://llm.example.com")) == company     # 不是公司模型服務的：有 origin 也不記
    assert dest.of(None) is None and dest.of(SimpleNamespace(name="none", sends_data=False)) is None
    assert dest.recorded({"llm": "claude-haiku-5-5"}) == ant
    assert dest.recorded({"llm": "qwen-x", "dest": json.dumps({**company, "extra": 1})}) == company
    assert dest.same(ant, {**ant, "model": "claude-other"}) and not dest.same(ant, company) and not dest.same(None, ant)
    assert (dest.label(ant), dest.label(company), dest.label(None)) == ("Anthropic", "llm.example.com", "沒有送出")
    with pytest.raises(dest.DestMismatch) as e:
        dest.require_same({"llm": "claude-haiku-5-5"}, cloud(company))
    assert str(e.value) == "這場開會時送到 Anthropic，現在連到的是 llm.example.com；沒有把內容送過去"
    with pytest.raises(dest.DestMismatch) as e:
        dest.require_same({"llm": "none"}, cloud(ant))
    assert str(e.value) == "這場沒有記下開會時送到哪裡，現在連到的是 Anthropic；沒有把內容送過去"
    dest.require_same({"llm": "claude-haiku-5-5"}, cloud(ant), None, SimpleNamespace(name="none", sends_data=False))


def test_gateway_records_compare_the_whole_address():
    a = gw_dest(hd.CHAT_MODEL)
    assert dest.same(a, {**a, "model": "other"})                                    # 模型可以不同
    assert not dest.same(a, gw_dest(hd.CHAT_MODEL, GW + ":8443"))                   # 換了連接埠
    assert not dest.same(a, gw_dest(hd.CHAT_MODEL, "http://gw.example.internal"))   # https 換成 http
    assert not dest.same(a, gw_dest(hd.CHAT_MODEL, "https://other.example.internal"))
    old = {k: v for k, v in a.items() if k != "origin"}                              # 沒記位址的紀錄：照主機比
    assert dest.same(old, gw_dest(hd.CHAT_MODEL, GW + ":8443")) and dest.same(gw_dest("m", GW + ":8443"), old)
    assert not dest.same(a, {**a, "provider": "company"})
    # 補分析、會後摘要：對不上時兩個位址都寫出來
    q = qwen()
    meta = {"llm": hd.CHAT_MODEL, "dest": json.dumps(a)}
    with pytest.raises(dest.DestMismatch) as e:
        dest.require_same(meta, q.llm)
    assert str(e.value) == "這場開會時送到 https://gw.example.internal，現在連到的是 http://127.0.0.1:9；沒有把內容送過去"
    same_place = qwen(GW + "/v1", summary_model="qwen-big")
    dest.require_same(meta, same_place.llm, same_place.summarizer)
    assert dest.of(same_place.summarizer) == gw_dest("qwen-big")
    with pytest.raises(dest.DestMismatch, match="這場開會時送到 Anthropic，現在連到的是 https://gw.example.internal；"):
        dest.require_same({"llm": "claude-haiku-5-5"}, same_place.llm)              # 家裡開的會不能補到公司的模型


# ---- 補做辨識只能送回同一個位址 ----
def test_require_same_asr():
    here = {"asr": hd.STT_MODEL, "asr_dest": json.dumps(gw_dest(hd.STT_MODEL))}
    dest.require_same_asr(here, SendingRecognizer(GW + "/v1"))
    dest.require_same_asr(here, SendingRecognizer(GW + "/v1", model="whisper-other"))       # 模型可以不同
    for meta in (here, {}, {"asr_dest": "{壞掉"}):
        dest.require_same_asr(meta, FakeRecognizer())                                       # 在這台電腦辨識：不會送，不用比
        dest.require_same_asr(meta, None)
    cases = [
        (here, GW + ":8443/v1", "這場開會時語音送到 https://gw.example.internal，現在會送到 https://gw.example.internal:8443；"
                                "沒有把錄音送過去"),
        (here, "http://gw.example.internal/v1", "這場開會時語音送到 https://gw.example.internal，"
                                                "現在會送到 http://gw.example.internal；沒有把錄音送過去"),
        (here, None, "這場開會時語音送到 https://gw.example.internal，現在會送到 http://127.0.0.1:9；沒有把錄音送過去"),
        ({"asr": "breeze"}, None, "這場開會時語音沒有送出去（在電腦上辨識），現在會送到 http://127.0.0.1:9；沒有把錄音送過去"),
        ({}, GW + "/v1", "這場開會時語音沒有送出去（在電腦上辨識），現在會送到 https://gw.example.internal；沒有把錄音送過去"),
        ({"asr_dest": "{壞掉"}, GW + "/v1", "這場開會時語音送到 不明的主機，現在會送到 https://gw.example.internal；"
                                            "沒有把錄音送過去"),
    ]
    for meta, base_url, text in cases:
        with pytest.raises(dest.DestMismatch) as e:
            dest.require_same_asr(meta, SendingRecognizer(base_url))
        assert str(e.value) == text
    # 以前的紀錄沒有位址：主機一樣就可以
    old = {"asr_dest": json.dumps({"provider": "gateway", "host": "gw.example.internal", "model": hd.STT_MODEL})}
    dest.require_same_asr(old, SendingRecognizer(GW + ":8443/v1"))
    with pytest.raises(dest.DestMismatch, match="這場開會時語音送到 gw.example.internal，現在會送到 http://127.0.0.1:9"):
        dest.require_same_asr(old, SendingRecognizer())


# ---- 提問帶多少逐字稿 ----
class AskProbe:
    """只記下每次提問送出的內容。"""

    name, provider, sends_data = "probe", "", False

    def __init__(self, transcript_chars=None):
        self.asks: list = []
        if transcript_chars is not None:
            self.transcript_chars = transcript_chars

    def analyze(self, inp, input_hash):
        return LLMResult(json.dumps({"items": [], "terms": [], "lookups": []}), "probe", dict(USAGE))

    def check_duplicates(self, inp, input_hash):
        return LLMResult(json.dumps({"results": []}), "probe", dict(USAGE))

    def answer(self, inp):
        self.asks.append(inp)
        return LLMResult(json.dumps({"answer": "好", "source_segs": []}, ensure_ascii=False), "probe", dict(USAGE))


@pytest.mark.parametrize("cap, fixed, want", [
    (None, 0, 50_000), (None, 25_000, 25_000), (None, 45_000, 10_000),      # 沒帶上限的模型：和以前同一個算式
    (20_000, 0, 20_000), (20_000, 5_000, 15_000), (20_000, 15_000, 10_000), (20_000, 80_000, 10_000),
    (3_000, 0, 3_000), (3_000, 50_000, 3_000),                               # 上限比一萬字小：不會超過上限
    (12_061, 0, 12_000),                                                     # 32k 的模型：一句 100 個字，放得下 120 句
])
def test_ask_budget_follows_the_models_own_cap(tmp_path, cap, fixed, want):
    s = st.Store(tmp_path / "ask.db")
    try:
        llm = AskProbe(cap)
        p = Pipeline(s, llm, version=P3_4)
        for i in range(1, 601):       # 600 句、每句 100 個字：一共 6 萬字
            s.add_segment(make_segment(i, "sys", float(i), i + 0.5, f"{i:04d}" + "字" * 96))
        if fixed:
            p.pins = [{"tokens": fixed, "name": "a.md", "sha": "0" * 64, "ref": "pin:1"}]
        asker = ask_mod.Asker(s, p, llm, title="例會")
        asker.ask("問題")
        assert asker.drain(20)
        inp = llm.asks[0]
        got = sum(len(x["text"]) for x in inp["transcript"])
        assert got == want and inp["truncated"] is True and inp["transcript"][-1]["seg_id"] == 600   # 從最新的往前取
    finally:
        s.close()


def test_qwen_asks_within_what_the_model_can_read(tmp_path):
    q = qwen(context_tokens=24_000, thinks=True)
    assert q.llm.transcript_chars == 6_276
    q.gw.script("chat", hd.chat_reply({"answer": "好", "source_segs": [600]}))
    s = st.Store(tmp_path / "ask.db")
    try:
        p = Pipeline(s, q.llm, version=P3_4)
        for i in range(1, 601):
            s.add_segment(make_segment(i, "sys", float(i), i + 0.5, f"{i:04d}" + "字" * 96))
        asker = ask_mod.Asker(s, p, q.llm, title="例會")
        asker.ask("問題")
        assert asker.drain(20)
        row = s.ask_calls()[0]
        assert row["status"] == "ok" and len(q.gw.sent("chat")) == 1               # 沒有被「太長」擋下來
        assert sum(len(x["text"]) for x in row["input"]["transcript"]) == 6_200
    finally:
        s.close()


# ---- 會後摘要 ----
def test_too_short_or_long_default_and_custom_limit():
    assert inspect.signature(sm.too_short_or_long).parameters["max_tokens"].default == sm.MAX_INPUT_TOKENS == 200_000
    mid = make_meeting()
    s = open_store(mid)
    try:
        inp = sm.build_input(s)
    finally:
        s.close()
    assert sm.too_short_or_long(inp) is None and sm.too_short_or_long(inp, max_tokens=20_000) is None
    assert sm.too_short_or_long({**inp, "segments": inp["segments"][:2]}, max_tokens=20_000) == "逐字稿太短，不需要摘要"
    seg = inp["segments"][0]
    long = {**inp, "segments": [{**seg, "seg_id": i + 1, "text": "字" * 100} for i in range(300)]}     # 約三萬多 token
    assert sm.too_short_or_long(long) is None
    assert sm.too_short_or_long(long, max_tokens=20_000) == "逐字稿太長（估計超過 20,000 tokens），這個版本沒辦法一次整理"
    assert sm.too_short_or_long(long, 20_000) == sm.too_short_or_long(long, max_tokens=20_000)
    huge = {**inp, "segments": [{**seg, "seg_id": i + 1, "text": "字" * 1000} for i in range(210)]}
    assert sm.too_short_or_long(huge) == "逐字稿太長（估計超過 200,000 tokens），這個版本沒辦法一次整理"


def _gw_meeting(*, chat: bool = True, origin: str = GW, hotwords: str = "", asr: bool = True, **kw) -> int:
    """一場公司小程式版開的會議（直接寫資料庫）：語音送到 origin，chat 是有沒有用對話模型分析。"""
    mid = make_meeting(llm=hd.CHAT_MODEL if chat else "none", marks=[(25.0, "回去再查一次")], **kw)
    s = open_store(mid)
    try:
        if asr:
            s.set_meta("asr", hd.STT_MODEL)
            s.set_meta("asr_dest", gw_dest(hd.STT_MODEL, origin))
        if chat:
            s.set_meta("dest", gw_dest(hd.CHAT_MODEL, origin))
            s.add_llm_call(round_t=30.0, input_hash="h", prompt_version=P3_4, model=hd.CHAT_MODEL, input={}, output="{}",
                           status="ok", latency_ms=5, usage=dict(USAGE))
            s.add_items(1, [{"block": "tech", "kind": "card", "text": "SampleApp：示範用的報名系統", "source_seg": 4, "source_t": 30.0},
                            {"block": "tech", "kind": "glossary", "text": "PDF：可攜式文件格式", "source_seg": 4, "source_t": 30.0}])
        if hotwords:
            s.set_meta("hotwords", hotwords)
    finally:
        s.close()
    return mid


def _summarize(mid: int, q, payload: dict | None = None) -> dict:
    s = open_store(mid)
    try:
        inp = sm.build_input(s, model=q.summarizer.name, effort="none")
        return sm.run_summary(s, q.summarizer, inp, start_payload=payload or {"consent": False, "host": q.gw.host})
    finally:
        s.close()


def test_run_summary_stores_who_made_it():
    mid = make_meeting(marks=[(25.0, "回去再查一次")])
    s = open_store(mid)
    try:
        assert sm.run_summary(s, FakeSummarizer(), sm.build_input(s))["status"] == "ok"
        assert [c["origin"] for c in s.summary_calls()] == ["claude"]                  # 家用：和以前一樣
    finally:
        s.close()
    q = qwen(GW + "/v1", summary_model="qwen-big")
    q.gw.script("chat_stream", hd.stream_chunks(json.loads(good_output()), model="qwen-big-snapshot", usage=(900, 300)))
    mid = _gw_meeting()
    res = _summarize(mid, q)
    assert res["status"] == "ok" and res["model"] == "qwen-big-snapshot"
    s = open_store(mid, readonly=True)
    try:
        call = s.summary_calls()[0]
        assert (call["origin"], call["model"], call["prompt_version"]) == ("gateway", "qwen-big-snapshot", "sm-1")
        assert call["request"] == {"model": "qwen-big", "effort": "none", "max_tokens": 8000}
        assert call["usage"] == {"input": 900, "cache_write": 0, "cache_read": 0, "output": 300}
        latest = sm.latest(s)
        assert latest["origin"] == "gateway" and latest["model"] == "qwen-big-snapshot" and latest["data"]["overview"]
    finally:
        s.close()
    sent = q.gw.sent("chat_stream")[0]["body"]
    assert sent["model"] == "qwen-big" and "Qwe67890" not in sent["messages"][1]["content"]   # 送出前一樣先遮密碼


def test_failed_gateway_summary_is_recorded_as_gateway():
    q = qwen(GW + "/v1")
    q.gw.script("chat_stream", hd.gw_error("auth", status=401), hd.gw_error("network"))
    mid = _gw_meeting()
    assert _summarize(mid, q)["status"] == "bad_output: " + MESSAGES["auth"]
    assert _summarize(mid, q)["status"] == "offline: " + MESSAGES["network"]
    s = open_store(mid, readonly=True)
    try:
        assert [c["origin"] for c in s.summary_calls()] == ["gateway", "gateway"] and sm.latest(s)["data"] is None
    finally:
        s.close()


# ---- 匯出：照紀錄寫 ----
def _clean_of_home_words(text: str) -> None:
    for word in NOT_IN_A_DESK_RECORD:
        assert word not in text, word


def test_export_of_a_gateway_meeting_with_analysis_and_summary():
    q = qwen(GW + "/v1")
    q.gw.script("chat_stream", hd.stream_chunks(json.loads(good_output())))
    mid = _gw_meeting(hotwords="SampleApp、示範看板", terms=["SampleApp"])
    before = ex.render_markdown(mid, items=True, tz=TZ, now=NOW)
    assert ("- 資料去向：開會時語音送到 gw.example.internal（公司的模型服務，whisper-test 辨識），會前列的專有名詞也一起送去；"
            "逐字稿送到 gw.example.internal（qwen-test 分析與翻譯）\n") in before
    assert "> 這份紀錄由公司模型服務的語音辨識（whisper-test）和 qwen-test 自動產生，可能有聽錯或理解錯的地方；" in before
    assert "## 會議中的提示（qwen-test 即時產生，沒有經過會後檢查）" in before and "- 會後摘要：還沒有產生" in before
    assert "花費" not in before                                    # 公司的模型不算錢：沒有那一行
    assert ex.render_summary_part(mid, tz=TZ) == ""
    _clean_of_home_words(before)
    assert _summarize(mid, q)["status"] == "ok"
    md = ex.render_markdown(mid, items=True, tz=TZ, now=NOW)
    line = next(x for x in md.splitlines() if x.startswith("- 資料去向："))
    assert re.fullmatch(r"- 資料去向：開會時語音送到 gw\.example\.internal（公司的模型服務，whisper-test 辨識），"
                        r"會前列的專有名詞也一起送去；逐字稿送到 gw\.example\.internal（qwen-test 分析與翻譯）；"
                        r"會後摘要由 qwen-test 產生（\d\d/\d\d \d\d:\d\d）", line), line
    assert "## 重點摘要" in md and "## 逐字稿" in md and "花費" not in md and "連線沒有加密" not in md
    assert md.rstrip().endswith("由會議助手匯出（匯出格式 ex-1、會後摘要 sm-1，2026-12-19 16:00）。")
    _clean_of_home_words(md)
    part = ex.render_summary_part(mid, tz=TZ)
    assert part.rstrip().endswith("（會議助手的會後摘要，由 qwen-test 自動產生，可能有錯；時間可對照完整紀錄）")
    _clean_of_home_words(part)


def test_export_names_the_stored_summary_model():
    q = qwen(GW + "/v1", summary_model="qwen-big")
    q.gw.script("chat_stream", hd.stream_chunks(json.loads(good_output()), model="qwen-big-snapshot"))
    mid = _gw_meeting()
    assert _summarize(mid, q)["status"] == "ok"
    md = ex.render_markdown(mid, tz=TZ, now=NOW)
    assert "會後摘要由 qwen-big-snapshot 產生（" in md                    # 實際回答的那個模型，不是設定寫的名字
    assert "> 這份紀錄由公司模型服務的語音辨識（whisper-test）和 qwen-test、qwen-big-snapshot 自動產生，" in md
    assert "由 qwen-big-snapshot 自動產生" in ex.render_summary_part(mid, tz=TZ)
    _clean_of_home_words(md)


@pytest.mark.parametrize("recorded, want, clause", [
    ("1", "1", "，會前列的專有名詞也一起送去"),
    (None, "1", "，會前列的專有名詞也一起送去"),                    # 沒有這筆紀錄：當成有送（寧可多寫）
    ("壞掉的值", "1", "，會前列的專有名詞也一起送去"),
    ("part", "part", "，會前列的專有名詞只跟著一部分的句子送去（公司的語音辨識不接受）"),
    ("0", "0", "，會前列的專有名詞沒有送去（公司的語音辨識不接受）"),
])
def test_export_says_whether_the_terms_really_went_out(recorded, want, clause):
    """「專有名詞也一起送去」看的是開會時記下的實際情形（hotwords_sent），不是「有沒有列專有名詞」。"""
    from meeting_tool.server import view_status
    mid = _gw_meeting(hotwords="SampleApp、示範看板", terms=["SampleApp"])
    s = open_store(mid)
    try:
        if recorded is not None:
            s.set_meta("hotwords_sent", recorded)
        assert dest.asr_terms(s.meta()) == want
        assert view_status(s)["terms_sent"] is (want != "0")
    finally:
        s.close()
    md = ex.render_markdown(mid, items=True, tz=TZ, now=NOW)
    assert (f"- 資料去向：開會時語音送到 gw.example.internal（公司的模型服務，whisper-test 辨識）{clause}；"
            "逐字稿送到 gw.example.internal（qwen-test 分析與翻譯）\n") in md
    assert "- 專有名詞：SampleApp\n" in md                                   # 列了哪些詞照樣寫
    _clean_of_home_words(md)


def test_terms_record_only_matters_when_terms_were_listed():
    from meeting_tool.server import view_status
    assert dest.asr_terms({}) == "" and dest.asr_terms({"hotwords_sent": "1"}) == "" and dest.asr_terms({"hotwords": ""}) == ""
    mid = _gw_meeting()
    s = open_store(mid)
    try:
        s.set_meta("hotwords_sent", "1")                                 # 沒有列專有名詞：這筆不算數
        assert "terms_sent" not in view_status(s) and "asr_dest" in view_status(s)
    finally:
        s.close()
    assert "專有名詞" not in next(x for x in ex.render_markdown(mid, tz=TZ, now=NOW).splitlines() if x.startswith("- 資料去向："))


def _claude_said_meeting(table: str) -> int:
    """一場公司小程式版的會議，其中一種呼叫的紀錄是「模型服務回報這次是 Claude 回答的」。"""
    from meeting_tool.desk.shared import CLAUDE_REPLY
    mid = _gw_meeting(asks=[(30.0, "walkthrough 是什麼？")])
    q = qwen(GW + "/v1")
    s = open_store(mid)
    try:
        if table == "llm_calls":
            s.add_llm_call(round_t=60.0, input_hash="h2", prompt_version=P3_4, model=hd.CHAT_MODEL, input={}, output=None,
                           status=f"bad_output: {CLAUDE_REPLY}", latency_ms=5, usage=None)
        elif table == "summary_calls":
            q.gw.script("chat_stream", hd.stream_chunks(json.loads(good_output()), model="claude-sonnet-x"))
            assert _summarize(mid, q, {"consent": True, "host": "gw.example.internal"})["status"] == f"bad_output: {CLAUDE_REPLY}"
        elif table == "translate_calls":
            s.add_translate_call(t=40.0, prompt_version="tr-1", model=hd.CHAT_MODEL, input={}, output=None,
                                 status=f"error: BadOutput: {CLAUDE_REPLY}", latency_ms=5, usage=None)
    finally:
        s.close()
    return mid


@pytest.mark.parametrize("table", ["llm_calls", "summary_calls", "translate_calls"])
def test_export_says_when_a_reply_reported_claude(table):
    """模型的回覆回報是 Claude 回答的：那一次送出去的內容已經到了 Claude。匯出的「資料去向」不能只寫公司的模型。"""
    md = ex.render_markdown(_claude_said_meeting(table), tz=TZ, now=NOW)
    line = next(x for x in md.splitlines() if x.startswith("- 資料去向："))
    assert line.endswith("；公司的模型服務有一次回報是 Claude 回答的（那一次送出去的內容已經交給 Claude）；"
                         "程式當時就停用這個模型，到那次關掉程式為止沒有再送給它")
    # 停用只到那次關掉程式為止（開關不存檔）：不能寫成以後都沒有再送
    assert "之後就沒有再送" not in md
    for word in ("Anthropic", "不連網", "$", "費用", "花費"):
        assert word not in md, word


def test_export_of_an_ordinary_gateway_meeting_does_not_mention_claude():
    md = ex.render_markdown(_claude_said_meeting("none"), tz=TZ, now=NOW)
    assert "Claude" not in md and "回報" not in next(x for x in md.splitlines() if x.startswith("- 資料去向："))


def test_export_of_a_gateway_meeting_without_analysis():
    mid = _gw_meeting(chat=False)
    md = ex.render_markdown(mid, items=True, tz=TZ, now=NOW)
    assert "- 資料去向：開會時語音送到 gw.example.internal（公司的模型服務，whisper-test 辨識）；沒有分析\n" in md
    assert "會前列的專有名詞也一起送去" not in md                     # 這場沒有列專有名詞
    assert "> 這份紀錄由公司模型服務的語音辨識（whisper-test）自動產生，可能有聽錯或理解錯的地方；" in md
    _clean_of_home_words(md)
    # 沒分析的會議，會後才用公司的模型做摘要
    q = qwen(GW + "/v1")
    q.gw.script("chat_stream", hd.stream_chunks(json.loads(good_output())))
    assert _summarize(mid, q, {"consent": True, "host": "gw.example.internal"})["status"] == "ok"
    md = ex.render_markdown(mid, tz=TZ, now=NOW)
    assert "；沒有分析；會後摘要由 qwen-test 產生（" in md and "，使用者同意後送出" in md
    assert "> 這份紀錄由公司模型服務的語音辨識（whisper-test）和 qwen-test 自動產生，" in md
    _clean_of_home_words(md)


def test_export_of_a_gateway_meeting_whose_summary_failed():
    q = qwen(GW + "/v1")
    q.gw.script("chat_stream", hd.gw_error("network"))
    mid = _gw_meeting()
    assert _summarize(mid, q, {"consent": True, "host": "gw.example.internal"})["status"].startswith("offline")
    md = ex.render_markdown(mid, tz=TZ, now=NOW)
    line = next(x for x in md.splitlines() if x.startswith("- 資料去向："))
    # 句子到「沒有產生成功」就結束：公司的模型不算錢，沒有「可能已產生部分費用」
    assert re.search(r"；會後摘要：逐字稿已送到 gw\.example\.internal（\d\d/\d\d \d\d:\d\d），使用者同意後送出，但沒有產生成功$", line)
    assert "- 會後摘要：還沒有產生" in md
    _clean_of_home_words(md)
    # 開始的紀錄沒有寫主機：寫不明的主機，不能寫成 Anthropic
    mid = _gw_meeting()
    assert _summarize(mid, q, {"consent": True})["status"].startswith("offline")
    md = ex.render_markdown(mid, tz=TZ, now=NOW)
    assert "會後摘要：逐字稿已送到 不明的主機（" in md
    _clean_of_home_words(md)


@pytest.mark.parametrize("origin, plain", [("http://10.0.0.5:4000", True), ("https://gw.example.internal:8443", False)])
def test_export_marks_an_unencrypted_connection(origin, plain):
    for chat in (True, False):
        md = ex.render_markdown(_gw_meeting(origin=origin, chat=chat), tz=TZ, now=NOW)
        assert ("，連線沒有加密（http）" in md) is plain
        host = urlsplit(origin).hostname
        assert f"開會時語音送到 {host}（公司的模型服務，whisper-test 辨識）" in md
        _clean_of_home_words(md)
    with_words = ex.render_markdown(_gw_meeting(origin=origin, hotwords="SampleApp"), tz=TZ, now=NOW)
    assert ("辨識），會前列的專有名詞也一起送去，連線沒有加密（http）；" in with_words) is plain


def test_export_of_broken_or_partial_gateway_records():
    mid = _gw_meeting()
    s = open_store(mid)
    try:
        s.set_meta("asr_dest", "{壞掉")
    finally:
        s.close()
    md = ex.render_markdown(mid, tz=TZ, now=NOW)
    assert "開會時語音送到 不明的主機（公司的模型服務，whisper-test 辨識）" in md      # 讀不懂也不能寫成沒送出去
    _clean_of_home_words(md)
    # 只有對話模型的紀錄（語音在電腦上辨識）：照開會時記下的主機和模型寫
    md = ex.render_markdown(_gw_meeting(asr=False), items=True, tz=TZ, now=NOW)
    assert "- 資料去向：開會時逐字稿送到 gw.example.internal（qwen-test 分析與翻譯）\n" in md
    assert "## 會議中的提示（qwen-test 即時產生，沒有經過會後檢查）" in md and "花費" not in md
    for word in ("Claude", "Anthropic", "不連網", "$"):
        assert word not in md, word


# ---- 家用的匯出一個字都不變 ----
# <home-fixtures>
def home_exports(make_meeting, open_store, FakeSummarizer, sm, ex, Transient, tz, now) -> str:
    """六場家用（和現有公司版）的會議，每種「資料去向」一場；回傳全部匯出的文字（會後摘要產生的時間換成固定的字）。"""
    def edit(mid, fn):
        s = open_store(mid)
        try:
            fn(s)
        finally:
            s.close()
        return mid

    def summarize(s, summarizer=None, **payload):
        sm.run_summary(s, summarizer or FakeSummarizer(), sm.build_input(s), start_payload=payload or {"consent": False})

    def live_extras(s):
        s.set_meta("screen_send", "1")
        s.set_meta("hotwords", "SampleApp、示範看板")
        usage = {"input": 1000, "cache_write": 0, "cache_read": 0, "output": 100}
        for model in ("claude-haiku-5-5", "model-without-a-price"):
            s.add_llm_call(round_t=30.0, input_hash="h", prompt_version="p3-4", model=model, input={}, output="{}",
                           status="ok", latency_ms=5, usage=usage)
        s.add_items(1, [{"block": "tech", "kind": "glossary", "text": "MCP：模型和工具之間的協定", "source_seg": 1, "source_t": 0.0},
                        {"block": "tech", "kind": "card", "text": "SampleApp：示範用的報名系統", "source_seg": 4, "source_t": 30.0},
                        {"block": "discussion", "text": "「場地彩排過了嗎？」先確認", "source_seg": 5, "source_t": 40.0}])

    kw = dict(marks=[(25.0, "回去再查一次")], asks=[(30.0, "walkthrough 是什麼？")], terms=["SampleApp"])
    company = {"provider": "company", "host": "llm.example.com", "model": "qwen-x"}
    mids = [
        edit(make_meeting(**kw), live_extras),                                              # Claude 分析、截圖也送
        edit(make_meeting(**kw), summarize),                                                # 有會後摘要
        edit(make_meeting(llm="none"), lambda s: summarize(s, FakeSummarizer(exc=Transient("ReadTimeout")), consent=True,
                                                           host="api.anthropic.com")),      # 不連網，摘要失敗
        edit(make_meeting(llm="none"), lambda s: s.set_meta("site", "company")),            # 現有的公司伺服器版
        edit(make_meeting(llm="qwen-x", **kw), lambda s: (s.set_meta("dest", company), summarize(s))),   # 別家的模型
        edit(make_meeting(llm="recorded", mode="replay"), lambda s: s.set_meta("replay_of", "7")),        # 重播
        make_meeting(llm="transcript-import", mode="custom"),                                   # 匯入
        make_meeting(llm="some-local-model"),                                               # 沒記下送到哪裡
    ]
    out = []
    for mid in mids:
        out.append(ex.render_markdown(mid, items=True, tz=tz, now=now))
        out.append(ex.render_markdown(mid, transcript=False, tz=tz, now=now))
        out.append(ex.render_summary_part(mid, tz=tz))
    return re.sub(r"（\d\d/\d\d \d\d:\d\d）", "（時間）", "\n=====\n".join(out))
# </home-fixtures>


HOME_SHA = "a2717b37b07452890d5c5ce8384ab208d3482478c5f44ce16613c77787a34689"   # 家用版 home_exports 匯出文字的雜湊值


def test_home_exports_are_byte_identical():
    text = home_exports(make_meeting, open_store, FakeSummarizer, sm, ex, Transient, TZ, NOW)
    for line in ("- 資料去向：開會時逐字稿送到 Anthropic（Claude 分析與翻譯）；畫面截圖也送給 Claude",
                 "- Claude 花費：會議中 $0.0001；會後摘要 $0.0000（另有 1 次無法計算）",
                 "- 資料去向：開會時不連網（只在這台電腦辨識）；會後摘要：逐字稿已送到 Anthropic（時間），使用者同意後送出，"
                 "但沒有產生成功（可能已產生部分費用）",
                 "- 資料去向：開會時只送到公司的伺服器（在伺服器上辨識，沒有分析，沒有送到公司以外）",
                 "- 資料去向：開會時逐字稿送到 llm.example.com（qwen-x 分析與翻譯）；會後摘要由 claude-opus-5-5 產生（時間）",
                 "- 資料去向：匯入的資料（不是在這台電腦即時開的會）",
                 "- 資料去向：開會時用 some-local-model 分析（沒有記下送到哪一台主機）",
                 "> 這份紀錄由本機語音辨識和 Claude 自動產生，可能有聽錯或理解錯的地方；每一點後面的時間可以對照最後的逐字稿。"
                 "紀錄含其他與會者的發言，分享前請先確認。",
                 "> 這份紀錄由本機語音辨識和 qwen-x、claude-opus-5-5 自動產生，可能有聽錯或理解錯的地方；"
                 "每一點後面的時間可以對照最後的逐字稿。紀錄含其他與會者的發言，分享前請先確認。",
                 "## 會議中的提示（Claude Haiku 即時產生，沒有經過會後檢查）",
                 "（會議助手的會後摘要，由 Claude 自動產生，可能有錯；時間可對照完整紀錄）"):
        assert line in text.splitlines(), line
    assert "公司的模型服務" not in text and "連線沒有加密" not in text and "語音送到" not in text
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == HOME_SHA, "家用的匯出文字變了：小程式版的接縫對家用要什麼都不做"


# ---- 開關扳下之後被擋住的呼叫：沒有送出去，不能寫成「內容已經交給 Claude」----
def test_a_call_held_back_by_the_latch_is_stored_as_not_sent(tmp_path):
    from meeting_tool.desk.shared import CLAUDE_SAID, CLAUDE_STOPPED
    q = qwen(GW + "/v1")
    q.llm.guard.trip()                 # 別場會議的摘要（或啟動檢查）已經發現那個名稱背後是 Claude
    s = st.Store(tmp_path / "ask.db")
    try:
        p = Pipeline(s, q.llm, version=P3_4)
        s.add_segment(make_segment(1, "sys", 1.0, 2.0, "第一句"))
        asker = ask_mod.Asker(s, p, q.llm, title="例會")
        asker.ask("問題")
        assert asker.drain(20)
        status = s.ask_calls()[0]["status"]
        assert status == f"bad_output: {CLAUDE_STOPPED}" and CLAUDE_SAID not in status
        assert q.gw.calls == []                                           # 什麼都沒有送出去
        assert dest.said_claude(s) is False                              # 這一場沒有任何內容到過 Claude
    finally:
        s.close()


@pytest.mark.parametrize("table", ["llm_calls", "translate_calls", "both"])
def test_export_does_not_say_claude_for_a_meeting_whose_calls_were_only_held_back(table):
    """別場會議觸發了停用，這一場之後的每一輪都在送出之前被擋下：這一場沒有內容到過 Claude，
    匯出的「資料去向」不能寫「那一次送出去的內容已經交給 Claude」。"""
    from meeting_tool.desk.shared import CLAUDE_STOPPED
    mid = _gw_meeting()
    s = open_store(mid)
    try:
        if table in ("llm_calls", "both"):
            for t in (60.0, 90.0, 120.0):
                s.add_llm_call(round_t=t, input_hash=f"h{t}", prompt_version=P3_4, model=hd.CHAT_MODEL, input={}, output=None,
                               status=f"bad_output: {CLAUDE_STOPPED}", latency_ms=1, usage=None)
        if table in ("translate_calls", "both"):
            s.add_translate_call(t=40.0, prompt_version="tr-1", model=hd.CHAT_MODEL, input={}, output=None,
                                 status=f"bad_output: {CLAUDE_STOPPED}", latency_ms=1, usage=None)
        assert dest.said_claude(s) is False
    finally:
        s.close()
    md = ex.render_markdown(mid, tz=TZ, now=NOW)
    line = next(x for x in md.splitlines() if x.startswith("- 資料去向："))
    assert "Claude" not in line and "回報" not in line and "Claude" not in md


# ---- 提問只讀了後面一段逐字稿：要告訴使用者從哪裡開始讀的 ----
class GatewayAskProbe(AskProbe):
    """和 AskProbe 一樣只記下送出的內容，但自稱是公司模型服務上的模型（小程式版的提問）。"""
    provider, sends_data = "gateway", False


def _ask_once(tmp_path, llm, sentences: int, name: str = "ask.db"):
    """一場 sentences 句（每句 100 個字、一秒一句）的會議，問一題。回傳（推送給面板的訊息, questions() 的結果）。"""
    pushed: list = []
    s = st.Store(tmp_path / name)
    try:
        if llm.provider == "gateway":
            s.set_meta("dest", gw_dest(hd.CHAT_MODEL, GW))
        p = Pipeline(s, llm, version=P3_4)
        for i in range(1, sentences + 1):
            s.add_segment(make_segment(i, "sys", float(i), i + 0.5, f"{i:04d}" + "字" * 96))
        asker = ask_mod.Asker(s, p, llm, publish=pushed.append, title="例會")
        asker.ask("第 1 句講了什麼？")
        assert asker.drain(20)
        return pushed, ask_mod.questions(s)
    finally:
        s.close()


def test_a_desk_question_says_where_the_transcript_it_read_starts(tmp_path):
    """模型一次讀得少（這裡 3,000 個字 = 最後 30 句）：第 1 句根本沒有送給模型。回答要帶著「從哪裡開始讀的」，
    面板才寫得出來；不然使用者以為模型看過整場。"""
    llm = GatewayAskProbe(3_000)
    pushed, rows = _ask_once(tmp_path, llm, 600)
    inp = llm.asks[0]
    assert inp["truncated"] is True and [x["seg_id"] for x in inp["transcript"]][:1] == [571]
    asked = next(m["question"] for m in pushed if m["type"] == "question")
    answered = next(m["question"] for m in pushed if m["type"] == "answer")
    assert "cut_t" not in asked                                   # 還沒回答的那一則沒有
    assert answered["status"] == "ok" and answered["cut_t"] == 571.0
    assert rows[0]["cut_t"] == 571.0 and rows[0]["status"] == "ok"   # 重新整理面板、開啟過去的會議也看得到
    # 整場都讀得到的時候沒有這一欄
    llm = GatewayAskProbe(3_000)
    pushed, rows = _ask_once(tmp_path, llm, 20, "short.db")
    assert llm.asks[0]["truncated"] is False
    assert "cut_t" not in next(m["question"] for m in pushed if m["type"] == "answer") and "cut_t" not in rows[0]


def test_home_questions_are_exactly_as_before_even_when_cut(tmp_path):
    """家用版（50,000 個字的上限）也可能只帶後面一段，但問答的內容和以前一模一樣，沒有多一欄。"""
    llm = AskProbe()
    pushed, rows = _ask_once(tmp_path, llm, 600)
    assert llm.asks[0]["truncated"] is True
    keys = {"id", "t", "text", "status", "answer", "source_segs"}
    assert set(next(m["question"] for m in pushed if m["type"] == "answer")) == keys
    assert set(rows[0]) == keys
    assert ask_mod.cut_note(llm.asks[0], 0.0) == {"cut_t": 101.0}    # 算得出來，只是家用不呼叫


def test_cut_note_edge_cases():
    assert ask_mod.cut_note({"truncated": False, "transcript": [{"t_start": 5.0}]}, 9.0) == {}
    assert ask_mod.cut_note({"truncated": True, "transcript": []}, 9.0) == {"cut_t": 9.0}   # 一句都沒帶：用提問的時間
    assert ask_mod.cut_note({"truncated": True, "transcript": [{"t_start": 0}]}, 9.0) == {"cut_t": 0}
    assert ask_mod.cut_note(None, 9.0) == {} and ask_mod.cut_note({}, 9.0) == {}


def test_export_says_when_an_answer_read_only_the_later_part():
    mid = _gw_meeting(asks=[(30.0, "walkthrough 是什麼？"), (35.0, "第二題")])
    s = open_store(mid)
    try:
        first, second = [a["id"] for a in s.actions() if a["kind"] == "ask"]
        line = {"seg_id": 3, "source": "sys", "t_start": 20.0, "text": "下週一 walkthrough"}
        for aid, t, cut in ((first, 30.0, True), (second, 35.0, False)):
            s.add_ask_call(action_id=aid, t=t, input_hash=f"h{aid}", prompt_version="qa-5", model=hd.CHAT_MODEL,
                           input={"truncated": cut, "transcript": [line]},
                           output=json.dumps({"answer": "把流程從頭走一遍。", "source_segs": [3]}, ensure_ascii=False),
                           status="ok", latency_ms=5, usage=None)
    finally:
        s.close()
    md = ex.render_markdown(mid, tz=TZ, now=NOW)
    answers = [x for x in md.splitlines() if x.startswith("  - 會議中的回答（")]
    assert answers == [
        f"  - 會議中的回答（{hd.CHAT_MODEL} 即時回答，沒有經過會後檢查；只讀了 {ex.hms(20.0)} 之後的逐字稿）：把流程從頭走一遍。",
        f"  - 會議中的回答（{hd.CHAT_MODEL} 即時回答，沒有經過會後檢查）：把流程從頭走一遍。"]
