"""連到公司的模型服務（OpenAI 相容的 LiteLLM gateway）。小程式版裡只有這個檔會開網路連線、會用到 httpx。

只有三個固定的端點，都接在設定的網址後面：/models、/audio/transcriptions、/chat/completions。
沒有「給我一個網址我就去連」的函式。

金鑰不外洩靠這幾件事：
- 金鑰只在一個地方放上線路：_KeyAuth.auth_flow，而且請求的 scheme、主機、連接埠要和設定的一模一樣才放。
- 送出前再檢查一次目的地（_pin）；不跟著轉址；不看系統的 proxy 和環境變數（trust_env=False）。
- https 的憑證只認 Windows 憑證存放區裡的（_tls_context）：環境變數 SSL_CERT_FILE、SSL_CERT_DIR 加不進別的憑證，
  SSLKEYLOGFILE 也不會讓連線的金鑰被寫到檔案裡。
- http（沒有加密）要設定裡明確寫 allow_http 才收。
- 所有 httpx 的呼叫都經過 _send：不管 httpx 丟什麼，出去的一律是 GatewayError，而且不留原本的例外
  （httpx 的錯誤訊息可能含標頭的值，呼叫端會把整段 traceback 寫進記錄）。
- 錯誤回覆的內容一律不回傳、不記錄、不顯示（可能照抄金鑰或逐字稿），只從裡面認出一個固定的參數名稱（hint）。
- 記錄（meeting_tool.desk.gateway，INFO）每個請求一行：端點、結果、花了幾毫秒、失敗時原本例外的類別名稱。
  沒有標頭、沒有內容、沒有例外的文字。

兩組連線：語音辨識自己一組（2 條），對話一組（6 條）。分析、翻譯、提問、摘要再慢，下一句的辨識也不用排隊。
"""
from __future__ import annotations

import json
import logging
import math
import ssl
import sys
import time
import warnings
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Iterator

import httpx

from . import config, shared
from .secret import Secret
from .shared import KINDS, MESSAGES, TRANSIENT, GatewayError, Reply   # noqa: F401（再匯出一次）

log = logging.getLogger("meeting_tool.desk.gateway")

PATH_MODELS, PATH_STT, PATH_CHAT = "/models", "/audio/transcriptions", "/chat/completions"
USER_AGENT = "meeting-tool-desk/1"      # 固定的字串：不帶使用者、電腦或專案的名稱
CONNECT_SEC, WRITE_SEC, STT_POOL_SEC = 5.0, 30.0, 5.0
STT_CONNECTIONS, CHAT_CONNECTIONS = 2, 6
FILE_NAME = "audio.wav"
DEFAULT_PORTS = {"https": 443, "http": 80}
CONTEXT_KEYS = ("max_model_len", "context_length", "context_window", "max_context_length", "context_size", "n_ctx",
                "max_input_tokens")
SSE_FIELDS = ("event:", "id:", "retry:")


def _triple(url: httpx.URL) -> tuple[str, str, int]:
    """（scheme, 主機, 連接埠）：比對「是不是設定的那個位址」用。沒寫連接埠就是那個 scheme 的預設值。"""
    scheme = (url.scheme or "").lower()
    port = url.port if url.port is not None else DEFAULT_PORTS.get(scheme, -1)
    return scheme, (url.host or "").lower(), port


class _GuardStop(Exception):
    """測試的圍欄（shared.TEST_GUARD）擋下了這個請求：把它的例外原樣帶出去，不要當成一般的連線失敗。"""

    def __init__(self, error: BaseException):
        super().__init__("測試的圍欄擋下了這個請求")
        self.error = error


class _KeyAuth(httpx.Auth):
    """整個程式唯一把金鑰放上線路的地方。目的地不是設定的位址就不放，直接擋下。"""

    def __init__(self, pinned: tuple[str, str, int], key: Secret):
        self._pinned = pinned
        self._key = key

    def auth_flow(self, request: httpx.Request):
        if _triple(request.url) != self._pinned:
            raise GatewayError("blocked")
        request.headers["Authorization"] = "Bearer " + self._key.reveal()
        yield request


def _cert_problem(e: BaseException | None) -> bool:
    """這個例外（或它一路往下的原因）是不是「憑證不認得」。"""
    seen: set[int] = set()
    while e is not None and id(e) not in seen:
        if isinstance(e, ssl.SSLCertVerificationError):
            return True
        seen.add(id(e))
        e = e.__cause__ or e.__context__
    return False


def _retry_after(value: str | None) -> float | None:
    """Retry-After 標頭 → 秒數（0 到 60）。整數、小數、日期都收；沒有或讀不懂是 None。"""
    if not value:
        return None
    v = value.strip()
    try:
        sec = float(v)
    except ValueError:
        try:
            when = parsedate_to_datetime(v)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        try:
            sec = (when - datetime.now(timezone.utc)).total_seconds()
        except OverflowError:
            return None
    if not math.isfinite(sec):
        return None
    return max(0.0, min(shared.RETRY_AFTER_MAX, sec))


def _hint(text: str) -> str:
    """錯誤回覆裡唯一會取出來的東西：一個固定的詞。回覆的其他內容用完就丟。"""
    low = text.lower()
    if "context length" in low or "maximum context" in low or "max_model_len" in low:
        return "context"
    for name in shared.HINTS[1:]:
        if name in low:
            return name
    return ""


def _status_error(status: int, retry: str | None, text: str) -> GatewayError | None:
    """HTTP 狀態碼 → 錯誤；2xx 是 None。text 是回覆的內容，只拿來找 hint。"""
    if 200 <= status < 300:
        return None
    if 300 <= status < 400:
        return GatewayError("redirect", status=status)
    if status in (401, 403):
        return GatewayError("auth", status=status)
    if status == 404:
        return GatewayError("not_found", status=status)
    if status == 413:
        return GatewayError("too_large", status=status)
    if status == 429:
        return GatewayError("rate_limit", status=status, retry_after=_retry_after(retry))
    if 400 <= status < 500:
        return GatewayError("bad_request", status=status, hint=_hint(text))
    return GatewayError("server", status=status)


def _looks_html(content_type: str, text: str) -> bool:
    return "text/html" in content_type.lower() or text.lstrip("\ufeff \t\r\n").startswith("<")


def _model_list(data) -> list[dict] | None:
    """/models 的回覆 → [{"id": 名稱, "context": 一次能讀多少 token 或 None}]。看不懂是 None。"""
    rows = data
    if isinstance(data, dict):
        rows = data.get("data") if isinstance(data.get("data"), list) else data.get("models")
    if not isinstance(rows, list):
        return None
    out: list[dict] = []
    seen: set[str] = set()
    for r in rows:
        mid = r
        if isinstance(r, dict):
            mid = next((r[k] for k in ("id", "name", "model") if isinstance(r.get(k), str) and r[k].strip()), None)
        if not isinstance(mid, str):
            continue
        mid = mid.strip()
        if not 1 <= len(mid) <= 200 or mid in seen or any(ord(ch) < 0x20 or 0x7F <= ord(ch) < 0xA0 for ch in mid):
            continue
        seen.add(mid)
        context = None
        if isinstance(r, dict):
            context = next((r[k] for k in CONTEXT_KEYS if type(r.get(k)) is int and r[k] > 0), None)
        out.append({"id": mid, "context": context})
    return out


def _tls_context() -> ssl.SSLContext:
    """https 連線用的憑證檢查：要驗憑證、要驗主機名稱，信任的只有 Windows 憑證存放區（CA、ROOT）裡的憑證。

    不用 ssl.create_default_context()：它另外會讀 OpenSSL 的預設路徑，環境變數 SSL_CERT_FILE、SSL_CERT_DIR 指到哪裡
    就多信任哪裡的憑證（帶著金鑰的連線，不能讓一個環境變數決定信任誰）；有 SSLKEYLOGFILE 時還會把連線的金鑰寫進檔案。
    公司自己的憑證要裝進 Windows 的憑證存放區。Windows 以外沒有那個存放區，才用系統預設的憑證。"""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)      # 這個協定預設就是 CERT_REQUIRED、check_hostname=True
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    if sys.platform != "win32":
        ctx.load_default_certs()
        return ctx
    oid = ssl.Purpose.SERVER_AUTH.oid
    for store in ("CA", "ROOT"):                       # 和 ssl 模組在 Windows 上讀的是同樣兩個存放區
        try:
            certs = ssl.enum_certificates(store)
        except OSError:                                # 讀不到這個存放區：少信任一些，不會多信任
            continue
        for cert, encoding, trust in certs:
            if encoding != "x509_asn" or not (trust is True or oid in trust):
                continue
            try:
                ctx.load_verify_locations(cadata=cert)
            except ssl.SSLError:                       # 存放區裡壞掉的一張：跳過
                warnings.warn("Windows 憑證存放區裡有一張讀不懂的憑證，已跳過", stacklevel=2)
    return ctx


class Gateway:
    """公司的模型服務。base_url 會先整理過（config.normalise_base）；key 一定要是 secret.Secret。
    兩組連線都可以給好幾條執行緒同時用。用完呼叫 close()。transport 只給測試用。"""

    def __init__(self, base_url: str, key: Secret, *, allow_http: bool = False,
                 transport: "httpx.BaseTransport | None" = None):
        if not isinstance(key, Secret):
            raise TypeError("金鑰要先包成 Secret")
        base = config.normalise_base(base_url)
        if base.startswith("http://") and not allow_http:
            raise config.ConfigError("這個網址是 http 開頭（沒有加密），沒有明確允許就不連", "http_not_allowed")
        self.base_url = base
        self.origin, self.host = config.split_base(base)
        self._pinned = _triple(httpx.URL(base))
        for name in ("httpx", "httpcore"):     # 這兩個套件開了詳細記錄會把每個請求印出來：一律只留警告以上
            lg = logging.getLogger(name)
            if lg.level == logging.NOTSET or lg.getEffectiveLevel() < logging.WARNING:
                lg.setLevel(logging.WARNING)
        tls = _tls_context() if transport is None else None    # 只認 Windows 的憑證存放區，不看環境變數

        def client(max_connections: int) -> httpx.Client:
            kw: dict = dict(
                trust_env=False,                 # 不看 HTTP(S)_PROXY、NO_PROXY，也不用系統的 proxy（憑證見 _tls_context）
                follow_redirects=False,
                http2=False,
                auth=_KeyAuth(self._pinned, key),
                limits=httpx.Limits(max_connections=max_connections, max_keepalive_connections=2),
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                event_hooks={"request": [self._pin]},
            )
            if transport is not None:
                kw["transport"] = transport
            else:
                kw["verify"] = tls
            return httpx.Client(**kw)

        self._stt = client(STT_CONNECTIONS)      # 只有 transcribe() 用
        self._chat = client(CHAT_CONNECTIONS)    # chat()、chat_stream()、models() 用
        self._closed = False

    # ---- 送出前的檢查 ----
    def _pin(self, request: httpx.Request) -> None:
        """每個請求送出之前：先問測試的圍欄（平常是 None），再確認目的地就是設定的那個位址。"""
        guard = shared.TEST_GUARD
        if guard is not None:
            try:
                guard(request.url.host)
            except Exception as e:
                raise _GuardStop(e) from None
        if _triple(request.url) != self._pinned:
            raise GatewayError("blocked")

    # ---- 唯一包住 httpx 的地方 ----
    def _send(self, path: str, call, t0: float):
        """執行一段 httpx 的動作（送出、讀內容、讀串流的下一行）。這裡是唯一包住 httpx 的 try：
        httpx 丟什麼，出去的都是 GatewayError，而且是在 except 外面丟的，不帶著原本的例外。"""
        error: GatewayError | None = None
        stop: BaseException | None = None
        name = ""
        try:
            return call()
        except _GuardStop as g:
            stop = g.error
        except GatewayError as e:              # _pin、_KeyAuth 擋下的：照原樣（重新做一個乾淨的）
            error, name = GatewayError(e.kind, status=e.status, retry_after=e.retry_after, hint=e.hint), "GatewayError"
        except httpx.TimeoutException as e:    # 包含等不到空的連線（PoolTimeout）
            error, name = GatewayError("timeout"), type(e).__name__
        except Exception as e:                 # httpx 的各種錯誤、OSError，還有其他任何東西
            error, name = GatewayError("cert" if _cert_problem(e) else "network"), type(e).__name__
        if stop is not None:
            raise stop
        log.info("%s %s %d ms（%s）", path, error.kind, _ms(t0), name)
        raise error from None

    def _fail(self, path: str, error: GatewayError, t0: float):
        log.info("%s %s%s %d ms", path, error.kind, f"（{error.status}）" if error.status else "", _ms(t0))
        raise error from None

    def _request(self, client: httpx.Client, method: str, path: str, timeout: httpx.Timeout, *,
                 want_object: bool = True, **build) -> tuple[Reply, object]:
        """送一個請求、讀完回覆、分類。回傳（Reply, 解析出來的 JSON）。"""
        request = client.build_request(method, self.base_url + path, timeout=timeout, **build)   # 組請求在 try 外面
        t0 = time.monotonic()

        def call():
            r = client.send(request)
            return r.status_code, r.headers.get("content-type", ""), r.headers.get("retry-after"), r.text

        status, ctype, retry, text = self._send(path, call, t0)
        error = _status_error(status, retry, text)
        parsed = None
        if error is None and _looks_html(ctype, text):
            error = GatewayError("html", status=status)
        if error is None:
            try:
                parsed = json.loads(text)
            except (ValueError, RecursionError):
                error = GatewayError("bad_json", status=status)
        if error is None and want_object and not isinstance(parsed, dict):
            error = GatewayError("bad_json", status=status)
        if error is not None:
            self._fail(path, error, t0)
        ms = _ms(t0)
        log.info("%s %d %d ms", path, status, ms)
        return Reply(status=status, content_type=ctype, text=text, json=parsed if isinstance(parsed, dict) else None,
                     ms=ms), parsed

    @staticmethod
    def _chat_timeout(read: float) -> httpx.Timeout:
        # 對話：六條連線都在忙的時候，等空位可以等到和等回覆一樣久，不會 5 秒就失敗
        return httpx.Timeout(read, connect=min(CONNECT_SEC, read), write=WRITE_SEC, pool=read)

    # ---- 三個端點 ----
    def models(self, *, timeout: float = 10.0) -> list[dict]:
        """模型清單：[{"id": 名稱, "context": 一次能讀多少 token 或 None}]。"""
        t0 = time.monotonic()
        _, data = self._request(self._chat, "GET", PATH_MODELS, self._chat_timeout(timeout), want_object=False)
        out = _model_list(data)
        if out is None:
            self._fail(PATH_MODELS, GatewayError("bad_json", status=200), t0)
        return out

    def transcribe(self, wav: bytes, fields: dict[str, str], *, mime: str = "audio/wav", timeout: float = 20.0) -> Reply:
        """送一段聲音去辨識。fields 是表單的其他欄位（model、language、prompt……）；檔案那一欄固定叫 file、檔名 audio.wav。"""
        t = httpx.Timeout(timeout, connect=min(CONNECT_SEC, timeout), write=WRITE_SEC, pool=STT_POOL_SEC)
        reply, _ = self._request(self._stt, "POST", PATH_STT, t, data=dict(fields),
                                 files={"file": (FILE_NAME, bytes(wav), mime)})
        return reply

    def chat(self, body: dict, *, timeout: float = 60.0) -> Reply:
        """一次對話（不串流）。body 是 OpenAI 格式的請求內容。"""
        if body.get("stream"):
            raise ValueError("要串流請用 chat_stream()")
        reply, _ = self._request(self._chat, "POST", PATH_CHAT, self._chat_timeout(timeout), json=_body(body))
        return reply

    def chat_stream(self, body: dict, *, idle_timeout: float = 120.0) -> Iterator[dict]:
        """串流的對話：一個一個給出解析好的物件（SSE 的 data 那幾行），讀到 [DONE] 或連線結束就停。
        和一般的產生器一樣：開始讀的時候才真的送出，錯誤也是那時候才丟。兩行之間隔超過 idle_timeout 秒算逾時。"""
        request = self._chat.build_request("POST", self.base_url + PATH_CHAT, timeout=self._chat_timeout(idle_timeout),
                                           json=_body(body, stream=True))
        return self._stream(request)

    def _stream(self, request: httpx.Request) -> Iterator[dict]:
        path, t0, n = PATH_CHAT, time.monotonic(), 0
        response: httpx.Response | None = None

        def open_stream():
            r = self._chat.send(request, stream=True)
            try:
                status, ctype = r.status_code, r.headers.get("content-type", "")
                text = ""
                if not 200 <= status < 300 or "text/html" in ctype.lower():   # 不是串流：讀完內容（只拿來分類）
                    r.read()
                    text = r.text
                return r, status, ctype, r.headers.get("retry-after"), text
            except BaseException:
                r.close()
                raise

        try:
            response, status, ctype, retry, text = self._send(path, open_stream, t0)
            error = _status_error(status, retry, text)
            if error is None and "text/html" in ctype.lower():
                error = GatewayError("html", status=status)
            if error is not None:
                self._fail(path, error, t0)
            lines = response.iter_lines()
            while True:
                line = self._send(path, lambda: next(lines, None), t0)
                if line is None:
                    break
                line = line.strip().lstrip("\ufeff")
                if not line or line.startswith(":") or line.startswith(SSE_FIELDS):
                    continue
                if not line.startswith("data:"):
                    self._fail(path, GatewayError("html" if line.startswith("<") else "bad_json", status=status), t0)
                payload = line[5:].strip()
                if not payload:
                    continue
                if payload == "[DONE]":
                    break
                obj = None
                try:
                    obj = json.loads(payload)
                except (ValueError, RecursionError):
                    pass
                if not isinstance(obj, dict):
                    self._fail(path, GatewayError("bad_json", status=status), t0)
                n += 1
                yield obj
            log.info("%s %d %d ms（串流 %d 段）", path, status, _ms(t0), n)
        finally:
            if response is not None:
                try:
                    self._send(path, response.close, t0)
                except GatewayError:
                    pass

    def close(self) -> None:
        """關掉兩組連線。可以重複呼叫。"""
        if self._closed:
            return
        self._closed = True
        for c in (self._stt, self._chat):
            try:
                self._send("close", c.close, time.monotonic())
            except GatewayError:
                pass

    def __enter__(self) -> "Gateway":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


def _body(body: dict, *, stream: bool = False) -> dict:
    """要送出的對話內容：絕不帶 stream_options；串流的一定是 stream: true。"""
    out = {k: v for k, v in body.items() if k != "stream_options"}
    if stream:
        out["stream"] = True
    return out


def from_config(cfg, key: Secret, *, transport=None) -> Gateway:
    """照設定（config.DeskConfig）建立連線。"""
    return Gateway(cfg.base_url, key, allow_http=cfg.allow_http, transport=transport)


def from_parts(base_url: str, key: Secret, allow_http: bool = False) -> Gateway:
    """設定檔還沒有的時候（設定精靈）用：直接給網址和金鑰。"""
    return Gateway(base_url, key, allow_http=allow_http)
