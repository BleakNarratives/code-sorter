"""sorter.gates -- 3-stage deterministic router for the code-sorter pipeline.

Gate 1: SHA-256 dedup + version-lineage check against the ledger.
Gate 2: AST symbol/import extraction (Python) or header/keyword matching
        (.ts/.tsx/.sh/.md/.json) scored against manifests/*.json slot manifests.
Gate 3: Sub-bin classification and quarantine routing.

Stdlib only. Pure functions where possible -- gates.py never writes to the
ledger itself; the caller (cli.py, once built) is responsible for calling
Ledger.record(...) with whatever GateResult comes back.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from sorter.ledger import Ledger

QUARANTINE_DUPLICATES = "quarantine/duplicates"
QUARANTINE_SYNTAX_BROKEN = "quarantine/syntax_broken"
QUARANTINE_THIRD_PARTY = "quarantine/third_party"
QUARANTINE_UNSLOTTED = "quarantine/unslotted"

# Per OPENHANDS_CONTRACT.md's exclusion list -- defense in depth even though
# rclone_filters.txt is supposed to keep these out of hopper/ in the first place.
THIRD_PARTY_MARKERS = ("Adala/", "ScholarScout")

TEXT_SUFFIXES = (".ts", ".tsx", ".sh", ".rs", ".md", ".json")


@dataclass(frozen=True)
class GateResult:
    assigned_bin: str
    reason: str
    gate_result: str  # "matched" | "quarantined"


def gate1_dedup(sha256: str, ledger: Ledger) -> Optional[GateResult]:
    """Exact-duplicate check. Returns a terminal GateResult if this sha256
    is already in the ledger, or None to let it proceed to Gate 2.

    A file with the same name but a DIFFERENT hash is not caught here --
    that's version lineage, not duplication, and it's allowed through so
    Gate 2/3 can re-evaluate it on its own merits.
    """
    existing = ledger.get_by_sha256(sha256)
    if existing is not None:
        return GateResult(
            assigned_bin=QUARANTINE_DUPLICATES,
            reason=f"exact sha256 match of {existing.source_path} already in ledger",
            gate_result="quarantined",
        )
    return None


def _extract_py_symbols(text: str) -> tuple[set[str], set[str]]:
    """Returns (top_level_names, imported_module_roots). Raises SyntaxError
    on broken Python -- caller routes that to quarantine/syntax_broken."""
    tree = ast.parse(text)
    names: set[str] = set()
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imports.add(node.module.split(".")[0])
    return names, imports


def _glob_to_regex(pattern: str) -> str:
    return "^" + re.escape(pattern).replace(r"\*", ".*") + "$"


def _score_manifest_py(names: set[str], imports: set[str], filename: str, manifest: dict) -> tuple[Optional[str], int]:
    best_bin: Optional[str] = None
    best_score = 0
    for slot in manifest.get("slots", []):
        score = len(names & set(slot.get("match_symbols", [])))
        score += len(imports & set(slot.get("match_imports", [])))
        for pattern in slot.get("filename_patterns", []):
            if re.match(_glob_to_regex(pattern), filename):
                score += 2
        if score > best_score:
            best_score, best_bin = score, slot.get("bin")
    return best_bin, best_score


def _score_manifest_text(text: str, filename: str, manifest: dict) -> tuple[Optional[str], int]:
    best_bin: Optional[str] = None
    best_score = 0
    for slot in manifest.get("slots", []):
        score = 0
        for pattern in slot.get("filename_patterns", []):
            if re.match(_glob_to_regex(pattern), filename):
                score += 2
        for kw in slot.get("keyword_patterns", []):
            if kw in text:
                score += 1
        if score > best_score:
            best_score, best_bin = score, slot.get("bin")
    return best_bin, best_score


def gate2_classify(
    source_path: str, text: str, manifests: dict[str, dict]
) -> tuple[Optional[GateResult], Optional[str], Optional[str]]:
    """Returns (terminal_result_or_None, matched_target, matched_bin).

    Only the syntax_broken case is terminal here. A clean "nothing scored"
    is NOT terminal -- it proceeds to Gate 3, which owns the one place
    quarantine decisions actually get made, so there's a single source of
    truth for "why did this get quarantined."
    """
    filename = Path(source_path).name
    suffix = Path(source_path).suffix.lower()

    best_target: Optional[str] = None
    best_bin: Optional[str] = None
    best_score = 0

    if suffix == ".py":
        try:
            names, imports = _extract_py_symbols(text)
        except SyntaxError as exc:
            return (
                GateResult(
                    assigned_bin=QUARANTINE_SYNTAX_BROKEN,
                    reason=f"SyntaxError: {exc}",
                    gate_result="quarantined",
                ),
                None,
                None,
            )
        for target, manifest in manifests.items():
            m_bin, score = _score_manifest_py(names, imports, filename, manifest)
            if score > best_score:
                best_score, best_target, best_bin = score, target, m_bin
    elif suffix in TEXT_SUFFIXES:
        for target, manifest in manifests.items():
            m_bin, score = _score_manifest_text(text, filename, manifest)
            if score > best_score:
                best_score, best_target, best_bin = score, target, m_bin
    # any other extension: no scoring rules yet -- falls through unslotted

    if best_score <= 0:
        return None, None, None
    return None, best_target, best_bin


def gate3_route(
    source_path: str, matched_target: Optional[str], matched_bin: Optional[str]
) -> GateResult:
    """Final routing decision. Owns every quarantine reason that isn't
    duplicate (Gate 1) or syntax_broken (Gate 2)."""
    if any(marker in source_path for marker in THIRD_PARTY_MARKERS):
        return GateResult(
            assigned_bin=QUARANTINE_THIRD_PARTY,
            reason=f"path matches excluded vendor marker: {source_path}",
            gate_result="quarantined",
        )

    if matched_target is None:
        suffix = Path(source_path).suffix.lower() or "<none>"
        return GateResult(
            assigned_bin=QUARANTINE_UNSLOTTED,
            reason=f"no manifest slot scored above zero (suffix={suffix})",
            gate_result="quarantined",
        )

    sub_bin = matched_bin
    if sub_bin is None:
        filename = Path(source_path).name
        if filename.startswith("test_") or filename.endswith("_test.py"):
            sub_bin = "tests"
        elif Path(source_path).suffix.lower() == ".md":
            sub_bin = "docs"
        else:
            sub_bin = "core"

    return GateResult(
        assigned_bin=f"bins/{matched_target}/{sub_bin}",
        reason=f"matched manifest target '{matched_target}', bin '{sub_bin}'",
        gate_result="matched",
    )


def route_file(
    sha256: str, source_path: str, text: str, ledger: Ledger, manifests: dict[str, dict]
) -> GateResult:
    """Runs one file through all 3 gates in order. Does not write to the
    ledger -- call ledger.record(...) with the result yourself."""
    dup = gate1_dedup(sha256, ledger)
    if dup is not None:
        return dup

    syntax_broken, target, m_bin = gate2_classify(source_path, text, manifests)
    if syntax_broken is not None:
        return syntax_broken

    return gate3_route(source_path, target, m_bin)
