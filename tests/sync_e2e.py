# 端到端測試：沙盒 PIMELauncher → PIME 後端 → Rime，詞庫工具從外面連進去讀寫造詞紀錄。
# 用法：python sync_e2e.py <沙盒 PIME 資料夾> <測試管道名稱> <已部署過的使用者資料夾範本> <輸出資料夾>
#   沙盒 PIME 資料夾：PIMELauncher.exe、backends.json、python\；PIMELauncher.exe 是副本，
#   內含的管道名稱 \PIME\Launcher 換成同長度的測試名稱（例如 \PIME\Lab17ab!），才不會碰到正式的 PIME。
import json, os, re, shutil, subprocess, sys, time, urllib.request

TOOL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, TOOL)
import rime_sync

LAB, PIPE_TAIL, TEMPLATE, OUT = [a for a in sys.argv[1:5]]
PIPE = "\\\\.\\pipe\\%s\\PIME\\%s" % (os.environ["USERNAME"], PIPE_TAIL)
assert PIPE_TAIL != "Launcher", "不可以用正式的管道名稱"
os.environ["LEXICON_PIPE"] = PIPE
PY = os.path.join(LAB, "python", "python3", "python.exe")
TOKEN = "t" * 32
FAILS = []


def check(name, ok, info=""):
    print(("  通過  " if ok else "  失敗  ") + name + ("　" + str(info) if info != "" else ""), flush=True)
    if not ok:
        FAILS.append(name)


class Lab:
    def __init__(self, name, sync_dir, encoding="utf-8"):
        self.base = os.path.join(OUT, name)
        self.rime = os.path.join(self.base, "appdata", "PIME", "Rime")
        shutil.copytree(TEMPLATE, self.rime)
        self.data = os.path.join(self.base, "data")
        self.own = os.path.join(self.base, sync_dir) if sync_dir else None
        self.yaml = os.path.join(self.rime, "installation.yaml")
        lines = [l for l in open(self.yaml, "rb").read().splitlines() if not l.startswith(b"sync_dir:")]
        self.line = None
        if self.own:
            os.makedirs(self.own)
            self.line = ("sync_dir: '%s'" % self.own).encode(encoding)
            lines.append(self.line)
        open(self.yaml, "wb").write(b"\n".join(lines) + b"\n")
        self.env = dict(os.environ, APPDATA=os.path.join(self.base, "appdata"), LOCALAPPDATA=os.path.join(self.base, "local"),
                        LEXICON_DATA_DIR=self.data, LEXICON_USER_DIR=self.rime, LEXICON_NO_BROWSER="1", LEXICON_TOKEN=TOKEN,
                        LEXICON_SHARED_DIR=os.path.join(LAB, "python", "input_methods", "rime", "data"),
                        PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        self.pime = self.app = None
        self.start_pime()
        self.start_app()

    def start_pime(self):
        self.pime = subprocess.Popen([os.path.join(LAB, "PIMELauncher.exe"), "/worker", "/log-file", os.path.join(self.base, "launcher.log")],
                                     env=self.env, cwd=LAB)
        for _ in range(100):
            if rime_sync.pime_running():
                return
            time.sleep(0.1)
        raise RuntimeError("沙盒 PIMELauncher 沒起來")

    def start_app(self):
        self.app = subprocess.Popen([PY, os.path.join(TOOL, "app.py")], env=self.env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        self.url = re.search(r"http://127.0.0.1:\d+/", self.app.stdout.readline()).group(0)

    def api(self, op, **a):
        q = urllib.request.Request(self.url + "api/" + op, data=json.dumps(a).encode(),
                                   headers={"Cookie": "lexicon_tool_token=" + TOKEN, "X-Lexicon": "1"})
        j = json.load(urllib.request.urlopen(q, timeout=400))
        if not j["ok"]:
            raise RuntimeError(j["error"])
        return j["result"]

    def yaml_restored(self):
        cur = [l for l in open(self.yaml, "rb").read().splitlines() if l.startswith(b"sync_dir:")]
        norm = lambda b: b.replace(b"\\\\", b"\\").replace(b'"', b"'")
        return [norm(l) for l in cur] == ([norm(self.line)] if self.line else [])

    def clean(self):
        left = [f for f in os.listdir(self.data) if f.startswith("sync-")]
        return not left and (not self.own or not os.listdir(self.own))

    def close(self):
        for p in (self.app, self.pime):
            if p and p.poll() is None:
                p.kill()
                p.wait()


class Typist:
    """另一個程式在打字。"""

    def __init__(self, schema=None):
        self.c = rime_sync.PimeClient()
        self.c.call("init", id=rime_sync.RIME_GUID, isWindows8Above=True, isMetroApp=False, isUiLess=False, isConsole=False)
        self.c.call("onActivate", isKeyboardOpen=True)
        self.schemas = {}

        def walk(m):
            for i in m or []:
                if 200 <= i.get("id", 0) < 300:
                    self.schemas[i.get("text")] = i["id"]
                walk(i.get("submenu"))
        walk(self.c.call("onMenu", id="settings").get("return"))
        if schema:
            self.c.call("onCommand", id=self.schemas[schema], type=0)

    def key(self, code, ch):
        ev = dict(charCode=ch, keyCode=code, repeatCount=1, scanCode=0, isExtended=False, keyStates=[0] * 256)
        r = self.c.call("filterKeyDown", **ev)
        if r.get("return"):
            r = self.c.call("onKeyDown", **ev)
        self.c.call("filterKeyUp", **ev)
        return r

    def look(self, keys):
        r = {}
        for ch in keys:
            r = self.key(ord(ch.upper()), ord(ch))
        self.key(27, 27)
        return [re.split(r"[ 　]", x)[0] for x in r.get("candidateList") or []]


CJ = "changjei35q"


def odd_word(L):
    """兩個冷僻字組成的詞：每個字的碼都和別的常用字撞碼，沒匯入過 Rime 就組不出來。"""
    import lexicon_core as lc
    d = lc.Dictionary(CJ, L.rime, L.env["LEXICON_SHARED_DIR"])
    by = {}
    for ch, es in d.chars.items():
        for e in es:
            by.setdefault(e[0], []).append((e[2], ch))
    d5 = lc.Dictionary("cangjie5", L.rime, L.env["LEXICON_SHARED_DIR"])
    pick = []
    for code, v in by.items():
        ch = max(v)[1]
        if len(v) >= 3 and len(code) >= 3 and code.isalpha() and "\u4e00" <= ch <= "\u9fff" and len(d.chars[ch]) == 1 and ch in d5.chars:
            pick.append(ch)
    return pick[len(pick) // 3] + pick[len(pick) // 2]


def scenario(name, sync_dir, encoding="utf-8", typing=True):
    print("== " + name, flush=True)
    L = Lab(name, sync_dir, encoding)
    try:
        st = L.api("status")
        check("工具連得到 PIME", st["running"], "librime %s" % st["rime_version"])
        _, fixed = rime_sync.pime_fixed(L.env["LEXICON_SHARED_DIR"])
        check("同步路徑檢查", bool(st["sync_bad"]) == (not fixed and bool(L.own) and not L.own.isascii()), "PIME %s修正 #1068" % ("已" if fixed else "還沒"))
        if st["sync_bad"]:
            check("印出完整路徑", st["sync_bad"]["path"] == L.own, st["sync_bad"]["path"])
            try:
                L.api("export", schema=CJ)
                check("處理好之前不動造詞紀錄", False)
            except RuntimeError as e:
                check("處理好之前不動造詞紀錄", L.own in str(e) and L.yaml_restored() and L.clean())
            return L, None
        names = {s["id"]: s["name"] for s in L.api("schemas")}
        W = odd_word(L)
        wl = os.path.join(L.base, "詞表.txt")
        open(wl, "w", encoding="utf-8").write(W + "\t10\n鯨魚海豹\t5\n")
        p = L.api("preview", schema=CJ, wordlist=wl, cap=10)
        code = next(x[1] for x in p["sample"] if x[0] == W).replace(" ", "")
        T = Typist(names[CJ]) if typing else None
        if T:
            check("匯入前打不出來", W not in T.look(code))
        t = time.time()
        r = L.api("import_words", schema=CJ, wordlist=wl, cap=10)
        check("匯入", r["imported"] == 2, "%.1f 秒，共 %d 筆" % (time.time() - t, r["after"]))
        if T:
            check("匯入後打得出來（已開著的程式、沒重開 PIME）", W in T.look(code), code)
        check("sync_dir 已還原、使用者同步資料夾沒被動、沒留暫存", L.yaml_restored() and L.clean())

        for sid in ("cangjie5", "bopomofo_tw", "bopomofo"):
            if sid in names and sid != CJ:
                s = next(x for x in L.api("schemas") if x["id"] == sid)
                if s["ok"]:
                    new = not os.path.isdir(os.path.join(L.rime, s["userdb"] + ".userdb"))
                    r = L.api("import_words", schema=sid, wordlist=wl, cap=10)
                    check("匯入到%s方案 %s" % ("沒用過的" if new else "用過的", sid), r["after"] >= 2, "共 %d 筆" % r["after"])
        if T and "cangjie5" in names:
            T5 = Typist(names["cangjie5"])
            c5 = next(x[1] for x in L.api("preview", schema="cangjie5", wordlist=wl)["sample"] if x[0] == W)
            check("倉頡五代打得出來", W in T5.look(c5), c5)
            # 不照編碼規則：每個字的完整碼接起來
            f5 = next(x[1] for x in L.api("preview", schema="cangjie5", wordlist=wl, by_rule=False)["sample"] if x[0] == W)
            before = T5.look(f5)
            L.api("import_words", schema="cangjie5", wordlist=wl, cap=10, by_rule=False)
            T5.look("a")
            T5.c.call("onCommand", id=T5.schemas[names["cangjie5"]], type=0)
            check("倉頡五代用字碼打得出來", f5 != c5 and W not in before[:1] and T5.look(f5)[:1] == [W], f5)
            check("縮碼不受影響", W in T5.look(c5), c5)
            T5.c.close()
            T.look("a")     # 同步會讓所有視窗的工作階段重開，先打一個字讓它重建，再切回來
            T.c.call("onCommand", id=T.schemas[names[CJ]], type=0)

        ex = L.api("export", schema=CJ)
        r = L.api("clear", schema=CJ)
        check("清除詞組", r["removed"] >= 2, "清 %d 筆、留單字 %d 筆" % (r["removed"], r["kept"]))
        if T:
            check("清除後打不出來", W not in T.look(code))
        bk = r["backup"]["path"]
        L.api("restore", schema=CJ, path=bk)
        n = L.api("export", schema=CJ)["entries"]
        check("從備份還原，筆數相同", n == ex["entries"], "%d / %d" % (n, ex["entries"]))
        if T:
            check("還原後打得出來", W in T.look(code))
        L.api("clear", schema=CJ, clear_chars=True)
        check("完全重置", L.api("clear", schema=CJ, clear_chars=True)["removed"] == 0)
        r = L.api("import_file", schema=CJ, path=ex["path"])
        check("合併匯入匯出檔", r["entries"] == ex["entries"], r["entries"])
        wl2 = os.path.join(L.base, "詞表二.txt")
        open(wl2, "w", encoding="utf-8").write("大象犀牛\t3\n")
        L.api("import_words", schema=CJ, wordlist=wl2, cap=10, clear=True)
        rows = [l.split("\t")[0] for l in open(L.api("export", schema=CJ)["path"], encoding="utf-8") if not l.startswith("#")]
        check("先清除再匯入", [w for w in rows if len(w) > 1] == ["大象犀牛"], [w for w in rows if len(w) > 1][:5])
        check("sync_dir 已還原、使用者同步資料夾沒被動、沒留暫存", L.yaml_restored() and L.clean())
        if T:
            T.c.close()
        return L, names
    except Exception as e:
        check("流程沒有中斷", False, e)
        return L, None


def big_wordlist(L, n=88742):
    """隨機產生大詞表：用方案詞典裡的常用字兩兩相配，只拿來測速度。"""
    import random
    import lexicon_core as lc
    d = lc.Dictionary(CJ, L.rime, L.env["LEXICON_SHARED_DIR"])
    chars = [c for c in d.chars if "\u4e00" <= c <= "\u9fff"][:5000]
    rnd, words = random.Random(1), set()
    while len(words) < n:
        words.add(rnd.choice(chars) + rnd.choice(chars))
    path = os.path.join(L.base, "大詞表.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.writelines("%s\t%d\n" % (w, rnd.randint(1, 10)) for w in sorted(words))
    return path


def big_and_crash(L, names):
    big = big_wordlist(L)
    if big:
        T = Typist(names[CJ])
        T.look("a")
        import threading
        box = {}
        th = threading.Thread(target=lambda: box.update(r=L.api("import_words", schema=CJ, wordlist=big, cap=10)))
        t = time.time()
        th.start()
        worst = blank = 0
        last = None
        while th.is_alive():
            a = time.time()
            c = T.look("dwddd")
            worst = max(worst, time.time() - a)
            if not c:
                blank += time.time() - a
            time.sleep(0.05)
        check("匯入 88,742 詞，同時另一個程式一直打字", "r" in box, "%.1f 秒；沒候選字的時間共 %.1f 秒；打 5 鍵最慢 %.2f 秒；共 %s 筆" %
              (time.time() - t, blank, worst, box.get("r", {}).get("after")))
        T.c.close()

    # 匯出到一半把工具砍掉 → 重開要自己補還原
    journal = os.path.join(L.data, "sync-restore.json")
    import threading
    def bg():
        try: L.api("export", schema=CJ)
        except Exception: pass
    th = threading.Thread(target=bg)
    th.start()
    for _ in range(4000):
        if os.path.isfile(journal) and not L.yaml_restored():
            break
        time.sleep(0.002)
    L.app.kill()
    L.app.wait()
    th.join()
    broken = not L.yaml_restored()
    time.sleep(5)
    L.start_app()
    L.api("status")
    check("做到一半被強制結束，重開後自動還原", broken and L.yaml_restored() and L.clean(), "砍掉當下設定確實還沒還原" if broken else "沒砍到中途")
    check("還原後還能正常匯出", L.api("export", schema=CJ)["entries"] > 0)

    L.pime.kill()
    L.pime.wait()
    time.sleep(1)
    t = time.time()
    try:
        L.api("export", schema=CJ)
        check("PIME 沒開時會說明", False)
    except RuntimeError as e:
        check("PIME 沒開時會說明，設定也有還原", "PIME" in str(e) and L.yaml_restored() and L.clean(), "%.1f 秒：%s" % (time.time() - t, e))


def main():
    old = "1.2.9" in open(os.path.join(TEMPLATE, "installation.yaml"), encoding="utf-8").read()
    L, names = scenario("none", None)
    if names:
        big_and_crash(L, names)
    L.close()
    L, _ = scenario("dropbox", "dropbox")
    L.close()
    # 中文同步資料夾：PIME 本身就打不出字（EasyIME/PIME#1068），只測工具
    L, _ = scenario("zh", "同步夾", "cp950" if old else "utf-8", typing=False)
    L.close()
    print("\n結果：%s" % ("全部通過" if not FAILS else "失敗 %d 項：%s" % (len(FAILS), "、".join(FAILS))))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
