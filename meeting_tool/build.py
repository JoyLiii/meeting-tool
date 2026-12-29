"""所有元件只在這裡建立。"""
from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from . import dest
from . import glossary as gl
from . import pins as pins_mod
from . import project as project_mod
from . import store as st
from .analyzer import LLM, P3_4, P3_5, P3_6, P3_ALL, PROMPT_VERSION, FakeLLM, NullLLM, Pipeline, RecordedLLM


@dataclass
class Built:
    meeting_id: int
    store: st.Store
    pipeline: Pipeline
    source: st.Store | None = None
    runner: Any = None   # 即時會議的 live.LiveRunner

    def close(self) -> None:
        screen = getattr(self.runner, "screen", None)
        if screen is not None:   # 平常 LiveRunner.stop 已經停了；出錯提早關閉時也不能留著擷取畫面的執行緒
            screen.stop("end")
        if self.pipeline.project is not None:
            self.pipeline.project.close()
        self.store.close()
        if self.source is not None:
            self.source.close()


@dataclass
class View:
    """開啟一場已結束的會議來看：只有唯讀的資料庫，沒有管線，不跑任何東西、不改檔案。"""
    meeting_id: int
    store: st.Store

    def close(self) -> None:
        self.store.close()


def attach_pins(store: st.Store, pipeline: Pipeline, llm, pins: list[dict]) -> None:
    """釘選檔案存進會議資料庫，分析每輪帶著；給真的模型全文（輸入只記雜湊值）。"""
    for p in pins:
        store.add_attachment(p)
    pipeline.pins = pins_mod.meta(pins)
    pipeline.pin_texts = {p["sha"]: p["text"] for p in pins}
    if hasattr(llm, "pin_texts"):
        llm.pin_texts = dict(pipeline.pin_texts)


def attach_project(store: st.Store, pipeline: Pipeline, llm, project: project_mod.Project, save: bool = True) -> None:
    """專案資料夾：每輪固定帶的內容存進會議資料庫（重播不需要原資料夾），分析每輪帶著並搜尋片段。
    釘選檔案裡已經有同名的 README 時，不再另外帶一份。"""
    if project.readme and any(p["name"] == project.readme["name"] for p in pipeline.pins):
        project.readme = None
        project.info["sha"] = project_mod.fixed_sha(None, project.outline)
    if save:
        project_mod.save_fixed(store, project.info, {"readme": project.readme, "outline": project.outline,
                                                     "vocab": project.vocab, "names": project.names, "files": project.files})
    pipeline.project = project
    if hasattr(llm, "project_fixed"):
        llm.project_fixed = {project.sha: {"readme": project.readme, "outline": project.outline}}


def attach_recap(store: st.Store, pipeline: Pipeline, llm, publish: Callable[[dict], None] | None = None, *,
                 title: str = "", now: Callable[[], float] | None = None):
    """階段性的重點彙整：模型能做（有 recap）才掛上。會議資料記下版本，會後補辨識時才知道要不要補。"""
    from .recap import RECAP_VERSION, Recapper
    if not callable(getattr(llm, "recap", None)):
        return None
    pipeline.recapper = Recapper(
        store, llm, publish=publish, title=title, now=now,
        add_usage=lambda model, usage: pipeline.add_usage("recap", model, usage),
        on_status=pipeline.update_status, is_offline=lambda: bool(pipeline.status["offline"]))
    pipeline.status["recap"] = RECAP_VERSION
    store.set_meta("recap", RECAP_VERSION)
    return pipeline.recapper


def build(mode: str, *, source_id: int | None = None, publish: Callable[[dict], None] | None = None,
          title: str = "", llm: LLM | None = None, glossary: str | None = None) -> Built:
    """mode：
    - "replay"：語言模型用來源會議裡已存的輸出，不連網。
    - "fake"：測試用的假語言模型。
    - "custom"：由呼叫端傳入 llm（匯入逐字稿時使用）。
    即時會議另外由 build_live 建立。

    glossary 是固定名詞表的名稱（meeting_tool/glossaries/<名稱>.txt）。重播時沒指定就沿用來源會議的設定，
    結果才會和來源一樣。
    """
    source = None
    if mode == "replay":
        if source_id is None:
            raise ValueError("replay 模式需要來源會議的編號")
        source = st.Store(st.meeting_db(source_id), readonly=True)
        llm = RecordedLLM(source)
        if glossary is None:
            glossary = source.meta().get("glossary") or None
        calls = source.llm_calls()
        # 用來源當時的規則，每輪輸入才對得上
        version = source.meta().get("prompt_version") or (calls[0]["prompt_version"] if calls else PROMPT_VERSION)
        if version not in (PROMPT_VERSION, *P3_ALL):
            version = PROMPT_VERSION  # 來源記的是這裡不認得的版本：處理流程用 p1-0
    elif mode == "fake":
        llm = FakeLLM()
        version = PROMPT_VERSION
    elif mode == "custom":
        if llm is None:
            raise ValueError("custom 模式需要傳入 llm")
        version = PROMPT_VERSION
    else:
        raise ValueError(f"還不支援的模式：{mode}")
    mid = st.new_meeting_id()
    store = st.Store(st.meeting_db(mid))
    store.set_meta("title", title)
    store.set_meta("mode", mode)
    store.set_meta("llm", llm.name)
    if source_id is not None:
        store.set_meta("replay_of", str(source_id))
    if source is not None:   # 會後摘要的輸入用原本的主題（不含「重播：」）和專有名詞，重播後才能沿用；語言只給匯出用
        sm = source.meta()
        store.set_meta("source_title", sm.get("source_title") or sm.get("title", ""))
        for k in ("terms", "language"):
            if sm.get(k):
                store.set_meta(k, sm[k])
    matcher = None
    if glossary:
        matcher = gl.Matcher(gl.load(glossary))
        store.set_meta("glossary", glossary)
    translator = None
    if source is not None and source.translations():
        from .translate import RecordedTranslator
        translator = RecordedTranslator(store, source, publish)
    store.set_meta("prompt_version", version)
    pipeline = Pipeline(store, llm, publish, glossary=matcher, version=version, translator=translator)
    if source is not None:   # 來源會議的釘選檔案照樣帶著，每輪輸入才對得上
        attach_pins(store, pipeline, llm, source.attachments())
        got = project_mod.load_fixed(source)
        if got is not None:   # 專案資料夾：固定帶的內容和每輪的片段都沿用來源存下的，不重新搜尋
            attach_project(store, pipeline, llm, project_mod.RecordedProject(got[0], got[1], source))
    if source is not None and source.meta().get("flush_from"):   # 來源會議收尾從哪一輪開始：重播照樣（run_replay）
        pipeline.replay_flush_from = float(source.meta()["flush_from"])
    if source is not None and (shots := source.screenshots()):   # 來源會議的截圖：照登記的順序送進管線（replay.run_replay）
        pipeline.replay_screens = shots
        # 圖檔不複製：面板從原本那一場讀（重播的重播也指回最早那一場）
        store.set_meta("screens_from", source.meta().get("screens_from") or str(source_id))
    after: list[Callable[[], Any]] = []
    if source is not None and source.meta().get("recovered_analysis"):   # 會後補辨識的句子補分析過
        from .recovered import replay_passes
        after.append(lambda: replay_passes(pipeline, source))
    if source is not None and source.summary_calls():   # 會後摘要：重播出來的內容相同就沿用，絕不重新呼叫
        from .summary import replay_summaries
        after.append(lambda: replay_summaries(store, source, publish, mid))
    if after:
        pipeline.after_replay = lambda: [f() for f in after]
    if source is not None and any(a["kind"] == "mark" for a in source.actions()):   # ★ 標記在當時的會議時間照樣出現
        from .summary import RecordedMarks
        pipeline.replay_marks = RecordedMarks(store, source, publish, mid)
    if source is not None:   # 來源會議的手動提問在同一個會議時間照樣顯示
        from .ask import RecordedAsker
        pipeline.asker = RecordedAsker(store, source, pipeline, publish)
    if source is not None and source.recap_calls():   # 來源會議的重點彙整也在當時的會議時間顯示
        from .recap import RecordedRecapper
        pipeline.recapper = RecordedRecapper(store, source, publish=publish,
                                             add_usage=lambda model, usage: pipeline.add_usage("recap", model, usage))
        pipeline.status["recap"] = "recorded"
    return Built(mid, store, pipeline, source)


def build_live(*, devices, recognize, now: Callable[[], float], publish: Callable[[dict], None] | None = None,
               title: str = "", language: str = "zh", glossary: str | None = None, llm: LLM | None = None,
               translate=None, pins: list[dict] = (), project: project_mod.Project | None = None,
               screen_send: bool = False, screen_kw: dict | None = None, terms: list[str] = (),
               hotwords: str | None = None, hotword_tokens: int | None = None, **asr_kw) -> Built:
    """即時會議。devices 是 capture.DeviceSet（真的收音）或 capture.FileSet（模擬）；
    recognize 是 whisper_asr.Recognizer。

    llm 不給就是 NullLLM（不分析、不連網）。給了真的模型就用 p3 規則（p0-8）。
    translate 是 claude.ClaudeTranslate 這類可呼叫物件；給了就把英文句子翻成中文。
    pins 是 pins.prepare 處理過的釘選檔案，只在用真的模型分析時有意義。
    project 是 project.open_project 開好的專案資料夾；給了就用 p3-5（每輪搜尋片段）。
    terms／hotwords：會前列的專有名詞。只交給本機辨識當 hotwords，會後摘要當正確拼法；不進即時分析的輸入。
    screen_send：會議中擷取的畫面截圖可以送給 Claude（用 p3-6，每輪帶最新 2 張）。沒選的話，會議中仍然可以擷取畫面，
    但只存在這台電腦、不送出。擷取本身在會議中由 LiveRunner.start_screen 開始；screen_kw 是給 ScreenWatcher 的參數（測試用）。"""
    from .live import LiveASR, LiveRunner

    publish = publish or (lambda msg: None)
    llm = llm or NullLLM()
    mid = st.new_meeting_id()
    folder = st.meeting_db(mid).parent
    # 手機收音（devices.stream）：每次寫入都等硬碟同步，確認給手機的都真的在硬碟上；電腦收音照舊
    store = st.Store(st.meeting_db(mid), synchronous="FULL" if getattr(devices, "stream", False) else "NORMAL")
    try:   # 開始前就失敗（名詞表讀不到、參數不對等）：這場什麼都沒有，不留下空的會議資料夾
        store.set_meta("title", title)
        store.set_meta("mode", "live")
        store.set_meta("llm", llm.name)
        if (to := dest.of(llm) or dest.of(translate)) is not None:   # 送到哪一家、哪一台：會後補分析、摘要、匯出都看這筆
            store.set_meta("dest", to)
        store.set_meta("language", language)
        store.set_meta("asr", getattr(recognize, "name", "asr"))
        asr_to = dest.of(recognize)            # 遠端辨識：語音送到哪裡（本機辨識是 None，不寫）
        if asr_to is not None:
            store.set_meta("asr_dest", asr_to)
        store.set_meta("started_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        if terms:
            store.set_meta("terms", list(terms))
        if hotwords:
            store.set_meta("hotwords", hotwords)
            if hotword_tokens is not None:
                store.set_meta("hotword_tokens", str(hotword_tokens))
        matcher = None
        if glossary:
            matcher = gl.Matcher(gl.load(glossary))
            store.set_meta("glossary", glossary)
        if isinstance(llm, NullLLM) and (pins or project is not None or screen_send):
            raise ValueError("不分析時用不到釘選檔案、專案資料夾，畫面截圖也不會送出")
        # 選了「截圖可以送給 Claude」才用 p3-6；沒選的會議版本和以前一樣，輸入也一樣
        version = (PROMPT_VERSION if isinstance(llm, NullLLM) else P3_6 if screen_send
                   else P3_5 if project is not None else P3_4)
        store.set_meta("prompt_version", version)
        if screen_send:
            store.set_meta("screen_send", "1")
            lg = logging.getLogger("anthropic")   # SDK 在 DEBUG 會把整個請求（含截圖）寫進記錄
            if lg.getEffectiveLevel() < logging.INFO:
                lg.setLevel(logging.INFO)
        translator = None
        if translate is not None:
            from .translate import Translator
            translator = Translator(store, translate, publish=publish, now=now, title=title)
            store.set_meta("translate", translate.name)
        pipeline = Pipeline(store, llm, publish, glossary=matcher, now=now, version=version, translator=translator)
        if asr_to is not None:                 # 面板的「資料去向」照這筆寫；本機辨識沒有這一欄
            pipeline.status["asr_dest"] = asr_to
            bind = getattr(recognize, "bind_meeting", None)   # 專有名詞實際有沒有跟著語音送出去：遠端的辨識自己照實記
            if callable(bind):
                bind(store, publish, pipeline.status)
        if pins:
            attach_pins(store, pipeline, llm, list(pins))
        if project is not None:
            attach_project(store, pipeline, llm, project)
        if translator is not None:
            translator.on_usage = lambda model, usage: pipeline.add_usage("translate", model, usage)
            translator.on_status = pipeline.update_status
        if callable(getattr(llm, "answer", None)):   # 用 Claude 分析時才能手動提問
            from .ask import Asker
            pipeline.asker = Asker(store, pipeline, llm, publish, title=title)
            pipeline.status["ask"] = True
        attach_recap(store, pipeline, llm, publish, title=title, now=now)

        def on_event(kind: str, msg: str) -> None:
            publish({"type": "warning", "kind": kind, "message": msg})
            pipeline.update_status(warning=msg)

        asr = LiveASR(store, folder, devices, recognize, now=now, language=language,
                      on_dup=pipeline.mark_dup, on_event=on_event, **asr_kw)

        def screen_factory():
            """會議中第一次開始擷取畫面時才建立（才 import 畫面擷取的程式）。"""
            from .screen import ScreenControl
            ctl = ScreenControl(folder, store, pipeline.on_screen, pipeline.update_status, now, **(screen_kw or {}))
            if screen_send and hasattr(llm, "screens"):
                llm.screens = ctl.files   # 分析送出前從這裡讀圖檔、核對雜湊值
            return ctl
        return Built(mid, store, pipeline, runner=LiveRunner(pipeline, asr, now, screen_factory=screen_factory,
                                                             meeting_id=mid))
    except BaseException:
        store.close()
        shutil.rmtree(folder, ignore_errors=True)
        raise


def finish_live(built: Built) -> bool:
    """結束即時會議：停收音、等辨識做完、跑完最後幾輪分析，記下正常結束的時間。"""
    ok = built.runner.stop()
    built.store.set_meta("asr_complete", "1" if ok else "0")
    built.store.set_meta("ended_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return ok
