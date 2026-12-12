# 精簡的 YAML 讀取器：只處理 Rime 設定檔用到的部分（區塊式 map/list、[a, b] 行內 list、引號字串、註解）。
# PIME 內附的 Python 沒有 PyYAML，所以自己寫；讀 build\ 底下 Rime 產生的檔案最穩。
import re

__all__ = ["load", "load_header"]


def _strip_comment(line):
    out, q = [], None
    i = 0
    while i < len(line):
        c = line[i]
        if q:
            out.append(c)
            if c == "\\" and q == '"' and i + 1 < len(line):
                out.append(line[i + 1]); i += 2; continue
            if c == q:
                q = None
        elif c in "\"'":
            q = c; out.append(c)
        elif c == "#" and (i == 0 or line[i - 1] in " \t"):
            break
        else:
            out.append(c)
        i += 1
    return "".join(out).rstrip()


def _scalar(s):
    s = s.strip()
    if not s:
        return None
    if s[0] == '"' and s[-1] == '"' and len(s) >= 2:
        body = s[1:-1]
        return re.sub(r'\\(u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|x[0-9a-fA-F]{2}|.)', _unescape, body)
    if s[0] == "'" and s[-1] == "'" and len(s) >= 2:
        return s[1:-1].replace("''", "'")
    if s[0] == "[" and s[-1] == "]":
        return [_scalar(x) for x in _split_flow(s[1:-1])]
    if s in ("true", "True", "yes"):
        return True
    if s in ("false", "False", "no"):
        return False
    if s in ("null", "~"):
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d*", s):
        return float(s)
    return s


def _unescape(m):
    t = m.group(1)
    if t[0] in "uUx":
        return chr(int(t[1:], 16))
    return {"n": "\n", "t": "\t", "\\": "\\", '"': '"', "/": "/", "0": "\0"}.get(t, t)


def _split_flow(s):
    parts, buf, q, depth = [], [], None, 0
    for c in s:
        if q:
            buf.append(c)
            if c == q:
                q = None
        elif c in "\"'":
            q = c; buf.append(c)
        elif c == "[":
            depth += 1; buf.append(c)
        elif c == "]":
            depth -= 1; buf.append(c)
        elif c == "," and depth == 0:
            parts.append("".join(buf)); buf = []
        else:
            buf.append(c)
    if "".join(buf).strip():
        parts.append("".join(buf))
    return parts


def _key_split(s):
    """把 'key: value' 拆開；key 可能有引號。沒有冒號回 None。"""
    if s[0] in "\"'":
        q = s[0]
        j = s.index(q, 1)
        while s[j - 1] == "\\" and q == '"':
            j = s.index(q, j + 1)
        rest = s[j + 1:]
        if rest.startswith(":"):
            return _scalar(s[:j + 1]), rest[1:]
        return None
    m = re.match(r"([^:]+?):(\s|$)", s)
    if not m:
        return None
    return m.group(1).strip(), s[m.end(1) + 1:]


def _lines(text):
    block = None  # 正在收集 | 或 > 區塊字串：(縮排, key 行, [內容])
    for raw in text.splitlines():
        if block is not None:
            ind0, head, buf = block
            if not raw.strip() or len(raw) - len(raw.lstrip(" ")) > ind0:
                buf.append(raw.strip()); continue
            yield ind0, head + ' "' + "\\n".join(buf).replace('"', '\\"') + '"'
            block = None
        if raw.strip() in ("---", "..."):
            if raw.strip() == "...":
                return
            continue
        s = _strip_comment(raw.replace("\t", "  "))
        if not s.strip():
            continue
        ind = len(s) - len(s.lstrip(" "))
        m = re.match(r"(.*:)\s*[|>][-+]?\s*$", s.strip())
        if m:
            block = (ind, m.group(1), []); continue
        yield ind, s.strip()
    if block is not None:
        yield block[0], block[1] + ' "' + "\\n".join(block[2]).replace('"', '\\"') + '"'


def _parse(items, i, indent):
    """從 items[i] 開始，解析縮排 >= indent 的一個節點。回傳 (值, 下一個 i)。"""
    if i >= len(items):
        return None, i
    ind, s = items[i]
    if s.startswith("- ") or s == "-":
        lst = []
        while i < len(items) and items[i][0] == ind and (items[i][1].startswith("- ") or items[i][1] == "-"):
            body = items[i][1][1:].strip()
            if not body:
                v, i = _parse(items, i + 1, ind + 1)
                lst.append(v); continue
            try:
                kv = None if body.startswith("[") else _key_split(body)
            except ValueError:
                kv = None
            if kv:
                # list 裡的 map：第一個 key 在 "- " 同一行
                sub_ind = ind + 2
                items[i] = (sub_ind, body)
                v, i = _parse_map(items, i, sub_ind)
                lst.append(v)
            else:
                lst.append(_scalar(body)); i += 1
        return lst, i
    return _parse_map(items, i, ind)


def _parse_map(items, i, ind):
    d = {}
    while i < len(items) and items[i][0] == ind:
        s = items[i][1]
        if s.startswith("- "):
            break
        kv = _key_split(s)
        if kv is None:
            i += 1; continue
        k, rest = kv
        rest = rest.strip()
        if rest:
            d[k] = _scalar(rest); i += 1
        else:
            i += 1
            if i < len(items) and (items[i][0] > ind or (items[i][0] == ind and items[i][1].startswith("- "))):
                v, i = _parse(items, i, items[i][0])
                d[k] = v
            else:
                d[k] = None
    return d, i


def load(text):
    items = list(_lines(text))
    if not items:
        return {}
    v, _ = _parse(items, 0, items[0][0])
    return v


def load_header(path):
    """讀 .dict.yaml 的表頭（到 '...' 為止）。"""
    with open(path, encoding="utf-8-sig") as f:
        head = []
        for line in f:
            if line.strip() == "...":
                break
            head.append(line)
    return load("".join(head))
