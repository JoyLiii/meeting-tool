"""會後功能的伺服器與會前設定：開啟已結束的會議（唯讀）、★ 標記、專有名詞（hotwords）、Claude 金鑰狀態、
會後摘要的背景工作（同意、內容雜湊、各種不能產生的情況）、匯出的路由、匯入只有逐字稿的會議。

不載入真的辨識模型、不開收音裝置、不連網。
"""
import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from meeting_tool import capture
from meeting_tool import store as st
from meeting_tool import summary as sm
from meeting_tool.capture import MeetingClock
from meeting_tool.server import create_app

from test_live import FakeRecognizer, data_dir, make_audio, no_cloud, seg_factory, write_wav  # noqa: F401
from test_summary import FakeSummarizer, good_output, make_meeting

H = {"X-Token": "t0ken"}
KEY = {"configured": True, "source": "keyring", "host": "api.anthropic.com"}


def wait_until(cond, sec=20):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


class HotRecognizer(FakeRecognizer):
    """記下每次辨識時用的專有名詞。"""

    def __init__(self):
        super().__init__()
        self.hotwords = None
        self.seen = []

    def __call__(self, audio):
        self.seen.append(self.hotwords)
        return super().__call__(audio)


def app_for(tmp_path, *, summarizer=None, key=KEY, counter=None, rec=None, speed=20.0):
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    rec = rec or HotRecognizer()
    summ = summarizer or FakeSummarizer()
    app = create_app(8765, "t0ken", recognizer_factory=lambda lang: rec,
                     devices_factory=lambda sources: capture.FileSet({"sys": wav}),
                     clock_factory=lambda: MeetingClock(speed), live_kw={"segmenter_factory": seg_factory},
                     cloud_factory=no_cloud, summarizer_factory=lambda: summ,
                     key_status=lambda: dict(key), hotword_counter=counter or (lambda text: len(text.split()) * 3))
    return app, summ, rec


def seen(est):
    """使用者在對話框看過的那一份：內容、主機、模型（送出時都要對得上）。"""
    return {k: est[k] for k in ("content_hash", "host", "model")}


def client(app):
    return TestClient(app, base_url="http://127.0.0.1:8765")


def snap(c):
    return c.get("/api/snapshot", headers=H).json()


# ---- 開啟已結束的會議 ----
def test_open_meeting_view_mode_is_read_only(tmp_path):
    mid = make_meeting(marks=[(25.0, "要確認")])
    db = st.meeting_db(mid)
    before = db.read_bytes()
    app, _, _ = app_for(tmp_path)
    with client(app) as c:
        assert c.post("/api/open", json={"meeting_id": 999}, headers=H).status_code == 404
        assert c.post("/api/open", json={"meeting_id": mid}).status_code in (401, 403)
        assert c.post("/api/open", json={"meeting_id": mid}, headers=H).json() == {"ok": True}
        s = snap(c)
        assert s["view"] is True and s["meeting_id"] == mid and len(s["segments"]) == 11
        assert s["status"]["view"] is True and s["status"]["running"] is False and s["status"]["duration"] == 108.0
        assert [(m["n"], m["note"]) for m in s["marks"]] == [(1, "要確認")]
        assert s["summary"] is None and s["after"]["meeting_id"] == mid and s["after"]["reason"] == ""
        assert s["key"] == KEY and "sk-" not in json.dumps(s)
        assert c.post("/api/mark", json={"note": "x"}, headers=H).status_code == 409   # 檢視時不能標記
        assert c.post("/api/action", json={"kind": "hide_item", "payload": {"item_id": 1}}, headers=H).status_code in (409, 500)
    assert db.read_bytes() == before                                    # 檔案完全沒變


def test_open_replay_meeting_says_where_to_summarize(tmp_path):
    mid = make_meeting(mode="replay", llm="recorded")
    con = sqlite3.connect(st.meeting_db(mid))
    con.execute("INSERT INTO meta VALUES ('replay_of', '3')")
    con.commit()
    con.close()
    app, summ, _ = app_for(tmp_path)
    with client(app) as c:
        c.post("/api/open", json={"meeting_id": mid}, headers=H)
        assert "#3" in snap(c)["after"]["reason"]
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        assert "#3" in est["reason"]
        r = c.post(f"/api/meetings/{mid}/summary", json={**seen(est), "consent": True}, headers=H)
        assert r.status_code == 409 and summ.inputs == []


# ---- 會後摘要 ----
def test_summary_job_end_to_end(tmp_path):
    mid = make_meeting(marks=[(25.0, "")], asks=[(30.0, "walkthrough 是什麼？")], terms=["SampleApp"])
    app, summ, _ = app_for(tmp_path)
    with client(app) as c:
        c.post("/api/open", json={"meeting_id": mid}, headers=H)
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        assert est["needs_consent"] is False and est["host"] == "api.anthropic.com" and est["model"] == "claude-opus-5-5"
        assert est["estimate"]["segments"] == 11 and est["estimate"]["masked"] == 1 and est["marks"] == 1
        assert est["questions"] == 1 and est["terms"] == 1 and est["reason"] == "" and est["todo_sec"] == 0
        bad = c.post(f"/api/meetings/{mid}/summary", json={"content_hash": "nope"}, headers=H)
        assert bad.status_code == 409 and "變了" in bad.json()["detail"]
        assert c.post(f"/api/meetings/{mid}/summary", json={**seen(est), "note": "x" * 501},
                      headers=H).status_code == 400
        r = c.post(f"/api/meetings/{mid}/summary", json={**seen(est), "note": " 重點\n上線 "}, headers=H)
        assert r.status_code == 202
        assert wait_until(lambda: app.state.app.summary_job is None)
        s = snap(c)
        assert s["summary"]["data"]["decisions"] and s["summary"]["note"] == "重點 上線" and s["summary"]["stale"] is False
        assert s["status"]["cost_summary"] == 0.0 or s["status"]["cost_summary"] > 0
        assert len(summ.inputs) == 1 and summ.inputs[0]["note"] == "重點 上線"
        assert "Qwe67890" not in json.dumps(summ.inputs[0], ensure_ascii=False)
        starts = [a for a in st.Store(st.meeting_db(mid), readonly=True).actions() if a["kind"] == "summary_start"]
        assert starts[0]["payload"]["consent"] is False and starts[0]["payload"]["content_hash"] == est["content_hash"]
        assert any(m["has_summary"] for m in c.get("/api/meetings", headers=H).json() if m["id"] == mid)
        # 匯出：下載與複製
        r = c.get(f"/api/meetings/{mid}/export", headers=H).json()
        assert r["name"] == "2026-12-19 週會.md" and "## 決議" in r["text"] and "## 逐字稿" in r["text"]
        r = c.get(f"/api/meetings/{mid}/export?transcript=0&items=1", headers=H).json()
        assert "## 逐字稿" not in r["text"]
        part = c.get(f"/api/meetings/{mid}/export?part=summary", headers=H).json()
        assert part["text"].startswith("週會（") and "name" not in part
        assert c.get("/api/meetings/999/export", headers=H).status_code == 404


def test_summary_needs_consent_for_offline_meeting(tmp_path):
    mid = make_meeting(llm="none")
    app, summ, _ = app_for(tmp_path)
    with client(app) as c:
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        assert est["needs_consent"] is True
        r = c.post(f"/api/meetings/{mid}/summary", json={**seen(est)}, headers=H)
        assert r.status_code == 400 and "勾選同意" in r.json()["detail"] and summ.inputs == []
        r = c.post(f"/api/meetings/{mid}/summary", json={**seen(est), "consent": True}, headers=H)
        assert r.status_code == 202
        assert wait_until(lambda: app.state.app.summary_job is None)
        s = st.Store(st.meeting_db(mid), readonly=True)
        try:
            start = [a for a in s.actions() if a["kind"] == "summary_start"][0]
            assert start["payload"]["consent"] is True and start["payload"]["needs_consent"] is True
            assert len(s.summaries()) == 1
        finally:
            s.close()


def test_summary_needs_consent_when_host_is_not_anthropic(tmp_path):
    class Client:
        base_url = "https://proxy.example.com/v1"

    summ = FakeSummarizer()
    summ.client = Client()
    mid = make_meeting()
    app, _, _ = app_for(tmp_path, summarizer=summ, key={"configured": True, "source": "env", "host": "proxy.example.com"})
    with client(app) as c:
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        assert est["needs_consent"] is True and est["host"] == "proxy.example.com"
        r = c.post(f"/api/meetings/{mid}/summary", json={**seen(est)}, headers=H)
        assert r.status_code == 400 and summ.inputs == []


def test_summary_failure_and_blockers(tmp_path):
    from meeting_tool.analyzer import Transient
    short = make_meeting(lines=[("sys", "太短了。")])
    unended = make_meeting(ended=False)
    ok = make_meeting()
    app, summ, _ = app_for(tmp_path, summarizer=FakeSummarizer(exc=Transient("ConnectError")))
    with client(app) as c:
        est = c.get(f"/api/meetings/{short}/summary/estimate", headers=H).json()
        assert est["reason"] == "逐字稿太短，不需要摘要"
        assert c.post(f"/api/meetings/{short}/summary", json={**seen(est)},
                      headers=H).status_code == 400
        est = c.get(f"/api/meetings/{unended}/summary/estimate", headers=H).json()
        assert "沒有正常結束" in est["reason"] and "標記為已結束" in est["reason"]   # 沒有錄音要補：按鈕是「標記為已結束」
        assert c.post(f"/api/meetings/{unended}/summary", json={**seen(est)},
                      headers=H).status_code == 409
        assert c.post("/api/meetings/999/summary", json={"content_hash": "x"}, headers=H).status_code == 404
        est = c.get(f"/api/meetings/{ok}/summary/estimate", headers=H).json()
        assert c.post(f"/api/meetings/{ok}/summary", json={**seen(est)}, headers=H).status_code == 202
        assert wait_until(lambda: app.state.app.summary_job is None)
        c.post("/api/open", json={"meeting_id": ok}, headers=H)
        s = snap(c)["summary"]
        assert s["data"] is None and s["last_error"]["status"].startswith("offline:")


def test_summary_missing_key_and_one_job_at_a_time(tmp_path):
    import threading
    gate = threading.Event()

    class Slow(FakeSummarizer):
        def summarize(self, inp, on_progress=None):
            gate.wait(10)
            return super().summarize(inp, on_progress)

    a, b = make_meeting(), make_meeting()
    app, summ, _ = app_for(tmp_path, summarizer=Slow())
    with client(app) as c:
        ha = c.get(f"/api/meetings/{a}/summary/estimate", headers=H).json()
        hb = c.get(f"/api/meetings/{b}/summary/estimate", headers=H).json()
        assert c.post(f"/api/meetings/{a}/summary", json={**seen(ha)}, headers=H).status_code == 202
        r = c.post(f"/api/meetings/{b}/summary", json={**seen(hb)}, headers=H)
        assert r.status_code == 409 and f"第 {a} 場" in r.json()["detail"]
        job = snap(c)["summary_job"]
        assert job["meeting_id"] == a and job["state"] == "running"
        gate.set()
        assert wait_until(lambda: app.state.app.summary_job is None)

    def no_key():
        raise RuntimeError("沒有設定 Claude 金鑰")
    app2 = create_app(8765, "t0ken", summarizer_factory=no_key, key_status=lambda: {"configured": False, "source": None,
                                                                                  "host": "api.anthropic.com"})
    with client(app2) as c:
        est = c.get(f"/api/meetings/{b}/summary/estimate", headers=H).json()
        assert est["key"]["configured"] is False
        r = c.post(f"/api/meetings/{b}/summary", json={**seen(est)}, headers=H)
        assert r.status_code == 400 and "金鑰" in r.json()["detail"]
        assert c.get("/api/key", headers=H).json()["configured"] is False


def test_key_status_never_returns_the_key(monkeypatch):
    from meeting_tool import claude
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-0123456789")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.example.com/v1")
    k = claude.key_status()
    assert k == {"configured": True, "source": "env", "host": "proxy.example.com"}
    assert "sk-ant" not in json.dumps(k)


# ---- 會議中：★ 標記、專有名詞 ----
def test_live_marks_and_terms(tmp_path):
    app, _, rec = app_for(tmp_path, speed=4.0)
    with client(app) as c:
        assert c.post("/api/mark", json={}, headers=H).status_code == 409          # 還沒開會
        r = c.post("/api/live/start", json={"title": "週會", "sources": ["sys"], "analysis": "none",
                                            "terms": ["DemoTool", " 範例平台 ", "DemoTool"]}, headers=H)
        mid = r.json()["meeting_id"]
        assert c.post("/api/mark", json={"note": "x" * 201}, headers=H).status_code == 400
        m1 = c.post("/api/mark", json={"note": "  回去\n再查一次 "}, headers=H).json()
        m2 = c.post("/api/mark", json={}, headers=H).json()
        assert m1["n"] == 1 and m2["n"] == 2 and m2["t"] >= m1["t"]
        c.post("/api/live/pause", headers=H)
        assert c.post("/api/mark", json={}, headers=H).status_code == 409           # 暫停中
        c.post("/api/live/resume", headers=H)
        assert wait_until(lambda: not snap(c)["status"]["running"], 30)
        assert wait_until(lambda: snap(c)["after"] is not None, 10)
        s = snap(c)
        assert [m["note"] for m in s["marks"]] == ["回去 再查一次", ""]
        meta = s["meta"]
        assert json.loads(meta["terms"]) == ["DemoTool", "範例平台"] and meta["hotwords"] == "DemoTool 範例平台"
        assert meta["hotword_tokens"] == "6"
        assert rec.seen and set(rec.seen) == {"DemoTool 範例平台"}                  # 辨識時用了這場的詞
        # 下一場沒有專有名詞：上一場的詞不會留下來
        c.post("/api/live/start", json={"title": "下一場", "sources": ["sys"], "analysis": "none"}, headers=H)
        assert rec.hotwords is None
        c.post("/api/stop", headers=H)
        assert wait_until(lambda: snap(c)["after"] is not None, 30)
        assert "terms" not in snap(c)["meta"]
        # 開啟第一場：唯讀，標記還在
        c.post("/api/open", json={"meeting_id": mid}, headers=H)
        assert [m["n"] for m in snap(c)["marks"]] == [1, 2]


def test_terms_check_and_limit(tmp_path):
    app, _, _ = app_for(tmp_path, counter=lambda text: 100 * len(text.split()))
    with client(app) as c:
        r = c.post("/api/terms/check", json={"terms": ["A1", "B2"]}, headers=H).json()
        assert r == {"terms": ["A1", "B2"], "tokens": 200, "max": 220, "ok": True, "error": ""}
        r = c.post("/api/terms/check", json={"terms": ["A1", "B2", "C3"]}, headers=H).json()
        assert r["ok"] is False and "上限 220" in r["error"]
        r = c.post("/api/terms/check", json={"terms": ["x" * 41]}, headers=H).json()
        assert r["ok"] is False and r["error"]
        assert c.post("/api/terms/check", json={"terms": []}, headers=H).json()["ok"] is True
        r = c.post("/api/live/start", json={"sources": ["sys"], "analysis": "none", "terms": ["A1", "B2", "C3"]}, headers=H)
        assert r.status_code == 400 and "上限 220" in r.json()["detail"]
        assert snap(c)["meeting_id"] is None                                          # 沒有開始


def test_recover_uses_the_meetings_hotwords(tmp_path):
    app, _, rec = app_for(tmp_path)
    with client(app) as c:
        mid = c.post("/api/live/start", json={"title": "週會", "sources": ["sys"], "analysis": "none", "terms": ["DemoTool"]},
                     headers=H).json()["meeting_id"]
        assert wait_until(lambda: not snap(c)["status"]["running"], 30)
        assert wait_until(lambda: snap(c)["after"] is not None, 10)
        c.post("/api/live/start", json={"title": "下一場", "sources": ["sys"], "analysis": "none"}, headers=H)
        c.post("/api/stop", headers=H)
        assert wait_until(lambda: snap(c)["after"] is not None, 30)
        con = sqlite3.connect(st.meeting_db(mid))                    # 模擬當掉：有一段沒辨識
        con.execute("DELETE FROM segments WHERE t_start > 12")
        con.execute("UPDATE audio_chunks SET transcribed = 0")
        con.execute("DELETE FROM meta WHERE key = 'ended_at'")
        con.commit()
        con.close()
        rec.seen.clear()
        assert c.post("/api/recover", json={"meeting_id": mid}, headers=H).status_code == 200
        assert wait_until(lambda: app.state.app.recovering is None, 30)
        assert rec.seen and set(rec.seen) == {"DemoTool"} and rec.hotwords is None


def test_whisper_terms_helpers():
    from meeting_tool.whisper_asr import MAX_TERM_CHARS, MAX_TERMS, clean_terms, make_hotwords
    assert clean_terms(["  DemoTool ", "", "demotool", "範例 平台"]) == ["DemoTool", "範例 平台"]
    with pytest.raises(ValueError):
        clean_terms(["x" * (MAX_TERM_CHARS + 1)])
    with pytest.raises(ValueError):
        clean_terms([f"t{i}" for i in range(MAX_TERMS + 1)])
    assert make_hotwords([]) is None and make_hotwords(["A", "B"]) == "A B"


def test_hotword_tokens_with_the_real_tokenizer():
    from meeting_tool import whisper_asr
    try:
        n = whisper_asr.hotword_tokens("DemoTool 範例平台 SampleApp")
    except FileNotFoundError:
        pytest.skip("沒有辨識模型的 tokenizer.json")
    assert 5 <= n <= 30


# ---- 匯入只有逐字稿的會議 ----
def test_import_transcript_only(tmp_path, monkeypatch):
    from meeting_tool import import_transcript
    tr = tmp_path / "t.json"
    tr.write_text(json.dumps({"segments": [{"start": i * 5.0, "end": i * 5.0 + 4, "text": f"第 {i} 句"} for i in range(30)]},
                             ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["x", "--transcript-only"])
    with pytest.raises(SystemExit):                                    # 一定要明確給 --transcript
        import_transcript.main()
    monkeypatch.setattr("sys.argv", ["x", "--transcript", str(tr), "--transcript-only", "--title", "講座",
                                     "--terms", "ABC, 1.5", "--language", "en"])
    import_transcript.main()
    mid = st.list_meeting_ids()[-1]
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        m = s.meta()
        assert m["title"] == "講座" and json.loads(m["terms"]) == ["ABC", "1.5"] and m["language"] == "en"
        assert len(s.segments()) == 30 and s.items() == [] and m["origin_prompt_version"] == ""
    finally:
        s.close()


# ---- 迴歸測試 ----
def add_todo_chunk(mid, sec=1.0):
    """這場會議加一段還沒辨識的錄音（靜音）。"""
    folder = st.meeting_db(mid).parent
    (folder / "audio").mkdir(exist_ok=True)
    (folder / "audio" / "sys_0001.pcm").write_bytes(b"\0" * int(32000 * sec))
    s = st.Store(st.meeting_db(mid))
    try:
        s.add_audio_chunk("sys", "audio/sys_0001.pcm", 200.0, 200.0 + sec)
    finally:
        s.close()


def test_discard_closes_the_view_and_keeps_audio_when_db_is_locked(tmp_path):
    """開著檢視時刪除：先關掉檢視才刪得掉；資料庫被別的程式開著時，錄音不能先被刪掉。"""
    mid = make_meeting(ended=False)
    folder = st.meeting_db(mid).parent
    (folder / "audio").mkdir()
    (folder / "audio" / "sys_0001.pcm").write_bytes(b"\0" * 10)
    app, _, _ = app_for(tmp_path)
    with client(app) as c:
        assert c.post("/api/open", json={"meeting_id": mid}, headers=H).status_code == 200
        con = sqlite3.connect(st.meeting_db(mid))        # 別的程式開著這個資料庫
        con.execute("SELECT 1").fetchall()
        try:
            r = c.post("/api/discard", json={"meeting_id": mid}, headers=H)
            assert r.status_code == 409 and "錄音沒有動" in r.json()["detail"]
            assert (folder / "audio" / "sys_0001.pcm").exists()
        finally:
            con.close()
        assert snap(c)["view"] is not True                                  # 檢視已經關掉
        assert c.post("/api/discard", json={"meeting_id": mid}, headers=H).json() == {"ok": True}
        assert not folder.exists()


def test_recover_claims_the_meeting_before_loading_the_model(tmp_path):
    """第一次補做辨識要先載入模型（約 10 秒）：這段時間不能開始產生同一場的摘要、也不能開啟它。"""
    import threading
    mid = make_meeting(ended=False)
    add_todo_chunk(mid)
    loading, go = threading.Event(), threading.Event()
    rec = HotRecognizer()

    def slow_factory(lang):
        loading.set()
        go.wait(10)
        return rec
    app = create_app(8765, "t0ken", recognizer_factory=slow_factory, cloud_factory=no_cloud,
                     summarizer_factory=lambda: FakeSummarizer(), key_status=lambda: dict(KEY),
                     live_kw={"segmenter_factory": seg_factory})
    with client(app) as c:
        est = c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
        t = threading.Thread(target=lambda: c.post("/api/recover", json={"meeting_id": mid}, headers=H))
        t.start()
        try:
            assert loading.wait(5)
            assert app.state.app.recovering == mid
            r = c.post(f"/api/meetings/{mid}/summary", json={**seen(est), "consent": True},
                       headers=H)
            assert r.status_code == 409
            assert c.post("/api/open", json={"meeting_id": mid}, headers=H).status_code == 409
        finally:
            go.set()
            t.join(10)
        assert wait_until(lambda: app.state.app.recovering is None, 20)


def test_open_replay_recover_wait_while_a_meeting_is_starting(tmp_path):
    mid = make_meeting()
    app, _, _ = app_for(tmp_path)
    with client(app) as c:
        app.state.app.starting = True
        try:
            assert c.post("/api/open", json={"meeting_id": mid}, headers=H).status_code == 409
            assert c.post("/api/replay", json={"source": mid, "speed": 0}, headers=H).status_code == 409
            assert c.post("/api/recover", json={"meeting_id": mid}, headers=H).status_code == 409
            assert c.post("/api/live/start", json={"sources": ["sys"], "analysis": "none"}, headers=H).status_code == 409
        finally:
            app.state.app.starting = False
        r = c.post("/api/live/start", json={"title": "週會", "sources": ["sys"], "analysis": "none"}, headers=H)
        assert r.status_code == 200 and app.state.app.starting is False
        c.post("/api/stop", headers=H)
        assert wait_until(lambda: snap(c)["after"] is not None, 30)


def test_error_while_ending_does_not_leave_the_meeting_running(tmp_path, monkeypatch):
    """結束時出錯（例如最後一輪分析丟出錯誤）：這場要能補做辨識，也不能擋住開啟別場、繼續標記。"""
    from meeting_tool.analyzer import Pipeline

    def boom(self, next_round):
        raise RuntimeError("最後一輪出錯")
    other = make_meeting()
    app, _, _ = app_for(tmp_path)
    with client(app) as c:
        mid = c.post("/api/live/start", json={"title": "週會", "sources": ["sys"], "analysis": "none"},
                     headers=H).json()["meeting_id"]
        monkeypatch.setattr(Pipeline, "flush_rounds", boom)
        c.post("/api/stop", headers=H)
        assert wait_until(lambda: app.state.app.thread is None or not app.state.app.thread.is_alive(), 30)
        assert snap(c)["status"]["running"] is False
        assert c.post("/api/mark", json={}, headers=H).status_code == 409
        assert mid in [u["id"] for u in c.get("/api/unfinished", headers=H).json()]
        assert c.post("/api/open", json={"meeting_id": other}, headers=H).status_code == 200


# ---- 版面調整時的修正：沒有錄音要補的未結束會議、開始前就失敗的會議 ----
def test_mark_ended_without_loading_the_model(tmp_path):
    """錄音都辨識過了（或根本沒錄到）的未結束會議：按「標記為已結束」只記下結束時間，不載入辨識模型。"""
    def no_model(lang):
        raise AssertionError("不應該載入辨識模型")
    has_text = make_meeting(ended=False)
    blank = make_meeting(lines=[], ended=False)
    todo = make_meeting(ended=False)
    add_todo_chunk(todo, 2.0)
    app = create_app(8765, "t0ken", recognizer_factory=no_model, cloud_factory=no_cloud,
                     summarizer_factory=lambda: FakeSummarizer(), key_status=lambda: dict(KEY),
                     live_kw={"segmenter_factory": seg_factory})
    with client(app) as c:
        rows = {u["id"]: u for u in c.get("/api/unfinished", headers=H).json()}
        assert rows[has_text]["todo_chunks"] == 0 and rows[has_text]["segments"] == 11
        assert rows[blank]["todo_chunks"] == 0 and rows[blank]["segments"] == 0 and rows[blank]["audio_mb"] == 0
        assert rows[todo]["todo_chunks"] == 1 and rows[todo]["todo_sec"] == 2
        for mid in (has_text, blank):
            assert c.post("/api/recover", json={"meeting_id": mid}, headers=H).status_code == 200
            meta = st.Store(st.meeting_db(mid), readonly=True)
            try:
                assert "ended_at" in meta.meta() and meta.meta()["ended_by"] == "recover"
                assert len(meta.segments()) == (11 if mid == has_text else 0)      # 逐字稿沒有動
            finally:
                meta.close()
        assert app.state.app.recovering is None
        assert [u["id"] for u in c.get("/api/unfinished", headers=H).json()] == [todo]
        assert c.post("/api/recover", json={"meeting_id": has_text}, headers=H).status_code == 404   # 已經不在清單裡


def test_failed_build_leaves_no_empty_meeting(tmp_path):
    """開始會議時在建立會議資料之後才出錯（例如名詞表讀不到）：不留下空的會議資料夾，也不會出現在未結束清單。"""
    from meeting_tool.build import build_live
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    with pytest.raises(Exception):
        build_live(devices=capture.FileSet({"sys": wav}), recognize=HotRecognizer(), now=MeetingClock(20.0),
                   title="週會", glossary="沒有這個名詞表", segmenter_factory=seg_factory)
    assert st.list_meeting_ids() == []


def test_unfinished_reason_names_the_button_that_is_shown(tmp_path):
    """沒有正常結束的會議不能產生摘要：理由要講清單裡實際有的按鈕。"""
    has_text, blank, todo = make_meeting(ended=False), make_meeting(lines=[], ended=False), make_meeting(ended=False)
    add_todo_chunk(todo)
    app, _, _ = app_for(tmp_path)
    with client(app) as c:
        why = {mid: c.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()["reason"] for mid in (has_text, blank, todo)}
    assert "「標記為已結束」" in why[has_text]
    assert "「補做辨識」" in why[todo]
    assert why[blank] == "這場沒有正常結束，也沒有逐字稿"
