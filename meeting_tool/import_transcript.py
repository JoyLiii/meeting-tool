"""把一份逐字稿（JSON）匯入成一場會議，不帶分析。之後可以在面板開啟、重播、產生會後摘要、匯出。

逐字稿的格式：
  {"segments": [{"start": 秒, "end": 秒, "text": "…"}, …]}

用法：
  .venv\\Scripts\\python.exe -X utf8 -m meeting_tool.import_transcript --transcript 逐字稿.json --title "講座" [--language en] [--terms "A,B"] [--glossary llm]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .analyzer import NullLLM
from .asr import make_segment
from .build import build
from .replay import run_replay


class ImportedLLM(NullLLM):
    """匯入的逐字稿沒有分析：每輪回傳空的結果。"""
    name = "transcript-import"


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="把一份逐字稿（JSON）匯入成一場會議，不帶分析")
    ap.add_argument("--transcript", type=Path, required=True, help="逐字稿的 JSON 檔")
    ap.add_argument("--title", default="匯入的逐字稿")
    ap.add_argument("--glossary", default="", help="固定名詞表的名稱，例如 llm；留空就不用")
    ap.add_argument("--transcript-only", action="store_true", help="不用給（保留給舊的指令）")
    ap.add_argument("--terms", default="", help="專有名詞，用逗號分隔，記進會議資料（會後摘要當正確拼法）")
    ap.add_argument("--language", default="", help="zh 或 en，只記進會議資料（匯出用）")
    args = ap.parse_args()
    raw = json.loads(args.transcript.read_text(encoding="utf-8"))["segments"]
    segments = [make_segment(i + 1, "sys", s["start"], s["end"], s["text"]) for i, s in enumerate(raw)]
    built = build("custom", llm=ImportedLLM(), title=args.title, glossary=args.glossary or None)
    try:
        built.store.set_meta("origin", "import")
        built.store.set_meta("origin_prompt_version", "")
        if args.terms:
            built.store.set_meta("terms", [t.strip() for t in args.terms.split(",") if t.strip()])
        if args.language:
            built.store.set_meta("language", args.language)
        run_replay(segments, built.pipeline, speed=0)
        print(f"已匯入成會議 {built.meeting_id:04d}：{len(built.store.segments())} 句。")
    finally:
        built.close()


if __name__ == "__main__":
    main()
