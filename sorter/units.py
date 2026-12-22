"""sorter.units -- Python AST unit extraction.

Extracts classes, module-level functions, and methods (including nested
classes and definitions inside module/class-level control flow) from Python
source. Functions and methods nested inside another function are not
extracted. Every unit carries its exact source slice, exact SHA-256, a
comment/formatting-insensitive normalized SHA-256, and a token count.

Stdlib only.
"""
from __future__ import annotations

import ast
import hashlib
import io
import tokenize
from dataclasses import dataclass

IGNORED_TOKEN_TYPES = frozenset(
    {
        tokenize.ENCODING,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.COMMENT,
        tokenize.ENDMARKER,
    }
)


@dataclass(frozen=True)
class Unit:
    kind: str  # "class" | "function" | "method"
    name: str
    qualname: str
    start_line: int
    end_line: int
    source: str
    source_sha256: str
    normalized_sha256: str
    token_count: int
    is_async: bool = False


def code_tokens(source: str) -> list[str]:
    """Return significant Python tokens, dropping comments and layout tokens."""
    tokens: list[str] = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type in IGNORED_TOKEN_TYPES:
            continue
        tokens.append(tok.string)
    return tokens


def hash_tokens(tokens: list[str]) -> str:
    """Hash a token sequence with length-prefixed UTF-8 tokens."""
    digest = hashlib.sha256()
    for tok in tokens:
        raw = tok.encode("utf-8")
        digest.update(len(raw).to_bytes(4, "big"))
        digest.update(raw)
    return digest.hexdigest()


def _definition_start_line(node: ast.AST) -> int:
    start = getattr(node, "lineno", 1)
    for decorator in getattr(node, "decorator_list", []):
        line = getattr(decorator, "lineno", None)
        if line is not None and line < start:
            start = line
    return start


def _make_unit(
    node: ast.AST,
    kind: str,
    qualname: str,
    lines: list[str],
) -> Unit:
    start_line = _definition_start_line(node)
    end_line = getattr(node, "end_lineno", None) or getattr(node, "lineno", start_line)
    source = "".join(lines[start_line - 1 : end_line])
    tokens = code_tokens(source)
    return Unit(
        kind=kind,
        name=node.name,
        qualname=qualname,
        start_line=start_line,
        end_line=end_line,
        source=source,
        source_sha256=hashlib.sha256(source.encode("utf-8")).hexdigest(),
        normalized_sha256=hash_tokens(tokens),
        token_count=len(tokens),
        is_async=isinstance(node, ast.AsyncFunctionDef),
    )


def _nested_statement_lists(node: ast.AST) -> list[list[ast.stmt]]:
    """Find statement bodies reachable from a non-definition statement."""
    bodies: list[list[ast.stmt]] = []
    for attr in ("body", "orelse", "finalbody"):
        value = getattr(node, attr, None)
        if isinstance(value, list):
            stmts = [item for item in value if isinstance(item, ast.stmt)]
            if stmts:
                bodies.append(stmts)

    handlers = getattr(node, "handlers", None)
    if isinstance(handlers, list):
        for handler in handlers:
            body = getattr(handler, "body", None)
            if isinstance(body, list):
                stmts = [item for item in body if isinstance(item, ast.stmt)]
                if stmts:
                    bodies.append(stmts)

    cases = getattr(node, "cases", None)
    if isinstance(cases, list):
        for case in cases:
            body = getattr(case, "body", None)
            if isinstance(body, list):
                stmts = [item for item in body if isinstance(item, ast.stmt)]
                if stmts:
                    bodies.append(stmts)
    return bodies


def _collect_units(
    body: list[ast.stmt],
    prefix: str,
    in_class: bool,
    lines: list[str],
    out: list[Unit],
) -> None:
    for node in body:
        if isinstance(node, ast.ClassDef):
            qualname = f"{prefix}.{node.name}" if prefix else node.name
            out.append(_make_unit(node, "class", qualname, lines))
            _collect_units(node.body, qualname, True, lines, out)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qualname = f"{prefix}.{node.name}" if prefix else node.name
            kind = "method" if in_class else "function"
            out.append(_make_unit(node, kind, qualname, lines))
            # Nested functions inside another function are not separate units.
        else:
            for nested_body in _nested_statement_lists(node):
                _collect_units(nested_body, prefix, in_class, lines, out)


def extract_units(source: str, filename: str = "<string>") -> list[Unit]:
    """Parse Python source and return class/function/method units in source order.

    Raises SyntaxError (or ValueError for null bytes) when the source cannot
    be parsed.
    """
    tree = ast.parse(source, filename=filename)
    lines = source.splitlines(keepends=True)
    units: list[Unit] = []
    _collect_units(tree.body, "", False, lines, units)
    return units
