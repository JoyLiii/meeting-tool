"""英文句子的中文翻譯。

在自己的執行緒裡跑，逐字稿不等翻譯（原則 2）：句子先存檔、推送，翻好之後再另外推送一則 translations。
一次最多送 BATCH 句，附上前 CONTEXT 句已經翻好的當前文。失敗時等一下再試（2、4、8…最多 30 秒），
句子留在待翻清單；同一句失敗 MAX_TRIES 次就放棄，狀態列照實顯示。
"""
from __future__ import annotations

import collections
import logging
import re
import threading
import time
from typing import Callable

from .analyzer import Transient

log = logging.getLogger(__name__)

BATCH = 6
CONTEXT = 3
MAX_TRIES = 3

_WORD = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?")
_CJK = re.compile(r"[㐀-鿿]")


def needs_translation(text: str) -> bool:
    """以英文為主的句子才翻：英文字至少 2 個，而且多於中文字。中文句子裡夾幾個英文名詞的不翻。"""
    words = len(_WORD.findall(text))
    return words >= 2 and len(_CJK.findall(text)) < words


class Translator:
    def __init__(self, store, call, *, publish: Callable[[dict], None] | None = None,
                 now: Callable[[], float] | None = None, title: str = "", retry_base: float = 2.0):
        self.store, self.call, self.title = store, call, title
        self.retry_base = retry_base
        self.name, self.sends_data = call.name, call.sends_data
        self.publish = publish or (lambda msg: None)
        self.now = now
        self.on_usage: Callable[[str, dict], None] = lambda model, usage: None
        self.on_status: Callable[..., None] = lambda **kw: None
        self._cond = threading.Condition()
        self._pending: list[dict] = []
        self._tries: dict[int, int] = {}
        self._done: collections.deque = collections.deque(maxlen=CONTEXT)
        self._stop = False
        self._busy = False
        self._error = ""
        self._offline = False   # 上一批是斷網、逾時、服務忙碌：不算失敗次數，恢復後補翻
        self.translated = 0
        self.given_up = 0
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self._loop, name="translate", daemon=True)
        self.thread.start()

    def submit(self, seg: dict) -> None:
        if not needs_translation(seg["text"]):
            return
        with self._cond:
            self._pending.append({"seg_id": seg["seg_id"], "text": seg["text"], "t_end": seg["t_end"]})
            self._cond.notify()
        self._report()

    def status(self) -> dict:
        with self._cond:
            return {"tr_pending": len(self._pending) + (1 if self._busy else 0), "tr_error": self._error,
                    "tr_done": self.translated, "tr_given_up": self.given_up}

    def _report(self) -> None:
        self.on_status(**self.status())

    def _loop(self) -> None:
        backoff = 0.0
        while True:
            with self._cond:
                while not self._pending and not self._stop:
                    self._cond.wait()
                if self._stop:  # 要等翻完的話，先呼叫 drain()
                    return
                if backoff and self._cond.wait_for(lambda: self._stop, timeout=backoff):
                    return  # 停止時不再重試失敗的部分
                batch = self._pending[:BATCH]
                self._busy = True
            ok = self._translate(batch)
            with self._cond:
                self._busy = False
                ids = {s["seg_id"] for s in batch}
                if ok is not None:
                    for s in batch:
                        if s["seg_id"] in ok:
                            continue
                        self._tries[s["seg_id"]] = self._tries.get(s["seg_id"], 0) + 1
                        if self._tries[s["seg_id"]] >= MAX_TRIES:
                            self.given_up += 1
                        else:
                            ids.discard(s["seg_id"])  # 模型漏掉的句子留著下次再翻
                    backoff = 0.0
                elif self._offline:
                    ids = set()   # 斷網：整批留著，恢復後再翻，不算次數
                    backoff = min(30.0, backoff * 2 or self.retry_base)
                else:
                    for s in batch:
                        self._tries[s["seg_id"]] = self._tries.get(s["seg_id"], 0) + 1
                        if self._tries[s["seg_id"]] < MAX_TRIES:
                            ids.discard(s["seg_id"])
                        else:
                            self.given_up += 1
                    backoff = min(30.0, backoff * 2 or self.retry_base)
                self._pending = [s for s in self._pending if s["seg_id"] not in ids]
                self._cond.notify_all()
            self._report()

    def _translate(self, batch: list[dict]) -> dict[int, str] | None:
        from .claude import parse_translations  # 測試用的假翻譯也走同一套解析
        inp = {"prompt_version": getattr(self.call, "prompt_version", "tr-1"), "title": self.title,
               "context": list(self._done), "segments": [{"seg_id": s["seg_id"], "text": s["text"]} for s in batch]}
        t0 = time.perf_counter()
        raw, model, usage, status, pairs = None, self.name, None, "ok", {}
        try:
            res = self.call(inp)
            raw, model, usage = res.raw, res.model, res.usage
            pairs = parse_translations(raw, {s["seg_id"] for s in batch})
        except Transient as e:  # 斷網、逾時、服務忙碌：恢復後補翻
            status = f"offline: {e}"
        except Exception as e:  # 格式錯等：這批之後重試，3 次放棄
            status = f"error: {type(e).__name__}: {e}"
            if getattr(e, "usage", None):   # 拒答、沒有正常結束：也有計費
                model, usage = getattr(e, "model", None) or model, e.usage
            log.warning("翻譯失敗：%s", status)
        latency = int((time.perf_counter() - t0) * 1000)
        try:
            call_id = self.store.add_translate_call(t=round(self.now(), 3) if self.now else None, prompt_version=inp["prompt_version"],
                                                    model=model, input=inp, output=raw, status=status,
                                                    latency_ms=latency, usage=usage)
            self.store.add_translations(call_id, pairs)
        except Exception:
            log.exception("翻譯結果存檔失敗")
            return None
        if usage:
            self.on_usage(model, usage)
        with self._cond:
            self._error = "" if status == "ok" else status
            self._offline = status.startswith("offline:")
        if status != "ok":
            return None
        if pairs:
            self.translated += len(pairs)
            for s in batch:
                if s["seg_id"] in pairs:
                    self._done.append({"seg_id": s["seg_id"], "text": s["text"], "zh": pairs[s["seg_id"]]})
            self.publish({"type": "translations", "items": {str(k): v for k, v in pairs.items()}})
        return pairs

    def drain(self, timeout: float = 30.0) -> bool:
        """會議結束時等待翻完。逾時就放著，已翻好的都存檔了。"""
        end = time.monotonic() + timeout
        with self._cond:
            while self._pending or self._busy:
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(min(left, 0.5))
        return True

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        if self.thread is not None:
            self.thread.join(timeout=35)
        self._report()


class RecordedTranslator:
    """重播用：直接沿用來源會議已存的翻譯，不連網、不花錢。"""
    name = "recorded"
    sends_data = False

    def __init__(self, store, source_store, publish: Callable[[dict], None] | None = None):
        self.store, self.publish = store, publish or (lambda msg: None)
        self.source = source_store.translations()
        self.on_usage = lambda model, usage: None
        self.on_status = lambda **kw: None

    def start(self) -> None:
        pass

    def submit(self, seg: dict) -> None:
        zh = self.source.get(seg["seg_id"])
        if zh:
            self.store.add_translations(None, {seg["seg_id"]: zh})
            self.publish({"type": "translations", "items": {str(seg["seg_id"]): zh}})

    def status(self) -> dict:
        return {}

    def drain(self, timeout: float = 30.0) -> bool:
        return True

    def stop(self) -> None:
        pass

