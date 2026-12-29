"""畫面變化偵測（screen_detect）。只餵時間和 96x54 格的平均亮度，不需要螢幕。

最後一個測試把調門檻用的 59 個合成情境（tests/data/screen_scenarios.npz，每秒一張的 1920x1080 合成畫面算出來的格子；
沒有任何真的螢幕內容）全部跑一遍，對照每一段「應該存幾張、最多可以存幾張」的標準答案。
"""
import json
from pathlib import Path

import numpy as np

from meeting_tool.screen_detect import ChangeDetector, Params, signature, to_grid

H, W = 54, 96
SCENARIOS = Path(__file__).resolve().parent / "data" / "screen_scenarios.npz"
KNOWN_LIMITS = {"dialog", "compact-changes"}   # 刻意放的已知限制（見下面最後一個測試）


def page(seed: int) -> np.ndarray:
    """一頁假的投影片：白底，幾行深色的「字」。"""
    rng = np.random.default_rng(seed)
    g = np.full((H, W), 240.0, np.float32)
    g[4:8, 6:6 + int(rng.integers(30, 70))] = 60                      # 標題
    for i in range(int(rng.integers(3, 7))):
        y = 14 + i * 6
        g[y:y + 2, 8:8 + int(rng.integers(30, 80))] = 150               # 一行字
    return g


def run(frames, p=Params(), det=None):
    det = det or ChangeDetector(p)
    out = []
    for t, g in frames:
        s = det.feed(float(t), g)
        if s is not None:
            det.commit(s)
            out.append((s.t, s.kind, s.reason, s.same_as))
    return out, det


def test_static_screen_is_stored_once():
    a = page(1)
    out, _ = run((t, a) for t in range(600))
    assert out == [(2.0, "new", "first", None)], out


def test_page_change_and_return():
    a, b = page(1), page(2)
    out, _ = run((t, a if t < 30 or t >= 60 else b) for t in range(90))
    assert [(k, r, s) for _, k, r, s in out] == [("new", "first", None), ("new", "page", None), ("revisit", "same", 1)], out
    assert out[1][0] == 32.0 and out[2][0] == 62.0, out        # 換頁後 2 秒


def test_one_more_line_waits_six_seconds():
    a = page(1)
    b = a.copy()
    b[44:46, 8:60] = 150                                        # 多一行字（寬 52 格）
    out, _ = run((t, a if t < 30 else b) for t in range(60))
    assert [(t, r) for t, _, r, _ in out] == [(2.0, "first"), (36.0, "small")], out


def test_toast_four_seconds_is_ignored():
    a = page(1)
    b = a.copy()
    b[44:50, 74:94] = 30                                        # 右下角通知（20x6 格）
    out, _ = run((t, b if 30 <= t < 34 else a) for t in range(60))
    assert len(out) == 1, out


def test_thumbnail_strip_noise_is_ignored():
    a = page(1)
    rng = np.random.default_rng(0)

    def frames():
        for t in range(300):
            g = a.copy()
            g[0:9, 10:86] = rng.integers(40, 200, (9, 76))      # 上面一排視訊縮圖，每張都不一樣
            yield t, g
    out, det = run(frames())
    assert len(out) == 1, out
    assert det.band[0] >= 9, det.band                           # 有認出上面那一條


def test_video_is_never_stored():
    """一直在動（影片）：預設不存（硬存下來的影片畫面沒用，還會被送出去）；要硬存得自己設 force_sec。"""
    rng = np.random.default_rng(0)
    out, _ = run((t, rng.integers(0, 255, (H, W)).astype(np.float32)) for t in range(180))
    assert out == [], out
    out30, _ = run(((t, rng.integers(0, 255, (H, W)).astype(np.float32)) for t in range(180)), Params(force_sec=30))
    assert 1 <= len(out30) <= 7, out30


def test_blank_frame_is_never_stored():
    a = page(1)
    out, _ = run((t, np.zeros((H, W), np.float32) if 20 <= t < 40 else a) for t in range(60))
    assert len(out) == 1, out


def test_failed_save_is_proposed_again():
    det = ChangeDetector()
    a = page(1)
    got = [det.feed(float(t), a) for t in range(6)]             # 都不 commit（當成存檔失敗）
    assert [s is not None for s in got] == [False, False, True, True, True, True]


def test_gap_then_same_screen_is_not_stored_again():
    a = page(1)
    out, det = run((t, a) for t in range(20))
    det.gap()
    out2, _ = run(((t, a) for t in range(300, 330)), det=det)
    assert len(out) == 1 and out2 == [], (out, out2)


def test_forget_current_then_same_screen_is_a_revisit():
    """畫面中斷之後（暫停、視窗一度抓不到）：同一頁回來要重新回報（revisit），讓之後的分析可以再帶它。"""
    a, b = page(1), page(2)
    out, det = run((t, a) for t in range(20))
    det.forget_current()
    out2, det = run(((t, a) for t in range(300, 330)), det=det)
    assert [(k, r, s) for _, k, r, s in out2] == [("revisit", "same", 1)], out2
    det.forget_current()
    out3, _ = run(((t, b) for t in range(400, 430)), det=det)
    assert [k for _, k, _, _ in out3] == ["new"], out3                 # 中斷後第一張：沒有「目前這一頁」可比，算新的一頁


def test_restart_restores_from_signature_bytes():
    a, b = page(1), page(2)
    out, det = run((t, a) for t in range(20))
    sig = signature(det.known[0].grid)
    assert len(sig) == H * W
    det2 = ChangeDetector()
    det2.load(1, 2.0, sig)
    out2, _ = run(((t, a if t < 130 else b) for t in range(100, 160)), det=det2)
    assert [(t, k, r) for t, k, r, _ in out2] == [(132.0, "new", "page")], out2


def test_to_grid_shapes():
    f = np.zeros((1080, 1920, 4), np.uint8)
    f[..., :3] = 200
    assert to_grid(f).shape == (H, W) and abs(float(to_grid(f).mean()) - 200) < 0.01
    assert to_grid(np.full((777, 1301), 17, np.uint8)).shape == (H, W)


def score(shots, segments) -> dict:
    """每一段 [t0, t1) 應該存 want 張、最多可以存 allow 張（逐條出現的動畫中間狀態可以多存）。最後一段之後存的都算誤存。"""
    new = [s for s in shots if s.kind == "new"]
    miss = false = 0
    for t0, t1, want, allow, _ in segments:
        got = sum(1 for s in new if t0 <= s.t < t1)
        miss += max(0, want - got)
        false += max(0, got - allow)
    false += sum(1 for s in new if s.t >= segments[-1][1])
    return {"new": len(new), "revisit": sum(1 for s in shots if s.kind == "revisit"), "miss": miss, "false": false}


def test_scenarios_regression():
    """59 個合成情境（翻投影片、逐條動畫、捲動、打字、影片、視訊縮圖列、通知、滑鼠、視窗移動、暫停……）。
    扣掉兩個已知限制，只容許漏 1 張（build-deck-8s：每 8 秒出現一條，最後一條和換頁太近）、不容許誤存。
    已知限制：600x400 的對話框停 3 秒會被當成換頁存一張（之後同一個對話框再出現是 revisit，評分算成漏 1）；
    只佔畫面 6% 以下、不連成一長條的小變化不存（漏 2）。"""
    z = np.load(SCENARIOS)
    index = json.loads(z["index"].tobytes().decode("utf-8"))
    assert len(index) == 59
    res = {}
    for c in index:
        ts, gs = z[c["name"] + "|t"], z[c["name"] + "|g"].astype(np.float32)
        det, shots = ChangeDetector(), []
        for t, g in zip(ts, gs):
            s = det.feed(float(t), g)
            if s is not None:
                det.commit(s)
                shots.append(s)
        res[c["name"]] = score(shots, c["segments"])
    usual = {k: v for k, v in res.items() if k not in KNOWN_LIMITS}
    assert sum(v["miss"] for v in usual.values()) <= 1, {k: v for k, v in usual.items() if v["miss"]}
    assert sum(v["false"] for v in usual.values()) == 0, {k: v for k, v in usual.items() if v["false"]}
    assert res["dialog"]["false"] <= 1 and res["dialog"]["revisit"] >= 1
    assert res["compact-changes"]["miss"] <= 2 and res["compact-changes"]["false"] == 0
    assert res["static-10min"]["new"] == 1 and res["video-full"]["new"] <= 1   # 靜止 10 分鐘只存一張；整片影片幾乎不存
