"""公司小程式版的設定檔 desk.json：位置、內容的檢查、讀和寫，以及「這台電腦是不是小程式版」的判斷。

只用標準函式庫（加上 shared.py 和 server_config.py，那兩個也只用標準函式庫）：家用版每次要連 Claude 之前
都會載入這個檔來問 forbid_claude()，所以這裡不能連帶載入連網、辨識、分析的程式。

位置：
- 設定檔：%LOCALAPPDATA%\\meeting_tool_desk\\desk.json；環境變數 MEETING_TOOL_DESK 有設就用它指的檔
  （指到不存在的檔是錯誤，不會改用預設位置）。
- 金鑰不在檔裡，存在 Windows 認證管理員（secret.py）。
- 會議資料：設定檔裡的 data_dir。不能在 OneDrive 裡，也不能是家用版放會議資料的那個資料夾（專案資料夾裡的 data）。

「這台電腦是小程式版」（present）：環境變數有設，或那個資料夾裡有任何名字像 desk*.json* 的檔
（desk.json.txt、desk (1).json、Desk.JSON 都算：檔名打錯不能讓公司的電腦被當成家裡的電腦）。
是的話，家用的啟動方式會拒絕啟動，任何要連 Claude 的程式也會在這裡被擋下（forbid_claude）。

設定有任何問題都丟 ConfigError：程式不啟動，也絕不改用別的設定。
"""
from __future__ import annotations

import fnmatch
import json
import math
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .. import server_config
from . import shared
from .shared import ChatConfig, SttConfig, activate, active, deactivate, looks_like_claude   # noqa: F401（再匯出一次）

ENV = "MEETING_TOOL_DESK"
FILE_NAME = "desk.json"
MARKER = "desk*.json*"            # 資料夾裡名字（轉小寫）像這樣的檔都算「這台是小程式版」
DEFAULT_PORT = 8780
MIN_CONTEXT = 24_000              # 分析用的模型一次至少要能讀這麼多 token，不然長一點的會議就放不下
MAX_CONTEXT = 2_000_000
CLAUDE_BLOCKED = "公司小程式版不會連到 Claude（Anthropic）"
# 規則寧可多擋（shared.looks_like_claude），所以句子說的是「名稱看起來是」：名稱剛好有這幾個字的別家模型也會被擋
CLAUDE_NAMES = ("名稱裡有 claude、anthropic，或單獨出現的 sonnet、opus、haiku 的模型這一版都不接受"
                "（真的不是 Claude 的話，請 IT 在模型服務上替它另外取一個名稱）")
NOTE = ("會議助手公司小程式版的設定。金鑰不在這個檔裡，存在 Windows 認證管理員。"
        "平常不用手改，重新設定一次就會重新產生：" + shared.SETUP_HOW)

TOP_KEYS = ("version", "gateway", "allow_http", "port", "data_dir", "stt", "chat")
STT_KEYS = ("model", "response_format", "mime", "send_language", "send_prompt", "timeout_sec")
CHAT_KEYS = ("model", "summary_model", "context_tokens", "json_mode", "thinking_off", "thinks", "timeout_sec")
STT_FORMATS = ("verbose_json", "json")
STT_MIMES = ("audio/wav", "application/octet-stream")
JSON_MODES = ("json_schema", "json_object", "none")
THINKING_OFF = ("chat_template_kwargs", "reasoning_effort", "none")
CLAUDE_HOSTS = ("anthropic.com", "claude.ai", "claude.com")
ONEDRIVE_ENVS = ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")
# 家用版預設放會議資料的資料夾（store.data_root() 沒有設環境變數時的位置：專案資料夾裡的 data）。
# 小程式版的會議不能放進去：家用的面板會把它們和自己的會議列在一起、接著編號。
HOME_DATA: Path = Path(__file__).resolve().parent.parent.parent / "data"


def _default_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        try:
            base = str(Path.home() / "AppData" / "Local")
        except (RuntimeError, KeyError):
            base = os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return Path(base) / "meeting_tool_desk"


# 模組屬性：測試會把它換到暫存資料夾。程式裡每次用到都重新讀這個名稱，不要另外存一份。
DEFAULT_DIR: Path = _default_dir()


class ConfigError(Exception):
    """小程式版的設定有問題：程式不啟動，也不會改用別的設定。

    str(e) 是給人看的一整句（含檔名）；reason 是短短的代號（測試和設定精靈用，例如 "http_not_allowed"）；
    detail 是不含檔名的那一段。"""

    def __init__(self, message: str, reason: str, detail: str | None = None):
        super().__init__(message)
        self.reason = reason
        self.detail = detail if detail is not None else message


class DeskBlocked(server_config.CompanyBlocked):
    """小程式版不做的事：連到 Claude。"""


def _bad(detail: str, reason: str) -> ConfigError:
    return ConfigError(detail, reason)


# ---- 網址 ----
_ENDPOINT = re.compile(r"/(audio/transcriptions|audio/translations|audio|chat/completions|completions|models)$",
                       re.IGNORECASE)
_HOST_OK = re.compile(r"[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?")     # 一般的主機名稱、IPv4（只收 ASCII）
_V6_OK = re.compile(r"[0-9a-f:.]+")
_PATH_OK = re.compile(r"(/[A-Za-z0-9._~%+@:-]+)*")
_BAD_URL = "gateway 要是 https:// 開頭的完整網址（例如 https://llm.example.internal/v1）"


def normalise_base(text: str) -> str:
    """把使用者給的網址整理成固定的寫法：scheme://host[:port]/path，結尾沒有斜線。

    - 前後的空白去掉；主機名稱轉小寫；連接埠是預設的（https 443、http 80）就不寫。
    - 結尾多貼的端點拿掉一段（/chat/completions、/audio/transcriptions、/models……）；路徑空了就用 /v1。
    - 不收：帳號密碼、? 查詢、# 片段、http 和 https 以外的開頭、空白或控制字元、不是 ASCII 的主機名稱
      （長得像英文的全形字或別國文字，連線時會被轉成另一台主機）。
    不對就丟 ConfigError（reason：bad_gateway、userinfo、query）。這裡不管 http 可不可以用，那是 parse 的事。"""
    if not isinstance(text, str):
        raise _bad(_BAD_URL, "bad_gateway")
    t = text.strip()
    if not t or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in t):
        raise _bad(_BAD_URL, "bad_gateway")
    try:
        u = urlsplit(t)
        port = u.port
    except ValueError:
        raise _bad(_BAD_URL, "bad_gateway") from None
    scheme = u.scheme.lower()
    if scheme not in ("http", "https"):
        raise _bad(_BAD_URL, "bad_gateway")
    if "@" in u.netloc:
        raise _bad("gateway 的網址裡不要放帳號密碼", "userinfo")
    if "?" in t or "#" in t:
        raise _bad("gateway 的網址不要帶 ? 或 # 後面的東西", "query")
    host = (u.hostname or "").rstrip(".")
    v6 = ":" in host
    if not host or not (_V6_OK if v6 else _HOST_OK).fullmatch(host):
        raise _bad(_BAD_URL, "bad_gateway")
    if port is not None and not 1 <= port <= 65535:
        raise _bad(_BAD_URL, "bad_gateway")
    path = _ENDPOINT.sub("", u.path.rstrip("/"), count=1).rstrip("/")
    if not _PATH_OK.fullmatch(path):
        raise _bad(_BAD_URL, "bad_gateway")
    netloc = f"[{host}]" if v6 else host
    if port is not None and port != (443 if scheme == "https" else 80):
        netloc += f":{port}"
    return f"{scheme}://{netloc}{path or '/v1'}"


def split_base(base_url: str) -> tuple[str, str]:
    """整理好的網址 →（origin, host）。origin 是 scheme://host[:port]；host 只有主機名稱。"""
    u = urlsplit(base_url)
    return f"{u.scheme}://{u.netloc}", u.hostname or ""


def claude_host(host: str) -> bool:
    """這個主機是不是 Anthropic（Claude）的。"""
    h = (host or "").lower().rstrip(".")
    return any(h.endswith(d) for d in CLAUDE_HOSTS)


# ---- 預算（估算一個中文字一個 token，對話模型實際怎麼算不知道，所以都除以 1.3）----
def _think(chat: ChatConfig | None) -> int:
    return shared.THINK_RESERVE if chat is not None and chat.thinks else 0


def summary_out_tokens(chat: ChatConfig | None) -> int:
    """會後摘要最多寫多少 token。"""
    return 0 if chat is None else min(8000, chat.context_tokens // 4)


def summary_input_limit(chat: ChatConfig | None) -> int:
    """會後摘要的輸入（估算的 token 數）最多多少。4500 = 系統提示和餘裕 3000 + 寫進提示裡的輸出格式 1500。"""
    if chat is None:
        return 0
    return int((chat.context_tokens - summary_out_tokens(chat) - _think(chat) - 4500) / 1.3)


def ask_fixed(chat: ChatConfig | None) -> int:
    """提問時留給逐字稿以外的東西（系統提示、面板條目、前五次問答、問題本身、格式說明）的 token。"""
    return 0 if chat is None else min(10_000, chat.context_tokens // 4)


def ask_chars(chat: ChatConfig | None) -> int:
    """提問時最多帶多少字的逐字稿。2000 是回答的上限；除以 1.25 是每一行前面的編號、時間、來源。"""
    if chat is None:
        return 0
    return min(50_000, max(2_000, int(((chat.context_tokens - 2_000 - _think(chat)) / 1.3 - ask_fixed(chat)) / 1.25)))


@dataclass(frozen=True)
class DeskConfig:
    path: Path                    # 設定檔本身
    base_url: str                 # 整理過的網址（normalise_base），三個端點都接在它後面
    origin: str                   # scheme://host[:port]：金鑰綁在這個上面，也是唯一會連的地方
    host: str                     # 只有主機名稱（顯示用）
    allow_http: bool
    port: int                     # 面板的連接埠
    data_dir: Path
    stt: SttConfig
    chat: ChatConfig | None       # None：只做逐字稿

    @property
    def plain_http(self) -> bool:
        """連線是不是沒有加密。"""
        return self.base_url.startswith("http://")

    @property
    def summary_model(self) -> str:
        return "" if self.chat is None else (self.chat.summary_model or self.chat.model)

    @property
    def summary_out_tokens(self) -> int:
        return summary_out_tokens(self.chat)

    @property
    def summary_input_limit(self) -> int:
        return summary_input_limit(self.chat)

    @property
    def ask_fixed(self) -> int:
        return ask_fixed(self.chat)

    @property
    def ask_chars(self) -> int:
        return ask_chars(self.chat)

    def public(self) -> dict:
        """可以給面板看的部分。只有這五項：沒有網址的路徑、沒有資料夾，更沒有金鑰。"""
        return {"host": self.host, "plain_http": self.plain_http, "stt_model": self.stt.model,
                "chat_model": self.chat.model if self.chat is not None else "", "summary_model": self.summary_model}


# ---- 設定檔在哪裡、這台電腦是不是小程式版 ----
def config_path() -> Path:
    """設定檔的位置：環境變數有設就是它，否則是預設資料夾裡的 desk.json。不管檔案在不在。"""
    env = os.environ.get(ENV)
    return Path(env) if env else Path(DEFAULT_DIR) / FILE_NAME


def marker() -> str:
    """這台電腦為什麼算小程式版："env"（環境變數有設）、"folder"（預設資料夾裡有設定檔，或那個資料夾讀不到）；
    不是小程式版是空字串。絕不丟例外，也絕不建立任何東西。"""
    try:
        if os.environ.get(ENV):
            return "env"
        for p in Path(DEFAULT_DIR).iterdir():
            if fnmatch.fnmatchcase(p.name.lower(), MARKER) and p.is_file():   # 只算檔案：data 這類子資料夾不算
                return "folder"
    except (FileNotFoundError, NotADirectoryError):
        return ""                 # 沒有那個資料夾：不是小程式版
    except Exception:             # 讀不到（例如沒有權限）：寧可當成是，也不能把公司的電腦當成家裡的
        return "folder"
    return ""


def present() -> bool:
    """這台電腦有沒有小程式版的設定（家用的啟動方式和 Claude 的那道門都問這個）。"""
    return bool(marker())


def forbid_claude() -> None:
    """小程式版不連到 Claude：server_config.forbid_claude() 第一件事就是呼叫這裡，
    而 claude.py 每個會連出去的入口第一行都呼叫 server_config.forbid_claude()。家用版什麼都不做。"""
    if shared.active() is not None:
        raise DeskBlocked(CLAUDE_BLOCKED)
    why = marker()
    if why == "env":
        raise DeskBlocked(f"{CLAUDE_BLOCKED}（這台電腦設定成公司小程式版：環境變數 {ENV}）")
    if why:
        raise DeskBlocked(f"{CLAUDE_BLOCKED}（這台電腦設定成公司小程式版：資料夾 {DEFAULT_DIR}）")


# ---- 檢查內容（不碰檔案系統）----
def _keys(d: dict, allowed: tuple[str, ...], prefix: str = "") -> dict:
    """拿掉 _ 開頭的備註；不認得的名稱就不啟動。"""
    out = {}
    for k, v in d.items():
        if k.startswith("_"):
            continue
        if k not in allowed:
            raise _bad(f"不認得的設定「{prefix}{k}」。可以用的：{'、'.join(allowed)}（備註請用 _ 開頭的名稱）", "unknown_key")
        out[k] = v
    return out


def _need(d: dict, key: str, prefix: str = "") -> None:
    if key not in d:
        raise _bad(f"缺少必填的「{prefix}{key}」", "missing_key")


def _flag(d: dict, key: str, default: bool, prefix: str = "") -> bool:
    v = d.get(key, default)
    if type(v) is not bool:      # "false" 這種字串會被當成真：只收 true／false
        raise _bad(f"{prefix}{key} 要是 true 或 false，現在是 {v!r}", "bad_flag")
    return v


def _choice(d: dict, key: str, allowed: tuple[str, ...], prefix: str) -> str:
    v = d.get(key, allowed[0])
    if not isinstance(v, str) or v not in allowed:
        raise _bad(f"{prefix}{key} 只能是 {'、'.join(allowed)}，現在是 {v!r}", "bad_enum")
    return v


def _seconds(d: dict, key: str, default: float, lo: float, hi: float, prefix: str) -> float:
    v = d.get(key, default)
    if type(v) not in (int, float) or not math.isfinite(v) or not lo <= v <= hi:   # 排除 bool、NaN
        raise _bad(f"{prefix}{key} 要是 {lo:g} 到 {hi:g} 的數字（秒），現在是 {v!r}", "bad_timeout")
    return float(v)


def check_model(v, name: str, *, empty_ok: bool = False) -> str:
    """模型名稱：1 到 200 個字、前後沒有空白、沒有控制字元、名稱不能看起來是 Claude。不對就丟 ConfigError。"""
    if isinstance(v, str) and v == "" and empty_ok:
        return ""
    if (not isinstance(v, str) or not 1 <= len(v) <= 200 or v != v.strip()
            or any(ord(ch) < 0x20 or 0x7F <= ord(ch) < 0xA0 for ch in v)):
        raise _bad(f"{name} 要是模型的名稱（1 到 200 個字，不含換行這類看不到的字元）", "bad_model")
    if looks_like_claude(v):
        raise _bad(f"{name} 的名稱看起來是 Claude 的模型（{v}）。{CLAUDE_BLOCKED}；{CLAUDE_NAMES}", "claude_model")
    return v


def inside(child: str, parent: str) -> bool:
    """只比寫法（大小寫、斜線、. 和 .. 整理過）。同一個資料夾的別種寫法（短檔名、連結）要用 within()。"""
    c = os.path.normcase(os.path.normpath(child))
    p = os.path.normcase(os.path.normpath(parent))
    return c == p or c.startswith(p.rstrip("\\/") + os.sep)


def _real(path: str) -> str:
    """實際指到的位置：短檔名（PROGRA~1）、連結（junction、symlink）都換成真正的路徑。不存在的那一段照原樣。"""
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return os.path.abspath(path)


def within(child: Path | str, parent: Path | str) -> bool:
    """child 是不是 parent 本身或在它裡面，照實際的位置比（不是只比寫法）。
    另外沿著 child 往上，每一層存在的資料夾都問系統「是不是和 parent 同一個」：換了寫法系統還是認得出來。
    只讀資料夾本身的資訊，不列出、不打開裡面的任何東西，也不建立任何東西。"""
    child, parent = str(child), str(parent)
    if inside(child, parent) or inside(_real(child), _real(parent)):
        return True
    try:
        if not os.path.isdir(parent):
            return False
        at = os.path.abspath(child)
        while True:
            if os.path.isdir(at) and os.path.samefile(at, parent):
                return True
            up = os.path.dirname(at)
            if up == at:
                return False
            at = up
    except (OSError, ValueError):
        return False


def odd_spelling(v: str) -> str:
    r"""Windows 會把好幾種寫法當成同一個資料夾，光比文字比不出來；這幾種直接不收（回傳原因，沒問題是空字串）：
    - \\ 開頭的（網路上的資料夾 \\主機\共用、\\?\、\\.\）：會議資料只放在這台電腦的磁碟上，
      而且 \\localhost\D$\… 這種寫法其實就是本機的資料夾；
    - 資料夾名稱的結尾是句點或空白（Windows 會自己拿掉：data. 和 data 是同一個）；
    - 磁碟代號以外的冒號（data::$INDEX_ALLOCATION 這類寫法指的還是 data）。"""
    if v.lstrip()[:2] in ("\\\\", "//", "\\/", "/\\"):
        return "不能是 \\\\ 開頭的網路或裝置路徑（會議資料只放在這台電腦的磁碟上）"
    drive, rest = os.path.splitdrive(os.path.normpath(v))
    if ":" in rest:
        return "磁碟代號後面不能再有冒號"
    if any(part != part.rstrip(". ") for part in rest.replace("/", "\\").split("\\") if part not in (".", "..")):
        return "資料夾名稱的結尾不能是句點或空白"
    return ""


def in_onedrive(folder: Path | str) -> bool:
    """這個資料夾是不是在 OneDrive 裡（會被同步到雲端）。照實際的位置比（within）。"""
    for name in ONEDRIVE_ENVS:
        root = os.environ.get(name)
        if root and os.path.isabs(root) and within(folder, root):
            return True
    return False


def _data_dir(v) -> Path:
    if not isinstance(v, str) or not v.strip() or not Path(v).is_absolute():
        raise _bad(f"data_dir 要是完整路徑（例如 D:/meeting_data），現在是 {v!r}", "bad_data_dir")
    odd = odd_spelling(v)
    if odd:
        raise _bad(f"data_dir {odd}，現在是 {v!r}。請寫成一般的完整路徑（例如 D:/meeting_data）", "bad_data_dir")
    if in_onedrive(v):
        raise _bad(f"data_dir 在 OneDrive 的資料夾裡（{v}），會議資料會被同步到雲端。請換到別的位置", "onedrive")
    if within(v, HOME_DATA):      # 照實際的位置比：短檔名、連結、大小寫換一種寫法都還是同一個資料夾
        raise _bad(f"data_dir 是家用版放會議資料的資料夾（{v}）。小程式版的會議要另外放，請換到別的位置", "home_data")
    return Path(v)


def _parse(d, path: Path) -> DeskConfig:
    if not isinstance(d, dict):
        raise _bad("最外層要是 { } 包起來的設定", "not_object")
    d = _keys(d, TOP_KEYS)
    for k in ("version", "gateway", "data_dir", "stt"):
        _need(d, k)
    if type(d["version"]) is not int or d["version"] != 1:
        raise _bad(f"version 要是 1，現在是 {d['version']!r}", "bad_version")

    allow_http = _flag(d, "allow_http", False)
    base_url = normalise_base(d["gateway"])
    origin, host = split_base(base_url)
    if claude_host(host):
        raise _bad(f"gateway 是 Anthropic（Claude）的網址。{CLAUDE_BLOCKED}", "claude_host")
    if base_url.startswith("http://") and not allow_http:
        raise _bad("gateway 是 http 開頭（沒有加密）。要用的話得另外寫 \"allow_http\": true，"
                   "金鑰和會議內容會用明碼經過公司網路", "http_not_allowed")

    port = d.get("port", DEFAULT_PORT)
    if type(port) is not int or not 1024 <= port <= 65535:      # bool 也是 int，要排除
        raise _bad(f"port 要是 1024 到 65535 的整數，現在是 {port!r}", "bad_port")
    data_dir = _data_dir(d["data_dir"])

    if not isinstance(d["stt"], dict):
        raise _bad("stt 要是 { } 包起來的設定", "not_object")
    s = _keys(d["stt"], STT_KEYS, "stt.")
    _need(s, "model", "stt.")
    stt = SttConfig(model=check_model(s["model"], "stt.model"),
                    response_format=_choice(s, "response_format", STT_FORMATS, "stt."),
                    mime=_choice(s, "mime", STT_MIMES, "stt."),
                    send_language=_flag(s, "send_language", True, "stt."),
                    send_prompt=_flag(s, "send_prompt", True, "stt."),
                    timeout_sec=_seconds(s, "timeout_sec", 20, 5, 120, "stt."))

    chat = None
    if "chat" in d:
        if not isinstance(d["chat"], dict):
            raise _bad("chat 要是 { } 包起來的設定（不要分析就整段拿掉）", "not_object")
        c = _keys(d["chat"], CHAT_KEYS, "chat.")
        _need(c, "model", "chat.")
        _need(c, "context_tokens", "chat.")
        ctx = c["context_tokens"]
        if type(ctx) is not int or not MIN_CONTEXT <= ctx <= MAX_CONTEXT:
            raise _bad(f"chat.context_tokens 要是 {MIN_CONTEXT} 到 {MAX_CONTEXT} 的整數（模型一次能讀多少 token），"
                       f"現在是 {ctx!r}", "bad_context")
        chat = ChatConfig(model=check_model(c["model"], "chat.model"), context_tokens=ctx,
                          summary_model=check_model(c.get("summary_model", ""), "chat.summary_model", empty_ok=True),
                          json_mode=_choice(c, "json_mode", JSON_MODES, "chat."),
                          thinking_off=_choice(c, "thinking_off", THINKING_OFF, "chat."),
                          thinks=_flag(c, "thinks", False, "chat."),
                          timeout_sec=_seconds(c, "timeout_sec", 60, 10, 300, "chat."))
    return DeskConfig(path=path, base_url=base_url, origin=origin, host=host, allow_http=allow_http, port=port,
                      data_dir=data_dir, stt=stt, chat=chat)


def _wrap(path: Path, e: ConfigError) -> ConfigError:
    return ConfigError(f"公司小程式版的設定檔 {path} 有問題：{e.detail}", e.reason, e.detail)


def parse(d: dict, path: Path) -> DeskConfig:
    """檢查設定的內容（型別、範圍、名稱、Claude 的規則），不讀寫任何檔案。path 是設定檔的路徑（記在結果裡、寫進錯誤訊息）。
    不對就丟 ConfigError。"""
    path = Path(path)
    try:
        return _parse(d, path)
    except ConfigError as e:
        raise _wrap(path, e) from None


# ---- 讀、寫 ----
def _no_repeat(pairs: list[tuple[str, object]]) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise _bad(f"「{k}」寫了兩次", "duplicate_key")
        out[k] = v
    return out


def load(path: Path | str | None = None) -> DeskConfig:
    """讀設定檔並檢查。path 不給就是 config_path()。不對就丟 ConfigError（絕不改讀別的檔）。"""
    path = config_path() if path is None else Path(path)
    try:
        try:
            text = path.read_text(encoding="utf-8-sig")   # 記事本存的檔開頭可能有 BOM
        except FileNotFoundError:
            env = os.environ.get(ENV)
            if env and Path(env) == path:
                raise _bad(f"找不到這個檔（環境變數 {ENV} 指到它）", "missing") from None
            raise _bad("找不到這個檔", "missing") from None
        except (OSError, UnicodeDecodeError) as e:
            raise _bad(f"讀不到（{type(e).__name__}）", "unreadable") from None
        try:
            d = json.loads(text, object_pairs_hook=_no_repeat)
        except json.JSONDecodeError as e:
            raise _bad(f"不是正確的 JSON（第 {e.lineno} 行第 {e.colno} 欄）。路徑請用 / 不要用 \\，文字要用雙引號",
                       "bad_json") from None
        except RecursionError:
            raise _bad("不是正確的 JSON（包了太多層）", "bad_json") from None
        return _parse(d, path)
    except ConfigError as e:
        raise _wrap(path, e) from None


def to_dict(cfg_like: dict) -> dict:
    """要存進 desk.json 的內容：固定的順序、最前面加一行說明、沒寫的項目補上預設值。不檢查內容（save 會檢查）。"""
    src = {k: v for k, v in cfg_like.items() if not k.startswith("_")}
    out: dict = {"_說明": NOTE, "version": src.get("version", 1)}
    if "gateway" in src:
        try:
            out["gateway"] = normalise_base(src["gateway"])
        except ConfigError:
            out["gateway"] = src["gateway"]
    out["allow_http"] = src.get("allow_http", False)
    out["port"] = src.get("port", DEFAULT_PORT)
    if "data_dir" in src:
        v = src["data_dir"]
        out["data_dir"] = Path(v).as_posix() if isinstance(v, (str, Path)) else v
    stt = src.get("stt")
    if isinstance(stt, dict):
        s = {k: v for k, v in stt.items() if not k.startswith("_")}
        out["stt"] = {**{"model": None, "response_format": STT_FORMATS[0], "mime": STT_MIMES[0], "send_language": True,
                         "send_prompt": True, "timeout_sec": 20}, **s}
        if out["stt"]["model"] is None:
            del out["stt"]["model"]
    elif "stt" in src:
        out["stt"] = stt
    chat = src.get("chat")
    if isinstance(chat, dict):
        c = {k: v for k, v in chat.items() if not k.startswith("_")}
        out["chat"] = {**{"model": None, "summary_model": "", "context_tokens": None, "json_mode": JSON_MODES[0],
                          "thinking_off": THINKING_OFF[0], "thinks": False, "timeout_sec": 60}, **c}
        for k in ("model", "context_tokens"):
            if out["chat"][k] is None:
                del out["chat"][k]
    elif chat is not None:
        out["chat"] = chat
    for k, v in src.items():      # 不認得的名稱照樣帶著：讓 parse 看得到、拒絕它，不要悄悄丟掉
        out.setdefault(k, v)
    return out


def save(d: dict, path: Path | str) -> None:
    """把設定存成檔案。先用 parse() 檢查（不對就丟 ConfigError，什麼都不寫），再寫到同一個資料夾的暫存檔、換上去。
    暫存檔的名字不像設定檔：寫到一半失敗不會讓這台電腦變成「小程式版」。只有設定精靈會呼叫。"""
    path = Path(path)
    if fnmatch.fnmatchcase(path.name.lower(), "server*.json*"):   # 那是公司網頁版的設定檔名，絕不寫
        raise _wrap(path, _bad("檔名不能是 server 開頭的 .json（那是公司網頁版的設定）", "bad_path"))
    out = to_dict(d)
    parse(out, path)
    text = json.dumps(out, ensure_ascii=False, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".tmp-{secrets.token_hex(6)}"
    try:
        with open(tmp, "x", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
