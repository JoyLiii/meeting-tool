"""開會時讓電腦不睡（power.py）：用假的 kernel32，不呼叫真的 SetThreadExecutionState。"""
import threading

import pytest

from meeting_tool import power
from meeting_tool.power import ES_CONTINUOUS, ES_SYSTEM_REQUIRED, KeepAwake, keep_awake

ON = ES_CONTINUOUS | ES_SYSTEM_REQUIRED


@pytest.fixture(autouse=True)
def no_real_kernel32(monkeypatch):
    def refuse():
        raise AssertionError("測試不可以呼叫真的 kernel32")
    monkeypatch.setattr(power, "_load_kernel32", refuse)
    yield
    assert not power._active   # 每個測試結束時都清乾淨了


class FakeKernel32:
    def __init__(self, result=1):
        self.calls = []   # （旗標, 呼叫的執行緒）
        self.result = result

    def SetThreadExecutionState(self, flags):   # noqa: N802（照 Windows 的名字）
        self.calls.append((flags, threading.get_ident()))
        return self.result


def flags(k):
    return [f for f, _ in k.calls]


def test_flags():
    assert ES_CONTINUOUS == 0x80000000 and ES_SYSTEM_REQUIRED == 0x1
    assert ON & 0x2 == 0   # 不要求螢幕常亮（ES_DISPLAY_REQUIRED）


def test_on_then_cleared_on_the_same_thread():
    k = FakeKernel32()
    with keep_awake(k) as ka:
        assert flags(k) == [ON] and ka.active and ka.thread == threading.get_ident()
    assert flags(k) == [ON, ES_CONTINUOUS]
    assert {t for _, t in k.calls} == {threading.get_ident()}
    assert ka.thread is None and not ka.active


def test_cleared_when_the_meeting_fails():
    k = FakeKernel32()
    with pytest.raises(ValueError, match="會議出錯"):
        with keep_awake(k):
            raise ValueError("會議出錯")
    assert flags(k) == [ON, ES_CONTINUOUS]


def test_runs_on_the_meeting_worker_thread():
    k = FakeKernel32()
    seen = {}

    def worker():
        seen["id"] = threading.get_ident()
        with KeepAwake(k):
            pass

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert k.calls == [(ON, seen["id"]), (ES_CONTINUOUS, seen["id"])]


def test_stop_on_another_thread_is_refused():
    k = FakeKernel32()
    ka = KeepAwake(k)
    assert ka.start() is True
    errors = []

    def other():
        try:
            ka.stop()
        except RuntimeError as e:
            errors.append(str(e))

    t = threading.Thread(target=other)
    t.start()
    t.join()
    assert len(errors) == 1 and "開始的那條執行緒" in errors[0]
    assert flags(k) == [ON] and ka.thread == threading.get_ident()   # 沒有清錯執行緒，狀態也還在
    ka.stop()
    assert flags(k) == [ON, ES_CONTINUOUS]


def test_one_per_thread_and_stop_is_idempotent():
    k = FakeKernel32()
    a = KeepAwake(k)
    a.start()
    with pytest.raises(RuntimeError, match="已經開始"):
        a.start()
    with pytest.raises(RuntimeError, match="這條執行緒已經有一個"):
        KeepAwake(k).start()
    a.stop()
    a.stop()
    KeepAwake(k).stop()                        # 沒開始過：什麼都不做
    assert flags(k) == [ON, ES_CONTINUOUS]
    with KeepAwake(k):                         # 結束之後可以再開
        pass
    assert flags(k) == [ON, ES_CONTINUOUS, ON, ES_CONTINUOUS]


def test_windows_refuses_or_raises_the_meeting_goes_on():
    k = FakeKernel32(result=0)
    with KeepAwake(k) as ka:
        assert ka.active is False
    assert flags(k) == [ON, ES_CONTINUOUS]

    class Broken:
        def SetThreadExecutionState(self, flags):   # noqa: N802
            raise OSError("拒絕存取")
    with KeepAwake(Broken()) as ka:            # 開始和結束都不丟例外
        assert ka.active is False


def test_no_op_off_windows(monkeypatch):
    monkeypatch.setattr(power, "_is_windows", lambda: False)
    ka = KeepAwake()
    assert ka.start() is False and ka.thread == threading.get_ident()
    with pytest.raises(RuntimeError, match="這條執行緒已經有一個"):   # 一樣檢查用法
        KeepAwake().start()
    ka.stop()
