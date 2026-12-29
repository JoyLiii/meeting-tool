"""公司小程式版的伺服器（create_app(desk=...)）：頁面上的標記、畫面裡的 desk、開始會議的規則、模型不能用時的句子、
會後摘要用公司的模型、補做辨識只送回開會時的那個位址（被拒絕之後程式照常能用）、家用的入口在小程式版的電腦上不啟動。

辨識、分析、摘要都是假的（記下被怎麼呼叫，不連線）；收音是音檔（FileSet）；不開真的連接埠；設定是 helpers.desk 的假設定，
不讀、不寫任何 desk.json，也不碰認證管理員。主機名稱都是虛構的。
"""
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi.testclient import TestClient

from helpers import desk as hd
from meeting_tool import capture, dest
from meeting_tool import run_live
from meeting_tool import server as server_mod
from meeting_tool import server_config
from meeting_tool import store as st
from meeting_tool import summary as sm
from meeting_tool.capture import MeetingClock
from meeting_tool.desk import config as desk_config
from meeting_tool.desk import shared
from meeting_tool.server import (DESK_ASK_OFF, DESK_BAD_ANALYSIS, DESK_CONSENT, DESK_NO_CHAT, DESK_NO_FILES, DESK_NO_MODEL,
                                 DESK_NO_ROOM, HOME_REFUSED_DESK_PC, INDEX, RECOVER_SENDS, create_app)
from test_analysis import FakeTranslate, ScriptLLM
from test_live import FakeRecognizer, make_audio, seg_factory, write_wav
from test_recovered import make_meeting as make_recovered
from test_summary import FakeSummarizer
from test_summary import make_meeting as make_ended

PORT = 18780          # 只是數字：TestClient 不會真的綁連接埠
BASE = f"http://127.0.0.1:{PORT}"
H = hd.H
HOST = "gw.example.internal"
ORIGIN = f"https://{HOST}"
ASR = {"provider": "gateway", "host": HOST, "model": hd.STT_MODEL, "origin": ORIGIN}
CHAT = {"provider": "gateway", "host": HOST, "model": hd.CHAT_MODEL, "origin": ORIGIN}
KEY = {"configured": True, "source": "keyring", "host": HOST, "desk": True}
LOADING = "載入辨識模型中，約需 10 秒"


def gw(origin: str = ORIGIN):
    """長得像 desk.gateway 的連線（dest.of 只讀 base_url 和 origin）；不會連線。"""
    return SimpleNamespace(base_url=origin + "/v1", origin=origin)


class SendingRecognizer(FakeRecognizer):
    """會把語音送出去的假辨識（像 desk.stt.GatewayRecognizer）：記下 reset、直接呼叫各幾次。沒有 patient。"""
    provider, sends_data, clears_error, name = "gateway", True, True, hd.STT_MODEL

    def __init__(self, origin: str = ORIGIN, fail: BaseException | None = None):
        super().__init__()
        self.client, self.hotwords, self.resets, self.fail = gw(origin), None, 0, fail

    def reset(self):
        self.resets += 1

    def __call__(self, audio):
        if self.fail is not None:
            raise self.fail
        return super().__call__(audio)


class PatientRecognizer(SendingRecognizer):
    """多一個補做辨識用的 patient（慢慢等的那一種）。"""

    def __init__(self, origin: str = ORIGIN, fail: BaseException | None = None):
        super().__init__(origin, fail)
        self.patient_calls = 0

    def patient(self, audio):
        self.patient_calls += 1
        if self.fail is not None:
            raise self.fail
        return f"聲音 {len(audio) / 16000:.2f} 秒", {"avg_logprob": -0.2, "no_speech_prob": 0.01, "compression_ratio": 1.2,
                                                    "proc_ms": 1}


def sending(cls, model: str = hd.CHAT_MODEL, origin: str = ORIGIN, **kw):
    """會把資料送到公司的模型服務的假模型（真的呼叫都記在 inputs，不連線）。"""
    m = cls(**kw)
    m.name, m.provider, m.sends_data, m.client = model, "gateway", True, gw(origin)
    return m


def gw_summarizer(model: str = hd.CHAT_MODEL, **kw):
    s = sending(FakeSummarizer, model, **kw)
    s.origin = "gateway"
    return s


def desk_app(tmp_path, *, cfg=None, rec=None, cloud=None, summarizer=None, key=KEY, speed: float = 20.0):
    """小程式版的程式：每個來源都給（和 desk/app.py 一樣），收音換成音檔。回傳 (app, 辨識, 辨識的工廠被呼叫幾次)。"""
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    rec = rec if rec is not None else PatientRecognizer()
    made: list[str] = []

    def recognizer_factory(language):
        made.append(language)
        return rec
    app = create_app(PORT, hd.TOKEN, desk=cfg or hd.fake_cfg(port=PORT), recognizer_factory=recognizer_factory,
                     devices_factory=lambda sources: capture.FileSet({"sys": wav}),
                     device_probe=lambda: {"sys": "假喇叭", "mic": "假麥克風"},
                     clock_factory=lambda: MeetingClock(speed), live_kw={"segmenter_factory": seg_factory},
                     cloud_factory=cloud or no_model, summarizer_factory=summarizer or no_model,
                     key_status=lambda: dict(key), hotword_counter=lambda text: len(text.split()) * 3,
                     screen_capture=server_mod._NoCapture())
    return app, rec, made


def home_app(tmp_path, rec=None, **kw):
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    rec = rec if rec is not None else FakeRecognizer()
    return create_app(PORT, hd.TOKEN, recognizer_factory=lambda lang: rec,
                      devices_factory=lambda sources: capture.FileSet({"sys": wav}),
                      clock_factory=lambda: MeetingClock(20.0), live_kw={"segmenter_factory": seg_factory},
                      **{"cloud_factory": no_model, "summarizer_factory": no_model,
                         "key_status": lambda: {"configured": False, "source": None, "host": "api.anthropic.com"},
                         "hotword_counter": lambda text: len(text.split()) * 3, **kw}), rec


def no_model():
    raise AssertionError("這個測試不該用到分析或摘要的模型")


def client(app):
    return TestClient(app, base_url=BASE)


def snap(c):
    return c.get("/api/snapshot", headers=H).json()


def watch(app) -> list[dict]:
    """記下程式推送給面板的每一則訊息。"""
    state, msgs = app.state.app, []
    real = state.publish

    def publish(msg):
        msgs.append(msg)
        return real(msg)
    state.publish = publish
    return msgs


def said(msgs) -> list[str]:
    return [m["message"] for m in msgs if m.get("type") in ("notice", "error") and isinstance(m.get("message"), str)]


def meta_of(mid) -> dict:
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        return s.meta()
    finally:
        s.close()


def run_meeting(c, **body) -> int:
    r = c.post("/api/live/start", json={"sources": ["sys"], **body}, headers=H)
    assert r.status_code == 200, r.text
    assert hd.wait_until(lambda: snap(c)["after"] is not None, 30)
    return r.json()["meeting_id"]


def crashed(*, asr_dest=ASR, analysed: bool = False) -> int:
    """一場沒有正常結束、還有一段錄音沒辨識的即時會議。asr_dest：開會時語音送到哪裡（None 是在電腦上辨識的）。
    analysed：開會時有用公司的模型分析（補做之後會接著補分析、補翻譯）。"""
    if analysed:
        mid, s = make_recovered()
        s.set_meta("llm", hd.CHAT_MODEL)
        s.set_meta("dest", CHAT)
    else:
        mid = st.new_meeting_id()
        s = st.Store(st.meeting_db(mid))
        for k, v in (("title", "週會"), ("mode", "live"), ("llm", "none"), ("language", "zh"),
                     ("started_at", "2026-12-19T06:00:00+00:00")):
            s.set_meta(k, v)
    try:
        s.set_meta("asr", hd.STT_MODEL if asr_dest else "breeze-asr-25")
        if asr_dest is not None:
            s.set_meta("asr_dest", asr_dest)
        folder = st.meeting_db(mid).parent / "audio"
        folder.mkdir(exist_ok=True)
        write_wav(folder / "sys-0001.wav", make_audio())
        s.add_audio_chunk("sys", "audio/sys-0001.wav", 1000.0, 1030.0)
    finally:
        s.close()
    return mid


def recover_and_wait(app, c, mid):
    r = c.post("/api/recover", json={"meeting_id": mid}, headers=H)
    assert r.status_code == 200, r.text
    assert hd.wait_until(lambda: app.state.app.recovering is None, 30)


# ---- 頁面：<html> 上的標記 ----
def test_page_carries_the_desk_attributes_escaped(tmp_path):
    cfg = hd.fake_cfg(port=PORT, stt_model='whisper"<x>&', chat_model="qwen'3", summary_model="qwen-sum")
    app, _, _ = desk_app(tmp_path, cfg=cfg)
    r = client(app).get("/")
    page = INDEX.read_text(encoding="utf-8")
    attrs = (' data-desk="1" data-desk-host="gw.example.internal" data-desk-http="" '
             'data-desk-stt="whisper&quot;&lt;x&gt;&amp;" data-desk-chat="qwen&#x27;3" data-desk-sum="qwen-sum"')
    assert r.status_code == 200 and attrs in r.text
    assert r.text.replace(attrs, "", 1) == page and "data-desk" not in page        # 其他一個字都沒變，檔案本身不標
    assert r.text.index(attrs) == page.lower().index("<html") + len("<html")       # 加在 <html 後面
    assert hd.TEST_KEY not in r.text and "/v1" not in attrs
    home = client(create_app(PORT, hd.TOKEN)).get("/")
    assert home.content == INDEX.read_bytes()                                       # 家用：就是檔案本身
    for k in ("content-security-policy", "cache-control", "x-content-type-options", "referrer-policy", "content-type"):
        assert r.headers[k] == home.headers[k], k                                   # CSP、標頭和家用的一樣
    assert "permissions-policy" not in r.headers


def test_page_says_plain_http_and_no_chat(tmp_path):
    cfg = hd.fake_cfg(port=PORT, base_url="http://gw.example.internal:4000/v1", chat=None)
    app, _, _ = desk_app(tmp_path, cfg=cfg)
    text = client(app).get("/").text
    assert ' data-desk-http="1" ' in text and ' data-desk-chat="" data-desk-sum=""' in text
    assert ' data-desk-host="gw.example.internal" ' in text                         # 只有主機名稱：沒有連接埠、路徑


# ---- 畫面、金鑰狀態 ----
def test_snapshot_has_the_public_part_only_and_key_status_shape(tmp_path):
    cfg = hd.fake_cfg(port=PORT)
    app, _, _ = desk_app(tmp_path, cfg=cfg)
    with client(app) as c:
        s = snap(c)
        assert s["desk"] == cfg.public() == {"host": HOST, "plain_http": False, "stt_model": hd.STT_MODEL,
                                             "chat_model": hd.CHAT_MODEL, "summary_model": hd.CHAT_MODEL}
        assert s["key"] == KEY and c.get("/api/key", headers=H).json() == KEY
        mid = run_meeting(c)
        s = snap(c)
        assert s["meeting_id"] == mid and s["desk"] == cfg.public()
        text = json.dumps(s, ensure_ascii=False) + c.get("/api/key", headers=H).text
        assert hd.TEST_KEY not in text and "sk-" not in text and "/v1" not in text  # 沒有金鑰，也沒有完整的網址
    home, _ = home_app(tmp_path)
    with client(home) as c:
        assert "desk" not in snap(c) and "desk" not in c.get("/api/key", headers=H).json()


# ---- 開始會議 ----
def test_live_start_without_analysis_only_transcribes(tmp_path):
    app, rec, made = desk_app(tmp_path)        # cloud_factory 一被呼叫就丟錯：沒寫要不要分析就是不分析
    msgs = watch(app)
    with client(app) as c:
        mid = run_meeting(c, title="週會")
        s = snap(c)
        assert s["status"]["llm"] == "none" and s["status"]["sends_data"] is False and len(s["segments"]) == 6
        assert s["status"]["asr_dest"] == ASR and s["after"]["asr_dest"] == ASR and s["after"]["dest"] is None
        meta = meta_of(mid)
        assert meta["llm"] == "none" and json.loads(meta["asr_dest"]) == ASR and meta["asr"] == hd.STT_MODEL and "dest" not in meta
        assert made == ["zh"] and rec.resets == 1 and rec.calls == 6
        assert LOADING not in said(msgs) and not any("載入" in x for x in said(msgs))   # 辨識在遠端，沒有東西要載入
        run_meeting(c, analysis="none")
        assert made == ["zh"] and rec.resets == 2                                   # 每場開始都 reset 一次，辨識只做一份
        # 開啟已結束的會議來看：狀態列一樣帶著語音送到哪裡
        assert c.post("/api/open", json={"meeting_id": mid}, headers=H).status_code == 200
        s = snap(c)
        assert s["view"] is True and s["status"]["asr_dest"] == ASR and s["after"]["asr_dest"] == ASR


def test_home_still_says_it_is_loading_the_model_and_has_no_asr_dest(tmp_path):
    app, rec = home_app(tmp_path)
    msgs = watch(app)
    with client(app) as c:
        mid = run_meeting(c, analysis="none")
        s = snap(c)
        assert said(msgs).count(LOADING) == 1
        assert "asr_dest" not in s["status"] and "asr_dest" not in s["after"] and "asr_dest" not in meta_of(mid)
        assert c.post("/api/open", json={"meeting_id": mid}, headers=H).status_code == 200
        s = snap(c)
        assert "asr_dest" not in s["status"] and "asr_dest" not in s["after"]


def test_live_start_rules(tmp_path):
    app, rec, made = desk_app(tmp_path)
    pin = {"name": "a.md", "data": "5YWn5a65"}
    with client(app) as c:
        for body, why in [
                ({"analysis": "claude"}, DESK_BAD_ANALYSIS), ({"analysis": "Company"}, DESK_BAD_ANALYSIS),
                ({"analysis": ""}, DESK_BAD_ANALYSIS),
                ({"sources": ["room"]}, DESK_NO_ROOM), ({"sources": ["sys", "room"]}, DESK_NO_ROOM),
                ({"sources": ["room"], "room": {"stream_id": "s" * 32}}, DESK_NO_ROOM),
                ({"room": {"stream_id": "s" * 32}}, DESK_NO_ROOM),
                ({"pins": [pin]}, DESK_NO_FILES), ({"pins": [pin], "analysis": "company"}, DESK_NO_FILES),
                ({"project": {"path": str(tmp_path), "sha": "x"}}, DESK_NO_FILES),
                ({"screen_send": True}, DESK_NO_FILES), ({"screen_send": True, "analysis": "company"}, DESK_NO_FILES)]:
            r = c.post("/api/live/start", json={"sources": ["sys"], **body}, headers=H)
            assert r.status_code == 400 and r.json() == {"detail": why}, (body, r.status_code, r.text)
        assert (DESK_BAD_ANALYSIS, DESK_NO_ROOM, DESK_NO_FILES) == (
            "分析只能是 company 或 none", "小程式版只用這台電腦的麥克風和系統音訊收音", "小程式版還不能用釘選檔案和專案資料夾")
        assert c.post("/api/live/start", json={"sources": ["usb"]}, headers=H).status_code == 400   # 一般的檢查照舊
        assert c.post("/api/live/start", json={"language": "jp"}, headers=H).status_code == 400
    assert made == [] and st.list_meeting_ids() == []                               # 都還沒碰到辨識，也沒有建立會議


def test_company_analysis_needs_a_chat_model(tmp_path):
    app, rec, made = desk_app(tmp_path, cfg=hd.fake_cfg(port=PORT, chat=None))
    with client(app) as c:
        r = c.post("/api/live/start", json={"sources": ["sys"], "analysis": "company"}, headers=H)
        assert r.status_code == 400 and r.json() == {"detail": DESK_NO_CHAT}
        assert DESK_NO_CHAT == ("還沒有設定分析用的模型（只能做逐字稿）。"
                                "要設定請在會議助手的資料夾開終端機，執行 .\\desk-start.cmd --setup")
        assert DESK_NO_CHAT.endswith("要設定請" + shared.SETUP_HOW)
        assert made == [] and st.list_meeting_ids() == []
        run_meeting(c)                                                              # 只做逐字稿照常可以開
        assert snap(c)["desk"]["chat_model"] == "" and snap(c)["status"]["llm"] == "none"


def test_home_refuses_company_with_the_home_sentence(tmp_path):
    app, _ = home_app(tmp_path)
    with client(app) as c:
        r = c.post("/api/live/start", json={"sources": ["sys"], "analysis": "company"}, headers=H)
        assert r.status_code == 400 and r.json() == {"detail": "分析只能是 claude 或 none"}
        r = c.post("/api/ask", json={"text": "這段在說什麼？"}, headers=H)
        assert r.status_code == 409 and r.json() == {"detail": "會議進行中、分析選 Claude 時才能提問"}
    assert st.list_meeting_ids() == []


def test_live_with_company_analysis_records_where_it_went(tmp_path):
    llm, tr = sending(ScriptLLM), sending(FakeTranslate)
    app, rec, _ = desk_app(tmp_path, cloud=lambda: (llm, tr))
    with client(app) as c:
        r = c.post("/api/ask", json={"text": "這段在說什麼？"}, headers=H)         # 還沒開會
        assert r.status_code == 409 and r.json() == {"detail": DESK_ASK_OFF}
        assert DESK_ASK_OFF == "會議進行中、分析選「公司的模型」時才能提問"
        mid = run_meeting(c, analysis="company")
        s, meta = snap(c), meta_of(mid)
        assert meta["llm"] == hd.CHAT_MODEL and json.loads(meta["dest"]) == CHAT and json.loads(meta["asr_dest"]) == ASR
        assert s["status"]["llm"] == hd.CHAT_MODEL and s["status"]["dest"] == CHAT and s["status"]["asr_dest"] == ASR
        assert s["after"]["dest"] == CHAT and s["after"]["asr_dest"] == ASR and llm.inputs
        r = c.post("/api/ask", json={"text": "這段在說什麼？"}, headers=H)         # 會議結束了
        assert r.status_code == 409 and r.json() == {"detail": DESK_ASK_OFF}


@pytest.mark.parametrize("exc, text", [
    (RuntimeError("金鑰不見了"), "無法使用公司的模型：金鑰不見了"),
    (shared.DeskRefused(shared.CLAUDE_REPLY), "無法使用公司的模型：" + shared.CLAUDE_REPLY),
    (hd.gw_error("auth"), "無法使用公司的模型：" + shared.MESSAGES["auth"])])
def test_cloud_factory_failure_refuses_the_meeting(tmp_path, exc, text):
    """分析的模型拿不到（或已經發現它其實是 Claude）：開會前就講清楚，不默默改成不分析，也不留下空的會議。"""
    def cloud():
        raise exc
    app, rec, made = desk_app(tmp_path, cloud=cloud)
    with client(app) as c:
        r = c.post("/api/live/start", json={"sources": ["sys"], "analysis": "company"}, headers=H)
        assert r.status_code == 400 and r.json() == {"detail": text}
        assert "Claude：" not in text.replace(shared.CLAUDE_REPLY, "") and "DeskRefused" not in text
        assert st.list_meeting_ids() == [] and made == [] and snap(c)["meeting_id"] is None
        run_meeting(c)                                                              # 只做逐字稿照常可以開
    assert DESK_NO_MODEL == "無法使用公司的模型：{e}"


def test_home_cloud_failure_keeps_the_home_sentence(tmp_path):
    def cloud():
        raise RuntimeError("沒有金鑰")
    app, _ = home_app(tmp_path, cloud_factory=cloud)
    with client(app) as c:
        r = c.post("/api/live/start", json={"sources": ["sys"], "analysis": "claude"}, headers=H)
        assert r.status_code == 400 and r.json() == {"detail": "無法使用 Claude：沒有金鑰"}


# ---- 會後摘要 ----
def ended(lines=None) -> int:
    mid = make_ended(llm=hd.CHAT_MODEL) if lines is None else make_ended(lines, llm=hd.CHAT_MODEL)
    s = st.Store(st.meeting_db(mid))
    try:
        s.set_meta("dest", CHAT)
        s.set_meta("asr_dest", ASR)
    finally:
        s.close()
    return mid


def seen(est):
    return {k: est[k] for k in ("content_hash", "host", "model")}


def test_summary_uses_the_desk_model_host_and_consent(tmp_path):
    summ = gw_summarizer("qwen-sum")
    cfg = hd.fake_cfg(port=PORT, summary_model="qwen-sum")
    app, _, _ = desk_app(tmp_path, cfg=cfg, summarizer=lambda: summ)
    mid = ended()
    with client(app) as c:
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        assert est["model"] == "qwen-sum" and est["host"] == HOST and est["reason"] == "" and est["key"] == KEY
        assert est["needs_consent"] is True                                         # 不是 Anthropic：每次都要勾
        r = c.post(f"/api/meetings/{mid}/summary", json=seen(est), headers=H)
        assert r.status_code == 400 and r.json() == {"detail": DESK_CONSENT} and summ.inputs == []
        assert DESK_CONSENT == "請先勾選同意，再送出逐字稿"
        r = c.post(f"/api/meetings/{mid}/summary", json={**seen(est), "consent": True, "model": sm.SUMMARY_MODEL}, headers=H)
        assert r.status_code == 409 and summ.inputs == []                           # 看過的是別的模型
        r = c.post(f"/api/meetings/{mid}/summary", json={**seen(est), "consent": True}, headers=H)
        assert r.status_code == 202, r.text
        assert hd.wait_until(lambda: app.state.app.summary_job is None)
        assert len(summ.inputs) == 1 and summ.inputs[0]["model"] == "qwen-sum" and summ.inputs[0]["effort"] == "none"
        s = st.Store(st.meeting_db(mid), readonly=True)
        try:
            start = [a for a in s.actions() if a["kind"] == "summary_start"][0]["payload"]
            assert (start["host"], start["model"], start["effort"], start["consent"]) == (HOST, "qwen-sum", "none", True)
            assert len(s.summaries()) == 1
        finally:
            s.close()
        with closing(sqlite3.connect(st.meeting_db(mid))) as con:
            assert con.execute("SELECT model, origin, status FROM summary_calls").fetchall() == [("qwen-sum", "gateway", "ok")]
        assert c.post("/api/open", json={"meeting_id": mid}, headers=H).status_code == 200
        s = snap(c)
        assert s["summary"]["data"]["decisions"] and s["after"]["dest"] == CHAT and s["status"]["asr_dest"] == ASR


def test_summary_limit_is_the_desk_models(tmp_path):
    cfg = hd.fake_cfg(port=PORT, context_tokens=24_000)
    limit = cfg.summary_input_limit
    app, _, _ = desk_app(tmp_path, cfg=cfg, summarizer=lambda: gw_summarizer())
    mid = ended([("sys", f"第 {i} 句：" + "這一段在討論示範系統下一版要做的功能和時程。" * 12) for i in range(80)])
    with client(app) as c:
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        assert limit < est["estimate"]["tokens_in"] < sm.MAX_INPUT_TOKENS            # 家用的上限還沒到，小程式版的到了
        assert est["reason"] == f"逐字稿太長（估計超過 {limit:,} tokens），這個版本沒辦法一次整理"
        r = c.post(f"/api/meetings/{mid}/summary", json={**seen(est), "consent": True}, headers=H)
        assert r.status_code == 400 and r.json() == {"detail": est["reason"]}
    home, _ = home_app(tmp_path, summarizer_factory=lambda: FakeSummarizer())
    with client(home) as c:                                                          # 同一場在家用：模型、上限都是家用的
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        assert est["model"] == sm.SUMMARY_MODEL and "太長" not in est["reason"]


def test_summary_without_a_chat_model_says_so(tmp_path):
    """沒有設定分析用的模型：原因寫的是「還沒有設定」，不是「逐字稿太長（超過 0 tokens）」；摘要的來源也不會被呼叫。"""
    app, _, _ = desk_app(tmp_path, cfg=hd.fake_cfg(port=PORT, chat=None))      # summarizer_factory 一被呼叫就丟錯
    mid = ended()
    with client(app) as c:
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        assert est["reason"] == DESK_NO_CHAT and "太長" not in est["reason"]
        r = c.post(f"/api/meetings/{mid}/summary", json={**seen(est), "consent": True}, headers=H)
        assert r.status_code == 400 and r.json() == {"detail": DESK_NO_CHAT}
        assert c.post("/api/open", json={"meeting_id": mid}, headers=H).status_code == 200
        assert snap(c)["after"]["reason"] == ""                                      # 會後列本身沒有擋：按下去才說明


@pytest.mark.parametrize("exc, text", [
    (RuntimeError("金鑰不見了"), "無法使用公司的模型：金鑰不見了"),
    (shared.DeskRefused(shared.CLAUDE_REPLY), "無法使用公司的模型：" + shared.CLAUDE_REPLY)])
def test_summarizer_factory_failure_refuses_the_summary(tmp_path, exc, text):
    def summarizer():
        raise exc
    app, _, _ = desk_app(tmp_path, summarizer=summarizer)
    mid = ended()
    with client(app) as c:
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        r = c.post(f"/api/meetings/{mid}/summary", json={**seen(est), "consent": True}, headers=H)
        assert r.status_code == 400 and r.json() == {"detail": text}
        assert app.state.app.summary_job is None
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        assert [a for a in s.actions() if a["kind"] == "summary_start"] == []       # 什麼都沒送、沒記
    finally:
        s.close()


@pytest.mark.parametrize("exc, text", [(hd.gw_error("auth"), "error: " + shared.MESSAGES["auth"]),
                                       (RuntimeError("x"), "error: RuntimeError: x")])
def test_summary_worker_error_reads_as_a_sentence(tmp_path, monkeypatch, exc, text):
    """摘要的工作自己出錯（例如存檔失敗）：本身是完整句子的錯誤照原樣，其他照舊加上類別名稱。"""
    def boom(*a, **kw):
        raise exc
    monkeypatch.setattr(sm, "run_summary", boom)
    app, _, _ = desk_app(tmp_path, summarizer=lambda: gw_summarizer())
    msgs = watch(app)
    mid = ended()
    with client(app) as c:
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        assert c.post(f"/api/meetings/{mid}/summary", json={**seen(est), "consent": True}, headers=H).status_code == 202
        assert hd.wait_until(lambda: app.state.app.summary_job is None)
    failed = [m["job"] for m in msgs if m.get("type") == "summary_job" and m["job"] and m["job"]["state"] == "failed"]
    assert [j["message"] for j in failed] == [text]


# ---- 補做辨識：只送回開會時的那個位址 ----
@pytest.mark.parametrize("was, sentence", [
    ({**ASR, "host": "other.example.internal", "origin": "https://other.example.internal"},
     f"這場開會時語音送到 https://other.example.internal，現在會送到 {ORIGIN}；沒有把錄音送過去"),
    ({**ASR, "origin": f"https://{HOST}:8443"},                                    # 同一個主機名稱、另一個連接埠
     f"這場開會時語音送到 https://{HOST}:8443，現在會送到 {ORIGIN}；沒有把錄音送過去"),
    ({**ASR, "origin": f"http://{HOST}"},                                          # https 換成 http
     f"這場開會時語音送到 http://{HOST}，現在會送到 {ORIGIN}；沒有把錄音送過去"),
    (None, f"這場開會時語音沒有送出去（在電腦上辨識），現在會送到 {ORIGIN}；沒有把錄音送過去")])
def test_recover_refused_for_another_destination_leaves_the_program_usable(tmp_path, was, sentence):
    mid = crashed(asr_dest=was)
    app, rec, made = desk_app(tmp_path)
    state, msgs = app.state.app, watch(app)
    with client(app) as c:
        before = c.get("/api/unfinished", headers=H).json()
        assert [u["id"] for u in before] == [mid] and before[0]["todo_chunks"] == 1
        for _ in range(2):                                                          # 再按一次：同一句，不是「已經在補做另一場」
            r = c.post("/api/recover", json={"meeting_id": mid}, headers=H)
            assert r.status_code == 409 and r.json() == {"detail": sentence}, r.text
            assert state.recovering is None and state.starting is False
            assert c.get("/api/unfinished", headers=H).json() == before             # 還在清單上
        assert rec.calls == 0 and rec.patient_calls == 0 and rec.hotwords is None   # 錄音沒有送出去
        assert not any("重新辨識" in x or "補做" in x for x in said(msgs))          # 也沒有說要送
        with closing(sqlite3.connect(st.meeting_db(mid))) as con:
            assert con.execute("SELECT transcribed FROM audio_chunks").fetchall() == [(0,)]
            assert con.execute("SELECT COUNT(*) FROM segments").fetchone() == (0,)
        assert "ended_at" not in meta_of(mid)
        new = run_meeting(c)                                                        # 之後照常可以開會
        assert new != mid and len(snap(c)["segments"]) == 6
        assert [u["id"] for u in c.get("/api/unfinished", headers=H).json()] == [mid]


def test_recover_goes_through_patient_and_says_where_first(tmp_path):
    mid = crashed()
    app, rec, made = desk_app(tmp_path)
    msgs = watch(app)
    with client(app) as c:
        recover_and_wait(app, c, mid)
        texts = said(msgs)
        assert texts[0] == RECOVER_SENDS.format(mid=mid, host=HOST) == f"補做第 {mid} 場：錄音會送到公司的模型服務（{HOST}）重新辨識"
        assert rec.patient_calls == 6 and rec.calls == 0                            # 只走慢慢等的那一種
        assert rec.resets == 1 and made == ["zh"] and rec.hotwords is None
        assert texts[-1].startswith(f"第 {mid} 場補做完成：新增 6 句") and LOADING not in texts
        assert not any("花費" in x or "$" in x for x in texts)
        assert c.get("/api/unfinished", headers=H).json() == []
        meta = meta_of(mid)
        assert meta["ended_by"] == "recover" and json.loads(meta["asr_dest"]) == ASR
        run_meeting(c)
        assert rec.resets == 2 and rec.calls == 6 and rec.patient_calls == 6        # 開會用平常的那一種


class BindingRecognizer(PatientRecognizer):
    """多一個 desk.stt.GatewayRecognizer 的 bind_meeting：記下每次被叫到時拿到什麼。"""

    def __init__(self):
        super().__init__()
        self.bound: list = []

    def bind_meeting(self, store, publish=None, status=None, *, recovering=False):
        self.bound.append({"hotwords": self.hotwords, "meta": store.meta().get("hotwords"), "publish": callable(publish),
                           "status": status is not None, "recovering": recovering, "patient_calls": self.patient_calls})
        store.set_meta("hotwords_sent", "part" if recovering else "1")


def test_recover_lets_the_remote_recognizer_record_whether_terms_go_out(tmp_path):
    """補做辨識也會把那一場的專有名詞跟著錄音送出去：開始送之前，讓辨識器照實記進那一場（recovering=True）。"""
    mid = crashed()
    s = st.Store(st.meeting_db(mid))
    try:
        s.set_meta("hotwords", "SampleApp 範例平台")
        s.set_meta("hotwords_sent", "0")
    finally:
        s.close()
    rec = BindingRecognizer()
    app, _, _ = desk_app(tmp_path, rec=rec)
    with client(app) as c:
        recover_and_wait(app, c, mid)
        assert rec.bound == [{"hotwords": "SampleApp 範例平台", "meta": "SampleApp 範例平台", "publish": True, "status": False,
                              "recovering": True, "patient_calls": 0}]          # 在送出第一句之前、帶著那一場的詞
        assert rec.patient_calls == 6 and rec.hotwords is None
        assert meta_of(mid)["hotwords_sent"] == "part"
        run_meeting(c, terms=["SampleApp"])                                         # 開會：build_live 那邊的接縫
        assert [(b["recovering"], b["status"], b["hotwords"]) for b in rec.bound[1:]] == [(False, True, "SampleApp")]


def test_recover_without_patient_calls_the_recognizer_directly(tmp_path):
    mid = crashed()
    rec = SendingRecognizer()
    app, _, _ = desk_app(tmp_path, rec=rec)
    msgs = watch(app)
    with client(app) as c:
        recover_and_wait(app, c, mid)
        assert rec.calls == 6 and rec.resets == 1
        assert said(msgs)[0] == RECOVER_SENDS.format(mid=mid, host=HOST)


def test_home_recover_is_local_and_says_nothing_about_sending(tmp_path):
    mid = crashed(asr_dest=None)
    app, rec = home_app(tmp_path)
    msgs = watch(app)
    with client(app) as c:
        recover_and_wait(app, c, mid)
        texts = said(msgs)
        assert rec.calls == 6 and texts[0] == LOADING
        assert not any("送到" in x or "公司的模型服務" in x for x in texts)
        assert texts[-1].startswith(f"第 {mid} 場補做完成：新增 6 句")


@pytest.mark.parametrize("exc, text", [(hd.gw_error("auth"), "補做辨識失敗：" + shared.MESSAGES["auth"]),
                                       (RuntimeError("x"), "補做辨識失敗：RuntimeError: x")])
def test_recover_failure_reads_as_a_sentence(tmp_path, exc, text):
    mid = crashed()
    app, rec, _ = desk_app(tmp_path, rec=PatientRecognizer(fail=exc))
    msgs = watch(app)
    with client(app) as c:
        recover_and_wait(app, c, mid)
        errors = [m["message"] for m in msgs if m.get("type") == "error"]
        assert errors == [text] and "GatewayError" not in text
        assert app.state.app.recovering is None
        assert [u["id"] for u in c.get("/api/unfinished", headers=H).json()] == [mid]   # 沒補成：還在清單上，可以再按


def test_recover_then_analysis_notice_has_no_cost(tmp_path):
    mid = crashed(analysed=True)
    llm, tr = sending(ScriptLLM), sending(FakeTranslate)
    app, rec, _ = desk_app(tmp_path, cloud=lambda: (llm, tr))
    msgs = watch(app)
    with client(app) as c:
        recover_and_wait(app, c, mid)
    texts = said(msgs)
    assert llm.inputs and tr.inputs
    assert "。補分析 " in texts[-1] and "新增" in texts[-1] and "補翻譯" in texts[-1], texts
    assert not any("花費" in x or "$" in x or "Claude" in x or "Anthropic" in x for x in texts), texts
    assert any(f"（逐字稿送到 {HOST}）" in x for x in texts)


@pytest.mark.parametrize("exc, tail", [
    (shared.DeskRefused(shared.CLAUDE_REPLY), "沒有補分析：" + shared.CLAUDE_REPLY),
    (hd.gw_error("network"), "沒有補分析：" + shared.MESSAGES["network"]),
    (RuntimeError("x"), "沒有補分析：RuntimeError: x")])
def test_recover_then_refused_analysis_reads_as_a_sentence(tmp_path, exc, tail):
    mid = crashed(analysed=True)

    def cloud():
        raise exc
    app, rec, _ = desk_app(tmp_path, cloud=cloud)
    msgs = watch(app)
    with client(app) as c:
        recover_and_wait(app, c, mid)
    texts = said(msgs)
    assert texts[-1] == f"第 {mid} 場補做完成：新增 6 句，已有的 0 句略過。{tail}", texts
    assert "DeskRefused" not in texts[-1] and "GatewayError" not in texts[-1]
    assert rec.patient_calls == 6                                                   # 逐字稿已經補好，只是沒分析


# ---- 家用的入口在設定成小程式版的電腦上不啟動 ----
def refused_lines(folder) -> str:
    return "".join(line.format(DEFAULT_DIR=folder) + "\n" for line in HOME_REFUSED_DESK_PC)


def no_start(monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("不該走到這裡：家用版在小程式版的電腦上不啟動")
    for name in ("create_app", "bind_port", "main_company"):
        monkeypatch.setattr(server_mod, name, boom)
    for name in ("run", "Config", "Server"):
        monkeypatch.setattr(uvicorn, name, boom)
    for name in ("build_live", "DeviceSet", "FileSet", "Recognizer"):
        monkeypatch.setattr(run_live, name, boom)


@pytest.fixture(params=["folder", "odd-name", "env"])
def desk_marker(request, tmp_path, monkeypatch):
    """這台電腦「設定成小程式版」的三種樣子：預設資料夾裡有 desk.json、檔名打錯的、環境變數。都在暫存資料夾裡。"""
    folder = Path(desk_config.DEFAULT_DIR)
    assert tmp_path in folder.parents and not folder.exists()                       # conftest 已經把它指到暫存資料夾
    if request.param == "env":
        monkeypatch.setenv(desk_config.ENV, str(tmp_path / "not-there" / "desk.json"))
    else:
        folder.mkdir(parents=True)
        (folder / ("desk.json" if request.param == "folder" else "Desk (1).JSON.txt")).write_text("{}", encoding="utf-8")
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    yield folder
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before                     # 只看，沒有建立或改動任何東西


@pytest.mark.parametrize("argv", [[], ["--port", "18790"], ["--data", "somewhere"], ["--remote"]])
def test_server_main_refuses_on_a_desk_pc(desk_marker, monkeypatch, capsys, argv):
    import os
    no_start(monkeypatch)
    data_before = os.environ.get("MEETING_TOOL_DATA")
    with pytest.raises(SystemExit) as e:
        server_mod.main(argv)
    out, err = capsys.readouterr()
    assert e.value.code == 78 == server_config.EXIT_CONFIG
    assert out == "" and err == refused_lines(desk_marker)
    assert os.environ.get("MEETING_TOOL_DATA") == data_before
    assert err.splitlines()[0] == ("無法啟動：這台電腦設定成「公司小程式版」，不能用家用的方式啟動（家用版會連到 Claude）。"
                                   "請改用資料夾裡的 desk-start.cmd（按兩下就啟動）")
    assert err.splitlines()[1] == (f"如果這台其實是家裡的電腦：把資料夾 {desk_marker} 改名或移走"
                                   "（或清掉環境變數 MEETING_TOOL_DESK），就會恢復原狀。")


@pytest.mark.parametrize("argv", [["--device"], ["--wav", "x.wav"], ["--recover", "1"], ["--recover", "1", "--analysis", "claude"]])
def test_run_live_refuses_on_a_desk_pc(desk_marker, monkeypatch, capsys, argv):
    no_start(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["run_live", *argv])
    with pytest.raises(SystemExit) as e:
        run_live.main()
    out, err = capsys.readouterr()
    assert e.value.code == 78 and out == "" and err == refused_lines(desk_marker)


def test_home_entries_get_past_the_check_without_a_marker(monkeypatch, capsys, tmp_path):
    """沒有小程式版的設定：家用的入口照常往下走（這裡在下一步就停下來），問過也沒有建立那個資料夾。"""
    assert desk_config.present() is False
    monkeypatch.setattr(sys, "argv", ["run_live"])
    with pytest.raises(SystemExit) as e:
        run_live.main()                                                             # 少了必要的參數：argparse 的 2，不是 78
    assert e.value.code == 2
    assert "公司小程式版" not in capsys.readouterr().err

    class Reached(Exception):
        pass

    def stop(port):
        raise Reached(port)
    monkeypatch.setattr(server_mod, "bind_port", stop)
    with pytest.raises(Reached) as r:
        server_mod.main([])
    assert r.value.args == (8765,)                                                  # 家用照舊要 8765（這裡沒有真的去綁）
    assert not Path(desk_config.DEFAULT_DIR).exists()
