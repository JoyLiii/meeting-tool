"""python -m meeting_tool.desk：公司小程式版的入口。

    python -m meeting_tool.desk [--setup] [--check] [--port N] [--no-browser] [--dev] [--debug]

公司的電腦上套件只裝在專案資料夾的 .venv 裡，所以實際上是用 desk-start.cmd 啟動（它用 .venv 裡的 Python 執行上面
這一行，選項原樣帶過來）；印給使用者看的指令也都寫成 desk-start.cmd（shared.SETUP_HOW）。用別的 Python 執行、
而那個 Python 沒有裝需要的套件時，印一句說明就結束（NO_PACKAGES），不是一大段追蹤。

啟動的順序（任何一步不對就不啟動、說明原因；絕不改用家用的設定，也絕不連到 Claude）：
1. 這台電腦有公司網頁版的設定（server.json）：不啟動。
2. 加了 --setup，或這台電腦還沒有設定：在終端機跑設定精靈（setup.py），做完接著啟動。不是在終端機裡：不啟動。
3. 讀設定檔（desk.json）。讀不到或內容不對：不啟動。
4. 從 Windows 認證管理員拿這個位址的金鑰。沒有：不啟動。
5. 標記這個程式是小程式版（之後任何要連 Claude 的程式都會被擋下）、把會議資料夾指到設定的位置。
6. --check：檢查公司的模型服務，印出結果就結束，什麼都不開。
7. 檢查公司的模型服務（只送固定的測試內容）。連不上、某一項不能用都照樣啟動，只是印出來。
8. 佔住連接埠（被占用就不啟動）、開面板、開瀏覽器。Ctrl+C 結束。

主控台只印一行一行的字：程式裡記下的錯誤也只印一行（訊息加上錯誤的類別名稱），不印一大段追蹤；要看完整的加 --debug。
金鑰不會出現在任何一種寫法裡（Secret 印不出內容，模型服務的錯誤也不帶著原本的例外）。
"""
from __future__ import annotations

import argparse
import importlib.util
import logging
import os
import sys
import webbrowser

from .shared import SETUP_HOW   # 只用標準函式庫：下面那幾個匯入失敗時也要說得出該怎麼做

# 這個 Python 沒有裝小程式版需要的套件（用了系統的 python，而不是專案資料夾 .venv 裡的那一個；或還沒安裝）
NO_PACKAGES = ("無法啟動：這個 Python 沒有裝小程式版需要的套件（少了 {name}）。請改用資料夾裡的 desk-start.cmd 啟動"
               "（它用的是 .venv 裡裝好的那一份）；還沒安裝的話，先做 README「公司小程式版」的第 1 步。")

try:
    from .. import server, server_config
    from . import app as desk_app
    from . import config, gateway, secret, setup
except ModuleNotFoundError as _missing:
    if (_missing.name or "").split(".")[0] == "meeting_tool":   # 專案自己的檔不見了：那是另一回事，照原樣丟
        raise
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError, OSError):
            pass
    print(NO_PACKAGES.format(name=_missing.name), file=sys.stderr, flush=True)
    sys.exit(1)

log = logging.getLogger("meeting_tool.desk")

EXIT_CONFIG = server_config.EXIT_CONFIG   # 78：設定有問題（和一般的 1 分開）

# 不啟動時說明原因的句子
DESK_STOP = ("程式不會改用別的設定，也不會連到 Claude。請修好之後再啟動；最簡單的方法是重新設定一次："
             + SETUP_HOW)
DESK_NO_CONFIG = "無法啟動：這台電腦還沒有設定公司小程式版。請" + SETUP_HOW
DESK_NO_KEY = ("無法啟動：Windows 認證管理員裡找不到 {origin} 可以用的金鑰（可能還沒設定、設定檔裡的網址被改過，"
               "或存的內容不是金鑰）。請重新設定一次：" + SETUP_HOW)
DESK_AND_WEB = ("無法啟動：這台電腦同時有公司網頁版的設定（server.json）。小程式版和網頁版不能在同一個地方一起用，"
                "請先移走其中一個的設定。")
DESK_PORT_BUSY = ("無法啟動：連接埠 {port} 已經被別的程式占用。可能是會議助手已經開著：找到那個視窗用它就好，"
                  "或關掉它再啟動。")
CHECK_ANTHROPIC = "提醒：這台電腦裝了 Claude 的套件（小程式版用不到，也不會用到；建議移除）。"
# 啟動時印在主控台的句子
PANEL_AT = "面板：{url}"
TOKEN_NOTE = "這個網址含通行碼，只在這台電腦上有效，每次啟動都會換。"
HOW_TO_END = "要結束：先在面板按「停止」結束會議，再回到這個視窗按 Ctrl+C。"
CLOSED = "面板已關閉。"
BAD_CONFIG = "無法啟動：{e}"
# 流程裡另外需要的幾句
SETUP_NEEDS_TERMINAL = "無法設定：設定要在終端機視窗裡做（要在那裡輸入金鑰）。請" + SETUP_HOW
SETUP_THEN_START = "接下來直接啟動，不用再執行一次。"
SETUP_THEN_CHECK = "接下來檢查公司的模型服務。"
SETUP_CANCELLED = "已取消設定。"
CANCELLED = "已取消。"
DESK_NO_DATA_DIR = "無法啟動：會議資料的資料夾 {dir} 建不起來（{name}）。"
BROWSER_FAILED = "沒辦法自動開瀏覽器，請自己把上面那行「面板：」後面的網址貼到瀏覽器"
PORT_RANGE = "--port 要是 1024 到 65535 的數字"


# ---- 主控台 ----
class OneLine(logging.Formatter):
    """一筆記錄只印一行：時間、訊息；有例外的話後面加上（例外的類別名稱），不印追蹤。"""

    def format(self, record: logging.LogRecord) -> str:
        text = " ".join(record.getMessage().splitlines())
        if record.exc_info and record.exc_info[0] is not None:
            text += f"（{record.exc_info[0].__name__}）"
        return f"{self.formatTime(record)} {text}"

    def formatException(self, ei) -> str:
        return ""


def console_logging(debug: bool) -> tuple[logging.Handler, int]:
    """家用的 server.main 沒有設定記錄，Python 會把每一筆錯誤連同追蹤印在使用者盯著看的視窗裡。
    這裡在最上層裝一個：平常只印警告以上、一筆一行；--debug 連一般的訊息和完整的追蹤都印。
    回傳（裝上去的那一個, 原本的等級），結束時交給 restore_logging 拆掉。"""
    root = logging.getLogger()
    handler = logging.StreamHandler(sys.stderr)
    if debug:
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(message)s"))
    else:
        handler.setLevel(logging.WARNING)
        handler.setFormatter(OneLine())
    old = root.level
    if debug:
        root.setLevel(logging.INFO)
    root.addHandler(handler)
    return handler, old


def restore_logging(installed: tuple[logging.Handler, int]) -> None:
    handler, old = installed
    root = logging.getLogger()
    root.removeHandler(handler)
    root.setLevel(old)


def say(*lines: str) -> None:
    for line in lines:
        print(line, flush=True)


def refuse(*lines: str, code: int = EXIT_CONFIG) -> None:
    """不啟動：把原因印出來就結束。78 是設定的問題，1 是其他（連接埠被占用）。"""
    for line in lines:
        print(line, file=sys.stderr, flush=True)
    sys.exit(code)


def _utf8(stream) -> None:
    try:
        stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError, OSError):   # 被換成別的東西的輸出（沒有這個方法）：照原樣
        pass


def _is_terminal() -> bool:
    """是不是在終端機裡（有人可以打字）。設定精靈要問問題、要輸入金鑰，不是的話不能跑。
    Windows 上「什麼都沒有」的輸入（NUL，排程或別的程式啟動時常見）isatty() 也會說是，所以再問一次系統它是不是真的主控台。"""
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        if os.name != "nt":
            return True
        import ctypes
        import msvcrt
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)   # 自己的一份：設定參數型別不會影響程式其他地方
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetConsoleMode.restype = wintypes.BOOL
        mode = wintypes.DWORD()
        return bool(kernel32.GetConsoleMode(msvcrt.get_osfhandle(sys.stdin.fileno()), ctypes.byref(mode)))
    except (AttributeError, ValueError, OSError):
        return False


def _web_config_present() -> bool:
    """這台電腦有沒有公司網頁版的設定（server.json；檔名差一點、環境變數指到不存在的檔也算）。只看，不讀內容。"""
    try:
        return server_config.config_path() is not None
    except server_config.ConfigError:
        return True


def _claude_package_installed() -> bool:
    """有沒有裝 Claude 的套件。只查找得到找不到，不載入它。"""
    try:
        return importlib.util.find_spec("anthropic") is not None
    except (ImportError, ValueError):
        return False


def open_browser(sock, url: str) -> None:
    """用預設的瀏覽器開面板。網址裡的通行碼在 # 後面，瀏覽器不會把那一段送給任何伺服器。
    先讓連接埠開始排隊收連線：瀏覽器比伺服器早一步連過來也不會被拒絕，伺服器一開始處理就接上。"""
    try:
        sock.listen(128)
        webbrowser.open(url)
    except Exception:
        say(BROWSER_FAILED)


# ---- 各個步驟 ----
def run_setup(dev: bool) -> None:
    try:
        setup.run(dev=dev)
    except (KeyboardInterrupt, EOFError):   # 按了 Ctrl+C，或輸入到一半被關掉：什麼都沒存
        say("", SETUP_CANCELLED)
        sys.exit(1)


def examine(cfg, gw, parts, *, full: bool, starting: bool):
    """檢查公司的模型服務，做完一項印一行。模型服務不收某個參數、程式改用別的送法時，那一行警告是檢查當下
    由記錄印出來的（stt.py、chat.py），這裡緊接著印怎麼讓它記住。"""
    say(desk_app.CHECKING)

    def each(label: str, ok: bool, sentence: str, stepped: bool) -> None:
        if stepped:
            say(desk_app.STEP_HINT)
        say(desk_app.line(label, ok, sentence, starting=starting))

    return desk_app.health(cfg, gw, parts, full=full, each=each)


def check(cfg, gw, parts) -> int:
    """--check：檢查一遍（比啟動時多試一次會後摘要的格式），印出結果。全部可以用回傳 0，否則 1。"""
    items = examine(cfg, gw, parts, full=True, starting=False)
    if _claude_package_installed():
        say(CHECK_ANTHROPIC)
    return 0 if all(ok for _, ok, _ in items) else 1


def serve(cfg, gw, parts, args) -> None:
    import uvicorn

    say(*desk_app.header(cfg))
    examine(cfg, gw, parts, full=False, starting=True)
    port = args.port if args.port is not None else cfg.port
    try:
        sock = server.bind_port(port)
    except OSError:
        refuse(DESK_PORT_BUSY.format(port=port), code=1)
    try:
        app = desk_app.make_app(cfg, gw, parts=parts, port=port)
        url = f"http://127.0.0.1:{port}/#token={app.state.app.token}"
        say(PANEL_AT.format(url=url), TOKEN_NOTE, HOW_TO_END)
        if not args.no_browser:
            open_browser(sock, url)
        uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])
    except KeyboardInterrupt:   # Ctrl+C：uvicorn 已經正常收尾
        pass
    finally:
        sock.close()
    say(CLOSED)


def run(args) -> None:
    if _web_config_present():
        refuse(DESK_AND_WEB)
    # 還沒有設定：環境變數沒設，預設的資料夾裡也沒有任何像設定檔的東西。
    # （環境變數有設卻指到不存在的檔，或檔名打錯：那是設定有問題，走下面的 load，不會自動重新設定。）
    if args.setup or not config.present():
        if not _is_terminal():
            refuse(SETUP_NEEDS_TERMINAL if args.setup else DESK_NO_CONFIG)
        run_setup(args.dev)
        say("", SETUP_THEN_CHECK if args.check else SETUP_THEN_START, "")   # 設定完不會停下來：說一聲接著要做什麼
    try:
        cfg = config.load()
    except config.ConfigError as e:
        refuse(BAD_CONFIG.format(e=e), DESK_STOP)
    key = secret.load(cfg.origin)
    if key is None:   # 沒存、讀不到，或存的東西不是金鑰：都不送出去、不顯示
        refuse(DESK_NO_KEY.format(origin=cfg.origin))
    config.activate(cfg)   # 從這裡開始，這個程式裡任何要連 Claude 的程式都會被擋下
    os.environ["MEETING_TOOL_DATA"] = str(cfg.data_dir)   # 和公司網頁版、--data 一樣的做法
    try:
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        refuse(DESK_NO_DATA_DIR.format(dir=cfg.data_dir, name=type(e).__name__), DESK_STOP)
    try:
        gw = gateway.from_config(cfg, key)
    except config.ConfigError as e:
        refuse(BAD_CONFIG.format(e=e), DESK_STOP)
    try:
        parts = desk_app.parts(cfg)
        if args.check:
            sys.exit(check(cfg, gw, parts))
        serve(cfg, gw, parts, args)
    finally:
        gw.close()


def main(argv: list[str] | None = None) -> None:
    _utf8(sys.stdout)
    _utf8(sys.stderr)
    ap = argparse.ArgumentParser(prog="desk-start.cmd", description="會議助手・公司小程式版")
    ap.add_argument("--setup", action="store_true", help="重新設定（公司模型服務的網址、金鑰、模型、資料放哪裡）")
    ap.add_argument("--check", action="store_true", help="只檢查公司的模型服務能不能用，印出結果就結束，不開面板")
    ap.add_argument("--port", type=int, default=None, help="面板的連接埠（不給就用設定檔的，預設 8780）")
    ap.add_argument("--no-browser", action="store_true", help="不要自動開瀏覽器，只印出面板的網址")
    ap.add_argument("--dev", action="store_true",
                    help="開發用：設定只寫到環境變數 MEETING_TOOL_DESK 指的檔，不寫到平常的位置")
    ap.add_argument("--debug", action="store_true",
                    help="主控台印出完整的錯誤追蹤和一般訊息（平常一筆只印一行；過濾掉的句子也會印在這個視窗）")
    args = ap.parse_args(argv)
    if args.port is not None and not 1024 <= args.port <= 65535:
        ap.error(PORT_RANGE)
    installed = console_logging(args.debug)
    try:
        run(args)
    except KeyboardInterrupt:   # 還沒開面板就按了 Ctrl+C（例如檢查到一半）
        say(CANCELLED)
        sys.exit(1)
    finally:
        restore_logging(installed)


if __name__ == "__main__":
    main()
