"""匯出（ex-1）：一場會議的完整紀錄寫成 Markdown，給使用者下載、貼到別的地方。

- 完全在本機：只讀會議資料庫，不寫入、不連網。不連網的會議、還沒有會後摘要的會議也能匯出。
- 逐字稿每一行都是「- [時間] …」開頭的清單項目，內容不可能變成標題，所以不做 Markdown 跳脫。
- 會議中由 Haiku 即時寫的內容（重點彙整、提示、提問的回答）照實標明來源，和會後摘要分開。

用法：.venv\\Scripts\\python.exe -X utf8 -m meeting_tool.export --meeting 7 [--out 紀錄.md] [--no-transcript] [--items]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone, tzinfo

from . import ask as ask_mod
from . import dest
from . import store as st
from .analyzer import stored_cost
from .summary import SUMMARY_VERSION, filled, latest, marks as marks_of

EXPORT_VERSION = "ex-1"
MARK_BEFORE, MARK_AFTER = 45.0, 10.0   # ★ 標記下面引用的逐字稿：標記前 45 秒到後 10 秒
MAX_TIMES = 3
BLOCKS = (("discussion", "可討論的點"), ("knowledge", "相關知識"), ("tech", "名詞小卡"))
LANG = {"zh": "中文（含夾雜英文）", "en": "英文"}
_GAP_WHY = re.compile(r"（([^（）]+)），這段沒有錄到〕$")   # 手機收音中斷那一行（live.py）括號裡的原因


def hms(sec: float | None) -> str:
    """不到 1 小時寫 mm:ss，否則 h:mm:ss。"""
    s = int(sec or 0)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:02d}:{s % 60:02d}"


def _local(iso: str | None, tz: tzinfo | None) -> datetime | None:
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(tz) if tz is not None else d.astimezone()


def _title(meta: dict, mid: int) -> str:
    return (meta.get("source_title") or meta.get("title") or "").strip() or f"會議 #{mid}"


def export_filename(meta: dict, mid: int, tz: tzinfo | None = None) -> str:
    """「YYYY-MM-DD 主題.md」。Windows 不允許的字元和控制字元換成 _，主題最多 60 字。"""
    d = _local(meta.get("started_at") or meta.get("created_at"), tz)
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", _title(meta, mid))[:60].strip(" .") or f"會議 {mid}"
    return (f"{d:%Y-%m-%d} " if d else "") + name + ".md"


class _Data:
    """匯出要的資料，一次讀完就關掉資料庫。"""

    def __init__(self, mid: int):
        s = st.Store(st.meeting_db(mid), readonly=True)
        try:
            self.mid = mid
            self.meta = s.meta()
            self.segments = sorted(s.segments(), key=lambda x: (x["t_start"], x["seg_id"]))
            self.translations = s.translations()
            self.summary = latest(s)
            self.marks = marks_of(s)
            self.questions = ask_mod.questions(s)
            self.recaps = s.recaps()
            hidden = set(s.hidden_item_ids())
            self.items = [it for it in s.items() if it["id"] not in hidden]
            self.cost = stored_cost(s)
            self.starts = [a for a in s.actions() if a["kind"] == "summary_start"]
            # 公司小程式版的會議：有沒有哪一次模型的回覆回報是 Claude 回答的。家用的會議不問
            self.said_claude = dest.is_gateway(self.meta) and dest.said_claude(s)
        finally:
            s.close()
        self.spoken = [x for x in self.segments if x.get("kind", "final") in ("final", "recovered") and x.get("dup_of") is None]
        self.times = {x["seg_id"]: x["t_start"] for x in self.segments}
        srcs = {x["source"] for x in self.spoken}
        self.labels = len(srcs) > 1 or srcs == {"sys"}   # 只有麥克風（實體會議、上課）時分不出誰說的，不標

    def who(self, seg: dict) -> str:
        if not self.labels or seg["source"] == "room":   # 手機在現場收音：整間的聲音，不是我也不是對方
            return ""
        return "我：" if seg["source"] == "mic" else "對方："

    def at(self, segs: list[int]) -> str:
        ts = sorted({self.times[i] for i in segs if i in self.times})
        if not ts:
            return ""
        more = f"、+{len(ts) - MAX_TIMES}" if len(ts) > MAX_TIMES else ""
        return "（" + "、".join(hms(t) for t in ts[:MAX_TIMES]) + more + "）"


def _summary_data(d: _Data) -> dict | None:
    s = d.summary
    return s["data"] if s and s.get("data") else None


def _header(d: _Data, tz: tzinfo | None) -> list[str]:
    m = d.meta
    start = _local(m.get("started_at") or m.get("created_at"), tz)
    dur = max((x["t_end"] for x in d.segments), default=0.0)
    when = f"{start:%Y-%m-%d %H:%M}" if start else ""
    if start and dur:
        end = datetime.fromtimestamp(start.timestamp() + dur, start.tzinfo)
        when += f"–{end:%H:%M}"
    lines = [f"# {_title(m, d.mid)}", "", f"- 第 {d.mid} 場｜{when}（{max(1, round(dur / 60))} 分鐘）" if when
             else f"- 第 {d.mid} 場｜{max(1, round(dur / 60))} 分鐘"]
    srcs = sorted({x["source"] for x in d.spoken})
    browser = _recorder(m) == "browser"   # 公司版：聲音是會議電腦的瀏覽器收的
    names = {"sys": "對方（系統音訊）", "mic": "我（麥克風）", "room": "現場（瀏覽器收音）" if browser else "現場（手機收音）"}
    lang = LANG.get(m.get("language", ""), "")
    parts = [f"語言：{lang}"] if lang else []
    if srcs:
        parts.append("收音：" + "、".join(names.get(x, x) for x in srcs))
    if parts:
        lines.append("- " + "｜".join(parts))
    llm = m.get("llm") or ""
    to = dest.recorded(m)
    ai = "Claude" if to is None or to["provider"] == dest.ANTHROPIC else to["model"] or "模型"
    gw = dest.is_gateway(m)     # 公司小程式版開的會議：語音也送出去了，照會議資料裡的紀錄寫，不能寫成不連網
    a = dest.recorded_asr(m) if gw else None
    if a is not None:
        where = [f"開會時語音送到 {a['host'] or '不明的主機'}（公司的模型服務，{a['model'] or '模型'} 辨識）"
                 + {"1": "，會前列的專有名詞也一起送去", "part": "，會前列的專有名詞只跟著一部分的句子送去（公司的語音辨識不接受）",
                    "0": "，會前列的專有名詞沒有送去（公司的語音辨識不接受）"}.get(dest.asr_terms(m), "")
                 + ("，連線沒有加密（http）" if dest.plain_http(a) or dest.plain_http(to) else ""),
                 f"逐字稿送到 {to['host'] or '不明的主機'}（{to['model'] or '模型'} 分析與翻譯）" if to is not None else "沒有分析"]
    elif m.get("replay_of"):    # 重播：分析、翻譯都來自當時的紀錄，重播本身不連網；當時送到哪裡看原本那一場
        where = [f"重播第 {m['replay_of']} 場，重播時不連網（分析與翻譯沿用當時的紀錄；當時的資料去向見第 {m['replay_of']} 場）"]
    elif m.get("origin") == "import" or llm == "transcript-import":
        where = ["匯入的資料（不是在這台電腦即時開的會）"]
    elif to is not None:        # 看開會時記下的去向，不用模型名稱猜
        where = [f"開會時逐字稿送到 {dest.label(to)}（{ai} 分析與翻譯）"]
        if m.get("screen_send") == "1":
            where.append(f"畫面截圖也送給 {ai}")
    elif llm not in dest.LOCAL:
        where = [f"開會時用 {llm} 分析（沒有記下送到哪一台主機）"]
    elif m.get("site") == "company":
        where = ["開會時只送到公司的伺服器（在伺服器上辨識，沒有分析，沒有送到公司以外）"]
    else:
        where = ["開會時不連網（只在這台電腦辨識）"]
    s = d.summary
    consent = any(a["payload"].get("consent") for a in d.starts)
    if s and s.get("data"):
        made = _local(s.get("created_at"), tz)
        origin = s.get("origin", "claude")
        where.append(f"會後摘要由 {s.get('model', '')} 產生" + (f"（{made:%m/%d %H:%M}）" if made else "")
                     + ("，使用者同意後送出" if consent else "")
                     + (f"，沿用第 {origin.split(':', 1)[1]} 場的紀錄" if origin.startswith("recorded:") else ""))
    elif d.starts:              # 按過「開始產生」但沒有成功：逐字稿還是送出去了，照實寫
        last = d.starts[-1]
        host = last["payload"].get("host") or ("不明的主機" if gw else "api.anthropic.com")
        made = _local(last.get("created_at"), tz)
        where.append(f"會後摘要：逐字稿已送到 {'Anthropic' if host == 'api.anthropic.com' else host}"
                     + (f"（{made:%m/%d %H:%M}）" if made else "") + ("，使用者同意後送出" if consent else "")
                     + ("，但沒有產生成功" if gw else "，但沒有產生成功（可能已產生部分費用）"))   # 公司的模型不算錢
    if d.said_claude:           # 那一次送出去的內容已經交給 Claude 了：照實寫。停用只到那次關掉程式為止（開關不存檔，
        # 下次啟動重新檢查），所以不能寫成「之後就沒有再送」：重新啟動後補做的分析、摘要可能又送給同一個名稱
        where.append("公司的模型服務有一次回報是 Claude 回答的（那一次送出去的內容已經交給 Claude）；"
                     "程式當時就停用這個模型，到那次關掉程式為止沒有再送給它")
    lines.append("- 資料去向：" + "；".join(where))
    try:
        terms = json.loads(m.get("terms") or "[]")
    except json.JSONDecodeError:
        terms = []
    if terms:
        lines.append("- 專有名詞：" + "、".join(terms))
    c = d.cost
    if (c["meeting"] or c["summary"] or c["unknown"]) and not gw:   # 公司的模型不算錢，不寫這一行
        lines.append(f"- Claude 花費：會議中 ${c['meeting']:.4f}；會後摘要 ${c['summary']:.4f}"
                     + (f"（另有 {c['unknown']} 次無法計算）" if c["unknown"] else ""))
    if not (s and s.get("data")):
        lines.append("- 會後摘要：還沒有產生")
    if ai != "Claude" and s and s.get("data"):
        ai += f"、{s.get('model', '')}"
    by = f"本機語音辨識和 {ai} "
    if a is not None:           # 語音辨識也是公司的模型服務做的；有分析、有會後摘要才列出那些模型
        models = [to["model"] or "模型"] if to is not None else []
        if s and s.get("data") and s.get("model") and s["model"] not in models:
            models.append(s["model"])
        by = f"公司模型服務的語音辨識（{a['model'] or '模型'}）" + (f"和 {'、'.join(models)} " if models else "")
    lines += ["", f"> 這份紀錄由{by}自動產生，可能有聽錯或理解錯的地方；每一點後面的時間可以對照最後的逐字稿。"
              "紀錄含其他與會者的發言，分享前請先確認。", ""]
    return lines


def _todo(t: dict) -> str:
    owner = t["owner"] or "（沒有明說是誰）"
    return f"{owner}：{t['task']}" + (f"，期限：{t['due']}" if t["due"] else "")


def _mark_excerpt(d: _Data, t: float) -> list[str]:
    return [f"> [{hms(x['t_start'])}] {d.who(x)}{x['text']}" for x in d.spoken
            if t - MARK_BEFORE <= x["t_start"] <= t + MARK_AFTER]


def _summary_parts(d: _Data) -> list[str]:
    data = _summary_data(d)
    out: list[str] = []
    if data is None:
        out += ["## 會後摘要", "", "這場還沒有會後摘要。", ""]
    else:
        out += ["## 重點摘要"] + [f"- {x['text']}{d.at(x['segs'])}" for x in data["overview"]] + [""]
        out += ["## 決議"] + ([f"- {'（可能）' if x['certainty'] == 'tentative' else ''}{x['text']}{d.at(x['segs'])}"
                              for x in data["decisions"]] or ["- 沒有"]) + [""]
        out += ["## 待辦"] + ([f"- [ ] {_todo(x)}{d.at(x['segs'])}" for x in data["todos"]] or ["- 沒有"]) + [""]
        if data["open_questions"]:
            out += ["## 還沒有結論的問題"] + [f"- {x['text']}{d.at(x['segs'])}" for x in data["open_questions"]] + [""]
    if d.marks:
        written = {x["n"]: x for x in (data or {}).get("marks", [])}
        out += ["## ★ 你標記的時刻"]
        for m in d.marks:
            out.append(f"### ★{m['n']} {hms(m['t'])}" + (f"　備註：{m['note']}" if m["note"] else ""))
            w = written.get(m["n"])
            if w is not None:
                out.append(f"{w['text']}{d.at(w['segs'])}")
            elif data is not None:
                out.append("（摘要沒有寫到這個標記）")
            out += _mark_excerpt(d, m["t"] or 0.0) + [""]
    if data is not None:
        if data["topics"]:
            out += ["## 內容（依時間）"]
            for tp in data["topics"]:
                out.append(f"### {hms(tp['t'])}　{tp['title']}")
                out += [f"- {p['text']}{d.at(p['segs'])}" for p in tp["points"]]
            out.append("")
        if data["spelling"]:
            out += ["## 可能聽錯的詞"] + [f"- 逐字稿寫「{x['heard']}」，摘要寫成「{x['written']}」{d.at(x['segs'])}"
                                        for x in data["spelling"]] + [""]
        if data["transcript_notes"]:
            out += ["## 逐字稿的狀況"] + [f"- {x['text']}{d.at(x['segs'])}" for x in data["transcript_notes"]] + [""]
        dropped = sum(d.summary.get("dropped", {}).values())
        if dropped:
            out += [f"（會後摘要有 {dropped} 則找不到出處或不合規則，已略過。）", ""]
    return out


def _live_parts(d: _Data, items: bool) -> list[str]:
    out: list[str] = []
    ai = "Claude Haiku"
    if dest.is_gateway(d.meta):   # 公司小程式版：寫開會時記下的那個模型
        ai = (dest.recorded(d.meta) or {}).get("model") or "模型"
    if d.questions:
        out += ["## 你在會議中問的問題"]
        for q in d.questions:
            out.append(f"- {hms(q['t'])} 問：{q['text']}")
            if q["status"] == "ok" and q["answer"]:
                # 公司小程式版：模型一次讀得少，這一題只帶了後面一段逐字稿時照實寫（家用的會議沒有 cut_t 這一欄）
                cut = f"；只讀了 {hms(q['cut_t'])} 之後的逐字稿" if q.get("cut_t") is not None else ""
                out.append(f"  - 會議中的回答（{ai} 即時回答，沒有經過會後檢查{cut}）：{' '.join(q['answer'].split())}")
        out.append("")
    if d.recaps:
        out += [f"## 重點彙整（會議中每三分鐘由 {ai} 即時產生）"]
        out += [f"- {hms(r['t_start'])}　{r['text']}" for r in d.recaps] + [""]
    local = [it for it in d.items if it.get("kind") == "glossary"]       # 名詞表的卡片：本機產生，不是模型寫的
    model = [it for it in d.items if it.get("kind") != "glossary"]
    if items and local:
        out += ["## 名詞表（本機的固定名詞表，不是模型產生的）"]
        out += [f"- {hms(it['source_t']) + '　' if it.get('source_t') is not None else ''}{' '.join(it['text'].split())}"
                for it in local] + [""]
    if items and model:
        out += [f"## 會議中的提示（{ai} 即時產生，沒有經過會後檢查）"]
        for key, name in BLOCKS:
            rows = [it for it in model if it["block"] == key]
            if rows:
                out.append(f"### {name}")
                out += [f"- {hms(it['source_t']) + '　' if it.get('source_t') is not None else ''}{' '.join(it['text'].split())}"
                        for it in rows]
        out.append("")
    return out


def _recorder(meta: dict) -> str:
    """meta room 記的收音種類：browser（公司版的瀏覽器）；沒記、讀不懂都是 phone（手機、平板）。"""
    try:
        room = json.loads(meta.get("room") or "null")
    except (TypeError, ValueError):
        return "phone"
    return "browser" if isinstance(room, dict) and room.get("recorder") == "browser" else "phone"


def _transcript(d: _Data) -> list[str]:
    out = ["## 逐字稿"]
    gap = "瀏覽器收音中斷" if _recorder(d.meta) == "browser" else "手機收音中斷"
    for x in d.segments:
        kind = x.get("kind", "final")
        if kind == "pause" and x.get("cut_reason") == "gap":   # 手機收音中斷：不是使用者按的暫停
            why = _GAP_WHY.search(x["text"] or "")
            out.append(f"- 〔{hms(x['t_start'])}–{hms(x['t_end'])} {gap}"
                       + (f"（{why.group(1)}）" if why else "") + "，這段沒有錄到〕")
        elif kind == "pause":
            out.append(f"- 〔{hms(x['t_start'])}–{hms(x['t_end'])} 暫停，這段時間沒有收音〕")
        elif kind == "skip":
            done = filled(x, d.segments)                       # 和會後摘要的輸入同一個規則
            what = "辨識失敗的語音" if x.get("cut_reason") == "failed" else "略過的語音"
            out.append(f"- 〔{hms(x['t_start'])}–{hms(x['t_end'])} "
                       + (f"{what}，會後已補做辨識〕" if done else f"{what}，會後可補做辨識〕"))
        elif kind in ("final", "recovered") and x.get("dup_of") is None:
            out.append(f"- [{hms(x['t_start'])}] {d.who(x)}{' '.join(x['text'].split())}")
            zh = d.translations.get(x["seg_id"])
            if zh:
                out.append(f"  - 中：{' '.join(zh.split())}")
    if len(out) == 1:
        out.append("（沒有逐字稿）")
    return out + [""]


def render_markdown(mid: int, *, transcript: bool = True, items: bool = False, tz: tzinfo | None = None,
                    now: datetime | None = None) -> str:
    d = _Data(mid)
    out = _header(d, tz) + _summary_parts(d) + _live_parts(d, items)
    if transcript:
        out += _transcript(d)
    when = (now or datetime.now(timezone.utc)).astimezone(tz) if tz is not None else (now or datetime.now()).astimezone()
    out += ["---", f"由會議助手匯出（匯出格式 {EXPORT_VERSION}"
            + (f"、會後摘要 {SUMMARY_VERSION}" if _summary_data(d) is not None else "") + f"，{when:%Y-%m-%d %H:%M}）。"]
    return "\n".join(out) + "\n"


def render_summary_part(mid: int, *, tz: tzinfo | None = None) -> str:
    """「複製摘要」：純文字，貼到聊天軟體也看得懂。沒有摘要就回空字串。"""
    d = _Data(mid)
    data = _summary_data(d)
    if data is None:
        return ""
    start = _local(d.meta.get("started_at") or d.meta.get("created_at"), tz)
    dur = max((x["t_end"] for x in d.segments), default=0.0)
    out = [f"{_title(d.meta, mid)}（" + (f"{start:%Y-%m-%d %H:%M}，" if start else "") + f"{max(1, round(dur / 60))} 分鐘）", ""]
    out += ["重點摘要"] + [f"- {x['text']}" for x in data["overview"]]
    out += ["決議"] + ([f"- {'（可能）' if x['certainty'] == 'tentative' else ''}{x['text']}" for x in data["decisions"]]
                     or ["- 沒有"])
    out += ["待辦"] + ([f"- [ ] {_todo(x)}" for x in data["todos"]] or ["- 沒有"])
    if data["open_questions"]:
        out += ["還沒有結論的問題"] + [f"- {x['text']}" for x in data["open_questions"]]
    if d.marks:                    # 每一個 ★ 都列：按下的時間（和 .md 的標題一樣，不是引用的第一句）、備註、摘要的說明
        written = {x["n"]: x["text"] for x in data["marks"]}
        out += ["★ 你標記的時刻"] + [f"- ★{m['n']} {hms(m['t'] or 0.0)}" + (f"（備註：{m['note']}）" if m["note"] else "")
                                    + " " + written.get(m["n"], "（摘要沒有寫到這個標記）") for m in d.marks]
    ai = "Claude"
    if dest.is_gateway(d.meta):   # 公司小程式版：寫和這份摘要存在一起的模型名稱
        ai = d.summary.get("model") or "模型"
    out += ["", f"（會議助手的會後摘要，由 {ai} 自動產生，可能有錯；時間可對照完整紀錄）"]
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="把一場會議匯出成 Markdown（只讀資料庫，不連網）")
    ap.add_argument("--meeting", type=int, required=True)
    ap.add_argument("--out")
    ap.add_argument("--no-transcript", action="store_true")
    ap.add_argument("--items", action="store_true", help="附上會議中的提示")
    args = ap.parse_args(argv)
    text = render_markdown(args.meeting, transcript=not args.no_transcript, items=args.items)
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        print(f"已寫入 {args.out}")
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
