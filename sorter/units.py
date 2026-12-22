"""sorter.units -- Python AST unit extraction.

Extracts classes, module-level functions, and methods (including nested
classes and definitions inside module/class-level control flow) from Python
source. Functions and methods nested inside another function are not
extracted. Every unit carries its exact source slice, exact SHA-256, a
comment/formatting-insensitive normalized SHA-256, and a token count.

Also extracts references for dependency closure: file-level and local
imports, call targets, and class base names. Import aliases and relative
imports are expanded to dotted target names where possible.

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


@dataclass(frozen=True)
class UnitRef:
    """One import, call, or base reference found in a Python file."""

    owner_qualname: str | None  # None means file-level (module scope)
    kind: str  # "import" | "call" | "base"
    target_name: str
    line: int


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted_name(node.value)
        if base:
            return f"{base}.{node.attr}"
        return None
    if isinstance(node, ast.Subscript):
        return _dotted_name(node.value)
    return None


def _apply_aliases(name: str, aliases: dict[str, str]) -> str:
    head, sep, rest = name.partition(".")
    mapped = aliases.get(head)
    if mapped is None:
        return name
    return f"{mapped}{sep}{rest}" if rest else mapped


def _relative_base(filename: str, level: int) -> str | None:
    """Return the dotted package path for a relative import level."""
    normalized = filename.replace("\\", "/")
    parent = normalized.rsplit("/", 1)[0] if "/" in normalized else ""
    parts = [part for part in parent.split("/") if part and part not in (".", "..")]
    if level < 1 or level > len(parts):
        return None
    return ".".join(parts[: len(parts) - level + 1])


def _import_targets(
    imports: list[ast.AST], filename: str
) -> tuple[list[tuple[str, int]], dict[str, str]]:
    targets: list[tuple[str, int]] = []
    aliases: dict[str, str] = {}
    for node in imports:
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.append((alias.name, node.lineno))
                bound = alias.asname or alias.name.split(".", 1)[0]
                aliases[bound] = alias.name if alias.asname else alias.name.split(".", 1)[0]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                base = _relative_base(filename, node.level)
                if base is None:
                    base = "." * node.level + module
                elif module:
                    base = f"{base}.{module}"
            else:
                base = module
            for alias in node.names:
                if alias.name == "*":
                    if base:
                        targets.append((base, node.lineno))
                    continue
                target = f"{base}.{alias.name}" if base else alias.name
                targets.append((target, node.lineno))
                bound = alias.asname or alias.name
                aliases[bound] = target
    return targets, aliases


class _ImportCollector(ast.NodeVisitor):
    def __init__(self, skip_defs: bool) -> None:
        self.skip_defs = skip_defs
        self.nodes: list[ast.AST] = []

    def visit_Import(self, node: ast.Import) -> None:
        self.nodes.append(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.nodes.append(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if not self.skip_defs:
            self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        if not self.skip_defs:
            self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if not self.skip_defs:
            self.generic_visit(node)


class _CallCollector(ast.NodeVisitor):
    def __init__(self, skip_defs: bool) -> None:
        self.skip_defs = skip_defs
        self.targets: list[tuple[str, int]] = []

    def visit_Call(self, node: ast.Call) -> None:
        name = _dotted_name(node.func)
        if name:
            self.targets.append((name, node.lineno))
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if not self.skip_defs:
            self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        if not self.skip_defs:
            self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if not self.skip_defs:
            self.generic_visit(node)


def _collect_imports_from_statements(
    statements: list[ast.stmt], skip_defs: bool
) -> list[ast.AST]:
    collector = _ImportCollector(skip_defs)
    for statement in statements:
        collector.visit(statement)
    return collector.nodes


def _collect_calls_from_statements(
    statements: list[ast.stmt], skip_defs: bool, aliases: dict[str, str]
) -> list[tuple[str, int]]:
    collector = _CallCollector(skip_defs)
    for statement in statements:
        collector.visit(statement)
    return [(_apply_aliases(name, aliases), line) for name, line in collector.targets]


def _unit_refs(
    node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    qualname: str,
    file_aliases: dict[str, str],
    filename: str,
) -> list[UnitRef]:
    refs: list[UnitRef] = []
    is_class = isinstance(node, ast.ClassDef)
    import_nodes = _collect_imports_from_statements(node.body, skip_defs=is_class)
    import_targets, local_aliases = _import_targets(import_nodes, filename)
    aliases = {**file_aliases, **local_aliases}
    for target, line in import_targets:
        refs.append(UnitRef(qualname, "import", target, line))

    if is_class:
        for base in node.bases:
            name = _dotted_name(base)
            if name:
                refs.append(
                    UnitRef(qualname, "base", _apply_aliases(name, aliases), base.lineno)
                )
    calls = _collect_calls_from_statements(node.body, skip_defs=is_class, aliases=aliases)
    for target, line in calls:
        refs.append(UnitRef(qualname, "call", target, line))
    return refs


def _collect_unit_refs(
    body: list[ast.stmt],
    prefix: str,
    in_class: bool,
    file_aliases: dict[str, str],
    filename: str,
    out: list[UnitRef],
) -> None:
    for node in body:
        if isinstance(node, ast.ClassDef):
            qualname = f"{prefix}.{node.name}" if prefix else node.name
            out.extend(_unit_refs(node, qualname, file_aliases, filename))
            _collect_unit_refs(node.body, qualname, True, file_aliases, filename, out)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qualname = f"{prefix}.{node.name}" if prefix else node.name
            out.extend(_unit_refs(node, qualname, file_aliases, filename))
        else:
            for nested_body in _nested_statement_lists(node):
                _collect_unit_refs(
                    nested_body, prefix, in_class, file_aliases, filename, out
                )


def extract_refs(source: str, filename: str = "<string>") -> list[UnitRef]:
    """Parse Python source and return import, call, and base references.

    Raises SyntaxError (or ValueError for null bytes) when the source cannot
    be parsed. The result is sorted by line, kind, target, and owner.
    """
    tree = ast.parse(source, filename=filename)
    file_import_nodes = _collect_imports_from_statements(tree.body, skip_defs=True)
    file_targets, file_aliases = _import_targets(file_import_nodes, filename)
    refs: list[UnitRef] = [UnitRef(None, "import", target, line) for target, line in file_targets]
    _collect_unit_refs(tree.body, "", False, file_aliases, filename, refs)
    refs.sort(
        key=lambda ref: (
            ref.line,
            ref.kind,
            ref.target_name,
            ref.owner_qualname or "",
        )
    )
    return refs
