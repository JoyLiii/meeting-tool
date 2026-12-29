"""手機收音協定的測試向量：Python 的打包（meeting_tool.room）產生，手機的 recorder.js 逐位元組比對
（tests/js/packer.test.js）。內容是固定的，不含任何真的錄音或資料。

重新產生：PYTHONPATH=. python -X utf8 tests/helpers/room_vectors.py
（tests/test_room.py 會檢查 tests/data/room_vectors.json 和這裡產生的一模一樣。）

每筆：{"fields": 標頭的每個欄位（magic 是兩個字元的字串）, "payload_b64": 內容, "hex": 整筆的位元組,
"valid": 伺服器收不收, "error": 不收時的原因（只給人看）}
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from meeting_tool import room as rm  # noqa: E402

OUT = ROOT / "tests" / "data" / "room_vectors.json"
U32 = 2 ** 32 - 1


def _pcm(n: int, seed: int) -> np.ndarray:
    """固定的假聲音：涵蓋 int16 的最小、最大值和正負號。"""
    rng = np.random.default_rng(seed)
    a = rng.integers(-32768, 32768, n, dtype=np.int64).astype(np.int16)
    a[:4] = [-32768, 32767, -1, 0][:min(4, n)]
    return a


def _status(doc: dict) -> bytes:
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _padded_status(size: int) -> bytes:
    """剛好 size 位元組的合法 JSON 狀態。"""
    head = _status({"device": ""})
    return _status({"device": "x" * (size - len(head))})


def valid_records() -> list[dict]:
    """合法的紀錄：(欄位, 內容)。每種都有、邊界值都有。"""
    A, P, R, M, E, S, I = rm.AUDIO, rm.PAUSE, rm.RESUME, rm.MARK, rm.ENDED, rm.STATUS, rm.INTERRUPT
    recs = [
        (dict(type=A, seq=0, epoch=0, s=0), _pcm(1, 1)),                       # 最短的聲音
        (dict(type=A, seq=1, epoch=0, s=1), _pcm(8000, 2)),                    # 最長的聲音（0.5 秒）
        (dict(type=A, seq=U32 - 1, epoch=U32, s=U32 - 7999), _pcm(8000, 3)),   # 序號、epoch、位置接近上限
        (dict(type=A, seq=7, epoch=3, s=0x01020304), np.array([1, -1, 0x1234], np.int16)),
        (dict(type=P, seq=8, epoch=3, s=16000), b""),
        (dict(type=P, seq=U32, epoch=0, s=U32), b""),
        (dict(type=R, seq=9, epoch=4, s=20000, reason=0), b""),
        (dict(type=E, seq=12, epoch=4, s=U32), b""),
        (dict(type=M, seq=10, epoch=4, s=100), "".encode()),                    # 沒有備註的 ★
        (dict(type=M, seq=11, epoch=4, s=123456), "★ 這裡要記：數量 100 個".encode()),
        (dict(type=M, seq=13, epoch=4, s=1), ("講" * 266).encode()),            # 798 位元組
        (dict(type=M, seq=14, epoch=4, s=2), ("a" * 800).encode()),             # 剛好 800 位元組
        (dict(type=S, seq=15, epoch=4, s=0), _status({"state": "recording", "unsent_sec": 1.5, "device": "iPhone 麥克風",
                                                      "level_db": -32.5, "wake_lock": True, "idb_ok": True, "agc": False,
                                                      "cmd_ack": ["c1", "c2"]})),
        (dict(type=S, seq=16, epoch=4, s=0), _padded_status(4000)),   # 剛好 4000 位元組
        (dict(type=S, seq=17, epoch=4, s=0), b""),                              # 空的狀態（格式合法，內容不收）
    ]
    for reason in range(0, 7):
        recs.append((dict(type=I, seq=20 + reason, epoch=5 + reason, s=32000 * reason, reason=reason), b""))
    recs.append((dict(type=R, seq=30, epoch=12, s=99999, reason=2), b""))      # 中斷之後的繼續可以帶原因
    return recs


def invalid_records() -> list[tuple[dict, bytes, str]]:
    """伺服器回 400 的紀錄：(欄位, 內容, 原因)。欄位照原樣打包（pack_raw）。"""
    two = _pcm(2, 4).astype("<i2").tobytes()
    return [
        (dict(magic="MX", type=1, seq=0, epoch=0, s=0, n=2), two, "開頭不是 MT"),
        (dict(ver=2, type=1, seq=0, epoch=0, s=0, n=2), two, "版本不是 1"),
        (dict(type=0, seq=0, epoch=0, s=0, n=0), b"", "沒有這種紀錄"),
        (dict(type=8, seq=0, epoch=0, s=0, n=0), b"", "沒有這種紀錄"),
        (dict(type=1, seq=0, epoch=0, s=0, n=2, codec=1), two, "codec 不是 0"),
        (dict(type=1, seq=0, epoch=0, s=0, n=2, reserved=1), two, "保留欄位不是 0"),
        (dict(type=1, seq=0, epoch=0, s=0, n=0), b"", "聲音沒有樣本"),
        (dict(type=1, seq=0, epoch=0, s=0, n=8001), _pcm(8001, 5).astype("<i2").tobytes(), "聲音超過 8000 個樣本"),
        (dict(type=1, seq=0, epoch=0, s=0, n=3), two, "內容比 n 短"),
        (dict(type=4, seq=0, epoch=0, s=0, n=801), b"a" * 801, "★ 的備註超過 800 位元組"),
        (dict(type=6, seq=0, epoch=0, s=0, n=4001), b"{" + b" " * 3999 + b"}", "手機狀態超過 4000 位元組"),
        # 暫停帶了 24 位元組的「內容」，剛好是一筆合法的結束：不看 n 的話會被當成兩筆合法的紀錄
        (dict(type=2, seq=0, epoch=0, s=0, n=24), rm.pack_record(rm.ENDED, 1, 0, 0), "暫停不能帶內容"),
        (dict(type=2, seq=0, epoch=0, s=0, reason=1), b"", "暫停不能帶原因"),
        (dict(type=7, seq=0, epoch=0, s=0, reason=7), b"", "原因代碼超過 6"),
    ]


def _entry(fields: dict, payload: bytes, data: bytes, *, valid: bool, error: str = "") -> dict:
    full = {"magic": "MT", "ver": 1, "type": fields["type"], "seq": fields["seq"], "epoch": fields["epoch"],
            "s": fields["s"], "n": 0, "codec": 0, "reason": 0, "reserved": 0, **fields}
    if "n" not in fields:
        full["n"] = len(payload) // 2 if fields["type"] == rm.AUDIO else len(payload) if fields["type"] in (rm.MARK, rm.STATUS) else 0
    out = {"fields": full, "payload_b64": base64.b64encode(payload).decode("ascii"), "hex": data.hex(), "valid": valid}
    if error:
        out["error"] = error
    return out


def vectors() -> list[dict]:
    out = []
    for f, payload in valid_records():
        f = dict(f)
        reason = f.pop("reason", 0)
        data = rm.pack_record(f["type"], f["seq"], f["epoch"], f["s"], payload, reason=reason)
        raw = payload.astype("<i2").tobytes() if isinstance(payload, np.ndarray) else bytes(payload)
        out.append(_entry({**f, "reason": reason}, raw, data, valid=True))
    for f, payload, why in invalid_records():
        kw = {k: v for k, v in f.items() if k != "magic"}
        data = rm.pack_raw(magic=f.get("magic", "MT").encode("ascii"), payload=payload, **kw)
        out.append(_entry(f, payload, data, valid=False, error=why))
    return out


def dumps() -> str:
    return json.dumps(vectors(), ensure_ascii=False, indent=1) + "\n"


def main() -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(dumps(), encoding="utf-8", newline="\n")
    print(f"寫好 {OUT}（{len(vectors())} 筆）")


if __name__ == "__main__":
    main()
