"""手機、平板經過 Tailscale 連線：設定檔與狀態檢查。

程式**不改 Tailscale 的設定**，只讀 `tailscale status --json` 和 `tailscale serve status --json`。
`tailscale serve` 由使用者自己執行一次。

用法：
  .venv\\Scripts\\python.exe -X utf8 -m meeting_tool.remote setup    讀 Tailscale，確認後把這台電腦的名稱和擁有者帳號寫進設定檔
  .venv\\Scripts\\python.exe -X utf8 -m meeting_tool.remote status   檢查 Tailscale 的狀態和設定檔對不對得上

設定檔：環境變數 MEETING_TOOL_REMOTE 指定的檔案；沒有指定就是 %LOCALAPPDATA%\\meeting_tool\\remote.json。
名稱和帳號只從這裡來，不從請求標頭推，也不用 *.ts.net 萬用比對。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

Run = Callable[[list[str], float], str]   # （指令, 逾時秒數）→ 標準輸出；失敗丟例外
TIMEOUT = 3.0
STATUS_CMD = ["tailscale", "status", "--json"]
SERVE_CMD = ["tailscale", "serve", "status", "--json"]
SETUP_CMD = "python -m meeting_tool.remote setup"
CERT_HINT = "HTTPS 憑證還沒開啟（Tailscale 管理頁 → DNS → HTTPS Certificates）"
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


class ConfigError(ValueError):
    """設定檔不存在、讀不到或內容不對。訊息直接給使用者看。"""


# ---- 設定檔 ----
@dataclass
class RemoteConfig:
    host: str                        # 這台電腦的 MagicDNS 名稱，結尾不帶點，例如 pc.example.ts.net
    owner: str                       # 唯一接受的 Tailscale 帳號，例如 owner@example.com
    port: int = 8766                 # 遠端專用的本機連接埠（只綁 127.0.0.1，由 tailscale serve 轉進來）
    public_port: int = 443           # tailscale serve 在 Tailscale 上聽的連接埠
    allow_pc_capture: bool = False   # 遠端可以用這台電腦的麥克風、系統音訊開會
    allow_screen: bool = False       # 遠端可以列出、預覽、擷取這台電腦的視窗

    def public_host(self) -> str:
        """手機連線時的 Host：443 不寫連接埠，其他的寫成「名稱:埠」。"""
        return self.host if self.public_port == 443 else f"{self.host}:{self.public_port}"

    def public_origin(self) -> str:
        return "https://" + self.public_host()


def normalize_host(host) -> str:
    """去掉前後空白和結尾的一個點（tailscale status 的 DNSName 結尾有點），轉成小寫。"""
    h = host.strip().lower() if isinstance(host, str) else ""
    return h[:-1] if h.endswith(".") else h


def valid_host(host: str) -> bool:
    """看起來像 DNS 名稱：至少兩段，每段是英數字和減號，最後一段不是純數字（排除 IP 位址）。"""
    labels = host.split(".")
    return (0 < len(host) <= 253 and len(labels) >= 2 and all(_LABEL.fullmatch(x) for x in labels)
            and not labels[-1].isdigit())


def _port(d: dict, key: str) -> int:
    v = d[key]
    if type(v) is not int or not 1 <= v <= 65535:   # bool 也是 int，要排除
        raise ConfigError(f"{key} 要是 1 到 65535 的整數，現在是 {v!r}")
    return v


def from_dict(d) -> RemoteConfig:
    """檢查欄位並建立設定。不對就丟 ConfigError。"""
    if not isinstance(d, dict):
        raise ConfigError("內容要是一個 JSON 物件（{...}）")
    extra = sorted(set(d) - {f.name for f in fields(RemoteConfig)})
    if extra:
        raise ConfigError(f"不認得的欄位：{'、'.join(map(str, extra))}")
    for k in ("host", "owner"):
        if k not in d:
            raise ConfigError(f"少了 {k}")
    host = normalize_host(d["host"])
    if not valid_host(host):
        raise ConfigError(f"host 要是這台電腦在 Tailscale 的名稱（例如 pc.example.ts.net），現在是 {d['host']!r}")
    owner = d["owner"].strip() if isinstance(d["owner"], str) else ""
    if not owner or len(owner) > 256 or not re.fullmatch(r"[^\s\x00-\x1f\x7f]+", owner):
        raise ConfigError(f"owner 要是 Tailscale 的登入帳號（例如 owner@example.com），現在是 {d['owner']!r}")
    out = {"host": host, "owner": owner}
    for k in ("port", "public_port"):
        if k in d:
            out[k] = _port(d, k)
    for k in ("allow_pc_capture", "allow_screen"):
        if k in d:
            if type(d[k]) is not bool:   # 字串 "false" 會被當成真：一律只收 true／false
                raise ConfigError(f"{k} 要是 true 或 false，現在是 {d[k]!r}")
            out[k] = d[k]
    return RemoteConfig(**out)


def config_path() -> Path:
    env = os.environ.get("MEETING_TOOL_REMOTE")
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "meeting_tool" / "remote.json"


def load(path: Path | str | None = None) -> RemoteConfig:
    """讀設定檔。沒有、讀不到、內容不對都丟 ConfigError，訊息寫明怎麼處理。"""
    path = Path(path) if path else config_path()
    try:
        text = path.read_text(encoding="utf-8-sig")   # 記事本存的檔開頭可能有 BOM
    except FileNotFoundError:
        raise ConfigError(f"還沒有遠端設定（{path}）。請先執行 {SETUP_CMD}") from None
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"讀不到遠端設定 {path}：{e}") from None
    try:
        d = json.loads(text)
    except ValueError as e:
        raise ConfigError(f"遠端設定 {path} 不是正確的 JSON（{e}）。請修正或重新執行 {SETUP_CMD}") from None
    try:
        return from_dict(d)
    except ConfigError as e:
        raise ConfigError(f"遠端設定 {path} 不對：{e}。請修正或重新執行 {SETUP_CMD}") from None


def save(cfg: RemoteConfig, path: Path | str | None = None) -> Path:
    """先寫到同一個資料夾的暫存檔、送進硬碟，再一次換掉原本的檔。中途失敗時原本的檔不變。"""
    cfg = from_dict(asdict(cfg))   # 寫之前一樣檢查，不寫出讀不回來的檔
    path = Path(path) if path else config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(asdict(cfg), ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


# ---- 讀 Tailscale 的狀態（只讀，不改） ----
def tailscale_exe() -> str | None:
    """找 tailscale 指令（只找，不執行）。Windows 先用預設的安裝位置（%ProgramFiles%\\Tailscale\\tailscale.exe）：
    shutil.which 在 Windows 上會先找目前的資料夾，那裡放一個 tailscale.cmd 就會被當成 tailscale 執行（每 60 秒一次，
    還可以假造「正常」的結果、讓 setup 寫進假的名稱和帳號）。沒有安裝在那裡才照 PATH 找，
    而且不接受相對路徑或目前資料夾裡的（PATH 裡有「.」或空的項目時也一樣）。"""
    if os.name == "nt":
        p = Path(os.environ.get("ProgramFiles") or r"C:\Program Files") / "Tailscale" / "tailscale.exe"
        if p.is_absolute() and p.is_file():
            return str(p)
    exe = shutil.which("tailscale")
    if exe is None:
        return None
    try:
        found = Path(exe)
        if not found.is_absolute() or found.resolve().parent == Path.cwd().resolve():
            return None
    except OSError:
        return None
    return exe


def _run(cmd: list[str], timeout: float) -> str:
    """真的執行 tailscale 指令。只准讀狀態的那兩個，其他一律拒絕。測試一律換成假的。"""
    if cmd not in (STATUS_CMD, SERVE_CMD):
        raise ValueError(f"只能執行讀狀態的 tailscale 指令，不能執行：{' '.join(cmd)}")
    exe = tailscale_exe()
    if exe is None:
        raise FileNotFoundError("tailscale")
    r = subprocess.run([exe, *cmd[1:]], capture_output=True, timeout=timeout, encoding="utf-8", errors="replace",
                       stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        lines = (r.stderr or r.stdout or "").strip().splitlines()
        raise RuntimeError(lines[0][:200] if lines else f"結束代碼 {r.returncode}")
    return r.stdout


def _read_json(run: Run | None, cmd: list[str]) -> tuple[object, str]:
    """執行指令並解析 JSON。回傳（內容, 錯誤）；不丟例外，出錯時錯誤是給人看的原因。"""
    name = " ".join(cmd[:-1])
    try:
        out = (run or _run)(list(cmd), TIMEOUT)
    except FileNotFoundError:
        return None, "找不到 tailscale 指令（Tailscale 沒有安裝，或不在 PATH 裡）"
    except (subprocess.TimeoutExpired, TimeoutError):
        return None, f"{name} 超過 {TIMEOUT:.0f} 秒沒有回應"
    except Exception as e:
        return None, f"{name} 失敗：{e}"
    try:
        return json.loads(out), ""
    except (TypeError, ValueError):
        return None, f"{name} 回傳的不是 JSON"


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _str(v) -> str:
    return v if isinstance(v, str) else ""


@dataclass
class TsStatus:
    dns_name: str = ""          # 這台電腦的 MagicDNS 名稱（去掉結尾的點）
    login: str = ""             # 這台電腦登入的帳號
    tagged: bool = False        # 帶 tag 的裝置：不屬於任何人的帳號
    tags: list[str] = field(default_factory=list)
    cert_domains: list[str] = field(default_factory=list)   # 最上層的 CertDomains；空的表示 HTTPS 憑證沒開
    backend_state: str = ""     # Running 才是正常連線中
    error: str = ""             # 讀不到時的原因；有值時其他欄位都不可信


def ts_status(run: Run | None = None) -> TsStatus:
    """讀 `tailscale status --json`。缺欄位當作沒有；讀不到或看不懂時 error 寫原因，不丟例外。"""
    d, err = _read_json(run, STATUS_CMD)
    if err:
        return TsStatus(error=err)
    if not isinstance(d, dict):
        return TsStatus(error="tailscale status 的內容看不懂")
    me = _dict(d.get("Self"))
    tags = me.get("Tags") or []
    tags = [str(t) for t in tags] if isinstance(tags, list) else [str(tags)]
    uid = me.get("UserID")
    user = _dict(_dict(d.get("User")).get(str(uid))) if uid is not None else {}
    certs = d.get("CertDomains") if isinstance(d.get("CertDomains"), list) else []   # 不是 Self 底下的
    return TsStatus(dns_name=normalize_host(me.get("DNSName")), login=_str(user.get("LoginName")).strip(),
                    tagged=bool(tags), tags=tags, cert_domains=[normalize_host(c) for c in certs if _str(c)],
                    backend_state=_str(d.get("BackendState")))


@dataclass
class ServeStatus:
    https: bool = False         # 這個連接埠由 Tailscale 處理 HTTPS
    proxy: str = ""             # https://名稱[:埠]/ 轉到哪裡；沒有設定是空字串
    proxied: bool = False       # 轉到 http://127.0.0.1:<本機連接埠>
    funnel: list[str] = field(default_factory=list)   # 開著 Funnel 的「名稱:埠」（只列這台電腦的名稱）
    # 用 TCP 直接轉到遠端連接埠的（Tailscale 上的連接埠, 轉去的位址, 先解開 TLS）。這種轉法不經過 HTTP，
    # Tailscale 不會刪掉連線者自己帶的身分標頭、也不會填上真的，連得到的人都能冒充擁有者
    tcp_forward: list[tuple[str, str, bool]] = field(default_factory=list)
    error: str = ""


def _local_proxy(proxy: str, port: int) -> bool:
    try:
        u = urlsplit(proxy)
        return (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost") and u.port == port
                and u.path in ("", "/") and not u.query)
    except ValueError:
        return False


def _host_of(hostport: str) -> str:
    return normalize_host(hostport.rsplit(":", 1)[0])


def _forward_port(target: str) -> int | None:
    """TCPForward 的「位址:埠」（例如 127.0.0.1:8766、localhost:8766、[::1]:8766，可能帶 tcp://，或只寫連接埠）
    轉去哪個連接埠。"""
    if target.isascii() and target.isdigit():
        return int(target)
    try:
        return urlsplit(target if "://" in target else "//" + target).port
    except ValueError:
        return None


def _all_configs(d: dict) -> list[dict]:
    """這份 serve 設定，加上底下前景執行的（Foreground）和各個 Service 的設定：每一份都可能有自己的 TCP。"""
    out = [d]
    for key in ("Foreground", "Services"):
        for c in _dict(d.get(key)).values():
            if isinstance(c, dict):
                out += _all_configs(c)
    return out


def serve_status(host: str, run: Run | None = None, *, public_port: int = 443, local_port: int = 8766) -> ServeStatus:
    """讀 `tailscale serve status --json`（ipn.ServeConfig）：
    TCP 以連接埠為鍵（HTTPS: true）；Web 以「名稱:埠」為鍵，Handlers 以路徑為鍵、Proxy 是轉去的網址；
    AllowFunnel 以「名稱:埠」為鍵。前景執行的 serve 在 Foreground 裡（以工作階段為鍵、內容一樣），一起看。
    Funnel 只要這台電腦的名稱有任何一個連接埠開著就列出來（這個名稱開著 Funnel 就不服務）。
    TCP 的 TCPForward（tailscale serve --tcp、--tls-terminated-tcp）只要轉到 local_port 就列出來，
    不管是哪個連接埠、哪個位址、前景或 Service：這種轉法不會加上身分標頭，遠端的身分檢查等於沒有。"""
    d, err = _read_json(run, SERVE_CMD)
    if err:
        return ServeStatus(error=err)
    if d is None:   # 完全沒有 serve 設定時印出 null
        d = {}
    if not isinstance(d, dict):
        return ServeStatus(error="tailscale serve status 的內容看不懂")
    host = normalize_host(host)
    configs = [d] + [c for c in _dict(d.get("Foreground")).values() if isinstance(c, dict)]
    out = ServeStatus()
    funnel: set[str] = set()
    for c in configs:
        if _dict(_dict(c.get("TCP")).get(str(public_port))).get("HTTPS") is True:
            out.https = True
        web = {normalize_host(_str(k)): v for k, v in _dict(c.get("Web")).items()}
        root = _dict(_dict(_dict(web.get(f"{host}:{public_port}")).get("Handlers")).get("/"))
        proxy = _str(root.get("Proxy"))
        if proxy and not out.proxied:
            out.proxy, out.proxied = proxy, _local_proxy(proxy, local_port)
        funnel |= {_str(k) for k, v in _dict(c.get("AllowFunnel")).items() if v is True and _host_of(_str(k)) == host}
    out.funnel = sorted(funnel)
    fwd: set[tuple[str, str, bool]] = set()
    for c in _all_configs(d):
        for port, h in _dict(c.get("TCP")).items():
            target = _str(_dict(h).get("TCPForward")).strip()
            if target and _forward_port(target) == local_port:
                fwd.add((str(port), target, bool(_dict(h).get("TerminateTLS"))))
    out.tcp_forward = sorted(fwd)
    return out


def serve_command(cfg: RemoteConfig) -> str:
    """使用者要自己執行一次的指令（程式不會幫忙執行）。"""
    return f"tailscale serve --bg --https={cfg.public_port} http://127.0.0.1:{cfg.port}"


def check(cfg: RemoteConfig, run: Run | None = None,
          keep: dict | None = None) -> tuple[bool | None, list[str]]:
    """比對 Tailscale 的狀態和設定檔。回傳（結果, 原因），原因先列擋下來的、再列警告：
    - False：不能讓遠端連（名稱或帳號和設定檔不同、帶 tag 的裝置、這個名稱開著 Funnel、
      serve 用 TCP 直接轉到遠端連接埠）→ 遠端一律回 503。
    - None：查不到或還不能用（沒有 tailscale 指令、逾時、看不懂；Tailscale 沒在執行；HTTPS 憑證沒開；
      serve 沒有轉到這裡）→ 照常服務並顯示警告。查得到的這些狀況不會讓別人連進來（每個請求本來就會檢查身分），
      只是手機可能連不到；查不到時看不出設定，照常服務。HTTPS 憑證沒開時 serve 一定不能用，所以算 None，不算 False。
    - True：都對得上。
    兩個指令分開判斷：status 查不到時，serve 看得到 Funnel 開著照樣是 False。
    keep：伺服器的定時檢查每次傳同一個 dict 進來，記著每個指令上次讀到的擋下原因。這次某個指令查不到（逾時、失敗）時，
    那個指令上次讀到的擋下原因照樣算：例如上次看到 TCP 直接轉進來（身分標頭可以假造），不會因為一次逾時就放行；
    要等那個指令再讀到、而且沒有問題才解除。"""
    bad_st: list[str] = []
    bad_sv: list[str] = []
    warn: list[str] = []
    keep = {} if keep is None else keep
    st = ts_status(run)
    if st.error:
        bad_st = list(keep.get("status", []))
        if bad_st:
            warn.append(f"查不到 Tailscale 的狀態：{st.error}。上次讀到的 Tailscale 狀態有問題，還沒確認排除：先照樣擋下")
        else:
            warn.append(f"查不到 Tailscale 的狀態：{st.error}。照常服務，每個請求仍會檢查身分")
    else:
        if st.backend_state != "Running":
            warn.append(f"Tailscale 沒有在連線（狀態：{st.backend_state or '不明'}），手機連不到。請開啟 Tailscale 並登入")
        else:
            if st.dns_name != cfg.host:
                bad_st.append(f"這台電腦在 Tailscale 的名稱是 {st.dns_name or '（沒有）'}，和設定檔的 {cfg.host} 不同。"
                              f"請重新執行 {SETUP_CMD}")
            if st.tagged:
                bad_st.append(f"這台電腦在 Tailscale 是帶 tag 的裝置（{'、'.join(st.tags)}），不屬於任何人的帳號，"
                              "無法確認連進來的是不是本人。請用自己的帳號登入這台電腦的 Tailscale")
            elif st.login != cfg.owner:   # 和每個請求的檢查（RemoteGate）一樣一字不差：大小寫不同時手機一律被擋，這裡也不能說正常
                bad_st.append(f"這台電腦登入的 Tailscale 帳號是 {st.login or '（沒有）'}，和設定檔的擁有者 {cfg.owner} 不同"
                              f"（大小寫也要一樣）。請重新執行 {SETUP_CMD}")
            if not st.cert_domains:
                warn.append(CERT_HINT + "，手機還連不到")
            elif cfg.host not in st.cert_domains:
                warn.append(f"HTTPS 憑證裡沒有 {cfg.host}（有的是 {'、'.join(st.cert_domains)}）")
        keep["status"] = list(bad_st)
    sv = serve_status(cfg.host, run, public_port=cfg.public_port, local_port=cfg.port)
    if sv.error:
        warn.append(f"查不到 tailscale serve 的設定：{sv.error}")
        bad_sv = list(keep.get("serve", []))
        if bad_sv:
            warn.append("上次讀到的 tailscale serve 設定有問題，還沒確認排除：先照樣擋下")
    else:
        for hp in sv.funnel:
            bad_sv.append(f"{hp} 開著 Funnel，網際網路上任何人都連得到這個名稱。"
                          f"請關掉 Funnel（tailscale funnel --https={hp.rsplit(':', 1)[-1]} off）")
        for port, target, tls in sv.tcp_forward:
            flag = "--tls-terminated-tcp" if tls else "--tcp"
            bad_sv.append(f"tailscale serve 把連接埠 {port} 用 TCP 直接轉到 {target}：這種轉法 Tailscale 不會填上連線者的帳號，"
                          f"連得到的人都能冒充擁有者。請關掉（tailscale serve {flag}={port} off），只用 {serve_command(cfg)}")
        if not (sv.https and sv.proxied):
            now = f"現在轉到 {sv.proxy}" if sv.proxy else "現在沒有設定"
            warn.append(f"tailscale serve 還沒設定好：{cfg.public_origin()}/ 要轉到 http://127.0.0.1:{cfg.port}"
                        f"（{now}）。請自己執行一次：{serve_command(cfg)}")
        keep["serve"] = list(bad_sv)
    bad = bad_st + bad_sv
    return (False if bad else None if warn else True), bad + warn


# ---- 指令 ----
def setup(*, run: Run | None = None, ask: Callable[[str], str] = input, out: Callable[[str], None] = print,
          path: Path | str | None = None) -> int:
    """讀 Tailscale 的名稱和帳號，使用者回答 y 才寫進設定檔，再印出要自己執行的 serve 指令。"""
    path = Path(path) if path else config_path()
    st = ts_status(run)
    if st.error:
        out(f"讀不到 Tailscale 的狀態：{st.error}")
        out("請先安裝並開啟 Tailscale、用你自己的帳號登入，再執行一次。")
        return 1
    if st.backend_state != "Running":
        out(f"Tailscale 沒有在連線（狀態：{st.backend_state or '不明'}）。請開啟 Tailscale 並登入，再執行一次。")
        return 1
    if st.tagged:
        out(f"這台電腦在 Tailscale 是帶 tag 的裝置（{'、'.join(st.tags)}），不屬於任何人的帳號。")
        out("遠端只接受本人的帳號：請用你自己的帳號登入這台電腦的 Tailscale（不要用 tag），再執行一次。")
        return 1
    old = None
    try:
        old = load(path)
    except ConfigError as e:
        if path.exists():
            out(f"原本的設定檔有問題，會整個重寫：{e}")
    keep = {k: getattr(old, k) for k in ("port", "public_port", "allow_pc_capture", "allow_screen")} if old else {}
    try:
        cfg = from_dict({"host": st.dns_name, "owner": st.login, **keep})
    except ConfigError as e:
        out(f"查不到這台電腦在 Tailscale 的名稱或登入的帳號（MagicDNS 可能沒有開啟）：{e}")
        return 1
    out("在這台電腦的 Tailscale 讀到：")
    out(f"  名稱：{cfg.host}")
    out(f"  帳號：{cfg.owner}")
    out("之後只有用這個帳號登入 Tailscale 的手機、平板連得進來；別的帳號（包括你把這台電腦分享給的人）、"
        "帶 tag 的裝置、經過 Funnel 的連線一律拒絕。")
    out(f"手機網址：{cfg.public_origin()}/")
    if old and (old.host, old.owner) != (cfg.host, cfg.owner):
        out(f"原本設定的是 名稱 {old.host}、帳號 {old.owner}，會被取代。")
    if not st.cert_domains:
        out(f"注意：{CERT_HINT}。開啟之前手機連不到。")
    try:
        answer = ask(f"要寫進設定檔 {path} 嗎？(y/N) ")
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        out("沒有寫入，什麼都沒改。")
        return 1
    try:
        save(cfg, path)
    except OSError as e:
        out(f"寫不進設定檔 {path}：{e}")
        return 1
    out(f"已寫入 {path}。")
    out("")
    out("接下來請你自己在命令列執行一次（本程式不會改 Tailscale 的設定；重開機後設定還在）：")
    out(f"    {serve_command(cfg)}")
    out(f"確認：執行 tailscale serve status，要看到 {cfg.public_origin()} (tailnet only)，"
        f"底下是 proxy http://127.0.0.1:{cfg.port}。")
    out("絕對不要執行 tailscale funnel：那會把這台電腦公開到網際網路上，任何人都連得到。")
    out(f"之後啟動程式時加上 --remote，手機用 Safari 開 {cfg.public_origin()}/。")
    out(f"要暫時關掉遠端：啟動時不加 --remote，或執行 tailscale serve --https={cfg.public_port} off。")
    return 0


def status(*, run: Run | None = None, out: Callable[[str], None] = print, path: Path | str | None = None) -> int:
    """印出設定和 check() 的結果。回傳 0 正常、1 不能讓遠端連（或沒有設定）、2 無法確認或還不能用。"""
    path = Path(path) if path else config_path()
    try:
        cfg = load(path)
    except ConfigError as e:
        out(str(e))
        return 1
    out(f"設定檔：{path}")
    out(f"  名稱：{cfg.host}")
    out(f"  擁有者：{cfg.owner}")
    out(f"  手機網址：{cfg.public_origin()}/")
    out(f"  本機連接埠：127.0.0.1:{cfg.port}")
    out(f"  遠端可以用電腦的麥克風、系統音訊：{'可以' if cfg.allow_pc_capture else '不行'}")
    out(f"  遠端可以看電腦的視窗：{'可以' if cfg.allow_screen else '不行'}")
    ok, reasons = check(cfg, run)
    out({True: "結果：正常",
         False: "結果：不能讓遠端連（遠端一律回 503）",
         None: "結果：無法確認或還不能用（照常服務，顯示警告）"}[ok])
    for r in reasons:
        out(f"  - {r}")
    return {True: 0, False: 1, None: 2}[ok]


def main(argv: list[str] | None = None, *, run: Run | None = None, ask: Callable[[str], str] = input,
         out: Callable[[str], None] = print) -> int:
    from . import server_config
    if server_config.company_mode():   # 公司模式（設定檔有問題也算）：沒有手機、平板連線
        print("公司模式不開手機／平板連線", file=sys.stderr, flush=True)
        sys.exit(server_config.EXIT_CONFIG)
    ap = argparse.ArgumentParser(prog="python -m meeting_tool.remote",
                                 description="手機、平板經過 Tailscale 連線的設定（不會改 Tailscale 的設定）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup", help="讀 Tailscale 的名稱和帳號，確認後寫進設定檔")
    sub.add_parser("status", help="檢查 Tailscale 的狀態和設定檔對不對得上")
    args = ap.parse_args(argv)
    if args.cmd == "setup":
        return setup(run=run, ask=ask, out=out)
    return status(run=run, out=out)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
