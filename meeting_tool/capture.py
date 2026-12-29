"""收音：音訊進來、轉成 16 kHz 單聲道、對齊會議時間、寫暫存音檔。

時間一律用「會議開始後第幾秒」，由呼叫端提供的 now() 決定。真的收音時 now() 跟著牆上時鐘走；
用音檔模擬時可以加速，整條流程看到的時間仍然一致。
"""
from __future__ import annotations

import logging
import os
import threading
import time
import wave
from pathlib import Path
from typing import Callable

import numpy as np

SR = 16000
CHUNK_SAMPLES = 30 * SR   # 暫存音檔每 30 秒一個
LATE = 0.1                # 落後超過這麼多秒就補靜音
EARLY = 0.5               # 超前超過這麼多秒就重設起點
LATE_WINDOW = 1.0         # 落後要持續這麼久才算真的掉了聲音

log = logging.getLogger("meeting_tool.capture")

OnData = Callable[[str, bytes, float], None]   # (來源名稱, int16 交錯的原始資料, 收到時的會議時間)


# ---- 格式轉換 ----
class Resampler:
    """任意取樣率、聲道數的 int16 → 16 kHz 單聲道 int16。"""

    def __init__(self, rate: int, channels: int):
        self.rate, self.channels = rate, channels
        self.r = None
        if not (rate == SR and channels == 1):
            import av
            self.av = av
            self.r = av.AudioResampler(format="s16", layout="mono", rate=SR)

    def __call__(self, data: bytes) -> np.ndarray:
        a = np.frombuffer(data, np.int16)
        ch = self.channels
        if ch > 2:  # 多聲道先自己平均成單聲道
            a = a.reshape(-1, ch).mean(axis=1).astype(np.int16)
            ch = 1
        if self.r is None or (self.rate == SR and ch == 1):
            return a.copy()
        frame = self.av.AudioFrame.from_ndarray(a.reshape(1, -1), format="s16", layout="stereo" if ch == 2 else "mono")
        frame.sample_rate = self.rate
        out = [f.to_ndarray().ravel() for f in self.r.resample(frame)]
        return np.concatenate(out) if out else np.zeros(0, np.int16)


# ---- 時間軸 ----
class StreamClock:
    """一路音訊的時間軸：第 k 個樣本 = 會議時間 k / 16000 + offset。

    每收到一塊音訊就和實際時間比對：
    - 落後超過 0.1 秒：補靜音。但回呼晚到（例如 Python 執行緒被擋住）也會看起來落後，之後會一口氣補送，
      聲音其實沒掉。所以要「最近 1 秒內每一塊都落後超過 0.1 秒」才補，補的長度取其中最少的落後。
      第一塊和裝置重開後的第一塊例外，直接對齊。
    - 超前超過 0.5 秒：重設起點。晚到只會讓數字變大，不會造成超前，所以立即處理。
    - 介於兩者之間：視為抖動。
    """

    def __init__(self, name: str):
        self.name = name
        self.count = 0
        self.offset = 0.0
        self.anchors: list[tuple[int, float]] = [(0, 0.0)]
        self.recent: list[tuple[float, float]] = []   # 最近每一塊的（收到時間, 落後秒數）
        self.fresh = True                              # 下一塊是第一塊（或裝置剛重開）
        self.jump = False                              # 下一塊是暫停後的第一塊
        self.padded_sec = 0.0
        self.pads = 0
        self.resets = 0

    def restart(self, jump: bool = False) -> None:
        """裝置重開：中間沒收到的那段是真的沒有聲音，下一塊直接對齊。
        jump=True（暫停後繼續）：暫停的那一段不補靜音，時間直接跳到下一塊收到的時候。
        還在等暫停後的第一塊時又重開（繼續之後 2 秒沒聲音、看門狗重開裝置），照樣跳過，
        不能蓋掉：不然整段暫停會被補成靜音。"""
        self.fresh = True
        self.recent = []
        self.jump = self.jump or jump

    def place(self, n: int, arrival: float) -> tuple[int, bool]:
        """arrival：這塊最後一個樣本收到時的會議時間。回傳（要先補幾個靜音樣本, 是否重設了起點）。"""
        if self.jump:   # 暫停後的第一塊：從這一塊收到的時間接下去
            self.jump = self.fresh = False
            self.offset = arrival - (self.count + n) / SR
            self.anchors.append((self.count, self.offset))
            self.count += n
            return 0, True
        d = arrival - (self.offset + (self.count + n) / SR)
        pad, reset = 0, False
        if d < -EARLY:
            self.offset += d
            self.anchors.append((self.count, self.offset))
            self.resets += 1
            self.recent = []
            reset = True
            log.warning("%s 超前 %.3f 秒，重設起點（會議時間 %.1f）", self.name, -d, arrival)
        else:
            self.recent.append((arrival, d))
            self.recent = [(t, x) for t, x in self.recent if t > arrival - LATE_WINDOW]
            lowest = min(x for _, x in self.recent)
            spans = arrival - self.recent[0][0] >= LATE_WINDOW * 0.8
            if lowest > LATE and (self.fresh or spans):
                pad = int(round(lowest * SR))
                self.pads += 1
                self.padded_sec += pad / SR
                self.recent = [(t, x - lowest) for t, x in self.recent]
                log.info("%s 落後 %.3f 秒，補靜音（會議時間 %.1f）", self.name, lowest, arrival)
        self.fresh = False
        self.count += pad + n
        return pad, reset

    def time_of(self, k: int) -> float:
        off = 0.0
        for k0, o in self.anchors:
            if k0 > k:
                break
            off = o
        return k / SR + off

    def end_time(self, k: int) -> float:
        """一句話在第 k 個樣本之前結束時的會議時間。看的是它最後一個樣本：剛好停在暫停（或重設起點）
        的位置時，算在前面那一段，不會被算成繼續之後的時間。"""
        return self.time_of(k - 1) + 1 / SR if k > 0 else self.time_of(0)


# ---- 暫存音檔 ----
class ChunkWriter:
    """每路每 30 秒一個原始 PCM 檔（16 kHz 單聲道 int16，沒有檔頭）。每次寫入都送進作業系統，
    程式當掉最多損失還沒收到的聲音。資料庫在開新檔時就先登記，當掉後也找得到最後一個檔。
    一律用 'xb' 開新檔：已經有同名的檔就丟 FileExistsError，絕不覆蓋。

    durable=True（手機收音）：寫入後由呼叫端呼叫 sync()，距離上次滿 sync_sec 秒才真的 fsync；關檔前一定 fsync。
    synced_k 記到哪個樣本（這一路的位置）之前已經真的寫進硬碟；手機收到確認就會刪掉那段錄音，所以只能確認到 synced_k。
    新檔的登記也要先進硬碟（資料庫必須是 synchronous=FULL，提交回來就已經同步），裡面的樣本才算數。
    同步不放在 write() 裡：fsync 失敗時，這一塊照樣交給切句器，時間才不會錯開。
    durable=False（電腦收音）：不 fsync，synced_k 跟著寫入走，和以前一樣。"""

    def __init__(self, store, folder: Path, source: str, clock: StreamClock, *, durable: bool = False,
                 fsync: Callable[[int], None] = os.fsync, sync_sec: float = 1.0,
                 mono: Callable[[], float] = time.monotonic):
        if durable and getattr(store, "synchronous", None) != "FULL":
            raise ValueError("要確認寫進硬碟的暫存音檔，資料庫必須用 synchronous=FULL")
        self.store, self.folder, self.source, self.clock = store, folder, source, clock
        self.durable, self.fsync, self.sync_sec, self.mono = durable, fsync, sync_sec, mono
        self.folder.mkdir(parents=True, exist_ok=True)
        self.n = 0
        self.f = None
        self.cur: dict | None = None
        self.chunks: list[dict] = []   # {id, k0, k1, t_start, closed, skipped}
        self.written_k = 0             # 寫到這一路的第幾個樣本
        self.synced_k = 0              # 這個樣本之前都已經在硬碟上（durable=False 時等於 written_k）
        self.last_sync = float("-inf")

    def write(self, pcm: np.ndarray, k: int) -> None:
        """k：pcm 第一個樣本在這一路的位置。"""
        while len(pcm):
            if self.f is None:
                self._open(k)
            take = min(len(pcm), CHUNK_SAMPLES - (k - self.cur["k0"]))
            self.f.write(pcm[:take].tobytes())
            self.f.flush()
            k += take
            self.written_k = k
            pcm = pcm[take:]
            if k - self.cur["k0"] >= CHUNK_SAMPLES:
                self._close(k)
        if not self.durable:
            self.synced_k = self.written_k

    def sync(self, force: bool = False) -> bool:
        """durable：距離上次 fsync 滿 sync_sec 秒（或 force）而且有還沒同步的資料就 fsync。回傳 synced_k 有沒有前進。"""
        if not self.durable or self.f is None or self.synced_k >= self.written_k:
            return False
        if not force and self.mono() - self.last_sync < self.sync_sec:
            return False
        self.fsync(self.f.fileno())
        self.last_sync = self.mono()
        self.synced_k = self.written_k
        return True

    def roll(self, k: int) -> None:
        """時間軸重設起點時換新檔，同一個檔裡的時間才會是連續的。"""
        if self.f is not None:
            self._close(k)

    def close(self, k: int) -> None:
        if self.f is not None:
            self._close(k)

    def _open(self, k: int) -> None:
        name = f"{self.source}_{self.n:04d}.pcm"
        self.n += 1
        self.f = open(self.folder / name, "xb")   # 絕不覆蓋已經有的錄音
        t = self.clock.time_of(k)
        # 先登記再寫：durable 時資料庫是 FULL，這一行回來登記就已經在硬碟上，之後 fsync 的樣本才算數
        cid = self.store.add_audio_chunk(self.source, f"{self.folder.name}/{name}", t, t)
        self.cur = {"id": cid, "k0": k, "k1": k, "t_start": t, "closed": False, "skipped": False}
        self.chunks.append(self.cur)

    def _close(self, k: int) -> None:
        try:
            if self.durable:   # 關檔前一定同步：換檔之後就不會再碰這個檔
                self.fsync(self.f.fileno())
                self.last_sync = self.mono()
                self.synced_k = self.written_k
        finally:   # 同步失敗也照樣關檔、記下結束的位置（synced_k 不前進），下一塊寫進新檔
            self.f.close()
            self.f = None
            self.cur["k1"] = k
            self.cur["closed"] = True
            self.store.finish_audio_chunk(self.cur["id"], self.cur["t_start"] + (k - self.cur["k0"]) / SR)
            self.cur = None


def read_chunk(path: Path) -> np.ndarray:
    return np.fromfile(path, dtype=np.int16)


# ---- 音源 ----
def find_devices(p) -> tuple[dict | None, dict | None, dict | None]:
    """回傳（預設麥克風, 預設喇叭／耳機, 對應那個喇叭的系統音訊擷取裝置）。"""
    import pyaudiowpatch as pyaudio
    wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
    mic = p.get_device_info_by_index(wasapi["defaultInputDevice"]) if wasapi["defaultInputDevice"] >= 0 else None
    spk = p.get_device_info_by_index(wasapi["defaultOutputDevice"]) if wasapi["defaultOutputDevice"] >= 0 else None
    loop = None
    if spk is not None:
        for d in p.get_loopback_device_info_generator():
            if spk["name"] in d["name"]:
                loop = d
                break
    return mic, spk, loop


def probe_devices() -> dict[str, str | None]:
    """現在能用的收音裝置名稱，沒有就是 None。給面板在開會前決定要不要勾選。"""
    import pyaudiowpatch as pyaudio
    p = pyaudio.PyAudio()
    try:
        mic, spk, loop = find_devices(p)
        return {"mic": mic["name"] if mic else None, "sys": loop["name"] if loop and spk else None}
    finally:
        p.terminate()


class DeviceSet:
    """真的收音裝置：系統音訊（sys）和麥克風（mic），外加對喇叭持續播放靜音。

    播放靜音是為了讓系統音訊在沒聲音時也持續送資料，「2 秒沒資料」才能代表裝置失效。
    裝置失效時整組關掉重開，重開時會重新讀取 Windows 目前的預設裝置。
    """

    watch = True

    def __init__(self, sources: tuple[str, ...] = ("sys", "mic")):
        self.sources = sources
        self.p = None
        self.streams: list = []
        self.formats: dict[str, tuple[int, int]] = {}
        self.names: dict[str, str] = {}
        self.lock = threading.Lock()
        self.done = threading.Event()   # 真的收音不會自己結束

    def open(self, on_data: OnData, now: Callable[[], float]) -> dict[str, tuple[int, int]]:
        import pyaudiowpatch as pyaudio
        with self.lock:
            self.p = pyaudio.PyAudio()
            mic, spk, loop = find_devices(self.p)
            self.formats, self.names = {}, {}
            if "sys" in self.sources:
                if loop is None or spk is None:
                    raise RuntimeError("找不到系統音訊的擷取裝置")
                out_ch = max(1, min(2, int(spk["maxOutputChannels"])))
                out_rate = int(spk["defaultSampleRate"])
                silence = bytes(out_rate // 10 * out_ch * 2)

                def play(in_data, frame_count, time_info, status):
                    return (silence[: frame_count * out_ch * 2], pyaudio.paContinue)

                self.streams.append(self.p.open(format=pyaudio.paInt16, channels=out_ch, rate=out_rate, output=True,
                                                output_device_index=spk["index"], frames_per_buffer=out_rate // 10,
                                                stream_callback=play))
                self._open_input("sys", loop, on_data, now)
            if "mic" in self.sources:
                if mic is None:
                    raise RuntimeError("找不到麥克風（Windows 沒有預設的錄音裝置）")
                self._open_input("mic", mic, on_data, now)
            return dict(self.formats)

    def _open_input(self, name: str, dev: dict, on_data: OnData, now: Callable[[], float]) -> None:
        import pyaudiowpatch as pyaudio
        rate, ch = int(dev["defaultSampleRate"]), max(1, min(2, int(dev["maxInputChannels"])))

        def cb(in_data, frame_count, time_info, status):
            on_data(name, in_data, now())   # 回呼裡只排入佇列，不做任何費時的事
            return (None, pyaudio.paContinue)

        self.streams.append(self.p.open(format=pyaudio.paInt16, channels=ch, rate=rate, input=True,
                                        input_device_index=dev["index"], frames_per_buffer=rate // 10,
                                        stream_callback=cb))
        self.formats[name] = (rate, ch)
        self.names[name] = dev["name"]

    def pause(self) -> None:
        """暫停：整組關掉，麥克風和系統音訊都不收（Windows 的麥克風使用中圖示也會消失）。"""
        self.close()

    def resume(self, on_data: OnData, now: Callable[[], float]) -> dict[str, tuple[int, int]]:
        """繼續：重新開啟，會讀取 Windows 目前的預設裝置。開到一半失敗時把已經開的關掉。"""
        try:
            return self.open(on_data, now)
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        with self.lock:
            for s in self.streams:
                try:
                    s.stop_stream()
                    s.close()
                except Exception:  # 裝置已經不見時關閉也可能出錯
                    log.exception("關閉音訊串流失敗")
            self.streams = []
            if self.p is not None:
                self.p.terminate()
                self.p = None


class FileSet:
    """測試與模擬用：把 16 kHz 單聲道 WAV 當成收音，照會議時間（可加速）每 0.1 秒送一塊。"""

    watch = False

    def __init__(self, files: dict[str, Path], *, start: float = 0.0, limit: float = 0.0):
        self.files, self.start, self.limit = files, start, limit
        self.names = {k: Path(v).name for k, v in files.items()}
        self.sources = tuple(files)
        self.stop_ev = threading.Event()
        self.paused = threading.Event()
        self.done = threading.Event()
        self.threads: list[threading.Thread] = []

    def open(self, on_data: OnData, now: Callable[[], float]) -> dict[str, tuple[int, int]]:
        left = [len(self.files)]
        lock = threading.Lock()

        def run(name: str, path: Path) -> None:
            with wave.open(str(path), "rb") as w:
                assert w.getframerate() == SR and w.getnchannels() == 1 and w.getsampwidth() == 2, "只接受 16 kHz 單聲道"
                w.setpos(int(self.start * SR))
                end = w.getnframes() if not self.limit else min(w.getnframes(), int((self.start + self.limit) * SR))
                pos, block = int(self.start * SR), SR // 10
                t0 = now()
                while pos < end and not self.stop_ev.is_set():
                    if self.paused.is_set():   # 暫停：音檔停在原地，繼續時接著放
                        p0 = now()
                        while self.paused.is_set() and not self.stop_ev.is_set():
                            time.sleep(0.005)
                        t0 += now() - p0
                        continue
                    n = min(block, end - pos)
                    data = w.readframes(n)
                    pos += n
                    target = t0 + (pos - int(self.start * SR)) / SR
                    while (remain := target - now()) > 0 and not self.stop_ev.is_set():
                        time.sleep(min(remain, 0.05) / max(getattr(now, "speed", 1.0), 1.0))
                    on_data(name, data, now())
            with lock:
                left[0] -= 1
                if left[0] == 0:
                    self.done.set()

        for name, path in self.files.items():
            t = threading.Thread(target=run, args=(name, Path(path)), name=f"file-{name}", daemon=True)
            self.threads.append(t)
            t.start()
        return {name: (SR, 1) for name in self.files}

    def pause(self) -> None:
        self.paused.set()

    def resume(self, on_data: OnData, now: Callable[[], float]) -> dict[str, tuple[int, int]]:
        self.paused.clear()
        return {name: (SR, 1) for name in self.files}

    def close(self) -> None:
        self.stop_ev.set()
        for t in self.threads:
            t.join(timeout=5)


class MeetingClock:
    """會議時間：開始後第幾秒。speed 大於 1 時用於加速模擬。"""

    def __init__(self, speed: float = 1.0):
        self.speed = speed
        self.m0 = time.perf_counter()

    def reset(self) -> None:
        """會議時間從現在開始算（開始收音的那一刻）。"""
        self.m0 = time.perf_counter()

    def __call__(self) -> float:
        return (time.perf_counter() - self.m0) * self.speed
