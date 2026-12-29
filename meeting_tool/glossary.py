"""固定名詞表：逐字稿出現表裡的詞時，由程式直接產生名詞小卡。

不呼叫模型、不連網、不花錢；說明是事先寫好的，不會有模型猜錯的問題。
名詞表放在 glossaries/<名稱>.txt，格式寫在檔案開頭。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

DIR = Path(__file__).resolve().parent / "glossaries"
PER_ROUND = 2    # 每輪最多顯示幾張，其餘排隊到下一輪
QUEUE_SEC = 90   # 排隊超過這麼久還沒輪到就放棄；之後再聽到會重新排隊
MAX_GLOSS = 40

_ALNUM = re.compile(r"[A-Za-z0-9]")


def key(text: str) -> str:
    """比對用的寫法：去掉空白、連字號、底線、點、斜線，轉小寫。"""
    return re.sub(r"[\s\-_./]+", "", text).lower()


@dataclass(frozen=True)
class Entry:
    term: str
    aliases: tuple[str, ...]  # 第一個是 term 本身
    gloss: str


def names() -> list[str]:
    return sorted(p.stem for p in DIR.glob("*.txt"))


def load(name: str) -> list[Entry]:
    path = DIR / f"{name}.txt"
    if not path.is_file():
        raise FileNotFoundError(f"找不到名詞表：{path}")
    entries: list[Entry] = []
    seen: dict[str, int] = {}
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 3 or not parts[0] or not parts[2]:
            raise ValueError(f"{path.name} 第 {n} 行格式不對：{line}")
        term, alias_text, gloss = parts
        if len(gloss) > MAX_GLOSS:
            raise ValueError(f"{path.name} 第 {n} 行的說明超過 {MAX_GLOSS} 字")
        aliases = tuple(dict.fromkeys([term] + [a.strip() for a in alias_text.split(",") if a.strip()]))
        for a in aliases:
            k = key(a)
            if k in seen:
                raise ValueError(f"{path.name} 第 {n} 行的「{a}」和第 {seen[k]} 行重複（空格、連字號不算差別）")
            seen[k] = n
        entries.append(Entry(term, aliases, gloss))
    return entries


def _pattern(alias: str) -> str:
    """空格和連字號可有可無；英文前後不能接著別的英數字；英文結尾可以加複數。
    網址、套件路徑、程式名稱裡的字不算（例如 example.org/llm/agent、agent.Client）。"""
    body = r"[\s\-]*".join(re.escape(p) for p in re.split(r"[\s\-]+", alias) if p)
    pre = r"(?<![A-Za-z0-9/.])" if _ALNUM.match(alias[0]) else ""
    suf = ""
    if _ALNUM.match(alias[-1]):
        suf = (r"(?:e?s)?" if alias[-1].isalpha() else "") + r"(?![A-Za-z0-9/]|\.[A-Za-z0-9])"
    return pre + body + suf


def _label(e: Entry, alias: str) -> str:
    """聽到的是另一種說法時，括號附上，讓人對得起來：LLM（大型語言模型）。"""
    a, t = key(alias), key(e.term)
    return e.term if a in t or t in a else f"{e.term}（{alias}）"


class Matcher:
    """一場會議一個。記得哪些名詞已經顯示過，同一個名詞只顯示一次。"""

    def __init__(self, entries: list[Entry], *, per_round: int = PER_ROUND, queue_sec: float = QUEUE_SEC):
        self.entries, self.per_round, self.queue_sec = entries, per_round, queue_sec
        self._pats = sorted(((re.compile(_pattern(a), re.I), e, a) for e in entries for a in e.aliases),
                            key=lambda x: -len(x[2]))  # 長的先比，比到的範圍短的不能再用
        self.shown: set[str] = set()
        self.queue: list[tuple[Entry, str, dict]] = []

    def find(self, text: str) -> list[tuple[Entry, str]]:
        used: list[tuple[int, int]] = []
        found: list[tuple[int, Entry, str]] = []
        for pat, e, alias in self._pats:
            for m in pat.finditer(text):
                if any(m.start() < b and a < m.end() for a, b in used):
                    continue
                used.append((m.start(), m.end()))
                found.append((m.start(), e, alias))
        return [(e, alias) for _, e, alias in sorted(found, key=lambda x: x[0])]

    def feed(self, segs: list[dict], now: float) -> list[dict]:
        """segs 每句要有 seg_id、t_start、text。回傳這一輪要顯示的名詞小卡。"""
        self.queue = [q for q in self.queue if now - q[2]["t_start"] <= self.queue_sec]
        waiting = {q[0].term for q in self.queue}
        for s in segs:
            for e, alias in self.find(s["text"]):
                if e.term not in self.shown and e.term not in waiting:
                    self.queue.append((e, alias, s))
                    waiting.add(e.term)
        out, self.queue = self.queue[:self.per_round], self.queue[self.per_round:]
        self.shown |= {e.term for e, _, _ in out}
        return [{"block": "tech", "kind": "glossary", "text": f"{_label(e, alias)}：{e.gloss}", "term": e.term,
                 "source_seg": s["seg_id"], "source_t": s["t_start"], "project_ref": ""} for e, alias, s in out]

    def known(self) -> list[Entry]:
        """已經顯示或正在排隊的名詞。給模型當「已經解釋過」的清單，模型就不會重複解釋。"""
        names = self.shown | {q[0].term for q in self.queue}
        return [e for e in self.entries if e.term in names]

    def mark_known(self, term: str) -> None:
        """模型已經解釋過的名詞，名詞表就不再顯示。"""
        hits = {e.term for e, _ in self.find(term)} | {e.term for _, e, a in self._pats if key(a) == key(term)}
        self.shown |= hits
        self.queue = [q for q in self.queue if q[0].term not in hits]
