"""公司模型服務的金鑰（meeting_tool/desk/secret.py）：Secret 怎麼印都看不到內容、不合規則的不收、
存在認證管理員的哪裡。認證管理員一律是假的（helpers.desk.FakeVault）；真的那個被 conftest 擋住。
"""
import copy
import io
import json
import logging
import pickle
import traceback

import pytest

from meeting_tool.desk import secret
from meeting_tool.desk.secret import Secret

from helpers import desk as hd
from helpers.desk import TEST_KEY

A, B = "https://gw.example.internal", "https://other.example.internal"


# ---- Secret：怎麼印都看不到 ----
def test_secret_reveals_only_through_reveal():
    s = Secret(TEST_KEY)
    assert s.reveal() == TEST_KEY
    assert len(s) == len(TEST_KEY)
    assert bool(s) is True


def shown_every_way(s: Secret) -> str:
    out = [repr(s), str(s), f"{s}", f"{s!r}", f"{s!s}", f"{s:>12}", "%s" % s, "%r" % (s,), "{}".format(s),
           "{0!r:20}".format(s), str([s]), str({"key": s}), repr((s,)), json.dumps({"key": s}, default=str),
           json.dumps([s], default=repr), ascii(s), format(s), format(s, "20")]
    try:
        out.append(str(vars(s)))
    except TypeError:
        pass                      # 沒有 __dict__：正好
    return "\n".join(out)


def test_secret_never_shows_the_key():
    text = shown_every_way(Secret(TEST_KEY))
    assert TEST_KEY not in text and TEST_KEY[:12] not in text and TEST_KEY[-8:] not in text
    assert "<金鑰>" in text
    assert repr(Secret(TEST_KEY)) == str(Secret(TEST_KEY)) == "<金鑰>"


def test_secret_never_reaches_a_log(caplog):
    s = Secret(TEST_KEY)
    log = logging.getLogger("test.desk.secret")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(message)s %(args)s"))
    log.addHandler(handler)
    try:
        with caplog.at_level(logging.DEBUG):
            log.warning("金鑰是 %s，再一次 %r", s, s)
            log.error("物件：%s", {"key": s, "list": [s]})
            log.info(s)
            try:
                raise RuntimeError(s)
            except RuntimeError:
                log.exception("出錯 %s", s)
    finally:
        log.removeHandler(handler)
    text = stream.getvalue() + caplog.text + "".join(str(r.__dict__) for r in caplog.records)
    assert TEST_KEY not in text
    assert "<金鑰>" in text


def test_secret_in_an_exception_and_its_traceback():
    s = Secret(TEST_KEY)
    try:
        raise ValueError("壞了", s)
    except ValueError as e:
        text = "".join(traceback.format_exception(e)) + str(e) + repr(e)
    assert TEST_KEY not in text


def test_secret_cannot_be_pickled_or_copied():
    s = Secret(TEST_KEY)
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        with pytest.raises(TypeError):
            pickle.dumps(s, protocol)
    with pytest.raises(TypeError):
        copy.deepcopy(s)
    with pytest.raises(TypeError):
        copy.copy(s)
    with pytest.raises(TypeError):
        copy.deepcopy({"cfg": [s]})
    with pytest.raises(TypeError):
        json.dumps({"key": s})                  # 沒有指定怎麼轉：直接失敗，不會寫出內容
    with pytest.raises(TypeError) as got:
        pickle.dumps(s)
    assert TEST_KEY not in str(got.value)


def test_secret_has_no_dict_and_no_extra_attributes():
    s = Secret(TEST_KEY)
    assert not hasattr(s, "__dict__")
    with pytest.raises(AttributeError):
        s.note = "x"
    assert Secret.__slots__ == ("_v",)


# ---- clean 和合不合規則 ----
@pytest.mark.parametrize("given, want", [
    ("abc", "abc"), ("  abc  ", "abc"), ("abc\r\n", "abc"), ("\r\nabc", "abc"), ("abc\n", "abc"), ("\tabc\t", "abc"),
    ("abc\x16", "abc"), ("\x16abc", "abc"), ("ab\x16c", "abc"), ("abc \r\n", "abc"), ("abc\x00", "abc"),
    ("abc\x7f", "abc"), (" \r\n ", ""), ("", ""), ("a b", "a b"), ("金鑰", "金鑰"),
])
def test_clean(given, want):
    assert secret.clean(given) == want


def test_clean_of_something_that_is_not_text():
    assert secret.clean(None) == "" and secret.clean(5) == "" and secret.clean(b"abc") == ""


def test_secret_cleans_what_a_paste_carries():
    for pasted in (TEST_KEY + "\r\n", "  " + TEST_KEY + "  ", "\x16" + TEST_KEY, TEST_KEY + " \n", "\t" + TEST_KEY + "\x00"):
        assert Secret(pasted).reveal() == TEST_KEY


ODD = [
    "", " ", "\r\n", "\x16", "sk bad key", "sk\tbad key",   # 空的、只有空白、中間有空白
    "sk-金鑰", "ｓｋ-abc", "sk-abc\u200b", "sk-abc\xa0x", "\ufeffsk-abc", "café",   # 不是 ASCII
    "k" * 4097, "k" * 5000,                                 # 太長
    None, 5, b"sk-abc", ["sk-abc"],                         # 不是文字
]


@pytest.mark.parametrize("n", range(len(ODD)))
def test_odd_keys_are_refused_with_a_fixed_message(n):
    odd = ODD[n]
    with pytest.raises(ValueError) as got:
        Secret(odd)
    assert str(got.value) == secret.KEY_ODD == "這不像金鑰"
    assert got.value.args == (secret.KEY_ODD,)              # 訊息裡絕不帶內容
    assert got.value.__cause__ is None and got.value.__context__ is None


def test_longest_and_shortest_keys():
    assert len(Secret("k")) == 1
    assert len(Secret("k" * 4096)) == 4096
    every = "".join(chr(c) for c in range(0x21, 0x7F))      # 看得見的 ASCII 全部可以
    assert Secret(every).reveal() == every


def test_a_secret_always_makes_a_legal_header():
    import httpx
    for raw in (TEST_KEY, TEST_KEY + "\r\n", " " + TEST_KEY + "\n\x16"):
        value = "Bearer " + Secret(raw).reveal()
        request = httpx.Request("GET", "http://127.0.0.1:9/", headers={"Authorization": value})
        assert request.headers["authorization"] == "Bearer " + TEST_KEY


# ---- 認證管理員 ----
def test_save_load_delete_use_the_service_and_the_origin(monkeypatch):
    vault = hd.use_vault(monkeypatch)
    assert secret.SERVICE == "meeting_tool_desk"
    assert secret.load(A) is None
    secret.save(A, Secret(TEST_KEY))
    assert vault.data == {("meeting_tool_desk", A): TEST_KEY}
    got = secret.load(A)
    assert isinstance(got, Secret) and got.reveal() == TEST_KEY
    secret.delete(A)
    assert vault.data == {} and secret.load(A) is None
    assert {(svc, user) for _, svc, user in vault.calls} == {("meeting_tool_desk", A)}
    assert [c[0] for c in vault.calls if c[0] in ("set", "delete")] == ["set", "delete"]


def test_a_key_saved_for_one_origin_is_not_returned_for_another(monkeypatch):
    vault = hd.use_vault(monkeypatch, key=TEST_KEY, origin=A)
    assert secret.load(A).reveal() == TEST_KEY
    for other in (B, A + ":8443", A.replace("https://", "http://"), A + "/", A.upper(), ""):
        assert secret.load(other) is None, other
        assert secret.status(other) == {"configured": False, "source": None}
    assert vault.data == {("meeting_tool_desk", A): TEST_KEY}


def test_a_stored_key_with_trailing_whitespace_is_cleaned(monkeypatch):
    hd.use_vault(monkeypatch, key=TEST_KEY + " \n", origin=A)
    got = secret.load(A)
    assert got.reveal() == TEST_KEY
    assert secret.status(A) == {"configured": True, "source": "credential-manager"}


STORED_ODD = ["sk bad key", "sk bad key\n", "", " \r\n", "金鑰", "k" * 5000]


@pytest.mark.parametrize("n", range(len(STORED_ODD)))
def test_a_stored_value_that_cannot_be_a_key_counts_as_no_key(monkeypatch, n):
    stored = STORED_ODD[n]
    hd.use_vault(monkeypatch, key=stored, origin=A)
    assert secret.load(A) is None
    assert secret.status(A) == {"configured": False, "source": None}


def test_status_never_returns_the_key(monkeypatch):
    hd.use_vault(monkeypatch, key=TEST_KEY, origin=A)
    st = secret.status(A)
    assert st == {"configured": True, "source": "credential-manager"}
    assert TEST_KEY not in json.dumps(st) and TEST_KEY[:6] not in json.dumps(st)


def test_delete_when_nothing_is_stored_is_quiet(monkeypatch):
    vault = hd.use_vault(monkeypatch)
    secret.delete(A)
    assert vault.data == {}


def test_save_replaces_and_takes_only_a_secret(monkeypatch):
    vault = hd.use_vault(monkeypatch, key="old-key", origin=A)
    secret.save(A, Secret("new-key"))
    assert vault.data[(secret.SERVICE, A)] == "new-key"
    with pytest.raises(TypeError) as got:
        secret.save(A, TEST_KEY)                            # 沒包起來的不收
    assert TEST_KEY not in str(got.value)
    assert vault.data[(secret.SERVICE, A)] == "new-key"


class BrokenVault:
    """什麼都做不了的認證管理員：每個錯誤訊息都帶著金鑰（真的後端不會，這裡故意）。"""

    def get_password(self, service, username):
        raise OSError(f"cannot read {TEST_KEY}")

    def set_password(self, service, username, password):
        raise OSError(f"cannot store {password}")

    def delete_password(self, service, username):
        raise OSError(f"cannot delete {TEST_KEY}")


def test_a_broken_credential_manager_never_leaks_through_errors(monkeypatch):
    monkeypatch.setattr(secret, "_backend", lambda: BrokenVault())
    assert secret.load(A) is None
    assert secret.status(A) == {"configured": False, "source": None}
    for call in (lambda: secret.save(A, Secret(TEST_KEY)), lambda: secret.delete(A)):
        with pytest.raises(secret.VaultError) as got:
            call()
        e = got.value
        text = "".join(traceback.format_exception(e)) + str(e) + repr(e)
        assert TEST_KEY not in text and "OSError" in str(e)
        assert e.__cause__ is None and e.__context__ is None


def test_a_backend_that_cannot_even_be_created(monkeypatch):
    def no_backend():
        raise RuntimeError("這台電腦沒有認證管理員")
    monkeypatch.setattr(secret, "_backend", no_backend)
    assert secret.load(A) is None
    with pytest.raises(secret.VaultError):
        secret.save(A, Secret(TEST_KEY))
    with pytest.raises(secret.VaultError):
        secret.delete(A)


def test_real_backend_is_the_windows_credential_manager_and_is_fenced(no_real_side_effects):
    """預設的後端明確指定 Windows 認證管理員（不是 keyring.get_keyring()，那個會被環境或設定檔換掉）。
    測試裡它被圍欄擋著；只看原本那個函式的程式碼，不呼叫它。"""
    real = secret._backend.__wrapped__
    assert "WinVaultKeyring" in real.__code__.co_names and "get_keyring" not in real.__code__.co_names
    assert secret.load(A) is None                           # 沒換成假的：撞到圍欄，當成沒有金鑰
    assert no_real_side_effects == ["碰真的 Windows 認證管理員（小程式版的金鑰）"]
    no_real_side_effects.clear()


def test_secret_module_does_not_log():
    import inspect
    source = inspect.getsource(secret)
    assert "import logging" not in source and "getLogger" not in source and "print(" not in source
