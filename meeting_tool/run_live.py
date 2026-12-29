"""在終端機跑即時會議（不開面板），或補做辨識。

用法：
  .venv\\Scripts\\python.exe -X utf8 -m meeting_tool.run_live --wav 音檔.wav [--speed 1] [--limit 秒數] [--language en]   用音檔模擬收音
  .venv\\Scripts\\python.exe -X utf8 -m meeting_tool.run_live --device [--sources sys] --seconds 60                      真的收音
  .venv\\Scripts\\python.exe -X utf8 -m meeting_tool.run_live --recover 12 [--analysis claude]                           補做第 12 場的辨識（再補分析與翻譯）

模擬時音檔要是 16 kHz 單聲道 WAV，當作系統音訊（sys）那一路。結束時印出延遲、落後、濾掉幾句等統計。
"""
from __future__ import annotations

import argparse
import json
import logging
import statistics as st_
import sys
import time
from pathlib import Path

from . import dest
from . import store as st
from .build import build_live, finish_live
from .capture import DeviceSet, FileSet, MeetingClock
from .whisper_asr import ModelLoadError, ModelMissing, Recognizer, load_hotwords


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))] if xs else 0.0


def summarize(store) -> dict:
    segs = [s for s in store.segments() if s["kind"] in ("final", "recovered")]
    lat = [s["final_t"] - s["t_end"] for s in segs if s.get("final_t") is not None]
    chunks = store.audio_chunks()
    from collections import Counter
    return {
        "segments": len(segs), "recovered": sum(s["kind"] == "recovered" for s in segs), "chars": sum(len(s["text"]) for s in segs),
        "cut_reasons": dict(Counter(s["cut_reason"] for s in segs)),
        "end_to_text_median": round(st_.median(lat), 2) if lat else None,
        "end_to_text_p95": round(pct(lat, 0.95), 2), "end_to_text_max": round(max(lat), 2) if lat else None,
        "audio_chunks": len(chunks), "chunks_transcribed": sum(c["transcribed"] for c in chunks),
        "llm_rounds": len(store.llm_calls()), "items": len(store.items()),
        "translated": len(store.translations()), "translate_calls": len(store.translate_calls()),
    }


def _terms_of(path: str | None) -> list[str]:
    """--hotwords-file 的詞（一行一個），記進會議資料，會後摘要當正確拼法。"""
    if not path:
        return []
    from .whisper_asr import clean_terms
    return clean_terms(Path(path).read_text(encoding="utf-8").splitlines())


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    from . import server_config
    if server_config.company_mode():   # 公司模式（設定檔有問題也算）：不用伺服器的收音裝置，也不另外開一份辨識
        print("公司模式只從面板使用", file=sys.stderr, flush=True)
        sys.exit(server_config.EXIT_CONFIG)
    from .desk import config as desk_config
    if desk_config.present():   # 這台電腦設定成公司小程式版：家用的入口不啟動（這裡會連到 Claude）。只看，不建立任何東西
        from .server import HOME_REFUSED_DESK_PC
        for line in HOME_REFUSED_DESK_PC:
            print(line.format(DEFAULT_DIR=desk_config.DEFAULT_DIR), file=sys.stderr, flush=True)
        sys.exit(server_config.EXIT_CONFIG)
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--wav")
    g.add_argument("--device", action="store_true")
    g.add_argument("--recover", type=int)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--limit", type=float, default=0.0)
    ap.add_argument("--seconds", type=float, default=0.0, help="跑幾秒會議時間就結束；0 表示音檔放完或按 Ctrl+C")
    ap.add_argument("--sources", default="sys,mic")
    ap.add_argument("--language", default="zh")
    ap.add_argument("--hotwords-file")
    ap.add_argument("--glossary")
    ap.add_argument("--analysis", choices=["none", "claude"], default="none",
                    help="claude：每輪分析並翻譯英文句子（逐字稿會送到 Anthropic、會花錢）；預設不連網")
    ap.add_argument("--project", help="專案資料夾的完整路徑（要搭配 --analysis claude）：在本機建立索引，"
                    "每輪把 README、專案大綱和搜到的片段送到 Anthropic。這裡沒有確認畫面，要先看過內容請用面板")
    ap.add_argument("--title", default="")
    ap.add_argument("--log", default="INFO")
    args = ap.parse_args()
    if args.project and (args.analysis != "claude" or args.recover is not None):
        ap.error("--project 要搭配 --analysis claude，而且不能和 --recover 一起用")
    logging.basicConfig(level=args.log, format="%(asctime)s %(threadName)s %(name)s %(message)s")
    logging.getLogger("faster_whisper").setLevel(logging.WARNING)

    t0 = time.perf_counter()
    try:
        rec = Recognizer(language=args.language,
                         hotwords=load_hotwords(Path(args.hotwords_file)) if args.hotwords_file else None)
    except (ModelMissing, ModelLoadError) as e:
        print(f"無法載入辨識模型：{e}", file=sys.stderr, flush=True)
        sys.exit(1)
    print(f"辨識模型載入 {time.perf_counter() - t0:.1f} 秒", flush=True)

    if args.recover is not None:
        from .live import recover
        store = st.Store(st.meeting_db(args.recover))
        try:
            lang = store.meta().get("language", args.language)
            rec.language = lang
            res = recover(store, st.meeting_db(args.recover).parent, rec, language=lang, progress=lambda m: print(" ", m, flush=True))
            post = None
            if args.analysis == "claude":   # 原本用 Claude 的會議：補上的句子接著補分析、補翻譯
                from .claude import ClaudeLLM, ClaudeTranslate, get_client
                from .recovered import after_recover

                def cloud():
                    client = get_client()
                    return ClaudeLLM(client), ClaudeTranslate(client)
                try:
                    post = after_recover(store, cloud, progress=lambda m: print(" ", m, flush=True))
                except dest.DestMismatch as e:   # 逐字稿已經補好了，只是沒有補分析
                    post = f"沒有補分析：{e}"
            print(json.dumps({"recover": res, "analysis": post, **summarize(store)}, ensure_ascii=False, indent=1))
        finally:
            store.close()
        return

    now = MeetingClock(args.speed)
    if args.wav:
        devices = FileSet({"sys": Path(args.wav)}, start=args.start, limit=args.limit)
    else:
        devices = DeviceSet(tuple(s for s in args.sources.split(",") if s))
    llm = translate = None
    if args.analysis == "claude":
        from .claude import ClaudeLLM, ClaudeTranslate, get_client
        client = get_client()
        llm, translate = ClaudeLLM(client), ClaudeTranslate(client)
    project = None
    if args.project:
        from . import project as project_mod
        root = project_mod.check_folder(args.project)
        index = project_mod.Index(root)
        summ = index.update(lambda msg: print("  " + msg, flush=True))
        index.close()
        print(f"專案資料夾 {summ['root']}：{summ['files']} 個檔案、{summ['chunks']} 段；每輪固定送出 README 和大綱"
              f"（約 {(summ['readme'] or {}).get('tokens', 0) + summ['outline_tokens']} tokens），另外送搜到的片段。"
              f"疑似含金鑰而換掉的行：{sum(len(r['lines']) for r in summ['redacted'])}", flush=True)
        project = project_mod.open_project(root)
    built = build_live(devices=devices, recognize=rec, now=now, title=args.title or (Path(args.wav).stem if args.wav else "收音測試"),
                       language=args.language, glossary=args.glossary, llm=llm, translate=translate, project=project,
                       terms=_terms_of(args.hotwords_file),
                       hotwords=rec.hotwords)
    print(f"會議 {built.meeting_id:04d}；按 Ctrl+C 結束", flush=True)
    lags: list[float] = []
    built.runner.start()
    try:
        last = 0.0
        while True:
            time.sleep(0.5)
            t = now()
            lags.append(built.runner.asr.lag())
            if args.seconds and t >= args.seconds:
                break
            if devices.done.is_set():
                break
            if t - last >= 60:
                s = built.pipeline.status
                print(f"  {t / 60:4.1f} 分  句子 {s['segments']}  落後 {lags[-1]:.1f} 秒  佇列 {s.get('asr_queue', 0)}  "
                      f"濾掉 {s.get('asr_filtered', 0)}", flush=True)
                last = t
    except KeyboardInterrupt:
        print("提前結束", flush=True)
    t_stop = time.perf_counter()
    ok = finish_live(built)
    out = {"meeting_id": built.meeting_id, "meeting_sec": round(now(), 1), "asr_complete": ok,
           "stop_sec": round(time.perf_counter() - t_stop, 1),
           "lag_max": round(max(lags), 1) if lags else 0, "lag_p95": round(pct(lags, 0.95), 1),
           **{k: v for k, v in built.pipeline.status.items() if k.startswith(("asr_", "padded", "clock", "device"))},
           **summarize(built.store)}
    built.close()
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
