"""公司小程式版的語音辨識：一句聲音包成一個 WAV，送到公司的模型服務辨識。

和家用的 whisper_asr.Recognizer 是同一個用法：recognize(audio) -> (文字, info)，所以收音、切句、過濾、存檔都不用改。
不同的地方：
- 聲音和會前列的專有名詞會離開這台電腦（sends_data = True）。專有名詞放在 prompt 裡跟著每一句送出去；
  之後要做「自動學名詞」，只要把詞放進這場會議的 hotwords，這裡不用改。
  模型服務不收 prompt 的話專有名詞就送不出去：實際有沒有送，照實記進會議資料（bind_meeting、meta 的 hotwords_sent），
  面板的「資料去向」和匯出看的是這筆紀錄，不是「有沒有列專有名詞」。
- 模型服務不收的參數，執行中自動少送（Dialect）：只會往「少送一點」改，改了就用到程式結束，不寫回設定檔。
- 開會中（__call__）：暫時性的錯誤只重試一次；連續失敗就先停 30 秒不送（斷路器），那幾句標成「辨識失敗，會後可補做」，
  不讓後面的句子排隊等一個不會回應的服務。
- 補做辨識（patient）：不看斷路器，遇到「太頻繁」「連不上」就等一下再試，按一次就能補完。
- 模型憑空產生的句子：服務不給信心數字時，自己算重複程度（local_compression_ratio），另外擋兩種
  （extra_reject：把提示唸回來、短短的聲音卻有一大串字）。其餘的過濾還是 whisper_asr.check 那一套。
- 中文會議的結果一律轉成台灣的繁體寫法（zh_tw.to_tw）。

這個模組不開任何連線：連線只在 gateway.py。這裡拿到的 gateway 只要有 transcribe()、base_url、origin 就行
（測試用 tests/helpers/desk.py 的 StubGateway）。錯誤一律是 shared.GatewayError，訊息是固定的句子。
"""
from __future__ import annotations

import dataclasses
import io
import logging
import math
import re
import threading
import time
import wave
import zlib

import numpy as np

from . import zh_tw
from .shared import GatewayError, Reply, SttConfig

log = logging.getLogger("meeting_tool.desk.stt")

SR = 16000
STT_STEPPED = "公司的語音辨識不接受「{what}」，這次執行已經改用它接受的送法。"
TERMS_META = "hotwords_sent"   # 會議資料裡：專有名詞有沒有跟著語音送出去。1 都有、part 只有一部分的句子、0 沒有（dest.asr_terms 讀它）
TERMS_NOT_SENT = "公司的語音辨識不接受專有名詞：這場的專有名詞不會跟著語音送去辨識，這些詞可能會寫錯（會後摘要還是照這些寫法）。"
TERMS_DROPPED = "公司的語音辨識不接受專有名詞：這場接下來的句子不會再帶著專有名詞送去辨識，這些詞可能會寫錯（會後摘要還是照這些寫法）。"
PROMPT_ZH = "以下是繁體中文的會議內容。"
PROMPT_ZH_TERMS = "以下是繁體中文的會議內容。會提到：{hotwords}。"
PROMPT_EN_TERMS = "Meeting transcript. Terms: {hotwords}."

VERBOSE, JSON = "verbose_json", "json"
WAV, OCTET = "audio/wav", "application/octet-stream"

MAX_STEPS = 4              # 同一句最多因為「參數不收」改送法幾次
PROBE_REQUESTS = 6         # 啟動檢查、設定精靈的測試最多送幾次
LIVE_FLOOR_SEC = 10.0      # 開會中一句最少等這麼久
LIVE_SPEED = 3.0           # ……最多等到聲音長度的幾倍（比這更慢的服務本來就跟不上會議）
RETRY_WITHIN_SEC = 10.0    # 第一次不到這麼久就失敗才重試（已經等很久的再試一次，後面的句子全都要跟著等）
RETRY_WAIT_SEC = 0.5
RATE_WAIT_MAX_SEC = 5.0    # 開會中遇到「太頻繁」最多等這麼久再試
BREAKER_FAILS = 3          # 連續幾句失敗就先停
BREAKER_TIMEOUTS = 2       # 連續幾句等到逾時就先停
BREAKER_SEC = 30.0         # 停多久之後再拿一句試試看
BREAKER_AT_ONCE = frozenset({"auth", "not_found", "cert", "redirect", "html", "blocked"})   # 再送也一樣的錯：一次就停
PATIENT_TIMEOUT_SEC = 60.0                      # 補做、測試：模型可能剛被卸載，第一次回答很慢
PATIENT_RATE_WAITS = (2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0)   # 「太頻繁」又沒說要等多久：最多 8 次
PATIENT_WAITS = (2.0, 5.0, 10.0)                # 逾時、連不上、服務出錯：最多 4 次
PATIENT_KINDS = frozenset({"timeout", "network", "server"})
DENSE_MIN_SEC = 0.5
DENSE_CJK_PER_SEC = 12.0   # 沒有人一秒講得出這麼多字：是模型編的
DENSE_CHARS_PER_SEC = 40.0
ECHO_MIN_CHARS = 4

_BARE = re.compile(r"[\s\W_]+")
_SPACE = re.compile(r"\s+")


# ---- 這個模型服務收哪些參數 ----
class Dialect:
    """這個模型服務的語音辨識收哪些參數。整個程式共用一份（app.py 建立），執行中只會往「少送一點」的方向改。"""

    def __init__(self, stt: SttConfig):
        self._lock = threading.Lock()
        self.response_format: str = stt.response_format
        self.mime: str = stt.mime
        self.send_language: bool = bool(stt.send_language)
        self.send_prompt: bool = bool(stt.send_prompt)
        self.send_temperature: bool = True

    def _step(self, hint: str) -> str | None:
        if hint == "prompt" and self.send_prompt:
            self.send_prompt = False
            return "prompt"
        if hint == "language" and self.send_language:
            self.send_language = False
            return "language"
        if hint == "temperature" and self.send_temperature:
            self.send_temperature = False
            return "temperature"
        if hint == "response_format" and self.response_format == VERBOSE:
            self.response_format = JSON
            return VERBOSE
        if hint == "content-type" and self.mime == WAV:
            self.mime = OCTET
            return WAV
        return None

    def step(self, hint: str) -> str | None:
        """模型服務說不收 hint 這個參數：改掉那一項，回傳被拿掉的東西的名稱；沒有可以改的是 None。"""
        with self._lock:
            return self._step(hint)

    def step_blind(self) -> str | None:
        """模型服務拒絕了卻沒說是哪個參數（只有測試連線時才這樣猜）：照固定的順序改下一項，全部改完了是 None。
        順序：prompt、response_format、content-type，最後 language 和 temperature 一起。"""
        with self._lock:
            for hint in ("prompt", "response_format", "content-type"):
                label = self._step(hint)
                if label is not None:
                    return label
            both = [x for x in (self._step("language"), self._step("temperature")) if x is not None]
            return "+".join(both) or None

    def snapshot(self) -> tuple:
        with self._lock:
            return (self.response_format, self.mime, self.send_language, self.send_prompt, self.send_temperature)

    def restore(self, snap: tuple) -> None:
        with self._lock:
            self.response_format, self.mime, self.send_language, self.send_prompt, self.send_temperature = snap

    def as_config(self, base: SttConfig) -> SttConfig:
        """現在的送法寫成設定（設定精靈存檔用）。temperature 不在設定檔裡：每次啟動重新試。"""
        fmt, mime, language, prompt, _ = self.snapshot()
        return dataclasses.replace(base, response_format=fmt, mime=mime, send_language=language, send_prompt=prompt)


def _describe(snap: tuple, prompt_sent: bool) -> str:
    """一次請求的送法，給人看的短標籤，例如 verbose_json+prompt、json、json+octet-stream。"""
    fmt, mime, language, _, temperature = snap
    return (fmt + ("+prompt" if prompt_sent else "") + ("+octet-stream" if mime == OCTET else "")
            + ("" if language else "-language") + ("" if temperature else "-temperature"))


# ---- 送出去的東西 ----
def wav_bytes(audio: "np.ndarray") -> bytes:
    """16 kHz、單聲道、16 位元的 WAV。超出 -1 到 1 的截掉。"""
    a = np.nan_to_num(np.asarray(audio, dtype=np.float32).reshape(-1), nan=0.0, posinf=1.0, neginf=-1.0)
    pcm = np.round(np.clip(a, -1.0, 1.0) * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def build_prompt(language: str, hotwords: str | None) -> str:
    """給辨識模型的提示：中文會議固定有一句（讓它寫繁體），有專有名詞就接在後面；英文會議沒有名詞就不送。
    hotwords 是 whisper_asr.make_hotwords 組好的那個字串（詞之間用空白隔開）。"""
    hw = (hotwords or "").strip()
    if language == "en":
        return PROMPT_EN_TERMS.format(hotwords=hw) if hw else ""
    return PROMPT_ZH_TERMS.format(hotwords=hw) if hw else PROMPT_ZH


def estimate_prompt_tokens(text: str) -> int:
    """專有名詞大約幾個 token：中文字一個算 2，其他字 3 個算 1。
    家用版是用辨識模型自己的 tokenizer 算；公司的會議電腦沒有那個檔，只能估（create_app 的 hotword_counter）。"""
    text = (text or "").strip()
    cjk = len(zh_tw.CJK_CHAR.findall(text))
    return 2 * cjk + math.ceil((len(text) - cjk) / 3)


def test_audio() -> "np.ndarray":
    """測試連線用的聲音：2 秒，很小的雜訊加一個 440 Hz 的音，沒有人聲。每次都一樣，不含任何會議內容。"""
    n = 2 * SR
    noise = np.random.default_rng(20261224).normal(0.0, 0.002, n)
    tone = 0.05 * np.sin(2.0 * np.pi * 440.0 * np.arange(n) / SR)
    return (noise + tone).astype(np.float32)


test_audio.__test__ = False   # 名字是 test 開頭，但不是測試（tests 匯入這個模組時 pytest 不要收它）


# ---- 讀回覆 ----
def local_compression_ratio(text: str) -> float:
    """文字壓縮前後的大小比（和 Whisper 自己算的一樣）：一直重複同一句的，這個數字會很高。空的是 1.0。"""
    raw = text.encode("utf-8")
    return len(raw) / len(zlib.compress(raw)) if raw else 1.0


def _number(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def parse_reply(reply: Reply, response_format: str) -> tuple[str, dict]:
    """模型服務的回覆 → （文字, 信心數字）。看不懂的回覆丟 GatewayError("bad_json")。

    有 segments 而且帶數字（verbose_json）：avg_logprob 取平均、no_speech_prob 和 compression_ratio 取最大，
    和家用的 Recognizer 同一個算法，conf 是 True。沒有（response_format=json 一定沒有）：兩個機率都是 0、conf 是 False，
    whisper_asr.check 裡看機率的那幾條就不會動。compression_ratio 一律再和自己算的比，取大的，「一直重複」那條才擋得住。
    看的是回覆裡實際有什麼，不是當初要的格式（response_format 留著，之後有別的格式時用）。"""
    obj = reply.json
    if not isinstance(obj, dict) or not isinstance(obj.get("text"), str):
        raise GatewayError("bad_json", status=reply.status)
    text = obj["text"].strip()
    segs = obj.get("segments")
    segs = [s for s in segs if isinstance(s, dict)] if isinstance(segs, list) else []
    logprob = [x for x in (_number(s.get("avg_logprob")) for s in segs) if x is not None]
    no_speech = [x for x in (_number(s.get("no_speech_prob")) for s in segs) if x is not None]
    ratio = [x for x in (_number(s.get("compression_ratio")) for s in segs) if x is not None]
    conf = bool(logprob)
    ms = _number(reply.ms)
    info = {
        "avg_logprob": round(sum(logprob) / len(logprob), 3) if conf else 0.0,
        "no_speech_prob": round(max(no_speech, default=0.0), 3) if conf else 0.0,
        "compression_ratio": round(max(max(ratio, default=0.0), local_compression_ratio(text)), 2),
        "proc_ms": int(ms) if ms is not None else 0,
        "conf": conf,
    }
    return text, info


def _bare(text: str) -> str:
    return _BARE.sub("", text.lower())


def extra_reject(text: str, prompt: str, dur: float, language: str) -> str | None:
    """模型憑空產生的句子裡，whisper_asr.check 擋不到的兩種。回傳濾掉的原因，None 是保留。
    - prompt_echo：去掉空白和標點之後至少 4 個字，而且整句都在提示裡（安靜時模型會把提示「聽」成內容）。
    - too_dense：半秒以上的聲音，每秒超過 12 個中文字，或每秒超過 40 個字。
    之後的「很短又不是中文的句子」也加在這裡（language 現在還沒用到）。"""
    t = _bare(text)
    if len(t) >= ECHO_MIN_CHARS and t in _bare(prompt):
        return "prompt_echo"
    if dur >= DENSE_MIN_SEC:
        cjk = len(zh_tw.CJK_CHAR.findall(text))
        if cjk / dur > DENSE_CJK_PER_SEC or len(_SPACE.sub("", text)) / dur > DENSE_CHARS_PER_SEC:
            return "too_dense"
    return None


# ---- 辨識 ----
class GatewayRecognizer:
    """一句聲音 → 文字與信心指標，送到公司的模型服務辨識。

    language、hotwords 由伺服器在每場會議開始時設好（App.get_recognizer）；reset() 也是那時候呼叫。
    client 就是 gateway：dest.host_of 讀 client.base_url，dest.of 讀 client.origin。"""

    provider = "gateway"
    sends_data = True
    clears_error = True    # whisper_asr.ASRWorker：下一句辨識成功，就把畫面上的「辨識錯誤」收掉

    def __init__(self, gateway, stt: SttConfig, *, dialect: Dialect, language: str = "zh",
                 clock=time.monotonic, sleep=time.sleep):
        self.client = gateway
        self.stt = stt
        self.dialect = dialect
        self.name: str = stt.model
        self.language: str = language
        self._bound: tuple | None = None       # 這場會議的（會議資料, 推送）：專有名詞中途送不出去時要記下來、說一聲
        self.hotwords = None
        self.clock = clock
        self.sleep = sleep
        self._lock = threading.Lock()
        self._fails = 0                        # 連續幾句失敗
        self._timeouts = 0                     # 連續幾句是逾時
        self._open_until: float | None = None  # 斷路器開著：這個時間之前不送
        self._last_kind = "network"

    # ---- 專有名詞實際有沒有送出去 ----
    @property
    def hotwords(self) -> str | None:
        return self._hotwords

    @hotwords.setter
    def hotwords(self, value: str | None) -> None:
        """每場會議、每次補做開始和結束時伺服器都會設這一項：上一場接著的會議資料到這裡就放掉，不會記到別場去。"""
        self._hotwords = value
        self._bound = None

    @property
    def sends_terms(self) -> bool:
        """現在送出去的句子會不會帶著專有名詞：要有列，而且模型服務收 prompt。"""
        return bool((self._hotwords or "").strip()) and self.dialect.send_prompt

    def bind_meeting(self, store, publish=None, status: dict | None = None, *, recovering: bool = False) -> None:
        """這場會議開始（build.build_live）、這場的補做辨識開始（server，recovering=True）時呼叫，在設好 hotwords 之後。
        把「專有名詞實際有沒有跟著語音送出去」記進會議資料（TERMS_META），之後中途送不出去了也會改這筆、推送一則說明。
        status 是開會中給面板的狀態：多一個 terms_sent。沒有列專有名詞的會議什麼都不記、什麼都不加。"""
        if not (self._hotwords or "").strip():
            return
        now = self.sends_terms
        was = store.meta().get(TERMS_META)
        if recovering:   # 補做：只會多送，不會讓開會時送過的變成沒送。沒有紀錄的舊會議當成開會時有送
            value = "part" if was == "0" and now else (was or "1")
        else:
            value = "1" if now else "0"
        if value != was:
            store.set_meta(TERMS_META, value)
        if status is not None:
            status["terms_sent"] = value != "0"
        if not now and not recovering and publish is not None:
            publish({"type": "notice", "message": TERMS_NOT_SENT})
        self._bound = (store, publish) if now else None

    def _terms_dropped(self) -> None:
        """接著會議資料、以為專有名詞會跟著送，這一句卻不帶了（模型服務說不收 prompt）：照實改紀錄、說一聲。只做一次。"""
        bound, self._bound = self._bound, None
        if bound is None:
            return
        store, publish = bound
        try:
            if store.meta().get(TERMS_META) == "1":
                store.set_meta(TERMS_META, "part")
            if publish is not None:
                publish({"type": "notice", "message": TERMS_DROPPED})
        except Exception:   # 會議資料剛好關了：辨識照常，不能因為記不下這一筆就丟掉這一句
            log.exception("記不下「專有名詞沒有再送出去」")

    # ---- 斷路器 ----
    def reset(self) -> None:
        """關上斷路器、失敗次數歸零。每場會議、每次補做辨識開始時伺服器會呼叫。"""
        with self._lock:
            self._fails = self._timeouts = 0
            self._open_until = None

    def _enter(self) -> bool:
        """斷路器開著而且時間還沒到：不送，直接丟上一次那種錯。時間到了：這一句拿來試（回傳 True）。"""
        with self._lock:
            if self._open_until is None:
                return False
            if self.clock() < self._open_until:
                raise GatewayError(self._last_kind)
            return True

    def _failed(self, kind: str, trial: bool) -> None:
        with self._lock:
            self._last_kind = kind
            self._fails += 1
            self._timeouts = self._timeouts + 1 if kind == "timeout" else 0
            if (trial or kind in BREAKER_AT_ONCE or self._fails >= BREAKER_FAILS
                    or self._timeouts >= BREAKER_TIMEOUTS):
                self._open_until = self.clock() + BREAKER_SEC
                log.info("語音辨識連續失敗（%s），%d 秒內的句子先不送", kind, int(BREAKER_SEC))

    # ---- 開會中 ----
    def __call__(self, audio: "np.ndarray") -> tuple[str, dict]:
        trial = self._enter()
        try:
            out = self._live(audio)
        except GatewayError as e:
            self._failed(e.kind, trial)
            raise
        self.reset()
        return out

    def _live(self, audio: "np.ndarray") -> tuple[str, dict]:
        dur = len(audio) / SR
        timeout = min(float(self.stt.timeout_sec), max(LIVE_FLOOR_SEC, LIVE_SPEED * dur))
        t0 = self.clock()
        try:
            return self._once(audio, timeout)
        except GatewayError as e:
            if not e.transient or self.clock() - t0 >= RETRY_WITHIN_SEC:
                raise
            # 辨識只有一條執行緒：等太久，後面每一句都跟著晚
            wait = min(e.retry_after or 1.0, RATE_WAIT_MAX_SEC) if e.kind == "rate_limit" else RETRY_WAIT_SEC
        self.sleep(wait)
        return self._once(audio, timeout)

    # ---- 補做辨識 ----
    def patient(self, audio: "np.ndarray") -> tuple[str, dict]:
        """補做辨識用：live.recover 一句接一句呼叫，第一個例外就整個停掉，所以這裡自己等、自己重試。
        不看斷路器（順便關上）；「太頻繁」照服務說的秒數等，最多 8 次；逾時、連不上、服務出錯最多 4 次；
        其他的錯（金鑰不對、網址不對）等也沒用，馬上丟出去。"""
        self.reset()
        timeout = max(float(self.stt.timeout_sec), PATIENT_TIMEOUT_SEC)
        rate = other = 0
        while True:
            try:
                return self._once(audio, timeout)
            except GatewayError as e:
                if e.kind == "rate_limit":
                    if rate >= len(PATIENT_RATE_WAITS):
                        raise
                    wait = e.retry_after if e.retry_after is not None else PATIENT_RATE_WAITS[rate]
                    rate += 1
                elif e.kind in PATIENT_KINDS:
                    if other >= len(PATIENT_WAITS):
                        raise
                    wait = PATIENT_WAITS[other]
                    other += 1
                else:
                    raise
            self.sleep(wait)

    # ---- 送一句（含「參數不收就少送一點」）----
    def _once(self, audio: "np.ndarray", timeout: float, *, blind: bool = False, limit: int = MAX_STEPS + 1,
              tried: list[str] | None = None, stepped: list[str] | None = None) -> tuple[str, dict]:
        """送這一句，回傳（文字, info）。模型服務說某個參數不收（bad_request 而且指得出是哪個）：改掉共用的 Dialect，
        同一句馬上再送，不算重試；最多送 limit 次。blind：指不出來時照固定順序猜（只有 probe 用）。
        tried：每次送法的標籤記在這裡。stepped：有給就把改掉的項目記在裡面、先不寫記錄（probe 成功了才寫）。"""
        audio = np.asarray(audio)
        wav = wav_bytes(audio)
        dur = len(audio) / SR
        sent = 0
        while True:
            snap = self.dialect.snapshot()
            fmt, mime, send_language, send_prompt, send_temperature = snap
            prompt = build_prompt(self.language, self.hotwords) if send_prompt else ""
            if not send_prompt and self._bound is not None:
                self._terms_dropped()
            fields: dict[str, str] = {"model": self.stt.model}
            if send_temperature:
                fields["temperature"] = "0"
            fields["response_format"] = fmt
            if send_language:
                fields["language"] = str(self.language)
            if prompt:
                fields["prompt"] = prompt
            if tried is not None:
                tried.append(_describe(snap, bool(prompt)))
            sent += 1
            try:
                reply = self.client.transcribe(wav, fields, mime=mime, timeout=timeout)
            except GatewayError as e:
                if e.kind != "bad_request" or sent >= limit or not self._step_down(e.hint, fields, snap, blind, stepped):
                    raise
                continue
            return self._finish(reply, fmt, prompt, dur)

    def _step_down(self, hint: str, fields: dict, snap: tuple, blind: bool, stepped: list[str] | None) -> bool:
        """照模型服務指的參數改送法。有改（或別的執行緒剛好已經改了）回傳 True：同一句用新的送法再送。"""
        named = hint in ("response_format", "content-type") or hint in fields   # 只認這次真的有送的參數
        label = self.dialect.step(hint) if named else None
        if label is None and named and self.dialect.snapshot() != snap:
            return True
        if label is None and blind:
            label = self.dialect.step_blind()
        if label is None:
            return False
        for what in label.split("+"):
            if stepped is not None:
                stepped.append(what)
            else:
                log.warning(STT_STEPPED.format(what=what))
        return True

    def _finish(self, reply: Reply, response_format: str, prompt: str, dur: float) -> tuple[str, dict]:
        text, info = parse_reply(reply, response_format)
        text = text.strip()
        converted = False
        if self.language == "zh":
            tw = zh_tw.to_tw(text)
            converted = tw != text
            text = tw
        info["converted"] = converted
        reason = extra_reject(text, prompt, dur, self.language)
        if reason:
            info["reject"] = reason   # whisper_asr.check 看到這一欄就照這個原因濾掉
        return text, info


# ---- 測試連線（設定精靈、啟動檢查、--check）----
def probe(gateway, stt: SttConfig, *, dialect: Dialect | None = None) -> tuple[SttConfig, list[str]]:
    """用固定的測試聲音辨識一次，找出這個模型服務收哪種送法。回傳（實際可用的設定, 每次試的送法）。

    送出去的只有 test_audio() 和固定的提示，沒有會議內容，也沒有使用者或電腦的名稱。
    只有這裡會「猜」：服務拒絕卻沒說是哪個參數時，照固定順序一項一項拿掉再試，最多送 6 次。
    連不上、金鑰不對、網址不對這類的錯和送法無關：不猜，直接把那個錯丟出去。
    失敗的話共用的 dialect 會改回原樣，不會留在拿掉一半的狀態。回覆是空的也算通過（測試聲音裡沒有人說話）。
    dialect 有給（啟動檢查給的是整個程式共用的那一份）：找到的送法馬上生效，開會時不必再試一次。"""
    d = dialect if dialect is not None else Dialect(stt)
    before = d.snapshot()
    rec = GatewayRecognizer(gateway, stt, dialect=d, language="zh")
    tried: list[str] = []
    stepped: list[str] = []
    try:
        rec._once(test_audio(), max(float(stt.timeout_sec), PATIENT_TIMEOUT_SEC), blind=True, limit=PROBE_REQUESTS,
                  tried=tried, stepped=stepped)
    except BaseException:
        d.restore(before)
        raise
    for what in stepped:
        log.warning(STT_STEPPED.format(what=what))
    return d.as_config(stt), tried
