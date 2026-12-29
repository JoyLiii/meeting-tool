"""公司小程式版從頭到尾走一遍。

每個測試都是真的那一套：desk.app.make_app 做出來的伺服器（uvicorn 開在 127.0.0.1 的臨時連接埠）、真的 desk.gateway.Gateway
（經過真的 HTTP 連到本機的假模型服務 helpers/fake_gateway.py）、真的辨識／分析／翻譯／提問／摘要的程式。
假的只有四樣：模型服務本身（照排好的劇本回答）、Windows 認證管理員（FakeVault）、收音（capture.FileSet 播一段合成的聲音，
會議時間加速 20 倍）、語音偵測（用音量切句的 EnergyVAD）。聲音是雜訊，句子的內容全部是假模型服務回的。

金鑰只用 helpers/desk.py 的那把假的。Scenario 1 會把整個測試期間寫出來、印出來、回給面板的東西全部找一遍，確認金鑰不在裡面；
也把所有往外的連線記下來，確認只連到本機的面板和假的模型服務。
"""
import json
import logging
import re
import socket
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import httpx
import pytest
import uvicorn
from websockets.sync.client import connect as ws_connect

import helpers.desk as hd
from helpers.fake_gateway import FakeGateway, contains, schema_name
from meeting_tool import server as server_mod
from meeting_tool import store as st
from meeting_tool.desk import app as desk_app
from meeting_tool.desk import chat as desk_chat
from meeting_tool.desk import config as desk_config
from meeting_tool.desk import gateway as desk_gateway
from meeting_tool.desk import secret as desk_secret
from meeting_tool.desk import setup as desk_setup
from meeting_tool.desk import shared
from meeting_tool.desk import stt as desk_stt
from test_live import make_audio, write_wav

SUMMARY_MODEL = "qwen-sum-test"
PATHS = {"/v1/models", "/v1/audio/transcriptions", "/v1/chat/completions"}
TALK, GAP, TAIL = 5.0, 1.5, 150.0       # 每句 5 秒、中間停 1.5 秒；最後留一大段安靜（測試自己按停止）

S_NORMAL = "我們今天先看部署流程，預計下週把測試服務搬到 Kubernetes 上面，先從測試環境開始。"
S_SIMPLIFIED = "这个数据库的设计还需要讨论，尤其是备份的时间和还原要花多久。"
S_TRADITIONAL = "這個數據庫的設計還需要討論，尤其是備份的時間和還原要花多久。"
S_ENGLISH = "The rollout plan needs one more review before Friday, and the backup steps are still missing."
S_ENGLISH_ZH = "上線計畫在週五前還要再看一次，而且還缺備份的步驟。"
S_RETRIED = "重試之後這一句只會出現一次，內容是請假的規則要重新調整。"
S_REPEATED = "好的" * 20                                      # 模型憑空重複同一個詞
S_ECHO = "以下是繁體中文的會議內容。"                          # 模型把提示「聽」成內容
S_MORE = [
    "第二個議題是成本，上個月雲端的帳單比預期多了兩成，主要是儲存空間沒有清。",
    "備份的保留天數打算從九十天改成三十天，稽核那邊需要先確認可不可以。",
    "接下來談教育訓練，這一季的課程太多，想把選修的部分改成線上自己看。",
    "新人的權限申請流程太長，希望可以改成主管同意之後自動開通。",
    "效能測試的結果出來了，尖峰時段的回應時間大約是平常的三倍。",
    "下一次會議改到星期四下午，請大家先把各自的進度寫在共用文件裡。",
    "最後提醒一下，文件裡的流程圖還是舊的，這週要有人負責更新。",
]
LONG_TALK = [S_NORMAL, S_TRADITIONAL, S_RETRIED, *S_MORE]      # 10 句，超過會後摘要要的最少字數
ASKS = ["搬到新平台之前，舊的排程工作要怎麼處理？", "帳單多出來的兩成有沒有辦法自動清掉？",
        "課程改成線上看，要怎麼確認大家真的看完？", "權限自動開通之後要怎麼稽核？",
        "尖峰時段變慢是卡在資料庫還是網路？", "流程圖由誰更新、多久更新一次？"]
ANSWER = "預計下週先從測試環境搬到 Kubernetes。"
RECAP = "這一段談了部署的時程、成本和教育訓練的安排。"
CARD = {"term": "Kubernetes", "gloss": "管理容器的開源平台，負責排程和自動重啟"}
SUMMARY = {"topics": [], "decisions": [{"text": "備份保留天數改成三十天，先請稽核確認。", "certainty": "tentative", "segs": [1]}],
           "todos": [], "open_questions": [], "marks": [], "spelling": [], "transcript_notes": [],
           "overview": [{"text": "這場會議談了部署、成本、教育訓練和權限流程。", "segs": [1]}]}


def talk_wav(path: Path, sentences: int, tail: float = TAIL) -> Path:
    """sentences 句話（每句一段雜訊）的聲音檔。"""
    write_wav(path, make_audio([(1.0, False)] + [(TALK, True), (GAP, False)] * sentences + [(tail, False)]))
    return path


def user_text(request: dict) -> str:
    """對話請求裡使用者那一則的文字。"""
    for m in reversed(request["json"]["messages"]):
        if m.get("role") == "user":
            c = m["content"]
            return c if isinstance(c, str) else "".join(p.get("text", "") for p in c if isinstance(p, dict))
    return ""


class Brain:
    """假的模型服務裡「模型」的部分：看請求要哪一種格式，回一份合格式的內容。"""

    def __init__(self, fake: FakeGateway, **kw):
        self.rounds = 0
        self.lock = threading.Lock()
        self.step = fake.chat_by_schema({"items": self.items, "dedup": self.dedup, "recap": self.recap,
                                         "answer": {"answer": ANSWER, "source_segs": [1]},
                                         "translations": self.translations, "summary": SUMMARY}, **kw)

    def items(self, request: dict) -> dict:
        text = user_text(request)       # 連線測試的請求沒有逐字稿：回空的
        new = re.findall(r"^\[seg (\d+) \| [^\]]*\] (.*)$", text.split("## 新逐字稿")[1], flags=re.M) \
            if "## 新逐字稿" in text else []
        if not new:
            return {"items": [], "terms": [], "lookups": []}
        with self.lock:
            ask = ASKS[self.rounds % len(ASKS)]
            self.rounds += 1
        terms = [{**CARD, "source_seg": int(n)} for n, text in new if "Kubernetes" in text][:1]
        return {"items": [{"block": "discussion", "text": ask, "source_seg": int(new[0][0]), "project_ref": ""}],
                "terms": terms, "lookups": []}

    @staticmethod
    def dedup(request: dict) -> dict:
        n = len(re.findall(r"^候選 \d+", user_text(request), flags=re.M))
        return {"results": [{"candidate": i + 1, "reason": "問的是不同的事", "duplicate_of": 0} for i in range(n)]}

    @staticmethod
    def recap(request: dict) -> dict:
        seg = int(re.findall(r"^\[seg (\d+) \|", user_text(request), flags=re.M)[0])
        return {"points": [{"text": RECAP, "source_seg": seg}]}

    @staticmethod
    def translations(request: dict) -> dict:
        ids = re.findall(r"^\[seg (\d+)\] ", user_text(request).split("## 要翻的句子")[1], flags=re.M)
        return {"translations": [{"seg_id": int(n), "zh": S_ENGLISH_ZH} for n in ids]}


# ---- 往外的連線：全部記下來 ----
class Egress:
    """測試期間每一次 socket 連線（connect、connect_ex）和每一次查主機名稱。
    Windows 上 asyncio 的事件迴圈會用 socket.socketpair() 做一對自己連自己的 socket（連到本機一個臨時連接埠）：
    那不是往外的連線，另外記在 pairs。"""

    def __init__(self):
        self.dest: list[tuple] = []
        self.pairs: list[tuple] = []
        self.lookups: list = []
        self._local = threading.local()

    def install(self, monkeypatch) -> "Egress":
        real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex
        real_pair, real_lookup = socket.socketpair, socket.getaddrinfo
        egress = self

        def note(address) -> None:
            (egress.pairs if getattr(egress._local, "pair", False) else egress.dest).append(address)

        def connect(sock, address):
            note(address)
            return real_connect(sock, address)

        def connect_ex(sock, address):
            note(address)
            return real_connect_ex(sock, address)

        def socketpair(*a, **kw):
            egress._local.pair = True
            try:
                return real_pair(*a, **kw)
            finally:
                egress._local.pair = False

        def getaddrinfo(host, *a, **kw):
            egress.lookups.append(host)
            return real_lookup(host, *a, **kw)
        monkeypatch.setattr(socket.socket, "connect", connect)
        monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
        monkeypatch.setattr(socket, "socketpair", socketpair)
        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
        return self


# ---- 真的面板伺服器 ----
class Panel:
    """uvicorn 在自己的執行緒；http 是帶著通行碼的連線（不看系統的代理設定）。面板回的每個回應、推送的每則訊息都留著。"""

    def __init__(self, app):
        self.app, self.state = app, app.state.app
        self.port, self.token = self.state.port, self.state.token
        assert self.port not in hd.FORBIDDEN_PORTS
        self.origin = f"http://127.0.0.1:{self.port}"
        self.replies: list[str] = []         # 每個 HTTP 回應的標頭和內容
        self.pushed: list[str] = []          # WebSocket 收到的每一則訊息（原文）
        self.sock = server_mod.bind_port(self.port)
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.sock]}, name="desk-e2e-panel",
                                       daemon=True)
        self.thread.start()
        assert hd.wait_until(lambda: self.server.started, 20)
        self.http = httpx.Client(base_url=self.origin, headers={"X-Token": self.token}, trust_env=False, timeout=30,
                                 event_hooks={"response": [self._keep]})
        self._ws = ws_connect(f"ws://127.0.0.1:{self.port}/ws", origin=self.origin, proxy=None, open_timeout=10)
        self.ws = self._ws.__enter__()
        self.ws.send(self.token)
        self.reader = threading.Thread(target=self._read, name="desk-e2e-ws", daemon=True)
        self.reader.start()

    def _keep(self, response: httpx.Response) -> None:
        response.read()
        self.replies.append(f"{response.status_code} {dict(response.headers)!r}\n{response.text}")

    def _read(self) -> None:
        try:
            for message in self.ws:
                self.pushed.append(message if isinstance(message, str) else message.decode("utf-8", "replace"))
        except Exception:      # 伺服器關了
            pass

    def messages(self, kind: str | None = None) -> list[dict]:
        out = [json.loads(m) for m in list(self.pushed)]
        return [m for m in out if kind is None or m.get("type") == kind]

    def said(self) -> list[str]:
        return [m["message"] for m in self.messages() if m.get("type") in ("notice", "error")
                and isinstance(m.get("message"), str)]

    def snap(self) -> dict:
        return self.http.get("/api/snapshot").json()

    def finals(self) -> list[dict]:
        return [s for s in self.snap()["segments"] if s["kind"] in ("final", "recovered")]

    def post(self, path: str, body: dict | None = None) -> httpx.Response:
        return self.http.post(path, json=body or {})

    def start(self, **body) -> int:
        r = self.post("/api/live/start", {"sources": ["sys"], **body})
        assert r.status_code == 200, r.text
        return r.json()["meeting_id"]

    def stop_meeting(self, sec: float = 60) -> dict:
        r = self.post("/api/stop")
        assert r.status_code == 200, r.text
        assert hd.wait_until(lambda: self.snap()["after"] is not None, sec)
        return self.snap()

    def export(self, mid: int, **params) -> str:
        r = self.http.get(f"/api/meetings/{mid}/export", params=params)
        assert r.status_code == 200, r.text
        return r.json()["text"]

    def close(self) -> None:
        try:
            self._ws.__exit__(None, None, None)
        except Exception:
            pass
        self.http.close()
        self.server.should_exit = True
        self.thread.join(30)
        self.sock.close()
        self.reader.join(5)


class World:
    """一個測試的整套東西：假的模型服務、設定檔、金鑰、連線、共用的那一份（parts）、面板。"""

    def __init__(self, tmp_path, monkeypatch, **over):
        self.tmp, self.mp = tmp_path, monkeypatch
        self.fake = FakeGateway().start()
        self.vault = hd.use_vault(monkeypatch, key=hd.TEST_KEY, origin=self.fake.origin)
        over.setdefault("chat", {"summary_model": SUMMARY_MODEL})
        self.cfg_path = hd.write_config(tmp_path, hd.config_dict(tmp_path, self.fake.base_url, **over))
        monkeypatch.setenv(desk_config.ENV, str(self.cfg_path))                 # 和入口（__main__）做的一樣
        self.cfg = desk_config.load()
        monkeypatch.setenv("MEETING_TOOL_DATA", str(self.cfg.data_dir))
        self.cfg.data_dir.mkdir(parents=True, exist_ok=True)
        desk_config.activate(self.cfg)
        self.gw = desk_gateway.from_config(self.cfg, desk_secret.load(self.cfg.origin))
        self.parts = desk_app.parts(self.cfg)
        self.panel: Panel | None = None
        self.brain = Brain(self.fake)

    def open(self, sentences: int = 6, **override) -> Panel:
        wav = talk_wav(self.tmp / "talk.wav", sentences)
        app = hd.desk_app(self.tmp, self.gw, cfg=self.cfg, wav=wav, parts=self.parts, **override)
        self.panel = Panel(app)
        return self.panel

    def meta(self, mid: int) -> dict:
        s = st.Store(st.meeting_db(mid), readonly=True)
        try:
            return s.meta()
        finally:
            s.close()

    def close(self) -> None:
        if self.panel is not None:
            self.panel.close()
        self.gw.close()
        self.fake.stop()


@pytest.fixture
def world(tmp_path, monkeypatch):
    made: list[World] = []

    def make(**over) -> World:
        w = World(tmp_path, monkeypatch, **over)
        made.append(w)
        return w
    yield make
    for w in made:
        w.close()


def stt_script(fake: FakeGateway, *texts) -> list:
    """每句一個回覆；Exception 以外的東西原樣放（已經是 step 的就照用）。"""
    return [fake.stt_ok(t) if isinstance(t, str) else t for t in texts]


def filtered(mid: int) -> list[dict]:
    path = st.meeting_db(mid).parent / "asr_filtered.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


# ---- Scenario 1：一整場會議 ----
def test_a_whole_meeting(world, tmp_path, monkeypatch, capfd, caplog):
    caplog.set_level(logging.DEBUG)
    egress = Egress().install(monkeypatch)
    w = world()
    fake = w.fake
    fake.on_stt(*stt_script(fake, S_NORMAL, S_SIMPLIFIED, S_ENGLISH, fake.error(500, "overloaded"), S_RETRIED,
                            S_REPEATED, S_ECHO, *S_MORE))
    # 會議開到一半，模型服務忽然不收分析那一輪的輸出格式（只說是 response_format 不對）
    fake.on_chat(fake.reject_if(lambda r: schema_name(r) == "items" and contains(r, "json_schema"),
                                message="Invalid request: response_format is not supported by this model"),
                 w.brain.step)
    panel = w.open(sentences=13)

    # 1. 開始：要分析，會前列了一個專有名詞
    mid = panel.start(analysis="company", terms=["Kubernetes"], title="部署檢討")
    assert hd.wait_until(lambda: len(panel.finals()) >= 11, 60), [s["text"] for s in panel.snap()["segments"]]
    assert hd.wait_until(lambda: len(fake.sent("stt")) == 14, 10)

    # 6. 暫停、繼續、標記（這時候聲音檔已經播到後面那段安靜）
    assert panel.post("/api/live/pause").status_code == 200
    assert hd.wait_until(lambda: panel.snap()["status"].get("paused") is True, 10)
    assert panel.post("/api/live/resume").status_code == 200
    assert hd.wait_until(lambda: panel.snap()["status"].get("paused") is False, 10)
    r = panel.post("/api/mark", {"note": "這裡要回頭看"})
    assert r.status_code == 200, r.text

    # 5. 提問
    r = panel.post("/api/ask", {"text": "什麼時候搬到 Kubernetes？"})
    assert r.status_code == 200, r.text
    assert hd.wait_until(lambda: any(q.get("answer") == ANSWER for q in panel.snap()["questions"]), 30), \
        panel.snap()["questions"]

    snap = panel.stop_meeting()

    # 3. 逐字稿
    texts = [s["text"] for s in snap["segments"] if s["kind"] == "final"]
    assert texts == [S_NORMAL, S_TRADITIONAL, S_ENGLISH, S_RETRIED, *S_MORE]      # 重試的那句只有一次；兩句憑空的不在
    assert [s["kind"] for s in snap["segments"] if s["kind"] != "final"] == ["pause"]   # 暫停的那一行
    assert [m["note"] for m in snap["marks"]] == ["這裡要回頭看"]
    english = next(s for s in snap["segments"] if s["text"] == S_ENGLISH)
    assert snap["translations"] == {str(english["seg_id"]): S_ENGLISH_ZH}, snap["translations"]
    dropped = filtered(mid)
    assert [(x["reason"], x["text"]) for x in dropped] == [("repetitive", S_REPEATED), ("prompt_echo", S_ECHO)]

    # 4. 分析：條目、名詞小卡、重複檢查、段落重點
    items = snap["items"]
    assert [i for i in items if i["block"] == "discussion" and i["text"] in ASKS]
    cards = [i for i in items if i["block"] == "tech" and i["text"].startswith("Kubernetes：")]
    assert len(cards) == 1 and cards[0]["text"] == f"Kubernetes：{CARD['gloss']}"
    assert [r["text"] for r in snap["recaps"]] and all(r["text"] == RECAP for r in snap["recaps"])
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        calls = s.llm_calls()
        assert len(calls) >= 2 and {c["status"] for c in calls} == {"ok"}           # 被拒絕格式的那一輪也有結果
        assert {c["model"] for c in calls} == {hd.CHAT_MODEL}
        assert s.dedup_calls() and {c["status"] for c in s.dedup_calls()} == {"ok"}
        assert [c["status"] for c in s.ask_calls()] == ["ok"]
        assert [a["kind"] for a in s.actions()] == ["pause", "resume", "mark", "ask"]
    finally:
        s.close()

    # 會議中途改送法：第一個被拒絕的請求之後，沒有任何對話請求再要求 json_schema
    chats = fake.sent("chat")
    first_refused = next(i for i, r in enumerate(chats) if schema_name(r) == "items" and contains(r, "json_schema"))
    assert not [r for r in chats[first_refused + 1:] if contains(r, "json_schema")]
    assert w.parts.chat_dialect.json_mode == "json_object"

    # 7. 會後摘要
    est = panel.http.get(f"/api/meetings/{mid}/summary/estimate").json()
    assert est["host"] == "127.0.0.1" and est["model"] == SUMMARY_MODEL and est["needs_consent"] is True
    assert est["reason"] == ""
    seen = {k: est[k] for k in ("content_hash", "host", "model")}
    n = len(fake.sent("chat"))
    r = panel.post(f"/api/meetings/{mid}/summary", seen)
    assert r.status_code == 400 and r.json() == {"detail": server_mod.DESK_CONSENT}
    assert len(fake.sent("chat")) == n                                              # 沒勾同意：什麼都沒送
    r = panel.post(f"/api/meetings/{mid}/summary", {**seen, "consent": True})
    assert r.status_code == 202, r.text
    assert hd.wait_until(lambda: panel.snap()["summary_job"] is None and panel.snap()["summary"] is not None, 60)
    summary = panel.snap()["summary"]
    assert [x["text"] for x in summary["data"]["overview"]] == [SUMMARY["overview"][0]["text"]]
    assert [x["text"] for x in summary["data"]["decisions"]] == [SUMMARY["decisions"][0]["text"]]
    sm_requests = [r for r in fake.sent("chat") if schema_name(r) == "summary"]
    assert len(sm_requests) == 1 and sm_requests[0]["json"]["stream"] is True
    assert sm_requests[0]["json"]["model"] == SUMMARY_MODEL
    with closing(sqlite3.connect(st.meeting_db(mid))) as con:
        assert con.execute("SELECT model, origin, status FROM summary_calls").fetchall() == [(SUMMARY_MODEL, "gateway", "ok")]

    # 8. 匯出
    text = panel.export(mid, transcript=1, items=1)
    assert text.count("127.0.0.1") >= 2 and S_NORMAL in text and S_TRADITIONAL in text and S_ENGLISH_ZH in text
    assert hd.STT_MODEL in text and hd.CHAT_MODEL in text
    for word in ("Claude", "Anthropic", "不連網", "$"):
        assert word not in text, word
    assert "http" in text                                                            # 連線沒有加密這件事也寫在紀錄裡

    # 9. 這場會議的紀錄：送到哪裡
    meta = w.meta(mid)
    sent_to = {"provider": "gateway", "host": "127.0.0.1", "origin": fake.origin}
    assert json.loads(meta["asr_dest"]) == {**sent_to, "model": hd.STT_MODEL}
    assert json.loads(meta["dest"]) == {**sent_to, "model": hd.CHAT_MODEL}
    assert meta["asr"] == hd.STT_MODEL and meta["llm"] == hd.CHAT_MODEL
    assert "Kubernetes" in meta["hotwords"] and json.loads(meta["terms"]) == ["Kubernetes"]
    assert snap["status"]["asr_dest"] == json.loads(meta["asr_dest"]) and snap["status"]["sends_data"] is True

    # 10. 模型服務收到的請求
    assert fake.saw_key() and fake.key_outside_header() == [] and fake.unscripted == []
    assert set(fake.paths()) == PATHS - {"/v1/models"}                               # 這個測試沒有做啟動檢查
    speech = fake.sent("stt")
    assert len(speech) == 14                                                         # 13 句，其中一句送了兩次
    assert all("Kubernetes" in r["fields"]["prompt"] and r["fields"]["prompt"].startswith(desk_stt.PROMPT_ZH[:-1])
               for r in speech)
    assert all(r["fields"]["model"] == hd.STT_MODEL and r["fields"]["language"] == "zh" for r in speech)
    assert not [r for r in fake.sent("chat") if "stream_options" in r["json"]]
    assert {r["json"]["model"] for r in fake.sent("chat")} == {hd.CHAT_MODEL, SUMMARY_MODEL}
    assert fake.max_active["stt"] == 1                                               # 辨識一次只送一句

    # 面板這邊：推送有逐字稿、有條目；首頁和狀態
    page = panel.http.get("/")
    assert page.status_code == 200 and "會議助手" in page.text
    assert panel.http.get("/api/key").json() == {"configured": True, "source": panel.http.get("/api/key").json()["source"],
                                                 "host": "127.0.0.1", "desk": True, "stt_terms": True}
    assert panel.messages("segment") and panel.messages("items") and panel.messages("recaps")

    # 11. 金鑰：哪裡都找不到
    w.close()
    key = hd.TEST_KEY.encode()
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert w.cfg_path in files and [p for p in files if p.suffix == ".db"]
    assert [p for p in files if st.meeting_db(mid).parent in p.parents]              # 會議資料真的在這底下
    for p in files:
        assert key not in p.read_bytes(), p
    out = capfd.readouterr()
    for name, text in (("stdout", out.out), ("stderr", out.err), ("記錄", caplog.text),
                       ("面板的回應", "\n".join(panel.replies)), ("面板的推送", "\n".join(panel.pushed)),
                       ("面板的網址", panel.origin + panel.token)):
        assert hd.TEST_KEY not in text, name
    assert len(panel.replies) > 20 and len(panel.pushed) > 20
    assert "/chat/completions 200" in caplog.text                                   # 記錄是真的開著（連線那一層每個請求一行）

    # 12. 往外的連線：只有本機的面板和假的模型服務
    assert egress.dest
    assert {a[0] for a in egress.dest} == {"127.0.0.1"}
    assert {a[1] for a in egress.dest} == {panel.port, fake.port}
    assert set(egress.lookups) <= {"127.0.0.1", "localhost"}, set(egress.lookups)


# ---- Scenario 2：開會開到一半，公司的模型服務連不上 ----
class SkewClock:
    """辨識程式看的時鐘：平常就是真的時間，測試可以往前撥（讓「先停 30 秒」那段時間過去，不用真的等）。"""

    def __init__(self):
        self.skew = 0.0

    def __call__(self) -> float:
        return time.monotonic() + self.skew


DROP = {"drop": True}      # 回到一半就斷線


def test_gateway_down_in_the_middle_then_recover_in_one_press(world, tmp_path):
    w = world()
    fake, clock = w.fake, SkewClock()
    # 聲音：7 句、安靜很久、1 句、安靜一下、5 句、最後一大段安靜
    quiet, short = 120.0, 30.0
    wav = tmp_path / "outage.wav"
    write_wav(wav, make_audio([(1.0, False)] + [(TALK, True), (GAP, False)] * 7 + [(quiet, False)]
                              + [(TALK, True), (short, False)] + [(TALK, True), (GAP, False)] * 5 + [(TAIL, False)]))
    # 前 2 句正常；接下來連不上（每句送一次、等一下再送一次，3 句之後先停不送）；中間恢復 1 句；又連不上
    fake.on_stt(*stt_script(fake, S_NORMAL, S_MORE[0], *[DROP] * 6, S_MORE[1], *[DROP] * 6))
    fake.on_chat(DROP)                                                               # 分析也連不上
    app = hd.desk_app(tmp_path, w.gw, cfg=w.cfg, wav=wav, parts=w.parts,
                      recognizer_factory=lambda language: desk_stt.GatewayRecognizer(
                          w.gw, w.cfg.stt, dialect=w.parts.stt_dialect, language=language, clock=clock))
    panel = w.panel = Panel(app)
    down = shared.MESSAGES["network"]

    def lines(kind: str) -> list[dict]:
        return [s for s in panel.snap()["segments"] if s["kind"] == kind]

    mid = panel.start(analysis="company", title="斷線測試")
    assert hd.wait_until(lambda: len(lines("skip")) == 5, 60), \
        json.dumps([[s["kind"], s["t_start"]] for s in panel.snap()["segments"]]) + f" stt={len(fake.sent('stt'))}"
    snap = panel.snap()
    assert [s["text"] for s in snap["segments"] if s["kind"] == "final"] == [S_NORMAL, S_MORE[0]]
    assert all("辨識失敗，會後可補做辨識" in s["text"] for s in lines("skip"))
    assert len(fake.sent("stt")) == 2 + 6                    # 5 句失敗，只有前 3 句真的送出去（各 2 次）：後 2 句沒有送
    assert snap["status"]["asr_error"] == down               # 畫面上「辨識錯誤」就是那一句話，沒有類別名稱

    clock.skew += desk_stt.BREAKER_SEC + 1                   # 「先停 30 秒」過去了：下一句會拿來試
    assert hd.wait_until(lambda: len(lines("final")) == 3, 60)
    assert hd.wait_until(lambda: panel.snap()["status"]["asr_error"] == "", 10)      # 辨識成功一句，錯誤就收掉
    assert len(fake.sent("stt")) == 9

    assert hd.wait_until(lambda: len(lines("skip")) == 10, 60)
    assert len(fake.sent("stt")) == 9 + 6
    rec = panel.state.recognizer
    assert rec._open_until is not None and rec.clock() < rec._open_until             # 還在「先停不送」的時候按停止
    snap = panel.stop_meeting()
    assert snap["status"]["asr_error"] == down and len(fake.sent("stt")) == 15
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        statuses = [c["status"] for c in s.llm_calls()]
        assert statuses and all(x == "offline: " + down for x in statuses), statuses
        assert not s.items()
    finally:
        s.close()
    assert snap["status"]["offline"] is True

    # 模型服務回來了，但有幾次說「太頻繁」（429，要等 0.05 秒）
    todo = panel.http.get("/api/unfinished").json()
    assert [(u["id"], u["ended"]) for u in todo] == [(mid, True)] and todo[0]["todo_chunks"] > 0
    recovered = [f"補做的第 {i + 1} 句，內容是當時沒有辨識到的那一段討論。" for i in range(10)]
    script = []
    for i, text in enumerate(recovered):
        if i in (0, 3, 4):
            script.append(fake.rate_limit(0.05))
        script.append(fake.stt_ok(text))
    fake.on_stt(*script)
    fake.on_chat(w.brain.step)
    n_chat, n_said = len(fake.sent("chat")), len(panel.said())
    r = panel.post("/api/recover", {"meeting_id": mid})
    assert r.status_code == 200, r.text
    assert hd.wait_until(lambda: panel.state.recovering is None and panel.http.get("/api/unfinished").json() == [], 90)
    assert hd.wait_until(lambda: any("補做完成" in x for x in panel.said()[n_said:]), 30)
    said = panel.said()[n_said:]
    assert said[0] == server_mod.RECOVER_SENDS.format(mid=mid, host="127.0.0.1")     # 先講清楚錄音會送到哪裡
    assert len(fake.sent("stt")) == 15 + 10 + 3              # 按一次就全部補完；429 的那 3 次等一下再送
    assert rec._open_until is None

    assert panel.post("/api/open", {"meeting_id": mid}).status_code == 200
    snap = panel.snap()
    got = [s["text"] for s in snap["segments"] if s["kind"] == "recovered"]
    assert got == recovered, got
    # 當時「辨識失敗」的每一段，現在都有補出來的句子蓋到
    missed = [s for s in snap["segments"] if s["kind"] == "skip"]
    filled = [s for s in snap["segments"] if s["kind"] == "recovered"]
    assert len(missed) == 10
    assert all(any(f["t_start"] < m["t_end"] and m["t_start"] < f["t_end"] for f in filled) for m in missed)
    # 補完接著補分析：送到同一個地方（這場會議開會時記的那個位址）
    after = fake.sent("chat")[n_chat:]
    assert after and "items" in {schema_name(r) for r in after}
    assert fake.saw_key()
    assert any("逐字稿送到 127.0.0.1" in x for x in said), said
    assert [i for i in snap["items"] if i["text"] in ASKS]
    assert json.loads(w.meta(mid)["dest"])["origin"] == fake.origin == w.gw.origin
    assert not any("Claude" in x or "$" in x for x in said)


# ---- Scenario 2b：分析很慢，逐字稿照樣出來 ----
def test_slow_chat_does_not_hold_up_the_transcript(world, caplog):
    caplog.set_level(logging.INFO, logger="meeting_tool.desk.gateway")
    hold = 3.0
    w = world()
    fake = w.fake
    sentences = [S_NORMAL, *S_MORE[:5]]
    fake.on_stt(*stt_script(fake, *sentences))
    fake.on_chat(lambda request: fake.slow(w.brain.step(request), hold))            # 每個對話請求都拖 3 秒才回
    panel = w.open(sentences=6)
    t0 = time.monotonic()
    mid = panel.start(analysis="company", title="慢的分析")
    for q in ("第一個問題是什麼時候上線？", "第二個問題是誰負責？", "第三個問題是要花多少錢？"):
        r = panel.post("/api/ask", {"text": q})
        assert r.status_code == 200, r.text
    assert hd.wait_until(lambda: len(panel.finals()) == 6, 60)
    took = time.monotonic() - t0
    assert [s["text"] for s in panel.finals()] == sentences                          # 每一句都辨識出來了
    assert fake.active["chat"] >= 1 or took > hold                                   # 這時候對話請求還被拖著
    snap = panel.stop_meeting(120)
    assert not [s for s in snap["segments"] if s["kind"] == "skip"] and snap["status"]["asr_error"] == ""
    assert len(fake.sent("stt")) == 6                                                # 沒有一句重送（沒有逾時）
    speech_ms = [int(x) for x in re.findall(r"/audio/transcriptions 200 (\d+) ms", caplog.text)]
    assert len(speech_ms) == 6 and max(speech_ms) < hold * 1000 / 2                  # 辨識沒有排在對話後面等
    assert not re.findall(r"/audio/transcriptions (?!200)", caplog.text)
    assert len(fake.sent("chat")) >= 4 and fake.max_active["chat"] >= 2              # 三個問題加上分析，同時在等
    answered = [q for q in snap["questions"] if q.get("answer") == ANSWER]
    assert len(answered) == 3
    assert w.meta(mid)["llm"] == hd.CHAT_MODEL


# ---- Scenario 2c：模型名稱背後其實是 Claude ----
def _transcript_only_meeting(panel: Panel, fake: FakeGateway, sentences: list[str]) -> int:
    fake.on_stt(*stt_script(fake, *sentences))
    mid = panel.start(analysis="none", title="只有逐字稿")
    assert hd.wait_until(lambda: len(panel.finals()) == len(sentences), 60)
    panel.stop_meeting()
    return mid


def test_claude_behind_the_name_found_at_start_up(world):
    w = world()
    fake = w.fake
    fake.on_stt(fake.stt_ok(""))
    fake.on_chat(fake.chat_ok({"items": [], "terms": [], "lookups": []}, model="claude-3"))
    health = desk_app.health(w.cfg, w.gw, w.parts)                                   # 啟動時的檢查
    assert [(label, ok) for label, ok, _ in health] == [
        ("公司的模型服務", True), (f"語音辨識（{hd.STT_MODEL}）", True), (f"分析（{hd.CHAT_MODEL}）", False)]
    assert health[2][2] == shared.CLAUDE_REPLY and w.parts.latch.tripped
    panel = w.open(sentences=len(LONG_TALK))

    r = panel.post("/api/live/start", {"sources": ["sys"], "analysis": "company"})
    assert r.status_code == 400 and shared.CLAUDE_STOPPED in r.json()["detail"]      # 已經停用：這次沒有送出
    assert r.json()["detail"] == server_mod.DESK_NO_MODEL.format(e=shared.CLAUDE_STOPPED)
    assert shared.CLAUDE_SAID not in r.json()["detail"]
    assert panel.snap()["status"] is None                                            # 會議沒有開始

    mid = _transcript_only_meeting(panel, fake, LONG_TALK)                           # 逐字稿照樣可以用
    est = panel.http.get(f"/api/meetings/{mid}/summary/estimate").json()
    r = panel.post(f"/api/meetings/{mid}/summary", {"content_hash": est["content_hash"], "host": est["host"],
                                                    "model": est["model"], "consent": True})
    assert r.status_code == 400 and shared.CLAUDE_STOPPED in r.json()["detail"]
    assert panel.snap()["summary_job"] is None

    chats = fake.sent("chat")                                                        # 從頭到尾只有檢查的那一個請求
    assert len(chats) == 1
    assert [(m["role"], m["content"]) for m in chats[0]["json"]["messages"]][-1] == ("user", desk_chat.PROBE_USER)
    system = [m["content"] for m in chats[0]["json"]["messages"] if m["role"] == "system"]
    assert len(system) == 1 and system[0].startswith(desk_chat.PROBE_SYSTEM)
    assert S_NORMAL not in json.dumps([r["json"] for r in chats], ensure_ascii=False)   # 沒有任何會議內容送給那個模型


def test_claude_behind_the_name_found_during_a_summary(world):
    w = world()
    fake = w.fake
    turned = {"claude": False}

    def model_service(request: dict) -> dict:
        """平常是 Qwen；從第一次會後摘要開始，同一個名稱背後換成了 Claude。"""
        if schema_name(request) == "summary":
            turned["claude"] = True
        step = w.brain.step(request)
        if turned["claude"] and "chat" in step:
            step = {"chat": {**step["chat"], "model": "claude-3"}}
        return step
    fake.on_stt(*stt_script(fake, *LONG_TALK))
    fake.on_chat(model_service)
    panel = w.open(sentences=len(LONG_TALK))

    mid = panel.start(analysis="company", title="第一場")
    assert hd.wait_until(lambda: len(panel.finals()) == len(LONG_TALK), 60)
    snap = panel.stop_meeting()
    assert snap["items"] and not w.parts.latch.tripped                               # 開會時一切正常

    est = panel.http.get(f"/api/meetings/{mid}/summary/estimate").json()
    seen = {"content_hash": est["content_hash"], "host": est["host"], "model": est["model"], "consent": True}
    r = panel.post(f"/api/meetings/{mid}/summary", seen)
    assert r.status_code == 202, r.text
    assert hd.wait_until(lambda: panel.snap()["summary_job"] is None, 60)
    assert w.parts.latch.tripped
    summary = panel.snap()["summary"]                                                # 那份回覆沒有存下來、沒有顯示
    assert summary["data"] is None and summary["last_error"]["status"] == "bad_output: " + shared.CLAUDE_REPLY
    with closing(sqlite3.connect(st.meeting_db(mid))) as con:
        rows = con.execute("SELECT status, output FROM summary_calls").fetchall()
    assert len(rows) == 1 and rows[0][0] != "ok" and not rows[0][1]
    said = json.dumps(shared.CLAUDE_REPLY, ensure_ascii=False)[1:-1]               # 推送的是 JSON：句子裡的反斜線寫成兩個
    assert said in "\n".join(panel.pushed)                                         # 面板收到的是那一句話
    assert SUMMARY["overview"][0]["text"] not in "\n".join(panel.pushed)

    n = len(fake.sent("chat"))
    est = panel.http.get(f"/api/meetings/{mid}/summary/estimate").json()             # 再按一次摘要
    r = panel.post(f"/api/meetings/{mid}/summary", {**seen, "content_hash": est["content_hash"]})
    assert r.status_code == 400 and shared.CLAUDE_STOPPED in r.json()["detail"]
    r = panel.post("/api/live/start", {"sources": ["sys"], "analysis": "company"})   # 新的一場、要分析
    assert r.status_code == 400 and shared.CLAUDE_STOPPED in r.json()["detail"]
    assert len(fake.sent("chat")) == n                                               # 都沒有再送任何東西給那個模型

    mid2 = _transcript_only_meeting(panel, fake, [f"第二場的第 {i + 1} 句，只做逐字稿，內容照樣辨識。" for i in range(len(LONG_TALK))])
    assert mid2 != mid and len(fake.sent("chat")) == n                               # 逐字稿照常，分析一個字都沒送
    assert w.meta(mid2)["llm"] == "none" and "dest" not in w.meta(mid2)


def test_claude_behind_only_the_summary_model_is_found_at_start_up(world):
    """分析用的名稱背後是 Qwen，只有「會後摘要用的模型」那個名稱背後是 Claude：啟動時用固定的測試內容就要發現，
    不能等到第一次按「產生摘要」、整場逐字稿送出去之後才知道。"""
    w = world()
    fake = w.fake
    fake.on_stt(fake.stt_ok(""))

    def model_service(request: dict) -> dict:
        step = w.brain.step(request)
        if request["json"]["model"] == SUMMARY_MODEL and "chat" in step:
            step = {"chat": {**step["chat"], "model": "claude-3"}}
        return step
    fake.on_chat(model_service)
    health = desk_app.health(w.cfg, w.gw, w.parts)                                   # 啟動時的檢查
    # 分析的模型本身沒有問題，照實寫可以用；出事的是會後摘要的那個名稱，寫在它自己的那一行，並說清楚要換哪一個
    assert [(label, ok) for label, ok, _ in health] == [
        ("公司的模型服務", True), (f"語音辨識（{hd.STT_MODEL}）", True), (f"分析（{hd.CHAT_MODEL}）", True),
        (f"會後摘要（{SUMMARY_MODEL}）", False)]
    assert health[3][2] == desk_app.SUMMARY_CLAUDE and w.parts.latch.tripped
    assert "chat.summary_model" in health[3][2] and "分析用的模型也一起停了" in health[3][2]
    panel = w.open(sentences=len(LONG_TALK))
    r = panel.post("/api/live/start", {"sources": ["sys"], "analysis": "company"})   # 分析也一起停了
    assert r.status_code == 400 and shared.CLAUDE_STOPPED in r.json()["detail"]
    mid = _transcript_only_meeting(panel, fake, LONG_TALK)
    est = panel.http.get(f"/api/meetings/{mid}/summary/estimate").json()
    r = panel.post(f"/api/meetings/{mid}/summary", {"content_hash": est["content_hash"], "host": est["host"],
                                                    "model": est["model"], "consent": True})
    assert r.status_code == 400 and shared.CLAUDE_STOPPED in r.json()["detail"]
    chats = fake.sent("chat")                                                        # 從頭到尾只有檢查的那兩個請求
    assert [r["json"]["model"] for r in chats] == [hd.CHAT_MODEL, SUMMARY_MODEL]
    for r in chats:
        assert not r["json"].get("stream")
        assert [(m["role"], m["content"]) for m in r["json"]["messages"]][-1] == ("user", desk_chat.PROBE_USER)
    assert S_NORMAL not in json.dumps([r["json"] for r in chats], ensure_ascii=False)   # 沒有任何會議內容送給那個模型


def test_claude_behind_the_name_found_during_a_meeting(world):
    """會議開到一半，同一個名稱背後換成了 Claude：之後不再送，面板馬上收到一則提醒，匯出的「資料去向」照實寫。"""
    w = world()
    fake = w.fake
    rounds = {"items": 0}

    def model_service(request: dict) -> dict:
        step = w.brain.step(request)
        if schema_name(request) == "items":
            rounds["items"] += 1
            if rounds["items"] >= 2 and "chat" in step:
                step = {"chat": {**step["chat"], "model": "claude-3"}}
        return step
    fake.on_stt(*stt_script(fake, *LONG_TALK[:9]))
    fake.on_chat(model_service)
    panel = w.open(sentences=9)
    mid = panel.start(analysis="company", title="開到一半")
    assert hd.wait_until(lambda: w.parts.latch.tripped, 90)
    time.sleep(1.0)                                                                  # 扳下來之前已經在路上的請求先到齊
    n = len(fake.sent("chat"))
    assert hd.wait_until(lambda: len(panel.finals()) == 9, 90)                       # 逐字稿照常
    panel.stop_meeting(120)
    assert len(fake.sent("chat")) == n                                               # 之後沒有再送任何東西給那個模型
    assert panel.said().count(shared.CLAUDE_REPLY) == 1                              # 提醒一則，不是每一輪都跳
    line = next(x for x in panel.export(mid, transcript=0, items=1).splitlines() if x.startswith("- 資料去向："))
    assert f"逐字稿送到 127.0.0.1（{hd.CHAT_MODEL} 分析與翻譯）" in line
    assert line.endswith("；公司的模型服務有一次回報是 Claude 回答的（那一次送出去的內容已經交給 Claude）；"
                         "程式當時就停用這個模型，到那次關掉程式為止沒有再送給它")
    assert "之後就沒有再送" not in line                # 「停用」只到關掉程式為止，不能寫成永遠


# ---- Scenario 2c″：專有名詞實際有沒有跟著語音送出去 ----
def _terms_line(panel: Panel, mid: int) -> str:
    return next(x for x in panel.export(mid, transcript=0, items=0).splitlines() if x.startswith("- 資料去向："))


def test_terms_the_gateway_does_not_take_are_never_said_to_be_sent(world):
    """設定（或啟動檢查）已經知道公司的語音辨識不收 prompt：專有名詞一次都沒有送出去，面板、紀錄、匯出都照實寫。"""
    w = world(chat=None, stt={"send_prompt": False})
    fake = w.fake
    fake.on_stt(*stt_script(fake, *S_MORE[:4]))
    panel = w.open(sentences=4)
    assert panel.http.get("/api/key").json()["stt_terms"] is False                   # 面板「專有名詞」的說明照這個寫
    mid = panel.start(analysis="none", terms=["Zyxwvutq"], title="名詞不送")
    assert hd.wait_until(lambda: len(panel.finals()) == 4, 60)
    assert panel.snap()["status"]["terms_sent"] is False
    panel.stop_meeting()
    sent = fake.sent("stt")
    assert len(sent) == 4 and "Zyxwvutq" not in json.dumps([r["fields"] for r in sent], ensure_ascii=False)
    assert panel.said().count(desk_stt.TERMS_NOT_SENT) == 1
    assert w.meta(mid)["hotwords_sent"] == "0" and panel.snap()["status"]["terms_sent"] is False
    line = _terms_line(panel, mid)
    assert "辨識），會前列的專有名詞沒有送去（公司的語音辨識不接受），" in line and "一起送去" not in line


def test_terms_refused_in_the_middle_of_a_meeting_are_reported_once(world):
    """開會中公司的語音辨識才開始不收 prompt：之前的句子帶著專有名詞送出去過，之後不帶。說一聲，紀錄寫「一部分」。"""
    w = world(chat=None)
    fake = w.fake
    texts, done = S_MORE[:5], {"n": 0}

    def service(request: dict) -> dict:
        if done["n"] >= 2 and "prompt" in request["fields"]:
            return fake.error(400, "Unknown parameter: 'prompt'")
        done["n"] += 1
        return fake.stt_ok(texts[done["n"] - 1])
    fake.on_stt(service)
    panel = w.open(sentences=5)
    assert panel.http.get("/api/key").json()["stt_terms"] is True
    mid = panel.start(analysis="none", terms=["Zyxwvutq"], title="名詞送到一半")
    assert hd.wait_until(lambda: len(panel.finals()) == 5, 60)
    assert [s["text"] for s in panel.finals()] == texts                              # 被拒絕的那一句馬上改送法再送，沒有漏
    panel.stop_meeting()
    carried = ["Zyxwvutq" in r["fields"].get("prompt", "") for r in fake.sent("stt")]
    assert carried == [True, True, True, False, False, False]
    assert panel.said().count(desk_stt.TERMS_DROPPED) == 1 and desk_stt.TERMS_NOT_SENT not in panel.said()
    assert w.meta(mid)["hotwords_sent"] == "part"
    assert "辨識），會前列的專有名詞只跟著一部分的句子送去（公司的語音辨識不接受），" in _terms_line(panel, mid)
    assert panel.http.get("/api/key").json()["stt_terms"] is False                   # 下一場的說明跟著變


def test_terms_the_gateway_takes_are_said_to_be_sent(world):
    w = world(chat=None)
    fake = w.fake
    fake.on_stt(*stt_script(fake, *S_MORE[:3]))
    panel = w.open(sentences=3)
    mid = panel.start(analysis="none", terms=["Zyxwvutq"], title="名詞有送")
    assert hd.wait_until(lambda: len(panel.finals()) == 3, 60)
    assert panel.snap()["status"]["terms_sent"] is True
    panel.stop_meeting()
    assert all("Zyxwvutq" in r["fields"]["prompt"] for r in fake.sent("stt")) and len(fake.sent("stt")) == 3
    assert w.meta(mid)["hotwords_sent"] == "1" and "，會前列的專有名詞也一起送去，" in _terms_line(panel, mid)
    assert not [x for x in panel.said() if "專有名詞" in x]


# ---- Scenario 2c‴：有人正在說話的時候按暫停 ----
def test_pause_while_people_are_talking_sends_nothing_until_resumed(world):
    """暫停的時候聲音檔還在播（還有人在說話）：暫停期間一句都不送去辨識，按繼續之後才又開始送。"""
    w = world(chat=None)
    fake = w.fake
    count = {"n": 0}

    def service(request: dict) -> dict:
        count["n"] += 1
        return fake.stt_ok(f"第 {count['n']} 句，這一句是暫停的測試用的，內容不重要。")
    fake.on_stt(service)
    panel = w.open(sentences=14, speed=2.0)                                          # 會議時間是真的時間的兩倍：一句 2.5 秒
    panel.start(analysis="none", title="說到一半暫停")
    assert hd.wait_until(lambda: len(panel.finals()) >= 2, 60)
    assert panel.post("/api/live/pause").status_code == 200
    assert hd.wait_until(lambda: panel.snap()["status"].get("paused") is True, 10)
    time.sleep(1.5)                                                                  # 按下去時已經切好的那一句先辨識完
    sent, shown = len(fake.sent("stt")), len(panel.finals())
    time.sleep(7.0)                                                                  # 聲音檔又播了 14 秒，大約兩句話
    assert len(fake.sent("stt")) == sent and len(panel.finals()) == shown            # 暫停中：什麼都沒有送出去
    assert panel.snap()["status"].get("paused") is True
    assert panel.post("/api/live/resume").status_code == 200
    assert hd.wait_until(lambda: len(fake.sent("stt")) > sent, 30)                   # 繼續之後才又開始送
    assert hd.wait_until(lambda: len(panel.finals()) > shown, 30)
    panel.stop_meeting(60)


# ---- Scenario 2d：設定精靈配上真的檢查 ----
def test_wizard_with_the_real_probes_remembers_what_the_gateway_accepts(tmp_path, monkeypatch):
    with FakeGateway() as fake:
        vault = hd.use_vault(monkeypatch)
        brain = Brain(fake)
        fake.on_stt(fake.reject("prompt"), fake.stt_ok(""))                          # 語音辨識不收 prompt
        fake.on_chat(fake.reject_if(                                                 # 格式裡有 enum 就不收 json_schema
            lambda r: contains(r, "json_schema") and '"enum"' in json.dumps(r["json"]["response_format"]),
            message="Invalid request: json_schema with enum is not supported"), brain.step)
        target = tmp_path / "pc" / "meeting_tool_desk" / "desk.json"
        answers, said = [fake.base_url, "y", "", "", "", ""], []

        def ask(prompt=""):
            assert answers, f"精靈多問了一題：{prompt}\n" + "\n".join(said[-12:])
            return answers.pop(0)
        cfg = desk_setup.run(ask=ask, ask_secret=lambda prompt="": hd.TEST_KEY, out=lambda line="": said.append(str(line)),
                             home_key=hd.no_home_key, path=target)
        saved = json.loads(target.read_text(encoding="utf-8"))
        assert saved["stt"]["send_prompt"] is False and saved["chat"]["json_mode"] == "json_object"
        assert saved["stt"]["response_format"] == "verbose_json" and saved["stt"]["send_language"] is True
        assert cfg == desk_config.load(target) and not answers
        assert vault.data == {(desk_secret.SERVICE, fake.origin): hd.TEST_KEY}
        assert hd.TEST_KEY not in target.read_text(encoding="utf-8") + "\n".join(said)
        assert fake.saw_key() and fake.key_outside_header() == []

        # 存下來的設定下次啟動直接可以用：檢查全部通過，而且不用再改送法（主控台不會再出現那行警告）
        monkeypatch.setenv(desk_config.ENV, str(target))
        gw = desk_gateway.from_config(cfg, desk_secret.load(cfg.origin))
        try:
            fake.clear()
            parts = desk_app.parts(cfg)
            health = desk_app.health(cfg, gw, parts, full=True)
            assert [ok for _, ok, _ in health] == [True, True, True] and health.stepped is False
            assert not [r for r in fake.sent("stt") if contains(r, "prompt")]
            assert not [r for r in fake.sent("chat") if contains(r, "json_schema")]
            assert len(fake.sent("stt")) == 1 and len(fake.sent("chat")) == 2       # 一次就過，沒有被拒絕再重送
        finally:
            gw.close()


# ---- Scenario 3：只做逐字稿 ----
def test_transcript_only_without_a_chat_model(world):
    w = world(chat=None)
    fake = w.fake
    assert w.cfg.chat is None and w.parts.chat_dialect is None
    panel = w.open(sentences=6)
    snap = panel.snap()
    assert snap["desk"]["chat_model"] in ("", None) and snap["key"]["desk"] is True
    r = panel.post("/api/live/start", {"sources": ["sys"], "analysis": "company"})   # 沒有設定分析的模型：要分析就拒絕
    assert r.status_code == 400 and server_mod.DESK_NO_CHAT in r.json()["detail"]
    sentences = [S_NORMAL, S_SIMPLIFIED, *S_MORE[:4]]
    mid = _transcript_only_meeting(panel, fake, sentences)
    assert [s["text"] for s in panel.finals()] == [S_NORMAL, S_TRADITIONAL, *S_MORE[:4]]
    assert panel.post("/api/ask", {"text": "可以問問題嗎？"}).status_code in (400, 409)
    assert fake.sent("chat") == [] and set(fake.paths()) == {"/v1/audio/transcriptions"}   # 沒有任何對話請求
    assert fake.saw_key()
    text = panel.export(mid, transcript=1, items=1)
    assert "沒有分析" in text and "127.0.0.1" in text and S_TRADITIONAL in text
    for word in ("Claude", "Anthropic", "不連網", "$"):
        assert word not in text, word
    meta = w.meta(mid)
    assert meta["llm"] == "none" and "dest" not in meta
    assert json.loads(meta["asr_dest"]) == {"provider": "gateway", "host": "127.0.0.1", "model": hd.STT_MODEL,
                                            "origin": fake.origin}
    est = panel.http.get(f"/api/meetings/{mid}/summary/estimate").json()             # 會後摘要也要分析的模型
    assert est["reason"] and est["reason"] in (server_mod.DESK_NO_CHAT, est["reason"])
