"""家用版的行為在加進公司小程式版（meeting_tool/desk）前後要一模一樣。

tests/data/home_golden.json 是還沒有任何小程式版的程式時用這個檔錄下來的。之後每次改到共用的檔案
（server.py、index.html、build.py、summary.py、ask.py、dest.py、export.py、whisper_asr.py、segmenter.py……），
這裡都要照樣通過：沒有小程式版的設定時，每一個接縫都必須什麼都不做。

這裡失敗，代表家用版的行為變了。請先找出是哪個接縫沒有擋好，不要重錄標準答案讓它通過。
真的要改家用版的行為時才重錄：

    MEETING_TOOL_GOLDEN_OUT=<另一個檔> pytest tests/test_desk_home_identity.py

會把這次算出來的值寫到那個檔（旁邊另有一個 .detail.json，是雜湊之前的完整內容，方便比對是哪裡變了），
不會自己蓋掉 tests/data/home_golden.json。

比的東西：
1. 一場固定的家用會議從頭到尾：音檔模擬收音、音量切句、家用的假辨識器（不送出資料）、照劇本回答的假 Claude。
   會議資料的欄位、每一句逐字稿、每一次送給模型的輸入、面板拿到的完整畫面、匯出的文字、會後摘要、補做辨識。
   時間是一步一步推的假時鐘（每步 0.1 秒，等每條執行緒都做完才推下一步），所以每次跑的結果完全相同。
2. 家用的路由表、GET / 的內容和標頭、幾個 API 的回覆。
3. server.main([])：印出來的兩行、create_app 收到的參數。
4. 提問帶多少逐字稿、幻聽過濾、辨識失敗時記下的錯誤、「送到哪裡」的判斷：各一張表。

不連網、不載入模型、不碰真的資料夾；連接埠只是數字（main 那個測試綁的是系統配的臨時連接埠）。
"""
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import threading
import time
import wave
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import uvicorn
from fastapi.testclient import TestClient

from meeting_tool import ask as ask_mod
from meeting_tool import capture, dest
from meeting_tool import live as live_mod
from meeting_tool import server as server_mod
from meeting_tool import store as st
from meeting_tool import summary as sm
from meeting_tool.analyzer import P3_4, LLMResult, Pipeline
from meeting_tool.asr import make_segment
from meeting_tool.capture import SR
from meeting_tool.segmenter import Segmenter
from meeting_tool.server import create_app
from meeting_tool.whisper_asr import ASRWorker, Job, check

GOLDEN = Path(__file__).resolve().parent / "data" / "home_golden.json"
OUT_ENV = "MEETING_TOOL_GOLDEN_OUT"
PORT, TOKEN = 18765, "h0me-t0ken"            # 連接埠只是數字，TestClient 不會真的綁（不是程式預設用的 8765、8766、8780）
BASE = f"http://127.0.0.1:{PORT}"
H = {"X-Token": TOKEN}
KEY = {"configured": True, "source": "keyring", "host": "api.anthropic.com"}   # 假的金鑰狀態（沒有金鑰本身）
HAIKU = "claude-haiku-5-5"
USAGE = {"input": 1200, "cache_write": 0, "cache_read": 0, "output": 80}
STARTED, ENDED = "2026-01-05T01:30:00+00:00", "2026-01-05T01:31:40+00:00"     # 固定的開始、結束時間
TABLES = ("llm_calls", "dedup_calls", "recap_calls", "ask_calls", "translate_calls")
WHY = ("家用版的行為和加入小程式版之前錄下來的不一樣（{name}）。先找出是哪個接縫沒有擋好：沒有小程式版的設定時，"
       "每個接縫都要什麼都不做。不要直接重錄 tests/data/home_golden.json。\n{diff}")


# ---- 標準答案 ----
def sha(x) -> str:
    """字串取 UTF-8 的 sha256；其他先 json.dumps(sort_keys=True)（和 analyzer.input_hash 相同的做法）。"""
    if not isinstance(x, str):
        x = json.dumps(x, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(x.encode("utf-8")).hexdigest()


def plain(x):
    """tuple → list 等等：變成和從 JSON 讀回來一樣的形狀。"""
    return json.loads(json.dumps(x, ensure_ascii=False))


def diff(want, got, path: str = "", out: list | None = None) -> list[str]:
    """兩份資料不一樣的地方（最多列 25 處）。"""
    out = [] if out is None else out
    if len(out) >= 25:
        return out
    if isinstance(want, dict) and isinstance(got, dict):
        for k in sorted(set(want) | set(got)):
            if k not in got:
                out.append(f"{path}.{k}：不見了（原本是 {json.dumps(want[k], ensure_ascii=False)[:160]}）")
            elif k not in want:
                out.append(f"{path}.{k}：多出來的（{json.dumps(got[k], ensure_ascii=False)[:160]}）")
            else:
                diff(want[k], got[k], f"{path}.{k}", out)
    elif isinstance(want, list) and isinstance(got, list) and len(want) == len(got):
        for i, (a, b) in enumerate(zip(want, got)):
            diff(a, b, f"{path}[{i}]", out)
    elif want != got:
        out.append(f"{path}：原本 {json.dumps(want, ensure_ascii=False)[:200]}，現在 {json.dumps(got, ensure_ascii=False)[:200]}")
    return out


def _merge(path: Path, name: str, value) -> None:
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data[name] = value
    path.write_bytes((json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8"))


def same_as_golden(name: str, value, detail=None) -> None:
    """這一項和加入小程式版之前錄下來的一樣。設了 MEETING_TOOL_GOLDEN_OUT 就改成把算出來的值寫到那個檔（不比對）。"""
    value = plain(value)
    out = os.environ.get(OUT_ENV)
    if out:
        _merge(Path(out), name, value)
        if detail is not None:
            _merge(Path(out + ".detail.json"), name, plain(detail))
        return
    assert GOLDEN.exists(), f"找不到 {GOLDEN}"
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert name in golden, f"{GOLDEN.name} 裡沒有 {name}"
    lines = diff(golden[name], value, name)
    assert not lines, WHY.format(name=name, diff="\n".join(lines))


def wait(cond, what: str, sec: float = 30.0):
    end = time.monotonic() + sec
    while True:
        got = cond()
        if got:
            return got
        if time.monotonic() > end:
            raise AssertionError(f"等不到：{what}")
        time.sleep(0.0005)


# ---- 固定的會議：聲音、切句、辨識、模型 ----
# 說話（200 Hz 的音）與停頓交錯：(秒數, 有沒有說話)。12 秒那一段會在第 9 秒被強制切開。
PATTERN = [(1.0, False), (3.0, True), (1.5, False), (4.0, True), (1.5, False), (3.0, True), (1.5, False), (2.5, True),
           (1.5, False), (2.0, True), (1.5, False), (3.5, True), (1.5, False), (3.0, True), (1.5, False), (12.0, True),
           (2.0, False), (3.0, True), (1.5, False), (4.0, True), (1.5, False), (3.0, True), (1.5, False), (3.5, True),
           (1.5, False), (3.0, True), (1.5, False), (4.0, True), (1.5, False), (3.0, True), (1.5, False), (2.5, True),
           (1.5, False), (3.0, True), (1.5, False), (4.0, True), (1.5, False), (3.0, True), (4.0, False)]
STOP_AT = 97.0     # 會議時間第幾秒按停止（音檔比這個長；不能剛好是某一輪分析該跑的時刻）
GOOD = {"avg_logprob": -0.2, "no_speech_prob": 0.01, "compression_ratio": 1.2, "proc_ms": 1}
BOOM = "boom"
# 辨識器照順序回這些（第幾句聲音 → 文字；BOOM 是那一句辨識失敗）
SCRIPT = [
    "今天先看示範系統的進度，上週說的匯入功能已經做完了。",
    "接下來要決定資料庫要不要換成 PostgreSQL，現在的寫入速度不太夠。",
    "We should measure the write latency before we decide anything.",
    "謝謝觀看！",                                                     # 幻聽：濾掉
    "另外 prompt 的長度也要控制，不然每一輪的 token 會太多。",
    "",                                                               # 空的：濾掉
    BOOM,                                                             # 辨識失敗：這段會後可以補做
    "部署的部分，Kubernetes 的腳本要一起更新，不然新版本上不去，這件事請第一小組在下週三之前完成。",
    "測試報告也要一起交。",
    "The agent keeps calling the same tool, so we need a retry limit.",
    "客服那邊回報匯出的檔案有亂碼，要先查是哪一個步驟出的問題。",
    "如果是編碼的問題，就統一改成 UTF-8。",
    ("好好好好好好好好好好好好", {**GOOD, "compression_ratio": 3.1}),      # 一直重複：濾掉
    "下一次會議改到星期四下午兩點。",
]


def make_audio() -> np.ndarray:
    parts = []
    for sec, on in PATTERN:
        n = int(sec * SR)
        parts.append(0.3 * np.sin(2 * np.pi * 200 * np.arange(n) / SR) if on else np.zeros(n))
    return np.concatenate(parts).astype(np.float32)


def write_wav(path: Path, audio: np.ndarray) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((audio * 32767).astype(np.int16).tobytes())


class EnergyVAD:
    """測試用的語音偵測（和 tests/test_live.py 的一樣）：每 512 個樣本一個視窗，音量夠大就算在說話。"""

    def __init__(self):
        self.rest = np.zeros(0, np.float32)

    def __call__(self, audio):
        a = np.concatenate([self.rest, audio.astype(np.float32)])
        n = len(a) // 512 * 512
        self.rest = a[n:]
        w = a[:n].reshape(-1, 512)
        return (np.sqrt((w ** 2).mean(axis=1)) > 0.05).astype(np.float32)


def seg_factory():
    return Segmenter(vad=EnergyVAD())


class HomeRecognizer:
    """家用的假辨識器：不送出資料（和真的 Breeze 一樣），照 SCRIPT 的順序回文字。"""
    name = "breeze-asr-25"
    sends_data = False
    language = "zh"
    hotwords = None

    def __init__(self):
        self.calls = 0
        self.fail: Exception | None = None      # 設了就每一句都丟這個（補做辨識失敗用）
        self.seen: list[tuple[str, str | None, int]] = []

    def __call__(self, audio):
        if self.fail is not None:
            raise self.fail
        self.calls += 1
        self.seen.append((self.language, self.hotwords, len(audio)))
        got = SCRIPT[self.calls - 1] if self.calls <= len(SCRIPT) else f"第 {self.calls} 句：這個部分下次再繼續討論。"
        if got == BOOM:
            raise RuntimeError("boom")
        return got if isinstance(got, tuple) else (got, dict(GOOD))


class HomeClaude:
    """照劇本回答的假 Claude：長得像 claude.ClaudeLLM（送出資料、Anthropic、主機是 api.anthropic.com），不會連線。"""
    name = HAIKU
    provider = "anthropic"
    sends_data = True
    client = SimpleNamespace(base_url="https://api.anthropic.com")

    def __init__(self):
        self.inputs: dict[str, list] = {"analyze": [], "dedup": [], "recap": [], "answer": []}

    def analyze(self, inp, h):
        self.inputs["analyze"].append(inp)
        seg = inp["segments"][0]
        n = len(self.inputs["analyze"])
        items = [{"block": "discussion", "text": f"「第 {seg['seg_id']} 句提到的事要怎麼決定？」", "source_seg": seg["seg_id"],
                  "project_ref": ""},
                 {"block": "knowledge", "text": f"第 {n} 輪的背景：{seg['text'][:12]}", "source_seg": seg["seg_id"], "project_ref": ""}]
        terms = [{"term": f"名詞{n}", "gloss": "測試用的名詞", "source_seg": seg["seg_id"]}]
        return LLMResult(json.dumps({"items": items, "terms": terms, "lookups": []}, ensure_ascii=False), HAIKU, dict(USAGE))

    def check_duplicates(self, inp, h):
        self.inputs["dedup"].append(inp)
        res = [{"candidate": i + 1, "reason": "", "duplicate_of": 0} for i in range(len(inp["candidates"]))]
        return LLMResult(json.dumps({"results": res}, ensure_ascii=False), HAIKU, {**USAGE, "input": 300, "output": 20})

    def recap(self, inp):
        self.inputs["recap"].append(inp)
        first = inp["segments"][0]["seg_id"]
        out = {"points": [{"text": f"第 {len(self.inputs['recap'])} 次整理：從第 {first} 句開始談進度", "source_seg": first}]}
        return LLMResult(json.dumps(out, ensure_ascii=False), HAIKU, {**USAGE, "input": 900, "output": 60})

    def answer(self, inp):
        self.inputs["answer"].append(inp)
        first = inp["transcript"][0]["seg_id"] if inp["transcript"] else 0
        out = {"answer": f"會議裡說要先量寫入的速度（seg {first}）。", "source_segs": [first]}
        return LLMResult(json.dumps(out, ensure_ascii=False), HAIKU, {**USAGE, "input": 1000, "output": 50})


class HomeTranslate:
    name = HAIKU
    provider = "anthropic"
    sends_data = True
    prompt_version = "tr-1"
    client = SimpleNamespace(base_url="https://api.anthropic.com")

    def __init__(self):
        self.inputs: list = []

    def __call__(self, inp):
        self.inputs.append(inp)
        out = [{"seg_id": s["seg_id"], "zh": f"（譯）{s['text']}"} for s in inp["segments"]]
        return LLMResult(json.dumps({"translations": out}, ensure_ascii=False), HAIKU, {**USAGE, "input": 200, "output": 40})


class HomeSummarizer:
    """假的會後摘要模型（長得像 claude.ClaudeSummarizer）。"""
    name = sm.SUMMARY_MODEL
    provider = "anthropic"
    sends_data = True
    client = SimpleNamespace(base_url="https://api.anthropic.com")

    def __init__(self):
        self.inputs: list = []

    def request(self, inp):
        return {"model": inp["model"], "effort": inp["effort"], "max_tokens": sm.MAX_TOKENS}

    def summarize(self, inp, on_progress=None):
        self.inputs.append(inp)
        if on_progress is not None:
            on_progress("writing", 12, 1.0)
        out = {"overview": [{"text": "示範系統的匯入功能已經完成", "segs": [1]}],
               "topics": [{"title": "示範系統進度", "start_seg": 1, "points": [{"text": "匯入功能做完了", "segs": [1]}]}],
               "decisions": [{"text": "先量寫入速度再決定要不要換資料庫", "certainty": "firm", "segs": [2]}],
               "todos": [{"task": "更新部署腳本", "owner": "第一小組", "due": "下週三前", "segs": [2]}],
               "open_questions": [], "marks": [], "spelling": [], "transcript_notes": []}
        return LLMResult(json.dumps(out, ensure_ascii=False), inp["model"],
                         {"input": 20000, "cache_write": 0, "cache_read": 0, "output": 6000})


class StepClock:
    """一步一步推的會議時間（每步 0.1 秒）。測試推一步、等每條執行緒都把這一步的事做完，再推下一步，
    所以每句話的時間、每輪分析看到哪些句子，每次跑都一樣（真的時鐘做不到）。

    分析（rounds）和狀態列（status）那兩條執行緒看的是另一個比較慢的時間：收音、辨識、翻譯都做完這一步之後才讓它們看到，
    每一輪分析開始時的狀態因此是固定的。speed 只是讓 capture.FileSet 等的時候睡短一點。"""
    speed = 1000.0

    def __init__(self):
        self.n = self.slow = 0
        self.file_started = threading.Event()
        self.on_capture = None          # 收音執行緒每處理完一塊就會問一次時間：這時呼叫它

    def reset(self) -> None:
        self.n = self.slow = 0

    def __call__(self) -> float:
        name = threading.current_thread().name
        if name in ("rounds", "status"):
            return self.slow / 10
        t = self.n / 10                 # 先讀時間再通知測試：測試看到通知才會推下一步
        if name.startswith("file-"):
            self.file_started.set()
        elif name == "capture" and self.on_capture is not None:
            self.on_capture()
        return t


class Meeting:
    """一個家用的伺服器加上推時間的方法。"""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.rec, self.llm, self.tr, self.summ = HomeRecognizer(), HomeClaude(), HomeTranslate(), HomeSummarizer()
        self.clock = StepClock()
        self.wav = tmp_path / "home.wav"
        write_wav(self.wav, make_audio())
        self.published: list[dict] = []
        self.app = create_app(
            PORT, TOKEN, recognizer_factory=lambda lang: self.rec,
            devices_factory=lambda sources: capture.FileSet({"sys": self.wav}),
            device_probe=lambda: {"sys": "假的喇叭", "mic": "假的麥克風"},
            clock_factory=lambda: self.clock, live_kw={"segmenter_factory": seg_factory},
            cloud_factory=lambda: (self.llm, self.tr), summarizer_factory=lambda: self.summ,
            key_status=lambda: dict(KEY), hotword_counter=lambda text: len(text.split()) * 3)
        self.state = self.app.state.app
        real = self.state.publish

        def publish(msg):
            self.published.append(msg)
            return real(msg)
        self.state.publish = publish
        self.http = TestClient(self.app, base_url=BASE)
        self.ingested = 0

    # -- 時間 --
    def started(self) -> None:
        """會議開始之後：等音檔那條執行緒記下起點（這時時間還是 0），之後才能推時間。"""
        b = self.state.built
        self.asr, self.runner, self.pipeline = b.runner.asr, b.runner, b.pipeline

        def seen():
            tr = self.asr.tracks.get("sys")
            self.ingested = tr.clock.count if tr is not None else 0
        self.clock.on_capture = seen
        assert self.clock.file_started.wait(20), "音檔沒有開始播"
        wait(lambda: "sys" in self.asr.tracks, "收音開始")

    def step(self) -> None:
        self.clock.n += 1
        k = self.clock.n
        t = k / 10
        wait(lambda: self.ingested >= k * (SR // 10), f"第 {t} 秒的聲音處理完")
        assert self.asr.worker.drain(30), "辨識沒有做完"
        assert self.pipeline.translator.drain(30), "翻譯沒有做完"
        self.clock.slow = k
        wait(lambda: t < self.runner.next_round + 3, f"第 {t} 秒該跑的分析跑完")   # 3 = analyzer.SETTLE_SEC

    def run_to(self, t: float) -> None:
        while self.clock.n < round(t * 10):
            self.step()
        wait(lambda: self.pipeline.status["meeting_t"] == round(t, 1), f"狀態列走到第 {t} 秒")

    # -- 面板的請求 --
    def get(self, path: str, **kw):
        return self.http.get(path, headers=H, **kw)

    def post(self, path: str, body=None, **kw):
        return self.http.post(path, headers=H, json=body if body is not None else {}, **kw)

    def notices(self, start: int = 0) -> list[list[str]]:
        """面板收到的通知、錯誤、警告（依先後）。"""
        return [[m["type"], m.get("message", "")] for m in self.published[start:] if m.get("type") in ("notice", "error", "warning")]


VOLATILE = ("latency_ms", "proc_ms", "elapsed", "created_at")


def norm(x, tmp: Path):
    """拿掉每次跑都不一樣的東西：花了幾毫秒、暫存資料夾的路徑。"""
    if isinstance(x, dict):
        return {k: ("<每次不同>" if k in VOLATILE else norm(v, tmp)) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [norm(v, tmp) for v in x]
    if isinstance(x, str):
        for p in (str(tmp), tmp.as_posix()):
            x = x.replace(p, "<tmp>")
    return x


def fix_times(mid: int) -> None:
    """開始、結束時間改成固定的（匯出的標題、摘要的輸入都會用到開始時間）。"""
    with closing(sqlite3.connect(st.meeting_db(mid))) as con:
        con.execute("UPDATE meta SET value = ? WHERE key = 'started_at'", (STARTED,))
        con.execute("UPDATE meta SET value = ? WHERE key = 'ended_at'", (ENDED,))
        con.commit()


def db_rows(mid: int) -> dict:
    """會議資料庫裡的東西：欄位、逐字稿、每次呼叫模型的輸入。"""
    out: dict = {"calls": {}, "inputs": {}}
    with closing(sqlite3.connect(st.meeting_db(mid))) as con:
        con.row_factory = sqlite3.Row
        out["meta"] = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM meta ORDER BY key")}
        out["segments"] = [dict(r) for r in con.execute("SELECT * FROM segments ORDER BY seg_id")]
        out["chunks"] = [[r["source"], r["transcribed"]] for r in con.execute("SELECT * FROM audio_chunks ORDER BY id")]
        out["actions"] = [[r["kind"], r["t"], r["payload"]] for r in con.execute("SELECT * FROM user_actions ORDER BY id")]
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        out["tables"] = sorted(tables)
        for table in TABLES:
            rows, inputs = [], []
            for r in con.execute(f"SELECT * FROM {table} ORDER BY id"):
                inp = json.loads(r["input"])
                h = sha(inp)
                if "input_hash" in r.keys():
                    assert r["input_hash"] == h
                keys = r.keys()
                rows.append([r["round_t"] if "round_t" in keys else r["t"] if "t" in keys else None,
                             r["status"], r["model"] if "model" in keys else "", h[:16]])
                inputs.append(inp)
            out["calls"][table], out["inputs"][table] = rows, inputs
    return out


def clean_export(text: str) -> str:
    """匯出的文字裡，日期和幾點幾分換成固定的字（看的是這台電腦的時區和匯出的時刻）。會議裡第幾分幾秒不動。"""
    text = re.sub(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", "<日期>", text)
    text = re.sub(r"（\d{1,2}/\d{1,2} \d{1,2}:\d{2}）", "（<時間>）", text)
    return re.sub(r"(<日期>[^\n]{0,12}?)\d{1,2}:\d{2}(–\d{1,2}:\d{2})?", r"\1<時刻>", text)


# ==== 1. 固定的家用會議，從開始到會後 ====
def test_home_meeting_is_what_it_was(tmp_path, monkeypatch):
    m = Meeting(tmp_path)
    got: dict = {}
    detail: dict = {}

    # 家用的面板選「company」這種分析：照舊拒絕
    r = m.post("/api/live/start", {"title": "x", "sources": ["sys"], "analysis": "company"})
    got["analysis_company"] = [r.status_code, r.json()]

    start = {"title": "系統週會", "language": "zh", "sources": ["sys"], "glossary": "llm", "analysis": "claude",
             "terms": ["Kubernetes", "PostgreSQL"]}
    r = m.post("/api/live/start", start)
    assert r.status_code == 200, r.text
    mid = r.json()["meeting_id"]
    got["start"] = r.json()
    m.started()

    m.run_to(40.0)
    got["mark"] = m.post("/api/mark", {"note": "  要追蹤  資料庫 "}).json()
    m.run_to(70.0)
    r = m.post("/api/ask", {"text": "資料庫要換成什麼？"})
    assert r.status_code == 200, r.text
    assert m.pipeline.asker.drain(30)
    live_snap = m.get("/api/snapshot").json()
    got["live_status_keys"] = sorted(live_snap["status"])
    first_item = live_snap["items"][0]["id"] if live_snap["items"] else None
    got["hide"] = [m.post("/api/action", {"kind": "hide_item", "payload": {"item_id": first_item}}).status_code]
    m.run_to(STOP_AT)
    assert m.post("/api/stop").json() == {"ok": True}
    wait(lambda: not m.state.thread.is_alive(), "會議結束")
    fix_times(mid)

    # ---- 會議資料 ----
    rows = db_rows(mid)
    meta = rows["meta"]
    got["meta_keys"] = sorted(meta)
    got["meta_keys_sha"] = sha(sorted(meta))
    got["meta"] = norm(meta, tmp_path)
    got["tables"] = rows["tables"]
    got["segments"] = [[s["seg_id"], s["source"], s["t_start"], s["t_end"], s["kind"], s["cut_reason"], s["dup_of"], s["text"]]
                       for s in rows["segments"]]
    got["chunks"] = rows["chunks"]
    got["actions"] = rows["actions"]
    got["calls"] = rows["calls"]
    detail["inputs"] = rows["inputs"]
    got["recognizer_saw"] = [[lang, hw] for lang, hw, _ in m.rec.seen[:1]] + [len(m.rec.seen)]
    filtered = (st.meeting_db(mid).parent / "asr_filtered.jsonl").read_text(encoding="utf-8").splitlines()
    got["filtered"] = [[json.loads(x)["reason"], json.loads(x)["text"]] for x in filtered]
    got["notices_live"] = norm(m.notices(), tmp_path)
    assert "asr_dest" not in meta and "desk" not in meta and "site" not in meta

    # ---- 面板拿到的完整畫面（剛結束）、匯出 ----
    snap = norm(m.get("/api/snapshot").json(), tmp_path)
    assert "desk" not in snap and "asr_dest" not in snap["status"] and "asr_dest" not in snap["meta"]
    got["snapshot_keys"] = sorted(snap)
    got["status_keys"] = sorted(snap["status"])
    got["status"] = snap["status"]
    got["after"] = snap["after"]
    got["snapshot_sha"] = sha(snap)
    detail["snapshot"] = snap
    got["unfinished"] = norm(m.get("/api/unfinished").json(), tmp_path)

    from meeting_tool import export as ex
    text = ex.render_markdown(mid, items=True, tz=timezone.utc, now=datetime(2026, 1, 5, 3, 0, tzinfo=timezone.utc))
    got["export_sha"] = sha(text)
    detail["export"] = text
    r = m.get(f"/api/meetings/{mid}/export", params={"items": 1})
    got["export_http"] = [r.status_code, clean_export(r.json()["name"]), sha(clean_export(r.json()["text"]))]
    detail["export_http"] = clean_export(r.json()["text"])

    # ---- 補做辨識：先失敗一次，再成功----
    passed: list = []
    real_recover = live_mod.recover

    def recover(store, folder, rec, **kw):
        passed.append(rec)
        return real_recover(store, folder, rec, **kw)
    monkeypatch.setattr(live_mod, "recover", recover)
    at = at_summary = len(m.published)
    m.rec.fail = RuntimeError("顯示卡記憶體不夠")
    assert m.post("/api/recover", {"meeting_id": mid}).status_code == 200
    wait(lambda: m.state.recovering is None, "補做辨識（失敗的那次）結束")
    m.rec.fail = None
    got["recover_failed"] = norm(m.notices(at), tmp_path)
    at = len(m.published)
    assert m.post("/api/recover", {"meeting_id": mid}).status_code == 200
    wait(lambda: m.state.recovering is None, "補做辨識結束")
    got["recover_ok"] = norm(m.notices(at), tmp_path)
    assert passed == [m.rec, m.rec]            # 交給 live.recover 的就是那個辨識器本身，沒有包一層
    fix_times(mid)
    after = db_rows(mid)
    got["recover_segments"] = [[s["seg_id"], s["t_start"], s["t_end"], s["kind"], s["text"]] for s in after["segments"]
                               if s["seg_id"] > len(rows["segments"]) or s["kind"] != "final"]
    got["recover_calls"] = {t: after["calls"][t][len(rows["calls"][t]):] for t in TABLES}
    got["recover_meta_keys"] = sorted(set(after["meta"]) - set(meta))
    got["recover_chunks"] = after["chunks"]
    detail["recover_inputs"] = {t: after["inputs"][t][len(rows["inputs"][t]):] for t in TABLES}
    got["unfinished_after"] = m.get("/api/unfinished").json()

    # ---- 會後摘要：估算、產生----
    est = m.get(f"/api/meetings/{mid}/summary/estimate")
    assert est.status_code == 200, est.text
    est = est.json()
    got["estimate"] = norm(est, tmp_path)
    r = m.post(f"/api/meetings/{mid}/summary", {"note": "", "content_hash": est["content_hash"], "consent": False,
                                               "host": est["host"], "model": est["model"]})
    assert r.status_code == 202, r.text
    got["summary_start"] = [r.status_code, sorted(r.json())]
    wait(lambda: m.state.summary_job is None, "會後摘要做完")
    got["summary_job"] = [[j["job"][k] for k in ("meeting_id", "state", "phase", "host", "model")]
                          for j in m.published[at_summary:] if j.get("type") == "summary_job" and j.get("job")]
    inp = m.summ.inputs[0]
    got["summary_input"] = {"keys": sorted(inp), "model": inp["model"], "effort": inp["effort"], "sha": sha(inp)}
    detail["summary_input"] = inp
    assert est["model"] == "claude-opus-5-5" and inp["effort"] == "medium"

    # ---- 開啟這場舊會議：完整畫面、匯出（含摘要）----
    assert m.post("/api/open", {"meeting_id": mid}).status_code == 200
    view = norm(m.get("/api/snapshot").json(), tmp_path)
    assert "desk" not in view and "asr_dest" not in view["status"]
    got["view_keys"] = sorted(view)
    got["view_status"] = view["status"]
    got["view_after"] = view["after"]
    summary = view["summary"] or {}
    got["view_summary_keys"] = sorted(summary)
    view["summary"] = {k: v for k, v in summary.items() if k not in ("created_at", "at")}
    got["view_sha"] = sha(view)
    detail["view"] = view
    text = ex.render_markdown(mid, items=True, tz=timezone.utc, now=datetime(2026, 1, 5, 3, 0, tzinfo=timezone.utc))
    got["export_final_sha"] = sha(clean_export(text))
    detail["export_final"] = clean_export(text)
    r = m.get(f"/api/meetings/{mid}/export", params={"part": "summary"})
    got["export_summary"] = [r.status_code, sha(clean_export(r.json().get("text", "")))]
    got["meetings"] = norm(m.get("/api/meetings").json(), tmp_path)
    got["model_calls"] = {k: len(v) for k, v in m.llm.inputs.items()} | {"translate": len(m.tr.inputs), "summary": len(m.summ.inputs)}

    same_as_golden("meeting", got, detail)


# ==== 2. 家用伺服器給面板的東西 ====
def home_app():
    """家用的伺服器，來源全部用預設的（都被 conftest 的圍欄擋著，這裡的請求不會用到），只換掉金鑰狀態。"""
    return create_app(PORT, TOKEN, key_status=lambda: dict(KEY))


def strip_scripts(html: str) -> str:
    """面板的 HTML 和 CSS：<script> 整段拿掉（程式的行為由 tests/js 管）。"""
    return re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE)


def test_home_routes_are_the_same_table():
    """家用的路由一個都不多、一個都不少（小程式版多出來的路由只能在有小程式版設定時才加）。"""
    app = home_app()
    table = sorted(f"{'/'.join(sorted(getattr(r, 'methods', None) or ['WS']))} {r.path}" for r in app.routes)
    same_as_golden("routes", table)


def test_home_index_is_the_file_on_disk_with_the_same_headers():
    http = TestClient(home_app(), base_url=BASE)
    r = http.get("/")
    disk = server_mod.INDEX.read_text(encoding="utf-8")
    assert r.status_code == 200
    assert r.content == disk.encode("utf-8")                      # 一個位元組都沒有動（沒有塞進任何標記）
    assert "data-desk" not in r.text[:r.text.index("<head")] and "data-company" not in r.text[:r.text.index("<head")]
    headers = {k: v for k, v in sorted(r.headers.items()) if k != "content-length"}
    same_as_golden("index_headers", headers)


def test_home_page_static_html_and_css_did_not_change():
    """家用頁面會畫出來的 HTML 和 CSS 不改；小程式版才有的東西由程式在 DESK 時建立或修改。
    這裡失敗代表 index.html 的 <script> 以外有東西變了。"""
    disk = server_mod.INDEX.read_text(encoding="utf-8")
    assert disk.count("<script") == disk.count("</script>") >= 1
    same_as_golden("index_static_sha", sha(strip_scripts(disk)))


def test_home_api_replies_are_the_same(tmp_path):
    http = TestClient(home_app(), base_url=BASE)
    calls = [
        ("GET", "/api/snapshot", None, H),
        ("GET", "/api/snapshot", None, {}),                                  # 沒有通行碼
        ("GET", "/api/snapshot", None, {"X-Token": "wrong"}),
        ("GET", "/api/snapshot", None, {**H, "Origin": "https://evil.example"}),
        ("GET", "/", None, {"Origin": "https://evil.example"}),
        ("GET", "/", None, {"Host": "evil.example"}),
        ("GET", "/api/key", None, H),
        ("GET", "/api/meetings", None, H),
        ("GET", "/api/unfinished", None, H),
        ("GET", "/api/glossaries", None, H),
        ("GET", "/api/remote/token", None, {"X-Remote": "1"}),
        ("GET", "/remote.js", None, {}),
        ("GET", "/recorder.js", None, {}),
        ("GET", "/rec-worklet.js", None, {}),
        ("GET", "/pc-capture.js", None, {}),
        ("GET", "/api/room/state", None, H),
        ("GET", "/api/desk", None, H),
        ("POST", "/api/terms/check", {"terms": ["Kubernetes", " PostgreSQL "]}, H),
        ("POST", "/api/ask", {"text": "現在在講什麼？"}, H),
        ("POST", "/api/mark", {"note": ""}, H),
        ("POST", "/api/stop", {}, H),
        ("POST", "/api/live/start", {"analysis": "company", "sources": ["sys"]}, H),
        ("POST", "/api/live/start", {"analysis": "desk", "sources": ["sys"]}, H),
        ("POST", "/api/live/start", {"language": "jp"}, H),
        ("POST", "/api/live/start", {"sources": ["room"]}, H),
        ("POST", "/api/live/start", {"analysis": "none", "sources": ["sys"], "screen_send": True}, H),
        ("GET", "/api/meetings/999/summary/estimate", None, H),
        ("GET", "/api/meetings/999/export", None, H),
        ("POST", "/api/recover", {"meeting_id": 999}, H),
        ("POST", "/api/open", {"meeting_id": 999}, H),
    ]
    out = []
    for method, path, body, headers in calls:
        r = http.request(method, path, json=body, headers=headers)
        try:
            data = norm(r.json(), tmp_path)
        except ValueError:
            data = sha(r.text)[:16] if r.status_code == 200 else r.text[:200]
        if path == "/api/terms/check":    # 這裡沒有注入算 token 的假函式（真的要讀辨識模型的檔，被圍欄擋住）：只看形狀
            data = sorted(data)
        sent = sorted(k for k in headers if k != "X-Token")
        sent += [] if "X-Token" not in headers else ["通行碼"] if headers["X-Token"] == TOKEN else ["錯的通行碼"]
        out.append([method, path, body, sent, r.status_code, data])
    same_as_golden("api", out)


def test_home_cloud_failure_and_consent_sentences(tmp_path):
    """Claude 不能用的時候、開會時沒連網的會議要產生摘要的時候：回給面板的句子和以前一樣。"""
    def no_key():
        raise RuntimeError("沒有設定 Claude 的金鑰")
    app = create_app(PORT, TOKEN, key_status=lambda: dict(KEY), cloud_factory=no_key, summarizer_factory=HomeSummarizer,
                     recognizer_factory=lambda lang: HomeRecognizer())
    http = TestClient(app, base_url=BASE)
    out = {}
    r = http.post("/api/live/start", headers=H, json={"title": "x", "sources": ["sys"], "analysis": "claude"})
    out["no_cloud"] = [r.status_code, r.json()]
    # 一場開會時沒有連網的會議（直接寫進資料庫）
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    try:
        for k, v in (("title", "不連網的會議"), ("mode", "live"), ("llm", "none"), ("language", "zh"), ("asr", "breeze-asr-25"),
                     ("started_at", STARTED), ("ended_at", ENDED), ("asr_complete", "1")):
            s.set_meta(k, v)
        for i in range(1, 13):
            s.add_segment(make_segment(i, "sys", i * 10.0, i * 10.0 + 6, f"第 {i} 句：這一段在討論示範系統下一版要做的功能和時程。"))
    finally:
        s.close()
    est = http.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
    out["estimate"] = norm(est, tmp_path)
    body = {"note": "", "content_hash": est["content_hash"], "consent": False, "host": est["host"], "model": est["model"]}
    r = http.post(f"/api/meetings/{mid}/summary", headers=H, json=body)
    out["no_consent"] = [r.status_code, r.json()]
    r = http.post(f"/api/meetings/{mid}/summary", headers=H, json={**body, "host": "gw.example.internal"})
    out["other_host"] = [r.status_code, r.json()]
    r = http.post(f"/api/meetings/{mid}/summary", headers=H, json={**body, "consent": True})
    out["with_consent"] = [r.status_code, r.json()]
    wait(lambda: app.state.app.summary_job is None, "會後摘要做完")
    view = http.get(f"/api/meetings/{mid}/export", headers=H, params={"part": "summary"})
    out["export_summary"] = [view.status_code, sha(clean_export(view.json().get("text", "")))]
    with closing(sqlite3.connect(st.meeting_db(mid))) as con:
        con.row_factory = sqlite3.Row
        rows = [dict(r) for r in con.execute("SELECT * FROM summary_calls ORDER BY id")]
    out["summary_calls"] = [[r.get("status"), r.get("model"), r.get("origin", "<沒有這一欄>")] for r in rows]
    out["summary_call_columns"] = sorted(rows[0]) if rows else []
    same_as_golden("sentences", out)


class NoWindows:
    """假的畫面擷取：沒有任何視窗（真的會去列這台電腦的視窗，被圍欄擋著）。"""

    def windows(self) -> list:
        return []


def test_home_routes_that_the_desk_version_refuses_still_answer(tmp_path):
    """小程式版擋掉的每一類路由（重播、釘選檔案、專案資料夾、畫面、手機收音），在家用的伺服器上回的和以前一樣：
    小程式版的那張「不能用」的表只在有小程式版設定時才看。"""
    app = create_app(PORT, TOKEN, key_status=lambda: dict(KEY), screen_capture=NoWindows())
    http = TestClient(app, base_url=BASE)
    calls = [
        ("POST", "/api/replay", {"meeting_id": 999}),
        ("POST", "/api/pins/check", {"files": []}),
        ("POST", "/api/project/check", {"path": ""}),
        ("GET", "/api/projects", None),
        ("POST", "/api/project/delete", {"id": "nope"}),
        ("GET", "/api/screen/windows", None),
        ("POST", "/api/screen/preview/drop", {}),
        ("POST", "/api/screen/stop", {}),
        ("GET", "/api/screens/1", None),
        ("POST", "/api/room/abandon", {}),
    ]
    out = []
    for method, path, body in calls:
        r = http.request(method, path, json=body, headers=H)
        try:
            data = norm(r.json(), tmp_path)
        except ValueError:
            data = r.text[:200]
        out.append([method, path, body, r.status_code, data])
        assert not (r.status_code == 403 and "小程式版" in r.text), (path, r.text)
    same_as_golden("home_denied_at_desk", out)


class BrokenSummarizer(HomeSummarizer):
    """會後摘要失敗的兩種：呼叫模型時丟一般的例外（summary.run_summary 會接住、存成一筆失敗的紀錄）；
    存紀錄之前就丟（run_summary 接不住，伺服器的工作執行緒接）。"""

    def __init__(self, where: str):
        super().__init__()
        self.where = where

    def summarize(self, inp, on_progress=None):
        if self.where == "call":
            raise RuntimeError("boom 呼叫失敗")
        return super().summarize(inp, on_progress=on_progress)

    def request(self, inp):
        if self.where == "store":
            raise RuntimeError("boom 存不進去")
        return super().request(inp)


@pytest.mark.parametrize("where", ["call", "store"])
def test_home_summary_failure_keeps_the_class_name_in_the_message(tmp_path, where):
    """家用的會後摘要因為一般的例外失敗：面板收到的訊息、存下來的狀態都帶著例外的類別名稱（「error: RuntimeError: …」）。
    小程式版把自己的錯誤寫成整句話（不帶類別名稱）的那個接縫，不能動到這裡。"""
    app = create_app(PORT, TOKEN, key_status=lambda: dict(KEY), summarizer_factory=lambda: BrokenSummarizer(where),
                     recognizer_factory=lambda lang: HomeRecognizer())
    state = app.state.app
    pushed, publish = [], state.publish

    def keep(message):
        pushed.append(json.loads(json.dumps(message, ensure_ascii=False, default=str)))
        return publish(message)
    state.publish = keep
    http = TestClient(app, base_url=BASE)
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    try:
        for k, v in (("title", "摘要會失敗的會議"), ("mode", "live"), ("llm", HAIKU), ("language", "zh"),
                     ("asr", "breeze-asr-25"), ("started_at", STARTED), ("ended_at", ENDED), ("asr_complete", "1"),
                     ("dest", json.dumps({"provider": "anthropic", "host": "api.anthropic.com", "model": HAIKU}))):
            s.set_meta(k, v)
        for i in range(1, 13):
            s.add_segment(make_segment(i, "sys", i * 10.0, i * 10.0 + 6, f"第 {i} 句：這一段在討論示範系統下一版要做的功能和時程。"))
    finally:
        s.close()
    est = http.get(f"/api/meetings/{mid}/summary/estimate", headers=H).json()
    r = http.post(f"/api/meetings/{mid}/summary", headers=H,
                  json={"note": "", "content_hash": est["content_hash"], "consent": True, "host": est["host"], "model": est["model"]})
    assert r.status_code == 202, r.text
    wait(lambda: state.summary_job is None, "會後摘要的工作結束")
    jobs = [m["job"] for m in pushed if m.get("type") == "summary_job" and m.get("job")]
    failed = [j for j in jobs if j.get("state") == "failed"]
    with closing(sqlite3.connect(st.meeting_db(mid))) as con:
        rows = [list(r) for r in con.execute("SELECT status, model FROM summary_calls ORDER BY id")]
    # （「產生中」那幾則推送和工作執行緒誰先誰後不一定，不放進比對）
    got = {"job_message": [j.get("message") for j in failed],
           "stored": rows, "summary_pushed": [((m.get("summary") or {}).get("last_error") or {}).get("status")
                                              for m in pushed if m.get("type") == "summary"]}
    assert got["job_message"] and all(x.startswith("error: RuntimeError: boom") for x in got["job_message"])
    same_as_golden(f"summary_failure_{where}", got)


class FakeClaudeClient:
    """假的 Anthropic 用戶端：不連網，記下收到什麼，回一個認得出來的東西。"""

    def __init__(self):
        self.seen: list = []
        self.messages = self

    def with_options(self, **kw):
        self.seen.append(["with_options", kw])
        return self

    def create(self, **kw):
        self.seen.append(["create", kw])
        return "假的回覆"


def test_home_claude_door_is_open_without_any_marker(tmp_path):
    """家用（沒有 server.json、沒有小程式版的設定）：通往 Claude 的那道門（server_config.forbid_claude）什麼都不做，
    claude.py 照常把請求交給用戶端。這裡的用戶端是假的，不連網、不讀金鑰。"""
    from meeting_tool import claude, server_config
    assert server_config.forbid_claude() is None
    client = FakeClaudeClient()
    got = claude._create(client, 12.5, model=HAIKU, max_tokens=5)
    same_as_golden("claude_door", {"returned": got, "seen": client.seen})
    desk_config = importlib.util.find_spec("meeting_tool.desk.config")
    if desk_config is not None:                       # 問過這道門之後，小程式版的設定資料夾還是沒有被建出來
        from meeting_tool.desk import config
        assert not Path(config.DEFAULT_DIR).exists()


def test_home_stream_vad_borrows_the_model_from_faster_whisper(monkeypatch):
    """家用的語音偵測（StreamVAD() 不帶參數）：向 faster-whisper 借它內附的模型，一次，原樣拿來用。
    這裡把 faster_whisper 換成假的模組，不載入真的模型。"""
    import sys
    import types

    from meeting_tool.segmenter import WIN, StreamVAD

    asked = []

    class Session:
        def run(self, names, feed):
            asked.append(("run", sorted(feed), feed["input"].shape))
            return np.full((feed["input"].shape[0], 1), 0.25, np.float32), feed["h"], feed["c"]
    session = Session()
    pkg, vad = types.ModuleType("faster_whisper"), types.ModuleType("faster_whisper.vad")
    pkg.__path__ = []                                  # 當成套件：from faster_whisper.vad import … 才會去找子模組
    vad.get_vad_model = lambda: asked.append("get_vad_model") or SimpleNamespace(session=session)
    pkg.vad = vad
    monkeypatch.setitem(sys.modules, "faster_whisper", pkg)
    monkeypatch.setitem(sys.modules, "faster_whisper.vad", vad)
    v = StreamVAD()
    assert v.session is session and asked == ["get_vad_model"]
    out = v(np.zeros(WIN * 3 + 7, np.float32))
    assert out.tolist() == [0.25, 0.25, 0.25] and len(v.rest) == 7
    assert asked[1:] == [("run", ["c", "h", "input"], (3, WIN + 64))]
    seg = Segmenter()                                  # 切句的程式預設也是用同一個方式拿
    assert asked.count("get_vad_model") == 2 and seg is not None


# ==== 3. python -m meeting_tool.server（沒有任何參數）====
def test_home_main_prints_the_two_home_lines(monkeypatch, capsys, tmp_path):
    """家用的啟動：要的是 8765（這裡換成系統配的臨時連接埠，不會真的去綁 8765），印出面板網址和那一行說明，
    create_app 收到的參數和以前一樣（沒有 desk）。"""
    asked, made, ran = [], [], []
    real_bind, real_create = server_mod.bind_port, server_mod.create_app

    def bind_port(port):
        asked.append(port)
        return real_bind(0)

    def fake_create(*a, **kw):
        made.append((a, dict(kw)))
        return real_create(*a, **kw)

    class Config:
        def __init__(self, app, **kw):
            ran.append(("config", kw))

    class Server:
        def __init__(self, config):
            pass

        def run(self, sockets=None):
            ran.append(("run", [s.getsockname()[0] for s in sockets]))
    monkeypatch.setattr(server_mod, "bind_port", bind_port)
    monkeypatch.setattr(server_mod, "create_app", fake_create)
    monkeypatch.setattr(uvicorn, "Config", Config)
    monkeypatch.setattr(uvicorn, "Server", Server)
    data_before = os.environ.get("MEETING_TOOL_DATA")
    server_mod.main([])
    out, err = capsys.readouterr()
    assert asked == [8765] and err == ""
    assert len(made) == 1
    args, kw = made[0]
    if kw.get("desk", "x") is None:      # 多帶一個 desk=None 等於沒帶
        del kw["desk"]
    assert args == (8765,) and kw == {"remote": None}
    assert os.environ.get("MEETING_TOOL_DATA") == data_before
    lines = [re.sub(r"#token=\S+", "#token=<通行碼>", x) for x in out.splitlines()]
    same_as_golden("main", {"lines": lines, "uvicorn": ran})


# ==== 4. 幾張表 ====
class AskProbe(HomeClaude):
    """只記下每次提問送出的內容。"""

    def __init__(self):
        super().__init__()
        self.asks: list = []

    def answer(self, inp):
        self.asks.append(inp)
        return LLMResult(json.dumps({"answer": "好", "source_segs": []}, ensure_ascii=False), HAIKU, dict(USAGE))


@pytest.mark.parametrize("fixed", [0, 1, 9_999, 10_000, 25_000, 39_900, 40_000, 40_001, 45_000, 80_000])
def test_home_ask_budget_is_the_old_formula(tmp_path, fixed):
    """提問帶多少逐字稿：min(50000, max(10000, 50000 − 釘選檔案的 token 數))，從最新的往前取。"""
    assert (ask_mod.TRANSCRIPT_CHARS, ask_mod.MIN_TRANSCRIPT) == (50_000, 10_000)
    want = min(50_000, max(10_000, 50_000 - fixed))
    s = st.Store(tmp_path / "ask.db")
    try:
        llm = AskProbe()
        p = Pipeline(s, llm, version=P3_4)
        for i in range(1, 601):       # 600 句、每句 100 個字：一共 6 萬字
            s.add_segment(make_segment(i, "sys", float(i), i + 0.5, f"{i:04d}" + "字" * 96))
        if fixed:
            p.pins = [{"tokens": fixed, "name": "a.md", "sha": "0" * 64, "ref": "pin:1"}]
        asker = ask_mod.Asker(s, p, llm, title="例會")
        asker.ask("問題")
        assert asker.drain(20)
        inp = llm.asks[0]
        got = sum(len(x["text"]) for x in inp["transcript"])
        assert got == want // 100 * 100 and inp["truncated"] is True
        assert inp["transcript"][-1]["seg_id"] == 600 and inp["transcript"][0]["seg_id"] == 600 - got // 100 + 1
        assert inp["prompt_version"] == "qa-5"
    finally:
        s.close()


CHECK_CASES = [
    ("大家好，今天開會。", GOOD, 3.0, "zh"),
    ("", GOOD, 3.0, "zh"),
    ("  。 ！", GOOD, 3.0, "zh"),
    ("謝謝觀看", GOOD, 2.0, "zh"),
    ("謝謝觀看！下次見", GOOD, 2.0, "zh"),
    ("謝謝觀看這一段影片之後我們來討論", GOOD, 4.0, "zh"),
    ("Thanks for watching!", GOOD, 2.0, "en"),
    ("字幕由 Amara.org 社群提供", GOOD, 2.0, "zh"),
    ("請不吝點贊 訂閱 轉發 打賞支持明鏡與點點欄目", GOOD, 4.0, "zh"),
    ("好好好好好好好好", {**GOOD, "compression_ratio": 2.5}, 3.0, "zh"),
    ("好好好好好好好好", {**GOOD, "compression_ratio": 2.4}, 3.0, "zh"),
    ("嗯", {**GOOD, "no_speech_prob": 0.7, "avg_logprob": -0.8}, 3.0, "zh"),
    ("嗯", {**GOOD, "no_speech_prob": 0.7, "avg_logprob": -0.6}, 3.0, "zh"),
    ("嗯", {**GOOD, "no_speech_prob": 0.5, "avg_logprob": -0.9}, 3.0, "zh"),
    ("對", {**GOOD, "avg_logprob": -1.2}, 0.8, "zh"),
    ("對", {**GOOD, "avg_logprob": -1.2}, 1.0, "zh"),
    ("對", {**GOOD, "avg_logprob": -0.9}, 0.8, "zh"),
    ("好 OK", GOOD, 1.2, "en"),
    ("好 OK", GOOD, 1.5, "en"),
    ("好 OK", GOOD, 1.2, "zh"),
    ("OK then", GOOD, 1.2, "en"),
    ("We agree. 我們同意這個做法，下週開始。", GOOD, 5.0, "en"),
]


def test_home_hallucination_filter_gives_the_same_reasons():
    same_as_golden("check", [[text, dur, lang, check(text, dict(info), dur, lang)] for text, info, dur, lang in CHECK_CASES])


def test_home_worker_error_stays_after_a_good_sentence():
    """家用的辨識器丟例外一次、之後成功：worker.error 是「RuntimeError: boom」，而且一直留著（今天就是這樣）。"""
    n = [0]
    results, failed = [], []

    def recognize(audio):
        n[0] += 1
        if n[0] == 2:
            raise RuntimeError("boom")
        return f"第 {n[0]} 句", dict(GOOD)
    recognize.sends_data = False
    worker = ASRWorker(recognize, lambda job, text, info: results.append([job.t_start, text]), lambda job: failed.append(job.t_start))
    seen = []
    try:
        for i in range(1, 5):
            worker.submit(Job("sys", np.zeros(SR, np.float32), float(i), i + 1.0, "pause", i * SR, (i + 1) * SR))
            assert worker.drain(20)
            seen.append(worker.error)
    finally:
        worker.stop()
    same_as_golden("worker", {"error_after_each": seen, "results": results, "failed": failed, "done_jobs": worker.done_jobs})


def test_home_destination_rules_are_the_same():
    """「這場的內容送到哪裡」的判斷（meeting_tool/dest.py）：家用的紀錄，結果和以前一樣。"""
    anthropic = SimpleNamespace(name=HAIKU, provider="anthropic", sends_data=True, client=SimpleNamespace(base_url="https://api.anthropic.com"))
    proxy = SimpleNamespace(name=HAIKU, provider="anthropic", sends_data=True, client=SimpleNamespace(base_url="https://proxy.example/v1"))
    no_client = SimpleNamespace(name=HAIKU, provider="anthropic", sends_data=True)
    local = SimpleNamespace(name="none", sends_data=False)
    models = {"anthropic": anthropic, "proxy": proxy, "no_client": no_client, "local": local, "none": None}
    metas = {
        "anthropic": {"llm": HAIKU, "dest": json.dumps({"provider": "anthropic", "host": "api.anthropic.com", "model": HAIKU})},
        "other_host": {"llm": HAIKU, "dest": json.dumps({"provider": "anthropic", "host": "proxy.example", "model": HAIKU})},
        "broken_json": {"llm": HAIKU, "dest": "{not json"},
        "not_a_dict": {"llm": HAIKU, "dest": "[1, 2]"},
        "legacy_claude": {"llm": "claude-haiku-4-5"},
        "legacy_other": {"llm": "gpt-x"},
        "offline": {"llm": "none"},
        "empty": {},
    }
    out: dict = {"of": {k: dest.of(v) for k, v in models.items()}, "recorded": {}, "label": {}, "same": {}, "require": {},
                 "needs_consent": {}}
    for name, meta in metas.items():
        rec = dest.recorded(meta)
        out["recorded"][name] = rec
        out["label"][name] = dest.label(rec)
        out["needs_consent"][name] = sm.needs_consent(meta, "api.anthropic.com")
        for mname, model in models.items():
            out["same"][f"{name}/{mname}"] = dest.same(rec, dest.of(model))
            try:
                dest.require_same(meta, model)
                out["require"][f"{name}/{mname}"] = None
            except dest.DestMismatch as e:
                out["require"][f"{name}/{mname}"] = str(e)
    for d in list(out["of"].values()) + list(out["recorded"].values()):
        assert d is None or "origin" not in d            # 家用的紀錄沒有 origin 這一欄
    same_as_golden("dest", out)


def test_this_pc_is_not_a_desk_pc_in_tests(tmp_path):
    """跑測試的電腦在測試裡沒有小程式版的設定：present() 是 False，問了也不會建立資料夾。"""
    from meeting_tool.desk import config
    folder = Path(config.DEFAULT_DIR)
    assert tmp_path in folder.parents
    assert config.present() is False
    assert not folder.exists()
