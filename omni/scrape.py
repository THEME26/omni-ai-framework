"""零依赖网页抽取：把 HTML 解析成极简 DOM，支持常用 CSS 子集选择器、JSON 路径与字段映射。

支持的 CSS 子集（够采集常见列表页用）：
- 标签、`*`、`#id`、`.class`、`[attr]`、`[attr=value]`、`[attr^=value]`、`[attr$=value]`、
  `[attr*=value]`、`[attr~=value]`（值可带单/双引号）
- 组合符：后代（空格）与直接子元素（`>`），以及逗号分组（并集）
- 不支持伪类与兄弟组合符；遇到不支持语法直接报 ScrapeError，避免静默抽错。

字段取值 spec（fields 里的每项）：
- HTML：字符串等价于 `{"selector": "<字符串>"}`；
  dict 支持 `selector`（缺省/`.` 表示当前列表项本身）、`attr`（`text`（缺省）、`html` 或属性名）、
  `all`（取全部匹配为列表）、`absolute`（href/src 自动补全为绝对地址，缺省 True）、
  `regex` + `group`（对取到的文本/属性做正则抽取）、`default`。
- JSON：字符串是点路径（`data.items[0].name`）；dict 支持 `path`、`default`。
"""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin


class ScrapeError(ValueError):
    pass


_VOID = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}
# 新标签开始时隐式关闭的栈顶标签（HTML 允许省略结束标签的常见情形）
_IMPLIED_CLOSE = {
    "p": {"p", "div", "section", "article", "ul", "ol", "li", "table", "form",
          "h1", "h2", "h3", "h4", "h5", "h6", "header", "footer", "main", "nav",
          "aside", "blockquote", "pre", "dl"},
    "li": {"li"},
    "dt": {"dt", "dd"},
    "dd": {"dt", "dd"},
    "tr": {"tr", "thead", "tbody", "tfoot"},
    "td": {"td", "th", "tr"},
    "th": {"td", "th", "tr"},
    "option": {"option"},
    "thead": {"tbody", "tfoot"},
    "tbody": {"tbody", "tfoot"},
}


class DOMNode:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs=None, parent: "DOMNode | None" = None):
        self.tag = tag
        self.attrs: dict[str, str] = {
            str(k).lower(): ("" if v is None else str(v)) for k, v in (attrs or [])
        }
        self.children: list[Any] = []
        self.parent = parent

    @property
    def id(self) -> str:
        return self.attrs.get("id", "")

    @property
    def classes(self) -> list[str]:
        return self.attrs.get("class", "").split()

    def text(self) -> str:
        parts: list[str] = []
        self._collect_text(parts)
        return re.sub(r"\s+", " ", "".join(parts)).strip()

    def raw_text(self) -> str:
        parts: list[str] = []
        self._collect_text(parts)
        return "".join(parts)

    def _collect_text(self, out: list[str]) -> None:
        for c in self.children:
            if isinstance(c, str):
                out.append(c)
            else:
                c._collect_text(out)

    def html(self) -> str:
        if self.tag == "#document":
            return "".join(
                c if isinstance(c, str) else c.html() for c in self.children
            )
        attrs = "".join(
            f' {k}="{_escape_attr(v)}"' if v != "" else f" {k}"
            for k, v in self.attrs.items()
        )
        if self.tag in _VOID:
            return f"<{self.tag}{attrs}>"
        inner = "".join(c if isinstance(c, str) else c.html() for c in self.children)
        return f"<{self.tag}{attrs}>{inner}</{self.tag}>"


def _escape_attr(v: str) -> str:
    return v.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")


class _Builder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = DOMNode("#document")
        self.stack: list[DOMNode] = [self.root]

    def _close_to(self, tag: str) -> bool:
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return True
        return False

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        while len(self.stack) > 1 and tag in _IMPLIED_CLOSE.get(self.stack[-1].tag, ()):
            self.stack.pop()
        node = DOMNode(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        node = DOMNode(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        self._close_to(tag.lower())

    def handle_data(self, data):
        if data:
            self.stack[-1].children.append(data)


def parse_html(html: str | bytes) -> DOMNode:
    if isinstance(html, bytes):
        html = html.decode("utf-8", "replace")
    b = _Builder()
    try:
        b.feed(html or "")
        b.close()
    except Exception as e:  # HTMLParser 对残缺 HTML 很宽容，这里兜底
        raise ScrapeError(f"HTML 解析失败: {e}") from e
    return b.root


# ---------------- CSS 子集选择器 ----------------


_COMPOUND_RE = re.compile(
    r"^(?P<tag>[A-Za-z][A-Za-z0-9-]*|\*)?"
    r"(?P<rest>(?:#[A-Za-z0-9_-]+|\.[A-Za-z0-9_-]+|\[[^\]]+\])*)$"
)
_PART_RE = re.compile(r"#([A-Za-z0-9_-]+)|\.([A-Za-z0-9_-]+)|\[([^\]]+)\]")
_ATTR_RE = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9_:-]+)\s*(?:(?P<op>[~^$*]?=)\s*(?P<value>.*?))?\s*$"
)


def _tokenize_selector(sel: str) -> list[str]:
    """按空白与 > 切词，但保留引号/方括号内的空白。"""
    out: list[str] = []
    buf: list[str] = []
    depth = 0
    quote = ""
    for ch in sel:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            continue
        if ch == "[":
            depth += 1
            buf.append(ch)
            continue
        if ch == "]":
            depth = max(0, depth - 1)
            buf.append(ch)
            continue
        if depth == 0 and (ch.isspace() or ch == ">"):
            if buf:
                out.append("".join(buf))
                buf = []
            if ch == ">":
                out.append(">")
            continue
        buf.append(ch)
    if buf:
        out.append("".join(buf))
    return out


class _Compound:
    __slots__ = ("tag", "id", "classes", "attrs")

    def __init__(self, token: str):
        m = _COMPOUND_RE.match(token)
        if not m:
            raise ScrapeError(f"不支持的选择器: {token}")
        tag = (m.group("tag") or "").lower()
        self.tag = "" if tag in ("", "*") else tag
        self.id = ""
        self.classes: list[str] = []
        self.attrs: list[tuple[str, str, str]] = []
        for part in _PART_RE.finditer(m.group("rest") or ""):
            if part.group(1):
                self.id = part.group(1)
            elif part.group(2):
                self.classes.append(part.group(2))
            else:
                am = _ATTR_RE.match(part.group(3) or "")
                if not am:
                    raise ScrapeError(f"不支持的属性选择器: [{part.group(3)}]")
                name = am.group("name").lower()
                op = am.group("op") or ""
                val = (am.group("value") or "").strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    val = val[1:-1]
                if op and val == "":
                    raise ScrapeError(f"属性选择器缺少值: [{part.group(3)}]")
                self.attrs.append((name, op, val))

    def matches(self, node: DOMNode) -> bool:
        if self.tag and node.tag != self.tag:
            return False
        if self.id and node.id != self.id:
            return False
        if self.classes:
            cls = set(node.classes)
            for c in self.classes:
                if c not in cls:
                    return False
        for name, op, val in self.attrs:
            if name not in node.attrs:
                return False
            if not op:
                continue
            got = node.attrs.get(name, "")
            if op == "=":
                if got != val:
                    return False
            elif op == "^=":
                if not got.startswith(val):
                    return False
            elif op == "$=":
                if not got.endswith(val):
                    return False
            elif op == "*=":
                if val not in got:
                    return False
            elif op == "~=":
                if val not in got.split():
                    return False
        return True


def _split_groups(sel: str) -> list[str]:
    groups: list[str] = []
    buf: list[str] = []
    depth = 0
    quote = ""
    for ch in sel:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "[":
            depth += 1
            buf.append(ch)
        elif ch == "]":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            groups.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        groups.append("".join(buf).strip())
    return [g for g in groups if g]


def _parse_group(group: str) -> list[tuple[str, _Compound]]:
    """返回 [(combinator, compound)]，第一项 combinator 为空字符串。"""
    tokens = _tokenize_selector(group)
    if not tokens:
        raise ScrapeError("空选择器")
    out: list[tuple[str, _Compound]] = []
    comb = ""
    for tok in tokens:
        if tok == ">":
            if not out:
                raise ScrapeError(f"选择器不能以 > 开头: {group}")
            comb = ">"
            continue
        out.append((comb, _Compound(tok)))
        comb = " "
    if comb == ">":
        raise ScrapeError(f"选择器不能以 > 结尾: {group}")
    return out


def _descendants(node: DOMNode):
    for c in node.children:
        if isinstance(c, DOMNode):
            yield c
            yield from _descendants(c)


def _select_group(root: DOMNode, parsed: list[tuple[str, _Compound]]) -> list[DOMNode]:
    first_comb, first = parsed[0]
    if first_comb == ">":
        candidates = [c for c in root.children if isinstance(c, DOMNode) and first.matches(c)]
    else:
        candidates = [n for n in _descendants(root) if first.matches(n)]
    for comb, comp in parsed[1:]:
        nxt: list[DOMNode] = []
        seen: set[int] = set()
        for node in candidates:
            pool = (
                [c for c in node.children if isinstance(c, DOMNode)]
                if comb == ">"
                else list(_descendants(node))
            )
            for n in pool:
                if comp.matches(n) and id(n) not in seen:
                    seen.add(id(n))
                    nxt.append(n)
        candidates = nxt
        if not candidates:
            break
    return candidates


def select(root: DOMNode, selector: str) -> list[DOMNode]:
    selector = (selector or "").strip()
    if not selector:
        raise ScrapeError("选择器不能为空")
    out: list[DOMNode] = []
    seen: set[int] = set()
    for group in _split_groups(selector):
        for n in _select_group(root, _parse_group(group)):
            if id(n) not in seen:
                seen.add(id(n))
                out.append(n)
    return out


# ---------------- JSON 路径 ----------------


_JSON_TOKEN_RE = re.compile(r"([^.\[\]]+)|\[(-?\d+)\]")


def json_path(obj: Any, path: str) -> Any:
    """点路径 + 数组下标：`data.items[0].name`；空路径或 `$` 返回原对象。"""
    p = (path or "").strip()
    if p in ("", "$"):
        return obj
    if p.startswith("$."):
        p = p[2:]
    elif p.startswith("$"):
        p = p[1:]
    cur = obj
    for m in _JSON_TOKEN_RE.finditer(p):
        key, idx = m.group(1), m.group(2)
        if idx is not None:
            if not isinstance(cur, (list, tuple)):
                return None
            i = int(idx)
            if i < -len(cur) or i >= len(cur):
                return None
            cur = cur[i]
        else:
            if not isinstance(cur, dict) or key not in cur:
                return None
            cur = cur[key]
    return cur


# ---------------- 字段映射 ----------------


def validate_extract(extract: Any) -> dict:
    """校验并规范化抽取配置，保存采集器时就尽早报错。"""
    if not isinstance(extract, dict):
        raise ScrapeError("extract 须为对象")
    fmt = str(extract.get("format") or "html").strip().lower()
    if fmt not in ("html", "json"):
        raise ScrapeError("extract.format 仅支持 html / json")
    fields = extract.get("fields")
    if not isinstance(fields, dict) or not fields:
        raise ScrapeError("extract.fields 不能为空")
    for name, spec in fields.items():
        if not isinstance(name, str) or not name.strip():
            raise ScrapeError("extract.fields 的键须为非空字符串")
        if isinstance(spec, str):
            continue
        if not isinstance(spec, dict):
            raise ScrapeError(f"字段 {name} 的规则须为字符串或对象")
        if fmt == "json" and not (spec.get("path") or spec.get("selector")):
            raise ScrapeError(f"JSON 字段 {name} 缺少 path")
        if fmt == "html" and spec.get("selector") is not None and not isinstance(spec.get("selector"), str):
            raise ScrapeError(f"字段 {name} 的 selector 须为字符串")
        if spec.get("regex"):
            try:
                re.compile(str(spec["regex"]))
            except re.error as e:
                raise ScrapeError(f"字段 {name} 的正则非法: {e}") from e
    if extract.get("list") is not None and not isinstance(extract.get("list"), str):
        raise ScrapeError("extract.list 须为字符串")
    out = dict(extract)
    out["format"] = fmt
    if out.get("limit") not in (None, ""):
        try:
            limit = int(out["limit"])
        except (TypeError, ValueError):
            raise ScrapeError("extract.limit 须为正整数")
        if limit <= 0 or limit > 5000:
            raise ScrapeError("extract.limit 须在 1-5000 之间")
        out["limit"] = limit
    else:
        out.pop("limit", None)
    return out


def _apply_regex(value: str, spec: dict) -> str:
    pattern = spec.get("regex")
    if not pattern:
        return value
    try:
        m = re.search(str(pattern), value, re.S)
    except re.error:
        return ""
    if not m:
        return ""
    try:
        group = int(spec.get("group", 0))
    except (TypeError, ValueError):
        group = 0
    try:
        return m.group(group) or ""
    except IndexError:
        return ""


def _html_value(item: DOMNode, fspec: dict, base_url: str) -> Any:
    sel = fspec.get("selector")
    if sel in (None, "", "."):
        nodes = [item]
    else:
        nodes = select(item, str(sel))
    attr = str(fspec.get("attr") or "text")
    absolute = fspec.get("absolute", attr.lower() in ("href", "src") and bool(base_url))
    take_all = bool(fspec.get("all"))
    default = fspec.get("default", [] if take_all else "")

    def one(node: DOMNode) -> str:
        if attr == "text":
            v = node.text()
        elif attr == "html":
            v = node.html()
        else:
            v = node.attrs.get(attr.lower(), "")
            if v and absolute and base_url and attr.lower() in ("href", "src"):
                v = urljoin(base_url, v)
        v = _apply_regex(v, fspec)
        return v

    if take_all:
        vals = [one(n) for n in nodes]
        vals = [v for v in vals if v != ""]
        return vals if vals else default
    for n in nodes:
        v = one(n)
        if v != "":
            return v
    return default


def _json_value(item: Any, fspec: dict | str, field_name: str) -> Any:
    if isinstance(fspec, str):
        path, default = fspec, ""
    else:
        path = str(fspec.get("path") or fspec.get("selector") or field_name)
        default = fspec.get("default", None)
    val = json_path(item, path)
    if val is None:
        return default
    if isinstance(val, (dict, list)):
        return val
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val
    s = str(val)
    return s if s != "" else default


def extract_records(content: str | bytes, extract: dict, base_url: str = "") -> list[dict]:
    """按抽取配置把页面内容映射成记录列表（字段名即输出键名，标准字段 title/url/content/... 原样保留）。"""
    spec = validate_extract(extract)
    if isinstance(content, bytes):
        content = content.decode("utf-8", "replace")
    fmt = spec["format"]
    fields: dict[str, Any] = spec["fields"]
    limit = spec.get("limit")
    records: list[dict] = []

    if fmt == "json":
        try:
            data = json.loads(content or "")
        except ValueError as e:
            raise ScrapeError(f"JSON 解析失败: {e}") from e
        list_path = spec.get("list") or ""
        items = json_path(data, list_path) if list_path else data
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            items = [] if items is None else [items]
        if limit:
            items = items[:limit]
        for item in items:
            rec = {}
            for name, fspec in fields.items():
                rec[name] = _json_value(item, fspec, name)
            if any(v not in (None, "", []) for v in rec.values()):
                records.append(rec)
        return records

    root = parse_html(content)
    list_sel = spec.get("list")
    items = select(root, list_sel) if list_sel else [root]
    if limit:
        items = items[:limit]
    for node in items:
        rec = {}
        for name, fspec in fields.items():
            if isinstance(fspec, str):
                fspec = {"selector": fspec}
            rec[name] = _html_value(node, fspec, base_url)
        if any(v not in (None, "", []) for v in rec.values()):
            records.append(rec)
    return records
