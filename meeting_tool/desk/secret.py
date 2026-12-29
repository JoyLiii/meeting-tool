"""公司模型服務的金鑰：包在 Secret 裡，存在 Windows 認證管理員。

- 存的位置：服務名稱 meeting_tool_desk，使用者名稱是模型服務的位址（scheme://host[:port]）。
  有人把設定檔的網址改到別台主機，那個位址底下找不到金鑰，程式就不啟動；舊的金鑰不會被送到新的主機。
- Secret：印出來、寫進記錄、轉成字串、轉成 JSON 都只會看到「<金鑰>」；不能複製、不能序列化。
  要拿到真的內容只有 reveal()，整個程式只有 gateway.py 送出請求的那一行會呼叫。
- 金鑰一定是 1 到 4096 個看得見的 ASCII 字元（沒有空白、換行、中文）：這樣它一定組得出合法的 Authorization 標頭。
  手動在認證管理員裡改過、結尾多了空白或換行的，clean() 會先去掉；去掉之後還是不合規則的當成「沒有金鑰」，
  不會送出去，也不會顯示。
- 這個檔不寫任何記錄；錯誤訊息裡也絕不放金鑰的內容。
"""
from __future__ import annotations

import unicodedata

SERVICE = "meeting_tool_desk"
KEY_ODD = "這不像金鑰"            # Secret() 丟的 ValueError 只會有這幾個字，絕不含內容
SOURCE = "credential-manager"
MAX_LEN = 4096
SHOWN = "<金鑰>"


def clean(text: str) -> str:
    """去掉所有控制字元（貼上時可能帶著 \\r、\\n、\\x16）和前後的空白。"""
    if not isinstance(text, str):
        return ""
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cc").strip()


class Secret:
    """包著金鑰。印出來、寫進記錄、轉成字串都只會看到「<金鑰>」。"""

    __slots__ = ("_v",)

    def __init__(self, value: str):
        v = clean(value)
        if not 1 <= len(v) <= MAX_LEN or any(not 0x21 <= ord(ch) <= 0x7E for ch in v):
            raise ValueError(KEY_ODD)
        self._v = v

    def reveal(self) -> str:
        """真的內容。只有 gateway.py 放進 Authorization 標頭的那一行可以呼叫。"""
        return self._v

    def __repr__(self) -> str:
        return SHOWN

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return format(SHOWN, spec)

    def __len__(self) -> int:
        return len(self._v)

    def __reduce__(self):
        raise TypeError("金鑰不能複製，也不能存成檔案")

    def __reduce_ex__(self, protocol):
        raise TypeError("金鑰不能複製，也不能存成檔案")

    def __copy__(self):
        raise TypeError("金鑰不能複製，也不能存成檔案")

    def __deepcopy__(self, memo):
        raise TypeError("金鑰不能複製，也不能存成檔案")

    def __getstate__(self):
        raise TypeError("金鑰不能複製，也不能存成檔案")


class VaultError(Exception):
    """Windows 認證管理員存不進去或刪不掉。訊息只有原本錯誤的類別名稱，沒有內容。"""


def _backend():
    """Windows 認證管理員。明確指定，不用 keyring.get_keyring()：那個會被環境變數或設定檔換成寫明碼的後端。
    測試把這個函式換成假的；程式裡每次都透過這個名稱拿，不要另外存一份。"""
    from keyring.backends.Windows import WinVaultKeyring
    return WinVaultKeyring()


def load(origin: str) -> Secret | None:
    """這個位址的金鑰。沒有存、讀不到、或存的內容不是金鑰：None（存的內容不會被送出，也不會顯示）。"""
    try:
        value = _backend().get_password(SERVICE, origin)
    except Exception:
        return None
    if not isinstance(value, str):
        return None
    try:
        return Secret(value)
    except ValueError:
        return None


def save(origin: str, key: Secret) -> None:
    """把金鑰存到這個位址底下（原本有就換掉）。存不進去丟 VaultError。"""
    if not isinstance(key, Secret):
        raise TypeError("金鑰要先包成 Secret")
    failed = None
    try:
        _backend().set_password(SERVICE, origin, key.reveal())
    except Exception as e:
        failed = type(e).__name__
    if failed is not None:
        raise VaultError(f"Windows 認證管理員存不進去（{failed}）") from None


def delete(origin: str) -> None:
    """刪掉這個位址的金鑰。本來就沒有：什麼都不做。刪不掉丟 VaultError。"""
    failed = None
    try:
        backend = _backend()
        if backend.get_password(SERVICE, origin) is None:
            return
        backend.delete_password(SERVICE, origin)
    except Exception as e:
        failed = type(e).__name__
    if failed is not None:
        raise VaultError(f"Windows 認證管理員刪不掉（{failed}）") from None


def status(origin: str) -> dict:
    """有沒有可以用的金鑰、從哪裡來。永遠不回傳金鑰本身，也不回傳任何片段。"""
    ok = load(origin) is not None
    return {"configured": ok, "source": SOURCE if ok else None}
