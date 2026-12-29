"""公司小程式版：用公司模型服務上的對話模型做分析、重複檢查、重點彙整、提問、翻譯、會後摘要。

- 提示、輸入的排法、輸出的格式都直接用 claude.py 的那一份，不另外寫；存下來的規則版本也一樣（p3-4、dd-2、rc-1、qa-5、tr-1、sm-1）。
  這裡只把它們裝成 OpenAI 相容的請求（POST {base}/chat/completions），再把回覆讀成現有程式看得懂的 LLMResult。
  絕不呼叫 claude.py 裡會連線的東西（get_client、_create、各個 Claude 類別）。
- 連線本身不在這裡：gateway 是 desk.gateway.Gateway（或測試用的替身），這個檔不匯入 httpx。
- 每次送出之前照順序：Claude 的開關有沒有被扳下來 → 內容會不會超過模型讀得下的量 → 送出。
- 模型服務不收某個參數（回 400 而且說得出是哪個參數）：改用它收的送法再送一次（Dialect），整個程式之後都照改過的送，
  只會往「少要求一點」改，不會改回來，也不寫進設定檔。
- 回覆說自己是 Claude（公司的模型服務可能把某個模型名稱轉給 Claude）：這份回覆不收，扳下整個程式共用的開關，
  之後所有分析、翻譯、提問、摘要都不再送出。那一次的錯誤是 CLAUDE_REPLY（內容已經送出去了）；
  開關扳下之後被擋住的每一次是 CLAUDE_STOPPED（沒有送出去）。兩句不一樣，會議資料才分得出哪一次真的到了 Claude。
- 錯誤怎麼分：等一下可能就好的（逾時、連不上、太頻繁、服務出錯、回來的是登入網頁）丟 Transient，現有的流程會留著等恢復後補做；
  不會自己好的（金鑰被拒、找不到模型、內容太大……）丟 BadOutput，現有的流程試幾次就放棄、照實顯示原因。
- 不記錄任何請求或回覆的內容（裡面是逐字稿）。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time

from .. import pins as pins_mod
from ..analyzer import BadOutput, LLMResult, Transient, parse_output
from ..ask import QA_VERSION
from ..claude import (DD_RULES, DD_SCHEMA, QA_SCHEMA, QA_SYSTEM, RC_SCHEMA, RC_SYSTEM, SCHEMA, SM_SCHEMA, SM_SYSTEM, SYSTEMS,
                      TR_SCHEMA, TR_SYSTEM, TR_VERSION, render_ask, render_dedup, render_recap, render_summary,
                      render_translate, render_user, system_for)
from ..recap import RECAP_VERSION
from ..summary import SUMMARY_VERSION
from .shared import (CLAUDE_REPLY, CLAUDE_STOPPED, MESSAGES, THINK_RESERVE, ChatConfig, ClaudeLatch, GatewayError,
                     looks_like_claude)

log = logging.getLogger(__name__)

TEMPERATURE = 0.2
JSON_NOTE = "\n\n只輸出一個 JSON 物件，不要加任何說明文字，也不要用程式碼區塊包起來。JSON 必須符合這個格式（JSON Schema）：\n"
TOO_LONG = "這次要給模型讀的內容太長"
PROBE_SYSTEM = "你是連線測試。照指定的 JSON 格式回覆，每個清單都留空。"
PROBE_USER = "這是連線測試，沒有會議內容。請回覆空的結果。"
CHAT_STEPPED = "公司的模型不接受「{what}」，這次執行已經改用它接受的送法。"

# 給使用者看的固定句子
CUT_SHORT = "模型的回覆太長被截斷"
REFUSED = "模型拒絕回答"
BAD_FORMAT = "模型的回覆不是約定的格式"
NO_FILES = "小程式版不支援釘選檔案、專案資料夾和畫面截圖"
NOT_STOPPED = "模型沒有正常結束：{reason}"
WALL_PASSED = "超過 15 分鐘還沒寫完，已停止"
MID_STREAM = "（中途斷掉）"

MAX_STEPS = 5            # 一次呼叫裡最多換幾次送法
WALL_SEC = 900           # 會後摘要整次呼叫的上限
SIZE_FACTOR = 1.3        # 專案裡的 token 估計是一個中文字算一個；這類模型實際怎麼算 token 不知道，多抓三成
# 等一下再試可能就好的：shared.TRANSIENT 加上 html（實際上多半是「還沒連上公司網路」跳出來的登入頁）
RETRY_LATER = frozenset({"timeout", "network", "rate_limit", "server", "html"})

# 每種呼叫的輸出上限（token）和等待時間（秒）；模型關不掉「先想一段」時，上限加 THINK_RESERVE、時間加倍
ANALYZE = (2000, 45.0)
DEDUP = (1000, 20.0)
RECAP = (1500, 30.0)
ASK = (2000, 45.0)
TRANSLATE = (2000, 30.0)
PROBE_TOKENS, PROBE_SUMMARY_TOKENS = 300, 600

JSON_MODES = ("json_schema", "json_object", "none")
THINKING_OFF = ("chat_template_kwargs", "reasoning_effort", "none")


# ---- 這個模型服務收哪些參數 ----
class Dialect:
    """這個模型服務的對話收哪些參數。整個程式共用一份（app.py 建立），執行中只會往「少要求一點」的方向改。"""

    def __init__(self, chat: ChatConfig):
        self.json_mode: str = chat.json_mode
        self.thinking_off: str = chat.thinking_off
        self.tokens_key: str = "max_tokens"
        self.lock = threading.RLock()   # 好幾條執行緒（分析、翻譯、提問、摘要）共用：看一眼再改要一次做完

    def step(self, hint: str) -> str | None:
        """模型服務說不收 hint 這個參數：改成下一種送法，回傳被換掉的那一種；沒有可以改的回 None。"""
        with self.lock:
            if hint in ("response_format", "json_schema"):
                old = self.json_mode
                if old == "json_schema":
                    self.json_mode = "json_object"
                    return old
                if old == "json_object" and hint == "response_format":   # 說的是 json_schema 而現在沒送它：不是在說這個
                    self.json_mode = "none"
                    return old
                return None
            if hint in ("chat_template_kwargs", "enable_thinking"):
                if self.thinking_off == "chat_template_kwargs":
                    self.thinking_off = "reasoning_effort"
                    return "chat_template_kwargs"
                return None
            if hint == "reasoning_effort":
                if self.thinking_off == "reasoning_effort":
                    self.thinking_off = "none"
                    return "reasoning_effort"
                return None
            if hint == "max_tokens":
                if self.tokens_key == "max_tokens":
                    self.tokens_key = "max_completion_tokens"
                    return "max_tokens"
                return None
            return None

    def step_blind(self) -> str | None:
        """模型服務只說「格式不對」、沒說是哪個參數（只有連線檢查會這樣試）：照固定的順序一次少要求一樣。
        順序：輸出格式（兩步）→ 關掉思考的開關（兩步）→ 輸出上限的參數名稱（一步）。都試過了回 None。"""
        with self.lock:
            if self.json_mode == "json_schema":
                return self.step("json_schema")
            if self.json_mode == "json_object":
                return self.step("response_format")
            if self.thinking_off == "chat_template_kwargs":
                return self.step("chat_template_kwargs")
            if self.thinking_off == "reasoning_effort":
                return self.step("reasoning_effort")
            return self.step("max_tokens")

    def snapshot(self) -> tuple:
        with self.lock:
            return (self.json_mode, self.thinking_off, self.tokens_key)

    def restore(self, snap: tuple) -> None:
        with self.lock:
            self.json_mode, self.thinking_off, self.tokens_key = snap


def _think(chat: ChatConfig) -> int:
    return THINK_RESERVE if chat.thinks else 0


def _budget(chat: ChatConfig, limits: tuple[int, float]) -> tuple[int, float]:
    """這次呼叫實際送出的輸出上限和等待時間。"""
    tokens, timeout = limits
    return tokens + _think(chat), timeout * (2 if chat.thinks else 1)


def ask_chars(chat: ChatConfig) -> int:
    """提問時逐字稿最多帶多少字（和 desk.config.DeskConfig.ask_chars 同一個算法）。
    GatewayLLM.transcript_chars 先用這個數字，app.py 會再設一次：沒設到也不會帶超過模型讀得下的量。"""
    fixed = min(10_000, chat.context_tokens // 4)
    return min(50_000, max(2_000, int(((chat.context_tokens - 2_000 - _think(chat)) / SIZE_FACTOR - fixed) / 1.25)))


# ---- 請求 ----
def build_body(chat: ChatConfig, dialect: Dialect, *, model: str, system: str, user: str, schema: dict,
               schema_name: str, max_tokens: int, stream: bool = False) -> dict:
    """請求的內容。max_tokens 是實際要送的數字（要不要多留思考的份，由呼叫端算好）。
    輸出格式沒辦法用 json_schema 指定時，把格式寫進系統提示的最後。串流只多 "stream": true，不送 stream_options。"""
    with dialect.lock:
        mode, thinking, tokens_key = dialect.snapshot()
    if mode != "json_schema":
        system = system + JSON_NOTE + json.dumps(schema, ensure_ascii=False)
    body: dict = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": TEMPERATURE,
        tokens_key: max_tokens,
        "stream": bool(stream),
    }
    if mode == "json_schema":
        body["response_format"] = {"type": "json_schema",
                                   "json_schema": {"name": schema_name, "strict": True, "schema": schema}}
    elif mode == "json_object":
        body["response_format"] = {"type": "json_object"}
    if thinking == "chat_template_kwargs":
        body["chat_template_kwargs"] = {"enable_thinking": False}
    elif thinking == "reasoning_effort":
        body["reasoning_effort"] = "none"
    return body


def _prepare(chat: ChatConfig, dialect: Dialect, guard: ClaudeLatch, *, model: str, system: str, user: str, schema: dict,
             schema_name: str, max_tokens: int, stream: bool) -> tuple[dict, tuple]:
    """送出之前：開關 → 組請求 → 大小。回傳（請求, 組請求時的送法）。不該送的在這裡就丟例外，什麼都還沒送。"""
    if guard.tripped:
        raise BadOutput(CLAUDE_STOPPED)   # 沒有送出：和「這一次的回覆是 Claude」（CLAUDE_REPLY）是不同的句子
    with dialect.lock:
        snap = dialect.snapshot()
        body = build_body(chat, dialect, model=model, system=system, user=user, schema=schema,
                          schema_name=schema_name, max_tokens=max_tokens, stream=stream)
    sent_system = body["messages"][0]["content"]   # 含寫進提示裡的輸出格式
    need = int(SIZE_FACTOR * pins_mod.est_tokens(sent_system + user)) + max_tokens
    if need > chat.context_tokens:
        raise BadOutput(TOO_LONG)
    return body, snap


def _names(hint: str, body: dict) -> bool:
    """模型服務說不收的那個參數，這次的請求是不是真的有送。"""
    if hint == "response_format":
        return "response_format" in body
    if hint == "json_schema":
        return (body.get("response_format") or {}).get("type") == "json_schema"
    if hint in ("chat_template_kwargs", "enable_thinking"):
        return "chat_template_kwargs" in body
    if hint in ("reasoning_effort", "max_tokens"):
        return hint in body
    return False


def _next_step(e: GatewayError, dialect: Dialect, snap: tuple, body: dict, blind: bool) -> str | None:
    """這個錯誤能不能靠換送法解決。回傳被換掉的那一種送法；空字串是「別的執行緒剛剛已經換過了，照新的再送就好」；
    None 是不能。"""
    if e.kind != "bad_request" or e.hint == "context":
        return None
    with dialect.lock:
        if dialect.snapshot() != snap:
            return ""
        label = dialect.step(e.hint) if _names(e.hint, body) else None
        if label is None and blind:
            label = dialect.step_blind()
    return label


def _mapped(e: GatewayError) -> Exception:
    """模型服務的錯誤 → 現有流程認得的兩種。訊息就是那句固定的話，不帶回覆的內容。"""
    if e.kind == "bad_request" and e.hint == "context":
        return BadOutput(TOO_LONG)
    if e.kind in RETRY_LATER:
        return Transient(str(e))
    return BadOutput(str(e))


def _stepped(label: str, steps: list[str]) -> None:
    if label:
        steps.append(label)
        log.warning(CHAT_STEPPED.format(what=label))


# ---- 讀回覆 ----
_THINK = re.compile(r"\s*<think>(.*?)</think>", re.DOTALL)


def _split_think(content: str) -> tuple[str, str]:
    """（開頭那段想的過程, 剩下的）。有開頭沒有結尾（被截斷、或整份都在想）丟 ValueError。"""
    m = _THINK.match(content)
    if m:
        return m.group(1), content[m.end():]
    if content.lstrip().startswith("<think>"):
        raise ValueError("想的過程沒有結束")
    return "", content


def extract_json(content: str) -> str:
    """從模型的回覆裡取出那一個 JSON 物件的文字（原樣，不重新排版）。
    開頭的 <think>…</think> 拿掉；外面包著 ``` 或前後有說明文字都沒關係：從第一個 { 取到和它成對的 }
    （字串裡的大括號不算），再用 json.loads 確認。任何一步不對都丟 ValueError。"""
    if not isinstance(content, str):
        raise ValueError("回覆不是文字")
    _, text = _split_think(content)
    start = text.find("{")
    if start < 0:
        raise ValueError("找不到 JSON 物件")
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                out = text[start:i + 1]
                try:
                    json.loads(out)
                except RecursionError:
                    raise ValueError("JSON 巢狀太深") from None
                return out
    raise ValueError("JSON 物件沒有結束")


def _count(v) -> int:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e12 else 0


def usage_of(body: dict) -> dict | None:
    """回覆裡的用量 → 專案的四個欄位（快取的兩欄一律是 0）。沒有 usage 是 None。"""
    u = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(u, dict):
        return None
    return {"input": _count(u.get("prompt_tokens")), "cache_write": 0, "cache_read": 0,
            "output": _count(u.get("completion_tokens"))}


def _clean(text, limit: int = 200) -> str:
    """模型服務回報的名稱：拿掉控制字元，最多留 limit 個字。不是文字就是空字串。"""
    if not isinstance(text, str):
        return ""
    return "".join(c for c in text if c.isprintable()).strip()[:limit]


def _text_of(message: dict) -> str:
    """訊息的文字：content 是字串就是它；是一段一段的清單就把文字的那幾段接起來。"""
    c = message.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(p["text"] for p in c if isinstance(p, dict) and isinstance(p.get("text"), str)
                       and p.get("type", "text") == "text")
    return ""


def _reasoning_of(message: dict) -> bool:
    return any(isinstance(message.get(k), str) and message[k].strip() for k in ("reasoning_content", "reasoning"))


def _first_choice(obj: dict) -> dict | None:
    choices = obj.get("choices")
    return choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None


def _check_claude(guard: ClaudeLatch, model) -> None:
    """回覆說是 Claude 回答的：不收，扳下開關。model 欄位不是文字（清單、物件）時，照它寫成 JSON 的樣子看。"""
    if model is None or isinstance(model, (bool, int, float)):
        return
    if not isinstance(model, str):
        try:
            model = json.dumps(model, ensure_ascii=False, default=str)
        except (TypeError, ValueError, RecursionError):
            return
    if looks_like_claude(model):
        guard.trip()
        raise BadOutput(CLAUDE_REPLY)


def _finish_json(content: str, model: str, usage: dict | None) -> tuple[str, bool]:
    """（取出來的 JSON 文字, 回覆裡有沒有一段非空的 <think>）。格式不對丟 BadOutput。"""
    try:
        raw = extract_json(content)
        thought = bool(_split_think(content)[0].strip())
    except ValueError:
        raw = None
    if raw is None:   # 在 except 外面丟：例外不帶著原本那個
        raise BadOutput(BAD_FORMAT, model, usage)
    return raw, thought


# ---- 一次呼叫 ----
def call_json(gateway, chat: ChatConfig, dialect: Dialect, guard: ClaudeLatch, *, model: str, system: str, user: str,
              schema: dict, schema_name: str, max_tokens: int, timeout: float, blind: bool = False,
              seen: dict | None = None) -> LLMResult:
    """送一次對話，回覆讀成 LLMResult（raw 是取出來的 JSON 文字）。max_tokens、timeout 是實際要用的數字。
    blind 只給連線檢查用：模型服務沒說是哪個參數不對時，也照固定順序換送法試。
    seen 有給就填上 {"reasoned": 回覆有沒有帶想的過程, "ms": 花了幾毫秒, "steps": [換掉了哪些送法]}。"""
    steps: list[str] = []
    if seen is not None:
        seen.update({"reasoned": False, "ms": 0, "steps": steps})
    for attempt in range(MAX_STEPS + 1):
        body, snap = _prepare(chat, dialect, guard, model=model, system=system, user=user, schema=schema,
                              schema_name=schema_name, max_tokens=max_tokens, stream=False)
        try:
            rep = gateway.chat(body, timeout=timeout)
            break
        except GatewayError as e:
            err = e
        label = _next_step(err, dialect, snap, body, blind) if attempt < MAX_STEPS else None
        if label is None:
            raise _mapped(err) from None
        _stepped(label, steps)
    data = rep.json if isinstance(rep.json, dict) else None
    if data is None:
        raise BadOutput(MESSAGES["bad_json"])
    _check_claude(guard, data.get("model"))
    used = _clean(data.get("model")) or model   # 記下實際回答的模型；回覆沒說就記設定的那個
    usage = usage_of(data)
    choice = _first_choice(data)
    message = choice.get("message") if choice is not None else None
    if not isinstance(message, dict):
        raise BadOutput(MESSAGES["bad_json"], used, usage)
    if choice.get("finish_reason") == "length":
        raise BadOutput(CUT_SHORT, used, usage)
    if choice.get("finish_reason") == "content_filter":
        raise BadOutput(REFUSED, used, usage)
    content = _text_of(message)
    raw, thought = _finish_json(content, used, usage)
    if seen is not None:
        seen["reasoned"] = thought or _reasoning_of(message)
        seen["ms"] = _count(rep.ms)
    return LLMResult(raw, used, usage)


def _close(stream) -> None:
    close = getattr(stream, "close", None)
    if callable(close):
        try:
            close()
        except Exception:   # 關不掉也不能蓋過原本的結果
            pass


def stream_json(gateway, chat: ChatConfig, dialect: Dialect, guard: ClaudeLatch, *, model: str, system: str, user: str,
                schema: dict, schema_name: str, max_tokens: int, idle_timeout: float, clock=time.monotonic,
                on_progress=None, blind: bool = False, seen: dict | None = None) -> LLMResult:
    """和 call_json 一樣，但用串流讀（會後摘要要寫好幾分鐘）。on_progress(phase, chars, seconds) 每秒最多一次，
    phase 是 "thinking"（還沒開始寫）或 "writing"。換送法只在收到第一行之前；之後斷掉就是斷掉。"""
    steps: list[str] = []
    if seen is not None:
        seen.update({"reasoned": False, "ms": 0, "steps": steps})
    t0 = last = clock()
    for attempt in range(MAX_STEPS + 1):
        body, snap = _prepare(chat, dialect, guard, model=model, system=system, user=user, schema=schema,
                              schema_name=schema_name, max_tokens=max_tokens, stream=True)
        parts: list[str] = []
        chars, phase, usage, finish, used = 0, "thinking", None, None, ""
        reasoned = started = False
        stream, err = None, None
        try:
            stream = gateway.chat_stream(body, idle_timeout=idle_timeout)
            for obj in stream:
                started = True
                if not isinstance(obj, dict):
                    continue
                _check_claude(guard, obj.get("model"))   # 說是 Claude：馬上關掉串流（finally），什麼都不留
                used = used or _clean(obj.get("model"))
                if isinstance(obj.get("usage"), dict):
                    usage = usage_of(obj)
                choice = _first_choice(obj)
                if choice is not None:
                    delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
                    text = _text_of(delta)
                    if text:
                        parts.append(text)
                        chars += len(text)
                        phase = "writing"
                    reasoned = reasoned or _reasoning_of(delta)   # 想的過程不留，也不算字數
                    if choice.get("finish_reason") is not None:
                        finish = choice["finish_reason"]
                now = clock()
                if now - t0 > WALL_SEC:
                    raise Transient(WALL_PASSED)
                if on_progress is not None and now - last >= 1.0:
                    last = now
                    on_progress(phase, chars, now - t0)
        except GatewayError as e:
            err = e
        finally:
            _close(stream)
        if err is None:
            break
        if started:   # 已經開始收了才斷：不換送法
            raise (Transient(str(err) + MID_STREAM) if err.kind in RETRY_LATER else BadOutput(str(err))) from None
        label = _next_step(err, dialect, snap, body, blind) if attempt < MAX_STEPS else None
        if label is None:
            raise _mapped(err) from None
        _stepped(label, steps)
    used = used or model
    if finish != "stop":
        raise BadOutput(NOT_STOPPED.format(reason=_clean(finish, 40) or "串流提早結束"), used, usage)
    raw, thought = _finish_json("".join(parts), used, usage)
    if seen is not None:
        seen["reasoned"] = reasoned or thought
        seen["ms"] = _count((clock() - t0) * 1000)
    return LLMResult(raw, used, usage)


# ---- 現有程式要的三種物件 ----
def _shared(guard, dialect) -> None:
    if guard is None or dialect is None:
        raise TypeError("guard（Claude 的開關）和 dialect（送法）一定要給整個程式共用的那一份")


def _no_files(inp: dict) -> None:
    """小程式版不帶釘選檔案、專案資料、截圖（伺服器已經先擋了，這裡是第二層）。"""
    if any(k in inp for k in ("pinned", "project", "screens", "snippets")):
        raise BadOutput(NO_FILES)


class GatewayLLM:
    """每輪分析、重複檢查、重點彙整、手動提問（analyzer.Pipeline、recap.Recapper、ask.Asker 用的那一組方法）。"""
    provider = "gateway"
    sends_data = True
    qa_version = QA_VERSION

    def __init__(self, gateway, chat: ChatConfig, *, guard: ClaudeLatch, dialect: Dialect):
        _shared(guard, dialect)
        self.client = gateway          # dest.of() 從這裡讀送到哪一台（base_url、origin）
        self.chat, self.guard, self.dialect = chat, guard, dialect
        self.name = chat.model
        self.transcript_chars = ask_chars(chat)   # 提問時逐字稿最多帶多少字（ask.py 讀這個）；app.py 會設成 cfg.ask_chars

    def _call(self, limits: tuple[int, float], *, system: str, user: str, schema: dict, schema_name: str) -> LLMResult:
        max_tokens, timeout = _budget(self.chat, limits)
        return call_json(self.client, self.chat, self.dialect, self.guard, model=self.name, system=system, user=user,
                         schema=schema, schema_name=schema_name, max_tokens=max_tokens, timeout=timeout)

    def analyze(self, inp: dict, input_hash: str) -> LLMResult:
        _no_files(inp)
        system = system_for(inp)
        if system is None:
            raise BadOutput(f"分析只處理 {'、'.join(SYSTEMS)} 的輸入")
        user = "\n\n".join(b["text"] for b in render_user(inp))
        return self._call(ANALYZE, system=system, user=user, schema=SCHEMA, schema_name="items")

    def check_duplicates(self, inp: dict, input_hash: str) -> LLMResult:
        rule = DD_RULES.get(inp.get("prompt_version"))
        if rule is None:
            raise BadOutput(f"重複檢查只處理 {'、'.join(DD_RULES)} 的輸入")
        return self._call(DEDUP, system=rule[0], user=render_dedup(inp), schema=DD_SCHEMA, schema_name="dedup")

    def recap(self, inp: dict) -> LLMResult:
        if inp.get("prompt_version") != RECAP_VERSION:
            raise BadOutput(f"重點彙整只處理 {RECAP_VERSION} 的輸入")
        return self._call(RECAP, system=RC_SYSTEM, user=render_recap(inp), schema=RC_SCHEMA, schema_name="recap")

    def answer(self, inp: dict) -> LLMResult:
        if inp.get("prompt_version") != QA_VERSION:
            raise BadOutput(f"提問只處理 {QA_VERSION} 的輸入")
        _no_files(inp)
        return self._call(ASK, system=QA_SYSTEM, user=render_ask(inp), schema=QA_SCHEMA, schema_name="answer")


class GatewayTranslate:
    """英文句子翻成中文（translate.Translator 用的可呼叫物件）。"""
    provider = "gateway"
    sends_data = True
    prompt_version = TR_VERSION

    def __init__(self, gateway, chat: ChatConfig, *, guard: ClaudeLatch, dialect: Dialect):
        _shared(guard, dialect)
        self.client = gateway
        self.chat, self.guard, self.dialect = chat, guard, dialect
        self.name = chat.model

    def __call__(self, inp: dict) -> LLMResult:
        max_tokens, timeout = _budget(self.chat, TRANSLATE)
        return call_json(self.client, self.chat, self.dialect, self.guard, model=self.name, system=TR_SYSTEM,
                         user=render_translate(inp), schema=TR_SCHEMA, schema_name="translations",
                         max_tokens=max_tokens, timeout=timeout)


class GatewaySummarizer:
    """會後摘要（summary.run_summary 用）。串流讀，on_progress(phase, chars, seconds) 每秒最多一次。"""
    provider = "gateway"
    sends_data = True
    origin = "gateway"   # 存進 summary_calls.origin：這份摘要是公司的模型服務產生的

    def __init__(self, gateway, chat: ChatConfig, *, guard: ClaudeLatch, dialect: Dialect, out_tokens: int,
                 clock=time.monotonic):
        _shared(guard, dialect)
        self.client = gateway
        self.chat, self.guard, self.dialect = chat, guard, dialect
        self.out_tokens, self.clock = int(out_tokens), clock
        self.name = chat.summary_model or chat.model

    def request(self, inp: dict) -> dict:
        return {"model": inp["model"], "effort": inp["effort"], "max_tokens": self.out_tokens}

    def summarize(self, inp: dict, on_progress=None) -> LLMResult:
        if inp.get("prompt_version") != SUMMARY_VERSION:
            raise BadOutput(f"會後摘要只處理 {SUMMARY_VERSION} 的輸入")
        if inp.get("model") != self.name:   # 存檔的輸入寫的模型要和真的送去的一樣；對不上就不送
            raise BadOutput(f"會後摘要只處理 {self.name} 的輸入")
        return stream_json(self.client, self.chat, self.dialect, self.guard, model=self.name, system=SM_SYSTEM,
                           user=render_summary(inp), schema=SM_SCHEMA, schema_name="summary",
                           max_tokens=self.out_tokens + _think(self.chat), idle_timeout=_idle(self.chat),
                           clock=self.clock, on_progress=on_progress)


def _idle(chat: ChatConfig, thinks: bool | None = None) -> float:
    """串流中兩行之間最多等多久：設定的等待時間的兩倍（預設 120 秒）；模型會先想一段時再加倍。"""
    return 2 * chat.timeout_sec * (2 if (chat.thinks if thinks is None else thinks) else 1)


# ---- 連線檢查 ----
def separate_summary(chat: ChatConfig) -> bool:
    """會後摘要是不是另外設了一個模型（名稱和分析用的不一樣）。"""
    return bool(chat.summary_model) and chat.summary_model != chat.model


def _probe_summary_format(gateway, chat: ChatConfig, dialect: Dialect, guard: ClaudeLatch,
                          tried: list[str]) -> tuple[bool, bool, int]:
    """一次會後摘要格式的串流請求（claude.SM_SCHEMA，用摘要的模型）。
    回傳（回覆帶著想的過程, 回覆少了必要的欄位, 花了幾毫秒）；換掉了哪些送法加進 tried（請求失敗時也加）。"""
    seen: dict = {}
    try:
        res = stream_json(gateway, chat, dialect, guard, model=chat.summary_model or chat.model,
                          system=PROBE_SYSTEM, user=PROBE_USER, schema=SM_SCHEMA, schema_name="summary",
                          max_tokens=PROBE_SUMMARY_TOKENS + THINK_RESERVE, idle_timeout=_idle(chat, True),
                          blind=True, seen=seen)
    finally:
        tried += seen.get("steps", [])
    got = json.loads(res.raw)
    weak = not all(isinstance(got.get(k), list) for k in SM_SCHEMA["required"])
    return bool(seen["reasoned"]), weak, seen["ms"]


def probe_summary(gateway, chat: ChatConfig, *, guard: ClaudeLatch, dialect: Dialect, full: bool = False) -> dict:
    """會後摘要另外設了模型時，單獨檢查那一個模型（啟動檢查和 --check 各自印成一行，app.py 呼叫）。
    和分析用的模型能不能用無關：分析那一項沒過，這一個照樣問，不然那個名稱背後是 Claude 的話，
    要等第一次按「產生摘要」、整場逐字稿送出去之後才會發現。

    不是 full（每次啟動）：對摘要的模型送一次固定的測試內容（分析的格式，不照固定順序換送法試）。
    full（--check）：送一次會後摘要格式的串流請求，模型服務沒說是哪個參數不對時也照固定順序換送法試。
    回覆說是 Claude：扳下 guard、丟 BadOutput(CLAUDE_REPLY)。其他的失敗（找不到這個模型、逾時……）照樣丟出來
    （Transient／BadOutput，訊息是固定的句子），送法改回檢查之前的樣子。
    回傳 {"thinks", "weak", "ms", "tried"}。"""
    _shared(guard, dialect)
    before = dialect.snapshot()
    tried: list[str] = []
    try:
        if full:
            thinks, weak, ms = _probe_summary_format(gateway, chat, dialect, guard, tried)
        else:
            seen: dict = {}
            try:
                call_json(gateway, chat, dialect, guard, model=chat.summary_model or chat.model, system=PROBE_SYSTEM,
                          user=PROBE_USER, schema=SCHEMA, schema_name="items",
                          max_tokens=PROBE_TOKENS + THINK_RESERVE, timeout=2 * chat.timeout_sec, seen=seen)
            finally:
                tried += seen.get("steps", [])
            thinks, weak, ms = bool(seen["reasoned"]), False, seen["ms"]
    except BaseException:
        dialect.restore(before)
        raise
    return {"thinks": thinks, "weak": weak, "ms": ms, "tried": tried}


def probe(gateway, chat: ChatConfig, *, guard: ClaudeLatch, dialect: Dialect | None = None, full: bool = True,
          summary: bool = True) -> dict:
    """用固定的測試內容（沒有會議內容、沒有任何名稱）和真的輸出格式，走一遍真的呼叫，看這個模型服務收哪一種送法。
    設定精靈、每次啟動的檢查、--check 都用這一個；模型服務沒說是哪個參數不對時，只有這裡和 probe_summary 會照固定順序換送法試。

    1. 一次分析格式的請求（claude.SCHEMA），回覆用 analyzer.parse_output 檢查。
    2. summary 才做（預設要做）會後摘要的那一部分：
       full：一次會後摘要格式的串流請求（claude.SM_SCHEMA，用摘要的模型），回覆要有每一個必要的欄位。
       不是 full 而且摘要另外設了一個模型：對那個模型也送一次同樣的固定測試內容（probe_summary）。
       分析那一次沒過（不是因為 Claude）也照樣問它：兩個是不同的名稱，一個不能用不代表另一個不用檢查。
       這裡只看回覆說是誰回答的，別的失敗不算；要知道它能不能用、各印成一行，用 summary=False 再自己呼叫
       probe_summary（啟動檢查和 --check 就是這樣做的，見 app.py）。

    回傳 {"json_mode", "thinking_off"：最後停在哪一種送法；"thinks"：收下的回覆帶著想的過程；
    "weak"：有回覆沒通過檢查，或輸出格式只能靠提示要求；"ms"：花了幾毫秒；"tried"：換掉了哪些送法}。
    失敗時丟 Transient／BadOutput（訊息是固定的句子），送法改回檢查之前的樣子。回覆說是 Claude 就扳下 guard。"""
    dialect = dialect if dialect is not None else Dialect(chat)
    _shared(guard, dialect)
    before = dialect.snapshot()
    tried: list[str] = []
    thinks = weak = False
    ms = 0
    who = summary and not full and separate_summary(chat)   # 另外問一次摘要的模型是誰在回答

    def ask_who() -> None:
        try:
            probe_summary(gateway, chat, guard=guard, dialect=dialect, full=False)
        except (Transient, BadOutput):
            if guard.tripped:
                raise

    try:
        seen: dict = {}
        failed = None
        try:
            res = call_json(gateway, chat, dialect, guard, model=chat.model, system=PROBE_SYSTEM, user=PROBE_USER,
                            schema=SCHEMA, schema_name="items", max_tokens=PROBE_TOKENS + THINK_RESERVE,
                            timeout=2 * chat.timeout_sec, blind=True, seen=seen)
        except (Transient, BadOutput) as e:
            failed = e
        finally:
            tried += seen.get("steps", [])
        if failed is not None:            # 在 except 外面處理：接下來丟的例外不帶著別的
            if who and not guard.tripped:
                dialect.restore(before)   # 分析那一次試到一半改掉的送法不算數：照原本的送法問
                ask_who()                 # 說是 Claude：丟出來的是 CLAUDE_REPLY，不是分析那一次的失敗
            raise failed
        thinks, ms = bool(seen["reasoned"]), seen["ms"]
        try:
            parse_output(res.raw)
        except BadOutput:
            weak = True
        if summary and full:
            more_thinks, more_weak, more_ms = _probe_summary_format(gateway, chat, dialect, guard, tried)
            thinks, weak, ms = thinks or more_thinks, weak or more_weak, ms + more_ms
        elif who:
            ask_who()
    except BaseException:
        dialect.restore(before)   # 沒成功：試到一半改掉的送法不算數
        raise
    mode, thinking, _ = dialect.snapshot()
    return {"json_mode": mode, "thinking_off": thinking, "thinks": thinks, "weak": weak or mode == "none",
            "ms": ms, "tried": tried}
