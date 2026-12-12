# 用 Rime 內建的「同步」讀寫造詞紀錄，PIME 開著就能做，不必在 PIME 裡裝任何東西。
#
# 造詞紀錄（LevelDB）被 PIME 鎖著，外部程式開不了；但 Rime 的同步會把 sync_dir 底下每個
# 「<詞典>.userdb.txt」合併進造詞紀錄，再把完整內容匯出一份。所以一次讀寫是：
#   1. 把 installation.yaml 的 sync_dir 暫時換成工具自己的暫存資料夾
#   2. 放進要合併的 <詞典>.userdb.txt
#   3. 用一般程式連 PIME 的方式送「同步」指令（等於在輸入法選單按「同步」）
#   4. 等 Rime 匯出，讀回來確認內容真的進去了
#   5. 還原 sync_dir、刪掉暫存資料夾
# Rime 每次同步都會重讀 installation.yaml，所以不用重開 PIME，使用者自己的同步資料夾也不會被動到。
# 換之前先寫一份還原紀錄；中途當掉，下次啟動時 recover() 會補還原。
#
# Rime 的合併規則（librime user_db.cc UserDbMerger::Put）：次數取「絕對值大的」，不相加；
# 負數代表已刪除。所以刪除要寫 -(原次數+1)，加回刪過的詞也要比墓碑大。
import base64
import ctypes
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid

RIME_GUID = "{9C2D6C68-9EA6-4CFB-A769-7E619DB7F267}"   # 中州韻輸入法
ID_SYNC = 11                                            # PIME rime 模組的「同步」指令
OUR_ID = "lexicon-tool"                                 # 我們在同步資料夾裡的「電腦名稱」
ERROR_FILE_NOT_FOUND, ERROR_SEM_TIMEOUT, ERROR_PIPE_BUSY = 2, 121, 231


class SyncError(Exception):
    pass


# ---------- 連 PIME（跟一般程式一樣經 PIMELauncher） ----------
def pipe_name():
    if os.environ.get("LEXICON_PIPE"):      # 測試用
        return os.environ["LEXICON_PIPE"]
    buf = ctypes.create_unicode_buffer(257)
    n = ctypes.c_ulong(257)
    if not ctypes.windll.advapi32.GetUserNameW(buf, ctypes.byref(n)):
        raise SyncError("讀不到 Windows 使用者名稱")
    return "\\\\.\\pipe\\%s\\PIME\\Launcher" % buf.value


def pime_running():
    import _winapi
    try:
        _winapi.WaitNamedPipe(pipe_name(), 200)
        return True
    except OSError as e:
        return e.winerror in (ERROR_SEM_TIMEOUT, ERROR_PIPE_BUSY)


class PimeClient:
    """PIMELauncher 的客戶端：一行一個 JSON，一問一答。"""

    def __init__(self, timeout=20):
        import _winapi
        import msvcrt
        name = pipe_name()
        try:
            _winapi.WaitNamedPipe(name, 3000)
            # SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION：對方只能知道我是誰，不能冒用我的身分
            h = _winapi.CreateFile(name, _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 0, 0,
                                   _winapi.OPEN_EXISTING, 0x00100000 | 0x00010000, 0)
        except OSError as e:
            if e.winerror == ERROR_FILE_NOT_FOUND:
                raise SyncError("PIME 沒有在執行，請先切到 PIME 的中州韻輸入法打一個字")
            raise SyncError("連不上 PIME：%s" % e)
        self._f = os.fdopen(msvcrt.open_osfhandle(h, os.O_BINARY | os.O_RDWR), "r+b", buffering=0)
        self._buf = b""
        self._seq = 0
        self.timeout = timeout

    def _exchange(self, line, seq):
        self._f.write(line)
        while True:
            while b"\n" in self._buf:
                one, self._buf = self._buf.split(b"\n", 1)
                r = json.loads(one.decode("utf-8", "replace"))
                if r.get("seqNum") == seq:
                    return r
            data = self._f.read(65536)
            if not data:
                raise SyncError("PIME 中斷了連線")
            self._buf += data

    def call(self, method, **args):
        self._seq += 1
        seq = self._seq
        line = (json.dumps(dict(args, method=method, seqNum=seq)) + "\n").encode("utf-8")
        box = {}

        def work():
            try:
                box["r"] = self._exchange(line, seq)
            except Exception as e:
                box["e"] = e
        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(self.timeout)
        if t.is_alive():
            raise SyncError("PIME 沒有回應（%s）" % method)
        if "e" in box:
            e = box["e"]
            raise e if isinstance(e, SyncError) else SyncError("和 PIME 通訊失敗：%s" % e)
        return box["r"]

    def close(self):
        try:
            self.timeout = 3
            self.call("close")
        except Exception:
            pass
        try:
            self._f.close()
        except OSError:
            pass


def trigger_sync():
    """等同使用者在輸入法選單按「同步」。"""
    c = PimeClient()
    try:
        r = c.call("init", id=RIME_GUID, isWindows8Above=True, isMetroApp=False, isUiLess=False, isConsole=False)
        if not r.get("success"):
            raise SyncError("PIME 裡沒有中州韻輸入法，或它啟動失敗")
        # 不送 onActivate：同步不需要輸入工作階段；而且同步資料夾含中文時它會出錯（EasyIME/PIME#1068）
        r = c.call("onCommand", id=ID_SYNC, type=0)
        if r.get("success") is False:
            raise SyncError("PIME 沒有接受同步指令")
    finally:
        c.close()


# ---------- 造詞檔 ----------
def write_snapshot(path, db_name, rows):
    """rows：[(詞, 碼, 次數)]，寫成 Rime 同步用的格式。同一組詞＋碼只留絕對值最大的。"""
    best = {}
    for w, c, n in rows:
        k = (c.strip(" "), w)
        if k not in best or abs(n) > abs(best[k]):
            best[k] = n
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# Rime user dictionary\n#@/db_name\t%s\n#@/db_type\tuserdb\n#@/rime_version\t1.2.9\n"
                "#@/tick\t1\n#@/user_id\t%s\n" % (db_name, OUR_ID))
        for (c, w), n in best.items():
            f.write("%s \t%s\tc=%d d=%d t=1\n" % (c, w, n, max(n, 0)))
    return len(best)


def read_snapshot(path):
    """讀 Rime 匯出的同步檔：{(詞, 碼): 次數}；次數 < 0 是刪過的詞。"""
    out = {}
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            if line.startswith("#"):
                continue
            p = line.rstrip("\r\n").split("\t")
            if len(p) < 3:
                continue
            m = re.search(r"(?:^| )c=(-?\d+)", p[2])
            if m:
                out[(p[1], p[0].rstrip(" "))] = int(m.group(1))
    return out


# ---------- installation.yaml（用位元組處理：舊版 librime 的檔可能是 Big5） ----------
def _split_sync_dir(raw):
    keep, old = [], None
    for l in raw.splitlines():
        if l.startswith(b"sync_dir:"):
            old = l
        else:
            keep.append(l)
    return keep, old


def _set_sync_dir(yaml_path, line):
    with open(yaml_path, "rb") as f:
        keep, _ = _split_sync_dir(f.read())
    if line:
        keep.append(line)
    tmp = yaml_path + ".lexicon-tmp"
    with open(tmp, "wb") as f:
        f.write(b"\n".join(keep) + b"\n")
        f.flush()
        os.fsync(f.fileno())
    for i in range(50):                 # Rime 正在讀寫時會被擋一下
        try:
            os.replace(tmp, yaml_path)
            return
        except PermissionError:
            time.sleep(0.1)
    raise SyncError("改不了 %s（被其他程式鎖住）" % yaml_path)


# ---------- EasyIME/PIME#1068：同步資料夾的路徑含中文時，PIME 的中州韻會打不出字 ----------
ISSUE_1068 = "https://github.com/EasyIME/PIME/issues/1068"


def sync_dir_of(user_dir):
    """Rime 實際使用的同步資料夾：(完整路徑, 是不是使用者自己設定的)。沒設定時是使用者資料夾底下的 sync。"""
    try:
        with open(os.path.join(user_dir, "installation.yaml"), "rb") as f:
            _, line = _split_sync_dir(f.read())
    except OSError:
        line = None
    v = line[len(b"sync_dir:"):].strip() if line else b""
    if not v:
        return os.path.join(user_dir, "sync"), False
    try:
        s = v.decode("utf-8")
    except UnicodeDecodeError:
        s = v.decode("mbcs", "replace")         # 舊版 librime 存成系統字碼頁（Big5）
    if s[0] in "'\"":
        q, s = s[0], s[1:].split(s[0])[0] if s[0] == "'" else s[1:].rsplit('"', 1)[0]
        if q == '"':
            s = s.replace("\\\\", "\\")
    else:
        s = s.split(" #")[0].strip()
    return os.path.normpath(s), True


def pime_fixed(shared_dir):
    """安裝的 PIME 修正了沒：看 librime.py 裡還有沒有用 ENC 解碼 get_sync_dir() 的寫法。讀不到檔案時回傳 None。"""
    p = os.path.normpath(os.path.join(shared_dir, "..", "librime.py"))
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return p, not re.search(r"get_sync_dir\(\)\s*\.\s*decode\(\s*(ENC\b|\)|[\"']utf-?8)", f.read(), re.I)
    except OSError:
        return p, None


def _old_rime(yaml, librime_py):
    """librime 1.10 以前把路徑當系統字碼頁讀，PIME 卻傳 UTF-8。沒有版本紀錄（Rime 根本沒啟動成功）也算。"""
    try:
        with open(yaml, "rb") as f:
            m = re.search(rb"^rime_version:\s*['\"]?(\d+)\.(\d+)", f.read(), re.M)
        if m and (int(m.group(1)), int(m.group(2))) >= (1, 10):
            return False
    except OSError:
        pass
    try:
        with open(librime_py, encoding="utf-8", errors="replace") as f:
            return "userdir.encode(ENC)" in f.read()
    except OSError:
        return False


def check_sync_path(user_dir, shared_dir):
    """沒事回傳 None；會碰到 #1068 時回傳說明（完整路徑、原因、怎麼處理）。"""
    py, fixed = pime_fixed(shared_dir)
    yaml = os.path.join(user_dir, "installation.yaml")
    if not user_dir.isascii() and _old_rime(yaml, py):
        return {"path": user_dir, "custom": False, "yaml": yaml, "librime_py": py, "issue": "",
                "title": "使用者資料夾的路徑含有中文",
                "reason": "PIME 內附的舊版 Rime（1.2.9）讀不到中文路徑的使用者資料夾，中州韻完全不能用。這個位置跟著 Windows 使用者名稱走，搬移同步資料夾沒有用。",
                "todo": ["改用英文名稱的 Windows 帳號安裝和使用 PIME，或等 PIME 換上新版 Rime。"]}
    if fixed:
        return None
    path, custom = sync_dir_of(user_dir)
    if path.isascii():
        return None
    if custom:
        todo = ["把這個資料夾搬到純英文的路徑，例如 D:\\RimeSync（連上層資料夾的名稱都不能有中文）。",
                "用記事本開啟 %s，把 sync_dir 那一行改成：sync_dir: 'D:\\RimeSync'" % yaml]
    else:
        todo = ["這是 Rime 預設的位置，路徑裡有中文（通常是 Windows 使用者名稱），沒辦法直接搬走，要另外指定一個。先建立純英文路徑的資料夾，例如 D:\\RimeSync。",
                "用記事本開啟 %s，在最後加一行：sync_dir: 'D:\\RimeSync'" % yaml]
    return {"path": path, "custom": custom, "yaml": yaml, "librime_py": py, "issue": ISSUE_1068,
            "title": "同步資料夾的路徑含有中文",
            "reason": "安裝的 PIME 還沒有修正一個問題：同步資料夾的路徑含有中文時，中州韻會打不出字，就算沒用過「同步」也一樣。",
            "todo": todo + ["重新啟動 PIME（登出再登入 Windows），切到中州韻輸入法打一個字。", "重新執行詞庫工具。"]}


def _closed_by_writer(path):
    """用不共享的方式開得起來，代表 Rime 已經寫完關檔。"""
    import _winapi
    try:
        h = _winapi.CreateFile(path, _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
    except OSError:
        return False
    _winapi.CloseHandle(h)
    return True


class RimeSync:
    def __init__(self, user_dir, data_dir, log=None, timeout=180):
        self.user_dir = user_dir
        self.data_dir = data_dir
        self.yaml = os.path.join(user_dir, "installation.yaml")
        self.journal = os.path.join(data_dir, "sync-restore.json")
        self.log = log or (lambda m: None)
        self.timeout = timeout

    # ----- 還原 -----
    def recover(self):
        """上次做到一半當掉的話，把使用者的同步設定還原。回傳有沒有做事。"""
        if not os.path.isfile(self.journal):
            return False
        with open(self.journal, encoding="utf-8") as f:
            j = json.load(f)
        self._restore(j)
        self.log("補還原了上次沒做完的同步設定")
        return True

    def _restore(self, j):
        ours = j["ours"].encode("ascii")
        with open(j["yaml"], "rb") as f:
            _, cur = _split_sync_dir(f.read())
        # 只有現在還指著我們的暫存資料夾時才還原，免得蓋掉使用者後來自己改的
        if cur is not None and ours in re.sub(rb"\\\\", rb"\\", cur):
            _set_sync_dir(j["yaml"], base64.b64decode(j["line"]) if j["line"] else None)
        for i in range(30):
            shutil.rmtree(j["tmp"], ignore_errors=True)
            if not os.path.exists(j["tmp"]):
                break
            time.sleep(0.2)
        else:
            self.log("暫存資料夾刪不掉：%s" % j["tmp"])
        os.remove(self.journal)

    # ----- 暫存資料夾：librime 1.2.9 不吃中文路徑，所以一定要純英文 -----
    def _make_tmp(self):
        name = "sync-" + uuid.uuid4().hex[:12]
        p = os.path.join(self.data_dir, name)
        if p.isascii():
            os.makedirs(p)
            return p
        p = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "lexicon-tool-" + name)
        if not p.isascii():
            raise SyncError("找不到純英文路徑的暫存位置")
        os.makedirs(p)
        # 這裡其他使用者看得到，內容有造詞，只留自己能讀
        who = "%s\\%s" % (os.environ.get("USERDOMAIN", "."), os.environ.get("USERNAME", ""))
        r = subprocess.run(["icacls", p, "/inheritance:r", "/grant:r", who + ":(OI)(CI)F"],
                           capture_output=True, creationflags=0x08000000)
        if r.returncode:
            shutil.rmtree(p, ignore_errors=True)
            raise SyncError("設不了暫存資料夾的權限")
        return p

    def has_db(self, db):
        return os.path.isdir(os.path.join(self.user_dir, db + ".userdb"))

    def _own_id(self):
        with open(self.yaml, "rb") as f:
            m = re.search(rb'^installation_id:\s*["\']?([^"\'\r\n]+)', f.read(), re.M)
        if not m:
            raise SyncError("installation.yaml 沒有 installation_id，請先用中州韻輸入法打一次字")
        return m.group(1).strip().decode("ascii", "replace")

    # ----- 主流程 -----
    def run(self, db, rows=None, keep_snapshot=None):
        """合併 rows 進造詞紀錄 db（None＝只讀），回傳合併後的完整內容 {(詞, 碼): 次數}。
        keep_snapshot：把 Rime 匯出的原檔另存一份（備份用）。"""
        self.recover()
        if not os.path.isfile(self.yaml):
            raise SyncError("找不到 %s，請先用中州韻輸入法打一次字" % self.yaml)
        own = self._own_id()
        if own == OUR_ID:
            raise SyncError("installation_id 不能是 %s" % OUR_ID)
        made_db = False
        if not self.has_db(db):
            if rows is None:
                return {}
            os.makedirs(os.path.join(self.user_dir, db + ".userdb"))   # Rime 只同步已存在的造詞紀錄
            made_db = True
        tmp = self._make_tmp()
        with open(self.yaml, "rb") as f:
            _, old = _split_sync_dir(f.read())
        j = {"yaml": self.yaml, "tmp": tmp, "ours": tmp, "line": base64.b64encode(old).decode() if old else ""}
        with open(self.journal, "w", encoding="utf-8") as f:
            json.dump(j, f)
            f.flush()
            os.fsync(f.fileno())
        try:
            if rows is not None:
                d = os.path.join(tmp, OUR_ID)
                os.makedirs(d)
                write_snapshot(os.path.join(d, db + ".userdb.txt"), db, rows)
            _set_sync_dir(self.yaml, b"sync_dir: '" + tmp.encode("ascii") + b"'")
            trigger_sync()
            out = os.path.join(tmp, own, db + ".userdb.txt")
            self._wait(out, os.path.join(tmp, own))
            snap = read_snapshot(out)
            if keep_snapshot:
                shutil.copyfile(out, keep_snapshot)
        except BaseException:
            if made_db:     # 還是空的才刪
                try:
                    os.rmdir(os.path.join(self.user_dir, db + ".userdb"))
                except OSError:
                    pass
            raise
        finally:
            self._restore(j)
        if rows is not None:
            self._verify(snap, rows)
        return snap

    def _wait(self, path, folder):
        """等要的檔寫完，再等其他方案也匯出完（不然刪暫存資料夾時 Rime 還在寫）。"""
        end = time.time() + self.timeout
        while not (os.path.isfile(path) and os.path.getsize(path) and _closed_by_writer(path)):
            if time.time() > end:
                raise SyncError("等不到 Rime 同步完成（%d 秒）。PIME 可能正忙，請稍後再試" % self.timeout)
            time.sleep(0.1)
        want = {f + ".txt" for f in os.listdir(self.user_dir) if f.endswith(".userdb")}
        quiet, last = time.time(), None
        while time.time() < end:
            cur = {f: os.path.getsize(os.path.join(folder, f)) for f in os.listdir(folder) if f.endswith(".userdb.txt")}
            if cur != last:
                last, quiet = cur, time.time()
            done = want <= set(cur) and all(_closed_by_writer(os.path.join(folder, f)) for f in cur)
            if done or time.time() - quiet > 3:     # 壞掉的造詞紀錄永遠不會出現，安靜 3 秒就不等了
                return
            time.sleep(0.1)

    def _verify(self, snap, rows):
        """每一筆要嘛次數夠大，要嘛（刪除時）確實變成已刪除。"""
        bad = []
        for w, c, n in rows:
            got = snap.get((w, c.strip(" ")))
            if got is None or (n > 0 and got < n) or (n < 0 and got >= 0):
                bad.append(w)
        if bad:
            raise SyncError("同步做完了，但有 %d 筆沒有寫進去，例如：%s" % (len(bad), "、".join(bad[:5])))
