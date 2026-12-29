"""推送：每個面板一條有上限的佇列加上自己的送出工作。

一個面板卡住不會拖慢其他面板；佇列滿了就斷開（4408）讓它重連；先加進推送名單再組完整畫面，組畫面時推送的不會漏掉；
遠端面板狀態合併、定時 ping，其他訊息送出前先送合併中的狀態；電腦面板每則照順序送，和以前一樣。
不開真的連接埠：用假的 WebSocket 直接接到 App，或用 TestClient。
"""
import asyncio
import json
import threading
import time

from fastapi.testclient import TestClient

from meeting_tool.server import App, create_app
from test_live import data_dir  # noqa: F401  （會議資料寫到暫存資料夾）


class FakeWS:
    """假的 WebSocket：記下收到的訊息和時間。stuck：送出永遠卡住（手機在很慢的網路上、不讀資料）。"""

    def __init__(self, stuck=False, broken=False):
        self.sent, self.at = [], []
        self.closed = None
        self.stuck, self.broken = stuck, broken
        self.gate = None

    async def send_text(self, data):
        if self.broken:
            raise ConnectionResetError("斷線")
        if self.stuck:
            self.gate = self.gate or asyncio.Event()
            await self.gate.wait()   # 永遠不會被放行
        self.sent.append(json.loads(data))
        self.at.append(time.perf_counter())

    async def close(self, code=1000, reason=None):
        self.closed = code


async def until(cond, sec=5.0):
    end = time.perf_counter() + sec
    while time.perf_counter() < end:
        if cond():
            return True
        await asyncio.sleep(0.005)
    return False


def make_app(**kw) -> App:
    app = App(8765, "t0ken")
    app.loop = asyncio.get_running_loop()
    for k, v in kw.items():
        setattr(app, k, v)
    return app


def connect(app: App, ws, remote=False):
    c = app.add_client(ws, remote=remote)
    app.start_client(c)
    return c


async def publish_all(app: App, msgs):
    """和真的一樣從別的執行緒推送（辨識、分析的工作執行緒）。"""
    await asyncio.to_thread(lambda: [app.publish(m) for m in msgs])


def test_stuck_client_does_not_delay_the_others():
    async def main():
        app = make_app()
        stuck, fast = FakeWS(stuck=True), FakeWS()
        cs, cf = connect(app, stuck), connect(app, fast)
        t0 = time.perf_counter()
        await publish_all(app, [{"type": "segment", "i": i} for i in range(200)])
        assert await until(lambda: len(fast.sent) == 200, 2)
        assert time.perf_counter() - t0 < 2
        assert [m["i"] for m in fast.sent] == list(range(200))          # 照順序、一則不少
        assert stuck.sent == [] and stuck.closed is None and cs in app.clients
        assert cs.queue.qsize() == 199                                    # 第一則卡在送出中，其餘排著
        app.drop_client(cs)
        app.drop_client(cf)
    asyncio.run(main())


def test_full_queue_closes_that_client_with_4408():
    async def main():
        app = make_app(client_queue=5)
        stuck, fast = FakeWS(stuck=True), FakeWS()
        cs, cf = connect(app, stuck), connect(app, fast)
        await publish_all(app, [{"type": "segment", "i": i} for i in range(20)])
        assert await until(lambda: stuck.closed == 4408)
        assert await until(lambda: cs.task.done())
        assert cs not in app.clients and cs.dead and cs.task.cancelled()   # 移出名單、送出工作停掉
        assert await until(lambda: len(fast.sent) == 20)                  # 另一個面板照常收到每一則
        await publish_all(app, [{"type": "segment", "i": 20}])
        assert await until(lambda: len(fast.sent) == 21)
        assert stuck.sent == [] and cf in app.clients and not cf.dead
        app.drop_client(cf)
    asyncio.run(main())


class StuckPeer(FakeWS):
    """對方暫時不讀資料：和 uvicorn 一樣，送訊息、送關閉都要等到可以寫（對方讀得動）才送得出去。"""

    def __init__(self):
        super().__init__()
        self.writable = asyncio.Event()

    async def send_text(self, data):
        await self.writable.wait()
        await super().send_text(data)

    async def close(self, code=1000, reason=None):
        await self.writable.wait()
        self.closed = code


def test_overflow_close_waits_until_the_stuck_panel_can_read_again():
    """佇列滿了斷開時，關閉的訊息等到對方讀得動才送出，不會等一陣子就放棄。
    以前最多等 5 秒就取消：關閉的訊息沒送出，對方恢復之後連線還開著，卻再也收不到任何訊息，電腦面板也不會自己重連。"""
    async def main():
        app = make_app(client_queue=3)
        peer = StuckPeer()
        cl = connect(app, peer)
        await publish_all(app, [{"type": "notice", "i": i} for i in range(10)])
        assert await until(lambda: cl not in app.clients and cl.dead)
        assert len(app._tasks) == 1 and peer.closed is None
        await asyncio.sleep(5.5)                        # 比以前的 5 秒久
        assert len(app._tasks) == 1 and peer.closed is None   # 還在等，沒有放棄
        peer.writable.set()                             # 對方恢復
        assert await until(lambda: peer.closed == 4408)  # 收到關閉碼：面板會自己重連、重新取完整畫面
        assert await until(lambda: not app._tasks)
        assert peer.sent == []                          # 斷開之後佇列裡的不再送
    asyncio.run(main())


def test_send_failure_drops_only_that_client():
    async def main():
        app = make_app()
        broken, ok = FakeWS(broken=True), FakeWS()
        cb, co = connect(app, broken), connect(app, ok)
        await publish_all(app, [{"type": "notice", "message": str(i)} for i in range(3)])
        assert await until(lambda: len(ok.sent) == 3)
        assert await until(lambda: broken.closed == 1011)
        assert cb not in app.clients and co in app.clients
        app.drop_client(co)
    asyncio.run(main())


def test_unserializable_message_does_not_raise_in_the_worker():
    async def main():
        app = make_app()
        ws = FakeWS()
        c = connect(app, ws)
        app.publish({"type": "notice", "message": object()})   # 推送不出去：記錄，不丟給呼叫的執行緒
        app.publish({"type": "notice", "message": "之後"})
        assert await until(lambda: len(ws.sent) == 1)
        assert ws.sent == [{"type": "notice", "message": "之後"}]
        app.drop_client(c)
    asyncio.run(main())


def test_messages_wait_until_the_snapshot_is_sent():
    async def main():
        app = make_app()
        ws = FakeWS()
        c = app.add_client(ws)                                  # 已經在名單上，還沒開始送
        await publish_all(app, [{"type": "segment", "i": 1}])
        await asyncio.sleep(0.05)
        assert ws.sent == [] and c.queue.qsize() == 1
        await ws.send_text(json.dumps({"type": "snapshot"}))   # 連線處理那邊先送完整畫面
        app.start_client(c)
        assert await until(lambda: len(ws.sent) == 2)
        assert [m["type"] for m in ws.sent] == ["snapshot", "segment"]
        app.drop_client(c)
    asyncio.run(main())


def status(n):
    return {"type": "status", "status": {"n": n, "running": True}}


def test_remote_status_is_coalesced_in_order_and_pc_gets_every_one():
    async def main():
        app = make_app(status_sec=0.5, ping_sec=100)
        remote, pc = FakeWS(), FakeWS()
        cr, cp = connect(app, remote, remote=True), connect(app, pc)
        await publish_all(app, [status(n) for n in range(1, 6)])
        assert await until(lambda: any(m["status"]["n"] == 5 for m in remote.sent), 3)
        assert [m["status"]["n"] for m in remote.sent] == [1, 5]     # 第一則馬上送，中間的只留最新的
        assert remote.at[1] - remote.at[0] >= 0.45                    # 最多每 0.5 秒一則
        # 其他訊息送出前先送合併中的狀態：順序和推送的一樣，舊的狀態不會排到完整畫面或會後列後面
        await publish_all(app, [status(6), {"type": "snapshot", "meeting_id": 3}, status(7),
                                {"type": "after", "meeting_id": 3}, status(8), status(9)])
        assert await until(lambda: any(m.get("status", {}).get("n") == 9 for m in remote.sent), 3)
        await asyncio.sleep(0.6)
        got = [m["type"] + (str(m["status"]["n"]) if m["type"] == "status" else "") for m in remote.sent]
        assert got == ["status1", "status5", "status6", "snapshot", "status7", "after", "status9"]
        # 電腦面板：每一則都收到、照順序，沒有 ping
        got = [m["type"] + (str(m["status"]["n"]) if m["type"] == "status" else "") for m in pc.sent]
        assert got == ["status1", "status2", "status3", "status4", "status5", "status6", "snapshot", "status7",
                       "after", "status8", "status9"]
        app.drop_client(cr)
        app.drop_client(cp)
    asyncio.run(main())


def test_remote_gets_pings_and_pc_does_not():
    async def main():
        app = make_app(ping_sec=0.15, status_sec=0.5)
        remote, pc = FakeWS(), FakeWS()
        cr, cp = connect(app, remote, remote=True), connect(app, pc)
        await asyncio.sleep(0.5)
        await publish_all(app, [{"type": "notice", "message": "x"}])
        await asyncio.sleep(0.3)
        types = [m["type"] for m in remote.sent]
        assert types.count("ping") >= 3 and "notice" in types
        assert [m["type"] for m in pc.sent] == ["notice"]
        app.drop_client(cr)
        app.drop_client(cp)
    asyncio.run(main())


def test_is_remote_only_by_port():
    app = App(8765, "t0ken")
    assert not app.is_remote({"server": ("127.0.0.1", 8765)})          # 還沒開遠端
    app.remote_port = 8766
    assert app.is_remote({"server": ("127.0.0.1", 8766)}) and app.is_remote({"server": ["127.0.0.1", 8766]})
    assert not app.is_remote({"server": ("127.0.0.1", 8765)}) and not app.is_remote({})


# ---- 接上真的 /ws（TestClient） ----
WS = {"host": "127.0.0.1:8765"}


def test_message_published_while_the_snapshot_is_built_comes_after_it():
    app = create_app(8765, "t0ken")
    state = app.state.app
    real = state.snapshot

    def slow_snapshot():
        snap = real()
        state.publish({"type": "notice", "message": "組畫面時推送的"})
        end = time.time() + 5   # 等它排進這個面板的佇列（以前這時面板還不在推送名單上，這則就漏掉了）
        while time.time() < end and not any(c.queue.qsize() for c in list(state.clients)):
            time.sleep(0.005)
        return snap
    state.snapshot = slow_snapshot
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        with c.websocket_connect("/ws", headers=WS) as ws:
            ws.send_text("t0ken")
            assert ws.receive_json()["type"] == "snapshot"
            state.publish({"type": "notice", "message": "之後"})
            assert ws.receive_json() == {"type": "notice", "message": "組畫面時推送的"}
            assert ws.receive_json() == {"type": "notice", "message": "之後"}
        assert wait(lambda: not state.clients)                              # 斷線就移出名單


def wait(cond, sec=5.0):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_pc_panel_gets_every_status_in_order_over_ws():
    app = create_app(8765, "t0ken")
    state = app.state.app
    state.status_sec = 100   # 就算設成合併，電腦面板也不合併
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        with c.websocket_connect("/ws", headers=WS) as ws:
            ws.send_text("t0ken")
            assert ws.receive_json()["type"] == "snapshot"
            t = threading.Thread(target=lambda: [state.publish(status(n)) for n in range(50)])
            t.start()
            t.join()
            assert [ws.receive_json()["status"]["n"] for _ in range(50)] == list(range(50))
            (cl,) = state.clients
            assert cl.remote is False


def test_remote_port_panel_is_remote_and_gets_pings():
    from meeting_tool.remote import RemoteConfig
    app = create_app(8765, "t0ken", remote=RemoteConfig(host="pc.example.ts.net", owner="owner@example.com", port=8766))
    state = app.state.app
    state.ping_sec = 0.1
    remote_ws = {"host": "pc.example.ts.net", "origin": "https://pc.example.ts.net",
                 "tailscale-user-login": "owner@example.com", "x-forwarded-for": "100.101.102.103"}
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        # 從遠端連接埠進來：遠端的標頭和遠端自己的通行碼（RemoteGate 見 test_remote_gate.py）
        with c.websocket_connect("ws://127.0.0.1:8766/ws", headers=remote_ws) as ws:
            ws.send_text(state.remote_token)
            assert ws.receive_json()["type"] == "snapshot"
            assert ws.receive_json() == {"type": "ping"}
            (cl,) = state.clients
            assert cl.remote is True
        with c.websocket_connect("/ws", headers=WS) as ws:   # 電腦的連接埠：不是遠端
            ws.send_text("t0ken")
            assert ws.receive_json()["type"] == "snapshot"
            assert wait(lambda: len(state.clients) == 1)
            (cl,) = state.clients
            assert cl.remote is False
