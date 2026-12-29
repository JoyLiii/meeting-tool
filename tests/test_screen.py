"""畫面擷取。全部用 numpy 產生的假投影片、假模型，不抓真的螢幕、不連網。

真的視窗擷取（wincap）只在設了 MEETING_TOOL_SCREEN_TEST=1 時，對測試自己開的假投影片視窗（tests/helpers/fake_window.py）測。
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from meeting_tool import capture
from meeting_tool import screen as screen_mod
from meeting_tool import store as st
from meeting_tool.analyzer import P3_4, P3_6, LLMResult, Pipeline, grounded_lookups, pick_screens, screen_ref
from meeting_tool.build import build, build_live, finish_live
from meeting_tool.capture import MeetingClock
from meeting_tool.claude import SYSTEM_P36, ClaudeLLM
from meeting_tool.replay import compare_items, run_replay
from meeting_tool.screen import ScreenControl, ScreenFiles, ScreenWatcher, encode, encode_frame, fits, image_tokens, shrink
from meeting_tool.screen_detect import Params

from test_analysis import FakeClient, FakeTranslate, OutageLLM, ScriptLLM, data_dir, wait_for  # noqa: F401
from test_analysis import seg as _seg
from test_live import FakeRecognizer, make_audio, no_cloud, seg_factory, write_wav

ROOT = Path(__file__).resolve().parents[1]
W, H = 480, 270
SECRET_TITLE = "機密簡報標題"


def seg(i, t):
    """時間用小數：從資料庫讀回來也是小數，重播時輸入的雜湊才對得上（真的會議本來就是小數）。"""
    x = _seg(i, t)
    return {**x, "t_start": float(x["t_start"]), "t_end": float(x["t_end"])}


def page(n: int, tweak: bool = False) -> np.ndarray:
    """一頁假的投影片（BGRA）：白底、標題、幾行「字」。n 不同內容就不同；tweak 只改一個像素（看起來是同一頁，檔案不同）。"""
    r = np.random.default_rng(n)
    a = np.full((H, W, 4), 245, np.uint8)
    a[20:40, 30:30 + int(r.integers(150, 350))] = 50
    for i in range(int(r.integers(4, 8))):
        y = 70 + i * 28
        a[y:y + 10, 40:40 + int(r.integers(150, 400))] = int(r.integers(60, 160))
    if tweak:
        a[H - 3, W - 3, :3] = 0
    a[..., 3] = 255
    return a


class FakeSource:
    describe = "測試視窗"

    def __init__(self):
        self.page, self.grabs, self.st, self.opened, self.tweak, self.covered = 1, 0, "ok", False, False, False
        self.title = SECRET_TITLE   # 真的視窗才有標題；這裡放著，確定不會被存到任何地方

    def open(self):
        self.opened = True

    def grab(self):
        self.grabs += 1
        return (page(self.page, self.tweak), "ok") if self.st == "ok" else (None, self.st)

    def close(self):
        self.opened = False


class Steps:
    """不開執行緒，一秒一秒走。編號照登記的順序給（真的會議裡是 Pipeline.on_screen 給）。"""

    def __init__(self, tmp_path, **kw):
        self.t, self.rows, self.src = 0.0, [], FakeSource()
        self.files = ScreenFiles(tmp_path)
        self.tmp = tmp_path

        def on_shot(row):
            if row["kind"] == "shot":
                assert (tmp_path / row["path"]).is_file()   # 檔案寫好了才登記
            row = {**row, "id": len(self.rows) + 1}
            self.rows.append(row)
            return row
        self.w = ScreenWatcher(self.src, self.files, lambda: self.t, on_shot, **kw)
        self.src.open()
        self.w.state = "on"

    def run(self, seconds, page=None):
        if page is not None:
            self.src.page = page
        for _ in range(seconds):
            self.t += 1.0
            if not self.w.paused and not self.w.stopped:
                self.w._poll()

    def kinds(self):
        return [(r["id"], r["kind"], r["t"], r["reason"]) for r in self.rows]

    def files_on_disk(self):
        d = self.tmp / "screens"
        return sorted(p.name for p in d.iterdir()) if d.exists() else []


# ---- 看畫面：什麼時候存、存哪一張 ----
def test_static_page_once_then_page_change_then_revisit_reuses_the_file(tmp_path):
    x = Steps(tmp_path)
    x.run(120, page=1)
    assert x.kinds() == [(1, "shot", 3.0, "first")]                     # 靜止兩分鐘只存一張
    x.run(30, page=2)
    assert x.kinds()[-1] == (2, "shot", 123.0, "page")                   # 第 121 秒換頁，穩定 1.5 秒後存
    x.run(30, page=1)                                                    # 回到第一頁：登記一筆；內容一樣，沿用同一個檔
    assert x.kinds()[-1] == (3, "shot", 153.0, "same")
    assert x.rows[2]["sha"] == x.rows[0]["sha"] and x.rows[2]["path"] == x.rows[0]["path"] == "screens/0001.png"
    assert x.files_on_disk() == ["0001.png", "0002.png"]
    assert x.rows[0]["media_type"] == "image/png" and (x.rows[0]["width"], x.rows[0]["height"]) == (W, H)
    x.run(2, page=3); x.run(2, page=4); x.run(2, page=5); x.run(2, page=6)   # 快速翻頁
    x.run(20)
    new = x.kinds()[3:]
    assert [k[3] for k in new] == ["page"] and new[0][2] >= 163.0       # 中間的不存；離上一筆至少 10 秒
    assert x.w.status()["screen_files"] == 3 and x.w.status()["screen_shots"] == 4


def test_pause_then_same_page_registers_the_current_frame_again(tmp_path):
    """暫停之後畫面回來：就算看起來是同一頁也重新登記，而且用的是現在這一張（不是暫停前存的檔）。"""
    x = Steps(tmp_path)
    x.run(20, page=1)
    x.w.hold("pause"); x.w.hold("pause")
    grabs = x.src.grabs
    x.run(30)
    assert x.src.grabs == grabs and x.kinds()[-1] == (2, "off", 20.0, "pause") and x.w.state == "paused"
    x.w.release("pause")
    x.run(6)                                                             # 畫面和暫停前一模一樣：沿用同一個檔
    assert x.kinds()[-1][1] == "shot" and x.kinds()[-1][3] == "same" and x.rows[-1]["sha"] == x.rows[0]["sha"]
    assert x.files_on_disk() == ["0001.png"] and x.w.state == "on"
    x.w.hold("pause")
    x.src.tweak = True                                                   # 暫停期間畫面有一點點不一樣（偵測器看不出來）
    x.w.release("pause")
    x.run(15)                                                            # 離上一張至少 10 秒
    assert x.kinds()[-1][1] == "shot" and x.kinds()[-1][3] == "same"
    assert x.rows[-1]["sha"] != x.rows[0]["sha"] and x.files_on_disk() == ["0001.png", "0002.png"]


def test_two_holds_release_only_when_both_are_gone(tmp_path):
    x = Steps(tmp_path)
    x.run(10, page=1)
    x.w.hold("pause"); x.w.hold("nopanel")
    assert [k[1:] for k in x.kinds()] == [("shot", 3.0, "first"), ("off", 10.0, "pause")]   # 中斷記號只記一筆
    x.w.release("pause")
    assert x.w.paused and x.w.state == "paused" and x.w.status()["screen_hold"] == "面板沒有開著，先不擷取"
    x.run(5)
    assert len(x.rows) == 2
    x.w.release("nopanel")
    x.run(5)
    assert x.kinds()[-1][1] == "shot" and x.w.state == "on" and x.w.status()["screen_hold"] == ""


def test_lost_then_back_and_gone_stops_for_good(tmp_path):
    x = Steps(tmp_path)
    x.run(10, page=1)
    x.src.st = "minimized"
    x.run(4)
    assert x.w.state == "on" and len(x.rows) == 1
    x.run(1)
    assert x.w.state == "error" and "縮到最小" in x.w.error and x.kinds()[-1] == (2, "off", 15.0, "lost")
    x.run(20)
    assert len(x.rows) == 2 and x.w.skipped == 25
    x.src.st = "title"                                                   # 換成別的原因：只更新說明，不再記一筆中斷
    x.run(6)
    assert len(x.rows) == 2 and "標題" in x.w.error
    x.src.st = "ok"
    x.run(5, page=2)
    assert x.w.state == "on" and x.kinds()[-1][1] == "shot" and x.w.error == ""
    x.src.st = "gone"
    x.run(1)
    assert x.w.state == "stopped" and x.kinds()[-1][3] == "gone" and "關掉" in x.w.error and not x.src.opened
    grabs = x.src.grabs
    x.run(10)
    assert x.src.grabs == grabs                                          # 不會再抓，也不會去找別的視窗


def test_stop_capture_leaves_marker_and_never_grabs_again(tmp_path):
    x = Steps(tmp_path)
    x.run(10, page=1)
    x.w.stop("stop")
    assert x.kinds()[-1] == (2, "off", 10.0, "stop") and x.w.state == "stopped" and not x.src.opened
    x.w.stop("end")                                                      # 再停一次：不重複記
    grabs = x.src.grabs
    x.run(10, page=2)
    x.w.release("pause")
    x.run(10)
    assert x.src.grabs == grabs and len(x.rows) == 2


def test_grab_in_flight_when_paused_or_stopped_is_dropped(tmp_path):
    """暫停、停止不等正在抓的那一張；那一張抓完之後不登記，新寫的檔案也刪掉。"""
    x = Steps(tmp_path)
    x.run(10, page=1)
    real = x.src.grab

    def slow_then_pause():
        out = real()
        x.w.hold("pause")                 # 抓圖進行到一半，使用者按了暫停（真的會議裡是另一條執行緒）
        return out
    x.run(1, page=2)                      # 換頁了，還沒穩定
    x.src.grab = slow_then_pause
    x.run(1)
    assert x.kinds()[-1] == (2, "off", 12.0, "pause") and x.files_on_disk() == ["0001.png"]
    x.src.grab = real
    x.w.release("pause")
    x.run(5)
    assert x.kinds()[-1][1] == "shot" and x.files_on_disk() == ["0001.png", "0002.png"]

    def slow_then_stop():
        out = real()
        x.w.stop("stop")
        return out
    x.run(15, page=3)
    n, files = len(x.rows), x.files_on_disk()
    x.src.page, x.src.grab = 4, slow_then_stop
    x.run(3)
    assert x.kinds()[-1][1:] == ("off", x.rows[-1]["t"], "stop") and len(x.rows) == n + 1 and x.w.state == "stopped"
    assert x.files_on_disk() == files


def test_file_cap_stops_capture(tmp_path, monkeypatch):
    monkeypatch.setattr(screen_mod, "MAX_FILES", 2)
    x = Steps(tmp_path)

    def wait(sec):                        # 執行緒的迴圈，一秒一秒走：每 15 秒換一頁
        x.t += 1.0
        x.src.page = 1 + int(x.t // 15)
        return x.t > 200
    x.w.wait = wait
    x.w._loop()
    assert [k[1] for k in x.kinds()] == ["shot", "shot", "off"] and x.rows[-1]["reason"] == "cap"
    assert x.w.state == "stopped" and "2 張" in x.w.error and x.files_on_disk() == ["0001.png", "0002.png"]
    assert x.t < 60                       # 停了就離開迴圈


def test_covered_window_note(tmp_path):
    x = Steps(tmp_path)
    x.run(5, page=1)
    x.src.covered = True
    x.run(9)
    assert x.w.note == ""
    x.run(1)
    assert "蓋住" in x.w.note and x.w.state == "on"
    x.src.covered = False
    x.run(1)
    assert x.w.note == ""


def test_start_failure_reports_and_raises(tmp_path):
    s = st.Store(tmp_path / "m.db")
    seen = {}

    class Bad(FakeSource):
        def open(self):
            raise OSError("找不到這個視窗")
    ctl = ScreenControl(tmp_path, s, lambda r: r, lambda **kw: seen.update(kw), lambda: 0.0)
    try:
        with pytest.raises(OSError):
            ctl.start(Bad())
        assert seen["screen_state"] == "stopped" and "找不到" in seen["screen_error"] and not ctl.running
        ctl.stop("end")
        with pytest.raises(RuntimeError):
            ctl.start(FakeSource())
    finally:
        s.close()


def test_shrink_encode_sizes():
    big = np.repeat(np.repeat(page(3), 4, axis=0), 4, axis=1)            # 1920x1080
    f = shrink(big, 1280, 720)
    assert (f.width, f.height) == (1280, 720) and fits(1280, 720) and image_tokens(1280, 720) == 1196
    assert image_tokens(1920, 1080) == 2691 and fits(1920, 1080)
    data, media = encode(f)
    assert media == "image/png" and data[:8] == b"\x89PNG\r\n\x1a\n" and encode(shrink(big, 1280, 720))[0] == data
    noisy = np.random.default_rng(0).integers(0, 255, (360, 640, 4), dtype=np.uint8)
    data, media = encode(shrink(noisy, 1280, 720))
    assert media == "image/jpeg" and data[:3] == b"\xff\xd8\xff"
    assert (shrink(page(1), 1280, 720).width, shrink(page(1), 1280, 720).height) == (W, H)   # 不放大
    assert not fits(2600, 100) and fits(2560, 1440) and not fits(2576, 2576)
    e = encode_frame(np.repeat(np.repeat(page(2), 5, axis=0), 5, axis=1))   # 2400x1350 → 1920x1080
    assert (e["width"], e["height"]) == (1920, 1080)


def test_files_reject_bad_paths_and_missing_rows(tmp_path):
    from meeting_tool.analyzer import ScreenMissing
    files = ScreenFiles(tmp_path)
    data, media = encode(shrink(page(1), 1280, 720))
    row, fresh = files.save(data, media)
    assert fresh and files.save(data, media) == (row, False) and files.count == 1
    with pytest.raises(ValueError):
        files.save(b"not an image", "image/png")
    for bad in ("screens/../m.db", "../x.png", "screens/0001.exe", "other/0001.png"):
        with pytest.raises(ScreenMissing):
            files.resolve(bad)
    fresh_files = ScreenFiles(tmp_path, lambda i: None)                  # 沒有紀錄：不讀檔
    with pytest.raises(ScreenMissing):
        fresh_files.load({"id": 1, "sha": row["sha"]})
    assert ScreenFiles(tmp_path, lambda i: {**row, "id": i}).load({"id": 1, "sha": row["sha"]}) == (media, data)
    assert ScreenFiles(tmp_path)._count == 1                             # 重新開啟時編號接著往下


# ---- 哪一輪帶哪幾張 ----
def row(i, t, after=0, kind="shot", sha=None):
    return {"id": i, "kind": kind, "t": float(t), "after_round": float(after),
            "sha": (sha or f"h{i}") if kind == "shot" else "", "width": 1280, "height": 720}


def test_pick_rule():
    ids = lambda rows: [x["id"] for x in rows]
    shots = [row(1, 10), row(2, 40, 30), row(3, 70, 60)]
    assert ids(pick_screens(shots, 120, 118)) == [2, 3]
    assert ids(pick_screens(shots, 120, 60)) == [1, 2]                   # 這一輪最後一句講完之後才出現的不帶
    assert ids(pick_screens(shots, 60, 58)) == [1, 2]                    # 這一輪組輸入時還沒登記的不帶
    off = shots + [row(4, 100, 90, kind="off")]
    assert pick_screens(off, 120, 98) == []                              # 這一輪開始前就暫停／停止了：就算句子是之前講的也不帶
    assert ids(pick_screens(off, 90, 88)) == [2, 3]                      # 第 90 秒那一輪組好輸入之後才暫停：那一輪照常
    late = shots + [row(4, 100, 30, kind="off")]                         # 分析落後：第 100 秒暫停時，第 60 秒那一輪還沒組輸入
    assert pick_screens(late, 60, 58) == [] and pick_screens(late, 90, 88) == []
    assert ids(pick_screens(off + [row(5, 108, 90)], 120, 118)) == [5]   # 繼續之後新登記的才帶
    assert ids(pick_screens(shots + [row(4, 80, 60, sha="h2")], 120, 118, bad={"h2"})) == []   # 回到被退回的那一頁：一樣不帶
    assert ids(pick_screens(shots + [row(4, 80, 60)], 120, 118, bad={"h2"})) == [3, 4]


def new_meeting(llm=None, version=P3_6):
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    for k, v in {"title": "週會", "mode": "live", "llm": "script", "prompt_version": version}.items():
        s.set_meta(k, v)
    llm = llm or ScriptLLM()
    return mid, s, Pipeline(s, llm, version=version), llm


def reg(p, i, t, kind="shot", sha=None):
    """登記一筆（編號由 Pipeline 給，這裡核對是不是 i）。"""
    shot = {"kind": kind, "t": float(t), "reason": "page" if kind == "shot" else "pause"}
    if kind == "shot":
        shot.update(sha=sha or f"h{i}", width=1280, height=720, path=f"screens/{i:04d}.png", bytes=10, media_type="image/png")
    r = p.on_screen(shot)
    assert r["id"] == i
    return r


def replay_same(mid, src_store):
    """重播：每一輪的輸入雜湊、狀態、條目、截圖列都要和原本一樣；圖檔不複製。"""
    calls = [(c["round_t"], c["input_hash"], c["status"]) for c in src_store.llm_calls()]
    segs, items, shots = src_store.segments(), src_store.items(), src_store.screenshots()
    src_store.close()
    rb = build("replay", source_id=mid)
    try:
        run_replay(segs, rb.pipeline)
        assert [(c["round_t"], c["input_hash"], c["status"]) for c in rb.store.llm_calls()] == calls
        assert compare_items(items, rb.store.items()) and rb.store.screenshots() == shots
        if shots:
            assert rb.store.meta()["screens_from"] == str(mid)
        assert not (st.meeting_db(rb.meeting_id).parent / "screens").exists()
        return rb.meeting_id
    finally:
        rb.close()


def test_rounds_pause_end_and_replay():
    mid, s, p, llm = new_meeting()
    sc = lambda i: [x["id"] for x in llm.inputs[i].get("screens", [])]
    for i, t in enumerate((2, 12, 22), 1):
        p.on_segment({**seg(i, t), "final_t": t + 5.0})
    reg(p, 1, 5); reg(p, 2, 20)
    p.tick(30.0)
    assert sc(0) == [1, 2] and llm.inputs[0]["screens"][0] == {"id": 1, "t": 5.0, "sha": "h1", "w": 1280, "h": 720}
    assert "path" not in json.dumps(llm.inputs[0])                       # 輸入只有編號、時間、雜湊值、大小
    for i, t in enumerate((32, 42, 50), 4):
        p.on_segment({**seg(i, t), "final_t": t + 5.0})
    reg(p, 3, 58, kind="off")                                            # 第 58 秒暫停
    assert [x["after_round"] for x in s.screenshots()] == [0.0, 0.0, 30.0]
    p.tick(60.0)
    assert "screens" not in llm.inputs[1]                                # 暫停前講的話，這一輪也不帶
    reg(p, 4, 70, sha="h2")                                              # 繼續後畫面回到第 2 張那一頁
    for i, t in enumerate((72, 80), 7):
        p.on_segment({**seg(i, t), "final_t": t + 5.0})
    p.tick(90.0)
    assert sc(2) == [4] and llm.inputs[2]["screens"][0]["sha"] == "h2"
    p.on_segment({**seg(9, 100), "final_t": 105.0})
    reg(p, 5, 110, kind="off")                                           # 結束會議
    p.flush_rounds(120.0)
    assert "screens" not in llm.inputs[3]                                # 結束之後的收尾輪不帶
    assert all("screens" not in i for i in llm.dedup_inputs)             # 只有分析帶截圖
    uses = s.screen_uses()
    assert [(u["t"], u["ids"], u["status"]) for u in uses] == [(30.0, [1, 2], "ok"), (90.0, [4], "ok")]
    replay_same(mid, s)


class RefLLM(ScriptLLM):
    def analyze(self, inp, h):
        res = super().analyze(inp, h)
        d = json.loads(res.raw)
        if inp.get("screens"):
            d["items"][0]["project_ref"] = screen_ref(inp["screens"][-1]["id"])
            d["items"][1]["project_ref"] = screen_ref(999)
        return LLMResult(json.dumps(d, ensure_ascii=False), res.model, res.usage)


def test_screen_ref_is_checked_and_guard_drops_long_secret_or_screen_only_items():
    mid, s, p, llm = new_meeting(RefLLM())
    p.on_segment(seg(1, 2)); reg(p, 1, 3)
    r = p.tick(30.0)
    assert [i["project_ref"] for i in r["items"] if i["block"] != "tech"] == ["畫面#1"] and r["filter_stats"]["bad_ref"] == 1

    class Leaky(ScriptLLM):
        def analyze(self, inp, h):
            d = json.loads(super().analyze(inp, h).raw)
            d["items"][0]["text"] = "畫面上寫 password = hunter2hunter2 可以拿來登入"
            d["items"][1]["text"] = "長" * 201
            d["terms"][0]["gloss"] = "token 是 sk-ant-api03-" + "x" * 40
            return LLMResult(json.dumps(d, ensure_ascii=False), "script", {})
    p.llm = Leaky()
    p.on_segment(seg(2, 32))
    r = p.tick(60.0)
    assert [i for i in r["items"] if i["block"] != "tech"] == []
    assert r["filter_stats"]["secret"] == 1 and r["filter_stats"]["too_long"] == 1
    assert not any("sk-ant" in i["text"] for i in r["items"])            # 名詞小卡也擋

    class OldSeg(ScriptLLM):                                             # 帶了截圖的輪次：來源句不是這一輪新的
        def analyze(self, inp, h):
            d = json.loads(super().analyze(inp, h).raw)
            d["items"][0]["source_seg"] = 1
            return LLMResult(json.dumps(d, ensure_ascii=False), "script", {})
    p.llm = OldSeg()
    reg(p, 2, 61)
    p.on_segment(seg(3, 62))
    r = p.tick(90.0)
    assert r["filter_stats"].get("no_seg") == 1 or r["filter_stats"].get("bad_seg") == 1
    s.close()


def test_catchup_rounds_never_carry_screens_and_replay():
    mid, s, p, _ = new_meeting(OutageLLM())
    llm = p.llm
    for r in range(1, 13):
        reg(p, r, (r - 1) * 30 + 5)                                      # 每一輪之前都有新的一頁
        for j in range(3):
            p.on_segment(seg((r - 1) * 3 + j + 1, (r - 1) * 30 + j * 10))
        llm.offline = r in range(2, 9)
        p.tick(r * 30.0)
    assert any("catchup" in c for c in llm.calls)
    assert all("screens" not in c for c in llm.calls if "catchup" in c)
    assert all(c.get("screens") for c in llm.calls if "catchup" not in c)
    assert p._screens_bad == set()                                       # 斷網不算退回
    assert {u["status"] for u in s.screen_uses()} == {"ok", "failed"}      # 斷網：試著送了但沒成功（不確定有沒有送到）
    replay_same(mid, s)


def test_rejected_screens_are_not_resent_and_replay():
    class Refuse(ScriptLLM):
        def analyze(self, inp, h):
            self.inputs.append(inp)
            if any(x["sha"] in ("h1", "h2") for x in inp.get("screens", [])):
                return LLMResult("{壞掉", "script", {})
            self.inputs.pop()
            return super().analyze(inp, h)
    mid, s, p, llm = new_meeting(Refuse())
    reg(p, 1, 3); reg(p, 2, 9)
    out = []
    for r in range(1, 5):
        p.on_segment(seg(r, (r - 1) * 30 + 12))
        if r == 3:
            reg(p, 3, 70, sha="h1")                                      # 回到被退回的那一頁
        if r == 4:
            reg(p, 4, 100)
        res = p.tick(r * 30.0)
        out.append((res["status"].split(":")[0], [x["id"] for x in llm.inputs[-1].get("screens", [])]))
    assert out == [("bad_output", [1, 2]), ("ok", []), ("ok", []), ("ok", [4])] and p.status["screen_rejected"] == 2
    assert s.screen_uses()[0]["status"] == "failed"
    replay_same(mid, s)


def test_late_round_after_pause_carries_nothing_and_replays():
    mid, s, p, llm = new_meeting()
    p.on_segment({**seg(1, 2), "final_t": 7.0}); reg(p, 1, 5)
    p.tick(30.0)
    p.on_segment({**seg(2, 40), "final_t": 45.0}); reg(p, 2, 41)
    p.on_segment({**seg(3, 70), "final_t": 75.0}); reg(p, 3, 71)
    reg(p, 4, 100, kind="off")           # 第 100 秒按暫停；第 60、90 秒那兩輪因為前面的呼叫太慢還沒組輸入
    p.tick(60.0); p.tick(90.0)
    assert ["screens" in x for x in llm.inputs] == [True, False, False]
    assert [x["after_round"] for x in s.screenshots()] == [0.0, 30.0, 30.0, 30.0]
    reg(p, 5, 130)
    p.on_segment({**seg(4, 132), "final_t": 137.0})
    p.tick(150.0)
    assert [x["id"] for x in llm.inputs[3]["screens"]] == [5]
    replay_same(mid, s)


def test_claude_request_shape_and_missing_file():
    mid, s, p, _ = new_meeting()
    folder = st.meeting_db(mid).parent
    files = ScreenFiles(folder, s.screenshot)
    f = shrink(page(1), 1280, 720)
    data, media = encode(f)
    r1, _ = files.save(data, media)
    p.on_screen({"kind": "shot", "t": 3.0, "width": f.width, "height": f.height, "reason": "first", **r1})
    p.on_screen({"kind": "shot", "t": 9.0, "width": f.width, "height": f.height, "reason": "same", **r1})
    p.on_segment(seg(1, 12))
    p.tick(30.0)
    inp = p.llm.inputs[0]
    assert [x["id"] for x in inp["screens"]] == [1, 2] and "media" not in json.dumps(inp)
    c = FakeClient(json.dumps({"items": [], "terms": [], "lookups": []}))
    real = ClaudeLLM(c)
    real.screens = ScreenFiles(folder, s.screenshot)                      # 新的一份：一定從硬碟讀
    real.analyze(inp, "h")
    content = c.kw["messages"][0]["content"]
    assert [b["type"] for b in content] == ["text", "text", "image", "text", "image", "text"]
    assert content[2]["source"]["media_type"] == "image/png" and "cache_control" not in content[2]
    assert sum("cache_control" in b for b in content) + sum("cache_control" in b for b in c.kw["system"]) <= 4
    assert "畫面#1" in content[1]["text"] and "畫面#2" in content[3]["text"]
    assert c.kw["system"][0]["text"] == SYSTEM_P36
    (folder / r1["path"]).unlink()
    real.screens = ScreenFiles(folder, s.screenshot)
    with pytest.raises(Exception, match="讀不到"):
        real.analyze(inp, "h")
    no_files = ClaudeLLM(c)                                               # 沒有接上截圖檔（例如重播時誤用真的模型）：不送
    with pytest.raises(Exception, match="截圖"):
        no_files.analyze(inp, "h")
    replay_same(mid, s)                                                   # 圖檔刪掉之後照樣能重播


def test_lookups_must_be_grounded_when_round_had_screens():
    inp = {"context": [{"text": "我們昨天談到 retry policy"}], "segments": [{"text": "這邊的 Backoff 設定"}]}
    assert grounded_lookups(["backoff", "password", "docs/guide/0002.md", "retry policy"], inp, "docs/guide/0002.md\nsrc/app.py") \
        == ["backoff", "docs/guide/0002.md", "retry policy"]


def test_older_versions_unchanged():
    mid, s, p, llm = new_meeting(version=P3_4)
    reg(p, 1, 3)
    p.on_segment(seg(1, 5))
    p.tick(30.0)
    assert "screens" not in llm.inputs[0]
    s.close()


# ---- 即時會議整條接起來：真的開執行緒，暫停、結束、重播 ----
def test_live_meeting_with_screen_and_replay(tmp_path):
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())                                         # 30.7 秒
    src = FakeSource()
    fast = Params(min_gap=3.0, settle=1.0)
    llm = RefLLM()
    built = build_live(devices=capture.FileSet({"sys": wav}), recognize=FakeRecognizer(), now=MeetingClock(20.0),
                       title="測試", llm=llm, segmenter_factory=seg_factory, screen_send=True,
                       screen_kw={"poll_sec": 0.01, "params": fast})
    runner, p = built.runner, built.pipeline
    assert p.version == P3_6 and built.store.meta()["screen_send"] == "1"
    runner.start()
    try:
        runner.start_screen(src, {"crop": [0, 0, 0, 10]})
        assert src.opened and wait_for(lambda: p.status["screen_shots"] >= 1)
        src.page = 2
        assert wait_for(lambda: p.status["screen_shots"] >= 2)
        assert runner.pause() is not None and p.status["screen_state"] == "paused"
        grabs = src.grabs
        src.page = 3
        time.sleep(0.4)
        assert src.grabs == grabs and built.store.screenshots()[-1]["reason"] == "pause"
        assert runner.resume() is not None and wait_for(lambda: built.store.screenshots()[-1]["kind"] == "shot")
        assert runner.asr.devices.done.wait(30)
        assert wait_for(lambda: p.status["rounds"] >= 1)
    finally:
        ok = finish_live(built)
    try:
        assert ok and not src.opened and p.status["screen_state"] == "stopped"
        shots = built.store.screenshots()
        assert shots[-1]["kind"] == "off" and shots[-1]["reason"] == "end"
        acts = [a for a in built.store.actions() if a["kind"].startswith("screen")]
        assert acts[0]["payload"] == {"window": "測試視窗", "crop": [0, 0, 0, 10]}
        inputs = [json.loads(c["input"]) for c in built.store.llm_calls(with_io=True)]
        assert all(i["prompt_version"] == P3_6 for i in inputs)
        assert all("screens" not in i for i in llm.dedup_inputs)
        folder = st.meeting_db(built.meeting_id).parent
        log_lines = (folder / "screen_detect.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(log_lines) > 5 and "frac_ref" in json.loads(log_lines[-1])
        n_with = sum(bool(i.get("screens")) for i in inputs)
        mid, store = built.meeting_id, built.store
        segs, items = store.segments(), store.items()
        calls = [(c["round_t"], c["input_hash"]) for c in store.llm_calls()]
    finally:
        built.close()
    for f in folder.rglob("*"):                                          # 視窗標題沒有存在任何地方
        if f.is_file():
            assert SECRET_TITLE.encode("utf-8") not in f.read_bytes(), f.name
    rb = build("replay", source_id=mid)
    try:
        run_replay(segs, rb.pipeline)
        assert [(c["round_t"], c["input_hash"]) for c in rb.store.llm_calls()] == calls
        assert compare_items(items, rb.store.items()) and rb.store.screenshots() == shots
    finally:
        rb.close()
    print("rounds", len(inputs), "with screens", n_with, "shots", [(x["id"], x["kind"], x["reason"]) for x in shots])


def test_local_only_capture_sends_nothing(tmp_path):
    """沒選「截圖可以送給 Claude」：照樣擷取、存檔，但分析的輸入不帶截圖，版本也不是 p3-6。"""
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    src, llm = FakeSource(), ScriptLLM()
    built = build_live(devices=capture.FileSet({"sys": wav}), recognize=FakeRecognizer(), now=MeetingClock(20.0),
                       llm=llm, segmenter_factory=seg_factory, screen_kw={"poll_sec": 0.01, "params": Params(min_gap=3.0, settle=1.0)})
    runner, p = built.runner, built.pipeline
    assert p.version != P3_6 and not p.status["screen_send"] and not hasattr(llm, "screens")
    runner.start()
    try:
        runner.start_screen(src)
        assert wait_for(lambda: p.status["screen_shots"] >= 1)
        assert runner.asr.devices.done.wait(30)
    finally:
        finish_live(built)
    try:
        assert built.store.screenshots()[0]["kind"] == "shot" and llm.inputs
        assert all("screens" not in i for i in llm.inputs)
    finally:
        built.close()


# ---- 伺服器：預覽、同意、開始、停止、取圖、沒有面板時停住 ----
class FakeCapture:
    def __init__(self):
        self.made = []

    def windows(self):
        return [{"hwnd": 101, "title": SECRET_TITLE + " - 會議", "exe": "meet.exe", "w": W, "h": H}]

    tabbed = False

    def source(self, hwnd, crop):
        s = CroppedSource()
        s.describe, s.crop, s.tabbed = "meet.exe", crop, self.tabbed
        self.made.append(s)
        return s


class CroppedSource(FakeSource):
    """和 wincap.WindowSource 一樣，抓到的畫面照使用者選的比例裁掉。"""
    crop = None

    def grab(self):
        frame, st_ = super().grab()
        return (screen_mod.crop_rel(frame, self.crop) if frame is not None else None), st_


def test_server_screen_endpoints(tmp_path, monkeypatch, caplog):
    import logging

    from fastapi.testclient import TestClient

    from meeting_tool import server as server_mod
    from meeting_tool.server import create_app

    caplog.set_level(logging.INFO)
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    cap = FakeCapture()
    app = create_app(8765, "t0ken", recognizer_factory=lambda lang: FakeRecognizer(),
                     devices_factory=lambda sources: capture.FileSet({"sys": wav}),
                     clock_factory=lambda: MeetingClock(3.0), live_kw={"segmenter_factory": seg_factory},
                     cloud_factory=lambda: (RefLLM(), FakeTranslate()), screen_capture=cap,
                     screen_kw={"poll_sec": 0.02, "params": Params(min_gap=2.0, settle=0.5)})
    H_ = {"X-Token": "t0ken"}
    c = TestClient(app, base_url="http://127.0.0.1:8765")
    state = app.state.app

    def running():
        return c.get("/api/snapshot", headers=H_).json()["status"]["running"]

    with c:
        assert c.get("/api/screen/windows").status_code in (401, 403)   # 沒有通行碼
        r = c.get("/api/screen/windows", headers=H_)
        assert r.json()["windows"][0]["hwnd"] == 101 and r.headers["cache-control"] == "no-store"
        assert c.post("/api/screen/preview", json={"hwnd": 999}, headers=H_).status_code == 400   # 不在清單上
        assert c.post("/api/screen/preview", json={"hwnd": 101, "crop": [50, 0, 0, 0]}, headers=H_).status_code == 400
        pv = c.post("/api/screen/preview", json={"hwnd": 101, "crop": [0, 0, 0, 20]}, headers=H_)
        assert pv.status_code == 200 and c.post("/api/screen/preview", json={"hwnd": 101}, headers=H_).status_code == 429
        pv = pv.json()
        assert pv["window"] == "meet.exe" and pv["w"] == int(W * 0.8) and pv["tokens"] > 0 and pv["notes"]   # 小視窗提醒
        img = c.get(f"/api/screen/preview/{pv['preview_id']}", headers=H_)
        assert img.content[:8] == b"\x89PNG\r\n\x1a\n" and img.headers["x-content-type-options"] == "nosniff"
        assert c.get("/api/screen/preview/nope", headers=H_).status_code == 404
        assert c.post("/api/screen/start", json={"preview_id": pv["preview_id"], "agreed": True, "send": True},
                      headers=H_).status_code == 409
        assert c.post("/api/screen/start", json={"preview_id": pv["preview_id"], "agreed": True}, headers=H_).status_code == 422
        monkeypatch.setattr(server_mod, "PREVIEW_GAP", 0.0)
        # 丟掉預覽：只丟指定的那一次；過期的預覽不再給
        pv_x = c.post("/api/screen/preview", json={"hwnd": 101}, headers=H_).json()
        c.post("/api/screen/preview/drop", json={"preview_id": pv["preview_id"]}, headers=H_)   # 舊的那一次：不影響新的
        assert c.get(f"/api/screen/preview/{pv_x['preview_id']}", headers=H_).status_code == 200
        c.post("/api/screen/preview/drop", json={"preview_id": pv_x["preview_id"]}, headers=H_)
        assert c.get(f"/api/screen/preview/{pv_x['preview_id']}", headers=H_).status_code == 404 and state.preview is None
        pv_x = c.post("/api/screen/preview", json={"hwnd": 101}, headers=H_).json()
        monkeypatch.setattr(server_mod, "PREVIEW_SEC", -1)
        assert c.get(f"/api/screen/preview/{pv_x['preview_id']}", headers=H_).status_code == 404 and state.preview is None
        monkeypatch.setattr(server_mod, "PREVIEW_SEC", 120)
        # 瀏覽器這類自己畫分頁列的視窗：提醒裁掉上方
        type(cap).tabbed = True
        try:
            notes = c.post("/api/screen/preview", json={"hwnd": 101}, headers=H_).json()["notes"]
            assert any("分頁列" in n for n in notes)
            assert not any("分頁列" in n for n in c.post("/api/screen/preview", json={"hwnd": 101, "crop": [15, 0, 0, 0]},
                                                         headers=H_).json()["notes"])
        finally:
            type(cap).tabbed = False
        pv = c.post("/api/screen/preview", json={"hwnd": 101, "crop": [0, 0, 0, 20]}, headers=H_).json()   # 會議開始前預覽

        # 截圖可以送出的會議
        assert c.post("/api/live/start", json={"sources": ["sys"], "analysis": "none", "screen_send": True},
                      headers=H_).status_code == 400
        mid = c.post("/api/live/start", json={"sources": ["sys"], "screen_send": True}, headers=H_).json()["meeting_id"]
        assert c.post("/api/screen/start", json={"preview_id": pv["preview_id"], "send": True}, headers=H_).status_code == 400   # 沒勾同意
        assert c.post("/api/screen/start", json={"preview_id": "x", "agreed": True, "send": True}, headers=H_).status_code == 400
        r = c.post("/api/screen/start", json={"preview_id": pv["preview_id"], "agreed": True, "send": False}, headers=H_)
        assert r.status_code == 409 and "同意" in r.json()["detail"]      # 同意的是「存在本機」，這場會送出：要重新勾
        r = c.post("/api/screen/start", json={"preview_id": pv["preview_id"], "agreed": True, "send": True}, headers=H_)
        assert r.status_code == 200 and r.json() == {"ok": True, "window": "meet.exe", "send": True}
        assert c.post("/api/screen/start", json={"preview_id": pv["preview_id"], "agreed": True, "send": True},
                      headers=H_).status_code == 400
        assert cap.made[-1].crop == (0, 0, 0, 0.2)
        pv_in = c.post("/api/screen/preview", json={"hwnd": 101}, headers=H_).json()   # 會議中預覽、沒用：會議結束就丟掉
        assert wait_for(lambda: (c.get("/api/snapshot", headers=H_).json()["status"].get("screen_shots") or 0) >= 1, 10)
        shot = c.get("/api/snapshot", headers=H_).json()["screens"][0]
        got = c.get(f"/api/screens/{shot['id']}", headers=H_)
        assert got.status_code == 200 and got.headers["content-type"] == "image/png" and got.headers["cache-control"] == "no-store"
        assert c.get("/api/screens/999", headers=H_).status_code == 404
        assert c.get("/api/screens/..%2Fm.db", headers=H_).status_code in (404, 422)
        assert c.post("/api/screen/stop", headers=H_).json() == {"stopped": True}
        assert c.post("/api/screen/stop", headers=H_).json() == {"stopped": False}
        assert wait_for(lambda: not running(), 30)
        assert wait_for(lambda: state.preview is None, 10)
        assert c.get(f"/api/screen/preview/{pv_in['preview_id']}", headers=H_).status_code == 404
        snap = c.get("/api/snapshot", headers=H_).json()
        assert snap["status"]["screen_send"] and snap["screens"][-1]["kind"] == "off"
        assert c.post("/api/screen/stop", headers=H_).status_code == 409
        folder = st.meeting_db(mid).parent
        (folder / shot["path"]).write_bytes(b"\x89PNG\r\n\x1a\n changed")  # 檔案被改過：不給
        assert c.get(f"/api/screens/{shot['id']}", headers=H_).status_code == 404

        # 只存本機的會議；面板早就關了（沒有 WebSocket 連著）：開始擷取時先停住，面板連上才開始
        state.nopanel_sec = 0.3
        mid2 = c.post("/api/live/start", json={"sources": ["sys"], "analysis": "none"}, headers=H_).json()["meeting_id"]
        time.sleep(0.8)
        pv2 = c.post("/api/screen/preview", json={"hwnd": 101}, headers=H_).json()
        r = c.post("/api/screen/start", json={"preview_id": pv2["preview_id"], "agreed": True, "send": False}, headers=H_)
        assert r.json()["send"] is False
        st_ = c.get("/api/snapshot", headers=H_).json()["status"]
        assert st_["screen_state"] == "paused" and st_["screen_hold"] == "面板沒有開著，先不擷取"
        with c.websocket_connect("/ws", headers={"host": "127.0.0.1:8765"}) as ws:
            ws.send_text("t0ken")
            assert ws.receive_json()["type"] == "snapshot"
            assert wait_for(lambda: c.get("/api/snapshot", headers=H_).json()["status"]["screen_state"] == "on", 5)
            assert wait_for(lambda: c.get("/api/snapshot", headers=H_).json()["status"]["screen_shots"] >= 1, 5)
        assert wait_for(lambda: c.get("/api/snapshot", headers=H_).json()["status"]["screen_state"] == "paused", 5)
        assert wait_for(lambda: not running(), 30)
        assert [x["reason"] for x in c.get("/api/snapshot", headers=H_).json()["screens"] if x["kind"] == "off"] == ["nopanel"]   # 結束時已經停住了，不重複記
        pv3 = c.post("/api/screen/preview", json={"hwnd": 101}, headers=H_).json()   # 會議開始前預覽，那場沒用：結束就丟掉
        assert c.post("/api/live/start", json={"sources": ["sys"], "analysis": "none"}, headers=H_).status_code == 200
        assert wait_for(lambda: not running(), 30)
        assert wait_for(lambda: state.preview is None, 10)
        assert c.get(f"/api/screen/preview/{pv3['preview_id']}", headers=H_).status_code == 404
    for m in (mid, mid2):                                                # 視窗標題沒有存在任何地方
        for f in st.meeting_db(m).parent.rglob("*"):
            if f.is_file():
                assert SECRET_TITLE.encode("utf-8") not in f.read_bytes(), f.name
    assert not any(SECRET_TITLE in rec.getMessage() for rec in caplog.records)


def test_server_refuses_screens_to_other_hosts(tmp_path):
    from fastapi.testclient import TestClient

    from meeting_tool.server import create_app

    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())

    def proxied():
        llm = ScriptLLM()
        llm.client = SimpleNamespace(base_url="https://proxy.example.com/v1/")
        return llm, FakeTranslate()
    app = create_app(8765, "t0ken", recognizer_factory=lambda lang: FakeRecognizer(),
                     devices_factory=lambda sources: capture.FileSet({"sys": wav}),
                     clock_factory=lambda: MeetingClock(20.0), live_kw={"segmenter_factory": seg_factory}, cloud_factory=proxied)
    H_ = {"X-Token": "t0ken"}
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        r = c.post("/api/live/start", json={"sources": ["sys"], "screen_send": True}, headers=H_)
        assert r.status_code == 400 and "proxy.example.com" in r.json()["detail"]
        assert c.post("/api/live/start", json={"sources": ["sys"]}, headers=H_).status_code == 200   # 不送截圖就照常
        assert wait_for(lambda: not c.get("/api/snapshot", headers=H_).json()["status"]["running"], 30)


# ---- 隱私：沒用到就不載入；只抓選的那個視窗 ----
def test_screen_modules_are_not_loaded_unless_used():
    code = ("import sys, meeting_tool.server, meeting_tool.build, meeting_tool.replay, meeting_tool.claude, meeting_tool.live; "
            "print(sorted(m for m in sys.modules if m in ('meeting_tool.screen', 'meeting_tool.wincap', 'meeting_tool.screen_detect')))")
    out = subprocess.run([sys.executable, "-X", "utf8", "-c", code], capture_output=True, text=True, cwd=ROOT,
                         env={**os.environ, "PYTHONPATH": str(ROOT)}, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"


def test_wincap_never_reads_the_screen():
    src = (ROOT / "meeting_tool" / "wincap.py").read_text(encoding="utf-8")
    for bad in ("GetDesktopWindow", "GetDC", "GetWindowDC", "CreateDC", "BitBlt", "StretchBlt", "CAPTUREBLT", "GetShellWindow"):
        assert bad not in src, bad
    assert "PW_CLIENTONLY | PW_RENDERFULLCONTENT" in src


@pytest.mark.skipif(sys.platform != "win32", reason="只有 Windows")
def test_wincap_refuses_real_windows_in_tests(monkeypatch):
    from meeting_tool import wincap
    monkeypatch.delenv("MEETING_TOOL_SCREEN_TEST", raising=False)
    with pytest.raises(wincap.CaptureError):
        wincap.list_windows()
    with pytest.raises(wincap.CaptureError):
        wincap.WindowSource(1)


@pytest.mark.skipif(sys.platform != "win32" or os.environ.get("MEETING_TOOL_SCREEN_TEST") != "1",
                    reason="要設 MEETING_TOOL_SCREEN_TEST=1 才會開測試視窗、真的擷取")
def test_real_window_capture_on_fake_slides(tmp_path):
    """對自己開的假投影片視窗（另一個行程）真的擷取：換頁會存、被蓋住照樣抓得到、標題變了先停、關掉就停止。"""
    from meeting_tool import wincap
    p = subprocess.Popen([sys.executable, "-X", "utf8", str(ROOT / "tests" / "helpers" / "fake_window.py"), "測試投影片 A"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")

    def cmd(x):
        p.stdin.write(x + "\n")
        p.stdin.flush()
        assert p.stdout.readline().strip() == "ok"

    try:
        hwnd = int(p.stdout.readline().split()[1])
        time.sleep(0.5)
        assert any(w["hwnd"] == hwnd for w in wincap.list_windows())
        src = wincap.WindowSource(hwnd)
        assert src.describe.lower().startswith("python")
        rows, t0 = [], time.monotonic()
        w = ScreenWatcher(src, ScreenFiles(tmp_path), lambda: time.monotonic() - t0, lambda r: rows.append(r) or r,
                          poll_sec=0.2, params=Params(min_gap=1.0, settle=0.6))
        w.start()
        try:
            assert wait_for(lambda: len(rows) == 1, 10) and (rows[0]["width"], rows[0]["height"]) == (960, 540)
            cmd("page 2")
            assert wait_for(lambda: len(rows) == 2, 10) and rows[1]["sha"] != rows[0]["sha"]
            cmd("cover on")                                              # 被另一個視窗完全蓋住
            cmd("page 3")
            assert wait_for(lambda: len(rows) == 3, 10)                  # 照樣抓得到它自己的內容
            assert wait_for(lambda: "蓋住" in w.note, 10)
            cmd("cover off")
            cmd("title 別的分頁")
            assert wait_for(lambda: w.state == "error" and "標題" in w.error, 10) and rows[-1]["kind"] == "off"
            cmd("title 測試投影片 A")
            assert wait_for(lambda: w.state == "on" and rows[-1]["kind"] == "shot", 10)
            cmd("iconify")
            assert wait_for(lambda: w.state == "error" and "縮到最小" in w.error, 10)
            cmd("restore")
            assert wait_for(lambda: w.state == "on" and rows[-1]["kind"] == "shot", 10)   # 回來之後重新登記現在這一頁
            p.stdin.write("quit\n")
            p.stdin.flush()
            p.wait(10)
            assert wait_for(lambda: w.state == "stopped" and "關掉" in w.error, 10) and rows[-1]["reason"] == "gone"
        finally:
            w.stop("end")
    finally:
        if p.poll() is None:
            p.kill()
