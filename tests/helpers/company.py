"""公司版測試共用：假的權限後端（不讀寫真的 Windows 權限）、暫存資料夾裡的 server.json。

- FakeAcl 取代 server_config._acl：每個路徑的擁有者和權限由測試決定，沒指定的就是「只有自己」。
  create_private_file 才是建立通行碼檔唯一正當的路；watch_writes 記下其他用「寫入」方式開檔的路徑。
- company_dict／write_config／make_cfg：資料夾、模型資料夾（只有三個空檔，不是真的模型）、通行碼資料夾都在 tmp_path 底下。
連接埠只是數字（TestClient 不會真的綁）；真的要綁的測試自己取系統配的臨時連接埠。
"""
from __future__ import annotations

import builtins
import io
import json
import os
from pathlib import Path

from meeting_tool import server_config as sc

ME = "S-1-5-21-1111-2222-3333-1001"
OTHER = "S-1-5-21-1111-2222-3333-1002"
USERS, AUTH_USERS, EVERYONE = "S-1-5-32-545", "S-1-5-11", "S-1-1-0"
FULL, READ = 0x1F01FF, 0x1200A9
INHERIT, INHERIT_ONLY = 0x3, 0xB   # OI|CI；OI|CI|IO（只給裡面的東西繼承）
NAMES = {USERS: "BUILTIN\\Users", AUTH_USERS: "NT AUTHORITY\\Authenticated Users", EVERYONE: "Everyone",
         OTHER: "CORP\\someone"}
TOKEN = "t0ken-company_ABCDEFGHIJKLMNOPQRSTUVWXYZ-0123456"   # 測試用的通行碼（格式和真的一樣，43 個字）
PORT = 18081   # 不會真的綁；不是程式預設用的 8765、8766、8780


def mine(*extra) -> tuple[str, list]:
    """只有自己、系統、系統管理員；extra 是多出來的幾條 (種類, 旗標, 遮罩, SID)。"""
    return ME, [(0, INHERIT, FULL, ME), (0, INHERIT, FULL, sc.SID_SYSTEM), (0, INHERIT, FULL, sc.SID_ADMINS), *extra]


class FakeAcl:
    def __init__(self):
        self.acls: dict[Path, tuple[str, list | None]] = {}
        self.created: list[Path] = []     # create_private_file 建立過的
        self.protected: list[Path] = []   # make_private_dir 設過的
        self.protect_error: Exception | None = None
        self.create_acl: tuple[str, list | None] | None = None   # 建立出來的檔實際的權限（預設只有自己）
        self._open = builtins.open

    def me(self) -> str:
        return ME

    def name(self, sid: str) -> str:
        return NAMES.get(sid, sid)

    def set(self, path, owner=ME, aces=None, *, extra=()):
        self.acls[Path(path)] = (owner, list(mine(*extra)[1]) if aces is None else aces)

    def describe(self, path):
        return self.acls.get(Path(path), mine())

    def make_private_dir(self, path) -> None:
        if self.protect_error is not None:
            raise self.protect_error
        self.protected.append(Path(path))
        self.acls[Path(path)] = mine()

    def create_private_file(self, path):
        path = Path(path)
        f = self._open(path, "xb")
        self.created.append(path)
        self.acls[path] = self.create_acl or (ME, [(0, 0, FULL, ME)])
        return f


def use_fake_acl(monkeypatch) -> FakeAcl:
    fake = FakeAcl()
    monkeypatch.setattr(sc, "_acl", fake)
    return fake


def watch_writes(monkeypatch) -> list[Path]:
    """記下每一次用寫入的方式開檔（open、io.open、os.open）的路徑。FakeAcl 自己留著原本的 open，不會被記到。"""
    seen: list[Path] = []
    real_open, real_os_open = builtins.open, os.open

    def spy_open(file, mode="r", *a, **kw):
        if isinstance(file, (str, os.PathLike)) and any(ch in mode for ch in "wax+"):
            seen.append(Path(file))
        return real_open(file, mode, *a, **kw)

    def spy_os_open(path, flags, *a, **kw):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC):
            seen.append(Path(path))
        return real_os_open(path, flags, *a, **kw)
    monkeypatch.setattr(builtins, "open", spy_open)
    monkeypatch.setattr(io, "open", spy_open)
    monkeypatch.setattr(os, "open", spy_os_open)
    return seen


def company_dict(tmp_path: Path, port: int = PORT, **over) -> dict:
    """一份可以用的設定（資料夾都建好）。over 蓋過或加上最外層的欄位；值是 ... 的拿掉。"""
    data, model, tok = tmp_path / "co-data", tmp_path / "co-model", tmp_path / "co-token"
    for d in (data, model, tok):
        d.mkdir(exist_ok=True)
    for name in sc.MODEL_FILES:   # 空檔：只是讓「資料夾裡有這三個檔」的檢查通過，不是模型
        (model / name).touch()
    d = {"version": 1, "port": port, "data_dir": data.as_posix(), "token_file": (tok / "panel-token.txt").as_posix(),
         "asr": {"model_dir": model.as_posix()}, **over}
    return {k: v for k, v in d.items() if v is not ...}


def write_config(tmp_path: Path, d: dict | str | bytes, name: str = "server.json") -> Path:
    folder = tmp_path / "co-cfg"
    folder.mkdir(exist_ok=True)
    p = folder / name
    if isinstance(d, bytes):
        p.write_bytes(d)
    else:
        p.write_text(d if isinstance(d, str) else json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return p


def make_cfg(tmp_path: Path, port: int = PORT, **over) -> sc.ServerConfig:
    """只檢查內容的設定（from_dict：不查權限、不讀通行碼）。給 create_app(company=) 用。"""
    return sc.from_dict(company_dict(tmp_path, port, **over), tmp_path / "co-cfg" / "server.json")


def put_token(cfg: sc.ServerConfig, token: str = TOKEN) -> Path:
    """（配合 FakeAcl）放一個合格的通行碼檔。"""
    cfg.token_file.write_text(token + "\n", encoding="ascii")
    return cfg.token_file
