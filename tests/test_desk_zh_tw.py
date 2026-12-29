"""公司小程式版：簡體字轉台灣繁體（meeting_tool/desk/zh_tw.py）。

對照表是手寫的；這裡用表的大小和內容的雜湊確認沒有被不小心改到。
"""
import hashlib
import json
import subprocess
import sys

import pytest

from meeting_tool.desk import zh_tw

TABLES_SHA256 = "d322d657b48e7edea3b934822ae8e92084a807ee9eb98bfb5cb422cd714abed7"


def test_table_sizes():
    assert (len(zh_tw.S1), len(zh_tw.S2), len(zh_tw.PHRASES), len(zh_tw.VARIANTS)) == (1123, 21, 194, 42)
    assert "".join(zh_tw.S2) == "后里周准范几干划云于并余冲采占据杰涂夸庄晒"


def test_tables_are_the_ones_that_were_copied():
    blob = json.dumps([sorted(getattr(zh_tw, n).items()) for n in ("S1", "S2", "PHRASES", "VARIANTS")], ensure_ascii=False)
    assert hashlib.sha256(blob.encode("utf-8")).hexdigest() == TABLES_SHA256, \
        "對照表的內容變了：確定要改的話，再更新這個雜湊"


def test_tables_are_well_formed():
    for table in (zh_tw.S1, zh_tw.S2, zh_tw.VARIANTS):
        assert all(len(a) == 1 and len(b) == 1 and a != b for a, b in table.items())
    assert not set(zh_tw.S1) & set(zh_tw.S2)
    assert all(len(a) >= 2 and len(a) == len(b) for a, b in zh_tw.PHRASES.items())
    # 轉出來的字不能又是「只有簡體才有」的字（不然轉兩次會和轉一次不一樣）
    assert not {b for b in zh_tw.S1.values()} & set(zh_tw.S1)


@pytest.mark.parametrize("text, want", [
    ("这个软件的头发后面里面什么复杂，台湾公里皇后", "這個軟件的頭髮後面裡面什麼複雜，台灣公里皇后"),
    ("我們在公里之後開會，皇后", "我們在公里之後開會，皇后"),
    ("API 的 deadline 是下週", "API 的 deadline 是下週"),
    ("", ""),
])
def test_required_vectors(text, want):
    assert zh_tw.to_tw(text) == want


@pytest.mark.parametrize("text, want", [
    ("我们下周一并处理", "我們下週一併處理"),             # 詞優先：一并 → 一併，不是 一並
    ("请回复这封邮件，不要重复", "請回覆這封郵件，不要重複"),   # 同一個「复」在不同的詞裡不一樣
    ("干净的饼干和干部", "乾淨的餅乾和幹部"),
    ("这个计划的关系很复杂", "這個計畫的關係很複雜"),
    ("软件和硬件", "軟件和硬件"),                         # 只換字形，不換用詞
    ("接着看内容", "接著看內容"),                         # 着、内 不是簡體的證據，但一律換成台灣的寫法
    ("臺灣的臺", "台灣的台"),
    ("周杰倫在莊園曬太陽", "周杰倫在莊園曬太陽"),          # 繁體文字裡的 周、杰 不動
    ("Kubernetes 的 pod 重启了", "Kubernetes 的 pod 重啟了"),
])
def test_more_vectors(text, want):
    assert zh_tw.to_tw(text) == want


def test_traditional_text_keeps_shared_characters_unless_forced():
    text = "四周都是里長的范圍"
    assert zh_tw.to_tw(text) == text
    assert zh_tw.to_tw("后面", force=True) == "後面" and zh_tw.to_tw("后面") == "后面"
    assert zh_tw.to_tw("公里", force=True) == "公里"      # 該留著的詞，強制也不動


def test_is_simplified():
    assert zh_tw.is_simplified("这") and zh_tw.is_simplified("们")
    assert not zh_tw.is_simplified("這") and not zh_tw.is_simplified("后")
    assert not zh_tw.is_simplified("着") and not zh_tw.is_simplified("a") and not zh_tw.is_simplified("，")


@pytest.mark.parametrize("text", [
    "这个软件的头发后面里面什么复杂，台湾公里皇后", "我們在公里之後開會，皇后", "API 的 deadline 是下週", "",
    "我们下周一并处理", "干净的饼干和干部", "接着看内容", "臺灣的臺", "".join(zh_tw.S1), "".join(zh_tw.S2),
    "".join(zh_tw.PHRASES), "".join(zh_tw.VARIANTS), "".join(zh_tw.S1.values()), "".join(zh_tw.PHRASES.values()),
])
def test_converting_twice_changes_nothing(text):
    once = zh_tw.to_tw(text)
    assert zh_tw.to_tw(once) == once


def test_every_s1_character_is_converted_and_never_comes_back():
    for simp, trad in zh_tw.S1.items():
        assert zh_tw.to_tw(simp) == zh_tw.VARIANTS.get(trad, trad)
    assert not any(c in zh_tw.S1 for c in zh_tw.to_tw("".join(zh_tw.S1)))


def test_module_imports_only_the_standard_library():
    code = ("import sys\n"
            "before = set(sys.modules)\n"
            "import meeting_tool.desk.zh_tw\n"
            "new = set(sys.modules) - before\n"
            "std = set(sys.stdlib_module_names)\n"
            "bad = sorted(m for m in new if m.split('.')[0] not in std and not m.startswith('meeting_tool'))\n"
            "ours = sorted(m for m in new if m.startswith('meeting_tool'))\n"
            "print(bad, ours)\n")
    out = subprocess.run([sys.executable, "-X", "utf8", "-c", code], capture_output=True, text=True, encoding="utf-8",
                         timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[] ['meeting_tool', 'meeting_tool.desk', 'meeting_tool.desk.zh_tw']"
