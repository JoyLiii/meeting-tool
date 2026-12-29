"""專案資料夾：範圍與排除、切片、索引的增量更新、查詢詞與搜尋、大綱、
每輪帶片段與查證、重播、手動提問、送給 Claude 的請求、會後補分析、面板的 API。

全部用假的模型與假的連線，不連網、不花錢。
"""
import json
import shutil
from pathlib import Path

import pytest

from meeting_tool import capture
from meeting_tool import pins
from meeting_tool import project as pj
from meeting_tool import store as st
from meeting_tool.analyzer import P3_4, P3_5, BadOutput, LLMResult, Pipeline
from meeting_tool.ask import QA_VERSION
from meeting_tool.build import attach_pins, attach_project, build
from meeting_tool.capture import MeetingClock
from meeting_tool.claude import QA_PROJECT_RULE, QA_SYSTEM, SYSTEM_P31, SYSTEM_P35, ClaudeLLM, render_ask, render_user
from meeting_tool.recovered import after_recover
from meeting_tool.replay import run_replay

from test_analysis import (AskLLM, FakeClient, FakeTranslate, ScriptLLM, data_dir, seg, wait_for)  # noqa: F401
from test_live import FakeRecognizer, make_audio, seg_factory, write_wav

SR = 16000
README = "# demo\n示範系統的後端。\n\n## 目錄\n- src/photo_service.py：相片\n"
DEPLOY = "# 部署\n\n## 正式環境\n只能在維護時段部署，依 SOP-0100。\n\n## 重試機制\n失敗時重試三次，間隔加倍。\n"
PHOTO = ("import os\n\nRETRY = 3\n\n\ndef create_photo(user):\n    return {\"user\": user}\n\n\n"
         "class PhotoRepo:\n    def save(self, photo):\n        return photo\n")
APP_JS = "import x from 'x';\n\nexport function renderList(items) {\n  return items.length;\n}\n\nconst helper = (x) => x;\n"


def make_project(tmp_path) -> Path:
    root = tmp_path / "demo"
    files = {
        "README.md": README, "docs/deploy.md": DEPLOY, "src/photo_service.py": PHOTO, "src/web/app.js": APP_JS,
        "config.yaml": "name: demo\npassword: supersecret123\nregion: tw\n",
        "secrets.yaml": "k: v\n", ".env": "A=1\n", "data.csv": "a,b\n", "logo.png": "x",
        ".git/config": "x\n", "node_modules/lib/index.js": "x\n", "env/pyvenv.cfg": "home = x\n", "env/lib.py": "x = 1\n",
        "big.md": "字" * (pj.MAX_FILE_BYTES // 3 + 10), "legacy/big5.txt": None,
    }
    for rel, text in files.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes("中文".encode("big5") if text is None else text.encode("utf-8"))
    return root


def indexed(root) -> dict:
    ix = pj.Index(pj.check_folder(str(root)))
    try:
        return ix.update()
    finally:
        ix.close()


# ---- 範圍 ----
def test_check_folder_rejects_wide_or_missing(tmp_path):
    for path, msg in [("", "請輸入"), ("relative/dir", "完整路徑"), (str(tmp_path / "nope"), "找不到"),
                      (str(Path.home()), "家目錄"), (Path.home().anchor, "整個磁碟"), (str(Path.home().parent), "家目錄")]:
        with pytest.raises(pj.Unsupported, match=msg):
            pj.check_folder(path)
    f = tmp_path / "a.txt"
    f.write_text("x")
    with pytest.raises(pj.Unsupported, match="不是資料夾"):
        pj.check_folder(str(f))
    assert pj.check_folder(f'"{tmp_path}"') == tmp_path.resolve()   # 從檔案總管複製的路徑會帶引號


def test_scan_whitelist_exclusions_and_redaction(tmp_path):
    s = indexed(make_project(tmp_path))
    assert s["files"] == 5 and s["by_ext"] == {".md": 2, ".js": 1, ".py": 1, ".yaml": 1}
    ex = s["excluded"]
    assert ex["dirs"] == [".git/", "env/", "node_modules/"]            # 隱藏資料夾、虛擬環境、相依套件
    assert ex["ext"] == {".csv": 1, ".png": 1}                          # 資料檔、圖片不在白名單
    assert ex["names"] == [".env", "secrets.yaml"] and ex["big"] == ["big.md"]   # .env 列在「檔名像放金鑰的」那一類
    assert [u["rel"] for u in ex["unreadable"]] == ["legacy/big5.txt"] and "UTF-8" in ex["unreadable"][0]["why"]
    assert s["redacted"] == [{"rel": "config.yaml", "lines": [2]}]     # 疑似密碼的那一行換掉，行號不變
    assert s["readme"] == {"name": "README.md", "ref": "README.md:1-5", "text": README.rstrip("\n"), "lines": 5,
                           "tokens": pins.est_tokens(README.rstrip("\n")), "truncated": False}
    assert s["outline"].split("\n") == [
        "README.md：demo、目錄", "config.yaml", "docs/deploy.md：部署、正式環境、重試機制",
        "src/photo_service.py：create_photo、PhotoRepo", "src/web/app.js：renderList、helper"]
    assert "secrets" not in s["outline"] and "big.md" not in s["outline"]   # 被排除的檔案不出現在大綱
    ix = pj.Index(pj.check_folder(str(tmp_path / "demo")))
    try:
        assert not ix.search(["supersecret123"]) and ix.search(["region"])[0]["body"].split("\n")[1] == pins.REDACTED
    finally:
        ix.close()


# ---- 切片 ----
def test_chunks_follow_headings_functions_and_line_numbers():
    md = "前言\n\n# A\n\n## B\n內容一\n\n```\n# 不是標題\n```\n\n## C\n內容二\n"
    chunks, names = pj.chunk_file("d.md", md, "md")
    assert [(c["start"], c["end"], c["title"]) for c in chunks] == [(1, 1, "d.md"), (5, 10, "A > B"), (12, 13, "A > C")]
    assert names == ["A", "B", "C"]
    lines = md.split("\n")
    assert all(c["body"] == "\n".join(lines[c["start"] - 1:c["end"]]) for c in chunks)   # 行號對得上原文
    chunks, names = pj.chunk_file("o.py", PHOTO, "py")
    assert [(c["start"], c["end"], c["title"]) for c in chunks] == [
        (1, 3, "(模組開頭)"), (6, 7, "create_photo"), (10, 12, "PhotoRepo")] and names == ["create_photo", "PhotoRepo"]
    chunks, names = pj.chunk_file("a.js", APP_JS, "code")
    assert [(c["start"], c["end"], c["title"]) for c in chunks] == [(1, 1, "(檔案開頭)"), (3, 5, "renderList"), (7, 7, "helper")]
    assert pj.chunk_file("x.go", "package x\n\nfunc (r *Repo) Save(o Photo) error {\n\treturn nil\n}\n", "code")[1] == ["Save"]
    assert pj.chunk_file("bad.py", "def (:\n", "py")[0][0]["title"] == "bad.py"   # 語法錯的檔案整份當一段
    long = "\n".join(f"第 {i} 行的內容，湊一點字數。" for i in range(1, 400))
    parts = pj.chunk_file("long.txt", long, "text")[0]
    assert len(parts) > 5 and all(pins.est_tokens(c["body"]) <= pj.CHUNK_MAX for c in parts)
    assert parts[0]["start"] == 1 and parts[-1]["end"] == 399 and "（第 2 段）" in parts[1]["title"]
    assert all(a["end"] + 1 == b["start"] for a, b in zip(parts, parts[1:]))


def test_outline_is_cut_by_rule_when_too_long():
    files = [{"rel": f"src/m{i:03d}.py", "names": [f"function_number_{i}_{k}" for k in range(20)]} for i in range(60)]
    text, cut = pj.build_outline(files, budget=3000)
    assert cut and pins.est_tokens(text) <= 3000 and text.count("\n") == 59 and "…" in text   # 每個檔案少列幾個名稱
    text, cut = pj.build_outline(files, budget=200)
    assert cut and pins.est_tokens(text) <= 200 and "個檔案沒有列出" in text
    assert pj.build_outline(files[:2], budget=3000)[1] is False


# ---- 索引更新 ----
def test_incremental_update_and_removed_files(tmp_path):
    root = make_project(tmp_path)
    s1 = indexed(root)
    assert indexed(root)["index_sha"] == s1["index_sha"]
    (root / "docs" / "deploy.md").write_text(DEPLOY + "\n## 回滾\n用上一版的映像檔。\n", encoding="utf-8")
    (root / "src" / "web" / "app.js").unlink()
    (root / "secrets.yaml").rename(root / "settings.yaml")   # 改了名字就不再被排除
    s2 = indexed(root)
    assert s2["index_sha"] != s1["index_sha"] and s2["sha"] != s1["sha"]
    assert "回滾" in s2["outline"] and "app.js" not in s2["outline"] and "settings.yaml" in s2["outline"]
    ix = pj.Index(root.resolve())
    try:
        assert [h["ref"] for h in ix.search(["映像檔"])] == ["docs/deploy.md:9-10"]
        assert not ix.search(["renderList"])
    finally:
        ix.close()
    assert [(p["root"], p["files"]) for p in pj.list_indexes()] == [(str(root.resolve()), 5)]


# ---- 查詢詞與搜尋 ----
def test_query_terms_and_search(tmp_path):
    root = make_project(tmp_path)
    indexed(root)
    proj = pj.open_project(root.resolve())
    try:
        ix, vocab = proj.index, proj.vocab
        # 語音辨識把 photo_service 聽成兩個詞：接起來正好是專案裡的名稱；專案裡沒有的詞不用
        assert pj.direct_terms(ix, vocab, "we changed the Photo Service and the banana today") == ["photo_service"]
        # 英文要整個詞相同才算：set 不會搜到 settings，句子裡的 happen 也不會被當成專案的 app
        assert ix.df("photo") and not ix.df("phot") and ix.df("Photo Repo") == ix.df("PhotoRepo") == 1
        assert pj.direct_terms(ix, vocab, "what happens inside render list") == ["renderList"]
        # 整句英文時，一般的英文詞不拿來搜；夾在中文句子裡的才搜
        assert pj.direct_terms(ix, vocab, "you can save the user and return it") == []
        assert pj.direct_terms(ix, vocab, "這邊會先 save 再回傳") == ["save"]
        assert pj.direct_terms(ix, vocab, ["So we follow SOP here.", "完全無關"]) == ["SOP"]   # 縮寫照樣搜
        assert pj.direct_terms(ix, vocab, "剛剛講到重試機制的部分") == ["重試機制"]   # 標題用詞出現在逐字稿裡
        assert pj.direct_terms(ix, vocab, "完全無關的一句話") == []
        # 提問：中文拆成小段，專案裡有的才用，長的涵蓋短的
        assert [t[0] for t in pj.question_terms(ix, vocab, "正式環境可以從哪裡部署？")] == ["正式環境", "部署"]
        assert [t[0] for t in pj.question_terms(ix, vocab, "save 是做什麼的？")] == ["save"]
        # 一般的詞不比對檔名和資料夾：講到 web、app 不會把 src/web/app.js 整份送出去；專案裡的名稱才比對檔名
        assert pj.direct_terms(ix, vocab, "這個 web app 很慢") == [] and ix.df("app") == 3 and ix.df("app", plain=True) == 0 and ix.df("web") == 0
        assert pj.direct_terms(ix, vocab, "we are creating photos here") == ["creating photos"]   # 詞形變化對得上 create_photo
        assert pj.direct_terms(ix, vocab, "after deploying it") == ["deploy"]                  # 檔名 deploy.md
        assert [h["ref"] for h in ix.search(["docs/deploy.md"])][0].startswith("docs/deploy.md:")  # 帶資料夾的路徑也查得到
        assert pj.clean_lookups(["  SOP-0100 ", "x", 5, "a\nb", "SOP-0100", "四", "五五", "六六六"]) == ["SOP-0100", "a b", "五五"]
        assert pj.clean_lookups("SOP") == [] and len(pj.clean_lookups(["y" * 200])[0]) == pj.LOOKUP_CHARS
        hits = ix.search(["重試"])                      # 兩個字的詞 trigram 查不到，走 LIKE
        assert [h["ref"] for h in hits] == ["docs/deploy.md:6-7"]
        assert ix.search(['" OR 1=1 --', "100%", "a_b"]) == []   # 查詢詞只當純文字
        assert ix.search(["PhotoRepo"])[0]["ref"] == "src/photo_service.py:10-12"
        r = proj.for_round(30.0, [{"text": "the photo service retry"}], ["SOP-0100", "沒有這個詞"])
        assert r["queries"]["lookups"] == ["SOP-0100", "沒有這個詞"] and r["queries"]["zero_hit"] == ["沒有這個詞"]
        refs = [x["ref"] for x in r["snippets"]]
        assert "docs/deploy.md:3-4" in refs and any(x.startswith("src/photo_service.py") for x in refs)
        assert not any(x.startswith("README.md") for x in refs)   # README 每輪整份帶著，片段不重複送
        q = proj.for_question("正式環境怎麼部署？", ["we changed the photo service"])
        assert q["queries"]["question"] == ["正式環境", "部署"] and q["snippets"][0]["ref"] == "docs/deploy.md:3-4"
        assert any(x["ref"].startswith("src/photo_service.py") for x in q["snippets"])   # 問題搜到的少：最近的逐字稿補搜
        q = proj.for_question("他剛剛說的那個是什麼？", ["we changed the photo service"])
        assert q["queries"] == {"question": [], "recent": ["photo_service"]} and len(q["snippets"]) == 3
        q = proj.for_question("photo service 的 create photo 和 PhotoRepo 怎麼部署？", ["render list"])
        assert q["queries"]["recent"] == [] and len(q["snippets"]) >= 3                    # 問題自己搜得到就不補
        # 模型指名要看某個檔案（路徑或檔名）：整份照順序給，不受「同一個詞最多 3 段」的限制
        (root / "docs" / "long.md").write_text("".join(f"## 第 {i} 節\n內容 {i}\n\n" for i in range(1, 7)), encoding="utf-8")
        ix.update()
        for name in ("docs/long.md", "long.md", "DOCS\\LONG.MD"):
            assert [h["ref"] for h in ix.search([name])] == [f"docs/long.md:{3 * i - 2}-{3 * i - 1}" for i in range(1, 7)]
        assert len(ix.search(["內容"])) == 3 and ix.search(["nope.md"]) == []
        assert pj.pick_snippets([{"ref": "a:1-2", "path": "a", "title": "t", "body": "x", "tokens": 5000}]) == []
    finally:
        proj.close()


def test_unverified_names():
    names = ["PhotoRepo", "photo_service.py", "src/photo_service.py", "SOP-0100", "deploy.md"]
    sent = "[出處 docs/deploy.md:3-4] 依 SOP-0100 部署"
    assert pj.unverified("專案的 PhotoRepo 直接存檔", names, sent) == ["PhotoRepo"]
    assert pj.unverified("依 SOP 0100，deploy.md 寫的是維護時段", names, sent) == []   # 空格、連字號不影響
    assert pj.unverified("講者說的 photo service 和專案無關", names, sent) == []        # 沒提到檔名
    assert pj.unverified("photo_service.py 裡有重試", names, "src/photo_service.py:1-3 RETRY = 3") == []


# ---- 每輪分析 ----
class ProjLLM(ScriptLLM):
    """對照專案的假模型：第一則引用本輪第一個片段；第二則提到 PhotoRepo（要在本輪送出的內容裡找得到才收）。"""

    def __init__(self, lookups=()):
        super().__init__()
        self.lookups = list(lookups)

    def analyze(self, inp, h):
        self.inputs.append(inp)
        s = inp["segments"][0]["seg_id"]
        snip = inp.get("snippets") or []
        tag = "甲乙丙丁戊己庚辛壬癸子丑寅卯"[s % 14] * 12   # 每句的條目文字差很多，不會被當成字面重複
        items = [{"block": "knowledge", "text": f"{tag}：專案的 PhotoRepo 負責存相片", "source_seg": s, "project_ref": ""}]
        if snip:
            items.insert(0, {"block": "discussion", "text": f"「{tag}和專案的做法一樣嗎？」", "source_seg": s,
                             "project_ref": snip[0]["ref"]})
        out = {"items": items, "terms": [], "lookups": self.lookups.pop(0) if self.lookups else []}
        return LLMResult(json.dumps(out, ensure_ascii=False), "script", {})


TALK = [(1, 5.0, "we changed the photo service today"), (2, 15.0, "it saves photos"),
        (3, 35.0, "部署的時候要注意"), (4, 185.0, "back to the photo service again")]   # 第 4 句在下一個三分鐘，名額是新的


def project_meeting(tmp_path, llm):
    root = make_project(tmp_path)
    indexed(root)
    mid = st.new_meeting_id()
    s = st.Store(st.meeting_db(mid))
    for k, v in {"title": "週會", "mode": "live", "llm": "script", "prompt_version": P3_5}.items():
        s.set_meta(k, v)
    p = Pipeline(s, llm, version=P3_5)
    attach_project(s, p, llm, pj.open_project(root.resolve()))
    return mid, s, p


def test_rounds_carry_snippets_verify_items_and_replay(tmp_path):
    llm = ProjLLM(lookups=[["重試機制", "zzz_not_there"]])
    mid, s, p = project_meeting(tmp_path, llm)
    events = []
    p.publish = events.append
    stats, fed = [], 0
    for round_t in (30.0, 60.0, 210.0):
        for i, t, text in TALK[fed:]:
            if t < round_t:
                p.on_segment({**seg(i, t, text), "t_end": t + 4.0})
                fed += 1
        stats.append(p.tick(round_t)["filter_stats"])
    i1, i2, i3 = llm.inputs
    assert all(i["project"] == {"sha": p.project.sha} for i in llm.inputs)   # 固定帶的內容只記雜湊值
    # 第 1 輪：程式直接搜到 photo_service.py，兩則都收（PhotoRepo 在送出的片段裡）
    assert i1["queries"]["lookups"] == [] and i1["snippets"][0]["ref"].startswith("src/photo_service.py")
    assert "class PhotoRepo" in "".join(x["body"] for x in i1["snippets"])
    assert stats[0].get("unverified", 0) == 0 and stats[0].get("repeat_ref", 0) == 0
    # 第 2 輪：模型上一輪想查的詞用上了，搜不到的回報；PhotoRepo 這輪沒送出，那則丟掉
    assert i2["queries"]["lookups"] == ["重試機制", "zzz_not_there"] and i2["queries"]["zero_hit"] == ["zzz_not_there"]
    assert "docs/deploy.md:6-7" in [x["ref"] for x in i2["snippets"]] and stats[1]["unverified"] == 1
    assert "上一輪你想查的這些詞沒有搜到任何結果：zzz_not_there" in render_user(i2)[-1]["text"]
    # 第 3 輪：同一個片段第 1 輪引用過，不再收
    assert i3["snippets"][0]["ref"] == i1["snippets"][0]["ref"] and stats[2]["repeat_ref"] == 1
    items = [(i["block"], i["source_seg"], i["project_ref"]) for i in s.items()]
    assert items == [("discussion", 1, i1["snippets"][0]["ref"]), ("knowledge", 1, ""),
                     ("discussion", 3, i2["snippets"][0]["ref"]), ("knowledge", 4, "")]
    snap = s.snapshot()
    assert snap["project"]["name"] == "demo" and [x["t"] for x in snap["searches"]] == [30.0, 60.0, 210.0]
    assert snap["searches"][1]["refs"] == [x["ref"] for x in i2["snippets"]] and snap["searches"][0]["kind"] == "round"
    # 推送的和完整畫面裡的一模一樣（同一個 id）：面板連上時兩邊都收到的只加一次
    assert [e["search"] for e in events if e["type"] == "search"] == snap["searches"]
    assert [x["id"] for x in snap["searches"]] == [f"round:{c['id']}" for c in s.llm_calls()]
    p.project.close()
    s.close()
    shutil.rmtree(pj.projects_dir())        # 重播不需要索引，也不需要原資料夾
    shutil.rmtree(tmp_path / "demo")
    b = build("replay", source_id=mid)
    try:
        run_replay(b.source.segments(), b.pipeline)
        key = lambda it: (it["block"], it["text"], it["source_seg"], it["project_ref"])
        assert [key(i) for i in b.store.items()] == [key(i) for i in b.source.items()]
        assert b.store.project_data() == b.source.project_data() and b.store.snapshot()["searches"] == snap["searches"]
    finally:
        b.close()


def test_readme_already_pinned_is_not_sent_twice(tmp_path):
    root = make_project(tmp_path)
    indexed(root)
    s = st.Store(tmp_path / "m.db")
    try:
        llm = ProjLLM()
        p = Pipeline(s, llm, version=P3_5)
        attach_pins(s, p, llm, [pins.prepare("README.md", README.encode())])
        proj = pj.open_project(root.resolve())
        before = proj.sha
        attach_project(s, p, llm, proj)
        assert proj.readme is None and proj.sha != before and pj.load_fixed(s)[1]["readme"] is None
        p.on_segment(seg(1, 5.0, "the photo service"))
        p.tick(30.0)
        assert llm.inputs[0]["pinned"][0]["ref"] == "README.md:1-5" and llm.inputs[0]["project"] == {"sha": proj.sha}
        proj.close()
    finally:
        s.close()


def test_recovered_segments_search_only_if_index_unchanged(tmp_path):
    llm = ProjLLM()
    mid, s, p = project_meeting(tmp_path, llm)
    p.on_segment({**seg(1, 5.0, "hello"), "t_end": 9.0})
    p.tick(30.0)
    p.finish()
    p.project.close()
    s.add_segment({**seg(10, 200.0, "the photo service was down"), "t_end": 204.0, "kind": "recovered"})
    llm2 = ProjLLM()
    res = after_recover(s, lambda: (llm2, None))
    assert res["windows"] == 1 and llm2.inputs[0]["snippets"][0]["ref"].startswith("src/photo_service.py")
    assert llm2.inputs[0]["catchup"]["why"] == "recovered"
    # 開會後資料夾又加了檔案、重新建過索引：當時沒同意送出的內容不搜，只帶固定的部分
    (tmp_path / "demo" / "new.md").write_text("# 新文件\nphoto service 的新規定\n", encoding="utf-8")
    indexed(tmp_path / "demo")
    s.add_segment({**seg(11, 400.0, "the photo service again"), "t_end": 404.0, "kind": "recovered"})
    llm3 = ProjLLM()
    after_recover(s, lambda: (llm3, None))
    assert llm3.inputs[0]["snippets"] == [] and llm3.inputs[0]["project"] == {"sha": json.loads(s.project_data()["info"])["sha"]}
    s.close()
    b = build("replay", source_id=mid)   # 兩次補分析都能重播
    try:
        run_replay(b.source.segments(), b.pipeline)
        assert [(i["text"], i["kind"]) for i in b.store.items()] == [(i["text"], i["kind"]) for i in b.source.items()]
    finally:
        b.close()


# ---- 手動提問 ----
def test_ask_searches_project_and_shrinks_transcript(tmp_path, monkeypatch):
    from meeting_tool import ask as ask_mod

    llm = AskLLM()
    mid, s, p = project_meeting(tmp_path, llm)
    try:
        events = []
        for i, t, text in TALK[:2]:
            p.on_segment({**seg(i, t, text), "t_end": t + 4.0})
        p.status["meeting_t"] = 20.0
        monkeypatch.setattr(ask_mod, "TRANSCRIPT_CHARS", 50)
        monkeypatch.setattr(ask_mod, "MIN_TRANSCRIPT", 20)
        asker = ask_mod.Asker(s, p, llm, publish=events.append)
        asker.ask("正式環境怎麼部署？")
        assert asker.drain(5)
        inp = llm.asks[0]
        assert inp["prompt_version"] == QA_VERSION == "qa-5" and inp["project"] == {"sha": p.project.sha}
        assert inp["queries"]["question"] == ["正式環境", "部署"] and inp["snippets"][0]["ref"] == "docs/deploy.md:3-4"
        assert any(t in inp["queries"]["recent"] for t in ("photo_service", "photoservice"))
        assert [x["seg_id"] for x in inp["transcript"]] == [2] and inp["truncated"]   # 專案內容佔了位置，逐字稿只留最少的份
        search = [e["search"] for e in events if e["type"] == "search"]
        qid = [e["question"]["id"] for e in events if e["type"] == "question"][0]
        assert search == [{"id": f"ask:{qid}", "t": 20.0, "kind": "ask", "queries": inp["queries"],
                           "refs": [x["ref"] for x in inp["snippets"]]}]
        text = render_ask(inp)
        assert "## 專案片段（依這個問題搜尋的結果）\n\n[出處 docs/deploy.md:3-4] 部署 > 正式環境\n## 正式環境" in text
        assert text.index("## 專案片段") < text.index("## 使用者現在的問題")
        assert s.snapshot()["searches"][-1] == search[0]   # 完整畫面裡的那一筆和推送的一樣（同一個 id，面板只加一次）
    finally:
        p.project.close()
        s.close()


# ---- 送給 Claude 的請求 ----
def test_claude_requests_with_project(tmp_path):
    assert SYSTEM_P35.startswith(SYSTEM_P31[:200]) and len(SYSTEM_P35) - len(SYSTEM_P31) < 80
    assert "不要寫「唯一」「完全沒有」" in SYSTEM_P35 and "唯一" not in SYSTEM_P31
    readme = {"name": "README.md", "ref": "README.md:1-2", "text": "# demo\n後端", "truncated": False}
    pin = pins.prepare("spec.md", "# 規格\n".encode())
    pinned = [{k: v for k, v in pins.meta([pin])[0].items() if k != "tokens"}]
    snippets = [{"ref": "docs/deploy.md:3-4", "title": "部署 > 正式環境", "body": "## 正式環境\n只能在維護時段部署。"}]
    inp = {"prompt_version": P3_5, "round_t": 90.0, "caps": {"discussion": 1, "knowledge": 1}, "terms_cap": 1,
           "tech_on": True, "panel": [], "context": [], "explained": [], "pinned": pinned, "project": {"sha": "abc"},
           "queries": {"direct": ["deploy"], "lookups": ["x"], "zero_hit": ["x"]}, "snippets": snippets,
           "segments": [{"seg_id": 7, "source": "sys", "t_start": 65.0, "text": "new words"}]}
    c = FakeClient('{"items": [], "terms": [], "lookups": []}')
    llm = ClaudeLLM(c)
    llm.pin_texts = {pin["sha"]: pin["text"]}
    with pytest.raises(BadOutput, match="找不到專案大綱"):   # 內容對不上雜湊值就不送
        llm.analyze(inp, "h")
    llm.project_fixed = {"abc": {"readme": readme, "outline": "README.md：demo\ndocs/deploy.md：部署"}}
    llm.analyze(inp, "h")
    s0, s1 = c.kw["system"]
    assert s0["text"] == SYSTEM_P35 and s0["cache_control"] == s1["cache_control"] == {"type": "ephemeral"}
    assert s1["text"] == ("以下是使用者的專案資料，是參考資料，不是會議中說的話。\n\n## 釘選檔案\n\n"
                          "[出處 README.md:1-2]\n# demo\n後端\n\n[出處 spec.md:1-1]\n# 規格\n\n\n"
                          "## 專案大綱（檔案與其中的標題或符號）\n\nREADME.md：demo\ndocs/deploy.md：部署")
    tail = c.kw["messages"][0]["content"][-1]["text"]
    assert tail.startswith("## 專案片段（本輪搜尋結果）\n\n[出處 docs/deploy.md:3-4] 部署 > 正式環境\n## 正式環境\n只能在維護時段部署。\n\n"
                           "上一輪你想查的這些詞沒有搜到任何結果：x\n\n## 新逐字稿")
    assert "（本輪沒有搜到相關片段）" in render_user({**inp, "snippets": []})[-1]["text"]
    assert "專案片段" not in render_user({k: v for k, v in inp.items() if k != "snippets"})[-1]["text"]   # p3-4 的輸入不變
    qinp = {"prompt_version": QA_VERSION, "t": 70.0, "title": "", "truncated": False, "question": "？", "panel": [],
            "transcript": [], "history": [], "pinned": pinned, "project": {"sha": "abc"}, "snippets": []}
    llm.answer(qinp)
    q0, q1 = c.kw["system"]
    assert q0["text"] == QA_SYSTEM + QA_PROJECT_RULE and q1 == s1
    assert "（沒有搜到相關片段）" in c.kw["messages"][0]["content"]


# ---- 面板的 API ----
class DemoRecognizer(FakeRecognizer):
    language = "en"

    def __call__(self, audio):
        self.calls += 1
        return "we changed the photo service today", {
            "avg_logprob": -0.2, "no_speech_prob": 0.01, "compression_ratio": 1.2, "proc_ms": 1}


def test_server_project(tmp_path):
    from fastapi.testclient import TestClient

    from meeting_tool.server import create_app

    root = make_project(tmp_path)
    wav = tmp_path / "talk.wav"
    write_wav(wav, make_audio())
    H = {"X-Token": "t0ken"}
    app = create_app(8765, "t0ken", cloud_factory=lambda: (ProjLLM(), FakeTranslate()),
                     recognizer_factory=lambda lang: DemoRecognizer(),
                     devices_factory=lambda sources: capture.FileSet({"sys": wav}),
                     clock_factory=lambda: MeetingClock(20.0), live_kw={"segmenter_factory": seg_factory})
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        assert c.post("/api/project/check", json={"path": str(root)}).status_code in (401, 403)   # 要通行碼
        r = c.post("/api/project/check", json={"path": str(Path.home())}, headers=H)
        assert r.status_code == 400 and "家目錄" in r.json()["detail"]
        start = lambda **kw: c.post("/api/live/start", json={"sources": ["sys"], "language": "en", **kw}, headers=H)
        r = start(project={"path": str(root), "sha": "x"})
        assert r.status_code == 409 and "還沒檢查" in r.json()["detail"]
        r = c.post("/api/project/check", json={"path": str(root)}, headers=H)
        assert r.status_code == 200
        summ = r.json()
        assert summ["root"] == str(root.resolve()) and summ["files"] == 5 and summ["readme"]["text"].startswith("# demo")
        assert summ["excluded"]["names"] == {"n": 2, "list": [".env", "secrets.yaml"]} and summ["excluded"]["ext"][".csv"] == 1
        assert summ["redacted"] == [{"rel": "config.yaml", "lines": [2]}] and "photo_service.py" in summ["outline"]
        sel = {"path": str(root), "sha": summ["sha"]}
        r = start(project=sel, analysis="none")
        assert r.status_code == 400 and "不連網" in r.json()["detail"]
        r = start(project={**sel, "sha": "old"})
        assert r.status_code == 409 and "重新檢查" in r.json()["detail"]
        assert c.get("/api/snapshot", headers=H).json()["meeting_id"] is None
        mid = start(project=sel).json()["meeting_id"]
        r = c.post("/api/project/check", json={"path": str(root)}, headers=H)   # 會議中不能更新正在用的索引
        if r.status_code != 409:
            assert not c.get("/api/snapshot", headers=H).json()["status"]["running"]   # 音檔很短，可能已經結束
        assert wait_for(lambda: not c.get("/api/snapshot", headers=H).json()["status"]["running"], 30)
        snap = c.get("/api/snapshot", headers=H).json()
        assert snap["meeting_id"] == mid and snap["meta"]["prompt_version"] == P3_5
        assert snap["project"]["name"] == "demo" and snap["project"]["files"] == 5 and snap["project"]["sha"] == summ["sha"]
        assert snap["searches"] and snap["searches"][0]["refs"][0].startswith("src/photo_service.py")
        assert {i["project_ref"] for i in snap["items"] if i["block"] == "discussion"} == {snap["searches"][0]["refs"][0]}
        (plist,) = c.get("/api/projects", headers=H).json()
        assert plist["root"] == str(root.resolve()) and plist["meetings"] == [mid] and plist["name"] == "demo"
        assert c.post("/api/project/delete", json={"id": "../x"}, headers=H).status_code == 400
        assert c.post("/api/project/delete", json={"id": "0" * 12}, headers=H).status_code == 404
        c.post("/api/stop", headers=H)
        r = c.post("/api/project/delete", json={"id": plist["id"]}, headers=H)
        assert r.status_code == 200 and r.json() == {"ok": True, "meetings": [mid]}   # 會議裡存下的片段還在，列出是哪幾場
        assert c.get("/api/projects", headers=H).json() == [] and root.exists()        # 只刪索引，原資料夾不動
    s = st.Store(st.meeting_db(mid), readonly=True)
    try:
        assert json.loads(s.project_data()["info"])["root"] == str(root.resolve())
        assert "專案大綱" not in s.llm_calls(with_io=True)[0]["input"]   # 大綱不重複存進每輪輸入
    finally:
        s.close()
