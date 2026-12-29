"""即時會議：收音 → 對齊時間 → 暫存音檔 → 切句 → 辨識 → 定稿 → 管線。

執行緒：
- 音訊回呼（PortAudio 或模擬音檔）：只把原始資料排入佇列。
- capture：轉格式、對齊時間、寫暫存音檔、切句，把句子交給辨識執行緒；順便看裝置有沒有斷。
- asr：一句一句辨識，結果交給管線存檔與推送。
- rounds：每 30 秒一輪分析，第 R 秒那一輪在 R + 3 秒時跑。

暫停：使用者按「暫停」時把收音裝置整組關掉，麥克風和系統音訊都不收、不錄、不辨識；會議時間照走。
已經收到的話照常辨識、分析。按「繼續」重新開啟裝置，逐字稿在那個位置留一行「暫停多久」。
暫停與繼續都交給 capture 執行緒做（和裝置重開一樣），切句器和時間軸才不會同時被兩條執行緒碰到。

手機收音：音源的 stream 是 True（room.RoomSet）。手機的每筆紀錄由 feed()／command() 排進同一條佇列，
不等收音執行緒、也不會被取消；時間一律用紀錄帶的樣本位置換算，不看抵達時間。收音執行緒照順序做，
聲音寫進暫存音檔並 fsync、事件存進資料庫之後，才把那筆的序號算成「已確認」（written 回報給音源）。
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import queue
import re
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

from .analyzer import ROUND_SEC, SETTLE_SEC, Pipeline
from .asr import make_segment
from .capture import SR, ChunkWriter, Resampler, StreamClock, read_chunk
from .segmenter import Segmenter
from .whisper_asr import ASRWorker, Job, check

log = logging.getLogger("meeting_tool.live")

DEVICE_TIMEOUT = 2.0     # 幾秒沒收到音訊就當作裝置失效
SKIP_OFFER_SEC = 30.0    # 落後超過這麼多秒，面板提供「跳到現在」
DUP_WINDOW = 60.0
DUP_SIMILARITY = 0.6
PAUSE, RESUME = "\0pause", "\0resume"   # 排進收音佇列的指令，和音訊照順序處理
CMD, FEED = "\0cmd", "\0feed"           # 手機收音：串流的指令和聲音（帶紀錄的序號）
# 手機收音的指令（LiveASR.command 的 kind）和 payload：
#   PAUSE_AT t、RESUME_AT t、MARK_AT (t, 備註)、GAP (t0, t1, 原因)、END None、ACK None（只確認序號，例如手機狀態）
PAUSE_AT, RESUME_AT, MARK_AT, GAP, END, ACK = "pause_at", "resume_at", "mark_at", "gap", "end", "ack"
ROOM_FAILED = "手機收音處理失敗，手機會保留還沒確認的錄音"
GAP_SEC = 1.0            # 補做辨識時，相鄰兩個暫存音檔的時間差超過這麼多秒就是暫停過
SCREEN_REMOTE = "remote"  # 畫面擷取停住的原因：手機自己按了繼續（遠端不能讓電腦的擷取繼續）
SCREEN_REMOTE_NOTE = "手機繼續收音了；電腦的畫面擷取還停著（遠端不能讓它繼續），要繼續請在電腦上重新開始擷取畫面"


class CaptureBusy(RuntimeError):
    """收音執行緒已經開始做暫停或繼續，但卡在裝置上：結果之後才知道。"""


def span_text(sec: float) -> str:
    sec = max(0, int(round(sec)))
    return f"{sec // 60} 分 {sec % 60} 秒" if sec >= 60 else f"{sec} 秒"


@dataclass
class Track:
    name: str
    clock: StreamClock
    writer: ChunkWriter
    seg: Segmenter
    resampler: Resampler | None = None
    skipped: list[tuple[int, int]] = field(default_factory=list)


def _norm(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text.lower())


def similar(a: str, b: str) -> float:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    if a in b or b in a:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def overlap(a: dict, b: dict) -> float:
    """兩句時間重疊的長度，佔較短那句的比例。"""
    o = min(a["t_end"], b["t_end"]) - max(a["t_start"], b["t_start"])
    shorter = min(a["t_end"] - a["t_start"], b["t_end"] - b["t_start"])
    return max(0.0, o) / shorter if shorter > 0 else 0.0


class DupFinder:
    """麥克風那一路的句子若和系統音訊的句子時間重疊、文字相似，就標成重複。
    兩路誰先辨識完不一定，所以兩個方向都要查。"""

    def __init__(self):
        self.recent: dict[str, list[dict]] = {"mic": [], "sys": []}

    def add(self, seg: dict) -> list[tuple[int, int]]:
        """回傳 [(麥克風句的 seg_id, 系統音訊句的 seg_id)]。新進的麥克風句如果重複，會直接改它的 dup_of。"""
        src = seg["source"]
        if src not in self.recent or seg.get("kind") != "final":
            return []
        found: list[tuple[int, int]] = []
        other = "sys" if src == "mic" else "mic"
        for o in self.recent[other]:
            if overlap(seg, o) >= 0.3 and similar(seg["text"], o["text"]) >= DUP_SIMILARITY:
                mic, sys_ = (seg, o) if src == "mic" else (o, seg)
                if mic.get("dup_of") is None:
                    mic["dup_of"] = sys_["seg_id"]
                    found.append((mic["seg_id"], sys_["seg_id"]))
        self.recent[src].append(seg)
        for k in self.recent:
            self.recent[k] = [s for s in self.recent[k] if s["t_end"] > seg["t_end"] - DUP_WINDOW]
        return found


class LiveASR:
    """ASR 介面（asr.py）的即時實作。音源是 capture.DeviceSet（真的收音）或 capture.FileSet（模擬）。"""

    name = "breeze-asr-25"
    COMMAND_WAIT = 15.0   # 暫停、繼續最多等收音執行緒幾秒
    sends_data = False

    def __init__(self, store, folder: Path, devices, recognize, *, now: Callable[[], float], language: str = "zh",
                 first_seg_id: int = 1, on_dup: Callable[[int, int], None] | None = None,
                 on_event: Callable[[str, str], None] | None = None, segmenter_factory: Callable[[], Segmenter] = Segmenter,
                 fsync: Callable[[int], None] = os.fsync, sync_sec: float = 1.0):
        self.store, self.folder, self.devices, self.now = store, Path(folder), devices, now
        # 手機收音：紀錄由 feed()／command() 排進來，暫存音檔 fsync 之後才確認序號
        self.stream = bool(getattr(devices, "stream", False))
        if self.stream and getattr(store, "synchronous", None) != "FULL":
            raise ValueError("手機收音的會議，資料庫必須用 synchronous=FULL")
        self.fsync, self.sync_sec = fsync, sync_sec
        self.acks: deque[tuple[int, dict[str, int]]] = deque()   # 處理完、還沒確認的（序號, 各路處理到第幾個樣本）
        self.durable_seq = -1           # 它和之前每一筆都已經寫進硬碟的最大序號
        self.ack_frozen = False         # 處理失敗過：這場不再確認，手機留著沒確認的
        self.dropped, self.dropped_sec = 0, 0.0   # 協定規定要丟的聲音（暫停中送到的）
        self.gaps, self.gap_sec = 0, 0.0          # 手機收音中斷（逐字稿有一行的）
        self.give_up = threading.Event()          # 結束時等太久：佇列裡剩下的不處理、不確認
        self.on_room_event: Callable[[str, float | None, dict], None] = lambda kind, t, info: None
        self.language = language
        self.recognize = recognize
        self.segmenter_factory = segmenter_factory
        self.on_dup = on_dup or (lambda a, b: None)
        self.on_event = on_event or (lambda kind, msg: None)
        self.q: queue.Queue = queue.Queue()
        self.last_seen: dict[str, float] = {}
        self.tracks: dict[str, Track] = {}
        self.next_seg_id = first_seg_id
        self.seg_lock = threading.Lock()
        self.dups = DupFinder()
        self.filtered = 0
        self.reopens = 0
        self.stopping = threading.Event()
        self.paused_at: float | None = None   # 暫停中：從會議時間第幾秒開始暫停
        self.pause_lock = threading.Lock()
        self.on_segment: Callable[[dict], None] = lambda seg: None
        self.worker: ASRWorker | None = None
        self.thread: threading.Thread | None = None
        self.filter_log = open(self.folder / "asr_filtered.jsonl", "a", encoding="utf-8")

    # ---- ASR 介面 ----
    def start(self, on_segment: Callable[[dict], None]) -> None:
        self.on_segment = on_segment
        self.worker = ASRWorker(self.recognize, self._on_result, self._on_failed)
        segmenters = {name: self.segmenter_factory() for name in self.devices.sources}  # 先載入語音偵測模型，再開裝置
        if hasattr(self.now, "reset"):
            self.now.reset()   # 會議時間從開始收音算起
        try:
            attach = getattr(self.devices, "attach", None)
            if attach is not None:   # 手機收音：之後由音源呼叫 feed()／command()
                attach(self)
            formats = self.devices.open(self._on_data, self.now)
        except Exception:
            self.abort()
            raise
        for name, (rate, ch) in formats.items():
            clock = StreamClock(name)
            writer = ChunkWriter(self.store, self.folder / "audio", name, clock, durable=self.stream, fsync=self.fsync,
                                 sync_sec=self.sync_sec)
            self.tracks[name] = Track(name, clock, writer, segmenters[name], Resampler(rate, ch))
        self.store.set_meta("devices", json.dumps(self.devices.names, ensure_ascii=False))
        self.thread = threading.Thread(target=self._capture_loop, name="capture", daemon=True)
        self.thread.start()

    def abort(self) -> None:
        """開始收音失敗時收拾：關掉已經打開的裝置（例如系統音訊開了、麥克風失敗）、辨識執行緒和紀錄檔，
        會議資料夾裡的檔案才能刪掉。"""
        try:
            self.devices.close()
        except Exception:
            log.exception("關閉收音裝置失敗")
        if self.worker:
            self.worker.stop()
            self.worker = None
        self.filter_log.close()

    def stop(self, drain_timeout: float = 120.0, progress: Callable[[], None] | None = None) -> bool:
        """停止收音，把緩衝區裡的話全部送出並等辨識做完（每秒呼叫一次 progress）。回傳是否全部辨識完。
        手機收音：先等收音佇列全部處理完（最多 drain_timeout 秒，每秒呼叫 progress），收尾由收音執行緒自己做。"""
        self.devices.close()
        self.stopping.set()
        captured = True
        if self.thread is not None:
            if self.stream:
                captured = self._wait_capture(drain_timeout, progress)
            else:
                self.thread.join(timeout=30)
        if not self.stream:
            for tr in self.tracks.values():  # 收音執行緒結束後才碰切句器，不會同時有兩條執行緒在用
                self._submit(tr, tr.seg.flush())
                tr.writer.close(tr.clock.count)
        if self.paused_at is not None:   # 暫停中直接結束：逐字稿一樣留下暫停的那一行
            self._pause_marker(self.paused_at, self.now())
            self.paused_at = None
        ok = True
        if self.worker:
            for _ in range(int(drain_timeout)):
                ok = self.worker.drain(1.0)
                if ok:
                    break
                if progress:
                    progress()
            self.worker.stop()
        ok = ok and captured   # 手機收音有紀錄沒處理到：這場不算辨識完，手機留著那些之後補傳
        self._mark_transcribed(final=ok)
        self.filter_log.close()
        return ok

    def _wait_capture(self, timeout: float, progress: Callable[[], None] | None) -> bool:
        """手機收音結束時：等收音執行緒把佇列處理完、自己收尾。等不到就放棄剩下的（不處理、不確認）。"""
        for _ in range(int(timeout)):
            self.thread.join(1.0)
            if not self.thread.is_alive():
                return True
            if progress:
                progress()
        left = self.q.qsize()
        log.warning("收音佇列 %.0f 秒還沒處理完，剩下約 %d 筆不處理", timeout, left)
        self.on_event("error", f"結束時收音佇列還有約 {left} 筆沒處理，手機會保留還沒確認的錄音")
        self.give_up.set()
        self.thread.join(timeout=30)
        return False

    # ---- 狀態 ----
    def lag(self) -> float:
        return round(self.worker.lag(self.now()), 1) if self.worker else 0.0

    def status(self) -> dict:
        p = self.worker.pending() if self.worker else []
        lag = self.lag()
        out = {
            "asr_lag": lag, "asr_queue": len(p), "asr_skip_offer": lag > SKIP_OFFER_SEC,
            "asr_filtered": self.filtered, "asr_error": self.worker.error if self.worker else "",
            "paused": self.paused_at is not None, "paused_at": self.paused_at,
            "devices": self.devices.names, "device_reopens": self.reopens,
            "padded_sec": {n: round(t.clock.padded_sec, 2) for n, t in self.tracks.items()},
            "clock_resets": {n: t.clock.resets for n, t in self.tracks.items()},
        }
        remote = getattr(self.devices, "status", None)
        if callable(remote):   # 手機收音：音源自己的狀態（連線、手機還沒送出幾秒……），加上收音執行緒這邊的
            out["remote"] = {**remote(), "capture": {
                "durable_seq": self.durable_seq, "ack_frozen": self.ack_frozen, "queue": self.q.qsize(),
                "dropped": self.dropped, "dropped_sec": round(self.dropped_sec, 1),
                "gaps": self.gaps, "gap_sec": round(self.gap_sec, 1)}}
        return out

    def skip_to_now(self) -> dict:
        """丟掉還沒開始辨識的句子，逐字稿標示「略過 N 秒」。聲音仍在暫存檔裡，會後可以補辨識。"""
        def note(js: list[Job]) -> None:
            for j in js:
                self.tracks[j.source].skipped.append((j.k_start, j.k_end))

        jobs = self.worker.skip(note) if self.worker else []
        out = {}
        for src in sorted({j.source for j in jobs}):
            js = [j for j in jobs if j.source == src]
            t0, t1 = min(j.t_start for j in js), max(j.t_end for j in js)
            secs = sum(j.t_end - j.t_start for j in js)
            with self.seg_lock:
                seg = make_segment(self._new_id(), src, t0, t1, f"〔略過 {secs:.0f} 秒的語音，會後可補做辨識〕", "skipped")
                seg["kind"] = "skip"
                self.on_segment(seg)
            out[src] = round(secs, 1)
            log.warning("使用者略過 %s 的 %d 句（%.0f 秒）", src, len(js), secs)
        return out

    # ---- 暫停與繼續 ----
    def pause(self) -> float | None:
        """暫停收音。回傳暫停時的會議時間；已經暫停、還沒開始或正在結束就回傳 None。"""
        self._not_stream()
        with self.pause_lock:
            if self.paused_at is not None or self.thread is None or self.stopping.is_set():
                return None
            return self._ask_capture(PAUSE)

    def resume(self) -> tuple[float, float] | None:
        """繼續收音。回傳（暫停的時間, 繼續的時間）；沒有在暫停就回傳 None。
        裝置開不起來（例如耳機拔掉了）會丟出例外，維持暫停，可以再按一次。"""
        self._not_stream()
        with self.pause_lock:
            if self.paused_at is None or self.stopping.is_set():
                return None
            return self._ask_capture(RESUME)

    def _not_stream(self) -> None:
        """手機收音的暫停、繼續是串流裡的紀錄（command），不能用會等、會被取消的這一條。"""
        if self.stream:
            raise RuntimeError("手機收音的會議要由手機暫停、繼續")

    def _ask_capture(self, what: str):
        """請收音執行緒做暫停或繼續，等它做完。15 秒還沒開始做就取消（之後也不會做）；
        已經開始做、卡在裝置上的話丟 CaptureBusy：結果之後才知道。"""
        box: dict = {"done": threading.Event(), "lock": threading.Lock(), "state": "queued"}
        self.q.put((what, box, self.now()))
        if not box["done"].wait(self.COMMAND_WAIT):
            with box["lock"]:
                if box["state"] == "queued":
                    box["state"] = "cancelled"
                    raise RuntimeError("收音執行緒沒有回應")
            if not box["done"].wait(0):
                raise CaptureBusy("收音裝置沒有回應")
        if "error" in box:
            raise box["error"]
        return box["result"]

    def _command(self, what: str, box: dict, t: float) -> None:
        with box["lock"]:
            if box["state"] == "cancelled":   # 按的人已經等不及、收到失敗了：不要再做
                return
            box["state"] = "started"
        try:
            if self.stopping.is_set():
                raise RuntimeError("會議正在結束")
            if (self.paused_at is not None) == (what == PAUSE):   # 已經是那個狀態了（例如連按兩次）
                box["result"] = None
            else:
                box["result"] = self._do_pause(t) if what == PAUSE else self._do_resume()
        except Exception as e:
            box["error"] = e
        finally:
            box["done"].set()

    def _do_pause(self, t: float) -> float:
        getattr(self.devices, "pause", self.devices.close)()   # 先關裝置：之後不會再有聲音進來
        self.paused_at = round(t, 3)                           # 從這裡起還在路上的聲音一律丟掉
        for tr in self.tracks.values():
            self._submit(tr, tr.seg.gap())                     # 講到一半的話送去辨識
            tr.writer.roll(tr.clock.count)                     # 暫存音檔換新檔：一個檔裡的時間是連續的
        log.info("暫停收音（會議時間 %.1f）", t)
        return self.paused_at

    def _do_resume(self) -> tuple[float, float]:
        formats = getattr(self.devices, "resume", self.devices.open)(self._on_data, self.now)
        now = self.now()
        for name, (rate, ch) in formats.items():
            self.tracks[name].resampler = Resampler(rate, ch)
            self.tracks[name].clock.restart(jump=True)         # 時間軸跳過暫停的那一段，不補靜音
        for n in self.tracks:
            self.last_seen[n] = now
        self.store.set_meta("devices", json.dumps(self.devices.names, ensure_ascii=False))
        t0, self.paused_at = self.paused_at, None
        self._pause_marker(t0, now)
        log.info("繼續收音（會議時間 %.1f，暫停了 %.0f 秒）", now, now - t0)
        return t0, round(now, 3)

    def _pause_marker(self, t0: float, t1: float, text: str | None = None, cut_reason: str = "paused") -> None:
        """逐字稿留一行：哪一段時間沒有收音。不是講的話，不分析、不翻譯、不整理（kind 是 pause）。
        手機收音中斷時 text 寫明原因、cut_reason 是 gap，其他照暫停的那一行處理。"""
        src = "sys" if "sys" in self.tracks or not self.tracks else next(iter(self.tracks))
        t1 = round(max(t0, t1), 3)
        with self.seg_lock:
            seg = make_segment(self._new_id(), src, t0, t1, text or f"〔暫停 {span_text(t1 - t0)}，這段時間沒有收音〕",
                               cut_reason)
            seg["kind"] = "pause"
            self.on_segment(seg)

    # ---- 手機收音：串流的紀錄 ----
    def feed(self, name: str, pcm: bytes, t: float, seq: int | None = None) -> None:
        """手機的一筆聲音（16 kHz 單聲道 int16）。t：這筆最後一個樣本的會議時間，由樣本位置算（(s + n) / 16000），
        不是抵達時間，所以時間軸不補靜音、不重設起點。seq：紀錄的序號，寫進硬碟之後才確認；None 是音源自己補的
        （例如短缺口補零），不確認。只排進佇列，不等。"""
        self.q.put((FEED, (name, pcm, seq), t))

    def command(self, kind: str, payload=None, seq: int | None = None) -> None:
        """手機收音的指令（PAUSE_AT、RESUME_AT、MARK_AT、GAP、END、ACK，payload 見檔案開頭）。
        和聲音照順序由收音執行緒做，時間用 payload 帶的會議時間，不看現在幾點。只排進佇列：不等、不會被取消。"""
        if kind not in (PAUSE_AT, RESUME_AT, MARK_AT, GAP, END, ACK):
            raise ValueError(f"不認得的指令：{kind}")
        self.q.put((CMD, (kind, payload, seq), None))

    def _stream_item(self, what: str, data: tuple, t: float | None) -> None:
        """（收音執行緒）手機的一筆紀錄。處理失敗就凍結確認：手機留著還沒確認的，之後重送或補傳。"""
        try:
            if what == FEED:
                name, pcm, seq = data
                tr = self.tracks[name]
                if self.paused_at is None:
                    self._ingest(tr, pcm, t)
                else:   # 協定規定要丟的（暫停之後才送到的聲音）：照樣確認，另外計數
                    self.dropped += 1
                    self.dropped_sec += len(pcm) / 2 / SR
            else:
                kind, payload, seq = data
                self._room_command(kind, payload)
            if seq is not None and not self.ack_frozen:
                self.acks.append((seq, {n: x.clock.count for n, x in self.tracks.items()}))
            self._flush_acks()
        except Exception:
            self._room_failed()

    def _room_command(self, kind: str, payload) -> None:
        if kind == PAUSE_AT:
            if self.paused_at is not None:   # 已經在暫停：沒有作用
                return
            self.paused_at = round(float(payload), 3)   # 之後送到的聲音一律丟掉（手機也已經停了麥克風）
            for tr in self.tracks.values():
                self._submit(tr, tr.seg.gap())           # 講到一半的話送去辨識
                tr.writer.roll(tr.clock.count)           # 暫存音檔換新檔（關檔前 fsync）
            self.store.add_action("pause", {}, self.paused_at)
            log.info("手機暫停收音（會議時間 %.1f）", self.paused_at)
            self._room_event("pause", self.paused_at, {})
        elif kind == RESUME_AT:
            if self.paused_at is None:       # 沒有在暫停：不留那一行（和電腦一樣）
                return
            t0 = self.paused_at
            t1 = round(max(float(payload), t0), 3)
            for tr in self.tracks.values():
                tr.clock.restart(jump=True)              # 下一筆聲音直接接在它的樣本位置，不補靜音
            self.paused_at = None
            self._pause_marker(t0, t1)
            self.store.add_action("resume", {"paused_sec": round(t1 - t0, 1)}, t1)
            log.info("手機繼續收音（會議時間 %.1f，暫停了 %.0f 秒）", t1, t1 - t0)
            self._room_event("resume", t1, {"paused_at": t0})
        elif kind == MARK_AT:                # 和面板按 ★ 存的一樣；暫停中也照樣記下
            t, note = payload
            t, note = round(float(t), 1), " ".join(str(note).split())
            aid = self.store.add_action("mark", {"note": note}, t)
            self._room_event("mark", t, {"id": aid, "note": note})
        elif kind == GAP:
            t0, t1, why = payload
            if self.paused_at is not None:   # 暫停中：那一段已經算在暫停的那一行
                return
            t0 = round(float(t0), 3)
            t1 = round(max(float(t1), t0), 3)
            for tr in self.tracks.values():
                self._submit(tr, tr.seg.gap())           # 缺口前後的話不接成一句
                tr.writer.roll(tr.clock.count)           # 換新檔：補做辨識靠檔案之間的時間差分開（GAP_SEC）
                tr.clock.restart(jump=True)
            line = getattr(self.devices, "gap_line", None)   # 音源自己知道是手機還是公司版的瀏覽器（room.RoomSet）
            text = (line(span_text(t1 - t0), why) if callable(line)
                    else f"〔手機收音中斷 {span_text(t1 - t0)}（{why}），這段沒有錄到〕")
            self._pause_marker(t0, t1, text, "gap")
            self.gaps += 1
            self.gap_sec += t1 - t0
            log.info("手機收音中斷 %.1f–%.1f（%s）", t0, t1, why)
            self._room_event("gap", t0, {"t_end": t1, "reason": why})
        elif kind == END:                    # 前面的都處理完了：手機錄到的都送到了
            for tr in self.tracks.values():
                tr.writer.sync(force=True)
            done = getattr(self.devices, "done", None)
            if done is not None:
                done.set()
            self._room_event("end", None, {})

    def _room_event(self, kind: str, t: float | None, info: dict) -> None:
        """通知 LiveRunner（畫面停住或恢復、狀態、推送 ★）。紀錄本身已經存好，通知失敗不影響確認。"""
        try:
            self.on_room_event(kind, t, info)
        except Exception:
            log.exception("手機收音的 %s 通知失敗", kind)

    def _sync_acks(self) -> None:
        """（收音執行緒，沒有新紀錄時）到了該同步的時候就 fsync，再推進確認。"""
        try:
            self._flush_acks()
        except Exception:
            self._room_failed()

    def _flush_acks(self) -> None:
        if self.ack_frozen:   # 已經不再確認：不必一直重試同步（換檔、關檔時照樣同步）
            return
        for tr in self.tracks.values():
            tr.writer.sync()   # 距離上次同步不到 sync_sec 秒就先不做
        self._advance_acks()

    def _advance_acks(self) -> None:
        """確認到「它和之前每一筆都已經處理完、聲音已經在硬碟上」的最大序號，告訴音源（RoomSet 連同時間軸記進
        meta room_acked，一次寫進去：先寫只有序號的版本、當掉在兩次之間就接不回時間軸）。k 是那一筆處理完時各路寫到
        第幾個樣本（不是現在同步到哪裡：後面那筆的補零、換檔時的同步會比它多，補傳截斷時就會多留一段）。"""
        if self.ack_frozen:
            return
        seq = ks = None
        while self.acks and all(self.tracks[n].writer.synced_k >= k for n, k in self.acks[0][1].items()):
            seq, ks = self.acks.popleft()
        if seq is None:
            return
        self.durable_seq = seq
        written = getattr(self.devices, "written", None)
        if written is None:   # 音源自己不記的話，至少記下確認到第幾筆
            self.store.set_meta("room_acked", str(seq))
            return
        try:
            written(seq, {"k": ks, "synced": {n: x.writer.synced_k for n, x in self.tracks.items()},
                          "dropped": self.dropped, "dropped_sec": round(self.dropped_sec, 1)})
        except Exception:
            log.exception("回報確認失敗")

    def _room_failed(self) -> None:
        log.exception("手機收音處理失敗，這場之後不再確認")
        if not self.ack_frozen:
            self.ack_frozen = True
            self.acks.clear()
            self.on_event("error", ROOM_FAILED)

    def _finish_stream(self) -> None:
        """（收音執行緒）手機收音的收尾：講到一半的話送去辨識、關檔（fsync），確認最後處理完的。"""
        try:
            for tr in self.tracks.values():
                self._submit(tr, tr.seg.flush())
                tr.writer.close(tr.clock.count)
            self._advance_acks()
        except Exception:
            self._room_failed()

    # ---- 收音執行緒 ----
    def _on_data(self, name: str, data: bytes, t: float) -> None:
        self.last_seen[name] = t    # 裝置有沒有斷看這裡：收到就算，不管處理完了沒
        self.q.put((name, data, t))

    def _capture_loop(self) -> None:
        last_mark = 0.0
        while not self.stopping.is_set():
            try:
                name, data, t = self.q.get(timeout=0.2)
            except queue.Empty:
                name = None
            try:
                if name in (PAUSE, RESUME):
                    self._command(name, data, t)
                elif name in (CMD, FEED):
                    self._stream_item(name, data, t)
                elif name is not None and self.paused_at is None:   # 暫停中還在路上的聲音：丟掉
                    self._ingest(self.tracks[name], data, t)
                if self.stream and name is None:   # 沒有新的紀錄時，最後寫的那一段也要在一秒左右寫進硬碟、確認
                    self._sync_acks()
                now = self.now()
                if self.devices.watch and self.paused_at is None:   # 暫停中沒有音訊是正常的，不要重開裝置
                    self._watchdog(now)
                if now - last_mark >= 5:
                    self._mark_transcribed()
                    last_mark = now
            except Exception:
                log.exception("收音處理失敗")
                self.on_event("error", "收音處理失敗，詳見日誌")
        while not self.give_up.is_set():  # 停止前已經收到的資料也要處理完（手機收音等太久就放棄剩下的）
            try:
                name, data, t = self.q.get_nowait()
            except queue.Empty:
                break
            if name in (PAUSE, RESUME):
                self._command(name, data, t)   # 正在結束：回報失敗，不讓按暫停的人一直等
            elif name in (CMD, FEED):
                self._stream_item(name, data, t)
            elif self.paused_at is None:
                self._ingest(self.tracks[name], data, t)
        if self.stream:   # 收尾也在這條執行緒做：不會有兩條執行緒同時碰切句器和暫存音檔
            self._finish_stream()

    def _ingest(self, tr: Track, data: bytes, t: float) -> None:
        pcm = tr.resampler(data)
        if not len(pcm):
            return
        k = tr.clock.count
        pad, reset = tr.clock.place(len(pcm), t)
        if reset:
            tr.writer.roll(k)
        utts = []
        if pad:
            tr.writer.write(np.zeros(pad, np.int16), k)
            utts += tr.seg.feed(np.zeros(pad, np.float32))
        tr.writer.write(pcm, k + pad)
        utts += tr.seg.feed(pcm.astype(np.float32) / 32768.0)
        self._submit(tr, utts)

    def _submit(self, tr: Track, utts) -> None:
        for u in utts:
            self.worker.submit(Job(tr.name, u.audio, round(tr.clock.time_of(u.start), 3), round(tr.clock.end_time(u.end), 3),
                                   u.reason, u.start, u.end))

    def _watchdog(self, now: float) -> None:
        stale = [n for n in self.tracks if now - self.last_seen.get(n, 0.0) > DEVICE_TIMEOUT]
        if not stale:
            return
        log.warning("%s 超過 %.0f 秒沒有音訊，重新開啟預設裝置", "、".join(stale), DEVICE_TIMEOUT)
        self.on_event("device", f"收音裝置中斷（{'、'.join(stale)}），重新開啟預設裝置")
        self.reopens += 1
        try:
            self.devices.close()
            formats = self.devices.open(self._on_data, self.now)
            for name, (rate, ch) in formats.items():
                self.tracks[name].resampler = Resampler(rate, ch)
                self.tracks[name].clock.restart()
            self.store.set_meta("devices", json.dumps(self.devices.names, ensure_ascii=False))
        except Exception as e:
            log.exception("重新開啟裝置失敗")
            self.on_event("device", f"重新開啟裝置失敗：{e}")
        for n in self.tracks:  # 下次再試之前至少等 2 秒
            self.last_seen[n] = now

    def _mark_transcribed(self, final: bool = False) -> None:
        """暫存音檔裡的話都辨識完了就標記，當掉後補辨識只需要從第一個沒標記的檔開始。"""
        pending = self.worker.pending() if self.worker else []
        ids = []
        for tr in self.tracks.values():
            upto = tr.clock.count if final else tr.seg.consumed
            starts = [j.k_start for j in pending if j.source == tr.name]
            if starts:
                upto = min(upto, min(starts))
            for c in tr.writer.chunks:
                if c["closed"] and not c.get("marked") and c["k1"] <= upto and \
                        not any(a < c["k1"] and b > c["k0"] for a, b in tr.skipped):
                    c["marked"] = True
                    ids.append(c["id"])
        self.store.mark_transcribed(ids)

    # ---- 辨識執行緒 ----
    def _new_id(self) -> int:
        i = self.next_seg_id
        self.next_seg_id += 1
        return i

    def _on_failed(self, job: Job) -> None:
        """這句辨識失敗（例如顯示卡記憶體不夠）：那段錄音不標成已辨識，會後補做時才會再辨識；逐字稿標出少了哪一段。"""
        self.tracks[job.source].skipped.append((job.k_start, job.k_end))   # 先記這個：下面寫入失敗也不會漏掉
        with self.seg_lock:
            seg = make_segment(self._new_id(), job.source, job.t_start, job.t_end,
                               f"〔這 {max(1, round(job.t_end - job.t_start))} 秒辨識失敗，會後可補做辨識〕", "failed")
            seg["kind"] = "skip"
            self.on_segment(seg)

    def _on_result(self, job: Job, text: str, info: dict) -> None:
        reason = check(text, info, job.t_end - job.t_start, self.language)
        if reason:
            self.filtered += 1
            self.filter_log.write(json.dumps({"source": job.source, "t_start": job.t_start, "t_end": job.t_end,
                                              "text": text, "reason": reason, **info}, ensure_ascii=False) + "\n")
            self.filter_log.flush()
            log.info("濾掉（%s）%s %.1f：%s", reason, job.source, job.t_start, text)
            return
        with self.seg_lock:
            seg = make_segment(self._new_id(), job.source, job.t_start, job.t_end, text, job.cut_reason)
            later = self.dups.add(seg)   # 新進的麥克風句如果重複，這裡已經填好 dup_of
            self.on_segment(seg)
            for mic_id, sys_id in later:
                if mic_id != seg["seg_id"]:
                    self.on_dup(mic_id, sys_id)
            if later:
                self.on_event("dup", "疑似喇叭外放，麥克風錄到對方的聲音，請戴耳機")


class LiveRunner:
    """把 LiveASR 接到管線，並照會議時間跑每一輪分析。"""

    def __init__(self, pipeline: Pipeline, asr: LiveASR, now: Callable[[], float],
                 screen_factory: Callable[[], object] | None = None, meeting_id: int | None = None):
        self.pipeline, self.asr, self.now = pipeline, asr, now
        self.meeting_id = meeting_id
        asr.on_room_event = self._room_event   # 手機收音的暫停、繼續、★：收音執行緒做完後通知這裡
        self.screen = None   # screen.ScreenControl：會議中第一次開始擷取畫面時才建立（沒開過就不會 import 畫面擷取的程式）
        self._screen_factory = screen_factory
        self._screen_lock = threading.Lock()
        self._screen_holds: set[str] = set()   # 停住畫面擷取的原因（沒有面板連著）；還沒開始擷取時也記著
        # 手機收音：手機自己按的「繼續」能不能讓電腦的畫面擷取也繼續（伺服器照 remote.json 的 allow_screen 換掉）。
        # 不行的話換成 SCREEN_REMOTE 停住，要在電腦上按「繼續」或重新開始擷取
        self.screen_resume_ok: Callable[[], bool] = lambda: True
        self._pc_resume = False   # 電腦面板按了「繼續」（轉給手機）：手機接著送來的繼續可以讓畫面擷取也繼續
        self._ended = False
        self.stop_ev = threading.Event()
        self.next_round = float(ROUND_SEC)
        self.thread: threading.Thread | None = None
        self.events: list[dict] = []

    def start(self) -> None:
        tr = self.pipeline.translator
        if tr is not None:
            tr.start()
        try:
            self.asr.start(self.pipeline.on_segment)
        except Exception:
            if tr is not None:   # 收音沒開成，翻譯的執行緒也要收掉
                tr.stop()
            raise
        self.thread = threading.Thread(target=self._loop, name="rounds", daemon=True)
        self.thread.start()
        # 狀態列另外一條執行緒：分析呼叫要幾秒，不能讓會議時間和辨識落後的顯示卡住
        self.status_thread = threading.Thread(target=self._status_loop, name="status", daemon=True)
        self.status_thread.start()

    def _loop(self) -> None:
        while not self.stop_ev.wait(0.5):
            try:
                while self.now() >= self.next_round + SETTLE_SEC and not self.stop_ev.is_set():
                    self.pipeline.tick(self.next_round)
                    self.next_round += ROUND_SEC
            except Exception as e:  # 分析出錯不能拖垮收音與辨識
                log.exception("分析輪次失敗")
                self.pipeline.update_status(last_error=f"{type(e).__name__}: {e}")

    def pause(self) -> float | None:
        """暫停收音和畫面擷取，並記下使用者的操作。分析、翻譯、提問照常，只是沒有新的句子和截圖進來。"""
        if getattr(self.asr, "stream", False):   # 手機收音由手機暫停：不要先停住畫面再放開（會多一筆中斷記號）
            raise RuntimeError("手機收音的會議要由手機暫停、繼續")
        with self._screen_lock:
            if self.screen is not None:
                self.screen.hold("pause")   # 先停畫面：這一行回來之後不會再有畫面被登記
            busy = False
            try:
                t = self.asr.pause()
            except CaptureBusy:   # 卡在裝置上，晚一點可能還是會暫停：畫面先維持停住，按「繼續」時再對齊
                busy = True
                raise
            finally:   # 收音確定沒有暫停（出錯、取消，或正在結束）：畫面也不能一直停住
                if self.screen is not None and self.asr.paused_at is None and not busy:
                    self.screen.release("pause")
        if t is not None:
            self.pipeline.store.add_action("pause", {}, t)
            self.pipeline.update_status(**self.asr.status())
        return t

    def resume(self) -> tuple[float, float] | None:
        with self._screen_lock:
            got = self.asr.resume()   # 裝置開不起來會丟例外：維持暫停，畫面也不恢復
            if self.screen is not None and (got is not None or self.asr.paused_at is None):
                self.screen.release("pause")   # 沒有在暫停（例如之前的暫停卡住、最後沒有做）也要讓畫面恢復
        if got is not None:
            self.pipeline.store.add_action("resume", {"paused_sec": round(got[1] - got[0], 1)}, got[1])
            self.pipeline.update_status(**self.asr.status())
        return got

    def _room_event(self, kind: str, t: float | None, info: dict) -> None:
        """（收音執行緒）手機收音的暫停、繼續、★、中斷已經存好：畫面擷取和電腦按暫停、繼續一樣停住或恢復，
        ★ 推送給面板，狀態更新。逐字稿那一行和使用者的操作由 LiveASR 存，這裡只管看得到的部分。
        手機自己按的「繼續」不能讓電腦的畫面擷取繼續（遠端不能讓擷取繼續）：除非 screen_resume_ok 或電腦面板按了「繼續」，
        換成 SCREEN_REMOTE 停住（收音照常繼續）。"""
        if kind in ("pause", "resume"):
            kept = False
            with self._screen_lock:
                by_pc, self._pc_resume = self._pc_resume and kind == "resume", False
                if self.screen is not None and not self._ended:   # 還沒開始擷取的話，開始時看 paused_at 決定
                    if kind == "resume" and not by_pc and not self.screen_resume_ok():
                        self.screen.hold(SCREEN_REMOTE)   # 先停住這個，再放開暫停：中間不會抓到任何一張
                        kept = True
                    (self.screen.hold if kind == "pause" else self.screen.release)("pause")
            if kept:
                self.pipeline.publish({"type": "notice", "message": SCREEN_REMOTE_NOTE})
        elif kind == "mark":
            from .summary import marks
            self.pipeline.publish({"type": "marks", "meeting_id": self.meeting_id, "marks": marks(self.pipeline.store)})
        self.pipeline.update_status(**self.asr.status())

    def resume_screen_by_pc(self) -> None:
        """（手機收音的會議）電腦面板按了「繼續」、已經轉給手機：手機接著送來的繼續讓畫面擷取也繼續；
        手機已經在收音（畫面是因為手機自己按的繼續才停著）就現在恢復。"""
        with self._screen_lock:
            self._pc_resume = True
            if self.screen is not None and not self._ended:
                self.screen.release(SCREEN_REMOTE)

    # ---- 畫面擷取：會議中隨時開始、停止、換視窗 ----
    def start_screen(self, source, info: dict | None = None) -> None:
        """開始擷取 source（screen.FrameSource）。已經在擷取別的視窗就先停掉（留一筆中斷記號）。
        暫停中開始的話先停住，繼續時才開始抓。來源打不開就丟例外。"""
        if self._screen_factory is None:
            raise RuntimeError("這場會議不能擷取畫面")
        with self._screen_lock:
            if self._ended or self.stop_ev.is_set():
                raise RuntimeError("會議已經結束")
            if self.screen is None:
                self.screen = self._screen_factory()
                for why in self._screen_holds:   # 還沒開始擷取之前就停住了（例如面板早就關了）
                    self.screen.hold(why)
            if self.asr.paused_at is not None:
                self.screen.hold("pause")
            else:
                self.screen.release("pause")
            self.screen.release(SCREEN_REMOTE)   # 使用者在電腦上（或允許擷取的遠端）重新開始擷取
            self.screen.start(source)
        self.pipeline.store.add_action("screen_start", {"window": source.describe, **(info or {})}, round(self.now(), 3))

    def stop_screen(self) -> bool:
        """使用者按了停止擷取。之後要再開始，必須重新預覽、同意。"""
        with self._screen_lock:
            if self.screen is None or not self.screen.running:
                return False
            self.screen.stop("stop")
        self.pipeline.store.add_action("screen_stop", {}, round(self.now(), 3))
        return True

    def screen_hold(self, reason: str) -> None:
        """停住畫面擷取（例如沒有面板連著）。還沒開始擷取也記著，之後開始時照樣停住。"""
        with self._screen_lock:
            self._screen_holds.add(reason)
            if self.screen is not None and not self._ended:
                self.screen.hold(reason)

    def screen_release(self, reason: str) -> None:
        with self._screen_lock:
            self._screen_holds.discard(reason)
            if self.screen is not None and not self._ended:
                self.screen.release(reason)

    def _status_loop(self) -> None:
        while not self.stop_ev.wait(0.5):
            try:
                self.pipeline.update_status(meeting_t=round(self.now(), 1), **self.asr.status())
            except Exception:
                log.exception("更新狀態失敗")

    def stop(self) -> bool:
        with self._screen_lock:   # 一按結束就不再抓畫面（後面等辨識做完可能要好幾分鐘）；收尾的幾輪不帶截圖
            self._ended = True
            if self.screen is not None:
                self.screen.stop("end")
        self.stop_ev.set()
        if self.thread is not None:
            self.thread.join(timeout=60)
        if getattr(self, "status_thread", None) is not None:
            self.status_thread.join(timeout=2)
        self.pipeline.update_status(stopping=True, **self.asr.status())
        ok = self.asr.stop(progress=lambda: self.pipeline.update_status(**self.asr.status()))
        self.pipeline.flush_rounds(self.next_round)
        tr = self.pipeline.translator
        if tr is not None:
            tr.drain(timeout=30)
            tr.stop()
        self.pipeline.update_status(ask=False)          # 結束後不能再問；還在回答的等它做完
        if self.pipeline.asker is not None:
            self.pipeline.asker.drain(timeout=30)
        self.pipeline.update_status(stopping=False, meeting_t=round(self.now(), 1), **self.asr.status())
        self.pipeline.finish()
        return ok


# ---- 當掉後補做辨識 ----
def recover(store, folder: Path, recognize, *, language: str = "zh",
            progress: Callable[[str], None] | None = None, segmenter_factory: Callable[[], Segmenter] = Segmenter) -> dict:
    """從每一路第一個沒標記「已辨識」的暫存音檔開始，重新切句、辨識，補上逐字稿裡沒有的句子。

    和既有句子時間重疊超過一半的就跳過，避免重複。這裡只補逐字稿；原本用 Claude 的會議，
    之後由 recovered.after_recover 補分析、補翻譯。
    補上的句子 kind 是 "recovered"：不進每 30 秒一輪的分析，重播時每一輪的輸入才會和當時一樣。
    """
    progress = progress or (lambda msg: None)
    folder = Path(folder)
    chunks = store.audio_chunks()
    segs = store.segments()
    next_id = max((s["seg_id"] for s in segs), default=0) + 1
    added, skipped_dup, filtered, worked = 0, 0, 0, False
    for src in sorted({c["source"] for c in chunks}):
        cs = [c for c in chunks if c["source"] == src]
        first = next((i for i, c in enumerate(cs) if not c["transcribed"]), None)
        if first is None:
            continue
        worked = True
        # 從第一個沒辨識完的檔的前一個檔開始，切句才接得上
        start = max(0, first - 1)
        have = [s for s in segs if s["source"] == src and s.get("kind", "final") in ("final", "recovered")]
        spans: list[tuple[int, float]] = []   # (這個檔第一個樣本的位置, 那個樣本的會議時間)
        seg = segmenter_factory()
        k = 0
        utts = []
        prev_end = prev_done = None
        # 沒辨識的那幾段（略過、辨識失敗）單獨切出來：從頭重新切句時切點會移動，和前後已經有的句子接成一句的話，
        # 重疊超過一半就整句略過，那一段就永遠補不回來
        edges = sorted({t for s in segs if s["source"] == src and s.get("kind") == "skip" for t in (s["t_start"], s["t_end"])})
        late = json.loads(store.meta().get("room_late") or "{}").get("first")   # 會議結束後才補傳的第一個檔
        for c in cs[start:]:
            pcm = read_chunk(folder / c["path"])
            if prev_end is not None and c["t_start"] - prev_end > GAP_SEC:   # 中間暫停過：前後不接成同一句
                utts += seg.gap()
            elif src == "room" and (c["path"] == late or prev_done and not c["transcribed"]):
                # 手機收音：前一個檔辨識完了（結束時講到一半的話已經送出），這個是之後才補傳進來的。
                # 接成同一句的話，和已經有的那半句重疊超過一半就整句略過，補傳的後半句永遠不會辨識
                utts += seg.gap()
            prev_end = max(c["t_end"], c["t_start"] + len(pcm) / SR)
            prev_done = bool(c["transcribed"])
            spans.append((k, c["t_start"]))
            audio = pcm.astype(np.float32) / 32768.0
            at = 0
            for cut in (round((t - c["t_start"]) * SR) for t in edges):
                if 0 <= cut < len(audio):
                    utts += seg.feed(audio[at:cut]) + seg.gap()
                    at = cut
            utts += seg.feed(audio[at:])
            k += len(pcm)
        utts += seg.flush()

        def t_of(pos: int) -> float:
            k0, t0 = spans[0]
            for a, b in spans:
                if a > pos:
                    break
                k0, t0 = a, b
            return t0 + (pos - k0) / SR

        progress(f"{src}：{len(utts)} 句待檢查")
        for n, u in enumerate(utts):
            # 結束時間看最後一個樣本：剛好停在暫停的位置時，算在暫停之前
            cand = {"t_start": round(t_of(u.start), 3), "t_end": round(t_of(u.end - 1) + 1 / SR, 3)}
            dur = cand["t_end"] - cand["t_start"]
            if any(min(cand["t_end"], h["t_end"]) - max(cand["t_start"], h["t_start"]) > 0.5 * dur for h in have):
                skipped_dup += 1
                continue
            text, info = recognize(u.audio)
            if check(text, info, cand["t_end"] - cand["t_start"], language):
                filtered += 1
                continue
            s = make_segment(next_id, src, cand["t_start"], cand["t_end"], text, u.reason)
            s["kind"] = "recovered"
            store.add_segment(s)
            next_id += 1
            added += 1
            progress(f"{src}：已補 {added} 句（檢查到第 {n + 1}／{len(utts)} 句）")
        store.mark_transcribed([c["id"] for c in cs])
    if worked:
        store.set_meta("recovered", json.dumps({"added": added, "skipped_existing": skipped_dup, "filtered": filtered}))
    if "ended_at" not in store.meta():   # 當掉的會議沒有結束時間；補完就算結束，不再列在待補清單
        from datetime import datetime, timezone
        store.set_meta("ended_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        store.set_meta("ended_by", "recover")
    return {"added": added, "skipped_existing": skipped_dup, "filtered": filtered}
