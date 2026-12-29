"""畫面擷取的迴歸測試：每一條修正都有一個測試，重現原本的問題。

全部用假的來源、假的模型，不抓真的螢幕、不連網。
"""
import json
import queue
import sqlite3
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from meeting_tool import screen as screen_mod
from meeting_tool import store as st
from meeting_tool.analyzer import P3_4, P3_6, LLMResult, Pipeline, Transient, screen_guard
from meeting_tool.build import build
from meeting_tool.claude import ClaudeLLM
from meeting_tool.live import PAUSE, CaptureBusy, LiveASR, LiveRunner
from meeting_tool.pins import prose_secret, redact
from meeting_tool.replay import compare_items, run_replay
from meeting_tool.screen import COVERED_NOTE, ScreenControl, ScreenFiles, encode, shrink

from test_analysis import FakeClient, ScriptLLM, data_dir  # noqa: F401
from test_screen import RefLLM, Steps, page


# ---- 存不了檔、編碼失敗：和抓不到一樣算次數，狀態列看得到，恢復後清掉 ----
def test_save_failure_shows_error_marks_lost_and_recovers(tmp_path):
    x = Steps(tmp_path)
    x.run(3, page=1)
    assert [k[1] for k in x.kinds()] == ["shot"]
    real, calls = x.files.save, []

    def full(data, media):
        calls.append(1)
        raise OSError(28, "No space left on device")
    x.files.save = full
    seen = []
    for _ in range(40):                                # 換頁，但存不了
        x.run(1, page=2)
        seen.append(x.w.state)
    assert x.w.state == "error" and "硬碟" in x.w.error
    first = seen.index("error")
    assert set(seen[first:]) == {"error"}              # 錯誤不會一閃就不見
    assert [k[1] for k in x.kinds()] == ["shot", "off"] and x.rows[-1]["reason"] == "lost"   # 之前那張不再送出
    assert len(calls) < 30                             # 偵測器每秒還是會再提，但狀態只變一次
    x.files.save = real
    x.run(2)
    assert x.w.state == "on" and x.w.error == "" and x.kinds()[-1][1] == "shot"


def test_one_failed_save_does_not_make_later_skips_add_up(tmp_path):
    x = Steps(tmp_path)
    x.run(3, page=1)
    real = x.files.save
    fails = {"n": 1}

    def once(data, media):
        if fails["n"]:
            fails["n"] -= 1
            raise PermissionError("被防毒軟體鎖住")
        return real(data, media)
    x.files.save = once
    x.src.page = 2
    while fails["n"]:                                  # 換頁，存一次失敗
        x.run(1)
    x.run(1, page=1)                                   # 馬上翻回去：沒有還沒存的頁面了
    for _ in range(6):                                 # 之後每隔一陣子抓不到一次（例如瀏覽器切分頁）
        x.src.st = "title"
        x.run(1)
        x.src.st = "ok"
        x.run(60)
    assert x.w.state == "on" and x.w.error == "" and x.w._fails == 0 and x.w._unsaved == 0
    assert [k[1] for k in x.kinds()] == ["shot"]       # 沒有多出「畫面中斷」


def test_grab_error_reason_clears_once_grabs_work_again_after_a_failed_save(tmp_path):
    x = Steps(tmp_path)
    x.run(3, page=1)
    real = x.files.save
    x.files.save = lambda d, m: (_ for _ in ()).throw(PermissionError("鎖住"))
    x.src.page = 2
    while not x.w._unsaved:
        x.run(1)
    x.files.save = real
    x.src.st = "minimized"
    x.run(6)
    assert x.w.state == "error" and "最小" in x.w.error
    x.src.st = "ok"
    x.run(1)
    assert x.w.state == "on" and x.w.error == ""      # 抓得到了：「縮到最小」不再顯示


def test_database_failure_when_registering_counts_and_shows_error(tmp_path, caplog):
    x = Steps(tmp_path)
    x.run(3, page=1)
    ok = x.w.on_shot
    full = {"v": True}

    def on_shot(row):
        if full["v"]:
            raise sqlite3.OperationalError("database or disk is full")
        return ok(row)
    x.w.on_shot = on_shot
    with caplog.at_level("WARNING"):
        x.run(30, page=2)
    assert x.w.state == "error" and "硬碟" in x.w.error
    assert x.files_on_disk() == ["0001.png"]           # 登記不了的新檔刪掉，沒有留下沒人認得的檔案
    assert not [r for r in caplog.records if r.levelname == "ERROR"]   # 不會每秒一份錯誤訊息
    assert len([r for r in caplog.records if "存不進去" in r.getMessage() or "登記失敗" in r.getMessage()]) == 2
    full["v"] = False
    x.run(2)
    assert x.w.state == "on"
    kinds = [k[1] for k in x.kinds()]
    assert kinds[0] == "shot" and kinds[-2:] == ["off", "shot"]   # 恢復之後補記「畫面中斷」，再存現在這一張
    assert x.rows[-2]["reason"] == "lost" and x.w.error == ""


def test_failed_write_leaves_no_tmp_file(tmp_path, monkeypatch):
    files = ScreenFiles(tmp_path)
    data, media = encode(shrink(page(1), 1280, 720))

    def locked(a, b):
        raise PermissionError("被防毒軟體鎖住")
    monkeypatch.setattr(screen_mod.os, "replace", locked)
    with pytest.raises(PermissionError):
        files.save(data, media)
    monkeypatch.undo()
    assert list((tmp_path / "screens").iterdir()) == []
    row, fresh = files.save(data, media)               # 之後照樣能存
    assert fresh and (tmp_path / row["path"]).is_file()


def test_noisy_frame_steps_down_jpeg_quality(monkeypatch):
    noisy = np.random.default_rng(1).integers(0, 255, (1080, 1920, 4), dtype=np.uint8)
    f = shrink(noisy)
    big = len(screen_mod._enc(f, "mjpeg", "yuvj444p", {"qmin": "3", "qmax": "3"}))
    monkeypatch.setattr(screen_mod, "MAX_BYTES", big - 1)   # 最好的品質放不下：降一級
    data, media = encode(f)
    assert media == "image/jpeg" and len(data) < big
    e = screen_mod.encode_frame(noisy)
    assert e["media_type"] == "image/jpeg" and len(e["data"]) <= screen_mod.MAX_BYTES


def test_exception_after_someone_else_stopped_does_not_push(tmp_path):
    pushes = []
    x = Steps(tmp_path, on_status=lambda **kw: pushes.append(kw))
    x.run(2, page=1)

    def boom():                                        # 抓圖的時候被換掉了（別人呼叫 stop），接著出錯
        x.w.stop("switch")
        raise RuntimeError("視窗沒回應")
    x.src.grab = boom
    n = len(pushes)
    ticks = iter([False, True])
    x.w.wait = lambda sec: next(ticks)
    x.w.stopped = False
    x.w._loop()
    assert [p["screen_state"] for p in pushes[n:]] == ["stopped"] and pushes[-1]["screen_error"] == ""


# ---- 「被蓋住」的提醒：停住、停止、抓不到時清掉 ----
def test_covered_note_is_cleared_on_hold_failure_and_stop(tmp_path):
    x = Steps(tmp_path)
    x.run(2, page=1)
    x.src.covered = True
    x.run(12)
    assert x.w.note == COVERED_NOTE
    x.w.hold("pause")
    assert x.w.note == ""
    x.w.release("pause")
    x.run(12)
    assert x.w.note == COVERED_NOTE
    x.src.st = "minimized"
    x.run(1)
    assert x.w.note == ""
    x.src.st = "ok"
    x.run(12)
    assert x.w.note == COVERED_NOTE
    x.w.stop("end")
    assert x.w.note == "" and x.w.status()["screen_note"] == ""


# ---- 不需要縮小就不重新取樣：奇數邊長也照原大小 ----
def test_odd_sizes_are_not_resampled():
    a = np.full((601, 1001, 4), 255, np.uint8)
    a[:, ::7, :3] = 0                                  # 一像素寬的黑線
    f = shrink(a)
    assert (f.width, f.height) == (1001, 601)
    back = f.to_ndarray(format="bgra")
    assert set(np.unique(back[..., 0]).tolist()) == {0, 255}   # 沒有糊成灰色
    big = shrink(np.repeat(np.repeat(a, 3, axis=0), 3, axis=1))          # 3003x1803：要縮小才放得進
    assert big.height == 1080 and big.width <= 1920 and abs(big.width / big.height - 1001 / 601) < 0.01


# ---- 暫停收音失敗：畫面不能一直停住 ----
def test_pause_failure_releases_screen_hold(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        ctl = ScreenControl(tmp_path, s, lambda r: r, lambda **kw: None, lambda: 0.0)

        class Asr:
            paused_at = None

            def pause(self):
                raise RuntimeError("收音執行緒沒有回應")
        r = LiveRunner.__new__(LiveRunner)
        r._screen_lock, r.screen, r.asr = threading.Lock(), ctl, Asr()
        with pytest.raises(RuntimeError):
            r.pause()
        assert ctl.holds == set()
    finally:
        s.close()


class _Ctl:
    def __init__(self):
        self.holds = set()

    def hold(self, why):
        self.holds.add(why)

    def release(self, why):
        self.holds.discard(why)


def test_pause_stuck_on_device_keeps_screen_held_until_resume():
    class Asr:
        paused_at = None

        def pause(self):
            raise CaptureBusy("收音裝置沒有回應")

        def resume(self):
            return None   # 最後沒有暫停成功：沒有在暫停
    r = LiveRunner.__new__(LiveRunner)
    r._screen_lock, r.screen, r.asr = threading.Lock(), _Ctl(), Asr()
    with pytest.raises(CaptureBusy):
        r.pause()
    assert r.screen.holds == {"pause"}   # 晚一點可能還是會暫停：先停住
    assert r.resume() is None
    assert r.screen.holds == set()       # 按「繼續」時對齊：收音沒有在暫停，畫面恢復


def _asr_for_commands():
    a = LiveASR.__new__(LiveASR)
    a.q, a.paused_at, a.stopping, a.COMMAND_WAIT = queue.Queue(), None, threading.Event(), 0.2
    a.now = lambda: 5.0
    a.done = []
    a._do_pause = lambda t: a.done.append(("pause", t)) or setattr(a, "paused_at", t) or t
    a._do_resume = lambda: a.done.append(("resume",)) or (a.paused_at, 6.0)
    return a


def test_queued_capture_command_is_cancelled_after_timeout():
    a = _asr_for_commands()
    with pytest.raises(RuntimeError, match="沒有回應") as e:
        a._ask_capture(PAUSE)          # 收音執行緒沒有在處理佇列
    assert not isinstance(e.value, CaptureBusy)
    what, box, t = a.q.get_nowait()
    a._command(what, box, t)           # 晚到的指令：不做
    assert a.done == [] and a.paused_at is None


def test_started_capture_command_reports_busy_and_still_finishes():
    a = _asr_for_commands()
    gate = threading.Event()
    slow = a._do_pause
    a._do_pause = lambda t: gate.wait(5) and slow(t)

    def worker():
        what, box, t = a.q.get(timeout=2)
        a._command(what, box, t)
    th = threading.Thread(target=worker)
    th.start()
    with pytest.raises(CaptureBusy):
        a._ask_capture(PAUSE)
    gate.set()
    th.join(5)
    assert a.done == [("pause", 5.0)] and a.paused_at == 5.0


def test_repeated_pause_command_does_nothing():
    a = _asr_for_commands()
    a.paused_at = 3.0
    box = {"done": threading.Event(), "lock": threading.Lock(), "state": "queued"}
    a._command(PAUSE, box, 9.0)
    assert box["result"] is None and a.done == [] and a.paused_at == 3.0


# ---- 金鑰檢查：中文後面緊接著的金鑰擋得住，一般的中文句子不會被誤判 ----
SECRETS = ["畫面上的金鑰是sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx", "畫面上有ghp_" + "a1" * 18, "畫面上有xoxb-1234567890-abcdef",
           "畫面上的JWT是eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.x", "投影片列出 token：abcd1234efgh",
           "password：hunter2hunter2", "連線字串 postgres://admin:s3cretpw@db:5432", "AKIAABCDEFGHIJKLMNOP",
           "-----BEGIN RSA PRIVATE KEY-----", "設定檔寫 api_key=\"Zx9Yw8Vu7Ts6Rq5\"",
           # 以前的寫法擋得住、第一次修正時漏掉的密碼；中文關鍵字、「是」「為」、有空白的 API Key
           "設定檔寫著 password: correcthorse", 'config 裡 password: "p(a)ssw0rd!"', "password: [hunter2]xx99",
           "password: ab`c?defg1234", "畫面上的密碼：P@ssw0rd2020", "資料庫密碼為 Hunter2Hunter2", "token 是 abcd1234efgh5678",
           "畫面上顯示 API Key：a1b2c3d4e5f6a7b8c9d0e1f2", "Secret access key：wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
           "畫面上的 API 金鑰是 a1b2c3d4e5f6a7b8c9d0e1f2", 'SECRET_KEY = "django-insecure-8f3kq9zx"', 'DB_PASSWORD = "hunter2hunter2"']
PROSE = ["access token: 過期之後要怎麼自動換新？", "token=模型計算文字的單位", "password: 要用什麼規則雜湊比較安全？",
         "secret: 這個設定值應該放在哪裡？", "token：模型處理文字的最小單位", "講者提到 token 的計價方式", "sk-learn 是常用的套件",
         "password=要用什麼規則雜湊比較安全？", "連線字串裡的 Password=後面接明碼，建議改用 Managed Identity",
         "token 是 transformer 模型處理文字的單位", "金鑰是 RSA-2048 產生的", "secret：AES-256-GCM 加密後才存",
         "access token：OAuth2.0 授權後拿到的短期憑證", "憑證是 X.509 格式", "token 的上限是 200000 個"]


@pytest.mark.parametrize("text", SECRETS)
def test_guard_catches_keys_next_to_chinese(text):
    assert screen_guard(text) == "secret"


@pytest.mark.parametrize("text", PROSE)
def test_guard_does_not_drop_plain_chinese(text):
    assert screen_guard(text) is None and not prose_secret(text)


def test_file_redaction_also_works_next_to_chinese():
    assert redact("金鑰是sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx\n一般的說明")[1] == [1]
    assert redact("x = 1\nfoo_sk-abcdefghijklmnopqrstuvwxyz")[1] == []   # 識別字裡的 sk- 不算
    assert redact("測試用token=abcd1234efgh")[1] == [1]


FILE_SECRETS = ['SECRET_KEY = "django-insecure-8f3k9zq2"', 'DB_PASSWORD = "hunter2hunter2"', "db_password: hunter2hunter2",
                "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "API_TOKEN=abcd1234efgh5678",
                '  "access_token": "ya29.a0AfH6SMBxyz123"', 'oauth_client_secret = "Zx9Yw8Vu7Ts6Rq5Pp4"', "password = hunter2x"]
FILE_PLAIN = ["password_hash = hashlib.sha256(pw).hexdigest()", "token_count = len(tokens)", "max_tokens = 4000",
              'tokenizer = AutoTokenizer.from_pretrained("bert-base")', 'SECRET_KEY = os.environ["SECRET_KEY"]',
              "GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}", 'TOKEN_URL = "https://oauth2.googleapis.com/token"',
              'API_KEY_HEADER = "X-API-Key"', 'DB_PASSWORD = "${DB_PASSWORD}"', "self.secret = secret",
              "API的token: 每次呼叫都要帶上，有效期限為一小時", "請見文件的secret: production 環境另外設定",
              'msg = "請輸入password: 至少需要八個字元以上"']


@pytest.mark.parametrize("line", FILE_SECRETS)
def test_file_redaction_catches_named_secrets(line):
    assert redact(line)[1] == [1]


@pytest.mark.parametrize("line", FILE_PLAIN)
def test_file_redaction_keeps_code_and_chinese_docs(line):
    assert redact(line)[1] == []


def test_term_card_checks_term_and_gloss_separately():
    from meeting_tool.analyzer import term_guard
    assert term_guard({"term": "token", "gloss": "cl100k_base 這類編碼切出來的最小單位"}) is None
    assert term_guard({"term": "API key", "gloss": "像 sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx 這樣的字串"}) == "secret"
    assert term_guard({"term": "x", "gloss": "長" * 300}) == "too_long"


def test_project_index_is_rebuilt_when_redaction_changes():
    from meeting_tool import pins, project
    assert project.INDEX_VERSION.endswith("." + pins.REDACT_VERSION)


# ---- 拒答也有計費：用量記下來，狀態帶分類 ----
class RefuseClient(FakeClient):
    def create(self, **kw):
        r = super().create(**kw)
        r.stop_reason, r.stop_details = "refusal", SimpleNamespace(category="frontier_llm")
        return r


def test_refusal_usage_is_counted(tmp_path):
    s = st.Store(tmp_path / "m.db")
    try:
        p = Pipeline(s, RefLLM(), version=P3_6)
        shot(p, 2, "h")
        p.on_segment(seg(1, 5))
        p.tick(30.0)
        inp = p.llm.inputs[0]
        assert inp["screens"]
        llm = ClaudeLLM(RefuseClient("{}"))
        llm.screens = SimpleNamespace(load=lambda x: ("image/png", b"\x89PNG\r\n\x1a\nxx"))
        with pytest.raises(Exception) as e:
            llm.analyze(inp, "h")
        assert e.value.usage == {"input": 100, "cache_write": 0, "cache_read": 40, "output": 20}
        assert "frontier_llm" in str(e.value) and "截圖" in str(e.value)
        inp.pop("screens")                                  # 沒帶截圖的拒答：一樣記用量
        with pytest.raises(Exception) as e:
            llm.analyze(inp, "h")
        assert e.value.usage["input"] == 100 and "refusal（frontier_llm）" in str(e.value)
    finally:
        s.close()


def test_refused_round_cost_is_recorded_and_replays():
    class Refuse(RefLLM):
        def analyze(self, inp, h):
            if inp.get("screens"):
                from meeting_tool.analyzer import BadOutput
                self.inputs.append(inp)
                raise BadOutput("模型拒答", "claude-haiku-5-5", {"input": 4000, "cache_write": 0, "cache_read": 0, "output": 2})
            return super().analyze(inp, h)
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    for k, v in {"title": "t", "mode": "live", "llm": "script", "prompt_version": P3_6}.items():
        s.set_meta(k, v)
    p = Pipeline(s, Refuse(), version=P3_6)
    p.on_screen({"kind": "shot", "t": 2.0, "reason": "first", "sha": "a", "width": 10, "height": 10, "path": "screens/0001.png",
                 "bytes": 1, "media_type": "image/png"})
    p.on_segment({"seg_id": 1, "source": "sys", "t_start": 1.0, "t_end": 5.0, "text": "talk", "cut_reason": "pause", "kind": "final"})
    p.tick(30.0)
    call = s.llm_calls()[0]
    assert call["status"].startswith("bad_output") and call["usage"]["input"] == 4000
    assert p.status["cost_usd"] > 0
    segs = s.segments()
    s.close()
    rb = build("replay", source_id=mid)
    try:
        run_replay(segs, rb.pipeline)
        assert rb.store.llm_calls()[0]["usage"] == call["usage"] and rb.pipeline.status["cost_usd"] == p.status["cost_usd"]
    finally:
        rb.close()


def test_failed_dedup_cost_is_recorded_and_replays_the_same(data_dir):
    from meeting_tool.analyzer import BadOutput
    used = {"input": 3000, "cache_write": 0, "cache_read": 0, "output": 4000}

    class L(ScriptLLM):
        def check_duplicates(self, inp, h):
            raise BadOutput("模型沒有正常結束：max_tokens", "claude-haiku-5-5", used)
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    p = Pipeline(s, L(), version=P3_4)

    def talk(i, t):
        return {"seg_id": i, "source": "sys", "t_start": t, "t_end": t + 4, "text": f"talk word{i}", "cut_reason": "pause",
                "kind": "final"}
    p.on_segment(talk(1, 1.0))
    p.tick(30.0)
    p.on_segment(talk(2, 31.0))
    p.tick(60.0)                                        # 面板上已經有條目：做重複檢查，沒有正常結束
    rows = s.dedup_calls()
    assert [(r["status"], r["usage"]) for r in rows] == [("bad_output: 模型沒有正常結束：max_tokens", used)]
    assert p.status["usage"]["dedup"]["output"] == 4000
    segs = s.segments()
    s.close()
    rb = build("replay", source_id=mid)
    try:
        run_replay(segs, rb.pipeline)
        assert [(r["status"], r["usage"]) for r in rb.store.dedup_calls()] == [(rows[0]["status"], used)]
        assert rb.pipeline.status["cost_usd"] == p.status["cost_usd"]
    finally:
        rb.close()


# ---- 這一輪沒有帶截圖：查詢詞不另外過濾 ----
def test_lookups_are_filtered_only_when_round_had_screens(tmp_path):
    from meeting_tool import project as pj
    from meeting_tool.build import attach_project
    from test_analysis import seg as aseg
    from test_project import TALK, ProjLLM, indexed, make_project

    def second_round_lookups(name, with_shot):
        root = make_project(tmp_path / name)
        indexed(root)
        mid = st.new_meeting_id()
        s = st.Store(st.meeting_db(mid))
        for k, v in {"title": "週會", "mode": "live", "llm": "script", "prompt_version": P3_6}.items():
            s.set_meta(k, v)
        llm = ProjLLM(lookups=[["重試機制", "zzz_not_there"]])
        p = Pipeline(s, llm, version=P3_6)
        attach_project(s, p, llm, pj.open_project(root.resolve()))
        if with_shot:
            shot(p, 2, "A")
        for i, t, text in TALK[:2]:
            p.on_segment({**aseg(i, t, text), "t_end": t + 4.0})
        p.tick(30.0)
        i, t, text = TALK[2]
        p.on_segment({**aseg(i, t, text), "t_end": t + 4.0})
        p.tick(60.0)
        got = llm.inputs[1]["queries"]["lookups"]
        assert ("screens" in llm.inputs[0]) == with_shot
        p.project.close()
        s.close()
        return got
    assert second_round_lookups("a", False) == ["重試機制", "zzz_not_there"]   # 沒看畫面：和 p3-5 一樣
    assert "zzz_not_there" not in second_round_lookups("b", True)             # 看了畫面：逐字稿和大綱裡沒有的詞不查


# ---- 最後一輪失敗：重播和即時會議一樣在之後的輪次重試 ----
class FakeASR:
    paused_at = None

    def start(self, on_segment):
        self.on_segment = on_segment

    def stop(self, progress=None):
        return True

    def status(self):
        return {}


def seg(i, t):
    return {"seg_id": i, "source": "sys", "t_start": float(t), "t_end": float(t) + 4.0,
            "text": f"talk about word{i} here photo service", "cut_reason": "pause", "kind": "final"}


def shot(p, t, sha):
    return p.on_screen({"kind": "shot", "t": float(t), "reason": "page", "sha": sha, "width": 1280, "height": 720,
                        "path": "screens/x.png", "bytes": 10, "media_type": "image/png"})


class FailFirst(ScriptLLM):
    def __init__(self, how, gate=None):
        super().__init__()
        self.n, self.how, self.gate = 0, how, gate

    def analyze(self, inp, h):
        self.n += 1
        if self.n == 1:
            if self.gate is not None:
                self.gate.wait(30)
            self.inputs.append(inp)
            if self.how == "offline":
                raise Transient("APIConnectionError: down")
            return LLMResult("{bad", "script", {})
        return super().analyze(inp, h)


def live_meeting(version, llm, stop_at, slow_join=False):
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    for k, v in {"title": "t", "mode": "live", "llm": "script", "prompt_version": version}.items():
        s.set_meta(k, v)
    clock = {"t": 0.0}
    p = Pipeline(s, llm, version=version, now=lambda: clock["t"])
    r = LiveRunner(p, FakeASR(), lambda: clock["t"])
    r.start()
    if version == P3_6:
        shot(p, 2, "A")
    for i, t in enumerate((1, 10, 20), 1):
        clock["t"] = t + 5.0
        p.on_segment(seg(i, t))
    clock["t"] = 34.0
    time.sleep(1.5)                                    # 分析執行緒在跑第 30 秒那一輪
    if slow_join:                                      # 結束時那一輪還沒做完（join 等不到）
        real = r.thread

        class ShortJoin:
            def join(self, timeout=None):
                real.join(0.3)
        r.thread = ShortJoin()
        threading.Timer(1.5, llm.gate.set).start()
    else:
        clock["t"] = stop_at
        time.sleep(1.0)
    r.stop()
    calls = [(c["round_t"], c["input_hash"], c["status"].split(":")[0]) for c in s.llm_calls()]
    segs, items = s.segments(), s.items()
    s.close()
    return mid, calls, segs, items


def replay_calls(mid, segs):
    rb = build("replay", source_id=mid)
    try:
        run_replay(segs, rb.pipeline)
        return [(c["round_t"], c["input_hash"], c["status"].split(":")[0]) for c in rb.store.llm_calls()], rb.store.items()
    finally:
        rb.close()


@pytest.mark.parametrize("version,how,stop_at", [(P3_6, "refuse", 35.0), (P3_6, "refuse", 70.0), (P3_4, "offline", 35.0)])
def test_failed_last_round_is_retried_the_same_way_in_replay(version, how, stop_at):
    mid, calls, segs, items = live_meeting(version, FailFirst(how), stop_at)
    assert [c[2] for c in calls] == ["bad_output" if how == "refuse" else "offline", "ok"] and items
    got, got_items = replay_calls(mid, segs)
    assert got == calls and compare_items(items, got_items)


@pytest.mark.parametrize("version,how", [(P3_4, "offline"), (P3_6, "refuse")])
def test_stop_while_a_round_is_running_does_not_run_it_twice(version, how):
    mid, calls, segs, items = live_meeting(version, FailFirst(how, gate=threading.Event()), 0, slow_join=True)
    assert [c[0] for c in calls] == [30.0, 60.0]       # 沒有兩次第 30 秒
    got, got_items = replay_calls(mid, segs)
    assert got == calls and compare_items(items, got_items)


def test_pause_marker_after_the_last_round_does_not_add_rounds_in_replay():
    class Offline(ScriptLLM):
        def analyze(self, inp, h):
            self.inputs.append(inp)
            raise Transient("APIConnectionError: down")
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    for k, v in {"title": "t", "mode": "live", "llm": "script", "prompt_version": P3_4}.items():
        s.set_meta(k, v)
    clock = {"t": 0.0}
    p = Pipeline(s, Offline(), version=P3_4, now=lambda: clock["t"])
    for i, t in enumerate((1, 10, 20), 1):
        clock["t"] = t + 5
        p.on_segment(seg(i, t))
    clock["t"] = 33.2
    p.tick(30.0)
    clock["t"] = 63.2                                   # 暫停中按結束：暫停那一行在收尾前才寫
    p.on_segment({"seg_id": 4, "source": "sys", "t_start": 40.0, "t_end": 62.8, "text": "pause", "cut_reason": "paused",
                  "kind": "pause"})
    p.flush_rounds(60.0)
    p.finish()
    calls = [(c["round_t"], c["status"].split(":")[0]) for c in s.llm_calls()]
    segs = s.segments()
    s.close()
    got, _ = replay_calls(mid, segs)
    assert [(c[0], c[2]) for c in got] == calls


def test_meetings_without_flush_from_replay_as_before(tmp_path):
    """舊的會議沒有 flush_from：照舊的做法（最後一句之後只收尾）。"""
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    for k, v in {"title": "t", "mode": "live", "llm": "script", "prompt_version": P3_4}.items():
        s.set_meta(k, v)
    p = Pipeline(s, ScriptLLM(), version=P3_4)
    run_replay([{**seg(1, 1), "final_t": 6.0}, {**seg(2, 40), "final_t": 45.0}], p)
    calls = [(c["round_t"], c["input_hash"]) for c in s.llm_calls()]
    s.close()
    con = st.Store(st.meeting_db(mid))
    try:
        assert con.meta()["flush_from"] == "60.0"
        con.set_meta("flush_from", "")                  # 當成舊的會議
    finally:
        con.close()
    rb = build("replay", source_id=mid)
    try:
        assert rb.pipeline.replay_flush_from is None
        run_replay([{**seg(1, 1), "final_t": 6.0}, {**seg(2, 40), "final_t": 45.0}], rb.pipeline)
        assert [(c["round_t"], c["input_hash"]) for c in rb.store.llm_calls()] == calls
    finally:
        rb.close()
