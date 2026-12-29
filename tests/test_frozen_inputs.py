"""凍結測試：送給 Claude 的提示、每次呼叫的輸入、組出來的請求。

這些雜湊值固定住既有的提示、輸入、請求：一個字都不能變，會議中的分析、重複檢查、重點彙整、手動提問、翻譯，還有會後補辨識的補分析，
送出去的內容都要和以前完全一樣，舊會議也才能照樣重播。

這裡的測試失敗，代表改到了既有的提示或輸入，請先找出是哪裡改到的。不要直接改這裡的數字讓測試通過：
真的要改提示時，要換新的版本號（例如 p3-7、dd-3、rc-2、qa-6、tr-2），舊版本的提示原封不動留著，再更新這裡。

分三部分：
1. 提示常數（系統提示、輸出格式）的雜湊值，以及版本號、決定輸入內容的參數。
2. 固定的小輸入，交給真的 ClaudeLLM／ClaudeTranslate，假連線收到的完整請求（模型、max_tokens、effort、快取點、
   組出來的文字）的雜湊值。
3. 三場假會議（p3-4、p3-5、p3-6）照真的流程跑完（每輪分析、重複檢查、重點彙整、手動提問、翻譯、會後補辨識），
   會議資料庫裡 llm_calls、dedup_calls、recap_calls、ask_calls、translate_calls 每一列輸入的雜湊值，依先後。

全部用假的連線，不連網、不花錢；會議資料放在 tmp_path，不碰 data 資料夾。
"""
import hashlib
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from meeting_tool import _p08, analyzer, claude
from meeting_tool import ask as ask_mod
from meeting_tool import glossary as gl
from meeting_tool import pins as pins_mod
from meeting_tool import project as pj
from meeting_tool import recap as recap_mod
from meeting_tool import store as st
from meeting_tool import translate as translate_mod
from meeting_tool.analyzer import P3, P3_1, P3_2, P3_3, P3_4, P3_5, P3_6, Pipeline
from meeting_tool.ask import Asker
from meeting_tool.build import attach_pins, attach_project, attach_recap
from meeting_tool.claude import ClaudeLLM, ClaudeTranslate
from meeting_tool.recovered import after_recover
from meeting_tool.replay import run_replay
from meeting_tool.translate import Translator


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("MEETING_TOOL_DATA", str(tmp_path / "data"))
    return tmp_path


def sha(x) -> str:
    """字串取 UTF-8 的 sha256；其他（dict、list）先 json.dumps(sort_keys=True)，和 analyzer.input_hash 相同。"""
    if not isinstance(x, str):
        x = json.dumps(x, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(x.encode("utf-8")).hexdigest()


# ==== 1. 提示常數、版本號、參數 ====
PROMPTS = {
    "_p08.SYSTEM": "f5b401e531428cb1d97221493e37d1a602bd76bc2e4c445676434314799dd15b",
    "_p08.SCHEMA": "c7b608eed3eb062c8441e634c792a0c70ac7f6e561e704b7d69120ea4efb1101",
    "_p08.BLOCK_NAMES": "7f958587f8e32b0490f8011fec5fefb9d339280045023a7b62ed7544a409c053",
    "claude.SYSTEM_P31": "4848d037a3e9fc0cbda8724c478bf55bf3243c8246349641682fa861b662733a",
    "claude.SYSTEM_P35": "442f565aded97417dbcf421278eafc8c31c1a3b2bf3da926b1af5edb95057bda",
    "claude.SYSTEM_P36": "36406eedb71ea181abc84e750a2abc4b1001ad0d0cdc2bcee716e95213766f17",
    "claude.SYSTEM_P36_PROJECT": "6148a0251e0ac12c8b1de7d71c97d21127869d8ddd8bf187a7a3699f39e1545e",
    "claude.SCREEN_RULES": "51b679556a3d51b200721aa8490bfbfaef3ef9314a6bce2b2b5819361813c1b0",
    "claude.SCREEN_HEAD": "3bee78b03e320109ce8ddc59af25f872c6fdf9d41060e7f0e598e1349fbf88a7",
    "claude.DD_SYSTEM": "0d47b9cb1ae4cd63cebad34b1d34213b68b8b645e393fd7dcf4926ff6e386bb8",
    "claude.DD_SYSTEM_1": "e1a3656ab1c307907b734b9e1ab9bfbc9d8b7e0aa7018dab2040fc26cf00bcfe",
    "claude.DD_SCHEMA": "619fbdef6b4455a99df8dcfd81cc0aff81e14b406b16a4049d4d09eaa747c0ae",
    "claude.TR_SYSTEM": "24a8e5434d9be945b17e3979d3635a959174c2fdb329f3a33d920e5f12dd7e11",
    "claude.TR_SCHEMA": "ba060f0208a3821edc79b43b9fc5696945aa4f37c7398689ab4f3f108a526f5a",
    "claude.QA_SYSTEM": "87a7568705a2d10a092f7f126f556e5ea4137efa61378441b6489efc5fe75335",
    "claude.QA_PINNED_RULE": "0d042712603b99d779cad9d70b3efd30815c8251638e3a0b2280d2f382d1a00e",
    "claude.QA_PROJECT_RULE": "7157484055f1ffabac89e568ea3493b45216b6c589fb0d94243b5613318a5fbf",
    "claude.QA_SCHEMA": "cc08c04eb9db9c07777b4535f75f294d9557d7a3acc04e38b495635a328ec1fd",
    "claude.RC_SYSTEM": "4ea71ee058bd390e7b5f9525b299001ebd5da34119922694f84d7c6de6d43026",
    "claude.RC_SCHEMA": "c3ffe242697594f39b97e9a6381bd34c9550cdfcb58907a33028eeb394662577",
}


def prompt_value(name: str):
    mod, attr = name.split(".")
    return getattr({"_p08": _p08, "claude": claude}[mod], attr)


@pytest.mark.parametrize("name", list(PROMPTS))
def test_prompt_constants_unchanged(name):
    assert sha(prompt_value(name)) == PROMPTS[name], f"{name} 改了：要改提示請換版本號，舊版本原封不動留著"


def test_versions_unchanged():
    assert (analyzer.PROMPT_VERSION, P3, P3_1, P3_2, P3_3, P3_4, P3_5, P3_6) == (
        "p1-0", "p3-0", "p3-1", "p3-2", "p3-3", "p3-4", "p3-5", "p3-6")
    assert analyzer.P3_ALL == (P3, P3_1, P3_2, P3_3, P3_4, P3_5, P3_6)
    assert analyzer.DEDUP_VERSIONS == {P3_2: "dd-1", P3_3: "dd-2", P3_4: "dd-2", P3_5: "dd-2", P3_6: "dd-2"}
    assert (analyzer.CATCHUP_VERSIONS, analyzer.PROJECT_VERSIONS, analyzer.SCREEN_VERSIONS) == (
        (P3_4, P3_5, P3_6), (P3_5, P3_6), (P3_6,))
    assert recap_mod.RECAP_VERSION == "rc-1"
    assert ask_mod.QA_VERSION == "qa-5" and ClaudeLLM.qa_version == "qa-5"
    assert claude.TR_VERSION == "tr-1" and ClaudeTranslate.prompt_version == "tr-1"
    assert claude.MODEL == "claude-haiku-5-5"
    # 版本 → 系統提示；重複檢查版本 → （提示, effort）
    assert claude.SYSTEMS == {P3: claude.SYSTEM, P3_1: claude.SYSTEM_P31, P3_2: claude.SYSTEM_P31, P3_3: claude.SYSTEM_P31,
                              P3_4: claude.SYSTEM_P31, P3_5: claude.SYSTEM_P35, P3_6: claude.SYSTEM_P36}
    assert claude.SYSTEM is _p08.SYSTEM
    assert claude.DD_RULES == {"dd-1": (claude.DD_SYSTEM_1, "low"), "dd-2": (claude.DD_SYSTEM, "medium")}


# 決定每次呼叫要帶哪些內容的參數（時間切法、名額、前文長度、批次大小、搜尋片段的上限）
KNOBS = {
    "analyzer.ROUND_SEC": 30, "analyzer.SETTLE_SEC": 3, "analyzer.WINDOW_SEC": 180, "analyzer.CONTEXT_SEC": 90,
    "analyzer.TOTAL_PER_ROUND": 1, "analyzer.WINDOW_CAP": 4, "analyzer.BLOCK_ROUND_CAP": 1, "analyzer.BLOCK_WINDOW_CAP": 2,
    "analyzer.TERMS_PER_ROUND": 1, "analyzer.SCREENS_PER_ROUND": 2, "analyzer.CATCHUP_MAX_TRIES": 3,
    "analyzer.DEDUP_BLOCKS": ("discussion", "knowledge"),
    "recap_mod.PERIOD_SEC": 180, "recap_mod.MIN_CHARS": 120, "recap_mod.FINAL_MIN_CHARS": 30, "recap_mod.PREVIOUS": 6,
    "ask_mod.TRANSCRIPT_CHARS": 50_000, "ask_mod.MIN_TRANSCRIPT": 10_000, "ask_mod.HISTORY": 5, "ask_mod.RECENT_SEC": 90,
    "ask_mod.HITS_TOKENS": 4000,
    "translate_mod.BATCH": 6, "translate_mod.CONTEXT": 3,
    "pj.HITS_TOKENS": 4000, "pj.HITS_LIMIT": 12, "pj.MAX_QUERY_TERMS": 12, "pj.OUTLINE_TOKENS": 3000,
    "pj.README_TOKENS": 3000, "pj.CHUNK_TOKENS": 400, "pj.CHUNK_MAX": 800, "pj.RECENT_FILL": 3, "pj.SOLO_MAX": 3,
    "pj.MAX_LOOKUPS": 3, "pins_mod.REDACT_VERSION": "2",
}


def test_input_knobs_unchanged():
    mods = {"analyzer": analyzer, "recap_mod": recap_mod, "ask_mod": ask_mod, "translate_mod": translate_mod,
            "pj": pj, "pins_mod": pins_mod}
    got = {k: getattr(mods[k.split(".")[0]], k.split(".")[1]) for k in KNOBS}
    assert got == KNOBS


# ==== 2. 固定的小輸入 → 假連線收到的請求 ====
class RecordingClient:
    """假的 Anthropic 連線：記下每次 messages.create 收到的參數和逾時（當下就轉成文字，之後改不到），
    回傳 reply 的文字；down 為真時丟出斷線。"""

    base_url = "https://api.anthropic.com"   # 只給程式看會送到哪一台，不會連線

    def __init__(self):
        self.messages = self
        self.sent: list[tuple[float | None, str]] = []
        self.reply = "{}"
        self.down = False
        self._timeout = None

    def with_options(self, **kw):
        self._timeout = kw.get("timeout")
        return self

    def create(self, **kw):
        self.sent.append((self._timeout, json.dumps(kw, ensure_ascii=False, sort_keys=True, default=str)))
        if self.down:
            raise anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=self.reply)],
                               usage=SimpleNamespace(input_tokens=100, cache_creation_input_tokens=0,
                                                     cache_read_input_tokens=0, output_tokens=10))


class FakeScreens:
    """截圖檔：依雜湊值回傳固定的假內容（ClaudeLLM 會轉成 base64 放進請求）。"""

    def load(self, x):
        return "image/png", f"fake-image-{x['sha']}".encode()


SPEC = "# 規格\n相片要在 3 秒內寫入資料庫。\n"
README_FIXED = {"name": "README.md", "ref": "README.md:1-2", "text": "# demo\n示範系統的後端", "truncated": False}
OUTLINE = "README.md：demo\ndocs/deploy.md：部署、正式環境\nsrc/photo_service.py：create_photo、PhotoRepo"
SNIPPETS = [{"ref": "docs/deploy.md:3-4", "title": "部署 > 正式環境", "body": "## 正式環境\n只能在維護時段部署。"},
            {"ref": "src/photo_service.py:10-12", "title": "PhotoRepo",
             "body": "class PhotoRepo:\n    def save(self, photo):\n        return photo"}]
PANEL = [{"id": 3, "block": "discussion", "text": "「為什麼要這樣做？」"},
         {"id": 4, "block": "knowledge", "text": "這樣做的好處是重試不會重複寫入"}]
CONTEXT = [{"seg_id": 5, "t_start": 50.0, "text": "earlier words about retries"}]
SEGMENTS = [{"seg_id": 7, "source": "sys", "t_start": 65.0, "text": "new words about the agent"},
            {"seg_id": 8, "source": "mic", "t_start": 70.5, "text": "我想問一下"}]
CAPS = {"discussion": 1, "knowledge": 1}
SHOTS = [{"id": 1, "t": 5.0, "sha": "s1", "w": 1280, "h": 720}, {"id": 2, "t": 61.0, "sha": "s2", "w": 1280, "h": 720}]
QUERIES = {"direct": ["deploy"], "lookups": ["重試"], "zero_hit": ["重試"]}


def make_llm() -> ClaudeLLM:
    llm = ClaudeLLM(RecordingClient())
    pin = pins_mod.prepare("spec.md", SPEC.encode())
    llm.pin_texts = {pin["sha"]: pin["text"]}
    llm.project_fixed = {"proj": {"readme": README_FIXED, "outline": OUTLINE}}
    llm.screens = FakeScreens()
    return llm


def pinned() -> list[dict]:
    m = pins_mod.meta([pins_mod.prepare("spec.md", SPEC.encode())])[0]
    return [{k: m[k] for k in ("name", "sha", "ref")}]


def p3(version, **kw) -> dict:
    """一輪分析的輸入（和 Pipeline._input_p3 同樣的欄位）。"""
    return {"prompt_version": version, "round_t": 90.0, "panel": PANEL, "context": CONTEXT, "segments": SEGMENTS,
            "explained": ["agent", "token"], "terms_cap": 1, "tech_on": True, "caps": CAPS, **kw}


def qa(**kw) -> dict:
    return {"prompt_version": "qa-5", "t": 75.0, "title": "週會", "truncated": False, "question": "那是什麼意思？",
            "panel": [PANEL[0], {"block": "tech", "text": "agent：會自己決定下一步的 AI 程式"}],
            "transcript": [{"seg_id": s["seg_id"], "source": s["source"], "t_start": s["t_start"], "text": s["text"]}
                           for s in SEGMENTS],
            "history": [{"q": "前一題", "a": "前一個答案"}], **kw}


def rc(**kw) -> dict:
    return {"prompt_version": "rc-1", "title": "週會", "from": 180.0, "to": 355.0,
            "previous": [{"t_start": 5.0, "text": "決定先修 CI"}],
            "segments": [{"seg_id": 7, "source": "sys", "t_start": 181.0, "text": "we should run tests in parallel"},
                         {"seg_id": 8, "source": "mic", "t_start": 200.0, "text": "好，我來改"}], **kw}


def tr(**kw) -> dict:
    return {"prompt_version": "tr-1", "title": "週會", "context": [{"seg_id": 7, "text": "hi there", "zh": "嗨"}],
            "segments": [{"seg_id": 8, "text": "hello there"}, {"seg_id": 9, "text": "we use the agent"}], **kw}


def dd(version) -> dict:
    return analyzer.dedup_input(PANEL + [{"id": 5, "block": "tech", "text": "x：y"}],
                                [{"block": "discussion", "text": "「甲？」", "source_seg": 7},
                                 {"block": "knowledge", "text": "乙", "source_seg": 7}], version)


REQUEST_CASES = {
    "analyze p3-0": lambda llm: llm.analyze({**{k: v for k, v in p3(P3).items() if k != "caps"}, "total_cap": 1}, "h"),
    "analyze p3-1": lambda llm: llm.analyze(p3(P3_1, panel=[], context=[]), "h"),
    "analyze p3-2": lambda llm: llm.analyze(p3(P3_2, caps={"discussion": 0, "knowledge": 1}), "h"),
    "analyze p3-3": lambda llm: llm.analyze(p3(P3_3, caps={"discussion": 0, "knowledge": 0}), "h"),
    "analyze p3-4": lambda llm: llm.analyze(p3(P3_4), "h"),
    "analyze p3-4 名詞小卡關閉": lambda llm: llm.analyze(p3(P3_4, tech_on=False, explained=[]), "h"),
    "analyze p3-4 斷網補分析": lambda llm: llm.analyze(p3(P3_4, catchup={"from": 30.0, "to": 174.0}), "h"),
    "analyze p3-4 會後補辨識": lambda llm: llm.analyze(
        p3(P3_4, catchup={"from": 200.0, "to": 254.0, "why": "recovered"}), "h"),
    "analyze p3-4 釘選檔案": lambda llm: llm.analyze(p3(P3_4, pinned=pinned()), "h"),
    "analyze p3-5 專案": lambda llm: llm.analyze(
        p3(P3_5, pinned=pinned(), project={"sha": "proj"}, queries=QUERIES, snippets=SNIPPETS), "h"),
    "analyze p3-5 專案沒搜到": lambda llm: llm.analyze(
        p3(P3_5, project={"sha": "proj"}, queries={"direct": [], "lookups": [], "zero_hit": []}, snippets=[]), "h"),
    "analyze p3-6 截圖": lambda llm: llm.analyze(p3(P3_6, screens=SHOTS), "h"),
    "analyze p3-6 沒有截圖": lambda llm: llm.analyze(p3(P3_6), "h"),
    "analyze p3-6 截圖與專案": lambda llm: llm.analyze(
        p3(P3_6, pinned=pinned(), project={"sha": "proj"}, queries=QUERIES, snippets=SNIPPETS, screens=SHOTS[1:]), "h"),
    "dedup dd-1": lambda llm: llm.check_duplicates(dd("dd-1"), "h"),
    "dedup dd-2": lambda llm: llm.check_duplicates(dd("dd-2"), "h"),
    "recap rc-1": lambda llm: llm.recap(rc()),
    "recap rc-1 沒有主題": lambda llm: llm.recap(rc(title="", previous=[])),
    "answer qa-5": lambda llm: llm.answer(qa(truncated=True)),
    "answer qa-5 第一題": lambda llm: llm.answer(qa(title="", panel=[], history=[], transcript=[])),
    "answer qa-5 釘選檔案": lambda llm: llm.answer(qa(pinned=pinned())),
    "answer qa-5 專案": lambda llm: llm.answer(qa(pinned=pinned(), project={"sha": "proj"},
                                                 queries={"question": ["部署"], "recent": []}, snippets=SNIPPETS[:1])),
    "answer qa-5 專案沒搜到": lambda llm: llm.answer(qa(project={"sha": "proj"},
                                                    queries={"question": [], "recent": []}, snippets=[])),
    "translate tr-1": lambda llm: ClaudeTranslate(llm.client)(tr()),
    "translate tr-1 沒有前文": lambda llm: ClaudeTranslate(llm.client)(tr(title="", context=[])),
}

# （逾時秒數, json.dumps(請求參數, sort_keys=True) 的 sha256）
REQUESTS = {
    "analyze p3-0": (45.0, "2d3d8fa855b777dfa789ed90c2bab1419b658e31d31a8ae8c26db9ab788ce277"),
    "analyze p3-1": (45.0, "02cbb5ea86f96021e714dc662aadbe4411178cc6bd1aa1518b36b824f4c10f32"),
    "analyze p3-2": (45.0, "80bfa9c81ca16d272f632790bcb646ca52c9b9389cdc2ab7cc088fa4f2b32897"),
    "analyze p3-3": (45.0, "2f60b87dfc04387e682af51754f88f49dc8ee62e647beccbe510dd86e3c84dca"),
    "analyze p3-4": (45.0, "80de5767154675ea607952a9c5b4e7426cdb23ec3d094e3b0407575f8ddbd9ce"),
    "analyze p3-4 名詞小卡關閉": (45.0, "36f84939777abadd8d883405dfc9121f47474be1e9cc6530864b5741afcef97e"),
    "analyze p3-4 斷網補分析": (45.0, "e6260c366e563f61bb8dcbcf6c2028d361df42ae910733ede729cee8d73a8c27"),
    "analyze p3-4 會後補辨識": (45.0, "9840360573b771b13a1639342c79b11bc496e150d106f2a902e561769162b605"),
    "analyze p3-4 釘選檔案": (45.0, "7facf116d492c9213e7e7c7bd2b917c2689e707ed225794e63f479c2a09485cd"),
    "analyze p3-5 專案": (45.0, "ff35a4dbe2fb10e67850333fd23097ff6f3bdcbd14c9b34ee222efc7d332f3bc"),
    "analyze p3-5 專案沒搜到": (45.0, "6c96fd4d0bcf454fca284ed2d26c135d258afac1764b881c397e92bbf0e4a50c"),
    "analyze p3-6 截圖": (45.0, "063b1fc91dc0852e9beb90ba7ecd04f83abe92030b68672df1d77bfd5e566a12"),
    "analyze p3-6 沒有截圖": (45.0, "15a70d1b2082c2da6460ae5a7d68721b0cf26030043f5ec57dd1d0d0e9f6c6e4"),
    "analyze p3-6 截圖與專案": (45.0, "3f22607dfab591be14c02b0ba8b4b3001117d1c430532cad9093080367a31f07"),
    "dedup dd-1": (20.0, "96ebafb89104103e21bcf6017f418bb0847b522bb4fb15e850d71393833e8740"),
    "dedup dd-2": (20.0, "501e795b858b908fabd90aef56e467b4ba97a91cb721e5cb0675f6cf496ff89d"),
    "recap rc-1": (30.0, "2027f11cfd37e63a3c7fe2d36e658ac62e69c5b9f9ce0d79a419d5ce145e0b86"),
    "recap rc-1 沒有主題": (30.0, "0c2d7129d8f9bc8cc152e6b74dd25bec7fe68a226ee6bc8693e6ec73c30e6e7e"),
    "answer qa-5": (45.0, "3b04dd70a909c7c4d4da7a43b6d34c69898a66979678f99f63386f890ff32ee9"),
    "answer qa-5 第一題": (45.0, "7c8abe5f3bdffba4ea4a793462dd65affc986f2fd451350758ef5ee35dad1eb6"),
    "answer qa-5 釘選檔案": (45.0, "86f3802aa5b6b7babfc13f69a2aa1420fba5ba9a237f26213da7be76c82a537d"),
    "answer qa-5 專案": (45.0, "81926eaf80ab2271b0cf82a2e7c658a558c9e0ce40aa61e2cb3229a9c496becb"),
    "answer qa-5 專案沒搜到": (45.0, "510a1b8aa7a30b0578eab4700fda0da9f91b1a74c2052727d21e9246d7df713c"),
    "translate tr-1": (30.0, "0074a243a8ffc0a4b0fd16be8a01d4de1ff5a567c53a16864bfe7fffcd02bb19"),
    "translate tr-1 沒有前文": (30.0, "40fa713b90f6988e716c4fdfcdc833356ba75fe9660a077040b63147031a8e9b"),
}


def request_of(name: str) -> tuple[float, str]:
    llm = make_llm()
    REQUEST_CASES[name](llm)
    assert len(llm.client.sent) == 1
    timeout, kw = llm.client.sent[0]
    return timeout, sha(kw)


@pytest.mark.parametrize("name", list(REQUEST_CASES))
def test_request_unchanged(name):
    assert request_of(name) == REQUESTS[name], f"{name} 送出的請求改了"


# ==== 3. 假會議照真的流程跑完：每次呼叫的輸入 ====
class ScriptedClaude(ClaudeLLM):
    """真的 ClaudeLLM（組請求的程式全部照跑），只有連線是假的。回覆只由輸入決定，每次都一樣。
    down 裡的輪次（round_t）分析時斷線。"""

    def __init__(self, down=()):
        super().__init__(RecordingClient())
        self.down = set(down)
        self.n_recap = self.n_ask = 0

    def _set(self, out: dict, down: bool = False) -> None:
        self.client.reply, self.client.down = json.dumps(out, ensure_ascii=False), down

    def analyze(self, inp, h):
        s = inp["segments"][0]["seg_id"]
        tag = "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥"[s % 22] * 8   # 每句的條目差很多，不會被當成字面重複
        snip = inp.get("snippets") or []
        items = [{"block": "discussion", "text": f"「{tag}是指什麼？」", "source_seg": s,
                  "project_ref": snip[0]["ref"] if snip else ""},
                 {"block": "knowledge", "text": f"{tag}的背景", "source_seg": s, "project_ref": ""}]
        terms = [{"term": f"word{s}", "gloss": "測試用的名詞", "source_seg": s}]
        self._set({"items": items, "terms": terms, "lookups": ["重試機制"] if snip else []},
                  down=inp["round_t"] in self.down)
        return super().analyze(inp, h)

    def check_duplicates(self, inp, h):
        """相關知識一律判成和面板上第一則相關知識重複，可討論的點都不重複。"""
        know = [x["id"] for x in inp["panel"] if x["block"] == "knowledge"]
        self._set({"results": [{"candidate": i + 1, "reason": "同一件事",
                                "duplicate_of": know[0] if c["block"] == "knowledge" and know else 0}
                               for i, c in enumerate(inp["candidates"])]})
        return super().check_duplicates(inp, h)

    def recap(self, inp):
        self.n_recap += 1
        first = inp["segments"][0]["seg_id"]
        self._set({"points": [{"text": f"第 {self.n_recap} 段重點，從第 {first} 句開始", "source_seg": first}]})
        return super().recap(inp)

    def answer(self, inp):
        self.n_ask += 1
        first = inp["transcript"][0]["seg_id"] if inp["transcript"] else 0
        self._set({"answer": f"第 {self.n_ask} 個回答，見 seg {first}", "source_segs": [first]})
        return super().answer(inp)


class ScriptedTranslate(ClaudeTranslate):
    def __init__(self):
        super().__init__(RecordingClient())

    def __call__(self, inp):
        self.client.reply = json.dumps({"translations": [{"seg_id": s["seg_id"], "zh": "（譯）" + s["text"]}
                                                         for s in inp["segments"]]}, ensure_ascii=False)
        return super().__call__(inp)


class SyncTranslator(Translator):
    """翻譯照樣在自己的執行緒裡做，但每送一句就等它翻完：每批的內容固定，不受執行緒的時機影響。"""

    def submit(self, seg):
        super().submit(seg)
        assert self.drain(10)


class ScheduledAsker:
    """在指定的會議時間用真的 Asker 提問，等回答完才繼續（replay.run_replay 會呼叫 advance）。"""

    def __init__(self, asker: Asker, todo: list[tuple[float, str]]):
        self.asker, self.todo = asker, list(todo)

    def advance(self, t: float) -> None:
        while self.todo and self.todo[0][0] <= t:
            self.asker.ask(self.todo.pop(0)[1])
            assert self.asker.drain(10)

    def drain(self, timeout: float = 30.0) -> bool:
        return self.asker.drain(timeout)


def seg(i, t, text, source="sys", **kw) -> dict:
    """時間用小數（和從資料庫讀回來的一樣）；final_t 是講完 1 秒後定稿。"""
    return {"seg_id": i, "source": source, "t_start": float(t), "t_end": float(t) + 4.0, "text": text,
            "cut_reason": "pause", "kind": "final", "dup_of": None, "final_t": float(t) + 5.0, **kw}


def new_store(meta: dict) -> tuple[int, st.Store]:
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    for k, v in {"mode": "live", "llm": claude.MODEL, **meta}.items():
        s.set_meta(k, v)
    return mid, s


TABLES = ("llm_calls", "dedup_calls", "recap_calls", "ask_calls", "translate_calls")


def calls_of(mid: int, clients: list[RecordingClient]) -> dict:
    """會議資料庫裡每一列呼叫紀錄的輸入雜湊（前 16 碼），依先後；llm_calls 另外帶輪次和狀態。
    存下的 input_hash 必須等於輸入內容的雜湊。最後加上這場會議送出的所有請求合起來的雜湊。"""
    out: dict = {}
    with closing(sqlite3.connect(st.meeting_db(mid))) as con:
        con.row_factory = sqlite3.Row
        for table in TABLES:
            rows = []
            for r in con.execute(f"SELECT * FROM {table} ORDER BY id"):
                h = sha(json.loads(r["input"]))
                if "input_hash" in r.keys():
                    assert r["input_hash"] == h
                rows.append((r["round_t"], r["status"].split(":")[0], h[:16]) if table == "llm_calls" else h[:16])
            out[table] = rows
    out["requests"] = sha([[t, sha(kw)] for c in clients for t, kw in c.sent])
    return out


def word_talk(i: int) -> str:
    if i % 2:
        return f"we talk about word{i} and how the agent spends each token"
    return f"這一段在講 word{i} 的設定，還有 prompt 要怎麼寫比較好"


def meeting_p34(tmp_path) -> dict:
    """p3-4（沒有專案資料夾、沒有截圖）：名詞表、翻譯、重點彙整、兩次提問，第 150–210 秒斷網（跨過三分鐘、之後補分析），
    會後補辨識兩句（一句英文、一句中文）和一句重複的。"""
    title = "週會"
    mid, s = new_store({"title": title, "prompt_version": P3_4, "glossary": "llm", "translate": claude.MODEL})
    llm, tr_call = ScriptedClaude(down={150.0, 180.0, 210.0}), ScriptedTranslate()
    translator = SyncTranslator(s, tr_call, title=title)
    p = Pipeline(s, llm, glossary=gl.Matcher(gl.load("llm")), version=P3_4, translator=translator)
    p.asker = ScheduledAsker(Asker(s, p, llm, title=title), [(100.0, "word3 是什麼意思？"), (260.0, "剛剛那段在講什麼？")])
    attach_recap(s, p, llm, title=title)
    talk = [seg(i, 5 + 20 * (i - 1), word_talk(i), "mic" if i % 6 == 0 else "sys") for i in range(1, 19)]
    translator.start()
    try:
        run_replay(talk, p)
    finally:
        translator.stop()
    s.add_segment(seg(31, 400.0, "the recovered part talks about word31 and the agent loop", kind="recovered"))
    s.add_segment(seg(32, 420.0, "這段是會後補辨識的 word32，講的是重試", "mic", kind="recovered"))
    s.add_segment(seg(33, 430.0, "the recovered part talks about word31 and the agent loop", "mic", kind="recovered",
                      dup_of=31))
    assert after_recover(s, lambda: (llm, tr_call))["windows"] == 1
    s.close()
    return calls_of(mid, [llm.client, tr_call.client])


PROJECT_FILES = {
    "README.md": "# demo\n示範系統的後端。\n\n## 目錄\n- src/photo_service.py：相片\n",
    "docs/deploy.md": "# 部署\n\n## 正式環境\n只能在維護時段部署，依 SOP-0100。\n\n## 重試機制\n失敗時重試三次，間隔加倍。\n",
    "src/photo_service.py": ("import os\n\nRETRY = 3\n\n\ndef create_photo(user):\n    return {\"user\": user}\n\n\n"
                             "class PhotoRepo:\n    def save(self, photo):\n        return photo\n"),
}
NOTES = "# 會前筆記\n開會前要確認 PhotoRepo 的重試次數。\n"


def meeting_p35(tmp_path) -> dict:
    """p3-5：釘選檔案加上專案資料夾（每輪搜尋片段、模型想查的詞下一輪用）、重點彙整、一次提問（搜專案），
    會後補辨識一句（重新開啟索引搜尋）。"""
    root = tmp_path / "demo"
    for rel, text in PROJECT_FILES.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(text.encode("utf-8"))   # 不用 write_text：Windows 會把換行換成 \r\n
    ix = pj.Index(pj.check_folder(str(root)))
    try:
        ix.update()
    finally:
        ix.close()
    title = "示範系統週會"
    mid, s = new_store({"title": title, "prompt_version": P3_5})
    llm = ScriptedClaude()
    p = Pipeline(s, llm, version=P3_5)
    attach_pins(s, p, llm, [pins_mod.prepare("notes.md", NOTES.encode())])
    attach_project(s, p, llm, pj.open_project(root.resolve()))
    p.asker = ScheduledAsker(Asker(s, p, llm, title=title), [(70.0, "正式環境怎麼部署？")])
    attach_recap(s, p, llm, title=title)
    talk = [seg(1, 5, "we changed the photo service today"), seg(2, 15, "it saves photos with a retry"),
            seg(3, 35, "部署的時候要注意正式環境", "mic"), seg(4, 50, "the deploy only works during the quiet window"),
            seg(5, 185, "back to the photo service and the PhotoRepo class"), seg(6, 200, "create photo is called twice")]
    try:
        run_replay(talk, p)
    finally:
        p.project.close()
    s.add_segment(seg(20, 300.0, "the photo service retry was changed after the outage", kind="recovered"))
    assert after_recover(s, lambda: (llm, None))["windows"] == 1
    s.close()
    return calls_of(mid, [llm.client])


def shot(i, t, after, sha_="", kind="shot", reason="page") -> dict:
    row = {"id": i, "kind": kind, "t": float(t), "after_round": float(after), "reason": reason}
    if kind == "shot":
        row.update(sha=sha_, width=1280, height=720, path=f"screens/{i:04d}.png", bytes=10, media_type="image/png")
    return row


def meeting_p36(tmp_path) -> dict:
    """p3-6（截圖可以送給 Claude，沒有專案資料夾）：每輪帶最新兩張，暫停後的那一輪不帶，回到同一頁，結束的記號，重點彙整。"""
    mid, s = new_store({"title": "", "prompt_version": P3_6, "screen_send": "1"})
    llm = ScriptedClaude()
    llm.screens = FakeScreens()
    p = Pipeline(s, llm, version=P3_6)
    p.replay_screens = [shot(1, 5, 0, "s1"), shot(2, 20, 0, "s2"), shot(3, 58, 30, kind="off", reason="pause"),
                        shot(4, 70, 60, "s2"), shot(5, 110, 90, kind="off", reason="end")]
    attach_recap(s, p, llm)
    talk = [seg(i, t, f"this slide shows the agent loop with word{i} and the retry policy")
            for i, t in enumerate((2, 12, 22, 32, 42, 50, 72, 80, 100), 1)]
    run_replay(talk, p)
    s.close()
    return calls_of(mid, [llm.client])


MEETINGS = {"p3-4": meeting_p34, "p3-5": meeting_p35, "p3-6": meeting_p36}
# 每一列輸入的雜湊值取前 16 碼；requests 是整場會議送出的所有請求（含翻譯）合起來的雜湊值
FROZEN_MEETINGS = {
    "p3-4": {
        "llm_calls": [(30.0, "ok", "2643bc823ddc6165"), (60.0, "ok", "fb00af33e9af1163"),
                      (90.0, "ok", "8f009994edf87ff7"), (120.0, "ok", "0b2bd4d10e77f4c2"),
                      (150.0, "offline", "66de5e8130366019"), (180.0, "offline", "6cc285ec7a611cae"),
                      (210.0, "offline", "4ac742cfaf3c6d71"),   # 第 210 秒：舊的三分鐘先補，還是斷線
                      (240.0, "ok", "ec1371949efea3b7"),        # 恢復：先補第一個三分鐘
                      (240.0, "ok", "f3853250b871f708"), (270.0, "ok", "fe1354ea2a4b106c"),
                      (300.0, "ok", "ed58c63f8aa71554"), (330.0, "ok", "a166f52ff9c2f04e"),
                      (360.0, "ok", "49438b0c2c81ab8d"),
                      (540.0, "ok", "103097e1196371ae")],       # 會後補辨識的句子補分析
        "dedup_calls": ["873cd6ae2c8e66b9", "4d82431eb1c006c5", "2594a3175e6c1e58", "15e9300941b1de09",
                        "e580151b6ea6485d", "86e0391613d09aaa", "c5034335a29b697e", "b6bf9c3e1ca94ed8",
                        "bfbc706c81ecfb21", "80456a01bc358f53"],
        "recap_calls": ["351e150aaa72916f", "5a1ddb70e662f6d2", "e6f11683601654b6"],
        "ask_calls": ["d283a60942cf9b0f", "d32362db9d3a1209"],
        "translate_calls": ["952e3ac6e3bcf18c", "19188c88eefb0c6e", "516722e33b68ea7d", "7bda7df809d40845",
                            "fb1271c9ec8683d3", "97ac1ca73d642911", "2f47452b315612b3", "c741ce864124b8ea",
                            "7ed96c92d2b3c1b6", "b1d3599036be8f00"],
        "requests": "f8a28434311651c6865e9829523b3b02e7f597d10c21ee125bfa076c70b69aae",
    },
    "p3-5": {
        "llm_calls": [(30.0, "ok", "abadd34ad473620f"), (60.0, "ok", "b6f4777e67a52292"),
                      (210.0, "ok", "d84139eb82eadf9c"), (360.0, "ok", "05971cbecf988170")],
        "dedup_calls": ["873cd6ae2c8e66b9", "ad27cdc3313ac60f", "8141aff74048db58"],
        "recap_calls": ["e1be3e032ec7216b", "435956c9eed70997"],
        "ask_calls": ["b2ef29f56f43c24f"],
        "translate_calls": [],
        "requests": "3944a7b8a4155273596a03d81d1563676876e7e392ff71e341d77c0c1a9261f8",
    },
    "p3-6": {
        "llm_calls": [(30.0, "ok", "cca341714a9da1c4"), (60.0, "ok", "727b12f3b98d19b4"),
                      (90.0, "ok", "eab8ed4e4d5f8e7a"), (120.0, "ok", "1ede233903aa590c")],
        "dedup_calls": ["a641204192f1f9dc", "77e4dd6b0088c02a", "d24e4b98a1f26112"],
        "recap_calls": ["f2139434af4b3d99"],
        "ask_calls": [],
        "translate_calls": [],
        "requests": "067024cba343a668cf1eb1685aa3ce854062f4cf3defe9031f6159d8b63afc0a",
    },
}


@pytest.mark.parametrize("name", list(MEETINGS))
def test_meeting_inputs_unchanged(name, tmp_path):
    got = MEETINGS[name](tmp_path)
    want = FROZEN_MEETINGS[name]
    for table in TABLES:   # 先逐表比，失敗時看得出是哪一種呼叫、第幾次的輸入改了
        assert got[table] == want[table], f"{name} 的 {table} 改了"
    assert got["requests"] == want["requests"], f"{name} 的輸入都一樣，但送出的請求改了"
