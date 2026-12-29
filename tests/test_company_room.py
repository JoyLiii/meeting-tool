"""公司模式：會議電腦的瀏覽器從本機連接埠收音（開始、上傳、確認、查狀態、暫停／繼續、中斷、結束、匯出、補傳），
頁面和三個 .js 檔的標頭，通道的連接埠（tunnel_port）和伺服器的不一樣時的 Host／來源，本機面板的 ping 和狀態合併。

不開真的連接埠（TestClient）；假的收音頁面（helpers/fake_phone.py 的 FakePhone，協定和手機一樣）照協定打包紀錄，
經過真的 /api/room/upload 交給真的 RoomStream、RoomSet、LiveASR、切句器和暫存音檔。辨識是假的、kernel32 是假的，
會議時間（Clock）和請求開始的時間（Mono）由測試決定。不碰真的麥克風、辨識模型、Claude、認證管理員。
"""
import hashlib
import json
import re
import threading
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from helpers.company import PORT, TOKEN, make_cfg
from helpers.fake_phone import FakePhone, tone
from meeting_tool import room as rm
from meeting_tool import server as server_mod
from meeting_tool import server_config as sc
from meeting_tool import store as st
from meeting_tool.capture import SR
from meeting_tool.server import (CSP, CSP_COMPANY, INDEX, PC_FILES, REMOTE_FILES, company_index, company_text, create_app)
from test_live import FakeRecognizer, data_dir, seg_factory  # noqa: F401
from test_power import ON, FakeKernel32
from test_room_core import chunks_of, pcm_of, wait_until
from test_room_server import SPEECH, Clock, Mono, meta

H = {"X-Token": TOKEN}
TUNNEL = PORT + 7     # 通道在會議電腦上用的連接埠（和伺服器的不一樣）
OTHER = PORT + 9      # 兩個都不是
EXPECTED_CSP = ("default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; img-src blob:; "
                "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
DEST_LINE = "開會時只送到公司的伺服器（在伺服器上辨識，沒有分析，沒有送到公司以外）"
STUB_KEY = {"configured": False, "source": None, "host": "", "company": True}


class C:
    """公司模式的伺服器。c 是會議電腦的瀏覽器（Host 是 localhost:{tunnel_port 或 port}）；sent 是真的推送給面板的訊息
    （已經換成公司版用字的），texts 是伺服器回過的每一個回應內容。"""

    def __init__(self, tmp_path, *, port=PORT, tunnel=None, recorder=None, **kw):
        self.clock, self.mono, self.k = Clock(), Mono(), FakeKernel32()
        over = {**({"tunnel_port": tunnel} if tunnel else {}), **({"recorder": recorder} if recorder else {})}
        self.cfg = make_cfg(tmp_path, port, **over)
        opts = {"recognizer_factory": lambda lang: FakeRecognizer(), "clock_factory": lambda: self.clock,
                "live_kw": {"segmenter_factory": seg_factory, "sync_sec": 0.0}, "kernel32": self.k, "mono": self.mono, **kw}
        self.app = create_app(port, TOKEN, company=self.cfg, **opts)   # 收音裝置、Claude、金鑰、畫面：用公司版自己的預設值
        self.state = self.app.state.app
        self.base = f"http://localhost:{self.cfg.public_port}"
        self.c = TestClient(self.app, base_url=self.base)
        self.h = {**H, "origin": self.base}
        self.sent: list[dict] = []
        self.texts: list[str] = []
        real = self.state._fanout
        self.state._fanout = lambda kind, data: (self.sent.append(json.loads(data)), real(kind, data))[-1]

    def __enter__(self):
        self.c.__enter__()
        return self

    def __exit__(self, *exc):
        return self.c.__exit__(*exc)

    def keep(self, r):
        self.texts.append(r.text)
        return r

    def get(self, path, **headers):
        return self.keep(self.c.get(path, headers={**self.h, **headers}))

    def post(self, path, **body):
        return self.keep(self.c.post(path, json=body, headers=self.h))

    def start(self, tab, *, label="", agc=True, **body):
        """和頁面送的一樣：只做逐字稿，名稱是空的。"""
        room = {"stream_id": tab.stream_id, "label": label, "agc": agc, "codec": 0}
        return self.post("/api/live/start", **{"title": "週會", "language": "zh", "glossary": None, "analysis": "none",
                                               "pins": [], "project": None, "screen_send": False, "terms": [],
                                               "sources": ["room"], "room": room, **body})

    def up(self, tab, body=None, *, limit=60):
        if body is None:
            _, body = tab.take(limit=limit)
        r = self.keep(self.c.post("/api/room/upload", content=body, headers={
            **self.h, "x-stream": tab.stream_id, "content-type": "application/octet-stream"}))
        if r.status_code in (200, 409, 429):
            tab._handle(r.json())
        return r

    def flush(self, tab):
        while any(x.seq >= tab.send_from for x in tab.recs):
            r = self.up(tab)
            assert r.status_code == 200, r.text

    def settle(self, tab, rs):
        assert wait_until(lambda: rs.durable_seq == tab.seq - 1), (rs.durable_seq, tab.seq)
        assert self.up(tab, b"").json()["durable_seq"] == tab.seq - 1

    def room_state(self, tab):
        return self.get("/api/room/state", **{"x-stream": tab.stream_id})

    def snapshot(self):
        return self.get("/api/snapshot").json()

    def ended(self, thread, sec=30):
        return wait_until(lambda: not thread.is_alive(), sec)

    def server_text(self) -> str:
        """伺服器寫過的所有東西：回應、推送的訊息。"""
        return "\n".join(self.texts) + "\n" + json.dumps(self.sent, ensure_ascii=False)


def no_home_words(text: str, what="", also=()):
    """伺服器寫的東西裡沒有「手機」「電腦」（公司版說的是收音的分頁、伺服器）。"""
    for word in ("手機", "電腦", "平板", "iPad", "iPhone", "Tailscale", *also):
        at = text.find(word)
        assert at < 0, (what, word, text[max(0, at - 60):at + 60])


def table(mid, what):
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        return getattr(s, what)()
    finally:
        s.close()


# ---- 從頭到尾：開始 → 上傳 → 確認 → 查狀態 → 暫停／繼續 → 中斷 → ★ → 結束 → 匯出 ----
def test_browser_recorded_meeting_from_start_to_export(tmp_path):
    with C(tmp_path) as m:
        tab = FakePhone()
        r = m.start(tab)
        assert r.status_code == 200, r.text
        mid = r.json()["meeting_id"]
        assert r.json() == {"meeting_id": mid, "t0": 0.0, "s_now": 0}
        assert m.start(tab).json()["meeting_id"] == mid            # 同一個串流重送：同一場
        b, rs, th = m.state.built, m.state.rooms.find(tab.stream_id), m.state.thread
        assert rs.kind == "browser" and m.state.rooms.find(tab.stream_id) is rs
        # 開會中的狀態：瀏覽器收音、不分析、不送出
        assert wait_until(lambda: "devices" in m.snapshot()["status"])   # 狀態由收音的工作執行緒定時更新
        status = m.snapshot()["status"]
        assert status["devices"] == {"room": "瀏覽器收音"} and status["llm"] == "none" and status["sends_data"] is False
        assert status["remote"]["state"] == "live" and status["remote"]["pending_cmd"] is None
        assert set(status["remote"]) == {   # 和手機收音一樣的欄位（面板照樣用）
            "state", "label", "link", "last_rx_ago", "behind_sec", "phone_unsent_sec", "phone_state", "device", "level_db",
            "wake_lock", "idb_ok", "gaps", "gap_sec", "zero_filled_sec", "dup_records", "uploaded_mb", "pending_cmd",
            "acks_frozen", "capture"}
        assert m.snapshot()["remote"] == {"enabled": False} and m.snapshot()["key"] == STUB_KEY
        # 說話 12 秒：上傳、確認（寫進硬碟才確認）、查狀態
        pcm1 = pcm_of(SPEECH)
        tab.audio(pcm1)
        m.clock.t = 13.0
        m.flush(tab)
        m.settle(tab, rs)
        r = m.up(tab, b"")
        assert r.status_code == 200 and set(r.json()) == {"durable_seq", "next_seq", "need_from", "state", "cmd", "s_now", "t0"}
        assert r.json()["state"] == "live" and r.json()["cmd"] is None and r.json()["durable_seq"] == tab.seq - 1
        r = m.room_state(tab)
        assert r.status_code == 200 and r.json() == {"current": True, "meeting_id": mid, "t0": 0.0, "s_now": 13 * SR,
                                                     "durable_seq": tab.seq - 1, "next_seq": tab.seq, "state": "live"}
        assert wait_until(lambda: any(s["kind"] == "final" for s in m.snapshot()["segments"]))
        # 面板按暫停：轉給收音的分頁，等它回報
        r = m.post("/api/live/pause", meeting_id=mid)
        assert r.status_code == 200 and r.json() == {"forwarded": True, "cmd": {"id": "c1", "kind": "pause"}}
        pending = m.snapshot()["status"]["remote"]["pending_cmd"]
        assert (pending["id"], pending["text"]) == ("c1", "等收音的分頁暫停")
        assert m.up(tab, b"").json()["cmd"] == {"id": "c1", "kind": "pause"}
        tab.status({"cmd_ack": ["c1"], "state": "paused"})
        tab.pause()
        m.flush(tab)
        assert wait_until(lambda: rs.cmd_state("c1") == "done")
        assert b.runner.asr.paused_at == 12.0
        assert m.up(tab, b"").json()["state"] == "paused"
        # 面板按繼續
        r = m.post("/api/live/resume", meeting_id=mid)
        assert r.status_code == 200 and r.json()["cmd"] == {"id": "c2", "kind": "resume"}
        assert m.snapshot()["status"]["remote"]["pending_cmd"]["text"] == "等收音的分頁繼續收音"
        tab.status({"cmd_ack": ["c2"]})
        tab.resume(15 * SR)
        pcm2 = pcm_of([(0.5, False), (2.0, True), (0.5, False)], seed=1)   # 15–18 秒
        tab.audio(pcm2)
        m.clock.t = 19.0
        m.flush(tab)
        assert wait_until(lambda: rs.cmd_state("c2") == "done") and b.runner.asr.paused_at is None
        # 分頁被蓋住，收音中斷 22 秒（原因 1），之後接著錄；★；結束
        tab.interrupt(40 * SR, 1)
        pcm3 = pcm_of([(0.5, False), (2.0, True), (1.0, False)], seed=2)   # 40–43.5 秒
        tab.audio(pcm3)
        tab.mark("重點在這裡", s=41 * SR)
        m.clock.t = 44.0
        m.flush(tab)
        m.settle(tab, rs)
        r = m.post("/api/mark", note="面板按的", meeting_id=mid)
        assert r.status_code == 200, r.text
        end = tab.end()
        m.flush(tab)
        assert m.ended(th), "收音的分頁送了「結束」，會議要自己結束"
        assert not m.state.live_running()
        # 寫進去的就是分頁送的
        cs = chunks_of(b)
        assert b"".join(x.tobytes() for _, x in cs) == pcm1.tobytes() + pcm2.tobytes() + pcm3.tobytes()
        assert [(c["t_start"], c["t_end"]) for c, _ in cs] == [(0.0, 12.0), (15.0, 18.0), (40.0, 43.5)]
        segs = b.store.segments()
        marks = [(s["t_start"], s["t_end"], s["cut_reason"], s["text"]) for s in segs if s["kind"] == "pause"]
        assert marks == [(12.0, 15.0, "paused", "〔暫停 3 秒，這段時間沒有收音〕"),
                         (18.0, 40.0, "gap", "〔瀏覽器收音中斷 22 秒（分頁被蓋住或縮到最小），這段沒有錄到〕")]
        assert any(s["kind"] == "final" and s["t_start"] >= 40.0 for s in segs)
        # meta：瀏覽器收音、從本機開始、公司的伺服器、沒有送到哪裡的紀錄
        mt = meta(mid)
        key = hashlib.sha256(tab.stream_id.encode("ascii")).hexdigest()
        assert json.loads(mt["devices"]) == {"room": "瀏覽器收音"}
        assert json.loads(mt["room"]) == {"t0": 0.0, "stream_sha256": key, "stream": key, "label": "", "agc": True,
                                          "codec": 0, "started_remote": False, "recorder": "browser"}
        assert mt["site"] == "company" and mt["llm"] == "none" and "dest" not in mt and "translate" not in mt
        assert tab.stream_id not in json.dumps(mt, ensure_ascii=False) and TOKEN not in json.dumps(mt, ensure_ascii=False)
        assert json.loads(mt["room_acked"])["seq"] == end and "room_pending" not in mt and "ended_at" in mt
        assert m.k.calls[0] == (ON, th.ident)                              # 開會中伺服器不睡（假的 kernel32）
        # 會議結束後：重送照樣回確認；新的紀錄 409（late）
        assert m.up(tab, b"").json()["durable_seq"] == end
        tab.audio(tone(0.5))
        r = m.up(tab)
        assert r.status_code == 409 and r.json()["state"] == "late"
        assert m.room_state(tab).json()["current"] is False
        # 匯出
        r = m.get(f"/api/meetings/{mid}/export?transcript=1&items=0")
        assert r.status_code == 200 and set(r.json()) == {"name", "text"}
        md = r.json()["text"]
        assert "現場（瀏覽器收音）" in md and DEST_LINE in md
        assert "瀏覽器收音中斷（分頁被蓋住或縮到最小），這段沒有錄到〕" in md and "暫停" in md
        assert "重點在這裡" in md and "面板按的" in md
        no_home_words(md, "匯出")
        no_home_words(json.dumps(mt, ensure_ascii=False), "meta")
        no_home_words(json.dumps([s["text"] for s in segs if s["kind"] == "pause"], ensure_ascii=False), "逐字稿裡伺服器寫的那幾行")
        # 會議清單、開啟已結束的會議
        assert [x["id"] for x in m.get("/api/meetings").json()] == [mid]
        assert m.post("/api/open", meeting_id=mid).status_code == 200
        assert m.get("/api/unfinished").json() == []
    # 回應和推送（匯出的那一份另外看過了：它最後那句固定的說明照舊提到 Claude，這一版沒有改它）
    rest = "\n".join(x for x in m.texts if DEST_LINE not in x) + json.dumps(m.sent, ensure_ascii=False)
    no_home_words(m.server_text(), "回應和推送")
    no_home_words(rest, "回應和推送", also=("Claude", "Anthropic"))
    assert TOKEN not in m.server_text() and tab.stream_id not in m.server_text()


# ---- 伺服器寫的句子：沒有「手機」「電腦」----
def test_server_written_sentences_use_company_words(tmp_path):
    with C(tmp_path) as m:
        tab = FakePhone()
        mid = m.start(tab).json()["meeting_id"]
        rs, th = m.state.rooms.find(tab.stream_id), m.state.thread
        tab.audio(tone(1.0))
        m.clock.t = 1.0
        m.flush(tab)
        m.settle(tab, rs)
        # 收音的分頁超過 3 秒沒有請求：暫停要在分頁上按
        m.mono.t += 4
        r = m.post("/api/live/pause", meeting_id=mid)
        assert r.status_code == 409 and r.json() == {"detail": "收音的分頁沒有連線，請在收音的分頁上按"}
        # 停止：分頁超過 10 秒沒有請求，要再確認
        m.mono.t += 7
        r = m.post("/api/stop", meeting_id=mid)
        assert r.status_code == 409 and r.json()["need_force"] is True
        assert r.json()["detail"] == "收音的分頁沒有連線。仍要結束嗎？收音的分頁上還沒送到的錄音之後補傳進這一場"
        # 第二個串流：這場已經在進行
        r = m.start(FakePhone())
        assert r.status_code == 409
        # 別的來源、別的串流：照舊的錯誤碼，句子是公司版的
        r = m.keep(m.c.post("/api/room/upload", content=b"", headers={**m.h, "x-stream": "B" * 22}))
        assert r.status_code == 403
        r = m.keep(m.c.post("/api/room/upload", content=b"", headers=m.h))            # 沒帶 X-Stream
        assert r.status_code in (400, 403)
        r = m.keep(m.c.post("/api/room/upload", content=b"\x01" * 40, headers={**m.h, "x-stream": tab.stream_id}))
        assert r.status_code == 400                                                    # 不是照協定的紀錄
        # 分頁回來了：按停止 → 轉給分頁；分頁一直沒送完 → 再按要確認
        m.up(tab, b"")
        r = m.post("/api/stop", meeting_id=mid)
        assert r.status_code == 200 and r.json() == {"ok": True, "forwarded": True}
        assert m.snapshot()["status"]["remote"]["pending_cmd"]["text"] in ("等收音的分頁送完錄音", "收音的分頁正在送完剩下的錄音")
        m.mono.t += 11
        r = m.post("/api/stop", meeting_id=mid, force=True)
        assert r.status_code == 200, r.text
        assert m.ended(th)
        pend = json.loads(meta(mid)["room_pending"])
        assert set(pend) == {"since", "durable_seq", "next_seq"}
        todo = m.get("/api/unfinished").json()
        r = m.post("/api/room/abandon", meeting_id=mid)
        assert r.status_code == 200, r.text
        assert "room_pending" not in meta(mid)
        snap = m.snapshot()
        no_home_words(json.dumps({k: snap[k] for k in ("status", "after", "meta") if k in snap}, ensure_ascii=False), "snapshot")
        no_home_words(json.dumps(todo, ensure_ascii=False), "沒有正常結束的會議")
    notices = [x.get("message", "") for x in m.sent if x["type"] in ("notice", "error", "warning")]
    assert notices, "這個流程至少有一則通知"
    no_home_words(m.server_text(), "回應和推送")


def test_company_text_replacements_in_order():
    for home, company in [
            ("手機／平板暫時不能連", "收音的分頁暫時不能連"), ("手機或平板", "收音的分頁"), ("手機、平板", "收音的分頁"),
            ("請重新整理這支手機的頁面", "請重新整理收音的分頁的頁面"), ("手機收音處理失敗", "瀏覽器收音處理失敗"),
            ("手機沒有連線，請在手機上按", "收音的分頁沒有連線，請在收音的分頁上按"),
            ("這台電腦的麥克風", "伺服器的麥克風"), ("電腦暫時讀不到先前的會議資料", "伺服器暫時讀不到先前的會議資料"),
            ("沒有這場會議", "沒有這場會議")]:
        assert company_text(home) == company
    for name in dir(server_mod):   # server.py 裡每一句常數：換過之後都沒有「手機」「電腦」
        value = getattr(server_mod, name)
        if name.isupper() and isinstance(value, str) and ("手機" in value or "電腦" in value):
            out = company_text(value)
            assert "手機" not in out and "電腦" not in out, name
    for kind in ("phone", "browser"):
        assert set(rm.REASONS_BROWSER) == set(rm.REASONS) == set(range(7))
    assert rm.REASONS_BROWSER == {0: "原因不明", 1: "分頁被蓋住或縮到最小", 2: "收音被打斷", 3: "網頁重新整理或關閉",
                                  4: "麥克風被拔掉或換了裝置", 5: "網路中斷", 6: "其他原因"}
    assert (rm.source_name("browser"), rm.source_name("browser", "會議室")) == ("瀏覽器收音", "會議室（瀏覽器收音）")
    assert (rm.source_name("phone"), rm.source_name("phone", "iPhone")) == ("手機收音", "iPhone（手機收音）")
    assert rm.gap_line("phone", "40 秒", "來電") == "〔手機收音中斷 40 秒（來電），這段沒有錄到〕"
    assert rm.kind_of({"recorder": "browser"}) == "browser" and rm.kind_of({}) == "phone" and rm.kind_of({"recorder": "x"}) == "phone"


# ---- 補傳：會議結束之後才送到的錄音，寫進原本那一場；用字照那一場記的（瀏覽器）----
def test_late_upload_after_restart_keeps_the_browser_wording(tmp_path):
    tab = FakePhone()
    with C(tmp_path) as m:
        mid = m.start(tab).json()["meeting_id"]
        rs, th = m.state.rooms.find(tab.stream_id), m.state.thread
        tab.audio(pcm_of(SPEECH))
        m.clock.t = 13.0
        m.flush(tab)
        m.settle(tab, rs)
        m.mono.t += 11
        assert m.post("/api/stop", meeting_id=mid, force=True).status_code == 200
        assert m.ended(th)
        first = m.server_text()
    # 程式重新啟動（同一個資料夾上再建一個）：分頁還留著沒送的錄音，中間斷過 30 秒（網路中斷，原因 5）
    with C(tmp_path) as m2:
        tab.interrupt(45 * SR, 5)
        tab.audio(pcm_of([(0.5, False), (2.0, True), (0.5, False)], seed=3))
        tab.end()
        m2.state.late_now = lambda meta: (lambda: 60.0)   # 重啟過：照 started_at 估現在的會議時間（這裡固定）
        r = m2.room_state(tab)
        assert r.status_code == 200 and r.json()["meeting_id"] == mid and r.json()["current"] is False
        m2.flush(tab)
        r = m2.up(tab, b"")
        assert r.status_code == 200 and r.json()["state"] == "ended" and r.json()["durable_seq"] == tab.seq - 1
        late = m2.state.rooms.find(tab.stream_id) or next(iter(m2.state.late.values()), None)
        todo = {u["id"]: u for u in m2.get("/api/unfinished").json()}
        assert todo[mid]["reason"] == "收音的分頁上還有錄音補傳進來，請按「補做辨識」"
        assert m2.post("/api/recover", meeting_id=mid).status_code == 200
        assert wait_until(lambda: m2.state.recovering is None)
        assert m2.get("/api/unfinished").json() == []
        gaps = [s["text"] for s in table(mid, "segments") if s["kind"] == "pause" and s["cut_reason"] == "gap"]
        assert gaps == ["〔瀏覽器收音中斷 33 秒（網路中斷），這段沒有錄到〕"]
        assert any(s["kind"] == "recovered" and s["t_start"] >= 45.0 for s in table(mid, "segments"))
        md = m2.get(f"/api/meetings/{mid}/export").json()["text"]
        assert "現場（瀏覽器收音）" in md and "瀏覽器收音中斷（網路中斷），這段沒有錄到〕" in md and DEST_LINE in md
        no_home_words(md, "匯出")
        assert json.loads(meta(mid)["room"])["recorder"] == "browser" and late is not None
    no_home_words(first + m2.server_text(), "回應和推送")


# ---- 頁面和三個 .js 檔 ----
def test_index_has_the_three_flags_and_the_company_headers(tmp_path):
    m = C(tmp_path, recorder={"pump": False, "silent_warn_sec": 5, "ws_ping_sec": 0.5})
    r = m.c.get("/")                                           # 不用通行碼、不用 Origin
    assert r.status_code == 200 and r.headers["content-type"] == "text/html; charset=utf-8"
    html, plain = r.text, INDEX.read_text(encoding="utf-8")
    tag = re.search(r"<html\b[^>]*>", html).group(0)
    rec = {"pump": False, "honor_visibility": False, "echo_cancellation": False, "noise_suppression": False,
           "auto_gain": True, "silent_warn_sec": 5, "ws_ping_sec": 0.5, "ws_silent_sec": 15}
    quoted = json.dumps(rec, separators=(",", ":")).replace('"', "&quot;")
    assert tag == f'<html data-company="1" data-record="1" data-rec-cfg="{quoted}" lang="zh-Hant">'
    assert html.replace(f' data-company="1" data-record="1" data-rec-cfg="{quoted}"', "", 1) == plain   # 只多這三個屬性
    assert "data-company" not in plain and "data-remote" not in html                                    # 檔案本身不變
    assert TOKEN not in html and str(m.cfg.data_dir) not in html and "co-token" not in html
    # 標頭
    assert r.headers["content-security-policy"] == CSP_COMPANY == EXPECTED_CSP
    assert CSP_COMPANY == CSP.replace("script-src 'unsafe-inline'", "script-src 'self' 'unsafe-inline'") and "blob:" not in (
        CSP_COMPANY.split("img-src")[0])
    for k, v in {"permissions-policy": "microphone=(self)", "cache-control": "no-store", "x-content-type-options": "nosniff",
                 "referrer-policy": "no-referrer"}.items():
        assert r.headers.get_list(k) == [v], k
    # 127.0.0.1 也可以；HEAD 不用
    assert m.c.get(f"http://127.0.0.1:{PORT}/").status_code == 200
    # 家用的頁面：三個屬性都沒有，內容和標頭照舊
    home = TestClient(create_app(PORT, TOKEN), base_url=f"http://127.0.0.1:{PORT}").get("/")
    assert home.content == plain.encode("utf-8") and home.headers["content-security-policy"] == CSP
    assert "data-company" not in home.text and "data-record" not in home.text and "data-rec-cfg" not in home.text
    assert "permissions-policy" not in home.headers


def test_company_index_escapes_and_keeps_backslashes(tmp_path):
    cfg = make_cfg(tmp_path)
    html = '<!doctype html>\n<HTML lang="zh-Hant"><body>\\1 \\g<0> <html></body></html>'
    out = company_index(html, cfg)
    assert out.startswith('<!doctype html>\n<HTML data-company="1" data-record="1" data-rec-cfg="{&quot;pump&quot;:true,')
    assert out.endswith('}" lang="zh-Hant"><body>\\1 \\g<0> <html></body></html>')    # 只改第一個 <html，反斜線照原樣
    attr = re.search(r'data-rec-cfg="([^"]*)"', out).group(1)
    import html as html_mod
    assert json.loads(html_mod.unescape(attr)) == dict(cfg.recorder) and list(json.loads(html_mod.unescape(attr))) == list(sc.REC_KEYS)


def test_the_three_js_files_are_served_without_a_token(tmp_path, monkeypatch):
    static = tmp_path / "static"
    static.mkdir()
    body = {name: f"// {name}（測試用的內容）\n".encode("utf-8") for name in (*PC_FILES, "remote.js", "index.html", "extra.js")}
    for name, data in body.items():
        (static / name).write_bytes(data)
    monkeypatch.setattr(server_mod, "STATIC", static)
    m = C(tmp_path)
    assert PC_FILES == ("recorder.js", "rec-worklet.js", "pc-capture.js")
    assert sorted(REMOTE_FILES) == ["rec-worklet.js", "recorder.js", "remote.js"]          # 手機那邊的清單沒變
    for name in PC_FILES:
        r = m.c.get("/" + name)                                                             # 沒有通行碼
        assert r.status_code == 200 and r.content == body[name], name
        assert r.headers["content-type"] == "text/javascript; charset=utf-8"
        assert r.headers.get_list("cache-control") == ["no-store"] and r.headers.get_list("x-content-type-options") == ["nosniff"]
        assert m.c.get("/" + name, headers={"origin": m.base}).status_code == 200
        r = m.c.get("/" + name, headers={"host": f"localhost:{OTHER}"})                    # Host 要對
        assert r.status_code == 403 and r.json() == {"detail": "不允許的 Host"}
        r = m.c.get("/" + name, headers={"host": "evil.example"})
        assert r.status_code == 403
        r = m.c.get("/" + name, headers={"origin": "https://evil.example"})
        assert r.status_code == 403 and r.json() == {"detail": "不允許的來源"}
    for path in ("/remote.js", "/extra.js", "/index.html", "/static/recorder.js"):          # 就這三個檔，不是整個資料夾
        assert m.c.get(path, headers=H).status_code == 404, path
    (static / "pc-capture.js").unlink()                                                     # 檔案不在：404，不是 500
    assert m.c.get("/pc-capture.js").status_code == 404
    # 家用：這三個網址在本機連接埠照舊 404，而且沒有 /pc-capture.js 這個路由
    home_app = create_app(PORT, TOKEN)
    home = TestClient(home_app, base_url=f"http://127.0.0.1:{PORT}")
    for name in (*PC_FILES, "remote.js"):
        r = home.get("/" + name, headers=H)
        assert r.status_code == 404 and r.json() == {"detail": "Not Found"}, name
    assert "/pc-capture.js" not in {r.path for r in home_app.routes}
    assert "/pc-capture.js" in {r.path for r in m.app.routes}


# ---- 通道的連接埠和伺服器的不一樣（tunnel_port ≠ port）----
def ws_refused(c, url, headers):
    with pytest.raises(WebSocketDisconnect) as e:
        with c.websocket_connect(url, headers=dict(headers)):
            pass
    return e.value.code


def test_tunnel_port_host_and_origin_rules(tmp_path):
    with C(tmp_path, tunnel=TUNNEL) as m:
        assert m.base == f"http://localhost:{TUNNEL}" and m.cfg.port == PORT
        assert m.state.allowed_hosts == {f"127.0.0.1:{PORT}", f"localhost:{PORT}", f"127.0.0.1:{TUNNEL}", f"localhost:{TUNNEL}"}
        assert m.state.allowed_origins == {"http://" + h for h in m.state.allowed_hosts}
        # 頁面：通道的 Host、沒有 Origin
        assert m.c.get("/").status_code == 200
        for host in (f"127.0.0.1:{TUNNEL}", f"localhost:{PORT}", f"127.0.0.1:{PORT}"):
            assert m.c.get("/", headers={"host": host}).status_code == 200, host
        # 別的連接埠（通道開錯了）、別的名字：一頁看得懂的說明，不是 JSON；裡面沒有通行碼和任何設定
        for host in (f"localhost:{OTHER}", f"127.0.0.1:{OTHER}", "localhost", "evil.example", f"LOCALHOST:{TUNNEL}",
                     f"localhost:{TUNNEL}.evil.example", ""):
            r = m.c.get("/", headers={"host": host})
            assert r.status_code == 403 and r.headers["content-type"] == "text/plain; charset=utf-8", host
            assert r.text == (f"這個網址不能用。\n請改開：http://localhost:{TUNNEL}/\n"
                              "用 SSH 通道時，本機的連接埠要和伺服器上 server.json 的 tunnel_port 一樣。\n")
            assert r.headers.get_list("cache-control") == ["no-store"] and r.headers.get_list("x-content-type-options") == ["nosniff"]
            assert TOKEN not in r.text and "content-security-policy" not in r.headers
        r = m.c.get("/", headers={"origin": f"http://localhost:{OTHER}"})   # Host 對、來源不對：照舊的 JSON
        assert r.status_code == 403 and r.json() == {"detail": "不允許的來源"}
        # 開始會議：來源是通道的網址
        tab = FakePhone()
        r = m.start(tab)
        assert r.status_code == 200, r.text
        mid, th = r.json()["meeting_id"], m.state.thread
        tab.audio(tone(1.0))
        m.clock.t = 1.0
        m.flush(tab)
        assert m.room_state(tab).json()["current"] is True
        # 別的連接埠：Host 或來源不對都是 403，有通行碼也一樣
        body = {"sources": ["room"], "room": {"stream_id": FakePhone().stream_id, "label": "", "agc": True, "codec": 0}}
        for bad, why in (({"host": f"localhost:{OTHER}", "origin": f"http://localhost:{OTHER}"}, "不允許的 Host"),
                         ({"host": f"localhost:{OTHER}"}, "不允許的 Host"),
                         ({"origin": f"http://localhost:{OTHER}"}, "不允許的來源"),
                         ({"origin": f"https://localhost:{TUNNEL}"}, "不允許的來源"),
                         ({"origin": "null"}, "不允許的來源")):
            headers = {**H, **bad}
            r = m.c.post("/api/live/start", json=body, headers=headers)
            assert r.status_code == 403 and r.json() == {"detail": why}, bad
            r = m.c.post("/api/room/upload", content=b"", headers={**headers, "x-stream": tab.stream_id})
            assert r.status_code == 403 and r.json() == {"detail": why}, bad
            assert m.c.get("/api/room/state", headers={**headers, "x-stream": tab.stream_id}).status_code == 403
            assert m.c.get("/api/snapshot", headers=headers).status_code == 403
        # WebSocket：通道的 Host 和來源可以；別的連接埠在接受連線之前就拒絕
        ws_url = f"ws://localhost:{TUNNEL}/ws"
        with m.c.websocket_connect(ws_url, headers={"origin": m.base}) as ws:
            ws.send_text(TOKEN)
            snap = ws.receive_json()
            assert snap["type"] == "snapshot" and snap["meeting_id"] == mid
        with m.c.websocket_connect(f"ws://127.0.0.1:{PORT}/ws", headers={"origin": f"http://127.0.0.1:{PORT}"}) as ws:
            ws.send_text(TOKEN)
            assert ws.receive_json()["type"] == "snapshot"
        assert ws_refused(m.c, ws_url, {"origin": f"http://localhost:{OTHER}"}) == 4403
        assert ws_refused(m.c, f"ws://localhost:{OTHER}/ws", {"origin": f"http://localhost:{OTHER}"}) == 4403
        assert ws_refused(m.c, f"ws://localhost:{OTHER}/ws", {}) == 4403
        assert ws_refused(m.c, ws_url, {"origin": "https://evil.example"}) == 4403
        # 收尾
        tab.end()
        m.flush(tab)
        assert m.ended(th)


def test_without_tunnel_port_only_the_server_port_is_allowed(tmp_path):
    m = C(tmp_path)
    assert m.cfg.tunnel_port is None and m.state.allowed_hosts == {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
    r = m.c.get("/", headers={"host": f"localhost:{TUNNEL}"})
    assert r.status_code == 403 and f"請改開：http://localhost:{PORT}/\n" in r.text


# ---- WebSocket：通行碼、定時 ping、狀態合併 ----
def test_websocket_token_rules(tmp_path):
    with C(tmp_path) as m:
        url, headers = f"ws://localhost:{PORT}/ws", {"origin": m.base}
        for bad in ("", "t0ken", TOKEN + "x", TOKEN[:-1], "通行碼", TOKEN + "é"):    # 有怪字元也只是通行碼不對
            with m.c.websocket_connect(url, headers=headers) as ws:
                ws.send_text(bad)
                with pytest.raises(WebSocketDisconnect) as e:
                    ws.receive_json()
                assert e.value.code == 4401, bad
        assert m.state.clients == set()
        with m.c.websocket_connect(url, headers=headers) as ws:
            ws.send_text(TOKEN)
            snap = ws.receive_json()
            assert snap["type"] == "snapshot" and snap["meeting_id"] is None and snap["remote"] == {"enabled": False}
            (client,) = m.state.clients
            assert client.remote is False and client.keepalive is True        # 定時 ping、狀態合併，但不算遠端
        assert wait_until(lambda: m.state.clients == set())


def test_local_panel_gets_pings_at_ws_ping_sec_and_coalesced_status(tmp_path):
    with C(tmp_path, recorder={"ws_ping_sec": 0.5, "ws_silent_sec": 8}) as m:
        assert m.state.ping_sec == 0.5
        m.state.status_sec = 0.6
        with m.c.websocket_connect(f"ws://localhost:{PORT}/ws", headers={"origin": m.base}) as ws:
            ws.send_text(TOKEN)
            assert ws.receive_json()["type"] == "snapshot"
            t0 = time.monotonic()
            got = [ws.receive_json() for _ in range(3)]
            took = time.monotonic() - t0
            assert got == [{"type": "ping"}] * 3 and 1.2 <= took <= 4.0, took        # 每 0.5 秒一則（設定檔的 ws_ping_sec）
            # 狀態：第一則馬上送，中間的只留最新的；其他訊息前面先把合併中的狀態送出（順序不亂）
            status = lambda n: {"type": "status", "status": {"n": n, "running": True}}   # noqa: E731
            t = threading.Thread(target=lambda: [m.state.publish(x) for x in (
                *[status(n) for n in range(1, 6)], {"type": "notice", "message": "手機沒有連線"}, status(6), status(7))])
            t.start()
            t.join()
            seen = []
            end = time.monotonic() + 10
            while time.monotonic() < end and not any(x.get("status", {}).get("n") == 7 for x in seen):
                x = ws.receive_json()
                if x["type"] != "ping":
                    seen.append(x)
            assert [x["type"] + str(x.get("status", {}).get("n", "")) for x in seen] == ["status1", "status5", "notice", "status7"]
            assert seen[2] == {"type": "notice", "message": "收音的分頁沒有連線"}    # 推送的通知也換成公司版的用字


def test_default_ping_is_one_second_and_home_is_unchanged(tmp_path):
    m = C(tmp_path)
    assert m.state.ping_sec == 1.0 and m.cfg.recorder["ws_ping_sec"] == 1
    home = create_app(PORT, TOKEN).state.app
    assert home.ping_sec == server_mod.PING_SEC == 5.0 and home.status_sec == 2.0
    with TestClient(create_app(PORT, TOKEN), base_url=f"http://127.0.0.1:{PORT}") as c:
        with c.websocket_connect(f"ws://127.0.0.1:{PORT}/ws") as ws:
            ws.send_text(TOKEN)
            assert ws.receive_json()["type"] == "snapshot"
            (client,) = c.app.state.app.clients
            assert client.remote is False and client.keepalive is False    # 家用的電腦面板：每則照順序送，沒有 ping


# ---- 通行碼標頭 ----
def test_non_ascii_token_header_on_the_recorder_endpoints(tmp_path):
    with C(tmp_path) as m:
        tab = FakePhone()
        assert m.start(tab).status_code == 200
        th = m.state.thread
        for raw in ("通行碼".encode("utf-8"), b"\xff\xfe\xfd", TOKEN.encode() + b"\xc3\xa9"):
            bad = {"X-Token": raw, "x-stream": tab.stream_id}
            r = m.c.post("/api/room/upload", content=b"", headers=bad)
            assert r.status_code == 401 and r.json() == {"detail": "通行碼不對"}, raw
            r = m.c.get("/api/room/state", headers=bad)
            assert r.status_code == 401 and r.json() == {"detail": "通行碼不對"}, raw
            r = m.c.post("/api/live/start", json={}, headers={"X-Token": raw})
            assert r.status_code == 401, raw
        assert m.c.post("/api/room/upload", content=b"", headers={"x-stream": tab.stream_id}).status_code == 401   # 沒帶
        assert m.up(tab, b"").status_code == 200
        tab.end()
        m.flush(tab)
        assert m.ended(th)
