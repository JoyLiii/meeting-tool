"""重播：把一場會議的輸入（逐字稿）依時間重新餵進整條流程，輸出寫到新的資料庫。

用法：.venv\\Scripts\\python.exe -X utf8 -m meeting_tool.replay --source 1 [--speed 0] [--llm recorded|fake]
speed 是幾倍速；0 表示不等待、盡快跑完。
"""
from __future__ import annotations

import argparse
import sys
import threading
import time

from . import store as st
from .analyzer import ROUND_SEC, SETTLE_SEC, Pipeline
from .build import build


class Stopped(Exception):
    pass


def run_replay(segments: list[dict], pipeline: Pipeline, *, speed: float = 0.0,
               stop: threading.Event | None = None) -> None:
    """每一句在它定稿的時間送出（舊資料沒有 final_t，就用結束時間）；第 R 秒那一輪在 R + 3 秒時跑，
    和即時會議的計時方式相同，所以每一輪的輸入會和原本一樣。來源會議的手動提問在當時的會議時間顯示。
    來源記了收尾從哪一輪開始（flush_from）：在那之前的每一輪都照跑（最後一句之後，即時會議照樣每 30 秒跑一輪，
    前一輪失敗的句子會在這些輪次重試），之後的句子全部送進去再收尾，和即時會議一樣。舊的會議沒有這筆，照舊的做法。"""
    asker = pipeline.asker if hasattr(pipeline.asker, "advance") else None
    recapper = pipeline.recapper if hasattr(pipeline.recapper, "advance") else None
    marks = pipeline.replay_marks

    def at(t: float) -> None:
        if asker is not None:
            asker.advance(t)
        if recapper is not None:
            recapper.advance(t)
        if marks is not None:
            marks.advance(t)
    def ready(s: dict) -> float:
        return s["final_t"] if s.get("final_t") is not None else s["t_end"]

    segs = sorted(segments, key=lambda s: (ready(s), s["seg_id"]))
    shots = sorted(pipeline.replay_screens or [], key=lambda x: x["id"])
    fed = 0

    def screens_before(round_t: float) -> None:
        """第 round_t 秒那一輪組輸入之前就登記的截圖（和中斷記號）送進管線（pick_screens 只看 after_round）。"""
        nonlocal fed
        while fed < len(shots) and shots[fed]["after_round"] < round_t:
            pipeline.on_screen(shots[fed])
            fed += 1
    wall0 = time.monotonic()

    def wait_until(t: float) -> None:
        if stop is not None and stop.is_set():
            raise Stopped
        if speed <= 0:
            return
        target = wall0 + t / speed
        while (remain := target - time.monotonic()) > 0:
            if stop is not None and stop.wait(min(0.2, remain)):
                raise Stopped
            if stop is None:
                time.sleep(min(0.2, remain))

    next_round = float(ROUND_SEC)
    flush_from = pipeline.replay_flush_from
    end = float("inf") if flush_from is None else flush_from

    def tick() -> None:
        nonlocal next_round
        wait_until(next_round + SETTLE_SEC)
        at(next_round + SETTLE_SEC)
        screens_before(next_round)
        pipeline.tick(next_round)
        next_round += ROUND_SEC
    try:
        for s in segs:
            while ready(s) >= next_round + SETTLE_SEC and next_round < end:
                tick()
            wait_until(ready(s))
            at(ready(s))
            pipeline.on_segment(s)
        while flush_from is not None and next_round < flush_from:   # 最後一句之後，即時會議的分析執行緒照樣跑到 flush_from 之前
            tick()
        wait_until(next_round + SETTLE_SEC)
        screens_before(float("inf"))
        pipeline.flush_rounds(next_round)
        at(float("inf"))   # 最後一句之後才問的
        if pipeline.after_replay is not None:   # 來源會議會後補分析過：照樣重做
            pipeline.after_replay()
    finally:
        pipeline.finish()


def compare_items(a: list[dict], b: list[dict]) -> bool:
    key = lambda it: (it["block"], it["text"], it["source_seg"], it["project_ref"])  # noqa: E731
    return [key(x) for x in a] == [key(x) for x in b]


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="重播一場會議")
    ap.add_argument("--source", type=int, required=True, help="來源會議的編號")
    ap.add_argument("--speed", type=float, default=0.0)
    ap.add_argument("--llm", choices=["recorded", "fake"], default="recorded")
    args = ap.parse_args()

    src = st.Store(st.meeting_db(args.source), readonly=True)
    segments, src_items, title = src.segments(), src.items(), src.meta().get("title", "")
    src.close()
    built = build("replay" if args.llm == "recorded" else "fake", source_id=args.source, title=f"重播：{title}")
    try:
        t0 = time.perf_counter()
        run_replay(segments, built.pipeline, speed=args.speed)
        items = built.store.items()
        calls = built.store.llm_calls()
        print(f"會議 {built.meeting_id:04d}：{len(segments)} 句、{len(calls)} 輪分析、{len(items)} 則條目，"
              f"用時 {time.perf_counter() - t0:.1f} 秒")
        if args.llm == "recorded":
            print("與來源的條目" + ("完全一致" if compare_items(items, src_items) else "不一致"))
    finally:
        built.close()


if __name__ == "__main__":
    main()
