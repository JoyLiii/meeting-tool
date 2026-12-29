"""後端：WebSocket 推送，HTTP 接收指令。

只綁定本機位址；每次啟動產生隨機通行碼；檢查 Host 與 Origin，避免瀏覽器裡其他網頁連進來讀逐字稿。

啟動：start.cmd [--port 8765] [--remote]（它執行 .venv\\Scripts\\python.exe -X utf8 -m meeting_tool.server）
--remote：多綁一個本機連接埠給手機、平板（經過使用者自己設定的 tailscale serve）。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import errno
import hmac
import ipaddress
import json
import re
import secrets
import shutil
import logging
import socket
import sqlite3
import sys
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from html import escape as html_escape
from pathlib import Path
from typing import Callable

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from starlette.routing import Match
from starlette.websockets import WebSocketClose, WebSocketDisconnected

from . import ask as ask_mod
from . import dest
from . import glossary as gl
from . import pins as pins_mod
from . import power
from . import project as project_mod
from . import remote as remote_mod
from . import room as room_mod
from . import server_config
from . import store as st
from . import summary as sm
from .analyzer import MissingRecording, stored_cost
from .build import Built, View, build, build_live, finish_live
from .capture import MeetingClock
from .remote import RemoteConfig
from .segmenter import Segmenter
from .replay import Stopped, run_replay
from .server_config import CompanyBlocked, ServerConfig

STATIC = Path(__file__).resolve().parent / "static"
INDEX = STATIC / "index.html"
# img-src blob:：只為了顯示截圖（面板用帶通行碼的 fetch 取圖，轉成 blob 再顯示），其他圖片一律不載入
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src blob:; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
log = logging.getLogger(__name__)
PREVIEW_SEC = 120     # 預覽之後多久內要按「開始擷取」，過期就要重新預覽
PREVIEW_GAP = 1.0     # 兩次預覽至少隔這麼久
NOPANEL_SEC = 60      # 會議中連續這麼久沒有任何面板連著：畫面擷取先停住（使用者看不到「正在擷取」的提示）
API_HOST = dest.ANTHROPIC_HOST
NO_HOST = "查不到模型會連到哪一台主機，沒有送出"
NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
# 兩台裝置同時開著：會議進行中、暫停中、正在結束時不能開始另一場或重播；按鈕當時看到的不是目前那場就不動
LIVE_BUSY = "已經有一場會議在進行或正在結束，請先結束"
STALE = "這場已經結束或換了一場"
# 推送：每個面板一條有上限的佇列加上自己的送出工作
CLIENT_QUEUE = 2000   # 還沒送出的訊息最多積這麼多則；滿了就斷開（關閉碼 4408），面板重連時重新取完整畫面
PING_SEC = 5.0        # 遠端面板：每 5 秒一則 ping（手機 12 秒沒收到任何訊息就自己重連）
STATUS_SEC = 2.0      # 遠端面板：狀態最多每 2 秒送一則，中間的只留最新的
PING = json.dumps({"type": "ping"})

# ---- 手機、平板經過 Tailscale ----
HEALTH_SEC = 60.0     # 每 60 秒讀一次 Tailscale 的狀態（只讀，不改設定）
REMOTE_FILES = ("remote.js", "recorder.js", "rec-worklet.js")   # 只有遠端才載入的檔案，就這三個
# 遠端頁面的 CSP：和電腦的一樣，只多 script-src 'self'（上面三個檔）、script-src blob:（recorder.js 先抓好的 rec-worklet.js：
# 離線時換新的 AudioContext 也載得到）和連回同一個名稱的 wss://、https://（{host} 是 public_host）
CSP_REMOTE = CSP.replace("script-src 'unsafe-inline'", "script-src 'self' blob: 'unsafe-inline'").replace(
    "connect-src 'self'", "connect-src 'self' wss://{host} https://{host}")
TS_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))   # Tailscale 的位址範圍
# 遠端的每個回應都加上（同名的先拿掉）
REMOTE_HEADERS = [(b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff"),
                  (b"referrer-policy", b"no-referrer"), (b"permissions-policy", b"microphone=(self)")]
REMOTE_CAPTURE = ("遠端不能用這台電腦的麥克風或系統音訊開會（手機遺失時，別人就能在家裡錄音）。"
                  "要開放的話，只能在電腦上把 remote.json 的 allow_pc_capture 改成 true，再重新啟動程式")
REMOTE_PROJECT = ("遠端只能選已經在電腦上建好索引的專案資料夾；新的資料夾請在電腦上的面板加"
                  "（檢查路徑時會讀那個資料夾的 README 和大綱）")
REMOTE_DOWN = "手機／平板暫時不能連：這台電腦的 Tailscale 和遠端設定對不上"
HEALTH_PENDING = "程式剛啟動，還在檢查 Tailscale 的狀態，請過幾秒再試"
ROOM_INDEX_RETRY = "電腦暫時讀不到先前的會議資料（可能正在備份或掃毒），錄音留在手機上，稍後會自動再送"
REMOTE_RESUME = ("這場用的是這台電腦的麥克風或系統音訊：遠端不能讓它繼續收音（手機遺失時，別人就能在家裡錄音）。"
                 "請在電腦上按「繼續」；要開放的話，只能在電腦上把 remote.json 的 allow_pc_capture 改成 true，再重新啟動程式")
REMOTE_SCREEN = ("這場正在擷取這台電腦的視窗：遠端不能讓擷取繼續（手機遺失時，別人就能看到電腦畫面）。"
                 "請在電腦上按「繼續」，或先在電腦上停止擷取畫面；要開放的話，只能在電腦上把 remote.json 的 allow_screen "
                 "改成 true，再重新啟動程式")
# 手機收音：電腦、iPad 按的暫停、繼續、停止轉給收音的那支手機
ROOM_ONLY = "手機收音只能單獨選，不能和這台電腦的麥克風、系統音訊一起用"
ROOM_PC = "手機收音只能從手機或平板開始"
ROOM_USED = "這個收音串流已經用過了，請重新整理手機的頁面再開始"
ROOM_OFFLINE = "手機沒有連線，請在手機上按"
ROOM_STOP_OFFLINE = "手機沒有連線。仍要結束嗎？手機上還沒送到的錄音之後補傳進這一場"
ROOM_STOP_WAITING = "已經請手機結束，手機還沒送完錄音。仍要結束嗎？手機上還沒送到的錄音之後補傳進這一場"
ROOM_STOP_IDLE = 20.0   # 按停止之後手機這麼久沒有送新的紀錄（手機狀態不算）就照樣結束；手機沒按停止時伺服器絕不自己結束
# 補傳（會議結束之後、或程式重啟過才送到的手機錄音，見 room.LateRoom）
LATE_RECOVERING = "正在補做這場的辨識，錄音先留在手機上，完成後再送"
LATE_DISCARDING = "這場正在刪除，錄音留在手機上"
LATE_FINISHING = "這場正在收尾，請稍候再送"
LATE_BUSY = "手機正在補傳這場的錄音，傳完再{}"
LATE_TODO = "手機上還有錄音補傳進來，請按「補做辨識」"
LATE_TODO_SUMMARY = "手機上還有錄音補傳進來，請先在上方「沒有正常結束的會議」按「補做辨識」"
# 遠端能用的路由：（方法, 路徑）→ 要 remote.json 的哪個開關打開才行（None：一律可以）。WebSocket 的方法寫成 "WS"。
# 沒列在這裡的一律 404：之後新增的路由（包括在已經開放的路徑上加新的方法）不會不小心開放給遠端。
# 每個路由為什麼開放或不開放，見 tests/test_remote_gate.py
REMOTE_ROUTES: dict[tuple[str, str], str | None] = {
    ("GET", "/"): None, ("WS", "/ws"): None, ("GET", "/api/remote/token"): None,
    **{("GET", f"/{name}"): None for name in REMOTE_FILES},
    ("GET", "/api/meetings"): None, ("GET", "/api/snapshot"): None, ("POST", "/api/replay"): None,
    ("GET", "/api/glossaries"): None,
    ("POST", "/api/live/start"): None,    # 用電腦的麥克風、系統音訊（sys、mic）要 allow_pc_capture：在 live_start 看內容檢查
    ("POST", "/api/live/resume"): None,   # 會重新打開電腦的收音、恢復視窗擷取：在 live_resume 看這場的內容檢查
    ("POST", "/api/live/skip"): None, ("POST", "/api/live/pause"): None, ("POST", "/api/stop"): None,
    ("POST", "/api/mark"): None,
    ("POST", "/api/pins/check"): None,      # 檔案內容由瀏覽器送來，不讀電腦上的路徑
    ("POST", "/api/project/check"): None,   # 只能是已經建好索引的資料夾（電腦上加過的）：在 project_check 看內容檢查
    ("GET", "/api/projects"): None, ("POST", "/api/project/delete"): None,   # 列出、刪除已經建好的索引（原資料夾不動）
    ("POST", "/api/screen/stop"): None,     # 停止擷取只會少擷取，不會多
    ("GET", "/api/screens/{shot_id}"): None,   # 會議裡已經存下的截圖，和逐字稿一樣是會議內容
    ("GET", "/api/unfinished"): None, ("POST", "/api/recover"): None, ("POST", "/api/discard"): None,
    ("POST", "/api/action"): None, ("POST", "/api/open"): None,
    ("POST", "/api/terms/check"): None, ("GET", "/api/key"): None, ("POST", "/api/ask"): None,
    ("GET", "/api/meetings/{mid}/summary/estimate"): None, ("POST", "/api/meetings/{mid}/summary"): None,
    ("GET", "/api/meetings/{mid}/export"): None,
    ("POST", "/api/room/upload"): None, ("GET", "/api/room/state"): None,   # 手機收音：只在遠端連接埠（電腦的連接埠 404）
    ("POST", "/api/room/abandon"): None,   # 不等手機補傳了（只清掉 room_pending，之後送到的照樣收）：電腦和手機都可以按
    # 偵測這台電腦的收音裝置：只有能用電腦收音時才用得到
    ("GET", "/api/devices"): "allow_pc_capture",
    # 列出、預覽、擷取這台電腦的視窗（手機遺失時，別人就能看到電腦畫面）
    ("GET", "/api/screen/windows"): "allow_screen", ("POST", "/api/screen/preview"): "allow_screen",
    ("GET", "/api/screen/preview/{preview_id}"): "allow_screen", ("POST", "/api/screen/preview/drop"): "allow_screen",
    ("POST", "/api/screen/start"): "allow_screen",
}


# ---- 公司版（有 server.json，見 server_config.py）：只做逐字稿，聲音從會議電腦的瀏覽器送進來 ----
# 公司頁面的 CSP：和電腦的一樣，只多 script-src 'self'（recorder.js、pc-capture.js、rec-worklet.js 都用網址載入，沒有 blob:）
CSP_COMPANY = CSP.replace("script-src 'unsafe-inline'", "script-src 'self' 'unsafe-inline'")
assert CSP_COMPANY != CSP and "blob:" not in CSP_COMPANY.split("img-src")[0]
PC_FILES = ("recorder.js", "rec-worklet.js", "pc-capture.js")   # 公司模式的本機連接埠載入的檔案，就這三個
COMPANY_NO_DEVICES = "公司版不使用伺服器的收音裝置／視窗"
COMPANY_OTHER = "公司版沒有這個功能"
COMPANY_DEVICES = "公司版不使用伺服器的麥克風或喇叭，請在瀏覽器選麥克風"
COMPANY_SCREEN = "公司版不能擷取畫面"
COMPANY_PROJECT = "公司版不能使用專案資料夾"
COMPANY_PINS = "公司版這一版只做逐字稿，不能釘選檔案"
COMPANY_ASK = "公司版這一版只做逐字稿，不能提問"
COMPANY_SUMMARY = "公司版這一版只做逐字稿，還不能產生會後摘要"
COMPANY_REPLAY = "公司版不能重播"
COMPANY_ANALYSIS = "公司版不會連到 Claude，這一版只做逐字稿"
COMPANY_SOURCES = "公司版只能用這個瀏覽器的麥克風收音"
COMPANY_EXTRAS = "公司版這一版只做逐字稿，用不到釘選檔案、專案資料夾、畫面截圖和名詞表"
COMPANY_BAD_HOST = ("這個網址不能用。\n請改開：http://localhost:{port}/\n"
                    "用 SSH 通道時，本機的連接埠要和伺服器上 server.json 的 tunnel_port 一樣。\n")
# 公司模式的路由：（方法, 路徑）→ None 是可以用，文字是不能用的原因（403）；**沒列在這裡的一律 403**（COMPANY_OTHER），
# 之後新增的路由不會不小心開放。在 guard() 裡檢查（Host、來源、通行碼之後）。WebSocket 的方法寫成 "WS"。
# 每個路由都要在這裡或 COMPANY_ABSENT 裡，見 tests/test_company_gate.py
COMPANY_ROUTES: dict[tuple[str, str], str | None] = {
    ("GET", "/"): None, ("WS", "/ws"): None,
    **{("GET", f"/{name}"): None for name in PC_FILES},
    ("GET", "/api/meetings"): None, ("GET", "/api/snapshot"): None, ("GET", "/api/glossaries"): None,
    ("POST", "/api/live/start"): None,   # 只能用瀏覽器收音、不分析：在 live_start 看內容檢查
    ("POST", "/api/live/pause"): None, ("POST", "/api/live/resume"): None, ("POST", "/api/live/skip"): None,
    ("POST", "/api/stop"): None, ("POST", "/api/mark"): None, ("POST", "/api/terms/check"): None,
    ("GET", "/api/key"): None,           # 固定回「沒有金鑰」，不讀認證管理員
    ("GET", "/api/unfinished"): None, ("POST", "/api/recover"): None, ("POST", "/api/discard"): None,
    ("POST", "/api/open"): None, ("POST", "/api/action"): None, ("GET", "/api/meetings/{mid}/export"): None,
    ("POST", "/api/room/upload"): None, ("GET", "/api/room/state"): None, ("POST", "/api/room/abandon"): None,
    ("GET", "/api/devices"): COMPANY_DEVICES,
    ("GET", "/api/screen/windows"): COMPANY_SCREEN, ("POST", "/api/screen/preview"): COMPANY_SCREEN,
    ("GET", "/api/screen/preview/{preview_id}"): COMPANY_SCREEN, ("POST", "/api/screen/preview/drop"): COMPANY_SCREEN,
    ("POST", "/api/screen/start"): COMPANY_SCREEN, ("POST", "/api/screen/stop"): COMPANY_SCREEN,
    ("GET", "/api/screens/{shot_id}"): COMPANY_SCREEN,
    ("POST", "/api/project/check"): COMPANY_PROJECT, ("GET", "/api/projects"): COMPANY_PROJECT,
    ("POST", "/api/project/delete"): COMPANY_PROJECT,
    ("POST", "/api/pins/check"): COMPANY_PINS, ("POST", "/api/ask"): COMPANY_ASK,
    ("GET", "/api/meetings/{mid}/summary/estimate"): COMPANY_SUMMARY, ("POST", "/api/meetings/{mid}/summary"): COMPANY_SUMMARY,
    ("POST", "/api/replay"): COMPANY_REPLAY,
}
# 公司模式沒有的網址：和今天電腦的連接埠一樣回 404（手機、平板才用的）
COMPANY_ABSENT: tuple[tuple[str, str], ...] = (("GET", "/remote.js"), ("GET", "/api/remote/token"))
# 伺服器自己寫的句子裡的「手機」「電腦」換成公司版的說法（照這個順序換）。只用在伺服器寫的欄位，不動逐字稿
COMPANY_WORDS = (("手機／平板", "收音的分頁"), ("手機或平板", "收音的分頁"), ("手機、平板", "收音的分頁"),
                 ("這支手機", "收音的分頁"), ("手機收音", "瀏覽器收音"), ("手機", "收音的分頁"),
                 ("這台電腦", "伺服器"), ("電腦", "伺服器"))


def company_text(s: str) -> str:
    """公司模式：伺服器寫的一句話裡，手機 → 收音的分頁、電腦 → 伺服器。"""
    for old, new in COMPANY_WORDS:
        s = s.replace(old, new)
    return s


def company_msg(msg: dict) -> dict:
    """公司模式推送之前：通知、錯誤、警告的句子（和狀態列裡的那一句警告）換成公司版的說法。原本的 dict 不改。"""
    kind = msg.get("type")
    if kind in ("notice", "error", "warning") and isinstance(msg.get("message"), str):
        return {**msg, "message": company_text(msg["message"])}
    if kind == "status" and isinstance(msg.get("status"), dict) and isinstance(msg["status"].get("warning"), str):
        return {**msg, "status": {**msg["status"], "warning": company_text(msg["status"]["warning"])}}
    return msg


def company_index(html: str, cfg: ServerConfig) -> str:
    """公司模式的頁面：<html> 加上 data-company、data-record、data-rec-cfg（送出時才加，檔案不變）。
    data-rec-cfg 是 server.json 的 recorder 八個設定（補好預設值）的 JSON。"""
    rec = json.dumps({k: cfg.recorder[k] for k in server_config.REC_KEYS}, ensure_ascii=False, separators=(",", ":"))
    attrs = f' data-company="1" data-record="1" data-rec-cfg="{html_escape(rec, quote=True)}"'
    return re.sub(r"<html\b", lambda m: m.group(0) + attrs, html, count=1, flags=re.IGNORECASE)   # 用函式：反斜線照原樣


# ---- 公司小程式版（python -m meeting_tool.desk，見 meeting_tool/desk/）：收音、切句在這台電腦，
# 辨識、分析、摘要送到公司的模型服務，不會連到 Claude。create_app(desk=設定) 才是這個模式；家用時這一段都用不到 ----
DESK_OTHER = "小程式版沒有這個功能"
DESK_NO_REPLAY = "小程式版沒有重播"
DESK_NO_FILES = "小程式版還不能用釘選檔案和專案資料夾"
DESK_NO_SCREEN = "小程式版還不能擷取畫面"
DESK_NO_ROOM = "小程式版只用這台電腦的麥克風和系統音訊收音"
DESK_NO_CHAT = "還沒有設定分析用的模型（只能做逐字稿）。要設定請在會議助手的資料夾開終端機，執行 .\\desk-start.cmd --setup"
DESK_BAD_ANALYSIS = "分析只能是 company 或 none"
DESK_NO_MODEL = "無法使用公司的模型：{e}"
DESK_ASK_OFF = "會議進行中、分析選「公司的模型」時才能提問"
DESK_CONSENT = "請先勾選同意，再送出逐字稿"
DESK_NOT_WITH = "小程式版不能和公司網頁版或手機連線一起開"
DESK_NEEDS = "小程式版一定要給辨識、分析、摘要、金鑰狀態的來源"
RECOVER_SENDS = "補做第 {mid} 場：錄音會送到公司的模型服務（{host}）重新辨識"
# 家用的入口（這個檔的 main、run_live.main）在設定成小程式版的電腦上不啟動；{DEFAULT_DIR} 是 desk.config.DEFAULT_DIR
HOME_REFUSED_DESK_PC = (
    "無法啟動：這台電腦設定成「公司小程式版」，不能用家用的方式啟動（家用版會連到 Claude）。請改用資料夾裡的 desk-start.cmd（按兩下就啟動）",
    "如果這台其實是家裡的電腦：把資料夾 {DEFAULT_DIR} 改名或移走（或清掉環境變數 MEETING_TOOL_DESK），就會恢復原狀。")
# 小程式版的路由：（方法, 路徑）→ None 是可以用，文字是不能用的原因（403）；**沒列在這裡的一律 403**（DESK_OTHER），
# 之後新增的路由不會不小心開放。在 guard() 裡檢查（Host、來源、通行碼之後）。WebSocket 的方法寫成 "WS"。
# 每個路由都要在這裡或 DESK_ABSENT 裡，見 tests/test_desk_gate.py
DESK_ROUTES: dict[tuple[str, str], str | None] = {
    ("GET", "/"): None, ("WS", "/ws"): None,
    ("GET", "/api/meetings"): None, ("GET", "/api/snapshot"): None,
    ("GET", "/api/devices"): None,       # 這台電腦的收音裝置
    ("GET", "/api/glossaries"): None,    # 固定的名詞小卡，在這台電腦上，不會送出
    ("POST", "/api/live/start"): None,   # 小程式版的檢查在 live_start 看內容
    ("POST", "/api/live/skip"): None, ("POST", "/api/live/pause"): None, ("POST", "/api/live/resume"): None,
    ("POST", "/api/stop"): None, ("POST", "/api/mark"): None, ("POST", "/api/terms/check"): None,
    ("GET", "/api/key"): None,           # 有沒有設定、連到哪一台；絕不回金鑰
    ("POST", "/api/ask"): None,
    ("GET", "/api/unfinished"): None, ("POST", "/api/recover"): None, ("POST", "/api/discard"): None,
    ("POST", "/api/open"): None, ("POST", "/api/action"): None,
    ("GET", "/api/meetings/{mid}/summary/estimate"): None, ("POST", "/api/meetings/{mid}/summary"): None,
    ("GET", "/api/meetings/{mid}/export"): None,
    ("POST", "/api/replay"): DESK_NO_REPLAY,
    ("POST", "/api/pins/check"): DESK_NO_FILES, ("POST", "/api/project/check"): DESK_NO_FILES,
    ("GET", "/api/projects"): DESK_NO_FILES, ("POST", "/api/project/delete"): DESK_NO_FILES,
    ("GET", "/api/screen/windows"): DESK_NO_SCREEN, ("POST", "/api/screen/preview"): DESK_NO_SCREEN,
    ("GET", "/api/screen/preview/{preview_id}"): DESK_NO_SCREEN, ("POST", "/api/screen/preview/drop"): DESK_NO_SCREEN,
    ("POST", "/api/screen/start"): DESK_NO_SCREEN, ("POST", "/api/screen/stop"): DESK_NO_SCREEN,
    ("GET", "/api/screens/{shot_id}"): DESK_NO_SCREEN,
    ("POST", "/api/room/abandon"): DESK_OTHER,
}
# 小程式版沒有的網址：和今天電腦的連接埠一樣回 404（手機、平板和公司網頁版才用的）
DESK_ABSENT: tuple[tuple[str, str], ...] = (
    ("GET", "/api/remote/token"), ("POST", "/api/room/upload"), ("GET", "/api/room/state"),
    ("GET", "/remote.js"), ("GET", "/recorder.js"), ("GET", "/rec-worklet.js"))


def desk_index(html: str, cfg) -> str:
    """小程式版的頁面：<html> 加上 data-desk 和面板要顯示的幾個名字（送出時才加，檔案不變）。
    只用 cfg.public() 的內容（主機、是不是 http、三個模型的名字）：沒有網址的路徑，更沒有金鑰。"""
    pub = cfg.public()
    vals = (("data-desk", "1"), ("data-desk-host", pub.get("host") or ""),
            ("data-desk-http", "1" if pub.get("plain_http") else ""), ("data-desk-stt", pub.get("stt_model") or ""),
            ("data-desk-chat", pub.get("chat_model") or ""), ("data-desk-sum", pub.get("summary_model") or ""))
    attrs = "".join(f' {k}="{html_escape(str(v), quote=True)}"' for k, v in vals)
    return re.sub(r"<html\b", lambda m: m.group(0) + attrs, html, count=1, flags=re.IGNORECASE)   # 用函式：反斜線照原樣


def _err(e: BaseException) -> str:
    """錯誤給人看的寫法：本身就是完整句子的（遠端的模型服務）照原樣，其他照舊加上類別名稱。"""
    return str(e) if getattr(e, "plain", False) else f"{type(e).__name__}: {e}"


def csp_remote(cfg: RemoteConfig) -> str:
    return CSP_REMOTE.format(host=cfg.public_host())


def remote_index(html: str) -> str:
    """遠端的頁面：<html> 加上 data-remote="1"（送出時才加，檔案不變），面板用它判斷是不是遠端。"""
    return re.sub(r"<html\b", '<html data-remote="1"', html, count=1, flags=re.IGNORECASE)


def same_secret(got: str, want: str | None) -> bool:
    return want is not None and hmac.compare_digest(got.encode("utf-8", "replace"), want.encode("utf-8"))


def tailscale_addr(value: str) -> bool:
    """X-Forwarded-For 的一個位址是不是在 Tailscale 的範圍裡（100.64.0.0/10、fd7a:115c:a1e0::/48）。"""
    try:
        ip = ipaddress.ip_address(value.strip())
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip in net for net in TS_NETS)


def health_lines(ok: bool | None, reasons: list[str]) -> list[str]:
    """主控台顯示的 Tailscale 檢查結果。"""
    head = {True: "手機／平板連線檢查：正常",
            False: "手機／平板連線檢查：設定對不上，手機／平板一律回 503（電腦面板照常）",
            None: "手機／平板連線檢查：無法確認或還不能用（照常服務）"}[ok]
    return [head] + [f"  - {r}" for r in reasons]


def _route_of(routes, scope):
    """和路由器一樣找出這個請求會進哪個路由：先找路徑和方法都對的，沒有就找路徑對、方法不對的（之後回 405）。
    回傳（路由, 方法也對）；都沒有是（None, False）。"""
    partial = None
    for r in routes:
        m, _ = r.matches(scope)
        if m is Match.FULL:
            return r, True
        if m is Match.PARTIAL and partial is None:
            partial = r
    return partial, False


class RemoteGate:
    """遠端連接埠的每個請求（含 WebSocket）在路由之前依序檢查；電腦的連接埠完全不經過這些檢查：
    a. Host 等於設定的名稱（443 以外是「名稱:埠」）             → 403
    b. Tailscale-User-Login 是擁有者、沒有 Tailscale-Funnel-Request → 403
    c. X-Forwarded-For 都在 Tailscale 的位址範圍                 → 403
    d. POST 這類和 WebSocket 一定要帶 Origin，GET 有帶也要相符    → 403（WebSocket 拒絕連線）
    f. 最近一次 Tailscale 檢查說名稱、帳號對不上、開著 Funnel 或用 TCP 直接轉進來，
       或定時檢查已經啟動、第一次還沒做完（程式剛啟動）→ 503（身分檢查過了才說原因）
    e. （方法, 路徑）在 REMOTE_ROUTES 上（要開關的要打開）        → 404
    遠端的每個回應（含拒絕）都加上 no-store、nosniff、no-referrer、只准自己用麥克風。
    是不是遠端只看請求從哪個連接埠進來；經過 serve 時 Host、Origin 都由連線的人決定，不能用來分辨。"""

    def __init__(self, app, state: App, router):
        self.app, self.state, self.router = app, state, router

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket") or not self.state.is_remote(scope):
            await self.app(scope, receive, send)
            return

        async def send_remote(message) -> None:
            if message["type"] == "http.response.start":
                names = {k for k, _ in REMOTE_HEADERS}
                message = {**message, "headers": [(k, v) for k, v in message.get("headers", [])
                                                  if k.lower() not in names] + REMOTE_HEADERS}
            await send(message)

        denied = self.check(scope)
        if denied is None:
            await self.app(scope, receive, send_remote)
            return
        status, msg, reasons = denied
        if scope["type"] == "websocket":   # 還沒接受連線就關掉：伺服器回 403，不會建立連線
            await WebSocketClose(code={403: 4403, 503: 4503}.get(status, 1000))(scope, receive, send)
            return
        if status == 404:   # 和沒有這個路由時一模一樣
            resp = JSONResponse({"detail": "Not Found"}, status_code=404)
        elif scope["path"].startswith("/api/"):
            # 403 帶 gate：是連線檢查擋的，不是收音程式不收這個串流（手機不會因此永久記成「電腦不收」）
            resp = JSONResponse({"detail": msg, **({"gate": True} if status == 403 else {}),
                                 **({"reasons": reasons} if reasons else {})}, status_code=status)
        else:
            resp = PlainTextResponse("\n".join([msg] + [f"- {r}" for r in reasons]), status_code=status)
        await resp(scope, receive, send_remote)

    def check(self, scope) -> tuple[int, str, list[str]] | None:
        """通過就是 None；不通過回傳（狀態碼, 原因, 細節）。"""
        cfg = self.state.remote
        if cfg is None:   # 有遠端連接埠卻沒有遠端設定：一律拒絕
            return 403, "遠端沒有設定", []
        h = Headers(scope=scope)
        hosts = h.getlist("host")
        if len(hosts) != 1 or hosts[0].strip().lower() != cfg.public_host():
            return 403, "不允許的 Host", []
        if "tailscale-funnel-request" in h:
            return 403, "不接受經過 Tailscale Funnel 的連線", []
        logins = h.getlist("tailscale-user-login")
        if len(logins) != 1 or logins[0] != cfg.owner:
            seen = logins[0] if len(logins) == 1 and logins[0] else ""
            return 403, (f"Tailscale 帳號 {seen} 不能連這台電腦" if seen else
                         "沒有 Tailscale 帳號（帶 tag 的裝置，或不是經過 tailscale serve 連進來的）"), []
        hops = ",".join(h.getlist("x-forwarded-for")).split(",")
        if not all(tailscale_addr(x) for x in hops):   # 沒有這個標頭時是 [""]，一樣不通過
            return 403, "連線來源不在 Tailscale 的位址範圍內", []
        origins = h.getlist("origin")
        need = scope["type"] == "websocket" or scope.get("method") not in ("GET", "HEAD")
        if len(origins) > 1 or (need and not origins) or (origins and origins[0] != cfg.public_origin()):
            return 403, "不允許的來源", []
        blocked = self.state.remote_blocked()
        if blocked is not None:
            return 503, REMOTE_DOWN, blocked
        route, full = _route_of(self.router.routes, scope)
        if route is None:
            return 404, "", []
        if full:   # 比對方法和路徑：已經開放的路徑上之後加的新方法，沒列進來就不開放
            keys = [("WS" if scope["type"] == "websocket" else scope.get("method", ""), route.path)]
        else:      # 路徑對、方法不對：路由器回 405，不會執行任何處理。這個路徑有開放的方法才讓它回 405，沒有就 404
            keys = [k for k in REMOTE_ROUTES if k[1] == route.path]
        if not any(k in REMOTE_ROUTES and (REMOTE_ROUTES[k] is None or getattr(cfg, REMOTE_ROUTES[k])) for k in keys):
            return 404, "", []
        return None


class ReplayReq(BaseModel):
    source: int
    speed: float = 20.0


class AskReq(BaseModel):
    text: str
    meeting_id: int | None = None   # 按的時候畫面上是哪一場（可以不帶）；不是目前那場就回 409


class ActionReq(BaseModel):
    kind: str
    payload: dict = {}
    meeting_id: int | None = None   # 同上：條目編號每場各自從 1 開始，看的是別場就會藏到這場的條目


class PinFile(BaseModel):
    name: str
    data: str   # base64；面板用瀏覽器選檔，不傳路徑


class ProjectReq(BaseModel):
    path: str


class ProjectDel(BaseModel):
    id: str


class ProjectSel(BaseModel):
    path: str
    sha: str   # 確認畫面看到的那一份（README 與大綱的雜湊值）；索引之後變了就要重新確認


class RoomReq(BaseModel):
    """手機收音：手機產生的串流編號（伺服器只存雜湊）、收音列顯示的名稱、iOS 語音處理開或關、編碼（只有 0）。"""
    stream_id: str
    label: str = ""
    agc: bool = True
    codec: int = 0


class LiveReq(BaseModel):
    title: str = ""
    language: str = "zh"
    sources: list[str] = ["sys", "mic"]   # 手機收音是 ["room"]（只能單獨選，只能從遠端開始）
    room: RoomReq | None = None
    glossary: str | None = None
    analysis: str = "claude"   # "claude"：分析與翻譯（逐字稿送到 Anthropic）；"none"：不連網
    pins: list[PinFile] = []   # 釘選檔案：每輪分析和每次提問都整份帶著
    project: ProjectSel | None = None   # 專案資料夾：每輪搜尋片段
    screen_send: bool = False   # 會議中擷取的畫面截圖可以送給 Claude（p3-6）；沒選的話擷取的畫面只存在這台電腦
    terms: list[str] = []   # 會前列的專有名詞：只交給本機辨識當 hotwords，會後摘要當正確拼法


class MarkReq(BaseModel):
    note: str = ""
    meeting_id: int | None = None   # 按的時候畫面上是哪一場（可以不帶）；不是目前那場就回 409


class CtlReq(BaseModel):
    """暫停、繼續、停止、跳到現在：可以帶按的時候畫面上是哪一場（也可以放在網址 ?mid=）；不帶就和以前一樣。"""
    meeting_id: int | None = None


class StopReq(CtlReq):
    """停止：手機收音的會議在手機沒有連線時要再確認一次（force）。"""
    force: bool = False


def wanted(req: CtlReq | MarkReq | None, mid: int | None) -> int | None:
    return req.meeting_id if req is not None and req.meeting_id is not None else mid


class Refused(HTTPException):
    """回應除了給人看的 detail，還帶給程式看的欄位（例如手機沒連線時停止要再確認的 need_force）。"""

    def __init__(self, status_code: int, detail: str, **body):
        super().__init__(status_code, detail)
        self.body = body


class TermsReq(BaseModel):
    terms: list[str] = []


class SummaryReq(BaseModel):
    note: str = ""
    content_hash: str   # 對話框顯示時的內容雜湊：送出的必須是使用者看過的那一份
    consent: bool = False   # 開會時沒有送到 Anthropic 的會議，使用者另外勾選的同意
    host: str = ""    # 對話框寫的主機和模型：送出前再對一次，不一樣就請使用者重新確認
    model: str = ""


class ScreenPreviewReq(BaseModel):
    hwnd: int
    crop: list[float] = [0, 0, 0, 0]   # 上、下、左、右各裁掉幾 %（0 到 45），用來裁掉與會者的視訊縮圖


class PreviewDropReq(BaseModel):
    preview_id: str


class ScreenStartReq(BaseModel):
    preview_id: str
    agreed: bool = False
    send: bool   # 使用者勾選同意時，同意的文字寫的是不是「送到 Anthropic」；要和這場會議的設定一樣


def prepare_pin(f: PinFile) -> dict:
    """面板送來的一個檔案 → pins.prepare 的結果；不能用時 400，訊息帶檔名。"""
    if len(f.data) > pins_mod.MAX_FILE_BYTES * 4 // 3 + 8:
        raise HTTPException(400, f"{f.name}：檔案太大（上限 {pins_mod.MAX_FILE_BYTES // 1_000_000} MB）")
    try:
        data = base64.b64decode(f.data, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, f"{f.name}：檔案內容傳送有誤")
    try:
        return pins_mod.prepare(f.name, data)
    except pins_mod.Unsupported as e:
        raise HTTPException(400, f"{f.name}：{e}")


def prepare_pins(files: list[PinFile]) -> list[dict]:
    out = pins_mod.unique_names([prepare_pin(f) for f in files])
    try:
        pins_mod.check_total(out)
    except pins_mod.Unsupported as e:
        raise HTTPException(400, str(e))
    return out


PROJECT_LIST_MAX = 200   # 確認畫面的排除清單每類最多列幾項（總數照實顯示）


class MeetingReq(BaseModel):
    meeting_id: int


MARK_NOTE_MAX = 200


def _default_summarizer():
    from .claude import ClaudeSummarizer
    return ClaudeSummarizer()


def _default_key_status() -> dict:
    from .claude import key_status
    return key_status()


def _default_hotword_counter(text: str) -> int:
    from .whisper_asr import hotword_tokens
    return hotword_tokens(text)


def check_terms(raw: list[str], counter: Callable[[str], int]) -> dict:
    """會前列的專有名詞：清理、組成 hotwords、算 token。超過上限照實回報，不偷偷截斷。"""
    from .whisper_asr import HOTWORD_MAX, clean_terms, make_hotwords
    try:
        terms = clean_terms(raw)
    except ValueError as e:
        return {"terms": [], "tokens": 0, "max": HOTWORD_MAX, "ok": False, "error": str(e), "hotwords": None}
    hw = make_hotwords(terms)
    if hw is None:
        return {"terms": [], "tokens": 0, "max": HOTWORD_MAX, "ok": True, "error": "", "hotwords": None}
    try:
        n = counter(hw)
    except Exception as e:   # 多半是找不到辨識模型的 tokenizer.json
        if getattr(e, "plain", False):   # 本身就是給人看的一句話（例如找不到辨識模型）
            error = str(e)
        else:
            error = f"算不出專有名詞的長度（{type(e).__name__}），請先清空專有名詞再開始"
        return {"terms": terms, "tokens": 0, "max": HOTWORD_MAX, "ok": False, "hotwords": hw, "error": error}
    ok = n <= HOTWORD_MAX
    return {"terms": terms, "tokens": n, "max": HOTWORD_MAX, "ok": ok, "hotwords": hw,
            "error": "" if ok else f"專有名詞太多（約 {n} tokens，上限 {HOTWORD_MAX}），請刪掉一些"}


def view_status(store) -> dict:
    """檢視已結束的會議時的狀態列：不連網、不跑任何東西，數字都從資料庫算。"""
    m = store.meta()
    segs = store.segments()
    spoken = [x for x in segs if x.get("kind", "final") in ("final", "recovered") and x.get("dup_of") is None]
    cost = stored_cost(store)
    out = {"view": True, "running": False, "mode": m.get("mode", ""), "llm": m.get("llm", ""),
           "duration": round(max((x["t_end"] for x in segs), default=0.0), 1), "segments": len(spoken),
           "items": len(store.items()), "cost_meeting": round(cost["meeting"], 4),
           "cost_summary": round(cost["summary"], 4), "cost_unknown": cost["unknown"]}
    asr = dest.recorded_asr(m)
    if asr is not None:   # 開會時語音有送出去辨識（小程式版）才有這個鍵；家用的會議沒有
        out["asr_dest"] = asr
        if dest.asr_terms(m):   # 有列專有名詞：實際有沒有跟著語音送出去
            out["terms_sent"] = dest.asr_terms(m) != "0"
    return out


def _default_recognizer(language: str):
    from .whisper_asr import Recognizer
    return Recognizer(language=language)


def _default_cloud():
    """回傳（分析用的模型, 翻譯）。找不到金鑰時丟 claude.MissingKey。"""
    from .claude import ClaudeLLM, ClaudeTranslate, get_client
    client = get_client()
    return ClaudeLLM(client), ClaudeTranslate(client)


def _default_probe() -> dict:
    from .capture import probe_devices
    return probe_devices()


def _default_devices(sources: tuple[str, ...]):
    from .capture import DeviceSet
    return DeviceSet(sources)


# ---- 公司模式沒有注入時的預設值：只看 create_app 的 company=，不看 server_config.current() ----
def _company_recognizer(cfg: ServerConfig, language: str):
    """照 server.json 的 asr 載入辨識模型（資料夾、裝置、第幾張顯示卡、精度）。"""
    from .whisper_asr import Recognizer
    return Recognizer(cfg.asr.model_dir, language=language, device=cfg.asr.device, device_index=cfg.asr.device_index,
                      compute_type=cfg.asr.compute_type)


def _company_hotword_counter(cfg: ServerConfig, text: str) -> int:
    from .whisper_asr import hotword_tokens
    return hotword_tokens(text, cfg.asr.model_dir)


def _company_no_devices(*a, **kw):
    raise RuntimeError(COMPANY_NO_DEVICES)


def _company_no_claude(*a, **kw):
    raise CompanyBlocked(server_config.CLAUDE_BLOCKED)


def _company_key_status() -> dict:
    return {"configured": False, "source": None, "host": "", "company": True}   # 不碰認證管理員


class _NoCapture:
    """公司模式的畫面擷取：一律不行。"""

    def windows(self) -> list[dict]:
        raise RuntimeError(COMPANY_NO_DEVICES)

    def source(self, hwnd: int, crop: tuple[float, float, float, float]):
        raise RuntimeError(COMPANY_NO_DEVICES)


class _WindowCapture:
    """預設的畫面擷取：列出視窗、做一個視窗的來源。用到時才 import wincap（沒用過畫面擷取就不會載入）。"""

    def windows(self) -> list[dict]:
        from .wincap import list_windows
        return list_windows()

    def source(self, hwnd: int, crop: tuple[float, float, float, float]):
        from .wincap import WindowSource
        return WindowSource(hwnd, crop)


class Client:
    """一個連著的面板：自己的佇列和送出工作，一個面板卡住不會拖慢其他面板。
    remote：從遠端連接埠進來的（手機、平板）；狀態合併、定時 ping。電腦面板每則照順序送，和以前一樣。
    keepalive：公司模式的本機面板，一樣狀態合併、定時 ping（面板靠它知道連線還在、推動上傳），但不算遠端。"""

    def __init__(self, ws, remote: bool = False, maxsize: int = CLIENT_QUEUE, keepalive: bool = False):
        self.ws = ws
        self.remote = remote
        self.keepalive = keepalive
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self.task: asyncio.Task | None = None   # 送出工作：完整畫面送出之後才開始
        self.dead = False


def api_host(llm) -> str | None:
    """模型實際連到哪一台主機（環境變數或設定檔可能把 base_url 改掉）。不是連網的模型就是 None。"""
    return dest.host_of(llm) if getattr(llm, "client", None) is not None else None


class App:
    """整個程式的狀態：目前的會議、連線中的面板、重播用的執行緒。"""

    def __init__(self, port: int, token: str | None = None, *, recognizer_factory: Callable | None = None,
                 devices_factory: Callable | None = None, clock_factory: Callable = MeetingClock,
                 live_kw: dict | None = None, cloud_factory: Callable | None = None,
                 device_probe: Callable | None = None, screen_capture=None, screen_kw: dict | None = None,
                 summarizer_factory: Callable | None = None, hotword_counter: Callable[[str], int] | None = None,
                 key_status: Callable[[], dict] | None = None, remote: RemoteConfig | None = None,
                 ts_run: Callable | None = None, room_factory: Callable | None = None, kernel32=None,
                 mono: Callable[[], float] = time.monotonic, company: ServerConfig | None = None, desk=None):
        if desk is not None:
            if company is not None or remote is not None:
                raise ValueError(DESK_NOT_WITH)
            # 小程式版不補任何預設值：少給一個就會默默用到家用的（這台電腦的 Breeze、Claude），所以直接拒絕
            if any(x is None for x in (recognizer_factory, cloud_factory, summarizer_factory, key_status, hotword_counter)):
                raise ValueError(DESK_NEEDS)
        if remote is not None and remote.port == port:
            raise ValueError(f"遠端連接埠不能和面板的連接埠一樣（都是 {port}）")
        if company is not None and remote is not None:
            raise ValueError("公司模式不開手機／平板連線（company 和 remote 不能一起給）")
        self.port = port
        self.company = company   # 公司模式（server.json）：只做逐字稿、用瀏覽器收音；None 是家用，和以前一模一樣
        # 小程式版（desk.DeskConfig；只讀 public()、chat、summary_model、summary_input_limit、host）；None 是家用，和以前一模一樣
        self.desk = desk
        self.cloud_choice = "company" if desk is not None else "claude"   # 開始會議時「要分析」在請求裡的寫法
        self.summary_kw = {} if desk is None else {"model": desk.summary_model, "effort": "none"}   # 給 sm.build_input
        self.summary_limit = {} if desk is None else {"max_tokens": desk.summary_input_limit}       # 給 sm.too_short_or_long
        self.recognizer = None   # 辨識模型只載入一次，之後每場會議共用
        if company is not None:
            # 沒注入的預設值本身就不碰伺服器的裝置、不連到 Claude：路由擋掉之外的第二道，而且只看 company=
            recognizer_factory = recognizer_factory or (lambda language: _company_recognizer(company, language))
            hotword_counter = hotword_counter or (lambda text: _company_hotword_counter(company, text))
            devices_factory, device_probe = devices_factory or _company_no_devices, device_probe or _company_no_devices
            cloud_factory, summarizer_factory = cloud_factory or _company_no_claude, summarizer_factory or _company_no_claude
            screen_capture, key_status = screen_capture or _NoCapture(), key_status or _company_key_status
        self.recognizer_factory = recognizer_factory or _default_recognizer
        self.devices_factory = devices_factory or _default_devices
        self.cloud_factory = cloud_factory or _default_cloud   # 測試時換成假的，不連網
        self.device_probe = device_probe or _default_probe     # 測試時換成假的，不碰真的音訊裝置
        self.clock_factory = clock_factory   # 測試時可以加速
        self.live_kw = live_kw or {}         # 測試時換掉語音偵測
        self.screen_capture = screen_capture or _WindowCapture()   # 測試時換成假的，不碰真的視窗
        self.screen_kw = screen_kw or {}     # 測試時加快畫面擷取
        self.summarizer_factory = summarizer_factory or _default_summarizer   # 測試時換成假的，不連網
        self.hotword_counter = hotword_counter or _default_hotword_counter
        self.key_status = key_status or _default_key_status
        self.view: View | None = None        # 開啟的已結束會議（唯讀）；和 built 只會有一個
        self.summary_job: dict | None = None   # 正在產生的會後摘要（整個程式同時只有一份，可能是別場）
        self.summary_lock = threading.Lock()
        self.finished: int | None = None     # 重播的執行緒已經跑完的那一場（執行緒正在收尾時也算結束）
        self.preview: dict | None = None     # 最近一次的預覽（只在記憶體）：開始擷取時用它的視窗與裁切
        self.preview_at = 0.0
        self.nopanel_sec = NOPANEL_SEC
        self.recovering: int | None = None
        # 正在開始即時會議（載入模型、開裝置）、重播、補做辨識（載入模型），或正在開啟、刪除會議（見 _claim_start）：
        # 這段時間其他會換掉目前會議或用到辨識模型的動作一律 409
        self.starting = False
        self.token = token or secrets.token_urlsafe(18)
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if company is not None:   # 通道在會議電腦上用的連接埠（tunnel_port）可能和伺服器的不一樣：兩個都收
            self.allowed_hosts |= {f"127.0.0.1:{company.public_port}", f"localhost:{company.public_port}"}
        self.allowed_origins = {f"http://{h}" for h in self.allowed_hosts}
        self.loop: asyncio.AbstractEventLoop | None = None
        self.clients: set[Client] = set()   # 只在事件迴圈裡增減
        # 手機、平板：從遠端連接埠進來的請求和面板算遠端，用遠端自己的通行碼（每次啟動都換，和電腦的不通用）
        self.remote = remote
        self.remote_port: int | None = remote.port if remote is not None else None
        self.remote_token: str | None = None
        while remote is not None and self.remote_token in (None, self.token):
            self.remote_token = secrets.token_urlsafe(18)
        self.ts_run = ts_run                 # 測試時換成假的 tailscale 指令
        self.health_sec = HEALTH_SEC
        # 最近一次 Tailscale 檢查：（結果, 原因, 檢查的時間）。結果是 False 時遠端一律 503，None（查不到）照常服務
        self.remote_health: tuple[bool | None, list[str], float | None] = (None, ["還沒檢查 Tailscale 的狀態"], None)
        self.health_keep: dict = {}          # 每個 tailscale 指令上次讀到的擋下原因（remote.check 的 keep）
        self.health_stop = threading.Event()
        self.health_thread: threading.Thread | None = None
        self.client_queue, self.ping_sec, self.status_sec = CLIENT_QUEUE, PING_SEC, STATUS_SEC   # 測試時改小
        if company is not None:   # 公司模式的面板靠這則 ping 知道連線還在，也靠它推動被瀏覽器放慢的計時器
            self.ping_sec = float(company.recorder["ws_ping_sec"])
        self._tasks: set[asyncio.Task] = set()   # 關閉連線的工作（留著參照，不會被回收）
        # 手機收音：每個串流（以 stream_id 的雜湊為鍵）留到程式結束，會議結束後的重送照樣去重、回確認
        self.rooms = room_mod.RoomStreams()
        self.room_factory = room_factory or room_mod.RoomSet   # RoomStream → 音源（照 DeviceSet 的介面）；沒有真的副作用
        self.mono = mono                     # 手機的連線狀態、停止時等手機的秒數（測試時換成假的）
        self.room_stop_idle = ROOM_STOP_IDLE
        self.room_ctl: dict | None = None    # 目前這場手機收音會議的停止狀態（見 stop_room）
        # 補傳：每場最多一個 LateRoom（在 self.lock 裡增減）；串流的雜湊 → 會議（第一次用時掃過每一場的 meta room）
        self.late: dict[int, room_mod.LateRoom] = {}
        # 這次程式交給補傳的串流（雜湊）：之後的請求都交給補傳（RoomStream 的序號已經舊了，或收到了卻沒寫進硬碟）。
        # 用串流不用會議編號：刪掉最新的一場之後，同一個編號會給下一場會議
        self.late_seen: set[str] = set()
        self.room_gone: set[str] = set()   # 這次程式刪掉的會議用過的串流：補傳、查狀態一律 409（編號可能已經給了別場）
        self.room_index: dict[str, int] | None = None
        self.room_index_retry: set[int] = set()   # 建索引時暫時打不開的會議：找不到串流時再試一次
        self.room_index_lock = threading.Lock()
        self.late_now: Callable[[dict], Callable[[], float]] = room_mod.meeting_now   # 程式重啟過時估會議時間（測試時換掉）
        self.discarding: int | None = None   # 正在刪除的那場（補傳要等）
        self.kernel32 = kernel32             # 讓電腦不睡（power.KeepAwake）；測試時換成假的
        self.built: Built | None = None
        self.thread: threading.Thread | None = None
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.project_lock = threading.Lock()
        self.error = ""

    # ---- 推送（可從任何執行緒呼叫） ----
    def publish(self, msg: dict) -> None:
        loop = self.loop
        if loop is None or loop.is_closed():
            return
        if self.company is not None:
            msg = company_msg(msg)
        try:   # 在呼叫的執行緒轉成文字：送的是推送這一刻的內容
            data = json.dumps(msg, ensure_ascii=False)
        except Exception:   # 推送不出去不影響呼叫的工作執行緒
            log.exception("推送的內容無法轉成 JSON（%s）", msg.get("type"))
            return
        try:   # call_soon_threadsafe 照呼叫的先後執行，每個面板收到的順序和推送的順序一樣
            loop.call_soon_threadsafe(self._fanout, msg.get("type"), data)
        except RuntimeError:   # 程式正在關閉
            pass

    def _fanout(self, kind: str | None, data: str) -> None:
        """（事件迴圈裡）放進每個面板的佇列，不等任何一個面板送完。佇列滿了的面板斷開，讓它重連重新取完整畫面。"""
        for c in list(self.clients):
            try:
                c.queue.put_nowait((kind, data))
            except asyncio.QueueFull:
                log.warning("面板的推送佇列滿了（%d 則沒送出），斷開讓它重連", c.queue.qsize())
                self.drop_client(c, code=4408)

    def is_remote(self, scope) -> bool:
        """只看請求從哪個連接埠進來（經過 Tailscale serve 時 Host、Origin 都由連線的人決定）。"""
        server = scope.get("server") or (None, None)
        return self.remote_port is not None and server[1] == self.remote_port

    def can_record(self, scope) -> bool:
        """這個連接埠能不能用瀏覽器收音：遠端連接埠（手機），或公司模式的本機連接埠。"""
        return self.is_remote(scope) or self.company is not None

    def text(self, s: str) -> str:
        """伺服器自己寫、要給人看的一句話：公司模式換成公司版的說法（company_text），家用原樣。"""
        return company_text(s) if self.company is not None and isinstance(s, str) else s

    # ---- 手機、平板 ----
    def remote_public(self) -> dict:
        """面板（電腦和遠端）看得到的遠端狀態，只讀、不含通行碼。"""
        cfg = self.remote
        if cfg is None:
            return {"enabled": False}
        ok, reasons, at = self.remote_health
        return {"enabled": True, "ok": ok, "reasons": list(reasons),
                "checked_at": datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds") if at else None,
                "public_url": cfg.public_origin() + "/", "owner": cfg.owner,
                "allow_pc_capture": cfg.allow_pc_capture, "allow_screen": cfg.allow_screen}

    def check_remote(self) -> tuple[bool | None, list[str], bool]:
        """讀一次 Tailscale 的狀態（只讀 status、serve status，不改設定）並記下來；和上次不同時推送給面板。
        回傳（結果, 原因, 和上次不同）。"""
        try:   # keep：查不到時照上次讀到的擋下（見 remote.check）
            ok, reasons = remote_mod.check(self.remote, self.ts_run, keep=self.health_keep)
        except Exception as e:   # check 本身不丟例外；萬一出錯照常服務（每個請求本來就會檢查身分），顯示原因
            ok, reasons = None, [f"檢查 Tailscale 時出錯：{type(e).__name__}: {e}"]
            kept = self.health_keep.get("status", []) + self.health_keep.get("serve", [])
            if kept:   # 上次讀到的問題還沒確認排除：照樣擋下
                ok, reasons = False, kept + reasons
        old_ok, old_reasons, old_at = self.remote_health
        self.remote_health = (ok, list(reasons), time.time())   # 整組一起換掉，讀的人不會看到一半
        if ok is False:   # 已經連著的遠端面板也斷開（新的請求由 RemoteGate 擋）：不然之後的會議內容照樣推給它
            self.close_remote_clients(4503)
        changed = old_at is None or (old_ok, old_reasons) != (ok, list(reasons))
        if changed:
            self.publish({"type": "remote", "remote": self.remote_public()})
        return ok, list(reasons), changed

    def remote_blocked(self) -> list[str] | None:
        """遠端現在要不要一律 503：要的話回傳原因（給已經通過身分檢查的人看），不用是 None。
        最近一次檢查是 False；或定時檢查已經啟動、第一次還沒做完（程式剛啟動那幾秒還不知道 serve 的設定）。"""
        ok, reasons, at = self.remote_health
        if ok is False:
            return list(reasons)
        if at is None and self.health_thread is not None:
            return [HEALTH_PENDING]
        return None

    def close_remote_clients(self, code: int) -> None:
        """（任何執行緒）斷開每個遠端面板。手機收到 4503 會每 30 秒再試一次（RemoteGate 擋到恢復為止）。"""
        loop = self.loop
        if loop is None or loop.is_closed():
            return

        def drop() -> None:
            for c in list(self.clients):
                if c.remote:
                    self.drop_client(c, code=code)
        try:
            loop.call_soon_threadsafe(drop)
        except RuntimeError:   # 程式正在關閉
            pass

    def start_remote_health(self, interval: float | None = None,
                            out: Callable[[str], None] | None = None) -> threading.Thread | None:
        """背景執行緒：馬上檢查一次，之後每 interval 秒（預設 60）一次，結果變了就印出來。health_stop 設起來就結束。"""
        if self.remote is None:
            return None
        every = self.health_sec if interval is None else interval
        stop = self.health_stop

        def work() -> None:
            while not stop.is_set():
                ok, reasons, changed = self.check_remote()
                if changed and out is not None:
                    try:
                        for line in health_lines(ok, reasons):
                            out(line)
                    except Exception:   # 主控台印不出來不影響檢查
                        pass
                if stop.wait(every):
                    return

        self.health_thread = threading.Thread(target=work, name="tailscale-check", daemon=True)
        self.health_thread.start()
        return self.health_thread

    def remote_resume_ok(self, b) -> None:
        """遠端按「繼續」：會重新打開這場用的電腦收音裝置、恢復電腦的視窗擷取，所以和遠端開始會議、
        開始擷取一樣要 remote.json 的開關。暫停、停止、跳到現在只會少收，不擋。"""
        cfg = self.remote
        sources = getattr(getattr(b.runner.asr, "devices", None), "sources", None)
        if not cfg.allow_pc_capture and (sources is None or any(x in ("sys", "mic") for x in sources)):   # 看不出來就當作是
            raise HTTPException(403, REMOTE_RESUME)
        screen = b.runner.screen
        if not cfg.allow_screen and screen is not None and screen.running:
            raise HTTPException(403, REMOTE_SCREEN)

    def screen_watched(self) -> bool:
        """有沒有看得到「正在擷取」的面板連著。電腦面板都算；遠端面板只有 allow_screen 打開時才算
        （遠端不能讓電腦重新擷取畫面，所以手機連上不會讓「沒有面板」停住的擷取恢復）。可從任何執行緒呼叫。"""
        remote_ok = self.remote is not None and self.remote.allow_screen
        return any(remote_ok or not c.remote for c in tuple(self.clients))   # 先複製：名單在事件迴圈裡增減

    @staticmethod
    def remote_project_ok(path: str) -> None:
        """遠端只能用已經建好索引的專案資料夾（路徑要和索引記的一字不差），不先碰電腦上的任何路徑。"""
        if not path or path not in {p["root"] for p in project_mod.list_indexes() if p.get("root")}:
            raise HTTPException(403, REMOTE_PROJECT)

    def add_client(self, ws, remote: bool = False, keepalive: bool = False) -> Client:
        """（事件迴圈裡）加進推送名單，先不送：訊息排在佇列裡，等完整畫面送出之後再開始送。"""
        c = Client(ws, remote, self.client_queue, keepalive)
        self.clients.add(c)
        return c

    def start_client(self, c: Client) -> None:
        """（事件迴圈裡）完整畫面已經送出：開始送佇列裡的訊息。"""
        if not c.dead and c.task is None:
            c.task = asyncio.get_running_loop().create_task(self._send_loop(c))

    def drop_client(self, c: Client, code: int | None = None) -> None:
        """（事件迴圈裡）移出推送名單、停掉送出工作；有給關閉碼就關掉連線（面板會自己重連）。"""
        self.clients.discard(c)
        if c.dead:
            return
        c.dead = True
        if c.task is not None and c.task is not asyncio.current_task():
            c.task.cancel()
        if code is not None:
            t = asyncio.get_running_loop().create_task(self._close(c.ws, code))
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _close(ws, code: int) -> None:
        """不設逾時：對方卡住時，關閉的訊息要等送得出去（或連線斷掉）才會送完。
        逾時取消的話關閉的訊息就不會送出，對方之後恢復時連線還開著、卻再也收不到任何訊息，面板也不知道要重連。
        這個工作已經和送出工作分開、留在 _tasks 裡，等多久都不會卡住別的面板。"""
        try:
            await ws.close(code=code)
        except Exception:
            pass

    async def _send_loop(self, c: Client) -> None:
        try:
            if c.remote or c.keepalive:   # 遠端面板，或公司模式的本機面板
                await self._send_remote(c)
            else:
                while True:   # 電腦面板：每則照順序送，和以前一樣
                    _, data = await c.queue.get()
                    await c.ws.send_text(data)
        except asyncio.CancelledError:
            raise
        except Exception:   # 送不出去（斷線）：移出名單並關掉連線，面板重連時重新取完整畫面
            self.drop_client(c, code=1011)

    async def _send_remote(self, c: Client) -> None:
        """遠端面板：每 ping_sec 秒一則 ping；狀態最多每 status_sec 秒一則（只留最新的）。
        其他訊息送出前先把合併中的狀態送出，所以順序不會亂：舊的狀態不會蓋過之後才送的完整畫面或會後列。"""
        loop = asyncio.get_running_loop()
        pending: str | None = None   # 合併中、還沒送出的最新一則狀態
        last_status = float("-inf")
        next_ping = loop.time() + self.ping_sec
        while True:
            due = next_ping if pending is None else min(next_ping, last_status + self.status_sec)
            try:
                kind, data = await asyncio.wait_for(c.queue.get(), max(0.0, due - loop.time()))
                now = loop.time()
            except TimeoutError:
                kind = data = None
                now = max(loop.time(), due)   # 到時間了（計時器可能比時鐘早一點點醒來）
            if kind == "status":
                pending = data
            elif data is not None:
                if pending is not None:
                    await c.ws.send_text(pending)
                    pending, last_status = None, now
                await c.ws.send_text(data)
            if pending is not None and now - last_status >= self.status_sec:
                await c.ws.send_text(pending)
                pending, last_status = None, now
            if now >= next_ping:
                await c.ws.send_text(PING)
                next_ping = now + self.ping_sec

    # ---- 會議 ----
    def snapshot(self) -> dict:
        with self.lock:
            b = self.built or self.view
            common = {"summary_job": self.job_public(), "key": self.safe_key_status(), "remote": self.remote_public()}
            if self.desk is not None:   # 小程式版：面板要顯示的主機和模型名字（沒有金鑰）；家用的畫面沒有這個鍵
                common["desk"] = self.desk.public()
            if b is None:
                return {"type": "snapshot", "meeting_id": None, "meta": {}, "segments": [], "items": [], "hidden": [],
                        "translations": {}, "questions": [], "pins": [], "project": None, "searches": [], "recaps": [],
                        "screens": [], "screen_uses": [], "marks": [], "summary": None, "after": None, "view": False,
                        "status": None, "error": self.text(self.error), **common}
            snap = b.store.snapshot()
            job = self.summary_job
            running = job is not None and job["meeting_id"] == b.meeting_id and job["state"] == "running"
            status = view_status(b.store) if isinstance(b, View) else dict(b.pipeline.status)
            if self.company is not None and isinstance(status.get("warning"), str):
                status["warning"] = company_text(status["warning"])
            return {"type": "snapshot", "meeting_id": b.meeting_id, **snap, "questions": ask_mod.questions(b.store),
                    "marks": sm.marks(b.store), "summary": sm.latest(b.store, running=running),
                    "after": self.after_info(b), "view": isinstance(b, View),
                    "status": status, "error": self.text(self.error), **common}

    def safe_key_status(self) -> dict:
        try:
            return self.key_status()
        except Exception as e:   # 認證管理員讀不到：照實顯示，不影響其他功能
            return {"configured": False, "source": None, "host": "", "error": f"{type(e).__name__}"}

    def job_public(self) -> dict | None:
        j = self.summary_job
        if j is None:
            return None
        return {k: j.get(k) for k in ("meeting_id", "state", "phase", "chars", "message", "host", "model")} | {
            "elapsed": round(time.monotonic() - j["t0"], 1)}

    def after_info(self, b) -> dict | None:
        """會後列：目前的會議已經結束（剛結束的即時會議、開啟的舊會議、跑完的重播）才有。"""
        if isinstance(b, Built):
            if self._live_open(b):
                return None   # 即時會議還在進行或正在結束
            if b.runner is None and self.thread is not None and self.thread.is_alive() and self.finished != b.meeting_id:
                return None   # 重播還在跑
        m = b.store.meta()
        segs = b.store.segments()
        out = {"meeting_id": b.meeting_id, "title": m.get("source_title") or m.get("title", ""),
               "started_at": m.get("started_at") or m.get("created_at", ""), "mode": m.get("mode", ""),
               "llm": m.get("llm", ""), "dest": dest.recorded(m), "replay_of": m.get("replay_of", ""), "ended": "ended_at" in m,
               "duration": round(max((x["t_end"] for x in segs), default=0.0), 1),
               "reason": self.text(self.summary_block_reason(b.meeting_id, m))}
        asr = dest.recorded_asr(m)
        if asr is not None:   # 開會時語音有送出去辨識（小程式版）才有這個鍵
            out["asr_dest"] = asr
        return out

    def _live_open(self, b) -> bool:
        """這個即時會議還在進行，或正在結束（還沒記下結束時間）。"""
        if b is None or not isinstance(b, Built) or b.runner is None:
            return False
        if self.live_running():
            return True
        return self.thread is not None and self.thread.is_alive() and "ended_at" not in b.store.meta()

    def summary_block_reason(self, mid: int, meta: dict) -> str:
        """不能產生會後摘要的原因（空字串就是可以）。"""
        if meta.get("mode") == "replay":
            src = meta.get("replay_of", "")
            return f"這是重播產生的會議：要產生摘要請開啟原本那一場（#{src}）" if src else "這是重播產生的會議"
        if self.recovering == mid:
            return "正在補做這場的辨識，完成後再產生"
        if "room" in meta:   # 手機收音：會議結束之後補傳進來的錄音（snapshot 拿著 self.lock 呼叫這裡：只讀，不再拿鎖）
            if self._late_active(mid):
                return LATE_BUSY.format("產生")
            if "room_late" in meta and "ended_at" in meta:
                s = st.Store(st.meeting_db(mid), readonly=True)
                try:
                    todo = any(not c["transcribed"] for c in s.audio_chunks())
                finally:
                    s.close()
                if todo:
                    return LATE_TODO_SUMMARY
        if meta.get("mode") == "live" and "ended_at" not in meta:   # 照「沒有正常結束的會議」清單裡實際有的按鈕講
            s = st.Store(st.meeting_db(mid), readonly=True)
            try:
                todo = any(not c["transcribed"] for c in s.audio_chunks())
                blank = not todo and not s.segments()
            finally:
                s.close()
            if blank:
                return "這場沒有正常結束，也沒有逐字稿"
            return f"這場沒有正常結束，請先在上方「沒有正常結束的會議」按「{'補做辨識' if todo else '標記為已結束'}」"
        return ""

    def stop_current(self) -> None:
        self.stop.set()
        if self.thread is not None and self.thread.is_alive():
            # 即時會議結束時要等辨識把剩下的句子做完
            self.thread.join(timeout=150 if self.built is not None and self.built.runner is not None else 10)
        self.thread = None
        with self.lock:
            if self.built is not None:
                self.built.close()
                self.built = None
            if self.view is not None:
                self.view.close()
                self.view = None

    def live_running(self) -> bool:
        """即時會議進行中、暫停中或正在結束（等辨識做完、最後幾輪分析）：狀態的 running 到收尾的最後才清掉。"""
        return self._is_live(self.built)

    @staticmethod
    def _is_live(b) -> bool:
        return b is not None and b.runner is not None and bool(b.pipeline.status.get("running"))

    def live_target(self, mid: int | None):
        """暫停、繼續、★、跳到現在要動的那一場。有帶 meeting_id 而且不是目前進行中的那場：409（兩台裝置同時開著）。"""
        b = self.built
        if mid is not None and (b is None or b.meeting_id != mid or not self._is_live(b)):
            raise HTTPException(409, STALE)
        if not self._is_live(b):
            raise HTTPException(409, "目前沒有進行中的會議")
        return b

    def _claim_start(self, busy: str, live: str | None = LIVE_BUSY, flag: dict | None = None) -> None:
        """會換掉目前的會議或用到辨識模型的動作（開始即時會議、重播、補做辨識、開啟舊會議、刪除未結束的會議）
        都要先佔住這個位子：檢查和佔住在同一把鎖裡做，兩台裝置同時按也只有一個會做，做完（成功或失敗）才放開。
        live：即時會議進行中、暫停中、正在結束時回 409 的原因（以前開始會議會悄悄把它結束）；None 表示不檢查。
        flag：正在開始時的 409 多帶給程式看的欄位（手機收音的開始帶 starting，見 start_live）。
        已經結束的會議、重播、開啟的舊會議照常換掉。佔住之後其他檢查（例如正在補做辨識）不會再被別的動作改掉。"""
        with self.lock:
            if self.starting:
                raise Refused(409, busy, **flag) if flag else HTTPException(409, busy)
            if live is not None and self.live_running():
                raise HTTPException(409, live)
            self.starting = True

    def get_recognizer(self, language: str, hotwords: str | None = None):
        """辨識模型只載入一次、每場共用：每次都設好這場的語言和專有名詞（沒有就清掉，上一場的詞不會留到下一場）。"""
        if self.recognizer is None:
            if self.desk is None:   # 小程式版的辨識在公司的模型服務，馬上就能用，沒有東西要載入
                self.publish({"type": "notice", "message": "載入辨識模型中，約需 10 秒"})
            self.recognizer = self.recognizer_factory(language)
        self.recognizer.language = language
        self.recognizer.hotwords = hotwords
        reset = getattr(self.recognizer, "reset", None)   # 遠端的辨識：每場會議、每次補做開始時把斷路器關上。家用的沒有
        if callable(reset):
            reset()
        return self.recognizer

    def start_live(self, req: LiveReq, remote: bool = False) -> dict:
        """開始即時會議，回傳 {"meeting_id"}；手機收音再加 {"t0", "s_now"}。remote：從遠端連接埠開始的（電腦不睡）。

        手機收音的開始可以重送：進行中（或正在結束）的那場是同一個 stream_id 就回同一場（t0 一樣，s_now 是現在的位置），
        不回 409，回應在行動網路上掉了也不會多開一場。第一次載入辨識模型時開始要等比較久（手機最多等 180 秒）：
        這段時間重送的會拿到 409 加上 starting: true，手機隔幾秒用同一個 stream_id 再送，等第一個開好就是上面那種情況。
        （選這個做法而不是讓重送的請求等第一個做完：不用多一把鎖，也不會讓伺服器的執行緒卡著等。）"""
        if req.room is not None:
            rs = self.live_room()
            if rs is not None and rs.key == room_mod.stream_key(req.room.stream_id):
                return rs.start_info()
        self._claim_start("正在開始另一場會議，請稍候", flag={"starting": True} if req.room is not None else None)
        try:
            return self._start_live(req, remote)
        finally:
            self.starting = False

    def live_room(self, b=None) -> room_mod.RoomStream | None:
        """目前進行中（或正在結束）的手機收音會議的串流；不是手機收音（或沒有會議）就是 None。"""
        b = self.built if b is None else b
        if not self._is_live(b):
            return None
        return getattr(getattr(b.runner.asr, "devices", None), "room", None)

    def room_stream(self, stream_id: str | None) -> tuple[room_mod.RoomStream | None, str, int | None]:
        """上傳、查狀態的 X-Stream →（這次程式開過的串流或 None, 雜湊, 會議）。格式不對 400；
        不是這台電腦開過的會議 403（程式重啟過：照每一場的 meta room 找，見 room_meeting）。"""
        if not stream_id:
            raise HTTPException(400, "缺少 X-Stream")
        rs = self.rooms.find(stream_id)   # 格式不對：RoomError 400
        key = room_mod.stream_key(stream_id)
        if key in self.room_gone:   # 那一場刪掉了（編號可能已經給了別場）：不交給那個編號的會議
            raise room_mod.RoomError(409, room_mod.GONE)
        mid = rs.meeting_id if rs is not None else self.room_meeting(key)
        if rs is None and mid is None:
            raise HTTPException(403, "這個收音串流不是這台電腦開的會議")
        return rs, key, mid

    # ---- 補傳：會議結束之後、或程式重啟過才送到的手機錄音（見 room.LateRoom）----
    def room_meeting(self, key: str, retry_error: bool = True) -> int | None:
        """串流的雜湊 → 用它開始的那場會議（沒有就是 None）。第一次用時掃過每一場的 meta room（唯讀），之後記在記憶體；
        刪掉的會議照樣留著，補傳時才講「刪除了」（409）。
        暫時打不開的會議（備份、防毒軟體剛好鎖著）不當成「不是手機收音的」記下來：找不到時先再試一次那幾場，
        還是打不開就回 503（暫時的，手機稍後再送），不回 403（手機會當成電腦不收、請使用者刪掉錄音）。
        retry_error=False：還是打不開也只回 None（開始新的會議時查「用過了沒」：新的串流不會是那幾場的）。"""
        with self.room_index_lock:
            if self.room_index is None:
                self.room_index, self.room_index_retry = {}, set()
                for mid in st.list_meeting_ids():
                    self._index_meeting(mid)
            elif key not in self.room_index and self.room_index_retry:
                for mid in sorted(self.room_index_retry):
                    self._index_meeting(mid)
            hit = self.room_index.get(key)
            if hit is None and self.room_index_retry and retry_error:
                raise room_mod.RoomError(503, ROOM_INDEX_RETRY)
            return hit

    def _index_meeting(self, mid: int) -> None:
        """（room_index_lock 裡）讀一場的 meta room 記進索引。暫時打不開的記在 room_index_retry，下次找不到時再試。"""
        try:
            s = st.Store(st.meeting_db(mid), readonly=True)
            try:
                room = json.loads(s.meta().get("room") or "null")
            finally:
                s.close()
        except (sqlite3.OperationalError, PermissionError) as e:   # 鎖住、暫時打不開：稍後再試
            log.info("第 %d 場的資料庫暫時打不開（%s），之後再試", mid, e)
            self.room_index_retry.add(mid)
            return
        except Exception:   # 不見了、壞掉、格式不對的會議：不是手機收音的
            self.room_index_retry.discard(mid)
            return
        self.room_index_retry.discard(mid)
        if isinstance(room, dict) and (room.get("stream_sha256") or room.get("stream")):
            self.room_index[room.get("stream_sha256") or room["stream"]] = mid

    def _room_indexed(self, key: str, mid: int) -> None:
        with self.room_index_lock:
            if self.room_index is not None:
                self.room_index[key] = mid

    def room_upload(self, rs: room_mod.RoomStream | None, key: str, mid: int | None, body: bytes, started: float) -> dict:
        """（工作執行緒）上傳。這次程式開過的串流先交給它（進行中的那場；結束之後的重送照樣去重、回確認）。
        那一場已經收掉、送來新的紀錄（或程式重啟過）：補傳進那一場（late_upload）。手機送過「結束」之後的新紀錄照樣 409。"""
        if rs is not None and key not in self.late_seen:
            try:
                return rs.ingest(body, started=started)
            except room_mod.RoomError as e:
                if e.code != 409 or e.detail != room_mod.LATE or rs.ended or mid is None:
                    raise
        return self.late_upload(mid, key, body, started, now=rs.now if rs is not None else None)

    def late_upload(self, mid: int, key: str, body: bytes, started: float, now: Callable[[], float] | None = None) -> dict:
        """補傳的一個請求：刪除這場的時候 409（錄音留在手機上）；正在補做這場的辨識、這場還在收尾 503（暫時的：手機稍後再送，
        409 的話手機就停下來不再送了）。一場最多一個 LateRoom，一次處理一個請求。寫入出錯就丟掉它（下一個請求從 meta 重來）。"""
        with self.lock:
            if self.recovering == mid:
                raise room_mod.RoomError(503, LATE_RECOVERING)
            if self.discarding == mid:
                raise room_mod.RoomError(409, LATE_DISCARDING)
            b = self.built
            if b is not None and b.meeting_id == mid and (self._is_live(b) or (self.thread is not None and self.thread.is_alive())):
                raise room_mod.RoomError(503, LATE_FINISHING)
            lr = self.late.get(mid)
            if lr is None or lr.broken or lr.closed:
                lr = self.late[mid] = room_mod.LateRoom(mid, key, now=now, now_of=self.late_now, mono=self.mono,
                                                        on_change=lambda: self.publish({"type": "unfinished"}))
                self.late_seen.add(key)
            elif lr.key != key:
                raise room_mod.RoomError(403, room_mod.NOT_THIS)
            lr.users += 1
        try:
            return lr.ingest(body, started=started)
        finally:
            with self.lock:
                lr.users -= 1
                lr.used = self.mono()
                if (lr.broken or lr.closed) and self.late.get(mid) is lr:
                    del self.late[mid]

    def _late_active(self, mid: int) -> bool:
        """手機正在補傳這場：有請求在處理，或最後一個請求在 LATE_IDLE 秒內（還沒送「結束」）。要和佔住一起做時在 self.lock 裡呼叫。"""
        lr = self.late.get(mid)
        return lr is not None and not (lr.broken or lr.closed) and (
            lr.users > 0 or (not lr.done and self.mono() - lr.used < room_mod.LATE_IDLE))

    def _late_claim(self, mid: int, what: str) -> None:
        """（self.lock 裡）補做辨識、刪除這場之前：正在補傳就 409；閒著的關掉（關檔、放開資料庫），下次補傳從 meta 重新接回。"""
        if self._late_active(mid):
            raise HTTPException(409, LATE_BUSY.format(what))
        lr = self.late.pop(mid, None)
        if lr is not None:
            lr.close()

    def close_late(self) -> None:
        """程式結束：補傳都關檔。"""
        with self.lock:
            late, self.late = list(self.late.values()), {}
        for lr in late:
            lr.close()

    def room_abandon(self, mid: int) -> dict:
        """不等手機補傳了：清掉 meta room_pending（記下 room_abandoned），「沒有正常結束的會議」不再因為它等手機。
        之後手機真的送到的錄音照樣收（補傳不看 room_pending）。進行中、正在補傳的那場 409。"""
        if mid not in st.list_meeting_ids():
            raise HTTPException(404, "沒有這場會議")
        if self._busy_live(mid):
            raise HTTPException(409, "會議還在進行，停止後再按")
        # 整段在 self.lock 裡：刪除、補做辨識在這把鎖裡佔住那一場，這裡做到一半不會被刪掉（不會建出空的資料庫）
        with self.lock:
            if self.discarding == mid or self.recovering == mid:
                raise HTTPException(409, "這場正在刪除或補做辨識，完成後再按")
            if not st.meeting_db(mid).exists():   # 剛刪掉
                raise HTTPException(404, "沒有這場會議")
            if self._late_active(mid):   # 手機正在補傳（補傳不寫 room_pending，同時發生也沒關係）
                raise HTTPException(409, LATE_BUSY.format("按"))
            ro = st.Store(st.meeting_db(mid), readonly=True)   # 先唯讀看：不是手機收音的會議一個位元組都不動
            try:
                m = ro.meta()
            finally:
                ro.close()
            if "room" not in m:
                raise HTTPException(409, room_mod.NOT_ROOM)
            pend = m.get("room_pending")
            if pend is not None:
                s = st.Store(st.meeting_db(mid), synchronous="FULL")
                try:
                    s.set_meta("room_abandoned", {**json.loads(pend),
                                                  "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
                    room_mod.drop_meta(s, "room_pending")
                finally:
                    s.close()
        if pend is not None:
            self.publish({"type": "unfinished"})
        return {"ok": True, "cleared": pend is not None}

    def room_info(self, rs: room_mod.RoomStream | None, key: str, mid: int | None) -> dict:
        """GET /api/room/state：補傳接回來的用它；這次程式開過的串流用它；都沒有（程式重啟過）照 meta 回確認到哪裡（不寫入）。"""
        lr = self.late.get(mid) if mid is not None else None
        info = lr.info() if lr is not None and lr.key == key else None
        if info is not None:
            return info
        if rs is not None and key not in self.late_seen:
            return rs.info()
        db = st.meeting_db(mid)
        if not db.exists():
            raise room_mod.RoomError(409, room_mod.GONE)
        s = st.Store(db, readonly=True)
        try:
            m = s.meta()
        finally:
            s.close()
        return room_mod.late_info(m, key, mid, rs.now if rs is not None else self.late_now(m))

    def room_forward(self, b, rs: room_mod.RoomStream, kind: str) -> dict:
        """電腦或 iPad 按的暫停、繼續：不動收音（runner.pause／resume），轉給收音的手機（放在上傳的回應裡，也推送給面板）。
        手機收到後送出的暫停、繼續紀錄寫進去之前，狀態列顯示等手機（status.remote.pending_cmd）。
        手機最後一次請求的開始超過 3 秒：409，請使用者在手機上按。"""
        if rs.status()["link"] != "ok":
            raise HTTPException(409, ROOM_OFFLINE)
        cid = rs.set_cmd(kind)
        self._room_cmd_sent(b, cid, kind)
        return {"forwarded": True, "cmd": {"id": cid, "kind": kind}}

    def _room_cmd_sent(self, b, cid: str, kind: str) -> None:
        self.publish({"type": "room_cmd", "meeting_id": b.meeting_id, "cmd": {"id": cid, "kind": kind}})
        try:   # 狀態列馬上顯示「等手機……」，不等下一次定時更新
            b.pipeline.update_status(**b.runner.asr.status())
        except Exception:
            log.exception("更新狀態失敗")

    def stop_room(self, b, rs: room_mod.RoomStream, ev: threading.Event, ctl: dict, force: bool) -> dict:
        """手機收音的會議按停止：
        - 手機連著（最後一次請求的開始在 10 秒內）：轉給手機，手機送完錄音、送出「結束」並處理完才結束；
          手機 20 秒沒有送新的紀錄也照樣結束（工作執行緒裡看，_room_stop_due）。
        - 手機沒有連線：409 加上 need_force，面板問使用者「仍要結束嗎」；force 才結束，記下 meta room_pending。
          轉給手機 room_stop_idle 秒以上還沒結束（手機一直在錄、在送）時再按一次也一樣問。
        伺服器不會因為手機沒有連線就自己結束會議（不自動丟）。"""
        if ev.is_set():   # 已經在結束
            return {"ok": True}
        if rs.info()["state"] == "ended":   # 手機已經送了「結束」：直接結束（收尾時收音佇列裡剩下的照樣處理完）
            ev.set()
            return {"ok": True}
        if force:
            ctl["since"] = ctl["since"] or datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._room_pending(b.store, rs, ctl)
            ev.set()
            return {"ok": True}
        if not rs.connected():
            raise Refused(409, ROOM_STOP_OFFLINE, need_force=True)
        if ctl["stop_at"] is None:   # 按第二次不重新計時
            cid = rs.set_cmd("stop")
            ctl["seq"], ctl["moved"] = rs.progress, self.mono()
            ctl["stop_at"] = ctl["moved"]
            self._room_cmd_sent(b, cid, "stop")
        elif self.mono() - ctl["stop_at"] >= self.room_stop_idle:
            # 轉給手機很久了，手機還在錄（舊的頁面、沒收到指令）或還在送：再按一次就問使用者要不要直接結束
            raise Refused(409, ROOM_STOP_WAITING, need_force=True)
        return {"ok": True, "forwarded": True}

    def _room_stop_due(self, rs: room_mod.RoomStream, ctl: dict) -> bool:
        """（工作執行緒）按了停止、轉給手機之後：手機 room_stop_idle 秒沒有送新的紀錄就照樣結束。
        只看聲音、暫停、★、結束這些（rs.progress）：手機狀態在收音時每 5 秒一筆，手機沒照指令做時也會一直送。"""
        if ctl["stop_at"] is None:
            return False
        now = self.mono()
        if rs.progress != ctl["seq"]:
            ctl["seq"], ctl["moved"] = rs.progress, now
        if now - max(ctl["stop_at"], ctl["moved"]) < self.room_stop_idle:
            return False
        ctl["since"] = ctl["since"] or datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.publish({"type": "notice", "message": f"手機 {self.room_stop_idle:.0f} 秒沒有送新的錄音，先結束會議；"
                                                   "手機上還沒送到的錄音之後補傳進這一場"})
        return True

    @staticmethod
    def _room_pending(store, rs: room_mod.RoomStream, ctl: dict) -> None:
        """沒有等到手機的「結束」就結束了：記下從什麼時候開始等手機補傳（since，UTC），和當時確認、收到的序號。"""
        info = rs.info()
        store.set_meta("room_pending", {"since": ctl["since"], "durable_seq": info["durable_seq"],
                                        "next_seq": info["next_seq"]})

    def _keep_awake(self) -> power.KeepAwake | None:
        """（會議的工作執行緒）讓電腦不進入閒置睡眠；結束也要在同一條執行緒（SetThreadExecutionState 只對呼叫的執行緒有效）。
        做不到只記下來，會議照常。"""
        k = power.KeepAwake(self.kernel32)
        try:
            k.start()
        except Exception:
            log.exception("沒辦法讓電腦不睡")
            return None
        return k

    def _start_failed(self, detail: str) -> None:
        """開始會議失敗：上一場已經關掉了，開到一半時也可能推過「進行中」的狀態（例如收掉翻譯執行緒時），
        重送一次完整畫面讓面板回到「尚未開始」，錯誤訊息和面板自己顯示的一樣。"""
        self.error = f"無法開始會議：{detail}"
        self.publish(self.snapshot())

    def _start_live(self, req: LiveReq, remote: bool = False) -> dict:
        if self.recovering is not None:
            raise HTTPException(409, "正在補做辨識，請等它完成再開始會議")
        if req.room is not None and (self.rooms.find(req.room.stream_id) is not None   # 換掉目前的會議、載入模型之前就講清楚
                                     or self.room_meeting(room_mod.stream_key(req.room.stream_id), retry_error=False) is not None):
            raise HTTPException(409, ROOM_USED)
        if req.pins and req.analysis != self.cloud_choice:
            raise HTTPException(400, "不連網時用不到釘選檔案，請先清除")
        if req.project is not None and req.analysis != self.cloud_choice:
            raise HTTPException(400, "不連網時用不到專案資料夾，請先清除")
        if req.screen_send and req.analysis != self.cloud_choice:
            raise HTTPException(400, "不連網時截圖不會送出；要送給 Claude 請把分析改成 Claude")
        pins = prepare_pins(req.pins)   # 有問題的檔案在開會前就講清楚
        tw = check_terms(req.terms, self.hotword_counter) if req.terms else {"terms": [], "hotwords": None, "tokens": None}
        if req.terms and not tw["ok"]:
            raise HTTPException(400, tw["error"])
        llm = translate = None
        if req.analysis == self.cloud_choice:
            try:
                llm, translate = self.cloud_factory()
            except Exception as e:  # 沒有金鑰、套件沒裝：開會前就講清楚，不默默改成不分析
                raise HTTPException(400, DESK_NO_MODEL.format(e=e) if self.desk is not None else f"無法使用 Claude：{e}")
            host = api_host(llm)
            if req.screen_send and host is not None and host != API_HOST:   # 同意的是「送到 Anthropic」
                raise HTTPException(400, f"模型連到的不是 {API_HOST}（現在是 {host}），不能送出畫面截圖")
        self.stop_current()   # 只會換掉重播、開啟的舊會議、已經結束的即時會議（進行中的在 _claim_start 就擋下了）
        project = self.open_project(req.project) if req.project is not None else None
        rs = None
        try:
            rec = self.get_recognizer(req.language, tw["hotwords"])
            self.stop = threading.Event()
            self.error = ""
            if req.room is not None:   # 手機收音：串流留到程式結束；音源照 DeviceSet 的介面（資料庫 FULL、暫存音檔 fsync，見 build_live）
                rs = self.rooms.create(req.room.stream_id, label=req.room.label, agc=req.room.agc,
                                       codec=req.room.codec, mono=self.mono,
                                       kind="browser" if self.company is not None else "phone")
                devices = self.room_factory(rs)
            else:
                devices = self.devices_factory(tuple(req.sources))
            built = build_live(devices=devices, recognize=rec, now=self.clock_factory(), publish=self.publish,
                               title=req.title.strip() or "即時會議", language=req.language, glossary=req.glossary,
                               llm=llm, translate=translate, pins=pins, project=project,
                               screen_send=req.screen_send, screen_kw=self.screen_kw, terms=tw["terms"],
                               hotwords=tw["hotwords"], hotword_tokens=tw["tokens"], **self.live_kw)
        except Exception as e:
            if project is not None:
                project.close()
            if rs is not None:   # 手機可以用同一個 stream_id 再試
                self.rooms.remove(rs)
            detail = e.detail if isinstance(e, HTTPException) else f"{type(e).__name__}: {e}"
            self._start_failed(detail)
            if isinstance(e, HTTPException):
                raise
            raise HTTPException(500, detail) from e
        if rs is not None:   # 手機自己按的「繼續」：remote.json 沒有允許遠端擷取畫面時，電腦的畫面擷取不跟著繼續
            built.runner.screen_resume_ok = lambda: self.remote is None or self.remote.allow_screen
        try:
            built.runner.start()
        except Exception as e:
            if rs is not None:
                self.rooms.remove(rs)
            built.store.set_meta("ended_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
            built.store.set_meta("start_error", f"{type(e).__name__}: {e}")
            built.close()
            try:  # 還沒開始就失敗的會議什麼都沒有，不留在會議清單裡；刪不掉就留著，標記為開始失敗
                shutil.rmtree(st.meeting_db(built.meeting_id).parent)
            except OSError:
                pass
            self._start_failed(f"無法開始收音：{e}")
            raise HTTPException(500, f"無法開始收音：{e}")
        if rs is not None:
            devices.bind(built.meeting_id)
            try:   # T0 是 LiveASR 開始收音時（RoomSet.open，回應前幾毫秒）取的；補傳靠這筆對得上串流和時間軸
                room = {"t0": rs.t0, "stream_sha256": rs.key, "stream": rs.key, "label": rs.label,
                        "agc": rs.agc, "codec": rs.codec, "started_remote": True}
                if self.company is not None:   # 公司模式：從本機連接埠的瀏覽器開始、用瀏覽器收音（補傳、匯出照這個用字）
                    room.update(started_remote=False, recorder="browser")
                    built.store.set_meta("site", "company")
                built.store.set_meta("room", room)
            except Exception:
                log.exception("記下手機收音的設定失敗")
            self._room_indexed(rs.key, built.meeting_id)
        ctl = {"meeting_id": built.meeting_id, "stop_at": None, "seq": None, "moved": None, "since": None}
        with self.lock:
            self.built = built
            self.room_ctl = ctl
        stop = self.stop
        keep = rs is not None or remote   # 手機收音、或從遠端開始的會議：進行中電腦不睡

        def work() -> None:
            awake = self._keep_awake() if keep else None   # 開始和結束都在這條執行緒
            alone, held = 0.0, False
            try:
                while not stop.wait(0.5):
                    if devices.done.is_set():   # 模擬用的音檔放完了；手機收音：手機的「結束」和之前的都處理完了
                        break
                    if rs is not None and self._room_stop_due(rs, ctl):   # 按了停止，手機 20 秒沒有送新的紀錄
                        break
                    # 面板全部關掉（使用者看不到「正在擷取」）：畫面擷取先停住，面板連回來再繼續
                    alone = 0.0 if self.screen_watched() else alone + 0.5
                    if alone >= self.nopanel_sec and not held:
                        built.runner.screen_hold("nopanel")
                        held = True
                    elif alone == 0.0 and held:
                        built.runner.screen_release("nopanel")
                        held = False
            finally:
                try:
                    ended = time.monotonic()
                    try:
                        if not finish_live(built):
                            self.error = "結束時還有句子沒辨識完，可以之後補做辨識"
                            self.publish({"type": "error", "message": self.error})
                    except Exception as e:
                        self.error = f"結束會議時出錯：{type(e).__name__}: {e}"
                        self.publish({"type": "error", "message": self.error})
                    # 收到了、卻沒寫進硬碟的紀錄（確認凍結、結束時等太久放棄了）：手機還留著，但這個串流已經把它們算成收過，
                    # 重送會被當成重複。之後的請求交給補傳（從 room_acked 接回，沒確認的截掉重寫）
                    cap = getattr(built.runner.asr, "thread", None)   # 收音執行緒還在寫（收尾出錯）時不能交給補傳截檔
                    lost = rs is not None and rs.durable_seq < rs.next_seq - 1
                    if lost and (cap is None or not cap.is_alive()):
                        self.late_seen.add(rs.key)
                    if rs is not None and (not rs.ended or lost):   # 手機上可能還有錄音要補傳進這一場
                        try:
                            ctl["since"] = ctl["since"] or datetime.now(timezone.utc).isoformat(timespec="seconds")
                            self._room_pending(built.store, rs, ctl)   # 收尾之後的序號
                        except Exception:
                            log.exception("記下手機還沒送到的錄音失敗")
                    built.pipeline.status["running"] = False   # 正常結束時 finish() 已經清掉；出錯時也要清，這場才會列進「補做辨識」
                    if built.pipeline.project is not None:   # 會議結束就放開專案索引
                        built.pipeline.project.close()
                    pv = self.preview   # 這場會議中、或會議開始前為這場預覽的，都不能留到下一場
                    if pv is not None and (pv.get("meeting") == built.meeting_id
                                           or (pv.get("meeting") is None and pv["at"] < ended)):
                        self.preview = None
                    self.publish({"type": "after", "meeting_id": built.meeting_id})   # 面板重新取完整畫面，顯示會後列
                finally:
                    if awake is not None:
                        awake.stop()

        self.thread = threading.Thread(target=work, name="live", daemon=True)
        self.thread.start()
        self.publish(self.snapshot())
        if rs is not None:   # 手機從樣本 0 開始錄
            return {"meeting_id": built.meeting_id, "t0": rs.t0, "s_now": 0}
        return {"meeting_id": built.meeting_id}

    # ---- 畫面擷取----
    def screen_windows(self) -> list[dict]:
        try:
            return self.screen_capture.windows()
        except Exception as e:
            raise HTTPException(500, f"列不出視窗：{type(e).__name__}: {e}")

    def screen_preview(self, req: ScreenPreviewReq) -> dict:
        """抓一張給使用者看（只放在記憶體，不存檔、不送出）。開始擷取時用這次預覽的視窗與裁切，擷取的就是預覽過的。"""
        from .screen import encode_frame, image_tokens
        if len(req.crop) != 4 or any(not 0 <= x <= 45 for x in req.crop):
            raise HTTPException(400, "裁切每一邊要在 0 到 45% 之間")
        if not any(w["hwnd"] == req.hwnd for w in self.screen_windows()):   # 只能預覽清單上的視窗
            raise HTTPException(400, "這個視窗不在可以擷取的清單裡，請重新整理清單")
        now = time.monotonic()
        if now - self.preview_at < PREVIEW_GAP:
            raise HTTPException(429, "預覽太頻繁，請稍等一下再按")
        self.preview_at = now
        crop = tuple(x / 100 for x in req.crop)
        try:
            src = self.screen_capture.source(req.hwnd, crop)
            frame, st = src.grab()
        except Exception as e:
            raise HTTPException(400, f"抓不到這個視窗：{e}")
        if frame is None:
            from .screen import REASONS
            raise HTTPException(400, f"抓不到這個視窗：{REASONS.get(st.split(':')[0], st)}")
        enc = encode_frame(frame)
        pid = secrets.token_urlsafe(12)
        b = self.built   # 會議中預覽的只能用在這一場；會議開始前預覽的可以用在接著開始的那一場
        self.preview = {"id": pid, "source": src, "crop": list(req.crop), "at": now,
                        "meeting": b.meeting_id if self.live_running() and b is not None else None, **enc}
        log.info("預覽畫面：%s %dx%d", src.describe, enc["width"], enc["height"])   # 只記執行檔名，不記標題
        notes = []
        if getattr(src, "tabbed", False) and req.crop[0] < 15:
            notes.append("這是瀏覽器（或用瀏覽器技術做的程式）：視窗上方的分頁列和網址列也會被擷取，"
                         "其他分頁的標題、網址會存進截圖（有勾選送出時也會送出）。請看預覽圖，用「上」把它們裁掉再預覽一次。")
        if enc["width"] < 1000:
            notes.append("視窗內容不到 1000 像素寬，分享畫面上的小字可能看不清楚；可以把會議視窗拉大再預覽。")
        return {"preview_id": pid, "window": src.describe, "w": enc["width"], "h": enc["height"],
                "bytes": len(enc["data"]), "tokens": image_tokens(enc["width"], enc["height"]), "notes": notes}

    def screen_start(self, req: ScreenStartReq) -> dict:
        b = self.built
        if not self.live_running():
            raise HTTPException(409, "會議開始之後才能開始擷取畫面")
        if not req.agreed:
            raise HTTPException(400, "請先勾選同意")
        pv = self.preview
        if pv is None or not hmac.compare_digest(pv["id"], req.preview_id):
            raise HTTPException(400, "找不到這次預覽，請重新預覽")
        if time.monotonic() - pv["at"] > PREVIEW_SEC:
            self.preview = None
            raise HTTPException(400, "預覽已經過期，請重新預覽")
        if pv["meeting"] is not None and pv["meeting"] != b.meeting_id:
            self.preview = None
            raise HTTPException(400, "這是上一場會議的預覽，請重新預覽")
        if req.send != bool(b.pipeline.status.get("screen_send")):   # 同意的內容（存在本機／送到 Anthropic）要和這場會議一樣
            raise HTTPException(409, "同意的內容和這場會議的設定不一樣，請重新勾選同意")
        self.preview = None   # 一次預覽只能用一次
        src = pv["source"]
        try:
            b.runner.start_screen(src, info={"crop": pv["crop"], "w": pv["width"], "h": pv["height"]})
        except Exception as e:
            raise HTTPException(400, f"無法開始擷取：{e}")
        return {"ok": True, "window": src.describe, "send": bool(b.pipeline.status.get("screen_send"))}

    def screen_stop(self) -> dict:
        if not self.live_running():
            raise HTTPException(409, "目前沒有進行中的會議")
        return {"stopped": self.built.runner.stop_screen()}

    def screen_image(self, shot_id: int) -> Response:
        """這場會議（或重播的來源會議）的一張截圖。只認資料庫裡的編號，路徑限定在那場會議的 screens/ 底下，並核對雜湊值。"""
        import hashlib
        from .screen import MEDIA, ScreenFiles
        with self.lock:
            b = self.built or self.view
            if b is None:
                raise HTTPException(404, "沒有這張截圖")
            row = b.store.screenshot(shot_id)
            src = b.store.meta().get("screens_from")
            mid = int(src) if src else b.meeting_id
        if row is None:
            raise HTTPException(404, "沒有這張截圖")
        try:
            path = ScreenFiles(st.meeting_db(mid).parent).resolve(row["path"])
            data = path.read_bytes()
        except Exception:
            raise HTTPException(404, "截圖的檔案不在了")
        if hashlib.sha256(data).hexdigest() != row["sha"]:
            raise HTTPException(404, "截圖的檔案內容和紀錄不一樣")
        return Response(data, media_type=MEDIA[path.suffix], headers=NO_STORE)

    # ---- 專案資料夾 ----
    def _project_in_use(self, pid: str) -> bool:
        b = self.built
        return self.live_running() and b.pipeline.project is not None and b.pipeline.project.info.get("id") == pid

    def check_project(self, path: str) -> dict:
        """開會前：檢查資料夾、建立或更新索引，回傳確認畫面要看的摘要。"""
        try:
            root = project_mod.check_folder(path)
        except project_mod.Unsupported as e:
            raise HTTPException(400, str(e))
        if self._project_in_use(project_mod.project_id(root)):
            raise HTTPException(409, "會議正在用這個資料夾的索引，結束後再更新")
        with self.project_lock:   # 同時只建一份索引
            ix = project_mod.Index(root)
            try:
                s = ix.update(progress=lambda m: self.publish({"type": "notice", "message": m}))
            except project_mod.Unsupported as e:
                raise HTTPException(400, str(e))
            finally:
                ix.close()
        ex = s["excluded"]
        s["excluded"] = {k: (v if isinstance(v, dict) else {"n": len(v), "list": v[:PROJECT_LIST_MAX]}) for k, v in ex.items()}
        return s

    def open_project(self, sel: ProjectSel):
        """開始會議：用確認畫面那一次建好的索引，不重新掃描；索引之後變過就要重新確認。"""
        try:
            root = project_mod.check_folder(sel.path)
        except project_mod.Unsupported as e:
            raise HTTPException(400, f"專案資料夾：{e}")
        if not (project_mod.projects_dir() / project_mod.project_id(root) / "index.db").exists():
            raise HTTPException(409, "專案資料夾還沒檢查，請先按「檢查」並看過要送出的內容")
        proj = project_mod.open_project(root)
        if proj.sha != sel.sha:
            proj.close()
            raise HTTPException(409, "專案資料夾的內容和確認時不一樣，請重新檢查")
        return proj

    def projects(self) -> list[dict]:
        return [{**p, "name": Path(p["root"]).name, "meetings": project_mod.meetings_using(p["id"]),
                 "in_use": self._project_in_use(p["id"])} for p in project_mod.list_indexes()]

    def delete_project(self, pid: str) -> dict:
        """刪除一個資料夾的索引（原資料夾不動）。已經存進會議資料庫的片段不會跟著刪，列出是哪幾場。"""
        if not (len(pid) == 12 and all(c in "0123456789abcdef" for c in pid)):
            raise HTTPException(400, "索引編號不對")
        d = project_mod.projects_dir() / pid
        if not (d / "index.db").exists():
            raise HTTPException(404, "沒有這個索引")
        if self._project_in_use(pid):
            raise HTTPException(409, "會議正在用這個索引，結束後再刪")
        with self.project_lock:
            try:
                shutil.rmtree(d)
            except OSError as e:
                raise HTTPException(409, f"索引刪不掉，可能還在使用中（{type(e).__name__}）")
        return {"ok": True, "meetings": project_mod.meetings_using(pid)}

    def devices(self) -> dict:
        """開會前偵測收音裝置。會議進行中不偵測：收音時不要另外初始化一次音訊系統。"""
        with self.lock:
            busy = self.built is not None and self.built.runner is not None and self.thread is not None \
                and self.thread.is_alive()
        if busy:
            return {"known": False}
        try:
            return {"known": True, **self.device_probe()}
        except Exception as e:
            return {"known": False, "error": f"{type(e).__name__}: {e}"}

    def unfinished(self) -> list[dict]:
        """沒有正常結束、或還有暫存音檔沒辨識的即時會議。進行中的那場不算。"""
        cur = self.built.meeting_id if self.live_running() else None
        out = []
        for mid in st.list_meeting_ids():
            if mid == cur or mid == self.recovering:
                continue
            s = st.Store(st.meeting_db(mid), readonly=True)
            try:
                m = s.meta()
                if m.get("mode") != "live":
                    continue
                folder = st.meeting_db(mid).parent
                chunks = s.audio_chunks()
                todo = [c for c in chunks if not c["transcribed"]]
                if "ended_at" in m and not todo:
                    continue
                size = lambda c: (folder / c["path"]).stat().st_size if (folder / c["path"]).exists() else 0
                out.append({"id": mid, "title": m.get("title", ""), "started_at": m.get("started_at", ""),
                            "ended": "ended_at" in m, "segments": len(s.segments()), "todo_chunks": len(todo),
                            "todo_sec": round(sum(size(c) for c in todo) / 32000), "audio_mb": round(sum(size(c) for c in chunks) / 1e6, 1)})
                if "room_late" in m and any(c["source"] == "room" for c in todo):   # 手機收音：會議結束之後補傳進來的
                    out[-1]["reason"] = self.text(LATE_TODO)
            finally:
                s.close()
        return out

    def start_recover(self, mid: int) -> None:
        # 檢查到開始補做（載入辨識模型）之間佔住位子：這段時間另一台按開始會議會回 409，不會兩邊同時用、同時載入辨識模型
        self._claim_start("正在開始會議，請稍候", live="會議進行中，結束後再補做辨識")
        try:
            self._start_recover(mid)
        finally:
            self.starting = False

    def _start_recover(self, mid: int) -> None:
        if self.recovering is not None:
            raise HTTPException(409, "已經在補做另一場")
        info = {u["id"]: u for u in self.unfinished()}.get(mid)
        if info is None:
            raise HTTPException(404, "這場會議不需要補做辨識")
        with self.summary_lock:   # 檢查和佔住要一起做：載入模型的 10 秒內也不能開始產生這場的摘要
            job = self.summary_job
            if job is not None and job["meeting_id"] == mid and job["state"] == "running":
                raise HTTPException(409, "這場正在產生會後摘要，完成後再補做辨識")
            if self.recovering is not None:
                raise HTTPException(409, "已經在補做另一場")
            with self.lock:   # 手機正在補傳這場：等它傳完（補傳也在這把鎖裡看 recovering）
                self._late_claim(mid, "補做辨識")
                if info["todo_chunks"]:
                    self.recovering = mid
            if not info["todo_chunks"]:   # 錄音都辨識過了（或根本沒錄到）：不用載入模型，記下結束時間就好
                self._mark_ended(mid)
        if not info["todo_chunks"]:     # 鎖外面才通知面板（重送畫面要拿 self.lock）
            self.publish({"type": "notice", "message": f"第 {mid} 場沒有要補辨識的錄音，已標記為結束"})
            self.publish({"type": "unfinished"})
            cur = self.built or self.view
            if cur is not None and cur.meeting_id == mid:   # 面板正在看這場：重新送完整畫面
                self.publish(self.snapshot())
            return
        try:
            src = st.Store(st.meeting_db(mid), readonly=True)
            try:
                meta = src.meta()   # 下面檢查「語音送到哪裡」用
                language = src.meta().get("language", "zh")
                hotwords = src.meta().get("hotwords") or None   # 用那一場開會時的專有名詞
            finally:
                src.close()
            rec = self.get_recognizer(language, hotwords)
            try:   # 會送出語音的辨識，只能送到這場開會時的那個位址（家用的辨識不送出，什麼都不做）
                dest.require_same_asr(meta, rec)
            except dest.DestMismatch as e:
                rec.hotwords = None
                raise HTTPException(409, str(e)) from None
            sends = dest.of(rec)   # 家用是 None
        except BaseException:   # 上面的 409 也從這裡出去：位子一定要放掉，不然之後不能開會、不能補做
            self.recovering = None
            raise
        if sends is not None:   # 開始之前先講清楚錄音會送到哪裡（家用的補做都在這台電腦，沒有這一則）
            self.publish({"type": "notice", "message": RECOVER_SENDS.format(mid=mid, host=sends["host"])})

        def work() -> None:
            from .live import recover
            store = st.Store(st.meeting_db(mid))
            try:
                bind = getattr(rec, "bind_meeting", None)   # 遠端的辨識：補做時專有名詞有沒有跟著錄音送出去，照實記進這場。家用的沒有
                if callable(bind):
                    bind(store, self.publish, recovering=True)
                # 遠端的辨識補做時用它「慢慢等」的那一種（patient）；家用的沒有這個屬性，照原樣傳
                res = recover(store, st.meeting_db(mid).parent, getattr(rec, "patient", rec), language=language,
                              segmenter_factory=self.live_kw.get("segmenter_factory", Segmenter), progress=lambda msg: self.publish({"type": "notice", "message": f"補做第 {mid} 場：{msg}"}))
                msg = f"第 {mid} 場補做完成：新增 {res['added']} 句，已有的 {res['skipped_existing']} 句略過"
                self.publish({"type": "notice", "message": msg})
                if self.company is not None:   # 公司模式：只補逐字稿。那一場就算記著用過 Claude（例如從家裡複製來的）也不補分析
                    return
                try:   # 原本有連網分析的會議：補上的句子接著補分析、補翻譯（只送到開會時的那一家、那一台）
                    from .recovered import after_recover
                    post = after_recover(store, self.cloud_factory, progress=lambda m: self.publish(
                        {"type": "notice", "message": f"{msg}。{m}（逐字稿送到 {dest.label(dest.recorded(store.meta()))}）"}))
                    if post is not None:
                        self.publish({"type": "notice", "message": (
                            f"{msg}。補分析 {post['windows']} 段，新增 {post['items']} 則"
                            + (f"（{post['failed']} 段失敗）" if post["failed"] else "")
                            + (f"，補翻譯 {post['translated']} 句" if post["translate"] else "")
                            + (f"，補重點 {post['recaps']} 則" if post.get("recaps") else "")
                            + ("" if self.desk is not None else f"，花費 ${post['cost_usd']:.4f}"))})   # 公司的模型不算錢
                except dest.DestMismatch as e:
                    self.publish({"type": "notice", "message": f"{msg}。沒有補分析：{e}"})
                except Exception as e:   # 沒有金鑰、斷網：逐字稿已經補好，只是沒分析
                    self.publish({"type": "notice", "message": f"{msg}。沒有補分析：{_err(e)}"})
            except Exception as e:
                self.publish({"type": "error", "message": f"補做辨識失敗：{_err(e)}"})
            finally:
                store.close()
                rec.hotwords = None
                self.recovering = None
                self.publish({"type": "unfinished"})
                cur = self.built or self.view
                if cur is not None and cur.meeting_id == mid:   # 面板正在看這場：重新送完整畫面
                    self.publish(self.snapshot())

        threading.Thread(target=work, name="recover", daemon=True).start()

    def _mark_ended(self, mid: int) -> None:
        """沒有錄音要補的未結束會議：只補上結束時間（和補做辨識完成時一樣），不再列在待補清單。"""
        s = st.Store(st.meeting_db(mid))
        try:
            if "ended_at" not in s.meta():
                s.set_meta("ended_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
                s.set_meta("ended_by", "recover")
        finally:
            s.close()

    def discard(self, mid: int) -> None:
        """刪除一場沒有正常結束的會議（整個資料夾，含音檔）。只接受 unfinished() 列出的會議。
        佔住位子再判斷要不要關掉目前的會議：判斷之後另一台剛開始的會議不會被這裡關掉。即時會議進行中也可以刪別場。"""
        self._claim_start("正在開始會議，請稍候", live=None)
        try:
            self._discard(mid)
        finally:
            self.starting = False

    def _discard(self, mid: int) -> None:
        if mid not in [u["id"] for u in self.unfinished() if not u["ended"]]:
            raise HTTPException(404, "只能刪除沒有正常結束的會議")
        job = self.summary_job
        if job is not None and job["meeting_id"] == mid and job["state"] == "running":
            raise HTTPException(409, "這場正在產生會後摘要，完成後再刪除")
        b, v = self.built, self.view
        uses = (b is not None and (b.meeting_id == mid or (b.source is not None and b.store.meta().get("replay_of") == str(mid))))
        if uses and self.thread is not None and self.thread.is_alive():
            raise HTTPException(409, "正在重播這場，停止後再刪除")
        key = self._room_key(mid)
        with self.lock:   # 手機正在補傳這場：等它傳完；刪除時送到的補傳 409（錄音留在手機上）
            self._late_claim(mid, "刪除")
            self.discarding = mid
        try:
            self._discard_files(mid, uses or (v is not None and v.meeting_id == mid))
            if key is not None:   # 刪掉的是手機收音的會議：同一個編號之後會給新的會議，那支手機之後送來的一律 409（不在了）
                with self.room_index_lock:
                    self.room_gone.add(key)
                    if self.room_index is not None and self.room_index.get(key) == mid:
                        del self.room_index[key]
        finally:
            self.discarding = None

    @staticmethod
    def _room_key(mid: int) -> str | None:
        """那一場的 meta room 記的串流雜湊（不是手機收音的會議、讀不到就是 None）。唯讀。"""
        try:
            s = st.Store(st.meeting_db(mid), readonly=True)
            try:
                room = json.loads(s.meta().get("room") or "null")
            finally:
                s.close()
        except Exception:
            return None
        return (room.get("stream_sha256") or room.get("stream")) if isinstance(room, dict) else None

    def _discard_files(self, mid: int, close: bool) -> None:
        if close:   # 開著的檔案先關掉，Windows 才刪得掉
            self.stop_current()
            self.publish(self.snapshot())
        folder = st.meeting_db(mid).parent
        try:   # 先刪資料庫：刪不掉（檔案被別的程式開著）就停在這裡，錄音不動，之後還能補做辨識
            for name in ("meeting.db", "meeting.db-wal", "meeting.db-shm"):
                (folder / name).unlink(missing_ok=True)
        except OSError as e:
            raise HTTPException(409, f"刪不掉（檔案被別的程式開著）：{e}；錄音沒有動") from e
        shutil.rmtree(folder)

    def start_replay(self, source: int, speed: float) -> int:
        self._claim_start("正在開始會議，請稍候")
        try:
            return self._start_replay(source, speed)
        finally:
            self.starting = False

    def _start_replay(self, source: int, speed: float) -> int:
        if self.recovering is not None:
            raise HTTPException(409, "正在補做辨識，請等它完成")
        if source not in st.list_meeting_ids():
            raise HTTPException(404, "沒有這場會議")
        self.stop_current()   # 只會換掉重播、開啟的舊會議、已經結束的即時會議（進行中的在 _claim_start 就擋下了）
        src = st.Store(st.meeting_db(source), readonly=True)
        try:
            segments, title = src.segments(), src.meta().get("title", "")
        finally:
            src.close()
        self.stop = threading.Event()
        self.error = ""
        built = build("replay", source_id=source, publish=self.publish, title=f"重播：{title}")
        with self.lock:
            self.built = built
        stop = self.stop

        def work() -> None:
            try:
                run_replay(segments, built.pipeline, speed=speed, stop=stop)
            except Stopped:
                pass
            except MissingRecording as e:
                self.error = str(e)
                self.publish({"type": "error", "message": self.error})
            except Exception as e:  # 不讓執行緒無聲地死掉
                self.error = f"重播中斷：{type(e).__name__}: {e}"
                self.publish({"type": "error", "message": self.error})
            finally:
                self.finished = built.meeting_id
                self.publish({"type": "after", "meeting_id": built.meeting_id})   # 面板重新取完整畫面，顯示會後列

        self.thread = threading.Thread(target=work, name="replay", daemon=True)
        self.publish(self.snapshot())
        self.thread.start()
        return built.meeting_id

    # ---- 已結束的會議：開啟、會後摘要、匯出----
    def open_meeting(self, mid: int) -> None:
        """唯讀開啟一場已結束的會議（檔案不變）。即時會議進行中、這場正在補做辨識時不行。
        佔住位子再檢查、換掉目前的會議：檢查之後另一台剛開始的會議不會被這裡關掉。"""
        self._claim_start("正在開始會議，請稍候", live=None)   # 進行中的檢查在下面（正在結束也算）
        try:
            self._open_meeting(mid)
        finally:
            self.starting = False

    def _open_meeting(self, mid: int) -> None:
        if self._live_open(self.built):
            raise HTTPException(409, "會議進行中，結束後再開啟其他會議")
        if self.recovering == mid:
            raise HTTPException(409, "正在補做這場的辨識，完成後再開啟")
        if mid not in st.list_meeting_ids():
            raise HTTPException(404, "沒有這場會議")
        self.stop_current()
        self.error = ""
        store = st.Store(st.meeting_db(mid), readonly=True)
        with self.lock:
            self.view = View(mid, store)
        self.publish(self.snapshot())

    def _busy_live(self, mid: int) -> bool:
        b = self.built
        return b is not None and b.meeting_id == mid and self._live_open(b)

    def summary_estimate(self, mid: int) -> dict:
        """對話框要顯示的：會送什麼、估計多少錢、要不要另外勾選同意。不連網、不寫入。"""
        if mid not in st.list_meeting_ids():
            raise HTTPException(404, "沒有這場會議")
        s = st.Store(st.meeting_db(mid), readonly=True)
        try:
            meta = s.meta()
            inp = sm.build_input(s, **self.summary_kw)
            todo = [c for c in s.audio_chunks() if not c["transcribed"]]
        finally:
            s.close()
        key = self.safe_key_status()
        host = key.get("host") or ""   # 查不到就不能送，不當成 Anthropic
        no_chat = DESK_NO_CHAT if self.desk is not None and self.desk.chat is None else ""   # 小程式版沒有設定分析用的模型（家用是空的）
        reason = ("會議還在進行，停止後再產生" if self._busy_live(mid) else self.summary_block_reason(mid, meta)) or no_chat \
            or sm.too_short_or_long(inp, **self.summary_limit) or ("" if host else NO_HOST)
        folder = st.meeting_db(mid).parent
        todo_bytes = sum((folder / c["path"]).stat().st_size for c in todo if (folder / c["path"]).exists())
        return {"meeting_id": mid, "content_hash": sm.input_hash(inp), "estimate": sm.estimate(inp),
                "needs_consent": sm.needs_consent(meta, host), "host": host, "model": inp["model"], "key": key,
                "reason": reason, "todo_sec": round(todo_bytes / 32000), "marks": len(inp["marks"]),
                "questions": len(inp["questions"]), "terms": len(inp["terms"]), "llm": meta.get("llm", "")}

    def start_summary(self, mid: int, req: SummaryReq) -> dict:
        """使用者按了「開始產生」：檢查都過了才在背景呼叫（不自動重試）。"""
        note = " ".join(req.note.split())
        if len(note) > sm.MAX_NOTE:
            raise HTTPException(400, f"備註最多 {sm.MAX_NOTE} 個字")
        with self.summary_lock:
            j = self.summary_job
            if j is not None and j["state"] == "running":
                raise HTTPException(409, f"已經有一份會後摘要在產生（第 {j['meeting_id']} 場），完成後再按")
            if mid not in st.list_meeting_ids():
                raise HTTPException(404, "沒有這場會議")
            if self._busy_live(mid):
                raise HTTPException(409, "會議還在進行，停止後再產生")
            ro = st.Store(st.meeting_db(mid), readonly=True)
            try:
                meta = ro.meta()
            finally:
                ro.close()
            if (why := self.summary_block_reason(mid, meta)):
                raise HTTPException(409, why)
            store = st.Store(st.meeting_db(mid))   # 這時才建新表（schema 10）
            try:
                inp = sm.build_input(store, note=note, **self.summary_kw)
                if sm.input_hash(sm.build_input(store, **self.summary_kw)) != req.content_hash:
                    raise HTTPException(409, "內容在你確認之後變了（例如補做了辨識），請重新確認")
                if self.desk is not None and self.desk.chat is None:   # 小程式版沒有設定分析用的模型：講清楚，不是「太長」
                    raise HTTPException(400, DESK_NO_CHAT)
                if (why := sm.too_short_or_long(inp, **self.summary_limit)):
                    raise HTTPException(400, why)
                try:
                    summarizer = self.summarizer_factory()
                except Exception as e:   # 沒有金鑰、套件沒裝
                    raise HTTPException(400, DESK_NO_MODEL.format(e=e) if self.desk is not None else f"無法使用 Claude：{e}")
                host = dest.host_of(summarizer)
                if not host:
                    raise HTTPException(400, NO_HOST)
                if (req.host, req.model) != (host, inp["model"]):   # 使用者看過的是別的主機、別的模型（或頁面是舊的）
                    raise HTTPException(409, f"要送去的地方在你確認之後變了（現在是 {host}，{inp['model']}），請重新確認")
                need = sm.needs_consent(meta, host)
                if need and not req.consent:
                    raise HTTPException(400, DESK_CONSENT if self.desk is not None
                                        else "這場開會時沒有把逐字稿送到 Anthropic（或連到的不是 Anthropic），請先勾選同意")
            except Exception:
                store.close()
                raise
            self.summary_job = {"meeting_id": mid, "state": "running", "phase": "thinking", "chars": 0, "message": "",
                                "host": host, "model": inp["model"], "t0": time.monotonic()}
        payload = {"input_hash": sm.input_hash(inp), "content_hash": req.content_hash, "needs_consent": need,
                   "consent": bool(req.consent and need), "host": host, "model": inp["model"], "effort": inp["effort"]}

        def progress(phase: str, chars: int, sec: float) -> None:
            j = self.summary_job
            if j is not None:
                j.update(phase=phase, chars=chars)
                self.publish({"type": "summary_job", "job": self.job_public()})

        def work() -> None:
            j = self.summary_job
            try:
                res = sm.run_summary(store, summarizer, inp, start_payload=payload, on_progress=progress)
                if res["status"] == "ok":
                    j.update(state="done", message="")
                    self.publish({"type": "summary", "meeting_id": mid, "summary": res["summary"]})
                else:
                    j.update(state="failed", message=res["status"])
                    self.publish({"type": "summary", "meeting_id": mid, "summary": sm.latest(store)})
                self.publish({"type": "summary_job", "job": self.job_public()})
            except Exception as e:   # 存檔失敗這類：不讓執行緒無聲地死掉
                log.exception("會後摘要的工作失敗")
                j.update(state="failed", message=f"error: {_err(e)}")
                self.publish({"type": "summary_job", "job": self.job_public()})
            finally:
                store.close()
                with self.summary_lock:
                    if self.summary_job is j:
                        self.summary_job = None

        threading.Thread(target=work, name="summary", daemon=True).start()
        self.publish({"type": "summary_job", "job": self.job_public()})
        return {"ok": True}

    def export(self, mid: int, *, transcript: bool, items: bool, part: str = "") -> dict:
        from . import export as ex
        if mid not in st.list_meeting_ids():
            raise HTTPException(404, "沒有這場會議")
        if self._busy_live(mid):
            raise HTTPException(409, "會議還在進行，停止後再匯出")
        try:
            if part == "summary":
                return {"text": ex.render_summary_part(mid)}
            s = st.Store(st.meeting_db(mid), readonly=True)
            try:
                meta = s.meta()
            finally:
                s.close()
            return {"name": ex.export_filename(meta, mid), "text": ex.render_markdown(mid, transcript=transcript, items=items)}
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(500, f"無法匯出：{type(e).__name__}: {e}")

    def add_mark(self, note: str, mid: int | None = None) -> dict:
        note = " ".join(note.split())
        if len(note) > MARK_NOTE_MAX:
            raise HTTPException(400, f"備註最多 {MARK_NOTE_MAX} 個字")
        with self.lock:
            b = self.built
            if mid is not None and (b is None or b.meeting_id != mid or not self._is_live(b)):
                raise HTTPException(409, STALE)
            if b is None or b.runner is None or not self.live_running():
                raise HTTPException(409, "會議進行中才能標記")
            if b.runner.asr.paused_at is not None:
                raise HTTPException(409, "暫停中不能標記，按「繼續」之後再標")
            t = round(b.runner.now(), 1)
            aid = b.store.add_action("mark", {"note": note}, t)
            marks = sm.marks(b.store)
        self.publish({"type": "marks", "meeting_id": b.meeting_id, "marks": marks})
        return {"id": aid, "t": t, "n": next((m["n"] for m in marks if m["id"] == aid), len(marks))}


def create_app(port: int = 8765, token: str | None = None, *, remote: RemoteConfig | None = None,
               ts_run: Callable | None = None, company: ServerConfig | None = None, desk=None, **kw) -> FastAPI:
    """remote：手機、平板的設定；有給的話 remote.port 進來的請求算遠端，先經過 RemoteGate。
    ts_run：讀 Tailscale 狀態用的指令（測試時換成假的）。Tailscale 的定時檢查由 main() 啟動（start_remote_health）。
    company：公司版的設定（server_config.ServerConfig）；有給就是公司模式（只做逐字稿、用瀏覽器收音，路由照 COMPANY_ROUTES）。
    這裡不讀 server.json，只看這個參數；不能和 remote 一起給。
    desk：公司小程式版的設定（desk.config.DeskConfig）；有給就是小程式版（路由照 DESK_ROUTES，辨識、分析、摘要的來源
    都要由呼叫端給，見 desk/app.py）。這裡不讀 desk.json，只看這個參數；不能和 company、remote 一起給。"""
    state = App(port, token, remote=remote, ts_run=ts_run, company=company, desk=desk, **kw)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        state.loop = asyncio.get_running_loop()
        yield
        state.health_stop.set()
        state.stop_current()
        state.close_late()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.app = state
    app.add_middleware(RemoteGate, state=state, router=app.router)   # 只檢查遠端連接埠；電腦的請求原樣通過

    def check_origin(headers) -> None:
        if headers.get("host", "") not in state.allowed_hosts:
            raise HTTPException(403, "不允許的 Host")
        origin = headers.get("origin")
        if origin is not None and origin not in state.allowed_origins:
            raise HTTPException(403, "不允許的來源")

    def guard(request: Request) -> None:
        if state.is_remote(request.scope):   # 遠端：Host、Origin、帳號已經由 RemoteGate 檢查過；通行碼用遠端自己的
            if not same_secret(request.headers.get("x-token", ""), state.remote_token):
                raise HTTPException(401, "通行碼不對")
            return
        check_origin(request.headers)
        if state.company is not None:   # 公司模式：403 Host／來源 → 401 通行碼 → 403 這個路由公司版不能用
            if not same_secret(request.headers.get("x-token", ""), state.token):   # 標頭裡有怪字元也只是 401
                raise HTTPException(401, "通行碼不對")
            route = request.scope.get("route")
            why = COMPANY_ROUTES.get((request.method, getattr(route, "path", None)), COMPANY_OTHER)
            if why is not None:
                raise HTTPException(403, why)
            return
        if not hmac.compare_digest(request.headers.get("x-token", ""), state.token):
            raise HTTPException(401, "通行碼不對")
        if state.desk is not None:   # 小程式版：403 Host／來源 → 401 通行碼 → 403 這個路由小程式版不能用（沒列的一律不能用）
            route = request.scope.get("route")
            why = DESK_ROUTES.get((request.method, getattr(route, "path", None)), DESK_OTHER)
            if why is not None:
                raise HTTPException(403, why)

    @app.get("/")
    def index(request: Request) -> Response:
        if state.is_remote(request.scope):   # 遠端：同一個面板，<html> 標上 data-remote="1"，CSP 多允許自己的 .js 和 wss://
            return HTMLResponse(remote_index(INDEX.read_text(encoding="utf-8")),
                                headers={"Content-Security-Policy": csp_remote(state.remote), **NO_STORE,
                                         "Referrer-Policy": "no-referrer"})
        if state.company is not None:
            # 最常見的是通道開在別的連接埠：回一頁看得懂的說明（沒有通行碼、沒有任何設定內容），不是 JSON
            if request.headers.get("host", "") not in state.allowed_hosts:
                return PlainTextResponse(COMPANY_BAD_HOST.format(port=state.company.public_port), status_code=403,
                                         headers=NO_STORE)
            check_origin(request.headers)
            return HTMLResponse(company_index(INDEX.read_text(encoding="utf-8"), state.company),
                                headers={"Content-Security-Policy": CSP_COMPANY, "Permissions-Policy": "microphone=(self)",
                                         **NO_STORE, "Referrer-Policy": "no-referrer"})
        check_origin(request.headers)
        if state.desk is not None:   # 小程式版：同一個面板，<html> 標上 data-desk 和要顯示的名字；CSP、標頭和家用的一樣
            return HTMLResponse(desk_index(INDEX.read_text(encoding="utf-8"), state.desk),
                                headers={"Content-Security-Policy": CSP, "Cache-Control": "no-store",
                                         "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"})
        return HTMLResponse(INDEX.read_text(encoding="utf-8"),
                            headers={"Content-Security-Policy": CSP, "Cache-Control": "no-store",
                                     "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"})

    def remote_file(name: str):
        def serve(request: Request) -> Response:
            if state.is_remote(request.scope):
                pass
            elif state.company is not None and name in PC_FILES:   # 公司模式的本機面板：收音的三個檔（不用通行碼，Host 要對）
                check_origin(request.headers)
            else:   # 電腦面板不載入這些檔案
                raise HTTPException(404)
            try:
                data = (STATIC / name).read_bytes()
            except FileNotFoundError:
                raise HTTPException(404) from None
            return Response(data, media_type="text/javascript", headers=NO_STORE)
        return serve

    for name in REMOTE_FILES:   # 只有這三個檔名，不是整個資料夾
        app.add_api_route(f"/{name}", remote_file(name), methods=["GET"])
    if company is not None:     # 公司模式才有這個網址：家用的路由一個都不多
        app.add_api_route("/pc-capture.js", remote_file("pc-capture.js"), methods=["GET"])

    @app.get("/api/remote/token")
    def remote_token(request: Request) -> JSONResponse:
        """遠端頁面取得遠端的通行碼：只在遠端連接埠，而且一定要帶 X-Remote: 1
        （別的網站要帶自訂標頭得先過 CORS 預檢，這個程式不回應預檢）。電腦的連接埠上沒有這個網址。"""
        if not state.is_remote(request.scope) or state.remote_token is None:
            raise HTTPException(404)
        if request.headers.get("x-remote") != "1":
            raise HTTPException(403, "缺少 X-Remote 標頭")
        return JSONResponse({"token": state.remote_token}, headers=NO_STORE)

    @app.get("/api/meetings", dependencies=[Depends(guard)])
    def meetings() -> JSONResponse:
        return JSONResponse(st.list_meetings())

    @app.get("/api/snapshot", dependencies=[Depends(guard)])
    def snapshot() -> JSONResponse:
        return JSONResponse(state.snapshot())

    @app.post("/api/replay", dependencies=[Depends(guard)])
    def replay(req: ReplayReq) -> dict:
        if not 0 <= req.speed <= 1000:
            raise HTTPException(400, "速度要在 0 到 1000 之間")
        return {"meeting_id": state.start_replay(req.source, req.speed)}

    @app.get("/api/devices", dependencies=[Depends(guard)])
    def devices() -> JSONResponse:
        return JSONResponse(state.devices())

    @app.get("/api/glossaries", dependencies=[Depends(guard)])
    def glossaries() -> JSONResponse:
        return JSONResponse(gl.names())

    @app.post("/api/live/start", dependencies=[Depends(guard)])
    def live_start(req: LiveReq, request: Request) -> dict:
        if req.language not in ("zh", "en"):
            raise HTTPException(400, "語言只能是 zh 或 en")
        if state.company is not None:   # 公司模式：只做逐字稿，只用這個瀏覽器的麥克風
            if "analysis" not in req.model_fields_set:
                req = req.model_copy(update={"analysis": "none"})
            if req.analysis != "none":
                raise HTTPException(403, COMPANY_ANALYSIS)
            if req.sources != ["room"] or req.room is None:
                raise HTTPException(403, COMPANY_SOURCES)
            if req.pins or req.project is not None or req.screen_send or req.glossary is not None:
                raise HTTPException(403, COMPANY_EXTRAS)
        if state.desk is not None:   # 小程式版：只用這台電腦收音；沒寫要不要分析就是不分析（不自動把逐字稿送出去）
            if "analysis" not in req.model_fields_set:
                req = req.model_copy(update={"analysis": "none"})
            if req.room is not None or "room" in req.sources:
                raise HTTPException(400, DESK_NO_ROOM)
            if req.pins or req.project is not None or req.screen_send:
                raise HTTPException(400, DESK_NO_FILES)
            if req.analysis == "company" and state.desk.chat is None:
                raise HTTPException(400, DESK_NO_CHAT)
        if req.glossary is not None and req.glossary not in gl.names():
            raise HTTPException(400, "沒有這份名詞表")
        remote = state.is_remote(request.scope)
        if remote and "analysis" not in req.model_fields_set:   # 遠端沒寫要不要分析：不連網（不自動跨越隱私邊界）
            req = req.model_copy(update={"analysis": "none"})
        if req.room is not None or "room" in req.sources:   # 手機收音：只能單獨選、只能從手機或平板開始
            if req.sources != ["room"]:
                raise HTTPException(400, ROOM_ONLY)
            if req.room is None:
                raise HTTPException(400, "缺少手機收音的設定（room）")
            if not state.can_record(request.scope):
                raise HTTPException(400, ROOM_PC)
            room_mod.stream_key(req.room.stream_id)   # 格式不對：400
            if req.room.codec != 0:
                raise HTTPException(400, "只支援 codec 0（16 kHz 單聲道 PCM）")
        elif not req.sources or any(x not in ("sys", "mic") for x in req.sources):
            raise HTTPException(400, "來源要是 sys、mic 其中之一或兩個")
        if remote:   # 遠端：電腦的收音要 allow_pc_capture；專案只能選建好索引的
            if any(x in ("sys", "mic") for x in req.sources) and not state.remote.allow_pc_capture:
                raise HTTPException(403, REMOTE_CAPTURE)
            if req.project is not None:
                state.remote_project_ok(req.project.path)
        if req.analysis not in (state.cloud_choice, "none"):
            raise HTTPException(400, DESK_BAD_ANALYSIS if state.desk is not None else "分析只能是 claude 或 none")
        return state.start_live(req, remote=remote)

    @app.post("/api/pins/check", dependencies=[Depends(guard)])
    def pins_check(f: PinFile) -> dict:
        """開會前選檔：回傳要送出的全文、估計的 token 數、被換掉的行，讓使用者看過再勾選。"""
        p = prepare_pin(f)
        return {k: p[k] for k in ("name", "text", "lines", "tokens", "redacted")}

    @app.post("/api/project/check", dependencies=[Depends(guard)])
    def project_check(req: ProjectReq, request: Request) -> JSONResponse:
        """開會前指定專案資料夾：建立或更新索引，回傳每輪必送的內容全文、檔案數、排除與換掉的項目。"""
        if state.is_remote(request.scope):   # 遠端只能選電腦上已經加過的資料夾
            state.remote_project_ok(req.path)
        return JSONResponse(state.check_project(req.path))

    @app.get("/api/projects", dependencies=[Depends(guard)])
    def projects() -> JSONResponse:
        return JSONResponse(state.projects())

    @app.post("/api/project/delete", dependencies=[Depends(guard)])
    def project_delete(req: ProjectDel) -> dict:
        return state.delete_project(req.id)

    # 暫停、繼續、停止、★、跳到現在：可以帶 meeting_id（內容或 ?mid=），不是目前那場就回 409
    @app.post("/api/live/skip", dependencies=[Depends(guard)])
    def live_skip(req: CtlReq | None = None, mid: int | None = None) -> dict:
        b = state.live_target(wanted(req, mid))
        return {"skipped": b.runner.asr.skip_to_now()}

    @app.post("/api/live/pause", dependencies=[Depends(guard)])
    def live_pause(req: CtlReq | None = None, mid: int | None = None) -> dict:
        b = state.live_target(wanted(req, mid))
        rs = state.live_room(b)
        if rs is not None:   # 手機收音：轉給手機
            return state.room_forward(b, rs, "pause")
        try:
            t = b.runner.pause()
        except Exception as e:
            raise HTTPException(500, f"暫停失敗：{type(e).__name__}: {e}")
        return {"paused": True, "t": t}   # 已經暫停時 t 是 None

    @app.post("/api/live/resume", dependencies=[Depends(guard)])
    def live_resume(request: Request, req: CtlReq | None = None, mid: int | None = None) -> dict:
        b = state.live_target(wanted(req, mid))
        remote = state.is_remote(request.scope)
        if remote:   # 遠端：會重新打開電腦的收音、恢復視窗擷取的，要 remote.json 的開關
            state.remote_resume_ok(b)
        rs = state.live_room(b)
        if rs is not None:   # 手機收音：轉給手機
            out = state.room_forward(b, rs, "resume")
            if not remote:   # 電腦上按的：手機接著繼續時，電腦的畫面擷取也跟著繼續
                b.runner.resume_screen_by_pc()
            return out
        try:
            got = b.runner.resume()
        except Exception as e:   # 裝置開不起來：維持暫停，使用者可以接好耳機再按一次
            raise HTTPException(500, f"收音裝置開不起來，仍在暫停中：{e}")
        return {"paused": False, "paused_sec": round(got[1] - got[0], 1) if got else None}

    @app.get("/api/screen/windows", dependencies=[Depends(guard)])
    def screen_windows() -> JSONResponse:
        return JSONResponse({"windows": state.screen_windows()}, headers=NO_STORE)

    @app.post("/api/screen/preview", dependencies=[Depends(guard)])
    def screen_preview(req: ScreenPreviewReq) -> JSONResponse:
        return JSONResponse(state.screen_preview(req), headers=NO_STORE)

    @app.get("/api/screen/preview/{preview_id}", dependencies=[Depends(guard)])
    def screen_preview_image(preview_id: str) -> Response:
        pv = state.preview
        if pv is None or not hmac.compare_digest(pv["id"], preview_id):
            raise HTTPException(404, "預覽已經不在了")
        if time.monotonic() - pv["at"] > PREVIEW_SEC:   # 過期的預覽不再給，也不再留在記憶體
            state.preview = None
            raise HTTPException(404, "預覽已經過期，請重新預覽")
        return Response(pv["data"], media_type=pv["media_type"], headers=NO_STORE)

    @app.post("/api/screen/preview/drop", dependencies=[Depends(guard)])
    def screen_preview_drop(req: PreviewDropReq) -> dict:
        pv = state.preview   # 面板關掉對話框、換視窗或改了裁切：那一次的預覽不要了（只丟指定的那一次，不會丟到之後的新預覽）
        if pv is not None and hmac.compare_digest(pv["id"], req.preview_id):
            state.preview = None
        return {"ok": True}

    @app.post("/api/screen/start", dependencies=[Depends(guard)])
    def screen_start(req: ScreenStartReq) -> dict:
        return state.screen_start(req)

    @app.post("/api/screen/stop", dependencies=[Depends(guard)])
    def screen_stop() -> dict:
        return state.screen_stop()

    @app.get("/api/screens/{shot_id}", dependencies=[Depends(guard)])
    def screen_image(shot_id: int) -> Response:
        return state.screen_image(shot_id)

    @app.get("/api/unfinished", dependencies=[Depends(guard)])
    def unfinished() -> JSONResponse:
        return JSONResponse(state.unfinished())

    @app.post("/api/recover", dependencies=[Depends(guard)])
    def recover(req: MeetingReq) -> dict:
        state.start_recover(req.meeting_id)
        return {"ok": True}

    @app.post("/api/discard", dependencies=[Depends(guard)])
    def discard(req: MeetingReq) -> dict:
        state.discard(req.meeting_id)
        return {"ok": True}

    @app.post("/api/stop", dependencies=[Depends(guard)])
    def stop(req: StopReq | None = None, mid: int | None = None) -> dict:
        ev, ctl = state.stop, state.room_ctl   # 先拿停止的開關再看是哪一場：中間換了一場時對不上，不會停到新的那場
        want = wanted(req, mid)
        b = state.built
        if want is not None:   # 停止也用在重播：比對的是目前這一場（即時會議或重播）
            if b is None or b.meeting_id != want:
                raise HTTPException(409, STALE)
        rs = state.live_room(b)
        if rs is not None:   # 手機收音：請手機送完再結束；手機沒有連線要再確認
            if ctl is None or ctl["meeting_id"] != b.meeting_id:
                raise HTTPException(409, STALE)
            return state.stop_room(b, rs, ev, ctl, force=req is not None and req.force)
        ev.set()
        return {"ok": True}

    async def read_body(request: Request, limit: int) -> bytes:
        """讀整個請求內容，超過 limit 就 413：有 Content-Length 的先看它（不讀內容），沒有的讀到超過就停。"""
        too_big = HTTPException(413, f"一次最多送 {limit // 1000} KB")
        size = request.headers.get("content-length")
        if size is not None:
            if not size.isdigit():
                raise HTTPException(400, "Content-Length 不對")
            if int(size) > limit:
                raise too_big
        buf = bytearray()
        try:
            async for chunk in request.stream():
                buf += chunk
                if len(buf) > limit:
                    raise too_big
        except ClientDisconnect:   # 手機上傳到一半斷線（行動網路、手機逾時放棄）：常常發生，不是程式出錯，不印錯誤
            log.info("手機的上傳中途斷線（收到 %d 位元組），等手機重送", len(buf))
            raise HTTPException(400, "上傳中斷") from None
        return bytes(buf)

    @app.post("/api/room/upload")
    async def room_upload(request: Request) -> JSONResponse:
        """手機收音的上傳：只在遠端連接埠。X-Stream 是開始會議時的 stream_id，內容是一串紀錄（room.py 的協定）。
        解析、去重、排進收音佇列在工作執行緒做（不卡事件迴圈）；只排進佇列，不等收音執行緒。
        回應就是確認：durable_seq 以前的都已經寫進硬碟，手機可以刪掉。"""
        started = state.mono()   # 連線狀態看請求開始的時間
        if not state.can_record(request.scope):   # 電腦的連接埠上沒有這個網址（公司模式的本機連接埠有）
            raise HTTPException(404)
        guard(request)
        # 找串流也在工作執行緒：程式重啟過的第一次要掃過每一場的 meta room（開每一個資料庫），不能卡住事件迴圈
        rs, key, mid = await asyncio.to_thread(state.room_stream, request.headers.get("x-stream"))
        body = await read_body(request, room_mod.MAX_BODY)
        return JSONResponse(await asyncio.to_thread(state.room_upload, rs, key, mid, body, started))

    @app.get("/api/room/state")
    def room_state(request: Request) -> JSONResponse:
        """重新整理過的手機頁面用它接回自己的串流：是不是目前那場、T0、現在的位置、確認到哪裡。只在遠端連接埠。"""
        if not state.can_record(request.scope):
            raise HTTPException(404)
        guard(request)
        return JSONResponse(state.room_info(*state.room_stream(request.headers.get("x-stream"))))

    @app.post("/api/room/abandon", dependencies=[Depends(guard)])
    def room_abandon(req: MeetingReq) -> dict:
        """不等手機補傳這場了（清掉 room_pending）。電腦和手機都可以按；之後手機真的送到的照樣收。"""
        return state.room_abandon(req.meeting_id)

    @app.exception_handler(Refused)
    async def refused(request: Request, e: Refused) -> JSONResponse:
        return JSONResponse({"detail": state.text(e.detail), **e.body}, status_code=e.status_code, headers=e.headers)

    @app.exception_handler(room_mod.RoomError)
    async def room_error(request: Request, e: room_mod.RoomError) -> JSONResponse:
        """手機收音的錯誤：429、409 照樣帶 s_now、durable_seq 這些欄位，手機照樣用。"""
        return JSONResponse({"detail": state.text(e.detail), **(e.body or {})}, status_code=e.code)

    if company is not None:   # 公司模式才換掉：家用的錯誤回應一個位元組都不變
        @app.exception_handler(StarletteHTTPException)
        async def company_http_error(request: Request, e: StarletteHTTPException) -> Response:
            """錯誤訊息裡的「手機」「電腦」換成公司版的說法，其他和預設的處理一樣。"""
            if isinstance(e.detail, str):
                e = StarletteHTTPException(e.status_code, company_text(e.detail), headers=e.headers)
            return await http_exception_handler(request, e)

    @app.post("/api/action", dependencies=[Depends(guard)])
    def action(req: ActionReq) -> dict:
        if req.kind not in ("hide_item", "unhide_item"):
            raise HTTPException(400, "不支援的操作")
        if not isinstance(req.payload.get("item_id"), int):
            raise HTTPException(400, "缺少 item_id")
        with state.lock:
            if state.built is None:
                raise HTTPException(409, "目前沒有會議")
            if req.meeting_id is not None and state.built.meeting_id != req.meeting_id:   # 別台裝置已經換了一場
                raise HTTPException(409, STALE)
            payload = {"item_id": req.payload["item_id"]}
            aid = state.built.store.add_action(req.kind, payload, state.built.pipeline.status["meeting_t"])
            mid = state.built.meeting_id
        # 帶著是哪一場：還在看別場的裝置不會藏到自己畫面上同編號的條目
        state.publish({"type": "action", "kind": req.kind, "payload": payload, "meeting_id": mid})
        return {"id": aid}

    @app.post("/api/open", dependencies=[Depends(guard)])
    def open_meeting(req: MeetingReq) -> dict:
        state.open_meeting(req.meeting_id)
        return {"ok": True}

    @app.post("/api/mark", dependencies=[Depends(guard)])
    def mark(req: MarkReq, mid: int | None = None) -> dict:
        return state.add_mark(req.note, wanted(req, mid))

    @app.post("/api/terms/check", dependencies=[Depends(guard)])
    def terms_check(req: TermsReq) -> dict:
        r = check_terms(req.terms, state.hotword_counter)
        return {k: r[k] for k in ("terms", "tokens", "max", "ok", "error")}

    @app.get("/api/key", dependencies=[Depends(guard)])
    def key() -> dict:
        return state.safe_key_status()

    @app.get("/api/meetings/{mid}/summary/estimate", dependencies=[Depends(guard)])
    def summary_estimate(mid: int) -> JSONResponse:
        return JSONResponse(state.summary_estimate(mid), headers=NO_STORE)

    @app.post("/api/meetings/{mid}/summary", status_code=202, dependencies=[Depends(guard)])
    def summary_start(mid: int, req: SummaryReq) -> dict:
        return state.start_summary(mid, req)

    @app.get("/api/meetings/{mid}/export", dependencies=[Depends(guard)])
    def export(mid: int, transcript: int = 1, items: int = 0, part: str = "") -> JSONResponse:
        return JSONResponse(state.export(mid, transcript=bool(transcript), items=bool(items), part=part), headers=NO_STORE)

    @app.post("/api/ask", dependencies=[Depends(guard)])
    def ask(req: AskReq) -> dict:
        text = req.text.strip()
        if not text or len(text) > ask_mod.MAX_QUESTION:
            raise HTTPException(400, f"問題要有內容，最多 {ask_mod.MAX_QUESTION} 個字")
        with state.lock:   # 和結束會議錯開，回答的執行緒開始前資料庫不會被關掉
            b = state.built
            if req.meeting_id is not None and b is not None and b.meeting_id != req.meeting_id:   # 別台裝置已經換了一場
                raise HTTPException(409, STALE)
            if b is None or not isinstance(b.pipeline.asker, ask_mod.Asker) or not b.pipeline.status.get("ask") \
                    or not state.live_running():
                raise HTTPException(409, DESK_ASK_OFF if state.desk is not None else "會議進行中、分析選 Claude 時才能提問")
            q = b.pipeline.asker.ask(text)
        return {"id": q["id"]}

    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        remote = state.is_remote(websocket.scope)   # 遠端：Host、Origin、帳號已經由 RemoteGate 檢查過
        if not remote:
            try:
                check_origin(websocket.headers)
            except HTTPException:
                await websocket.close(code=4403)
                return
        await websocket.accept()
        client = None
        try:  # 瀏覽器的 WebSocket 不能帶自訂標頭，所以通行碼放在第一則訊息
            first = await asyncio.wait_for(websocket.receive_text(), timeout=5)
            if remote:
                ok = same_secret(first, state.remote_token)
            elif state.company is not None:   # 公司模式：有怪字元也只是通行碼不對，不會出錯
                ok = same_secret(first, state.token)
            else:
                ok = hmac.compare_digest(first, state.token)
            if not ok:
                await websocket.close(code=4401)
                return
            # 先加進推送名單（先不送）再組完整畫面：組畫面時推送的訊息排在佇列裡，畫面送出之後接著送，不會漏掉。
            # 畫面裡已經有的會再收到一次，面板依編號更新，重複收到不會出錯
            # 公司模式的本機面板：和遠端面板一樣定時 ping、狀態合併（keepalive），但不算遠端
            client = state.add_client(websocket, remote=remote, keepalive=state.company is not None)
            if remote and state.remote_blocked() is not None:   # 握手之後、加進名單之前 Tailscale 檢查變成擋下
                state.drop_client(client)
                await websocket.close(code=4503)
                return
            snap = await asyncio.to_thread(lambda: json.dumps(state.snapshot(), ensure_ascii=False))
            if client.dead:   # 組畫面的時候佇列就滿了，已經斷開
                return
            await websocket.send_text(snap)
            state.start_client(client)
            while True:
                await websocket.receive_text()  # 面板不會送別的訊息；這裡只是等它斷線
        except (WebSocketDisconnect, WebSocketDisconnected, asyncio.TimeoutError):
            pass
        finally:
            if client is not None:
                state.drop_client(client)

    return app


def bind_port(port: int) -> socket.socket:
    """先佔住連接埠，成功了才印網址。被占用時丟出 OSError。
    不用 uvicorn 自己的 bind：它設了 SO_REUSEADDR，在 Windows 上可能讓兩個程式搶同一個連接埠。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows：獨占，別的程式不能再綁同一個連接埠
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", port))
    except OSError:
        sock.close()
        raise
    return sock


def bind_port6(port: int) -> socket.socket:
    """公司模式也佔住 [::1] 的同一個連接埠：Windows 把 localhost 先解析成 ::1，只佔 127.0.0.1 的話，伺服器上別的帳號
    可以在 [::1] 回應 http://localhost:PORT（和面板同一個來源）。只收 IPv6、獨占。佔不到丟 OSError。"""
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("::1", port))
    except OSError:
        sock.close()
        raise
    return sock


def port_taken(e: OSError) -> bool:
    """綁不到是因為被別的程式占用、或不准用（不是這台機器沒有這種位址）。"""
    return e.errno in (errno.EADDRINUSE, errno.EACCES) or getattr(e, "winerror", None) in (10048, 10013)


def _exit_config(*lines: str) -> None:
    """公司設定有問題：印出來，用 78 結束（和一般的 1 分開）。不佔連接埠、不建立程式、不改用家用的設定。"""
    for line in lines:
        print(line, file=sys.stderr, flush=True)
    sys.exit(server_config.EXIT_CONFIG)


CONFIG_STOP = "程式不會改用家用的設定。請修好這個檔再啟動。"


def main_company(cfg: ServerConfig, args) -> None:
    """公司模式啟動：連接埠、資料夾都看 server.json；通行碼從只有自己能讀的檔讀，不印出來；127.0.0.1 和 ::1 都佔住。"""
    import os

    import uvicorn

    given = [("--port", args.port is not None), ("--data", bool(args.data))]
    remote = [("--remote", args.remote), ("--remote-port", args.remote_port is not None),
              ("--remote-public-port", args.remote_public_port is not None)]
    bad = [f"公司模式不能用 {flag}：請改 {cfg.path} 裡的設定" for flag, on in given if on] + \
          [f"公司模式不開手機／平板連線（{flag}）" for flag, on in remote if on]
    if bad:
        _exit_config(*bad)
    os.environ["MEETING_TOOL_DATA"] = str(cfg.data_dir)   # 和 --data 一樣的做法
    os.environ["HF_HUB_OFFLINE"] = "1"                    # 辨識模型只從本機資料夾載入
    try:
        token = server_config.read_token(cfg)
    except server_config.ConfigError as e:
        _exit_config(f"無法啟動：{e}")

    def busy(e: OSError) -> None:
        print(f"無法啟動：連接埠 {cfg.port} 被別的程式占用（{(e.strerror or str(e)).rstrip('。.')}）。\n"
              f"如果不是你自己開的會議程式，先不要用瀏覽器開面板（那個程式會收到通行碼和聲音），請找 IT。\n"
              f"要換連接埠：改 {cfg.path} 裡的 port（通道的指令也要跟著改）。\n"
              f"查是哪個程式占用：netstat -ano | findstr :{cfg.port}（最後一欄是程式編號）",
              file=sys.stderr, flush=True)
        sys.exit(1)

    try:
        sock = bind_port(cfg.port)
    except OSError as e:
        busy(e)
    sock6 = None
    try:
        sock6 = bind_port6(cfg.port)
    except OSError as e:
        if port_taken(e):   # 別的程式在 [::1] 的同一個連接埠上：瀏覽器開 localhost 會先連到它
            sock.close()
            busy(e)
        print("這台伺服器沒有 IPv6 的本機位址，只聽 127.0.0.1", flush=True)
    socks = [sock] + ([sock6] if sock6 is not None else [])
    try:
        app = create_app(cfg.port, token, company=cfg)
        print(f"公司模式：設定檔 {cfg.path}", flush=True)
        print(f"面板：http://localhost:{cfg.public_port}/（通行碼不顯示；要看請執行 {server_config.CMD} url）", flush=True)
        print(f"只做逐字稿，不會連到公司以外。會議資料：{cfg.data_dir}", flush=True)
        # access_log=False：連線紀錄不印（網址不會帶通行碼，但也不留）
        uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False)).run(sockets=socks)
    except KeyboardInterrupt:   # Ctrl+C：uvicorn 已經正常收尾
        pass
    finally:
        for s in socks:
            s.close()
    print("面板已關閉。", flush=True)


def load_remote(port: int, remote_port: int | None = None, public_port: int | None = None) -> RemoteConfig:
    """--remote：讀 remote.json；--remote-port、--remote-public-port 有給就蓋過設定檔的值。不對就丟 ConfigError。"""
    cfg = remote_mod.load()
    over = {k: v for k, v in (("port", remote_port), ("public_port", public_port)) if v is not None}
    if over:
        try:
            cfg = remote_mod.from_dict({**asdict(cfg), **over})
        except remote_mod.ConfigError as e:
            raise remote_mod.ConfigError(f"--remote-port／--remote-public-port 不對：{e}") from None
    if cfg.port == port:
        raise remote_mod.ConfigError(f"遠端連接埠不能和面板的連接埠一樣（都是 {port}），請用 --remote-port 換一個")
    return cfg


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=None, help="面板的連接埠（預設 8765；公司模式看 server.json，不能用這個）")
    ap.add_argument("--data", help="會議資料放在哪個資料夾（預設是程式旁邊的 data）")
    ap.add_argument("--remote", action="store_true",
                    help=f"也讓手機、平板經過 Tailscale 連進來（先執行一次 {remote_mod.SETUP_CMD}）")
    ap.add_argument("--remote-port", type=int, help="遠端專用的本機連接埠（預設 8766，也就是 remote.json 的 port）")
    ap.add_argument("--remote-public-port", type=int,
                    help="tailscale serve 在 Tailscale 上聽的連接埠（預設 443，也就是 remote.json 的 public_port）")
    ap.add_argument("--company", action="store_true",
                    help="一定要用公司設定檔 server.json 啟動：找不到就不啟動（公司伺服器的啟動指令都加這個）")
    args = ap.parse_args(argv)
    try:   # 公司設定（server.json）：有問題就不啟動，不會改用家用的設定
        company = server_config.current()
    except server_config.ConfigError as e:
        _exit_config(f"無法啟動：{e}", CONFIG_STOP)
    if company is None and args.company:
        _exit_config(f"無法啟動：找不到公司設定檔 {server_config.DEFAULT_PATH}（加了 --company 就一定要有這個檔）", CONFIG_STOP)
    if company is not None:
        main_company(company, args)
        return
    from .desk import config as desk_config
    if desk_config.present():   # 這台電腦設定成公司小程式版：家用的入口不啟動（家用版會連到 Claude）。只看，不建立任何東西
        _exit_config(*(line.format(DEFAULT_DIR=desk_config.DEFAULT_DIR) for line in HOME_REFUSED_DESK_PC))
    if args.port is None:   # 家用：和以前一樣預設 8765（改成 None 只是為了看得出公司模式有沒有給 --port）
        args.port = 8765
    if args.data:
        import os
        os.environ["MEETING_TOOL_DATA"] = str(Path(args.data).resolve())
    cfg = None
    if args.remote:   # 設定檔不對就不啟動：不讓使用者以為手機連得到
        try:
            cfg = load_remote(args.port, args.remote_port, args.remote_public_port)
        except remote_mod.ConfigError as e:
            print(f"無法開啟手機／平板連線：{e}", file=sys.stderr, flush=True)
            sys.exit(1)
    try:
        sock = bind_port(args.port)
    except OSError as e:
        print(f"無法啟動：連接埠 {args.port} 已經被別的程式占用（{(e.strerror or str(e)).rstrip('。.')}）。\n"
              f"可能是面板已經開著：找到那個視窗按 Ctrl+C 關掉，或加上 --port 換一個連接埠。\n"
              f"查是哪個程式占用：netstat -ano | findstr :{args.port}（最後一欄是程式編號）",
              file=sys.stderr, flush=True)
        sys.exit(1)
    rsock = None
    if cfg is not None:   # 遠端連接埠一樣只綁本機、獨占；綁不到就只開電腦面板
        try:
            rsock = bind_port(cfg.port)
        except OSError as e:
            print(f"手機／平板沒有開：連接埠 {cfg.port} 已經被別的程式占用（{(e.strerror or str(e)).rstrip('。.')}）。"
                  f"電腦面板照常啟動。\n"
                  f"查是哪個程式占用：netstat -ano | findstr :{cfg.port}（最後一欄是程式編號），"
                  f"或加上 --remote-port 換一個（tailscale serve 也要改成轉到那個連接埠）",
                  file=sys.stderr, flush=True)
            cfg = None
    app = create_app(args.port, remote=cfg)
    state = app.state.app
    print(f"面板：http://127.0.0.1:{args.port}/#token={state.token}", flush=True)
    print("這個網址含通行碼，只在這台電腦上有效，每次啟動都會換。", flush=True)
    if cfg is not None:   # 遠端的通行碼不印：手機的頁面自己去拿
        print(f"手機／平板：{cfg.public_origin()}/（只接受 Tailscale 帳號 {cfg.owner}）", flush=True)
        state.start_remote_health(out=lambda line: print(line, flush=True))
    try:
        uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock] + ([rsock] if rsock else []))
    except KeyboardInterrupt:   # Ctrl+C：uvicorn 已經正常收尾，之後才把中斷再丟出來，不用印一大段錯誤
        pass
    finally:
        state.health_stop.set()
        for s in (sock, rsock):
            if s is not None:
                s.close()
    print("面板已關閉。", flush=True)


if __name__ == "__main__":
    main()
