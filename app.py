# Rime 詞庫匯入工具：本機網頁介面（只綁 127.0.0.1），用 PIME 內附 Python 的 tornado。
# 啟動：pythonw.exe app.py（或「啟動詞庫工具.cmd」、輸入法選單的「詞庫工具」）
# 每次啟動產生一次性密鑰，經自動送出的本機登入頁換成 cookie；沒人用一段時間就自己結束。
# 查碼在這裡做（讀詞典檔）；讀寫造詞紀錄走 Rime 內建的「同步」（見 rime_sync.py），不必在 PIME 裡裝東西。
import hmac, json, os, re, subprocess, sys, time, threading, traceback, uuid
import asyncio
import tornado.ioloop
import tornado.web

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lexicon_core as lc
import rime_sync
from rime_sync import SyncError

# 隨 PIME 一起安裝時放在 input_methods\rime\lexicon-tool：安裝資料夾不能寫入，自己的詞表改放使用者資料夾
BUNDLED = os.path.isfile(os.path.join(HERE, "..", "librime.py")) and os.path.isdir(os.path.join(HERE, "..", "data"))
BUNDLED_WORDS = os.path.join(HERE, "words")
DATA_DIR = os.environ.get("LEXICON_DATA_DIR") or os.path.join(os.environ.get("APPDATA", HERE), "PIME", "lexicon-tool")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
EXPORT_DIR = os.path.join(DATA_DIR, "exports")
WORK_DIR = os.path.join(DATA_DIR, "work")
WORDS_DIR = os.path.join(DATA_DIR, "words") if BUNDLED else BUNDLED_WORDS
for d in (BACKUP_DIR, EXPORT_DIR, WORK_DIR, WORDS_DIR):
    os.makedirs(d, exist_ok=True)

LOCK = threading.Lock()   # 一次只做一件寫入


def dirs():
    return (os.environ.get("LEXICON_USER_DIR") or lc.default_user_dir(),
            os.environ.get("LEXICON_SHARED_DIR")
            or (os.path.normpath(os.path.join(HERE, "..", "data")) if BUNDLED else lc.default_shared_dir()))


def stamp():
    return time.strftime("%Y%m%d-%H%M%S")


def sync():
    user, shared = dirs()
    s = rime_sync.RimeSync(user, DATA_DIR, log=log)
    s.recover()             # 先還原上次沒做完的，才看得到使用者自己的設定
    bad = rime_sync.check_sync_path(user, shared)
    if bad:
        raise SyncError("%s，要先處理才能繼續：\n%s\n\n%s\n%s" % (
            bad["title"], bad["path"], bad["reason"], "\n".join("%d. %s" % (i + 1, t) for i, t in enumerate(bad["todo"]))))
    return s


SNAP = {}   # 這次開啟期間讀過的造詞紀錄 {userdb: {(詞, 碼): 次數}}，給預覽查慣用碼用，免得每次預覽都同步


def live(snap):
    return {k: n for k, n in snap.items() if n >= 0}


def pull(userdb, tag=None):
    """讀出目前的造詞紀錄。有 tag 就把 Rime 匯出的原檔留一份當備份。回傳 (內容, 備份資訊或 None)。"""
    path = os.path.join(BACKUP_DIR, "%s-%s-%s.txt" % (userdb, tag, stamp())) if tag else None
    snap = sync().run(userdb, keep_snapshot=path)
    SNAP[userdb] = snap
    if not path or not os.path.isfile(path):
        return snap, None
    return snap, {"entries": len(live(snap)), "path": path}


def push(userdb, snap, target, remove=()):
    """把造詞紀錄改成想要的樣子：target {(詞, 碼): 次數} 要有，remove 裡的要刪掉。
    Rime 合併時次數取絕對值大的：已有更高次數的不用動；刪過的要比墓碑大才回得來。"""
    rows = []
    for k, n in target.items():
        cur = snap.get(k)
        n = max(n, 1)
        if cur is None:
            rows.append(k + (n,))
        elif cur < 0:
            rows.append(k + (max(n, -cur + 1),))
        elif n > cur:
            rows.append(k + (n,))
    for k in remove:
        if k not in target:
            rows.append(k + (-(snap[k] + 1),))
    if rows:
        SNAP[userdb] = snap = sync().run(userdb, rows)
    return snap


def read_rows(path):
    """讀造詞紀錄檔，Rime 匯出格式（詞、碼、次數）和同步格式（碼、詞、c=…）都可以。只要還有效的詞。"""
    snap = rime_sync.read_snapshot(path)
    if not snap:
        snap = {}
        for w, c, n in lc.read_userdb_export(path):
            k = (w, c.strip(" "))
            snap[k] = max(n, snap.get(k, n))
    return live(snap)


def wordlists():
    out = []
    for folder in dict.fromkeys((WORDS_DIR, BUNDLED_WORDS)):
        for fn in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
            if fn.lower().endswith(".txt"):
                p = os.path.join(folder, fn)
                with open(p, encoding="utf-8-sig") as f:
                    n = sum(1 for l in f if l.strip() and not l.startswith("#"))
                out.append({"name": fn[:-4], "path": p, "count": n})
    return out


def _encoder(schema, by_rule=True):
    user, shared = dirs()
    info = lc.analyze_schema(schema, user, shared)
    if not info.get("ok"):
        raise RuntimeError("%s：%s" % (info["name"], info["reason"]))
    pref = None
    if info["mode"] == "syllable":
        # 用目前造詞紀錄裡實際打的碼當優先（例如倉頡三代／五代二選一）
        db = info["userdb"]
        try:
            snap = SNAP[db] if db in SNAP else pull(db)[0]
            pref = lc.preferred_codes([k + (n,) for k, n in live(snap).items()])
        except SyncError as e:
            log("讀不到造詞紀錄，查碼不參考慣用碼：%s" % e)
    return info, lc.Encoder(info, user, shared, prefer=pref, by_rule=by_rule)


def api_build(a):
    info, enc = _encoder(a["schema"], a.get("by_rule", True) is not False)
    words = lc.read_wordlist(a["wordlist"])
    out = os.path.join(WORK_DIR, "import-%s-%s.txt" % (info["userdb"], stamp()))
    st = lc.build_import(words, enc, out, cap=int(a.get("cap") or 0) or None, skip_guess=bool(a.get("skip_guess")))
    sample = []
    with open(out, encoding="utf-8") as f:
        for line in f:
            if not line.startswith("#"):
                w, c, n = line.rstrip("\n").split("\t")
                sample.append([w, c.replace(lc.ENC_PREFIX, ""), n])
            if len(sample) >= 15:
                break
    st.update(schema=info, sample=sample)
    return st


# ---------- API ----------
def api_status(a):
    user, shared = dirs()
    current = version = None
    try:  # 目前在用的方案
        current = (lc._read_yaml(os.path.join(user, "user.yaml")).get("var") or {}).get("previously_selected_schema")
    except Exception:
        pass
    try:
        with open(os.path.join(user, "installation.yaml"), "rb") as f:     # 舊版可能是 Big5，當位元組讀
            version = re.search(rb"^rime_version:\s*[\"']?([\w.]+)", f.read(), re.M).group(1).decode()
    except Exception:
        pass
    return {"running": rime_sync.pime_running(), "rime_version": version, "user_dir": user, "shared_dir": shared,
            "data_dir": DATA_DIR, "current": current, "sync_bad": rime_sync.check_sync_path(user, shared)}


def api_schemas(a):
    return lc.list_schemas(*dirs())


def api_wordlists(a):
    return wordlists()


def api_preview(a):
    with LOCK:
        return api_build(a)


def _cleared(snap, keep_chars):
    """要清掉哪些詞：keep_chars 就留單字（打字習慣）。回傳 (要刪的, 留下筆數)。"""
    cur = live(snap)
    gone = [k for k in cur if not (keep_chars and len(k[0]) == 1)]
    return gone, len(cur) - len(gone)


def api_import_words(a):
    with LOCK:
        info = _info(a["schema"])
        snap, bk = pull(info["userdb"], "before-import")
        st = api_build(a)
        target = read_rows(st["path"])
        gone = ()
        if a.get("clear"):      # 先清再灌：一次同步做完
            gone, kept = _cleared(snap, not a.get("clear_chars"))
            st.update(cleared=len(gone), kept=kept)
        after = push(info["userdb"], snap, target, gone)
        st.update(backup=bk, imported=len(target), after=len(live(after)))
        return st


def api_clear(a):
    """清除造詞紀錄裡的詞組（預設保留單字；clear_chars 就連單字一起清）。先備份，可從備份還原。"""
    with LOCK:
        userdb = _info(a["schema"])["userdb"]
        snap, bk = pull(userdb, "before-clear")
        if not bk:
            return {"backup": None, "removed": 0, "kept": 0}
        gone, kept = _cleared(snap, not a.get("clear_chars"))
        after = push(userdb, snap, {}, gone)
        return {"backup": bk, "removed": len(gone), "kept": kept, "entries": len(live(after))}


def api_export(a):
    with LOCK:
        userdb = _info(a["schema"])["userdb"]
        cur = live(pull(userdb)[0])
        if not cur:
            raise RuntimeError("「%s」還沒有造詞紀錄（沒用這個方案打過字），沒有東西可匯出" % userdb)
        path = os.path.join(EXPORT_DIR, "%s-export-%s.txt" % (userdb, stamp()))
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write("# Rime user dictionary export\n#@/db_name\t%s\n#@/db_type\tuserdb\n" % userdb)
            for (w, c), n in cur.items():
                f.write("%s\t%s\t%d\n" % (w, c, n))
        return {"entries": len(cur), "path": path}


def _user_file(path):
    path = path.strip().strip('"')
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    rows = read_rows(path)
    if not rows:
        raise RuntimeError("這個檔裡沒有造詞紀錄：%s" % path)
    return rows


def api_import_file(a):
    with LOCK:
        info = _info(a["schema"])
        if info.get("no_user_dict"):
            raise RuntimeError("%s：%s" % (info["name"], info["reason"]))
        userdb = info["userdb"]
        rows = _user_file(a["path"])
        snap, bk = pull(userdb, "before-merge")
        after = push(userdb, snap, rows)
        return {"backup": bk, "imported": len(rows), "entries": len(live(after))}


def api_restore(a):
    with LOCK:
        userdb = _info(a["schema"])["userdb"]
        rows = _user_file(a["path"])
        snap, bk = pull(userdb, "before-restore")
        after = push(userdb, snap, rows, [k for k in live(snap) if k not in rows])
        return {"backup": bk, "entries": len(live(after))}


def api_backups(a):
    out = []
    for folder, kind in ((BACKUP_DIR, "備份"), (EXPORT_DIR, "匯出")):
        for fn in sorted(os.listdir(folder), reverse=True):
            if fn.endswith(".txt"):
                p = os.path.join(folder, fn)
                db = ""
                with open(p, encoding="utf-8-sig") as f:
                    for _ in range(4):
                        l = f.readline()
                        if l.startswith("#@/db_name"):
                            db = l.rstrip("\r\n").split("\t")[-1]
                out.append({"kind": kind, "name": fn, "path": p, "userdb": db, "size": os.path.getsize(p),
                            "time": time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(p)))})
    return out


def api_open_folder(a):
    os.startfile(DATA_DIR if a.get("which") != "words" else WORDS_DIR)
    return True


def _info(schema):
    user, shared = dirs()
    info = lc.analyze_schema(schema, user, shared)
    if not info.get("ok") and not info.get("userdb"):
        # 不能匯入詞組的方案，造詞紀錄仍可匯出／還原：用翻譯器的詞典名
        info["userdb"] = info.get("dictionary") or schema
    return info


API = {"status": api_status, "schemas": api_schemas, "wordlists": api_wordlists, "preview": api_preview,
       "import_words": api_import_words, "export": api_export, "import_file": api_import_file,
       "restore": api_restore, "clear": api_clear, "backups": api_backups, "open_folder": api_open_folder}


# ---------- 輸入法選單入口 ----------
MENU_BEGIN = "# >>> lexicon-tool 詞庫工具（由詞庫工具加入，移除請用工具裡的按鈕）"
MENU_END = "# <<< lexicon-tool"
SHORTCUT = os.path.join(DATA_DIR, "lexicon-tool.lnk")


def _pythonw():
    d = os.path.dirname(sys.executable)
    p = os.path.join(d, "pythonw.exe")
    return p if os.path.isfile(p) else sys.executable


def _menu_files():
    user, shared = dirs()
    return os.path.join(user, "PIME.custom.yaml"), os.path.join(shared, "PIME.yaml")


def _read(p):
    with open(p, encoding="utf-8-sig") as f:
        return f.read()


def _menu_block(base_text):
    """從 PIME.yaml 取出頂層 menu: 清單的各行（不含 menu: 本身）。"""
    lines, out, inside = base_text.splitlines(), [], False
    for l in lines:
        if not inside:
            if re.match(r"^menu:\s*(#.*)?$", l):
                inside = True
            continue
        if l and not l[0].isspace() and not l.startswith("#") and not l.startswith("-"):
            break
        out.append(l)
    while out and not out[-1].strip():
        out.pop()
    return out


def _menu_builtin():
    """PIME 內附這個工具，而且目前生效的選單裡有內建項目。使用者自訂的 menu 會整個蓋掉內附選單，要看自訂的那份。"""
    custom, base = _menu_files()
    if not BUNDLED or not os.path.isfile(base):
        return False
    text = _read(custom) if os.path.isfile(custom) else ""
    if MENU_BEGIN in text:
        return False
    if not re.search(r"^  menu:", text, re.M):
        text = _read(base)
    return bool(re.search(r"""^[^#\n]*\bcommand:\s*["']?lexicon_tool\b""", text, re.M))


def api_menu_status(a):
    custom, _ = _menu_files()
    builtin = _menu_builtin()
    has = builtin or (os.path.isfile(custom) and MENU_BEGIN in _read(custom))
    return {"installed": has, "builtin": builtin, "custom": custom, "shortcut": SHORTCUT, "shortcut_ok": os.path.isfile(SHORTCUT)}


def _make_shortcut():
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:LT_LNK);"
          "$s.TargetPath=$env:LT_PYW;$s.Arguments='\"'+$env:LT_APP+'\"';"
          "$s.WorkingDirectory=$env:LT_DIR;$s.Description='Rime 詞庫工具';$s.Save()")
    env = dict(os.environ, LT_LNK=SHORTCUT, LT_PYW=_pythonw(), LT_APP=os.path.join(HERE, "app.py"), LT_DIR=HERE)
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env, check=True,
                   capture_output=True, creationflags=0x08000000)
    if not os.path.isfile(SHORTCUT):
        raise RuntimeError("捷徑沒有建立成功：%s" % SHORTCUT)


def api_menu_install(a):
    with LOCK:
        if _menu_builtin():
            raise RuntimeError("選單裡已經內建「詞庫工具」，不用再加")
        custom, base = _menu_files()
        if BUNDLED:     # PIME 內附的版本自己會開，不用捷徑
            target = 'command: "lexicon_tool"'
        else:
            _make_shortcut()
            target = "uri: '%s'" % SHORTCUT.replace("'", "''")
        item = ["    " + MENU_BEGIN, '    - text: "詞庫工具(&T)"', "      " + target, "    " + MENU_END]
        text = _read(custom) if os.path.isfile(custom) else ""
        if MENU_BEGIN in text:
            text = _strip_menu(text)
        bk = None
        if text:
            bk = os.path.join(BACKUP_DIR, "PIME.custom.yaml-%s" % stamp())
            with open(bk, "w", encoding="utf-8") as f:
                f.write(text)
        lines = text.splitlines()
        if not any(re.match(r"^patch:\s*(#.*)?$", l) for l in lines):
            lines += ["# 由詞庫工具建立", "patch:"]
        pi = next(i for i, l in enumerate(lines) if re.match(r"^patch:\s*(#.*)?$", l))
        mi = next((i for i, l in enumerate(lines) if i > pi and re.match(r"^  menu:\s*(#.*)?$", l)), None)
        if mi is None:
            if any(re.match(r'^  "?menu/', l) for l in lines):
                raise RuntimeError("PIME.custom.yaml 用了 menu/... 的寫法，工具不會自動改，請手動加入選單項目")
            block = ["  " + l if l.strip() else l for l in _menu_block(_read(base))]
            if not block:
                raise RuntimeError("讀不到 PIME.yaml 的 menu")
            # 插在 patch: 區塊最後
            end = pi + 1
            while end < len(lines) and (not lines[end] or lines[end][0].isspace() or lines[end].startswith("#")):
                end += 1
            lines[end:end] = ["  menu:"] + block
            mi = end
        # menu 清單範圍
        end = mi + 1
        while end < len(lines) and (not lines[end].strip() or lines[end].startswith("   ") or lines[end].startswith("  -") or lines[end].lstrip().startswith("#")):
            end += 1
        while end > mi + 1 and not lines[end - 1].strip():
            end -= 1
        body = lines[mi + 1:end]
        ind = next((len(l) - len(l.lstrip()) for l in body if l.lstrip().startswith("- ")), 4)
        item = [" " * ind + x.lstrip() if x.lstrip() != target else " " * (ind + 2) + x.lstrip() for x in item]
        # 放在最後一個分隔線（- text: ""）前面；沒有就放最後
        seps = [mi + 1 + i for i, l in enumerate(body) if re.match(r'^\s*- text: ""\s*$', l) and len(l) - len(l.lstrip()) == ind]
        at = seps[-1] if len(seps) >= 2 else end
        lines[at:at] = item
        with open(custom, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        return {"custom": custom, "backup": bk, "shortcut": SHORTCUT}


def _strip_menu(text):
    out, skip = [], False
    for l in text.splitlines():
        if MENU_BEGIN in l:
            skip = True
            continue
        if skip and MENU_END in l:
            skip = False
            continue
        if not skip:
            out.append(l)
    return "\n".join(out) + "\n"


def api_menu_remove(a):
    with LOCK:
        custom, _ = _menu_files()
        if not os.path.isfile(custom) or MENU_BEGIN not in _read(custom):
            return {"removed": False}
        text = _read(custom)
        bk = os.path.join(BACKUP_DIR, "PIME.custom.yaml-%s" % stamp())
        with open(bk, "w", encoding="utf-8") as f:
            f.write(text)
        with open(custom, "w", encoding="utf-8") as f:
            f.write(_strip_menu(text))
        try:
            os.remove(SHORTCUT)
        except OSError:
            pass
        return {"removed": True, "backup": bk}


API.update(menu_status=api_menu_status, menu_install=api_menu_install, menu_remove=api_menu_remove)


# ---------- 網頁伺服器（tornado） ----------
TOKEN = os.environ.get("LEXICON_TOKEN") or uuid.uuid4().hex
COOKIE = "lexicon_tool_token"
IDLE = int(os.environ.get("LEXICON_IDLE", "120"))   # 秒；網頁開著時每 20 秒會 keep_alive
LAUNCH = os.path.join(DATA_DIR, "launch.html")
STATE = {"last": time.time(), "busy": 0, "port": 0}
LOG = os.path.join(DATA_DIR, "lexicon-tool.log")


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


class Base(tornado.web.RequestHandler):
    def prepare(self):
        port = STATE["port"]
        if self.request.host not in ("127.0.0.1:%d" % port, "localhost:%d" % port):
            raise tornado.web.HTTPError(403)          # 防 DNS rebinding
        origin = self.request.headers.get("Origin")
        if getattr(self, "check_origin", True) and self.request.method != "GET" and origin and origin not in ("http://127.0.0.1:%d" % port, "http://localhost:%d" % port):
            raise tornado.web.HTTPError(403)          # 防跨站送出

    def authed(self):
        c = self.get_cookie(COOKIE) or ""
        return hmac.compare_digest(c.encode(), TOKEN.encode())

    def set_default_headers(self):
        self.set_header("Cache-Control", "no-store")
        self.set_header("X-Frame-Options", "DENY")


class Login(Base):
    check_origin = False     # 登入頁是本機檔案（Origin: null），靠密鑰驗證

    def post(self):
        if not hmac.compare_digest((self.get_body_argument("token", "") or "").encode(), TOKEN.encode()):
            raise tornado.web.HTTPError(403)
        self.set_cookie(COOKIE, TOKEN, httponly=True, samesite="Strict")
        STATE["last"] = time.time()
        try:
            os.remove(LAUNCH)
        except OSError:
            pass
        # 不用 302：從本機檔案轉過來的導向算跨站，SameSite=Strict 的 cookie 不會帶；改由本頁自己跳
        self.set_header("Content-Type", "text/html; charset=utf-8")
        self.finish('<!DOCTYPE html><meta charset="utf-8"><script>location.replace("/")</script>')


class Page(Base):
    def get(self):
        if not self.authed():
            self.set_status(403)
            self.set_header("Content-Type", "text/html; charset=utf-8")
            return self.finish("<meta charset=utf-8><p style='font:16px sans-serif;margin:40px'>"
                               "請從輸入法選單的「詞庫工具」或「啟動詞庫工具.cmd」重新開啟。</p>")
        STATE["last"] = time.time()
        self.set_header("Content-Type", "text/html; charset=utf-8")
        with open(os.path.join(HERE, "index.html"), "rb") as f:
            self.finish(f.read())


class Api(Base):
    async def post(self, op):
        self.set_header("Content-Type", "application/json; charset=utf-8")
        if not self.authed() or self.request.headers.get("X-Lexicon") != "1":
            self.set_status(403)
            return self.finish(json.dumps({"ok": False, "error": "登入已失效，請重新開啟詞庫工具"}, ensure_ascii=False))
        STATE["last"] = time.time()
        if op == "keep_alive":
            return self.finish('{"ok": true, "result": true}')
        if op not in API:
            raise tornado.web.HTTPError(404)
        args = json.loads(self.request.body.decode("utf-8") or "{}") if self.request.body else {}
        STATE["busy"] += 1
        try:
            res = await tornado.ioloop.IOLoop.current().run_in_executor(None, API[op], args)
            out = {"ok": True, "result": res}
        except SyncError as e:
            log("%s 同步失敗：%s" % (op, e))
            out = {"ok": False, "error": str(e)}
        except FileNotFoundError as e:
            out = {"ok": False, "error": "找不到檔案：%s" % e}
        except Exception as e:
            log("%s 失敗：%s" % (op, traceback.format_exc()))
            out = {"ok": False, "error": str(e), "trace": traceback.format_exc()}
        finally:
            STATE["busy"] -= 1
            STATE["last"] = time.time()
        self.finish(json.dumps(out, ensure_ascii=False))


def _launch_page(url):
    with open(LAUNCH, "w", encoding="utf-8") as f:
        f.write('<!DOCTYPE html><meta charset="utf-8"><title>Rime 詞庫工具</title>'
                '<form method="post" action="%slogin"><input type="hidden" name="token" value="%s"></form>'
                '<script>document.forms[0].submit()</script>' % (url, TOKEN))
    return LAUNCH


async def main_async():
    app = tornado.web.Application([(r"/login", Login), (r"/", Page), (r"/index.html", Page), (r"/api/(\w+)", Api)])
    port = int(os.environ.get("LEXICON_PORT", "0"))
    if port:
        server = app.listen(port, address="127.0.0.1")
    else:
        import random
        for _ in range(50):
            port = random.randint(20000, 60000)
            try:
                server = app.listen(port, address="127.0.0.1")
                break
            except OSError:
                continue
        else:
            raise RuntimeError("找不到可用的埠")
    STATE["port"] = port
    url = "http://127.0.0.1:%d/" % port
    print("Rime 詞庫工具：", url, flush=True) if sys.stdout else None
    log("啟動 %s（pid %d）" % (url, os.getpid()))
    try:
        rime_sync.RimeSync(dirs()[0], DATA_DIR, log=log).recover()        # 上次做到一半當掉的話，先把使用者的同步設定還原
    except Exception:
        log("補還原失敗：" + traceback.format_exc())
    page = _launch_page(url)
    if not os.environ.get("LEXICON_NO_BROWSER"):
        os.startfile(page)
    stop = asyncio.Event()

    def check():
        if STATE["busy"] == 0 and time.time() - STATE["last"] > IDLE:
            stop.set()
    tornado.ioloop.PeriodicCallback(check, 5000).start()
    await stop.wait()
    server.stop()
    log("閒置 %d 秒，結束" % IDLE)


def main():
    try:
        asyncio.run(main_async())
    except Exception:
        log("錯誤：" + traceback.format_exc())
        raise
    finally:
        try:
            os.remove(LAUNCH)
        except OSError:
            pass


if __name__ == "__main__":
    main()
