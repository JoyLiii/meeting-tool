"""p3 分析規則（p0-8）、Claude 請求的組裝、英文句子的翻譯。

全部用假的模型與假的連線，不連網、不花錢。
"""
import json
import time
from types import SimpleNamespace

import pytest

from meeting_tool import capture
from meeting_tool import glossary as gl
from meeting_tool import store as st
from meeting_tool._p08 import SCHEMA, SYSTEM
from meeting_tool.analyzer import (BLOCK_WINDOW_CAP, CATCHUP_MAX_TRIES, P3, P3_1, P3_2, P3_3, P3_4, WINDOW_CAP, BadOutput,
                                   LLMResult, Pipeline, RecordedFailure, RecordedLLM, Transient, accept_terms, dedup_input,
                                   parse_dedup)
from meeting_tool.build import build, build_live, finish_live
from meeting_tool.capture import SR, MeetingClock
from meeting_tool.claude import TR_SCHEMA, ClaudeLLM, ClaudeTranslate, parse_translations
from meeting_tool.replay import compare_items, run_replay
from meeting_tool.translate import MAX_TRIES, Translator, needs_translation

from test_live import FakeRecognizer, make_audio, no_cloud, seg_factory, write_wav


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETING_TOOL_DATA", str(tmp_path / "data"))
    return tmp_path


class ScriptLLM:
    """p3 用的假模型：每輪對第一句各寫一則可討論與相關知識，再給兩個名詞。記下每輪的輸入。"""
    name = "script"
    sends_data = False

    def __init__(self, dup=None):
        self.inputs, self.dedup_inputs, self.dup = [], [], dup

    def check_duplicates(self, inp, h):
        """預設都不重複；dup(inp) 可以回傳自訂的判定，或丟出例外模擬斷線。"""
        self.dedup_inputs.append(inp)
        res = self.dup(inp) if self.dup else [{"candidate": i + 1, "reason": "", "duplicate_of": 0}
                                              for i in range(len(inp["candidates"]))]
        return LLMResult(json.dumps({"results": res}, ensure_ascii=False), "script", {})

    def analyze(self, inp, h):
        self.inputs.append(inp)
        seg = inp["segments"][0]
        items = [{"block": "discussion", "text": f"「第 {seg['seg_id']} 句的問題？」", "source_seg": seg["seg_id"], "project_ref": ""},
                 {"block": "knowledge", "text": f"第 {seg['seg_id']} 句的背景", "source_seg": seg["seg_id"], "project_ref": ""}]
        terms = [{"term": f"word{seg['seg_id']}", "gloss": "測試用的名詞", "source_seg": seg["seg_id"]},
                 {"term": "other", "gloss": "第二個", "source_seg": seg["seg_id"]}]
        return LLMResult(json.dumps({"items": items, "terms": terms, "lookups": []}, ensure_ascii=False), "script", {})


class EnglishRecognizer(FakeRecognizer):
    language = "en"

    def __call__(self, audio):
        self.calls += 1
        return f"we talk for {len(audio) / SR:.2f} seconds about the agent", {
            "avg_logprob": -0.2, "no_speech_prob": 0.01, "compression_ratio": 1.2, "proc_ms": 1}


class FakeTranslate:
    name = "fake-tr"
    sends_data = False
    prompt_version = "tr-1"

    def __init__(self, fail_first=0, always_fail=False):
        self.inputs, self.fail_first, self.always_fail = [], fail_first, always_fail

    def __call__(self, inp):
        self.inputs.append(inp)
        if self.always_fail or len(self.inputs) <= self.fail_first:
            raise ConnectionError("斷線")
        out = [{"seg_id": s["seg_id"], "zh": f"（譯）{s['text']}"} for s in inp["segments"]]
        return LLMResult(json.dumps({"translations": out}, ensure_ascii=False), "fake-tr", {})


def seg(i, t, text=None):
    return {"seg_id": i, "source": "sys", "t_start": t, "t_end": t + 4, "text": text or f"talk about word{i} here",
            "cut_reason": "pause", "kind": "final"}


# ---- p3 的規則 ----
def test_p3_round_and_window_caps_and_terms(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        llm = ScriptLLM()
        p = Pipeline(s, llm, version=P3, glossary=gl.Matcher(gl.load("llm")))
        n = 0
        for r in range(1, 15):             # 7 分鐘，每 10 秒一句
            for k in range(3):
                n += 1
                p.on_segment(seg(n, (r - 1) * 30 + k * 10, "the agent is talking about word%d now" % n))
            p.tick(r * 30.0)
        items = [i for i in s.items() if i["block"] in ("discussion", "knowledge")]
        by_round: dict = {}
        by_window: dict = {}
        for i in items:
            by_round[i["call_id"]] = by_round.get(i["call_id"], 0) + 1
            w = int(i["source_t"] // 180)
            by_window[w] = by_window.get(w, 0) + 1
        assert max(by_round.values()) == 1                 # 每輪合計最多 1 則
        assert by_window[0] == WINDOW_CAP and all(v <= WINDOW_CAP for v in by_window.values())
        assert llm.inputs[4]["total_cap"] == 0 and llm.inputs[6]["total_cap"] == 1   # 第 5 輪滿了，第 7 輪是新的三分鐘
        # 前文：第二輪看得到第一輪的句子；新逐字稿不重複出現在前文
        assert [c["seg_id"] for c in llm.inputs[1]["context"]] == [1, 2, 3]
        assert not {c["seg_id"] for c in llm.inputs[1]["context"]} & {x["seg_id"] for x in llm.inputs[1]["segments"]}
        # 名詞：每輪最多 1 個；名詞表的 agent 算已經解釋過；模型給的名詞之後列進清單
        terms = [i for i in s.items() if i["kind"] == "llm"]
        assert len(terms) == 14 and terms[0]["text"] == "word1：測試用的名詞"
        assert "agent" in llm.inputs[0]["explained"] and "word1" in llm.inputs[1]["explained"]
        assert any(i["kind"] == "glossary" and i["text"].startswith("agent") for i in s.items())
        assert all(x["block"] != "tech" for x in llm.inputs[-1]["panel"])   # 面板清單不放名詞小卡
        assert s.meta()["schema_version"] == "10"
        assert {c["prompt_version"] for c in s.llm_calls()} == {P3}
    finally:
        s.close()


def test_p31_each_block_has_its_own_quota(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        llm = ScriptLLM()
        p = Pipeline(s, llm, version=P3_1)
        n = 0
        for r in range(1, 15):             # 7 分鐘，每 10 秒一句
            for k in range(3):
                n += 1
                p.on_segment(seg(n, (r - 1) * 30 + k * 10))
            p.tick(r * 30.0)
        items = [i for i in s.items() if i["block"] in ("discussion", "knowledge")]
        per_round: dict = {}
        per_window: dict = {}
        for i in items:
            per_round.setdefault(i["call_id"], []).append(i["block"])
            key = (int(i["source_t"] // 180), i["block"])
            per_window[key] = per_window.get(key, 0) + 1
        assert sorted(per_round[min(per_round)]) == ["discussion", "knowledge"]   # 同一輪兩種都收
        assert max(per_window.values()) == BLOCK_WINDOW_CAP == 2
        assert per_window[(0, "knowledge")] == 2 and per_window[(0, "discussion")] == 2
        assert llm.inputs[0]["caps"] == {"discussion": 1, "knowledge": 1} and "total_cap" not in llm.inputs[0]
        assert llm.inputs[2]["caps"] == {"discussion": 0, "knowledge": 0}       # 第 3 輪：這三分鐘兩種都滿了
        assert llm.inputs[6]["caps"] == {"discussion": 1, "knowledge": 1}       # 第 7 輪是新的三分鐘
        assert {c["prompt_version"] for c in s.llm_calls()} == {P3_1}
    finally:
        s.close()


def run_rounds(p, n):
    k = 0
    for r in range(1, n + 1):
        for j in range(3):
            k += 1
            p.on_segment(seg(k, (r - 1) * 30 + j * 10))
        p.tick(r * 30.0)


def know_is_dup(inp):
    """相關知識一律判成和面板上第一則相關知識重複，可討論的點都不重複。"""
    know = [x["id"] for x in inp["panel"] if x["block"] == "knowledge"]
    return [{"candidate": i + 1, "reason": "同一件事", "duplicate_of": know[0] if c["block"] == "knowledge" and know else 0}
            for i, c in enumerate(inp["candidates"])]


@pytest.mark.parametrize("version, dd", [(P3_2, "dd-1"), (P3_3, "dd-2")])
def test_p32_drops_semantic_duplicates_and_replays(tmp_path, version, dd):
    a, b = st.Store(tmp_path / "a.db"), st.Store(tmp_path / "b.db")
    try:
        llm = ScriptLLM(dup=know_is_dup)
        p = Pipeline(a, llm, version=version)
        run_rounds(p, 3)
        blocks = [i["block"] for i in a.items() if i["block"] != "tech"]
        assert blocks.count("knowledge") == 1 and blocks.count("discussion") == 2
        calls = a.dedup_calls()
        # 第 1 輪面板是空的不檢查；第 2 輪兩則都檢查；第 3 輪可討論的點已滿，只檢查相關知識
        assert [len(c["input"]["candidates"]) for c in calls] == [2, 1] and [c["dropped"] for c in calls] == [1, 1]
        assert {c["prompt_version"] for c in calls} == {c["input"]["prompt_version"] for c in calls} == {dd}
        assert all(x["block"] != "tech" for x in llm.dedup_inputs[0]["panel"])
        assert llm.inputs[2]["caps"] == {"discussion": 0, "knowledge": 1}   # 被丟掉的不佔名額
        assert {c["prompt_version"] for c in a.llm_calls()} == {version} and p.status["dedup_errors"] == 0
        # 重播：沿用存下的判定，結果一模一樣
        q = Pipeline(b, RecordedLLM(a), version=version)
        run_rounds(q, 3)
        assert [(i["block"], i["text"]) for i in b.items()] == [(i["block"], i["text"]) for i in a.items()]
        assert [c["dropped"] for c in b.dedup_calls()] == [1, 1]
    finally:
        a.close()
        b.close()


def test_p32_check_failure_keeps_items_and_replays(tmp_path):
    a, b = st.Store(tmp_path / "a.db"), st.Store(tmp_path / "b.db")
    try:
        def down(inp):
            raise ConnectionError("斷線")
        p = Pipeline(a, ScriptLLM(dup=down), version=P3_3)
        run_rounds(p, 2)
        assert [i["block"] for i in a.items() if i["block"] != "tech"] == ["discussion", "knowledge"] * 2
        assert [c["status"].startswith("error: ConnectionError") for c in a.dedup_calls()] == [True]
        assert p.status["dedup_errors"] == 1 and p.status["consecutive_failures"] == 0
        q = Pipeline(b, RecordedLLM(a), version=P3_3)
        run_rounds(q, 2)
        assert [(i["block"], i["text"]) for i in b.items()] == [(i["block"], i["text"]) for i in a.items()]
        with pytest.raises(ValueError):
            Pipeline(a, FakeTranslate(), version=P3_3)  # 沒有重複檢查的模型不能用 p3-2 以後的規則
    finally:
        a.close()
        b.close()


# ---- p3-4：斷網後補分析 ----
class OutageLLM(ScriptLLM):
    """offline 為真時丟 Transient（斷網）；bad_catchup 為真時補分析的輸入一律回壞掉的輸出。"""

    def __init__(self):
        super().__init__()
        self.offline, self.bad_catchup, self.calls = False, False, []

    def analyze(self, inp, h):
        self.calls.append(inp)
        if self.offline:
            raise Transient("APIConnectionError: Connection error.")
        if self.bad_catchup and "catchup" in inp:
            return LLMResult("{壞掉", "script", {})
        return super().analyze(inp, h)


def outage_rounds(p, llm, n, down=(), bad_from=None, late=None):
    """每輪 3 句、間隔 10 秒；down 裡的輪次斷網。late=(seg, 第幾輪送進來) 模擬辨識落後的句子。"""
    k, seen_status = 0, {}
    for r in range(1, n + 1):
        for j in range(3):
            k += 1
            p.on_segment(seg(k, (r - 1) * 30 + j * 10))
        if late and late[1] == r:
            p.on_segment(late[0])
        if llm is not None:
            llm.offline = r in down
            llm.bad_catchup = bad_from is not None and r >= bad_from
        p.tick(r * 30.0)
        seen_status[r] = dict(p.status)
    return seen_status


def test_p34_outage_catches_up_each_window_then_replays(tmp_path):
    a, b = st.Store(tmp_path / "a.db"), st.Store(tmp_path / "b.db")
    try:
        llm = OutageLLM()
        p = Pipeline(a, llm, version=P3_4)
        st_by = outage_rounds(p, llm, 12, down=range(2, 9))   # 第 60–240 秒斷網，第 270 秒恢復
        assert st_by[2]["offline"] and st_by[8]["offline"] and st_by[8]["unanalyzed"] == 21
        assert not st_by[9]["offline"] and not st_by[9]["catching_up"] and st_by[9]["unanalyzed"] == 0
        assert st_by[8]["consecutive_failures"] == 7 and st_by[9]["consecutive_failures"] == 0
        # 跨過三分鐘之後，舊的三分鐘先單獨補（斷網中試了兩次），恢復那一輪先補再跑本輪
        rounds = [(c["round_t"], [x["seg_id"] for x in c["segments"]], c.get("catchup")) for c in llm.calls]
        old = list(range(4, 19))
        assert rounds[6:10] == [(210.0, old, {"from": 30, "to": 174}), (240.0, old, {"from": 30, "to": 174}),
                                (270.0, old, {"from": 30, "to": 174}), (270.0, list(range(19, 28)), None)]
        catch = [c for c in a.llm_calls(with_io=True) if c["round_t"] == 270.0]
        assert [c["status"] for c in catch] == ["ok", "ok"]
        assert json.loads(catch[0]["input"])["caps"] == {"discussion": 1, "knowledge": 1}  # 第一個三分鐘還剩的名額
        items = [(i["block"], i["kind"], i["source_t"]) for i in a.items() if i["block"] != "tech"]
        assert items[2:4] == [("discussion", "catchup", 30), ("knowledge", "catchup", 30)]  # 時間是原本講到的時候
        assert p.status["gave_up_segments"] == 0
        # 前文取補分析那一段之前的 90 秒
        assert [x["seg_id"] for x in llm.calls[8]["context"]] == [1, 2, 3]
        # 重播：當時的斷網照樣重現，補分析的結果一模一樣
        q = Pipeline(b, RecordedLLM(a), version=P3_4)
        outage_rounds(q, None, 12)
        key = lambda st_: [(i["block"], i["kind"], i["text"], i["source_t"]) for i in st_.items()]
        assert key(b) == key(a)
        assert [c["status"] for c in b.llm_calls()] == [c["status"] for c in a.llm_calls()]
    finally:
        a.close()
        b.close()


def test_p34_short_outage_and_late_segment_are_not_catchup(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        llm = OutageLLM()
        late = {**seg(99, 168), "final_t": 200.0}   # 第 172 秒講完、第 200 秒才辨識完：不是斷網
        p = Pipeline(s, llm, version=P3_4)
        outage_rounds(p, llm, 8, down={2}, late=(late, 7))
        assert not any("catchup" in c for c in llm.calls)       # 同一個三分鐘內的短暫斷網，照舊併到下一輪
        assert [x["seg_id"] for x in llm.calls[2]["segments"]] == [4, 5, 6, 7, 8, 9]
        assert 99 in [x["seg_id"] for x in llm.calls[6]["segments"]]
    finally:
        s.close()

    s = st.Store(tmp_path / "n.db")
    try:
        llm = OutageLLM()
        p = Pipeline(s, llm, version=P3_4)
        outage_rounds(p, llm, 7, down={6})   # 第 180 秒那輪斷網：跨過三分鐘，下一輪先單獨補
        assert [(c["round_t"], c.get("catchup") is not None) for c in llm.calls[5:]] == [
            (180.0, False), (210.0, True), (210.0, False)]
        assert [x["seg_id"] for x in llm.calls[6]["segments"]] == [16, 17, 18]
    finally:
        s.close()


def test_p34_catchup_gives_up_after_bad_outputs(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        llm = OutageLLM()
        p = Pipeline(s, llm, version=P3_4)
        st_by = outage_rounds(p, llm, 12, down=range(2, 8), bad_from=8)
        tries = [c["round_t"] for c in llm.calls if "catchup" in c and not llm.offline]
        assert tries.count(240.0) == 1 and tries.count(270.0) == 1 and tries.count(300.0) == 1
        assert not any("catchup" in c for c in llm.calls if c["round_t"] > 300)   # 第 3 次失敗後放棄
        assert st_by[10]["gave_up_segments"] == 15 and p.status["gave_up_segments"] == 15
        assert CATCHUP_MAX_TRIES == 3 and p.status["unanalyzed"] == 0
    finally:
        s.close()


def test_recorded_llm_replays_failures_in_order(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        common = dict(round_t=30.0, prompt_version=P3_4, model="m", input={}, latency_ms=1, usage={})
        s.add_llm_call(input_hash="h", output=None, status="offline: 斷網", **common)
        s.add_llm_call(input_hash="h", output="{}", status="ok", **common)
        r = RecordedLLM(s)
        with pytest.raises(RecordedFailure) as e:
            r.analyze({"round_t": 30.0}, "h")
        assert e.value.status == "offline: 斷網"
        assert r.analyze({"round_t": 30.0}, "h").raw == "{}"
    finally:
        s.close()


def test_claude_network_errors_are_transient():
    import anthropic
    import httpx

    class Down(FakeClient):
        def __init__(self, exc):
            super().__init__("")
            self.exc = exc

        def create(self, **kw):
            raise self.exc

    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    for exc in (anthropic.APIConnectionError(request=req), anthropic.APITimeoutError(request=req)):
        with pytest.raises(Transient):
            ClaudeLLM(Down(exc)).analyze({"prompt_version": P3_4, **inp_min()}, "h")
        with pytest.raises(Transient):
            ClaudeTranslate(Down(exc))({"title": "", "context": [], "segments": [{"seg_id": 1, "text": "hi"}]})
    with pytest.raises(ValueError):   # 其他錯誤照舊，不當成斷網
        ClaudeLLM(Down(ValueError("x"))).analyze({"prompt_version": P3_4, **inp_min()}, "h")


def inp_min():
    return {"panel": [], "context": [], "segments": [{"seg_id": 1, "source": "sys", "t_start": 0, "text": "hi"}],
            "explained": [], "caps": {"discussion": 1, "knowledge": 1}, "terms_cap": 3, "tech_on": True}


def test_claude_catchup_prompt_only_adds_one_line():
    c = FakeClient(json.dumps({"items": [], "terms": [], "lookups": []}))
    ClaudeLLM(c).analyze({"prompt_version": P3_4, **inp_min()}, "h")
    normal = c.kw["messages"][0]["content"][-1]["text"]
    ClaudeLLM(c).analyze({"prompt_version": P3_4, **inp_min(), "catchup": {"from": 30, "to": 174}}, "h")
    catch = c.kw["messages"][0]["content"][-1]["text"]
    assert catch.replace("\n\n（這段是 00:30–02:54 斷網時沒分析到的內容，現在補上；照平常的規則寫。）", "") == normal


def test_translator_outage_does_not_give_up(tmp_path):
    s = st.Store(tmp_path / "m.db")

    class Outage(FakeTranslate):
        def __call__(self, inp):
            self.inputs.append(inp)
            if len(self.inputs) <= MAX_TRIES + 2:
                raise Transient("APIConnectionError: Connection error.")
            return super().__call__(inp)

    try:
        tr = Translator(s, Outage(), retry_base=0.01)
        seen_err = []
        tr.on_status = lambda **kw: seen_err.append(kw["tr_error"])
        tr.start()
        tr.submit(seg(1, 0, "this works after the network is back"))
        assert tr.drain(10)
        tr.stop()
        assert tr.given_up == 0 and s.translations() == {1: "（譯）this works after the network is back"}
        assert any(e.startswith("offline:") for e in seen_err) and tr.status()["tr_error"] == ""
    finally:
        s.close()


class UsageLLM(ScriptLLM):
    """回報用量的假模型：第 1 輪寫快取、之後讀快取；第 2 輪回壞掉的輸出（當時一樣有花錢）。"""
    M = "claude-haiku-5-5"

    def __init__(self):
        super().__init__()
        self.n = 0

    def analyze(self, inp, h):
        self.n += 1
        raw = "{壞掉" if self.n == 2 else super().analyze(inp, h).raw
        first = self.n == 1
        return LLMResult(raw, self.M, {"input": 500, "cache_write": 1000 if first else 0,
                                       "cache_read": 0 if first else 2000, "output": 100})

    def check_duplicates(self, inp, h):
        return LLMResult(super().check_duplicates(inp, h).raw, self.M, {"input": 300, "cache_write": 0, "cache_read": 0, "output": 50})


def test_usage_cache_saving_and_replay(tmp_path):
    a, b = st.Store(tmp_path / "a.db"), st.Store(tmp_path / "b.db")
    try:
        p = Pipeline(a, UsageLLM(), version=P3_4)
        run_rounds(p, 3)
        assert [c["status"].split(":")[0] for c in a.llm_calls()] == ["ok", "bad_output", "ok"]
        u = p.status["usage"]
        assert u["analysis"] == {"input": 1500, "cache_write": 1000, "cache_read": 4000, "output": 300}  # 壞掉那次也算
        assert u["dedup"] == {"input": 300, "cache_write": 0, "cache_read": 0, "output": 50}
        assert p.status["cost_usd"] == pytest.approx((150 + 125 + 40 + 150 + 30 + 25) / 1e6)
        # 第 1 次寫快取多付 1000 × (0.125 − 0.10)，之後兩次各省 2000 × (0.10 − 0.01)
        assert p.status["cache_saved_usd"] == pytest.approx((-25 + 180 + 180) / 1e6)
        snap = dict(p.status)
        p.add_usage("translate", UsageLLM.M, {"input": 1000, "cache_write": 0, "cache_read": 0, "output": 100})
        assert p.status["usage"]["translate"]["input"] == 1000 and snap["usage"]["translate"]["input"] == 0  # 推送過的狀態不會被改到
        assert p.status["cost_usd"] == pytest.approx((520 + 150) / 1e6)
        # 重播：格式錯的那次也帶回用量，花費和快取數字都和原本一樣
        q = Pipeline(b, RecordedLLM(a), version=P3_4)
        run_rounds(q, 3)
        assert q.status["usage"]["analysis"] == u["analysis"] and q.status["usage"]["dedup"] == u["dedup"]
        assert q.status["cost_usd"] == pytest.approx(520 / 1e6) and q.status["cache_saved_usd"] == p.status["cache_saved_usd"]
    finally:
        a.close()
        b.close()


# ---- 手動提問 ----
class AskLLM(ScriptLLM):
    """會回答提問的假模型。fail 裡的第幾次（從 1 起算）丟出斷網。"""
    qa_version = "qa-5"

    def __init__(self, fail=()):
        super().__init__()
        self.asks, self.fail = [], set(fail)

    def answer(self, inp):
        self.asks.append(inp)
        if len(self.asks) in self.fail:
            raise Transient("APIConnectionError: Connection error.")
        first = inp["transcript"][0]["seg_id"] if inp["transcript"] else 0
        out = {"answer": f"第 {len(self.asks)} 個回答（seg {first}）", "source_segs": [first, 9999, first]}   # 9999 不在逐字稿裡
        return LLMResult(json.dumps(out, ensure_ascii=False), "claude-haiku-5-5",
                         {"input": 1000, "cache_write": 0, "cache_read": 0, "output": 50})


def test_ask_answers_then_replays(tmp_path):
    from meeting_tool.ask import Asker, RecordedAsker, questions
    from meeting_tool.replay import run_replay

    a, b = st.Store(tmp_path / "a.db"), st.Store(tmp_path / "b.db")
    try:
        llm, msgs = AskLLM(fail={2}), []
        p = Pipeline(a, llm, version=P3_4)
        for r in (1, 2):   # 時間用小數：重播時從資料庫讀回來也是小數，輸入的雜湊才對得上
            for j in range(3):
                k = (r - 1) * 3 + j + 1
                p.on_segment({**seg(k, 0), "t_start": float(k * 10 - 10), "t_end": float(k * 10 - 6)})
            p.tick(r * 30.0)
        a.add_segment({**seg(50, 58), "kind": "skip", "text": "（略過 10 秒）"})   # 略過的不送
        asker = Asker(a, p, llm, msgs.append, title="測試")
        with pytest.raises(ValueError):
            asker.ask("   ")
        q1 = asker.ask("  word1 是什麼？ ")
        assert asker.drain(5)
        q2 = asker.ask("那 word2 呢？")
        assert asker.drain(5)
        inp1, inp2 = llm.asks
        assert inp1["question"] == "word1 是什麼？" and inp1["title"] == "測試" and inp1["t"] == 60.0
        assert [x["seg_id"] for x in inp1["transcript"]] == [1, 2, 3, 4, 5, 6] and not inp1["truncated"]
        assert {x["block"] for x in inp1["panel"]} == {"discussion", "knowledge", "tech"} and inp1["history"] == []
        assert inp2["history"] == [{"q": "word1 是什麼？", "a": "第 1 個回答（00:00）"}]   # 接著問才看得懂；seg 編號換成時間
        assert [(m["type"], m["question"]["status"]) for m in msgs] == [
            ("question", "pending"), ("answer", "ok"), ("question", "pending"), ("answer", "offline: APIConnectionError: Connection error.")]
        assert msgs[1]["question"]["source_segs"] == [1]   # 不在逐字稿裡的、重複的都拿掉
        qs = questions(a)
        assert [(q["id"], q["text"], q["status"][:7], q["answer"]) for q in qs] == [
            (q1["id"], "word1 是什麼？", "ok", "第 1 個回答（00:00）"), (q2["id"], "那 word2 呢？", "offline", "")]
        assert p.status["usage"]["ask"] == {"input": 1000, "cache_write": 0, "cache_read": 0, "output": 50}
        assert p.status["cost_usd"] == pytest.approx((1000 * 0.10 + 50 * 0.5) / 1e6)
        # 重播：問答在當時的會議時間照樣出現，不呼叫模型
        msgs2 = []
        q = Pipeline(b, RecordedLLM(a), msgs2.append, version=P3_4)
        q.asker = RecordedAsker(b, a, q, msgs2.append)
        run_replay([x for x in a.segments() if x["kind"] != "skip"], q)
        strip = lambda qs_: [(x["t"], x["text"], x["status"], x["answer"], x["source_segs"]) for x in qs_]
        assert strip(questions(b)) == strip(qs)
        assert q.status["usage"]["ask"] == p.status["usage"]["ask"] and q.status["ask"] is False
        order = [m["type"] for m in msgs2 if m["type"] in ("question", "answer", "items")]
        assert order.index("question") > order.index("items")   # 第 60 秒才問，在前兩輪的條目之後
    finally:
        a.close()
        b.close()


def test_ask_keeps_latest_transcript_when_long(tmp_path, monkeypatch):
    from meeting_tool import ask as ask_mod

    s = st.Store(tmp_path / "m.db")
    try:
        monkeypatch.setattr(ask_mod, "TRANSCRIPT_CHARS", 65)
        llm = AskLLM()
        p = Pipeline(s, llm, version=P3_4)
        for i in range(1, 6):
            p.on_segment(seg(i, i * 10))   # 每句 21 個字，65 個字放得下 3 句
        ask_mod.Asker(s, p, llm).ask("剛剛說什麼？")
        assert [x["seg_id"] for x in llm.asks[0]["transcript"]] == [3, 4, 5] and llm.asks[0]["truncated"]
    finally:
        s.close()


def test_seg_refs_become_times():
    from meeting_tool.ask import parse_answer, seg_refs_to_times

    t = {33: 196.0, 24: 151.0, 67: 462.0, 68: 466.0}
    assert seg_refs_to_times("（逐字稿 seg 33 提到）（seg 33、24）（seg 67-68）", t) == "（逐字稿 03:16 提到）（03:16、02:31）（07:42-07:46）"
    assert seg_refs_to_times("seg 99 對不上就不動", t) == "seg 99 對不上就不動"
    assert parse_answer('{"answer": "見 seg 24", "source_segs": [24, 5]}', t) == {"answer": "見 02:31", "source_segs": [24]}
    with pytest.raises(BadOutput):
        parse_answer('{"answer": "  ", "source_segs": []}', t)


def test_claude_ask_request():
    from meeting_tool.claude import QA_SCHEMA, QA_SYSTEM

    inp = {"prompt_version": "qa-5", "t": 70.0, "title": "週會", "truncated": True, "question": "那是什麼？",
           "panel": [{"block": "discussion", "text": "「為什麼？」"}, {"block": "tech", "text": "agent：代理程式"}],
           "transcript": [{"seg_id": 7, "source": "sys", "t_start": 65.0, "text": "new words"},
                          {"seg_id": 8, "source": "mic", "t_start": 68.0, "text": "我想問"}],
           "history": [{"q": "前一題", "a": "前一個答案"}]}
    c = FakeClient('{"answer": "答", "source_segs": [7]}')
    res = ClaudeLLM(c).answer(inp)
    assert res.raw == '{"answer": "答", "source_segs": [7]}' and c.opts == {"timeout": 45.0}
    assert c.kw["system"] == [{"type": "text", "text": QA_SYSTEM}]
    assert c.kw["output_config"] == {"effort": "medium", "format": {"type": "json_schema", "schema": QA_SCHEMA}}
    text = c.kw["messages"][0]["content"]
    for part in ("## 會議主題\n\n週會", "[可討論的點] 「為什麼？」", "[名詞小卡] agent：代理程式",
                 "## 逐字稿（到 01:10 為止）\n\n（更早的內容太長，省略）", "[seg 7 | 01:05] new words",
                 "[seg 8 | 01:08] 我：我想問", "## 之前的問答\n\n問：前一題\n答：前一個答案",
                 "## 使用者現在的問題（01:10 時提問）\n\n那是什麼？"):
        assert part in text, part
    assert text.index("## 使用者現在的問題") > text.index("## 之前的問答") > text.index("## 逐字稿")
    with pytest.raises(BadOutput):
        ClaudeLLM(c).answer({**inp, "prompt_version": "p3-4"})


def test_claude_dedup_request():
    from meeting_tool.claude import DD_SCHEMA, DD_SYSTEM, DD_SYSTEM_1
    inp = dedup_input([{"id": 3, "block": "discussion", "text": "「甲？」"}, {"id": 5, "block": "tech", "text": "x：y"}],
                      [{"block": "knowledge", "text": "乙", "source_seg": 7}], "dd-2")
    assert [x["id"] for x in inp["panel"]] == [3] and inp["candidates"] == [{"block": "knowledge", "text": "乙"}]
    c = FakeClient('{"results": [{"candidate": 1, "reason": "同一件事", "duplicate_of": 3}]}')
    res = ClaudeLLM(c).check_duplicates(inp, "h")
    assert c.kw["system"] == [{"type": "text", "text": DD_SYSTEM, "cache_control": {"type": "ephemeral"}}]
    assert c.kw["output_config"]["format"]["schema"] == DD_SCHEMA
    assert c.kw["output_config"]["effort"] == "medium" and c.opts["timeout"] == 20.0
    assert "答案本身就是新資訊" in DD_SYSTEM and "答案本身就是新資訊" not in DD_SYSTEM_1
    text = c.kw["messages"][0]["content"]
    assert "#3 [可討論的點] 「甲？」" in text and "候選 1 [相關知識] 乙" in text and "x：y" not in text
    assert parse_dedup(res.raw, 1, {3}) == {0: 3}
    # 編號對不上的判定不算
    assert parse_dedup('{"results": [{"candidate": 2, "reason": "", "duplicate_of": 3},'
                       ' {"candidate": 1, "reason": "", "duplicate_of": 9}]}', 1, {3}) == {}
    with pytest.raises(BadOutput):
        parse_dedup('{"x": 1}', 1, {3})
    ClaudeLLM(c).check_duplicates({**inp, "prompt_version": "dd-1"}, "h")   # 舊版沿用當時的提示與 effort
    assert c.kw["system"][0]["text"] == DD_SYSTEM_1 and c.kw["output_config"]["effort"] == "low"
    with pytest.raises(BadOutput):
        ClaudeLLM(c).check_duplicates({"prompt_version": P3_1}, "h")


def test_p31_prompt_changes_only_rule_2():
    from meeting_tool.claude import SYSTEM_P31, render_user
    diff = [(a, b) for a, b in zip(SYSTEM.split("\n"), SYSTEM_P31.split("\n")) if a != b]
    assert len(diff) == 1 and diff[0][0].startswith("2.") and "knowledge 最多 1 則" in diff[0][1]
    base = {"prompt_version": P3_1, "round_t": 30.0, "terms_cap": 1, "tech_on": True, "panel": [], "context": [],
            "segments": [{"seg_id": 1, "source": "sys", "t_start": 1.0, "text": "x"}], "explained": []}
    tail = lambda caps: render_user({**base, "caps": caps})[-1]["text"]
    assert "discussion 最多 1 則；knowledge 最多 1 則。" in tail({"discussion": 1, "knowledge": 1})
    assert "discussion 這三分鐘已經滿了，不要寫；knowledge 最多 1 則。" in tail({"discussion": 0, "knowledge": 1})
    assert "這三分鐘的條目已經滿了，items 留空。" in tail({"discussion": 0, "knowledge": 0})
    c = FakeClient('{"items": [], "terms": [], "lookups": []}')
    ClaudeLLM(c).analyze({**base, "caps": {"discussion": 1, "knowledge": 1}}, "h")
    assert c.kw["system"][0]["text"] == SYSTEM_P31


def test_accept_terms_rules():
    segs = {1: {"seg_id": 1, "t_start": 0.0, "text": "we use Vector Database and RAG"}}
    explained = {"vectordatabase"}
    raw = [{"term": "Vector Databass", "gloss": "辨識錯字", "source_seg": 1},   # 拼法幾乎一樣，當作已解釋
           {"term": "embedding", "gloss": "逐字稿裡沒有", "source_seg": 1},
           {"term": "RAG", "gloss": "很" * 61, "source_seg": 1},
           {"term": "RAG", "gloss": "先查資料再回答", "source_seg": 9}]
    out, stats = accept_terms(raw, segs, explained)
    assert [t["text"] for t in out] == ["RAG：先查資料再回答"] and out[0]["source_seg"] is None
    assert stats["repeat_term"] == 1 and stats["not_in_transcript"] == 1 and stats["too_long"] == 1 and stats["bad_seg"] == 1
    assert "rag" in explained


# ---- 送給 Claude 的請求 ----
class FakeClient:
    def __init__(self, text, stop="end_turn"):
        self.text, self.stop, self.kw, self.opts = text, stop, None, None
        self.messages = self

    def with_options(self, **kw):
        self.opts = kw
        return self

    def create(self, **kw):
        self.kw = kw
        return SimpleNamespace(stop_reason=self.stop, model="claude-haiku-5-5-snapshot",
                               content=[SimpleNamespace(type="text", text=self.text)],
                               usage=SimpleNamespace(input_tokens=100, cache_creation_input_tokens=None,
                                                     cache_read_input_tokens=40, output_tokens=20))


def test_claude_analysis_request_matches_p08():
    inp = {"prompt_version": P3, "round_t": 90.0, "total_cap": 1, "terms_cap": 1, "tech_on": True,
           "panel": [{"id": 3, "block": "discussion", "text": "「為什麼要這樣做？」"}],
           "context": [{"seg_id": 5, "t_start": 50.0, "text": "earlier words"}],
           "segments": [{"seg_id": 7, "source": "sys", "t_start": 65.0, "text": "new words"}],
           "explained": ["agent", "token"]}
    c = FakeClient('{"items": [], "terms": [], "lookups": []}')
    res = ClaudeLLM(c).analyze(inp, "h")
    assert c.kw["model"] == "claude-haiku-5-5"
    assert c.kw["system"] == [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}]  # 系統提示單獨快取
    assert c.kw["output_config"]["format"]["schema"] == SCHEMA
    user = c.kw["messages"][0]["content"]
    assert user[0]["text"].startswith("## 面板上已有的條目\n#3 [可討論的點]") and "cache_control" in user[0]
    tail = user[1]["text"]
    assert "## 前文（只供理解脈絡，不要針對它產生條目）\n\nearlier words" in tail
    assert "[seg 7 | 01:05] new words" in tail and "agent、token" in tail
    assert "discussion 和 knowledge 合計最多 1 則。" in tail and "名詞小卡最多 1 個。" in tail
    assert res.model == "claude-haiku-5-5"   # 用固定名稱，才查得到價格
    assert res.usage == {"input": 100, "cache_write": 0, "cache_read": 40, "output": 20}
    with pytest.raises(BadOutput):
        ClaudeLLM(FakeClient("{}", stop="max_tokens")).analyze(inp, "h")
    with pytest.raises(BadOutput):
        ClaudeLLM(c).analyze({**inp, "prompt_version": "p1-0"}, "h")


def test_claude_translate_request():
    c = FakeClient(json.dumps({"translations": [{"seg_id": 8, "zh": "你好"}, {"seg_id": 99, "zh": "多的"}]}))
    inp = {"prompt_version": "tr-1", "title": "週會", "context": [{"seg_id": 7, "text": "hi", "zh": "嗨"}],
           "segments": [{"seg_id": 8, "text": "hello there"}]}
    res = ClaudeTranslate(c)(inp)
    text = c.kw["messages"][0]["content"]
    assert "## 會議主題\n\n週會" in text and "[seg 7] hi\n→ 嗨" in text and "[seg 8] hello there" in text
    assert c.kw["output_config"]["format"]["schema"] == TR_SCHEMA
    assert c.kw["system"][0]["cache_control"] == {"type": "ephemeral"}   # 翻譯很頻繁，系統提示幾乎都從快取讀
    assert parse_translations(res.raw, {8}) == {8: "你好"}   # 沒要求的編號丟掉


# ---- 翻譯 ----
def test_needs_translation():
    assert needs_translation("So we should wait for")
    assert needs_translation("Here's the PR.")
    assert not needs_translation("Um.")
    assert not needs_translation("這個 agent 會去 call tool")
    assert not needs_translation("聲音 2.00 秒")


def wait_for(cond, sec=10):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_translator_batches_context_and_retry(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        call = FakeTranslate(fail_first=1)
        got = []
        tr = Translator(s, call, publish=got.append, retry_base=0.01)
        status = {}
        tr.on_status = lambda **kw: status.update(kw)
        tr.start()
        tr.submit(seg(1, 0, "the first English sentence"))
        tr.submit(seg(2, 5, "中文的句子不用翻"))
        assert wait_for(lambda: s.translations().get(1))
        tr.submit(seg(3, 10, "and the second one"))
        assert tr.drain(5)
        tr.stop()
        assert s.translations() == {1: "（譯）the first English sentence", 3: "（譯）and the second one"}
        assert call.inputs[0]["segments"] == [{"seg_id": 1, "text": "the first English sentence"}]
        assert call.inputs[-1]["context"] == [{"seg_id": 1, "text": "the first English sentence", "zh": "（譯）the first English sentence"}]
        assert [c["status"].split(":")[0] for c in s.translate_calls()][0] == "error"   # 失敗的那次也存檔
        assert status["tr_pending"] == 0 and status["tr_error"] == "" and status["tr_done"] == 2
        assert [m["type"] for m in got] == ["translations", "translations"]
    finally:
        s.close()


def test_translator_gives_up_after_retries(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        tr = Translator(s, FakeTranslate(always_fail=True), retry_base=0.01)
        tr.start()
        tr.submit(seg(1, 0, "this will never work"))
        assert tr.drain(5)
        tr.stop()
        assert tr.given_up == 1 and len(s.translate_calls()) == MAX_TRIES
        assert tr.status()["tr_error"].startswith("error: ConnectionError")
    finally:
        s.close()


# ---- 即時會議接上分析與翻譯，再重播 ----
def test_live_with_analysis_and_translation_replays_identically(tmp_path):
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    built = build_live(devices=capture.FileSet({"sys": wav}), recognize=EnglishRecognizer(), now=MeetingClock(20.0),
                       title="測試", llm=ScriptLLM(), translate=FakeTranslate(), glossary="llm", segmenter_factory=seg_factory)
    built.runner.start()
    assert built.runner.asr.devices.done.wait(30)
    assert finish_live(built)
    try:
        segs, items, trs = built.store.segments(), built.store.items(), built.store.translations()
        assert len(segs) == 6 and set(trs) == {x["seg_id"] for x in segs}
        assert built.store.meta()["prompt_version"] == P3_4 and built.store.meta()["translate"] == "fake-tr"
        assert built.pipeline.status["tr_done"] == 6 and built.pipeline.status["tr_pending"] == 0
        assert any(i["block"] == "discussion" for i in items)
        assert not any(i["kind"] == "llm" for i in items)   # 假模型給的名詞不在逐字稿裡，全部擋掉
    finally:
        built.close()
    rb = build("replay", source_id=built.meeting_id)
    try:
        run_replay(segs, rb.pipeline)              # 每輪的輸入要和即時會議一樣，否則找不到紀錄
        assert compare_items(items, rb.store.items())
        assert rb.store.translations() == trs      # 翻譯沿用來源，不重新呼叫
    finally:
        rb.close()


def test_server_claude_option(tmp_path):
    from fastapi.testclient import TestClient

    from meeting_tool.claude import MissingKey
    from meeting_tool.server import create_app

    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())

    def missing():
        raise MissingKey("找不到 Anthropic API 金鑰")

    common = dict(recognizer_factory=lambda lang: EnglishRecognizer(),
                  devices_factory=lambda sources: capture.FileSet({"sys": wav}),
                  clock_factory=lambda: MeetingClock(20.0), live_kw={"segmenter_factory": seg_factory})
    H = {"X-Token": "t0ken"}
    with TestClient(create_app(8765, "t0ken", cloud_factory=missing, **common), base_url="http://127.0.0.1:8765") as c:
        r = c.post("/api/live/start", json={"sources": ["sys"]}, headers=H)       # 預設是 Claude
        assert r.status_code == 400 and "金鑰" in r.json()["detail"]
        assert c.get("/api/snapshot", headers=H).json()["meeting_id"] is None    # 沒有默默改成不分析
        assert c.post("/api/live/start", json={"analysis": "gpt"}, headers=H).status_code == 400
    with TestClient(create_app(8765, "t0ken", cloud_factory=lambda: (ScriptLLM(), FakeTranslate()), **common),
                    base_url="http://127.0.0.1:8765") as c:
        mid = c.post("/api/live/start", json={"sources": ["sys"], "language": "en"}, headers=H).json()["meeting_id"]
        assert wait_for(lambda: not c.get("/api/snapshot", headers=H).json()["status"]["running"], 30)
        snap = c.get("/api/snapshot", headers=H).json()
        assert snap["meeting_id"] == mid and snap["status"]["llm"] == "script" and snap["status"]["translate"] == "fake-tr"
        assert len(snap["translations"]) == 6 and all(v.startswith("（譯）") for v in snap["translations"].values())
    # 手動提問：會議進行中才能問，回答推送給面板，完整畫面裡也有
    with TestClient(create_app(8765, "t0ken", cloud_factory=lambda: (AskLLM(), FakeTranslate()),
                               **{**common, "clock_factory": lambda: MeetingClock(4.0)}),
                    base_url="http://127.0.0.1:8765") as c:
        assert c.post("/api/ask", json={"text": "太早了"}, headers=H).status_code == 409
        c.post("/api/live/start", json={"sources": ["sys"], "language": "en"}, headers=H)
        assert c.post("/api/ask", json={"text": " "}, headers=H).status_code == 400
        assert c.post("/api/ask", json={"text": "x" * 501}, headers=H).status_code == 400
        assert c.post("/api/ask", json={"text": "這是什麼？"}, headers=H).status_code == 200
        assert wait_for(lambda: [q["status"] for q in c.get("/api/snapshot", headers=H).json()["questions"]] == ["ok"], 10)
        assert wait_for(lambda: not c.get("/api/snapshot", headers=H).json()["status"]["running"], 30)
        snap = c.get("/api/snapshot", headers=H).json()
        assert snap["questions"][0]["answer"].startswith("第 1 個回答") and snap["status"]["ask"] is False
        assert c.post("/api/ask", json={"text": "結束後"}, headers=H).status_code == 409
    with TestClient(create_app(8765, "t0ken", cloud_factory=no_cloud, **common), base_url="http://127.0.0.1:8765") as c:
        c.post("/api/live/start", json={"sources": ["sys"], "analysis": "none"}, headers=H)
        assert c.post("/api/ask", json={"text": "不連網"}, headers=H).status_code == 409
        assert wait_for(lambda: not c.get("/api/snapshot", headers=H).json()["status"]["running"], 30)
        st_ = c.get("/api/snapshot", headers=H).json()["status"]
        assert st_["llm"] == "none" and st_["translate"] == "" and st_["sends_data"] is False
