"""公司版從頭到尾：真的瀏覽器（headless 的 Edge 或 Chrome、假的麥克風）開真的頁面，連到真的伺服器。

- 伺服器：uvicorn 在 127.0.0.1 的臨時連接埠，create_app(company=…)；辨識是假的（FakeRecognizer、用音量判斷說話）、
  kernel32 是假的；設定用 from_dict（不查 Windows 權限）。不碰真的辨識模型、Claude、認證管理員、真的麥克風。
- 通道：一個很小的 TCP 轉送（Tunnel，另一個臨時連接埠）站在瀏覽器和伺服器中間，扮演 SSH 通道；設定的 tunnel_port 就是它。
  網頁、上傳、WebSocket 全部經過它，所以「Host／來源是通道的連接埠」這條規則是真的瀏覽器在驗。
  控制用的連接埠：POST /down 關掉通道（不再接新的連線、現有的全部切斷），POST /up 在同一個連接埠再開。
- 瀏覽器：tests/js/e2e_browser.js 用 DevTools 協定操作（貼通行碼 → 試麥克風 → 開始 → 逐字稿 → 暫停 → 繼續 →
  通道斷約 12 秒再接回 → 停止）。假麥克風播的是這裡寫的 WAV：一段雜訊、一段安靜，2 秒一輪。
- 之後在伺服器這邊查：會議有結束時間、逐字稿至少一行（room）、存下的聲音長度和錄的時間差不到 2 秒、沒有中斷那一行、
  存下的聲音「一段雜訊、一段安靜」的週期還是 2 秒（取樣率轉錯的話會差 8%）、匯出寫的是「瀏覽器收音」。
- 第二個測試把頁面的 AudioContext 固定成 44100 Hz（有些電腦的 AudioContext 是 44100 Hz），聲音檔也是 44100 Hz，流程短一點（不斷通道）。

沒有 node、沒有瀏覽器就跳過。只用臨時連接埠；瀏覽器、node 都是這個測試自己開的，結束時照程式編號關掉。
"""
import http.server
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import wave
from pathlib import Path

import httpx
import numpy as np
import pytest
import uvicorn

from helpers.company import TOKEN, make_cfg
from helpers.e2e import meta, room_chunks, table, wait_until
from meeting_tool import server_config as sc
from meeting_tool import store as st
from meeting_tool.capture import SR
from meeting_tool.server import bind_port, create_app
from test_live import FakeRecognizer, data_dir, seg_factory  # noqa: F401  （每個測試自己的資料夾）
from test_power import FakeKernel32

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "meeting_tool" / "static"
DRIVER = ROOT / "tests" / "js" / "e2e_browser.js"
ON_SEC, OFF_SEC = 1.1, 0.9     # 假麥克風：雜訊 1.1 秒、安靜 0.9 秒，一直重複
PERIOD = ON_SEC + OFF_SEC
# 頁面在公司模式可以用的網址；/api/key、/api/devices、/api/glossaries、畫面、專案、釘選、提問、重播、
# 摘要這些不可以打。這個流程裡多打了別的、或有請求被擋下來都算錯
PAGE_PATHS = {"/", "/ws", "/recorder.js", "/pc-capture.js", "/rec-worklet.js", "/api/meetings", "/api/unfinished",
              "/api/snapshot", "/api/live/start", "/api/room/upload", "/api/room/state"}
MUST_PATHS = {"/", "/ws", "/recorder.js", "/pc-capture.js", "/rec-worklet.js", "/api/meetings", "/api/unfinished",
              "/api/live/start", "/api/room/upload"}

pytestmark = pytest.mark.skipif(not (STATIC / "pc-capture.js").exists(), reason="還沒有 pc-capture.js")


def write_mic_wav(path: Path, rate: int, loops: int = 5) -> None:
    """假麥克風播的檔：單聲道、16 位元。雜訊先在 16 kHz 做好再內插到 rate（頻率都在 8 kHz 以下，轉回 16 kHz 音量不會掉）。"""
    rng = np.random.default_rng(7)
    one = np.concatenate([rng.normal(0, 0.002, int(OFF_SEC * SR)), rng.normal(0, 0.3, int(ON_SEC * SR))])
    low = np.clip(np.tile(one, loops), -1, 1)
    n = int(round(len(low) * rate / SR))
    audio = np.interp(np.arange(n) * (SR / rate), np.arange(len(low)), low)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((audio * 32767).astype(np.int16).tobytes())


class Tunnel:
    """扮演 SSH 通道的 TCP 轉送：127.0.0.1 的臨時連接埠 → 伺服器的連接埠。down() 之後連不上，up() 在同一個連接埠再開。"""

    def __init__(self, target_port: int):
        self.target = ("127.0.0.1", target_port)
        self.lock = threading.Lock()
        self.conns: set[socket.socket] = set()
        self.listener: socket.socket | None = None
        self.port = 0
        self.accepted = 0
        self.up()

    def up(self) -> None:
        with self.lock:
            if self.listener is not None:
                return
        end = time.time() + 5
        while True:   # 剛關掉的連接埠馬上再綁：綁不到就再試，最多 5 秒
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.bind(("127.0.0.1", self.port))
                break
            except OSError:
                s.close()
                if time.time() > end:
                    raise
                time.sleep(0.1)
        s.listen(64)
        self.port = s.getsockname()[1]
        with self.lock:
            self.listener = s
        threading.Thread(target=self._accept, args=(s,), name="e2e-tunnel", daemon=True).start()

    def down(self) -> None:
        with self.lock:
            ls, self.listener = self.listener, None
            conns, self.conns = list(self.conns), set()
        if ls is not None:
            ls.close()
        for s in conns:
            self._close(s)

    @staticmethod
    def _close(s: socket.socket) -> None:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        s.close()

    def _accept(self, ls: socket.socket) -> None:
        while True:
            try:
                c, _ = ls.accept()
            except OSError:
                return   # 關掉了
            try:
                u = socket.create_connection(self.target, timeout=5)
            except OSError:
                c.close()
                continue
            u.settimeout(None)
            with self.lock:
                if self.listener is not ls:   # 剛好在關的時候接到的
                    c.close()
                    u.close()
                    continue
                self.conns |= {c, u}
                self.accepted += 1
            threading.Thread(target=self._pipe, args=(c, u), daemon=True).start()
            threading.Thread(target=self._pipe, args=(u, c), daemon=True).start()

    def _pipe(self, a: socket.socket, b: socket.socket) -> None:
        try:
            while True:
                d = a.recv(65536)
                if not d:
                    break
                b.sendall(d)
        except OSError:
            pass
        finally:
            with self.lock:
                self.conns -= {a, b}
            self._close(a)
            self._close(b)


class Control:
    """通道的開關（瀏覽器那邊的測試程式用）：POST /down、POST /up，做完才回應。"""

    def __init__(self, tunnel: Tunnel):
        calls = self.calls = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                op = {"/down": tunnel.down, "/up": tunnel.up}.get(self.path)
                if op is None:
                    self.send_error(404)
                    return
                op()
                calls.append((self.path, time.time()))
                body = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, name="e2e-tunnel-ctl", daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class Logged:
    """包在 app 外面：記下每個請求的（方法、路徑、狀態碼）；WebSocket 記 ("WS", 路徑, 0)。"""

    def __init__(self, app):
        self.app = app
        self.log: list[tuple[str, str, int]] = []
        self.hosts: set[str] = set()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        self.hosts.add(dict(scope["headers"]).get(b"host", b"").decode())
        if scope["type"] == "websocket":
            self.log.append(("WS", scope["path"], 0))
            await self.app(scope, receive, send)
            return

        async def logged(msg):
            if msg["type"] == "http.response.start":
                self.log.append((scope["method"], scope["path"], msg["status"]))
            await send(msg)

        await self.app(scope, receive, logged)


class Company:
    """真的公司模式伺服器（臨時連接埠）＋通道＋通道的開關。"""

    def __init__(self, tmp_path: Path):
        self.sock = bind_port(0)
        self.port = self.sock.getsockname()[1]
        self.tunnel = Tunnel(self.port)
        self.ctl = Control(self.tunnel)
        # 瀏覽器的回音消除、降噪、自動音量都關掉：假的語音偵測只看音量（0.05），中間不能有東西改音量
        self.cfg = make_cfg(tmp_path, self.port, tunnel_port=self.tunnel.port,
                            recorder={"echo_cancellation": False, "noise_suppression": False, "auto_gain": False})
        self.app = create_app(self.port, TOKEN, company=self.cfg, recognizer_factory=lambda lang: FakeRecognizer(),
                              hotword_counter=len, live_kw={"segmenter_factory": seg_factory, "sync_sec": 0.0},
                              kernel32=FakeKernel32())
        self.state = self.app.state.app
        self.logged = Logged(self.app)
        self.server = uvicorn.Server(uvicorn.Config(self.logged, log_level="warning", access_log=False, lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.sock]}, name="e2e-company",
                                       daemon=True)
        self.thread.start()
        end = time.time() + 20
        while not self.server.started:
            if time.time() > end or not self.thread.is_alive():
                raise RuntimeError("伺服器沒有啟動")
            time.sleep(0.01)
        self.base = f"http://127.0.0.1:{self.tunnel.port}"   # 瀏覽器開的網址：經過通道
        self.http = httpx.Client(base_url=self.base, headers={"X-Token": TOKEN}, timeout=30, trust_env=False)

    def close(self) -> None:
        self.http.close()
        self.ctl.close()
        self.server.should_exit = True
        self.thread.join(60)
        self.tunnel.down()
        self.sock.close()
        assert not self.thread.is_alive(), "伺服器關不掉"


@pytest.fixture
def company(tmp_path):
    c = Company(tmp_path)
    yield c
    c.close()


def run_browser(company: Company, tmp_path: Path, wav: Path, *, tunnel: bool, ctx_rate: int | None = None,
                wrong_token: str | None = None) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("沒有 node：公司版的端到端測試要裝 Node.js 才跑得了")
    profile = tmp_path / "browser-profile"
    profile.mkdir()
    cmd = [node, str(DRIVER), "--base", company.base, "--token", TOKEN, "--wav", str(wav), "--profile", str(profile)]
    if tunnel:
        cmd += ["--tunnel-ctl", f"http://127.0.0.1:{company.ctl.port}"]
    if ctx_rate:
        cmd += ["--ctx-rate", str(ctx_rate)]
    if wrong_token:
        cmd += ["--wrong-token", wrong_token]
    p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                         errors="replace")
    try:
        out, err = p.communicate(timeout=270)
    except subprocess.TimeoutExpired:
        # 只關這個測試自己開的 node 和它開的瀏覽器（照程式編號，連同子程式）
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
        else:
            p.kill()
        out, err = p.communicate(timeout=30)
        raise AssertionError(f"瀏覽器那邊 270 秒沒有跑完：\n{err[-4000:]}") from None
    lines = [x for x in out.splitlines() if x.strip()]
    assert lines, f"瀏覽器那邊沒有回報（結束碼 {p.returncode}）：\n{err[-4000:]}"
    r = json.loads(lines[-1])
    if r.get("skipped"):
        pytest.skip("沒有 Chrome 或 Edge：公司版的端到端測試要有其中一個才跑得了")
    assert r.get("ok"), f"瀏覽器那邊失敗：{r.get('error')}\n{json.dumps(r, ensure_ascii=False)[:3000]}\n{err[-3000:]}"
    assert p.returncode == 0 and r["browser_exited"], "瀏覽器要由測試程式自己關掉"
    return r


def stored_audio(mid: int) -> np.ndarray:
    return np.concatenate([a for _, a in room_chunks(mid)]).astype(np.float32) / 32768.0


def noise_period(audio: np.ndarray) -> tuple[float, int]:
    """存下的聲音裡，雜訊每隔幾秒開始一次（中位數）、一共幾次。"""
    win = SR // 50   # 20 毫秒
    n = len(audio) // win
    loud = np.sqrt((audio[:n * win].reshape(n, win) ** 2).mean(axis=1)) > 0.05
    k = 5            # 前後各 0.1 秒多數決：邊緣的一兩格不算
    smooth = np.convolve(loud.astype(np.float32), np.ones(2 * k + 1) / (2 * k + 1), mode="same") > 0.5
    rise = np.flatnonzero(~smooth[:-1] & smooth[1:])
    gaps = np.diff(rise) * (win / SR)
    return (float(np.median(gaps)) if len(gaps) else 0.0), len(rise)


def check_meeting(company: Company, r: dict, *, min_sec: float) -> dict:
    """伺服器這邊：這場會議存下來的東西。"""
    mid = r["meeting_id"]
    th = company.state.thread
    assert th is not None and wait_until(lambda: not th.is_alive(), 60), "頁面送了「結束」，會議要自己結束"
    m = meta(mid)
    assert "ended_at" in m and m["site"] == "company" and m["llm"] == "none" and "dest" not in m
    room = json.loads(m["room"])
    assert room["recorder"] == "browser" and room["started_remote"] is False
    segs = table(mid, "segments")
    finals = [s for s in segs if s["kind"] == "final"]
    assert finals and all(s["source"] == "room" and s["text"].startswith("聲音 ") for s in finals), segs[:5]
    assert not [s for s in segs if s.get("cut_reason") == "gap" or "收音中斷" in s["text"]], "不該有收音中斷的那一行"
    assert [s["cut_reason"] for s in segs if s["kind"] == "pause"] == ["paused"], "暫停過一次：逐字稿要有一行暫停"
    acts = [(a["kind"]) for a in table(mid, "actions") if a["kind"] in ("pause", "resume")]
    assert acts == ["pause", "resume"]
    audio = stored_audio(mid)
    sec = len(audio) / SR
    assert sec >= min_sec, f"只存了 {sec:.1f} 秒"
    assert abs(sec - r["rec_ms"] / 1000) < 2.0, f"存了 {sec:.2f} 秒，瀏覽器錄了大約 {r['rec_ms'] / 1000:.2f} 秒"
    period, rises = noise_period(audio)
    assert rises >= 4 and abs(period - PERIOD) < 0.03 * PERIOD, \
        f"存下的聲音每 {period:.3f} 秒一段雜訊（{rises} 段），假麥克風給的是每 {PERIOD} 秒一段：取樣率轉錯了？"
    ex = company.http.get(f"/api/meetings/{mid}/export", params={"transcript": 1, "items": 0})
    assert ex.status_code == 200, ex.text
    body = ex.json()
    assert set(body) == {"name", "text"} and "瀏覽器收音" in body["text"] and "手機" not in body["text"]
    assert "開會時只送到公司的伺服器（在伺服器上辨識，沒有分析，沒有送到公司以外）" in body["text"]
    return {"sec": sec, "period": period, "rises": rises, "finals": len(finals)}


def check_page(company: Company, r: dict, hits: list, *, wrong_token: bool = False, down_sec: float = 0.0) -> None:
    """瀏覽器回報的、伺服器看到的請求、測試的圍欄。"""
    flags = r["flags"]
    assert flags["company"] == "1" and flags["record"] == "1" and flags["remote"] is None
    assert json.loads(flags["rec_cfg"]) == {k: company.cfg.recorder[k] for k in sc.REC_KEYS}
    assert r["connected_before_token"] is False and r["no_reload"] is True
    assert r["token_store"] == {"session": True, "local": None}, "沒勾「記住」：通行碼只放這個分頁"
    assert r["status_live"] == {"llm": "none", "sends_data": False, "devices": {"room": "瀏覽器收音"}, "remote_state": "live"}
    assert r["paused_text"].startswith("已暫停（從 ") and "繼續收音" in r["paused_text"]
    assert r["bad_words"] == [], r["bad_words"]
    assert r["page_errors"] == [] and r["error_text"] == ""
    assert r["dialogs"] and r["dialogs"][-1][0] == "confirm" and r["dialogs"][-1][1].startswith("結束這場會議？")
    assert r["final_state"]["state"] == "ended" and r["final_state"]["unsent_sec"] == 0
    assert r["rec_line"].startswith("已結束，錄音都送到伺服器了")
    assert "只做逐字稿" in r["after"] and f"#{r['meeting_id']}" in r["after"]
    for want in ("recording", "paused", "ending", "ended"):
        assert want in r["states"], r["states"]
    assert "needs_tap" not in r["states"] and "interrupted" not in r["states"], r["states"]
    # 伺服器的推送：沒事也每秒一則 ping（ws_ping_sec），同一條連線上兩則訊息不會隔超過 2.5 秒
    span = (r["steps"][-1][1] - next(t for name, t in r["steps"] if name == "連上伺服器")) / 1000 - down_sec
    assert r["ws"]["pings"] >= 0.6 * span and r["ws"]["max_gap_ms"] <= 2500, (r["ws"], span)
    # 伺服器看到的：全部經過通道（Host 是通道的連接埠），只打公司模式允許的那幾個網址，沒有一個被擋
    assert company.logged.hosts == {f"127.0.0.1:{company.tunnel.port}"}, company.logged.hosts
    log = company.logged.log
    paths = {p for _, p, _ in log}
    assert paths <= PAGE_PATHS and MUST_PATHS <= paths, paths
    bad = [x for x in log if x[2] >= 400]
    if wrong_token:   # 先貼了不對的通行碼：讀清單的兩個請求 401，其他一樣不能有被擋的
        assert sorted(bad) == [("GET", "/api/meetings", 401), ("GET", "/api/unfinished", 401)], bad
    else:
        assert not bad, bad
    # 圍欄沒被碰到：沒有走到真的東西，行程還是「沒有公司設定檔」，專案資料夾裡沒有多出設定檔
    assert hits == [] and sc.current() is None and not sc.DEFAULT_PATH.exists()
    assert not (ROOT / "server.json").exists()
    assert str(st.data_root()).startswith(str(company.cfg.path.parent.parent)), "會議資料要在測試自己的暫存資料夾"


def test_browser_records_through_a_tunnel_that_drops(company, tmp_path, no_real_side_effects):
    """48 kHz 的聲音檔、瀏覽器預設的取樣率：整個流程，中間通道斷約 12 秒。"""
    wav = tmp_path / "mic.wav"
    write_mic_wav(wav, 48000)
    r = run_browser(company, tmp_path, wav, tunnel=True)
    print("瀏覽器回報：", json.dumps({k: r[k] for k in ("browser", "ua", "sample_rate", "ctx_rate_forced", "states", "unsent_max",
                                                    "tunnel", "down", "level_db", "mics", "rec_ms", "steps", "token_typed",
                                                    "ws", "net_errors")}, ensure_ascii=False))
    check_page(company, r, no_real_side_effects, down_sec=(r["tunnel"]["down_ms"] + r["tunnel"]["reconnect_ms"]) / 1000)
    assert r["ws"]["sockets"] >= 3, "通道斷著的時候要一直重試，接回之後連上"
    # 通道斷著的時候：收音沒停、錄音留在瀏覽器（超過 5 秒），接回之後自己連上、補傳完
    assert [p for p, _ in company.ctl.calls] == ["/down", "/up"]
    assert 11.0 <= r["tunnel"]["down_ms"] / 1000 <= 20.0
    assert r["down"]["state"] == "recording" and r["down"]["link"] in ("slow", "down") and r["down"]["unsent"] > 5
    assert r["unsent_max"] >= 10 and r["tunnel"]["unsent_at_up"] >= 10, "斷了 12 秒，留在瀏覽器的應該有 10 秒以上"
    assert r["link_err_text"].startswith("和伺服器的連線中斷，正在重連…收音沒有停")
    assert len([1 for m, p, _ in company.logged.log if p == "/ws"]) >= 2, "通道接回之後要重新連 WebSocket"
    assert len([1 for m, p, _ in company.logged.log if p == "/"]) == 1, "頁面只載入一次（沒有重新整理）"
    info = check_meeting(company, r, min_sec=20.0)
    print("伺服器存下的：", info)


def test_browser_records_at_44100(company, tmp_path, no_real_side_effects):
    """有些電腦的 AudioContext 是 44100 Hz：頁面的 AudioContext 固定成 44100、聲音檔也是 44100，存下來的還是對的。
    順便：一開始先貼一組不對的通行碼。"""
    wav = tmp_path / "mic44.wav"
    write_mic_wav(wav, 44100)
    wrong = "wrong-" + TOKEN[::-1]
    r = run_browser(company, tmp_path, wav, tunnel=False, ctx_rate=44100, wrong_token=wrong)
    print("瀏覽器回報：", json.dumps({k: r[k] for k in ("browser", "ua", "sample_rate", "ctx_rate_forced", "states", "unsent_max",
                                                    "level_db", "mics", "rec_ms", "steps", "ws", "wrong_token")}, ensure_ascii=False))
    assert r["sample_rate"] and set(r["sample_rate"]) == {44100}, r["sample_rate"]
    # 先貼不對的通行碼：真的伺服器關掉連線（4401），頁面再問一次、沒有連上、通行碼沒有留在瀏覽器裡
    assert r["wrong_token"] == {"msg": "通行碼不對（可能換過了），請貼上新的通行碼", "connected": False, "socket": False,
                                "session": None, "local": None, "error": ""}, r["wrong_token"]
    check_page(company, r, no_real_side_effects, wrong_token=True)
    assert company.ctl.calls == []
    info = check_meeting(company, r, min_sec=8.0)
    print("伺服器存下的：", info)
