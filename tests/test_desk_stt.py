"""公司小程式版的語音辨識（meeting_tool/desk/stt.py），和它在 whisper_asr.py 的兩個接縫。

全部用 StubGateway（不開任何連線）、假的時鐘、假的 sleep：測試不會真的等，也不會連出去。
"""
import dataclasses
import io
import json
import logging
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
import pytest

from meeting_tool import dest, whisper_asr
from meeting_tool.desk import stt
from meeting_tool.desk.shared import MESSAGES, GatewayError, SttConfig

from helpers import desk as hd

ROOT = Path(__file__).resolve().parent.parent
SR = 16000
CFG = SttConfig(model=hd.STT_MODEL)
TEXT = "我們今天討論範例平台的進度"
OK = hd.stt_reply(TEXT, [hd.stt_segment(TEXT)])
STT_LOG = "meeting_tool.desk.stt"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Rig:
    """一個辨識器，連同它的假連線、假時鐘和「等了幾秒」的紀錄。"""

    def __init__(self, *results, cfg: SttConfig = CFG, dialect=None, language: str = "zh", gw=None):
        self.gw = gw if gw is not None else hd.StubGateway()
        if results:
            self.gw.script("transcribe", *results)
        self.clock = Clock()
        self.sleeps: list[float] = []
        self.dialect = dialect if dialect is not None else stt.Dialect(cfg)
        self.rec = stt.GatewayRecognizer(self.gw, cfg, dialect=self.dialect, language=language,
                                         clock=self.clock, sleep=self._sleep)

    def _sleep(self, sec: float) -> None:
        self.sleeps.append(sec)
        self.clock.now += sec

    @property
    def sent(self) -> list[dict]:
        return self.gw.sent("transcribe")

    def fails(self, kind: str, audio=None) -> GatewayError:
        with pytest.raises(GatewayError) as e:
            self.rec(audio if audio is not None else sound())
        assert e.value.kind == kind
        return e.value


def sound(sec: float = 3.0) -> np.ndarray:
    return (0.1 * np.sin(2 * np.pi * 220.0 * np.arange(int(sec * SR)) / SR)).astype(np.float32)


def err(kind: str, **kw) -> GatewayError:
    return hd.gw_error(kind, **kw)


def slow(rig: Rig, sec: float, result):
    """這次請求花了 sec 秒（假時鐘往前走）才得到 result。"""
    def answer(details):
        rig.clock.now += sec
        return result
    return answer


def rejecting(param: str, *, hint: bool = True, status: int = 400):
    """只要請求裡還有 param 就拒絕（400），拿掉了才回正常的結果。hint=False：拒絕但不說是哪個參數。"""
    def answer(d):
        f = d["fields"]
        present = {"prompt": "prompt" in f, "language": "language" in f, "temperature": "temperature" in f,
                   "response_format": f["response_format"] == "verbose_json", "content-type": d["mime"] == "audio/wav",
                   "language+temperature": "language" in f or "temperature" in f, "everything": True}[param]
        return err("bad_request", status=status, hint=param if hint else "") if present else OK
    return answer


def stepped_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == STT_LOG and r.levelno == logging.WARNING]


# ---- WAV ----
def test_wav_is_16k_mono_16bit_and_has_every_sample():
    audio = sound(1.25)
    raw = stt.wav_bytes(audio)
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
    with wave.open(io.BytesIO(raw), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()) == (1, 2, SR, len(audio))
        pcm = np.frombuffer(w.readframes(w.getnframes()), "<i2")
    assert len(raw) == 44 + 2 * len(audio)
    assert np.max(np.abs(pcm / 32767.0 - audio)) < 1 / 32767.0


def test_wav_clips_and_survives_odd_numbers():
    audio = np.array([0.0, 0.5, 1.0, 2.5, -1.0, -3.0, np.nan, np.inf, -np.inf], np.float64)
    with wave.open(io.BytesIO(stt.wav_bytes(audio)), "rb") as w:
        pcm = np.frombuffer(w.readframes(w.getnframes()), "<i2")
    assert pcm.tolist() == [0, 16384, 32767, 32767, -32767, -32767, 0, 32767, -32767]
    assert len(stt.wav_bytes(np.zeros(0, np.float32))) == 44        # 空的也是合法的 WAV


# ---- 送出去的欄位 ----
def test_request_fields_by_default():
    rig = Rig(OK)
    audio = sound()
    text, info = rig.rec(audio)
    assert text == TEXT
    (d,) = rig.sent
    assert d["fields"] == {"model": hd.STT_MODEL, "temperature": "0", "response_format": "verbose_json",
                           "language": "zh", "prompt": "以下是繁體中文的會議內容。"}
    assert all(isinstance(v, str) for v in d["fields"].values())
    assert d["mime"] == "audio/wav" and d["wav"] == stt.wav_bytes(audio)
    assert rig.sleeps == []


@pytest.mark.parametrize("over, gone, fmt, mime", [
    ({"send_language": False}, "language", "verbose_json", "audio/wav"),
    ({"send_prompt": False}, "prompt", "verbose_json", "audio/wav"),
    ({"response_format": "json"}, None, "json", "audio/wav"),
    ({"mime": "application/octet-stream"}, None, "verbose_json", "application/octet-stream"),
])
def test_request_fields_follow_the_config(over, gone, fmt, mime):
    rig = Rig(OK, cfg=SttConfig(model="m-1", **over))
    rig.rec(sound())
    (d,) = rig.sent
    want = {"model", "temperature", "response_format", "language", "prompt"} - {gone}
    assert set(d["fields"]) == want
    assert d["fields"]["model"] == "m-1" and d["fields"]["response_format"] == fmt and d["mime"] == mime


def test_temperature_is_left_out_once_the_dialect_says_so():
    rig = Rig(OK)
    assert rig.dialect.send_temperature is True
    rig.dialect.send_temperature = False
    rig.rec(sound())
    assert "temperature" not in rig.sent[0]["fields"]


@pytest.mark.parametrize("language, hotwords, want", [
    ("zh", None, "以下是繁體中文的會議內容。"),
    ("zh", "DemoTool 範例平台", "以下是繁體中文的會議內容。會提到：DemoTool 範例平台。"),
    ("en", None, ""),
    ("en", "Kubernetes DemoTool", "Meeting transcript. Terms: Kubernetes DemoTool."),
    ("zh", "", "以下是繁體中文的會議內容。"),
    ("en", "  ", ""),
])
def test_prompt_text(language, hotwords, want):
    assert stt.build_prompt(language, hotwords) == want


def test_hotwords_ride_in_the_prompt_and_follow_the_meeting():
    """專有名詞的接縫：伺服器每場會議把 hotwords 設在辨識器上（whisper_asr.make_hotwords 組的字串），這裡原樣放進提示。"""
    rig = Rig(OK)
    rig.rec.hotwords = whisper_asr.make_hotwords(whisper_asr.clean_terms(["DemoTool", " 範例平台 ", "# 註解", "demotool"]))
    rig.rec(sound())
    rig.rec.hotwords = None                 # 下一場沒有列：上一場的詞不會留著
    rig.rec(sound())
    rig.rec.language, rig.rec.hotwords = "en", "Kubernetes"
    rig.rec(sound())
    rig.rec.hotwords = None
    rig.rec(sound())
    f = [d["fields"] for d in rig.sent]
    assert f[0]["prompt"] == "以下是繁體中文的會議內容。會提到：DemoTool 範例平台。"
    assert f[1]["prompt"] == "以下是繁體中文的會議內容。"
    assert f[2]["prompt"] == "Meeting transcript. Terms: Kubernetes." and f[2]["language"] == "en"
    assert "prompt" not in f[3] and f[3]["language"] == "en"


# ---- 專有名詞實際有沒有跟著語音送出去：照實記進會議資料 ----
class Record:
    """假的會議資料（只有 meta）和收到的推送。"""

    def __init__(self, **meta):
        self.data = dict(meta)
        self.said: list[str] = []
        self.status: dict = {}

    def meta(self) -> dict:
        return dict(self.data)

    def set_meta(self, key, value) -> None:
        self.data[key] = value

    def publish(self, msg: dict) -> None:
        assert msg["type"] == "notice"
        self.said.append(msg["message"])


@pytest.mark.parametrize("hotwords, send_prompt, want", [
    ("DemoTool 範例平台", True, True), ("DemoTool", False, False), (None, True, False), ("", True, False), ("   ", True, False),
])
def test_sends_terms_needs_terms_and_a_gateway_that_takes_the_prompt(hotwords, send_prompt, want):
    rig = Rig(OK, cfg=dataclasses.replace(CFG, send_prompt=send_prompt))
    rig.rec.hotwords = hotwords
    assert rig.rec.sends_terms is want
    rig.rec(sound())
    assert ("DemoTool" in rig.sent[0]["fields"].get("prompt", "")) is want      # 說會送的就真的在請求裡，說不會的就不在


def test_meeting_record_says_terms_go_out_when_the_gateway_takes_the_prompt():
    rig, rec = Rig(OK, OK), Record()
    rig.rec.hotwords = "DemoTool 範例平台"
    rig.rec.bind_meeting(rec, rec.publish, rec.status)
    rig.rec(sound())
    rig.rec(sound())
    assert rec.data == {"hotwords_sent": "1"} and rec.status == {"terms_sent": True} and rec.said == []
    assert all("DemoTool" in d["fields"]["prompt"] for d in rig.sent)


def test_meeting_record_says_terms_stay_here_when_the_gateway_does_not_take_the_prompt():
    """設定（或啟動檢查）已經知道模型服務不收 prompt：專有名詞一次都不會送出去，紀錄、狀態和說明都照實寫。"""
    rig, rec = Rig(OK, OK, cfg=dataclasses.replace(CFG, send_prompt=False)), Record()
    rig.rec.hotwords = "DemoTool 範例平台"
    rig.rec.bind_meeting(rec, rec.publish, rec.status)
    rig.rec(sound())
    rig.rec(sound())
    assert rec.data == {"hotwords_sent": "0"} and rec.status == {"terms_sent": False}
    assert rec.said == [stt.TERMS_NOT_SENT]                                     # 只說一次
    assert not any("prompt" in d["fields"] for d in rig.sent)


@pytest.mark.parametrize("hotwords", [None, "", "  "])
def test_meeting_without_terms_records_nothing_about_them(hotwords):
    for send_prompt in (True, False):
        rig, rec = Rig(OK, cfg=dataclasses.replace(CFG, send_prompt=send_prompt)), Record()
        rig.rec.hotwords = hotwords
        rig.rec.bind_meeting(rec, rec.publish, rec.status)
        rig.rec(sound())
        assert rec.data == {} and rec.status == {} and rec.said == []


def test_terms_refused_in_the_middle_of_a_meeting_are_recorded_and_said_once(caplog):
    """開會中模型服務才說不收 prompt：第一句帶著專有名詞送出去過，之後都不帶。紀錄改成「一部分」，面板收到一則說明。"""
    rig, rec = Rig(), Record()
    rig.gw.script("transcribe", *[rejecting("prompt")] * 4)
    rig.rec.hotwords = "DemoTool 範例平台"
    rig.rec.bind_meeting(rec, rec.publish, rec.status)
    assert rec.data == {"hotwords_sent": "1"}
    with caplog.at_level(logging.WARNING, logger=STT_LOG):
        for _ in range(3):
            assert rig.rec(sound())[0] == TEXT
    assert ["DemoTool" in d["fields"].get("prompt", "") for d in rig.sent] == [True, False, False, False]
    assert rec.data == {"hotwords_sent": "part"}
    assert rec.said == [stt.TERMS_DROPPED]
    assert rig.rec.sends_terms is False


def test_terms_refused_before_this_meeting_sent_any_are_noticed_at_the_first_sentence():
    """別的地方（另一個辨識器、補做）先發現模型服務不收 prompt：這場下一句送出去時就改紀錄、說一聲。"""
    rig, rec = Rig(OK, OK), Record()
    rig.rec.hotwords = "DemoTool"
    rig.rec.bind_meeting(rec, rec.publish, rec.status)
    assert rig.dialect.step("prompt") == "prompt"
    rig.rec(sound())
    rig.rec(sound())
    assert rec.data == {"hotwords_sent": "part"} and rec.said == [stt.TERMS_DROPPED]


def test_the_next_meeting_does_not_write_into_the_last_meeting_record():
    """伺服器每場會議（每次補做）開始、結束都會重設 hotwords：上一場接著的會議資料到那時就放掉。"""
    rig, first = Rig(), Record()
    rig.gw.script("transcribe", OK, *[rejecting("prompt")] * 3)
    rig.rec.hotwords = "DemoTool"
    rig.rec.bind_meeting(first, first.publish, first.status)
    rig.rec(sound())
    rig.rec.hotwords = "範例平台"            # 下一場開始了，但還沒接上它的會議資料
    rig.rec(sound())                         # 這一句才被拒絕
    rig.rec(sound())
    assert first.data == {"hotwords_sent": "1"} and first.said == []
    rig.rec.hotwords = None
    assert rig.rec._bound is None


def test_a_record_that_cannot_be_written_does_not_lose_the_sentence(caplog):
    class Closed(Record):
        def meta(self):
            raise RuntimeError("資料庫關了")
    rig, rec = Rig(), Record()
    rig.gw.script("transcribe", *[rejecting("prompt")] * 2)
    rig.rec.hotwords = "DemoTool"
    rig.rec.bind_meeting(rec, rec.publish)
    rig.rec._bound = (Closed(), rec.publish)
    with caplog.at_level(logging.ERROR, logger=STT_LOG):
        assert rig.rec(sound())[0] == TEXT


@pytest.mark.parametrize("was, send_prompt, want, said", [
    ("0", True, "part", []),        # 開會時沒送，補做時模型服務收了：有一部分的句子帶著送出去
    ("0", False, "0", []),
    ("1", False, "1", []),          # 開會時送過：補做時沒送，也不會變成「沒送過」
    ("1", True, "1", []),
    ("part", True, "part", []),
    (None, False, "1", []),         # 沒有紀錄的舊會議：當成開會時有送（寧可多寫）
    (None, True, "1", []),
])
def test_recovering_only_ever_adds_to_what_the_record_says(was, send_prompt, want, said):
    rig = Rig(OK, cfg=dataclasses.replace(CFG, send_prompt=send_prompt))
    rec = Record(**({} if was is None else {"hotwords_sent": was}))
    rig.rec.hotwords = "DemoTool"
    rig.rec.bind_meeting(rec, rec.publish, recovering=True)
    rig.rec.patient(sound())
    assert rec.data == {"hotwords_sent": want} and rec.said == said and rec.status == {}


@pytest.mark.parametrize("text, want", [
    ("", 0), ("   ", 0), ("範例平台", 8), ("DemoTool", 3), ("abc", 1), ("abcd", 2),
    ("DemoTool 範例平台", 8 + 3), ("Kubernetes DemoTool", 7), ("  範例  ", 4),
])
def test_estimate_prompt_tokens(text, want):
    assert stt.estimate_prompt_tokens(text) == want


def test_estimate_works_as_the_hotword_counter():
    from meeting_tool.server import check_terms
    r = check_terms(["DemoTool", "範例平台"], stt.estimate_prompt_tokens)
    assert r["ok"] and r["tokens"] == 11 and r["hotwords"] == "DemoTool 範例平台"
    many = check_terms([f"很長的專有名詞第{i}個" for i in range(20)], stt.estimate_prompt_tokens)
    assert not many["ok"] and "上限 220" in many["error"]


# ---- 讀回覆 ----
def test_segment_numbers_are_aggregated_like_at_home():
    segs = [hd.stt_segment("甲", avg_logprob=-0.2, no_speech_prob=0.1, compression_ratio=1.1),
            hd.stt_segment("乙", avg_logprob=-0.6, no_speech_prob=0.7, compression_ratio=1.9),
            hd.stt_segment("丙", avg_logprob=-0.43, no_speech_prob=0.3333333, compression_ratio=1.5)]
    rig = Rig(hd.reply({"text": " 今天先看甲案，再看乙案和丙案 ", "segments": segs}, ms=432))
    text, info = rig.rec(sound(4.0))
    assert text == "今天先看甲案，再看乙案和丙案"
    assert info == {"avg_logprob": -0.41, "no_speech_prob": 0.7, "compression_ratio": 1.9, "proc_ms": 432,
                    "conf": True, "converted": False}
    assert whisper_asr.check(text, info, 4.0, "zh") is None


def test_no_segments_gives_neutral_numbers():
    rig = Rig(hd.stt_reply("今天先看甲案"), cfg=SttConfig(model="m", response_format="json"))
    text, info = rig.rec(sound())
    assert (info["avg_logprob"], info["no_speech_prob"], info["conf"]) == (0.0, 0.0, False)
    assert info["compression_ratio"] == round(stt.local_compression_ratio(text), 2) < 1.0
    assert whisper_asr.check(text, info, 0.6, "zh") is None      # 沒有信心數字：看機率的那幾條不會動


@pytest.mark.parametrize("segments", [[], "nope", [{"text": "沒有數字"}], [{"avg_logprob": None, "no_speech_prob": "x"}],
                                      [None, 3], [{"avg_logprob": True}], [{"avg_logprob": float("nan")}]])
def test_segments_without_usable_numbers_count_as_none(segments):
    text, info = stt.parse_reply(hd.reply({"text": "今天先看甲案", "segments": segments}), "verbose_json")
    assert (info["avg_logprob"], info["no_speech_prob"], info["conf"]) == (0.0, 0.0, False)
    json.dumps(info, allow_nan=False)


def test_low_confidence_from_the_gateway_still_filters():
    seg = hd.stt_segment("嗯", avg_logprob=-1.3, no_speech_prob=0.9)
    text, info = Rig(hd.stt_reply("嗯", [seg])).rec(sound(0.6))
    assert "reject" not in info and whisper_asr.check(text, info, 0.6, "zh") == "no_speech"


def test_local_compression_ratio():
    assert stt.local_compression_ratio("") == 1.0
    assert stt.local_compression_ratio("今天先看甲案") < 1.0
    assert stt.local_compression_ratio("好的" * 60) > 2.4


@pytest.mark.parametrize("segments", [None, [hd.stt_segment(compression_ratio=1.2)]])
def test_repeated_sentence_is_filtered_even_without_numbers(segments):
    """模型服務不給數字（或給的數字很正常）：自己算的重複程度還是擋得住「一直重複同一句」。"""
    text, info = Rig(hd.stt_reply("好的" * 60, segments)).rec(sound(30.0))
    assert info["compression_ratio"] > 2.4 and "reject" not in info
    assert whisper_asr.check(text, info, 30.0, "zh") == "repetitive"


def test_gateway_ratio_wins_when_it_is_larger():
    _, info = Rig(hd.stt_reply("今天先看甲案", [hd.stt_segment(compression_ratio=3.14159)])).rec(sound())
    assert info["compression_ratio"] == 3.14


@pytest.mark.parametrize("bad", [hd.reply(None, text="not json"), hd.reply({"msg": "no text"}), hd.reply({"text": 5}),
                                 hd.reply({"text": None})])
def test_unreadable_reply_is_a_gateway_error(bad):
    rig = Rig(bad)
    e = rig.fails("bad_json")
    assert str(e) == MESSAGES["bad_json"] and e.__cause__ is None
    assert len(rig.sent) == 1 and rig.sleeps == []          # 看不懂不是暫時性的錯：不重試


# ---- 回覆之後：轉繁體、擋憑空產生的句子 ----
def test_simplified_reply_is_converted():
    text, info = Rig(hd.stt_reply(" 这个软件的头发后面里面什么复杂，台湾公里皇后 ")).rec(sound(6.0))
    assert text == "這個軟件的頭髮後面裡面什麼複雜，台灣公里皇后"
    assert info["converted"] is True and "reject" not in info


def test_traditional_reply_is_not_marked_converted():
    text, info = Rig(hd.stt_reply("我們在公里之後開會，皇后")).rec(sound(4.0))
    assert text == "我們在公里之後開會，皇后" and info["converted"] is False


def test_english_meeting_is_not_converted():
    rig = Rig(hd.stt_reply("We said 后面 and 这个 once."), language="en")
    text, info = rig.rec(sound(4.0))
    assert text == "We said 后面 and 这个 once." and info["converted"] is False


@pytest.mark.parametrize("language, hotwords, heard", [
    ("zh", None, "以下是繁體中文的會議內容。"),
    ("zh", None, "以下是繁体中文的会议内容"),                 # 用簡體唸回來：先轉繁體再比
    ("zh", None, "會議內容"),
    ("zh", "DemoTool 範例平台", "會提到 DemoTool、範例平台"),
    ("zh", "DemoTool 範例平台", "demotool"),
    ("en", "Kubernetes", "Meeting transcript."),
    ("en", "Kubernetes DemoTool", "Terms: Kubernetes, DemoTool"),
])
def test_prompt_echo_is_rejected(language, hotwords, heard):
    rig = Rig(hd.stt_reply(heard, [hd.stt_segment(heard)]), language=language)
    rig.rec.hotwords = hotwords
    text, info = rig.rec(sound())
    assert info["reject"] == "prompt_echo"
    assert whisper_asr.check(text, info, 3.0, language) == "prompt_echo"
    assert whisper_asr.check(text, {k: v for k, v in info.items() if k != "reject"}, 3.0, language) is None


@pytest.mark.parametrize("language, hotwords, heard, send_prompt", [
    ("zh", None, "內容", True),                                # 不到 4 個字
    ("zh", None, "以下是今天的會議內容", True),                 # 不是整句都在提示裡
    ("zh", "DemoTool", "DemoTool 的範例今天上線", True),
    ("en", None, "Meeting transcript.", True),                 # 英文會議沒有名詞：根本沒送提示
    ("zh", None, "以下是繁體中文的會議內容。", False),           # 這個服務不收提示：沒送就沒有「唸回來」
])
def test_real_speech_is_not_mistaken_for_an_echo(language, hotwords, heard, send_prompt):
    rig = Rig(hd.stt_reply(heard), cfg=SttConfig(model="m", send_prompt=send_prompt), language=language)
    rig.rec.hotwords = hotwords
    text, info = rig.rec(sound())
    assert "reject" not in info and whisper_asr.check(text, info, 3.0, language) is None


@pytest.mark.parametrize("text, dur, language, want", [
    ("今" * 25, 2.0, "zh", "too_dense"),                       # 一秒 12.5 個中文字
    ("今" * 24, 2.0, "zh", None),                              # 剛好 12 個：不算
    ("今" * 9, 0.4, "zh", None),                               # 不到半秒的不看（時間太短，算不準）
    ("今" * 7, 0.5, "zh", "too_dense"),
    ("a" * 81, 2.0, "en", "too_dense"),
    ("a b " * 40, 2.0, "en", None),                            # 空白不算字：一秒 40 個
    ("The quick brown fox jumps over the lazy dog.", 2.5, "en", None),
    ("我們今天討論範例平台的進度", 3.0, "zh", None),
    ("", 3.0, "zh", None),
])
def test_extra_reject_too_dense(text, dur, language, want):
    assert stt.extra_reject(text, "", dur, language) == want


def test_too_dense_reaches_the_filter():
    heard = "今天的會議我們要討論的事情非常非常多請大家仔細聽好每一個字"
    text, info = Rig(hd.stt_reply(heard, [hd.stt_segment(heard)])).rec(sound(1.0))
    assert info["reject"] == "too_dense" and whisper_asr.check(text, info, 0.7, "zh") == "too_dense"


def test_info_is_plain_json():
    cases = [Rig(OK).rec(sound()), Rig(hd.stt_reply("好的" * 60)).rec(sound(30.0)),
             Rig(hd.stt_reply("會議內容")).rec(sound()), Rig(hd.stt_reply("")).rec(sound())]
    for text, info in cases:
        assert isinstance(text, str)
        assert set(info) - {"reject"} == {"avg_logprob", "no_speech_prob", "compression_ratio", "proc_ms", "conf", "converted"}
        assert [type(info[k]) for k in ("avg_logprob", "no_speech_prob", "compression_ratio", "proc_ms", "conf", "converted")] \
            == [float, float, float, int, bool, bool]
        assert type(info.get("reject", "")) is str
        assert json.loads(json.dumps(info, allow_nan=False)) == info
        # LiveASR 寫 asr_filtered.jsonl 時是 {"source", "t_start", "t_end", "text", "reason", **info}：不能蓋到那幾欄
        assert not set(info) & {"source", "t_start", "t_end", "text", "reason"}
    assert whisper_asr.check(*cases[3], 3.0, "zh") == "empty"


# ---- 開會中：等多久、重試 ----
@pytest.mark.parametrize("sec, timeout_sec, want", [(1.0, 20.0, 10.0), (5.0, 20.0, 15.0), (20.0, 20.0, 20.0),
                                                   (0.3, 20.0, 10.0), (9.0, 60.0, 27.0), (5.0, 8.0, 8.0)])
def test_live_timeout_follows_the_sentence_length(sec, timeout_sec, want):
    rig = Rig(hd.stt_reply("好的，沒問題"), cfg=SttConfig(model="m", timeout_sec=timeout_sec))
    rig.rec(sound(sec))
    assert rig.sent[0]["timeout"] == pytest.approx(want)


@pytest.mark.parametrize("kind", ["timeout", "network", "server"])
def test_one_retry_on_a_transient_error(kind):
    rig = Rig(err(kind), OK)
    text, _ = rig.rec(sound())
    assert text == TEXT and len(rig.sent) == 2 and rig.sleeps == [0.5]
    assert rig.sent[0]["wav"] == rig.sent[1]["wav"] and rig.sent[0]["fields"] == rig.sent[1]["fields"]


def test_only_one_retry():
    rig = Rig(err("server", status=502), err("network"), OK)
    e = rig.fails("network")
    assert len(rig.sent) == 2 and rig.sleeps == [0.5]
    assert str(e) == MESSAGES["network"] and e.plain is True and e.__cause__ is None


@pytest.mark.parametrize("kind", ["auth", "not_found", "cert", "redirect", "html", "blocked", "too_large", "bad_json",
                                  "bad_request"])
def test_no_retry_on_a_permanent_error(kind):
    rig = Rig(err(kind), OK)
    rig.fails(kind)
    assert len(rig.sent) == 1 and rig.sleeps == []


@pytest.mark.parametrize("retry_after, want", [(None, 1.0), (2, 2.0), (0.25, 0.25), (30, 5.0), (600, 5.0), (0, 1.0)])
def test_rate_limit_waits_at_most_five_seconds(retry_after, want):
    rig = Rig(err("rate_limit", status=429, retry_after=retry_after), OK)
    assert rig.rec(sound())[0] == TEXT
    assert rig.sleeps == [want] and len(rig.sent) == 2


def test_no_retry_when_the_first_attempt_already_took_ten_seconds():
    rig = Rig()
    rig.gw.script("transcribe", slow(rig, 10.0, err("timeout")), OK)
    rig.fails("timeout")
    assert len(rig.sent) == 1 and rig.sleeps == []
    quick = Rig()
    quick.gw.script("transcribe", slow(quick, 9.9, err("server")), OK)
    assert quick.rec(sound())[0] == TEXT and len(quick.sent) == 2


# ---- 斷路器 ----
def test_breaker_opens_after_three_failed_sentences():
    rig = Rig(err("server"))
    for _ in range(3):
        rig.fails("server")
    assert len(rig.sent) == 6                       # 每句送兩次（重試一次）
    for _ in range(5):                              # 開著：不送，直接失敗，錯誤是上一次那一種
        e = rig.fails("server")
        assert str(e) == MESSAGES["server"] and e.plain is True
    assert len(rig.sent) == 6 and len(rig.sleeps) == 3


def test_two_failures_do_not_open_it_and_a_success_starts_over():
    rig = Rig(err("network"), err("network"), err("network"), err("network"), OK, err("network"))
    rig.fails("network")
    rig.fails("network")
    assert rig.rec(sound())[0] == TEXT              # 成功：重新算
    rig.fails("network")
    rig.fails("network")
    n = len(rig.sent)
    rig.fails("network")                            # 第三句還是有送
    assert len(rig.sent) == n + 2
    rig.fails("network")                            # 現在才開
    assert len(rig.sent) == n + 2


def test_breaker_opens_after_two_timeouts_in_a_row():
    rig = Rig()
    rig.gw.script("transcribe", slow(rig, 20.0, err("timeout")))
    rig.fails("timeout", sound(20.0))
    rig.fails("timeout", sound(20.0))
    assert len(rig.sent) == 2                       # 等了 20 秒的不重試
    rig.fails("timeout")
    assert len(rig.sent) == 2


def test_a_timeout_then_another_kind_is_not_two_timeouts():
    rig = Rig()
    rig.gw.script("transcribe", slow(rig, 20.0, err("timeout")), slow(rig, 20.0, err("server")),
                  slow(rig, 20.0, err("timeout")), OK)
    rig.fails("timeout")
    rig.fails("server")
    assert len(rig.sent) == 2                       # 一次逾時、一次別的錯：還沒開
    rig.fails("timeout")                            # 第三句失敗：這時才因為「連續三句」而開
    assert len(rig.sent) == 3
    rig.fails("timeout")
    assert len(rig.sent) == 3


@pytest.mark.parametrize("kind", ["auth", "not_found", "cert", "redirect", "html", "blocked"])
def test_breaker_opens_at_once_for_errors_that_will_not_go_away(kind):
    rig = Rig(err(kind))
    rig.fails(kind)
    rig.fails(kind)
    rig.fails(kind)
    assert len(rig.sent) == 1


@pytest.mark.parametrize("kind", ["bad_request", "too_large", "bad_json"])
def test_one_odd_clip_does_not_silence_the_next_sentences(kind):
    rig = Rig(err(kind), err(kind), OK)
    rig.fails(kind)
    rig.fails(kind)
    assert rig.rec(sound())[0] == TEXT and len(rig.sent) == 3


def test_breaker_tries_one_sentence_after_thirty_seconds_and_success_closes_it():
    rig = Rig(err("auth", status=401), OK)
    rig.fails("auth")
    rig.clock.now += 29.9
    rig.fails("auth")
    assert len(rig.sent) == 1
    rig.clock.now += 0.2
    assert rig.rec(sound())[0] == TEXT              # 時間到：拿這一句試，成功就關上
    assert rig.rec(sound())[0] == TEXT
    assert len(rig.sent) == 3


def test_a_failed_trial_keeps_it_open_for_another_thirty_seconds():
    rig = Rig(err("auth"), err("server"), err("server"), OK)
    rig.fails("auth")
    rig.clock.now += 31
    rig.fails("server")                             # 試的那一句也失敗（含一次重試）
    assert len(rig.sent) == 3
    rig.fails("server")                             # 又開著：不送
    assert len(rig.sent) == 3
    rig.clock.now += 31
    assert rig.rec(sound())[0] == TEXT


def test_reset_closes_the_breaker():
    rig = Rig(err("auth"), OK)
    rig.fails("auth")
    rig.fails("auth")
    rig.rec.reset()                                 # 伺服器在每場會議、每次補做開始時呼叫
    assert rig.rec(sound())[0] == TEXT and len(rig.sent) == 2


def test_breaker_belongs_to_one_recognizer_but_the_dialect_is_shared():
    a = Rig(err("auth"))
    a.fails("auth")
    b = Rig(OK, dialect=a.dialect, gw=hd.StubGateway())
    assert b.rec(sound())[0] == TEXT and b.rec.dialect is a.rec.dialect


# ---- 模型服務不收某個參數：少送一點 ----
@pytest.mark.parametrize("hint, label, changed", [
    ("prompt", "prompt", {"send_prompt": False}),
    ("language", "language", {"send_language": False}),
    ("temperature", "temperature", {}),
    ("response_format", "verbose_json", {"response_format": "json"}),
    ("content-type", "audio/wav", {"mime": "application/octet-stream"}),
])
def test_step_down_on_a_named_parameter(hint, label, changed, caplog):
    caplog.set_level(logging.DEBUG)
    rig = Rig()
    rig.gw.script("transcribe", rejecting(hint))
    text, info = rig.rec(sound())
    assert text == TEXT and "reject" not in info     # 同一句馬上再送，成功
    first, second = rig.sent
    assert rig.sleeps == []                          # 不算重試，也不等
    assert first["wav"] == second["wav"] and first["timeout"] == second["timeout"]
    if hint in ("prompt", "language", "temperature"):
        assert hint in first["fields"] and hint not in second["fields"]
        assert {k: v for k, v in first["fields"].items() if k != hint} == second["fields"]
    elif hint == "response_format":
        assert (first["fields"]["response_format"], second["fields"]["response_format"]) == ("verbose_json", "json")
    else:
        assert (first["mime"], second["mime"]) == ("audio/wav", "application/octet-stream")
    assert stepped_warnings(caplog) == [f"公司的語音辨識不接受「{label}」，這次執行已經改用它接受的送法。"]
    assert rig.dialect.as_config(CFG) == SttConfig(model=hd.STT_MODEL, **changed)
    assert rig.dialect.send_temperature is (hint != "temperature")

    # 同一份 Dialect 做出來的第二個辨識器：一開始就用新的送法，不再試、也不再記一次
    other = Rig(dialect=rig.dialect)
    other.gw.script("transcribe", rejecting(hint))
    assert other.rec(sound())[0] == TEXT and len(other.sent) == 1
    assert len(stepped_warnings(caplog)) == 1
    assert rig.rec(sound())[0] == TEXT and len(rig.sent) == 3


def test_step_down_does_not_use_up_the_retry():
    rig = Rig(err("bad_request", status=400, hint="prompt"), err("server", status=503), OK)
    assert rig.rec(sound())[0] == TEXT
    assert len(rig.sent) == 3 and rig.sleeps == [0.5]
    assert ["prompt" in d["fields"] for d in rig.sent] == [True, False, False]


def test_hintless_rejection_is_not_stepped_while_live(caplog):
    caplog.set_level(logging.DEBUG)
    rig = Rig(err("bad_request", status=400), OK)
    before = rig.dialect.snapshot()
    e = rig.fails("bad_request")
    assert str(e) == "公司的模型服務不接受這個請求的格式"
    assert len(rig.sent) == 1 and rig.dialect.snapshot() == before and stepped_warnings(caplog) == []


@pytest.mark.parametrize("hint", ["context", "max_tokens", "json_schema", "enable_thinking"])
def test_hint_about_something_else_is_not_stepped(hint):
    rig = Rig(err("bad_request", status=400, hint=hint), OK)
    before = rig.dialect.snapshot()
    rig.fails("bad_request")
    assert len(rig.sent) == 1 and rig.dialect.snapshot() == before


def test_hint_naming_a_parameter_that_was_not_sent_is_not_stepped():
    """英文會議、沒有名詞：這次根本沒送 prompt。服務說「prompt 不行」和這次的請求對不上，不能因此改送法。"""
    rig = Rig(err("bad_request", status=400, hint="prompt"), OK, language="en")
    rig.fails("bad_request")
    assert len(rig.sent) == 1 and rig.dialect.send_prompt is True


def test_nothing_left_to_change_is_a_plain_failure():
    cfg = SttConfig(model="m", response_format="json")
    rig = Rig(err("bad_request", status=400, hint="response_format"), OK, cfg=cfg)
    rig.fails("bad_request")
    assert len(rig.sent) == 1 and rig.dialect.response_format == "json"


def test_at_most_four_steps_for_one_sentence(caplog):
    caplog.set_level(logging.DEBUG)
    hints = iter(["prompt", "language", "temperature", "response_format", "content-type", "prompt"])
    rig = Rig(lambda d: err("bad_request", status=400, hint=next(hints)))
    rig.fails("bad_request")
    assert len(rig.sent) == 5                        # 第一次加四次改送法
    assert rig.dialect.snapshot() == ("json", "audio/wav", False, False, False)
    assert len(stepped_warnings(caplog)) == 4


def test_another_thread_already_stepped_so_the_sentence_is_just_sent_again():
    rig = Rig()

    def answer(d):
        if "prompt" in d["fields"]:
            rig.dialect.step("prompt")               # 別的執行緒搶先改了
            return err("bad_request", status=400, hint="prompt")
        return OK
    rig.gw.script("transcribe", answer)
    assert rig.rec(sound())[0] == TEXT and len(rig.sent) == 2


def test_dialect_steps_only_one_way():
    d = stt.Dialect(CFG)
    assert d.snapshot() == ("verbose_json", "audio/wav", True, True, True)
    assert d.step("prompt") == "prompt" and d.step("prompt") is None
    assert d.step("response_format") == "verbose_json" and d.step("response_format") is None
    assert d.step("content-type") == "audio/wav" and d.step("content-type") is None
    assert d.step("language") == "language" and d.step("language") is None
    assert d.step("temperature") == "temperature" and d.step("temperature") is None
    assert d.step("") is None and d.step("context") is None and d.step("json_schema") is None
    assert d.snapshot() == ("json", "application/octet-stream", False, False, False)
    assert d.step_blind() is None


def test_dialect_blind_order_snapshot_and_config():
    d = stt.Dialect(CFG)
    snap = d.snapshot()
    assert [d.step_blind() for _ in range(5)] == ["prompt", "verbose_json", "audio/wav", "language+temperature", None]
    assert d.as_config(SttConfig(model="x", timeout_sec=33.0)) == SttConfig(
        model="x", response_format="json", mime="application/octet-stream", send_language=False, send_prompt=False,
        timeout_sec=33.0)
    d.restore(snap)
    assert d.snapshot() == snap and d.as_config(CFG) == CFG
    start = stt.Dialect(SttConfig(model="m", response_format="json", send_prompt=False))
    assert [start.step_blind() for _ in range(3)] == ["audio/wav", "language+temperature", None]
    half = stt.Dialect(CFG)
    half.step("temperature")
    half.step("prompt"), half.step("response_format"), half.step("content-type")
    assert half.step_blind() == "language" and half.step_blind() is None


# ---- 補做辨識：自己等、自己重試 ----
def test_patient_waits_what_the_gateway_says():
    rig = Rig(*[err("rate_limit", status=429, retry_after=7)] * 3, OK)
    text, info = rig.rec.patient(sound())
    assert text == TEXT and rig.sleeps == [7.0, 7.0, 7.0] and len(rig.sent) == 4


def test_patient_backs_off_when_the_gateway_gives_no_time():
    rig = Rig(*[err("rate_limit", status=429)] * 3, OK)
    assert rig.rec.patient(sound())[0] == TEXT
    assert rig.sleeps == [2.0, 4.0, 8.0]


def test_patient_gives_up_after_eight_rate_limits():
    rig = Rig(err("rate_limit", status=429))
    with pytest.raises(GatewayError) as e:
        rig.rec.patient(sound())
    assert e.value.kind == "rate_limit" and len(rig.sent) == 8
    assert rig.sleeps == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]


def test_patient_caps_a_long_retry_after_at_sixty():
    rig = Rig(err("rate_limit", status=429, retry_after=3600), err("rate_limit", status=429, retry_after=0), OK)
    assert rig.rec.patient(sound())[0] == TEXT
    assert rig.sleeps == [60.0, 0.0]


@pytest.mark.parametrize("kind", ["timeout", "network", "server"])
def test_patient_retries_outages(kind):
    rig = Rig(err(kind), err(kind), OK)
    assert rig.rec.patient(sound())[0] == TEXT
    assert rig.sleeps == [2.0, 5.0] and len(rig.sent) == 3
    never = Rig(err(kind))
    with pytest.raises(GatewayError) as e:
        never.rec.patient(sound())
    assert e.value.kind == kind and len(never.sent) == 4 and never.sleeps == [2.0, 5.0, 10.0]


@pytest.mark.parametrize("kind", ["auth", "not_found", "cert", "redirect", "html", "blocked", "too_large", "bad_json",
                                  "bad_request"])
def test_patient_raises_at_once_when_waiting_cannot_help(kind):
    rig = Rig(err(kind), OK)
    with pytest.raises(GatewayError) as e:
        rig.rec.patient(sound())
    assert e.value.kind == kind and len(rig.sent) == 1 and rig.sleeps == []


def test_patient_ignores_an_open_breaker_and_closes_it():
    rig = Rig(err("auth"), OK)
    rig.fails("auth")
    rig.fails("auth")                               # 開著
    assert len(rig.sent) == 1
    assert rig.rec.patient(sound())[0] == TEXT      # 補做：照送
    assert rig.rec(sound())[0] == TEXT              # 而且斷路器關上了
    assert len(rig.sent) == 3


def test_patient_does_not_trip_the_breaker_for_the_next_meeting():
    rig = Rig(err("auth"), OK)
    with pytest.raises(GatewayError):
        rig.rec.patient(sound())
    assert rig.rec(sound())[0] == TEXT


@pytest.mark.parametrize("timeout_sec, want", [(20.0, 60.0), (5.0, 60.0), (90.0, 90.0)])
def test_patient_timeout(timeout_sec, want):
    rig = Rig(OK, cfg=SttConfig(model="m", timeout_sec=timeout_sec))
    rig.rec.patient(sound(1.0))
    assert rig.sent[0]["timeout"] == want


def test_patient_steps_down_like_live():
    rig = Rig()
    rig.gw.script("transcribe", rejecting("response_format"))
    assert rig.rec.patient(sound())[0] == TEXT
    assert len(rig.sent) == 2 and rig.sleeps == [] and rig.dialect.response_format == "json"


def test_patient_gives_the_same_result_as_live():
    reply = hd.stt_reply("这个软件", [hd.stt_segment(avg_logprob=-0.3)])
    assert Rig(reply).rec.patient(sound()) == Rig(reply).rec(sound())


def test_patient_is_what_recover_calls():
    """live.recover 拿到的是 rec.patient：一個收聲音、回（文字, info）的函式，結果能直接交給 whisper_asr.check。"""
    rig = Rig(err("rate_limit", status=429, retry_after=1), OK)
    recognize = rig.rec.patient
    text, info = recognize(sound())
    assert whisper_asr.check(text, info, 3.0, rig.rec.language) is None


# ---- 測試連線 ----
def test_probe_sends_only_the_fixed_sound_and_prompt():
    gw = hd.StubGateway().script("transcribe", hd.stt_reply(""))        # 沒有人聲：空的回覆也算通過
    cfg, tried = stt.probe(gw, CFG)
    assert cfg == CFG and tried == ["verbose_json+prompt"]
    (d,) = gw.sent("transcribe")
    assert d["wav"] == stt.wav_bytes(stt.test_audio())
    assert d["fields"] == {"model": hd.STT_MODEL, "temperature": "0", "response_format": "verbose_json",
                           "language": "zh", "prompt": "以下是繁體中文的會議內容。"}
    assert d["timeout"] == 60.0 and d["mime"] == "audio/wav"


def test_probe_timeout_is_patient():
    gw = hd.StubGateway().script("transcribe", OK)
    stt.probe(gw, SttConfig(model="m", timeout_sec=100.0))
    assert gw.sent("transcribe")[0]["timeout"] == 100.0


def test_test_audio_is_fixed_and_quiet():
    a, b = stt.test_audio(), stt.test_audio()
    assert a.dtype == np.float32 and len(a) == 2 * SR and np.array_equal(a, b)
    assert 0.03 < np.abs(a).max() < 0.1
    spectrum = np.abs(np.fft.rfft(a))
    assert abs(np.argmax(spectrum) * SR / len(a) - 440.0) < 1.0


@pytest.mark.parametrize("stop_at, want, tried", [
    ("prompt", {"send_prompt": False}, ["verbose_json+prompt", "verbose_json"]),
    ("response_format", {"send_prompt": False, "response_format": "json"}, ["verbose_json+prompt", "verbose_json", "json"]),
    ("content-type", {"send_prompt": False, "response_format": "json", "mime": "application/octet-stream"},
     ["verbose_json+prompt", "verbose_json", "json", "json+octet-stream"]),
    ("language+temperature", {"send_prompt": False, "response_format": "json", "mime": "application/octet-stream",
                              "send_language": False},
     ["verbose_json+prompt", "verbose_json", "json", "json+octet-stream", "json+octet-stream-language-temperature"]),
])
@pytest.mark.parametrize("status", [400, 415, 422])
def test_probe_walks_blind_in_the_fixed_order(stop_at, want, tried, status, caplog):
    caplog.set_level(logging.DEBUG)
    gw = hd.StubGateway().script("transcribe", rejecting(stop_at, hint=False, status=status))
    shared_dialect = stt.Dialect(CFG)
    cfg, got = stt.probe(gw, CFG, dialect=shared_dialect)
    assert cfg == SttConfig(model=hd.STT_MODEL, **want) and got == tried
    assert len(gw.sent("transcribe")) == len(tried)
    assert shared_dialect.as_config(CFG) == cfg                          # 找到的送法馬上生效
    assert shared_dialect.send_temperature is (stop_at != "language+temperature")
    labels = {"prompt": ["prompt"], "response_format": ["prompt", "verbose_json"],
              "content-type": ["prompt", "verbose_json", "audio/wav"],
              "language+temperature": ["prompt", "verbose_json", "audio/wav", "language", "temperature"]}[stop_at]
    assert stepped_warnings(caplog) == [stt.STT_STEPPED.format(what=x) for x in labels]
    # 開會時用同一份 Dialect：第一句就用找到的送法
    rig = Rig(dialect=shared_dialect, gw=gw)
    assert rig.rec(sound())[0] == TEXT and len(gw.sent("transcribe")) == len(tried) + 1


def test_probe_follows_a_hint_when_there_is_one():
    gw = hd.StubGateway().script("transcribe", rejecting("response_format"))
    cfg, tried = stt.probe(gw, CFG)
    assert cfg == SttConfig(model=hd.STT_MODEL, response_format="json") and tried == ["verbose_json+prompt", "json+prompt"]


def test_probe_without_a_dialect_uses_a_fresh_one():
    gw = hd.StubGateway().script("transcribe", rejecting("prompt", hint=False))
    start = SttConfig(model="m", response_format="json", mime="application/octet-stream", timeout_sec=30.0)
    cfg, tried = stt.probe(gw, start)
    assert cfg == SttConfig(model="m", response_format="json", mime="application/octet-stream", send_prompt=False,
                            timeout_sec=30.0)
    assert tried == ["json+prompt+octet-stream", "json+octet-stream"]


@pytest.mark.parametrize("kind", ["timeout", "network", "rate_limit", "server", "auth", "not_found", "cert", "redirect",
                                  "html", "blocked", "too_large", "bad_json"])
def test_probe_ends_at_once_on_errors_that_say_nothing_about_formats(kind, caplog):
    caplog.set_level(logging.DEBUG)
    gw = hd.StubGateway().script("transcribe", err(kind), OK)
    d = stt.Dialect(CFG)
    with pytest.raises(GatewayError) as e:
        stt.probe(gw, CFG, dialect=d)
    assert e.value.kind == kind and len(gw.sent("transcribe")) == 1
    assert d.snapshot() == ("verbose_json", "audio/wav", True, True, True) and stepped_warnings(caplog) == []


def test_probe_that_never_succeeds_puts_the_dialect_back(caplog):
    caplog.set_level(logging.DEBUG)
    gw = hd.StubGateway().script("transcribe", rejecting("everything", hint=False))
    d = stt.Dialect(CFG)
    with pytest.raises(GatewayError) as e:
        stt.probe(gw, CFG, dialect=d)
    assert e.value.kind == "bad_request" and str(e.value) == MESSAGES["bad_request"]
    assert len(gw.sent("transcribe")) == 5           # 原本的送法，加四種少送的
    assert d.snapshot() == ("verbose_json", "audio/wav", True, True, True)
    assert stepped_warnings(caplog) == []            # 沒有成功就沒有「已經改用」這回事


def test_probe_puts_the_dialect_back_when_a_later_request_fails_another_way():
    gw = hd.StubGateway().script("transcribe", err("bad_request", status=400), err("bad_request", status=400, hint="language"),
                                 err("server", status=500))
    d = stt.Dialect(CFG)
    with pytest.raises(GatewayError) as e:
        stt.probe(gw, CFG, dialect=d)
    assert e.value.kind == "server" and len(gw.sent("transcribe")) == 3
    assert d.snapshot() == ("verbose_json", "audio/wav", True, True, True)


def test_probe_sends_at_most_six_requests():
    hints = iter(["prompt", "response_format", "content-type", "language", "temperature"] + [""] * 9)
    gw = hd.StubGateway().script("transcribe", lambda d: err("bad_request", status=400, hint=next(hints)))
    d = stt.Dialect(CFG)
    with pytest.raises(GatewayError):
        stt.probe(gw, CFG, dialect=d)
    assert len(gw.sent("transcribe")) == 6
    assert d.snapshot() == ("verbose_json", "audio/wav", True, True, True)


def test_probe_never_waits_or_retries():
    """測試連線只問一次：連不上就說連不上，不像補做辨識那樣一直等（啟動時不能卡好幾分鐘）。"""
    gw = hd.StubGateway().script("transcribe", err("rate_limit", status=429, retry_after=1), OK)
    with pytest.raises(GatewayError):
        stt.probe(gw, CFG)
    assert len(gw.sent("transcribe")) == 1


# ---- 辨識器這個物件 ----
def test_recognizer_attributes():
    rig = Rig()
    rec = rig.rec
    assert rec.clears_error is True and rec.sends_data is True and rec.provider == "gateway"
    assert rec.name == hd.STT_MODEL and rec.client is rig.gw
    assert rec.language == "zh" and rec.hotwords is None
    assert callable(rec.patient) and callable(rec.reset)
    assert stt.GatewayRecognizer(rig.gw, CFG, dialect=rig.dialect, language="en").language == "en"
    assert stt.GatewayRecognizer(rig.gw, CFG, dialect=rig.dialect).language == "zh"


def test_dialect_is_required():
    with pytest.raises(TypeError):
        stt.GatewayRecognizer(hd.StubGateway(), CFG)
    with pytest.raises(TypeError):
        stt.GatewayRecognizer(hd.StubGateway(), CFG, stt.Dialect(CFG))   # 一定要用名稱給


def test_where_the_audio_goes_is_recorded():
    rec = Rig().rec
    assert dest.of(rec) == {"provider": "gateway", "host": "127.0.0.1", "model": hd.STT_MODEL,
                            "origin": "http://127.0.0.1:9"}
    assert dest.host_of(rec) == "127.0.0.1"
    other = stt.GatewayRecognizer(hd.StubGateway("https://gw.example.internal:8443/v1"), SttConfig(model="breeze-x"),
                                  dialect=stt.Dialect(CFG))
    assert dest.of(other) == {"provider": "gateway", "host": "gw.example.internal", "model": "breeze-x",
                              "origin": "https://gw.example.internal:8443"}


def test_nothing_about_the_meeting_is_logged(caplog):
    caplog.set_level(logging.DEBUG)
    rig = Rig(err("bad_request", status=400, hint="language"), err("server"), OK, err("auth"))
    rig.rec.hotwords = "機密專案代號"
    rig.rec(sound())
    rig.fails("auth")
    rig.fails("auth")
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert TEXT not in logged and "機密專案代號" not in logged and "會議內容" not in logged
    assert "公司的語音辨識不接受「language」" in logged


def test_module_does_not_pull_in_heavy_or_forbidden_packages():
    code = ("import sys\n"
            "import meeting_tool.desk.stt as stt\n"
            "from meeting_tool.desk.shared import SttConfig\n"
            "stt.GatewayRecognizer(object(), SttConfig(model='m'), dialect=stt.Dialect(SttConfig(model='m')))\n"
            "stt.wav_bytes(stt.test_audio()); stt.estimate_prompt_tokens('範例'); stt.build_prompt('zh', 'a')\n"
            "bad = sorted(m for m in sys.modules if m.split('.')[0] in ('faster_whisper', 'ctranslate2', 'tokenizers',\n"
            "             'huggingface_hub', 'torch', 'anthropic', 'httpx', 'httpx2', 'onnxruntime', 'keyring'))\n"
            "ours = sorted(m for m in sys.modules if m.startswith('meeting_tool.'))\n"
            "print(bad, ours)\n")
    out = subprocess.run([sys.executable, "-X", "utf8", "-c", code], capture_output=True, text=True, encoding="utf-8",
                         timeout=120, cwd=str(ROOT))
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[] ['meeting_tool.desk', 'meeting_tool.desk.shared', 'meeting_tool.desk.stt', 'meeting_tool.desk.zh_tw']"


# ---- whisper_asr.check 的接縫 ----
GOOD = {"avg_logprob": -0.2, "no_speech_prob": 0.01, "compression_ratio": 1.3, "proc_ms": 80}


def test_check_honours_reject_first():
    assert whisper_asr.check("這是一句正常的話", {**GOOD, "reject": "prompt_echo"}, 3.0, "zh") == "prompt_echo"
    assert whisper_asr.check("這是一句正常的話", {**GOOD, "reject": "too_dense"}, 3.0, "zh") == "too_dense"
    assert whisper_asr.check("", {**GOOD, "reject": "prompt_echo"}, 3.0, "zh") == "prompt_echo"   # 排在所有規則前面
    assert whisper_asr.check("這是一句正常的話", {"reject": "anything"}, 3.0, "zh") == "anything"  # 不必有別的欄位


@pytest.mark.parametrize("text, info, dur, language, want", [
    ("這是一句正常的話", GOOD, 3.0, "zh", None),
    ("", GOOD, 2.0, "zh", "empty"),
    ("謝謝觀看！", GOOD, 2.0, "zh", "blacklist"),
    ("好" * 22, {**GOOD, "compression_ratio": 3.1}, 3.0, "zh", "repetitive"),
    ("嗯", {**GOOD, "no_speech_prob": 0.9, "avg_logprob": -0.9}, 3.0, "zh", "no_speech"),
    ("嗯", {**GOOD, "avg_logprob": -1.3}, 0.6, "zh", "short_low_conf"),
    ("對", GOOD, 0.8, "en", "wrong_language"),
    ("OK", GOOD, 0.8, "zh", None),
])
def test_home_info_is_checked_exactly_as_before(text, info, dur, language, want):
    """家用辨識的 info 沒有 reject 這一欄：結果和加接縫之前一樣；有這一欄但是空的也一樣。"""
    assert "reject" not in info
    assert whisper_asr.check(text, info, dur, language) == want
    assert whisper_asr.check(text, {**info, "reject": ""}, dur, language) == want
    assert whisper_asr.check(text, {**info, "reject": None}, dur, language) == want


def test_home_recognizer_has_none_of_the_desk_markers():
    rec = whisper_asr.Recognizer
    assert not hasattr(rec, "clears_error") and not hasattr(rec, "patient") and not hasattr(rec, "reset")
    assert rec.sends_data is False and rec.name == "breeze-asr-25"
    assert not hasattr(RuntimeError("x"), "plain") and not hasattr(OSError("x"), "plain")


# ---- ASRWorker 的接縫 ----
def job(i: int) -> whisper_asr.Job:
    return whisper_asr.Job("sys", sound(1.0), float(i), i + 1.5, "pause", i * SR, (i + 1) * SR)


def run_worker(recognize, n: int):
    """一句一句送，每句做完記下 worker.error。回傳（每句之後的 error, 成功的文字, 失敗的句子開始時間, worker）。"""
    results, failed, seen = [], [], []
    worker = whisper_asr.ASRWorker(recognize, lambda j, text, info: results.append(text), lambda j: failed.append(j.t_start))
    try:
        for i in range(n):
            worker.submit(job(i))
            assert worker.drain(20)
            seen.append(worker.error)
    finally:
        worker.stop()
    return seen, results, failed, worker


def asr_records(caplog):
    return [r for r in caplog.records if r.name == "meeting_tool.asr"]


def test_worker_shows_the_plain_sentence_and_clears_it_after_a_good_sentence(caplog):
    caplog.set_level(logging.DEBUG)

    class Remote:
        clears_error = True

        def __init__(self):
            self.script = [GatewayError("network"), "第二句", "第三句"]

        def __call__(self, audio):
            r = self.script.pop(0)
            if isinstance(r, Exception):
                raise r
            return r, dict(GOOD)

    seen, results, failed, worker = run_worker(Remote(), 3)
    assert seen == ["連不上公司的模型服務（請確認這台電腦連著公司網路）", "", ""]
    assert "GatewayError" not in seen[0]
    assert results == ["第二句", "第三句"] and failed == [0.0] and worker.done_jobs == 3
    (rec,) = asr_records(caplog)
    assert rec.levelno == logging.WARNING and not rec.exc_info       # 一行，沒有 traceback
    assert rec.getMessage() == "辨識失敗：sys 0.0–1.5：連不上公司的模型服務（請確認這台電腦連著公司網路）"


def test_worker_keeps_home_behaviour_for_a_home_recognizer(caplog):
    caplog.set_level(logging.DEBUG)
    script = [RuntimeError("x"), "第二句", "第三句"]

    def home(audio):                                 # 沒有 clears_error；例外沒有 plain
        r = script.pop(0)
        if isinstance(r, Exception):
            raise r
        return r, dict(GOOD)

    seen, results, failed, worker = run_worker(home, 3)
    assert seen == ["RuntimeError: x"] * 3           # 一直留著（今天就是這樣）
    assert results == ["第二句", "第三句"] and failed == [0.0] and worker.done_jobs == 3
    (rec,) = asr_records(caplog)
    assert rec.levelno == logging.ERROR and rec.exc_info and rec.exc_info[0] is RuntimeError
    assert rec.getMessage() == "辨識失敗：sys 0.0–1.5"


def test_worker_plain_error_without_clears_error_stays(caplog):
    """兩個接縫各看各的：例外是給人看的句子就照樣顯示；辨識器沒有說「恢復了要收掉」就不收。"""
    script = [GatewayError("auth"), "第二句"]

    def recognize(audio):
        r = script.pop(0)
        if isinstance(r, Exception):
            raise r
        return r, dict(GOOD)

    seen, _, failed, _ = run_worker(recognize, 2)
    assert seen == ["公司的模型服務不接受這把金鑰（可能打錯、過期或沒有權限）"] * 2 and failed == [0.0]


def test_worker_clears_an_ordinary_error_too_when_the_recognizer_says_so(caplog):
    caplog.set_level(logging.DEBUG)

    class Remote:
        clears_error = True
        script = [ValueError("壞掉的回覆"), "第二句"]

        def __call__(self, audio):
            r = self.script.pop(0)
            if isinstance(r, Exception):
                raise r
            return r, dict(GOOD)

    seen, _, _, _ = run_worker(Remote(), 2)
    assert seen == ["ValueError: 壞掉的回覆", ""]
    assert asr_records(caplog)[0].exc_info           # 不是給人看的句子：照舊記下整段


def test_worker_does_not_clear_when_storing_the_result_fails():
    class Remote:
        clears_error = True

        def __call__(self, audio):
            return "一句話", dict(GOOD)

    def broken(j, text, info):
        raise OSError("寫不進去")
    worker = whisper_asr.ASRWorker(Remote(), broken, lambda j: None)
    try:
        worker.submit(job(0))
        assert worker.drain(20)
        assert worker.error == "OSError: 寫不進去"
        worker.submit(job(1))
        assert worker.drain(20)
        assert worker.error == "OSError: 寫不進去"
    finally:
        worker.stop()


def test_worker_with_the_real_recognizer_through_an_outage(caplog):
    """真的 GatewayRecognizer 接在 ASRWorker 上：服務斷掉時每句一行警告、畫面上是那句話；恢復後自己收掉。"""
    caplog.set_level(logging.WARNING)
    rig = Rig(err("network"), err("network"), err("auth", status=401), OK)
    #         第 1 句（重試一次）              第 2 句：一次就開斷路器    之後都正常
    results, failed, seen = [], [], []
    worker = whisper_asr.ASRWorker(rig.rec, lambda j, text, info: results.append(text), lambda j: failed.append(j.t_start))
    try:
        for i in range(5):
            if i == 3:
                rig.clock.now += 31                  # 過了 30 秒：下一句拿來試
            worker.submit(job(i))
            assert worker.drain(20)
            seen.append(worker.error)
    finally:
        worker.stop()
    assert seen == [MESSAGES["network"], MESSAGES["auth"], MESSAGES["auth"], "", ""]
    assert failed == [0.0, 1.0, 2.0] and results == [TEXT, TEXT]
    assert len(rig.sent) == 5                        # 第 3 句沒有送（斷路器開著）
    records = asr_records(caplog)
    assert len(records) == 3 and all(r.levelno == logging.WARNING and not r.exc_info for r in records)
    assert hd.TEST_KEY not in caplog.text and "Traceback" not in caplog.text and "GatewayError" not in caplog.text
