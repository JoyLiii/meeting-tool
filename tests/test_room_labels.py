"""手機在現場收音的標示：來源 room 是整間的聲音，不是「我」也不是「對方」。

- 匯出：收音寫「現場（手機收音）」，逐字稿不加「我：」「對方：」；中斷那一行寫「手機收音中斷」，不寫成暫停。
- 會後摘要：用「分不出是誰說的」那段說明（mic_only），中斷寫成「手機收音中斷，這段沒有錄到」。
- 提問、重點彙整：只有送出 room 句子的會議，逐字稿前面多一行說明；電腦收音的會議送出的內容一個字都不變
  （另見 test_frozen_inputs，那裡的數字沒有改）。
- 每輪分析、翻譯：送出的內容本來就不看來源，room 也一樣，不必改。
- 重複偵測不比對 room。
- 面板（index.html）：room 的句子有自己的 class、不加「我：」；暫停列依來源寫。用 node 跑面板裡的函式。

全部用假的連線與暫存資料夾，不連網、不開裝置、不碰 data 資料夾。
"""
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from meeting_tool import export as ex
from meeting_tool import store as st
from meeting_tool import summary as sm
from meeting_tool.analyzer import P3_4, Pipeline
from meeting_tool.asr import make_segment
from meeting_tool.ask import Asker
from meeting_tool.build import attach_recap
from meeting_tool.claude import ROOM_NOTE, ClaudeLLM, render_ask, render_recap, render_summary, render_translate, \
    render_user
from meeting_tool.live import DupFinder

INDEX = Path(__file__).resolve().parent.parent / "meeting_tool" / "static" / "index.html"
GAP_TEXT = "〔手機收音中斷 40 秒（來電、Siri 或其他程式中斷），這段沒有錄到〕"   # live.py 寫進逐字稿的那一行


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETING_TOOL_DATA", str(tmp_path / "data"))
    return tmp_path


LINES = ["大家好，今天這堂課講資料庫的索引，先複習上週的 B-tree。",
         "索引建在常常查詢的欄位上，寫入會變慢一點，這是取捨。",
         "我想問一下，複合索引的欄位順序有差嗎？",
         "有差，最左邊的欄位要是最常拿來篩選的，不然用不到索引。",
         "下週三前大家把作業交上來，作業是幫範例資料表設計索引。"]


def gap(seg_id, t0, t1, text=GAP_TEXT):
    """手機收音中斷：和 LiveASR._pause_marker 一樣，kind 是 pause、cut_reason 是 gap。"""
    return {**make_segment(seg_id, "room", t0, t1, text, "gap"), "kind": "pause"}


def phone_pause(seg_id, t0, t1):
    """手機按的暫停：一般的暫停那一行。"""
    return {**make_segment(seg_id, "room", t0, t1, "〔暫停 30 秒，這段時間沒有收音〕", "paused"), "kind": "pause"}


def make_meeting(lines, extra=(), marks=()):
    """lines 是（來源, 文字）；每句 10 秒一句。"""
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    try:
        s.set_meta("title", "資料庫課")
        s.set_meta("mode", "live")
        s.set_meta("llm", "none")
        s.set_meta("started_at", "2026-12-22T06:00:00+00:00")
        for i, (src, text) in enumerate(lines):
            s.add_segment(make_segment(i + 1, src, i * 10.0, i * 10.0 + 8.0, text))
        for seg in extra:
            s.add_segment(seg)
        for t, note in marks:
            s.add_action("mark", {"note": note}, t)
    finally:
        s.close()
    return mid


def room_meeting():
    return make_meeting([("room", x) for x in LINES], extra=[gap(90, 300.0, 340.0), phone_pause(91, 360.0, 390.0)],
                        marks=[(25.0, "欄位順序")])


# ---- 匯出 ----
def test_export_room_meeting_has_no_speaker_labels_and_names_the_phone():
    md = ex.render_markdown(room_meeting())
    assert "收音：現場（手機收音）" in md
    assert "我：" not in md and "對方：" not in md
    assert "- [00:20] 我想問一下，複合索引的欄位順序有差嗎？" in md     # 句子裡自己說「我」的照原文，不加標示
    assert "> [00:20] 我想問一下" in md                                  # ★ 標記下面引用的逐字稿也一樣
    assert "- 〔05:00–05:40 手機收音中斷（來電、Siri 或其他程式中斷），這段沒有錄到〕" in md
    assert "05:00–05:40 暫停" not in md
    assert "- 〔06:00–06:30 暫停，這段時間沒有收音〕" in md               # 手機按的暫停照樣是暫停


def test_export_never_labels_room_lines_and_reason_is_optional():
    """room 只能單獨選；就算和別的來源同一場（舊資料、手動合併），room 的句子也不標「我」「對方」。"""
    mid = make_meeting([("room", "現場的一句話"), ("sys", "系統音訊的一句話"), ("mic", "麥克風的一句話")],
                       extra=[gap(90, 100.0, 130.0, text="〔手機收音中斷〕")])
    md = ex.render_markdown(mid)
    assert "收音：我（麥克風）、現場（手機收音）、對方（系統音訊）" in md
    assert "- [00:00] 現場的一句話" in md and "- [00:10] 對方：系統音訊的一句話" in md and "- [00:20] 我：麥克風的一句話" in md
    assert "- 〔01:40–02:10 手機收音中斷，這段沒有錄到〕" in md           # 讀不出原因就不寫原因


def test_export_pc_meeting_is_unchanged():
    mid = make_meeting([("sys", "對方說的話"), ("mic", "我說的話")],
                       extra=[{**make_segment(90, "sys", 100.0, 130.0, "〔暫停 30 秒，這段時間沒有收音〕", "paused"),
                               "kind": "pause"}])
    md = ex.render_markdown(mid)
    assert "收音：我（麥克風）、對方（系統音訊）" in md and "現場" not in md and "手機" not in md
    assert "- [00:00] 對方：對方說的話" in md and "- [00:10] 我：我說的話" in md
    assert "- 〔01:40–02:10 暫停，這段時間沒有收音〕" in md


# ---- 會後摘要 ----
def test_summary_input_room_meeting_cannot_tell_who_and_gap_is_not_a_pause():
    s = st.Store(st.meeting_db(room_meeting()), readonly=True)
    try:
        inp = sm.build_input(s)
    finally:
        s.close()
    assert inp["mic_only"] is True
    assert inp["gaps"] == [{"kind": "gap", "from": 300.0, "to": 340.0}, {"kind": "pause", "from": 360.0, "to": 390.0}]
    text = render_summary(inp)
    assert "（這場只用麥克風收音（可能是實體會議或上課），分不出是誰說的。）" in text
    assert "〔05:00–05:40 手機收音中斷，這段沒有錄到〕" in text and "05:00–05:40 暫停" not in text
    assert "〔06:00–06:30 暫停，這段時間沒有收音〕" in text
    assert "我：" not in text
    assert "來電" not in text            # 中斷的原因不送：模型不需要，也不該拿來推測那段發生了什麼


def test_summary_input_pc_meetings_unchanged():
    """電腦收音：有系統音訊就不是 mic_only；暫停照樣是 pause（舊會議的輸入、雜湊都不變）。"""
    pause = {**make_segment(90, "sys", 100.0, 130.0, "〔暫停〕", "paused"), "kind": "pause"}
    both = make_meeting([("sys", "對方說的話，" * 30), ("mic", "我說的話")], extra=[pause])
    mic = make_meeting([("mic", "只有麥克風，" * 30)])
    out = {}
    for name, mid in (("both", both), ("mic", mic)):
        s = st.Store(st.meeting_db(mid), readonly=True)
        try:
            out[name] = sm.build_input(s)
        finally:
            s.close()
    assert out["both"]["mic_only"] is False and out["both"]["gaps"] == [{"kind": "pause", "from": 100.0, "to": 130.0}]
    assert "[seg 2 | 00:10] 我：我說的話" in render_summary(out["both"])
    assert out["mic"]["mic_only"] is True


# ---- 提問、重點彙整：真的 Asker、Recapper、ClaudeLLM，只有連線是假的 ----
class Client:
    """假的 Anthropic 連線：記下送出的請求。回覆同時合乎提問和重點彙整的格式。"""

    def __init__(self):
        self.messages = self
        self.sent: list[dict] = []

    def with_options(self, **kw):
        return self

    def create(self, **kw):
        self.sent.append(kw)
        reply = json.dumps({"answer": "在講索引的欄位順序。", "source_segs": [3], "points": []}, ensure_ascii=False)
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=reply)],
                               usage=SimpleNamespace(input_tokens=10, cache_creation_input_tokens=0,
                                                     cache_read_input_tokens=0, output_tokens=5))


def ask_and_recap(tmp_path, source: str) -> dict:
    """一場只有 source 這一路的會議：問一題、會議結束時整理重點。回傳兩次送出的使用者內容和存下的輸入。"""
    s = st.Store(tmp_path / f"{source}.db")
    llm = ClaudeLLM(Client())
    try:
        p = Pipeline(s, llm, version=P3_4)
        attach_recap(s, p, llm, title="資料庫課")
        for i, text in enumerate(LINES):
            p.on_segment({**make_segment(i + 1, source, i * 10.0, i * 10.0 + 8.0, text, "pause"), "final_t": i * 10.0 + 9})
        # 手機收音中斷（room）、暫停（電腦）那一行：不是講的話，不進提問、不進重點彙整
        p.on_segment({**(gap(90, 50.0, 60.0) if source == "room" else
                         {**make_segment(90, source, 50.0, 60.0, "〔暫停 10 秒，這段時間沒有收音〕", "paused"),
                          "kind": "pause"}), "final_t": 61.0})
        asker = Asker(s, p, llm, title="資料庫課")
        asker.ask("欄位順序為什麼有差？")
        assert asker.drain(10)
        p.recapper.finish()
        sent = [m["messages"][0]["content"] for m in llm.client.sent]
        return {"answer": sent[0], "recap": sent[1], "ask_input": s.ask_calls()[0]["input"],
                "recap_input": s.recap_calls()[0]["input"]}
    finally:
        s.close()


def test_ask_and_recap_inputs_say_a_room_meeting_cannot_tell_who(tmp_path):
    room, sys_ = ask_and_recap(tmp_path, "room"), ask_and_recap(tmp_path, "sys")
    # room：逐字稿標題下面第一行就是說明，句子不加「我：」，中斷那一行不在裡面
    assert f"## 逐字稿（到 01:00 為止）\n\n{ROOM_NOTE}\n[seg 1 | 00:00] 大家好" in room["answer"]
    assert f"## 這一段的逐字稿（00:00–00:48）\n\n{ROOM_NOTE}\n[seg 1 | 00:00] 大家好" in room["recap"]
    for k in ("answer", "recap"):
        assert room[k].count(ROOM_NOTE) == 1 and "我：" not in room[k] and "手機收音中斷" not in room[k]
        assert ROOM_NOTE not in sys_[k]
        assert room[k].replace(ROOM_NOTE + "\n", "") == sys_[k]   # 差別只有那一行
    # 存下的輸入照實記著每句的來源（重播、查證都看得到為什麼多了那一行）
    assert {x["source"] for x in room["ask_input"]["transcript"]} == {"room"}
    assert {x["source"] for x in room["recap_input"]["segments"]} == {"room"}
    assert [x["seg_id"] for x in room["ask_input"]["transcript"]] == [1, 2, 3, 4, 5]


def test_room_note_only_when_room_lines_are_sent():
    """電腦收音（sys、mic）的提問和重點彙整：渲染出來的內容和以前一樣，沒有那一行；沒有逐字稿時也沒有。"""
    tr = [{"seg_id": 1, "source": "sys", "t_start": 0.0, "text": "對方"}, {"seg_id": 2, "source": "mic", "t_start": 5.0,
                                                                          "text": "我說"}]
    qa = {"prompt_version": "qa-5", "t": 10.0, "title": "", "panel": [], "transcript": tr, "truncated": False,
          "history": [], "question": "？"}
    assert ROOM_NOTE not in render_ask(qa) and "[seg 2 | 00:05] 我：我說" in render_ask(qa)
    assert ROOM_NOTE not in render_ask({**qa, "transcript": []})
    rc = {"prompt_version": "rc-1", "title": "", "from": 0.0, "to": 9.0, "previous": [], "segments": tr}
    assert ROOM_NOTE not in render_recap(rc)
    assert ROOM_NOTE in render_recap({**rc, "segments": [{**tr[0], "source": "room"}]})


def test_analysis_and_translation_do_not_look_at_the_source():
    """每輪分析、翻譯送出的內容本來就不分來源（提示也沒有「我：」的假設）：room 的句子照樣送，不必另外說明。"""
    segs = [{"seg_id": 7, "source": "sys", "t_start": 65.0, "text": "索引的欄位順序"},
            {"seg_id": 8, "source": "mic", "t_start": 70.5, "text": "我想問一下"}]
    inp = {"prompt_version": P3_4, "round_t": 90.0, "panel": [], "context": [], "segments": segs, "explained": [],
           "terms_cap": 1, "tech_on": True, "caps": {"discussion": 1, "knowledge": 1}}
    room = {**inp, "segments": [{**x, "source": "room"} for x in segs]}
    assert render_user(room) == render_user(inp)
    assert "我：" not in json.dumps(render_user(room), ensure_ascii=False)
    tr = {"prompt_version": "tr-1", "title": "", "context": [], "segments": [{"seg_id": 8, "text": "hello there"}]}
    assert "我：" not in render_translate(tr)


# ---- 重複偵測 ----
def test_duplicate_detection_never_compares_room_lines():
    d = DupFinder()
    a = make_segment(1, "room", 0.0, 5.0, "複合索引的欄位順序有差")
    b = make_segment(2, "room", 0.5, 5.0, "複合索引的欄位順序有差")
    c = make_segment(3, "mic", 0.5, 5.0, "複合索引的欄位順序有差")
    assert d.add(c) == [] and d.add(a) == [] and d.add(b) == []
    assert a["dup_of"] is None and b["dup_of"] is None and c["dup_of"] is None
    assert set(d.recent) == {"mic", "sys"} and d.recent["mic"] == [c]   # room 不留著比對


# ---- 面板（index.html）：用 node 跑面板裡的 addSeg、pausedText ----
FAKE_DOM = r"""
class N {
  constructor(tag) { this.tag = tag; this.className = ""; this.kids = []; this.own = "";
    this.scrollTop = 0; this.scrollHeight = 0; this.clientHeight = 0; const me = this;
    this.classList = { add(c) { if (!me.cls().includes(c)) me.className = (me.className + " " + c).trim(); },
                       remove(c) { me.className = me.cls().filter((x) => x !== c).join(" "); },
                       contains(c) { return me.cls().includes(c); } }; }
  cls() { return this.className.split(/\s+/).filter(Boolean); }
  set textContent(v) { this.own = String(v); this.kids = []; }
  get textContent() { return this.own + this.kids.map((k) => typeof k === "string" ? k : k.textContent).join(""); }
  append(...xs) { this.kids.push(...xs); }
  insertBefore(n, ref) { const i = this.kids.indexOf(ref); if (i < 0) this.kids.push(n); else this.kids.splice(i, 0, n); }
  get lastElementChild() { const e = this.kids.filter((k) => typeof k !== "string"); return e.length ? e[e.length - 1] : null; }
  querySelector(sel) { const c = sel.slice(1);
    for (const k of this.kids) { if (typeof k === "string") continue; if (k.cls().includes(c)) return k;
      const r = k.querySelector(sel); if (r) return r; }
    return null; }
}
const document = { createElement: (t) => new N(t), createTextNode: (t) => String(t) };
const nodes = { transcript: new N("div"), "seg-count": new N("span") };
const $ = (id) => nodes[id];
const segs = new Map(), rows = new Map(), lastOf = {}, rowSegs = new Map(), trs = new Map();
const marks = [];
const REMOTE = false;   // 電腦面板（手機上這支手機錄的那場，暫停列另外寫：tests/js/panel.test.js）
function renderZh() {} function markDup() {} function renderMarks() {}
"""

RUN = r"""
const S = (id, source, t, text, kind, cut) => ({ seg_id: id, source, t_start: t, t_end: t + 3, text, kind: kind || "final",
                                                 cut_reason: cut || "pause", dup_of: null });
addSeg(S(1, "room", 5, "大家好"), false);
addSeg(S(2, "room", 10, "會後補出來的一句", "recovered"), false);
addSeg(S(3, "room", 20, GAP, "pause", "gap"), false);
addSeg(S(4, "mic", 30, "我的話"), false);
addSeg(S(5, "sys", 40, "對方的話"), false);
console.log(JSON.stringify({
  rows: nodes.transcript.kids.map((r) => [r.className, r.querySelector(".x").textContent]),
  room: pausedText({ paused_at: 65, devices: { room: "教室（手機收音）" } }),
  pc: pausedText({ paused_at: 65, devices: { sys: "喇叭", mic: "麥克風" } }),
  old: pausedText({ paused_at: 65 }),
}));
"""


def panel_functions(*names: str) -> str:
    html = INDEX.read_text(encoding="utf-8")
    js = html[html.index("<script>") + len("<script>"):html.rindex("</script>")]
    lines = js.splitlines()
    out = [next(x for x in lines if x.startswith("const mmss = "))]
    for name in names:   # 從 function 那一行起，到大括號配對完的那一行（一行寫完的也一樣）
        i = next(i for i, x in enumerate(lines) if x.startswith(f"function {name}("))
        depth = 0
        for j in range(i, len(lines)):
            depth += lines[j].count("{") - lines[j].count("}")
            if depth == 0:
                break
        out += lines[i:j + 1]
    return "\n".join(out) + "\n"


def test_panel_renders_room_lines_and_the_paused_bar_by_source(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("沒有 node：面板的 JavaScript 要裝 Node.js 才跑得了")
    js = tmp_path / "panel_room.js"
    js.write_text(FAKE_DOM + panel_functions("el", "nearBottom", "addSeg", "pausedText")
                  + f"\nconst GAP = {json.dumps(GAP_TEXT, ensure_ascii=False)};\n" + RUN, encoding="utf-8")
    r = subprocess.run([node, str(js)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout)
    assert got["rows"] == [["seg room", "大家好"], ["seg room", "會後補出來的一句會後補辨識"],
                           ["seg pause", GAP_TEXT],            # 中斷那一行照伺服器寫好的文字（手機收音中斷）
                           ["seg mic", "我：我的話"], ["seg sys", "對方的話"]]
    assert got["room"] == ("手機已暫停收音（從 01:05 起）：這段時間不會有逐字稿。按「繼續」請手機接著收音"
                           "（手機可能要點一下「繼續收音」），按「停止」結束這場會議。")
    pc = "已暫停（從 01:05 起）：麥克風和系統音訊都沒有在收，這段時間不會有逐字稿。按「繼續」接著開會，按「停止」結束這場會議。"
    assert got["pc"] == pc and got["old"] == pc      # 電腦收音的暫停列和以前一字不差
