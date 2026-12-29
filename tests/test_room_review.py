"""手機收音的迴歸測試：每一個修正都有一個測試，拿掉修正就會失敗。

不碰真的手機、網路、麥克風、辨識模型、Tailscale、畫面擷取：假手機（helpers/fake_phone.py）經過真的 /api/room/upload
交給真的 RoomStream、RoomSet、LiveASR、切句器、暫存音檔和 LateRoom；會議時間（Clock）和請求開始的時間（Mono）由測試決定。
"""
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from helpers.fake_phone import FakePhone, tone
from meeting_tool import capture
from meeting_tool import room as rm
from meeting_tool import store as st
from meeting_tool.asr import make_segment
from meeting_tool.build import finish_live
from meeting_tool.capture import SR
from meeting_tool.live import PAUSE_AT, RESUME_AT, SCREEN_REMOTE, SCREEN_REMOTE_NOTE
from meeting_tool.server import ROOM_STOP_WAITING
from test_live import FakeRecognizer, data_dir, seg_factory  # noqa: F401  （data_dir：每個測試自己的資料夾）
from test_remote_gate import PC, PCH, cfg
from test_room import at, end, start
from test_room_core import FakeScreen, pcm_of, start_room, wait_until
from test_room_late import chunks, crashed, recover, stopped_offline, table
from test_room_server import SPEECH, M, meta

INDEX = Path(__file__).resolve().parent.parent / "meeting_tool" / "static" / "index.html"


def lines_of(mid, *kinds):
    return [(s["t_start"], s["t_end"], s["kind"], s["text"]) for s in table(mid, "segments") if s["kind"] in kinds]


def overlap(a, b):
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0]))


# ---- 講到一半按「仍要結束」，手機之後補傳後半句：補做辨識要補出後半句（不能整句當成已經有了而跳過）----
@pytest.mark.parametrize("cut", [7, 3])
def test_a_sentence_cut_by_a_force_stop_is_completed_by_recover(cut):
    with M() as m:
        phone = FakePhone()
        mid = m.start(phone).json()["meeting_id"]
        rs, th = m.state.rooms.find(phone.stream_id), m.state.thread
        speech = pcm_of([(1.0, False), (9.0, True), (1.0, False)], seed=3)   # 一句話從第 1 秒講到第 10 秒
        phone.audio(speech[:cut * SR])        # 會議中送到的：講到一半
        m.clock.t = cut + 0.5
        m.flush(phone)
        m.settle(phone, rs)
        m.mono.t += 11                        # 手機斷線，電腦按「仍要結束」
        assert m.pc("/api/stop", meeting_id=mid, force=True).status_code == 200 and m.ended(th)
        live = lines_of(mid, "final")
        assert len(live) == 1 and live[0][1] <= cut + 0.01   # 結束時把講到一半的那句先收起來
        phone.audio(speech[cut * SR:])        # 手機一直在錄：後半句之後才補傳
        phone.end()
        m.clock.t = 20.0
        m.mono.t += 1
        m.flush(phone)
        m.mono.t += rm.LATE_IDLE + 1
        recover(m, mid)
        segs = lines_of(mid, "final", "recovered")
        assert [k for _, _, k, _ in segs] == ["final", "recovered"]
        assert segs[1][0] == pytest.approx(cut, abs=0.05) and segs[1][1] >= 9.9   # 後半句補出來了
        a, b = segs
        assert overlap(a[:2], b[:2]) <= 0.5 * min(a[1] - a[0], b[1] - b[0])     # 沒有重複的句子


# ---- 暫停中按「仍要結束」，手機其實已經繼續錄了：補傳之後暫停那一行只到手機繼續的時候 ----
def test_pause_line_written_at_stop_is_shortened_when_the_resume_arrives_late():
    with M() as m:
        phone = FakePhone()
        mid = m.start(phone).json()["meeting_id"]
        rs, th = m.state.rooms.find(phone.stream_id), m.state.thread
        phone.audio(pcm_of(SPEECH))      # 0–12 秒
        m.clock.t = 12.5
        m.flush(phone)
        phone.pause()                    # 第 12 秒暫停（送到了）
        m.flush(phone)
        m.settle(phone, rs)
        phone.wait(3)                    # 手機斷線；第 15 秒在手機上按繼續、錄了 5 秒（沒送到）
        phone.resume(15 * SR)
        phone.audio(tone(5.0, freq=600))
        m.clock.t = 30.0
        m.mono.t += 11
        assert m.pc("/api/stop", meeting_id=mid, force=True).status_code == 200 and m.ended(th)
        assert [(a, b) for a, b, _, _ in lines_of(mid, "pause")] == [(12.0, 30.0)]   # 結束時只知道還在暫停
        m.clock.t = 40.0
        m.mono.t += 1
        phone.end()
        m.flush(phone)
        assert [(a, b, t) for a, b, _, t in lines_of(mid, "pause")] == [(12.0, 15.0, "〔暫停 3 秒，這段時間沒有收音〕")]
        assert [(c["t_start"], c["t_end"]) for c, _ in chunks(mid)] == [(0.0, 12.0), (15.0, 20.0)]
        assert [(a["kind"], a["t"], a["payload"]) for a in table(mid, "actions")] == [
            ("pause", 12.0, {}), ("resume", 15.0, {"paused_sec": 3.0})]


# ---- 確認凍結（寫硬碟失敗過一次）：會議結束後，手機還留著的紀錄交給補傳，不會永遠被當成重複 ----
class FailOnce:
    def __init__(self, at):
        self.n, self.at = 0, at

    def __call__(self, fd):
        self.n += 1
        if self.n == self.at:
            raise OSError("磁碟出錯（測試）")


def test_records_received_but_never_acknowledged_go_to_the_late_upload_after_the_meeting():
    with M(live_kw={"segmenter_factory": seg_factory, "sync_sec": 0.0, "fsync": FailOnce(5)}) as m:
        phone = FakePhone()
        mid = m.start(phone).json()["meeting_id"]
        rs, th = m.state.rooms.find(phone.stream_id), m.state.thread
        phone.audio(pcm_of(SPEECH))
        m.clock.t = 13.0
        m.flush(phone)
        assert wait_until(lambda: m.state.built.runner.asr.ack_frozen)
        e = phone.end()
        m.flush(phone)
        assert m.ended(th)
        assert rs.durable_seq < e and rs.key in m.state.late_seen
        assert json.loads(meta(mid)["room_pending"])["durable_seq"] == rs.durable_seq   # 手機上還有沒確認的
        for _ in range(5):               # 手機照 recorder.js：從確認到的下一筆重送
            if phone.acked == e:
                break
            phone.send_from = phone.acked + 1
            assert m.up(phone).status_code == 200
        assert phone.acked == e
        got = np.concatenate([a for _, a in chunks(mid)])
        assert np.array_equal(got, phone.audio_of())   # 沒確認的截掉重寫：沒有重複、沒有少


# ---- room_acked.k 是確認的那一筆處理完時的位置（不是寫進硬碟到哪裡）：當掉之後補傳不會寫兩次 ----
def test_room_acked_k_is_the_acknowledged_records_position(monkeypatch):
    monkeypatch.setitem(capture.ChunkWriter.__init__.__kwdefaults__, "mono", lambda: 0.0)   # 只在換檔時同步
    m = start(fsync=lambda fd: None, sync_sec=1.0)
    try:
        a0 = tone(10.3, freq=300)
        a1 = tone(20.0, freq=500, start=7)
        m.phone.audio(a0)
        m.phone.interrupt(len(a0) + 4000, reason=1)   # 補 4000 個零：後面每筆的邊界和音檔的邊界錯開
        m.phone.audio(a1)
        at(m, 40.0)
        m.phone.flush(m.rs)
        total = len(a0) + 4000 + len(a1)
        assert wait_until(lambda: m.asr.q.qsize() == 0 and m.asr.tracks["room"].writer.written_k == total)
        assert wait_until(lambda: m.rs.durable_seq >= 0
                          and rm.acked_of(m.built.store.meta()["room_acked"])["seq"] == m.rs.durable_seq)
        time.sleep(0.2)
        snap = m.built.store.meta()["room_acked"]   # 這時候當掉留下的
        acked = rm.acked_of(snap)
        n1 = sum(r.n for r in m.phone.recs if r.type == rm.AUDIO and r.epoch == 1 and r.seq <= acked["seq"])
        assert acked["k"] == len(a0) + 4000 + n1
        end(m)
        mid = m.built.meeting_id
    finally:
        m.built.close()
    s = st.Store(st.meeting_db(mid), synchronous="FULL")
    s.set_meta("room_acked", snap)
    s.close()
    phone = m.phone
    phone.acked, phone.send_from = acked["seq"], acked["seq"] + 1
    lr = rm.LateRoom(mid, m.rs.key, now=lambda: 100.0, mono=lambda: 0.0, fsync=lambda fd: None)
    while phone.send_from < phone.seq:
        _, body = phone.take()
        phone._handle(lr.ingest(body))
    lr.close()
    got = np.concatenate([a for _, a in chunks(mid)])
    assert np.array_equal(got, np.concatenate([a0, np.zeros(4000, np.int16), a1]))


# ---- room_acked 只寫一次、一定帶時間軸：不會先寫只有序號的（當在中間的話補傳就永遠 409）----
def test_room_acked_is_always_written_with_the_timeline():
    m = start()
    writes = []
    real = m.built.store.set_meta
    m.built.store.set_meta = lambda k, v: (writes.append(v) if k == "room_acked" else None, real(k, v))[1]
    try:
        m.phone.audio(tone(3.0))
        at(m, 4.0)
        m.phone.flush(m.rs)
        assert wait_until(lambda: m.rs.durable_seq == m.phone.seq - 1)
        end(m)
    finally:
        m.built.store.set_meta = real
        m.built.close()
    assert writes and all(isinstance(w, dict) and "tl" in w and "k" in w for w in writes)


# ---- 補傳過的會議刪掉，編號給了新的會議：新的會議照常收音；舊手機再送來的一律 409（不在了），不碰新的會議 ----
def discarded_and_reused(m, old, mid):
    """old 補傳過 mid 之後，電腦刪掉 mid，再用另一支手機開一場（拿到同一個編號）。回傳（新手機, 新會議的串流）。"""
    m.state.late_now = lambda meta: (lambda: 100.0)
    old.audio(tone(1.0, start=2 * SR))
    assert m.up(old).status_code == 200
    m.mono.t += rm.LATE_IDLE + 1
    r = m.pc("/api/discard", meeting_id=mid)
    assert r.status_code == 200, r.text
    new = FakePhone()
    r = m.start(new)
    assert r.status_code == 200 and r.json()["meeting_id"] == mid   # 編號重複用
    new.audio(tone(2.0))
    m.clock.t = 2.5
    return new, m.state.rooms.find(new.stream_id)


def old_meeting(phone):
    with M() as m:
        mid = m.start(phone).json()["meeting_id"]
        rs = m.state.rooms.find(phone.stream_id)
        phone.audio(tone(2.0))
        m.clock.t = 3.0
        m.flush(phone)
        m.settle(phone, rs)
    crashed(mid)
    return mid


def test_a_new_meeting_that_reuses_a_discarded_late_meetings_id_records_normally():
    old = FakePhone()
    mid = old_meeting(old)
    with M() as m:
        new, rs = discarded_and_reused(m, old, mid)
        r = m.up(new)
        assert r.status_code == 200 and r.json()["state"] == "live"
        m.settle(new, rs)
        s = m.c.get("/api/room/state", headers={**m.h, "x-stream": new.stream_id})
        assert s.status_code == 200 and s.json()["current"] is True and s.json()["state"] == "live"
        assert m.pc("/api/stop", meeting_id=mid, force=True).status_code == 200 and m.ended(m.state.thread)


def test_the_old_phone_of_a_discarded_meeting_is_gone_even_when_the_id_is_reused():
    old = FakePhone()
    mid = old_meeting(old)
    with M() as m:
        new, rs = discarded_and_reused(m, old, mid)
        m.flush(new)
        m.settle(new, rs)
        before = [(c["path"], a.tobytes()) for c, a in chunks(mid)]
        old.audio(tone(1.0, start=3 * SR))
        r = m.up(old)
        assert r.status_code == 409 and r.json()["detail"] == rm.GONE   # 手機停下來，錄音留在手機上
        s = m.c.get("/api/room/state", headers={**m.h, "x-stream": old.stream_id})
        assert s.status_code == 409 and s.json()["detail"] == rm.GONE
        assert m.state.live_running() and [(c["path"], a.tobytes()) for c, a in chunks(mid)] == before
        assert m.pc("/api/stop", meeting_id=mid, force=True).status_code == 200 and m.ended(m.state.thread)
        assert [(c["path"], a.tobytes()) for c, a in chunks(mid)] == before   # 新的會議沒有寫進舊手機的聲音


# ---- 按停止轉給手機之後：手機只送狀態（沒照指令結束）也會在 20 秒後結束；手機一直在錄時再按一次要問 ----
def test_status_records_do_not_keep_a_forwarded_stop_waiting_forever():
    with M() as m:
        phone = FakePhone()
        mid = m.start(phone).json()["meeting_id"]
        th = m.state.thread
        phone.audio(tone(2.0))
        m.clock.t = 2.5
        m.flush(phone)
        assert m.pc("/api/stop", meeting_id=mid).json() == {"ok": True, "forwarded": True}
        for _ in range(3):               # recorder.js 收音中每 5 秒送一筆狀態
            m.mono.t += 5
            m.clock.t += 5
            phone.status({"state": "recording"})
            assert m.up(phone).status_code == 200
        time.sleep(1.2)
        assert th.is_alive()             # 還不到 20 秒
        m.mono.t += 6
        phone.status({"state": "recording"})
        assert m.up(phone).status_code == 200
        assert m.ended(th, 10)
        assert "room_pending" in meta(mid)


def test_a_second_stop_after_the_wait_asks_to_end_anyway():
    with M() as m:
        phone = FakePhone()
        mid = m.start(phone).json()["meeting_id"]
        th = m.state.thread
        phone.audio(tone(2.0))
        m.clock.t = 2.5
        m.flush(phone)
        assert m.pc("/api/stop", meeting_id=mid).json() == {"ok": True, "forwarded": True}
        m.mono.t += 10
        m.clock.t += 10
        phone.audio(tone(1.0))           # 舊的頁面：沒照指令結束，一直在錄
        m.flush(phone)
        assert m.pc("/api/stop", meeting_id=mid).json() == {"ok": True, "forwarded": True}   # 還不到 20 秒
        m.mono.t += 11
        m.clock.t += 11
        phone.audio(tone(1.0))
        m.flush(phone)
        r = m.pc("/api/stop", meeting_id=mid)
        assert r.status_code == 409 and r.json() == {"detail": ROOM_STOP_WAITING, "need_force": True}
        assert th.is_alive()
        assert m.pc("/api/stop", meeting_id=mid, force=True).status_code == 200 and m.ended(th)
        assert "room_pending" in meta(mid)


# ---- 程式重啟後第一次找串流（掃過每一場的資料庫）不卡住事件迴圈 ----
def test_finding_the_stream_does_not_block_other_requests():
    with M() as m:
        gate, entered = threading.Event(), threading.Event()
        real = m.state.room_meeting

        def slow(key):
            entered.set()
            gate.wait(15)
            return real(key)

        m.state.room_meeting = slow
        phone = FakePhone()              # 不是這次程式開過的串流：要照每一場的 meta room 找
        phone.audio(tone(0.5))
        out = {}
        a = threading.Thread(target=lambda: out.setdefault("up", m.up(phone)), daemon=True)
        b = threading.Thread(target=lambda: out.setdefault("other", m.c.get(PC + "/api/unfinished", headers=PCH)),
                             daemon=True)
        a.start()
        try:
            assert entered.wait(10)
            b.start()
            b.join(10)
            assert "other" in out and out["other"].status_code == 200   # 別的請求照常回應
        finally:
            gate.set()
            a.join(30)                   # 兩個請求都做完才關掉測試用的伺服器
            if b.ident is not None:
                b.join(30)
        assert out["up"].status_code == 403


# ---- 手機自己按的「繼續」：remote.json 沒有允許遠端擷取畫面時，電腦的畫面擷取不跟著繼續 ----
class Screen(FakeScreen):
    running = True

    def start(self, source):
        self.calls.append(("start", source.describe))


def test_phone_resume_keeps_the_screen_held_unless_the_pc_resumed():
    sent = []
    built, room, phone = start_room(publish=sent.append)
    runner, asr = built.runner, built.runner.asr
    screen = runner.screen = Screen()
    runner.screen_resume_ok = lambda: False
    try:
        phone.audio(pcm_of([(1.0, False)]), 0)
        phone.cmd(PAUSE_AT, 1.0)
        r = phone.cmd(RESUME_AT, 2.0)
        assert wait_until(lambda: asr.durable_seq == r)
        assert screen.calls == [("hold", "pause"), ("hold", SCREEN_REMOTE), ("release", "pause")]
        assert {"type": "notice", "message": SCREEN_REMOTE_NOTE} in sent
        runner.resume_screen_by_pc()     # 電腦上按「繼續」：畫面擷取跟著恢復
        assert screen.calls[-1] == ("release", SCREEN_REMOTE)
        screen.calls.clear()
        p = phone.cmd(PAUSE_AT, 3.0)
        assert wait_until(lambda: asr.paused_at == 3.0 and asr.durable_seq == p)
        runner.resume_screen_by_pc()     # 暫停中在電腦上按「繼續」轉給手機，手機接著送來繼續
        r = phone.cmd(RESUME_AT, 4.0)
        assert wait_until(lambda: asr.durable_seq == r)
        assert ("hold", SCREEN_REMOTE) not in screen.calls and screen.calls[-1] == ("release", "pause")
        screen.calls.clear()
        phone.cmd(PAUSE_AT, 5.0)
        r = phone.cmd(RESUME_AT, 6.0)    # 下一次手機自己按的又停住
        assert wait_until(lambda: asr.durable_seq == r)
        assert ("hold", SCREEN_REMOTE) in screen.calls
        runner._screen_factory = lambda: screen
        runner.start_screen(type("Src", (), {"describe": "視窗"})())   # 在電腦上重新開始擷取：放開
        assert screen.calls[-2:] == [("release", SCREEN_REMOTE), ("start", "視窗")]
    finally:
        finish_live(built)
        built.close()


@pytest.mark.parametrize("allow", [False, True])
def test_server_holds_the_screen_on_a_phone_resume_by_remote_json(allow):
    with M(config=cfg(allow_screen=allow)) as m:
        phone = FakePhone()
        mid = m.start(phone).json()["meeting_id"]
        rs, th = m.state.rooms.find(phone.stream_id), m.state.thread
        screen = m.state.built.runner.screen = Screen()
        phone.audio(tone(1.0))
        m.clock.t = 1.5
        phone.pause()
        phone.wait(1)
        phone.resume(2 * SR)
        phone.audio(tone(1.0, start=2 * SR))
        m.clock.t = 3.5
        m.flush(phone)
        m.settle(phone, rs)
        held = ("hold", SCREEN_REMOTE) in screen.calls
        noticed = any(x.get("message") == SCREEN_REMOTE_NOTE for x in m.msgs)
        assert held is (not allow) and noticed is (not allow)
        assert m.pc("/api/stop", meeting_id=mid, force=True).status_code == 200 and m.ended(th)


def test_server_resume_pressed_on_the_pc_lets_the_screen_continue():
    with M(config=cfg(allow_screen=False)) as m:
        phone = FakePhone()
        mid = m.start(phone).json()["meeting_id"]
        rs, th = m.state.rooms.find(phone.stream_id), m.state.thread
        screen = m.state.built.runner.screen = Screen()
        phone.audio(tone(1.0))
        m.clock.t = 1.5
        phone.pause()
        m.flush(phone)
        m.settle(phone, rs)
        r = m.pc("/api/live/resume", meeting_id=mid)
        assert r.status_code == 200 and r.json()["forwarded"] is True
        phone.resume(2 * SR)             # 手機收到指令後繼續
        phone.audio(tone(1.0, start=2 * SR))
        m.clock.t = 3.5
        m.flush(phone)
        m.settle(phone, rs)
        assert ("hold", SCREEN_REMOTE) not in screen.calls and screen.calls[-1] == ("release", "pause")
        assert m.pc("/api/stop", meeting_id=mid, force=True).status_code == 200 and m.ended(th)


# ---- 「不等手機補傳了」：不是手機收音的會議、刪除中的會議，一個位元組都不動 ----
def test_abandon_does_not_touch_a_pc_meeting():
    import sqlite3
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    s.set_meta("title", "電腦收音")
    s.set_meta("ended_at", "2026-01-01T00:00:00+00:00")
    s.add_segment(make_segment(1, "sys", 0.0, 1.0, "你好"))
    s.close()
    con = sqlite3.connect(st.meeting_db(mid))
    con.execute("UPDATE meta SET value='8' WHERE key='schema_version'")   # 舊版本的資料庫：可寫的打開會升級
    con.execute("DROP TABLE IF EXISTS summaries")
    con.commit()
    con.close()
    before = st.meeting_db(mid).read_bytes()
    with M() as m:
        r = m.pc("/api/room/abandon", meeting_id=mid)
    assert r.status_code == 409 and r.json()["detail"] == rm.NOT_ROOM
    assert st.meeting_db(mid).read_bytes() == before


def test_abandon_waits_for_a_discard_and_does_not_create_a_deleted_meeting(monkeypatch):
    with M() as m:
        phone = FakePhone()
        mid, _ = stopped_offline(m, phone)
        pend = meta(mid)["room_pending"]
        m.state.discarding = mid
        r = m.pc("/api/room/abandon", meeting_id=mid)
        assert r.status_code == 409 and meta(mid)["room_pending"] == pend and "room_abandoned" not in meta(mid)
        m.state.discarding = None
        gone = mid + 1                   # 列表裡有、資料夾已經刪掉了（刪除剛好在這之間做完）
        real = st.list_meeting_ids
        monkeypatch.setattr(st, "list_meeting_ids", lambda: [*real(), gone])
        r = m.pc("/api/room/abandon", meeting_id=gone)
        assert r.status_code == 404 and not st.meeting_db(gone).exists()


# ---- 面板：手機沒有連線（或一直沒送完）時按停止，問「仍要結束嗎」，確認了才帶 force 再送 ----
def panel_async(*names: str) -> str:
    html = INDEX.read_text(encoding="utf-8")
    js = html[html.index("<script>") + len("<script>"):html.rindex("</script>")]
    lines = js.splitlines()
    out = []
    for name in names:   # 從 function 那一行起，到大括號配對完的那一行
        i = next(i for i, x in enumerate(lines) if x.startswith((f"function {name}(", f"async function {name}(")))
        depth = 0
        for j in range(i, len(lines)):
            depth += lines[j].count("{") - lines[j].count("}")
            if depth == 0:
                break
        out += lines[i:j + 1]
    return "\n".join(out) + "\n"


STOP_RUN = r"""
const TOKEN = "t0ken";
let script = [], calls = [], asked = [], answer = true;
globalThis.fetch = async (path, opts) => {
  calls.push([path, JSON.parse(opts.body)]);
  const x = script.shift();
  return { ok: x.status < 300, status: x.status,
           json: async () => { if (x.body === undefined) throw new SyntaxError("not json"); return x.body; } };
};
globalThis.confirm = (msg) => { asked.push(msg); return answer; };
async function run(resp, ans) {
  script = resp; calls = []; asked = []; answer = ans;
  let res, err = null;
  try { res = await stopMeeting(5); } catch (e) { err = e.message; }
  return { res, err, calls, asked };
}
(async () => {
  const W = "手機還沒送完。仍要結束嗎？";
  console.log(JSON.stringify([
    await run([{ status: 200, body: { ok: true } }], true),
    await run([{ status: 409, body: { detail: W, need_force: true } }, { status: 200, body: { ok: true } }], true),
    await run([{ status: 409, body: { detail: W, need_force: true } }], false),
    await run([{ status: 409, body: { detail: "會議還在進行" } }], true),
    await run([{ status: 500 }], true),
  ]));
})();
"""


def test_panel_stop_asks_and_resends_with_force(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("沒有 node：面板的 JavaScript 要裝 Node.js 才跑得了")
    js = tmp_path / "panel_stop.js"
    js.write_text(panel_async("api", "stopMeeting") + STOP_RUN, encoding="utf-8")
    r = subprocess.run([node, str(js)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    ok, force, cancel, other, broken = json.loads(r.stdout)
    W = "手機還沒送完。仍要結束嗎？"
    assert ok == {"res": True, "err": None, "calls": [["/api/stop", {"meeting_id": 5}]], "asked": []}
    assert force == {"res": True, "err": None, "asked": [W],
                     "calls": [["/api/stop", {"meeting_id": 5}], ["/api/stop", {"meeting_id": 5, "force": True}]]}
    assert cancel == {"res": False, "err": None, "asked": [W], "calls": [["/api/stop", {"meeting_id": 5}]]}
    assert other["err"] == "會議還在進行" and other["asked"] == [] and len(other["calls"]) == 1   # 舊的伺服器：和以前一樣
    assert broken["err"] == "HTTP 500" and broken["asked"] == []
    html = INDEX.read_text(encoding="utf-8")
    assert "https://" not in html and "if (await stopMeeting(meetingId))" in html
