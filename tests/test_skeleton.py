import json

import pytest
from fastapi.testclient import TestClient

from meeting_tool import store as st
from meeting_tool.analyzer import BadOutput, FakeLLM, LLMResult, MissingRecording, Pipeline, accept_items, parse_output
from meeting_tool.asr import make_segment
from meeting_tool.build import build
from meeting_tool.replay import compare_items, run_replay
from meeting_tool.server import create_app


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETING_TOOL_DATA", str(tmp_path))
    return tmp_path


def make_segments(n=12, step=7.0):
    return [make_segment(i + 1, "sys", i * step, i * step + 5.0, f"第 {i + 1} 句") for i in range(n)]


def make_source():
    """用假語言模型產生一場會議，當作重播的來源。"""
    b = build("fake", title="來源")
    run_replay(make_segments(), b.pipeline)
    items, mid = b.store.items(), b.meeting_id
    b.close()
    return mid, items


def test_store_roundtrip_and_idempotent(tmp_path):
    s = st.Store(tmp_path / "m" / "meeting.db")
    seg = make_segment(1, "mic", 0.0, 1.5, "你好")
    s.add_segment(seg)
    s.add_segment(seg)  # 重複寫入同一句不會出錯也不會多一筆
    cid = s.add_llm_call(round_t=30, input_hash="h", prompt_version="p", model="m", input={"a": 1}, output="{}",
                         status="ok", latency_ms=5, usage={"input": 1})
    rows = s.add_items(cid, [{"block": "tech", "text": "說明", "source_seg": 1, "source_t": 0.0, "project_ref": ""}])
    s.add_action("hide_item", {"item_id": rows[0]["id"]})
    snap = s.snapshot()
    assert [x["text"] for x in snap["segments"]] == ["你好"]
    assert snap["items"][0]["id"] == rows[0]["id"] and snap["hidden"] == [rows[0]["id"]]
    assert s.find_call_by_hash("h")["usage"] == {"input": 1}
    assert s.find_call_by_hash("nope") is None
    s.close()
    # 關掉再開，資料還在
    s2 = st.Store(tmp_path / "m" / "meeting.db", readonly=True)
    assert len(s2.segments()) == 1 and len(s2.items()) == 1
    s2.close()


def test_parse_and_accept():
    with pytest.raises(BadOutput):
        parse_output("不是 json")
    with pytest.raises(BadOutput):
        parse_output(json.dumps({"items": [{"block": "summary", "text": "x"}]}))
    raw = json.dumps({"items": [
        {"block": "tech", "text": "  ", "source_seg": 1},
        {"block": "tech", "text": "名詞甲的解釋", "source_seg": 1},
        {"block": "tech", "text": "另一個名詞", "source_seg": 1},
        {"block": "knowledge", "text": "已經有的知識。", "source_seg": 99},
        {"block": "discussion", "text": "可以問的問題", "source_seg": 99},
    ]})
    panel = [{"id": 1, "block": "knowledge", "text": "已經有的知識"}]
    acc, stats = accept_items(parse_output(raw), panel, {1: {"seg_id": 1, "t_start": 3.0}})
    assert [a["text"] for a in acc] == ["名詞甲的解釋", "可以問的問題"]
    assert stats == {"empty": 1, "over_quota": 1, "duplicate": 1, "bad_seg": 1}
    assert acc[0]["source_t"] == 3.0 and acc[1]["source_seg"] is None


def test_replay_reproduces_source():
    mid, src_items = make_source()
    assert src_items
    b = build("replay", source_id=mid)
    msgs = []
    b.pipeline.publish = msgs.append
    run_replay(make_segments(), b.pipeline)
    assert compare_items(b.store.items(), src_items)
    assert [m["segment"]["seg_id"] for m in msgs if m["type"] == "segment"] == list(range(1, 13))
    assert b.pipeline.status["running"] is False
    b.close()


def test_replay_missing_recording_raises():
    mid, _ = make_source()
    b = build("replay", source_id=mid)
    changed = make_segments()
    changed[0]["text"] = "被改過的句子"  # 輸入不同，雜湊就對不上
    with pytest.raises(MissingRecording):
        run_replay(changed, b.pipeline)
    b.close()


def test_failed_round_keeps_transcript_and_retries():
    class Flaky:
        name, sends_data, calls = "flaky", False, 0

        def analyze(self, inp, h):
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError("逾時")
            if self.calls == 2:
                return LLMResult("壞掉的輸出", "flaky", {})
            return FakeLLM().analyze(inp, h)

    s = st.Store(st.meeting_db(st.new_meeting_id()))
    p = Pipeline(s, Flaky())
    run_replay(make_segments(), p)
    calls = s.llm_calls(with_io=True)
    assert calls[0]["status"].startswith("error") and calls[1]["status"].startswith("bad_output")
    assert calls[2]["status"] == "ok"
    # 失敗的兩輪沒分析到的句子，由第三輪一起涵蓋
    assert [x["seg_id"] for x in json.loads(calls[2]["input"])["segments"]][0] == 1
    assert len(s.segments()) == 12 and p.status["consecutive_failures"] == 0
    s.close()


def client(port=8765, token="t0ken"):
    return TestClient(create_app(port, token), base_url=f"http://127.0.0.1:{port}")


def test_server_rejects_without_token_or_wrong_origin():
    with client() as c:
        assert c.get("/api/meetings").status_code == 401
        assert c.get("/api/meetings", headers={"X-Token": "wrong"}).status_code == 401
        assert c.get("/api/meetings", headers={"X-Token": "t0ken"}).status_code == 200
        assert c.get("/api/meetings", headers={"X-Token": "t0ken", "Origin": "http://evil.example"}).status_code == 403
        assert c.get("/api/meetings", headers={"X-Token": "t0ken", "Host": "evil.example"}).status_code == 403
        r = c.get("/")
        assert r.status_code == 200 and "default-src 'none'" in r.headers["content-security-policy"]
        assert "http://" not in r.text.replace("http://127.0.0.1", "") and "https://" not in r.text  # 面板不載入外部資源


def test_server_ws_auth_and_replay_flow():
    mid, src_items = make_source()
    H = {"X-Token": "t0ken"}
    WS = {"host": "127.0.0.1:8765"}
    with client() as c:
        with pytest.raises(Exception):  # 別的網頁連進來：還沒接受連線就被拒絕
            with c.websocket_connect("/ws", headers={"host": "127.0.0.1:8765", "origin": "http://evil.example"}):
                pass
        with c.websocket_connect("/ws", headers=WS) as ws:
            ws.send_text("wrong")
            with pytest.raises(Exception):
                ws.receive_text()
        with c.websocket_connect("/ws", headers=WS) as ws:
            ws.send_text("t0ken")
            assert json.loads(ws.receive_text())["meeting_id"] is None
            assert c.post("/api/replay", json={"source": 999, "speed": 0}, headers=H).status_code == 404
            new_id = c.post("/api/replay", json={"source": mid, "speed": 0}, headers=H).json()["meeting_id"]
            got_segments, got_items, finished = 0, [], False
            while not finished:
                m = json.loads(ws.receive_text())
                if m["type"] == "segment":
                    got_segments += 1
                elif m["type"] == "items":
                    got_items += m["items"]
                elif m["type"] == "status" and m["status"]["running"] is False:
                    finished = True
            assert got_segments == 12 and compare_items(got_items, src_items)
            # 隱藏條目：存成操作紀錄，重新取得完整畫面時看得到
            iid = got_items[0]["id"]
            assert c.post("/api/action", json={"kind": "hide_item", "payload": {"item_id": iid}}, headers=H).status_code == 200
            assert c.post("/api/action", json={"kind": "delete_all", "payload": {}}, headers=H).status_code == 400
            snap = c.get("/api/snapshot", headers=H).json()
            assert snap["meeting_id"] == new_id and snap["hidden"] == [iid] and len(snap["segments"]) == 12
