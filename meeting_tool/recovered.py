"""會後補辨識的句子補分析、補翻譯。

會議中途當掉或按了「跳到現在」，會後補做辨識的句子（kind="recovered"）當時沒有分析、也沒有翻譯。
補做辨識完成後，原本用 Claude 分析的會議就接著補：
- 依三分鐘分段，由舊到新各補一次分析，和斷網後補分析（p3-4）同樣的做法：名額算在那一段原本的三分鐘，
  前文取那一段之前的 90 秒，條目標成「會後補分析」，時間用原本講到的時候。
- 英文句子補翻譯。
- 面板、已經解釋過的名詞、每三分鐘用掉的名額、釘選檔案都從會議資料庫還原；重播時用同一個方法還原，
  每段的輸入才會和當時一樣，結果可以重播。
- 每補一次在 meta 記一筆（補到第幾句），重播時照同樣的分段重做。
"""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Callable

from . import dest
from . import pins as pins_mod
from . import project as project_mod
from .analyzer import CATCHUP_VERSIONS, DEDUP_BLOCKS, WINDOW_SEC, Pipeline, term_aliases
from .translate import needs_translation

META_KEY = "recovered_analysis"


def wanted(meta: dict) -> bool:
    """原本有連網分析（而且是能補分析的規則版本）的會議才補。不連網的會議不補，免得資料突然送出去。"""
    return meta.get("prompt_version") in CATCHUP_VERSIONS and meta.get("llm") not in (None, "", "none")


def passes(store) -> list[dict]:
    return json.loads(store.meta().get(META_KEY) or "[]")


def restore(p: Pipeline) -> None:
    """會議結束後 Pipeline 已經不在了：從資料庫還原補分析要用的狀態。"""
    store = p.store
    with p._lock:
        p.panel = store.items()
        p.window, p.explained, p.explained_names = {}, set(), []
        for it in p.panel:
            if it["block"] in DEDUP_BLOCKS and it["source_t"] is not None:
                k = (int(it["source_t"] // WINDOW_SEC), it["block"])
                p.window[k] = p.window.get(k, 0) + 1
            elif it["block"] == "tech":   # 模型的名詞小卡和名詞表的，都算已經解釋過
                name = it["text"].split("：", 1)[0].strip()
                if name and name not in p.explained_names:
                    p.explained_names.append(name)
                    p.explained |= term_aliases(name)
        p.glossary = None   # 名詞表顯示過的已經在上面；不再另外比對
        atts = store.attachments()
        p.pins = pins_mod.meta(atts)
        p.pin_texts = {a["sha"]: a["text"] for a in atts}
        if hasattr(p.llm, "pin_texts"):
            p.llm.pin_texts = dict(p.pin_texts)
        if p.project is None:   # 重播時 build 已經掛上 RecordedProject
            got = project_mod.load_fixed(store)
            if got is not None:
                p.project = project_mod.reopen(*got)
                if hasattr(p.llm, "project_fixed"):
                    p.llm.project_fixed = {p.project.sha: {"readme": p.project.readme, "outline": p.project.outline}}
        p._lookups = []   # 會議中模型最後想查的詞沒有存下來；補分析從空的開始，重播時也一樣
        p._cited = {it["project_ref"] for it in p.panel if it["project_ref"]}
        p.status["items"] = len(p.panel)


def analyze_recovered(p: Pipeline, translator=None, *, upto: int | None = None,
                      progress: Callable[[str], None] | None = None) -> dict:
    """補分析、補翻譯還沒補過的 recovered 句子（編號到 upto 為止）。回傳這一次的統計。"""
    progress = progress or (lambda msg: None)
    store = p.store
    done = max((x["upto"] for x in passes(store)), default=0)
    segs = store.segments()
    cand = [s for s in segs if s["kind"] == "recovered" and s["seg_id"] > done and (upto is None or s["seg_id"] <= upto)]
    if not cand:
        return {"upto": done, "windows": 0, "items": 0, "failed": 0, "translate": 0}
    upto = upto if upto is not None else max(s["seg_id"] for s in cand)
    rec = [s for s in cand if s.get("dup_of") is None]   # 麥克風錄到對方聲音的那幾句不補
    # 前文只看這一次補完時已經有的句子：之後再補的不算，重播時才對得上
    seen = [s for s in segs if s.get("dup_of") is None and
            (s["kind"] == "final" or (s["kind"] == "recovered" and s["seg_id"] <= upto))]
    restore(p)
    by_w: dict[int, list[dict]] = defaultdict(list)
    for s in sorted(rec, key=lambda s: (s["t_start"], s["seg_id"])):
        by_w[int(s["t_start"] // WINDOW_SEC)].append(s)
    items = failed = 0
    for n, (w, chunk) in enumerate(sorted(by_w.items()), 1):
        progress(f"補分析第 {n}／{len(by_w)} 段")
        res = p._round(float((w + 1) * WINDOW_SEC), chunk, [], seen, catchup=w, why="recovered")
        items += len(res["items"])
        failed += res["status"] != "ok"
    todo = [s for s in rec if needs_translation(s["text"])]
    if translator is not None and todo:
        progress(f"補翻譯 {len(todo)} 句")
        for s in todo:
            translator.submit(s)
        translator.drain(timeout=60 + 5 * len(todo))
    rec_pass = {"upto": upto, "windows": len(by_w), "items": items, "failed": failed,
                "translate": len(todo) if translator is not None else 0}
    store.set_meta(META_KEY, json.dumps(passes(store) + [rec_pass]))
    return rec_pass


def replay_passes(p: Pipeline, source_store) -> None:
    """重播：來源會議做過的補分析照同樣的分段再做一次（語言模型用來源存下的輸出）。"""
    for x in passes(source_store):
        analyze_recovered(p, p.translator, upto=x["upto"])


def after_recover(store, cloud_factory: Callable, progress: Callable[[str], None] | None = None) -> dict | None:
    """補做辨識之後呼叫：原本有連網分析的會議就補分析、補翻譯，只送到開會時的那一家、那一台主機。不需要補時回傳 None；
    拿不到模型（沒有金鑰）、或現在連到的不是同一個地方時丟例外，由呼叫端告訴使用者。"""
    from .translate import Translator

    meta = store.meta()
    if not wanted(meta):
        return None
    done = max((x["upto"] for x in passes(store)), default=0)
    if not [s for s in store.segments() if s["kind"] == "recovered" and s.get("dup_of") is None and s["seg_id"] > done]:
        return None
    llm, translate = cloud_factory()
    dest.require_same(meta, llm, translate if meta.get("translate") else None)   # 不是開會時的那一家、那一台：不送（DestMismatch）
    p = Pipeline(store, llm, None, version=meta["prompt_version"])
    translator = None
    if meta.get("translate") and translate is not None:
        translator = Translator(store, translate, title=meta.get("title", ""))
        translator.on_usage = lambda model, usage: p.add_usage("translate", model, usage)
        translator.start()
    recaps = 0
    try:
        res = analyze_recovered(p, translator, progress=progress)
        if meta.get("recap") and callable(getattr(llm, "recap", None)):   # 會議中有做重點彙整：補上的句子也整理
            from .recap import Recapper
            (progress or (lambda msg: None))("補重點彙整")
            r = Recapper(store, llm, title=meta.get("title", ""),
                         add_usage=lambda model, usage: p.add_usage("recap", model, usage))
            r.restore(store.segments())
            before = r.count
            r.finish()
            recaps = r.count - before
    finally:
        if translator is not None:
            translator.stop()
        if p.project is not None:
            p.project.close()
    return {**res, "cost_usd": p.status["cost_usd"], "translated": translator.translated if translator else 0,
            "recaps": recaps}
