"""Deterministic sub-file projections ``pi_i`` for Python AST symbols and CSV key rows.

Implements the decidable structured half of ``V = (d, D, Sigma, tau)`` (RQ4):
given materialized Git blobs ``(v_i, v_i')``, evaluating ``pi_i(v_i) == pi_i(v_i')``
decides update independence with zero false negatives and zero false alarms on
closed Python symbol slices (``py:<symbol>[,<symbol>...]``) and CSV key-row
queries (``csv:<key>`` or ``csv:<column>=<value>``), falling back to whole-file
comparison whenever syntax errors or module-level side effects prevent sound slicing.
"""

from __future__ import annotations

import ast
import csv
import hashlib
import io
import json
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple, Union


@dataclass(frozen=True)
class ProjectionResult:
    query: str
    slice_text: str
    digest: str


def _sha256(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def extract_assigned_names(target: ast.AST) -> Optional[List[str]]:
    """Extract bound variable names, or ``None`` if target mutates attributes/subscripts."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: List[str] = []
        for elt in target.elts:
            sub = extract_assigned_names(elt)
            if sub is None:
                return None
            names.extend(sub)
        return names
    return None


def _is_pure_expr(expr: Optional[ast.expr]) -> bool:
    """Conservative check that a module-level RHS cannot mutate shared state at import."""
    if expr is None or isinstance(expr, (ast.Constant, ast.Name, ast.Lambda)):
        return True
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_pure_expr(e) for e in expr.elts)
    if isinstance(expr, ast.Dict):
        return all(_is_pure_expr(k) and _is_pure_expr(v) for k, v in zip(expr.keys, expr.values))
    if isinstance(expr, ast.UnaryOp):
        return _is_pure_expr(expr.operand)
    if isinstance(expr, ast.BinOp):
        return _is_pure_expr(expr.left) and _is_pure_expr(expr.right)
    if isinstance(expr, ast.BoolOp):
        return all(_is_pure_expr(v) for v in expr.values)
    if isinstance(expr, ast.IfExp):
        return _is_pure_expr(expr.test) and _is_pure_expr(expr.body) and _is_pure_expr(expr.orelse)
    return False


def _is_docstring(stmt: ast.stmt, idx: int) -> bool:
    return (
        idx == 0
        and isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def bound_top_names(stmt: ast.stmt) -> Optional[List[str]]:
    """Return bound top-level names, or ``None`` if ``stmt`` is non-declarative."""
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [stmt.name]
    if isinstance(stmt, ast.Assign):
        out: List[str] = []
        for tgt in stmt.targets:
            names = extract_assigned_names(tgt)
            if names is None:
                return None
            out.extend(names)
        return out
    if isinstance(stmt, ast.AnnAssign):
        return extract_assigned_names(stmt.target)
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        if isinstance(stmt, ast.ImportFrom) and any(a.name == "*" for a in stmt.names):
            return None
        return [a.asname or a.name.split(".")[0] for a in stmt.names]
    return None


def _func_has_impure_header(fn: Union[ast.FunctionDef, ast.AsyncFunctionDef]) -> bool:
    if fn.decorator_list:
        return True
    defaults: List[Optional[ast.expr]] = [*fn.args.defaults, *fn.args.kw_defaults]
    return any(d is not None and not _is_pure_expr(d) for d in defaults)


def _stmt_has_import_time_call(stmt: ast.stmt) -> bool:
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return _func_has_impure_header(stmt)
    if isinstance(stmt, ast.ClassDef):
        if stmt.decorator_list:
            return True
        if any(not _is_pure_expr(b) for b in stmt.bases) or any(
            not _is_pure_expr(kw.value) for kw in stmt.keywords
        ):
            return True
        for b_idx, b_stmt in enumerate(stmt.body):
            if _is_docstring(b_stmt, b_idx) or isinstance(b_stmt, ast.Pass):
                continue
            if isinstance(b_stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if _func_has_impure_header(b_stmt):
                    return True
            elif isinstance(b_stmt, ast.Assign):
                if not _is_pure_expr(b_stmt.value) or any(
                    extract_assigned_names(t) is None for t in b_stmt.targets
                ):
                    return True
            elif isinstance(b_stmt, ast.AnnAssign):
                if not _is_pure_expr(b_stmt.value) or extract_assigned_names(b_stmt.target) is None:
                    return True
            else:
                return True
        return False
    if isinstance(stmt, ast.Assign):
        return not _is_pure_expr(stmt.value)
    if isinstance(stmt, ast.AnnAssign):
        return not _is_pure_expr(stmt.value)
    return False


def _referenced_names(stmt: ast.stmt) -> Set[str]:
    refs: Set[str] = set()
    for node in ast.walk(stmt):
        if isinstance(node, ast.Name):
            refs.add(node.id)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            refs.update(node.names)
    return refs


def evaluate_python_projection(source: str, raw_symbols: str) -> Optional[ProjectionResult]:
    symbols = tuple(sorted({s.strip() for s in raw_symbols.split(",") if s.strip()}))
    if not symbols:
        raise ValueError("py: projection requires at least one symbol name, e.g. py:get_user")
    try:
        tree = ast.parse(source)
        defs: Dict[str, List[Tuple[int, ast.stmt]]] = {}
        always_indices: Set[int] = set()
        for idx, stmt in enumerate(tree.body):
            if _is_docstring(stmt, idx):
                continue
            if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
                if any(a.name == "*" for a in stmt.names):
                    return None
                always_indices.add(idx)
                continue
            names = bound_top_names(stmt)
            if not names:
                return None
            for nm in names:
                defs.setdefault(nm, []).append((idx, stmt))

        missing = [s for s in symbols if s not in defs]
        present = [s for s in symbols if s in defs]
        needed: Set[str] = set(present)
        queue = list(present)
        selected_indices: Set[int] = set(always_indices) if present else set()
        while queue:
            sym = queue.pop()
            for idx, stmt in defs.get(sym, ()):
                selected_indices.add(idx)
                for ref in _referenced_names(stmt):
                    if ref in defs and ref not in needed:
                        needed.add(ref)
                        queue.append(ref)

        # Fail closed if any unselected declaration executes import-time calls/decorators
        # touching a symbol in our transitive closure (e.g., `_ = USERS.clear()` or `@app.route`).
        for idx, stmt in enumerate(tree.body):
            if idx in selected_indices or _is_docstring(stmt, idx):
                continue
            if _stmt_has_import_time_call(stmt) and (_referenced_names(stmt) & needed):
                return None

        ordered = [tree.body[i] for i in sorted(selected_indices)]
        ast_parts = [
            ast.dump(stmt, annotate_fields=True, include_attributes=False) for stmt in ordered
        ]
    except (SyntaxError, ValueError, RecursionError):
        return None

    lines = source.splitlines()
    snippets: List[str] = []
    for stmt in ordered:
        start = getattr(stmt, "lineno", 1) - 1
        end = getattr(stmt, "end_lineno", start + 1)
        snippets.append("\n".join(lines[start:end]))
    if missing:
        miss_tag = f"<MISSING:{','.join(missing)}>"
        ast_parts.append(miss_tag)
        snippets.append(miss_tag)
    rendered = ("\n\n".join(snippets) + "\n") if snippets else ""
    return ProjectionResult(
        query=f"py:{','.join(symbols)}",
        slice_text=rendered,
        digest=_sha256("\n".join(ast_parts)),
    )


def evaluate_csv_projection(source: str, selector: str) -> Optional[ProjectionResult]:
    sel = selector.strip()
    if not sel:
        raise ValueError("csv: projection requires a key or col=val, e.g. csv:btree")
    try:
        rows = [row for row in csv.reader(io.StringIO(source)) if row]
    except csv.Error:
        return None
    if not rows:
        return ProjectionResult(query=f"csv:{sel}", slice_text="", digest=_sha256("<EMPTY_CSV>"))

    header = rows[0]
    body = rows[1:]
    if "=" in sel:
        col_name, target_val = [part.strip() for part in sel.split("=", 1)]
        if header.count(col_name) != 1:
            return None
        col_idx = header.index(col_name)
    else:
        col_idx = 0
        target_val = sel

    matched = [r for r in body if col_idx < len(r) and r[col_idx].strip() == target_val]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    for r in matched:
        writer.writerow(r)
    rendered = buf.getvalue()
    canonical = (
        json.dumps({"header": header, "matched": matched}, sort_keys=True)
        if matched
        else f"<NO_ROW:{sel}:{json.dumps(header)}>"
    )
    return ProjectionResult(
        query=f"csv:{sel}",
        slice_text=rendered,
        digest=_sha256(canonical),
    )


def evaluate_projection(source: str, query: str) -> Optional[ProjectionResult]:
    """Evaluate deterministic projection ``query`` (``py:...`` or ``csv:...``) on ``source``.

    Returns ``None`` when ``source`` cannot be soundly sliced (e.g., syntax error or
    module-level side effects), signaling callers to fall back to whole-file equality.
    """
    if ":" not in query:
        raise ValueError(f"Invalid projection {query!r}; expected 'py:<symbol>' or 'csv:<key>'")
    normalized = source.replace("\r\n", "\n").replace("\r", "\n")
    kind, rest = query.split(":", 1)
    kind_norm = kind.strip().lower()
    if kind_norm == "py":
        return evaluate_python_projection(normalized, rest)
    if kind_norm == "csv":
        return evaluate_csv_projection(normalized, rest)
    raise ValueError(f"Unsupported projection kind {kind!r}; expected 'py' or 'csv'")
