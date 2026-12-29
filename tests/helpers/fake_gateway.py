"""假的公司模型服務（OpenAI 相容的 LiteLLM gateway）：真的 HTTP 伺服器，開在 127.0.0.1 的臨時連接埠。

給小程式版的連線測試（tests/test_desk_gateway.py）、設定精靈測試和之後的端到端測試用。真的 desk.gateway.Gateway
連到它，走的是真的網路連線，所以標頭、multipart、串流、逾時、轉址都是真的。

    fake = FakeGateway().start()
    fake.on_stt(fake.stt_ok("大家好"))
    fake.on_chat(fake.chat_by_schema({"items": {"items": [], "terms": [], "lookups": []}}))
    ...
    fake.stop()

三個端點（接在 base_url 後面）：GET /models、POST /audio/transcriptions、POST /chat/completions。其他路徑一律 404。
每個收到的請求都記在 requests（包括 404 的、金鑰不對的），測試可以查「只有這台、只有這三個端點收到東西」。

排回覆：on_models／on_stt／on_chat(*steps)。每個請求用掉一個 step，用到剩最後一個就一直重複它。step 是：
- dict：status（預設 200）、json（JSON 內容）、text（原樣的文字）、headers、delay（先等幾秒再回）、
  sse（串流的每一項：dict 送成 data: {...}，字串原樣送一行，數字是先等幾秒，CUT 是當場斷線；最後自動補 data: [DONE]，
  done=False 就不補）、html=True（回一個登入網頁）、redirect（轉址的網址）、drop=True（回到一半斷線）；
- 可呼叫的 f(request) → 上面那種 dict（request 是 requests 裡那一筆）；
- 「黏著的」規則（reject() 做出來的）：不會被用掉，每個請求都先問它，它說「不關我的事」（None）才輪到排好的 step。
沒排就被呼叫：models 回預設的兩個模型；stt、chat 回 500，並記在 unscripted。

做 step 的小工具：models_ok、stt_ok、chat_ok、chat_by_schema、reject、error、rate_limit、html、redirect、leak、slow。
stt_ok 照請求的 response_format 回 verbose_json 或 json；chat_ok 照請求有沒有 stream 回一般的 JSON 或 SSE 串流。

金鑰：預設每個請求都要帶「Bearer <測試金鑰>」，不對就回 401（照 LiteLLM 的樣子，內容會提到收到的金鑰片段）。
saw_key()：到目前為止每個請求都帶著剛好那一把。key_outside_header()：金鑰有沒有出現在標頭以外的地方（網址、內容）。

連接埠是系統配的，不會是程式預設用的 8765、8766、8780。stop() 之後可以再 start()，會用同一個連接埠
（模擬模型服務掛掉又回來）。
"""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time

import uvicorn

from helpers.desk import CHAT_MODEL, FORBIDDEN_PORTS, STT_MODEL, TEST_KEY

CUT = object()          # 放在 sse 清單裡：讀到這裡就斷線
AUTO = object()         # chat_ok 的 usage 預設值：一般的回覆帶用量，串流的不帶
KINDS = ("models", "stt", "chat")
ROUTES = {("GET", "/models"): "models", ("POST", "/audio/transcriptions"): "stt", ("POST", "/chat/completions"): "chat"}
LOGIN_PAGE = "<!DOCTYPE html>\n<html><head><title>Sign in</title></head><body><form>請先登入公司網路</form></body></html>"
# 對話降級之後（不送 json_schema）格式寫在系統提示裡：靠這些欄位名稱認出是哪一種
SCHEMA_KEYS = (("summary", '"transcript_notes"'), ("items", '"lookups"'), ("answer", '"source_segs"'),
               ("translations", '"translations"'), ("dedup", '"results"'), ("recap", '"points"'))


def _multipart(body: bytes, content_type: str) -> tuple[dict, dict | None]:
    """multipart/form-data →（文字欄位, 檔案那一欄或 None）。只處理測試會遇到的寫法。"""
    boundary = ""
    for piece in content_type.split(";")[1:]:
        k, _, v = piece.strip().partition("=")
        if k.lower() == "boundary":
            boundary = v.strip().strip('"')
    fields: dict = {}
    file = None
    if not boundary:
        return fields, file
    for part in body.split(b"--" + boundary.encode("ascii"))[1:]:
        if part.startswith(b"--"):
            break
        head, sep, content = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        if content.endswith(b"\r\n"):
            content = content[:-2]
        info: dict = {}
        ctype = ""
        for line in head.decode("utf-8", "replace").split("\r\n"):
            name, _, value = line.partition(":")
            if name.strip().lower() == "content-disposition":
                for item in value.split(";")[1:]:
                    k, _, v = item.strip().partition("=")
                    info[k.lower()] = v.strip().strip('"')
            elif name.strip().lower() == "content-type":
                ctype = value.strip()
        if "filename" in info:
            file = {"name": info.get("name", ""), "filename": info["filename"], "content_type": ctype,
                    "size": len(content), "head": content[:16], "data": content}
        else:
            fields[info.get("name", "")] = content.decode("utf-8", "replace")
    return fields, file


def _sticky(f):
    f.sticky = True
    return f


class FakeGateway:
    def __init__(self, *, key: str = TEST_KEY, prefix: str = "/v1", check_key: bool = True, echo_key: bool = False):
        self.key = key
        self.prefix = prefix.rstrip("/")
        self.check_key = check_key          # False：不檢查金鑰（照樣記下來）
        self.echo_key = echo_key            # True：金鑰不對時把收到的整個 Authorization 寫進錯誤內容
        self.log_level = "critical"         # 假伺服器自己的記錄（查它本身的問題時改成 "debug"）
        self.requests: list[dict] = []
        self.unscripted: list[str] = []
        self.active = {k: 0 for k in KINDS}         # 現在正在處理的請求數
        self.max_active = {k: 0 for k in KINDS}     # 同時處理過最多幾個
        self.port = 0
        self._queue: dict[str, list] = {k: [] for k in KINDS}
        self._rules: dict[str, list] = {k: [] for k in KINDS}
        self._lock = threading.Lock()
        self._server = None
        self._thread = None
        self._sock = None
        self._stopping = False

    # ---- 開、關 ----
    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def base_url(self) -> str:
        return self.origin + self.prefix

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> "FakeGateway":
        assert not self.running, "已經開著了"
        sock = None
        for _ in range(20):
            sock = socket.socket()
            sock.bind(("127.0.0.1", self.port))
            if sock.getsockname()[1] not in FORBIDDEN_PORTS:
                break
            sock.close()
            sock = None
        assert sock is not None, "配不到可以用的連接埠"
        self.port = sock.getsockname()[1]
        self._sock = sock
        self._stopping = False
        # interface 要明確寫：app 是物件的方法，uvicorn 自己猜會猜成舊的 ASGI 2
        self._server = uvicorn.Server(uvicorn.Config(self._app, log_level=self.log_level, access_log=False,
                                                     lifespan="off", interface="asgi3", timeout_graceful_shutdown=1))
        self._thread = threading.Thread(target=self._server.run, kwargs={"sockets": [sock]},
                                        name=f"fake-gateway-{self.port}", daemon=True)
        self._thread.start()
        end = time.time() + 20
        while not self._server.started:
            if time.time() > end or not self._thread.is_alive():
                raise RuntimeError("假的模型服務沒有啟動")
            time.sleep(0.005)
        return self

    def stop(self) -> None:
        """關掉（還在等的回覆不等了）。之後連過來會是「連不上」。可以再 start()，連接埠不變。"""
        if self._server is None:
            return
        self._stopping = True
        self._server.should_exit = True
        self._thread.join(30)
        alive = self._thread.is_alive()
        if self._sock is not None:
            self._sock.close()
        self._server = self._thread = self._sock = None
        assert not alive, "假的模型服務關不掉"

    def __enter__(self) -> "FakeGateway":
        return self.start() if not self.running else self

    def __exit__(self, *exc) -> None:
        self.stop()

    # ---- 排回覆 ----
    def _on(self, kind: str, steps) -> "FakeGateway":
        with self._lock:
            self._rules[kind] = [s for s in steps if getattr(s, "sticky", False)]
            self._queue[kind] = [s for s in steps if not getattr(s, "sticky", False)]
        return self

    def on_models(self, *steps) -> "FakeGateway":
        return self._on("models", steps)

    def on_stt(self, *steps) -> "FakeGateway":
        return self._on("stt", steps)

    def on_chat(self, *steps) -> "FakeGateway":
        return self._on("chat", steps)

    # ---- 做 step 的小工具 ----
    @staticmethod
    def models_ok(*models) -> dict:
        """模型清單。每一項給名稱，或 dict（可以多帶 max_model_len 這類欄位）。不給就是預設的兩個。"""
        rows = [{"id": m, "object": "model"} if isinstance(m, str) else {"object": "model", **m}
                for m in (models or (STT_MODEL, CHAT_MODEL))]
        return {"json": {"object": "list", "data": rows}}

    @staticmethod
    def stt_ok(text: str, segments=None, **extra) -> dict:
        """辨識結果。照請求的 response_format 回：verbose_json 帶 segments（不給就是一段普通的數字；
        給 [] 就是沒有分段的數字），json 只有 text。"""
        return {"stt": {"text": text, "segments": segments, "extra": extra}}

    @staticmethod
    def chat_ok(obj, model=None, reasoning=None, think=None, usage=AUTO, finish: str = "stop") -> dict:
        """對話的回覆。obj 給 dict／list 就轉成 JSON 文字，給字串就照原樣。
        model：不給就照請求的模型名稱回；False 是回覆裡沒有 model 這一欄。
        reasoning：放在 reasoning_content；think：在內容最前面加一段 <think>…</think>。
        usage：（輸入, 輸出）token 數；None 是沒有 usage。不給的話：一般的回覆是 (120, 30)，串流的不送用量。
        請求是串流（stream: true）就自動改用 SSE 回。"""
        content = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
        if think is not None:
            content = f"<think>{think}</think>\n\n{content}"
        return {"chat": {"content": content, "model": model, "reasoning": reasoning, "usage": usage, "finish": finish}}

    def chat_by_schema(self, answers: dict, **kw):
        """照請求要的格式回答：answers 是 {格式名稱: 內容}，名稱是 items、dedup、recap、answer、translations、summary。
        名稱從 response_format.json_schema.name 讀；降級之後（格式寫在系統提示裡）就從系統提示認。
        內容可以是物件，也可以是 f(request) → 物件。認不出來或沒給那一種：回 500，記在 unscripted。
        kw 原樣交給 chat_ok（model、reasoning……）。"""
        def step(request: dict) -> dict:
            name = schema_name(request)
            if name is None or name not in answers:
                self.unscripted.append(f"chat:{name}")
                return self.error(500, f"fake gateway: 沒有替格式 {name} 準備回答")
            a = answers[name]
            return self.chat_ok(a(request) if callable(a) else a, **kw)
        return step

    @staticmethod
    def error(status: int, message: str = "fake gateway error", **extra) -> dict:
        """一個錯誤回覆（OpenAI 的格式）。"""
        return {"status": status, "json": {"error": {"message": message, "type": "fake_error", "code": str(status)}},
                **extra}

    @staticmethod
    def rate_limit(retry_after=None) -> dict:
        """429。retry_after 給數字或字串（原樣放進 Retry-After 標頭）；不給就沒有那個標頭。"""
        headers = {} if retry_after is None else {"Retry-After": str(retry_after)}
        return {"status": 429, "headers": headers,
                "json": {"error": {"message": "Rate limit exceeded", "type": "rate_limit_error", "code": "429"}}}

    @staticmethod
    def html(status: int = 200) -> dict:
        """回一個登入網頁（公司的入口網站、還沒連上公司網路時常見）。"""
        return {"status": status, "html": True}

    @staticmethod
    def redirect(url: str, status: int = 302) -> dict:
        return {"status": status, "redirect": url}

    @staticmethod
    def slow(step: dict, delay: float) -> dict:
        """同一個回覆，先等 delay 秒。"""
        return {**step, "delay": delay}

    @staticmethod
    def leak(status: int = 400, note: str = "") -> "callable":
        """一個錯誤回覆，內容照抄收到的 Authorization（含金鑰）和請求的內容：測試錯誤內容不會被顯示或記錄。"""
        def step(request: dict) -> dict:
            said = request.get("text") or json.dumps(request.get("fields") or {}, ensure_ascii=False)
            return {"status": status, "json": {"error": {
                "message": f"{note} Received API Key = {request['headers'].get('authorization', '')}; request = {said}",
                "type": "invalid_request_error", "code": str(status)}}}
        return step

    def reject(self, param: str, status: int = 400):
        """只要請求還帶著 param 就回 status，錯誤內容提到 param；不帶了就不關它的事。黏著的規則，不會被用掉。
        語音辨識：欄位名稱（prompt、language、temperature）；response_format 是「還在要 verbose_json」；
        content-type 是「檔案還是用 audio/wav 送」。
        對話：請求內容最上層的名稱（response_format、chat_template_kwargs、reasoning_effort、max_tokens……）；
        json_schema 是「response_format 還是 json_schema」；enable_thinking 是 chat_template_kwargs 裡面那一項。"""
        def rule(request: dict):
            if not contains(request, param):
                return None
            return self.error(status, f"Invalid request: unsupported parameter '{param}'")
        return _sticky(rule)

    def reject_if(self, test, status: int = 400, message: str = "Invalid request"):
        """test(request) 是真就回 status（內容是 message）；不然不關它的事。黏著的規則。"""
        def rule(request: dict):
            return self.error(status, message) if test(request) else None
        return _sticky(rule)

    # ---- 查收到了什麼 ----
    def sent(self, kind: str) -> list[dict]:
        """某個端點（models、stt、chat）收到的請求，依先後。金鑰不對而被擋下的也在裡面。"""
        with self._lock:
            return [r for r in self.requests if r["kind"] == kind]

    def paths(self) -> list[str]:
        with self._lock:
            return [r["path"] for r in self.requests]

    def saw_key(self) -> bool:
        """到目前為止每個請求都帶著剛好「Bearer <金鑰>」（一個請求都沒有的話是 False）。"""
        with self._lock:
            return bool(self.requests) and all(r["headers"].get("authorization") == "Bearer " + self.key
                                               for r in self.requests)

    def key_outside_header(self) -> list[str]:
        """金鑰出現在 Authorization 標頭以外的地方（網址、其他標頭、內容）：每個地方一筆說明；都沒有是空的。"""
        out = []
        with self._lock:
            for i, r in enumerate(self.requests):
                if self.key in r["path"] or self.key in r["query"]:
                    out.append(f"第 {i} 個請求的網址")
                if any(self.key in v for k, v in r["headers"].items() if k != "authorization"):
                    out.append(f"第 {i} 個請求的其他標頭")
                if self.key.encode() in r["body"]:
                    out.append(f"第 {i} 個請求的內容")
        return out

    def clear(self) -> None:
        """忘掉收到過的請求（排好的回覆不動）。"""
        with self._lock:
            self.requests.clear()
            self.unscripted.clear()

    def reset(self) -> "FakeGateway":
        """回到剛建立的樣子：收到的請求、排好的回覆、規則都清掉，金鑰照預設檢查。伺服器繼續開著，連接埠不變。"""
        with self._lock:
            self.requests.clear()
            self.unscripted.clear()
            for k in KINDS:
                self._queue[k], self._rules[k] = [], []
                self.max_active[k] = self.active[k]
            self.check_key, self.echo_key = True, False
        return self

    # ---- 伺服器 ----
    async def _sleep(self, sec: float) -> None:
        end = time.monotonic() + sec
        while not self._stopping:
            left = end - time.monotonic()
            if left <= 0:
                return
            await asyncio.sleep(min(0.02, left))

    async def _app(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        body = b""
        while True:
            msg = await receive()
            if msg["type"] != "http.request":
                return
            body += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        path = scope["path"]
        inner = path[len(self.prefix):] if path.startswith(self.prefix + "/") else None
        kind = ROUTES.get((scope["method"], inner)) if inner else None
        ctype = headers.get("content-type", "")
        rec: dict = {"method": scope["method"], "path": path, "query": scope.get("query_string", b"").decode("latin-1"),
                     "kind": kind, "headers": headers, "fields": {}, "file": None, "json": None, "text": "",
                     "body": body, "t": time.monotonic(), "auth_ok": True}
        if ctype.lower().startswith("multipart/form-data"):
            rec["fields"], rec["file"] = _multipart(body, ctype)
        elif body:
            rec["text"] = body.decode("utf-8", "replace")
            try:
                rec["json"] = json.loads(rec["text"])
            except ValueError:
                pass
        with self._lock:
            self.requests.append(rec)
        if kind is None:
            return await self._reply(self.error(404, "Not Found"), rec, send)
        if self.check_key and headers.get("authorization") != "Bearer " + self.key:
            rec["auth_ok"] = False
            got = headers.get("authorization", "")
            shown = got if self.echo_key else (got[-4:] if got else "None")
            return await self._reply(self.error(401, "Authentication Error, Invalid proxy server token passed. "
                                                     f"Received API Key = {shown}. Unable to find token in cache or DB"),
                                     rec, send)
        with self._lock:
            self.active[kind] += 1
            self.max_active[kind] = max(self.max_active[kind], self.active[kind])
        try:
            await self._reply(self._decide(kind, rec), rec, send)
        finally:
            with self._lock:
                self.active[kind] -= 1

    def _decide(self, kind: str, rec: dict) -> dict:
        with self._lock:
            rules = list(self._rules[kind])
        for rule in rules:
            step = rule(rec)
            if step is not None:
                return step
        with self._lock:
            q = self._queue[kind]
            step = None if not q else q[0] if len(q) == 1 else q.pop(0)
        if callable(step):
            step = step(rec)
        if step is None:
            if kind == "models":
                return self.models_ok()
            self.unscripted.append(kind)
            return self.error(500, f"fake gateway: 沒有替 {kind} 排好回覆")
        return step

    async def _reply(self, step: dict, rec: dict, send) -> None:
        if step.get("delay"):
            await self._sleep(float(step["delay"]))
        status = int(step.get("status", 200))
        headers = {"content-type": "application/json"}
        sse = step.get("sse")
        body = b""
        if step.get("redirect"):
            headers["location"] = step["redirect"]
            status = status if 300 <= status < 400 else 302
        elif step.get("html"):
            headers["content-type"] = "text/html; charset=utf-8"
            body = LOGIN_PAGE.encode("utf-8")
        elif "stt" in step:
            body, headers["content-type"] = _stt_body(step["stt"], rec)
        elif "chat" in step:
            c = dict(step["chat"])
            if c["model"] is None:
                c["model"] = (rec["json"] or {}).get("model")
            if (rec["json"] or {}).get("stream"):
                sse = _chat_chunks(c)
            else:
                body = json.dumps(_chat_object(c), ensure_ascii=False).encode("utf-8")
        elif "json" in step:
            body = json.dumps(step["json"], ensure_ascii=False).encode("utf-8")
        elif "text" in step:
            headers["content-type"] = "text/plain; charset=utf-8"
            body = str(step["text"]).encode("utf-8")
        headers.update({k.lower(): str(v) for k, v in (step.get("headers") or {}).items()})

        if step.get("drop"):       # 回到一半就不回了：伺服器會直接把連線關掉
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", b"1000")]})
            await send({"type": "http.response.body", "body": b'{"text": "', "more_body": True})
            return
        if sse is None:
            headers["content-length"] = str(len(body))
            await send({"type": "http.response.start", "status": status,
                        "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]})
            await send({"type": "http.response.body", "body": body})
            return
        if "content-type" not in (k.lower() for k in (step.get("headers") or {})):
            headers["content-type"] = "text/event-stream; charset=utf-8"
        await send({"type": "http.response.start", "status": status,
                    "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]})
        for item in list(sse) + ([] if step.get("done") is False else ["data: [DONE]"]):
            if item is CUT or self._stopping:
                return             # 沒有送完就結束：連線被關掉
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                await self._sleep(float(item))
                continue
            line = item if isinstance(item, str) else "data: " + json.dumps(item, ensure_ascii=False)
            await send({"type": "http.response.body", "body": (line + "\n\n").encode("utf-8"), "more_body": True})
        await send({"type": "http.response.body", "body": b""})


# ---- 認出請求、組回覆 ----
def schema_name(request: dict) -> str | None:
    """這個對話請求要的是哪一種格式（items、dedup、recap、answer、translations、summary）；認不出來是 None。"""
    body = request.get("json") or {}
    fmt = body.get("response_format") or {}
    name = (fmt.get("json_schema") or {}).get("name") if isinstance(fmt, dict) else None
    if isinstance(name, str) and name:
        return name
    system = "".join(m.get("content", "") for m in body.get("messages") or []
                     if isinstance(m, dict) and m.get("role") == "system" and isinstance(m.get("content"), str))
    try:
        from meeting_tool import claude
        known = {"items": claude.SCHEMA, "dedup": claude.DD_SCHEMA, "recap": claude.RC_SCHEMA, "answer": claude.QA_SCHEMA,
                 "translations": claude.TR_SCHEMA, "summary": claude.SM_SCHEMA}
        for n, schema in known.items():
            if json.dumps(schema, ensure_ascii=False) in system:
                return n
    except ImportError:
        pass
    tail = system[system.rfind("JSON Schema"):] if "JSON Schema" in system else system
    return next((n for n, key in SCHEMA_KEYS if key in tail), None)


def contains(request: dict, param: str) -> bool:
    """這個請求還帶不帶某個參數（reject 用；規則見 FakeGateway.reject 的說明）。"""
    if request["kind"] == "stt":
        if param == "response_format":
            return request["fields"].get("response_format") == "verbose_json"
        if param == "content-type":
            return (request["file"] or {}).get("content_type") == "audio/wav"
        return param in request["fields"]
    body = request.get("json") or {}
    if param == "json_schema":
        return isinstance(body.get("response_format"), dict) and body["response_format"].get("type") == "json_schema"
    if param == "enable_thinking":
        return isinstance(body.get("chat_template_kwargs"), dict) and "enable_thinking" in body["chat_template_kwargs"]
    return param in body


def _stt_body(s: dict, rec: dict) -> tuple[bytes, str]:
    fmt = rec["fields"].get("response_format", "json")
    if fmt == "text":
        return str(s["text"]).encode("utf-8"), "text/plain; charset=utf-8"
    obj: dict = {"text": s["text"]}
    if fmt == "verbose_json":
        segments = s["segments"]
        if segments is None:
            segments = [{"id": 0, "start": 0.0, "end": 1.0, "text": s["text"], "avg_logprob": -0.2,
                         "no_speech_prob": 0.01, "compression_ratio": 1.2}]
        obj = {"task": "transcribe", "language": rec["fields"].get("language", "zh"), "duration": 1.0,
               "text": s["text"], "segments": segments}
    obj.update(s.get("extra") or {})
    return json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json"


def _usage(usage) -> dict:
    return {"prompt_tokens": usage[0], "completion_tokens": usage[1], "total_tokens": usage[0] + usage[1]}


def _chat_object(c: dict) -> dict:
    msg: dict = {"role": "assistant", "content": c["content"]}
    if c["reasoning"] is not None:
        msg["reasoning_content"] = c["reasoning"]
    obj: dict = {"id": "chatcmpl-fake", "object": "chat.completion", "created": 0,
                 "choices": [{"index": 0, "message": msg, "finish_reason": c["finish"]}]}
    if c["model"] not in (None, False):
        obj["model"] = c["model"]
    if c["usage"] is not None:
        obj["usage"] = _usage((120, 30) if c["usage"] is AUTO else c["usage"])
    return obj


def _chat_chunks(c: dict, pieces: int = 4) -> list[dict]:
    base: dict = {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "created": 0}
    if c["model"] not in (None, False):
        base["model"] = c["model"]

    def chunk(delta: dict, finish=None) -> dict:
        return {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    out = [chunk({"role": "assistant", "content": ""})]
    if c["reasoning"]:
        out.append(chunk({"reasoning_content": c["reasoning"]}))
    content = c["content"]
    size = max(1, -(-len(content) // pieces))
    out += [chunk({"content": content[i:i + size]}) for i in range(0, len(content), size)]
    if c["finish"] is not None:
        out.append(chunk({}, c["finish"]))
    if c["usage"] is not None and c["usage"] is not AUTO:      # 串流：只有明確指定用量才多送一段
        out.append({**base, "choices": [], "usage": _usage(c["usage"])})
    return out
