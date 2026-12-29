"""公司版的設定檔 server.json、資料夾和通行碼檔的「只有你能讀」檢查、固定的通行碼。

有這個檔就是公司模式（只做逐字稿、不連到公司以外）；沒有就是家用模式，程式和以前一模一樣。
找設定檔的順序（config_path）：
1. 環境變數 MEETING_TOOL_SERVER 指到的檔（指到不存在的檔是錯誤，不會改用家用的設定）。
2. 程式資料夾（pyproject.toml 旁邊）的 server.json。
3. 旁邊有名字很像的檔（server.json.txt 這類，檔案總管會把副檔名藏起來）：錯誤，請使用者改好檔名。
   server.example 開頭的檔（範例檔和它的複本、備份）不算。
4. 都沒有：家用模式（None）。

命令列：
    python -m meeting_tool.server_config check [--asr]   檢查設定（--asr：照設定載入一次辨識模型）
    python -m meeting_tool.server_config protect         把 data_dir 設成只有你（和系統、系統管理員）能讀寫
    python -m meeting_tool.server_config url             顯示面板網址和通行碼（還沒有通行碼就建立）
    python -m meeting_tool.server_config rotate          換一組通行碼

設定檔裡不放任何密碼。通行碼存在 token_file（預設在 %LOCALAPPDATA%\\meeting_tool\\panel-token.txt），
建立時就是只有自己的帳號能讀，不會先建立再改權限。
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

ENV = "MEETING_TOOL_SERVER"
DEFAULT_PATH = Path(__file__).resolve().parent.parent / "server.json"
EXIT_CONFIG = 78   # 設定有問題：和一般的 1 分開，之後的服務看到 78 就不要一直重啟

TOP_KEYS = ("version", "port", "tunnel_port", "data_dir", "token_file", "asr", "recorder", "outbound_allow", "llm")
ASR_KEYS = ("model_dir", "device", "device_index", "compute_type")
DEVICES = ("cuda", "cpu")
COMPUTE_TYPES = ("default", "auto", "int8", "int8_float32", "int8_float16", "int8_bfloat16", "int16", "float16",
                 "bfloat16", "float32")
MODEL_FILES = ("model.bin", "config.json", "tokenizer.json")
REC_FLAGS = ("pump", "honor_visibility", "echo_cancellation", "noise_suppression", "auto_gain")
REC_NUMBERS = {"silent_warn_sec": (1, 60), "ws_ping_sec": (0.5, 5), "ws_silent_sec": (8, 120)}
REC_DEFAULT = {"pump": True, "honor_visibility": False, "echo_cancellation": False, "noise_suppression": False,
               "auto_gain": True, "silent_warn_sec": 3, "ws_ping_sec": 1, "ws_silent_sec": 15}
REC_KEYS = tuple(REC_DEFAULT)
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,128}")
SID_SYSTEM, SID_ADMINS = "S-1-5-18", "S-1-5-32-544"
CLAUDE_BLOCKED = "公司版不會連到 Claude（Anthropic）"
CMD = "python -m meeting_tool.server_config"
ASR_HINT = "請把 asr.compute_type 改成 float16 或 int8 再試"


class ConfigError(Exception):
    """公司設定有問題：程式不啟動，也不會改用家用的設定。reason 是不含檔名的那一段。"""

    def __init__(self, message: str, reason: str | None = None):
        super().__init__(message)
        self.reason = reason if reason is not None else message


class TokenError(ConfigError):
    """通行碼檔有問題（還沒建立、不是只有自己能讀、內容不對、建立不了）。"""


class CompanyBlocked(RuntimeError):
    """公司模式不做的事：連到 Claude、連到清單以外的位址。"""


@dataclass(frozen=True)
class AsrConfig:
    model_dir: Path
    device: str
    device_index: int
    compute_type: str


@dataclass(frozen=True)
class ServerConfig:
    path: Path                    # 設定檔本身
    port: int
    tunnel_port: int | None       # 通道在會議電腦上用的連接埠和 port 不一樣時才寫
    data_dir: Path
    token_file: Path
    asr: AsrConfig
    recorder: dict                # 一定有 REC_KEYS 的八個
    outbound_allow: tuple[str, ...]
    llm: dict | None              # 這一版不讀內容

    @property
    def public_port(self) -> int:
        """瀏覽器網址上的連接埠。"""
        return self.tunnel_port or self.port


# ---- 找設定檔 ----
def default_token_file() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "meeting_tool" / "panel-token.txt"


def _near_miss() -> Path | None:
    """程式資料夾裡名字很像 server.json 的檔（server.json.txt、server (1).json、server.txt、server），
    或放錯地方的 meeting_tool/server.json。
    範例檔 server.example.json 和它的複本、備份（server.example - 複製.json、server.example.json.bak 這類）不算：
    範例檔本來就放在程式資料夾，家用的電腦多一份複本不能讓程式不啟動。"""
    folder = DEFAULT_PATH.parent
    try:
        entries = sorted(folder.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return None
    for p in entries:
        name = p.name.lower()
        if name == "server.json" or name.startswith("server.example"):
            continue
        if (fnmatch.fnmatchcase(name, "server*.json*") or name in ("server.txt", "server")) and p.is_file():
            return p
    inner = folder / "meeting_tool" / "server.json"
    return inner if inner.is_file() else None


def config_path() -> Path | None:
    """公司設定檔在哪裡；沒有（家用模式）是 None。指到不存在的檔、檔名差一點：ConfigError。"""
    env = os.environ.get(ENV)
    if env:
        p = Path(env)
        if not p.is_file():
            raise _wrap(p, f"找不到這個檔（環境變數 {ENV} 指到它）")
        return p
    if DEFAULT_PATH.is_file():
        return DEFAULT_PATH
    near = _near_miss()
    if near is not None:
        raise ConfigError(f"找到 {near}，但公司設定檔的檔名要剛好是 server.json，而且放在 {DEFAULT_PATH.parent}。"
                          "請改好檔名；如果它不是設定檔，請改成別的名字")
    return None


def _wrap(path: Path, reason: str) -> ConfigError:
    return ConfigError(f"公司設定檔 {path} 有問題：{reason}", reason)


# ---- 檢查內容（不碰檔案系統）----
def _keys(d: dict, allowed: tuple[str, ...], prefix: str = "") -> dict:
    """拿掉 _ 開頭的備註；不認得的名稱就不啟動。"""
    out = {}
    for k, v in d.items():
        if k.startswith("_"):
            continue
        if k not in allowed:
            raise ConfigError(f"不認得的設定「{prefix}{k}」。可以用的：{'、'.join(allowed)}（備註請用 _ 開頭的名稱）")
        out[k] = v
    return out


def _port(d: dict, key: str) -> int:
    v = d[key]
    if type(v) is not int or not 1024 <= v <= 65535:   # bool 也是 int，要排除
        raise ConfigError(f"{key} 要是 1024 到 65535 的整數，現在是 {v!r}")
    return v


def _abs_path(v, key: str) -> Path:
    if not isinstance(v, str) or not v.strip() or not Path(v).is_absolute():
        raise ConfigError(f"{key} 要是完整路徑（例如 D:/meeting_data），現在是 {v!r}")
    return Path(v)


def _origin(v) -> str:
    """outbound_allow 的一項 → scheme://host[:port]（小寫）。有路徑、查詢、帳號就不收。"""
    bad = ConfigError(f"outbound_allow 的每一項只寫到主機和連接埠（例如 http://10.0.0.5:8000），現在是 {v!r}")
    if not isinstance(v, str):
        raise bad
    try:
        u = urlsplit(v)
        port = u.port
    except ValueError:
        raise bad from None
    if u.scheme not in ("http", "https") or not u.hostname or u.path or u.query or u.fragment or "@" in u.netloc:
        raise bad
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    if v.lower() != f"{u.scheme}://{host}" + (f":{port}" if port is not None else ""):
        raise bad
    return v.lower()


def origin_of(url: str) -> str:
    """一個網址的 scheme://host[:port]（小寫），和 outbound_allow 的寫法比對用。"""
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return str(url)
    host = u.hostname or ""
    host = f"[{host}]" if ":" in host else host
    return f"{u.scheme.lower()}://{host}" + (f":{port}" if port is not None else "")


def from_dict(d, base: Path) -> ServerConfig:
    """只檢查內容（型別、範圍、名稱），不碰檔案系統、不查權限。base 是設定檔的路徑（記在 path）。
    不對就丟 ConfigError（只有原因，沒有檔名）。"""
    if not isinstance(d, dict):
        raise ConfigError("最外層要是 { } 包起來的設定")
    d = _keys(d, TOP_KEYS)
    for k in ("version", "port", "data_dir", "asr"):
        if k not in d:
            raise ConfigError(f"缺少必填的「{k}」")
    if type(d["version"]) is not int or d["version"] != 1:
        raise ConfigError(f"version 要是 1，現在是 {d['version']!r}")
    port = _port(d, "port")
    tunnel = _port(d, "tunnel_port") if "tunnel_port" in d else None
    data_dir = _abs_path(d["data_dir"], "data_dir")
    token_file = _abs_path(d["token_file"], "token_file") if "token_file" in d else default_token_file()

    if not isinstance(d["asr"], dict):
        raise ConfigError("asr 要是 { } 包起來的設定")
    a = _keys(d["asr"], ASR_KEYS, "asr.")
    if "model_dir" not in a:
        raise ConfigError("缺少必填的「asr.model_dir」")
    model_dir = _abs_path(a["model_dir"], "asr.model_dir")
    device = a.get("device", "cuda")
    if device not in DEVICES or not isinstance(device, str):
        raise ConfigError(f"asr.device 只能是 {'、'.join(DEVICES)}，現在是 {device!r}")
    index = a.get("device_index", 0)
    if type(index) is not int or index < 0:
        raise ConfigError(f"asr.device_index 要是 0 以上的整數，現在是 {index!r}")
    compute = a.get("compute_type", "int8_float16")
    if compute not in COMPUTE_TYPES or not isinstance(compute, str):
        raise ConfigError(f"asr.compute_type 只能是 {'、'.join(COMPUTE_TYPES)}，現在是 {compute!r}")

    r_in = d.get("recorder", {})
    if not isinstance(r_in, dict):
        raise ConfigError("recorder 要是 { } 包起來的設定")
    rec = {**REC_DEFAULT, **_keys(r_in, REC_KEYS, "recorder.")}
    for k in REC_FLAGS:
        if type(rec[k]) is not bool:   # "false" 這種字串會被當成真：只收 true／false
            raise ConfigError(f"recorder.{k} 要是 true 或 false，現在是 {rec[k]!r}")
    for k, (lo, hi) in REC_NUMBERS.items():
        if type(rec[k]) not in (int, float) or not lo <= rec[k] <= hi:   # 排除 bool；NaN 比較一律是假
            raise ConfigError(f"recorder.{k} 要是 {lo} 到 {hi} 的數字，現在是 {rec[k]!r}")
    if rec["ws_silent_sec"] < 3 * rec["ws_ping_sec"]:
        raise ConfigError("recorder.ws_silent_sec 至少要是 ws_ping_sec 的 3 倍")

    allow = d.get("outbound_allow", [])
    if not isinstance(allow, list):
        raise ConfigError(f"outbound_allow 的每一項只寫到主機和連接埠（例如 http://10.0.0.5:8000），現在是 {allow!r}")
    allow = tuple(_origin(x) for x in allow)
    llm = d.get("llm")
    if "llm" in d and not isinstance(llm, dict):
        raise ConfigError("llm 要是 { } 包起來的設定（這一版還不會用到）")
    return ServerConfig(path=Path(base), port=port, tunnel_port=tunnel, data_dir=data_dir, token_file=token_file,
                        asr=AsrConfig(model_dir, device, index, compute), recorder=rec, outbound_allow=allow, llm=llm)


# ---- 讀檔、檢查資料夾 ----
def _no_repeat(pairs: list[tuple[str, object]]) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ConfigError(f"「{k}」寫了兩次")
        out[k] = v
    return out


def _writable(folder: Path) -> bool:
    probe = folder / f".mt-probe-{secrets.token_hex(4)}"
    try:
        with open(probe, "xb"):
            pass
        probe.unlink()
        return True
    except OSError:
        return False


def _check_files(cfg: ServerConfig, privacy: bool) -> None:
    d = cfg.data_dir
    if not d.is_dir():
        raise ConfigError(f"data_dir 指到的資料夾不存在：{d}。請先建立，或改成正確的路徑")
    if not _writable(d):
        raise ConfigError(f"data_dir 不能寫入：{d}")
    if privacy:
        who = private_problem(d)
        if who is not None:
            raise ConfigError(f"data_dir 不是只有你能讀：{d}（{who}）。會議的錄音和逐字稿都放在這裡。請執行 {CMD} protect")
        folder = cfg.token_file.parent
        if cfg.token_file != default_token_file():
            who = private_problem(folder) if folder.is_dir() else "找不到這個資料夾"
            if who is not None:
                raise ConfigError(f"token_file 所在的資料夾不存在，或不是只有你能讀寫：{folder}（{who}）。"
                                  "請拿掉 token_file 這一行（用預設位置），或放到只有你能讀寫的資料夾")
        elif folder.exists():   # 預設位置還沒建立不算錯（url 會建立）；已經有就要是只有自己能讀寫
            who = private_problem(folder)
            if who is not None:
                raise ConfigError(f"放通行碼的資料夾不是只有你能讀寫：{folder}（{who}）。"
                                  "請在設定檔加上 token_file，指到只有你能讀寫的資料夾裡的檔")
    m = cfg.asr.model_dir
    if not m.is_dir():
        raise ConfigError(f"asr.model_dir 指到的資料夾不存在：{m}")
    for name in MODEL_FILES:
        if not (m / name).is_file():
            raise ConfigError(f"asr.model_dir 裡找不到 {name}：{m}（要放 Breeze-ASR-25 轉好的模型）")


def load(path: Path | str, *, privacy: bool = True) -> ServerConfig:
    """讀設定檔、檢查內容、檢查資料夾（privacy：也檢查「只有你能讀」；只有 protect 不檢查）。不對就丟 ConfigError。"""
    path = Path(path)
    try:
        try:
            text = path.read_text(encoding="utf-8-sig")   # 記事本存的檔開頭可能有 BOM
        except FileNotFoundError:
            raise ConfigError("找不到這個檔") from None
        except (OSError, UnicodeDecodeError) as e:
            raise ConfigError(f"讀不到（{type(e).__name__}）") from None
        try:
            d = json.loads(text, object_pairs_hook=_no_repeat)
        except json.JSONDecodeError as e:
            raise ConfigError(f"不是正確的 JSON（第 {e.lineno} 行第 {e.colno} 欄）。"
                              "路徑請用 / 不要用 \\，文字要用雙引號") from None
        except RecursionError:
            raise ConfigError("不是正確的 JSON（包了太多層）。路徑請用 / 不要用 \\，文字要用雙引號") from None
        cfg = from_dict(d, path)
        _check_files(cfg, privacy)
        return cfg
    except TokenError:
        raise
    except ConfigError as e:
        raise _wrap(path, e.reason) from None


_UNSET = object()
_cache: object = _UNSET


def current() -> ServerConfig | None:
    """這個程式的公司設定（讀到之後整個程式共用一份）；家用模式是 None。設定有問題丟 ConfigError（不記住，下次再檢查）。"""
    global _cache
    if _cache is _UNSET:
        path = config_path()
        _cache = None if path is None else load(path)
    return _cache   # type: ignore[return-value]


def reset() -> None:
    """丟掉記住的設定（測試用）。"""
    global _cache
    _cache = _UNSET


def company_mode() -> bool:
    """是不是公司模式。設定檔有問題（含檔名差一點）也算：不能因為設定寫錯就當成家用。"""
    try:
        return current() is not None
    except ConfigError:
        return True


def forbid_claude() -> None:
    """公司模式不連到 Claude：claude.py 每個會連出去的入口第一行都呼叫這裡。家用模式什麼都不做。"""
    from .desk import config as _desk      # 小程式版：同一道門，放在最前面
    _desk.forbid_claude()
    try:
        cfg = current()
    except ConfigError as e:
        raise CompanyBlocked(f"公司設定檔有問題，不連到 Claude：{e}") from None
    if cfg is not None:
        raise CompanyBlocked(CLAUDE_BLOCKED)


def check_outbound(url: str) -> None:
    """公司模式：只能連到 outbound_allow 清單上的 scheme://host[:port]。家用模式什麼都不做。
    之後連公司模型的程式每次送出前都要先呼叫。"""
    try:
        cfg = current()
    except ConfigError as e:
        raise CompanyBlocked(f"公司設定檔有問題，不連到 {origin_of(url)}：{e}") from None
    if cfg is None:
        return
    origin = origin_of(url)
    if origin not in cfg.outbound_allow:
        raise CompanyBlocked(f"公司版不連到 {origin}（不在 outbound_allow 清單上）")


# ---- 「只有你能讀」：資料夾、通行碼檔的權限 ----
class _WinAcl:
    """Windows：用 ctypes 讀寫檔案的安全描述元（二進位，不解析會隨語言變的文字）。用到時才載入。"""

    SE_FILE_OBJECT = 1
    OWNER, DACL, PROTECTED_DACL = 0x1, 0x4, 0x80000000
    GENERIC_WRITE, CREATE_NEW, FILE_ATTRIBUTE_NORMAL = 0x40000000, 1, 0x80
    TOKEN_QUERY, TOKEN_USER = 0x8, 1

    def __init__(self):
        self._adv = self._k32 = None
        self._me: str | None = None

    def _load(self):
        if self._adv is None:
            import ctypes
            from ctypes import wintypes as w
            c, p = ctypes, ctypes.c_void_p
            pp = c.POINTER(p)
            adv = c.WinDLL("advapi32", use_last_error=True)   # 自己的一份，設定參數型別不影響別人
            k32 = c.WinDLL("kernel32", use_last_error=True)
            sig = [
                (adv.GetNamedSecurityInfoW, [w.LPCWSTR, c.c_int, w.DWORD, pp, pp, pp, pp, pp], w.DWORD),
                (adv.SetNamedSecurityInfoW, [w.LPCWSTR, c.c_int, w.DWORD, p, p, p, p], w.DWORD),
                (adv.GetAclInformation, [p, p, w.DWORD, c.c_int], w.BOOL),
                (adv.GetAce, [p, w.DWORD, pp], w.BOOL),
                (adv.ConvertSidToStringSidW, [p, pp], w.BOOL),
                (adv.ConvertStringSidToSidW, [w.LPCWSTR, pp], w.BOOL),
                (adv.LookupAccountSidW, [w.LPCWSTR, p, w.LPWSTR, c.POINTER(w.DWORD), w.LPWSTR, c.POINTER(w.DWORD),
                                         c.POINTER(c.c_int)], w.BOOL),
                (adv.OpenProcessToken, [p, w.DWORD, pp], w.BOOL),
                (adv.GetTokenInformation, [p, c.c_int, p, w.DWORD, c.POINTER(w.DWORD)], w.BOOL),
                (adv.ConvertStringSecurityDescriptorToSecurityDescriptorW, [w.LPCWSTR, w.DWORD, pp, p], w.BOOL),
                (adv.GetSecurityDescriptorDacl, [p, c.POINTER(w.BOOL), pp, c.POINTER(w.BOOL)], w.BOOL),
                (k32.GetCurrentProcess, [], p),
                (k32.CloseHandle, [p], w.BOOL),
                (k32.LocalFree, [p], p),
                (k32.CreateFileW, [w.LPCWSTR, w.DWORD, w.DWORD, p, w.DWORD, w.DWORD, p], p),
            ]
            for fn, args, res in sig:
                fn.argtypes, fn.restype = args, res
            self._adv, self._k32 = adv, k32
        return self._adv, self._k32

    @staticmethod
    def _fail(what: str, code: int | None = None) -> OSError:
        import ctypes
        code = ctypes.get_last_error() if code is None else code
        return OSError(code, f"{what}：{ctypes.FormatError(code).strip()}")

    def _sid_text(self, psid) -> str:
        import ctypes
        adv, k32 = self._load()
        out = ctypes.c_void_p()
        if not adv.ConvertSidToStringSidW(psid, ctypes.byref(out)):
            raise self._fail("ConvertSidToStringSidW")
        try:
            return ctypes.wstring_at(out.value)
        finally:
            k32.LocalFree(out)

    def me(self) -> str:
        """這個程式的帳號（SID 的文字）。"""
        if self._me is None:
            import ctypes
            from ctypes import wintypes as w
            adv, k32 = self._load()
            tok = ctypes.c_void_p()
            if not adv.OpenProcessToken(k32.GetCurrentProcess(), self.TOKEN_QUERY, ctypes.byref(tok)):
                raise self._fail("OpenProcessToken")
            try:
                need = w.DWORD(0)
                adv.GetTokenInformation(tok, self.TOKEN_USER, None, 0, ctypes.byref(need))
                buf = ctypes.create_string_buffer(max(need.value, 1))
                if not adv.GetTokenInformation(tok, self.TOKEN_USER, buf, need.value, ctypes.byref(need)):
                    raise self._fail("GetTokenInformation")
                self._me = self._sid_text(ctypes.c_void_p.from_buffer(buf).value)   # TOKEN_USER 的第一個欄位是 SID 的位址
            finally:
                k32.CloseHandle(tok)
        return self._me

    def describe(self, path: Path) -> tuple[str, list[tuple[int, int, int, str]] | None]:
        """（擁有者的 SID, 每一條權限 (種類, 旗標, 權限遮罩, SID)）；沒有權限清單（任何人都能用）時第二個是 None。"""
        import ctypes
        from ctypes import wintypes as w
        adv, k32 = self._load()
        owner, dacl, sd = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
        err = adv.GetNamedSecurityInfoW(str(path), self.SE_FILE_OBJECT, self.OWNER | self.DACL, ctypes.byref(owner),
                                        None, ctypes.byref(dacl), None, ctypes.byref(sd))
        if err:
            raise self._fail("GetNamedSecurityInfoW", err)
        try:
            owner_sid = self._sid_text(owner) if owner.value else ""
            if not dacl.value:
                return owner_sid, None
            info = (w.DWORD * 3)()   # ACL_SIZE_INFORMATION：AceCount、AclBytesInUse、AclBytesFree
            if not adv.GetAclInformation(dacl, info, ctypes.sizeof(info), 2):
                raise self._fail("GetAclInformation")
            aces = []
            for i in range(info[0]):
                ace = ctypes.c_void_p()
                if not adv.GetAce(dacl, i, ctypes.byref(ace)):
                    raise self._fail("GetAce")
                kind, flags = ctypes.c_ubyte.from_address(ace.value).value, ctypes.c_ubyte.from_address(ace.value + 1).value
                if kind in (0, 1):   # ACCESS_ALLOWED_ACE、ACCESS_DENIED_ACE：標頭 4、遮罩 4，接著就是 SID
                    mask = w.DWORD.from_address(ace.value + 4).value
                    sid = self._sid_text(ctypes.c_void_p(ace.value + 8))
                else:                # 其他種類的格式不一樣：不解析，一律當成看不懂
                    mask, sid = 0xFFFFFFFF, ""
                aces.append((kind, flags, mask, sid))
            return owner_sid, aces
        finally:
            k32.LocalFree(sd)

    def name(self, sid: str) -> str:
        """顯示用的帳號名稱；查不到就用 SID。"""
        import ctypes
        from ctypes import wintypes as w
        adv, k32 = self._load()
        psid = ctypes.c_void_p()
        if not adv.ConvertStringSidToSidW(sid, ctypes.byref(psid)):
            return sid
        try:
            n, d, use = w.DWORD(256), w.DWORD(256), ctypes.c_int()
            name, dom = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256)
            if not adv.LookupAccountSidW(None, psid, name, ctypes.byref(n), dom, ctypes.byref(d), ctypes.byref(use)):
                return sid
            return f"{dom.value}\\{name.value}" if dom.value else name.value or sid
        finally:
            k32.LocalFree(psid)

    def _descriptor(self, sddl: str):
        import ctypes
        adv, _ = self._load()
        sd = ctypes.c_void_p()
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
            raise self._fail("ConvertStringSecurityDescriptorToSecurityDescriptorW")
        return sd

    def make_private_dir(self, path: Path) -> None:
        """資料夾改成只有自己、系統、系統管理員能讀寫，不再繼承上一層的權限；裡面已經有的東西重新套用。"""
        import ctypes
        from ctypes import wintypes as w
        adv, k32 = self._load()
        sd = self._descriptor(f"D:P(A;OICI;FA;;;{self.me()})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)")
        try:
            present, defaulted, dacl = w.BOOL(), w.BOOL(), ctypes.c_void_p()
            if not adv.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
                raise self._fail("GetSecurityDescriptorDacl")
            err = adv.SetNamedSecurityInfoW(str(path), self.SE_FILE_OBJECT, self.DACL | self.PROTECTED_DACL,
                                            None, None, dacl, None)
            if err:
                raise self._fail("SetNamedSecurityInfoW", err)
        finally:
            k32.LocalFree(sd)

    def create_private_file(self, path: Path):
        """建立一個新檔，建立的那一刻就只有自己的帳號能讀寫（不是先建立再改權限）。已經有東西在就失敗。
        寫的時候別人打不開（共用模式 0）。回傳可以寫的二進位檔。"""
        import ctypes
        import msvcrt
        from ctypes import wintypes as w
        _, k32 = self._load()

        class SecurityAttributes(ctypes.Structure):
            _fields_ = [("nLength", w.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", w.BOOL)]

        sd = self._descriptor(f"D:P(A;;FA;;;{self.me()})")
        try:
            sa = SecurityAttributes(ctypes.sizeof(SecurityAttributes), sd.value, False)
            h = k32.CreateFileW(str(path), self.GENERIC_WRITE, 0, ctypes.byref(sa), self.CREATE_NEW,
                                self.FILE_ATTRIBUTE_NORMAL, None)
            if h is None or h == ctypes.c_void_p(-1).value:
                code = ctypes.get_last_error()
                if code in (80, 183):   # ERROR_FILE_EXISTS、ERROR_ALREADY_EXISTS
                    raise FileExistsError(code, "已經有這個檔", str(path))
                raise self._fail("CreateFileW", code)
        finally:
            k32.LocalFree(sd)
        try:
            fd = msvcrt.open_osfhandle(h, os.O_WRONLY | os.O_BINARY)
        except Exception:
            k32.CloseHandle(h)
            raise
        return os.fdopen(fd, "wb")


class _PosixAcl:
    """不是 Windows（只有在別的系統上跑測試時）：擁有者是自己，而且群組、其他人都沒有權限。"""

    def me(self) -> str:
        return str(os.getuid())

    def describe(self, path: Path):
        s = os.stat(path)
        aces = [(0, 0, (s.st_mode >> 6) & 7, str(s.st_uid))]
        if s.st_mode & 0o077:
            aces.append((0, 0, s.st_mode & 0o077, "群組或其他人"))
        return str(s.st_uid), aces

    def name(self, sid: str) -> str:
        return sid

    def make_private_dir(self, path: Path) -> None:
        os.chmod(path, 0o700)

    def create_private_file(self, path: Path):
        return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


_acl = _WinAcl() if os.name == "nt" else _PosixAcl()   # 測試時換成假的


def _who(sid: str) -> str:
    try:
        return _acl.name(sid) if hasattr(_acl, "name") else sid
    except Exception:
        return sid


def private_problem(path: Path | str) -> str | None:
    """這個檔或資料夾是不是只有自己（和系統、系統管理員）能用。是：None；不是：一句話說明還有誰。
    規則：有權限清單；擁有者是自己、系統或系統管理員；每一條都是「允許」或「拒絕」；
    每一條有內容的「允許」（只給裡面的檔案繼承的也算）都是給這三者。"""
    path = Path(path)
    if not path.exists():
        return "找不到"
    try:
        trusted = {_acl.me(), SID_SYSTEM, SID_ADMINS}
        owner, aces = _acl.describe(path)
    except Exception as e:
        return f"讀不到權限（{type(e).__name__}）"
    if aces is None:
        return "沒有設定權限，任何帳號都能讀寫"
    if owner not in trusted:
        return f"擁有者是 {_who(owner)}"
    others: list[str] = []
    for kind, _flags, mask, sid in aces:
        if kind not in (0, 1):
            return "有這個程式看不懂的權限設定"
        if kind == 0 and mask and sid not in trusted:
            others.append(_who(sid))
    if others:
        return "、".join(dict.fromkeys(others)) + " 也能用"
    return None


# ---- 通行碼 ----
def _token_lines(cfg: ServerConfig, token: str) -> list[str]:
    return [f"面板網址（加到書籤）：http://localhost:{cfg.public_port}/",
            f"第一次用瀏覽器開啟時，貼上這組通行碼：{token}",
            "通行碼不要放進網址、不要存成書籤、不要傳給別人。",
            "用 SSH 通道時：ssh 視窗如果出現 Address already in use，代表本機的連接埠被別的程式占用，先不要開面板。"]


def read_token(cfg: ServerConfig) -> str:
    """讀通行碼。資料夾和檔都要只有自己能讀（含擁有者：別的帳號先放好的檔不收），內容要對。不對就丟 TokenError。"""
    p = cfg.token_file
    fix = f"請執行 {CMD} rotate 重新產生"
    if not p.exists():
        raise TokenError(f"還沒有通行碼。請用你自己的 Windows 帳號在這台伺服器執行：{CMD} url")
    who = private_problem(p.parent)
    if who is not None:
        raise TokenError(f"通行碼檔 {p} 不是只有你能讀（所在的資料夾：{who}）。{fix}")
    who = private_problem(p)
    if who is not None:
        raise TokenError(f"通行碼檔 {p} 不是只有你能讀（{who}）。{fix}")
    try:
        with open(p, "rb") as f:
            raw = f.read(1024)
        token = raw.decode("ascii").strip()
    except (OSError, UnicodeDecodeError):
        raise TokenError(f"通行碼檔 {p} 的內容不對。{fix}") from None
    if not TOKEN_RE.fullmatch(token):
        raise TokenError(f"通行碼檔 {p} 的內容不對。{fix}")
    return token


def _write_private(path: Path, token: str) -> None:
    """建立時就只有自己能讀的檔，寫進通行碼並送進硬碟；寫完再檢查一次，不對就刪掉。"""
    def refuse(why: str) -> TokenError:
        return TokenError(f"通行碼檔 {path} 設不了「只有你的帳號能讀」的權限（{why}）。請拿掉 token_file 這一行（用預設位置）")
    try:
        f = _acl.create_private_file(path)
    except Exception as e:
        raise refuse(f"{type(e).__name__}: {e}") from None
    try:
        with f:
            f.write(token.encode("ascii") + b"\n")
            f.flush()
            try:
                os.fsync(f.fileno())   # Windows：FlushFileBuffers
            except (OSError, AttributeError, ValueError):
                pass
        who = private_problem(path)
    except Exception as e:
        who = f"{type(e).__name__}: {e}"
    if who is not None:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise refuse(who)


def create_token(cfg: ServerConfig, *, rotate: bool = False) -> str:
    """沒有通行碼就建立一組；已經有的要通過 read_token 的檢查才用（不通過不會拿來用）。rotate：換一組新的。
    回傳通行碼。資料夾不是只有自己能讀寫就不建立。"""
    p = cfg.token_file
    folder = p.parent
    if not folder.exists() and p == default_token_file():   # 預設位置在自己的使用者資料夾底下：沿用那裡的權限
        folder.mkdir(parents=True, exist_ok=True)
    who = private_problem(folder) if folder.is_dir() else "找不到這個資料夾"
    if who is not None:
        raise TokenError(f"通行碼檔 {p} 設不了「只有你的帳號能讀」的權限（所在的資料夾：{who}）。"
                         "請拿掉 token_file 這一行（用預設位置）")
    if not rotate and p.exists():
        return read_token(cfg)
    token = secrets.token_urlsafe(32)
    if not rotate:
        _write_private(p, token)
        return token
    tmp = folder / f"panel-token.{secrets.token_hex(4)}.tmp"   # 新的檔一樣是建立時就保護好的，再一次換掉舊的
    _write_private(tmp, token)
    try:
        os.replace(tmp, p)
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise TokenError(f"通行碼檔 {p} 換不掉（{type(e).__name__}: {e}）") from None
    who = private_problem(p)
    if who is not None:
        try:
            os.unlink(p)
        except OSError:
            pass
        raise TokenError(f"通行碼檔 {p} 設不了「只有你的帳號能讀」的權限（{who}）。請拿掉 token_file 這一行（用預設位置）")
    return token


# ---- 命令列 ----
def _load_asr(cfg: ServerConfig):
    """照設定載入辨識模型（check --asr）。測試時換成假的，不載入真的模型。"""
    from .whisper_asr import Recognizer
    return Recognizer(cfg.asr.model_dir, device=cfg.asr.device, device_index=cfg.asr.device_index,
                      compute_type=cfg.asr.compute_type)


def _is_tty() -> bool:
    try:
        return bool(sys.stdout.isatty())
    except Exception:
        return False


def _err(*lines: str) -> None:
    for line in lines:
        print(line, file=sys.stderr, flush=True)


def _cmd_check(cfg: ServerConfig, asr: bool) -> int:
    print(f"公司設定檔：{cfg.path}")
    print(f"  伺服器的連接埠：{cfg.port}（只聽本機）")
    print(f"  面板網址：http://localhost:{cfg.public_port}/")
    print(f"  會議資料：{cfg.data_dir}")
    print("  資料夾只有你能讀：是")
    print(f"  辨識模型：{cfg.asr.model_dir}（{cfg.asr.device} 第 {cfg.asr.device_index} 個，{cfg.asr.compute_type}）")
    print(f"  通行碼檔：{cfg.token_file}")
    if cfg.token_file.exists():
        try:
            read_token(cfg)
        except TokenError as e:
            _err(str(e))
            return EXIT_CONFIG
        print("  通行碼：已建立")
    else:
        print(f"  通行碼：還沒建立（請執行 {CMD} url）")
    print("  可以連到公司裡的：" + ("、".join(cfg.outbound_allow) if cfg.outbound_allow else "沒有（這一版不連到任何地方）"))
    if asr:
        print("載入辨識模型中（第一次比較久）…", flush=True)
        try:
            rec = _load_asr(cfg)
        except Exception as e:
            _err(f"辨識模型載入失敗：{type(e).__name__}: {e}", ASR_HINT)
            return 1
        inner = getattr(getattr(rec, "model", None), "model", None)
        device = getattr(inner, "device", None) or cfg.asr.device
        compute = getattr(inner, "compute_type", None) or cfg.asr.compute_type
        print(f"辨識模型載入成功：用的是 {device}（第 {cfg.asr.device_index} 個），{compute}")
    print("結果：設定沒有問題")
    return 0


def _cmd_protect(cfg: ServerConfig) -> int:
    def fail(p: Path, why: str) -> int:
        _err(f"設不了權限：{p}（{why}）。請用你自己的帳號建立這個資料夾，放在 NTFS 磁碟上")
        return 1
    d = cfg.data_dir
    try:
        _acl.make_private_dir(d)
    except Exception as e:
        return fail(d, f"{type(e).__name__}: {e}")
    who = private_problem(d)
    if who is not None:
        return fail(d, who)
    print(f"已設定：{d} 只有你（和系統、系統管理員）能讀寫")
    folder = cfg.token_file.parent
    if cfg.token_file == default_token_file() and not folder.exists():   # 預設位置：沒有就建立（沿用使用者資料夾的權限）
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return fail(folder, f"{type(e).__name__}: {e}")
    who = private_problem(folder) if folder.is_dir() else "找不到這個資料夾"   # 自訂的位置只檢查，不改
    if who is not None:
        return fail(folder, who)
    print(f"已確認：放通行碼的資料夾 {folder} 只有你能讀寫")
    return 0


def _cmd_token(cfg: ServerConfig, rotate: bool) -> int:
    if not _is_tty():   # 轉向到檔案、服務的紀錄：一律不顯示
        _err("通行碼只顯示在終端機畫面上，不寫進檔案")
        return 1
    try:
        token = create_token(cfg, rotate=rotate)
    except TokenError as e:
        _err(str(e))
        return 1
    for line in _token_lines(cfg, token):
        print(line)
    if rotate:
        print("重新啟動會議程式之後才生效；舊的通行碼就不能用了")
    return 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog=CMD, description="公司版的設定：檢查、保護資料夾、通行碼")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="檢查設定檔和資料夾").add_argument(
        "--asr", action="store_true", help="照設定載入一次辨識模型，確認這台伺服器跑得動")
    sub.add_parser("protect", help="把 data_dir 設成只有你（和系統、系統管理員）能讀寫")
    sub.add_parser("url", help="顯示面板網址和通行碼（還沒有就建立）")
    sub.add_parser("rotate", help="換一組新的通行碼")
    args = ap.parse_args(argv)
    try:
        path = config_path()
        if path is None:
            _err(f"找不到公司設定檔：{DEFAULT_PATH}（或環境變數 {ENV} 指到的檔）")
            sys.exit(EXIT_CONFIG)
        cfg = load(path, privacy=args.cmd != "protect")   # 只有 protect 不先檢查「只有你能讀」（它就是來設的）
    except ConfigError as e:
        _err(str(e))
        sys.exit(EXIT_CONFIG)
    if args.cmd == "check":
        code = _cmd_check(cfg, args.asr)
    elif args.cmd == "protect":
        code = _cmd_protect(cfg)
    else:
        code = _cmd_token(cfg, rotate=args.cmd == "rotate")
    sys.exit(code)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    main()
