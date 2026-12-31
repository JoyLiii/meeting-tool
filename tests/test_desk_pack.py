"""meeting_tool.desk.pack：把公司小程式版要用的檔案複製成一個乾淨的資料夾。

要帶到另一台電腦的只有程式；會議資料（data/）、裝好的套件（.venv/）、辨識模型（models/）、版本紀錄都不能跟著去。
這裡的「專案資料夾」大多是暫存資料夾裡做出來的假的；真的專案資料夾只複製到暫存資料夾、只看清單上的檔。
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from meeting_tool.desk import pack

ROOT = Path(__file__).resolve().parent.parent
PRIVATE = ("data", ".venv", "models", ".git", "tests", "recordings")


def fake_project(tmp_path) -> Path:
    """一個像專案資料夾的假資料夾：有程式，也有不該帶走的東西。"""
    root = tmp_path / "project"
    for rel, text in {
        "meeting_tool/__init__.py": "", "meeting_tool/server.py": "x = 1\r\n", "meeting_tool/static/index.html": "<html>",
        "meeting_tool/static/remote.js": "//", "meeting_tool/glossaries/llm.txt": "LLM", "meeting_tool/desk/__main__.py": "",
        "meeting_tool/desk/assets/vad.onnx": "onnx", "meeting_tool/__pycache__/server.cpython-312.pyc": "pyc",
        "meeting_tool/desk/__pycache__/app.cpython-312.pyc": "pyc", "meeting_tool/notes.db": "private", "meeting_tool/x.wav": "audio",
        "pyproject.toml": "[project]\n", "desk-start.cmd": "@echo off\r\n", "desk.example.json": "{}", "README.md": "# r",
        "ARCHITECTURE.md": "# a", "server.example.json": "{}", "NOTES.md": "# p",
        "LICENSE": "MIT", "THIRD_PARTY_NOTICES.md": "# n",
        "data/meetings/1/meeting.db": "private", "data/meetings/1/audio/sys-000.wav": "private", ".venv/Lib/site-packages/anthropic/x.py": "",
        "models/breeze-asr-25-ct2/model.bin": "model", ".git/config": "", "tests/test_x.py": "",
        "recordings/a.m4a": "private",
    }.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode("utf-8"))
    return root


def files_in(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


def test_only_the_listed_files_are_copied(tmp_path):
    root, dest = fake_project(tmp_path), tmp_path / "out" / "meeting_tool"
    take, skipped = pack.pack(dest, root)
    assert files_in(dest) == sorted(p.as_posix() for p in take) == [
        "ARCHITECTURE.md", "LICENSE", "README.md", "THIRD_PARTY_NOTICES.md", "desk-start.cmd", "desk.example.json",
        "meeting_tool/__init__.py", "meeting_tool/desk/__main__.py", "meeting_tool/desk/assets/vad.onnx",
        "meeting_tool/glossaries/llm.txt", "meeting_tool/server.py", "meeting_tool/static/index.html",
        "meeting_tool/static/remote.js", "pyproject.toml"]
    assert [p.as_posix() for p in skipped] == ["meeting_tool/notes.db", "meeting_tool/x.wav"]   # 不是程式檔：不帶，而且說出來
    assert sorted(p.name for p in dest.iterdir()) == ["ARCHITECTURE.md", "LICENSE", "README.md", "THIRD_PARTY_NOTICES.md",
                                                      "desk-start.cmd", "desk.example.json", "meeting_tool", "pyproject.toml"]
    for name in PRIVATE:
        assert not (dest / name).exists(), name
    assert not list(dest.rglob("__pycache__")) and not list(dest.rglob("*.pyc"))
    assert (dest / "meeting_tool" / "server.py").read_bytes() == b"x = 1\r\n"      # 內容原樣，換行不變
    assert (dest / "desk-start.cmd").read_bytes() == b"@echo off\r\n"


def test_private_folders_are_never_even_looked_at(tmp_path, monkeypatch):
    """不只是不複製：會議資料、家用的套件那些資料夾，連列出來、打開都沒有。"""
    root, dest = fake_project(tmp_path), tmp_path / "out"
    touched: list[Path] = []
    real_iterdir, real_copy = Path.iterdir, shutil.copyfile

    def iterdir(self):
        touched.append(Path(self))
        return real_iterdir(self)

    def copyfile(src, dst, **kw):
        touched.append(Path(src))
        return real_copy(src, dst, **kw)
    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(shutil, "copyfile", copyfile)
    pack.pack(dest, root)
    monkeypatch.undo()
    inside = [p.resolve().relative_to(root.resolve()).parts[0] for p in touched if root.resolve() in p.resolve().parents]
    assert set(inside) <= {"meeting_tool", *pack.FILES} and "meeting_tool" in inside
    assert not [p for p in touched if "__pycache__" in p.parts]


def test_a_lock_file_is_taken_when_there_is_one(tmp_path):
    root = fake_project(tmp_path)
    (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    pack.pack(tmp_path / "out", root)
    assert (tmp_path / "out" / "uv.lock").read_text(encoding="utf-8") == "version = 1\n"


def test_the_python_version_file_is_taken_when_there_is_one(tmp_path):
    """.python-version 指定用哪一版 Python 安裝（漏打 --python 3.12 時 uv 也會照它選）：有就帶，內容原樣。"""
    root = fake_project(tmp_path)
    pack.pack(tmp_path / "without", root)
    assert not (tmp_path / "without" / ".python-version").exists()      # 沒有就不帶，也不會因此失敗
    (root / ".python-version").write_bytes(b"3.12\n")
    take, _ = pack.pack(tmp_path / "out", root)
    assert (tmp_path / "out" / ".python-version").read_bytes() == b"3.12\n"
    assert ".python-version" in [p.as_posix() for p in take]


def test_the_project_pins_python_3_12_for_the_install():
    """專案指定的 Python 和 desk-start.cmd、README.md、pyproject.toml 寫的安裝指令是同一版（只看內容，不看換行）。"""
    assert (ROOT / ".python-version").read_text(encoding="ascii").split() == ["3.12"]
    cmd = "uv sync --only-group desk --python 3.12"
    for name in ("desk-start.cmd", "README.md", "pyproject.toml"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert cmd in text, name
        # 每一處安裝指令都指定了版本（要改 Python 的版本，這幾個檔和 .python-version 要一起改）
        assert text.count("uv sync --only-group desk") == text.count(cmd), name


def test_the_tests_run_on_the_python_the_install_asks_for():
    """安裝指令指定的版本，就是跑測試的版本。換了 Python 之後這裡會錯：.python-version、
    desk-start.cmd、README.md、pyproject.toml 裡的 3.12 要跟著一起改。"""
    pinned = (ROOT / ".python-version").read_text(encoding="ascii").strip()
    assert pinned == f"{sys.version_info[0]}.{sys.version_info[1]}", "安裝指令指定的 Python 和跑測試的不是同一版"


def test_refuses_a_destination_inside_the_project_or_with_things_in_it(tmp_path):
    root = fake_project(tmp_path)
    before = files_in(root)
    for inside in (root, root / "out", root / "data" / "copy", root / "meeting_tool" / "x"):
        with pytest.raises(pack.PackError) as e:
            pack.pack(inside, root)
        assert "目的地不能在專案資料夾裡面" in str(e.value)
    full = tmp_path / "full"
    full.mkdir()
    (full / "something.txt").write_text("x", encoding="utf-8")
    a_file = tmp_path / "a-file"
    a_file.write_text("x", encoding="utf-8")
    for used in (full, a_file):
        with pytest.raises(pack.PackError) as e:
            pack.pack(used, root)
        assert "目的地已經有東西了" in str(e.value)
    assert files_in(root) == before and files_in(full) == ["something.txt"]
    empty = tmp_path / "empty"
    empty.mkdir()
    assert pack.pack(empty, root)[0]                                   # 空的資料夾可以


def test_a_missing_file_means_nothing_is_copied(tmp_path):
    root = fake_project(tmp_path)
    (root / "desk-start.cmd").unlink()
    with pytest.raises(pack.PackError) as e:
        pack.pack(tmp_path / "out", root)
    assert str(e.value) == "專案資料夾裡找不到 desk-start.cmd，沒有複製任何東西。"
    assert not (tmp_path / "out").exists()


def test_main_prints_what_it_did(tmp_path, monkeypatch, capsys):
    root = fake_project(tmp_path)
    monkeypatch.setattr(pack, "ROOT", root)
    monkeypatch.setattr(pack.pack, "__defaults__", (root,))
    dest = tmp_path / "out"
    pack.main([str(dest)])
    out = capsys.readouterr().out.splitlines()
    assert out == [f"已複製 14 個檔案到：{dest.resolve()}",
                   "meeting_tool 裡這幾個檔不是程式檔，沒有複製：meeting_tool/notes.db、meeting_tool/x.wav",
                   "沒有複製（也沒有打開）：data、.venv、models、.git、tests 和其他不在清單上的東西。",
                   "把這個資料夾帶到公司的開會電腦，照裡面 README.md「公司小程式版」的第 1 步安裝。"]
    with pytest.raises(SystemExit) as e:                               # 再做一次：目的地已經有東西
        pack.main([str(dest)])
    got = capsys.readouterr()
    assert e.value.code == 1 and got.out == "" and got.err.startswith("沒有複製：目的地已經有東西了")


def test_the_real_project_packs_into_a_folder_that_can_run(tmp_path):
    """真的專案資料夾：複製出來的東西裡沒有會議資料和家用的套件，而且另開一個程式、只看得到那個資料夾時，
    小程式版的入口載入得起來（沒有漏帶哪個檔）。只載入，不執行；設定和資料的位置都指到暫存資料夾。"""
    dest = tmp_path / "meeting_tool"
    take, skipped = pack.pack(dest)
    assert skipped == []                                              # meeting_tool/ 裡沒有不是程式的檔
    tops = sorted(p.name for p in dest.iterdir())
    assert tops == sorted(["meeting_tool", *pack.FILES, *(n for n in pack.OPTIONAL if (ROOT / n).is_file())])
    names = files_in(dest)
    for must in ("meeting_tool/desk/__main__.py", "meeting_tool/desk/assets/silero_vad_v6.onnx", "meeting_tool/static/index.html",
                 "meeting_tool/glossaries/llm.txt", "meeting_tool/server.py", "meeting_tool/capture.py"):
        assert must in names, must
    assert not [n for n in names if n.endswith((".db", ".wav", ".m4a", ".pyc", ".jsonl"))]
    for rel in take:
        assert (dest / rel).read_bytes() == (ROOT / rel).read_bytes(), rel
    env = {**os.environ, "PYTHONPATH": str(dest), "LOCALAPPDATA": str(tmp_path / "local"),
           "MEETING_TOOL_DATA": str(tmp_path / "data"), "PYTHONIOENCODING": "utf-8"}
    for name in ("MEETING_TOOL_DESK", "MEETING_TOOL_SERVER"):
        env.pop(name, None)
    code = ("import meeting_tool, meeting_tool.desk.__main__ as m, meeting_tool.desk.app, meeting_tool.desk.pack;"
            "print(meeting_tool.__file__); print(m.SETUP_HOW)")
    r = subprocess.run([sys.executable, "-c", code], cwd=str(dest), env=env, stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=120)
    out = r.stdout.decode("utf-8").splitlines()
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    assert Path(out[0]).resolve() == (dest / "meeting_tool" / "__init__.py").resolve()
    assert out[1] == "在會議助手的資料夾開終端機，執行 .\\desk-start.cmd --setup"
    assert not (tmp_path / "local").exists() and not (tmp_path / "data").exists()
