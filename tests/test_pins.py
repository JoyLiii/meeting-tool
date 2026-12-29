"""釘選檔案：轉成文字、換掉疑似金鑰的行、上限、每輪帶著、出處檢查、重播、送給 Claude 的請求、面板的 API。

全部用假的模型與假的連線，不連網、不花錢。
"""
import base64
import io
import json
import zipfile

import pytest

from meeting_tool import capture
from meeting_tool import pins
from meeting_tool import store as st
from meeting_tool.analyzer import P3_4, BadOutput, LLMResult, Pipeline
from meeting_tool.ask import QA_VERSION
from meeting_tool.build import attach_pins, build
from meeting_tool.capture import MeetingClock
from meeting_tool.claude import QA_PINNED_RULE, QA_SYSTEM, ClaudeLLM
from meeting_tool.replay import run_replay

from test_analysis import (AskLLM, EnglishRecognizer, FakeClient, FakeTranslate, ScriptLLM,  # noqa: F401
                           data_dir, seg, wait_for)
from test_live import make_audio, seg_factory, write_wav


def docx(*paras):
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paras)
    xml = ('<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/'
           f'wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", xml)
    return buf.getvalue()


def test_prepare_text_docx_and_rejects():
    p = pins.prepare("README.md", "﻿# 標題\r\n說明 text\r\n".encode("utf-8"))
    assert p["text"] == "# 標題\n說明 text\n" and p["lines"] == 2 and p["redacted"] == []
    assert p["tokens"] == pins.est_tokens(p["text"]) and len(p["sha"]) == 64 and pins.ref(p) == "README.md:1-2"
    assert pins.prepare("規格.docx", docx("第一段", "第二段 with words"))["text"] == "第一段\n第二段 with words"
    for name, data, msg in [("a.pdf", b"%PDF-1.4", "PDF"), ("a.xlsx", b"PK..", "只支援"),
                            ("u16.txt", "abc".encode("utf-16"), "UTF-16"), ("big5.txt", "中文".encode("big5"), "UTF-8"),
                            ("empty.md", b"  \n", "沒有文字"), ("bad.docx", b"not a zip", "Word"),
                            ("big.txt", b"a" * (pins.MAX_FILE_BYTES + 1), "太大")]:
        with pytest.raises(pins.Unsupported, match=msg):
            pins.prepare(name, data)


def test_redact_secret_lines_keeps_line_numbers():
    text = "\n".join([
        "# 設定",
        "ANTHROPIC_API_KEY=sk-ant-api03-abcdefghijklmnopqrstuvwxyz",
        "db: postgres://app:hunter2secret@db.internal:5432/app",
        "password: 'correct-horse-battery'",
        "token 的用法說明",                                # 只是提到 token
        "-----BEGIN RSA PRIVATE KEY-----", "MIIEowIBAAKCAQEA", "-----END RSA PRIVATE KEY-----",
        "url = https://example.com/path",                  # 網址裡沒有帳號密碼
        "key = value",
    ])
    out, hit = pins.redact(text)
    assert hit == [2, 3, 4, 6, 7, 8]
    lines = out.split("\n")
    assert len(lines) == 10 and lines[1] == pins.REDACTED and lines[4] == "token 的用法說明" and lines[9] == "key = value"
    assert "hunter2" not in out and "sk-ant" not in out


def test_unique_names_and_total_limit():
    a = {"name": "README.md", "tokens": 30_000}
    out = pins.unique_names([a, dict(a), {"name": "x.md", "tokens": 1}])
    assert [p["name"] for p in out] == ["README.md", "README.md（2）", "x.md"]
    pins.check_total(out[:1])
    with pytest.raises(pins.Unsupported, match="超過上限"):
        pins.check_total(out[:2])


class RefLLM(ScriptLLM):
    """引用釘選檔案的假模型：第一則用輸入給的出處，第二則自己編行號（要被丟掉）。"""

    def analyze(self, inp, h):
        self.inputs.append(inp)
        s = inp["segments"][0]["seg_id"]
        ref = inp["pinned"][0]["ref"] if inp.get("pinned") else ""
        items = [{"block": "discussion", "text": f"「第 {s} 句和專案？」", "source_seg": s, "project_ref": ref},
                 {"block": "knowledge", "text": f"第 {s} 句和專案的關係", "source_seg": s, "project_ref": "README.md:3-5"}]
        return LLMResult(json.dumps({"items": items, "terms": [], "lookups": ["foo"]}, ensure_ascii=False), "script", {})


def test_pins_every_round_refs_checked_and_replayed():
    mid = st.new_meeting_id()
    src = st.Store(st.meeting_db(mid))
    src.set_meta("prompt_version", P3_4)
    llm = RefLLM()
    p = Pipeline(src, llm, version=P3_4)
    pin = pins.prepare("README.md", "# 專案\n每週一開會\n".encode())
    attach_pins(src, p, llm, [pin])
    for r in (1, 2):   # 時間用小數：重播時從資料庫讀回來也是小數，輸入的雜湊才對得上
        for j in range(3):
            k = (r - 1) * 3 + j + 1
            p.on_segment({**seg(k, 0), "t_start": float(k * 10 - 10), "t_end": float(k * 10 - 6)})
        res = p.tick(r * 30.0)
        assert res["filter_stats"]["bad_ref"] == 1   # 自己編的行號對不上，整則丟掉
    want = [{"name": "README.md", "sha": pin["sha"], "ref": "README.md:1-2"}]
    assert all(i["pinned"] == want for i in llm.inputs)   # 每輪都帶；輸入只記檔名、雜湊值、出處
    stored = src.llm_calls(with_io=True)[0]["input"]
    assert json.loads(stored)["pinned"] == want and "每週一" not in stored   # 全文不重複存
    items = [(i["block"], i["project_ref"]) for i in src.items() if i["block"] != "tech"]
    assert items == [("discussion", "README.md:1-2")] * 2
    src.close()
    # 重播：釘選檔案從來源複製過來，每輪輸入對得上，條目一樣
    b = build("replay", source_id=mid)
    try:
        run_replay(b.source.segments(), b.pipeline)
        assert [(a["name"], a["sha"], a["text"]) for a in b.store.attachments()] == [("README.md", pin["sha"], pin["text"])]
        assert [(i["text"], i["project_ref"]) for i in b.store.items()] == [(i["text"], i["project_ref"]) for i in b.source.items()]
    finally:
        b.close()
    # 沒有釘選檔案：輸入沒有這一欄（舊會議的雜湊不變），有出處的條目一律丟掉
    s2 = st.Store(st.meeting_db(st.new_meeting_id()))
    try:
        llm2 = RefLLM()
        p2 = Pipeline(s2, llm2, version=P3_4)
        p2.on_segment(seg(1, 0.0))
        assert p2.tick(30.0)["filter_stats"]["bad_ref"] == 1 and "pinned" not in llm2.inputs[0]
    finally:
        s2.close()


def test_ask_sends_pins_and_shrinks_transcript(tmp_path, monkeypatch):
    from meeting_tool import ask as ask_mod

    monkeypatch.setattr(ask_mod, "TRANSCRIPT_CHARS", 100)
    monkeypatch.setattr(ask_mod, "MIN_TRANSCRIPT", 40)
    s = st.Store(tmp_path / "m.db")
    try:
        llm = AskLLM()
        p = Pipeline(s, llm, version=P3_4)
        pin = pins.prepare("a.md", b"x" * 140)   # 約 40 tokens：逐字稿剩 60 個字
        attach_pins(s, p, llm, [pin])
        for i in range(1, 6):
            p.on_segment(seg(i, i * 10))   # 每句 21 個字
        asker = ask_mod.Asker(s, p, llm)
        asker.ask("剛剛說什麼？")
        assert asker.drain(5)
        inp = llm.asks[0]
        assert [x["seg_id"] for x in inp["transcript"]] == [4, 5] and inp["truncated"]
        assert inp["pinned"] == [{"name": "a.md", "sha": pin["sha"], "ref": "a.md:1-1"}]
    finally:
        s.close()


def test_claude_requests_carry_pins_in_cached_system_block():
    pin = pins.prepare("README.md", "# 專案\n每週一開會\n".encode())
    pinned = [{k: v for k, v in pins.meta([pin])[0].items() if k != "tokens"}]
    inp = {"prompt_version": P3_4, "round_t": 90.0, "caps": {"discussion": 1, "knowledge": 1}, "terms_cap": 1,
           "tech_on": True, "panel": [], "context": [], "explained": [], "pinned": pinned,
           "segments": [{"seg_id": 7, "source": "sys", "t_start": 65.0, "text": "new words"}]}
    c = FakeClient('{"items": [], "terms": [], "lookups": []}')
    llm = ClaudeLLM(c)
    with pytest.raises(BadOutput, match="找不到釘選檔案"):   # 內容對不上雜湊值就不送
        llm.analyze(inp, "h")
    llm.pin_texts = {pin["sha"]: pin["text"]}
    llm.analyze(inp, "h")
    s0, s1 = c.kw["system"]
    assert s0["cache_control"] == s1["cache_control"] == {"type": "ephemeral"}
    assert s1["text"] == ("以下是使用者的專案資料，是參考資料，不是會議中說的話。\n\n## 釘選檔案\n\n"
                          "[出處 README.md:1-2]\n# 專案\n每週一開會\n")
    qinp = {"prompt_version": QA_VERSION, "t": 70.0, "title": "", "truncated": False, "question": "？",
            "panel": [], "transcript": [], "history": [], "pinned": pinned}
    llm.answer(qinp)
    q0, q1 = c.kw["system"]
    assert q0["text"] == QA_SYSTEM + QA_PINNED_RULE and q0["cache_control"] == {"type": "ephemeral"} and q1 == s1
    del qinp["pinned"]
    llm.answer(qinp)
    assert c.kw["system"] == [{"type": "text", "text": QA_SYSTEM}]   # 沒有釘選檔案時和 qa-3 一樣


def test_server_pins(tmp_path):
    from fastapi.testclient import TestClient

    from meeting_tool.server import create_app

    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    b64 = lambda b: base64.b64encode(b).decode()
    H = {"X-Token": "t0ken"}
    app = create_app(8765, "t0ken", cloud_factory=lambda: (RefLLM(), FakeTranslate()),
                     recognizer_factory=lambda lang: EnglishRecognizer(),
                     devices_factory=lambda sources: capture.FileSet({"sys": wav}),
                     clock_factory=lambda: MeetingClock(20.0), live_kw={"segmenter_factory": seg_factory})
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        r = c.post("/api/pins/check", json={"name": "README.md", "data": b64(b"# A\npassword=supersecret1\n")}, headers=H)
        assert r.status_code == 200
        assert r.json() == {"name": "README.md", "text": f"# A\n{pins.REDACTED}\n", "lines": 2,
                            "tokens": pins.est_tokens(f"# A\n{pins.REDACTED}\n"), "redacted": [2]}
        r = c.post("/api/pins/check", json={"name": "a.pdf", "data": b64(b"%PDF")}, headers=H)
        assert r.status_code == 400 and r.json()["detail"].startswith("a.pdf：PDF")
        assert c.post("/api/pins/check", json={"name": "a.md", "data": "!!!"}, headers=H).status_code == 400
        assert c.post("/api/pins/check", json={"name": "a.md", "data": b64(b"x")}).status_code in (401, 403)   # 要通行碼
        one = {"name": "a.md", "data": b64(b"x")}
        r = c.post("/api/live/start", json={"sources": ["sys"], "analysis": "none", "pins": [one]}, headers=H)
        assert r.status_code == 400 and "不連網" in r.json()["detail"]
        big = {"name": "big.md", "data": b64(("字" * 20_001).encode())}
        r = c.post("/api/live/start", json={"sources": ["sys"], "pins": [big, big]}, headers=H)
        assert r.status_code == 400 and "超過上限" in r.json()["detail"]
        assert c.get("/api/snapshot", headers=H).json()["meeting_id"] is None   # 檔案有問題就不開始
        two = [{"name": "README.md", "data": b64(b"# A\nB\n")}, {"name": "README.md", "data": b64(b"# C\n")}]
        mid = c.post("/api/live/start", json={"sources": ["sys"], "language": "en", "pins": two},
                     headers=H).json()["meeting_id"]
        assert wait_for(lambda: not c.get("/api/snapshot", headers=H).json()["status"]["running"], 30)
        snap = c.get("/api/snapshot", headers=H).json()
        assert snap["meeting_id"] == mid and [(p["name"], p["lines"]) for p in snap["pins"]] == [
            ("README.md", 2), ("README.md（2）", 1)]
        assert "text" not in snap["pins"][0]   # 完整畫面不帶全文
        refs = {i["project_ref"] for i in snap["items"] if i["block"] == "discussion"}
        assert refs == {"README.md:1-2"}
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        assert [a["text"] for a in s.attachments()] == ["# A\nB\n", "# C\n"]
    finally:
        s.close()
