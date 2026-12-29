"""公司小程式版：把各個部分接成一個程式。

面板、會議流程、存檔都是家用版的那一份（server.create_app）；這裡只做三件事：
- parts()：整個程式只有一份、所有連到公司模型服務的物件共用的東西（「回覆是 Claude」的開關、語音辨識和對話各自的送法）。
- factories()：create_app 要的每一個來源，全部換成走公司的模型服務的：語音辨識、分析和翻譯、會後摘要、金鑰狀態、
  專有名詞長度的估算、語音偵測（不經過 faster-whisper）、畫面擷取（關掉）。收音還是這台電腦的 capture.py。
- health()：啟動時和 --check 做的檢查。只送固定的測試內容（一段 2 秒的合成聲音、一句測試提示），沒有會議內容；
  模型服務不收的參數在這裡先改掉，名稱背後其實是 Claude 的模型在這裡就扳下開關，都在開會之前發現。

這個檔不開任何連線（gw 是呼叫的人給的 desk.gateway.Gateway 或測試的替身），也不讀寫設定檔、不碰金鑰的內容。
meeting_tool.server 不會匯入這個檔。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from .. import server
from ..analyzer import BadOutput, Transient
from . import chat, probe, secret, stt, vad
from .shared import CLAUDE_REPLY, CLAUDE_STOPPED, SETUP_HOW, ClaudeLatch, DeskRefused, GatewayError

log = logging.getLogger("meeting_tool.desk")

# 啟動時印在主控台的句子
TITLE = "會議助手・公司小程式版"
WHERE_BOTH = "語音和逐字稿只會送到：{origin}（語音辨識 {stt}；分析 {chat}）"
WHERE_STT = "語音和逐字稿只會送到：{origin}（語音辨識 {stt}；沒有設定分析）"
DATA_AT = "會議資料放在這台電腦：{data_dir}"
DESK_HTTP_LINE = "注意：這個網址沒有加密（http）。金鑰和會議內容在公司網路上是明碼傳送。"
CHECKING = "正在檢查公司的模型服務……"
GW_LABEL = "公司的模型服務"
STT_LABEL = "語音辨識（{model}）"
CHAT_LABEL = "分析（{model}）"
SUMMARY_LABEL = "會後摘要（{model}）"   # 會後摘要另外設了一個模型時才有這一行
# 只有摘要用的那個模型回報是 Claude：開關是整個程式共用的，所以分析、翻譯、提問也一起停了，要講清楚是哪個名稱要換
SUMMARY_CLAUDE = ("公司的模型服務回報這次是 Claude 回答的。這次執行已經停用分析、翻譯、提問和摘要"
                  "（分析用的模型也一起停了）。要換掉的是會後摘要的模型（設定檔裡的 chat.summary_model）；"
                  "重新設定一次，會後摘要就會改用分析的那個模型：" + SETUP_HOW)
USABLE = "可以用"
GW_DOWN = "{label}：現在連不上（{sentence}）。面板還是會開，連上公司網路之後就能用。"
GW_DOWN_CHECK = "{label}：現在連不上（{sentence}）"
ITEM_OK = "{label}：{sentence}"
ITEM_BAD = "{label}：現在不能用（{sentence}）"
ODD_ERROR = "程式出了問題（{name}）"
STEP_HINT = "每次啟動都看到上面這行的話，重新設定一次就會記住：" + SETUP_HOW


@dataclass
class Parts:
    """整個程式只有一份、所有連到模型服務的物件共用的東西。"""
    latch: ClaudeLatch                      # 有一次回覆說自己是 Claude 就扳下來，之後分析、翻譯、提問、摘要都不再送
    stt_dialect: "stt.Dialect"              # 語音辨識現在的送法（模型服務不收的參數，執行中會少送）
    chat_dialect: "chat.Dialect | None"     # 對話現在的送法；沒有設定分析用的模型是 None


def parts(cfg) -> Parts:
    """建立共用的那一份。整個程式只呼叫一次（__main__ 呼叫；make_app 沒拿到的時候自己呼叫）。"""
    return Parts(latch=ClaudeLatch(), stt_dialect=stt.Dialect(cfg.stt),
                 chat_dialect=chat.Dialect(cfg.chat) if cfg.chat is not None else None)


_new_parts = parts   # make_app、factories 的參數也叫 parts：在裡面用這個名字拿函式


def factories(cfg, gw, parts: Parts) -> dict:
    """create_app 要的每一個來源：辨識、分析、摘要、金鑰狀態、專有名詞長度、語音偵測、畫面（關掉）。

    分析和摘要的來源每場會議、每次按摘要、每次補做之後都會被伺服器再呼叫一次；每次做出來的物件都拿著同一份
    parts，所以「回覆是 Claude」只要發生過一次，之後做出來的物件一樣不會送出任何東西。"""

    def recognizer_factory(language: str):
        return stt.GatewayRecognizer(gw, cfg.stt, dialect=parts.stt_dialect, language=language)

    def usable() -> None:
        if cfg.chat is None:
            raise DeskRefused(server.DESK_NO_CHAT)
        if parts.latch.tripped:   # 開關已經扳下來：什麼都不會送出（和「這一次的回覆是 Claude」不同的句子）
            raise DeskRefused(CLAUDE_STOPPED)

    def cloud_factory():
        usable()
        llm = chat.GatewayLLM(gw, cfg.chat, guard=parts.latch, dialect=parts.chat_dialect)
        llm.transcript_chars = cfg.ask_chars     # 提問時逐字稿最多帶多少字（照模型讀得下的量算的）
        return llm, chat.GatewayTranslate(gw, cfg.chat, guard=parts.latch, dialect=parts.chat_dialect)

    def summarizer_factory():
        usable()
        return chat.GatewaySummarizer(gw, cfg.chat, guard=parts.latch, dialect=parts.chat_dialect,
                                   out_tokens=cfg.summary_out_tokens)

    def key_status() -> dict:
        """面板的「公司模型」小標籤：有沒有金鑰、連到哪一台。絕不含金鑰本身。
        stt_terms：公司的語音辨識現在收不收專有名詞（prompt）。啟動檢查或開會中發現不收就是 False，
        面板「專有名詞」的說明照這個寫，不會說成會跟著語音送出去。"""
        return {**secret.status(cfg.origin), "host": cfg.host, "desk": True, "stt_terms": bool(parts.stt_dialect.send_prompt)}

    return {"recognizer_factory": recognizer_factory, "cloud_factory": cloud_factory,
            "summarizer_factory": summarizer_factory, "hotword_counter": stt.estimate_prompt_tokens,
            "key_status": key_status, "live_kw": {"segmenter_factory": vad.segmenter_factory},
            "screen_capture": server._NoCapture()}


def make_app(cfg, gw, *, parts: Parts | None = None, port: int | None = None, token: str | None = None, **override):
    """小程式版的伺服器。override 原樣交給 create_app，可以換掉任何一個來源（測試把收音換成音檔）。
    收音裝置（devices_factory、device_probe）沒有換：就是家用版那一套（capture.py）。"""
    shared_parts = parts if parts is not None else _new_parts(cfg)
    app = server.create_app(port or cfg.port, token, desk=cfg, **{**factories(cfg, gw, shared_parts), **override})
    state = app.state.app
    # 開會中（或產生摘要時）模型的回覆回報是 Claude：面板馬上收到一則提醒，不是只有那一格狀態在變
    shared_parts.latch.on_trip = lambda: state.publish({"type": "notice", "message": CLAUDE_REPLY})
    return app


class Health(list):
    """health() 的結果：一串（項目, 可不可以用, 一句話）。stepped：這次檢查有沒有把「設定檔記得住的送法」改掉
    （重新設定一次就會記住的那幾項；記不住的，例如 temperature，不算）。"""
    stepped: bool = False


def _sentence(e: BaseException) -> str:
    """失敗的原因，一句給人看的話。本來就是寫給人看的固定句子才照用，其他的例外只說類別名稱（不帶內容）。"""
    if isinstance(e, GatewayError) or getattr(e, "plain", False):
        return str(e)
    if isinstance(e, (Transient, BadOutput)) and e.args and isinstance(e.args[0], str) and e.args[0]:
        return e.args[0]
    return ODD_ERROR.format(name=type(e).__name__)


def _checks(cfg, gw, parts: Parts, full: bool):
    """一項一項檢查，每做完一項交出（項目, 可不可以用, 一句話, 這一項有沒有改掉設定檔記得住的送法）。"""
    try:
        reachable, sentence = probe.quick(gw)
    except Exception as e:          # 不該發生；發生了也只是這一項不行，程式照常啟動
        reachable, sentence = False, _sentence(e)
    yield GW_LABEL, reachable, sentence, False
    if not reachable:
        return

    label = STT_LABEL.format(model=cfg.stt.model)
    before = parts.stt_dialect.snapshot()[:4]   # 格式、檔案類型、要不要送語言和提示（第五項 temperature 設定檔不記）
    try:
        stt.probe(gw, cfg.stt, dialect=parts.stt_dialect)
        ok, sentence = True, USABLE
    except Exception as e:
        ok, sentence = False, _sentence(e)
    yield label, ok, sentence, parts.stt_dialect.snapshot()[:4] != before

    if cfg.chat is None:
        return
    label = CHAT_LABEL.format(model=cfg.chat.model)
    separate = chat.separate_summary(cfg.chat)   # 會後摘要另外設了一個模型：它自己一行，不混在分析這一行裡
    before = parts.chat_dialect.snapshot()[:2]   # 輸出格式、關掉思考的方法（第三項是輸出上限的參數名稱，設定檔不記）
    try:
        chat.probe(gw, cfg.chat, guard=parts.latch, dialect=parts.chat_dialect, full=full, summary=not separate)
        ok, sentence = True, USABLE
    except Exception as e:
        ok, sentence = False, _sentence(e)
    if parts.latch.tripped:         # 回覆說自己是 Claude：不管這次檢查怎麼結束，這個模型都不能用
        ok, sentence = False, CLAUDE_REPLY
    yield label, ok, sentence, parts.chat_dialect.snapshot()[:2] != before

    if not separate or parts.latch.tripped:   # 分析的模型已經回報是 Claude：全部都停了，不再送任何東西
        return
    # 分析那一項過不過都問：兩個是不同的名稱。失敗也印出來，不然要等按「產生摘要」才知道
    label = SUMMARY_LABEL.format(model=cfg.chat.summary_model)
    before = parts.chat_dialect.snapshot()[:2]
    try:
        chat.probe_summary(gw, cfg.chat, guard=parts.latch, dialect=parts.chat_dialect, full=full)
        ok, sentence = True, USABLE
    except Exception as e:
        ok, sentence = False, _sentence(e)
    if parts.latch.tripped:
        ok, sentence = False, SUMMARY_CLAUDE
    yield label, ok, sentence, parts.chat_dialect.snapshot()[:2] != before


def health(cfg, gw, parts: Parts, *, full: bool = False, each=None) -> Health:
    """檢查公司的模型服務能不能用。回傳依序的（項目, 可不可以用, 一句話）；只送固定的測試內容。

    1. 連不連得上（問一次模型清單，最多 5 秒）。連不上就只回這一項，後面不做。
    2. 語音辨識：用真的辨識程式送一段固定的合成聲音（stt.probe）。
    3. 有設定分析用的模型才做：用真的分析程式送一句固定的測試提示（chat.probe）。啟動時只送分析的格式；
       full（--check）再多送一次會後摘要的格式。回覆說自己是 Claude：扳下 parts.latch，那一項的句子是 CLAUDE_REPLY。
    4. 會後摘要另外設了模型才有這一項（「會後摘要（名稱）」），第 3 項過不過都做（第 3 項回報是 Claude 除外：
       那時全部都停了）：同一句測試提示也問它一次；full 改成送會後摘要的格式（這時第 3 項就不送摘要的格式）。
       它連不上、找不到、逾時都照實寫在這一行；回覆說自己是 Claude：扳下 parts.latch，句子是 SUMMARY_CLAUDE
       （分析也跟著停了，要換的是摘要的模型）。
    模型服務不收的參數會在 2、3、4 被改掉（改在 parts 裡，之後整個程式照改過的送）。
    each：每做完一項就呼叫 each(項目, 可不可以用, 一句話, 這一項有沒有改掉送法)，主控台用它一項一項印。"""
    out = Health()
    for label, ok, sentence, stepped in _checks(cfg, gw, parts, full):
        out.append((label, ok, sentence))
        out.stepped = out.stepped or stepped
        if each is not None:
            each(label, ok, sentence, stepped)
    return out


def header(cfg) -> list[str]:
    """啟動時最前面的幾行：資料會送到哪裡、會議資料放哪裡。"""
    where = (WHERE_BOTH.format(origin=cfg.origin, stt=cfg.stt.model, chat=cfg.chat.model) if cfg.chat is not None
             else WHERE_STT.format(origin=cfg.origin, stt=cfg.stt.model))
    lines = [TITLE, where, DATA_AT.format(data_dir=cfg.data_dir)]
    if cfg.plain_http:
        lines.append(DESK_HTTP_LINE)
    return lines


def line(label: str, ok: bool, sentence: str, *, starting: bool = True) -> str:
    """health() 的一項寫成主控台的一行。starting=False 是 --check（不會開面板，所以不說「面板還是會開」）。"""
    if ok:
        return ITEM_OK.format(label=label, sentence=sentence)
    if label == GW_LABEL:
        return (GW_DOWN if starting else GW_DOWN_CHECK).format(label=label, sentence=sentence)
    if sentence in (CLAUDE_REPLY, SUMMARY_CLAUDE):   # 本身就是完整的句子，不包在「現在不能用（…）」裡
        return f"{label}：{sentence}"
    return ITEM_BAD.format(label=label, sentence=sentence)
