"""公司小程式版的設定精靈（在終端機一步一步問）：網址、金鑰、模型、資料放哪裡。

第一次啟動（desk-start.cmd）會自動進來，之後要改就加 --setup。
- 金鑰用看不到字的方式輸入，只存進 Windows 認證管理員；畫面上只會顯示它有幾個字。
- 存檔在最後一步：先存金鑰、再寫設定檔。中途按 Ctrl+C 什麼都不會存；設定檔寫不進去就把剛存的金鑰收回。
- 這台電腦有 Claude 的金鑰（看起來是家裡的電腦）就不設定：有了小程式版的設定，家用版就不能啟動。
  開發時真的要在家裡的電腦試，用 --dev：只會寫到環境變數 MEETING_TOOL_DESK 指的檔，絕不寫到平常的位置；
  會議資料預設放那個檔旁邊的 desk-data（不是 data：設定檔放在專案資料夾裡時，那裡的 data 是家用版的會議）。

所有的輸入、輸出、對外連線都是傳進來的函式（ask、ask_secret、out、make_gateway、probe_stt、probe_chat、home_key），
測試不需要終端機、不需要認證管理員，也不需要語音辨識和分析那兩邊的程式。
"""
from __future__ import annotations

import getpass
import os
import sys
import time
from pathlib import Path

from .. import server_config
from . import config, probe, secret
from .shared import SETUP_HOW, ChatConfig, ClaudeLatch, GatewayError, SttConfig

EXIT_CONFIG = server_config.EXIT_CONFIG
DEFAULT_CONTEXT = 32_000
SHORT_CONTEXT = 64_000

INTRO = ("會議助手・公司小程式版　設定",
         "只要做一次。會問你四件事：公司模型服務的網址、你的金鑰、要用哪個模型、會議資料放哪裡。",
         "隨時可以按 Ctrl+C 取消，取消的話什麼都不會存。")
STEP1 = "步驟 1／4　公司模型服務的網址"
ASK_URL = "請貼上 IT 給你的網址（例如 https://llm.example.internal/v1），再按 Enter："
WILL_USE = "會連到：{base_url}"
ASK_HTTP = "要繼續用這個沒有加密的網址嗎？輸入 y 再按 Enter 表示要，直接按 Enter 表示不要："
STEP2 = "步驟 2／4　金鑰"
KEY_PASTE = "請貼上你的金鑰，再按 Enter。"
KEY_STORED = "（已經存過金鑰：直接按 Enter 就沿用）"
KEY_HOW = "（貼上的方法：在這個視窗裡按滑鼠右鍵。畫面上不會出現任何字，這是正常的，是為了不讓別人看到。）"
KEY_PROMPT = "金鑰："
KEY_GOT = "收到了（共 {n} 個字）。金鑰只會存在這台電腦的「Windows 認證管理員」，之後不會再顯示。"
KEY_KEPT = "沿用已經存過的金鑰。"
STEP3 = "步驟 3／4　測試連線、選模型"
CONNECTING = "正在連到 {host}……"
LIST_OK = "可以連線，金鑰可以用。找到 {n} 個模型。"
LIST_NONE = "這個服務不提供模型清單，請自己輸入模型名稱。"
FAILED = "不行：{sentence}"
STT_TITLE = "語音辨識要用哪一個模型？"
CHAT_TITLE = "分析要用哪一個模型？"
CHAT_ZERO = "先不用（只做逐字稿，不分析）"
SUGGESTED = "（建議）"
CLAUDE_ID = "（不能選：名稱看起來是 Claude 的模型，小程式版不會用）"
PICK = "輸入編號再按 Enter："
PICK_SUGGESTED = "輸入編號再按 Enter（直接按 Enter 用建議的）："
PICK_AGAIN = "請輸入清單上的編號。"
STT_TYPE = "語音辨識要用哪一個模型？輸入模型名稱再按 Enter："
CHAT_TYPE = "分析要用哪一個模型？輸入模型名稱再按 Enter（直接按 Enter 表示先不用，只做逐字稿）："
NAME_ODD = "這不像模型名稱，請再輸入一次。"
STT_OK = "語音辨識：可以用（{sec} 秒）。這只是測試接不接得上，準不準要實際開會才知道。"
STT_BAD = "語音辨識：不行：{sentence}"
CHAT_OK = "分析：可以用（{sec} 秒）。"
CHAT_BAD = "分析：不行：{sentence}"
ODD_ERROR = "程式出了問題（{name}）"
STEP4 = "步驟 4／4　存檔"
DATA_WHERE = "會議資料（錄音、逐字稿）會放在這台電腦的：{folder}"
ASK_DATA = "直接按 Enter 用這個位置，或貼上別的資料夾："
DONE = "設定完成。之後要改：" + SETUP_HOW

# 設定精靈的句子
SETUP_HOME_PC = "這台電腦已經設定了 Claude 的金鑰，看起來是家裡的電腦。公司小程式版只在公司的會議電腦上設定，這裡不會存任何東西。"
SETUP_BAD_URL = "這不像一個可以用的網址。請貼上 https:// 開頭的完整網址，不要包含帳號密碼。"
SETUP_CLAUDE_HOST = "這個網址是 Anthropic（Claude）的。小程式版只連公司自己的模型服務，請換成 IT 給的網址。"
SETUP_HTTP_WARN = ("注意：這個網址是 http 開頭，沒有加密。金鑰和會議內容在公司網路上會用明碼傳送，同一個網路上的人有機會看到。"
                   "能用 https 的話請改用 https。")
SETUP_KEY_ODD = "這看起來不像金鑰（是空的、太長，或裡面有空白或中文字）。請再貼一次。"
SETUP_RETRY = "輸入 r 再按 Enter 可以重新輸入網址和金鑰；直接按 Enter 離開（不會存任何東西）："
SETUP_JSON_WEAK = "這個模型不能保證照固定格式回答，偶爾會有一輪分析失敗，程式會自動跳過那一輪。"
SETUP_THINKS = "這個模型回答前會先想一段，關不掉，所以提示會慢幾秒。"
SETUP_CLAUDE_REPLY = "這個模型名稱在公司的模型服務上其實是 Claude 在回答，小程式版不會用它。請選別的模型，或選 0 先不用。"
SETUP_ASK_CONTEXT = "這個模型一次最多能讀多少 token？不知道就直接按 Enter（用 32000）："
SETUP_SHORT_CONTEXT = ("提醒：這個模型一次能讀的內容不多。會議超過大約 {minutes} 分鐘時，會後摘要可能做不出來（程式會直接告訴你，不會亂做）。"
                       "會議中提問時，只會讀最近大約 {ask_minutes} 分鐘的逐字稿（回答下面會寫是從哪裡開始讀的）。")
SETUP_ONEDRIVE = "這個資料夾在 OneDrive 裡，會議資料會被同步到雲端。請選別的位置。"
SETUP_SAVE_FAILED = "存檔失敗（{reason}），什麼都沒有存。請確認這個資料夾可以寫入：{dir}"
# 流程裡另外需要的幾句
SETUP_DEV_ENV = ("--dev 要先設好環境變數 MEETING_TOOL_DESK，指到要寫的設定檔（不能在平常放設定的資料夾裡）。"
                 "這樣才不會把這台電腦變成公司小程式版。")
SETUP_CONTEXT_SMALL = "這個模型一次能讀的內容太少（不到 {n} token），沒辦法用來分析。請選別的模型，或選 0 先不用。"
SETUP_CONTEXT_ODD = "請輸入數字（例如 32000）。"
SETUP_BAD_DIR = "請貼上完整的資料夾路徑（例如 D:/meeting_data）。"
STT_NEXT = ("直接按 Enter 重新選模型；輸入別的模型名稱再按 Enter 就改試那一個；"
            "輸入 r 重新輸入網址和金鑰；輸入 q 離開（不會存任何東西）：")
SETUP_HOME_DATA = "這個資料夾是家用版放會議資料的地方，小程式版的會議要另外放。請選別的位置。"


def _home_key_status() -> dict:
    """這台電腦有沒有 Claude 的金鑰。會讀真的環境變數和真的認證管理員（不連網、不載入 Claude 的套件），
    所以測試一律把這個函式擋掉，改用 run(home_key=...) 傳假的。"""
    from ..claude import key_status
    return key_status()


def _sentence(e: BaseException) -> str:
    """失敗的原因，一句給人看的話。只有本來就是寫給人看的訊息才照用，其他的例外只說類別名稱。"""
    if isinstance(e, GatewayError) or getattr(e, "plain", False):
        return str(e)
    text = e.args[0] if e.args and isinstance(e.args[0], str) else ""
    if text and type(e).__name__ in ("Transient", "BadOutput"):   # 分析那邊的錯誤（analyzer.py）：訊息是固定的句子
        return text
    return ODD_ERROR.format(name=type(e).__name__)


def _seconds(sec: float) -> str:
    return f"{max(0.0, sec):.1f}"


def _leave() -> None:
    sys.exit(1)


def _target(path, dev: bool, out) -> Path:
    """設定檔要寫到哪裡。--dev：只能是環境變數指的檔，而且不能在平常放設定的資料夾裡。"""
    if not dev:
        return Path(path) if path is not None else config.config_path()
    env = os.environ.get(config.ENV)
    if not env or not Path(env).is_absolute() or config.within(Path(env).parent, config.DEFAULT_DIR):
        out(SETUP_DEV_ENV)
        sys.exit(EXIT_CONFIG)
    if path is not None and Path(path) != Path(env):
        raise ValueError("--dev 只能寫到環境變數 MEETING_TOOL_DESK 指的檔")
    return Path(env)


# ---- 步驟 1：網址 ----
def _step_url(ask, out) -> tuple[str, bool]:
    out("")
    out(STEP1)
    while True:
        text = ask(ASK_URL)
        try:
            base = config.normalise_base(text)
        except config.ConfigError:
            out(SETUP_BAD_URL)
            continue
        if config.claude_host(config.split_base(base)[1]):
            out(SETUP_CLAUDE_HOST)
            continue
        out(WILL_USE.format(base_url=base))
        if not base.startswith("http://"):
            return base, False
        out(SETUP_HTTP_WARN)
        if ask(ASK_HTTP).strip() in ("y", "Y"):
            return base, True


# ---- 步驟 2：金鑰 ----
def _step_key(ask_secret, out, origin: str) -> tuple[secret.Secret, secret.Secret | None, bool]:
    """回傳（要用的金鑰, 這個位址原本存的金鑰或 None, 是不是沿用原本的）。"""
    stored = secret.load(origin)
    out("")
    out(STEP2)
    out(KEY_PASTE + (KEY_STORED if stored is not None else ""))
    out(KEY_HOW)
    while True:
        text = ask_secret(KEY_PROMPT)
        if stored is not None and not secret.clean(text):
            out(KEY_KEPT)
            return stored, stored, True
        try:
            key = secret.Secret(text)
        except ValueError:
            out(SETUP_KEY_ODD)
            continue
        out(KEY_GOT.format(n=len(key)))
        return key, stored, False


# ---- 步驟 3：模型 ----
def _choose(ask, out, title: str, ids: list[str], suggested: str | None, claude: list[str], zero: str | None):
    """列出編號給使用者選。回傳選的名稱；選 0（有給 zero 的時候）回傳 None。Claude 的模型列出來但沒有編號。"""
    out(title)
    if zero is not None:
        out(f"  0. {zero}")
    for i, mid in enumerate(ids, 1):
        out(f"  {i}. {mid}{SUGGESTED if mid == suggested else ''}")
    for mid in claude:
        out(f"     {mid}{CLAUDE_ID}")
    prompt = PICK_SUGGESTED if suggested is not None else PICK
    while True:
        text = ask(prompt).strip()
        if not text and suggested is not None:
            return suggested
        if zero is not None and text == "0":
            return None
        if text.isascii() and text.isdigit() and 1 <= int(text) <= len(ids):
            return ids[int(text) - 1]
        out(PICK_AGAIN)


def _type_model(ask, out, prompt: str, empty_ok: bool):
    """沒有模型清單：自己輸入名稱。回傳名稱；empty_ok 而且直接按 Enter 回傳 None。"""
    while True:
        text = ask(prompt).strip()
        if not text and empty_ok:
            return None
        try:
            return config.check_model(text, "model")
        except config.ConfigError as e:
            out(f"{text}{CLAUDE_ID}" if e.reason == "claude_model" else NAME_ODD)


def _pick_stt(models, ask, out) -> str:
    ids, suggested = probe.stt_candidates(models)
    every_claude = probe.chat_candidates(models)[2]
    claude = [i for i in every_claude if probe.STT_NAMES.search(i)]
    if not ids:        # 清單裡沒有名稱像語音辨識的：全部列出來讓使用者自己認
        ids, claude = [i for i in probe.ids_of(models) if i not in every_claude], every_claude
    if not ids:
        return _type_model(ask, out, STT_TYPE, False)
    return _choose(ask, out, STT_TITLE, ids, suggested, claude, None)


def _pick_chat(models, ask, out, blocked: list[str]):
    if not models:
        while True:
            name = _type_model(ask, out, CHAT_TYPE, True)
            if name is None or name not in blocked:
                return name
            out(f"{name}{CLAUDE_ID}")
    ids, suggested, claude = probe.chat_candidates(models)
    ids = [i for i in ids if i not in blocked]
    return _choose(ask, out, CHAT_TITLE, ids, suggested if suggested in ids else None,
                   claude + [b for b in blocked if b not in claude], CHAT_ZERO)


def _context(models, model: str, ask, out) -> int | None:
    """這個模型一次能讀多少 token：清單裡有就用清單的，沒有就問。太少（不能用來分析）回傳 None。"""
    listed = next((m.get("context") for m in models or [] if isinstance(m, dict) and m.get("id") == model), None)
    if type(listed) is int and listed > 0:
        n = listed
    else:
        while True:
            text = ask(SETUP_ASK_CONTEXT).strip().replace(",", "").replace("_", "")
            if not text:
                return DEFAULT_CONTEXT
            if text.isascii() and text.isdigit():
                n = int(text)
                break
            out(SETUP_CONTEXT_ODD)
    if n < config.MIN_CONTEXT:
        out(SETUP_CONTEXT_SMALL.format(n=config.MIN_CONTEXT))
        return None
    return min(n, config.MAX_CONTEXT)


_START_OVER = object()      # _after_stt_failure：使用者要重新輸入網址和金鑰


def _after_stt_failure(ask, out):
    """語音辨識測試沒過之後怎麼辦（不問的話，清單上只有一個模型時只能一直重試同一個，離不開）。
    回傳 None：重新選；模型名稱：改試那一個；_START_OVER：重新輸入網址和金鑰。選離開就直接結束，什麼都不存。"""
    while True:
        text = ask(STT_NEXT).strip()
        if not text:
            return None
        if text.lower() == "r":
            return _START_OVER
        if text.lower() == "q":
            _leave()
        try:
            return config.check_model(text, "model")
        except config.ConfigError as e:
            out(f"{text}{CLAUDE_ID}" if e.reason == "claude_model" else NAME_ODD)


def _step_models(gw, ask, out, probe_stt, probe_chat):
    """回傳（SttConfig, ChatConfig 或 None）；使用者要重新輸入網址和金鑰時回傳 None。"""
    try:
        models = probe.list_models(gw)
    except GatewayError as e:
        if e.kind not in ("not_found", "bad_json"):
            out(FAILED.format(sentence=e))
            if ask(SETUP_RETRY).strip().lower() == "r":
                return None
            _leave()
        models = []
    if models:
        out(LIST_OK.format(n=len(models)))
    else:
        out(LIST_NONE)

    model = None
    while True:
        if model is None:
            model = _pick_stt(models, ask, out)
        t0 = time.monotonic()
        try:
            stt_cfg, _tried = probe_stt(gw, SttConfig(model=model))
        except Exception as e:
            out(STT_BAD.format(sentence=_sentence(e)))
            model = _after_stt_failure(ask, out)
            if model is _START_OVER:
                return None
            continue
        out(STT_OK.format(sec=_seconds(time.monotonic() - t0)))
        break

    blocked: list[str] = []        # 回覆說自己是 Claude 的模型：不能再選
    while True:
        model = _pick_chat(models, ask, out, blocked)
        if model is None:
            return stt_cfg, None
        latch = ClaudeLatch()      # 每試一個模型用一個新的
        t0 = time.monotonic()
        try:
            found = probe_chat(gw, ChatConfig(model=model, summary_model="", context_tokens=config.MIN_CONTEXT,
                                              thinks=True), guard=latch)
        except Exception as e:
            if latch.tripped:
                out(SETUP_CLAUDE_REPLY)
                blocked.append(model)
            else:
                out(CHAT_BAD.format(sentence=_sentence(e)))
            continue
        if latch.tripped:
            out(SETUP_CLAUDE_REPLY)
            blocked.append(model)
            continue
        ms = found.get("ms")
        out(CHAT_OK.format(sec=_seconds(ms / 1000 if type(ms) in (int, float) else time.monotonic() - t0)))
        if found.get("weak"):
            out(SETUP_JSON_WEAK)
        if found.get("thinks"):
            out(SETUP_THINKS)
        context = _context(models, model, ask, out)
        if context is None:
            continue
        chat_cfg = ChatConfig(model=model, summary_model="", context_tokens=context, json_mode=found["json_mode"],
                              thinking_off=found["thinking_off"], thinks=bool(found["thinks"]))
        if context < SHORT_CONTEXT:
            minutes = max(0, (config.summary_input_limit(chat_cfg) - 2500) // 280)
            out(SETUP_SHORT_CONTEXT.format(minutes=minutes, ask_minutes=config.ask_chars(chat_cfg) // 280))
        return stt_cfg, chat_cfg


# ---- 步驟 4：存檔 ----
def _as_dict(base_url: str, allow_http: bool, data_dir: str, stt_cfg: SttConfig, chat_cfg: ChatConfig | None) -> dict:
    d: dict = {"version": 1, "gateway": base_url, "allow_http": allow_http, "port": config.DEFAULT_PORT,
               "data_dir": data_dir,
               "stt": {"model": stt_cfg.model, "response_format": stt_cfg.response_format, "mime": stt_cfg.mime,
                       "send_language": stt_cfg.send_language, "send_prompt": stt_cfg.send_prompt,
                       "timeout_sec": stt_cfg.timeout_sec}}
    if chat_cfg is not None:
        d["chat"] = {"model": chat_cfg.model, "summary_model": chat_cfg.summary_model,
                     "context_tokens": chat_cfg.context_tokens, "json_mode": chat_cfg.json_mode,
                     "thinking_off": chat_cfg.thinking_off, "thinks": chat_cfg.thinks,
                     "timeout_sec": chat_cfg.timeout_sec}
    return d


def _step_save(ask, out, target: Path, base_url: str, allow_http: bool, key: secret.Secret,
               stored: secret.Secret | None, kept: bool, stt_cfg: SttConfig, chat_cfg: ChatConfig | None,
               dev: bool = False) -> None:
    # 平常是設定檔旁邊的 data。--dev 的設定檔可能就放在專案資料夾裡，那裡的 data 是家用版放會議的地方：用另一個名字
    default = target.parent / ("desk-data" if dev else "data")
    out("")
    out(STEP4)
    out(DATA_WHERE.format(folder=default))
    while True:
        text = ask(ASK_DATA).strip().strip('"').strip()
        d = _as_dict(base_url, allow_http, text or str(default), stt_cfg, chat_cfg)
        try:
            config.parse(d, target)
            break
        except config.ConfigError as e:
            if e.reason == "onedrive":
                out(SETUP_ONEDRIVE)
            elif e.reason == "bad_data_dir":
                out(SETUP_BAD_DIR)
            elif e.reason == "home_data":
                out(SETUP_HOME_DATA)
            else:
                out(SETUP_SAVE_FAILED.format(reason=e.detail, dir=target.parent))
                _leave()

    origin = config.split_base(base_url)[0]
    key_saved = False
    try:
        if not kept:
            secret.save(origin, key)       # 先存金鑰
            key_saved = True
        config.save(d, target)             # 再寫設定檔
    except BaseException as e:
        if key_saved:                      # 設定檔沒寫成：剛存的金鑰收回（原本就有的放回去）
            try:
                if stored is not None:
                    secret.save(origin, stored)
                else:
                    secret.delete(origin)
            except secret.VaultError:
                pass
        if isinstance(e, OSError):
            reason = type(e).__name__
        elif isinstance(e, config.ConfigError):
            reason = e.detail
        elif isinstance(e, secret.VaultError):
            reason = str(e)
        else:
            raise
        out(SETUP_SAVE_FAILED.format(reason=reason, dir=target.parent))
        _leave()


def run(*, ask=input, ask_secret=getpass.getpass, out=print, make_gateway=None, probe_stt=None, probe_chat=None,
        home_key=None, path: Path | None = None, dev: bool = False) -> config.DeskConfig:
    """跑一次設定精靈，回傳存好的設定。

    ask(提示) → 使用者輸入的一行；ask_secret(提示) → 看不到字的輸入；out(一行字)。
    make_gateway(base_url, key, allow_http)：不給就是 gateway.from_parts。
    probe_stt(gw, SttConfig) →（SttConfig, 試過的送法）；probe_chat(gw, ChatConfig, guard=ClaudeLatch) → dict
    （json_mode、thinking_off、thinks、weak、ms、tried）。不給就是 stt.probe、chat.probe。
    home_key() → {"configured": 這台電腦有沒有 Claude 的金鑰}；不給就是 _home_key_status。
    path：設定檔要寫到哪裡，不給就是 config.config_path()。dev：見這個檔最上面的說明。

    不設定就離開的情況用 SystemExit：這台電腦有 Claude 的金鑰、或 --dev 沒設好環境變數是 78，使用者選擇離開、存檔失敗是 1。
    按 Ctrl+C（KeyboardInterrupt）照原樣往外丟。這幾種情況都不會留下設定檔或金鑰。"""
    for line in INTRO:
        out(line)
    target = _target(path, dev, out)
    if not dev:
        status = (home_key if home_key is not None else _home_key_status)()
        if status.get("configured"):
            out(SETUP_HOME_PC)
            sys.exit(EXIT_CONFIG)
    if make_gateway is None:
        from . import gateway
        make_gateway = gateway.from_parts
    if probe_stt is None:
        from . import stt
        probe_stt = stt.probe
    if probe_chat is None:
        from . import chat
        probe_chat = chat.probe

    while True:
        base_url, allow_http = _step_url(ask, out)
        origin, host = config.split_base(base_url)
        key, stored, kept = _step_key(ask_secret, out, origin)
        out("")
        out(STEP3)
        out(CONNECTING.format(host=host))
        gw = make_gateway(base_url, key, allow_http)
        try:
            picked = _step_models(gw, ask, out, probe_stt, probe_chat)
        finally:
            gw.close()
        if picked is not None:
            break
    stt_cfg, chat_cfg = picked
    _step_save(ask, out, target, base_url, allow_http, key, stored, kept, stt_cfg, chat_cfg, dev)
    out(DONE)
    return config.load(target)
