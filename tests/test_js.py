"""手機收音的 JavaScript：用 node 跑 tests/js 的單元測試、檢查兩個檔的語法。

recorder.js、rec-worklet.js 在 iPhone、iPad 的 Safari 上跑，邏輯都寫成可以注入假物件的類別，
所以不用瀏覽器、不用真的麥克風或網路就能測。沒有裝 node 的電腦就跳過。
"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "meeting_tool" / "static"


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("沒有 node：手機收音的 JavaScript 測試要裝 Node.js 才跑得了")
    return node


def _run(args: list[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout)


@pytest.mark.parametrize("name", ["recorder.js", "rec-worklet.js"])
def test_static_js_syntax(name):
    r = _run([_node(), "--check", str(STATIC / name)], timeout=60)
    assert r.returncode == 0, r.stderr


def test_js_unit_tests():
    r = _run([_node(), "--test", "tests/js"], timeout=600)
    assert r.returncode == 0, (r.stdout[-8000:] + "\n" + r.stderr[-4000:])
    assert "ℹ fail 0" in r.stdout
