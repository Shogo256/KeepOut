"""Core module for KeepOut: Smart Syntax Locking & Deterministic PBT with Counterexample Caching."""

import ast
import copy
from dataclasses import dataclass, field
import enum
import functools
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import textwrap
from typing import Dict, Any, List, Optional, Set, Tuple

from keepout.inputs import NoStrategy, argument_sets, mine_literals
from keepout.tsast import TREE_SITTER_LANGS, tree_sitter_hash


# =====================================================================
# 1. Comment Parser & Directive Data Structures
# =====================================================================

@dataclass
class LockBlock:
    file_path: Path
    lock_index: int
    mode: str  # "strict", "ast", "pbt", or "logic"
    content: str
    start_line: int
    end_line: int
    target_symbol: Optional[str] = None
    unlock_reason: Optional[str] = None
    # The key within the file: the lock's name="..." if it has one,
    # otherwise lock_<n> counting only the unnamed locks before it.
    lock_id: str = ""


_COMMENT_PREFIX = r'(?:#|//|/\*|;|⍝|--|NB\.)'
# Directives must open a comment line. Matched anywhere in a line, a string
# such as print("# [LOCK]") opened a lock.
LOCK_START_PATTERN = re.compile(
    rf'^\s*(?P<comment_prefix>{_COMMENT_PREFIX})\s*\[LOCK(?:\s*:\s*(?P<mode>[A-Za-z]+))?(?P<attrs>[^\]]*)\](?P<comment_suffix>.*)'
)
LOCK_END_PATTERN = re.compile(rf'^\s*{_COMMENT_PREFIX}\s*\[/LOCK\]')
# Only a comment line unlocks, in the file's own comment syntax. Matched
# anywhere, UNLOCK_REASON: inside a string literal unlocked the region; with
# one set of markers for every language, `; UNLOCK_REASON: x` -- an empty
# statement and a label in C, code that runs -- unlocked it too.
@functools.lru_cache(maxsize=None)
def _unlock_pattern(lang: str) -> "re.Pattern[str]":
    rules = _TOKEN_RULES.get(lang, _C_LIKE)
    markers = list(rules.line_comments) + list(rules.line_start_comments) + [o for o, _ in rules.block_comments]
    alternatives = "|".join(re.escape(m) for m in markers)
    if rules.block_comments:
        alternatives += r"|\*"  # a continuation line inside /* ... */
    return re.compile(rf'^\s*(?:{alternatives})\s*UNLOCK_REASON:\s*(?P<reason>.+)')


def language_of(path: Path) -> str:
    """The language key for a file: its extension, or its name for files
    that have none (Makefile, Dockerfile)."""
    name = path.name.lower()
    if name in ("makefile", "gnumakefile") or name.endswith(".mk"):
        return "make"
    if name in ("dockerfile", "containerfile") or name.startswith("dockerfile.") or name.endswith(".dockerfile"):
        return "dockerfile"
    return path.suffix.lower().lstrip(".")
DIRECTIVE_UNLOCK_PATTERN = re.compile(r'UNLOCK_REASON:\s*(?P<reason>.+)')
ATTR_PATTERN = re.compile(r'(?P<key>\w+)\s*=\s*(?:"(?P<dq>[^"]*)"|\'(?P<sq>[^\']*)\')')
KNOWN_ATTRS = {"name", "target_symbol"}
LOCK_NAME_PATTERN = re.compile(r'[A-Za-z0-9_.\-]+')
FUNC_DECL_PATTERN = re.compile(
    r'^\s*(?:def|fn|function|procedure|int|void|float|double|char|long|unsigned|struct|class|auto|module|contract)\s+(?P<func_name>[a-zA-Z_][a-zA-Z0-9_]*)\b'
)


class LockParserError(Exception):
    """Exception raised when lock directive comments are invalid."""
    pass


def _clean_reason(reason: str) -> str:
    reason = reason.strip()
    return reason[:-2].rstrip() if reason.endswith("*/") else reason


def _parse_directive(match: "re.Match[str]", file_path: Path, idx: int) -> Tuple[str, Dict[str, str]]:
    """The mode and attributes of a [LOCK ...] directive.

    A mode that is not one of the four, or text that is not key="value", is
    an error. The mode used to be matched in lowercase only and anything
    else fell into the attributes, so `[LOCK: STRICT]` or `[LOCK: strct]`
    silently became an ast lock.
    """
    mode = (match.group("mode") or "ast").lower()
    if mode not in ("strict", "ast", "pbt", "logic"):
        raise LockParserError(
            f"Unknown lock mode '{match.group('mode')}' at {file_path}:{idx}. "
            f"Use strict, ast, pbt or logic."
        )
    attrs_text = match.group("attrs") or ""
    attrs: Dict[str, str] = {}
    for attr in ATTR_PATTERN.finditer(attrs_text):
        key = attr.group("key")
        if key not in KNOWN_ATTRS:
            raise LockParserError(
                f"Unknown attribute '{key}' in [LOCK] at {file_path}:{idx}. "
                f"Known attributes: {', '.join(sorted(KNOWN_ATTRS))}."
            )
        attrs[key] = attr.group("dq") if attr.group("dq") is not None else attr.group("sq")
    leftover = ATTR_PATTERN.sub("", attrs_text).strip()
    if leftover:
        raise LockParserError(f"Unrecognised text '{leftover}' in [LOCK] at {file_path}:{idx}.")
    name = attrs.get("name")
    if name is not None and not LOCK_NAME_PATTERN.fullmatch(name):
        raise LockParserError(
            f"Lock name '{name}' at {file_path}:{idx} may use only letters, digits, '_', '.' and '-'."
        )
    return mode, attrs


def parse_file_locks(file_path: Path) -> List[LockBlock]:
    """Scans a file for [LOCK] ... [/LOCK] directives across any language."""
    if not file_path.exists():
        return []

    try:
        data = file_path.read_bytes()
    except (OSError, PermissionError):
        return []
    # Most files have no lock: skip decoding and parsing them.
    if b"[LOCK" not in data and b"[/LOCK" not in data:
        return []
    try:
        raw_text = data.decode("utf-8")
    except UnicodeDecodeError:
        return []
    unlock_pattern = _unlock_pattern(language_of(file_path))

    lines = raw_text.replace("\r\n", "\n").split("\n")
    blocks: List[LockBlock] = []
    seen_ids: Dict[str, int] = {}

    in_lock = False
    current_mode = "ast"  # Default to Smart Syntax Lock (AST)
    current_attrs: Dict[str, str] = {}
    current_unlock_reason = None
    current_start_line = 0
    current_lines: List[str] = []
    lock_counter = 0
    unnamed_counter = 0

    for idx, line in enumerate(lines, start=1):
        start_match = LOCK_START_PATTERN.search(line)
        end_match = LOCK_END_PATTERN.search(line)

        if start_match:
            if in_lock:
                raise LockParserError(
                    f"Nested [LOCK] directive found at {file_path}:{idx}. "
                    f"Lock opened at line {current_start_line} must be closed with [/LOCK] first."
                )
            in_lock = True
            current_mode, current_attrs = _parse_directive(start_match, file_path, idx)
            current_start_line = idx
            current_lines = []
            reason_match = DIRECTIVE_UNLOCK_PATTERN.search(start_match.group("comment_suffix") or "")
            current_unlock_reason = _clean_reason(reason_match.group("reason")) if reason_match else None

        elif end_match:
            if not in_lock:
                raise LockParserError(
                    f"Unmatched [/LOCK] directive found at {file_path}:{idx} without prior [LOCK]."
                )

            content_str = "\n".join(current_lines)

            target_symbol = current_attrs.get("target_symbol")
            if not target_symbol and current_lines:
                func_match = FUNC_DECL_PATTERN.search(current_lines[0])
                if func_match:
                    target_symbol = func_match.group("func_name")

            # Keyed by position alone, adding a lock above shifted the key of
            # every lock below it onto another lock's record.
            if "name" in current_attrs:
                lock_id = current_attrs["name"]
            else:
                lock_id = f"lock_{unnamed_counter}"
                unnamed_counter += 1
            if lock_id in seen_ids:
                raise LockParserError(
                    f"Duplicate lock id '{lock_id}' at {file_path}:{current_start_line} "
                    f"(also used by the lock at line {seen_ids[lock_id]}). Give each lock a distinct name."
                )
            seen_ids[lock_id] = current_start_line

            block = LockBlock(
                file_path=file_path,
                lock_index=lock_counter,
                mode=current_mode,
                content=content_str,
                start_line=current_start_line,
                end_line=idx,
                target_symbol=target_symbol,
                unlock_reason=current_unlock_reason,
                lock_id=lock_id,
            )
            blocks.append(block)
            lock_counter += 1
            in_lock = False

        elif in_lock:
            reason_match = unlock_pattern.search(line)
            if reason_match:
                current_unlock_reason = _clean_reason(reason_match.group("reason"))
            current_lines.append(line)

    if in_lock:
        raise LockParserError(
            f"Unclosed [LOCK] directive at {file_path}:{current_start_line}. "
            f"Missing [/LOCK] tag before end of file."
        )

    return blocks


# =====================================================================
# 2. Database Storage Manager (keepout.json)
# =====================================================================

DEFAULT_DB_NAME = "keepout.json"
# 2.1.0: AST hashes keep every name visible outside a function (callees,
# builtins, globals, what the region defines at module level); indented
# Python regions are parsed after removing their common indentation; other
# languages get a token hash that keeps preprocessor lines, strings and
# meaningful whitespace; named locks are keyed by name. Records written by
# 2.0.0 are not comparable with these.
# 2.2.0: Go, JavaScript, TypeScript and Rust regions get a tree-sitter
# structural hash (keepout.tsast) instead of the token hash.
# 2.3.0: the Python AST hash no longer depends on the Python version (see
# _stable_dump). Records written by 2.2.0 on Python 3.13+ hash the same; on
# 3.10-3.12 they do not. Heredoc bodies (shell, Dockerfile), YAML block
# scalars and strings that span lines (C++ raw, Java text blocks, C#
# verbatim, Rust raw, shell, SQL and Lisp quotes, Terraform heredocs) are
# kept whole.
VERSION = "2.3.0"

KNOWN_MODES = {"strict", "ast", "default", "pbt", "logic"}
MODE_ALIASES = {"default": "ast", "logic": "pbt"}


def canonical_mode(mode: str) -> str:
    """Maps a mode to the one it is an alias of ('logic' -> 'pbt')."""
    return MODE_ALIASES.get(mode, mode)


def compute_strict_hash(content: str) -> str:
    """Computes SHA-256 hash of exact normalized code content."""
    normalized = content.replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


@dataclass
class _Scope:
    kind: str  # "function" (also lambdas and comprehensions) or "class"
    bound: Set[str]
    declared_global: Set[str]
    renamed: Dict[str, str] = field(default_factory=dict)


def _all_args(args: ast.arguments) -> List[ast.arg]:
    every = args.posonlyargs + args.args + args.kwonlyargs
    return every + [a for a in (args.vararg, args.kwarg) if a is not None]


def _evaluated_where_defined(node: ast.AST) -> List[ast.AST]:
    """The parts of a def, lambda or class that run in the enclosing scope."""
    parts: List[ast.AST] = list(getattr(node, "decorator_list", []))
    if isinstance(node, ast.ClassDef):
        return parts + node.bases + [k.value for k in node.keywords]
    args = node.args
    parts += args.defaults + [d for d in args.kw_defaults if d is not None]
    if not isinstance(node, ast.Lambda):
        parts += [a.annotation for a in _all_args(args) if a.annotation is not None]
        if node.returns is not None:
            parts.append(node.returns)
    return parts


def _scope_bindings(body: List[ast.AST], params: List[str]) -> Tuple[Set[str], Set[str]]:
    """Names one scope binds, and the names it declares global.

    Python's rule: a name assigned anywhere in a body is local to the whole
    body. Nested functions, lambdas, classes and comprehensions are scopes of
    their own -- only their names, and what is evaluated where they are
    defined, belong to this one.
    """
    bound: Set[str] = set(params)
    declared_global: Set[str] = set()
    declared_nonlocal: Set[str] = set()
    stack = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
            stack.extend(_evaluated_where_defined(node))
            continue
        if isinstance(node, ast.Lambda):
            stack.extend(_evaluated_where_defined(node))
            continue
        if isinstance(node, _COMPREHENSIONS):
            # The targets belong to the comprehension; a walrus inside it
            # binds here, and the first iterable is evaluated here.
            bound.update(n.target.id for n in ast.walk(node) if isinstance(n, ast.NamedExpr))
            stack.append(node.generators[0].iter)
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.alias):
            bound.add(node.asname or node.name.split(".")[0])
        elif isinstance(node, ast.Global):
            declared_global.update(node.names)
        elif isinstance(node, ast.Nonlocal):
            declared_nonlocal.update(node.names)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bound.add(node.rest)
        stack.extend(ast.iter_child_nodes(node))
    return bound - declared_global - declared_nonlocal, declared_global


class AstVariableNormalizer(ast.NodeVisitor):
    """Alpha-renames, in place, the names that are local to a function in the region.

    A parameter or local variable can be renamed without changing what the
    code does, so those become VAR_0, VAR_1, ... in order of first use. Every
    other name is kept as written: builtins, imports, module globals, callees
    defined outside the region, and what the region itself defines at module
    level (its functions, classes and constants), because code outside the
    region refers to those by name. Renaming them too made `max(a, b)` ->
    `min(a, b)` and `verify_signature(u)` -> `always_true(u)` hash the same.
    """

    def __init__(self):
        # Innermost scope last. Module level is the empty stack: nothing
        # bound there is renamed.
        self.scopes: List[_Scope] = []
        self.counter = 0

    def _resolve(self, name: str) -> str:
        for depth, scope in enumerate(reversed(self.scopes)):
            if name in scope.declared_global:
                return name
            if scope.kind == "class":
                # A class body's names are attributes, and the functions
                # nested in it cannot see them.
                if depth == 0 and name in scope.bound:
                    return name
                continue
            if name in scope.bound:
                if name not in scope.renamed:
                    scope.renamed[name] = f"VAR_{self.counter}"
                    self.counter += 1
                return scope.renamed[name]
        return name

    def _visit_all(self, nodes) -> None:
        for node in nodes:
            self.visit(node)

    def _visit_function(self, node) -> None:
        self._visit_all(_evaluated_where_defined(node))
        if not isinstance(node, ast.Lambda):
            node.name = self._resolve(node.name)
        body = [node.body] if isinstance(node, ast.Lambda) else node.body
        params = _all_args(node.args)
        bound, declared_global = _scope_bindings(body, [a.arg for a in params])
        self.scopes.append(_Scope("function", bound, declared_global))
        for param in params:
            param.arg = self._resolve(param.arg)
        self._visit_all(body)
        self.scopes.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_Lambda = _visit_function

    def visit_ClassDef(self, node) -> None:
        self._visit_all(_evaluated_where_defined(node))
        node.name = self._resolve(node.name)
        bound, declared_global = _scope_bindings(node.body, [])
        self.scopes.append(_Scope("class", bound, declared_global))
        self._visit_all(node.body)
        self.scopes.pop()

    def _visit_comprehension(self, node) -> None:
        first, *rest = node.generators
        self.visit(first.iter)
        targets = {n.id for g in node.generators for n in ast.walk(g.target) if isinstance(n, ast.Name)}
        self.scopes.append(_Scope("function", targets, set()))
        self.visit(first.target)
        self._visit_all(first.ifs)
        for gen in rest:
            self.visit(gen.target)
            self.visit(gen.iter)
            self._visit_all(gen.ifs)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        self.scopes.pop()

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _visit_comprehension

    def visit_Name(self, node) -> None:
        node.id = self._resolve(node.id)

    def visit_ExceptHandler(self, node) -> None:
        if node.type is not None:
            self.visit(node.type)
        if node.name:
            node.name = self._resolve(node.name)
        self._visit_all(node.body)

    def visit_alias(self, node) -> None:
        if node.asname:
            node.asname = self._resolve(node.asname)

    def visit_Nonlocal(self, node) -> None:
        node.names = [self._resolve(n) for n in node.names]

    def visit_MatchAs(self, node) -> None:
        if node.pattern is not None:
            self.visit(node.pattern)
        if node.name:
            node.name = self._resolve(node.name)

    def visit_MatchStar(self, node) -> None:
        if node.name:
            node.name = self._resolve(node.name)

    def visit_MatchMapping(self, node) -> None:
        self.generic_visit(node)
        if node.rest:
            node.rest = self._resolve(node.rest)


def _dedent_region(content: str) -> str:
    """Removes the indentation every line of a region shares.

    A region cut from inside a function or class is indented, and ast.parse
    rejects it as it stands. Stripping the first line only (what .strip()
    did) left the rest misaligned, so the region fell back to the token hash,
    which ignores indentation: moving a statement into or out of an `if`
    hashed the same.
    """
    lines = content.replace("\r\n", "\n").split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return textwrap.dedent("\n".join(lines))


def _mojo_to_python(code: str) -> str:
    """Rewrites Mojo `fn` signatures into Python so ast can read them.

    Lossy -- it drops every `name: Capitalized` pair, which in Python is also
    a dict entry or a slice -- so it is applied to Mojo regions only.
    """
    if "fn " not in code and "->" not in code:
        return code
    code = re.sub(r'\bfn\s+([a-zA-Z0-9_]+)\s*\((.*?)\)\s*(?:->\s*[^:]+)?\s*:', r'def \1(\2):', code)
    return re.sub(r'\b([a-zA-Z0-9_]+)\s*:\s*(?:Int|Float|String|Bool|[A-Z][a-zA-Z0-9_]*)\b', r'\1', code)


def _stable_dump(node: Any) -> str:
    """ast.dump, written the same on every Python keepout supports.

    ast.dump is not: 3.12 added type_params to every function and class, and
    3.13 stopped writing empty lists, so the same region hashed three ways on
    3.11, 3.12 and 3.13+, and a keepout.json recorded on one failed every
    Python ast lock on another. Fields that are None or empty are left out
    here -- except a Constant's value, where None is the literal.
    """
    if isinstance(node, ast.AST):
        parts = []
        for name in node._fields:
            value = getattr(node, name, None)
            literal = name == "value" and isinstance(node, (ast.Constant, ast.MatchSingleton))
            if (value is None or (isinstance(value, list) and not value)) and not literal:
                continue
            parts.append(f"{name}={_stable_dump(value)}")
        return f"{type(node).__name__}({', '.join(parts)})"
    if isinstance(node, list):
        return f"[{', '.join(_stable_dump(item) for item in node)}]"
    return repr(node)


def _normalized_ast_digest(source: str) -> Optional[str]:
    try:
        tree = ast.parse(_dedent_region(source))
    except (SyntaxError, ValueError):
        return None
    AstVariableNormalizer().visit(tree)
    return hashlib.sha256(_stable_dump(tree).encode("utf-8")).hexdigest()


def python_ast_hash(content: str, lang: str) -> Optional[str]:
    """The AST hash of a Python region, or None when it is not Python or does not parse.

    Only a hash from here means "the same code up to comments, formatting and
    local renames". Everything else gets the token hash below, which knows
    comments, strings and which whitespace matters, but nothing about
    meaning: a rename there is a change.
    """
    if lang.lower().lstrip(".") not in ("py", "python"):
        return None
    return _normalized_ast_digest(content)


@dataclass(frozen=True)
class _TokenRules:
    line_comments: Tuple[str, ...] = ("//",)
    block_comments: Tuple[Tuple[str, str], ...] = (("/*", "*/"),)
    quotes: Tuple[str, ...] = ('"', "'")
    newlines: str = "never"  # "never", "always", or "directives" (C preprocessor lines)
    spaces: bool = False  # whitespace between tokens on a line matters (shell)
    indentation: bool = False  # leading whitespace matters (Python-like)
    line_start_comments: Tuple[str, ...] = ()  # comments only as the first thing on a line (Dockerfile)
    heredocs: bool = False  # `<<EOF` to the line `EOF` is one string (shell, Dockerfile, Terraform)
    block_scalars: bool = False  # `key: |` and the lines indented under it are one string (YAML)
    multiline_quotes: bool = False  # '...' and "..." may span lines (shell, SQL, Lisp)
    raw_strings: Tuple[str, ...] = ()  # patterns of the language's other string literals


# String literals that span lines and that the quotes above do not describe.
# Read as code, a `//` or `#` line inside one was dropped as a comment.
_CPP_RAW_STRING = r'(?:u8|[uUL])?R"(?P<cppd>[^()\\\s"]{0,16})\(.*?\)(?P=cppd)"'
_CS_VERBATIM_STRING = r'(?:\$@|@\$?)"(?:[^"]|"")*"'
_RUST_RAW_STRING = r'b?r(?P<rsh>#*)".*?"(?P=rsh)'

_C_LIKE = _TokenRules(newlines="directives")
_CPP_LIKE = _TokenRules(newlines="directives", raw_strings=(_CPP_RAW_STRING,))
_C_LIKE_BACKTICK = _TokenRules(quotes=('"', "'", "`"), newlines="directives")
_PYTHON_LIKE = _TokenRules(line_comments=("#",), block_comments=(), quotes=('"""', "'''", '"', "'"),
                           newlines="always", indentation=True)
# '#' is a comment only where the language says so. The old fallback dropped
# everything from '#' in every language: C preprocessor lines, Rust
# attributes, JS private fields and ARM immediates all hashed as nothing.
_TOKEN_RULES: Dict[str, _TokenRules] = {
    **{ext: _C_LIKE for ext in ("c", "sol", "v", "sv", "sac", "proto")},
    **{ext: _CPP_LIKE for ext in ("cpp", "cc", "cxx", "h", "hpp")},
    "rs": _TokenRules(newlines="directives", raw_strings=(_RUST_RAW_STRING,)),
    "java": _TokenRules(quotes=('"""', '"', "'"), newlines="directives"),
    "cs": _TokenRules(quotes=('"""', '"', "'"), newlines="directives", raw_strings=(_CS_VERBATIM_STRING,)),
    **{ext: _C_LIKE_BACKTICK for ext in ("js", "ts", "jsx", "tsx", "go")},
    **{ext: _PYTHON_LIKE for ext in ("py", "python", "mojo", "🔥")},
    **{ext: _TokenRules(line_comments=("#",), block_comments=(), newlines="always", spaces=True, heredocs=True,
                        multiline_quotes=True)
       for ext in ("sh", "bash")},
    **{ext: _TokenRules(line_comments=(";",), block_comments=(("#|", "|#"),), quotes=('"',), multiline_quotes=True)
       for ext in ("scm", "ss", "lisp", "clj")},
    **{ext: _TokenRules(line_comments=(";",), block_comments=(), quotes=('"',), newlines="always")
       for ext in ("ll", "llvm")},
    **{ext: _TokenRules(line_comments=(";", "//"), newlines="always") for ext in ("s", "asm")},
    "apl": _TokenRules(line_comments=("⍝",), block_comments=(), quotes=("'",), newlines="always"),
    "ijs": _TokenRules(line_comments=("NB.",), block_comments=(), quotes=("'",), newlines="always"),
    **{ext: _TokenRules(quotes=('"""', '"', "'"), newlines="directives") for ext in ("kt", "kts", "swift", "scala")},
    # YAML: `key: v` is a mapping and `key:v` a string, and nesting is
    # indentation, so both kinds of whitespace count. A '#' line inside a
    # block scalar is part of the string, not a comment.
    **{ext: _TokenRules(line_comments=("#",), block_comments=(), newlines="always", spaces=True, indentation=True,
                        block_scalars=True)
       for ext in ("yaml", "yml")},
    "toml": _TokenRules(line_comments=("#",), block_comments=(), quotes=('"""', "'''", '"', "'"), newlines="always"),
    **{ext: _TokenRules(line_comments=("#", "//"), newlines="always", heredocs=True) for ext in ("tf", "tfvars", "hcl")},
    "sql": _TokenRules(line_comments=("--",), multiline_quotes=True),
    # Make: a recipe line must start with a tab, and recipes are shell.
    "make": _TokenRules(line_comments=("#",), block_comments=(), newlines="always", spaces=True, indentation=True),
    # Dockerfile: '#' is a comment only at the start of a line; `RUN echo #x`
    # passes "#x" on.
    "dockerfile": _TokenRules(line_comments=(), line_start_comments=("#",), block_comments=(),
                              newlines="always", spaces=True, heredocs=True),
}


@functools.lru_cache(maxsize=None)
def _token_scanner(rules: _TokenRules) -> "re.Pattern[str]":
    parts = [r"(?P<nl>\n)"]
    for marker in rules.line_start_comments:
        parts.append(rf"(?P<line{len(parts)}>(?<![^\n])[ \t]*{re.escape(marker)}[^\n]*)")
    parts.append(r"(?P<ws>[^\S\n]+)")
    # The bodies below are data: read line by line, a '#' line in them was
    # dropped as a comment, and a change to it passed.
    if rules.heredocs:
        # From `<<EOF` (or <<-, <<'EOF') to the line holding only EOF.
        parts.append(r"(?P<heredoc>(?<!<)<<-?(?!<)[ \t]*(?P<hq>['\"]?)(?P<hw>[A-Za-z_]\w*)(?P=hq)[^\n]*\n"
                     r"(?:.*?\n)??[ \t]*(?P=hw)(?=[ \t]*(?:\n|\Z)))")
    if rules.block_scalars:
        # `|` or `>` ending a line, and every line indented under it.
        parts.append(r"(?P<scalar>(?<=[ \t])[|>][-+0-9]*[ \t]*(?:#[^\n]*)?(?:\n[ \t]*(?=\n))*"
                     r"\n(?P<indent>[ \t]+)[^\n]*(?:\n(?:[ \t]*\n)*(?P=indent)[^\n]*)*)")
    for pattern in rules.raw_strings:
        parts.append(rf"(?P<str{len(parts)}>{pattern})")
    for open_, close in rules.block_comments:
        parts.append(rf"(?P<block{len(parts)}>{re.escape(open_)}.*?{re.escape(close)})")
    for marker in rules.line_comments:
        # A comment marker made of letters ('NB.') or '#' in a shell only
        # starts a comment at the beginning of a word: `$#`, `${#x}`.
        guard = r"(?<!\S)" if rules.spaces or marker[0].isalpha() else ""
        parts.append(rf"(?P<line{len(parts)}>{guard}{re.escape(marker)}[^\n]*)")
    for quote in rules.quotes:
        q = re.escape(quote)
        if len(quote) == 3:
            parts.append(rf"(?P<str{len(parts)}>{q}.*?{q})")
        elif quote == "`" or rules.multiline_quotes:
            parts.append(rf"(?P<str{len(parts)}>{q}(?:\\.|[^\\{q}])*{q})")
        else:
            parts.append(rf"(?P<str{len(parts)}>{q}(?:\\.|[^\\{q}\n])*{q})")
    parts += [r"(?P<word>\w+)", r"(?P<punct>[^\w\s])"]
    return re.compile("|".join(parts), re.DOTALL)


def _token_fallback_digest(content: str, lang: str) -> str:
    """Hashes the code's tokens: comments dropped, strings kept whole, and
    whitespace kept wherever the language gives it meaning.

    The old fallback deleted everything from '#', '//' or ';' and then joined
    the remaining tokens with nothing between them, so `#if 0`, a URL in a
    string, `if (ok);` and `rm -rf / tmp` all hashed like the original.
    """
    rules = _TOKEN_RULES.get(lang, _C_LIKE)
    text = _dedent_region(content) if rules.indentation else content.replace("\r\n", "\n")
    out: List[str] = []
    line_start = True  # no token on this line yet
    indent = ""  # leading whitespace of this line
    spaced = False  # whitespace or a comment since the last token
    directive = False  # this line is a preprocessor line (or continues one)
    last = ""  # last token on this line
    for match in _token_scanner(rules).finditer(text):
        kind, token = match.lastgroup or "", match.group()
        if kind.startswith(("block", "line")):
            spaced = True
        elif kind == "ws":
            if line_start:
                indent += token
            spaced = True
        elif kind == "nl":
            if not line_start and (rules.newlines == "always" or (rules.newlines == "directives" and directive)):
                out.append("\n")
            # A preprocessor line ending in a backslash continues on the next.
            directive = directive and last == "\\"
            line_start, indent, spaced, last = True, "", False, ""
        else:
            if line_start:
                if rules.indentation:
                    out.append(f"<indent {indent}>")
                directive = directive or token == "#"
            out.append(f" {token}" if spaced and rules.spaces else token)
            line_start, spaced, last = False, False, token
    return hashlib.sha256("\x00".join(out).encode("utf-8")).hexdigest()


def compute_ast_hash(content: str, lang: str = "py") -> str:
    """Computes Smart Syntax Lock AST Hash (alpha-renaming, comments/formatting ignored)."""
    lang = lang.lower().lstrip(".")
    digest = None
    if lang in ("py", "python"):
        digest = python_ast_hash(content, lang)
    elif lang in ("mojo", "🔥"):
        digest = _normalized_ast_digest(_mojo_to_python(content))
    elif lang in TREE_SITTER_LANGS:
        digest = tree_sitter_hash(content, lang)
    if digest is not None:
        return digest
    return _token_fallback_digest(content, lang)


def structural_hash(content: str, lang: str) -> Optional[str]:
    """A hash that proves "the same code up to comments, formatting and local
    renames" -- Python's AST, or tree-sitter's for Go, JS, TS and Rust -- or
    None when the region is in another language or does not parse."""
    lang = lang.lower().lstrip(".")
    if lang in ("py", "python"):
        return python_ast_hash(content, lang)
    if lang in TREE_SITTER_LANGS:
        return tree_sitter_hash(content, lang)
    return None


class LockDatabaseError(Exception):
    """Raised when keepout.json exists but cannot be used as a lock record."""
    pass


def validate_locks_db(data: Any, db_path: Path) -> None:
    """Raises LockDatabaseError unless data has the shape `keepout init` writes."""
    if not isinstance(data, dict):
        raise LockDatabaseError(f"{db_path}: expected a JSON object, found {type(data).__name__}.")
    locks = data.get("locks")
    if not isinstance(locks, dict):
        raise LockDatabaseError(f"{db_path}: 'locks' is missing or is not an object.")
    for key, entry in locks.items():
        if not isinstance(entry, dict):
            raise LockDatabaseError(f"{db_path}: entry '{key}' is not an object.")
        if entry.get("mode") not in KNOWN_MODES:
            raise LockDatabaseError(
                f"{db_path}: entry '{key}' has mode {entry.get('mode')!r}; "
                f"expected one of {sorted(KNOWN_MODES)}."
            )
        for name in ("strict_hash", "ast_hash", "original_code"):
            if not isinstance(entry.get(name), str):
                raise LockDatabaseError(f"{db_path}: entry '{key}' has no '{name}'.")
        # original_code is executed by a logic lock. Recorded by init it
        # always hashes to strict_hash; anything else was edited after init.
        if compute_strict_hash(entry["original_code"]) != entry["strict_hash"]:
            raise LockDatabaseError(
                f"{db_path}: entry '{key}' has an original_code that does not match its "
                f"strict_hash, so it was changed after 'keepout init' recorded it."
            )
        if not isinstance(entry.get("cached_counterexamples", []), list):
            raise LockDatabaseError(f"{db_path}: entry '{key}' has a 'cached_counterexamples' that is not a list.")


def load_locks_db(db_path: Path) -> Dict[str, Any]:
    """Loads keepout.json database.

    A missing file is an empty database. A file that is present but cannot be
    read, or does not have the shape `keepout init` writes, raises
    LockDatabaseError. It used to be read as empty, which made every lock in
    the source look unregistered -- and an unregistered lock was only a
    warning, so `{}` or a truncated file made every check pass.
    """
    if not db_path.exists():
        return {"version": VERSION, "locks": {}}
    try:
        with open(db_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as err:
        raise LockDatabaseError(f"{db_path}: cannot be read: {err}") from err
    validate_locks_db(data, db_path)
    return data


def save_locks_db(db_path: Path, db_data: Dict[str, Any]) -> None:
    """Saves keepout.json database atomically."""
    tmp_path = db_path.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(db_data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    tmp_path.replace(db_path)


def make_lock_key(rel_file_path: str, lock_id: str) -> str:
    """Generates lock key e.g. 'src/main.c#lock_0' or 'src/main.c#calc' for name="calc"."""
    return f"{rel_file_path}#{lock_id}"


def sync_blocks_to_db(db_path: Path, blocks: List[LockBlock], root_dir: Path) -> Dict[str, Any]:
    """Updates keepout.json with LockBlocks while preserving cached counterexamples."""
    db_data = load_locks_db(db_path)
    existing_locks = db_data.get("locks", {})
    new_locks: Dict[str, Any] = {}

    for block in blocks:
        try:
            rel_path = block.file_path.relative_to(root_dir).as_posix()
        except ValueError:
            rel_path = block.file_path.as_posix()

        key = make_lock_key(rel_path, block.lock_id)
        content_hash = compute_strict_hash(block.content)
        ext = language_of(block.file_path)
        ast_hash = compute_ast_hash(block.content, lang=ext)

        cached_ces = existing_locks.get(key, {}).get("cached_counterexamples", [])

        new_locks[key] = {
            "file_path": rel_path,
            "lock_index": block.lock_index,
            "lock_id": block.lock_id,
            "mode": block.mode,
            "strict_hash": content_hash,
            "ast_hash": ast_hash,
            "original_code": block.content,
            "cached_counterexamples": cached_ces,
            "target_symbol": block.target_symbol,
            # Recorded so that the same reason cannot unlock the next change.
            "unlock_reason": block.unlock_reason,
            "start_line": block.start_line,
            "end_line": block.end_line,
        }

    db_data["version"] = VERSION
    db_data["locks"] = new_locks
    save_locks_db(db_path, db_data)
    return db_data




# =====================================================================
# 3. Deterministic Property-Based Testing (PBT) Engine with Counterexample Caching
# =====================================================================

@dataclass
class EquivalenceResult:
    is_equivalent: bool
    status_str: str  # "pbt_pass", "pbt_fail", "pbt_unverifiable"
    message: str
    counterexample: Optional[Dict[str, Any]] = None


PBT_LANGS = ("py", "python", "mojo", "🔥")
# A function the original cannot finish on a few inputs is skipped on those;
# past this many it is too slow to test in this engine at all.
MAX_ORIGINAL_TIMEOUTS = 5
_MODULE_CODE = "<module-level code>"
# The module names the two versions of a region are executed under. A class
# the region defines exists once in each, so Plan.PRO from the original is
# not Plan.PRO of the modified version; values of such classes are compared
# by name and content, and enum arguments are handed over by name.
_REGION_MODULES = ("keepout_pbt_original", "keepout_pbt_modified")


class _CallTimeout(BaseException):
    """Raised inside a call that ran past its limit. A BaseException, so the
    region's own `except Exception` cannot swallow it."""


def _raise_call_timeout(signum, frame):
    raise _CallTimeout()


Outcome = Tuple[str, Any, str, Any]  # kind, value or exception type, detail, arguments after


def _call(func, args: tuple, kwargs: dict, limit: float) -> Outcome:
    """One call, as (kind, value-or-exception-type, detail, arguments after).

    Each call gets its own copy of the arguments, so what a function does to
    them -- appending to a list it was handed -- is compared as well.
    """
    args, kwargs = copy.deepcopy(args), copy.deepcopy(kwargs)
    timer = bool(limit) and hasattr(signal, "setitimer")
    try:
        if timer:
            signal.setitimer(signal.ITIMER_REAL, limit)
        try:
            return ("returned", func(*args, **kwargs), "", (args, kwargs))
        finally:
            if timer:
                signal.setitimer(signal.ITIMER_REAL, 0)
    except _CallTimeout:
        return ("timeout", None, "", None)
    except KeyboardInterrupt:
        raise
    except BaseException as err:
        # SystemExit too: a region that exits must not end the check.
        module = type(err).__module__
        kind = f"{'<region>' if module in _REGION_MODULES else module}.{type(err).__qualname__}"
        return ("raised", kind, f"{type(err).__name__}: {err}", (args, kwargs))


def _from_region(cls: type) -> bool:
    return getattr(cls, "__module__", None) in _REGION_MODULES


def _to_modified(value: Any, ns_b: Dict[str, Any]) -> Any:
    """An argument for the modified version: enum members of a class the
    region defines become the same-named member of its own class."""
    if isinstance(value, enum.Enum) and _from_region(type(value)):
        cls_b = ns_b.get(type(value).__name__)
        if isinstance(cls_b, type) and issubclass(cls_b, enum.Enum) and value.name in cls_b.__members__:
            return cls_b[value.name]
        return value
    if isinstance(value, (list, tuple, set, frozenset)):
        return type(value)(_to_modified(v, ns_b) for v in value)
    if isinstance(value, dict):
        return {_to_modified(k, ns_b): _to_modified(v, ns_b) for k, v in value.items()}
    return value


def _equal(x: Any, y: Any) -> bool:
    """Equal values of the same type; NaN equals NaN; instances of a class
    the region defines compare by class name and content."""
    if type(x) is not type(y):
        tx, ty = type(x), type(y)
        if not (_from_region(tx) and _from_region(ty) and tx.__qualname__ == ty.__qualname__):
            return False
        if isinstance(x, enum.Enum):
            return x.name == y.name and _equal(x.value, y.value)
        if hasattr(x, "__dict__") and hasattr(y, "__dict__"):
            return _equal(vars(x), vars(y))
        try:
            return repr(x) == repr(y)
        except Exception:
            return False
    if isinstance(x, float) and x != x and y != y:
        return True
    if isinstance(x, (list, tuple)):
        return len(x) == len(y) and all(_equal(a, b) for a, b in zip(x, y))
    if isinstance(x, dict):
        return x.keys() == y.keys() and all(_equal(x[k], y[k]) for k in x)
    try:
        if bool(x == y):
            return True
    except Exception:
        pass
    try:
        text = repr(x)
        return "nan" in text and text == repr(y)
    except Exception:
        return False


def _same(a: Outcome, b: Outcome) -> bool:
    """Same outcome: both returned equal values, or both raised the same
    exception type, or both ran out of time -- and left their arguments in
    the same state."""
    if a[0] != b[0]:
        return False
    if a[0] == "timeout":
        return True
    if a[0] == "raised" and a[1] != b[1]:
        return False
    if a[0] == "returned" and not _equal(a[1], b[1]):
        return False
    return _equal(a[3], b[3])


def _short(text: str, limit: int = 200) -> str:
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _describe(outcome: Outcome) -> str:
    kind, value, detail, _ = outcome
    if kind == "raised":
        return _short(f"raises {detail}")
    if kind == "timeout":
        return "did not finish within the time limit"
    try:
        return _short(repr(value))
    except Exception as err:
        return f"<unprintable {type(value).__name__}: {err}>"


def _format_call(name: str, args: tuple, kwargs: dict) -> str:
    parts = [repr(a) for a in args] + [f"{k}={v!r}" for k, v in kwargs.items()]
    return _short(f"{name}({', '.join(parts)})", 300)


_NOT_JSON = object()


def _cache_entry(name: str, args: tuple, kwargs: dict, single: bool) -> Any:
    """What keepout.json stores for a counterexample: the bare value for a
    one-argument function (the format before 0.3.0), otherwise the call.
    _NOT_JSON when it cannot be stored: returning None for that cached a
    null, which then replayed as f(None) -- a call nobody had found."""
    entry = args[0] if single and len(args) == 1 and not kwargs else {"function": name, "args": list(args), "kwargs": kwargs}
    try:
        json.dumps(entry)
        return entry
    except (TypeError, ValueError):
        return _NOT_JSON


def _cached_calls(cached: List[Any], name: str, single: bool) -> List[Tuple[tuple, dict]]:
    calls = []
    for entry in cached:
        if isinstance(entry, dict) and "args" in entry:
            if entry.get("function") in (None, name) and isinstance(entry["args"], list):
                calls.append((tuple(entry["args"]), dict(entry.get("kwargs") or {})))
        elif single:
            calls.append(((entry,), {}))
    return calls


def _changed_definitions(tree_a: ast.Module, tree_b: ast.Module) -> Set[str]:
    """Top-level functions whose definition differs beyond comments,
    formatting and local renames, plus _MODULE_CODE if anything else at
    module level does."""
    def digests(tree):
        defs: Dict[str, str] = {}
        rest: List[str] = []
        for node in tree.body:
            single = ast.Module(body=[copy.deepcopy(node)], type_ignores=[])
            AstVariableNormalizer().visit(single)
            if isinstance(node, ast.FunctionDef):
                defs[node.name] = ast.dump(single)
            else:
                rest.append(ast.dump(single))
        return defs, rest

    defs_a, rest_a = digests(tree_a)
    defs_b, rest_b = digests(tree_b)
    changed = {name for name in defs_a if defs_a[name] != defs_b.get(name)}
    if rest_a != rest_b:
        changed.add(_MODULE_CODE)
    return changed


def _result(status: str, message: str, counterexample: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {"status": status, "message": message, "counterexample": counterexample}


def _single_positional(func) -> bool:
    params = [p for p in inspect.signature(func).parameters.values()
              if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
    return len(params) == 1 and params[0].kind != params[0].KEYWORD_ONLY


def _compare_regions(
    code_a: str,
    code_b: str,
    lang: str,
    num_samples: int,
    seed: int,
    cached_counterexamples: List[Any],
    per_call_timeout: float,
) -> Dict[str, Any]:
    """The comparison itself. Runs in the child process started by
    property_based_test_equivalence; returns only plain data."""
    def to_python(code):
        code = _dedent_region(code)
        return _mojo_to_python(code) if lang in ("mojo", "🔥") else code

    # One namespace per version, as a module has: the functions see the
    # region's constants, helpers and imports, and can call themselves. With
    # separate globals and locals they could not, so a recursive function
    # was compared only on its base case.
    try:
        tree_a = ast.parse(to_python(code_a))
        ns_a: Dict[str, Any] = {"__name__": "keepout_pbt_original"}
        exec(compile(tree_a, "<locked region: original>", "exec"), ns_a)
    except BaseException as err:
        return _result("pbt_unverifiable", (
            f"🔍 Nothing was verified: the recorded original region could not be run.\n"
            f"  {type(err).__name__}: {err}"
        ))
    try:
        tree_b = ast.parse(to_python(code_b))
        ns_b: Dict[str, Any] = {"__name__": "keepout_pbt_modified"}
        exec(compile(tree_b, "<locked region: modified>", "exec"), ns_b)
    except BaseException as err:
        return _result("pbt_fail", (
            f"🚨 The modified region no longer runs.\n  {type(err).__name__}: {err}"
        ))

    # Every top-level function is compared. Taking the first callable found
    # meant a helper defined first, or a function imported at the top, was
    # the only thing tested -- the function the lock was for went unchecked.
    names = list(dict.fromkeys(n.name for n in tree_a.body if isinstance(n, ast.FunctionDef)))
    if not names:
        return _result("pbt_unverifiable", (
            "🔍 Nothing was verified: the region defines no top-level function to call. "
            "Use [LOCK: ast] or [LOCK: strict] for it."
        ))

    # Arguments come from each parameter's type hint (int where there is
    # none). Until 0.3.0 every function got exactly one int, so a function of
    # two arguments, or of a string, raised TypeError on every call.
    literals = mine_literals([tree_a, tree_b])
    plans: Dict[str, Tuple[List[Tuple[tuple, dict]], bool]] = {}
    first_error: Dict[str, str] = {}
    for name in names:
        func_a, func_b = ns_a.get(name), ns_b.get(name)
        if not callable(func_a):
            continue
        if not callable(func_b):
            return _result("pbt_fail", f"🚨 `{name}` is no longer defined as a function by the modified region.")
        try:
            plans[name] = (argument_sets(func_a, ns_a, literals, num_samples, seed), _single_positional(func_a))
        except NoStrategy as err:
            first_error[name] = f"no input generator for parameter {err}"
        except Exception as err:
            # From 3.14 annotations are evaluated when the signature is read,
            # so `acct: Account` with no Account in the region raises
            # NameError here. Uncaught, it ended the comparison of every
            # other function in the region.
            first_error[name] = f"its signature cannot be read: {type(err).__name__}: {err}"

    returned = {name: 0 for name in names}
    compared = 0
    original_timeouts = 0
    for phase in ("cached", "generated"):
        for name, (generated, single) in plans.items():
            func_a, func_b = ns_a[name], ns_b[name]
            calls = _cached_calls(cached_counterexamples, name, single) if phase == "cached" else generated
            for args, kwargs in calls:
                out_a = _call(func_a, args, kwargs, per_call_timeout)
                if out_a[0] == "timeout":
                    original_timeouts += 1
                    if original_timeouts > MAX_ORIGINAL_TIMEOUTS:
                        return _result("pbt_unverifiable", (
                            f"🔍 Nothing was verified: the original `{name}` did not finish within "
                            f"{per_call_timeout}s on {original_timeouts} inputs, so it is too slow "
                            f"for this engine. Use [LOCK: ast] for it."
                        ))
                    continue
                out_b = _call(func_b, _to_modified(args, ns_b), _to_modified(kwargs, ns_b), per_call_timeout)
                compared += 1
                # Only generated calls show the function was observed. A
                # cached input is read from keepout.json, which can be
                # edited: one planted input the original returns on made a
                # function no generated call reaches pass instead of being
                # reported unverifiable.
                if out_a[0] == "returned":
                    if phase == "generated":
                        returned[name] += 1
                elif name not in first_error:
                    first_error[name] = out_a[2]
                if _same(out_a, out_b):
                    continue
                expected, actual = _describe(out_a), _describe(out_b)
                call = _format_call(name, args, kwargs)
                lines = [
                    "🚨 Instant Regression Detected (Cached Counterexample)! Mismatch found:"
                    if phase == "cached" else
                    "🚨 Logic Mismatch Detected (Deterministic PBT)! Counterexample found:",
                    f"  Function: {name}",
                    (f"  {'Cached Input' if phase == 'cached' else 'Input Parameter'}: {args[0]!r}"
                     if single and len(args) == 1 and not kwargs else f"  Call: {call}"),
                    f"  Expected Output (Original): {expected}",
                    f"  Actual Output (Modified): {actual}",
                ]
                if out_a[0] == out_b[0] != "timeout" and expected == actual:
                    lines.append(f"  Arguments after the call (Original): {_short(repr(out_a[3]))}")
                    lines.append(f"  Arguments after the call (Modified): {_short(repr(out_b[3]))}")
                counterexample = {"function": name, "output_a": expected, "output_b": actual}
                entry = _cache_entry(name, args, kwargs, single)
                if entry is not _NOT_JSON:
                    counterexample["input"] = entry
                return _result("pbt_fail", "\n".join(lines), counterexample)

    # A function the original never returned from was never really observed.
    # That is only acceptable when nothing it depends on in the region changed.
    changed = _changed_definitions(tree_a, tree_b)
    never_returned = [name for name in names if returned[name] == 0 and callable(ns_a.get(name))]
    unverified = [name for name in never_returned if name in changed or _MODULE_CODE in changed]
    if unverified:
        details = "\n".join(
            f"  `{name}`: {first_error.get(name, 'no call returned')}" for name in unverified
        )
        return _result("pbt_unverifiable", (
            f"🔍 Nothing was verified for {', '.join(f'`{n}`' for n in unverified)}: no generated call "
            f"to the original returned, so the two versions were never compared on a result.\n{details}\n"
            f"  Arguments are generated from each parameter's type hint (int where there is none): "
            f"int, float, bool, str, bytes, None, Optional/Union, Literal, Enum, Decimal, date, "
            f"datetime, and list/tuple/set/dict of those. Annotate the parameters, or use "
            f"[LOCK: ast] for a function these cannot reach.\n"
            f"  Reporting a pass here would be worse than having no lock: an absent check is "
            f"visible and a check that cannot fail is not."
        ))

    verified = [name for name in names if returned[name] > 0]
    skipped = [name for name in never_returned if name not in unverified]
    note = f" Not callable here but unchanged: {', '.join(skipped)}." if skipped else ""
    return _result("pbt_pass", (
        f"✨ Passed Deterministic PBT: {', '.join(verified)} matched on {compared} reproducible calls "
        f"(seed={seed}); return values, exceptions and changes to the arguments compared.{note}"
    ))


def _pbt_child_main() -> None:
    """Entry point of the child process (see property_based_test_equivalence).

    Reads the job as JSON on stdin and writes the result as JSON to the
    original stdout. Everything the locked code prints goes to /dev/null.
    """
    payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    result_fd = os.dup(1)
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    if hasattr(signal, "setitimer"):
        signal.signal(signal.SIGALRM, _raise_call_timeout)
    try:
        result = _compare_regions(**payload)
    except BaseException as err:
        result = _result("pbt_unverifiable", (
            f"🔍 Nothing was verified: the test process failed.\n  {type(err).__name__}: {err}"
        ))
    with os.fdopen(result_fd, "w", encoding="utf-8") as out:
        json.dump(result, out, default=repr)
    # The region may have left threads running; they must not keep the
    # process, and the check, alive.
    os._exit(0)


_CHILD_BOOTSTRAP = (
    "import sys; sys.path.insert(0, {path!r}); "
    "from keepout.core import _pbt_child_main; _pbt_child_main()"
)


def _stop_process_tree(proc: subprocess.Popen) -> None:
    """Stops the child and everything the locked code started in its session.

    The group is killed even when the child has already exited: returning
    early then left processes the region had started (a module-level
    Popen) running after the check.
    """
    if hasattr(os, "killpg"):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def property_based_test_equivalence(
    code_a: str,
    code_b: str,
    lang: str = "py",
    num_samples: int = 10000,
    seed: int = 42,
    cached_counterexamples: Optional[List[Any]] = None,
    per_call_timeout: float = 1.0,
    time_budget: float = 60.0,
) -> EquivalenceResult:
    """
    Executes Deterministic Property-Based Testing (PBT) across 10,000+ reproducible inputs.
    - Fixes random seed to guarantee 100% deterministic, zero-flaky CI runs.
    - Prioritizes cached counterexamples first for instant regression detection.
    - Runs the locked code in a separate Python process, with a limit per
      call and for the whole run: it executes whatever the region contains,
      and a region that called sys.exit(0) used to end the check with
      exit status 0, every lock after it unchecked.
    """
    lang = lang.lower().lstrip(".")
    if lang not in PBT_LANGS:
        return EquivalenceResult(
            is_equivalent=False,
            status_str="pbt_unverifiable",
            message=(
                f"🔍 Nothing was verified: no property-based engine exists for "
                f"'{lang}'. Only Python and Mojo regions can be checked this way; "
                f"use [LOCK: ast] or [LOCK: strict] for the rest."
            ),
        )

    payload = json.dumps({
        "code_a": code_a,
        "code_b": code_b,
        "lang": lang,
        "num_samples": num_samples,
        "seed": seed,
        "cached_counterexamples": list(cached_counterexamples or []),
        "per_call_timeout": per_call_timeout,
    })
    package_parent = str(Path(__file__).resolve().parent.parent)
    proc = subprocess.Popen(
        [sys.executable, "-c", _CHILD_BOOTSTRAP.format(path=package_parent)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    reason = None
    try:
        out, err = proc.communicate(payload.encode("utf-8"), timeout=time_budget)
    except subprocess.TimeoutExpired:
        reason = f"the run did not finish within {time_budget}s and was stopped"
    finally:
        _stop_process_tree(proc)

    result = None
    if reason is None:
        try:
            result = json.loads(out.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            tail = err.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
            reason = (
                f"the test process ended without a result (exit code {proc.returncode}); "
                f"the region may call os._exit or crash the interpreter. {tail[0]}"
            ).rstrip()

    if result is None:
        return EquivalenceResult(
            is_equivalent=False,
            status_str="pbt_unverifiable",
            message=f"🔍 Nothing was verified: {reason}.",
        )

    return EquivalenceResult(
        is_equivalent=result["status"] == "pbt_pass",
        status_str=result["status"],
        message=result["message"],
        counterexample=result["counterexample"],
    )
