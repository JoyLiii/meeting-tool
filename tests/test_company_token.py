"""公司版：資料夾和通行碼檔「只有你能讀」的規則、protect、固定的通行碼（建立、讀取、換新、顯示）。

權限用假的後端（helpers/company.FakeAcl），不讀寫真的 Windows 權限；最後一個測試在暫存資料夾上真的跑一次
（只在 Windows；不碰 %LOCALAPPDATA%、不碰認證管理員）。通行碼都是測試當場產生的，只存在 tmp_path。
"""
import json
import os
import re

import pytest

from helpers.company import (AUTH_USERS, EVERYONE, FULL, INHERIT, INHERIT_ONLY, ME, OTHER, READ, TOKEN, USERS, company_dict,
                             make_cfg, mine, put_token, use_fake_acl, watch_writes, write_config)
from meeting_tool import server_config as sc
from meeting_tool.server_config import ConfigError, TokenError

ROTATE_HINT = "請執行 python -m meeting_tool.server_config rotate 重新產生"
URL_LINES = 4


@pytest.fixture(autouse=True)
def acl(monkeypatch):
    return use_fake_acl(monkeypatch)


@pytest.fixture
def tty(monkeypatch):
    monkeypatch.setattr(sc, "_is_tty", lambda: True)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """設定檔用環境變數指到暫存資料夾裡的那一份。回傳（設定的內容, 設定檔）。"""
    d = company_dict(tmp_path)
    p = write_config(tmp_path, d)
    monkeypatch.setenv(sc.ENV, str(p))
    sc.reset()
    return d, p


def run(cmd, capsys):
    with pytest.raises(SystemExit) as e:
        sc.main(cmd)
    out, err = capsys.readouterr()
    return e.value.code, out, err


# ---- 「只有你能讀」----
def test_private_means_only_me_system_and_administrators(tmp_path, acl):
    p = tmp_path / "x"
    p.mkdir()
    assert sc.private_problem(p) is None                                  # 自己、系統、系統管理員
    acl.set(p, aces=[(0, INHERIT, FULL, ME)])
    assert sc.private_problem(p) is None
    acl.set(p, aces=[])                                                   # 空的清單：只有擁有者改得了
    assert sc.private_problem(p) is None
    for owner in (sc.SID_SYSTEM, sc.SID_ADMINS):                          # 用系統管理員身分建立的
        acl.set(p, owner=owner)
        assert sc.private_problem(p) is None
    acl.set(p, extra=[(1, 0, FULL, EVERYONE), (1, INHERIT, FULL, OTHER)])  # 「拒絕」誰都沒關係
    assert sc.private_problem(p) is None
    acl.set(p, extra=[(0, INHERIT, 0, USERS)])                            # 沒有內容的「允許」
    assert sc.private_problem(p) is None


@pytest.mark.parametrize("sid,name", [(USERS, "BUILTIN\\Users"), (AUTH_USERS, "NT AUTHORITY\\Authenticated Users"),
                                      (EVERYONE, "Everyone"), (OTHER, "CORP\\someone"), ("S-1-3-0", "S-1-3-0")])
def test_any_other_account_makes_it_not_private(tmp_path, acl, sid, name):
    p = tmp_path / "x"
    p.mkdir()
    for mask in (READ, FULL, 0x1):
        acl.set(p, extra=[(0, INHERIT, mask, sid)])
        assert sc.private_problem(p) == f"{name} 也能用"
    acl.set(p, extra=[(0, INHERIT_ONLY, READ, sid)])                      # 只給裡面的檔案繼承的也算：錄音就在裡面
    assert sc.private_problem(p) == f"{name} 也能用"


def test_owner_missing_dacl_unknown_ace_and_missing_path(tmp_path, acl):
    p = tmp_path / "x"
    p.mkdir()
    acl.set(p, owner=OTHER)                                               # 別的帳號先建好的：權限看起來再對也不算
    assert sc.private_problem(p) == "擁有者是 CORP\\someone"
    acl.acls[p] = (ME, None)                                              # 沒有權限清單：任何人都能用
    assert sc.private_problem(p) == "沒有設定權限，任何帳號都能讀寫"
    for kind in (2, 5, 9, 0x11):                                          # 稽核、物件、條件式……：看不懂就不算
        acl.set(p, extra=[(kind, 0, READ, ME)])
        assert sc.private_problem(p) == "有這個程式看不懂的權限設定"
    acl.set(p, extra=[(0, 0, READ, USERS), (0, 0, READ, USERS), (0, 0, READ, EVERYONE)])
    assert sc.private_problem(p) == "BUILTIN\\Users、Everyone 也能用"
    assert sc.private_problem(tmp_path / "nope") == "找不到"

    def boom(path):
        raise OSError(5, "存取被拒")
    acl.describe = boom
    assert sc.private_problem(p) == "讀不到權限（OSError）"                 # 讀不到就當成不是


# ---- data_dir、protect ----
def test_data_dir_readable_by_users_is_refused_until_protect(tmp_path, acl, home, capsys):
    d, p = home
    data = tmp_path / "co-data"
    acl.set(data, extra=[(0, INHERIT, READ, USERS)])
    with pytest.raises(ConfigError) as e:
        sc.load(p)
    assert e.value.reason == (f"data_dir 不是只有你能讀：{data}（BUILTIN\\Users 也能用）。會議的錄音和逐字稿都放在這裡。"
                              "請執行 python -m meeting_tool.server_config protect")
    code, out, err = run(["check"], capsys)
    assert code == 78 and "data_dir 不是只有你能讀" in err and out == ""
    code, out, err = run(["protect"], capsys)
    assert code == 0 and err == ""
    assert out.splitlines() == [f"已設定：{data} 只有你（和系統、系統管理員）能讀寫",
                                f"已確認：放通行碼的資料夾 {tmp_path / 'co-token'} 只有你能讀寫"]
    assert acl.protected == [data]                       # 自訂的通行碼資料夾只檢查，不改
    assert sc.load(p).data_dir == data
    assert run(["check"], capsys)[0] == 0


def test_protect_failures_exit_1(tmp_path, acl, home, capsys):
    data = tmp_path / "co-data"
    acl.protect_error = OSError(5, "存取被拒")
    code, out, err = run(["protect"], capsys)
    assert code == 1 and out == ""
    assert err.strip().startswith(f"設不了權限：{data}（OSError: ") and err.strip().endswith(
        "）。請用你自己的帳號建立這個資料夾，放在 NTFS 磁碟上")
    # 設了卻沒有生效（例如不是 NTFS）
    acl.protect_error = None
    acl.make_private_dir = lambda path: None
    acl.set(data, extra=[(0, INHERIT, FULL, EVERYONE)])
    code, out, err = run(["protect"], capsys)
    assert code == 1 and err.strip() == f"設不了權限：{data}（Everyone 也能用）。請用你自己的帳號建立這個資料夾，放在 NTFS 磁碟上"


def test_protect_checks_but_never_changes_a_custom_token_folder(tmp_path, acl, home, capsys):
    tok = tmp_path / "co-token"
    acl.set(tok, extra=[(0, INHERIT, READ, USERS)])
    code, out, err = run(["protect"], capsys)
    assert code == 1 and acl.protected == [tmp_path / "co-data"]
    assert err.strip() == f"設不了權限：{tok}（BUILTIN\\Users 也能用）。請用你自己的帳號建立這個資料夾，放在 NTFS 磁碟上"


def test_protect_creates_the_default_token_folder(tmp_path, acl, monkeypatch, capsys):
    p = write_config(tmp_path, company_dict(tmp_path, token_file=...))
    monkeypatch.setenv(sc.ENV, str(p))
    folder = sc.default_token_file().parent
    assert tmp_path in folder.parents and not folder.exists()   # conftest 的圍欄：不是真的 %LOCALAPPDATA%
    code, out, err = run(["protect"], capsys)
    assert code == 0 and folder.is_dir() and acl.protected == [tmp_path / "co-data"]   # 只建立，不改權限
    assert f"已確認：放通行碼的資料夾 {folder} 只有你能讀寫" in out.splitlines()


# ---- 通行碼：建立 ----
def test_token_is_created_only_through_the_protected_path(tmp_path, acl, monkeypatch):
    cfg = make_cfg(tmp_path)
    writes = watch_writes(monkeypatch)
    token = sc.create_token(cfg)
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    assert acl.created == [cfg.token_file]
    assert [w for w in writes if w.parent == cfg.token_file.parent] == []   # 沒有任何一次是先用一般的方式開檔
    assert cfg.token_file.read_bytes() == token.encode("ascii") + b"\n"
    assert sc.read_token(cfg) == token
    assert sc.create_token(cfg) == token and acl.created == [cfg.token_file]   # 已經有就用它，不重新產生


def test_a_token_file_that_did_not_end_up_private_is_deleted(tmp_path, acl):
    cfg = make_cfg(tmp_path)
    acl.create_acl = mine((0, 0, READ, USERS))
    with pytest.raises(TokenError) as e:
        sc.create_token(cfg)
    assert str(e.value) == (f"通行碼檔 {cfg.token_file} 設不了「只有你的帳號能讀」的權限（BUILTIN\\Users 也能用）。"
                            "請拿掉 token_file 這一行（用預設位置）")
    assert not cfg.token_file.exists()

    def no_way(path):
        raise OSError(22, "這個磁碟不支援權限")
    acl.create_private_file = no_way
    with pytest.raises(TokenError, match="設不了「只有你的帳號能讀」的權限（OSError: "):
        sc.create_token(cfg)
    assert not cfg.token_file.exists() and list(cfg.token_file.parent.iterdir()) == []


def test_token_is_not_created_in_a_folder_others_can_read(tmp_path, acl):
    cfg = make_cfg(tmp_path)
    acl.set(cfg.token_file.parent, extra=[(0, INHERIT, READ, USERS)])
    for rotate in (False, True):
        with pytest.raises(TokenError) as e:
            sc.create_token(cfg, rotate=rotate)
        assert "所在的資料夾：BUILTIN\\Users 也能用" in str(e.value) and "請拿掉 token_file 這一行（用預設位置）" in str(e.value)
    assert acl.created == [] and list(cfg.token_file.parent.iterdir()) == []
    gone = make_cfg(tmp_path, token_file=(tmp_path / "nope" / "t.txt").as_posix())
    with pytest.raises(TokenError, match="找不到這個資料夾"):
        sc.create_token(gone)
    assert not (tmp_path / "nope").exists()            # 自訂的位置不會幫忙建立


def test_the_default_token_folder_is_created_on_first_use(tmp_path, acl):
    cfg = make_cfg(tmp_path, token_file=...)
    folder = cfg.token_file.parent
    assert tmp_path in folder.parents and not folder.exists()
    token = sc.create_token(cfg)
    assert sc.read_token(cfg) == token and acl.created == [folder / "panel-token.txt"]


# ---- 通行碼：每次啟動都檢查 ----
def test_missing_token_tells_the_user_to_run_url(tmp_path):
    cfg = make_cfg(tmp_path)
    with pytest.raises(TokenError) as e:
        sc.read_token(cfg)
    assert str(e.value) == "還沒有通行碼。請用你自己的 Windows 帳號在這台伺服器執行：python -m meeting_tool.server_config url"
    assert isinstance(e.value, ConfigError)


def test_a_planted_token_file_is_refused(tmp_path, acl, home, tty, capsys):
    """別的帳號先放好的檔（擁有者不是自己）：就算內容像通行碼、權限看起來對，也不用。"""
    cfg = make_cfg(tmp_path)
    put_token(cfg)
    acl.acls[cfg.token_file] = (OTHER, [(0, 0, FULL, ME)])
    with pytest.raises(TokenError) as e:
        sc.read_token(cfg)
    assert str(e.value) == f"通行碼檔 {cfg.token_file} 不是只有你能讀（擁有者是 CORP\\someone）。{ROTATE_HINT}"
    code, out, err = run(["url"], capsys)                 # url 也不會把它拿來用
    assert code == 1 and TOKEN not in out + err and "不是只有你能讀（擁有者是 CORP\\someone）" in err
    assert acl.created == [] and cfg.token_file.read_text() == TOKEN + "\n"   # 沒有動它，也沒有另外建立


def test_token_file_or_folder_readable_by_others_is_refused(tmp_path, acl):
    cfg = make_cfg(tmp_path)
    put_token(cfg)
    assert sc.read_token(cfg) == TOKEN
    acl.set(cfg.token_file, extra=[(0, 0, READ, USERS)])
    with pytest.raises(TokenError) as e:
        sc.read_token(cfg)
    assert str(e.value) == f"通行碼檔 {cfg.token_file} 不是只有你能讀（BUILTIN\\Users 也能用）。{ROTATE_HINT}"
    del acl.acls[cfg.token_file]
    acl.set(cfg.token_file.parent, extra=[(0, INHERIT_ONLY, READ, EVERYONE)])
    with pytest.raises(TokenError) as e:
        sc.read_token(cfg)
    assert str(e.value) == f"通行碼檔 {cfg.token_file} 不是只有你能讀（所在的資料夾：Everyone 也能用）。{ROTATE_HINT}"


@pytest.mark.parametrize("content", [b"", b"short", b"a" * 31, b"a" * 129, b"has space " + b"a" * 40, b"a" * 40 + b"\nsecond-line",
                                     "通行碼".encode("utf-8") * 20, b"\xff" * 40, b"a" * 20 + b"=" + b"a" * 20,
                                     b"a" * 2000])
def test_bad_token_content_is_refused(tmp_path, content):
    cfg = make_cfg(tmp_path)
    cfg.token_file.write_bytes(content)
    with pytest.raises(TokenError) as e:
        sc.read_token(cfg)
    assert str(e.value) == f"通行碼檔 {cfg.token_file} 的內容不對。{ROTATE_HINT}"


def test_good_token_content(tmp_path):
    cfg = make_cfg(tmp_path)
    for content in (b"a" * 32, b"A-z_0" * 20 + b"\r\n", b"  " + b"b" * 128 + b"\n"):
        cfg.token_file.write_bytes(content)
        assert sc.read_token(cfg) == content.decode().strip()


# ---- 通行碼：換新 ----
def test_rotate_changes_the_value_through_a_protected_temp_file(tmp_path, acl, monkeypatch):
    cfg = make_cfg(tmp_path)
    old = sc.create_token(cfg)
    writes = watch_writes(monkeypatch)
    new = sc.create_token(cfg, rotate=True)
    assert new != old and sc.read_token(cfg) == new and re.fullmatch(r"[A-Za-z0-9_-]{43}", new)
    assert len(acl.created) == 2 and re.fullmatch(r"panel-token\.[0-9a-f]{8}\.tmp", acl.created[1].name)
    assert acl.created[1].parent == cfg.token_file.parent        # 同一個資料夾，一次換掉
    assert [w for w in writes if w.parent == cfg.token_file.parent] == []
    assert [p.name for p in cfg.token_file.parent.iterdir()] == ["panel-token.txt"]   # 暫存的不留下
    # 還沒有通行碼時 rotate 也可以
    cfg.token_file.unlink()
    first = sc.create_token(cfg, rotate=True)
    assert sc.read_token(cfg) == first


def test_rotate_leaves_the_old_token_when_the_new_file_is_not_private(tmp_path, acl):
    cfg = make_cfg(tmp_path)
    old = sc.create_token(cfg)
    acl.acls.pop(cfg.token_file)                # 舊的檔照預設（只有自己）
    acl.create_acl = mine((0, 0, READ, EVERYONE))
    with pytest.raises(TokenError):
        sc.create_token(cfg, rotate=True)
    assert sc.read_token(cfg) == old and [p.name for p in cfg.token_file.parent.iterdir()] == ["panel-token.txt"]


# ---- 命令列：url、rotate ----
def test_url_and_rotate_refuse_when_stdout_is_not_a_terminal(tmp_path, acl, home, capsys):
    cfg = make_cfg(tmp_path)
    for cmd in ("url", "rotate"):
        code, out, err = run([cmd], capsys)     # capsys 的 stdout 不是終端機（和轉向到檔案、服務的紀錄一樣）
        assert code == 1 and out == "" and err.strip() == "通行碼只顯示在終端機畫面上，不寫進檔案"
    assert acl.created == [] and not cfg.token_file.exists()
    put_token(cfg)
    for cmd in ("url", "rotate"):
        code, out, err = run([cmd], capsys)
        assert code == 1 and TOKEN not in out + err
    assert cfg.token_file.read_text() == TOKEN + "\n"   # rotate 也沒有換


def test_url_creates_the_token_once_and_prints_no_token_url(tmp_path, acl, tty, capsys, monkeypatch):
    p = write_config(tmp_path, company_dict(tmp_path, tunnel_port=19001))
    monkeypatch.setenv(sc.ENV, str(p))
    cfg = sc.load(p)
    code, out, err = run(["url"], capsys)
    token = sc.read_token(cfg)
    assert code == 0 and err == ""
    assert out.splitlines() == [
        "面板網址（加到書籤）：http://localhost:19001/",
        f"第一次用瀏覽器開啟時，貼上這組通行碼：{token}",
        "通行碼不要放進網址、不要存成書籤、不要傳給別人。",
        "用 SSH 通道時：ssh 視窗如果出現 Address already in use，代表本機的連接埠被別的程式占用，先不要開面板。"]
    assert "#token" not in out and out.count(token) == 1 and "token=" not in out
    assert run(["url"], capsys)[1] == out and acl.created == [cfg.token_file]   # 第二次：同一組，不重新產生
    code, out2, err = run(["rotate"], capsys)
    new = sc.read_token(cfg)
    assert code == 0 and new != token and token not in out2 and "#token" not in out2
    assert out2.splitlines() == [*out.replace(token, new).splitlines(), "重新啟動會議程式之後才生效；舊的通行碼就不能用了"]
    assert len(out2.splitlines()) == URL_LINES + 1


def test_url_with_a_bad_token_file_does_not_adopt_or_replace_it(tmp_path, acl, home, tty, capsys):
    cfg = make_cfg(tmp_path)
    cfg.token_file.write_text("not a token")
    code, out, err = run(["url"], capsys)
    assert code == 1 and out == "" and "的內容不對" in err and ROTATE_HINT in err
    assert cfg.token_file.read_text() == "not a token" and acl.created == []
    code, out, err = run(["rotate"], capsys)     # rotate 才會換掉
    assert code == 0 and sc.read_token(cfg) in out


def test_the_config_file_never_holds_the_token(tmp_path, acl, home, tty, capsys):
    d, p = home
    before = p.read_bytes()
    run(["url"], capsys)
    token = sc.read_token(make_cfg(tmp_path))
    assert p.read_bytes() == before and token not in json.dumps(d)
    assert token not in os.environ.values()      # 不放進環境變數（伺服器上別的帳號看得到）


# ---- 真的在暫存資料夾上跑一次（Windows）----
@pytest.mark.skipif(os.name != "nt", reason="只有 Windows 有這套權限")
def test_real_windows_permissions_on_a_temp_folder(tmp_path, monkeypatch):
    real = sc._WinAcl()
    monkeypatch.setattr(sc, "_acl", real)
    folder = tmp_path / "real-private"
    folder.mkdir()
    (folder / "old.txt").write_text("先前就在裡面的檔")
    me = real.me()
    assert re.fullmatch(r"S-1-[0-9-]+", me) and me not in (sc.SID_SYSTEM, sc.SID_ADMINS)
    try:
        real.make_private_dir(folder)
    except OSError as e:   # 暫存資料夾所在的磁碟不支援權限（不是 NTFS）
        pytest.skip(f"這個暫存資料夾設不了權限：{e}")
    owner, aces = real.describe(folder)
    assert {sid for _, _, _, sid in aces} == {me, sc.SID_SYSTEM, sc.SID_ADMINS}
    assert all(kind == 0 and flags & 0x3 == 0x3 and mask == 0x1F01FF for kind, flags, mask, _ in aces)
    assert sc.private_problem(folder) is None
    assert sc.private_problem(folder / "old.txt") is None      # 已經在裡面的也重新套用了
    assert sc.private_problem(tmp_path / "nope") == "找不到"
    # 通行碼檔：建立的那一刻就只有自己
    cfg = make_cfg(tmp_path, token_file=(folder / "panel-token.txt").as_posix())
    token = sc.create_token(cfg)
    assert sc.read_token(cfg) == token
    owner, aces = real.describe(cfg.token_file)
    assert aces == [(0, 0, 0x1F01FF, me)] and owner in (me, sc.SID_ADMINS)
    with pytest.raises(FileExistsError):                         # 已經有東西在就不建立（不會蓋掉、不會沿用）
        real.create_private_file(cfg.token_file)
    assert sc.read_token(cfg) == token
    new = sc.create_token(cfg, rotate=True)
    assert new != token and sc.read_token(cfg) == new
    assert real.describe(cfg.token_file)[1] == [(0, 0, 0x1F01FF, me)]   # 換過之後還是只有自己
    assert [p.name for p in folder.iterdir() if p.name.startswith("panel-token")] == ["panel-token.txt"]
    assert isinstance(real.name(sc.SID_SYSTEM), str) and real.name("S-1-0-99999") == "S-1-0-99999"
