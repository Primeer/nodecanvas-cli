"""Lightweight C# declaration scanner.

Extracts what nodecanvas-cli needs from a project's sources without compiling anything:
classes (namespace, nesting, generic arity, base list, attributes), their serialized fields
with initializers, properties and methods, and enums with member values. It is a heuristic
reader of well-formed code, not a parser; anything it cannot classify is skipped.
"""

from __future__ import annotations

import ast
import operator
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple, Union

_KEYWORDS_BEFORE_PAREN = {
    "if",
    "for",
    "foreach",
    "while",
    "switch",
    "catch",
    "using",
    "lock",
    "return",
    "new",
    "typeof",
    "sizeof",
    "nameof",
    "default",
    "fixed",
    "checked",
    "unchecked",
    "base",
    "this",
    "when",
}
_MODIFIERS = {
    "public",
    "private",
    "protected",
    "internal",
    "static",
    "readonly",
    "const",
    "volatile",
    "new",
    "abstract",
    "virtual",
    "override",
    "sealed",
    "extern",
    "unsafe",
    "partial",
    "async",
    "ref",
}
_TYPE_DECL_RE = re.compile(
    r"\b(class|struct|interface|enum|record)\s+(@?\w+)\s*(<[^{]*?>)?\s*(?::\s*([^{]*?))?\s*(?:where\b[^{]*)?$", re.S
)
_NAMESPACE_RE = re.compile(r"\bnamespace\s+([\w.]+)\s*$")
_ATTR_RE = re.compile(r"\[\s*([\w.]+)\s*(?:\((.*?)\))?\s*\]", re.S)
_STR_ARG_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')


@dataclass
class FieldDecl:
    name: str
    type: str
    init: Optional[str]
    attrs: Dict[str, str]
    modifiers: List[str]

    @property
    def serialized(self) -> bool:
        mods = set(self.modifiers)
        if mods & {"static", "const", "readonly"}:
            return False
        if any(a in self.attrs for a in ("NonSerialized", "System.NonSerialized", "fsIgnore")):
            return False
        if "public" in mods:
            return True
        return any(
            a in self.attrs
            for a in (
                "SerializeField",
                "UnityEngine.SerializeField",
                "fsProperty",
                "fsSerializeAs",
                "SerializeReference",
            )
        )

    @property
    def serialized_name(self) -> str:
        alias = self.attrs.get("fsSerializeAs") or self.attrs.get("fsProperty")
        return _first_str(alias) or self.name

    @property
    def doc(self) -> Optional[str]:
        """The explanation the inspector shows for this field: ``[Tooltip]``."""
        return _first_str(self.attrs.get("Tooltip"))

    @property
    def display_name(self) -> Optional[str]:
        """The label the inspector shows instead of the field name: ``[Name]``."""
        return _first_str(self.attrs.get("Name"))


@dataclass
class ClassDecl:
    kind: str  # class | struct | interface | enum | record
    name: str
    namespace: str
    outer: List[str]
    arity: int
    bases: List[str]
    attrs: Dict[str, str]
    file: str
    fields: List[FieldDecl] = field(default_factory=list)
    properties: Dict[str, str] = field(default_factory=dict)  # name -> type
    methods: Dict[str, List[dict]] = field(default_factory=dict)  # name -> [{ret, params, mods}]
    enum_members: List[Tuple[str, Union[str, int, None]]] = field(default_factory=list)
    is_abstract: bool = False
    usings: List[str] = field(default_factory=list)
    const_props: Dict[str, str] = field(default_factory=dict)  # property -> literal it always returns
    setters: List[str] = field(default_factory=list)  # properties with a public set accessor
    type_params: List[str] = field(default_factory=list)  # names of the generic parameters, in order

    @property
    def full_name(self) -> str:
        """Name the way FullSerializer writes ``$type`` (``Ns.Outer+Inner`1``)."""
        parts = self.outer + [self.name + (f"`{self.arity}" if self.arity else "")]
        nested = "+".join(parts)
        return f"{self.namespace}.{nested}" if self.namespace else nested

    def attr_str(self, name: str) -> Optional[str]:
        return _first_str(self.attrs.get(name))

    def enum_values(self) -> Dict[int, str]:
        out: Dict[int, str] = {}
        known: Dict[str, int] = {}
        cur = -1
        for name, val in self.enum_members:
            if val is None:
                cur += 1
            elif isinstance(val, int):
                cur = val
            else:
                computed = _eval_enum_expr(val, known)
                cur = computed if computed is not None else cur + 1
            known[name] = cur
            out.setdefault(cur, name)
        return out

    @property
    def is_flags(self) -> bool:
        return "Flags" in self.attrs or "System.Flags" in self.attrs

    def enum_name(self, value: int) -> str:
        values = self.enum_values()
        if value in values:
            return values[value]
        if self.is_flags and value > 0:
            parts = [n for v, n in sorted(values.items()) if v > 0 and v & (v - 1) == 0 and value & v]
            covered = 0
            for v, n in values.items():
                if n in parts:
                    covered |= v
            if covered == value:
                return "|".join(parts)
        return str(value)


_ENUM_EXPR_RE = re.compile(r"^[\w\s|&<>()~+\-*x0-9A-Fa-f]+$")
_ENUM_OPS = {
    ast.BitOr: operator.or_,
    ast.BitAnd: operator.and_,
    ast.BitXor: operator.xor,
    ast.LShift: operator.lshift,
    ast.RShift: operator.rshift,
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
}
_ENUM_LIMIT = 1 << 64  # enum underlying types are at most 64-bit


def _eval_enum_expr(expr: str, known: Dict[str, int]) -> Optional[int]:
    e = expr.strip()
    if not _ENUM_EXPR_RE.match(e):
        return None
    e = re.sub(r"\b[A-Za-z_]\w*\.(\w+)\b", r"\1", e)
    for name in sorted(known, key=len, reverse=True):
        e = re.sub(rf"\b{re.escape(name)}\b", str(known[name]), e)
    if re.search(r"[A-Za-z_]", re.sub(r"0[xX][0-9A-Fa-f]+", "", e)):
        return None
    try:
        return _eval_int(ast.parse(e, mode="eval").body)
    except (SyntaxError, ValueError, RecursionError):
        return None


def _eval_int(node: ast.AST) -> int:
    """Integer constant expressions only, with bounded operands (no ``**``, no huge shifts)."""
    if isinstance(node, ast.Constant) and type(node.value) is int:
        v = node.value
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Invert, ast.USub, ast.UAdd)):
        x = _eval_int(node.operand)
        v = ~x if isinstance(node.op, ast.Invert) else -x if isinstance(node.op, ast.USub) else x
    elif isinstance(node, ast.BinOp) and type(node.op) in _ENUM_OPS:
        x, y = _eval_int(node.left), _eval_int(node.right)
        if isinstance(node.op, (ast.LShift, ast.RShift)) and not 0 <= y < 64:
            raise ValueError("shift out of range")
        v = _ENUM_OPS[type(node.op)](x, y)
    else:
        raise ValueError("unsupported enum expression")
    if abs(v) > _ENUM_LIMIT:
        raise ValueError("enum value out of range")
    return v


_CS_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}
_CS_ESCAPE_RE = re.compile(r"\\(u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|x[0-9A-Fa-f]{1,4}|.)", re.S)


def _unescape(s: str) -> str:
    """Decode C# string escapes; other characters (non-ASCII included) stay as they are."""

    def one(m: "re.Match[str]") -> str:
        e = m.group(1)
        if e[0] in "uUx" and len(e) > 1:
            return chr(int(e[1:], 16))
        return _CS_ESCAPES.get(e, e)

    return _CS_ESCAPE_RE.sub(one, s)


def _first_str(args: Optional[str]) -> Optional[str]:
    if not args:
        return None
    m = _STR_ARG_RE.search(args)
    return _unescape(m.group(1)) if m else None


def strip_comments_and_strings(src: str) -> Tuple[str, List[str]]:
    """Remove comments; replace string/char literals with placeholders ``"\\x00N"``.

    Returns the cleaned text and the literal table, so initializers can be recovered.
    """
    out: List[str] = []
    lits: List[str] = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":
            j = src.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "/" and nxt == "*":
            j = src.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
            continue
        if c == '"' or (c in "@$" and nxt == '"') or (c in "@$" and nxt in "@$" and i + 2 < n and src[i + 2] == '"'):
            start = i
            verbatim = False
            while src[i] in "@$":
                verbatim = verbatim or src[i] == "@"
                i += 1
            i += 1
            while i < n:
                if verbatim:
                    if src[i] == '"':
                        if i + 1 < n and src[i + 1] == '"':
                            i += 2
                            continue
                        break
                else:
                    if src[i] == "\\":
                        i += 2
                        continue
                    if src[i] == '"' or src[i] == "\n":
                        break
                i += 1
            lits.append(src[start : i + 1])
            out.append(f'"\x00{len(lits) - 1}"')
            i += 1
            continue
        if c == "'":
            j = i + 1
            while j < n and src[j] != "'" and src[j] != "\n":
                j += 2 if src[j] == "\\" else 1
            lits.append(src[i : j + 1])
            out.append(f'"\x00{len(lits) - 1}"')
            i = j + 1
            continue
        out.append(c)
        i += 1
    return "".join(out), lits


def _restore(text: str, lits: List[str]) -> str:
    return re.sub(r'"\x00(\d+)"', lambda m: lits[int(m.group(1))], text)


def _split_attrs(header: str) -> Tuple[Dict[str, str], str]:
    attrs: Dict[str, str] = {}
    rest = header.strip()
    while rest.startswith("["):
        depth, j = 0, 0
        for j, ch in enumerate(rest):
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    break
        block = rest[1:j]
        for part in _split_top(block, ","):
            part = part.strip()
            if ":" in part.split("(")[0]:
                part = part.split(":", 1)[1].strip()
            m = re.match(r"([\w.]+)\s*(?:\((.*)\))?$", part, re.S)
            if m:
                name = m.group(1)
                if name.endswith("Attribute"):
                    name = name[: -len("Attribute")]
                attrs[name] = m.group(2) or ""
        rest = rest[j + 1 :].strip()
    return attrs, rest


def _split_top(s: str, sep: str, brackets: str = "(<[{", closers: str = ")>]}") -> List[str]:
    parts, depth = [], 0
    cur: List[str] = []
    for ch in s:
        if ch in brackets:
            depth += 1
        elif ch in closers:
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def _arity(generic: Optional[str]) -> int:
    if not generic:
        return 0
    return len(_split_top(generic.strip()[1:-1], ","))


def _type_params(generic: Optional[str]) -> List[str]:
    """``<in T, U>`` -> ``["T", "U"]``."""
    if not generic:
        return []
    return [p.split()[-1] for p in _split_top(generic.strip()[1:-1], ",") if p.strip()]


def _bases(text: Optional[str]) -> List[str]:
    if not text:
        return []
    return [b.strip() for b in _split_top(text, ",") if b.strip()]


_FIELD_RE = re.compile(
    r"^(?P<type>[\w.]+(?:\s*<.*>)?(?:\s*\[[\s,]*\])*\??)\s+(?P<name>@?\w+)\s*(?:=\s*(?P<init>.*))?$", re.S
)


def _member(header: str, lits: List[str], cls: ClassDecl, terminator: str) -> None:
    attrs, rest = _split_attrs(header)
    words = rest.split()
    mods = []
    while words and words[0] in _MODIFIERS:
        mods.append(words.pop(0))
    rest = " ".join(words)
    if not rest or rest.startswith(("using ", "event ", "delegate ", "operator ", "implicit ", "explicit ")):
        return
    if "=>" in rest and "(" not in rest.split("=>")[0]:
        m = re.match(r"^([\w.<>\[\],\s?]+?)\s+(@?\w+)\s*=>\s*(.*)$", rest, re.S)
        if m:
            cls.properties[m.group(2)] = m.group(1).strip()
            lit = m.group(3).strip()
            if re.match(r"^(-?\d+|true|false)$", lit):
                cls.const_props[m.group(2)] = lit
        return
    paren = rest.find("(")
    eq = rest.find("=")
    if paren >= 0 and (eq < 0 or paren < eq):
        m = re.search(r"([\w.<>\[\],\s?]+?)\s+(@?\w+)\s*(<[^()]*>)?\s*\($", rest[: paren + 1])
        if m and m.group(2) not in _KEYWORDS_BEFORE_PAREN:
            cls.methods.setdefault(m.group(2), []).append(
                {"ret": re.sub(r"\s+", "", m.group(1)), "params": _param_types(rest[paren + 1 :]), "mods": mods}
            )
        return
    if terminator == "{":
        m = re.match(r"^([\w.<>\[\],\s?]+?)\s+(@?\w+)$", rest)
        if m and m.group(1) not in ("get", "set"):
            cls.properties[m.group(2)] = m.group(1).strip()
        return
    decls = _split_top(rest, ",")
    first = _FIELD_RE.match(decls[0].strip())
    if not first:
        return
    ftype = re.sub(r"\s+", "", first.group("type"))
    for k, d in enumerate(decls):
        d = d.strip()
        if k == 0:
            name, init = first.group("name"), first.group("init")
        else:
            m = re.match(r"^(@?\w+)\s*(?:=\s*(.*))?$", d, re.S)
            if not m:
                continue
            name, init = m.group(1), m.group(2)
        cls.fields.append(
            FieldDecl(
                name.lstrip("@"),
                ftype,
                _restore(init.strip(), lits) if init else None,
                {k2: _restore(v, lits) for k2, v in attrs.items()},
                mods,
            )
        )


def _param_types(after_paren: str) -> List[str]:
    depth, end = 1, len(after_paren)
    for k, ch in enumerate(after_paren):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                end = k
                break
    inner = after_paren[:end].strip()
    if not inner:
        return []
    out = []
    for part in _split_top(inner, ","):
        _, part = _split_attrs(part)
        part = part.split("=")[0].strip()
        words = part.split()
        while words and words[0] in ("ref", "out", "in", "params", "this", "scoped"):
            words.pop(0)
        if len(words) >= 2:
            out.append(re.sub(r"\s+", "", " ".join(words[:-1])))
        elif words:
            out.append(words[0])
    return out


def scan(src: str, filename: str = "") -> List[ClassDecl]:
    text, lits = strip_comments_and_strings(src)
    text = re.sub(r"^\s*#.*$", "", text, flags=re.M)
    usings = re.findall(r"^\s*using\s+([\w.]+)\s*;", text, flags=re.M)
    out: List[ClassDecl] = []
    # scope stack entries: ("ns", name) | ("type", ClassDecl) | ("block", None)
    stack: List[Tuple[str, object]] = []
    seg_start = 0
    i, n = 0, len(text)
    file_ns = None

    def namespace() -> str:
        parts = [value for _, value in stack if isinstance(value, str)]
        if file_ns:
            parts.insert(0, file_ns)
        return ".".join(parts)

    def outer_types() -> List[str]:
        return [value.name for _, value in stack if isinstance(value, ClassDecl)]

    def current_type() -> Optional[ClassDecl]:
        return stack[-1][1] if stack and isinstance(stack[-1][1], ClassDecl) else None

    paren_depth = 0
    while i < n:
        c = text[i]
        if c == "(":
            paren_depth += 1
        elif c == ")":
            paren_depth -= 1
        elif c == "{" and paren_depth == 0:
            header = text[seg_start:i].strip()
            cls = current_type()
            attrs, rest = _split_attrs(header)
            m_ns = _NAMESPACE_RE.search(rest)
            m_t = _TYPE_DECL_RE.search(rest) if not m_ns else None
            if m_ns and (not stack or all(s[0] == "ns" for s in stack)):
                stack.append(("ns", m_ns.group(1)))
            elif m_t and (not stack or stack[-1][0] in ("ns", "type")) and "(" not in rest[: m_t.start()]:
                decl = ClassDecl(
                    m_t.group(1),
                    m_t.group(2).lstrip("@"),
                    namespace(),
                    outer_types(),
                    _arity(m_t.group(3)),
                    _bases(m_t.group(4)),
                    {k: _restore(v, lits) for k, v in attrs.items()},
                    filename,
                )
                decl.usings = usings
                decl.type_params = _type_params(m_t.group(3))
                decl.is_abstract = bool(re.search(r"\babstract\b", rest[: m_t.start()]))
                out.append(decl)
                stack.append(("type", decl))
                if decl.kind == "enum":
                    j = text.find("}", i)
                    body = text[i + 1 : j if j >= 0 else n]
                    for part in _split_top(body, ",", "([{", ")]}"):
                        _, part = _split_attrs(part)
                        m = re.match(r"^\s*(@?\w+)\s*(?:=\s*(.+))?\s*$", part, re.S)
                        if m:
                            val: Union[str, int, None] = None
                            if m.group(2):
                                raw = m.group(2).strip()
                                try:
                                    val = int(raw, 0)
                                except ValueError:
                                    val = raw
                            decl.enum_members.append((m.group(1).lstrip("@"), val))
                    stack.pop()
                    i = j if j >= 0 else n
                    seg_start = i + 1
                    i += 1
                    continue
            else:
                is_init = cls is not None and re.search(r"(?<![=!<>])=(?![=>])", rest) is not None
                if cls is not None and header and not is_init:
                    _member(header, lits, cls, "{")
                stack.append(("block", None))
                depth = 1
                body_start = i + 1
                i += 1
                while i < n and depth:
                    if text[i] == "{":
                        depth += 1
                    elif text[i] == "}":
                        depth -= 1
                    i += 1
                stack.pop()
                if cls is not None and not is_init:
                    pm = re.match(r"^\s*get\s*\{\s*return\s+(-?\d+|true|false)\s*;\s*\}\s*$", text[body_start : i - 1])
                    hm = re.search(r"(@?\w+)\s*$", header)
                    if pm and hm and "(" not in header:
                        cls.const_props[hm.group(1)] = pm.group(1)
                    sm = re.search(r"(?:^|[;}\s])((?:\w+\s+)*)set\s*[;{=]", text[body_start : i - 1])
                    if (
                        sm
                        and hm
                        and "(" not in header
                        and not set(sm.group(1).split()) & {"private", "protected", "internal"}
                    ):
                        cls.setters.append(hm.group(1).lstrip("@"))
                if is_init and cls is not None:
                    j = text.find(";", i)
                    j = n if j < 0 else j
                    _member(text[seg_start:j], lits, cls, ";")
                    i = j + 1
                    seg_start = i
                    continue
                tail = re.match(r"\s*(=>[^;]*;|=[^;]*;|;)?", text[i:])
                i += tail.end() if tail else 0
                seg_start = i
                continue
            seg_start = i + 1
        elif c == "}" and paren_depth == 0:
            if stack:
                stack.pop()
            seg_start = i + 1
        elif c == ";" and paren_depth == 0:
            header = text[seg_start:i].strip()
            m_fns = re.match(r"^namespace\s+([\w.]+)$", header)
            if m_fns and not stack:
                file_ns = m_fns.group(1)
            else:
                cls = current_type()
                if cls is not None and header:
                    _member(header, lits, cls, ";")
            seg_start = i + 1
        i += 1
    return out
