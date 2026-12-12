# 詞庫匯入工具的核心：列出方案、依方案查碼、產生 Rime 造詞紀錄（userdb）匯入檔。
# 只用標準函式庫，PIME 內附的 32 位元 Python 與一般 Python 都能跑。
import os, re, glob
import rime_yaml

MAX_COMBOS = 8                      # 多碼字的組合上限
ENC_PREFIX = "\x7fenc\x1f"          # table_translator 造詞規則產生的詞，在造詞紀錄裡的碼前綴
SCRIPT_TYPES = ("script_translator", "r10n_translator")
TABLE_TYPES = ("table_translator",)


# ---------- 資料夾 ----------
def default_user_dir():
    return os.path.join(os.environ.get("APPDATA", ""), "PIME", "Rime")


def default_shared_dir():
    base = os.environ.get("ProgramFiles(x86)") or os.environ.get("ProgramFiles", r"C:\Program Files (x86)")
    return os.path.join(base, "PIME", "python", "input_methods", "rime", "data")


def _find(name, user_dir, shared_dir):
    for d in (user_dir, shared_dir):
        p = os.path.join(d, name)
        if os.path.isfile(p):
            return p
    return None


def _read_yaml(path):
    with open(path, encoding="utf-8-sig") as f:
        return rime_yaml.load(f.read())


def _deployed(name, user_dir):
    """部署後的設定檔：新版 librime 放在 build\\，PIME 官方附的 1.2.9 直接放在使用者資料夾。"""
    p = os.path.join(user_dir, "build", name)
    return p if os.path.isfile(p) else os.path.join(user_dir, name)


# ---------- 方案 ----------
def list_schemas(user_dir, shared_dir):
    """使用者方案清單（default.yaml 的 schema_list），附上能不能匯入詞組。"""
    cfg = _read_yaml(_deployed("default.yaml", user_dir))
    out = []
    for item in cfg.get("schema_list") or []:
        sid = item.get("schema") if isinstance(item, dict) else item
        if not sid:
            continue
        p = _deployed(sid + ".schema.yaml", user_dir)
        if not os.path.isfile(p):
            continue
        try:
            info = analyze_schema(sid, user_dir, shared_dir)
        except Exception as e:  # 單一方案壞掉不影響其他
            info = {"id": sid, "name": sid, "ok": False, "short": "讀取失敗", "reason": "讀不到這個方案的設定：%s" % e}
        out.append(info)
    return out


def analyze_schema(sid, user_dir, shared_dir):
    cfg = _read_yaml(_deployed(sid + ".schema.yaml", user_dir))
    name = (cfg.get("schema") or {}).get("name") or sid
    trs = []
    for t in (cfg.get("engine") or {}).get("translators") or []:
        typ, _, ns = str(t).partition("@")
        ns = ns or "translator"
        sec = cfg.get(ns) or {}
        if typ not in SCRIPT_TYPES + TABLE_TYPES or not sec.get("dictionary"):
            continue
        trs.append({
            "type": typ, "ns": ns, "dictionary": sec["dictionary"],
            "user_dict": sec.get("user_dict") or sec["dictionary"],
            "enable_user_dict": sec.get("enable_user_dict", True) is not False,
            "enable_encoder": sec.get("enable_encoder", False) is True,
        })
    info = {"id": sid, "name": name, "ok": False, "reason": "", "mode": None}
    if trs:   # 不能匯入詞組的方案也記下造詞紀錄名稱，給匯出／還原用
        info.update(dictionary=trs[0]["dictionary"], userdb=trs[0]["user_dict"])
    # 造詞全關：Rime 不會開造詞紀錄，硬匯入的詞也不會出現在候選（沙盒實測）
    if trs and not any(t["enable_user_dict"] for t in trs):
        info.update(no_user_dict=True, short="沒開造詞", reason=(
            "這個方案沒有開造詞，Rime 不會使用造詞紀錄，匯入的詞打不出來。"
            "要使用的話，在使用者資料夾的 %s.custom.yaml 的 patch: 底下加上「%s/enable_user_dict: true」，"
            "重新部署後再開這個工具。" % (sid, trs[0]["ns"])))
        return info
    # 1. 連打／拼音類：每個字一組碼、空格隔開
    for t in trs:
        if t["type"] in SCRIPT_TYPES and t["enable_user_dict"]:
            info.update(ok=True, mode="syllable", dictionary=t["dictionary"], userdb=t["user_dict"],
                        desc="每個字一組完整碼（%s）" % t["type"])
            off = [x["ns"] for x in trs if x["user_dict"] == t["user_dict"] and not x["enable_user_dict"]]
            if off:   # 同一份造詞紀錄、但有翻譯器關了造詞：那個翻譯器負責的候選（例如打首字列詞）看不到
                info["warning"] = "注意：%s 關掉了造詞，由它產生的候選（例如打首字列出詞組）不會出現匯入的詞" % "、".join(off)
            return info
    # 2. 碼表類：要有造詞規則且開著 encoder
    for t in trs:
        if t["type"] in TABLE_TYPES and t["enable_user_dict"]:
            hdr = load_dict_header(t["dictionary"], user_dir, shared_dir)
            rules = ((hdr or {}).get("encoder") or {}).get("rules")
            if rules and t["enable_encoder"]:
                info.update(ok=True, mode="encoder", dictionary=t["dictionary"], userdb=t["user_dict"],
                            desc="詞典有指定編碼規則（table_translator）", has_rules=True, fullcode=True)
                sp = cfg.get("speller") or {}
                # 碼長有上限或會自動上屏的方案，字碼還沒打完就被送出去，只能用縮碼
                if sp.get("max_code_length") or sp.get("auto_select") is True:
                    info.update(fullcode=False, fullcode_reason="這個方案%s，字碼還沒打完就會被送出去，只能照編碼規則匯入"
                                % ("限制最多打 %s 碼" % sp["max_code_length"] if sp.get("max_code_length") else "會自動上屏"))
                return info
            if rules:
                info.update(short="沒開詞組編碼", reason=(
                    "這個方案的詞典有造詞規則，但方案沒有開詞組編碼，匯入的詞組打不出來。"
                    "要使用的話，在使用者資料夾的 %s.custom.yaml 的 patch: 底下加上「%s/enable_encoder: true」，"
                    "重新部署後再開這個工具。" % (sid, t["ns"])))
            else:
                info.update(short="沒有造詞規則", reason=(
                    "這個方案的詞典（%s）沒有造詞規則，Rime 不知道詞組要用什麼碼打，所以不能匯入詞組。"
                    "這是詞典本身的限制，請改用其他方案。" % t["dictionary"]))
            return info
    info.update(no_user_dict=True, short="不支援造詞", reason="這個方案沒有使用會記錄造詞的翻譯器，不能匯入詞組，請改用其他方案。")
    return info


# ---------- 詞典 ----------
def load_dict_header(name, user_dir, shared_dir):
    p = _find(name + ".dict.yaml", user_dir, shared_dir)
    return rime_yaml.load_header(p) if p else None


def _weight(s):
    s = (s or "").strip()
    if not s:
        return None
    try:
        return float(s[:-1]) / 100.0 if s.endswith("%") else float(s)
    except ValueError:
        return None


class Dictionary:
    """讀 .dict.yaml（含 import_tables），整理成 字→[碼] 與 詞→[碼]。"""

    def __init__(self, name, user_dir, shared_dir):
        self.name = name
        self.chars = {}     # 字 -> [(碼, 權重, 順序, stem)]
        self.phrases = {}   # 詞 -> [(碼, 權重, 順序)]
        self.header = None
        self._seq = 0
        self._load(name, user_dir, shared_dir, set(), top=True)

    def _load(self, name, user_dir, shared_dir, seen, top=False):
        if name in seen:
            return
        seen.add(name)
        p = _find(name + ".dict.yaml", user_dir, shared_dir)
        if not p:
            raise FileNotFoundError("找不到詞典 %s.dict.yaml" % name)
        hdr = rime_yaml.load_header(p) or {}
        if top:
            self.header = hdr
        cols = hdr.get("columns") or ["text", "code", "weight"]
        ix = {c: i for i, c in enumerate(cols)}
        for sub in hdr.get("import_tables") or []:
            self._load(sub, user_dir, shared_dir, seen)
        with open(p, encoding="utf-8-sig") as f:
            body = False
            for line in f:
                if not body:
                    body = line.strip() == "..."
                    continue
                if not line.strip() or line.startswith("#"):
                    continue
                parts = line.rstrip("\r\n").split("\t")
                get = lambda c: parts[ix[c]] if c in ix and ix[c] < len(parts) else ""
                text, code = get("text"), get("code").strip()
                if not text or not code:
                    continue
                self._seq += 1
                w = _weight(get("weight"))
                if len(text) == 1:
                    self.chars.setdefault(text, []).append((code, w, self._seq, get("stem")))
                else:
                    self.phrases.setdefault(text, []).append((code, w, self._seq))


def _best(entries, exclude=()):
    """挑最常用的碼：有權重取權重最大，否則取詞典裡最先出現的。"""
    cand = [e for e in entries if not any(rx.search(e[0]) for rx in exclude)] or list(entries)
    if not cand:
        return None
    return max(cand, key=lambda e: ((e[1] if e[1] is not None else -1), -e[2]))[0]


# ---------- 查碼 ----------
class Encoder:
    def __init__(self, info, user_dir, shared_dir, prefer=None, by_rule=True):
        """prefer：{字: Counter(碼)}，使用者實際打的碼優先（從現有造詞紀錄統計）。
        by_rule：方案有指定編碼規則時，True 照規則壓成縮碼，False 用每個字的完整碼接起來。"""
        self.info = info
        self.by_rule = by_rule
        if not by_rule and info["mode"] == "encoder" and not info.get("fullcode"):
            raise RuntimeError(info.get("fullcode_reason") or "這個方案只能照編碼規則匯入")
        self.d = Dictionary(info["dictionary"], user_dir, shared_dir)
        enc = (self.d.header or {}).get("encoder") or {}
        self.rules = enc.get("rules") or []
        self.exclude = [re.compile(x) for x in enc.get("exclude_patterns") or []]
        self.tail_anchor = enc.get("tail_anchor") or ""
        self.prefer = prefer or {}

    def char_code(self, ch):
        entries = self.d.chars.get(ch)
        if not entries:
            return None
        codes = {e[0] for e in entries}
        pref = self.prefer.get(ch)
        if pref:
            for c, _ in pref.most_common():
                if c in codes:
                    return c
        return _best(entries, self.exclude if self.info["mode"] == "encoder" else ())

    def encode(self, word):
        """回傳 (碼, 缺碼的字)。"""
        if self.info["mode"] == "syllable":
            if word in self.d.phrases:
                return _best(self.d.phrases[word]), None
            for ch in word:
                if self.char_code(ch) is None:
                    return None, ch
            if not self.d.phrases:          # 詞典沒有詞（例如倉頡連打）：逐字
                return " ".join(self.char_code(ch) for ch in word), None
            return self._segment(word), None
        # encoder：照造詞規則；字有 stem（例如 角 nb'g）就用 stem，跟 Rime 編詞典時一樣。
        # 不照規則（字碼）：每個字的完整碼直接接起來，跟連著打字時的輸入一樣，不加造詞規則的前綴。
        # 一個字有幾組碼時，跟 Rime 一樣每種組合都編（最多 MAX_COMBOS 種），回傳以換行分隔
        import itertools
        per = []
        for ch in word:
            ents = [e for e in self.d.chars.get(ch, ()) if not any(rx.search(e[0]) for rx in self.exclude)] \
                or list(self.d.chars.get(ch, ()))
            if not ents:
                return None, ch
            per.append(list(dict.fromkeys((e[3] or e[0]) if self.by_rule else e[0] for e in ents)))
        rule = self._rule(len(word)) if self.by_rule else None
        if self.by_rule and not rule:
            return None, ""
        out = []
        for combo in itertools.islice(itertools.product(*per), MAX_COMBOS):
            c = ENC_PREFIX + self._apply(rule["formula"], list(combo)) if self.by_rule else "".join(combo)
            if c not in out:
                out.append(c)
        return "\n".join(out), None

    def _segment(self, word):
        """多音字方案（拼音、注音）：盡量用詞典裡已有讀音的詞拆開再拼，比逐字猜讀音準。"""
        n = len(word)
        best = [None] * (n + 1)
        best[0] = (0, [])
        for i in range(n):
            if best[i] is None:
                continue
            for j in range(i + 1, min(n, i + 8) + 1):
                sub = word[i:j]
                if j - i == 1:
                    c, cost = self.char_code(sub), 10
                elif sub in self.d.phrases:
                    c, cost = _best(self.d.phrases[sub]), 1
                else:
                    continue
                if c is None:
                    continue
                cand = (best[i][0] + cost, best[i][1] + [c])
                if best[j] is None or cand[0] < best[j][0]:
                    best[j] = cand
        return " ".join(best[n][1])

    def reading_source(self, word):
        """syllable 模式下這個詞的碼可不可靠：詞典有這個詞→'dict'；
        每個字都只有一組碼（或使用者慣用碼看得出來）→'sure'；否則（多音字、多碼字用猜的）→'guess'。"""
        if word in self.d.phrases:
            return "dict"
        for ch in word:
            codes = {e[0] for e in self.d.chars.get(ch, ())}
            if len(codes) > 1 and not (self.prefer.get(ch) and codes & set(self.prefer[ch])):
                return "guess"
        return "sure"

    def _rule(self, n):
        for r in self.rules:
            if r.get("length_equal") == n:
                return r
            rg = r.get("length_in_range")
            if isinstance(rg, list) and len(rg) == 2 and rg[0] <= n <= rg[1]:
                return r
        return None

    def _apply(self, formula, codes):
        """照 librime TableEncoder 的算法：同一個字裡，後取的碼位置要在前一個之後，否則略過；
        從尾巴數（u～z）時，遇到 tail_anchor 就以它為尾。"""
        out = []
        last_char, last_idx = -1, -1
        for k in range(0, len(formula) - 1, 2):
            ci, pi = formula[k], formula[k + 1]
            idx = ord(ci) - ord("A") if ci <= "T" else len(codes) - (ord("Z") - ord(ci)) - 1
            if not (0 <= idx < len(codes)):
                continue
            code = codes[idx]
            start = last_idx + 1 if idx == last_char else 0   # 這個字還沒用過的第一個位置
            if pi <= "t":
                # 從頭數：分隔號不算一碼
                want, j = ord(pi) - ord("a"), -1
                letters = [p for p, c in enumerate(code) if c != self.tail_anchor] if self.tail_anchor else list(range(len(code)))
                if want < len(letters):
                    j = letters[want]
            else:
                n = len(code)
                if self.tail_anchor:
                    t = code.find(self.tail_anchor, start + 1)
                    if t != -1:
                        n = t
                j = n - (ord("z") - ord(pi)) - 1
            if j < start or not (0 <= j < len(code)) or code[j] == self.tail_anchor:
                continue
            out.append(code[j])
            last_char, last_idx = idx, j
        return "".join(out)


# ---------- 詞表與匯入檔 ----------
def read_wordlist(path):
    """詞表：每行 詞[<TAB>分數]；# 開頭是註解。分數沒有就給 1。"""
    words = []
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            if not line.strip() or line.startswith("#"):
                continue
            p = line.rstrip("\r\n").split("\t")
            w = p[0].strip()
            if len(w) < 2:
                continue
            try:
                s = int(float(p[1])) if len(p) > 1 and p[1].strip() else 1
            except ValueError:
                s = 1
            words.append((w, max(1, s)))
    return words


def read_userdb_export(path):
    """讀 Rime 造詞紀錄匯出檔：回傳 [(詞, 碼, 次數)]。"""
    out = []
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            if line.startswith("#") or not line.strip():
                continue
            p = line.rstrip("\r\n").split("\t")
            if len(p) >= 3:
                try:
                    out.append((p[0], p[1], int(p[2])))
                except ValueError:
                    pass
    return out


def preferred_codes(export_rows):
    """從現有造詞紀錄統計每個字實際打的碼（連打類才有意義）。"""
    from collections import Counter
    pref = {}
    for w, code, n in export_rows:
        cs = code.split(" ")
        if len(cs) == len(w) and not code.startswith(ENC_PREFIX):
            for ch, c in zip(w, cs):
                pref.setdefault(ch, Counter())[c] += max(n, 1)
    return pref


def build_import(words, encoder, out_path, cap=None, skip_guess=False):
    """產生匯入檔，回傳統計。skip_guess：多音字方案只收詞典裡有讀音的詞。"""
    from collections import Counter
    ok, missing, norule, guessed, skipped = 0, Counter(), 0, 0, 0
    seen = set()
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# Rime user dictionary export\n#@/db_name\t%s\n#@/db_type\tuserdb\n" % encoder.info["userdb"])
        for w, s in words:
            if w in seen:
                continue
            seen.add(w)
            if encoder.info["mode"] == "syllable" and encoder.reading_source(w) == "guess":
                if skip_guess:
                    skipped += 1
                    continue
                guessed += 1
            code, miss = encoder.encode(w)
            if code is None:
                if miss:
                    missing[miss] += 1
                else:
                    norule += 1
                continue
            for c in code.split("\n"):
                f.write("%s\t%s\t%d\n" % (w, c, min(s, cap) if cap else s))
            ok += 1
    return {"total": len(seen), "ok": ok, "missing_words": sum(missing.values()),
            "missing_chars": missing.most_common(30), "no_rule": norule, "guessed": guessed,
            "skipped_guess": skipped, "path": out_path}
