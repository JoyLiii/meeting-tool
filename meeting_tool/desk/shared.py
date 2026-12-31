"""公司小程式版每個模組都會用到的東西（只用標準函式庫，不匯入專案裡的任何模組）。

放在這裡而不是各自的模組，是為了讓連線（gateway.py）、語音辨識（stt.py）、分析（chat.py）可以分開寫、分開測，
誰都不必等誰：
- GatewayError、Reply、KINDS、TRANSIENT、MESSAGES、HINTS：模型服務的回覆與錯誤（gateway.py 會再匯出一次）。
- SttConfig、ChatConfig：設定檔裡語音辨識和分析那兩段（config.py 會再匯出一次）。
- looks_like_claude、CLAUDE_REPLY、CLAUDE_STOPPED、ClaudeLatch：公司的模型服務可能把某個模型名稱轉給 Claude，
  回覆一說是 Claude 就全部停用。
- SETUP_CMD、SETUP_HOW：叫使用者重新設定時寫的指令（每一句都用同一個寫法）。
- DeskRefused：小程式版拒絕做某件事（訊息本身就是給人看的完整句子）。
- activate／active／deactivate：這個程式是不是小程式版（只有 python -m meeting_tool.desk 會設）。
- TEST_GUARD：只給測試用，平常是 None。
"""
from __future__ import annotations

import logging
import math
import re
import threading
import unicodedata
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger("meeting_tool.desk")

THINK_RESERVE = 4000   # 模型關不掉「先想一段」（chat.thinks）時，每次呼叫多留這麼多輸出 token 給它想


# ---- 設定檔裡的兩段 ----
@dataclass(frozen=True)
class SttConfig:
    """語音辨識的設定。後面幾項只是起點：模型服務不收的參數，執行中會自動少送（stt.Dialect）。"""
    model: str
    response_format: str = "verbose_json"
    mime: str = "audio/wav"
    send_language: bool = True
    send_prompt: bool = True
    timeout_sec: float = 20.0


@dataclass(frozen=True)
class ChatConfig:
    """分析用的模型的設定。json_mode、thinking_off 只是起點，執行中會自動往「少要求一點」改（chat.Dialect）。"""
    model: str
    context_tokens: int
    summary_model: str = ""
    json_mode: str = "json_schema"
    thinking_off: str = "chat_template_kwargs"
    thinks: bool = False
    timeout_sec: float = 60.0


# ---- 模型服務的回覆與錯誤 ----
KINDS = ("timeout", "network", "cert", "redirect", "auth", "not_found", "too_large",
         "rate_limit", "bad_request", "server", "html", "bad_json", "blocked")
TRANSIENT = frozenset({"timeout", "network", "rate_limit", "server"})   # 等一下再試可能就好了的
MESSAGES: dict[str, str] = {
    "timeout": "公司的模型服務太久沒有回應",
    "network": "連不上公司的模型服務（請確認這台電腦連著公司網路）",
    "cert": "公司模型服務的安全憑證這台電腦不認得（請找 IT）",
    "redirect": "公司的模型服務要把連線轉到別的網址，為了安全沒有跟過去（請確認網址）",
    "auth": "公司的模型服務不接受這把金鑰（可能打錯、過期或沒有權限）",
    "not_found": "公司的模型服務找不到這個功能或模型（請確認網址和模型名稱）",
    "too_large": "這段內容太大，公司的模型服務不收",
    "rate_limit": "公司的模型服務說用得太頻繁，請稍後再試",
    "bad_request": "公司的模型服務不接受這個請求的格式",
    "server": "公司的模型服務自己出錯了",
    "html": "回來的是網頁，不是模型服務的回覆（網址可能不對，或要先登入公司網路）",
    "bad_json": "模型服務回覆的格式看不懂",
    "blocked": "這個請求不是送往設定的模型服務，已擋下",
}
# 錯誤回覆裡唯一會取出來的東西：一個固定的詞（照這個順序找，context 最優先）。回覆的其他內容一律不留、不顯示。
HINTS = ("context", "response_format", "json_schema", "prompt", "language", "temperature", "chat_template_kwargs",
         "enable_thinking", "reasoning_effort", "max_completion_tokens", "max_tokens", "content-type")
RETRY_AFTER_MAX = 60.0   # 模型服務說「幾秒後再試」最多採信這麼久


def _retry_after(value) -> float | None:
    """秒數，最多 60；沒有、讀不懂、不是正常的數字都是 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        sec = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(sec):
        return None
    return max(0.0, min(RETRY_AFTER_MAX, sec))


class GatewayError(Exception):
    """連到公司的模型服務失敗。str(e) 是一句給使用者看的固定句子（MESSAGES），絕不含回覆的內容，也絕不含金鑰。

    kind：KINDS 其中之一（不是的話是程式寫錯，丟 ValueError）。
    status：HTTP 狀態碼，沒有就是 None。
    retry_after：模型服務說幾秒後再試（最多 60）；沒說或讀不懂是 None。
    hint：空字串，或 HINTS 裡的一個詞（從錯誤回覆裡認出來的參數名稱）。不在 HINTS 裡的一律當成空字串：
          這個欄位會顯示給使用者，不能讓回覆的內容從這裡漏出來。
    transient：等一下再試可能就好了（timeout、network、rate_limit、server）。

    不留原本的例外：__suppress_context__ 一律是 True，traceback 不會印出「During handling of…」那一段。
    從別的例外轉過來時一定要寫 raise GatewayError(...) from None（__cause__ 才會是 None）：
    底層連線套件的錯誤訊息可能含標頭的值，而呼叫端會把整段 traceback 寫進記錄。
    """

    plain = True   # str(e) 本身就是完整的句子：顯示時不加類別名稱（whisper_asr.ASRWorker、server._err 看這個）

    def __init__(self, kind: str, *, status: int | None = None, retry_after: float | None = None, hint: str = ""):
        if kind not in KINDS:
            raise ValueError(f"不認得的錯誤種類：{kind!r}")
        hint = hint if isinstance(hint, str) and hint in HINTS else ""
        text = MESSAGES[kind] + (f"（參數：{hint}）" if kind == "bad_request" and hint else "")
        super().__init__(text)
        self.kind = kind
        self.status = status
        self.retry_after = _retry_after(retry_after)
        self.hint = hint
        self.__suppress_context__ = True

    @property
    def transient(self) -> bool:
        return self.kind in TRANSIENT

    def __reduce__(self):   # 預設的做法會用 args（那句話）重建，kind 就對不上了
        return _rebuild_error, (self.kind, self.status, self.retry_after, self.hint)


def _rebuild_error(kind: str, status, retry_after, hint: str) -> GatewayError:
    return GatewayError(kind, status=status, retry_after=retry_after, hint=hint)


@dataclass(frozen=True)
class Reply:
    """模型服務的一次成功回覆。json 是解析好的物件（不是 JSON 物件時是 None）；ms 是花了幾毫秒。"""
    status: int
    content_type: str
    text: str
    json: dict | None
    ms: int


# ---- 叫使用者重新設定時寫的指令 ----
# 公司的電腦上套件只裝在專案資料夾的 .venv 裡（uv sync --only-group desk --python 3.12），所以不能寫 python -m meeting_tool.desk：
# 那會用到系統的 Python（沒有這些套件，或根本沒有 python 這個指令）。desk-start.cmd 用的是 .venv 裡的那一個，
# 後面的選項會原樣交給程式。寫成 .\ 開頭：命令提示字元和 PowerShell 都能照打。
SETUP_CMD = ".\\desk-start.cmd --setup"
SETUP_HOW = "在會議助手的資料夾開終端機，執行 " + SETUP_CMD


# ---- Claude 的規則 ----
# claude、anthropic 出現在哪裡都算；Claude 各系列的名字（sonnet、opus、haiku）前後不是別的英文字母才算
# （octopus、opusmt 不算；opus-4、sonnet、3.5sonnet 算）。寧可多擋：被擋到的只是不能選那個名稱
# （所以給人看的句子寫的是「名稱看起來像」，不是「就是」），擋不到的是把會議內容送給 Claude。
_CLAUDE = re.compile(r"claude|anthropic|(?<![a-z])(?:sonnet|opus|haiku)(?![a-z])")
_UNSEEN = ("Cc", "Cf", "Cs", "Co", "Cn", "Mn", "Me")   # 控制字元、看不到的排版字元（零寬空白等）、疊在字上的符號
# 存進會議資料的句子裡，「這一次的回覆是 Claude 回答的」就是認這一段（dest.said_claude）：那一次的內容已經送出去了。
CLAUDE_SAID = "公司的模型服務回報這次是 Claude 回答的"
CLAUDE_REPLY = CLAUDE_SAID + "，已停止使用這個模型。要換模型請重新設定：" + SETUP_HOW
# 開關已經扳下來之後才要送的：根本沒有送出去。句子裡不能有 CLAUDE_SAID 那一段，不然會被記成「這一次也交給了 Claude」。
CLAUDE_STOPPED = "這個模型已經停用，這次沒有送出（公司的模型服務先前回報過是 Claude 回答的）。要換模型請重新設定：" + SETUP_HOW


def looks_like_claude(text: str) -> bool:
    """模型名稱、回覆裡的 model 欄位：出現 claude、anthropic，或前後不是別的英文字母的 sonnet、opus、haiku 就算。
    不分大小寫；全形字、上標這類「看起來一樣」的寫法先換成一般的字，帶著重音之類符號的字母先拆成「字母＋符號」
    （NFKD），再把疊在字上的符號和夾在中間看不到的字元拿掉（cláude、ｃｌａｕｄｅ 都會變回 claude）。
    擋不到的：別種文字裡長得像的字母（例如西里爾字母的 с），還有模型服務自己取、完全看不出來的別名
    （那種只能靠回覆裡的 model 欄位，而且要模型服務老實回報）。不是文字的一律不算。"""
    if not isinstance(text, str):
        return False
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if unicodedata.category(c) not in _UNSEEN)
    return bool(_CLAUDE.search(plain.casefold()))


class DeskRefused(RuntimeError):
    """小程式版不做這件事（例如模型其實是 Claude、沒有設定分析用的模型）。str(e) 是給使用者看的完整句子。"""

    plain = True


class ClaudeLatch:
    """整個程式共用一個：只要有一次回覆說自己是 Claude 就扳下來，之後所有分析、翻譯、提問、摘要都不再送出。
    不存檔：下次啟動時用固定的測試內容重新檢查。"""

    def __init__(self) -> None:
        self.tripped: bool = False
        self.on_trip = None    # 第一次扳下來時呼叫一次（desk.app 接到面板的提醒）；沒有就只寫記錄
        self._lock = threading.Lock()

    def trip(self) -> None:
        with self._lock:
            first = not self.tripped
            self.tripped = True
        if first:   # 同一個開關只記一次、只說一次
            log.warning(CLAUDE_REPLY)
            tell = self.on_trip
            if tell is not None:
                try:
                    tell()
                except Exception:   # 提醒送不出去：開關已經扳下來了，不能因為這個讓呼叫的人拿到別的錯
                    log.exception("「回覆是 Claude」的提醒沒有送到面板")


# ---- 這個程式是不是小程式版 ----
_active = None
_active_lock = threading.Lock()


def activate(cfg) -> None:
    """標記這個程式是小程式版，記下它的設定。只有 python -m meeting_tool.desk 會呼叫。"""
    global _active
    if cfg is None:
        raise ValueError("activate 要給設定；要清掉請用 deactivate()")
    with _active_lock:
        _active = cfg


def active():
    """小程式版的設定；不是小程式版（家用、公司網頁版）是 None。"""
    return _active


def deactivate() -> None:
    """清掉標記（測試用）。"""
    global _active
    with _active_lock:
        _active = None


# 只給測試用（tests/conftest.py），平常是 None：gateway._pin 送出每個請求之前，用請求的主機名稱呼叫它。
# 測試把它換成「不是本機就丟例外」，打錯網址也連不到真的模型服務。
TEST_GUARD: "Callable[[str], None] | None" = None
