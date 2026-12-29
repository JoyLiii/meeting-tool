"""釘選檔案：開會前選幾份檔案，每一輪分析和每次提問都整份帶著。

- 只收文字：純文字、Markdown、程式碼等 UTF-8 檔案，加上 Word（.docx 只取文字）。PDF 還不支援（要另外裝套件）。
- 總量上限 4 萬 token（粗估），超過時不自動截斷，由使用者在面板取消勾選。
- 疑似金鑰、密碼、連線字串的那一行換成說明文字再送出，行號不變，出處照樣對得上；面板列出換掉了哪幾行。
- 會議中不能更換：轉出的文字和雜湊值存進會議資料庫的 attachments 表，每輪輸入只記檔名、雜湊值和出處。
- 模型引用檔案時，project_ref 要和輸入給的出處（「檔名:1-行數」）完全一樣，對不上的條目整則丟掉。
"""
from __future__ import annotations

import hashlib
import io
import re
import zipfile
from xml.etree import ElementTree

MAX_TOKENS = 40_000          # 釘選檔案合計的上限（估計的 token 數）
MAX_FILE_BYTES = 5_000_000
MAX_FILES = 20
REDACTED = "（這一行疑似含金鑰或密碼，沒有送出）"


class Unsupported(Exception):
    """這個檔案不能釘選（格式、編碼、大小）。訊息直接顯示給使用者。"""


def est_tokens(text: str) -> int:
    """粗估 token 數，只用來控制上限。實際用量以 API 回報為準。"""
    cjk = sum(1 for c in text if "㐀" <= c <= "鿿")
    return int(cjk * 1.0 + (len(text) - cjk) / 3.5)


# ---- 轉成文字 ----
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_text(data: bytes) -> str:
    """Word：只取段落文字（表格的每一格是一段），圖表、註解、頁首頁尾都不取。"""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            root = ElementTree.fromstring(z.read("word/document.xml"))
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError) as e:
        raise Unsupported(f"讀不出 Word 檔的內容（{type(e).__name__}）")
    paras = []
    for p in root.iter(_W + "p"):
        out = []
        for node in p.iter():
            if node.tag == _W + "t" and node.text:
                out.append(node.text)
            elif node.tag == _W + "tab":
                out.append("\t")
            elif node.tag in (_W + "br", _W + "cr"):
                out.append("\n")
        paras.append("".join(out))
    return "\n".join(paras)


def to_text(name: str, data: bytes) -> str:
    lower = name.lower()
    if len(data) > MAX_FILE_BYTES:
        raise Unsupported(f"檔案太大（{len(data) / 1e6:.1f} MB，上限 {MAX_FILE_BYTES / 1e6:.0f} MB）")
    if lower.endswith(".pdf"):
        raise Unsupported("PDF 還不支援（需要另外安裝讀 PDF 的套件）")
    if lower.endswith(".docx"):
        text = _docx_text(data)
    elif lower.endswith((".doc", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".exe", ".dll")):
        raise Unsupported("只支援文字檔和 Word（.docx）")
    else:
        if b"\x00" in data[:8192]:
            raise Unsupported("看起來不是文字檔（UTF-16 編碼也還不支援）")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise Unsupported("不是 UTF-8 編碼（Big5 等編碼還不支援，可以先另存成 UTF-8）")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        raise Unsupported("沒有文字內容")
    return text


# ---- 疑似金鑰的行換掉 ----
REDACT_VERSION = "2"   # 樣式改了就加一：專案資料夾的索引會重建，舊的換法不會留著
# 開頭用「前面不是英數字」而不是 \b：中文字在 Python 裡也算 \w，「金鑰是sk-ant-…」的 \b 不成立
_NB = r"(?<![A-Za-z0-9_])"
# 中日韓文字和全形標點：值裡出現這些就不是金鑰（「token: 每次呼叫都要帶上」是說明，不是值）
_CJK = "\u2e80-\u2fff\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\ufe30-\ufe4f\uff00-\uffef"
_KW = r"(?:password|passwd|pwd|secret|api[_\-]?key|access[_\-]?key|auth[_\-]?token|token|client[_\-]?secret|private[_\-]?key)"
_TOKEN_PATTERNS = [
    re.compile(p) for p in (
        r"AKIA[0-9A-Z]{16}",                                   # AWS access key
        _NB + r"sk-[A-Za-z0-9_\-]{20,}",                        # OpenAI、Anthropic 等
        _NB + r"gh[pousr]_[A-Za-z0-9]{30,}", r"github_pat_[A-Za-z0-9_]{30,}",
        _NB + r"xox[abprs]-[A-Za-z0-9\-]{10,}",                 # Slack
        r"AIza[0-9A-Za-z_\-]{35}",                             # Google API key
        _NB + r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.",  # JWT
        r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s/:@'\"]+:[^\s@'\"/]+@",  # 連線字串裡的帳號密碼
        r"(?i)(?:AccountKey|SharedAccessKey|Password)=[^;\s" + _CJK + r"]{8,}",  # Azure、SQL Server 連線字串
    )
]
# 檔案的一行：關鍵字本身（password: …）後面接著 8 個字以上的值就算，和以前一樣寬
_FILE_KV = re.compile(r"(?i)" + _NB + _KW + r"\s*[\"']?\s*[:=]\s*[\"']?([^\s\"',;" + _CJK + r"]{8,})")
_CJK_CHAR = re.compile("[" + _CJK + "]")
# 名稱裡含關鍵字（DB_PASSWORD、SECRET_KEY、aws_secret_access_key）：值要像金鑰才算，
# password_hash = hashlib.sha256(…)、token_count = len(…) 這種程式不算
_IDENT_KV = re.compile(r"(?i)(?<![A-Za-z0-9])[A-Za-z0-9_]*" + _KW + r"[A-Za-z0-9_]*[\"']?\s*[:=]\s*"
                       r"(?:([\"'])([^\"'\s]{8,})\1|([^\s\"',;()\[\]" + _CJK + r"]{8,})(?=[\s,;\"'#]|$))")
# 模型寫的中文句子：英文關鍵字（可以有空白：API Key、Secret access key）或中文關鍵字，
# 接冒號（全形也算）、等號、「是」「為」，後面的值要像金鑰
_PROSE_KW = (r"(?:password|passwd|pwd|secret(?:\s*access)?(?:\s*key)?|api[\s_\-]?key|access[\s_\-]?key|auth[\s_\-]?token"
             r"|token|client[\s_\-]?secret|private[\s_\-]?key|密碼|金鑰|密鑰|權杖|通行碼|憑證)")
_PROSE_KV = re.compile(r"(?i)(?<![A-Za-z0-9])[A-Za-z0-9_]*(" + _PROSE_KW + r")[A-Za-z0-9_]*\s*[\"'「『]?\s*"
                       r"([:=：]|是|為)\s*[\"'「『]?\s*([^\s\"',;" + _CJK + r"]{8,})")
_PASSWORD_KW = re.compile(r"(?i)^(?:password|passwd|pwd|密碼|通行碼)$")
_STRONG = set("!@#$%^&*+=|?\\")
_ALGO = re.compile(r"[A-Z0-9]+(?:-[A-Z0-9]+)+")   # PBKDF2-SHA256、AES-256-GCM 這種名稱


def _credential(v: str) -> bool:
    """值像不像金鑰或密碼：有字母又有特殊符號、12 個字以上有字母也有數字，或 16 個字以上有數字或大小寫混合。
    網址、${…}、{{…}}、%(…)s 這種代換用的寫法不算。"""
    v = v.strip("\"'`")
    if len(v) < 8 or "://" in v or v[0] in "$%{<":
        return False
    alpha, digit = any(c.isalpha() for c in v), any(c.isdigit() for c in v)
    if alpha and any(c in _STRONG for c in v):
        return True
    if alpha and digit and len(v) >= 12:
        return True
    mixed = any(c.isupper() for c in v) and any(c.islower() for c in v)
    return len(v) >= 16 and (digit or mixed)


def _file_kv(line: str) -> bool:
    """關鍵字緊接在中文後面（「API的token: …」）多半是說明文件的句子：值要像金鑰才算。"""
    for m in _FILE_KV.finditer(line):
        if m.start() == 0 or not _CJK_CHAR.match(line[m.start() - 1]) or _credential(m.group(1)):
            return True
    return False


def _ident_secret(line: str) -> bool:
    return any(_credential(m.group(2) or m.group(3)) for m in _IDENT_KV.finditer(line))


def prose_secret(text: str) -> bool:
    """一段給人看的文字（條目、名詞小卡）是不是疑似含金鑰。和 redact 一樣認常見的金鑰格式；
    「關鍵字：值」只在值像金鑰時才算（密碼類的關鍵字接冒號、等號時，8 個字以上就算），中文句子不會被誤判。"""
    if _KEY_BEGIN.search(text) or any(p.search(text) for p in _TOKEN_PATTERNS):
        return True
    for m in _PROSE_KV.finditer(text):
        kw, sep, v = m.group(1), m.group(2), m.group(3)
        if _credential(v):
            return True
        if _PASSWORD_KW.match(kw) and sep in ":=：" and not _ALGO.fullmatch(v):
            return True
    return False


_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")


def redact(text: str) -> tuple[str, list[int]]:
    """疑似含金鑰、密碼、連線字串的行換成說明文字（行號不變）。回傳（處理後的文字, 換掉的行號）。
    樣式擋得住常見的金鑰格式，擋不住客戶個資：要送出的檔案還是要自己看過。"""
    lines = text.split("\n")
    hit: list[int] = []
    in_key = False
    for i, line in enumerate(lines):
        if in_key or _KEY_BEGIN.search(line):
            in_key = not _KEY_END.search(line)
            hit.append(i + 1)
        elif any(p.search(line) for p in _TOKEN_PATTERNS) or _file_kv(line) or _ident_secret(line):
            hit.append(i + 1)
    for n in hit:
        lines[n - 1] = REDACTED
    return "\n".join(lines), hit


def prepare(name: str, data: bytes) -> dict:
    """面板選的一個檔案 → 要送出的內容。不能用時丟 Unsupported。"""
    name = re.sub(r"[\x00-\x1f]", "", name).strip()[:200] or "未命名"
    text, hit = redact(to_text(name, data))
    lines = len(text.splitlines()) or 1   # 結尾的換行不算一行
    return {"name": name, "text": text, "sha": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "lines": lines, "tokens": est_tokens(text), "redacted": hit}


def unique_names(pins: list[dict]) -> list[dict]:
    """不同資料夾的同名檔案：瀏覽器只給檔名，第二個以後加上（2）（3）。出處要能分辨。"""
    seen: dict[str, int] = {}
    out = []
    for p in pins:
        n = seen.get(p["name"], 0) + 1
        seen[p["name"]] = n
        out.append(p if n == 1 else {**p, "name": f"{p['name']}（{n}）"})
    return out


def check_total(pins: list[dict]) -> None:
    if len(pins) > MAX_FILES:
        raise Unsupported(f"最多釘選 {MAX_FILES} 份檔案")
    total = sum(p["tokens"] for p in pins)
    if total > MAX_TOKENS:
        raise Unsupported(f"釘選檔案共約 {total:,} tokens，超過上限 {MAX_TOKENS:,}；請取消勾選一些")


# ---- 給模型看的樣子 ----
def ref(pin: dict) -> str:
    """出處的寫法：檔名:1-行數（整份檔案）。"""
    return f"{pin['name']}:1-{pin['lines']}"


def meta(pins: list[dict]) -> list[dict]:
    """每輪輸入只記檔名、雜湊值、出處（全文在 attachments 表）；雜湊值讓輸入的雜湊涵蓋檔案內容。
    token 數給提問用來決定逐字稿帶多少，不放進輸入。"""
    return [{"name": p["name"], "sha": p["sha"], "ref": ref(p), "tokens": p["tokens"]} for p in pins]


def render(pinned: list[dict], texts: dict[str, str]) -> str:
    """接在系統提示後面、單獨設一個快取點。這裡沒有專案大綱（有專案資料夾時才有，見 project.py）。"""
    parts = [f"[出處 {p['ref']}]\n{texts[p['sha']]}" for p in pinned]
    return "以下是使用者的專案資料，是參考資料，不是會議中說的話。\n\n## 釘選檔案\n\n" + "\n\n".join(parts)
