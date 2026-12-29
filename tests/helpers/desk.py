"""公司小程式版（meeting_tool/desk）測試共用的假物件。

這個檔最上面只匯入標準函式庫和 meeting_tool.desk.shared；其他模組（config、secret、gateway、app、server……）
都在用到的函式裡才匯入。只測語音辨識、分析或伺服器其中一塊時，不會連帶載入其他的模組。

- TEST_KEY：測試用的金鑰，一眼認得出來，可以在檔案、記錄、回應裡全文搜尋它有沒有漏出去。
- FakeVault：假的 Windows 認證管理員。use_vault() 把 desk.secret 的後端換成它。
- StubGateway：假的模型服務連線（不開任何連線），照 script() 排好的順序回覆，記下每次收到什麼。
  reply／stt_reply／chat_reply／stream_chunks／gw_error 是組回覆用的小工具。
- fake_cfg：長得像 desk.config.DeskConfig 的東西，測伺服器時不必先有設定檔。
- config_dict／write_config／load_config：暫存資料夾裡的 desk.json。
- desk_app：用音檔模擬收音、用音量切句、加速時鐘的小程式版伺服器。

連接埠：StubGateway 的網址只是字串（http://127.0.0.1:9），不會真的連。真的要綁的測試用 free_port() 取系統配的臨時連接埠，
不碰程式自己預設用的 8765、8766、8780。
"""
from __future__ import annotations

import copy
import json
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from meeting_tool.desk import shared
from meeting_tool.desk.shared import ChatConfig, GatewayError, Reply, SttConfig

TEST_KEY = "sk-desk-test-0123456789abcdefghijklmnopqrstuv"
TOKEN = "desk-t0ken"                     # 面板的通行碼（測試用）
H = {"X-Token": TOKEN}
FORBIDDEN_PORTS = (8765, 8766, 8780)   # 家用版面板、手機收音、小程式版面板預設的連接埠
STT_MODEL, CHAT_MODEL = "whisper-test", "qwen-test"


def free_port() -> int:
    """系統配的臨時連接埠（只綁 127.0.0.1，馬上放掉）。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port not in FORBIDDEN_PORTS
    return port


def wait_until(cond, sec: float = 20.0) -> bool:
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def no_home_key() -> dict:
    """這台電腦沒有 Claude 金鑰（setup.run 的 home_key= 用）。"""
    return {"configured": False, "source": None, "host": ""}


# ---- 假的 Windows 認證管理員 ----
class FakeVault:
    """keyring 後端的三個方法，內容放在 dict 裡。calls 記下每次呼叫的（方法, service, 使用者名稱），不記密碼。"""

    def __init__(self, stored: dict | None = None):
        self.data: dict[tuple[str, str], str] = dict(stored or {})
        self.calls: list[tuple[str, str, str]] = []

    def get_password(self, service: str, username: str) -> str | None:
        self.calls.append(("get", service, username))
        return self.data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.calls.append(("set", service, username))
        self.data[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.calls.append(("delete", service, username))
        if (service, username) not in self.data:   # 真的後端找不到時也是丟這個
            try:
                from keyring.errors import PasswordDeleteError
            except ImportError:   # 沒裝 keyring 的環境
                PasswordDeleteError = KeyError
            raise PasswordDeleteError("找不到這筆")
        del self.data[(service, username)]


def use_vault(monkeypatch, vault: FakeVault | None = None, *, key: str | None = None, origin: str | None = None) -> FakeVault:
    """把 desk.secret 的後端換成假的。key 有給就先存在 origin 底下（預設是 StubGateway 的位址）。"""
    from meeting_tool.desk import secret
    vault = vault if vault is not None else FakeVault()
    if key is not None:
        vault.data[(secret.SERVICE, origin or StubGateway.origin)] = key
    monkeypatch.setattr(secret, "_backend", lambda: vault)
    return vault


# ---- 組回覆用的小工具 ----
def gw_error(kind: str, **kw) -> GatewayError:
    return GatewayError(kind, **kw)


def reply(obj: dict | None = None, *, status: int = 200, text: str | None = None,
          content_type: str = "application/json", ms: int = 1) -> Reply:
    """模型服務的一次成功回覆。obj 是 JSON 物件；text 沒給就是 obj 的 JSON 文字。"""
    if text is None:
        text = json.dumps(obj, ensure_ascii=False) if obj is not None else ""
    return Reply(status=status, content_type=content_type, text=text, json=copy.deepcopy(obj), ms=ms)


def stt_reply(text: str, segments: list[dict] | None = None, **extra) -> Reply:
    """語音辨識的回覆。segments 是 verbose_json 的每一段（avg_logprob、no_speech_prob、compression_ratio……）；
    不給就是沒有這一欄（response_format=json 時就是這樣）。"""
    obj = {"text": text, **extra}
    if segments is not None:
        obj["segments"] = segments
    return reply(obj)


def stt_segment(text: str = "", *, avg_logprob: float = -0.2, no_speech_prob: float = 0.01,
                compression_ratio: float = 1.2, start: float = 0.0, end: float = 1.0, **extra) -> dict:
    return {"id": 0, "start": start, "end": end, "text": text, "avg_logprob": avg_logprob,
            "no_speech_prob": no_speech_prob, "compression_ratio": compression_ratio, **extra}


def chat_reply(content, *, model: str | None = None, usage: tuple[int, int] | None = (120, 30), finish: str = "stop",
               reasoning: str | None = None, **message) -> Reply:
    """對話的回覆（OpenAI 的格式）。content 給 dict／list 就轉成 JSON 文字，給字串就照原樣。
    model 不給就沒有 model 這一欄；usage 是（輸入, 輸出）token 數，None 就沒有 usage。"""
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False)
    msg = {"role": "assistant", "content": content, **message}
    if reasoning is not None:
        msg["reasoning_content"] = reasoning
    obj: dict = {"id": "chatcmpl-test", "object": "chat.completion",
                 "choices": [{"index": 0, "message": msg, "finish_reason": finish}]}
    if model is not None:
        obj["model"] = model
    if usage is not None:
        obj["usage"] = {"prompt_tokens": usage[0], "completion_tokens": usage[1], "total_tokens": usage[0] + usage[1]}
    return reply(obj)


def stream_chunks(content, *, model: str | None = None, pieces: int = 3, reasoning: str | None = None,
                  usage: tuple[int, int] | None = None, finish: str | None = "stop") -> list[dict]:
    """串流對話的每一個物件（已經解析好的 SSE 內容，不含 [DONE]）：先是想的過程（有給的話），再把 content 切成幾塊，
    最後一塊帶 finish_reason；usage 有給就再多一塊只有用量的。finish=None 就是沒有正常結束。"""
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False)
    head: dict = {"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]}
    if model is not None:
        head["model"] = model
    out = [head]
    if reasoning:
        out.append({"choices": [{"index": 0, "delta": {"reasoning_content": reasoning}, "finish_reason": None}]})
    step = max(1, -(-len(content) // max(1, pieces)))
    for i in range(0, len(content), step):
        out.append({"choices": [{"index": 0, "delta": {"content": content[i:i + step]}, "finish_reason": None}]})
    if finish is not None:
        out.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
    if usage is not None:
        out.append({"choices": [], "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1],
                                             "total_tokens": usage[0] + usage[1]}})
    return out


# ---- 假的模型服務連線 ----
def _fresh(e: BaseException) -> BaseException:
    """同一個排好的錯誤可能丟很多次：每次丟一個新的，前一次的 traceback 不會跟著。"""
    try:
        return copy.copy(e).with_traceback(None)
    except Exception:
        return e


class StubGateway:
    """desk.gateway.Gateway 的替身：同樣的方法和屬性，不開連線。

    script(方法, *結果)：排好那個方法接下來每次呼叫的結果，照順序用；用到剩最後一個就一直重複它。
    再呼叫一次 script 會換掉還沒用到的。每個結果可以是：
    - shared.Reply（transcribe、chat 的回傳值）；
    - list：models 的模型清單，或 chat_stream 的每一個串流物件（裡面放一個 Exception，讀到那裡就丟出來，模擬中途斷掉）；
    - Exception：丟出來（通常是 shared.GatewayError）。chat_stream 和真的一樣，開始讀的時候才丟；
    - 可呼叫的 f(details)：回傳上面任何一種，可以看這次送了什麼再決定（例如「有 response_format 才拒絕」）。
    沒排就被呼叫：丟 AssertionError，方法名稱另外記在 unscripted（被呼叫端接住也查得到）。

    calls：每次呼叫的（方法, details）。details：
    - "transcribe"：{"wav": bytes, "fields": dict, "mime": str, "timeout": float}
    - "chat"：{"body": dict, "timeout": float}
    - "chat_stream"：{"body": dict, "idle_timeout": float}
    - "models"：{"timeout": float}
    streams：每個讀過的串流最後的狀態："done"（讀完）、"closed"（讀到一半被關掉）、"error"（丟了錯誤）。
    """

    base_url = "http://127.0.0.1:9/v1"
    origin = "http://127.0.0.1:9"
    host = "127.0.0.1"
    METHODS = ("transcribe", "chat", "chat_stream", "models")

    def __init__(self, base_url: str | None = None):
        if base_url is not None:
            u = urlsplit(base_url)
            self.base_url = base_url.rstrip("/")
            self.origin = f"{u.scheme}://{u.netloc}"
            self.host = u.hostname or ""
        self.calls: list[tuple[str, dict]] = []
        self.unscripted: list[str] = []
        self.streams: list[str] = []
        self.closed = False
        self._scripts: dict[str, list] = {m: [] for m in self.METHODS}
        self._lock = threading.Lock()

    def script(self, method: str, *results) -> "StubGateway":
        if method not in self.METHODS:
            raise ValueError(f"沒有這個方法：{method}（只有 {'、'.join(self.METHODS)}）")
        if not results:
            raise ValueError("至少要排一個結果")
        with self._lock:
            self._scripts[method] = list(results)
        return self

    def sent(self, method: str) -> list[dict]:
        """某個方法每次呼叫的 details，依先後。"""
        with self._lock:
            return [d for m, d in self.calls if m == method]

    def _next(self, method: str, details: dict):
        with self._lock:
            self.calls.append((method, details))
            q = self._scripts[method]
            if not q:
                self.unscripted.append(method)
                raise AssertionError(f"StubGateway：沒有替 {method} 排好結果（先呼叫 script）")
            r = q[0] if len(q) == 1 else q.pop(0)
        if callable(r) and not isinstance(r, type):
            r = r(details)
        return r

    def models(self, *, timeout: float = 10.0) -> list[dict]:
        r = self._next("models", {"timeout": timeout})
        if isinstance(r, BaseException):
            raise _fresh(r)
        return copy.deepcopy(r)

    def transcribe(self, wav: bytes, fields: dict[str, str], *, mime: str = "audio/wav", timeout: float = 20.0) -> Reply:
        r = self._next("transcribe", {"wav": bytes(wav), "fields": dict(fields), "mime": mime, "timeout": timeout})
        if isinstance(r, BaseException):
            raise _fresh(r)
        return r

    def chat(self, body: dict, *, timeout: float = 60.0) -> Reply:
        r = self._next("chat", {"body": copy.deepcopy(body), "timeout": timeout})
        if isinstance(r, BaseException):
            raise _fresh(r)
        return r

    def chat_stream(self, body: dict, *, idle_timeout: float = 120.0):
        r = self._next("chat_stream", {"body": copy.deepcopy(body), "idle_timeout": idle_timeout})

        def stream():
            with self._lock:
                n = len(self.streams)
                self.streams.append("error")
            try:
                if isinstance(r, BaseException):
                    raise _fresh(r)
                for item in r:
                    if isinstance(item, BaseException):
                        raise _fresh(item)
                    yield copy.deepcopy(item)
                self.streams[n] = "done"
            except GeneratorExit:
                self.streams[n] = "closed"
                raise
        return stream()

    def close(self) -> None:
        self.closed = True


# ---- 假的設定 ----
_UNSET = object()


class FakeCfg:
    """長得像 desk.config.DeskConfig：伺服器會讀的欄位都有，預算的數字照同一套算法算。
    只給測試用：不檢查內容，也不讀寫任何檔案。"""

    def __init__(self, *, base_url: str, port: int, data_dir: Path, path: Path, stt: SttConfig, chat: ChatConfig | None,
                 allow_http: bool | None = None):
        u = urlsplit(base_url)
        self.path, self.base_url = path, base_url.rstrip("/")
        self.origin, self.host = f"{u.scheme}://{u.netloc}", u.hostname or ""
        self.allow_http = u.scheme == "http" if allow_http is None else allow_http
        self.port, self.data_dir, self.stt, self.chat = port, data_dir, stt, chat

    @property
    def plain_http(self) -> bool:
        return self.base_url.startswith("http://")

    @property
    def _think(self) -> int:
        return shared.THINK_RESERVE if self.chat is not None and self.chat.thinks else 0

    @property
    def summary_model(self) -> str:
        return "" if self.chat is None else (self.chat.summary_model or self.chat.model)

    @property
    def summary_out_tokens(self) -> int:
        return 0 if self.chat is None else min(8000, self.chat.context_tokens // 4)

    @property
    def summary_input_limit(self) -> int:
        if self.chat is None:
            return 0
        return int((self.chat.context_tokens - self.summary_out_tokens - self._think - 4500) / 1.3)

    @property
    def ask_fixed(self) -> int:
        return 0 if self.chat is None else min(10_000, self.chat.context_tokens // 4)

    @property
    def ask_chars(self) -> int:
        if self.chat is None:
            return 0
        return min(50_000, max(2_000, int(((self.chat.context_tokens - 2_000 - self._think) / 1.3 - self.ask_fixed) / 1.25)))

    def public(self) -> dict:
        return {"host": self.host, "plain_http": self.plain_http, "stt_model": self.stt.model,
                "chat_model": self.chat.model if self.chat is not None else "", "summary_model": self.summary_model}


def fake_cfg(*, base_url: str = "https://gw.example.internal/v1", port: int = 18780, data_dir=None, path=None,
             stt=None, chat=_UNSET, **over) -> FakeCfg:
    """假的小程式版設定。
    stt／chat：給 SttConfig／ChatConfig 就直接用；給 dict 就蓋掉預設值的那幾項；chat=None 是沒有設定分析（只做逐字稿）。
    其他參數是捷徑：stt_model、chat_model、summary_model、context_tokens、thinks、json_mode、thinking_off。
    要 http（沒有加密）的設定：base_url=StubGateway.base_url。連接埠只是數字，不會真的綁。"""
    stt_kw = {"model": over.pop("stt_model", STT_MODEL)}
    if isinstance(stt, dict):
        stt_kw.update(stt)
    stt_cfg = stt if isinstance(stt, SttConfig) else SttConfig(**stt_kw)
    chat_kw = {"model": over.pop("chat_model", CHAT_MODEL), "context_tokens": over.pop("context_tokens", 32_000)}
    for k in ("summary_model", "thinks", "json_mode", "thinking_off"):
        if k in over:
            chat_kw[k] = over.pop(k)
    if over:
        raise TypeError(f"fake_cfg 不認得：{'、'.join(over)}")
    if isinstance(chat, dict):
        chat_kw.update(chat)
    chat_cfg = None if chat is None else chat if isinstance(chat, ChatConfig) else ChatConfig(**chat_kw)
    data_dir = Path(data_dir) if data_dir is not None else Path("desk-data")
    return FakeCfg(base_url=base_url, port=port, data_dir=data_dir, path=Path(path) if path is not None else Path("desk.json"),
                   stt=stt_cfg, chat=chat_cfg)


# ---- 暫存資料夾裡的 desk.json ----
def config_dict(tmp_path, base_url: str, **over) -> dict:
    """desk.json 的內容。over 蓋掉最上層的鍵；stt、chat 給 dict 是只改那幾項，chat=None 是拿掉分析。
    網址是 http 就自動加 allow_http；連接埠預設取系統配的臨時連接埠；會議資料放在 tmp_path 底下。"""
    d: dict = {
        "version": 1, "gateway": base_url, "allow_http": base_url.startswith("http://"),
        "port": free_port(), "data_dir": str(Path(tmp_path) / "desk-data"),
        "stt": {"model": STT_MODEL, "response_format": "verbose_json", "mime": "audio/wav", "send_language": True,
                "send_prompt": True, "timeout_sec": 20},
        "chat": {"model": CHAT_MODEL, "summary_model": "", "context_tokens": 32_000, "json_mode": "json_schema",
                 "thinking_off": "chat_template_kwargs", "thinks": False, "timeout_sec": 60},
    }
    for k, v in over.items():
        if k in ("stt", "chat") and isinstance(v, dict):
            d[k] = {**d[k], **v}
        elif k == "chat" and v is None:
            d.pop("chat", None)
        else:
            d[k] = v
    return d


def write_config(tmp_path, d: dict) -> Path:
    """寫成 tmp_path/desk-config/desk.json，回傳路徑。不設環境變數，也不動 desk.config.DEFAULT_DIR：
    要讓程式「看得到」這個檔的測試自己設（monkeypatch.setenv("MEETING_TOOL_DESK", str(path))）。"""
    p = Path(tmp_path) / "desk-config" / "desk.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes((json.dumps(d, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return p


def load_config(tmp_path, base_url: str, **over):
    """寫一份 desk.json 再用真的 desk.config.load 讀回來（要有設定模組）。"""
    from meeting_tool.desk import config
    return config.load(write_config(tmp_path, config_dict(tmp_path, base_url, **over)))


# ---- 小程式版的伺服器 ----
def desk_app(tmp_path, gw, *, cfg=None, wav=None, speed: float = 20.0, token: str = TOKEN, parts=None, **override):
    """desk.app.make_app 做出來的伺服器：用音檔模擬收音（capture.FileSet）、用音量切句（test_live.EnergyVAD）、
    會議時間加速（MeetingClock(speed)）。gw 是 StubGateway 或真的 Gateway。
    cfg 不給就照 gw.base_url 寫一份設定讀回來；wav 不給就用 test_live.make_audio() 那段 30.7 秒的聲音。
    override 原樣交給 make_app（也就是 create_app 的參數），可以再換掉任何一個來源。"""
    from meeting_tool import capture
    from meeting_tool.desk import app as desk_app_mod

    from test_live import make_audio, seg_factory, write_wav
    if cfg is None:
        cfg = load_config(tmp_path, gw.base_url)
    if wav is None:
        wav = Path(tmp_path) / "desk-talk.wav"
        write_wav(wav, make_audio())
    kw = {"devices_factory": lambda sources: capture.FileSet({"sys": wav}),
          "device_probe": lambda: {"sys": "假的喇叭", "mic": "假的麥克風"},
          "clock_factory": lambda: capture.MeetingClock(speed),
          "live_kw": {"segmenter_factory": seg_factory}}
    return desk_app_mod.make_app(cfg, gw, parts=parts, token=token, **{**kw, **override})


def client(app):
    """面板的測試連線（Host 和伺服器的連接埠對得上；不會真的綁連接埠）。"""
    from fastapi.testclient import TestClient
    return TestClient(app, base_url=f"http://127.0.0.1:{app.state.app.port}")
