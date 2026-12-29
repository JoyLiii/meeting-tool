"""專案資料夾：開會前指定一個資料夾，在本機建立全文索引；
會議中每一輪只把和當下話題有關的片段送給模型，手動提問時也搜尋。

- 索引：SQLite 內建的全文搜尋（FTS5，trigram 分詞）。少於 3 個字的詞 trigram 查不到，改用 LIKE。
  放在 data/projects/<資料夾路徑的雜湊>/index.db，可以隨時刪掉重建；開會前依修改時間、大小、雜湊值增量更新。
- 範圍：副檔名白名單（文件、程式碼、設定檔），不靠 .gitignore。資料類檔案（csv、xlsx、sql、db）不在白名單裡。
  相依套件與隱藏資料夾、檔名像金鑰或密碼的設定檔、太大的檔案、符號連結都排除，並列給使用者看。
- 疑似金鑰、密碼、連線字串的那一行換成說明文字（和釘選檔案相同，行號不變），換掉的行列給使用者看。
- 片段：Markdown 依標題切並帶上標題路徑；Python 依最上層的函式與類別；其他程式碼依看得出來的定義；
  切不出來或太長時才用固定長度。每個片段標明「路徑:起行-迄行」，就是條目的出處。
- 每輪固定帶的內容：根目錄的 README（太長只取前段）和專案大綱（檔案清單、標題、函式與類別名稱，由程式產生）。
- 每輪的搜尋：程式先用新逐字稿裡的英文詞、專案裡出現過的名稱直接搜；模型上一輪提出的查詢詞（lookups）當補充。
  查詢詞只當純文字比對，只查索引，不接受路徑。
- 重播：每一輪的片段沿用來源會議存下的輸入，不重新搜尋（RecordedProject），原資料夾不在也能重播。
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import sqlite3
import stat as stat_mod
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import pins as pins_mod
from . import store as st
from .pins import REDACT_VERSION, Unsupported, est_tokens

# ---- 範圍 ----
DOC_EXT = {".md", ".markdown", ".txt", ".rst", ".adoc", ".docx"}
CODE_EXT = {".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".vue", ".svelte", ".java", ".kt", ".kts",
            ".scala", ".go", ".rs", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".rb", ".php", ".swift", ".m", ".dart",
            ".lua", ".r", ".sh", ".bash", ".ps1", ".bat", ".cmd", ".html", ".htm", ".css", ".scss", ".less",
            ".proto", ".graphql", ".tf"}
CONF_EXT = {".toml", ".yaml", ".yml", ".ini", ".cfg", ".json", ".xml", ".gradle", ".properties"}
PLAIN_NAMES = {"readme", "dockerfile", "makefile", "jenkinsfile", "procfile"}   # 沒有副檔名但常見的文字檔
SKIP_DIRS = {"node_modules", "bower_components", "vendor", "venv", "__pycache__", "dist", "build", "target",
             "site-packages", "obj"}
SKIP_NAMES = {"package-lock.json", "pnpm-lock.yaml", "npm-shrinkwrap.json"}
# 設定檔或文件的檔名像是放金鑰、密碼的：整份不索引（程式碼檔不看檔名，靠內容掃描）
_SECRET_NAME = re.compile(r"(?i)(secret|credential|passwd|password|private[_\-]?key|service[_\-]?account|token|apikey|api[_\-]key)")
MAX_FILES = 3000
MAX_FILE_BYTES = 500_000
MAX_TOTAL_BYTES = 60_000_000

# ---- 片段與提示的上限 ----
CHUNK_TOKENS = 400      # 固定長度切的目標大小
CHUNK_MAX = 800         # 依標題或函式切出來的片段超過這個大小就再切
OUTLINE_TOKENS = 3000
README_TOKENS = 3000
HITS_TOKENS = 4000      # 每輪搜尋結果的上限
HITS_LIMIT = 12
MAX_QUERY_TERMS = 12
PER_TERM = 20           # 每個查詢詞最多取幾個片段來排序
RECENT_FILL = 3         # 提問：問題本身搜到的片段少於這個數，才用最近的逐字稿補搜
SOLO_MAX = 3            # 只靠同一個詞搜到的片段，每輪最多送幾個
COMMON_MAX = 40         # 一個詞出現在這麼多片段以上就太常見，搜了也分不出哪一段相關
INDEX_VERSION = "4." + REDACT_VERSION   # 索引的格式和換掉金鑰的樣式；不一樣就清掉重建（索引隨時可以重建）
MAX_LOOKUPS = 3
LOOKUP_CHARS = 60
README_NAMES = ("readme.md", "readme.markdown", "readme.txt", "readme.rst", "readme")

STOPWORDS = set(
    "the and for that this with from you are was were have has had not but can will would could should its it's "
    "all one two out use get got just like then than them they their there here our your what when where which who "
    "why how into about also some any more most very really going want need know think thing things yeah okay right "
    "well actually basically kind sort lot let's lets that's there's i'm we're you're don't doesn't didn't can't "
    "because been being does did doing done over under after before these those such only other each much many "
    "make made take see say said way now new "
    "a an is in on at to of it be as by or if so we he she me my do no up us am i ok oh uh um yes yep "
    # 文件裡到處都有的章節名稱，講者說到這些字不代表在談那一節
    "overview usage background introduction summary notes example examples todo misc general details description "
    "contents references changelog license readme".split()
)


def project_id(root: Path) -> str:
    return hashlib.sha256(os.path.normcase(str(root)).encode("utf-8")).hexdigest()[:12]


def projects_dir() -> Path:
    return st.data_root() / "projects"


def check_folder(path: str) -> Path:
    """使用者輸入的路徑 → 真實路徑。太大的範圍（整個磁碟、家目錄、桌面、文件）直接拒絕。"""
    raw = path.strip().strip('"').strip()
    if not raw:
        raise Unsupported("請輸入資料夾的路徑")
    p = Path(raw)
    if not p.is_absolute():
        raise Unsupported("請輸入完整路徑，例如 D:\\work\\my-project")
    try:
        real = p.resolve(strict=True)
    except OSError:
        raise Unsupported("找不到這個資料夾")
    if not real.is_dir():
        raise Unsupported("這不是資料夾")
    if real.parent == real:
        raise Unsupported("不能選整個磁碟，請選專案的資料夾")
    home = Path.home().resolve()
    if real == home or real in home.parents:
        raise Unsupported("不能選家目錄或它的上層，請選專案的資料夾")
    wide = {"desktop", "documents", "downloads", "桌面", "文件", "下載", "onedrive"}
    if real.parent == home and (real.name.lower() in wide or real.name.lower().startswith("onedrive")):
        raise Unsupported(f"「{real.name}」的範圍太大，請選裡面的專案資料夾")
    if real.parent.parent == home and real.parent.name.lower().startswith("onedrive") and real.name.lower() in wide:
        raise Unsupported(f"「{real.name}」的範圍太大，請選裡面的專案資料夾")
    for env in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        v = os.environ.get(env)
        if v and (real == Path(v) or Path(v) in real.parents):
            raise Unsupported("不能選系統或程式安裝的資料夾")
    return real


def _is_link(p: str) -> bool:
    return os.path.islink(p) or (hasattr(os.path, "isjunction") and os.path.isjunction(p))


def kind_of(rel: str) -> str | None:
    """白名單：回傳 md、py、code、conf、text；不在白名單裡回傳 None。"""
    name = rel.rsplit("/", 1)[-1].lower()
    ext = os.path.splitext(name)[1]
    if name in PLAIN_NAMES and not ext:
        return "text"
    if ext in (".md", ".markdown"):
        return "md"
    if ext == ".py":
        return "py"
    if ext in DOC_EXT:
        return "text"
    if ext in CODE_EXT:
        return "code"
    if ext in CONF_EXT:
        return "conf"
    return None


def scan(root: Path) -> tuple[list[dict], dict]:
    """走過資料夾，回傳（要索引的檔案, 排除的項目）。不跟隨符號連結。"""
    files: list[dict] = []
    ex: dict = {"dirs": [], "ext": {}, "names": [], "big": [], "links": [], "cloud": []}
    total = 0
    for cur, dirs, names in os.walk(root, followlinks=False):
        rel_dir = Path(cur).relative_to(root).as_posix()
        keep = []
        for d in sorted(dirs):
            full = os.path.join(cur, d)
            rel = d if rel_dir == "." else f"{rel_dir}/{d}"
            if _is_link(full):
                ex["links"].append(rel + "/")
            elif d.startswith(".") or d.lower() in SKIP_DIRS or os.path.exists(os.path.join(full, "pyvenv.cfg")):
                ex["dirs"].append(rel + "/")
            else:
                keep.append(d)
        dirs[:] = keep
        for n in sorted(names):
            full = os.path.join(cur, n)
            rel = n if rel_dir == "." else f"{rel_dir}/{n}"
            if _is_link(full):
                ex["links"].append(rel)
                continue
            kind = kind_of(rel)
            low = n.lower()
            if low.startswith(".env") or (kind in ("conf", "text", "md") and _SECRET_NAME.search(n)):
                ex["names"].append(rel)   # .env 沒有副檔名，要在下面那個檢查之前列出來，使用者才看得到它被擋下
                continue
            if kind is None or low in SKIP_NAMES or low.endswith((".min.js", ".min.css")):
                ext = os.path.splitext(low)[1] or "（沒有副檔名）"
                ex["ext"][ext] = ex["ext"].get(ext, 0) + 1
                continue
            try:
                s = os.stat(full)
            except OSError:
                continue
            if not stat_mod.S_ISREG(s.st_mode):
                continue
            if getattr(s, "st_file_attributes", 0) & (0x1000 | 0x400000):   # 雲端同步、還沒下載的檔案：讀了會觸發下載
                ex["cloud"].append(rel)
                continue
            if s.st_size > MAX_FILE_BYTES:
                ex["big"].append(rel)
                continue
            total += s.st_size
            files.append({"rel": rel, "path": full, "size": s.st_size, "mtime_ns": s.st_mtime_ns, "kind": kind})
            if len(files) > MAX_FILES:
                raise Unsupported(f"可以索引的檔案超過 {MAX_FILES:,} 個，請選小一點的資料夾")
            if total > MAX_TOTAL_BYTES:
                raise Unsupported(f"可以索引的檔案超過 {MAX_TOTAL_BYTES // 1_000_000} MB，請選小一點的資料夾")
    return files, ex


# ---- 切片 ----
_DEF = re.compile(
    r"^(?:(?:export|default|public|private|protected|internal|static|final|abstract|async|sealed|open|data|pub|unsafe|"
    r"extern|inline|declare)\s+)*(?:function\*?|class|interface|struct|enum|trait|impl|def|func|fn|type|module|"
    r"namespace|object|record)\s+(?:\([^)]*\)\s*)?([A-Za-z_$][\w$]*)")
_DEF_VAR = re.compile(r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\(|function\b|[A-Za-z_$][\w$]*\s*=>)")


def _split_fixed(lines: list[str], start: int, end: int, title: str) -> list[dict]:
    """把第 start 到 end 行（從 1 起、含頭尾）切成約 CHUNK_TOKENS 的片段，盡量切在空行。"""
    out: list[dict] = []
    s, used = start, 0
    for i in range(start, end + 1):
        used += est_tokens(lines[i - 1]) + 1
        blank = not lines[i - 1].strip()
        if i < end and ((used >= CHUNK_TOKENS and blank) or used >= CHUNK_TOKENS * 3 // 2):
            out.append((s, i))
            s, used = i + 1, 0
    out.append((s, end))
    chunks = []
    for k, (a, b) in enumerate(out):
        while a <= b and not lines[a - 1].strip():
            a += 1
        while b >= a and not lines[b - 1].strip():
            b -= 1
        if a <= b:
            chunks.append({"start": a, "end": b, "title": title if len(out) == 1 else f"{title}（第 {k + 1} 段）",
                           "body": "\n".join(lines[a - 1:b])})
    return chunks


def _add(chunks: list[dict], lines: list[str], start: int, end: int, title: str) -> None:
    while start <= end and not lines[start - 1].strip():
        start += 1
    while end >= start and not lines[end - 1].strip():
        end -= 1
    if start > end:
        return
    body = "\n".join(lines[start - 1:end])
    if est_tokens(body) > CHUNK_MAX:
        chunks += _split_fixed(lines, start, end, title)
    else:
        chunks.append({"start": start, "end": end, "title": title, "body": body})


def _md_heads(lines: list[str]) -> list[tuple[int, int, str]]:
    """（行號, 層級, 標題）。程式碼區塊裡以 # 開頭的行不算標題。"""
    heads, fence = [], None
    for i, l in enumerate(lines, 1):
        s = l.lstrip()
        m = re.match(r"(`{3,}|~{3,})", s)
        if m:
            if fence is None:
                fence = m.group(1)[0]
            elif s.startswith(fence * 3):
                fence = None
            continue
        if fence is None:
            m = re.match(r"(#{1,6})\s+(.*\S)", l)
            if m:
                heads.append((i, len(m.group(1)), m.group(2).strip().rstrip("#").strip()))
    return heads


def chunk_file(rel: str, text: str, kind: str) -> tuple[list[dict], list[str]]:
    """回傳（片段, 大綱用的名稱）。片段的 start、end 是行號（從 1 起、含頭尾）。"""
    lines = text.split("\n")
    n = len(lines)
    chunks: list[dict] = []
    names: list[str] = []
    if kind == "md":
        heads = _md_heads(lines)
        if not heads:
            _add(chunks, lines, 1, n, rel)
        else:
            if heads[0][0] > 1:
                _add(chunks, lines, 1, heads[0][0] - 1, rel)
            stack: list[tuple[int, str]] = []
            for k, (ln, level, title) in enumerate(heads):
                stack = [p for p in stack if p[0] < level] + [(level, title)]
                end = heads[k + 1][0] - 1 if k + 1 < len(heads) else n
                _add(chunks, lines, ln, end, " > ".join(t for _, t in stack))
                if level <= 3:
                    names.append(title)
            # 只有標題那一行的片段沒有內容可看（標題已經在下面各段的標題路徑裡）
            chunks = [c for c in chunks if c["start"] != c["end"] or not c["body"].lstrip().startswith("#")]
    elif kind == "py":
        try:
            nodes = [x for x in ast.parse(text).body if isinstance(x, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))]
        except (SyntaxError, ValueError, RecursionError):
            nodes = []
        if not nodes:
            _add(chunks, lines, 1, n, rel)
        else:
            pos = 1
            for k, node in enumerate(nodes):
                start = min([node.lineno] + [d.lineno for d in node.decorator_list])
                if start > pos:   # 定義之間的模組層級程式（匯入、常數）
                    _add(chunks, lines, pos, start - 1, "(模組開頭)" if k == 0 else "(模組層級的程式)")
                _add(chunks, lines, start, node.end_lineno or start, node.name)
                names.append(node.name)
                pos = (node.end_lineno or start) + 1
            if pos <= n:
                _add(chunks, lines, pos, n, "(模組層級的程式)")
    elif kind == "code":
        marks = []
        for i, l in enumerate(lines, 1):
            m = _DEF.match(l) or _DEF_VAR.match(l)
            if m:
                marks.append((i, m.group(1)))
        if not marks:
            _add(chunks, lines, 1, n, rel)
        else:
            if marks[0][0] > 1:
                _add(chunks, lines, 1, marks[0][0] - 1, "(檔案開頭)")
            for k, (ln, name) in enumerate(marks):
                _add(chunks, lines, ln, marks[k + 1][0] - 1 if k + 1 < len(marks) else n, name)
                names.append(name)
    else:
        _add(chunks, lines, 1, n, rel)
    seen: set[str] = set()
    names = [x for x in names if not (x in seen or seen.add(x))]
    return chunks, names


# ---- 名稱：直接搜尋用的詞、查證用的詞 ----
_DOCNO = re.compile(r"\b[A-Z]{2,}-\d{2,}\b")


def _distinct(name: str) -> bool:
    """夠特別、不會和一般用語混淆的名稱：檔名、UserStore、fetch_user、SOP-0100 這類。"""
    if len(name) < 6 or not re.fullmatch(r"[A-Za-z0-9_.$/\-]+", name):
        return False
    return bool(re.search(r"[a-z0-9][A-Z]|[_.\-/]|\d", name))


def vocab_from_titles(titles: list[str], rels: list[str]) -> list[str]:
    """專案裡的標題用詞、符號名稱、檔名，用來在逐字稿裡找可以直接搜尋的詞。"""
    vocab: set[str] = set()
    for t in titles:
        for part in re.split(r"[\s>：:、，,（）()/\-]+", t):
            if re.fullmatch(r"[㐀-鿿]{2,}", part) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{2,}", part):
                vocab.add(part)
    for r in rels:
        stem = os.path.splitext(r.rsplit("/", 1)[-1])[0]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_\-]{3,}", stem) and stem.lower() not in ("readme", "index", "main", "__init__"):
            vocab.add(stem)
    return sorted(vocab, key=lambda v: (-len(v), v))


def build_outline(files: list[dict], budget: int = OUTLINE_TOKENS) -> tuple[str, bool]:
    """檔案清單加上其中的標題或符號。超過上限時先減少每個檔案列出的名稱，再不行就只列一部分檔案。
    回傳（大綱, 有沒有被截斷）。"""
    def render(cap: int | None) -> str:
        out = []
        for f in files:
            names = f["names"] if cap is None else f["names"][:cap]
            more = "…" if cap is not None and len(f["names"]) > cap and cap > 0 else ""
            out.append(f["rel"] + (f"：{'、'.join(names)}{more}" if names else ""))
        return "\n".join(out)

    for cap in (None, 8, 4, 2, 0):
        text = render(cap)
        if est_tokens(text) <= budget:
            return text, cap is not None
    kept, used = [], 0
    for f in sorted(files, key=lambda f: (f["rel"].count("/"), f["rel"])):   # 淺的優先
        cost = est_tokens(f["rel"]) + 1
        if used + cost > budget - 30:
            break
        kept.append(f["rel"])
        used += cost
    return "\n".join(sorted(kept)) + f"\n（另有 {len(files) - len(kept)} 個檔案沒有列出）", True


def fixed_sha(readme: dict | None, outline: str) -> str:
    return hashlib.sha256(json.dumps({"readme": readme, "outline": outline}, ensure_ascii=False,
                                     sort_keys=True).encode("utf-8")).hexdigest()


# ---- 索引 ----
DDL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT, rel TEXT NOT NULL UNIQUE, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
    sha TEXT NOT NULL, kind TEXT NOT NULL, lines INTEGER NOT NULL, tokens INTEGER NOT NULL, redacted TEXT NOT NULL,
    names TEXT NOT NULL, docnos TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, file_id INTEGER NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
    title TEXT NOT NULL, body TEXT NOT NULL, tokens INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS chunks_file ON chunks (file_id);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(path, title, body, tokenize='trigram');
CREATE VIRTUAL TABLE IF NOT EXISTS ftw USING fts5(name, title, body, tokenize='porter unicode61');
"""
# fts（trigram）：中文和任意子字串。ftw（整詞、英文詞形還原）：英文詞要整個詞相同才算，
# 不然 set 會搜到 settings、tome 會搜到 customer，送出一堆不相關的片段。

_CAMEL = re.compile(r"[A-Za-z0-9]*[a-z0-9][A-Z][A-Za-z0-9]*")
_CAMEL_CUT = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_HAS_CJK = re.compile(r"[㐀-鿿]")


def _wordize(text: str) -> str:
    """給整詞索引用：UserStore 後面補上拆開的 User Store，講「user store」才搜得到。"""
    return _CAMEL.sub(lambda m: m.group(0) + " " + _CAMEL_CUT.sub(" ", m.group(0)), text)


def _is_word_term(term: str) -> bool:
    """沒有中文的詞走整詞比對；含中文的、或是帶資料夾的路徑（docs/guide/0001.md）走子字串比對。"""
    return not _HAS_CJK.search(term) and "/" not in term and bool(re.search(r"[A-Za-z0-9]", term))


def _quoted(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


class Index:
    """一個專案資料夾的索引。所有操作用同一把鎖，會議中的搜尋和面板的查詢不會撞在一起。"""

    def __init__(self, root: Path):
        self.root = root
        self.id = project_id(root)
        self.dir = projects_dir() / self.id
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.dir / "index.db", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        if self._get("version") != INDEX_VERSION:   # 舊格式的索引：清掉，下次檢查時重建
            for table in ("fts", "ftw", "chunks", "files"):
                self._db.execute(f"DROP TABLE IF EXISTS {table}")
        self._db.executescript(DDL)
        self._set("version", INDEX_VERSION)
        self._set("root", str(root))
        self._db.commit()
        self._df: dict[str, int] = {}

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _set(self, key: str, value) -> None:
        v = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        self._db.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, v))

    def _get(self, key: str, default=None):
        r = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return r["value"] if r else default

    # ---- 建立與更新 ----
    def update(self, progress: Callable[[str], None] | None = None) -> dict:
        """掃描資料夾、增量更新索引，回傳給確認畫面的摘要。"""
        progress = progress or (lambda msg: None)
        files, ex = scan(self.root)
        unreadable: list[dict] = []
        with self._lock:
            old = {r["rel"]: r for r in self._db.execute("SELECT * FROM files")}
            changed = 0
            for n, f in enumerate(files, 1):
                row = old.pop(f["rel"], None)
                if row is not None and row["size"] == f["size"] and row["mtime_ns"] == f["mtime_ns"] and row["kind"] == f["kind"]:
                    continue
                try:
                    data = Path(f["path"]).read_bytes()
                except OSError as e:
                    unreadable.append({"rel": f["rel"], "why": f"讀不到（{type(e).__name__}）"})
                    self._drop(row)
                    continue
                sha = hashlib.sha256(data).hexdigest()
                if row is not None and row["sha"] == sha and row["kind"] == f["kind"]:
                    self._db.execute("UPDATE files SET size = ?, mtime_ns = ? WHERE id = ?", (f["size"], f["mtime_ns"], row["id"]))
                    continue
                self._drop(row)
                try:
                    text, hit = pins_mod.redact(pins_mod.to_text(f["rel"], data))
                except Unsupported as e:
                    unreadable.append({"rel": f["rel"], "why": str(e)})
                    continue
                chunks, names = chunk_file(f["rel"], text, f["kind"])
                docnos = sorted(set(_DOCNO.findall(text)))[:50]
                fid = self._db.execute(
                    "INSERT INTO files (rel, size, mtime_ns, sha, kind, lines, tokens, redacted, names, docnos) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (f["rel"], f["size"], f["mtime_ns"], sha, f["kind"], len(text.splitlines()) or 1, est_tokens(text),
                     json.dumps(hit), json.dumps(names, ensure_ascii=False), json.dumps(docnos))).lastrowid
                for c in chunks:
                    cid = self._db.execute("INSERT INTO chunks (file_id, start, end, title, body, tokens) VALUES (?,?,?,?,?,?)",
                                           (fid, c["start"], c["end"], c["title"], c["body"], est_tokens(c["body"]))).lastrowid
                    self._db.execute("INSERT INTO fts (rowid, path, title, body) VALUES (?,?,?,?)",
                                     (cid, f["rel"], c["title"], c["body"]))
                    self._db.execute("INSERT INTO ftw (rowid, name, title, body) VALUES (?,?,?,?)",
                                     (cid, _wordize(f["rel"].rsplit("/", 1)[-1]), _wordize(c["title"]), _wordize(c["body"])))
                changed += 1
                if changed % 50 == 0:
                    progress(f"建立索引中：{n}／{len(files)} 個檔案")
            for row in old.values():   # 已經刪掉或現在被排除的檔案
                self._drop(row)
            # 上次讀不出來的檔案沒有留紀錄，這次會再試一次；讀不出來的清單每次重算
            self._set("excluded", {**ex, "unreadable": unreadable})
            self._set("updated_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
            self._df.clear()
            self._db.commit()
            return self.summary()

    def _drop(self, row) -> None:
        if row is None:
            return
        ids = [r[0] for r in self._db.execute("SELECT id FROM chunks WHERE file_id = ?", (row["id"],))]
        self._db.executemany("DELETE FROM fts WHERE rowid = ?", [(i,) for i in ids])
        self._db.executemany("DELETE FROM ftw WHERE rowid = ?", [(i,) for i in ids])
        self._db.execute("DELETE FROM chunks WHERE file_id = ?", (row["id"],))
        self._db.execute("DELETE FROM files WHERE id = ?", (row["id"],))

    # ---- 讀取 ----
    def files(self) -> list[dict]:
        with self._lock:
            return [{"rel": r["rel"], "sha": r["sha"], "kind": r["kind"], "lines": r["lines"], "tokens": r["tokens"],
                     "redacted": json.loads(r["redacted"]), "names": json.loads(r["names"]), "docnos": json.loads(r["docnos"])}
                    for r in self._db.execute("SELECT * FROM files ORDER BY rel")]

    def n_chunks(self) -> int:
        with self._lock:
            return self._db.execute("SELECT count(*) FROM chunks").fetchone()[0]

    def readme(self) -> dict | None:
        """根目錄的 README，每輪固定帶著。太長時只取前段（出處的行數跟著縮短）。"""
        with self._lock:
            rows = {r["rel"].lower(): r for r in self._db.execute("SELECT * FROM files WHERE rel NOT LIKE '%/%'")}
            row = next((rows[n] for n in README_NAMES if n in rows), None)
            if row is None:
                return None
            parts = self._db.execute("SELECT start, end, body FROM chunks WHERE file_id = ? ORDER BY start", (row["id"],)).fetchall()
        lines: dict[int, str] = {}
        for p in parts:
            for k, l in enumerate(p["body"].split("\n")):
                lines[p["start"] + k] = l
        if not lines:
            return None
        last = max(lines)
        out, used, n = [], 0, 0
        for i in range(1, last + 1):
            used += est_tokens(lines.get(i, "")) + 1
            if used > README_TOKENS:
                break
            out.append(lines.get(i, ""))
            n = i
        if n == 0:
            return None
        return {"name": row["rel"], "ref": f"{row['rel']}:1-{n}", "text": "\n".join(out), "lines": n,
                "tokens": est_tokens("\n".join(out)), "truncated": n < last}

    def fixed(self) -> dict:
        """每輪固定帶的內容和查證用的名稱。會議開始時取一次，存進會議資料庫。"""
        files = self.files()
        readme = self.readme()
        outline, truncated = build_outline(files)
        with self._lock:
            titles = [r[0] for r in self._db.execute("SELECT DISTINCT title FROM chunks")]
        rels = [f["rel"] for f in files]
        names = {n for f in files for n in f["names"]} | {d for f in files for d in f["docnos"]}
        names |= set(rels) | {r.rsplit("/", 1)[-1] for r in rels}
        return {
            "readme": readme, "outline": outline, "outline_truncated": truncated,
            "outline_tokens": est_tokens(outline), "sha": fixed_sha(readme, outline),
            "index_sha": hashlib.sha256(json.dumps([(f["rel"], f["sha"]) for f in files]).encode("utf-8")).hexdigest(),
            "vocab": vocab_from_titles(titles, rels), "names": sorted(n for n in names if _distinct(n)), "files": rels,
        }

    def summary(self) -> dict:
        """確認畫面要看的東西：真實路徑、各類型的檔案數、每輪必送的內容全文、排除與換掉的項目。"""
        files = self.files()
        fx = self.fixed()
        by_ext: dict[str, int] = {}
        for f in files:
            ext = os.path.splitext(f["rel"])[1].lower() or f["rel"].rsplit("/", 1)[-1]
            by_ext[ext] = by_ext.get(ext, 0) + 1
        with self._lock:
            ex = json.loads(self._get("excluded", "{}"))
            updated = self._get("updated_at", "")
        return {
            "id": self.id, "root": str(self.root), "name": self.root.name, "files": len(files), "chunks": self.n_chunks(),
            "tokens": sum(f["tokens"] for f in files), "by_ext": dict(sorted(by_ext.items(), key=lambda kv: (-kv[1], kv[0]))),
            "excluded": ex, "redacted": [{"rel": f["rel"], "lines": f["redacted"]} for f in files if f["redacted"]],
            "readme": fx["readme"], "outline": fx["outline"], "outline_truncated": fx["outline_truncated"],
            "outline_tokens": fx["outline_tokens"], "sha": fx["sha"], "index_sha": fx["index_sha"], "updated_at": updated,
        }

    # ---- 搜尋 ----
    def _match(self, term: str, limit: int | None, plain: bool = False) -> list[int] | int:
        """一個詞搜到的片段（limit 是 None 時只回傳個數）。查詢詞只當純文字。
        plain：一般的詞不比對檔名，講者說到 app 不代表在談 app.py。資料夾名稱一律不比對。"""
        term = term.strip()
        if len(term) < 2:
            return 0 if limit is None else []
        like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        if _is_word_term(term):      # 英文、識別字：整詞比對，photo_service 這類當成相鄰的幾個詞
            q = ("{title body} : " if plain else "") + _quoted(term)
            count = ("SELECT count(*) FROM ftw WHERE ftw MATCH ?", (q,))
            rows = ("SELECT rowid FROM ftw WHERE ftw MATCH ? ORDER BY bm25(ftw, 3.0, 4.0, 1.0), rowid LIMIT ?", (q, limit))
        elif len(term) >= 3:         # 中文：子字串比對
            count = ("SELECT count(*) FROM fts WHERE fts MATCH ?", (_quoted(term),))
            rows = ("SELECT rowid FROM fts WHERE fts MATCH ? ORDER BY bm25(fts, 2.0, 4.0, 1.0), rowid LIMIT ?", (_quoted(term), limit))
        else:                        # 兩個字的中文詞 trigram 查不到，改用 LIKE
            where = "body LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\'"
            count = (f"SELECT count(*) FROM chunks WHERE {where}", (like, like))
            rows = (f"SELECT id FROM chunks WHERE {where} ORDER BY (title LIKE ? ESCAPE '\\') DESC, id LIMIT ?", (like, like, like, limit))
        with self._lock:
            try:
                if limit is None:
                    return self._db.execute(*count).fetchone()[0]
                return [r[0] for r in self._db.execute(*rows)]
            except sqlite3.OperationalError:   # 分詞後什麼都不剩的詞
                return 0 if limit is None else []

    def df(self, term: str, plain: bool = False) -> int:
        """有幾個片段含這個詞。用來挑掉搜不到和太常見的詞。"""
        key = (term.strip().lower(), plain)
        if key not in self._df:
            self._df[key] = self._match(term, None, plain)
        return self._df[key]

    def file_chunks(self, term: str) -> list[int]:
        """查詢詞正好是專案裡某一個檔案的路徑或檔名（模型從大綱裡挑了一個檔案想看）：那個檔案的片段，照順序。"""
        rel = term.strip().replace("\\", "/").lower()
        if "." not in rel and "/" not in rel:
            return []
        with self._lock:
            ids = [r[0] for r in self._db.execute("SELECT id FROM files WHERE lower(rel) = ?", (rel,))]
            if not ids and "/" not in rel:
                like = "%/" + rel.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                ids = [r[0] for r in self._db.execute("SELECT id FROM files WHERE lower(rel) LIKE ? ESCAPE '\\'", (like,))]
            if len(ids) != 1:
                return []
            return [r[0] for r in self._db.execute("SELECT id FROM chunks WHERE file_id = ? ORDER BY start", (ids[0],))]

    def too_common(self, df: int) -> bool:
        return df > max(4, min(self.n_chunks() // 5, COMMON_MAX))

    def search(self, terms: list, limit: int = HITS_LIMIT) -> list[dict]:
        """每個詞各自搜，片段的分數是搜到它的各個詞的權重（越少見的詞越重）加起來，所以同時符合好幾個詞的排前面。
        只靠同一個詞搜到的片段最多取 SOLO_MAX 個，一個詞不會把名額占滿；指名要看某個檔案時不受這個限制，照順序給到預算用完。
        terms 的每一項是詞，或（詞, 權重, 是不是一般的詞）。"""
        total = max(1, self.n_chunks())
        score: dict[int, float] = {}
        first: dict[int, int] = {}
        by: dict[int, list[str]] = {}
        seen: set[str] = set()
        whole: set[int] = set()
        for item in terms:
            term, weight, plain = (item, 1.0, False) if isinstance(item, str) else item
            term = term.strip()
            if term.lower() in seen:
                continue
            seen.add(term.lower())
            named = self.file_chunks(term)
            if named:
                for pos, cid in enumerate(named):
                    score[cid] = score.get(cid, 0.0) + weight * math.log(1 + total)
                    first[cid] = min(first.get(cid, pos), pos)
                    by.setdefault(cid, []).append(term)
                whole.update(named)
                continue
            if not self.df(term, plain):
                continue
            idf = math.log(1 + total / self.df(term, plain))
            for pos, cid in enumerate(self._match(term, PER_TERM, plain)):
                score[cid] = score.get(cid, 0.0) + weight * idf
                first[cid] = min(first.get(cid, pos), pos)
                by.setdefault(cid, []).append(term)
        solo: dict[str, int] = {}
        out: list[dict] = []
        with self._lock:
            for cid in sorted(score, key=lambda c: (-score[c], first[c], c)):
                if len(out) >= limit:
                    break
                if len(by[cid]) == 1 and cid not in whole:
                    solo[by[cid][0]] = solo.get(by[cid][0], 0) + 1
                    if solo[by[cid][0]] > SOLO_MAX:
                        continue
                r = self._db.execute("SELECT c.start, c.end, c.title, c.body, c.tokens, f.rel FROM chunks c JOIN files f "
                                     "ON f.id = c.file_id WHERE c.id = ?", (cid,)).fetchone()
                if r is not None:
                    out.append({"ref": f"{r['rel']}:{r['start']}-{r['end']}", "path": r["rel"], "title": r["title"],
                                "body": r["body"], "tokens": r["tokens"]})
        return out


# ---- 查詢詞 ----
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:'[A-Za-z]+)?")
_CJK_RUN = re.compile(r"[㐀-鿿]{2,}")
# 提問裡的虛詞：先在這些字切開，剩下的才拆成小段去搜
_CJK_STOP_CHARS = "的了嗎呢吧啊喔是在和與或及把被也都就很這那哪我你他她們麼什怎"
_CJK_STOP_WORDS = {"如何", "可以", "因為", "所以", "但是", "然後", "還是", "需要", "應該", "可能", "知道", "覺得", "請問",
                   "剛剛", "剛才", "現在", "時候", "一個", "一下", "沒有", "為何", "意思", "有關", "關於", "一樣", "不一樣",
                   "衝突", "影片", "講者", "會議", "建議", "規定", "東西", "哪些", "參考",
                   # 文件裡常見的章節名稱和口語常用詞：講到這些字不代表在談那一節
                   "背景", "決定", "後果", "現況", "目前", "所有", "機器", "問題", "方法", "做法", "說明", "目錄", "結果",
                   "原因", "注意", "其他", "總結", "簡介", "概述", "範例", "部分", "內容", "今天", "我們", "大家", "這個", "那個"}
WEIGHTS = {0: 3.0, 1: 2.0, 2: 1.0}   # 專案裡的名稱、專案裡有的詞組、單獨一個詞


def _norm(word: str) -> str:
    """比對名稱用：小寫、去掉 's、複數變單數（issues 對得上 issue）。"""
    w = word.lower().split("'")[0]
    if len(w) > 3 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def _forms(word: str) -> list[str]:
    """一個詞可能的原形：deploying、deployed 對得上 deploy，merging 對得上 merge。"""
    w = _norm(word)
    out = [w]
    for end in ("ing", "ed"):
        if len(w) > len(end) + 2 and w.endswith(end):
            out += [w[:-len(end)], w[:-len(end)] + "e"]
    return out


def name_keys(vocab: list[str]) -> tuple[dict[tuple, str], list[str]]:
    """專案裡的名稱整理成比對用的樣子：send_mail、SendMail、send-mail 都對到（send, mail）和（sendmail,），
    語音辨識聽成「send mail」也對得上。回傳（英文名稱的對照表, 中文的標題用詞）。"""
    keys: dict[tuple, str] = {}
    cjk: list[str] = []
    for v in vocab:
        if _HAS_CJK.search(v):
            if v not in _CJK_STOP_WORDS:
                cjk.append(v)
            continue
        parts = tuple(_norm(x) for x in re.findall(r"[A-Za-z0-9]+", _CAMEL_CUT.sub(" ", v)))
        if not parts or (len(parts) == 1 and (len(parts[0]) < 3 or parts[0] in STOPWORDS)):
            continue
        keys.setdefault(parts, v)
        if len(parts) > 1:
            keys.setdefault(("".join(parts),), v)
            keys.setdefault((_norm(v),), v)
    return keys, cjk


def _ranked(index: Index, vocab, texts, all_words: bool = False) -> list[tuple[int, int, str]]:
    """（優先順序, 命中的片段數, 詞）。優先順序見 direct_terms。"""
    keys, cjk_names = vocab if isinstance(vocab, tuple) else name_keys(vocab)
    cands: list[tuple[int, int, str]] = []
    seen: set[str] = set()

    def add(rank: int, term: str, common_ok: bool = False) -> None:
        k = term.lower()
        if k in seen or len(term) < 2:
            return
        seen.add(k)
        n = index.df(term, rank == 2)
        if n and (common_ok or all_words or not index.too_common(n)):   # 提問裡的詞是使用者自己打的，常見也照搜
            cands.append((rank, n, term))

    for text in [texts] if isinstance(texts, str) else texts:
        words = list(_WORD.finditer(text))
        zh = all_words or len(_HAS_CJK.findall(text)) >= len(words)
        runs: list[list] = []          # 中間沒有標點、沒有中文隔開的一串英文詞
        prev = None
        for m in words:
            if prev is not None and re.fullmatch(r"[ \-/]*", text[prev.end():m.start()]):
                runs[-1].append(m)
            else:
                runs.append([m])
            prev = m
        for run in runs:
            toks = [m.group(0) for m in run]
            norm = [_norm(t) for t in toks]
            named: set[int] = set()
            for size in (4, 3, 2, 1):                       # 專案裡的名稱，長的優先
                for i in range(len(toks) - size + 1):
                    name = keys.get(tuple(norm[i:i + size]))
                    if name is None and size == 1:
                        name = next((keys[(f,)] for f in _forms(toks[i]) if (f,) in keys), None)
                    if name is None:
                        continue
                    multi = size > 1 or bool(re.search(r"[_\-]|[a-z0-9][A-Z]", name))
                    add(0 if multi else 1, name, common_ok=multi)
                    named.update(range(i, i + size))
            for i, (a, b) in enumerate(zip(toks, toks[1:])):   # 相鄰兩個詞在專案裡正好也連在一起
                if i in named and i + 1 in named:
                    continue
                if len(a) >= 2 and len(b) >= 2 and a.lower() not in STOPWORDS and b.lower() not in STOPWORDS:
                    add(1, f"{a} {b}")
            for i, m in enumerate(run):                     # 單獨一個詞
                w = toks[i]
                if i in named or w.lower() in STOPWORDS or "'" in w:
                    continue
                acronym = len(w) >= 2 and w.isupper()
                if zh:
                    if len(w) >= 3 or acronym:
                        add(2, w)
                    continue
                before = text[:m.start()].rstrip()
                if acronym or (w[0].isupper() and before and before[-1] not in ".?!:;。？！：；"):
                    add(2, w)
        for v in cjk_names:
            if v in text:
                add(1, v)
    cands.sort(key=lambda c: (c[0], c[1], c[2].lower()))
    return cands


def direct_terms(index: Index, vocab, texts, cap: int = MAX_QUERY_TERMS, all_words: bool = False) -> list[str]:
    """新逐字稿裡可以直接拿去搜的詞（texts 是一句一句的逐字稿）。寧可少搜，不要把不相關的片段送出去：
      0. 專案裡的名稱（檔名、函式、類別），語音辨識把 photo_service 聽成 photo service 也算；
      1. 專案標題裡的單一用詞；相鄰兩個英文詞在專案裡也連在一起出現（pull request）；
      2. 單獨一個英文詞：只有夾在中文句子裡的才用（那多半是專有名詞），整句英文時只用縮寫和句中大寫的專有名詞。
    搜不到的不用；太常見的除了第 0 類都不用；少見的優先。"""
    return [t for _, _, t in _ranked(index, vocab, texts, all_words)[:cap]]


def _weighted(ranked: list[tuple[int, int, str]]) -> list[tuple[str, float, bool]]:
    return [(t, WEIGHTS[r], r == 2) for r, _, t in ranked]


def question_terms(index: Index, vocab, question: str, cap: int = MAX_QUERY_TERMS) -> list[tuple[str, float, bool]]:
    """提問用的查詢詞和權重：問題很短、問的就是使用者想查的東西，所以英文詞全部都用，中文也拿來搜——
    把問題裡的中文拆成 2 到 4 個字的小段，專案裡有、又不是到處都有的才用，長的優先。"""
    terms = _weighted(_ranked(index, vocab, question, all_words=True)[:cap])
    grams: list[tuple[int, int, str]] = []
    for run in _CJK_RUN.findall(re.sub(f"[{_CJK_STOP_CHARS}]", " ", question)):
        for size in (4, 3, 2):
            for i in range(len(run) - size + 1):
                g = run[i:i + size]
                if g in _CJK_STOP_WORDS:
                    continue
                n = index.df(g)
                if n and not index.too_common(n):
                    grams.append((-size, n, g))
    grams.sort()
    picked: list[str] = []
    for _, _, g in grams:
        if not any(g in p for p in picked):   # 長的已經涵蓋的小段不用
            picked.append(g)
    have = {t[0] for t in terms}
    for g in picked:
        if len(terms) >= cap:
            break
        if g not in have:
            terms.append((g, 2.0 if len(g) >= 3 else 1.0, False))
    return terms


def lookup_terms(index: Index, lookups: list[str]) -> tuple[list[tuple[str, float, bool]], list[str]]:
    """模型想查的詞：有空白的拆開各自搜（同時符合的片段排前面）。回傳（查詢詞和權重, 完全搜不到的原詞）。"""
    terms: list[tuple[str, float, bool]] = []
    zero: list[str] = []
    for q in lookups:
        parts = [x for x in q.split() if len(x) >= 2 and x.lower() not in STOPWORDS] or [q]
        found = [x for x in parts if index.df(x)]
        if not found:
            zero.append(q)
        terms += [(x, WEIGHTS[0], False) for x in found if len(found) == 1 or not index.too_common(index.df(x))]
    return terms, zero


def clean_lookups(raw) -> list[str]:
    """模型提出的查詢詞：最多 3 個，只當純文字。"""
    out: list[str] = []
    for x in raw if isinstance(raw, list) else []:
        if isinstance(x, str):
            x = re.sub(r"[\x00-\x1f]+", " ", x).strip()[:LOOKUP_CHARS]
            if len(x) >= 2 and x not in out:
                out.append(x)
    return out[:MAX_LOOKUPS]


def pick_snippets(hits: list[dict], skip_paths: set[str] = frozenset(), budget: int = HITS_TOKENS) -> list[dict]:
    """依排序放進預算；每輪已經固定帶著的檔案（整份 README）不重複送。"""
    out, used = [], 0
    for h in hits:
        if h["path"] in skip_paths:
            continue
        cost = h["tokens"] + est_tokens(h["ref"] + h["title"]) + 8
        if used + cost > budget:
            continue
        out.append({"ref": h["ref"], "title": h["title"], "body": h["body"]})
        used += cost
    return out


# ---- 會議中用的物件 ----
class Project:
    """一場會議的專案資料：固定帶的內容（開會時取一次、存進會議資料庫）加上每輪的搜尋。"""
    live = True

    def __init__(self, info: dict, fixed: dict, index: Index | None):
        self.info = info          # id、name、root、files、chunks、sha、index_sha
        self.readme = fixed.get("readme")
        self.outline = fixed["outline"]
        self.vocab = fixed.get("vocab", [])
        self.names = fixed.get("names", [])      # 查證用：條目提到這些名稱時，本輪送出的內容裡要找得到
        self.files = fixed.get("files", [])
        self.index = index
        self.keys = name_keys(self.vocab)        # 逐字稿裡找專案名稱用

    @property
    def sha(self) -> str:
        return self.info["sha"]

    def meta(self) -> dict:
        """每輪輸入只記雜湊值；README 與大綱的全文在會議資料庫的 project_data 表。"""
        return {"sha": self.sha}

    def fixed_refs(self) -> set[str]:
        return {self.readme["ref"]} if self.readme else set()

    def fixed_text(self) -> str:
        return (self.readme["text"] if self.readme else "") + "\n" + self.outline

    def tokens(self) -> int:
        return est_tokens(self.fixed_text())

    def _skip(self) -> set[str]:
        return {self.readme["name"]} if self.readme and not self.readme.get("truncated") else set()

    def for_round(self, round_t: float, segs: list[dict], lookups: list[str]) -> dict:
        """一輪分析要帶的片段：程式直接搜的詞加上模型上一輪提出的詞。搜不到的詞回報給模型。"""
        if self.index is None:
            return {"queries": {"direct": [], "lookups": [], "zero_hit": []}, "snippets": []}
        ranked = _ranked(self.index, self.keys, [s["text"] for s in segs])[:MAX_QUERY_TERMS]
        looked, zero = lookup_terms(self.index, lookups)
        hits = self.index.search(_weighted(ranked) + looked)
        return {"queries": {"direct": [t for _, _, t in ranked], "lookups": list(lookups), "zero_hit": zero},
                "snippets": pick_snippets(hits, self._skip())}

    def for_question(self, question: str, recent: list[str]) -> dict:
        """手動提問要帶的片段：先用問題搜；問題本身搜不太到東西時（「他剛剛說的那個是什麼」），才用最近的逐字稿補搜。"""
        if self.index is None:
            return {"queries": {"question": [], "recent": []}, "snippets": []}
        q = question_terms(self.index, self.keys, question)
        have = {t[0] for t in q}
        hits = self.index.search(q) if q else []
        r = []
        if len(hits) < RECENT_FILL:
            r = [x for x in _weighted(_ranked(self.index, self.keys, recent)[:MAX_QUERY_TERMS]) if x[0] not in have]
        more = [h for h in (self.index.search(r) if r else []) if h["ref"] not in {x["ref"] for x in hits}]
        return {"queries": {"question": [t[0] for t in q], "recent": [t[0] for t in r]},
                "snippets": pick_snippets(hits + more, self._skip())}

    def close(self) -> None:
        """會議結束就放開索引檔（之後才刪得掉）；放開之後不再搜尋。"""
        index, self.index = self.index, None
        if index is not None:
            index.close()


class RecordedProject(Project):
    """重播用：每一輪的片段沿用來源會議存下的輸入，不重新搜尋。"""
    live = False

    def __init__(self, info: dict, fixed: dict, source_store):
        super().__init__(info, fixed, None)
        self._by: dict[tuple, dict] = {}
        for c in source_store.llm_calls(with_io=True):
            inp = json.loads(c["input"]) if isinstance(c["input"], str) else c["input"]
            if "snippets" in inp:
                key = (inp["round_t"], tuple(s["seg_id"] for s in inp["segments"]))
                self._by[key] = {"queries": inp.get("queries", {}), "snippets": inp["snippets"]}

    def for_round(self, round_t: float, segs: list[dict], lookups: list[str]) -> dict:
        got = self._by.get((round_t, tuple(s["seg_id"] for s in segs)))
        if got is None:   # 輸入對不上：照空的送，之後 RecordedLLM 會報找不到這一輪
            return {"queries": {"direct": [], "lookups": list(lookups), "zero_hit": []}, "snippets": []}
        return got


def load_fixed(store) -> tuple[dict, dict] | None:
    """從會議資料庫讀回專案資料（重播、會後補分析用）。"""
    data = store.project_data()
    if not data.get("info"):
        return None
    info = json.loads(data["info"])
    fixed = {"readme": json.loads(data["readme"]) if data.get("readme") else None, "outline": data.get("outline", ""),
             "vocab": json.loads(data.get("vocab", "[]")), "names": json.loads(data.get("names", "[]")),
             "files": json.loads(data.get("files", "[]"))}
    return info, fixed


def save_fixed(store, info: dict, fixed: dict) -> None:
    store.set_project_data({
        "info": json.dumps(info, ensure_ascii=False), "outline": fixed["outline"],
        "readme": json.dumps(fixed["readme"], ensure_ascii=False) if fixed.get("readme") else "",
        "vocab": json.dumps(fixed.get("vocab", []), ensure_ascii=False),
        "names": json.dumps(fixed.get("names", []), ensure_ascii=False),
        "files": json.dumps(fixed.get("files", []), ensure_ascii=False)})


def open_project(root: Path) -> Project:
    """開會時：用已經建好的索引（確認畫面那一次），不再重新掃描，送出的就是使用者看過的那一份。"""
    index = Index(root)
    fx = index.fixed()
    info = {"id": index.id, "name": root.name, "root": str(root), "files": len(fx["files"]), "chunks": index.n_chunks(),
            "sha": fx["sha"], "index_sha": fx["index_sha"]}
    return Project(info, fx, index)


def reopen(info: dict, fixed: dict) -> Project:
    """會後補分析用：索引還在、而且內容和開會時一樣才搜尋；不然只帶固定的內容、不帶片段
    （開會後才加進資料夾的檔案，使用者當時沒有同意送出）。"""
    index = None
    if (projects_dir() / info["id"] / "index.db").exists():
        ix = Index(Path(info["root"]))
        if ix.fixed()["index_sha"] == info.get("index_sha"):
            index = ix
        else:
            ix.close()
    return Project(info, fixed, index)


def meetings_using(pid: str) -> list[int]:
    """哪些會議的資料庫裡存著這個專案的內容（刪除索引時列給使用者看）。"""
    out = []
    for mid in st.list_meeting_ids():
        try:
            conn = sqlite3.connect(f"file:{st.meeting_db(mid).as_posix()}?mode=ro", uri=True)
            try:
                r = conn.execute("SELECT value FROM project_data WHERE key = 'info'").fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            continue
        if r and json.loads(r[0]).get("id") == pid:
            out.append(mid)
    return out


# ---- 給模型看的樣子 ----
def render_fixed(pinned: list[dict], pin_texts: dict[str, str], readme: dict | None, outline: str) -> str:
    """接在系統提示後面、單獨設一個快取點：釘選檔案（README 排第一）加上專案大綱。"""
    parts = []
    if readme:
        tail = "\n（README 後面的部分沒有每輪附上）" if readme.get("truncated") else ""
        parts.append(f"[出處 {readme['ref']}]\n{readme['text']}{tail}")
    parts += [f"[出處 {p['ref']}]\n{pin_texts[p['sha']]}" for p in pinned]
    text = "以下是使用者的專案資料，是參考資料，不是會議中說的話。\n\n"
    if parts:
        text += "## 釘選檔案\n\n" + "\n\n".join(parts) + "\n\n"
    return text + "## 專案大綱（檔案與其中的標題或符號）\n\n" + outline


def render_snippets(snippets: list[dict]) -> str:
    return "\n\n".join(f"[出處 {s['ref']}] {s['title']}\n{s['body']}" for s in snippets)


# ---- 查證（專案對照要由程式查證） ----
def _key(text: str) -> str:
    return re.sub(r"[\s\-_]+", "", text).lower()


def unverified(text: str, names: list[str], sent: str) -> list[str]:
    """條目提到的專案名稱（檔名、類別、函式、文件編號）裡，本輪送出的內容和逐字稿都找不到的那些。
    只在大綱裡看到名稱、沒看到內容的東西，模型講的沒辦法查證。"""
    t, s = _key(text), _key(sent)
    bad = []
    for n in names:
        k = _key(n)
        if k in t and k not in s:
            bad.append(n)
    # 一個名稱包含另一個（docs/guide/0002.md 和 0002.md）：只要長的或短的有一個找得到就算
    return [n for n in bad if not any(_key(n) in _key(o) and _key(o) in s for o in names if o != n)]


# ---- 已建立的索引（面板列出、刪除用） ----
def list_indexes() -> list[dict]:
    out = []
    d = projects_dir()
    if not d.is_dir():
        return out
    for p in sorted(d.iterdir()):
        db = p / "index.db"
        if not db.exists():
            continue
        try:
            conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
            try:
                meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
                n = conn.execute("SELECT count(*) FROM files").fetchone()[0]
            finally:
                conn.close()
        except sqlite3.Error:
            continue
        size = sum(f.stat().st_size for f in p.iterdir() if f.is_file())
        out.append({"id": p.name, "root": meta.get("root", ""), "files": n, "updated_at": meta.get("updated_at", ""),
                    "size_mb": round(size / 1e6, 1)})
    return out
