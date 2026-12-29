"""連到公司模型服務的那一層（meeting_tool/desk/gateway.py）。

兩種測法：
- 真的連線：helpers.fake_gateway.FakeGateway（127.0.0.1 的臨時連接埠）。標頭、multipart、轉址、串流、逾時、
  兩組連線都是真的走網路。第二台假伺服器當「別的主機」，測完確認它什麼都沒收到。
- 不開連線：httpx.MockTransport。底層丟各種例外、回各種狀態碼時，出來的一律是 GatewayError，
  而且不帶著原本的例外（httpx 的錯誤訊息可能含金鑰）。

金鑰一律是 helpers.desk.TEST_KEY；每個測試最後都可以全文搜尋它有沒有漏到不該出現的地方。
"""
import email.utils
import json
import logging
import ssl
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from meeting_tool.desk import config, gateway, shared
from meeting_tool.desk.gateway import Gateway
from meeting_tool.desk.secret import Secret
from meeting_tool.desk.shared import MESSAGES, GatewayError, Reply

from helpers import desk as hd
from helpers.desk import TEST_KEY
from helpers.fake_gateway import CUT, FakeGateway

BASE = "http://127.0.0.1:9/v1"           # MockTransport 用：只是字串，不會真的連
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + bytes(range(64))
FIELDS = {"model": hd.STT_MODEL, "response_format": "verbose_json", "language": "zh", "temperature": "0",
          "prompt": "以下是繁體中文的會議內容。會提到：示範代號。"}
BODY = {"model": hd.CHAT_MODEL, "messages": [{"role": "system", "content": "系統提示"},
                                             {"role": "user", "content": "這是機密的逐字稿內容"}],
        "temperature": 0.2, "max_tokens": 2000, "stream": False}
SENTENCE = "這是機密的逐字稿內容"
CALLS = {
    "models": lambda g: g.models(),
    "transcribe": lambda g: g.transcribe(WAV, FIELDS),
    "chat": lambda g: g.chat(BODY),
    "stream": lambda g: list(g.chat_stream(BODY)),
}
EVERY_CALL = sorted(CALLS)


@pytest.fixture(scope="module")
def servers():
    a, b = FakeGateway().start(), FakeGateway().start()
    yield a, b
    a.stop()
    b.stop()


@pytest.fixture
def fake(servers):
    return servers[0].reset()


@pytest.fixture
def other(servers):
    """「別的主機」：測完它不能收到任何東西。"""
    return servers[1].reset()


@pytest.fixture
def gw(fake):
    g = gateway.from_parts(fake.base_url, Secret(TEST_KEY), True)
    yield g
    g.close()


def mock(handler) -> Gateway:
    return Gateway(BASE, Secret(TEST_KEY), allow_http=True, transport=httpx.MockTransport(handler))


def raising(exc):
    def handler(request):
        raise exc
    return handler


def answering(status: int, text: str = "{}", headers: dict | None = None, content_type: str = "application/json"):
    def handler(request):
        return httpx.Response(status, content=text.encode("utf-8"), headers={"content-type": content_type, **(headers or {})})
    return handler


def error_of(call, g) -> GatewayError:
    with pytest.raises(GatewayError) as got:
        call(g)
    return got.value


def all_text(e: BaseException) -> str:
    return "".join(traceback.format_exception(e)) + str(e) + repr(e) + repr(e.args) + repr(vars(e))


# ---- 送出去的東西 ----
def test_key_is_in_the_header_on_every_path_and_nowhere_else(fake, gw):
    fake.on_stt(fake.stt_ok("大家好"))
    fake.on_chat(fake.chat_ok({"ok": True}))
    for name in EVERY_CALL:
        CALLS[name](gw)
    assert fake.paths() == ["/v1/chat/completions", "/v1/models", "/v1/chat/completions", "/v1/audio/transcriptions"]
    assert fake.saw_key()
    assert fake.key_outside_header() == []                  # 不在網址、不在其他標頭、不在內容
    for r in fake.requests:
        assert r["headers"]["authorization"] == "Bearer " + TEST_KEY
        assert r["query"] == ""
        assert r["headers"]["user-agent"] == "meeting-tool-desk/1"
        assert r["headers"]["accept"] == "application/json"
        assert r["headers"]["host"] == f"127.0.0.1:{fake.port}"
        assert "cookie" not in r["headers"] and "proxy-authorization" not in r["headers"]
        assert r["auth_ok"] is True
    assert fake.unscripted == []


def test_methods_and_exact_paths(fake, gw):
    fake.on_stt(fake.stt_ok(""))
    fake.on_chat(fake.chat_ok("{}"))
    gw.models()
    gw.transcribe(WAV, FIELDS)
    gw.chat(BODY)
    assert [(r["method"], r["path"]) for r in fake.requests] == [
        ("GET", "/v1/models"), ("POST", "/v1/audio/transcriptions"), ("POST", "/v1/chat/completions")]
    assert (gateway.PATH_MODELS, gateway.PATH_STT, gateway.PATH_CHAT) == ("/models", "/audio/transcriptions",
                                                                         "/chat/completions")
    assert not hasattr(gw, "get") and not hasattr(gw, "post") and not hasattr(gw, "request")   # 沒有「給網址就去連」的函式


def test_a_longer_base_path_and_a_pasted_endpoint():
    with FakeGateway(prefix="/api/litellm/v1") as far:
        g = gateway.from_parts(far.base_url + "/chat/completions/", Secret(TEST_KEY), True)
        try:
            assert g.base_url == far.base_url == f"http://127.0.0.1:{far.port}/api/litellm/v1"
            assert g.origin == f"http://127.0.0.1:{far.port}" and g.host == "127.0.0.1"
            assert [m["id"] for m in g.models()] == [hd.STT_MODEL, hd.CHAT_MODEL]
            assert far.paths() == ["/api/litellm/v1/models"]
        finally:
            g.close()


def test_multipart_has_the_fields_and_one_file_part(fake, gw):
    fake.on_stt(fake.stt_ok("大家好"))
    reply = gw.transcribe(WAV, FIELDS)
    assert isinstance(reply, Reply) and reply.status == 200 and reply.json["text"] == "大家好"
    assert reply.content_type.startswith("application/json") and json.loads(reply.text) == reply.json
    assert isinstance(reply.ms, int) and reply.ms >= 0
    r = fake.sent("stt")[0]
    assert r["headers"]["content-type"].startswith("multipart/form-data; boundary=")
    assert r["fields"] == FIELDS                             # 中文的提示原樣送到
    f = r["file"]
    assert (f["name"], f["filename"], f["content_type"], f["size"]) == ("file", "audio.wav", "audio/wav", len(WAV))
    assert f["data"] == WAV and f["head"].startswith(b"RIFF")
    assert reply.json["segments"][0]["avg_logprob"] == -0.2  # verbose_json：有每一段的數字


def test_transcribe_other_mime_and_json_format(fake, gw):
    fake.on_stt(fake.stt_ok("hello"))
    reply = gw.transcribe(bytearray(WAV), {"model": "w", "response_format": "json"}, mime="application/octet-stream")
    assert reply.json == {"text": "hello"}
    f = fake.sent("stt")[0]["file"]
    assert (f["filename"], f["content_type"], f["data"]) == ("audio.wav", "application/octet-stream", WAV)
    assert fake.sent("stt")[0]["fields"] == {"model": "w", "response_format": "json"}


def test_chat_sends_the_body_as_json(fake, gw):
    fake.on_chat(fake.chat_ok({"items": []}, usage=(11, 7)))
    reply = gw.chat(BODY)
    r = fake.sent("chat")[0]
    assert r["json"] == BODY and r["headers"]["content-type"] == "application/json"
    assert reply.json["choices"][0]["message"]["content"] == '{"items": []}'
    assert reply.json["model"] == hd.CHAT_MODEL
    assert reply.json["usage"]["prompt_tokens"] == 11 and reply.json["usage"]["completion_tokens"] == 7


def test_no_request_body_ever_contains_stream_options(fake, gw):
    fake.on_chat(fake.chat_ok({"ok": 1}))
    body = {**BODY, "stream_options": {"include_usage": True}}
    gw.chat(body)
    list(gw.chat_stream(body))
    list(gw.chat_stream({k: v for k, v in BODY.items() if k != "stream"}))
    sent = [r["json"] for r in fake.sent("chat")]
    assert all("stream_options" not in b for b in sent)
    assert all(b"stream_options" not in r["body"] for r in fake.requests)
    assert [b.get("stream") for b in sent] == [False, True, True]       # 串流的一定是 stream: true
    assert body["stream_options"] == {"include_usage": True} and body["stream"] is False   # 傳進來的東西不會被改
    with pytest.raises(ValueError):
        gw.chat({**BODY, "stream": True})                   # 要串流就用 chat_stream
    assert len(fake.sent("chat")) == 3


def test_models_list(fake, gw):
    fake.on_models(fake.models_ok("whisper-main", {"id": "qwen-chat", "max_model_len": 32768},
                                  {"id": "qwen-large", "context_length": 131072}, {"id": "bge-embed"}))
    assert gw.models() == [{"id": "whisper-main", "context": None}, {"id": "qwen-chat", "context": 32768},
                           {"id": "qwen-large", "context": 131072}, {"id": "bge-embed", "context": None}]


@pytest.mark.parametrize("body, want", [
    ({"object": "list", "data": []}, []),
    ({"data": [{"id": "a"}, {"id": "a"}, {"id": " b "}, {"id": ""}, {"id": 5}, {"name": "c"}, "d", 7, None,
               {"id": "bad\nname"}, {"id": "x" * 201}]},
     [{"id": "a", "context": None}, {"id": "b", "context": None}, {"id": "c", "context": None},
      {"id": "d", "context": None}]),
    ([{"id": "top-level-list"}], [{"id": "top-level-list", "context": None}]),
    ({"models": [{"name": "ollama-style", "model": "ignored"}]}, [{"id": "ollama-style", "context": None}]),
    ({"data": [{"id": "m", "max_model_len": True}, {"id": "n", "context_window": 0}, {"id": "o", "n_ctx": "8192"},
               {"id": "p", "max_input_tokens": 64000}]},
     [{"id": "m", "context": None}, {"id": "n", "context": None}, {"id": "o", "context": None},
      {"id": "p", "context": 64000}]),
])
def test_models_shapes(body, want):
    g = mock(answering(200, json.dumps(body)))
    assert g.models() == want


@pytest.mark.parametrize("body", ['{"error": {"message": "no"}}', '{"data": "x"}', '"text"', "5", "null", '{"models": 3}'])
def test_models_reply_that_is_not_a_list_is_bad_json(body):
    e = error_of(CALLS["models"], mock(answering(200, body)))
    assert e.kind == "bad_json"


# ---- 只連設定的那個位址 ----
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_is_not_followed(fake, other, gw, status):
    target = other.base_url + "/chat/completions"
    fake.on_models(fake.redirect(other.base_url + "/models", status))
    fake.on_stt(fake.redirect(other.base_url + "/audio/transcriptions", status))
    fake.on_chat(fake.redirect(target, status))
    for name in EVERY_CALL:
        e = error_of(CALLS[name], gw)
        assert (e.kind, e.status) == ("redirect", status)
        assert str(e) == MESSAGES["redirect"] and "127.0.0.1" not in str(e) + repr(e.args)     # 沒有說要轉去哪裡
    assert len(fake.requests) == 4
    assert other.requests == []                              # 另一台什麼都沒收到：金鑰、聲音、逐字稿都沒有過去


def test_redirect_to_the_same_host_is_not_followed_either(fake, gw):
    fake.on_models(fake.redirect(fake.base_url + "/models"))
    assert error_of(CALLS["models"], gw).kind == "redirect"
    assert len(fake.requests) == 1


def forged_urls(fake, other) -> list[str]:
    return [other.base_url + "/models",                      # 別的連接埠
            f"http://localhost:{fake.port}/v1/models",       # 同一台的另一個名字
            f"https://127.0.0.1:{fake.port}/v1/models",      # 同一個位址但換了 scheme
            f"http://127.0.0.1/v1/models",                   # 預設的連接埠
            f"http://[::1]:{fake.port}/v1/models"]


def test_a_forged_request_is_stopped_where_the_key_is_added(fake, other, gw):
    for client in (gw._stt, gw._chat):
        for url in forged_urls(fake, other):
            with pytest.raises(GatewayError) as got:
                client.get(url)
            assert got.value.kind == "blocked" and str(got.value) == MESSAGES["blocked"]
            with pytest.raises(GatewayError):
                client.post(url, json=BODY)
            with pytest.raises(GatewayError):
                with client.stream("POST", url, json=BODY):
                    pass
    assert fake.requests == [] and other.requests == []


def test_a_forged_request_without_the_key_holder_is_stopped_by_the_pin(fake, other, gw):
    for client in (gw._stt, gw._chat):
        for url in forged_urls(fake, other):
            for auth in (None, httpx.BasicAuth("u", "p")):   # 就算有人換掉了放金鑰的那一關，送出前還有一關
                with pytest.raises(GatewayError) as got:
                    client.get(url, auth=auth)
                assert got.value.kind == "blocked"
    assert fake.requests == [] and other.requests == []


def test_key_holder_adds_the_header_only_for_the_pinned_origin():
    pinned = gateway._triple(httpx.URL("https://gw.example.internal/v1"))
    auth = gateway._KeyAuth(pinned, Secret(TEST_KEY))
    good = httpx.Request("POST", "https://gw.example.internal:443/v1/chat/completions")
    assert next(auth.auth_flow(good)).headers["authorization"] == "Bearer " + TEST_KEY
    for url in ("https://gw.example.internal.evil.example/v1/models", "http://gw.example.internal/v1/models",
                "https://gw.example.internal:8443/v1/models", "https://GW.example.internal.:443/x",
                "https://user@other.example/v1"):
        bad = httpx.Request("GET", url)
        with pytest.raises(GatewayError) as got:
            next(auth.auth_flow(bad))
        assert got.value.kind == "blocked"
        assert "authorization" not in bad.headers
    assert TEST_KEY not in repr(auth) + repr(vars(auth))


def test_same_origin_with_default_port_spelled_out_passes(monkeypatch):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"data": []})
    g = Gateway("https://GW.Example.internal:443/v1/", Secret(TEST_KEY), transport=httpx.MockTransport(handler))
    assert g.base_url == "https://gw.example.internal/v1"
    monkeypatch.setattr(shared, "TEST_GUARD", None)          # 這個主機不是本機：只有這一個測試，而且用的是不開連線的假傳輸
    assert g.models() == []
    assert seen == ["https://gw.example.internal/v1/models"]


def test_system_proxy_settings_are_ignored(fake, other, monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, other.origin)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    fake.on_stt(fake.stt_ok("直接到"))
    fake.on_chat(fake.chat_ok({"ok": 1}))
    g = gateway.from_parts(fake.base_url, Secret(TEST_KEY), True)
    try:
        assert g._stt.trust_env is False and g._chat.trust_env is False
        assert g._stt.follow_redirects is False and g._chat.follow_redirects is False
        for name in EVERY_CALL:
            CALLS[name](g)
    finally:
        g.close()
    assert len(fake.requests) == 4 and fake.saw_key()
    assert other.requests == []                              # proxy 那一台什麼都沒收到


def test_trusted_certificates_do_not_depend_on_environment_variables(tmp_path, monkeypatch):
    """帶著金鑰的 https 連線信任誰，只看 Windows 的憑證存放區：環境變數加不進別的憑證，也不會把連線的金鑰寫進檔案。"""
    certifi = pytest.importorskip("certifi")                 # 一包和 Windows 存放區不一樣的憑證（httpx 帶進來的）
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE"):
        monkeypatch.delenv(name, raising=False)
    plain = gateway._tls_context()
    assert plain.verify_mode == ssl.CERT_REQUIRED and plain.check_hostname is True
    assert plain.protocol == ssl.PROTOCOL_TLS_CLIENT
    base = plain.cert_store_stats()
    if sys.platform == "win32":
        assert base["x509_ca"] > 0                           # Windows 的存放區讀得到

    keylog = tmp_path / "tls-keys.log"
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    monkeypatch.setenv("SSL_CERT_DIR", str(Path(certifi.where()).parent))
    monkeypatch.setenv("SSLKEYLOGFILE", str(keylog))
    made = []
    real = gateway._tls_context
    monkeypatch.setattr(gateway, "_tls_context", lambda: made.append(real()) or made[-1])
    g = Gateway("https://gw.example.internal/v1", Secret(TEST_KEY))
    g.close()
    assert len(made) == 1                                    # Gateway 用的就是這一個（兩組連線共用）
    ctx = made[0]
    assert ctx.cert_store_stats() == base                    # 沒有多信任任何一張
    assert ctx.keylog_filename is None and not keylog.exists()
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True
    # 前提：Python 預設的做法在這台電腦上真的會被這些變數影響（不然上面什麼都沒證明）。放最後：它會把那個檔建出來
    if sys.platform == "win32":
        usual = ssl.create_default_context()
        assert usual.cert_store_stats() != base and usual.keylog_filename == str(keylog)


def test_plain_http_needs_the_explicit_opt_in():
    for make in (lambda: Gateway(BASE, Secret(TEST_KEY)),
                 lambda: Gateway(BASE, Secret(TEST_KEY), allow_http=False),
                 lambda: gateway.from_parts(BASE, Secret(TEST_KEY)),
                 lambda: gateway.from_parts(BASE, Secret(TEST_KEY), False)):
        with pytest.raises(config.ConfigError) as got:
            make()
        assert got.value.reason == "http_not_allowed"
    Gateway(BASE, Secret(TEST_KEY), allow_http=True).close()
    Gateway("https://gw.example.internal/v1", Secret(TEST_KEY)).close()      # https 不用另外允許


@pytest.mark.parametrize("url", ["", "gw.example.internal/v1", "https://u:p@gw.example.internal/v1",
                                 "https://gw.example.internal/v1?api_key=x", "ftp://gw.example.internal"])
def test_bad_address_is_refused(url):
    with pytest.raises(config.ConfigError):
        Gateway(url, Secret(TEST_KEY), allow_http=True)


def test_key_must_be_wrapped():
    for raw in (TEST_KEY, None, b"x"):
        with pytest.raises(TypeError) as got:
            Gateway(BASE, raw, allow_http=True)
        assert TEST_KEY not in str(got.value)


def test_gateway_object_never_shows_the_key(gw):
    text = repr(gw) + str(gw) + repr(vars(gw)) + repr(gw._chat.headers) + repr(gw._chat.auth) + repr(vars(gw._chat.auth))
    assert TEST_KEY not in text


def test_from_config_uses_the_configured_address(fake, tmp_path):
    cfg = hd.load_config(tmp_path, fake.base_url)
    g = gateway.from_config(cfg, Secret(TEST_KEY))
    try:
        assert (g.base_url, g.origin, g.host) == (cfg.base_url, cfg.origin, cfg.host) == (
            fake.base_url, fake.origin, "127.0.0.1")
        assert len(g.models()) == 2
    finally:
        g.close()
    seen = []
    g = gateway.from_config(cfg, Secret(TEST_KEY), transport=httpx.MockTransport(
        lambda request: seen.append(request.url.path) or httpx.Response(200, json={"data": []})))
    assert g.models() == [] and seen == ["/v1/models"]
    https = gateway.from_config(hd.fake_cfg(), Secret(TEST_KEY))      # https 的設定：不用 allow_http
    assert https.origin == "https://gw.example.internal"
    https.close()


# ---- 測試的圍欄 ----
def test_guard_is_asked_with_the_host_of_every_request(fake, gw, monkeypatch):
    hosts = []
    monkeypatch.setattr(shared, "TEST_GUARD", hosts.append)
    fake.on_stt(fake.stt_ok(""))
    fake.on_chat(fake.chat_ok("{}"))
    for name in EVERY_CALL:
        CALLS[name](gw)
    assert hosts == ["127.0.0.1"] * 4


def test_a_guard_that_raises_stops_the_request_before_it_is_sent(fake, gw, monkeypatch):
    def guard(host):
        raise AssertionError(f"圍欄擋下 {host}")
    monkeypatch.setattr(shared, "TEST_GUARD", guard)
    for name in EVERY_CALL:
        with pytest.raises(AssertionError, match="圍欄擋下 127.0.0.1"):
            CALLS[name](gw)
    assert fake.requests == []
    monkeypatch.setattr(shared, "TEST_GUARD", None)          # 平常（不是測試）就是 None：照常送出
    assert len(gw.models()) == 2


def test_guard_is_read_at_request_time_not_at_import(fake, gw, monkeypatch):
    assert gw.models()
    seen = []
    monkeypatch.setattr(shared, "TEST_GUARD", seen.append)   # 連線建好之後才換上的圍欄也有效
    gw.models()
    assert seen == ["127.0.0.1"]


# ---- 底層丟例外 ----
LEAKY = f"Illegal header value b'Bearer {TEST_KEY} '"


def cert_error(depth: int = 1, context_only: bool = False) -> Exception:
    inner: Exception = ssl.SSLCertVerificationError(1, f"[SSL: CERTIFICATE_VERIFY_FAILED] {LEAKY}")
    for _ in range(depth - 1):
        wrapped = OSError("connect failed")
        wrapped.__cause__ = inner
        inner = wrapped
    outer = httpx.ConnectError(LEAKY)
    if context_only:
        outer.__context__ = inner
    else:
        outer.__cause__ = inner
    return outer


def ssl_but_not_cert() -> Exception:
    outer = httpx.ConnectError(LEAKY)
    outer.__cause__ = ssl.SSLError(1, "[SSL: WRONG_VERSION_NUMBER] wrong version number")
    return outer


def looped() -> Exception:
    a, b = httpx.ConnectError(LEAKY), OSError("x")
    a.__cause__, b.__cause__ = b, a                          # 原因繞一圈也不會卡住
    return a


TRANSPORT_ERRORS = [
    ("timeout", httpx.ConnectTimeout(LEAKY)),
    ("timeout", httpx.ReadTimeout(LEAKY)),
    ("timeout", httpx.WriteTimeout(LEAKY)),
    ("timeout", httpx.PoolTimeout(LEAKY)),
    ("timeout", httpx.TimeoutException(LEAKY)),
    ("cert", cert_error()),
    ("cert", cert_error(depth=3)),
    ("cert", cert_error(context_only=True)),
    ("network", ssl_but_not_cert()),
    ("network", looped()),
    ("network", httpx.ConnectError(LEAKY)),
    ("network", httpx.ReadError(LEAKY)),
    ("network", httpx.WriteError(LEAKY)),
    ("network", httpx.CloseError(LEAKY)),
    ("network", httpx.ProxyError(LEAKY)),
    ("network", httpx.UnsupportedProtocol(LEAKY)),
    ("network", httpx.RemoteProtocolError(LEAKY)),
    ("network", httpx.LocalProtocolError(LEAKY)),
    ("network", httpx.DecodingError(LEAKY)),
    ("network", httpx.TooManyRedirects(LEAKY)),
    ("network", httpx.StreamError(LEAKY)),
    ("network", httpx.StreamConsumed()),
    ("network", httpx.InvalidURL(LEAKY)),
    ("network", httpx.CookieConflict(LEAKY)),
    ("network", OSError(LEAKY)),
    ("network", ConnectionResetError(LEAKY)),
    ("network", RuntimeError(LEAKY)),
    ("network", ValueError(LEAKY)),
    ("network", KeyError(LEAKY)),
    ("network", UnicodeError(LEAKY)),
]


def check_clean(e: GatewayError, kind: str, caplog) -> None:
    """轉出來的錯誤：種類對、是固定的句子、不帶原本的例外，金鑰不在 traceback，也不在 log.exception 寫出來的東西裡。"""
    assert e.kind == kind and e.status is None
    assert str(e) == MESSAGES[kind] and e.args == (MESSAGES[kind],) and e.plain is True
    assert e.__cause__ is None and e.__context__ is None and e.__suppress_context__ is True
    assert e.transient is (kind in ("timeout", "network"))
    assert TEST_KEY not in all_text(e)
    caplog.clear()
    try:
        raise e
    except GatewayError:
        logging.getLogger("meeting_tool.test").exception("辨識失敗：%s", "sys")    # 呼叫端就是這樣記的（整段 traceback）
    written = "\n".join(logging.Formatter("%(levelname)s %(name)s %(message)s").format(r) for r in caplog.records)
    assert "Traceback" in written and "GatewayError" in written
    assert TEST_KEY not in written and "Illegal header" not in written and "During handling" not in written


@pytest.mark.parametrize("name", EVERY_CALL)
@pytest.mark.parametrize("n", range(len(TRANSPORT_ERRORS)))
def test_whatever_the_transport_raises_comes_out_as_a_clean_error(n, name, caplog):
    kind, exc = TRANSPORT_ERRORS[n]
    with caplog.at_level(logging.DEBUG):
        g = mock(raising(exc))
        e = error_of(CALLS[name], g)
        assert TEST_KEY not in caplog.text and "Illegal header" not in caplog.text       # 連線那一層自己的記錄也沒有
        check_clean(e, kind, caplog)


def test_the_exact_case_from_the_safety_review(caplog):
    """底層丟 LocalProtocolError，訊息裡是整個 Authorization 標頭：出來的錯誤不帶它，traceback 和記錄裡都找不到金鑰。"""
    exc = httpx.LocalProtocolError("Illegal header value b'Bearer " + TEST_KEY + " '")
    with caplog.at_level(logging.DEBUG):
        for name in EVERY_CALL:
            e = error_of(CALLS[name], mock(raising(exc)))
            assert e.__cause__ is None and e.__suppress_context__ is True
            assert TEST_KEY not in "".join(traceback.format_exception(e))
            check_clean(e, "network", caplog)


class BrokenStream(httpx.SyncByteStream):
    """先給一行，再丟例外：串流讀到一半斷掉。"""

    def __init__(self, exc):
        self.exc = exc

    def __iter__(self):
        yield b'data: {"n": 1}\n\n'
        raise self.exc


@pytest.mark.parametrize("n", range(len(TRANSPORT_ERRORS)))
def test_an_error_in_the_middle_of_a_stream_is_clean_too(n, caplog):
    kind, exc = TRANSPORT_ERRORS[n]

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=BrokenStream(exc))
    with caplog.at_level(logging.DEBUG):
        stream = mock(handler).chat_stream(BODY)
        assert next(stream) == {"n": 1}
        with pytest.raises(GatewayError) as got:
            next(stream)
        check_clean(got.value, kind, caplog)
        with pytest.raises(StopIteration):
            next(stream)


class BrokenBody(httpx.SyncByteStream):
    def __init__(self, exc):
        self.exc = exc

    def __iter__(self):
        yield b'{"text": "'
        raise self.exc


@pytest.mark.parametrize("name", ["chat", "models", "transcribe"])
def test_an_error_while_reading_the_body_is_clean_too(name, caplog):
    def handler(request):
        return httpx.Response(200, headers={"content-type": "application/json"},
                              stream=BrokenBody(httpx.DecodingError(LEAKY)))
    with caplog.at_level(logging.DEBUG):
        check_clean(error_of(CALLS[name], mock(handler)), "network", caplog)


def test_keyboard_interrupt_is_not_swallowed():
    g = mock(raising(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        g.models()


def test_a_mistake_in_our_own_request_is_not_disguised_as_a_network_failure():
    g = mock(answering(200))
    with pytest.raises(TypeError):
        g.chat({"model": "q", "messages": [object()]})      # 組不出 JSON：是程式寫錯，不是連線問題
    with pytest.raises(TypeError):
        g.chat_stream({"model": "q", "bad": {1, 2}})        # 串流的也是呼叫當下就知道，不用等到開始讀


# ---- 狀態碼 ----
STATUS_KINDS = [(300, "redirect"), (301, "redirect"), (302, "redirect"), (304, "redirect"), (399, "redirect"),
                (401, "auth"), (403, "auth"), (404, "not_found"), (413, "too_large"), (429, "rate_limit"),
                (400, "bad_request"), (402, "bad_request"), (405, "bad_request"), (409, "bad_request"),
                (415, "bad_request"), (422, "bad_request"), (499, "bad_request"),
                (500, "server"), (502, "server"), (503, "server"), (504, "server"), (599, "server")]


@pytest.mark.parametrize("name", EVERY_CALL)
@pytest.mark.parametrize("status, kind", STATUS_KINDS)
def test_status_table(status, kind, name):
    body = json.dumps({"error": {"message": f"key={TEST_KEY} text={SENTENCE}"}})
    e = error_of(CALLS[name], mock(answering(status, body)))
    assert (e.kind, e.status) == (kind, status)
    assert str(e) == MESSAGES[kind]
    assert e.transient is (kind in ("rate_limit", "server"))
    assert e.__cause__ is None and e.__context__ is None
    assert TEST_KEY not in all_text(e) and SENTENCE not in all_text(e)


@pytest.mark.parametrize("name", EVERY_CALL)
@pytest.mark.parametrize("text, content_type", [
    ("<html><body>Sign in</body></html>", "text/html; charset=utf-8"),
    ("<html><body>Sign in</body></html>", "application/json"),       # 標頭說是 JSON，內容其實是網頁
    ("  \r\n<!DOCTYPE html><html></html>", "text/plain"),
    ("\ufeff<?xml version='1.0'?><error/>", "application/xml"),
    ('{"looks": "json"}', "text/html"),                              # 內容像 JSON，但標頭說是網頁
    ('{"looks": "json"}', "TEXT/HTML; charset=UTF-8"),
])
def test_a_web_page_instead_of_a_reply(text, content_type, name):
    e = error_of(CALLS[name], mock(answering(200, text, content_type=content_type)))
    assert (e.kind, e.status) == ("html", 200)
    assert e.transient is False and "Sign in" not in all_text(e)


@pytest.mark.parametrize("name", ["chat", "transcribe"])
@pytest.mark.parametrize("text", ["", "   ", "not json", "{not json", "[1, 2]", '"text"', "5", "null", "true",
                                  '{"a": 1} trailing', "[" * 5000])
def test_a_reply_that_is_not_a_json_object(text, name):
    e = error_of(CALLS[name], mock(answering(200, text)))
    assert (e.kind, e.status) == ("bad_json", 200)


@pytest.mark.parametrize("status", [200, 201, 202, 299])
def test_any_2xx_with_a_json_object_is_a_reply(status):
    g = mock(answering(status, '{"text": "好"}', content_type="application/json; charset=utf-8"))
    reply = g.transcribe(WAV, FIELDS)
    assert reply == Reply(status=status, content_type="application/json; charset=utf-8", text='{"text": "好"}',
                          json={"text": "好"}, ms=reply.ms)
    assert g.chat(BODY).json == {"text": "好"}


def test_no_content_is_not_a_reply():
    assert error_of(CALLS["chat"], mock(answering(204, ""))).kind == "bad_json"


def http_date(delta: float) -> str:
    return email.utils.format_datetime(datetime.now(timezone.utc) + timedelta(seconds=delta), usegmt=True)


@pytest.mark.parametrize("name", EVERY_CALL)
def test_retry_after(name):
    def got(value) -> float | None:
        headers = {} if value is None else {"Retry-After": value}
        e = error_of(CALLS[name], mock(answering(429, '{"error": "slow down"}', headers=headers)))
        assert e.kind == "rate_limit" and e.transient
        return e.retry_after

    assert got("7") == 7.0                                   # 整數
    assert got("0") == 0.0
    assert got(" 12 ") == 12.0
    assert got("1.5") == 1.5                                 # 小數
    assert got("0.05") == 0.05
    assert got(None) is None                                 # 沒有
    assert got("") is None
    assert got("soon") is None                               # 讀不懂
    assert got("nan") is None and got("inf") is None
    assert got("99999") == 60.0                              # 太久：最多 60
    assert got("1e30") == 60.0
    assert got("-5") == 0.0
    assert 25.0 <= got(http_date(30)) <= 30.0                # 日期
    assert got(http_date(3600)) == 60.0
    assert got(http_date(-30)) == 0.0                        # 已經過了
    assert got("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0
    assert got("Wed, 21 Oct 2015 07:28:00") == 0.0           # 沒寫時區：當成 UTC


def test_retry_after_only_matters_for_rate_limits():
    for status in (500, 503, 400):
        e = error_of(CALLS["chat"], mock(answering(status, "{}", headers={"Retry-After": "7"})))
        assert e.retry_after is None


# ---- 錯誤回覆的內容不外流，只認一個詞 ----
HINT_BODIES = [
    ("Unsupported parameter: 'response_format'", "response_format"),
    ("RESPONSE_FORMAT is not supported", "response_format"),
    ("json_schema is not supported by this model", "json_schema"),
    ("Invalid value for 'prompt'", "prompt"),
    ("unknown field `language`", "language"),
    ("temperature must be 1", "temperature"),
    ("chat_template_kwargs is not allowed", "chat_template_kwargs"),
    ("extra_forbidden: enable_thinking", "enable_thinking"),
    ("Unrecognized request argument supplied: reasoning_effort", "reasoning_effort"),
    ("max_completion_tokens is not supported, use max_tokens", "max_completion_tokens"),
    ("max_tokens is deprecated", "max_tokens"),
    ("Unsupported Content-Type: audio/wav", "content-type"),
    # context 最優先
    ("This model's maximum context length is 8192 tokens. However, you requested 9000 (max_tokens=2000, prompt)", "context"),
    ("prompt too long: context length exceeded", "context"),
    ("max_tokens is too large: exceeds max_model_len 32768", "context"),
    ("Requested tokens exceed the Maximum Context window", "context"),
    # 照固定的順序找
    ("language and prompt are both wrong", "prompt"),
    ("response_format.json_schema is invalid", "response_format"),
    ("chat_template_kwargs.enable_thinking not allowed", "chat_template_kwargs"),
    ("temperature and language", "language"),
    # 沒有認得的詞
    ("Something went wrong", ""),
    ("", ""),
    (f"Invalid proxy server token passed. Received API Key = {TEST_KEY}", ""),
]


@pytest.mark.parametrize("n", range(len(HINT_BODIES)))
@pytest.mark.parametrize("status", [400, 415, 422])
def test_hint_is_one_known_word(status, n):
    message, hint = HINT_BODIES[n]
    body = json.dumps({"error": {"message": message, "detail": SENTENCE}}, ensure_ascii=False)
    for name in EVERY_CALL:
        e = error_of(CALLS[name], mock(answering(status, body)))
        assert (e.kind, e.hint) == ("bad_request", hint)
        assert e.hint in ("",) + shared.HINTS
        want = MESSAGES["bad_request"] + (f"（參數：{hint}）" if hint else "")
        assert str(e) == want and e.args == (want,)
        assert TEST_KEY not in all_text(e) and SENTENCE not in all_text(e)
        if message:
            assert message not in all_text(e)                # 整句錯誤內容不會出現，最多只有那一個詞


def test_hint_from_a_body_that_is_not_json():
    e = error_of(CALLS["transcribe"], mock(answering(400, "plain text: bad prompt", content_type="text/plain")))
    assert (e.kind, e.hint) == ("bad_request", "prompt")
    e = error_of(CALLS["chat"], mock(answering(400, "<html>response_format</html>", content_type="text/html")))
    assert (e.kind, e.hint) == ("bad_request", "response_format")       # 狀態碼優先：400 就是 400


@pytest.mark.parametrize("status", [401, 403, 404, 413, 429, 500, 503])
def test_no_hint_for_other_kinds(status):
    e = error_of(CALLS["chat"], mock(answering(status, '{"error": "bad prompt, response_format, context length"}')))
    assert e.hint == "" and "參數" not in str(e)


def test_an_error_body_that_echoes_the_key_and_the_transcript_goes_nowhere(fake, caplog):
    """模型服務的錯誤內容照抄了金鑰和逐字稿：錯誤訊息、屬性、所有記錄（DEBUG）裡都找不到。"""
    with caplog.at_level(logging.DEBUG):
        g = gateway.from_parts(fake.base_url, Secret(TEST_KEY), True)
        try:
            fake.on_chat(fake.leak(400, note="response_format unsupported;"))
            fake.on_stt(fake.leak(422, note="bad language;"))
            fake.on_models(fake.leak(500))
            errors = [error_of(CALLS[name], g) for name in EVERY_CALL]
        finally:
            g.close()
    # 照抄回來的請求內容裡什麼參數名稱都有：認出來的還是只有固定清單裡的一個詞
    assert [(e.kind, e.hint) for e in errors] == [("bad_request", "response_format"), ("server", ""),
                                                  ("bad_request", "response_format"), ("bad_request", "response_format")]
    assert len(fake.requests) == 4
    assert all(TEST_KEY.encode() in json.dumps(r["headers"]).encode() for r in fake.requests)    # 假伺服器真的收到了金鑰
    for e in errors:
        text = all_text(e)
        assert TEST_KEY not in text and SENTENCE not in text and "示範代號" not in text and "Received API Key" not in text
    logged = caplog.text + "\n".join(repr(r.__dict__) for r in caplog.records)
    assert TEST_KEY not in logged and SENTENCE not in logged and "示範代號" not in logged
    assert "Received API Key" not in logged and "Bearer" not in logged
    assert "/chat/completions" in logged                      # 記錄是有的，只是沒有內容


def test_a_refused_key_is_not_echoed_back(caplog):
    wrong = "sk-wrong-key-zzzzzzzzzzzzzzzzzzzz"
    with FakeGateway(echo_key=True) as strict, caplog.at_level(logging.DEBUG):
        g = gateway.from_parts(strict.base_url, Secret(wrong), True)
        try:
            for name in EVERY_CALL:
                e = error_of(CALLS[name], g)
                assert (e.kind, e.status) == ("auth", 401) and str(e) == MESSAGES["auth"]
                assert wrong not in all_text(e)
        finally:
            g.close()
        assert strict.saw_key() is False and all(r["auth_ok"] is False for r in strict.requests)
        assert strict.unscripted == []                       # 金鑰不對：連排好的回覆都不會用到
    assert wrong not in caplog.text + "\n".join(repr(r.__dict__) for r in caplog.records)


# ---- 記錄 ----
def test_one_info_line_per_request_and_nothing_secret(fake, gw, caplog):
    fake.on_stt(fake.stt_ok("大家好"))
    fake.on_chat(fake.chat_ok({"答案": "機密"}), fake.error(503), fake.chat_ok({"ok": 1}))
    with caplog.at_level(logging.DEBUG):
        gw.models()
        gw.transcribe(WAV, FIELDS)
        gw.chat(BODY)
        error_of(CALLS["chat"], gw)
        list(gw.chat_stream(BODY))
    ours = [r for r in caplog.records if r.name == "meeting_tool.desk.gateway"]
    assert [r.levelno for r in ours] == [logging.INFO] * 5
    lines = [r.getMessage() for r in ours]
    assert lines[0].startswith("/models 200 ") and lines[1].startswith("/audio/transcriptions 200 ")
    assert lines[2].startswith("/chat/completions 200 ") and lines[3].startswith("/chat/completions server（503） ")
    assert lines[4].startswith("/chat/completions 200 ") and "串流" in lines[4]
    assert all(" ms" in line for line in lines)
    everything = caplog.text + "\n".join(repr(r.__dict__) for r in caplog.records)
    for secret_text in (TEST_KEY, "Bearer", SENTENCE, "示範代號", "大家好", "機密", "系統提示"):
        assert secret_text not in everything, secret_text
    assert all("127.0.0.1" not in line and "http" not in line for line in lines)     # 只有端點，沒有網址
    assert [r for r in caplog.records if r.name.startswith(("httpx", "httpcore"))] == []


def test_a_failure_line_names_the_class_but_not_the_text(caplog):
    with caplog.at_level(logging.INFO, logger="meeting_tool.desk.gateway"):
        error_of(CALLS["chat"], mock(raising(httpx.ReadError(LEAKY))))
    line = [r.getMessage() for r in caplog.records if r.name == "meeting_tool.desk.gateway"][-1]
    assert line.startswith("/chat/completions network ") and "ReadError" in line
    assert TEST_KEY not in line and "Illegal" not in line


def test_connection_library_loggers_are_raised_to_warning():
    loggers = [logging.getLogger("httpx"), logging.getLogger("httpcore")]
    old = [lg.level for lg in loggers]
    try:
        for level in (logging.DEBUG, logging.INFO, logging.NOTSET):
            for lg in loggers:
                lg.setLevel(level)
            mock(answering(200)).close()
            assert [lg.level for lg in loggers] == [logging.WARNING, logging.WARNING]
        for lg in loggers:
            lg.setLevel(logging.ERROR)                       # 已經更嚴的不動
        mock(answering(200)).close()
        assert [lg.level for lg in loggers] == [logging.ERROR, logging.ERROR]
    finally:
        for lg, level in zip(loggers, old):
            lg.setLevel(level)


# ---- 逾時、兩組連線 ----
def reply_for(request: httpx.Request) -> httpx.Response:
    """不開連線的假回覆：要串流的給一行串流，其他的給 JSON。"""
    if b'"stream":true' in request.content.replace(b" ", b""):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"data: [DONE]\n\n")
    return httpx.Response(200, json={"data": []})


def test_timeouts_per_call():
    seen = {}

    def handler(request):
        seen[request.url.path] = dict(request.extensions["timeout"])
        return reply_for(request)
    g = mock(handler)
    g.models(timeout=10.0)
    assert seen["/v1/models"] == {"connect": 5.0, "read": 10.0, "write": 30.0, "pool": 10.0}
    g.models(timeout=2.0)
    assert seen["/v1/models"] == {"connect": 2.0, "read": 2.0, "write": 30.0, "pool": 2.0}
    g.transcribe(WAV, FIELDS, timeout=20.0)                  # 語音：等空的連線最多 5 秒
    assert seen["/v1/audio/transcriptions"] == {"connect": 5.0, "read": 20.0, "write": 30.0, "pool": 5.0}
    g.transcribe(WAV, FIELDS, timeout=60.0)
    assert seen["/v1/audio/transcriptions"] == {"connect": 5.0, "read": 60.0, "write": 30.0, "pool": 5.0}
    g.chat(BODY, timeout=45.0)                               # 對話：等空的連線可以等到和等回覆一樣久
    assert seen["/v1/chat/completions"] == {"connect": 5.0, "read": 45.0, "write": 30.0, "pool": 45.0}
    list(g.chat_stream(BODY, idle_timeout=120.0))
    assert seen["/v1/chat/completions"] == {"connect": 5.0, "read": 120.0, "write": 30.0, "pool": 120.0}


def test_default_timeouts():
    seen = {}

    def handler(request):
        seen[request.url.path] = request.extensions["timeout"]["read"]
        return reply_for(request)
    g = mock(handler)
    g.models()
    g.transcribe(WAV, FIELDS)
    g.chat(BODY)
    assert seen == {"/v1/models": 10.0, "/v1/audio/transcriptions": 20.0, "/v1/chat/completions": 60.0}
    list(g.chat_stream(BODY))
    assert seen["/v1/chat/completions"] == 120.0


def test_speech_never_waits_behind_chat_and_a_seventh_chat_waits_its_turn(fake, gw):
    """六個對話都卡著的時候：語音辨識照樣馬上回來（它有自己的連線）；第七個對話排隊，輪到了就成功。"""
    hold = 1.2
    fake.on_chat(fake.slow(fake.chat_ok({"ok": 1}), hold))
    fake.on_stt(fake.stt_ok("照樣辨識"))
    results: list = []

    def one_chat():
        try:
            results.append(gw.chat(BODY, timeout=20.0).status)
        except Exception as e:      # noqa: BLE001
            results.append(e)
    t0 = time.monotonic()
    threads = [threading.Thread(target=one_chat) for _ in range(7)]
    for t in threads:
        t.start()
    assert hd.wait_until(lambda: fake.active["chat"] == 6, 10)
    t1 = time.monotonic()
    for _ in range(3):
        assert gw.transcribe(WAV, FIELDS, timeout=5.0).json["text"] == "照樣辨識"
    spent = time.monotonic() - t1
    assert spent < hold / 2, f"語音辨識等了 {spent:.2f} 秒"
    assert fake.active["chat"] == 6                          # 那六個還卡著
    for t in threads:
        t.join(30)
    assert results == [200] * 7
    assert fake.max_active["chat"] == 6                      # 同時最多六個
    assert time.monotonic() - t0 >= 2 * hold - 0.2           # 第七個真的等到有空位才送


def test_a_hanging_transcribe_times_out_after_the_given_time(fake, gw):
    fake.on_stt(fake.slow(fake.stt_ok("太慢了"), 4.0), fake.stt_ok("下一句"))
    t0 = time.monotonic()
    e = error_of(lambda g: g.transcribe(WAV, FIELDS, timeout=0.5), gw)
    spent = time.monotonic() - t0
    assert (e.kind, e.status, e.transient) == ("timeout", None, True)
    assert 0.4 <= spent < 2.5, spent
    assert gw.transcribe(WAV, FIELDS, timeout=5.0).json["text"] == "下一句"     # 下一句照常


def test_a_hanging_chat_times_out(fake, gw):
    fake.on_chat(fake.slow(fake.chat_ok("{}"), 4.0))
    t0 = time.monotonic()
    assert error_of(lambda g: g.chat(BODY, timeout=0.5), gw).kind == "timeout"
    assert time.monotonic() - t0 < 2.5


def test_a_connection_cut_in_the_middle_is_a_network_error(fake, gw):
    fake.on_stt({"drop": True})
    fake.on_chat({"drop": True})
    for name in ("transcribe", "chat", "stream"):
        e = error_of(CALLS[name], gw)
        assert (e.kind, e.transient) == ("network", True)
    fake.on_chat(fake.chat_ok({"ok": 1}))
    assert gw.chat(BODY).status == 200                       # 之後照常


def test_server_down_and_back():
    """模型服務關掉：連不上（Windows 上要等兩秒左右才知道）；再開起來，同一個連線物件照常用。"""
    with FakeGateway() as third:
        g = gateway.from_parts(third.base_url, Secret(TEST_KEY), True)
        try:
            assert len(g.models()) == 2
            port = third.port
            third.stop()
            e = error_of(lambda x: x.models(timeout=10.0), g)
            assert e.kind in ("network", "timeout") and e.transient
            third.start()
            assert third.port == port
            assert len(g.models()) == 2
        finally:
            g.close()


# ---- 串流 ----
def test_stream_gives_parsed_objects_until_done(fake, gw):
    answer = {"topics": ["甲", "乙"], "overview": "概要"}
    fake.on_chat(fake.chat_ok(answer, reasoning="想一下", usage=(100, 50)))
    chunks = list(gw.chat_stream(BODY, idle_timeout=10.0))
    assert all(isinstance(c, dict) for c in chunks)
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
    assert json.loads(text) == answer
    assert chunks[0]["model"] == hd.CHAT_MODEL
    assert [c["choices"][0]["delta"]["reasoning_content"] for c in chunks
            if c["choices"] and "reasoning_content" in c["choices"][0]["delta"]] == ["想一下"]
    assert [c["choices"][0]["finish_reason"] for c in chunks if c["choices"]][-1] == "stop"
    assert chunks[-1]["usage"] == {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
    assert fake.sent("chat")[0]["json"]["stream"] is True


def test_stream_stops_at_done_and_skips_comments_and_other_fields(fake, gw):
    fake.on_chat({"sse": [": keep-alive", "event: message", {"n": 1}, "id: 7", "retry: 1000", "data:", "data:{\"n\": 2}",
                          "data:   {\"n\": 3}  ", "data: [DONE]", {"late": True}]})
    assert list(gw.chat_stream(BODY)) == [{"n": 1}, {"n": 2}, {"n": 3}]


def test_stream_that_ends_without_done_just_ends(fake, gw):
    fake.on_chat({"sse": [{"n": 1}, {"n": 2}], "done": False})
    assert list(gw.chat_stream(BODY)) == [{"n": 1}, {"n": 2}]


def test_nothing_is_sent_until_the_stream_is_read(fake, gw):
    fake.on_chat(fake.chat_ok({"ok": 1}), fake.error(401))
    stream = gw.chat_stream(BODY)
    time.sleep(0.1)
    assert fake.requests == []                               # 還沒開始讀：什麼都沒送
    assert next(stream)["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    assert len(fake.requests) == 1
    stream.close()
    failing = gw.chat_stream(BODY)                           # 錯誤也是開始讀的時候才丟
    assert len(fake.requests) == 1
    with pytest.raises(GatewayError):
        next(failing)


@pytest.mark.parametrize("line", ["data: not json", "data: {broken", "data: [1, 2]", "data: 5", "data: \"text\"",
                                  "plain text line", "{\"error\": \"not sse\"}"])
def test_a_stream_line_that_is_not_a_json_object(fake, gw, line):
    fake.on_chat({"sse": [{"n": 1}, line, {"n": 2}]})
    stream = gw.chat_stream(BODY)
    assert next(stream) == {"n": 1}
    with pytest.raises(GatewayError) as got:
        next(stream)
    assert got.value.kind == "bad_json" and got.value.__cause__ is None and got.value.__context__ is None
    assert list(stream) == []


def test_a_web_page_where_the_stream_should_be(fake, gw):
    fake.on_chat(fake.html())
    assert error_of(CALLS["stream"], gw).kind == "html"
    fake.on_chat({"sse": ["<html><body>login</body></html>"], "done": False})
    assert error_of(CALLS["stream"], gw).kind == "html"


def test_a_plain_json_reply_where_the_stream_should_be(fake, gw):
    fake.on_chat({"json": {"choices": []}})
    assert error_of(CALLS["stream"], gw).kind == "bad_json"


@pytest.mark.parametrize("status, kind", [(400, "bad_request"), (401, "auth"), (404, "not_found"), (413, "too_large"),
                                          (429, "rate_limit"), (500, "server"), (302, "redirect")])
def test_error_status_before_the_stream(fake, gw, status, kind):
    step = fake.error(status, "bad response_format", headers={"Retry-After": "3"})
    fake.on_chat(fake.redirect("http://127.0.0.1:9/elsewhere", status) if status == 302 else step)
    stream = gw.chat_stream(BODY)
    with pytest.raises(GatewayError) as got:
        next(stream)
    e = got.value
    assert (e.kind, e.status) == (kind, status)
    assert e.hint == ("response_format" if kind == "bad_request" else "")
    assert e.retry_after == (3.0 if kind == "rate_limit" else None)
    assert list(stream) == []


def test_stream_idle_timeout(fake, gw):
    fake.on_chat({"sse": [{"n": 1}, 4.0, {"n": 2}]})
    stream = gw.chat_stream(BODY, idle_timeout=0.5)
    assert next(stream) == {"n": 1}
    t0 = time.monotonic()
    with pytest.raises(GatewayError) as got:
        next(stream)
    assert got.value.kind == "timeout" and 0.4 <= time.monotonic() - t0 < 2.5


def test_slow_but_steady_stream_is_fine(fake, gw):
    fake.on_chat({"sse": [{"n": 1}, 0.3, {"n": 2}, 0.3, {"n": 3}, 0.3]})
    assert list(gw.chat_stream(BODY, idle_timeout=1.0)) == [{"n": 1}, {"n": 2}, {"n": 3}]    # 總共比 1 秒久，但每一段都沒超過


def test_stream_cut_in_the_middle(fake, gw):
    fake.on_chat({"sse": [{"n": 1}, CUT, {"n": 2}]})
    stream = gw.chat_stream(BODY)
    assert next(stream) == {"n": 1}
    with pytest.raises(GatewayError) as got:
        next(stream)
    assert (got.value.kind, got.value.transient) == ("network", True)


def test_closing_a_stream_early_frees_the_connection(fake, gw):
    fake.on_chat({"sse": [{"n": i} for i in range(50)] + [3.0]})
    for _ in range(8):                                       # 比連線數多：沒有放掉的話第七次就卡住
        stream = gw.chat_stream(BODY, idle_timeout=5.0)
        assert next(stream) == {"n": 0}
        stream.close()
    fake.on_chat(fake.chat_ok({"ok": 1}))
    assert gw.chat(BODY, timeout=5.0).status == 200


def test_stream_through_a_mock_transport_reads_lines_split_anywhere():
    raw = 'data: {"n": 1}\n\ndata: {"text": "中文字"}\r\n\r\n: ping\n\ndata: [DONE]\n\ndata: {"late": 1}\n\n'.encode("utf-8")

    class Pieces(httpx.SyncByteStream):
        def __iter__(self):
            for i in range(0, len(raw), 5):                  # 每五個位元組一塊：一行、一個中文字都會被切開
                yield raw[i:i + 5]

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream; charset=utf-8"}, stream=Pieces())
    assert list(mock(handler).chat_stream(BODY)) == [{"n": 1}, {"text": "中文字"}]


# ---- 收尾 ----
def test_close_closes_both_pools_and_can_be_called_twice(fake):
    g = gateway.from_parts(fake.base_url, Secret(TEST_KEY), True)
    assert g._stt is not g._chat
    g.models()
    g.close()
    assert g._stt.is_closed and g._chat.is_closed
    g.close()
    with gateway.from_parts(fake.base_url, Secret(TEST_KEY), True) as again:
        assert len(again.models()) == 2
    assert again._chat.is_closed


def test_re_exports():
    assert gateway.GatewayError is shared.GatewayError and gateway.Reply is shared.Reply
    assert gateway.KINDS is shared.KINDS and gateway.TRANSIENT is shared.TRANSIENT and gateway.MESSAGES is shared.MESSAGES
    assert set(MESSAGES) == set(shared.KINDS)


def test_only_this_module_imports_httpx():
    """小程式版的程式裡只有 gateway.py 用 httpx（其他模組透過它連線）。"""
    import re
    from pathlib import Path
    folder = Path(gateway.__file__).parent
    users = sorted(p.name for p in folder.glob("*.py")
                   if re.search(r"^\s*(import|from)\s+httpx\b", p.read_text(encoding="utf-8"), re.MULTILINE))
    assert users == ["gateway.py"]
