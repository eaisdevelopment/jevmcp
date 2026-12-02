#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "tree-sitter>=0.25",
#   "tree-sitter-java>=0.23",
#   "tree-sitter-javascript>=0.23",
#   "tree-sitter-typescript>=0.23",
#   "pyyaml>=6.0",
# ]
# ///
"""Documentation drift checker.

The question "have the docs drifted?" is not one question — it is one question
per *claim*. So the tool has three jobs, and only the second involves the model:

  1. PAIR   find the code each doc sentence is talking about   (deterministic)
  2. ASK    is this sentence still true of this code?          (Jev)
  3. GATE   act only where it is confident                     (deterministic)

Step 1 is where most of the value is. A claim paired with the wrong code is
noise no model can fix.

What it can read
    Python       functions, classes, class attributes, constants; FastAPI / Flask
                 routes, Django URLconfs; os.environ reads, pydantic settings
    Java         types, methods, fields, constants, enums; Spring MVC routes,
                 @Value, @ConfigurationProperties, application*.yml/.properties
    JavaScript   functions, classes, consts, config objects, CommonJS exports;
    TypeScript   + interfaces, type aliases, enums; Express-style routers
                 (with app.use mounts), NestJS controllers, Next.js file routes,
                 process.env / import.meta.env reads, .env.example templates

    Python needs nothing extra. Java / JavaScript / TypeScript / YAML need the
    parsers listed at the top of this file: `uv run --script` installs them, or
        pip install tree-sitter tree-sitter-java tree-sitter-javascript \\
                    tree-sitter-typescript pyyaml

Usage (from the folder of the project you are checking):
    uv run --script <path>/spec_drift.py --docs docs/spec.md --src . --dry-run    # pairs only
    uv run --script <path>/spec_drift.py --docs docs/spec.md --src . --draft-map map.json
    uv run --script <path>/spec_drift.py --map map.json --src . --out drift.json
"""
from __future__ import annotations

import argparse
import ast
import binascii
import bisect
import codecs
import contextlib
import functools
import heapq
import importlib
import io
import hashlib
import json
import locale
import math
import os
import re
import shutil
import sys
import tempfile
import textwrap
import time
import tokenize
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import local as _threading_local
from typing import Callable

API = "https://api.typesafe.ai/v1/systemone"
MODEL = "jev-1.13.0"           # pinned, never an alias
ACT_ABOVE = 0.905              # off-grid: values are rounded to 2dp
# Passing a claim as clean is the dangerous direction: a wrong "clean" hides drift
# silently, a wrong DRIFT costs someone a minute. So clean needs 3 sigma of headroom
# over the act line (sigma 0.0273 = p95 spread of confidence across identical calls).
# Found on a real project: a drifted claim answered "accurate" at 0.87-0.94 over 8
# identical calls - it passed as clean in 4 of them with a 0.905 line.
CLEAN_ABOVE = 0.987
SAMPLES = 3                    # asks for a claim the first answer did not settle (1 = never re-ask)
AGREE_FLOOR = 0.85             # every sample must be at least this confident to decide by agreement
REASK_ORDER = "rotate-v1"     # re-asks see each choice's options in another order (presented); in every cache key
MAX_CODE_CHARS = 2_600         # keep state small; accuracy falls with clutter
MAX_FILE_BYTES = 1_500_000     # bigger than this is generated or vendored

DEFAULT_IGNORE = [".venv", "venv", "node_modules", ".git", "build", "dist", "__pycache__",
                  ".gradle", "target", ".next", ".nuxt", ".svelte-kit", ".turbo", "coverage",
                  ".idea", ".mypy_cache", ".pytest_cache", ".tox", "bower_components",
                  ".claude", ".agents", ".cursor"]         # agent tooling and worktree copies, not product code
HTTP_VERBS = ("get", "post", "put", "delete", "patch", "options", "head")


# ─────────────────────────────────────────────────────────── 1. what we index

class Symbol:
    """A named piece of code a spec can talk about.

    `source` is rendered on first use: a 16,000-file repository has hundreds of
    thousands of symbols, and only the few that get paired are ever shown to
    the model.
    """
    __slots__ = ("name", "kind", "file", "line", "value", "_source", "_loader", "_raws")

    def __init__(self, name: str, kind: str, file: str, line: int, source: str | None = None,
                 value: str = "", loader: Callable[[], str] | None = None,
                 raws: dict[str, KeyMaterial | None] | None = None):
        self.name, self.kind, self.file, self.line, self.value = name, kind, file, line, value
        self._source, self._loader = source, loader
        self._raws = dict(raws) if raws is not None else None

    @property
    def source(self) -> str:
        if self._source is None:
            stack = _RENDERING.__dict__.setdefault("stack", [])
            raws = dict(self._raws or {})
            stack.append(raws)
            try:
                self._source = _head(self._loader() if self._loader else "")
            except Exception as e:  # noqa: BLE001 - a broken render must not stop a run
                self._source = f"(source unavailable: {type(e).__name__})"
            finally:
                stack.pop()
            if self.file:
                raws.setdefault(self.file, None)
            self._raws = raws
        if stack := getattr(_RENDERING, "stack", None):      # a symbol rendered inside another's source
            _add_raws(stack[-1], self.raws)
        return self._source

    @property
    def raws(self) -> dict[str, KeyMaterial | None]:
        """The files whose text went into `source` (this symbol's own, and those of the symbols it shows: a route's
        handler, a composite's parts), each with the key material of the text the render read (see key_material),
        or None (not known: build_state reads the file): build_state hides it in this symbol's part of the code (see
        scrub_key_material)."""
        if self._raws is None:
            return {self.file: None} if self.file else {}
        return self._raws

    @source.setter
    def source(self, value: str) -> None:
        self._source = _head(value)

    def __repr__(self) -> str:
        return f"Symbol({self.kind} {self.name} @ {self.file}:{self.line})"


_RENDERING = _threading_local()          # per thread: the files read by the symbols being rendered, innermost last


def _add_raws(into: dict, raws: dict) -> None:
    """Each file of `raws` into `into`, with what is known of it when `into` does not know that yet."""
    for f, text in raws.items():
        if into.get(f) is None:
            into[f] = text


def _note_read(path: str, text: str | bytes) -> None:
    """A render read `path` as `text`: the symbol being rendered keeps its key material (see Symbol.raws), never the
    text itself. The text of a file's symbols is one object (the parsed file's), so its material is found once, not
    once for each symbol (see _NOTED)."""
    if stack := getattr(_RENDERING, "stack", None):
        if (seen := _NOTED.get(id(text))) is None or seen[0] is not text:
            if isinstance(text, bytes):
                material = _text_material(text.decode("utf-8", "replace")) if b"PRIVATE KEY" in text else NO_MATERIAL
            else:
                material = _text_material(text)
            try:
                while len(_NOTED) >= _NOTED_KEPT:
                    _NOTED.pop(next(iter(_NOTED)), None)
            except RuntimeError:            # (another thread changed it: it is only a cache)
                pass
            _NOTED[id(text)] = seen = (text, material)
        stack[-1][path] = seen[1]


# the key material of the last texts renders read, by the text object (kept with it, so its id stays its own)
_NOTED: dict[int, tuple[str | bytes, "KeyMaterial"]] = {}
_NOTED_KEPT = 16


# (resolved file, name) -> Symbol. A map entry names its file, so lookups must
# honour it: `A.java:Foo.get` must never resolve to `B.java`'s `Foo.get`.
_BY_FILE: dict[tuple[str, str], Symbol] = {}
_BY_NAME: dict[str, list[Symbol]] = {}      # every symbol by name, across files
_ROUTES: dict[str, list[Symbol]] = {}       # normalised path -> handlers (Symbol.value = verb)
_CONFIG: dict[str, Symbol] = {}             # canonical key -> definitions and uses
_NOTES: list[str] = []

# collected during indexing, resolved once every file has been read
_CFG: dict[str, dict] = {}
_PENDING: list[dict] = []                   # routes whose prefix or handler needs other files
_EDGES: list[tuple[tuple[str, str], tuple, str]] = []   # (parent router, child ref, mount prefix)
_LOCAL_PREFIX: dict[tuple[str, str], str] = {}
_BINDINGS: dict[str, dict[str, tuple]] = {}  # file -> imported name -> ("module"|"default"|"attr", file[, name])
_DEFAULT_EXPORT: dict[str, str] = {}         # file -> variable exported as default / module.exports
_JAVA_CONST: dict[str, str] = {}             # "Paths.ORDERS" and "ORDERS" -> string literal
_JAVA_IMPLEMENTS: dict[str, list[str]] = {}  # interface -> implementing classes
_NEST_PREFIX: list[str] = []


def _reset() -> None:
    for d in (_BY_FILE, _BY_NAME, _PY_BY_TAIL, _ROUTES, _CONFIG, _CFG, _LOCAL_PREFIX, _BINDINGS, _DEFAULT_EXPORT,
              _JAVA_CONST, _JAVA_IMPLEMENTS):
        d.clear()
    for lst in (_NOTES, _PENDING, _EDGES, _NEST_PREFIX):
        lst.clear()


def _register(syms: dict[str, Symbol], sym: Symbol, bare: bool = True, merge: bool = False) -> Symbol:
    """Index a symbol by (file, name); first one wins, except overloads, which merge."""
    key = (str(Path(sym.file).resolve()), sym.name)
    prev = _BY_FILE.get(key)
    if prev is not None:
        if merge and sym.kind == "function":
            a, b = prev._loader, sym._loader
            prev._loader = (lambda a=a, b=b: (a() if a else "") + "\n\n" + (b() if b else ""))
            prev._source = None
        return prev
    _BY_FILE[key] = sym
    _BY_NAME.setdefault(sym.name, []).append(sym)
    if bare:
        syms.setdefault(sym.name, sym)
    return sym


@functools.lru_cache(maxsize=None)
def _is_test(file: str) -> bool:
    f = Path(file).as_posix()
    name = f.rsplit("/", 1)[-1]
    stem = name[:name.rfind(".")] if name.rfind(".") > 0 else name
    return ("/src/test/" in f or "/tests/" in f or "/test/" in f or "/__tests__/" in f
            or name.startswith("test_") or ".test." in name or ".spec." in name
            or stem.endswith(("Test", "Tests", "IT", "_test", "Spec")))


# ───────────────────────────────────────────── 1a. text helpers and redaction

C_FAMILY = {".java", ".kt", ".kts", ".scala", ".groovy", ".ts", ".tsx", ".mts", ".cts", ".js",
            ".jsx", ".mjs", ".cjs", ".go", ".cs", ".c", ".h", ".cc", ".cpp", ".hpp", ".rs", ".swift"}
JS_SUFFIXES = {".js", ".jsx", ".mjs", ".cjs"}
TS_SUFFIXES = {".ts", ".tsx", ".mts", ".cts"}
TREE_SITTER = {".java": ("Java", "tree-sitter-java", "tree_sitter_java", "language"),
               **{s: ("JavaScript", "tree-sitter-javascript", "tree_sitter_javascript", "language")
                  for s in JS_SUFFIXES},
               **{s: ("TypeScript", "tree-sitter-typescript", "tree_sitter_typescript", "language_typescript")
                  for s in (".ts", ".mts", ".cts")},
               ".tsx": ("TypeScript", "tree-sitter-typescript", "tree_sitter_typescript", "language_tsx")}
UNINDEXED = (C_FAMILY | {".rb", ".php"}) - set(TREE_SITTER)


_RUST_CHAR = re.compile(r"'(?:[^'\\\n]|\\(?:[nrt0\\'\"]|x[0-9a-fA-F]{2}|u\{[0-9a-fA-F]{1,6}\}))'")


_RUST_RAW = re.compile(r'b?r(#*)"')
_WORD_CHAR = re.compile(r"\w")


def mask_c_family(text: str, strings: bool, rust: bool = False) -> str:
    """Blank out comments (and, if `strings`, string contents), keeping every
    newline and offset so braces and line numbers still line up. Used where no
    parser is available; tree-sitter languages use their real comment nodes.
    In Rust a lone ' starts a lifetime or label (&'static, 'outer:), not a char.
    """
    out = list(text)
    i, n = 0, len(text)

    def blank(a: int, b: int) -> None:
        for k in range(a, b):
            if text[k] != "\n":
                out[k] = " "

    while i < n:
        two = text[i:i + 2]
        if two == "//":
            j = text.find("\n", i)
            j = n if j < 0 else j
            blank(i, j); i = j
        elif two == "/*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j); i = j
        elif text.startswith('"""', i):          # Java text block
            j = text.find('"""', i + 3)
            j = n if j < 0 else j + 3
            if strings:
                blank(i + 3, max(i + 3, j - 3))
            i = j
        elif text[i] == "`":                     # JS template literal, Go raw string: may span lines
            j = i + 1
            while j < n and text[j] != "`":
                j += 2 if text[j] == "\\" else 1
            j = min(j + 1, n)
            if strings:
                blank(i + 1, max(i + 1, j - 1))
            i = j
        elif rust and text[i] in "br" and (m := _RUST_RAW.match(text, i)) and not (i and _WORD_CHAR.match(text[i - 1])):
            end = '"' + m.group(1)               # r"..", r#".."#, br##".."##: no escapes, may span lines
            j = text.find(end, m.end())
            j = n if j < 0 else j + len(end)
            if strings:
                blank(m.end(), max(m.end(), j - len(end)))
            i = j
        elif rust and text[i] == "'" and not _RUST_CHAR.match(text, i):
            i += 1                               # a lifetime or loop label
        elif text[i] in "\"'":
            q, j = text[i], i + 1
            while j < n and text[j] != q and (rust or text[j] != "\n"):     # a Rust string may span lines
                j += 2 if text[j] == "\\" else 1
            j = min(j + 1, n)
            if strings:
                blank(i + 1, max(i + 1, j - 1))
            i = j
        else:
            i += 1
    return "".join(out)


def tidy(src: str) -> str:
    """Drop the blank lines comment-stripping leaves behind, then dedent."""
    lines, blank_run = [], 0
    for line in src.split("\n"):
        line = line.rstrip()
        blank_run = blank_run + 1 if not line else 0
        if blank_run <= 1:
            lines.append(line)
    return textwrap.dedent("\n".join(lines)).strip("\n")


_SECRET_NAME = re.compile(r"pass(?:word|wd|phrase)|(?-i:(?<![A-Za-z])(?:[Pp]ass|PASS)(?![a-z])|(?<=[a-z0-9])Pass(?![a-z]))|secret|token|api[-_.]?key|private[-_.]?key|"
                          r"credential|access[-_.]?key|signing[-_.]?key|client[-_.]?secret|(?:^|[-_.])key$|dsn$", re.I)
# A name holding a secret word. (?<!...) starts matches only at a name's start: same matches, linear time.
_SECRET_VAR = (r"""(?<![\w.\-])[\w.\-]*(?:pass(?:word|wd|phrase)|(?-i:(?<![A-Za-z])(?:[Pp]ass|PASS)(?![a-z])|(?<=[a-z0-9])Pass(?![a-z]))|secret|token|api[-_.]?key|private[-_.]?key|"""
               r"""credential|access[-_.]?key)[\w.\-]*""")
# A declared string type: str, Optional[str], Dict[str, list[str]], &'static str, String?, SecretStr, str | None
_DECLARED_TYPE = r"""[\w.]+(?:\[(?:[^\[\]\n]|\[[^\[\]\n]{0,40}\]){0,60}\]|<(?:[^<>\n]|<[^<>\n]{0,40}>){0,60}>)?\??"""
_SECRET_LITERAL = re.compile(
    # the name (a C array, `char password[PW_LEN + 1] = "..."`, never `map['key']` or `x[i]`), then `=`, `:`, `=>`
    # or Go's `:=` - the only form in which a quote may close the name: `"password": "..."`
    r"""((?:""" + _SECRET_VAR + r"""(?:\[(?-i:[\dA-Z_ +]{0,24})\])?["']?\s*(?::=|:|=>|=)"""
    # or a string type, then `=` (not `==`), only where a declaration or a parameter starts - never after `case`,
    # `if` or `for`, or inside a tag: `password: str = "..."`, `f(a, password: str = "...")`,
    # `const token: &'static str = "..."`, `val secret: String? = "..."`. A string type is a name that ends in str
    # or string (SecretStr, StrictStr), not any name holding those letters: a value of another type is not a secret
    # (`password: HashStrategy = "bcrypt"`, an enum); or a bare qualifier that names no type at all:
    # `SECRET_KEY: Final = "..."`, `typing.Final`, `ClassVar`, `Any`, TypeScript's `any`;
    r"""|(?:^[ \t]*|[(,;{][ \t]*|\b(?:let|const|val|var|static|final|pub|private|public|protected|readonly|export|mut)"""
    r"""[ \t]+)""" + _SECRET_VAR + r"""[ \t]*:[ \t]*(?=[^=\n]{0,160}?(?:str|string)\b"""
    r"""|(?:typing\.)?(?-i:Final|ClassVar|Any|any)[ \t]*=)"""
    r"""&?(?:'\w+[ \t]+)?""" + _DECLARED_TYPE
    + r"""(?:[ \t]*\|[ \t]*""" + _DECLARED_TYPE + r""")*[ \t]*=(?!=)"""
    # or Go's `var password string = "..."`, at the start of a line (`ErrWeakPassword ErrorCode = ...` is an enum)
    r"""|^[ \t]*(?:(?:var|const)[ \t]+)?""" + _SECRET_VAR + r"""[ \t]+string[ \t]*=(?!=))\s*"""
    # a string prefix: b"...", u"...", C/C++'s L"..." and u8"...", C#'s @"...", r"..." when it holds no `\`, `(`
    # or `[` (else it is a pattern: `token_pattern=r"(?u)\b\w\w+\b"`), and f"..." and C#'s $"..." (also $@, @$)
    # when it holds no `{` (else it is code); in a C# verbatim string (@, $@, @$) `""` is a quote inside the value
    r"""(?:[bBuU](?=["'])|(?-i:L|u8)(?=["'])|@(?=")|\$(?="[^"{\n]*")|(?:\$@|@\$)(?="(?:[^"{\n]|"")*"(?!"))"""
    r"""|(?:[rR][bB]?|[bB][rR])(?="[^"\\(\[\n]*"|'[^'\\(\[\n]*')"""
    r"""|[fF](?="[^"{\n]*"|'[^'{\n]*')|(?:[fF][rR]|[rR][fF])(?="[^"{\\(\[\n]*"|'[^'{\\(\[\n]*'))?)"""
    # the value; one word may hold one quote of another kind, after its first character: `"p'ssw0rd"`,
    # `"hunter22'"` (never code, `'pw: "' + p + '"'`, JSON, `'{"user":"bob"}'`, or a shell's `'"${PW}"'`);
    # after a verbatim prefix, the value goes on past each `""` to the closing quote: `@"hunter""22"`
    r"""(["'`])((?<=@")(?:[^"\n]|""){4,}(?=")|(?<=@\$")(?:[^"\n]|""){4,}(?=")|[^"'`\n]{4,}|(?=(?:[^\s"'`]|(?!\2)["'`]){4})[^\s"'`]+(?!\2)["'`][^\s"'`]*)\2""",
    re.I | re.M)
# `password=...` inside a value: a JDBC URL (`?user=app&password=...`, `;password=...`), an ADO.NET connection
# string (`Server=db;Password=...;`) or libpq's (`host=db user=app password=... dbname=x`). Only after `?`, `&`,
# `;` or a quote, or after another `name=value` and a space (also `Server=db; Password=...`), with no space around
# `=`; that value has no space, `=`, `;`, `&` or quote and does not end in `,`, `(` or `)` (`Data Source=db,1433; `),
# or is one word in parentheses (`Server=(local); `) or single-quoted (libpq's `dbname='app' `) - never a keyword
# argument (`f(host=h, password=pw)`), a statement (`x=f(a); password=pw`), code in a string
# (`"password = request.form[...]"`) or `password=>...`. One value: ODBC's brace-quoted value with a `;` in it,
# spaces, `&`, `'`, backticks and `\"` included (`PWD={Str0ng;Pass}`; a raw `{` cuts it), and a value in escaped
# quotes, which may hold `;`, spaces, the other quote, backticks and ADO.NET's doubled quote (`Password=\"...\"`,
# `\"Hunt\"\"er\"`; never the code that builds them with its own quote: `"password=\"" + pw + "\""`)
_SECRET_PARAM = re.compile(r"""((?:[?&;"'`]|(?<![\w.\-])\w+=(?:'[^'\n]*'|\([^\s=;&"'`()]*\)|[^\s=;&"'`]+(?<![,()]))"""
                           r""";?[ \t]+)(?:password|passwd|pwd)=)(?![=>])"""
                           r"""(\\(["'])(?:[^"'\\\n]|(?!\3)["']|\\\3\\\3|\\(?!\3)[^\n]){4,}\\\3"""
                           r"""|\{(?:[^\n"{};]|\\"|\}\})*;(?:[^\n"{}]|\\"|\}\})*\}|[^\s&;"'`]{4,})""", re.I)
# such a value is kept only when the whole of it is a placeholder: `{pw}`, `{{pw}}`, `<password>`, `%s`, `%(pw)s`,
# `%2$s`, `%v`, `%DB_PASS%`, `$1`, a variable (`$DB_PASS`, `$password`, `$cfg->pw`, `$env:DB_PASS`, Perl's
# `$ENV{DB_PASS}`), `$(DB_PASS)`, PowerShell's `$($env:DB_PASS)`, Ruby's and Elixir's `#{pw}`, Swift's `\(pw)`,
# Ruby's `%{pw}` and `%<pw>s`, a mask (`*****`) or a regular expression's group
# (`(.*)`, `(\S+)`, `(?P<pw>[^&]+)`, cut at the `&`: `(?P<pw>[^`, or at an escaped quote: `([^\`),
# each also with `\n`, `\r` or `\t` after it (`f"password={pw}\n"`) and then `,`, `)`, `.` or `:`
# (`password=***, host=db`); never a password that only starts with one of those characters
# (`%40dm1n%21x`, `$uperS3cret!`, `*Hunter22*`, `@dmin2024`, `([Hunt3r!`)
_REGEX_ATOM = r"(?:\.|\\\\?[A-Za-z]|\[(?:\\.|[^\]\\])+\])(?:(?:[*+?]|\{\d+(?:,\d*)?\})\??)?"
_REGEX_CLASS = r"\[(?=\^|[^\]]*?(?:\\.|[a-z]-[a-z]|[A-Z]-[A-Z]|\d-\d))(?:\\.|[^\]\\])+\]"
_PARAM_PLACEHOLDER = re.compile(
    r"(?:\{\{[^{}]*\}\}|\{[^{};]*\}|#\{[^{}]*\}|\\\([^()]*\)|%\{\w+\}|%<\w+>[sdrvqx]?|<[^<>]*>|%(?:\(\w+\)|\d+\$)?[-+# 0]*(?:[1-9]\d*)?(?:\.\d+)?[sdrvqx]|%[A-Za-z_]\w*%|\$\d+"
    r"|\$(?:(?i:env):)?[A-Za-z_]\w*(?:(?:\.|->)[A-Za-z_]\w*)*(?:\{\w+\})?|\$\([\w.\-]+\)"
    r"|\$\(\$(?:(?i:env):)?[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\)|\*+)(?:\\[nrt])*[,).:]*"
    rf"|\((?:\?(?:P?<\w+>|:))?(?:{_REGEX_ATOM})+\)[*+?]?(?:\$|\\\\?[A-Za-z][*+?]?)*\\?[,).:]*"
    rf"|\((?:\?(?:P?<\w+>|:))?(?:{_REGEX_ATOM})*\[\^(?:\\\\?[A-Za-z])*\\?"
    # or a regular expression with no group that ends in an escape or a class with a quantifier: `password=\\w+`,
    # `[A-Za-z0-9]+`; the class must hold a range, an escape or a leading `^`, as a password in brackets does not
    rf"|(?:{_REGEX_ATOM})*(?:\\\\?[A-Za-z]|{_REGEX_CLASS})(?:[*+?]|\{{\d+(?:,\d*)?\}})\??\\?[,).:]*")
# or when a quote or a space cut the value inside a `{...}`, a `#{...}`, a `<...>` or a shell's `$(...)` whose closer
# follows on the line: `password={os.environ['PW']}`, `password=#{ENV['PW']}`, `Password=<your password>;`,
# `password=$(cat /run/secrets/pw)`; never when a `;` or `&` cut it (`PWD={Hunt3r;`, `password=<Hunt3r&ssl=1`)
_PARAM_OPENED = re.compile(r"#?\{\{?[^{}]*|<[^<>]*|\$\([\w.\-]*")
_PARAM_CLOSER = {"{": re.compile(r"[^\n{}]*\}"), "#": re.compile(r"[^\n{}]*\}"), "<": re.compile(r"[^\n<>]*>"),
                 "$": re.compile(r"[^\n()]*\)")}
# a PEM private key, or an armored PGP one (`-----BEGIN PGP PRIVATE KEY BLOCK-----`), from its BEGIN to the next END
_PEM_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----|"
                      r"-----BEGIN [A-Z ]*PRIVATE KEY BLOCK-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY BLOCK-----")
# what may stand between a PEM key's BEGIN and END where the key itself is written: base64 (with a run of 20 or more
# of its characters), header lines (`Proc-Type: 4,ENCRYPTED`), quotes, `\n` escapes, XML's `&#10;` and `&#xD;` line
# breaks and the `+`, `\`, `.` or `,` that join literals, C#'s and Objective-C's `@` before a literal's quote
# (`@"..." + @"..."`, `@"..." @"..."`); `=` only as padding. In a PGP block also its checksum
# (`=AbCd`: `=` before four base64 characters, after a space, a line's start or a quote) and a `Version:` or
# `Comment:` line: whole from the line's start, a quote or a joining `+`, `.`, `,` and a quote that starts it, or
# after a `\n` escape up to the next escape or quote (taken once, so the time stays linear)
_PEM_WRITTEN = re.compile(r"""(?=[\s\S]*?[A-Za-z0-9+/]{20})"""
                          r"""(?:[A-Za-z0-9+/\s"'`\\,.\-]|&\#(?:0*1[03]|x0*[aAdD]);|@(?=")|(?<=[A-Za-z0-9+/=])="""
                          r"""|(?<=[\s"'`])=(?=[A-Za-z0-9+/]{4}(?![A-Za-z0-9+/=]))"""
                          r"""|(?m:^)(?=([ \t]*(?:[+.,][ \t]*)?["'`]?(?:Version|Comment):[^\n]*))\1"""
                          r"""|(?<=\\n)(?=((?:Version|Comment):[^\n\\"'`]*))\2"""
                          r"""|(?:(?<=Proc-Type)|(?<=DEK-Info)):)*""")
# Code that builds a key from a name: its BEGIN marker's literal closes right after the marker (after line breaks),
# and a name stands outside the literals before the one that opens the END marker's
# (`"-----BEGIN ...\n" + privateKeyBase64Encoded + "\n-----END ..."` is code that builds a key, as 1.7.8 read it)
_PEM_PREFIX = r"(?:[rRbBuUfFL]{1,2}|u8|[@$])"
_PEM_LITERAL = re.compile(r'@"(?:""|[^"])*"|' + _PEM_PREFIX + r'?(?:"""[\s\S]*?"""|' + r"'''[\s\S]*?'''|"
                          + r'"(?:\\.|[^"\\\n])*"|' + r"'(?:\\.|[^'\\\n])*'|`[^`]*`)")


def _written_between(text: str, a: int, b: int) -> bool:
    """What stands between a BEGIN marker's end at `a` and an END marker at `b` is a key written as one (see
    _PEM_WRITTEN and _PEM_LITERAL)."""
    if not _PEM_WRITTEN.fullmatch(text, a, b):
        return False
    inner = text[a:b]
    # line breaks and any escapes (`\n`, `\\n`, `\x0a`, `\u000a`, `\U0000000a`, `\012`, `\xA`, `\u{a}`) may close
    # the BEGIN marker's literal; an escaped backslash and an octal digit are each read one way (linear time)
    if not (q := re.match(r"(?:\\\\|\\{1,2}(?:[xuUN]\{[^}\n]*\}|[xuU][0-9a-fA-F]+|[0-7]{1,3}|[^\s\\0-7])|\s)*"
                          r"([\"'`])", inner)):
        return True                                                 # its literal goes on: a key
    if (close := max(inner.rfind(c) for c in "\"'`")) < q.end():
        return False                                    # no literal holds the END: raw text, not this BEGIN's key
    inner = inner[q.end():close]                        # up to the quote that opens the END's literal
    left = re.sub(r"(?<![\w$])" + _PEM_PREFIX + "$", "", _PEM_LITERAL.sub("", inner).rstrip())   # (its prefix)
    return not re.search(r"[A-Za-z0-9_$]", left)


_SECRET_SHAPES = [re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[0-9A-Za-z]{8,}"),     # Stripe
                  re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat)_[0-9A-Za-z_]{20,}"),     # GitHub
                  re.compile(r"\bxox[abprs]-[0-9A-Za-z-]{10,}"),                          # Slack
                  re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),                               # Google
                  re.compile(r"\bsk-(?:ant-|proj-)?[0-9A-Za-z_\-]{20,}"),                 # OpenAI / Anthropic
                  re.compile(r"://[^/\s:@]+:[^/\s@]+@"),                                   # user:password@ in URLs
                  re.compile(r"eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}"),
                  re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
                  _PEM_KEY,                           # each kind's pairs merged (see redact)
                  re.compile(r"\bgl(?:pat|dt|rt|ptt|cbt|imt|soat|ft|oas)-[0-9A-Za-z_\-]{20,}"),   # GitLab
                  re.compile(r"\bnpm_[0-9A-Za-z]{36}\b"),                                  # npm
                  re.compile(r"\bpypi-[0-9A-Za-z_\-]{50,}"),                              # PyPI
                  re.compile(r"https://hooks\.slack\.com/services/[0-9A-Za-z/]{20,}"),    # Slack webhook
                  re.compile(r"\bhv[sb]\.[0-9A-Za-z_\-]{24,}")]                           # HashiCorp Vault


def redact(text: str) -> str:
    """Remove secret-looking values before anything is sent to the API.

    A spec check never needs a real password. Placeholders like `${DB_PASSWORD}`
    reveal nothing and are kept - they are often what the claim is about. A default
    written into one (`${DB_PASSWORD:hunter2}`) or text next to one is not kept.
    """
    # a PEM private key first: a secret-named variable's rule would take its BEGIN line alone, and the shape would
    # then not see the key (`PRIVATE_KEY = "-----BEGIN ...\n" \` and its other lines as joined literals); only a
    # key written as one (see _written_key), never code between a BEGIN and an END marker string
    text = _hide_written_keys(text)
    if "\ufeff" in text:
        text = _hide_marked_keys(text)
    # a line that starts with a byte-order mark (line 1 of a file, also after build_state's `# file:line` head) is
    # read as the line after it, and the mark kept: these rules keep every line where it was
    lines = text.split("\n") if "\ufeff" in text else []
    marks = {k: line[:len(line) - len(line.lstrip("\ufeff"))] for k, line in enumerate(lines) if line[:1] == "\ufeff"}
    sent = _redact_secret_values("\n".join(line.lstrip("\ufeff") for line in lines)).split("\n") if marks else []
    if len(sent) == len(lines) and marks:
        text = "\n".join(marks.get(k, "") + line for k, line in enumerate(sent))
    else:
        text = _redact_secret_values(text)
    for pat in _SECRET_SHAPES:
        if pat is _PEM_KEY:                 # each kind's pairs (1.7.8's PEM pairs, PGP blocks) merged, as one pass
            text = _hide_spans(text, [(a, b) for a, b, _, _ in _pem_spans(text, one_line=True, wide=True)])
        else:
            text = pat.sub(lambda m: "://<redacted>@" if m.group(0).startswith("://") else "<redacted>", text)
    return text


def _hide_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """`text` with each of these ranges (sorted, apart) as `<redacted>`."""
    out, i = [], 0
    for a, b in spans:
        out += [text[i:a], "<redacted>"]
        i = b
    return "".join(out) + text[i:]


# ── A private key whose marker cleaning removed (1.7.12)
# Cleaning runs before redact(): comments and docstrings are removed, and CI's change excerpt leaves out comment-only
# lines. A private key whose BEGIN or END marker stood in that text is then no longer paired, and its body could be
# sent. Cleaning and redact() stay exactly as 1.7.11 has them: every change to the text redaction reads sent something
# it had hidden (four review rounds of 1.7.11). Instead the key material of the text as written (key_material) is
# taken out of the outgoing text as its very last step (scrub_key_material). That step only puts `<redacted>` in place
# of whole runs of base64 characters: it adds nothing, moves nothing and is followed by nothing that reads the text,
# so it hides more and never less (a run shorter than `<redacted>` makes the text that much longer: a cap such as
# MAX_DIFF_CHARS is kept before this step). Key material is what redaction hides between a key's pair of markers
# there that holds key text and shows a key is there (see key_material, _KeyPair.evident); code between marker strings,
# marker names in sentences, hashes, pins, salts, tokens, a certificate's or a public key's base64 between markers
# with no key, and every name that also stands outside the key are no key, and are sent as 1.7.11 sends them.
_KEY_RUN = re.compile(r"[A-Za-z0-9+/]+=*")      # a run of base64 characters, its `=` padding with it
_LONG_RUN = 16          # material this long is hidden wherever it stands: whole, inside a longer run, or a piece of
_PIECE = 8              # ... this many characters or more cut from its start or its end (at a cap, at a line's end)
_EVIDENCE = 40          # a key's base64 line has this many characters or more (see _key_text) ...
_SHARE = 0.6            # ... and a key written as short pieces is 60% of what stands between its markers
_NEAR = 256             # how far along its line a marker is read (see _marker_kind): the work stays linear
# what may stand on a key's line besides the run itself: indentation, comment leaders, quotes, `\n` escapes, the
# joiners of literals, brackets, a trailing backslash, a PGP checksum's `=`, a diff's mark, a margin's `|` (Kotlin's
# trimMargin, Scala's stripMargin)
_LINE_NOISE = frozenset(" \t\r\f\v\ufeff\"'`,.;()[]{}=*#\\-+/|")
_ANY_MARKER = re.compile(r"-----(?:BEGIN|END) [A-Z ]*PRIVATE KEY(?: BLOCK)?-----")
# an armored block that is no private key (a certificate, a public key, a CRL): its base64 is never key material
_ARMOR = re.compile(r"-----(BEGIN|END) ([A-Z0-9 ]{1,60})-----")
_ANY_ARMOR = re.compile(r"-----(?:BEGIN|END) [A-Z0-9 ]{1,60}-----")
# a line that opens a value: `K = (`, `char *k =`, `k: str = \`, `K = """`
_HEAD = re.compile(r"""(?:[=(\[+]|=\s*\{|\\|"{3}|'{3}|`)\s*$""")
# a key's header (a legacy encrypted key's `Proc-Type: 4,ENCRYPTED`, a PGP block's `Version: GnuPG v2`), also after a
# `\n` in a value; and with its value, in a literal
_ARMOR_HEADER = re.compile(r"(?:(?<=\\n)|\b)(Version|Comment|Hash|Charset|MessageID|Proc-Type|DEK-Info): ")
_HEADER_TEXT = re.compile(_ARMOR_HEADER.pattern + r"[^\\\"'`]*")
_ENCRYPTED = ("Proc-Type", "DEK-Info")
_ARMOR_HEADER_NAMES = ("Version", "Comment", "Hash", "Charset", "MessageID") + _ENCRYPTED
_STRING_PREFIX = frozenset(["r", "R", "b", "B", "u", "U", "f", "F", "L", "rb", "br", "Rb", "bR", "RB", "BR", "u8"])
# a word of a sentence (`see`, `Reads`), never base64 (`AbCd`, `AQAB`, `MIIEow...`)
_WORD = re.compile(r"(?<![A-Za-z0-9+/=\\])[A-Za-z][a-z]+(?![A-Za-z0-9+/=])")
_ESCAPE = re.compile(r"\\[nrt]")
_LINE_BREAK = re.compile(r"\n|\r(?!\n)")
_ASSIGNED = re.compile(r"\w\s*:?=\s*$|\w\s*:\s*$")         # `NAME = `, `name: `, `k := ` before a value
_VALUE_HEAD = re.compile(r"^\s*[\w.\-]+\s*[:=]\s*[|>]?[-+]?\s*")      # `key: `, `key = ` before a value
_DOC_OPEN = re.compile(r"[+\- ]?\s*[rRuUbB]?(?:\"\"\"|\'\'\')")
_DEF_LINE = re.compile(r"[+\- ]?\s*(?:async\s+)?(?:def|class)\s+\w+.*:\s*$")
_BARE, _CONST, _PROSE = 0, 1, 2         # how a marker stands on its line (see _marker_kind)
_LONG, _WHOLE = 1, 2                    # how a run has a key line's shape (see _KeyText.shaped)
# what shows a key between two markers (see _KeyPair.evident): a DER private key's first bytes (a SEQUENCE, then its
# version or an encryption's algorithm: PKCS#5's and PKCS#12's), OpenSSH's `openssh-key-v1`
_PBE_OIDS = (b"\x2a\x86\x48\x86\xf7\x0d\x01\x05", b"\x2a\x86\x48\x86\xf7\x0d\x01\x0c")
_OPENSSH_MAGIC = "b3BlbnNzaC1rZXktdjE"
_HEX = frozenset("0123456789abcdefABCDEF")
# a key's first line that is its header: right after the BEGIN in one literal, or first on its line (in a literal, after
# the name it is given to: `KEY = ("Proc-Type: 4,ENCRYPTED\n"`)
_HEADER_AFTER = re.compile(r"(?:\\[nr])+" + _ARMOR_HEADER.pattern)
_HEADER_LINE = re.compile(r"[\s|+]*(?:(?:[\w$.*\[\]]+\s+)*[\w$.*\[\]]+\s*(?::\s*[\w.\[\]]+\s*)?[+:]?=\s*[(\[{]?\s*)?"
                          r"[rRbBuUfFL]{0,2}(?:\"{1,3}|'{1,3}|`)?(?:\\[nr])*" + _ARMOR_HEADER.pattern)
_PGP_CHECKSUM = re.compile(r"(?m)(?:^[+\- ]?[ \t]*[\"'`]?|\\n)=[A-Za-z0-9+/]{4}(?![A-Za-z0-9+/=])")    # `=AbCd`
_PEM_WIDTHS = (64, 76)                  # a PEM body's line (OpenSSL, PGP) and a MIME one
_APART = 5                              # values of one width standing apart that read as a key's lines (see _wrapped)
_JOINED = re.compile(r"(?:[\s\"'`+,.|]|\\[nr]?)*")      # what stands between the lines of one value: quotes, joiners
_DIGEST_NAME = re.compile(r"(?i)(?<![A-Za-z0-9])(?:sha|md)-?\d{1,3}[-:]$")     # `sha384-` before a digest's base64
_BASE64 = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")


@dataclass(frozen=True)
class KeyMaterial:
    """What scrub_key_material hides: the base64 runs of key text (see key_material), long ones (16 or more
    characters, hidden wherever they stand) and short ones (a key's last line, a literal piece, a PGP checksum:
    hidden only as a whole run on a line of its own, on or next to a line this hid a run on, or as a literal on a
    line that such literals make up most of); and the runs of the file outside its keys that a piece of a long one
    would hide (`P256_PREFIX = "MIGHAgEAMBMG..."`, a key's first characters as a constant): never hidden as a piece."""
    long: frozenset = frozenset()
    short: frozenset = frozenset()
    code: frozenset = frozenset()

    def __bool__(self) -> bool:
        return bool(self.long or self.short)

    @functools.cached_property
    def _index(self) -> tuple[dict, list, list]:
        starts: dict[str, set[int]] = {}         # a long run's first characters -> the lengths of the runs they start
        for k in self.long:
            starts.setdefault(k[:_LONG_RUN], set()).add(len(k))
        return starts, sorted(self.long), sorted(k[::-1] for k in self.long)

    def hides(self, run: str) -> bool:
        """`run` (a whole run of the outgoing text) is long material, holds one, or is a piece of 8 or more
        characters from one's start or end (and not a run that stands in the file outside its keys)."""
        if run in self.long:
            return True
        starts = self._index[0]
        if len(run) > _LONG_RUN and any(run[i:i + n] in self.long for i in range(len(run) - _LONG_RUN + 1)
                                        for n in starts.get(run[i:i + _LONG_RUN], ())):
            return True
        return run not in self.code and self._piece(run)

    def _piece(self, run: str) -> bool:
        if len(run) < _PIECE:
            return False
        _, ordered, backwards = self._index
        j = bisect.bisect_left(ordered, run)
        if j < len(ordered) and ordered[j].startswith(run):
            return True
        back = run[::-1]
        j = bisect.bisect_left(backwards, back)
        return j < len(backwards) and backwards[j].startswith(back)


NO_MATERIAL = KeyMaterial()


def _joined(found: list[KeyMaterial]) -> KeyMaterial:
    """The material of several texts read as one (a file's views, the files of one symbol)."""
    found = [m for m in found if m]
    if len(found) <= 1:
        return found[0] if found else NO_MATERIAL
    return KeyMaterial(*(frozenset().union(*(getattr(m, f) for m in found)) for f in ("long", "short", "code")))


def _runs(line: str, diff: bool) -> list[re.Match]:
    """The base64 runs of one line; in a diff, after its `+` or `-` mark."""
    return list(_KEY_RUN.finditer(line, 1 if diff and line[:1] in "+-" else 0))


def _noise_run(line: str, m: re.Match) -> bool:
    """A run that is part of a line's noise: `+` and `/` alone (joiners, `//`, `+=`), an escape's letter (`\\n"`), a
    string's prefix (`b"`, `u8"`)."""
    r = m.group()
    if not r.rstrip("=").strip("+/"):
        return True
    if len(r) == 1 and r in "nrt" and line[m.start() - 1:m.start()] == "\\":
        return True
    return r in _STRING_PREFIX and line[m.end():m.end() + 1] in ("\"", "'", "`")


def _body_run(line: str, runs: list[re.Match]) -> re.Match | None:
    """The one run of a line that holds nothing else but noise (see _LINE_NOISE): a key's line as written in a file,
    in a string literal or in a diff; never a name a value is given to (`TESTKEY = (`, `k: str = \\`)."""
    real = [m for m in runs if not _noise_run(line, m)]
    if len(real) != 1:
        return None
    i = 0
    for m in runs:
        if any(c not in _LINE_NOISE for c in line[i:m.start()]):
            return None
        i = m.end()
    if not all(c in _LINE_NOISE for c in line[i:]):
        return None
    after = line[real[0].end():].lstrip(" \t")
    return None if after[:1] in ("=", ":") and after[:2] != "==" else real[0]


_QUOTE_OR_ESCAPE = ("\"", "'", "`", "\\")


def _literal_run(line: str, m: re.Match, first: int, last: int) -> bool:
    """`m` is a string literal's whole text, one of its lines between `\\n` escapes (`"\\nMIIE...\\n"`: the escape's
    letter starts the run), or the first or the last line of one that goes on over lines (`r"MIIE...`, a template,
    a text block); a PGP checksum's `=` before it (`"=AbCd\\n"`). (first, last: where the line's text starts, and
    where it ends before blanks and trailing backslashes.)"""
    a = m.start() - (line[m.start() - 1:m.start()] == "=")
    left = line[a - 1:a] in _QUOTE_OR_ESCAPE
    right = line[m.end():m.end() + 1] in _QUOTE_OR_ESCAPE
    return left and (right or m.end() >= last) or right and a <= first


def _bounds(line: str) -> tuple[int, int]:
    """Where a line's text starts (after a margin's `|`: Kotlin's trimMargin, Scala's stripMargin), and where it ends
    before blanks and trailing backslashes (see _literal_run)."""
    return len(line) - len(line.lstrip().lstrip("|")), len(line.rstrip(" \t\r\\"))


def _comment_at(line: str, i: int = 0) -> int:
    """Where the comment on a line starts (`#`, `//`, `/*` outside quotes and never inside a run of base64, or a
    block comment's `*` or `--` that starts the line), or its length: cleaning removes what stands there, so its
    words are never code."""
    j = len(line) - len(line[i:].lstrip(" \t\ufeff"))
    if line[j:j + 1] == "*" or line.startswith(("--", "<!--"), j):
        return j
    q, n, k = "", len(line), j
    while k < n:
        c = line[k]
        if q:
            if c == "\\":
                k += 1
            elif c == q:
                q = ""
        elif c in "\"'`":
            q = c
        elif c == "#" or c == "/" and line[k + 1:k + 2] in ("/", "*") and not (k > j and line[k - 1] in _BASE64):
            return k
        k += 1
    return n


def _marker_kind(line: str, x: int, y: int, comment: int) -> int:
    """How the marker at `x`-`y` of `line` stands there: _PROSE in a sentence (`# a file starts with -----BEGIN
    PRIVATE KEY-----`, a docstring that names it), _CONST as a string that holds it alone on a line of code that ends
    there, given to a name (`HEADER = "-----BEGIN PRIVATE KEY-----"`, a loader's constant), else _BARE: as a key's
    marker is written (alone in a comment, a docstring or on its line, or opening a value that goes on:
    `KEY = ("-----BEGIN ...-----\\n" +`; first in its comment, with a note after it: `# -----BEGIN ...-----  # nosec`,
    `(test only)`)."""
    if comment <= x:
        before = line[max(comment, x - _NEAR):x]
        if not before.strip(" \t#/*!:-<"):          # the comment starts with the marker: what follows is a note
            return _BARE
        near = before + " " + line[y:y + _NEAR]
        return _PROSE if _WORD.search(_ANY_ARMOR.sub(" ", near)) else _BARE
    left = line[max(0, x - _NEAR):x]
    q = max(left.rfind(c) for c in "\"'`")
    if q < 0:                               # on its line alone, in a text that goes on over lines (a docstring)
        near = _VALUE_HEAD.sub("", left) + " " + line[y:y + _NEAR]     # (`key: -----BEGIN ...`: a value)
        return _PROSE if _WORD.search(_ANY_ARMOR.sub(" ", near)) else _BARE
    right = line[y:min(len(line), comment, y + _NEAR)]
    e = min((p for p in (right.find(c) for c in "\"'`") if p >= 0), default=-1)
    inside = left[q + 1:] + " " + (right[:e] if e >= 0 else right)
    inside = _ANY_ARMOR.sub(" ", _ESCAPE.sub(" ", _HEADER_TEXT.sub(" ", inside)))
    # (quoted in a docstring: `"""It starts with "-----BEGIN ..."`)
    t = max(left.rfind('"""', 0, q), left.rfind("'''", 0, q))
    if len(_WORD.findall(inside)) > 1 or t >= 0 and _WORD.search(left[t + 3:q]):
        return _PROSE
    if e < 0 or inside.strip(" \t\r"):      # a value that goes on (a text block, a key on one line)
        return _BARE
    end = min(len(line), comment)           # (read from the line's end: the work stays linear in its markers)
    while end > y and line[end - 1] in " \t\r":
        end -= 1
    ends = line[end - 1:end] in ("+", ",", "(", "[", "{", "=", ".", "&", "|", "\\")     # (the line goes on)
    code = line[max(0, x - _NEAR):min(end, y + _NEAR)]
    shut = sum(code.count(c) for c in "([{") == sum(code.count(c) for c in ")]}")
    return _CONST if _ASSIGNED.search(left[:q]) and shut and not ends else _BARE


def _armored(raw: str) -> list[tuple[int, int]]:
    """Where each armored block that is no private key stands (`-----BEGIN CERTIFICATE-----` to its END), sorted."""
    spans, open_ = [], {}
    for m in _ARMOR.finditer(raw):
        name = m.group(2)
        if "PRIVATE" in name:
            continue
        if m.group(1) == "BEGIN":
            open_.setdefault(name, m.start())
        elif name in open_:
            spans.append((open_.pop(name), m.end()))
    return sorted(spans)


def key_material(raw: str, redacted: str | None = None, diff: bool = False) -> KeyMaterial:
    """The key material of `raw`, a text as written (before any cleaning; with diff, one file's lines of a diff).

    Its runs are base64 runs that redaction hides there (redact(raw) unless `redacted` is given, or what a cut that
    splits a key sends of it: _hide_keys), between a pair of markers (see _marker_pairs), never in an armored block
    that is no private key, with a key line's shape: the whole text of a string literal or of a line, or 40
    characters or more (see _KeyText.shaped). Between one pair, such runs on lines one after another make blocks (see
    _KeyPair). A pair holds key text where its blocks hold a key's lines or pieces as keys are written (see
    _KeyPair.strong), and counts only where it shows a key is there (see _KeyPair.evident: a key's bytes, its
    header, a marker in the key's own value, lines wrapped at a key's width; never hashes, digests, pins, salts,
    tokens or a public key alone; with a marker in a sentence or after a label, or a key written a statement per
    line, only the key's own bytes or header). In such a pair its key blocks, the blocks next to them that go on with
    the same code and a key's last line in a statement of its own (see _KeyPair.grow), and every key's base64 line
    are material; a run that also stands outside every such pair is code, not key.
    Only for a text that holds a private key's marker; a text that cannot be read this way (an error) has none: it
    is sent as 1.7.11 sends it."""
    if "PRIVATE KEY" not in raw or not (_PEM_BEGIN.search(raw) or _PEM_END.search(raw)):
        return NO_MATERIAL
    try:
        return _key_material(raw, redacted, diff)
    except Exception:  # noqa: BLE001 - never stops a send: the text goes as 1.7.11 sent it
        return NO_MATERIAL


_MATERIAL: dict[bytes, KeyMaterial] = {}      # key_material of a file's text as written, by a hash of the text itself
_MATERIAL_KEPT = 4096


def _text_material(raw: str) -> KeyMaterial:
    """key_material of a file's text as written, kept for the files a run reads again (by a hash of the text: a file
    rewritten with the same size and time is read anew, and no text is kept)."""
    if "PRIVATE KEY" not in raw:
        return NO_MATERIAL
    h = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).digest()
    if (m := _MATERIAL.get(h)) is None:
        m = key_material(raw)
        try:
            while len(_MATERIAL) >= _MATERIAL_KEPT:
                _MATERIAL.pop(next(iter(_MATERIAL)), None)
        except RuntimeError:            # (another thread changed it: it is only a cache)
            pass
        _MATERIAL[h] = m
    return m


def _key_material(raw: str, redacted: str | None, diff: bool) -> KeyMaterial:
    pairs, opened = _marker_pairs(raw)
    if not pairs:
        return NO_MATERIAL
    t = _KeyText(raw, diff, (redact(raw) if redacted is None else redacted, _hide_keys(raw)))
    if not t.hidden:
        return NO_MATERIAL
    keyed: list[tuple[int, int]] = []        # the pairs that hold key text, and their runs
    picked: set[str] = set()
    for p0, p1 in pairs:
        if (pair := _read_pair(t, p0, p1, (p0, p1) in opened)) is not None and (runs := pair.key_runs()):
            keyed.append((p0, p1))
            picked |= runs
    return t.material(keyed, picked)


def _marker_pairs(raw: str) -> tuple[list[tuple[int, int]], set[tuple[int, int]]]:
    """The pairs of markers key_material reads between, sorted: as redact()'s shape pairs them, and as it pairs them
    after the secret-value rules took their values, each from the last BEGIN of its kind before the END (a sentence
    or a marker string, then the key); and an outer BEGIN whose own END is missing (or misspelled) to the next BEGIN,
    also given apart (its key ends where the next one starts)."""
    kept, opened = set(), set()
    for p0, p1 in set(_key_pairs(raw)) | set(_key_pairs(_masked_values(raw)[0])):
        last = None
        begin = _PGP_BEGIN if _PGP_BEGIN.match(raw, p0) else _PEM_BEGIN_178
        for last in begin.finditer(raw, p0 + 1, max(p0 + 1, raw.rfind("-----END", p0, p1))):
            pass
        kept.add((last.start() if last is not None else p0, p1))
        if last is not None and last.start() > p0:
            kept.add((p0, last.start()))
            opened.add((p0, last.start()))
    return sorted(kept), opened


class _KeyText:
    """A text as key_material reads it: its lines (a lone carriage return ends one too), each line's base64 runs and
    where they stand, the runs that redaction hides there (`reds`: the text as redaction sends it, each way), and,
    when there are such runs, its markers, each with how it stands on its line (see _marker_kind), and its armored
    blocks that are no private key. Each line's comment, bounds and body run are read once, when asked."""

    def __init__(self, raw: str, diff: bool, reds: tuple[str, ...]):
        self.raw, self.diff, self.skip = raw, diff, 1 if diff else 0
        self.lines = lines = _LINE_BREAK.split(raw)
        self.runs = [_runs(ln, diff) for ln in lines]
        self.starts: list[int] = []                         # each line's offset
        self.at: list[int] = []                             # each run's offset, and its (line, run)
        self.found: list[tuple[int, re.Match]] = []
        i = 0
        for k, ln in enumerate(lines):
            self.starts.append(i)
            for m in self.runs[k]:
                self.at.append(i + m.start())
                self.found.append((k, m))
            i += len(ln) + 1
        seen: dict[str, int] = {}
        for _, m in self.found:
            seen[m.group()] = seen.get(m.group(), 0) + 1
        self.hidden: set[str] = set()
        for red in reds:
            shown: dict[str, int] = {}
            for ln in red.split("\n"):
                for m in _runs(ln, diff):
                    shown[m.group()] = shown.get(m.group(), 0) + 1
            self.hidden |= {r for r, n in seen.items() if n > shown.get(r, 0)}
        self._comments: dict[int, int] = {}
        self._headers: dict[int, bool] = {}
        self._bounds: dict[int, tuple[int, int]] = {}
        self._body: dict[int, re.Match | None] = {}
        if not self.hidden:
            return
        self.markers = [m.span() for m in _ANY_MARKER.finditer(raw)]
        self.begins, self.ends = [x for x, _ in self.markers], [y for _, y in self.markers]
        self.line_of = {x: bisect.bisect_right(self.starts, x) - 1 for x, _ in self.markers}
        self.kind: dict[int, int] = {}
        for x, y in self.markers:                           # (in a diff, the line after its mark)
            k = self.line_of[x]
            mark = self.mark(k)
            self.kind[x] = _marker_kind(lines[k][mark:], x - self.starts[k] - mark, y - self.starts[k] - mark,
                                        self.comment(k) - mark)
        self.marked: dict[int, int] = {}                    # the lines that hold a marker, each with how its markers
        for x, k in self.line_of.items():                   # stand there
            self.marked[k] = min(self.marked.get(k, _PROSE), self.kind[x])
        self.armor = _armored(raw)
        self.armor_at = [x for x, _ in self.armor]

    def mark(self, k: int) -> int:
        """Where line k's text starts: in a diff, after its mark."""
        return self.skip if self.lines[k][:1] in "+- " else 0

    def comment(self, k: int) -> int:
        """Where the comment on line k starts (see _comment_at)."""
        if k not in self._comments:
            self._comments[k] = _comment_at(self.lines[k], self.mark(k))
        return self._comments[k]

    def header(self, k: int) -> bool:
        """Line k holds a key's header (see _ARMOR_HEADER)."""
        if k not in self._headers:
            self._headers[k] = bool(_ARMOR_HEADER.search(self.lines[k]))
        return self._headers[k]

    def in_marker(self, k: int, x: int) -> bool:
        """The run at `x`, on line k, is a word of a marker (`RSA`, `PRIVATE`, `KEY`)."""
        return k in self.marked and (j := bisect.bisect_right(self.ends, x)) < len(self.markers) \
            and self.markers[j][0] <= x

    def in_armor(self, x: int) -> bool:
        """`x` stands in an armored block that is no private key (a certificate, a public key)."""
        return (j := bisect.bisect_right(self.armor_at, x) - 1) >= 0 and x < self.armor[j][1]

    def shaped(self, k: int, m: re.Match) -> int:
        """A hidden run with a key line's shape: _WHOLE, a literal's whole text or a line's; _LONG, 40 characters or
        more; else 0."""
        if m.group() not in self.hidden:
            return 0
        line = self.lines[k]
        if k not in self._bounds:
            self._bounds[k] = _bounds(line)
        if _literal_run(line, m, *self._bounds[k]):
            return _WHOLE
        if k not in self._body:             # (the line before its comment: `"...=="  # last line`; a comment's line
            c = self.comment(k)             # alone, for a long run: `# MIIE...`)
            self._body[k] = _body_run(line[:c], [r for r in self.runs[k] if r.end() <= c]) \
                or c <= self._bounds[k][0] and _body_run(line, self.runs[k])
        if self._body[k] is m:
            return _WHOLE if m.end() <= self.comment(k) or len(m.group()) >= _EVIDENCE else 0
        return _LONG if len(m.group()) >= _EVIDENCE else 0

    def material(self, keyed: list[tuple[int, int]], picked: set[str]) -> KeyMaterial:
        """The material of the runs `picked` in the pairs `keyed`, less every run that also stands outside all of
        those pairs (code, not key); with the runs outside them that a piece of a long one would hide (a constant that
        holds a key's first characters: code)."""
        if not picked:
            return NO_MATERIAL
        spans: list[list[int]] = []
        for p0, p1 in keyed:
            if spans and p0 <= spans[-1][1]:
                spans[-1][1] = max(spans[-1][1], p1)
            else:
                spans.append([p0, p1])
        firsts = [x for x, _ in spans]

        def inside(x: int, n: int) -> bool:
            return (j := bisect.bisect_right(firsts, x) - 1) >= 0 and x + n <= spans[j][1]
        outside = {m.group() for x, (_, m) in zip(self.at, self.found) if not inside(x, len(m.group()))}
        picked = picked - outside
        if not picked:
            return NO_MATERIAL
        material = KeyMaterial(frozenset(r for r in picked if len(r) >= _LONG_RUN),
                               frozenset(r for r in picked if len(r) < _LONG_RUN))
        return replace(material, code=frozenset(r for r in outside if len(r) >= _PIECE and material._piece(r)))


def _read_pair(t: _KeyText, p0: int, p1: int, opened: bool) -> "_KeyPair | None":
    """The pair of markers at `p0`-`p1` of `t` as _KeyPair reads it; None: no PEM pair (a PGP block's END stands
    in a PEM pair's place), a marker on no line, or no candidate run between them."""
    if not (begin := _PEM_BEGIN.match(t.raw, p0)):
        return None
    if opened:
        b = p1                              # (the next key's BEGIN)
    elif (b := t.raw.rfind("-----END", begin.end(), p1)) < 0:
        return None
    kb, ke = t.line_of.get(p0), t.line_of.get(b)
    kinds = (t.kind.get(p0, _PROSE), t.kind.get(b, _PROSE))
    if kb is None or ke is None:
        return None
    pair = _KeyPair(t, p0, begin.end(), b, kb, ke, kinds, opened)
    return pair if pair.cand else None


class _KeyPair:
    """What stands between one pair's markers, at `a`-`b` of a text (see key_material): on each line, its candidate
    runs (hidden runs with a key line's shape: `cand`; as a key's bytes, an escape's letter before a literal's line
    left out, `"\\nMIIE...`: `clean`; those that are a literal's whole text or a line's: `whole`) or the code it holds
    (a run of another shape, before the line's comment; a certificate's base64 is code too); the candidates after a
    digest's name, and where the first starts and the last ends; the blocks of lines the candidates make, and how
    each block stands next to the markers (see _next_to_marker)."""

    def __init__(self, t: _KeyText, p0: int, a: int, b: int, kb: int, ke: int, kinds: tuple[int, int], opened: bool):
        self.t, self.p0, self.a, self.b, self.kinds, self.opened = t, p0, a, b, kinds, opened
        self.pgp = bool(_PGP_BEGIN.match(t.raw, p0))
        self.cand: dict[int, list[str]] = {}
        self.code: dict[int, set[str]] = {}
        self.clean: dict[int, list[str]] = {}
        self.whole: dict[int, list[str]] = {}
        self.digests: set[str] = set()      # those after a digest's name (`sha384-`, `sha256:`), as SRI writes them
        self.span = (b, a)                  # where the first candidate starts, and where the last one ends
        for k, m in t.found[bisect.bisect_left(t.at, a):bisect.bisect_left(t.at, b)]:
            x = t.starts[k] + m.start()
            if t.starts[k] + m.end() > b or _noise_run(t.lines[k], m) or t.in_marker(k, x):
                continue
            in_armor = t.in_armor(x)
            if not in_armor and (shape := t.shaped(k, m)):
                self.cand.setdefault(k, []).append(r := m.group())
                self.span = (min(self.span[0], x), x + len(r))
                if t.lines[k][m.start() - 1:m.start()] == "\\" and r[0] in "nrt":
                    r = r[1:]
                self.clean.setdefault(k, []).append(r)
                if _DIGEST_NAME.search(t.lines[k], max(0, m.start() - 8), m.start()):
                    self.digests.add(r)
                if shape == _WHOLE:
                    self.whole.setdefault(k, []).append(r)
            elif in_armor or m.start() < t.comment(k) and not t.header(k):   # (`Version: GnuPG v2` is a PGP block's)
                self.code.setdefault(k, set()).add(m.group())
        if not self.cand:
            return
        # blocks: lines that hold candidates, one after another (lines of noise alone between them, as `)`), code on
        # the first alone; a marker's line that holds code too is a block by itself
        self.blocks: list[list[int]] = []
        self.apart = t.marked.keys() & self.code.keys()
        for k in sorted(self.cand):
            if self.blocks and k not in self.code and self.blocks[-1][-1] not in self.apart \
                    and not any(j in self.code or j in t.marked for j in range(self.blocks[-1][-1] + 1, k)):
                self.blocks[-1].append(k)
            else:
                self.blocks.append([k])
        dense = 0                           # the characters of code between the markers (comments left out)
        for k in range(kb, ke + 1):
            seg = t.raw[max(a, t.starts[k]):min(b, t.starts[k] + t.comment(k))]
            dense += len(seg) - sum(seg.count(c) for c in " \t\r\f\v﻿")
        dense -= sum(y - x for x, y in t.markers[bisect.bisect_left(t.begins, a):bisect.bisect_left(t.begins, b)]
                     if y <= b)
        self.total = sum(len(r) for rs in self.cand.values() for r in rs)
        self.most = self.total >= _SHARE * dense         # key text, most of it
        self.sides = [_next_to_marker(bl, self.code, t.marked, self.apart, t.lines, t.comment) for bl in self.blocks]
        self.size = [sum(len(r) for k in bl for r in self.cand[k]) for bl in self.blocks]
        self.keys = [sum(map(_key_text, self.runs(i))) for i in range(len(self.blocks))]
        self._named: list[set[str]] | None = None

    def runs(self, i: int) -> list[str]:
        """Block i's candidates."""
        return [r for k in self.blocks[i] for r in self.cand[k]]

    def between(self, i: int) -> bool:
        """Block i stands right between two markers, neither of them in a sentence."""
        return None not in self.sides[i] and _PROSE not in self.sides[i]

    def near(self, i: int) -> bool:
        """Block i stands right next to a marker written as a key's, or right between two markers."""
        return _BARE in self.sides[i] or self.between(i)

    def key_runs(self) -> set[str]:
        """The pair's key material, when it holds key text and shows a key is there; else nothing."""
        strong, strict = self.strong()
        if not strong or not self.evident(strong if strict else None):
            return set()
        self.grow(strong)
        return {r for i in strong for r in self.runs(i) if len(r) >= 4} \
            | {r for rs in self.cand.values() for r in rs if _key_text(r)}  # (every key's base64 line, whatever code
        #                                                                     its line holds: `p[3] = "MIIE..."`)

    def strong(self) -> tuple[set[int], bool]:
        """The blocks that hold key text, and whether only a key's own bytes may show a key is there (see evident):
        a key's long lines next to a marker, most of what stands between the markers, or three of them, when neither
        marker is in a sentence and one is a key's (never one long value among code, as a hash or a token); with no
        long line, a key written as short pieces (or a short test key), with code on its first line alone (`KEY =
        ("MIIE..."`, then the pieces), right between two markers, or next to a key's marker when they are most of what
        stands between them (and of its candidates: never one line of many alike) or read as random base64. Else, where
        one marker is a key's, a key written a statement per line (see chained: wrapped under 16 characters, or with
        a marker in a sentence, only by the key's own bytes); and, by the key's own bytes alone
        (strict, see evident), the blocks that start as a DER private key's bytes do wherever they stand (a key of one
        or two lines with code between it and its markers), and, where a marker stands in a sentence or after a label
        (`# Test key: -----BEGIN ...`, `# id_rsa -----BEGIN ...`), a key's long lines next to the other marker, most of
        what stands between the markers or three of them."""
        if self.kinds != (_PROSE, _PROSE):
            wide = _PROSE not in self.kinds and _BARE in self.kinds
            strong = {i for i, n in enumerate(self.keys) if n and (self.near(i) or wide and (n >= 3 or self.most))}
            if not strong:
                strong = {i for i in range(len(self.blocks)) if self.size[i] >= _LONG_RUN and (
                    self.between(i) or _BARE in self.sides[i] and (
                        self.most and self.size[i] >= _SHARE * self.total or any(map(_random_text, self.runs(i)))))}
            if strong:
                return strong, False
            if _BARE in self.kinds:
                chain, short = self.chained()
                if chain or short:
                    return chain or short, _PROSE in self.kinds or not chain
        strong = {i for i in range(len(self.blocks)) if self.size[i] >= _LONG_RUN and self.owns_key_bytes(i)}
        if _PROSE in self.kinds:
            strong |= {i for i, n in enumerate(self.keys) if n and (n >= 3 or self.most or self.near(i))}
        return strong, True

    def owns_key_bytes(self, i: int) -> bool:
        """Block i's runs in order, or one of them, start as a DER private key's bytes do (see _key_start)."""
        runs = [r for k in self.blocks[i] for r in self.clean[k]]
        return any(_key_start(r, self.pgp) == _KEY_BYTES
                   for r in ["".join(runs)] + [r for r in runs if len(r) >= _LONG_RUN])

    def names(self) -> list[set[str]]:
        """Each block's code names (a number in a name or an index left out: `k4` after `k3` is the same code)."""
        if self._named is None:
            names = {k: {r.strip("0123456789") for r in rs} - {""} for k, rs in self.code.items()}
            self._named = [set().union(*(names.get(k, ()) for k in bl)) for bl in self.blocks]
        return self._named

    def chained(self) -> tuple[set[int], set[int]]:
        """A key written a statement per line (`sb.append("MIIE...").append(System.lineSeparator());`, `K = "..."`,
        then `K += "..."`): blocks next to each other with the same code names make a chain. A chain counts when it
        holds three of a key's long lines (see _key_text), or three pieces of 16 characters or more and 64 characters
        in all (a key wrapped short); and, second (only by the key's own bytes, see strong), six pieces of 8
        characters or more and 64 in all (a key wrapped shorter still)."""
        named, out, short, i, n = self.names(), set(), set(), 0, len(self.blocks)
        while i < n:
            j = i
            while j + 1 < n and named[i] and named[j + 1] == named[i] \
                    and _next_block(self.blocks[j], self.blocks[j + 1], self.code, self.t.marked):
                j += 1
            size = self.size[i:j + 1]
            if j > i and (sum(self.keys[i:j + 1]) >= 3
                          or sum(n >= _LONG_RUN for n in size) >= 3 and sum(size) >= 4 * _LONG_RUN):
                out |= set(range(i, j + 1))
            elif sum(n >= _PIECE for n in size) >= 6 and sum(size) >= 4 * _LONG_RUN:
                short |= set(range(i, j + 1))
            i = j + 1
        return out, short

    def evident(self, strong: set[int] | None = None) -> bool:
        """What stands between the markers shows a key is there (and not hashes, pins, salts, a token or a public
        key: a key is never needed to hide those): the key's header (see headed); a marker in the key's own value,
        nothing but the value's quotes and joiners between them (`concat!("MIIE...",` then `"-----END PRIVATE
        KEY-----")`); the candidates starting as a private key's bytes do (see key_bytes); or lines wrapped at a
        key's width (see wrapped). With `strong` (the blocks of a strict reading, see strong): only the key's header,
        or those blocks starting as a DER private key's bytes do (in a PGP block, also as a secret key packet)."""
        if self.headed():
            return True
        if strong is not None:
            return self.key_bytes(sorted(strong), strict=True)
        t = self.t
        if _JOINED.fullmatch(t.raw, self.a, self.span[0]) \
                or not self.opened and _JOINED.fullmatch(t.raw, self.span[1], self.b):
            return True
        return self.key_bytes(list(range(len(self.blocks))), strict=False) or self.wrapped()

    def key_bytes(self, blocks: list[int], strict: bool) -> bool:
        """The runs of these blocks, all in order (a key wrapped short, a statement per line), a block's in order or
        one of its runs start as a private key's bytes do (see _key_start); a start that is no more than a DER
        SEQUENCE's or a PGP packet's counts only for a block right after the BEGIN, as random bytes start one time in
        300,000, and when `strict` only a PGP packet's."""
        def least(i: int) -> int:
            if self.sides[i][0] is None or strict and not self.pgp:
                return _KEY_BYTES
            return _KEY_LIKE
        if _key_start("".join(r for i in blocks for k in self.blocks[i] for r in self.clean[k]), self.pgp) \
                >= least(blocks[0]):
            return True
        for i in blocks:
            runs = [r for k in self.blocks[i] for r in self.clean[k]]
            if any(_key_start(r, self.pgp) >= least(i)
                   for r in ["".join(runs)] + [r for r in runs if len(r) >= _LONG_RUN]):
                return True
        return False

    def wrapped(self) -> bool:
        """A block's whole-line runs are a key's lines wrapped at one width (see _wrapped; the values of a list only
        at a PEM width), or those of all blocks are, at a PEM width (64, 76), or three runs of the pair are of a PEM
        width, with a shorter one (on lines with more on them, as `<l>...</l>`). A width never counts for hex (a
        digest) or for a digest's base64 after its name (`sha384-...`)."""
        t = self.t

        def wide(r: str) -> bool:
            return r not in self.digests and not all(c in _HEX for c in r.rstrip("="))
        whole = [[r for k in bl for r in self.whole.get(k, ()) if wide(r)] for bl in self.blocks]
        listed = [any("," in t.lines[k][:t.comment(k)] for k in bl) for bl in self.blocks]
        if any(map(_wrapped, whole, listed)) or _wrapped([r for rows in whole for r in rows]):
            return True
        runs = [r for rs in self.clean.values() for r in rs if wide(r)]
        return any(sum(len(r) == w for r in runs) >= 3 and any(len(r) < w for r in runs) for w in _PEM_WIDTHS)

    def headed(self) -> bool:
        """The key's text starts with a key's header, as a key holds one: a legacy encrypted key's (`Proc-Type:`,
        `DEK-Info:`), in a PGP block its armor header (`Version: GnuPG v2`); right after the BEGIN in one literal
        (`"-----BEGIN ...-----\\nProc-Type: ..."`), or first in the code of a line (in a literal, after the name it is
        given to: `KEY = ("Proc-Type: 4,ENCRYPTED\\n"`) after the BEGIN's and up to the key's first line (8 at most),
        never in a comment, a sentence or after other code (`{"accept": "Version: 2"}`). In a PGP block also its
        checksum (`=AbCd`) as code."""
        t = self.t
        names = _ARMOR_HEADER_NAMES if self.pgp else _ENCRYPTED
        kb, ke = t.line_of[self.p0], t.line_of[self.b]
        if (m := _HEADER_AFTER.match(t.lines[kb], self.a - t.starts[kb])) and m.group(1) in names:
            return True
        for k in range(kb + 1, min(ke, kb + 9, self.blocks[0][0] + 1)):
            code = t.lines[k][t.mark(k):t.comment(k)][:_NEAR]
            if _ARMOR_HEADER.search(code) and (m := _HEADER_LINE.match(code)) and m.group(1) in names:
                return True
        if self.pgp:
            for m in _PGP_CHECKSUM.finditer(t.raw, self.a, self.b):
                k = bisect.bisect_right(t.starts, m.end() - 1) - 1
                if m.end() - t.starts[k] <= t.comment(k):
                    return True
        return False

    def grow(self, strong: set[int]) -> None:
        """Add to `strong` the blocks next to it that go on with the same code (`KEY += "..."` a line at a time, its
        checksum; `k4 = "..."` after `k3 = "..."`: a number in a name or an index is the same code), left to right,
        then right to left; then a key's last line in a statement of its own, right after its lines and next to a
        key's marker (`KEY_LAST = "..."`, `KEY += "..."` before `# -----END ...`): random base64 of 16 characters or
        more, or ending in its padding."""
        blocks, code, marked, named = self.blocks, self.code, self.t.marked, self.names()

        def goes_on(i: int, j: int) -> bool:
            return _next_block(blocks[min(i, j)], blocks[max(i, j)], code, marked) and named[j] <= named[i]
        for i in range(len(blocks) - 1):
            if i in strong and i + 1 not in strong and goes_on(i, i + 1):
                strong.add(i + 1)
        for i in range(len(blocks) - 1, 0, -1):
            if i in strong and i - 1 not in strong and goes_on(i, i - 1):
                strong.add(i - 1)
        strong |= {j for i in list(strong) for j in (i - 1, i + 1) if 0 <= j < len(blocks) and j not in strong
                   and self.size[j] >= _LONG_RUN and self.near(j)
                   and _next_block(blocks[min(i, j)], blocks[max(i, j)], code, marked)
                   and any(_random_text(r, _LONG_RUN) or r.endswith("=") for r in self.runs(j))}


def _wrapped(rows: list[str], apart: bool = True) -> bool:
    """These runs, in order, are a key's lines or pieces of one width: two of a PEM width (64, 76), or one and then a
    shorter last line; or, as pieces of one value (never `apart`, values of a list), three or more of one width of 8
    characters or more. Values that stand `apart` all of one width count only five or more of them (digests and
    tokens come a few at a time; a key's last line is shorter, or its bytes show it is a key, see _key_start)."""
    widths: dict[int, int] = {}
    for r in rows:
        widths[len(r)] = widths.get(len(r), 0) + 1
    if apart and len(widths) < 2 and len(rows) < _APART:
        return False
    if any(len(x) in _PEM_WIDTHS and len(y) < len(x) for x, y in zip(rows, rows[1:])):
        return True
    return any(n >= 2 and w in _PEM_WIDTHS or n >= 3 and w >= _PIECE and not apart for w, n in widths.items())


_KEY_BYTES, _KEY_LIKE = 2, 1            # how a run starts as a private key's bytes (see _key_start)


def _key_start(run: str, pgp: bool) -> int:
    """How `run` (base64, or hex: 16 characters or more) starts as a private key's bytes do: _KEY_BYTES, a DER
    SEQUENCE whose first element is a version (PKCS#1, PKCS#8, SEC1, DSA) or an encryption's algorithm (an encrypted
    PKCS#8 key), or OpenSSH's `openssh-key-v1`; _KEY_LIKE, a long DER SEQUENCE whose first element is none of a public
    key's, a certificate's or a signature's (a SEQUENCE, a SET, an INTEGER that is no version, an OID: a test key's
    made-up body, `MIIQz...`), or in a PGP block a secret key packet (see _pgp_secret_key); else 0."""
    if len(run) < _LONG_RUN:
        return 0
    if run.startswith(_OPENSSH_MAGIC):
        return _KEY_BYTES
    text = run.rstrip("=")[:48]
    try:
        data = [binascii.a2b_base64(text[:len(text) // 4 * 4])]
        if all(c in _HEX for c in text):
            data.append(bytes.fromhex(text[:len(text) // 2 * 2]))
    except (binascii.Error, ValueError):
        return 0
    found = 0
    for d in data:
        if pgp and len(d) >= 6 and _pgp_secret_key(d):
            found = _KEY_LIKE
        if len(d) < 7 or d[0] != 0x30:
            continue
        if d[1] < 0x80:                     # a short key (Ed25519, a P-256 SEC1 key): its version right after
            at = 2 if d[1] >= 0x20 else 0
        elif d[1] == 0x81 and d[2] >= 0x80:
            at = 3
        elif d[1] == 0x82 and 0x100 <= (d[2] << 8 | d[3]) < 0x3000:
            at = 4
        else:
            continue
        if at and d[at:at + 2] == b"\x02\x01" and d[at + 2:at + 3] in (b"\x00", b"\x01", b"\x02") \
                and _after_version(d, at + 3):
            return _KEY_BYTES
        if at and d[at] == 0x30 and any(o in d[at:] for o in _PBE_OIDS):
            return _KEY_BYTES
        if at == 4 and d[at] not in (0x02, 0x30, 0x31, 0x06, 0xa0, 0x0a):     # (ENUMERATED: an OCSP response)
            found = _KEY_LIKE
    return found


def _after_version(d: bytes, i: int) -> bool:
    """What follows a DER private key's version at `i` of `d`: an INTEGER (PKCS#1, DSA), a SEQUENCE (PKCS#8's
    algorithm) or, after version 1, an OCTET STRING of an EC key's size (SEC1: 20 to 66 bytes); never a community
    string (SNMP's `30 29 02 01 01 04 06 public`) or a protocol's tag (LDAP's). Not known when `d` ends first."""
    if i + 1 >= len(d):
        return True
    return d[i] in (0x02, 0x30) or d[i] == 0x04 and d[i - 1] == 1 and 20 <= d[i + 1] <= 66


def _pgp_secret_key(d: bytes) -> bool:
    """`d` starts as a PGP secret key packet does: its tag (5, in the old format or the new), its length, then the
    key's version (3 to 6)."""
    if 0x94 <= d[0] <= 0x96:
        at = 1 + (1, 2, 4)[d[0] - 0x94]
    elif d[0] == 0xc5:
        at = 2 if d[1] < 192 else 3 if d[1] < 224 else 6 if d[1] == 255 else 0
    else:
        return False
    return 0 < at < len(d) and 3 <= d[at] <= 6


def _key_text(run: str) -> bool:
    """A run that reads as a key's base64 line: 40 characters or more, with a digit, and capitals for a quarter of
    its letters or more (random base64 has as many as small ones); never a long name in camelCase
    (`loadServiceAccountCredentialsFromEnvironment2`), a path or a hex digest."""
    if len(run) < _EVIDENCE or not any(c.isdigit() for c in run):
        return False
    letters = sum(c.isalpha() for c in run)
    return sum(c.isupper() for c in run) * 4 >= letters


def _next_block(first: list[int], then: list[int], code: dict, marked: set[int]) -> bool:
    """Two blocks of lines (see _KeyPair) with lines of noise alone between them."""
    return not any(j in code or j in marked for j in range(first[-1] + 1, then[0]))


def _next_to_marker(block: list[int], code: dict, marked: dict[int, int], apart: set[int], lines: list[str],
                    comment: Callable[[int], int]) -> tuple[int | None, int | None]:
    """How the markers stand (see _marker_kind) on the marker's line a block of lines (see _KeyPair) starts on
    or right after, and on the one it ends on or right before (lines of noise or comment alone between; before it,
    also the line that opens the value it is, as `static const char *k =` or `KEY = (`); None: no such line. A line
    of code with a marker in it (`v = "x"  # -----BEGIN ...`) is next to the lines around it and to itself (its
    runs after a BEGIN, before an END). After it, a `def` or `class` line whose docstring holds a marker (on the
    docstring's first line or its second) is no code there (`def after():`, then its docstring `-----END ...`)."""
    out, n = [], len(lines)
    for k, step in ((block[0], -1), (block[-1], 1)):
        head, own = step < 0, marked.get(k)
        if k not in marked or k in apart:
            k += step
            while 0 <= k < n and k not in marked and (k not in code or head and _HEAD.search(lines[k], 0, comment(k))
                                                      or step > 0 and _doc_marker(lines, k, marked)):
                head = head and k not in code
                k += step
        found = [x for x in (own, marked.get(k)) if x is not None]
        out.append(min(found) if found else None)
    return out[0], out[1]


def _doc_marker(lines: list[str], k: int, marked: dict[int, int]) -> bool:
    """Line k is a `def` or `class` line whose docstring holds a marker on its first or its second line, or that
    docstring's first line, with the marker on the next (see _next_to_marker)."""
    if _DEF_LINE.match(lines[k]):
        return k + 1 in marked or k + 2 in marked and k + 1 < len(lines) and bool(_DOC_OPEN.match(lines[k + 1]))
    return k + 1 in marked and k > 0 and bool(_DOC_OPEN.match(lines[k])) and bool(_DEF_LINE.match(lines[k - 1]))


def _random_text(run: str, least: int = 20) -> bool:
    """A run that reads as random base64 (a short test key's line): 20 characters or more, with a digit, a capital
    and a small letter, and a change between those (or `+`, `/`) at half of its characters or more; never a name
    (`MaxRetriesForKeyFetch2`), a path or an algorithm (`RSA/ECB/OAEPWithSHA256AndMGF1Padding`)."""
    if len(run) < least or not (any(c.isdigit() for c in run) and any(c.isupper() for c in run)
                             and any(c.islower() for c in run)):
        return False
    kind = [c.isupper() + 2 * c.islower() + 3 * c.isdigit() for c in run]
    return sum(x != y for x, y in zip(kind, kind[1:])) * 2 >= len(run) - 1


def material_of(raws: dict[str, KeyMaterial | None]) -> KeyMaterial:
    """The key material of these files (see Symbol.raws): each as found when it was read, by the text the render
    read, else (None) as now on disk."""
    found = []
    for f, material in raws.items():
        if material is not None:
            found.append(material)
            continue
        try:
            if os.stat(f).st_size > MAX_FILE_BYTES:
                continue
            found.append(_text_material(Path(f).read_bytes().decode("utf-8", "replace")))
        except (OSError, ValueError):
            continue
    return _joined(found)


def scrub_key_material(text: str, material: KeyMaterial, diff: bool = False) -> str:
    """`text`, final and about to be sent, with every run of base64 characters that `material` hides (see
    KeyMaterial.hides) as `<redacted>`, and each of its short runs that is the whole run of a line of its own, stands
    on or next to a line this hid a run on, or is a literal on a line such literals make up 60% of (a key written
    as short pieces). Nothing else changes: no line is added, removed or moved. (diff: `text`
    is a change excerpt, read after each line's mark.) A text this cannot read is sent as it is."""
    if not material or not text:
        return text
    try:
        return _scrub(text, material, diff)
    except Exception:  # noqa: BLE001 - never stops a send: the text goes as 1.7.11 sent it
        return text


def _scrub(text: str, material: KeyMaterial, diff: bool) -> str:
    lines = _LINE_BREAK.split(text)
    breaks = [m.group() for m in _LINE_BREAK.finditer(text)]       # (each kept as it was)
    found = [_runs(ln, diff) for ln in lines]
    gone: list[set[int]] = [set() for _ in lines]
    for k, (ln, runs) in enumerate(zip(lines, found)):
        body = _body_run(ln, runs) if material.short else None
        for m in runs:
            if material.hides(m.group()) or m is body and m.group() in material.short:
                gone[k].add(m.start())
        # a line made of key pieces (`"MIIEoQIBAAKC" "AQEAmrGYsuCx" ...`): its short ones, when they are most of it
        if material.short and not gone[k] and (pieces := [m for m in runs if m.group() in material.short]):
            first, last = _bounds(ln)
            if (short := [m for m in pieces if _literal_run(ln, m, first, last)]) and \
                    sum(len(m.group()) for m in short) >= _SHARE * (len(ln) - sum(ln.count(c) for c in " \t\r")):
                gone[k].update(m.start() for m in short)
    hit = [bool(g) for g in gone]
    for k, runs in enumerate(found):
        if material.short and any(hit[j] for j in (k - 1, k, k + 1) if 0 <= j < len(lines)):
            gone[k].update(m.start() for m in runs if m.group() in material.short)
    for k, runs in enumerate(found):
        if gone[k]:
            ln, out, i = lines[k], [], 0
            for m in runs:
                if m.start() in gone[k]:
                    out += [ln[i:m.start()], "<redacted>"]
                    i = m.end()
            lines[k] = "".join(out) + ln[i:]
    return "".join(x for ln, br in zip(lines, breaks + [""]) for x in (ln, br))


def _redact_secret_values(text: str) -> str:
    """redact()'s rules for a secret's value: a secret-named variable's string, a connection-string password."""
    # in backticks (a JavaScript template string; a Go raw string too) `${A-B}` is code, never a default
    text = _SECRET_LITERAL.sub(lambda m: f"{m.group(1)}{m.group(2)}{_redacted(m.group(3), m.group(2) != '`')}"
                                         f"{m.group(2)}", text)
    return _SECRET_PARAM.sub(_param_redacted, text)


def _param_redacted(m: re.Match) -> str:
    """A connection-string password (a match of _SECRET_PARAM) as it is sent: a placeholder is kept
    (`{pw}`, `<password>`, `$DB_PASS`: see _PARAM_PLACEHOLDER), and `password=${DB_PASSWORD}` as a quoted value's is;
    escaped quotes around the value (`\\"...\\"`) are kept and what is inside them is read as the value."""
    value = m.group(2)
    quote = value[:2] if m.group(3) else ""
    inner = value[len(quote):len(value) - len(quote)]
    if not inner.startswith("${") and _param_placeholder(m, inner, bool(quote)):
        return m.group(0)
    return f"{m.group(1)}{quote}{_redacted(inner)}{quote}"


def _param_placeholder(m: re.Match, value: str, quoted: bool) -> bool:
    """A `password=` value in a connection string that is a placeholder, not a password (see _PARAM_PLACEHOLDER).
    In escaped quotes, a value that a `;` or `&` cuts is a password, as it is unquoted: `\\"<Hunt3r;Pass>\\"`."""
    end = m.end()
    if quoted and re.search(r"[;&]", value):
        return False
    # the shell's working folder, `ENV HOME=/root PWD=/srv/app`, `"PWD=C:\\Users\\me"`, a UNC `PWD=\\\\host\\share`: an
    # absolute path of letters, digits and `_.-~/\\@+%,`, never after a `;`, `?` or `&` (a URL's query: a password)
    if not quoted and m.group(1)[-4:].lower() == "pwd=" and not re.search(r"[;?&][ \t]*pwd=$", m.group(1), re.I) \
            and re.fullmatch(r"(?:/|~/|[A-Za-z]:[\\/]|\\\\)[\w.\-~/\\@+%,]*", value):
        return True
    if _PARAM_PLACEHOLDER.fullmatch(value):
        return True
    return bool(not quoted and m.string[end:end + 1] in ("\"", "'", "`", " ", "\t") and _PARAM_OPENED.fullmatch(value)
                and _PARAM_CLOSER[value[0]].match(m.string, end))


_EDITOR_VARIABLES = ("env", "input", "config", "command", "workspaceFolder")     # VS Code's ${env:NAME} and co.
_PATH_PLACEHOLDER = re.compile(r"(?:^|_)(?:dir|root|path|file|home)$|dir$|^pwd$", re.I)   # ${WORK_DIR}, ${CONF_FILE}


def _redacted(value: str, colonless: bool = True) -> str:
    """What is sent in place of a secret's value: <redacted>, or its placeholders (see _keep_placeholders)."""
    return _keep_placeholders(value, colonless=colonless) if value.startswith("${") else "<redacted>"


def _a_path(text: str) -> bool:
    """`/access.token`, `.token.json`, `/etc/app/operator.env`: the name of a file or folder."""
    return bool(re.fullmatch(r"[\w.\-/\\~]+", text) and re.search(r"[/\\.]", text))


def _keep_placeholders(value: str, _nested: int = 0, colonless: bool = True) -> str:
    """A value that starts with a `${...}` placeholder: each placeholder's name is kept, while a default
    written in one (`${DB_PASSWORD:hunter2}`, `${DB_PASS:-hunter2}`, and with no colon, a shell's and
    Docker Compose's `${DB_PASS-hunter2}`, `${DB_PASS=hunter2}`: only after an environment variable's
    upper-case name, so that a kebab-case key `${jwt-secret}` stays a name, and not with colonless=False,
    for a secret-named variable's backtick string, any language's (a JavaScript template string, where
    `${HMAC-SHA256(...)}` is code, or a Go raw string); a connection-string password in a backtick string has
    such a default read, and redacted) and any text next to one
    (`${PREFIX}hunter2`) is the secret itself and becomes <redacted>. Kept whole: a value of GitHub
    Actions expressions (`${{ secrets.TOKEN }}`, a cache `key: ${{ runner.os }}-pip-${{ ... }}`), an
    editor variable's name (`${env:TOKEN}`, `${input:token}`, `${ENV:TOKEN}` - there the colon is part of
    the name; a default after it is not kept: `${env:TOKEN:-...}`, `${env:TOKEN, '...'}`), text with no
    letter or digit between placeholders (`${HOST}:${PORT}`), and a trailing
    ` # comment`. Kept too, as they are not secrets: a default or text under 4 characters (as a quoted
    value is), the message of `${1:?message}`, and a path in or right after a placeholder that names a
    folder or a file (`${WORK_DIR}/token.json`, `${KEY_FILE:-/etc/app/key.pem}`); a path after any other
    placeholder is redacted, also when an earlier one names a folder (`${WORK_DIR}/x${HOOK}/T0/B0/abcdef`),
    except a file name's end with no `/` there (`${work_dir}/${label}.token.json`)."""
    if value.startswith("${{"):
        return value
    out, i, n, in_path, folder = [], 0, len(value), False, False

    def kept_path(text: str) -> bool:
        """A path right after a folder's or a file's placeholder; after another one, once an earlier placeholder
        named a folder, only a file name's end with no `/` or `\\` (`${work_dir}/${label}.token.json`)."""
        return _a_path(text) and (in_path or folder and not re.search(r"[/\\]", text))

    while i < n:
        if value.startswith("${", i):
            depth, j = 1, i + 2
            while j < n and depth:                 # to the matching }: a default may hold a placeholder
                depth += {"{": 1, "}": -1}.get(value[j], 0)
                j += 1
            inner = value[i + 2:j - 1] if depth == 0 else value[i + 2:]
            name, colon, default = inner.partition(":")
            if name.startswith("{"):
                name, colon, default = inner, "", ""
            elif colonless and (plain := re.match(r"([A-Z_][A-Z0-9_]*)([-=?+].*)", inner, re.S)):
                # `${DB_PASS-default}`: the default may hold a colon (a URL)
                name, colon, default = plain.group(1), "", plain.group(2)
            elif colon and (name in _EDITOR_VARIABLES or name == "ENV"):
                # `${env:NAME}`: the colon is part of the name, and what follows the name is a default, as in
                # Log4j2's `${env:NAME:-default}` and the Serverless Framework's `${env:NAME, 'default'}`
                var, colon, default = re.match(r"([^:,]*)(:|,\s*|)(.*)", default, re.S).groups()
                name = f"{name}:{var}"
            op = default[:1] if default[:1] in ("-", "=", "?", "+") else ""
            default = default[len(op):]
            in_path = bool(_PATH_PLACEHOLDER.search(name))      # the text right after this placeholder only
            folder = folder or in_path
            if len(default) >= 4 and op != "?" and not kept_path(default):
                default = (_keep_placeholders(default, _nested + 1, colonless) if default.startswith("${") and
                           _nested < 8 else "<redacted>")
            out.append("${" + name + colon + op + default + ("}" if depth == 0 else ""))
            i = j
            continue
        j = value.find("${", i)
        j = n if j < 0 else j
        text = value[i:j]
        if re.match(r"\s+#", text):                 # a YAML or shell comment after the value
            out.append(value[i:])
            break
        kept = len(text) < 4 or not re.search(r"[^\W_]", text) or kept_path(text)
        out.append(text if kept else "<redacted>")
        i = j
    return "".join(out)


def _secret_key(key: str) -> bool:
    """A setting whose value is a secret: by its name, including camelCase (`encryptionKey`)."""
    return bool(_SECRET_NAME.search(key) or re.search(r"[a-z0-9]Key$", key))


def _secret_value(key: str, value: str) -> str:
    v = value.strip()
    if v and _secret_key(key):
        if not v.startswith("${"):
            return "<redacted>"
        if (kept := _keep_placeholders(v)) != v:
            return kept
    return redact(value)


_CONFIG_LINE = re.compile(r"^(\s*(?:export\s+)?-?\s*)([\w.\-\[\]]+)(\s*[:=]\s*)(\S.*?)\s*$")
# `"password": hunter2` - a quoted key (YAML); and in a .properties file, a key and value separated by
# spaces alone (`db.password hunter2`), which Java reads as a setting too
_CONFIG_QUOTED = re.compile(r"""^(\s*-?\s*)(["'])([\w.\-\[\]]+)\2(\s*[:=]\s*)(\S.*?)\s*$""")
# in a TOML file, a dotted key with a quoted part (`auth."eu-west".api_keys = [`, `"auth".password = ...`)
_TOML_PART = r"""(?:[\w\-]+|"[^"\n]*"|'[^'\n]*')"""
_TOML_DOTTED = re.compile(r"^(\s*)(" + _TOML_PART + r"(?:[ \t]*\.[ \t]*" + _TOML_PART + r")+)(\s*=\s*)(\S(?:.*\S)?)\s*$")
_PROPERTIES_SPACED = re.compile(r"^(\s*)([\w.\-\[\]]+)(\s+)([^\s=:].*?)\s*$")
_BLOCK_SCALAR = re.compile(r"[|>][-+0-9]*(?:\s+#.*)?")          # `password: |` - the value is on the lines below
# YAML `password:` with nothing after it (or only a comment): its value is on the lines below, a sequence
# (`  - sk-...`) or a plain scalar - up to a key on one of those lines (`  - name: x`, `  type: string`): then the
# value is a mapping, and each of its lines is read as a setting of its own; a quoted item is never a key, even
# when it holds `: ` (`  - "admin: x"`), also after a tag or an anchor (`  - !!str "admin: x"`, `  - &a "admin: x"`)
_BARE_KEY = re.compile(r"""^(\s*(?:-\s*)?)(["']?)([\w.\-\[\]]+)\2[ \t]*:[ \t]*(?:#.*)?$""")
# in a YAML file also with only tags and anchors after it (`api_keys: &keys`, `password: !!str`): its value is below
_BARE_YAML_KEY = re.compile(r"""^(\s*(?:-\s*)?)(["']?)([\w.\-\[\]]+)\2[ \t]*:(?:[ \t]+[!&]\S*)*[ \t]*(?:#.*)?$""")
_YAML_KEY = re.compile(r"""^\s*(?:-\s+)*(?:[!&]\S*[ \t]+)*(?:(?:"[^"\n]*"|'[^'\n]*')[ \t]*"""
                       r"""|(?!-\s)[^\s#'"\[\]{},!&](?:[^#:\n]|:(?![ \t]|$))*):(?:[ \t]|$)""")
# a setting left in a comment, `#spring.datasource.password=...`, `# password: x`, `; password = x`: one word or
# one quoted value, then at most a comment of its own (`# password: x  # old one`) - `# password: the one for the
# test database` is a note, not a setting
_COMMENTED = re.compile(r"""^(\s*(?:[#;]+|!)[ \t]*(?:export[ \t]+)?(?:-[ \t]*)?(["']?)([\w.\-\[\]]+)\2[ \t]*[:=][ \t]*)"""
                        r"""("[^"\n]*"|'[^'\n]*'|[^\s"']+)((?:[ \t]+#.*)?[ \t]*)$""")


# YAML: a key inside a flow collection, right after its `{`, `[` or a `,` (`db: {user: app, password: Hunter22}`,
# `- {name: app, password: x}`), and its value, up to the next `,`, `]` or `}`: one quoted string, or a plain value;
# on a line read with its quoted strings as NULs, so a quoted key is one too (`{"password": x}`)
# (a plain value read with its trailing blanks, which _flow_secrets leaves out: the time stays linear)
_FLOW_KEY = re.compile(r"(?<=[{\[,])[ \t]*([\w.\-]+|\0+)[ \t]*:(?:[ \t]+|(?<=\0:))"
                       r"(\0+(?=[ \t]*(?:[,\]}]|$))|(?![\0 \t])[^,\[\]{}\n]*(?=[,\]}]|$))")


def _flow_secrets(line: str) -> str:
    """A YAML line with the value of each secret key inside a flow collection opened on it redacted (see _FLOW_KEY),
    as on a key's own line (`password: ...`): a placeholder kept, a quoted value redacted whole; quoted strings and a
    comment read as _open_brackets reads them."""
    masked = re.sub(r"""(?:^|(?<=[\s,:\[{]))(?:"(?:[^"\\\n]|\\.)*"|'(?:[^'\n]|'')*')""",
                    lambda q: "\0" * len(q.group()), line)
    masked = re.sub(r"(?:^|(?<=[\s,\[\]{}]))#.*", lambda c: " " * len(c.group()), masked)
    out, i, depth, at = [], 0, 0, 0
    for m in _FLOW_KEY.finditer(masked):
        part = masked[at:m.start()]
        depth, at = depth + part.count("{") + part.count("[") - part.count("}") - part.count("]"), m.start()
        value = line[m.start(2):m.start(2) + len(masked[m.start(2):m.end(2)].rstrip(" \t"))]
        if depth <= 0 or not value or not _secret_key(line[m.start(1):m.end(1)].strip("\"'")):
            continue
        if (sent := _redacted(value)) != value:
            out += [line[i:m.start(2)], sent]
            i = m.start(2) + len(value)
    return "".join(out) + line[i:] if out else line


def _goes_on(line: str) -> bool:
    """A .properties line whose value goes on to the next line: it ends in an odd number of backslashes."""
    body = line.rstrip("\r")
    return (len(body) - len(body.rstrip("\\"))) % 2 == 1


def redact_config_text(text: str, properties: bool = False, flow: bool = False, toml: bool = False) -> str:
    """Config files paired whole or by line range: redact secret settings line by line, quoted
    or not (`spring.datasource.password=hunter2`, `  password: hunter2`, `"password": hunter2`,
    in a .properties file also `db.password hunter2`), and every line of a secret's YAML block
    value (`password: |`), of its YAML value on the lines below a bare `password:` (sequence items
    and plain scalars, up to the first key below it: a mapping is read line by line; a comment line between them ends
    nothing, and a placeholder there is kept as on the key's line), of its TOML multi-line string
    (`password = '''`, to the closing quotes) or of its .properties value continued with `\\`.
    A secret setting left in a comment (`#password=x`, `# token: x`, `; password = x`, and `!` in a
    .properties file) is redacted when its value is one word or one quoted string, with at most a
    ` # comment` after it (kept, except in a .properties file, where it is part of the value). A line that continues
    a .properties value is that value, never a setting of its own (`...and \\` / `  password to
    continue`), except that a `password=...` on it is still redacted, as 1.7.6 did (the next part
    of a JDBC URL); a line after one with no key that can be read (`db.\\`, a lone `\\`) is read on
    its own. Placeholders are kept, a default written in one is not. Every line stays where it was,
    so a line range still names the same lines. With flow (a YAML or TOML file), a secret's value that opens a `[` or
    `{` it does not close on its line is redacted on every line below, to the line that closes it (toml: a TOML
    file, for where a comment starts: see _open_brackets)."""
    if text[:1] == "\ufeff":       # a byte-order mark: line 1 is read as the line after it, and the mark kept
        return "\ufeff" + redact_config_text(text[1:], properties=properties, flow=flow, toml=toml)
    out, block = [], -1            # block >= 0: inside a secret's block value, which is indented deeper
    goes_on = None                 # .properties: the line above goes on to this one (True: a secret's value)
    bare, closer = -1, None        # under a bare secret key (its column); inside a secret's """ or ''' string
    depth = 0                      # inside a secret's TOML array or YAML flow value (`[`, `{`; in an INI file a
    #                                value is a string, and `[` or `{` is its first character): the brackets left open
    for line in text.split("\n"):
        if depth > 0:
            depth += _open_brackets(line, toml)
            indent = len(line) - len(line.lstrip())
            out.append(line[:indent] + "<redacted>" if line.strip() else line)
            continue
        if closer is not None:
            if closer in line:
                closer = None
            indent = len(line) - len(line.lstrip())
            out.append(line[:indent] + "<redacted>" if line.strip() else line)
            continue
        if goes_on is not None:
            secret, goes_on = goes_on, (goes_on if _goes_on(line) else None)
            indent = len(line) - len(line.lstrip())
            if secret and line.strip():
                line = line[:indent] + "<redacted>"
            elif (c := _CONFIG_LINE.match(line)) and _secret_key(c.group(2)) \
                    and not _BLOCK_SCALAR.fullmatch(c.group(4)):
                # as 1.7.6: `password=...` that starts a continued line (the next part of a JDBC URL); a
                # placeholder's default there is redacted as on a line of its own
                if not (value := c.group(4)).startswith("${"):
                    line = f"{c.group(1)}{c.group(2)}{c.group(3)}<redacted>"
                elif (kept := _keep_placeholders(value)) != value:
                    line = f"{c.group(1)}{c.group(2)}{c.group(3)}{kept}"
            out.append(line)
            continue
        if block >= 0:
            indent = len(line) - len(line.lstrip())
            if not line.strip() or indent > block:
                out.append(line[:indent] + "<redacted>" if line.strip() else line)
                continue
            block = -1
        if bare >= 0:
            indent, body = len(line) - len(line.lstrip()), line.strip()
            if body.startswith("#"):
                pass                       # a comment, at any column, ends nothing: it is read as a line of its own
            elif body and (indent < bare or (indent == bare and not (body == "-" or body.startswith("- ")))
                           or _YAML_KEY.match(line)):
                bare = -1                  # a key below it: its value is a mapping, read line by line
            elif body:
                head = re.match(r"\s*(?:-(?:\s+|$))*", line).end()      # a sequence item keeps its `- `
                # as on the key's line: a placeholder is kept (`- ${API_KEY}`), a default written in one is not
                if (value := line[head:].strip()) and (sent := _redacted(value)) != value:   # a lone `-` is kept
                    line = line[:head] + sent
                out.append(line)
                continue
        raw = line
        m = _CONFIG_LINE.match(line) or (_TOML_DOTTED.match(line) if toml else None)
        if properties and _goes_on(line) and not line.lstrip().startswith(("#", "!")):   # a comment never goes on
            key = m.group(2) if m else ((p := _PROPERTIES_SPACED.match(line)) and p.group(2))
            # a line with no key it can be read by (`db.\`, a lone `\`) leaves the next line to be read on its own
            goes_on = bool(_secret_key(key)) if key else None
        if m and _secret_key(m.group(2).replace('"', "").replace("'", "")):
            value = m.group(4)
            if value.startswith("${"):
                if (kept := _keep_placeholders(value)) != value:      # else the line stays as it is, byte for byte
                    line = f"{m.group(1)}{m.group(2)}{m.group(3)}{kept}"
            elif _BLOCK_SCALAR.fullmatch(node := _yaml_node(value, flow and ":" in m.group(3), toml)):
                block = len(m.group(1))
                if node != value:          # after a tag or an anchor the key's line is redacted too, as in 1.7.8
                    line = f"{m.group(1)}{m.group(2)}{m.group(3)}<redacted>"
            else:                          # `password=>Xk9q`, `token: |abc`: a value, not a block header
                line = f"{m.group(1)}{m.group(2)}{m.group(3)}<redacted>"
                closer = _toml_opener(value)
                # (in a YAML file a bracket after `=` opens nothing: `- MYSQL_PASSWORD={Hunt3r22` is a plain scalar)
                depth = _open_brackets(node, toml) if flow and (toml or ":" in m.group(3)) \
                    and node.startswith(("[", "{")) else 0
        elif m is None and (q := _CONFIG_QUOTED.match(line)) and _secret_key(q.group(3)):
            value = q.group(5)
            if _BLOCK_SCALAR.fullmatch(node := _yaml_node(value, flow and ":" in q.group(4), toml)):
                block = len(q.group(1))
                if node != value:
                    line = f"{q.group(1)}{q.group(2)}{q.group(3)}{q.group(2)}{q.group(4)}<redacted>"
            else:
                closer = _toml_opener(value)
                depth = _open_brackets(node, toml) if flow and (toml or ":" in q.group(4)) \
                    and node.startswith(("[", "{")) else 0
                v = re.fullmatch(r"""(["'])(.*)\1(,?)""", value)     # a quoted value keeps its quotes
                sent = f"{v.group(1)}{_redacted(v.group(2))}{v.group(1)}{v.group(3)}" if v else _redacted(value)
                if sent != value:
                    line = f"{q.group(1)}{q.group(2)}{q.group(3)}{q.group(2)}{q.group(4)}{sent}"
        elif m is None and properties and (p := _PROPERTIES_SPACED.match(line)) and _secret_key(p.group(2)):
            if (sent := _redacted(p.group(4))) != p.group(4):
                line = f"{p.group(1)}{p.group(2)}{p.group(3)}{sent}"
        elif m is None and (c := _COMMENTED.match(line)) and _secret_key(c.group(3)) \
                and (properties or not line.lstrip().startswith("!")):
            value, rest = c.group(4), c.group(5)     # a comment never starts a block or a continued value
            if properties and rest.strip():          # in a .properties file ` #prod` is part of the value
                value, rest = value + rest.rstrip(), rest[len(rest.rstrip()):]
            v = re.fullmatch(r"""(["'])(.*)\1""", value)
            sent = f"{v.group(1)}{_redacted(v.group(2))}{v.group(1)}" if v else _redacted(value)
            if sent != value:
                line = f"{c.group(1)}{sent}{rest}"
        if not properties and (b := (_BARE_YAML_KEY if flow and not toml else _BARE_KEY).match(raw)) \
                and _secret_key(b.group(3)):
            bare = len(b.group(1))
        if flow and not toml and ("{" in line or "[" in line):
            line = _flow_secrets(line)
        out.append(line)
    return "\n".join(out)


_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----")
_PEM_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----")
# each kind's markers: a PEM key's, as 1.7.8 knew them (its shape ran from a BEGIN past a PGP block's END to the next
# PEM END), and a PGP block's; a BEGIN pairs only with an END of its kind
_PEM_BEGIN_178, _PEM_END_178 = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
_PGP_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY BLOCK-----")
_PGP_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY BLOCK-----")


def _pem_line(line: str) -> tuple[str, str, str]:
    """A line of a PEM key split as its indentation, its text, and its trailing backslashes (and `\\r`) - by string
    methods, as a backtracking pattern takes time growing with the square of a long line's length."""
    core = (line[:-1] if line.endswith("\r") else line).rstrip("\\")
    text = core.lstrip(" \t")
    return core[:len(core) - len(text)], text, line[len(core):]


def _paired(text: str, begin: re.Pattern, end: re.Pattern) -> list[tuple[int, int]]:
    """Each BEGIN marker paired with the next END marker after it (characters). A BEGIN with no END after it ends the
    search, so a whole file is read in linear time."""
    pairs, i = [], 0
    while (b := begin.search(text, i)) and (e := end.search(text, b.end())):
        pairs.append((b.start(), e.end()))
        i = e.end()
    return pairs


def _key_pairs(text: str) -> list[tuple[int, int]]:
    """Each BEGIN marker paired with the next END marker of its kind (see _PGP_BEGIN), sorted: a PEM key's as 1.7.8
    paired them, and a PGP block's, each kind on its own, so a pair of one kind may hold one of the other."""
    return sorted(_paired(text, _PEM_BEGIN_178, _PEM_END_178) + _paired(text, _PGP_BEGIN, _PGP_END))


def _pem_spans(text: str, one_line: bool = False, wide: bool = False) -> list[tuple[int, int, int, int]]:
    """Where each PEM private key (or PGP block) in `text` that spans lines (with one_line, every key) starts and ends
    (characters), and its BEGIN and END line (from 0), paired as _key_pairs pairs them; with wide, as redact()'s shape
    hides them: one span per run of overlapping pairs."""
    pairs = _key_pairs(text)
    if wide:
        merged: list[list[int]] = []
        for x, y in pairs:
            if merged and x < merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], y)
            else:
                merged.append([x, y])
        pairs = [(x, y) for x, y in merged]
    breaks = [m.start() for m in re.finditer("\n", text)] if pairs else []
    keys = []
    for start, end in pairs:
        first, at = bisect.bisect_left(breaks, start), bisect.bisect_left(breaks, end)
        if at > first or one_line:
            keys.append((start, end, first, at))
    return keys


def _pem_keys(text: str, written: bool = False) -> list[tuple[int, int]]:
    """The BEGIN and END line (from 0) of each PEM private key in `text` that spans lines (see _pem_spans); with
    written, only a key written as one (see _written_key), from its own BEGIN line, never code between a BEGIN and an
    END marker string."""
    if not written:
        return [(first, last) for _, _, first, last in _pem_spans(text, wide=True)]
    keys = [(first + text.count("\n", start, at), last) for start, _, first, last in _pem_spans(text)
            if (at := _written_at(text, start)) >= 0]
    return [(first, last) for first, last in keys if first < last]


def _written_key(text: str, start: int) -> bool:
    """Whether the PEM private key whose BEGIN is at `start` holds only what a key holds where it is written (see
    _PEM_WRITTEN) up to its END: `-----BEGIN ...\n" +` and base64 lines, never
    `"-----BEGIN ...")\n    assert len(pem) > 1600\n ... "-----END ...` (a test, or a loader's marker constants)."""
    return _written_at(text, start) >= 0


def _written_at(text: str, start: int) -> int:
    """Where the key written as one (see _written_key) that ends at the END after the BEGIN at `start` begins: at that
    BEGIN, or at the last BEGIN before the END, when an earlier BEGIN is a marker string or a comment
    (`BEGIN = "-----BEGIN PRIVATE KEY-----"` and then a key); -1 when neither is written as a key."""
    b = _PEM_BEGIN.match(text, start)
    begin, end = (_PGP_BEGIN, _PGP_END) if _PGP_BEGIN.match(text, start) else (_PEM_BEGIN_178, _PEM_END_178)
    if not (e := end.search(text, b.end())):                    # the next END of its kind
        return -1
    if _written_between(text, b.end(), e.start()):
        return start
    last = None
    for last in begin.finditer(text, b.end(), e.start()):
        pass
    if not (last and _written_between(text, last.end(), e.start())):
        return -1
    return last.start()




def _widened(keys: list[tuple[int, int]], wide: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Each of `keys` grown by the ranges of `wide` (sorted, apart) that it overlaps."""
    starts, out = [x for x, _ in wide], []
    for at, end in keys:
        k = bisect.bisect_left(starts, end)             # the ranges that start before it ends ...
        while k and wide[k - 1][1] > at:                # ... and end after it starts
            k -= 1
            at, end = min(at, wide[k][0]), max(end, wide[k][1])
        out.append((at, end))
    return out


def _masked_values(text: str) -> tuple[str, list[tuple[int, int]]]:
    """`text` with what 1.7.8 redacted before its PEM shape as NULs (same offsets), and those ranges, one per run of
    overlapping values: in 1.7.8's order, a secret-named variable's value, then a connection-string password."""
    masked, spans = text, []
    for found in (lambda t: [(m.start(3), m.end(3)) for m in _SECRET_LITERAL.finditer(t)],
                  lambda t: [m.span(2) for m in _SECRET_PARAM.finditer(t) if _param_redacted(m) != m.group(0)]):
        if new := found(masked):
            parts, i = [], 0
            for x, y in new:
                parts += [masked[i:x], "\0" * (y - x)]
                i = y
            masked = "".join(parts) + masked[i:]
            spans = sorted(spans + new)
    merged: list[list[int]] = []
    for x, y in spans:
        if merged and x < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], y)
        else:
            merged.append([x, y])
    return masked, [(x, y) for x, y in merged]


def _hide_marked_keys(text: str) -> str:
    """`text` with each PEM private key whose BEGIN marker is on a line that starts with a byte-order mark hidden from
    that BEGIN to its END, as 1.7.8 hid it: 1.7.8 did not read a secret-named value on such a line, so its shape took
    `PRIVATE_KEY: str = "-----BEGIN ...\n"` on line 1 with the `PRIVATE_KEY += "..."` lines after it. Only when the
    next marker after that BEGIN is an END: a marker constant before another key pairs with nothing."""
    masked, _ = _masked_values(text)
    keys = [(a, b) for a, b in _paired(masked, _PEM_BEGIN_178, _PEM_END_178)
            if text[text.rfind("\n", 0, a) + 1:][:1] == "\ufeff"
            and not _PEM_BEGIN_178.search(masked, _PEM_BEGIN_178.match(masked, a).end(), b)]
    return _hide_spans(text, keys)


def _hide_written_keys(text: str) -> str:
    """`text` with each PEM private key written as one (see _written_key) as `<redacted>`, together with all of the
    match of 1.7.8's shape (_PEM_BEGIN_178 to _PEM_END_178) that holds it, found as 1.7.8 found it: after a
    secret-named variable's value and a connection-string password were redacted, so markers in such a value pair
    with nothing (a key cut short, a marker constant before a key go with it, as in 1.7.8)."""
    keys = [(at, end) for start, end, _, _ in _pem_spans(text, one_line=True) if (at := _written_at(text, start)) >= 0]
    if not keys:
        return text
    # a line that starts with a byte-order mark is read as the line after it, as redact() reads it (same offsets)
    bare = re.sub(r"(?m)^\ufeff+", lambda m: " " * len(m.group()), text)
    masked, spans = _masked_values(bare)
    # a BEGIN in a connection-string password starts no key: that rule takes it first, as in 1.7.8
    params = [m.span(2) for m in _SECRET_PARAM.finditer(bare) if _param_redacted(m) != m.group(0)]
    if not (keys := [(at, end) for at, end in keys if not any(x <= at < y for x, y in params)]):
        return text
    hidden: list[list[int]] = []
    # widened by the shape matches it overlaps (1.7.8's PEM pairs, which ran past a PGP block's END, and PGP blocks)
    # until none is left, then by the values those overlap (a value the hidden part starts or ends in goes whole, as
    # its rule would have taken it)
    shapes = [_paired(masked, _PEM_BEGIN_178, _PEM_END_178), _paired(masked, _PGP_BEGIN, _PGP_END)]
    while True:
        before = keys
        for wide in shapes:
            keys = _widened(keys, wide)
        if keys == before:
            break
    keys = _widened(keys, spans)
    for at, end in sorted(keys):
        if hidden and at <= hidden[-1][1]:
            hidden[-1][1] = max(hidden[-1][1], end)
        else:
            hidden.append([at, end])
    out, i = [], 0
    for at, end in hidden:
        out += [text[i:at], "<redacted>"]
        i = end
    return "".join(out) + text[i:]


def _redact_pem_keys(text: str) -> str:
    """A PEM private key's inner lines redacted before the config rules read a file line by line: they would take
    its BEGIN line away from the rest (`private-key: "-----BEGIN ...` over several quoted lines) and send the
    others. Each inner line with text on it becomes `<redacted>`, keeping its indentation and its trailing
    backslashes, so every line stays where it was and a value continued past the key's END line (`.properties`
    `\\`, a YAML block's indentation) is still read as that value. The BEGIN and END lines stay as written; the
    config rules' reading only decides which keys _config_lines hides (see there)."""
    lines = text.split("\n")
    _hide_inner_lines(lines, _pem_keys(text))
    return "\n".join(lines)


def _hide_inner_lines(lines: list[str], keys: list[tuple[int, int]]) -> None:
    for first, last in keys:
        for k in range(first + 1, last):
            ws, key, tail = _pem_line(lines[k])
            if key:
                lines[k] = f"{ws}<redacted>{tail}"


def _config_lines(text: str, properties: bool = False, flow: bool = False,
                  toml: bool = False) -> tuple[list[str], list[tuple[int, int]]]:
    """A config file's lines as they are read (the PEM pass, then the config rules), and its PEM keys' first and last
    lines, for a line range that cuts one. A key the config rules leave as the PEM pass gave it gets its own lines
    back, as in 1.7.7: redact()'s shape hides it whole, and the 2,600-character cap and a claim's share of it
    measure what 1.7.7 measured. A key they took part of (its BEGIN line, as a quoted value) is not redact()'s
    shape any more, and its BEGIN and END lines are hidden too."""
    raw, keys = text.split("\n"), _pem_keys(text)
    kept = _redact_pem_keys(text).split("\n")
    lines = redact_config_text("\n".join(kept), properties=properties, flow=flow, toml=toml).split("\n")
    for f, t in keys:
        if lines[f:t + 1] == kept[f:t + 1]:
            lines[f:t + 1] = raw[f:t + 1]
    _hide_pem_lines(lines, [(f, t) for f, t in keys if lines[f:t + 1] != raw[f:t + 1]])
    return lines, keys


def _hide_pem_lines(lines: list[str], keys: list[tuple[int, int]]) -> None:
    """Each of these keys sent as `<redacted>` lines, for a key that redact()'s shape will not see whole, as the
    config rules took part of it or a cut splits it: its inner lines with text on them (see _redact_pem_keys), its
    BEGIN line from its BEGIN on, and its END line but for its indentation, keeping their trailing backslashes.
    A line the config rules already redacted stays."""
    _hide_inner_lines(lines, keys)
    found: list = []                                    # the lines as they were, copied once when needed
    for first, last in keys:
        line = lines[first]
        # from the first BEGIN after the line's last END that 1.7.8 knew: a key 1.7.8's pairing took runs past a PGP
        # block's END
        if b := _PEM_BEGIN.search(line, max((e.end() for e in _PEM_END_178.finditer(line)), default=0)):
            _hide_rest(lines, first, b.start(), found)
        if _PEM_END.search(lines[last]):                 # its END line goes whole, as in 1.7.8
            _hide_rest(lines, last, len(_pem_line(lines[last])[0]), found)


def _hide_rest(lines: list[str], k: int, col: int, found: list) -> None:
    """Line k sent as `<redacted>` from `col` on, keeping its trailing backslashes. A key whose BEGIN was in that part
    and whose next END of its kind is on a later line goes too, down to that END, as its END line goes (see
    _hide_pem_lines): redact()'s shape no longer sees it. `found` holds the lines as they were, copied on first use;
    hiding only replaces text in a line from a column on, so what is left of a line stands where it stood."""
    while True:
        line = lines[k]
        if (begins := list(_PEM_BEGIN.finditer(line, col))) and not found:
            found.append(list(lines))                   # before this line changes
        lines[k] = line[:col] + "<redacted>" + _pem_line(line[col:])[2]
        far = k
        for b in begins:
            raw = found[0]
            end = _PGP_END if _PGP_BEGIN.match(line, b.start()) else _PEM_END_178
            j, at = k, b.end()                          # a marker never spans a line break
            while j < len(raw) and not end.search(raw[j], at):
                j, at = j + 1, 0
            if j < len(raw):
                far = max(far, j)
        if far <= k:
            return
        _hide_inner_lines(lines, [(k, far)])
        if not _PEM_END.search(lines[far]):
            return
        k, col = far, len(_pem_line(lines[far])[0])


def _split_key(text: str, sent: int | set[int]) -> bool:
    """Whether a cut that sends the first `sent` characters of `text`, or the lines of text.splitlines() numbered in
    `sent`, sends part of a PEM private key but not the whole key: redact()'s shape would not see it, and its other
    lines (or, for a key on one line, the part before the cut) would be sent."""
    for start, end, first, last in _pem_spans(text, one_line=True, wide=True):
        if first == last and not _written_key(text, start):      # on one line, only a key written as one
            continue
        if isinstance(sent, int):
            if start < sent < end:
                return True
        else:
            span = set(range(len((text[:start] + "x").splitlines()) - 1, len((text[:end] + "x").splitlines())))
            # a slice that keeps the key's BEGIN and END lines is hidden whole by redact()'s shape, as in 1.7.7
            if sent & span and not span <= sent and not {min(span), max(span)} <= sent:
                return True
    return False


def _hide_keys(text: str) -> str:
    """`text` with every PEM private key that spans lines sent as `<redacted>` lines (see _hide_pem_lines), and every
    key written on one line (`"-----BEGIN ...\\n...-----END ...-----"`) as `<redacted>`, as redact()'s shape sends it."""
    lines = text.split("\n")
    _hide_pem_lines(lines, _pem_keys(text))
    return _hide_written_keys("\n".join(lines))


def _head(text: str, limit: int = MAX_CODE_CHARS) -> str:
    """The first `limit` characters of `text` (see _value_cut); a cut that would split a PEM key that spans lines
    first hides every such key (_hide_keys), so no part of one is sent. A cut that could not be made right before a
    value it would split (see _value_cuts) is sent as made, unless the cut at `limit` splits such a key: what it
    sends is a prefix of what the cut at `limit` sends (hiding keys first could pair a BEGIN with another END and
    reach further)."""
    before, at = _value_cuts(text, limit)
    if len(text) > limit and (_split_key(text, limit) or _split_key(text, at) and at == before):
        text = _hide_keys(text)
        at = _value_cut(text, limit)
    return text[:at]


def _value_cut(text: str, limit: int) -> int:
    """Where a cut of `text` to `limit` characters ends: before a secret-named variable's value or a connection-string
    password that it would split (redact() would not see the part before the cut), else at `limit`."""
    return _value_cuts(text, limit)[1]


def _value_cuts(text: str, limit: int) -> tuple[int, int]:
    """_value_cut's cut right before the value it would split (`limit` when it splits none), and the cut it makes:
    that one, unless it would send what the cut at `limit` hid; then the last line start before it at which a cut
    sends neither that nor any part of the value (at worst none of `text`)."""
    if len(text) <= limit:
        return limit, limit
    # such a value is on the cut's line; its name on that line or on the last line above it that is not blank, or
    # the one above that when that line is only the `=` (`password\n=\n"..."`), at most 16,384 characters each way
    # (a minified file's one line is not read whole)
    line = text.rfind("\n", 0, limit) + 1
    start = text.rfind("\n", 0, len(text[:line].rstrip())) + 1
    if text[start:line].strip() in ("=", ":", ":=", "=>"):
        start = text.rfind("\n", 0, len(text[:start].rstrip())) + 1
    start = max(start, limit - 16_384)
    end = text.find("\n", limit, limit + 16_384)
    end = min(len(text), limit + 16_384) if end < 0 else end
    # read with each run of more than 256 name characters as `x`s: a name that long is not read (the time stays
    # linear); a value keeps its place and its quotes
    scan = text[:start] + re.sub(r"[\w.\-]{257,}", lambda r: "x" * len(r.group()), text[start:end])
    spans = [(m.start(group), m.end(group)) for pat, group in ((_SECRET_LITERAL, 3), (_SECRET_PARAM, 2))
             for m in pat.finditer(scan, start, end)]
    cut, at = limit, None
    while at != cut:                    # (a value the new cut falls in moves it again)
        at = cut
        cut = min([a for a, b in spans if a < cut <= b] + [cut])         # (a cut right before the closing quote too)
    # never a cut that sends what the cut at `limit` hid (`a = "-----BEGIN ..."` above a value that holds an END
    # marker: the shape hides from the BEGIN on); a cut at `limit` would send the part of the value before it
    if cut == limit or (head := redact(text[:limit])).startswith(redact(text[:cut])):
        return cut, cut
    before, tries = cut, 0
    while cut > 0:
        tries += 1
        cut = text.rfind("\n", 0, cut - 1) + 1 if tries <= 64 else 0
        if head.startswith(redact(text[:cut])):
            break
    return before, cut


def _open_brackets(value: str, toml: bool = False) -> int:
    """How many `[` and `{` a line opens and leaves open: a secret's TOML array or YAML flow value that goes on below
    its key (`api_keys = [`) is redacted to the line that closes it. Quoted strings and a comment aside: `#` to the
    line's end, in a TOML file wherever it is, in YAML where it starts the line or follows a space, a quoted string,
    `,` or a bracket (right after an unquoted value's character it is part of the value: `P#ssw0rd`, `k#1`). In YAML
    a quote opens a string only where a value may start (the line's start, after a space, `,`, `:`, `[` or `{`):
    the apostrophe of an unquoted `o'neil` opens none, and `''` in a single-quoted string is an apostrophe in it."""
    single = r"'[^'\n]*'" if toml else r"'(?:[^'\n]|'')*'"
    body = re.sub(("" if toml else r"(?:^|(?<=[\s,:\[{]))") + r"""(?:"(?:[^"\\\n]|\\.)*"|""" + single + ")", " ", value)
    body = re.sub(r"#.*" if toml else r"(?:^|(?<=[\s,\[\]{}]))#.*", "", body)
    return body.count("[") + body.count("{") - body.count("]") - body.count("}")


_YAML_PROPERTIES = re.compile(r"(?:[!&]\S*[ \t]+)+")       # a tag or an anchor before a YAML value, as in _YAML_KEY


def _yaml_node(value: str, flow: bool, toml: bool) -> str:
    """A YAML file's value after `key:` (flow and not toml) without the tags and anchors before it, each followed by
    a space (`api_keys: &keys [`, `key: !!binary |`): what opens a list, a map or a block is read after them. Any
    other file's value, and one after `=` (`- MYSQL_PASSWORD=!Zq9w >` is a plain scalar), as it is."""
    return value[p.end():] if flow and not toml and (p := _YAML_PROPERTIES.match(value)) else value


def _toml_opener(value: str) -> str | None:
    """The closing quotes a TOML multi-line string that starts here and goes on to the next lines needs."""
    return value[:3] if value[:3] in ('"""', "'''") and value[:3] not in value[3:] else None


def _is_config_file(path: Path) -> bool:
    return path.suffix.lower() in {".properties", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".env"} \
        or bool(_ENV_TEMPLATES.match(path.name.lower()))


def _blank_py_docstrings(src: str, lines: list[str]) -> None:
    """Blank every module, class and function docstring in `lines` (line count kept)."""
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)
                    and (isinstance(node, ast.Module) or first.lineno > node.lineno)):
                for k in range(first.lineno - 1, first.end_lineno):
                    lines[k] = ""


def _py_clean(src: str) -> str:
    """Python code with comments and docstrings removed.

    Same rule as every other language: the model judges the code, not what
    someone wrote about it. A stale docstring is exactly the kind of author
    text that sways a verdict.
    """
    src = textwrap.dedent(src)
    lines = src.split("\n")
    try:
        _blank_py_docstrings(src, lines)
    except SyntaxError:
        return tidy(src)
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                r, c = tok.start
                lines[r - 1] = lines[r - 1][:c].rstrip()
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return tidy("\n".join(lines))


def strip_comments(path: Path, text: str) -> str:
    """A whole file (for line-range refs) with comments blanked, line numbers kept."""
    if path.suffix in (".py", ".pyi"):                      # a stub file is Python too
        lines = text.split("\n")
        with contextlib.suppress(SyntaxError, ValueError):
            _blank_py_docstrings(text.removeprefix("\ufeff"), lines)   # as Python reads a byte-order mark
        try:
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type == tokenize.COMMENT:
                    r, c = tok.start
                    lines[r - 1] = lines[r - 1][:c].rstrip()
        except (tokenize.TokenError, IndentationError, SyntaxError):
            pass
        return "\n".join(lines)
    if path.suffix in TREE_SITTER and (loaded := _ts_load(str(path))) is not None:
        src, tree = loaded
        if src.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n") != text:
            src = text.encode("utf-8", "replace")   # the file changed since it was parsed: clean the text given
            tree = _ts_parser(path.suffix).parse(src)
        return _ts_blank(src, 0, len(src), tree.root_node).decode("utf-8", "replace")
    if path.suffix in C_FAMILY:
        return mask_c_family(text, strings=False, rust=path.suffix == ".rs")
    return text


# ───────────────────────────────────────── 1b. routes, paths and config keys

def _norm_path(p: str) -> str:
    """`/orders/:id`, `/orders/{id}`, `/orders/<int:id>/`, `/orders/[id]` -> `/orders/{}`."""
    p = re.sub(r"\$\{[^}]*\}|\{[^{}]*\}|:[A-Za-z_]\w*\??|<[^<>]*>|\[\.{0,3}[^\]]*\]|\(\?P<\w+>[^)]*\)", "{}", p.strip())
    p = re.sub(r"[\^$]", "", p)
    return "/" + "/".join(s for s in p.split("/") if s)


def _join(*parts: str) -> str:
    segs = [s for part in parts if part for s in part.split("/") if s]
    return "/" + "/".join(segs)


def _add_route(verb: str, path: str, handler: Symbol | None, how: str, header_extra: str = "",
               extra_raws: dict | None = None) -> Symbol:
    verb = verb.upper()
    path = _join(_fill_placeholders(path))
    name = f"{verb} {path}"
    h = handler

    def render() -> str:
        c = "#" if h is not None and h.file.endswith(".py") else "//"
        head = f"{c} {name}  ({how})" + (f"\n{c} {header_extra}" if header_extra else "")
        return head + ("\n" + h.source if h is not None else "")

    sym = Symbol(name, "route", h.file if h else "", h.line if h else 0, value=verb, loader=render, raws=extra_raws)
    _ROUTES.setdefault(_norm_path(path), []).append(sym)
    return sym


def _segments_match(route_segs: list[str], want: list[str]) -> bool:
    return len(route_segs) == len(want) and all(r == w or r == "{}" or w == "{}" for r, w in zip(route_segs, want))


def route_lookup(verb: str | None, path: str) -> list[Symbol]:
    """Exact match first. Otherwise a parameter on either side matches one segment, so a
    spec's `/orders/123` finds `/orders/{id}`, and `/v1/ping` finds `/${api.version}/ping`."""
    key = _norm_path(path)
    found = _ROUTES.get(key, [])
    if not found:
        want = key.split("/")
        found = [s for k, v in _ROUTES.items() if _segments_match(k.split("/"), want) for s in v]
    if verb:
        exact = [s for s in found if s.value == verb.upper()]
        return exact or [s for s in found if s.value == "ANY"]
    return list(found)


def _canon(key: str) -> str:
    """Spring relaxed binding: max-items, maxItems and max_items are one key.
    Environment variable names are kept as they are."""
    key = key.strip()
    if re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
        return key
    return ".".join(re.sub(r"[-_]", "", seg).lower() for seg in key.split("."))


def _kebab(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"-\1", name).lower()


def _cfg(key: str, role: str, file: str, line: int, text: str, value: str | None = None,
         profile: str | None = None) -> None:
    """Record a definition ("defined") or use ("used", "bound", "read") of a config key."""
    entry = _CFG.setdefault(_canon(key), {"key": key, "rows": [], "file": file, "line": line, "value": None})
    if role == "defined" and not any(r[0] == "defined" for r in entry["rows"]):
        entry["key"], entry["file"], entry["line"] = key, file, line
    if role == "defined" and value is not None and not profile and not _is_test(file) and entry["value"] is None:
        entry["value"] = value
    entry["rows"].append((role, file, line, " ".join(text.split())[:300]))


def _fill_placeholders(path: str) -> str:
    """`/${api.version}/orders` -> `/v1/orders` when the key is defined; `${x:dflt}` -> dflt.
    An undefined placeholder stays, and matches like a path parameter."""
    def one(m: re.Match) -> str:
        e = _CFG.get(_canon(m.group(1)))
        if e is not None and e["value"] not in (None, ""):
            return e["value"]
        return m.group(2) if m.group(2) is not None else m.group(0)
    return re.sub(r"\$\{([^}:]+)(?::([^}]*))?\}", one, path)


def config_lookup(name: str) -> Symbol | None:
    return _CONFIG.get(_canon(name)) or _CONFIG.get(name.upper())


def _finish_config(syms: dict[str, Symbol]) -> None:
    order = {"defined": 0, "bound": 1, "used": 2, "read": 3}
    for canon, e in _CFG.items():
        rows = sorted(e["rows"], key=lambda r: (order.get(r[0], 9), _is_test(r[1]), r[1], r[2]))
        body = [f"# config key {e['key']}"]
        spring_def = next(((f, ln) for role, f, ln, txt in rows if role == "defined" and _SPRING_CONFIG.match(Path(f).name)
                           and "[profile" not in txt and not _is_test(f)), None)
        if spring_def and e["value"] is not None and any(r[0] in ("bound", "used") for r in rows):
            # Spring semantics, stated so the model need not know them: a value in
            # application.yml / .properties overrides a field default or @Value default.
            body.append(f"# effective value (default profile): {e['value']}  from {Path(spring_def[0]).as_posix()}:"
                        f"{spring_def[1]}; defaults in code apply only when the key is not set")
        body += [f"{role:<8} {Path(f).as_posix()}:{ln}  {txt}" for role, f, ln, txt in rows]
        sym = Symbol(e["key"], "config", e["file"], e["line"], source="\n".join(body),
                     raws=dict.fromkeys([e["file"]] + [f for _, f, _, _ in rows]))
        _CONFIG[canon] = sym
        syms.setdefault(e["key"], sym)


# ─────────────────────────────────────────────────────────── 1c. Python (ast)

_PY_BY_TAIL: dict[str, list[str]] = {}     # "items.py" / "routers/__init__.py" -> files


def _py_module_file(importer: Path, module: str | None, level: int, files: set[str]) -> str | None:
    """Resolve `from .x import y` / `import a.b` to a file under the source root."""
    parts = (module or "").split(".") if module else []
    if level:
        base = importer.parent
        for _ in range(level - 1):
            base = base.parent
        for cand in (base.joinpath(*parts).with_suffix(".py") if parts else None,
                     base.joinpath(*parts, "__init__.py")):
            if cand is not None and str(cand.resolve()) in files:
                return str(cand.resolve())
        return None
    if not parts:
        return None
    tails = ("/" + "/".join(parts) + ".py", "/" + "/".join(parts) + "/__init__.py")
    pool = _PY_BY_TAIL.get(parts[-1] + ".py", []) + _PY_BY_TAIL.get(parts[-1] + "/__init__.py", [])
    cands = [f for f in pool if f.endswith(tails)]
    if not cands:
        return None
    imp = str(importer.resolve())
    return max(cands, key=lambda f: (len(os.path.commonprefix([f, imp])), -len(f)))


def _py_bindings(path: Path, tree: ast.Module, files: set[str]) -> dict[str, tuple]:
    rp = str(path.resolve())
    out: dict[str, tuple] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            modfile = _py_module_file(path, node.module, node.level, files)
            for a in node.names:
                local = a.asname or a.name
                sub = _py_module_file(path, ((node.module + ".") if node.module else "") + a.name,
                                      node.level, files) if a.name != "*" else None
                if sub:
                    out[local] = ("module", sub)
                elif modfile:
                    out[local] = ("attr", modfile, a.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                if (f := _py_module_file(path, a.name, 0, files)):
                    out[a.asname or a.name.split(".")[0]] = ("module", f)
    out["__file__"] = ("self", rp)
    return out


def _py_ref(expr: ast.AST, rp: str) -> tuple | None:
    """A router expression -> ("ref", file, name) to resolve later."""
    if isinstance(expr, ast.Name):
        return ("name", rp, expr.id)
    if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
        return ("attr", rp, expr.value.id, expr.attr)
    return None


def _py_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return None
    return None


def _kw(call: ast.Call, name: str) -> ast.AST | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _django_path(route: str, regex: bool) -> str:
    if regex:
        route = re.sub(r"\(\?P<\w+>[^)]*\)|\([^)]*\)", "{}", route)
        route = route.replace("^", "").replace("$", "").replace("\\", "")
    return route


def index_python_file(p: Path, text: str, syms: dict[str, Symbol], files: set[str]) -> int:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return 0
    rp, lines, count = str(p.resolve()), text.split("\n"), 0
    _BINDINGS[rp] = _py_bindings(p, tree, files)

    def seg(node: ast.AST) -> tuple[int, int]:
        decos = getattr(node, "decorator_list", None) or []
        start = min([d.lineno for d in decos] + [node.lineno])
        return start, node.end_lineno

    def render(a: int, b: int) -> Callable[[], str]:
        def go() -> str:
            _note_read(str(p), text)                # (its key material: see scrub_key_material)
            return _py_clean("\n".join(lines[a - 1:b]))
        return go

    def render_class(node: ast.ClassDef) -> Callable[[], str]:
        def go() -> str:
            _note_read(str(p), text)
            a, b = seg(node)
            full = _py_clean("\n".join(lines[a - 1:b]))
            if len(full) <= MAX_CODE_CHARS:
                return full
            out = lines[a - 1:node.body[0].lineno - 1] if node.body else []
            for st in node.body:
                sa, sb = seg(st)
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out += lines[sa - 1:st.body[0].lineno - 1] + [" " * (st.col_offset + 4) + "..."]
                else:
                    out += lines[sa - 1:sb]
            return _py_clean("\n".join(out))
        return go

    def rec(name: str, node: ast.AST, kind: str, value: str = "", loader=None, bare=True) -> Symbol:
        nonlocal count
        a, b = seg(node)
        count += 1
        return _register(syms, Symbol(name, kind, str(p), a, value=value[:400],
                                      loader=loader or render(a, b)), bare=bare)

    def unparse(v: ast.AST | None) -> str:
        try:
            return ast.unparse(v) if v is not None else ""
        except Exception:  # noqa: BLE001
            return ""

    settings_prefix: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            handler = rec(node.name, node, "function")
            _py_routes(node, handler, rp)
        elif isinstance(node, ast.ClassDef):
            rec(node.name, node, "class", loader=render_class(node))
            is_settings = any(unparse(b).endswith("BaseSettings") for b in node.bases)
            prefix = ""
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    rec(f"{node.name}.{sub.name}", sub, "function", bare=False)
                elif isinstance(sub, (ast.Assign, ast.AnnAssign)):
                    targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
                    for t in targets:
                        if not isinstance(t, ast.Name):
                            continue
                        val = unparse(sub.value)
                        rec(f"{node.name}.{t.id}", sub, "constant" if t.id.isupper() else "field",
                            val, bare=False)
                        if t.id == "model_config" and "env_prefix" in val:
                            m = re.search(r"env_prefix\s*=\s*['\"]([^'\"]*)", val)
                            prefix = m.group(1) if m else prefix
                elif isinstance(sub, ast.ClassDef) and sub.name == "Config":
                    for st in sub.body:
                        if isinstance(st, ast.Assign) and any(getattr(t, "id", "") == "env_prefix" for t in st.targets):
                            prefix = _py_str(st.value) or prefix
            if is_settings:
                for sub in node.body:
                    if isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name) \
                            and not sub.target.id.startswith("_") and sub.target.id != "model_config":
                        _cfg((prefix + sub.target.id).upper(), "bound", str(p), sub.lineno,
                             f"{node.name}.{sub.target.id}: {unparse(sub.annotation)}"
                             + (f" = {unparse(sub.value)}" if sub.value is not None else "") + "  (pydantic settings)")
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name):
                    rec(t.id, node, "constant", unparse(node.value))
                    _py_router_def(t.id, node.value, rp)
            if p.name == "urls.py" and any(getattr(t, "id", "") == "urlpatterns" for t in targets):
                _py_django(node.value, rp)
        elif isinstance(node, ast.AugAssign) and getattr(node.target, "id", "") == "urlpatterns" and p.name == "urls.py":
            _py_django(node.value, rp)

    for node in ast.walk(tree):                   # mounts and environment reads, anywhere
        key, default = None, None
        if isinstance(node, ast.Call):
            _py_mount(node, rp)
            f = unparse(node.func)
            if f in ("os.environ.get", "os.getenv", "getenv", "environ.get", "os.environ.setdefault") and node.args:
                key = _py_str(node.args[0])
                default = unparse(node.args[1]) if len(node.args) > 1 else None
        elif isinstance(node, ast.Subscript) and unparse(node.value) in ("os.environ", "environ"):
            key = _py_str(node.slice)
        if key:
            ln = getattr(node, "lineno", 1)
            _cfg(key, "read", str(p), ln, lines[ln - 1].strip() + (f"   (default {default})" if default else ""))
    return count


def _py_router_def(var: str, value: ast.AST | None, rp: str) -> None:
    if not isinstance(value, ast.Call):
        return
    fn = value.func.attr if isinstance(value.func, ast.Attribute) else getattr(value.func, "id", "")
    if fn in ("APIRouter", "Blueprint", "FastAPI", "Flask", "Starlette"):
        prefix = _py_str(_kw(value, "prefix")) or _py_str(_kw(value, "url_prefix")) or ""
        _LOCAL_PREFIX[(rp, var)] = prefix


def _py_mount(call: ast.Call, rp: str) -> None:
    if not isinstance(call.func, ast.Attribute) or not isinstance(call.func.value, ast.Name):
        return
    attr = call.func.attr
    if attr in ("include_router", "register_blueprint") and call.args:
        prefix = _py_str(_kw(call, "prefix")) or _py_str(_kw(call, "url_prefix")) or ""
        if (ref := _py_ref(call.args[0], rp)):
            _EDGES.append((("name", rp, call.func.value.id), ref, prefix))
    elif attr == "mount" and len(call.args) >= 2 and (prefix := _py_str(call.args[0])) is not None:
        if (ref := _py_ref(call.args[1], rp)):
            _EDGES.append((("name", rp, call.func.value.id), ref, prefix))


def _py_routes(fn: ast.FunctionDef | ast.AsyncFunctionDef, handler: Symbol, rp: str) -> None:
    for dec in fn.decorator_list:
        if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                and isinstance(dec.func.value, ast.Name)):
            continue
        attr = dec.func.attr
        path = _py_str(dec.args[0]) if dec.args else _py_str(_kw(dec, "path")) or _py_str(_kw(dec, "rule"))
        if path is None or (path and not path.startswith("/")):
            continue
        if attr in HTTP_VERBS:
            verbs = [attr.upper()]
        elif attr in ("route", "api_route"):
            m = _kw(dec, "methods")
            verbs = [e.value.upper() for e in getattr(m, "elts", []) if isinstance(e, ast.Constant)] or ["GET"]
        elif attr == "websocket":
            verbs = ["WS"]
        else:
            continue
        for v in verbs:
            _PENDING.append({"node_ref": ("name", rp, dec.func.value.id), "verb": v, "path": path,
                             "handler": handler, "how": f"{dec.func.value.id}.{attr} in {Path(rp).name}"})


def _py_django(value: ast.AST | None, rp: str) -> None:
    if not isinstance(value, (ast.List, ast.Tuple)):
        return
    for call in value.elts:
        if not isinstance(call, ast.Call):
            continue
        fn = getattr(call.func, "id", getattr(call.func, "attr", ""))
        if fn not in ("path", "re_path", "url") or len(call.args) < 2:
            continue
        route = _py_str(call.args[0])
        if route is None:
            continue
        route = _django_path(route, regex=fn != "path")
        view = call.args[1]
        if isinstance(view, ast.Call) and getattr(view.func, "id", getattr(view.func, "attr", "")) == "include":
            target = view.args[0] if view.args else None
            if (mod := _py_str(target)):
                _EDGES.append((("node", rp, "urlpatterns"), ("module-str", rp, mod), route))
            elif target is not None and (ref := _py_ref(target, rp)):
                _EDGES.append((("node", rp, "urlpatterns"), ("module-ref",) + ref[1:], route))
            continue
        if isinstance(view, ast.Call) and isinstance(view.func, ast.Attribute) and view.func.attr == "as_view":
            view = view.func.value
        ref = _py_ref(view, rp)
        if ref:
            _PENDING.append({"node_ref": ("node", rp, "urlpatterns"), "verb": "ANY", "path": route,
                             "handler_ref": ref, "how": f"Django URLconf {Path(rp).parent.name}/urls.py"})


# ──────────────────────────────────────────── 1d. Java / JS / TS (tree-sitter)

_PARSERS: dict[str, object] = {}
_MISSING: dict[str, str] = {}                  # suffix -> pip package that would fix it


def _ts_parser(suffix: str):
    if suffix in _PARSERS:
        return _PARSERS[suffix]
    lang_name, pip_name, module, fn = TREE_SITTER[suffix]
    parser = None
    try:
        from tree_sitter import Language, Parser
        parser = Parser(Language(getattr(importlib.import_module(module), fn)()))
    except ImportError:
        _MISSING[suffix] = f"tree-sitter {pip_name}"
    except Exception as e:  # noqa: BLE001
        _MISSING[suffix] = f"{pip_name} ({type(e).__name__}: {e})"
    _PARSERS[suffix] = parser
    return parser


@functools.lru_cache(maxsize=48)
def _ts_load(path: str):
    parser = _ts_parser(Path(path).suffix)
    if parser is None:
        return None
    src = Path(path).read_bytes()
    return src, parser.parse(src)


def _ts_at(path: str, src: bytes | None):
    """The parse of `src`, the bytes a symbol of `path` was indexed from: the cache's when it still holds them,
    else `src` parsed again (the cache dropped the file, or read it again after an edit during the run)."""
    loaded = _ts_load(path)
    if src is None or (loaded is not None and (loaded[0] is src or loaded[0] == src)):
        return loaded
    parser = _ts_parser(Path(path).suffix)
    return (src, parser.parse(src)) if parser is not None else None


_COMMENT_TYPES = {"comment", "line_comment", "block_comment", "html_comment"}


def _ts_blank(src: bytes, a: int, b: int, scope) -> bytes:
    """src[a:b] with every comment node inside `scope` blanked (newlines kept)."""
    buf = bytearray(src[a:b])
    stack = [scope]
    while stack:
        n = stack.pop()
        if n.end_byte <= a or n.start_byte >= b:
            continue
        if n.type in _COMMENT_TYPES:
            for k in range(max(n.start_byte, a), min(n.end_byte, b)):
                if buf[k - a] != 10:
                    buf[k - a] = 32
            continue
        stack.extend(n.children)
    return bytes(buf)


def _ts_node_at(path: str, a: int, b: int, types: tuple[str, ...], indexed: bytes | None = None):
    loaded = _ts_at(path, indexed)
    if loaded is None:
        return None, None
    src, tree = loaded
    node = tree.root_node.descendant_for_byte_range(a, max(a, b - 1))
    if node is not None and node.type not in types:
        inner = next((c for c in node.named_children if c.type in types), None)
        if inner is not None:
            return src, inner
    while node is not None and node.type not in types:
        node = node.parent
    return src, node


def _ts_render(path: str, a: int, b: int, outline_types: tuple[str, ...] = (), indexed: bytes | None = None) -> str:
    """Code from the start of the line holding byte `a` to byte `b`, comments removed, of `indexed` (the bytes the
    offsets were found in; see _ts_at). A class too long for the budget is shown as an outline: members, bodies elided."""
    loaded = _ts_at(path, indexed)
    if loaded is None:
        return ""
    src, tree = loaded
    _note_read(path, src)                           # (its key material: see scrub_key_material)
    start = src.rfind(b"\n", 0, a) + 1
    scope = tree.root_node.descendant_for_byte_range(a, max(a, b - 1)) or tree.root_node
    while scope.parent is not None and (scope.start_byte > a or scope.end_byte < b):
        scope = scope.parent
    full = tidy(_ts_blank(src, start, b, scope).decode("utf-8", "replace"))
    if len(full) <= MAX_CODE_CHARS or not outline_types:
        return full
    _, node = _ts_node_at(path, a, b, outline_types, src)
    body = node.child_by_field_name("body") if node is not None else None
    if body is None:
        return full
    parts = [_ts_blank(src, start, body.start_byte + 1, node).decode("utf-8", "replace")]
    for m in body.named_children:
        if m.type in _COMMENT_TYPES:
            continue
        inner = m.child_by_field_name("body")
        m_start = src.rfind(b"\n", 0, m.start_byte) + 1
        if inner is not None and m.type not in ("enum_body_declarations",):
            parts.append(_ts_blank(src, m_start, inner.start_byte, m).decode("utf-8", "replace").rstrip() + " { … }")
        else:
            parts.append(_ts_blank(src, m_start, m.end_byte, m).decode("utf-8", "replace"))
    parts.append("}")
    return tidy("\n".join(parts))


def _txt(src: bytes, node) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", "replace")


def _string_value(src: bytes, node) -> str | None:
    """A string literal's value (Java or JS/TS), or None if it is not a plain literal."""
    if node is None:
        return None
    if node.type in ("string_literal", "string"):
        return "".join(_txt(src, c) for c in node.named_children if c.type in ("string_fragment", "escape_sequence"))
    if node.type == "template_string":
        if any(c.type == "template_substitution" for c in node.named_children):
            return None
        return _txt(src, node)[1:-1]
    if node.type == "binary_expression":
        l, r = node.child_by_field_name("left"), node.child_by_field_name("right")
        lv, rv = _string_value(src, l), _string_value(src, r)
        return lv + rv if lv is not None and rv is not None else None
    return None


# ── Java

_JAVA_TYPES = ("class_declaration", "interface_declaration", "enum_declaration",
               "record_declaration", "annotation_type_declaration")
_SPRING_VERBS = {"GetMapping": "GET", "PostMapping": "POST", "PutMapping": "PUT",
                 "DeleteMapping": "DELETE", "PatchMapping": "PATCH", "RequestMapping": None}


def _java_annotations(src: bytes, decl) -> list[tuple[str, dict[str, list[str]]]]:
    """[(name, {arg: [values]})]; a constant reference becomes '@ref:Type.NAME'."""
    out = []
    mods = next((c for c in decl.children if c.type == "modifiers"), None)
    for a in (mods.named_children if mods else []):
        if a.type not in ("annotation", "marker_annotation"):
            continue
        name = _txt(src, a.child_by_field_name("name")).split(".")[-1]
        args: dict[str, list[str]] = {}
        al = a.child_by_field_name("arguments")
        for arg in (al.named_children if al else []):
            if arg.type == "element_value_pair":
                k, v = _txt(src, arg.child_by_field_name("key")), arg.child_by_field_name("value")
            else:
                k, v = "value", arg
            args[k] = _java_values(src, v)
        out.append((name, args))
    return out


def _java_values(src: bytes, v) -> list[str]:
    if v is None:
        return []
    if v.type == "element_value_array_initializer":
        return [x for c in v.named_children for x in _java_values(src, c)]
    s = _string_value(src, v)
    if s is not None:
        return [s]
    if v.type in ("identifier", "field_access", "scoped_identifier"):
        return ["@ref:" + _txt(src, v)]
    if v.type == "binary_expression":
        return ["@expr:" + _txt(src, v)]
    return [_txt(src, v)]


def index_java_file(p: Path, syms: dict[str, Symbol]) -> int:
    loaded = _ts_load(str(p))
    if loaded is None:
        return 0
    src, tree = loaded
    fs, count = str(p), 0

    def rec(name, kind, node, start=None, bare=True, merge=False, value="", outline=False):
        nonlocal count
        a, b = (start if start is not None else node.start_byte), node.end_byte
        count += 1
        loader = (lambda a=a, b=b: _ts_render(fs, a, b, _JAVA_TYPES if outline else (), src))
        return _register(syms, Symbol(name, kind, fs, node.start_point[0] + 1, value=value[:400], loader=loader),
                         bare=bare, merge=merge)

    def walk(body, owner: str, owner_kind: str, class_paths: list[str], feign: bool, props_prefix: str | None):
        for m in body.named_children:
            t = m.type
            if t in _JAVA_TYPES:
                visit_type(m)
            elif t == "enum_body_declarations":
                walk(m, owner, owner_kind, class_paths, feign, props_prefix)
            elif t == "enum_constant":
                n = _txt(src, m.child_by_field_name("name"))
                s = rec(f"{owner}.{n}", "constant", m, bare=False, value=_txt(src, m))
                syms.setdefault(n, s)
            elif t in ("method_declaration", "constructor_declaration", "compact_constructor_declaration"):
                nm = m.child_by_field_name("name")
                n = _txt(src, nm) if nm is not None else owner
                handler = rec(f"{owner}.{n}", "function", m, bare=False, merge=True)
                anns = _java_annotations(src, m)
                for ann, args in anns:
                    if ann in _SPRING_VERBS and not feign:
                        verbs = ([_SPRING_VERBS[ann]] if _SPRING_VERBS[ann] else
                                 [v.split(".")[-1] for v in args.get("method", [])] or ["ANY"])
                        paths = args.get("value") or args.get("path") or [""]
                        _PENDING.append({"java": True, "owner": owner, "owner_kind": owner_kind,
                                         "method": n, "verbs": verbs, "paths": paths, "class_paths": class_paths,
                                         "handler": handler, "file": fs})
                params = m.child_by_field_name("parameters")
                for prm in (params.named_children if params else []):
                    java_value_injection(prm, f"{owner}.{n}")
            elif t in ("field_declaration", "constant_declaration"):
                words = set(_txt(src, next((c for c in m.children if c.type == "modifiers"), m)).split()) \
                    if any(c.type == "modifiers" for c in m.children) else set()
                const = {"static", "final"} <= words or owner_kind == "interface_declaration" or t == "constant_declaration"
                for d in m.children_by_field_name("declarator"):
                    n = _txt(src, d.child_by_field_name("name"))
                    val = d.child_by_field_name("value")
                    vtext = _txt(src, val) if val is not None else ""
                    s = rec(f"{owner}.{n}", "constant" if const else "field", m, bare=False, value=vtext)
                    if const:
                        syms.setdefault(n, s)
                        if (sv := _string_value(src, val)) is not None:
                            _JAVA_CONST[f"{owner}.{n}"] = sv
                            _JAVA_CONST.setdefault(n, sv)
                    if props_prefix is not None and "static" not in words:
                        key = f"{props_prefix}.{_kebab(n)}"
                        _cfg(key, "bound", fs, m.start_point[0] + 1,
                             f"{owner}.{n} = {vtext or '(no default)'}   (@ConfigurationProperties \"{props_prefix}\")")
                java_value_injection(m, f"{owner}")

    def java_value_injection(decl, where: str):
        for ann, args in _java_annotations(src, decl):
            if ann != "Value":
                continue
            for v in args.get("value", []):
                for key, default in re.findall(r"\$\{([^:}]+)(?::([^}]*))?\}", v):
                    _cfg(key, "used", fs, decl.start_point[0] + 1,
                         f"{_txt(src, decl)}   (in {where}" + (f"; default {default}" if default else "") + ")")

    def visit_type(node):
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = _txt(src, name_node)
        rec(name, "class", node, outline=True)
        anns = dict((a, args) for a, args in _java_annotations(src, node))
        class_paths = [""]
        if "RequestMapping" in anns:
            class_paths = anns["RequestMapping"].get("value") or anns["RequestMapping"].get("path") or [""]
        feign = "FeignClient" in anns
        props = None
        if "ConfigurationProperties" in anns:
            cp = anns["ConfigurationProperties"]
            vals = cp.get("prefix") or cp.get("value") or []
            props = vals[0] if vals and not vals[0].startswith("@ref:") else None
        ifaces = node.child_by_field_name("interfaces")
        if ifaces is not None:
            for tid in re.findall(r"[A-Z]\w*", _txt(src, ifaces).replace("implements", "")):
                _JAVA_IMPLEMENTS.setdefault(tid, []).append(name)
        if node.type == "record_declaration" and props:
            for prm in (node.child_by_field_name("parameters").named_children
                        if node.child_by_field_name("parameters") else []):
                pn = prm.child_by_field_name("name")
                if pn is not None:
                    _cfg(f"{props}.{_kebab(_txt(src, pn))}", "bound", fs, prm.start_point[0] + 1,
                         f"{name}({_txt(src, prm)})   (@ConfigurationProperties record \"{props}\")")
        body = node.child_by_field_name("body")
        if body is not None:
            walk(body, name, node.type, class_paths, feign, props)

    for top in tree.root_node.named_children:
        if top.type in _JAVA_TYPES:
            visit_type(top)
    if b"getenv" in src:
        for n in _ts_iter(tree.root_node, {"method_invocation"}):
            if _txt(src, n.child_by_field_name("name") or n) == "getenv":
                args = n.child_by_field_name("arguments")
                key = _string_value(src, args.named_children[0]) if args and args.named_children else None
                if key:
                    _cfg(key, "read", fs, n.start_point[0] + 1, _line_of(src, n))
    return count


def _ts_iter(root, types: set[str]):
    stack = [root]
    while stack:
        n = stack.pop()
        if n.type in types:
            yield n
        if n.type not in ("string", "string_literal", "template_string", "comment", "line_comment", "block_comment"):
            stack.extend(reversed(n.children))


def _line_of(src: bytes, node) -> str:
    a = src.rfind(b"\n", 0, node.start_byte) + 1
    b = src.find(b"\n", node.end_byte)
    return src[a:b if b >= 0 else len(src)].decode("utf-8", "replace").strip()


# ── JavaScript / TypeScript

_JS_FUNCS = ("arrow_function", "function_expression", "function", "generator_function")
_JS_CLASSES = ("class_declaration", "abstract_class_declaration", "class")
_NEST_VERBS = {"Get": "GET", "Post": "POST", "Put": "PUT", "Delete": "DELETE", "Patch": "PATCH",
               "Options": "OPTIONS", "Head": "HEAD", "All": "ANY"}
_ROUTER_CTORS = re.compile(r"^(?:express\.Router|Router|express|fastify|Fastify|new\s+Hono|new\s+Router|"
                           r"new\s+KoaRouter|KoaRouter|createRouter|polka|restify\.createServer)\b")
_CLIENT_CTORS = re.compile(r"^(?:axios|ky|got|fetch|superagent|request|supertest|new\s+HttpClient)\b")
_ROUTER_NAMES = re.compile(r"^(?:app|router|server|api|routes?|\w*[Rr]outer|\w*[Aa]pp)$")


def _js_resolve_module(importer: str, spec: str) -> str | None:
    if not spec.startswith("."):
        return None
    base = (Path(importer).parent / spec)
    swapped = []
    if base.suffix in (".js", ".mjs", ".cjs", ".jsx"):          # TypeScript NodeNext: './x.js' is x.ts on disk
        swapped = [base.with_suffix(s) for s in (".ts", ".tsx", ".mts", ".cts")]
    for cand in [base] + swapped + [base.with_name(base.name + s) for s in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")] \
            + [base / f"index{s}" for s in (".ts", ".tsx", ".js", ".jsx", ".mjs")]:
        if cand.is_file():
            return str(cand.resolve())
    return None


def _decorators(src: bytes, nodes) -> list[tuple[str, list]]:
    out = []
    for d in nodes:
        expr = d.named_children[0] if d.named_children else None
        if expr is None:
            continue
        if expr.type == "call_expression":
            name = _txt(src, expr.child_by_field_name("function")).split(".")[-1]
            args = expr.child_by_field_name("arguments")
            out.append((name, list(args.named_children) if args else []))
        else:
            out.append((_txt(src, expr).split(".")[-1], []))
    return out


def _nest_paths(src: bytes, args: list) -> list[str]:
    if not args:
        return [""]
    a = args[0]
    if (s := _string_value(src, a)) is not None:
        return [s]
    if a.type == "array":
        return [s for c in a.named_children if (s := _string_value(src, c)) is not None] or [""]
    if a.type == "object":
        for pair in a.named_children:
            if pair.type == "pair" and _txt(src, pair.child_by_field_name("key")).strip("'\"") == "path":
                return _nest_paths(src, [pair.child_by_field_name("value")])
    return [""]


def index_js_file(p: Path, syms: dict[str, Symbol], root: Path) -> int:
    loaded = _ts_load(str(p))
    if loaded is None:
        return 0
    src, tree = loaded
    fs, rp, count = str(p), str(p.resolve()), 0
    binds: dict[str, tuple] = {}
    routers: set[str] = set()
    clients: set[str] = set()

    def rec(name, kind, node, start=None, bare=True, merge=False, value="", outline=False):
        nonlocal count
        a, b = (start if start is not None else node.start_byte), node.end_byte
        count += 1
        loader = (lambda a=a, b=b: _ts_render(fs, a, b, _JS_CLASSES if outline else (), src))
        return _register(syms, Symbol(name, kind, fs, node.start_point[0] + 1, value=value[:400], loader=loader),
                         bare=bare, merge=merge)

    def object_keys(prefix: str, obj, start, depth: int = 0):
        if depth > 2:
            return
        for pair in obj.named_children:
            if pair.type != "pair":
                continue
            k = _txt(src, pair.child_by_field_name("key")).strip("'\"`")
            v = pair.child_by_field_name("value")
            rec(f"{prefix}.{k}", "constant", pair, bare=False, value=_txt(src, v) if v else "")
            if v is not None and v.type == "object":
                object_keys(f"{prefix}.{k}", v, None, depth + 1)

    def visit_class(node, start, decos):
        nm = node.child_by_field_name("name")
        name = _txt(src, nm) if nm is not None else "default"
        rec(name, "class", node, start=start, outline=True)
        cdec = dict(_decorators(src, decos))
        controller = "Controller" in cdec
        cpaths = _nest_paths(src, cdec["Controller"]) if controller else [""]
        body = node.child_by_field_name("body")
        pending_decos: list = []
        for m in (body.named_children if body else []):
            if m.type == "decorator":
                pending_decos.append(m)
                continue
            mstart = pending_decos[0].start_byte if pending_decos else None
            if m.type in ("method_definition", "abstract_method_signature", "method_signature"):
                mn = _txt(src, m.child_by_field_name("name"))
                handler = rec(f"{name}.{mn}", "function", m, start=mstart, bare=False, merge=True)
                if controller:
                    for dn, dargs in _decorators(src, pending_decos):
                        if dn in _NEST_VERBS:
                            for cp in cpaths:
                                for mp in _nest_paths(src, dargs):
                                    _PENDING.append({"nest": True, "verb": _NEST_VERBS[dn], "path": _join(cp, mp),
                                                     "handler": handler, "how": f"NestJS {name}.{mn}"})
            elif m.type in ("public_field_definition", "field_definition"):
                fnode = m.child_by_field_name("name") or m.child_by_field_name("property")
                if fnode is not None:
                    v = m.child_by_field_name("value")
                    rec(f"{name}.{_txt(src, fnode)}", "field", m, start=mstart, bare=False,
                        value=_txt(src, v) if v else "")
            pending_decos = []

    def visit_decl(node, start, decos, exported_default=False):
        t = node.type
        if t in ("function_declaration", "generator_function_declaration"):
            nm = node.child_by_field_name("name")
            rec(_txt(src, nm) if nm is not None else "default", "function", node, start=start)
        elif t in _JS_CLASSES:
            visit_class(node, start, decos + [c for c in node.children if c.type == "decorator"])
        elif t in ("lexical_declaration", "variable_declaration"):
            for d in node.named_children:
                if d.type != "variable_declarator":
                    continue
                nm, val = d.child_by_field_name("name"), d.child_by_field_name("value")
                if nm is None or nm.type != "identifier":
                    if nm is not None and nm.type == "object_pattern" and val is not None:
                        req = _require(val)
                        if req:
                            for c in nm.named_children:
                                local = _txt(src, c.child_by_field_name("value") or c).split(":")[-1].strip()
                                orig = _txt(src, c.child_by_field_name("key") or c).split(":")[0].strip()
                                binds[local] = ("attr", req, orig)
                    continue
                n = _txt(src, nm)
                vt = val.type if val is not None else ""
                vtext = _txt(src, val) if val is not None else ""
                if vt in _JS_FUNCS:
                    rec(n, "function", node, start=start)
                elif vt == "class":
                    visit_class(val, start or node.start_byte, decos)
                else:
                    rec(n, "constant", node, start=start, value=vtext)
                    if vt == "object":
                        object_keys(n, val, None)
                    if (req := _require(val)):
                        binds[n] = ("default", req)
                    if _ROUTER_CTORS.match(vtext):
                        routers.add(n)
                    elif _CLIENT_CTORS.match(vtext):
                        clients.add(n)
        elif t in ("interface_declaration", "type_alias_declaration"):
            rec(_txt(src, node.child_by_field_name("name")), "class", node, start=start)
        elif t == "enum_declaration":
            en = _txt(src, node.child_by_field_name("name"))
            rec(en, "class", node, start=start)
            body = node.child_by_field_name("body")
            for m in (body.named_children if body else []):
                mn = m.child_by_field_name("name") if m.type == "enum_assignment" else m
                if mn is not None and mn.type in ("property_identifier", "identifier", "string"):
                    rec(f"{en}.{_txt(src, mn).strip(chr(39) + chr(34))}", "constant", m, bare=False, value=_txt(src, m))

    def _require(val) -> str | None:
        if val is None:
            return None
        if val.type == "await_expression" and val.named_children:
            val = val.named_children[0]
        if val.type == "call_expression" and _txt(src, val.child_by_field_name("function")) == "require":
            args = val.child_by_field_name("arguments")
            spec = _string_value(src, args.named_children[0]) if args and args.named_children else None
            return _js_resolve_module(fs, spec) if spec else None
        return None

    for top in tree.root_node.named_children:
        t = top.type
        if t == "export_statement":
            decos = [c for c in top.children if c.type == "decorator"]
            decl = top.child_by_field_name("declaration")
            val = top.child_by_field_name("value")
            if decl is not None:
                visit_decl(decl, top.start_byte, decos)
                if any(c.type == "default" for c in top.children) and (dn := decl.child_by_field_name("name")) is not None:
                    _DEFAULT_EXPORT[rp] = _txt(src, dn)
            elif val is not None:
                if val.type == "identifier":
                    _DEFAULT_EXPORT[rp] = _txt(src, val)
                elif val.type in _JS_FUNCS or val.type in _JS_CLASSES:
                    visit_decl(val, top.start_byte, decos) if val.type in _JS_CLASSES else \
                        rec("default", "function", top)
                elif val.type == "object":
                    rec("default", "constant", top, value=_txt(src, val))
                    object_keys("default", val, None)
        elif t == "import_statement":
            srcn = top.child_by_field_name("source")
            mod = _js_resolve_module(fs, _string_value(src, srcn) or "") if srcn is not None else None
            clause = next((c for c in top.named_children if c.type == "import_clause"), None)
            if mod and clause is not None:
                for c in clause.named_children:
                    if c.type == "identifier":
                        binds[_txt(src, c)] = ("default", mod)
                    elif c.type == "namespace_import":
                        binds[_txt(src, c.named_children[-1])] = ("module", mod)
                    elif c.type == "named_imports":
                        for spec in c.named_children:
                            nm, al = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
                            if nm is not None:
                                binds[_txt(src, al or nm)] = ("attr", mod, _txt(src, nm))
        elif t in ("function_declaration", "generator_function_declaration", "class_declaration",
                   "abstract_class_declaration", "lexical_declaration", "variable_declaration",
                   "interface_declaration", "type_alias_declaration", "enum_declaration"):
            visit_decl(top, None, [])
        elif t == "expression_statement" and top.named_children and top.named_children[0].type == "assignment_expression":
            asg = top.named_children[0]
            left, right = _txt(src, asg.child_by_field_name("left")), asg.child_by_field_name("right")
            if left == "module.exports" and right is not None:
                if right.type == "identifier":
                    _DEFAULT_EXPORT[rp] = _txt(src, right)
                elif right.type == "object":
                    # A CommonJS module is almost always required under its file name
                    # (`const config = require('./config')`), so its keys are `config.key` too.
                    stem = p.stem if p.stem != "index" else p.parent.name
                    for pair in right.named_children:
                        if pair.type == "pair" and (v := pair.child_by_field_name("value")) is not None:
                            k = _txt(src, pair.child_by_field_name("key")).strip("'\"")
                            kind = "function" if v.type in _JS_FUNCS else "constant"
                            rec(k, kind, pair, value=_txt(src, v))
                            rec(f"{stem}.{k}", kind, pair, value=_txt(src, v))
                        elif pair.type == "method_definition":
                            rec(_txt(src, pair.child_by_field_name("name")), "function", pair)
                elif right.type in _JS_FUNCS:
                    nm = right.child_by_field_name("name")
                    rec(_txt(src, nm) if nm is not None else "module.exports", "function", top)
            elif re.fullmatch(r"(?:module\.)?exports\.\w+", left) and right is not None:
                rec(left.split(".")[-1], "function" if right.type in _JS_FUNCS else "constant", top,
                    value=_txt(src, right))

    _BINDINGS[rp] = binds
    toplevel = {n for (f, n) in _BY_FILE if f == rp} | set(binds)
    _js_calls(p, src, tree, root, routers, clients, binds, toplevel)
    return count


def _enclosing_function(src: bytes, node) -> str | None:
    """Name of the function a node sits in: `function f() {}`, `const f = () => {}`, `f() {}`."""
    n = node.parent
    while n is not None:
        if n.type in ("function_declaration", "generator_function_declaration", "method_definition"):
            nm = n.child_by_field_name("name")
            return _txt(src, nm) if nm is not None else None
        if n.type in ("arrow_function", "function_expression", "function") and n.parent is not None \
                and n.parent.type == "variable_declarator":
            return _txt(src, n.parent.child_by_field_name("name"))
        n = n.parent
    return None


def _js_router_ref(src: bytes, rp: str, obj, toplevel: set[str]) -> tuple:
    """The router a call is made on. A router made inside a factory function
    (`function makeRoutes() { const r = new Hono(); r.get(...); return r }`) is
    identified by the factory, because that is what gets mounted: app.route('/x', makeRoutes())."""
    name = _txt(src, obj) if obj is not None else ""
    if name not in toplevel and (fn := _enclosing_function(src, obj)):
        return ("node", rp, f"{fn}()")
    return ("js", rp, name)


def _js_calls(p: Path, src: bytes, tree, root: Path, routers: set[str], clients: set[str], binds: dict,
              toplevel: set[str]) -> None:
    """Express/Hono/Fastify-style routes and mounts, NestJS global prefix, env reads, Next.js file routes."""
    fs, rp = str(p), str(p.resolve())
    routers, clients = set(routers), set(clients)
    for dcl in _ts_iter(tree.root_node, {"variable_declarator"}):
        nm, val = dcl.child_by_field_name("name"), dcl.child_by_field_name("value")
        if nm is not None and val is not None and nm.type == "identifier":
            vt = _txt(src, val)
            if val.type == "await_expression":
                vt = vt[len("await"):].lstrip()
            if _ROUTER_CTORS.match(vt):
                routers.add(_txt(src, nm))
            elif _CLIENT_CTORS.match(vt):
                clients.add(_txt(src, nm))
    for n in _ts_iter(tree.root_node, {"call_expression", "member_expression", "subscript_expression"}):
        if n.type in ("member_expression", "subscript_expression"):
            t = _txt(src, n)
            m = re.match(r"(?:process\.env|import\.meta\.env)(?:\.([A-Za-z_]\w*)|\[\s*['\"]([^'\"]+)['\"]\s*\])$", t)
            if m:
                key = m.group(1) or m.group(2)
                default = ""
                par = n.parent
                if par is not None and par.type == "binary_expression" and par.child_by_field_name("left") == n:
                    op = _txt(src, par)[len(t):].lstrip()[:2]
                    if op in ("||", "??"):
                        default = f"   (default {_txt(src, par.child_by_field_name('right'))[:60]})"
                _cfg(key, "read", fs, n.start_point[0] + 1, _line_of(src, n) + default)
            continue
        fn = n.child_by_field_name("function")
        args = n.child_by_field_name("arguments")
        if fn is None or args is None or fn.type != "member_expression":
            continue
        prop = _txt(src, fn.child_by_field_name("property"))
        obj = fn.child_by_field_name("object")
        argv = list(args.named_children)
        if prop == "setGlobalPrefix" and argv and (s := _string_value(src, argv[0])) is not None:
            _NEST_PREFIX.append(s)
            continue
        if (prop == "use" and argv) or (prop == "route" and len(argv) == 2):      # express use / hono route
            prefix = _string_value(src, argv[0]) if len(argv) >= 2 else ""
            target = argv[-1] if len(argv) >= 2 else argv[0]
            if prefix is not None and obj is not None and obj.type in ("identifier", "member_expression"):
                ref = None
                if target.type == "identifier":
                    ref = ("js", rp, _txt(src, target))
                elif target.type == "call_expression":
                    callee = target.child_by_field_name("function")
                    cname = _txt(src, callee) if callee is not None else ""
                    if cname == "require":
                        a2 = target.child_by_field_name("arguments")
                        spec = _string_value(src, a2.named_children[0]) if a2 and a2.named_children else None
                        mod = _js_resolve_module(fs, spec) if spec else None
                        ref = ("js-default", mod) if mod else None
                    elif callee is not None and callee.type == "identifier":
                        ref = ("js-call", rp, cname)                    # app.use('/x', makeRouter(deps))
                if ref:
                    _EDGES.append((_js_router_ref(src, rp, obj, toplevel), ref, prefix))
            continue
        if prop not in HTTP_VERBS + ("all",) or not argv:
            continue
        path = _string_value(src, argv[0])
        chain_path = None
        if obj is not None and obj.type == "call_expression":        # router.route('/x').get(h)
            inner = obj
            while inner is not None and inner.type == "call_expression":
                ifn = inner.child_by_field_name("function")
                if ifn is not None and ifn.type == "member_expression" \
                        and _txt(src, ifn.child_by_field_name("property")) == "route":
                    ia = inner.child_by_field_name("arguments")
                    chain_path = _string_value(src, ia.named_children[0]) if ia and ia.named_children else None
                    obj = ifn.child_by_field_name("object")
                    break
                inner = ifn.child_by_field_name("object") if ifn is not None and ifn.type == "member_expression" else None
            if chain_path is None:
                continue
            path, handlers = chain_path, argv
        else:
            handlers = argv[1:]
        if path is None or not (path.startswith("/") or path == "*"):
            continue
        if not handlers or handlers[-1].type in ("object", "string", "number", "template_string", "array"):
            continue                                                   # axios.get('/x', {params}) - a client call
        oname = _txt(src, obj) if obj is not None else ""
        if oname in clients or _CLIENT_CTORS.match(oname):
            continue
        if not (oname in routers or _ROUTER_NAMES.match(oname.split(".")[-1])):
            continue
        stmt = n
        while stmt.parent is not None and stmt.parent.type not in ("program", "statement_block"):
            stmt = stmt.parent
        a, b = stmt.start_byte, stmt.end_byte
        call_sym = Symbol(f"{prop.upper()} {path}", "function", fs, n.start_point[0] + 1,
                          loader=lambda a=a, b=b: _ts_render(fs, a, b, (), src))
        last = handlers[-1]
        href = None
        if last.type == "identifier":
            href = ("js", rp, _txt(src, last))
        elif last.type == "member_expression":
            href = ("js-member", rp, _txt(src, last.child_by_field_name("object")),
                    _txt(src, last.child_by_field_name("property")))
        _PENDING.append({"node_ref": _js_router_ref(src, rp, obj, toplevel),
                         "verb": "ANY" if prop == "all" else prop.upper(), "path": path,
                         "handler": call_sym, "handler_ref": href, "how": f"{oname}.{prop} in {p.name}"})

    # Next.js file-based routes
    rel = p.relative_to(root).as_posix() if p.is_relative_to(root) else p.as_posix()
    segs = rel.split("/")
    if p.stem == "route" and "app" in segs[:-1]:
        i = len(segs) - 2 - segs[:-1][::-1].index("app")
        route = [s for s in segs[i + 1:-1] if not (s.startswith("(") and s.endswith(")")) and not s.startswith("@")]
        for verb in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
            h = _BY_FILE.get((rp, verb))
            if h is not None:
                _add_route(verb, _join(*route), h, f"Next.js app route {rel}")
    elif "pages" in segs[:-1] and "api" in segs:
        i = len(segs) - 2 - segs[:-1][::-1].index("pages")
        route = segs[i + 1:-1] + ([] if p.stem == "index" else [p.stem])
        h = _BY_FILE.get((rp, _DEFAULT_EXPORT.get(rp, "default")))
        if h is not None and route and route[0] == "api":
            _add_route("ANY", _join(*route), h, f"Next.js pages API route {rel}")


# ───────────────────────────────────────────────── 1e. configuration files

_OPENAPI_HEAD = re.compile(rb'^\s*"?(?:openapi|swagger)"?\s*:', re.M)


def index_openapi_file(p: Path) -> int:
    """Routes from an OpenAPI / Swagger document. In API-first projects the
    controller code is generated from this file, and each operationId names the
    method that implements it - so a spec sentence pairs with the contract AND
    the code. Handlers are resolved after all code is indexed."""
    text = p.read_text(encoding="utf-8", errors="replace")
    try:
        if p.suffix == ".json":
            doc = json.loads(text)
        else:
            import yaml
            doc = yaml.safe_load(text)
    except Exception as e:  # noqa: BLE001
        _NOTES.append(f"skipped OpenAPI {p}: {type(e).__name__}")
        return 0
    if not isinstance(doc, dict) or not isinstance(doc.get("paths"), dict):
        return 0
    base = doc.get("basePath", "")
    servers = doc.get("servers") or []
    if not base and servers and isinstance(servers[0], dict):
        url = str(servers[0].get("url", ""))
        base = re.sub(r"^[a-z]+://[^/]+", "", url) if "{" not in url else ""
    n = 0
    for path, item in doc["paths"].items():
        if not isinstance(item, dict):
            continue
        for verb, op in item.items():
            if verb.lower() not in HTTP_VERBS or not isinstance(op, dict):
                continue
            summary = {k: op[k] for k in ("operationId", "summary", "description", "parameters", "requestBody",
                                          "responses", "security") if k in op}
            _PENDING.append({"openapi": True, "verb": verb.upper(), "path": _join(base, path),
                             "operation_id": op.get("operationId"), "file": str(p),
                             "contract": json.dumps(summary, ensure_ascii=False, default=str)[:900]})
            n += 1
    return n


# an env template: `.env.example` and co., also after a name (`app.env.example`, never `.env.x.env.example`)
_ENV_TEMPLATES = re.compile(r"^(?:(?:[\w-][\w.-]*)?\.env\.(?:example|sample|template|dist|defaults)"
                            r"|(?:example|sample)\.env|env\.example)$")
_SPRING_CONFIG = re.compile(r"^(?:application|bootstrap)(?:-([\w.\-]+))?\.(?:properties|ya?ml)$")


def index_config_file(p: Path) -> int:
    """Spring application*.yml / .properties and .env templates -> config keys.
    A real `.env` is never read: it holds secrets and no spec is about it."""
    fs, count = str(p), 0
    text = p.read_text(encoding="utf-8", errors="replace")
    m = _SPRING_CONFIG.match(p.name)
    profile = m.group(1) if m else None
    if _ENV_TEMPLATES.match(p.name):
        for i, line in enumerate(text.split("\n"), 1):
            mm = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
            if mm:
                val = _secret_value(mm.group(1), mm.group(2).strip().strip("'\""))
                _cfg(mm.group(1), "defined", fs, i, f"{mm.group(1)}={val}   ({p.name})", value=val)
                count += 1
    elif p.suffix == ".properties":
        lines = text.split("\n")
        i = 0
        while i < len(lines):
            start, line = i + 1, lines[i]
            while line.rstrip().endswith("\\") and i + 1 < len(lines):
                i += 1
                line = line.rstrip()[:-1] + lines[i].lstrip()
            i += 1
            s = line.strip()
            if not s or s[0] in "#!":
                continue
            mm = re.match(r"((?:\\.|[^=:\s])+)\s*[=:\s]\s*(.*)$", s)
            if mm:
                key = mm.group(1).replace("\\", "")
                val = _secret_value(key, mm.group(2))
                _cfg(key, "defined", fs, start, f"{key}={val}" + (f"   [profile {profile}]" if profile else ""),
                     value=val, profile=profile)
                count += 1
    else:
        try:
            import yaml
        except ImportError:
            _MISSING[".yml"] = "pyyaml"
            return 0
        try:
            # Maven resource filtering (`version: @revision@-@maven.build.timestamp@`) is not YAML
            # until Maven runs: quote any value that starts with '@'.
            filtered = re.sub(r"(?m)^(\s*(?:-\s+|[^#\n:]+:\s+))(@[^\n#]*?)\s*$",
                              lambda m: m.group(1) + "'" + m.group(2).replace("'", "''") + "'", text)
            docs = list(yaml.compose_all(filtered, Loader=yaml.SafeLoader))
        except yaml.YAMLError as e:
            _NOTES.append(f"skipped {fs}: not valid YAML ({str(e).splitlines()[0][:80]})")
            return 0
        for doc in docs:
            if doc is None:
                continue
            rows: list[tuple[str, int, str]] = []

            def flat(node, prefix: str):
                if isinstance(node, yaml.MappingNode):
                    for k, v in node.value:
                        flat(v, f"{prefix}.{k.value}" if prefix else str(k.value))
                elif isinstance(node, yaml.SequenceNode):
                    for idx, item in enumerate(node.value):
                        flat(item, f"{prefix}[{idx}]")
                elif isinstance(node, yaml.ScalarNode):
                    rows.append((prefix, node.start_mark.line + 1, node.value))

            flat(doc, "")
            doc_profile = profile
            for key, _, val in rows:
                if key in ("spring.config.activate.on-profile", "spring.profiles"):
                    doc_profile = val
            for key, line, val in rows:
                val = _secret_value(key, val)
                _cfg(key, "defined", fs, line, f"{key}: {val}" + (f"   [profile {doc_profile}]" if doc_profile else ""),
                     value=val, profile=doc_profile)
                count += 1
    return count


# ────────────────────────────────────────────── 1f. index everything, resolve

def _discover(root: Path, ignore: tuple[str, ...]):
    """Walk once, pruning ignored folders (never descend into node_modules)."""
    ign = set(ignore)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ign)
        for f in filenames:
            yield Path(dirpath) / f


def _resolve_ref(ref: tuple) -> tuple[str, str] | None:
    """A router/handler reference -> (file, name) of the thing it points at."""
    kind = ref[0]
    if kind == "node":
        return (ref[1], ref[2])
    if kind == "name":                                   # Python local or imported name
        _, rp, name = ref
        b = _BINDINGS.get(rp, {}).get(name)
        if b and b[0] == "attr":
            return (b[1], b[2])
        return (rp, name)
    if kind == "attr":                                   # Python module.attr
        _, rp, mod, attr = ref
        b = _BINDINGS.get(rp, {}).get(mod)
        return (b[1], attr) if b and b[0] == "module" else None
    if kind in ("module-str", "module-ref"):             # Django include()
        if kind == "module-str":
            _, rp, mod = ref
            files = {f for (f, _) in _BY_FILE} | set(_BINDINGS)
            target = _py_module_file(Path(rp), mod, 0, files)
        else:
            b = _BINDINGS.get(ref[1], {}).get(ref[2]) if len(ref) == 3 else None
            target = b[1] if b and b[0] == "module" else None
        return (target, "urlpatterns") if target else None
    if kind == "js":                                     # JS identifier: local or imported
        _, rp, name = ref
        b = _BINDINGS.get(rp, {}).get(name)
        if b is None:
            return (rp, name)
        if b[0] == "default":
            return (b[1], _DEFAULT_EXPORT.get(b[1], "default"))
        if b[0] == "attr":
            return (b[1], b[2])
        return None
    if kind == "js-default":
        return (ref[1], _DEFAULT_EXPORT.get(ref[1], "default"))
    if kind == "js-call":                                # a router factory: makeRoutes(...)
        _, rp, fn = ref
        b = _BINDINGS.get(rp, {}).get(fn)
        if b and b[0] == "attr":
            return (b[1], f"{b[2]}()")
        if b and b[0] == "default":
            return (b[1], f"{_DEFAULT_EXPORT.get(b[1], 'default')}()")
        return (rp, f"{fn}()")
    if kind == "js-member":                              # controller.list / OrdersController.list
        _, rp, obj, prop = ref
        b = _BINDINGS.get(rp, {}).get(obj)
        if b and b[0] in ("module", "default"):
            return (b[1], prop)
        target = (b[1], f"{b[2]}.{prop}") if b and b[0] == "attr" else (rp, f"{obj}.{prop}")
        return target
    return None


def _prefixes(node: tuple[str, str] | None, seen: frozenset = frozenset()) -> list[str]:
    """Every mount prefix above a router: app.use('/api', r) / include_router(r, prefix=...)
    / Django include(). A router's own prefix (APIRouter(prefix=...)) is added by the caller."""
    if node is None:
        return [""]
    out = []
    for parent_ref, child_ref, prefix in _EDGES:
        if _resolve_ref(child_ref) != node:
            continue
        parent = _resolve_ref(parent_ref)
        if parent is None or parent in seen:
            continue
        for pp in _prefixes(parent, seen | {node}):
            out.append(_join(pp, _LOCAL_PREFIX.get(parent, ""), prefix))
    return out or [""]


def _finish_routes() -> None:
    impl_cache: dict[str, list[str]] = _JAVA_IMPLEMENTS
    nest_prefix = _NEST_PREFIX[0] if _NEST_PREFIX else ""
    openapi_ops: list[dict] = []
    by_member: dict[str, list[Symbol]] = {}
    for name, lst in _BY_NAME.items():
        if "." in name:
            by_member.setdefault(name.rsplit(".", 1)[1], []).extend(lst)
    for r in _PENDING:
        if r.get("java"):
            def const(v: str) -> str:
                def one(ref: str) -> str:
                    ref = ref.strip()
                    if ref.startswith('"') and ref.endswith('"'):
                        return ref[1:-1]
                    return _JAVA_CONST.get(ref) or _JAVA_CONST.get(ref.split(".")[-1]) or "{" + ref + "}"
                if v.startswith("@ref:"):
                    return one(v[5:])
                if v.startswith("@expr:"):
                    return "".join(one(part) for part in re.split(r"\s*\+\s*(?=(?:[^\"]*\"[^\"]*\")*[^\"]*$)", v[6:]))
                return v
            handler, how = r["handler"], f"Spring {r['owner']}.{r['method']}"
            extra, extra_raws = "", None
            if r["owner_kind"] == "interface_declaration":      # API-first: route on the interface
                for cls in impl_cache.get(r["owner"], []):
                    impl = next(iter(_BY_NAME.get(f"{cls}.{r['method']}", [])), None)
                    if impl is not None:
                        extra = f"declared on interface {r['owner']}.{r['method']}:\n" + \
                                "\n".join("// " + ln for ln in r["handler"].source.split("\n")[:6])
                        handler, how = impl, f"Spring {cls}.{r['method']} implementing {r['owner']}"
                        extra_raws = r["handler"].raws
                        break
            for cp in r["class_paths"]:
                for mp in r["paths"]:
                    for verb in r["verbs"]:
                        _add_route(verb, _join(const(cp), const(mp)), handler, how, extra, extra_raws)
            continue
        if r.get("nest"):
            _add_route(r["verb"], _join(nest_prefix, r["path"]), r["handler"], r["how"])
            continue
        if r.get("openapi"):
            openapi_ops.append(r)
            continue
        node = _resolve_ref(r["node_ref"])
        handler = r.get("handler")
        if r.get("handler_ref"):
            target = _resolve_ref(r["handler_ref"])
            found = _BY_FILE.get(target) if target else None
            if found is not None and handler is not None and handler.kind == "function" and handler is not found:
                call, fn = handler, found
                handler = Symbol(call.name, "function", call.file, call.line,
                                 loader=lambda c=call, f=fn: c.source + "\n\n" + f.source)
            elif found is not None and handler is None:
                handler = found
                if found.kind == "class":                     # Django class-based view: one route per method
                    for verb in HTTP_VERBS:
                        m = _BY_FILE.get((str(Path(found.file).resolve()), f"{found.name}.{verb}"))
                        if m is not None:
                            for pre in _prefixes(node):
                                _add_route(verb, _join(pre, _LOCAL_PREFIX.get(node, ""), r["path"]), m, r["how"])
        for pre in _prefixes(node):
            _add_route(r["verb"], _join(pre, _LOCAL_PREFIX.get(node, ""), r["path"]), handler, r["how"])
    # OpenAPI operations last, so code routes win. An operation becomes a route only when the
    # code doesn't declare it (API-first: the interface is generated at build time) AND its
    # operationId names a method in server-side code. Client contracts (APIs this service
    # CALLS) and duplicated contract versions are left out - and a contract is never shown
    # to the model as if it were code.
    skipped, seen = 0, set()
    for r in openapi_ops:
        key = (r["verb"], _norm_path(_fill_placeholders(r["path"])))
        if key in seen or route_lookup(r["verb"], r["path"]):
            seen.add(key)
            continue
        cands = [s for s in by_member.get(r["operation_id"] or "", []) if s.kind == "function"
                 and not _is_test(s.file)
                 and re.search(r"(?i)controller|resource|endpoint|handler|router|views?", Path(s.file).name)
                 and not re.search(r"(?i)client|feign|gateway", Path(s.file).name)]
        if not cands:
            skipped += 1
            continue
        seen.add(key)
        _add_route(r["verb"], r["path"], cands[0],
                   f"path from OpenAPI {Path(r['file']).name}, operationId {r['operation_id']} -> {cands[0].name}")
    if skipped:
        _NOTES.append(f"{skipped} OpenAPI operations not used as routes: no server-side implementation in source "
                      f"(client contracts, or code generated at build time - see --ignore to include target/)")


# Registries a per-file indexer writes. Each file is indexed against empty ones and what it
# wrote is kept, so a long-running process (jevmcp_server.py) re-parses only the files that
# changed and replays the rest; the cross-file passes then run on the merged result.
_PER_FILE = ("_BY_FILE", "_BY_NAME", "_ROUTES", "_CFG", "_BINDINGS", "_LOCAL_PREFIX", "_EDGES", "_PENDING",
             "_JAVA_CONST", "_JAVA_IMPLEMENTS", "_DEFAULT_EXPORT", "_NEST_PREFIX", "_NOTES")


def _captured(p: Path, run: Callable[[dict], int]) -> tuple[int, dict]:
    """Run one file's indexer against empty registries; return its count and what it wrote."""
    g = globals()
    saved = {n: g[n] for n in _PER_FILE}
    fresh = {n: type(saved[n])() for n in _PER_FILE}
    g.update(fresh)
    local: dict[str, Symbol] = {}
    try:
        count = run(local)
    except Exception as e:  # noqa: BLE001 - one odd file must not stop a 10,000-file run
        count = 0
        fresh["_NOTES"].append(f"skipped {p}: {type(e).__name__}: {e}")
    finally:
        g.update(saved)
    fresh["syms"] = local
    return count, fresh


def _replay(c: dict, syms: dict[str, Symbol]) -> None:
    """Merge one file's contribution, with the same first-wins / last-wins rules as indexing
    the files one after another."""
    for n in ("_BY_FILE", "_BINDINGS", "_LOCAL_PREFIX", "_DEFAULT_EXPORT"):     # keyed by file: no clashes
        globals()[n].update(c[n])
    for n in ("_BY_NAME", "_ROUTES", "_JAVA_IMPLEMENTS"):
        reg = globals()[n]
        for k, v in c[n].items():
            reg.setdefault(k, []).extend(v)
    _PENDING.extend(dict(r) for r in c["_PENDING"])
    for n in ("_EDGES", "_NEST_PREFIX", "_NOTES"):
        globals()[n].extend(c[n])
    for k, v in c["_JAVA_CONST"].items():             # Owner.NAME: last wins; bare NAME: first wins
        if "." in k:
            _JAVA_CONST[k] = v
        else:
            _JAVA_CONST.setdefault(k, v)
    for k, e in c["_CFG"].items():                    # the rules of _cfg(), applied to a whole file
        m = _CFG.get(k)
        if m is None:
            _CFG[k] = {**e, "rows": list(e["rows"])}
            continue
        if not any(r[0] == "defined" for r in m["rows"]) and any(r[0] == "defined" for r in e["rows"]):
            m["key"], m["file"], m["line"] = e["key"], e["file"], e["line"]
        if m["value"] is None:
            m["value"] = e["value"]
        m["rows"].extend(e["rows"])
    for k, v in c["syms"].items():
        syms.setdefault(k, v)


def index_code(root: Path, ignore: tuple[str, ...],
               cache: dict | None = None) -> tuple[dict[str, Symbol], dict[str, int]]:
    """Everything a spec could name: symbols, routes and configuration keys.

    `cache` (a dict the caller keeps between calls) holds each file's contribution under
    its path, modification time and size; files that have not changed are not parsed
    again. Python and JS/TS imports resolve against the set of files that exist, so when
    files are added or removed those languages are parsed again in full."""
    _reset()
    _ts_load.cache_clear()
    syms: dict[str, Symbol] = {}
    counts = {"Python": 0, "Java": 0, "JavaScript": 0, "TypeScript": 0}
    code, configs, openapi = [], [], []
    for p in _discover(root, ignore):
        suf, name = p.suffix, p.name
        if suf == ".py" or suf in TREE_SITTER:
            if name.endswith((".d.ts", ".min.js", ".bundle.js")):
                continue
            try:
                if p.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            code.append(p)
        elif _SPRING_CONFIG.match(name) or _ENV_TEMPLATES.match(name):
            configs.append(p)
        elif suf in (".yaml", ".yml", ".json") and name != "package.json" and not name.endswith("lock.json"):
            try:
                if p.stat().st_size < MAX_FILE_BYTES:
                    with open(p, "rb") as fh:
                        if _OPENAPI_HEAD.search(fh.read(4096)):
                            openapi.append(p)
            except OSError:
                pass
    # a file whose name is not valid UTF-8 cannot be named in a map, a reply or a request: set aside, and said.
    # Its name within the root is what counts: a root that is not valid UTF-8 is the CLI's to refuse (see run)
    if odd := [p for p in (*code, *configs, *openapi) if not _utf8(p.relative_to(root).as_posix())]:
        code, configs, openapi = ([p for p in ps if p not in odd] for ps in (code, configs, openapi))
        _NOTES.append(f"{len(odd)} code or config file(s) were left out because their names are not valid UTF-8, "
                      f"so a map cannot name them: {', '.join(_readable(str(p)) for p in odd[:10])}"
                      f"{' ...' if len(odd) > 10 else ''}. Rename them to check them.")
    code.sort(key=lambda p: (_is_test(str(p)), p.as_posix()))
    py_files = {str(p.resolve()) for p in code if p.suffix == ".py"}
    for f in py_files:
        fp = Path(f)
        _PY_BY_TAIL.setdefault(fp.parent.name + "/__init__.py" if fp.name == "__init__.py" else fp.name, []).append(f)
    configs.sort(key=lambda p: (_is_test(str(p)), p.as_posix()))
    openapi.sort()
    if cache is not None:
        present = frozenset(str(p) for p in (*code, *configs, *openapi))
        if cache.get("_files") != present:            # Python/JS imports may now resolve differently
            keep = {str(p) for p in code if p.suffix == ".java"} | {str(p) for p in (*configs, *openapi)}
            for k in [k for k in cache if k != "_files" and k not in keep]:
                del cache[k]
            cache["_files"] = present

    def python(p: Path, local: dict) -> int:
        try:
            text = p.read_text(encoding="utf-8-sig")       # Python reads a file that starts with a byte-order mark
        except (UnicodeDecodeError, OSError):
            return 0
        return index_python_file(p, text, local, py_files)

    def one(p: Path, run: Callable[[dict], int]) -> int:
        stamp = None
        if cache is not None:
            try:
                st = p.stat()
                stamp = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
        hit = cache.get(str(p)) if cache is not None else None
        if hit is not None and stamp is not None and hit[0] == stamp:
            count, contrib = hit[1], hit[2]
        else:
            count, contrib = _captured(p, run)
            if cache is not None and stamp is not None:
                cache[str(p)] = (stamp, count, contrib)
        _replay(contrib, syms)
        return count

    for p in code:
        if p.suffix == ".py":
            counts["Python"] += one(p, lambda local, p=p: python(p, local))
        elif p.suffix == ".java":
            counts["Java"] += one(p, lambda local, p=p: index_java_file(p, local))
        else:
            counts[TREE_SITTER[p.suffix][0]] += one(p, lambda local, p=p: index_js_file(p, local, root))
    for p in configs:
        one(p, lambda local, p=p: index_config_file(p) or 0)
    for p in openapi:
        one(p, lambda local, p=p: index_openapi_file(p) or 0)
    _finish_routes()
    _finish_config(syms)
    counts["routes"] = sum(len(v) for v in _ROUTES.values())
    counts["config keys"] = len(_CONFIG)
    return syms, counts


def unindexed_sources(root: Path, ignore: tuple[str, ...]) -> dict[str, int]:
    """Source files we cannot index. A silent zero here once read as 'your spec
    is plain prose' when the real answer was 'this tool cannot see your code'."""
    seen: dict[str, int] = {}
    for p in _discover(root, ignore):
        if p.suffix in UNINDEXED or p.suffix in _MISSING:
            seen[p.suffix] = seen.get(p.suffix, 0) + 1
    return seen


# ──────────────────────────────────────────────────── 2. pair claims with code

SENT_SPLIT = re.compile(r"(?<=[.!?:])\s+(?=[A-Z`#\-*\d])|\n(?=[-*|#])")
# Chinese and Japanese are written with no space between words, and end a sentence with 。！？ (．
# in some technical Japanese) with no space after it; Korean puts spaces between words but its
# sentences start with no capital letter. Read as English, a whole Japanese sentence was one "word"
# - too short to keep - and a paragraph was never split.
# Ranges as code points: a look-alike typed in a range (the ideograph U+8C48 for its compatibility twin
# U+F900) cannot be seen, and silently takes in other scripts - here, all of Korean.
_HIRAGANA = "\u3041-\u3096\u309d-\u309f"
_KATAKANA = "\u30a1-\u30fa\u30fc-\u30ff\u31f0-\u31ff\uff66-\uff9f"                     # plus half-width
_KANA_MARKS = "\u3099-\u309c\u30a0\u30fb"      # sound marks, ゠ and ・ (Linux・macOS): punctuation, not letters
_HAN = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003ffff"
_DENSE = _HIRAGANA + _KATAKANA + _HAN                   # scripts written with no space between words
_DENSE_LETTER = re.compile(f"[{_DENSE}]")
_DENSE_ANY = re.compile(f"[{_DENSE}{_KANA_MARKS}\u3000-\u303f\uff01-\uff65]")   # plus CJK punctuation, full-width forms
_HANGUL = "\uac00-\ud7a3\u1100-\u11ff\u3130-\u318f"
_CJK_ANY = re.compile(f"[{_DENSE}{_HANGUL}]")
_CJK_STOP = "。！？．｡"
_OPEN, _CLOSE = "「『（(【〔［[｛{〈《“‘", "」』）)】〕］]｝}〉》”’"
# A Latin .!? that ends a sentence in text with CJK in it: where SENT_SPLIT ends one, and before CJK or
# Korean after a space (…です. 次は, …sentence. 이것은); after a CJK or Korean letter, before anything after a
# space (…다. kubelet은 - Korean has no capitals).
# Not with no space after it: ファイル名.拡張子 and 主版本号.次版本号 are names (a missed cut only joins two
# sentences; a wrong one loses words). Not a ':' - "`Unknown`: 诊断失败" and "(예: 5)" are one sentence.
_CJK_THEN = re.compile(rf"(?<=[.!?])\s+(?=[A-Z`#\-*\d{_DENSE}{_HANGUL}])"
                       rf"|(?<=[{_DENSE}{_HANGUL}{re.escape(_CLOSE)}][.!?])\s+(?=\S)"
                       rf"|\n(?=[-*|#])")
_ABBREV_END = re.compile(r"(?<![A-Za-z])(?:vs|e\.g|i\.e|eg|ie|cf|viz|approx|incl|fig|eq|ref)\.$", re.I)   # A vs. B
_WIDE_ALNUM = "0-9A-Za-z\uff10-\uff19\uff21-\uff3a\uff41-\uff5a"         # and their full-width forms
_NOT_A_STOP = re.compile(f"(?<=[{_WIDE_ALNUM}])．(?=[{_WIDE_ALNUM}])")   # ３．５秒, バージョン２．５, Ｎｏ．１
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)[^\n]+?(?<!`)\1(?!`)")      # `x`, and RST ``x`` as one span each
_SENTENCE_START = re.compile(rf"(?:^\s*(?:[-*+]|\d+[.)])?|[{_CJK_STOP}.!?:：])\s*$")
_BRACKET_CLOSE = "）)】〕］]｝}"        # not 》〉: a cited title (《为什么选择 RocketMQ？》一文) is a quote
# After 」 or ） closing a whole sentence, these say the quote is part of a longer one: 「…。」と表示する
_QUOTE_GOES_ON = "とのをはがへにやで的、，,:：;；" + _CLOSE + _CJK_STOP
_WORDS = re.compile(f"[^\\W\\d_{_DENSE}{_HANGUL}]{{3,}}|[{_DENSE}{_HANGUL}]{{3,}}")   # CJK and other letters apart
_DENSE_SPACE = re.compile(rf"(?<={_DENSE_ANY.pattern})\s+|\s+(?={_DENSE_ANY.pattern})")
# Characters to a word when a Chinese / Japanese sentence's length is measured: Han carry meaning (1.5),
# hiragana are particles and endings (2.5), katakana spell long loanwords (ライフサイクルフック, 4). Measured on
# labelled Kubernetes docs in four languages, so that a sentence is kept or dropped as its English original is.
HAN_PER_WORD = 1.5
HIRAGANA_PER_WORD = 2.5
KATAKANA_PER_WORD = 4
_HAN_RE, _HIRAGANA_RE, _KATAKANA_RE = (re.compile(f"[{r}]") for r in (_HAN, _HIRAGANA, _KATAKANA))
# A CJK or Korean sentence that ends with a full stop is a statement at 3 words: 영숫자로 시작한다 is 2 eojeol
# and a label; `.spec.schedule` 필드는 필수이다. is a rule. (Korean statements end with 다., its labels
# with no stop.)
CJK_STOP_MIN = 3
_ENDS_STOP = re.compile(rf"[。．｡.][{re.escape(_CLOSE)}\"'*_`]*$")      # a statement - not a question (准备好了吗？)
# Not a word: CJK letters and punctuation (full-width A-Z and 0-9 are words), and ASCII punctuation next to a
# Chinese / Japanese letter - '运行以下命令:' is as short as '运行以下命令：', '[中文](README_cn.md)' as '[English](…)'.
_WORD_GAP = re.compile(f"[{_DENSE}{_KANA_MARKS}\u3000-\u303f\uff01-\uff0f\uff1a-\uff20\uff3b-\uff40\uff5b-\uff65]"
                       f"|(?<=[{_DENSE}])\\s*[^\\w\\s\\-\u2013\u2014]|[^\\w\\s\\-\u2013\u2014](?=\\s*[{_DENSE}])")   # ' - ', ' — ': a word, as in English


def _starts_sentence(text: str, at: int) -> bool:
    """A sentence starts at `at`: the text before it is only a list marker, or ends with a stop or a colon."""
    j = at
    while j and text[j - 1].isspace():
        j -= 1
    return bool(_SENTENCE_START.match(text, 0, at) or _SENTENCE_START.search(text, max(0, j - 1), at))


def _split_sentences(text: str) -> list[str]:
    """`text` cut into sentences. With no CJK in it, by SENT_SPLIT exactly as always. With CJK: after
    each CJK full stop, and where a Latin .!? ends a sentence - never inside brackets, quotes or a
    `code span` (「…。」と書く is one sentence)."""
    if not _CJK_ANY.search(text):
        return SENT_SPLIT.split(text)
    depth = [0] * (len(text) + 1)
    in_code = [False] * len(text)
    for m in _CODE_SPAN.finditer(text):
        depth[m.start() + 1] += 1
        depth[m.end() - 1] -= 1
        in_code[m.start():m.end()] = [True] * (m.end() - m.start())
    stack: list[tuple[int, str]] = []
    opener = {}                                     # closing bracket -> where it opened
    for i, ch in enumerate(text):                   # only a bracket that is closed again counts
        if in_code[i]:
            continue
        if ch in _OPEN:
            stack.append((i, ch))
        elif ch in _CLOSE and stack and stack[-1][1] == _OPEN[_CLOSE.index(ch)]:
            j, _ = stack.pop()
            depth[j + 1] += 1
            depth[i] -= 1
            opener[i] = j
    level_at, level = [], 0
    for i in range(len(text)):
        level += depth[i]
        level_at.append(level)
    cuts, start = [], 0
    for i, ch in enumerate(text):
        if ch in _CJK_STOP and level_at[i] == 0 and text[i + 1:i + 2] not in _CJK_STOP \
                and not _NOT_A_STOP.match(text, i) and not (ch in "！？" and text[i + 1:i + 2] in "とっ"):
            k = i + 1
            while k < len(text) and (text[k] in _CLOSE or         # a " or ' goes along only if it closes a quote
                                     text[k] in "\"'" and text.count(text[k], start, i) % 2):
                k += 1
            cuts.append(k)
            start = k
        elif ch in _BRACKET_CLOSE and i in opener and level_at[i] == 0 and text[i - 1] in _CJK_STOP \
                and text[i + 1:i + 2] not in _QUOTE_GOES_ON and not (ch == "]" and text[i + 1:i + 2] == "(") \
                and _starts_sentence(text, opener[i]):
            cuts.append(i + 1)      # （…。）Next: a whole sentence in brackets. Not after a quote, which is a
                                    # message in a sentence as often as not: 「保存しました。」などのメッセージ
    for m in _CJK_THEN.finditer(text):
        stop = m.start() - 1
        if stop < 0 or level_at[stop] != 0 or _ABBREV_END.search(text, max(0, stop - 10), stop + 1):
            continue
        if text[stop] == "!" and text[stop - 1:stop].isascii() and text[stop - 1:stop].isalpha() \
                and _DENSE_LETTER.match(text, m.end()):
            continue                                # SDKMAN! 的 - the ! is part of a name
        cuts.append(m.end())
    out, last = [], 0
    for c in sorted(set(cuts)):
        out.append(text[last:c])
        last = c
    out.append(text[last:])
    return [s for s in out if s.strip()]


def _dense_join(t: str) -> str:
    """For comparing: no space next to a Chinese / Japanese character, so a spec re-wrapped mid-sentence
    (要件を\n満たす, 場合は\nHTTP) reads the same as before. Text with no such letter is left as it is."""
    return _DENSE_SPACE.sub("", t) if _DENSE_LETTER.search(t) else t


def _word_count(sent: str) -> float:
    """Words in a sentence, in any script: spaced words (English, Korean, …) plus Chinese / Japanese
    characters at HAN_PER_WORD, HIRAGANA_PER_WORD and KATAKANA_PER_WORD to a word."""
    if not _CJK_ANY.search(sent):
        return len(sent.split())                    # exactly as before, full-width punctuation or not
    return (len(_WORD_GAP.sub(" ", sent).split()) + len(_HAN_RE.findall(sent)) / HAN_PER_WORD
            + len(_HIRAGANA_RE.findall(sent)) / HIRAGANA_PER_WORD + len(_KATAKANA_RE.findall(sent)) / KATAKANA_PER_WORD)


def _long_enough(sent: str, min_len: float) -> bool:
    """`sent` has the words to be a requirement: `min_len`, or CJK_STOP_MIN for a CJK or Korean sentence
    that ends with a full stop. English is measured exactly as before."""
    if _CJK_ANY.search(sent) and _ENDS_STOP.search(sent):
        min_len = min(min_len, CJK_STOP_MIN)
    return _word_count(sent) >= min_len
_TABLE_SEP = re.compile(r"^\|?[\s:|-]*-[\s:|-]*\|?$")        # the |---|---| row under a table header
_LIST_ITEM = re.compile(r"(?:[-*+]|\d+\.)\s")                 # "- ", "* ", "1. "
# A heading that is a statement ("What is never sent") rather than a label ("The tools"):
# its list items are fragments that only mean something with it in front.
_STEM_HEADING = re.compile(r"\b(?:is|are|was|were|do|does|can|will|never|always|must|should|"
                           r"leaves?|goes|happens|stores?|sends?|sent|kept|stored|checked)\b", re.I)
# "## 仕組みは？ {#how-does-it-work}": a translated heading keeps the English original's anchor, which is not
# the heading. (English headings are read with their anchor, as before, so English maps do not change.)
_ANCHOR = re.compile(r"\{#[^}]*\}")
# \b, except that a Chinese, Japanese or Korean character is also an edge: to \b it is a letter, so
# MAX_SIZEは30日 hid both. (Only those: ÜBERFÄLLIG must not give BERF.)
_A = rf"(?<![^\W{_DENSE}{_HANGUL}])"
_Z = rf"(?![^\W{_DENSE}{_HANGUL}])"
IDENT = re.compile(rf"`([A-Za-z_][\w.\-]{{2,}})`|{_A}([A-Z][A-Z0-9_]{{3,}}){_Z}")
NUMBER = re.compile(rf"{_A}\d+(?:\.\d+)?{_Z}")
ROUTE_RE = re.compile(rf"{_A}(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+`?(/[^\s`,;)\]]*)")
PATH_RE = re.compile(r"`(/[^\s`]*)`")


@dataclass
class Claim:
    text: str
    doc: str
    line: int
    symbols: list[Symbol]      # every symbol the sentence names
    why_paired: str
    numbers: list[str] = field(default_factory=list)
    map_line: int | None = None    # the line the map stores, when the sentence has since moved to `line`

    @property
    def symbol(self) -> Symbol:
        return self.symbols[0]


_BLOCK_START = re.compile(r"\s*(#|[-*+]\s|\d+[.)]\s|[a-z][.)]\s|\||>|```|---+\s*$)")
# a list item (- , 1. , a) , - [ ] ), a quote, or a definition (: ): its wrapped lines are its own text
_MARKER = re.compile(r"(?:[-*+]|\d+[.)]|[A-Za-z][.)])\s+(?:\[[ xX]\]\s+)?|>|:\s")


def _paragraphs(text: str) -> list[tuple[int, str]]:
    """Markdown lines, with hard-wrapped continuation lines joined back on.

    Most specs wrap at 80-100 columns, so one sentence spans several lines.
    Read line by line, the model is asked to judge "...a clean, swappable
    `ChunkStore` port with" - half a claim. Each logical line keeps the
    number of the line it started on. Fences are passed through untouched.
    """
    out: list[tuple[int, str]] = []
    in_fence = False
    lines = text.split("\n")
    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            out.append((i, line))
            continue
        if in_fence or not stripped:
            out.append((i, line))
            continue
        prev = out[-1][1] if out else ""
        joinable = (out and prev.strip() and not prev.strip().startswith(("```", "|", "#"))
                    and not re.fullmatch(r"-{3,}", prev.strip()))
        quoted = prev.lstrip().startswith(">") and stripped.startswith(">") and stripped != ">"
        if joinable and (quoted or not _BLOCK_START.match(line)):
            head, tail = prev.rstrip(), stripped.lstrip("> ").strip()
            # a Chinese / Japanese line break is not a space: 要件を\n満たす is 要件を満たす - unless the line
            # is indented past the text above it, as an RST definition is under its term
            above = lines[i - 2]
            glue = "" if (_DENSE_ANY.match(head[-1:]) and _DENSE_ANY.match(tail[:1])
                          and (_DENSE_LETTER.search(above) or _DENSE_LETTER.search(stripped))
                          and (_MARKER.match(above.lstrip())
                               or len(line) - len(line.lstrip()) <= len(above) - len(above.lstrip()))) else " "
            out[-1] = (out[-1][0], head + glue + tail)
        else:
            out.append((i, line))
    return out


def _spec_text(raw: bytes) -> str:
    """A spec's text as read_text reads it, also as Windows saves it: a UTF-8 byte-order mark does not stick to
    line 1 (its heading, its first sentence), and a file that starts with the UTF-16 mark - what `>` and Out-File
    write in Windows PowerShell 5.1 - is read as UTF-16 (read as UTF-8, every character comes with a NUL)."""
    enc = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    return raw.decode(enc, errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def prose_blocks(doc: Path) -> list[tuple[int, str]]:
    """The documentation inside a file, as (line_number, text).

    A .py file's documentation is its docstrings — they drift exactly like a
    README does, and they are the docs most projects actually have. Reading the
    whole .py as prose instead would feed executable lines to the model as if
    they were claims, which is the fastest way to a report full of noise.
    """
    text = _spec_text(doc.read_bytes())
    if doc.suffix != ".py":
        return _paragraphs(text)
    try:
        tree = ast.parse(text.removeprefix("\ufeff"))     # a byte-order mark: Python reads the file, ast.parse not
    except SyntaxError:
        return []
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        ds = ast.get_docstring(node, clean=True)
        if not ds:
            continue
        base = 1 if isinstance(node, ast.Module) else getattr(node, "lineno", 1)
        for off, line in enumerate(ds.split("\n")):
            out.append((base + off, line))
    # plus `#:` comments, the convention for documenting a constant
    for i, line in enumerate(text.split("\n"), 1):
        s = line.strip()
        if s.startswith("#:") or (s.startswith("# ") and len(s) > 40):
            out.append((i, s.lstrip("#: ")))
    return sorted(out)


def lookup(name: str, syms: dict[str, Symbol]) -> Symbol | None:
    """A name from a spec -> the code it names: symbol, Type.member, or config key."""
    if name in syms:
        return syms[name]
    if name in _BY_NAME:
        return _BY_NAME[name][0]
    return config_lookup(name)


def _mentions(sent: str, syms: dict[str, Symbol]) -> tuple[list[Symbol], list[str]]:
    """Everything a sentence names that exists: routes first, then names by length."""
    found: list[Symbol] = []
    why: list[str] = []
    for verb, path in ROUTE_RE.findall(sent):
        path = path.rstrip(".")
        for s in route_lookup(verb, path):
            if s not in found:
                found.append(s); why.append(f"`{s.name}`")
    for path in PATH_RE.findall(sent):
        if not any(path in w for w in why):
            for s in route_lookup(None, path):
                if s not in found:
                    found.append(s); why.append(f"`{s.name}`")
    names = {m.group(1) or m.group(2) for m in IDENT.finditer(sent)}
    for n in sorted(names, key=len, reverse=True):
        s = lookup(n, syms)
        if s is not None and s not in found:
            found.append(s); why.append(f"`{n}`")
    return found, why


# A line of code that escaped a code block (an indented block, a docstring's example): the sentence has the SHAPE of
# code. A keyword or an operator somewhere in it is not enough: "must return HTTP 404", "can import orders" and
# "between >= 0 and <= 50" are requirements, which 1.7.13 dropped unseen.
_CODE_LINE = re.compile(
    r"^(?:>>>|\.\.\.\s)"                                                   # a doctest
    r"|^(?:async\s+)?def\s+\w+\s*\(|^class\s+\w+\s*[(:{<]"                 # def f(, class C(
    r"|^(?:fn|func|function|let|const|var|val|pub)\s+\w+\s*[(<:=]"         # fn f(, const x =
    r"|^import\s+(?:static\s+)?[\w.*]+(?:\s+as\s+\w+)?\s*(?:;|$)|^import\s+[{*]|^import\s+\w+\s+from\s+[\"']"  # imports
    r"|^@[A-Z]\w*(?:\(.*?\))?\s+(?:public|private|protected|static|final|void|class|fun|def|async)\b"   # @Test public void
    r"|^from\s+[\w.]+\s+import\s+[\w*(]"
    r"|^(?:return|raise|yield|await|assert)\s+[^\s]*[.(\[]"               # return self.x / raise E(
    r"|^\S+\s*=\s*\S+$|^[\w.\[\]]+\s*[-+*/%|&]?=\s*[\w.]+\("              # x = y, total = f(
    r"|^[\w.]+\(.*\)\s*;?$"                                               # a call on its own
    r"|^(?:if|for|while|switch|catch|else\s+if)\s*\(.*\)\s*\{\s*$"            # if (...) {
    r"|\w\([^()]*\)\s*[;{]\s*$"                                            # f(x);  f(x) {  - not "...(see 3.1);"
    r'|\bf"[^"]*\{')                                                     # an f-string with a placeholder


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def code_lines_note(where: str, skipped: list[tuple[int, str]]) -> str:
    """What a draft and a map check say about the sentences read as code (never a --strict problem)."""
    return (f"{_plural(len(skipped), 'line')} in {where} read as code, so not a spec sentence: "
            + ("line " if len(skipped) == 1 else "lines ") + ", ".join(str(ln) for ln, _ in skipped[:15])
            + (" ..." if len(skipped) > 15 else "") + " - if one is a requirement, reword it or map it by hand")


def spec_sentences(doc: Path, min_len: int = 5, code_line: re.Pattern = _CODE_LINE,
                   skipped: list | None = None):
    """(line, sentence) for every sentence that could be a requirement: not a
    heading, not inside a code fence, at least `min_len` words, not code. A sentence long enough but
    read as code goes to `skipped`, so it can be listed: dropping it unseen reads as "not a requirement".

    Two shapes need help before they read as requirements at all — found by running this
    tool on its own PRIVACY.md, where they produced three "??" results out of four claims:

    * A markdown **table row** is a requirement written with cell separators. Joining the
      cells gives a sentence ("The spec sentence - as written in your spec map"); leaving
      the `|` in gives a fragment no model can judge. The header row is labels, not a
      requirement, so only rows after the `|---|` separator are taken.
    * A **list item** under a heading like "What is never sent" carries its predicate in
      that heading: "Code that no requirement in the map points at." means nothing alone.
      When the heading is a statement rather than a label, it is put back on the front of
      the item's first sentence - the later sentences of the item stand on their own.
    """
    in_fence = False
    heading = ""        # the nearest heading, for list items whose predicate lives in it
    in_table = False    # past a table's |---| separator, so the rows are its body
    for lineno, raw in prose_blocks(doc):
        stripped = raw.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not stripped:
            in_table = False
            continue
        if stripped.startswith("#"):
            heading, in_table = stripped.lstrip("#").strip(), False
            continue
        # Only a TOP-LEVEL item takes the heading: a nested item's predicate comes from the
        # item above it, so prefixing the heading there is noise.
        item = bool(_LIST_ITEM.match(stripped)) and not raw[:1].isspace()
        first = True
        # a table row with CJK in it stays one claim: a 。 in a cell does not cut off the cells after it
        # (the default value)
        table_cjk = stripped.startswith("|") and _CJK_ANY.search(raw)
        for sent in ([raw] if table_cjk else _split_sentences(raw)):
            sent = sent.strip()
            if _TABLE_SEP.match(sent):
                in_table = True
                continue
            if sent.startswith("|"):
                if not in_table:            # the header row: column labels, not a requirement
                    continue
                cells = [c.strip() for c in sent.strip().strip("|").split("|") if c.strip()]
                sent = " - ".join(cells)
            written = sent.strip()          # a doctest's ">>>" is code: the strip below takes it as a quote mark
            sent = " ".join(sent.strip(" -*|#>").split())
            if first and item and _STEM_HEADING.search(_ANCHOR.sub("", heading) if _CJK_ANY.search(heading) else heading):
                sent, first = f"{heading}: {sent}", False
            if _long_enough(sent, min_len):
                if ROUTE_RE.search(sent) or not (code_line.search(sent) or code_line.search(written)):
                    yield lineno, sent
                elif skipped is not None:
                    skipped.append((lineno, sent))


def find_claims(doc: Path, syms: dict[str, Symbol], min_len: int = 5,
                unpaired: list | None = None) -> list[Claim]:
    """A sentence is checkable when it names a symbol, route or config key that exists.
    Sentences that name nothing we can find go to `unpaired`, so they can be listed:
    silently skipping them reads as "the whole spec was covered"."""
    out: list[Claim] = []
    for lineno, sent in spec_sentences(doc, min_len):
        # Pair with EVERY named thing. Picking only the longest name once
        # showed the model `token_urlsafe(TOKEN_BYTES)` but hid
        # `TOKEN_BYTES = 32` — the one line the claim was actually about.
        found, why = _mentions(sent, syms)
        if not found:
            if unpaired is not None:
                unpaired.append((lineno, sent))
            continue
        out.append(Claim(text=sent[:400], doc=str(doc), line=lineno, symbols=found,
                         why_paired="names " + ", ".join(why), numbers=NUMBER.findall(sent)))
    return out


# ─────────────────────────────────────────── 2b. do the arithmetic ourselves

_UNITS = [(86400 * 365, "years"), (86400 * 7, "weeks"), (86400, "days"), (3600, "hours"), (60, "minutes")]


def _human(n: int) -> str:
    """A number of seconds, if that is plausibly what it is, in plain units."""
    for size, name in _UNITS:
        if n >= size and n % size == 0:
            k = n // size
            return f"{k} {name[:-1] if k == 1 else name}"
    return ""


def _human_bytes(n: int) -> str:
    for size, name in ((1 << 30, "GiB"), (1 << 20, "MiB"), (1 << 10, "KiB")):
        if n >= size and n % size == 0:
            return f"{n // size} {name}"
    return ""


def _human_ms(n: int) -> str:
    if n >= 1000 and n % 1000 == 0:
        s = n // 1000
        return _human(s) or f"{s} second{'s' if s != 1 else ''}"
    return ""


_C_EXPR = re.compile(r"(?<![\w.])[(\d][\dxXa-fA-F_lL\s()*+\-/<>|&^~]*[\dlL)]")
_DURATION_NAME = re.compile(r"(?i)(ms|millis|milliseconds?|timeout|ttl|interval|delay|seconds?|secs?|"
                            r"duration|expir\w*|period|window|max[-_]?age|backoff)")
_BYTES_NAME = re.compile(r"(?i)(bytes|size|kb|mb|gb|capacity|buffer)")
_NAMED_NUMBER = re.compile(r"\b([A-Za-z_][\w]*)\s*(?::\s*[\w<>\[\]|]+\s*)?[:=]\s*(\d[\d_]{3,})[lLnN]?\b")


def _c_expressions(source: str) -> str:
    """Numeric expressions in C-family code, rewritten as Python ones.

    `2L * 1024 * 1024` -> `2 * 1024 * 1024`; `1_000` -> `1000`. Anything that
    then fails to parse as a Python expression is simply skipped.
    """
    out = []
    for line in mask_c_family(source, strings=True).split("\n"):
        for m in _C_EXPR.finditer(line):
            e = re.sub(r"(?<=[0-9a-fA-F])_(?=[0-9a-fA-F])", "", m.group(0))
            e = re.sub(r"(?<=[0-9a-fA-F])[lLnN](?![\w])", "", e).strip()
            try:
                ast.parse(e, mode="eval")
            except SyntaxError:
                continue
            out.append(e)
    return "\n".join(out)


def _named_numbers(source: str) -> list[str]:
    """`timeoutMs = 30000` -> "30 seconds". Only where the NAME says what unit the
    number is in: the model cannot convert, and a readout for every number
    (port 3000 = "3 seconds") would be noise."""
    out = []
    for name, digits in _NAMED_NUMBER.findall(source):
        n = int(digits.replace("_", ""))
        if _DURATION_NAME.search(name):
            if re.search(r"(?i)ms|millis", name):
                h = _human_ms(n)
                if h:
                    out.append(f"`{name}` = {n:,} milliseconds = {h}")
            elif re.search(r"(?i)sec", name):
                if (h := _human(n)):
                    out.append(f"`{name}` = {n:,} seconds = {h}")
            else:
                notes = [f"{h} if milliseconds" for h in [_human_ms(n)] if h] + \
                        [f"{h} if seconds" for h in [_human(n)] if h]
                if notes:
                    out.append(f"`{name}` = {n:,}  (= {'; = '.join(notes)})")
        elif _BYTES_NAME.search(name) and (h := _human_bytes(n)):
            out.append(f"`{name}` = {n:,} bytes = {h}")
    return out


def resolve_arithmetic(source: str, suffix: str = ".py") -> list[str]:
    """Evaluate every constant-only expression in `source` and state the result.

    Jev cannot do arithmetic. Leaving `30 * 24 * 3600` for it to interpret made
    it call a "7 days" claim accurate. So the code does the sum and the model
    only has to compare "30 days" with "7 days" — which it can do.
    """
    named = _named_numbers(source)
    unit_of: dict[str, str] = {}                 # expression -> "ms" / "s", from the name it is assigned to
    for m in re.finditer(r"\b([A-Za-z_]\w*)\s*(?::\s*[\w<>\[\]|]+\s*)?[:=]\s*([^,;\n]+)", source):
        nm, rhs = m.group(1), re.sub(r"(?<=\d)_(?=\d)|(?<=\d)[lLnN]\b", "", m.group(2))
        if re.search(r"(?i)ms$|millis", nm):
            unit_of[" ".join(rhs.split())] = "ms"
        elif re.search(r"(?i)sec(ond)?s?$", nm):
            unit_of[" ".join(rhs.split())] = "s"
    if suffix in C_FAMILY:
        source = _c_expressions(source)
    try:
        tree = ast.parse(textwrap.dedent(source))
    except SyntaxError:
        return named
    def const_only(n: ast.AST) -> bool:
        return isinstance(n, ast.BinOp) and all(
            isinstance(x, (ast.Constant, ast.BinOp, ast.UnaryOp, ast.operator, ast.unaryop))
            for x in ast.walk(n))

    # Only the OUTERMOST constant expression. Reporting `30 * 24 = 720` as well
    # would invite "720 seconds = 12 minutes" — a wrong reading we'd be feeding in.
    inner: set[int] = set()
    for n in ast.walk(tree):
        if const_only(n):
            for child in ast.walk(n):
                if child is not n:
                    inner.add(id(child))
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if not const_only(node) or id(node) in inner:
            continue
        try:
            expr = ast.unparse(node)
            val = eval(compile(ast.Expression(node), "<expr>", "eval"), {"__builtins__": {}}, {})
        except Exception:
            continue
        if not isinstance(val, (int, float)) or expr in found:
            continue
        whole = isinstance(val, int) or float(val).is_integer()
        flat = re.sub(r"[\s(){}\[\]]", "", expr)
        unit = next((u for rhs, u in unit_of.items() if re.sub(r"[\s(){}\[\]]", "", rhs) == flat), None)
        notes = []
        if whole and unit != "ms" and (human := _human(int(val))):
            notes.append(f"= {human} if this is seconds" if unit is None else f"= {human}")
        if whole and unit != "s" and (suffix in C_FAMILY or unit == "ms") and (ms := _human_ms(int(val))):
            notes.append(f"= {ms} if this is milliseconds" if unit is None else f"= {ms}")
        if whole and (size := _human_bytes(int(val))):
            notes.append(f"= {size} if this is bytes")
        found[expr] = f"`{expr}` = {val:,}" + (f"  ({'; '.join(notes)})" if notes else "")
    return list(found.values()) + named



# ───────────────────────────── 2c. prose specs: an explicit spec -> code map

WORD = re.compile(r"[A-Za-z]{3,}")
STOP = set("the and for are with that this from have has was were will shall must should can "
           "not any all its into when then than their there which each user users".split())


def _parts(name: str) -> set[str]:
    """create_session -> {create, session}; SessionExpired -> {session, expired};
    app.orders.max-items -> {app, orders, max, items}; GET /api/orders/{id} -> {api, orders}."""
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", name)
    s = re.sub(r"\{[^}]*\}|:\w+|<[^>]*>", " ", s)
    return {w.lower() for w in re.split(r"[\s_.\-/:\[\]()]+", s) if len(w) > 2}


def _ref_of(s: Symbol) -> str:
    if s.kind == "route":
        return f"route:{s.name}"
    if s.kind == "config":
        return f"config:{s.name}"
    return f"{s.file}:{s.name}"


MAP_README = [
    "A map says which code each spec requirement is about. One entry per spec sentence.",
    "Review EVERY entry, then run:  spec_drift.py --map <this file> --dry-run --strict   and then without --dry-run.",
    "text        - the requirement that will be checked. Edit it only to make it clearer.",
    "code        - where the code for it is. One of these, or a list of several:",
    "                route:GET /api/orders/{id}           an endpoint (its handler, wherever it lives)",
    "                config:app.orders.max-items          a setting: its definitions, defaults, and the places that",
    "                                                     name the key (@Value, process.env.X, os.environ[...]);",
    "                                                     uses through a settings object are NOT found",
    "                src/Orders.java:OrderService.place   a method, class, function or constant in a file",
    "                src/app.ts:120-160                   a line range (any language)",
    "                src/config.py                        a whole file (small files only)",
    "              For a setting, also point at the code that ENFORCES it, not just the setting.",
    "status      - 'named in the sentence' and 'suggested' are the tool's guesses ('suggested' ones are",
    "              often wrong). Set it to 'reviewed' once you have checked the entry, or to 'excluded'",
    "              if the sentence is not a requirement (rationale, history, plans, examples).",
    "              An excluded entry needs no code and is never sent; it records that someone decided,",
    "              so --strict does not report the sentence as unchecked. Say why in 'why'.",
    "why         - your note: why this code, or why the sentence is excluded. Not sent anywhere.",
    "alternatives- other candidates, for your information. Not sent anywhere.",
    "spec, line, spec_text - where the sentence came from. spec_text is a copy of the spec text you",
    "              reviewed, used to find the sentence again when it moves and to notice when the spec changes. If the tool says the",
    "              spec changed, re-check the entry, then paste the current spec paragraph (or the lines",
    "              of a code block) into spec_text - markdown and line breaks are fine.",
    "Deleting an entry also works, but --strict then reports its sentence as not in the map.",
    "specs       - (top level) the spec file(s) or folder(s) the user named. They are checked as they are -",
    "              which spec is current is the user's call, never the tool's. A folder stays the source: a",
    "              file added to it later is reported as sentences not in the map (a problem with --strict).",
]


def draft_map(docs: list[Path], syms: dict[str, Symbol], out: Path, named_specs: list[str] | None = None,
              cli: bool = True) -> int:
    """Suggest a code location for every spec sentence, for a human to review. The map's "specs"
    records `named_specs` - the files and folders as the user named them (default: `docs`), so a folder
    stays the source: a file added to it later is reported as not in the map.

    Real specs describe behaviour in prose and rarely name functions, so they
    cannot be paired automatically with confidence. Named routes, config keys
    and symbols are suggested first; everything else by word overlap. A person
    confirms or corrects each line.
    """
    pool: list[Symbol] = [s for s in _BY_FILE.values()
                          if not (s.kind == "function" and s.name.count(".") == 1
                                  and s.name.split(".")[0] == s.name.split(".")[1])]      # not constructors
    pool += [s for v in _ROUTES.values() for s in v] + list(_CONFIG.values())
    inv: dict[str, list[int]] = {}
    for i, s in enumerate(pool):
        for w in _parts(s.name):
            inv.setdefault(w, []).append(i)
    entries = []
    as_code: list[str] = []
    for d in docs:
        paragraphs = dict(prose_blocks(d))
        skipped: list[tuple[int, str]] = []
        for lineno, sent in spec_sentences(d, skipped=skipped):
            # Every sentence gets an entry - one with no word to match gets no suggestion - so a fresh draft
            # covers the whole spec. Words in any script: требования, 要件; a Latin word stays one next to
            # them (MAX_SIZEは -> max, size).
            words = {w.lower() for w in _WORDS.findall(sent)} - STOP
            named, _ = _mentions(sent, syms)
            score: dict[int, float] = {}
            for w in words:
                hits = inv.get(w, ())
                weight = 1.0 + 1.0 / (1 + len(hits) / 5)          # a rare word says more than a common one
                for i in hits:
                    score[i] = score.get(i, 0) + weight
            top = heapq.nlargest(200, score, key=lambda i: (score[i], pool[i].kind != "config"))
            ranked = sorted(top, key=lambda i: (-score[i], pool[i].kind == "config", pool[i].name))
            # Main code first. Descriptive test names ("returnsCachedOrderWhenStockUnchanged...")
            # share more words with prose than the code they test, and outrank it;
            # the best test is still offered, as an alternative.
            main = [pool[i] for i in ranked if not _is_test(pool[i].file)][:2]
            test = [pool[i] for i in ranked if _is_test(pool[i].file)][:1]
            best = named + [s for s in (main + test if main else test) if s not in named]
            entries.append({
                "spec": str(d), "line": lineno, "text": sent[:400],
                "code": _ref_of(best[0]) if best else "",
                "status": ("named in the sentence" if named else "suggested") if best
                          else "NO MATCH - point 'code' at what enforces this, or set 'excluded' with a why",
                "alternatives": [_ref_of(s) for s in best[1:4]],
                "spec_text": _norm_text(paragraphs.get(lineno, sent)),
            })
        if skipped:
            as_code.append(code_lines_note(Path(d).as_posix(), skipped))
    specs = [Path(d).as_posix() for d in docs] if named_specs is None else list(dict.fromkeys(named_specs))
    existed = os.path.lexists(out)                     # a link loop or a link to nothing is there too: never unlinked
    try:
        out.write_text(json.dumps({"_readme": MAP_README, "specs": specs,
                                   "entries": entries}, indent=1, ensure_ascii=False), encoding="utf-8")
    except BaseException:
        if not existed:                 # an empty map left behind would make the next draft refuse to write
            with contextlib.suppress(OSError):
                out.unlink()
        raise
    named = sum(1 for e in entries if e["status"] == "named in the sentence")
    guessed = [e for e in entries if e["status"] == "suggested"]
    print(f"wrote {len(entries)} spec sentences to {out}")
    print(f"  {named} name a route, config key or code in backticks - usually right, still check them")
    print(f"  {len(guessed)} have a GUESS by word overlap - often wrong"
          + (": lines " + ", ".join(str(e["line"]) for e in guessed[:25]) + (" ..." if len(guessed) > 25 else "")
             if guessed else ""))
    print(f"  {sum(1 for e in entries if not e['code'])} have no suggestion")
    for n in as_code:
        print(f"  {n}")
    print(f"\nNext: open {out}; its \"_readme\" explains every field. Fix each \"code\" and set \"status\" to\n"
          f"\"reviewed\"; for sentences that are not requirements set \"status\" to \"excluded\" with a \"why\"."
          + (f"\nThen check it loads:  spec_drift.py --map {out} --dry-run --strict" if cli else ""))
    return len(entries)


_KEPT_SPACE = "\u2423"      # a space inside a `code span` with Chinese / Japanese in it, kept through _dense_join


def _norm_text(t: str) -> str:
    """For comparing spec wording: no markdown emphasis, numbering or spacing differences. A space inside a
    code span with a Chinese / Japanese letter in it is part of a literal (`YYYY年MM月DD日 HH:mm`): it counts,
    written as _KEPT_SPACE."""
    t = re.sub(r"[*_>\ufeff]", "", t)              # \ufeff: line 1 of a map drafted by 1.7.9 from a spec with the mark
    if _DENSE_LETTER.search(t):
        t = _CODE_SPAN.sub(lambda m: _DENSE_SPACE.sub(_KEPT_SPACE, m.group(0)) if _DENSE_LETTER.search(m.group(0))
                           else m.group(0), t)
    t = t.replace("`", "")
    t = re.sub(r"^\s*(?:[-+]|\d+[.)]|[a-z][.)])\s+", "", t)
    return _dense_join(" ".join(t.split())).lower()


def _snap(t: str) -> str:
    """A spec_text as written in a map - normalised already, or pasted from the spec with
    markdown and line breaks - in the form the spec is searched in."""
    return _dense_join(" ".join(n for n in (_norm_text(ln) for ln in str(t).split("\n")) if n))


def _spec_index(doc: Path) -> tuple[str, list[int], list[int]]:
    """The spec as one normalised string, plus where each line starts in it. A snapshot can
    then span a hard-wrapped paragraph, several paragraphs, or the lines of a code block. In a spec
    with Chinese or Japanese in it no space next to a CJK character counts, in every paragraph."""
    blocks = [(ln, n) for ln, t in prose_blocks(doc) if (n := _norm_text(t))]
    dense = any(_DENSE_LETTER.search(n) for _, n in blocks)
    parts, starts, lines, pos = [], [], [], 0
    for ln, n in blocks:
        if dense:
            n = _DENSE_SPACE.sub("", n)
        if parts:
            glue = "" if dense and (_DENSE_ANY.match(parts[-1][-1]) or _DENSE_ANY.match(n[0])) else " "
            parts.append(glue); pos += len(glue)
        parts.append(n); starts.append(pos); lines.append(ln)
        pos += len(n)
    return "".join(parts), starts, lines


@functools.lru_cache(maxsize=8)
def _without_kept(text: str) -> tuple[str, list[int]]:
    """An index with its _KEPT_SPACEs taken out, and where each one was, counted in the shortened text."""
    marks = [i for i, ch in enumerate(text) if ch == _KEPT_SPACE]
    return text.replace(_KEPT_SPACE, ""), [p - k for k, p in enumerate(marks)]


def _find_snapshot(index: tuple[str, list[int], list[int]], snap: str, near: int = 0) -> int | None:
    """The spec line where `snap` starts (the occurrence closest to line `near`), or None
    if the spec no longer contains it."""
    text, starts, lines = index
    if _DENSE_ANY.search(snap) and _DENSE_LETTER.search(text):      # read as the index is (_spec_index)
        snap = _DENSE_SPACE.sub("", snap)
    marks: list[int] = []
    if _KEPT_SPACE in text and _KEPT_SPACE not in snap:             # a snapshot from before code-span spaces
        text, marks = _without_kept(text)                           # counted: compare as it was then
    found, at = [], text.find(snap) if snap else -1
    while at >= 0:
        found.append(lines[bisect.bisect_right(starts, at + bisect.bisect_right(marks, at)) - 1])
        at = text.find(snap, at + 1)
    return min(found, key=lambda ln: abs(ln - near)) if found else None


_VERB_RE = re.compile(r"\s*(?:(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS|ANY|WS)\s+)?(\S+)\s*$", re.I)
# Files that hold secrets by what they are, whatever is in them: a map entry pointing at one is refused
# (the kinds code_audit and ci_triage keep out too). `.env.example` and other templates are allowed.
# any case: on a disk that ignores it (macOS by default) `.ENV` opens `.env`
_SECRET_FILE = re.compile(r"^\.env(?:\..+)?$|.\.env$|\.(?:pem|key|p12|jks|pfx|kdbx|tfvars|tfstate)$|\.tfstate\.\w+$|"
                          r"^id_(?:rsa|ed25519|ecdsa|dsa)$|^\.(?:npmrc|pypirc|netrc|git-credentials)$|^kubeconfig$|"
                          r"^credentials[\w.-]*\.json$|service-account[\w.-]*\.json$", re.I)


def _secret_named(*paths: Path) -> bool:
    """A file that holds secrets by its name, as _read_ref refuses one: any of `paths` (the name a spec
    file was given, the file a link leads to) is a _SECRET_FILE and not an env template."""
    return any(_SECRET_FILE.search(p.name) and not _ENV_TEMPLATES.match(p.name) for p in paths)


def _close(word: str, options) -> str:
    import difflib
    near = difflib.get_close_matches(word, list(options), n=3, cutoff=0.6)
    return f" Did you mean: {', '.join(near)}?" if near else ""


def _read_ref(ref: str, syms: dict[str, Symbol], bases: list[Path] | None = None,
              problems: list | None = None, where: str = "") -> Symbol | None:
    """route:GET /orders/{id}  |  config:app.orders.max-items  |  file:Symbol  |  file:120-160  |  file

    File paths are tried against each of `bases` in turn (the folder you run in,
    --src, the map's folder). A .env file, a key file, a credentials file (.netrc,
    .npmrc, .pypirc, .git-credentials, ... - see _SECRET_FILE), or anything outside
    those folders is refused: a map must never be able to send a secret file."""
    def fail(msg: str) -> None:
        text = f"{where + ': ' if where else ''}{msg}"
        if problems is None:
            print(f"  WARNING: {text}")
        else:
            problems.append(text)

    if ref.startswith("route:"):
        m = _VERB_RE.match(ref[6:])
        found = route_lookup(m.group(1), m.group(2)) if m else []
        if not found:
            names = {s.name for v in _ROUTES.values() for s in v}
            fail(f"route {ref[6:].strip()!r} not found among {len(names)} routes." + _close(ref[6:].strip(), names))
            return None
        if len(found) == 1:
            return found[0]
        return Symbol(ref[6:].strip(), "route", found[0].file, found[0].line,
                      loader=lambda fs=found: "\n\n".join(s.source for s in fs))
    if ref.startswith("config:"):
        s = config_lookup(ref[7:].strip())
        if s is None:
            fail(f"config key {ref[7:].strip()!r} not found." + _close(ref[7:].strip(), [c.name for c in _CONFIG.values()]))
        return s
    file, _, target = ref.partition(":")
    bases = bases or [Path.cwd()]
    path = next((b / file for b in bases if (b / file).is_file()), None)
    if path is None:
        fail(f"file {file!r} not found (looked in: {', '.join(str(b.resolve()) for b in dict.fromkeys(bases))})")
        return None
    rp = path.resolve()
    if _SECRET_FILE.search(rp.name) and not _ENV_TEMPLATES.match(rp.name):
        fail(f"{file!r} looks like a secrets file - refused, never sent")
        return None
    if not any(rp.is_relative_to(b.resolve()) for b in bases):
        fail(f"{file!r} is outside the project folders - refused")
        return None
    if target and (s := _BY_FILE.get((str(rp), target))):
        return s
    if not (_utf8(file) and _utf8(_shown(path))):     # a request is UTF-8 text: no request can carry this name
        fail(f"{file!r} names a file whose name is not valid UTF-8 - refused, no request can carry it. "
             f"Rename the file.")
        return None
    raw = path.read_text(encoding="utf-8", errors="replace")       # (its key material: see scrub_key_material)
    text = strip_comments(path, raw)
    lines, keys = text.split("\n"), _pem_keys(text, written=True)
    if _is_config_file(path):
        suffix = path.suffix.lower()
        lines, keys = _config_lines(text, properties=suffix == ".properties",
                                    flow=suffix in (".yml", ".yaml", ".toml"), toml=suffix == ".toml")
    if m := re.fullmatch(r"(\d+)-(\d+)", target or ""):
        a, b = int(m.group(1)), int(m.group(2))
        if a < 1 or b < a or a > len(lines):
            fail(f"line range {a}-{b} is outside {file} ({len(lines)} lines)")
            return None
        _hide_pem_lines(lines, [(f, t) for f, t in keys if f < a - 1 or t > b - 1])    # nor is a key the range cuts
        return Symbol(ref, "lines", _shown(path), a, _head(tidy("\n".join(lines[a - 1:b]))),
                      raws={str(rp): _text_material(raw)})
    if target:
        names = [n for (f, n) in _BY_FILE if f == str(rp)]
        fail(f"{target!r} not found in {file}." + (_close(target, names) or
             (f" It has: {', '.join(names[:8])}" if names else "")))
        return None
    return Symbol(file, "file", _shown(path), 1, _head(tidy("\n".join(lines))), raws={str(rp): _text_material(raw)})


def _shown(path: Path) -> str:
    """A path as it may appear in a payload: relative to where you run, never your home folder."""
    rel = os.path.relpath(path.resolve(), Path.cwd())
    return rel if not rel.startswith("..") else path.name


# What bash changes inside double quotes: a path holding one gets no ready-made command (as code_audit's)
_SHELL_SPECIAL = re.compile(r"[\"$`\n]|\\(?=\\|$)")


# Another code page's letters read in this one (as code_audit's): Cyrillic or Greek read as cp1252 is a run of
# accented Latin letters, and a Western map read as cp1251 or cp1253 puts those letters inside a Latin word.
_GARBLED = re.compile(r"[\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u00ff]{3}|[A-Za-z\u00c0-\u024f][\u0370-\u04ff]|"
                      r"[\u0370-\u03ff][A-Za-z\u00c0-\u024f\u0400-\u04ff]|"
                      r"[\u0400-\u04ff][A-Za-z\u00c0-\u024f\u0370-\u03ff]")


def _map_text(data: bytes, enc: str) -> str | None:
    """The bytes of a file read in the code page `enc`, when that gives a map."""
    try:
        text = data.decode(enc)
        m = json.loads(text)
    except ValueError:
        return None
    return text if isinstance(m, list) or isinstance(m, dict) and isinstance(m.get("entries"), list) else None


def _code_page_of(data: bytes) -> tuple[str, str] | None:
    """(this system's code page, the first line with other characters than ASCII read in it, from 60 characters
    before the first such character - a long sentence's start alone may hold none) for a map that is
    not UTF-8, when it reads right in it. 1.7.6 and earlier wrote maps in the system's - cp1252 on most Windows,
    where a sentence with a dash, a typographic quote or an accent made the map cp1252. Never another: cp1252
    reads nearly any bytes, and a Cyrillic map converted from it loaded with every sentence garbled.
    On Python 3.10 (no getencoding) the locale's own: getpreferredencoding says UTF-8 in UTF-8 mode, which
    utf8_restart turns on under an 8-bit locale - on the very system that wrote the map. Windows has no
    nl_langinfo, and no restart."""
    system = (locale.getencoding() if hasattr(locale, "getencoding") else
              locale.nl_langinfo(locale.CODESET) if hasattr(locale, "nl_langinfo") else
              locale.getpreferredencoding(False))
    try:
        enc = codecs.lookup(system).name
    except LookupError:
        return None
    text = None if enc in ("utf-8", "ascii") else _map_text(data, enc)
    if not text or _GARBLED.search(text):
        return None
    line = next((ln.strip() for ln in text.splitlines() if not ln.isascii()), "")
    first = next((k for k, ch in enumerate(line) if not ch.isascii()), 0)
    return enc, line[max(0, first - 60):first + 60]


def load_map(path: Path) -> list:
    try:                                                # utf-8-sig: a byte-order mark (Windows editors) is no error
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as e:
        # a trailing comma or a missing quote is what an editor leaves - not an empty file or extra text
        # a string that runs into a line break is a missing closing quote too (a tab there is pasted text)
        hint = (" A trailing comma or a missing quote is the usual cause." if e.doc.strip() and
                (e.msg.startswith(("Expecting", "Illegal trailing comma", "Unterminated string")) or
                 (e.msg.startswith("Invalid control character") and e.doc[e.pos:e.pos + 1] in ("\n", "\r")))
                else "")
        raise Stop(f"{path} is not valid JSON: {e.msg} at line {e.lineno}, column {e.colno}.{hint}") from None
    except UnicodeDecodeError as e:
        raw = b""
        with contextlib.suppress(OSError):
            raw = path.read_bytes()
        keep = ("then check that its sentences read as written. Do not re-save it from an editor that opened it as "
                "UTF-8: that loses every character it could not read.")
        if found := _code_page_of(raw):
            enc, line = found
            # the path as an argument, with forward slashes: a Windows path written into the code, in double
            # quotes, reached Python through bash with each \\ halved ('C:\Users' - a \U escape). Python through
            # uv, which jevmcp needs anyway: a bare `python` is often missing on Windows, or the Store's stub
            where = path.as_posix()
            convert = (f"uv run --no-project --quiet python -c \"import pathlib, sys; p = pathlib.Path(sys.argv[1]); "
                       f"p.write_text(p.read_text(encoding='{enc}'), encoding='utf-8')\" \"{where}\""
                       if not _SHELL_SPECIAL.search(where) else
                       f"in Python (uv run --no-project --quiet python), p.write_text(p.read_text(encoding='{enc}'), "
                       f"encoding='utf-8') with p its path (a shell would change a character of that path, so no "
                       f"command is given)")
            raise Stop(f"{path} is not UTF-8 text: it reads as this system's code page {enc}, as jevmcp 1.7.6 and "
                       f"earlier wrote maps on Windows, and maps are read only as UTF-8 now. Read that way, its first "
                       f"line that is not plain ASCII, around its first such character, is: {line} - if that is as "
                       f"written, convert it once: {convert} - {keep}") from None
        if _map_text(raw, "latin-1"):
            raise Stop(f"{path} is not UTF-8 text: it looks like a map in the code page of the Windows system that "
                       f"wrote it (cp1252 on Western European Windows, cp1251 on Cyrillic, ...), as jevmcp 1.7.6 and "
                       f"earlier wrote them, and maps are read only as UTF-8 now. Which code page cannot be told here, "
                       f"and one converted from the wrong one loads with every sentence garbled: convert it once on "
                       f"the system that wrote it, where this message gives the command, or with its code page named - "
                       f"{keep}") from None
        raise Stop(f"{path} is not UTF-8 text (byte {e.start} cannot be read), so it is not a map. Save it as "
                   f"UTF-8.") from None
    entries = data.get("entries") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        raise Stop(f"{path} should hold a list of entries (or {{\"entries\": [...]}}), as --draft-map writes.")
    return entries


def _probe(p: Path) -> str:
    """'file' (readable), 'dir', 'missing' or 'unreadable' - without raising on a path inside a folder
    that cannot be entered (Path.is_file raises PermissionError there)."""
    try:
        if p.is_file():
            return "file" if os.access(p, os.R_OK) else "unreadable"
        return "dir" if p.is_dir() else "missing"
    except OSError:
        return "unreadable"


def _named(root: Path, p: Path) -> Path:
    """Where `p` is, spelled the way the user named it: its folder's real place plus its own name, so
    a symbolic link - to a file or to a folder - keeps its name (current/, latest.md) and the map
    follows it when it is repointed."""
    if p.name in ("", ".", "..") or p == root:
        return p.resolve()
    return p.parent.resolve() / p.name


def map_through_link(root: Path, out: str) -> str | None:
    """A warning when the map file `out` would be written through a symbolic link to a folder (current/
    -> specification/final/): the file really lands in the folder the link leads to, and stays there
    when the link is repointed. None otherwise."""
    root = Path(root).resolve()
    lexical = Path(os.path.normpath(root / out))
    real = lexical.parent.resolve() / lexical.name
    if real == lexical or not real.is_relative_to(root):
        return None
    return (f"{out} is inside a symbolic link to a folder, so the map is really written to "
            f"{real.relative_to(root).as_posix()} and stays there when the link is repointed - the map would seem "
            f"to vanish. Draft it again outside the link, for example spec_map.json at the project root.")


def named_path(root: Path, given: str) -> str:
    """A spec path as the map records it, relative to the project `root`, spelled the way expand_docs
    reads it (see _named): a symbolic link keeps its name. "./docs/" is "docs"."""
    root = Path(root).resolve()
    p = Path(given).expanduser()
    p = p if p.is_absolute() else root / p
    return _named(root, p).relative_to(root).as_posix() or "."


def map_specs(path: Path) -> tuple[list[str], str | None]:
    """(the map's top-level "specs" - the spec files and folders the user named; a 1.7.1 map lists
    files - and what is wrong with it, or None). A map without "specs", or a bare list of entries,
    gives ([], None)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return [], None                                     # load_map reports a map it cannot read
    if not isinstance(data, dict) or "specs" not in data:
        return [], None
    specs = data["specs"]
    if not isinstance(specs, list):
        return [], (f"the map's \"specs\" should be a list of the spec files and folders the user named, not "
                    f"{json.dumps(specs, ensure_ascii=False)} - so no named folder is looked at for new spec files.")
    bad = [x for x in specs if not (isinstance(x, str) and x.strip())]
    good = [x for x in specs if isinstance(x, str) and x.strip()]
    return good, (f"the map's \"specs\" holds {len(bad)} item(s) that are not paths: "
                  f"{', '.join(json.dumps(x, ensure_ascii=False) for x in bad)} - write each spec file or folder as a "
                  f"string." if bad else None)


def _as_line(value) -> int:
    """A map entry's "line" as a line number: a hand-edited "12" is 12; missing, null or anything
    that is not a whole number is 0 (unknown), so a claim's line is always a number."""
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def claims_from_map(path: Path, syms: dict[str, Symbol], src: Path | None = None,
                    problems: list | None = None, ignore=DEFAULT_IGNORE) -> list[Claim]:
    """Claims from a reviewed map. An entry that cannot be used is NOT checked, and
    says why in `problems` - never silently dropped. Every spec file the map's "specs" names, and
    every one in a folder it names, is looked at: a sentence no entry covers is reported."""
    def fail(msg: str) -> None:
        if problems is None:
            print(f"  WARNING: {msg}")
        else:
            problems.append(msg)

    MAP_WARNINGS.clear()
    MAP_SKIPPED.clear()
    bases = list({b.resolve(): b for b in [Path.cwd(), src or Path.cwd(), path.parent]}.values())
    spec_cache: dict[str, tuple] = {}
    covered: dict[str, set] = {}                            # real path of a spec file -> sentences the map covers
    on_line: dict[str, dict] = {}                           # real path -> line -> the texts of its entries, in order
    shown: dict[str, str] = {}                              # real path -> the name the map gives it
    out, unreviewed, moved, nosnap = [], 0, 0, 0
    excluded, no_reason, stale_excluded = [], [], []
    for i, e in enumerate(load_map(path), 1):
        if not isinstance(e, dict):
            fail(f"map entry {i} is not an object - not checked"); continue
        where = f"map entry {i} ({e.get('spec', '?')}:{e.get('line', '?')})"
        is_excluded = str(e.get("status", "")).strip().lower() == "excluded"
        refs = [e["code"]] if isinstance(e.get("code"), str) else list(e.get("code") or [])
        refs = [r for r in refs if r]
        probes = [(b / e["spec"], _probe(b / e["spec"])) for b in bases] if isinstance(e.get("spec"), str) and \
            e["spec"] else []
        spec_file = next((f for f, kind in probes if kind == "file"), None)
        if e.get("spec") and spec_file is None:
            fail(f"{where}: spec file {e['spec']!r} " + ("cannot be read (no permission)" if any(
                kind == "unreadable" for _, kind in probes) else "not found") + " - NOT checked."); continue
        if spec_file is not None and _secret_named(spec_file, spec_file.resolve()):
            fail(f"{where}: spec file {e['spec']!r} looks like a secrets file - refused, never sent - NOT checked.")
            continue
        line = _as_line(e.get("line"))
        text = e.get("text")
        if not text and spec_file is not None and line:
            spec_lines = _spec_text(spec_file.read_bytes()).split("\n")
            text = spec_lines[line - 1].strip(" -*|#") if line <= len(spec_lines) else None
        if not isinstance(text, str) or not text:
            fail(f"{where} has no \"text\" - NOT checked."); continue
        if spec_file is not None:
            if str(spec_file) not in spec_cache:          # not setdefault(): that would parse the spec every time
                spec_cache[str(spec_file)] = _spec_index(spec_file)
            index = spec_cache[str(spec_file)]
            snap = _snap(e.get("spec_text") or "")
            norm = _norm_text(text)
            verbatim = _find_snapshot(index, norm) is not None
            if snap:
                hit = _find_snapshot(index, snap, line if isinstance(line, int) else 0)
                if hit is None and is_excluded:
                    stale_excluded.append(line); continue
                if hit is None:
                    fail(f"{where}: the spec changed since this entry was reviewed - NOT checked. "
                         f"Review the entry against the current spec, then update its text, and paste the "
                         f"current spec paragraph into spec_text."); continue
                if hit != line:
                    moved += 1
                    line = hit
            elif not verbatim:
                nosnap += 1
            # An entry always covers its own sentence - including when that sentence is one the
            # reader assembles (a table row joined from its cells, a list item carrying the heading
            # that holds its predicate), which is not word-for-word anywhere in the file. Only a
            # paraphrase ALSO stands for the whole snapshot; otherwise mapping one sentence would
            # count every other sentence in its paragraph as covered.
            here = covered.setdefault(str(spec_file.resolve()), set())
            shown.setdefault(str(spec_file.resolve()), os.path.relpath(spec_file))      # the name it was given
            here.add(norm)
            on_line.setdefault(str(spec_file.resolve()), {}).setdefault(line, []).append(norm)
            if not verbatim and snap:
                here.add(snap)
        if not refs and not is_excluded:                    # its sentence is in the map: say only what is missing
            fail(f"{where} has no \"code\" - NOT checked. Fill it in, or if the sentence is not a requirement "
                 f"set \"status\": \"excluded\" and say why in \"why\"."); continue
        if is_excluded:
            excluded.append(line)
            if not str(e.get("why") or "").strip():
                no_reason.append(line)
            continue
        found = [_read_ref(r, syms, bases, problems, where) for r in refs]
        if not all(found):
            fail(f"{where} - NOT checked: {sum(1 for f in found if f is None)} of its {len(refs)} code "
                 f"reference(s) could not be resolved (see above)."); continue
        if bad := next((ch for ch in text if "\ud800" <= ch <= "\udfff"), None):
            # a JSON "\ud83d" escape alone (half of an emoji, as a tool that cuts escaped text leaves it): the text is
            # sent and hashed, and no request can carry it, so the check would stop at it
            fail(f"{where}: its text holds a lone surrogate (\\u{ord(bad):04x}, half of a character) - NOT checked. "
                 f"Retype that text in the map."); continue
        if str(e.get("status", "reviewed")).lower() != "reviewed":
            unreviewed += 1
        out.append(Claim(text=text, doc=e.get("spec", str(path)), line=line, symbols=found, why_paired="from map",
                         map_line=_as_line(e.get("line")) or None))
    MAP_COUNTS.update(excluded=len(excluded), moved=moved)
    named_specs, bad_specs = map_specs(path)
    if bad_specs:
        fail(bad_specs)
    MAP_WARNINGS.clear()
    for named in named_specs:                               # what the user named: a folder stays the source
        kinds = [(b, _probe(b / named)) for b in bases]
        base = next((b for b, kind in kinds if kind in ("file", "dir")), None)
        if base is None and any(kind == "unreadable" for _, kind in kinds):
            fail(f"the map's \"specs\" names {named!r}, which cannot be read (no permission) - no spec file there "
                 f"is checked.")
            continue
        if base is None:
            fail(f"the map's \"specs\" names {named!r}, which is not found - no spec file there is checked. If it "
                 f"was moved or renamed, write its new path in \"specs\".")
            continue
        lost: list[str] = []
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                named_files, _ = expand_docs(base, [named], ignore, dropped=lost,
                                             also_named=[b / n for n in named_specs for b in bases])
        except (Stop, OSError) as e:
            fail(f"the map's \"specs\" names {named!r}, which cannot be read as a spec: {e}")
            continue
        MAP_WARNINGS.extend(f"{named} (named in the map's \"specs\"): {w}" for w in lost)
        for f in named_files:
            covered.setdefault(str(f.resolve()), set())
            shown.setdefault(str(f.resolve()), os.path.relpath(f))
    notes = []
    if no_reason:
        notes.append(f"{len(no_reason)} excluded entries do not say why (lines "
                     + ", ".join(str(ln) for ln in no_reason[:15]) + (" ..." if len(no_reason) > 15 else "")
                     + ") - add a \"why\" so a reviewer can see it was a decision")
    if stale_excluded:
        notes.append(f"{len(stale_excluded)} excluded sentences have changed in the spec (were at lines "
                     + ", ".join(str(ln) for ln in stale_excluded[:15])
                     + (" ..." if len(stale_excluded) > 15 else "")
                     + ") - decide again whether each is a requirement, then update its spec_text")
    if unreviewed:
        notes.append(f"{unreviewed} map entries are not marked \"status\": \"reviewed\" - a real run checks them "
                     f"as they are, and word-overlap guesses are often wrong")
    if moved:
        print(f"  note: {moved} entries' sentences moved to a new line in the spec; the new line numbers are shown")
    if nosnap:
        notes.append(f"{nosnap} entries have no spec_text and their text is not word-for-word in the spec, so a "
                     f"spec change cannot be ruled out - paste the spec paragraph each one is about into its "
                     f"spec_text")
    for f, texts in covered.items():
        # also covered: a sentence inside its paragraph's entries read together - a map drafted before
        # CJK splitting cut "…비교한다. 예: 1.0.0 < 2.0.0." at the ':' into two entries
        flat = ((lambda t: _DENSE_SPACE.sub("", t).replace(_KEPT_SPACE, ""))   # the spec's comparison rule, as in
                if any(_DENSE_LETTER.search(t) for _, t in prose_blocks(Path(f)))   # _spec_index; a space in a code
                else (lambda t: t))                 # span is the snapshot's business, not coverage's
        texts = {flat(t) for t in texts}
        as_code: list[tuple[int, str]] = []
        sents = list(spec_sentences(Path(f), skipped=as_code))
        if as_code:
            MAP_SKIPPED.append(code_lines_note(shown.get(f, os.path.relpath(f)), as_code))
        joined = ({ln: flat(_dense_join(" ".join(ts))) for ln, ts in on_line.get(f, {}).items()}
                  if any(_CJK_ANY.search(s) for _, s in sents) else {})      # English: exactly as before
        missing = [(ln, snt) for ln, snt, n in ((ln, snt, flat(_norm_text(snt))) for ln, snt in sents)
                   if not any(n in t or t in n for t in texts) and n not in joined.get(ln, "")]
        if missing:
            notes.append(f"{len(missing)} sentences in {shown.get(f, os.path.relpath(f))} are not in the map, so NOT "
                         f"checked: lines "
                         + ", ".join(str(ln) for ln, _ in missing[:15]) + (" ..." if len(missing) > 15 else ""))
    MAP_NOTES[:] = notes
    for n in notes + MAP_SKIPPED:
        print(f"  note: {n}")
    for w in MAP_WARNINGS:
        print(f"  WARNING: {w}")
    return out


MAP_NOTES: list[str] = []      # coverage and review notes from the last map load (--strict turns them into problems)
MAP_SKIPPED: list[str] = []    # spec lines the last map load read as code: said, never a --strict problem
MAP_COUNTS: dict[str, int] = {"excluded": 0, "moved": 0}
MAP_WARNINGS: list[str] = []   # spec files in a folder the map's "specs" names that were NOT used (skipped folder, link, ...)

# ─────────────────────────────────────────── 2b. which spec file is the current one
#
# A project can hold several spec documents, or several versions of one: spec-v1.md next to
# spec-v2.md, a copy in archive/, a dated snapshot, a file whose first lines say it was
# superseded. Which one is current only the user knows. So what the user names - files or a
# folder - is used exactly as named, never second-guessed. When nothing is named, the candidates
# are listed with hints (their last commit, signs of an old copy, which of several versions looks
# newest) to help the user choose; the hints never decide.
import datetime as _datetime  # noqa: E402
import subprocess as _subprocess  # noqa: E402
import threading as _threading  # noqa: E402
from pathlib import PurePosixPath  # noqa: E402

SPEC_SUFFIXES = (".md", ".rst")
HEAD_LINES = 40                  # a document says it is superseded at its top, if anywhere
_HISTORY_WORDS = frozenset("old archive archived archives deprecated obsolete superseded legacy backup backups bak "
                           "previous prev history outdated".split())
# Words that mark another edition of the same document without saying it is old: they are left
# out of the family key only, and never reported as a sign of age.
_EDITION_WORDS = frozenset("new latest final copy updated revised".split())
_SPEC_WORDS = frozenset("spec specs specification specifications requirement requirements design designs "
                        "architecture adr adrs decision decisions rfc rfcs prd prds srs proposal proposals api "
                        "apis pep peps".split())
_DATE_TOKEN = re.compile(r"(?<!\d)((?:19|20)\d\d)([-_.]?)(0[1-9]|1[0-2])(?:\2(0[1-9]|[12]\d|3[01]))?(?!\d)")
# A pre-release belongs to its version: spec-2.0-rc1.md and v1.10.0-next.0-changelog.md are versions
# of spec.md and of the changelog, older than 2.0 and 1.10.0. Oldest kind first. The word must have a
# number after it or end the name: api-v2-dev-guide.md is a developer guide, not a pre-release.
_PRERELEASE = ("dev", "alpha", "beta", "pre", "preview", "next", "rc")
_VERSION_TOKEN = re.compile(r"(?:^|(?<=[-_.\s]))(?:(?:v|ver|version|rev|revision)[-_\s]?(\d+(?:\.\d+)*)"
                            r"|(\d+(?:\.\d+)+))(?:[-_.]?(dev|alpha|beta|preview|pre|next|rc)(?:[-_.]?(\d+)|$))?"
                            r"(?=$|[-_.\s])", re.I)

# How the top of a document says that it is no longer the current one.
_OLD = r"(?:superseded|deprecated|obsolete|outdated|retired|archived|replaced|withdrawn|reverted)"
_NO_LONGER = (r"no\s+longer\s+(?:current|valid|maintained|in\s+use|used|accurate|applies|applicable|"
              r"up[-\s]to[-\s]date)")
# Quote, admonition, emphasis - not list items. An emphasis mark must be followed by text, never by
# another mark: otherwise a line of 35 stars (a Sphinx title's underline) is split every possible
# way before the match fails, and that takes minutes.
_BANNER_MARKS = r"(?:>\s*|\[!\w+\]\s*|[*_]{1,3}(?=[^\s*_]))*"
_BANNER_END = r"[*_`]*\s*(?:$|[:.,;!()\[\]|–—-]|\s+(?:by|in\s+favou?r\s+of|see|use)\b)"
_LATER = r"(?:ultimately|finally|later|eventually|since|subsequently)"
_DOC_NOUN = r"(?:document|doc|page|spec|specification|design|adr|rfc|proposal|decision|prd|srs|requirements)"
_ONLY_PART = (r"(?![^.;]{0,300}\b(?:in\s+parts?|parts?\s+(?:of\s+(?:it|them)|is|was|are|were|has|have)|partly|"
              r"partially|mostly|largely)\b)")
_DECLARATIONS = [
    # "Status: Superseded by ADR-7", "- **Status:** deprecated", "| Status | Obsolete |", "status: accepted,
    # superseded by ADR-9", "Status: Proposed, accepted, reconsidered, and ultimately reverted.", YAML front matter
    re.compile(rf"^\s*(?:[>*_|-]\s*)*status\s*[*_]*\s*[:=|]\s*[*_`]*\s*(?:(?:{_OLD}|{_NO_LONGER}){_BANNER_END}"
               rf"|\w+\s*[,;(]\s*superseded\s+by\b|[^|]*?[,;]\s*(?:and\s+)?{_LATER}\s+[*_]*{_OLD}{_BANNER_END})",
               re.I),
    re.compile(r"^\s*(?:deprecated|obsolete|superseded|archived|outdated)\s*:\s*(?:true|yes)\s*$", re.I),
    # "> **Deprecated:** see v2", "Superseded by spec-v2.md", "OBSOLETE", "No longer maintained."
    # Only where a paragraph starts, or after a quote or emphasis mark (see declared_old).
    re.compile(rf"^\s*{_BANNER_MARKS}(?:(?:note|warning|important|caution|attention)[*_]*\s*:?\s*[*_]*\s*)?"
               rf"(?:{_OLD}|{_NO_LONGER}){_BANNER_END}", re.I),
    # "This document is obsolete", "This spec has been superseded by ...", "This page is no longer
    # maintained", "This RFC was previously approved, but later withdrawn". Only "this": "the file is
    # archived after 30 days" is a requirement, not a status. Never a part of it: "This RFC was
    # previously approved, but part of it later withdrawn", "Part of this RFC was later withdrawn".
    # The look ahead for "part" reads at most 300 characters: unbounded, it read to the end of the
    # sentence at every "this spec", and a long line that repeats it took minutes. Both forms have
    # it: "Part of this spec is superseded by ADR-9", "This document has been superseded in part".
    # In the first form it reads only words that limit the declaration to a part: "in part", "part
    # of it", "parts were", "partly" - never "part of the platform", "as part of the cleanup" or
    # "docs/part-2.md". The second form ("... later/since superseded") keeps 1.7.6's look ahead: any
    # "part", "parts", "partly", "mostly" or "largely" later in it ("since superseded in large part").
    re.compile(rf"(?<!\bpart of )(?<!\bparts of )\bthis\s+{_DOC_NOUN}\b{_ONLY_PART}"
               rf"[^.;]{{0,80}}?\b(?:is|was|are|were|has\s+been|have\s+been)\s+(?:now\s+)?"
               rf"(?:{_OLD}|{_NO_LONGER})\b"
               rf"|(?<!\bpart of )(?<!\bparts of )\bthis\s+{_DOC_NOUN}\b"
               rf"(?![^.;]{{0,300}}\b(?:part|parts|partly|partially|mostly|largely)\b)"
               rf"[^.;]{{0,80}}?\b{_LATER}\s+(?:been\s+)?[*_]*{_OLD}\b", re.I),
]
# "Section 3 of this spec has been superseded", "Chapters 2-4 of this document are obsolete": a part of
# it, named before "this" - which a look behind cannot read, as it has to be of one fixed width.
_PART_BEFORE = re.compile(r"(?:\b(?:part|parts|portions?|sections?|chapters?|appendix|appendices|paragraphs?|"
                          r"clauses?)\b[\w\s.,&§–-]{0,30}?|\b(?:most|some|much)\s+)\bof\s+$", re.I)


def _says_this_is_old(line: str) -> bool:
    """Does `line` say that this document is superseded, withdrawn or no longer current - all of it."""
    return any(not _PART_BEFORE.search(line[max(0, m.start() - 60):m.start()])
               for m in _DECLARATIONS[3].finditer(line))


# A header field that names what replaced the document: "Superseded-By: 3333" (a PEP's header). It
# counts anywhere in the header block, not only where a paragraph starts.
_FIELD_BY = re.compile(r"^\s*(?:superseded|replaced|obsoleted)[-_ ]by\s*:\s*\S", re.I)
# A template's empty field says nothing: "Superseded by: N/A", "| Replaced by | - |", "Superseded-By:
# <pep number>". One run of marks, then at most one placeholder: no two parts of the pattern can take
# the same characters, so a long line cannot make the search slow.
_EMPTY_BY = re.compile(r"\b(?:by|favou?r\s+of)[\s*_`|:=]*(?:(?:n/?a|none|nothing(?:\s+yet)?|tbd|null|-+|–|—|~|"
                       r"<[^>/@]*>)[\s*_`|]*)?$", re.I)
# After such a line the next line starts a new paragraph, as it does after a blank line: a lone HTML
# tag, an admonition (:::, !!!, ???) or an RST directive (".. note::").
_BLOCK_OPENER = re.compile(r"^\s*(?:</?[A-Za-z][^>]*>\s*$|:::|!!!|\?\?\?|\.\.\s+[\w-]+::)")
_TITLE_MARK = re.compile(rf"[(\[]\s*(?:{_OLD}|{_NO_LONGER})\s*[)\]]|[-–—:|]\s*[*_]*(?:{_OLD}|{_NO_LONGER})"
                         rf"[*_]*\s*$", re.I)
_UNDERLINE = re.compile(r"^\s*([=\-~^*#+`])\1{2,}\s*$")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")


def _name_tokens(name: str) -> tuple[list, list, list[str]]:
    """What one file or folder name says about its age: (dates, versions, other words). Dates are
    real calendar dates only; a bare number is not a version (0001-use-postgres.md is decision 1,
    not version 1 of anything)."""
    s = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=v\d)", " ", name)
    dates: list = []
    versions: list = []

    def date(m: re.Match) -> str:
        year, sep, month, day = m.group(1), m.group(2), m.group(3), m.group(4)
        if not sep and day is None:
            return m.group(0)                     # 202405 is not how anyone writes a date
        try:
            when = _datetime.date(int(year), int(month), int(day or 1))
        except ValueError:
            return m.group(0)                     # 2024-02-30
        if not 1990 <= when.year <= _datetime.date.today().year + 1:
            return m.group(0)
        dates.append((when, m.group(0)))
        return " "

    def version(m: re.Match) -> str:
        numbers = tuple(int(x) for x in (m.group(1) or m.group(2)).split("."))
        numbers += (0,) * (8 - len(numbers))
        pre = (0, _PRERELEASE.index(m.group(3).lower()), int(m.group(4) or 0)) if m.group(3) else (1,)
        versions.append((numbers + pre, m.group(0).strip("-_. ")))     # (sort key, as written)
        return " "
    s = _VERSION_TOKEN.sub(version, _DATE_TOKEN.sub(date, s))
    return dates, versions, [w.lower() for w in re.split(r"[\W_]+", s) if w]      # any script: требования, 要件


def _age_words(words: list[str]) -> list[str]:
    """The words of one name that mark it as an old copy - old, archive, legacy and the like - when
    such a word is the whole name, or its first or last word (words such as copy or new are not
    counted). In the middle it is the name's subject: infra-database-backups-bucket is a bucket for
    backups and no-deprecated-bui-tokens a lint rule, not old copies of anything."""
    core = [w for w in words if w not in _EDITION_WORDS]
    return [w for k, w in enumerate(core) if w in _HISTORY_WORDS and k in (0, len(core) - 1)]


_INDEX_NAMES = frozenset("readme index contents".split())


def _segments(rel: str) -> list[tuple[str, str, bool]]:
    """(the part as written, the name to read, is it the file itself) for each part of a path."""
    parts = PurePosixPath(rel).parts
    return [(p, PurePosixPath(p).stem if k == len(parts) - 1 else p, k == len(parts) - 1)
            for k, p in enumerate(parts)]


def _family_word(name: str) -> str:
    core = [w for w in _name_tokens(name)[2] if w not in _EDITION_WORDS]
    return "".join(w for w in core if w not in _age_words(core))


def spec_family(rel: str) -> str:
    """The document a file is a version of: its path with version numbers, dates, words such as
    old/archive/legacy, and separators taken out. docs/spec-v2.md, docs/archive/spec.md and
    docs/2024-05/spec.md are all 'docs/spec'. Numbered documents stay apart: 0001-use-postgres.md
    and 0002-use-redis.md are two decisions, not two versions of one. When nothing of the name is
    left (versions/3.0.0.md) the folder is the family: 'versions/'. A README, index or contents
    file directly in a folder named only by such a word (archive/, _archive_/, old/) is that
    folder's own page, not an old copy of the README above it: _archive_/README.md is
    'archive/readme'. app-legacy/README.md is still a version of app/README.md."""
    segs = _segments(rel)
    words = [_family_word(n) for _, n, last in segs if not last]
    if words and not words[-1] and segs[-1][1].lower() in _INDEX_NAMES and _age_words(_name_tokens(segs[-2][1])[2]):
        words[-1] = "".join(_name_tokens(segs[-2][1])[2])  # the folder's name is only such words: archive/, _old_/
    folder = "/".join(w for w in words if w)
    stem = _family_word(segs[-1][1]) if segs else ""
    if stem:
        return f"{folder}/{stem}" if folder else stem
    return f"{folder}/" if folder else "./"


def _family_key(rel: str) -> str:
    return spec_family(rel).rstrip("/") or "."      # docs/spec.md and docs/spec/v2.md are one family


def path_history(rel: str) -> list[str]:
    """Why a path looks like an old copy, in plain words: a version number, a date, or a word such
    as old or archive, in its name or in one of its folders."""
    out = []
    for seg, name, last in _segments(rel):
        dates, versions, words = _name_tokens(name)
        where = "its name" if last else f"its folder '{seg}'"
        out += [f"{where} has a date ({raw})" for _, raw in dates]
        out += [f"{where} has a version number ({raw})" for _, raw in versions]
        old = list(dict.fromkeys(_age_words(words)))
        if not last and old and words == old[:1]:
            out.append(f"it is in a folder named '{seg}'")
        else:
            out += [f"{where} has the word '{w}'" for w in old]
    return out


def _read_head(path: Path, n: int = HEAD_LINES) -> list[str]:
    """The top n lines, however long, read as prose_blocks reads them (see _spec_text), in linear time: each chunk
    is decoded once and only its own line breaks are counted (`\r\n` counts twice, so up to 2n lines are read)."""
    try:
        with open(path, "rb") as f:
            chunk = first = f.read(1 << 16)
            enc = "utf-16" if chunk[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
            dec, parts, breaks = codecs.getincrementaldecoder(enc)(errors="replace"), [], 0
            while chunk and breaks < 2 * n:
                parts.append(text := dec.decode(chunk))
                breaks += text.count("\n") + text.count("\r")
                chunk = f.read(1 << 16)
            parts.append(dec.decode(b"", final=True))
    except OSError:
        return []
    text = "".join(parts).replace("\r\n", "\n").replace("\r", "\n")
    return text.removesuffix("\n").split("\n")[:n] if first else []


def _title_index(lines: list[str]) -> int | None:
    """The line of the document's first heading (markdown #, or a line underlined with === or ---)."""
    start = 0
    if lines and lines[0].strip() == "---":                 # YAML front matter
        start = next((i + 1 for i in range(1, len(lines)) if lines[i].strip() in ("---", "...")), 0)
    fence = None
    for i in range(start, len(lines)):
        if m := _FENCE.match(lines[i]):
            fence = None if fence and m.group(1)[0] == fence else (fence or m.group(1)[0])
            continue
        if fence or not lines[i].strip():
            continue
        if re.match(r"^\s{0,3}#{1,6}\s+\S", lines[i]):
            return i
        if i + 1 < len(lines) and _UNDERLINE.match(lines[i + 1]) and not _UNDERLINE.match(lines[i]):
            return i
    return None


def _front_matter_end(lines: list[str]) -> int:
    """The index of the line that closes the YAML front matter; 0 when there is none."""
    if lines and lines[0].strip() == "---":
        return next((i for i in range(1, len(lines)) if lines[i].strip() in ("---", "...")), 0)
    return 0


def _title_says_old(text: str) -> bool:
    """Does a title say the document is old: "Payments spec (DEPRECATED)", "ADR013: [superseded] ..."."""
    return bool(_TITLE_MARK.search(text) or _DECLARATIONS[2].match(text) or _says_this_is_old(text))


def declared_old(lines: list[str]) -> tuple[int, str] | None:
    """(line number, the line) where the top of a document says it is superseded, deprecated,
    obsolete, withdrawn, reverted or no longer current; None if it does not. Code blocks are
    skipped, and so is a template's empty field ("Superseded by: N/A"). A spec that talks ABOUT
    deprecated things ("Deprecated endpoints return 410") is not saying that it is deprecated
    itself. A bare "Deprecated." or "Replaced by ..." counts only where a paragraph starts (or after
    a quote or emphasis mark): in the middle of a hard-wrapped paragraph it is the end of a sentence
    ("... until all non-terminal symbols have been / replaced by terminal characters.")."""
    title = _title_index(lines)
    matter = _front_matter_end(lines)
    fence = None
    starts = True                                           # does this line start a paragraph?
    for i, raw in enumerate(lines):
        if m := _FENCE.match(raw):
            fence = None if fence and m.group(1)[0] == fence else (fence or m.group(1)[0])
            starts = True
            continue
        if fence:
            continue
        if not raw.strip() or _UNDERLINE.match(raw):       # a blank line, ---, a title's underline
            starts = True
            continue
        first, starts = starts, bool(_BLOCK_OPENER.match(raw))
        if _EMPTY_BY.search(raw):
            continue
        if 0 < i < matter and (m := re.match(r"\s*title\s*:\s*['\"]?(.+?)['\"]?\s*$", raw, re.I)):
            if _title_says_old(m.group(1)):                 # title: 'ADR013: [superseded] Use node-fetch'
                return i + 1, raw.strip()
            continue
        if i == title:
            if _title_says_old(re.sub(r"^\s{0,3}#{1,6}\s+", "", raw)):
                return i + 1, raw.strip()
            starts = True
            continue
        if raw.lstrip().startswith("#"):
            starts = True
            continue                                        # a section heading ("## Deprecated fields")
        banner = first or raw.lstrip().startswith((">", "[!", "*", "_"))
        if (_DECLARATIONS[0].match(raw) or _DECLARATIONS[1].match(raw) or _FIELD_BY.match(raw)
                or (banner and _DECLARATIONS[2].match(raw)) or _says_this_is_old(raw)):
            return i + 1, raw.strip()
    return None


def _title_of(lines: list[str], fields: bool = True) -> str | None:
    """The document's title: its front matter's title, a Title: field of a header block at the top
    (not with fields=False), else its first heading."""
    if lines and lines[0].strip() == "---":
        for ln in lines[1:]:
            if ln.strip() in ("---", "..."):
                break
            if m := re.match(r"\s*title\s*:\s*['\"]?(.+?)['\"]?\s*$", ln, re.I):
                return m.group(1)
    # A header block of "Name: value" fields at the very top, as PEPs and Rust RFCs have ("Title:
    # Style Guide for Python Code", "- Feature Name: `box_syntax`"): their first heading is only
    # "Abstract" or "Summary".
    field = re.compile(r"(?:[-*]\s+)?[A-Za-z][\w -]*:(?:\s|$)")
    if fields and lines and field.match(lines[0]):
        for ln in lines:
            if m := re.match(r"(?:[-*]\s+)?(?:title|feature[-\s]name)\s*:\s*(.+?)\s*$", ln, re.I):
                return m.group(1).strip("`'\" ") or None
            if not ln.strip() or not (field.match(ln) or ln[:1].isspace()):
                break                                       # the end of the header block
    i = _title_index(lines)
    if i is None:
        return None
    return re.sub(r"^\s{0,3}#{1,6}\s+|\s+#+\s*$", "", lines[i]).strip() or None


def _suggests_spec(rel: str, title: str | None) -> bool:
    words = {w for _, name, _ in _segments(rel) for w in _name_tokens(name)[2]}
    if title:
        words |= {w.lower() for w in re.split(r"[\W_]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", title)) if w}
    return bool(words & _SPEC_WORDS)


def env_key() -> str:
    """TYPESAFE_API_KEY from the environment - or '' when it is unset, empty, or a client's placeholder
    that was never filled in (`${user_config.typesafe_api_key}`): such a string is not a key, and it
    must neither be sent nor hide a key stored elsewhere."""
    v = os.environ.get("TYPESAFE_API_KEY", "").strip()
    return "" if v.startswith("${") or "user_config." in v else v


GIT_MISSING = "git is not installed, or not on the PATH this tool was started with"


def trusted_exe(name: str) -> str | None:
    """Absolute path of a program in an absolute PATH folder - never one in the current (project)
    folder. On Windows a bare program name is looked up in the current folder before PATH, so a
    git.exe or gh.exe committed to a project would run in place of the real one; the tools therefore
    run the path this returns. PATH is walked here rather than with shutil.which, which searches the
    current folder first on Windows before Python 3.12. The path is kept as found, not resolved: a
    link such as snap's /snap/bin/gh chooses what to run by the name it is started under."""
    try:
        cwd = os.path.realpath(os.getcwd())
    except OSError:                              # the current folder was removed: nothing can be in it
        cwd = None
    exts = [""]
    if os.name == "nt" and not os.path.splitext(name)[1]:
        exts = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if e]
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if not folder or not os.path.isabs(folder) or (cwd and os.path.realpath(folder) == cwd):
            continue
        for ext in exts:
            exe = os.path.join(folder, name + ext)
            if os.path.isfile(exe) and os.access(exe, os.X_OK):
                return exe
    return None


def git_argv(*args: str) -> list[str]:
    """A git command line with git's absolute path. Raises FileNotFoundError, as running a missing
    program would, when git cannot be found."""
    exe = trusted_exe("git")
    if exe is None:
        raise FileNotFoundError(2, "No such file or directory", "git")
    return [exe, *args]


def _git_missing() -> bool:
    return trusted_exe("git") is None


def need_git(then: str) -> None:
    """Stop with a message the user can act on, not a bare FileNotFoundError, when git cannot be run."""
    if _git_missing():
        raise Stop(f"{GIT_MISSING}, so {then}")


def _in_git_worktree(root: Path) -> bool:
    """Whether root is inside a git working tree, told without running git (for when git is missing)."""
    root = Path(root).resolve()
    return any((p / ".git").exists() for p in (root, *root.parents))


def _git_folder_on_gits_way_up(root: Path) -> Path | None:
    """The first .git, from root up, that git looked at and is not an empty folder, or None. git looks no
    higher than the deepest GIT_CEILING_DIRECTORIES entry above root, nor past a mount point unless
    GIT_DISCOVERY_ACROSS_FILESYSTEM is set; an empty .git folder it passes by (as code_audit's)."""
    start = Path(root).resolve()
    ceilings = set()
    for c in os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep):
        if c and os.path.isabs(c):
            ceilings |= {Path(os.path.normpath(c)), Path(c).resolve()}
    ceiling = max((c for c in ceilings if c in start.parents), key=lambda c: len(c.parts), default=None)
    across = os.environ.get("GIT_DISCOVERY_ACROSS_FILESYSTEM", "").lower() in {"1", "true", "yes", "on"}
    try:
        device = os.stat(start).st_dev
    except OSError:
        return None
    for d in (start, *start.parents):
        if d == ceiling:
            return None
        g = d / ".git"
        try:
            if d != start and not across and os.stat(d).st_dev != device:
                return None
            if g.is_dir():
                if next(g.iterdir(), None) is not None:
                    return g
            elif g.exists():                                 # a dangling .git link: git walks past it
                return g
        except OSError:                                      # a .git it cannot open counts as one
            return g
    return None


def _git_list(root: Path, extra: list[str]) -> list[str]:
    # LC_ALL=C: git's messages in English, which the check below reads (a translated git stopped the finder)
    r = _subprocess.run(git_argv("-C", str(root), "ls-files", "-z", *extra), capture_output=True, timeout=60,
                        stdin=_subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C"})
    if r.returncode != 0:
        err = r.stderr.decode(errors="replace")
        # Outside a repository only as code_audit.tracked_files tells it: "not a git repository (or any of the
        # parent directories | or any parent up to mount point ...)" is git finding none on its way up - past an
        # empty .git folder, a ceiling, a mount - and no .git that holds something is on that way (a repository
        # git cannot read any more). A worktree whose repository is gone ("not a git repository: <gitdir>") stops.
        # With no .git at all from here up, nothing git says makes it a repository.
        if "not a git repository (or any" in err and _git_folder_on_gits_way_up(root) is None \
                or not _in_git_worktree(root):
            raise LookupError(err)
        raise GitListError(err.strip())
    # os.fsdecode, not a decode that replaces bytes: a name that is not valid UTF-8 must still name
    # the file on disk (SpecSurvey sets such names aside, see _utf8).
    return [os.fsdecode(p) for p in r.stdout.split(b"\0") if p]


def _doc_listing(root: Path, ignore: tuple[str, ...]) -> tuple[list[str], set[str], bool]:
    """(every .md/.rst file git would commit - tracked, or new and not ignored; the ones git
    tracks; whether this is a git repository). Outside git: every such file outside the ignored
    folders. Symbolic links, files in ignored folders, and tracked files deleted from the working
    tree (git still lists them until the deletion is committed) are never listed."""
    ign = set(ignore)

    def keep(rel: str) -> bool:
        parts = rel.split("/")
        return (PurePosixPath(rel).suffix.lower() in SPEC_SUFFIXES and not any(p in ign for p in parts[:-1])
                and not (root / rel).is_symlink() and (root / rel).is_file())
    try:
        tracked = _git_list(root, [])
        new = _git_list(root, ["-o", "--exclude-standard"])
    except (LookupError, FileNotFoundError):
        walked = (p.relative_to(root).as_posix() for p in _discover(root, ignore))
        return sorted(f for f in walked if keep(f)), set(), False
    except _subprocess.TimeoutExpired:
        raise Stop("git took more than 60 s to list this project's files, so no spec file could be looked "
                   "for.") from None
    if not tracked and not new and any(True for _ in _discover(root, ignore)):
        # git lists nothing at all, yet there are files: the project folder is ignored by a repository
        # it sits in. Its files are the project's - list them as outside git.
        walked = (p.relative_to(root).as_posix() for p in _discover(root, ignore))
        return sorted(f for f in walked if keep(f)), set(), False
    return sorted({f for f in tracked + new if keep(f)}), set(tracked), True


def _last_commits(root: Path, paths: list[str], timeout: float = 60) -> tuple[dict[str, int], str | None]:
    """Unix time of the last commit that touched each path - ONE `git log` pass, newest commit
    first, stopped as soon as every path has been seen. Paths git never committed are left out.
    Returns (those times, None) - or, when git log did not get to the end, (what it found, why):
    the paths it had not reached yet may well be committed, so they are unknown, not uncommitted."""
    want, found = set(paths), {}
    if not want:
        return found, None
    try:
        cmd = git_argv("-C", str(root), "-c", "core.quotepath=off", "log", "-z", "--relative", "--no-renames",
                       "--format=%x01%ct", "--name-only", "--", *(f":(literal){p}" for p in sorted(want)))
        proc = _subprocess.Popen(cmd, stdout=_subprocess.PIPE, stderr=_subprocess.DEVNULL, stdin=_subprocess.DEVNULL)
    except OSError as e:
        return found, f"git log could not be run ({e})"
    stopped = _threading.Event()

    def stop() -> None:
        stopped.set()
        proc.kill()
    timer = _threading.Timer(timeout, stop)
    timer.start()
    try:
        buf, when = b"", None
        while len(found) < len(want):
            chunk = proc.stdout.read1(65536)
            if not chunk:
                break
            *tokens, buf = (buf + chunk).split(b"\0")
            for t in tokens:
                t = t.lstrip(b"\n")
                if t.startswith(b"\x01"):
                    when = int(t[1:] or 0)
                elif t and when is not None:
                    name = os.fsdecode(t)                       # as _git_list names it
                    if name in want and name not in found:
                        found[name] = when
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
    if stopped.is_set() and len(found) < len(want):
        return found, f"git log was stopped after {timeout:g} s"
    return found, None


def _utf8(name: str) -> bool:
    """Is a file name valid UTF-8? One that is not cannot be written into a map (JSON is UTF-8)
    or shown in a reply, so such a file is named in a warning and never used."""
    try:
        name.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _readable(name: str) -> str:
    """A file name as it can be shown: each byte that is not UTF-8 becomes the replacement mark, and so does a
    lone UTF-16 surrogate in a Windows name (surrogateescape takes only the U+DC80-U+DCFF it made)."""
    try:
        return name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    except UnicodeEncodeError:
        return "".join("\ufffd" if "\ud800" <= c <= "\udfff" else c for c in name).encode(
            "utf-8", "surrogateescape").decode("utf-8", "replace")


def _not_utf8_warning(names: list[str], where: str) -> str | None:
    """The warning for files that were set aside because their names are not valid UTF-8."""
    if not names:
        return None
    return (f"{len(names)} file(s) {where} were left out because their names are not valid UTF-8, so a map "
            f"cannot record them: {', '.join(_readable(n) for n in names)}. Rename them if they are part of the "
            f"spec.")


class SpecSurvey:
    """What a project's documents say about which spec is current: one listing of the documents,
    the top of each file read at most once, one `git log` pass per prefetch."""

    def _secret(self, f: str) -> bool:
        try:
            return _secret_named(Path(f), (self.root / f).resolve())
        except (OSError, RuntimeError, ValueError):
            return _secret_named(Path(f))

    def __init__(self, root: Path, ignore) -> None:
        self.root = Path(root).resolve()
        listed, self.tracked, self.is_git = _doc_listing(self.root, tuple(ignore))
        # a secrets file (.env.md, or a link to one) is never read for hints nor offered as a spec
        self.docs = [f for f in listed if _utf8(f) and not self._secret(f)]
        self.not_utf8 = [f for f in listed if not _utf8(f)]     # set aside: see _utf8
        self._groups: dict[str, list[str]] = {}
        for f in self.docs:
            self._groups.setdefault(_family_key(f), []).append(f)
        self._heads: dict[str, list[str]] = {}
        self._declared: dict[str, tuple[int, str] | None] = {}
        self._commits: dict[str, int] = {}
        self._unknown: dict[str, str] = {}      # committed file -> why its last commit was not found
        self._asked: set[str] = set()
        if not self.is_git and _git_missing() and _in_git_worktree(self.root):
            # A git project without git: its files may well be committed, so their last commits are
            # unknown - never "not committed" - and a file time (the clone's) says nothing either.
            self._unknown.update({f: f"{GIT_MISSING}, so it cannot be read" for f in self.docs})

    def head(self, rel: str) -> list[str]:
        if rel not in self._heads:
            self._heads[rel] = _read_head(self.root / rel)
        return self._heads[rel]

    def declared(self, rel: str) -> tuple[int, str] | None:
        if rel not in self._declared:
            self._declared[rel] = declared_old(self.head(rel))
        return self._declared[rel]

    def title(self, rel: str) -> str | None:
        return _title_of(self.head(rel))

    def reasons(self, rel: str) -> list[str]:
        """Every sign that `rel` is an old copy (see path_history), and what its top says."""
        out = path_history(rel)
        if d := self.declared(rel):
            out.append(f"line {d[0]} says it is out of date: \"{d[1]}\"")
        return out

    def marked_old(self, rel: str) -> bool:
        """A word such as old or archive in its path, or its top says it is superseded."""
        return (any(_age_words(_name_tokens(name)[2]) for _, name, _ in _segments(rel))
                or self.declared(rel) is not None)

    def against(self, rel: str) -> list[str]:
        """The signs that count against using `rel`: all of them, except that a version number or a
        date in its path is not held against the newest version of a document."""
        why = self.reasons(rel)
        if why and not self.marked_old(rel) and self.newest(rel)[0] == rel:
            return []
        return why

    def members(self, rel: str) -> list[str]:
        """Every document that looks like a version of the same one, `rel` included."""
        return sorted(set(self._groups.get(_family_key(rel), [])) | {rel})

    def family(self, rel: str) -> str:
        return min(spec_family(m) for m in self.members(rel))

    def prefetch(self, paths) -> None:
        """Ask git, once, for the last commit of every path a caller is about to need."""
        todo = [p for p in dict.fromkeys(paths) if p in self.tracked and p not in self._asked]
        if todo:
            self._asked.update(todo)
            found, why = _last_commits(self.root, todo)
            self._commits.update(found)
            if why:
                self._unknown.update({p: why for p in todo if p not in found})

    def commit_date(self, rel: str) -> str | None:
        self.prefetch([rel])
        ts = self._commits.get(rel)
        return _datetime.datetime.fromtimestamp(ts).date().isoformat() if ts else None     # local, as git log shows it

    def commit_unknown(self, rel: str) -> str | None:
        """Why the last commit of a file git tracks was not found (git log stopped before it got
        there), or None. Such a file is not "not committed": its last commit is simply unknown."""
        self.prefetch([rel])
        return self._unknown.get(rel)

    def changed(self, rel: str) -> tuple[float | None, bool]:
        """When the file last changed: (its last commit, True), else - not committed, or no git -
        (its file time, False). (None, False) when git log stopped before it reached the file's
        last commit: its file time would be a guess (after a clone every file has the same one)."""
        self.prefetch([rel])
        if rel in self._commits:
            return float(self._commits[rel]), True
        if rel in self._unknown:
            return None, False
        try:
            return (self.root / rel).stat().st_mtime, False
        except OSError:
            return None, False

    @staticmethod
    def _version(rel: str) -> tuple | None:
        for _, name, _ in reversed(_segments(rel)):
            if versions := _name_tokens(name)[1]:
                return versions[-1][0]              # 8 numbers, then the pre-release (see _name_tokens)
        return None

    @staticmethod
    def _date(rel: str):
        for _, name, _ in reversed(_segments(rel)):
            if dates := _name_tokens(name)[0]:
                return dates[-1][0]
        return None

    def newest(self, rel: str) -> tuple[str | None, str]:
        """The newest of the documents that look like versions of `rel`'s, and how that was decided,
        in plain words; None when nothing tells them apart. A file marked old (a word such as
        archive in its path, or a line at its top) is never the newest while another one is not.
        Then: the version number in the name, else the date in the name, else the last commit."""
        members = self.members(rel)
        if len(members) == 1:
            return rel, "it is the only version"
        pool = [m for m in members if not self.marked_old(m)] or members
        if len(pool) == 1:
            return pool[0], "the others are marked as old, by a word in their path or a line at their top"
        names = []                                          # what their names said, when it did not decide
        for how, key, what in (("the version number in the name", self._version, "version number"),
                               ("the date in the name", self._date, "date")):
            keys = {m: key(m) for m in pool}
            have = [m for m in pool if keys[m] is not None]
            if len(have) == len(pool):
                best = max(keys.values())
                pool = [m for m in pool if keys[m] == best]
                if len(pool) == 1:
                    return pool[0], f"by {how}"
                names.append(f"{len(pool)} of them have the same {what} in their name")
            elif have:
                names.append(f"only {len(have)} of the {len(pool)} have a {what} in their name")
        times = {m: self.changed(m) for m in pool}
        unknown = [m for m in pool if times[m][0] is None]
        if not unknown:
            best = max(t for t, _ in times.values())
            top = [m for m in pool if times[m][0] == best]
            if len(top) == 1:
                return top[0], ("by the date of each file's last commit" if all(c for _, c in times.values()) else
                                "by when each file last changed (its last commit, or its file time when it is not "
                                "committed)")
            last = "the same last change"
        else:
            why = "; ".join(dict.fromkeys(self._unknown.get(m, "the file could not be read") for m in unknown))
            last = f"the last change of {', '.join(unknown)} is not known ({why})"
        return None, (f"nothing tells them apart: {', '.join(names) or 'no version numbers or dates in their names'}"
                      f", and {last}")


def spec_candidates(root: Path, ignore, survey: SpecSurvey | None = None) -> list[dict]:
    """Every .md/.rst file git would commit (outside git: every one outside the ignored folders)
    whose path, title or first heading suggests a spec - spec, specification, requirements, design,
    architecture, ADR, decision, RFC, PEP, PRD, SRS, proposal, API - with what the user needs to choose
    the current one: its last commit, every sign of age, and the other versions of it. The whole
    list, nothing left out."""
    s = survey or SpecSurvey(root, ignore)
    picked = [f for f in s.docs if _suggests_spec(f, s.title(f)) or _suggests_spec(f, _title_of(s.head(f), False))]
    s.prefetch(picked + [m for f in picked for m in s.members(f)])
    out = []
    for f in picked:
        members = s.members(f)
        newest, how = s.newest(f)
        decl = s.declared(f)
        # s.against, not s.reasons: a version number or a date in the name of the newest version, or of
        # a document that has no other version, is not a sign of age (proposals/2019-07-17-Webhooks.md).
        # committed: None when git cannot be run in a git project - whether git tracks the file is unknown
        committed = None if (not s.is_git and f in s._unknown) else f in s.tracked
        out.append({"path": f, "title": s.title(f), "last_commit": s.commit_date(f), "committed": committed,
                    "last_commit_not_found": s.commit_unknown(f),
                    "looks_historical": s.against(f), "self_declared": decl[1] if decl else None,
                    "family": s.family(f), "family_size": len(members), "newest_in_family": newest,
                    "newest_decided_by": how if len(members) > 1 else ""})
    return out


def not_utf8_specs(survey: SpecSurvey) -> list[str]:
    """The files spec_candidates cannot list because their names are not valid UTF-8 (see _utf8):
    those whose name, title or first heading suggests a spec. The caller names them in a warning."""
    return [f for f in survey.not_utf8 if _suggests_spec(_readable(f), survey.title(f))
            or _suggests_spec(_readable(f), _title_of(survey.head(f), False))]


def spec_families(candidates: list[dict], survey: SpecSurvey) -> list[dict]:
    """The candidates' families that have more than one member: every member with its last
    commit, the newest, and how that was decided."""
    out, seen = [], set()
    for c in candidates:
        key = _family_key(c["path"])
        if c["family_size"] < 2 or key in seen:
            continue
        seen.add(key)
        members = survey.members(c["path"])
        out.append({"family": c["family"], "members": members, "newest": c["newest_in_family"],
                    "decided_by": c["newest_decided_by"], "last_commits": {m: survey.commit_date(m) for m in members},
                    "last_commit_not_found": {m: why for m in members if (why := survey.commit_unknown(m))}})
    return out


def candidates_text(candidates: list[dict], families: list[dict]) -> list[str]:
    """The candidates as a person reads them: path, last commit, title, and every flag."""
    if not candidates:
        return ["No file in this project looks like a spec by its path, title or first heading."]
    out = [f"{len(candidates)} file(s) in this project look like specs (by their path, title or first heading). "
           f"The notes are hints to help choose, not a decision - nothing is used until the spec is named:"]
    for c in candidates:
        when = (f"last commit {c['last_commit']}" if c["last_commit"] else
                f"last commit not found: {c['last_commit_not_found']}" if c.get("last_commit_not_found") else
                "not committed")
        out.append(f"  {c['path']}  ({when})" + (f"  \"{c['title']}\"" if c["title"] else ""))
        if c["self_declared"]:
            out.append(f"      SAYS IT IS OUT OF DATE: \"{c['self_declared']}\"")
        signs = [r for r in c["looks_historical"] if not r.startswith("line ")]
        if signs:
            out.append("      looks like an old copy: " + "; ".join(signs))
        if c["family_size"] > 1:
            if c["newest_in_family"] == c["path"]:
                out.append(f"      looks like the newest of {c['family_size']} files that look like versions of one "
                           f"document ({c['newest_decided_by']})")
            elif c["newest_in_family"]:
                out.append(f"      looks newer: {c['newest_in_family']} ({c['newest_decided_by']})")
            else:
                out.append(f"      one of {c['family_size']} files that look like versions of one document; which "
                           f"is newest cannot be told - {c['newest_decided_by']}")
    if families:
        out += ["", "Files that look like versions of one document:"]
        for f in families:
            unknown = f.get("last_commit_not_found") or {}
            out.append(f"  {f['family']}: " + ", ".join(
                f"{m} ({f['last_commits'][m] or ('last commit not found' if m in unknown else 'not committed')})"
                for m in f["members"]))
            if unknown:
                out.append(f"      last commit not found for {len(unknown)} of them: "
                           + "; ".join(dict.fromkeys(unknown.values())))
            out.append(f"      looks newest: {f['newest']} ({f['decided_by']})" if f["newest"] else
                       f"      looks newest: cannot be told - {f['decided_by']}")
    return out


def _holds_spec_file(folder: Path, root: Path, known: set[str]) -> bool:
    """Is there a .md or .rst file in `folder`, at any depth, that is not in `known` (paths relative to
    `root`)? Symbolic links are not followed."""
    for dirpath, _, filenames in os.walk(folder):
        for f in filenames:
            if PurePosixPath(f).suffix.lower() in SPEC_SUFFIXES and \
                    (Path(dirpath) / f).relative_to(root).as_posix() not in known:
                return True
    return False


def _named_folder_docs(root: Path, rel: str, ignore, also_named=()) -> tuple[list[str], list[str], list[str]]:
    """(every .md and .rst file on disk in the folder `rel` of `root` and below it, as paths relative
    to `root` under the folder's own name - a folder named through a symbolic link keeps the link's
    name; warnings; the warnings about spec files that were NOT used). The folder was named, so
    nothing in it is judged and nothing is dropped without a word:
    - every file in it that git tracks is used, wherever it is;
    - folders on the ignore list below it (node_modules, build, .venv, ...) are not searched for other
      files, and each one that holds such a file is named in a warning - unless it is itself one of
      `also_named` (real paths the user named too, so its files are used from there);
    - a symbolic link to a file inside the project is used under its own name, once (a link and the
      file it leads to are one document); a link to a folder is not followed - its files are used
      when the folder it leads to is in this one or is named too, and it is named in a warning
      otherwise - and so is a link that leads out of the project or nowhere;
    - a folder or file that cannot be read is named in a warning, and so is a file named as a secrets
      file or a link to one (_secret_named), which is never used;
    - in a git project, files git does not list (it ignores them, or they belong to another
      repository) are used too, with a warning: where they are not present - a fresh clone, CI - the
      map's entries for them are problems. A project folder that git lists nothing of at all (a
      repository it sits in ignores it) is treated as outside git. When git cannot list the project,
      every file on disk is used except in skipped folders, and a warning quotes git."""
    base = root if rel == "." else root / rel
    base_real = base.resolve()
    real_rel = base_real.relative_to(root).as_posix() if base_real != root else "."
    named_real = {Path(x).resolve() for x in also_named}
    ign = set(ignore)
    notes: list[str] = []
    try:
        tracked = set(_git_list(root, []))
        listed = tracked | set(_git_list(root, ["-o", "--exclude-standard"]))
        if not listed:                                      # an enclosing repository ignores this project
            tracked, listed = set(), None
    except LookupError:
        tracked, listed = set(), None                       # not a git project
    except FileNotFoundError:
        tracked, listed = set(), None                       # no git at all
        if _in_git_worktree(root):
            notes.append(f"{GIT_MISSING}, so which files in {_readable(rel)} git tracks or ignores is not known: "
                         f"every .md and .rst file on disk there was used, except in skipped folders.")
    except _subprocess.TimeoutExpired:
        tracked, listed = set(), None
        notes.append(f"git took more than 60 s to list this project's files, so which files in {_readable(rel)} "
                     f"git tracks or ignores is not known: every .md and .rst file on disk there was used, except in "
                     f"skipped folders (a file git tracks in one of those could not be found).")
    except GitListError as e:
        tracked, listed = set(), None
        notes.append(f"git could not list this project's files, so which files in {_readable(rel)} git tracks or "
                     f"ignores is not known: every .md and .rst file on disk there was used, except in skipped "
                     f"folders (a file git tracks in one of those could not be found). git said:\n{e.said}")

    def as_named(real: str) -> str:                         # a real path under the folder, under its own name
        return rel if real == real_rel else (real if real_rel == rel else
                                             (rel + real[len(real_rel):] if real_rel != "." else f"{rel}/{real}"))
    inside = {as_named(f) for f in tracked if (real_rel == "." or f.startswith(real_rel + "/"))
              and PurePosixPath(f).suffix.lower() in SPEC_SUFFIXES}
    files, skipped, out, nowhere, unreadable, secret = [], [], [], [], [], []

    def usable(f: Path) -> bool:
        name = f.relative_to(root).as_posix()
        try:
            if f.is_symlink():
                try:
                    target = f.resolve(strict=True)
                except (OSError, RuntimeError):             # dangling, or a loop
                    nowhere.append(name)
                    return False
                if not (target.is_file() and target.is_relative_to(root)):
                    out.append(name)
                    return False
            if not f.is_file():
                return False
            if _secret_named(f, f.resolve()):               # `.env.md`, or a link to a `.env`: never sent
                secret.append(name)
                return False
            if not os.access(f, os.R_OK):
                unreadable.append(name)
                return False
            return True
        except OSError:
            unreadable.append(name)
            return False
    for dirpath, dirnames, filenames in os.walk(base, onerror=lambda e: unreadable.append(
            Path(e.filename).relative_to(root).as_posix() + "/")):
        here = Path(dirpath)
        keep = []
        for dn in sorted(dirnames):
            d = here / dn
            if d.is_symlink():
                try:
                    target = d.resolve(strict=True)
                except (OSError, RuntimeError):
                    nowhere.append(d.relative_to(root).as_posix() + "/")
                    continue
                covered = target.is_relative_to(base_real) or any(target.is_relative_to(t) for t in named_real)
                if not covered and _holds_spec_file(d, root, set()):
                    out.append(d.relative_to(root).as_posix() + "/")
            elif dn in ign:
                if dn != ".git" and d.resolve() not in named_real and _holds_spec_file(d.resolve(), root, tracked):
                    skipped.append(d.relative_to(root).as_posix() + "/")
            else:
                keep.append(dn)
        dirnames[:] = keep
        for fn in filenames:
            f = here / fn
            if f.suffix.lower() in SPEC_SUFFIXES and usable(f):
                files.append(f.relative_to(root).as_posix())
    files += [f for f in sorted(inside - set(files)) if usable(root / f)]      # tracked, in a skipped folder
    by_real: dict[Path, str] = {}                           # the file itself before a link to it
    for f in sorted(files, key=lambda f: ((root / f).is_symlink(), f)):
        by_real.setdefault((root / f).resolve(), f)
    files = sorted(by_real.values())
    where = _readable(rel)
    dropped = []
    if skipped:
        dropped.append(f"{len(skipped)} folder(s) in {where} hold .md or .rst files"
                       + (" git does not track" if listed is not None else "")
                       + f" and were not searched, because folders with these names are skipped (the ignore list): "
                       + ", ".join(_readable(x) for x in skipped) + ". Name such a folder itself to use its files.")
    if out:
        dropped.append(f"not used - symbolic links in {where} that lead out of the project or to a folder: "
                       f"{', '.join(_readable(x) for x in sorted(set(out)))}. Name the file or folder they lead to if "
                       f"it is part of the spec.")
    if nowhere:
        dropped.append(f"not used - symbolic links in {where} that lead nowhere (the file is missing, or the links "
                       f"form a loop): {', '.join(_readable(x) for x in sorted(set(nowhere)))}.")
    if unreadable:
        dropped.append(f"not used - {len(set(unreadable))} file(s) or folder(s) in {where} cannot be read (no "
                       f"permission): {', '.join(_readable(x) for x in sorted(set(unreadable)))}.")
    if secret:
        dropped.append(f"not used - {len(set(secret))} file(s) in {where} named as a secrets file, or a link to "
                       f"one, never sent: {', '.join(_readable(x) for x in sorted(set(secret)))}.")
    if listed is not None and (unlisted := [f for f in files
                                            if (root / f).resolve().relative_to(root).as_posix() not in listed]):
        notes.append(f"git does not list {len(unlisted)} of the files in {where} - it ignores them, or they belong to "
                     f"another repository: {', '.join(_readable(f) for f in unlisted)}. They were used, because the "
                     f"folder was named; where they are not present (a fresh clone, CI), every check with this map "
                     f"reports their entries as a problem: commit them, or leave them out of the map.")
    return files, notes + dropped, dropped


def expand_docs(root: Path, docs: list[str], ignore, dropped: list | None = None,
                also_named=()) -> tuple[list[Path], list[str]]:
    """The spec files to draft from or pair: exactly what the user named. A FILE is used as it is,
    under the name it was given (a symbolic link to a file inside the project too). A FOLDER gives
    every .md and .rst file on disk in it and below it - see _named_folder_docs for the few things
    that are not followed, each named in a warning. Nothing named is second-guessed: which spec is
    current is the user's call, so no file is refused, left out or flagged for its name, its date or
    what its top says - except a file named as a secrets file is (_secret_named: `.env`, `.env.md`, a
    link to one), since its text would be sent. Otherwise a path is refused only when it cannot be
    used: missing, outside the project (a link that leads out included), a folder with no .md or .rst
    file, or a named file whose name is not valid UTF-8 (a map cannot record it; in a folder such a
    file is left out with a warning), or cannot be read. An empty name names nothing and is refused.
    `dropped`, when given, collects the warnings about spec files in a named folder that were NOT
    used; `also_named` are other paths the user named (a skipped folder or a folder link that is one
    of them is not warned about)."""
    root = Path(root).resolve()
    files: list[Path] = []
    warnings: list[str] = []
    others = [Path(x) if Path(x).is_absolute() else root / x for x in [*docs, *also_named] if str(x).strip()]
    for d in docs:
        if not str(d).strip():
            raise Stop("an empty path names no spec - name a spec file or folder, or name nothing to list the "
                       "files that look like specs")
        p = Path(d).expanduser()
        p = p if p.is_absolute() else root / p
        kind = _probe(p)
        if kind == "unreadable":
            raise Stop(f"{_readable(d)} cannot be read (no permission)")
        if kind == "missing":
            raise Stop(f"spec not found in the project: {_readable(d)}")
        real = p.resolve()
        if not real.is_relative_to(root):
            raise Stop(f"spec not found in the project: {_readable(d)} - it is outside the project ({root}), refused")
        named = _named(root, p)                                     # a link keeps its own name
        if not real.is_dir():
            if not named.is_relative_to(root):
                raise Stop(f"spec not found in the project: {_readable(d)} - it is outside the project ({root}), "
                           f"refused")
            rel = named.relative_to(root).as_posix()
            if _secret_named(named, real):
                raise Stop(f"{_readable(d)} looks like a secrets file - refused, never sent")
            if not _utf8(rel):
                raise Stop(f"the name of {_readable(rel)} is not valid UTF-8, so a map cannot record it - rename it, "
                           f"then name it again")
            if not os.access(real, os.R_OK):
                raise Stop(f"{_readable(d)} cannot be read (no permission)")
            files.append(named)
            continue
        if not named.is_relative_to(root):
            raise Stop(f"spec not found in the project: {_readable(d)} - it is outside the project ({root}), refused")
        rel = named.relative_to(root).as_posix() or "."
        found, notes, lost = _named_folder_docs(root, rel, ignore, also_named=others)
        warnings += notes
        unusable = _not_utf8_warning([f for f in found if not _utf8(f)], f"in {_readable(d)}")
        if dropped is not None:
            dropped += lost + ([unusable] if unusable else [])
        found = [f for f in found if _utf8(f)]
        if not found:
            raise Stop(f"nothing was used: {unusable}" if unusable else
                       f"no .md or .rst files in {_readable(d)}" + (" - " + " ".join(notes) if notes else ""))
        if unusable:
            warnings.append(unusable)
        files += [root / f for f in found]
    seen: dict[Path, Path] = {}                                     # one file named twice, or by a link: once
    for f in files:
        seen.setdefault(f.resolve(), f)
    return list(seen.values()), list(dict.fromkeys(warnings))


def _entry_line_spans(text: str) -> list[tuple[int, int] | None]:
    """Where each map entry's "line" value sits in the map file's text: (start, end), or None for an
    entry without one. The entries are the top-level list, or the top-level object's "entries".
    The text must be valid JSON already (load_map checked it)."""
    ws = re.compile(r"[ \t\n\r]*")
    scalar = re.compile(r"-?(?:\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|Infinity)|true|false|null|NaN")

    def skip(i: int) -> int:
        return ws.match(text, i).end()

    def value(i: int):
        i = skip(i)
        if text[i] in "{[":
            close, node = ("}", {}) if text[i] == "{" else ("]", [])
            i = skip(i + 1)
            while text[i] != close:
                if close == "}":
                    key, i = json.decoder.scanstring(text, i + 1)
                    i = skip(skip(i) + 1)                   # past the colon
                start = skip(i)
                child, end = value(start)
                if close == "}":
                    node[key] = (start, end, child)
                else:
                    node.append((start, end, child))
                i = skip(end)
                if text[i] == ",":
                    i = skip(i + 1)
            return node, i + 1
        if text[i] == '"':
            return None, json.decoder.scanstring(text, i + 1)[1]
        return None, scalar.match(text, i).end()

    top, _ = value(0)
    entries = top if isinstance(top, list) else (top.get("entries", (0, 0, None))[2] if isinstance(top, dict) else None)
    out = []
    for _, _, node in entries if isinstance(entries, list) else []:
        hit = node.get("line") if isinstance(node, dict) else None
        out.append((hit[0], hit[1]) if hit else None)
    return out


def update_map_lines(path: Path, src: Path | None = None) -> tuple[int, list[str]]:
    """Store the current line of every entry whose sentence has moved in the spec. Only the digits
    of those "line" values change; every other byte of the file stays as it was. The file is
    replaced atomically: a crash leaves the old map or the new one, never half of each. Returns
    (entries changed, notes)."""
    entries = load_map(path)                                # first: it says so plainly when the file is not a map
    raw = path.read_bytes()
    bom = codecs.BOM_UTF8 if raw.startswith(codecs.BOM_UTF8) else b""   # kept as it was, like every other byte
    text = raw[len(bom):].decode("utf-8")
    spans = _entry_line_spans(text)
    bases = list({b.resolve(): b for b in [Path.cwd(), src or Path.cwd(), path.parent]}.values())
    indexes: dict[str, tuple] = {}
    edits, notes = [], []                                   # (entry index, span of its line, new line)
    for i, e in enumerate(entries):
        if not isinstance(e, dict) or not isinstance(e.get("spec"), str) or not e["spec"] \
                or not isinstance(e.get("spec_text"), str) or not e["spec_text"]:
            continue
        spec_file = next((b / e["spec"] for b in bases if (b / e["spec"]).is_file()), None)
        if spec_file is None:
            notes.append(f"map entry {i + 1}: its spec file {e['spec']!r} was not found, so its line was left as it is")
            continue
        if str(spec_file) not in indexes:
            indexes[str(spec_file)] = _spec_index(spec_file)
        line = e.get("line", 0)
        hit = _find_snapshot(indexes[str(spec_file)], _snap(e["spec_text"]), line if isinstance(line, int) else 0)
        if hit is None:
            notes.append(f"map entry {i + 1} ({e['spec']}): its spec_text is no longer in the spec, so its line was "
                         f"left as it is - the spec changed; review the entry")
            continue
        if hit == line:
            continue
        span = spans[i] if i < len(spans) else None
        if span is None:
            notes.append(f"map entry {i + 1} ({e['spec']}) has no \"line\" field, so it was left as it is; its "
                         f"sentence is at line {hit}")
            continue
        edits.append((i, span, hit))
    if not edits:
        return 0, notes
    new = text
    for _, (a, b), hit in sorted(edits, key=lambda x: x[1][0], reverse=True):
        new = new[:a] + str(hit) + new[b:]
    expected = json.loads(json.dumps(entries))              # prove that nothing but those lines changed
    for i, _, hit in edits:
        expected[i]["line"] = hit
    after = json.loads(new)
    if (after.get("entries") if isinstance(after, dict) else after) != expected:
        raise Stop(f"could not update the lines in {path} without changing anything else - nothing was written.")
    target = path.resolve()
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(bom + new.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, target.stat().st_mode & 0o7777)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return len(edits), notes


# ───────────────────────────────────────────────────────────────── 3. ask Jev

def canonical(state: dict) -> dict:
    """Fixed key order, always. Reordering keys flips ~12.5% of decisions."""
    return {k: state[k] for k in sorted(state)}


def build_questions() -> dict:
    """One plain question per judgement. Never phrased as steps.

    The extra questions cost ~57 tokens and ~5ms each, so we ask them even
    though we only read them when the verdict is `drifted`.
    """
    q = {
        "verdict": {
            "type": "choice",
            "instructions": (
                "The documentation sentence is in `claim`. The current code is in `code`, and "
                "any arithmetic in it has already been worked out in `computed_values`. "
                "Is the sentence still an accurate description of that code?"
            ),
            "criteria": {
                "accurate": "The sentence correctly describes what the code does now.",
                "drifted": "The code has changed so the sentence is now wrong or misleading.",
                "unrelated": "The sentence is not describing this piece of code at all.",
                "not_enough_information": (
                    "The code shown does not contain enough to judge the sentence either way."
                ),
            },
        },
        # speculative — only read when verdict == drifted
        "severity": {
            "type": "score",
            "instructions": "If a reader followed `claim` but the code behaves as in `code`, how badly would they be misled?",
            "criteria": [
                "Not at all - the difference is cosmetic.",
                "Mildly - they would be briefly confused.",
                "Seriously - they would write code that fails.",
                "Critically - they would make an unsafe or data-losing choice.",
            ],
        },
        "value_mismatch": {
            "type": "noul",
            "instructions": "Does `claim` state a specific value, default, limit or name that differs from the one in `code`?",
            "criteria": {
                "true": "A concrete value in the sentence contradicts the code.",
                "false": "No concrete value conflicts, or the sentence states no specific value.",
            },
        },
    }
    return q


def _a_number(x) -> bool:
    """A number a gate can compare and round: never a bool, None, a string, NaN or infinity."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _input_tokens(reply) -> int:
    """The input tokens a reply says it used; 0 when its usage cannot be read (null, not an object)."""
    usage = reply.get("usage") if isinstance(reply, dict) else None
    n = usage.get("input_tokens") if isinstance(usage, dict) else None
    return int(n) if _a_number(n) else 0


def unreadable_answer(answers, questions: dict) -> str | None:
    """Why one reply's answers cannot be read, or None when they can. Checked once, where every tool
    gets its answers (ask, and a replay from the cache): each question asked has an answer; a choice
    is one of the options offered, with a confidence and probabilities that are numbers; a score or a
    noul is a number. The gates read these parts, and a part they cannot read made a pass of a null
    choice, or crashed a run on a null confidence - so such an answer is an API error for its item."""
    if not isinstance(answers, dict):
        return "no answers"
    for q, spec in questions.items():
        a, kind = answers.get(q), spec.get("type")
        if not isinstance(a, dict):
            return f"no answer to {q}"
        if kind == "choice":
            if not isinstance(a.get("choice"), str) or (spec.get("criteria") and a["choice"] not in spec["criteria"]):
                return f"{q}: the choice {a.get('choice')!r:.40} is not one of those offered"
            if not _a_number(a.get("confidence")):
                return f"{q}: the confidence {a.get('confidence')!r:.40} is not a number"
            probs = a.get("probabilities", {})
            if not isinstance(probs, dict) or not all(_a_number(p) for p in probs.values()):
                return f"{q}: the probabilities are not numbers"
        elif kind in ("score", "noul") and not _a_number(a.get(kind)):
            return f"{q}: the {kind} {a.get(kind)!r:.40} is not a number"
    return None


def ask(state: dict, questions: dict, key: str, timeout: int = 60, retries: int = 3,
        cancelled: Callable[[], bool] | None = None) -> dict:
    body = json.dumps({"state": canonical(state), "model": MODEL, "questions": questions}).encode()
    req = urllib.request.Request(
        API, data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    delay = 1.0

    def pause(seconds: float) -> None:
        """Wait before a retry: at most 30 s, and not at all once the check is cancelled."""
        end = time.monotonic() + min(seconds, 30.0)
        while time.monotonic() < end and not (cancelled and cancelled()):
            time.sleep(0.05)

    for attempt in range(retries + 1):
        if attempt and cancelled and cancelled():
            return {"_error": "cancelled before it was sent again"}
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                reply = r.read()
                out = json.loads(reply)
                # A reply holds one answer per question asked. One that does not is an API error for
                # this item - never an answer, never cached, and never a crash of the whole run.
                answers = out.get("answers") if isinstance(out, dict) else None
                if not isinstance(answers, dict):
                    return {"_error": f"the reply held no answers: {reply.decode('utf-8', 'replace')[:160]}"}
                if missing := [q for q in questions if not isinstance(answers.get(q), dict)]:
                    return {"_error": f"the reply held no answer to {', '.join(missing)}"}
                if why := unreadable_answer(answers, questions):
                    return {"_error": f"the reply could not be read ({why})"}
                out["_upstream_ms"] = r.headers.get("x-envoy-upstream-service-time")
                out["_request_id"] = r.headers.get("x-typesafe-request-id")
                return out
        except urllib.error.HTTPError as e:
            try:
                raw = e.read().decode("utf-8", errors="replace")[:400]
            except Exception:  # noqa: BLE001 - the status code says what happened; the body only adds detail
                raw = ""
            if e.code == 402:
                raise VendorStop("TypeSafe's credits are used up (HTTP 402). There is no low-balance warning. "
                           "Top up and switch on auto-reload: https://console.typesafe.ai/settings/billing")
            if e.code in (401, 403):
                raise Stop(f"TypeSafe rejected the API key (HTTP {e.code}). Check TYPESAFE_API_KEY. {raw[:160]}")
            if e.code in (429, 529) and attempt < retries:
                try:
                    wait = float(e.headers.get("retry-after") or delay)
                except ValueError:                   # an HTTP date is allowed too
                    wait = delay
                pause(wait); delay *= 2; continue
            if 400 <= e.code < 500:
                return {"_error": f"HTTP {e.code}: {raw}"}   # never retry a 4xx
            if attempt < retries:
                pause(delay); delay *= 2; continue
            return {"_error": f"HTTP {e.code}: {raw}"}
        except Exception as e:  # noqa: BLE001
            if attempt < retries:
                pause(delay); delay *= 2; continue
            return {"_error": f"{type(e).__name__}: {e}"}
    return {"_error": "exhausted"}


# ─────────────────────────────────────────────────────── 3b. do not ask twice for nothing

CACHE_FILE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "jevmcp" / "verdicts.json"
CACHE_MAX = 20_000                 # entries; the oldest are dropped when it grows past this
LAST_RUN_REPLAYED = 0              # answers the last check took from the cache instead of the API


def presented(questions: dict, n: int) -> dict:
    """The questions as the n-th answer for an item sees them (n = 0 is the first ask).

    Jev leans toward the option listed first, and every pass-type family lists its passing option first, so
    re-asking the IDENTICAL request let a pure position bias agree with itself into a confident pass. A
    re-ask (n >= 1) therefore shows each choice question's options in another order. Answers name the
    option by its text (choice, probabilities), so nothing is mapped back. A score's criteria are an
    ordered scale and a noul's answer is one number: neither is reordered. The built questions are never
    mutated; the scheme is named by REASK_ORDER, which every cache key carries."""
    if n == 0:
        return questions
    # Rotate by n: answer 1 moves the first (passing) option to the end, and answers 1 and 2 differ from each
    # other and from answer 0, so no two of the default three answers see the same order.
    shown = {}
    for name, spec in questions.items():
        opts = list(spec.get("criteria") or {}) if spec.get("type") == "choice" else []
        if len(opts) < 2 or not isinstance(spec["criteria"], dict):
            shown[name] = spec
            continue
        k = n % len(opts)
        shown[name] = {**spec, "criteria": {o: spec["criteria"][o] for o in opts[k:] + opts[:k]}}
    return shown


def _cache_key(state: dict, questions: dict) -> str:
    """A verdict is a pure function of what was asked. The key is a hash of exactly that, so
    NO code and no claim text is ever written to the cache file - only a digest of them."""
    # sort_keys makes the key blind to option order, so the order scheme is named in it: answers kept by a
    # version that re-asked in the same order (1.10.0 and before) are never replayed as re-ordered ones.
    blob = json.dumps({"state": canonical(state), "model": MODEL, "questions": questions,
                       "reask_order": REASK_ORDER}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()


def load_cache(path: Path | None = None) -> dict[str, list]:
    """Answers kept from earlier runs, as {key: [answer, ...]}. A list, not one answer: the
    agreement gate needs several INDEPENDENT answers, and replaying one answer three times
    would make unanimity meaningless."""
    try:
        data = json.loads((path or CACHE_FILE).read_text(encoding="utf-8"))
        return data.get("answers", {}) if isinstance(data, dict) else {}
    except Exception:                                  # noqa: BLE001 - a bad cache is not an error
        return {}


def save_cache(answers: dict[str, list], path: Path | None = None,
               drop: set[str] | frozenset[str] = frozenset()) -> None:
    """Merge into what is on disk now: another run (a second session, a parallel CLI) may have saved
    since this one loaded, and writing only this run's copy would throw its answers away. The keys in
    `drop` are removed: answers that could not be read are asked for again, never replayed."""
    tmp = None
    try:
        path = path or CACHE_FILE          # read at call time: a default argument could not be patched
        merged = load_cache(path)
        merged.update(answers)
        for k in drop:
            merged.pop(k, None)
        if len(merged) > CACHE_MAX:
            merged = dict(list(merged.items())[-CACHE_MAX:])
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".verdicts-", suffix=".tmp")   # one per writer
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "model": MODEL, "answers": merged}, fh)
        os.replace(tmp, path)
        tmp = None
    except Exception:                                  # noqa: BLE001 - never fail a run over a cache
        pass
    finally:
        if tmp:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def map_health(results: list[dict], claims: list[Claim], syms: dict[str, Symbol] | None = None) -> dict:
    """What the run says about the MAP rather than the code.

    A "??" is not a fact about the project: it is an entry whose pairing cannot settle its
    sentence. On this tool's own documentation 38% of claims came back that way, and nothing
    in the output said so - the user had to notice. It is reported now, with the pairing the
    claim's own words suggest, because that is the cheapest fix available.
    """
    unver = [r for r in results if r.get("label") == "??"]
    # a claim is its line, sentence and pairing: one spec line often holds several claims
    own = {(c.doc, c.line, c.text, tuple(f"{s.file}:{s.line} {s.name}" for s in c.symbols)): c for c in claims}
    worst: dict[str, int] = {}
    fixes: list[dict] = []
    for r in unver:
        worst[r.get("symbol", "?")] = worst.get(r.get("symbol", "?"), 0) + 1
        c = own.get((r.get("doc"), r.get("line"), r.get("claim"), tuple(r.get("code_refs") or ())))
        entry = {"doc": r.get("doc"), "line": r.get("line"), "claim": r.get("claim"),
                 "paired_with": r.get("code_refs", []), "why": r.get("why", "")}
        if c is not None:
            entry["reasons"] = preflight(c)
            if syms:
                named, _why = _mentions(c.text, syms)
                have = {s.name for s in c.symbols}
                better = [f"{s.file}:{s.name}" for s in named if s.name not in have]
                if better:
                    entry["try_pairing_with"] = better[:4]
        fixes.append(entry)
    return {"checked": len(results), "unverifiable": len(unver),
            "unverifiable_pct": round(100.0 * len(unver) / len(results), 1) if results else 0.0,
            "most_often_paired_with": sorted(worst.items(), key=lambda kv: -kv[1])[:5],
            "entries_to_fix": fixes}


def next_step_for_drift(r: dict) -> str:
    """What a human or an agent has to do about one DRIFT.

    Jev answers questions; it does not write prose, so it cannot produce the corrected
    sentence. It can say exactly what the decision is, which is the part that is easy to get
    wrong: which side is being changed, and against what evidence.
    """
    return (f"Read {r['doc']}:{r['line']} against {', '.join(r.get('code_refs', [])) or 'the paired code'}, "
            f"and the code around it. Then decide ONE of: (a) the code is wrong - fix it; "
            f"(b) the sentence is stale - rewrite it to describe what the code does now, and update the "
            f"map entry's text and spec_text; (c) neither - the pairing is wrong, so repoint `code`. "
            f"`git log -p`/`git blame` on the paired code usually shows which.")


def ask_again(answer_n: Callable[[int, int], dict], ks: list[int], samples: int, jobs: int,
              cancelled: Callable[[], bool] | None = None) -> tuple[list[list[dict]], list[Stop]]:
    """Answers 2 to `samples` of each item k in `ks` (answer_n(k, n) gives its n-th answer), `jobs`
    items at a time: the re-ask pass of check_claims and jevkit.screen.

    An item is decided by agreement only when ALL its answers came back, so its asking ends at its
    first failure (an API error, a reply without answers): one more answer would be paid for and
    never used. Once the check is cancelled, or a Stop is raised (a rejected key; VendorStop:
    credits used up), nothing more is sent: the item that raised it and every item cut short end
    with an entry marked "_halted", and the Stops are returned as the second value."""
    halted: list[Stop] = []

    def again(k: int) -> list[dict]:
        got: list[dict] = []
        for n in range(1, samples):
            if halted:
                got.append({"_error": "not asked: re-asking stopped early", "_halted": True})
                break
            if cancelled and cancelled():
                got.append({"_error": "cancelled before it was sent", "_halted": True})
                break
            try:
                m = answer_n(k, n)
            except Stop as e:
                halted.append(e)
                got.append({"_error": f"re-asking stopped early: {e}", "_halted": True})
                break
            if "_error" not in m and not isinstance(m.get("answers"), dict):
                m = {**m, "_error": "the reply held no answers"}
            got.append(m)
            if "_error" in m:
                break
        return got

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        more = list(pool.map(again, ks))
    return more, halted


def reask_failures(more: list[list[dict]], halted: list[Stop]) -> tuple[list[str], list[str]]:
    """What a re-ask pass that was cut short adds to the run: (vendor failures, problems). A Stop is
    a problem (exit 2), VendorStop and a cancellation are vendor failures (exit 3); either way the
    run is not complete. An item whose own request failed is reported by the caller, by name."""
    cut = sum(1 for extra in more if extra and extra[-1].get("_halted"))
    if halted:
        line = f"re-asking stopped early - {cut} item(s) keep their first answer's label: {halted[0]}"
        return ([line], []) if isinstance(halted[0], VendorStop) else ([], [line])
    if cut:
        return [f"re-asking was cancelled - {cut} item(s) keep their first answer's label"], []
    return [], []


def reask_note(error: str) -> str:
    """The note on an item whose re-asking failed: it keeps its first answer's label and why."""
    return f"not decided by agreement: asking again failed ({error[:120]}), so the label is the first answer's"


def asked_alike(keys: list[str]) -> list[int]:
    """For each item, the first item whose request is exactly the same (the same cache key): itself, or
    an earlier one. Only that first item is asked, and the others share its answers - asked separately,
    two such items would put their answers in one cached list, and one of them could then be decided by
    agreement on its own answer counted twice. Used by check_claims and jevkit.screen."""
    first: dict[str, int] = {}
    return [first.setdefault(key, k) for k, key in enumerate(keys)]


def shared_reply(reply: dict) -> dict:
    """The reply of the item asked for this one (asked_alike): the same answer, which was paid for once."""
    return {**reply, "usage": {"input_tokens": 0}}


def share_answers(alike: list[int], ks: list[int], ask_each: Callable[[list[int]], list]) -> list:
    """ask_each(the distinct items among `ks`), then each item of `ks` in order with what its first alike
    item got back - as a shared_reply, or a list of them, for any other item."""
    own = list(dict.fromkeys(alike[k] for k in ks))
    got = dict(zip(own, ask_each(own)))

    def share(v):
        return [shared_reply(m) for m in v] if isinstance(v, list) else shared_reply(v)
    return [got[k] if alike[k] == k else share(got[alike[k]]) for k in ks]


def check_claims(claims: list[Claim], key: str, jobs: int = 4, show: Callable[[str], None] = print,
                 on_answer: Callable[[int, int], None] | None = None,
                 cancelled: Callable[[], bool] | None = None,
                 samples: int = SAMPLES, agree_floor: float = AGREE_FLOOR, use_cache: bool = True
                 ) -> tuple[list[dict], int, list[str], list[str]]:
    """Ask Jev about every claim, `jobs` at a time, and label each answer. Returns the results
    in claim order, the input tokens used, and what kept claims from being checked: problems
    (exit 2 - fix your setup, e.g. a rejected key) and vendor failures (exit 3 - TypeSafe
    could not be used). Shared by the CLI and jevmcp_server.py, so both judge identically.

    `on_answer(done, total)` is called as each answer arrives (from worker threads);
    once `cancelled()` returns true, no further claims are sent, and after a rejected key or
    credits running out no new request starts (those already in flight finish), and every answer that
    came back counts, whatever its claim's place in the order.

    Every claim is asked once (claims asked exactly alike share one request: asked_alike). A claim the single-answer gate does NOT settle is then asked
    `samples - 1` more times, and is decided only if every answer agrees and none is below
    `agree_floor`. Claims the first answer already settled are never asked again, so the extra
    cost falls only on the uncertain middle. `samples=1` restores the single-answer behaviour
    exactly. When asking again fails for a claim, it keeps its first answer's label and why,
    gets a `note` saying so, and the failure is a vendor failure (see ask_again): never a pass.
    An answer that cannot be read (a part missing or of the wrong type, a choice that was not offered:
    unreadable_answer) is such a failure too, in either pass - never a crash of the run or a pass -
    and it is never kept in the cache or replayed from it, so it is asked again."""
    problems: list[str] = []
    vendor: list[str] = []
    results: list[dict] = []
    tokens = 0
    states = [build_state(c) for c in claims]
    import threading
    done_lock, done = threading.Lock(), [0]
    questions = build_questions()
    store = load_cache() if use_cache else {}
    keys = [_cache_key(s, questions) for s in states]
    alike = asked_alike(keys)                 # a claim asked exactly as an earlier one shares its answers
    sharing = {k: 0 for k in alike}
    for k in alike:
        sharing[k] += 1
    cache_lock, replayed = threading.Lock(), [0]
    unreadable: set[str] = set()              # cache keys of answers that could not be read: never kept

    def answer_n(k: int, n: int) -> dict:
        """The n-th independent answer for claim k: replayed from the cache when we already
        have that many, otherwise asked and remembered. Answers are kept as a LIST per claim,
        because the agreement gate needs independent answers - handing it one answer three
        times would make unanimity mean nothing. A kept answer that cannot be read (an earlier version
        kept it) is dropped with the ones after it, and asked for again."""
        with cache_lock:
            have = store.get(keys[k], [])
            if n < len(have):
                if unreadable_answer(have[n], questions) is None:
                    replayed[0] += 1
                    return {"answers": have[n], "usage": {"input_tokens": 0}, "_cached": True}
                store[keys[k]] = have[:n]
        got = ask(states[k], presented(questions, n), key, cancelled=cancelled)
        if use_cache and "answers" in got:
            with cache_lock:
                store.setdefault(keys[k], []).append(got["answers"])
        return got

    stopped = threading.Event()               # a rejected key or credits used up: send nothing more

    def one(k: int):
        if cancelled and cancelled():
            return {"_error": "cancelled before it was sent"}
        if stopped.is_set():
            return {"_error": "not sent: the run stopped early", "_halted": True}
        try:
            return answer_n(k, 0)
        except Stop as e:                      # reported below, after every answer that came back
            stopped.set()
            return {"_stop": e}
        finally:
            if on_answer:
                with done_lock:
                    done[0] += sharing[k]      # the claims that share this answer
                    n = done[0]
                on_answer(n, len(claims))

    from concurrent.futures import ThreadPoolExecutor

    def ask_each(ks: list[int]) -> list[dict]:
        with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            return list(pool.map(one, ks))
    answers = share_answers(alike, list(range(len(claims))), ask_each)
    # A stop (a rejected key, credits used up) sends nothing more, but every answer that came back
    # before it counts, whatever its claim's place in the order: it is labelled and paid for.
    stop: Stop | None = None
    for i, (c, state, ans) in enumerate(zip(claims, states, answers), 1):
        if "_stop" in ans:
            stop = stop or ans["_stop"]
            continue
        if ans.get("_halted"):                 # not sent after a Stop, which is reported below
            continue
        error = ans.get("_error") or (None if isinstance(ans.get("answers"), dict) else "the reply held no answers")
        a = ans.get("answers")
        if error is None:
            try:
                action, conf, why = classify(a)
                row = {
                    "label": {"act": "DRIFT", "review": "review", "unverifiable": "??", "clean": "ok"}[action],
                    "action": action, "confidence": round(conf, 3), "why": why,
                    "doc": c.doc, "line": c.line, "claim": c.text,
                    "code_file": c.symbol.file, "code_line": c.symbol.line, "symbol": c.symbol.name,
                    "code_refs": [f"{s.file}:{s.line} {s.name}" for s in c.symbols],
                    "verdict": a["verdict"]["choice"],
                    "probabilities": a["verdict"]["probabilities"],
                    "severity": round(a["severity"]["score"], 2),
                    "severity_legend": a["severity"]["legend"],
                    "value_mismatch": a["value_mismatch"]["noul"],
                    "code_sent": state["code"] + (f"\n\n[computed_values]\n{state['computed_values']}"
                                                  if "computed_values" in state else ""),
                    "request_id": ans.get("_request_id"),
                    "upstream_ms": ans.get("_upstream_ms"),
                    "samples": 1,
                    "_k": i - 1, "_a": a,
                }
            except (KeyError, TypeError, AttributeError, ValueError) as e:   # an answer missing a part
                error = f"the reply could not be read ({type(e).__name__}: {e})"
                unreadable.add(keys[i - 1])
        tokens += _input_tokens(ans)
        if error is not None:
            vendor.append(f"{c.doc}:{c.line} was not checked - API error: {error[:120]}")
            show(f"  [{i}/{len(claims)}] ERROR  {c.doc}:{c.line}  {error[:80]}")
            continue
        results.append(row)
        flag = {"act": "DRIFT ", "review": "review", "unverifiable": "  ??  ", "clean": "  ok  "}[action]
        show(f"  [{i}/{len(claims)}] {flag} {conf:.2f}  {c.doc}:{c.line}  {c.text[:64]}")
    # Ask again about what one answer did not settle. Measured on the graded corpus: this
    # takes the share of claims decided without a human from 4.3% to 18.3%, with no real
    # drift passed as `ok` and no accurate claim called drifted (tools/score_eval.py).
    undecided = [r for r in results if r["action"] not in ("act", "clean")]
    if stop is not None:            # nothing is asked again: each claim it cut says so, and the line counts them
        cut = undecided if samples > 1 else []
        for r in cut:
            r["note"] = reask_note("not asked: the run stopped early")
        (vendor if isinstance(stop, VendorStop) else problems).append(
            "the run stopped early" + (f" - {len(cut)} item(s) keep their first answer's label" if cut else "")
            + f": {stop}")
    # one request that failed (an HTTP error, an unreadable reply) is that claim's: the others are still asked again
    if samples > 1 and undecided and not problems and stop is None and not (cancelled and cancelled()):
        show(f"  asking again about {len(undecided)} claim(s) one answer did not settle "
             f"({samples - 1} more each)")
        halted: list[Stop] = []

        def again(ks: list[int]) -> list[list[dict]]:
            more, stops = ask_again(answer_n, ks, samples, jobs, cancelled)
            halted.extend(stops)
            return more
        more = share_answers(alike, [r["_k"] for r in undecided], again)
        vendor_lines, stop_lines = reask_failures(more, halted)
        vendor += vendor_lines
        problems += stop_lines
        changed = 0
        for r, extra in zip(undecided, more):
            good = [m["answers"] for m in extra if "_error" not in m]
            tokens += sum(_input_tokens(m) for m in extra)
            if failed := next((m for m in extra if "_error" in m), None):
                r["note"] = reask_note(failed["_error"])
                if not failed.get("_halted"):
                    vendor.append(f"{r['doc']}:{r['line']} could not be asked again - API error: "
                                  f"{failed['_error'][:120]} (it keeps its first answer's label)")
                continue
            try:
                settled = classify_samples([r["_a"], *good], agree_floor)
            except (KeyError, TypeError, AttributeError, ValueError) as e:   # a wrong-typed part: confidence null
                error = f"the reply could not be read ({type(e).__name__}: {e})"
                r["note"] = reask_note(error)
                vendor.append(f"{r['doc']}:{r['line']} could not be asked again - API error: {error[:120]} "
                              f"(it keeps its first answer's label)")
                unreadable.add(keys[r["_k"]])
                continue
            r["samples"] = 1 + len(good)     # all came back and decided it; when one failed it stays 1
            if settled:
                action, conf, why = settled
                r["action"], r["confidence"], r["why"] = action, round(conf, 3), why
                r["label"] = {"act": "DRIFT", "review": "review",
                              "unverifiable": "??", "clean": "ok"}[action]
                changed += 1
        if changed:
            show(f"  {changed} settled by agreement across answers")
    for r in results:
        r.pop("_k", None); r.pop("_a", None)
    if use_cache:
        save_cache(store, drop=unreadable)
    globals()["LAST_RUN_REPLAYED"] = replayed[0]
    if replayed[0]:
        show(f"  {replayed[0]} answer(s) replayed from the cache - unchanged code is never asked about twice")
    return results, tokens, problems, vendor


# ──────────────────────────────────────────────────────────────── 4. the gate

def classify(ans: dict) -> tuple[str, float, str]:
    """act / review / unverifiable / clean — deterministic, given the answer.

    The rule that matters: **a low-confidence "accurate" is not a clean bill of
    health.** It is the model saying "probably fine, but I am not sure", and
    that is exactly as unsafe as a low-confidence "drifted". Gating only the
    drifted branch silently passes those through. On the demo set that single
    mistake hid a real drift the model had already half-spotted (accurate 0.74,
    drifted 0.24, confidence 0.66).
    """
    v = ans.get("verdict", {})
    choice = v.get("choice")
    conf = v.get("confidence", 0.0)
    probs = v.get("probabilities", {})
    drift_p = probs.get("drifted", 0.0)
    mismatch = ans.get("value_mismatch", {}).get("noul", 0.0)

    if choice == "not_enough_information":
        # Not a pass. The claim is simply not covered by this check - say so,
        # or you end up trusting a report that never looked.
        return "unverifiable", conf, "model abstained - the paired code does not settle this claim"

    if choice == "unrelated":
        return "unverifiable", conf, "sentence is not about the paired code - fix the pairing"

    if choice == "drifted":
        if conf >= ACT_ABOVE:
            return "act", conf, "drifted, confident"
        return "review", conf, f"drifted but confidence {conf:.2f} below {ACT_ABOVE}"

    # choice == "accurate"
    if conf < CLEAN_ABOVE:
        return "review", conf, (
            f"says accurate at {conf:.2f}, below the {CLEAN_ABOVE} needed to pass it unseen "
            f"(drifted carried {drift_p:.2f} of the probability)"
        )
    # Second opinion: a strong value mismatch outranks a confident "accurate".
    # Two questions OR'd together catch what either alone misses.
    if mismatch >= 0.70:
        return "review", conf, f"says accurate, but a stated value conflicts with the code ({mismatch:.2f})"
    return "clean", conf, "no drift"



def classify_samples(answers: list[dict], floor: float = AGREE_FLOOR) -> tuple[str, float, str] | None:
    """A verdict the model gave the SAME answer to every time, each time confidently.

    Measured on the 115-claim graded corpus (tools/score_eval.py, `--sweep`): the verdict
    itself moves between identical calls on 32% of claims, so agreement is real evidence
    rather than a formality. Unanimity alone decides 69% of claims but lets 5 real drifts
    through as `ok`; unanimity *plus* a floor of 0.85 on every sample decides 18.3% (against
    4.3% for a single answer) with zero false cleans and zero false alarms.

    Returns None when the samples do not settle it, and the caller keeps the single-answer
    label - so this can only ever move a claim OUT of `review`, never quietly into it.
    """
    if len(answers) < 2:
        return None
    votes = [a.get("verdict", {}).get("choice") for a in answers]
    confs = [a.get("verdict", {}).get("confidence", 0.0) for a in answers]
    if len(set(votes)) > 1 or min(confs, default=0.0) < floor:
        return None
    conf = sum(confs) / len(confs)
    if votes[0] == "drifted":
        return "act", conf, f"all {len(answers)} answers say drifted, none below {floor:.2f}"
    if votes[0] == "accurate":
        worst = max(a.get("value_mismatch", {}).get("noul", 0.0) for a in answers)
        if worst >= 0.70:
            return None                       # a value conflict still outranks agreement
        return "clean", conf, f"all {len(answers)} answers say accurate, none below {floor:.2f}"
    if set(votes) <= {"not_enough_information", "unrelated"}:
        return "unverifiable", conf, f"all {len(answers)} answers abstained - fix the pairing"
    return None


# A claim about what the code does NOT do. One excerpt rarely settles it: code that does
# not do X proves nothing, and the one place that does X reads as a refutation. Measured on
# this project's own PRIVACY.md, where "sends no telemetry" paired with the single function
# that makes a request came back DRIFT at 0.93 against correct code.
_NEGATIVE_UNIVERSAL = re.compile(r"\b(?:never|nothing|nobody|no one|none|no other|anyone but)\b", re.I)


def _relevant_slice(source: str, claim: str, budget: int) -> tuple[str, bool]:
    """As much of `source` as fits, preferring the lines the claim is actually about.

    Cutting at the first `budget` characters hands the model the top of a long function and
    calls it the whole thing - which is how 31 claims pointed at one big function came back
    "??" in this project's own audit. Keeping the lines that mention the claim's identifiers,
    with a little context, puts the relevant part inside the budget instead. A cut that would
    split a PEM private key first hides every such key (_hide_keys), so no part of one is sent; so does a cut
    that leaves a line of a key written as one in what redact() sends (see _key_line_sent).

    Returns the text and whether anything was left out.
    """
    out, cut, sent = _slice(source, claim, budget)
    # (as at the cap: see _head; a head cut made before the value it could not be made right before is kept)
    if cut and (_split_key(source, sent) and not (isinstance(sent, int) and sent < _value_cuts(source, budget)[0])
                or _key_line_sent(source, sent, out) or isinstance(sent, int) and _split_key(source, budget)):
        out, cut, _ = _slice(_hide_keys(source), claim, budget)
    return out, cut


def _key_line_sent(source: str, sent: int | set[int], out: str) -> bool:
    """Whether a line of a PEM private key written as one (see _written_key) is still in what redact() sends of
    `out`, a claim's share of `source` that holds the lines numbered in `sent`: lines skipped inside a key whose
    BEGIN line a secret-named variable's rule takes, so that redact()'s shape does not see the key. Never for code
    between marker strings, which is sent as it was."""
    if isinstance(sent, int):
        return False
    lines, shown = source.splitlines(), None
    for start, end, _, _ in _pem_spans(source):
        if (at := _written_at(source, start)) < 0:
            continue
        first, last = len((source[:at] + "x").splitlines()) - 1, len((source[:end] + "x").splitlines()) - 1
        for k in sorted(sent.intersection(range(first + 1, last + 1))):
            shown = redact(out) if shown is None else shown
            if (k == last or len(lines[k].strip()) >= 20) and lines[k].strip() in shown:
                return True
    return False


def _slice(source: str, claim: str, budget: int) -> tuple[str, bool, int | set[int]]:
    """_relevant_slice's cut, and what it sends: the number of leading characters, or the numbers of the lines."""
    if len(source) <= budget:
        return source, False, len(source)
    lines = source.splitlines()
    wanted = {m.group(1) or m.group(2) for m in IDENT.finditer(claim)} - {None}
    keep: set[int] = set()
    for i, line in enumerate(lines):
        if any(w in line for w in wanted):
            keep.update(range(max(0, i - 2), min(len(lines), i + 3)))
    if not keep:                                     # nothing to aim at: the head, honestly marked
        at = _value_cut(source, budget)
        return source[:at].rstrip() + "\n# ... cut here: the rest of this code was not sent", True, at
    out, last, used, sent = [], -1, 0, set()
    for i in sorted(keep):
        gap = (last < 0 and i > 0) or (last >= 0 and i > last + 1)
        piece = ("# ... lines skipped ...\n" if gap else "") + lines[i]
        if used + len(piece) + 1 > budget:
            out.append("# ... lines skipped ...")
            break
        out.append(piece); used += len(piece) + 1; last = i; sent.add(i)
    if 0 <= last < len(lines) - 1:
        out.append("# ... lines skipped ...")
    return "\n".join(out), True, sent


def preflight(c: Claim) -> list[str]:
    """Why this claim will probably come back "??", worked out locally and for free.

    A "??" costs a request and settles nothing on its own, and in this project's own audit 38% of
    claims came back that way. Every cause below is visible without asking anyone.
    """
    out = []
    # Neither kind is to be excluded: on this project's own documentation such claims held 18 of
    # the 28 real problems found - a ?? or review on one is read, not dropped.
    if _NEGATIVE_UNIVERSAL.search(c.text):
        out.append("says what the code does NOT do - one excerpt rarely settles that. Keep it (such claims "
                   "often hold real problems), and reword it to name the one place involved, or pair it with "
                   "the code that enforces it")
    if (c.text.rstrip().endswith(":") or c.text.rstrip().endswith("：") and _CJK_ANY.search(c.text)):
        out.append("ends in a colon - a lead-in; keep it, and pair it with the code that enforces what it "
                   "introduces - the items below it are checked on their own")
    total = sum(len(s.source) for s in dict.fromkeys(c.symbols))
    if total > MAX_CODE_CHARS:
        out.append(f"the paired code is {total:,} characters and only {MAX_CODE_CHARS:,} are sent - "
                   f"point at the part that enforces the sentence, not the whole thing")
    return out


def build_state(c: Claim) -> dict:
    """The exact `state` sent for one claim: the sentence, the paired code
    (comments already stripped, secrets redacted, capped), and any arithmetic
    the tool worked out so the model does not have to.

    When the code does not fit, the part the claim names is preferred over the first N
    characters, and the cut is marked so the model knows it is judging an excerpt."""
    parts, seen_src, budget, raws = [], set(), MAX_CODE_CHARS, []
    for s in c.symbols:
        if s.source in seen_src or budget <= 0:
            continue
        seen_src.add(s.source)
        raws.append(s.raws)
        shown = _shown(Path(s.file)) if os.path.isabs(s.file) else s.file     # never an absolute path
        head = f"# {shown}:{s.line}\n"
        body, _cut = _relevant_slice(s.source, c.text, max(0, budget - len(head)))
        block = head + body
        parts.append(block)
        budget -= len(block)
    # the last step: in each symbol's part, the key material of the files it was read from, as written (1.7.12)
    state = {"claim": c.text, "code": _scrub_parts(redact("\n\n".join(parts)), parts, raws)}
    resolved = [r for s in c.symbols for r in resolve_arithmetic(s.source, Path(s.file).suffix)]
    if resolved:
        state["computed_values"] = "\n".join(dict.fromkeys(resolved))
    return state


def _scrub_parts(text: str, parts: list[str], raws: list[dict]) -> str:
    """`text`, redact() of `parts` joined, with each part's key material hidden in that part alone: the material of
    the files its symbol was read from (see Symbol.raws), so one file's key never hides another file's code. Each part
    starts with its own `# file:line` head; when redaction took one away (a key across two parts), or a part's head
    stands in the text more than once (a part's code that holds it), all of `text` is read with the material of every
    part."""
    starts, at = [], 0
    for k, part in enumerate(parts):
        head = ("\n\n" if k else "") + part[:part.find("\n") + 1]
        if (i := text.find(head, at)) < 0 or not k and i or k and text.count(head) != 1:
            return scrub_key_material(text, _joined([material_of(r) for r in raws]))
        at = i + len(head)
        starts.append(at - len(head) + (2 if k else 0))
    ends = starts[1:] + [len(text)]
    return "".join(scrub_key_material(text[x:y], material_of(r)) for x, y, r in zip(starts, ends, raws))


def estimate_cost(claims: list[Claim], samples: int = 1) -> float:
    """From the real payload sizes: ~3.4 bytes per token plus the fixed 259-token
    charge per request, at $0.042 per million input tokens (output is free).

    With `samples > 1` this is the WORST case - every claim needing every re-ask. Claims the
    first answer settles are never asked again, so a real run costs less."""""
    total = 0
    for c in claims:
        body = json.dumps({"state": canonical(build_state(c)), "model": MODEL, "questions": build_questions()})
        total += 259 + len(body) / 3.4
    return total * max(1, samples) * 0.042 / 1e6


def _tool_path(p: Path | None = None) -> str:
    """A path next to this tool, absolute: examples must work from ANY folder you cd into."""
    return str((p or Path(__file__)).resolve())


def _cmd() -> str:
    """The exact command prefix. uv installs the parsers listed at the top of this file;
    without uv, this Python runs the tool (and needs the parsers installed)."""
    if shutil.which("uv"):
        return f"uv run --quiet --script {_tool_path()}"
    return f"{sys.executable} {_tool_path()}"


def quick_start() -> str:
    tool, cmd = _tool_path(), _cmd()
    return f"""\
spec drift - check that a specification still matches the code.

It reads your spec one sentence at a time, finds the code each sentence is
about, and asks a model whether the sentence is still true of that code.
The model is Jev, run by TypeSafe (typesafe.ai); only the check in step 3
calls it. Everything else runs on your machine.

Run every command from the folder of the PROJECT YOU ARE CHECKING (the one
that holds its spec and its code). This tool is at:
  {tool}

PARSERS - Python needs nothing extra. Java, JavaScript, TypeScript and YAML
need the tree-sitter parsers listed at the top of this tool. `uv run --script`
installs them; without uv, install them into the Python that runs the tool:
  pip install tree-sitter tree-sitter-java tree-sitter-javascript tree-sitter-typescript pyyaml

THE USUAL 3 STEPS

  0. Not sure which file is the spec, or does the project keep several
     versions of it? List the candidates with their last commit dates and
     hints about old copies, then choose. Whatever you name in --docs - files
     or a folder - is used exactly as named:

       {cmd} --find-specs

  1. See which spec sentences it can pair with code on its own. It pairs a
     sentence that names something in backticks that exists in the code -
     `MAX_ITEMS`, `GET /api/orders/{{id}}`, `app.orders.max-items` - and lists
     the sentences it could not pair. Free: nothing is sent anywhere.

       {cmd} --docs docs/spec.md --dry-run

  2. Draft a map: a file with one entry per spec sentence and a suggested
     place in the code for each. Free: nothing is sent anywhere.

       {cmd} --docs docs/spec.md --draft-map spec_map.json

     Open spec_map.json. Its "_readme" explains every field. Check each
     entry and fix the "code" of wrong ones; set "status" to "reviewed", or
     to "excluded" with a "why" for sentences that are not requirements.
     Then confirm it loads (--strict also fails on undecided sentences):

       {cmd} --map spec_map.json --dry-run

  3. Run the check. Sends each sentence and its paired code to TypeSafe
     (about $0.0005 per 10 sentences; the dry run estimates it for your
     spec) and writes the results to drift.json - overwriting an old one;
     --out FILE writes somewhere else.

       {cmd} --map spec_map.json

  Shortcut: if step 1 paired every sentence you care about, skip the map:
       {cmd} --docs docs/spec.md

FOR STEP 3 - an API key from https://console.typesafe.ai, either in the
environment (wins if both are set) or in a .env file in the folder you run
from. That .env is read only for this key and is never sent:
  TYPESAFE_API_KEY=...

MORE
  Every option, the result labels and the exit codes:
       {cmd} --help
  See exactly what would be sent:                      add --dry-run --show-payload
  Guide and source: https://github.com/eaisdevelopment/jevmcp
"""


def help_epilog() -> str:
    tool, cmd = _tool_path(), _cmd()
    return f"""\
examples (run from the folder of the project you are checking):
  Step 1 - what pairs on its own (no API calls):
      {cmd} --docs docs/spec.md --dry-run
  Which file is the spec? List the candidates, with dates and hints to help you choose (no API calls):
      {cmd} --find-specs
  Step 2 - draft a map from the spec file(s) or folder you choose, then check it loads (no API calls):
      {cmd} --docs docs/spec.md --draft-map spec_map.json
      {cmd} --map spec_map.json --dry-run
  The spec was edited above some entries - store their new line numbers (nothing else changes):
      {cmd} --map spec_map.json --update-lines
  Step 3 - the check:
      {cmd} --map spec_map.json
  Try 5 claims first, and see exactly what is sent:
      {cmd} --map spec_map.json --limit 5 --dry-run --show-payload
  Code in a sub-folder; also skip a generated/ folder:
      {cmd} --docs README.md --src backend --ignore generated

"code" in a map entry can be:
  route:GET /api/orders/{{id}}        an endpoint - its handler, wherever it is
  config:app.orders.max-items       a setting - its definitions, defaults, and every place that names
                                    the key; add the function that enforces it too
  src/Orders.java:OrderService.place   a method, class, function or constant
  src/app.ts:120-160                a line range (any language)
  src/config.py                     a whole file (small files only)
  [ ... , ... ]                     several of the above
  File paths are looked up from the folder you run in, then --src, then the map's folder.

what the results mean:
  DRIFT   spec and code disagree; the model is at least 0.905 confident -> fix the spec or the code
  review  the model leans one way but is not sure enough                  -> a person reads both
  ??      the code shown cannot settle the claim                           -> NOT a pass: pair it with
                                                                              code that can, or check by hand
  ok      spec and code agree; the model is at least 0.987 confident      -> nothing to do

exit codes (review and ?? never change them; with --limit they cover the claims checked):
  0  every claim was checked; no DRIFT
  1  every claim was checked; at least one DRIFT
  2  fix your setup: usage error, missing key or parsers, a map entry that cannot be
     resolved, is stale or points at a missing spec, or a path the map's "specs" names
     is gone - and with --strict also unmapped
     spec sentences, unreviewed entries, entries that may be stale, excluded entries
     with no "why", excluded sentences the spec has since changed
  3  TypeSafe could not be used (outage, errors, credits used up) - not your code's
     fault. Results produced so far are still written.
  Suggested CI policy: 2 fails the job (the team must fix it); 1 and 3 report without
  blocking the merge (TypeSafe has no uptime guarantee).

--docs checks only the sentences that name code; everything else is listed as NOT
checked (with --strict that fails the run). A map covers every sentence you review.

what is sent, per claim: the spec sentence; the paired code with comments removed,
secret-looking values redacted and paths relative to your project; any arithmetic the
tool worked out ("computed_values"); and 3 fixed questions (see --show-payload). Your
.env is read only for TYPESAFE_API_KEY and never sent; .env.example templates are
read as configuration.

drift.json - one object per claim: label (DRIFT / review / ?? / ok), confidence, why,
doc, line, claim, code_refs, code_sent (exactly what was sent), verdict, probabilities,
severity (0-3), value_mismatch, request_id. Thresholds are fixed: DRIFT >= 0.905,
ok >= 0.987 (measured over repeated identical calls - see CLEAN_ABOVE in the source;
not configurable on purpose).
languages: Python, Java, JavaScript, TypeScript by name; anything else by line range.
"""


class Stop(Exception):
    """End the run with a plain message and exit code 2 (fix your setup)."""


class GitListError(Stop):
    """git ran but could not list the project's files; `said` is git's own message, whole."""
    def __init__(self, said: str) -> None:
        super().__init__(f"git could not list this project's files, so no spec file could be looked for. "
                         f"git said:\n{said}")
        self.said = said


class VendorStop(Stop):
    """TypeSafe could not be used (outage, credits). Exit code 3: not your code's fault."""


class _Parser(argparse.ArgumentParser):
    """argparse, but a mistake gets a plain sentence instead of a usage dump."""
    def error(self, message: str) -> None:
        _die(message)


def _die(message: str) -> None:
    sys.stdout.flush()
    sys.stderr.write(f"spec_drift: {message}\n\n"
                     "Run with no options for the quick start, or with --help for every option.\n")
    sys.exit(2)


def build_parser() -> argparse.ArgumentParser:
    ap = _Parser(prog="spec_drift.py", formatter_class=argparse.RawDescriptionHelpFormatter,
                 description="Check that a specification still matches the code.\n"
                             "Run it from the folder of the project you are checking. "
                             "With no options it prints a quick start.",
                 epilog=help_epilog())
    spec = ap.add_argument_group("the spec - give --docs or --map")
    spec.add_argument("--docs", nargs="+", default=[], metavar="PATH",
                      help="Your spec: one or more Markdown/.rst files, or folders (every .md and .rst file in "
                           "a folder, and below it, is used; anything in it that is not used is named in a "
                           "WARNING). Exactly what you name is used - nothing is refused or left out for its "
                           "name or date, except a secrets file (.env, .env.md, a key file, or a link to one), "
                           "which is refused, or left out of a folder with a WARNING. A sentence is paired automatically when it names, "
                           "in backticks, something that exists in the code: a function, class, constant, "
                           "endpoint or setting. Sentences it cannot pair are listed. Example: --docs "
                           "docs/spec.md, or --docs specification/final. Not sure which file is the spec? "
                           "--find-specs lists the candidates.")
    spec.add_argument("--map", metavar="FILE",
                      help="A reviewed map saying which code each requirement is about (JSON). Make it with "
                           "--draft-map; the file explains its own fields. Use this to check every "
                           "requirement, not only those that name code. Example: --map spec_map.json")
    code = ap.add_argument_group("the code")
    code.add_argument("--src", default=".", metavar="DIR",
                      help="Folder to read the code from. Default: the current folder.")
    code.add_argument("--ignore", nargs="+", default=[], metavar="NAME",
                      help="More folder names to skip, anywhere in the tree, ON TOP of the defaults "
                           "(node_modules, .git, build, dist, target, .venv, ... - see --no-default-ignore). "
                           "Example: --ignore generated vendor")
    code.add_argument("--no-default-ignore", action="store_true",
                      help="Do not skip the default folders; skip only what --ignore names. Defaults: "
                           + " ".join(DEFAULT_IGNORE))
    todo = ap.add_argument_group("what to do - default: run the check (calls the API)")
    todo.add_argument("--dry-run", action="store_true",
                      help="Show each claim, every piece of code paired with it, how much would be sent, "
                           "and the estimated cost. Makes no API calls. Exit code 2 if anything is wrong "
                           "with the map, so it doubles as a map check in CI.")
    todo.add_argument("--show-payload", action="store_true",
                      help="Also print, for each claim, exactly what would be sent to the API.")
    todo.add_argument("--draft-map", metavar="FILE",
                      help="Write a first-draft map to FILE (a suggested code location for every spec sentence, "
                           "plus a _readme explaining the fields) and stop. Needs --docs. Makes no API calls. "
                           "Refuses to overwrite an existing file, so a reviewed map is never lost.")
    todo.add_argument("--find-specs", action="store_true",
                      help="List every file in this project that looks like a spec (by its path, title or first heading) "
                           "with its last commit date and anything that marks it as a possible old copy - a version "
                           "number or date in its name, a folder such as archive/, a first line that says it is "
                           "superseded - and, where several look like versions of one document, which looks newest. "
                           "These are hints to help you choose, not a decision. Then stop. Makes no API calls. Name "
                           "the file(s) or folder you choose with --docs.")
    todo.add_argument("--update-lines", action="store_true",
                      help="With --map: store the current line of every entry whose sentence has moved in the "
                           "spec. Only those \"line\" values change; every other byte of the file stays as it was, "
                           "and the file is replaced in one step. Makes no API calls.")
    todo.add_argument("--out", default=None, metavar="FILE",
                      help="Where the check writes its results (an existing file is overwritten). Default: "
                           "drift.json. With --dry-run, writes the plan instead: every claim, its code "
                           "references, what would be sent, and any problems - a CI artifact that costs nothing.")
    todo.add_argument("--strict", action="store_true",
                      help="For CI: also fail (exit 2) on spec sentences that are not checked - unpaired in "
                           "--docs mode, missing from the map (entries marked \"excluded\" count as decided), "
                           "map entries not marked reviewed, excluded entries with no \"why\" or whose "
                           "sentence has changed, or entries whose spec_text is missing and whose text no "
                           "longer appears in the spec.")
    todo.add_argument("--changed", nargs="*", default=None, metavar="FILE",
                      help="Check only claims whose paired code is in these files. With no FILE: the files "
                           "git reports as changed or new (git diff HEAD, plus untracked). For checking "
                           "after each edit.")
    todo.add_argument("--jobs", type=int, default=4, metavar="N",
                      help="Ask about N claims at the same time. Default: 4. Use 1 to go one at a time.")
    todo.add_argument("--key-file", metavar="FILE",
                      help="Read TYPESAFE_API_KEY=... from this file instead of the environment or ./.env - "
                           "keep one protected file instead of a key in every project.")
    todo.add_argument("--no-cache", action="store_true",
                      help=f"Ask again even for code and sentences that have not changed since the last "
                           f"run. Answers are cached in {CACHE_FILE} as hashes only - never your code.")
    todo.add_argument("--samples", type=int, default=SAMPLES, metavar="N",
                      help=f"how many times to ask about a claim the first answer did not settle "
                           f"(default {SAMPLES}; 1 never re-asks). A claim is decided by agreement "
                           f"only when every answer matches and none is below {AGREE_FLOOR}.")
    todo.add_argument("--limit", type=int, default=0, metavar="N",
                      help="Check only the first N claims, in spec order - a cheap first try. Default: all")
    return ap


def _key_file_text(path: Path) -> str:
    """A key file's or a .env's text, as Windows saves it too: Notepad writes UTF-8 with a byte-order mark,
    or UTF-16 ("Unicode"), as Windows PowerShell 5.1's `>` and Out-File do. Read as UTF-8, every character
    of UTF-16 comes with a NUL and no line can be read, so a file that starts with its mark is UTF-16."""
    raw = path.read_bytes()
    return raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig", errors="replace")


def _load_key(key_file: str | None = None, dotenv: bool = True) -> str:
    """--key-file alone if given; else TYPESAFE_API_KEY; else (command line only, dotenv=True)
    the .env of the folder you run from. The MCP server passes dotenv=False: a project it is
    pointed at must not be able to supply a key of its own."""
    if key_file:
        kf = Path(key_file).expanduser()
        if not kf.is_file():
            raise Stop(f"--key-file {key_file} not found.")
        for line in _key_file_text(kf).splitlines():
            if m := re.match(r"\s*(?:export\s+)?TYPESAFE_API_KEY\s*=\s*(.+)", line):
                return m.group(1).strip().strip('"').strip("'")
        raise Stop(f"{key_file} has no TYPESAFE_API_KEY=... line.")
    key = env_key()
    env = Path.cwd() / ".env"
    if not key and dotenv and env.is_file():
        for line in _key_file_text(env).splitlines():
            if m := re.match(r"\s*(?:export\s+)?TYPESAFE_API_KEY\s*=\s*(.+)", line):
                key = m.group(1).strip().strip('"').strip("'")
    if not key:
        where = (f", or put the line\n  TYPESAFE_API_KEY=...\ninto {env} (only the .env in the folder you run from is read)"
                 if dotenv else ", or pass --key-file FILE (this command never reads a .env file)")
        raise Stop(f"no API key, so nothing was sent. Set TYPESAFE_API_KEY in the environment{where}.\n"
                   f"Get a key at https://console.typesafe.ai. To look without a key, add --dry-run.")
    return key


def _changed_files(given: list[str], src: Path) -> set[str]:
    """Resolved paths of the changed files: as given, or what git reports as changed or new."""
    import subprocess
    if given:
        return {str(Path(f).resolve()) for f in given}
    need_git("the changed files cannot be found: name the files to check, or check the whole map.")
    out = set()
    # -z: every name as it is on disk (os.fsdecode, as _git_list reads them), with spaces and letters
    # such as é, which git otherwise quotes; a git that hangs stops the check instead of holding it.
    # Both lists name files from the top of the repository (--full-name: also when src is a subfolder).
    try:
        top = None
        for cmd in (git_argv("diff", "--name-only", "-z", "HEAD"),
                    git_argv("ls-files", "-z", "--full-name", "--others", "--exclude-standard")):
            r = subprocess.run(cmd, cwd=src, capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
            if r.returncode != 0:
                raise Stop(f"--changed with no files needs a git repository at {src.resolve()}: "
                           f"{r.stderr.decode('utf-8', 'replace').strip()[:120]}")
            if top is None:
                top = Path(os.fsdecode(subprocess.run(git_argv("rev-parse", "--show-toplevel"), cwd=src,
                                                      capture_output=True, timeout=60,
                                                      stdin=subprocess.DEVNULL).stdout.rstrip(b"\r\n")))
            # realpath, not resolve(): on Python 3.12 resolve() raises on a link loop git lists ("x -> x")
            out |= {os.path.realpath(top / os.fsdecode(f)) for f in r.stdout.split(b"\0") if f}
    except subprocess.TimeoutExpired:
        raise Stop("git took more than 60 s to say which files changed, so nothing was checked. Name the files "
                   "to check, or check the whole map.") from None
    return out


def _touches(c: Claim, changed: set[str]) -> bool:
    for s in c.symbols:
        files = [s.file]
        if s.kind == "config":                  # a setting lives in several files
            files += re.findall(r"^\w+\s+(\S+?):\d+", s.source, re.M)
        if any(str(Path(f).resolve()) in changed for f in files if f):
            return True
    return False


def _print_claim(i: int, c: Claim, sent: int, total: int) -> None:
    print(f"\n  [{i}/{total}] {c.doc}:{c.line}  ({c.why_paired})")
    print(f"    claim: {c.text[:110]}")
    for k, s in enumerate(c.symbols):
        print(f"    {'code :' if k == 0 else '       '} {s.file}:{s.line} {s.kind} {s.name}")
    print(f"    sends: {sent:,} characters")


def safe_path() -> None:
    """Drop empty and relative PATH entries: with '.' on PATH a `git` or `gh` planted in the project
    folder would run instead of the real one."""
    os.environ["PATH"] = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep) if p and os.path.isabs(p))
    if os.name == "nt":                         # Windows also searches the current folder before PATH
        os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"


def utf8_output() -> None:
    """Print UTF-8 whatever the locale: to a pipe or a file (a CI log, an agent's shell) Windows would
    write the ANSI code page, and a spec sentence in Chinese - or one typographic quote - would stop
    the run. errors="replace": a character that cannot be written becomes "?", never a crash."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def utf8_restart() -> None:
    """Under a locale that is not UTF-8 with Python's UTF-8 mode off (LC_ALL=C with PYTHONUTF8=0, an 8-bit
    locale) Python writes a file name in the locale's encoding, while git, the maps and the command line give
    UTF-8 names: docs/спец.md was "not valid UTF-8", 订单.py "not found" or left out without a word. Start
    again, once, in UTF-8 mode, before anything is read. Only when the main() calling this is the script
    Python was started with - a test or another program that calls main() is never restarted. POSIX only:
    Windows names files in UTF-16, and exec there starts a second process.
    The cost, under an 8-bit locale: a file whose name is in that locale's own encoding (café.py saved under
    Latin-1 or cp1252) is not found after the restart. `python -X utf8=0` or JEVMCP_NO_UTF8_RESTART=1 turns
    the restart off (PYTHONUTF8=0 cannot: it is part of what starts it)."""
    if os.name == "posix" and not sys.flags.utf8_mode and sys.executable \
            and sys._xoptions.get("utf8") != "0" \
            and os.environ.get("JEVMCP_NO_UTF8_RESTART", "").strip() in ("", "0") \
            and codecs.lookup(sys.getfilesystemencoding()).name != "utf-8" \
            and sys._getframe(1).f_globals.get("__name__") == "__main__":
        for stream in (sys.stdout, sys.stderr):     # exec drops what is still in the buffers
            with contextlib.suppress(Exception):
                stream.flush()
        with contextlib.suppress(OSError):          # cannot start again: run as before
            os.execv(sys.executable, [sys.executable, "-X", "utf8",      # with Python's own options: -I, -u, -B, -m
                                      *(sys.orig_argv[1:] if getattr(sys, "orig_argv", None) else sys.argv)])


def main() -> None:
    utf8_restart()
    utf8_output()
    safe_path()
    here = Path(__file__).resolve().parent
    inside_tool_folder = Path.cwd().resolve() == here
    if len(sys.argv) == 1:
        if inside_tool_folder:
            print("NOTE: you are inside the tool's own folder. First cd into the project you want to check.\n")
        print(quick_start())
        if not sys.stdout.isatty():
            sys.exit(2)        # in CI, an empty argument list is a mistake, not a pass
        return
    args = build_parser().parse_args()
    try:
        sys.exit(run(args, inside_tool_folder))
    except Stop as e:
        _die(str(e))


def _cli_ignore(args) -> tuple[str, ...]:
    return tuple(dict.fromkeys(([] if args.no_default_ignore else DEFAULT_IGNORE)
                               + [n.strip("/").removeprefix("./") for n in args.ignore]))


def _cli_find_specs(args) -> int:
    """--find-specs: the candidate spec files, for the user to choose from. Nothing is drafted."""
    if args.docs or args.map or args.draft_map:
        raise Stop("--find-specs lists the files that look like specs and stops: leave out --docs, --map and "
                   "--draft-map.")
    if Path(args.src).resolve() != Path.cwd().resolve():
        raise Stop(f"--find-specs lists the files of the folder you run from ({Path.cwd()}), not of --src: cd into "
                   f"the project and leave out --src.")
    root = Path.cwd()
    survey = SpecSurvey(root, _cli_ignore(args))
    found = spec_candidates(root, (), survey=survey)
    print("\n".join(candidates_text(found, spec_families(found, survey))))
    if w := _not_utf8_warning(not_utf8_specs(survey), "that look like specs"):
        print(f"\nWARNING: {w}")
    print("\nNothing was drafted. Decide which file(s) or folder hold the current spec, then:\n    "
          + _cmd() + " --docs <file or folder> [...] --draft-map spec_map.json")
    return 0


def _cli_update_lines(args) -> int:
    """--update-lines: store the current line of every map entry whose sentence has moved."""
    if not args.map:
        raise Stop("--update-lines needs --map: the map whose line numbers to update.")
    if args.docs or args.draft_map:
        raise Stop("--update-lines works on a map only: leave out --docs and --draft-map.")
    if not Path(args.map).is_file():
        raise Stop(f"map file not found: {args.map}  (paths are relative to the folder you run from: {Path.cwd()})")
    n, notes = update_map_lines(Path(args.map), Path(args.src))
    for note in notes:
        print(f"  note: {note}")
    print(f"updated the line of {n} map entr{'y' if n == 1 else 'ies'} in {args.map} whose sentence had moved in the "
          f"spec; nothing else in the file changed." if n else
          f"no entry of {args.map} has moved in the spec: nothing was changed.")
    return 0


def run(args, inside_tool_folder: bool) -> int:
    if getattr(args, "find_specs", False):
        return _cli_find_specs(args)
    if getattr(args, "update_lines", False):
        return _cli_update_lines(args)
    if args.draft_map and not args.docs:
        raise Stop("--draft-map needs the spec to draft from: add --docs docs/spec.md")
    if not args.docs and not args.map:
        raise Stop("say which spec to check: --docs docs/spec.md (the spec itself) "
                   "or --map spec_map.json (a reviewed map).")
    if args.docs and args.map and not args.draft_map:
        raise Stop("use --docs OR --map, not both. --docs pairs sentences automatically; "
                   "--map uses the pairings you reviewed. With both, the map would silently win.")
    if args.map and not Path(args.map).is_file():
        raise Stop(f"map file not found: {args.map}  (paths are relative to the folder you run from: {Path.cwd()})")
    for d in args.docs:
        if _probe(Path(d)) == "unreadable":
            raise Stop(f"{d} cannot be read (no permission)")
        if _probe(Path(d)) == "missing":
            raise Stop(f"spec not found: {d}  (paths are relative to the folder you run from: {Path.cwd()})")
    src = Path(args.src)
    if inside_tool_folder and args.src == ".":
        raise Stop("you are inside the tool's own folder, so there is no project code here to check.\n"
                   f"cd into the project you want to check, then run:\n    python {Path(__file__).resolve()} "
                   + " ".join(sys.argv[1:]))
    if not src.is_dir():
        raise Stop(f"no folder {args.src!r}. --src is the folder with your code; leave it out to use the current folder.")
    if not _utf8(str(src)):           # every file in it would be named by a path a map or a request cannot hold
        raise Stop(f"the --src path {_readable(str(src))} is not valid UTF-8, so the files in it cannot be named in a "
                   f"map or a request. cd into the project and give --src as a path inside it (or leave it out).")
    if args.limit < 0:
        raise Stop("--limit must be 0 (all claims) or a positive number.")
    if args.draft_map and os.path.lexists(args.draft_map):     # a link too, leading nowhere or back to itself
        raise Stop(f"{args.draft_map} already exists and may hold a reviewed map - nothing was written.\n"
                   f"Draft into a new file and compare, e.g.  --draft-map {Path(args.draft_map).stem}.draft.json")
    ignore = tuple(dict.fromkeys(([] if args.no_default_ignore else DEFAULT_IGNORE)
                                 + [n.strip("/").removeprefix("./") for n in args.ignore]))
    problems: list[str] = []          # exit 2: the team must fix something
    vendor: list[str] = []            # exit 3: TypeSafe could not be used
    docs: list[Path] = []
    doc_warnings: list[str] = []
    if args.docs:                     # before any code is read: a path that cannot be used stops at once
        here = Path.cwd().resolve()
        files, doc_warnings = expand_docs(here, args.docs, ignore)
        docs = [Path(os.path.relpath(f, here)) for f in files]

    t0 = time.time()
    syms, counts = index_code(src, ignore)
    langs = ", ".join(f"{k} {v:,}" for k, v in counts.items() if v and k not in ("routes", "config keys")) or "none"
    total_syms = sum(v for k, v in counts.items() if k not in ("routes", "config keys"))
    print(f"read the code in {src.resolve()} ({time.time() - t0:.1f}s): {total_syms:,} functions, classes and "
          f"constants ({langs}), {counts['routes']} routes, {counts['config keys']} config keys")
    if args.ignore:
        print(f"  also skipping folders: {', '.join(args.ignore)}")
    for suffix, n in sorted(unindexed_sources(src, ignore).items()):
        if suffix in _MISSING:
            problems.append(f"{n} {suffix} files were NOT read - the parser is missing. Install it into this Python:\n"
                            f"      {sys.executable} -m pip install {_MISSING[suffix]}\n"
                            f"    (or skip those folders with --ignore)")
        else:
            print(f"  note: {n} {suffix} files can only be paired by line range (file:120-160)")
    if ".yml" in _MISSING:
        problems.append(f"Spring YAML config was NOT read - install PyYAML:  {sys.executable} -m pip install pyyaml")
    for note in _NOTES[:10]:
        print(f"  note: {note}")
    if len(_NOTES) > 10:
        print(f"  note: ... and {len(_NOTES) - 10} more")
    if total_syms == 0 and not _MISSING:
        problems.append(f"no code found in {src.resolve()}. Run from the project's folder, or point --src at the code.")

    for w in doc_warnings:
        print(f"  WARNING: {w}")

    if args.draft_map:
        if w := map_through_link(Path.cwd(), args.draft_map):
            print(f"  WARNING: {w}")
        draft_map(docs, syms, Path(args.draft_map), named_specs=[named_path(here, d) for d in args.docs])
        for pr in problems:
            print(f"  PROBLEM: {pr}")
        return 2 if problems else 0

    claims: list[Claim] = []
    if args.map:
        claims = claims_from_map(Path(args.map), syms, src=src, problems=problems, ignore=ignore)
        print(f"  {args.map}: {len(claims)} map entries ready to check"
              + (f"; {MAP_COUNTS['excluded']} marked excluded (not requirements, never sent)"
                 if MAP_COUNTS["excluded"] else ""))
        if MAP_COUNTS.get("moved"):
            print(f"  note: to store the current line numbers in the map, run:  --map {args.map} --update-lines  "
                  f"(it changes only the \"line\" fields)")
        if args.strict:
            problems.extend(f"{n} (--strict)" for n in MAP_NOTES)
    else:
        for d in docs:
            unpaired: list[tuple[int, str]] = []
            found = find_claims(d, syms, unpaired=unpaired)
            claims.extend(found)
            print(f"  {d}: {len(found)} of {len(found) + len(unpaired)} sentences paired with code")
            if unpaired and args.strict:
                problems.append(f"{len(unpaired)} sentences in {d} are not paired with code (--strict)")
            if unpaired:
                print(f"  not paired, so NOT checked - name the code in backticks, or use a map (step 2):")
                for ln, sent in unpaired[:30]:
                    print(f"      line {ln}: {sent[:90]}")
                if len(unpaired) > 30:
                    print(f"      ... and {len(unpaired) - 30} more")
    if args.changed is not None:
        changed = _changed_files(args.changed, src)
        before = len(claims)
        claims = [c for c in claims if _touches(c, changed)]
        print(f"  --changed: {len(changed)} changed file(s); {len(claims)} of {before} claims are about them")
        if not claims:
            print("  nothing in the spec is about the changed files - nothing to check.")
            return 0
    if args.limit and args.limit < len(claims):
        print(f"  --limit {args.limit}: checking the first {args.limit} of {len(claims)} claims")
        claims = claims[: args.limit]
    for pr in problems:
        print(f"  PROBLEM: {pr}")
    if not claims:
        raise Stop("nothing to check. " + ("No map entry could be used - see the PROBLEM lines above."
                                          if args.map else
                                          "No sentence names code in backticks. Draft a map instead (step 2):\n"
                                          f"    python {_tool_path()} --docs {' '.join(args.docs)} --draft-map spec_map.json"))

    if args.show_payload and claims:
        print("\nEvery request is: model " + MODEL + ", a \"state\" (shown per claim below: the sentence as \"claim\",\n"
              "the paired \"code\", and \"computed_values\" when the tool did arithmetic for the model), and these\n"
              "3 fixed questions, identical for every claim:")
        print(textwrap.indent(json.dumps(build_questions(), indent=2, ensure_ascii=False), "    "))
    if args.dry_run:
        plan = []
        for i, c in enumerate(claims, 1):
            state = build_state(c)
            _print_claim(i, c, len(json.dumps(state)), len(claims))
            if args.show_payload:
                print("    state sent for this claim:")
                print(textwrap.indent(json.dumps(canonical(state), indent=2, ensure_ascii=False), "      "))
            warn = preflight(c)
            for w in warn:
                print(f"    LIKELY ?? : {w}")
            plan.append({"doc": c.doc, "line": c.line, "claim": c.text,
                         "code_refs": [f"{s.file}:{s.line} {s.name}" for s in c.symbols],
                         "likely_unverifiable": warn, "state": canonical(state)})
        weak = sum(1 for e in plan if e["likely_unverifiable"])
        if weak:
            print(f"\n  {weak} of {len(claims)} claims will probably come back \"??\" - not a pass, and such claims "
                  f"often hold real problems: keep them, and see LIKELY ?? above for how to pair them better.")
        print(f"\ndry run - nothing was sent. {len(claims)} claim{'s' if len(claims) != 1 else ''}, "
              f"estimated cost ${estimate_cost(claims):.4f}"
              + (f", up to ${estimate_cost(claims, args.samples):.4f} if every claim needs re-asking."
                 if getattr(args, "samples", 1) > 1 else "."))
        if args.out:
            # made whole before the file is opened: a plan that cannot be written leaves no empty file behind
            body = json.dumps({"claims": plan, "problems": problems,
                               "estimated_cost_usd": round(estimate_cost(claims), 5)},
                              indent=1, ensure_ascii=False)
            # a name that is not valid UTF-8 (the folder you run in, in a problem's "looked in") gets `?` for its
            # byte, as printed output shows it: never a traceback
            try:
                Path(args.out).write_text(body, encoding="utf-8", errors="replace")
            except OSError as e:
                raise Stop(f"the plan could not be written to {_readable(args.out)}: {e.strerror or e}") from None
            print(f"plan -> {Path(args.out).resolve()}")
        if problems:
            print(f"INCOMPLETE: {len(problems)} problem(s) above - fix them before the real check. Exit code 2.")
            return 2
        return 0

    key = _load_key(args.key_file)
    t0 = time.time()
    print(f"\nchecking {len(claims)} claim{'s' if len(claims) != 1 else ''}, {max(1, args.jobs)} at a time")
    if args.show_payload:
        for c in claims:
            print(textwrap.indent(json.dumps(canonical(build_state(c)), indent=2, ensure_ascii=False), "      "))
    results, tokens, stopped, failed = check_claims(claims, key, args.jobs,
                                                    samples=max(1, args.samples),
                                                    use_cache=not args.no_cache)
    problems += stopped
    vendor += failed

    args.out = args.out or "drift.json"
    Path(args.out).write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")
    acts = [r for r in results if r["action"] == "act"]
    revs = [r for r in results if r["action"] == "review"]
    unv = [r for r in results if r["action"] == "unverifiable"]
    print(f"\n{'─' * 72}")
    print(f"checked {len(results)} of {len(claims)} claims in {time.time() - t0:.1f}s | "
          f"{tokens:,} input tokens | ${tokens * 0.042 / 1e6:.4f}")
    print(f"DRIFT:          {len(acts)}")
    print(f"needs review:   {len(revs)}")
    print(f"??:             {len(unv)}   <- NOT a pass: the code shown could not settle these")
    print(f"ok:             {len(results) - len(acts) - len(revs) - len(unv)}")
    if LAST_RUN_REPLAYED:
        print(f"({LAST_RUN_REPLAYED} answer(s) came from the cache - unchanged code is not paid for twice)")
    health = map_health(results, claims, syms)
    if health["unverifiable"]:
        print(f"\nMAP HEALTH: {health['unverifiable']} of {health['checked']} claims "
              f"({health['unverifiable_pct']}%) came back ?? - their pairing cannot settle their sentence. "
              f"That is a map problem, not a code problem.")
        for e in health["entries_to_fix"][:5]:
            print(f"  {e['doc']}:{e['line']}  {e['claim'][:70]}")
            for why in e.get("reasons", [])[:1]:
                print(f"      because: {why}")
            if e.get("try_pairing_with"):
                print(f"      try pairing with: {', '.join(e['try_pairing_with'])}")
        if len(health["entries_to_fix"]) > 5:
            print(f"  ... and {len(health['entries_to_fix']) - 5} more (every one is in {args.out})")
    print(f"\nfull results -> {Path(args.out).resolve()}")
    for r in sorted(acts, key=lambda r: -r["severity"])[:10]:
        print(f"\n  {r['doc']}:{r['line']}  severity {r['severity']}/3  conf {r['confidence']}"
              + (f"  ({r['samples']} answers agreed)" if r.get("samples", 1) > 1 else ""))
        print(f"    says: {r['claim'][:100]}")
        print(f"    code: {r['code_file']}:{r['code_line']} ({r['symbol']})")
    if problems or vendor:
        code = 2 if problems else 3
        print(f"\nINCOMPLETE - exit code {code}. Not everything was checked:")
        for pr in problems + vendor:
            print(f"  - {pr}")
        return code
    return 1 if acts else 0


if __name__ == "__main__":
    main()
