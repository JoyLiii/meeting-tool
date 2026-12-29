"""手機收音的端到端測試用的工具：真的伺服器（uvicorn，兩個 127.0.0.1 的臨時連接埠）、假的 tailscale serve、
真的 recorder.js（node 跑 tests/js/e2e_phone.js，經過真的 HTTP）。

- 時間是虛擬的（VTime）：手機每個請求帶著自己的時鐘（X-E2E-Now，毫秒），Serve 拿它推進伺服器的時間
  （會議時間 VMeetingClock、連線狀態用的 mono）。網路在虛擬時間裡是瞬間的，兩邊的時間軸一致，跑起來不用真的等。
- Serve 照 tailscale serve 的做法：遠端連接埠的請求換上 Host、加上 Tailscale-User-Login、X-Forwarded-For
  （先刪掉連線的人自己帶的同名標頭）；Origin 由手機（像 Safari 一樣）自己帶。
- 不碰真的辨識模型、收音裝置、Claude、tailscale、kernel32：全部注入假的（和 tests/test_room_server.py 一樣）。
- 麥克風的樣本值是自己的位置（1 + i % 32767，永遠不是 0），存下來的聲音可以逐樣本比對：去掉補的零之後要和麥克風給的
  一模一樣（沒有少、沒有重複、沒有亂序），補零只能在 epoch 換的地方。
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path

import httpx
import numpy as np
import pytest
import uvicorn

from meeting_tool import capture
from meeting_tool import room as rm
from meeting_tool import store as st
from meeting_tool.capture import SR
from meeting_tool.server import bind_port, create_app

ROOT = Path(__file__).resolve().parent.parent.parent
DRIVER = ROOT / "tests" / "js" / "e2e_phone.js"
HOST, OWNER = "pc.example.ts.net", "owner@example.com"
ORIGIN = "https://" + HOST
TS_ADDR = b"100.101.102.103"
PERIOD = 32767


def node_or_skip() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("沒有 node：手機收音的端到端測試要裝 Node.js 才跑得了")
    return node


def expected(n: int) -> np.ndarray:
    """麥克風給的前 n 個樣本。"""
    return (1 + np.arange(n) % PERIOD).astype(np.int16)


# ---- 虛擬時間 ----
class VTime:
    """伺服器的時間（秒）。只往前走：手機的請求、測試自己都可以推。"""

    def __init__(self, t: float = 100.0):
        self.t = t
        self.lock = threading.Lock()

    def at_least(self, t: float) -> None:
        with self.lock:
            self.t = max(self.t, t)

    def mono(self) -> float:
        return self.t


class VMeetingClock:
    """會議時間：LiveASR 開始收音時 reset() 歸零。"""

    def __init__(self, vt: VTime):
        self.vt = vt
        self.base = vt.t

    def reset(self) -> None:
        self.base = self.vt.t

    def __call__(self) -> float:
        return self.vt.t - self.base


class Serve:
    """假的 tailscale serve（ASGI 包在 app 外面）：遠端連接埠的請求換上 serve 會加的標頭；也讀 X-E2E-Now 推進時間。
    每個請求的（方法、路徑、狀態碼）記在 log。"""

    def __init__(self, app, vt: VTime, remote_port: int):
        self.app, self.vt, self.remote_port = app, vt, remote_port
        self.log: list[tuple[str, str, int]] = []

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        remote = (scope.get("server") or (None, None))[1] == self.remote_port
        hdrs, origin = [], False
        for k, v in scope["headers"]:
            if k == b"x-e2e-now":
                self.vt.at_least(float(v) / 1000.0)
                continue
            if remote and (k == b"host" or k.startswith(b"tailscale-") or k == b"x-forwarded-for"):
                continue   # serve 先刪掉連線的人自己帶的
            origin = origin or k == b"origin"
            hdrs.append((k, v))
        if remote:
            hdrs += [(b"host", HOST.encode()), (b"tailscale-user-login", OWNER.encode()), (b"x-forwarded-for", TS_ADDR)]
            if scope["type"] == "websocket" and not origin:   # 瀏覽器的 WebSocket 一定帶 Origin
                hdrs.append((b"origin", ORIGIN.encode()))
        scope = dict(scope, headers=hdrs)
        method = scope.get("method", "WS")

        async def logged(msg):
            if msg["type"] == "http.response.start":
                self.log.append((method, scope["path"], msg["status"]))
            await send(msg)

        await self.app(scope, receive, logged)

    def statuses(self, path: str) -> list[int]:
        return [s for _, p, s in self.log if p == path]


class Server:
    """一個真的伺服器：電腦的連接埠和遠端連接埠都是臨時的（只綁 127.0.0.1），uvicorn 在自己的執行緒。"""

    def __init__(self, vt: VTime, opts: dict):
        from test_remote_config import FakeTailscale
        from test_remote_gate import cfg

        self.vt = vt
        self.socks = [bind_port(0), bind_port(0)]
        self.pc_port, self.remote_port = (s.getsockname()[1] for s in self.socks)
        self.app = create_app(self.pc_port, "t0ken", remote=cfg(port=self.remote_port), ts_run=FakeTailscale(), **opts)
        self.state = self.app.state.app
        self.serve = Serve(self.app, vt, self.remote_port)
        self.server = uvicorn.Server(uvicorn.Config(self.serve, log_level="warning", lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": self.socks}, name="e2e-uvicorn",
                                       daemon=True)
        self.thread.start()
        end = time.time() + 20
        while not self.server.started:
            if time.time() > end or not self.thread.is_alive():
                raise RuntimeError("伺服器沒有啟動")
            time.sleep(0.01)
        self.pc = httpx.Client(base_url=f"http://127.0.0.1:{self.pc_port}", headers={"X-Token": "t0ken"},
                               timeout=30, trust_env=False)

    @property
    def remote_base(self) -> str:
        return f"http://127.0.0.1:{self.remote_port}"

    def post(self, path: str, **body) -> httpx.Response:
        """電腦面板按的（電腦的連接埠）。"""
        return self.pc.post(path, json=body)

    def get(self, path: str) -> httpx.Response:
        return self.pc.get(path)

    def stop(self) -> None:
        """正常關掉（lifespan 收尾：進行中的會議照常結束）。"""
        self.pc.close()
        self.server.should_exit = True
        self.thread.join(60)
        for s in self.socks:
            s.close()
        assert not self.thread.is_alive(), "伺服器關不掉"


class Phone:
    """node 跑的手機（tests/js/e2e_phone.js）：一行一個 JSON 指令，等一行回應。"""

    def __init__(self, base: str, timeout: float = 90.0):
        node = node_or_skip()
        self.timeout = timeout
        env = {**os.environ, "E2E_ORIGIN": ORIGIN}   # MT_RECORDER_JS（換成別的 recorder.js）照樣傳下去
        self.p = subprocess.Popen([node, str(DRIVER)], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=env)
        self.out: queue.Queue = queue.Queue()
        self.err: list[str] = []
        threading.Thread(target=self._read, args=(self.p.stdout, self.out.put), daemon=True).start()
        threading.Thread(target=self._read, args=(self.p.stderr, self.err.append), daemon=True).start()
        self.snap: dict = {}
        self("setup", base=base)

    @staticmethod
    def _read(stream, put):
        for line in stream:
            put(line)

    def __call__(self, op: str, **kw) -> dict:
        self.p.stdin.write(json.dumps({"op": op, **kw}, ensure_ascii=False) + "\n")
        self.p.stdin.flush()
        try:
            line = self.out.get(timeout=self.timeout)
        except queue.Empty:
            self.close()
            raise AssertionError(f"手機（node）{self.timeout} 秒沒有回應「{op}」：{''.join(self.err)[-3000:]}")
        r = json.loads(line)
        assert r.get("ok"), f"手機的「{op}」出錯：{r.get('error')}\n{''.join(self.err)[-3000:]}"
        if r.get("snap") is not None:
            self.snap = r["snap"]
        return r

    @property
    def state(self) -> dict:
        return self.snap["state"]

    def until(self, state: str | None = None, *, max_ms: int = 60000, **kw) -> dict:
        r = self("until", state=state, max_ms=max_ms, **kw)
        assert r["met"], f"手機等不到 {state} {kw}：{self.snap}"
        return r

    def log(self) -> dict:
        return self("log")

    def close(self) -> None:
        if self.p.poll() is None:
            try:
                self.p.stdin.write(json.dumps({"op": "exit"}) + "\n")
                self.p.stdin.flush()
                self.p.wait(10)
            except Exception:
                pass
        if self.p.poll() is None:
            self.p.kill()   # 只關這個測試自己開的 node
            self.p.wait(10)


def default_opts(vt: VTime, **kw) -> dict:
    """和 tests/test_room_server.py 一樣的假物件，時間換成虛擬的。"""
    from test_live import FakeRecognizer, no_cloud, seg_factory
    from test_power import FakeKernel32
    from test_remote_gate import KEY, NoWindows

    def refuse(*a, **k):
        raise AssertionError("手機收音的會議不可以開這台電腦的收音裝置")

    return {"recognizer_factory": lambda lang: FakeRecognizer(), "devices_factory": refuse,
            "clock_factory": lambda: VMeetingClock(vt), "live_kw": {"segmenter_factory": seg_factory, "sync_sec": 0.0},
            "cloud_factory": no_cloud, "summarizer_factory": no_cloud, "key_status": lambda: dict(KEY),
            "screen_capture": NoWindows(), "device_probe": lambda: {"mic": None, "sys": None},
            "kernel32": FakeKernel32(), "mono": vt.mono, **kw}


# ---- 會議裡存下來的 ----
def meta(mid: int) -> dict:
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        return s.meta()
    finally:
        s.close()


def table(mid: int, what: str) -> list[dict]:
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        return getattr(s, what)()
    finally:
        s.close()


def room_chunks(mid: int) -> list[tuple[dict, np.ndarray]]:
    """room 這一路的暫存音檔，照登記的順序：[(登記, 樣本)]。"""
    folder = st.meeting_db(mid).parent
    return [(c, capture.read_chunk(folder / c["path"])) for c in table(mid, "audio_chunks") if c["source"] == "room"]


def check_audio(mid: int, phone_log: dict, mic_n: int, *, max_zero: int = SR, lost: tuple[int, int] | None = None) -> dict:
    """存下來的聲音和手機錄的逐樣本比對：
    - 去掉補的零之後 == 麥克風給的全部（沒有少、沒有重複、沒有亂序）。
    - lost=(lo, hi)：手機照實警告過會不見的那一段（IndexedDB 失效時重新整理）：第 lo 到 hi 個樣本之間可以少掉
      結尾的一段（從某個 x >= lo 到 hi），其他一樣不能少、不能多。
    - 補零只在 epoch 換的地方、每段最多 1 秒。
    - 每筆聲音紀錄的第一個樣本放在它的 s（會議時間軸上的位置，T0 = 0）。
    回傳 {zeros: 補零的樣本數, chunks: 檔數, missing: 少掉的樣本數}。"""
    cs = room_chunks(mid)
    assert cs, "沒有存下任何聲音"
    pos, vals = [], []
    for c, a in cs:
        p0 = round(c["t_start"] * SR)
        pos.append(np.arange(p0, p0 + len(a)))
        vals.append(a)
    pos, vals = np.concatenate(pos), np.concatenate(vals)
    nz = vals != 0
    want = expected(mic_n)
    got = vals[nz]
    keep = np.ones(mic_n, bool)   # 麥克風給的樣本裡，存下來的是哪些
    if lost is not None and len(got) < len(want):
        lo, hi = lost
        x = hi - (len(want) - len(got))
        assert lo <= x <= hi, f"少掉的比手機警告的多：少了 {len(want) - len(got)} 個，最多 {hi - lo} 個"
        keep[x:hi] = False
    if len(got) != keep.sum() or not np.array_equal(got, want[keep]):
        w = want[keep]
        k = next((i for i in range(min(len(got), len(w))) if got[i] != w[i]), min(len(got), len(w)))
        raise AssertionError(f"存下的聲音和手機錄的不一樣：存了 {len(got)} 個、錄了 {len(w)} 個，第 {k} 個開始不同")
    audio = [r for r in phone_log["records"] if r["type"] == rm.AUDIO]
    assert sum(r["n"] for r in audio) == mic_n, "手機的聲音紀錄和麥克風給的樣本數不同"
    # 每筆聲音紀錄放在哪裡：存下來的第 k 個非零樣本是麥克風的第 order[k] 個，位置要等於紀錄的 s
    order = np.flatnonzero(keep)
    rank = np.full(mic_n, -1)
    rank[order] = np.arange(len(order))
    where = pos[nz]
    for r in audio:
        if keep[r["idx"]]:
            assert where[rank[r["idx"]]] == r["s"], \
                f"第 {r['seq']} 筆（epoch {r['epoch']}）放在 {where[rank[r['idx']]]}，應該在 {r['s']}"
    assert np.all(np.diff(pos) > 0), "存下的聲音時間軸倒退或重疊"
    # 補零：只在 epoch 換的地方（前後兩個存下的樣本屬於不同的 epoch：重新整理過的頁面另外算），每段最多 1 秒
    epoch_at = np.zeros(mic_n, np.int64)
    for r in audio:
        epoch_at[r["idx"]:r["idx"] + r["n"]] = r["gen"] * 1_000_000 + r["epoch"]
    ep = epoch_at[order]
    zeros = int((~nz).sum())
    if zeros:
        idx_nz = np.cumsum(nz) - 1   # 每個樣本之前（含）有幾個非零的
        z = np.flatnonzero(~nz)
        for run in np.split(z, np.flatnonzero(np.diff(z) > 1) + 1):
            before = int(idx_nz[run[0]])   # 這段零之前最後一個存下的樣本（存下的第幾個）
            if before < 0:   # 會議一開頭：開始會議的回應掉了、重送才接上，epoch 0 從電腦回的位置開始（1 秒內補零）
                assert audio and audio[0]["s"] == len(run) and run[0] == pos[0], "會議開頭的補零和第一筆的位置對不上"
            else:
                assert before < len(ep) - 1 and ep[before] != ep[before + 1], \
                    f"補零出現在 epoch 中間（存下的第 {before + 1} 個樣本前）"
            assert len(run) <= max_zero, f"補零 {len(run)} 個樣本，超過 1 秒"
    return {"zeros": zeros, "chunks": len(cs), "missing": int(mic_n - keep.sum())}


def phone_records(phone_log: dict, type_: int) -> list[dict]:
    return [r for r in phone_log["records"] if r["type"] == type_]


def wait_until(cond, sec: float = 30.0) -> bool:
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False
