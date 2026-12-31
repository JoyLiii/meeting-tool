"""把公司小程式版要用的檔案複製成一個乾淨的資料夾，方便帶到另一台電腦安裝。

在裝了家用版的電腦上、專案資料夾裡執行（不會設定任何東西，家用版不受影響）：

    .venv\\Scripts\\python.exe -m meeting_tool.desk.pack D:\\要帶走\\meeting_tool

為什麼要有這一步：專案資料夾裡除了程式，可能還有會議資料（data/，錄音和逐字稿）、裝好的套件（.venv/，
含 Claude 的套件和好幾 GB 的顯示卡函式庫）、語音辨識模型（models/）和版本紀錄（.git/）。
整個資料夾直接複製過去，這些就全部到了另一台電腦上。

只複製清單上的東西：
- meeting_tool/ 裡的程式檔（.py、.html、.js、.txt、.onnx；不含 __pycache__，別種檔案一律不帶）；
- pyproject.toml、desk-start.cmd、desk.example.json、README.md、ARCHITECTURE.md、LICENSE、THIRD_PARTY_NOTICES.md；
  有 uv.lock、.python-version 的話也帶。
其他的（data/、.venv/、models/、.git/、tests/、任何別的資料夾和檔案）都不會被讀、也不會被複製。

只用標準函式庫；不讀設定、不碰金鑰、不連網。目的地要是還不存在或空的資料夾，而且不能在專案資料夾裡面。
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent     # 專案資料夾
PACKAGE = "meeting_tool"
SUFFIXES = (".py", ".html", ".js", ".txt", ".onnx")       # meeting_tool/ 裡只帶這幾種檔
SKIP_DIRS = ("__pycache__",)
FILES = ("pyproject.toml", "desk-start.cmd", "desk.example.json", "README.md", "ARCHITECTURE.md", "LICENSE",
         "THIRD_PARTY_NOTICES.md")
OPTIONAL = ("uv.lock", ".python-version")                # 有才帶：安裝時 uv 照 uv.lock 選套件的版本、照 .python-version 選 Python 的版本

DONE = "已複製 {n} 個檔案到：{dest}"
NEXT = "把這個資料夾帶到公司的開會電腦，照裡面 README.md「公司小程式版」的第 1 步安裝。"
LEFT = "沒有複製（也沒有打開）：data、.venv、models、.git、tests 和其他不在清單上的東西。"
SKIPPED = "meeting_tool 裡這幾個檔不是程式檔，沒有複製：{names}"
BAD_INSIDE = "目的地不能在專案資料夾裡面（{root}）。請換到別的位置，例如 D:\\要帶走\\meeting_tool"
BAD_NOT_EMPTY = "目的地已經有東西了（{dest}）。請給一個還不存在或空的資料夾。"
BAD_MISSING = "專案資料夾裡找不到 {name}，沒有複製任何東西。"


class PackError(Exception):
    """不能複製；str(e) 是給人看的一句話。"""


def plan(root: Path = ROOT) -> tuple[list[Path], list[Path]]:
    """（要複製的檔, meeting_tool 裡因為不是程式檔而不帶的檔），都是相對於 root 的路徑。只看清單上的位置。"""
    take: list[Path] = []
    skipped: list[Path] = []
    stack = [root / PACKAGE]
    while stack:
        folder = stack.pop()
        for p in sorted(folder.iterdir()):
            if p.is_symlink():                       # 連結可能指到專案外面：不跟
                skipped.append(p.relative_to(root))
            elif p.is_dir():
                if p.name not in SKIP_DIRS:
                    stack.append(p)
            elif p.suffix.lower() in SUFFIXES:
                take.append(p.relative_to(root))
            elif p.suffix.lower() not in (".pyc", ".pyo"):
                skipped.append(p.relative_to(root))
    for name in FILES:
        if not (root / name).is_file():
            raise PackError(BAD_MISSING.format(name=name))
        take.append(Path(name))
    take += [Path(name) for name in OPTIONAL if (root / name).is_file()]
    return sorted(take), sorted(skipped)


def pack(dest: Path | str, root: Path = ROOT) -> tuple[list[Path], list[Path]]:
    """複製到 dest，回傳（複製了哪些, 沒帶哪些）。不對就丟 PackError，什麼都沒有複製。"""
    root, dest = Path(root).resolve(), Path(dest).resolve()
    if dest == root or root in dest.parents:
        raise PackError(BAD_INSIDE.format(root=root))
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise PackError(BAD_NOT_EMPTY.format(dest=dest))
    take, skipped = plan(root)
    for rel in take:
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / rel, target)          # 只複製內容（原樣，換行不變）
    return take, skipped


def main(argv: list[str] | None = None) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError, OSError):
            pass
    ap = argparse.ArgumentParser(prog=".venv\\Scripts\\python.exe -m meeting_tool.desk.pack",
                                 description="把公司小程式版要用的檔案複製成一個乾淨的資料夾（不含會議資料和家用的套件）")
    ap.add_argument("dest", help="要建立的資料夾（還不存在，或是空的；不能在專案資料夾裡面）")
    args = ap.parse_args(argv)
    try:
        take, skipped = pack(args.dest)
    except PackError as e:
        print(f"沒有複製：{e}", file=sys.stderr, flush=True)
        sys.exit(1)
    print(DONE.format(n=len(take), dest=Path(args.dest).resolve()), flush=True)
    if skipped:
        print(SKIPPED.format(names="、".join(p.as_posix() for p in skipped)), flush=True)
    print(LEFT, flush=True)
    print(NEXT, flush=True)


if __name__ == "__main__":
    main()
