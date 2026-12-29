"""公司小程式版的對話模型（meeting_tool/desk/chat.py）：請求的樣子、讀回覆、錯誤怎麼分、送出前的大小檢查、
換送法（只往少要求的方向）、Claude 的開關、連線檢查、會後摘要的串流。

全部用 helpers.desk.StubGateway（不開任何連線），金鑰、主機都是假的。
"""
import json
import logging
import re
import subprocess
import sys
from pathlib import Path

import pytest

from meeting_tool import claude
from meeting_tool import pins as pins_mod
from meeting_tool import store as st
from meeting_tool import summary as sm
from meeting_tool.analyzer import P3_4, BadOutput, Pipeline, Transient, dedup_input, parse_output
from meeting_tool.ask import QA_VERSION, Asker
from meeting_tool.asr import make_segment
from meeting_tool.desk import chat as dc
from meeting_tool.desk.shared import CLAUDE_REPLY, CLAUDE_SAID, CLAUDE_STOPPED, MESSAGES, THINK_RESERVE, ChatConfig, ClaudeLatch
from meeting_tool.recap import RECAP_VERSION
from meeting_tool.translate import MAX_TRIES, Translator

from helpers import desk as hd

ROOT = Path(__file__).resolve().parents[1]
CHAT_LOG = "meeting_tool.desk.chat"
LINE = "會議逐字稿測試用句子" * 3   # 剛好 30 個中文字


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETING_TOOL_DATA", str(tmp_path / "data"))
    return tmp_path


# ---- 每種呼叫一份小的固定輸入，和一份合格的回覆 ----
AN = {"prompt_version": P3_4, "round_t": 30.0,
      "panel": [{"id": 1, "block": "discussion", "text": "「要不要改成平行跑？」可以知道時間花在哪"}],
      "context": [{"seg_id": 1, "t_start": 0.0, "text": "先看一下 CI 為什麼變慢。"}],
      "segments": [{"seg_id": 2, "source": "sys", "t_start": 12.0, "text": "整合測試每個檔案都重建資料庫。"}],
      "explained": ["CI"], "terms_cap": 1, "tech_on": True, "caps": {"discussion": 1, "knowledge": 1}}
DD = dedup_input([{"id": 1, "block": "discussion", "text": "「要不要改成平行跑？」"}],
                 [{"block": "knowledge", "text": "重建資料庫很花時間"}], "dd-2")
RC = {"prompt_version": RECAP_VERSION, "title": "週會", "previous": [], "from": 0.0, "to": 180.0,
      "segments": [{"seg_id": 2, "source": "mic", "t_start": 12.0, "text": "整合測試每個檔案都重建資料庫。"}]}
QA = {"prompt_version": QA_VERSION, "t": 40.0, "title": "週會", "panel": [{"block": "knowledge", "text": "CI 是持續整合"}],
      "transcript": [{"seg_id": 2, "source": "sys", "t_start": 12.0, "text": "整合測試每個檔案都重建資料庫。"}],
      "truncated": False, "history": [{"q": "CI 是什麼？", "a": "持續整合。"}], "question": "為什麼會慢？"}
TR = {"prompt_version": "tr-1", "title": "週會", "context": [],
      "segments": [{"seg_id": 3, "text": "We should ship the release today."}]}

ITEMS = {"items": [{"block": "discussion", "text": "「重建資料庫要花多久？」可以知道瓶頸在哪", "source_seg": 2, "project_ref": ""}],
         "terms": [], "lookups": []}
EMPTY_ITEMS = {"items": [], "terms": [], "lookups": []}
DEDUP = {"results": [{"candidate": 1, "reason": "講的是不同的事", "duplicate_of": 0}]}
RECAP = {"points": [{"text": "CI 慢在整合測試每個檔案都重建資料庫", "source_seg": 2}]}
ANSWER = {"answer": "因為每個檔案都重建資料庫。", "source_segs": [2]}
TRANS = {"translations": [{"seg_id": 3, "zh": "我們今天應該把這一版上線。"}]}
SUMMARY = {k: [] for k in claude.SM_SCHEMA["required"]}
SUMMARY["overview"] = [{"text": "CI 變慢的原因找到了", "segs": [1]}]


def sm_input(n: int = 12, model: str = hd.CHAT_MODEL) -> dict:
    """會後摘要的輸入：n 句、每句 30 個中文字（和 summary.build_input 同樣的欄位）。"""
    return {"prompt_version": sm.SUMMARY_VERSION, "model": model, "effort": "none", "title": "週會",
            "duration": n * 10.0, "mic_only": False, "terms": [], "note": "", "redact_version": pins_mod.REDACT_VERSION,
            "segments": [{"seg_id": i + 1, "source": "sys", "t_start": i * 10.0, "text": LINE} for i in range(n)],
            "gaps": [], "marks": [], "questions": []}


SM = sm_input()

# 呼叫的種類 → （怎麼呼叫, 系統提示, 使用者訊息, 輸出格式, 格式名稱, 合格的回覆, 輸出上限, 等幾秒）
CALLS = {
    "analyze": (lambda k: k.llm.analyze(AN, "h"), claude.system_for(AN),
                "\n\n".join(b["text"] for b in claude.render_user(AN)), claude.SCHEMA, "items", ITEMS, 2000, 45.0),
    "dedup": (lambda k: k.llm.check_duplicates(DD, "h"), claude.DD_RULES["dd-2"][0], claude.render_dedup(DD),
              claude.DD_SCHEMA, "dedup", DEDUP, 1000, 20.0),
    "recap": (lambda k: k.llm.recap(RC), claude.RC_SYSTEM, claude.render_recap(RC), claude.RC_SCHEMA, "recap", RECAP,
              1500, 30.0),
    "answer": (lambda k: k.llm.answer(QA), claude.QA_SYSTEM, claude.render_ask(QA), claude.QA_SCHEMA, "answer", ANSWER,
               2000, 45.0),
    "translate": (lambda k: k.translate(TR), claude.TR_SYSTEM, claude.render_translate(TR), claude.TR_SCHEMA,
                  "translations", TRANS, 2000, 30.0),
}


class Kit:
    """一組共用同一個開關、同一份送法的物件（和 app.py 做出來的一樣）。"""

    def __init__(self, gw=None, **chat_kw):
        self.chat = ChatConfig(**{"model": hd.CHAT_MODEL, "context_tokens": 32_000, **chat_kw})
        self.gw = gw or hd.StubGateway()
        self.latch, self.dialect = ClaudeLatch(), dc.Dialect(self.chat)
        self.llm = dc.GatewayLLM(self.gw, self.chat, guard=self.latch, dialect=self.dialect)
        self.translate = dc.GatewayTranslate(self.gw, self.chat, guard=self.latch, dialect=self.dialect)

    def summarizer(self, out_tokens: int = 8000, **kw):
        return dc.GatewaySummarizer(self.gw, self.chat, guard=self.latch, dialect=self.dialect, out_tokens=out_tokens, **kw)

    def body(self, i: int = -1, method: str = "chat") -> dict:
        return self.gw.sent(method)[i]["body"]


def bad(hint: str = "", status: int = 400):
    return hd.gw_error("bad_request", status=status, hint=hint)


def clean_error(e: BaseException) -> bool:
    """轉出來的錯誤不能帶著原本的例外（traceback 才不會印出連線套件的訊息）。"""
    return e.__cause__ is None and e.__context__ is None


# ---- 請求的樣子 ----
@pytest.mark.parametrize("key", ["max_tokens", "max_completion_tokens"])
@pytest.mark.parametrize("thinking", dc.THINKING_OFF)
@pytest.mark.parametrize("mode", dc.JSON_MODES)
def test_body_for_every_json_mode_thinking_switch_and_token_key(mode, thinking, key):
    k = Kit(json_mode=mode, thinking_off=thinking)
    k.dialect.tokens_key = key
    k.gw.script("chat", hd.chat_reply(ITEMS))
    res = k.llm.analyze(AN, "h")
    system, user = CALLS["analyze"][1], CALLS["analyze"][2]
    want = {"model": hd.CHAT_MODEL, "temperature": 0.2, key: 2000, "stream": False,
            "messages": [{"role": "system", "content": system if mode == "json_schema" else
                          system + dc.JSON_NOTE + json.dumps(claude.SCHEMA, ensure_ascii=False)},
                         {"role": "user", "content": user}]}
    if mode == "json_schema":
        want["response_format"] = {"type": "json_schema",
                                   "json_schema": {"name": "items", "strict": True, "schema": claude.SCHEMA}}
    elif mode == "json_object":
        want["response_format"] = {"type": "json_object"}
    if thinking == "chat_template_kwargs":
        want["chat_template_kwargs"] = {"enable_thinking": False}
    elif thinking == "reasoning_effort":
        want["reasoning_effort"] = "none"
    assert k.body() == want                                  # 一個多的欄位都沒有（沒有 stream_options）
    assert json.loads(res.raw) == ITEMS and res.model == hd.CHAT_MODEL
    assert dc.JSON_NOTE.startswith("\n\n只輸出一個 JSON 物件") and dc.TEMPERATURE == 0.2


@pytest.mark.parametrize("name", list(CALLS))
@pytest.mark.parametrize("thinks", [False, True])
def test_each_call_reuses_the_home_prompt_schema_and_limits(name, thinks):
    call, system, user, schema, schema_name, good, tokens, timeout = CALLS[name]
    k = Kit(thinks=thinks)
    k.gw.script("chat", hd.chat_reply(good))
    res = call(k)
    sent = k.gw.sent("chat")[0]
    body = sent["body"]
    assert body["messages"] == [{"role": "system", "content": system}, {"role": "user", "content": user}]
    assert body["response_format"]["json_schema"] == {"name": schema_name, "strict": True, "schema": schema}
    assert body["model"] == hd.CHAT_MODEL and body["stream"] is False and "stream_options" not in body
    # 模型關不掉「先想一段」：輸出上限多留 4000、等待時間加倍
    assert body["max_tokens"] == tokens + (THINK_RESERVE if thinks else 0)
    assert sent["timeout"] == timeout * (2 if thinks else 1)
    assert json.loads(res.raw) == good and res.usage == {"input": 120, "cache_write": 0, "cache_read": 0, "output": 30}


def test_schema_sent_is_the_very_object_from_claude_py():
    chat = ChatConfig(hd.CHAT_MODEL, 32_000)
    for schema in (claude.SCHEMA, claude.DD_SCHEMA, claude.RC_SCHEMA, claude.QA_SCHEMA, claude.TR_SCHEMA, claude.SM_SCHEMA):
        body = dc.build_body(chat, dc.Dialect(chat), model="m", system="s", user="u", schema=schema, schema_name="n",
                             max_tokens=10)
        assert body["response_format"]["json_schema"]["schema"] is schema
    body = dc.build_body(chat, dc.Dialect(chat), model="m", system="s", user="u", schema=claude.SCHEMA, schema_name="n",
                         max_tokens=10, stream=True)
    assert body["stream"] is True and "stream_options" not in body


def test_stored_prompt_versions_are_the_home_ones():
    k = Kit()
    assert (k.llm.qa_version, k.translate.prompt_version) == ("qa-5", "tr-1")
    assert (k.llm.provider, k.llm.sends_data, k.llm.name, k.llm.client) == ("gateway", True, hd.CHAT_MODEL, k.gw)
    assert (k.translate.provider, k.translate.sends_data, k.translate.name) == ("gateway", True, hd.CHAT_MODEL)
    s = Kit(summary_model="qwen-big").summarizer()
    assert (s.provider, s.sends_data, s.origin, s.name) == ("gateway", True, "gateway", "qwen-big")
    assert Kit().summarizer().name == hd.CHAT_MODEL            # 沒另外設摘要的模型：和分析同一個
    # 現有程式看這幾個屬性決定要不要帶檔案：小程式版不能有
    assert not any(hasattr(k.llm, a) for a in ("pin_texts", "project_fixed", "screens"))


# ---- 讀回覆 ----
@pytest.mark.parametrize("content, want", [
    ('{"a": 1}', '{"a": 1}'),
    ('  \n{"a": 1}\n', '{"a": 1}'),
    ('```json\n{"a": 1}\n```', '{"a": 1}'),
    ('```\n{"a": [1, {"b": 2}]}\n```\n', '{"a": [1, {"b": 2}]}'),
    ('<think>先想一下 {不是答案}</think>\n{"a": 1}', '{"a": 1}'),
    ('\n <think>\n多行\n</think>```json\n{"a": 1}\n```', '{"a": 1}'),
    ('好的，結果如下：\n{"a": 1}\n以上。', '{"a": 1}'),
    ('{"a": "}{", "b": "他說 \\"}\\" 也算", "c": {"d": "{"}} 後面還有 }', '{"a": "}{", "b": "他說 \\"}\\" 也算", "c": {"d": "{"}}'),
    ('{"a": "反斜線結尾 \\\\"}', '{"a": "反斜線結尾 \\\\"}'),
])
def test_extract_json_takes_the_object_unchanged(content, want):
    assert dc.extract_json(content) == want and json.loads(want) is not None


@pytest.mark.parametrize("content", [
    "", "沒有任何物件", "<think>想到一半就被截斷 {\"a\": 1}", '{"a": 1', '{"a": 1,}', "{不是 JSON}", "[1, 2]", None, 12,
    '<think>想完了</think>',
])
def test_extract_json_rejects_what_is_not_one_object(content):
    with pytest.raises(ValueError):
        dc.extract_json(content)


def test_reply_content_as_parts_and_bad_format():
    k = Kit()
    parts = [{"type": "text", "text": '{"items": [], '}, {"type": "thinking", "text": "不算"}, {"type": "text", "text": '"terms": [], "lookups": []}'}]
    k.gw.script("chat", hd.reply({"choices": [{"message": {"content": parts}, "finish_reason": "stop"}]}))
    assert json.loads(k.llm.analyze(AN, "h").raw) == EMPTY_ITEMS
    for content in ("我不知道怎麼回答", "<think>一直想", ""):
        k.gw.script("chat", hd.chat_reply(content, model="other-model"))
        with pytest.raises(BadOutput) as e:
            k.llm.analyze(AN, "h")
        assert str(e.value) == "模型的回覆不是約定的格式" and clean_error(e.value)
        assert e.value.model == "other-model" and e.value.usage["input"] == 120   # 有回覆：模型和用量帶回去
    for broken in ({}, {"choices": []}, {"choices": [{"finish_reason": "stop"}]}, {"choices": "x"}):
        k.gw.script("chat", hd.reply(broken))
        with pytest.raises(BadOutput) as e:
            k.llm.analyze(AN, "h")
        assert str(e.value) == MESSAGES["bad_json"]
    k.gw.script("chat", hd.reply(None, text="不是 JSON"))
    with pytest.raises(BadOutput) as e:
        k.llm.analyze(AN, "h")
    assert str(e.value) == MESSAGES["bad_json"]


@pytest.mark.parametrize("finish, text", [("length", "模型的回覆太長被截斷"), ("content_filter", "模型拒絕回答")])
def test_finish_reason_length_and_content_filter(finish, text):
    k = Kit()
    k.gw.script("chat", hd.chat_reply(ITEMS, finish=finish, usage=(500, 2000)))
    with pytest.raises(BadOutput) as e:
        k.llm.analyze(AN, "h")
    assert str(e.value) == text and e.value.usage == {"input": 500, "cache_write": 0, "cache_read": 0, "output": 2000}
    assert e.value.model == hd.CHAT_MODEL


def test_usage_mapping():
    assert dc.usage_of({"usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10,
                                  "prompt_tokens_details": {"cached_tokens": 5}}}) == \
        {"input": 7, "cache_write": 0, "cache_read": 0, "output": 3}       # 快取的細節不讀
    assert dc.usage_of({"usage": {"prompt_tokens": 7}}) == {"input": 7, "cache_write": 0, "cache_read": 0, "output": 0}
    assert dc.usage_of({"usage": {"completion_tokens": "很多", "prompt_tokens": None}}) == \
        {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
    assert dc.usage_of({}) is None and dc.usage_of({"usage": None}) is None and dc.usage_of({"usage": [1]}) is None
    k = Kit()
    k.gw.script("chat", hd.chat_reply(ITEMS, usage=None))
    assert k.llm.analyze(AN, "h").usage is None


@pytest.mark.parametrize("reported, stored", [
    ("other-model", "other-model"),                      # 別名、備援：記實際回答的那個
    (None, hd.CHAT_MODEL), ("", hd.CHAT_MODEL), ("   ", hd.CHAT_MODEL), (123, hd.CHAT_MODEL),
    ("qwen\x00-\x1b[31mbig\r\n", "qwen-[31mbig"),        # 控制字元拿掉
    ("m" * 300, "m" * 200),                              # 最多 200 個字
])
def test_stored_model_is_the_one_the_gateway_says_answered(reported, stored):
    k = Kit()
    rep = hd.chat_reply(ITEMS)
    obj = dict(rep.json)
    if reported is not None:
        obj["model"] = reported
    k.gw.script("chat", hd.reply(obj))
    assert k.llm.analyze(AN, "h").model == stored
    k.gw.script("chat_stream", [{**c, **({"model": reported} if reported is not None else {})}
                                for c in hd.stream_chunks(SUMMARY)])
    assert k.summarizer().summarize(SM).model == stored


# ---- 錯誤怎麼分----
LATER = ("timeout", "network", "rate_limit", "server", "html")
FOR_GOOD = ("auth", "not_found", "cert", "redirect", "too_large", "bad_json", "blocked")


@pytest.mark.parametrize("name", [*CALLS, "summary"])
@pytest.mark.parametrize("kind", [*LATER, *FOR_GOOD])
def test_gateway_errors_map_to_transient_or_bad_output(kind, name):
    k = Kit()
    k.gw.script("chat", hd.gw_error(kind, status=500)).script("chat_stream", hd.gw_error(kind, status=500))
    call = (lambda kk: kk.summarizer().summarize(SM)) if name == "summary" else CALLS[name][0]
    with pytest.raises(Transient if kind in LATER else BadOutput) as e:
        call(k)
    assert str(e.value) == MESSAGES[kind] and clean_error(e.value)
    assert e.value.args == (MESSAGES[kind],)
    assert len(k.gw.calls) == 1                           # 這一層不重試：要不要再試由現有的流程決定
    assert k.dialect.snapshot() == ("json_schema", "chat_template_kwargs", "max_tokens")


@pytest.mark.parametrize("hint, text", [
    ("", MESSAGES["bad_request"]),                                       # 沒說是哪個參數：平常不亂試
    ("temperature", MESSAGES["bad_request"] + "（參數：temperature）"),   # 說了，但不是可以換送法的
    ("prompt", MESSAGES["bad_request"] + "（參數：prompt）"),
    ("reasoning_effort", MESSAGES["bad_request"] + "（參數：reasoning_effort）"),          # 這次根本沒送這個參數
    ("max_completion_tokens", MESSAGES["bad_request"] + "（參數：max_completion_tokens）"),
    ("context", dc.TOO_LONG),                                            # 模型服務說太長
])
def test_bad_request_without_a_usable_hint_is_bad_output(hint, text):
    k = Kit()
    k.gw.script("chat", bad(hint)).script("chat_stream", bad(hint))
    for call in (CALLS["analyze"][0], CALLS["translate"][0], lambda kk: kk.summarizer().summarize(SM)):
        with pytest.raises(BadOutput) as e:
            call(k)
        assert str(e.value) == text and clean_error(e.value)
    assert len(k.gw.calls) == 3
    assert k.dialect.snapshot() == ("json_schema", "chat_template_kwargs", "max_tokens")
    assert dc.TOO_LONG == "這次要給模型讀的內容太長"


def _translator_script(fail: list):
    """先照 fail 丟錯誤，丟完之後照請求裡的句子編號回翻譯。"""
    def answer(details):
        if fail:
            return fail.pop(0)
        user = details["body"]["messages"][1]["content"]
        ids = [int(x) for x in re.findall(r"\[seg (\d+)\]", user.split("## 要翻的句子")[1])]
        return hd.chat_reply({"translations": [{"seg_id": i, "zh": f"第 {i} 句的翻譯"} for i in ids]})
    return answer


def _translator(k):
    s = st.Store(st.meeting_db(st.new_meeting_id()))
    tr = Translator(s, k.translate, retry_base=0.01)
    tr.start()
    return s, tr


def test_translator_gives_up_a_rejected_key_and_moves_on():
    """金鑰被拒不會自己好：算失敗次數，試 MAX_TRIES 次就放棄那一批，後面的句子照樣翻。"""
    k = Kit()
    k.gw.script("chat", _translator_script([hd.gw_error("auth", status=401) for _ in range(MAX_TRIES)]))
    s, tr = _translator(k)
    try:
        tr.submit({"seg_id": 1, "text": "We should ship the release today.", "t_end": 5.0})
        assert hd.wait_until(lambda: tr.given_up == 1)
        assert len(k.gw.sent("chat")) == MAX_TRIES and tr.translated == 0
        assert tr.status()["tr_error"] == "error: BadOutput: " + MESSAGES["auth"]     # 照實顯示原因，不是「連不上」
        tr.submit({"seg_id": 2, "text": "The backup script is ready now.", "t_end": 9.0})
        assert hd.wait_until(lambda: tr.translated == 1)
        assert s.translations() == {2: "第 2 句的翻譯"} and tr.status()["tr_error"] == ""
        assert [c["status"].split(":")[0] for c in s.translate_calls()] == ["error"] * MAX_TRIES + ["ok"]
    finally:
        tr.stop()
        s.close()


def test_translator_keeps_the_batch_while_the_network_is_down():
    """連不上是暫時的：整批留著、不算次數，恢復後補翻。"""
    k = Kit()
    k.gw.script("chat", _translator_script([hd.gw_error("network") for _ in range(MAX_TRIES + 2)]))
    s, tr = _translator(k)
    try:
        tr.submit({"seg_id": 1, "text": "We should ship the release today.", "t_end": 5.0})
        assert hd.wait_until(lambda: len(k.gw.sent("chat")) >= MAX_TRIES + 1)
        assert tr._tries == {} and tr.given_up == 0
        assert hd.wait_until(lambda: tr.translated == 1)
        assert s.translations() == {1: "第 1 句的翻譯"} and tr.given_up == 0 and tr._tries == {}
        calls = s.translate_calls()
        assert [c["status"] for c in calls[:-1]] == ["offline: " + MESSAGES["network"]] * (MAX_TRIES + 2)
        assert calls[-1]["status"] == "ok"
    finally:
        tr.stop()
        s.close()


# ---- 送出前的大小檢查 ----
def test_too_long_is_refused_locally_and_nothing_is_sent():
    k = Kit(context_tokens=24_000)
    big = {**AN, "segments": [{"seg_id": i + 2, "source": "sys", "t_start": 12.0 + i, "text": LINE} for i in range(700)]}
    ask = {**QA, "transcript": [{"seg_id": i + 1, "source": "sys", "t_start": float(i), "text": LINE} for i in range(700)]}
    tr = {**TR, "segments": [{"seg_id": i + 1, "text": LINE} for i in range(700)]}
    for call in (lambda: k.llm.analyze(big, "h"), lambda: k.llm.answer(ask), lambda: k.translate(tr),
                 lambda: k.summarizer(6000).summarize(sm_input(700))):
        with pytest.raises(BadOutput) as e:
            call()
        assert str(e.value) == dc.TOO_LONG
    assert k.gw.calls == [] and k.gw.unscripted == []
    # 剛好讀得下的照送：估計是「1.3 × 粗估的 token 數 + 輸出上限」
    k.gw.script("chat", hd.chat_reply(TRANS))
    room = (24_000 - 2000) / 1.3 - pins_mod.est_tokens(claude.TR_SYSTEM + claude.render_translate({**TR, "segments": []}))
    fits = {**TR, "segments": [{"seg_id": 1, "text": "字" * (int(room) - 20)}]}
    k.translate(fits)
    assert len(k.gw.calls) == 1
    with pytest.raises(BadOutput):
        k.translate({**TR, "segments": [{"seg_id": 1, "text": "字" * (int(room) + 20)}]})
    assert len(k.gw.calls) == 1


def test_size_check_counts_the_format_note_and_the_think_reserve():
    """輸出格式寫進提示（不是 json_schema）或多留思考的份時，同一份輸入可能就放不下了。"""
    system, user = claude.TR_SYSTEM, "字" * 16_400
    kw = dict(model="m", system=system, user=user, schema=claude.SM_SCHEMA, schema_name="x", max_tokens=2000, stream=False)
    ok = ChatConfig("m", 24_000)
    dc._prepare(ok, dc.Dialect(ok), ClaudeLatch(), **kw)
    note = ChatConfig("m", 24_000, json_mode="none")
    with pytest.raises(BadOutput, match=dc.TOO_LONG):
        dc._prepare(note, dc.Dialect(note), ClaudeLatch(), **kw)
    with pytest.raises(BadOutput, match=dc.TOO_LONG):
        dc._prepare(ok, dc.Dialect(ok), ClaudeLatch(), **{**kw, "max_tokens": 2000 + THINK_RESERVE})


def _most_segments(limit: int) -> int:
    """summary.too_short_or_long 還收得下的最多句數。"""
    lo, hi = 10, 10_000
    assert sm.too_short_or_long(sm_input(lo), max_tokens=limit) is None
    assert sm.too_short_or_long(sm_input(hi), max_tokens=limit) is not None
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if sm.too_short_or_long(sm_input(mid), max_tokens=limit) is None else (lo, mid)
    return lo


@pytest.mark.parametrize("thinks", [False, True])
@pytest.mark.parametrize("ctx", [24_000, 28_000, 32_000, 48_000, 64_000, 96_000, 128_000, 200_000])
def test_budgets_always_pass_the_size_check(ctx, thinks):
    """估計說可以的會後摘要、帶滿逐字稿的提問，在三種輸出格式下都通過送出前的檢查。"""
    cfg = hd.fake_cfg(context_tokens=ctx, thinks=thinks)
    assert dc.ask_chars(cfg.chat) == cfg.ask_chars                  # GatewayLLM 自己算的上限和設定算的一樣
    inp = sm_input(_most_segments(cfg.summary_input_limit))
    transcript = [{"seg_id": i + 1, "source": "sys", "t_start": i * 10.0, "text": LINE} for i in range(cfg.ask_chars // 30)]
    if cfg.ask_chars % 30:
        transcript.append({"seg_id": len(transcript) + 1, "source": "mic", "t_start": len(transcript) * 10.0,
                           "text": LINE[:cfg.ask_chars % 30]})
    assert sum(len(s["text"]) for s in transcript) == cfg.ask_chars
    for mode in dc.JSON_MODES:
        k = Kit(context_tokens=ctx, thinks=thinks, json_mode=mode)
        k.gw.script("chat_stream", hd.stream_chunks(SUMMARY)).script("chat", hd.chat_reply(ANSWER))
        k.summarizer(cfg.summary_out_tokens).summarize(inp)
        assert len(k.gw.sent("chat_stream")) == 1, (ctx, thinks, mode)
        # 提問：逐字稿以外的部分（系統提示、面板、之前的問答、問題）估計到 ask_fixed - 600
        system = k.body(method="chat_stream")["messages"][0]["content"].replace(claude.SM_SYSTEM, claude.QA_SYSTEM) \
            .replace(json.dumps(claude.SM_SCHEMA, ensure_ascii=False), json.dumps(claude.QA_SCHEMA, ensure_ascii=False))
        ask = {**QA, "transcript": [], "panel": []}
        other = pins_mod.est_tokens(system) + pins_mod.est_tokens(claude.render_ask(ask))
        card = {"block": "knowledge", "text": "字" * 93}                                  # 面板上一則約 100 token
        one = pins_mod.est_tokens(claude.render_ask({**ask, "panel": [card] * 11})) \
            - pins_mod.est_tokens(claude.render_ask({**ask, "panel": [card] * 10}))
        assert 90 <= one <= 110 and cfg.ask_fixed - 620 - other > 2 * one
        ask["panel"] = [card] * ((cfg.ask_fixed - 620 - other) // one - 1)
        other = pins_mod.est_tokens(system) + pins_mod.est_tokens(claude.render_ask(ask))
        assert cfg.ask_fixed - 1000 < other <= cfg.ask_fixed - 600
        k.llm.answer({**ask, "transcript": transcript, "truncated": True})
        assert len(k.gw.sent("chat")) == 1, (ctx, thinks, mode)
        assert k.body()["messages"][0]["content"] == system


def test_ask_chars_matches_the_spec_examples():
    assert dc.ask_chars(ChatConfig("m", 32_000)) == 12_061
    assert dc.ask_chars(ChatConfig("m", 24_000, thinks=True)) == 6_276
    assert dc.ask_chars(ChatConfig("m", 2_000_000)) == 50_000
    assert Kit(context_tokens=32_000).llm.transcript_chars == 12_061


# ---- 換送法：只往少要求的方向 ----
def test_dialect_step_table():
    def d(**kw):
        return dc.Dialect(ChatConfig("m", 32_000, **kw))
    x = d()
    assert (x.json_mode, x.thinking_off, x.tokens_key) == ("json_schema", "chat_template_kwargs", "max_tokens")
    assert x.step("response_format") == "json_schema" and x.json_mode == "json_object"
    assert x.step("json_schema") is None and x.json_mode == "json_object"        # 現在沒送 json_schema：不是在說這個
    assert x.step("response_format") == "json_object" and x.json_mode == "none"
    assert x.step("response_format") is None and x.step("json_schema") is None and x.json_mode == "none"
    x = d()
    assert x.step("json_schema") == "json_schema" and x.json_mode == "json_object"
    assert x.step("enable_thinking") == "chat_template_kwargs" and x.thinking_off == "reasoning_effort"
    assert x.step("chat_template_kwargs") is None and x.step("enable_thinking") is None
    assert x.step("reasoning_effort") == "reasoning_effort" and x.thinking_off == "none"
    assert x.step("reasoning_effort") is None and x.step("chat_template_kwargs") is None
    assert d().step("chat_template_kwargs") == "chat_template_kwargs"
    assert d().step("reasoning_effort") is None                                   # 現在送的不是它
    x = d()
    assert x.step("max_tokens") == "max_tokens" and x.tokens_key == "max_completion_tokens"
    assert x.step("max_tokens") is None and x.step("max_completion_tokens") is None
    for other in ("", "context", "temperature", "prompt", "language", "content-type", "whatever"):
        before = x.snapshot()
        assert x.step(other) is None and x.snapshot() == before
    # 沒有線索時照固定順序：輸出格式兩步、思考的開關兩步、輸出上限的參數名稱一步
    x = d()
    assert [x.step_blind() for _ in range(7)] == ["json_schema", "json_object", "chat_template_kwargs", "reasoning_effort",
                                                  "max_tokens", None, None]
    assert x.snapshot() == ("none", "none", "max_completion_tokens")
    snap = d(json_mode="json_object", thinking_off="none").snapshot()
    x.restore(snap)
    assert x.snapshot() == ("json_object", "none", "max_tokens")


STEPS = [   # （模型服務說不收的參數, 起點的設定, 改了哪一項, 改成什麼, 記錄裡寫被換掉的是什麼）
    ("response_format", {}, "json_mode", "json_object", "json_schema"),
    ("json_schema", {}, "json_mode", "json_object", "json_schema"),
    ("response_format", {"json_mode": "json_object"}, "json_mode", "none", "json_object"),
    ("chat_template_kwargs", {}, "thinking_off", "reasoning_effort", "chat_template_kwargs"),
    ("enable_thinking", {}, "thinking_off", "reasoning_effort", "chat_template_kwargs"),
    ("reasoning_effort", {"thinking_off": "reasoning_effort"}, "thinking_off", "none", "reasoning_effort"),
    ("max_tokens", {}, "tokens_key", "max_completion_tokens", "max_tokens"),
]


@pytest.mark.parametrize("hint, start, attr, after, label", STEPS)
def test_step_down_in_the_middle_of_a_call(hint, start, attr, after, label, caplog):
    caplog.set_level(logging.WARNING, logger=CHAT_LOG)
    k = Kit(**start)
    before = getattr(k.dialect, attr)
    k.gw.script("chat", bad(hint), hd.chat_reply(ITEMS))
    assert parse_output(k.llm.analyze(AN, "h").raw)[0]["block"] == "discussion"   # 這一輪照樣有條目
    first, second = k.gw.sent("chat")
    assert getattr(k.dialect, attr) == after != before
    old = dc.build_body(k.chat, dc.Dialect(k.chat), model=hd.CHAT_MODEL, system=CALLS["analyze"][1], user=CALLS["analyze"][2],
                        schema=claude.SCHEMA, schema_name="items", max_tokens=2000)
    assert first["body"] == old and second["body"] != old
    assert second["body"] == dc.build_body(k.chat, k.dialect, model=hd.CHAT_MODEL, system=CALLS["analyze"][1],
                                           user=CALLS["analyze"][2], schema=claude.SCHEMA, schema_name="items", max_tokens=2000)
    logs = [r for r in caplog.records if r.name == CHAT_LOG]
    assert [r.getMessage() for r in logs] == [dc.CHAT_STEPPED.format(what=label)] and logs[0].levelno == logging.WARNING
    assert dc.CHAT_STEPPED == "公司的模型不接受「{what}」，這次執行已經改用它接受的送法。"
    # 同一份送法的另一個物件（翻譯）第一次送就照改過的，不用再碰一次釘子
    k.gw.script("chat", hd.chat_reply(TRANS))
    k.translate(TR)
    third = k.body()
    assert len(k.gw.sent("chat")) == 3 and len([r for r in caplog.records if r.name == CHAT_LOG]) == 1
    assert (after if attr == "tokens_key" else "max_tokens") in third
    if attr == "json_mode":
        assert third.get("response_format", {}).get("type") == (None if after == "none" else after)
    if attr == "thinking_off":
        assert ("chat_template_kwargs" in third, "reasoning_effort" in third) == (False, after == "reasoning_effort")


def _reject_schema_with_enum(details):
    rf = details["body"].get("response_format") or {}
    if rf.get("type") == "json_schema" and '"enum"' in json.dumps(rf["json_schema"]["schema"]):
        return bad("json_schema")
    return hd.chat_reply(ITEMS)


def test_real_schema_is_rejected_where_a_toy_one_passes():
    """後端只收簡單的 json_schema：真的輸出格式有 enum，被拒絕後改成 json_object；簡單的格式不受影響。"""
    k = Kit()
    k.gw.script("chat", _reject_schema_with_enum)
    toy = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    dc.call_json(k.gw, k.chat, k.dialect, k.latch, model="m", system="s", user="u", schema=toy, schema_name="toy",
                 max_tokens=10, timeout=5)
    assert k.dialect.json_mode == "json_schema" and len(k.gw.calls) == 1
    k.llm.analyze(AN, "h")
    assert k.dialect.json_mode == "json_object" and len(k.gw.calls) == 3
    assert k.body()["response_format"] == {"type": "json_object"}
    assert json.dumps(claude.SCHEMA, ensure_ascii=False) in k.body()["messages"][0]["content"]   # 格式改寫進提示裡


def test_step_down_also_before_the_first_stream_line():
    k = Kit()
    k.gw.script("chat_stream", bad("response_format"), hd.stream_chunks(SUMMARY))
    assert json.loads(k.summarizer().summarize(SM).raw) == SUMMARY
    first, second = k.gw.sent("chat_stream")
    assert first["body"]["response_format"]["type"] == "json_schema" and second["body"]["response_format"] == {"type": "json_object"}
    assert k.dialect.json_mode == "json_object" and k.gw.streams == ["error", "done"]


def test_a_change_made_by_another_thread_is_not_stepped_twice(caplog):
    """兩條執行緒同時被拒：先到的換了送法，後到的照新的再送一次就好，不能再往下換一級。"""
    caplog.set_level(logging.WARNING, logger=CHAT_LOG)
    k = Kit()

    def answer(details):
        if len(k.gw.sent("chat")) == 1:
            assert k.dialect.step("response_format") == "json_schema"    # 「另一條執行緒」先換了
            return bad("response_format")
        return hd.chat_reply(ITEMS)
    k.gw.script("chat", answer)
    k.llm.analyze(AN, "h")
    assert k.dialect.json_mode == "json_object" and len(k.gw.sent("chat")) == 2
    assert k.body()["response_format"] == {"type": "json_object"}
    assert [r for r in caplog.records if r.name == CHAT_LOG] == []


def test_at_most_five_steps_in_one_call():
    k = Kit()
    k.gw.script("chat", bad())
    with pytest.raises(BadOutput):
        dc.call_json(k.gw, k.chat, k.dialect, k.latch, model="m", system="s", user="u", schema=claude.SCHEMA,
                     schema_name="items", max_tokens=10, timeout=5, blind=True)
    assert len(k.gw.calls) == dc.MAX_STEPS + 1 == 6


def test_adapters_cannot_be_built_without_the_shared_latch_and_dialect():
    k = Kit()
    for cls, extra in ((dc.GatewayLLM, {}), (dc.GatewayTranslate, {}), (dc.GatewaySummarizer, {"out_tokens": 100})):
        for kw in ({}, {"guard": k.latch}, {"dialect": k.dialect}, {"guard": None, "dialect": k.dialect},
                   {"guard": k.latch, "dialect": None}):
            with pytest.raises(TypeError):
                cls(k.gw, k.chat, **kw, **extra)
        with pytest.raises(TypeError):
            cls(k.gw, k.chat, k.latch, k.dialect, **extra)        # 一定要寫出名稱
    with pytest.raises(TypeError):
        dc.GatewaySummarizer(k.gw, k.chat, guard=k.latch, dialect=k.dialect)
    with pytest.raises(TypeError):
        dc.probe(k.gw, k.chat)


# ---- Claude 的開關 ----
@pytest.mark.parametrize("model", ["claude-x", "anthropic/sonnet", "bedrock/us.Anthropic.Claude-9", "cl\x00aude-x",
                                   "ｃｌａｕｄｅ", "c\u200blaude-3", "sonnet-4", "opus", "vertex/Haiku-4.5",
                                   ["claude-x"], {"id": "anthropic/x"}])
def test_a_reply_that_says_claude_trips_the_latch_for_everything(model, caplog):
    caplog.set_level(logging.WARNING)
    k = Kit()
    k.gw.script("chat", hd.chat_reply(ITEMS, model=model)).script("chat_stream", hd.stream_chunks(SUMMARY))
    with pytest.raises(BadOutput) as e:
        k.llm.analyze(AN, "h")
    assert str(e.value) == CLAUDE_REPLY and k.latch.tripped and clean_error(e.value)
    assert e.value.model is None and e.value.usage is None           # 這份回覆完全不收
    assert len(k.gw.calls) == 1
    # 之後：同一個物件、另一個物件、摘要、之後才建立的物件，全部不送。
    # 這些沒有送出去，句子和「這一次的回覆是 Claude」不一樣：存進會議資料之後才分得出哪一次真的到了 Claude
    later = dc.GatewayLLM(k.gw, k.chat, guard=k.latch, dialect=dc.Dialect(k.chat))
    for call in (lambda: k.llm.analyze(AN, "h"), lambda: k.llm.answer(QA), lambda: k.llm.recap(RC),
                 lambda: k.llm.check_duplicates(DD, "h"), lambda: k.translate(TR), lambda: k.summarizer().summarize(SM),
                 lambda: later.analyze(AN, "h"),
                 lambda: dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect),
                 lambda: dc.probe_summary(k.gw, k.chat, guard=k.latch, dialect=k.dialect)):
        with pytest.raises(BadOutput) as e:
            call()
        assert str(e.value) == CLAUDE_STOPPED and CLAUDE_SAID not in str(e.value) and clean_error(e.value)
    assert len(k.gw.calls) == 1
    assert [r.getMessage() for r in caplog.records].count(CLAUDE_REPLY) == 1      # 只記一次
    # 別的開關不受影響（設定精靈每個候選模型用一個新的）
    other = Kit(gw=k.gw)
    k.gw.script("chat", hd.chat_reply(ITEMS, model="qwen-real"))
    assert other.llm.analyze(AN, "h").model == "qwen-real"


@pytest.mark.parametrize("model", [None, "", 123, True, 1.5, ["qwen-real"], {"id": "qwen"}, "octopus-7", "qwen-chat"])
def test_a_reply_model_field_that_does_not_say_claude_is_accepted(model):
    k = Kit()
    rep = hd.chat_reply(ITEMS, model="x")
    rep.json["model"] = model
    k.gw.script("chat", rep)
    res = k.llm.analyze(AN, "h")
    assert not k.latch.tripped
    assert res.model == (model if isinstance(model, str) and model else hd.CHAT_MODEL)   # 不是文字的：記設定的那個名稱


def test_claude_in_a_stream_closes_it_and_keeps_nothing():
    k = Kit()
    chunks = hd.stream_chunks(SUMMARY, pieces=6)
    chunks[3]["model"] = "claude-opus-9"                   # 寫到一半才說是 Claude
    k.gw.script("chat_stream", chunks).script("chat", hd.chat_reply(ITEMS))
    seen = []
    with pytest.raises(BadOutput) as e:
        k.summarizer().summarize(SM, on_progress=lambda *a: seen.append(a))
    assert str(e.value) == CLAUDE_REPLY and k.latch.tripped and k.gw.streams == ["closed"]
    assert e.value.model is None and e.value.usage is None
    with pytest.raises(BadOutput):
        k.llm.analyze(AN, "h")
    with pytest.raises(BadOutput):
        k.summarizer().summarize(SM)
    assert len(k.gw.calls) == 1


# ---- 連線檢查 ----
def test_probe_sends_only_fixed_text_with_the_real_schemas():
    k = Kit(summary_model="qwen-big", timeout_sec=30.0)
    k.gw.script("chat", hd.chat_reply(EMPTY_ITEMS, model="qwen-a")).script("chat_stream", hd.stream_chunks(SUMMARY))
    res = dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect)
    assert res == {"json_mode": "json_schema", "thinking_off": "chat_template_kwargs", "thinks": False, "weak": False,
                   "ms": res["ms"], "tried": []} and isinstance(res["ms"], int) and res["ms"] >= 1
    assert [m for m, _ in k.gw.calls] == ["chat", "chat_stream"]
    one, two = k.gw.sent("chat")[0], k.gw.sent("chat_stream")[0]
    fixed = [{"role": "system", "content": dc.PROBE_SYSTEM}, {"role": "user", "content": dc.PROBE_USER}]
    assert one["body"]["messages"] == fixed and two["body"]["messages"] == fixed
    assert one["body"]["response_format"]["json_schema"] == {"name": "items", "strict": True, "schema": claude.SCHEMA}
    assert two["body"]["response_format"]["json_schema"] == {"name": "summary", "strict": True, "schema": claude.SM_SCHEMA}
    assert (one["body"]["model"], two["body"]["model"]) == (hd.CHAT_MODEL, "qwen-big")
    assert (one["body"]["max_tokens"], two["body"]["max_tokens"]) == (300 + THINK_RESERVE, 600 + THINK_RESERVE)
    assert one["timeout"] == 60.0 and two["body"]["stream"] is True and one["body"]["stream"] is False
    assert dc.PROBE_SYSTEM == "你是連線測試。照指定的 JSON 格式回覆，每個清單都留空。"
    assert dc.PROBE_USER == "這是連線測試，沒有會議內容。請回覆空的結果。"
    # 啟動時的檢查（full=False）只送分析格式的那一次
    k2 = Kit()
    k2.gw.script("chat", hd.chat_reply(EMPTY_ITEMS))
    assert dc.probe(k2.gw, k2.chat, guard=k2.latch, full=False)["weak"] is False
    assert [m for m, _ in k2.gw.calls] == ["chat"]


@pytest.mark.parametrize("first, stream, thinks", [
    (hd.chat_reply(EMPTY_ITEMS), hd.stream_chunks(SUMMARY), False),
    (hd.chat_reply(EMPTY_ITEMS, reasoning="先想一下……"), hd.stream_chunks(SUMMARY), True),
    (hd.chat_reply("<think>先想一下</think>" + json.dumps(EMPTY_ITEMS)), hd.stream_chunks(SUMMARY), True),
    (hd.chat_reply("<think> </think>" + json.dumps(EMPTY_ITEMS), reasoning="  "), hd.stream_chunks(SUMMARY), False),
    (hd.chat_reply(EMPTY_ITEMS), hd.stream_chunks(SUMMARY, reasoning="想……"), True),
    (hd.chat_reply(EMPTY_ITEMS), hd.stream_chunks("<think>想</think>" + json.dumps(SUMMARY)), True),
])
def test_probe_reports_a_model_that_still_thinks(first, stream, thinks):
    k = Kit()
    k.gw.script("chat", first).script("chat_stream", stream)
    res = dc.probe(k.gw, k.chat, guard=k.latch)
    assert res["thinks"] is thinks and res["weak"] is False


@pytest.mark.parametrize("first, stream", [
    (hd.chat_reply({"results": []}), hd.stream_chunks(SUMMARY)),                       # 是 JSON，但不是約定的欄位
    (hd.chat_reply({"items": [{"block": "nope", "text": 1}]}), hd.stream_chunks(SUMMARY)),
    (hd.chat_reply(EMPTY_ITEMS), hd.stream_chunks({"overview": []})),                  # 摘要少了欄位
    (hd.chat_reply(EMPTY_ITEMS), hd.stream_chunks({**SUMMARY, "todos": "沒有"})),
])
def test_probe_marks_a_reply_that_fails_its_check_as_weak(first, stream):
    k = Kit()
    k.gw.script("chat", first).script("chat_stream", stream)
    res = dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect)
    assert res["weak"] is True and res["json_mode"] == "json_schema" and res["tried"] == []


def test_probe_walks_blindly_and_returns_where_it_ended(caplog):
    caplog.set_level(logging.WARNING, logger=CHAT_LOG)
    k = Kit()

    def picky(details):   # 什麼都不說，只是不收 response_format 和 chat_template_kwargs
        b = details["body"]
        if "response_format" in b or "chat_template_kwargs" in b:
            return bad(status=422)
        return hd.chat_reply(EMPTY_ITEMS) if not b["stream"] else hd.stream_chunks(SUMMARY)
    k.gw.script("chat", picky).script("chat_stream", picky)
    res = dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect)
    assert res["tried"] == ["json_schema", "json_object", "chat_template_kwargs"]
    assert (res["json_mode"], res["thinking_off"], res["weak"]) == ("none", "reasoning_effort", True)   # 只能靠提示要求格式
    assert k.dialect.snapshot() == ("none", "reasoning_effort", "max_tokens")      # 共用的那一份留著結果
    assert len(k.gw.sent("chat")) == 4 and len(k.gw.sent("chat_stream")) == 1
    last = k.body()
    assert dc.JSON_NOTE in last["messages"][0]["content"] and last["messages"][0]["content"].startswith(dc.PROBE_SYSTEM)
    assert last["messages"][1]["content"] == dc.PROBE_USER and last["reasoning_effort"] == "none"
    assert [r.getMessage() for r in caplog.records if r.name == CHAT_LOG] == [dc.CHAT_STEPPED.format(what=x) for x in res["tried"]]
    # 沒給共用的送法：用一份新的，從設定寫的那一種開始
    k2 = Kit(json_mode="json_object", thinking_off="none")
    k2.gw.script("chat", hd.chat_reply(EMPTY_ITEMS))
    res2 = dc.probe(k2.gw, k2.chat, guard=k2.latch, full=False)
    assert (res2["json_mode"], res2["thinking_off"], res2["tried"]) == ("json_object", "none", [])


def test_probe_blind_walk_in_the_stream_too():
    k = Kit()

    def stream_only(details):   # 一般的請求都收；串流不收 json_schema
        b = details["body"]
        if b["stream"]:
            return bad() if b.get("response_format", {}).get("type") == "json_schema" else hd.stream_chunks(SUMMARY)
        return hd.chat_reply(EMPTY_ITEMS)
    k.gw.script("chat", stream_only).script("chat_stream", stream_only)
    res = dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect)
    assert res["tried"] == ["json_schema"] and res["json_mode"] == "json_object" and res["weak"] is False
    assert k.gw.streams == ["error", "done"]


def test_probe_restores_the_dialect_when_nothing_works():
    k = Kit()
    k.gw.script("chat", bad())
    with pytest.raises(BadOutput) as e:
        dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect)
    assert str(e.value) == MESSAGES["bad_request"] and clean_error(e.value)
    assert len(k.gw.calls) == 6                                                    # 1 次加 5 步
    assert k.dialect.snapshot() == ("json_schema", "chat_template_kwargs", "max_tokens")
    # 第一步過了、串流那一步怎麼試都不行：也改回來
    k = Kit()
    k.gw.script("chat", lambda d: bad() if "response_format" in d["body"] else hd.chat_reply(EMPTY_ITEMS))
    k.gw.script("chat_stream", bad())
    with pytest.raises(BadOutput):
        dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect)
    assert k.dialect.snapshot() == ("json_schema", "chat_template_kwargs", "max_tokens")
    assert len(k.gw.sent("chat")) == 3 and len(k.gw.sent("chat_stream")) == 4      # 剩下三步試完


@pytest.mark.parametrize("kind, exc", [("server", Transient), ("timeout", Transient), ("auth", BadOutput),
                                       ("not_found", BadOutput)])
def test_probe_ends_at_once_on_an_error_that_is_not_about_parameters(kind, exc):
    k = Kit()
    k.gw.script("chat", hd.gw_error(kind, status=500))
    with pytest.raises(exc) as e:
        dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect)
    assert str(e.value) == MESSAGES[kind] and len(k.gw.calls) == 1
    assert k.dialect.snapshot() == ("json_schema", "chat_template_kwargs", "max_tokens")


def test_probe_trips_the_latch_it_was_given():
    k = Kit()
    fresh = ClaudeLatch()                                   # 設定精靈：每個候選模型一個新的開關
    k.gw.script("chat", hd.chat_reply(EMPTY_ITEMS, model="claude-3"))
    with pytest.raises(BadOutput) as e:
        dc.probe(k.gw, k.chat, guard=fresh)
    assert str(e.value) == CLAUDE_REPLY and fresh.tripped and not k.latch.tripped
    assert len(k.gw.calls) == 1                             # 串流那一步沒有送
    k.gw.script("chat", hd.chat_reply(EMPTY_ITEMS)).script("chat_stream", hd.stream_chunks(SUMMARY, model="Claude"))
    with pytest.raises(BadOutput):
        dc.probe(k.gw, k.chat, guard=k.latch)               # 摘要的模型才是 Claude：一樣扳下來
    assert k.latch.tripped and k.gw.streams == ["closed"]


def _by_model(answers: dict):
    """照請求的模型名稱回答：值是回覆裡要寫的 model，或要丟的錯誤。"""
    def reply(details):
        got = answers[details["body"]["model"]]
        return got if isinstance(got, Exception) else hd.chat_reply(EMPTY_ITEMS, model=got)
    return reply


def test_start_up_probe_also_asks_a_separate_summary_model_who_answers():
    """每次啟動的檢查（full=False）：摘要另外設了模型時，也要用固定的測試內容問它一次是誰回答的。
    不然那個名稱背後是 Claude，要等第一次按「產生摘要」、整場逐字稿都送出去了才會發現。"""
    fixed = [{"role": "system", "content": dc.PROBE_SYSTEM}, {"role": "user", "content": dc.PROBE_USER}]
    k = Kit(summary_model="big-summary-alias", timeout_sec=30.0)
    k.gw.script("chat", _by_model({hd.CHAT_MODEL: "qwen-real", "big-summary-alias": "claude-opus-9"}))
    with pytest.raises(BadOutput) as e:
        dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect, full=False)
    assert str(e.value) == CLAUDE_REPLY and k.latch.tripped and clean_error(e.value)
    sent = k.gw.sent("chat")
    assert [m for m, _ in k.gw.calls] == ["chat", "chat"]                   # 沒有串流，也沒有第三次
    assert [d["body"]["model"] for d in sent] == [hd.CHAT_MODEL, "big-summary-alias"]
    assert all(d["body"]["messages"] == fixed and d["body"]["stream"] is False for d in sent)   # 只有固定的測試內容
    assert sent[1]["body"]["response_format"]["json_schema"]["name"] == "items"
    assert sent[1]["body"]["max_tokens"] == 300 + THINK_RESERVE and sent[1]["timeout"] == 60.0
    # 扳下來之後，用這個開關的摘要什麼都不送：整場逐字稿沒有離開這台電腦
    with pytest.raises(BadOutput) as e:
        k.summarizer().summarize(sm_input(model="big-summary-alias"))
    assert str(e.value) == CLAUDE_STOPPED and len(k.gw.calls) == 2 and k.gw.sent("chat_stream") == []

    # 摘要的模型是真的對話模型：檢查照常通過，結果和沒有另外設模型時一樣
    k = Kit(summary_model="qwen-big")
    k.gw.script("chat", _by_model({hd.CHAT_MODEL: "qwen-real", "qwen-big": "qwen-big-real"}))
    res = dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect, full=False)
    assert not k.latch.tripped and res["weak"] is False and res["tried"] == []
    assert [d["body"]["model"] for d in k.gw.sent("chat")] == [hd.CHAT_MODEL, "qwen-big"]


@pytest.mark.parametrize("summary_model", ["", hd.CHAT_MODEL])
def test_start_up_probe_asks_once_when_the_summary_uses_the_same_model(summary_model):
    k = Kit(summary_model=summary_model)
    k.gw.script("chat", hd.chat_reply(EMPTY_ITEMS))
    dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect, full=False)
    assert [m for m, _ in k.gw.calls] == ["chat"]


@pytest.mark.parametrize("kind", ["not_found", "timeout", "server", "auth", "bad_request"])
def test_start_up_probe_ignores_other_trouble_with_the_summary_model(kind):
    """摘要的模型現在不能用（名稱打錯、太慢……）不是啟動時要管的事：分析那一項照樣算通過，
    檢查時學到的送法也留著（開會時模型服務不會再說一次是哪個參數）。那是 --check 會報的。"""
    k = Kit(summary_model="qwen-big")

    def service(details):
        b = details["body"]
        if b["model"] == "qwen-big":
            return hd.gw_error(kind, status=500)
        return bad() if "response_format" in b else hd.chat_reply(EMPTY_ITEMS)   # 分析的模型：不說原因，只是不收格式
    k.gw.script("chat", service)
    res = dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect, full=False)
    assert not k.latch.tripped
    assert res["json_mode"] == "none" and k.dialect.snapshot()[0] == "none"      # 第一步找到的送法沒有被改回去
    assert [d["body"]["model"] for d in k.gw.sent("chat")][-1] == "qwen-big" and k.gw.sent("chat_stream") == []
    assert len([d for d in k.gw.sent("chat") if d["body"]["model"] == "qwen-big"]) == 1   # 不照固定順序換送法試


def test_full_probe_checks_the_summary_model_in_its_stream_not_twice():
    k = Kit(summary_model="qwen-big")
    k.gw.script("chat", hd.chat_reply(EMPTY_ITEMS)).script("chat_stream", hd.stream_chunks(SUMMARY))
    dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect)
    assert [(m, d["body"]["model"]) for m, d in k.gw.calls] == [("chat", hd.CHAT_MODEL), ("chat_stream", "qwen-big")]


# ---- 輸入的版本、不支援的內容 ----
def test_wrong_prompt_versions_are_refused_before_sending():
    k = Kit()
    for call in (lambda: k.llm.analyze({**AN, "prompt_version": "p1-0"}, "h"),
                 lambda: k.llm.check_duplicates({**DD, "prompt_version": "dd-9"}, "h"),
                 lambda: k.llm.recap({**RC, "prompt_version": "rc-0"}),
                 lambda: k.llm.answer({**QA, "prompt_version": "qa-4"}),
                 lambda: k.summarizer().summarize({**SM, "prompt_version": "sm-0"}),
                 lambda: k.summarizer().summarize({**SM, "model": "claude-opus-5-5"})):   # 輸入寫的模型不是實際要送的
        with pytest.raises(BadOutput):
            call()
    assert k.gw.calls == []
    k.gw.script("chat", hd.chat_reply(DEDUP))
    k.llm.check_duplicates({**DD, "prompt_version": "dd-1"}, "h")                 # 舊版的重複檢查規則也認得
    assert k.body()["messages"][0]["content"] == claude.DD_RULES["dd-1"][0]


@pytest.mark.parametrize("extra", [
    {"pinned": [{"name": "a.md", "sha": "x", "ref": "a.md"}]}, {"project": {"sha": "x"}},
    {"screens": [{"id": 1, "t": 1.0, "sha": "x", "w": 1, "h": 1}]}, {"snippets": []},
])
def test_pinned_files_project_and_screens_are_refused(extra):
    k = Kit()
    for call in (lambda: k.llm.analyze({**AN, **extra}, "h"), lambda: k.llm.answer({**QA, **extra})):
        with pytest.raises(BadOutput) as e:
            call()
        assert str(e.value) == "小程式版不支援釘選檔案、專案資料夾和畫面截圖"
    assert k.gw.calls == []


# ---- 會後摘要的串流 ----
class Tick:
    """假的時鐘：每問一次走 step 秒。"""

    def __init__(self, step: float):
        self.t, self.step = 0.0, step

    def __call__(self) -> float:
        self.t += self.step
        return self.t


def test_summary_request_and_record():
    k = Kit(summary_model="qwen-big", thinks=True, timeout_sec=45.0)
    inp = sm_input(model="qwen-big")
    k.gw.script("chat_stream", hd.stream_chunks(SUMMARY, usage=(900, 300)))
    s = k.summarizer(6000)
    res = s.summarize(inp)
    sent = k.gw.sent("chat_stream")[0]
    assert sent["body"] == {
        "model": "qwen-big", "temperature": 0.2, "max_tokens": 6000 + THINK_RESERVE, "stream": True,
        "messages": [{"role": "system", "content": claude.SM_SYSTEM}, {"role": "user", "content": claude.render_summary(inp)}],
        "response_format": {"type": "json_schema", "json_schema": {"name": "summary", "strict": True, "schema": claude.SM_SCHEMA}},
        "chat_template_kwargs": {"enable_thinking": False}}
    assert sent["idle_timeout"] == 180.0                    # 設定的等待時間的兩倍，會先想一段的再加倍
    assert json.loads(res.raw) == SUMMARY and res.model == "qwen-big"
    assert res.usage == {"input": 900, "cache_write": 0, "cache_read": 0, "output": 300}   # 模型服務自己送了用量才有
    assert s.request(inp) == {"model": "qwen-big", "effort": "none", "max_tokens": 6000}
    assert k.gw.streams == ["done"] and k.gw.sent("chat") == []
    k2 = Kit()
    k2.gw.script("chat_stream", hd.stream_chunks(SUMMARY))
    assert k2.summarizer().summarize(SM).usage is None and k2.gw.sent("chat_stream")[0]["idle_timeout"] == 120.0


def test_summary_progress_at_most_once_a_second_and_phases():
    k = Kit()
    text = json.dumps(SUMMARY, ensure_ascii=False)
    thinking = [{"choices": [{"index": 0, "delta": {"reasoning_content": "想" * 50}, "finish_reason": None}]} for _ in range(4)]
    thinking += [{"choices": [{"index": 0, "delta": {"reasoning": "再想"}, "finish_reason": None}]}]
    writing = hd.stream_chunks(text, pieces=10)[1:]
    k.gw.script("chat_stream", hd.stream_chunks(text, pieces=10)[:1] + thinking + writing)
    seen = []
    res = k.summarizer(clock=Tick(0.4)).summarize(SM, on_progress=lambda *a: seen.append(a))
    assert res.raw == text
    secs = [s for _, _, s in seen]
    assert len(seen) >= 4 and all(b - a >= 1.0 for a, b in zip(secs, secs[1:])) and secs[0] >= 1.0
    packets = 1 + len(thinking) + len(writing)
    assert len(seen) <= packets * 0.4 + 1 < packets                  # 每個封包 0.4 秒：不會每個都回報
    phases = [p for p, _, _ in seen]
    assert phases[0] == "thinking" and phases[-1] == "writing" and phases == sorted(phases)   # 想完才寫
    assert all(c == 0 for p, c, _ in seen if p == "thinking")        # 想的過程不算字數、不留
    assert [c for _, c, _ in seen] == sorted(c for _, c, _ in seen) and seen[-1][1] <= len(text)
    assert "想" not in res.raw


def test_summary_wall_limit_stops_and_closes_the_stream():
    k = Kit()
    k.gw.script("chat_stream", hd.stream_chunks(SUMMARY, pieces=20))
    with pytest.raises(Transient) as e:
        k.summarizer(clock=Tick(200.0)).summarize(SM)
    assert str(e.value) == "超過 15 分鐘還沒寫完，已停止" and k.gw.streams == ["closed"]
    assert len(k.gw.sent("chat_stream")) == 1


@pytest.mark.parametrize("kind, exc, text", [
    ("network", Transient, MESSAGES["network"] + "（中途斷掉）"),
    ("timeout", Transient, MESSAGES["timeout"] + "（中途斷掉）"),
    ("server", Transient, MESSAGES["server"] + "（中途斷掉）"),
    ("bad_json", BadOutput, MESSAGES["bad_json"]),
    ("bad_request", BadOutput, MESSAGES["bad_request"] + "（參數：response_format）"),   # 開始收了就不換送法
])
def test_summary_failure_in_the_middle_of_the_stream(kind, exc, text):
    k = Kit()
    chunks = hd.stream_chunks(SUMMARY, pieces=6)
    k.gw.script("chat_stream", chunks[:3] + [hd.gw_error(kind, hint="response_format")] + chunks[3:])
    with pytest.raises(exc) as e:
        k.summarizer().summarize(SM)
    assert str(e.value) == text and clean_error(e.value)
    assert len(k.gw.sent("chat_stream")) == 1 and k.gw.streams == ["error"]
    assert k.dialect.json_mode == "json_schema"


@pytest.mark.parametrize("finish, reason", [("length", "length"), ("content_filter", "content_filter"),
                                            (None, "串流提早結束"), ("x\x00" * 60, "x" * 40)])
def test_summary_that_does_not_finish_with_stop(finish, reason):
    k = Kit()
    chunks = hd.stream_chunks(SUMMARY, finish=None, usage=(900, 8000), model="qwen-b")
    if finish is not None:
        chunks.insert(-1, {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
    k.gw.script("chat_stream", chunks)
    with pytest.raises(BadOutput) as e:
        k.summarizer().summarize(SM)
    assert str(e.value) == f"模型沒有正常結束：{reason}"
    assert e.value.model == "qwen-b" and e.value.usage == {"input": 900, "cache_write": 0, "cache_read": 0, "output": 8000}


def test_summary_reply_that_is_not_json():
    k = Kit()
    k.gw.script("chat_stream", hd.stream_chunks("這場會議主要在談 CI。"))
    with pytest.raises(BadOutput) as e:
        k.summarizer().summarize(SM)
    assert str(e.value) == "模型的回覆不是約定的格式"
    k.gw.script("chat_stream", hd.stream_chunks("<think>先整理</think>```json\n" + json.dumps(SUMMARY, ensure_ascii=False) + "\n```"))
    assert json.loads(k.summarizer().summarize(SM).raw) == SUMMARY


def test_nothing_about_the_request_is_logged(caplog):
    caplog.set_level(logging.DEBUG)
    k = Kit()
    k.gw.script("chat", bad("response_format"), hd.chat_reply(ITEMS)).script("chat_stream", hd.stream_chunks(SUMMARY))
    k.llm.analyze(AN, "h")
    k.summarizer().summarize(SM)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "重建資料庫" not in text and LINE not in text and hd.TEST_KEY not in text


# ---- 接到現有的流程 ----
ASKS = {1: "「重建資料庫要花多久？」可以知道瓶頸在哪", 2: "「平行跑會不會互相搶資料？」先確認風險",
        3: "「問卷改時間要通知誰？」避免有人撲空"}


def _by_schema(details):
    name = details["body"]["response_format"]["json_schema"]["name"]
    user = details["body"]["messages"][1]["content"]
    if name == "items":
        seg = int(re.findall(r"\[seg (\d+) \|", user.split("## 新逐字稿")[1])[0])
        return hd.chat_reply({"items": [{"block": "discussion", "text": ASKS[seg], "source_seg": seg, "project_ref": ""}],
                              "terms": [], "lookups": []},
                             model="qwen-real")
    if name == "dedup":
        n = len(re.findall(r"^候選 \d+", user, flags=re.M))
        return hd.chat_reply({"results": [{"candidate": i + 1, "reason": "", "duplicate_of": 0} for i in range(n)]})
    if name == "answer":
        return hd.chat_reply({"answer": "因為每個檔案都重建資料庫。", "source_segs": [1]})
    raise AssertionError(name)


def test_full_pipeline_round_with_qwen():
    k = Kit()
    k.gw.script("chat", _by_schema)
    s = st.Store(st.meeting_db(st.new_meeting_id()))
    try:
        p = Pipeline(s, k.llm, version=P3_4)
        assert p.status["sends_data"] is True and p.status["llm"] == hd.CHAT_MODEL
        p.on_segment(make_segment(1, "sys", 0.0, 8.0, "整合測試每個檔案都重建資料庫，所以 CI 很慢。"))
        r1 = p.tick(30.0)
        assert r1["status"] == "ok" and [it["block"] for it in r1["items"]] == ["discussion"]
        p.on_segment(make_segment(2, "sys", 31.0, 39.0, "我們打算把測試改成平行跑，預計下週完成。"))
        r2 = p.tick(60.0)
        assert r2["status"] == "ok" and len(p.panel) == 2
        calls = s.llm_calls()
        assert [c["model"] for c in calls] == ["qwen-real", "qwen-real"]            # 記實際回答的模型
        assert [c["prompt_version"] for c in calls] == [P3_4, P3_4]
        assert calls[0]["usage"] == {"input": 120, "cache_write": 0, "cache_read": 0, "output": 30}
        assert [c["prompt_version"] for c in s.dedup_calls()] == ["dd-2"]           # 第二輪有做重複檢查
        assert p.status["usage"]["analysis"]["input"] == 240 and p.status["cost_usd"] == 0.0
        # 提問也走同一個模型
        asker = Asker(s, p, k.llm)
        asker.ask("為什麼 CI 會慢？")
        assert asker.drain(10)
        row = s.ask_calls()[0]
        assert row["status"] == "ok" and row["prompt_version"] == "qa-5" and row["model"] == hd.CHAT_MODEL
        # 金鑰被拒：這一輪記成 bad_output 加上那句話，不是「斷網」；連不上才是 offline
        p.on_segment(make_segment(3, "sys", 61.0, 69.0, "另外問卷要改成活動當天發。"))
        k.gw.script("chat", hd.gw_error("auth", status=401))
        r3 = p.tick(90.0)
        assert r3["status"] == "bad_output: " + MESSAGES["auth"] and p.status["offline"] is False
        assert p.status["last_error"] == r3["status"]
        k.gw.script("chat", hd.gw_error("network"))
        r4 = p.tick(120.0)
        assert r4["status"] == "offline: " + MESSAGES["network"] and p.status["offline"] is True
        k.gw.script("chat", _by_schema)
        assert p.tick(150.0)["status"] == "ok" and p.status["offline"] is False and p.status["unanalyzed"] == 0
    finally:
        s.close()


def test_importing_chat_loads_neither_the_claude_sdk_nor_an_http_client():
    code = ("import sys; import meeting_tool.desk.chat; "
            "print(sorted(m for m in ('anthropic', 'httpx2', 'httpx', 'faster_whisper', 'ctranslate2') if m in sys.modules))")
    out = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=str(ROOT), capture_output=True, text=True,
                         encoding="utf-8", timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"


# ---- 會後摘要另外設的模型：自己檢查，不看分析那一項過不過 ----
@pytest.mark.parametrize("kind", ["not_found", "timeout", "auth", "server"])
def test_start_up_probe_asks_the_summary_model_even_when_analysis_fails(kind):
    """分析的模型現在不能用（名稱打錯、逾時……）和摘要的模型背後是不是 Claude 無關：照樣要問它一次。
    不問的話，要等第一次按「產生摘要」、整場逐字稿送出去之後才會發現。"""
    k = Kit(summary_model="big-summary-alias")
    k.gw.script("chat", _by_model({hd.CHAT_MODEL: hd.gw_error(kind, status=500), "big-summary-alias": "claude-opus-9"}))
    with pytest.raises(BadOutput) as e:
        dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect, full=False)
    assert str(e.value) == CLAUDE_REPLY and k.latch.tripped and clean_error(e.value)
    assert [d["body"]["model"] for d in k.gw.sent("chat")] == [hd.CHAT_MODEL, "big-summary-alias"]
    assert k.gw.sent("chat")[1]["body"]["messages"][-1]["content"] == dc.PROBE_USER      # 只有固定的測試內容
    # 摘要的模型是真的對話模型：丟出來的還是分析那一次的失敗，開關沒有動
    k = Kit(summary_model="qwen-big")
    k.gw.script("chat", _by_model({hd.CHAT_MODEL: hd.gw_error(kind, status=500), "qwen-big": "qwen-big-real"}))
    with pytest.raises((BadOutput, Transient)) as e:
        dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect, full=False)
    assert str(e.value) == MESSAGES[kind] and not k.latch.tripped
    assert [d["body"]["model"] for d in k.gw.sent("chat")] == [hd.CHAT_MODEL, "qwen-big"]


def test_probe_can_leave_the_summary_model_to_its_own_check():
    """summary=False：只檢查分析的模型（啟動檢查把摘要的模型另外印成一行時用）。"""
    k = Kit(summary_model="qwen-big")
    k.gw.script("chat", hd.chat_reply(EMPTY_ITEMS))
    for full in (False, True):
        dc.probe(k.gw, k.chat, guard=k.latch, dialect=k.dialect, full=full, summary=False)
    assert [(m, d["body"]["model"]) for m, d in k.gw.calls] == [("chat", hd.CHAT_MODEL)] * 2
    assert dc.separate_summary(k.chat) is True
    assert dc.separate_summary(Kit().chat) is False and dc.separate_summary(Kit(summary_model=hd.CHAT_MODEL).chat) is False


def test_probe_summary_asks_only_the_summary_model():
    fixed = [{"role": "system", "content": dc.PROBE_SYSTEM}, {"role": "user", "content": dc.PROBE_USER}]
    k = Kit(summary_model="qwen-big", timeout_sec=30.0)
    k.gw.script("chat", hd.chat_reply(EMPTY_ITEMS, model="qwen-big-real")).script("chat_stream", hd.stream_chunks(SUMMARY))
    got = dc.probe_summary(k.gw, k.chat, guard=k.latch, dialect=k.dialect)             # 每次啟動：一個小請求
    assert got["weak"] is False and got["tried"] == [] and set(got) == {"thinks", "weak", "ms", "tried"}
    assert [(m, d["body"]["model"], d["body"]["stream"]) for m, d in k.gw.calls] == [("chat", "qwen-big", False)]
    body = k.body()
    assert body["messages"] == fixed and body["response_format"]["json_schema"]["name"] == "items"
    assert body["max_tokens"] == 300 + THINK_RESERVE and k.gw.sent("chat")[0]["timeout"] == 60.0
    dc.probe_summary(k.gw, k.chat, guard=k.latch, dialect=k.dialect, full=True)        # --check：會後摘要的格式，串流
    assert [(m, d["body"]["model"]) for m, d in k.gw.calls][1:] == [("chat_stream", "qwen-big")]
    assert k.body(method="chat_stream")["messages"] == fixed
    assert k.body(method="chat_stream")["response_format"]["json_schema"]["name"] == "summary"
    with pytest.raises(TypeError):
        dc.probe_summary(k.gw, k.chat, guard=None, dialect=k.dialect)


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("kind, error", [("not_found", BadOutput), ("auth", BadOutput), ("timeout", Transient),
                                         ("server", Transient)])
def test_probe_summary_reports_its_own_failures(kind, error, full):
    """摘要的模型找不到、逾時：照實丟出來（啟動檢查印成它自己的那一行），不是悄悄算了。"""
    k = Kit(summary_model="qwen-big")
    k.gw.script("chat", hd.gw_error(kind, status=500)).script("chat_stream", hd.gw_error(kind, status=500))
    before = k.dialect.snapshot()
    with pytest.raises(error) as e:
        dc.probe_summary(k.gw, k.chat, guard=k.latch, dialect=k.dialect, full=full)
    assert str(e.value) == MESSAGES[kind] and not k.latch.tripped and clean_error(e.value)
    assert k.dialect.snapshot() == before
    assert [d["body"]["model"] for _, d in k.gw.calls] == ["qwen-big"]


@pytest.mark.parametrize("full", [False, True])
def test_probe_summary_trips_the_latch_when_claude_answers(full):
    k = Kit(summary_model="big-summary-alias")
    k.gw.script("chat", hd.chat_reply(EMPTY_ITEMS, model="claude-opus-9"))
    k.gw.script("chat_stream", hd.stream_chunks(SUMMARY, model="claude-opus-9"))
    with pytest.raises(BadOutput) as e:
        dc.probe_summary(k.gw, k.chat, guard=k.latch, dialect=k.dialect, full=full)
    assert str(e.value) == CLAUDE_REPLY and k.latch.tripped and len(k.gw.calls) == 1
